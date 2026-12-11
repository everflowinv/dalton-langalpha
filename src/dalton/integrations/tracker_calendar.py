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
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from psycopg.rows import dict_row

from src.dalton.capabilities import (
    CapabilityId,
    ConnectorCutoverState,
    has_capability,
    resolve_connector_cutover_state,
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
)
from src.dalton.services.user_integrations_oauth import (
    PersonalIntegrationError,
    ensure_fresh_access_token,
    is_tracker_calendar_owner,
    is_tracker_calendar_write_authorized,
)
from src.dalton.settings import (
    get_dalton_bridge_admin_token,
    get_dalton_bridge_base_url,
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
    """Forward a tracker calendar call to host `legacy-gws` (`:8951` in Batch 4, `:8960` in b3b_steady/rollback)."""
    assert_no_advisory_lock_held("tracker_calendar.legacy_gws")
    cutover_state = resolve_connector_cutover_state()
    if cutover_state is ConnectorCutoverState.CUTOVER_MODE_CONFLICT:
        conflict_payload = _gcal_failure(
            "cutover_mode_conflict",
            "cutover_mode_conflict",
            "研究桥切换配置冲突（DALTON_BATCH4_CONNECTORS_ENABLED 与 DALTON_BRIDGE_MCP_MODE 不一致）。",
            "上游不可用",
            data={"calendar_ok": False} if operation == "health_check" else None,
        )
        conflict_payload["http_status"] = 503
        return (conflict_payload, "")
    use_research_host = cutover_state in (
        ConnectorCutoverState.B4_FORWARDING,
        ConnectorCutoverState.B4_DISCORD_ONLY,
    )
    if use_research_host:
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
    else:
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
        missing_msg = "DALTON_BRIDGE_URL 或 DALTON_BRIDGE_ADMIN_TOKEN 未配置。"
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
    }
    if use_research_host:
        headers["X-Dalton-Research-Admin-Token"] = token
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

    if resp.status_code == 503 and isinstance(parsed, Mapping):
        detail_map = parsed.get("detail") if isinstance(parsed.get("detail"), Mapping) else {}
        remote_code = str(
            parsed.get("error_code")
            or parsed.get("code")
            or parsed.get("status")
            or detail_map.get("error_code")
            or detail_map.get("code")
            or detail_map.get("status")
            or ""
        ).strip()
        if remote_code == "cutover_mode_conflict":
            err_msg = str(
                parsed.get("error")
                or parsed.get("message")
                or detail_map.get("message")
                or detail_map.get("error")
                or "研究桥切换配置冲突（cutover_mode_conflict），拒绝执行日历回调。"
            )
            conflict_payload = _gcal_failure(
                "cutover_mode_conflict",
                "cutover_mode_conflict",
                err_msg,
                "上游不可用",
                data={"calendar_ok": False} if operation == "health_check" else None,
            )
            conflict_payload["http_status"] = 503
            return (conflict_payload, "")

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


__all__ = [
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
    "execute_tracker_calendar_legacy_gws",
    "execute_tracker_calendar_official_mcp",
    "has_tracker_read_scope",
    "has_tracker_write_scope",
    "is_tracker_calendar_owner",
    "is_tracker_calendar_write_authorized",
    "is_tracker_event",
    "is_valid_tracker_automation_id",
    "normalize_tracker_event",
    "parse_scope_tokens",
    "resolve_tracker_calendar_target_id",
    "with_tracker_marker",
]
