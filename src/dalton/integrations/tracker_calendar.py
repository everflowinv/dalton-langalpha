"""Dedicated earnings tracker calendar service: official MCP mapping and legacy bridge relay (§5.3).

Never logs OAuth tokens, bridge tokens, calendar IDs, or event contents.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
import logging
import os
import re
from typing import Any, Literal
import uuid
from zoneinfo import ZoneInfo

import httpx
from psycopg.rows import dict_row

from src.dalton.capabilities import (
    CapabilityId,
    has_capability,
    personal_integration_capability,
)
from src.dalton.database import user_integrations as integrations_db
from src.dalton.database.user_integrations import IntegrationStatus
from src.dalton.database.automation_reports import (
    _clean_identity,
    _early_identity_code,
    check_execution_identity,
    lock_report_execution,
)
from src.dalton.integrations.constants import (
    GOOGLE_CALENDAR_MIN_SCOPES,
    has_google_calendar_event_write_scope,
    parse_oauth_scope_tokens,
    scope_satisfied,
)
from src.dalton.integrations.feishu_calendar import (
    FEISHU_EARNINGS_REQUIRED_SCOPES,
    FeishuCalendarAPIError,
    FeishuCalendarClientProtocol,
    build_feishu_earnings_idempotency_key,
    classify_feishu_write_error,
    feishu_earnings_create_event,
    feishu_earnings_delete_event,
    feishu_earnings_get_event,
    feishu_earnings_list_events,
    get_feishu_calendar_client,
    verify_feishu_calendar_owner,
)
from src.dalton.integrations.google_calendar import (
    GoogleCalendarAPIError,
    GoogleCalendarClientProtocol,
    GoogleMCPElicitationRequired,
    build_google_list_events_args,
    format_local_datetime_for_tz,
    get_google_calendar_client,
    google_earnings_create_event,
    google_earnings_delete_event,
    google_earnings_get_event,
    google_earnings_list_events,
    verify_google_calendar_owner,
)
from src.dalton.integrations.lock_guard import assert_no_advisory_lock_held
from src.dalton.integrations.oauth_clients import (
    FeishuOAuthClientProtocol,
    GoogleOAuthClientProtocol,
)
from src.dalton.report_skills import automation_writes_tracker_calendar
from src.dalton.services.user_integrations_oauth import (
    PersonalIntegrationError,
    ensure_fresh_access_token,
    is_calendar_write_authorized,
    is_tracker_calendar_owner,
    is_tracker_calendar_write_authorized,
)
from src.dalton.settings import (
    get_dalton_research_admin_token,
    get_dalton_research_host_base_url,
    get_tracker_calendar_automation_id,
)
from src.server.database.pool import get_db_connection

logger = logging.getLogger(__name__)

TRACKER_DEFAULT_TIMEZONE = "America/New_York"
TRACKER_ALLOWED_OPERATIONS: frozenset[str] = frozenset(
    {"list_events", "insert_event", "delete_event", "health_check"}
)
TRACKER_WRITE_OPERATIONS: frozenset[str] = frozenset({"insert_event", "delete_event"})


@dataclass(frozen=True, slots=True)
class PinnedTrackerTarget:
    """Explicit connection identity, auth epoch, and sub-calendar pinned across a multi-step flow."""

    oauth_client_id: str
    provider_account_id: str
    auth_epoch: int
    calendar_id: str

TRACKER_WRITE_SCOPE_MISSING_CODE = "tracker_calendar_write_scope_missing"
TRACKER_WRITE_SCOPE_MISSING_MESSAGE = (
    "财报日历写入需要财报日历属主在「设置 → 集成 → Google 日历」额外授予财报日历写入权限；未授予前请保持 legacy_gws"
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
    return parse_oauth_scope_tokens(scopes)


def has_tracker_write_scope(scopes: str | Collection[str] | None) -> bool:
    """Return True if granted scopes include Google Calendar event write permission."""
    return has_google_calendar_event_write_scope(scopes)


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
                code = check_execution_identity(row, identity)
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


def _pinned_target_matches(
    pinned: PinnedTrackerTarget,
    *,
    oauth_client_id: str | None,
    provider_account_id: str | None,
    auth_epoch: int | None,
    calendar_id: str | None,
) -> bool:
    return (
        str(oauth_client_id or "").strip() == str(pinned.oauth_client_id).strip()
        and str(provider_account_id or "").strip() == str(pinned.provider_account_id).strip()
        and auth_epoch is not None
        and int(auth_epoch) == int(pinned.auth_epoch)
        and str(calendar_id or "").strip() == str(pinned.calendar_id).strip()
    )


async def execute_tracker_calendar_official_mcp(
    *,
    owner_id: str,
    operation: str,
    arguments: Mapping[str, Any],
    google_client: GoogleCalendarClientProtocol | None = None,
    oauth_client: GoogleOAuthClientProtocol | None = None,
    now_et: datetime | None = None,
    pinned_target: PinnedTrackerTarget | None = None,
    preserve_legacy_description: bool = False,
    expected_summary_marker: str | None = None,
    expected_description_marker: str | None = None,
) -> tuple[dict[str, Any], str]:
    """Execute one tracker calendar operation via Google official Calendar MCP.

    Returns ``(payload, calendar_id)`` where ``payload`` matches ``_gcal_run``'s contract.
    When ``pinned_target`` is supplied, the executor rejects execution before any token
    refresh or MCP call if the active connection identity, ``auth_epoch``, or resolved
    sub-calendar differs from the pinned target.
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

    if pinned_target is not None and (
        conn_row.status
        in (
            IntegrationStatus.DISCONNECT_PENDING,
            IntegrationStatus.REVOKED_PURGING,
            IntegrationStatus.NEEDS_REAUTH,
        )
        or not _pinned_target_matches(
            pinned_target,
            oauth_client_id=conn_row.oauth_client_id,
            provider_account_id=conn_row.provider_account_id,
            auth_epoch=conn_row.auth_epoch,
            calendar_id=calendar_id,
        )
    ):
        err_data = (
            {"calendar_ok": False, "backend": "official_mcp"}
            if operation == "health_check"
            else None
        )
        return (
            _gcal_failure(
                "pinned_target_mismatch",
                "pinned_target_mismatch",
                "财报日历当前连接、授权代次或目标子日历与固定目标不一致，已拒绝执行。",
                "权限或额度",
                data=err_data,
            ),
            "",
        )

    # Decision #2 & Round 2 Item 7/8: write operations under official_mcp MUST be rejected
    # at entry when running under core profile, when caller is no longer the owner, when
    # write permission was not explicitly authorized (even if historical write scopes came
    # back via include_granted_scopes=true / sibling rows), or when write scope is absent.
    if operation in TRACKER_WRITE_OPERATIONS and not is_tracker_calendar_write_authorized(
        conn_row, user_id=owner_id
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

    # Bind token, explicit write authorization bit, scopes, and target sub-calendar
    # strictly to the SAME (oauth_client_id, provider_account_id, auth_epoch) snapshot.
    # Never mix pre-refresh conn_row preferences or calendar_id with a post-refresh token.
    bound_row = await integrations_db.get_connection(
        owner_id, "google", "calendar", decrypt_tokens=False
    )
    if (
        bound_row is None
        or bound_row.oauth_client_id != fresh.oauth_client_id
        or bound_row.provider_account_id != fresh.provider_account_id
        or bound_row.auth_epoch != fresh.auth_epoch
        or bound_row.status
        in (
            IntegrationStatus.DISCONNECT_PENDING,
            IntegrationStatus.REVOKED_PURGING,
            IntegrationStatus.NEEDS_REAUTH,
        )
    ):
        err_data = (
            {"calendar_ok": False, "backend": "official_mcp"}
            if operation == "health_check"
            else None
        )
        return (
            _gcal_failure(
                "integration_epoch_revoked",
                "integration_epoch_revoked",
                "财报日历连接身份或授权代次已变更，请重试。",
                "权限或额度",
                data=err_data,
            ),
            "",
        )

    bound_prefs = dict(bound_row.preferences or {})
    calendar_id = resolve_tracker_calendar_target_id(bound_row)
    tz_name = (
        str(bound_prefs.get("tracker_calendar_time_zone") or "").strip()
        or TRACKER_DEFAULT_TIMEZONE
    )
    try:
        ZoneInfo(tz_name)
    except Exception:
        tz_name = TRACKER_DEFAULT_TIMEZONE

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

    if pinned_target is not None and not (
        _pinned_target_matches(
            pinned_target,
            oauth_client_id=bound_row.oauth_client_id,
            provider_account_id=bound_row.provider_account_id,
            auth_epoch=bound_row.auth_epoch,
            calendar_id=calendar_id,
        )
        and _pinned_target_matches(
            pinned_target,
            oauth_client_id=fresh.oauth_client_id,
            provider_account_id=fresh.provider_account_id,
            auth_epoch=fresh.auth_epoch,
            calendar_id=calendar_id,
        )
    ):
        err_data = (
            {"calendar_ok": False, "backend": "official_mcp"}
            if operation == "health_check"
            else None
        )
        return (
            _gcal_failure(
                "pinned_target_mismatch",
                "pinned_target_mismatch",
                "财报日历当前连接、授权代次或目标子日历与固定目标不一致，已拒绝执行。",
                "权限或额度",
                data=err_data,
            ),
            "",
        )

    # Re-verify explicit write authorization & scope on the bound connection row AND the
    # token snapshot's preferences (if present) so concurrent read-only re-auth, account
    # switch, or sibling downgrade immediately blocks writes.
    fresh_prefs_write_ok = (
        fresh.preferences is None
        or fresh.preferences.get("tracker_calendar_write_authorized") is True
    )
    if operation in TRACKER_WRITE_OPERATIONS and not (
        fresh_prefs_write_ok
        and is_tracker_calendar_write_authorized(
            bound_row, user_id=owner_id, granted_scopes=fresh.granted_scopes
        )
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
            if preserve_legacy_description:
                raw_desc = validated["description"]
                if not is_tracker_event({"summary": validated["summary"], "description": raw_desc}):
                    return (
                        _gcal_param_error(
                            "历史标记写入样本必须已包含合法财报标题与历史受管标记。",
                            error_code="invalid_tracker_marker",
                        ),
                        calendar_id,
                    )
                marked_desc = raw_desc
            else:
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
            if not preserve_legacy_description and TRACKER_GCAL_MARKER not in event["description"]:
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
        existing_id = str(existing.get("id") or existing.get("eventId") or "").strip()
        if existing_id != event_id:
            return (
                _gcal_failure(
                    "refused_event_id_mismatch",
                    "refused_event_id_mismatch",
                    "读回事件 ID 与请求删除的 ID 不一致，已拒绝删除。",
                    "上游不可用",
                ),
                calendar_id,
            )
        if expected_summary_marker and expected_summary_marker not in str(existing.get("summary") or ""):
            return (
                _gcal_failure(
                    "refused_marker_mismatch",
                    "refused_marker_mismatch",
                    "读回事件标题标记与预期不一致，已拒绝删除。",
                    "没有匹配",
                ),
                calendar_id,
            )
        if expected_description_marker and expected_description_marker not in str(existing.get("description") or ""):
            return (
                _gcal_failure(
                    "refused_marker_mismatch",
                    "refused_marker_mismatch",
                    "读回事件正文标记与预期不一致，已拒绝删除。",
                    "没有匹配",
                ),
                calendar_id,
            )

        # Re-read the live connection right before issuing delete_event so any
        # disconnect, rebind, auth_epoch change, calendar switch, status change,
        # or write-permission revocation during get_event aborts with zero delete.
        latest_row = await integrations_db.get_connection(
            owner_id, "google", "calendar", decrypt_tokens=False
        )
        latest_calendar_id = (
            resolve_tracker_calendar_target_id(latest_row) if latest_row is not None else ""
        )
        if (
            latest_row is None
            or latest_row.status != IntegrationStatus.CONNECTED
            or latest_row.oauth_client_id != fresh.oauth_client_id
            or latest_row.provider_account_id != fresh.provider_account_id
            or latest_row.auth_epoch != fresh.auth_epoch
            or not latest_calendar_id
            or latest_calendar_id != calendar_id
            or (
                pinned_target is not None
                and not _pinned_target_matches(
                    pinned_target,
                    oauth_client_id=latest_row.oauth_client_id,
                    provider_account_id=latest_row.provider_account_id,
                    auth_epoch=latest_row.auth_epoch,
                    calendar_id=latest_calendar_id,
                )
            )
            or not is_tracker_calendar_write_authorized(latest_row, user_id=owner_id)
        ):
            return (
                _gcal_failure(
                    "connection_changed",
                    "connection_changed",
                    "删除前复核发现财报日历连接已变化，已拒绝删除。",
                    "权限或额度",
                ),
                "",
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
) -> tuple[dict[str, Any], str]:
    """Forward a tracker calendar call to host `legacy-gws` on `dalton-research-host` (`:8951`)."""
    assert_no_advisory_lock_held("tracker_calendar.legacy_gws")
    if not has_capability(CapabilityId.FUND_AUTOMATIONS):
        return (
            _gcal_failure(
                "capability_disabled",
                "capability_disabled",
                "基金自动化能力未启用。",
                "上游不可用",
                data={"calendar_ok": False} if operation == "health_check" else None,
            ),
            "",
        )
    base_url = get_dalton_research_host_base_url().rstrip("/")
    token = get_dalton_research_admin_token()
    missing_msg = "DALTON_RESEARCH_HOST_URL 或 DALTON_RESEARCH_ADMIN_TOKEN 未配置。"
    if not base_url or not token:
        return (
            _gcal_failure(
                "bridge_not_configured",
                "bridge_not_configured",
                missing_msg,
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
        "X-Dalton-Research-Admin-Token": token,
    }
    body = {
        "operation": operation,
        "arguments": dict(arguments),
        "timeout_s": clamped_timeout,
    }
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
# Per-user earnings calendar sync, binding guard & dual-provider dispatch
# ---------------------------------------------------------------------------

EARNINGS_CALENDAR_AUTOMATION_NAME = "dalton-my-earnings-calendar"
EARNINGS_CALENDAR_METADATA_KEY = "earnings_calendar"
EARNINGS_CALENDAR_SKILL_NAME = "dalton-earnings-calendar-sync"
EARNINGS_CALENDAR_DEFAULT_CRON = "0 7 * * 6"
EARNINGS_CALENDAR_FIXED_INSTRUCTION = (
    f"读取并执行 {EARNINGS_CALENDAR_SKILL_NAME} 技能，按本周隔离名单核查官方财报披露日并同步至本人绑定的日历。"
)
EARNINGS_CALENDAR_PROVIDERS: frozenset[str] = frozenset({"google", "feishu"})
EARNINGS_CALENDAR_BINDING_PROTECTED_CODE = "earnings_calendar_binding_protected"
_FORBIDDEN_PLAN_CALENDAR_KEYS: frozenset[str] = frozenset(
    {
        "attendees",
        "addedAttendees",
        "removedAttendeeEmails",
        "need_notification",
        "notificationLevel",
        "send_updates",
        "sendUpdates",
        "reminders",
        "overrideReminders",
        "use_default_reminders",
        "useDefaultReminders",
        "location",
    }
)


def enabled_earnings_calendar_providers(
    *,
    capabilities: frozenset[CapabilityId] | None = None,
) -> list[str]:
    """Return enabled personal calendar providers via ``personal_integration_capability``."""
    enabled: list[str] = []
    for provider in ("google", "feishu"):
        cap = personal_integration_capability(provider, "calendar")
        if cap is not None and has_capability(cap, capabilities=capabilities):
            enabled.append(provider)
    return enabled


def earnings_calendar_marker_for(automation_id: str) -> str:
    """Return the per-automation managed marker line embedded in event descriptions."""
    cleaned = str(automation_id or "").strip().lower()
    if not cleaned:
        raise ValueError("automation_id is required for earnings calendar marker")
    return f"{TRACKER_GCAL_MARKER} | automation_id={cleaned}"


def with_earnings_calendar_marker(description: str, *, automation_id: str) -> str:
    """Append the per-automation managed marker line if absent."""
    marker = earnings_calendar_marker_for(automation_id)
    text = str(description or "").rstrip()
    if marker in text:
        return text
    if not text:
        return marker
    return f"{text}\n{marker}"


def is_earnings_calendar_event_for_automation(
    event: Mapping[str, Any],
    *,
    automation_id: str,
) -> bool:
    """Return True iff ``event`` carries the managed earnings title and exact ``automation_id`` marker."""
    cleaned_auto = str(automation_id or "").strip().lower()
    if not cleaned_auto:
        return False
    summary = event.get("summary") if isinstance(event.get("summary"), str) else ""
    description = event.get("description") if isinstance(event.get("description"), str) else ""
    if TRACKER_GCAL_TRACKER_SUMMARY_RE.match(summary) is None:
        return False
    return earnings_calendar_marker_for(cleaned_auto) in description


def has_earnings_calendar_binding(row_or_meta: Any) -> bool:
    """Return True if an automation row or metadata mapping holds a non-None ``earnings_calendar`` binding."""
    if not isinstance(row_or_meta, Mapping):
        return False
    meta = row_or_meta.get("metadata") if "metadata" in row_or_meta else row_or_meta
    if not isinstance(meta, Mapping):
        return False
    return meta.get(EARNINGS_CALENDAR_METADATA_KEY) is not None


def normalize_earnings_calendar_binding(raw: Any) -> dict[str, Any]:
    """Validate and normalize ``metadata.earnings_calendar`` to canonical ``{provider, calendar_id, tickers}``."""
    from src.dalton.watchlist.service import normalize_tickers_input

    if not isinstance(raw, Mapping):
        raise ValueError("earnings_calendar binding must be a mapping")
    provider = str(raw.get("provider") or "").strip().lower()
    if provider not in EARNINGS_CALENDAR_PROVIDERS:
        raise ValueError("earnings_calendar.provider must be 'google' or 'feishu'")
    calendar_id = str(raw.get("calendar_id") or "").strip()
    if not calendar_id:
        raise ValueError("earnings_calendar.calendar_id is required")
    tickers = normalize_tickers_input(raw.get("tickers"))
    return {
        "provider": provider,
        "calendar_id": calendar_id,
        "tickers": tickers,
    }


def extract_earnings_calendar_binding(metadata: Any) -> dict[str, Any] | None:
    """Extract and normalize ``metadata.earnings_calendar``, or return ``None`` if absent/invalid."""
    if not isinstance(metadata, Mapping):
        return None
    raw = metadata.get(EARNINGS_CALENDAR_METADATA_KEY)
    if raw is None:
        return None
    try:
        return normalize_earnings_calendar_binding(raw)
    except ValueError:
        return None


def _raw_ws_value(value: Any) -> Any:
    """Unwrap ``uuid.UUID`` to its string form without stripping or case-folding strings."""
    return str(value) if isinstance(value, uuid.UUID) else value


def _strict_json_equal(left: Any, right: Any) -> bool:
    """Strict structural & type equality (distinguishing ``bool`` vs ``int``, keys, order, whitespace)."""
    if type(left) is not type(right):
        return False
    if isinstance(left, Mapping):
        if left.keys() != right.keys():
            return False
        return all(_strict_json_equal(left[k], right[k]) for k in left)
    if isinstance(left, list):
        if len(left) != len(right):
            return False
        return all(_strict_json_equal(a, b) for a, b in zip(left, right))
    return left == right


def _make_binding_refusal(message: str, *, field: str) -> Any:
    from src.server.services.automations.lifecycle import AutomationRefusal

    exc = AutomationRefusal(message, field=field)
    exc.schedule_error_code = EARNINGS_CALENDAR_BINDING_PROTECTED_CODE  # type: ignore[attr-defined]
    return exc


def guard_earnings_calendar_binding_write(
    *,
    existing: Mapping[str, Any] | None,
    candidate: Mapping[str, Any],
    mode: Literal["write", "rollback"] = "write",
    raw_fields: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Single guard protecting the 5 server-fixed fields of a personal earnings-calendar task.

    Protected fields: ``name``, ``instruction``, ``scope``, ``workspace_id``, and
    ``metadata.earnings_calendar`` (compared by raw values: no whitespace stripping,
    strict type/key equality on the binding object).

    - ``mode="write"`` (REST create/PATCH, LiveFS file sync, company writes, non-calendar Dalton schedule):
      - Rejects creating or adding ``metadata.earnings_calendar`` outside the server assembly path,
        and rejects writing/altering ``metadata.earnings_calendar`` on any non-personal task.
      - For an existing personal task with ``metadata.earnings_calendar``: any supplied protected
        field strictly identical to stored state is preserved (keeping ``scope="personal"``);
        any difference (or stripping ``earnings_calendar`` from ``metadata``) raises ``AutomationRefusal``.
    - ``mode="rollback"`` (``automation_recycle.rollback_automation``):
      - For a task with ``metadata.earnings_calendar``, returns the 5 current field values to
        preserve while letting all other fields roll back.
    """
    existing_meta = (
        existing.get("metadata")
        if isinstance(existing, Mapping) and isinstance(existing.get("metadata"), Mapping)
        else {}
    )
    existing_has_binding = has_earnings_calendar_binding(existing)

    if mode == "rollback":
        if not existing_has_binding:
            return {}
        assert existing is not None
        return {
            "name": existing.get("name"),
            "instruction": existing.get("instruction"),
            "scope": existing.get("scope") if existing.get("scope") is not None else "personal",
            "workspace_id": (
                str(existing["workspace_id"])
                if existing.get("workspace_id") is not None
                else None
            ),
            "metadata": dict(existing_meta),
        }

    cand_has_meta = "metadata" in candidate and candidate.get("metadata") is not None
    cand_meta = candidate.get("metadata") if cand_has_meta else None
    cand_sets_binding = (
        isinstance(cand_meta, Mapping)
        and cand_meta.get(EARNINGS_CALENDAR_METADATA_KEY) is not None
    )

    if existing is not None and existing.get("scope") not in (None, "personal"):
        if cand_sets_binding or existing_has_binding:
            raise _make_binding_refusal(
                "非个人任务不能写入或修改财报日历绑定（metadata.earnings_calendar）。",
                field="metadata",
            )
        return {}

    if not existing_has_binding:
        if cand_sets_binding:
            raise _make_binding_refusal(
                "个人财报日历绑定只能通过本人对话中的 dalton_schedule_automation 配置，不能直接创建或写入。",
                field="metadata",
            )
        return {}

    assert existing is not None
    existing_name = existing.get("name")
    existing_instruction = existing.get("instruction")
    existing_scope = existing.get("scope") if existing.get("scope") is not None else "personal"
    existing_ws = _raw_ws_value(existing.get("workspace_id"))
    existing_binding = existing_meta.get(EARNINGS_CALENDAR_METADATA_KEY)

    if "name" in candidate and candidate.get("name") is not None:
        if candidate.get("name") != existing_name:
            raise _make_binding_refusal(
                "个人财报日历任务的名称由服务端固定，不能修改。",
                field="name",
            )

    if "instruction" in candidate and candidate.get("instruction") is not None:
        if candidate.get("instruction") != existing_instruction:
            raise _make_binding_refusal(
                "个人财报日历任务的执行指令由服务端固定，不能修改。",
                field="instruction",
            )

    if "workspace_id" in candidate:
        if _raw_ws_value(candidate.get("workspace_id")) != existing_ws:
            raise _make_binding_refusal(
                "个人财报日历任务固定运行在本人 Home，不能修改 workspace_id。",
                field="workspace_id",
            )

    if raw_fields is not None:
        if "scope" in raw_fields and raw_fields.get("scope") is not None:
            if raw_fields.get("scope") != existing_scope:
                raise _make_binding_refusal(
                    "个人财报日历任务固定为 personal，不能修改 scope。",
                    field="scope",
                )
        elif isinstance(candidate, dict) and "scope" in candidate:
            if candidate.get("scope") != existing_scope:
                candidate.pop("scope", None)
    elif "scope" in candidate and candidate.get("scope") is not None:
        if candidate.get("scope") != existing_scope:
            raise _make_binding_refusal(
                "个人财报日历任务固定为 personal，不能修改 scope。",
                field="scope",
            )

    if cand_has_meta:
        if not isinstance(cand_meta, Mapping):
            raise _make_binding_refusal(
                "个人财报日历绑定由服务端受控维护，不能直接修改或移除。",
                field="metadata",
            )
        if not _strict_json_equal(
            cand_meta.get(EARNINGS_CALENDAR_METADATA_KEY), existing_binding
        ):
            raise _make_binding_refusal(
                "个人财报日历绑定（metadata.earnings_calendar）只能通过本人对话中的 dalton_schedule_automation 改绑，不能直接修改或移除。",
                field="metadata",
            )

    return {}


def guard_earnings_calendar_create(data: Any, workspace_id: Any, metadata: Any) -> None:
    """Thin lifecycle create hook delegating raw upstream arguments to ``guard_earnings_calendar_binding_write``."""
    guard_earnings_calendar_binding_write(
        existing=None,
        candidate={
            "name": getattr(data, "name", None),
            "instruction": getattr(data, "instruction", None),
            "workspace_id": workspace_id,
            "metadata": metadata,
        },
        mode="write",
    )


def guard_earnings_calendar_locked_update(
    locked_row: Mapping[str, Any],
    effective_kwargs: dict[str, Any],
    raw_fields: Mapping[str, Any] | None = None,
) -> None:
    """Thin lifecycle row-lock update hook delegating to ``guard_earnings_calendar_binding_write``."""
    guard_earnings_calendar_binding_write(
        existing=locked_row,
        candidate=effective_kwargs,
        mode="write",
        raw_fields=raw_fields,
    )


async def verify_user_calendar_binding_target(
    *,
    user_id: str,
    provider: str,
    calendar_id: str,
    google_client: GoogleCalendarClientProtocol | None = None,
    feishu_client: FeishuCalendarClientProtocol | None = None,
    google_oauth_client: GoogleOAuthClientProtocol | None = None,
    feishu_oauth_client: FeishuOAuthClientProtocol | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Verify capability, personal connection, write authorization, and calendar ``owner`` role."""
    prov = str(provider or "").strip().lower()
    cal_id = str(calendar_id or "").strip()
    if prov not in EARNINGS_CALENDAR_PROVIDERS:
        return None, {
            "ok": False,
            "error": "invalid_calendar_provider",
            "message": "calendar_provider 仅支持 'google' 或 'feishu'。",
        }
    if not cal_id:
        return None, {
            "ok": False,
            "error": "missing_calendar_id",
            "message": "请指定目标日历 calendar_id。",
        }
    cap = personal_integration_capability(prov, "calendar")
    if cap is None or not has_capability(cap):
        return None, {
            "ok": False,
            "error": "capability_disabled",
            "message": f"当前部署未开启 {prov} 日历能力。",
        }

    conn_row = await integrations_db.get_connection(
        user_id, prov, "calendar", decrypt_tokens=False
    )
    if conn_row is None:
        return None, {
            "ok": False,
            "error": "not_connected",
            "message": f"你尚未连接 {prov} 日历，请先在「设置 → 外部集成」完成连接并授予日历写入权限。",
        }
    if conn_row.status == IntegrationStatus.NEEDS_REAUTH:
        return None, {
            "ok": False,
            "error": "needs_reauth",
            "message": f"你的 {prov} 日历授权已失效，请前往「设置 → 外部集成」重新授权后再试。",
        }
    if conn_row.status != IntegrationStatus.CONNECTED:
        return None, {
            "ok": False,
            "error": "not_connected",
            "message": f"你的 {prov} 日历连接当前不可用，请先在「设置 → 外部集成」重新连接后再试。",
        }
    if not is_calendar_write_authorized(conn_row):
        return None, {
            "ok": False,
            "error": "calendar_write_scope_missing",
            "message": f"你的 {prov} 日历尚未授予写入权限，请先在「设置 → 外部集成」开启日历写入授权。",
        }

    req_scopes = (
        GOOGLE_CALENDAR_MIN_SCOPES
        if prov == "google"
        else FEISHU_EARNINGS_REQUIRED_SCOPES
    )
    try:
        fresh = await ensure_fresh_access_token(
            user_id,
            prov,
            "calendar",
            required_scopes=req_scopes,
            google_client=google_oauth_client,
            feishu_client=feishu_oauth_client,
        )
    except PersonalIntegrationError as exc:
        return None, {
            "ok": False,
            "error": exc.code,
            "message": str(exc),
        }

    bound_row = await integrations_db.get_connection(
        user_id, prov, "calendar", decrypt_tokens=False
    )
    if (
        bound_row is None
        or bound_row.status != IntegrationStatus.CONNECTED
        or bound_row.auth_epoch != fresh.auth_epoch
        or bound_row.provider_account_id != fresh.provider_account_id
    ):
        return None, {
            "ok": False,
            "error": "integration_epoch_revoked",
            "message": "日历连接身份或授权代次已变更，请重试。",
        }
    if not is_calendar_write_authorized(bound_row, granted_scopes=fresh.granted_scopes):
        return None, {
            "ok": False,
            "error": "calendar_write_scope_missing",
            "message": f"你的 {prov} 日历尚未授予写入权限，请先在「设置 → 外部集成」开启日历写入授权。",
        }

    try:
        if prov == "google":
            g_cli = google_client or get_google_calendar_client()
            owned_cal = await verify_google_calendar_owner(
                g_cli, access_token=fresh.access_token, calendar_id=cal_id
            )
        else:
            f_cli = feishu_client or get_feishu_calendar_client()
            owned_cal = await verify_feishu_calendar_owner(
                f_cli, access_token=fresh.access_token, calendar_id=cal_id
            )
    except (GoogleCalendarAPIError, FeishuCalendarAPIError) as exc:
        return None, {
            "ok": False,
            "error": "calendar_owner_check_failed",
            "message": f"核验日历所有权失败：{exc}",
        }

    if owned_cal is None:
        return None, {
            "ok": False,
            "error": "calendar_not_owned",
            "message": "只能选择你本人拥有的日历（owner），不支持写入共享或他人日历。",
        }

    return {
        "provider": prov,
        "calendar_id": str(owned_cal.get("calendar_id") or cal_id).strip(),
        "calendar": owned_cal,
        "provider_account_id": fresh.provider_account_id,
        "auth_epoch": fresh.auth_epoch,
        "access_token": fresh.access_token,
    }, None


def _earnings_event_times(day_str: str, timing: str) -> tuple[dict[str, str], dict[str, str]]:
    parsed_day = date.fromisoformat(day_str)
    if timing == "BMO":
        return (
            {"dateTime": f"{day_str}T08:00:00", "timeZone": TRACKER_DEFAULT_TIMEZONE},
            {"dateTime": f"{day_str}T08:30:00", "timeZone": TRACKER_DEFAULT_TIMEZONE},
        )
    if timing == "AMC":
        return (
            {"dateTime": f"{day_str}T16:00:00", "timeZone": TRACKER_DEFAULT_TIMEZONE},
            {"dateTime": f"{day_str}T16:30:00", "timeZone": TRACKER_DEFAULT_TIMEZONE},
        )
    nxt = (parsed_day + timedelta(days=1)).isoformat()
    return {"date": day_str}, {"date": nxt}


def _earnings_event_clock_et(value: Any) -> datetime | None:
    if not isinstance(value, Mapping):
        return None
    stamp = value.get("dateTime")
    if not isinstance(stamp, str) or not stamp.strip():
        return None
    text = stamp.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        zone_name = str(value.get("timeZone") or TRACKER_DEFAULT_TIMEZONE).strip()
        try:
            parsed = parsed.replace(tzinfo=ZoneInfo(zone_name))
        except Exception:
            return None
    return parsed.astimezone(ZoneInfo(TRACKER_DEFAULT_TIMEZONE))


def _earnings_slot_matches(event: Mapping[str, Any], day_str: str, timing: str) -> bool:
    start = event.get("start")
    end = event.get("end")
    target = date.fromisoformat(day_str)
    et = ZoneInfo(TRACKER_DEFAULT_TIMEZONE)
    if timing in ("BMO", "AMC"):
        start_at = _earnings_event_clock_et(start)
        end_at = _earnings_event_clock_et(end)
        if start_at is None or end_at is None:
            return False
        hour = 8 if timing == "BMO" else 16
        exp_start = datetime.combine(target, datetime.min.time(), tzinfo=et).replace(hour=hour)
        exp_end = exp_start + timedelta(minutes=30)
        return start_at == exp_start and end_at == exp_end
    if not isinstance(start, Mapping) or not isinstance(end, Mapping):
        return False
    if start.get("dateTime") or end.get("dateTime"):
        return False
    nxt = (target + timedelta(days=1)).isoformat()
    return start.get("date") == day_str and end.get("date") == nxt


def _build_backend_earnings_event(
    item: Mapping[str, Any],
    *,
    scan_date: str,
    automation_id: str,
) -> dict[str, Any]:
    ticker = str(item.get("ticker") or "").strip().upper()
    name = str(item.get("name") or ticker).strip() or ticker
    day_str = str(item.get("date") or "").strip()
    if not ticker or TRACKER_GCAL_DATE_RE.fullmatch(day_str) is None:
        raise ValueError("invalid ticker or date")
    date.fromisoformat(day_str)
    raw_timing = str(item.get("timing") or "TBD").strip().upper()
    timing = raw_timing if raw_timing in ("BMO", "AMC") else "TBD"
    tag = timing if timing in ("BMO", "AMC") else "时间未定"
    quarter = str(item.get("quarter") or "").strip()
    source = str(item.get("source") or "").strip()
    confidence = str(item.get("confidence") or "").strip()
    summary = f"{name} ({ticker}) Earnings — {quarter} [{tag}]"
    if len(summary) > TRACKER_GCAL_SUMMARY_MAX or TRACKER_GCAL_TRACKER_SUMMARY_RE.match(summary) is None:
        raise ValueError("invalid generated summary")
    desc_lines = [line for line in (source, f"Scanned {scan_date}", f"Confidence: {confidence}" if confidence else "") if line]
    description = with_earnings_calendar_marker("\n".join(desc_lines), automation_id=automation_id)
    if len(description) > TRACKER_GCAL_DESCRIPTION_MAX:
        raise ValueError("description too long")
    start, end = _earnings_event_times(day_str, timing)
    return {
        "ticker": ticker,
        "name": name,
        "date": day_str,
        "timing": timing,
        "summary": summary,
        "description": description,
        "start": start,
        "end": end,
    }


def _has_forbidden_calendar_keys(obj: Any) -> str | None:
    if isinstance(obj, Mapping):
        for key in obj:
            if str(key) in _FORBIDDEN_PLAN_CALENDAR_KEYS and obj[key] is not None:
                return str(key)
    return None


def _validate_earnings_sync_plan(
    plan: Mapping[str, Any],
    *,
    expected_provider: str,
    expected_calendar_id: str,
    expected_automation_id: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    forbidden = _has_forbidden_calendar_keys(plan)
    if forbidden is not None:
        return None, {
            "ok": False,
            "status": "forbidden_calendar_parameter",
            "error": "forbidden_calendar_parameter",
            "message": f"财报日历同步不接受普通日历参数 '{forbidden}'。",
        }
    plan_binding = plan.get("binding")
    if not isinstance(plan_binding, Mapping):
        return None, {
            "ok": False,
            "status": "plan_binding_missing",
            "error": "plan_binding_missing",
            "message": "同步计划缺少生成时绑定信息（plan.binding），已拒绝写入。",
        }
    plan_provider = str(plan_binding.get("provider") or "").strip().lower()
    plan_cal_id = str(plan_binding.get("calendar_id") or "").strip()
    plan_auto_id = str(plan_binding.get("automation_id") or "").strip().lower()
    if (
        plan_provider != expected_provider
        or plan_cal_id != expected_calendar_id
        or (plan_auto_id and plan_auto_id != expected_automation_id.lower())
    ):
        return None, {
            "ok": False,
            "status": "plan_binding_mismatch",
            "error": "plan_binding_mismatch",
            "message": "同步计划中的日历绑定与任务当前绑定不一致，已拒绝本轮写入，请按新绑定重跑。",
        }

    scan_date = str(plan.get("scan_date") or "").strip()
    if scan_date:
        if TRACKER_GCAL_DATE_RE.fullmatch(scan_date) is None:
            return None, {
                "ok": False,
                "status": "invalid_arguments",
                "error": "invalid_arguments",
                "message": "plan.scan_date 必须为 YYYY-MM-DD。",
            }
        try:
            date.fromisoformat(scan_date)
        except ValueError:
            return None, {
                "ok": False,
                "status": "invalid_arguments",
                "error": "invalid_arguments",
                "message": "plan.scan_date 不是有效日期。",
            }
    else:
        scan_date = datetime.now(ZoneInfo(TRACKER_DEFAULT_TIMEZONE)).date().isoformat()

    raw_upserts = plan.get("upserts")
    if raw_upserts is None:
        raw_upserts = plan.get("items") or []
    if not isinstance(raw_upserts, list):
        return None, {
            "ok": False,
            "status": "invalid_arguments",
            "error": "invalid_arguments",
            "message": "plan.upserts 必须为列表。",
        }
    validated_upserts: list[dict[str, Any]] = []
    for item in raw_upserts:
        if not isinstance(item, Mapping):
            return None, {
                "ok": False,
                "status": "invalid_arguments",
                "error": "invalid_arguments",
                "message": "plan.upserts 每项必须为对象。",
            }
        bad_key = _has_forbidden_calendar_keys(item)
        if bad_key is not None:
            return None, {
                "ok": False,
                "status": "forbidden_calendar_parameter",
                "error": "forbidden_calendar_parameter",
                "message": f"财报日历同步不接受普通日历参数 '{bad_key}'。",
            }
        action = str(item.get("action") or "add").strip().lower()
        if action not in ("add", "replace"):
            return None, {
                "ok": False,
                "status": "invalid_arguments",
                "error": "invalid_arguments",
                "message": "plan.upserts[].action 仅支持 'add' 或 'replace'。",
            }
        try:
            ev_fields = _build_backend_earnings_event(
                item,
                scan_date=scan_date,
                automation_id=expected_automation_id,
            )
        except ValueError as exc:
            return None, {
                "ok": False,
                "status": "invalid_arguments",
                "error": "invalid_arguments",
                "message": f"计划条目参数无效：{exc}",
            }
        old_event_id = str(item.get("old_event_id") or "").strip() or None
        validated_upserts.append(
            {
                "action": action,
                "old_event_id": old_event_id,
                **ev_fields,
            }
        )

    raw_deletes = plan.get("deletes") or []
    if not isinstance(raw_deletes, list):
        return None, {
            "ok": False,
            "status": "invalid_arguments",
            "error": "invalid_arguments",
            "message": "plan.deletes 必须为字符串列表。",
        }
    validated_deletes: list[str] = []
    for raw_del in raw_deletes:
        if not isinstance(raw_del, str) or not raw_del.strip():
            return None, {
                "ok": False,
                "status": "invalid_arguments",
                "error": "invalid_arguments",
                "message": "plan.deletes 仅接受非空事件 ID 字符串。",
            }
        validated_deletes.append(raw_del.strip())

    return {
        "scan_date": scan_date,
        "upserts": validated_upserts,
        "deletes": validated_deletes,
    }, None


def _format_earnings_sync_upstream_error(
    exc: Exception,
    *,
    is_check_mode: bool,
) -> dict[str, Any]:
    extra_check = {"calendar_ok": False} if is_check_mode else {}
    if isinstance(exc, FeishuCalendarAPIError):
        classified = classify_feishu_write_error(exc)
        if classified is not None:
            err_code, err_msg, err_extra = classified
            return {
                "ok": False,
                "status": err_code,
                "error": err_code,
                "message": err_msg,
                **err_extra,
                **extra_check,
            }
        return {
            "ok": False,
            "status": "upstream_error",
            "error": "upstream_error",
            "message": f"飞书日历调用失败：{exc}",
            **extra_check,
        }
    status_code = getattr(exc, "status_code", None)
    err_code = "not_authorized" if status_code in (401, 403) else "upstream_error"
    return {
        "ok": False,
        "status": err_code,
        "error": err_code,
        "message": f"Google 日历调用失败：{exc}",
        **extra_check,
    }


def _validate_earnings_automation_row(
    automation: Mapping[str, Any],
    *,
    expected_user_id: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    row_scope = str(automation.get("scope") or "").strip().lower()
    if row_scope != "personal":
        return None, {
            "ok": False,
            "status": "forbidden_scope",
            "error": "forbidden_scope",
            "message": "earnings_sync 仅支持 scope=personal 的个人财报日历任务。",
        }
    if str(automation.get("user_id") or "").strip() != str(expected_user_id or "").strip():
        return None, {
            "ok": False,
            "status": "owner_mismatch",
            "error": "owner_mismatch",
            "message": "自动任务属主与当前调用者不一致。",
        }
    binding = extract_earnings_calendar_binding(automation.get("metadata"))
    if binding is None:
        return None, {
            "ok": False,
            "status": "earnings_calendar_not_bound",
            "error": "earnings_calendar_not_bound",
            "message": "该任务未携带有效的服务端财报日历绑定（metadata.earnings_calendar）。",
        }
    if not automation_writes_tracker_calendar(automation):
        return None, {
            "ok": False,
            "status": "skill_not_authorized",
            "error": "skill_not_authorized",
            "message": "该任务所属技能未声明 writes_tracker_calendar: true，已拒绝调用。",
        }
    provider = binding["provider"]
    cap = personal_integration_capability(provider, "calendar")
    if cap is None or not has_capability(cap):
        return None, {
            "ok": False,
            "status": "provider_capability_disabled",
            "error": "provider_capability_disabled",
            "message": f"当前部署未开启 {provider} 日历能力。",
        }
    return binding, None


async def check_earnings_calendar_sync_readonly(
    *,
    user_id: str,
    automation: Mapping[str, Any],
    google_client: GoogleCalendarClientProtocol | None = None,
    feishu_client: FeishuCalendarClientProtocol | None = None,
    google_oauth_client: GoogleOAuthClientProtocol | None = None,
    feishu_oauth_client: FeishuOAuthClientProtocol | None = None,
    now_et: datetime | None = None,
) -> dict[str, Any]:
    """Read-only plan-less connectivity, ownership, and 24h ``list_events`` check."""
    if not enabled_earnings_calendar_providers():
        return {
            "ok": False,
            "status": "capability_disabled",
            "error": "capability_disabled",
            "message": "当前部署未开启 Google 日历或飞书日历能力。",
        }

    binding, row_err = _validate_earnings_automation_row(
        automation, expected_user_id=user_id
    )
    if row_err is not None or binding is None:
        return row_err or {
            "ok": False,
            "status": "earnings_calendar_not_bound",
            "error": "earnings_calendar_not_bound",
            "message": "该任务未携带有效的服务端财报日历绑定（metadata.earnings_calendar）。",
        }

    provider = binding["provider"]
    calendar_id = binding["calendar_id"]
    row_auto = str(automation.get("automation_id") or "").strip()

    verified, verify_err = await verify_user_calendar_binding_target(
        user_id=str(user_id or "").strip(),
        provider=provider,
        calendar_id=calendar_id,
        google_client=google_client,
        feishu_client=feishu_client,
        google_oauth_client=google_oauth_client,
        feishu_oauth_client=feishu_oauth_client,
    )
    if verify_err is not None or verified is None:
        err_code = str((verify_err or {}).get("error") or "not_authorized")
        return {
            "ok": False,
            "status": err_code,
            "error": err_code,
            "message": str((verify_err or {}).get("message") or "日历校验未通过。"),
            "calendar_ok": False,
        }

    access_token = str(verified["access_token"])
    resolved_calendar_id = str(verified["calendar_id"])
    provider_account_id = verified.get("provider_account_id")
    et = ZoneInfo(TRACKER_DEFAULT_TIMEZONE)
    ref_now = now_et or datetime.now(et)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=et)
    else:
        ref_now = ref_now.astimezone(et)

    try:
        if provider == "google":
            g_cli = google_client or get_google_calendar_client()
            await google_earnings_list_events(
                g_cli,
                access_token=access_token,
                calendar_id=resolved_calendar_id,
                time_min=ref_now.isoformat(),
                time_max=(ref_now + timedelta(hours=24)).isoformat(),
                tz_name=TRACKER_DEFAULT_TIMEZONE,
                limit=1,
            )
        else:
            f_cli = feishu_client or get_feishu_calendar_client()
            await feishu_earnings_list_events(
                f_cli,
                access_token=access_token,
                calendar_id=resolved_calendar_id,
                time_min=ref_now.isoformat(),
                time_max=(ref_now + timedelta(hours=24)).isoformat(),
                tz_name=TRACKER_DEFAULT_TIMEZONE,
                limit=1,
            )
        return {
            "ok": True,
            "status": "ok",
            "mode": "check",
            "calendar_ok": True,
            "provider": provider,
            "calendar_id": resolved_calendar_id,
            "provider_account_id": provider_account_id,
            "automation_id": row_auto,
        }
    except (
        FeishuCalendarAPIError,
        GoogleCalendarAPIError,
    ) as exc:
        return _format_earnings_sync_upstream_error(exc, is_check_mode=True)


async def execute_earnings_calendar_sync(
    *,
    user_id: str,
    workspace_id: str,
    thread_id: str,
    run_id: str,
    automation_id: str,
    execution_id: str,
    plan: Mapping[str, Any] | None = None,
    google_client: GoogleCalendarClientProtocol | None = None,
    feishu_client: FeishuCalendarClientProtocol | None = None,
    google_oauth_client: GoogleOAuthClientProtocol | None = None,
    feishu_oauth_client: FeishuOAuthClientProtocol | None = None,
    conn: Any = None,
    now_et: datetime | None = None,
) -> dict[str, Any]:
    """Per-user earnings calendar sync & check entry point (Google & Feishu).

    Verifies execution identity strictly via ``lock_report_execution`` +
    ``check_execution_identity`` (``continues_run_id=None``, ``status == 'running'``)
    without calling the legacy single-owner ``authorize_tracker_calendar_execution``.
    """
    if not enabled_earnings_calendar_providers():
        return {
            "ok": False,
            "status": "capability_disabled",
            "error": "capability_disabled",
            "message": "当前部署未开启 Google 日历或飞书日历能力。",
        }

    identity = _clean_identity(
        user_id=user_id,
        workspace_id=workspace_id,
        thread_id=thread_id,
        run_id=run_id,
        automation_id=automation_id,
        execution_id=execution_id,
        continues_run_id=None,
    )
    early = _early_identity_code(identity)
    if early:
        return {
            "ok": False,
            "status": early,
            "error": early,
            "message": "缺少合法的自动任务执行身份，已拒绝执行。",
        }
    if not _UUID_RE.fullmatch(identity["automation_id"]):
        return {
            "ok": False,
            "status": "not_automation_run",
            "error": "not_automation_run",
            "message": "仅限已绑定的个人财报日历自动任务运行期调用。",
        }

    # Short DB verification transaction — released strictly before any external HTTP call.
    async with get_db_connection(conn) as owned:
        async with owned.transaction():
            async with owned.cursor(row_factory=dict_row) as cur:
                row = await lock_report_execution(
                    cur,
                    identity["execution_id"],
                    for_update=False,
                )
                code = check_execution_identity(row, identity)
                if code:
                    return {
                        "ok": False,
                        "status": code,
                        "error": code,
                        "message": f"自动任务执行身份核验未通过（{code}）。",
                    }
                assert row is not None
                row_auto = str(row.get("automation_id") or "").strip()
                instruction = row.get("instruction")
                if instruction is None:
                    await cur.execute(
                        "SELECT instruction FROM automations WHERE automation_id = %s::uuid",
                        (row_auto,),
                    )
                    inst_row = await cur.fetchone()
                    if isinstance(inst_row, Mapping):
                        instruction = inst_row.get("instruction")
                automation_view = {**dict(row), "instruction": instruction or ""}

    if plan is None:
        return await check_earnings_calendar_sync_readonly(
            user_id=identity["user_id"],
            automation=automation_view,
            google_client=google_client,
            feishu_client=feishu_client,
            google_oauth_client=google_oauth_client,
            feishu_oauth_client=feishu_oauth_client,
            now_et=now_et,
        )

    binding, row_err = _validate_earnings_automation_row(
        automation_view, expected_user_id=identity["user_id"]
    )
    if row_err is not None or binding is None:
        return row_err or {
            "ok": False,
            "status": "earnings_calendar_not_bound",
            "error": "earnings_calendar_not_bound",
            "message": "该任务未携带有效的服务端财报日历绑定（metadata.earnings_calendar）。",
        }

    provider = binding["provider"]
    calendar_id = binding["calendar_id"]

    if not isinstance(plan, Mapping):
        return {
            "ok": False,
            "status": "invalid_arguments",
            "error": "invalid_arguments",
            "message": "plan 必须为 JSON 对象。",
        }
    validated_plan, plan_err = _validate_earnings_sync_plan(
        plan,
        expected_provider=provider,
        expected_calendar_id=calendar_id,
        expected_automation_id=row_auto,
    )
    if plan_err is not None or validated_plan is None:
        return plan_err or {
            "ok": False,
            "status": "invalid_arguments",
            "error": "invalid_arguments",
            "message": "plan 校验未通过。",
        }

    verified, verify_err = await verify_user_calendar_binding_target(
        user_id=identity["user_id"],
        provider=provider,
        calendar_id=calendar_id,
        google_client=google_client,
        feishu_client=feishu_client,
        google_oauth_client=google_oauth_client,
        feishu_oauth_client=feishu_oauth_client,
    )
    if verify_err is not None or verified is None:
        err_code = str((verify_err or {}).get("error") or "not_authorized")
        return {
            "ok": False,
            "status": err_code,
            "error": err_code,
            "message": str((verify_err or {}).get("message") or "日历校验未通过。"),
        }

    access_token = str(verified["access_token"])
    resolved_calendar_id = str(verified["calendar_id"])
    provider_account_id = verified.get("provider_account_id")
    g_cli = google_client or get_google_calendar_client()
    f_cli = feishu_client or get_feishu_calendar_client()

    async def _adapter_list_events(
        time_min: str, time_max: str, *, query: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        if provider == "google":
            return await google_earnings_list_events(
                g_cli,
                access_token=access_token,
                calendar_id=resolved_calendar_id,
                time_min=time_min,
                time_max=time_max,
                tz_name=TRACKER_DEFAULT_TIMEZONE,
                query=query,
                limit=limit,
            )
        return await feishu_earnings_list_events(
            f_cli,
            access_token=access_token,
            calendar_id=resolved_calendar_id,
            time_min=time_min,
            time_max=time_max,
            tz_name=TRACKER_DEFAULT_TIMEZONE,
            query=query,
            limit=limit,
        )

    async def _adapter_get_event(event_id: str) -> dict[str, Any] | None:
        if provider == "google":
            return await google_earnings_get_event(
                g_cli,
                access_token=access_token,
                calendar_id=resolved_calendar_id,
                event_id=event_id,
            )
        return await feishu_earnings_get_event(
            f_cli,
            access_token=access_token,
            calendar_id=resolved_calendar_id,
            event_id=event_id,
            tz_name=TRACKER_DEFAULT_TIMEZONE,
        )

    async def _adapter_create_event(item: Mapping[str, Any]) -> dict[str, Any]:
        if provider == "google":
            return await google_earnings_create_event(
                g_cli,
                access_token=access_token,
                calendar_id=resolved_calendar_id,
                summary=str(item["summary"]),
                description=str(item["description"]),
                start=item["start"],
                end=item["end"],
                tz_name=TRACKER_DEFAULT_TIMEZONE,
            )
        idem = build_feishu_earnings_idempotency_key(
            automation_id=row_auto,
            calendar_id=resolved_calendar_id,
            ticker=str(item["ticker"]),
            day_str=str(item["date"]),
            timing=str(item["timing"]),
        )
        return await feishu_earnings_create_event(
            f_cli,
            access_token=access_token,
            calendar_id=resolved_calendar_id,
            summary=str(item["summary"]),
            description=str(item["description"]),
            start=item["start"],
            end=item["end"],
            tz_name=TRACKER_DEFAULT_TIMEZONE,
            idempotency_key=idem,
        )

    async def _adapter_delete_event(event_id: str) -> dict[str, Any]:
        if provider == "google":
            return await google_earnings_delete_event(
                g_cli,
                access_token=access_token,
                calendar_id=resolved_calendar_id,
                event_id=event_id,
            )
        return await feishu_earnings_delete_event(
            f_cli,
            access_token=access_token,
            calendar_id=resolved_calendar_id,
            event_id=event_id,
        )

    try:
        applied: list[dict[str, Any]] = []
        deleted_ids: list[str] = []
        remaining_pending_deletes: list[str] = []
        errors: list[dict[str, Any]] = []
        blocked_ids: set[str] = set(validated_plan["deletes"])
        for u in validated_plan["upserts"]:
            if u.get("old_event_id"):
                blocked_ids.add(str(u["old_event_id"]))

        async def _safe_delete_managed(target_event_id: str) -> tuple[bool, dict[str, Any] | None]:
            existing_ev = await _adapter_get_event(target_event_id)
            if existing_ev is None:
                return True, None
            if not is_earnings_calendar_event_for_automation(
                existing_ev, automation_id=row_auto
            ):
                return False, {
                    "code": "refused_not_owned_by_automation",
                    "event_id": target_event_id,
                    "message": "该事件不属于本财报日历任务（缺少匹配的 automation_id 标记），已拒绝删除。",
                }
            await _adapter_delete_event(target_event_id)
            return True, None

        for item in validated_plan["upserts"]:
            day_obj = date.fromisoformat(item["date"])
            et = ZoneInfo(TRACKER_DEFAULT_TIMEZONE)
            win_start = datetime.combine(day_obj - timedelta(days=1), datetime.min.time(), tzinfo=et)
            win_end = datetime.combine(day_obj + timedelta(days=2), datetime.min.time(), tzinfo=et)
            remote_events = await _adapter_list_events(
                win_start.isoformat(),
                win_end.isoformat(),
                query=item["ticker"],
                limit=50,
            )
            reused_id: str | None = None
            for ev in remote_events:
                cand_id = str(ev.get("event_id") or ev.get("id") or "").strip()
                if not cand_id or cand_id in blocked_ids:
                    continue
                if not is_earnings_calendar_event_for_automation(ev, automation_id=row_auto):
                    continue
                if f"({item['ticker']})" not in str(ev.get("summary") or ""):
                    continue
                if not _earnings_slot_matches(ev, item["date"], item["timing"]):
                    continue
                reused_id = cand_id
                break

            if reused_id is not None:
                event_id = reused_id
                reused = True
            else:
                created = await _adapter_create_event(item)
                event_id = str(created["event_id"])
                reused = False

            old_id = item.get("old_event_id")
            if item["action"] == "replace" and old_id and old_id != event_id:
                del_ok, del_err = await _safe_delete_managed(old_id)
                if del_ok:
                    deleted_ids.append(old_id)
                elif del_err is not None:
                    errors.append(del_err)
                    if del_err.get("code") != "refused_not_owned_by_automation":
                        remaining_pending_deletes.append(old_id)

            applied.append(
                {
                    "ticker": item["ticker"],
                    "action": item["action"],
                    "date": item["date"],
                    "timing": item["timing"],
                    "event_id": event_id,
                    "reused": reused,
                }
            )

        for del_id in validated_plan["deletes"]:
            del_ok, del_err = await _safe_delete_managed(del_id)
            if del_ok:
                deleted_ids.append(del_id)
            elif del_err is not None:
                errors.append(del_err)
                if del_err.get("code") != "refused_not_owned_by_automation":
                    remaining_pending_deletes.append(del_id)

        return {
            "ok": len(errors) == 0,
            "status": "ok" if not errors else "partial_error",
            "mode": "sync",
            "provider": provider,
            "calendar_id": resolved_calendar_id,
            "provider_account_id": provider_account_id,
            "automation_id": row_auto,
            "applied": applied,
            "deleted": deleted_ids,
            "pending_deletes": remaining_pending_deletes,
            "errors": errors,
        }
    except (
        FeishuCalendarAPIError,
        GoogleCalendarAPIError,
    ) as exc:
        return _format_earnings_sync_upstream_error(exc, is_check_mode=False)


__all__ = [
    "EARNINGS_CALENDAR_AUTOMATION_NAME",
    "EARNINGS_CALENDAR_BINDING_PROTECTED_CODE",
    "EARNINGS_CALENDAR_DEFAULT_CRON",
    "EARNINGS_CALENDAR_FIXED_INSTRUCTION",
    "EARNINGS_CALENDAR_METADATA_KEY",
    "EARNINGS_CALENDAR_PROVIDERS",
    "EARNINGS_CALENDAR_SKILL_NAME",
    "LEGACY_GWS_BRIDGE_PATH",
    "LEGACY_GWS_MAX_TIMEOUT_S",
    "PinnedTrackerTarget",
    "TRACKER_ALLOWED_OPERATIONS",
    "TRACKER_DEFAULT_TIMEZONE",
    "TRACKER_GCAL_MARKER",
    "TRACKER_GCAL_OLD_MARKERS",
    "TRACKER_GCAL_TRACKER_SUMMARY_RE",
    "TRACKER_WRITE_OPERATIONS",
    "TRACKER_WRITE_SCOPE_MISSING_CODE",
    "TRACKER_WRITE_SCOPE_MISSING_MESSAGE",
    "authorize_tracker_calendar_execution",
    "check_earnings_calendar_sync_readonly",
    "earnings_calendar_marker_for",
    "enabled_earnings_calendar_providers",
    "execute_earnings_calendar_sync",
    "execute_tracker_calendar_legacy_gws",
    "execute_tracker_calendar_official_mcp",
    "extract_earnings_calendar_binding",
    "guard_earnings_calendar_binding_write",
    "guard_earnings_calendar_create",
    "guard_earnings_calendar_locked_update",
    "has_earnings_calendar_binding",
    "has_tracker_read_scope",
    "has_tracker_write_scope",
    "is_earnings_calendar_event_for_automation",
    "is_tracker_calendar_owner",
    "is_tracker_calendar_write_authorized",
    "is_tracker_event",
    "is_valid_tracker_automation_id",
    "normalize_earnings_calendar_binding",
    "normalize_tracker_event",
    "parse_scope_tokens",
    "resolve_tracker_calendar_target_id",
    "verify_user_calendar_binding_target",
    "with_earnings_calendar_marker",
    "with_tracker_marker",
]
