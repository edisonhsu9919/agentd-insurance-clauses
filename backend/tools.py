from __future__ import annotations

import json
import uuid
from typing import Any

from core.database import AsyncSessionLocal
from tools.base import BaseTool, ToolContext, ToolMetadata

from . import service
from .models import InsuranceClause


def _readonly_metadata() -> ToolMetadata:
    return ToolMetadata(
        default_permission="allow",
        is_read_only=True,
        is_destructive=False,
        is_concurrency_safe=True,
        can_run_in_background=False,
        result_compressibility="medium",
        access_scope="user_scoped",
        mutates_session_state=False,
    )


class ClauseImportItemsIngestTool(BaseTool):
    @property
    def name(self) -> str:
        return "clause_import_items_ingest"

    @property
    def description(self) -> str:
        return "Internal import-agent tool: ingest clause_atoms.json into reviewable insurance clause import items."

    @property
    def metadata(self) -> ToolMetadata:
        return ToolMetadata(
            default_permission="allow",
            is_read_only=False,
            is_destructive=False,
            is_concurrency_safe=False,
            can_run_in_background=False,
            result_compressibility="medium",
            access_scope="user_scoped",
            mutates_session_state=True,
        )

    def schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "Import job UUID."},
                "artifact_path": {"type": "string", "description": "Absolute path to clause_atoms.json inside the job artifact root."},
            },
            "required": ["job_id"],
        }

    async def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        try:
            job_id = uuid.UUID(str(kwargs["job_id"]))
            async with AsyncSessionLocal() as db:
                job = await service.get_owned_job(db, job_id, uuid.UUID(ctx.user_id))
                result = await service.ingest_clause_atoms(
                    db,
                    job=job,
                    artifact_path=kwargs.get("artifact_path"),
                )
                await db.commit()
            return {"output": json.dumps(result, ensure_ascii=False), "is_error": False}
        except service.ClauseServiceError as exc:
            if exc.code == "BAD_ARTIFACT_PATH":
                return {
                    "output": (
                        "artifact_path must stay inside artifact root. "
                        "If unsure, omit artifact_path and the system will use the default clause_atoms.json."
                    ),
                    "is_error": True,
                }
            return {"output": f"clause import ingest failed: {exc.message}", "is_error": True}
        except Exception as exc:
            return {"output": f"clause import ingest failed: {exc}", "is_error": True}


class ClauseAtomEmitBatchTool(BaseTool):
    @property
    def name(self) -> str:
        return "clause_atom_emit_batch"

    @property
    def description(self) -> str:
        return (
            "Internal import-agent tool: submit structured clause atom fields for the "
            "current import batch. The system fills original content from normalized "
            "sources and writes JSON-safe clause artifact files."
        )

    @property
    def metadata(self) -> ToolMetadata:
        return ToolMetadata(
            default_permission="allow",
            is_read_only=False,
            is_destructive=False,
            is_concurrency_safe=False,
            can_run_in_background=False,
            result_compressibility="medium",
            access_scope="user_scoped",
            mutates_session_state=True,
        )

    def schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "job_id": {"type": "string", "description": "Insurance clause import job UUID."},
                "chunk_index": {"type": "integer", "description": "Current forced chunk index. Omit only for direct-mode imports."},
                "items": {
                    "type": "array",
                    "description": "Structured clause atom fields. Do not include full content.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "source_id": {"type": "string"},
                            "name": {"type": "string"},
                            "clause_type": {"type": "string", "enum": ["main", "additional"]},
                            "category": {"type": "string", "enum": ["企业财产险", "工程险", "责任险", "其他"]},
                            "is_active": {"type": "boolean"},
                            "applicable_main_clauses": {"type": "array", "items": {"type": "string"}},
                            "tags": {"type": "array", "items": {"type": "string"}},
                            "metadata": {"type": "object"},
                        },
                        "required": ["source_id", "name", "clause_type", "category"],
                    },
                },
            },
            "required": ["job_id", "items"],
        }

    async def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        try:
            job_id = uuid.UUID(str(kwargs["job_id"]))
            raw_chunk_index = kwargs.get("chunk_index")
            chunk_index = int(raw_chunk_index) if raw_chunk_index is not None else None
            items = kwargs.get("items")
            async with AsyncSessionLocal() as db:
                job = await service.get_owned_job(db, job_id, uuid.UUID(ctx.user_id))
                result = await service.emit_clause_atom_batch(
                    db,
                    job=job,
                    chunk_index=chunk_index,
                    items=items,
                )
                await db.commit()
            return {"output": json.dumps(result, ensure_ascii=False), "is_error": False}
        except service.ClauseServiceError as exc:
            payload = {"error": {"code": exc.code, "message": exc.message}}
            return {"output": json.dumps(payload, ensure_ascii=False), "is_error": True}
        except Exception as exc:
            payload = {"error": {"code": "EMIT_FAILED", "message": str(exc)}}
            return {"output": json.dumps(payload, ensure_ascii=False), "is_error": True}


class ClauseCatalogTool(BaseTool):
    @property
    def name(self) -> str:
        return "clause_catalog"

    @property
    def description(self) -> str:
        return "Return available insurance clause catalog filters and retrieval guidance."

    @property
    def metadata(self) -> ToolMetadata:
        return _readonly_metadata()

    def schema(self) -> dict[str, Any]:
        return {"type": "object", "properties": {}, "required": []}

    async def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        payload = {
            "clause_types": sorted(service.CLAUSE_TYPES),
            "categories": sorted(service.CATEGORIES),
            "tools": ["clause_search", "clause_read", "clause_match_batch"],
            "routing": "Use clause_search as the main recall tool; it returns candidate original wording directly.",
        }
        return {"output": json.dumps(payload, ensure_ascii=False), "is_error": False}


class ClauseSearchTool(BaseTool):
    @property
    def name(self) -> str:
        return "clause_search"

    @property
    def description(self) -> str:
        return "Recall committed insurance clause candidates with original wording and confidence-ranked match reasons."

    @property
    def metadata(self) -> ToolMetadata:
        return _readonly_metadata()

    def schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "query": {
                    "anyOf": [{"type": "object"}, {"type": "string"}],
                    "description": "Single clause query object or string. Object aliases: name, q, query, title, text.",
                },
                "queries": {
                    "anyOf": [{"type": "array"}, {"type": "string"}],
                    "description": "Up to 3 clause queries as an array, or a JSON string containing that array.",
                },
                "q": {"type": "string", "description": "Legacy single-query name keyword."},
                "clause_type": {"type": "string", "description": "main or additional."},
                "category": {"type": "string", "description": "Clause category."},
                "active": {"type": "boolean", "description": "Only active clauses when true."},
                "top_k": {"type": "integer", "description": "Max candidates per query. Maximum: 10."},
                "limit": {"type": "integer", "description": "Legacy alias for top_k. Maximum: 10."},
                "min_confidence": {
                    "type": "number",
                    "description": (
                        "Minimum confidence threshold. Default/recommended: 0.50. "
                        "Lower values may return weak candidates and increase context usage."
                    ),
                },
            },
            "required": [],
        }

    async def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        try:
            queries, top_k, min_confidence, active = service.parse_clause_search_inputs(kwargs)
            async with AsyncSessionLocal() as db:
                payload = await service.search_clause_candidates(
                    db,
                    queries=queries,
                    top_k=top_k,
                    min_confidence=min_confidence,
                    active=active,
                )
            return {"output": json.dumps(payload, ensure_ascii=False), "is_error": False}
        except service.ClauseServiceError as exc:
            payload = {
                "error": {
                    "code": exc.code,
                    "message": exc.message,
                    **exc.payload,
                }
            }
            return {"output": json.dumps(payload, ensure_ascii=False), "is_error": True}


class ClauseReadTool(BaseTool):
    @property
    def name(self) -> str:
        return "clause_read"

    @property
    def description(self) -> str:
        return "Read a committed insurance clause by id, including full original wording."

    @property
    def metadata(self) -> ToolMetadata:
        return _readonly_metadata()

    def schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "clause_id": {"type": "string", "description": "Clause UUID."},
            },
            "required": ["clause_id"],
        }

    async def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        async with AsyncSessionLocal() as db:
            clause = await db.get(InsuranceClause, uuid.UUID(str(kwargs["clause_id"])))
        if clause is None:
            return {"output": "Clause not found", "is_error": True}
        return {"output": json.dumps(service.serialize_clause(clause), ensure_ascii=False), "is_error": False}


class ClauseMatchBatchTool(BaseTool):
    @property
    def name(self) -> str:
        return "clause_match_batch"

    @property
    def description(self) -> str:
        return "Batch match clause names or text snippets against committed insurance clauses."

    @property
    def metadata(self) -> ToolMetadata:
        return _readonly_metadata()

    def schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "queries": {"type": "array", "description": "Clause names or text snippets."},
                "limit_per_query": {"type": "integer", "description": "Max candidates per query."},
            },
            "required": ["queries"],
        }

    async def execute(self, ctx: ToolContext, **kwargs: Any) -> dict[str, Any]:
        queries = kwargs.get("queries") or []
        limit = kwargs.get("limit_per_query") or 5
        try:
            parsed = [service.ClauseSearchQuery(name=str(query)) for query in queries]
            if len(parsed) > service.CLAUSE_SEARCH_MAX_QUERIES:
                raise service.ClauseServiceError(
                    "CLAUSE_SEARCH_LIMIT_EXCEEDED",
                    service.CLAUSE_SEARCH_LIMIT_ERROR,
                    400,
                )
            if int(limit) > service.CLAUSE_SEARCH_MAX_TOP_K:
                raise service.ClauseServiceError(
                    "CLAUSE_SEARCH_LIMIT_EXCEEDED",
                    service.CLAUSE_SEARCH_LIMIT_ERROR,
                    400,
                )
            async with AsyncSessionLocal() as db:
                payload = await service.search_clause_candidates(
                    db,
                    queries=parsed,
                    top_k=int(limit),
                    min_confidence=service.CLAUSE_SEARCH_DEFAULT_MIN_CONFIDENCE,
                    active=True,
                )
            payload["deprecated"] = "Use clause_search with queries instead of clause_match_batch."
            return {"output": json.dumps(payload, ensure_ascii=False), "is_error": False}
        except Exception as exc:
            return {"output": f"clause_match_batch failed: {exc}", "is_error": True}


def get_tools() -> list[BaseTool]:
    return [
        ClauseImportItemsIngestTool(),
        ClauseAtomEmitBatchTool(),
        ClauseCatalogTool(),
        ClauseSearchTool(),
        ClauseReadTool(),
        ClauseMatchBatchTool(),
    ]
