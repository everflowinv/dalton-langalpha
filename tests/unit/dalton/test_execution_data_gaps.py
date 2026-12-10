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
