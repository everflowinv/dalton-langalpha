"""Unit tests for execution data_gaps storage, tool reporting, and API exposure."""

from __future__ import annotations

import json
import subprocess
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from unittest.mock import create_autospec

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

from src.dalton.access_tiers import is_internal_or_admin
from src.dalton.automations.report_continuation import REPORT_CONTINUATION_KEY
from src.dalton.database import automation_reports as reports_db
from src.dalton.database import execution_data_gaps as gaps_db
from src.dalton.automations.execution_data_gaps_types import (
    MAX_DATA_GAP_FIELD_CHARS,
    MAX_DATA_GAPS,
    merge_data_gaps,
    normalize_data_gap_item,
    parse_stored_data_gaps,
    validate_data_gaps_input,
)
from src.dalton.database.execution_data_gaps import append_automation_execution_data_gaps
from src.dalton.services import company_task_read
from src.dalton.tools import automation_report_tools as report_tools
from src.dalton.tools.automation_report_tools import create_automation_report_tools
from src.server.database import automation as auto_db
from src.server.database import automation_executions as exec_db
from src.server.models.automation import (
    AutomationExecutionResponse,
    AutomationRunResponse,
    ScriptExecutionResponse,
    ScriptRunResponse,
)
from tests.conftest import create_test_app

_USER = "user-1"
_WORKSPACE = "ws-1"
_THREAD = "thread-1"
_RUN = "run-1"
_AUTOMATION = "22222222-2222-4222-8222-222222222222"
_EXECUTION = "11111111-1111-4111-8111-111111111111"
_NOW = datetime(2026, 12, 10, 8, 0, tzinfo=UTC)


def _config(**overrides: Any) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "user_id": _USER,
        "workspace_id": _WORKSPACE,
        "thread_id": _THREAD,
        "run_id": _RUN,
        "turn_origin_automation_id": _AUTOMATION,
        "automation_execution_id": _EXECUTION,
    }
    cfg.update(overrides)
    return {"configurable": cfg}


@dataclass
class _AutospecExecutionGapsDB:
    """In-memory state backed by ``create_autospec`` psycopg async doubles."""

    automation_id: str = _AUTOMATION
    execution_id: str = _EXECUTION
    user_id: str = _USER
    workspace_id: str = _WORKSPACE
    thread_id: str = _THREAD
    run_id: str = _RUN
    status: str = "running"
    data_gaps: Any = None
    update_count: int = 0
    sql_log: list[str] = field(default_factory=list)

    def make_connection(self) -> Any:
        conn = create_autospec(psycopg.AsyncConnection, instance=True)
        cur = create_autospec(psycopg.AsyncCursor, instance=True)
        tx = create_autospec(psycopg.AsyncTransaction, instance=True)
        cur.__aenter__.return_value = cur
        cur.__aexit__.return_value = None
        tx.__aenter__.return_value = tx
        tx.__aexit__.return_value = None
        conn.cursor.return_value = cur
        conn.transaction.return_value = tx

        automation_row = {
            "automation_id": self.automation_id,
            "user_id": self.user_id,
            "workspace_id": self.workspace_id,
            "name": "Test Task",
            "metadata": {},
            "delivery_config": None,
            "scope": "personal",
            "notify_storage_mode": "legacy",
            "notify_enabled": False,
            "notify_routes": [],
        }
        execution_row = {
            "automation_execution_id": self.execution_id,
            "automation_id": self.automation_id,
            "status": self.status,
            "conversation_thread_id": self.thread_id,
            "conversation_response_id": self.run_id,
            "coverage_unit_id": None,
            "coverage_unit_version": None,
            "execution_delivery": None,
            "execution_delivery_result": None,
        }
        last_row: list[dict[str, Any] | None] = [None]

        async def _execute(sql: str, params: tuple[Any, ...] = ()) -> None:
            self.sql_log.append(sql)
            normalized = " ".join(sql.split()).upper()
            if "SELECT AUTOMATION_ID::TEXT AS AUTOMATION_ID FROM AUTOMATION_EXECUTIONS" in normalized:
                last_row[0] = (
                    {"automation_id": self.automation_id}
                    if params and str(params[0]) == self.execution_id
                    else None
                )
            elif "FROM AUTOMATIONS WHERE AUTOMATION_ID = %S::UUID FOR UPDATE" in normalized:
                last_row[0] = (
                    dict(automation_row)
                    if params and str(params[0]) == self.automation_id
                    else None
                )
            elif (
                "FROM AUTOMATION_EXECUTIONS WHERE AUTOMATION_EXECUTION_ID = %S::UUID"
                " AND AUTOMATION_ID = %S::UUID FOR UPDATE"
            ) in normalized:
                last_row[0] = (
                    dict(execution_row)
                    if (
                        len(params) >= 2
                        and str(params[0]) == self.execution_id
                        and str(params[1]) == self.automation_id
                    )
                    else None
                )
            elif "SELECT DATA_GAPS FROM AUTOMATION_EXECUTIONS" in normalized:
                last_row[0] = {"data_gaps": self.data_gaps}
            elif "UPDATE AUTOMATION_EXECUTIONS SET DATA_GAPS" in normalized:
                self.data_gaps = json.loads(params[0])
                self.update_count += 1
                last_row[0] = None
            else:
                raise AssertionError(f"Unexpected SQL: {sql}")

        async def _fetchone() -> dict[str, Any] | None:
            return last_row[0]

        cur.execute.side_effect = _execute
        cur.fetchone.side_effect = _fetchone
        return conn


# ---------------------------------------------------------------------------
# Normalization, truncation, and merging
# ---------------------------------------------------------------------------


def test_normalize_and_truncate_gap_fields() -> None:
    long_item = "A" * (MAX_DATA_GAP_FIELD_CHARS + 30)
    long_reason = "B" * (MAX_DATA_GAP_FIELD_CHARS + 50)
    long_source = "C" * (MAX_DATA_GAP_FIELD_CHARS + 10)

    normalized = normalize_data_gap_item(
        {"item": f"  {long_item} ", "reason": long_reason, "source": long_source}
    )
    assert normalized is not None
    assert len(normalized["item"]) == MAX_DATA_GAP_FIELD_CHARS
    assert len(normalized["reason"]) == MAX_DATA_GAP_FIELD_CHARS
    assert len(normalized["source"]) == MAX_DATA_GAP_FIELD_CHARS

    without_source = normalize_data_gap_item(
        {"item": "韩国信用余额", "reason": "接口超时", "source": "   "}
    )
    assert without_source == {"item": "韩国信用余额", "reason": "接口超时"}


@pytest.mark.parametrize(
    "bad_input",
    [
        None,
        [],
        "not-a-list",
        [{"item": "", "reason": "超时"}],
        [{"item": "数据", "reason": "   "}],
        [{"item": 123, "reason": "超时"}],
        [{"item": "数据", "reason": "超时", "source": 42}],
        ["not-a-dict"],
    ],
)
def test_validate_data_gaps_input_rejects_invalid_payloads(bad_input: Any) -> None:
    entries, err = validate_data_gaps_input(bad_input)
    assert entries is None
    assert err == "invalid_gaps"


def test_merge_data_gaps_appends_and_caps_at_max() -> None:
    first_batch = [{"item": f"item-{i}", "reason": f"reason-{i}"} for i in range(15)]
    second_batch = [{"item": f"item-{i}", "reason": f"reason-{i}"} for i in range(15, 25)]

    merged = merge_data_gaps(first_batch, second_batch)
    assert len(merged) == MAX_DATA_GAPS
    assert merged[0] == {"item": "item-0", "reason": "reason-0"}
    assert merged[-1] == {
        "item": f"item-{MAX_DATA_GAPS - 1}",
        "reason": f"reason-{MAX_DATA_GAPS - 1}",
    }
    assert parse_stored_data_gaps(json.dumps(merged)) == merged


# ---------------------------------------------------------------------------
# DB storage: append semantics, cap reporting, and running-only enforcement
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_append_data_gaps_twice_accumulates_and_reports_counts() -> None:
    state = _AutospecExecutionGapsDB()
    conn = state.make_connection()

    res1 = await append_automation_execution_data_gaps(
        user_id=_USER,
        workspace_id=_WORKSPACE,
        thread_id=_THREAD,
        run_id=_RUN,
        automation_id=_AUTOMATION,
        execution_id=_EXECUTION,
        gaps=[{"item": "韩国信用余额", "reason": "接口超时", "source": "kr-leverage"}],
        conn=conn,
    )
    assert res1 == {
        "ok": True,
        "action": "gaps",
        "execution_id": _EXECUTION,
        "count": 1,
        "added": 1,
        "truncated": 0,
        "data_gaps": [
            {"item": "韩国信用余额", "reason": "接口超时", "source": "kr-leverage"}
        ],
    }

    res2 = await append_automation_execution_data_gaps(
        user_id=_USER,
        workspace_id=_WORKSPACE,
        thread_id=_THREAD,
        run_id=_RUN,
        automation_id=_AUTOMATION,
        execution_id=_EXECUTION,
        gaps=[{"item": "AlphaEngine 研报", "reason": "服务不可用"}],
        conn=conn,
    )
    assert res2 == {
        "ok": True,
        "action": "gaps",
        "execution_id": _EXECUTION,
        "count": 2,
        "added": 1,
        "truncated": 0,
        "data_gaps": [
            {"item": "韩国信用余额", "reason": "接口超时", "source": "kr-leverage"},
            {"item": "AlphaEngine 研报", "reason": "服务不可用"},
        ],
    }
    assert state.data_gaps == res2["data_gaps"]
    assert state.update_count == 2


@pytest.mark.asyncio
async def test_append_data_gaps_reports_added_and_truncated_counts_at_cap() -> None:
    existing = [{"item": f"item-{i}", "reason": f"reason-{i}"} for i in range(18)]
    state = _AutospecExecutionGapsDB(data_gaps=list(existing))
    conn = state.make_connection()

    partial = await append_automation_execution_data_gaps(
        user_id=_USER,
        workspace_id=_WORKSPACE,
        thread_id=_THREAD,
        run_id=_RUN,
        automation_id=_AUTOMATION,
        execution_id=_EXECUTION,
        gaps=[{"item": f"new-{i}", "reason": "missing"} for i in range(5)],
        conn=conn,
    )
    assert partial["ok"] is True
    assert partial["count"] == MAX_DATA_GAPS
    assert partial["added"] == 2
    assert partial["truncated"] == 3
    assert state.update_count == 1

    overflow = await append_automation_execution_data_gaps(
        user_id=_USER,
        workspace_id=_WORKSPACE,
        thread_id=_THREAD,
        run_id=_RUN,
        automation_id=_AUTOMATION,
        execution_id=_EXECUTION,
        gaps=[{"item": f"extra-{i}", "reason": "missing"} for i in range(3)],
        conn=conn,
    )
    assert overflow["ok"] is True
    assert overflow["count"] == MAX_DATA_GAPS
    assert overflow["added"] == 0
    assert overflow["truncated"] == 3
    assert state.update_count == 1


@pytest.mark.asyncio
async def test_append_data_gaps_refuses_non_running_or_mismatched_execution() -> None:
    completed_state = _AutospecExecutionGapsDB(status="completed")
    res = await append_automation_execution_data_gaps(
        user_id=_USER,
        workspace_id=_WORKSPACE,
        thread_id=_THREAD,
        run_id=_RUN,
        automation_id=_AUTOMATION,
        execution_id=_EXECUTION,
        gaps=[{"item": "价格", "reason": "超时"}],
        conn=completed_state.make_connection(),
    )
    assert res["ok"] is False
    assert res["code"] == "execution_not_running"
    assert completed_state.data_gaps is None
    assert completed_state.update_count == 0

    other_state = _AutospecExecutionGapsDB()
    bad_owner = await append_automation_execution_data_gaps(
        user_id="other-user",
        workspace_id=_WORKSPACE,
        thread_id=_THREAD,
        run_id=_RUN,
        automation_id=_AUTOMATION,
        execution_id=_EXECUTION,
        gaps=[{"item": "价格", "reason": "超时"}],
        conn=other_state.make_connection(),
    )
    assert bad_owner["ok"] is False
    assert bad_owner["code"] == "owner_mismatch"
    assert other_state.data_gaps is None
    assert other_state.update_count == 0


# ---------------------------------------------------------------------------
# Tool layer: automation_report(action="gaps")
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tool_gaps_action_appends_twice_without_report_run_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _AutospecExecutionGapsDB()
    conn = state.make_connection()

    async def _append_via_autospec_conn(
        *,
        user_id: str,
        workspace_id: str,
        thread_id: str,
        run_id: str,
        automation_id: str,
        execution_id: str,
        gaps: list[dict[str, Any]] | None,
        conn: Any = conn,
    ) -> dict[str, Any]:
        return await append_automation_execution_data_gaps(
            user_id=user_id,
            workspace_id=workspace_id,
            thread_id=thread_id,
            run_id=run_id,
            automation_id=automation_id,
            execution_id=execution_id,
            gaps=gaps,
            conn=conn,
        )

    appender = create_autospec(
        append_automation_execution_data_gaps,
        side_effect=_append_via_autospec_conn,
    )
    allowed = create_autospec(is_internal_or_admin, return_value=True)
    monkeypatch.setattr(report_tools, "append_automation_execution_data_gaps", appender)
    monkeypatch.setattr(report_tools, "is_internal_or_admin", allowed)

    tool = create_automation_report_tools()[0]
    assert "某个数据源取不到、或某几家公司没取到时，用 gaps 记下来，报告照常发" in tool.description

    first = json.loads(
        await tool.ainvoke(
            {
                "action": "gaps",
                "gaps": [{"item": "韩国信用余额", "reason": "接口超时", "source": "kr-leverage"}],
            },
            config=_config(),
        )
    )
    second = json.loads(
        await tool.ainvoke(
            {
                "action": "gaps",
                "gaps": [{"item": "公司 B 财报", "reason": "未发布"}],
            },
            config=_config(),
        )
    )
    assert first["ok"] is True
    assert first["count"] == 1
    assert first["added"] == 1
    assert first["truncated"] == 0
    assert second["ok"] is True
    assert second["count"] == 2
    assert second["added"] == 1
    assert second["truncated"] == 0
    assert second["data_gaps"] == [
        {"item": "韩国信用余额", "reason": "接口超时", "source": "kr-leverage"},
        {"item": "公司 B 财报", "reason": "未发布"},
    ]
    assert appender.await_count == 2


@pytest.mark.asyncio
async def test_tool_gaps_refuses_continuation_pointing_to_failed_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Manual retry / continuation identity pointing to a failed execution must be refused."""
    existing = [{"item": "已有缺口", "reason": "原轮次记录"}]
    state = _AutospecExecutionGapsDB(
        status="failed",
        run_id="orig-run-1",
        data_gaps=list(existing),
    )
    conn = state.make_connection()

    @asynccontextmanager
    async def _yield_conn(existing_conn: Any = None):
        yield existing_conn if existing_conn is not None else conn

    pool_cm = create_autospec(gaps_db.get_db_connection, side_effect=_yield_conn)
    allowed = create_autospec(is_internal_or_admin, return_value=True)
    monkeypatch.setattr(gaps_db, "get_db_connection", pool_cm)
    monkeypatch.setattr(report_tools, "is_internal_or_admin", allowed)

    retry_config = {
        "configurable": {
            "user_id": _USER,
            "workspace_id": _WORKSPACE,
            "thread_id": _THREAD,
            "run_id": "manual-retry-run-2",
            REPORT_CONTINUATION_KEY: {
                "automation_id": _AUTOMATION,
                "execution_id": _EXECUTION,
                "run_id": "orig-run-1",
            },
        }
    }

    tool = create_automation_report_tools()[0]
    res = json.loads(
        await tool.ainvoke(
            {"action": "gaps", "gaps": [{"item": "重试缺口", "reason": "不应写入"}]},
            config=retry_config,
        )
    )
    assert res["ok"] is False
    assert res["action"] == "gaps"
    assert res["code"]
    assert state.data_gaps == existing
    assert state.update_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "missing_key",
    [
        "user_id",
        "workspace_id",
        "thread_id",
        "run_id",
        "turn_origin_automation_id",
        "automation_execution_id",
    ],
)
async def test_tool_gaps_refuses_non_server_started_run(
    monkeypatch: pytest.MonkeyPatch,
    missing_key: str,
) -> None:
    appender = create_autospec(append_automation_execution_data_gaps)
    allowed = create_autospec(is_internal_or_admin, return_value=True)
    monkeypatch.setattr(report_tools, "append_automation_execution_data_gaps", appender)
    monkeypatch.setattr(report_tools, "is_internal_or_admin", allowed)

    cfg = _config()
    del cfg["configurable"][missing_key]

    tool = create_automation_report_tools()[0]
    res = json.loads(
        await tool.ainvoke(
            {"action": "gaps", "gaps": [{"item": "价格", "reason": "超时"}]},
            config=cfg,
        )
    )
    assert res["ok"] is False
    assert res["action"] == "gaps"
    assert res["code"] == "not_automation_run"
    appender.assert_not_awaited()
    allowed.assert_not_awaited()


@pytest.mark.asyncio
async def test_tool_submit_and_status_still_require_report_run_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    allowed = create_autospec(is_internal_or_admin, return_value=True)
    submit = create_autospec(reports_db.submit_automation_report)
    status = create_autospec(reports_db.read_automation_report_status)
    monkeypatch.setattr(report_tools, "is_internal_or_admin", allowed)
    monkeypatch.setattr(report_tools, "submit_automation_report", submit)
    monkeypatch.setattr(report_tools, "read_automation_report_status", status)

    tool = create_automation_report_tools()[0]
    for action in ("submit", "status"):
        res = json.loads(await tool.ainvoke({"action": action}, config=_config()))
        assert res["ok"] is False
        assert res["action"] == action
        assert res["code"] == "invalid_report_run_id"
    submit.assert_not_awaited()
    status.assert_not_awaited()


# ---------------------------------------------------------------------------
# API endpoints, SQL columns, and shared response-model parsing
# ---------------------------------------------------------------------------


def test_importing_automation_models_does_not_load_report_or_channel_modules() -> None:
    probe = (
        "import json, sys; "
        "import src.server.models.automation; "
        "forbidden = ["
        "'src.dalton.database.automation_reports', "
        "'src.dalton.database.execution_data_gaps', "
        "'src.dalton.channels.card_sender', "
        "'src.dalton.notify.channel_transport'"
        "]; "
        "loaded = [m for m in forbidden if m in sys.modules]; "
        "print('__GAPS_IMPORT_PROBE__:' + json.dumps(loaded))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        check=True,
        capture_output=True,
        text=True,
    )
    marker = "__GAPS_IMPORT_PROBE__:"
    matches = [
        line[len(marker) :]
        for line in proc.stdout.splitlines()
        if line.startswith(marker)
    ]
    assert len(matches) == 1
    assert json.loads(matches[0]) == []


def test_execution_columns_sql_includes_data_gaps() -> None:
    assert "e.data_gaps" in auto_db.EXECUTION_COLUMNS


def test_agent_and_script_models_share_identical_data_gaps_parsing() -> None:
    raw_gaps = [{"item": "  韩国信用余额  ", "reason": " 接口超时 ", "source": "  kr-leverage  "}]
    expected = [{"item": "韩国信用余额", "reason": "接口超时", "source": "kr-leverage"}]

    agent_base = {
        "automation_execution_id": _EXECUTION,
        "automation_id": _AUTOMATION,
        "status": "completed",
        "scheduled_at": _NOW,
        "created_at": _NOW,
    }
    script_base = {
        "automation_execution_id": _EXECUTION,
        "automation_id": "data:kr-leverage",
        "status": "succeeded",
        "scheduled_at": _NOW,
        "created_at": _NOW,
    }

    for empty in (None, [], "[]"):
        assert AutomationExecutionResponse.model_validate({**agent_base, "data_gaps": empty}).data_gaps is None
        assert ScriptExecutionResponse.model_validate({**script_base, "data_gaps": empty}).data_gaps is None

    for wire_value in (raw_gaps, json.dumps(raw_gaps)):
        agent_exec = AutomationExecutionResponse.model_validate({**agent_base, "data_gaps": wire_value})
        agent_run = AutomationRunResponse.model_validate(
            {**agent_base, "automation_name": "Weekly", "trigger_type": "cron", "data_gaps": wire_value}
        )
        script_exec = ScriptExecutionResponse.model_validate({**script_base, "data_gaps": wire_value})
        script_run = ScriptRunResponse.model_validate(
            {**script_base, "automation_name": "KR Leverage", "data_gaps": wire_value}
        )
        for model in (agent_exec, agent_run, script_exec, script_run):
            assert model.data_gaps is not None
            assert [g.model_dump() for g in model.data_gaps] == expected


def test_openapi_schema_includes_data_gaps_on_all_execution_models() -> None:
    from src.server.app import automations as automations_app

    app = FastAPI()
    app.include_router(automations_app.router)
    resp = TestClient(app).get("/openapi.json")
    assert resp.status_code == 200
    schemas = resp.json()["components"]["schemas"]
    assert "ExecutionDataGap" in schemas
    for name in (
        "AutomationExecutionResponse",
        "AutomationRunResponse",
        "ScriptExecutionResponse",
        "ScriptRunResponse",
    ):
        assert "data_gaps" in schemas[name]["properties"]


@pytest.mark.asyncio
async def test_automation_list_detail_and_execution_endpoints_return_data_gaps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton.database import company_data_tasks as company_data_db
    from src.server.app import automations as automations_app

    gaps = [{"item": "韩国信用余额", "reason": "接口超时", "source": "kr-leverage"}]
    execution_row = {
        "automation_execution_id": _EXECUTION,
        "automation_id": _AUTOMATION,
        "status": "completed",
        "conversation_thread_id": None,
        "scheduled_at": _NOW,
        "started_at": _NOW,
        "completed_at": _NOW,
        "error_message": None,
        "skip_reason": None,
        "failure_reason": None,
        "server_id": None,
        "delivery_result": None,
        "data_gaps": gaps,
        "created_at": _NOW,
        "dismissed_at": None,
        "wait_reason": None,
        "excerpt": "Report done",
    }
    automation_row = {
        "automation_id": _AUTOMATION,
        "user_id": "test-user-123",
        "name": "Weekly Digest",
        "description": None,
        "trigger_type": "cron",
        "cron_expression": "0 8 * * 1",
        "timezone": "UTC",
        "trigger_config": None,
        "next_run_at": _NOW,
        "last_run_at": _NOW,
        "instruction": "Summarize",
        "workspace_id": None,
        "llm_model": None,
        "reasoning_effort": None,
        "additional_context": None,
        "thread_strategy": "new",
        "conversation_thread_id": None,
        "status": "active",
        "max_failures": 3,
        "failure_count": 0,
        "disable_reason": None,
        "delivery_config": None,
        "metadata": None,
        "created_at": _NOW,
        "updated_at": _NOW,
        "last_execution": execution_row,
    }
    run_row = {
        **execution_row,
        "automation_name": "Weekly Digest",
        "trigger_type": "cron",
        "workspace_id": None,
    }

    list_mock = create_autospec(auto_db.list_automations, return_value=([automation_row], 1))
    get_mock = create_autospec(auto_db.get_automation, return_value=automation_row)
    execs_mock = create_autospec(exec_db.list_executions, return_value=([run_row], False))
    owner_mock = create_autospec(
        company_data_db.get_automation_owner_identity,
        return_value={"scope": "personal", "user_id": "test-user-123", "deleted_at": None},
    )
    monkeypatch.setattr(automations_app.auto_db, "list_automations", list_mock)
    monkeypatch.setattr(automations_app.auto_db, "get_automation", get_mock)
    monkeypatch.setattr(automations_app.exec_db, "list_executions", execs_mock)
    monkeypatch.setattr(company_data_db, "get_automation_owner_identity", owner_mock)

    app = create_test_app(automations_app.router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        list_resp = await client.get("/api/v1/automations")
        assert list_resp.status_code == 200
        assert list_resp.json()["automations"][0]["last_execution"]["data_gaps"] == gaps

        detail_resp = await client.get(f"/api/v1/automations/{_AUTOMATION}")
        assert detail_resp.status_code == 200
        assert detail_resp.json()["last_execution"]["data_gaps"] == gaps

        feed_resp = await client.get("/api/v1/automations/executions")
        assert feed_resp.status_code == 200
        assert feed_resp.json()["executions"][0]["data_gaps"] == gaps

        history_resp = await client.get(f"/api/v1/automations/{_AUTOMATION}/executions")
        assert history_resp.status_code == 200
        assert history_resp.json()["executions"][0]["data_gaps"] == gaps


def test_script_task_read_models_preserve_data_gaps() -> None:
    gaps = [{"item": "KR Margin", "reason": "Delayed", "source": "kr-leverage"}]
    def_row = {
        "job_key": "kr-leverage",
        "title": "KR Leverage",
        "cron_expr": "0 8 * * *",
        "timezone": "Asia/Shanghai",
        "enabled": True,
        "paused_by_user": False,
        "notify_enabled": False,
        "notify_storage_mode": "task_row",
        "config_version": 1,
        "active_version": 1,
        "updated_at": _NOW,
    }
    latest_run = {
        "run_id": _EXECUTION,
        "job_key": "kr-leverage",
        "status": "succeeded",
        "scheduled_slot_utc": _NOW,
        "started_at": _NOW,
        "completed_at": _NOW,
        "created_at": _NOW,
        "exit_code": 0,
        "failure_reason": None,
        "notify_status": None,
        "triggered_by_user_id": None,
        "log_tail": None,
        "trigger_source": "schedule",
        "data_gaps": gaps,
    }

    auto_resp = company_task_read._adapt_data_task_to_automation_response(
        def_row, latest_run=latest_run
    )
    assert isinstance(auto_resp.last_execution, ScriptExecutionResponse)
    assert auto_resp.last_execution.data_gaps is not None
    assert [g.model_dump() for g in auto_resp.last_execution.data_gaps] == gaps

    run_resp = company_task_read._script_run_model(
        {
            "automation_execution_id": _EXECUTION,
            "automation_id": "data:kr-leverage",
            "automation_name": "KR Leverage",
            "status": "succeeded",
            "scheduled_at": _NOW,
            "started_at": _NOW,
            "completed_at": _NOW,
            "created_at": _NOW,
            "exit_code": 0,
            "failure_reason": None,
            "notify_status": None,
            "triggered_by_user_id": None,
            "log_tail": None,
            "trigger_source": "schedule",
            "data_gaps": gaps,
        }
    )
    assert isinstance(run_resp, ScriptRunResponse)
    assert run_resp.data_gaps is not None
    assert [g.model_dump() for g in run_resp.data_gaps] == gaps


# ---------------------------------------------------------------------------
# Step 3: Auto-merge preflight degraded_sources at settlement & data-job gaps
# ---------------------------------------------------------------------------


@dataclass
class _AutospecSettlePreflightDB:
    """In-memory DB backed by ``create_autospec`` psycopg doubles for settlement + preflight."""

    execution_id: str = _EXECUTION
    preflight_signals: Any = None
    data_gaps: Any = None
    preflight_queries: int = 0
    gap_updates: int = 0

    def make_connection(self) -> Any:
        conn = create_autospec(psycopg.AsyncConnection, instance=True)
        cur = create_autospec(psycopg.AsyncCursor, instance=True)
        tx = create_autospec(psycopg.AsyncTransaction, instance=True)
        cur.__aenter__.return_value = cur
        cur.__aexit__.return_value = None
        tx.__aenter__.return_value = tx
        tx.__aexit__.return_value = None
        conn.cursor.return_value = cur
        conn.transaction.return_value = tx

        last_row: list[dict[str, Any] | None] = [None]

        async def _execute(sql: str, params: Any = ()) -> None:
            normalized = " ".join(sql.split()).upper()
            if "FROM DALTON_PREFLIGHT_LOG" in normalized:
                self.preflight_queries += 1
                last_row[0] = (
                    {"signals": self.preflight_signals}
                    if self.preflight_signals is not None
                    else None
                )
            elif "SELECT DATA_GAPS FROM AUTOMATION_EXECUTIONS" in normalized:
                last_row[0] = {"data_gaps": self.data_gaps}
            elif "UPDATE AUTOMATION_EXECUTIONS SET DATA_GAPS" in normalized:
                self.data_gaps = json.loads(params[0])
                self.gap_updates += 1
                last_row[0] = None
            else:
                raise AssertionError(f"Unexpected SQL: {sql}")

        async def _fetchone() -> dict[str, Any] | None:
            return last_row[0]

        cur.execute.side_effect = _execute
        cur.fetchone.side_effect = _fetchone
        return conn


@pytest.mark.asyncio
async def test_settlement_merges_preflight_degraded_sources_into_completed_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton.database import automation_recycle
    from src.dalton.notify import dispatch as notify_dispatch
    from src.server.services import automation_settlement as settle_mod
    from src.server.services.automation_outcomes import Outcome

    db_state = _AutospecSettlePreflightDB(
        preflight_signals=[
            {"probe": "sec", "signal_key": "10-Q"},
            {"degraded_sources": ["fmp", "news", "fmp"]},
        ],
        data_gaps=[{"item": "韩国信用余额", "reason": "接口超时"}],
    )
    conn = db_state.make_connection()

    settled_row = {
        "conversation_thread_id": _THREAD,
        "conversation_response_id": _RUN,
        "settled_from": "running",
        "previous_failure_reason": None,
        "previous_delivery_result": None,
        "delivery": None,
    }

    async def _fake_settle_execution(
        execution_id: str, *, in_transaction: Any = None, **kwargs: Any
    ) -> dict[str, Any]:
        assert execution_id == _EXECUTION
        if in_transaction is not None:
            await in_transaction(conn, settled_row)
        return settled_row

    settle_exec_stub = create_autospec(
        settle_mod.exec_db.settle_execution, side_effect=_fake_settle_execution
    )
    monkeypatch.setattr(settle_mod.exec_db, "settle_execution", settle_exec_stub)
    monkeypatch.setattr(
        automation_recycle,
        "automation_is_soft_deleted",
        create_autospec(automation_recycle.automation_is_soft_deleted, return_value=False),
    )
    monkeypatch.setattr(
        notify_dispatch,
        "on_automation_settled",
        create_autospec(notify_dispatch.on_automation_settled, return_value=False),
    )
    monkeypatch.setattr(
        settle_mod.WebhookClient,
        "fire_event",
        create_autospec(settle_mod.WebhookClient.fire_event, return_value=None),
    )

    automation = {
        "automation_id": _AUTOMATION,
        "user_id": _USER,
        "workspace_id": _WORKSPACE,
        "name": "dalton-company-watch",
        "trigger_type": "cron",
    }

    ok = await settle_mod.settle(
        automation,
        _EXECUTION,
        Outcome.COMPLETED,
        thread_id=_THREAD,
        run_id=_RUN,
        workspace_id=_WORKSPACE,
    )
    assert ok is True
    assert db_state.preflight_queries == 1
    assert db_state.gap_updates == 1
    assert db_state.data_gaps == [
        {"item": "韩国信用余额", "reason": "接口超时"},
        {"item": "fmp", "reason": "数据源降级", "source": "preflight"},
        {"item": "news", "reason": "数据源降级", "source": "preflight"},
    ]


@pytest.mark.asyncio
async def test_settlement_leaves_data_gaps_empty_without_degraded_sources_or_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton.database import automation_recycle
    from src.dalton.notify import dispatch as notify_dispatch
    from src.server.services import automation_settlement as settle_mod
    from src.server.services.automation_outcomes import Outcome

    monkeypatch.setattr(
        automation_recycle,
        "automation_is_soft_deleted",
        create_autospec(automation_recycle.automation_is_soft_deleted, return_value=False),
    )
    monkeypatch.setattr(
        notify_dispatch,
        "on_automation_settled",
        create_autospec(notify_dispatch.on_automation_settled, return_value=False),
    )
    monkeypatch.setattr(
        settle_mod.WebhookClient,
        "fire_event",
        create_autospec(settle_mod.WebhookClient.fire_event, return_value=None),
    )

    automation = {
        "automation_id": _AUTOMATION,
        "user_id": _USER,
        "workspace_id": _WORKSPACE,
        "name": "dalton-company-watch",
        "trigger_type": "cron",
    }
    settled_row = {
        "conversation_thread_id": _THREAD,
        "conversation_response_id": _RUN,
        "settled_from": "running",
        "previous_failure_reason": None,
        "previous_delivery_result": None,
        "delivery": None,
    }

    orig_settle_execution = settle_mod.exec_db.settle_execution

    # 1. Completed run whose wake log has no degraded_sources keeps data_gaps NULL.
    clean_state = _AutospecSettlePreflightDB(
        preflight_signals=[{"probe": "sec", "signal_key": "10-Q"}],
        data_gaps=None,
    )
    clean_conn = clean_state.make_connection()

    async def _settle_clean(
        execution_id: str, *, in_transaction: Any = None, **kwargs: Any
    ) -> dict[str, Any]:
        if in_transaction is not None:
            await in_transaction(clean_conn, settled_row)
        return settled_row

    monkeypatch.setattr(
        settle_mod.exec_db,
        "settle_execution",
        create_autospec(orig_settle_execution, side_effect=_settle_clean),
    )
    assert await settle_mod.settle(
        automation,
        _EXECUTION,
        Outcome.COMPLETED,
        thread_id=_THREAD,
        run_id=_RUN,
        workspace_id=_WORKSPACE,
    )
    assert clean_state.preflight_queries == 1
    assert clean_state.gap_updates == 0
    assert clean_state.data_gaps is None

    # 2. Failed run does not write preflight degraded_sources into data_gaps.
    failed_state = _AutospecSettlePreflightDB(
        preflight_signals=[{"degraded_sources": ["fmp"]}],
        data_gaps=None,
    )
    failed_conn = failed_state.make_connection()

    async def _settle_failed(
        execution_id: str, *, in_transaction: Any = None, **kwargs: Any
    ) -> dict[str, Any]:
        if in_transaction is not None:
            await in_transaction(failed_conn, settled_row)
        return settled_row

    monkeypatch.setattr(
        settle_mod.exec_db,
        "settle_execution",
        create_autospec(orig_settle_execution, side_effect=_settle_failed),
    )
    assert await settle_mod.settle(
        automation,
        _EXECUTION,
        Outcome.FAILED,
        thread_id=_THREAD,
        run_id=_RUN,
        workspace_id=_WORKSPACE,
        error="boom",
    )
    assert failed_state.preflight_queries == 0
    assert failed_state.gap_updates == 0
    assert failed_state.data_gaps is None


def _make_data_job_db_doubles(
    responses: list[dict[str, Any]],
) -> tuple[Any, list[tuple[str, Any]]]:
    conn = create_autospec(psycopg.AsyncConnection, instance=True)
    cur = create_autospec(psycopg.AsyncCursor, instance=True)
    tx = create_autospec(psycopg.AsyncTransaction, instance=True)
    cur.__aenter__.return_value = cur
    cur.__aexit__.return_value = None
    tx.__aenter__.return_value = tx
    tx.__aexit__.return_value = None
    conn.cursor.return_value = cur
    conn.transaction.return_value = tx
    conn.closed = False

    executed: list[tuple[str, Any]] = []
    idx = [0]
    current: list[dict[str, Any]] = [{}]

    async def _execute(sql: str, params: Any = None) -> None:
        executed.append((sql, params))
        resp = responses[idx[0]] if idx[0] < len(responses) else {}
        idx[0] += 1
        current[0] = resp
        cur.rowcount = resp.get("rowcount", 1)

    async def _fetchone() -> Any:
        return current[0].get("fetchone")

    cur.execute.side_effect = _execute
    cur.fetchone.side_effect = _fetchone
    return conn, executed


def _claimed_data_task(run_id: str = "run-gaps-1") -> Any:
    from datetime import timedelta

    from src.dalton.data_jobs.scheduler import ClaimedTaskRun

    return ClaimedTaskRun(
        run_id=run_id,
        job_key="kr-leverage",
        generation=1,
        runner="container",
        command_argv=["python", "run.py"],
        workdir="/workspace",
        timeout_seconds=300,
        no_output_timeout_seconds=120,
        required_secrets=[],
        notify_enabled=False,
        scheduled_slot_utc=_NOW,
        deadline_utc=_NOW + timedelta(minutes=5),
    )


@pytest.mark.asyncio
async def test_data_job_finalize_reads_data_gaps_json_and_merges_evaluator_warnings(
    tmp_path: Any,
) -> None:
    from src.dalton.data_jobs.container_runner import (
        ContainerInspectionOutcome,
        build_path_map,
    )
    from src.dalton.data_jobs.evaluators import TaskEvaluationResult
    from src.dalton.data_jobs.scheduler import finalize_task_run

    path_map = build_path_map(
        host_var_dir=tmp_path / "host_var",
        backend_var_dir=tmp_path / "backend_var",
    )
    claimed = _claimed_data_task("run-gaps-ok")
    art_dir = path_map.backend_run_artifacts_dir(claimed.run_id)
    art_dir.mkdir(parents=True, exist_ok=True)
    (art_dir / "data_gaps.json").write_text(
        json.dumps(
            [{"item": "韩国信用余额", "reason": "接口超时", "source": "kr-leverage"}],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    lock_conn, _ = _make_data_job_db_doubles([{"fetchone": (1,)}, {"fetchone": (1,)}])
    conn, executed = _make_data_job_db_doubles(
        [
            {"rowcount": 1},  # UPDATE dalton_data_task_runs
            {"rowcount": 1, "fetchone": {"consecutive_failures": 0}},  # UPDATE defs
            {"rowcount": 1},  # UPDATE dalton_data_task_slot -> idle
        ]
    )

    committed, cf = await finalize_task_run(
        conn,
        lock_conn=lock_conn,
        docker_client=None,
        claimed=claimed,
        container_id=None,
        outcome=ContainerInspectionOutcome(
            container_id="cid-gaps",
            exit_code=0,
            oom_killed=False,
            running=False,
            log_tail="ok",
        ),
        evaluation=TaskEvaluationResult(
            ok=True,
            status="succeeded",
            warnings=["aux.northbound:timeout", "自定义告警"],
        ),
        path_map=path_map,
    )

    assert committed is True
    assert cf == 0
    update_sql, update_params = executed[0]
    assert "data_gaps" in update_sql
    assert update_params["terminal_status"] == "succeeded"
    assert json.loads(update_params["data_gaps"]) == [
        {"item": "韩国信用余额", "reason": "接口超时", "source": "kr-leverage"},
        {"item": "aux.northbound", "reason": "timeout", "source": "evaluator"},
        {"item": "自定义告警", "reason": "评估器告警", "source": "evaluator"},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("raw_content", [None, "", "   \n", "[]"])
async def test_data_job_finalize_leaves_data_gaps_empty_when_missing_or_empty(
    tmp_path: Any,
    caplog: pytest.LogCaptureFixture,
    raw_content: str | None,
) -> None:
    import logging

    from src.dalton.data_jobs.container_runner import (
        ContainerInspectionOutcome,
        build_path_map,
    )
    from src.dalton.data_jobs.evaluators import TaskEvaluationResult
    from src.dalton.data_jobs.scheduler import finalize_task_run

    path_map = build_path_map(
        host_var_dir=tmp_path / "host_var",
        backend_var_dir=tmp_path / "backend_var",
    )
    claimed = _claimed_data_task("run-gaps-empty")
    if raw_content is not None:
        art_dir = path_map.backend_run_artifacts_dir(claimed.run_id)
        art_dir.mkdir(parents=True, exist_ok=True)
        (art_dir / "data_gaps.json").write_text(raw_content, encoding="utf-8")

    lock_conn, _ = _make_data_job_db_doubles([{"fetchone": (1,)}, {"fetchone": (1,)}])
    conn, executed = _make_data_job_db_doubles(
        [
            {"rowcount": 1},
            {"rowcount": 1, "fetchone": {"consecutive_failures": 0}},
            {"rowcount": 1},
        ]
    )

    with caplog.at_level(logging.WARNING, logger="src.dalton.data_jobs.scheduler"):
        committed, cf = await finalize_task_run(
            conn,
            lock_conn=lock_conn,
            docker_client=None,
            claimed=claimed,
            container_id=None,
            outcome=ContainerInspectionOutcome(
                container_id="cid-empty",
                exit_code=0,
                oom_killed=False,
                running=False,
                log_tail="ok",
            ),
            evaluation=TaskEvaluationResult(ok=True, status="succeeded"),
            path_map=path_map,
        )

    assert committed is True
    assert cf == 0
    assert executed[0][1]["data_gaps"] is None
    assert not [r for r in caplog.records if "data_gaps.json" in r.getMessage()]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_content",
    [
        "{not-valid-json",
        '{"item": "韩国信用余额", "reason": "接口超时"}',
        '[{"item": "缺少原因"}]',
    ],
)
async def test_data_job_finalize_warns_and_succeeds_on_malformed_data_gaps_json(
    tmp_path: Any,
    caplog: pytest.LogCaptureFixture,
    bad_content: str,
) -> None:
    import logging

    from src.dalton.data_jobs.container_runner import (
        ContainerInspectionOutcome,
        build_path_map,
    )
    from src.dalton.data_jobs.evaluators import TaskEvaluationResult
    from src.dalton.data_jobs.scheduler import finalize_task_run

    path_map = build_path_map(
        host_var_dir=tmp_path / "host_var",
        backend_var_dir=tmp_path / "backend_var",
    )
    claimed = _claimed_data_task("run-gaps-bad")
    art_dir = path_map.backend_run_artifacts_dir(claimed.run_id)
    art_dir.mkdir(parents=True, exist_ok=True)
    (art_dir / "data_gaps.json").write_text(bad_content, encoding="utf-8")

    lock_conn, _ = _make_data_job_db_doubles([{"fetchone": (1,)}, {"fetchone": (1,)}])
    conn, executed = _make_data_job_db_doubles(
        [
            {"rowcount": 1},
            {"rowcount": 1, "fetchone": {"consecutive_failures": 0}},
            {"rowcount": 1},
        ]
    )

    with caplog.at_level(logging.WARNING, logger="src.dalton.data_jobs.scheduler"):
        committed, cf = await finalize_task_run(
            conn,
            lock_conn=lock_conn,
            docker_client=None,
            claimed=claimed,
            container_id=None,
            outcome=ContainerInspectionOutcome(
                container_id="cid-bad",
                exit_code=0,
                oom_killed=False,
                running=False,
                log_tail="ok",
            ),
            evaluation=TaskEvaluationResult(ok=True, status="succeeded"),
            path_map=path_map,
        )

    assert committed is True
    assert cf == 0
    assert executed[0][1]["terminal_status"] == "succeeded"
    assert executed[0][1]["data_gaps"] is None
    assert any(
        r.levelno == logging.WARNING and "data_gaps.json" in r.getMessage()
        for r in caplog.records
    )


@pytest.mark.asyncio
async def test_data_job_finalize_does_not_write_data_gaps_on_failed_run(
    tmp_path: Any,
) -> None:
    from src.dalton.data_jobs.container_runner import (
        ContainerInspectionOutcome,
        build_path_map,
    )
    from src.dalton.data_jobs.evaluators import TaskEvaluationResult
    from src.dalton.data_jobs.scheduler import finalize_task_run

    path_map = build_path_map(
        host_var_dir=tmp_path / "host_var",
        backend_var_dir=tmp_path / "backend_var",
    )
    claimed = _claimed_data_task("run-gaps-fail")
    art_dir = path_map.backend_run_artifacts_dir(claimed.run_id)
    art_dir.mkdir(parents=True, exist_ok=True)
    (art_dir / "data_gaps.json").write_text(
        json.dumps([{"item": "韩国信用余额", "reason": "接口超时"}], ensure_ascii=False),
        encoding="utf-8",
    )

    lock_conn, _ = _make_data_job_db_doubles([{"fetchone": (1,)}, {"fetchone": (1,)}])
    conn, executed = _make_data_job_db_doubles(
        [
            {"rowcount": 1},  # UPDATE dalton_data_task_runs -> failed
            {"rowcount": 1, "fetchone": {"consecutive_failures": 1}},  # UPDATE defs
            {"rowcount": 1},  # UPDATE slot -> idle
        ]
    )

    committed, cf = await finalize_task_run(
        conn,
        lock_conn=lock_conn,
        docker_client=None,
        claimed=claimed,
        container_id=None,
        outcome=ContainerInspectionOutcome(
            container_id="cid-fail",
            exit_code=1,
            oom_killed=False,
            running=False,
            log_tail="boom",
        ),
        evaluation=TaskEvaluationResult(
            ok=False,
            status="failed",
            failure_reason="exit_code_1",
            warnings=["aux.northbound:timeout"],
        ),
        path_map=path_map,
    )

    assert committed is True
    assert cf == 1
    assert executed[0][1]["terminal_status"] == "failed"
    assert executed[0][1]["data_gaps"] is None


@pytest.mark.asyncio
async def test_settlement_merges_preflight_degraded_sources_regardless_of_automation_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Settlement looks up preflight degraded_sources by execution_id even if the task was renamed."""
    from src.dalton.database import automation_recycle
    from src.dalton.notify import dispatch as notify_dispatch
    from src.server.services import automation_settlement as settle_mod
    from src.server.services.automation_outcomes import Outcome

    db_state = _AutospecSettlePreflightDB(
        preflight_signals=[{"degraded_sources": ["  sec ", "sec", "fmp"]}],
        data_gaps=None,
    )
    conn = db_state.make_connection()
    settled_row = {
        "conversation_thread_id": _THREAD,
        "conversation_response_id": _RUN,
        "settled_from": "running",
        "previous_failure_reason": None,
        "previous_delivery_result": None,
        "delivery": None,
    }

    async def _fake_settle_execution(
        execution_id: str, *, in_transaction: Any = None, **kwargs: Any
    ) -> dict[str, Any]:
        if in_transaction is not None:
            await in_transaction(conn, settled_row)
        return settled_row

    monkeypatch.setattr(
        settle_mod.exec_db,
        "settle_execution",
        create_autospec(settle_mod.exec_db.settle_execution, side_effect=_fake_settle_execution),
    )
    monkeypatch.setattr(
        automation_recycle,
        "automation_is_soft_deleted",
        create_autospec(automation_recycle.automation_is_soft_deleted, return_value=False),
    )
    monkeypatch.setattr(
        notify_dispatch,
        "on_automation_settled",
        create_autospec(notify_dispatch.on_automation_settled, return_value=False),
    )
    monkeypatch.setattr(
        settle_mod.WebhookClient,
        "fire_event",
        create_autospec(settle_mod.WebhookClient.fire_event, return_value=None),
    )

    renamed_automation = {
        "automation_id": _AUTOMATION,
        "user_id": _USER,
        "workspace_id": _WORKSPACE,
        "name": "每周研究跟踪",
        "trigger_type": "cron",
    }

    ok = await settle_mod.settle(
        renamed_automation,
        _EXECUTION,
        Outcome.COMPLETED,
        thread_id=_THREAD,
        run_id=_RUN,
        workspace_id=_WORKSPACE,
    )
    assert ok is True
    assert db_state.preflight_queries == 1
    assert db_state.gap_updates == 1
    assert db_state.data_gaps == [
        {"item": "sec", "reason": "数据源降级", "source": "preflight"},
        {"item": "fmp", "reason": "数据源降级", "source": "preflight"},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_content",
    [
        "{not-valid-json",
        f'[{{"item": "韩国信用余额", "reason": "接口超时", "n": {"9" * 5000}}}]',
    ],
)
async def test_data_job_finalize_keeps_evaluator_warnings_on_bad_json_or_oversized_int(
    tmp_path: Any,
    caplog: pytest.LogCaptureFixture,
    bad_content: str,
) -> None:
    import logging

    from src.dalton.data_jobs.container_runner import (
        ContainerInspectionOutcome,
        build_path_map,
    )
    from src.dalton.data_jobs.evaluators import TaskEvaluationResult
    from src.dalton.data_jobs.scheduler import finalize_task_run

    path_map = build_path_map(
        host_var_dir=tmp_path / "host_var",
        backend_var_dir=tmp_path / "backend_var",
    )
    claimed = _claimed_data_task("run-gaps-bad-with-warnings")
    art_dir = path_map.backend_run_artifacts_dir(claimed.run_id)
    art_dir.mkdir(parents=True, exist_ok=True)
    (art_dir / "data_gaps.json").write_text(bad_content, encoding="utf-8")

    lock_conn, _ = _make_data_job_db_doubles([{"fetchone": (1,)}, {"fetchone": (1,)}])
    conn, executed = _make_data_job_db_doubles(
        [
            {"rowcount": 1},
            {"rowcount": 1, "fetchone": {"consecutive_failures": 0}},
            {"rowcount": 1},
        ]
    )

    with caplog.at_level(logging.WARNING, logger="src.dalton.data_jobs.scheduler"):
        committed, cf = await finalize_task_run(
            conn,
            lock_conn=lock_conn,
            docker_client=None,
            claimed=claimed,
            container_id=None,
            outcome=ContainerInspectionOutcome(
                container_id="cid-bad-warn",
                exit_code=0,
                oom_killed=False,
                running=False,
                log_tail="ok",
            ),
            evaluation=TaskEvaluationResult(
                ok=True,
                status="succeeded",
                warnings=["aux.northbound:timeout"],
            ),
            path_map=path_map,
        )

    assert committed is True
    assert cf == 0
    assert executed[0][1]["terminal_status"] == "succeeded"
    assert json.loads(executed[0][1]["data_gaps"]) == [
        {"item": "aux.northbound", "reason": "timeout", "source": "evaluator"},
    ]
    assert any(
        r.levelno == logging.WARNING and "data_gaps.json" in r.getMessage()
        for r in caplog.records
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid_str_json",
    [
        '[{"item": "韩国信用余额", "reason": "接口\\u0000超时"}]',
        '[{"item": "韩国信用余额", "reason": "孤立代理\\ud800字符"}]',
    ],
)
async def test_data_job_finalize_rejects_nul_and_lone_surrogate_and_succeeds(
    tmp_path: Any,
    caplog: pytest.LogCaptureFixture,
    invalid_str_json: str,
) -> None:
    import logging

    from src.dalton.data_jobs.container_runner import (
        ContainerInspectionOutcome,
        build_path_map,
    )
    from src.dalton.data_jobs.evaluators import TaskEvaluationResult
    from src.dalton.data_jobs.scheduler import finalize_task_run

    path_map = build_path_map(
        host_var_dir=tmp_path / "host_var",
        backend_var_dir=tmp_path / "backend_var",
    )
    claimed = _claimed_data_task("run-gaps-nul")
    art_dir = path_map.backend_run_artifacts_dir(claimed.run_id)
    art_dir.mkdir(parents=True, exist_ok=True)
    (art_dir / "data_gaps.json").write_text(invalid_str_json, encoding="utf-8")

    lock_conn, _ = _make_data_job_db_doubles([{"fetchone": (1,)}, {"fetchone": (1,)}])
    conn, executed = _make_data_job_db_doubles(
        [
            {"rowcount": 1},
            {"rowcount": 1, "fetchone": {"consecutive_failures": 0}},
            {"rowcount": 1},
        ]
    )

    with caplog.at_level(logging.WARNING, logger="src.dalton.data_jobs.scheduler"):
        committed, cf = await finalize_task_run(
            conn,
            lock_conn=lock_conn,
            docker_client=None,
            claimed=claimed,
            container_id=None,
            outcome=ContainerInspectionOutcome(
                container_id="cid-nul",
                exit_code=0,
                oom_killed=False,
                running=False,
                log_tail="ok",
            ),
            evaluation=TaskEvaluationResult(
                ok=True,
                status="succeeded",
                warnings=["aux.northbound:timeout"],
            ),
            path_map=path_map,
        )

    assert committed is True
    assert cf == 0
    assert executed[0][1]["terminal_status"] == "succeeded"
    assert json.loads(executed[0][1]["data_gaps"]) == [
        {"item": "aux.northbound", "reason": "timeout", "source": "evaluator"},
    ]
    assert any(
        r.levelno == logging.WARNING and "data_gaps.json" in r.getMessage()
        for r in caplog.records
    )


@pytest.mark.asyncio
async def test_data_job_finalize_redacts_secrets_in_data_gaps_json(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton.data_jobs.container_runner import (
        ContainerInspectionOutcome,
        build_path_map,
        write_run_secrets_dir,
    )
    from src.dalton.data_jobs.evaluators import TaskEvaluationResult
    from src.dalton.data_jobs.scheduler import finalize_task_run

    vault_secret = "fmp-live-secret-987654"
    dir_secret = "bbg-dir-secret-246810"
    managed_token = "dalton-managed-tok-xyz987"
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", managed_token)

    path_map = build_path_map(
        host_var_dir=tmp_path / "host_var",
        backend_var_dir=tmp_path / "backend_var",
    )
    claimed = _claimed_data_task("run-gaps-redact")
    claimed.resolved_secrets = {"FMP_API_KEY": vault_secret}
    write_run_secrets_dir(claimed.run_id, {"BBG_SECRET": dir_secret}, path_map=path_map)

    art_dir = path_map.backend_run_artifacts_dir(claimed.run_id)
    art_dir.mkdir(parents=True, exist_ok=True)
    (art_dir / "data_gaps.json").write_text(
        json.dumps(
            [
                {
                    "item": f"行情接口 {dir_secret}",
                    "reason": f"401 apikey={vault_secret} token={managed_token}",
                    "source": f"src-{vault_secret}",
                }
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    lock_conn, _ = _make_data_job_db_doubles([{"fetchone": (1,)}, {"fetchone": (1,)}])
    conn, executed = _make_data_job_db_doubles(
        [
            {"rowcount": 1},
            {"rowcount": 1, "fetchone": {"consecutive_failures": 0}},
            {"rowcount": 1},
        ]
    )

    committed, cf = await finalize_task_run(
        conn,
        lock_conn=lock_conn,
        docker_client=None,
        claimed=claimed,
        container_id=None,
        outcome=ContainerInspectionOutcome(
            container_id="cid-redact",
            exit_code=0,
            oom_killed=False,
            running=False,
            log_tail="ok",
        ),
        evaluation=TaskEvaluationResult(ok=True, status="succeeded"),
        path_map=path_map,
    )

    assert committed is True
    assert cf == 0
    persisted_raw = executed[0][1]["data_gaps"]
    assert vault_secret not in persisted_raw
    assert dir_secret not in persisted_raw
    assert managed_token not in persisted_raw
    assert json.loads(persisted_raw) == [
        {
            "item": "行情接口 [REDACTED]",
            "reason": "401 apikey=[REDACTED] token=[REDACTED]",
            "source": "src-[REDACTED]",
        }
    ]


@pytest.mark.asyncio
async def test_data_job_finalize_redacts_secret_crossing_truncation_boundary(
    tmp_path: Any,
) -> None:
    from src.dalton.data_jobs.container_runner import (
        ContainerInspectionOutcome,
        build_path_map,
    )
    from src.dalton.data_jobs.evaluators import TaskEvaluationResult
    from src.dalton.data_jobs.scheduler import finalize_task_run

    secret = "fmp-boundary-secret-123456"
    prefix = "x" * (MAX_DATA_GAP_FIELD_CHARS - 10)
    path_map = build_path_map(
        host_var_dir=tmp_path / "host_var",
        backend_var_dir=tmp_path / "backend_var",
    )
    claimed = _claimed_data_task("run-gaps-boundary-redact")
    art_dir = path_map.backend_run_artifacts_dir(claimed.run_id)
    art_dir.mkdir(parents=True, exist_ok=True)
    (art_dir / "data_gaps.json").write_text(
        json.dumps(
            [{"item": "韩国信用余额", "reason": f"{prefix}{secret} trailing"}],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    lock_conn, _ = _make_data_job_db_doubles([{"fetchone": (1,)}, {"fetchone": (1,)}])
    conn, executed = _make_data_job_db_doubles(
        [
            {"rowcount": 1},
            {"rowcount": 1, "fetchone": {"consecutive_failures": 0}},
            {"rowcount": 1},
        ]
    )

    committed, cf = await finalize_task_run(
        conn,
        lock_conn=lock_conn,
        docker_client=None,
        claimed=claimed,
        container_id=None,
        outcome=ContainerInspectionOutcome(
            container_id="cid-boundary",
            exit_code=0,
            oom_killed=False,
            running=False,
            log_tail="ok",
        ),
        evaluation=TaskEvaluationResult(ok=True, status="succeeded"),
        path_map=path_map,
        secret_values=(secret,),
    )

    assert committed is True
    assert cf == 0
    persisted_raw = executed[0][1]["data_gaps"]
    assert secret not in persisted_raw
    assert secret[:10] not in persisted_raw
    entries = json.loads(persisted_raw)
    assert entries == [{"item": "韩国信用余额", "reason": f"{prefix}[REDACTED]"}]


@pytest.mark.asyncio
async def test_data_job_finalize_handles_deeply_nested_json_without_recursion_error(
    tmp_path: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    from src.dalton.data_jobs.container_runner import (
        ContainerInspectionOutcome,
        build_path_map,
    )
    from src.dalton.data_jobs.evaluators import TaskEvaluationResult
    from src.dalton.data_jobs.scheduler import (
        _has_invalid_utf8_or_nul,
        finalize_task_run,
    )

    # Direct iterative traversal check on a 2000-level nested list (clean & with NUL).
    clean_deep: Any = "ok"
    nul_deep: Any = "bad\x00leaf"
    for _ in range(2000):
        clean_deep = [clean_deep]
        nul_deep = [nul_deep]
    assert _has_invalid_utf8_or_nul(clean_deep) is False
    assert _has_invalid_utf8_or_nul(nul_deep) is True

    path_map = build_path_map(
        host_var_dir=tmp_path / "host_var",
        backend_var_dir=tmp_path / "backend_var",
    )
    claimed = _claimed_data_task("run-gaps-deep")
    art_dir = path_map.backend_run_artifacts_dir(claimed.run_id)
    art_dir.mkdir(parents=True, exist_ok=True)
    (art_dir / "data_gaps.json").write_text("[" * 2000 + "]" * 2000, encoding="utf-8")

    lock_conn, _ = _make_data_job_db_doubles([{"fetchone": (1,)}, {"fetchone": (1,)}])
    conn, executed = _make_data_job_db_doubles(
        [
            {"rowcount": 1},
            {"rowcount": 1, "fetchone": {"consecutive_failures": 0}},
            {"rowcount": 1},
        ]
    )

    with caplog.at_level(logging.WARNING, logger="src.dalton.data_jobs.scheduler"):
        committed, cf = await finalize_task_run(
            conn,
            lock_conn=lock_conn,
            docker_client=None,
            claimed=claimed,
            container_id=None,
            outcome=ContainerInspectionOutcome(
                container_id="cid-deep",
                exit_code=0,
                oom_killed=False,
                running=False,
                log_tail="ok",
            ),
            evaluation=TaskEvaluationResult(
                ok=True,
                status="succeeded",
                warnings=["aux.northbound:timeout"],
            ),
            path_map=path_map,
        )

    assert committed is True
    assert cf == 0
    assert executed[0][1]["terminal_status"] == "succeeded"
    assert json.loads(executed[0][1]["data_gaps"]) == [
        {"item": "aux.northbound", "reason": "timeout", "source": "evaluator"},
    ]
    assert any(
        r.levelno == logging.WARNING and "data_gaps.json" in r.getMessage()
        for r in caplog.records
    )
