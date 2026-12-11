"""Direct LangChain tool ``dalton_calendar`` for personal Google & Feishu calendars (§5.1, §5.2).

Security invariants:
- Mounted in-process on the backend main agent only (zero sandbox or subagent exposure).
- Gated behind ``CapabilityId.GOOGLE_CALENDAR`` and ``CapabilityId.FEISHU_CALENDAR`` via
  ``DALTON_TOOL_REGISTRY.any_capabilities``; provider branches are clamped to active capabilities.
- Access tokens are NEVER cached or held by the tool; every upstream call acquires a
  short-lived token through Step 2's ``ensure_fresh_access_token(...)`` outside DB locks.
- Private surface is pre-checked before token acquisition, and touch recording runs
  atomically right before external calendar calls with the actual token's
  ``(auth_epoch, provider_account_id)`` verified under ``FOR UPDATE``.
- First-touch privacy notice is persisted and deduplicated per thread, claimed only when
  a call succeeds so failures/interrupts never lose the notice.
- Writes are open for Google and Feishu; they need the explicit write authorization bit
  plus the provider's write scopes, and delete is limited to events the member organizes.
- Write operations (create/update/delete) require L1 or L2 (external attendees) HITL
  confirmation via ``hitl_confirm(action_type, payload)``. On LangGraph resume, the tool
  restores and consumes ONLY the original approval row, executes the frozen normalized
  payload, re-verifies account generation and event version, and resumes Google MCP
  multi-round ``input_required`` elicitations using persisted ``requestState`` without
  re-running completed stages.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import json
import logging
from typing import Annotated, Any, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

from langchain_core.messages import ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, tool
from langgraph.errors import GraphInterrupt
from langgraph.types import Command
from pydantic import WithJsonSchema

from src.dalton.capabilities import (
    CapabilityId,
    effective_capabilities,
    get_connector_providers_summary,
    is_connector_service_ready,
    is_langsmith_tracing_active,
)
from src.dalton.database import user_integrations as db
from src.dalton.database.user_integrations import (
    ActionApprovalRow,
    IntegrationRow,
    IntegrationStatus,
)
from src.dalton.integrations.constants import (
    FEISHU_CALENDAR_SCOPES,
    PERSONAL_INTEGRATIONS_SETTINGS_PATH,
    get_connector_spec,
)
from src.dalton.integrations.feishu_calendar import (
    FEISHU_CALENDAR_DISPLAY_NAME,
    FeishuCalendarAPIError,
    FeishuCalendarClientProtocol,
    build_feishu_write_spec,
    classify_feishu_write_error,
    execute_feishu_calendar_write,
    feishu_event_version_marker,
    feishu_reconcile_window_hints,
    feishu_remote_event_matches_approved_update,
    feishu_required_scopes_for,
    fetch_feishu_event,
    get_feishu_calendar_client,
    is_feishu_event_self_organized,
    list_feishu_events_for_reconcile,
    validate_feishu_write_fields,
)
from src.dalton.integrations.google_calendar import (
    GOOGLE_CALENDAR_DISPLAY_NAME,
    GoogleCalendarAPIError,
    GoogleCalendarClientProtocol,
    GoogleMCPElicitationRequired,
    build_google_list_events_args,
    build_google_write_spec,
    compute_free_busy_slots,
    execute_google_calendar_write,
    fetch_google_event,
    fetch_google_event_with_elicitation,
    get_google_calendar_client,
    google_event_version_marker,
    google_reconcile_window_hints,
    google_remote_event_matches_approved_update,
    google_required_scopes_for,
    is_google_event_self_organized,
    list_google_events_for_reconcile,
    normalize_google_event,
    validate_google_write_fields,
)
from src.dalton.services.personal_integration_approval import (
    ELICITATION_APPROVAL_TTL_SECONDS,
    L1_APPROVAL_TTL_SECONDS,
    L2_APPROVAL_TTL_SECONDS,
    build_private_thread_web_deep_link,
    canonical_payload_sha256,
    compute_calendar_confirm_token,
    compute_elicitation_confirm_token,
    validate_elicitation_responses,
)
from src.dalton.services.personal_integration_guard import (
    PersonalSurfaceDeniedError,
    PersonalSurfaceVerificationResult,
    check_thread_surface_still_private,
    claim_first_touch_notice_if_needed,
    extract_surface_context,
    verify_personal_integration_surface,
)
from src.dalton.services.user_integrations_oauth import (
    FreshAccessToken,
    IntegrationNeedsReauthError,
    IntegrationNotConnectedError,
    MissingRequiredScopesError,
    PersonalIntegrationError,
    ensure_fresh_access_token,
    is_calendar_write_authorized,
)
from src.dalton.settings import get_deployment_timezone
from src.tools.secretary._commands import InjectedToolCallId, hitl_confirm

logger = logging.getLogger(__name__)

CalendarActionArg = Annotated[
    str,
    WithJsonSchema(
        {
            "type": "string",
            "enum": [
                "list_calendars",
                "list_events",
                "get_event",
                "check_availability",
                "create_event",
                "update_event",
                "delete_event",
            ],
        }
    ),
]
CalendarActionLiteral = Literal[
    "list_calendars",
    "list_events",
    "get_event",
    "check_availability",
    "create_event",
    "update_event",
    "delete_event",
]
CalendarProviderLiteral = Literal["auto", "google", "feishu"]

_READ_ACTIONS: frozenset[str] = frozenset(
    {"list_calendars", "list_events", "get_event", "check_availability"}
)
_WRITE_ACTIONS: frozenset[str] = frozenset(
    {"create_event", "update_event", "delete_event"}
)
_MAX_ELICITATION_ROUNDS = 4
_MAX_AVAILABILITY_PAGES = 20


@dataclass(frozen=True, slots=True)
class _CalendarProviderSpec:
    display_name: str
    required_scopes_for: Callable[[str], tuple[str, ...]]
    validate_write_fields: Callable[..., tuple[str, str] | None]
    build_write_spec: Callable[..., tuple[dict[str, Any] | None, tuple[str, str] | None]]
    event_version_marker: Callable[[Mapping[str, Any]], str]
    reconcile_window_hints: Callable[[Mapping[str, Any], Mapping[str, Any]], tuple[str, str]]
    is_self_organized: Callable[..., bool]
    matches_approved_update: Callable[..., tuple[int, bool]]
    supports_elicitation: bool
    fetch_event: Callable[..., Any]
    list_events_for_reconcile: Callable[..., Any]
    fetch_event_with_elicitation: Callable[..., Any] | None = None
    execute_elicited_write: Callable[..., Any] | None = None
    execute_direct_write: Callable[..., Any] | None = None
    classify_write_error: Callable[[Exception], tuple[str, str, dict[str, Any]] | None] | None = None


_CALENDAR_PROVIDERS: dict[str, _CalendarProviderSpec] = {
    "google": _CalendarProviderSpec(
        display_name=GOOGLE_CALENDAR_DISPLAY_NAME,
        required_scopes_for=google_required_scopes_for,
        validate_write_fields=validate_google_write_fields,
        build_write_spec=build_google_write_spec,
        event_version_marker=google_event_version_marker,
        reconcile_window_hints=google_reconcile_window_hints,
        is_self_organized=is_google_event_self_organized,
        matches_approved_update=google_remote_event_matches_approved_update,
        supports_elicitation=True,
        fetch_event=fetch_google_event,
        list_events_for_reconcile=list_google_events_for_reconcile,
        fetch_event_with_elicitation=fetch_google_event_with_elicitation,
        execute_elicited_write=execute_google_calendar_write,
    ),
    "feishu": _CalendarProviderSpec(
        display_name=FEISHU_CALENDAR_DISPLAY_NAME,
        required_scopes_for=feishu_required_scopes_for,
        validate_write_fields=validate_feishu_write_fields,
        build_write_spec=build_feishu_write_spec,
        event_version_marker=feishu_event_version_marker,
        reconcile_window_hints=feishu_reconcile_window_hints,
        is_self_organized=is_feishu_event_self_organized,
        matches_approved_update=feishu_remote_event_matches_approved_update,
        supports_elicitation=False,
        fetch_event=fetch_feishu_event,
        list_events_for_reconcile=list_feishu_events_for_reconcile,
        execute_direct_write=execute_feishu_calendar_write,
        classify_write_error=classify_feishu_write_error,
    ),
}


def _select_provider_client(
    provider: str,
    *,
    google_cli: GoogleCalendarClientProtocol,
    feishu_cli: FeishuCalendarClientProtocol,
) -> Any:
    """Select the injected calendar client by provider identity."""
    clients: dict[str, Any] = {"google": google_cli, "feishu": feishu_cli}
    return clients[provider]


def _tool_command(payload: Mapping[str, Any], tool_call_id: str) -> Command:
    return Command(
        update={
            "messages": [
                ToolMessage(
                    content=json.dumps(dict(payload), ensure_ascii=False, default=str),
                    tool_call_id=tool_call_id,
                    name="dalton_calendar",
                ),
            ],
        }
    )


def _error_command(
    error: str,
    message: str,
    tool_call_id: str,
    **extra: Any,
) -> Command:
    payload: dict[str, Any] = {
        "ok": False,
        "success": False,
        "error": error,
        "message": message,
    }
    payload.update(extra)
    return _tool_command(payload, tool_call_id)


def _auth_error_command(
    exc: Exception,
    *,
    provider: str,
    tool_call_id: str,
) -> Command:
    """Format a user-facing auth/scope guidance error (especially insufficient scopes)."""
    pname = _provider_display_name(provider)
    if isinstance(exc, MissingRequiredScopesError) or (
        isinstance(exc, IntegrationNeedsReauthError)
        and getattr(exc, "code", None) == "missing_required_scopes"
    ):
        return _error_command(
            "needs_reauth",
            f"你的{pname}当前授权权限不足，请前往「设置 → 集成」（{PERSONAL_INTEGRATIONS_SETTINGS_PATH}）"
            f"重新授权并勾选所需日历权限后再试。",
            tool_call_id,
            code="missing_required_scopes",
            provider=provider,
            settings_path=PERSONAL_INTEGRATIONS_SETTINGS_PATH,
        )
    if isinstance(exc, IntegrationNeedsReauthError):
        return _error_command(
            "needs_reauth",
            f"你的{pname}授权已失效，请前往「设置 → 集成」（{PERSONAL_INTEGRATIONS_SETTINGS_PATH}）重新授权后再试。",
            tool_call_id,
            code=getattr(exc, "code", "needs_reauth"),
            provider=provider,
            settings_path=PERSONAL_INTEGRATIONS_SETTINGS_PATH,
        )
    if isinstance(exc, IntegrationNotConnectedError):
        return _error_command(
            "not_connected",
            f"你尚未连接{pname}，请前往「设置 → 集成」（{PERSONAL_INTEGRATIONS_SETTINGS_PATH}）完成连接。",
            tool_call_id,
            provider=provider,
            settings_path=PERSONAL_INTEGRATIONS_SETTINGS_PATH,
        )
    return _error_command(
        "calendar_auth_failed",
        str(exc),
        tool_call_id,
        provider=provider,
        settings_path=PERSONAL_INTEGRATIONS_SETTINGS_PATH,
    )


_UNATTENDED_PLATFORMS: frozenset[str] = frozenset(
    {"automation", "system", "wakeup", "market_target"}
)
_UNATTENDED_ORIGINS: frozenset[str] = frozenset(
    {"automation", "agent", "system", "wakeup", "market_target", "report"}
)
_UNATTENDED_QUERY_TYPES: frozenset[str] = frozenset({"system", "market_target", "wakeup"})
UNATTENDED_CALENDAR_REFUSAL_MESSAGE = (
    "个人日历只能在你本人的对话里使用，自动任务暂不支持。"
)


def _is_unattended_automation_turn(config: RunnableConfig | None) -> bool:
    if not isinstance(config, Mapping):
        return False
    cfg = config.get("configurable")
    if isinstance(cfg, Mapping):
        if (
            str(cfg.get("automation_execution_id") or "").strip()
            or str(cfg.get("turn_origin_automation_id") or "").strip()
            or str(cfg.get("automation_id") or "").strip()
            or str(cfg.get("report_command_id") or "").strip()
        ):
            return True
        if (
            cfg.get("wake_turn") is True
            or cfg.get("unwatched") is True
            or cfg.get("unattended") is True
            or bool(cfg.get("automation_delivery"))
        ):
            return True
        if str(cfg.get("platform") or "").strip().lower() in _UNATTENDED_PLATFORMS:
            return True
        if str(cfg.get("query_type") or "").strip().lower() in _UNATTENDED_QUERY_TYPES:
            return True
        if str(cfg.get("origin") or "").strip().lower() in _UNATTENDED_ORIGINS:
            return True
        if str(cfg.get("run_origin") or "").strip().lower() in _UNATTENDED_ORIGINS:
            return True
        surface = cfg.get("surface")
        if (
            isinstance(surface, Mapping)
            and str(surface.get("platform") or "").strip().lower() in _UNATTENDED_PLATFORMS
        ):
            return True
    meta = config.get("metadata")
    if isinstance(meta, Mapping):
        if (
            str(meta.get("automation_id") or "").strip()
            or str(meta.get("automation_execution_id") or "").strip()
            or meta.get("unwatched") is True
        ):
            return True
        if str(meta.get("origin") or "").strip().lower() in _UNATTENDED_ORIGINS:
            return True
        if str(meta.get("query_type") or "").strip().lower() in _UNATTENDED_QUERY_TYPES:
            return True
    return False


def _enabled_calendar_providers() -> list[str]:
    caps = effective_capabilities()
    providers: list[str] = []
    for provider in _CALENDAR_PROVIDERS:
        spec = get_connector_spec(provider, "calendar")
        if spec is not None and CapabilityId(spec.capability_id) in caps:
            providers.append(provider)
    return providers


def _provider_display_name(provider: str) -> str:
    spec = _CALENDAR_PROVIDERS.get(provider)
    return spec.display_name if spec is not None else FEISHU_CALENDAR_DISPLAY_NAME


def _provider_not_ready_command(
    providers: Sequence[str],
    tool_call_id: str,
) -> Command | None:
    """Reuse backend ``ready`` summary to give admin-setup guidance when connectors are not ready."""
    summary = get_connector_providers_summary()
    not_ready = [
        p for p in providers if not is_connector_service_ready(summary.get(p), "calendar")
    ]
    if not not_ready or len(not_ready) < len(providers):
        return None
    names = "或".join(_provider_display_name(p) for p in not_ready)
    tracing_blocked = any(
        bool((summary.get(p) or {}).get("langsmith_tracing_enabled")) for p in not_ready
    )
    missing_creds = any(
        not bool((summary.get(p) or {}).get("credentials_ready")) for p in not_ready
    )
    if tracing_blocked:
        msg = "当前部署开启了调用追踪，个人日历不可用。"
    elif missing_creds:
        msg = (
            f"当前部署已开启{names}功能，但管理员尚未在「部署设置 → 集成凭据」完成客户端凭据配置，"
            f"暂无法自助连接，请联系管理员完成配置后再试。"
        )
    else:
        msg = (
            f"当前部署已开启{names}功能，但管理员尚未完成公开回调地址或服务端加密配置，"
            f"暂无法自助连接，请联系管理员完成配置后再试。"
        )
    return _error_command(
        "langsmith_tracing_incompatible" if tracing_blocked else "provider_not_ready",
        msg,
        tool_call_id,
        providers=list(not_ready),
        ready=False,
    )


def _required_scopes_for(provider: str, action: str) -> tuple[str, ...]:
    spec = _CALENDAR_PROVIDERS.get(provider)
    if spec is not None:
        return spec.required_scopes_for(action)
    return FEISHU_CALENDAR_SCOPES


def _default_calendar_id(conn_row: IntegrationRow, explicit: str | None) -> str:
    if explicit and explicit.strip():
        return explicit.strip()
    prefs = conn_row.preferences or {}
    pref_id = str(prefs.get("primary_calendar_id") or "").strip()
    if pref_id:
        return pref_id
    return "primary"


def _extract_external_attendees(
    attendees: Sequence[Any] | None,
    *,
    owner_email: str | None,
    owner_account_id: str | None = None,
) -> list[str]:
    """Return external attendee identifiers from normalized attendee entries (excluding the owner)."""
    owner_norm = str(owner_email or "").strip().lower()
    owner_id_norm = str(owner_account_id or "").strip().lower()
    external: list[str] = []
    seen: set[str] = set()
    for item in attendees or []:
        if isinstance(item, Mapping):
            if item.get("self"):
                continue
            acct = str(item.get("account_id") or "").strip()
            if owner_id_norm and acct and acct.lower() == owner_id_norm:
                continue
            email = str(item.get("email") or "").strip()
        else:
            email = str(item or "").strip()
        if not email:
            continue
        low = email.lower()
        if (owner_norm and low == owner_norm) or (owner_id_norm and low == owner_id_norm):
            continue
        if low not in seen:
            seen.add(low)
            external.append(email)
    return external


def _extract_first_decision(response: Any) -> dict[str, Any]:
    if not isinstance(response, Mapping):
        return {}
    decisions = response.get("decisions")
    if (
        not isinstance(decisions, Sequence)
        or isinstance(decisions, (str, bytes))
        or not decisions
    ):
        return {}
    first = decisions[0]
    return dict(first) if isinstance(first, Mapping) else {}


def _event_bound_value(event: Mapping[str, Any] | None, field: str) -> tuple[str | None, bool]:
    """Extract ISO/date string and ``is_all_day`` flag from a normalized event's ``start``/``end``."""
    if not isinstance(event, Mapping):
        return None, False
    obj = event.get(field)
    if not isinstance(obj, Mapping):
        return None, False
    if obj.get("date"):
        return str(obj["date"]), True
    if obj.get("dateTime"):
        return str(obj["dateTime"]), False
    return None, False


def _normalize_calendar_write_request(
    *,
    provider: str,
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
    existing_event: Mapping[str, Any] | None,
    owner_email: str | None,
    account_email: str | None,
    idempotency_key: str | None = None,
    owner_account_id: str | None = None,
) -> tuple[dict[str, Any] | None, tuple[str, str] | None]:
    """Build ONE canonical normalized write specification used for BOTH card rendering and execution.

    Dispatches provider-specific field validation, payload construction, and card field extraction
    to the provider module. Returns ``(spec, None)`` or ``(None, (error_code, error_message))``.
    """
    del idempotency_key
    prov_spec = _CALENDAR_PROVIDERS[provider]
    field_err = prov_spec.validate_write_fields(
        action=action,
        attendees=attendees,
        reminders=reminders,
        use_default_reminders=use_default_reminders,
    )
    if field_err is not None:
        return None, field_err

    eff_start = start_time.strip() if isinstance(start_time, str) and start_time.strip() else None
    eff_end = end_time.strip() if isinstance(end_time, str) and end_time.strip() else None
    eff_all_day = bool(all_day)

    # Single-bound time updates fill the omitted bound from existing_event so both
    # providers receive a complete, consistent interval and the card shows exact bounds.
    if action == "update_event" and (eff_start is not None) != (eff_end is not None):
        ex_start, ex_start_all_day = _event_bound_value(existing_event, "start")
        ex_end, ex_end_all_day = _event_bound_value(existing_event, "end")
        if eff_start is None and ex_start is not None:
            eff_start = ex_start
            if not eff_all_day and ex_start_all_day and ex_end_all_day:
                eff_all_day = True
        elif eff_end is None and ex_end is not None:
            eff_end = ex_end
            if not eff_all_day and ex_start_all_day and ex_end_all_day:
                eff_all_day = True

    cleaned_attendees: list[str] | None = (
        [str(a).strip() for a in attendees if str(a).strip()]
        if attendees is not None
        else None
    )

    before_attendees = (
        _extract_external_attendees(
            existing_event.get("attendees"),
            owner_email=owner_email,
            owner_account_id=owner_account_id,
        )
        if existing_event is not None
        else []
    )
    target_external_attendees = _extract_external_attendees(
        cleaned_attendees,
        owner_email=owner_email,
        owner_account_id=owner_account_id,
    )
    ext_attendees = list(target_external_attendees)
    for email in before_attendees:
        if email.lower() not in {e.lower() for e in ext_attendees}:
            ext_attendees.append(email)

    requires_second_confirm = len(ext_attendees) > 0
    ev_id_clean = event_id.strip() if event_id else None

    built, build_err = prov_spec.build_write_spec(
        action=action,
        calendar_id=calendar_id,
        event_id=ev_id_clean,
        summary=summary,
        description=description,
        start_time=eff_start,
        end_time=eff_end,
        tz_name=tz_name,
        all_day=eff_all_day,
        location=location,
        attendees=cleaned_attendees,
        reminders=reminders,
        use_default_reminders=use_default_reminders,
        before_attendees=before_attendees,
        target_external_attendees=target_external_attendees,
        requires_second_confirm=requires_second_confirm,
    )
    if build_err is not None or built is None:
        return None, build_err

    write_payload = built["write_payload"]
    card_fields = built["card_fields"]

    # Derive card display fields STRICTLY from the normalized write payload that will execute
    card_summary = card_fields["summary"]
    card_description = card_fields["description"]
    card_location = card_fields["location"]
    card_start = card_fields["start_time"]
    card_end = card_fields["end_time"]
    card_reminders = card_fields["reminders"]
    card_use_default_rem = card_fields["use_default_reminders"]
    card_attendees = card_fields["attendees"]
    attendees_set = bool(card_fields["attendees_set"])
    description_set = bool(card_fields["description_set"])
    location_set = bool(card_fields["location_set"])
    reminders_set = bool(card_fields["reminders_set"])

    target_attendees_clean = (
        [str(e).strip() for e in (card_attendees or []) if str(e).strip()]
        if attendees_set
        else []
    )
    if "attendees_added" in card_fields:
        attendees_added = list(card_fields["attendees_added"])
        attendees_removed = list(card_fields["attendees_removed"])
        attendees_cleared = bool(card_fields["attendees_cleared"])
    elif attendees_set:
        if action == "create_event":
            attendees_added = list(target_attendees_clean)
            attendees_removed = []
            attendees_cleared = False
        else:
            before_low = {e.lower() for e in before_attendees}
            target_low = {e.lower() for e in target_attendees_clean}
            attendees_added = [
                e for e in target_attendees_clean if e.lower() not in before_low
            ]
            attendees_removed = [
                e for e in before_attendees if e.lower() not in target_low
            ]
            attendees_cleared = len(target_attendees_clean) == 0
    else:
        attendees_added = []
        attendees_removed = []
        attendees_cleared = False

    if action == "delete_event" and existing_event is not None:
        card_summary = existing_event.get("summary") or ""
        ex_start, ex_start_all_day = _event_bound_value(existing_event, "start")
        ex_end, ex_end_all_day = _event_bound_value(existing_event, "end")
        card_start = ex_start
        card_end = ex_end
        if ex_start_all_day and ex_end_all_day:
            eff_all_day = True
        # Show what the event has; an empty location / description is simply absent.
        card_location = str(existing_event.get("location") or "") or None
        card_description = str(existing_event.get("description") or "") or None

    card_args: dict[str, Any] = {
        "provider": provider,
        "provider_label": _provider_display_name(provider),
        "account_email": account_email,
        "calendar_id": calendar_id,
        "action": action,
        "event_id": ev_id_clean,
        "summary": card_summary
        if card_summary is not None
        else (existing_event.get("summary") if existing_event else ""),
        "start_time": card_start,
        "end_time": card_end,
        "timezone": tz_name,
        "all_day": eff_all_day,
        "location": card_location,
        "location_set": location_set,
        "description": card_description,
        "description_set": description_set,
        "reminders": card_reminders,
        "use_default_reminders": card_use_default_rem,
        "reminders_set": reminders_set,
        "attendees": card_attendees,
        "attendees_set": attendees_set,
        "attendees_added": attendees_added,
        "attendees_removed": attendees_removed,
        "attendees_cleared": attendees_cleared,
        "before_attendees": before_attendees,
        "external_attendees": ext_attendees,
        "before": dict(existing_event) if isinstance(existing_event, Mapping) else None,
        "normalized_payload": dict(write_payload),
        "recurrence": list(existing_event.get("recurrence") or [])
        if isinstance(existing_event, Mapping)
        else [],
        "recurrence_scope": (
            "series"
            if isinstance(existing_event, Mapping) and existing_event.get("recurrence")
            else "instance"
            if isinstance(existing_event, Mapping) and existing_event.get("recurring_event_id")
            else None
        ),
    }

    return (
        {
            "write_payload": write_payload,
            "card_args": card_args,
            "attendees": cleaned_attendees if action == "create_event" else None,
            "external_attendees": ext_attendees,
            "requires_second_confirm": requires_second_confirm,
        },
        None,
    )


async def _notify_dm_for_web_approval(
    *,
    surface: PersonalSurfaceVerificationResult,
    summary_text: str,
) -> dict[str, Any]:
    """Build desensitized 1:1 DM notice metadata with web login deep link (§4.4 item 6)."""
    deep_link = build_private_thread_web_deep_link(surface.thread_id)
    return {
        "web_approval_url": deep_link,
        "dm_notice": (
            f"请前往网页端登录会话核对并确认日历操作（{summary_text}）：{deep_link}"
        ),
    }


def _build_elicitation_hitl_payload(
    *,
    approval_id: str,
    caller_user_id: str,
    tool_call_id: str,
    confirm_token: str,
    payload_sha: str,
    input_requests: Mapping[str, Any],
    mcp_tool_name: str,
    mcp_arguments: Mapping[str, Any],
    dm_meta: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "description": "Google 日历需要你在网页端完成确认表单。",
        "name": "dalton_calendar",
        "tool_call_id": tool_call_id,
        "approval_id": approval_id,
        "caller_user_id": caller_user_id,
        "provider": "google",
        "service": "calendar",
        "confirm_token": confirm_token,
        "payload_sha256": payload_sha,
        "risk_level": "elicitation",
        "input_requests": dict(input_requests),
        "args": {
            "provider": "google",
            "tool": mcp_tool_name,
            "arguments": dict(mcp_arguments),
        },
    }
    if dm_meta:
        payload.update(dm_meta)
    return payload


def _build_write_hitl_payload(
    *,
    approval_id: str,
    caller_user_id: str,
    provider: str,
    tool_call_id: str,
    confirm_token: str,
    payload_sha: str,
    risk_level: str,
    requires_second_confirm: bool,
    description: str,
    card_args: Mapping[str, Any],
    dm_meta: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "description": description,
        "name": "dalton_calendar",
        "tool_call_id": tool_call_id,
        "approval_id": approval_id,
        "caller_user_id": caller_user_id,
        "provider": provider,
        "service": "calendar",
        "confirm_token": confirm_token,
        "payload_sha256": payload_sha,
        "risk_level": risk_level,
        "requires_second_confirm": requires_second_confirm,
        "args": dict(card_args),
    }
    if dm_meta:
        payload.update(dm_meta)
    return payload


async def _call_google_mcp_with_elicitation(
    *,
    google_client: GoogleCalendarClientProtocol,
    caller_user_id: str,
    surface: PersonalSurfaceVerificationResult,
    token: FreshAccessToken,
    tool_name: str,
    arguments: Mapping[str, Any],
    required_scopes: Sequence[str],
    tool_call_id: str,
    config: RunnableConfig | None,
    stage_prefix: str,
    before_dispatch: Any = None,
    on_elicitation_pause: Any = None,
    before_resumed_call: Any = None,
    replay_resumed_elics: Any = None,
) -> tuple[dict[str, Any] | None, Command | None]:
    """Invoke Google Calendar MCP with durable multi-round ``input_required`` elicitation (§3.1, §5.2).

    Each elicitation round persists its own stage row keyed by ``f"{stage_prefix}:elic:{round_idx}"``
    in ``dalton_integration_action_approvals``. On LangGraph resume, completed rounds replay their
    ``hitl_confirm`` cursor without re-executing Google MCP, and pending rounds consume ONLY the
    original approval row and resume Google MCP with the persisted ``requestState``.
    """
    active_token = token
    request_state: str | None = None
    merged_responses: dict[str, dict[str, Any]] | None = None

    for round_idx in range(_MAX_ELICITATION_ROUNDS):
        stage_key = f"{stage_prefix}:elic:{round_idx}"
        existing: ActionApprovalRow | None = await db.get_action_approval_by_stage_key(
            caller_user_id,
            surface.thread_id,
            stage_key,
            decrypt_state=True,
        )

        if existing is not None and existing.elicitation_state:
            state = dict(existing.elicitation_state)
            input_reqs = dict(existing.input_requests_map or {})
            action_payload = _build_elicitation_hitl_payload(
                approval_id=existing.approval_id,
                caller_user_id=caller_user_id,
                tool_call_id=tool_call_id,
                confirm_token=str(state.get("confirm_token") or ""),
                payload_sha=existing.payload_sha256,
                input_requests=input_reqs,
                mcp_tool_name=str(state.get("mcp_tool_name") or tool_name),
                mcp_arguments=state.get("mcp_arguments") or arguments,
                dm_meta=state.get("dm_meta"),
            )
            approved, resume = hitl_confirm("dalton_google_mcp_elicitation", action_payload)

            # Already completed in a prior resume before a later round or interrupted before dispatch:
            # if no next elicitation round exists yet, we are about to dispatch the resumed call,
            # so ALWAYS run before_resumed_call (event version check) before continuing!
            if existing.status == "succeeded" and isinstance(
                state.get("submitted_responses"), Mapping
            ):
                request_state = str(state["request_state"])
                merged_responses = {
                    str(k): dict(v)
                    for k, v in state["submitted_responses"].items()
                    if isinstance(v, Mapping)
                }
                next_stage_key = f"{stage_prefix}:elic:{round_idx + 1}"
                next_existing = await db.get_action_approval_by_stage_key(
                    caller_user_id,
                    surface.thread_id,
                    next_stage_key,
                    decrypt_state=False,
                )
                if next_existing is None:
                    if before_resumed_call is not None:
                        recheck_err = await before_resumed_call(round_idx, active_token)
                        if recheck_err is not None:
                            return None, recheck_err
                elif replay_resumed_elics is not None:
                    await replay_resumed_elics(round_idx)
                continue

            err_cmd, next_state, next_merged, next_token = await _settle_elicitation_resume(
                approval_id=existing.approval_id,
                caller_user_id=caller_user_id,
                surface=surface,
                google_client=google_client,
                input_requests=input_reqs,
                saved_state=state,
                required_scopes=required_scopes,
                tool_call_id=tool_call_id,
                approved=approved,
                resume=resume,
            )
            if err_cmd is not None:
                return None, err_cmd
            assert next_state is not None and next_merged is not None and next_token is not None
            request_state = next_state
            merged_responses = next_merged
            active_token = next_token
            if before_resumed_call is not None:
                recheck_err = await before_resumed_call(round_idx, active_token)
                if recheck_err is not None:
                    return None, recheck_err
            continue

        # No persisted stage row for this round -> call Google MCP
        if before_dispatch is not None:
            abort_cmd = await before_dispatch()
            if abort_cmd is not None:
                return None, abort_cmd
        try:
            result = await google_client.call_mcp_tool(
                access_token=active_token.access_token,
                tool_name=tool_name,
                arguments=arguments,
                request_state=request_state,
                input_responses=merged_responses,
            )
            return result, None
        except GoogleMCPElicitationRequired as elic:
            if _is_unattended_automation_turn(config):
                return None, _error_command(
                    "automation_turn_confirmation_forbidden",
                    "后台自动任务无法进行交互表单确认，已中止本次 Google 日历操作。",
                    tool_call_id,
                )
            if on_elicitation_pause is not None:
                await on_elicitation_pause()
            approval_id = str(uuid4())
            payload_sha = canonical_payload_sha256(
                {
                    "tool_name": elic.mcp_tool_name,
                    "arguments": elic.mcp_arguments,
                    "input_requests": elic.input_requests,
                }
            )
            confirm_token = compute_elicitation_confirm_token(
                approval_id=approval_id,
                caller_user_id=caller_user_id,
                provider="google",
                service="calendar",
                provider_account_id=active_token.provider_account_id,
                auth_epoch=active_token.auth_epoch,
                payload_sha256=payload_sha,
            )
            expires_at = datetime.now(UTC) + timedelta(
                seconds=ELICITATION_APPROVAL_TTL_SECONDS
            )
            dm_meta = (
                await _notify_dm_for_web_approval(
                    surface=surface, summary_text="Google 日历安全确认"
                )
                if surface.is_dm_channel
                else None
            )
            saved_state: dict[str, Any] = {
                "mcp_endpoint": elic.mcp_endpoint,
                "mcp_tool_name": elic.mcp_tool_name,
                "mcp_arguments": dict(elic.mcp_arguments),
                "request_state": elic.request_state,
                "prior_responses": dict(merged_responses or {}),
                "confirm_token": confirm_token,
                "dm_meta": dm_meta,
            }
            await db.create_action_approval(
                approval_id=approval_id,
                caller_user_id=caller_user_id,
                thread_id=surface.thread_id,
                run_id=surface.response_id or None,
                action_type="dalton_google_mcp_elicitation",
                provider="google",
                service="calendar",
                provider_account_id=active_token.provider_account_id,
                auth_epoch=active_token.auth_epoch,
                token_generation=active_token.token_generation,
                payload_sha256=payload_sha,
                input_requests_map=elic.input_requests,
                elicitation_state=saved_state,
                idempotent_message_id=stage_key,
                expires_at=expires_at,
            )

            action_payload = _build_elicitation_hitl_payload(
                approval_id=approval_id,
                caller_user_id=caller_user_id,
                tool_call_id=tool_call_id,
                confirm_token=confirm_token,
                payload_sha=payload_sha,
                input_requests=elic.input_requests,
                mcp_tool_name=elic.mcp_tool_name,
                mcp_arguments=elic.mcp_arguments,
                dm_meta=dm_meta,
            )
            approved, resume = hitl_confirm("dalton_google_mcp_elicitation", action_payload)

            err_cmd, next_state, next_merged, next_token = await _settle_elicitation_resume(
                approval_id=approval_id,
                caller_user_id=caller_user_id,
                surface=surface,
                google_client=google_client,
                input_requests=elic.input_requests,
                saved_state=saved_state,
                required_scopes=required_scopes,
                tool_call_id=tool_call_id,
                approved=approved,
                resume=resume,
            )
            if err_cmd is not None:
                return None, err_cmd
            assert next_state is not None and next_merged is not None and next_token is not None
            request_state = next_state
            merged_responses = next_merged
            active_token = next_token
            if before_resumed_call is not None:
                recheck_err = await before_resumed_call(round_idx, active_token)
                if recheck_err is not None:
                    return None, recheck_err

    return None, _error_command(
        "elicitation_round_limit",
        "Google 日历连续确认次数超过上限，请稍后重试。",
        tool_call_id,
    )


async def _settle_elicitation_resume(
    *,
    approval_id: str,
    caller_user_id: str,
    surface: PersonalSurfaceVerificationResult,
    google_client: GoogleCalendarClientProtocol,
    input_requests: Mapping[str, Any],
    saved_state: Mapping[str, Any],
    required_scopes: Sequence[str],
    tool_call_id: str,
    approved: bool,
    resume: Mapping[str, Any],
) -> tuple[Command | None, str | None, dict[str, dict[str, Any]] | None, FreshAccessToken | None]:
    """Validate and atomically consume ONE original elicitation approval row."""
    if isinstance(resume, Mapping) and resume.get("scope_changed"):
        await db.mark_action_approval_status(
            approval_id, "expired", caller_user_id=caller_user_id
        )
        return (
            _error_command(
                "scope_changed",
                "确认期间对话私密状态或日历连接已发生变化，已作废本次确认，请重新发起。",
                tool_call_id,
            ),
            None,
            None,
            None,
        )

    decision = _extract_first_decision(resume)
    dec_type = str(decision.get("type") or "").strip().lower()
    provided_elic = decision.get("elicitation_responses")
    mcp_tool_name = str(saved_state.get("mcp_tool_name") or "")
    mcp_arguments = saved_state.get("mcp_arguments") or {}
    saved_request_state = str(saved_state.get("request_state") or "")

    if not approved or dec_type == "reject":
        await db.mark_action_approval_status(
            approval_id, "rejected", caller_user_id=caller_user_id
        )
        # Only a server-built decline goes back to Google; any answer content the
        # client attached to a rejection is ignored.
        cancel_responses = {k: {"action": "decline"} for k in input_requests}
        try:
            refreshed = await ensure_fresh_access_token(
                caller_user_id,
                "google",
                "calendar",
                min_remaining_seconds=600,
                required_scopes=required_scopes,
            )
            await google_client.call_mcp_tool(
                access_token=refreshed.access_token,
                tool_name=mcp_tool_name,
                arguments=mcp_arguments,
                request_state=saved_request_state,
                input_responses=cancel_responses,
            )
        except Exception:
            logger.debug(
                "[dalton_calendar] Google MCP decline cleanup notice failed (ignored)"
            )
        return (
            _error_command(
                "user_cancelled",
                "你已取消本次 Google 日历操作。",
                tool_call_id,
            ),
            None,
            None,
            None,
        )

    if not isinstance(provided_elic, Mapping):
        await db.mark_action_approval_status(
            approval_id, "rejected", caller_user_id=caller_user_id
        )
        return (
            _error_command(
                "invalid_elicitation_response",
                "缺少有效的表单确认响应，已取消本次操作。",
                tool_call_id,
            ),
            None,
            None,
            None,
        )

    ok, err, is_decline = validate_elicitation_responses(input_requests, provided_elic)
    if not ok:
        await db.mark_action_approval_status(
            approval_id, "rejected", caller_user_id=caller_user_id
        )
        return (
            _error_command(
                "invalid_elicitation_response",
                err or "表单确认响应无效。",
                tool_call_id,
            ),
            None,
            None,
            None,
        )

    if is_decline:
        await db.mark_action_approval_status(
            approval_id, "rejected", caller_user_id=caller_user_id
        )
        try:
            refreshed = await ensure_fresh_access_token(
                caller_user_id,
                "google",
                "calendar",
                min_remaining_seconds=600,
                required_scopes=required_scopes,
            )
            await google_client.call_mcp_tool(
                access_token=refreshed.access_token,
                tool_name=mcp_tool_name,
                arguments=mcp_arguments,
                request_state=saved_request_state,
                input_responses={k: {"action": "decline"} for k in input_requests},
            )
        except Exception:
            logger.debug(
                "[dalton_calendar] Google MCP cancel/decline cleanup failed (ignored)"
            )
        return (
            _error_command(
                "user_cancelled",
                "你已取消本次 Google 日历操作。",
                tool_call_id,
            ),
            None,
            None,
            None,
        )

    consumed = await db.consume_action_approval(
        approval_id, caller_user_id, decrypt_state=True
    )
    if consumed is None or not consumed.elicitation_state:
        return (
            _error_command(
                "approval_expired_or_consumed",
                "确认已过期或已使用，请重新发起。",
                tool_call_id,
            ),
            None,
            None,
            None,
        )

    if not await check_thread_surface_still_private(surface.thread_id, caller_user_id):
        await db.mark_action_approval_status(
            approval_id, "expired", caller_user_id=caller_user_id
        )
        return (
            _error_command(
                "scope_changed",
                "确认期间对话私密状态已变更，已中止本次操作。",
                tool_call_id,
            ),
            None,
            None,
            None,
        )

    active_token = await ensure_fresh_access_token(
        caller_user_id,
        "google",
        "calendar",
        min_remaining_seconds=600,
        required_scopes=required_scopes,
    )
    if (
        active_token.auth_epoch != consumed.auth_epoch
        or active_token.provider_account_id != consumed.provider_account_id
    ):
        await db.mark_action_approval_status(
            approval_id, "expired", caller_user_id=caller_user_id
        )
        return (
            _error_command(
                "scope_changed",
                "确认期间 Google 日历连接已更新，请重新发起操作。",
                tool_call_id,
            ),
            None,
            None,
            None,
        )

    state = dict(consumed.elicitation_state)
    next_request_state = str(state["request_state"])
    prior = state.get("prior_responses")
    next_responses: dict[str, dict[str, Any]] = (
        {str(k): dict(v) for k, v in prior.items() if isinstance(v, Mapping)}
        if isinstance(prior, Mapping)
        else {}
    )
    for k, v in provided_elic.items():
        next_responses[str(k)] = dict(v)

    updated_state = {**state, "submitted_responses": next_responses}
    await db.update_action_approval_state(
        approval_id,
        caller_user_id=caller_user_id,
        status="succeeded",
        elicitation_state=updated_state,
    )
    return None, next_request_state, next_responses, active_token


def _write_scope_missing_reason(provider: str) -> tuple[str, str, dict[str, Any]]:
    pname = _provider_display_name(provider)
    return (
        "calendar_write_scope_missing",
        f"你的{pname}目前是只读连接。请到「设置 → 外部集成」（{PERSONAL_INTEGRATIONS_SETTINGS_PATH}）"
        f"点击「允许新建 / 修改 / 删除日程」完成授权。",
        {"provider": provider, "settings_path": PERSONAL_INTEGRATIONS_SETTINGS_PATH},
    )


def _write_scope_missing_command(provider: str, tool_call_id: str) -> Command:
    # Nothing was written, so asking again after authorizing is safe here; partial-success
    # receipts reuse the reason without this retry hint.
    code, message, extra = _write_scope_missing_reason(provider)
    return _error_command(code, f"{message}完成授权后再说一次即可。", tool_call_id, **extra)


def _is_self_organized(
    event: Mapping[str, Any],
    owner_email: str | None,
    *,
    provider: str = "google",
    owner_account_id: str | None = None,
) -> bool:
    spec = _CALENDAR_PROVIDERS.get(provider)
    if spec is None:
        return False
    return spec.is_self_organized(
        event,
        owner_account_id=owner_account_id,
        owner_email=owner_email,
    )


def create_calendar_tools(
    *,
    google_client: GoogleCalendarClientProtocol | None = None,
    feishu_client: FeishuCalendarClientProtocol | None = None,
) -> list[BaseTool]:
    """Build the ``dalton_calendar`` direct tool for the main agent (§5.1)."""

    def _google_cli() -> GoogleCalendarClientProtocol:
        return google_client if google_client is not None else get_google_calendar_client()

    def _feishu_cli() -> FeishuCalendarClientProtocol:
        return feishu_client if feishu_client is not None else get_feishu_calendar_client()

    async def _attach_persisted_notice(thread_id: str, res: dict[str, Any]) -> dict[str, Any]:
        notice = await claim_first_touch_notice_if_needed(thread_id, service="calendar")
        if notice:
            res["first_touch_notice"] = notice
        return res

    @tool("dalton_calendar")
    async def dalton_calendar(
        action: CalendarActionArg,
        provider: CalendarProviderLiteral = "auto",
        calendar_id: str | None = None,
        event_id: str | None = None,
        time_min: str | None = None,
        time_max: str | None = None,
        timezone: str | None = None,
        query: str | None = None,
        limit: int = 50,
        duration_minutes: int = 30,
        summary: str | None = None,
        description: str | None = None,
        start_time: str | None = None,
        end_time: str | None = None,
        all_day: bool = False,
        location: str | None = None,
        attendees: list[str] | None = None,
        reminders: list[dict[str, Any]] | None = None,
        use_default_reminders: bool | None = None,
        config: RunnableConfig = None,  # type: ignore[assignment]
        tool_call_id: Annotated[str, InjectedToolCallId] = "",
    ) -> Command:
        """查看当前用户本人的个人日历（Google 日历与飞书日历），并在用户确认后新建、修改或删除日程。

        使用说明：
        - 适用场景：仅在当前用户本人的私人 Home 会话、一对一私聊，或仅本人可见的私密工作区中使用。首次在某个对话里访问个人日历时，系统会将私密提示保存为本轮会话事件并在界面展示与回放。
        - 平台选择（`provider`）：默认 `"auto"`。仅连接一个日历平台时自动选用；同时连接 Google 日历与飞书日历时，列出日历、列出日程和查询空闲会自动合并两边结果并标注来源；按事件编号查询或新建、修改、删除日程时，若用户已说明平台则直接传 `"google"` 或 `"feishu"`，未说明且同时连接两家时先向用户确认目标平台。
        - 查看动作（`action`）：
          - `"list_calendars"`：列出当前用户有权限查看的日历列表。
          - `"list_events"`：查询指定时间范围（`time_min` 至 `time_max`，ISO 8601 国际标准时间格式，如 `2026-12-01T00:00:00+08:00`）内的日程，可附带 `query` 关键词筛选和 `timezone`（IANA 互联网号码分配局时区名，如 `Asia/Shanghai`、`America/New_York`）。若返回 `truncated=true`，说明时间窗内日程超出翻页上限未列全，需明确告知用户并建议缩小时间范围或加上关键词。
          - `"get_event"`：按 `event_id` 读取单个日程详情。
          - `"check_availability"`：查询 `time_min` 至 `time_max` 之间的忙碌时段与长度不少于 `duration_minutes` 分钟的空闲时段。当返回的 `availability.status` 为 `"unknown"` 时，需明确告知用户当前无法确认空闲（存在需重新授权、读取失败或分页截断的日历），并将空的 `free` 数组说明为状态未知而非没有空档。
        - 写入动作（支持 Google 日历与飞书日历）：写入只在用户本人发起的对话中进行，自动任务一律拒绝。调用后界面会弹出确认卡，用户点击确认才会写入，点击取消则不做任何改动；Google 日历确认后可能再弹一次安全确认表单，请用户按表单完成。
          - `"create_event"`：新建日程，必填 `summary`（标题）、`start_time`、`end_time`（ISO 8601 格式；全天日程设 `all_day=true` 并只写日期），可选 `description`（描述）、`location`（地点）、`attendees`（参会人列表）、`reminders`（自定义提醒，如 `[{"method": "popup", "minutes": 10}]`，`popup` 为弹窗提醒、`email` 为邮件提醒）、`use_default_reminders`（Google 日历是否使用默认提醒）。有其他参会人时，确认后会向对方发送日程邀请。
          - `"update_event"`：按 `event_id` 修改日程，只传需要改的字段；只改开始或结束时间时，另一端沿用原日程（飞书日历修改日程时如需调整参会人，请在飞书客户端操作）。
          - `"delete_event"`：按 `event_id` 删除日程，只能删除用户本人是组织者的日程。
          - 返回 `error="write_result_unconfirmed"` 时，写入请求已发出但结果不明：转告用户先去日历核对是否已生效，不要自动重试或重复提交。
          - 返回 `error="calendar_write_scope_missing"` 时，说明这个连接目前是只读连接：把返回的 `message` 和设置页链接直接转告用户，用户在设置页点击「允许新建 / 修改 / 删除日程」完成授权后再说一次即可。
          - 返回 `error="calendar_write_app_permission_missing"` 或 `retryable=false` 时，按用户语言把返回的 `message` / `message_en` 直接转告用户，不要重试。
        """
        act = str(action or "").strip().lower()
        if act not in _READ_ACTIONS and act not in _WRITE_ACTIONS:
            return _error_command(
                "invalid_action",
                f"不支持的日历动作 '{action}'。",
                tool_call_id,
            )

        # Mutual exclusion: personal calendar is unavailable when LangSmith tracing is active.
        if is_langsmith_tracing_active():
            return _error_command(
                "langsmith_tracing_incompatible",
                "当前部署开启了调用追踪，个人日历不可用。",
                tool_call_id,
            )

        # Batch 1 entry gate: personal calendar is interactive-conversation only.
        if _is_unattended_automation_turn(config):
            return _error_command(
                "unattended_turn_unsupported",
                UNATTENDED_CALENDAR_REFUSAL_MESSAGE,
                tool_call_id,
            )

        enabled_providers = _enabled_calendar_providers()
        if not enabled_providers:
            return _error_command(
                "capability_disabled",
                "当前部署尚未开启个人日历功能，请联系管理员在部署设置中启用 Google 日历或飞书日历。",
                tool_call_id,
            )

        req_provider = str(provider or "auto").strip().lower()
        if req_provider not in ("auto", "google", "feishu"):
            return _error_command(
                "invalid_provider",
                "provider 仅支持 'auto'、'google' 或 'feishu'。",
                tool_call_id,
            )
        if req_provider != "auto" and req_provider not in enabled_providers:
            return _error_command(
                "provider_capability_disabled",
                f"当前部署尚未开启{_provider_display_name(req_provider)}功能。",
                tool_call_id,
            )

        surface_ctx = extract_surface_context(config)
        caller_user_id = surface_ctx["caller_user_id"]
        thread_id = surface_ctx["thread_id"]
        if not caller_user_id:
            return _error_command(
                "missing_identity",
                "无法识别当前用户身份，请在本人登录会话中使用个人日历。",
                tool_call_id,
            )

        if act in _WRITE_ACTIONS and thread_id and tool_call_id:
            write_stage_key = f"tc:{tool_call_id}:write"
            existing_write = await db.get_action_approval_by_stage_key(
                caller_user_id,
                thread_id,
                write_stage_key,
                decrypt_state=True,
            )
            if existing_write is not None and existing_write.elicitation_state:
                return await _resume_frozen_calendar_write(
                    existing_write=existing_write,
                    caller_user_id=caller_user_id,
                    thread_id=thread_id,
                    tool_call_id=tool_call_id,
                    config=config,
                    google_cli=_google_cli(),
                    feishu_cli=_feishu_cli(),
                    attach_notice=_attach_persisted_notice,
                )

        cfg = (config or {}).get("configurable") if isinstance(config, Mapping) else {}
        tz_name = str(
            timezone
            or (cfg.get("timezone") if isinstance(cfg, Mapping) else None)
            or get_deployment_timezone()
        ).strip()

        # Resolve user's calendar connections (metadata only; tokens fetched via ensure_fresh_access_token)
        all_conns = await db.list_user_connections(caller_user_id)
        cal_conns: dict[str, IntegrationRow] = {
            c.provider: c
            for c in all_conns
            if c.service == "calendar" and c.provider in enabled_providers
        }
        connected_rows: dict[str, IntegrationRow] = {
            p: c
            for p, c in cal_conns.items()
            if c.status in (IntegrationStatus.CONNECTED, IntegrationStatus.REFRESH_AMBIGUOUS)
        }
        reauth_rows: dict[str, IntegrationRow] = {
            p: c
            for p, c in cal_conns.items()
            if c.status == IntegrationStatus.NEEDS_REAUTH
        }

        target_providers: list[str]
        if req_provider == "auto":
            if not connected_rows:
                if reauth_rows:
                    names = "、".join(_provider_display_name(p) for p in sorted(reauth_rows))
                    return _error_command(
                        "needs_reauth",
                        f"你的{names}授权需要重新连接，请前往「设置 → 集成」（{PERSONAL_INTEGRATIONS_SETTINGS_PATH}）完成重新授权后再试。",
                        tool_call_id,
                        settings_path=PERSONAL_INTEGRATIONS_SETTINGS_PATH,
                        providers=sorted(reauth_rows),
                    )
                not_ready_cmd = _provider_not_ready_command(enabled_providers, tool_call_id)
                if not_ready_cmd is not None:
                    return not_ready_cmd
                summary_map = get_connector_providers_summary()
                ready_providers = [
                    p
                    for p in enabled_providers
                    if is_connector_service_ready(summary_map.get(p), "calendar")
                ] or enabled_providers
                avail_names = "或".join(_provider_display_name(p) for p in ready_providers)
                return _error_command(
                    "not_connected",
                    f"你尚未连接个人日历。前往「设置 → 集成」（{PERSONAL_INTEGRATIONS_SETTINGS_PATH}）连接{avail_names}后，即可在私密对话中查看日程和空闲时间。",
                    tool_call_id,
                    settings_path=PERSONAL_INTEGRATIONS_SETTINGS_PATH,
                    available_providers=ready_providers,
                )
            if len(connected_rows) == 1:
                target_providers = [next(iter(connected_rows.keys()))]
            elif act in ("list_calendars", "list_events", "check_availability"):
                target_providers = [p for p in ("google", "feishu") if p in connected_rows]
            else:
                return _tool_command(
                    {
                        "ok": False,
                        "needs_provider_choice": True,
                        "available_providers": sorted(connected_rows.keys()),
                        "message": (
                            "你同时连接了 Google 日历和飞书日历，请先确认要在哪个日历平台执行此操作"
                            "（google 或 feishu），再重新调用。"
                        ),
                    },
                    tool_call_id,
                )
        else:
            if req_provider not in connected_rows:
                if req_provider in reauth_rows:
                    return _error_command(
                        "needs_reauth",
                        f"你的{_provider_display_name(req_provider)}授权需要重新连接，请前往「设置 → 集成」（{PERSONAL_INTEGRATIONS_SETTINGS_PATH}）完成重新授权后再试。",
                        tool_call_id,
                        settings_path=PERSONAL_INTEGRATIONS_SETTINGS_PATH,
                        provider=req_provider,
                    )
                not_ready_cmd = _provider_not_ready_command([req_provider], tool_call_id)
                if not_ready_cmd is not None:
                    return not_ready_cmd
                return _error_command(
                    "not_connected",
                    f"你尚未连接{_provider_display_name(req_provider)}。前往「设置 → 集成」（{PERSONAL_INTEGRATIONS_SETTINGS_PATH}）完成连接后即可使用。",
                    tool_call_id,
                    settings_path=PERSONAL_INTEGRATIONS_SETTINGS_PATH,
                    provider=req_provider,
                )
            target_providers = [req_provider]

        # Validate action-specific arguments before touching DB/upstream
        if act in ("list_events", "check_availability"):
            if not time_min or not time_max:
                now_utc = datetime.now(UTC)
                time_min = time_min or now_utc.isoformat()
                time_max = time_max or (now_utc + timedelta(days=7)).isoformat()
        elif act in ("get_event", "update_event", "delete_event"):
            if not event_id or not event_id.strip():
                return _error_command(
                    "missing_event_id",
                    f"执行 {act} 需要提供 event_id。",
                    tool_call_id,
                )
        elif act == "create_event" and (
            not (summary or "").strip() or not start_time or not end_time
        ):
            return _error_command(
                "missing_event_fields",
                "新建日程需要提供 summary（标题）、start_time 和 end_time。",
                tool_call_id,
            )

        # STEP 1: Pre-check private surface WITHOUT recording touch yet (§4.4, Row 9)
        pre_surfaces: dict[str, PersonalSurfaceVerificationResult] = {}
        for p in target_providers:
            try:
                pre_surfaces[p] = await verify_personal_integration_surface(
                    config,
                    provider=p,
                    service="calendar",
                    record_touch_now=False,
                )
            except PersonalSurfaceDeniedError as exc:
                return _error_command(
                    exc.code,
                    exc.message,
                    tool_call_id,
                    retry_later=exc.is_purge_wait,
                )

        if act in _WRITE_ACTIONS:
            return await _calendar_write(
                act=act,
                target_providers=target_providers,
                connected_rows=connected_rows,
                pre_surfaces=pre_surfaces,
                caller_user_id=caller_user_id,
                thread_id=thread_id,
                tz_name=tz_name,
                calendar_id=calendar_id,
                event_id=event_id,
                summary=summary,
                description=description,
                start_time=start_time,
                end_time=end_time,
                all_day=all_day,
                location=location,
                attendees=attendees,
                reminders=reminders,
                use_default_reminders=use_default_reminders,
                config=config,
                tool_call_id=tool_call_id,
            )

        # ------------------------------------------------------------------
        # READ ACTIONS
        # Sequence per provider: token fetch -> atomic re-verify & record_touch
        # using actual token's (auth_epoch, provider_account_id) -> calendar API
        # ------------------------------------------------------------------
        if act == "list_calendars":
            calendars: list[dict[str, Any]] = []
            errors_by_provider: dict[str, str] = {}
            auth_err_cmd: Command | None = None
            for p in target_providers:
                try:
                    tok = await ensure_fresh_access_token(
                        caller_user_id,
                        p,
                        "calendar",
                        min_remaining_seconds=600,
                        required_scopes=_required_scopes_for(p, act),
                    )
                    await verify_personal_integration_surface(
                        config,
                        provider=p,
                        service="calendar",
                        auth_epoch=tok.auth_epoch,
                        provider_account_id=tok.provider_account_id,
                        expected_auth_epoch=tok.auth_epoch,
                        expected_provider_account_id=tok.provider_account_id,
                        record_touch_now=True,
                    )
                    if p == "google":
                        calendars.extend(
                            await _google_cli().list_calendars(access_token=tok.access_token)
                        )
                    else:
                        calendars.extend(
                            await _feishu_cli().list_calendars(access_token=tok.access_token)
                        )
                except PersonalSurfaceDeniedError as exc:
                    return _error_command(
                        exc.code,
                        exc.message,
                        tool_call_id,
                        retry_later=exc.is_purge_wait,
                    )
                except (
                    MissingRequiredScopesError,
                    IntegrationNeedsReauthError,
                    IntegrationNotConnectedError,
                ) as exc:
                    errors_by_provider[p] = str(exc)
                    if len(target_providers) == 1:
                        auth_err_cmd = _auth_error_command(
                            exc, provider=p, tool_call_id=tool_call_id
                        )
                except (
                    PersonalIntegrationError,
                    GoogleCalendarAPIError,
                    FeishuCalendarAPIError,
                ) as exc:
                    errors_by_provider[p] = str(exc)

            if auth_err_cmd is not None:
                return auth_err_cmd
            if not calendars and errors_by_provider:
                return _error_command(
                    "calendar_read_failed",
                    "读取日历列表失败：" + "；".join(errors_by_provider.values()),
                    tool_call_id,
                    errors=errors_by_provider,
                )
            return _tool_command(
                await _attach_persisted_notice(
                    thread_id,
                    {
                        "ok": True,
                        "action": "list_calendars",
                        "providers": target_providers,
                        "calendars": calendars,
                        "count": len(calendars),
                        **({"partial_errors": errors_by_provider} if errors_by_provider else {}),
                    },
                ),
                tool_call_id,
            )

        if act in ("list_events", "check_availability"):
            assert time_min is not None and time_max is not None
            merged_events: list[dict[str, Any]] = []
            errors_by_provider = {}
            incomplete_providers: dict[str, str] = {}
            truncated_providers: dict[str, str] = {}
            reauth_gap_providers: list[str] = []
            auth_err_cmd = None
            is_availability = act == "check_availability"

            # When querying with provider="auto", any connection in ``needs_reauth`` is
            # a real coverage gap: never report ``check_availability`` as complete/free.
            if req_provider == "auto" and reauth_rows:
                for rp in sorted(reauth_rows):
                    reauth_gap_providers.append(rp)
                    incomplete_providers[rp] = "needs_reauth"
                    errors_by_provider[rp] = (
                        f"{_provider_display_name(rp)}授权需要重新连接，请前往「设置 → 集成」"
                        f"（{PERSONAL_INTEGRATIONS_SETTINGS_PATH}）完成重新授权。"
                    )

            for p in target_providers:
                conn_row = connected_rows[p]
                cal_id = _default_calendar_id(conn_row, calendar_id)
                req_scopes = _required_scopes_for(p, act)
                try:
                    tok = await ensure_fresh_access_token(
                        caller_user_id,
                        p,
                        "calendar",
                        min_remaining_seconds=600,
                        required_scopes=req_scopes,
                    )
                    surf = await verify_personal_integration_surface(
                        config,
                        provider=p,
                        service="calendar",
                        auth_epoch=tok.auth_epoch,
                        provider_account_id=tok.provider_account_id,
                        expected_auth_epoch=tok.auth_epoch,
                        expected_provider_account_id=tok.provider_account_id,
                        record_touch_now=True,
                    )
                    if p == "google":
                        next_page_token: str | None = None
                        max_pages = _MAX_AVAILABILITY_PAGES
                        page_size = 250 if is_availability else max(1, min(int(limit), 250))
                        for page_idx in range(max_pages):
                            mcp_args = build_google_list_events_args(
                                calendar_id=cal_id,
                                time_min=time_min,
                                time_max=time_max,
                                tz_name=tz_name,
                                query=query if act == "list_events" else None,
                                limit=page_size,
                                page_token=next_page_token,
                            )
                            mcp_res, err_cmd = await _call_google_mcp_with_elicitation(
                                google_client=_google_cli(),
                                caller_user_id=caller_user_id,
                                surface=surf,
                                token=tok,
                                tool_name="list_events",
                                arguments=mcp_args,
                                required_scopes=req_scopes,
                                tool_call_id=tool_call_id,
                                config=config,
                                stage_prefix=f"tc:{tool_call_id}:read_p{page_idx}",
                            )
                            if err_cmd is not None:
                                return err_cmd
                            res_map = mcp_res or {}
                            raw_items = res_map.get("events") or res_map.get("items") or []
                            if isinstance(raw_items, list):
                                for item in raw_items:
                                    if isinstance(item, Mapping):
                                        merged_events.append(
                                            normalize_google_event(item, calendar_id=cal_id)
                                        )
                            next_tok_val = str(
                                res_map.get("nextPageToken")
                                or res_map.get("next_page_token")
                                or ""
                            ).strip()
                            if not next_tok_val:
                                next_page_token = None
                                break
                            next_page_token = next_tok_val
                        if next_page_token:
                            truncated_providers[p] = "pagination_truncated"
                            if is_availability:
                                incomplete_providers[p] = "pagination_truncated"
                    else:
                        f_page_token: str | None = None
                        f_truncated = False
                        f_page_size = 500 if is_availability else max(50, min(int(limit), 500))
                        for _page_idx in range(_MAX_AVAILABILITY_PAGES):
                            page_res = await _feishu_cli().list_events_page(
                                access_token=tok.access_token,
                                calendar_id=cal_id,
                                start_time=time_min,
                                end_time=time_max,
                                tz_name=tz_name,
                                page_size=f_page_size,
                                page_token=f_page_token,
                            )
                            items = list(page_res.get("items") or [])
                            if not is_availability and query and query.strip():
                                q_low = query.strip().lower()
                                items = [
                                    ev
                                    for ev in items
                                    if q_low in str(ev.get("summary") or "").lower()
                                    or q_low in str(ev.get("description") or "").lower()
                                ]
                            merged_events.extend(items)
                            has_more = bool(page_res.get("has_more"))
                            next_f_tok = str(page_res.get("page_token") or "").strip() or None
                            if not has_more:
                                f_truncated = False
                                break
                            if not next_f_tok:
                                f_truncated = True
                                break
                            f_page_token = next_f_tok
                            f_truncated = True
                        if f_truncated:
                            truncated_providers[p] = "pagination_truncated"
                            if is_availability:
                                incomplete_providers[p] = "pagination_truncated"
                except GraphInterrupt:
                    raise
                except PersonalSurfaceDeniedError as exc:
                    return _error_command(
                        exc.code,
                        exc.message,
                        tool_call_id,
                        retry_later=exc.is_purge_wait,
                    )
                except (
                    MissingRequiredScopesError,
                    IntegrationNeedsReauthError,
                    IntegrationNotConnectedError,
                ) as exc:
                    errors_by_provider[p] = str(exc)
                    incomplete_providers[p] = getattr(exc, "code", "auth_failed")
                    if len(target_providers) == 1 and not reauth_gap_providers:
                        auth_err_cmd = _auth_error_command(
                            exc, provider=p, tool_call_id=tool_call_id
                        )
                except (
                    PersonalIntegrationError,
                    GoogleCalendarAPIError,
                    FeishuCalendarAPIError,
                ) as exc:
                    errors_by_provider[p] = str(exc)
                    incomplete_providers[p] = "provider_error"

            if auth_err_cmd is not None:
                return auth_err_cmd
            if not merged_events and errors_by_provider and not reauth_gap_providers:
                return _error_command(
                    "calendar_read_failed",
                    "读取日程失败：" + "；".join(errors_by_provider.values()),
                    tool_call_id,
                    errors=errors_by_provider,
                )

            merged_events.sort(
                key=lambda ev: str(
                    (ev.get("start") or {}).get("dateTime")
                    or (ev.get("start") or {}).get("date")
                    or ""
                )
            )
            if is_availability:
                availability = compute_free_busy_slots(
                    merged_events,
                    time_min=time_min,
                    time_max=time_max,
                    tz_name=tz_name,
                    min_slot_minutes=duration_minutes,
                )
                if incomplete_providers or errors_by_provider:
                    reasons = dict(incomplete_providers)
                    for ep in errors_by_provider:
                        reasons.setdefault(ep, "provider_error")
                    availability["status"] = "unknown"
                    availability["coverage_complete"] = False
                    availability["free"] = []
                    availability["incomplete_providers"] = reasons
                    if reauth_gap_providers:
                        reauth_names = "、".join(
                            _provider_display_name(rp) for rp in reauth_gap_providers
                        )
                        availability["reauth_providers"] = reauth_gap_providers
                        availability["settings_path"] = PERSONAL_INTEGRATIONS_SETTINGS_PATH
                        availability["unknown_reason"] = (
                            f"{reauth_names}需要重新授权（请前往「设置 → 集成」完成重新授权），"
                            f"空闲时段覆盖不完整，无法确认空闲。"
                        )
                    else:
                        availability["unknown_reason"] = (
                            "部分日历平台读取失败或分页未覆盖完整时间窗，空闲时段状态未知，不能确认空闲。"
                        )
                else:
                    availability["status"] = "complete"
                    availability["coverage_complete"] = True
                return _tool_command(
                    await _attach_persisted_notice(
                        thread_id,
                        {
                            "ok": True,
                            "action": "check_availability",
                            "providers": target_providers,
                            "availability": availability,
                            "event_count": len(merged_events),
                            **(
                                {"partial_errors": errors_by_provider}
                                if errors_by_provider
                                else {}
                            ),
                        },
                    ),
                    tool_call_id,
                )
            return _tool_command(
                await _attach_persisted_notice(
                    thread_id,
                    {
                        "ok": True,
                        "action": "list_events",
                        "providers": target_providers,
                        "timezone": tz_name,
                        "events": merged_events,
                        "count": len(merged_events),
                        "truncated": bool(truncated_providers),
                        **(
                            {
                                "truncated_providers": truncated_providers,
                                "truncation_notice": (
                                    "时间窗内日程超出翻页上限，当前结果未列全；"
                                    "请缩小时间范围或补充关键词后重试。"
                                ),
                            }
                            if truncated_providers
                            else {}
                        ),
                        **({"partial_errors": errors_by_provider} if errors_by_provider else {}),
                    },
                ),
                tool_call_id,
            )

        if act == "get_event":
            p = target_providers[0]
            conn_row = connected_rows[p]
            cal_id = _default_calendar_id(conn_row, calendar_id)
            req_scopes = _required_scopes_for(p, act)
            assert event_id is not None
            try:
                tok = await ensure_fresh_access_token(
                    caller_user_id,
                    p,
                    "calendar",
                    min_remaining_seconds=600,
                    required_scopes=req_scopes,
                )
                surf = await verify_personal_integration_surface(
                    config,
                    provider=p,
                    service="calendar",
                    auth_epoch=tok.auth_epoch,
                    provider_account_id=tok.provider_account_id,
                    expected_auth_epoch=tok.auth_epoch,
                    expected_provider_account_id=tok.provider_account_id,
                    record_touch_now=True,
                )
                if p == "google":
                    mcp_res, err_cmd = await _call_google_mcp_with_elicitation(
                        google_client=_google_cli(),
                        caller_user_id=caller_user_id,
                        surface=surf,
                        token=tok,
                        tool_name="get_event",
                        arguments={"calendarId": cal_id, "eventId": event_id.strip()},
                        required_scopes=req_scopes,
                        tool_call_id=tool_call_id,
                        config=config,
                        stage_prefix=f"tc:{tool_call_id}:get",
                    )
                    if err_cmd is not None:
                        return err_cmd
                    raw_ev = (mcp_res or {}).get("event") or mcp_res or {}
                    ev = normalize_google_event(raw_ev, calendar_id=cal_id)
                else:
                    ev = await _feishu_cli().get_event(
                        access_token=tok.access_token,
                        calendar_id=cal_id,
                        event_id=event_id.strip(),
                        tz_name=tz_name,
                    )
                return _tool_command(
                    await _attach_persisted_notice(
                        thread_id, {"ok": True, "action": "get_event", "event": ev}
                    ),
                    tool_call_id,
                )
            except GraphInterrupt:
                raise
            except PersonalSurfaceDeniedError as exc:
                return _error_command(
                    exc.code,
                    exc.message,
                    tool_call_id,
                    retry_later=exc.is_purge_wait,
                )
            except (
                MissingRequiredScopesError,
                IntegrationNeedsReauthError,
                IntegrationNotConnectedError,
            ) as exc:
                return _auth_error_command(exc, provider=p, tool_call_id=tool_call_id)
            except (
                PersonalIntegrationError,
                GoogleCalendarAPIError,
                FeishuCalendarAPIError,
            ) as exc:
                return _error_command(
                    "calendar_read_failed",
                    str(exc),
                    tool_call_id,
                )

        return _error_command(
            "invalid_action",
            f"不支持的日历动作 '{action}'。",
            tool_call_id,
        )

    async def _calendar_write(
        *,
        act: str,
        target_providers: list[str],
        connected_rows: dict[str, IntegrationRow],
        pre_surfaces: dict[str, PersonalSurfaceVerificationResult],
        caller_user_id: str,
        thread_id: str,
        tz_name: str,
        calendar_id: str | None,
        event_id: str | None,
        summary: str | None,
        description: str | None,
        start_time: str | None,
        end_time: str | None,
        all_day: bool,
        location: str | None,
        attendees: list[str] | None,
        reminders: list[dict[str, Any]] | None,
        use_default_reminders: bool | None,
        config: RunnableConfig,
        tool_call_id: str,
    ) -> Command:
        if _is_unattended_automation_turn(config):
            return _error_command(
                "automation_turn_confirmation_forbidden",
                "后台自动任务无法弹出人工确认卡片，请在本人私密对话中操作个人日历写入。",
                tool_call_id,
            )

        p = target_providers[0]
        prov_spec = _CALENDAR_PROVIDERS[p]
        conn_row = connected_rows[p]
        surf = pre_surfaces[p]
        cal_id = _default_calendar_id(conn_row, calendar_id)
        req_scopes = _required_scopes_for(p, act)

        if not is_calendar_write_authorized(conn_row):
            return _write_scope_missing_command(p, tool_call_id)

        # Early reject unsupported provider fields BEFORE acquiring tokens or pre-reading
        field_err = prov_spec.validate_write_fields(
            action=act,
            attendees=attendees,
            reminders=reminders,
            use_default_reminders=use_default_reminders,
        )
        if field_err is not None:
            return _error_command(field_err[0], field_err[1], tool_call_id)

        try:
            tok = await ensure_fresh_access_token(
                caller_user_id,
                p,
                "calendar",
                min_remaining_seconds=600,
                required_scopes=req_scopes,
            )
        except MissingRequiredScopesError:
            return _write_scope_missing_command(p, tool_call_id)
        except (
            IntegrationNeedsReauthError,
            IntegrationNotConnectedError,
            PersonalIntegrationError,
        ) as exc:
            return _auth_error_command(exc, provider=p, tool_call_id=tool_call_id)

        # Re-check write scopes against the freshly refreshed token BEFORE showing any card.
        if not is_calendar_write_authorized(conn_row, granted_scopes=tok.granted_scopes):
            return _write_scope_missing_command(p, tool_call_id)

        if act == "create_event":
            # The card carries personal calendar content: re-verify the private surface
            # and mark the thread as holding personal data before it is published, as the
            # read path does (update/delete do this in the pre-read below).
            try:
                surf = await verify_personal_integration_surface(
                    config,
                    provider=p,
                    service="calendar",
                    auth_epoch=tok.auth_epoch,
                    provider_account_id=tok.provider_account_id,
                    expected_auth_epoch=tok.auth_epoch,
                    expected_provider_account_id=tok.provider_account_id,
                    record_touch_now=True,
                )
            except PersonalSurfaceDeniedError as exc:
                return _error_command(
                    exc.code,
                    exc.message,
                    tool_call_id,
                    retry_later=exc.is_purge_wait,
                )

        # Pre-read existing event on update/delete for diff, version marker & attendee detection (§5.2)
        existing_event: dict[str, Any] | None = None
        pre_read_marker: str | None = None
        if act in ("update_event", "delete_event"):
            assert event_id is not None
            try:
                # Atomically re-verify private surface + actual token generation & record touch before reading existing event
                surf = await verify_personal_integration_surface(
                    config,
                    provider=p,
                    service="calendar",
                    auth_epoch=tok.auth_epoch,
                    provider_account_id=tok.provider_account_id,
                    expected_auth_epoch=tok.auth_epoch,
                    expected_provider_account_id=tok.provider_account_id,
                    record_touch_now=True,
                )
                provider_cli = _select_provider_client(
                    p, google_cli=_google_cli(), feishu_cli=_feishu_cli()
                )
                if prov_spec.fetch_event_with_elicitation is not None:
                    async def _call_preread_tool(
                        *,
                        client: Any,
                        tool_name: str,
                        arguments: Mapping[str, Any],
                    ) -> tuple[dict[str, Any] | None, Command | None]:
                        return await _call_google_mcp_with_elicitation(
                            google_client=client,
                            caller_user_id=caller_user_id,
                            surface=surf,
                            token=tok,
                            tool_name=tool_name,
                            arguments=arguments,
                            required_scopes=_required_scopes_for(p, tool_name),
                            tool_call_id=tool_call_id,
                            config=config,
                            stage_prefix=f"tc:{tool_call_id}:preread",
                        )

                    existing_event, err_cmd = await prov_spec.fetch_event_with_elicitation(
                        provider_cli,
                        call_tool=_call_preread_tool,
                        calendar_id=cal_id,
                        event_id=event_id.strip(),
                    )
                    if err_cmd is not None:
                        return err_cmd
                    assert existing_event is not None
                else:
                    existing_event = await prov_spec.fetch_event(
                        provider_cli,
                        access_token=tok.access_token,
                        calendar_id=cal_id,
                        event_id=event_id.strip(),
                        tz_name=tz_name,
                    )
                if existing_event.get("attendees_truncated"):
                    return _error_command(
                        "too_many_attendees",
                        "该日程参会人过多，暂不支持在对话中修改或删除，请前往日历客户端操作。",
                        tool_call_id,
                    )
                pre_read_marker = prov_spec.event_version_marker(existing_event)
                if not _is_self_organized(
                    existing_event,
                    conn_row.provider_email,
                    provider=p,
                    owner_account_id=conn_row.provider_account_id,
                ):
                    op_label = "删除" if act == "delete_event" else "修改"
                    return _error_command(
                        "not_event_organizer",
                        f"这个日程不是由你本人组织（或无法确认组织者），目前仅支持{op_label}你本人组织的日程。",
                        tool_call_id,
                    )
            except GraphInterrupt:
                raise
            except PersonalSurfaceDeniedError as exc:
                return _error_command(
                    exc.code,
                    exc.message,
                    tool_call_id,
                    retry_later=exc.is_purge_wait,
                )
            except (GoogleCalendarAPIError, FeishuCalendarAPIError) as exc:
                return _error_command(
                    "event_pre_read_failed",
                    f"读取待操作日程失败：{exc}",
                    tool_call_id,
                )

        approval_id = str(uuid4())
        idempotency_key = f"dalton-cal:{approval_id}"

        # Build ONE canonical normalized write spec used for BOTH confirmation card & execution (Row 6)
        spec, norm_err = _normalize_calendar_write_request(
            provider=p,
            action=act,
            calendar_id=cal_id,
            event_id=event_id,
            summary=summary,
            description=description,
            start_time=start_time,
            end_time=end_time,
            tz_name=tz_name,
            all_day=all_day,
            location=location,
            attendees=attendees,
            reminders=reminders,
            use_default_reminders=use_default_reminders,
            existing_event=existing_event,
            owner_email=conn_row.provider_email,
            account_email=conn_row.provider_email,
            idempotency_key=idempotency_key if act == "create_event" else None,
            owner_account_id=conn_row.provider_account_id,
        )
        if norm_err is not None or spec is None:
            code, msg = norm_err or ("invalid_payload", "日程写入参数无效。")
            return _error_command(code, msg, tool_call_id)

        write_payload = spec["write_payload"]
        card_args = spec["card_args"]
        frozen_attendees = spec["attendees"]
        ext_attendees = spec["external_attendees"]
        requires_second_confirm = bool(spec["requires_second_confirm"])
        risk_level = "L2" if requires_second_confirm else "L1"
        ttl_seconds = (
            L2_APPROVAL_TTL_SECONDS if requires_second_confirm else L1_APPROVAL_TTL_SECONDS
        )

        action_type = f"dalton_calendar_{act}"
        event_id_clean = event_id.strip() if event_id else None
        payload_sha = canonical_payload_sha256(
            {
                "provider": p,
                "calendar_id": cal_id,
                "action": act,
                "event_id": event_id_clean or "",
                "payload": write_payload,
                "attendees": ext_attendees,
            }
        )
        confirm_token = compute_calendar_confirm_token(
            approval_id=approval_id,
            caller_user_id=caller_user_id,
            provider=p,
            provider_account_id=tok.provider_account_id,
            auth_epoch=tok.auth_epoch,
            calendar_id=cal_id,
            action=act,
            event_id=event_id_clean,
            pre_read_updated_marker=pre_read_marker,
            normalized_payload=write_payload,
        )
        expires_at = datetime.now(UTC) + timedelta(seconds=ttl_seconds)

        desc_action = {
            "create_event": "新建日程",
            "update_event": "修改日程",
            "delete_event": "删除日程",
        }[act]
        desc_text = f"确认在{_provider_display_name(p)}中{desc_action}" + (
            "（含其他参会人，将发送会议通知）" if requires_second_confirm else ""
        )
        dm_meta = (
            await _notify_dm_for_web_approval(
                surface=surf,
                summary_text=f"{_provider_display_name(p)} {act}",
            )
            if surf.is_dm_channel
            else None
        )

        frozen_state: dict[str, Any] = {
            "kind": "calendar_write",
            "write_phase": "pending_approval",
            "idempotency_key": idempotency_key,
            "provider": p,
            "calendar_id": cal_id,
            "action": act,
            "event_id": event_id_clean,
            "tz_name": tz_name,
            "write_payload": write_payload,
            "attendees": frozen_attendees,
            "external_attendees": ext_attendees,
            "requires_second_confirm": requires_second_confirm,
            "risk_level": risk_level,
            "pre_read_updated_marker": pre_read_marker,
            "owner_email": conn_row.provider_email,
            "card_args": card_args,
            "confirm_token": confirm_token,
            "description": desc_text,
            "dm_meta": dm_meta,
            "is_dm_channel": surf.is_dm_channel,
        }
        write_stage_key = f"tc:{tool_call_id}:write" if tool_call_id else None
        created_row = await db.create_action_approval(
            approval_id=approval_id,
            caller_user_id=caller_user_id,
            thread_id=surf.thread_id,
            run_id=surf.response_id or None,
            action_type=action_type,
            provider=p,
            service="calendar",
            provider_account_id=tok.provider_account_id,
            auth_epoch=tok.auth_epoch,
            token_generation=tok.token_generation,
            payload_sha256=payload_sha,
            elicitation_state=frozen_state,
            idempotent_message_id=write_stage_key,
            expires_at=expires_at,
        )

        action_payload = _build_write_hitl_payload(
            approval_id=approval_id,
            caller_user_id=caller_user_id,
            provider=p,
            tool_call_id=tool_call_id,
            confirm_token=confirm_token,
            payload_sha=payload_sha,
            risk_level=risk_level,
            requires_second_confirm=requires_second_confirm,
            description=desc_text,
            card_args=card_args,
            dm_meta=dm_meta,
        )
        approved, resume = hitl_confirm(action_type, action_payload)

        return await _execute_confirmed_calendar_write(
            approval_row=created_row,
            frozen_state=frozen_state,
            caller_user_id=caller_user_id,
            thread_id=surf.thread_id,
            tool_call_id=tool_call_id,
            config=config,
            approved=approved,
            resume=resume,
            write_phase="pending_approval",
            google_cli=_google_cli(),
            feishu_cli=_feishu_cli(),
            attach_notice=_attach_persisted_notice,
        )

    return [dalton_calendar]


def _normalize_iso_day_window(
    start_val: str | None,
    end_val: str | None,
) -> tuple[str, str]:
    """Return a slightly widened ISO window around ``[start_val, end_val]`` for remote reconciliation."""
    now = datetime.now(UTC)
    parsed_start: datetime | None = None
    parsed_end: datetime | None = None
    for raw, is_end in ((start_val, False), (end_val, True)):
        if not raw:
            continue
        s = str(raw).strip()
        try:
            if len(s) == 10 and s[4] == "-" and s[7] == "-":
                dt = datetime.fromisoformat(f"{s}T00:00:00+00:00")
            else:
                dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=UTC)
            if is_end:
                parsed_end = dt
            else:
                parsed_start = dt
        except ValueError:
            continue
    lo = (parsed_start or now) - timedelta(days=1)
    hi = (parsed_end or (parsed_start or now) + timedelta(hours=2)) + timedelta(days=1)
    if hi <= lo:
        hi = lo + timedelta(days=2)
    return lo.isoformat(), hi.isoformat()


def _event_matches_idempotency_key(
    ev: Mapping[str, Any],
    *,
    idempotency_key: str,
) -> bool:
    """Match a remote created event STRICTLY by platform unique identifier (never fuzzy title/time)."""
    key = str(idempotency_key or "").strip()
    if not key:
        return False
    ev_idem = str(ev.get("idempotency_key") or "").strip()
    if ev_idem and ev_idem == key:
        return True
    ext = ev.get("extendedProperties")
    if isinstance(ext, Mapping):
        priv = ext.get("private")
        if isinstance(priv, Mapping):
            if str(priv.get("dalton_idempotency_key") or "").strip() == key:
                return True
    return False


def _parse_comparable_epoch(value: str | None, *, tz_name: str) -> int | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    if raw.isdigit():
        return int(raw)
    try:
        tz = ZoneInfo(tz_name or "UTC")
    except Exception:
        tz = UTC
    norm = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        dt = datetime.fromisoformat(norm)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return int(dt.timestamp())


def _remote_bound_matches(
    remote_ev: Mapping[str, Any],
    field: str,
    *,
    expected_str: str,
    tz_name: str,
    all_day: bool,
) -> bool:
    rem_val, rem_all_day = _event_bound_value(remote_ev, field)
    if rem_val is None:
        # Handle raw Feishu timestamp fallback
        bound = remote_ev.get(field)
        if isinstance(bound, Mapping) and bound.get("timestamp") is not None:
            rem_val = str(bound["timestamp"])
        else:
            return False
    if all_day:
        return rem_all_day and str(rem_val)[:10] == str(expected_str)[:10]
    if rem_all_day:
        return False
    rem_ts = _parse_comparable_epoch(rem_val, tz_name=tz_name)
    exp_ts = _parse_comparable_epoch(expected_str, tz_name=tz_name)
    return rem_ts is not None and exp_ts is not None and rem_ts == exp_ts


def _remote_event_matches_approved_update(
    remote_ev: Mapping[str, Any],
    *,
    provider: str,
    write_payload: Mapping[str, Any],
    tz_name: str,
) -> bool:
    """Confirm an unconfirmed update_event ONLY when EVERY approved field matches ``remote_ev``."""
    checked = 0

    if "summary" in write_payload:
        checked += 1
        if str(remote_ev.get("summary") or "").strip() != str(write_payload["summary"] or "").strip():
            return False

    if "description" in write_payload:
        checked += 1
        if str(remote_ev.get("description") or "") != str(write_payload["description"] or ""):
            return False

    prov_spec = _CALENDAR_PROVIDERS[provider]
    extra_checked, extra_ok = prov_spec.matches_approved_update(
        remote_ev,
        write_payload=write_payload,
        tz_name=tz_name,
        bound_matcher=_remote_bound_matches,
    )
    if not extra_ok:
        return False
    checked += extra_checked

    return checked > 0


async def _reconcile_unconfirmed_calendar_write(
    *,
    provider: str,
    action: str,
    calendar_id: str,
    event_id: str | None,
    tz_name: str,
    write_payload: Mapping[str, Any],
    card_args: Mapping[str, Any],
    pre_read_marker: str | None,
    idempotency_key: str,
    approval_id: str,
    caller_user_id: str,
    thread_id: str,
    tool_call_id: str,
    fresh_tok: FreshAccessToken,
    frozen_state: Mapping[str, Any],
    google_cli: GoogleCalendarClientProtocol,
    feishu_cli: FeishuCalendarClientProtocol,
    attach_notice: Any,
) -> Command:
    """Query remote calendar state for a ``write_dispatched_unconfirmed`` approval without re-writing."""
    prov_spec = _CALENDAR_PROVIDERS[provider]
    provider_cli = _select_provider_client(
        provider, google_cli=google_cli, feishu_cli=feishu_cli
    )
    try:
        if action == "create_event":
            remote_res_saved = frozen_state.get("remote_result")
            known_event_id = str(
                frozen_state.get("created_event_id")
                or (
                    remote_res_saved.get("event_id")
                    if isinstance(remote_res_saved, Mapping)
                    else ""
                )
                or ""
            ).strip()
            matched: dict[str, Any] | None = None
            if known_event_id:
                try:
                    matched = await prov_spec.fetch_event(
                        provider_cli,
                        access_token=fresh_tok.access_token,
                        calendar_id=calendar_id,
                        event_id=known_event_id,
                        tz_name=tz_name,
                    )
                except (
                    GoogleCalendarAPIError,
                    FeishuCalendarAPIError,
                    GoogleMCPElicitationRequired,
                ) as exc:
                    return _error_command(
                        "write_result_unconfirmed",
                        f"日程已创建（事件 ID：{known_event_id}），但核对参会人失败（{exc}）；"
                        "请先前往你的日历核对该日程的参会人，不要重复新建日程。",
                        tool_call_id,
                        partial_success=True,
                        status="event_created_attendees_unconfirmed",
                        event_id=known_event_id,
                        check_calendar=True,
                        approval_id=approval_id,
                        idempotency_key=idempotency_key,
                    )
            else:
                start_hint, end_hint = prov_spec.reconcile_window_hints(
                    card_args, write_payload
                )
                summary_hint = str(card_args.get("summary") or write_payload.get("summary") or "")
                win_min, win_max = _normalize_iso_day_window(start_hint, end_hint)
                remote_events = await prov_spec.list_events_for_reconcile(
                    provider_cli,
                    access_token=fresh_tok.access_token,
                    calendar_id=calendar_id,
                    time_min=win_min,
                    time_max=win_max,
                    tz_name=tz_name,
                    summary_hint=summary_hint or None,
                )
                matched = next(
                    (
                        ev
                        for ev in remote_events
                        if _event_matches_idempotency_key(
                            ev,
                            idempotency_key=idempotency_key,
                        )
                    ),
                    None,
                )
            if matched is not None:
                owner_email_rec = (
                    frozen_state.get("owner_email")
                    if frozen_state.get("owner_email") is not None
                    else card_args.get("account_email")
                )
                expected_attendees = _extract_external_attendees(
                    frozen_state.get("attendees"),
                    owner_email=owner_email_rec,
                    owner_account_id=fresh_tok.provider_account_id,
                )
                if expected_attendees:
                    ev_for_check = matched
                    if (
                        not known_event_id
                        and not ev_for_check.get("attendees")
                        and ev_for_check.get("event_id")
                    ):
                        try:
                            ev_for_check = await prov_spec.fetch_event(
                                provider_cli,
                                access_token=fresh_tok.access_token,
                                calendar_id=calendar_id,
                                event_id=str(ev_for_check["event_id"]),
                                tz_name=tz_name,
                            )
                        except (
                            GoogleCalendarAPIError,
                            FeishuCalendarAPIError,
                            GoogleMCPElicitationRequired,
                        ):
                            ev_for_check = matched
                    present_tokens: set[str] = set()
                    for att in ev_for_check.get("attendees") or []:
                        if isinstance(att, Mapping):
                            for k in ("email", "account_id"):
                                val = str(att.get(k) or "").strip().lower()
                                if val:
                                    present_tokens.add(val)
                        elif isinstance(att, str) and att.strip():
                            present_tokens.add(att.strip().lower())
                    if not all(a.lower() in present_tokens for a in expected_attendees):
                        created_id = str(matched.get("event_id") or known_event_id)
                        return _error_command(
                            "write_result_unconfirmed",
                            f"日程已创建（事件 ID：{created_id}），但未能核实全部参会人是否已加上；"
                            "请先前往你的日历核对该日程的参会人，不要重复新建日程。",
                            tool_call_id,
                            partial_success=True,
                            status="event_created_attendees_unconfirmed",
                            event_id=created_id,
                            event=ev_for_check,
                            check_calendar=True,
                            approval_id=approval_id,
                            idempotency_key=idempotency_key,
                        )
                result_payload = {
                    "ok": True,
                    "action": "create_event",
                    "provider": provider,
                    "event": matched,
                    "reconciled": True,
                    "idempotency_key": idempotency_key,
                }
                await db.update_action_approval_state(
                    approval_id,
                    caller_user_id=caller_user_id,
                    status="succeeded",
                    elicitation_state={
                        **dict(frozen_state),
                        "write_phase": "succeeded",
                        "remote_result": result_payload,
                    },
                )
                return _tool_command(
                    await attach_notice(thread_id, result_payload),
                    tool_call_id,
                )
            return _error_command(
                "write_result_unconfirmed",
                "新建日程请求已发出但未能核实是否生效，为避免重复创建未自动重发；请前往你的日历中确认后再决定是否重试。",
                tool_call_id,
                status="unconfirmed",
                check_calendar=True,
                approval_id=approval_id,
                idempotency_key=idempotency_key,
            )

        if action == "update_event" and event_id:
            remote_ev = await prov_spec.fetch_event(
                provider_cli,
                access_token=fresh_tok.access_token,
                calendar_id=calendar_id,
                event_id=str(event_id),
                tz_name=tz_name,
            )
            if _remote_event_matches_approved_update(
                remote_ev,
                provider=provider,
                write_payload=write_payload,
                tz_name=tz_name,
            ):
                result_payload = {
                    "ok": True,
                    "action": "update_event",
                    "provider": provider,
                    "event": remote_ev,
                    "reconciled": True,
                    "idempotency_key": idempotency_key,
                }
                await db.update_action_approval_state(
                    approval_id,
                    caller_user_id=caller_user_id,
                    status="succeeded",
                    elicitation_state={
                        **dict(frozen_state),
                        "write_phase": "succeeded",
                        "remote_result": result_payload,
                    },
                )
                return _tool_command(
                    await attach_notice(thread_id, result_payload),
                    tool_call_id,
                )
            return _error_command(
                "write_result_unconfirmed",
                "修改日程请求已发出但未能核实全部变更是否生效，为避免重复写入未自动重发；请前往你的日历中确认后再决定是否重试。",
                tool_call_id,
                status="unconfirmed",
                check_calendar=True,
                approval_id=approval_id,
                idempotency_key=idempotency_key,
            )

        if action == "delete_event" and event_id:
            deleted_confirmed = False
            try:
                remote_ev = await prov_spec.fetch_event(
                    provider_cli,
                    access_token=fresh_tok.access_token,
                    calendar_id=calendar_id,
                    event_id=str(event_id),
                    tz_name=tz_name,
                )
                if str(remote_ev.get("status") or "").strip().lower() == "cancelled":
                    deleted_confirmed = True
            except (GoogleCalendarAPIError, FeishuCalendarAPIError) as exc:
                if getattr(exc, "status_code", None) in (404, 410):
                    deleted_confirmed = True
                else:
                    raise
            if deleted_confirmed:
                result_payload = {
                    "ok": True,
                    "action": "delete_event",
                    "provider": provider,
                    "calendar_id": calendar_id,
                    "event_id": event_id,
                    "deleted": True,
                    "reconciled": True,
                    "idempotency_key": idempotency_key,
                }
                await db.update_action_approval_state(
                    approval_id,
                    caller_user_id=caller_user_id,
                    status="succeeded",
                    elicitation_state={
                        **dict(frozen_state),
                        "write_phase": "succeeded",
                        "remote_result": result_payload,
                    },
                )
                return _tool_command(
                    await attach_notice(thread_id, result_payload),
                    tool_call_id,
                )
            return _error_command(
                "write_result_unconfirmed",
                "上次删除日程请求已发出但结果未确认，为避免重复操作未自动重发；请前往你的日历中确认后再决定是否重试。",
                tool_call_id,
                status="unconfirmed",
                check_calendar=True,
                approval_id=approval_id,
                idempotency_key=idempotency_key,
            )
    except (GoogleCalendarAPIError, FeishuCalendarAPIError, GoogleMCPElicitationRequired) as exc:
        return _error_command(
            "write_result_unconfirmed",
            f"上次日程写入结果未确认，远端核实失败（{exc}）；为避免重复写入未自动重发，请前往你的日历中确认后再试。",
            tool_call_id,
            status="unconfirmed",
            check_calendar=True,
            approval_id=approval_id,
            idempotency_key=idempotency_key,
        )

    return _error_command(
        "write_result_unconfirmed",
        "上次日程写入请求结果未确认，为避免重复写入已中止；请前往你的日历中确认后再试。",
        tool_call_id,
        status="unconfirmed",
        check_calendar=True,
        approval_id=approval_id,
        idempotency_key=idempotency_key,
    )


async def _resume_frozen_calendar_write(
    *,
    existing_write: ActionApprovalRow,
    caller_user_id: str,
    thread_id: str,
    tool_call_id: str,
    config: RunnableConfig | None,
    google_cli: GoogleCalendarClientProtocol,
    feishu_cli: FeishuCalendarClientProtocol,
    attach_notice: Any,
) -> Command:
    """Resume an interrupted write approval without creating a new approval ID or re-pre-reading."""
    # Replay any completed pre-read elicitation interrupts so LangGraph's interrupt cursor stays aligned
    preread_rows = await db.list_action_approvals_by_stage_prefix(
        caller_user_id,
        thread_id,
        f"tc:{tool_call_id}:preread:elic:",
        decrypt_state=True,
    )
    for pre_row in preread_rows:
        pre_state = pre_row.elicitation_state or {}
        pre_payload = _build_elicitation_hitl_payload(
            approval_id=pre_row.approval_id,
            caller_user_id=caller_user_id,
            tool_call_id=tool_call_id,
            confirm_token=str(pre_state.get("confirm_token") or ""),
            payload_sha=pre_row.payload_sha256,
            input_requests=pre_row.input_requests_map or {},
            mcp_tool_name=str(pre_state.get("mcp_tool_name") or "get_event"),
            mcp_arguments=pre_state.get("mcp_arguments") or {},
            dm_meta=pre_state.get("dm_meta"),
        )
        hitl_confirm("dalton_google_mcp_elicitation", pre_payload)

    frozen = dict(existing_write.elicitation_state or {})
    action_payload = _build_write_hitl_payload(
        approval_id=existing_write.approval_id,
        caller_user_id=caller_user_id,
        provider=existing_write.provider,
        tool_call_id=tool_call_id,
        confirm_token=str(frozen.get("confirm_token") or ""),
        payload_sha=existing_write.payload_sha256,
        risk_level=str(frozen.get("risk_level") or "L1"),
        requires_second_confirm=bool(frozen.get("requires_second_confirm")),
        description=str(frozen.get("description") or ""),
        card_args=frozen.get("card_args") or {},
        dm_meta=frozen.get("dm_meta"),
    )
    approved, resume = hitl_confirm(existing_write.action_type, action_payload)

    if existing_write.status == "succeeded" and isinstance(frozen.get("remote_result"), Mapping):
        return _tool_command(
            await attach_notice(thread_id, dict(frozen["remote_result"])),
            tool_call_id,
        )

    persisted_phase = str(frozen.get("write_phase") or "").strip()
    if (
        existing_write.status == "send_ambiguous"
        or persisted_phase == "write_dispatched_unconfirmed"
    ):
        # Replay any completed elicitation interrupts before reconciling so LangGraph's cursor stays aligned
        for prefix in (
            f"tc:{tool_call_id}:vercheck:elic:",
            f"tc:{tool_call_id}:write:elic:",
            f"tc:{tool_call_id}:vercheck_r",
        ):
            prior_elics = await db.list_action_approvals_by_stage_prefix(
                caller_user_id, thread_id, prefix, decrypt_state=True
            )
            for erow in prior_elics:
                estate = erow.elicitation_state or {}
                epayload = _build_elicitation_hitl_payload(
                    approval_id=erow.approval_id,
                    caller_user_id=caller_user_id,
                    tool_call_id=tool_call_id,
                    confirm_token=str(estate.get("confirm_token") or ""),
                    payload_sha=erow.payload_sha256,
                    input_requests=erow.input_requests_map or {},
                    mcp_tool_name=str(estate.get("mcp_tool_name") or existing_write.action_type),
                    mcp_arguments=estate.get("mcp_arguments") or {},
                    dm_meta=estate.get("dm_meta"),
                )
                hitl_confirm("dalton_google_mcp_elicitation", epayload)
        resolved_phase = "write_dispatched_unconfirmed"
    elif existing_write.status == "executing":
        resolved_phase = (
            persisted_phase if persisted_phase in ("awaiting_google_form", "write_dispatched_unconfirmed")
            else "awaiting_google_form"
        )
    else:
        resolved_phase = "pending_approval"

    return await _execute_confirmed_calendar_write(
        approval_row=existing_write,
        frozen_state=frozen,
        caller_user_id=caller_user_id,
        thread_id=thread_id,
        tool_call_id=tool_call_id,
        config=config,
        approved=approved,
        resume=resume,
        write_phase=resolved_phase,
        google_cli=google_cli,
        feishu_cli=feishu_cli,
        attach_notice=attach_notice,
    )


async def _execute_confirmed_calendar_write(
    *,
    approval_row: ActionApprovalRow,
    frozen_state: Mapping[str, Any],
    caller_user_id: str,
    thread_id: str,
    tool_call_id: str,
    config: RunnableConfig | None,
    approved: bool,
    resume: Mapping[str, Any],
    write_phase: str,
    google_cli: GoogleCalendarClientProtocol,
    feishu_cli: FeishuCalendarClientProtocol,
    attach_notice: Any,
) -> Command:
    """Consume ONLY the original approval row, verify capability/version/epoch, and execute frozen payload."""
    approval_id = approval_row.approval_id
    p = str(frozen_state.get("provider") or approval_row.provider).strip().lower()
    prov_spec = _CALENDAR_PROVIDERS[p]
    cal_id = str(frozen_state["calendar_id"])
    act = str(frozen_state["action"])
    event_id = frozen_state.get("event_id")
    tz_name = str(frozen_state.get("tz_name") or get_deployment_timezone())
    write_payload = dict(frozen_state["write_payload"])
    card_args = frozen_state.get("card_args") if isinstance(frozen_state.get("card_args"), Mapping) else {}
    frozen_attendees = frozen_state.get("attendees")
    requires_second_confirm = bool(frozen_state.get("requires_second_confirm"))
    pre_read_marker = frozen_state.get("pre_read_updated_marker")
    idempotency_key = str(frozen_state.get("idempotency_key") or f"dalton-cal:{approval_id}")
    req_scopes = _required_scopes_for(p, act)
    desc_action = {
        "create_event": "新建日程",
        "update_event": "修改日程",
        "delete_event": "删除日程",
    }[act]

    # Re-verify platform capability against the approval's saved provider BEFORE consuming or calling APIs (Item 6)
    if p not in _enabled_calendar_providers():
        if approval_row.status in ("pending", "executing"):
            await db.mark_action_approval_status(
                approval_id, "expired", caller_user_id=caller_user_id
            )
        return _error_command(
            "provider_capability_disabled",
            f"当前部署已关闭{_provider_display_name(p)}功能，已中止本次{desc_action}操作。",
            tool_call_id,
            provider=p,
        )

    if write_phase == "pending_approval":
        if isinstance(resume, Mapping) and resume.get("scope_changed"):
            await db.mark_action_approval_status(
                approval_id, "expired", caller_user_id=caller_user_id
            )
            return _error_command(
                "scope_changed",
                "确认期间对话私密状态或日历连接已发生变化，已作废本次确认，请重新发起。",
                tool_call_id,
            )

        decision = _extract_first_decision(resume)
        if not approved or str(decision.get("type") or "").strip().lower() != "approve":
            await db.mark_action_approval_status(
                approval_id, "rejected", caller_user_id=caller_user_id
            )
            return _error_command(
                "user_rejected",
                f"你已取消本次{desc_action}操作。",
                tool_call_id,
                reason=decision.get("message"),
            )

        if requires_second_confirm:
            if (
                decision.get("second_confirm_acknowledged") is not True
                or str(decision.get("confirmed_payload_sha256") or "").strip()
                != approval_row.payload_sha256
            ):
                await db.mark_action_approval_status(
                    approval_id, "rejected", caller_user_id=caller_user_id
                )
                return _error_command(
                    "second_confirmation_required",
                    "包含其他参会人的日历写入需要勾选二次确认后再执行。",
                    tool_call_id,
                )

        # Atomically consume the ORIGINAL approval row (one-time use + original expires_at enforced!)
        consumed = await db.consume_action_approval(
            approval_id, caller_user_id, decrypt_state=True
        )
        if consumed is None:
            return _error_command(
                "approval_expired_or_consumed",
                "该确认卡片已过期或已被使用，请重新发起操作。",
                tool_call_id,
            )
        expected_auth_epoch = consumed.auth_epoch
        expected_account_id = consumed.provider_account_id
    else:
        expected_auth_epoch = approval_row.auth_epoch
        expected_account_id = approval_row.provider_account_id

    if not await check_thread_surface_still_private(thread_id, caller_user_id):
        await db.mark_action_approval_status(
            approval_id, "expired", caller_user_id=caller_user_id
        )
        return _error_command(
            "scope_changed",
            "确认期间对话私密状态已变更，已中止本次写入。",
            tool_call_id,
        )

    # Acquire fresh token right before external write/reconcile HTTP (outside any lock)
    try:
        fresh_tok = await ensure_fresh_access_token(
            caller_user_id,
            p,
            "calendar",
            min_remaining_seconds=600,
            required_scopes=req_scopes,
        )
    except (
        MissingRequiredScopesError,
        IntegrationNeedsReauthError,
        IntegrationNotConnectedError,
        PersonalIntegrationError,
    ) as exc:
        if write_phase != "write_dispatched_unconfirmed":
            await db.mark_action_approval_status(
                approval_id, "failed", caller_user_id=caller_user_id
            )
        return _auth_error_command(exc, provider=p, tool_call_id=tool_call_id)

    if (
        fresh_tok.auth_epoch != expected_auth_epoch
        or fresh_tok.provider_account_id != expected_account_id
    ):
        await db.mark_action_approval_status(
            approval_id, "expired", caller_user_id=caller_user_id
        )
        return _error_command(
            "scope_changed",
            "确认期间日历授权已变更，请重新发起操作。",
            tool_call_id,
        )

    # Atomically re-verify private surface & record touch with actual token generation before any remote call
    try:
        surf = await verify_personal_integration_surface(
            config,
            provider=p,
            service="calendar",
            auth_epoch=fresh_tok.auth_epoch,
            provider_account_id=fresh_tok.provider_account_id,
            expected_auth_epoch=fresh_tok.auth_epoch,
            expected_provider_account_id=fresh_tok.provider_account_id,
            record_touch_now=True,
        )
    except PersonalSurfaceDeniedError as exc:
        await db.mark_action_approval_status(
            approval_id, "expired", caller_user_id=caller_user_id
        )
        return _error_command(
            exc.code,
            exc.message,
            tool_call_id,
            retry_later=exc.is_purge_wait,
        )

    # State 1: Write was already dispatched, local confirmation failed -> reconcile remotely, NEVER re-write!
    if write_phase == "write_dispatched_unconfirmed":
        return await _reconcile_unconfirmed_calendar_write(
            provider=p,
            action=act,
            calendar_id=cal_id,
            event_id=str(event_id) if event_id else None,
            tz_name=tz_name,
            write_payload=write_payload,
            card_args=card_args,
            pre_read_marker=str(pre_read_marker) if pre_read_marker else None,
            idempotency_key=idempotency_key,
            approval_id=approval_id,
            caller_user_id=caller_user_id,
            thread_id=thread_id,
            tool_call_id=tool_call_id,
            fresh_tok=fresh_tok,
            frozen_state=frozen_state,
            google_cli=google_cli,
            feishu_cli=feishu_cli,
            attach_notice=attach_notice,
        )

    mutable_frozen = dict(frozen_state)
    mutable_frozen["idempotency_key"] = idempotency_key
    provider_cli = _select_provider_client(
        p, google_cli=google_cli, feishu_cli=feishu_cli
    )
    owner_email_frozen = (
        frozen_state.get("owner_email")
        if frozen_state.get("owner_email") is not None
        else card_args.get("account_email")
    )

    async def _mark_awaiting_google_form() -> None:
        mutable_frozen["write_phase"] = "awaiting_google_form"
        await db.update_action_approval_state(
            approval_id,
            caller_user_id=caller_user_id,
            status="executing",
            elicitation_state=mutable_frozen,
        )

    async def _check_dispatch_boundary() -> tuple[str, str, dict[str, Any]] | None:
        # Re-check private surface, connection generation, and write authorization right
        # at every write dispatch boundary (primary POST/PATCH/DELETE and secondary attendee POST).
        if not await check_thread_surface_still_private(thread_id, caller_user_id):
            return (
                "scope_changed",
                "确认期间对话私密状态已变更，已中止本次写入。",
                {},
            )
        current = await db.get_connection(caller_user_id, p, "calendar")
        if current is None or current.status != IntegrationStatus.CONNECTED:
            return (
                "not_connected",
                f"你的{_provider_display_name(p)}连接已断开或正在重新授权，本次未写入。"
                f"请到「设置 → 外部集成」（{PERSONAL_INTEGRATIONS_SETTINGS_PATH}）重新连接后再说一次。",
                {"provider": p, "settings_path": PERSONAL_INTEGRATIONS_SETTINGS_PATH},
            )
        if (
            current.auth_epoch != expected_auth_epoch
            or current.provider_account_id != expected_account_id
        ):
            return (
                "scope_changed",
                "确认期间日历授权已变更，请重新发起操作。",
                {},
            )
        if not is_calendar_write_authorized(current):
            return _write_scope_missing_reason(p)
        return None

    async def _mark_write_dispatched_unconfirmed() -> Command | None:
        boundary_err = await _check_dispatch_boundary()
        if boundary_err is not None:
            return _error_command(
                boundary_err[0],
                boundary_err[1],
                tool_call_id,
                **boundary_err[2],
            )
        prior_phase = mutable_frozen.get("write_phase")
        mutable_frozen["write_phase"] = "write_dispatched_unconfirmed"
        recorded = await db.update_action_approval_state(
            approval_id,
            caller_user_id=caller_user_id,
            status="send_ambiguous",
            elicitation_state=mutable_frozen,
        )
        if not recorded:
            # The approval row is gone or changed (e.g. a disconnect cleared it): send nothing.
            mutable_frozen["write_phase"] = prior_phase
            return _error_command(
                "not_connected",
                f"你的{_provider_display_name(p)}连接或本次确认已失效，本次未写入。"
                f"请到「设置 → 外部集成」（{PERSONAL_INTEGRATIONS_SETTINGS_PATH}）检查连接状态后再说一次。",
                tool_call_id,
                provider=p,
                settings_path=PERSONAL_INTEGRATIONS_SETTINGS_PATH,
            )
        return None

    async def _verify_event_version(
        vercheck_prefix: str,
        token_for_check: FreshAccessToken,
    ) -> Command | None:
        if act not in ("update_event", "delete_event"):
            return None
        assert event_id is not None
        try:
            if prov_spec.fetch_event_with_elicitation is not None:
                async def _call_vercheck_tool(
                    *,
                    client: Any,
                    tool_name: str,
                    arguments: Mapping[str, Any],
                ) -> tuple[dict[str, Any] | None, Command | None]:
                    return await _call_google_mcp_with_elicitation(
                        google_client=client,
                        caller_user_id=caller_user_id,
                        surface=surf,
                        token=token_for_check,
                        tool_name=tool_name,
                        arguments=arguments,
                        required_scopes=_required_scopes_for(p, tool_name),
                        tool_call_id=tool_call_id,
                        config=config,
                        stage_prefix=vercheck_prefix,
                        on_elicitation_pause=_mark_awaiting_google_form,
                    )

                latest_ev, vc_err = await prov_spec.fetch_event_with_elicitation(
                    provider_cli,
                    call_tool=_call_vercheck_tool,
                    calendar_id=cal_id,
                    event_id=str(event_id),
                )
                if vc_err is not None:
                    await db.mark_action_approval_status(
                        approval_id, "failed", caller_user_id=caller_user_id
                    )
                    return vc_err
                assert latest_ev is not None
            else:
                latest_ev = await prov_spec.fetch_event(
                    provider_cli,
                    access_token=token_for_check.access_token,
                    calendar_id=cal_id,
                    event_id=str(event_id),
                    tz_name=tz_name,
                )
            if latest_ev.get("attendees_truncated"):
                await db.mark_action_approval_status(
                    approval_id, "expired", caller_user_id=caller_user_id
                )
                return _error_command(
                    "too_many_attendees",
                    "该日程参会人过多，已中止操作，请前往日历客户端操作。",
                    tool_call_id,
                )
            if not _is_self_organized(
                latest_ev,
                owner_email_frozen,
                provider=p,
                owner_account_id=expected_account_id,
            ):
                await db.mark_action_approval_status(
                    approval_id, "expired", caller_user_id=caller_user_id
                )
                op_label = "删除" if act == "delete_event" else "修改"
                return _error_command(
                    "not_event_organizer",
                    f"这个日程不是由你本人组织（或无法确认组织者），已中止{op_label}操作。",
                    tool_call_id,
                )
            current_marker = prov_spec.event_version_marker(latest_ev)
            if pre_read_marker and current_marker and current_marker != str(pre_read_marker):
                await db.mark_action_approval_status(
                    approval_id, "expired", caller_user_id=caller_user_id
                )
                return _error_command(
                    "event_version_changed",
                    "该日程在确认期间已被修改，已中止操作，请重新查看日程后再发起。",
                    tool_call_id,
                )
        except GraphInterrupt:
            raise
        except (GoogleCalendarAPIError, FeishuCalendarAPIError) as exc:
            await db.mark_action_approval_status(
                approval_id, "failed", caller_user_id=caller_user_id
            )
            return _error_command(
                "event_version_check_failed",
                f"执行前核对日程版本失败：{exc}",
                tool_call_id,
            )
        return None

    # Check if we already entered a write elicitation round in a previous run.
    # If so, replay any completed initial vercheck elicitations for LangGraph cursor alignment,
    # and run a fresh version check inside ``before_resumed_call`` right after settling the write form!
    existing_write_elics = (
        await db.list_action_approvals_by_stage_prefix(
            caller_user_id,
            thread_id,
            f"tc:{tool_call_id}:write:elic:",
            decrypt_state=True,
        )
        if prov_spec.supports_elicitation and write_phase == "awaiting_google_form"
        else []
    )
    if existing_write_elics:
        prior_vc_elics = await db.list_action_approvals_by_stage_prefix(
            caller_user_id,
            thread_id,
            f"tc:{tool_call_id}:vercheck:elic:",
            decrypt_state=True,
        )
        for vc_row in prior_vc_elics:
            vc_state = vc_row.elicitation_state or {}
            vc_payload = _build_elicitation_hitl_payload(
                approval_id=vc_row.approval_id,
                caller_user_id=caller_user_id,
                tool_call_id=tool_call_id,
                confirm_token=str(vc_state.get("confirm_token") or ""),
                payload_sha=vc_row.payload_sha256,
                input_requests=vc_row.input_requests_map or {},
                mcp_tool_name=str(vc_state.get("mcp_tool_name") or "get_event"),
                mcp_arguments=vc_state.get("mcp_arguments") or {},
                dm_meta=vc_state.get("dm_meta"),
            )
            hitl_confirm("dalton_google_mcp_elicitation", vc_payload)
    else:
        ver_err = await _verify_event_version(f"tc:{tool_call_id}:vercheck", fresh_tok)
        if ver_err is not None:
            return ver_err

    # Execute upstream write using ONLY the frozen normalized payload
    try:
        if prov_spec.execute_elicited_write is not None:
            async def _recheck_before_resumed_write(
                round_idx: int, resumed_tok: FreshAccessToken
            ) -> Command | None:
                return await _verify_event_version(
                    f"tc:{tool_call_id}:vercheck_r{round_idx}", resumed_tok
                )

            async def _replay_resumed_vercheck_elics(round_idx: int) -> None:
                prior_r_elics = await db.list_action_approvals_by_stage_prefix(
                    caller_user_id,
                    thread_id,
                    f"tc:{tool_call_id}:vercheck_r{round_idx}:elic:",
                    decrypt_state=True,
                )
                for r_row in prior_r_elics:
                    r_state = r_row.elicitation_state or {}
                    r_payload = _build_elicitation_hitl_payload(
                        approval_id=r_row.approval_id,
                        caller_user_id=caller_user_id,
                        tool_call_id=tool_call_id,
                        confirm_token=str(r_state.get("confirm_token") or ""),
                        payload_sha=r_row.payload_sha256,
                        input_requests=r_row.input_requests_map or {},
                        mcp_tool_name=str(r_state.get("mcp_tool_name") or "get_event"),
                        mcp_arguments=r_state.get("mcp_arguments") or {},
                        dm_meta=r_state.get("dm_meta"),
                    )
                    hitl_confirm("dalton_google_mcp_elicitation", r_payload)

            async def _call_write_tool(
                *,
                client: Any,
                tool_name: str,
                arguments: Mapping[str, Any],
            ) -> tuple[dict[str, Any] | None, Command | None]:
                return await _call_google_mcp_with_elicitation(
                    google_client=client,
                    caller_user_id=caller_user_id,
                    surface=surf,
                    token=fresh_tok,
                    tool_name=tool_name,
                    arguments=arguments,
                    required_scopes=req_scopes,
                    tool_call_id=tool_call_id,
                    config=config,
                    stage_prefix=f"tc:{tool_call_id}:write",
                    before_dispatch=_mark_write_dispatched_unconfirmed,
                    on_elicitation_pause=_mark_awaiting_google_form,
                    before_resumed_call=_recheck_before_resumed_write,
                    replay_resumed_elics=_replay_resumed_vercheck_elics,
                )

            result_payload, err_cmd = await prov_spec.execute_elicited_write(
                provider_cli,
                call_tool=_call_write_tool,
                action=act,
                calendar_id=cal_id,
                event_id=str(event_id) if event_id is not None else None,
                write_payload=write_payload,
            )
            if err_cmd is not None:
                if mutable_frozen.get("write_phase") != "write_dispatched_unconfirmed":
                    await db.mark_action_approval_status(
                        approval_id, "failed", caller_user_id=caller_user_id
                    )
                return err_cmd
            assert result_payload is not None
        else:
            abort_cmd = await _mark_write_dispatched_unconfirmed()
            if abort_cmd is not None:
                await db.mark_action_approval_status(
                    approval_id, "failed", caller_user_id=caller_user_id
                )
                return abort_cmd
            assert prov_spec.execute_direct_write is not None
            result_payload = await prov_spec.execute_direct_write(
                provider_cli,
                action=act,
                access_token=fresh_tok.access_token,
                calendar_id=cal_id,
                event_id=str(event_id) if event_id is not None else None,
                write_payload=write_payload,
                attendees=frozen_attendees,
                tz_name=tz_name,
                idempotency_key=idempotency_key,
                requires_second_confirm=requires_second_confirm,
                before_secondary_write=_check_dispatch_boundary,
            )
        if result_payload.get("partial_success") and result_payload.get("error") == "write_result_unconfirmed":
            if result_payload.get("event_id"):
                mutable_frozen["created_event_id"] = str(result_payload["event_id"])
            mutable_frozen["remote_result"] = result_payload
            await db.update_action_approval_state(
                approval_id,
                caller_user_id=caller_user_id,
                status="send_ambiguous",
                elicitation_state=mutable_frozen,
            )
            return _tool_command(result_payload, tool_call_id)
        mutable_frozen["write_phase"] = (
            "partial_success" if result_payload.get("partial_success") else "succeeded"
        )
        mutable_frozen["remote_result"] = result_payload
        await db.update_action_approval_state(
            approval_id,
            caller_user_id=caller_user_id,
            status="succeeded",
            elicitation_state=mutable_frozen,
        )
        return _tool_command(
            await attach_notice(thread_id, result_payload),
            tool_call_id,
        )
    except GraphInterrupt:
        raise
    except (GoogleCalendarAPIError, FeishuCalendarAPIError) as exc:
        classified = (
            prov_spec.classify_write_error(exc)
            if prov_spec.classify_write_error is not None
            else None
        )
        if classified is not None:
            err_code, err_msg, err_extra = classified
            await db.mark_action_approval_status(
                approval_id, "failed", caller_user_id=caller_user_id
            )
            return _error_command(err_code, err_msg, tool_call_id, **err_extra)
        # Definite 4xx client error proves upstream did not apply; network/5xx keeps send_ambiguous!
        status_code = getattr(exc, "status_code", None)
        if isinstance(status_code, int) and 400 <= status_code < 500:
            await db.mark_action_approval_status(
                approval_id, "failed", caller_user_id=caller_user_id
            )
        elif mutable_frozen.get("write_phase") == "write_dispatched_unconfirmed" and (
            getattr(exc, "error_code", None) == "network_error"
            or (isinstance(status_code, int) and status_code >= 500)
        ):
            # The request left; whether it applied is unknown. Say so now instead of
            # inviting a retry that could create the event twice.
            return _error_command(
                "write_result_unconfirmed",
                f"{desc_action}请求已发出，但没有收到明确结果。请先到你的日历里核对是否已生效，"
                "确认没有生效再让我重试，避免重复写入。",
                tool_call_id,
                status="unconfirmed",
                check_calendar=True,
                approval_id=approval_id,
                idempotency_key=idempotency_key,
            )
        return _error_command(
            "calendar_write_failed",
            f"执行{desc_action}失败：{exc}",
            tool_call_id,
        )


__all__ = ["create_calendar_tools"]
