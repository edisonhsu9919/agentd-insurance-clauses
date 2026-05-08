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
    assert profile.allowed_tools == ["list_dir", "file_read", "clause_atom_emit_batch"]
    assert "dedicated insurance clause import agent" in profile.content
    assert "Read the source manifest first" in profile.content
    assert "clause_atom_emit_batch" in profile.content
    assert "validate it, run duplicate checks, and ingest it" in profile.content
    assert "Required JSON artifact" not in profile.content
    assert "top-level field" in profile.content


def test_clause_extension_manifest_is_v020(monkeypatch):
    runtime = _load_clause_extension(monkeypatch)

    assert runtime.manifest.version == "0.2.0"


def test_clause_extension_tools_enter_registry(monkeypatch):
    _load_clause_extension(monkeypatch)

    from tools.registry import get_registry

    registry = get_registry()

    for name in (
        "clause_import_items_ingest",
        "clause_atom_emit_batch",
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
        summary={"uploaded_files": [str(tmp_path / "source.txt")]},
        upload_root=str(tmp_path / "uploads"),
        artifact_root=str(tmp_path / "artifacts"),
        import_session_id=None,
        agent_run_id=None,
        current_phase="",
        updated_at=None,
    )
    Path(job.upload_root).mkdir(parents=True)
    Path(job.artifact_root).mkdir(parents=True)
    (Path(job.upload_root) / "source.txt").write_text("完整条款原文", encoding="utf-8")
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
    assert "manifest_path:" in payload["user_message"]
    assert "source_count: 1" in payload["user_message"]
    assert "Do not read original uploads" in payload["user_message"]
    session_dir = tmp_path / "sessions" / str(session_id)
    assert Path(job.upload_root).is_relative_to(session_dir)
    assert Path(job.artifact_root).is_relative_to(session_dir)
    assert (Path(job.upload_root) / "source.txt").read_text(encoding="utf-8") == "完整条款原文"
    preprocessing = job.summary["preprocessing"]
    assert preprocessing["status"] == "ok"
    assert preprocessing["total_text_chars"] == len("完整条款原文")
    assert Path(preprocessing["manifest_path"]).is_file()
    assert Path(preprocessing["system_manifest_path"]).is_file()
    assert (Path(preprocessing["source_dir"]) / "source_001.md").is_file()
    assert job.summary["import_pipeline"]["mode"] == "direct"
    from workspace.manager import validate_path
    assert validate_path(str(session_dir), job.upload_root) == str(Path(job.upload_root).resolve())
    assert str(session_dir) in payload["user_message"]
    assert job.import_session_id == session_id
    assert job.agent_run_id == run_id
    assert job.status == "running"


@pytest.mark.asyncio
async def test_preprocess_import_job_sources_writes_manifest_and_normalized_text(monkeypatch, tmp_path):
    _load_clause_extension(monkeypatch)
    preprocess = importlib.import_module("agentd_ext_agentd_insurance_clauses.backend.preprocess")

    upload_root = tmp_path / "uploads"
    artifact_root = tmp_path / "artifacts"
    upload_root.mkdir()
    artifact_root.mkdir()
    (upload_root / ".DS_Store").write_bytes(b"metadata")
    (upload_root / "clause.txt").write_text("第一条 完整条款原文", encoding="utf-8")
    job = SimpleNamespace(
        upload_root=str(upload_root),
        artifact_root=str(artifact_root),
        summary={},
    )

    result = await preprocess.preprocess_import_job_sources(job)

    assert result["status"] == "ok"
    assert result["ok_count"] == 1
    assert result["skipped_count"] == 1
    manifest_path = Path(result["manifest_path"])
    source_path = Path(result["source_dir"]) / "source_001.md"
    assert manifest_path.is_file()
    assert source_path.is_file()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["schema_version"] == "insurance_clause_sources.v1"
    assert manifest["total_text_chars"] == len("第一条 完整条款原文")
    assert manifest["files"][0]["source_id"] == "source_001"
    assert "original_path" not in manifest["files"][0]
    system_manifest = json.loads(Path(result["system_manifest_path"]).read_text(encoding="utf-8"))
    assert system_manifest["files"][0]["extraction_status"] == "skipped"
    assert "original_path" in system_manifest["files"][1]
    assert "完整条款原文" in source_path.read_text(encoding="utf-8")
    assert "original_path:" not in source_path.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_large_import_starts_forced_chunk_run(monkeypatch, tmp_path):
    _load_clause_extension(monkeypatch)
    service = _service_module()
    user_id = uuid.uuid4()
    session_id = uuid.uuid4()
    run_id = uuid.uuid4()
    upload_root = tmp_path / "uploads"
    artifact_root = tmp_path / "artifacts"
    upload_root.mkdir()
    artifact_root.mkdir()
    for index in range(1, 56):
        (upload_root / f"source-{index:03d}.txt").write_text(f"完整条款原文 {index}", encoding="utf-8")
    job = SimpleNamespace(
        id=uuid.uuid4(),
        status="uploaded",
        summary={"uploaded_files": []},
        upload_root=str(upload_root),
        artifact_root=str(artifact_root),
        import_session_id=None,
        agent_run_id=None,
        current_phase="",
        updated_at=None,
    )
    db = AsyncMock()
    db.flush = AsyncMock()
    monkeypatch.setattr(
        service.session_svc,
        "create_session",
        AsyncMock(return_value=SimpleNamespace(id=session_id, model_id="test-model")),
    )
    monkeypatch.setattr(
        service.session_svc,
        "create_message",
        AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4())),
    )
    monkeypatch.setattr(service.session_svc, "update_session_status", AsyncMock())
    enqueue = AsyncMock(return_value=SimpleNamespace(id=run_id))
    monkeypatch.setattr(service, "enqueue_start", enqueue)

    await service.start_import_job(db, job=job, user_id=user_id, user_root=str(tmp_path))

    pipeline = job.summary["import_pipeline"]
    assert pipeline["mode"] == "forced_chunk"
    assert pipeline["chunk_count"] == 3
    assert pipeline["chunks"][0]["status"] == "queued"
    user_message = enqueue.await_args.kwargs["payload"]["user_message"]
    assert "mode: forced_chunk" in user_message
    assert "chunk_index: 1" in user_message
    assert "chunk_source_ids: source_001" in user_message
    assert "clause_atom_emit_batch" in user_message
    assert "Do not write clause_atoms_part_NNN.json" in user_message


@pytest.mark.asyncio
async def test_ingest_clause_atoms_merges_part_artifacts(monkeypatch, tmp_path):
    _load_clause_extension(monkeypatch)
    service = _service_module()
    artifact_root = tmp_path / "artifacts"
    artifact_root.mkdir()
    part_payload = {
        "schema_version": "insurance_clauses.v1",
        "source_summary": {
            "files": ["source_001.md"],
            "importability": "importable",
            "notes": ["part ok"],
        },
        "items": [{
            "clause_type": "main",
            "name": "测试条款",
            "category": "企业财产险",
            "is_active": True,
            "content": "完整条款原文",
            "applicable_main_clauses": [],
            "tags": [],
            "source_ref": {"file": "source_001.md"},
            "metadata": {},
        }],
    }
    (artifact_root / "clause_atoms_part_001.json").write_text(
        json.dumps(part_payload, ensure_ascii=False),
        encoding="utf-8",
    )
    job_id = uuid.uuid4()
    job = SimpleNamespace(
        id=job_id,
        status="running",
        artifact_root=str(artifact_root),
        summary={},
        current_phase="",
        completed_at=None,
        updated_at=None,
    )

    class FakeDb:
        execute = AsyncMock()
        flush = AsyncMock()

        def add(self, item):
            pass

    async def build_item(db, job_id, ordinal, atom):
        return SimpleNamespace(
            id=uuid.uuid4(),
            job_id=job_id,
            ordinal=ordinal,
            clause_type=atom["clause_type"],
            name=atom["name"],
            normalized_name=service.normalize_name(atom["name"]),
            category=atom["category"],
            is_active=True,
            content=atom["content"],
            content_hash_exact="exact",
            content_hash_normalized="normalized",
            applicable_main_clauses=[],
            tags=[],
            source_ref=atom["source_ref"],
            metadata_json={},
            validation_status="valid",
            review_status="pending",
            duplicate_name_clause_id=None,
            duplicate_content_clause_id=None,
            warnings=[],
            errors=[],
            created_at=None,
            updated_at=None,
        )

    monkeypatch.setattr(service, "_build_import_item", build_item)

    result = await service.ingest_clause_atoms(FakeDb(), job=job)

    assert result["status"] == "extracted"
    assert (artifact_root / "clause_atoms.json").is_file()
    assert job.summary["merged_part_count"] == 1
    assert job.summary["item_count"] == 1


@pytest.mark.asyncio
async def test_emit_clause_atom_batch_writes_json_safe_part_artifact(monkeypatch, tmp_path):
    _load_clause_extension(monkeypatch)
    service = _service_module()
    artifact_root = tmp_path / "artifacts"
    source_dir = artifact_root / "preprocessed_sources"
    source_dir.mkdir(parents=True)
    source_path = source_dir / "source_001.md"
    source_text = "第一条 以下称\"共保人\"。\n第二条 路径 C:\\claims\\2026。"
    source_path.write_text(
        "---\nsource_id: source_001\noriginal_filename: clause.docx\nkind: docx\n---\n\n" + source_text,
        encoding="utf-8",
    )
    manifest = {
        "schema_version": "insurance_clause_sources.v1",
        "source_count": 1,
        "files": [{
            "source_id": "source_001",
            "original_filename": "clause.docx",
            "normalized_text_path": str(source_path),
            "kind": "docx",
            "text_chars": len(source_text),
            "warnings": [],
        }],
    }
    manifest_path = source_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    job = SimpleNamespace(
        id=uuid.uuid4(),
        artifact_root=str(artifact_root),
        summary={
            "preprocessing": {"manifest_path": str(manifest_path), "source_dir": str(source_dir)},
            "import_pipeline": {
                "mode": "forced_chunk",
                "current_chunk_index": 1,
                "chunk_count": 1,
                "completed_chunks": [],
                "failed_chunks": [],
                "chunks": [{
                    "index": 1,
                    "source_ids": ["source_001"],
                    "source_range": "source_001",
                    "artifact_path": str(artifact_root / "clause_atoms_part_001.json"),
                    "status": "queued",
                }],
            },
        },
        updated_at=None,
    )

    class FakeDb:
        flush = AsyncMock()

    result = await service.emit_clause_atom_batch(
        FakeDb(),
        job=job,
        chunk_index=1,
        items=[{
            "source_id": "source_001",
            "name": "企业财产保险附加共保人保险条款",
            "clause_type": "additional",
            "category": "企业财产险",
            "applicable_main_clauses": ["企业财产保险"],
            "tags": ["共保人"],
            "metadata": {"version": "2026版"},
        }],
    )

    assert result["accepted"] == 1
    artifact = json.loads((artifact_root / "clause_atoms_part_001.json").read_text(encoding="utf-8"))
    assert artifact["items"][0]["content"] == source_text
    assert artifact["items"][0]["metadata"]["original_filename"] == "clause.docx"
    assert artifact["source_summary"]["emitted_source_ids"] == ["source_001"]

    again = await service.emit_clause_atom_batch(
        FakeDb(),
        job=job,
        chunk_index=1,
        items=[{
            "source_id": "source_001",
            "name": "企业财产保险附加共保人保险条款",
            "clause_type": "additional",
            "category": "企业财产险",
            "applicable_main_clauses": ["企业财产保险"],
            "tags": ["共保人"],
            "metadata": {"version": "2026版"},
        }],
    )
    assert again["already_accepted"] == 1

    conflict = await service.emit_clause_atom_batch(
        FakeDb(),
        job=job,
        chunk_index=1,
        items=[{
            "source_id": "source_001",
            "name": "不同条款名称",
            "clause_type": "additional",
            "category": "企业财产险",
        }],
    )
    assert conflict["conflicts"][0]["source_id"] == "source_001"


@pytest.mark.asyncio
async def test_emit_clause_atom_batch_rejects_bad_items_without_failing_batch(monkeypatch, tmp_path):
    _load_clause_extension(monkeypatch)
    service = _service_module()
    artifact_root = tmp_path / "artifacts"
    source_dir = artifact_root / "preprocessed_sources"
    source_dir.mkdir(parents=True)
    source_path = source_dir / "source_001.md"
    source_path.write_text("---\nsource_id: source_001\n---\n\n完整条款原文", encoding="utf-8")
    manifest_path = source_dir / "manifest.json"
    manifest_path.write_text(json.dumps({
        "schema_version": "insurance_clause_sources.v1",
        "files": [{
            "source_id": "source_001",
            "original_filename": "source.docx",
            "normalized_text_path": str(source_path),
            "kind": "docx",
            "text_chars": 6,
            "warnings": [],
        }],
    }), encoding="utf-8")
    job = SimpleNamespace(
        id=uuid.uuid4(),
        artifact_root=str(artifact_root),
        summary={
            "preprocessing": {"manifest_path": str(manifest_path), "source_dir": str(source_dir)},
            "import_pipeline": {
                "mode": "forced_chunk",
                "current_chunk_index": 1,
                "chunks": [{
                    "index": 1,
                    "source_ids": ["source_001"],
                    "source_range": "source_001",
                    "artifact_path": str(artifact_root / "clause_atoms_part_001.json"),
                    "status": "queued",
                }],
            },
        },
        updated_at=None,
    )

    class FakeDb:
        flush = AsyncMock()

    result = await service.emit_clause_atom_batch(
        FakeDb(),
        job=job,
        chunk_index=1,
        items=[
            {"source_id": "source_001", "name": "", "clause_type": "main", "category": "企业财产险"},
            {"source_id": "source_999", "name": "越界", "clause_type": "main", "category": "企业财产险"},
            {"source_id": "source_001", "name": "有效条款", "clause_type": "main", "category": "企业财产险"},
        ],
    )

    assert result["accepted"] == 1
    assert len(result["rejected"]) == 2
    assert result["artifact_items"] == 1


def test_refresh_preprocessing_paths_rewrites_manifest_normalized_paths(monkeypatch, tmp_path):
    _load_clause_extension(monkeypatch)
    service = _service_module()
    artifact_root = tmp_path / "new-artifacts"
    source_dir = artifact_root / "preprocessed_sources"
    source_dir.mkdir(parents=True)
    (source_dir / "source_001.md").write_text("new source", encoding="utf-8")
    old_path = tmp_path / "old-artifacts" / "preprocessed_sources" / "source_001.md"
    payload = {
        "schema_version": "insurance_clause_sources.v1",
        "files": [{
            "source_id": "source_001",
            "original_filename": "source.docx",
            "normalized_text_path": str(old_path),
            "kind": "docx",
            "text_chars": 10,
            "warnings": [],
        }],
    }
    (source_dir / "manifest.json").write_text(json.dumps(payload), encoding="utf-8")
    (source_dir / "manifest.system.json").write_text(json.dumps(payload), encoding="utf-8")
    job = SimpleNamespace(
        artifact_root=str(artifact_root),
        summary={
            "preprocessing": {
                "manifest_path": str(old_path.parent / "manifest.json"),
                "system_manifest_path": str(old_path.parent / "manifest.system.json"),
                "source_dir": str(old_path.parent),
            },
            "import_pipeline": {
                "mode": "forced_chunk",
                "chunks": [{
                    "index": 1,
                    "artifact_path": str(tmp_path / "old-artifacts" / "clause_atoms_part_001.json"),
                }],
            },
        },
    )

    service._refresh_preprocessing_paths(job)

    refreshed = json.loads((source_dir / "manifest.json").read_text(encoding="utf-8"))
    refreshed_system = json.loads((source_dir / "manifest.system.json").read_text(encoding="utf-8"))
    expected_path = str(source_dir / "source_001.md")
    assert refreshed["files"][0]["normalized_text_path"] == expected_path
    assert refreshed_system["files"][0]["normalized_text_path"] == expected_path
    assert job.summary["preprocessing"]["manifest_path"] == str(source_dir / "manifest.json")
    assert job.summary["import_pipeline"]["chunks"][0]["artifact_path"] == str(artifact_root / "clause_atoms_part_001.json")


@pytest.mark.asyncio
async def test_emit_clause_atom_batch_uses_current_root_when_manifest_path_is_stale(monkeypatch, tmp_path):
    _load_clause_extension(monkeypatch)
    service = _service_module()
    artifact_root = tmp_path / "new-artifacts"
    source_dir = artifact_root / "preprocessed_sources"
    source_dir.mkdir(parents=True)
    stale_source = tmp_path / "old-artifacts" / "preprocessed_sources" / "source_026.md"
    source_path = source_dir / "source_026.md"
    source_path.write_text("---\nsource_id: source_026\n---\n\n当前批次条款原文", encoding="utf-8")
    manifest_path = source_dir / "manifest.json"
    manifest_path.write_text(json.dumps({
        "schema_version": "insurance_clause_sources.v1",
        "files": [{
            "source_id": "source_026",
            "original_filename": "source.docx",
            "normalized_text_path": str(stale_source),
            "kind": "docx",
            "text_chars": 8,
            "warnings": [],
        }],
    }), encoding="utf-8")
    job = SimpleNamespace(
        id=uuid.uuid4(),
        artifact_root=str(artifact_root),
        summary={
            "preprocessing": {"manifest_path": str(manifest_path), "source_dir": str(source_dir)},
            "import_pipeline": {
                "mode": "forced_chunk",
                "current_chunk_index": 2,
                "chunks": [{
                    "index": 2,
                    "source_ids": ["source_026"],
                    "source_range": "source_026",
                    "artifact_path": str(artifact_root / "clause_atoms_part_002.json"),
                    "status": "queued",
                }],
            },
        },
        updated_at=None,
    )

    class FakeDb:
        flush = AsyncMock()

    result = await service.emit_clause_atom_batch(
        FakeDb(),
        job=job,
        chunk_index=2,
        items=[{"source_id": "source_026", "name": "当前批次条款", "clause_type": "main", "category": "企业财产险"}],
    )

    assert result["accepted"] == 1
    artifact = json.loads((artifact_root / "clause_atoms_part_002.json").read_text(encoding="utf-8"))
    assert artifact["items"][0]["content"] == "当前批次条款原文"


@pytest.mark.asyncio
async def test_maybe_auto_ingest_generated_part_artifact(monkeypatch, tmp_path):
    _load_clause_extension(monkeypatch)
    service = _service_module()
    artifact_root = tmp_path / "artifacts"
    source_dir = artifact_root / "preprocessed_sources"
    source_dir.mkdir(parents=True)
    source_path = source_dir / "source_001.md"
    source_path.write_text("---\nsource_id: source_001\n---\n\n完整条款原文", encoding="utf-8")
    manifest_path = source_dir / "manifest.json"
    manifest_path.write_text(json.dumps({
        "schema_version": "insurance_clause_sources.v1",
        "files": [{
            "source_id": "source_001",
            "original_filename": "source.docx",
            "normalized_text_path": str(source_path),
            "kind": "docx",
            "text_chars": 6,
            "warnings": [],
        }],
    }), encoding="utf-8")
    run_id = uuid.uuid4()
    job = SimpleNamespace(
        id=uuid.uuid4(),
        status="running",
        agent_run_id=run_id,
        artifact_root=str(artifact_root),
        summary={
            "preprocessing": {"manifest_path": str(manifest_path), "source_dir": str(source_dir)},
            "import_pipeline": {
                "mode": "forced_chunk",
                "current_chunk_index": 1,
                "chunk_count": 1,
                "completed_chunks": [],
                "failed_chunks": [],
                "chunks": [{
                    "index": 1,
                    "source_ids": ["source_001"],
                    "source_range": "source_001",
                    "artifact_path": str(artifact_root / "clause_atoms_part_001.json"),
                    "status": "queued",
                }],
            },
        },
        import_session_id=None,
        current_phase="",
        error=None,
        completed_at=None,
        updated_at=None,
    )

    class FakeDb:
        execute = AsyncMock()

        async def get(self, model, item_id):
            return SimpleNamespace(id=item_id, status="completed", error=None, payload={"model_id": "test-model"})

        async def flush(self):
            pass

        def add(self, item):
            pass

    async def build_item(db, job_id, ordinal, atom):
        return SimpleNamespace(
            id=uuid.uuid4(),
            job_id=job_id,
            ordinal=ordinal,
            clause_type=atom["clause_type"],
            name=atom["name"],
            normalized_name=service.normalize_name(atom["name"]),
            category=atom["category"],
            is_active=True,
            content=atom["content"],
            content_hash_exact="exact",
            content_hash_normalized="normalized",
            applicable_main_clauses=[],
            tags=[],
            source_ref=atom["source_ref"],
            metadata_json=atom["metadata"],
            validation_status="valid",
            review_status="pending",
            duplicate_name_clause_id=None,
            duplicate_content_clause_id=None,
            warnings=[],
            errors=[],
            created_at=None,
            updated_at=None,
        )

    monkeypatch.setattr(service, "_build_import_item", build_item)
    await service.emit_clause_atom_batch(
        FakeDb(),
        job=job,
        chunk_index=1,
        items=[{"source_id": "source_001", "name": "有效条款", "clause_type": "main", "category": "企业财产险"}],
    )

    await service.maybe_auto_ingest_import_job(FakeDb(), job=job)

    assert job.status == "extracted"
    assert job.summary["import_pipeline"]["completed_chunks"][0]["index"] == 1
    assert job.summary["item_count"] == 1


@pytest.mark.asyncio
async def test_forced_chunk_completion_enqueues_next_chunk(monkeypatch, tmp_path):
    _load_clause_extension(monkeypatch)
    service = _service_module()
    artifact_root = tmp_path / "artifacts"
    artifact_root.mkdir()
    (artifact_root / "clause_atoms_part_001.json").write_text(json.dumps({
        "schema_version": "insurance_clauses.v1",
        "source_summary": {"files": ["source_001.md"], "importability": "importable", "notes": []},
        "items": [],
    }), encoding="utf-8")
    run_id = uuid.uuid4()
    job = SimpleNamespace(
        id=uuid.uuid4(),
        status="running",
        agent_run_id=run_id,
        artifact_root=str(artifact_root),
        summary={
            "preprocessing": {
                "manifest_path": str(artifact_root / "preprocessed_sources" / "manifest.json"),
                "source_dir": str(artifact_root / "preprocessed_sources"),
                "source_count": 2,
            },
            "import_pipeline": {
                "mode": "forced_chunk",
                "chunk_count": 2,
                "current_chunk_index": 1,
                "completed_chunks": [],
                "failed_chunks": [],
                "chunks": [
                    {
                        "index": 1,
                        "source_ids": ["source_001"],
                        "source_range": "source_001",
                        "artifact_path": str(artifact_root / "clause_atoms_part_001.json"),
                        "status": "queued",
                    },
                    {
                        "index": 2,
                        "source_ids": ["source_002"],
                        "source_range": "source_002",
                        "artifact_path": str(artifact_root / "clause_atoms_part_002.json"),
                        "status": "pending",
                    },
                ],
            },
        },
        import_session_id=None,
        current_phase="",
        error=None,
        completed_at=None,
        updated_at=None,
    )

    class FakeDb:
        async def get(self, model, item_id):
            return SimpleNamespace(id=item_id, status="completed", error=None, model_id="test-model")

        async def flush(self):
            pass

    enqueue_next = AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4()))
    monkeypatch.setattr(service, "_enqueue_import_agent_run", enqueue_next)

    await service.maybe_auto_ingest_import_job(
        FakeDb(),
        job=job,
        user_id=uuid.uuid4(),
        user_root=str(tmp_path),
    )

    pipeline = job.summary["import_pipeline"]
    assert pipeline["completed_chunks"][0]["index"] == 1
    assert pipeline["current_chunk_index"] == 2
    assert job.status == "running"
    enqueue_next.assert_awaited_once()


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
        ("POST", "/import-jobs/{job_id}/items/bulk-update"),
        ("POST", "/import-jobs/{job_id}/commit"),
        ("POST", "/clauses/bulk-delete"),
        ("POST", "/clauses/bulk-update"),
        ("PATCH", "/clauses/{clause_id}"),
        ("DELETE", "/clauses/{clause_id}"),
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


@pytest.mark.asyncio
async def test_update_clause_supports_v011_management_fields(monkeypatch):
    _load_clause_extension(monkeypatch)
    service = _service_module()

    class FakeDb:
        flushed = False

        async def flush(self):
            self.flushed = True

    clause = SimpleNamespace(
        clause_type="main",
        category="企业财产险",
        is_active=True,
        applicable_main_clauses=[],
        tags=[],
        metadata_json={},
        updated_at=None,
    )
    db = FakeDb()

    updated = await service.update_clause(
        db,
        clause=clause,
        updates={
            "clause_type": "additional",
            "category": "工程险",
            "applicable_main_clauses": ["工程保险"],
            "tags": ["bulk"],
            "is_active": False,
        },
    )

    assert updated.clause_type == "additional"
    assert updated.category == "工程险"
    assert updated.applicable_main_clauses == ["工程保险"]
    assert updated.tags == ["bulk"]
    assert updated.is_active is False
    assert db.flushed is True


@pytest.mark.asyncio
async def test_update_clause_rejects_unknown_category(monkeypatch):
    _load_clause_extension(monkeypatch)
    service = _service_module()

    with pytest.raises(service.ClauseServiceError) as exc:
        await service.update_clause(
            SimpleNamespace(flush=AsyncMock()),
            clause=SimpleNamespace(),
            updates={"category": "火星险"},
        )

    assert exc.value.code == "BAD_CATEGORY"
    assert "企业财产险" in exc.value.message


@pytest.mark.asyncio
async def test_bulk_update_import_items_revalidates_and_preserves_review_status(monkeypatch):
    _load_clause_extension(monkeypatch)
    service = _service_module()

    class FakeDb:
        flushed = False

        async def flush(self):
            self.flushed = True

    job = SimpleNamespace(id=uuid.uuid4(), status="extracted", updated_at=None)
    item = SimpleNamespace(
        id=uuid.uuid4(),
        job_id=job.id,
        clause_type="main",
        name="测试条款",
        normalized_name="测试条款",
        category="企业财产险",
        is_active=True,
        content="完整条款原文",
        content_hash_normalized="hash",
        applicable_main_clauses=[],
        tags=[],
        validation_status="valid",
        review_status="approved",
        duplicate_name_clause_id=None,
        duplicate_content_clause_id=None,
        warnings=[],
        errors=[],
        updated_at=None,
    )
    monkeypatch.setattr(service, "list_import_items", AsyncMock(return_value=[item]))
    monkeypatch.setattr(
        service,
        "validate_candidate",
        AsyncMock(return_value=service.DuplicateResult(
            "warning",
            None,
            None,
            [{"code": "missing_applicable_main_clauses", "message": "missing"}],
            [],
        )),
    )

    updated = await service.bulk_update_import_items(
        FakeDb(),
        job=job,
        item_ids=[item.id],
        updates={
            "clause_type": "additional",
            "category": "工程险",
            "applicable_main_clauses": ["工程保险"],
        },
    )

    assert updated == [item]
    assert item.clause_type == "additional"
    assert item.category == "工程险"
    assert item.applicable_main_clauses == ["工程保险"]
    assert item.validation_status == "warning"
    assert item.review_status == "approved"
    assert job.status == "reviewing"


@pytest.mark.asyncio
async def test_maybe_auto_ingest_completed_run_calls_ingest(monkeypatch):
    _load_clause_extension(monkeypatch)
    service = _service_module()

    run_id = uuid.uuid4()
    job = SimpleNamespace(
        status="running",
        agent_run_id=run_id,
        summary={},
    )

    class FakeDb:
        async def get(self, model, item_id):
            return SimpleNamespace(id=item_id, status="completed", error=None)

        async def flush(self):
            pass

    ingest = AsyncMock(return_value={"status": "extracted", "items": []})
    monkeypatch.setattr(service, "ingest_clause_atoms", ingest)

    result = await service.maybe_auto_ingest_import_job(FakeDb(), job=job)

    assert result is job
    ingest.assert_awaited_once()


@pytest.mark.asyncio
async def test_maybe_auto_ingest_failed_run_salvages_valid_artifact(monkeypatch):
    _load_clause_extension(monkeypatch)
    service = _service_module()

    run_id = uuid.uuid4()
    job = SimpleNamespace(
        status="running",
        agent_run_id=run_id,
        summary={},
    )

    class FakeDb:
        async def get(self, model, item_id):
            return SimpleNamespace(id=item_id, status="failed", error="provider connection failed")

        async def flush(self):
            pass

    async def ingest(db, *, job, artifact_path=None):
        job.status = "extracted"
        job.summary = {**(job.summary or {}), "artifact_path": "/tmp/clause_atoms.json"}
        return {"status": "extracted", "items": []}

    monkeypatch.setattr(service, "ingest_clause_atoms", ingest)

    await service.maybe_auto_ingest_import_job(FakeDb(), job=job)

    assert job.status == "extracted"
    assert job.summary["agent_run_status"] == "failed"
    assert job.summary["artifact_available"] is True
    assert job.summary["artifact_ingested_after_failed_run"] is True


@pytest.mark.asyncio
async def test_maybe_auto_ingest_invalid_artifact_sets_artifact_invalid(monkeypatch):
    _load_clause_extension(monkeypatch)
    service = _service_module()

    run_id = uuid.uuid4()
    job = SimpleNamespace(
        status="running",
        agent_run_id=run_id,
        artifact_root="/tmp/import",
        summary={},
        error=None,
        current_phase="",
        completed_at=None,
        updated_at=None,
    )

    class FakeDb:
        async def get(self, model, item_id):
            return SimpleNamespace(id=item_id, status="completed", error=None)

        async def flush(self):
            pass

    async def fail_ingest(*args, **kwargs):
        raise service.ClauseServiceError("INVALID_ARTIFACT", "Unsupported clause artifact schema_version", 400)

    monkeypatch.setattr(service, "ingest_clause_atoms", fail_ingest)

    await service.maybe_auto_ingest_import_job(FakeDb(), job=job)

    assert job.status == "artifact_invalid"
    assert job.summary["auto_ingest_attempted"] is True
    assert "Unsupported clause artifact" in job.summary["artifact_validation_error"]
