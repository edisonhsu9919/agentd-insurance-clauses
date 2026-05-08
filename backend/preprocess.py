from __future__ import annotations

import json
import os
import re
import zipfile
from pathlib import Path
from typing import Any

from .models import InsuranceClauseImportJob


MANIFEST_SCHEMA_VERSION = "insurance_clause_sources.v1"
TEXT_EXTENSIONS = {".txt", ".md", ".csv", ".json"}
DOCX_EXTENSIONS = {".docx"}
XLSX_EXTENSIONS = {".xlsx"}
PDF_EXTENSIONS = {".pdf"}
SKIP_FILENAMES = {".DS_Store", "Thumbs.db"}
LARGE_SOURCE_TEXT_CHARS = 20000


async def preprocess_import_job_sources(job: InsuranceClauseImportJob) -> dict[str, Any]:
    output_dir = Path(job.artifact_root) / "preprocessed_sources"
    output_dir.mkdir(parents=True, exist_ok=True)

    upload_root = Path(job.upload_root)
    source_files = [
        path
        for path in sorted(upload_root.iterdir(), key=lambda item: item.name)
        if path.is_file()
    ] if upload_root.exists() else []

    files: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    ok_count = 0
    failed_count = 0
    skipped_count = 0
    source_index = 1

    for source_path in source_files:
        if source_path.name in SKIP_FILENAMES:
            files.append(_manifest_entry(
                source_id="",
                original_path=source_path,
                normalized_text_path=None,
                kind="system",
                status="skipped",
                warnings=[{"code": "system_file_skipped", "message": "System metadata file skipped."}],
            ))
            skipped_count += 1
            continue

        if source_path.suffix.lower() == ".zip":
            zip_result = _preprocess_zip(source_path, output_dir, start_index=source_index)
            files.extend(zip_result["files"])
            ok_count += zip_result["ok_count"]
            failed_count += zip_result["failed_count"]
            skipped_count += zip_result["skipped_count"]
            source_index += zip_result["source_count"]
            warnings.extend(zip_result["warnings"])
            continue

        entry, success = _preprocess_single_source(
            source_path,
            output_dir,
            source_id=f"source_{source_index:03d}",
        )
        source_index += 1
        files.append(entry)
        if success:
            ok_count += 1
        else:
            failed_count += 1
            warnings.extend(entry.get("warnings") or [])

    status = "ok"
    if ok_count == 0:
        status = "failed"
    elif failed_count and ok_count:
        status = "partial"

    ok_files = [
        entry for entry in files
        if entry.get("source_id") and entry.get("extraction_status") == "ok"
    ]
    text_char_values = [int(entry.get("text_chars") or 0) for entry in ok_files]
    total_text_chars = sum(text_char_values)
    max_source_text_chars = max(text_char_values, default=0)
    avg_source_text_chars = int(total_text_chars / ok_count) if ok_count else 0
    large_source_ids = [
        str(entry["source_id"])
        for entry in ok_files
        if int(entry.get("text_chars") or 0) >= LARGE_SOURCE_TEXT_CHARS
    ]

    system_manifest = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "status": status,
        "source_count": ok_count,
        "ok_count": ok_count,
        "failed_count": failed_count,
        "skipped_count": skipped_count,
        "total_text_chars": total_text_chars,
        "max_source_text_chars": max_source_text_chars,
        "avg_source_text_chars": avg_source_text_chars,
        "large_source_ids": large_source_ids,
        "files": files,
        "warnings": warnings,
    }
    agent_files = [
        _agent_manifest_entry(entry)
        for entry in files
        if entry.get("source_id") and entry.get("extraction_status") == "ok"
    ]
    agent_manifest = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "status": status,
        "source_count": ok_count,
        "ok_count": ok_count,
        "failed_count": failed_count,
        "skipped_count": skipped_count,
        "total_text_chars": total_text_chars,
        "max_source_text_chars": max_source_text_chars,
        "avg_source_text_chars": avg_source_text_chars,
        "large_source_ids": large_source_ids,
        "files": agent_files,
        "warnings": warnings,
    }
    manifest_path = output_dir / "manifest.json"
    system_manifest_path = output_dir / "manifest.system.json"
    manifest_path.write_text(json.dumps(agent_manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    system_manifest_path.write_text(json.dumps(system_manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    preprocessing = {
        "status": status,
        "source_count": ok_count,
        "ok_count": ok_count,
        "failed_count": failed_count,
        "skipped_count": skipped_count,
        "total_text_chars": total_text_chars,
        "max_source_text_chars": max_source_text_chars,
        "avg_source_text_chars": avg_source_text_chars,
        "large_source_ids": large_source_ids,
        "manifest_path": str(manifest_path),
        "system_manifest_path": str(system_manifest_path),
        "source_dir": str(output_dir),
        "warnings": warnings,
    }
    job.summary = {
        **(job.summary or {}),
        "preprocessing": preprocessing,
    }
    return preprocessing


def _preprocess_zip(source_path: Path, output_dir: Path, *, start_index: int) -> dict[str, Any]:
    files: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    ok_count = 0
    failed_count = 0
    skipped_count = 0
    source_count = 0
    extract_dir = output_dir / "_zip_extract" / _safe_stem(source_path.stem)
    extract_dir.mkdir(parents=True, exist_ok=True)

    try:
        with zipfile.ZipFile(source_path) as archive:
            members = [member for member in archive.infolist() if not member.is_dir()]
            for member in members:
                member_name = os.path.basename(member.filename)
                if not member_name or member_name in SKIP_FILENAMES:
                    skipped_count += 1
                    continue
                if Path(member_name).suffix.lower() not in TEXT_EXTENSIONS | DOCX_EXTENSIONS | XLSX_EXTENSIONS | PDF_EXTENSIONS:
                    files.append(_manifest_entry(
                        source_id="",
                        original_path=source_path,
                        normalized_text_path=None,
                        kind="zip_member",
                        status="skipped",
                        warnings=[{"code": "unsupported_zip_member", "message": f"Skipped unsupported zip member: {member.filename}"}],
                        original_filename=f"{source_path.name}/{member.filename}",
                    ))
                    skipped_count += 1
                    continue
                target = extract_dir / f"{start_index + source_count:03d}_{_safe_filename(member_name)}"
                with archive.open(member) as source, target.open("wb") as dest:
                    dest.write(source.read())
                entry, success = _preprocess_single_source(
                    target,
                    output_dir,
                    source_id=f"source_{start_index + source_count:03d}",
                    original_filename=f"{source_path.name}/{member.filename}",
                    original_path=source_path,
                )
                source_count += 1
                files.append(entry)
                if success:
                    ok_count += 1
                else:
                    failed_count += 1
                    warnings.extend(entry.get("warnings") or [])
    except Exception as exc:
        files.append(_manifest_entry(
            source_id="",
            original_path=source_path,
            normalized_text_path=None,
            kind="zip",
            status="failed",
            warnings=[{"code": "zip_extract_failed", "message": str(exc)}],
        ))
        failed_count += 1
        warnings.append({"code": "zip_extract_failed", "message": f"{source_path.name}: {exc}"})

    return {
        "files": files,
        "warnings": warnings,
        "ok_count": ok_count,
        "failed_count": failed_count,
        "skipped_count": skipped_count,
        "source_count": source_count,
    }


def _preprocess_single_source(
    source_path: Path,
    output_dir: Path,
    *,
    source_id: str,
    original_filename: str | None = None,
    original_path: Path | None = None,
) -> tuple[dict[str, Any], bool]:
    ext = source_path.suffix.lower()
    original = original_path or source_path
    display_name = original_filename or source_path.name
    kind = ext.lstrip(".") or "unknown"
    warnings: list[dict[str, Any]] = []

    try:
        if ext in TEXT_EXTENSIONS:
            text = source_path.read_text(encoding="utf-8")
        elif ext in DOCX_EXTENSIONS:
            text = _extract_docx_text(source_path)
        elif ext in XLSX_EXTENSIONS:
            text = _extract_xlsx_text(source_path)
        elif ext in PDF_EXTENSIONS:
            text = _extract_pdf_text(source_path)
            if not text.strip():
                warnings.append({"code": "empty_pdf_text", "message": "PDF has no extractable text; OCR may be required."})
        else:
            return _manifest_entry(
                source_id=source_id,
                original_path=original,
                normalized_text_path=None,
                kind=kind,
                status="failed",
                warnings=[{"code": "unsupported_source_type", "message": f"Unsupported import source type: {ext or 'unknown'}"}],
                original_filename=display_name,
            ), False

        normalized_text_path = output_dir / f"{source_id}.md"
        normalized = _render_normalized_source(
            source_id=source_id,
            original_filename=display_name,
            original_path=original,
            kind=kind,
            text=text,
        )
        normalized_text_path.write_text(normalized, encoding="utf-8")
        return _manifest_entry(
            source_id=source_id,
            original_path=original,
            normalized_text_path=normalized_text_path,
            kind=kind,
            status="ok",
            warnings=warnings,
            original_filename=display_name,
            text_chars=len(text),
        ), True
    except Exception as exc:
        return _manifest_entry(
            source_id=source_id,
            original_path=original,
            normalized_text_path=None,
            kind=kind,
            status="failed",
            warnings=[{"code": "source_preprocess_failed", "message": str(exc)}],
            original_filename=display_name,
        ), False


def _extract_docx_text(path: Path) -> str:
    from docx import Document

    doc = Document(str(path))
    parts: list[str] = []
    for paragraph in doc.paragraphs:
        text = paragraph.text.strip()
        if text:
            parts.append(text)
    for table_index, table in enumerate(doc.tables, start=1):
        parts.append(f"\n[Table {table_index}]")
        for row in table.rows:
            cells = [cell.text.strip().replace("\n", " ") for cell in row.cells]
            if any(cells):
                parts.append(" | ".join(cells))
    return "\n\n".join(parts).strip()


def _extract_xlsx_text(path: Path) -> str:
    from openpyxl import load_workbook

    workbook = load_workbook(str(path), data_only=True, read_only=True)
    parts: list[str] = []
    for sheet_name in workbook.sheetnames:
        worksheet = workbook[sheet_name]
        parts.append(f"# Sheet: {sheet_name}")
        for row in worksheet.iter_rows(values_only=True):
            values = ["" if value is None else str(value).strip() for value in row]
            if any(values):
                parts.append("| " + " | ".join(values) + " |")
        parts.append("")
    return "\n".join(parts).strip()


def _extract_pdf_text(path: Path) -> str:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    parts: list[str] = []
    for index, page in enumerate(reader.pages, start=1):
        text = (page.extract_text() or "").strip()
        if text:
            parts.append(f"# Page {index}\n\n{text}")
    return "\n\n".join(parts).strip()


def _render_normalized_source(
    *,
    source_id: str,
    original_filename: str,
    original_path: Path,
    kind: str,
    text: str,
) -> str:
    return (
        f"---\n"
        f"source_id: {source_id}\n"
        f"original_filename: {original_filename}\n"
        f"kind: {kind}\n"
        f"---\n\n"
        f"{text.strip()}\n"
    )


def _manifest_entry(
    *,
    source_id: str,
    original_path: Path,
    normalized_text_path: Path | None,
    kind: str,
    status: str,
    warnings: list[dict[str, Any]],
    original_filename: str | None = None,
    text_chars: int = 0,
) -> dict[str, Any]:
    return {
        "source_id": source_id or None,
        "original_filename": original_filename or original_path.name,
        "original_path": str(original_path),
        "normalized_text_path": str(normalized_text_path) if normalized_text_path else None,
        "kind": kind,
        "text_chars": text_chars,
        "extraction_status": status,
        "warnings": warnings,
    }


def _agent_manifest_entry(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "source_id": entry.get("source_id"),
        "original_filename": entry.get("original_filename"),
        "normalized_text_path": entry.get("normalized_text_path"),
        "kind": entry.get("kind"),
        "text_chars": int(entry.get("text_chars") or 0),
        "warnings": entry.get("warnings") or [],
    }


def _safe_filename(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._") or "source"


def _safe_stem(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", value).strip("_") or "zip"
