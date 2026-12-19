"""Unit tests for ``scripts/dalton/ops/prod/earnings_calendar_cutover.py``.

All DB, workspace-file, and Google Calendar doubles are constructed with ``create_autospec``.
"""

from __future__ import annotations

import copy
from datetime import UTC, date, datetime, timedelta
import importlib.util
import json
from pathlib import Path
import sys
from typing import Any
from unittest.mock import create_autospec
from urllib.parse import quote, unquote

from fastapi import HTTPException
import pytest

from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID
from src.dalton.database import user_integrations as integrations_db
from src.dalton.database.user_integrations import IntegrationRow, IntegrationStatus
from src.dalton.integrations import tracker_calendar as tc
from src.dalton.integrations.constants import (
    GOOGLE_SCOPE_CALENDAR_EVENTS,
    GOOGLE_SCOPE_CALENDAR_LIST_RO,
)
from src.dalton.integrations.google_calendar import (
    GoogleCalendarAPIError,
    GoogleCalendarMCPClient,
)
from src.dalton.services.user_integrations_oauth import FreshAccessToken
from src.server.app.workspace_files import crud as workspace_files_crud
from src.server.database import automation as auto_db
from src.server.database import workspace as ws_db
from src.server.database.home_workspace import get_home_workspace_id

REPO_ROOT = Path(__file__).resolve().parents[3]
RICHARD_ID = "991a99ad-8ff2-4bd8-bf08-e5963a248798"
LEGACY_AUTO_ID = "11111111-2222-3333-4444-555555555555"
EXISTING_PERSONAL_ID = "66666666-7777-8888-9999-aaaaaaaaaaaa"
CREATED_PERSONAL_ID = "bbbbbbbb-cccc-dddd-eeee-ffffffffffff"
OLD_WS_ID = "10101010-2020-3030-4040-505050505050"
HOME_WS_ID = get_home_workspace_id(RICHARD_ID)
CALENDAR_ID = "earnings-cal-richard@group.calendar.google.com"
AS_OF = date(2026, 12, 17)

# Capture real functions once so repeated patching within one test specs originals.
_ORIG_GET_AUTOMATION = auto_db.get_automation
_ORIG_UPDATE_AUTOMATION = auto_db.update_automation
_ORIG_CREATE_AUTOMATION = auto_db.create_automation
_ORIG_LIST_ALL_AUTOMATIONS = auto_db.list_all_automations
_ORIG_GET_WORKSPACE = ws_db.get_workspace
_ORIG_GET_CONNECTION = integrations_db.get_connection
_ORIG_ENSURE_FRESH_TOKEN = tc.ensure_fresh_access_token
_ORIG_READ_WS_FILE = workspace_files_crud.read_workspace_file
_ORIG_WRITE_WS_FILE = workspace_files_crud.write_workspace_file


def _load_cutover_module() -> Any:
    mod_name = "earnings_calendar_cutover_under_test"
    cached = sys.modules.get(mod_name)
    if cached is not None:
        return cached
    path = (
        REPO_ROOT
        / "scripts"
        / "dalton"
        / "ops"
        / "prod"
        / "earnings_calendar_cutover.py"
    )
    spec = importlib.util.spec_from_file_location(mod_name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _sample_legacy_watchlist() -> dict[str, Any]:
    """Realistic legacy ``state/richard-earnings/watchlist.json`` matching ``richard_earnings.py``."""
    return {
        "updated": "2026-12-12",
        "confirmed": [
            {
                "ticker": "META",
                "name": "Meta Platforms",
                "date": "2026-11-10",
                "timing": "AMC",
                "quarter": "Q3 2026",
                "calendar_event_id": "evt_meta_expired",
                "source": "https://investor.fb.com/events",
                "confidence": "high",
                "marked_at": "2026-10-18",
            },
            {
                "ticker": "MSFT",
                "name": "Microsoft",
                "date": "2026-12-17",
                "timing": "AMC",
                "quarter": "FQ2 FY2027",
                "calendar_event_id": "evt_msft_today",
                "source": "https://www.microsoft.com/en-us/investor",
                "confidence": "high",
                "marked_at": "2026-12-05",
            },
            {
                "ticker": "NVDA",
                "name": "NVIDIA",
                "date": "2026-12-22",
                "timing": "AMC",
                "quarter": "FQ4 FY2027",
                "calendar_event_id": "evt_nvda_future",
                "source": "https://investor.nvidia.com",
                "confidence": "high",
                "marked_at": "2026-12-12",
            },
            {
                "ticker": "AAPL",
                "name": "Apple",
                "date": "2027-01-29",
                "timing": "BMO",
                "quarter": "FQ1 FY2027",
                "calendar_event_id": "evt_aapl_future",
                "source": "https://investor.apple.com",
                "confidence": "high",
                "marked_at": "2026-12-12",
            },
        ],
        "pending": [
            {"ticker": "TSM", "name": "TSMC", "note": "下一期 Q1 2027"},
        ],
        "reported": [
            {
                "ticker": "ORCL",
                "name": "Oracle",
                "date": "2026-09-09",
                "timing": "AMC",
                "quarter": "FQ1 FY2027",
                "calendar_event_id": "evt_orcl_reported",
            }
        ],
        "pending_delete_event_ids": ["evt_del_stale_1"],
    }


def _make_integration_row(
    *,
    user_id: str = RICHARD_ID,
    calendar_id: str = CALENDAR_ID,
) -> IntegrationRow:
    now = datetime.now(UTC)
    scopes = f"{GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS}"
    return IntegrationRow(
        user_id=user_id,
        provider="google",
        service="calendar",
        oauth_client_id="123456-test.apps.googleusercontent.com",
        provider_account_id="sub-richard-1",
        provider_union_id=None,
        provider_email="richard@example.test",
        granted_scopes=scopes,
        auth_epoch=3,
        authorized_at=now,
        token_generation=1,
        status=IntegrationStatus.CONNECTED,
        refresh_inflight_gen=None,
        refresh_started_at=None,
        expires_at=now + timedelta(hours=1),
        last_refresh_at=now,
        needs_reauth_at=None,
        last_error_code=None,
        reauth_notified_at=None,
        preferences={
            "tracker_calendar_id": calendar_id,
            "calendar_write_authorized": True,
            "tracker_calendar_write_authorized": True,
        },
        has_access_token=True,
        has_refresh_token=True,
        created_at=now,
        updated_at=now,
        access_token="ya29.test-token",
        refresh_token="1//test-refresh",
    )


def _make_fresh_token() -> FreshAccessToken:
    now = datetime.now(UTC)
    return FreshAccessToken(
        access_token="ya29.fresh-test-token",
        provider="google",
        service="calendar",
        oauth_client_id="123456-test.apps.googleusercontent.com",
        provider_account_id="sub-richard-1",
        auth_epoch=3,
        token_generation=1,
        granted_scopes=f"{GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS}",
        expires_at=now + timedelta(hours=1),
        preferences={
            "tracker_calendar_id": CALENDAR_ID,
            "calendar_write_authorized": True,
            "tracker_calendar_write_authorized": True,
        },
    )


class _CutoverHarness:
    """In-memory DB, workspace files (live & DB mirror), and Google Calendar REST v3 harness."""

    def __init__(
        self,
        *,
        automations: list[dict[str, Any]],
        db_files: dict[tuple[str, str], dict[str, Any]] | None = None,
        live_files: dict[tuple[str, str], dict[str, Any]] | None = None,
        remote_events: dict[str, dict[str, Any]] | None = None,
        calendar_role: str = "owner",
        running_counts: dict[str, int] | None = None,
        home_status: str = "running",
        old_ws_status: str = "stopped",
        home_exists: bool = True,
    ) -> None:
        self.automations: dict[str, dict[str, Any]] = {
            str(row["automation_id"]): copy.deepcopy(row) for row in automations
        }
        self.db_files: dict[tuple[str, str], dict[str, Any]] = {
            k: copy.deepcopy(v) for k, v in (db_files or {}).items()
        }
        self.live_files: dict[tuple[str, str], dict[str, Any]] = {
            k: copy.deepcopy(v) for k, v in (live_files or {}).items()
        }
        self.remote_events: dict[str, dict[str, Any]] = {
            k: copy.deepcopy(v) for k, v in (remote_events or {}).items()
        }
        self.calendar_role = calendar_role
        self.running_counts: dict[str, int] = dict(running_counts or {})
        self.home_status = home_status
        self.old_ws_status = old_ws_status
        self.home_exists = home_exists
        self.rest_calls: list[dict[str, Any]] = []
        self.integration_row = _make_integration_row()
        self.fresh_token = _make_fresh_token()

        self.google_client = create_autospec(GoogleCalendarMCPClient, instance=True)
        self.google_client.list_calendars.side_effect = self._list_calendars
        self.google_client.call_rest.side_effect = self._call_rest
        self.google_client.call_mcp_tool.side_effect = AssertionError(
            "earnings cutover must use Calendar REST v3, not MCP"
        )

        self.get_automation = create_autospec(_ORIG_GET_AUTOMATION)
        self.get_automation.side_effect = self._get_automation

        self.update_automation = create_autospec(_ORIG_UPDATE_AUTOMATION)
        self.update_automation.side_effect = self._update_automation

        self.create_automation = create_autospec(_ORIG_CREATE_AUTOMATION)
        self.create_automation.side_effect = self._create_automation

        self.list_all_automations = create_autospec(_ORIG_LIST_ALL_AUTOMATIONS)
        self.list_all_automations.side_effect = self._list_all_automations

        self.get_workspace = create_autospec(_ORIG_GET_WORKSPACE)
        self.get_workspace.side_effect = self._get_workspace

        self.get_connection = create_autospec(_ORIG_GET_CONNECTION)
        self.get_connection.side_effect = self._get_connection

        self.ensure_fresh_access_token = create_autospec(_ORIG_ENSURE_FRESH_TOKEN)
        self.ensure_fresh_access_token.side_effect = self._ensure_fresh_access_token

        self.read_workspace_file = create_autospec(_ORIG_READ_WS_FILE)
        self.read_workspace_file.side_effect = self._read_workspace_file

        self.write_workspace_file = create_autospec(_ORIG_WRITE_WS_FILE)
        self.write_workspace_file.side_effect = self._write_workspace_file

    def install(self, monkeypatch: pytest.MonkeyPatch, cutover: Any) -> None:
        monkeypatch.setenv("DALTON_PROFILE", "everflow")
        monkeypatch.setenv("DALTON_TRACKER_CALENDAR_AUTOMATION_ID", LEGACY_AUTO_ID)
        monkeypatch.setattr(auto_db, "get_automation", self.get_automation)
        monkeypatch.setattr(auto_db, "update_automation", self.update_automation)
        monkeypatch.setattr(auto_db, "create_automation", self.create_automation)
        monkeypatch.setattr(auto_db, "list_all_automations", self.list_all_automations)
        monkeypatch.setattr(ws_db, "get_workspace", self.get_workspace)
        monkeypatch.setattr(integrations_db, "get_connection", self.get_connection)
        monkeypatch.setattr(
            tc, "ensure_fresh_access_token", self.ensure_fresh_access_token
        )
        monkeypatch.setattr(
            workspace_files_crud, "read_workspace_file", self.read_workspace_file
        )
        monkeypatch.setattr(
            workspace_files_crud, "write_workspace_file", self.write_workspace_file
        )

        orig_ensure = getattr(
            cutover,
            "_orig_ensure_ws_mgr_for_test",
            cutover._ensure_workspace_manager_for_live,
        )
        if not hasattr(cutover, "_orig_ensure_ws_mgr_for_test"):
            cutover._orig_ensure_ws_mgr_for_test = orig_ensure
        ensure_mgr = create_autospec(orig_ensure, return_value=None)
        monkeypatch.setattr(cutover, "_ensure_workspace_manager_for_live", ensure_mgr)

        orig_count = getattr(
            cutover.probe_mod,
            "_orig_count_running_for_test",
            cutover.probe_mod._count_running_executions,
        )
        if not hasattr(cutover.probe_mod, "_orig_count_running_for_test"):
            cutover.probe_mod._orig_count_running_for_test = orig_count
        count_running = create_autospec(orig_count)

        async def _count(ids: Any, *, conn: Any = None) -> int:
            return sum(self.running_counts.get(str(i), 0) for i in ids)

        count_running.side_effect = _count
        monkeypatch.setattr(
            cutover.probe_mod, "_count_running_executions", count_running
        )
        self.count_running = count_running

    def _ws_status(self, workspace_id: str) -> str:
        if workspace_id == HOME_WS_ID:
            return self.home_status
        return self.old_ws_status

    async def _list_calendars(self, *, access_token: str) -> list[dict[str, Any]]:
        return [
            {
                "calendar_id": CALENDAR_ID,
                "summary": "Earnings Tracker",
                "access_role": self.calendar_role,
                "primary": False,
            }
        ]

    async def _call_rest(
        self,
        *,
        access_token: str,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        lock_label: str | None = None,
    ) -> dict[str, Any]:
        verb = method.upper()
        self.rest_calls.append(
            {
                "method": verb,
                "path": path,
                "params": dict(params or {}),
                "json_body": copy.deepcopy(json_body),
            }
        )
        events_prefix = f"/calendars/{quote(CALENDAR_ID, safe='')}/events"
        if verb == "GET" and path == events_prefix:
            return {"items": list(copy.deepcopy(self.remote_events).values())[:1]}
        if path.startswith(events_prefix + "/"):
            eid = unquote(path[len(events_prefix) + 1 :])
            ev = self.remote_events.get(eid)
            if ev is None:
                raise GoogleCalendarAPIError(
                    "Not Found", status_code=404, error_code="404"
                )
            if verb == "GET":
                return copy.deepcopy(ev)
            if verb == "PATCH":
                if isinstance(json_body, dict) and "description" in json_body:
                    ev["description"] = json_body["description"]
                return copy.deepcopy(ev)
        raise AssertionError(f"Unexpected Google REST call: {verb} {path}")

    async def _get_automation(
        self,
        automation_id: str,
        user_id: str,
        *,
        computer_id: str | None = None,
        conn: Any = None,
    ) -> dict[str, Any] | None:
        row = self.automations.get(str(automation_id))
        if row is None or str(row.get("user_id")) != str(user_id):
            return None
        return copy.deepcopy(row)

    async def _list_all_automations(
        self,
        user_id: str,
        *,
        conn: Any = None,
    ) -> list[dict[str, Any]]:
        return [
            copy.deepcopy(r)
            for r in self.automations.values()
            if str(r.get("user_id")) == str(user_id)
        ]

    async def _update_automation(
        self,
        automation_id: str,
        user_id: str,
        *,
        conn: Any = None,
        **kwargs: Any,
    ) -> dict[str, Any] | None:
        row = self.automations.get(str(automation_id))
        if row is None or str(row.get("user_id")) != str(user_id):
            return None
        for key, val in kwargs.items():
            row[key] = copy.deepcopy(val)
        return copy.deepcopy(row)

    async def _create_automation(
        self,
        user_id: str,
        name: str,
        trigger_type: str,
        instruction: str,
        **kwargs: Any,
    ) -> dict[str, Any]:
        row = {
            "automation_id": CREATED_PERSONAL_ID,
            "user_id": user_id,
            "name": name,
            "trigger_type": trigger_type,
            "instruction": instruction,
            "status": kwargs.get("status", "active"),
            "scope": kwargs.get("scope", "personal"),
            "workspace_id": kwargs.get("workspace_id"),
            "cron_expression": kwargs.get("cron_expression"),
            "timezone": kwargs.get("timezone", "America/New_York"),
            "metadata": copy.deepcopy(kwargs.get("metadata") or {}),
        }
        self.automations[CREATED_PERSONAL_ID] = row
        return copy.deepcopy(row)

    async def _get_workspace(
        self,
        workspace_id: str,
        conn: Any = None,
        *,
        include_deleted: bool = False,
    ) -> dict[str, Any] | None:
        if workspace_id == HOME_WS_ID and self.home_exists:
            return {
                "workspace_id": HOME_WS_ID,
                "user_id": RICHARD_ID,
                "status": self.home_status,
            }
        if workspace_id == OLD_WS_ID:
            return {
                "workspace_id": OLD_WS_ID,
                "user_id": RICHARD_ID,
                "status": self.old_ws_status,
            }
        return None

    async def _get_connection(
        self,
        user_id: str,
        provider: str,
        service: str,
        *,
        decrypt_tokens: bool = False,
        conn: Any = None,
    ) -> IntegrationRow | None:
        if user_id == RICHARD_ID and provider == "google" and service == "calendar":
            return self.integration_row
        return None

    async def _ensure_fresh_access_token(
        self,
        user_id: str,
        provider: str,
        service: str,
        **kwargs: Any,
    ) -> FreshAccessToken:
        return self.fresh_token

    async def _read_workspace_file(
        self,
        workspace_id: str,
        x_user_id: str,
        path: str,
        offset: int = 0,
        limit: int = 2000,
        unlimited: bool = False,
        backup_ok: bool = False,
    ) -> dict[str, Any]:
        status = self._ws_status(workspace_id)
        store = self.live_files if status == "running" else self.db_files
        payload = store.get((workspace_id, path))
        if payload is None:
            raise HTTPException(status_code=404, detail="File not found")
        text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        return {
            "workspace_id": workspace_id,
            "path": path,
            "content": text,
            "source": "sandbox" if status == "running" else "database",
        }

    async def _write_workspace_file(
        self,
        workspace_id: str,
        x_user_id: str,
        path: str,
        body: Any,
    ) -> dict[str, Any]:
        if self._ws_status(workspace_id) != "running":
            raise HTTPException(status_code=409, detail="Workspace is not running")
        self.live_files[(workspace_id, path)] = json.loads(body.content)
        return {
            "workspace_id": workspace_id,
            "path": path,
            "size": len(body.content.encode()),
        }


def _default_remote_events() -> dict[str, dict[str, Any]]:
    return {
        "evt_msft_today": {
            "id": "evt_msft_today",
            "summary": "Microsoft (MSFT) Earnings — FQ2 FY2027 (AMC)",
            "description": "Scanned 2026-12-05\nSource: https://www.microsoft.com/en-us/investor",
            "start": {
                "dateTime": "2026-12-17T16:00:00-05:00",
                "timeZone": "America/New_York",
            },
            "end": {
                "dateTime": "2026-12-17T16:30:00-05:00",
                "timeZone": "America/New_York",
            },
        },
        "evt_nvda_future": {
            "id": "evt_nvda_future",
            "summary": "NVIDIA (NVDA) Earnings — FQ4 FY2027 (AMC)",
            "description": "Created by Dalton earnings tracker\nSource: https://investor.nvidia.com",
            "start": {
                "dateTime": "2026-12-22T16:00:00-05:00",
                "timeZone": "America/New_York",
            },
            "end": {
                "dateTime": "2026-12-22T16:30:00-05:00",
                "timeZone": "America/New_York",
            },
        },
        "evt_aapl_future": {
            "id": "evt_aapl_future",
            "summary": "Apple (AAPL) Earnings — FQ1 FY2027 (BMO)",
            "description": "扫描日期：2026-12-12",
            "start": {
                "dateTime": "2027-01-29T08:00:00-05:00",
                "timeZone": "America/New_York",
            },
            "end": {
                "dateTime": "2027-01-29T08:30:00-05:00",
                "timeZone": "America/New_York",
            },
        },
        "evt_del_stale_1": {
            "id": "evt_del_stale_1",
            "summary": "OldCo (OLD) Earnings — Q4 2026 (BMO)",
            "description": "Created by Dalton earnings tracker",
            "start": {
                "dateTime": "2026-12-30T08:00:00-05:00",
                "timeZone": "America/New_York",
            },
            "end": {
                "dateTime": "2026-12-30T08:30:00-05:00",
                "timeZone": "America/New_York",
            },
        },
    }


def _legacy_personal_row(*, status: str = "paused") -> dict[str, Any]:
    return {
        "automation_id": LEGACY_AUTO_ID,
        "user_id": RICHARD_ID,
        "name": "dalton-richard-earnings",
        "scope": "company",
        "status": status,
        "workspace_id": OLD_WS_ID,
        "cron_expression": "0 7 * * 6",
        "timezone": "America/New_York",
        "instruction": "读取并执行 dalton-richard-earnings 技能",
        "metadata": {
            "dalton_kind": "company_report",
            "watchlist_owner_user_id": RICHARD_ID,
            "report_profile": "richard-earnings",
        },
    }


def _legacy_company_row(*, status: str = "paused") -> dict[str, Any]:
    return {
        "automation_id": LEGACY_AUTO_ID,
        "user_id": COMPANY_SYSTEM_USER_ID,
        "name": "dalton-richard-earnings",
        "scope": "company",
        "status": status,
        "workspace_id": OLD_WS_ID,
        "cron_expression": "0 7 * * 6",
        "timezone": "America/New_York",
        "instruction": "读取并执行 dalton-richard-earnings 技能",
        "metadata": {
            "dalton_kind": "company_report",
            "watchlist_owner_user_id": RICHARD_ID,
            "report_profile": "richard-earnings",
        },
    }


def _existing_personal_row(*, status: str = "paused") -> dict[str, Any]:
    return {
        "automation_id": EXISTING_PERSONAL_ID,
        "user_id": RICHARD_ID,
        "name": tc.EARNINGS_CALENDAR_AUTOMATION_NAME,
        "scope": "personal",
        "status": status,
        "workspace_id": HOME_WS_ID,
        "cron_expression": "0 7 * * 6",
        "timezone": "America/New_York",
        "instruction": tc.EARNINGS_CALENDAR_FIXED_INSTRUCTION,
        "metadata": {
            "dalton_managed": True,
            tc.EARNINGS_CALENDAR_METADATA_KEY: {
                "provider": "google",
                "calendar_id": CALENDAR_ID,
                "tickers": [],
            },
        },
    }


@pytest.mark.asyncio
async def test_plan_runs_while_legacy_active_and_accepts_three_lists_without_pending_delete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cutover = _load_cutover_module()
    old_wl_rel = cutover.legacy_watchlist_rel()
    assert old_wl_rel == "state/richard-earnings/watchlist.json"

    # CLI no longer exposes local path override flags
    help_text = cutover.build_parser().format_help()
    assert "--target-watchlist" not in help_text
    assert "--old-watchlist" not in help_text
    assert "--home-workspace-dir" not in help_text

    harness = _CutoverHarness(
        automations=[_legacy_personal_row(status="active")],
        db_files={(OLD_WS_ID, old_wl_rel): _sample_legacy_watchlist()},
        remote_events=_default_remote_events(),
    )
    harness.install(monkeypatch, cutover)

    code, out = await cutover.run_plan(
        user_id=RICHARD_ID,
        google_client=harness.google_client,
        as_of_date=AS_OF,
    )

    assert code == 0
    assert out["ok"] is True
    assert out["ready_for_apply"] is False  # legacy still active
    assert out["legacy_automation"]["automation_id"] == LEGACY_AUTO_ID
    assert out["legacy_automation"]["workspace_id"] == OLD_WS_ID
    assert out["legacy_automation"]["watchlist_path"] == old_wl_rel
    assert out["target_automation"]["mode"] == "create_personal"
    assert out["target_automation"]["needs_create"] is True
    assert out["home_workspace"]["workspace_id"] == HOME_WS_ID
    assert out["home_workspace"]["running"] is True
    assert out["ledger"]["future_confirmed_event_ids"] == [
        "evt_msft_today",
        "evt_nvda_future",
        "evt_aapl_future",
    ]
    assert out["ledger"]["expired_confirmed_count"] == 1
    assert out["ledger"]["pending_delete_event_ids"] == ["evt_del_stale_1"]
    assert out["calendar"]["owner_verified"] is True
    assert out["calendar"]["unowned_remote_event_ids"] == []
    assert all(call["method"] == "GET" for call in harness.rest_calls)
    harness.google_client.call_mcp_tool.assert_not_called()

    # Legacy ledger with ONLY confirmed/pending/reported (no pending_delete_event_ids key) passes!
    three_lists_only = _sample_legacy_watchlist()
    three_lists_only.pop("pending_delete_event_ids")
    harness.db_files[(OLD_WS_ID, old_wl_rel)] = three_lists_only
    code3, out3 = await cutover.run_plan(
        user_id=RICHARD_ID,
        google_client=harness.google_client,
        as_of_date=AS_OF,
    )
    assert code3 == 0
    assert out3["ok"] is True
    assert out3["ledger"]["pending_delete_event_ids"] == []
    assert out3["ledger"]["target_event_ids"] == [
        "evt_msft_today",
        "evt_nvda_future",
        "evt_aapl_future",
    ]
    migrated3 = cutover.build_migrated_watchlist(
        three_lists_only,
        automation_id=CREATED_PERSONAL_ID,
        provider="google",
        calendar_id=CALENDAR_ID,
    )
    assert "pending_delete_event_ids" not in migrated3

    # Structurally valid ledger with zero future events passes cleanly.
    harness.db_files[(OLD_WS_ID, old_wl_rel)] = {
        "confirmed": [],
        "pending": [],
        "reported": [],
    }
    code_empty, out_empty = await cutover.run_plan(
        user_id=RICHARD_ID,
        google_client=harness.google_client,
        as_of_date=AS_OF,
    )
    assert code_empty == 0
    assert out_empty["ok"] is True
    assert out_empty["ledger"]["target_event_ids"] == []


@pytest.mark.asyncio
async def test_plan_rejects_wrapped_missing_required_or_bad_type_legacy_ledger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cutover = _load_cutover_module()
    old_wl_rel = cutover.legacy_watchlist_rel()

    wrapped = {"watchlist": _sample_legacy_watchlist()}
    missing_reported = _sample_legacy_watchlist()
    missing_reported.pop("reported")
    wrong_confirmed_type = _sample_legacy_watchlist()
    wrong_confirmed_type["confirmed"] = {"NVDA": "2026-12-22"}
    wrong_pending_del_type = _sample_legacy_watchlist()
    wrong_pending_del_type["pending_delete_event_ids"] = "evt_del_stale_1"

    for bad_ledger, expected_reason in (
        (wrapped, "legacy_watchlist_invalid:legacy_watchlist_missing_key:confirmed"),
        (
            missing_reported,
            "legacy_watchlist_invalid:legacy_watchlist_missing_key:reported",
        ),
        (
            wrong_confirmed_type,
            "legacy_watchlist_invalid:legacy_watchlist_invalid_type:confirmed",
        ),
        (
            wrong_pending_del_type,
            "legacy_watchlist_invalid:legacy_watchlist_invalid_type:pending_delete_event_ids",
        ),
    ):
        harness = _CutoverHarness(
            automations=[_legacy_company_row(status="paused")],
            db_files={(OLD_WS_ID, old_wl_rel): bad_ledger},
            remote_events=_default_remote_events(),
        )
        harness.install(monkeypatch, cutover)
        code, out = await cutover.run_plan(
            user_id=RICHARD_ID,
            google_client=harness.google_client,
            as_of_date=AS_OF,
        )
        assert code == 1
        assert out["ok"] is False
        assert expected_reason in out["reasons"]

    with pytest.raises(ValueError, match="legacy_watchlist_missing_key:reported"):
        cutover.build_migrated_watchlist(
            missing_reported,
            automation_id=CREATED_PERSONAL_ID,
            provider="google",
            calendar_id=CALENDAR_ID,
        )


@pytest.mark.asyncio
async def test_apply_and_verify_refuse_when_home_workspace_is_not_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cutover = _load_cutover_module()
    old_wl_rel = cutover.legacy_watchlist_rel()
    harness = _CutoverHarness(
        automations=[
            _legacy_company_row(status="paused"),
            _existing_personal_row(status="paused"),
        ],
        db_files={(OLD_WS_ID, old_wl_rel): _sample_legacy_watchlist()},
        remote_events=_default_remote_events(),
        home_status="stopped",
    )
    harness.install(monkeypatch, cutover)

    c_apply, o_apply = await cutover.run_apply(
        user_id=RICHARD_ID,
        confirm=True,
        google_client=harness.google_client,
        as_of_date=AS_OF,
    )
    assert c_apply == 1
    assert o_apply["ok"] is False
    assert o_apply["failed_step"] == "check_tasks_not_active_and_idle"
    assert o_apply["error"] == "home_workspace_not_running"
    assert "先在网页打开 Home 让它运行后再执行" in o_apply["message"]
    harness.create_automation.assert_not_called()
    harness.update_automation.assert_not_called()
    harness.write_workspace_file.assert_not_called()

    c_verify, o_verify = await cutover.run_verify(
        user_id=RICHARD_ID,
        google_client=harness.google_client,
    )
    assert c_verify == 1
    assert o_verify["ok"] is False
    assert o_verify["error"] == "home_workspace_not_running"
    assert "先在网页打开 Home 让它运行后再执行" in o_verify["message"]


@pytest.mark.asyncio
async def test_plan_rejects_unowned_event_missing_event_and_non_owner_calendar(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cutover = _load_cutover_module()
    old_wl_rel = cutover.legacy_watchlist_rel()
    events = _default_remote_events()
    events["evt_nvda_future"] = {
        "id": "evt_nvda_future",
        "summary": "Dinner with friends",
        "description": "Personal event — not created by tracker",
        "start": {
            "dateTime": "2026-12-22T19:00:00-05:00",
            "timeZone": "America/New_York",
        },
        "end": {
            "dateTime": "2026-12-22T20:00:00-05:00",
            "timeZone": "America/New_York",
        },
    }
    events.pop("evt_del_stale_1")

    harness = _CutoverHarness(
        automations=[_legacy_company_row(status="paused")],
        db_files={(OLD_WS_ID, old_wl_rel): _sample_legacy_watchlist()},
        remote_events=events,
        calendar_role="owner",
    )
    harness.install(monkeypatch, cutover)

    code, out = await cutover.run_plan(
        user_id=RICHARD_ID,
        google_client=harness.google_client,
        as_of_date=AS_OF,
    )
    assert code == 1
    assert out["ok"] is False
    assert out["calendar"]["missing_remote_event_ids"] == ["evt_del_stale_1"]
    assert out["calendar"]["unowned_remote_event_ids"] == ["evt_nvda_future"]
    assert "remote_events_missing:evt_del_stale_1" in out["reasons"]
    assert "remote_events_not_owned_by_legacy_tracker:evt_nvda_future" in out["reasons"]

    harness.calendar_role = "writer"
    code2, out2 = await cutover.run_plan(
        user_id=RICHARD_ID,
        google_client=harness.google_client,
        as_of_date=AS_OF,
    )
    assert code2 == 1
    assert "calendar_check_failed:calendar_not_owned" in out2["reasons"]


@pytest.mark.asyncio
async def test_plan_fails_when_reused_target_has_non_empty_ledger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cutover = _load_cutover_module()
    old_wl_rel = cutover.legacy_watchlist_rel()
    target_rel = cutover.target_watchlist_rel(EXISTING_PERSONAL_ID)
    own_personal_ledger = {
        "binding": {
            "automation_id": EXISTING_PERSONAL_ID,
            "provider": "google",
            "calendar_id": CALENDAR_ID,
        },
        "confirmed": [
            {
                "ticker": "GOOG",
                "name": "Alphabet",
                "date": "2027-02-02",
                "calendar_event_id": "evt_goog_personal",
            }
        ],
        "pending": [],
        "reported": [],
        "pending_delete_event_ids": [],
    }
    harness = _CutoverHarness(
        automations=[
            _legacy_company_row(status="paused"),
            _existing_personal_row(status="paused"),
        ],
        db_files={(OLD_WS_ID, old_wl_rel): _sample_legacy_watchlist()},
        live_files={(HOME_WS_ID, target_rel): own_personal_ledger},
        remote_events=_default_remote_events(),
        home_status="running",
    )
    harness.install(monkeypatch, cutover)

    code, out = await cutover.run_plan(
        user_id=RICHARD_ID,
        google_client=harness.google_client,
        as_of_date=AS_OF,
    )
    assert code == 1
    assert out["ok"] is False
    assert out["ledger"]["target_ledger_non_empty"] is True
    assert f"target_ledger_non_empty:{target_rel}" in out["reasons"]

    harness.live_files[(HOME_WS_ID, target_rel)] = {
        "confirmed": [],
        "pending": [],
        "reported": [],
    }
    code2, out2 = await cutover.run_plan(
        user_id=RICHARD_ID,
        google_client=harness.google_client,
        as_of_date=AS_OF,
    )
    assert code2 == 0
    assert out2["ok"] is True


@pytest.mark.asyncio
async def test_apply_disables_legacy_intact_creates_personal_and_writes_live_running_sandbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cutover = _load_cutover_module()
    old_wl_rel = cutover.legacy_watchlist_rel()
    orig_legacy = _legacy_personal_row(status="paused")
    before_events = _default_remote_events()

    harness = _CutoverHarness(
        automations=[orig_legacy],
        live_files={(OLD_WS_ID, old_wl_rel): _sample_legacy_watchlist()},
        remote_events=before_events,
        home_status="running",
        old_ws_status="running",
    )
    harness.install(monkeypatch, cutover)

    code, out = await cutover.run_apply(
        user_id=RICHARD_ID,
        confirm=True,
        google_client=harness.google_client,
        as_of_date=AS_OF,
    )

    assert code == 0
    assert out["ok"] is True
    assert out["target_automation_id"] == CREATED_PERSONAL_ID
    assert out["completed_steps"] == [
        "check_tasks_not_active_and_idle",
        "persist_target_automation",
        "backfill_event_markers",
        "copy_ledger_with_binding",
        "verify_remote_event_ids",
    ]

    # Legacy task was ONLY disabled — all other fields stay untouched
    legacy_after = harness.automations[LEGACY_AUTO_ID]
    assert legacy_after["status"] == "disabled"
    assert legacy_after["disable_reason"] == cutover.LEGACY_MIGRATED_DISABLE_REASON
    assert legacy_after["name"] == orig_legacy["name"]
    assert legacy_after["instruction"] == orig_legacy["instruction"]
    assert legacy_after["workspace_id"] == orig_legacy["workspace_id"]
    assert legacy_after["scope"] == orig_legacy["scope"]
    assert legacy_after["metadata"] == orig_legacy["metadata"]

    created = harness.automations[CREATED_PERSONAL_ID]
    assert created["name"] == tc.EARNINGS_CALENDAR_AUTOMATION_NAME
    assert created["scope"] == "personal"
    assert created["status"] == "paused"
    assert created["workspace_id"] == HOME_WS_ID
    assert created["instruction"] == tc.EARNINGS_CALENDAR_FIXED_INSTRUCTION

    patch_calls = [c for c in harness.rest_calls if c["method"] == "PATCH"]
    assert len(patch_calls) == 4
    assert all(
        c["params"] == {"sendUpdates": "none"}
        and set((c["json_body"] or {}).keys()) == {"description"}
        for c in patch_calls
    )
    assert all(
        c["method"] not in ("POST", "DELETE") for c in harness.rest_calls
    )
    harness.google_client.call_mcp_tool.assert_not_called()
    for eid, before_ev in before_events.items():
        after_ev = harness.remote_events[eid]
        assert after_ev["id"] == before_ev["id"]
        assert tc.is_earnings_calendar_event_for_automation(
            after_ev, automation_id=CREATED_PERSONAL_ID
        )

    target_rel = cutover.target_watchlist_rel(CREATED_PERSONAL_ID)
    assert out["step_results"]["copy_ledger_with_binding"]["storage"] == "live_sandbox"
    assert out["step_results"]["copy_ledger_with_binding"]["readback_verified"] is True
    harness.write_workspace_file.assert_awaited_once()
    assert harness.live_files[(HOME_WS_ID, target_rel)]["binding"]["automation_id"] == (
        CREATED_PERSONAL_ID
    )


@pytest.mark.asyncio
async def test_apply_enforces_both_tasks_idle_and_repeat_already_copied_verifies_readback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cutover = _load_cutover_module()
    old_wl_rel = cutover.legacy_watchlist_rel()

    h_active = _CutoverHarness(
        automations=[
            _legacy_company_row(status="paused"),
            _existing_personal_row(status="active"),
        ],
        db_files={(OLD_WS_ID, old_wl_rel): _sample_legacy_watchlist()},
        remote_events=_default_remote_events(),
        home_status="running",
    )
    h_active.install(monkeypatch, cutover)
    c_act, o_act = await cutover.run_apply(
        user_id=RICHARD_ID,
        confirm=True,
        google_client=h_active.google_client,
        as_of_date=AS_OF,
    )
    assert c_act == 1
    assert o_act["failed_step"] == "check_tasks_not_active_and_idle"
    assert "target_automation_still_active" in o_act["reasons"]

    h_active.automations[EXISTING_PERSONAL_ID]["status"] = "paused"
    h_active.running_counts[EXISTING_PERSONAL_ID] = 1
    c_run, o_run = await cutover.run_apply(
        user_id=RICHARD_ID,
        confirm=True,
        google_client=h_active.google_client,
        as_of_date=AS_OF,
    )
    assert c_run == 1
    assert o_run["failed_step"] == "check_tasks_not_active_and_idle"
    assert "target_automation_has_inflight_executions:1" in o_run["reasons"]

    # Both paused & idle -> reuses existing personal task, writes live Home sandbox
    h_active.running_counts[EXISTING_PERSONAL_ID] = 0
    c1, o1 = await cutover.run_apply(
        user_id=RICHARD_ID,
        confirm=True,
        google_client=h_active.google_client,
        as_of_date=AS_OF,
    )
    assert c1 == 0
    assert o1["ok"] is True
    assert o1["target_automation_id"] == EXISTING_PERSONAL_ID
    assert o1["step_results"]["copy_ledger_with_binding"]["readback_verified"] is True
    h_active.create_automation.assert_not_called()
    h_active.write_workspace_file.assert_awaited_once()

    # Repeat apply -> already_copied still performs a live read-back and sets readback_verified=True
    h_active.rest_calls.clear()
    h_active.update_automation.reset_mock()
    h_active.write_workspace_file.reset_mock()
    h_active.read_workspace_file.reset_mock()
    c2, o2 = await cutover.run_apply(
        user_id=RICHARD_ID,
        confirm=True,
        google_client=h_active.google_client,
        as_of_date=AS_OF,
    )
    assert c2 == 0
    assert o2["ok"] is True
    assert o2["step_results"]["persist_target_automation"]["status"] == "skipped"
    assert o2["step_results"]["backfill_event_markers"]["status"] == "skipped"
    assert o2["step_results"]["copy_ledger_with_binding"]["status"] == "skipped"
    assert o2["step_results"]["copy_ledger_with_binding"]["reason"] == "already_copied"
    assert o2["step_results"]["copy_ledger_with_binding"]["readback_verified"] is True
    h_active.create_automation.assert_not_called()
    h_active.update_automation.assert_not_called()
    h_active.write_workspace_file.assert_not_called()
    # At least two live reads (backup_ok=False) of the target ledger during Step 4 (check + readback)
    live_target_reads = [
        call
        for call in h_active.read_workspace_file.await_args_list
        if call.kwargs.get("workspace_id") == HOME_WS_ID
        and call.kwargs.get("backup_ok") is False
    ]
    assert len(live_target_reads) >= 2
    assert all(c["method"] == "GET" for c in h_active.rest_calls)


@pytest.mark.asyncio
async def test_apply_backfill_fails_midway_then_retry_resumes_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cutover = _load_cutover_module()
    old_wl_rel = cutover.legacy_watchlist_rel()
    harness = _CutoverHarness(
        automations=[_legacy_personal_row(status="paused")],
        db_files={(OLD_WS_ID, old_wl_rel): _sample_legacy_watchlist()},
        remote_events=_default_remote_events(),
        home_status="running",
    )
    harness.install(monkeypatch, cutover)

    orig_call = harness._call_rest
    patch_seen = 0

    async def _fail_second_patch(**kwargs: Any) -> dict[str, Any]:
        nonlocal patch_seen
        if str(kwargs.get("method") or "").upper() == "PATCH":
            patch_seen += 1
            if patch_seen == 2:
                raise GoogleCalendarAPIError("transient 503", status_code=503)
        return await orig_call(**kwargs)

    harness.google_client.call_rest.side_effect = _fail_second_patch

    c1, o1 = await cutover.run_apply(
        user_id=RICHARD_ID,
        confirm=True,
        google_client=harness.google_client,
        as_of_date=AS_OF,
    )
    assert c1 == 1
    assert o1["ok"] is False
    assert o1["failed_step"] == "backfill_event_markers"
    assert o1["completed_steps"] == [
        "check_tasks_not_active_and_idle",
        "persist_target_automation",
    ]
    assert o1["step_results"]["backfill_event_markers"]["updated_event_ids"] == [
        "evt_msft_today"
    ]
    assert (
        o1["step_results"]["backfill_event_markers"]["failed_event_id"]
        == "evt_nvda_future"
    )
    harness.write_workspace_file.assert_not_called()

    harness.google_client.call_rest.side_effect = orig_call
    harness.create_automation.reset_mock()
    harness.update_automation.reset_mock()

    c2, o2 = await cutover.run_apply(
        user_id=RICHARD_ID,
        confirm=True,
        google_client=harness.google_client,
        as_of_date=AS_OF,
    )
    assert c2 == 0
    assert o2["ok"] is True
    assert o2["target_automation_id"] == CREATED_PERSONAL_ID
    assert o2["step_results"]["persist_target_automation"]["status"] == "skipped"
    assert o2["step_results"]["backfill_event_markers"]["skipped_event_ids"] == [
        "evt_msft_today"
    ]
    assert o2["step_results"]["backfill_event_markers"]["updated_event_ids"] == [
        "evt_nvda_future",
        "evt_aapl_future",
        "evt_del_stale_1",
    ]
    assert o2["step_results"]["copy_ledger_with_binding"]["status"] == "done"
    assert o2["step_results"]["copy_ledger_with_binding"]["readback_verified"] is True
    assert (
        o2["step_results"]["verify_remote_event_ids"]["all_owned_by_target_automation"]
        is True
    )
    harness.create_automation.assert_not_called()
    harness.update_automation.assert_not_called()


@pytest.mark.asyncio
async def test_apply_stops_on_confirm_db_readback_or_ownership_verify_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cutover = _load_cutover_module()
    old_wl_rel = cutover.legacy_watchlist_rel()

    c0, o0 = await cutover.run_apply(user_id=RICHARD_ID, confirm=False)
    assert c0 == 1
    assert o0["failed_step"] == "confirm"
    assert o0["completed_steps"] == []

    h_db = _CutoverHarness(
        automations=[_legacy_company_row(status="paused")],
        db_files={(OLD_WS_ID, old_wl_rel): _sample_legacy_watchlist()},
        remote_events=_default_remote_events(),
        home_status="running",
    )
    h_db.install(monkeypatch, cutover)
    h_db.create_automation.side_effect = RuntimeError("db_boom")
    c_db, o_db = await cutover.run_apply(
        user_id=RICHARD_ID,
        confirm=True,
        google_client=h_db.google_client,
        as_of_date=AS_OF,
    )
    assert c_db == 1
    assert o_db["failed_step"] == "persist_target_automation"
    assert o_db["completed_steps"] == ["check_tasks_not_active_and_idle"]

    h_rb = _CutoverHarness(
        automations=[_legacy_company_row(status="paused")],
        db_files={(OLD_WS_ID, old_wl_rel): _sample_legacy_watchlist()},
        remote_events=_default_remote_events(),
        home_status="running",
    )
    h_rb.install(monkeypatch, cutover)

    async def _corrupt_write(
        workspace_id: str, x_user_id: str, path: str, body: Any
    ) -> dict[str, Any]:
        h_rb.live_files[(workspace_id, path)] = {"corrupted": True}
        return {"workspace_id": workspace_id, "path": path, "size": 20}

    h_rb.write_workspace_file.side_effect = _corrupt_write
    c_rb, o_rb = await cutover.run_apply(
        user_id=RICHARD_ID,
        confirm=True,
        google_client=h_rb.google_client,
        as_of_date=AS_OF,
    )
    assert c_rb == 1
    assert o_rb["failed_step"] == "copy_ledger_with_binding"
    assert "ledger_readback_mismatch" in o_rb["error"]
    assert o_rb["completed_steps"] == [
        "check_tasks_not_active_and_idle",
        "persist_target_automation",
        "backfill_event_markers",
    ]

    h_v = _CutoverHarness(
        automations=[_legacy_company_row(status="paused")],
        db_files={(OLD_WS_ID, old_wl_rel): _sample_legacy_watchlist()},
        remote_events=_default_remote_events(),
        home_status="running",
    )
    h_v.install(monkeypatch, cutover)
    orig_write = h_v._write_workspace_file

    async def _strip_title_after_copy(
        workspace_id: str, x_user_id: str, path: str, body: Any
    ) -> dict[str, Any]:
        res = await orig_write(workspace_id, x_user_id, path, body)
        h_v.remote_events["evt_aapl_future"]["summary"] = "Tampered summary"
        return res

    h_v.write_workspace_file.side_effect = _strip_title_after_copy
    c_v, o_v = await cutover.run_apply(
        user_id=RICHARD_ID,
        confirm=True,
        google_client=h_v.google_client,
        as_of_date=AS_OF,
    )
    assert c_v == 1
    assert o_v["failed_step"] == "verify_remote_event_ids"
    assert o_v["step_results"]["verify_remote_event_ids"]["unowned_event_ids"] == [
        "evt_aapl_future"
    ]


@pytest.mark.asyncio
async def test_verify_reuses_backend_readonly_check_and_reads_live_sandbox_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cutover = _load_cutover_module()
    target_rel = cutover.target_watchlist_rel(EXISTING_PERSONAL_ID)
    migrated_ledger = cutover.build_migrated_watchlist(
        _sample_legacy_watchlist(),
        automation_id=EXISTING_PERSONAL_ID,
        provider="google",
        calendar_id=CALENDAR_ID,
        provider_account_id="sub-richard-1",
    )
    harness = _CutoverHarness(
        automations=[_existing_personal_row(status="paused")],
        live_files={(HOME_WS_ID, target_rel): migrated_ledger},
        remote_events=_default_remote_events(),
        home_status="running",
    )
    harness.install(monkeypatch, cutover)

    code, out = await cutover.run_verify(
        user_id=RICHARD_ID,
        google_client=harness.google_client,
    )

    assert code == 0
    assert out["ok"] is True
    assert out["ledger"]["ok"] is True
    assert out["connectivity_check"]["ok"] is True
    assert out["connectivity_check"]["mode"] == "check"
    assert out["connectivity_check"]["calendar_ok"] is True
    assert out["connectivity_check"]["automation_id"] == EXISTING_PERSONAL_ID
    assert [(c["method"], c["path"]) for c in harness.rest_calls] == [
        ("GET", f"/calendars/{quote(CALENDAR_ID, safe='')}/events")
    ]
    assert harness.rest_calls[0]["params"]["singleEvents"] == "true"
    harness.google_client.call_mcp_tool.assert_not_called()
    harness.read_workspace_file.assert_awaited_once()
    assert harness.read_workspace_file.await_args.kwargs["backup_ok"] is False

    criteria = out["first_run_pass_criteria"]
    assert any(
        p.endswith("sync_result.json")
        for p in criteria["with_changes"]["expected_files"]
    )
    assert any(
        p.endswith("commit.json") for p in criteria["with_changes"]["expected_files"]
    )
    assert any(
        p.endswith("commit.json") for p in criteria["without_changes"]["expected_files"]
    )
    assert any(
        p.endswith("sync_result.json")
        for p in criteria["without_changes"]["absent_files_ok"]
    )


@pytest.mark.asyncio
async def test_sandbox_only_read_rejects_database_mirror_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cutover = _load_cutover_module()

    async def _mirror_answer(**kwargs: Any) -> dict[str, Any]:
        return {"path": kwargs["path"], "content": "{}\n", "source": "database"}

    stub = create_autospec(_ORIG_READ_WS_FILE, side_effect=_mirror_answer)
    monkeypatch.setattr(workspace_files_crud, "read_workspace_file", stub)
    stopped = {"status": "stopped"}

    with pytest.raises(RuntimeError, match="database mirror"):
        await cutover._read_workspace_json(
            "ws1",
            "a.json",
            owner_user_id=RICHARD_ID,
            workspace=stopped,
            backup_ok=False,
        )
    assert (
        await cutover._read_workspace_json(
            "ws1", "a.json", owner_user_id=RICHARD_ID, workspace=stopped, backup_ok=True
        )
        == {}
    )
