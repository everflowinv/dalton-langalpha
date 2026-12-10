"""Google Calendar official hosted MCP client with stateless ``_meta`` & form elicitation (§3.1, §5.2).

Every external HTTP call enforces ``assert_no_advisory_lock_held`` and accepts a
short-lived ``access_token`` obtained via ``ensure_fresh_access_token`` — tokens are
never stored on the client instance or echoed in exceptions/logs.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
import hashlib
import json
import logging
from typing import Any, Protocol, runtime_checkable
from zoneinfo import ZoneInfo

import httpx

from src.dalton.integrations.constants import (
    GOOGLE_SCOPE_CALENDAR_EVENTS,
    GOOGLE_SCOPE_CALENDAR_EVENTS_RO,
    GOOGLE_SCOPE_CALENDAR_LIST_RO,
)
from src.dalton.integrations.lock_guard import assert_no_advisory_lock_held

logger = logging.getLogger(__name__)

GOOGLE_CALENDAR_DISPLAY_NAME = "Google 日历"
GOOGLE_CALENDAR_MCP_ENDPOINT = "https://calendarmcp.googleapis.com/mcp/v1"
GOOGLE_CALENDAR_LIST_URL = "https://www.googleapis.com/calendar/v3/users/me/calendarList"
GOOGLE_MCP_PROTOCOL_VERSION = "2026-07-28"
DALTON_MCP_CLIENT_VERSION = "1.0.0"

_DEFAULT_TIMEOUT = httpx.Timeout(connect=5.0, read=20.0, write=10.0, pool=5.0)


# calendarList pages followed per call (Google returns up to 100 calendars per page).
_CALENDAR_LIST_MAX_PAGES = 5


class GoogleCalendarAPIError(RuntimeError):
    """Error returned by Google Calendar MCP or CalendarList API (never contains tokens)."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        error_code: str | int | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code


class GoogleMCPElicitationRequired(Exception):
    """Raised when Google hosted ``/mcp/v1`` returns ``resultType == 'input_required'`` (§3.1(2))."""

    def __init__(
        self,
        *,
        mcp_endpoint: str,
        mcp_tool_name: str,
        mcp_arguments: Mapping[str, Any],
        request_state: str,
        input_requests: Mapping[str, Any],
    ) -> None:
        super().__init__(
            f"Google MCP elicitation required for tool '{mcp_tool_name}' "
            f"(keys={sorted(input_requests.keys())})"
        )
        self.mcp_endpoint = mcp_endpoint
        self.mcp_tool_name = mcp_tool_name
        self.mcp_arguments = dict(mcp_arguments)
        self._request_state = str(request_state)
        self.input_requests: dict[str, dict[str, Any]] = {
            str(k): dict(v) if isinstance(v, Mapping) else {}
            for k, v in input_requests.items()
        }

    @property
    def request_state(self) -> str:
        return self._request_state

    def __repr__(self) -> str:
        return (
            f"GoogleMCPElicitationRequired(mcp_tool_name={self.mcp_tool_name!r}, "
            f"keys={sorted(self.input_requests.keys())!r})"
        )


def build_google_mcp_meta(
    *,
    protocol_version: str = GOOGLE_MCP_PROTOCOL_VERSION,
    client_version: str = DALTON_MCP_CLIENT_VERSION,
) -> dict[str, Any]:
    """Build the stateless ``params._meta`` header required on every ``/mcp/v1`` call (§3.1(2))."""
    return {
        "io.modelcontextprotocol/protocolVersion": protocol_version,
        "io.modelcontextprotocol/clientInfo": {
            "name": "dalton",
            "version": client_version,
        },
        "io.modelcontextprotocol/clientCapabilities": {
            "elicitation": {
                "form": {},
            }
        },
    }


def build_mcp_tools_call_payload(
    tool_name: str,
    arguments: Mapping[str, Any],
    *,
    request_state: str | None = None,
    input_responses: Mapping[str, Any] | None = None,
    request_id: str = "1",
) -> dict[str, Any]:
    """Construct the JSON-RPC 2.0 ``tools/call`` body for Google Workspace ``/mcp/v1`` (§3.1(2))."""
    params: dict[str, Any] = {
        "name": tool_name,
        "arguments": dict(arguments),
        "_meta": build_google_mcp_meta(),
    }
    if request_state is not None:
        params["requestState"] = request_state
    if input_responses is not None:
        params["inputResponses"] = dict(input_responses)
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "tools/call",
        "params": params,
    }


def parse_google_mcp_response(
    payload: Mapping[str, Any],
    *,
    mcp_endpoint: str,
    mcp_tool_name: str,
    mcp_arguments: Mapping[str, Any],
) -> dict[str, Any]:
    """Parse a JSON-RPC 2.0 response from Google ``/mcp/v1``, raising on errors or elicitation."""
    if not isinstance(payload, Mapping):
        raise GoogleCalendarAPIError("Google Calendar MCP returned a non-object response.")

    if "error" in payload and payload["error"] is not None:
        err = payload["error"]
        if isinstance(err, Mapping):
            msg = str(err.get("message") or "Google Calendar MCP error")
            code = err.get("code")
        else:
            msg = str(err)
            code = None
        raise GoogleCalendarAPIError(msg, error_code=code)

    result = payload.get("result")
    if not isinstance(result, Mapping):
        return {"raw": result}

    # Direct InputRequiredResult at result root (§3.1(2))
    if result.get("resultType") == "input_required":
        _raise_elicitation(
            result,
            mcp_endpoint=mcp_endpoint,
            mcp_tool_name=mcp_tool_name,
            mcp_arguments=mcp_arguments,
        )

    # Structured content object
    structured = result.get("structuredContent")
    if isinstance(structured, Mapping):
        if structured.get("resultType") == "input_required":
            _raise_elicitation(
                structured,
                mcp_endpoint=mcp_endpoint,
                mcp_tool_name=mcp_tool_name,
                mcp_arguments=mcp_arguments,
            )
        return dict(structured)

    # Standard MCP content array with JSON text block
    content = result.get("content")
    if isinstance(content, list):
        for item in content:
            if not isinstance(item, Mapping):
                continue
            text = item.get("text")
            if isinstance(text, str) and text.strip():
                try:
                    parsed = json.loads(text)
                except ValueError:
                    continue
                if isinstance(parsed, Mapping):
                    if parsed.get("resultType") == "input_required":
                        _raise_elicitation(
                            parsed,
                            mcp_endpoint=mcp_endpoint,
                            mcp_tool_name=mcp_tool_name,
                            mcp_arguments=mcp_arguments,
                        )
                    return dict(parsed)
                return {"items": parsed}

    if result.get("isError"):
        raise GoogleCalendarAPIError(
            "Google Calendar MCP tool returned an error result.",
            error_code="mcp_tool_error",
        )
    return dict(result)


def _raise_elicitation(
    obj: Mapping[str, Any],
    *,
    mcp_endpoint: str,
    mcp_tool_name: str,
    mcp_arguments: Mapping[str, Any],
) -> None:
    req_state = str(obj.get("requestState") or "")
    raw_requests = obj.get("inputRequests")
    if not req_state or not isinstance(raw_requests, Mapping) or not raw_requests:
        raise GoogleCalendarAPIError(
            "Google Calendar MCP returned input_required without valid requestState/inputRequests.",
            error_code="malformed_elicitation",
        )
    raise GoogleMCPElicitationRequired(
        mcp_endpoint=mcp_endpoint,
        mcp_tool_name=mcp_tool_name,
        mcp_arguments=mcp_arguments,
        request_state=req_state,
        input_requests=raw_requests,
    )


def format_local_datetime_for_tz(value: str, tz_name: str) -> str:
    """Convert an ISO datetime (with/without offset) or YYYY-MM-DD date to offset-free local time."""
    cleaned = str(value or "").strip()
    if not cleaned:
        raise ValueError("datetime value is required")
    tz = ZoneInfo(tz_name or "UTC")
    if len(cleaned) == 10 and cleaned[4] == "-" and cleaned[7] == "-":
        dt = datetime(
            int(cleaned[0:4]),
            int(cleaned[5:7]),
            int(cleaned[8:10]),
            0,
            0,
            0,
            tzinfo=UTC,
        )
        return dt.astimezone(tz).strftime("%Y-%m-%dT%H:%M:%S")
    iso_norm = cleaned[:-1] + "+00:00" if cleaned.endswith("Z") else cleaned
    dt = datetime.fromisoformat(iso_norm)
    if dt.tzinfo is not None:
        dt = dt.astimezone(tz)
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def normalize_google_event(raw: Mapping[str, Any], *, calendar_id: str) -> dict[str, Any]:
    """Normalize a Google Calendar MCP event payload into the unified tool representation."""
    start = raw.get("start")
    end = raw.get("end")
    attendees_raw = raw.get("attendees") or []
    attendees: list[dict[str, Any]] = []
    if isinstance(attendees_raw, list):
        for att in attendees_raw:
            if isinstance(att, Mapping):
                email = str(att.get("email") or "").strip()
                if email:
                    attendees.append(
                        {
                            "email": email,
                            "display_name": att.get("displayName"),
                            "response_status": att.get("responseStatus"),
                            "self": bool(att.get("self")),
                        }
                    )
            elif isinstance(att, str) and att.strip():
                attendees.append({"email": att.strip()})

    organizer_raw = raw.get("organizer")
    ext_props = raw.get("extendedProperties")
    ext_dict = dict(ext_props) if isinstance(ext_props, Mapping) else None
    idem_key = str(raw.get("idempotency_key") or "").strip() or None
    if not idem_key and isinstance(ext_dict, Mapping):
        priv = ext_dict.get("private")
        if isinstance(priv, Mapping):
            idem_key = str(priv.get("dalton_idempotency_key") or "").strip() or None

    normalized: dict[str, Any] = {
        "provider": "google",
        "provider_label": "[Google 日历]",
        "calendar_id": calendar_id,
        "event_id": str(raw.get("id") or raw.get("eventId") or ""),
        "summary": str(raw.get("summary") or ""),
        "description": str(raw.get("description") or ""),
        "location": str(raw.get("location") or ""),
        "start": start if isinstance(start, Mapping) else {"dateTime": raw.get("startTime")},
        "end": end if isinstance(end, Mapping) else {"dateTime": raw.get("endTime")},
        "status": str(raw.get("status") or "confirmed"),
        "updated": raw.get("updated") or raw.get("etag"),
        "attendees": attendees,
        # The MCP output documents an object; a bare email string is accepted too.
        "organizer": (
            {
                "email": str(organizer_raw.get("email") or "").strip(),
                "self": bool(organizer_raw.get("self")),
            }
            if isinstance(organizer_raw, Mapping)
            else {"email": organizer_raw.strip(), "self": False}
            if isinstance(organizer_raw, str) and organizer_raw.strip()
            else None
        ),
        "reminders": raw.get("reminders")
        or (
            # Official MCP get_event reports reminders as top-level fields.
            {
                "useDefault": raw.get("useDefaultReminders"),
                "overrides": raw.get("overrideReminders") or [],
            }
            if "useDefaultReminders" in raw
            else raw.get("overrideReminders")
        ),
        "html_link": raw.get("htmlLink"),
    }
    recurrence = raw.get("recurrence")
    if isinstance(recurrence, list) and recurrence:
        normalized["recurrence"] = [str(r) for r in recurrence]
    if raw.get("recurringEventId"):
        normalized["recurring_event_id"] = str(raw.get("recurringEventId"))
    if ext_dict is not None:
        normalized["extendedProperties"] = ext_dict
    if idem_key:
        normalized["idempotency_key"] = idem_key
    return normalized


def compute_free_busy_slots(
    events: Sequence[Mapping[str, Any]],
    *,
    time_min: str,
    time_max: str,
    tz_name: str = "UTC",
    min_slot_minutes: int = 30,
) -> dict[str, Any]:
    """Compute sorted busy intervals and free windows across normalized events."""
    tz = ZoneInfo(tz_name or "UTC")

    def _parse_ts(val: str) -> datetime:
        cleaned = str(val or "").strip()
        if len(cleaned) == 10 and cleaned[4] == "-" and cleaned[7] == "-":
            return datetime(
                int(cleaned[0:4]), int(cleaned[5:7]), int(cleaned[8:10]), tzinfo=tz
            )
        norm = cleaned[:-1] + "+00:00" if cleaned.endswith("Z") else cleaned
        dt = datetime.fromisoformat(norm)
        return dt.astimezone(tz) if dt.tzinfo is not None else dt.replace(tzinfo=tz)

    window_start = _parse_ts(time_min)
    window_end = _parse_ts(time_max)
    if window_end <= window_start:
        return {"busy": [], "free": [], "timezone": tz_name}

    raw_busy: list[tuple[datetime, datetime, str]] = []
    for ev in events:
        if str(ev.get("status") or "").lower() == "cancelled":
            continue
        start_obj = ev.get("start") or {}
        end_obj = ev.get("end") or {}
        s_str = (
            start_obj.get("dateTime") or start_obj.get("date")
            if isinstance(start_obj, Mapping)
            else None
        )
        e_str = (
            end_obj.get("dateTime") or end_obj.get("date")
            if isinstance(end_obj, Mapping)
            else None
        )
        if not s_str or not e_str:
            continue
        try:
            s_dt = max(window_start, _parse_ts(str(s_str)))
            e_dt = min(window_end, _parse_ts(str(e_str)))
        except ValueError:
            continue
        if e_dt > s_dt:
            label = f"{ev.get('provider_label', '')} {ev.get('summary', '')}".strip()
            raw_busy.append((s_dt, e_dt, label))

    raw_busy.sort(key=lambda item: (item[0], item[1]))
    merged: list[tuple[datetime, datetime]] = []
    for s_dt, e_dt, _ in raw_busy:
        if not merged or s_dt > merged[-1][1]:
            merged.append((s_dt, e_dt))
        elif e_dt > merged[-1][1]:
            merged[-1] = (merged[-1][0], e_dt)

    min_delta = timedelta(minutes=max(1, int(min_slot_minutes)))
    free_slots: list[dict[str, Any]] = []
    cursor = window_start
    for b_start, b_end in merged:
        if b_start - cursor >= min_delta:
            free_slots.append(
                {
                    "start": cursor.isoformat(),
                    "end": b_start.isoformat(),
                    "duration_minutes": int((b_start - cursor).total_seconds() // 60),
                }
            )
        if b_end > cursor:
            cursor = b_end
    if window_end - cursor >= min_delta:
        free_slots.append(
            {
                "start": cursor.isoformat(),
                "end": window_end.isoformat(),
                "duration_minutes": int((window_end - cursor).total_seconds() // 60),
            }
        )

    return {
        "timezone": tz_name,
        "window_start": window_start.isoformat(),
        "window_end": window_end.isoformat(),
        "busy": [
            {"start": s.isoformat(), "end": e.isoformat(), "summary": lbl}
            for s, e, lbl in raw_busy
        ],
        "free": free_slots,
    }


@runtime_checkable
class GoogleCalendarClientProtocol(Protocol):
    """Injectable protocol for Google Calendar MCP & CalendarList operations."""

    async def list_calendars(self, *, access_token: str) -> list[dict[str, Any]]: ...

    async def call_mcp_tool(
        self,
        *,
        access_token: str,
        tool_name: str,
        arguments: Mapping[str, Any],
        request_state: str | None = None,
        input_responses: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]: ...


class GoogleCalendarMCPClient:
    """Stateless Streamable HTTP client for Google official Calendar MCP ``/mcp/v1``."""

    def __init__(
        self,
        *,
        mcp_endpoint: str = GOOGLE_CALENDAR_MCP_ENDPOINT,
        calendar_list_url: str = GOOGLE_CALENDAR_LIST_URL,
        timeout: httpx.Timeout = _DEFAULT_TIMEOUT,
    ) -> None:
        self._mcp_endpoint = mcp_endpoint
        self._calendar_list_url = calendar_list_url
        self._timeout = timeout

    async def list_calendars(self, *, access_token: str) -> list[dict[str, Any]]:
        assert_no_advisory_lock_held("google_calendar.list_calendars")
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json",
        }
        calendars: list[dict[str, Any]] = []
        page_token: str | None = None
        for _ in range(_CALENDAR_LIST_MAX_PAGES):
            params = {"pageToken": page_token} if page_token else None
            try:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    resp = await client.get(
                        self._calendar_list_url, headers=headers, params=params
                    )
            except httpx.HTTPError as exc:
                raise GoogleCalendarAPIError(
                    f"Failed to contact Google Calendar API ({type(exc).__name__}).",
                    error_code="network_error",
                ) from None

            if resp.status_code >= 400:
                raise GoogleCalendarAPIError(
                    f"Google Calendar list request failed with HTTP {resp.status_code}.",
                    status_code=resp.status_code,
                    error_code="http_error",
                )
            data = resp.json()
            items = data.get("items") if isinstance(data, Mapping) else []
            if isinstance(items, list):
                for item in items:
                    if not isinstance(item, Mapping):
                        continue
                    calendars.append(
                        {
                            "provider": "google",
                            "provider_label": "[Google 日历]",
                            "calendar_id": str(item.get("id") or ""),
                            "summary": str(item.get("summary") or ""),
                            "primary": bool(item.get("primary")),
                            "time_zone": item.get("timeZone"),
                            "access_role": item.get("accessRole"),
                        }
                    )
            page_token = (
                str(data.get("nextPageToken") or "") if isinstance(data, Mapping) else ""
            ) or None
            if page_token is None:
                break
        return calendars

    async def call_mcp_tool(
        self,
        *,
        access_token: str,
        tool_name: str,
        arguments: Mapping[str, Any],
        request_state: str | None = None,
        input_responses: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        assert_no_advisory_lock_held(f"google_calendar.mcp.{tool_name}")
        body = build_mcp_tools_call_payload(
            tool_name,
            arguments,
            request_state=request_state,
            input_responses=input_responses,
        )
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                resp = await client.post(
                    self._mcp_endpoint,
                    headers=headers,
                    json=body,
                )
        except httpx.HTTPError as exc:
            raise GoogleCalendarAPIError(
                f"Failed to contact Google Calendar MCP ({type(exc).__name__}).",
                error_code="network_error",
            ) from None

        if resp.status_code >= 400:
            raise GoogleCalendarAPIError(
                f"Google Calendar MCP returned HTTP {resp.status_code}.",
                status_code=resp.status_code,
                error_code="http_error",
            )
        try:
            payload = resp.json()
        except ValueError:
            raise GoogleCalendarAPIError(
                "Google Calendar MCP returned malformed JSON.",
                status_code=resp.status_code,
                error_code="invalid_json",
            ) from None

        return parse_google_mcp_response(
            payload,
            mcp_endpoint=self._mcp_endpoint,
            mcp_tool_name=tool_name,
            mcp_arguments=arguments,
        )


def build_google_list_events_args(
    *,
    calendar_id: str,
    time_min: str,
    time_max: str,
    tz_name: str = "UTC",
    query: str | None = None,
    limit: int = 50,
    page_token: str | None = None,
) -> dict[str, Any]:
    """Build official Google Calendar MCP ``list_events`` arguments (§5.3)."""
    args: dict[str, Any] = {
        "calendarId": calendar_id,
        "startTime": format_local_datetime_for_tz(time_min, tz_name),
        "endTime": format_local_datetime_for_tz(time_max, tz_name),
        "timeZone": tz_name or "UTC",
        "pageSize": max(1, min(int(limit), 250)),
        "orderBy": "startTime",
    }
    if query and query.strip():
        args["fullText"] = query.strip()
    if page_token and page_token.strip():
        args["pageToken"] = page_token.strip()
    return args


def build_google_event_write_args(
    *,
    calendar_id: str,
    summary: str | None = None,
    description: str | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    tz_name: str = "UTC",
    all_day: bool = False,
    location: str | None = None,
    attendees: Sequence[str] | None = None,
    reminders: Sequence[Mapping[str, Any]] | None = None,
    use_default_reminders: bool | None = None,
    event_id: str | None = None,
) -> dict[str, Any]:
    """Build official Google Calendar MCP ``create_event`` / ``update_event`` arguments (§3.1(3), §5.1).

    ``attendees`` is the create-only full list, sent as Attendee objects; an update
    sends ``addedAttendees`` / ``removedAttendeeEmails`` instead (built by the caller).
    The MCP schema has no private extended properties, so no idempotency key is sent.
    """
    args: dict[str, Any] = {"calendarId": calendar_id}
    if event_id is not None:
        args["eventId"] = event_id
    if summary is not None:
        args["summary"] = summary.strip()
    if description is not None:
        args["description"] = description
    if location is not None:
        args["location"] = location.strip()
    if start_time is not None:
        if all_day:
            args["startTime"] = start_time[:10]
            args["allDay"] = True
        else:
            args["startTime"] = format_local_datetime_for_tz(start_time, tz_name)
            args["timeZone"] = tz_name or "UTC"
            args["allDay"] = False
    if end_time is not None:
        if all_day:
            args["endTime"] = end_time[:10]
            args["allDay"] = True
        else:
            args["endTime"] = format_local_datetime_for_tz(end_time, tz_name)
            args["timeZone"] = tz_name or "UTC"
            args["allDay"] = False
    if attendees is not None:
        args["attendees"] = [
            {"email": str(e).strip()} for e in attendees if str(e).strip()
        ]
    if reminders is not None:
        formatted_reminders: list[dict[str, Any]] = []
        for r in reminders:
            if not isinstance(r, Mapping):
                continue
            method = str(r.get("method") or "popup").strip().lower()
            if method not in ("popup", "email"):
                method = "popup"
            minutes = int(r.get("minutes", 10))
            formatted_reminders.append({"method": method, "minutes": max(0, minutes)})
        args["overrideReminders"] = formatted_reminders
        args["useDefaultReminders"] = False
    elif use_default_reminders is not None:
        args["useDefaultReminders"] = bool(use_default_reminders)
    return args


def google_required_scopes_for(action: str) -> tuple[str, ...]:
    """Return the Google OAuth scopes required for a personal calendar tool action."""
    if action == "list_calendars":
        return (GOOGLE_SCOPE_CALENDAR_LIST_RO,)
    if action in ("create_event", "update_event", "delete_event"):
        return (GOOGLE_SCOPE_CALENDAR_LIST_RO, GOOGLE_SCOPE_CALENDAR_EVENTS)
    return (GOOGLE_SCOPE_CALENDAR_EVENTS_RO,)


def _normalize_google_reminders_for_marker(raw_rems: Any) -> dict[str, Any] | None:
    if raw_rems is None:
        return None
    if isinstance(raw_rems, Mapping):
        use_default = (
            bool(raw_rems["useDefault"]) if "useDefault" in raw_rems else None
        )
        raw_ovr = raw_rems.get("overrides")
        overrides = (
            sorted(
                (
                    str(r.get("method") or "popup").strip().lower(),
                    int(r["minutes"]),
                )
                for r in raw_ovr
                if isinstance(r, Mapping) and "minutes" in r
            )
            if isinstance(raw_ovr, Sequence) and not isinstance(raw_ovr, (str, bytes))
            else []
        )
        return {"useDefault": use_default, "overrides": overrides}
    if isinstance(raw_rems, Sequence) and not isinstance(raw_rems, (str, bytes)):
        overrides = sorted(
            (
                str(r.get("method") or "popup").strip().lower(),
                int(r["minutes"]),
            )
            for r in raw_rems
            if isinstance(r, Mapping) and "minutes" in r
        )
        return {"useDefault": False, "overrides": overrides}
    return None


def google_event_version_marker(event: Mapping[str, Any]) -> str:
    """Return a version marker combining Google's ``updated`` token with reminders & recurrence."""
    raw_rec = event.get("recurrence")
    if isinstance(raw_rec, str) and raw_rec.strip():
        rec_keys = [raw_rec.strip()]
    elif isinstance(raw_rec, Sequence) and not isinstance(raw_rec, (str, bytes)):
        rec_keys = [str(r).strip() for r in raw_rec if str(r).strip()]
    else:
        rec_keys = []
    canonical = json.dumps(
        {
            "reminders": _normalize_google_reminders_for_marker(event.get("reminders")),
            "recurrence": rec_keys,
            "recurring_event_id": str(
                event.get("recurring_event_id") or event.get("recurringEventId") or ""
            ).strip(),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]
    upd = str(event.get("updated") or "").strip()
    return f"{upd}:{digest}" if upd else f"fp:{digest}"


def is_google_event_self_organized(
    event: Mapping[str, Any],
    *,
    owner_account_id: str | None = None,
    owner_email: str | None = None,
) -> bool:
    """Return True iff the connected Google account email matches ``event.organizer.email``.

    ``organizer.self`` only says the organizer is the calendar this copy sits in (a
    shared calendar counts too), so only the connected account's email decides.
    """
    del owner_account_id
    organizer = event.get("organizer")
    if not isinstance(organizer, Mapping):
        return False
    email = str(organizer.get("email") or "").strip().lower()
    owner = str(owner_email or "").strip().lower()
    return bool(email and owner and email == owner)


def validate_google_write_fields(
    *,
    action: str,
    attendees: Sequence[str] | None,
    reminders: Sequence[Mapping[str, Any]] | None,
    use_default_reminders: bool | None,
) -> tuple[str, str] | None:
    """Validate Google-specific write fields (all calendar write fields are supported)."""
    del action, attendees, reminders, use_default_reminders
    return None


def build_google_write_spec(
    *,
    action: str,
    calendar_id: str,
    event_id: str | None,
    summary: str | None,
    description: str | None,
    start_time: str | None,
    end_time: str | None,
    tz_name: str,
    all_day: bool,
    location: str | None,
    attendees: Sequence[str] | None,
    reminders: Sequence[Mapping[str, Any]] | None,
    use_default_reminders: bool | None,
    before_attendees: Sequence[str],
    target_external_attendees: Sequence[str],
    requires_second_confirm: bool,
) -> tuple[dict[str, Any] | None, tuple[str, str] | None]:
    """Build Google MCP's normalized write payload and matching confirmation-card fields."""
    if action == "delete_event":
        assert event_id is not None
        write_payload: dict[str, Any] = {
            "calendarId": calendar_id,
            "eventId": event_id,
            "notificationLevel": "ALL" if requires_second_confirm else "NONE",
        }
    else:
        write_payload = build_google_event_write_args(
            calendar_id=calendar_id,
            event_id=event_id,
            summary=summary,
            description=description,
            start_time=start_time,
            end_time=end_time,
            tz_name=tz_name,
            all_day=all_day,
            location=location,
            attendees=attendees if action == "create_event" else None,
            reminders=reminders,
            use_default_reminders=use_default_reminders,
        )
        if action == "update_event" and attendees is not None:
            # Google MCP updates attendees by difference, not by a full list.
            before_low = {e.lower() for e in before_attendees}
            target_low = {e.lower() for e in target_external_attendees}
            added = [e for e in target_external_attendees if e.lower() not in before_low]
            removed = [e for e in before_attendees if e.lower() not in target_low]
            if added:
                write_payload["addedAttendees"] = [{"email": e} for e in added]
            if removed:
                write_payload["removedAttendeeEmails"] = removed
        if action == "update_event":
            mutable_keys = set(write_payload.keys()) - {"calendarId", "eventId"}
            if not mutable_keys:
                return None, (
                    "empty_update",
                    "未指定任何可修改的日程字段，请至少提供一个待更新字段。",
                )

    card_fields: dict[str, Any] = {
        "summary": write_payload.get("summary"),
        "description": write_payload.get("description"),
        "location": write_payload.get("location"),
        "start_time": write_payload.get("startTime"),
        "end_time": write_payload.get("endTime"),
        "reminders": write_payload.get("overrideReminders"),
        "use_default_reminders": write_payload.get("useDefaultReminders"),
        "attendees": list(attendees) if attendees is not None else None,
        "attendees_set": attendees is not None,
        "description_set": "description" in write_payload,
        "location_set": "location" in write_payload,
        "reminders_set": (
            "overrideReminders" in write_payload or "useDefaultReminders" in write_payload
        ),
    }
    if action == "update_event" and attendees is not None:
        # Show exactly the difference that will be sent to Google.
        attendees_added = [
            str(a.get("email") or "")
            for a in write_payload.get("addedAttendees") or []
            if isinstance(a, Mapping)
        ]
        attendees_removed = list(write_payload.get("removedAttendeeEmails") or [])
        removed_low = {e.lower() for e in attendees_removed}
        card_fields["attendees_added"] = attendees_added
        card_fields["attendees_removed"] = attendees_removed
        card_fields["attendees_cleared"] = bool(
            attendees_removed
            and not attendees_added
            and all(e.lower() in removed_low for e in before_attendees)
        )
    return {"write_payload": write_payload, "card_fields": card_fields}, None


def google_remote_event_matches_approved_update(
    remote_ev: Mapping[str, Any],
    *,
    write_payload: Mapping[str, Any],
    tz_name: str,
    bound_matcher: Callable[..., bool],
) -> tuple[int, bool]:
    """Verify Google-specific update fields on ``remote_ev`` during unconfirmed reconciliation."""
    checked = 0
    if "location" in write_payload:
        checked += 1
        if str(remote_ev.get("location") or "").strip() != str(write_payload["location"] or "").strip():
            return checked, False
    eff_tz = str(write_payload.get("timeZone") or tz_name or "UTC")
    is_all_day = bool(write_payload.get("allDay"))
    if "startTime" in write_payload:
        checked += 1
        if not bound_matcher(
            remote_ev,
            "start",
            expected_str=str(write_payload["startTime"]),
            tz_name=eff_tz,
            all_day=is_all_day,
        ):
            return checked, False
    if "endTime" in write_payload:
        checked += 1
        if not bound_matcher(
            remote_ev,
            "end",
            expected_str=str(write_payload["endTime"]),
            tz_name=eff_tz,
            all_day=is_all_day,
        ):
            return checked, False
    if "addedAttendees" in write_payload or "removedAttendeeEmails" in write_payload:
        checked += 1
        rem_raw = remote_ev.get("attendees")
        if not isinstance(rem_raw, Sequence) or isinstance(rem_raw, (str, bytes)):
            return checked, False
        all_rem = {
            str(item.get("email") if isinstance(item, Mapping) else item or "")
            .strip()
            .lower()
            for item in rem_raw
        }
        added = {
            str(a.get("email") or "").strip().lower()
            for a in (write_payload.get("addedAttendees") or [])
            if isinstance(a, Mapping)
        }
        removed = {
            str(e).strip().lower() for e in (write_payload.get("removedAttendeeEmails") or [])
        }
        if not added <= all_rem or removed & all_rem:
            return checked, False
    if "overrideReminders" in write_payload:
        checked += 1
        exp_rems = sorted(
            (
                str(r.get("method") or "popup").strip().lower(),
                int(r.get("minutes", 10)),
            )
            for r in (write_payload.get("overrideReminders") or [])
            if isinstance(r, Mapping)
        )
        rem_obj = remote_ev.get("reminders")
        if isinstance(rem_obj, Mapping):
            if rem_obj.get("useDefault") is True:
                return checked, False
            raw_ovr = rem_obj.get("overrides")
            if not isinstance(raw_ovr, Sequence) or isinstance(raw_ovr, (str, bytes)):
                raw_ovr = []
            got_rems = sorted(
                (
                    str(r.get("method") or "popup").strip().lower(),
                    int(r.get("minutes", 10)),
                )
                for r in raw_ovr
                if isinstance(r, Mapping)
            )
        elif isinstance(rem_obj, Sequence) and not isinstance(rem_obj, (str, bytes)):
            got_rems = sorted(
                (
                    str(r.get("method") or "popup").strip().lower(),
                    int(r.get("minutes", 10)),
                )
                for r in rem_obj
                if isinstance(r, Mapping)
            )
        else:
            return checked, False
        if got_rems != exp_rems:
            return checked, False
    elif "useDefaultReminders" in write_payload:
        checked += 1
        exp_default = bool(write_payload["useDefaultReminders"])
        rem_obj = remote_ev.get("reminders")
        if not isinstance(rem_obj, Mapping) or "useDefault" not in rem_obj:
            return checked, False
        if bool(rem_obj["useDefault"]) != exp_default:
            return checked, False
    return checked, True


def google_reconcile_window_hints(
    card_args: Mapping[str, Any],
    write_payload: Mapping[str, Any],
) -> tuple[str, str]:
    """Extract ``(start_hint, end_hint)`` from card args or Google MCP write payload."""
    start_hint = str(card_args.get("start_time") or write_payload.get("startTime") or "")
    end_hint = str(card_args.get("end_time") or write_payload.get("endTime") or "")
    return start_hint, end_hint


def format_google_write_result(
    *,
    action: str,
    calendar_id: str,
    event_id: str | None,
    mcp_res: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Format a completed Google MCP write response into the unified tool result payload."""
    if action == "delete_event":
        return {
            "ok": True,
            "action": "delete_event",
            "provider": "google",
            "calendar_id": calendar_id,
            "event_id": event_id,
            "deleted": True,
        }
    raw_ev = (mcp_res or {}).get("event") or mcp_res or {}
    return {
        "ok": True,
        "action": action,
        "provider": "google",
        "event": normalize_google_event(raw_ev, calendar_id=calendar_id),
    }


def build_google_get_event_args(
    *,
    calendar_id: str,
    event_id: str,
) -> dict[str, Any]:
    """Build official Google Calendar MCP ``get_event`` arguments."""
    return {"calendarId": calendar_id, "eventId": str(event_id)}


def parse_google_get_event_result(
    raw_res: Mapping[str, Any] | None,
    *,
    calendar_id: str,
) -> dict[str, Any]:
    """Parse a Google Calendar MCP ``get_event`` response into the unified event shape."""
    return normalize_google_event(
        (raw_res or {}).get("event") or raw_res or {},
        calendar_id=calendar_id,
    )


async def fetch_google_event(
    client: GoogleCalendarClientProtocol,
    *,
    access_token: str,
    calendar_id: str,
    event_id: str,
    tz_name: str = "UTC",
) -> dict[str, Any]:
    """Fetch and normalize one Google Calendar event directly (used in reconciliation)."""
    del tz_name
    raw = await client.call_mcp_tool(
        access_token=access_token,
        tool_name="get_event",
        arguments=build_google_get_event_args(
            calendar_id=calendar_id,
            event_id=event_id,
        ),
    )
    return parse_google_get_event_result(raw, calendar_id=calendar_id)


async def fetch_google_event_with_elicitation(
    client: GoogleCalendarClientProtocol,
    *,
    call_tool: Callable[..., Awaitable[tuple[dict[str, Any] | None, Any]]],
    calendar_id: str,
    event_id: str,
) -> tuple[dict[str, Any] | None, Any]:
    """Fetch and normalize one Google Calendar event through the elicitation runner."""
    raw_res, err = await call_tool(
        client=client,
        tool_name="get_event",
        arguments=build_google_get_event_args(
            calendar_id=calendar_id,
            event_id=event_id,
        ),
    )
    if err is not None:
        return None, err
    return parse_google_get_event_result(raw_res, calendar_id=calendar_id), None


async def execute_google_calendar_write(
    client: GoogleCalendarClientProtocol,
    *,
    call_tool: Callable[..., Awaitable[tuple[dict[str, Any] | None, Any]]],
    action: str,
    calendar_id: str,
    event_id: str | None,
    write_payload: Mapping[str, Any],
) -> tuple[dict[str, Any] | None, Any]:
    """Execute one confirmed Google Calendar write through the elicitation runner."""
    mcp_res, err = await call_tool(
        client=client,
        tool_name=action,
        arguments=write_payload,
    )
    if err is not None:
        return None, err
    return (
        format_google_write_result(
            action=action,
            calendar_id=calendar_id,
            event_id=event_id,
            mcp_res=mcp_res,
        ),
        None,
    )


async def list_google_events_for_reconcile(
    client: GoogleCalendarClientProtocol,
    *,
    access_token: str,
    calendar_id: str,
    time_min: str,
    time_max: str,
    tz_name: str,
    summary_hint: str | None = None,
) -> list[dict[str, Any]]:
    """List normalized Google events in a window for unconfirmed create reconciliation."""
    mcp_res = await client.call_mcp_tool(
        access_token=access_token,
        tool_name="list_events",
        arguments=build_google_list_events_args(
            calendar_id=calendar_id,
            time_min=time_min,
            time_max=time_max,
            tz_name=tz_name,
            query=summary_hint or None,
            limit=50,
        ),
    )
    raw_items = (mcp_res or {}).get("events") or (mcp_res or {}).get("items") or []
    remote_events: list[dict[str, Any]] = []
    for item in raw_items:
        if isinstance(item, Mapping):
            norm = normalize_google_event(item, calendar_id=calendar_id)
            if item.get("idempotency_key"):
                norm["idempotency_key"] = item["idempotency_key"]
            if isinstance(item.get("extendedProperties"), Mapping):
                norm["extendedProperties"] = dict(item["extendedProperties"])
            remote_events.append(norm)
    return remote_events


_default_google_calendar_client: GoogleCalendarClientProtocol | None = None


def get_google_calendar_client() -> GoogleCalendarClientProtocol:
    global _default_google_calendar_client
    if _default_google_calendar_client is None:
        _default_google_calendar_client = GoogleCalendarMCPClient()
    return _default_google_calendar_client


__all__ = [
    "DALTON_MCP_CLIENT_VERSION",
    "GOOGLE_CALENDAR_DISPLAY_NAME",
    "GOOGLE_CALENDAR_LIST_URL",
    "GOOGLE_CALENDAR_MCP_ENDPOINT",
    "GOOGLE_MCP_PROTOCOL_VERSION",
    "GoogleCalendarAPIError",
    "GoogleCalendarClientProtocol",
    "GoogleCalendarMCPClient",
    "GoogleMCPElicitationRequired",
    "build_google_event_write_args",
    "build_google_get_event_args",
    "build_google_list_events_args",
    "build_google_mcp_meta",
    "build_google_write_spec",
    "build_mcp_tools_call_payload",
    "compute_free_busy_slots",
    "execute_google_calendar_write",
    "fetch_google_event",
    "fetch_google_event_with_elicitation",
    "format_google_write_result",
    "format_local_datetime_for_tz",
    "get_google_calendar_client",
    "google_event_version_marker",
    "google_reconcile_window_hints",
    "google_remote_event_matches_approved_update",
    "google_required_scopes_for",
    "is_google_event_self_organized",
    "list_google_events_for_reconcile",
    "normalize_google_event",
    "parse_google_get_event_result",
    "parse_google_mcp_response",
    "validate_google_write_fields",
]
