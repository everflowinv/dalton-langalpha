"""Unit tests for subagent final-model tracking, persistence, and passthrough (lane 155)."""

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
    WorkflowEmitter,
)
from src.dalton.services.team_model_catalog.snapshot import (
    TURN_SNAPSHOT_SCHEMA,
    RouteFingerprint,
    verify_resume_route,
)
from src.llms.llm import LLM, ModelConfig
from src.server.database.runs import subagent_runs as sr_db
from src.server.services.history.projector import _projected_run_frame
from src.server.services.history.task_status import (
    resolve_task_details,
    stamp_replay_task_status,
    stamp_task_artifact_data,
)
from src.server.services.subagent_run_coordinator import SubagentRunCoordinator


@pytest.mark.asyncio
async def test_event_capture_records_last_actual_model_and_hidden_catalog_display_name(
    monkeypatch,
):
    """Mid-run switches overwrite task.actual_model and retain runtime catalog display_name even for hidden models."""
    registry = BackgroundTaskRegistry()
    task = await registry.register(
        tool_call_id="tc-model-1",
        description="Analyze earnings",
        prompt="Analyze earnings",
        subagent_type="research",
    )
    mw = SubagentEventCaptureMiddleware(registry=registry)

    fake_mc = create_autospec(ModelConfig, instance=True)
    fake_mc.get_model_config.side_effect = lambda key: {
        "primary-model": {"provider": "anthropic", "display_name": "Team Primary"},
        "hidden-fallback": {
            "provider": "openai",
            "display_name": "Team Hidden Fallback",
            "visible": False,
        },
    }.get(key)
    monkeypatch.setattr(LLM, "get_model_config", classmethod(lambda cls: fake_mc))

    primary_client = SimpleNamespace(
        metadata={"manifest_model": "primary-model", "pricing_provider": "anthropic"}
    )
    fallback_client = SimpleNamespace(
        metadata={
            "manifest_model": "hidden-fallback",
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
        assert task.actual_model == {
            "id": "primary-model",
            "provider": "anthropic",
            "display_name": "Team Primary",
        }

        await mw.awrap_model_call(SimpleNamespace(model=fallback_client), _ok_handler)
        assert task.actual_model_key == "hidden-fallback"
        assert task.actual_model == {
            "id": "hidden-fallback",
            "provider": "openai",
            "effort": "high",
            "display_name": "Team Hidden Fallback",
        }
    finally:
        current_background_tool_call_id.reset(token)


@pytest.mark.asyncio
async def test_finalize_preserves_admission_model_for_resume_verification(
    mock_db_connection, mock_cursor, monkeypatch
):
    """finalize_task_run writes final_model(_key) separately so admission model/actual_model_key stay intact for resume checks."""
    admitted_facts = {
        "model": {"id": "model-a", "provider": "anthropic"},
        "actual_model_key": "model-a",
        "effective_catalog_snapshot": {
            "schema": TURN_SNAPSHOT_SCHEMA,
            "models": {
                "model-a": {
                    "provider": "anthropic",
                    "model_id": "claude-a",
                    "bound_base_url": "https://a.example/v1",
                    "key_fingerprint": "fp-a-1",
                    "billing": "cash",
                }
            },
        },
    }

    captured_patch: dict = {}

    async def _exec(sql, params=None):
        if params and len(params) == 6:
            captured_patch.update(params[4].obj)

    mock_cursor.execute.side_effect = _exec
    mock_cursor.fetchone.return_value = {
        "task_run_id": "run-1",
        "thread_id": "t-1",
        "task_id": "abc123",
        "status": "completed",
        "replay_facts": {**admitted_facts},
    }
    monkeypatch.setattr(sr_db, "_settle_steers", AsyncMock(side_effect=lambda conn, row: row))
    monkeypatch.setattr(sr_db, "_enqueue_report_back_job", AsyncMock())

    await sr_db.finalize_task_run(
        task_run_id="run-1",
        status="completed",
        final_model={
            "id": "model-b",
            "provider": "openai",
            "effort": "high",
            "display_name": "Model B",
        },
        final_model_key="model-b",
    )

    assert "model" not in captured_patch
    assert "actual_model_key" not in captured_patch
    assert captured_patch["final_model_key"] == "model-b"
    assert captured_patch["final_model"] == {
        "id": "model-b",
        "provider": "openai",
        "effort": "high",
        "display_name": "Model B",
    }

    merged_row = {
        "task_run_id": "run-1",
        "replay_facts": {**admitted_facts, **captured_patch},
    }
    # Resume check still resolves admission model-a against its snapshot and catches a rotated credential on model-a.
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc_info:
        await verify_resume_route(
            "run-1",
            RouteFingerprint(
                model_key="model-a",
                provider="anthropic",
                model_id="claude-a",
                bound_base_url="https://a.example/v1",
                key_fingerprint="fp-a-rotated",
                billing="cash",
            ),
            is_subagent=True,
            run_row=merged_row,
        )
    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_settle_terminal_run_forwards_final_model_and_omits_when_no_call():
    """_settle_terminal_run forwards confirmed final_model and passes None when cancelled before any model call."""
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
                    "model": {"id": "admitted-a", "provider": "anthropic"},
                    "actual_model_key": "admitted-a",
                },
            },
        }
    )
    ledger.append_run_end = AsyncMock()

    registry = BackgroundTaskRegistry()
    registry.run_ledger = ledger

    # Case 1: confirmed model call completed on fallback-b
    ran_task = BackgroundTask(
        tool_call_id="tc-settle-1",
        task_id="abc123",
        description="Check filings",
        prompt="Check filings",
        subagent_type="research",
        task_run_id="run-42",
        actual_model_key="fallback-b",
        actual_model={"id": "fallback-b", "provider": "openai", "display_name": "Fallback B"},
    )
    await _settle_terminal_run(
        ran_task,
        ledger_status="completed",
        ledger_failure=None,
        registry=registry,
        namespace_owner=None,
    )
    assert ledger.finalize_task_run.await_args.kwargs["final_model_key"] == "fallback-b"
    assert ledger.finalize_task_run.await_args.kwargs["final_model"]["id"] == "fallback-b"
    assert ledger.append_run_end.await_args.kwargs["final_model_key"] == "fallback-b"
    assert ledger.append_run_end.await_args.kwargs["final_model"]["id"] == "fallback-b"

    # Case 2: cancelled before any model call occurred (never falls back to admission replay_facts.model)
    ledger.finalize_task_run.reset_mock()
    ledger.append_run_end.reset_mock()
    queued_task = BackgroundTask(
        tool_call_id="tc-settle-2",
        task_id="abc124",
        description="Queued task",
        prompt="Queued task",
        subagent_type="research",
        task_run_id="run-43",
    )
    queued_task.mark_cancelled()
    await _settle_terminal_run(
        queued_task,
        ledger_status="cancelled",
        ledger_failure=None,
        registry=registry,
        namespace_owner=None,
    )
    assert ledger.finalize_task_run.await_args.kwargs["final_model_key"] is None
    assert ledger.finalize_task_run.await_args.kwargs["final_model"] is None
    assert ledger.append_run_end.await_args.kwargs["final_model_key"] is None
    assert ledger.append_run_end.await_args.kwargs["final_model"] is None


@pytest.mark.asyncio
async def test_coordinator_run_end_carries_final_model_and_lane_open_stays_admission_only(
    monkeypatch,
):
    """lane_open carries no actual_model/final_model; run_end carries final_model only when confirmed."""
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
        model={"id": "admitted-a", "provider": "anthropic"},
        actual_model_key="admitted-a",
    )
    assert run_id == "run-99"

    settled_at = datetime.datetime(2026, 12, 1, 8, 5, tzinfo=datetime.timezone.utc)
    await coord.append_run_end(
        "run-99",
        task_id="xyz789",
        outcome="completed",
        finalized_at=settled_at,
        final_model={"id": "fallback-final", "provider": "openai", "display_name": "Fallback Final"},
        final_model_key="fallback-final",
    )
    await coord.append_run_end(
        "run-100",
        task_id="xyz790",
        outcome="cancelled",
        finalized_at=settled_at,
        final_model=None,
        final_model_key=None,
    )

    assert captured_frames[0][0] == "lane_open"
    assert "actual_model" not in captured_frames[0][1]
    assert "final_model" not in captured_frames[0][1]

    assert captured_frames[1][0] == "run_end"
    assert captured_frames[1][1]["final_model_key"] == "fallback-final"
    assert captured_frames[1][1]["final_model"] == {
        "id": "fallback-final",
        "provider": "openai",
        "display_name": "Fallback Final",
    }

    assert captured_frames[2][0] == "run_end"
    assert "final_model" not in captured_frames[2][1]
    assert "final_model_key" not in captured_frames[2][1]


@pytest.mark.asyncio
async def test_task_status_and_replay_stamp_read_final_model_only_and_resolve_hidden_display_name(
    monkeypatch,
):
    """Status/replay expose final_model only when confirmed, preserving admission model and hidden display_name."""
    fake_mc = create_autospec(ModelConfig, instance=True)
    fake_mc.get_model_config.side_effect = lambda key: {
        "hidden-b": {"provider": "openai", "display_name": "Team Hidden B", "visible": False},
    }.get(key)
    monkeypatch.setattr(LLM, "get_model_config", classmethod(lambda cls: fake_mc))

    latest_mock = create_autospec(
        sr_db.get_latest_run_details,
        return_value={
            "t-ran": {
                "status": "completed",
                "error": None,
                "error_type": None,
                "last_activity_at": None,
                "latest_run_id": "run-ran",
                "started_at": None,
                "finalized_at": None,
                "model": {"id": "admitted-a", "provider": "anthropic"},
                "final_model_key": "hidden-b",
                "final_model": {"id": "hidden-b", "effort": "high"},
            },
            "t-cancelled-queued": {
                "status": "cancelled",
                "error": None,
                "error_type": None,
                "last_activity_at": None,
                "latest_run_id": "run-cancel",
                "started_at": None,
                "finalized_at": None,
                "model": {"id": "admitted-a", "provider": "anthropic"},
                "final_model_key": None,
                "final_model": None,
            },
        },
    )
    monkeypatch.setattr(sr_db, "get_latest_run_details", latest_mock)

    details = await resolve_task_details("thread-1", ["t-ran", "t-cancelled-queued"])

    stamped_ran = stamp_task_artifact_data(
        {"artifact_type": "task", "payload": {"task_id": "t-ran", "task_run_id": "run-ran"}},
        details,
    )
    assert stamped_ran["payload"]["model"] == {"id": "admitted-a", "provider": "anthropic"}
    assert stamped_ran["payload"]["final_model_key"] == "hidden-b"
    assert stamped_ran["payload"]["final_model"] == {
        "id": "hidden-b",
        "provider": "openai",
        "effort": "high",
        "display_name": "Team Hidden B",
    }

    stamped_cancelled = stamp_task_artifact_data(
        {
            "artifact_type": "task",
            "payload": {"task_id": "t-cancelled-queued", "task_run_id": "run-cancel"},
        },
        details,
    )
    assert "final_model" not in stamped_cancelled["payload"]
    assert "final_model_key" not in stamped_cancelled["payload"]


@pytest.mark.asyncio
async def test_workflow_child_final_model_shared_by_completion_and_cancel():
    """Workflow child_done shares _final_child_model across completion & cancellation, omitting when no call ran."""
    final_rec = {"id": "gpt-5.4-oauth", "provider": "openai", "display_name": "GPT-5.4"}
    with_model = _ChildRun(
        seq=0,
        label="Draft section",
        phase="Write",
        subagent_type="general-purpose",
        started_at=100.0,
        ended_at=112.0,
        status="ok",
        final_model=final_rec,
    )
    assert with_model.to_record()["final_model"] == final_rec

    without_model = _ChildRun(
        seq=1,
        label="Cancelled before call",
        phase=None,
        subagent_type="research",
        started_at=100.0,
        ended_at=105.0,
        status="cancelled",
    )
    assert "final_model" not in without_model.to_record()

    assert "final_model" in WORKFLOW_FRAME_FIELDS
    projected = _projected_run_frame(
        {
            "agent": "task:wf1",
            "run_id": "wf1",
            "phase": "child_done",
            "seq": 0,
            "status": "cancelled",
            "final_model": final_rec,
        }
    )
    assert projected["final_model"] == final_rec

    # Test _emit_child_cancelled directly for both (a) answered on model B before cancel, (b) cancelled before any call
    emitted: list[dict] = []
    emitter = create_autospec(WorkflowEmitter, instance=True)

    async def _capture_emit(event, **fields):
        emitted.append({"event": event, **fields})

    emitter.emit = AsyncMock(side_effect=_capture_emit)

    driver = WorkflowDriver.__new__(WorkflowDriver)
    driver._emitter = emitter
    driver._accrued = {}
    driver._tokens_spent = 0

    task_ran = BackgroundTask(
        tool_call_id="tc-c1",
        task_id="c1",
        description="Draft",
        prompt="Draft",
        subagent_type="general-purpose",
        actual_model_key="gpt-5.4-oauth",
        actual_model=dict(final_rec),
    )
    task_queued = BackgroundTask(
        tool_call_id="tc-c2",
        task_id="c2",
        description="Queued",
        prompt="Queued",
        subagent_type="research",
    )
    task_queued.runs_on = SimpleNamespace(name="admitted-never-called")

    driver._inflight = {
        0: {"task": task_ran, "phase": "Write", "started_at": 100.0},
        1: {"task": task_queued, "phase": "Write", "started_at": 100.0},
    }

    await driver._emit_child_cancelled(0)
    await driver._emit_child_cancelled(1)

    assert emitted[0]["event"] == "child_done"
    assert emitted[0]["status"] == "cancelled"
    assert emitted[0]["final_model"] == final_rec

    assert emitted[1]["event"] == "child_done"
    assert emitted[1]["status"] == "cancelled"
    assert emitted[1]["final_model"] is None


@pytest.mark.asyncio
async def test_task_status_resolves_antigravity_and_muse_display_names_for_final_and_admission_models(
    monkeypatch,
):
    """_final_model and admission _model derive display_name (and Antigravity effort) from
    antigravity_series + existing catalog entries for Antigravity variants and Muse models."""
    fake_mc = create_autospec(ModelConfig, instance=True)
    catalog = {
        "gemini-4-hydrogen": {
            "provider": "gemini",
            "display_name": "Gemini 4 Hydrogen",
            "visible": True,
        },
        "gemini-4-hydrogen-high-oauth": {
            "provider": "antigravity-oauth",
            "model_id": "gemini-4-hydrogen-high",
            "visible": True,
        },
        "claude-opus-5-5-medium-oauth": {
            "provider": "antigravity-oauth",
            "model_id": "claude-opus-5-5-medium",
            "visible": True,
        },
        "gemini-2.5-pro-oauth": {
            "provider": "antigravity-oauth",
            "model_id": "gemini-2.5-pro",
            "visible": False,
        },
        "muse-spark-1.3-oauth": {
            "provider": "muse-oauth",
            "model_id": "muse-spark-1.3",
            "visible": True,
        },
        "muse-wonder-full-1.0-oauth": {
            "provider": "muse-oauth",
            "model_id": "muse-wonder-full-1.0",
            "visible": True,
        },
        "muse-ember-1.0-oauth": {
            "provider": "muse-oauth",
            "model_id": "muse-ember-1.0",
            "display_name": "Muse Ember 1.0",
            "visible": True,
        },
    }
    fake_mc.get_model_config.side_effect = catalog.get
    monkeypatch.setattr(LLM, "get_model_config", classmethod(lambda cls: fake_mc))

    latest_mock = create_autospec(
        sr_db.get_latest_run_details,
        return_value={
            "t-ag-hydrogen": {
                "status": "completed",
                "error": None,
                "error_type": None,
                "last_activity_at": None,
                "latest_run_id": "run-ag-1",
                "started_at": None,
                "finalized_at": None,
                "model": {
                    "id": "gemini-4-hydrogen-high-oauth",
                    "provider": "antigravity-oauth",
                },
                "final_model_key": "gemini-4-hydrogen-high-oauth",
                "final_model": {
                    "id": "gemini-4-hydrogen-high-oauth",
                    "effort": "high",
                    "provider": "antigravity-oauth",
                },
            },
            "t-ag-claude": {
                "status": "completed",
                "error": None,
                "error_type": None,
                "last_activity_at": None,
                "latest_run_id": "run-ag-2",
                "started_at": None,
                "finalized_at": None,
                "model": {
                    "id": "claude-opus-5-5-medium-oauth",
                    "provider": "antigravity-oauth",
                },
                "final_model_key": "claude-opus-5-5-medium-oauth",
                "final_model": {
                    "id": "claude-opus-5-5-medium-oauth",
                    "provider": "antigravity-oauth",
                },
            },
            "t-ag-retired": {
                "status": "completed",
                "error": None,
                "error_type": None,
                "last_activity_at": None,
                "latest_run_id": "run-ag-3",
                "started_at": None,
                "finalized_at": None,
                "model": {
                    "id": "gemini-4-argon-high-oauth",
                    "provider": "antigravity-oauth",
                },
                "final_model_key": "gemini-4-argon-high-oauth",
                "final_model": {
                    "id": "gemini-4-argon-high-oauth",
                    "provider": "antigravity-oauth",
                },
            },
            "t-muse-spark": {
                "status": "completed",
                "error": None,
                "error_type": None,
                "last_activity_at": None,
                "latest_run_id": "run-muse-1",
                "started_at": None,
                "finalized_at": None,
                "model": {
                    "id": "muse-spark-1.3-oauth",
                    "provider": "muse-oauth",
                    "effort": "high",
                },
                "final_model_key": "muse-spark-1.3-oauth",
                "final_model": {
                    "id": "muse-spark-1.3-oauth",
                    "provider": "muse-oauth",
                    "effort": "high",
                },
            },
            "t-muse-wonder": {
                "status": "completed",
                "error": None,
                "error_type": None,
                "last_activity_at": None,
                "latest_run_id": "run-muse-2",
                "started_at": None,
                "finalized_at": None,
                "model": {
                    "id": "muse-wonder-full-1.0-oauth",
                    "provider": "muse-oauth",
                },
                "final_model_key": "muse-wonder-full-1.0-oauth",
                "final_model": {
                    "id": "muse-wonder-full-1.0-oauth",
                    "provider": "muse-oauth",
                },
            },
            "t-muse-ember": {
                "status": "completed",
                "error": None,
                "error_type": None,
                "last_activity_at": None,
                "latest_run_id": "run-muse-3",
                "started_at": None,
                "finalized_at": None,
                "model": {
                    "id": "muse-ember-1.0-oauth",
                    "provider": "muse-oauth",
                    "effort": "max",
                },
                "final_model_key": "muse-ember-1.0-oauth",
                "final_model": {
                    "id": "muse-ember-1.0-oauth",
                    "provider": "muse-oauth",
                    "effort": "max",
                },
            },
            "t-unknown": {
                "status": "completed",
                "error": None,
                "error_type": None,
                "last_activity_at": None,
                "latest_run_id": "run-unk-1",
                "started_at": None,
                "finalized_at": None,
                "model": {"id": "custom-unlisted", "provider": "openai"},
                "final_model_key": "custom-unlisted",
                "final_model": {"id": "custom-unlisted", "provider": "openai"},
            },
        },
    )
    monkeypatch.setattr(sr_db, "get_latest_run_details", latest_mock)

    task_ids = [
        "t-ag-hydrogen",
        "t-ag-claude",
        "t-ag-retired",
        "t-muse-spark",
        "t-muse-wonder",
        "t-muse-ember",
        "t-unknown",
    ]
    details = await resolve_task_details("thread-ag-muse", task_ids)

    # Antigravity Hydrogen: series display_name + effort on both admission model and final_model
    ag_h_run = details["t-ag-hydrogen"]["runs"]["run-ag-1"]
    assert ag_h_run["model"] == {
        "id": "gemini-4-hydrogen-high-oauth",
        "provider": "antigravity-oauth",
        "effort": "high",
        "display_name": "Gemini 4 Hydrogen",
    }
    assert ag_h_run["final_model"] == {
        "id": "gemini-4-hydrogen-high-oauth",
        "provider": "antigravity-oauth",
        "effort": "high",
        "display_name": "Gemini 4 Hydrogen",
    }

    # Antigravity Claude Opus 5.5 without explicit base catalog entry: derived via format_series_display_name
    ag_c_run = details["t-ag-claude"]["runs"]["run-ag-2"]
    assert ag_c_run["model"] == {
        "id": "claude-opus-5-5-medium-oauth",
        "provider": "antigravity-oauth",
        "effort": "medium",
        "display_name": "Claude Opus 5.5",
    }
    assert ag_c_run["final_model"] == {
        "id": "claude-opus-5-5-medium-oauth",
        "provider": "antigravity-oauth",
        "effort": "medium",
        "display_name": "Claude Opus 5.5",
    }

    # Retired historical Antigravity variant absent from live catalog still derives name + effort
    ag_r_run = details["t-ag-retired"]["runs"]["run-ag-3"]
    assert ag_r_run["final_model"] == {
        "id": "gemini-4-argon-high-oauth",
        "provider": "antigravity-oauth",
        "effort": "high",
        "display_name": "Gemini 4 Argon",
    }

    # Muse entries lacking explicit display_name derive from catalog model_id
    muse_spark_run = details["t-muse-spark"]["runs"]["run-muse-1"]
    assert muse_spark_run["model"] == {
        "id": "muse-spark-1.3-oauth",
        "provider": "muse-oauth",
        "effort": "high",
        "display_name": "Muse Spark 1.3",
    }
    assert muse_spark_run["final_model"] == {
        "id": "muse-spark-1.3-oauth",
        "provider": "muse-oauth",
        "effort": "high",
        "display_name": "Muse Spark 1.3",
    }

    muse_wonder_run = details["t-muse-wonder"]["runs"]["run-muse-2"]
    assert muse_wonder_run["final_model"] == {
        "id": "muse-wonder-full-1.0-oauth",
        "provider": "muse-oauth",
        "display_name": "Muse Wonder Full 1.0",
    }

    # Muse entry with explicit display_name keeps it on final_model
    muse_ember_run = details["t-muse-ember"]["runs"]["run-muse-3"]
    assert muse_ember_run["final_model"] == {
        "id": "muse-ember-1.0-oauth",
        "provider": "muse-oauth",
        "effort": "max",
        "display_name": "Muse Ember 1.0",
    }

    # Unknown non-catalog model does not fabricate a display_name
    unk_run = details["t-unknown"]["runs"]["run-unk-1"]
    assert unk_run["final_model"] == {"id": "custom-unlisted", "provider": "openai"}
    assert "display_name" not in unk_run["final_model"]


@pytest.mark.asyncio
async def test_event_capture_and_workflow_driver_derive_antigravity_and_muse_display_names(
    monkeypatch,
):
    """Live event capture and workflow child_done also attach Antigravity/Muse display_name + effort."""
    fake_mc = create_autospec(ModelConfig, instance=True)
    fake_mc.get_model_config.side_effect = {
        "gemini-4-hydrogen-high-oauth": {
            "provider": "antigravity-oauth",
            "model_id": "gemini-4-hydrogen-high",
            "visible": True,
        },
        "muse-spark-1.3-oauth": {
            "provider": "muse-oauth",
            "model_id": "muse-spark-1.3",
            "visible": True,
        },
    }.get
    monkeypatch.setattr(LLM, "get_model_config", classmethod(lambda cls: fake_mc))

    registry = BackgroundTaskRegistry()
    task = await registry.register(
        tool_call_id="tc-ag-live",
        description="Analyze Sany Heavy",
        prompt="Analyze Sany Heavy",
        subagent_type="general-purpose",
    )
    mw = SubagentEventCaptureMiddleware(registry=registry)

    ag_client = SimpleNamespace(
        metadata={
            "manifest_model": "gemini-4-hydrogen-high-oauth",
            "pricing_provider": "antigravity-oauth",
        }
    )

    async def _ok_handler(req):
        return SimpleNamespace(result=[AIMessage(content="ok", id="msg-ag")])

    token = current_background_tool_call_id.set("tc-ag-live")
    try:
        await mw.awrap_model_call(SimpleNamespace(model=ag_client), _ok_handler)
    finally:
        current_background_tool_call_id.reset(token)

    assert task.actual_model == {
        "id": "gemini-4-hydrogen-high-oauth",
        "provider": "antigravity-oauth",
        "effort": "high",
        "display_name": "Gemini 4 Hydrogen",
    }

    muse_task = BackgroundTask(
        tool_call_id="tc-muse-child",
        task_id="c-muse",
        description="Muse step",
        prompt="Muse step",
        subagent_type="research",
        actual_model_key="muse-spark-1.3-oauth",
        actual_model={"id": "muse-spark-1.3-oauth", "provider": "muse-oauth"},
    )
    assert WorkflowDriver._final_child_model(muse_task) == {
        "id": "muse-spark-1.3-oauth",
        "provider": "muse-oauth",
        "display_name": "Muse Spark 1.3",
    }


@pytest.mark.asyncio
async def test_replay_loads_model_catalog_only_once_across_multiple_records_and_displaced_runs(
    monkeypatch,
):
    """A single history replay batch fetches LLM.get_model_config() once across all tasks and displaced runs."""
    fake_mc = create_autospec(ModelConfig, instance=True)
    catalog = {
        "gemini-4-hydrogen-high-oauth": {
            "provider": "antigravity-oauth",
            "model_id": "gemini-4-hydrogen-high",
            "visible": True,
        },
        "muse-spark-1.3-oauth": {
            "provider": "muse-oauth",
            "model_id": "muse-spark-1.3",
            "visible": True,
        },
        "hidden-b": {
            "provider": "openai",
            "display_name": "Team Hidden B",
            "visible": False,
        },
    }
    fake_mc.get_model_config.side_effect = catalog.get
    get_mc_spy = create_autospec(LLM.get_model_config, return_value=fake_mc)
    monkeypatch.setattr(LLM, "get_model_config", get_mc_spy)

    latest_mock = create_autospec(
        sr_db.get_latest_run_details,
        return_value={
            "t-1": {
                "status": "completed",
                "error": None,
                "error_type": None,
                "last_activity_at": None,
                "latest_run_id": "run-1b",
                "started_at": None,
                "finalized_at": None,
                "model": {
                    "id": "gemini-4-hydrogen-high-oauth",
                    "provider": "antigravity-oauth",
                },
                "final_model_key": "gemini-4-hydrogen-high-oauth",
                "final_model": {
                    "id": "gemini-4-hydrogen-high-oauth",
                    "provider": "antigravity-oauth",
                },
            },
            "t-2": {
                "status": "completed",
                "error": None,
                "error_type": None,
                "last_activity_at": None,
                "latest_run_id": "run-2",
                "started_at": None,
                "finalized_at": None,
                "model": {
                    "id": "muse-spark-1.3-oauth",
                    "provider": "muse-oauth",
                    "effort": "high",
                },
                "final_model_key": "hidden-b",
                "final_model": {"id": "hidden-b", "effort": "medium"},
            },
        },
    )
    displaced_mock = create_autospec(
        sr_db.get_task_run_telemetry,
        return_value={
            "run-1a": {
                "task_id": "t-1",
                "started_at": None,
                "finalized_at": None,
                "model": {
                    "id": "muse-spark-1.3-oauth",
                    "provider": "muse-oauth",
                },
                "final_model_key": "muse-spark-1.3-oauth",
                "final_model": {
                    "id": "muse-spark-1.3-oauth",
                    "provider": "muse-oauth",
                },
            }
        },
    )
    monkeypatch.setattr(sr_db, "get_latest_run_details", latest_mock)
    monkeypatch.setattr(sr_db, "get_task_run_telemetry", displaced_mock)

    items = [
        {"event": "artifact", "data": {"artifact_type": "task", "payload": {"task_id": "t-1", "task_run_id": "run-1a"}}},
        {"event": "artifact", "data": {"artifact_type": "task", "payload": {"task_id": "t-1", "task_run_id": "run-1b"}}},
        {"event": "artifact", "data": {"artifact_type": "task", "payload": {"task_id": "t-2", "task_run_id": "run-2"}}},
    ]

    await stamp_replay_task_status("thread-batch-1", items)

    assert get_mc_spy.call_count == 1
    assert items[0]["data"]["payload"]["final_model"]["display_name"] == "Muse Spark 1.3"
    assert items[1]["data"]["payload"]["final_model"]["display_name"] == "Gemini 4 Hydrogen"
    assert items[2]["data"]["payload"]["final_model"]["display_name"] == "Team Hidden B"

    # When LLM.get_model_config() fails, a multi-record replay still attempts it only once.
    get_mc_spy.reset_mock()
    get_mc_spy.side_effect = RuntimeError("catalog down")
    details = await resolve_task_details("thread-batch-err", ["t-1", "t-2"], run_ids=["run-1a", "run-1b", "run-2"])
    assert get_mc_spy.call_count == 1
    assert details["t-1"]["runs"]["run-1b"]["final_model"]["display_name"] == "Gemini 4 Hydrogen"
