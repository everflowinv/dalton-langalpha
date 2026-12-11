"""Feishu Calendar v4 personal OAuth client (user_access_token per call, §3.2, §5.1).

Every external HTTP call enforces ``assert_no_advisory_lock_held`` and takes a
short-lived ``access_token`` obtained via ``ensure_fresh_access_token``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
import hashlib
import json
import logging
from typing import Any, Protocol, runtime_checkable
from zoneinfo import ZoneInfo

import httpx

from src.dalton.integrations.constants import (
    FEISHU_CALENDAR_WRITE_SCOPES,
    FEISHU_SCOPE_CALENDAR_EVENT_CREATE,
    FEISHU_SCOPE_CALENDAR_EVENT_DELETE,
    FEISHU_SCOPE_CALENDAR_EVENT_READ,
    FEISHU_SCOPE_CALENDAR_EVENT_UPDATE,
    FEISHU_SCOPE_CALENDAR_RO,
    PERSONAL_INTEGRATIONS_SETTINGS_PATH,
)
from src.dalton.integrations.lock_guard import assert_no_advisory_lock_held

logger = logging.getLogger(__name__)

FEISHU_CALENDAR_DISPLAY_NAME = "飞书日历"
FEISHU_CALENDAR_V4_BASE = "https://open.feishu.cn/open-apis/calendar/v4"
# Authoritative Feishu Open Platform business codes for calendar write authorization:
# - 99991672: app does not have the required API scope enabled/published in Open Platform.
# - 99991679: user_access_token lacks the user authorization scope (user needs to re-authorize).
# Other business codes (e.g. 99991671 invalid token format, 99991677 expired user token,
# 99991661/99991663/99991668 invalid token, 191004 unsupported calendar type) are NOT
# classified as missing permissions and keep their existing error path.
FEISHU_APP_PERMISSION_MISSING_CODES: frozenset[int] = frozenset({99991672})
FEISHU_USER_SCOPE_MISSING_CODES: frozenset[int] = frozenset({99991679})
_FEISHU_OAUTH_APP_PERMISSION_STRING_ERRORS: frozenset[str] = frozenset({"invalid_scope"})


def _derive_feishu_oauth_error_tokens(codes: frozenset[int]) -> frozenset[str]:
    """Derive plain numeric and ``feishu_<code>`` OAuth error tokens from integer codes."""
    return frozenset(token for code in codes for token in (str(code), f"feishu_{code}"))


FEISHU_OAUTH_APP_PERMISSION_ERRORS: frozenset[str] = (
    _FEISHU_OAUTH_APP_PERMISSION_STRING_ERRORS
    | _derive_feishu_oauth_error_tokens(FEISHU_APP_PERMISSION_MISSING_CODES)
)
FEISHU_APP_WRITE_PERMISSION_MISSING_CODE = "calendar_write_app_permission_missing"
FEISHU_APP_WRITE_PERMISSION_MISSING_MESSAGE_ZH = (
    "飞书应用尚未开通或发布日历写入权限（calendar:calendar.event:create / update / delete），"
    "本次日程操作未执行。请勿重试，请联系管理员在飞书开放平台开通并发布这 3 项权限后再试。"
)
FEISHU_APP_WRITE_PERMISSION_MISSING_MESSAGE_EN = (
    "The Feishu app does not have calendar write permissions "
    "(calendar:calendar.event:create / update / delete) enabled and published yet, "
    "so no calendar change was made. Do not retry; ask an administrator to enable and "
    "publish these 3 permissions in the Feishu Open Platform before trying again."
)
FEISHU_APP_WRITE_PERMISSION_MISSING_OAUTH_MESSAGE_ZH = (
    "飞书应用尚未开通或发布日历写入权限（calendar:calendar.event:create / update / delete）。"
    "请勿重试，请联系管理员在飞书开放平台开通并发布这 3 项权限后再试。"
)
FEISHU_USER_WRITE_SCOPE_MISSING_MESSAGE_ZH = (
    "你的飞书日历授权缺少所需的日程写入权限，本次日程操作未执行。"
    f"请到「设置 → 外部集成」（{PERSONAL_INTEGRATIONS_SETTINGS_PATH}）"
    "点击「允许新建 / 修改 / 删除日程」重新授权后再试，请勿直接重试。"
)
FEISHU_USER_WRITE_SCOPE_MISSING_MESSAGE_EN = (
    "Your Feishu Calendar authorization is missing the required event write scope, "
    "so no calendar change was made. Do not retry directly; go to Settings -> External "
    f"Integrations ({PERSONAL_INTEGRATIONS_SETTINGS_PATH}), click "
    '"Allow creating, editing, and deleting events" to re-authorize, and then try again.'
)
FEISHU_WRITE_REJECTED_CODE = "calendar_write_rejected"
FEISHU_WRITE_REJECTED_MESSAGE_ZH = (
    "飞书拒绝了这次日程操作，本次未做任何改动，请勿重试。请稍后在飞书日历核对日程或账号状态。"
)
FEISHU_WRITE_REJECTED_MESSAGE_EN = (
    "Feishu rejected this calendar operation, so no change was made. "
    "Do not retry; check the event or your account status in Feishu Calendar."
)
_DEFAULT_TIMEOUT = httpx.Timeout(connect=5.0, read=20.0, write=10.0, pool=5.0)
_MAX_ATTENDEE_PAGES = 20


class FeishuCalendarAPIError(RuntimeError):
    """Error returned by Feishu Calendar v4 API (never includes access tokens)."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        code: int | None = None,
        error_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.error_code = error_code


def _iso_to_unix_str(value: str, tz_name: str = "UTC") -> str:
    cleaned = str(value or "").strip()
    if not cleaned:
        raise ValueError("datetime value is required")
    if cleaned.isdigit():
        return cleaned
    tz = ZoneInfo(tz_name or "UTC")
    if len(cleaned) == 10 and cleaned[4] == "-" and cleaned[7] == "-":
        dt = datetime(
            int(cleaned[0:4]), int(cleaned[5:7]), int(cleaned[8:10]), tzinfo=tz
        )
        return str(int(dt.timestamp()))
    norm = cleaned[:-1] + "+00:00" if cleaned.endswith("Z") else cleaned
    dt = datetime.fromisoformat(norm)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return str(int(dt.timestamp()))


def _feishu_time_to_iso(time_obj: Any, *, tz_name: str = "UTC") -> dict[str, Any]:
    if not isinstance(time_obj, Mapping):
        return {}
    if time_obj.get("date"):
        return {"date": str(time_obj["date"])}
    raw_ts = time_obj.get("timestamp")
    if raw_ts is not None:
        try:
            tz = ZoneInfo(str(time_obj.get("timezone") or tz_name or "UTC"))
            dt = datetime.fromtimestamp(int(str(raw_ts)), tz=UTC).astimezone(tz)
            return {"dateTime": dt.isoformat(), "timeZone": str(tz)}
        except (ValueError, KeyError):
            return {"timestamp": str(raw_ts)}
    return {}


def _normalize_feishu_attendees(raw_attendees: Any) -> list[dict[str, Any]]:
    """Map Feishu attendee objects (``open_id`` / ``user_id`` / ``third_party_email``) to unified entries."""
    attendees: list[dict[str, Any]] = []
    if not isinstance(raw_attendees, Sequence) or isinstance(raw_attendees, (str, bytes)):
        return attendees
    for att in raw_attendees:
        if isinstance(att, Mapping):
            account_id = str(
                att.get("account_id") or att.get("open_id") or att.get("user_id") or ""
            ).strip()
            display_name = str(att.get("display_name") or "").strip()
            email = str(att.get("email") or att.get("third_party_email") or "").strip()
            label = email or display_name or account_id
            if not label and not account_id:
                continue
            entry: dict[str, Any] = {
                "email": label,
                "self": bool(att.get("self")),
            }
            if account_id:
                entry["account_id"] = account_id
            if display_name:
                entry["display_name"] = display_name
            if att.get("rsvp_status"):
                entry["response_status"] = att["rsvp_status"]
            attendees.append(entry)
        elif isinstance(att, str) and att.strip():
            attendees.append({"email": att.strip(), "self": False})
    return attendees


def _attendee_fingerprint_key(att: Any) -> str:
    if isinstance(att, Mapping):
        acct = str(att.get("account_id") or att.get("open_id") or att.get("user_id") or "").strip()
        email = str(att.get("email") or att.get("third_party_email") or "").strip().lower()
        name = str(att.get("display_name") or "").strip()
        return f"{acct}|{email}|{name}"
    return str(att or "").strip().lower()


def feishu_event_version_marker(event: Mapping[str, Any]) -> str:
    """Build a reliable version marker for a Feishu event using content fingerprint (+ ``updated`` if present).

    Feishu Calendar v4 GET responses do not guarantee a mutable ``update_time`` (only
    immutable ``create_time``), so hashing the canonical event content (including reminders
    and recurrence scope/rules) detects any approval-relevant drift between confirmation
    and execution.
    """
    raw_atts = event.get("attendees")
    att_keys = (
        sorted(_attendee_fingerprint_key(a) for a in raw_atts)
        if isinstance(raw_atts, Sequence) and not isinstance(raw_atts, (str, bytes))
        else []
    )
    raw_rems = event.get("reminders")
    rem_keys = (
        sorted(
            (
                str(r.get("method") or "").strip().lower(),
                int(r["minutes"]),
            )
            for r in raw_rems
            if isinstance(r, Mapping) and "minutes" in r
        )
        if isinstance(raw_rems, Sequence) and not isinstance(raw_rems, (str, bytes))
        else []
    )
    raw_rec = event.get("recurrence")
    if isinstance(raw_rec, str) and raw_rec.strip():
        rec_keys = [raw_rec.strip()]
    elif isinstance(raw_rec, Sequence) and not isinstance(raw_rec, (str, bytes)):
        rec_keys = [str(r).strip() for r in raw_rec if str(r).strip()]
    else:
        rec_keys = []
    canonical = json.dumps(
        {
            "summary": str(event.get("summary") or ""),
            "start": event.get("start") if isinstance(event.get("start"), Mapping) else {},
            "end": event.get("end") if isinstance(event.get("end"), Mapping) else {},
            "location": str(event.get("location") or ""),
            "description": str(event.get("description") or ""),
            "attendees": att_keys,
            "reminders": rem_keys,
            "recurrence": rec_keys,
            "recurring_event_id": str(event.get("recurring_event_id") or "").strip(),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]
    upd = str(event.get("updated") or "").strip()
    return f"{upd}:{digest}" if upd else f"fp:{digest}"


def normalize_feishu_event(
    raw: Mapping[str, Any],
    *,
    calendar_id: str,
    tz_name: str = "UTC",
) -> dict[str, Any]:
    """Normalize a Feishu Calendar v4 event object into the unified tool representation."""
    organizer_raw = raw.get("event_organizer")
    if not isinstance(organizer_raw, Mapping):
        organizer_raw = raw.get("organizer")
    organizer: dict[str, Any] | None = None
    if isinstance(organizer_raw, Mapping):
        org_user_id = str(
            organizer_raw.get("open_id") or organizer_raw.get("user_id") or ""
        ).strip()
        org_email = str(organizer_raw.get("email") or "").strip()
        org_display = str(organizer_raw.get("display_name") or "").strip()
        if org_user_id or org_email or org_display:
            organizer = {"self": bool(organizer_raw.get("self"))}
            if org_user_id:
                organizer["user_id"] = org_user_id
            if org_email:
                organizer["email"] = org_email
            if org_display:
                organizer["display_name"] = org_display
    elif isinstance(organizer_raw, str) and organizer_raw.strip():
        val = organizer_raw.strip()
        organizer = (
            {"email": val, "self": False}
            if "@" in val
            else {"user_id": val, "self": False}
        )

    raw_update_time = str(raw.get("update_time") or "").strip() or None
    normalized: dict[str, Any] = {
        "provider": "feishu",
        "provider_label": "[飞书日历]",
        "calendar_id": calendar_id,
        "event_id": str(raw.get("event_id") or ""),
        "summary": str(raw.get("summary") or ""),
        "description": str(raw.get("description") or ""),
        "location": (
            str(raw["location"].get("name") or "")
            if isinstance(raw.get("location"), Mapping)
            else str(raw.get("location") or "")
        ),
        "start": _feishu_time_to_iso(raw.get("start_time"), tz_name=tz_name),
        "end": _feishu_time_to_iso(raw.get("end_time"), tz_name=tz_name),
        "status": str(raw.get("status") or "confirmed"),
        "updated": raw_update_time,
        "attendees": _normalize_feishu_attendees(raw.get("attendees")),
        "organizer": organizer,
        "reminders": list(raw.get("reminders") or []),
        "html_link": raw.get("app_link"),
    }
    org_cal_id = str(raw.get("organizer_calendar_id") or "").strip()
    if org_cal_id:
        normalized["organizer_calendar_id"] = org_cal_id
    recurrence = raw.get("recurrence")
    if isinstance(recurrence, str) and recurrence.strip():
        normalized["recurrence"] = [recurrence.strip()]
    elif isinstance(recurrence, list) and recurrence:
        rules = [str(r).strip() for r in recurrence if str(r).strip()]
        if rules:
            normalized["recurrence"] = rules
    recurring_event_id = str(raw.get("recurring_event_id") or "").strip()
    if recurring_event_id:
        normalized["recurring_event_id"] = recurring_event_id
    if raw.get("attendees_truncated"):
        normalized["attendees_truncated"] = True
    idem_key = str(raw.get("idempotency_key") or "").strip()
    if idem_key:
        normalized["idempotency_key"] = idem_key
    normalized["version_marker"] = feishu_event_version_marker(normalized)
    return normalized


def build_feishu_event_body(
    *,
    summary: str | None = None,
    description: str | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
    tz_name: str = "UTC",
    all_day: bool = False,
    location: str | None = None,
    reminders: Sequence[Mapping[str, Any]] | None = None,
    need_notification: bool | None = None,
) -> dict[str, Any]:
    """Build a Feishu Calendar v4 event create/patch payload."""
    body: dict[str, Any] = {}
    if summary is not None:
        body["summary"] = summary.strip()
    if description is not None:
        body["description"] = description
    if location is not None:
        body["location"] = {"name": location.strip()}
    if start_time is not None:
        if all_day:
            body["start_time"] = {"date": start_time[:10]}
        else:
            body["start_time"] = {
                "timestamp": _iso_to_unix_str(start_time, tz_name),
                "timezone": tz_name or "UTC",
            }
    if end_time is not None:
        if all_day:
            body["end_time"] = {"date": end_time[:10]}
        else:
            body["end_time"] = {
                "timestamp": _iso_to_unix_str(end_time, tz_name),
                "timezone": tz_name or "UTC",
            }
    if reminders is not None:
        body["reminders"] = [
            {"minutes": max(0, int(r.get("minutes", 10)))}
            for r in reminders
            if isinstance(r, Mapping)
        ]
    if need_notification is not None:
        body["need_notification"] = bool(need_notification)
    return body


@runtime_checkable
class FeishuCalendarClientProtocol(Protocol):
    """Injectable protocol for Feishu Calendar v4 API operations."""

    async def list_calendars(
        self,
        *,
        access_token: str,
        page_size: int = 50,
        page_token: str | None = None,
    ) -> list[dict[str, Any]]: ...

    async def list_events(
        self,
        *,
        access_token: str,
        calendar_id: str,
        start_time: str,
        end_time: str,
        tz_name: str = "UTC",
        page_size: int = 50,
        page_token: str | None = None,
    ) -> list[dict[str, Any]]: ...

    async def list_events_page(
        self,
        *,
        access_token: str,
        calendar_id: str,
        start_time: str,
        end_time: str,
        tz_name: str = "UTC",
        page_size: int = 50,
        page_token: str | None = None,
    ) -> dict[str, Any]: ...

    async def get_event(
        self,
        *,
        access_token: str,
        calendar_id: str,
        event_id: str,
        tz_name: str = "UTC",
    ) -> dict[str, Any]: ...

    async def create_event(
        self,
        *,
        access_token: str,
        calendar_id: str,
        body: Mapping[str, Any],
        attendees: Sequence[str] | None = None,
        tz_name: str = "UTC",
        idempotency_key: str | None = None,
        before_attendees_write: Callable[[], Awaitable[Any]] | None = None,
    ) -> dict[str, Any]: ...

    async def update_event(
        self,
        *,
        access_token: str,
        calendar_id: str,
        event_id: str,
        body: Mapping[str, Any],
        tz_name: str = "UTC",
    ) -> dict[str, Any]: ...

    async def delete_event(
        self,
        *,
        access_token: str,
        calendar_id: str,
        event_id: str,
        need_notification: bool = True,
    ) -> dict[str, Any]: ...


class FeishuCalendarClient:
    """Async HTTP client for Feishu Calendar v4 personal calendar endpoints."""

    def __init__(
        self,
        *,
        base_url: str = FEISHU_CALENDAR_V4_BASE,
        timeout: httpx.Timeout = _DEFAULT_TIMEOUT,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout

    async def _request(
        self,
        method: str,
        path: str,
        *,
        access_token: str,
        operation: str,
        params: Mapping[str, Any] | None = None,
        json_body: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        assert_no_advisory_lock_held(f"feishu_calendar.{operation}")
        url = f"{self._base_url}{path}"
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=utf-8",
        }
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                resp = await client.request(
                    method,
                    url,
                    headers=headers,
                    params=params,
                    json=json_body,
                )
        except httpx.HTTPError as exc:
            raise FeishuCalendarAPIError(
                f"Failed to contact Feishu Calendar API ({type(exc).__name__}).",
                error_code="network_error",
            ) from None

        try:
            payload = resp.json()
        except ValueError:
            raise FeishuCalendarAPIError(
                f"Feishu Calendar API returned non-JSON HTTP {resp.status_code}.",
                status_code=resp.status_code,
            ) from None

        code = payload.get("code") if isinstance(payload, Mapping) else None
        if resp.status_code >= 400 or (code is not None and int(code) != 0):
            msg = str(
                payload.get("msg") if isinstance(payload, Mapping) else ""
            ) or f"Feishu Calendar API error (HTTP {resp.status_code})"
            raise FeishuCalendarAPIError(
                msg,
                status_code=resp.status_code,
                code=int(code) if code is not None else None,
            )
        data = payload.get("data") if isinstance(payload, Mapping) else {}
        return dict(data) if isinstance(data, Mapping) else {}

    async def list_calendars(
        self,
        *,
        access_token: str,
        page_size: int = 50,
        page_token: str | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"page_size": max(50, min(int(page_size), 1000))}
        if page_token:
            params["page_token"] = page_token
        data = await self._request(
            "GET",
            "/calendars",
            access_token=access_token,
            operation="list_calendars",
            params=params,
        )
        items = data.get("calendar_list") or []
        calendars: list[dict[str, Any]] = []
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, Mapping):
                    continue
                calendars.append(
                    {
                        "provider": "feishu",
                        "provider_label": "[飞书日历]",
                        "calendar_id": str(item.get("calendar_id") or ""),
                        "summary": str(item.get("summary") or ""),
                        "primary": str(item.get("type") or "") == "primary",
                        "role": item.get("role"),
                    }
                )
        return calendars

    async def list_events_page(
        self,
        *,
        access_token: str,
        calendar_id: str,
        start_time: str,
        end_time: str,
        tz_name: str = "UTC",
        page_size: int = 50,
        page_token: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "start_time": _iso_to_unix_str(start_time, tz_name),
            "end_time": _iso_to_unix_str(end_time, tz_name),
            "page_size": max(50, min(int(page_size), 500)),
        }
        if page_token:
            params["page_token"] = page_token
        data = await self._request(
            "GET",
            f"/calendars/{calendar_id}/events",
            access_token=access_token,
            operation="list_events",
            params=params,
        )
        items = data.get("items") or []
        normalized = [
            normalize_feishu_event(item, calendar_id=calendar_id, tz_name=tz_name)
            for item in items
            if isinstance(item, Mapping)
        ]
        next_token = str(data.get("page_token") or "").strip() or None
        has_more = bool(data.get("has_more")) or bool(next_token)
        return {
            "items": normalized,
            "has_more": has_more,
            "page_token": next_token,
        }

    async def list_events(
        self,
        *,
        access_token: str,
        calendar_id: str,
        start_time: str,
        end_time: str,
        tz_name: str = "UTC",
        page_size: int = 50,
        page_token: str | None = None,
    ) -> list[dict[str, Any]]:
        page = await self.list_events_page(
            access_token=access_token,
            calendar_id=calendar_id,
            start_time=start_time,
            end_time=end_time,
            tz_name=tz_name,
            page_size=page_size,
            page_token=page_token,
        )
        return list(page.get("items") or [])

    async def get_event(
        self,
        *,
        access_token: str,
        calendar_id: str,
        event_id: str,
        tz_name: str = "UTC",
    ) -> dict[str, Any]:
        data = await self._request(
            "GET",
            f"/calendars/{calendar_id}/events/{event_id}",
            access_token=access_token,
            operation="get_event",
            params={
                "user_id_type": "open_id",
                "need_attendee": "true",
                "max_attendee_num": 100,
            },
        )
        ev_raw = data.get("event") if isinstance(data.get("event"), Mapping) else data
        ev = dict(ev_raw) if isinstance(ev_raw, Mapping) else {}
        attendees_truncated = False
        if ev.get("has_more_attendee") or data.get("has_more_attendee"):
            full_attendees: list[dict[str, Any]] = []
            page_token: str | None = None
            for _ in range(_MAX_ATTENDEE_PAGES):
                att_params: dict[str, Any] = {
                    "user_id_type": "open_id",
                    "page_size": 100,
                }
                if page_token:
                    att_params["page_token"] = page_token
                att_data = await self._request(
                    "GET",
                    f"/calendars/{calendar_id}/events/{event_id}/attendees",
                    access_token=access_token,
                    operation="list_event_attendees",
                    params=att_params,
                )
                page_items = att_data.get("items") or []
                if isinstance(page_items, list):
                    for item in page_items:
                        if isinstance(item, Mapping):
                            full_attendees.append(dict(item))
                next_tok = str(att_data.get("page_token") or "").strip() or None
                if not att_data.get("has_more"):
                    attendees_truncated = False
                    break
                attendees_truncated = True
                if not next_tok:
                    break
                page_token = next_tok
            ev["attendees"] = full_attendees
        if attendees_truncated:
            ev["attendees_truncated"] = True
        return normalize_feishu_event(ev, calendar_id=calendar_id, tz_name=tz_name)

    async def create_event(
        self,
        *,
        access_token: str,
        calendar_id: str,
        body: Mapping[str, Any],
        attendees: Sequence[str] | None = None,
        tz_name: str = "UTC",
        idempotency_key: str | None = None,
        before_attendees_write: Callable[[], Awaitable[Any]] | None = None,
    ) -> dict[str, Any]:
        params = (
            {"idempotency_key": str(idempotency_key).strip()}
            if idempotency_key and str(idempotency_key).strip()
            else None
        )
        data = await self._request(
            "POST",
            f"/calendars/{calendar_id}/events",
            access_token=access_token,
            operation="create_event",
            params=params,
            json_body=body,
        )
        ev = data.get("event") if isinstance(data.get("event"), Mapping) else data
        normalized = normalize_feishu_event(ev, calendar_id=calendar_id, tz_name=tz_name)
        cleaned_attendees = [str(a).strip() for a in (attendees or []) if str(a).strip()]
        if cleaned_attendees and normalized.get("event_id"):
            if before_attendees_write is not None:
                abort_info = await before_attendees_write()
                if abort_info is not None:
                    abort_code = (
                        str(abort_info[0])
                        if isinstance(abort_info, tuple) and len(abort_info) >= 2
                        else "scope_changed"
                    )
                    abort_msg = (
                        str(abort_info[1])
                        if isinstance(abort_info, tuple) and len(abort_info) >= 2
                        else str(abort_info)
                    )
                    normalized["attendees_status"] = "failed"
                    normalized["attendees_abort_code"] = abort_code
                    normalized["attendees_error"] = abort_msg
                    normalized["failed_attendees"] = cleaned_attendees
                    return normalized
            attendee_items = [
                {"type": "third_party", "third_party_email": email}
                if "@" in email
                else {"type": "user", "user_id": email}
                for email in cleaned_attendees
            ]
            try:
                await self._request(
                    "POST",
                    f"/calendars/{calendar_id}/events/{normalized['event_id']}/attendees",
                    access_token=access_token,
                    operation="create_event_attendees",
                    json_body={
                        "attendees": attendee_items,
                        "need_notification": bool(body.get("need_notification", True)),
                    },
                )
            except FeishuCalendarAPIError as exc:
                is_ambiguous = exc.error_code == "network_error" or (
                    isinstance(exc.status_code, int) and exc.status_code >= 500
                )
                normalized["attendees_status"] = "unconfirmed" if is_ambiguous else "failed"
                normalized["attendees_error"] = str(exc)
                if is_ambiguous:
                    normalized["pending_attendees"] = cleaned_attendees
                else:
                    normalized["failed_attendees"] = cleaned_attendees
                return normalized
            normalized["attendees"] = [{"email": a} for a in cleaned_attendees]
        return normalized

    async def update_event(
        self,
        *,
        access_token: str,
        calendar_id: str,
        event_id: str,
        body: Mapping[str, Any],
        tz_name: str = "UTC",
    ) -> dict[str, Any]:
        data = await self._request(
            "PATCH",
            f"/calendars/{calendar_id}/events/{event_id}",
            access_token=access_token,
            operation="update_event",
            json_body=body,
        )
        ev = data.get("event") if isinstance(data.get("event"), Mapping) else data
        return normalize_feishu_event(ev, calendar_id=calendar_id, tz_name=tz_name)

    async def delete_event(
        self,
        *,
        access_token: str,
        calendar_id: str,
        event_id: str,
        need_notification: bool = True,
    ) -> dict[str, Any]:
        await self._request(
            "DELETE",
            f"/calendars/{calendar_id}/events/{event_id}",
            access_token=access_token,
            operation="delete_event",
            params={"need_notification": "true" if need_notification else "false"},
        )
        return {
            "provider": "feishu",
            "calendar_id": calendar_id,
            "event_id": event_id,
            "deleted": True,
        }


def feishu_required_scopes_for(action: str) -> tuple[str, ...]:
    """Return the Feishu OAuth scopes required for a personal calendar tool action."""
    if action == "list_calendars":
        return (FEISHU_SCOPE_CALENDAR_RO,)
    if action == "create_event":
        return (FEISHU_SCOPE_CALENDAR_EVENT_CREATE,)
    if action == "update_event":
        return (FEISHU_SCOPE_CALENDAR_EVENT_UPDATE,)
    if action == "delete_event":
        return (FEISHU_SCOPE_CALENDAR_EVENT_DELETE,)
    return (FEISHU_SCOPE_CALENDAR_EVENT_READ,)


def is_feishu_event_self_organized(
    event: Mapping[str, Any],
    *,
    owner_account_id: str | None = None,
    owner_email: str | None = None,
) -> bool:
    """Return True iff the connected Feishu member is explicitly the organizer of ``event``.

    Matches ``organizer.user_id`` (open_id) against ``owner_account_id``, or
    ``organizer.email`` against ``owner_email``. Never trusts ``organizer.self`` alone
    and never infers ownership from writable preferences such as ``primary_calendar_id``.
    """
    owner_id = str(owner_account_id or "").strip()
    owner_mail = str(owner_email or "").strip().lower()
    organizer = event.get("organizer")
    if not isinstance(organizer, Mapping):
        return False
    org_uid = str(organizer.get("open_id") or organizer.get("user_id") or "").strip()
    if org_uid:
        return bool(owner_id and org_uid == owner_id)
    org_email = str(organizer.get("email") or "").strip().lower()
    if org_email:
        return bool(owner_mail and org_email == owner_mail)
    return False


def validate_feishu_write_fields(
    *,
    action: str,
    attendees: Sequence[str] | None,
    reminders: Sequence[Mapping[str, Any]] | None,
    use_default_reminders: bool | None,
) -> tuple[str, str] | None:
    """Reject fields that Feishu Calendar v4 cannot apply on the requested write action."""
    if action == "update_event" and attendees is not None:
        return (
            "unsupported_field_for_provider",
            "飞书日历不支持在修改日程时变更参会人；如需调整参会人，请在飞书客户端修改或新建日程。",
        )
    if (
        action in ("create_event", "update_event")
        and use_default_reminders is not None
        and reminders is None
    ):
        return (
            "unsupported_field_for_provider",
            "飞书日历不支持单独设置 use_default_reminders，请通过 reminders 指定具体提醒分钟数。",
        )
    return None


def build_feishu_write_spec(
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
    """Build Feishu's normalized write payload and matching confirmation-card fields."""
    del before_attendees, target_external_attendees
    field_err = validate_feishu_write_fields(
        action=action,
        attendees=attendees,
        reminders=reminders,
        use_default_reminders=use_default_reminders,
    )
    if field_err is not None:
        return None, field_err

    if action == "delete_event":
        assert event_id is not None
        write_payload: dict[str, Any] = {
            "calendar_id": calendar_id,
            "event_id": event_id,
            "need_notification": requires_second_confirm,
        }
    else:
        write_payload = build_feishu_event_body(
            summary=summary,
            description=description,
            start_time=start_time,
            end_time=end_time,
            tz_name=tz_name,
            all_day=all_day,
            location=location,
            reminders=reminders,
            need_notification=requires_second_confirm,
        )
        if action == "update_event":
            mutable_keys = set(write_payload.keys()) - {"need_notification"}
            if not mutable_keys:
                return None, (
                    "empty_update",
                    "未指定任何可修改的日程字段，请至少提供一个待更新字段。",
                )

    loc_obj = write_payload.get("location")
    card_fields: dict[str, Any] = {
        "summary": write_payload.get("summary"),
        "description": write_payload.get("description"),
        "location": loc_obj.get("name") if isinstance(loc_obj, Mapping) else None,
        "start_time": start_time if "start_time" in write_payload else None,
        "end_time": end_time if "end_time" in write_payload else None,
        "reminders": write_payload.get("reminders"),
        "use_default_reminders": None,
        "attendees": list(attendees) if action == "create_event" and attendees is not None else None,
        "attendees_set": action == "create_event" and attendees is not None,
        "description_set": "description" in write_payload,
        "location_set": "location" in write_payload,
        "reminders_set": "reminders" in write_payload,
    }
    return {"write_payload": write_payload, "card_fields": card_fields}, None


def feishu_remote_event_matches_approved_update(
    remote_ev: Mapping[str, Any],
    *,
    write_payload: Mapping[str, Any],
    tz_name: str,
    bound_matcher: Callable[..., bool],
) -> tuple[int, bool]:
    """Verify Feishu-specific update fields on ``remote_ev`` during unconfirmed reconciliation."""
    checked = 0
    if "location" in write_payload:
        checked += 1
        raw_loc = write_payload["location"]
        exp_loc = (
            str(raw_loc.get("name") or "").strip()
            if isinstance(raw_loc, Mapping)
            else str(raw_loc or "").strip()
        )
        if str(remote_ev.get("location") or "").strip() != exp_loc:
            return checked, False
    for body_key, ev_field in (("start_time", "start"), ("end_time", "end")):
        if body_key in write_payload:
            checked += 1
            bound_val = write_payload[body_key]
            if not isinstance(bound_val, Mapping):
                return checked, False
            if bound_val.get("date"):
                if not bound_matcher(
                    remote_ev,
                    ev_field,
                    expected_str=str(bound_val["date"]),
                    tz_name=tz_name,
                    all_day=True,
                ):
                    return checked, False
            elif bound_val.get("timestamp") is not None:
                if not bound_matcher(
                    remote_ev,
                    ev_field,
                    expected_str=str(bound_val["timestamp"]),
                    tz_name=str(bound_val.get("timezone") or tz_name or "UTC"),
                    all_day=False,
                ):
                    return checked, False
            else:
                return checked, False
    if "reminders" in write_payload:
        checked += 1
        exp_mins = sorted(
            int(r.get("minutes", 10))
            for r in (write_payload.get("reminders") or [])
            if isinstance(r, Mapping)
        )
        rem_list = remote_ev.get("reminders")
        if not isinstance(rem_list, Sequence) or isinstance(rem_list, (str, bytes)):
            return checked, False
        got_mins = sorted(
            int(r["minutes"])
            for r in rem_list
            if isinstance(r, Mapping) and "minutes" in r
        )
        if got_mins != exp_mins:
            return checked, False
    return checked, True


async def fetch_feishu_event(
    client: FeishuCalendarClientProtocol,
    *,
    access_token: str,
    calendar_id: str,
    event_id: str,
    tz_name: str,
) -> dict[str, Any]:
    """Fetch and normalize one Feishu Calendar event."""
    return await client.get_event(
        access_token=access_token,
        calendar_id=calendar_id,
        event_id=event_id,
        tz_name=tz_name,
    )


async def list_feishu_events_for_reconcile(
    client: FeishuCalendarClientProtocol,
    *,
    access_token: str,
    calendar_id: str,
    time_min: str,
    time_max: str,
    tz_name: str,
    summary_hint: str | None = None,
) -> list[dict[str, Any]]:
    """List normalized Feishu events in a window for unconfirmed create reconciliation."""
    del summary_hint
    page = await client.list_events_page(
        access_token=access_token,
        calendar_id=calendar_id,
        start_time=time_min,
        end_time=time_max,
        tz_name=tz_name,
        page_size=200,
    )
    return list(page.get("items") or [])


def feishu_reconcile_window_hints(
    card_args: Mapping[str, Any],
    write_payload: Mapping[str, Any],
) -> tuple[str, str]:
    """Extract ``(start_hint, end_hint)`` from card args or Feishu payload bounds."""
    def _bound(field: str) -> str:
        val = card_args.get(field)
        if val:
            return str(val)
        raw = write_payload.get(field)
        if isinstance(raw, Mapping):
            if raw.get("date"):
                return str(raw["date"])
            if raw.get("timestamp") is not None:
                iso = _feishu_time_to_iso(raw)
                return str(iso.get("dateTime") or "")
        return ""

    return _bound("start_time"), _bound("end_time")


async def execute_feishu_calendar_write(
    client: FeishuCalendarClientProtocol,
    *,
    action: str,
    access_token: str,
    calendar_id: str,
    event_id: str | None,
    write_payload: Mapping[str, Any],
    attendees: Sequence[str] | None,
    tz_name: str,
    idempotency_key: str,
    requires_second_confirm: bool,
    before_secondary_write: Callable[[], Awaitable[Any]] | None = None,
) -> dict[str, Any]:
    """Dispatch a confirmed Feishu calendar write and return the unified tool result payload."""
    if action == "create_event":
        create_kwargs: dict[str, Any] = {
            "access_token": access_token,
            "calendar_id": calendar_id,
            "body": write_payload,
            "attendees": attendees,
            "tz_name": tz_name,
            "idempotency_key": idempotency_key,
        }
        if attendees and before_secondary_write is not None:
            create_kwargs["before_attendees_write"] = before_secondary_write
        ev = await client.create_event(**create_kwargs)
        att_status = str(ev.get("attendees_status") or "").strip().lower()
        created_id = str(ev.get("event_id") or "")
        if att_status == "failed":
            att_err = str(ev.get("attendees_error") or "")
            abort_code = str(ev.get("attendees_abort_code") or "").strip()
            res: dict[str, Any] = {
                "ok": True,
                "partial_success": True,
                "status": "event_created_attendees_failed",
                "action": "create_event",
                "provider": "feishu",
                "event_id": created_id,
                "event": ev,
                "attendees_added": False,
                "failed_attendees": list(ev.get("failed_attendees") or []),
                "attendees_error": att_err,
                "message": (
                    f"日程已创建（事件 ID：{created_id}），但未添加参会人"
                    f"{f'（{att_err}）' if att_err else ''}。"
                    "请不要重复新建日程，可在飞书日历中打开该日程手动补充参会人。"
                ),
            }
            if abort_code:
                res["attendees_abort_code"] = abort_code
            return res
        if att_status == "unconfirmed":
            att_err = str(ev.get("attendees_error") or "")
            return {
                "ok": False,
                "success": False,
                "partial_success": True,
                "status": "event_created_attendees_unconfirmed",
                "error": "write_result_unconfirmed",
                "check_calendar": True,
                "action": "create_event",
                "provider": "feishu",
                "event_id": created_id,
                "event": ev,
                "attendees_added": None,
                "pending_attendees": list(ev.get("pending_attendees") or []),
                "attendees_error": att_err,
                "message": (
                    f"日程已创建（事件 ID：{created_id}），但添加参会人请求未收到明确结果"
                    f"{f'（{att_err}）' if att_err else ''}。"
                    "请先到飞书日历核对该日程的参会人是否已加上，不要重复新建日程。"
                ),
            }
        return {
            "ok": True,
            "action": "create_event",
            "provider": "feishu",
            "event": ev,
        }
    if action == "update_event":
        assert event_id is not None
        ev = await client.update_event(
            access_token=access_token,
            calendar_id=calendar_id,
            event_id=str(event_id),
            body=write_payload,
            tz_name=tz_name,
        )
        return {
            "ok": True,
            "action": "update_event",
            "provider": "feishu",
            "event": ev,
        }
    assert event_id is not None
    del_res = await client.delete_event(
        access_token=access_token,
        calendar_id=calendar_id,
        event_id=str(event_id),
        need_notification=requires_second_confirm,
    )
    return {"ok": True, "action": "delete_event", **del_res}


def classify_feishu_calendar_oauth_error(
    *,
    service: str,
    calendar_write_requested: bool,
    stage: str,
    error_code: str | None = None,
    upstream_error: Exception | None = None,
) -> tuple[str, str] | None:
    """Classify Feishu OAuth callback/token-exchange errors for calendar write authorization.

    ``upstream_error`` is the token-exchange exception; its Feishu business code is read here.

    Only applies to ``callback`` (browser redirect error) and ``exchange_code`` (token
    exchange); identity lookup errors (``get_user_info``) are never attributed to calendar
    app write permissions.
    """
    if (
        service != "calendar"
        or not calendar_write_requested
        or stage not in ("callback", "exchange_code")
    ):
        return None
    provider_code = getattr(upstream_error, "feishu_code", None)
    if provider_code in FEISHU_APP_PERMISSION_MISSING_CODES:
        return (
            FEISHU_APP_WRITE_PERMISSION_MISSING_CODE,
            FEISHU_APP_WRITE_PERMISSION_MISSING_OAUTH_MESSAGE_ZH,
        )
    cleaned = str(error_code or "").strip().lower()
    if cleaned in FEISHU_OAUTH_APP_PERMISSION_ERRORS:
        return (
            FEISHU_APP_WRITE_PERMISSION_MISSING_CODE,
            FEISHU_APP_WRITE_PERMISSION_MISSING_OAUTH_MESSAGE_ZH,
        )
    return None


def classify_feishu_write_error(
    exc: Exception,
) -> tuple[str, str, dict[str, Any]] | None:
    """Classify Feishu write API errors by business code first, then bare HTTP 403."""
    if not isinstance(exc, FeishuCalendarAPIError):
        return None
    if exc.code is not None:
        if exc.code in FEISHU_APP_PERMISSION_MISSING_CODES:
            return (
                FEISHU_APP_WRITE_PERMISSION_MISSING_CODE,
                FEISHU_APP_WRITE_PERMISSION_MISSING_MESSAGE_ZH,
                {
                    "provider": "feishu",
                    "retryable": False,
                    "message_en": FEISHU_APP_WRITE_PERMISSION_MISSING_MESSAGE_EN,
                    "required_scopes": list(FEISHU_CALENDAR_WRITE_SCOPES),
                    "feishu_code": exc.code,
                },
            )
        if exc.code in FEISHU_USER_SCOPE_MISSING_CODES:
            return (
                "calendar_write_scope_missing",
                FEISHU_USER_WRITE_SCOPE_MISSING_MESSAGE_ZH,
                {
                    "provider": "feishu",
                    "retryable": False,
                    "settings_path": PERSONAL_INTEGRATIONS_SETTINGS_PATH,
                    "message_en": FEISHU_USER_WRITE_SCOPE_MISSING_MESSAGE_EN,
                    "feishu_code": exc.code,
                },
            )
        return None
    if exc.status_code == 403:
        return (
            FEISHU_WRITE_REJECTED_CODE,
            FEISHU_WRITE_REJECTED_MESSAGE_ZH,
            {
                "provider": "feishu",
                "retryable": False,
                "message_en": FEISHU_WRITE_REJECTED_MESSAGE_EN,
            },
        )
    return None


_default_feishu_calendar_client: FeishuCalendarClientProtocol | None = None


def get_feishu_calendar_client() -> FeishuCalendarClientProtocol:
    global _default_feishu_calendar_client
    if _default_feishu_calendar_client is None:
        _default_feishu_calendar_client = FeishuCalendarClient()
    return _default_feishu_calendar_client


__all__ = [
    "FEISHU_APP_PERMISSION_MISSING_CODES",
    "FEISHU_APP_WRITE_PERMISSION_MISSING_CODE",
    "FEISHU_APP_WRITE_PERMISSION_MISSING_MESSAGE_EN",
    "FEISHU_APP_WRITE_PERMISSION_MISSING_MESSAGE_ZH",
    "FEISHU_APP_WRITE_PERMISSION_MISSING_OAUTH_MESSAGE_ZH",
    "FEISHU_CALENDAR_DISPLAY_NAME",
    "FEISHU_CALENDAR_V4_BASE",
    "FEISHU_OAUTH_APP_PERMISSION_ERRORS",
    "FEISHU_USER_SCOPE_MISSING_CODES",
    "FEISHU_USER_WRITE_SCOPE_MISSING_MESSAGE_EN",
    "FEISHU_USER_WRITE_SCOPE_MISSING_MESSAGE_ZH",
    "FEISHU_WRITE_REJECTED_CODE",
    "FEISHU_WRITE_REJECTED_MESSAGE_EN",
    "FEISHU_WRITE_REJECTED_MESSAGE_ZH",
    "FeishuCalendarAPIError",
    "FeishuCalendarClient",
    "FeishuCalendarClientProtocol",
    "build_feishu_event_body",
    "build_feishu_write_spec",
    "classify_feishu_calendar_oauth_error",
    "classify_feishu_write_error",
    "execute_feishu_calendar_write",
    "feishu_event_version_marker",
    "feishu_reconcile_window_hints",
    "feishu_remote_event_matches_approved_update",
    "feishu_required_scopes_for",
    "fetch_feishu_event",
    "get_feishu_calendar_client",
    "is_feishu_event_self_organized",
    "list_feishu_events_for_reconcile",
    "normalize_feishu_event",
    "validate_feishu_write_fields",
]
