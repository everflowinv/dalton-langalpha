"""Unit tests for subagent actual-model tracking and passthrough (lane 155)."""

from __future__ import annotations

import datetime
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, create_autospec

import pytest
from langchain_core.messages import AIMessage

from ptc_agent.agent.middleware.background_subagent.context import (
    current_background_tool_call_id,
)
from ptc_agent.agent.middleware.background_subagent.event_capture import (
    SubagentEventCaptureMiddleware,
)
from ptc_agent.agent.middleware.background_subagent.registry import (
    BackgroundTask,
    BackgroundTaskRegistry,
)
from ptc_agent.agent.middleware.background_subagent.run_executor import (
    _settle_terminal_run,
)
from ptc_agent.agent.middleware.background_subagent.workflow.driver import (
    WorkflowDriver,
    _ChildRun,
)
from ptc_agent.agent.middleware.background_subagent.workflow.emitter import (
    WORKFLOW_FRAME_FIELDS,
)
from src.server.database.runs import subagent_runs as sr_db
from src.server.services.history.projector import _projected_run_frame
from src.server.services.history.task_status import (
    resolve_task_details,
    stamp_task_artifact_data,
)
from src.server.services.subagent_run_coordinator import SubagentRunCoordinator


@pytest.mark.asyncio
async def test_event_capture_records_last_actual_model_across_mid_run_switch():
    """Mid-run ModelResilienceMiddleware switches overwrite task.actual_model with the last model used."""
    registry = BackgroundTaskRegistry()
    task = await registry.register(
        tool_call_id="tc-model-1",
        description="Analyze earnings",
        prompt="Analyze earnings",
        subagent_type="research",
    )
    mw = SubagentEventCaptureMiddleware(registry=registry)

    primary_client = SimpleNamespace(
        metadata={"manifest_model": "primary-model", "pricing_provider": "anthropic"}
    )
    fallback_client = SimpleNamespace(
        metadata={
            "manifest_model": "fallback-model",
            "pricing_provider": "openai",
            "reasoning_effort": "high",
        }
    )

    async def _ok_handler(req):
        return SimpleNamespace(result=[AIMessage(content="done", id="msg-1")])

    token = current_background_tool_call_id.set("tc-model-1")
    try:
        await mw.awrap_model_call(SimpleNamespace(model=primary_client), _ok_handler)
        assert task.actual_model_key == "primary-model"
        assert task.actual_model == {"id": "primary-model", "provider": "anthropic"}

        await mw.awrap_model_call(SimpleNamespace(model=fallback_client), _ok_handler)
        assert task.actual_model_key == "fallback-model"
        assert task.actual_model == {
            "id": "fallback-model",
            "provider": "openai",
            "effort": "high",
        }
    finally:
        current_background_tool_call_id.reset(token)


@pytest.mark.asyncio
async def test_settle_terminal_run_forwards_actual_model_to_ledger_and_run_end():
    """_settle_terminal_run forwards task.actual_model(_key) to finalize_task_run and append_run_end."""
    settled_at = datetime.datetime(2026, 12, 1, 8, 0, tzinfo=datetime.timezone.utc)
    ledger = create_autospec(SubagentRunCoordinator, instance=True)
    ledger.finalize_task_run = AsyncMock(
        return_value={
            "applied": True,
            "run": {
                "task_run_id": "run-42",
                "task_id": "abc123",
                "status": "completed",
                "finalized_at": settled_at,
                "replay_facts": {
                    "model": {"id": "fallback-model", "provider": "openai"},
                    "actual_model_key": "fallback-model",
                },
            },
        }
    )
    ledger.append_run_end = AsyncMock()

    registry = BackgroundTaskRegistry()
    registry.run_ledger = ledger
    task = BackgroundTask(
        tool_call_id="tc-settle-1",
        task_id="abc123",
        description="Check filings",
        prompt="Check filings",
        subagent_type="research",
        task_run_id="run-42",
        actual_model_key="fallback-model",
        actual_model={"id": "fallback-model", "provider": "openai"},
    )

    await _settle_terminal_run(
        task,
        ledger_status="completed",
        ledger_failure=None,
        registry=registry,
        namespace_owner=None,
    )

    fin_kwargs = ledger.finalize_task_run.await_args.kwargs
    assert fin_kwargs["actual_model_key"] == "fallback-model"
    assert fin_kwargs["actual_model"] == {"id": "fallback-model", "provider": "openai"}

    end_kwargs = ledger.append_run_end.await_args.kwargs
    assert end_kwargs["actual_model"] == "fallback-model"
    assert end_kwargs["model"] == {"id": "fallback-model", "provider": "openai"}


@pytest.mark.asyncio
async def test_coordinator_lane_open_and_run_end_carry_actual_model(monkeypatch):
    """lane_open and run_end v2 frames carry actual_model (and model) to live clients."""
    captured_frames: list[tuple[str, dict]] = []

    class _FakeCacheClient:
        async def xadd(self, key, fields, **kwargs):
            captured_frames.append((fields[b"type"].decode(), json.loads(fields[b"payload"])))
            return b"1-0"

        async def expire(self, key, ttl, **kwargs):
            return True

        async def xrevrange(self, key, count=1, **kwargs):
            return []

    fake_cache = SimpleNamespace(enabled=True, client=_FakeCacheClient())
    start_mock = create_autospec(
        sr_db.start_task_run,
        return_value={"task_run_id": "run-99", "task_id": "xyz789", "status": "in_progress"},
    )
    monkeypatch.setattr("src.server.services.subagent_run_coordinator.sr_db.start_task_run", start_mock)
    monkeypatch.setattr("src.utils.cache.redis_cache.get_cache_client", lambda: fake_cache)
    monkeypatch.setattr(
        "src.server.services.thread_control_stream.announce_task_run_started",
        AsyncMock(),
    )

    coord = SubagentRunCoordinator("thread-1")
    run_id = await coord.start_task_run(
        task_id="xyz789",
        cause="init",
        model=None,
        actual_model_key="fallback-no-provider",
    )
    assert run_id == "run-99"

    settled_at = datetime.datetime(2026, 12, 1, 8, 5, tzinfo=datetime.timezone.utc)
    await coord.append_run_end(
        "run-99",
        task_id="xyz789",
        outcome="completed",
        finalized_at=settled_at,
        model={"id": "fallback-final", "provider": "openai"},
        actual_model="fallback-final",
    )

    assert captured_frames[0][0] == "lane_open"
    assert captured_frames[0][1]["actual_model"] == "fallback-no-provider"
    assert captured_frames[1][0] == "run_end"
    assert captured_frames[1][1]["actual_model"] == "fallback-final"
    assert captured_frames[1][1]["model"] == {"id": "fallback-final", "provider": "openai"}


@pytest.mark.asyncio
async def test_task_status_and_replay_stamp_passthrough_actual_model(monkeypatch):
    """Task status/replay uses actual_model_key over stale admission model and omits it on old rows."""
    latest_mock = create_autospec(
        sr_db.get_latest_run_details,
        return_value={
            "t-new": {
                "status": "completed",
                "error": None,
                "error_type": None,
                "last_activity_at": None,
                "latest_run_id": "run-new",
                "started_at": None,
                "finalized_at": None,
                # Simulates stale admission model after a mid-run fallback updated actual_model_key
                "model": {"id": "primary-model", "provider": "anthropic"},
                "actual_model_key": "fallback-only-key",
            },
            "t-old": {
                "status": "completed",
                "error": None,
                "error_type": None,
                "last_activity_at": None,
                "latest_run_id": "run-old",
                "started_at": None,
                "finalized_at": None,
                "model": None,
                "actual_model_key": None,
            },
        },
    )
    monkeypatch.setattr(sr_db, "get_latest_run_details", latest_mock)

    details = await resolve_task_details("thread-1", ["t-new", "t-old"])

    stamped_new = stamp_task_artifact_data(
        {"artifact_type": "task", "payload": {"task_id": "t-new", "task_run_id": "run-new"}},
        details,
    )
    assert stamped_new["payload"]["actual_model"] == "fallback-only-key"
    assert stamped_new["payload"].get("model") != {"id": "primary-model", "provider": "anthropic"}

    stamped_old = stamp_task_artifact_data(
        {"artifact_type": "task", "payload": {"task_id": "t-old", "task_run_id": "run-old"}},
        details,
    )
    assert "actual_model" not in stamped_old["payload"]
    assert "model" not in stamped_old["payload"]


def test_workflow_child_record_and_lifecycle_frame_include_actual_model():
    """Workflow children persist actual_model in children/*.json, frames, and replay projection."""
    with_model = _ChildRun(
        seq=0,
        label="Draft section",
        phase="Write",
        subagent_type="general-purpose",
        started_at=100.0,
        ended_at=112.0,
        status="ok",
        actual_model="gpt-5.4-oauth",
    )
    assert with_model.to_record()["actual_model"] == "gpt-5.4-oauth"

    without_model = _ChildRun(
        seq=1,
        label="Legacy step",
        phase=None,
        subagent_type="research",
        started_at=100.0,
        ended_at=105.0,
        status="ok",
    )
    assert "actual_model" not in without_model.to_record()

    assert "actual_model" in WORKFLOW_FRAME_FIELDS
    projected = _projected_run_frame(
        {
            "agent": "task:wf1",
            "run_id": "wf1",
            "phase": "child_done",
            "seq": 0,
            "status": "ok",
            "actual_model": "gpt-5.4-oauth",
        }
    )
    assert projected["actual_model"] == "gpt-5.4-oauth"

    # WorkflowDriver._actual_child_model prefers executed task.actual_model_key over dispatch runs_on
    driver_stub = WorkflowDriver.__new__(WorkflowDriver)
    driver_stub.spec = SimpleNamespace(dispatcher=SimpleNamespace(middleware=None))
    child_task = BackgroundTask(
        tool_call_id="tc-wf-child",
        task_id="wfch01",
        description="Draft",
        prompt="Draft",
        subagent_type="general-purpose",
        actual_model_key="fallback-pool-model",
    )
    child_task.runs_on = SimpleNamespace(name="initial-model")
    assert driver_stub._actual_child_model("general-purpose", child_task) == "fallback-pool-model"
