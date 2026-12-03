"""Unit tests for lane 152 (round 4):
- compile-only workflow script preflight (QuickJS syntax / meta check with script-relative line numbers)
- compact terminal workflow run summary (.agents/workflow-runs/<thread>/<run_id>.json)
  * no body text: missing label -> "第 N 步"; error -> fixed category only
  * verdict/must_fix_count extracted strictly from reviewer subagent steps (pass/revise/block)
  * schema retry updates status/retries immediately; cancel mid-retry records cancelled & cumulative duration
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
from src.config.models import WorkflowOrchestrationConfig
from src.dalton import settings as dalton_settings
from src.dalton.publish import audit as audit_mod
from src.dalton.workflows.preflight_check import (
    WorkflowPreflightError,
    check_workflow_script,
)
from src.dalton.workflows.run_summary import (
    ERROR_CATEGORIES,
    build_run_summary,
    build_step_summary,
    classify_error,
    workflow_run_summary_path,
)
from src.server.services.persistence import transfer as transfer_mod


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _MemBackend:
    """Minimal in-memory filesystem backend for workflow driver tests."""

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
    prompt_version: str = audit_mod.AUDIT_PROMPT_VERSION,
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
        subagent_types
        or [
            "research",
            "general-purpose",
            "dalton-evidence",
            "dalton-reviewer",
            "dalton-model-reviewer",
        ]
    )
    if dispatch_side_effect is not None:
        dispatcher.dispatch.side_effect = dispatch_side_effect
    return dispatcher


# ---------------------------------------------------------------------------
# Item 1: Workflow script preflight (compile-only QuickJS syntax / meta check)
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
    meta = check_workflow_script(script)
    assert meta.name == "valid-js-patterns"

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
        meta = check_workflow_script(source)
        assert meta.name == name


# ---------------------------------------------------------------------------
# Item 2: Compact terminal workflow run summary (no body, reviewer verdict only,
#         retry tracking on mid-retry cancellation)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_workflow_driver_summary_omits_body_uses_step_number_and_reviewer_verdict_only() -> None:
    script = (
        'export const meta = { name: "summary-test", description: "summary" };\n'
        # Step 1: omits label -> must become "第 1 步", never prompt prefix.
        'const unlabeled = await agent("SECRET_PROMPT_UNLABELED_111_RESEARCH_BODY");\n'
        # Step 2: non-reviewer returning free-text verdict -> must NOT emit verdict/must_fix_count.
        'const evidence = await agent("SECRET_PROMPT_EVIDENCE_222", {\n'
        '  label: "筛选",\n'
        '  agentType: "dalton-evidence",\n'
        "  schema: {\n"
        '    type: "object",\n'
        '    properties: { verdict: { type: "string" }, must_fix: { type: "array" } },\n'
        '    required: ["verdict"],\n'
        "  },\n"
        "});\n"
        # Step 3: reviewer returning valid enum verdict -> emits verdict & must_fix_count after retry.
        'const review = await agent("SECRET_PROMPT_REVIEW_333", {\n'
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
    evidence_json = json.dumps(
        {
            "verdict": "SECRET_WEEKLY_FREEFORM_VERDICT_PROSE_777",
            "must_fix": ["SECRET_NON_REVIEWER_MUST_FIX_888"],
        }
    )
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
        "SECRET_DRAFT_FULL_CONTENT_444",  # step 1: unlabeled
        evidence_json,  # step 2: dalton-evidence with freeform verdict
        "not valid json at all",  # step 3 attempt 1: triggers schema retry
        valid_review_json,  # step 3 attempt 2: valid reviewer JSON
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
    for forbidden in (
        "SECRET_PROMPT_UNLABELED_111",
        "SECRET_PROMPT_EVIDENCE_222",
        "SECRET_PROMPT_REVIEW_333",
        "SECRET_WEEKLY_FREEFORM_VERDICT_PROSE_777",
        "SECRET_NON_REVIEWER_MUST_FIX_888",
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
    assert len(summary["steps"]) == 3

    step_unlabeled, step_evidence, step_review = summary["steps"]
    assert step_unlabeled["label"] == "第 1 步"
    assert step_unlabeled["status"] == "ok"
    assert step_unlabeled["retries"] == 0
    assert "verdict" not in step_unlabeled
    assert "must_fix_count" not in step_unlabeled

    assert step_evidence["label"] == "筛选"
    assert step_evidence["status"] == "ok"
    assert step_evidence["retries"] == 0
    assert "verdict" not in step_evidence
    assert "must_fix_count" not in step_evidence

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


@pytest.mark.asyncio
async def test_workflow_driver_failed_and_timeout_summary_stores_fixed_error_category_only() -> None:
    backend = _MemBackend()
    registry = BackgroundTaskRegistry(thread_id="thread-err-1")

    # 1. Script error carrying secret & research prose -> error must be "script_error" only.
    fail_script = (
        'export const meta = { name: "fail-summary", description: "fail" };\n'
        'throw new Error("Bearer sk-secret-token-1234567890 SECRET_RESEARCH_TEXT_999");\n'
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
            thread_id="thread-err-1",
            short_thread_id="abcd1234",
            script=fail_script,
            meta=fail_meta,
        )
    )
    with pytest.raises(WorkflowRunError):
        await fail_driver.run(None)

    fail_summary_rel = workflow_run_summary_path("abcd1234", fail_task.task_id)
    raw_fail = backend.files[fail_summary_rel]
    assert "sk-secret-token-1234567890" not in raw_fail
    assert "SECRET_RESEARCH_TEXT_999" not in raw_fail
    fail_summary = json.loads(raw_fail)
    assert fail_summary["status"] == "failed"
    assert fail_summary["error"] == "script_error"
    assert fail_summary["error"] in ERROR_CATEGORIES

    # 2. Run timeout -> error must be "timeout" only.
    timeout_script = (
        'export const meta = { name: "timeout-summary", description: "timeout" };\n'
        'await agent("SECRET_PROMPT_SLOW_STEP");\n'
        "return { ok: true };\n"
    )
    timeout_meta = compile_check(timeout_script)
    timeout_task = await registry.register(
        tool_call_id="tc-wf-timeout-1",
        description="timeout",
        prompt=timeout_script[:100],
        subagent_type="workflow",
    )

    async def _hanging_dispatch(**kwargs: Any) -> BackgroundTask:
        child_task = await registry.register(
            tool_call_id="tc-hang-1",
            description=kwargs["description"],
            prompt=kwargs["prompt"],
            subagent_type=kwargs["subagent_type"],
            owner_task_id=kwargs.get("owner_task_id"),
        )

        async def _hang() -> dict[str, Any]:
            await asyncio.sleep(30)
            return {"success": True, "result": "never"}

        child_task.asyncio_task = asyncio.create_task(_hang())
        return child_task

    timeout_driver = WorkflowDriver(
        WorkflowRunSpec(
            run_task=timeout_task,
            registry=registry,
            dispatcher=_make_autospec_dispatcher(
                registry, dispatch_side_effect=_hanging_dispatch
            ),
            backend=backend,
            thread_id="thread-err-1",
            short_thread_id="abcd1234",
            script=timeout_script,
            meta=timeout_meta,
            caps=WorkflowOrchestrationConfig().model_copy(
                update={"run_timeout": 0.15, "child_timeout": 10.0}
            ),
        )
    )
    with pytest.raises(WorkflowRunError):
        await timeout_driver.run(None)

    timeout_summary_rel = workflow_run_summary_path("abcd1234", timeout_task.task_id)
    raw_timeout = backend.files[timeout_summary_rel]
    assert "SECRET_PROMPT_SLOW_STEP" not in raw_timeout
    timeout_summary = json.loads(raw_timeout)
    assert timeout_summary["status"] == "failed"
    assert timeout_summary["error"] == "timeout"
    assert timeout_summary["steps"][0]["label"] == "第 1 步"
    assert timeout_summary["steps"][0]["status"] == "cancelled"


@pytest.mark.asyncio
async def test_workflow_driver_cancel_during_schema_retry_records_retry_and_cumulative_duration() -> None:
    script = (
        'export const meta = { name: "retry-cancel-test", description: "retry cancel" };\n'
        'const res = await agent("SECRET_PROMPT_SCHEMA_STEP", {\n'
        '  label: "审稿",\n'
        '  agentType: "dalton-reviewer",\n'
        "  schema: {\n"
        '    type: "object",\n'
        '    properties: { verdict: { type: "string" } },\n'
        '    required: ["verdict"],\n'
        "  },\n"
        "});\n"
        "return { res };\n"
    )
    meta = compile_check(script)
    backend = _MemBackend()
    registry = BackgroundTaskRegistry(thread_id="thread-retry-cancel")
    run_task = await registry.register(
        tool_call_id="tc-wf-retry-cancel",
        description="retry cancel",
        prompt=script[:100],
        subagent_type="workflow",
    )

    dispatch_count = 0
    retry_started = asyncio.Event()

    async def _dispatch_then_hang_on_retry(**kwargs: Any) -> BackgroundTask:
        nonlocal dispatch_count
        dispatch_count += 1
        attempt = dispatch_count
        child_task = await registry.register(
            tool_call_id=f"tc-retry-child-{attempt}",
            description=kwargs["description"],
            prompt=kwargs["prompt"],
            subagent_type=kwargs["subagent_type"],
            owner_task_id=kwargs.get("owner_task_id"),
        )

        async def _body() -> dict[str, Any]:
            if attempt == 1:
                await asyncio.sleep(0.12)
                msg = ToolMessage(
                    content="not valid json at all",
                    tool_call_id=f"child-{attempt}",
                )
                return {"success": True, "result": Command(update={"messages": [msg]})}
            retry_started.set()
            await asyncio.sleep(30)
            return {"success": True, "result": "never"}

        child_task.asyncio_task = asyncio.create_task(_body())
        return child_task

    dispatcher = _make_autospec_dispatcher(
        registry, dispatch_side_effect=_dispatch_then_hang_on_retry
    )
    driver = WorkflowDriver(
        WorkflowRunSpec(
            run_task=run_task,
            registry=registry,
            dispatcher=dispatcher,
            backend=backend,
            thread_id="thread-retry-cancel",
            short_thread_id="abcd1234",
            script=script,
            meta=meta,
        )
    )

    driver_task = asyncio.create_task(driver.run(None))
    await asyncio.wait_for(retry_started.wait(), timeout=5.0)
    await asyncio.sleep(0.15)
    driver_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await driver_task

    assert dispatch_count == 2
    summary_rel = workflow_run_summary_path("abcd1234", run_task.task_id)
    assert summary_rel in backend.files
    summary = json.loads(backend.files[summary_rel])
    assert summary["status"] == "cancelled"
    assert summary["error"] == "cancelled"
    assert len(summary["steps"]) == 1

    step = summary["steps"][0]
    assert step["label"] == "审稿"
    assert step["status"] == "cancelled"
    assert step["retries"] == 1
    # Cumulative duration spans attempt 1 (~0.12s) + attempt 2 (~0.15s) before cancel.
    assert step["duration_s"] >= 0.2
    assert "verdict" not in step
    assert "must_fix_count" not in step


def test_run_summary_helpers_enforce_verdict_enum_and_fixed_error_categories() -> None:
    # Reviewer step with valid verdict vs invalid freeform verdict.
    rev_ok = build_step_summary(
        label="独立审稿",
        status="ok",
        duration_s=1.2,
        parsed={"verdict": "block", "must_fix": ["issue 1"]},
        subagent_type="dalton-reviewer",
    )
    assert rev_ok["verdict"] == "block"
    assert rev_ok["must_fix_count"] == 1

    model_rev = build_step_summary(
        label="模型审稿",
        status="ok",
        duration_s=1.0,
        parsed={"verdict": "pass", "must_fix": []},
        subagent_type="dalton-model-reviewer",
    )
    assert model_rev["verdict"] == "pass"
    assert model_rev["must_fix_count"] == 0

    rev_bad_verdict = build_step_summary(
        label="独立审稿",
        status="ok",
        duration_s=1.0,
        parsed={"verdict": "looks mostly fine with caveats", "must_fix": []},
        subagent_type="dalton-reviewer",
    )
    assert "verdict" not in rev_bad_verdict
    assert rev_bad_verdict["must_fix_count"] == 0

    non_rev = build_step_summary(
        label=None,
        step_index=2,
        status="ok",
        duration_s=0.5,
        parsed={"verdict": "pass", "must_fix": ["x"]},
        subagent_type="general-purpose",
    )
    assert non_rev["label"] == "第 2 步"
    assert "verdict" not in non_rev
    assert "must_fix_count" not in non_rev

    # Fixed error categories never echo raw exception strings.
    assert classify_error("completed") is None
    assert classify_error("cancelled", "User stopped run with prose") == "cancelled"
    assert classify_error("failed", "worker_lost: process died unexpectedly") == "worker_lost"
    assert classify_error("failed", "Run timed out after 1800s") == "timeout"
    assert classify_error("failed", "Workflow script_error: SECRET_TEXT") == "script_error"
    assert classify_error("failed", "Arbitrary crash SECRET_BODY") == "driver_error"

    summary = build_run_summary(
        run_id="wf-1",
        workflow_name="demo",
        status="failed",
        started_at=100.0,
        ended_at=105.0,
        error="Arbitrary crash SECRET_BODY",
        steps=[{"label": "", "status": "ok", "duration_s": 1.0, "verdict": "freeform"}],
    )
    assert summary["error"] == "driver_error"
    assert summary["steps"][0]["label"] == "第 1 步"
    assert "verdict" not in summary["steps"][0]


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


# ---------------------------------------------------------------------------
# Item 3: Audit cache figure_ids stable keys
# ---------------------------------------------------------------------------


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

    assert audit_mod.build_figure_stable_key("YoY Growth", "FY26", "18.5%") == k_growth_old
    assert audit_mod.build_figure_stable_key("Operating Margin", "Q2 2026", "41.2%") == k_margin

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
