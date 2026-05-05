from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from agent.scheduler import enqueue_start
from core.config import settings
from session import service as session_svc
from workspace.manager import get_session_dir

from .models import InsuranceClause, InsuranceClauseImportItem, InsuranceClauseImportJob


CLAUSE_TYPES = {"main", "additional"}
CATEGORIES = {"企业财产险", "工程险", "责任险", "其他"}
EXTENSION_NAME = "agentd-insurance-clauses"
IMPORT_AGENT_ID = "clause_importer"
IMPORT_ALLOWED_TOOLS = [
    "list_dir",
    "file_read",
    "file_inspect",
    "bash",
    "script",
    "file_write",
    "clause_import_items_ingest",
]
CLAUSE_SEARCH_DEFAULT_TOP_K = 10
CLAUSE_SEARCH_MAX_TOP_K = 10
CLAUSE_SEARCH_MAX_QUERIES = 3
CLAUSE_SEARCH_DEFAULT_MIN_CONFIDENCE = 0.50
CLAUSE_SEARCH_LOW_CONFIDENCE_WARNING_THRESHOLD = 0.50
CLAUSE_SEARCH_MAX_CONTENT_CHARS = 20000
CLAUSE_SEARCH_LIMIT_ERROR = (
    "clause_search supports at most 3 queries per call and top_k up to 10; "
    "split batch tasks in the skill loop."
)


class ClauseServiceError(ValueError):
    def __init__(self, code: str, message: str, status_code: int = 400, payload: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.payload = payload or {}


@dataclass(frozen=True)
class DuplicateResult:
    validation_status: str
    duplicate_name_clause_id: uuid.UUID | None
    duplicate_content_clause_id: uuid.UUID | None
    warnings: list[dict[str, Any]]
    errors: list[dict[str, Any]]


@dataclass(frozen=True)
class ClauseSearchQuery:
    name: str = ""
    content: str = ""
    clause_type: str | None = None
    category: str | None = None


@dataclass(frozen=True)
class ClauseSearchScore:
    confidence: float
    match_reasons: list[str]


def normalize_name(value: str) -> str:
    text = unicodedata.normalize("NFKC", (value or "").strip()).lower()
    text = re.sub(r"\s+", "", text)
    text = re.sub(r"[《》“”\"'（）()【】\[\]{}、，。；;：:,.!?！？/\\|·\-—_]+", "", text)
    return text


def normalize_content(value: str) -> str:
    text = unicodedata.normalize("NFKC", (value or "").strip()).lower()
    text = re.sub(r"\s+", "", text)
    text = re.sub(r"[，。；;：:,.!?！？“”\"'（）()【】\[\]{}《》、/\\|·\-—_]+", "", text)
    return text


def hash_exact(value: str) -> str:
    return hashlib.sha256((value or "").strip().encode("utf-8")).hexdigest()


def hash_normalized(value: str) -> str:
    return hashlib.sha256(normalize_content(value).encode("utf-8")).hexdigest()


def normalize_clause_search_text(value: str) -> str:
    """Normalize text for fuzzy clause recall, not import deduplication."""
    text = unicodedata.normalize("NFKC", (value or "").strip()).lower()
    text = re.sub(r"[\(（][^\)）]*(?:\d|版|款|限额|万元|元|天|日)[^\)）]*[\)）]", "", text)
    text = re.sub(r"中国[\u4e00-\u9fff]{0,24}财产保险股份有限公司", "", text)
    text = re.sub(r"[\u4e00-\u9fff]{2,24}财产保险股份有限公司", "", text)
    text = re.sub(r"[《》“”\"'（）()【】\[\]{}、，。；;：:,.!?！？/\\|·\-—_]+", "", text)
    text = re.sub(r"\s+", "", text)
    weak_terms = (
        "企业财产保险",
        "财产一切险",
        "财产保险",
        "附加险",
        "附加",
        "扩展",
        "保险",
        "条款",
        "特别",
    )
    for term in weak_terms:
        text = text.replace(term, "")
    return text


def _search_tokens(value: str) -> set[str]:
    normalized = normalize_clause_search_text(value)
    tokens: set[str] = set()
    if normalized:
        tokens.add(normalized)
        if len(normalized) >= 2:
            tokens.update(normalized[i:i + 2] for i in range(len(normalized) - 1))
        if len(normalized) >= 3:
            tokens.update(normalized[i:i + 3] for i in range(len(normalized) - 2))
    for token in re.findall(r"[a-z0-9]+", unicodedata.normalize("NFKC", value or "").lower()):
        if len(token) > 1:
            tokens.add(token)
    return {token for token in tokens if token}


def _parse_clause_search_query(value: Any) -> ClauseSearchQuery:
    if isinstance(value, str):
        return ClauseSearchQuery(name=value.strip())
    if not isinstance(value, dict):
        return ClauseSearchQuery()
    name = (
        value.get("name")
        or value.get("q")
        or value.get("query")
        or value.get("title")
        or value.get("text")
        or ""
    )
    return ClauseSearchQuery(
        name=str(name).strip(),
        content=str(value.get("content") or "").strip(),
        clause_type=str(value["clause_type"]).strip() if value.get("clause_type") else None,
        category=str(value["category"]).strip() if value.get("category") else None,
    )


def _coerce_clause_search_queries(raw_queries: Any) -> list[Any]:
    if isinstance(raw_queries, str):
        try:
            raw_queries = json.loads(raw_queries)
        except json.JSONDecodeError:
            raise ClauseServiceError("BAD_SEARCH_QUERY", "queries must be a JSON list or list", 400)
    if not isinstance(raw_queries, list):
        raise ClauseServiceError("BAD_SEARCH_QUERY", "queries must be a JSON list or list", 400)
    return raw_queries


def parse_clause_search_inputs(kwargs: dict[str, Any]) -> tuple[list[ClauseSearchQuery], int, float, bool | None]:
    raw_queries = kwargs.get("queries")
    if raw_queries is not None:
        raw_queries = _coerce_clause_search_queries(raw_queries)
        queries = [_parse_clause_search_query(item) for item in raw_queries]
    elif kwargs.get("query") is not None:
        queries = [_parse_clause_search_query(kwargs.get("query"))]
    else:
        queries = [_parse_clause_search_query({
            "name": kwargs.get("q") or "",
            "clause_type": kwargs.get("clause_type"),
            "category": kwargs.get("category"),
        })]

    queries = [query for query in queries if query.name or query.content]
    if not queries:
        raise ClauseServiceError("BAD_SEARCH_QUERY", "clause_search requires q, query, or queries", 400)
    if len(queries) > CLAUSE_SEARCH_MAX_QUERIES:
        raise ClauseServiceError("CLAUSE_SEARCH_LIMIT_EXCEEDED", CLAUSE_SEARCH_LIMIT_ERROR, 400)

    raw_top_k = kwargs.get("top_k", kwargs.get("limit", CLAUSE_SEARCH_DEFAULT_TOP_K))
    try:
        top_k = int(raw_top_k)
    except (TypeError, ValueError):
        raise ClauseServiceError("BAD_TOP_K", "top_k must be an integer", 400)
    if top_k < 1:
        top_k = CLAUSE_SEARCH_DEFAULT_TOP_K
    if top_k > CLAUSE_SEARCH_MAX_TOP_K:
        raise ClauseServiceError("CLAUSE_SEARCH_LIMIT_EXCEEDED", CLAUSE_SEARCH_LIMIT_ERROR, 400)

    try:
        min_confidence = float(kwargs.get("min_confidence", CLAUSE_SEARCH_DEFAULT_MIN_CONFIDENCE))
    except (TypeError, ValueError):
        min_confidence = CLAUSE_SEARCH_DEFAULT_MIN_CONFIDENCE
    if min_confidence < 0:
        min_confidence = CLAUSE_SEARCH_DEFAULT_MIN_CONFIDENCE

    active = kwargs.get("active", True)
    if active is not None:
        active = bool(active)
    return queries, top_k, min_confidence, active


def score_clause_search_candidate(
    query: ClauseSearchQuery,
    clause: InsuranceClause,
) -> ClauseSearchScore:
    query_name_norm = normalize_clause_search_text(query.name)
    clause_name_norm = normalize_clause_search_text(clause.name)
    query_text = " ".join(part for part in (query.name, query.content) if part)
    clause_text = " ".join(part for part in (clause.name, clause.content) if part)
    query_tokens = _search_tokens(query_text)
    clause_tokens = _search_tokens(clause_text)
    reasons: list[str] = []

    name_similarity = SequenceMatcher(None, query_name_norm, clause_name_norm).ratio() if query_name_norm and clause_name_norm else 0.0
    if name_similarity >= 0.55:
        reasons.append("名称归一化后相似度较高")
    elif name_similarity >= 0.35:
        reasons.append("名称归一化后存在相似片段")

    overlap = 0.0
    if query_tokens and clause_tokens:
        overlap = len(query_tokens & clause_tokens) / max(len(query_tokens), 1)
        common = sorted((query_tokens & clause_tokens), key=len, reverse=True)[:4]
        if common:
            reasons.append(f"命中关键词：{'/'.join(common)}")

    substring_bonus = 0.0
    if query_name_norm and clause_name_norm:
        if query_name_norm in clause_name_norm or clause_name_norm in query_name_norm:
            substring_bonus = 0.16
            reasons.append("名称存在包含关系")

    content_bonus = 0.0
    query_content_norm = normalize_clause_search_text(query.content)
    clause_content_norm = normalize_clause_search_text(clause.content)
    if query_content_norm and clause_content_norm:
        content_similarity = SequenceMatcher(None, query_content_norm[:500], clause_content_norm[:1200]).ratio()
        content_overlap = 0.0
        content_tokens = _search_tokens(query.content)
        if content_tokens:
            content_overlap = len(content_tokens & _search_tokens(clause.content)) / max(len(content_tokens), 1)
        content_bonus = min(0.18, (content_similarity * 0.10) + (content_overlap * 0.12))
        if content_bonus >= 0.08:
            reasons.append("正文片段与候选条款措辞相近")

    metadata_bonus = 0.0
    if query.clause_type and query.clause_type == clause.clause_type:
        metadata_bonus += 0.04
        reasons.append("条款类型匹配")
    if query.category and query.category == clause.category:
        metadata_bonus += 0.04
        reasons.append("分类匹配")

    confidence = min(
        1.0,
        (name_similarity * 0.52)
        + (overlap * 0.30)
        + substring_bonus
        + content_bonus
        + metadata_bonus,
    )
    if not reasons:
        reasons.append("低置信度候选")
    return ClauseSearchScore(confidence=round(confidence, 4), match_reasons=reasons)


def serialize_job(job: InsuranceClauseImportJob) -> dict[str, Any]:
    return {
        "id": str(job.id),
        "created_by": str(job.created_by) if job.created_by else None,
        "status": job.status,
        "upload_root": job.upload_root,
        "artifact_root": job.artifact_root,
        "import_session_id": str(job.import_session_id) if job.import_session_id else None,
        "agent_run_id": str(job.agent_run_id) if job.agent_run_id else None,
        "current_phase": job.current_phase,
        "summary": job.summary or {},
        "error": job.error,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "updated_at": job.updated_at.isoformat() if job.updated_at else None,
        "completed_at": job.completed_at.isoformat() if job.completed_at else None,
    }


def serialize_item(item: InsuranceClauseImportItem) -> dict[str, Any]:
    return {
        "id": str(item.id),
        "job_id": str(item.job_id),
        "ordinal": item.ordinal,
        "clause_type": item.clause_type,
        "name": item.name,
        "normalized_name": item.normalized_name,
        "category": item.category,
        "is_active": item.is_active,
        "content": item.content,
        "content_hash_exact": item.content_hash_exact,
        "content_hash_normalized": item.content_hash_normalized,
        "applicable_main_clauses": item.applicable_main_clauses or [],
        "tags": item.tags or [],
        "source_ref": item.source_ref or {},
        "metadata_json": item.metadata_json or {},
        "validation_status": item.validation_status,
        "review_status": item.review_status,
        "duplicate_name_clause_id": str(item.duplicate_name_clause_id) if item.duplicate_name_clause_id else None,
        "duplicate_content_clause_id": str(item.duplicate_content_clause_id) if item.duplicate_content_clause_id else None,
        "warnings": item.warnings or [],
        "errors": item.errors or [],
        "created_at": item.created_at.isoformat() if item.created_at else None,
        "updated_at": item.updated_at.isoformat() if item.updated_at else None,
    }


def serialize_clause(clause: InsuranceClause, *, include_content: bool = True) -> dict[str, Any]:
    data = {
        "id": str(clause.id),
        "clause_type": clause.clause_type,
        "name": clause.name,
        "normalized_name": clause.normalized_name,
        "category": clause.category,
        "is_active": clause.is_active,
        "applicable_main_clauses": clause.applicable_main_clauses or [],
        "tags": clause.tags or [],
        "source_ref": clause.source_ref or {},
        "metadata_json": clause.metadata_json or {},
        "content_hash_exact": clause.content_hash_exact,
        "content_hash_normalized": clause.content_hash_normalized,
        "created_at": clause.created_at.isoformat() if clause.created_at else None,
        "updated_at": clause.updated_at.isoformat() if clause.updated_at else None,
    }
    if include_content:
        data["content"] = clause.content
    return data


async def create_import_job(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    user_root: str,
    files: list[tuple[str, bytes]],
) -> InsuranceClauseImportJob:
    job_id = uuid.uuid4()
    base = Path(user_root) / "extensions" / EXTENSION_NAME / "import_jobs" / str(job_id)
    upload_root = base / "uploads"
    artifact_root = base / "artifacts"
    upload_root.mkdir(parents=True, exist_ok=True)
    artifact_root.mkdir(parents=True, exist_ok=True)

    saved_files: list[str] = []
    for filename, content in files:
        safe_name = os.path.basename(filename or "upload.bin") or "upload.bin"
        path = upload_root / safe_name
        path.write_bytes(content)
        saved_files.append(str(path))

    job = InsuranceClauseImportJob(
        id=job_id,
        created_by=user_id,
        status="uploaded",
        upload_root=str(upload_root),
        artifact_root=str(artifact_root),
        summary={"uploaded_files": saved_files},
    )
    db.add(job)
    await db.flush()
    return job


async def list_import_jobs(db: AsyncSession, *, user_id: uuid.UUID) -> list[InsuranceClauseImportJob]:
    rows = await db.execute(
        select(InsuranceClauseImportJob)
        .where(InsuranceClauseImportJob.created_by == user_id)
        .order_by(InsuranceClauseImportJob.created_at.desc())
    )
    return list(rows.scalars().all())


async def get_owned_job(db: AsyncSession, job_id: uuid.UUID, user_id: uuid.UUID | None = None) -> InsuranceClauseImportJob:
    job = await db.get(InsuranceClauseImportJob, job_id)
    if job is None or (user_id is not None and job.created_by != user_id):
        raise ClauseServiceError("NOT_FOUND", "Import job not found", 404)
    return job


async def start_import_job(
    db: AsyncSession,
    *,
    job: InsuranceClauseImportJob,
    user_id: uuid.UUID,
    user_root: str,
) -> InsuranceClauseImportJob:
    if job.status not in {"uploaded", "waiting_user", "extraction_failed"}:
        raise ClauseServiceError("CONFLICT", f"Cannot start job in status {job.status}", 409)

    model_id = settings.default_model_id
    session = await session_svc.create_session(
        db,
        user_id=user_id,
        model_id=model_id,
        title=f"Clause import {job.id}",
        agent_id=IMPORT_AGENT_ID,
        is_internal=True,
    )
    session_dir = get_session_dir(user_root, str(session.id))
    from permission.policy import SessionPolicy, save_policy
    save_policy(session_dir, SessionPolicy(mode="fsd"))
    _move_job_files_into_session_workspace(job, session_dir)
    uploaded_files = (job.summary or {}).get("uploaded_files", [])
    artifact_path = str(Path(job.artifact_root) / "clause_atoms.json")
    user_message = (
        "Import insurance clauses from the uploaded source files.\n\n"
        f"Job id: {job.id}\n"
        f"Upload directory: {job.upload_root}\n"
        f"Artifact directory: {job.artifact_root}\n"
        f"Expected artifact path: {artifact_path}\n"
        "Uploaded files:\n"
        + "\n".join(f"- {path}" for path in uploaded_files)
    )
    msg = await session_svc.create_message(
        db,
        session_id=session.id,
        role="user",
        parts=[{"type": "text", "content": user_message, "origin": "clause_import_job"}],
    )
    run = await enqueue_start(db, session.id, payload={
        "user_message": user_message,
        "user_id": str(user_id),
        "user_root": user_root,
        "session_dir": session_dir,
        "agent_id": IMPORT_AGENT_ID,
        "model_id": model_id,
        "user_message_ref": str(msg.id),
        "tool_profile": "child",
        "allowed_tools": IMPORT_ALLOWED_TOOLS,
    })
    await session_svc.update_session_status(db, session.id, "queued")
    job.import_session_id = session.id
    job.agent_run_id = run.id
    job.status = "running"
    job.current_phase = "agent_running"
    job.updated_at = datetime.now(timezone.utc)
    await db.flush()
    return job


def _move_job_files_into_session_workspace(
    job: InsuranceClauseImportJob,
    session_dir: str,
) -> None:
    """Make import job files visible inside the import agent workspace.

    AgentD file tools intentionally validate all paths against the run's
    session workspace. Uploads may be created before the hidden import session
    exists, so start-time is the first point where we can settle the canonical
    job roots under that session.
    """
    target_base = Path(session_dir) / "imports" / str(job.id)
    target_upload_root = target_base / "uploads"
    target_artifact_root = target_base / "artifacts"
    old_upload_root = Path(job.upload_root) if job.upload_root else None
    old_artifact_root = Path(job.artifact_root) if job.artifact_root else None

    target_upload_root.mkdir(parents=True, exist_ok=True)
    target_artifact_root.mkdir(parents=True, exist_ok=True)

    if old_upload_root and old_upload_root.resolve() != target_upload_root.resolve():
        _copy_directory_contents(old_upload_root, target_upload_root)
    if old_artifact_root and old_artifact_root.resolve() != target_artifact_root.resolve():
        _copy_directory_contents(old_artifact_root, target_artifact_root)

    uploaded_files = [
        str(path)
        for path in sorted(target_upload_root.iterdir())
        if path.is_file()
    ]
    previous_summary = job.summary or {}
    job.upload_root = str(target_upload_root)
    job.artifact_root = str(target_artifact_root)
    job.summary = {
        **previous_summary,
        "uploaded_files": uploaded_files,
        "workspace_import_root": str(target_base),
    }


def _copy_directory_contents(source: Path, target: Path) -> None:
    if not source.exists() or not source.is_dir():
        return
    for child in source.iterdir():
        destination = target / child.name
        if child.is_dir():
            shutil.copytree(child, destination, dirs_exist_ok=True)
        elif child.is_file():
            shutil.copy2(child, destination)


async def cancel_import_job(db: AsyncSession, *, job: InsuranceClauseImportJob) -> InsuranceClauseImportJob:
    if job.status == "committed":
        raise ClauseServiceError("CONFLICT", "Committed job cannot be cancelled", 409)
    job.status = "cancelled"
    job.current_phase = "cancelled"
    job.completed_at = datetime.now(timezone.utc)
    job.updated_at = datetime.now(timezone.utc)
    await db.flush()
    return job


def _resolve_artifact_path(job: InsuranceClauseImportJob, artifact_path: str | None = None) -> Path:
    path = Path(artifact_path or (Path(job.artifact_root) / "clause_atoms.json"))
    if not path.is_absolute():
        path = Path(job.artifact_root) / path
    resolved = path.resolve()
    artifact_root = Path(job.artifact_root).resolve()
    try:
        resolved.relative_to(artifact_root)
    except ValueError as exc:
        raise ClauseServiceError("BAD_ARTIFACT_PATH", "Artifact path must stay inside artifact root", 400) from exc
    return resolved


async def ingest_clause_atoms(
    db: AsyncSession,
    *,
    job: InsuranceClauseImportJob,
    artifact_path: str | None = None,
) -> dict[str, Any]:
    path = _resolve_artifact_path(job, artifact_path)
    if not path.exists():
        raise ClauseServiceError("NOT_FOUND", "clause_atoms.json not found", 404)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ClauseServiceError("INVALID_ARTIFACT", f"Invalid clause artifact: {exc}", 400) from exc

    if payload.get("schema_version") != "insurance_clauses.v1":
        raise ClauseServiceError("INVALID_ARTIFACT", "Unsupported clause artifact schema_version", 400)

    source_summary = payload.get("source_summary") or {}
    importability = source_summary.get("importability", "importable")
    await db.execute(delete(InsuranceClauseImportItem).where(InsuranceClauseImportItem.job_id == job.id))
    if importability == "not_importable":
        job.status = "not_importable"
        job.current_phase = "not_importable"
        job.summary = {"source_summary": source_summary, "artifact_path": str(path)}
        job.completed_at = datetime.now(timezone.utc)
        await db.flush()
        return {"status": job.status, "items": []}

    raw_items = payload.get("items")
    if not isinstance(raw_items, list):
        raise ClauseServiceError("INVALID_ARTIFACT", "items must be a list", 400)

    items: list[InsuranceClauseImportItem] = []
    for ordinal, atom in enumerate(raw_items, start=1):
        item = await _build_import_item(db, job.id, ordinal, atom)
        db.add(item)
        items.append(item)
    _apply_intra_job_fragment_quality_gate(items)

    job.status = "extracted" if items else "extraction_failed"
    job.current_phase = "draft_ready" if items else "empty_artifact"
    job.summary = {
        "source_summary": source_summary,
        "artifact_path": str(path),
        "item_count": len(items),
    }
    job.completed_at = datetime.now(timezone.utc) if not items else None
    job.updated_at = datetime.now(timezone.utc)
    await db.flush()
    return {"status": job.status, "items": [serialize_item(item) for item in items]}


async def _build_import_item(
    db: AsyncSession,
    job_id: uuid.UUID,
    ordinal: int,
    atom: dict[str, Any],
) -> InsuranceClauseImportItem:
    clause_type = str(atom.get("clause_type") or "").strip()
    name = str(atom.get("name") or "").strip()
    category = str(atom.get("category") or "其他").strip() or "其他"
    content = str(atom.get("content") or "").strip()
    applicable = atom.get("applicable_main_clauses") if isinstance(atom.get("applicable_main_clauses"), list) else []
    tags = atom.get("tags") if isinstance(atom.get("tags"), list) else []
    source_ref = atom.get("source_ref") if isinstance(atom.get("source_ref"), dict) else {}
    metadata = atom.get("metadata") if isinstance(atom.get("metadata"), dict) else {}
    is_active = bool(atom.get("is_active", True))

    normalized = normalize_name(name)
    exact_hash = hash_exact(content)
    normalized_hash = hash_normalized(content)
    duplicate = await validate_candidate(
        db,
        clause_type=clause_type,
        name=name,
        normalized_name=normalized,
        category=category,
        content=content,
        content_hash_normalized=normalized_hash,
        applicable_main_clauses=applicable,
    )
    return InsuranceClauseImportItem(
        job_id=job_id,
        ordinal=ordinal,
        clause_type=clause_type,
        name=name,
        normalized_name=normalized,
        category=category,
        is_active=is_active,
        content=content,
        content_hash_exact=exact_hash,
        content_hash_normalized=normalized_hash,
        applicable_main_clauses=applicable,
        tags=tags,
        source_ref=source_ref,
        metadata_json=metadata,
        validation_status=duplicate.validation_status,
        review_status="pending",
        duplicate_name_clause_id=duplicate.duplicate_name_clause_id,
        duplicate_content_clause_id=duplicate.duplicate_content_clause_id,
        warnings=duplicate.warnings,
        errors=duplicate.errors,
    )


_ARTICLE_FRAGMENT_NAME_RE = re.compile(
    r"^\s*第[一二三四五六七八九十百千万零〇两0-9]+条(?:\s|[：:、，,。.]|$)"
)


def _apply_intra_job_fragment_quality_gate(
    items: list[InsuranceClauseImportItem],
) -> None:
    """Flag article-level fragments contained in same-source complete items.

    Real clause imports showed models may output both a full clause atom and
    its internal `第一条 / 第二条` sections. This gate is intentionally narrow:
    it only fires when the candidate has an article-like name, shares the same
    source file with a larger item, and its normalized content is wholly
    contained by that larger item.
    """
    for item in items:
        item_content = normalize_content(item.content or "")
        if (
            not _looks_like_article_fragment_name(item.name)
            or len(item_content) < 20
        ):
            continue
        source_key = _source_file_key(item.source_ref)
        if not source_key:
            continue
        parent = _find_same_source_parent_item(item, item_content, source_key, items)
        if parent is None:
            continue
        warning = {
            "code": "article_fragment_within_complete_clause",
            "message": (
                "This item looks like an article/section fragment contained "
                "inside another same-source clause atom."
            ),
            "parent_ordinal": parent.ordinal,
        }
        error = {
            **warning,
            "message": (
                "Article/section fragments must be merged into the complete "
                "clause atom or rejected before commit."
            ),
        }
        item.warnings = _append_unique_issue(item.warnings or [], warning)
        item.errors = _append_unique_issue(item.errors or [], error)
        if item.validation_status != "duplicate_blocked":
            item.validation_status = "error"


def _looks_like_article_fragment_name(name: str) -> bool:
    return bool(_ARTICLE_FRAGMENT_NAME_RE.search(name or ""))


def _source_file_key(source_ref: Any) -> str:
    if not isinstance(source_ref, dict):
        return ""
    value = source_ref.get("file") or source_ref.get("path") or ""
    if not value:
        return ""
    return os.path.basename(str(value)).strip().lower()


def _find_same_source_parent_item(
    item: InsuranceClauseImportItem,
    item_content: str,
    source_key: str,
    items: list[InsuranceClauseImportItem],
) -> InsuranceClauseImportItem | None:
    for candidate in items:
        if candidate is item:
            continue
        if _source_file_key(candidate.source_ref) != source_key:
            continue
        candidate_content = normalize_content(candidate.content or "")
        if len(candidate_content) <= len(item_content) + 20:
            continue
        if item_content in candidate_content:
            return candidate
    return None


def _append_unique_issue(
    issues: list[dict[str, Any]],
    issue: dict[str, Any],
) -> list[dict[str, Any]]:
    existing_codes = {entry.get("code") for entry in issues if isinstance(entry, dict)}
    if issue.get("code") in existing_codes:
        return issues
    return [*issues, issue]


async def validate_candidate(
    db: AsyncSession,
    *,
    clause_type: str,
    name: str,
    normalized_name: str,
    category: str,
    content: str,
    content_hash_normalized: str,
    applicable_main_clauses: list,
) -> DuplicateResult:
    warnings: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    duplicate_name_id: uuid.UUID | None = None
    duplicate_content_id: uuid.UUID | None = None

    if clause_type not in CLAUSE_TYPES:
        errors.append({"code": "invalid_clause_type", "message": "clause_type must be main or additional"})
    if not name.strip():
        errors.append({"code": "empty_name", "message": "name is required"})
    if not content.strip():
        errors.append({"code": "empty_content", "message": "content is required"})
    if category not in CATEGORIES:
        warnings.append({"code": "unknown_category", "message": "category is outside the C2 seed category set"})
    if clause_type == "additional" and not applicable_main_clauses:
        warnings.append({"code": "missing_applicable_main_clauses", "message": "additional clauses should list applicable main clauses"})

    if normalized_name and clause_type in CLAUSE_TYPES:
        row = await db.execute(
            select(InsuranceClause)
            .where(
                InsuranceClause.clause_type == clause_type,
                InsuranceClause.category == category,
                InsuranceClause.normalized_name == normalized_name,
            )
            .order_by(InsuranceClause.is_active.desc(), InsuranceClause.created_at.desc())
            .limit(1)
        )
        match = row.scalar_one_or_none()
        if match:
            duplicate_name_id = match.id
            if match.is_active:
                errors.append({"code": "duplicate_name", "message": "active clause with same type/category/name already exists"})
            else:
                warnings.append({"code": "inactive_duplicate_name", "message": "inactive clause with same type/category/name exists"})

    if content_hash_normalized:
        row = await db.execute(
            select(InsuranceClause)
            .where(InsuranceClause.content_hash_normalized == content_hash_normalized)
            .order_by(InsuranceClause.is_active.desc(), InsuranceClause.created_at.desc())
            .limit(1)
        )
        match = row.scalar_one_or_none()
        if match:
            duplicate_content_id = match.id
            if match.is_active:
                errors.append({"code": "duplicate_content", "message": "active clause with same normalized wording already exists"})
            else:
                warnings.append({"code": "inactive_duplicate_content", "message": "inactive clause with same normalized wording exists"})

    if any(error["code"].startswith("duplicate_") for error in errors):
        status = "duplicate_blocked"
    elif errors:
        status = "error"
    elif warnings:
        status = "warning"
    else:
        status = "valid"
    return DuplicateResult(status, duplicate_name_id, duplicate_content_id, warnings, errors)


async def list_import_items(db: AsyncSession, *, job: InsuranceClauseImportJob) -> list[InsuranceClauseImportItem]:
    rows = await db.execute(
        select(InsuranceClauseImportItem)
        .where(InsuranceClauseImportItem.job_id == job.id)
        .order_by(InsuranceClauseImportItem.ordinal.asc())
    )
    return list(rows.scalars().all())


async def patch_import_item(
    db: AsyncSession,
    *,
    job: InsuranceClauseImportJob,
    item_id: uuid.UUID,
    updates: dict[str, Any],
) -> InsuranceClauseImportItem:
    item = await db.get(InsuranceClauseImportItem, item_id)
    if item is None or item.job_id != job.id:
        raise ClauseServiceError("NOT_FOUND", "Import item not found", 404)
    if job.status == "committed":
        raise ClauseServiceError("CONFLICT", "Committed job cannot be edited", 409)

    for field in (
        "review_status",
        "name",
        "category",
        "is_active",
        "applicable_main_clauses",
        "tags",
        "content",
    ):
        if field in updates and updates[field] is not None:
            setattr(item, field, updates[field])

    item.name = (item.name or "").strip()
    item.category = (item.category or "其他").strip() or "其他"
    item.content = (item.content or "").strip()
    item.normalized_name = normalize_name(item.name)
    item.content_hash_exact = hash_exact(item.content)
    item.content_hash_normalized = hash_normalized(item.content)
    duplicate = await validate_candidate(
        db,
        clause_type=item.clause_type,
        name=item.name,
        normalized_name=item.normalized_name,
        category=item.category,
        content=item.content,
        content_hash_normalized=item.content_hash_normalized,
        applicable_main_clauses=item.applicable_main_clauses or [],
    )
    item.validation_status = duplicate.validation_status
    item.duplicate_name_clause_id = duplicate.duplicate_name_clause_id
    item.duplicate_content_clause_id = duplicate.duplicate_content_clause_id
    item.warnings = duplicate.warnings
    item.errors = duplicate.errors
    item.updated_at = datetime.now(timezone.utc)
    job.status = "reviewing"
    job.updated_at = datetime.now(timezone.utc)
    await db.flush()
    return item


async def bulk_review_items(
    db: AsyncSession,
    *,
    job: InsuranceClauseImportJob,
    item_ids: list[uuid.UUID],
    review_status: str,
) -> list[InsuranceClauseImportItem]:
    if review_status not in {"approved", "rejected"}:
        raise ClauseServiceError("BAD_REVIEW_STATUS", "review_status must be approved or rejected", 400)
    items = await list_import_items(db, job=job)
    selected = [item for item in items if item.id in set(item_ids)]
    if len(selected) != len(set(item_ids)):
        raise ClauseServiceError("NOT_FOUND", "One or more import items were not found", 404)
    for item in selected:
        item.review_status = review_status
        item.updated_at = datetime.now(timezone.utc)
    job.status = "reviewing"
    job.updated_at = datetime.now(timezone.utc)
    await db.flush()
    return selected


async def commit_import_job(db: AsyncSession, *, job: InsuranceClauseImportJob, user_id: uuid.UUID) -> dict[str, Any]:
    if job.status == "committed":
        raise ClauseServiceError("CONFLICT", "Import job is already committed", 409)
    items = await list_import_items(db, job=job)
    if not items:
        raise ClauseServiceError("NO_ITEMS", "Import job has no items to commit", 409)
    undecided = [item for item in items if item.review_status not in {"approved", "rejected"}]
    if undecided:
        raise ClauseServiceError(
            "REVIEW_INCOMPLETE",
            "All import items must be approved or rejected before commit",
            409,
            {"item_ids": [str(item.id) for item in undecided]},
        )

    blocked: list[dict[str, Any]] = []
    approved = [item for item in items if item.review_status == "approved"]
    for item in approved:
        duplicate = await validate_candidate(
            db,
            clause_type=item.clause_type,
            name=item.name,
            normalized_name=item.normalized_name,
            category=item.category,
            content=item.content,
            content_hash_normalized=item.content_hash_normalized,
            applicable_main_clauses=item.applicable_main_clauses or [],
        )
        item.validation_status = duplicate.validation_status
        item.duplicate_name_clause_id = duplicate.duplicate_name_clause_id
        item.duplicate_content_clause_id = duplicate.duplicate_content_clause_id
        item.warnings = duplicate.warnings
        item.errors = duplicate.errors
        if duplicate.errors:
            blocked.append(serialize_item(item))
    if blocked:
        await db.flush()
        raise ClauseServiceError("COMMIT_BLOCKED", "Approved import items failed final validation", 409, {"blocked": blocked})

    inserted: list[InsuranceClause] = []
    job.status = "committing"
    for item in approved:
        clause = InsuranceClause(
            clause_type=item.clause_type,
            name=item.name,
            normalized_name=item.normalized_name,
            category=item.category,
            is_active=item.is_active,
            content=item.content,
            content_hash_exact=item.content_hash_exact,
            content_hash_normalized=item.content_hash_normalized,
            applicable_main_clauses=item.applicable_main_clauses or [],
            tags=item.tags or [],
            source_ref=item.source_ref or {},
            metadata_json={
                **(item.metadata_json or {}),
                "import_warnings": item.warnings or [],
            },
            imported_from_job_id=job.id,
            imported_from_item_id=item.id,
            created_by=user_id,
        )
        db.add(clause)
        inserted.append(clause)
    job.status = "committed"
    job.current_phase = "committed"
    job.completed_at = datetime.now(timezone.utc)
    job.updated_at = datetime.now(timezone.utc)
    job.summary = {
        **(job.summary or {}),
        "approved_count": len(approved),
        "rejected_count": len([item for item in items if item.review_status == "rejected"]),
    }
    await db.flush()
    return {
        "job": serialize_job(job),
        "inserted": [serialize_clause(clause, include_content=False) for clause in inserted],
    }


async def search_clauses(
    db: AsyncSession,
    *,
    q: str | None = None,
    clause_type: str | None = None,
    category: str | None = None,
    active: bool | None = True,
    limit: int = 20,
    offset: int = 0,
) -> tuple[list[InsuranceClause], int]:
    stmt = select(InsuranceClause)
    count_stmt = select(func.count()).select_from(InsuranceClause)
    conditions = []
    if q:
        like = f"%{q}%"
        normalized = f"%{normalize_name(q)}%"
        conditions.append(or_(
            InsuranceClause.name.ilike(like),
            InsuranceClause.content.ilike(like),
            InsuranceClause.normalized_name.ilike(normalized),
        ))
    if clause_type:
        conditions.append(InsuranceClause.clause_type == clause_type)
    if category:
        conditions.append(InsuranceClause.category == category)
    if active is not None:
        conditions.append(InsuranceClause.is_active == active)
    for condition in conditions:
        stmt = stmt.where(condition)
        count_stmt = count_stmt.where(condition)
    total = (await db.execute(count_stmt)).scalar_one()
    rows = await db.execute(
        stmt.order_by(InsuranceClause.updated_at.desc()).offset(max(offset, 0)).limit(min(max(limit, 1), 100))
    )
    return list(rows.scalars().all()), total


async def search_clause_candidates(
    db: AsyncSession,
    *,
    queries: list[ClauseSearchQuery],
    top_k: int = CLAUSE_SEARCH_DEFAULT_TOP_K,
    min_confidence: float = CLAUSE_SEARCH_DEFAULT_MIN_CONFIDENCE,
    active: bool | None = True,
) -> dict[str, Any]:
    stmt = select(InsuranceClause)
    if active is not None:
        stmt = stmt.where(InsuranceClause.is_active == active)
    rows = await db.execute(stmt.order_by(InsuranceClause.updated_at.desc()))
    clauses = list(rows.scalars().all())

    results: list[dict[str, Any]] = []
    for query in queries:
        scored: list[tuple[InsuranceClause, ClauseSearchScore]] = []
        for clause in clauses:
            score = score_clause_search_candidate(query, clause)
            if score.confidence >= min_confidence:
                scored.append((clause, score))
        scored.sort(key=lambda item: item[1].confidence, reverse=True)
        candidates = [
            serialize_clause_search_candidate(clause, score, rank=index + 1)
            for index, (clause, score) in enumerate(scored[:top_k])
        ]
        result: dict[str, Any] = {
            "query": {
                "name": query.name,
                "content": query.content,
                "clause_type": query.clause_type,
                "category": query.category,
            },
            "candidates": candidates,
        }
        if not candidates:
            result["warnings"] = [{
                "code": "no_candidate_above_threshold",
                "message": "No clause candidates met min_confidence.",
            }]
        results.append(result)
    return {
        "results": results,
        "meta": {
            "query_count": len(queries),
            "top_k": top_k,
            "min_confidence": min_confidence,
            "requested_min_confidence": min_confidence,
            "effective_min_confidence": min_confidence,
            "candidate_pool_size": len(clauses),
        },
        "warnings": [
            {
                "code": "low_confidence_threshold",
                "message": "Low min_confidence may return weak candidates and increase context usage.",
                "requested_min_confidence": min_confidence,
                "recommended_min_confidence": CLAUSE_SEARCH_LOW_CONFIDENCE_WARNING_THRESHOLD,
            }
        ] if min_confidence < CLAUSE_SEARCH_LOW_CONFIDENCE_WARNING_THRESHOLD else [],
    }


def serialize_clause_search_candidate(
    clause: InsuranceClause,
    score: ClauseSearchScore,
    *,
    rank: int,
) -> dict[str, Any]:
    content = clause.content or ""
    truncated = len(content) > CLAUSE_SEARCH_MAX_CONTENT_CHARS
    if truncated:
        content_value = content[:CLAUSE_SEARCH_MAX_CONTENT_CHARS]
    else:
        content_value = content
    return {
        "clause_id": str(clause.id),
        "name": clause.name,
        "clause_type": clause.clause_type,
        "category": clause.category,
        "is_active": clause.is_active,
        "confidence": score.confidence,
        "rank": rank,
        "match_reasons": score.match_reasons,
        "content": content_value,
        "content_truncated": truncated,
        "content_length": len(content),
        "source_ref": clause.source_ref or {},
        "tags": clause.tags or [],
    }


async def update_clause(db: AsyncSession, *, clause: InsuranceClause, updates: dict[str, Any]) -> InsuranceClause:
    if "is_active" in updates and updates["is_active"] is not None:
        clause.is_active = bool(updates["is_active"])
    if "tags" in updates and updates["tags"] is not None:
        clause.tags = updates["tags"]
    if "metadata_json" in updates and updates["metadata_json"] is not None:
        clause.metadata_json = updates["metadata_json"]
    clause.updated_at = datetime.now(timezone.utc)
    await db.flush()
    return clause
