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

from agent.run_models import AgentRun
from agent.scheduler import enqueue_start
from core.config import settings
from session import service as session_svc
from workspace.manager import get_session_dir

from .models import InsuranceClause, InsuranceClauseImportItem, InsuranceClauseImportJob
from .preprocess import preprocess_import_job_sources


CLAUSE_TYPES = {"main", "additional"}
CATEGORIES = {"企业财产险", "工程险", "责任险", "其他"}
CLAUSE_UPDATE_FIELDS = {
    "clause_type",
    "category",
    "is_active",
    "applicable_main_clauses",
    "tags",
    "metadata_json",
}
BULK_CLAUSE_UPDATE_FIELDS = {
    "clause_type",
    "category",
    "applicable_main_clauses",
    "is_active",
    "tags",
}
IMPORT_ITEM_BULK_UPDATE_FIELDS = {
    "clause_type",
    "category",
    "applicable_main_clauses",
    "is_active",
    "tags",
}
EXTENSION_NAME = "agentd-insurance-clauses"
IMPORT_AGENT_ID = "clause_importer"
IMPORT_ALLOWED_TOOLS = [
    "list_dir",
    "file_read",
    "clause_atom_emit_batch",
]
IMPORT_DIRECT_SOURCE_LIMIT = 30
IMPORT_CHUNK_FORCE_SOURCE_LIMIT = 50
IMPORT_CHUNK_TEXT_FORCE_CHARS = 120000
IMPORT_DEFAULT_CHUNK_SIZE = 25
IMPORT_LONG_SOURCE_CHUNK_SIZE = 15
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


def _load_agent_manifest(preprocessing: dict[str, Any]) -> dict[str, Any]:
    manifest_path = preprocessing.get("manifest_path")
    if not manifest_path:
        return {}
    try:
        return json.loads(Path(str(manifest_path)).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _source_ids_from_manifest(preprocessing: dict[str, Any]) -> list[str]:
    manifest = _load_agent_manifest(preprocessing)
    files = manifest.get("files") if isinstance(manifest, dict) else []
    source_ids = [
        str(entry.get("source_id"))
        for entry in files
        if isinstance(entry, dict) and entry.get("source_id")
    ]
    return source_ids


def _source_range_label(source_ids: list[str]) -> str:
    if not source_ids:
        return ""
    if len(source_ids) == 1:
        return source_ids[0]
    return f"{source_ids[0]}-{source_ids[-1]}"


def _chunk_source_ids(source_ids: list[str], *, chunk_size: int) -> list[list[str]]:
    return [
        source_ids[index:index + chunk_size]
        for index in range(0, len(source_ids), chunk_size)
    ]


def _build_import_pipeline(preprocessing: dict[str, Any], artifact_root: str) -> dict[str, Any]:
    source_ids = _source_ids_from_manifest(preprocessing)
    source_count = int(preprocessing.get("source_count") or len(source_ids))
    total_text_chars = int(preprocessing.get("total_text_chars") or 0)
    max_source_text_chars = int(preprocessing.get("max_source_text_chars") or 0)
    force_chunk = (
        source_count > IMPORT_CHUNK_FORCE_SOURCE_LIMIT
        or total_text_chars >= IMPORT_CHUNK_TEXT_FORCE_CHARS
    )
    mode = "forced_chunk" if force_chunk else "direct"
    chunk_size = IMPORT_DEFAULT_CHUNK_SIZE
    if force_chunk and max_source_text_chars >= 30000:
        chunk_size = IMPORT_LONG_SOURCE_CHUNK_SIZE
    chunks: list[dict[str, Any]] = []
    if force_chunk:
        for index, chunk_ids in enumerate(_chunk_source_ids(source_ids, chunk_size=chunk_size), start=1):
            chunks.append({
                "index": index,
                "source_ids": chunk_ids,
                "source_range": _source_range_label(chunk_ids),
                "artifact_path": str(Path(artifact_root) / f"clause_atoms_part_{index:03d}.json"),
                "status": "pending",
                "item_count": 0,
            })
    return {
        "mode": mode,
        "chunk_size": chunk_size if force_chunk else None,
        "source_count": source_count,
        "total_text_chars": total_text_chars,
        "max_source_text_chars": max_source_text_chars,
        "avg_source_text_chars": int(preprocessing.get("avg_source_text_chars") or 0),
        "large_source_ids": list(preprocessing.get("large_source_ids") or []),
        "chunk_count": len(chunks),
        "current_chunk_index": 1 if chunks else None,
        "completed_chunks": [],
        "failed_chunks": [],
        "chunks": chunks,
    }


def _refresh_preprocessing_paths(job: InsuranceClauseImportJob) -> None:
    summary = dict(job.summary or {})
    preprocessing = dict(summary.get("preprocessing") or {})
    if not preprocessing:
        return
    source_dir = Path(job.artifact_root) / "preprocessed_sources"
    preprocessing["source_dir"] = str(source_dir)
    preprocessing["manifest_path"] = str(source_dir / "manifest.json")
    preprocessing["system_manifest_path"] = str(source_dir / "manifest.system.json")
    _rewrite_preprocessing_manifest_paths(source_dir)
    summary["preprocessing"] = preprocessing
    pipeline = dict(summary.get("import_pipeline") or {})
    chunks = []
    for chunk in pipeline.get("chunks") or []:
        if not isinstance(chunk, dict):
            continue
        index = int(chunk.get("index") or len(chunks) + 1)
        chunks.append({
            **chunk,
            "artifact_path": str(Path(job.artifact_root) / f"clause_atoms_part_{index:03d}.json"),
        })
    if pipeline:
        pipeline["chunks"] = chunks
        summary["import_pipeline"] = pipeline
    job.summary = summary


def _rewrite_preprocessing_manifest_paths(source_dir: Path) -> None:
    """Refresh manifest paths after artifacts are copied into a new session.

    Forced-chunk imports create a fresh internal session per batch. The artifact
    directory is copied forward, so manifest files can contain absolute
    normalized paths from a previous session. Rewrite them to the current
    artifact root before the next import agent reads them.
    """
    for manifest_name in ("manifest.json", "manifest.system.json"):
        manifest_path = source_dir / manifest_name
        if not manifest_path.exists():
            continue
        try:
            payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        files = payload.get("files")
        if not isinstance(files, list):
            continue
        changed = False
        for entry in files:
            if not isinstance(entry, dict) or not entry.get("source_id"):
                continue
            candidate = source_dir / f"{entry['source_id']}.md"
            if candidate.exists() and entry.get("normalized_text_path") != str(candidate):
                entry["normalized_text_path"] = str(candidate)
                changed = True
        if changed:
            manifest_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _current_import_chunk(job: InsuranceClauseImportJob) -> dict[str, Any] | None:
    pipeline = (job.summary or {}).get("import_pipeline") or {}
    current_index = pipeline.get("current_chunk_index")
    if current_index is None:
        return None
    for chunk in pipeline.get("chunks") or []:
        if isinstance(chunk, dict) and int(chunk.get("index") or 0) == int(current_index):
            return chunk
    return None


def _build_import_user_message(
    *,
    job: InsuranceClauseImportJob,
    preprocessing: dict[str, Any],
    pipeline: dict[str, Any],
    chunk: dict[str, Any] | None = None,
) -> str:
    artifact_path = str(Path(job.artifact_root) / "clause_atoms.json")
    lines = [
        "Import insurance clauses from normalized source bundle.",
        "",
        f"manifest_path: {preprocessing['manifest_path']}",
        f"source_dir: {preprocessing['source_dir']}",
        f"artifact_path: {artifact_path if chunk is None else chunk['artifact_path']}",
        f"source_count: {preprocessing.get('source_count', 0)}",
        f"total_text_chars: {preprocessing.get('total_text_chars', 0)}",
        f"max_source_text_chars: {preprocessing.get('max_source_text_chars', 0)}",
        f"avg_source_text_chars: {preprocessing.get('avg_source_text_chars', 0)}",
    ]
    large_source_ids = preprocessing.get("large_source_ids") or []
    if large_source_ids:
        lines.append(f"large_source_ids: {', '.join(map(str, large_source_ids))}")
    if chunk is not None:
        lines.extend([
            "",
            "mode: forced_chunk",
            f"chunk_index: {chunk['index']}",
            f"chunk_count: {pipeline.get('chunk_count', 0)}",
            f"chunk_source_range: {chunk.get('source_range', '')}",
            f"chunk_source_ids: {', '.join(chunk.get('source_ids') or [])}",
            "",
            "Read manifest first, then read only the chunk_source_ids listed above.",
            "Use clause_atom_emit_batch with job_id and chunk_index to submit extracted atom fields.",
            "Do not write clause_atoms_part_NNN.json or clause_atoms.json directly.",
            "Do not include full clause content; the system fills content from normalized sources.",
            "After clause_atom_emit_batch accepts this chunk, stop.",
            "Do not read original uploads.",
        ])
    else:
        lines.extend([
            "",
            "Read manifest first. Estimate task size before reading all sources.",
            "Use clause_atom_emit_batch with job_id to submit extracted atom fields.",
            "Do not write clause_atoms.json directly.",
            "Do not include full clause content; the system fills content from normalized sources.",
            "Do not read original uploads.",
        ])
    return "\n".join(lines)


async def _enqueue_import_agent_run(
    db: AsyncSession,
    *,
    job: InsuranceClauseImportJob,
    user_id: uuid.UUID,
    user_root: str,
    model_id: str | None = None,
) -> AgentRun:
    model_id = model_id or settings.default_model_id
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
    _refresh_preprocessing_paths(job)

    summary = dict(job.summary or {})
    preprocessing = dict(summary.get("preprocessing") or {})
    pipeline = dict(summary.get("import_pipeline") or {})
    chunk = _current_import_chunk(job) if pipeline.get("mode") == "forced_chunk" else None
    user_message = _build_import_user_message(
        job=job,
        preprocessing=preprocessing,
        pipeline=pipeline,
        chunk=chunk,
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
    return run


async def maybe_auto_ingest_import_job(
    db: AsyncSession,
    *,
    job: InsuranceClauseImportJob,
    user_id: uuid.UUID | None = None,
    user_root: str | None = None,
) -> InsuranceClauseImportJob:
    """Advance a completed import-agent run into deterministic artifact ingest.

    The import agent only needs to write ``clause_atoms.json``. This polling
    hook keeps the DB transition deterministic even when local models forget
    to call the compatibility ingest tool.
    """
    if job.status != "running" or not job.agent_run_id:
        return job

    run = await db.get(AgentRun, job.agent_run_id)
    if run is None or run.status not in {"completed", "failed", "cancelled"}:
        return job

    summary = {
        **(job.summary or {}),
        "agent_run_status": run.status,
        "auto_ingest_attempted": True,
    }
    job.summary = summary
    pipeline = dict(summary.get("import_pipeline") or {})
    if pipeline.get("mode") == "forced_chunk":
        chunk_result = await _advance_forced_chunk_import(
            db,
            job=job,
            run=run,
            user_id=user_id,
            user_root=user_root,
        )
        if chunk_result:
            return job

    try:
        await ingest_clause_atoms(db, job=job)
        if run.status != "completed":
            job.summary = {
                **(job.summary or {}),
                "agent_run_status": run.status,
                "artifact_available": True,
                "artifact_ingested_after_failed_run": True,
            }
    except ClauseServiceError as exc:
        if run.status == "completed" and exc.code == "INVALID_ARTIFACT":
            job.status = "artifact_invalid"
        elif exc.code == "INVALID_ARTIFACT":
            job.status = "artifact_invalid"
        else:
            job.status = "extraction_failed"
        job.current_phase = job.status
        base_error = exc.message
        if run.status != "completed" and exc.code == "NOT_FOUND":
            base_error = run.error or exc.message
        job.error = _user_artifact_error(base_error)
        job.summary = {
            **summary,
            "artifact_path": str(Path(job.artifact_root) / "clause_atoms.json"),
            "artifact_available": exc.code != "NOT_FOUND",
            "artifact_validation_error": job.error,
        }
        job.completed_at = datetime.now(timezone.utc)
        job.updated_at = datetime.now(timezone.utc)
        await db.flush()
    return job


async def _advance_forced_chunk_import(
    db: AsyncSession,
    *,
    job: InsuranceClauseImportJob,
    run: AgentRun,
    user_id: uuid.UUID | None,
    user_root: str | None,
) -> bool:
    summary = dict(job.summary or {})
    pipeline = dict(summary.get("import_pipeline") or {})
    chunk = _current_import_chunk(job)
    if not chunk:
        return False

    part_path = Path(str(chunk.get("artifact_path") or ""))
    try:
        part_payload = _load_clause_artifact_payload(part_path, expected_name=part_path.name)
    except ClauseServiceError as exc:
        completed_chunks = list(pipeline.get("completed_chunks") or [])
        failed_chunks = list(pipeline.get("failed_chunks") or [])
        failed_chunks = [*failed_chunks, {
            "index": chunk.get("index"),
            "source_range": chunk.get("source_range"),
            "artifact_path": str(part_path),
            "error": exc.message,
            "agent_run_status": run.status,
        }]
        pipeline["failed_chunks"] = failed_chunks
        _replace_pipeline_chunk(pipeline, chunk.get("index"), {
            **chunk,
            "status": "failed",
            "error": exc.message,
            "agent_run_status": run.status,
        })
        summary["import_pipeline"] = pipeline
        job.summary = summary
        job.status = "partial_artifacts_ready" if completed_chunks else "extraction_failed"
        job.current_phase = "extraction_partial" if completed_chunks else "extraction_failed"
        job.error = _user_artifact_error(exc.message if run.status == "completed" else (run.error or exc.message))
        job.completed_at = datetime.now(timezone.utc)
        job.updated_at = datetime.now(timezone.utc)
        await db.flush()
        return True

    source_summary = part_payload.get("source_summary") if isinstance(part_payload.get("source_summary"), dict) else {}
    emitted_source_ids = {
        str(source_id)
        for source_id in (source_summary.get("emitted_source_ids") or [])
    }
    expected_source_ids = {
        str(source_id)
        for source_id in (chunk.get("source_ids") or [])
    }
    missing_source_ids = sorted(expected_source_ids - emitted_source_ids) if emitted_source_ids else []
    if missing_source_ids:
        completed_chunks = list(pipeline.get("completed_chunks") or [])
        failed_chunks = [*list(pipeline.get("failed_chunks") or []), {
            "index": chunk.get("index"),
            "source_range": chunk.get("source_range"),
            "artifact_path": str(part_path),
            "missing_source_ids": missing_source_ids,
            "agent_run_status": run.status,
        }]
        pipeline["failed_chunks"] = failed_chunks
        _replace_pipeline_chunk(pipeline, chunk.get("index"), {
            **chunk,
            "status": "partial",
            "missing_source_ids": missing_source_ids,
            "agent_run_status": run.status,
        })
        summary["import_pipeline"] = pipeline
        job.summary = summary
        job.status = "partial_artifacts_ready" if completed_chunks else "extraction_failed"
        job.current_phase = "extraction_partial" if completed_chunks else "extraction_failed"
        job.error = f"Chunk {chunk.get('index')} is missing emitted sources: {', '.join(missing_source_ids[:10])}"
        job.completed_at = datetime.now(timezone.utc)
        job.updated_at = datetime.now(timezone.utc)
        await db.flush()
        return True

    item_count = len(part_payload.get("items") or [])
    completed_entry = {
        "index": chunk.get("index"),
        "source_range": chunk.get("source_range"),
        "artifact_path": str(part_path),
        "item_count": item_count,
        "agent_run_status": run.status,
    }
    completed_chunks = [
        entry for entry in pipeline.get("completed_chunks") or []
        if int(entry.get("index") or 0) != int(chunk.get("index") or 0)
    ]
    completed_chunks.append(completed_entry)
    completed_chunks.sort(key=lambda entry: int(entry.get("index") or 0))
    pipeline["completed_chunks"] = completed_chunks
    _replace_pipeline_chunk(pipeline, chunk.get("index"), {
        **chunk,
        "status": "completed",
        "item_count": item_count,
        "agent_run_status": run.status,
    })
    next_chunk = _next_pending_chunk(pipeline)
    summary["import_pipeline"] = pipeline
    job.summary = summary

    if next_chunk:
        pipeline["current_chunk_index"] = next_chunk["index"]
        _replace_pipeline_chunk(pipeline, next_chunk["index"], {
            **next_chunk,
            "status": "queued",
        })
        summary["import_pipeline"] = pipeline
        job.summary = summary
        if user_id is None or user_root is None:
            job.status = "partial_artifacts_ready"
            job.current_phase = "partial_artifacts_ready"
            job.error = "Partial artifacts are ready; open the import job as an admin to continue remaining chunks."
            job.updated_at = datetime.now(timezone.utc)
            await db.flush()
            return True
        await _enqueue_import_agent_run(
            db,
            job=job,
            user_id=user_id,
            user_root=user_root,
            model_id=(run.payload or {}).get("model_id") if hasattr(run, "payload") else None,
        )
        job.status = "running"
        job.current_phase = "agent_running"
        job.error = None
        job.updated_at = datetime.now(timezone.utc)
        await db.flush()
        return True

    pipeline["current_chunk_index"] = None
    summary["import_pipeline"] = pipeline
    job.summary = summary
    job.current_phase = "merging_artifacts"
    job.updated_at = datetime.now(timezone.utc)
    await db.flush()
    try:
        await ingest_clause_atoms(db, job=job)
        job.summary = {
            **(job.summary or {}),
            "agent_run_status": run.status,
            "artifact_ingested_after_failed_run": run.status != "completed",
        }
        await db.flush()
    except ClauseServiceError as exc:
        job.status = "artifact_invalid" if exc.code == "INVALID_ARTIFACT" else "extraction_failed"
        job.current_phase = job.status
        job.error = _user_artifact_error(exc.message)
        job.summary = {
            **(job.summary or {}),
            "artifact_validation_error": job.error,
        }
        job.completed_at = datetime.now(timezone.utc)
        job.updated_at = datetime.now(timezone.utc)
        await db.flush()
    return True


def _replace_pipeline_chunk(pipeline: dict[str, Any], index: Any, updated: dict[str, Any]) -> None:
    chunks = []
    for chunk in pipeline.get("chunks") or []:
        if isinstance(chunk, dict) and int(chunk.get("index") or 0) == int(index or 0):
            chunks.append(updated)
        else:
            chunks.append(chunk)
    pipeline["chunks"] = chunks


def _next_pending_chunk(pipeline: dict[str, Any]) -> dict[str, Any] | None:
    for chunk in pipeline.get("chunks") or []:
        if isinstance(chunk, dict) and chunk.get("status") in {"pending", "queued"}:
            completed = {
                int(entry.get("index") or 0)
                for entry in pipeline.get("completed_chunks") or []
                if isinstance(entry, dict)
            }
            if int(chunk.get("index") or 0) not in completed:
                return chunk
    return None


def _manifest_sources_by_id(job: InsuranceClauseImportJob) -> dict[str, dict[str, Any]]:
    preprocessing = (job.summary or {}).get("preprocessing") or {}
    manifest = _load_agent_manifest(preprocessing)
    files = manifest.get("files") if isinstance(manifest, dict) else []
    return {
        str(entry["source_id"]): entry
        for entry in files
        if isinstance(entry, dict) and entry.get("source_id")
    }


def _current_allowed_emit_source_ids(job: InsuranceClauseImportJob, chunk_index: int | None) -> tuple[set[str], dict[str, Any] | None]:
    pipeline = (job.summary or {}).get("import_pipeline") or {}
    if pipeline.get("mode") == "forced_chunk":
        if chunk_index is None:
            return set(), None
        current_index = int(pipeline.get("current_chunk_index") or 0)
        if int(chunk_index) != current_index:
            return set(), None
        for chunk in pipeline.get("chunks") or []:
            if isinstance(chunk, dict) and int(chunk.get("index") or 0) == current_index:
                return {str(source_id) for source_id in (chunk.get("source_ids") or [])}, chunk
        return set(), None
    return set(_manifest_sources_by_id(job).keys()), None


def _emit_store_path(job: InsuranceClauseImportJob, chunk_index: int | None) -> Path:
    store_dir = Path(job.artifact_root) / "emit_store"
    store_dir.mkdir(parents=True, exist_ok=True)
    if chunk_index:
        return store_dir / f"chunk_{int(chunk_index):03d}.json"
    return store_dir / "direct.json"


def _emit_artifact_path(job: InsuranceClauseImportJob, chunk_index: int | None) -> Path:
    if chunk_index:
        return Path(job.artifact_root) / f"clause_atoms_part_{int(chunk_index):03d}.json"
    return Path(job.artifact_root) / "clause_atoms.json"


def _load_emit_store(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"schema_version": "insurance_clause_emit_store.v1", "sources": {}}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"schema_version": "insurance_clause_emit_store.v1", "sources": {}}
    if not isinstance(payload, dict) or not isinstance(payload.get("sources"), dict):
        return {"schema_version": "insurance_clause_emit_store.v1", "sources": {}}
    return payload


def _source_text_from_manifest_entry(job: InsuranceClauseImportJob, entry: dict[str, Any]) -> tuple[str, Path]:
    artifact_root = Path(job.artifact_root).resolve()
    source_id = str(entry.get("source_id") or "").strip()
    current_path = artifact_root / "preprocessed_sources" / f"{source_id}.md" if source_id else None
    if current_path and current_path.exists():
        path = current_path.resolve()
    else:
        raw_path = entry.get("normalized_text_path")
        if not raw_path:
            raise ClauseServiceError("SOURCE_NOT_FOUND", "normalized_text_path is missing", 400)
        path = Path(str(raw_path)).resolve()
    try:
        path.relative_to(artifact_root)
    except ValueError as exc:
        raise ClauseServiceError("BAD_SOURCE_PATH", "normalized source path must stay inside artifact root", 400) from exc
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ClauseServiceError("SOURCE_NOT_FOUND", f"normalized source not found: {entry.get('source_id')}", 404) from exc
    return _strip_source_frontmatter(text), path


def _strip_source_frontmatter(text: str) -> str:
    if not text.startswith("---\n"):
        return text.strip()
    marker = "\n---\n"
    end = text.find(marker, 4)
    if end == -1:
        return text.strip()
    return text[end + len(marker):].strip()


def _normalize_emit_atom(
    *,
    job: InsuranceClauseImportJob,
    source_id: str,
    raw: dict[str, Any],
    source_entry: dict[str, Any],
) -> dict[str, Any]:
    content, normalized_path = _source_text_from_manifest_entry(job, source_entry)
    clause_type = str(raw.get("clause_type") or "").strip()
    name = str(raw.get("name") or "").strip()
    category = str(raw.get("category") or "其他").strip() or "其他"
    if clause_type not in CLAUSE_TYPES:
        raise ClauseServiceError("BAD_CLAUSE_TYPE", "clause_type must be main or additional", 400)
    if not name:
        raise ClauseServiceError("BAD_EMIT_ITEM", "name is required", 400)
    if category not in CATEGORIES:
        raise ClauseServiceError("BAD_CATEGORY", "险类只支持：企业财产险、工程险、责任险、其他", 400)
    metadata = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
    metadata = {
        **metadata,
        "source_id": source_id,
        "original_filename": source_entry.get("original_filename"),
    }
    return {
        "source_id": source_id,
        "clause_type": clause_type,
        "name": name,
        "category": category,
        "is_active": bool(raw.get("is_active", True)),
        "content": content,
        "applicable_main_clauses": raw.get("applicable_main_clauses") if isinstance(raw.get("applicable_main_clauses"), list) else [],
        "tags": raw.get("tags") if isinstance(raw.get("tags"), list) else [],
        "source_ref": {
            "file": str(normalized_path),
            "section": source_id,
        },
        "metadata": metadata,
    }


def _artifact_from_emit_store(
    *,
    job: InsuranceClauseImportJob,
    store: dict[str, Any],
    chunk_index: int | None,
) -> tuple[Path, dict[str, Any]]:
    source_map = _manifest_sources_by_id(job)
    emitted_source_ids: list[str] = []
    files: list[str] = []
    items: list[dict[str, Any]] = []
    sources = store.get("sources") if isinstance(store.get("sources"), dict) else {}
    for source_id in sorted(sources):
        source_payload = sources[source_id]
        if not isinstance(source_payload, dict):
            continue
        source_items = source_payload.get("items") if isinstance(source_payload.get("items"), list) else []
        if not source_items:
            continue
        emitted_source_ids.append(source_id)
        entry = source_map.get(source_id) or {}
        if entry.get("original_filename"):
            files.append(str(entry["original_filename"]))
        for item in source_items:
            if not isinstance(item, dict):
                continue
            item_payload = {key: value for key, value in item.items() if key != "source_id"}
            items.append(item_payload)
    artifact = {
        "schema_version": "insurance_clauses.v1",
        "source_summary": {
            "files": _dedupe_preserve_order(files),
            "importability": "importable" if items else "not_importable",
            "notes": [],
            "emitted_source_ids": emitted_source_ids,
            "emit_store_path": str(_emit_store_path(job, chunk_index)),
        },
        "items": items,
    }
    artifact_path = _emit_artifact_path(job, chunk_index)
    artifact_path.write_text(json.dumps(artifact, ensure_ascii=False, indent=2), encoding="utf-8")
    return artifact_path, artifact


async def emit_clause_atom_batch(
    db: AsyncSession,
    *,
    job: InsuranceClauseImportJob,
    chunk_index: int | None,
    items: list[Any],
) -> dict[str, Any]:
    if not isinstance(items, list):
        raise ClauseServiceError("BAD_EMIT_BATCH", "items must be a list", 400)
    source_map = _manifest_sources_by_id(job)
    allowed_source_ids, chunk = _current_allowed_emit_source_ids(job, chunk_index)
    if not allowed_source_ids:
        return {
            "accepted": 0,
            "already_accepted": 0,
            "conflicts": [],
            "rejected": [{"source_id": None, "error": "No active import chunk accepts emitted atoms."}],
            "artifact_items": 0,
            "artifact_path": str(_emit_artifact_path(job, chunk_index)),
        }
    store_path = _emit_store_path(job, chunk_index)
    store = _load_emit_store(store_path)
    sources = store.setdefault("sources", {})
    accepted = 0
    already_accepted = 0
    rejected: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    grouped: dict[str, list[dict[str, Any]]] = {}

    for raw in items:
        if not isinstance(raw, dict):
            rejected.append({"source_id": None, "error": "item must be an object"})
            continue
        source_id = str(raw.get("source_id") or "").strip()
        if not source_id:
            rejected.append({"source_id": None, "error": "source_id is required"})
            continue
        if source_id not in allowed_source_ids:
            rejected.append({"source_id": source_id, "error": f"{source_id} is outside current chunk"})
            continue
        source_entry = source_map.get(source_id)
        if not source_entry:
            rejected.append({"source_id": source_id, "error": f"{source_id} is not in manifest"})
            continue
        try:
            atom = _normalize_emit_atom(
                job=job,
                source_id=source_id,
                raw=raw,
                source_entry=source_entry,
            )
        except ClauseServiceError as exc:
            rejected.append({"source_id": source_id, "error": exc.message})
            continue
        grouped.setdefault(source_id, []).append(atom)

    for source_id, source_items in grouped.items():
        existing = sources.get(source_id)
        if isinstance(existing, dict) and isinstance(existing.get("items"), list):
            if existing["items"] == source_items:
                already_accepted += len(source_items)
            else:
                conflicts.append({
                    "source_id": source_id,
                    "error": "source_id already emitted with different fields",
                })
            continue
        sources[source_id] = {
            "source_id": source_id,
            "items": source_items,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        accepted += len(source_items)

    store_path.write_text(json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8")
    artifact_path, artifact = _artifact_from_emit_store(job=job, store=store, chunk_index=chunk_index)
    missing_source_ids = sorted(allowed_source_ids - set((artifact.get("source_summary") or {}).get("emitted_source_ids") or []))
    summary = {
        **(job.summary or {}),
        "emit": {
            **((job.summary or {}).get("emit") or {}),
            str(chunk_index or "direct"): {
                "store_path": str(store_path),
                "artifact_path": str(artifact_path),
                "accepted": accepted,
                "already_accepted": already_accepted,
                "rejected": rejected,
                "conflicts": conflicts,
                "artifact_items": len(artifact.get("items") or []),
                "missing_source_ids": missing_source_ids,
            },
        },
    }
    if chunk is not None:
        pipeline = dict(summary.get("import_pipeline") or {})
        _replace_pipeline_chunk(pipeline, chunk_index, {
            **chunk,
            "status": "emitting",
            "artifact_path": str(artifact_path),
            "artifact_items": len(artifact.get("items") or []),
            "missing_source_ids": missing_source_ids,
        })
        summary["import_pipeline"] = pipeline
    job.summary = summary
    job.updated_at = datetime.now(timezone.utc)
    await db.flush()
    return {
        "accepted": accepted,
        "already_accepted": already_accepted,
        "conflicts": conflicts,
        "rejected": rejected,
        "artifact_items": len(artifact.get("items") or []),
        "artifact_path": str(artifact_path),
        "missing_source_ids": missing_source_ids,
    }


async def start_import_job(
    db: AsyncSession,
    *,
    job: InsuranceClauseImportJob,
    user_id: uuid.UUID,
    user_root: str,
) -> InsuranceClauseImportJob:
    if job.status not in {"uploaded", "waiting_user", "extraction_failed", "artifact_invalid"}:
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
    job.current_phase = "preprocessing_sources"
    job.updated_at = datetime.now(timezone.utc)
    preprocessing = await preprocess_import_job_sources(job)
    if preprocessing["status"] == "failed":
        job.status = "extraction_failed"
        job.current_phase = "preprocessing_failed"
        job.error = "Uploaded files could not be converted into normalized sources."
        job.completed_at = datetime.now(timezone.utc)
        await db.flush()
        return job

    pipeline = _build_import_pipeline(preprocessing, job.artifact_root)
    if pipeline["mode"] == "forced_chunk":
        first_chunk = pipeline["chunks"][0] if pipeline["chunks"] else None
        if first_chunk:
            first_chunk["status"] = "queued"
        pipeline["current_chunk_index"] = first_chunk["index"] if first_chunk else None
    job.summary = {
        **(job.summary or {}),
        "import_pipeline": pipeline,
    }
    chunk = _current_import_chunk(job) if pipeline["mode"] == "forced_chunk" else None
    user_message = _build_import_user_message(
        job=job,
        preprocessing=preprocessing,
        pipeline=pipeline,
        chunk=chunk,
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


def _load_clause_artifact_payload(path: Path, *, expected_name: str = "clause_atoms.json") -> dict[str, Any]:
    if not path.exists():
        raise ClauseServiceError("NOT_FOUND", f"{expected_name} not found", 404)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ClauseServiceError("INVALID_ARTIFACT", f"Invalid clause artifact: {exc}", 400) from exc
    if payload.get("schema_version") != "insurance_clauses.v1":
        raise ClauseServiceError("INVALID_ARTIFACT", "Unsupported clause artifact schema_version", 400)
    raw_items = payload.get("items")
    if raw_items is not None and not isinstance(raw_items, list):
        raise ClauseServiceError("INVALID_ARTIFACT", "items must be a list", 400)
    return payload


def _part_artifact_paths(job: InsuranceClauseImportJob) -> list[Path]:
    artifact_root = Path(job.artifact_root)
    return sorted(artifact_root.glob("clause_atoms_part_*.json"))


def _merge_part_artifacts(job: InsuranceClauseImportJob, part_paths: list[Path]) -> tuple[Path, dict[str, Any]]:
    if not part_paths:
        raise ClauseServiceError("NOT_FOUND", "clause_atoms.json not found", 404)
    merged_files: list[str] = []
    merged_notes: list[Any] = []
    merged_items: list[Any] = []
    importability = "importable"
    part_summaries: list[dict[str, Any]] = []
    for ordinal, part_path in enumerate(part_paths, start=1):
        payload = _load_clause_artifact_payload(part_path, expected_name=part_path.name)
        source_summary = payload.get("source_summary") if isinstance(payload.get("source_summary"), dict) else {}
        part_importability = source_summary.get("importability", "importable")
        if part_importability == "not_importable" and not payload.get("items"):
            importability = "not_importable" if importability != "importable" else importability
        files = source_summary.get("files") if isinstance(source_summary.get("files"), list) else []
        notes = source_summary.get("notes") if isinstance(source_summary.get("notes"), list) else []
        merged_files.extend(str(item) for item in files)
        merged_notes.extend(notes)
        items = payload.get("items") if isinstance(payload.get("items"), list) else []
        merged_items.extend(items)
        part_summaries.append({
            "index": ordinal,
            "artifact_path": str(part_path),
            "item_count": len(items),
            "importability": part_importability,
        })
    if merged_items:
        importability = "importable"
    merged_payload = {
        "schema_version": "insurance_clauses.v1",
        "source_summary": {
            "files": _dedupe_preserve_order(merged_files),
            "importability": importability,
            "notes": merged_notes,
            "merged_from_part_artifacts": [str(path) for path in part_paths],
        },
        "items": merged_items,
    }
    final_path = Path(job.artifact_root) / "clause_atoms.json"
    final_path.write_text(json.dumps(merged_payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return final_path, {
        "merged_part_count": len(part_paths),
        "merged_item_count": len(merged_items),
        "part_artifacts": part_summaries,
    }


def _dedupe_preserve_order(values: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        result.append(value)
    return result


async def ingest_clause_atoms(
    db: AsyncSession,
    *,
    job: InsuranceClauseImportJob,
    artifact_path: str | None = None,
) -> dict[str, Any]:
    if job.status == "committed":
        raise ClauseServiceError("CONFLICT", "Committed job cannot be re-ingested", 409)
    if job.status == "cancelled":
        raise ClauseServiceError("CONFLICT", "Cancelled job cannot be ingested", 409)

    path = _resolve_artifact_path(job, artifact_path)
    merge_summary: dict[str, Any] = {}
    if not path.exists() and artifact_path is None:
        path, merge_summary = _merge_part_artifacts(job, _part_artifact_paths(job))
    payload = _load_clause_artifact_payload(path, expected_name=path.name)

    source_summary = payload.get("source_summary") or {}
    importability = source_summary.get("importability", "importable")
    await db.execute(delete(InsuranceClauseImportItem).where(InsuranceClauseImportItem.job_id == job.id))
    if importability == "not_importable":
        job.status = "not_importable"
        job.current_phase = "not_importable"
        job.summary = {
            **(job.summary or {}),
            "source_summary": source_summary,
            "artifact_path": str(path),
            **merge_summary,
        }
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
        **(job.summary or {}),
        "source_summary": source_summary,
        "artifact_path": str(path),
        "item_count": len(items),
        **merge_summary,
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
        warnings.append({"code": "unknown_category", "message": "险类不在当前预设范围内，请确认是否归为“其他”。"})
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
        "clause_type",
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
    item.clause_type = _validate_clause_type(item.clause_type)
    item.category = (item.category or "其他").strip() or "其他"
    _validate_category(item.category)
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


async def bulk_update_import_items(
    db: AsyncSession,
    *,
    job: InsuranceClauseImportJob,
    item_ids: list[uuid.UUID],
    updates: dict[str, Any],
) -> list[InsuranceClauseImportItem]:
    if job.status == "committed":
        raise ClauseServiceError("CONFLICT", "Committed job cannot be edited", 409)
    if not item_ids:
        raise ClauseServiceError("BAD_REQUEST", "item_ids cannot be empty", 400)
    cleaned = _clean_updates(updates, allowed_fields=IMPORT_ITEM_BULK_UPDATE_FIELDS)

    items = await list_import_items(db, job=job)
    selected_ids = set(item_ids)
    selected = [item for item in items if item.id in selected_ids]
    missing = [str(item_id) for item_id in selected_ids - {item.id for item in selected}]
    if missing:
        raise ClauseServiceError("NOT_FOUND", "One or more import items were not found", 404, {"missing_item_ids": missing})

    for item in selected:
        for field, value in cleaned.items():
            setattr(item, field, value)
        item.clause_type = _validate_clause_type(item.clause_type)
        item.category = (item.category or "其他").strip() or "其他"
        _validate_category(item.category)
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
    return selected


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
    cleaned = _clean_updates(updates, allowed_fields=CLAUSE_UPDATE_FIELDS)
    _apply_clause_updates(clause, cleaned)
    clause.updated_at = datetime.now(timezone.utc)
    await db.flush()
    return clause


async def delete_clause(db: AsyncSession, *, clause: InsuranceClause) -> None:
    await db.delete(clause)
    await db.flush()


async def bulk_delete_clauses(db: AsyncSession, *, clause_ids: list[uuid.UUID]) -> dict[str, Any]:
    if not clause_ids:
        raise ClauseServiceError("BAD_REQUEST", "clause_ids cannot be empty", 400)
    clauses = await _get_clauses_by_ids(db, clause_ids)
    missing = [str(clause_id) for clause_id in set(clause_ids) - {clause.id for clause in clauses}]
    if missing:
        raise ClauseServiceError("NOT_FOUND", "One or more clauses were not found", 404, {"missing_clause_ids": missing})
    for clause in clauses:
        await db.delete(clause)
    await db.flush()
    return {"deleted_count": len(clauses), "clause_ids": [str(clause.id) for clause in clauses]}


async def bulk_update_clauses(
    db: AsyncSession,
    *,
    clause_ids: list[uuid.UUID],
    updates: dict[str, Any],
) -> list[InsuranceClause]:
    if not clause_ids:
        raise ClauseServiceError("BAD_REQUEST", "clause_ids cannot be empty", 400)
    cleaned = _clean_updates(updates, allowed_fields=BULK_CLAUSE_UPDATE_FIELDS)
    clauses = await _get_clauses_by_ids(db, clause_ids)
    missing = [str(clause_id) for clause_id in set(clause_ids) - {clause.id for clause in clauses}]
    if missing:
        raise ClauseServiceError("NOT_FOUND", "One or more clauses were not found", 404, {"missing_clause_ids": missing})
    for clause in clauses:
        _apply_clause_updates(clause, cleaned)
        clause.updated_at = datetime.now(timezone.utc)
    await db.flush()
    return clauses


async def _get_clauses_by_ids(db: AsyncSession, clause_ids: list[uuid.UUID]) -> list[InsuranceClause]:
    rows = await db.execute(select(InsuranceClause).where(InsuranceClause.id.in_(set(clause_ids))))
    return list(rows.scalars().all())


def _clean_updates(updates: dict[str, Any], *, allowed_fields: set[str]) -> dict[str, Any]:
    cleaned = {key: value for key, value in updates.items() if value is not None}
    unsupported = sorted(set(cleaned) - allowed_fields)
    if unsupported:
        raise ClauseServiceError("BAD_REQUEST", f"Unsupported update fields: {', '.join(unsupported)}", 400)
    if not cleaned:
        raise ClauseServiceError("BAD_REQUEST", "updates must include at least one field", 400)
    if "clause_type" in cleaned:
        cleaned["clause_type"] = _validate_clause_type(cleaned["clause_type"])
    if "category" in cleaned:
        cleaned["category"] = str(cleaned["category"] or "").strip() or "其他"
        _validate_category(cleaned["category"])
    for field in ("applicable_main_clauses", "tags"):
        if field in cleaned:
            cleaned[field] = _clean_string_list(cleaned[field], field_name=field)
    if "is_active" in cleaned:
        cleaned["is_active"] = bool(cleaned["is_active"])
    return cleaned


def _apply_clause_updates(clause: InsuranceClause, updates: dict[str, Any]) -> None:
    for field in (
        "clause_type",
        "category",
        "is_active",
        "applicable_main_clauses",
        "tags",
        "metadata_json",
    ):
        if field in updates:
            setattr(clause, field, updates[field])


def _validate_clause_type(value: Any) -> str:
    clause_type = str(value or "").strip()
    if clause_type not in CLAUSE_TYPES:
        raise ClauseServiceError("BAD_CLAUSE_TYPE", "clause_type must be main or additional", 400)
    return clause_type


def _validate_category(value: Any) -> str:
    category = str(value or "").strip()
    if category not in CATEGORIES:
        raise ClauseServiceError("BAD_CATEGORY", "险类只支持：企业财产险、工程险、责任险、其他", 400)
    return category


def _clean_string_list(value: Any, *, field_name: str) -> list[str]:
    if not isinstance(value, list):
        raise ClauseServiceError("BAD_REQUEST", f"{field_name} must be a list", 400)
    return [str(item).strip() for item in value if str(item).strip()]


def _user_artifact_error(message: str) -> str:
    if "Traceback" in message:
        return "导入文件校验失败，请检查 clause_atoms.json 格式。"
    return message
