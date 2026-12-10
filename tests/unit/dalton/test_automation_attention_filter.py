"""Unit tests for cross-page ``status=attention`` filtering, route_warning recomputation, and dismiss alignment."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, create_autospec
from uuid import NAMESPACE_DNS, uuid5

import pytest
from fastapi import HTTPException

from src.dalton import capabilities as dalton_capabilities
from src.dalton.database import company_automations as company_auto_db
from src.dalton.database import company_data_tasks as company_data_db
from src.dalton.llm import model_prefs
from src.dalton.services import (
    company_automations,
    company_task_read,
    execution_delivery_status,
    report_delivery,
)
from src.server.models.automation import (
    AutomationExecutionResponse,
    AutomationResponse,
    ExecutionDeliverySummary,
    ScriptAutomationResponse,
    ScriptExecutionResponse,
)


NOW = datetime(2026, 12, 2, 8, 0, tzinfo=UTC)


def _uid(name: str) -> str:
    return str(uuid5(NAMESPACE_DNS, name))


def _agent_response(
    automation_id: str,
    *,
    status: str = "active",
    last_status: str | None = "completed",
    delivery_status: str | None = None,
    dismissed_at: datetime | None = None,
    report_delivery_warning: str | None = None,
    route_warning: str | None = None,
) -> AutomationResponse:
    aid = _uid(f"auto-{automation_id}")
    last_exec = None
    if last_status is not None:
        summary = (
            ExecutionDeliverySummary(
                status=delivery_status,  # type: ignore[arg-type]
                total_targets=1,
                sent_count=1 if delivery_status == "delivered" else 0,
                failed_count=1 if delivery_status in ("failed", "partial_failed") else 0,
                retrying_count=1 if delivery_status == "retrying" else 0,
            )
            if delivery_status is not None
            else None
        )
        last_exec = AutomationExecutionResponse(
            automation_execution_id=_uid(f"exec-{automation_id}"),
            automation_id=aid,
            status=last_status,
            scheduled_at=NOW,
            created_at=NOW,
            started_at=NOW,
            completed_at=NOW,
            dismissed_at=dismissed_at,
            delivery_summary=summary,
        )
    return AutomationResponse(
        automation_id=aid,
        user_id="user-1",
        name=f"Task {automation_id}",
        trigger_type="cron",
        cron_expression="0 9 * * 1-5",
        timezone="America/New_York",
        instruction="Check markets",
        thread_strategy="new",
        status=status,
        max_failures=3,
        failure_count=0,
        created_at=NOW,
        updated_at=NOW,
        last_execution=last_exec,
        report_delivery_warning=report_delivery_warning,
        route_warning=route_warning,
    )


def _agent_row(
    key: str,
    *,
    user_id: str = "user-1",
    scope: str = "personal",
    status: str = "active",
    instruction: str = "Check markets",
    metadata: dict[str, Any] | None = None,
    notify_storage_mode: str = "legacy",
    notify_enabled: bool | None = None,
    notify_routes: list[str] | None = None,
    last_execution: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "automation_id": _uid(f"auto-{key}"),
        "user_id": user_id,
        "name": f"Task {key}",
        "trigger_type": "cron",
        "cron_expression": "0 9 * * 1-5",
        "timezone": "America/New_York",
        "instruction": instruction,
        "thread_strategy": "new",
        "status": status,
        "max_failures": 3,
        "failure_count": 0,
        "created_at": NOW,
        "updated_at": NOW,
        "scope": scope,
        "metadata": metadata,
        "notify_storage_mode": notify_storage_mode,
        "notify_enabled": notify_enabled,
        "notify_routes": notify_routes,
        "config_version": 1,
        "active_version": 1,
        "last_execution": last_execution,
    }


def _script_response(
    job_key: str,
    *,
    enabled: bool = True,
    paused_by_user: bool = False,
    last_status: str | None = "succeeded",
    delivery_status: str | None = None,
    dismissed_at: datetime | None = None,
) -> ScriptAutomationResponse:
    last_exec = None
    if last_status is not None:
        summary = (
            ExecutionDeliverySummary(
                status=delivery_status,  # type: ignore[arg-type]
                total_targets=1,
                sent_count=0,
                failed_count=1 if delivery_status in ("failed", "partial_failed") else 0,
                retrying_count=0,
            )
            if delivery_status is not None
            else None
        )
        last_exec = ScriptExecutionResponse(
            automation_execution_id=_uid(f"run-{job_key}"),
            automation_id=f"data:{job_key}",
            status=last_status,
            scheduled_at=NOW,
            created_at=NOW,
            delivery_summary=summary,
            dismissed_at=dismissed_at,
        )
    return ScriptAutomationResponse(
        automation_id=f"data:{job_key}",
        name=job_key,
        status=company_task_read.script_display_status(
            enabled=enabled, paused_by_user=paused_by_user
        ),
        enabled=enabled,
        paused_by_user=paused_by_user,
        cron_expression="0 8 * * 1-5",
        timezone="Asia/Shanghai",
        config_version=1,
        active_version=1,
        updated_at=NOW,
        notify_storage_mode="task_row",
        last_execution=last_exec,
    )


def test_agent_needs_attention_covers_delivery_failed_and_warnings() -> None:
    assert company_automations.agent_needs_attention(
        _agent_response("a1", last_status="completed", delivery_status="failed")
    )
    assert company_automations.agent_needs_attention(
        _agent_response("a2", last_status="completed", delivery_status="partial_failed")
    )
    assert not company_automations.agent_needs_attention(
        _agent_response(
            "a3",
            last_status="completed",
            delivery_status="failed",
            dismissed_at=NOW,
        )
    )
    assert not company_automations.agent_needs_attention(
        _agent_response("a4", last_status="completed", delivery_status="retrying")
    )
    assert company_automations.agent_needs_attention(
        _agent_response("a5", last_status="completed", report_delivery_warning="Missing target")
    )
    assert company_automations.agent_needs_attention(
        _agent_response("a6", last_status=None, route_warning="Route pending")
    )
    assert not company_automations.agent_needs_attention(
        _agent_response("a7", status="paused", report_delivery_warning="Missing target")
    )
    assert not company_automations.agent_needs_attention(
        _agent_response("a8", status="executing", last_status="failed")
    )
    # Waiting price automation (status=executing, last_execution.status=waiting) mirrors frontend needsAttention.
    assert company_automations.agent_needs_attention(
        _agent_response("a9", status="executing", last_status="waiting", route_warning="Route pending")
    )
    assert not company_automations.agent_needs_attention(
        _agent_response("a10", status="executing", last_status="waiting")
    )


def test_script_needs_attention_respects_viewer_dismissal() -> None:
    assert not company_task_read.script_needs_attention(_script_response("ok"))
    assert not company_task_read.script_needs_attention(
        _script_response("paused", paused_by_user=True, last_status="failed")
    )
    assert company_task_read.script_needs_attention(
        _script_response("disabled", enabled=False)
    )
    assert company_task_read.script_needs_attention(
        _script_response("failed", last_status="failed")
    )
    assert company_task_read.script_needs_attention(
        _script_response("delivery-fail", last_status="succeeded", delivery_status="failed")
    )
    assert not company_task_read.script_needs_attention(
        _script_response("failed-dismissed", last_status="failed", dismissed_at=NOW)
    )
    assert not company_task_read.script_needs_attention(
        _script_response(
            "delivery-dismissed",
            last_status="succeeded",
            delivery_status="failed",
            dismissed_at=NOW,
        )
    )


@pytest.mark.asyncio
async def test_route_warning_recomputed_consistently_on_list_and_attention_reopen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Saving a valid report_profile with unsynced route keeps route_warning pinned on reopen."""
    profile_meta = {
        "report_profile": {
            "profile": "ai-finance-daily",
            "report_targets": ["feishu:chat:oc_research_group"],
            "failure_targets": [],
        }
    }
    saved_row = _agent_row(
        "report-unsynced",
        scope="personal",
        instruction="Run dalton-ai-finance-daily report.",
        metadata=profile_meta,
    )

    list_regular_mock = create_autospec(
        company_auto_db.list_automations_for_scope_db,
        return_value=([saved_row], 1),
    )
    list_attention_mock = create_autospec(
        company_auto_db.list_scope_attention_candidates_db,
        return_value=[saved_row],
    )
    monkeypatch.setattr(company_auto_db, "list_automations_for_scope_db", list_regular_mock)
    monkeypatch.setattr(company_auto_db, "list_scope_attention_candidates_db", list_attention_mock)
    monkeypatch.setattr("src.dalton.notify.dispatch.populate_automation_notify_state", AsyncMock(return_value=None))
    monkeypatch.setattr(report_delivery, "resolve_dalton_notify_enabled", AsyncMock(return_value=True))
    monkeypatch.setattr(
        "src.dalton.llm.model_prefs.resolve_dalton_notify_enabled",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(report_delivery, "resolve_dalton_notify_overrides", AsyncMock(return_value={}))
    monkeypatch.setattr(
        report_delivery,
        "resolve_dalton_notify_targets",
        AsyncMock(return_value=["feishu:user:ou_self"]),
    )
    # Route missing the group target that report_profile expects.
    monkeypatch.setattr(report_delivery, "resolve_dalton_notify_routes", AsyncMock(return_value={}))
    monkeypatch.setattr("src.dalton.access_tiers.is_internal_or_admin", AsyncMock(return_value=True))

    principal = SimpleNamespace(user_id="user-1", computer_id=None)

    regular_resp = await company_automations.list_automations_for_scope(
        principal,  # type: ignore[arg-type]
        scope="personal",
        status=None,
        limit=50,
        offset=0,
    )
    attention_resp = await company_automations.list_automations_for_scope(
        principal,  # type: ignore[arg-type]
        scope="personal",
        status="attention",
        limit=50,
        offset=0,
    )

    assert len(regular_resp.automations) == 1
    assert regular_resp.automations[0].route_warning
    assert "feishu:chat:oc_research_group" in regular_resp.automations[0].route_warning

    assert attention_resp.total == 1
    assert attention_resp.truncated is False
    assert len(attention_resp.automations) == 1
    assert attention_resp.automations[0].route_warning == regular_resp.automations[0].route_warning


@pytest.mark.asyncio
async def test_scope_attention_enriches_delivery_from_real_notify_ledger_and_bounds_sql(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real enrichment turns failed notify ledger rows into Needs attention; SQL carries predicates and LIMIT."""
    aid = _uid("auto-df-ledger")
    eid = _uid("exec-df-ledger")
    old_ts = NOW - timedelta(hours=25)
    raw_row = _agent_row(
        "df-ledger",
        last_execution={
            "automation_execution_id": eid,
            "automation_id": aid,
            "status": "completed",
            "scheduled_at": old_ts,
            "started_at": old_ts,
            "completed_at": old_ts,
            "created_at": old_ts,
            "delivery_result": None,
            "dismissed_at": None,
        },
    )
    raw_row["automation_id"] = aid

    executed_sqls: list[tuple[str, Any]] = []

    class _FakeCursor:
        def __init__(self) -> None:
            self._call = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def execute(self, sql: str, params=None):
            executed_sqls.append((sql, params))
            self._call += 1

        async def fetchone(self):
            return {"cnt": 1}

        async def fetchall(self):
            return [raw_row]

    class _FakeConn:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        def cursor(self, **_kwargs):
            return _FakeCursor()

    monkeypatch.setattr(company_auto_db, "get_db_connection", lambda _conn=None: _FakeConn())
    monkeypatch.setattr("src.dalton.settings.is_failure_notice_enabled", lambda: False)
    monkeypatch.setattr(
        "src.dalton.llm.model_prefs.resolve_dalton_notify_enabled",
        AsyncMock(return_value=False),
    )
    monkeypatch.setattr(
        "src.dalton.notify.dispatch.populate_automation_notify_state",
        AsyncMock(return_value=None),
    )
    # Feed real summarize_execution_delivery with a failed notify ledger row (no pre-baked delivery_summary).
    load_notify_mock = create_autospec(
        execution_delivery_status.load_execution_notify_rows,
        return_value={
            eid.lower(): [
                {
                    "delivery_id": _uid("del-1"),
                    "execution_id": eid,
                    "automation_id": aid,
                    "channel": "feishu",
                    "target": "feishu:chat:oc_group1",
                    "status": "failed",
                    "attempt_count": 3,
                    "error_code": "attempts_exhausted",
                    "payload_json": {"source": "automation_completion"},
                    "created_at": old_ts,
                    "updated_at": old_ts,
                }
            ]
        },
    )
    monkeypatch.setattr(
        execution_delivery_status,
        "load_execution_notify_rows",
        load_notify_mock,
    )

    principal = SimpleNamespace(user_id="user-1", computer_id=None)
    resp = await company_automations.list_automations_for_scope(
        principal,  # type: ignore[arg-type]
        scope="personal",
        status="attention",
        limit=50,
        offset=0,
    )

    assert resp.total == 1
    assert [str(item.automation_id) for item in resp.automations] == [aid]
    assert resp.automations[0].last_execution is not None
    assert resp.automations[0].last_execution.delivery_summary is not None
    assert resp.automations[0].last_execution.delivery_summary.status == "failed"

    # Verify SQL filtered in DB by status/delivery/warning without truncating candidates via LIMIT.
    assert len(executed_sqls) == 1
    select_sql = executed_sqls[0][0]
    assert "LIMIT %s" not in select_sql
    assert "dalton_notify_deliveries" in select_sql
    assert "automations.status = 'disabled'" in select_sql
    assert "COALESCE(le.last_execution->>'status', '') = 'waiting'" in select_sql


@pytest.mark.asyncio
async def test_company_attention_uses_bounded_db_queries_not_full_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Company status=attention queries bounded attention candidates instead of full catalog reads."""
    monkeypatch.setattr(company_task_read, "require_company_scope_read_access", AsyncMock(return_value=None))
    monkeypatch.setattr(company_task_read, "_require_complete_manifest", AsyncMock(return_value=["prices"]))
    monkeypatch.setattr(
        company_data_db,
        "load_viewer_company_dismissals",
        create_autospec(company_data_db.load_viewer_company_dismissals, return_value={}),
    )

    full_agents_mock = create_autospec(company_data_db.list_company_agent_rows)
    full_defs_mock = create_autospec(company_data_db.list_active_manifest_def_rows)
    full_runs_mock = create_autospec(company_data_db.list_latest_script_runs)
    enrich_mock = create_autospec(execution_delivery_status.enrich_automations_with_delivery_summary)
    monkeypatch.setattr(company_data_db, "list_company_agent_rows", full_agents_mock)
    monkeypatch.setattr(company_data_db, "list_active_manifest_def_rows", full_defs_mock)
    monkeypatch.setattr(company_data_db, "list_latest_script_runs", full_runs_mock)
    monkeypatch.setattr(
        execution_delivery_status,
        "enrich_automations_with_delivery_summary",
        enrich_mock,
    )

    attn_agents_mock = create_autospec(
        company_data_db.list_company_attention_agent_rows,
        return_value=[],
    )
    attn_scripts_mock = create_autospec(
        company_data_db.list_company_attention_script_rows,
        return_value=[],
    )
    monkeypatch.setattr(company_data_db, "list_company_attention_agent_rows", attn_agents_mock)
    monkeypatch.setattr(company_data_db, "list_company_attention_script_rows", attn_scripts_mock)

    principal = SimpleNamespace(user_id="internal-1", computer_id=None)
    resp = await company_task_read.list_company_automations(
        principal,  # type: ignore[arg-type]
        status="attention",
        limit=50,
        offset=0,
    )

    assert resp.total == 0
    assert resp.truncated is False
    assert resp.automations == []
    attn_agents_mock.assert_awaited_once()
    attn_scripts_mock.assert_awaited_once()
    full_agents_mock.assert_not_called()
    full_defs_mock.assert_not_called()
    full_runs_mock.assert_not_called()
    enrich_mock.assert_not_called()


@pytest.mark.asyncio
async def test_company_agent_and_script_viewer_scoped_dismiss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Internal viewers can dismiss failed/delivery-failed company agents and scripts for themselves."""
    from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID

    aid = _uid("auto-co-dismiss")
    eid = _uid("exec-co-dismiss")
    run_id = _uid("run-co-script-dismiss")
    co_row = _agent_row(
        "co-dismiss",
        user_id=COMPANY_SYSTEM_USER_ID,
        scope="company",
        notify_storage_mode="task_row",
        notify_enabled=True,
        notify_routes=["feishu:chat:oc_team"],
        last_execution={
            "automation_execution_id": eid,
            "automation_id": aid,
            "status": "failed",
            "scheduled_at": NOW,
            "started_at": NOW,
            "completed_at": NOW,
            "created_at": NOW,
            "delivery_result": None,
            "dismissed_at": None,
        },
    )
    co_row["automation_id"] = aid

    recorded: dict[tuple[str, str], str] = {}

    async def _record(user_id: str, execution_id: str, **_kwargs) -> str:
        ts = NOW.isoformat()
        recorded[(user_id, execution_id.lower())] = ts
        return ts

    async def _load(user_id: str, **_kwargs) -> dict[str, str]:
        return {k_eid: ts for (k_uid, k_eid), ts in recorded.items() if k_uid == user_id}

    monkeypatch.setattr(company_task_read, "require_company_scope_read_access", AsyncMock(return_value=None))
    monkeypatch.setattr(company_data_db, "get_company_agent_detail", AsyncMock(return_value=co_row))
    monkeypatch.setattr(
        company_data_db,
        "get_company_agent_execution_by_id",
        AsyncMock(return_value={"automation_execution_id": eid, "automation_id": aid, "status": "failed"}),
    )
    monkeypatch.setattr(company_data_db, "record_viewer_company_dismissal", _record)
    monkeypatch.setattr(company_data_db, "load_viewer_company_dismissals", _load)
    monkeypatch.setattr(execution_delivery_status, "enrich_automations_with_delivery_summary", AsyncMock(return_value=None))
    monkeypatch.setattr(
        execution_delivery_status,
        "enrich_executions_with_delivery_summary",
        create_autospec(execution_delivery_status.enrich_executions_with_delivery_summary, return_value=None),
    )

    viewer = SimpleNamespace(user_id="member-1", computer_id=None)
    agent_resp = await company_task_read.dismiss_company_agent_execution(
        viewer,  # type: ignore[arg-type]
        aid,
        eid,
    )
    assert agent_resp.last_execution is not None
    assert agent_resp.last_execution.dismissed_at is not None
    assert not company_automations.agent_needs_attention(agent_resp)

    # Company script dismiss
    monkeypatch.setattr(company_task_read, "_require_known_manifest_key", lambda _k: None)
    monkeypatch.setattr(
        company_data_db,
        "get_script_def_row",
        AsyncMock(
            return_value={
                "job_key": "prices",
                "title": "Close prices",
                "cron_expr": "0 8 * * 1-5",
                "timezone": "Asia/Shanghai",
                "enabled": True,
                "paused_by_user": False,
                "notify_enabled": True,
                "notify_routes": ["feishu:chat:oc_team"],
                "notify_storage_mode": "task_row",
                "config_version": 1,
                "active_version": 1,
                "updated_by": "admin-1",
                "updated_at": NOW,
                "migration_state": None,
                "deleted_at": None,
                "deleted_by": None,
            }
        ),
    )
    monkeypatch.setattr(
        company_data_db,
        "get_script_run_by_id",
        AsyncMock(return_value={"run_id": run_id, "job_key": "prices", "status": "failed"}),
    )
    monkeypatch.setattr(
        company_data_db,
        "list_latest_script_runs",
        AsyncMock(
            return_value={
                "prices": {
                    "run_id": run_id,
                    "job_key": "prices",
                    "status": "failed",
                    "scheduled_slot_utc": NOW,
                    "started_at": NOW,
                    "completed_at": NOW,
                    "created_at": NOW,
                    "exit_code": 1,
                    "failure_reason": "boom",
                    "notify_status": None,
                    "triggered_by_user_id": None,
                    "log_tail": None,
                    "trigger_source": "cron",
                }
            }
        ),
    )

    script_resp = await company_task_read.dismiss_company_script_execution(
        viewer,  # type: ignore[arg-type]
        "prices",
        run_id,
    )
    assert script_resp.last_execution is not None
    assert script_resp.last_execution.dismissed_at is not None
    assert not company_task_read.script_needs_attention(script_resp)

    # Healthy script run cannot be dismissed (raises ValueError -> HTTP 409).
    monkeypatch.setattr(
        company_data_db,
        "get_script_run_by_id",
        AsyncMock(return_value={"run_id": run_id, "job_key": "prices", "status": "succeeded"}),
    )
    with pytest.raises(ValueError, match="Only a failed run can be dismissed"):
        await company_task_read.dismiss_company_script_execution(
            viewer,  # type: ignore[arg-type]
            "prices",
            run_id,
        )

    # External member is refused with 403.
    monkeypatch.setattr(
        company_task_read,
        "require_company_scope_read_access",
        AsyncMock(side_effect=HTTPException(status_code=403, detail="Forbidden")),
    )
    with pytest.raises(HTTPException) as exc_info:
        await company_task_read.dismiss_company_script_execution(
            viewer,  # type: ignore[arg-type]
            "prices",
            run_id,
        )
    assert exc_info.value.status_code == 403


def test_capabilities_exposes_delivery_dismiss_support_matching_dalton_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("src.dalton.settings.is_dalton_enabled", lambda: False)
    payload_core = dalton_capabilities.get_capabilities_payload()
    assert payload_core["delivery_dismiss_supported"] is False

    monkeypatch.setattr("src.dalton.settings.is_dalton_enabled", lambda: True)
    payload_dalton = dalton_capabilities.get_capabilities_payload()
    assert payload_dalton["delivery_dismiss_supported"] is True


@pytest.mark.asyncio
async def test_try_dismiss_delivery_failed_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    class _FakeCursor:
        def __init__(self, *, row: dict | None, rowcount: int = 1) -> None:
            self._row = row
            self.rowcount = rowcount
            self.executed: list[str] = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def execute(self, sql: str, _params=None):
            self.executed.append(sql)

        async def fetchone(self):
            return self._row

    class _FakeConn:
        def __init__(self, cur: _FakeCursor) -> None:
            self._cur = cur

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        def cursor(self, **_kwargs):
            return self._cur

    select_cur = _FakeCursor(
        row={
            "automation_execution_id": "exec-1",
            "automation_id": "auto-1",
            "status": "completed",
            "completed_at": NOW,
            "delivery_result": None,
        }
    )
    update_cur = _FakeCursor(row=None, rowcount=1)
    conns = iter([_FakeConn(select_cur), _FakeConn(update_cur)])
    monkeypatch.setattr(execution_delivery_status, "get_db_connection", lambda: next(conns))

    async def _enrich(items):
        items[0]["delivery_summary"] = {"status": "failed"}

    monkeypatch.setattr(
        execution_delivery_status,
        "enrich_executions_with_delivery_summary",
        _enrich,
    )

    dismissed = await execution_delivery_status.try_dismiss_delivery_failed_execution(
        automation_id="auto-1",
        execution_id="exec-1",
    )
    assert dismissed is True
    assert any("UPDATE automation_executions" in sql for sql in update_cur.executed)

    select_cur2 = _FakeCursor(
        row={
            "automation_execution_id": "exec-2",
            "automation_id": "auto-1",
            "status": "completed",
            "completed_at": NOW,
            "delivery_result": None,
        }
    )
    monkeypatch.setattr(execution_delivery_status, "get_db_connection", lambda: _FakeConn(select_cur2))

    async def _enrich_ok(items):
        items[0]["delivery_summary"] = {"status": "delivered"}

    monkeypatch.setattr(
        execution_delivery_status,
        "enrich_executions_with_delivery_summary",
        _enrich_ok,
    )

    assert (
        await execution_delivery_status.try_dismiss_delivery_failed_execution(
            automation_id="auto-1",
            execution_id="exec-2",
        )
        is False
    )


@pytest.mark.asyncio
async def test_attention_returns_older_failure_behind_101_healthy_report_profile_tasks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """101 newer healthy report_profile tasks must not hide an older failed task; total=1."""
    healthy_meta = {
        "report_profile": {
            "profile": "ai-finance-daily",
            "report_targets": ["feishu:user:ou_self"],
            "failure_targets": [],
        }
    }
    healthy_rows: list[dict[str, Any]] = []
    for idx in range(101):
        row = _agent_row(
            f"healthy-rp-{idx}",
            scope="personal",
            instruction="Run dalton-ai-finance-daily report.",
            metadata=healthy_meta,
        )
        row["created_at"] = NOW - timedelta(minutes=idx)
        row["updated_at"] = NOW - timedelta(minutes=idx)
        healthy_rows.append(row)

    failed_aid = _uid("auto-older-failed")
    failed_eid = _uid("exec-older-failed")
    older_ts = NOW - timedelta(days=5)
    older_failed_row = _agent_row(
        "older-failed",
        scope="personal",
        last_execution={
            "automation_execution_id": failed_eid,
            "automation_id": failed_aid,
            "status": "failed",
            "scheduled_at": older_ts,
            "started_at": older_ts,
            "completed_at": older_ts,
            "created_at": older_ts,
            "delivery_result": None,
            "dismissed_at": None,
        },
    )
    older_failed_row["automation_id"] = failed_aid
    older_failed_row["created_at"] = older_ts
    older_failed_row["updated_at"] = older_ts

    all_candidates = [*healthy_rows, older_failed_row]

    class _FakeCursor:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def execute(self, sql: str, _params=None):
            assert "LIMIT %s" not in sql

        async def fetchall(self):
            return all_candidates

    class _FakeConn:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        def cursor(self, **_kwargs):
            return _FakeCursor()

    monkeypatch.setattr(company_auto_db, "get_db_connection", lambda _conn=None: _FakeConn())
    monkeypatch.setattr(
        execution_delivery_status,
        "load_execution_notify_rows",
        create_autospec(execution_delivery_status.load_execution_notify_rows, return_value={}),
    )
    monkeypatch.setattr("src.dalton.settings.is_failure_notice_enabled", lambda: False)
    monkeypatch.setattr(
        "src.dalton.notify.dispatch.populate_automation_notify_state",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(report_delivery, "resolve_dalton_notify_enabled", AsyncMock(return_value=True))
    monkeypatch.setattr(
        "src.dalton.llm.model_prefs.resolve_dalton_notify_enabled",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(report_delivery, "resolve_dalton_notify_overrides", AsyncMock(return_value={}))
    monkeypatch.setattr(
        report_delivery,
        "resolve_dalton_notify_targets",
        AsyncMock(return_value=["feishu:user:ou_self"]),
    )
    monkeypatch.setattr(
        report_delivery,
        "resolve_dalton_notify_routes",
        AsyncMock(
            return_value={
                f"automation:{row['automation_id']}": ["feishu:user:ou_self"]
                for row in healthy_rows
            }
        ),
    )
    monkeypatch.setattr("src.dalton.access_tiers.is_internal_or_admin", AsyncMock(return_value=True))

    principal = SimpleNamespace(user_id="user-1", computer_id=None)
    resp = await company_automations.list_automations_for_scope(
        principal,  # type: ignore[arg-type]
        scope="personal",
        status="attention",
        limit=50,
        offset=0,
    )

    assert resp.total == 1
    assert resp.truncated is False
    assert [str(item.automation_id) for item in resp.automations] == [failed_aid]


@pytest.mark.asyncio
async def test_attention_hard_cap_300_sets_truncated_for_scope_and_company(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exceeding 300 real attention items returns first 300, total=300, truncated=True."""
    disabled_rows = [
        _agent_row(f"cap-{idx}", scope="personal", status="disabled")
        for idx in range(305)
    ]
    monkeypatch.setattr(
        company_auto_db,
        "list_scope_attention_candidates_db",
        create_autospec(company_auto_db.list_scope_attention_candidates_db, return_value=disabled_rows),
    )
    monkeypatch.setattr(
        "src.dalton.llm.model_prefs.resolve_dalton_notify_enabled",
        create_autospec(model_prefs.resolve_dalton_notify_enabled, return_value=False),
    )
    monkeypatch.setattr(
        "src.dalton.notify.dispatch.populate_automation_notify_state",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        execution_delivery_status,
        "enrich_automations_with_delivery_summary",
        AsyncMock(return_value=None),
    )

    principal = SimpleNamespace(user_id="user-1", computer_id=None)
    resp = await company_automations.list_automations_for_scope(
        principal,  # type: ignore[arg-type]
        scope="personal",
        status="attention",
        limit=50,
        offset=0,
    )
    assert len(resp.automations) == 300
    assert resp.total == 300
    assert resp.truncated is True

    # Company scope applies the same 300-item hard cap.
    from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID

    company_rows = [
        _agent_row(
            f"co-cap-{idx}",
            user_id=COMPANY_SYSTEM_USER_ID,
            scope="company",
            status="disabled",
            notify_storage_mode="task_row",
            notify_enabled=True,
            notify_routes=[],
        )
        for idx in range(305)
    ]
    monkeypatch.setattr(company_task_read, "require_company_scope_read_access", AsyncMock(return_value=None))
    monkeypatch.setattr(company_task_read, "_require_complete_manifest", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        company_data_db,
        "load_viewer_company_dismissals",
        create_autospec(company_data_db.load_viewer_company_dismissals, return_value={}),
    )
    monkeypatch.setattr(
        company_data_db,
        "list_company_attention_agent_rows",
        create_autospec(company_data_db.list_company_attention_agent_rows, return_value=company_rows),
    )
    monkeypatch.setattr(
        company_data_db,
        "list_company_attention_script_rows",
        create_autospec(company_data_db.list_company_attention_script_rows, return_value=[]),
    )

    co_resp = await company_task_read.list_company_automations(
        principal,  # type: ignore[arg-type]
        status="attention",
        limit=50,
        offset=0,
    )
    assert len(co_resp.automations) == 300
    assert co_resp.total == 300
    assert co_resp.truncated is True


@pytest.mark.asyncio
async def test_waiting_price_task_with_route_warning_enters_attention_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A triggered price task in executing+waiting with route_warning enters attention candidates."""
    sql_predicate, _params = company_auto_db.build_agent_attention_sql_predicate(
        include_route_warning_candidates=True,
    )
    assert "COALESCE(le.last_execution->>'status', '') = 'waiting'" in sql_predicate
    assert "automations.status <> 'executing'" in sql_predicate

    aid = _uid("auto-waiting-price")
    eid = _uid("exec-waiting-price")
    waiting_row = _agent_row(
        "waiting-price",
        scope="personal",
        status="executing",
        instruction="Run dalton-ai-finance-daily report.",
        metadata={
            "report_profile": {
                "profile": "ai-finance-daily",
                "report_targets": ["feishu:chat:oc_missing_route"],
                "failure_targets": [],
            }
        },
        last_execution={
            "automation_execution_id": eid,
            "automation_id": aid,
            "status": "waiting",
            "scheduled_at": NOW,
            "started_at": NOW,
            "completed_at": None,
            "created_at": NOW,
            "delivery_result": None,
            "dismissed_at": None,
        },
    )
    waiting_row["automation_id"] = aid
    waiting_row["trigger_type"] = "price"
    waiting_row["cron_expression"] = None

    monkeypatch.setattr(
        company_auto_db,
        "list_scope_attention_candidates_db",
        create_autospec(company_auto_db.list_scope_attention_candidates_db, return_value=[waiting_row]),
    )
    monkeypatch.setattr(
        execution_delivery_status,
        "load_execution_notify_rows",
        create_autospec(execution_delivery_status.load_execution_notify_rows, return_value={}),
    )
    monkeypatch.setattr("src.dalton.settings.is_failure_notice_enabled", lambda: False)
    monkeypatch.setattr(
        "src.dalton.notify.dispatch.populate_automation_notify_state",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(report_delivery, "resolve_dalton_notify_enabled", AsyncMock(return_value=True))
    monkeypatch.setattr(
        "src.dalton.llm.model_prefs.resolve_dalton_notify_enabled",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(report_delivery, "resolve_dalton_notify_overrides", AsyncMock(return_value={}))
    monkeypatch.setattr(
        report_delivery,
        "resolve_dalton_notify_targets",
        AsyncMock(return_value=["feishu:user:ou_self"]),
    )
    monkeypatch.setattr(report_delivery, "resolve_dalton_notify_routes", AsyncMock(return_value={}))
    monkeypatch.setattr("src.dalton.access_tiers.is_internal_or_admin", AsyncMock(return_value=True))

    principal = SimpleNamespace(user_id="user-1", computer_id=None)
    resp = await company_automations.list_automations_for_scope(
        principal,  # type: ignore[arg-type]
        scope="personal",
        status="attention",
    )
    assert resp.total == 1
    assert [str(item.automation_id) for item in resp.automations] == [aid]
    assert resp.automations[0].route_warning
