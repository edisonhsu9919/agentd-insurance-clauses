"""v0.4.5 Phase C2 insurance clause import extension tests."""

from __future__ import annotations

import importlib
import json
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from extensions.loader import load_extensions
from extensions.registry import (
    get_extension_agent_profile,
    get_extension_registry,
    reset_extension_registry_for_tests,
)


@pytest.fixture(autouse=True)
def reset_extensions(monkeypatch):
    reset_extension_registry_for_tests()
    import tools.registry as tool_registry

    monkeypatch.setattr(tool_registry, "_registry", None)
    yield
    reset_extension_registry_for_tests()
    monkeypatch.setattr(tool_registry, "_registry", None)


def _load_clause_extension(monkeypatch):
    monkeypatch.delenv("AGENTD_EXTENSION_DIRS", raising=False)
    registry = load_extensions()
    runtime = registry.get_runtime("agentd-insurance-clauses")
    assert runtime is not None
    assert runtime.status == "enabled"
    return runtime


def _service_module():
    return importlib.import_module("agentd_ext_agentd_insurance_clauses.backend.service")


def _router_module():
    return importlib.import_module("agentd_ext_agentd_insurance_clauses.backend.router")


class _DummyAsyncSession:
    async def __aenter__(self):
        return object()

    async def __aexit__(self, exc_type, exc, tb):
        return False


def test_clause_extension_registers_import_agent_profile(monkeypatch):
    _load_clause_extension(monkeypatch)

    profile = get_extension_agent_profile("clause_importer")

    assert profile is not None
    assert profile.extension_name == "agentd-insurance-clauses"
    assert "clause_import_items_ingest" in profile.allowed_tools
    assert "dedicated insurance clause import agent" in profile.content


def test_clause_extension_tools_enter_registry(monkeypatch):
    _load_clause_extension(monkeypatch)

    from tools.registry import get_registry

    registry = get_registry()

    for name in (
        "clause_import_items_ingest",
        "clause_catalog",
        "clause_search",
        "clause_read",
        "clause_match_batch",
    ):
        assert registry.get(name) is not None


def test_clause_importer_role_prompt_comes_from_extension(monkeypatch, tmp_path):
    _load_clause_extension(monkeypatch)

    from agent.runtime import build_system_prompt

    prompt, diagnostics = build_system_prompt(
        agent_id="clause_importer",
        session_dir=str(tmp_path / "session"),
        user_root=str(tmp_path),
        model_id="test-model",
        session_id=str(uuid.uuid4()),
        loaded_skills=[],
    )

    assert "dedicated insurance clause import agent" in prompt
    assert diagnostics["prompt_mode"] == "minimal_task"
    assert diagnostics["system_prompt_layers"]["skills"] == 0
    assert diagnostics["system_prompt_layers"]["domain_extensions"] == 0
    assert "Available Session Skills" not in prompt
    assert "Domain Extensions Metadata" not in prompt
    assert diagnostics["extensions_injected"] is False
    assert "agentd-insurance-clauses" in diagnostics["extensions_enabled"]


def test_clause_importer_prompt_is_slimmer_than_assistant(monkeypatch, tmp_path):
    _load_clause_extension(monkeypatch)

    from agent.runtime import build_system_prompt

    loaded_skills = [{"name": "demo-skill", "version": "0.1.0", "description": "demo"}]
    assistant_prompt, assistant_diagnostics = build_system_prompt(
        agent_id="assistant",
        session_dir=str(tmp_path / "assistant"),
        user_root=str(tmp_path),
        model_id="test-model",
        session_id=str(uuid.uuid4()),
        loaded_skills=loaded_skills,
    )
    importer_prompt, importer_diagnostics = build_system_prompt(
        agent_id="clause_importer",
        session_dir=str(tmp_path / "importer"),
        user_root=str(tmp_path),
        model_id="test-model",
        session_id=str(uuid.uuid4()),
        loaded_skills=loaded_skills,
    )

    assert assistant_diagnostics["prompt_mode"] == "standard"
    assert importer_diagnostics["prompt_mode"] == "minimal_task"
    assert len(assistant_prompt) > len(importer_prompt)


def test_clause_normalization_and_hashing(monkeypatch):
    _load_clause_extension(monkeypatch)
    service = _service_module()

    assert service.normalize_name("《某某 财产保险条款》") == "某某财产保险条款"
    assert service.hash_normalized("第一条  保险责任。") == service.hash_normalized("第一条保险责任")
    assert service.hash_exact("第一条  保险责任。") != service.hash_exact("第一条保险责任")


def test_clause_search_input_limits_and_legacy_q(monkeypatch):
    _load_clause_extension(monkeypatch)
    service = _service_module()

    queries, top_k, min_confidence, active = service.parse_clause_search_inputs({
        "q": "工程图纸、文件特别条款",
        "limit": 10,
    })

    assert queries[0].name == "工程图纸、文件特别条款"
    assert top_k == 10
    assert min_confidence == 0.5
    assert active is True

    with pytest.raises(service.ClauseServiceError) as exc_info:
        service.parse_clause_search_inputs({
            "queries": [{"name": "a"}, {"name": "b"}, {"name": "c"}, {"name": "d"}],
        })
    assert exc_info.value.code == "CLAUSE_SEARCH_LIMIT_EXCEEDED"

    with pytest.raises(service.ClauseServiceError) as exc_info:
        service.parse_clause_search_inputs({"q": "x", "top_k": 11})
    assert "at most 3 queries" in exc_info.value.message


def test_clause_search_accepts_dirty_model_query_shapes(monkeypatch):
    _load_clause_extension(monkeypatch)
    service = _service_module()

    queries, top_k, _, _ = service.parse_clause_search_inputs({
        "queries": json.dumps([
            {"query": "共同被保险人"},
            {"title": "贷款人特别保险"},
            {"text": "建筑物消防保证"},
        ], ensure_ascii=False),
        "top_k": "3",
    })

    assert [query.name for query in queries] == ["共同被保险人", "贷款人特别保险", "建筑物消防保证"]
    assert top_k == 3

    queries, top_k, _, _ = service.parse_clause_search_inputs({
        "queries": json.dumps(["共保人", "分摊减免"], ensure_ascii=False),
        "limit": "2",
    })

    assert [query.name for query in queries] == ["共保人", "分摊减免"]
    assert top_k == 2

    queries, _, _, _ = service.parse_clause_search_inputs({
        "queries": [{"name": "名称优先", "q": "q次之", "query": "query再次", "text": "text兜底"}],
    })
    assert queries[0].name == "名称优先"

    queries, _, _, _ = service.parse_clause_search_inputs({"queries": [{"text": "仅有text"}]})
    assert queries[0].name == "仅有text"

    with pytest.raises(service.ClauseServiceError) as exc_info:
        service.parse_clause_search_inputs({"queries": "[bad"})
    assert exc_info.value.code == "BAD_SEARCH_QUERY"
    assert "JSON list" in exc_info.value.message


@pytest.mark.asyncio
async def test_clause_search_structured_tool_accepts_dirty_model_shapes(monkeypatch, tmp_path):
    _load_clause_extension(monkeypatch)
    service = _service_module()
    tools_module = importlib.import_module("agentd_ext_agentd_insurance_clauses.backend.tools")

    captured: list[dict[str, object]] = []

    async def fake_search_clause_candidates(db, *, queries, top_k, min_confidence, active=True):
        captured.append({
            "names": [query.name for query in queries],
            "top_k": top_k,
            "min_confidence": min_confidence,
            "active": active,
        })
        return {
            "results": [
                {"query": {"name": query.name}, "candidates": []}
                for query in queries
            ]
        }

    monkeypatch.setattr(tools_module, "AsyncSessionLocal", lambda: _DummyAsyncSession())
    monkeypatch.setattr(service, "search_clause_candidates", fake_search_clause_candidates)

    from tools.base import ToolContext
    from tools.registry import get_registry

    ctx = ToolContext(
        user_id=str(uuid.uuid4()),
        session_id=str(uuid.uuid4()),
        user_root=str(tmp_path),
        session_dir=str(tmp_path / "session"),
        venv_bin=str(tmp_path / ".venv" / "bin"),
        publish=lambda *args, **kwargs: None,
        workspace_dir=str(tmp_path / "session"),
        run_id=str(uuid.uuid4()),
    )
    tool = next(tool for tool in get_registry().get_langchain_tools(ctx) if tool.name == "clause_search")

    output = await tool.ainvoke({
        "queries": json.dumps([
            {"q": "共同被保险人"},
            {"q": "贷款人特别保险"},
            {"q": "建筑物消防保证"},
        ], ensure_ascii=False),
        "top_k": "3",
    })
    assert json.loads(output)["results"][0]["query"]["name"] == "共同被保险人"
    assert captured[-1]["names"] == ["共同被保险人", "贷款人特别保险", "建筑物消防保证"]
    assert captured[-1]["top_k"] == 3

    output = await tool.ainvoke({"query": "共同被保险人", "top_k": "3"})
    assert json.loads(output)["results"][0]["query"]["name"] == "共同被保险人"
    assert captured[-1]["names"] == ["共同被保险人"]

    output = await tool.ainvoke({"queries": [{"query": "建筑物消防保证"}], "top_k": "3"})
    assert json.loads(output)["results"][0]["query"]["name"] == "建筑物消防保证"
    assert captured[-1]["names"] == ["建筑物消防保证"]


@pytest.mark.asyncio
async def test_clause_search_structured_tool_limit_error_is_business_error(monkeypatch, tmp_path):
    _load_clause_extension(monkeypatch)
    tools_module = importlib.import_module("agentd_ext_agentd_insurance_clauses.backend.tools")
    monkeypatch.setattr(tools_module, "AsyncSessionLocal", lambda: _DummyAsyncSession())

    from tools.base import ToolContext
    from tools.registry import get_registry

    ctx = ToolContext(
        user_id=str(uuid.uuid4()),
        session_id=str(uuid.uuid4()),
        user_root=str(tmp_path),
        session_dir=str(tmp_path / "session"),
        venv_bin=str(tmp_path / ".venv" / "bin"),
        publish=lambda *args, **kwargs: None,
        workspace_dir=str(tmp_path / "session"),
        run_id=str(uuid.uuid4()),
    )
    tool = next(tool for tool in get_registry().get_langchain_tools(ctx) if tool.name == "clause_search")

    output = await tool.ainvoke({
        "queries": json.dumps(["a", "b", "c", "d"]),
        "top_k": "3",
    })

    assert "CLAUSE_SEARCH_LIMIT_EXCEEDED" in output
    assert "at most 3 queries" in output
    assert "Input should be a valid list" not in output


def test_clause_search_normalization_keeps_business_terms(monkeypatch):
    _load_clause_extension(monkeypatch)
    service = _service_module()

    normalized = service.normalize_clause_search_text(
        "中国大地财产保险股份有限公司企业财产保险附加工程图纸、文件特别条款（2026版）"
    )

    assert "工程" in normalized
    assert "图纸" in normalized
    assert "文件" in normalized
    assert "中国大地" not in normalized
    assert "企业财产保险" not in normalized


@pytest.mark.asyncio
async def test_clause_search_candidates_rank_and_return_content(monkeypatch):
    _load_clause_extension(monkeypatch)
    service = _service_module()
    query = service.ClauseSearchQuery(name="工程图纸、文件特别条款")
    strong = SimpleNamespace(
        id=uuid.uuid4(),
        name="企业财产保险附加工程图纸文件费用保险条款",
        clause_type="additional",
        category="企业财产险",
        is_active=True,
        content="保险事故后重新绘制工程图纸、文件、账册所需费用由保险人负责赔偿。",
        source_ref={"file": "a.docx"},
        tags=["工程图纸"],
    )
    weak = SimpleNamespace(
        id=uuid.uuid4(),
        name="企业财产保险附加恐怖袭击保险条款",
        clause_type="additional",
        category="企业财产险",
        is_active=True,
        content="恐怖袭击造成的保险标的损失约定。",
        source_ref={"file": "b.docx"},
        tags=[],
    )
    result = SimpleNamespace(
        scalars=lambda: SimpleNamespace(all=lambda: [weak, strong])
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=result)

    payload = await service.search_clause_candidates(
        db,
        queries=[query],
        top_k=2,
        min_confidence=0.0,
    )

    candidates = payload["results"][0]["candidates"]
    assert candidates[0]["clause_id"] == str(strong.id)
    assert candidates[0]["rank"] == 1
    assert candidates[0]["content"] == strong.content
    assert candidates[0]["confidence"] >= candidates[1]["confidence"]
    assert candidates[0]["match_reasons"]


@pytest.mark.asyncio
async def test_clause_search_default_threshold_and_low_threshold_warning(monkeypatch):
    _load_clause_extension(monkeypatch)
    service = _service_module()

    _, _, min_confidence, _ = service.parse_clause_search_inputs({"q": "工程图纸"})
    assert min_confidence == 0.5

    result = SimpleNamespace(
        scalars=lambda: SimpleNamespace(all=lambda: [])
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=result)

    payload = await service.search_clause_candidates(
        db,
        queries=[service.ClauseSearchQuery(name="工程图纸")],
        top_k=3,
        min_confidence=0.2,
    )

    assert payload["meta"]["requested_min_confidence"] == 0.2
    assert payload["meta"]["effective_min_confidence"] == 0.2
    assert payload["warnings"][0]["code"] == "low_confidence_threshold"


def test_intra_job_fragment_gate_blocks_article_subitems(monkeypatch):
    _load_clause_extension(monkeypatch)
    service = _service_module()
    models = importlib.import_module("agentd_ext_agentd_insurance_clauses.backend.models")
    job_id = uuid.uuid4()
    full_item = models.InsuranceClauseImportItem(
        job_id=job_id,
        ordinal=1,
        clause_type="additional",
        name="企业财产保险附加载明地址保险条款",
        normalized_name="企业财产保险附加载明地址保险条款",
        category="企业财产险",
        content=(
            "企业财产保险附加载明地址保险条款\n"
            "第一条 本附加险约定载明地址为保险标的所在地，并作为赔偿处理依据。\n"
            "第二条 其他约定。"
        ),
        content_hash_exact="full",
        content_hash_normalized="full-normalized",
        source_ref={"file": "/tmp/source.docx"},
        validation_status="valid",
        review_status="pending",
        warnings=[],
        errors=[],
    )
    fragment_item = models.InsuranceClauseImportItem(
        job_id=job_id,
        ordinal=2,
        clause_type="additional",
        name="第一条 本附加险约定载明地址",
        normalized_name="第一条本附加险约定载明地址",
        category="企业财产险",
        content="第一条 本附加险约定载明地址为保险标的所在地，并作为赔偿处理依据。",
        content_hash_exact="fragment",
        content_hash_normalized="fragment-normalized",
        source_ref={"file": "/tmp/source.docx"},
        validation_status="valid",
        review_status="pending",
        warnings=[],
        errors=[],
    )

    service._apply_intra_job_fragment_quality_gate([full_item, fragment_item])

    assert full_item.validation_status == "valid"
    assert fragment_item.validation_status == "error"
    assert fragment_item.errors[0]["code"] == "article_fragment_within_complete_clause"
    assert fragment_item.errors[0]["parent_ordinal"] == 1


@pytest.mark.asyncio
async def test_validate_candidate_blocks_active_name_duplicate(monkeypatch):
    _load_clause_extension(monkeypatch)
    service = _service_module()
    duplicate_id = uuid.uuid4()
    db = AsyncMock()
    duplicate = SimpleNamespace(id=duplicate_id, is_active=True, created_at=None)
    first = SimpleNamespace(scalar_one_or_none=lambda: duplicate)
    second = SimpleNamespace(scalar_one_or_none=lambda: None)
    db.execute = AsyncMock(side_effect=[first, second])

    result = await service.validate_candidate(
        db,
        clause_type="main",
        name="某某财产险",
        normalized_name=service.normalize_name("某某财产险"),
        category="企业财产险",
        content="完整条款原文",
        content_hash_normalized=service.hash_normalized("完整条款原文"),
        applicable_main_clauses=[],
    )

    assert result.validation_status == "duplicate_blocked"
    assert result.duplicate_name_clause_id == duplicate_id
    assert result.errors[0]["code"] == "duplicate_name"


@pytest.mark.asyncio
async def test_start_import_job_creates_hidden_clause_import_run(monkeypatch, tmp_path):
    _load_clause_extension(monkeypatch)
    service = _service_module()
    user_id = uuid.uuid4()
    session_id = uuid.uuid4()
    run_id = uuid.uuid4()
    job = SimpleNamespace(
        id=uuid.uuid4(),
        status="uploaded",
        summary={"uploaded_files": [str(tmp_path / "source.docx")]},
        upload_root=str(tmp_path / "uploads"),
        artifact_root=str(tmp_path / "artifacts"),
        import_session_id=None,
        agent_run_id=None,
        current_phase="",
        updated_at=None,
    )
    Path(job.upload_root).mkdir(parents=True)
    Path(job.artifact_root).mkdir(parents=True)
    (Path(job.upload_root) / "source.docx").write_bytes(b"docx")
    session = SimpleNamespace(id=session_id, model_id="test-model")
    run = SimpleNamespace(id=run_id)
    db = AsyncMock()
    db.flush = AsyncMock()
    monkeypatch.setattr(
        service.session_svc,
        "create_session",
        AsyncMock(return_value=session),
    )
    monkeypatch.setattr(
        service.session_svc,
        "create_message",
        AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4())),
    )
    monkeypatch.setattr(service.session_svc, "update_session_status", AsyncMock())
    enqueue = AsyncMock(return_value=run)
    monkeypatch.setattr(service, "enqueue_start", enqueue)

    await service.start_import_job(
        db,
        job=job,
        user_id=user_id,
        user_root=str(tmp_path),
    )

    create_session = service.session_svc.create_session
    assert create_session.await_args.kwargs["agent_id"] == "clause_importer"
    assert create_session.await_args.kwargs["is_internal"] is True
    payload = enqueue.await_args.kwargs["payload"]
    assert payload["agent_id"] == "clause_importer"
    assert payload["tool_profile"] == "child"
    assert payload["allowed_tools"] == service.IMPORT_ALLOWED_TOOLS
    assert "clause_atoms.json" in payload["user_message"]
    session_dir = tmp_path / "sessions" / str(session_id)
    assert Path(job.upload_root).is_relative_to(session_dir)
    assert Path(job.artifact_root).is_relative_to(session_dir)
    assert (Path(job.upload_root) / "source.docx").read_bytes() == b"docx"
    from workspace.manager import validate_path
    assert validate_path(str(session_dir), job.upload_root) == str(Path(job.upload_root).resolve())
    assert str(session_dir) in payload["user_message"]
    assert job.import_session_id == session_id
    assert job.agent_run_id == run_id
    assert job.status == "running"


@pytest.mark.asyncio
async def test_list_sessions_excludes_internal_sessions():
    from session import service as session_svc

    count_result = SimpleNamespace(scalar_one=lambda: 0)
    rows_result = SimpleNamespace(
        scalars=lambda: SimpleNamespace(all=lambda: [])
    )
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=[count_result, rows_result])

    await session_svc.list_sessions(db, uuid.uuid4())

    count_stmt = db.execute.await_args_list[0].args[0]
    list_stmt = db.execute.await_args_list[1].args[0]
    assert "is_internal" in str(count_stmt)
    assert "false" in str(count_stmt).lower()
    assert "is_internal" in str(list_stmt)
    assert "false" in str(list_stmt).lower()


def test_clause_extension_page_schema_uses_agentd_envelope(monkeypatch):
    _load_clause_extension(monkeypatch)
    runtime = get_extension_registry().get_runtime("agentd-insurance-clauses")

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(runtime.router.router, prefix=runtime.router.prefix)
    client = TestClient(app)

    response = client.get("/api/extensions/agentd-insurance-clauses/page-schema")

    assert response.status_code == 200
    assert response.json()["data"]["kind"] == "info_panel"


def test_clause_import_write_routes_require_admin(monkeypatch):
    _load_clause_extension(monkeypatch)
    runtime = get_extension_registry().get_runtime("agentd-insurance-clauses")

    from api.deps import require_admin
    from fastapi.routing import APIRoute

    admin_routes = {
        ("POST", "/import-jobs"),
        ("GET", "/import-jobs"),
        ("GET", "/import-jobs/{job_id}"),
        ("POST", "/import-jobs/{job_id}/start"),
        ("POST", "/import-jobs/{job_id}/cancel"),
        ("GET", "/import-jobs/{job_id}/messages"),
        ("POST", "/import-jobs/{job_id}/messages"),
        ("POST", "/import-jobs/{job_id}/ingest"),
        ("GET", "/import-jobs/{job_id}/items"),
        ("PATCH", "/import-jobs/{job_id}/items/{item_id}"),
        ("POST", "/import-jobs/{job_id}/items/bulk-review"),
        ("POST", "/import-jobs/{job_id}/commit"),
        ("PATCH", "/clauses/{clause_id}"),
    }
    seen = set()
    for route in runtime.router.router.routes:
        if not isinstance(route, APIRoute):
            continue
        for method in route.methods or set():
            key = (method, route.path)
            if key not in admin_routes:
                continue
            seen.add(key)
            assert any(dep.call is require_admin for dep in route.dependant.dependencies), key

    assert seen == admin_routes


def test_clause_library_read_routes_allow_normal_user(monkeypatch):
    _load_clause_extension(monkeypatch)
    runtime = get_extension_registry().get_runtime("agentd-insurance-clauses")

    from api.deps import get_current_user, require_admin
    from fastapi.routing import APIRoute

    read_routes = {
        ("GET", "/clauses/search"),
        ("GET", "/clauses/{clause_id}"),
    }
    seen = set()
    for route in runtime.router.router.routes:
        if not isinstance(route, APIRoute):
            continue
        for method in route.methods or set():
            key = (method, route.path)
            if key not in read_routes:
                continue
            seen.add(key)
            calls = [dep.call for dep in route.dependant.dependencies]
            assert get_current_user in calls, key
            assert require_admin not in calls, key

    assert seen == read_routes


@pytest.mark.asyncio
async def test_clause_search_response_meta_uses_limit_offset(monkeypatch):
    _load_clause_extension(monkeypatch)
    router_module = _router_module()

    async def fake_search_clauses(db, **kwargs):
        assert kwargs["limit"] == 50
        assert kwargs["offset"] == 100
        return [SimpleNamespace(id=uuid.uuid4())], 450

    monkeypatch.setattr(router_module.service, "search_clauses", fake_search_clauses)
    monkeypatch.setattr(
        router_module.service,
        "serialize_clause",
        lambda clause, include_content=False: {"id": str(clause.id)},
    )

    response = await router_module.search_clauses(
        limit=50,
        offset=100,
        db=object(),
        current_user=object(),
    )

    assert response["meta"] == {"total": 450, "page": 3, "page_size": 50}
