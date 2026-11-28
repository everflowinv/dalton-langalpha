"""Dedicated earnings tracker calendar service: official MCP mapping and legacy bridge relay (§5.3).

Never logs OAuth tokens, bridge tokens, calendar IDs, or event contents.
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
import json
import logging
import os
from pathlib import PurePosixPath
import re
import shlex
import time
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from psycopg.rows import dict_row

from src.dalton.capabilities import CapabilityId, has_capability
from src.dalton.database import user_integrations as integrations_db
from src.dalton.database.user_integrations import PurgeLedgerRow, TriggerReason
from src.dalton.deployment_credentials.catalog import (
    GOOGLE_OAUTH_CLIENT_ID_KEY,
    GOOGLE_OAUTH_CLIENT_SECRET_KEY,
)
from src.dalton.deployment_credentials.snapshot import get_credential_group
from src.dalton.database.automation_reports import (
    _clean_identity,
    _early_identity_code,
    _identity_code,
    lock_report_execution,
)
from src.dalton.integrations.constants import (
    GOOGLE_CALENDAR_MIN_SCOPES,
    GOOGLE_CALENDAR_WRITE_SCOPES,
    is_google_calendar_write_scope,
    scope_satisfied,
)
from src.dalton.integrations.google_calendar import (
    GoogleCalendarAPIError,
    GoogleCalendarClientProtocol,
    GoogleMCPElicitationRequired,
    build_google_list_events_args,
    format_local_datetime_for_tz,
    get_google_calendar_client,
)
from src.dalton.integrations.lock_guard import assert_no_advisory_lock_held
from src.dalton.integrations.oauth_clients import (
    GoogleOAuthClientProtocol,
    get_google_oauth_client,
)
from src.dalton.services.user_integrations_oauth import (
    PersonalIntegrationError,
    ensure_fresh_access_token,
)
from src.dalton.settings import (
    get_dalton_bridge_admin_token,
    get_dalton_bridge_base_url,
    get_tracker_calendar_automation_id,
    get_tracker_calendar_owner_id,
)
from src.server.database.pool import get_db_connection

logger = logging.getLogger(__name__)

TRACKER_DEFAULT_TIMEZONE = "America/New_York"
TRACKER_ALLOWED_OPERATIONS: frozenset[str] = frozenset(
    {"list_events", "insert_event", "delete_event", "health_check"}
)
TRACKER_WRITE_OPERATIONS: frozenset[str] = frozenset({"insert_event", "delete_event"})

TRACKER_WRITE_SCOPE_MISSING_CODE = "tracker_calendar_write_scope_missing"
TRACKER_WRITE_SCOPE_MISSING_MESSAGE = (
    "财报日历写入需要日历写权限，会随第 2 批开放；当前请保持 legacy_gws"
)

TRACKER_GCAL_MARKER = "Created by Dalton earnings tracker"
TRACKER_GCAL_OLD_MARKERS: tuple[str, ...] = ("Scanned ", "扫描日期：")
TRACKER_GCAL_SUMMARY_MAX = 300
TRACKER_GCAL_DESCRIPTION_MAX = 8000
TRACKER_GCAL_DEFAULT_LIMIT = 50
TRACKER_GCAL_MAX_LIMIT = 250
TRACKER_GCAL_MAX_WINDOW = timedelta(days=400)

TRACKER_GCAL_QUERY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
TRACKER_GCAL_EVENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{5,128}$")
TRACKER_GCAL_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TRACKER_GCAL_TRACKER_SUMMARY_RE = re.compile(r"^.+ \([A-Z0-9.]+\) Earnings — ")
_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)

_COMMON_KEYS = frozenset({"route", "operation", "timeout", "mode"})
_OP_KEYS: dict[str, frozenset[str]] = {
    "list_events": frozenset({"query", "time_min", "time_max", "limit"}),
    "insert_event": frozenset({"summary", "description", "start", "end"}),
    "delete_event": frozenset({"event_id"}),
    "health_check": frozenset(),
}

_HINT_WINDOW = "time_min 到 time_max 的窗口不能超过 400 天。"
_HINT_ORDER = "time_min 必须早于 time_max。"
_HINT_TIME = "time_min 和 time_max 需为 YYYY-MM-DD 或带时区的 ISO 时间。"
_HINT_SHAPE = 'start 和 end 只能是 {"date": "YYYY-MM-DD"} 或 {"dateTime", "timeZone"}。'
_HINT_WHEN_ORDER = "end 必须晚于 start。"
_HINT_REFUSED = "该事件不是财报跟踪事件，已拒绝删除。"
_HINT_NOT_FOUND = "日历里没有这个事件。"
_HINT_QUERY = "query 只能是单个 ticker 或短串。"
_HINT_LIMIT = "limit 只能是 1 到 250 的整数。"
_HINT_SUMMARY = "summary 只能是 1 到 300 个字符的字符串。"
_HINT_SUMMARY_FORMAT = "summary 必须是「名称 (代码) Earnings — 」这种财报跟踪标题。"
_HINT_DESCRIPTION = "description 只能是不超过 8000 个字符的字符串。"
_HINT_EVENT_ID = "event_id 只能是 5 到 128 位字母、数字、下划线或连字符。"
_HINT_CALENDAR_UNCONFIGURED = "财报跟踪子日历未配置。"

LEGACY_GWS_BRIDGE_PATH = "/internal/tracker-calendar/legacy-gws"
LEGACY_GWS_MAX_TIMEOUT_S = 25.0


# ---------------------------------------------------------------------------
# Shared gcal contract helpers (parity with researchdata_bridge._gcal_*)
# ---------------------------------------------------------------------------


def _gcal_failure(
    status: str,
    error_code: str,
    hint: str,
    category: str,
    *,
    error: str | None = None,
    data: Any = None,
) -> dict[str, Any]:
    return {
        "ok": False,
        "status": status,
        "error_code": error_code,
        "error_category": category,
        "error": error or hint,
        "hint": hint,
        "_gcal_hint": hint,
        "data": data,
    }


def _gcal_param_error(hint: str, *, error_code: str = "invalid_arguments") -> dict[str, Any]:
    return _gcal_failure("invalid_arguments", error_code, hint, "参数错误")


def with_tracker_marker(description: str) -> str:
    """Append the canonical Dalton earnings tracker marker line if absent."""
    text = description.rstrip()
    lines = text.splitlines()
    if lines and lines[-1].strip() == TRACKER_GCAL_MARKER:
        return text
    if not text:
        return TRACKER_GCAL_MARKER
    return f"{text}\n{TRACKER_GCAL_MARKER}"


def is_tracker_event(event: Mapping[str, Any]) -> bool:
    """Return True iff ``event`` matches Dalton's managed earnings tracker signature (§5.3)."""
    summary = event.get("summary") if isinstance(event.get("summary"), str) else ""
    description = event.get("description") if isinstance(event.get("description"), str) else ""
    if TRACKER_GCAL_TRACKER_SUMMARY_RE.match(summary) is None:
        return False
    if TRACKER_GCAL_MARKER in description:
        return True
    return any(marker in description for marker in TRACKER_GCAL_OLD_MARKERS)


def _copy_when(value: Any) -> dict[str, str] | None:
    if not isinstance(value, Mapping):
        return None
    if isinstance(value.get("date"), str):
        return {"date": value["date"]}
    copied: dict[str, str] = {}
    if isinstance(value.get("dateTime"), str):
        copied["dateTime"] = value["dateTime"]
    if isinstance(value.get("timeZone"), str):
        copied["timeZone"] = value["timeZone"]
    return copied or None


def normalize_tracker_event(raw: Any) -> dict[str, Any] | None:
    """Normalize an official Calendar MCP event to the ``route='gcal'`` 5-field contract."""
    if not isinstance(raw, Mapping):
        return None
    event_id = raw.get("id") or raw.get("eventId")
    if not isinstance(event_id, str) or not event_id.strip():
        return None
    summary = raw.get("summary") if isinstance(raw.get("summary"), str) else ""
    description = raw.get("description") if isinstance(raw.get("description"), str) else ""
    start = _copy_when(raw.get("start"))
    if start is None and isinstance(raw.get("startTime"), str):
        st = raw["startTime"]
        if TRACKER_GCAL_DATE_RE.fullmatch(st):
            start = {"date": st}
        else:
            start = {"dateTime": st}
            if isinstance(raw.get("timeZone"), str) and raw["timeZone"].strip():
                start["timeZone"] = raw["timeZone"].strip()
    end = _copy_when(raw.get("end"))
    if end is None and isinstance(raw.get("endTime"), str):
        et = raw["endTime"]
        if TRACKER_GCAL_DATE_RE.fullmatch(et):
            end = {"date": et}
        else:
            end = {"dateTime": et}
            if isinstance(raw.get("timeZone"), str) and raw["timeZone"].strip():
                end["timeZone"] = raw["timeZone"].strip()
    return {
        "id": event_id.strip(),
        "summary": summary,
        "description": description,
        "start": start,
        "end": end,
    }


def parse_scope_tokens(scopes: str | Collection[str] | None) -> list[str]:
    if not scopes:
        return []
    if isinstance(scopes, str):
        raw_items = scopes.replace(",", " ").split()
    else:
        raw_items = [str(s) for s in scopes]
    seen: set[str] = set()
    out: list[str] = []
    for item in raw_items:
        cleaned = item.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return out


def has_tracker_write_scope(scopes: str | Collection[str] | None) -> bool:
    """Return True if granted scopes include Google Calendar write permission."""
    tokens = parse_scope_tokens(scopes)
    return any(
        s in GOOGLE_CALENDAR_WRITE_SCOPES or is_google_calendar_write_scope(s)
        for s in tokens
    )


def resolve_tracker_calendar_target_id(
    conn_row: Any | None = None,
    *,
    env_calendar_id: str | None = None,
) -> str:
    """Resolve the authoritative Google Calendar ID for tracker calendar operations.

    Priority:
      1. ``conn_row.preferences['tracker_calendar_id']`` when an integration row is supplied
      2. ``env_calendar_id`` (explicit env override for tests) or ``DALTON_GCAL_CALENDAR_ID``
    """
    if conn_row is not None:
        prefs = getattr(conn_row, "preferences", None)
        if isinstance(prefs, Mapping):
            pref_cal = str(prefs.get("tracker_calendar_id") or "").strip()
            if pref_cal:
                return pref_cal
    if env_calendar_id is not None:
        return str(env_calendar_id).strip()
    return os.getenv("DALTON_GCAL_CALENDAR_ID", "").strip()


def has_tracker_read_scope(scopes: str | Collection[str] | None) -> bool:
    """Return True if granted scopes satisfy minimum read-only Google Calendar access."""
    tokens = parse_scope_tokens(scopes)
    return all(scope_satisfied(req, tokens) for req in GOOGLE_CALENDAR_MIN_SCOPES)


def _reject_extras(operation: str, arguments: Mapping[str, Any]) -> dict[str, Any] | None:
    allowed = _COMMON_KEYS | _OP_KEYS.get(operation, frozenset())
    unknown = sorted(
        key for key, value in arguments.items() if value is not None and key not in allowed
    )
    if not unknown:
        return None
    return _gcal_param_error(f"本操作不接受参数 {unknown}。", error_code="unknown_parameters")


def _parse_bound(value: Any) -> tuple[datetime, str]:
    if not isinstance(value, str):
        raise ValueError("bad time")
    text = value.strip()
    if TRACKER_GCAL_DATE_RE.fullmatch(text):
        parsed = datetime.fromisoformat(text).replace(tzinfo=UTC)
        return parsed, f"{text}T00:00:00Z"
    probe = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(probe)
    except ValueError as exc:
        raise ValueError("bad time") from exc
    if parsed.tzinfo is None:
        raise ValueError("naive")
    return parsed.astimezone(UTC), text


def _parse_limit(value: Any) -> int:
    if value is None:
        return TRACKER_GCAL_DEFAULT_LIMIT
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("bad limit")
    if value < 1 or value > TRACKER_GCAL_MAX_LIMIT:
        raise ValueError("bad limit")
    return value


def _parse_when(value: Any) -> dict[str, str]:
    if not isinstance(value, Mapping):
        raise ValueError("shape")
    keys = set(value.keys())
    if keys == {"date"}:
        day = value.get("date")
        if not isinstance(day, str) or TRACKER_GCAL_DATE_RE.fullmatch(day) is None:
            raise ValueError("shape")
        date.fromisoformat(day)
        return {"date": day}
    if keys == {"dateTime", "timeZone"}:
        stamp = value.get("dateTime")
        zone = value.get("timeZone")
        if not isinstance(stamp, str) or not stamp.strip():
            raise ValueError("shape")
        if not isinstance(zone, str) or not zone.strip():
            raise ValueError("shape")
        probe = stamp[:-1] + "+00:00" if stamp.endswith("Z") else stamp
        try:
            datetime.fromisoformat(probe)
            ZoneInfo(zone)
        except (KeyError, ValueError) as exc:
            raise ValueError("shape") from exc
        return {"dateTime": stamp, "timeZone": zone}
    raise ValueError("shape")


def _when_stamp(value: Mapping[str, str]) -> datetime:
    stamp = value["dateTime"]
    probe = stamp[:-1] + "+00:00" if stamp.endswith("Z") else stamp
    parsed = datetime.fromisoformat(probe)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ZoneInfo(value["timeZone"]))
    return parsed


def _when_before(start: Mapping[str, str], end: Mapping[str, str]) -> bool:
    if "date" in start or "date" in end:
        if "date" not in start or "date" not in end:
            raise ValueError("shape")
        return date.fromisoformat(start["date"]) < date.fromisoformat(end["date"])
    return _when_stamp(start) < _when_stamp(end)


# ---------------------------------------------------------------------------
# PostgreSQL automation execution authorization (§5.3(3))
# ---------------------------------------------------------------------------


def is_valid_tracker_automation_id(value: str | None) -> bool:
    """Return True iff ``value`` is a non-empty canonical UUID string."""
    cleaned = str(value or "").strip()
    return bool(cleaned and _UUID_RE.fullmatch(cleaned))


async def authorize_tracker_calendar_execution(
    *,
    user_id: str,
    workspace_id: str,
    thread_id: str,
    run_id: str,
    automation_id: str,
    execution_id: str,
    expected_automation_id: str | None = None,
    conn: Any = None,
) -> dict[str, Any]:
    """Verify the 6-tuple caller identity matches a live ``running`` tracker automation execution."""
    configured_auto_id = (
        str(expected_automation_id).strip()
        if expected_automation_id is not None
        else str(get_tracker_calendar_automation_id() or "").strip()
    )
    if not is_valid_tracker_automation_id(configured_auto_id):
        return {"ok": False, "code": "tracker_automation_not_configured"}

    identity = _clean_identity(
        user_id=user_id,
        workspace_id=workspace_id,
        thread_id=thread_id,
        run_id=run_id,
        automation_id=automation_id,
        execution_id=execution_id,
    )
    early = _early_identity_code(identity)
    if early:
        return {"ok": False, "code": early}
    if not _UUID_RE.fullmatch(identity["automation_id"]):
        return {"ok": False, "code": "not_automation_run"}

    if identity["automation_id"].lower() != configured_auto_id.lower():
        return {"ok": False, "code": "automation_mismatch"}

    async with get_db_connection(conn) as owned:
        async with owned.transaction():
            async with owned.cursor(row_factory=dict_row) as cur:
                row = await lock_report_execution(
                    cur,
                    identity["execution_id"],
                    for_update=False,
                )
                code = _identity_code(row, identity)
                if code:
                    return {"ok": False, "code": code}
                assert row is not None
                row_auto = str(row.get("automation_id") or "").strip().lower()
                if row_auto != configured_auto_id.lower():
                    return {"ok": False, "code": "automation_mismatch"}
                return {"ok": True, "code": "ok"}


# ---------------------------------------------------------------------------
# Official Google Calendar MCP executor (§5.3)
# ---------------------------------------------------------------------------


def _extract_mcp_events(raw: Mapping[str, Any]) -> tuple[list[Mapping[str, Any]], str | None]:
    events = raw.get("events")
    if not isinstance(events, list):
        events = raw.get("items")
    if not isinstance(events, list):
        events = []
    next_token = raw.get("nextPageToken")
    next_str = str(next_token).strip() if isinstance(next_token, str) and next_token.strip() else None
    return [ev for ev in events if isinstance(ev, Mapping)], next_str


def _extract_mcp_single_event(raw: Mapping[str, Any]) -> Mapping[str, Any] | None:
    if isinstance(raw.get("event"), Mapping):
        return raw["event"]
    if isinstance(raw.get("data"), Mapping) and (
        raw["data"].get("id") or raw["data"].get("eventId")
    ):
        return raw["data"]
    if raw.get("id") or raw.get("eventId"):
        return raw
    return None


async def execute_tracker_calendar_official_mcp(
    *,
    owner_id: str,
    operation: str,
    arguments: Mapping[str, Any],
    google_client: GoogleCalendarClientProtocol | None = None,
    oauth_client: GoogleOAuthClientProtocol | None = None,
    now_et: datetime | None = None,
) -> tuple[dict[str, Any], str]:
    """Execute one tracker calendar operation via Google official Calendar MCP.

    Returns ``(payload, calendar_id)`` where ``payload`` matches ``_gcal_run``'s contract.
    """
    if operation not in TRACKER_ALLOWED_OPERATIONS:
        return (
            _gcal_param_error(
                "gcal 只提供 list_events、insert_event、delete_event、health_check。",
                error_code="invalid_operation",
            ),
            "",
        )

    extra_err = _reject_extras(operation, arguments)
    if extra_err is not None:
        return extra_err, ""

    # Pre-check owner connection & granted scopes BEFORE any token refresh or upstream call.
    conn_row = await integrations_db.get_connection(
        owner_id, "google", "calendar", decrypt_tokens=False
    )
    if conn_row is None:
        if operation == "health_check":
            return (
                _gcal_failure(
                    "not_connected",
                    "tracker_calendar_not_connected",
                    "财报属主尚未连接 Google 日历。",
                    "权限或额度",
                    data={"calendar_ok": False, "backend": "official_mcp"},
                ),
                "",
            )
        return (
            _gcal_failure(
                "not_connected",
                "tracker_calendar_not_connected",
                "财报属主尚未连接 Google 日历。",
                "权限或额度",
            ),
            "",
        )

    prefs = dict(conn_row.preferences or {})
    calendar_id = resolve_tracker_calendar_target_id(conn_row)
    tz_name = str(prefs.get("tracker_calendar_time_zone") or "").strip() or TRACKER_DEFAULT_TIMEZONE
    try:
        ZoneInfo(tz_name)
    except Exception:
        tz_name = TRACKER_DEFAULT_TIMEZONE

    # Decision #2: write operations under official_mcp MUST be rejected at entry when
    # the owner's granted scopes do not include Google Calendar write permission.
    if operation in TRACKER_WRITE_OPERATIONS and not has_tracker_write_scope(
        conn_row.granted_scopes
    ):
        return (
            _gcal_failure(
                TRACKER_WRITE_SCOPE_MISSING_CODE,
                TRACKER_WRITE_SCOPE_MISSING_CODE,
                TRACKER_WRITE_SCOPE_MISSING_MESSAGE,
                "权限或额度",
                error=TRACKER_WRITE_SCOPE_MISSING_MESSAGE,
            ),
            calendar_id,
        )

    if not calendar_id:
        if operation == "health_check":
            return (
                _gcal_failure(
                    "source_missing",
                    "source_missing",
                    _HINT_CALENDAR_UNCONFIGURED,
                    "上游不可用",
                    data={"calendar_ok": False, "backend": "official_mcp"},
                ),
                "",
            )
        return (
            _gcal_failure("source_missing", "source_missing", _HINT_CALENDAR_UNCONFIGURED, "上游不可用"),
            "",
        )

    # Validate operation arguments before acquiring/refreshing tokens.
    validated = _validate_operation_arguments(operation, arguments)
    if validated.get("ok") is not True:
        return validated["error_payload"], calendar_id

    try:
        fresh = await ensure_fresh_access_token(
            owner_id,
            "google",
            "calendar",
            required_scopes=GOOGLE_CALENDAR_MIN_SCOPES,
            google_client=oauth_client,
        )
    except PersonalIntegrationError as exc:
        if operation == "health_check":
            return (
                _gcal_failure(
                    exc.code,
                    exc.code,
                    str(exc),
                    "权限或额度",
                    data={"calendar_ok": False, "backend": "official_mcp"},
                ),
                calendar_id,
            )
        return _gcal_failure(exc.code, exc.code, str(exc), "权限或额度"), calendar_id

    # Re-verify write scope after potential refresh (in case scope narrowed on refresh).
    if operation in TRACKER_WRITE_OPERATIONS and not has_tracker_write_scope(
        fresh.granted_scopes
    ):
        return (
            _gcal_failure(
                TRACKER_WRITE_SCOPE_MISSING_CODE,
                TRACKER_WRITE_SCOPE_MISSING_CODE,
                TRACKER_WRITE_SCOPE_MISSING_MESSAGE,
                "权限或额度",
                error=TRACKER_WRITE_SCOPE_MISSING_MESSAGE,
            ),
            calendar_id,
        )

    client = google_client or get_google_calendar_client()

    try:
        if operation == "health_check":
            ref_now = now_et or datetime.now(ZoneInfo(tz_name))
            if ref_now.tzinfo is None:
                ref_now = ref_now.replace(tzinfo=ZoneInfo(tz_name))
            else:
                ref_now = ref_now.astimezone(ZoneInfo(tz_name))
            window_end = ref_now + timedelta(hours=24)
            mcp_args = build_google_list_events_args(
                calendar_id=calendar_id,
                time_min=ref_now.isoformat(),
                time_max=window_end.isoformat(),
                tz_name=tz_name,
                limit=1,
            )
            await client.call_mcp_tool(
                access_token=fresh.access_token,
                tool_name="list_events",
                arguments=mcp_args,
            )
            return (
                {"ok": True, "status": "ok", "data": {"calendar_ok": True, "backend": "official_mcp"}},
                calendar_id,
            )

        if operation == "list_events":
            limit = int(validated["limit"])
            query = validated["query"]
            collected: list[dict[str, Any]] = []
            page_token: str | None = None
            truncated = False
            max_pages = 10
            for _ in range(max_pages):
                remaining = max(1, limit - len(collected))
                mcp_args = build_google_list_events_args(
                    calendar_id=calendar_id,
                    time_min=validated["time_min_raw"],
                    time_max=validated["time_max_raw"],
                    tz_name=tz_name,
                    query=query,
                    limit=remaining,
                    page_token=page_token,
                )
                raw_res = await client.call_mcp_tool(
                    access_token=fresh.access_token,
                    tool_name="list_events",
                    arguments=mcp_args,
                )
                raw_events, next_token = _extract_mcp_events(raw_res)
                for item in raw_events:
                    norm = normalize_tracker_event(item)
                    if norm is not None:
                        collected.append(norm)
                        if len(collected) >= limit:
                            break
                if len(collected) >= limit:
                    if next_token or len(raw_events) > remaining:
                        truncated = True
                    break
                if not next_token:
                    break
                page_token = next_token
            else:
                if page_token:
                    truncated = True

            data: dict[str, Any] = {
                "events": collected[:limit],
                "event_count": len(collected[:limit]),
            }
            if truncated:
                data["truncated"] = True
            return {"ok": True, "status": "ok", "data": data}, calendar_id

        if operation == "insert_event":
            start_obj: dict[str, str] = validated["start"]
            end_obj: dict[str, str] = validated["end"]
            marked_desc = with_tracker_marker(validated["description"])
            create_args: dict[str, Any] = {
                "calendarId": calendar_id,
                "summary": validated["summary"],
                "description": marked_desc,
            }
            if "date" in start_obj:
                create_args["startTime"] = start_obj["date"]
                create_args["endTime"] = end_obj["date"]
                create_args["allDay"] = True
            else:
                ev_tz = start_obj["timeZone"]
                create_args["startTime"] = format_local_datetime_for_tz(
                    start_obj["dateTime"], ev_tz
                )
                create_args["endTime"] = format_local_datetime_for_tz(
                    end_obj["dateTime"], ev_tz
                )
                create_args["timeZone"] = ev_tz
                create_args["allDay"] = False

            raw_created = await client.call_mcp_tool(
                access_token=fresh.access_token,
                tool_name="create_event",
                arguments=create_args,
            )
            single = _extract_mcp_single_event(raw_created)
            event = normalize_tracker_event(single)
            if event is None:
                return (
                    _gcal_failure(
                        "invalid_response",
                        "invalid_response",
                        "Google Calendar MCP 返回了无效事件结构。",
                        "上游不可用",
                    ),
                    calendar_id,
                )
            if TRACKER_GCAL_MARKER not in event["description"]:
                event["description"] = with_tracker_marker(event["description"])
            return {"ok": True, "status": "ok", "data": event}, calendar_id

        # operation == "delete_event"
        event_id: str = validated["event_id"]
        try:
            raw_existing = await client.call_mcp_tool(
                access_token=fresh.access_token,
                tool_name="get_event",
                arguments={"calendarId": calendar_id, "eventId": event_id},
            )
        except GoogleCalendarAPIError as exc:
            if exc.status_code in (404, 410) or str(exc.error_code) in ("404", "410", "not_found"):
                return (
                    _gcal_failure(
                        "event_not_found",
                        "event_not_found",
                        _HINT_NOT_FOUND,
                        "没有匹配",
                    ),
                    calendar_id,
                )
            raise

        existing = _extract_mcp_single_event(raw_existing)
        if existing is None or not is_tracker_event(existing):
            return (
                _gcal_failure(
                    "refused_not_tracker_event",
                    "refused_not_tracker_event",
                    _HINT_REFUSED,
                    "没有匹配",
                ),
                calendar_id,
            )

        await client.call_mcp_tool(
            access_token=fresh.access_token,
            tool_name="delete_event",
            arguments={
                "calendarId": calendar_id,
                "eventId": event_id,
                "notificationLevel": "NONE",
            },
        )
        return {"ok": True, "status": "ok", "data": {"deleted": True, "id": event_id}}, calendar_id

    except GoogleMCPElicitationRequired:
        return (
            _gcal_failure(
                "elicitation_required",
                "elicitation_required",
                "Google Calendar MCP 要求交互确认，无人值守通道无法完成。",
                "权限或额度",
                data={"calendar_ok": False, "backend": "official_mcp"} if operation == "health_check" else None,
            ),
            calendar_id,
        )
    except GoogleCalendarAPIError as exc:
        if exc.status_code in (404, 410):
            status = "event_not_found" if operation == "delete_event" else "upstream_error"
            hint = _HINT_NOT_FOUND if operation == "delete_event" else "Google Calendar MCP 调用失败。"
            return (
                _gcal_failure(
                    status,
                    status,
                    hint,
                    "没有匹配" if operation == "delete_event" else "上游不可用",
                    data={"calendar_ok": False, "backend": "official_mcp"} if operation == "health_check" else None,
                ),
                calendar_id,
            )
        if exc.status_code in (401, 403):
            return (
                _gcal_failure(
                    "not_authorized",
                    "not_authorized",
                    "Google Calendar MCP 鉴权或权限不足。",
                    "权限或额度",
                    data={"calendar_ok": False, "backend": "official_mcp"} if operation == "health_check" else None,
                ),
                calendar_id,
            )
        return (
            _gcal_failure(
                "upstream_error",
                "upstream_error",
                "Google Calendar MCP 调用失败。",
                "上游不可用",
                error=type(exc).__name__,
                data={"calendar_ok": False, "backend": "official_mcp"} if operation == "health_check" else None,
            ),
            calendar_id,
        )


def _validate_operation_arguments(
    operation: str, arguments: Mapping[str, Any]
) -> dict[str, Any]:
    if operation == "health_check":
        return {"ok": True}

    if operation == "list_events":
        if arguments.get("time_min") is None or arguments.get("time_max") is None:
            return {"ok": False, "error_payload": _gcal_param_error("list_events 需要 time_min、time_max。")}
        try:
            start_dt, start_text = _parse_bound(arguments.get("time_min"))
            end_dt, end_text = _parse_bound(arguments.get("time_max"))
        except ValueError:
            return {"ok": False, "error_payload": _gcal_param_error(_HINT_TIME)}
        if end_dt <= start_dt:
            return {"ok": False, "error_payload": _gcal_param_error(_HINT_ORDER)}
        if end_dt - start_dt > TRACKER_GCAL_MAX_WINDOW:
            return {"ok": False, "error_payload": _gcal_param_error(_HINT_WINDOW)}
        query = arguments.get("query")
        if query is not None and (
            not isinstance(query, str) or TRACKER_GCAL_QUERY_RE.fullmatch(query) is None
        ):
            return {"ok": False, "error_payload": _gcal_param_error(_HINT_QUERY)}
        try:
            limit = _parse_limit(arguments.get("limit"))
        except ValueError:
            return {"ok": False, "error_payload": _gcal_param_error(_HINT_LIMIT)}
        return {
            "ok": True,
            "time_min_raw": start_text,
            "time_max_raw": end_text,
            "query": query if isinstance(query, str) else None,
            "limit": limit,
        }

    if operation == "insert_event":
        for req in ("summary", "description", "start", "end"):
            if arguments.get(req) is None:
                return {
                    "ok": False,
                    "error_payload": _gcal_param_error("insert_event 需要 summary、description、start、end。"),
                }
        summary = arguments.get("summary")
        description = arguments.get("description")
        if (
            not isinstance(summary, str)
            or not summary.strip()
            or len(summary) > TRACKER_GCAL_SUMMARY_MAX
        ):
            return {"ok": False, "error_payload": _gcal_param_error(_HINT_SUMMARY)}
        if TRACKER_GCAL_TRACKER_SUMMARY_RE.match(summary.strip()) is None:
            return {"ok": False, "error_payload": _gcal_param_error(_HINT_SUMMARY_FORMAT)}
        if not isinstance(description, str) or len(description) > TRACKER_GCAL_DESCRIPTION_MAX:
            return {"ok": False, "error_payload": _gcal_param_error(_HINT_DESCRIPTION)}
        try:
            start = _parse_when(arguments.get("start"))
            end = _parse_when(arguments.get("end"))
            ordered = _when_before(start, end)
        except ValueError:
            return {"ok": False, "error_payload": _gcal_param_error(_HINT_SHAPE)}
        if not ordered:
            return {"ok": False, "error_payload": _gcal_param_error(_HINT_WHEN_ORDER)}
        return {
            "ok": True,
            "summary": summary.strip(),
            "description": description,
            "start": start,
            "end": end,
        }

    # delete_event
    event_id = arguments.get("event_id")
    if event_id is None:
        return {"ok": False, "error_payload": _gcal_param_error("delete_event 需要 event_id。")}
    if not isinstance(event_id, str) or TRACKER_GCAL_EVENT_ID_RE.fullmatch(event_id) is None:
        return {"ok": False, "error_payload": _gcal_param_error(_HINT_EVENT_ID)}
    return {"ok": True, "event_id": event_id}


# ---------------------------------------------------------------------------
# Legacy GWS bridge callback executor (§5.3)
# ---------------------------------------------------------------------------


async def execute_tracker_calendar_legacy_gws(
    *,
    operation: str,
    arguments: Mapping[str, Any],
    eff_timeout: float = 25.0,
    http_client: Any = None,
    raw_caller_token: str | None = None,
) -> tuple[dict[str, Any], str]:
    """Forward a tracker calendar call back to the host bridge's ``legacy-gws`` endpoint."""
    assert_no_advisory_lock_held("tracker_calendar.legacy_gws")
    if not has_capability(CapabilityId.RESEARCHDATA_BRIDGE):
        return (
            _gcal_failure(
                "capability_disabled",
                "capability_disabled",
                "研究数据桥能力未启用。",
                "上游不可用",
                data={"calendar_ok": False} if operation == "health_check" else None,
            ),
            "",
        )
    base_url = get_dalton_bridge_base_url().rstrip("/")
    token = get_dalton_bridge_admin_token()
    if not base_url or not token:
        return (
            _gcal_failure(
                "bridge_not_configured",
                "bridge_not_configured",
                "DALTON_BRIDGE_URL 或 DALTON_BRIDGE_ADMIN_TOKEN 未配置。",
                "上游不可用",
                data={"calendar_ok": False} if operation == "health_check" else None,
            ),
            "",
        )

    clamped_timeout = min(max(float(eff_timeout or 25.0), 1.0), LEGACY_GWS_MAX_TIMEOUT_S)
    url = f"{base_url}{LEGACY_GWS_BRIDGE_PATH}"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
        "X-Dalton-Bridge-Token": token,
    }
    body: dict[str, Any] = {
        "operation": operation,
        "arguments": dict(arguments),
        "timeout_s": clamped_timeout,
    }
    if raw_caller_token and str(raw_caller_token).strip():
        body["raw_caller_token"] = str(raw_caller_token).strip()
    timeout_cfg = httpx.Timeout(
        connect=min(5.0, clamped_timeout),
        read=clamped_timeout,
        write=clamped_timeout,
        pool=min(5.0, clamped_timeout),
    )

    try:
        if http_client is not None:
            resp = await http_client.post(url, json=body, headers=headers, timeout=timeout_cfg)
        else:
            async with httpx.AsyncClient(timeout=timeout_cfg, trust_env=False) as owned:
                resp = await owned.post(url, json=body, headers=headers)
    except httpx.TimeoutException:
        return (
            _gcal_failure(
                "timeout",
                "timeout",
                "宿主机 legacy_gws 桥接调用超时。",
                "上游不可用",
                data={"calendar_ok": False} if operation == "health_check" else None,
            ),
            "",
        )
    except httpx.HTTPError as exc:
        return (
            _gcal_failure(
                "upstream_error",
                "upstream_error",
                "无法连接宿主机 legacy_gws 桥接路由。",
                "上游不可用",
                error=type(exc).__name__,
                data={"calendar_ok": False} if operation == "health_check" else None,
            ),
            "",
        )

    try:
        parsed = resp.json()
    except ValueError:
        return (
            _gcal_failure(
                "invalid_response",
                "invalid_response",
                "宿主机 legacy_gws 桥接返回了非 JSON 响应。",
                "上游不可用",
                data={"calendar_ok": False} if operation == "health_check" else None,
            ),
            "",
        )

    if resp.status_code >= 400 or not isinstance(parsed, Mapping):
        err_msg = (
            str(parsed.get("error") or "legacy_gws 桥接返回错误。")
            if isinstance(parsed, Mapping)
            else "legacy_gws 桥接返回错误。"
        )
        return (
            _gcal_failure(
                "upstream_error",
                "upstream_error",
                err_msg,
                "上游不可用",
                data={"calendar_ok": False} if operation == "health_check" else None,
            ),
            "",
        )

    payload = parsed.get("payload")
    calendar_id = str(parsed.get("calendar_id") or "").strip()
    if not isinstance(payload, Mapping):
        return (
            _gcal_failure(
                "invalid_response",
                "invalid_response",
                "宿主机 legacy_gws 桥接缺少 payload。",
                "上游不可用",
                data={"calendar_ok": False} if operation == "health_check" else None,
            ),
            calendar_id,
        )
    return dict(payload), calendar_id


# ---------------------------------------------------------------------------
# Disconnect cleanup: workspace event IDs + remote managed events (§4.5, §7.2(3))
# ---------------------------------------------------------------------------

TRACKER_STATE_DIR = "state/richard-earnings"
TRACKER_WATCHLIST_REL_PATH = f"{TRACKER_STATE_DIR}/watchlist.json"
TRACKER_SCANS_REL_DIR = f"{TRACKER_STATE_DIR}/scans"
_TRACKER_EVENT_ID_KEYS: frozenset[str] = frozenset(
    {"calendar_event_id", "event_id", "old_event_id"}
)
_NOT_FOUND_ERROR_HINTS: tuple[str, ...] = (
    "no such file",
    "not found",
    "does not exist",
    "file_not_found",
    "enoent",
)


@dataclass(frozen=True, slots=True)
class TrackerPurgeSnapshot:
    """Pre-deletion snapshot of the tracker owner's Google Calendar connection.

    Captured inside ``finish_disconnect_locked`` BEFORE the connection row is deleted so
    ``mode=local_only`` or sibling-retained disconnects still know the bound calendar ID
    and writable token without re-reading a deleted row.
    """

    user_id: str
    auth_epoch: int
    calendar_id: str
    granted_scopes: str
    has_write_scope: bool
    access_token: str | None = field(default=None, repr=False)
    refresh_token: str | None = field(default=None, repr=False)
    expires_at: datetime | None = None
    oauth_client_id: str = ""
    provider_account_id: str = ""
    expected_calendar_id: str | None = None


async def capture_tracker_purge_snapshot(
    user_id: str,
    *,
    expected_calendar_id: str | None = None,
    expected_oauth_client_id: str | None = None,
    expected_provider_account_id: str | None = None,
    auth_epoch_upto: int | None = None,
    conn: Any = None,
) -> TrackerPurgeSnapshot | None:
    """Read the tracker owner's ``google/calendar`` row BEFORE deletion and build a snapshot.

    Returns ``None`` if the connection row does not match the purge ledger's
    ``oauth_client_id``, ``provider_account_id``, or ``auth_epoch <= auth_epoch_upto``
    (e.g., after an account switch or reconnect replaced the row in place).
    """
    conn_row = await integrations_db.get_connection(
        user_id, "google", "calendar", decrypt_tokens=True, conn=conn
    )
    if conn_row is None:
        return None
    if (
        expected_oauth_client_id is not None
        and conn_row.oauth_client_id != expected_oauth_client_id
    ):
        return None
    if (
        expected_provider_account_id is not None
        and conn_row.provider_account_id != expected_provider_account_id
    ):
        return None
    if auth_epoch_upto is not None and int(conn_row.auth_epoch) > int(auth_epoch_upto):
        return None
    calendar_id = resolve_tracker_calendar_target_id(conn_row)
    return TrackerPurgeSnapshot(
        user_id=conn_row.user_id,
        auth_epoch=conn_row.auth_epoch,
        calendar_id=calendar_id,
        granted_scopes=conn_row.granted_scopes or "",
        has_write_scope=has_tracker_write_scope(conn_row.granted_scopes),
        access_token=conn_row.access_token,
        refresh_token=conn_row.refresh_token,
        expires_at=conn_row.expires_at,
        oauth_client_id=conn_row.oauth_client_id,
        provider_account_id=conn_row.provider_account_id,
        expected_calendar_id=(
            str(expected_calendar_id).strip()
            if expected_calendar_id is not None and str(expected_calendar_id).strip()
            else None
        ),
    )


def is_tracker_owner_calendar_ledger(ledger: PurgeLedgerRow) -> bool:
    """Return True iff ``ledger`` targets the configured tracker calendar owner's Google Calendar."""
    configured_owner = get_tracker_calendar_owner_id()
    return bool(
        configured_owner
        and ledger.user_id.strip().lower() == configured_owner.lower()
        and ledger.provider == "google"
        and ledger.service in ("calendar", None)
    )


def snapshot_matches_purge_ledger(
    snapshot: TrackerPurgeSnapshot | None,
    ledger: PurgeLedgerRow,
) -> bool:
    """Return True iff ``snapshot`` belongs to ``ledger`` on a user-initiated disconnect.

    Account switches and mismatched ``(oauth_client_id, provider_account_id, auth_epoch)``
    snapshots MUST NEVER be used to delete remote calendar events.
    """
    if snapshot is None:
        return False
    if str(ledger.trigger_reason) != TriggerReason.USER_DISCONNECT:
        return False
    if snapshot.user_id.strip().lower() != ledger.user_id.strip().lower():
        return False
    if not snapshot.oauth_client_id or snapshot.oauth_client_id != ledger.oauth_client_id:
        return False
    if (
        not snapshot.provider_account_id
        or snapshot.provider_account_id != ledger.provider_account_id
    ):
        return False
    if int(snapshot.auth_epoch) > int(ledger.auth_epoch_upto):
        return False
    return True


def _is_not_found_error_text(text: str | None) -> bool:
    lowered = str(text or "").strip().lower()
    if not lowered:
        return False
    return any(hint in lowered for hint in _NOT_FOUND_ERROR_HINTS)


def _strip_event_ids_in_json(obj: Any) -> tuple[Any, bool]:
    """Recursively clear tracker calendar event ID fields in JSON structures."""
    if isinstance(obj, dict):
        changed = False
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if k in _TRACKER_EVENT_ID_KEYS:
                if v is not None:
                    changed = True
                out[k] = None
            else:
                new_v, sub_changed = _strip_event_ids_in_json(v)
                if sub_changed:
                    changed = True
                out[k] = new_v
        return out, changed
    if isinstance(obj, list):
        changed = False
        out_list: list[Any] = []
        for item in obj:
            new_item, sub_changed = _strip_event_ids_in_json(item)
            if sub_changed:
                changed = True
            out_list.append(new_item)
        return out_list, changed
    return obj, False


def _is_path_strictly_within(candidate: str, root: str) -> bool:
    """Return True iff ``candidate`` is a normalized POSIX path strictly under ``root``."""
    raw_cand = str(candidate or "").strip()
    raw_root = str(root or "").strip().rstrip("/")
    if not raw_cand or not raw_root:
        return False
    cand_parts = PurePosixPath(raw_cand).parts
    if ".." in cand_parts:
        return False
    norm_cand = str(PurePosixPath(raw_cand))
    norm_root = str(PurePosixPath(raw_root))
    return norm_cand.startswith(norm_root + "/")


async def _resolve_tracker_workspace_id(
    automation_id: str,
    *,
    conn: Any = None,
) -> str | None:
    if not is_valid_tracker_automation_id(automation_id):
        return None
    async with get_db_connection(conn) as owned:
        async with owned.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT workspace_id
                FROM automations
                WHERE automation_id = %s::uuid
                  AND deleted_at IS NULL
                """,
                (automation_id,),
            )
            row = await cur.fetchone()
            if row is None or not row.get("workspace_id"):
                return None
            return str(row["workspace_id"])


async def _resolve_tracker_workspace_backend(
    workspace_id: str,
    *,
    user_id: str,
) -> Any | None:
    """Resolve the pinned ``SandboxBackend`` for the tracker automation's workspace."""
    assert_no_advisory_lock_held("tracker_calendar.resolve_workspace_backend")
    from ptc_agent.agent.backends.sandbox import SandboxBackend
    from ptc_agent.core.paths import SandboxLayout
    from src.server.database.workspace import get_workspace
    from src.server.services.workspace_manager import WorkspaceManager

    try:
        workspace_manager = WorkspaceManager.get_instance()
    except ValueError:
        return None

    session = await workspace_manager.get_session_for_workspace(
        str(workspace_id), user_id=user_id
    )
    if not hasattr(session, "sandbox") or session.sandbox is None:
        return None
    row = await get_workspace(str(workspace_id)) or {}
    dir_name = row.get("dir_name")
    layout = SandboxLayout(session.sandbox.working_dir).for_workspace(dir_name)
    return SandboxBackend(session.sandbox, layout.workspace)


async def _backend_list_entries(backend: Any, rel_dir: str) -> tuple[bool, bool, list[str]]:
    """List directory entries on ``backend``.

    Returns ``(ok, exists, entry_names)`` distinguishing missing directory
    ``(True, False, [])`` from real I/O errors ``(False, False, [])``.
    """
    if not hasattr(backend, "als"):
        return True, True, []
    try:
        res = await backend.als(rel_dir)
    except FileNotFoundError:
        return True, False, []
    except Exception as exc:
        if _is_not_found_error_text(str(exc)):
            return True, False, []
        return False, False, []

    err = getattr(res, "error", None)
    if err:
        if _is_not_found_error_text(str(err)):
            return True, False, []
        return False, False, []

    raw_entries = getattr(res, "entries", None)
    if raw_entries is None and isinstance(res, Mapping):
        raw_entries = res.get("entries")
    names: list[str] = []
    for entry in raw_entries or []:
        if isinstance(entry, Mapping):
            raw_p = str(entry.get("path") or entry.get("name") or "").strip()
        else:
            raw_p = str(entry or "").strip()
        if raw_p:
            names.append(PurePosixPath(raw_p).name)
    return True, True, names


async def _enumerate_scan_json_files(backend: Any) -> tuple[bool, list[str]]:
    """Enumerate ``state/richard-earnings/scans/*/apply.json`` and ``roll.json`` pinned to workspace root.

    Distinguishes missing ``scans`` directory ``(True, [])`` from enumeration errors ``(False, [])``.
    """
    ls_ok, scans_exists, _ = await _backend_list_entries(backend, TRACKER_SCANS_REL_DIR)
    if not ls_ok:
        return False, []
    if not scans_exists:
        return True, []

    pinned_scans_root = (
        backend.normalize_path(TRACKER_SCANS_REL_DIR)
        if hasattr(backend, "normalize_path")
        else TRACKER_SCANS_REL_DIR
    )
    matched: list[str] = []
    seen: set[str] = set()
    if hasattr(backend, "aglob"):
        for pattern in ("apply.json", "roll.json"):
            try:
                res = await backend.aglob(pattern, TRACKER_SCANS_REL_DIR)
            except Exception as exc:
                if _is_not_found_error_text(str(exc)):
                    continue
                return False, []
            err = getattr(res, "error", None)
            if err:
                if _is_not_found_error_text(str(err)):
                    continue
                return False, []
            raw_matches = getattr(res, "matches", None)
            if raw_matches is None and isinstance(res, Mapping):
                raw_matches = res.get("matches")
            for item in raw_matches or []:
                raw_p = (
                    str(item.get("path") or "").strip()
                    if isinstance(item, Mapping)
                    else str(item or "").strip()
                )
                if not raw_p:
                    continue
                norm_p = (
                    backend.normalize_path(raw_p)
                    if hasattr(backend, "normalize_path") and not raw_p.startswith("/")
                    else raw_p
                )
                if not _is_path_strictly_within(norm_p, pinned_scans_root):
                    return False, []
                if norm_p not in seen:
                    seen.add(norm_p)
                    matched.append(norm_p)
        return True, sorted(matched)

    # Fallback: enumerate subdirectories via als when backend has als but not aglob
    ok_dirs, _, sub_names = await _backend_list_entries(backend, TRACKER_SCANS_REL_DIR)
    if not ok_dirs:
        return False, []
    for sub in sorted(sub_names):
        if ".." in sub or "/" in sub:
            continue
        sub_rel = f"{TRACKER_SCANS_REL_DIR}/{sub}"
        sub_ok, sub_exists, files = await _backend_list_entries(backend, sub_rel)
        if not sub_ok:
            return False, []
        if not sub_exists:
            continue
        for fname in ("apply.json", "roll.json"):
            if fname in files:
                full = f"{sub_rel}/{fname}"
                if full not in seen:
                    seen.add(full)
                    matched.append(full)
    return True, sorted(matched)


_WATCHLIST_LOCKED_MUTATE_SCRIPT = (
    "import fcntl, json, os, sys\n"
    "wl_path, mode, mark_rec, purge_id = sys.argv[1], sys.argv[2], sys.argv[3] == '1', sys.argv[4]\n"
    "if not os.path.exists(wl_path):\n"
    "    sys.exit(0 if mode == 'clear' else 3)\n"
    "parent = os.path.dirname(wl_path) or '.'\n"
    "lock_path = os.path.join(parent, 'watchlist.json.lock')\n"
    "if os.path.islink(wl_path) or os.path.islink(lock_path):\n"
    "    sys.exit(4)\n"
    "with open(lock_path, 'a+', encoding='utf-8') as lfh:\n"
    "    fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)\n"
    "    try:\n"
    "        if not os.path.exists(wl_path):\n"
    "            sys.exit(0 if mode == 'clear' else 3)\n"
    "        with open(wl_path, 'r', encoding='utf-8') as rf:\n"
    "            data = json.load(rf)\n"
    "        if not isinstance(data, dict):\n"
    "            sys.exit(5)\n"
    "        try:\n"
    "            prev_ver = int(data.get('watchlist_version') or 0)\n"
    "        except (TypeError, ValueError):\n"
    "            prev_ver = 0\n"
    "        next_ver = prev_ver + 1\n"
    "        data['watchlist_version'] = next_ver\n"
    "        data.pop('tracker_reconcile_calendar_id', None)\n"
    "        if mode == 'clear':\n"
    "            for sec in ('confirmed', 'reported'):\n"
    "                rows = data.get(sec)\n"
    "                if isinstance(rows, list):\n"
    "                    for item in rows:\n"
    "                        if isinstance(item, dict) and 'calendar_event_id' in item:\n"
    "                            item['calendar_event_id'] = None\n"
    "            data['pending_delete_event_ids'] = []\n"
    "            data['tracker_cleared_at_version'] = next_ver\n"
    "            if mark_rec:\n"
    "                data['tracker_reconcile_needed'] = True\n"
    "                data['tracker_reconcile_source'] = 'backend'\n"
    "                if purge_id:\n"
    "                    data['tracker_reconcile_purge_id'] = purge_id\n"
    "        elif mode == 'mark_reconcile':\n"
    "            data['tracker_reconcile_needed'] = True\n"
    "            data['tracker_reconcile_source'] = 'backend'\n"
    "            if purge_id:\n"
    "                data['tracker_reconcile_purge_id'] = purge_id\n"
    "        else:\n"
    "            sys.exit(6)\n"
    "        tmp_path = f'{wl_path}.tmp.{os.getpid()}'\n"
    "        with open(tmp_path, 'w', encoding='utf-8') as wf:\n"
    "            wf.write(json.dumps(data, ensure_ascii=False, indent=2) + '\\n')\n"
    "            wf.flush()\n"
    "            os.fsync(wf.fileno())\n"
    "        os.replace(tmp_path, wl_path)\n"
    "    finally:\n"
    "        fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)\n"
)


async def _mutate_watchlist_with_flock(
    backend: Any,
    *,
    mode: str,
    mark_reconcile_needed: bool,
    purge_id: str | None = None,
) -> bool:
    """Mutate ``watchlist.json`` under the shared ``watchlist.json.lock`` flock via ``aexecute``."""
    target_path = (
        backend.normalize_path(TRACKER_WATCHLIST_REL_PATH)
        if hasattr(backend, "normalize_path")
        else TRACKER_WATCHLIST_REL_PATH
    )
    cmd = " ".join(
        [
            "python3",
            "-c",
            shlex.quote(_WATCHLIST_LOCKED_MUTATE_SCRIPT),
            shlex.quote(str(target_path)),
            shlex.quote(mode),
            "1" if mark_reconcile_needed else "0",
            shlex.quote(str(purge_id or "")),
        ]
    )
    res = await backend.aexecute(cmd)
    return int(getattr(res, "exit_code", 1) or 0) == 0


async def _write_watchlist_reconcile_marker(
    backend: Any,
    *,
    purge_id: str | None = None,
    calendar_id: str | None = None,
) -> bool:
    """Best-effort set ``tracker_reconcile_needed=True`` + ``tracker_reconcile_source='backend'``
    under the shared ``watchlist.json.lock`` flock while bumping ``watchlist_version``.

    Never writes raw ``calendar_id`` into the sandbox filesystem (calendar ID stays host-side).
    """
    _ = calendar_id
    try:
        if hasattr(backend, "aexecute"):
            return await _mutate_watchlist_with_flock(
                backend,
                mode="mark_reconcile",
                mark_reconcile_needed=True,
                purge_id=purge_id,
            )
        raw_text = await backend.aread_text(TRACKER_WATCHLIST_REL_PATH)
        if raw_text is None:
            return False
        parsed = json.loads(raw_text)
        if not isinstance(parsed, dict):
            return False
        parsed["tracker_reconcile_needed"] = True
        parsed["tracker_reconcile_source"] = "backend"
        if purge_id:
            parsed["tracker_reconcile_purge_id"] = str(purge_id)
        parsed.pop("tracker_reconcile_calendar_id", None)
        try:
            prev_ver = int(parsed.get("watchlist_version") or 0)
        except (TypeError, ValueError):
            prev_ver = 0
        parsed["watchlist_version"] = prev_ver + 1
        wrote = await backend.awrite_text(
            TRACKER_WATCHLIST_REL_PATH,
            json.dumps(parsed, ensure_ascii=False, indent=2) + "\n",
        )
        return wrote is not False
    except Exception:
        return False


async def clear_tracker_workspace_event_ids(
    *,
    backend: Any,
    mark_reconcile_needed: bool = False,
    purge_id: str | None = None,
    calendar_id: str | None = None,
) -> bool:
    """Clear stored Google Calendar event IDs from ``watchlist.json`` and ``scans/*/{apply,roll}.json``.

    Distinguishes missing files/directories (treated as clean) from read/list/parse/write
    failures (returns ``False`` so remote deletion is skipped and ``tracker_reconcile_needed``
    remains set). Acquires ``watchlist.json.lock`` (the same flock held by ``richard_earnings.py``)
    when ``backend`` supports ``aexecute``, increments ``watchlist_version``, and never writes raw
    ``calendar_id`` into the sandbox filesystem.
    """
    _ = calendar_id
    assert_no_advisory_lock_held("tracker_calendar.clear_workspace_event_ids")

    # 1. Inspect state/richard-earnings directory to distinguish missing vs unreadable watchlist.json
    state_ok, state_exists, state_entries = await _backend_list_entries(
        backend, TRACKER_STATE_DIR
    )
    if not state_ok:
        return False

    watchlist_listed = (not hasattr(backend, "als")) or ("watchlist.json" in state_entries)
    if state_exists and watchlist_listed:
        if hasattr(backend, "aexecute"):
            try:
                ok_locked = await _mutate_watchlist_with_flock(
                    backend,
                    mode="clear",
                    mark_reconcile_needed=mark_reconcile_needed,
                    purge_id=purge_id,
                )
            except Exception:
                return False
            if not ok_locked:
                return False
        else:
            try:
                wl_text = await backend.aread_text(TRACKER_WATCHLIST_REL_PATH)
            except Exception:
                return False
            if wl_text is None:
                # If als explicitly listed watchlist.json, None means read/decode failure!
                if hasattr(backend, "als"):
                    return False
            else:
                try:
                    watchlist = json.loads(wl_text)
                except (TypeError, ValueError):
                    return False
                if not isinstance(watchlist, dict):
                    return False
                for section_key in ("confirmed", "reported"):
                    rows = watchlist.get(section_key)
                    if isinstance(rows, list):
                        for item in rows:
                            if isinstance(item, dict) and "calendar_event_id" in item:
                                item["calendar_event_id"] = None
                watchlist["pending_delete_event_ids"] = []
                try:
                    prev_ver = int(watchlist.get("watchlist_version") or 0)
                except (TypeError, ValueError):
                    prev_ver = 0
                watchlist["watchlist_version"] = prev_ver + 1
                watchlist["tracker_cleared_at_version"] = watchlist["watchlist_version"]
                watchlist.pop("tracker_reconcile_calendar_id", None)
                if mark_reconcile_needed:
                    watchlist["tracker_reconcile_needed"] = True
                    watchlist["tracker_reconcile_source"] = "backend"
                    if purge_id:
                        watchlist["tracker_reconcile_purge_id"] = str(purge_id)
                try:
                    wrote = await backend.awrite_text(
                        TRACKER_WATCHLIST_REL_PATH,
                        json.dumps(watchlist, ensure_ascii=False, indent=2) + "\n",
                    )
                except Exception:
                    return False
                if wrote is False:
                    return False

    # 2. Enumerate & scrub scans/*/apply.json and scans/*/roll.json
    scans_ok, scan_files = await _enumerate_scan_json_files(backend)
    if not scans_ok:
        return False

    for path in scan_files:
        try:
            text = await backend.aread_text(path)
        except Exception:
            return False
        if text is None:
            return False
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            return False
        scrubbed, changed = _strip_event_ids_in_json(parsed)
        if changed:
            try:
                wrote = await backend.awrite_text(
                    path,
                    json.dumps(scrubbed, ensure_ascii=False, indent=2) + "\n",
                )
            except Exception:
                return False
            if wrote is False:
                return False

    return True


TRACKER_REMOTE_CLEANUP_TOTAL_TIMEOUT_S = 45.0
TRACKER_REMOTE_CLEANUP_MAX_ATTEMPTS = 3


def _is_retryable_google_error(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError, httpx.HTTPError)):
        return True
    if isinstance(exc, GoogleCalendarAPIError):
        return exc.status_code in (408, 429, 500, 502, 503, 504)
    return False


async def _await_with_budget(
    coro_factory: Any,
    *,
    deadline: float,
    max_attempts: int = TRACKER_REMOTE_CLEANUP_MAX_ATTEMPTS,
    retry_backoff_s: float = 0.5,
) -> Any:
    """Execute ``coro_factory()`` within remaining total ``deadline``, retrying transient errors."""
    attempts = max(1, int(max_attempts))
    for attempt in range(1, attempts + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("tracker remote cleanup total timeout exceeded")
        try:
            return await asyncio.wait_for(coro_factory(), timeout=remaining)
        except Exception as exc:
            if attempt >= attempts or not _is_retryable_google_error(exc):
                raise
            rem_after = deadline - time.monotonic()
            if rem_after <= 0.05:
                raise TimeoutError("tracker remote cleanup total timeout exceeded") from exc
            await asyncio.sleep(min(retry_backoff_s * attempt, rem_after * 0.5))
    raise TimeoutError("tracker remote cleanup retries exhausted")


def _parse_event_created_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, Mapping):
        return None
    raw_ts = raw.get("created") or raw.get("createdTime")
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        return None
    text = raw_ts.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


async def delete_tracker_remote_managed_events(
    *,
    snapshot: TrackerPurgeSnapshot,
    google_client: GoogleCalendarClientProtocol | None = None,
    oauth_client: GoogleOAuthClientProtocol | None = None,
    now_et: datetime | None = None,
    created_before: datetime | None = None,
    total_timeout_s: float = TRACKER_REMOTE_CLEANUP_TOTAL_TIMEOUT_S,
    max_attempts: int = TRACKER_REMOTE_CLEANUP_MAX_ATTEMPTS,
    retry_backoff_s: float = 0.5,
) -> bool:
    """Delete all managed earnings tracker events on the owner's dedicated Google calendar.

    Matches events strictly via ``is_tracker_event`` (both new and legacy markers) so
    non-tracker events are never touched. Enforces a strict total wall-clock budget
    (``total_timeout_s``) with bounded retries on transient upstream failures. Returns
    ``True`` iff all pages and deletions complete cleanly without truncation or errors.
    """
    assert_no_advisory_lock_held("tracker_calendar.delete_remote_managed_events")

    calendar_id = str(snapshot.calendar_id or "").strip()
    if not calendar_id:
        return False
    if snapshot.expected_calendar_id and calendar_id != snapshot.expected_calendar_id:
        logger.warning(
            "[tracker-purge] refusing remote delete: effective calendar_id != bound expected_calendar_id"
        )
        return False
    if not snapshot.has_write_scope:
        return False

    deadline = time.monotonic() + max(0.05, float(total_timeout_s))
    now_utc = datetime.now(UTC)
    access_token = snapshot.access_token
    needs_refresh = (
        not access_token
        or snapshot.expires_at is None
        or (snapshot.expires_at - now_utc).total_seconds() < 60.0
    )
    if needs_refresh:
        if not snapshot.refresh_token:
            return False
        creds = get_credential_group("google_oauth")
        cid = str(creds.values.get(GOOGLE_OAUTH_CLIENT_ID_KEY) or "").strip()
        csec = str(creds.values.get(GOOGLE_OAUTH_CLIENT_SECRET_KEY) or "").strip()
        if not creds.ready or not cid or not csec:
            return False
        if snapshot.oauth_client_id and snapshot.oauth_client_id != cid:
            return False
        o_client = oauth_client or get_google_oauth_client()
        try:
            refreshed = await _await_with_budget(
                lambda: o_client.refresh_token(
                    client_id=cid,
                    client_secret=csec,
                    refresh_token=snapshot.refresh_token or "",
                ),
                deadline=deadline,
                max_attempts=max_attempts,
                retry_backoff_s=retry_backoff_s,
            )
        except Exception:
            return False
        if refreshed.scope and not has_tracker_write_scope(refreshed.scope):
            return False
        access_token = refreshed.access_token

    if not access_token:
        return False

    tz = ZoneInfo(TRACKER_DEFAULT_TIMEZONE)
    ref_et = now_et.astimezone(tz) if now_et is not None and now_et.tzinfo else (
        now_et.replace(tzinfo=tz) if now_et is not None else datetime.now(tz)
    )
    start_utc = ref_et.astimezone(UTC) - timedelta(days=30)
    end_utc = ref_et.astimezone(UTC) + timedelta(days=365)
    time_min = start_utc.astimezone(tz).isoformat()
    time_max = end_utc.astimezone(tz).isoformat()

    g_client = google_client or get_google_calendar_client()
    managed_ids: list[str] = []
    seen_ids: set[str] = set()
    page_token: str | None = None
    max_pages = 20

    cutoff_utc: datetime | None = None
    if created_before is not None:
        cutoff_utc = (
            created_before.astimezone(UTC)
            if created_before.tzinfo is not None
            else created_before.replace(tzinfo=UTC)
        )

    try:
        for _ in range(max_pages):
            mcp_args = build_google_list_events_args(
                calendar_id=calendar_id,
                time_min=time_min,
                time_max=time_max,
                tz_name=TRACKER_DEFAULT_TIMEZONE,
                limit=250,
                page_token=page_token,
            )
            raw_res = await _await_with_budget(
                lambda args=mcp_args: g_client.call_mcp_tool(
                    access_token=access_token,
                    tool_name="list_events",
                    arguments=args,
                ),
                deadline=deadline,
                max_attempts=max_attempts,
                retry_backoff_s=retry_backoff_s,
            )
            raw_events, next_token = _extract_mcp_events(raw_res)
            for ev in raw_events:
                norm = normalize_tracker_event(ev)
                if norm is not None and is_tracker_event(norm) and norm["id"] not in seen_ids:
                    if cutoff_utc is not None:
                        ev_created = _parse_event_created_utc(ev)
                        if ev_created is not None and ev_created > cutoff_utc:
                            continue
                    seen_ids.add(norm["id"])
                    managed_ids.append(norm["id"])
            if not next_token:
                break
            page_token = next_token
        else:
            if page_token:
                # Truncated listing -> do not falsely report complete cleanup
                return False

        for ev_id in managed_ids:
            try:
                await _await_with_budget(
                    lambda eid=ev_id: g_client.call_mcp_tool(
                        access_token=access_token,
                        tool_name="delete_event",
                        arguments={
                            "calendarId": calendar_id,
                            "eventId": eid,
                            "notificationLevel": "NONE",
                        },
                    ),
                    deadline=deadline,
                    max_attempts=max_attempts,
                    retry_backoff_s=retry_backoff_s,
                )
            except GoogleCalendarAPIError as exc:
                if exc.status_code in (404, 410) or str(exc.error_code) in (
                    "404",
                    "410",
                    "not_found",
                ):
                    continue
                return False
    except (GoogleMCPElicitationRequired, GoogleCalendarAPIError, TimeoutError, Exception):
        return False

    return True


async def purge_tracker_calendar_on_disconnect(
    ledger: PurgeLedgerRow,
    *,
    snapshot: TrackerPurgeSnapshot | None = None,
    expected_calendar_id: str | None = None,
    workspace_backend_resolver: Any = None,
    google_client: GoogleCalendarClientProtocol | None = None,
    oauth_client: GoogleOAuthClientProtocol | None = None,
    conn: Any = None,
    include_remote: bool = True,
    total_timeout_s: float = TRACKER_REMOTE_CLEANUP_TOTAL_TIMEOUT_S,
    max_attempts: int = TRACKER_REMOTE_CLEANUP_MAX_ATTEMPTS,
) -> bool:
    """Layer 6b tracker calendar purge handler for ``integration_data_purge``.

    Invariant order:
      1. Non-owner or non-Google-calendar ledgers return ``True`` (no-op).
      2. Validate bound ``expected_calendar_id`` (or ``ledger.tracker_calendar_id``) BEFORE
         touching workspace or remote.
      3. Clear workspace event IDs FIRST (``watchlist.json``, ``scans/*/{apply,roll}.json``).
         If the automation workspace is unavailable or any file read/parse/write fails,
         SKIP remote deletion and return ``False`` so ``tracker_reconcile_needed`` stays set.
      4. When ``include_remote=False`` (called BEFORE local purge commit unblocks threads),
         stop after local workspace cleanup so Google HTTP never delays thread unblocking.
      5. Remote managed-event deletion runs ONLY when ``snapshot_matches_purge_ledger`` is True
         (user-initiated disconnect with matching ``oauth_client_id``, ``provider_account_id``,
         and ``auth_epoch <= auth_epoch_upto``) and the snapshot has write scope & token.
    """
    if not is_tracker_owner_calendar_ledger(ledger):
        return True

    bound_expected = (
        str(expected_calendar_id).strip()
        if expected_calendar_id is not None and str(expected_calendar_id).strip()
        else (
            ledger.tracker_calendar_id
            or (snapshot.expected_calendar_id if snapshot is not None else None)
        )
    )
    effective_cal_id = (
        snapshot.calendar_id
        if snapshot is not None and snapshot.calendar_id
        else (ledger.tracker_calendar_id or resolve_tracker_calendar_target_id(None))
    )
    if bound_expected and effective_cal_id != bound_expected:
        logger.warning(
            "[tracker-purge] calendar_id mismatch against bound expected_calendar_id for purge_id=%s",
            ledger.purge_id,
        )
        return False

    automation_id = get_tracker_calendar_automation_id()
    if not is_valid_tracker_automation_id(automation_id):
        return False
    assert automation_id is not None

    workspace_id = await _resolve_tracker_workspace_id(automation_id, conn=conn)
    if not workspace_id:
        return False

    if workspace_backend_resolver is not None:
        backend = await workspace_backend_resolver(workspace_id)
    else:
        backend = await _resolve_tracker_workspace_backend(
            workspace_id, user_id=ledger.user_id
        )
    if backend is None:
        return False

    can_clean_remote = bool(
        snapshot_matches_purge_ledger(snapshot, ledger)
        and snapshot is not None
        and snapshot.has_write_scope
        and effective_cal_id
        and (snapshot.access_token or snapshot.refresh_token)
    )
    ws_ok = await clear_tracker_workspace_event_ids(
        backend=backend,
        mark_reconcile_needed=not can_clean_remote,
        purge_id=ledger.purge_id,
        calendar_id=effective_cal_id,
    )
    if not ws_ok:
        return False

    if not include_remote:
        return True

    if not can_clean_remote:
        return False

    assert snapshot is not None
    eff_snapshot = (
        snapshot
        if snapshot.expected_calendar_id == bound_expected
        else TrackerPurgeSnapshot(
            user_id=snapshot.user_id,
            auth_epoch=snapshot.auth_epoch,
            calendar_id=effective_cal_id,
            granted_scopes=snapshot.granted_scopes,
            has_write_scope=snapshot.has_write_scope,
            access_token=snapshot.access_token,
            refresh_token=snapshot.refresh_token,
            expires_at=snapshot.expires_at,
            oauth_client_id=snapshot.oauth_client_id,
            provider_account_id=snapshot.provider_account_id,
            expected_calendar_id=bound_expected,
        )
    )
    remote_ok = await delete_tracker_remote_managed_events(
        snapshot=eff_snapshot,
        google_client=google_client,
        oauth_client=oauth_client,
        created_before=ledger.disconnected_at,
        total_timeout_s=total_timeout_s,
        max_attempts=max_attempts,
    )
    if not remote_ok:
        await _write_watchlist_reconcile_marker(
            backend, purge_id=ledger.purge_id, calendar_id=effective_cal_id
        )
        return False
    return True


async def run_tracker_remote_cleanup_post_commit(
    ledger: PurgeLedgerRow,
    *,
    snapshot: TrackerPurgeSnapshot | None = None,
    expected_calendar_id: str | None = None,
    workspace_backend_resolver: Any = None,
    google_client: GoogleCalendarClientProtocol | None = None,
    oauth_client: GoogleOAuthClientProtocol | None = None,
    total_timeout_s: float = TRACKER_REMOTE_CLEANUP_TOTAL_TIMEOUT_S,
    max_attempts: int = TRACKER_REMOTE_CLEANUP_MAX_ATTEMPTS,
) -> bool:
    """Execute remote Google Calendar managed-event cleanup STRICTLY AFTER the local purge
    transaction has committed and unblocked all threads.

    On full success, clears ``tracker_reconcile_needed = FALSE`` for this specific ``purge_id``.
    On timeout, failure, or skipped snapshot (e.g. account switch / missing write scope), leaves
    ``tracker_reconcile_needed = TRUE`` in PostgreSQL and writes the reconcile marker to
    ``watchlist.json`` so the operation remains safely retryable.
    """
    if not is_tracker_owner_calendar_ledger(ledger):
        return True

    bound_expected = (
        str(expected_calendar_id).strip()
        if expected_calendar_id is not None and str(expected_calendar_id).strip()
        else (
            ledger.tracker_calendar_id
            or (snapshot.expected_calendar_id if snapshot is not None else None)
        )
    )
    effective_cal_id = (
        snapshot.calendar_id
        if snapshot is not None and snapshot.calendar_id
        else (ledger.tracker_calendar_id or resolve_tracker_calendar_target_id(None))
    )
    if bound_expected and effective_cal_id != bound_expected:
        logger.warning(
            "[tracker-purge] post-commit remote delete refused: calendar_id mismatch for purge_id=%s",
            ledger.purge_id,
        )
        return False

    if not (
        snapshot_matches_purge_ledger(snapshot, ledger)
        and snapshot is not None
        and snapshot.has_write_scope
        and effective_cal_id
        and (snapshot.access_token or snapshot.refresh_token)
    ):
        return False

    eff_snapshot = (
        snapshot
        if snapshot.expected_calendar_id == bound_expected
        else TrackerPurgeSnapshot(
            user_id=snapshot.user_id,
            auth_epoch=snapshot.auth_epoch,
            calendar_id=effective_cal_id,
            granted_scopes=snapshot.granted_scopes,
            has_write_scope=snapshot.has_write_scope,
            access_token=snapshot.access_token,
            refresh_token=snapshot.refresh_token,
            expires_at=snapshot.expires_at,
            oauth_client_id=snapshot.oauth_client_id,
            provider_account_id=snapshot.provider_account_id,
            expected_calendar_id=bound_expected,
        )
    )

    remote_ok = await delete_tracker_remote_managed_events(
        snapshot=eff_snapshot,
        google_client=google_client,
        oauth_client=oauth_client,
        created_before=ledger.disconnected_at,
        total_timeout_s=total_timeout_s,
        max_attempts=max_attempts,
    )
    if remote_ok:
        await integrations_db.mark_tracker_reconcile_needed(
            ledger.purge_id, needed=False
        )
        return True

    # Remote cleanup failed or timed out -> keep tracker_reconcile_needed=True in DB and
    # best-effort stamp watchlist.json so it remains visible and retryable.
    try:
        automation_id = get_tracker_calendar_automation_id()
        if is_valid_tracker_automation_id(automation_id):
            assert automation_id is not None
            workspace_id = await _resolve_tracker_workspace_id(automation_id)
            if workspace_id:
                backend = (
                    await workspace_backend_resolver(workspace_id)
                    if workspace_backend_resolver is not None
                    else await _resolve_tracker_workspace_backend(
                        workspace_id, user_id=ledger.user_id
                    )
                )
                if backend is not None:
                    await _write_watchlist_reconcile_marker(
                        backend,
                        purge_id=ledger.purge_id,
                        calendar_id=effective_cal_id,
                    )
    except Exception:
        logger.warning(
            "[tracker-purge] failed to stamp watchlist reconcile marker after remote cleanup failure for purge_id=%s",
            ledger.purge_id,
            exc_info=True,
        )
    return False


def register_default_tracker_purge_handler() -> None:
    """Register ``purge_tracker_calendar_on_disconnect`` as the active Layer 6b handler."""
    from src.dalton.services.integration_data_purge import register_tracker_purge_handler

    register_tracker_purge_handler(purge_tracker_calendar_on_disconnect)


__all__ = [
    "LEGACY_GWS_BRIDGE_PATH",
    "LEGACY_GWS_MAX_TIMEOUT_S",
    "TRACKER_ALLOWED_OPERATIONS",
    "TRACKER_DEFAULT_TIMEZONE",
    "TRACKER_GCAL_MARKER",
    "TRACKER_GCAL_OLD_MARKERS",
    "TRACKER_GCAL_TRACKER_SUMMARY_RE",
    "TRACKER_REMOTE_CLEANUP_MAX_ATTEMPTS",
    "TRACKER_REMOTE_CLEANUP_TOTAL_TIMEOUT_S",
    "TRACKER_SCANS_REL_DIR",
    "TRACKER_STATE_DIR",
    "TRACKER_WATCHLIST_REL_PATH",
    "TRACKER_WRITE_OPERATIONS",
    "TRACKER_WRITE_SCOPE_MISSING_CODE",
    "TRACKER_WRITE_SCOPE_MISSING_MESSAGE",
    "TrackerPurgeSnapshot",
    "authorize_tracker_calendar_execution",
    "capture_tracker_purge_snapshot",
    "clear_tracker_workspace_event_ids",
    "delete_tracker_remote_managed_events",
    "execute_tracker_calendar_legacy_gws",
    "execute_tracker_calendar_official_mcp",
    "has_tracker_read_scope",
    "has_tracker_write_scope",
    "is_tracker_event",
    "is_tracker_owner_calendar_ledger",
    "is_valid_tracker_automation_id",
    "normalize_tracker_event",
    "parse_scope_tokens",
    "purge_tracker_calendar_on_disconnect",
    "register_default_tracker_purge_handler",
    "resolve_tracker_calendar_target_id",
    "run_tracker_remote_cleanup_post_commit",
    "snapshot_matches_purge_ledger",
    "with_tracker_marker",
]
