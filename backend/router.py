from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import get_current_user, require_admin
from auth.models import User
from core.database import get_db
from core.response import ok, ok_list
from session import service as session_svc

from . import service
from .models import InsuranceClause


router = APIRouter()


class ItemPatchRequest(BaseModel):
    review_status: str | None = Field(default=None, pattern="^(pending|approved|rejected)$")
    clause_type: str | None = Field(default=None, pattern="^(main|additional)$")
    name: str | None = None
    category: str | None = None
    is_active: bool | None = None
    applicable_main_clauses: list[str] | None = None
    tags: list[str] | None = None
    content: str | None = None


class BulkReviewRequest(BaseModel):
    item_ids: list[uuid.UUID]
    review_status: str = Field(pattern="^(approved|rejected)$")


class BulkImportItemUpdateRequest(BaseModel):
    item_ids: list[uuid.UUID] = Field(min_length=1)
    updates: dict[str, Any] = Field(default_factory=dict)


class IngestRequest(BaseModel):
    artifact_path: str | None = None


class MessageRequest(BaseModel):
    content: str


class ClausePatchRequest(BaseModel):
    clause_type: str | None = Field(default=None, pattern="^(main|additional)$")
    category: str | None = None
    is_active: bool | None = None
    applicable_main_clauses: list[str] | None = None
    tags: list[str] | None = None
    metadata_json: dict[str, Any] | None = None


class BulkClauseDeleteRequest(BaseModel):
    clause_ids: list[uuid.UUID] = Field(min_length=1)


class BulkClauseUpdateRequest(BaseModel):
    clause_ids: list[uuid.UUID] = Field(min_length=1)
    updates: dict[str, Any] = Field(default_factory=dict)


def _raise_error(exc: service.ClauseServiceError) -> None:
    detail = {"code": exc.code, "message": exc.message}
    detail.update(exc.payload)
    raise HTTPException(status_code=exc.status_code, detail=detail)


@router.get("/page-schema")
async def page_schema():
    return ok({
        "kind": "info_panel",
        "title": "保险条款库",
        "description": "上传条款材料，生成审核草稿，确认后入库并提供会话召回。",
        "actions": [],
    })


@router.post("/import-jobs")
async def create_import_job(
    files: list[UploadFile] = File(default=[]),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    payload: list[tuple[str, bytes]] = []
    for upload in files:
        payload.append((upload.filename or "upload.bin", await upload.read()))
    if not payload:
        _raise_error(service.ClauseServiceError("NO_FILES", "At least one source file is required", 400))
    job = await service.create_import_job(
        db,
        user_id=current_user.id,
        user_root=current_user.workspace,
        files=payload,
    )
    return ok({"job": service.serialize_job(job)})


@router.get("/import-jobs")
async def list_import_jobs(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    jobs = await service.list_import_jobs(db, user_id=current_user.id)
    return ok({"jobs": [service.serialize_job(job) for job in jobs]})


@router.get("/import-jobs/{job_id}")
async def get_import_job(
    job_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    try:
        job = await service.get_owned_job(db, job_id, current_user.id)
        job = await service.maybe_auto_ingest_import_job(
            db,
            job=job,
            user_id=current_user.id,
            user_root=current_user.workspace,
        )
    except service.ClauseServiceError as exc:
        _raise_error(exc)
    return ok({"job": service.serialize_job(job)})


@router.post("/import-jobs/{job_id}/start")
async def start_import_job(
    job_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    try:
        job = await service.get_owned_job(db, job_id, current_user.id)
        job = await service.start_import_job(
            db,
            job=job,
            user_id=current_user.id,
            user_root=current_user.workspace,
        )
    except service.ClauseServiceError as exc:
        _raise_error(exc)
    return ok({"job": service.serialize_job(job)})


@router.post("/import-jobs/{job_id}/cancel")
async def cancel_import_job(
    job_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    try:
        job = await service.get_owned_job(db, job_id, current_user.id)
        job = await service.cancel_import_job(db, job=job)
    except service.ClauseServiceError as exc:
        _raise_error(exc)
    return ok({"job": service.serialize_job(job)})


@router.get("/import-jobs/{job_id}/messages")
async def list_import_job_messages(
    job_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    try:
        job = await service.get_owned_job(db, job_id, current_user.id)
        job = await service.maybe_auto_ingest_import_job(
            db,
            job=job,
            user_id=current_user.id,
            user_root=current_user.workspace,
        )
    except service.ClauseServiceError as exc:
        _raise_error(exc)
    if not job.import_session_id:
        return ok({"messages": []})
    messages = await session_svc.list_messages(db, job.import_session_id)
    return ok({"messages": [
        {
            "id": str(message.id),
            "role": message.role,
            "parts": message.parts,
            "seq": message.seq,
            "created_at": message.created_at.isoformat() if message.created_at else None,
        }
        for message in messages
    ]})


@router.post("/import-jobs/{job_id}/messages")
async def send_import_job_message(
    job_id: uuid.UUID,
    body: MessageRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    from agent.scheduler import enqueue_start
    from workspace.manager import get_session_dir

    try:
        job = await service.get_owned_job(db, job_id, current_user.id)
    except service.ClauseServiceError as exc:
        _raise_error(exc)
    if not job.import_session_id:
        _raise_error(service.ClauseServiceError("NO_IMPORT_SESSION", "Import job has not been started", 409))
    session = await session_svc.get_session(db, job.import_session_id)
    if session is None or session.user_id != current_user.id:
        _raise_error(service.ClauseServiceError("NOT_FOUND", "Import session not found", 404))
    if session.status in {"queued", "running", "waiting"}:
        _raise_error(service.ClauseServiceError("CONFLICT", "Import agent is already running or waiting", 409))
    msg = await session_svc.create_message(
        db,
        session_id=session.id,
        role="user",
        parts=[{"type": "text", "content": body.content, "origin": "clause_import_user_message"}],
    )
    run = await enqueue_start(db, session.id, payload={
        "user_message": body.content,
        "user_id": str(current_user.id),
        "user_root": current_user.workspace,
        "session_dir": get_session_dir(current_user.workspace, str(session.id)),
        "agent_id": service.IMPORT_AGENT_ID,
        "model_id": session.model_id,
        "user_message_ref": str(msg.id),
        "tool_profile": "child",
        "allowed_tools": service.IMPORT_ALLOWED_TOOLS,
    })
    await session_svc.update_session_status(db, session.id, "queued")
    job.status = "running"
    job.agent_run_id = run.id
    return ok({"message_id": str(msg.id), "run_id": str(run.id), "status": "queued"})


@router.post("/import-jobs/{job_id}/ingest")
async def ingest_import_job_artifact(
    job_id: uuid.UUID,
    body: IngestRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    try:
        job = await service.get_owned_job(db, job_id, current_user.id)
        result = await service.ingest_clause_atoms(db, job=job, artifact_path=body.artifact_path)
    except service.ClauseServiceError as exc:
        _raise_error(exc)
    return ok(result)


@router.get("/import-jobs/{job_id}/items")
async def list_import_items(
    job_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    try:
        job = await service.get_owned_job(db, job_id, current_user.id)
        job = await service.maybe_auto_ingest_import_job(
            db,
            job=job,
            user_id=current_user.id,
            user_root=current_user.workspace,
        )
    except service.ClauseServiceError as exc:
        _raise_error(exc)
    items = await service.list_import_items(db, job=job)
    return ok({"items": [service.serialize_item(item) for item in items]})


@router.patch("/import-jobs/{job_id}/items/{item_id}")
async def patch_import_item(
    job_id: uuid.UUID,
    item_id: uuid.UUID,
    body: ItemPatchRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    try:
        job = await service.get_owned_job(db, job_id, current_user.id)
        item = await service.patch_import_item(
            db,
            job=job,
            item_id=item_id,
            updates=body.model_dump(exclude_unset=True),
        )
    except service.ClauseServiceError as exc:
        _raise_error(exc)
    return ok({"item": service.serialize_item(item)})


@router.post("/import-jobs/{job_id}/items/bulk-review")
async def bulk_review_items(
    job_id: uuid.UUID,
    body: BulkReviewRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    try:
        job = await service.get_owned_job(db, job_id, current_user.id)
        items = await service.bulk_review_items(
            db,
            job=job,
            item_ids=body.item_ids,
            review_status=body.review_status,
        )
    except service.ClauseServiceError as exc:
        _raise_error(exc)
    return ok({"items": [service.serialize_item(item) for item in items]})


@router.post("/import-jobs/{job_id}/items/bulk-update")
async def bulk_update_import_items(
    job_id: uuid.UUID,
    body: BulkImportItemUpdateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    try:
        job = await service.get_owned_job(db, job_id, current_user.id)
        items = await service.bulk_update_import_items(
            db,
            job=job,
            item_ids=body.item_ids,
            updates=body.updates,
        )
    except service.ClauseServiceError as exc:
        _raise_error(exc)
    return ok({"items": [service.serialize_item(item) for item in items]})


@router.post("/import-jobs/{job_id}/commit")
async def commit_import_job(
    job_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    try:
        job = await service.get_owned_job(db, job_id, current_user.id)
        result = await service.commit_import_job(db, job=job, user_id=current_user.id)
    except service.ClauseServiceError as exc:
        _raise_error(exc)
    return ok(result)


@router.get("/clauses/search")
async def search_clauses(
    q: str | None = None,
    clause_type: str | None = None,
    category: str | None = None,
    active: bool | None = Query(default=True),
    limit: int = 20,
    offset: int = 0,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    safe_limit = min(max(limit, 1), 100)
    safe_offset = max(offset, 0)
    clauses, total = await service.search_clauses(
        db,
        q=q,
        clause_type=clause_type,
        category=category,
        active=active,
        limit=safe_limit,
        offset=safe_offset,
    )
    page = safe_offset // safe_limit + 1
    return ok_list(
        [service.serialize_clause(clause, include_content=False) for clause in clauses],
        total,
        page=page,
        page_size=safe_limit,
    )


@router.get("/clauses/{clause_id}")
async def get_clause(
    clause_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    clause = await db.get(InsuranceClause, clause_id)
    if clause is None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "Clause not found"})
    return ok({"clause": service.serialize_clause(clause)})


@router.post("/clauses/bulk-delete")
async def bulk_delete_clauses(
    body: BulkClauseDeleteRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    try:
        result = await service.bulk_delete_clauses(db, clause_ids=body.clause_ids)
    except service.ClauseServiceError as exc:
        _raise_error(exc)
    return ok(result)


@router.post("/clauses/bulk-update")
async def bulk_update_clauses(
    body: BulkClauseUpdateRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    try:
        clauses = await service.bulk_update_clauses(db, clause_ids=body.clause_ids, updates=body.updates)
    except service.ClauseServiceError as exc:
        _raise_error(exc)
    return ok({"updated_count": len(clauses), "clauses": [service.serialize_clause(clause, include_content=False) for clause in clauses]})


@router.patch("/clauses/{clause_id}")
async def patch_clause(
    clause_id: uuid.UUID,
    body: ClausePatchRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    clause = await db.get(InsuranceClause, clause_id)
    if clause is None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "Clause not found"})
    clause = await service.update_clause(db, clause=clause, updates=body.model_dump(exclude_unset=True))
    return ok({"clause": service.serialize_clause(clause)})


@router.delete("/clauses/{clause_id}")
async def delete_clause(
    clause_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_admin),
):
    clause = await db.get(InsuranceClause, clause_id)
    if clause is None:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "Clause not found"})
    await service.delete_clause(db, clause=clause)
    return ok({"deleted": True, "clause_id": str(clause_id)})
