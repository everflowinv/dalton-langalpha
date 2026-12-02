"""Unit tests for cross-page ``status=attention`` filtering and delivery-failed run dismissal."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import NAMESPACE_DNS, uuid5

import pytest

from src.dalton.services import company_automations, company_task_read, execution_delivery_status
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


def _script_response(
    job_key: str,
    *,
    enabled: bool = True,
    paused_by_user: bool = False,
    last_status: str | None = "succeeded",
    delivery_status: str | None = None,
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


def test_script_needs_attention_covers_failed_disabled_and_delivery_failed() -> None:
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


@pytest.mark.asyncio
async def test_list_automations_for_scope_attention_filters_across_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    healthy = _agent_response("healthy-1", last_status="completed", delivery_status="delivered")
    delivery_failed = _agent_response("df-55", last_status="completed", delivery_status="failed")
    disabled_row = _agent_response("dis-60", status="disabled", last_status="failed")

    candidates = [
        {
            "automation_id": item.automation_id,
            "user_id": item.user_id,
            "name": item.name,
            "trigger_type": item.trigger_type,
            "cron_expression": item.cron_expression,
            "timezone": item.timezone,
            "instruction": item.instruction,
            "thread_strategy": item.thread_strategy,
            "status": item.status,
            "max_failures": item.max_failures,
            "failure_count": item.failure_count,
            "created_at": item.created_at,
            "updated_at": item.updated_at,
            "scope": "personal",
            "last_execution": item.last_execution.model_dump() if item.last_execution else None,
        }
        for item in (healthy, delivery_failed, disabled_row)
    ]

    monkeypatch.setattr(
        company_automations.company_auto_db,
        "list_scope_attention_candidates_db",
        AsyncMock(return_value=candidates),
    )
    monkeypatch.setattr(
        "src.dalton.notify.dispatch.populate_automation_notify_state",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "src.dalton.services.execution_delivery_status.enrich_automations_with_delivery_summary",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr("src.dalton.settings.is_dalton_enabled", lambda: False)

    principal = SimpleNamespace(user_id="user-1", computer_id=None)
    resp = await company_automations.list_automations_for_scope(
        principal,  # type: ignore[arg-type]
        scope="personal",
        status="attention",
        limit=100,
        offset=0,
    )
    assert resp.total == 2
    assert [str(item.automation_id) for item in resp.automations] == [
        str(delivery_failed.automation_id),
        str(disabled_row.automation_id),
    ]


@pytest.mark.asyncio
async def test_try_dismiss_delivery_failed_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(execution_delivery_status, "is_dalton_enabled", lambda: True)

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

    # Delivered completed run is not dismissable.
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
