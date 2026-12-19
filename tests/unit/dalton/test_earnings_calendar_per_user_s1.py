"""Step 1 unit tests: per-user earnings calendar adapters, sync gate, binding guard, and scheduling.

All test doubles are constructed with ``create_autospec`` against real classes and functions.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
import json
from typing import Any
from unittest.mock import create_autospec
from urllib.parse import quote
from uuid import UUID

import httpx
import psycopg
import pytest

from src.dalton import report_skills as report_skills_mod
from src.dalton import settings as dalton_settings
from src.dalton.autonomy import schedule as sched_mod
from src.dalton.capabilities import CapabilityId
from src.dalton.database import automation_recycle as recycle_db
from src.dalton.database import company_automations as comp_auto_db
from src.dalton.database import user_integrations as integrations_db
from src.dalton.database.user_integrations import IntegrationRow, IntegrationStatus
from src.dalton.integrations import feishu_calendar as fcal
from src.dalton.integrations import google_calendar as gcal
from src.dalton.integrations import tracker_calendar as tc
from src.dalton.integrations.lock_guard import (
    AdvisoryLockHeldDuringExternalCallError,
    advisory_lock_http_guard,
    track_advisory_lock,
)
from src.dalton.integrations.constants import (
    FEISHU_CALENDAR_WRITE_SCOPES,
    FEISHU_SCOPE_CALENDAR_EVENT_READ,
    FEISHU_SCOPE_CALENDAR_RO,
    GOOGLE_SCOPE_CALENDAR_EVENTS,
    GOOGLE_SCOPE_CALENDAR_LIST_RO,
)
from src.dalton.notify import delivery_mutex as dm_mod
from src.dalton.services import automation_recycle as recycle_svc
from src.dalton.services import company_agent_writes as company_writes
from src.dalton.services import company_automations as comp_auto_svc
from src.dalton.services import personal_integration_guard as guard_mod
from src.dalton.services.personal_integration_guard import (
    PersonalSurfaceDeniedError,
    PersonalSurfaceVerificationResult,
)
from src.dalton.services.user_integrations_oauth import FreshAccessToken
from src.dalton.tools import calendar_tools as cal_tools_mod
from src.dalton.tools import director_tools as dir_tools_mod
from src.server.database import automation as auto_db
from src.server.dependencies.principal import Principal
from src.server.models.automation import AutomationCreate
from src.server.services.automations import lifecycle

USER_ID = "user-earn-1"
HOME_WS = "11111111-1111-4111-8111-111111111111"
OTHER_WS = "22222222-2222-4222-8222-222222222222"
AUTO_ID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
OTHER_AUTO_ID = "bbbbbbbb-cccc-4ddd-8eee-ffffffffffff"
EXEC_ID = "12345678-1234-4234-8234-1234567890ab"
RUN_ID = "87654321-4321-4321-8321-ba0987654321"
THREAD_ID = "99999999-9999-4999-8999-999999999999"


def _make_conn_row(
    *,
    provider: str = "google",
    user_id: str = USER_ID,
    write_authorized: bool = True,
    status: IntegrationStatus = IntegrationStatus.CONNECTED,
) -> IntegrationRow:
    now = datetime.now(UTC)
    if provider == "google":
        scopes = f"{GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS}"
    else:
        scopes = " ".join(
            [
                FEISHU_SCOPE_CALENDAR_RO,
                FEISHU_SCOPE_CALENDAR_EVENT_READ,
                *FEISHU_CALENDAR_WRITE_SCOPES,
            ]
        )
    return IntegrationRow(
        user_id=user_id,
        provider=provider,
        service="calendar",
        oauth_client_id=f"{provider}-client-1",
        provider_account_id=f"{provider}-acct-1",
        provider_union_id=None,
        provider_email="member@example.test",
        granted_scopes=scopes,
        auth_epoch=1,
        authorized_at=now,
        token_generation=1,
        status=status,
        refresh_inflight_gen=None,
        refresh_started_at=None,
        expires_at=now + timedelta(hours=1),
        last_refresh_at=now,
        needs_reauth_at=None,
        last_error_code=None,
        reauth_notified_at=None,
        preferences={"calendar_write_authorized": write_authorized},
        has_access_token=True,
        has_refresh_token=True,
        access_token="tok-secret",
        refresh_token="ref-secret",
        created_at=now,
        updated_at=now,
    )


def _make_fresh_token(conn: IntegrationRow) -> FreshAccessToken:
    return FreshAccessToken(
        access_token="fresh-token",
        provider=conn.provider,
        service="calendar",
        provider_account_id=conn.provider_account_id,
        auth_epoch=conn.auth_epoch,
        token_generation=conn.token_generation,
        oauth_client_id=conn.oauth_client_id,
        granted_scopes=conn.granted_scopes,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        preferences=dict(conn.preferences or {}),
    )


def _make_private_surface() -> PersonalSurfaceVerificationResult:
    return PersonalSurfaceVerificationResult(
        caller_user_id=USER_ID,
        thread_id=THREAD_ID,
        workspace_id=HOME_WS,
        response_id=RUN_ID,
        turn_index=0,
        platform="web",
        chat_type="private",
        is_dm_channel=False,
        is_first_touch=False,
        first_touch_notice=None,
    )


def _make_autospec_db_conn(
    *,
    automations: dict[str, dict[str, Any]] | None = None,
    executions: dict[str, dict[str, Any]] | None = None,
) -> Any:
    """Build an autospecced ``psycopg.AsyncConnection`` + ``psycopg.AsyncCursor`` pair."""
    auto_map = automations or {}
    exec_map = executions or {}
    next_row: list[dict[str, Any] | None] = [None]

    cur = create_autospec(psycopg.AsyncCursor, instance=True)
    cur.__aenter__.return_value = cur
    cur.__aexit__.return_value = False

    async def _exec_sql(sql: str, params: tuple[Any, ...] = ()) -> None:
        norm = " ".join(str(sql).split()).upper()
        if "FROM AUTOMATION_EXECUTIONS" in norm and "AND AUTOMATION_ID" not in norm:
            row = exec_map.get(str(params[0]).lower())
            next_row[0] = {"automation_id": row["automation_id"]} if row else None
        elif "FROM AUTOMATIONS" in norm:
            row = auto_map.get(str(params[0]).lower())
            next_row[0] = dict(row) if row else None
        elif "FROM AUTOMATION_EXECUTIONS" in norm and "AND AUTOMATION_ID" in norm:
            row = exec_map.get(str(params[0]).lower())
            if row and str(row["automation_id"]).lower() == str(params[1]).lower():
                next_row[0] = dict(row)
            else:
                next_row[0] = None
        else:
            next_row[0] = None

    cur.execute.side_effect = _exec_sql
    cur.fetchone.side_effect = lambda: next_row[0]

    conn = create_autospec(psycopg.AsyncConnection, instance=True)

    @asynccontextmanager
    async def _tx_cm() -> Any:
        yield conn

    conn.transaction.side_effect = _tx_cm
    conn.cursor.side_effect = lambda **_kw: cur
    return conn


def _patch_exec_db(
    monkeypatch: pytest.MonkeyPatch,
    *,
    automations: dict[str, dict[str, Any]],
    executions: dict[str, dict[str, Any]],
    real_get_db: Any = None,
) -> None:
    conn = _make_autospec_db_conn(automations=automations, executions=executions)
    target_fn = real_get_db or tc.get_db_connection

    @asynccontextmanager
    async def _conn_cm(_conn: Any = None) -> Any:
        yield conn

    monkeypatch.setattr(
        tc,
        "get_db_connection",
        create_autospec(target_fn, side_effect=_conn_cm),
    )


def _bound_automation_row(
    *,
    provider: str = "google",
    calendar_id: str = "cal-owned-g",
    tickers: list[str] | None = None,
    scope: str = "personal",
    automation_id: str = AUTO_ID,
    user_id: str = USER_ID,
    workspace_id: str = HOME_WS,
    name: str = tc.EARNINGS_CALENDAR_AUTOMATION_NAME,
) -> dict[str, Any]:
    return {
        "automation_id": automation_id,
        "user_id": user_id,
        "workspace_id": workspace_id,
        "name": name,
        "description": "个人财报日历自动同步",
        "trigger_type": "cron",
        "cron_expression": "0 7 * * 6",
        "timezone": "Asia/Shanghai",
        "instruction": tc.EARNINGS_CALENDAR_FIXED_INSTRUCTION,
        "scope": scope,
        "status": "active",
        "metadata": {
            "dalton_managed": True,
            "earnings_calendar": {
                "provider": provider,
                "calendar_id": calendar_id,
                "tickers": list(tickers) if tickers is not None else ["AAPL"],
            },
        },
        "delivery_config": {},
        "trigger_config": {},
        "notify_enabled": False,
        "notify_routes": [],
        "thread_strategy": "new",
        "max_failures": 3,
        "config_version": 2,
        "active_version": 2,
    }


def _running_execution_row(
    *,
    status: str = "running",
    automation_id: str = AUTO_ID,
) -> dict[str, Any]:
    return {
        "automation_execution_id": EXEC_ID,
        "automation_id": automation_id,
        "status": status,
        "conversation_thread_id": THREAD_ID,
        "conversation_response_id": RUN_ID,
    }


def _tool_payload(cmd: Any) -> dict[str, Any]:
    return json.loads(cmd.update["messages"][0].content)


# ---------------------------------------------------------------------------
# 1. Owner-only calendar listing & non-owner refusal (Google + Feishu)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_google_and_feishu_adapters_only_list_owner_calendars() -> None:
    g_cli = create_autospec(gcal.GoogleCalendarMCPClient, instance=True)
    g_cli.list_calendars.return_value = [
        {"provider": "google", "calendar_id": "g-own", "summary": "My Earnings", "access_role": "owner"},
        {"provider": "google", "calendar_id": "g-writer", "summary": "Shared Team", "access_role": "writer"},
        {"provider": "google", "calendar_id": "g-reader", "summary": "Holiday", "access_role": "reader"},
        {"provider": "google", "calendar_id": "g-fb", "summary": "Busy", "access_role": "freeBusyReader"},
    ]
    g_owned = await gcal.list_google_owner_calendars(g_cli, access_token="tok")
    assert [c["calendar_id"] for c in g_owned] == ["g-own"]
    assert await gcal.verify_google_calendar_owner(g_cli, access_token="tok", calendar_id="g-own") is not None
    assert await gcal.verify_google_calendar_owner(g_cli, access_token="tok", calendar_id="g-writer") is None

    f_cli = create_autospec(fcal.FeishuCalendarClient, instance=True)
    f_cli.list_calendars.return_value = [
        {"provider": "feishu", "calendar_id": "f-own", "summary": "我的财报", "role": "owner"},
        {"provider": "feishu", "calendar_id": "f-writer", "summary": "团队日历", "role": "writer"},
        {"provider": "feishu", "calendar_id": "f-reader", "summary": "订阅", "role": "reader"},
        {"provider": "feishu", "calendar_id": "f-unknown", "summary": "未知", "role": "unknown"},
    ]
    f_owned = await fcal.list_feishu_owner_calendars(f_cli, access_token="tok")
    assert [c["calendar_id"] for c in f_owned] == ["f-own"]
    assert await fcal.verify_feishu_calendar_owner(f_cli, access_token="tok", calendar_id="f-own") is not None
    assert await fcal.verify_feishu_calendar_owner(f_cli, access_token="tok", calendar_id="f-writer") is None
    assert fcal.FEISHU_EARNINGS_REQUIRED_SCOPES
    assert fcal.build_feishu_earnings_idempotency_key(
        automation_id=AUTO_ID,
        calendar_id="f-own",
        ticker="AAPL",
        day_str="2027-01-28",
        timing="AMC",
    ).startswith("dearn-")


@pytest.mark.asyncio
async def test_dalton_calendar_list_calendars_owner_only_filters_both_providers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    g_conn = _make_conn_row(provider="google", write_authorized=True)
    f_conn = _make_conn_row(provider="feishu", write_authorized=False)
    monkeypatch.setattr(
        cal_tools_mod,
        "effective_capabilities",
        create_autospec(
            cal_tools_mod.effective_capabilities,
            return_value=frozenset({CapabilityId.GOOGLE_CALENDAR, CapabilityId.FEISHU_CALENDAR}),
        ),
    )
    monkeypatch.setattr(
        cal_tools_mod,
        "is_langsmith_tracing_active",
        create_autospec(cal_tools_mod.is_langsmith_tracing_active, return_value=False),
    )
    monkeypatch.setattr(
        integrations_db,
        "list_user_connections",
        create_autospec(integrations_db.list_user_connections, return_value=[g_conn, f_conn]),
    )
    monkeypatch.setattr(
        cal_tools_mod,
        "verify_personal_integration_surface",
        create_autospec(
            guard_mod.verify_personal_integration_surface,
            return_value=_make_private_surface(),
        ),
    )
    monkeypatch.setattr(
        cal_tools_mod,
        "claim_first_touch_notice_if_needed",
        create_autospec(guard_mod.claim_first_touch_notice_if_needed, return_value=None),
    )
    monkeypatch.setattr(
        cal_tools_mod,
        "ensure_fresh_access_token",
        create_autospec(
            cal_tools_mod.ensure_fresh_access_token,
            side_effect=lambda _u, prov, _s, **_kw: _make_fresh_token(
                g_conn if prov == "google" else f_conn
            ),
        ),
    )

    g_cli = create_autospec(gcal.GoogleCalendarMCPClient, instance=True)
    g_cli.list_calendars.return_value = [
        {"provider": "google", "calendar_id": "g-own", "summary": "Mine", "access_role": "owner"},
        {"provider": "google", "calendar_id": "g-wr", "summary": "Shared", "access_role": "writer"},
    ]
    f_cli = create_autospec(fcal.FeishuCalendarClient, instance=True)
    f_cli.list_calendars.return_value = [
        {"provider": "feishu", "calendar_id": "f-own", "summary": "我的", "role": "owner"},
        {"provider": "feishu", "calendar_id": "f-rd", "summary": "只读", "role": "reader"},
    ]

    cal_tool = cal_tools_mod.create_calendar_tools(google_client=g_cli, feishu_client=f_cli)[0]
    cfg = {"configurable": {"user_id": USER_ID, "workspace_id": HOME_WS, "thread_id": THREAD_ID}}

    res_owner = _tool_payload(
        await cal_tool.ainvoke(
            {
                "name": "dalton_calendar",
                "type": "tool_call",
                "id": "tc-owner",
                "args": {"action": "list_calendars", "owner_only": True},
            },
            config=cfg,
        )
    )
    assert res_owner["ok"] is True
    assert res_owner["owner_only"] is True
    assert [c["calendar_id"] for c in res_owner["calendars"]] == ["g-own", "f-own"]
    assert res_owner["write_authorized_by_provider"] == {"google": True, "feishu": False}

    # Ordinary list_calendars (owner_only=False) keeps all calendars
    res_all = _tool_payload(
        await cal_tool.ainvoke(
            {
                "name": "dalton_calendar",
                "type": "tool_call",
                "id": "tc-all",
                "args": {"action": "list_calendars"},
            },
            config=cfg,
        )
    )
    assert [c["calendar_id"] for c in res_all["calendars"]] == ["g-own", "g-wr", "f-own", "f-rd"]


# ---------------------------------------------------------------------------
# 2. execute_earnings_calendar_sync: non-owner refusal, plan binding mismatch,
#    capabilities off, automation_id isolation, no legacy authorize call
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_execute_earnings_calendar_sync_refuses_non_owner_and_does_not_call_legacy_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auto_row = _bound_automation_row(provider="google", calendar_id="g-writer-cal")
    _patch_exec_db(
        monkeypatch,
        automations={AUTO_ID.lower(): auto_row},
        executions={EXEC_ID.lower(): _running_execution_row()},
    )
    monkeypatch.setattr(tc, "has_capability", create_autospec(tc.has_capability, return_value=True))
    monkeypatch.setattr(
        tc,
        "automation_writes_tracker_calendar",
        create_autospec(tc.automation_writes_tracker_calendar, return_value=True),
    )
    legacy_auth = create_autospec(
        tc.authorize_tracker_calendar_execution,
        side_effect=AssertionError("must never call legacy authorize_tracker_calendar_execution"),
    )
    monkeypatch.setattr(tc, "authorize_tracker_calendar_execution", legacy_auth)

    conn_row = _make_conn_row(provider="google", write_authorized=True)
    monkeypatch.setattr(
        integrations_db,
        "get_connection",
        create_autospec(integrations_db.get_connection, return_value=conn_row),
    )
    monkeypatch.setattr(
        tc,
        "ensure_fresh_access_token",
        create_autospec(tc.ensure_fresh_access_token, return_value=_make_fresh_token(conn_row)),
    )

    g_cli = create_autospec(gcal.GoogleCalendarMCPClient, instance=True)
    g_cli.list_calendars.return_value = [
        {"provider": "google", "calendar_id": "g-writer-cal", "access_role": "writer"},
    ]

    res = await tc.execute_earnings_calendar_sync(
        user_id=USER_ID,
        workspace_id=HOME_WS,
        thread_id=THREAD_ID,
        run_id=RUN_ID,
        automation_id=AUTO_ID,
        execution_id=EXEC_ID,
        plan={
            "binding": {"provider": "google", "calendar_id": "g-writer-cal"},
            "upserts": [
                {"action": "add", "ticker": "AAPL", "name": "Apple", "date": "2027-01-28", "timing": "AMC"}
            ],
        },
        google_client=g_cli,
    )
    assert res["ok"] is False
    assert res["error"] == "calendar_not_owned"
    g_cli.call_rest.assert_not_awaited()
    g_cli.call_mcp_tool.assert_not_awaited()
    legacy_auth.assert_not_awaited()


@pytest.mark.asyncio
async def test_execute_earnings_calendar_sync_refuses_plan_binding_mismatch_and_forbidden_params(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auto_row = _bound_automation_row(provider="feishu", calendar_id="f-new-cal")
    _patch_exec_db(
        monkeypatch,
        automations={AUTO_ID.lower(): auto_row},
        executions={EXEC_ID.lower(): _running_execution_row()},
    )
    monkeypatch.setattr(tc, "has_capability", create_autospec(tc.has_capability, return_value=True))
    monkeypatch.setattr(
        tc,
        "automation_writes_tracker_calendar",
        create_autospec(tc.automation_writes_tracker_calendar, return_value=True),
    )
    verify_spy = create_autospec(tc.verify_user_calendar_binding_target)
    monkeypatch.setattr(tc, "verify_user_calendar_binding_target", verify_spy)

    res_mismatch = await tc.execute_earnings_calendar_sync(
        user_id=USER_ID,
        workspace_id=HOME_WS,
        thread_id=THREAD_ID,
        run_id=RUN_ID,
        automation_id=AUTO_ID,
        execution_id=EXEC_ID,
        plan={
            "binding": {"provider": "google", "calendar_id": "g-old-cal"},
            "upserts": [],
        },
    )
    assert res_mismatch["ok"] is False
    assert res_mismatch["error"] == "plan_binding_mismatch"
    verify_spy.assert_not_awaited()

    res_att = await tc.execute_earnings_calendar_sync(
        user_id=USER_ID,
        workspace_id=HOME_WS,
        thread_id=THREAD_ID,
        run_id=RUN_ID,
        automation_id=AUTO_ID,
        execution_id=EXEC_ID,
        plan={
            "binding": {"provider": "feishu", "calendar_id": "f-new-cal"},
            "upserts": [
                {
                    "action": "add",
                    "ticker": "AAPL",
                    "name": "Apple",
                    "date": "2027-01-28",
                    "timing": "AMC",
                    "attendees": ["victim@example.test"],
                }
            ],
        },
    )
    assert res_att["ok"] is False
    assert res_att["error"] == "forbidden_calendar_parameter"
    verify_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_execute_earnings_calendar_sync_feishu_sync_isolates_automation_id_and_reuses_dedup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auto_row = _bound_automation_row(provider="feishu", calendar_id="f-own-cal")
    _patch_exec_db(
        monkeypatch,
        automations={AUTO_ID.lower(): auto_row},
        executions={EXEC_ID.lower(): _running_execution_row()},
    )
    monkeypatch.setattr(tc, "has_capability", create_autospec(tc.has_capability, return_value=True))
    monkeypatch.setattr(
        tc,
        "automation_writes_tracker_calendar",
        create_autospec(tc.automation_writes_tracker_calendar, return_value=True),
    )
    conn_row = _make_conn_row(provider="feishu", write_authorized=True)
    monkeypatch.setattr(
        integrations_db,
        "get_connection",
        create_autospec(integrations_db.get_connection, return_value=conn_row),
    )
    monkeypatch.setattr(
        tc,
        "ensure_fresh_access_token",
        create_autospec(tc.ensure_fresh_access_token, return_value=_make_fresh_token(conn_row)),
    )

    f_cli = create_autospec(fcal.FeishuCalendarClient, instance=True)
    f_cli.list_calendars.return_value = [
        {"provider": "feishu", "calendar_id": "f-own-cal", "role": "owner"},
    ]
    f_cli.list_events_page.side_effect = [
        {
            "items": [
                {
                    "event_id": "evt-existing-aapl",
                    "summary": "Apple (AAPL) Earnings — Q1 [AMC]",
                    "description": f"https://ir.apple.com\n{tc.earnings_calendar_marker_for(AUTO_ID)}",
                    "start": {"dateTime": "2027-01-28T16:00:00-05:00", "timeZone": "America/New_York"},
                    "end": {"dateTime": "2027-01-28T16:30:00-05:00", "timeZone": "America/New_York"},
                }
            ],
            "has_more": False,
            "page_token": None,
        },
        {
            "items": [
                {
                    "event_id": "evt-other-auto-msft",
                    "summary": "Microsoft (MSFT) Earnings — Q2 [BMO]",
                    "description": tc.earnings_calendar_marker_for(OTHER_AUTO_ID),
                    "start": {"dateTime": "2027-01-29T08:00:00-05:00", "timeZone": "America/New_York"},
                    "end": {"dateTime": "2027-01-29T08:30:00-05:00", "timeZone": "America/New_York"},
                }
            ],
            "has_more": False,
            "page_token": None,
        },
    ]
    f_cli.create_event.return_value = {"event_id": "evt-new-msft", "summary": "Microsoft (MSFT) Earnings — Q2 [BMO]"}
    f_cli.get_event.return_value = {
        "event_id": "evt-foreign",
        "summary": "Apple (AAPL) Earnings — Q4 [AMC]",
        "description": tc.earnings_calendar_marker_for(OTHER_AUTO_ID),
    }

    res = await tc.execute_earnings_calendar_sync(
        user_id=USER_ID,
        workspace_id=HOME_WS,
        thread_id=THREAD_ID,
        run_id=RUN_ID,
        automation_id=AUTO_ID,
        execution_id=EXEC_ID,
        plan={
            "binding": {"provider": "feishu", "calendar_id": "f-own-cal"},
            "scan_date": "2026-12-17",
            "upserts": [
                {"action": "add", "ticker": "AAPL", "name": "Apple", "date": "2027-01-28", "timing": "AMC", "quarter": "Q1"},
                {"action": "add", "ticker": "MSFT", "name": "Microsoft", "date": "2027-01-29", "timing": "BMO", "quarter": "Q2"},
            ],
            "deletes": ["evt-foreign"],
        },
        feishu_client=f_cli,
    )
    assert res["ok"] is False
    assert res["applied"][0] == {
        "ticker": "AAPL",
        "action": "add",
        "date": "2027-01-28",
        "timing": "AMC",
        "event_id": "evt-existing-aapl",
        "reused": True,
    }
    assert res["applied"][1]["event_id"] == "evt-new-msft"
    assert res["applied"][1]["reused"] is False
    f_cli.create_event.assert_awaited_once()
    call_kw = f_cli.create_event.await_args.kwargs
    assert call_kw["attendees"] is None
    assert call_kw["body"]["need_notification"] is False
    assert tc.earnings_calendar_marker_for(AUTO_ID) in call_kw["body"]["description"]
    f_cli.delete_event.assert_not_awaited()
    assert res["errors"][0]["code"] == "refused_not_owned_by_automation"


def _patch_google_mock_transport(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[httpx.Request], httpx.Response],
) -> None:
    real_client = httpx.AsyncClient
    client_factory = create_autospec(
        real_client,
        side_effect=lambda *args, **kwargs: real_client(
            *args, transport=httpx.MockTransport(handler), **kwargs
        ),
    )
    monkeypatch.setattr(gcal.httpx, "AsyncClient", client_factory)


@pytest.mark.asyncio
async def test_google_backfill_marker_updates_description_in_place(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cal_id = "g-own@group.calendar.google.com"
    expected_url = (
        f"https://www.googleapis.com/calendar/v3/calendars/{quote(cal_id, safe='')}"
        "/events/evt-legacy-1"
    )
    seen: list[tuple[str, str, dict[str, str], dict[str, Any] | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        seen.append((request.method, str(request.url).split("?")[0], dict(request.url.params), body))
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "id": "evt-legacy-1",
                    "summary": "Apple (AAPL) Earnings — Q1 [AMC]",
                    "description": "https://ir.apple.com\nScanned 2026-12-10",
                },
            )
        assert request.method == "PATCH"
        return httpx.Response(
            200,
            json={
                "id": "evt-legacy-1",
                "summary": "Apple (AAPL) Earnings — Q1 [AMC]",
                "description": body["description"],
            },
        )

    _patch_google_mock_transport(monkeypatch, handler)
    g_cli = gcal.GoogleCalendarMCPClient()
    res = await gcal.google_earnings_backfill_marker(
        g_cli,
        access_token="tok-secret-backfill",
        calendar_id=cal_id,
        event_id="evt-legacy-1",
        marker_line=tc.earnings_calendar_marker_for(AUTO_ID),
    )
    assert res["ok"] is True
    assert res["updated"] is True
    assert res["event_id"] == "evt-legacy-1"
    assert len(seen) == 2
    assert seen[0] == ("GET", expected_url, {}, None)
    assert seen[1][0] == "PATCH"
    assert seen[1][1] == expected_url
    assert seen[1][2] == {"sendUpdates": "none"}
    assert set((seen[1][3] or {}).keys()) == {"description"}
    assert tc.earnings_calendar_marker_for(AUTO_ID) in (seen[1][3] or {})["description"]


@pytest.mark.asyncio
async def test_google_earnings_five_rest_v3_operations_and_error_guards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cal_id = "earnings+team@group.calendar.google.com"
    base_events_url = (
        f"https://www.googleapis.com/calendar/v3/calendars/{quote(cal_id, safe='')}/events"
    )
    recorded: list[tuple[str, str, dict[str, str], dict[str, Any] | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        base_url = str(request.url).split("?")[0]
        params = dict(request.url.params)
        recorded.append((request.method, base_url, params, body))

        if request.method == "GET" and base_url == base_events_url:
            if params.get("pageToken") is None:
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "id": "ev-page-1",
                                "summary": "Apple (AAPL) Earnings — Q1 [AMC]",
                                "description": tc.earnings_calendar_marker_for(AUTO_ID),
                                "start": {"dateTime": "2027-01-28T16:00:00-05:00"},
                                "end": {"dateTime": "2027-01-28T16:30:00-05:00"},
                            }
                        ],
                        "nextPageToken": "tok-page-2",
                    },
                )
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "ev-page-2",
                            "summary": "Apple (AAPL) Earnings — Q2 [BMO]",
                            "description": tc.earnings_calendar_marker_for(AUTO_ID),
                            "start": {"dateTime": "2027-04-29T08:00:00-04:00"},
                            "end": {"dateTime": "2027-04-29T08:30:00-04:00"},
                        }
                    ]
                },
            )
        if request.method == "GET" and base_url == f"{base_events_url}/ev-404":
            return httpx.Response(404, json={"error": {"message": "Not Found"}})
        if request.method == "GET" and base_url == f"{base_events_url}/ev-410":
            return httpx.Response(410, json={"error": {"message": "Resource has been deleted"}})
        if request.method == "GET" and base_url == f"{base_events_url}/ev-500":
            return httpx.Response(
                500,
                json={
                    "error": {
                        "message": "Backend failed for Bearer ya29.super_secret_token_xyz"
                    }
                },
            )
        if request.method == "POST" and base_url == base_events_url:
            return httpx.Response(
                200,
                json={
                    "id": "ev-created-1",
                    "summary": body["summary"],
                    "description": body["description"],
                    "start": body["start"],
                    "end": body["end"],
                },
            )
        if request.method == "DELETE" and base_url == f"{base_events_url}/ev-del-204":
            return httpx.Response(204)
        if request.method == "DELETE" and base_url == f"{base_events_url}/ev-del-410":
            return httpx.Response(410, json={"error": {"message": "Gone"}})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    _patch_google_mock_transport(monkeypatch, handler)
    cli = gcal.GoogleCalendarMCPClient()

    # 1. events.list with pagination
    listed = await gcal.google_earnings_list_events(
        cli,
        access_token="ya29.super_secret_token_xyz",
        calendar_id=cal_id,
        time_min="2027-01-27T00:00:00-05:00",
        time_max="2027-05-01T00:00:00-04:00",
        tz_name="America/New_York",
        query="AAPL",
        limit=10,
    )
    assert [ev["event_id"] for ev in listed] == ["ev-page-1", "ev-page-2"]
    assert listed[0]["id"] == "ev-page-1"
    assert recorded[0][0] == "GET"
    assert recorded[0][1] == base_events_url
    assert recorded[0][2]["singleEvents"] == "true"
    assert recorded[0][2]["q"] == "AAPL"
    assert recorded[0][2]["maxResults"] == "10"
    assert recorded[0][2]["timeMin"] == "2027-01-27T00:00:00-05:00"
    assert recorded[0][2]["timeMax"] == "2027-05-01T00:00:00-04:00"
    assert recorded[1][2] == {**recorded[0][2], "pageToken": "tok-page-2"}

    # 2. events.get 404/410 -> None; 500 -> GoogleCalendarAPIError without leaking token
    assert (
        await gcal.google_earnings_get_event(
            cli, access_token="ya29.super_secret_token_xyz", calendar_id=cal_id, event_id="ev-404"
        )
        is None
    )
    assert (
        await gcal.google_earnings_get_event(
            cli, access_token="ya29.super_secret_token_xyz", calendar_id=cal_id, event_id="ev-410"
        )
        is None
    )
    with pytest.raises(gcal.GoogleCalendarAPIError) as exc_500:
        await gcal.google_earnings_get_event(
            cli, access_token="ya29.super_secret_token_xyz", calendar_id=cal_id, event_id="ev-500"
        )
    assert exc_500.value.status_code == 500
    assert "ya29.super_secret_token_xyz" not in str(exc_500.value)

    # 3. events.insert with sendUpdates=none, RFC3339 offset, no attendees
    created = await gcal.google_earnings_create_event(
        cli,
        access_token="ya29.super_secret_token_xyz",
        calendar_id=cal_id,
        summary="Apple (AAPL) Earnings — Q1 [AMC]",
        description=tc.earnings_calendar_marker_for(AUTO_ID),
        start={"dateTime": "2027-01-28T16:00:00", "timeZone": "America/New_York"},
        end={"dateTime": "2027-01-28T16:30:00", "timeZone": "America/New_York"},
        tz_name="America/New_York",
    )
    assert created["event_id"] == "ev-created-1"
    post_req = [r for r in recorded if r[0] == "POST"][0]
    assert post_req[1] == base_events_url
    assert post_req[2] == {"sendUpdates": "none"}
    assert "attendees" not in (post_req[3] or {})
    assert (post_req[3] or {})["start"] == {
        "dateTime": "2027-01-28T16:00:00-05:00",
        "timeZone": "America/New_York",
    }

    # 4. events.delete 204 and 410 both treated as deleted, with sendUpdates=none
    del_204 = await gcal.google_earnings_delete_event(
        cli, access_token="ya29.super_secret_token_xyz", calendar_id=cal_id, event_id="ev-del-204"
    )
    del_410 = await gcal.google_earnings_delete_event(
        cli, access_token="ya29.super_secret_token_xyz", calendar_id=cal_id, event_id="ev-del-410"
    )
    assert del_204["deleted"] is True
    assert del_410["deleted"] is True
    del_reqs = [r for r in recorded if r[0] == "DELETE"]
    assert len(del_reqs) == 2
    assert all(r[2] == {"sendUpdates": "none"} for r in del_reqs)

    # 5. Advisory lock guard blocks call_rest before any HTTP request
    before_count = len(recorded)
    with advisory_lock_http_guard(True), track_advisory_lock("earnings_test_lock", 42):
        with pytest.raises(AdvisoryLockHeldDuringExternalCallError):
            await gcal.google_earnings_get_event(
                cli,
                access_token="ya29.super_secret_token_xyz",
                calendar_id=cal_id,
                event_id="ev-404",
            )
    assert len(recorded) == before_count


@pytest.mark.asyncio
async def test_google_earnings_get_event_treats_cancelled_as_deleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cal_id = "earnings@group.calendar.google.com"

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        return httpx.Response(
            200,
            json={
                "id": "ev-cancelled-1",
                "status": "cancelled",
            },
        )

    _patch_google_mock_transport(monkeypatch, handler)
    cli = gcal.GoogleCalendarMCPClient()
    ev = await gcal.google_earnings_get_event(
        cli,
        access_token="tok-cancelled",
        calendar_id=cal_id,
        event_id="ev-cancelled-1",
    )
    assert ev is None


@pytest.mark.asyncio
async def test_execute_earnings_calendar_sync_google_uses_rest_v3_and_succeeds_when_mcp_returns_input_required(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cal_id = "earnings-cal@group.calendar.google.com"
    cal_events_url = (
        f"https://www.googleapis.com/calendar/v3/calendars/{quote(cal_id, safe='')}/events"
    )
    auto_row = _bound_automation_row(provider="google", calendar_id=cal_id)
    _patch_exec_db(
        monkeypatch,
        automations={AUTO_ID.lower(): auto_row},
        executions={EXEC_ID.lower(): _running_execution_row()},
    )
    monkeypatch.setattr(tc, "has_capability", create_autospec(tc.has_capability, return_value=True))
    monkeypatch.setattr(
        tc,
        "automation_writes_tracker_calendar",
        create_autospec(tc.automation_writes_tracker_calendar, return_value=True),
    )
    conn_row = _make_conn_row(provider="google", write_authorized=True)
    monkeypatch.setattr(
        integrations_db,
        "get_connection",
        create_autospec(integrations_db.get_connection, return_value=conn_row),
    )
    monkeypatch.setattr(
        tc,
        "ensure_fresh_access_token",
        create_autospec(tc.ensure_fresh_access_token, return_value=_make_fresh_token(conn_row)),
    )

    mcp_hits: list[str] = []
    rest_hits: list[tuple[str, str, dict[str, str], dict[str, Any] | None]] = []
    created_seq = 0
    remote_by_id: dict[str, dict[str, Any]] = {
        "ev-old-msft": {
            "id": "ev-old-msft",
            "summary": "Microsoft (MSFT) Earnings — Q2 [BMO]",
            "description": f"https://microsoft.com/investor\n{tc.earnings_calendar_marker_for(AUTO_ID)}",
            "start": {"dateTime": "2027-01-25T08:00:00-05:00", "timeZone": "America/New_York"},
            "end": {"dateTime": "2027-01-25T08:30:00-05:00", "timeZone": "America/New_York"},
        },
        "ev-del-1": {
            "id": "ev-del-1",
            "summary": "Oracle (ORCL) Earnings — Q3 [AMC]",
            "description": tc.earnings_calendar_marker_for(AUTO_ID),
            "start": {"date": "2027-02-05"},
            "end": {"date": "2027-02-06"},
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal created_seq
        base_url = str(request.url).split("?")[0]
        params = dict(request.url.params)
        body = json.loads(request.content) if request.content else None

        # Official MCP endpoint ALWAYS demands elicitation (input_required)
        if base_url == gcal.GOOGLE_CALENDAR_MCP_ENDPOINT:
            mcp_hits.append(base_url)
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": "1",
                    "result": {
                        "resultType": "input_required",
                        "requestState": "opaque-mcp-state",
                        "inputRequests": {"confirm": {"type": "boolean"}},
                    },
                },
            )

        rest_hits.append((request.method, base_url, params, body))

        if request.method == "GET" and base_url == gcal.GOOGLE_CALENDAR_LIST_URL:
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": cal_id,
                            "summary": "My Earnings",
                            "primary": False,
                            "accessRole": "owner",
                        }
                    ]
                },
            )
        if request.method == "GET" and base_url == cal_events_url:
            return httpx.Response(200, json={"items": []})
        if request.method == "POST" and base_url == cal_events_url:
            created_seq += 1
            ev_id = f"ev-rest-new-{created_seq}"
            ev = {"id": ev_id, **(body or {})}
            remote_by_id[ev_id] = ev
            return httpx.Response(200, json=ev)
        if base_url.startswith(cal_events_url + "/"):
            eid = base_url[len(cal_events_url) + 1 :]
            if request.method == "GET":
                ev = remote_by_id.get(eid)
                if ev is None:
                    return httpx.Response(404, json={"error": {"message": "Not Found"}})
                return httpx.Response(200, json=ev)
            if request.method == "DELETE":
                if eid not in remote_by_id:
                    return httpx.Response(410, json={"error": {"message": "Gone"}})
                remote_by_id.pop(eid)
                return httpx.Response(204)
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    _patch_google_mock_transport(monkeypatch, handler)
    g_cli = gcal.GoogleCalendarMCPClient()

    # Confirm that the MCP endpoint indeed returns input_required for writes
    with pytest.raises(gcal.GoogleMCPElicitationRequired):
        await g_cli.call_mcp_tool(
            access_token="fresh-token",
            tool_name="create_event",
            arguments={"calendarId": cal_id, "summary": "probe"},
        )
    assert len(mcp_hits) == 1
    mcp_hits.clear()

    # Weekly sync bypasses MCP and writes via Calendar REST v3
    res = await tc.execute_earnings_calendar_sync(
        user_id=USER_ID,
        workspace_id=HOME_WS,
        thread_id=THREAD_ID,
        run_id=RUN_ID,
        automation_id=AUTO_ID,
        execution_id=EXEC_ID,
        plan={
            "binding": {"provider": "google", "calendar_id": cal_id},
            "scan_date": "2026-12-19",
            "upserts": [
                {
                    "action": "add",
                    "ticker": "AAPL",
                    "name": "Apple",
                    "date": "2027-01-28",
                    "timing": "AMC",
                    "quarter": "Q1",
                },
                {
                    "action": "replace",
                    "ticker": "MSFT",
                    "name": "Microsoft",
                    "date": "2027-01-29",
                    "timing": "TBD",
                    "quarter": "Q2",
                    "old_event_id": "ev-old-msft",
                },
            ],
            "deletes": ["ev-del-1", "ev-already-gone"],
        },
        google_client=g_cli,
    )

    assert res["ok"] is True
    assert res["status"] == "ok"
    assert mcp_hits == []
    assert [a["event_id"] for a in res["applied"]] == ["ev-rest-new-1", "ev-rest-new-2"]
    assert set(res["deleted"]) == {"ev-old-msft", "ev-del-1", "ev-already-gone"}

    post_calls = [h for h in rest_hits if h[0] == "POST"]
    delete_calls = [h for h in rest_hits if h[0] == "DELETE"]
    list_calls = [h for h in rest_hits if h[0] == "GET" and h[1] == cal_events_url]

    assert len(list_calls) == 2
    assert all(c[2]["singleEvents"] == "true" and "q" in c[2] for c in list_calls)

    assert len(post_calls) == 2
    assert all(c[1] == cal_events_url and c[2] == {"sendUpdates": "none"} for c in post_calls)
    assert all("attendees" not in (c[3] or {}) for c in post_calls)
    assert (post_calls[0][3] or {})["start"] == {
        "dateTime": "2027-01-28T16:00:00-05:00",
        "timeZone": "America/New_York",
    }
    assert (post_calls[1][3] or {})["start"] == {"date": "2027-01-29"}
    assert (post_calls[1][3] or {})["end"] == {"date": "2027-01-30"}

    assert len(delete_calls) == 2
    assert all(c[2] == {"sendUpdates": "none"} for c in delete_calls)
    assert {c[1] for c in delete_calls} == {
        f"{cal_events_url}/ev-old-msft",
        f"{cal_events_url}/ev-del-1",
    }


@pytest.mark.asyncio
async def test_capabilities_both_off_refuses_all_entry_points(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tc, "has_capability", create_autospec(tc.has_capability, return_value=False))
    monkeypatch.setattr(
        cal_tools_mod,
        "effective_capabilities",
        create_autospec(cal_tools_mod.effective_capabilities, return_value=frozenset()),
    )
    monkeypatch.setattr(
        cal_tools_mod,
        "is_langsmith_tracing_active",
        create_autospec(cal_tools_mod.is_langsmith_tracing_active, return_value=False),
    )

    res_sync = await tc.execute_earnings_calendar_sync(
        user_id=USER_ID,
        workspace_id=HOME_WS,
        thread_id=THREAD_ID,
        run_id=RUN_ID,
        automation_id=AUTO_ID,
        execution_id=EXEC_ID,
    )
    assert res_sync["ok"] is False
    assert res_sync["error"] == "capability_disabled"

    cal_tool = cal_tools_mod.create_calendar_tools()[0]
    res_tool = _tool_payload(
        await cal_tool.ainvoke(
            {
                "name": "dalton_calendar",
                "type": "tool_call",
                "id": "tc-cap-off",
                "args": {"action": "earnings_sync"},
            },
            config={
                "configurable": {
                    "user_id": USER_ID,
                    "workspace_id": HOME_WS,
                    "thread_id": THREAD_ID,
                    "run_id": RUN_ID,
                    "turn_origin_automation_id": AUTO_ID,
                    "automation_execution_id": EXEC_ID,
                }
            },
        )
    )
    assert res_tool["ok"] is False
    assert res_tool["error"] == "capability_disabled"

    res_sched = await sched_mod.schedule_dalton_automation_helper(
        action="upsert",
        user_id=USER_ID,
        calendar_provider="google",
        calendar_id="g-own",
        tickers=["AAPL"],
        interactive_turn=True,
    )
    assert res_sched["ok"] is False
    assert res_sched["error"] == "capability_disabled"


# ---------------------------------------------------------------------------
# 3. Five-field shared guard: raw-value equality, REST lifecycle row-lock,
#    company write path, and rollback_automation
# ---------------------------------------------------------------------------


def test_guard_earnings_calendar_binding_write_five_fields_raw_equality() -> None:
    existing = _bound_automation_row(provider="google", calendar_id="g-own", tickers=["AAPL"])

    # Strictly identical 5 fields -> allowed
    tc.guard_earnings_calendar_binding_write(
        existing=existing,
        candidate={
            "name": existing["name"],
            "instruction": existing["instruction"],
            "scope": "personal",
            "workspace_id": HOME_WS,
            "metadata": {
                **existing["metadata"],
                "extra_ok": True,
            },
            "cron_expression": "0 8 * * 6",
        },
        mode="write",
    )

    # Creating with metadata.earnings_calendar -> rejected
    with pytest.raises(lifecycle.AutomationRefusal) as exc_create:
        tc.guard_earnings_calendar_binding_write(
            existing=None,
            candidate={"name": tc.EARNINGS_CALENDAR_AUTOMATION_NAME, "metadata": existing["metadata"]},
            mode="write",
        )
    assert exc_create.value.field == "metadata"

    # Raw-value checks: whitespace around name, extra keys, ticker casing, type mismatch, scope/ws/inst
    for field, bad_candidate in (
        ("name", {"name": f" {existing['name']} "}),
        ("name", {"name": "dalton-renamed"}),
        ("instruction", {"instruction": "hijacked prompt"}),
        ("scope", {"scope": "research_tracking"}),
        ("scope", {"scope": " personal "}),
        ("workspace_id", {"workspace_id": OTHER_WS}),
        ("workspace_id", {"workspace_id": f" {HOME_WS} "}),
        (
            "metadata",
            {
                "metadata": {
                    "earnings_calendar": {
                        "provider": "google",
                        "calendar_id": "g-own",
                        "tickers": ["aapl"],  # raw casing difference must be refused!
                    }
                }
            },
        ),
        (
            "metadata",
            {
                "metadata": {
                    "earnings_calendar": {
                        "provider": "google",
                        "calendar_id": "g-own",
                        "tickers": ["AAPL"],
                        "extra_key": True,  # extra key must be refused!
                    }
                }
            },
        ),
        (
            "metadata",
            {
                "metadata": {
                    "earnings_calendar": {
                        "provider": "feishu",
                        "calendar_id": "f-other",
                        "tickers": ["AAPL"],
                    }
                }
            },
        ),
        ("metadata", {"metadata": {"dalton_managed": True}}),  # stripping binding
    ):
        with pytest.raises(lifecycle.AutomationRefusal) as exc_info:
            tc.guard_earnings_calendar_binding_write(
                existing=existing,
                candidate=bad_candidate,
                mode="write",
            )
        assert exc_info.value.field == field


@pytest.mark.asyncio
async def test_lifecycle_rest_create_and_row_lock_patch_enforce_guard_and_preserve_personal_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    existing = _bound_automation_row(provider="google", calendar_id="g-own", tickers=["AAPL"])

    # 1. REST create with metadata.earnings_calendar -> rejected
    monkeypatch.setattr(lifecycle, "_placement", create_autospec(lifecycle._placement, return_value=HOME_WS))
    monkeypatch.setattr(
        lifecycle,
        "require_target_ownership",
        create_autospec(lifecycle.require_target_ownership, return_value=None),
    )
    monkeypatch.setattr(
        lifecycle,
        "check_claude_code_hosted",
        create_autospec(lifecycle.check_claude_code_hosted, return_value=None),
    )
    monkeypatch.setattr(
        lifecycle,
        "_reconcile_reasoning_effort",
        create_autospec(lifecycle._reconcile_reasoning_effort, return_value=(False, None)),
    )
    create_req = AutomationCreate(
        name=tc.EARNINGS_CALENDAR_AUTOMATION_NAME,
        trigger_type="cron",
        cron_expression="0 7 * * 6",
        timezone="Asia/Shanghai",
        instruction=tc.EARNINGS_CALENDAR_FIXED_INSTRUCTION,
        workspace_id=UUID(HOME_WS),
        metadata=existing["metadata"],
    )
    with pytest.raises(lifecycle.AutomationRefusal) as exc_post:
        await lifecycle.create_automation(USER_ID, create_req)
    assert exc_post.value.field == "metadata"

    # 2. REST PATCH executes row-lock reconciler (matching real auto_db.update_automation)
    monkeypatch.setattr(auto_db, "get_automation", create_autospec(auto_db.get_automation, return_value=existing))
    monkeypatch.setattr(
        dm_mod,
        "assert_no_automation_delivery_notify_conflict",
        create_autospec(dm_mod.assert_no_automation_delivery_notify_conflict, return_value=None),
    )
    monkeypatch.setattr(
        comp_auto_db,
        "resolve_automation_scope_for_write",
        create_autospec(
            comp_auto_db.resolve_automation_scope_for_write,
            return_value="research_tracking",  # simulate classifier drift; row-lock guard preserves personal!
        ),
    )
    monkeypatch.setattr(
        dalton_settings,
        "is_coverage_units_enabled",
        create_autospec(dalton_settings.is_coverage_units_enabled, return_value=False),
    )
    committed: list[dict[str, Any]] = []
    locked_conn = _make_autospec_db_conn()

    async def _sim_update_with_lock(aid: str, uid: str, **kwargs: Any) -> dict[str, Any]:
        eff_kwargs = dict(kwargs)
        eff_kwargs.pop("conn", None)
        ctx = comp_auto_svc.get_current_history_context()
        if ctx is not None and ctx.locked_row_reconciler is not None:
            await ctx.locked_row_reconciler(dict(existing), eff_kwargs, locked_conn)
        committed.append(eff_kwargs)
        return {**existing, **eff_kwargs}

    monkeypatch.setattr(
        auto_db,
        "update_automation",
        create_autospec(auto_db.update_automation, side_effect=_sim_update_with_lock),
    )

    # PATCH changing ONLY instruction -> rejected inside row lock, nothing committed
    with pytest.raises(lifecycle.AutomationRefusal) as exc_patch_inst:
        await lifecycle.update_automation(
            AUTO_ID,
            USER_ID,
            {"instruction": "override prompt"},
            current=existing,
        )
    assert exc_patch_inst.value.field == "instruction"
    assert committed == []

    # PATCH changing scope alongside cron -> rejected inside row lock
    with pytest.raises(lifecycle.AutomationRefusal) as exc_patch_scope:
        await lifecycle.update_automation(
            AUTO_ID,
            USER_ID,
            {"scope": "research_tracking", "cron_expression": "0 8 * * 6"},
            current=existing,
        )
    assert exc_patch_scope.value.field == "scope"
    assert committed == []

    # Full-form PATCH keeping all 5 fields identical and editing cron -> allowed & keeps scope="personal"
    out = await lifecycle.update_automation(
        AUTO_ID,
        USER_ID,
        {
            "name": existing["name"],
            "instruction": existing["instruction"],
            "workspace_id": HOME_WS,
            "metadata": existing["metadata"],
            "cron_expression": "0 8 * * 6",
        },
        current=existing,
    )
    assert out is not None
    assert len(committed) == 1
    assert committed[0].get("cron_expression") == "0 8 * * 6"
    assert committed[0].get("scope", "personal") == "personal"


@pytest.mark.asyncio
async def test_company_agent_write_path_refuses_earnings_calendar_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    company_row = {
        **_bound_automation_row(scope="company", user_id="system:dalton-company"),
        "name": "公司任务",
        "metadata": {},
    }
    principal = Principal(user_id=USER_ID, auth="web")
    monkeypatch.setattr(
        company_writes,
        "_company_write_allowed",
        create_autospec(company_writes._company_write_allowed, return_value=True),
    )
    monkeypatch.setattr(
        lifecycle,
        "prepare_owned_automation_update",
        create_autospec(
            lifecycle.prepare_owned_automation_update,
            return_value=lifecycle.PreparedAutomationUpdate(
                current=company_row,
                update=lifecycle.AutomationUpdate.model_validate(
                    {"metadata": {"earnings_calendar": {"provider": "google", "calendar_id": "g-1", "tickers": []}}},
                    context={"trigger_type": "cron", "automation": company_row},
                ),
                update_kwargs={
                    "metadata": {"earnings_calendar": {"provider": "google", "calendar_id": "g-1", "tickers": []}}
                },
                stored_in=HOME_WS,
                stored_pin=None,
                new_cron=None,
                new_tz=None,
            ),
        ),
    )
    update_spy = create_autospec(auto_db.update_automation)
    monkeypatch.setattr(auto_db, "update_automation", update_spy)

    with pytest.raises(lifecycle.AutomationRefusal) as exc_info:
        await company_writes.update_company_agent(
            principal,
            AUTO_ID,
            {"metadata": {"earnings_calendar": {"provider": "google", "calendar_id": "g-1", "tickers": []}}},
            expected_config_version=2,
        )
    assert exc_info.value.field == "metadata"
    update_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_rollback_automation_keeps_five_fixed_fields_and_rolls_back_cron_and_description(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    current_row = _bound_automation_row(provider="feishu", calendar_id="f-own", tickers=["MSFT"])
    current_row["cron_expression"] = "0 9 * * 6"
    current_row["description"] = "新版描述"
    current_row["audit_history"] = [
        {
            "version": 1,
            "action": "create",
            "actor_user_id": USER_ID,
            "at": "2026-12-10T00:00:00Z",
            "prev_version": None,
            "snapshot": {
                "name": "dalton-old-name",
                "description": "旧版描述",
                "trigger_type": "cron",
                "cron_expression": "0 6 * * 6",
                "timezone": "Asia/Shanghai",
                "instruction": "old tampered instruction",
                "workspace_id": OTHER_WS,
                "llm_model": None,
                "reasoning_effort": None,
                "additional_context": None,
                "thread_strategy": "new",
                "conversation_thread_id": None,
                "max_failures": 3,
                "trigger_config": {},
                "delivery_config": {},
                "notify_enabled": False,
                "notify_routes": [],
                "desired_status": "active",
                "once_run_at": None,
            },
        },
        {
            "version": 2,
            "action": "update",
            "actor_user_id": USER_ID,
            "at": "2026-12-15T00:00:00Z",
            "prev_version": 1,
            "snapshot": {
                "name": current_row["name"],
                "description": "新版描述",
                "trigger_type": "cron",
                "cron_expression": "0 9 * * 6",
                "timezone": "Asia/Shanghai",
                "instruction": current_row["instruction"],
                "workspace_id": HOME_WS,
                "llm_model": None,
                "reasoning_effort": None,
                "additional_context": None,
                "thread_strategy": "new",
                "conversation_thread_id": None,
                "max_failures": 3,
                "trigger_config": {},
                "delivery_config": {},
                "notify_enabled": False,
                "notify_routes": [],
                "desired_status": "active",
                "once_run_at": None,
            },
        },
    ]

    tx_conn = _make_autospec_db_conn()

    @asynccontextmanager
    async def _recycle_conn_cm(_c: Any = None) -> Any:
        yield tx_conn

    monkeypatch.setattr(
        recycle_svc,
        "get_db_connection",
        create_autospec(recycle_svc.get_db_connection, side_effect=_recycle_conn_cm),
    )
    monkeypatch.setattr(
        recycle_svc,
        "_prepare_prefs",
        create_autospec(recycle_svc._prepare_prefs, return_value={}),
    )
    monkeypatch.setattr(
        recycle_db,
        "lock_automation_for_recycle",
        create_autospec(recycle_db.lock_automation_for_recycle, return_value=current_row),
    )
    monkeypatch.setattr(
        recycle_svc,
        "_effective_for_row",
        create_autospec(recycle_svc._effective_for_row, return_value=("active", None)),
    )
    monkeypatch.setattr(
        recycle_svc,
        "_write_legacy_rollback_notify",
        create_autospec(recycle_svc._write_legacy_rollback_notify, return_value=({}, USER_ID)),
    )
    monkeypatch.setattr(
        recycle_svc,
        "resolve_snapshot_notify_fields",
        create_autospec(recycle_svc.resolve_snapshot_notify_fields, return_value=(False, [])),
    )
    monkeypatch.setattr(
        dm_mod,
        "assert_no_automation_delivery_notify_conflict",
        create_autospec(dm_mod.assert_no_automation_delivery_notify_conflict, return_value=None),
    )
    captured_fields: dict[str, Any] = {}

    async def _record_recycle(
        aid: str,
        *,
        expected_config_version: int,
        fields: dict[str, Any],
        conn: Any,
    ) -> bool:
        captured_fields.update(fields)
        return True

    monkeypatch.setattr(
        recycle_db,
        "update_automation_recycle",
        create_autospec(recycle_db.update_automation_recycle, side_effect=_record_recycle),
    )
    monkeypatch.setattr(
        recycle_svc,
        "_finish_agent",
        create_autospec(recycle_svc._finish_agent, return_value=None),
    )
    monkeypatch.setattr(
        dalton_settings,
        "is_coverage_units_enabled",
        create_autospec(dalton_settings.is_coverage_units_enabled, return_value=False),
    )

    await recycle_svc.rollback_automation(
        AUTO_ID,
        actor_user_id=USER_ID,
        expected_config_version=2,
        target_version=1,
        owner_user_id=USER_ID,
        company=False,
    )
    assert captured_fields["name"] == tc.EARNINGS_CALENDAR_AUTOMATION_NAME
    assert captured_fields["instruction"] == tc.EARNINGS_CALENDAR_FIXED_INSTRUCTION
    assert str(captured_fields["workspace_id"]) == HOME_WS
    assert captured_fields["cron_expression"] == "0 6 * * 6"
    assert captured_fields["description"] == "旧版描述"


# ---------------------------------------------------------------------------
# 4. dalton_schedule_automation: private surface gate, skill enabled gate,
#    create, cross-provider rebind on same automation_id, binding-based route
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_schedule_personal_earnings_calendar_create_rebind_and_gates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store: list[dict[str, Any]] = []
    real_verify_surface = guard_mod.verify_personal_integration_surface
    real_writes_skill = report_skills_mod.automation_writes_tracker_calendar

    monkeypatch.setattr(tc, "has_capability", create_autospec(tc.has_capability, return_value=True))
    monkeypatch.setattr(
        report_skills_mod,
        "automation_writes_tracker_calendar",
        create_autospec(real_writes_skill, return_value=True),
    )
    monkeypatch.setattr(
        guard_mod,
        "verify_personal_integration_surface",
        create_autospec(real_verify_surface, return_value=_make_private_surface()),
    )
    monkeypatch.setattr(
        sched_mod,
        "resolve_caller_home_workspace_id",
        create_autospec(sched_mod.resolve_caller_home_workspace_id, return_value=HOME_WS),
    )

    @asynccontextmanager
    async def _lock_cm(uid: str, *, conn: Any = None, prelock_ws: str | None = None) -> Any:
        yield None

    monkeypatch.setattr(
        sched_mod,
        "_user_automations_lock_for_write",
        create_autospec(sched_mod._user_automations_lock_for_write, side_effect=_lock_cm),
    )
    monkeypatch.setattr(
        sched_mod,
        "list_all_user_automations",
        create_autospec(sched_mod.list_all_user_automations, side_effect=lambda *_a, **_k: list(store)),
    )

    async def _create_row(**kwargs: Any) -> dict[str, Any]:
        row = {"automation_id": AUTO_ID, "status": "active", **kwargs}
        store.append(row)
        return row

    async def _update_row(aid: str, uid: str, **kwargs: Any) -> dict[str, Any]:
        for idx, row in enumerate(store):
            if str(row["automation_id"]) == str(aid):
                updated = {**row, **kwargs}
                store[idx] = updated
                return updated
        raise AssertionError(f"automation {aid} not found")

    monkeypatch.setattr(auto_db, "create_automation", create_autospec(auto_db.create_automation, side_effect=_create_row))
    monkeypatch.setattr(auto_db, "update_automation", create_autospec(auto_db.update_automation, side_effect=_update_row))

    async def _verify_target(**kwargs: Any) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        return {
            "provider": kwargs["provider"],
            "calendar_id": kwargs["calendar_id"],
            "calendar": {"calendar_id": kwargs["calendar_id"]},
            "provider_account_id": f"{kwargs['provider']}-acct",
            "auth_epoch": 1,
            "access_token": "tok",
        }, None

    monkeypatch.setattr(
        tc,
        "verify_user_calendar_binding_target",
        create_autospec(tc.verify_user_calendar_binding_target, side_effect=_verify_target),
    )

    sched_tool = {t.name: t for t in dir_tools_mod.build_director_tools(role="analyst")}[
        "dalton_schedule_automation"
    ]
    interactive_cfg = {
        "configurable": {"user_id": USER_ID, "workspace_id": OTHER_WS, "thread_id": THREAD_ID},
        "metadata": {"origin": "user"},
    }

    # 1. Interactive create via dalton_schedule_automation (even as analyst!)
    res_create = json.loads(
        await sched_tool.ainvoke(
            {
                "action": "upsert",
                "name": "dalton-model-tried-custom-name",
                "instruction": "model tried custom instruction",
                "calendar_provider": "google",
                "calendar_id": "g-cal-1",
                "tickers": ["aapl", "0700.hk"],
            },
            config=interactive_cfg,
        )
    )
    assert res_create["ok"] is True
    assert res_create["action"] == "created"
    assert res_create["automation_id"] == AUTO_ID
    assert res_create["name"] == tc.EARNINGS_CALENDAR_AUTOMATION_NAME
    assert res_create["scope"] == "personal"
    assert res_create["workspace_id"] == HOME_WS
    assert res_create["earnings_calendar"] == {
        "provider": "google",
        "calendar_id": "g-cal-1",
        "tickers": ["AAPL", "0700.HK"],
    }
    assert len(store) == 1
    assert store[0]["instruction"] == tc.EARNINGS_CALENDAR_FIXED_INSTRUCTION
    assert "dalton_kind" not in store[0]["metadata"]

    # 2. Cross-provider rebind Google -> Feishu updates SAME automation_id
    res_rebind = json.loads(
        await sched_tool.ainvoke(
            {
                "action": "upsert",
                "calendar_provider": "feishu",
                "calendar_id": "f-cal-2",
            },
            config=interactive_cfg,
        )
    )
    assert res_rebind["ok"] is True
    assert res_rebind["action"] == "updated"
    assert res_rebind["automation_id"] == AUTO_ID
    assert len(store) == 1
    assert store[0]["metadata"]["earnings_calendar"] == {
        "provider": "feishu",
        "calendar_id": "f-cal-2",
        "tickers": ["AAPL", "0700.HK"],
    }

    # 3. Routing by binding (even if stored name differs) works for pause without calendar args
    store[0]["name"] = "dalton-custom-migrated-name"
    res_pause = json.loads(
        await sched_tool.ainvoke(
            {"action": "pause", "name": "dalton-custom-migrated-name"},
            config=interactive_cfg,
        )
    )
    assert res_pause["ok"] is True
    assert res_pause["action"] == "pause"
    assert res_pause["automation_id"] == AUTO_ID

    # 4. Shared workspace / non-private surface refuses create/rebind with guidance
    monkeypatch.setattr(
        guard_mod,
        "verify_personal_integration_surface",
        create_autospec(
            real_verify_surface,
            side_effect=PersonalSurfaceDeniedError("non_private_surface", "shared workspace"),
        ),
    )
    res_shared = json.loads(
        await sched_tool.ainvoke(
            {
                "action": "upsert",
                "calendar_provider": "google",
                "calendar_id": "g-cal-9",
            },
            config=interactive_cfg,
        )
    )
    assert res_shared["ok"] is False
    assert res_shared["error"] == "non_private_surface"
    assert "请在个人对话里设置" in res_shared["message"]
    assert store[0]["metadata"]["earnings_calendar"]["calendar_id"] == "f-cal-2"

    # 5. Skill unavailable refuses create/update immediately before DB write
    monkeypatch.setattr(
        guard_mod,
        "verify_personal_integration_surface",
        create_autospec(real_verify_surface, return_value=_make_private_surface()),
    )
    monkeypatch.setattr(
        report_skills_mod,
        "automation_writes_tracker_calendar",
        create_autospec(real_writes_skill, return_value=False),
    )
    res_no_skill = json.loads(
        await sched_tool.ainvoke(
            {
                "action": "upsert",
                "calendar_provider": "google",
                "calendar_id": "g-cal-9",
            },
            config=interactive_cfg,
        )
    )
    assert res_no_skill["ok"] is False
    assert res_no_skill["error"] == "skill_not_authorized"
    assert store[0]["metadata"]["earnings_calendar"]["calendar_id"] == "f-cal-2"

    # 6. Unattended automation turn is refused
    unattended_cfg = {
        "configurable": {
            "user_id": USER_ID,
            "workspace_id": HOME_WS,
            "automation_execution_id": EXEC_ID,
        }
    }
    res_unattended = json.loads(
        await sched_tool.ainvoke(
            {
                "action": "upsert",
                "calendar_provider": "google",
                "calendar_id": "g-cal-9",
            },
            config=unattended_cfg,
        )
    )
    assert res_unattended["ok"] is False
    assert res_unattended["error"] == "interactive_turn_required"

    # 7. REST call (via_rest=True) trying to rebind is refused
    res_rest = await sched_mod.schedule_dalton_automation_helper(
        action="upsert",
        user_id=USER_ID,
        calendar_provider="google",
        calendar_id="g-cal-9",
        via_rest=True,
        interactive_turn=True,
        run_config=interactive_cfg,
    )
    assert res_rest["ok"] is False
    assert res_rest["error"] == "interactive_turn_required"


@pytest.mark.asyncio
async def test_schedule_personal_earnings_calendar_refuses_token_initiated_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A turn sent by a non-web token (turn_sender_token set) cannot create/rebind/edit watchlist."""
    monkeypatch.setattr(tc, "has_capability", create_autospec(tc.has_capability, return_value=True))
    verify_spy = create_autospec(
        guard_mod.verify_personal_integration_surface,
        return_value=_make_private_surface(),
    )
    monkeypatch.setattr(guard_mod, "verify_personal_integration_surface", verify_spy)

    sched_tool = {t.name: t for t in dir_tools_mod.build_director_tools(role="analyst")}[
        "dalton_schedule_automation"
    ]
    token_cfg = {
        "configurable": {
            "user_id": USER_ID,
            "workspace_id": HOME_WS,
            "thread_id": THREAD_ID,
            "turn_sender_token": "pat",
        },
        "metadata": {"origin": "user"},
    }
    res = json.loads(
        await sched_tool.ainvoke(
            {
                "action": "upsert",
                "calendar_provider": "google",
                "calendar_id": "g-cal-1",
                "tickers": ["NVDA"],
            },
            config=token_cfg,
        )
    )
    assert res["ok"] is False
    assert res["error"] == "interactive_turn_required"
    assert verify_spy.await_count == 0


@pytest.mark.asyncio
async def test_schedule_personal_earnings_calendar_records_touch_before_returning_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Updating an existing binding in a fresh thread records personal integration touch before returning binding."""
    existing_row = _bound_automation_row(
        provider="google", calendar_id="g-cal-existing", tickers=["AAPL"]
    )
    store = [existing_row]
    surface_spy = create_autospec(
        guard_mod.verify_personal_integration_surface,
        return_value=_make_private_surface(),
    )
    monkeypatch.setattr(tc, "has_capability", create_autospec(tc.has_capability, return_value=True))
    monkeypatch.setattr(
        report_skills_mod,
        "automation_writes_tracker_calendar",
        create_autospec(report_skills_mod.automation_writes_tracker_calendar, return_value=True),
    )
    monkeypatch.setattr(guard_mod, "verify_personal_integration_surface", surface_spy)
    monkeypatch.setattr(
        sched_mod,
        "resolve_caller_home_workspace_id",
        create_autospec(sched_mod.resolve_caller_home_workspace_id, return_value=HOME_WS),
    )

    @asynccontextmanager
    async def _lock_cm(uid: str, *, conn: Any = None, prelock_ws: str | None = None) -> Any:
        yield None

    monkeypatch.setattr(
        sched_mod,
        "_user_automations_lock_for_write",
        create_autospec(sched_mod._user_automations_lock_for_write, side_effect=_lock_cm),
    )
    monkeypatch.setattr(
        sched_mod,
        "list_all_user_automations",
        create_autospec(sched_mod.list_all_user_automations, side_effect=lambda *_a, **_k: list(store)),
    )
    monkeypatch.setattr(
        auto_db,
        "update_automation",
        create_autospec(auto_db.update_automation, side_effect=lambda aid, uid, **kw: {**store[0], **kw}),
    )
    monkeypatch.setattr(
        tc,
        "verify_user_calendar_binding_target",
        create_autospec(
            tc.verify_user_calendar_binding_target,
            return_value=(
                {
                    "provider": "google",
                    "calendar_id": "g-cal-existing",
                    "calendar": {"calendar_id": "g-cal-existing"},
                    "provider_account_id": "acct-google-9",
                    "auth_epoch": 7,
                    "access_token": "tok",
                },
                None,
            ),
        ),
    )

    sched_tool = {t.name: t for t in dir_tools_mod.build_director_tools(role="analyst")}[
        "dalton_schedule_automation"
    ]
    web_cfg = {
        "configurable": {"user_id": USER_ID, "workspace_id": HOME_WS, "thread_id": THREAD_ID},
        "metadata": {"origin": "user"},
    }
    # Cron-only update on existing bound task (no calendar_provider/calendar_id/tickers args)
    res = json.loads(
        await sched_tool.ainvoke(
            {
                "action": "upsert",
                "name": tc.EARNINGS_CALENDAR_AUTOMATION_NAME,
                "cron_expression": "0 8 * * 6",
            },
            config=web_cfg,
        )
    )
    assert res["ok"] is True
    assert res["earnings_calendar"]["calendar_id"] == "g-cal-existing"
    touch_calls = [
        call for call in surface_spy.await_args_list if call.kwargs.get("record_touch_now") is True
    ]
    assert len(touch_calls) == 1
    assert touch_calls[0].kwargs["provider"] == "google"
    assert touch_calls[0].kwargs["service"] == "calendar"
    assert touch_calls[0].kwargs["auth_epoch"] == 7
    assert touch_calls[0].kwargs["provider_account_id"] == "acct-google-9"
    assert touch_calls[0].kwargs["expected_auth_epoch"] == 7
    assert touch_calls[0].kwargs["expected_provider_account_id"] == "acct-google-9"
    assert tc.EARNINGS_CALENDAR_SKILL_NAME in tc.EARNINGS_CALENDAR_FIXED_INSTRUCTION
    assert fcal.FEISHU_EARNINGS_REQUIRED_SCOPES == tuple(
        dict.fromkeys(
            scope
            for act in ("list_calendars", "list_events", "create_event", "delete_event")
            for scope in fcal.feishu_required_scopes_for(act)
        )
    )


@pytest.mark.asyncio
async def test_execute_earnings_calendar_sync_strict_running_scope_and_skill_gates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_get_db = tc.get_db_connection
    real_writes_check = tc.automation_writes_tracker_calendar
    monkeypatch.setattr(tc, "has_capability", create_autospec(tc.has_capability, return_value=True))
    monkeypatch.setattr(
        tc,
        "automation_writes_tracker_calendar",
        create_autospec(real_writes_check, return_value=True),
    )

    auto_row = _bound_automation_row(provider="google", calendar_id="g-own")
    _patch_exec_db(
        monkeypatch,
        automations={AUTO_ID.lower(): auto_row},
        executions={EXEC_ID.lower(): _running_execution_row(status="completed")},
        real_get_db=real_get_db,
    )
    res_done = await tc.execute_earnings_calendar_sync(
        user_id=USER_ID,
        workspace_id=HOME_WS,
        thread_id=THREAD_ID,
        run_id=RUN_ID,
        automation_id=AUTO_ID,
        execution_id=EXEC_ID,
    )
    assert res_done["ok"] is False
    assert res_done["error"] == "execution_not_running"

    bad_scope_row = _bound_automation_row(provider="google", calendar_id="g-own", scope="research_tracking")
    _patch_exec_db(
        monkeypatch,
        automations={AUTO_ID.lower(): bad_scope_row},
        executions={EXEC_ID.lower(): _running_execution_row(status="running")},
        real_get_db=real_get_db,
    )
    res_scope = await tc.execute_earnings_calendar_sync(
        user_id=USER_ID,
        workspace_id=HOME_WS,
        thread_id=THREAD_ID,
        run_id=RUN_ID,
        automation_id=AUTO_ID,
        execution_id=EXEC_ID,
    )
    assert res_scope["ok"] is False
    assert res_scope["error"] == "forbidden_scope"

    _patch_exec_db(
        monkeypatch,
        automations={AUTO_ID.lower(): auto_row},
        executions={EXEC_ID.lower(): _running_execution_row(status="running")},
        real_get_db=real_get_db,
    )
    monkeypatch.setattr(
        tc,
        "automation_writes_tracker_calendar",
        create_autospec(real_writes_check, return_value=False),
    )
    res_skill = await tc.execute_earnings_calendar_sync(
        user_id=USER_ID,
        workspace_id=HOME_WS,
        thread_id=THREAD_ID,
        run_id=RUN_ID,
        automation_id=AUTO_ID,
        execution_id=EXEC_ID,
    )
    assert res_skill["ok"] is False
    assert res_skill["error"] == "skill_not_authorized"


@pytest.mark.asyncio
async def test_dalton_calendar_automation_turn_allows_only_earnings_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        cal_tools_mod,
        "effective_capabilities",
        create_autospec(
            cal_tools_mod.effective_capabilities,
            return_value=frozenset({CapabilityId.GOOGLE_CALENDAR}),
        ),
    )
    monkeypatch.setattr(
        cal_tools_mod,
        "is_langsmith_tracing_active",
        create_autospec(cal_tools_mod.is_langsmith_tracing_active, return_value=False),
    )
    sync_spy = create_autospec(
        tc.execute_earnings_calendar_sync,
        return_value={"ok": True, "status": "ok", "mode": "check", "calendar_ok": True},
    )
    monkeypatch.setattr(tc, "execute_earnings_calendar_sync", sync_spy)

    cal_tool = cal_tools_mod.create_calendar_tools()[0]
    auto_cfg = {
        "configurable": {
            "user_id": USER_ID,
            "workspace_id": HOME_WS,
            "thread_id": THREAD_ID,
            "run_id": RUN_ID,
            "turn_origin_automation_id": AUTO_ID,
            "automation_execution_id": EXEC_ID,
        }
    }

    res_list = _tool_payload(
        await cal_tool.ainvoke(
            {
                "name": "dalton_calendar",
                "type": "tool_call",
                "id": "tc-auto-list",
                "args": {"action": "list_calendars"},
            },
            config=auto_cfg,
        )
    )
    assert res_list["ok"] is False
    assert res_list["error"] == "unattended_turn_unsupported"

    res_sync = _tool_payload(
        await cal_tool.ainvoke(
            {
                "name": "dalton_calendar",
                "type": "tool_call",
                "id": "tc-auto-sync",
                "args": {"action": "earnings_sync"},
            },
            config=auto_cfg,
        )
    )
    assert res_sync["ok"] is True
    assert res_sync["calendar_ok"] is True
    sync_spy.assert_awaited_once()
