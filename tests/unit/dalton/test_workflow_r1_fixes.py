"""Unit tests for lane 152 round 1: workflow check_draft suppression, script preflight checks,
workflow run JSON sync (<= 256 KB), and audit-cache figure_ids stable keys.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import pytest

from ptc_agent.agent.middleware.background_subagent import dispatch as dispatch_mod
from ptc_agent.agent.middleware.background_subagent.registry import (
    BackgroundTask,
    BackgroundTaskRegistry,
)
from ptc_agent.agent.middleware.background_subagent.workflow import tool as wf_tool_mod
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
from src.server.services.persistence import backup as backup_mod
from src.server.services.persistence import transfer as transfer_mod
from src.server.services.persistence.sync_result import SyncResult


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _MemBackend:
    """Minimal in-memory filesystem backend for run_check_draft tests."""

    def __init__(self, files: dict[str, str] | None = None) -> None:
        self.files: dict[str, str] = dict(files or {})

    async def aread_text(self, path: str) -> str | None:
        return self.files.get(path)

    async def awrite_text(self, path: str, content: str) -> None:
        self.files[path] = content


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


# ---------------------------------------------------------------------------
# Item 1: publish.check_draft.surface_in_workflows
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
    monkeypatch.setenv("DALTON_AUDIT_CACHE_KEY", "test-cache-key-workflow-r1")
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
    # Sidecars are still written with full detail.
    assert "drafts/2026-12-01-test.audit.md" in backend.files
    assert "drafts/2026-12-01-test.annotated.md" in backend.files
    assert "## 未核实与冲突数字清单" in backend.files["drafts/2026-12-01-test.audit.md"]

    # Returned audit payload strips all *_items and list fields.
    audit_out = res["audit"]
    assert audit_out["contradicted"] == 1
    assert audit_out["unverified"] == 1
    assert audit_out["verified"] == 1
    assert "matches" not in audit_out
    assert "unmatched" not in audit_out
    assert not any(k.endswith("_items") for k in audit_out)

    # Returned message is a single summary line with no per-item IDs.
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

    # Direct main-agent / web call keeps *_items and conflict IDs even when flag is False.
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

    # Workflow subagent call when env override turns flag True surfaces full items too.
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
async def test_check_draft_tool_detects_workflow_subagent_from_runtime_context(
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

    # 1. Configurable carries workflow_driver_run_id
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
    assert replay_facts_mock.call_count == 0

    # 2. Configurable carries workflow_owner_task_id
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

    # 3. Fallback via metadata.task_run_id -> replay_facts.workflow_driver_run_id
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
    assert run_check_mock.call_args.kwargs["in_workflow_subagent"] is True
    assert replay_facts_mock.call_count == 1

    # 4. Direct main-agent web call (no workflow markers, no task_run_id)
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

    async def _fake_spawn_task_writer(mw: Any, task: BackgroundTask, runner: Any, **kwargs: Any) -> None:
        await runner(None)

    monkeypatch.setattr(
        dispatch_mod,
        "spawn_task_writer",
        create_autospec(dispatch_mod.spawn_task_writer, side_effect=_fake_spawn_task_writer),
    )

    class _MinMW:
        def __init__(self) -> None:
            self.registry = BackgroundTaskRegistry()

        async def admit_task_run(self, task: BackgroundTask, **kwargs: Any) -> str:
            return "child-run-99"

    caller_cfg = {"user_id": "u-1", "workspace_id": "ws-1"}
    await dispatch_mod.dispatch_background_subagent(
        _MinMW(),  # type: ignore[arg-type]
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
    # Caller dict was not mutated.
    assert "workflow_driver_run_id" not in caller_cfg
    assert "workflow_owner_task_id" not in caller_cfg


# ---------------------------------------------------------------------------
# Item 2: Workflow script preflight static checks
# ---------------------------------------------------------------------------


def test_preflight_catches_syntax_error_with_script_line_number() -> None:
    script = (
        'export const meta = { name: "bad-syntax", description: "broken" };\n'
        "const a = 1;\n"
        "const b = 2;\n"
        "const c = ;\n"
        "return { a, b };\n"
    )
    with pytest.raises(WorkflowPreflightError) as exc_info:
        check_workflow_script(script)
    assert "line 4" in str(exc_info.value)


def test_preflight_catches_undeclared_and_uninitialized_variables() -> None:
    # 1. Completely undeclared variable
    undecl_script = (
        'export const meta = { name: "undecl", description: "test" };\n'
        "const x = RC + 1;\n"
        "return { x };\n"
    )
    issues = scan_workflow_script_issues(undecl_script)
    assert any(i.kind == "undeclared_variable" and i.line == 2 and "RC" in i.message for i in issues)

    # 2. TDZ: const referenced before initialization (including inside template literal)
    tdz_script = (
        'export const meta = { name: "tdz", description: "test" };\n'
        "const msg = `date=${__ARGON_ISO}`;\n"
        "const val = RC;\n"
        'const __ARGON_ISO = "2026-12-01";\n'
        "const RC = 42;\n"
        "return { msg, val };\n"
    )
    tdz_issues = scan_workflow_script_issues(tdz_script)
    assert any(
        i.kind == "uninitialized_variable" and i.line == 2 and "__ARGON_ISO" in i.message
        for i in tdz_issues
    )
    assert any(
        i.kind == "uninitialized_variable" and i.line == 3 and "RC" in i.message
        for i in tdz_issues
    )

    # 3. Valid: helper function references outer const declared later (called lazily)
    valid_lazy = (
        'export const meta = { name: "lazy", description: "test" };\n'
        "function readRc() { return RC; }\n"
        "const RC = 42;\n"
        "return { v: readRc() };\n"
    )
    check_workflow_script(valid_lazy)


def test_preflight_catches_invalid_agent_type() -> None:
    known = ["research", "general-purpose", "data-prep"]
    bad_literal = (
        'export const meta = { name: "bad-agent", description: "test" };\n'
        'const res = await agent("hi", { agentType: "nonexistent-agent" });\n'
        "return { res };\n"
    )
    issues = scan_workflow_script_issues(bad_literal, known_subagent_types=known)
    assert len(issues) == 1
    assert issues[0].kind == "invalid_agent_type"
    assert issues[0].line == 2
    assert "nonexistent-agent" in issues[0].message

    bad_const = (
        'export const meta = { name: "bad-agent-const", description: "test" };\n'
        'const TYPE = "bogus";\n'
        'const res = await agent("hi", { agentType: TYPE });\n'
        "return { res };\n"
    )
    issues_const = scan_workflow_script_issues(bad_const, known_subagent_types=known)
    assert any(i.kind == "invalid_agent_type" and i.line == 3 and "bogus" in i.message for i in issues_const)

    valid = (
        'export const meta = { name: "ok-agent", description: "test" };\n'
        'const res = await agent("hi", { agentType: "research" });\n'
        "return { res };\n"
    )
    check_workflow_script(valid, known_subagent_types=known)


def test_preflight_catches_non_serializable_return_values() -> None:
    direct_set = (
        'export const meta = { name: "ret-set", description: "test" };\n'
        "return new Set([1, 2]);\n"
    )
    issues = scan_workflow_script_issues(direct_set)
    assert any(i.kind == "non_serializable_return" and i.line == 2 and "Set" in i.message for i in issues)

    var_set_nested = (
        'export const meta = { name: "ret-nested-set", description: "test" };\n'
        "const seen = new Set(['a', 'b']);\n"
        "return { items: seen };\n"
    )
    issues_nested = scan_workflow_script_issues(var_set_nested)
    assert any(
        i.kind == "non_serializable_return" and i.line == 3 and "Set" in i.message
        for i in issues_nested
    )

    ret_fn = (
        'export const meta = { name: "ret-fn", description: "test" };\n'
        "return { cb: () => 1 };\n"
    )
    issues_fn = scan_workflow_script_issues(ret_fn)
    assert any(i.kind == "non_serializable_return" and "Function" in i.message for i in issues_fn)

    # Spreading a Set into a plain Array is JSON-serializable and must pass.
    valid_spread = (
        'export const meta = { name: "ret-spread", description: "test" };\n'
        "const seen = new Set(['a', 'b']);\n"
        "return { items: [...seen] };\n"
    )
    check_workflow_script(valid_spread)

    # Returning a Set inside an inner helper function (not top-level return) must pass.
    valid_helper = (
        'export const meta = { name: "helper-set", description: "test" };\n'
        "function makeSet() { return new Set([1, 2]); }\n"
        "return { count: makeSet().size };\n"
    )
    check_workflow_script(valid_helper)


def test_preflight_all_builtin_workflows_pass() -> None:
    repo_root = Path(__file__).resolve().parents[3]
    registry = PrebuiltWorkflowRegistry(repo_root)
    names = registry.names()
    assert len(names) >= 7
    known_types = [
        "research",
        "general-purpose",
        "data-prep",
        "equity-analyst",
        "report-builder",
        "dalton-reviewer",
        "dalton-evidence",
        "dalton-model-reviewer",
    ]
    for name in names:
        source = registry.get(name)
        assert source is not None
        check_workflow_script(source, known_subagent_types=known_types)


@pytest.mark.asyncio
async def test_run_workflow_tool_rejects_bad_inline_script_without_dispatching(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _StubMW:
        def __init__(self) -> None:
            self.registry = BackgroundTaskRegistry()
            self.checkpointer = None
            self.admitted = False

        async def admit_task_run(self, task: Any, **kwargs: Any) -> str:
            self.admitted = True
            return ""

    class _StubDispatcher:
        def __init__(self) -> None:
            self.middleware = _StubMW()
            self.subagent_types = ["research", "general-purpose"]

        @property
        def registry(self) -> BackgroundTaskRegistry:
            return self.middleware.registry

    dispatcher = _StubDispatcher()
    driver_cls_spy = create_autospec(wf_tool_mod.WorkflowDriver)
    monkeypatch.setattr(wf_tool_mod, "WorkflowDriver", driver_cls_spy)

    run_wf_tool = wf_tool_mod.create_run_workflow_tool(
        dispatcher=dispatcher,  # type: ignore[arg-type]
        backend=_MemBackend(),
        thread_id="thread-preflight",
        short_thread_id="abcd1234",
    )

    bad_script = (
        'export const meta = { name: "adhoc-bad", description: "broken" };\n'
        'const x = UNDECLARED_VAR;\n'
        'await agent("run", { agentType: "unknown-subagent" });\n'
        "return new Set([x]);\n"
    )
    reply = await run_wf_tool.ainvoke(
        {
            "name": "RunWorkflow",
            "args": {"script": bad_script},
            "id": "tc-preflight-1",
            "type": "tool_call",
        }
    )

    text = reply.content if hasattr(reply, "content") else str(reply)
    assert "Invalid workflow script" in text
    assert "line 2" in text and "UNDECLARED_VAR" in text
    assert "line 3" in text and "unknown-subagent" in text
    assert "line 4" in text and "Set" in text
    assert dispatcher.middleware.admitted is False
    assert driver_cls_spy.call_count == 0


# ---------------------------------------------------------------------------
# Item 3: Workflow run JSON sync (<= 256 KB) & Audit cache figure_ids
# ---------------------------------------------------------------------------


def test_wsfiles_scan_and_sweep_sync_workflow_run_jsons_only(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    base = ".agents/threads/abcd1234/workflows/wf-run-1"
    _write_file(root, "report.md", b"# Report\n")
    _write_file(root, f"{base}/status.json", b'{"status":"completed"}')
    _write_file(root, f"{base}/error.json", b'{"error":"none"}')
    _write_file(root, f"{base}/children/001.json", b'{"seq":1,"status":"ok"}')
    _write_file(root, f"{base}/journal/001.json", b'{"seq":1,"label":"step1"}')
    # Must be excluded:
    _write_file(root, f"{base}/result.json", b'{"big":true}')
    _write_file(root, f"{base}/args.json", b'{"ticker":"AAPL"}')
    _write_file(root, f"{base}/script.js", b"export const meta = {};")
    _write_file(root, ".agents/threads/abcd1234/commands/bg-1.log", b"stdout")
    # Over 256 KB workflow record -> must be skipped and reported in skipped_workflow_files
    _write_file(root, f"{base}/children/002-huge.json", b"{" + b"a" * (260 * 1024) + b"}")

    spec = transfer_mod.exclusion_spec(None)
    assert spec["workflow_record_max_bytes"] == 256 * 1024
    spec["root"] = str(root)

    out = ws_rt.scan(spec)
    paths = {e["path"] for e in out["entries"]}

    assert f"{base}/status.json" in paths
    assert f"{base}/error.json" in paths
    assert f"{base}/children/001.json" in paths
    assert f"{base}/journal/001.json" in paths
    assert f"{base}/result.json" not in paths
    assert f"{base}/args.json" not in paths
    assert f"{base}/script.js" not in paths
    assert ".agents/threads/abcd1234/commands/bg-1.log" not in paths
    assert f"{base}/children/002-huge.json" not in paths

    skipped = out["skipped_workflow_files"]
    assert len(skipped) == 1
    assert skipped[0]["path"] == f"{base}/children/002-huge.json"
    assert skipped[0]["size"] > 256 * 1024

    # Sweep parity: editing commands/*.log leaves project unchanged; editing status.json marks changed.
    mark = {
        "ns": time.time_ns() + 10_000_000,
        "boot_id": ws_rt._boot_id(),
        "offset_ns": ws_rt._clock_offset_ns(),
    }
    time.sleep(0.02)
    sweep_spec = {
        **spec,
        "projects": [{"key": "ws", "root": str(root), "mark": mark}],
    }
    assert ws_rt.sweep(sweep_spec)["unchanged"] == ["ws"]

    _write_file(root, ".agents/threads/abcd1234/commands/bg-1.log", b"more log")
    assert ws_rt.sweep(sweep_spec)["unchanged"] == ["ws"]

    _write_file(root, f"{base}/status.json", b'{"status":"updated"}')
    assert ws_rt.sweep(sweep_spec)["changed"] == ["ws"]


def test_triage_scan_logs_oversized_workflow_record_without_marking_unsaved(
    caplog: pytest.LogCaptureFixture,
) -> None:
    oversized_wf = ".agents/threads/abcd1234/workflows/wf-1/children/002.json"
    scan = transfer_mod.ScanResult(
        entries=[],
        oversized=[],
        errors=[],
        hashed=0,
        reused=0,
        skipped_workflow_files=[{"path": oversized_wf, "size": 300_000, "mtime_ns": 123}],
    )
    result = SyncResult(max_file_bytes=None)
    with caplog.at_level("WARNING"):
        triage = backup_mod._triage_scan(
            scan,
            existing={},
            result=result,
            workspace_id="ws-wf-1",
            scan_cap=None,
            restore_incomplete=False,
            withheld=frozenset(),
            max_history_bytes=transfer_mod.GIT_HISTORY_MAX_BYTES,
        )

    assert result.unsaved == []
    assert oversized_wf in triage.oversized_paths
    assert any(oversized_wf in rec.message and "300000" in rec.message for rec in caplog.records)


def test_audit_cache_includes_figure_ids_stable_keys_and_cross_version_diff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_AUDIT_CACHE_KEY", "test-cache-key-figure-ids")
    hmac_key = dalton_settings.get_dalton_audit_cache_hmac_key()
    assert hmac_key is not None

    # Version 1: 3 flagged figures (F1 retained, F2 fixed by citation in v2, F3 value edited in v2)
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
    # Version 2: lines shifted; F1 still contradicted; F2 now matched; F3 edited to 19.0% (matched)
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

    # Retained across line shifts despite different positional IDs (F1 -> F4)
    assert v1_by_key[k_margin]["status"] == "contradicted"
    assert v2_by_key[k_margin]["status"] == "contradicted"
    # Resolved via citation without changing the raw number
    assert v1_by_key[k_rev]["status"] == "unverified"
    assert v2_by_key[k_rev]["status"] == "matched"
    # Edited/removed from v1 to v2
    assert k_growth_old in v1_by_key and k_growth_old not in v2_by_key
    assert k_growth_new in v2_by_key and v2_by_key[k_growth_new]["status"] == "matched"

    # Tampering with figure_ids breaks HMAC validation.
    tampered = dict(cache_v1)
    tampered["figure_ids"] = []
    assert audit_mod._validate_and_verify_cache_payload(tampered, hmac_key=hmac_key) is None

    # Legacy cache without figure_ids remains backwards-compatible.
    legacy_unsigned = {
        k: v for k, v in cache_v1.items() if k not in ("hmac_sha256", "figure_ids")
    }
    legacy_sig = audit_mod._sign_audit_cache_payload(legacy_unsigned, hmac_key=hmac_key)
    assert legacy_sig is not None
    legacy_signed = {**legacy_unsigned, "hmac_sha256": legacy_sig}
    assert audit_mod._validate_and_verify_cache_payload(legacy_signed, hmac_key=hmac_key) is not None
