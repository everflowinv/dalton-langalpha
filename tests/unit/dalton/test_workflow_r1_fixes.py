"""Unit tests for lane 152 (round 2):
- workflow check_draft suppression (config markers only, no DB fallback)
- lightweight workflow script preflight (compile-only hard fail, undeclared-variable hints)
- compact terminal workflow run summary (.agents/workflow-runs/<thread>/<run_id>.json)
- audit-cache figure_ids stable keys
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import pytest
from langchain_core.messages import ToolMessage
from langgraph.types import Command

from ptc_agent.agent.middleware.background_subagent import dispatch as dispatch_mod
from ptc_agent.agent.middleware.background_subagent.middleware import (
    BackgroundSubagentMiddleware,
)
from ptc_agent.agent.middleware.background_subagent.registry import (
    BackgroundTask,
    BackgroundTaskRegistry,
)
from ptc_agent.agent.middleware.background_subagent.workflow import tool as wf_tool_mod
from ptc_agent.agent.middleware.background_subagent.workflow.driver import (
    WorkflowDriver,
    WorkflowRunError,
    WorkflowRunSpec,
)
from ptc_agent.agent.middleware.background_subagent.workflow.engine import (
    WorkflowLimits,
    compile_check,
    run_workflow_script,
)
from ptc_agent.agent.middleware.background_subagent.workflow.prebuilt import (
    PrebuiltWorkflowRegistry,
)
from ptc_agent.core.sandbox import wsfiles_transfer_runtime as ws_rt
from src.dalton import settings as dalton_settings
from src.dalton.profile import DeploymentProfile
from src.dalton.publish import audit as audit_mod
from src.dalton.publish import service as publish_svc
from src.dalton.tools import publish_tools as publish_tools_mod
from src.dalton.workflows.preflight_check import (
    WorkflowPreflightError,
    check_workflow_script,
    scan_workflow_script_issues,
)
from src.dalton.workflows.run_summary import workflow_run_summary_path
from src.server.services.persistence import transfer as transfer_mod


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _MemBackend:
    """Minimal in-memory filesystem backend for check_draft / workflow driver tests."""

    def __init__(self, files: dict[str, str] | None = None) -> None:
        self.files: dict[str, str] = dict(files or {})

    async def aread_text(self, path: str) -> str | None:
        return self.files.get(path)

    async def awrite_text(self, path: str, content: str) -> bool:
        self.files[path] = content
        return True

    async def aexists(self, path: str) -> bool:
        return path in self.files


def _make_sample_audit(
    *,
    draft_sha: str = "a" * 64,
    inputs_sha: str = "b" * 64,
    config_sha: str = "c" * 64,
    audit_model: str = "gemini-4-neon-medium-oauth",
    prompt_version: str = "audit_v8",
    matches: list[dict[str, Any]] | None = None,
    contradicted: list[dict[str, Any]] | None = None,
    unverified: list[dict[str, Any]] | None = None,
    uncertain: list[dict[str, Any]] | None = None,
) -> audit_mod.AuditResult:
    matches_list = list(matches or [])
    contradicted_list = list(contradicted or [])
    unverified_list = list(unverified or [])
    uncertain_list = list(uncertain or [])
    unmatched = contradicted_list + unverified_list
    return audit_mod.AuditResult(
        draft_sha256=draft_sha,
        figures=len(matches_list) + len(unmatched) + len(uncertain_list),
        matched=len(matches_list),
        exempt=0,
        unmatched=unmatched,
        matches=matches_list,
        contradicted=contradicted_list,
        unverified=unverified_list,
        uncertain=uncertain_list,
        incidental=[],
        outcomes=[],
        inputs_sha256=inputs_sha,
        config_sha256=config_sha,
        audit_model=audit_model,
        prompt_version=prompt_version,
    )


def _write_file(root: Path, rel: str, content: bytes = b"x") -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(content)
    return p


def _make_autospec_dispatcher(
    registry: BackgroundTaskRegistry,
    *,
    subagent_types: list[str] | None = None,
    dispatch_side_effect: Any = None,
) -> Any:
    mw = create_autospec(BackgroundSubagentMiddleware, instance=True)
    mw.registry = registry
    mw.checkpointer = None
    mw.admit_task_run.return_value = "run-admit-1"
    mw.model_name_for.return_value = ""
    mw.model_client_for.return_value = None
    mw.task_models = None

    dispatcher = create_autospec(dispatch_mod.SubagentDispatcher, instance=True)
    dispatcher.middleware = mw
    dispatcher.registry = registry
    dispatcher.subagent_types = list(
        subagent_types or ["research", "general-purpose", "dalton-reviewer"]
    )
    if dispatch_side_effect is not None:
        dispatcher.dispatch.side_effect = dispatch_side_effect
    return dispatcher


# ---------------------------------------------------------------------------
# Item 1: publish.check_draft.surface_in_workflows (markers only, no DB fallback)
# ---------------------------------------------------------------------------


def test_check_draft_surface_in_workflows_default_false_and_env_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DALTON_PUBLISH_CHECK_DRAFT_SURFACE_IN_WORKFLOWS", raising=False)
    dalton_settings.get_dalton_config.cache_clear()

    everflow_cfg = dalton_settings.get_profile_dalton_config(DeploymentProfile.EVERFLOW)
    core_cfg = dalton_settings.get_profile_dalton_config(DeploymentProfile.CORE)
    assert everflow_cfg.publish.check_draft.surface_in_workflows is False
    assert core_cfg.publish.check_draft.surface_in_workflows is False
    assert dalton_settings.is_check_draft_surface_in_workflows_enabled() is False

    monkeypatch.setenv("DALTON_PUBLISH_CHECK_DRAFT_SURFACE_IN_WORKFLOWS", "true")
    assert dalton_settings.is_check_draft_surface_in_workflows_enabled() is True

    monkeypatch.setenv("DALTON_PUBLISH_CHECK_DRAFT_SURFACE_IN_WORKFLOWS", "0")
    assert dalton_settings.is_check_draft_surface_in_workflows_enabled() is False


@pytest.mark.asyncio
async def test_check_draft_suppresses_items_in_workflow_subagent_and_writes_sidecars(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DALTON_PUBLISH_CHECK_DRAFT_SURFACE_IN_WORKFLOWS", raising=False)
    monkeypatch.setenv("DALTON_AUDIT_CACHE_KEY", "test-cache-key-workflow-r2")
    dalton_settings.get_dalton_config.cache_clear()

    draft_path = "drafts/2026-12-01-test.md"
    draft_text = "# Test\n2Q26 revenue was $59.4B and margin was 41.2%.\n"
    backend = _MemBackend({draft_path: draft_text})

    verify_stub = create_autospec(publish_svc.verify_workspace_access, return_value=None)
    monkeypatch.setattr(publish_svc, "verify_workspace_access", verify_stub)

    fake_audit = _make_sample_audit(
        draft_sha=publish_svc.hashlib.sha256(draft_text.encode("utf-8")).hexdigest(),
        matches=[
            {
                "id": "F1",
                "raw": "$59.4B",
                "line": 2,
                "metric": "revenue",
                "period": "2Q26",
                "kind": "evidence",
                "ref": "evidence:E-1",
                "verified_by": "footnote",
            }
        ],
        contradicted=[
            {
                "id": "F2",
                "raw": "41.2%",
                "line": 2,
                "metric": "margin",
                "period": "2Q26",
                "reason": "source_conflict",
                "hint": "differs from source",
            }
        ],
        unverified=[
            {
                "id": "F3",
                "raw": "12.0%",
                "line": 2,
                "metric": "growth",
                "period": "2Q26",
                "reason": "unverified",
                "hint": "no citation",
            }
        ],
    )
    aaudit_stub = create_autospec(publish_svc.aaudit_draft, return_value=fake_audit)
    monkeypatch.setattr(publish_svc, "aaudit_draft", aaudit_stub)
    monkeypatch.setattr(
        publish_svc,
        "resolve_audit_config_fingerprint",
        create_autospec(
            publish_svc.resolve_audit_config_fingerprint,
            return_value=("gemini-4-neon-medium-oauth", [], "audit_v8", "c" * 64),
        ),
    )

    res = await publish_svc.run_check_draft(
        workspace_id="ws-1",
        draft_path=draft_path,
        backend=backend,
        thesis_doc={},
        models_doc={},
        model_cells={},
        provenance_records={},
        evidence_ref_bodies={},
        use_llm_judge=False,
        user_id="user-1",
        thread_id="thread-1",
        in_workflow_subagent=True,
    )

    assert res["ok"] is True
    assert "drafts/2026-12-01-test.audit.md" in backend.files
    assert "drafts/2026-12-01-test.annotated.md" in backend.files
    assert "## 未核实与冲突数字清单" in backend.files["drafts/2026-12-01-test.audit.md"]

    audit_out = res["audit"]
    assert audit_out["contradicted"] == 1
    assert audit_out["unverified"] == 1
    assert audit_out["verified"] == 1
    assert "matches" not in audit_out
    assert "unmatched" not in audit_out
    assert not any(k.endswith("_items") for k in audit_out)

    msg = res["message"]
    assert "\n" not in msg
    assert "drafts/2026-12-01-test.audit.md" in msg
    assert "发现 1 处冲突。" in msg
    assert "F2" not in msg


@pytest.mark.asyncio
async def test_check_draft_web_main_agent_and_flag_enabled_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DALTON_PUBLISH_CHECK_DRAFT_SURFACE_IN_WORKFLOWS", raising=False)
    dalton_settings.get_dalton_config.cache_clear()

    draft_path = "drafts/2026-12-01-main.md"
    draft_text = "# Main\n2Q26 margin 41.2%.\n"
    backend = _MemBackend({draft_path: draft_text})

    monkeypatch.setattr(
        publish_svc,
        "verify_workspace_access",
        create_autospec(publish_svc.verify_workspace_access, return_value=None),
    )
    fake_audit = _make_sample_audit(
        contradicted=[
            {
                "id": "F7",
                "raw": "41.2%",
                "line": 2,
                "metric": "margin",
                "period": "2Q26",
                "reason": "source_conflict",
                "hint": "conflict",
            }
        ]
    )
    monkeypatch.setattr(
        publish_svc,
        "aaudit_draft",
        create_autospec(publish_svc.aaudit_draft, return_value=fake_audit),
    )

    res_web = await publish_svc.run_check_draft(
        workspace_id="ws-1",
        draft_path=draft_path,
        backend=backend,
        thesis_doc={},
        models_doc={},
        model_cells={},
        provenance_records={},
        evidence_ref_bodies={},
        use_llm_judge=False,
        user_id="user-1",
        in_workflow_subagent=False,
    )
    assert "contradicted_items" in res_web["audit"]
    assert len(res_web["audit"]["contradicted_items"]) == 1
    assert "F7" in res_web["message"]

    monkeypatch.setenv("DALTON_PUBLISH_CHECK_DRAFT_SURFACE_IN_WORKFLOWS", "true")
    backend_wf = _MemBackend({draft_path: draft_text})
    res_wf_on = await publish_svc.run_check_draft(
        workspace_id="ws-1",
        draft_path=draft_path,
        backend=backend_wf,
        thesis_doc={},
        models_doc={},
        model_cells={},
        provenance_records={},
        evidence_ref_bodies={},
        use_llm_judge=False,
        user_id="user-1",
        in_workflow_subagent=True,
    )
    assert "contradicted_items" in res_wf_on["audit"]
    assert "F7" in res_wf_on["message"]


@pytest.mark.asyncio
async def test_check_draft_tool_reads_injected_markers_without_db_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_check_mock = create_autospec(
        publish_tools_mod.run_check_draft,
        return_value={"ok": True, "message": "summary line"},
    )
    monkeypatch.setattr(publish_tools_mod, "run_check_draft", run_check_mock)

    from src.server.database.runs import lifecycle as lifecycle_mod

    replay_facts_mock = create_autospec(
        lifecycle_mod.get_run_replay_facts,
        return_value={"workflow_driver_run_id": "driver-from-db"},
    )
    monkeypatch.setattr(lifecycle_mod, "get_run_replay_facts", replay_facts_mock)

    check_draft_tool = next(
        t for t in publish_tools_mod.create_publish_tools(_MemBackend()) if t.name == "check_draft"
    )

    # 1. Configurable carries workflow_driver_run_id -> True
    await check_draft_tool.ainvoke(
        {
            "name": "check_draft",
            "args": {"draft_path": "drafts/a.md"},
            "id": "tc-cd-1",
            "type": "tool_call",
        },
        config={
            "configurable": {
                "user_id": "u1",
                "workspace_id": "ws1",
                "thread_id": "t1",
                "workflow_driver_run_id": "drv-1",
            }
        },
    )
    assert run_check_mock.call_args.kwargs["in_workflow_subagent"] is True

    # 2. Configurable carries workflow_owner_task_id -> True
    await check_draft_tool.ainvoke(
        {
            "name": "check_draft",
            "args": {"draft_path": "drafts/a.md"},
            "id": "tc-cd-2",
            "type": "tool_call",
        },
        config={
            "configurable": {
                "user_id": "u1",
                "workspace_id": "ws1",
                "thread_id": "t1",
                "workflow_owner_task_id": "wf-1",
            }
        },
    )
    assert run_check_mock.call_args.kwargs["in_workflow_subagent"] is True

    # 3. Bare task_run_id without workflow markers -> False (no DB query fallback)
    await check_draft_tool.ainvoke(
        {
            "name": "check_draft",
            "args": {"draft_path": "drafts/a.md"},
            "id": "tc-cd-3",
            "type": "tool_call",
        },
        config={
            "configurable": {"user_id": "u1", "workspace_id": "ws1", "thread_id": "t1"},
            "metadata": {"task_run_id": "child-run-1"},
        },
    )
    assert run_check_mock.call_args.kwargs["in_workflow_subagent"] is False
    assert replay_facts_mock.call_count == 0

    # 4. Direct main-agent web call -> False
    await check_draft_tool.ainvoke(
        {
            "name": "check_draft",
            "args": {"draft_path": "drafts/a.md"},
            "id": "tc-cd-4",
            "type": "tool_call",
        },
        config={"configurable": {"user_id": "u1", "workspace_id": "ws1", "thread_id": "t1"}},
    )
    assert run_check_mock.call_args.kwargs["in_workflow_subagent"] is False


@pytest.mark.asyncio
async def test_dispatch_background_subagent_propagates_workflow_context_to_configurable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    async def _fake_run_subagent_graph(*args: Any, **kwargs: Any) -> Any:
        captured["base_configurable"] = kwargs.get("base_configurable")
        return "ok"

    run_graph_mock = create_autospec(
        dispatch_mod.run_subagent_graph, side_effect=_fake_run_subagent_graph
    )
    monkeypatch.setattr(dispatch_mod, "run_subagent_graph", run_graph_mock)

    async def _fake_spawn_task_writer(
        mw: Any, task: BackgroundTask, runner: Any, **kwargs: Any
    ) -> None:
        await runner(None)

    monkeypatch.setattr(
        dispatch_mod,
        "spawn_task_writer",
        create_autospec(dispatch_mod.spawn_task_writer, side_effect=_fake_spawn_task_writer),
    )

    mw = create_autospec(BackgroundSubagentMiddleware, instance=True)
    mw.registry = BackgroundTaskRegistry()
    mw.admit_task_run.return_value = "child-run-99"
    mw.model_client_for.return_value = None
    mw.check_dispatch_quota_detail.return_value = (None, None)
    mw.check_dispatch_quota.return_value = None

    caller_cfg = {"user_id": "u-1", "workspace_id": "ws-1"}
    await dispatch_mod.dispatch_background_subagent(
        mw,
        {"research": object()},
        subagent_type="research",
        description="step 1",
        prompt="do work",
        parent_thread_id="thread-1",
        run_id="turn-1",
        owner_task_id="wf-task-99",
        base_configurable=caller_cfg,
        workflow_driver_run_id="drv-run-99",
    )

    assert captured["base_configurable"]["workflow_driver_run_id"] == "drv-run-99"
    assert captured["base_configurable"]["workflow_owner_task_id"] == "wf-task-99"
    assert "workflow_driver_run_id" not in caller_cfg
    assert "workflow_owner_task_id" not in caller_cfg


# ---------------------------------------------------------------------------
# Item 2: Workflow script preflight (compile-only hard block + undeclared hints)
# ---------------------------------------------------------------------------


def test_preflight_catches_syntax_and_meta_compile_errors_with_script_line_number() -> None:
    bad_syntax = (
        'export const meta = { name: "bad-syntax", description: "broken" };\n'
        "const a = 1;\n"
        "const b = 2;\n"
        "const c = ;\n"
        "return { a, b };\n"
    )
    with pytest.raises(WorkflowPreflightError) as exc_info:
        check_workflow_script(bad_syntax)
    assert "line 4" in str(exc_info.value)

    missing_meta = "const a = 1;\nreturn { a };\n"
    with pytest.raises(WorkflowPreflightError):
        check_workflow_script(missing_meta)


@pytest.mark.asyncio
async def test_preflight_allows_short_circuit_defaults_and_later_declarations() -> None:
    # Covers: short-circuit (`||`, `&&`, `??`) referencing later-declared const,
    # destructured parameter defaults (`{ value, label = String(value) }`),
    # lazy helper referencing later-declared const, data field named `agentType`,
    # and spreading a Set into a plain JSON object.
    script = (
        'export const meta = { name: "valid-js-patterns", description: "valid" };\n'
        "const rows = [{ value: 10 }];\n"
        "const mapped = rows.map(({ value, label = String(value) }) => ({ value, label }));\n"
        "const { value: v0, label: l0 = String(v0) } = rows[0];\n"
        "const shortOr = args.x || laterVal;\n"
        "const shortAnd = false && laterVal;\n"
        "const shortNullish = args.x ?? laterVal;\n"
        "function readLater() { return laterVal; }\n"
        "const laterVal = 42;\n"
        'return { mapped, v0, l0, shortOr, shortAnd, shortNullish, lazy: readLater(), agentType: "skipped", ...new Set(), ok: true };\n'
    )
    issues = check_workflow_script(script)
    assert issues == []

    # Also verify QuickJS actually executes this valid script cleanly.
    outcome = await run_workflow_script(
        script,
        args={"x": 7},
        host=object(),
        limits=WorkflowLimits(),
    )
    assert outcome.status == "completed"
    assert outcome.result["shortOr"] == 7
    assert outcome.result["shortAnd"] is False
    assert outcome.result["shortNullish"] == 7
    assert outcome.result["lazy"] == 42
    assert outcome.result["mapped"] == [{"value": 10, "label": "10"}]
    assert outcome.result["agentType"] == "skipped"
    assert outcome.result["ok"] is True


@pytest.mark.asyncio
async def test_preflight_undeclared_variable_warns_without_blocking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script = (
        'export const meta = { name: "warn-only", description: "hint test" };\n'
        "const x = UNDECLARED_VAR;\n"
        "return { x };\n"
    )
    # check_workflow_script returns hints without raising.
    issues = check_workflow_script(script)
    assert len(issues) == 1
    assert issues[0].kind == "undeclared_variable"
    assert issues[0].line == 2
    assert "UNDECLARED_VAR" in issues[0].message

    # RunWorkflow admits and starts the run, carrying the non-blocking hint in the reply.
    registry = BackgroundTaskRegistry()
    dispatcher = _make_autospec_dispatcher(registry)
    spawned: list[str] = []

    async def _fake_spawn(mw: Any, task: BackgroundTask, runner: Any, **kwargs: Any) -> None:
        spawned.append(task.task_id)

    monkeypatch.setattr(
        wf_tool_mod,
        "spawn_task_writer",
        create_autospec(wf_tool_mod.spawn_task_writer, side_effect=_fake_spawn),
    )

    run_wf_tool = wf_tool_mod.create_run_workflow_tool(
        dispatcher=dispatcher,
        backend=_MemBackend(),
        thread_id="thread-preflight-warn",
        short_thread_id="abcd1234",
    )
    reply = await run_wf_tool.ainvoke(
        {
            "name": "RunWorkflow",
            "args": {"script": script},
            "id": "tc-preflight-warn-1",
            "type": "tool_call",
        }
    )

    text = reply.content if hasattr(reply, "content") else str(reply)
    assert "Workflow run started" in text
    assert "Preflight hint (non-blocking):" in text
    assert "line 2: undeclared variable 'UNDECLARED_VAR'" in text
    assert len(spawned) == 1


@pytest.mark.asyncio
async def test_run_workflow_tool_rejects_syntax_error_without_dispatching(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = BackgroundTaskRegistry()
    dispatcher = _make_autospec_dispatcher(registry)
    driver_cls_spy = create_autospec(wf_tool_mod.WorkflowDriver)
    monkeypatch.setattr(wf_tool_mod, "WorkflowDriver", driver_cls_spy)

    run_wf_tool = wf_tool_mod.create_run_workflow_tool(
        dispatcher=dispatcher,
        backend=_MemBackend(),
        thread_id="thread-preflight-err",
        short_thread_id="abcd1234",
    )

    bad_script = (
        'export const meta = { name: "adhoc-bad", description: "broken" };\n'
        "const a = 1;\n"
        "const b = ;\n"
        "return { a };\n"
    )
    reply = await run_wf_tool.ainvoke(
        {
            "name": "RunWorkflow",
            "args": {"script": bad_script},
            "id": "tc-preflight-err-1",
            "type": "tool_call",
        }
    )

    text = reply.content if hasattr(reply, "content") else str(reply)
    assert "Invalid workflow script" in text
    assert "line 3" in text
    assert dispatcher.middleware.admit_task_run.call_count == 0
    assert driver_cls_spy.call_count == 0


def test_preflight_all_builtin_workflows_pass() -> None:
    repo_root = Path(__file__).resolve().parents[3]
    registry = PrebuiltWorkflowRegistry(repo_root)
    names = registry.names()
    assert len(names) >= 7
    for name in names:
        source = registry.get(name)
        assert source is not None
        assert check_workflow_script(source) == []
        assert scan_workflow_script_issues(source) == []


# ---------------------------------------------------------------------------
# Item 3: Compact terminal workflow run summary & Audit cache figure_ids
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_workflow_driver_writes_compact_terminal_summary_without_body() -> None:
    script = (
        'export const meta = { name: "summary-test", description: "summary" };\n'
        'const draft = await agent("SECRET_PROMPT_DRAFT_111", { label: "draft", agentType: "general-purpose" });\n'
        'const review = await agent("SECRET_PROMPT_REVIEW_222", {\n'
        '  label: "review",\n'
        '  agentType: "dalton-reviewer",\n'
        "  schema: {\n"
        '    type: "object",\n'
        '    properties: { verdict: { type: "string" }, summary: { type: "string" }, items: { type: "array" }, must_fix: { type: "array" }, nice_to_have: { type: "array" } },\n'
        '    required: ["verdict", "summary", "items", "must_fix", "nice_to_have"],\n'
        "  },\n"
        "});\n"
        "return { ok: true, verdict: review && review.verdict };\n"
    )
    meta = compile_check(script)
    backend = _MemBackend()
    registry = BackgroundTaskRegistry(thread_id="thread-summary-1")
    run_task = await registry.register(
        tool_call_id="tc-wf-summary-1",
        description="summary",
        prompt=script[:100],
        subagent_type="workflow",
    )

    reviewer_items = [
        {"check": idx, "result": "pass", "reason": f"ok {idx}"}
        for idx in range(1, 10)
    ]
    valid_review_json = json.dumps(
        {
            "verdict": "revise",
            "summary": "SECRET_REVIEW_BODY_TEXT_333",
            "items": reviewer_items,
            "must_fix": ["SECRET_MUST_FIX_ITEM_A", "SECRET_MUST_FIX_ITEM_B"],
            "nice_to_have": [],
        }
    )
    responses = [
        "SECRET_DRAFT_FULL_CONTENT_444",  # step 1: draft
        "not valid json at all",  # step 2 attempt 1: triggers schema retry
        valid_review_json,  # step 2 attempt 2: valid reviewer JSON
    ]
    call_idx = 0

    async def _fake_dispatch(**kwargs: Any) -> BackgroundTask:
        nonlocal call_idx
        payload_text = responses[call_idx]
        call_idx += 1
        child_task = await registry.register(
            tool_call_id=f"tc-child-{call_idx}",
            description=kwargs["description"],
            prompt=kwargs["prompt"],
            subagent_type=kwargs["subagent_type"],
            owner_task_id=kwargs.get("owner_task_id"),
        )

        async def _finish() -> dict[str, Any]:
            msg = ToolMessage(content=payload_text, tool_call_id=f"child-{call_idx}")
            return {"success": True, "result": Command(update={"messages": [msg]})}

        child_task.asyncio_task = asyncio.create_task(_finish())
        return child_task

    dispatcher = _make_autospec_dispatcher(registry, dispatch_side_effect=_fake_dispatch)
    driver = WorkflowDriver(
        WorkflowRunSpec(
            run_task=run_task,
            registry=registry,
            dispatcher=dispatcher,
            backend=backend,
            thread_id="thread-summary-1",
            short_thread_id="abcd1234",
            script=script,
            meta=meta,
        )
    )

    await driver.run(None)

    summary_rel = workflow_run_summary_path("abcd1234", run_task.task_id)
    assert summary_rel == f".agents/workflow-runs/abcd1234/{run_task.task_id}.json"
    assert summary_rel in backend.files
    assert f".agents/threads/abcd1234/workflows/{run_task.task_id}/status.json" in backend.files

    raw_summary = backend.files[summary_rel]
    # Body text, prompts, and full review prose must never appear in the compact summary.
    for forbidden in (
        "SECRET_PROMPT_DRAFT_111",
        "SECRET_PROMPT_REVIEW_222",
        "SECRET_REVIEW_BODY_TEXT_333",
        "SECRET_DRAFT_FULL_CONTENT_444",
        "SECRET_MUST_FIX_ITEM_A",
        "SECRET_MUST_FIX_ITEM_B",
    ):
        assert forbidden not in raw_summary

    summary = json.loads(raw_summary)
    assert summary["run_id"] == run_task.task_id
    assert summary["workflow"] == "summary-test"
    assert summary["status"] == "completed"
    assert isinstance(summary["started_at"], float)
    assert isinstance(summary["ended_at"], float)
    assert summary["ended_at"] >= summary["started_at"]
    assert summary["error"] is None
    assert len(summary["steps"]) == 2

    step_draft, step_review = summary["steps"]
    assert step_draft["label"] == "draft"
    assert step_draft["status"] == "ok"
    assert step_draft["retries"] == 0
    assert isinstance(step_draft["duration_s"], (int, float))
    assert "verdict" not in step_draft
    assert "must_fix_count" not in step_draft

    assert step_review["label"] == "review"
    assert step_review["status"] == "ok"
    assert step_review["retries"] == 1
    assert step_review["verdict"] == "revise"
    assert step_review["must_fix_count"] == 2
    assert set(step_review.keys()) == {
        "label",
        "status",
        "duration_s",
        "retries",
        "verdict",
        "must_fix_count",
    }

    # Also verify failed runs bound & sanitize the error summary to <= 500 chars.
    fail_script = (
        'export const meta = { name: "fail-summary", description: "fail" };\n'
        f'throw new Error("Bearer sk-secret-token-1234567890 " + "x".repeat(900));\n'
    )
    fail_meta = compile_check(fail_script)
    fail_task = await registry.register(
        tool_call_id="tc-wf-fail-1",
        description="fail",
        prompt=fail_script[:100],
        subagent_type="workflow",
    )
    fail_driver = WorkflowDriver(
        WorkflowRunSpec(
            run_task=fail_task,
            registry=registry,
            dispatcher=_make_autospec_dispatcher(registry),
            backend=backend,
            thread_id="thread-summary-1",
            short_thread_id="abcd1234",
            script=fail_script,
            meta=fail_meta,
        )
    )
    with pytest.raises(WorkflowRunError):
        await fail_driver.run(None)

    fail_summary_rel = workflow_run_summary_path("abcd1234", fail_task.task_id)
    assert fail_summary_rel in backend.files
    fail_summary = json.loads(backend.files[fail_summary_rel])
    assert fail_summary["status"] == "failed"
    assert isinstance(fail_summary["error"], str)
    assert len(fail_summary["error"]) <= 500
    assert "sk-secret-token-1234567890" not in fail_summary["error"]


def test_workflow_run_summary_path_included_in_normal_wsfiles_sync(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    summary_rel = ".agents/workflow-runs/abcd1234/wf-run-1.json"
    thread_wf_rel = ".agents/threads/abcd1234/workflows/wf-run-1/status.json"
    _write_file(root, summary_rel, b'{"workflow":"full-coverage","status":"completed"}')
    _write_file(root, thread_wf_rel, b'{"status":"completed"}')

    spec = transfer_mod.exclusion_spec(None)
    assert "workflow_record_max_bytes" not in spec
    spec["root"] = str(root)

    out = ws_rt.scan(spec)
    paths = {e["path"] for e in out["entries"]}

    assert summary_rel in paths
    assert thread_wf_rel not in paths


def test_audit_cache_includes_figure_ids_stable_keys_and_cross_version_diff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_AUDIT_CACHE_KEY", "test-cache-key-figure-ids")
    hmac_key = dalton_settings.get_dalton_audit_cache_hmac_key()
    assert hmac_key is not None

    audit_v1 = _make_sample_audit(
        draft_sha="1" * 64,
        contradicted=[
            {
                "id": "F1",
                "raw": "41.2%",
                "line": 10,
                "metric": "Operating Margin",
                "period": "2Q26",
                "reason": "source_conflict",
                "hint": "mismatch",
            }
        ],
        unverified=[
            {
                "id": "F2",
                "raw": "$59.4B",
                "line": 15,
                "metric": "广告收入",
                "period": "2Q26",
                "reason": "unverified",
                "hint": "missing ref",
            },
            {
                "id": "F3",
                "raw": "18.5%",
                "line": 20,
                "metric": "YoY Growth",
                "period": "FY2026",
                "reason": "unverified",
                "hint": "missing ref",
            },
        ],
    )
    audit_v2 = _make_sample_audit(
        draft_sha="2" * 64,
        contradicted=[
            {
                "id": "F4",
                "raw": "41.2%",
                "line": 25,
                "metric": "operating  margin",
                "period": "2Q26",
                "reason": "source_conflict",
                "hint": "still mismatch",
            }
        ],
        matches=[
            {
                "id": "F5",
                "raw": "$59.4B",
                "line": 30,
                "metric": "广告收入",
                "period": "2Q26",
                "kind": "evidence",
                "ref": "evidence:E-1",
            },
            {
                "id": "F6",
                "raw": "19.0%",
                "line": 35,
                "metric": "YoY Growth",
                "period": "FY2026",
                "kind": "evidence",
                "ref": "evidence:E-2",
            },
        ],
    )

    md_v1 = audit_mod.render_audit_md(audit_v1, draft_path="drafts/doc.md")
    md_v2 = audit_mod.render_audit_md(audit_v2, draft_path="drafts/doc.md")

    cache_v1 = json.loads(audit_mod._AUDIT_CACHE_RE.search(md_v1).group(1))  # type: ignore[union-attr]
    cache_v2 = json.loads(audit_mod._AUDIT_CACHE_RE.search(md_v2).group(1))  # type: ignore[union-attr]

    assert audit_mod._validate_and_verify_cache_payload(cache_v1, hmac_key=hmac_key) is not None
    assert audit_mod._validate_and_verify_cache_payload(cache_v2, hmac_key=hmac_key) is not None

    v1_by_key = {row["stable_key"]: row for row in cache_v1["figure_ids"]}
    v2_by_key = {row["stable_key"]: row for row in cache_v2["figure_ids"]}

    k_margin = audit_mod.build_figure_stable_key("Operating Margin", "2Q26", "41.2%")
    k_rev = audit_mod.build_figure_stable_key("广告收入", "2Q26", "$59.4B")
    k_growth_old = audit_mod.build_figure_stable_key("YoY Growth", "FY2026", "18.5%")
    k_growth_new = audit_mod.build_figure_stable_key("YoY Growth", "FY2026", "19.0%")

    assert v1_by_key[k_margin]["status"] == "contradicted"
    assert v2_by_key[k_margin]["status"] == "contradicted"
    assert v1_by_key[k_rev]["status"] == "unverified"
    assert v2_by_key[k_rev]["status"] == "matched"
    assert k_growth_old in v1_by_key and k_growth_old not in v2_by_key
    assert k_growth_new in v2_by_key and v2_by_key[k_growth_new]["status"] == "matched"

    tampered = dict(cache_v1)
    tampered["figure_ids"] = []
    assert audit_mod._validate_and_verify_cache_payload(tampered, hmac_key=hmac_key) is None

    legacy_unsigned = {
        k: v for k, v in cache_v1.items() if k not in ("hmac_sha256", "figure_ids")
    }
    legacy_sig = audit_mod._sign_audit_cache_payload(legacy_unsigned, hmac_key=hmac_key)
    assert legacy_sig is not None
    legacy_signed = {**legacy_unsigned, "hmac_sha256": legacy_sig}
    assert audit_mod._validate_and_verify_cache_payload(legacy_signed, hmac_key=hmac_key) is not None
