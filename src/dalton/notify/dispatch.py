"""Dispatch personal Feishu Card 2.0 / Discord DM notifications on Dalton automation completion."""

from __future__ import annotations

import asyncio
from collections.abc import (
    Awaitable,
    Callable,
    Mapping,
    MutableMapping,
    Sequence,
    Set as AbstractSet,
)
from dataclasses import dataclass
from datetime import datetime
import inspect
import logging
import re
import time
from typing import Any
from urllib.parse import quote, unquote, urlparse
import uuid
from zoneinfo import ZoneInfo

import httpx
from psycopg.rows import dict_row
from psycopg.types.json import Json

from src.dalton.channel_targets import parse_channel_target
from src.dalton.database.verdicts import get_verdict_for_execution
from src.dalton.llm.model_prefs import (
    resolve_dalton_notify_enabled,
    resolve_dalton_notify_overrides,
    resolve_dalton_notify_routes,
    resolve_dalton_notify_targets,
)
from src.dalton.notify.card_normalize import normalize_feishu_card
from src.dalton.notify.card_validate import (
    log_feishu_card_rejection,
    sanitize_rejection_error_text,
)
from src.dalton.notify.channel_transport import (
    GATEWAY_DELIVERY_READ_TIMEOUT_S,
    UNCERTAIN_NOTIFY_ERROR_CODES,
    extract_target_uncertain_code,
    is_uncertain_notify_error_code,
    post_automation_gateway_notify,
    post_data_task_gateway_notify,
    resolve_gateway_delivery_read_timeout_s,
)
from src.dalton.settings import (
    get_dalton_bridge_base_url,
    get_dalton_bridge_admin_token,
    get_dalton_frontend_url,
    get_deployment_timezone,
    get_notify_http_timeout_s,
)
from src.server.database.pool import get_db_connection

logger = logging.getLogger(__name__)

MAX_CARD_SECTION_CHARS = 320
MAX_CARD_TOTAL_BODY_CHARS = 3000

CARD_LIMIT_EXCEEDED_ERROR_CODE = "card_limit_exceeded"
NON_RETRYABLE_TERMINAL_ERROR_CODES = frozenset(
    {"attempts_exhausted", CARD_LIMIT_EXCEEDED_ERROR_CODE}
)
_CARD_LIMIT_MESSAGE_RE = re.compile(
    r"(?:byte\s+card\s+limit|element\s+card\s+limit|exceeds\s+\d+\s+(?:byte|element)\s+card\s+limit|card\s+too\s+large)",
    re.IGNORECASE,
)


def is_card_limit_not_allowed(
    error_code: str | None,
    error_message: str | None = None,
) -> bool:
    """True when gateway rejected a card as exceeding Feishu size/element envelope."""
    code = str(error_code or "").strip().lower()
    if code == CARD_LIMIT_EXCEEDED_ERROR_CODE:
        return True
    if code == "not_allowed" and _CARD_LIMIT_MESSAGE_RE.search(str(error_message or "")):
        return True
    return False


async def sync_terminal_undelivered_execution(
    execution_id: str,
    *,
    max_attempts: int = 3,
    conn: Any = None,
    rows: Sequence[Mapping[str, Any]] | None = None,
    fallback_entry: tuple[str, str, str] | None = None,
) -> bool:
    """Record generated-but-undelivered status on ``automation_executions``.

    Uses existing ``delivery_result`` and ``result_excerpt`` columns without schema changes.
    Only updates when ``execution_id`` is a UUID and delivery has terminally failed
    with zero sent targets and no remaining retryable attempts.
    """
    exec_id = str(execution_id or "").strip()
    if not _notify_id_is_uuid(exec_id):
        return False

    from src.server.database import automation_executions as exec_db

    try:
        # Guard entry: never touch delivery_result or result_excerpt on non-completed executions
        async with get_db_connection(conn) as owned:
            async with owned.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT status
                    FROM automation_executions
                    WHERE automation_execution_id = %s::uuid
                    """,
                    (exec_id,),
                )
                exec_row = await cur.fetchone()
        exec_status = (
            str(exec_row.get("status") or "").strip().lower()
            if isinstance(exec_row, Mapping)
            else ""
        )
        if exec_status != "completed":
            return False

        loaded_rows: list[Mapping[str, Any]]
        if rows is not None:
            loaded_rows = [r for r in rows if isinstance(r, Mapping)]
        else:
            async with get_db_connection(conn) as owned:
                async with owned.cursor(row_factory=dict_row) as cur:
                    await cur.execute(
                        """
                        SELECT channel, target, status, error_code, attempt_count, payload_json
                        FROM dalton_notify_deliveries
                        WHERE lower(execution_id) = lower(%s)
                          AND COALESCE(payload_json ->> 'source', '') <> 'automation_report_failure_alert'
                        ORDER BY created_at ASC, delivery_id ASC
                        """,
                        (exec_id,),
                    )
                    loaded_rows = list(await cur.fetchall() or [])

        delivery_rows = [
            r
            for r in loaded_rows
            if not (
                isinstance(r.get("payload_json"), Mapping)
                and str(r["payload_json"].get("source") or "") == "automation_report_failure_alert"
            )
        ]

        failed_entries: list[dict[str, Any]] = []
        bounded = max(1, int(max_attempts))
        for r in delivery_rows:
            st = str(r.get("status") or "").strip().lower()
            code = str(r.get("error_code") or "").strip()
            code_l = code.lower()
            try:
                att = int(r.get("attempt_count") or 0)
            except (TypeError, ValueError):
                att = 0
            if st == "sent":
                return False
            if st == "skipped":
                continue
            if st == "pending":
                return False
            if st == "failed":
                if code_l in UNCERTAIN_NOTIFY_ERROR_CODES:
                    return False
                if code_l not in NON_RETRYABLE_TERMINAL_ERROR_CODES and att < bounded:
                    return False
                ch = str(r.get("channel") or "").strip().lower() or "feishu"
                tgt = str(r.get("target") or "").strip()
                reason = code or "delivery_failed"
                entry: dict[str, Any] = {
                    "method": ch,
                    "success": False,
                    "error": f"已生成但未送达（{reason}）",
                }
                if tgt:
                    entry["address"] = tgt
                failed_entries.append(entry)

        if not failed_entries and fallback_entry is not None:
            ch, tgt, reason = fallback_entry
            entry = {
                "method": (ch or "feishu").strip().lower(),
                "success": False,
                "error": f"已生成但未送达（{reason or 'delivery_failed'}）",
            }
            if tgt:
                entry["address"] = tgt
            failed_entries.append(entry)

        if not failed_entries:
            return False

        await exec_db.record_delivery(exec_id, failed_entries, conn=conn)
        first_err = str(failed_entries[0].get("error") or "已生成但未送达")
        excerpt_note = f"投递状态：{first_err}"
        async with get_db_connection(conn) as owned:
            async with owned.cursor() as cur:
                await cur.execute(
                    """
                    UPDATE automation_executions
                    SET result_excerpt = CASE
                        WHEN COALESCE(result_excerpt, '') LIKE '%%已生成但未送达%%' THEN result_excerpt
                        WHEN COALESCE(btrim(result_excerpt), '') = '' THEN %s
                        ELSE result_excerpt || E'\n\n' || %s
                    END
                    WHERE automation_execution_id = %s::uuid
                      AND status = 'completed'
                    """,
                    (excerpt_note, excerpt_note, exec_id),
                )
        return True
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning(
            "[DALTON_NOTIFY] Failed to record terminal undelivered status on execution_id=%s (%s)",
            exec_id,
            type(exc).__name__,
            exc_info=True,
        )
        return False

_EARN_AUTO_RE = re.compile(
    r"^dalton-(?P<ticker>[a-z0-9][a-z0-9._-]{0,19})-earn-(?P<period>[a-z0-9._-]+)-(?P<stage>t0|tp1|tm3)$",
    re.IGNORECASE,
)
_MOVE_AUTO_RE = re.compile(
    r"^dalton-(?P<ticker>[a-z0-9][a-z0-9._-]{0,19})-move-(?P<direction>up|down)$",
    re.IGNORECASE,
)
_EXCLUDED_AUTO_RE = re.compile(
    r"^dalton-(?:[a-z0-9.]+-(?:watch|delta)|director-daily|data-health)$",
    re.IGNORECASE,
)
_EXCLUDED_DALTON_KINDS: frozenset[str] = frozenset(
    {
        "company_watch",
        "weekly_delta",
        "sector_watch",
        "sector_delta",
        "director_daily",
        "data_health",
    }
)

_SECTION_HEADING_RE = re.compile(r"^\s*#{2,4}\s+(.+?)\s*$")
_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)\s+")
_MD_LINK_RE = re.compile(
    r"(!?)\[((?:\\[\[\]]|[^\[\]]|\[[^\[\]]*\])+)\]\(([^()\s]*(?:\([^()]*\)[^()\s]*)*)(?:\s+[\"'][^\"']*[\"'])?\)"
)
_CJK_SENTENCE_END_PUNCT = frozenset("。！？；")
_ASCII_SENTENCE_END_PUNCT = frozenset(".!?;")
_EXCERPT_VALID_CLOSERS = frozenset(
    {")", "）", "]", "】", "》", "}", '"', "'", "”", "’", "」", "』"}
)

VERDICT_TEMPLATE_MAP: dict[str, str] = {
    "THESIS_STRENGTHENED": "green",
    "BULLISH_CONFIRMED": "green",
    "THESIS_WEAKENED": "red",
    "THESIS_BROKEN": "red",
    "THESIS_CHALLENGED": "red",
    "BEARISH_CONFIRMED": "red",
    "NO_CHANGE": "blue",
    "THESIS_INTACT": "blue",
    "NEW_THESIS": "purple",
}

CATEGORY_BUSINESS_TAG_MAP: dict[str, tuple[str, str]] = {
    "earnings_t0": ("财报", "blue"),
    "earnings_tp1": ("财报", "blue"),
    "price_move": ("异动", "orange"),
    "earnings_tm3": ("前瞻", "purple"),
    "director_weekly": ("周报", "indigo"),
    "earnings_calendar": ("周报", "indigo"),
    "custom": ("定时任务", "indigo"),
    # DALTON-HOOK(data-jobs): OC-1 data task category business tag
    "data_task": ("数据任务", "blue"),
}


@dataclass(frozen=True)
class NotifyClassification:
    """Classification result for an automation eligible for personal DM push."""

    category: str
    label_zh: str
    scope: str
    requires_non_no_change_verdict: bool = False


def _resolve_ticker_label(automation: Mapping[str, Any], fallback_slug: str) -> str:
    meta = automation.get("metadata")
    if isinstance(meta, Mapping):
        raw_ticker = str(meta.get("ticker") or "").strip().upper()
        if raw_ticker:
            return raw_ticker
    return fallback_slug.strip().upper()


def is_excluded_automation_for_notify(
    automation: Mapping[str, Any] | str | None,
) -> bool:
    """Return True if ``automation`` matches the internal excluded automation pattern."""
    if isinstance(automation, str):
        name = automation.strip()
    elif isinstance(automation, Mapping):
        name = str(automation.get("name") or "").strip()
    else:
        return False
    return bool(name and _EXCLUDED_AUTO_RE.match(name.lower()))


def dalton_kind_for_stored_category(category: str) -> str:
    """Map a category stored on a notify row back to ``metadata.dalton_kind``.

    Settlement stores ``earnings_calendar``. The classifier reads ``calendar``.
    """
    cleaned = str(category or "").strip()
    if cleaned == "earnings_calendar":
        return "calendar"
    return cleaned


def _resolve_ticker_fallback_from_name(lowered_name: str, default: str = "Home") -> str:
    m_earn = _EARN_AUTO_RE.match(lowered_name)
    if m_earn:
        return m_earn.group("ticker")
    m_move = _MOVE_AUTO_RE.match(lowered_name)
    if m_move:
        return m_move.group("ticker")
    return default


def _resolve_data_task_scope(
    automation: Mapping[str, Any],
    *,
    name: str,
    lowered_name: str,
    route_key: str,
    lowered_route_key: str,
    meta: Any,
) -> str:
    if lowered_route_key.startswith("data:"):
        return route_key[5:].strip()
    if lowered_name.startswith("data:"):
        return name[5:].strip()
    if isinstance(meta, Mapping) and str(meta.get("job_key") or "").strip():
        return str(meta.get("job_key") or "").strip()
    raw_auto_id = str(automation.get("automation_id") or "").strip()
    if raw_auto_id.lower().startswith("data:"):
        return raw_auto_id[5:].strip()
    return route_key or name


def classify_automation_for_notify(
    automation: Mapping[str, Any] | None,
) -> NotifyClassification | None:
    """Classify ``automation`` into one of the push categories, or ``None`` if excluded.

    Prefers explicit ``metadata.dalton_kind`` stamped at automation creation time;
    retains task-name regex matching as fallback for legacy automations.
    """
    if not isinstance(automation, Mapping):
        return None

    name = str(automation.get("name") or "").strip()
    lowered_name = name.lower()

    meta = automation.get("metadata")
    route_key = str(automation.get("route_key") or "").strip()
    lowered_route_key = route_key.lower()
    kind = (
        str(meta.get("dalton_kind") or "").strip().lower()
        if isinstance(meta, Mapping)
        else ""
    )

    # 1. Classify strictly by explicit metadata.dalton_kind when present.
    if kind:
        if kind in _EXCLUDED_DALTON_KINDS:
            return None
        # DALTON-HOOK(data-jobs): OC-1 data task classification (§5.1 item 2)
        if kind == "data_task":
            return NotifyClassification(
                category="data_task",
                label_zh="数据任务",
                scope=_resolve_data_task_scope(
                    automation,
                    name=name,
                    lowered_name=lowered_name,
                    route_key=route_key,
                    lowered_route_key=lowered_route_key,
                    meta=meta,
                ),
                requires_non_no_change_verdict=False,
            )
        ticker = _resolve_ticker_label(
            automation, _resolve_ticker_fallback_from_name(lowered_name)
        )
        if kind == "earnings_t0":
            return NotifyClassification("earnings_t0", "财报 T0 快讯", ticker)
        if kind == "earnings_tp1":
            return NotifyClassification("earnings_tp1", "财报 T+1 深度", ticker)
        if kind == "earnings_tm3":
            return NotifyClassification("earnings_tm3", "财报 T-3 前瞻", ticker)
        if kind == "price_move":
            return NotifyClassification(
                "price_move",
                "重大股价异动",
                ticker,
                requires_non_no_change_verdict=True,
            )
        if kind == "director_weekly":
            return NotifyClassification("director_weekly", "每周复盘", "Home")
        if kind in ("calendar", "earnings_calendar"):
            return NotifyClassification("earnings_calendar", "财报日历周报", "Home")
        return None

    # 2. Fallback for legacy automations without metadata.dalton_kind:
    #    apply name exclusion and name / route_key regexes only when untagged.
    if is_excluded_automation_for_notify(lowered_name):
        return None
    m_earn = _EARN_AUTO_RE.match(lowered_name)
    if m_earn:
        ticker = _resolve_ticker_label(automation, m_earn.group("ticker"))
        stage = m_earn.group("stage").lower()
        if stage == "t0":
            return NotifyClassification(
                category="earnings_t0",
                label_zh="财报快讯",
                scope=ticker,
            )
        if stage == "tp1":
            return NotifyClassification(
                category="earnings_tp1",
                label_zh="财报深度点评",
                scope=ticker,
            )
        if stage == "tm3":
            return NotifyClassification(
                category="earnings_tm3",
                label_zh="财报前瞻",
                scope=ticker,
            )

    m_move = _MOVE_AUTO_RE.match(lowered_name)
    if m_move:
        ticker = _resolve_ticker_label(automation, m_move.group("ticker"))
        return NotifyClassification(
            category="price_move",
            label_zh="股价异动",
            scope=ticker,
            requires_non_no_change_verdict=True,
        )

    if lowered_name == "dalton-director-weekly":
        return NotifyClassification(
            category="director_weekly",
            label_zh="每周复盘",
            scope="Home",
        )

    if lowered_name == "dalton-earnings-calendar":
        return NotifyClassification(
            category="earnings_calendar",
            label_zh="财报日历周报",
            scope="Home",
        )

    # DALTON-HOOK(data-jobs): OC-1 data task legacy name/route_key fallback (§5.1 item 2)
    if lowered_name.startswith("data:") or lowered_route_key.startswith("data:"):
        return NotifyClassification(
            category="data_task",
            label_zh="数据任务",
            scope=_resolve_data_task_scope(
                automation,
                name=name,
                lowered_name=lowered_name,
                route_key=route_key,
                lowered_route_key=lowered_route_key,
                meta=meta,
            ),
            requires_non_no_change_verdict=False,
        )

    return None


def _custom_automation_key(automation: Mapping[str, Any] | None) -> str | None:
    """Return ``f"automation:{automation_id}"`` when ``automation`` carries a non-empty ID."""
    if not isinstance(automation, Mapping):
        return None
    auto_id = str(automation.get("automation_id") or "").strip()
    return f"automation:{auto_id}" if auto_id else None


def _has_validated_report_profile(automation: Mapping[str, Any] | None) -> bool:
    """Return True when ``automation`` carries a valid ``metadata.report_profile``."""
    if not isinstance(automation, Mapping):
        return False
    meta = automation.get("metadata")
    if not isinstance(meta, Mapping) or "report_profile" not in meta:
        return False
    from src.dalton.database.automation_reports import (
        automation_has_validated_report_profile,
    )
    from src.dalton.report_skills import ReportProfilesUnavailable

    try:
        return automation_has_validated_report_profile(automation)
    except ReportProfilesUnavailable:
        # Profile unknown while its provider is down: keep treating it as the report task it was saved as.
        return True


def resolve_automation_notify_state(
    automation: Mapping[str, Any] | None,
    overrides: Mapping[str, bool] | None = None,
    routes: Mapping[str, Sequence[str]] | None = None,
) -> tuple[str | None, bool, str | None]:
    """Return ``(category, effective_enabled, source)`` using unified key precedence.

    Inherent categories resolve via:
    1. Exact task name ``name`` -> ``source="task"``
    2. Lowercase task name ``name.lower()`` -> ``source="task"``
    3. Category key ``f"category:{category}"`` -> ``source="category"``
    4. Bare category key ``category`` -> ``source="category"``
    5. Default ``True`` -> ``source="default"``

    Custom automations (no inherent category, not excluded) return ``category="custom"``:
    - An explicit boolean override under ``overrides["automation:<automation_id>"]``
      resolves with ``source="task"``.
    - With an explicit list entry (including ``[]``) under
      ``routes["automation:<automation_id>"]``, defaults to ``True`` (``source="default"``).
    - Without a route entry, defaults to ``False`` (``source="default"``) so new
      personal custom tasks surface the detail-pane toggle in the off state until
      enabled and routed.
    """
    if not isinstance(automation, Mapping) or is_excluded_automation_for_notify(
        automation
    ):
        return (None, False, None)
    classification = classify_automation_for_notify(automation)
    custom_key = _custom_automation_key(automation)
    if _has_validated_report_profile(automation):
        if custom_key and isinstance(routes, Mapping) and custom_key in routes:
            routed = routes.get(custom_key)
            if isinstance(routed, Sequence) and not isinstance(routed, (str, bytes)):
                cat = classification.category if classification is not None else "custom"
                if isinstance(overrides, Mapping) and custom_key in overrides:
                    val = overrides[custom_key]
                    if isinstance(val, bool):
                        return (cat, val, "task")
                return (cat, True, "default")
    if classification is None:
        name = str(automation.get("name") or "").strip()
        if not name and not custom_key:
            return (None, False, None)
        if custom_key and isinstance(overrides, Mapping) and custom_key in overrides:
            val = overrides[custom_key]
            if isinstance(val, bool):
                return ("custom", val, "task")
        routed = (
            routes.get(custom_key)
            if custom_key and isinstance(routes, Mapping) and custom_key in routes
            else None
        )
        if isinstance(routed, Sequence) and not isinstance(routed, (str, bytes)):
            return ("custom", True, "default")
        return ("custom", False, "default")
    if isinstance(overrides, Mapping):
        name = str(automation.get("name") or "").strip()
        if classification.category == "data_task":
            data_scope_key = (
                f"data:{classification.scope}" if classification.scope else ""
            )
            candidate_pairs: tuple[tuple[str, str], ...] = (
                (data_scope_key, "task"),
                (name, "task"),
                (name.lower(), "task"),
                (f"category:{classification.category}", "category"),
                (classification.category, "category"),
                ("default", "default"),
            )
        else:
            candidate_pairs = (
                (custom_key or "", "task"),
                (name, "task"),
                (name.lower(), "task"),
                (f"category:{classification.category}", "category"),
                (classification.category, "category"),
            )
        for candidate_key, source in candidate_pairs:
            if candidate_key and candidate_key in overrides:
                val = overrides[candidate_key]
                if isinstance(val, bool):
                    return (classification.category, val, source)
    return (classification.category, True, "default")


def is_automation_notify_enabled(
    automation: Mapping[str, Any] | None,
    overrides: Mapping[str, bool] | None = None,
    routes: Mapping[str, Sequence[str]] | None = None,
) -> bool:
    """Resolve whether per-automation notification is enabled."""
    return resolve_automation_notify_state(automation, overrides, routes)[1]


async def populate_automation_notify_state(
    user_id: str | None,
    responses: Sequence[Any],
    *,
    resolve_overrides_fn: Callable[[str | None], Awaitable[dict[str, bool]]] = resolve_dalton_notify_overrides,
    resolve_routes_fn: Callable[[str | None], Awaitable[dict[str, list[str]]]] = resolve_dalton_notify_routes,
) -> None:
    """Populate ``dalton_notify_category``, ``dalton_notify_effective``, and ``dalton_notify_source`` on response models."""
    if not responses:
        return
    from src.dalton.company_identity import is_company_system_user
    from src.dalton.services.company_automations import apply_company_notify_representation

    personal_responses: list[Any] = []
    for resp in responses:
        if getattr(resp, "scope", None) == "company" or is_company_system_user(
            getattr(resp, "user_id", None)
        ):
            apply_company_notify_representation(resp)
        else:
            personal_responses.append(resp)
    if not personal_responses:
        return
    responses = personal_responses
    try:
        overrides = await resolve_overrides_fn(user_id) if user_id else {}
    except Exception:
        overrides = {}
    needs_routes = resolve_routes_fn is not resolve_dalton_notify_routes or any(
        (
            classify_automation_for_notify(
                {
                    "name": getattr(r, "name", None),
                    "metadata": getattr(r, "metadata", None),
                }
            )
            is None
            or _has_validated_report_profile(
                {
                    "name": getattr(r, "name", None),
                    "metadata": getattr(r, "metadata", None),
                }
            )
        )
        and not is_excluded_automation_for_notify(
            {
                "name": getattr(r, "name", None),
                "metadata": getattr(r, "metadata", None),
            }
        )
        for r in responses
    )
    if needs_routes and user_id:
        try:
            routes = await resolve_routes_fn(user_id)
        except Exception:
            routes = {}
    else:
        routes = {}
    for resp in responses:
        name = getattr(resp, "name", None)
        metadata = getattr(resp, "metadata", None)
        automation_id = getattr(resp, "automation_id", None)
        auto_dict = {
            "name": name,
            "metadata": metadata,
            "automation_id": automation_id,
        }
        cat, eff, src = resolve_automation_notify_state(
            auto_dict,
            overrides,
            routes,
        )
        setattr(resp, "dalton_notify_category", cat)
        setattr(resp, "dalton_notify_effective", eff if cat is not None else None)
        setattr(resp, "dalton_notify_source", src)
        has_report_profile = _has_validated_report_profile(auto_dict)
        if cat == "custom" or has_report_profile:
            custom_key = _custom_automation_key(auto_dict)
            raw_routed = (
                routes.get(custom_key)
                if custom_key and isinstance(routes, Mapping)
                else None
            )
            if isinstance(raw_routed, Sequence) and not isinstance(
                raw_routed, (str, bytes)
            ):
                route_targets = [
                    str(t).strip()
                    for t in raw_routed
                    if isinstance(t, str) and str(t).strip()
                ]
            else:
                route_targets = [] if cat == "custom" else None
            setattr(resp, "dalton_notify_route_targets", route_targets)
        else:
            setattr(resp, "dalton_notify_route_targets", None)


def _unescape_markdown_label(label: str) -> str:
    return label.replace("\\[", "[").replace("\\]", "]").replace("\\\\", "\\")


def rewrite_monitor_links_for_external(text: str) -> str:
    """Rewrite same-origin ``/monitors/...`` markdown links for external channel delivery.

    When a public app URL is configured (``DALTON_FRONTEND_URL`` / ``PUBLIC_APP_URL`` /
    ``FRONTEND_URL``, including single-origin Standalone Core where it matches
    ``SERVER_BASE_URL``), expands ``[label](/monitors/slug)`` into an absolute
    ``[label](https://.../monitors/slug)`` link. When no public URL is configured,
    preserves both the link title and path text as ``label (/monitors/slug)``.
    """
    from src.dalton.settings import get_dalton_public_app_url

    public_base = get_dalton_public_app_url()

    def _replace(match: re.Match[str]) -> str:
        bang, label, target = (
            match.group(1),
            match.group(2),
            match.group(3).strip(),
        )
        if bang or not target.startswith("/monitors/"):
            return match.group(0)
        if public_base:
            return f"[{label}]({public_base}{target})"
        clean_label = _unescape_markdown_label(label)
        return f"{clean_label} ({target})"

    return _MD_LINK_RE.sub(_replace, text)


def _utf16_len(text: str) -> int:
    """Return the UTF-16 code unit length of ``text`` (matches JavaScript ``String.length``)."""
    return len(text.encode("utf-16-le")) // 2


def _slice_by_utf16(text: str, max_utf16: int) -> str:
    """Return the longest whole-codepoint prefix of ``text`` within ``max_utf16`` UTF-16 code units."""
    if max_utf16 <= 0:
        return ""
    if _utf16_len(text) <= max_utf16:
        return text
    used = 0
    for idx, ch in enumerate(text):
        width = 2 if ord(ch) > 0xFFFF else 1
        if used + width > max_utf16:
            return text[:idx]
        used += width
    return text


def truncate_preserving_markdown_links(text: str, max_chars: int) -> str:
    """Truncate ``text`` to at most ``max_chars`` UTF-16 code units without cutting inside a markdown link."""
    if max_chars <= 0:
        return ""
    if _utf16_len(text) <= max_chars:
        return text
    budget = max_chars - 1
    cut = len(_slice_by_utf16(text, budget))
    spanning: re.Match[str] | None = None
    for match in _MD_LINK_RE.finditer(text):
        if match.start() >= cut:
            break
        if match.start() < cut < match.end():
            spanning = match
            break
    if spanning is not None:
        if text[: spanning.start()].strip():
            prefix = text[: spanning.start()].rstrip()
            return prefix + "…"
        # Oversized link at the start of the message: keep its plain title text (within budget)
        # rather than slicing inside the markdown link syntax or URL.
        label = _unescape_markdown_label(spanning.group(2)).strip()
        if not label:
            return "…"
        sliced_label = _slice_by_utf16(label, budget)
        prefix = sliced_label.rstrip() or sliced_label
        return prefix + "…"
    prefix = text[:cut].rstrip()
    if not prefix and cut > 0:
        prefix = text[:cut]
    return prefix + "…"


_WS_SANDBOX_ROOT_PREFIXES: tuple[str, ...] = (
    "home/workspace/",
    "home/daytona/",
)
_WS_SANDBOX_ROOT_RE = re.compile(r"^/?(home/workspace|home/daytona)(?:/|$)")
_WS_FILE_TRIPLE_SLASH_RE = re.compile(r"^file://(?=/)", re.IGNORECASE)
_WS_BARE_SANDBOX_PREFIX_RE = re.compile(
    r"(?:file://)?/(?:home/workspace|home/daytona)/+"
    r"(?=[^\s<>\"'`()\[\]{}，。；：、！？（）【】《》「」『』“”‘’/])",
    re.IGNORECASE,
)
_WS_BARE_PRECEDING_BLOCK_RE = re.compile(r"[A-Za-z0-9._~:/%-]")
_WS_WSREF_RE = re.compile(r"^/?__wsref__/([A-Za-z0-9][A-Za-z0-9_-]{0,127})/(.+)$")
_WS_LINE_SUFFIX_RE = re.compile(
    r"(\.(?=[A-Za-z0-9]{0,7}[A-Za-z])[A-Za-z0-9]{1,8}):\d+(?:-\d+|:\d+)?$"
)
_WS_FILE_EXT_BASENAME_RE = re.compile(
    r"^[^/]*[^/.]\.(?=[A-Za-z0-9]{0,7}[A-Za-z])[A-Za-z0-9]{1,8}$"
)
_WS_COMMON_HOST_TLDS = frozenset(
    {
        "com", "org", "net", "edu", "gov", "mil", "int", "io", "co", "ai",
        "app", "dev", "cn", "hk", "tw", "sg", "jp", "kr", "uk", "de", "fr",
        "au", "ca", "us", "eu", "br", "nl", "se", "ch", "it", "es", "ru",
        "xyz", "info", "biz", "me", "cc", "gg", "site", "online", "tech",
        "cloud", "pro", "top", "club", "news", "media", "live", "store",
        "shop", "finance", "capital", "fund", "group", "ltd", "inc",
    }
)
_WS_FENCE_OPEN_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})")


def _is_local_hostname_external(raw_hostname: str) -> bool:
    host = raw_hostname.strip().lower().strip("[]").rstrip(".")
    if not host:
        return True
    if host in ("localhost", "127.0.0.1", "::1", "0.0.0.0") or host.endswith(".localhost"):
        return True
    if re.fullmatch(r"127\.\d{1,3}\.\d{1,3}\.\d{1,3}", host):
        return True
    return False


def normalize_public_web_base_url(raw_url: str | None) -> str | None:
    """Return stripped http(s) non-local public base URL, or None when unusable."""
    cleaned = str(raw_url or "").strip().rstrip("/")
    if not cleaned:
        return None
    try:
        parsed = urlparse(cleaned)
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return None
    if _is_local_hostname_external(parsed.hostname):
        return None
    return cleaned


def _encode_file_query_param(file_path: str) -> str:
    return quote(file_path, safe="-_.~")


def _normalize_ws_path_segments(
    raw: str, *, allow_single_leading_climb: bool = False
) -> str | None:
    is_dir = raw.endswith("/")
    segments: list[str] = []
    leading_climbs = 0
    for seg in raw.split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            if segments and segments[-1] != "..":
                segments.pop()
                continue
            if allow_single_leading_climb and leading_climbs == 0:
                leading_climbs += 1
                segments.append("..")
                continue
            return None
        segments.append(seg)
    if not segments:
        return None
    if leading_climbs > 0 and len(segments) < 2:
        return None
    joined = "/".join(segments)
    return f"{joined}/" if is_dir else joined


def classify_external_workspace_destination(raw_dest: str) -> dict[str, Any]:
    """Classify a link destination for external workspace deep-link rewriting.

    Preserves non-workspace HTTP(S) links (including loopback URLs) and leaves
    arbitrary host absolute paths outside known sandbox roots untouched so
    downstream report validation continues to reject local system paths.
    """
    dest = raw_dest.strip()
    if not dest:
        return {"kind": "keep"}
    if re.match(r"^https?://", dest, re.IGNORECASE):
        return {"kind": "keep"}

    ws_match = _WS_WSREF_RE.match(dest)
    if ws_match:
        ws_id = ws_match.group(1)
        inner = re.sub(r"[?#].*$", "", ws_match.group(2))
        inner = _WS_LINE_SUFFIX_RE.sub(r"\1", inner)
        inner = _WS_FILE_TRIPLE_SLASH_RE.sub("", inner).lstrip("/")
        root_m = _WS_SANDBOX_ROOT_RE.match(inner)
        without_root = inner[root_m.end() :] if root_m else inner
        rel_path = _normalize_ws_path_segments(unquote(without_root))
        if not rel_path:
            return {"kind": "keep"}
        return {
            "kind": "workspace_file",
            "deep_link_path": rel_path,
            "display_path": rel_path,
            "workspace_id": ws_id,
        }

    candidate = dest
    unwrapped_file = False
    if re.match(r"^file:", candidate, re.IGNORECASE):
        if not _WS_FILE_TRIPLE_SLASH_RE.match(candidate):
            return {"kind": "keep"}
        candidate = _WS_FILE_TRIPLE_SLASH_RE.sub("", candidate)
        unwrapped_file = True

    stripped = _WS_LINE_SUFFIX_RE.sub(r"\1", re.sub(r"[?#].*$", "", candidate))
    decoded = unquote(stripped)
    root_m = _WS_SANDBOX_ROOT_RE.match(decoded)
    if root_m:
        root_name = root_m.group(1)
        rest = decoded[root_m.end() :]
        rel_path = _normalize_ws_path_segments(rest)
        if not rel_path:
            return {"kind": "keep"}
        return {
            "kind": "workspace_file",
            "deep_link_path": f"/{root_name}/{rel_path}",
            "display_path": rel_path,
        }

    # Only known sandbox roots (`/home/workspace/`, `/home/daytona/`), `__wsref__/`,
    # and relative workspace paths are attributable to a workspace. Arbitrary host
    # absolute paths (raw or percent-encoded, e.g. `/etc/ssl/openssl.cnf` or
    # `%2Fetc%2Fssl%2Fopenssl.cnf`) are kept intact so report validation rejects them.
    if (
        candidate.startswith(("/", "\\"))
        or decoded.startswith(("/", "\\"))
        or unwrapped_file
    ):
        return {"kind": "keep"}

    has_line = bool(_WS_LINE_SUFFIX_RE.search(candidate)) and not re.match(
        r"^[a-z][a-z0-9+.-]*://", candidate, re.IGNORECASE
    )
    if not has_line and (
        re.match(r"^[a-z][a-z0-9+.-]*:", candidate, re.IGNORECASE)
        or re.match(r"^[a-z][a-z0-9+.-]*:", decoded, re.IGNORECASE)
    ):
        return {"kind": "keep"}
    if (
        candidate.startswith(("//", "#", "?"))
        or decoded.startswith(("//", "#", "?"))
        or re.match(r"^www\.", candidate, re.IGNORECASE)
        or re.match(r"^www\.", decoded, re.IGNORECASE)
        or "@" in candidate
        or "@" in decoded
    ):
        return {"kind": "keep"}

    if decoded.endswith("/") or ":" in decoded:
        return {"kind": "keep"}
    explicit_dot = decoded.startswith(("./", "../"))
    rel_path = _normalize_ws_path_segments(decoded, allow_single_leading_climb=True)
    if not rel_path:
        return {"kind": "keep"}
    base_name = rel_path.rsplit("/", 1)[-1]
    if not _WS_FILE_EXT_BASENAME_RE.match(base_name):
        return {"kind": "keep"}
    if not explicit_dot and "/" not in rel_path:
        dot = rel_path.rfind(".")
        if dot > 0 and rel_path[dot + 1 :].lower() in _WS_COMMON_HOST_TLDS:
            return {"kind": "keep"}
    return {
        "kind": "workspace_file",
        "deep_link_path": rel_path,
        "display_path": rel_path,
    }


def build_workspace_file_deep_link(
    classification: Mapping[str, Any],
    *,
    public_base: str | None,
    thread_id: str | None = None,
    workspace_id: str | None = None,
) -> str | None:
    """Build sign-in-protected deep link URL for a classified workspace file."""
    base = normalize_public_web_base_url(public_base)
    if not base:
        return None
    deep_path = str(classification.get("deep_link_path") or "").strip()
    if not deep_path:
        return None
    target_ws = str(classification.get("workspace_id") or "").strip()
    cleaned_tid = str(thread_id or "").strip()
    if target_ws:
        if not cleaned_tid:
            return None
        return f"{base}/chat/{quote(target_ws, safe='')}?file={_encode_file_query_param(deep_path)}"
    if cleaned_tid:
        return f"{base}/chat/t/{quote(cleaned_tid, safe='')}?file={_encode_file_query_param(deep_path)}"
    cleaned_ws = str(workspace_id or "").strip()
    if cleaned_ws:
        return f"{base}/chat/{quote(cleaned_ws, safe='')}?file={_encode_file_query_param(deep_path)}"
    return None


def _format_ws_file_replacement(
    label: str,
    classification: Mapping[str, Any],
    *,
    public_base: str | None,
    thread_id: str | None,
    workspace_id: str | None,
    fallback_mode: str = "hint",
    rewritten_links: set[str] | None = None,
) -> str:
    url = build_workspace_file_deep_link(
        classification,
        public_base=public_base,
        thread_id=thread_id,
        workspace_id=workspace_id,
    )
    display_path = str(classification.get("display_path") or "")
    if url:
        md_link = f"[{label or display_path}]({url})"
        if rewritten_links is not None:
            rewritten_links.add(md_link)
        return md_link
    if fallback_mode == "label":
        return label or display_path
    hint = f"（在网页工作区查看：{display_path}）"
    return f"{label}{hint}" if label else hint


def _find_closing_backtick_run(text: str, start: int, run: int, limit: int) -> int:
    """Find the start index of an exact ``run``-length closing backtick sequence."""
    i = start
    while i < limit:
        if text[i] != "`":
            i += 1
            continue
        j = i
        while j < limit and text[j] == "`":
            j += 1
        if j - i == run:
            return i
        i = j
    return -1


def _split_fenced_code_spans(text: str) -> list[tuple[bool, str]]:
    """Split text into ``(is_fenced_code, chunk)`` segments skipping fenced code blocks."""
    lines = text.splitlines(keepends=True)
    segments: list[tuple[bool, str]] = []
    buf: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0

    def _flush_plain() -> None:
        if buf:
            segments.append((False, "".join(buf)))
            buf.clear()

    for line in lines:
        if not in_fence:
            m = _WS_FENCE_OPEN_RE.match(line)
            if m:
                _flush_plain()
                in_fence = True
                fence_char = m.group(1)[0]
                fence_len = len(m.group(1))
                segments.append((True, line))
                continue
            buf.append(line)
        else:
            segments.append((True, line))
            stripped = line.lstrip(" \t").rstrip("\r\n ")
            if len(stripped) >= fence_len and set(stripped) == {fence_char}:
                in_fence = False
                fence_char = ""
                fence_len = 0
    _flush_plain()
    return segments


def _find_md_bracket_close(text: str, bracket_open: int, limit: int) -> int:
    """Find matching ``]`` for ``[`` at ``bracket_open``, honoring escapes, inline code, and nested brackets."""
    i = bracket_open + 1
    depth = 0
    while i < limit:
        ch = text[i]
        if ch == "\\" and i + 1 < limit:
            i += 2
            continue
        if ch == "`":
            j = i
            while j < limit and text[j] == "`":
                j += 1
            run = j - i
            close = _find_closing_backtick_run(text, j, run, limit)
            i = close + run if close != -1 else j
            continue
        if ch == "\n":
            nxt = i + 1
            while nxt < limit and text[nxt] in (" ", "\t"):
                nxt += 1
            if nxt < limit and text[nxt] in ("\r", "\n"):
                return -1
            i += 1
            continue
        if ch == "[":
            depth += 1
            i += 1
            continue
        if ch == "]":
            if depth == 0:
                return i
            depth -= 1
            i += 1
            continue
        i += 1
    return -1


def _skip_optional_title_and_close_paren(text: str, pos: int, limit: int) -> int:
    """Skip optional whitespace + CommonMark title + whitespace and return index of ``)`` or ``-1``."""
    p = pos
    while p < limit and text[p] in (" ", "\t"):
        p += 1
    if p < limit and text[p] == ")":
        return p
    if p < limit and text[p] == "\r":
        p += 1
    if p < limit and text[p] == "\n":
        p += 1
        while p < limit and text[p] in (" ", "\t"):
            p += 1
        if p < limit and text[p] == ")":
            return p
    if p == pos or p >= limit:
        return -1
    if text[p] in ('"', "'", "("):
        title_end = _parse_md_title_at(text, p, limit)
        if title_end == -1:
            return -1
        q = title_end
        while q < limit and text[q] in (" ", "\t"):
            q += 1
        if q < limit and text[q] == "\r":
            q += 1
        if q < limit and text[q] == "\n":
            q += 1
            while q < limit and text[q] in (" ", "\t"):
                q += 1
        return q if q < limit and text[q] == ")" else -1
    return -1


def _parse_md_inline_link_at(text: str, start: int) -> tuple[int, str, str] | None:
    """Parse ``[label](dest)`` or ``![label](dest)`` starting at ``start``.

    Supports inline code in labels, angle-bracketed destinations containing spaces
    (``<...>``), balanced parentheses, optional quoted titles, and single-line
    agent-emitted bare spaced destinations.
    """
    n = len(text)
    is_image = text[start] == "!"
    bracket_open = start + 1 if is_image else start
    if bracket_open >= n or text[bracket_open] != "[":
        return None
    label_limit = min(n, bracket_open + 1 + 1024)
    bracket_close = _find_md_bracket_close(text, bracket_open, label_limit)
    if bracket_close == -1 or bracket_close + 1 >= n or text[bracket_close + 1] != "(":
        return None

    label = text[bracket_open + 1 : bracket_close]
    pos = bracket_close + 2
    while pos < n and text[pos] in (" ", "\t"):
        pos += 1
    if pos < n and text[pos] == "\r":
        pos += 1
    if pos < n and text[pos] == "\n":
        pos += 1
        while pos < n and text[pos] in (" ", "\t"):
            pos += 1
    if pos >= n:
        return None

    dest_limit = min(n, pos + 4096)
    if text[pos] == "<":
        j = pos + 1
        gt = -1
        while j < dest_limit and text[j] not in ("\r", "\n"):
            if text[j] == "\\" and j + 1 < dest_limit and text[j + 1] not in ("\r", "\n"):
                j += 2
                continue
            if text[j] == "<":
                return None
            if text[j] == ">":
                gt = j
                break
            j += 1
        if gt == -1:
            return None
        close_paren = _skip_optional_title_and_close_paren(text, gt + 1, dest_limit)
        if close_paren == -1:
            return None
        return close_paren + 1, label, text[pos + 1 : gt].strip()

    # Standard CommonMark bare destination (non-whitespace, balanced parens)
    j = pos
    paren_depth = 0
    valid_bare = True
    while j < dest_limit:
        ch = text[j]
        if ch in (" ", "\t", "\r", "\n"):
            break
        if ord(ch) < 0x20 or ord(ch) == 0x7F:
            valid_bare = False
            break
        if ch == "\\" and j + 1 < dest_limit and text[j + 1] not in ("\r", "\n"):
            j += 2
            continue
        if ch == "(":
            paren_depth += 1
            if paren_depth > 32:
                valid_bare = False
                break
        elif ch == ")":
            if paren_depth == 0:
                return j + 1, label, text[pos:j].strip()
            paren_depth -= 1
        j += 1

    if valid_bare and paren_depth == 0 and j > pos:
        close_paren = _skip_optional_title_and_close_paren(text, j, dest_limit)
        if close_paren != -1:
            return close_paren + 1, label, text[pos:j].strip()

    # Single-line fallback for bare destinations with unescaped spaces (matches gateway)
    line_nl = text.find("\n", pos)
    line_end = dest_limit if line_nl == -1 else min(dest_limit, line_nl)
    j = pos
    paren_depth = 0
    close_paren = -1
    while j < line_end:
        ch = text[j]
        if ch == "\\" and j + 1 < line_end:
            j += 2
            continue
        if ch in ('"', "'") and j > pos and text[j - 1] in (" ", "\t"):
            q = j + 1
            closed = False
            while q < line_end:
                if text[q] == "\\" and q + 1 < line_end:
                    q += 2
                    continue
                if text[q] == ch:
                    q += 1
                    closed = True
                    break
                q += 1
            j = q if closed else j + 1
            continue
        if ch == "(":
            paren_depth += 1
        elif ch == ")":
            if paren_depth == 0:
                close_paren = j
                break
            paren_depth -= 1
        j += 1
    if close_paren == -1:
        return None
    raw_inner = text[pos:close_paren].strip()
    dest = re.sub(
        r'[ \t]+(?:"[^"\n]{0,512}"|\'[^\'\n]{0,512}\')$', "", raw_inner
    ).strip()
    if not dest:
        return None
    return close_paren + 1, label, dest


def _parse_md_ref_link_at(
    text: str,
    start: int,
    definitions: Mapping[str, dict[str, Any]],
) -> tuple[int, str, str] | None:
    """Parse ``[label][ref]``, ``[label][]``, or ``[label]`` (and image variants) when defined."""
    n = len(text)
    is_image = text[start] == "!"
    bracket_open = start + 1 if is_image else start
    if bracket_open >= n or text[bracket_open] != "[":
        return None
    label_limit = min(n, bracket_open + 1 + 1024)
    bracket_close = _find_md_bracket_close(text, bracket_open, label_limit)
    if bracket_close == -1:
        return None
    after = bracket_close + 1
    if after < n and text[after] in ("(", ":"):
        return None
    label = text[bracket_open + 1 : bracket_close]

    if after < n and text[after] == "[":
        ref_limit = min(n, after + 1 + 999)
        j = after + 1
        ref_close = -1
        while j < ref_limit:
            ch = text[j]
            if ch == "\\" and j + 1 < ref_limit:
                j += 2
                continue
            if ch == "[":
                break
            if ch == "]":
                ref_close = j
                break
            if ch == "\n":
                nxt = j + 1
                while nxt < ref_limit and text[nxt] in (" ", "\t"):
                    nxt += 1
                if nxt < ref_limit and text[nxt] in ("\r", "\n"):
                    break
            j += 1
        if ref_close != -1:
            ref_raw = text[after + 1 : ref_close]
            key = _normalize_md_ref_key(label if ref_raw == "" else ref_raw)
            if key and key in definitions:
                return ref_close + 1, label, key

    shortcut_key = _normalize_md_ref_key(label)
    if shortcut_key and shortcut_key in definitions:
        return after, label, shortcut_key
    return None


def _normalize_md_ref_key(raw_label: str) -> str:
    return re.sub(r"\s+", " ", raw_label.strip()).lower()


def _parse_md_title_at(text: str, pos: int, limit: int) -> int:
    """Parse a CommonMark link title (`"..."`, `'...'`, or `(...)`) starting at ``pos``.

    Returns the index immediately after the closing delimiter, or ``-1`` if invalid.
    """
    if pos >= limit:
        return -1
    opener = text[pos]
    if opener == '"':
        closer = '"'
    elif opener == "'":
        closer = "'"
    elif opener == "(":
        closer = ")"
    else:
        return -1
    i = pos + 1
    while i < limit:
        ch = text[i]
        if ch == "\\" and i + 1 < limit:
            i += 2
            continue
        if opener == "(" and ch == "(":
            return -1
        if ch == closer:
            return i + 1
        if ch == "\n":
            # Reject blank lines inside a title
            nxt = i + 1
            while nxt < limit and text[nxt] in (" ", "\t"):
                nxt += 1
            if nxt < limit and text[nxt] in ("\r", "\n"):
                return -1
        i += 1
    return -1


def _find_md_definitions(segment: str) -> list[dict[str, Any]]:
    """Scan CommonMark link reference definitions (single-line and multi-line) in ``segment``.

    Protects full definitions from prose bare-path rewriting and supports:
    - `[ref]: /home/workspace/results/Q3%20report.md`
    - `[ref]: </home/workspace/results/Q3 report.md> "Title"`
    - `[ref]:\\n  /home/workspace/results/Q3%20report.md\\n  "Title"`
    """
    defs: list[dict[str, Any]] = []
    n = len(segment)
    pos = 0
    while pos < n:
        line_start = pos
        line_nl = segment.find("\n", pos)
        next_line = n if line_nl == -1 else line_nl + 1

        # 0-3 leading spaces/tabs before `[`
        i = line_start
        indent = 0
        while i < n and segment[i] in (" ", "\t") and indent < 3:
            i += 1
            indent += 1
        if i >= n or segment[i] != "[":
            pos = next_line
            continue

        # Parse `[label]:` (no unescaped `[`, no blank lines, max 999 chars)
        label_start = i + 1
        j = label_start
        label_end = -1
        label_limit = min(n, label_start + 999)
        while j < label_limit:
            ch = segment[j]
            if ch == "\\" and j + 1 < label_limit:
                j += 2
                continue
            if ch == "[":
                break
            if ch == "]":
                label_end = j
                break
            if ch == "\n":
                nxt = j + 1
                while nxt < label_limit and segment[nxt] in (" ", "\t"):
                    nxt += 1
                if nxt < label_limit and segment[nxt] in ("\r", "\n"):
                    break
            j += 1
        if label_end == -1 or label_end + 1 >= n or segment[label_end + 1] != ":":
            pos = next_line
            continue
        raw_label = segment[label_start:label_end]
        key = _normalize_md_ref_key(raw_label)
        if not key:
            pos = next_line
            continue

        # Skip optional spaces/tabs and at most one newline after `:`
        k = label_end + 2
        while k < n and segment[k] in (" ", "\t"):
            k += 1
        if k < n and segment[k] == "\r":
            k += 1
        if k < n and segment[k] == "\n":
            k += 1
            while k < n and segment[k] in (" ", "\t"):
                k += 1
        if k >= n or segment[k] in ("\r", "\n"):
            pos = next_line
            continue

        # Parse destination: either `<...>` (allows spaces) or bare non-whitespace with balanced parens
        if segment[k] == "<":
            d = k + 1
            gt = -1
            while d < n and segment[d] not in ("\r", "\n"):
                if segment[d] == "\\" and d + 1 < n and segment[d + 1] not in ("\r", "\n"):
                    d += 2
                    continue
                if segment[d] == "<":
                    break
                if segment[d] == ">":
                    gt = d
                    break
                d += 1
            if gt == -1:
                pos = next_line
                continue
            url = segment[k + 1 : gt].strip()
            after_dest = gt + 1
        else:
            d = k
            paren_depth = 0
            valid_bare = True
            while d < n:
                ch = segment[d]
                if ch in (" ", "\t", "\r", "\n"):
                    break
                if ord(ch) < 0x20 or ord(ch) == 0x7F:
                    valid_bare = False
                    break
                if ch == "\\" and d + 1 < n and segment[d + 1] not in ("\r", "\n"):
                    d += 2
                    continue
                if ch == "(":
                    paren_depth += 1
                    if paren_depth > 32:
                        valid_bare = False
                        break
                elif ch == ")":
                    if paren_depth == 0:
                        valid_bare = False
                        break
                    paren_depth -= 1
                d += 1
            if not valid_bare or paren_depth != 0 or d == k:
                pos = next_line
                continue
            url = segment[k:d].strip()
            after_dest = d

        if not url:
            pos = next_line
            continue

        # Trailing horizontal whitespace after destination
        t = after_dest
        while t < n and segment[t] in (" ", "\t"):
            t += 1

        def_end: int | None = None
        end_with_nl: int | None = None

        if t == n or segment[t] in ("\r", "\n"):
            # Destination finishes on its own line; optionally consume a following title-only line
            dest_line_end = t
            dest_end_with_nl = t
            if dest_end_with_nl < n and segment[dest_end_with_nl] == "\r":
                dest_end_with_nl += 1
            if dest_end_with_nl < n and segment[dest_end_with_nl] == "\n":
                dest_end_with_nl += 1
            def_end = dest_line_end
            end_with_nl = dest_end_with_nl

            # Probe optional next-line title
            if dest_end_with_nl < n:
                p = dest_end_with_nl
                while p < n and segment[p] in (" ", "\t"):
                    p += 1
                if p < n and segment[p] in ('"', "'", "("):
                    title_close = _parse_md_title_at(segment, p, n)
                    if title_close != -1:
                        q = title_close
                        while q < n and segment[q] in (" ", "\t"):
                            q += 1
                        if q == n or segment[q] in ("\r", "\n"):
                            def_end = q
                            end_with_nl = q
                            if end_with_nl < n and segment[end_with_nl] == "\r":
                                end_with_nl += 1
                            if end_with_nl < n and segment[end_with_nl] == "\n":
                                end_with_nl += 1
        elif t > after_dest and segment[t] in ('"', "'", "("):
            # Optional same-line title: must be followed only by whitespace until EOL
            title_close = _parse_md_title_at(segment, t, n)
            if title_close != -1:
                q = title_close
                while q < n and segment[q] in (" ", "\t"):
                    q += 1
                if q == n or segment[q] in ("\r", "\n"):
                    def_end = q
                    end_with_nl = q
                    if end_with_nl < n and segment[end_with_nl] == "\r":
                        end_with_nl += 1
                    if end_with_nl < n and segment[end_with_nl] == "\n":
                        end_with_nl += 1

        if def_end is None or end_with_nl is None:
            pos = next_line
            continue

        defs.append(
            {
                "start": line_start,
                "end": def_end,
                "end_with_nl": end_with_nl,
                "label": raw_label.strip(),
                "key": key,
                "url": url,
                "classification": classify_external_workspace_destination(url),
            }
        )
        pos = end_with_nl

    return defs


def _rewrite_bare_sandbox_paths_in_prose(
    prose: str,
    *,
    public_base: str | None,
    thread_id: str | None,
    workspace_id: str | None,
    fallback_mode: str = "hint",
    rewritten_links: set[str] | None = None,
) -> str:
    """Rewrite bare absolute sandbox paths in plain prose (guaranteed outside code & links)."""
    if not prose:
        return prose
    pieces: list[str] = []
    cursor = 0
    for m in _WS_BARE_SANDBOX_PREFIX_RE.finditer(prose):
        start = m.start()
        if start < cursor:
            continue
        if start > 0 and _WS_BARE_PRECEDING_BLOCK_RE.match(prose[start - 1]):
            continue
        end = m.end()
        while end < len(prose) and not re.match(
            r"[\s<>\"'`()\[\]{}，。；：、！？（）【】《》「」『』“”‘’]", prose[end]
        ):
            end += 1
        candidate = prose[start:end].rstrip(".,;:!?")
        cand_end = start + len(candidate)
        cls = classify_external_workspace_destination(candidate)
        if cls["kind"] != "workspace_file":
            continue
        pieces.append(prose[cursor:start])
        pieces.append(
            _format_ws_file_replacement(
                cls["display_path"],
                cls,
                public_base=public_base,
                thread_id=thread_id,
                workspace_id=workspace_id,
                fallback_mode=fallback_mode,
                rewritten_links=rewritten_links,
            )
        )
        cursor = cand_end
    if cursor == 0:
        return prose
    pieces.append(prose[cursor:])
    return "".join(pieces)


def _rewrite_plain_prose_segment(
    segment: str,
    *,
    definitions: Mapping[str, dict[str, Any]],
    used_ref_ids: set[str],
    public_base: str | None,
    thread_id: str | None,
    workspace_id: str | None,
    fallback_mode: str = "hint",
    rewritten_links: set[str] | None = None,
) -> str:
    """Recognize inline code, full inline links, and reference links before scanning bare paths."""
    if not segment:
        return segment
    out_parts: list[str] = []
    n = len(segment)
    i = 0
    prose_start = 0

    def _flush_prose(until: int) -> None:
        if until > prose_start:
            out_parts.append(
                _rewrite_bare_sandbox_paths_in_prose(
                    segment[prose_start:until],
                    public_base=public_base,
                    thread_id=thread_id,
                    workspace_id=workspace_id,
                    fallback_mode=fallback_mode,
                    rewritten_links=rewritten_links,
                )
            )

    while i < n:
        ch = segment[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "`":
            j = i
            while j < n and segment[j] == "`":
                j += 1
            run = j - i
            close = _find_closing_backtick_run(segment, j, run, n)
            if close != -1:
                _flush_prose(i)
                out_parts.append(segment[i : close + run])
                i = close + run
                prose_start = i
                continue
            i = j
            continue
        if ch == "[" or (ch == "!" and i + 1 < n and segment[i + 1] == "["):
            inline_parsed = _parse_md_inline_link_at(segment, i)
            if inline_parsed is not None:
                link_end, label, dest = inline_parsed
                _flush_prose(i)
                cls = classify_external_workspace_destination(dest)
                if cls["kind"] == "keep":
                    out_parts.append(segment[i:link_end])
                elif cls["kind"] == "local_preview":
                    out_parts.append(label)
                else:
                    out_parts.append(
                        _format_ws_file_replacement(
                            label,
                            cls,
                            public_base=public_base,
                            thread_id=thread_id,
                            workspace_id=workspace_id,
                            fallback_mode=fallback_mode,
                            rewritten_links=rewritten_links,
                        )
                    )
                i = link_end
                prose_start = i
                continue
            if definitions:
                ref_parsed = _parse_md_ref_link_at(segment, i, definitions)
                if ref_parsed is not None:
                    ref_end, label, key = ref_parsed
                    _flush_prose(i)
                    info = definitions[key]
                    cls = info["classification"]
                    if cls["kind"] == "keep":
                        out_parts.append(segment[i:ref_end])
                    else:
                        used_ref_ids.add(key)
                        if cls["kind"] == "local_preview":
                            out_parts.append(label)
                        else:
                            out_parts.append(
                                _format_ws_file_replacement(
                                    label,
                                    cls,
                                    public_base=public_base,
                                    thread_id=thread_id,
                                    workspace_id=workspace_id,
                                    fallback_mode=fallback_mode,
                                    rewritten_links=rewritten_links,
                                )
                            )
                    i = ref_end
                    prose_start = i
                    continue
        i += 1

    _flush_prose(n)
    return "".join(out_parts)


def _rewrite_workspace_links_for_external_with_links(
    text: str,
    *,
    public_base: str | None = None,
    thread_id: str | None = None,
    workspace_id: str | None = None,
    fallback_mode: str = "hint",
) -> tuple[str, set[str]]:
    """Rewrite sandbox/workspace links and return ``(rewritten_text, generated_deep_links)``."""
    rewritten_links: set[str] = set()
    if not text:
        return text, rewritten_links
    if public_base is None:
        from src.dalton.settings import get_dalton_public_app_url

        resolved_base = normalize_public_web_base_url(get_dalton_public_app_url())
    else:
        resolved_base = normalize_public_web_base_url(public_base)

    segments = _split_fenced_code_spans(text)
    definitions: dict[str, dict[str, Any]] = {}
    # Pass 1: split prose segments around full Markdown reference definitions so
    # bare-path rewriting NEVER mutates definition lines before expansion/removal.
    tokens: list[tuple[str, Any]] = []
    for is_code, seg in segments:
        if is_code:
            tokens.append(("code", seg))
            continue
        seg_defs = _find_md_definitions(seg)
        if not seg_defs:
            tokens.append(("gap", seg))
            continue
        cursor = 0
        for d in seg_defs:
            if d["start"] > cursor:
                tokens.append(("gap", seg[cursor : d["start"]]))
            key = d["key"]
            is_primary = key not in definitions
            if is_primary:
                definitions[key] = d
            tokens.append(
                (
                    "def",
                    {
                        "info": d,
                        "is_primary": is_primary,
                        "raw_body": seg[d["start"] : d["end"]],
                        "trailing_nl": seg[d["end"] : d["end_with_nl"]],
                    },
                )
            )
            cursor = d["end_with_nl"]
        if cursor < len(seg):
            tokens.append(("gap", seg[cursor:]))

    # Pass 2: rewrite only non-code, non-definition prose gaps
    used_ref_ids: set[str] = set()
    rewritten_tokens: list[tuple[str, Any]] = []
    for kind, payload in tokens:
        if kind == "gap":
            rewritten_tokens.append(
                (
                    "gap",
                    _rewrite_plain_prose_segment(
                        payload,
                        definitions=definitions,
                        used_ref_ids=used_ref_ids,
                        public_base=resolved_base,
                        thread_id=thread_id,
                        workspace_id=workspace_id,
                        fallback_mode=fallback_mode,
                        rewritten_links=rewritten_links,
                    ),
                )
            )
        else:
            rewritten_tokens.append((kind, payload))

    if not definitions:
        return (
            "".join(payload for _, payload in rewritten_tokens if isinstance(payload, str)),
            rewritten_links,
        )

    # Pass 3: remove expanded definitions at their original positions or rewrite unreferenced ones
    final_parts: list[str] = []
    total_tokens = len(rewritten_tokens)
    for idx, (kind, payload) in enumerate(rewritten_tokens):
        if kind != "def":
            final_parts.append(payload)
            continue
        info = payload["info"]
        raw_body = payload["raw_body"]
        trailing_nl = payload["trailing_nl"]
        cls = info["classification"]
        if not payload["is_primary"] or cls["kind"] == "keep":
            final_parts.append(raw_body + trailing_nl)
            continue
        if info["key"] in used_ref_ids:
            # Remove the full definition cleanly; if it sat at EOF without a trailing
            # newline, trim the single preceding newline to match gateway AST removal.
            if not trailing_nl and idx == total_tokens - 1:
                for p_idx in range(len(final_parts) - 1, -1, -1):
                    part = final_parts[p_idx]
                    if not part:
                        continue
                    if part.endswith("\r\n"):
                        final_parts[p_idx] = part[:-2]
                    elif part.endswith("\n"):
                        final_parts[p_idx] = part[:-1]
                    break
            continue
        if cls["kind"] == "local_preview":
            final_parts.append(
                re.sub(r"^https?://", "", info["url"], flags=re.IGNORECASE) + trailing_nl
            )
            continue
        rep = _format_ws_file_replacement(
            info["label"],
            cls,
            public_base=resolved_base,
            thread_id=thread_id,
            workspace_id=workspace_id,
            fallback_mode=fallback_mode,
            rewritten_links=rewritten_links,
        )
        final_parts.append(rep + trailing_nl)

    return "".join(final_parts), rewritten_links


def rewrite_workspace_links_for_external(
    text: str,
    *,
    public_base: str | None = None,
    thread_id: str | None = None,
    workspace_id: str | None = None,
    fallback_mode: str = "hint",
) -> str:
    """Rewrite sandbox/workspace links into web deep links (or plain hints) for external channels."""
    rewritten, _ = _rewrite_workspace_links_for_external_with_links(
        text,
        public_base=public_base,
        thread_id=thread_id,
        workspace_id=workspace_id,
        fallback_mode=fallback_mode,
    )
    return rewritten


def _visible_markdown_len(
    text: str,
    *,
    rewritten_links: set[str] | frozenset[str] | None = None,
) -> int:
    """Count characters for summary/card budgets.

    When ``rewritten_links`` is provided, only workspace deep links generated by
    ``rewrite_workspace_links_for_external`` are measured by visible label length,
    preserving raw length measurement for ordinary ``http(s)`` links and plain text.
    """
    if rewritten_links is None:
        return len(_MD_LINK_RE.sub(lambda m: m.group(2), text))
    if not rewritten_links:
        return len(text)
    return len(
        _MD_LINK_RE.sub(
            lambda m: m.group(2) if m.group(0) in rewritten_links else m.group(0),
            text,
        )
    )


def _strip_non_http_markdown_links(text: str) -> str:
    """Keep http(s) links, expand ``/monitors/...`` links to the configured public URL (or title + path), and strip other relative/local links."""
    from src.dalton.settings import get_dalton_public_app_url

    public_base = get_dalton_public_app_url()

    def _replace(match: re.Match[str]) -> str:
        bang, label, target = (
            match.group(1),
            match.group(2),
            match.group(3).strip(),
        )
        if not bang and re.match(r"^https?://", target, re.IGNORECASE):
            return match.group(0)
        if not bang and target.startswith("/monitors/"):
            if public_base:
                return f"[{label}]({public_base}{target})"
            clean_label = _unescape_markdown_label(label)
            return f"{clean_label} ({target})"
        return label

    return _MD_LINK_RE.sub(_replace, text)


def _link_spans_in_line(line: str) -> list[tuple[int, int]]:
    return [(m.start(), m.end()) for m in _MD_LINK_RE.finditer(line)]


def _is_sentence_end_punct(
    line: str,
    idx: int,
    link_spans: Sequence[tuple[int, int]] | None = None,
) -> bool:
    if idx < 0 or idx >= len(line):
        return False
    spans = _link_spans_in_line(line) if link_spans is None else link_spans
    if any(start <= idx < end for start, end in spans):
        return False
    ch = line[idx]
    if ch in _CJK_SENTENCE_END_PUNCT:
        return True
    if ch in _ASCII_SENTENCE_END_PUNCT:
        if ch == "." and (
            (idx > 0 and line[idx - 1] == ".")
            or (idx + 1 < len(line) and line[idx + 1] == ".")
            or bool(re.fullmatch(r"\d+", line[:idx].strip()))
        ):
            return False
        return idx + 1 == len(line) or line[idx + 1].isspace()
    return False


def _keep_excerpt_last_line(line: str) -> bool:
    stripped = line.rstrip()
    if not stripped:
        return False
    if stripped.endswith("**"):
        return True
    if _is_sentence_end_punct(stripped, len(stripped) - 1):
        return True
    return stripped[-1] in _EXCERPT_VALID_CLOSERS


def _is_standalone_bold_subheading(line: str) -> bool:
    stripped = line.strip()
    if "\n" in stripped or not stripped.startswith("**") or stripped.endswith("…"):
        return False
    close_idx = stripped.find("**", 2)
    if close_idx == -1:
        return False
    inner = stripped[2:close_idx].strip()
    if not inner or _is_sentence_end_punct(inner, len(inner) - 1):
        return False
    rest = stripped[close_idx + 2 :].rstrip()
    while rest.endswith("**"):
        rest = rest[:-2].rstrip()
    rest = rest.strip()
    if not rest:
        return True
    return not _is_sentence_end_punct(rest, len(rest) - 1)


def _has_odd_bold_outside_links(text: str) -> bool:
    without_links = _MD_LINK_RE.sub("", text)
    return without_links.count("**") % 2 == 1


def _truncate_line_at_punct(
    line: str,
    max_chars: int,
    *,
    rewritten_links: set[str] | frozenset[str] = frozenset(),
) -> str:
    if max_chars <= 1:
        return ""
    spans = _link_spans_in_line(line)
    for idx in range(len(line) - 1, -1, -1):
        if _is_sentence_end_punct(line, idx, spans):
            prefix = line[: idx + 1]
            suffix = "**…" if _has_odd_bold_outside_links(prefix) else "…"
            if (
                _visible_markdown_len(prefix, rewritten_links=rewritten_links)
                + len(suffix)
                <= max_chars
            ):
                return f"{prefix}{suffix}"
    return ""


def _parse_section_blocks(raw_lines: Sequence[str]) -> list[tuple[str, list[str]]]:
    blocks: list[tuple[str, list[str]]] = []
    current_kind: str | None = None
    current_items: list[str] = []

    def _flush() -> None:
        nonlocal current_kind, current_items
        if current_kind is not None and current_items:
            blocks.append((current_kind, current_items))
        current_kind = None
        current_items = []

    for raw_line in raw_lines:
        stripped = raw_line.strip()
        if not stripped:
            _flush()
            continue
        if stripped.startswith("|"):
            if current_kind != "table":
                _flush()
                current_kind = "table"
            current_items.append(stripped)
        elif _LIST_ITEM_RE.match(raw_line):
            if current_kind != "list":
                _flush()
                current_kind = "list"
            current_items.append(stripped)
        elif current_kind == "list" and raw_line[:1].isspace():
            current_items[-1] = f"{current_items[-1]}\n{stripped}"
        else:
            if current_kind != "other":
                _flush()
                current_kind = "other"
            current_items.append(stripped)

    _flush()
    return blocks


def _truncate_section_body(
    raw_body: str | Sequence[str],
    *,
    max_chars: int = MAX_CARD_SECTION_CHARS,
    rewritten_links: set[str] | frozenset[str] = frozenset(),
) -> str:
    """Truncate a section body block-by-block up to ``max_chars``."""
    if max_chars <= 0:
        return ""
    if isinstance(raw_body, str):
        raw_lines = raw_body.splitlines()
    else:
        raw_lines = [str(ln) for ln in raw_body]
    blocks = _parse_section_blocks(raw_lines)
    if not blocks:
        return ""

    kept_blocks: list[list[str]] = []
    used = 0
    idx = 0
    while idx < len(blocks):
        kind, items = blocks[idx]
        sep = 1 if kept_blocks else 0

        if (
            kind == "other"
            and len(items) == 1
            and items[0].endswith(("：", ":"))
            and idx + 1 < len(blocks)
            and blocks[idx + 1][0] == "list"
            and blocks[idx + 1][1]
        ):
            lead_line = items[0]
            list_items = blocks[idx + 1][1]
            first_item = list_items[0]
            pair_len = (
                _visible_markdown_len(lead_line, rewritten_links=rewritten_links)
                + 1
                + _visible_markdown_len(first_item, rewritten_links=rewritten_links)
            )
            if used + sep + pair_len > max_chars:
                break
            kept_blocks.append([lead_line])
            kept_blocks.append([first_item])
            used += sep + pair_len
            stopped = False
            for item in list_items[1:]:
                item_len = _visible_markdown_len(item, rewritten_links=rewritten_links)
                if used + 1 + item_len <= max_chars:
                    kept_blocks.append([item])
                    used += 1 + item_len
                else:
                    stopped = True
                    break
            if stopped:
                break
            idx += 2
            continue

        if kind == "table":
            block_text = "\n".join(items)
            block_len = _visible_markdown_len(
                block_text, rewritten_links=rewritten_links
            )
            if used + sep + block_len <= max_chars:
                kept_blocks.append([block_text])
                used += sep + block_len
                idx += 1
                continue
            break

        if kind == "list":
            stopped = False
            for item in items:
                item_sep = 1 if kept_blocks else 0
                item_len = _visible_markdown_len(item, rewritten_links=rewritten_links)
                if used + item_sep + item_len <= max_chars:
                    kept_blocks.append([item])
                    used += item_sep + item_len
                else:
                    stopped = True
                    break
            if stopped:
                break
            idx += 1
            continue

        block_text = "\n".join(items)
        block_len = _visible_markdown_len(block_text, rewritten_links=rewritten_links)
        if used + sep + block_len <= max_chars:
            kept_blocks.append(list(items))
            used += sep + block_len
            idx += 1
            continue
        if not kept_blocks:
            truncated = _truncate_line_at_punct(
                block_text,
                max_chars,
                rewritten_links=rewritten_links,
            )
            if truncated:
                kept_blocks.append([truncated])
        break

    while (
        kept_blocks
        and len(kept_blocks[-1]) == 1
        and not kept_blocks[-1][0].rstrip().endswith("…")
        and _is_standalone_bold_subheading(kept_blocks[-1][0])
    ):
        kept_blocks.pop()

    return "\n".join(line for block in kept_blocks for line in block)


def extract_summary_lines(
    text: str | None,
    *,
    min_lines: int = 3,
    max_lines: int = 6,
    max_chars: int = MAX_CARD_SECTION_CHARS,
    thread_id: str | None = None,
    workspace_id: str | None = None,
    public_base: str | None = None,
) -> list[str]:
    """Extract 3-6 summary lines from the start of ``text``."""
    _ = min_lines
    if not text or not str(text).strip() or max_chars <= 0:
        return []

    rewritten, rewritten_links = _rewrite_workspace_links_for_external_with_links(
        str(text).strip(),
        public_base=public_base,
        thread_id=thread_id,
        workspace_id=workspace_id,
        fallback_mode="label",
    )
    cleaned = _strip_non_http_markdown_links(rewritten)
    candidates: list[str] = []
    for line in cleaned.splitlines():
        spans = _link_spans_in_line(line)
        start = 0
        if not any(_is_sentence_end_punct(line, i, spans) for i in range(len(line))):
            # A line with no sentence end (a list item, a heading) is a whole unit.
            if line.strip():
                candidates.append(line.strip())
            continue
        for idx in range(len(line)):
            if _is_sentence_end_punct(line, idx, spans) and not (
                idx + 1 < len(line) and _is_sentence_end_punct(line, idx + 1, spans)
            ):
                piece = line[start : idx + 1].strip()
                if piece:
                    candidates.append(piece)
                start = idx + 1

    selected: list[str] = []
    total_chars = 0
    for item in candidates:
        if len(selected) >= max_lines:
            break
        visible_len = _visible_markdown_len(item, rewritten_links=rewritten_links)
        if total_chars + visible_len > max_chars:
            break
        selected.append(item)
        total_chars += visible_len
    return selected


VERDICT_WORD_LABEL_ZH: dict[str, str] = {
    "NO_CHANGE": "维持原看法",
    "THESIS_STRENGTHENED": "原看法增强",
    "THESIS_WEAKENED": "原看法削弱",
    "THESIS_BROKEN": "原看法失效",
    "NEW_THESIS": "形成新看法",
}


PORTFOLIO_SCOPE_CATEGORIES: frozenset[str] = frozenset(
    {"director_weekly", "earnings_calendar"}
)


def _display_scope(classification: NotifyClassification) -> str:
    """Render ``Home`` as ``全组合`` only for portfolio-wide review tasks."""
    cleaned = (classification.scope or "").strip()
    if (
        classification.category in PORTFOLIO_SCOPE_CATEGORIES
        and cleaned.lower() == "home"
    ):
        return "全组合"
    return cleaned


def verdict_label_zh(verdict_word: str | None) -> str:
    """The verdict as readers see it: the internal enum never reaches a message."""
    cleaned = (verdict_word or "").strip()
    return VERDICT_WORD_LABEL_ZH.get(cleaned.upper(), cleaned)


def format_notify_message(
    classification: NotifyClassification,
    *,
    verdict_word: str | None = None,
    final_text: str | None = None,
    thread_id: str | None = None,
    workspace_id: str | None = None,
    frontend_base_url: str | None = None,
    max_summary_chars: int = MAX_CARD_SECTION_CHARS,
    title_override: str | None = None,
) -> str:
    """Format the Chinese plain-text notification message (used for Discord DMs)."""
    display_scope = _display_scope(classification)
    headline = (
        f"{display_scope} · {title_override}"
        if title_override
        else f"{display_scope} · {classification.label_zh}"
    )
    lines: list[str] = [headline]

    cleaned_word = verdict_label_zh(verdict_word)
    if cleaned_word:
        lines.append(f"结论：{cleaned_word}")

    resolved_base = (
        get_dalton_frontend_url()
        if frontend_base_url is None
        else str(frontend_base_url).strip().rstrip("/")
    )
    summary_lines = extract_summary_lines(
        final_text,
        min_lines=3,
        max_lines=6,
        max_chars=max_summary_chars,
        thread_id=thread_id,
        workspace_id=workspace_id,
        public_base=frontend_base_url,
    )
    lines.extend(summary_lines)

    cleaned_tid = (thread_id or "").strip()
    if resolved_base and cleaned_tid:
        lines.append(f"{resolved_base}/chat/t/{cleaned_tid}")

    return "\n".join(lines)


def map_verdict_to_header_template(verdict_word: str | None) -> str:
    """Map verdict word to Feishu Card 2.0 header template color."""
    cleaned = (verdict_word or "").strip().upper()
    if not cleaned:
        return "indigo"
    return VERDICT_TEMPLATE_MAP.get(cleaned, "indigo")


def map_category_to_business_tag(category: str) -> tuple[str, str]:
    """Return ``(tag_label, tag_color)`` for a pushable automation category."""
    return CATEGORY_BUSINESS_TAG_MAP.get(category, ("研究", "indigo"))


def _normalize_card_section_name(raw_heading: str) -> str | None:
    cleaned = re.sub(r"^[📝📌🔍💡\s]+", "", raw_heading.strip())
    if cleaned in ("结论", "核心结论", "总结"):
        return "结论"
    if cleaned in ("要点", "核心要点", "关键变化"):
        return "要点"
    if cleaned in ("下一步", "下一步验证", "后续验证", "待验证", "下一步观察"):
        return "下一步验证"
    if cleaned in ("来源", "信源", "数据源", "信源与数据口径"):
        return "来源"
    return None


def extract_card_sections(
    final_text: str | None,
    *,
    classification: NotifyClassification | None = None,
    max_summary_chars: int = MAX_CARD_SECTION_CHARS,
    max_total_chars: int = MAX_CARD_TOTAL_BODY_CHARS,
    is_excerpt: bool = False,
    thread_id: str | None = None,
    workspace_id: str | None = None,
    public_base: str | None = None,
) -> list[tuple[str, str]]:
    """Extract structured ``(section_title, section_body)`` pairs for Feishu Card 2.0 body."""
    _ = classification
    if (
        not final_text
        or not str(final_text).strip()
        or max_summary_chars <= 0
        or max_total_chars <= 0
    ):
        return []

    rewritten_text, rewritten_links = _rewrite_workspace_links_for_external_with_links(
        str(final_text).strip(),
        public_base=public_base,
        thread_id=thread_id,
        workspace_id=workspace_id,
        fallback_mode="label",
    )
    cleaned_text = _strip_non_http_markdown_links(rewritten_text)
    raw_lines = cleaned_text.splitlines()
    while raw_lines and not raw_lines[-1].strip():
        raw_lines.pop()
    if is_excerpt and raw_lines and not _keep_excerpt_last_line(raw_lines[-1].strip()):
        raw_lines.pop()
        while raw_lines and not raw_lines[-1].strip():
            raw_lines.pop()
    if not raw_lines:
        return []

    buckets: dict[str, list[str]] = {}
    pre_heading_lines: list[str] = []
    current_key: str | None = None
    for raw_line in raw_lines:
        m = _SECTION_HEADING_RE.match(raw_line)
        if m:
            norm = _normalize_card_section_name(m.group(1))
            if norm is not None:
                current_key = norm
                if norm not in buckets:
                    buckets[norm] = []
                continue
        if current_key is not None:
            buckets[current_key].append(raw_line)
        else:
            pre_heading_lines.append(raw_line)

    canonical_order = ("结论", "要点", "下一步验证", "来源")
    if buckets:
        if any(ln.strip() for ln in pre_heading_lines):
            buckets["结论"] = [*pre_heading_lines, "", *buckets.get("结论", [])]
        section_pairs = [
            (key, buckets[key])
            for key in canonical_order
            if any(ln.strip() for ln in (buckets.get(key) or []))
        ]
    else:
        section_pairs = [("结论", raw_lines)]

    result: list[tuple[str, str]] = []
    total_used = 0
    for key, sec_lines in section_pairs:
        remaining = max_total_chars - total_used
        if remaining <= 0:
            break
        sec_cap = min(max_summary_chars, remaining)
        truncated = _truncate_section_body(
            sec_lines,
            max_chars=sec_cap,
            rewritten_links=rewritten_links,
        )
        if truncated:
            result.append((key, truncated))
            total_used += _visible_markdown_len(
                truncated, rewritten_links=rewritten_links
            )
    return result


# Personal-card-only display titles for card body sections (input parsing stays unchanged).
CARD_SECTION_DISPLAY_TITLE_ZH: dict[str, str] = {
    "下一步验证": "下一步关注",
}


def build_feishu_notify_card(
    classification: NotifyClassification,
    *,
    verdict_word: str | None = None,
    final_text: str | None = None,
    thread_id: str | None = None,
    workspace_id: str | None = None,
    frontend_base_url: str | None = None,
    timestamp_str: str | None = None,
    max_summary_chars: int = MAX_CARD_SECTION_CHARS,
    max_total_chars: int = MAX_CARD_TOTAL_BODY_CHARS,
    is_excerpt: bool = False,
    title_override: str | None = None,
) -> dict[str, Any]:
    """Build Feishu Card Schema 2.0 dictionary for a Dalton automation notification."""
    cleaned_word = verdict_label_zh(verdict_word)
    ts_label = (timestamp_str or "").strip()
    if not ts_label:
        ts_label = datetime.now(ZoneInfo(get_deployment_timezone())).strftime("%Y-%m-%d %H:%M")

    subtitle_text = (
        f"{ts_label} · 结论：{cleaned_word}" if cleaned_word else ts_label
    )
    tag_text, tag_color = map_category_to_business_tag(classification.category)
    display_scope = _display_scope(classification)
    headline = (
        f"{display_scope} · {title_override}"
        if title_override
        else f"{display_scope} · {classification.label_zh}"
    )

    header: dict[str, Any] = {
        "title": {
            "tag": "plain_text",
            "content": headline,
        },
        "subtitle": {
            "tag": "plain_text",
            "content": subtitle_text,
        },
        "template": map_verdict_to_header_template(verdict_word),
        "text_tag_list": [
            {
                "tag": "text_tag",
                "text": {"tag": "plain_text", "content": tag_text},
                "color": tag_color,
            }
        ],
    }

    sections = extract_card_sections(
        final_text,
        classification=classification,
        max_summary_chars=max_summary_chars,
        max_total_chars=max_total_chars,
        is_excerpt=is_excerpt,
        thread_id=thread_id,
        workspace_id=workspace_id,
        public_base=frontend_base_url,
    )
    elements: list[dict[str, Any]] = []
    for sec_title, sec_body in sections:
        if sec_title == "来源":
            if elements and elements[-1].get("tag") != "hr":
                elements.append({"tag": "hr"})
            notation_lines = [
                f"<font color='grey'>{line}</font>" if line.strip() else ""
                for line in f"**来源**\n{sec_body}".splitlines()
            ]
            elements.append(
                {
                    "tag": "markdown",
                    "text_size": "notation",
                    "content": "\n".join(notation_lines),
                }
            )
        else:
            if elements and elements[-1].get("tag") != "hr":
                elements.append({"tag": "hr"})
            display_title = CARD_SECTION_DISPLAY_TITLE_ZH.get(sec_title, sec_title)
            elements.append(
                {
                    "tag": "markdown",
                    "content": f"**{display_title}**\n{sec_body}",
                }
            )

    resolved_base = (
        get_dalton_frontend_url()
        if frontend_base_url is None
        else str(frontend_base_url).strip().rstrip("/")
    )
    cleaned_tid = (thread_id or "").strip()
    if resolved_base and cleaned_tid:
        if elements and elements[-1].get("tag") != "hr":
            elements.append({"tag": "hr"})
        target_url = f"{resolved_base}/chat/t/{cleaned_tid}"
        elements.append(
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": "查看完整内容"},
                "type": "primary",
                "behaviors": [{"type": "open_url", "default_url": target_url}],
            }
        )

    return {
        "schema": "2.0",
        "config": {
            "wide_screen_mode": True,
            "update_multi": True,
        },
        "header": header,
        "body": {
            "direction": "vertical",
            "vertical_spacing": "8px",
            "elements": elements,
        },
    }


def _split_target_channel(raw_target: str) -> tuple[str, str]:
    cleaned = (raw_target or "").strip()
    if ":" in cleaned:
        channel = cleaned.split(":", 1)[0].strip().lower()
        return (channel or "unknown", cleaned)
    return ("unknown", cleaned)


def _is_personal_dm_notify_target(raw_target: str) -> bool:
    """True when ``raw_target`` is a personal DM target (``feishu:user:``, ``discord:user:``, ``weixin:user:``)."""
    cleaned = (raw_target or "").strip()
    if not cleaned:
        return False
    parsed = parse_channel_target(cleaned)
    if parsed is not None:
        return parsed.kind == "dm"
    lowered = cleaned.lower()
    return (
        lowered.startswith("feishu:user:")
        or lowered.startswith("discord:user:")
        or lowered.startswith("weixin:user:")
        or lowered.endswith(":@me")
    )


def _is_group_notify_target(raw_target: str) -> bool:
    """True when ``raw_target`` is a group/channel target (``feishu:chat:``, ``discord:channel:``)."""
    cleaned = (raw_target or "").strip()
    if not cleaned or _is_personal_dm_notify_target(cleaned):
        return False
    parsed = parse_channel_target(cleaned)
    if parsed is not None:
        return parsed.kind == "group"
    lowered = cleaned.lower()
    if lowered.startswith("feishu:chat:") or lowered.startswith("discord:channel:"):
        return True
    return ":" in cleaned


def _build_feishu_personal_redirect_notice_card(notice_text: str) -> dict[str, Any]:
    """Build a minimal Feishu Card 2.0 notice without any private body or thread link."""
    return {
        "schema": "2.0",
        "config": {
            "wide_screen_mode": True,
            "update_multi": True,
        },
        "header": {
            "title": {
                "tag": "plain_text",
                "content": "个人日程相关结果已转至私聊",
            },
            "template": "blue",
        },
        "body": {
            "direction": "vertical",
            "vertical_spacing": "8px",
            "elements": [
                {
                    "tag": "markdown",
                    "content": notice_text,
                }
            ],
        },
    }


async def _evaluate_personal_private_delivery_target(
    *,
    row: Mapping[str, Any],
    payload: Mapping[str, Any],
    target: str,
) -> tuple[bool, str | None, bool, bool]:
    """Enforce personal-private redirect & current DM binding verification for a delivery row.

    Returns ``(allowed, skip_reason, allow_personal_dm_redirect, is_group_notice)``.
    Shared between initial settlement and retry so both apply the exact same
    redirect-to-owner-DM rule and verify the thread creator's current channel
    binding before every send attempt.
    """
    from src.dalton.services.personal_integration_guard import (
        get_thread_creator_user_id,
        is_thread_personal_private,
        verify_personal_dm_target_bound,
    )

    row_thread_id = (
        str(
            payload.get("thread_id")
            or payload.get("conversation_thread_id")
            or row.get("conversation_thread_id")
            or row.get("thread_id")
            or ""
        ).strip()
        or None
    )
    is_group_notice = bool(payload.get("personal_private_group_notice"))
    is_dm_redirect = bool(payload.get("personal_private_dm_redirect"))
    thread_is_personal_private = bool(
        row_thread_id and await is_thread_personal_private(row_thread_id)
    )
    if not (thread_is_personal_private or is_group_notice or is_dm_redirect):
        return (True, None, False, False)

    _, cleaned_tgt = _split_target_channel(target)
    if is_group_notice:
        if not _is_group_notify_target(cleaned_tgt):
            return (False, "invalid_notice_target", False, True)
        return (True, None, False, True)

    if not _is_personal_dm_notify_target(cleaned_tgt):
        return (False, "personal_integration_private_only", False, False)

    thread_creator_id = (
        await get_thread_creator_user_id(row_thread_id) if row_thread_id else None
    )
    if not thread_creator_id or not await verify_personal_dm_target_bound(
        thread_creator_id, cleaned_tgt
    ):
        return (False, "personal_dm_recipient_unverified", False, False)

    return (True, None, True, False)


def _verdict_payoff_assessment(
    verdict_row: Mapping[str, Any] | None,
) -> Mapping[str, Any] | None:
    """The run's verdict payload ``payoff_assessment``, or None when absent.

    Rows written before the field existed (and any malformed payload) read as
    "not assessed" — the NO_CHANGE push filter keeps skipping them."""
    if not isinstance(verdict_row, Mapping):
        return None
    payload = verdict_row.get("payload")
    if not isinstance(payload, Mapping):
        return None
    payoff = payload.get("payoff_assessment")
    return payoff if isinstance(payoff, Mapping) else None


# Personal-card-only headlines when verdict is NO_CHANGE but payoff_assessment.changed=true.
PERSONAL_CARD_PAYOFF_TITLE_ZH: dict[str, str] = {
    "price_crossed_band": "维持原看法，股价到了事先定好的关键价位",
    "scenario_revised": "维持原看法，三档目标价假设已重算",
    "expectations_migrated": "维持原看法，卖方一致预期或买方预期明显变化",
    "catalyst_expired": "维持原看法，催化事件已兑现、落空或过期",
    "protection_failed": "维持原看法，下行保护条件失效",
}


def _payoff_change_title(payoff: Mapping[str, Any] | None) -> str:
    """The personal-card payoff-change headline, keyed accurately by reason."""
    reason = ""
    if payoff is not None:
        reason = str(payoff.get("reason") or "")
    return PERSONAL_CARD_PAYOFF_TITLE_ZH.get(
        reason, "维持原看法，当前价格下的盈亏比变化"
    )


def _notify_route_keys(automation: Mapping[str, Any] | None) -> list[str]:
    """Route lookup keys for ``automation``, same precedence as the override keys."""
    if not isinstance(automation, Mapping) or is_excluded_automation_for_notify(
        automation
    ):
        return []
    classification = classify_automation_for_notify(automation)
    custom_key = _custom_automation_key(automation)
    if classification is None:
        return [custom_key] if custom_key else []
    report_prefix = (
        [custom_key] if (custom_key and _has_validated_report_profile(automation)) else []
    )
    # DALTON-HOOK(data-jobs): OC-1 3-level route fallback keys (§5.1 item 2)
    if classification.category == "data_task":
        return [*report_prefix, f"data:{classification.scope}", "data_task", "default"]
    id_prefix = [custom_key] if custom_key else []
    name = str(automation.get("name") or "").strip()
    return [
        *id_prefix,
        *(
            key
            for key in (
                name,
                name.lower(),
                f"category:{classification.category}",
                classification.category,
            )
            if key
        ),
    ]


async def resolve_active_dalton_weixin_targets(
    user_id: str | None,
    *,
    conn: Any = None,
) -> set[str]:
    """Return the caller's currently active ``weixin:user:<id>`` targets (empty set on DB error)."""
    cleaned_uid = str(user_id or "").strip()
    if not cleaned_uid:
        return set()
    from src.dalton.capabilities import CapabilityId, has_capability
    from src.server.database.pool import get_db_connection

    if not has_capability(CapabilityId.CHANNEL_WEIXIN):
        return set()
    try:
        async with get_db_connection(conn) as db_conn, db_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT ilink_user_id
                FROM dalton_channel_weixin_accounts
                WHERE user_id = %s
                  AND status = 'active'
                  AND ilink_user_id IS NOT NULL
                """,
                (cleaned_uid,),
            )
            rows = await cur.fetchall()
    except Exception:
        return set()
    out: set[str] = set()
    for row in rows or []:
        if isinstance(row, Mapping):
            uid = str(row.get("ilink_user_id") or "").strip()
            if uid:
                out.add(f"weixin:user:{uid}")
    return out


def resolve_notify_route_targets(
    automation: Mapping[str, Any] | None,
    routes: Mapping[str, Sequence[str]] | None,
    configured_targets: Sequence[str],
    *,
    include_chat_targets: bool = False,
    active_weixin_targets: AbstractSet[str] | None = None,
) -> list[str] | None:
    """Apply per-task routes: the routed delivery list, or ``None`` for "no route".

    ``configured_targets`` holds personal targets only, so with no route (or
    ``include_chat_targets`` false) a group is never delivered. A route's
    personal side is its intersection with the configured list (a deleted
    personal target drops out on its own, order preserved); for tasks carrying
    a validated ``report_profile`` under ``automation:<id>``, task-scoped DM
    targets in the route are preserved without requiring global
    ``dalton_notify_targets`` membership (delivery re-verifies channel
    identity bindings). When ``active_weixin_targets`` is provided, personal
    Weixin targets are delivered only if still active for the user.
    """
    if not isinstance(routes, Mapping):
        return None
    from src.dalton.llm.model_prefs import is_dalton_weixin_user_target

    is_report_profile_task = _has_validated_report_profile(automation)
    for key in _notify_route_keys(automation):
        routed = routes.get(key)
        if isinstance(routed, Sequence) and not isinstance(routed, (str, bytes)):
            configured = list(configured_targets)
            routed_list = [
                str(t).strip() for t in routed if isinstance(t, str) and t.strip()
            ]
            routed_set = set(routed_list)
            if is_report_profile_task and key.startswith("automation:"):
                personal = [t for t in routed_list if not _is_chat_target(t)]
            else:
                personal = [t for t in configured if t in routed_set]
                for t in routed_list:
                    if is_dalton_weixin_user_target(t) and t not in personal:
                        personal.append(t)
            if active_weixin_targets is not None:
                personal = [
                    t
                    for t in personal
                    if not is_dalton_weixin_user_target(t) or t in active_weixin_targets
                ]
            chat_targets = (
                [t for t in routed_list if _is_chat_target(t)]
                if include_chat_targets
                else []
            )
            return personal + chat_targets
    return None


def _is_chat_target(target: str) -> bool:
    """A route entry that is delivered with the group side, not the personal list.

    Feishu groups stay on ``is_dalton_chat_target`` so Discord channels do not
    trigger Feishu group discovery. Both still ride along when the owner is
    allowed to use non-personal route entries.
    """
    from src.dalton.llm.model_prefs import (
        is_dalton_chat_target,
        is_dalton_discord_channel_target,
    )

    return is_dalton_chat_target(target) or is_dalton_discord_channel_target(target)


async def _default_notify_admin(user_id: str | None, *, conn: Any = None) -> bool:
    from src.dalton.access_tiers import is_internal_or_admin

    return (
        await is_internal_or_admin(user_id, conn=conn)
        if conn is not None
        else await is_internal_or_admin(user_id)
    )


def _is_task_row_notify_automation(automation: Mapping[str, Any] | None) -> bool:
    """Return True when delivery config lives on the task row instead of user preferences."""
    if not isinstance(automation, Mapping):
        return False
    mode = str(automation.get("notify_storage_mode") or "").strip().lower()
    if mode == "task_row":
        return True
    scope = str(automation.get("scope") or "").strip().lower()
    return scope == "company"


async def evaluate_user_notify_eligibility(
    user_id: str | None,
    automation: Mapping[str, Any] | None,
    *,
    target: str | None = None,
    include_chat_targets: bool | None = None,
    allow_personal_dm_redirect: bool = False,
    execution_delivery: Any = None,
    execution_delivery_result: Any = None,
    conn: Any = None,
    cached: bool = True,
    resolve_enabled_fn: Callable[..., Awaitable[bool]] = resolve_dalton_notify_enabled,
    resolve_overrides_fn: Callable[..., Awaitable[dict[str, bool]]] = resolve_dalton_notify_overrides,
    resolve_targets_fn: Callable[..., Awaitable[list[str]]] = resolve_dalton_notify_targets,
    resolve_routes_fn: Callable[..., Awaitable[dict[str, list[str]]]] = resolve_dalton_notify_routes,
    is_admin_fn: Callable[..., Awaitable[bool]] | None = None,
    resolve_active_weixin_targets_fn: Callable[
        ..., Awaitable[AbstractSet[str] | None]
    ]
    | None = None,
) -> tuple[bool, str | None, list[str]]:
    """Evaluate master switch, per-task override, routes, and target configuration for ``user_id``.

    Shared by both initial settlement dispatch and retry so both paths enforce
    identical rules. Returns ``(allowed, skip_reason, effective_targets)`` where
    ``skip_reason`` is ``"toggle_off"`` or ``"target_removed"`` when ``allowed``
    is ``False``. Without a route the task reaches the owner's personal targets
    only; with one, the personal intersection plus (for an internal/admin owner)
    the route's group entries. An empty result skips as ``target_removed``.
    """
    if is_excluded_automation_for_notify(automation):
        return (False, "toggle_off", [])

    from src.dalton.notify.delivery_mutex import execution_has_upstream_delivery

    if execution_has_upstream_delivery(execution_delivery, execution_delivery_result):
        logger.info(
            "[DALTON_NOTIFY] Skipping Dalton notify for automation_id=%s name=%r: "
            "execution already registered upstream delivery",
            str(automation.get("automation_id") or "").strip() if isinstance(automation, Mapping) else "",
            str(automation.get("name") or "").strip() if isinstance(automation, Mapping) else "",
        )
        return (False, "held_delivery_configured", [])

    if _is_task_row_notify_automation(automation):
        assert isinstance(automation, Mapping)
        raw_enabled = automation.get("notify_enabled")
        task_enabled = bool(True if raw_enabled is None else raw_enabled)
        if not task_enabled:
            return (False, "toggle_off", [])
        raw_routes = automation.get("notify_routes")
        effective_targets: list[str] = []
        seen_targets: set[str] = set()
        if isinstance(raw_routes, (list, tuple)):
            for raw_t in raw_routes:
                if not isinstance(raw_t, str) or not raw_t.strip():
                    continue
                cleaned_t = _split_target_channel(raw_t)[1]
                if not cleaned_t or cleaned_t in seen_targets:
                    continue
                if include_chat_targets is False and _is_group_notify_target(cleaned_t):
                    continue
                seen_targets.add(cleaned_t)
                effective_targets.append(cleaned_t)
        if not effective_targets:
            return (False, "target_removed", [])
        if target is not None:
            cleaned_target = _split_target_channel(target)[1]
            if cleaned_target not in effective_targets:
                if (
                    allow_personal_dm_redirect
                    and _is_personal_dm_notify_target(cleaned_target)
                    and any(_is_group_notify_target(t) for t in effective_targets)
                ):
                    return (True, None, effective_targets)
                return (False, "target_removed", effective_targets)
        return (True, None, effective_targets)

    cleaned_uid = str(user_id or "").strip()
    if not cleaned_uid:
        return (False, "toggle_off", [])

    pref_kwargs: dict[str, Any] = {}
    if conn is not None:
        pref_kwargs["conn"] = conn
    if not cached:
        pref_kwargs["cached"] = False

    if pref_kwargs and resolve_enabled_fn is resolve_dalton_notify_enabled:
        enabled = await resolve_enabled_fn(cleaned_uid, **pref_kwargs)
    else:
        enabled = await resolve_enabled_fn(cleaned_uid)
    if not enabled:
        return (False, "toggle_off", [])

    classification = (
        classify_automation_for_notify(automation)
        if isinstance(automation, Mapping)
        else None
    )
    if pref_kwargs and resolve_overrides_fn is resolve_dalton_notify_overrides:
        overrides = await resolve_overrides_fn(cleaned_uid, **pref_kwargs)
    else:
        overrides = await resolve_overrides_fn(cleaned_uid)
    if pref_kwargs and resolve_routes_fn is resolve_dalton_notify_routes:
        routes = await resolve_routes_fn(cleaned_uid, **pref_kwargs)
    else:
        routes = await resolve_routes_fn(cleaned_uid)
    if isinstance(automation, Mapping):
        if classification is not None and not is_automation_notify_enabled(
            automation, overrides, routes
        ):
            return (False, "toggle_off", [])
        if classification is None:
            custom_key = _custom_automation_key(automation)
            if not custom_key:
                return (False, "toggle_off", [])
            if isinstance(overrides, Mapping) and overrides.get(custom_key) is False:
                return (False, "toggle_off", [])

    if pref_kwargs and resolve_targets_fn is resolve_dalton_notify_targets:
        targets = await resolve_targets_fn(cleaned_uid, **pref_kwargs)
    else:
        targets = await resolve_targets_fn(cleaned_uid)
    normalized_targets = [
        _split_target_channel(t)[1] for t in targets if str(t).strip()
    ]

    from src.dalton.llm.model_prefs import is_dalton_weixin_user_target

    has_weixin_candidate = any(
        is_dalton_weixin_user_target(t) for t in normalized_targets
    ) or (
        isinstance(routes, Mapping)
        and any(
            isinstance(rlist, Sequence)
            and not isinstance(rlist, (str, bytes))
            and any(isinstance(t, str) and is_dalton_weixin_user_target(t) for t in rlist)
            for rlist in routes.values()
        )
    )
    active_weixin_targets: AbstractSet[str] | None = None
    if has_weixin_candidate:
        try:
            if resolve_active_weixin_targets_fn is not None:
                resolved_wx = await resolve_active_weixin_targets_fn(cleaned_uid)
            elif conn is not None:
                resolved_wx = await resolve_active_dalton_weixin_targets(
                    cleaned_uid, conn=conn
                )
            else:
                resolved_wx = await resolve_active_dalton_weixin_targets(cleaned_uid)
        except Exception:
            resolved_wx = set()
        active_weixin_targets = set() if resolved_wx is None else resolved_wx
        normalized_targets = [
            t
            for t in normalized_targets
            if not is_dalton_weixin_user_target(t) or t in active_weixin_targets
        ]

    if include_chat_targets is not None:
        include_chats = bool(include_chat_targets)
    elif is_admin_fn is not None:
        include_chats = await is_admin_fn(cleaned_uid)
    elif conn is not None:
        include_chats = await _default_notify_admin(cleaned_uid, conn=conn)
    else:
        include_chats = await _default_notify_admin(cleaned_uid)
    routed = resolve_notify_route_targets(
        automation,
        routes,
        normalized_targets,
        include_chat_targets=include_chats,
        active_weixin_targets=active_weixin_targets,
    )
    if routed is None:
        # Unclassified custom tasks do not push unless an explicit route is configured.
        if isinstance(automation, Mapping) and classification is None:
            return (False, "toggle_off", [])
        # No route (or a non-array entry): personal targets only, and an empty
        # personal list skips — a group is never a default.
        if not normalized_targets:
            return (False, "target_removed", [])
        effective_targets = normalized_targets
    else:
        # A route (even an explicitly empty one) decides delivery: the personal
        # intersection may be empty while the group side still delivers.
        if not routed:
            logger.info(
                "[DALTON_NOTIFY] Skipping notify for a routed task whose route "
                "resolves to no targets"
            )
            return (False, "target_removed", [])
        effective_targets = routed

    if target is not None:
        cleaned_target = _split_target_channel(target)[1]
        if cleaned_target not in effective_targets:
            if (
                allow_personal_dm_redirect
                and _is_personal_dm_notify_target(cleaned_target)
                and any(_is_group_notify_target(t) for t in effective_targets)
            ):
                return (True, None, effective_targets)
            return (False, "target_removed", effective_targets)

    return (True, None, effective_targets)


class ClaimAttempt(tuple):
    """``(claimed, attempt_count)`` plus the claimed row's ``delivery_id``.

    Equality, length, and unpacking stay a two-item pair. ``delivery_id`` is an
    attribute so existing callers that compare against ``(True, 1)`` keep working.
    """

    delivery_id: str | None

    def __new__(
        cls,
        claimed: bool,
        attempt_count: int | None,
        delivery_id: str | None = None,
    ) -> ClaimAttempt:
        result = tuple.__new__(cls, (claimed, attempt_count))
        result.delivery_id = delivery_id
        return result


def _as_claim_attempt(
    claimed: bool,
    attempt_count: int | None,
    delivery_id: Any = None,
) -> ClaimAttempt:
    text = str(delivery_id).strip() if delivery_id is not None else ""
    return ClaimAttempt(claimed, attempt_count, text or None)


async def claim_target_delivery_with_attempt(
    execution_id: str,
    channel: str,
    target: str,
    *,
    user_id: str = "",
    automation_id: str | None = None,
    payload: Mapping[str, Any] | None = None,
    stale_pending_minutes: int = 10,
) -> ClaimAttempt:
    """Atomically claim or retry a ``(execution_id, channel, target)`` row.

    Returns ``(claimed, attempt_count)`` and sets ``delivery_id`` on that pair.
    Uses one ``INSERT ... ON CONFLICT DO UPDATE ... RETURNING`` statement.
    Data-task rows keep their existing stale-pending rule. A pending
    ``transport=gateway`` automation row whose ``error_code`` is uncertain
    is not reclaimed. A row that already has ``transport`` keeps that value.
    """
    exec_id = (execution_id or "").strip()
    ch = (channel or "").strip().lower()
    tgt = (target or "").strip()
    if not (exec_id and ch and tgt):
        return _as_claim_attempt(False, None)

    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                INSERT INTO dalton_notify_deliveries (
                    delivery_id, execution_id, automation_id, user_id,
                    channel, target, status, attempt_count, payload_json
                )
                VALUES (%s, %s, %s, %s, %s, %s, 'pending', 1, %s)
                ON CONFLICT (execution_id, channel, target) DO UPDATE
                SET status = 'pending',
                    error_code = NULL,
                    attempt_count = dalton_notify_deliveries.attempt_count + 1,
                    payload_json = (
                        CASE
                            WHEN dalton_notify_deliveries.payload_json ? 'cards_sent'
                                 AND NOT (EXCLUDED.payload_json ? 'cards_sent')
                            THEN EXCLUDED.payload_json || jsonb_build_object(
                                'cards_sent',
                                dalton_notify_deliveries.payload_json -> 'cards_sent'
                            )
                            ELSE EXCLUDED.payload_json
                        END
                    ) || (
                        CASE
                            WHEN dalton_notify_deliveries.payload_json ? 'reconcile_recipient_id'
                            THEN jsonb_strip_nulls(
                                jsonb_build_object(
                                    'reconcile_platform',
                                    dalton_notify_deliveries.payload_json -> 'reconcile_platform',
                                    'reconcile_recipient_id',
                                    dalton_notify_deliveries.payload_json -> 'reconcile_recipient_id',
                                    'reconcile_canonical_target',
                                    dalton_notify_deliveries.payload_json -> 'reconcile_canonical_target',
                                    'expected_item_count',
                                    dalton_notify_deliveries.payload_json -> 'expected_item_count',
                                    'reconcile_delivery_keys',
                                    dalton_notify_deliveries.payload_json -> 'reconcile_delivery_keys'
                                )
                            )
                            ELSE '{}'::jsonb
                        END
                    ) || (
                        CASE
                            WHEN COALESCE(
                                dalton_notify_deliveries.payload_json ->> 'transport',
                                ''
                            ) <> ''
                            THEN jsonb_build_object(
                                'transport',
                                dalton_notify_deliveries.payload_json -> 'transport'
                            )
                            ELSE '{}'::jsonb
                        END
                    ),
                    updated_at = NOW()
                WHERE (
                    (
                        dalton_notify_deliveries.status = 'pending'
                        AND dalton_notify_deliveries.attempt_count = 0
                    )
                    OR (
                        dalton_notify_deliveries.status = 'failed'
                        AND COALESCE(dalton_notify_deliveries.error_code, '') <> ALL(%s)
                    )
                    OR (
                        dalton_notify_deliveries.status = 'pending'
                        AND (
                            NOT (
                                COALESCE(dalton_notify_deliveries.automation_id, '') LIKE 'data:%%'
                                OR COALESCE(dalton_notify_deliveries.payload_json ->> 'route_key', '') LIKE 'data:%%'
                                OR COALESCE(dalton_notify_deliveries.payload_json ->> 'transport', '') = 'gateway'
                            )
                            OR COALESCE(dalton_notify_deliveries.error_code, '') <> ALL(%s)
                        )
                        AND dalton_notify_deliveries.updated_at
                            <= NOW() - make_interval(mins => %s)
                    )
                )
                  AND dalton_notify_deliveries.attempt_count < 3
                RETURNING delivery_id, attempt_count
                """,
                (
                    str(uuid.uuid4()),
                    exec_id,
                    automation_id,
                    user_id,
                    ch,
                    tgt,
                    Json(dict(payload or {})),
                    sorted(NON_RETRYABLE_TERMINAL_ERROR_CODES),
                    sorted(UNCERTAIN_NOTIFY_ERROR_CODES),
                    stale_pending_minutes,
                ),
            )
            row = await cur.fetchone()
            if row is None:
                return _as_claim_attempt(False, None)
            delivery_id: Any = None
            attempt_count = 1
            if isinstance(row, Mapping):
                delivery_id = row.get("delivery_id")
                raw_attempt = row.get("attempt_count")
                try:
                    attempt_count = (
                        int(raw_attempt) if raw_attempt is not None else 1
                    )
                except (TypeError, ValueError):
                    attempt_count = 1
            elif isinstance(row, (tuple, list)):
                if len(row) >= 2:
                    delivery_id = row[0]
                    if row[1] is not None:
                        try:
                            attempt_count = int(row[1])
                        except (TypeError, ValueError):
                            attempt_count = 1
                elif len(row) == 1 and isinstance(row[0], int):
                    attempt_count = int(row[0])
            return _as_claim_attempt(True, attempt_count, delivery_id)


async def claim_target_delivery(
    execution_id: str,
    channel: str,
    target: str,
    *,
    user_id: str = "",
    automation_id: str | None = None,
    payload: Mapping[str, Any] | None = None,
    stale_pending_minutes: int = 10,
    return_attempt_count: bool = False,
) -> bool | tuple[bool, int | None]:
    """Atomically claim or retry a ``(execution_id, channel, target)`` row in ``dalton_notify_deliveries``.

    Returns ``True`` when the row is newly inserted as ``pending`` or transitioned from
    ``failed`` (or stale ``pending`` older than ``stale_pending_minutes``) with
    ``attempt_count < 3`` to ``pending``. When ``return_attempt_count=True``, returns
    ``(claimed_ok, attempt_count)`` from the same ``RETURNING`` clause.
    """
    claimed_ok, attempt_count = await claim_target_delivery_with_attempt(
        execution_id,
        channel,
        target,
        user_id=user_id,
        automation_id=automation_id,
        payload=payload,
        stale_pending_minutes=stale_pending_minutes,
    )
    if return_attempt_count:
        return claimed_ok, attempt_count
    return claimed_ok


async def mark_target_delivery(
    execution_id: str,
    channel: str,
    target: str,
    *,
    status: str,
    error_code: str | None = None,
    reason: str | None = None,
    platform_error_code: str | None = None,
    error_message: str | None = None,
    expected_status: str | Sequence[str] | None = None,
    expected_attempt_count: int | None = None,
    expected_updated_at: Any = None,
    exclude_uncertain_data_task: bool = False,
) -> bool:
    """Update delivery status (``pending``, ``sent``, ``failed``, or ``skipped``) in ``dalton_notify_deliveries``.

    When ``expected_status`` is provided as a single status (e.g. ``'pending'``) or a
    sequence of statuses (e.g. ``('failed', 'pending')``), the ``UPDATE`` includes
    ``AND status = %s`` or ``AND status IN (...)`` so a completed ``sent`` row is never
    overwritten. Optional ``expected_attempt_count``, ``expected_updated_at``, and
    ``exclude_uncertain_data_task`` guards prevent stale retry scanners from overwriting
    concurrently claimed or uncertain rows. Returns ``True`` iff a row was updated.
    """
    exec_id = (execution_id or "").strip()
    ch = (channel or "").strip().lower()
    tgt = (target or "").strip()
    if not (exec_id and ch and tgt) or status not in (
        "pending",
        "sent",
        "failed",
        "skipped",
    ):
        return False

    effective_code = reason if reason is not None else error_code
    detail_patch: dict[str, str] = {}
    if status == "failed":
        clean_pcode = sanitize_rejection_error_text(platform_error_code, max_chars=32)
        clean_errmsg = sanitize_rejection_error_text(error_message)
        if clean_pcode:
            detail_patch["last_platform_error_code"] = clean_pcode
        if clean_errmsg:
            detail_patch["last_error_message"] = clean_errmsg
    exp_statuses: tuple[str, ...] = ()
    if isinstance(expected_status, str):
        cleaned = expected_status.strip().lower()
        if cleaned:
            exp_statuses = (cleaned,)
    elif isinstance(expected_status, Sequence):
        exp_statuses = tuple(
            str(s).strip().lower() for s in expected_status if str(s).strip()
        )

    set_payload_sql = ""
    set_params: list[Any] = [status, effective_code]
    if status == "failed" and detail_patch:
        set_payload_sql = (
            ",\n                            payload_json = (COALESCE(payload_json, '{}'::jsonb)"
            " - 'last_platform_error_code' - 'last_error_message') || %s::jsonb"
        )
        set_params.append(Json(detail_patch))

    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            if (
                expected_attempt_count is None
                and expected_updated_at is None
                and not exclude_uncertain_data_task
            ):
                if len(exp_statuses) == 1:
                    await cur.execute(
                        f"""
                        UPDATE dalton_notify_deliveries
                        SET status = %s,
                            error_code = %s{set_payload_sql},
                            updated_at = NOW()
                        WHERE execution_id = %s
                          AND channel = %s
                          AND target = %s
                          AND status = %s
                        """,
                        (*set_params, exec_id, ch, tgt, exp_statuses[0]),
                    )
                elif len(exp_statuses) > 1:
                    placeholders = ", ".join(["%s"] * len(exp_statuses))
                    await cur.execute(
                        f"""
                        UPDATE dalton_notify_deliveries
                        SET status = %s,
                            error_code = %s{set_payload_sql},
                            updated_at = NOW()
                        WHERE execution_id = %s
                          AND channel = %s
                          AND target = %s
                          AND status IN ({placeholders})
                        """,
                        (*set_params, exec_id, ch, tgt, *exp_statuses),
                    )
                else:
                    await cur.execute(
                        f"""
                        UPDATE dalton_notify_deliveries
                        SET status = %s,
                            error_code = %s{set_payload_sql},
                            updated_at = NOW()
                        WHERE execution_id = %s
                          AND channel = %s
                          AND target = %s
                        """,
                        (*set_params, exec_id, ch, tgt),
                    )
            else:
                clauses: list[str] = [
                    "execution_id = %s",
                    "channel = %s",
                    "target = %s",
                ]
                params_list: list[Any] = [*set_params, exec_id, ch, tgt]
                if len(exp_statuses) == 1:
                    clauses.append("status = %s")
                    params_list.append(exp_statuses[0])
                elif len(exp_statuses) > 1:
                    placeholders = ", ".join(["%s"] * len(exp_statuses))
                    clauses.append(f"status IN ({placeholders})")
                    params_list.extend(exp_statuses)
                elif status != "sent":
                    clauses.append("status <> 'sent'")
                if expected_attempt_count is not None:
                    clauses.append("attempt_count = %s")
                    params_list.append(int(expected_attempt_count))
                if expected_updated_at is not None:
                    clauses.append("updated_at = %s")
                    params_list.append(expected_updated_at)
                if exclude_uncertain_data_task:
                    clauses.append(
                        """NOT (
                            status = 'pending'
                            AND (
                                COALESCE(automation_id, '') LIKE 'data:%%'
                                OR COALESCE(payload_json ->> 'route_key', '') LIKE 'data:%%'
                                OR COALESCE(payload_json ->> 'transport', '') = 'gateway'
                            )
                            AND COALESCE(error_code, '') = ANY(%s)
                        )"""
                    )
                    params_list.append(sorted(UNCERTAIN_NOTIFY_ERROR_CODES))
                where_sql = "\n                      AND ".join(clauses)
                await cur.execute(
                    f"""
                    UPDATE dalton_notify_deliveries
                    SET status = %s,
                        error_code = %s{set_payload_sql},
                        updated_at = NOW()
                    WHERE {where_sql}
                    """,
                    tuple(params_list),
                )
            updated_rows = (
                cur.rowcount if isinstance(cur.rowcount, int) else 0
            )
            return updated_rows > 0


# DALTON-HOOK(data-jobs): fetch persisted delivery rows for an execution_id to aggregate run notify_status
async def fetch_execution_deliveries(
    execution_id: str,
) -> list[dict[str, Any]]:
    """Return all ``dalton_notify_deliveries`` rows for ``execution_id``."""
    exec_id = (execution_id or "").strip()
    if not exec_id:
        return []
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT execution_id, channel, target, status, error_code, attempt_count, payload_json
                FROM dalton_notify_deliveries
                WHERE execution_id = %s
                ORDER BY created_at ASC, target ASC
                """,
                (exec_id,),
            )
            rows = await cur.fetchall()
            return [dict(r) for r in (rows or []) if isinstance(r, Mapping)]


async def update_delivery_cards_sent(
    execution_id: str,
    channel: str,
    target: str,
    cards_sent: int,
) -> bool:
    """Persist ``cards_sent`` progress inside ``dalton_notify_deliveries.payload_json``."""
    exec_id = (execution_id or "").strip()
    ch = (channel or "").strip().lower()
    tgt = (target or "").strip()
    if not (exec_id and ch and tgt):
        return False
    try:
        async with get_db_connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    UPDATE dalton_notify_deliveries
                    SET payload_json = COALESCE(payload_json, '{}'::jsonb)
                        || jsonb_build_object('cards_sent', %s::int),
                        updated_at = NOW()
                    WHERE execution_id = %s
                      AND channel = %s
                      AND target = %s
                    """,
                    (int(cards_sent), exec_id, ch, tgt),
                )
                updated_rows = (
                    cur.rowcount if isinstance(cur.rowcount, int) else 0
                )
                return updated_rows > 0
    except Exception:
        return False


async def _invoke_mark_delivery(
    mark_fn: Callable[..., Awaitable[Any]],
    execution_id: str,
    channel: str,
    target: str,
    *,
    status: str,
    error_code: str | None = None,
    reason: str | None = None,
    platform_error_code: str | None = None,
    error_message: str | None = None,
    expected_status: str | Sequence[str] | None = None,
    expected_attempt_count: int | None = None,
    expected_updated_at: Any = None,
    exclude_uncertain_data_task: bool = False,
) -> bool:
    effective_code = reason if reason is not None else error_code
    kwargs: dict[str, Any] = {
        "status": status,
        "error_code": effective_code,
    }
    if reason is not None and _callable_accepts_kwarg(mark_fn, "reason"):
        kwargs["reason"] = reason
    if platform_error_code and _callable_accepts_kwarg(mark_fn, "platform_error_code"):
        kwargs["platform_error_code"] = platform_error_code
    if error_message and _callable_accepts_kwarg(mark_fn, "error_message"):
        kwargs["error_message"] = error_message
    if expected_status is not None and _callable_accepts_kwarg(
        mark_fn, "expected_status"
    ):
        kwargs["expected_status"] = expected_status
    if expected_attempt_count is not None and _callable_accepts_kwarg(
        mark_fn, "expected_attempt_count"
    ):
        kwargs["expected_attempt_count"] = expected_attempt_count
    if expected_updated_at is not None and _callable_accepts_kwarg(
        mark_fn, "expected_updated_at"
    ):
        kwargs["expected_updated_at"] = expected_updated_at
    if exclude_uncertain_data_task and _callable_accepts_kwarg(
        mark_fn, "exclude_uncertain_data_task"
    ):
        kwargs["exclude_uncertain_data_task"] = True
    res = await mark_fn(
        execution_id,
        channel,
        target,
        **kwargs,
    )
    return res if isinstance(res, bool) else True


_pending_mark_cleanup: set[asyncio.Future[Any]] = set()


def _finish_mark_cleanup(task: asyncio.Future[Any]) -> None:
    _pending_mark_cleanup.discard(task)
    if not task.cancelled():
        task.exception()


async def _run_shielded_mark(
    coro: Awaitable[Any],
    *,
    timeout_s: float = 3.0,
) -> None:
    """Allow a write to finish within its deadline, preserving caller cancellation."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0.0, float(timeout_s))
    task = asyncio.ensure_future(coro)
    cancelled_exc: asyncio.CancelledError | None = None
    while not task.done():
        remaining = deadline - loop.time()
        if remaining <= 0:
            break
        try:
            await asyncio.wait({task}, timeout=remaining)
        except asyncio.CancelledError as exc:
            if cancelled_exc is None:
                cancelled_exc = exc
    if task.done():
        _finish_mark_cleanup(task)
    else:
        # Keep cancellation cleanup alive without extending the caller's deadline.
        _pending_mark_cleanup.add(task)
        task.add_done_callback(_finish_mark_cleanup)
        task.cancel()
    if cancelled_exc is not None:
        raise cancelled_exc


async def _shielded_mark_failed(
    mark_fn: Callable[..., Awaitable[Any]],
    execution_id: str,
    channel: str,
    target: str,
    *,
    error_code: str = "CancelledError",
    reason: str | None = None,
    expected_status: str | Sequence[str] | None = "pending",
    expected_attempt_count: int | None = None,
    timeout_s: float = 3.0,
    on_settled: Callable[[], None] | None = None,
) -> None:
    """Mark a claimed row ``failed`` under ``asyncio.shield`` with a ``timeout_s`` deadline."""
    async def _do_mark() -> None:
        await _invoke_mark_delivery(
            mark_fn,
            execution_id,
            channel,
            target,
            status="failed",
            error_code=error_code,
            reason=reason,
            expected_status=expected_status,
            expected_attempt_count=expected_attempt_count,
        )
        if on_settled is not None:
            on_settled()

    await _run_shielded_mark(
        _do_mark(),
        timeout_s=timeout_s,
    )


async def _shielded_mark_uncertain(
    mark_fn: Callable[..., Awaitable[Any]],
    execution_id: str,
    channel: str,
    target: str,
    *,
    error_code: str = "delivery_uncertain",
    expected_status: str | Sequence[str] | None = "pending",
    expected_attempt_count: int | None = None,
    timeout_s: float = 3.0,
    on_settled: Callable[[], None] | None = None,
) -> None:
    """Persist ``status='pending'`` with an uncertain ``error_code`` under ``asyncio.shield``."""
    async def _do_mark() -> None:
        await _invoke_mark_delivery(
            mark_fn,
            execution_id,
            channel,
            target,
            status="pending",
            error_code=error_code,
            expected_status=expected_status,
            expected_attempt_count=expected_attempt_count,
        )
        if on_settled is not None:
            on_settled()

    await _run_shielded_mark(
        _do_mark(),
        timeout_s=timeout_s,
    )


async def claim_execution_notify(
    execution_id: str,
    channel: str = "all",
    target: str = "all",
) -> bool:
    """Claim delivery for ``(execution_id, channel, target)`` in ``dalton_notify_deliveries``."""
    return bool(await claim_target_delivery(execution_id, channel, target))


async def post_bridge_notify(
    targets: list[str],
    text: str,
    card: dict[str, Any] | None = None,
    *,
    images: list[dict[str, Any]] | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Call the host bridge ``POST /notify`` endpoint using configured bridge URL and token.

    HTTP timeout is derived as ``get_feishu_send_card_timeout_s() + 5.0`` (``get_notify_http_timeout_s()``).
    Never logs response bodies or bridge tokens; returns structured status on non-2xx or invalid JSON.
    """
    from src.dalton.capabilities import (
        CapabilityId,
        has_capability,
        is_channel_target_enabled,
    )

    if not has_capability(CapabilityId.RESEARCHDATA_BRIDGE):
        return {
            "ok": False,
            "status_code": 503,
            "error_code": "capability_disabled",
            "results": [
                {"target": t, "ok": False, "error": "capability_disabled"}
                for t in targets
            ],
        }
    allowed_targets = [t for t in targets if is_channel_target_enabled(t)]
    disabled_targets = [t for t in targets if not is_channel_target_enabled(t)]
    if not allowed_targets:
        return {
            "ok": False,
            "status_code": 503,
            "error_code": "capability_disabled",
            "results": [
                {"target": t, "ok": False, "error": "capability_disabled"}
                for t in disabled_targets
            ],
        }
    base_url = get_dalton_bridge_base_url().rstrip("/")
    if not base_url:
        return {
            "ok": False,
            "status_code": 503,
            "error_code": "bridge_url_unconfigured",
            "results": [],
        }
    token = get_dalton_bridge_admin_token()  # DALTON-HOOK(bridge-admin-token): /notify is an admin route
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
        headers["X-Dalton-Bridge-Token"] = token

    body: dict[str, Any] = {"targets": list(allowed_targets), "text": text}
    if card is not None:
        body["card"] = card
    if images:
        body["images"] = [dict(img) for img in images if isinstance(img, Mapping)]
    if run_id:
        body["run_id"] = str(run_id)

    http_timeout = get_notify_http_timeout_s()
    async with httpx.AsyncClient(
        timeout=http_timeout, trust_env=False
    ) as client:
        resp = await client.post(
            f"{base_url}/notify",
            json=body,
            headers=headers,
        )
        if not resp.is_success:
            return {
                "ok": False,
                "status_code": resp.status_code,
                "error_code": f"http_{resp.status_code}",
                "results": [],
            }
        try:
            data = resp.json() if resp.content else {}
        except ValueError:
            return {
                "ok": False,
                "status_code": resp.status_code,
                "error_code": "invalid_json",
                "results": [],
            }
        if not isinstance(data, dict):
            return {
                "ok": False,
                "status_code": resp.status_code,
                "error_code": "invalid_shape",
                "results": [],
            }
        if disabled_targets:
            existing_results = list(data.get("results") or []) if isinstance(data.get("results"), list) else []
            existing_results.extend(
                {"target": t, "ok": False, "error": "capability_disabled"}
                for t in disabled_targets
            )
            data = {**data, "results": existing_results}
        return data


setattr(post_bridge_notify, "__dalton_bridge_notify__", True)


def _post_notify_is_bridge(fn: Callable[..., Any]) -> bool:
    """Return whether ``fn`` is the Bridge ``/notify`` sender.

    The marker lives on the function object. Replacing the module global with a
    test double does not copy it, so an injected sender stays on the Bridge path.
    """
    return bool(getattr(fn, "__dalton_bridge_notify__", False))


async def send_dalton_notify_test(
    user_id: str | None,
    target: str,
) -> dict[str, Any]:
    """Validate ``target`` for ``user_id`` and send one test notification card via the channel gateway.

    Shared by ``POST /api/v1/dalton/notify/test`` and ``dalton_notify_settings(action="test")``.
    Raises ``HTTPException`` when ``target`` is unauthorized, missing from the user's
    personal list or the bot's discovered group list, or when group discovery is down.
    """
    from fastapi import HTTPException
    from src.dalton.access_tiers import is_internal_or_admin
    from src.dalton.capabilities import (
        CapabilityId,
        has_capability,
        is_channel_target_enabled,
    )
    from src.dalton.llm import model_prefs as _model_prefs
    from src.dalton.notify import groups as _groups

    if not has_capability(CapabilityId.CHANNEL_GATEWAY):
        raise HTTPException(
            status_code=404,
            detail="Capability 'channel_gateway' is not enabled",
        )

    cleaned = (target or "").strip()
    if cleaned and not is_channel_target_enabled(cleaned):
        raise HTTPException(
            status_code=404,
            detail="Channel capability for this target is not enabled",
        )

    if _model_prefs.is_dalton_chat_target(cleaned):
        uid = str(user_id or "").strip()
        if not uid:
            raise HTTPException(status_code=401, detail="Authentication required")
        if not await is_internal_or_admin(uid):
            raise HTTPException(status_code=403, detail="外部成员不能使用飞书群推送")
        try:
            groups = await _groups.discover_feishu_notify_groups()
        except _groups.FeishuGroupsUnavailable:
            raise HTTPException(
                status_code=503, detail="飞书群列表暂时不可用，请稍后再试"
            ) from None
        by_id = {g["chat_id"]: g["name"] for g in groups}
        chat_id = cleaned.split(":", 2)[-1]
        if chat_id not in by_id:
            raise HTTPException(
                status_code=404,
                detail="群不在机器人已加入的群列表中（请先把机器人拉进群，再刷新群列表）",
            )
        display = by_id[chat_id] or cleaned
    else:
        targets = await _model_prefs.resolve_dalton_notify_targets(user_id)
        if cleaned not in targets:
            raise HTTPException(
                status_code=404,
                detail="目标不在当前推送目标列表中（只允许向本人已配置的目标发送测试）",
            )
        labels = await _model_prefs.resolve_dalton_notify_target_labels(user_id)
        display = labels.get(cleaned) or cleaned

    card = {
        "schema": "2.0",
        "header": {
            "title": {"tag": "plain_text", "content": "Dalton 推送测试"},
            "template": "blue",
        },
        "body": {
            "elements": [
                {
                    "tag": "markdown",
                    "content": f"这是一条测试推送，用于确认该目标可用。目标：{display}",
                }
            ]
        },
    }
    text_msg = f"Dalton 推送测试\n这是一条测试推送，用于确认该目标可用。目标：{display}"

    return await _send_claimed_notify_test(
        user_id=user_id,
        target=cleaned,
        text=text_msg,
        card=card,
    )


async def _send_claimed_notify_test(
    *,
    user_id: str | None,
    target: str,
    text: str,
    card: dict[str, Any],
) -> dict[str, Any]:
    """Insert a ``source=notify_test`` row, then send that ``delivery_id`` through the gateway.

    The row is outside ``retry_failed_notify_deliveries``. An uncertain result stays
    pending with that error code and is not sent again.
    """
    execution_id = f"test:{uuid.uuid4()}"
    channel, cleaned = _split_target_channel(target)
    claim = await claim_target_delivery_with_attempt(
        execution_id,
        channel,
        cleaned,
        user_id=str(user_id or ""),
        automation_id=None,
        payload={
            "text": text,
            "card": card,
            "source": "notify_test",
            "transport": "gateway",
            "automation_name": "",
            "category": "custom",
        },
    )
    delivery_id = claim.delivery_id
    if not claim[0] or not delivery_id:
        return {
            "ok": False,
            "detail": "发送失败（claim_failed）",
            "error_code": "claim_failed",
        }

    res = await post_automation_gateway_notify(delivery_id, target=cleaned)
    skip_code = _notify_result_skip_code(cleaned, res)
    if skip_code is not None:
        await mark_target_delivery(
            execution_id,
            channel,
            cleaned,
            status="skipped",
            error_code=skip_code,
            expected_status="pending",
        )
        return {
            "ok": False,
            "detail": f"发送失败（{skip_code}）",
            "error_code": skip_code,
        }

    uncertain_code = extract_target_uncertain_code(cleaned, res)
    if uncertain_code is not None:
        await _shielded_mark_uncertain(
            mark_target_delivery,
            execution_id,
            channel,
            cleaned,
            error_code=uncertain_code,
            expected_status="pending",
        )
        return {"ok": False, "detail": "结果未知", "error_code": uncertain_code}

    results = res.get("results") if isinstance(res, Mapping) else None
    item = (
        next(
            (
                entry
                for entry in results
                if isinstance(entry, Mapping)
                and str(entry.get("target") or "") == cleaned
            ),
            None,
        )
        if isinstance(results, list)
        else None
    )
    if isinstance(item, Mapping) and item.get("ok") is True:
        await mark_target_delivery(
            execution_id,
            channel,
            cleaned,
            status="sent",
            error_code=None,
            expected_status="pending",
        )
        return {"ok": True, "detail": None, "error_code": None}

    error_code = "send_failed"
    if isinstance(item, Mapping):
        error_code = str(item.get("error") or item.get("error_code") or error_code)
    elif isinstance(res, Mapping):
        error_code = str(res.get("error_code") or error_code)
    await mark_target_delivery(
        execution_id,
        channel,
        cleaned,
        status="failed",
        error_code=error_code,
        expected_status="pending",
    )
    return {
        "ok": False,
        "detail": f"发送失败（{error_code}）",
        "error_code": error_code,
    }


async def _gateway_notice_already_sent(
    execution_id: str,
    channel: str,
    target: str,
) -> bool:
    """Return True if a previous attempt for ``(execution_id, channel, target)`` was already sent."""
    try:
        async with get_db_connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT d.status, c.status AS channel_status
                    FROM dalton_notify_deliveries d
                    LEFT JOIN dalton_channel_deliveries c
                      ON c.delivery_key = 'automation_notify:' || d.delivery_id::text || ':item:0'
                    WHERE d.execution_id = %s
                      AND d.channel = %s
                      AND d.target = %s
                    LIMIT 1
                    """,
                    (execution_id, channel, target),
                )
                row = await cur.fetchone()
    except Exception:
        return False
    if not isinstance(row, Mapping):
        return False
    return (
        str(row.get("status") or "").strip().lower() == "sent"
        or str(row.get("channel_status") or "").strip().lower() in ("sent", "partial")
    )


async def send_dalton_gateway_notice(
    *,
    source: str,
    user_id: str,
    targets: Sequence[str],
    title: str,
    text: str,
    automation_id: str | None = None,
    execution_id: str | None = None,
    notice_id: str | None = None,
    stale_pending_minutes: int = 10,
    template: str = "blue",
    extra_payload: Mapping[str, Any] | None = None,
    claim_fn: Callable[..., Awaitable[ClaimAttempt]] | None = None,
    gateway_post_fn: Callable[..., Awaitable[dict[str, Any]]] | None = None,
    mark_fn: Callable[..., Awaitable[Any]] | None = None,
) -> dict[str, Any]:
    """Claim and send a system/report-delivery notice solely through the Dalton channel gateway."""
    cleaned_uid = str(user_id or "").strip()
    cleaned_targets = [str(t or "").strip() for t in targets if str(t or "").strip()]
    if not cleaned_uid or not cleaned_targets:
        return {
            "ok": False,
            "all_ok": False,
            "sent_targets": [],
            "failed_targets": cleaned_targets,
            "errors": {"_all": "no_targets" if not cleaned_targets else "missing_user_id"},
            "results": [],
        }

    card = {
        "schema": "2.0",
        "header": {
            "title": {"tag": "plain_text", "content": str(title or "Dalton 通知")[:100]},
            "template": template,
        },
        "body": {
            "elements": [
                {
                    "tag": "markdown",
                    "content": text,
                }
            ]
        },
    }

    eff_claim = claim_fn or claim_target_delivery_with_attempt
    eff_post = gateway_post_fn or post_automation_gateway_notify
    eff_mark = mark_fn or mark_target_delivery

    sent_targets: list[str] = []
    failed_targets: list[str] = []
    errors: dict[str, str] = {}
    results: list[dict[str, Any]] = []

    stable_notice_id = (
        str(notice_id).strip() if isinstance(notice_id, str) and notice_id.strip() else None
    )
    claim_supports_stale = _callable_accepts_kwarg(eff_claim, "stale_pending_minutes")

    for tgt in cleaned_targets:
        channel, cleaned = _split_target_channel(tgt)
        notice_exec_id = stable_notice_id or f"notice:{uuid.uuid4()}"
        payload: dict[str, Any] = {
            "text": text,
            "card": card,
            "source": source,
            "transport": "gateway",
            "automation_name": "",
            "category": "custom",
        }
        if stable_notice_id:
            payload["notice_identity"] = stable_notice_id
        if execution_id:
            payload["origin_execution_id"] = str(execution_id).strip()
        if extra_payload:
            for k, v in extra_payload.items():
                if k not in payload:
                    payload[k] = v

        try:
            claim_kwargs: dict[str, Any] = {
                "user_id": cleaned_uid,
                "automation_id": str(automation_id).strip() if automation_id else None,
                "payload": payload,
            }
            if claim_supports_stale:
                claim_kwargs["stale_pending_minutes"] = stale_pending_minutes
            claim = await eff_claim(
                notice_exec_id,
                channel,
                cleaned,
                **claim_kwargs,
            )
        except Exception as exc:
            err_code = f"claim_error:{type(exc).__name__}"
            failed_targets.append(cleaned)
            errors[cleaned] = err_code
            results.append({"target": cleaned, "ok": False, "error_code": err_code})
            continue

        delivery_id = getattr(claim, "delivery_id", None) if claim else None
        claimed_ok = bool(claim and claim[0] and delivery_id)
        if not claimed_ok:
            if stable_notice_id and await _gateway_notice_already_sent(
                notice_exec_id, channel, cleaned
            ):
                sent_targets.append(cleaned)
                results.append(
                    {"target": cleaned, "ok": True, "status": "sent", "already_sent": True}
                )
                continue
            failed_targets.append(cleaned)
            errors[cleaned] = "claim_failed"
            results.append({"target": cleaned, "ok": False, "error_code": "claim_failed"})
            continue

        try:
            res = await eff_post(str(delivery_id), target=cleaned)
        except asyncio.CancelledError:
            await _shielded_mark_uncertain(
                eff_mark,
                notice_exec_id,
                channel,
                cleaned,
                error_code="delivery_uncertain",
                expected_status="pending",
            )
            raise
        except Exception as exc:
            err_code = type(exc).__name__
            try:
                await eff_mark(
                    notice_exec_id,
                    channel,
                    cleaned,
                    status="failed",
                    error_code=err_code,
                    expected_status="pending",
                )
            except Exception:
                pass
            failed_targets.append(cleaned)
            errors[cleaned] = err_code
            results.append({"target": cleaned, "ok": False, "error_code": err_code})
            continue

        skip_code = _notify_result_skip_code(cleaned, res)
        if skip_code is not None:
            try:
                await eff_mark(
                    notice_exec_id,
                    channel,
                    cleaned,
                    status="skipped",
                    error_code=skip_code,
                    expected_status="pending",
                )
            except Exception:
                pass
            failed_targets.append(cleaned)
            errors[cleaned] = skip_code
            results.append({"target": cleaned, "ok": False, "skipped": True, "error_code": skip_code})
            continue

        uncertain_code = extract_target_uncertain_code(cleaned, res)
        if uncertain_code is not None:
            await _shielded_mark_uncertain(
                eff_mark,
                notice_exec_id,
                channel,
                cleaned,
                error_code=uncertain_code,
                expected_status="pending",
            )
            failed_targets.append(cleaned)
            errors[cleaned] = uncertain_code
            results.append({"target": cleaned, "ok": False, "uncertain": True, "error_code": uncertain_code})
            continue

        res_items = res.get("results") if isinstance(res, Mapping) else None
        item = (
            next(
                (
                    entry
                    for entry in res_items
                    if isinstance(entry, Mapping) and str(entry.get("target") or "") == cleaned
                ),
                None,
            )
            if isinstance(res_items, list)
            else None
        )
        if isinstance(item, Mapping) and item.get("ok") is True:
            try:
                await eff_mark(
                    notice_exec_id,
                    channel,
                    cleaned,
                    status="sent",
                    error_code=None,
                    expected_status="pending",
                )
            except Exception:
                pass
            sent_targets.append(cleaned)
            results.append({"target": cleaned, "ok": True, "status": "sent"})
            continue

        err_code = "send_failed"
        if isinstance(item, Mapping):
            err_code = str(item.get("error") or item.get("error_code") or err_code)
        elif isinstance(res, Mapping):
            err_code = str(res.get("error_code") or res.get("code") or err_code)
        try:
            await eff_mark(
                notice_exec_id,
                channel,
                cleaned,
                status="failed",
                error_code=err_code,
                expected_status="pending",
            )
        except Exception:
            pass
        failed_targets.append(cleaned)
        errors[cleaned] = err_code
        results.append({"target": cleaned, "ok": False, "error_code": err_code})

    return {
        "ok": bool(sent_targets),
        "all_ok": bool(sent_targets) and not failed_targets,
        "sent_targets": sent_targets,
        "failed_targets": failed_targets,
        "errors": errors,
        "results": results,
    }


def extract_feishu_cards_from_payload(
    payload: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    """Return normalized ``feishu_cards`` entries from ``payload`` when non-empty, preserving card dicts as-is."""
    if not isinstance(payload, Mapping):
        return []
    raw_cards = payload.get("feishu_cards")
    if not isinstance(raw_cards, list) or not raw_cards:
        return []
    out: list[dict[str, Any]] = []
    for item in raw_cards:
        if not isinstance(item, Mapping):
            continue
        raw_card = item.get("card")
        if not isinstance(raw_card, Mapping):
            continue
        entry: dict[str, Any] = {"card": dict(raw_card)}
        raw_images = item.get("images")
        if isinstance(raw_images, list):
            entry["images"] = [
                dict(img) for img in raw_images if isinstance(img, Mapping)
            ]
        else:
            entry["images"] = []
        if "chat_id" in item and item.get("chat_id") is not None:
            entry["chat_id"] = str(item["chat_id"])
        out.append(entry)
    return out


def _callable_accepts_kwarg(fn: Any, kwarg_name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (ValueError, TypeError):
        return False
    if kwarg_name in sig.parameters:
        return True
    return any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )


async def _invoke_post_notify(
    post_notify_fn: Callable[..., Awaitable[dict[str, Any]]],
    targets: list[str],
    text: str,
    card: dict[str, Any] | None,
    *,
    images: list[dict[str, Any]] | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    extra_kwargs: dict[str, Any] = {}
    if images is not None and _callable_accepts_kwarg(post_notify_fn, "images"):
        extra_kwargs["images"] = images
    if run_id is not None and _callable_accepts_kwarg(post_notify_fn, "run_id"):
        extra_kwargs["run_id"] = run_id

    if _callable_accepts_kwarg(post_notify_fn, "card"):
        try:
            return await post_notify_fn(targets, text, card=card, **extra_kwargs)
        except TypeError:
            pass
    return await post_notify_fn(targets, text)


async def dispatch_target_with_payload(
    post_notify_fn: Callable[..., Awaitable[dict[str, Any]]],
    targets: list[str],
    text: str,
    card: dict[str, Any] | None,
    payload: Mapping[str, Any] | None = None,
    *,
    run_id: str | None = None,
    channel: str | None = None,
    check_lock_fn: Callable[[], Awaitable[Any]] | None = None,
    persist_cards_sent_fn: Callable[[str, str, str, int], Awaitable[Any]] | None = None,
) -> dict[str, Any]:
    """Forward ``payload['feishu_cards']`` in list order starting from ``cards_sent``; otherwise send ``(text, card)``."""
    feishu_cards = extract_feishu_cards_from_payload(payload)
    if not feishu_cards:
        return await _invoke_post_notify(post_notify_fn, targets, text, card)

    eff_run_id = (
        str(run_id or (payload or {}).get("run_id") or "").strip() or None
    )
    raw_cards_sent = (
        payload.get("cards_sent", 0) if isinstance(payload, Mapping) else 0
    )
    try:
        start_idx = max(0, int(raw_cards_sent or 0))
    except (TypeError, ValueError):
        start_idx = 0

    last_res: dict[str, Any] = {
        "ok": True,
        "status_code": 200,
        "results": [{"target": t, "ok": True} for t in targets],
    }
    if start_idx >= len(feishu_cards):
        return last_res

    persist_fn = persist_cards_sent_fn or update_delivery_cards_sent
    for card_idx in range(start_idx, len(feishu_cards)):
        if card_idx > start_idx and check_lock_fn is not None:
            await check_lock_fn()
        card_item = feishu_cards[card_idx]
        raw_card = card_item["card"]
        raw_images = card_item.get("images")
        images_arg = (
            raw_images if isinstance(raw_images, list) and raw_images else None
        )
        last_res = await _invoke_post_notify(
            post_notify_fn,
            targets,
            text,
            raw_card,
            images=images_arg,
            run_id=eff_run_id,
        )
        # Stop immediately if any target was skipped or failed on this card
        if isinstance(last_res, Mapping) and isinstance(last_res.get("results"), list):
            any_skipped = any(
                isinstance(r, Mapping)
                and (
                    r.get("skipped") is True
                    or str(r.get("status") or "").strip().lower() == "skipped"
                )
                for r in last_res["results"]
            )
            if any_skipped:
                return last_res
        outcomes, _ = _evaluate_target_results(targets, last_res)
        if not all(outcomes.get(t, False) for t in targets):
            return last_res

        new_cards_sent = card_idx + 1
        if isinstance(payload, MutableMapping):
            payload["cards_sent"] = new_cards_sent
        if eff_run_id:
            for t in targets:
                eff_ch = (channel or "").strip().lower()
                if not eff_ch:
                    eff_ch, _ = _split_target_channel(t)
                if eff_ch and t:
                    persisted = await persist_fn(eff_run_id, eff_ch, t, new_cards_sent)
                    if persisted is False:
                        # DALTON-HOOK(data-jobs): without a stored position a retry
                        # restarts from the first unsent card it knows of; sending
                        # more cards now would only widen what gets repeated.
                        logger.warning(
                            "data_task_cards_progress_not_persisted | run=%s target=%s cards_sent=%s",
                            eff_run_id, t, new_cards_sent,
                        )
                        return {"ok": False, "status_code": 500, "error": "cards_progress_persist_failed"}
    return last_res


def _notify_result_skip_code(target: str, transport_res: Any) -> str | None:
    """Return the skip code for ``target`` when the gateway declined to send."""
    if not isinstance(transport_res, Mapping):
        return None
    cleaned = str(target or "").strip()
    results = transport_res.get("results")
    if isinstance(results, list):
        for item in results:
            if not isinstance(item, Mapping):
                continue
            if str(item.get("target") or "").strip() != cleaned:
                continue
            skipped = item.get("skipped") is True or str(
                item.get("status") or ""
            ).strip().lower() == "skipped"
            if skipped:
                code = str(
                    item.get("error_code") or item.get("reason") or "skipped"
                ).strip()
                return code or "skipped"
    if str(transport_res.get("status") or "").strip().lower() == "skipped":
        code = str(
            transport_res.get("error_code") or transport_res.get("code") or "skipped"
        ).strip()
        return code or "skipped"
    return None


def _evaluate_target_results(
    claimed_targets: Sequence[str],
    bridge_res: Any,
) -> tuple[dict[str, bool], str | None]:
    """Evaluate per-target delivery outcome from ``bridge_res``.

    If ``bridge_res`` is not a mapping, has non-2xx ``status_code``, or lacks a valid
    ``results`` list, every claimed target is marked ``False``.
    """
    outcome: dict[str, bool] = {t: False for t in claimed_targets}
    if not isinstance(bridge_res, Mapping):
        return outcome, "invalid_response"

    status_code = bridge_res.get("status_code")
    if isinstance(status_code, int) and status_code >= 400:
        return outcome, f"http_{status_code}"

    results = bridge_res.get("results")
    if not isinstance(results, list) or not results:
        err_code = str(bridge_res.get("error_code") or "missing_results")
        return outcome, err_code

    by_target: dict[str, bool] = {}
    for item in results:
        if isinstance(item, Mapping):
            t_str = str(item.get("target") or "").strip()
            if t_str:
                by_target[t_str] = item.get("ok") is True

    for t in claimed_targets:
        outcome[t] = by_target.get(t, False)

    return outcome, None


def _reconstruct_automation_from_delivery_row(
    row: Mapping[str, Any],
    payload: Mapping[str, Any],
) -> dict[str, Any] | None:
    auto_id = (
        str(row.get("automation_id") or "").strip()
        or str(payload.get("automation_id") or "").strip()
    )
    auto_name = (
        str(row.get("automation_name") or "").strip()
        or str(payload.get("automation_name") or "").strip()
    )
    route_key = str(payload.get("route_key") or "").strip()
    # DALTON-HOOK(data-jobs): Reconstruct data task automation when LEFT JOIN automations misses (§5.1 item 2)
    if not auto_name and (
        route_key.lower().startswith("data:") or auto_id.lower().startswith("data:")
    ):
        raw_data_key = (
            route_key if route_key.lower().startswith("data:") else auto_id
        )
        job_key = raw_data_key[5:].strip()
        if job_key:
            data_key = f"data:{job_key}"
            data_auto: dict[str, Any] = {
                "automation_id": data_key,
                "name": data_key,
                "route_key": data_key,
                "metadata": {"dalton_kind": "data_task"},
            }
            if row.get("data_task_notify_storage_mode") is not None:
                data_auto["notify_storage_mode"] = str(
                    row.get("data_task_notify_storage_mode") or ""
                ).strip()
            if "data_task_notify_enabled" in row:
                data_auto["notify_enabled"] = row.get("data_task_notify_enabled")
            if "data_task_notify_routes" in row:
                data_auto["notify_routes"] = row.get("data_task_notify_routes")
            return data_auto
    raw_meta = row.get("automation_metadata")
    meta: dict[str, Any] = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
    if not meta and payload.get("category") and payload.get("category") != "custom":
        meta = {
            "dalton_kind": dalton_kind_for_stored_category(
                str(payload.get("category"))
            )
        }
    if auto_id or auto_name or meta:
        reconstructed: dict[str, Any] = {"name": auto_name, "metadata": meta}
        if auto_id:
            reconstructed["automation_id"] = auto_id
        ws_val = str(
            row.get("automation_workspace_id") or payload.get("workspace_id") or ""
        ).strip()
        if ws_val:
            reconstructed["workspace_id"] = ws_val
        if row.get("automation_scope") is not None:
            reconstructed["scope"] = str(row.get("automation_scope") or "").strip()
        if row.get("automation_notify_storage_mode") is not None:
            reconstructed["notify_storage_mode"] = str(
                row.get("automation_notify_storage_mode") or ""
            ).strip()
        if "automation_notify_enabled" in row:
            reconstructed["notify_enabled"] = row.get("automation_notify_enabled")
        if "automation_notify_routes" in row:
            reconstructed["notify_routes"] = row.get("automation_notify_routes")
        return reconstructed
    return None


def _normalize_coverage_unit_version(val: Any) -> str:
    """Serialize unit binding timestamp/version deterministically for audit matching."""
    from datetime import timezone as _dt_utc

    if val is None:
        return ""
    if isinstance(val, datetime):
        dt = val if val.tzinfo is not None else val.replace(tzinfo=_dt_utc.utc)
        return dt.astimezone(_dt_utc.utc).isoformat()
    return str(val).strip()


async def _resolve_unit_managed_notify_gate(
    user_id: str | None,
    workspace_id: str | None,
    automation: Mapping[str, Any] | None,
    *,
    stamped_unit_id: str = "",
    stamped_unit_version: Any = None,
    target: str | None = None,
    conn: Any = None,
) -> tuple[bool, str | None, str | None, bool | None]:
    """Enforce C5 notification rules for managed tasks on active unit workspaces.

    Returns ``(allowed, skip_reason, active_unit_id, force_include_chat_targets)``.
    When an active unit is bound (or the execution was stamped under one at
    entry), group chat targets are always suppressed and both first send and
    retries verify current unit binding/version, lead match, and workspace
    read access.
    """
    from fastapi import HTTPException
    from src.dalton.autonomy.classification import (
        is_managed_unit_automation,
        is_managed_unit_automation_for_unit,
    )
    from src.dalton.database.coverage_units import (
        get_active_unit_by_workspace,
        get_coverage_unit,
    )
    from src.dalton.settings import is_coverage_units_enabled
    from src.dalton.sharing import ColleagueAccessRevokedError, require_workspace_access

    clean_stamped = str(stamped_unit_id or "").strip()
    clean_stamped_version = _normalize_coverage_unit_version(stamped_unit_version)
    if not is_coverage_units_enabled():
        return True, None, None, None

    ws_id = str(workspace_id or "").strip()
    uid = str(user_id or "").strip()
    meta_unit_id = ""
    is_managed_task = bool(isinstance(automation, Mapping) and is_managed_unit_automation(automation))
    if is_managed_task and isinstance(automation, Mapping):
        meta_obj = automation.get("metadata")
        if isinstance(meta_obj, Mapping):
            raw_muid = str(meta_obj.get("unit_id") or "").strip()
            if raw_muid:
                try:
                    from uuid import UUID as _NotifyUUID

                    meta_unit_id = str(_NotifyUUID(raw_muid))
                except (ValueError, TypeError, AttributeError):
                    meta_unit_id = ""
    if not clean_stamped and not ws_id and not meta_unit_id:
        return True, None, None, None

    unit = await get_active_unit_by_workspace(ws_id, conn=conn) if ws_id else None
    if not clean_stamped:
        if unit is None:
            if meta_unit_id:
                meta_unit = await get_coverage_unit(meta_unit_id, conn=conn)
                if meta_unit is not None:
                    return False, "unit_unbound_or_archived", None, False
            return True, None, None, None
        if meta_unit_id and str(unit.get("unit_id") or "").strip() != meta_unit_id:
            return False, "unit_rebound", str(unit.get("unit_id") or "").strip() or None, False
        if not is_managed_unit_automation_for_unit(automation, unit=unit):
            return True, None, None, None

    if not ws_id or unit is None:
        return False, "unit_unbound_or_archived", None, False

    active_unit_id = str(unit.get("unit_id") or "").strip() or None
    if clean_stamped and active_unit_id != clean_stamped:
        return False, "unit_rebound", active_unit_id, False

    active_unit_version = _normalize_coverage_unit_version(unit.get("updated_at"))
    if clean_stamped_version and active_unit_version != clean_stamped_version:
        return False, "unit_binding_changed", active_unit_id, False

    lead_uid = str(
        unit.get("lead_analyst_user_id") or unit.get("owner_user_id") or ""
    ).strip()
    if lead_uid and lead_uid != uid:
        return False, "not_unit_lead_analyst", active_unit_id, False

    if target is not None:
        _, cleaned_t = _split_target_channel(target)
        if cleaned_t.startswith("feishu:chat:") or cleaned_t.startswith("discord:channel:"):
            return False, "unit_managed_dm_only", active_unit_id, False

    try:
        await require_workspace_access(ws_id, uid, channel="web", need="read", conn=conn)
    except (HTTPException, ColleagueAccessRevokedError):
        return False, "workspace_unreadable", active_unit_id, False

    return True, None, active_unit_id, False


# DALTON-HOOK(data-jobs): look up dalton_data_task_defs.enabled / notify_enabled for retry guard
async def _fetch_data_task_def_notify_state(job_key: str) -> dict[str, Any] | None:
    cleaned = (job_key or "").strip()
    if not cleaned:
        return None
    try:
        async with get_db_connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT enabled, notify_enabled, notify_storage_mode, notify_routes
                    FROM dalton_data_task_defs
                    WHERE job_key = %s
                    """,
                    (cleaned,),
                )
                row = await cur.fetchone()
                return dict(row) if isinstance(row, Mapping) else None
    except Exception:
        return None


RETRY_MIN_REQUEST_TIMEOUT_S = 1.0
RETRY_CLIENT_CLASSIFY_SLACK_S = 0.5
RETRY_DB_FINALIZE_RESERVE_S = 3.0
# R13 (Codex #4 / Grok med): Before claiming a gateway retry item, require enough
# remaining scan budget for one full gateway read (240s) plus 4s to persist status.
RETRY_GATEWAY_WRITE_RESERVE_S = 4.0
RETRY_GATEWAY_MIN_REMAINING_BUDGET_S = (
    GATEWAY_DELIVERY_READ_TIMEOUT_S + RETRY_GATEWAY_WRITE_RESERVE_S
)


def _remaining_retry_wall_budget_s(
    started_at: float,
    max_duration_s: float,
) -> float:
    """Return raw wall-clock seconds remaining in the current retry scan."""
    return float(max_duration_s) - (time.monotonic() - started_at)


def _remaining_retry_request_budget_s(
    started_at: float,
    max_duration_s: float,
) -> float:
    """Return remaining seconds available for a retry HTTP request after reserving client classification slack and DB finalization."""
    raw_remaining_s = _remaining_retry_wall_budget_s(started_at, max_duration_s)
    return raw_remaining_s - (
        RETRY_DB_FINALIZE_RESERVE_S + RETRY_CLIENT_CLASSIFY_SLACK_S
    )


def _extract_retry_target_error_code(
    target: str,
    bridge_res: Any,
    batch_err: str | None,
    *,
    use_gateway_transport: bool = False,
) -> str:
    """Extract the target-specific error code from ``bridge_res`` when available, falling back to ``batch_err``."""
    err = ""
    err_msg = ""
    if isinstance(bridge_res, Mapping):
        results = bridge_res.get("results")
        if isinstance(results, list):
            for item in results:
                if (
                    isinstance(item, Mapping)
                    and str(item.get("target") or "").strip() == target
                ):
                    err = str(
                        item.get("error") or item.get("error_code") or ""
                    ).strip()
                    err_msg = str(
                        item.get("error_message") or item.get("message") or ""
                    ).strip()
                    if err:
                        break
        if not err and use_gateway_transport:
            err = str(
                bridge_res.get("error_code") or bridge_res.get("error") or ""
            ).strip()
            err_msg = str(
                bridge_res.get("error_message") or bridge_res.get("message") or ""
            ).strip()
        if not err_msg:
            err_msg = str(
                bridge_res.get("error_message") or bridge_res.get("message") or ""
            ).strip()
    if is_card_limit_not_allowed(err or batch_err, err_msg):
        return CARD_LIMIT_EXCEEDED_ERROR_CODE
    return err or batch_err or "target_failed"


async def _release_unstarted_retry_claim(
    execution_id: str,
    channel: str,
    target: str,
    *,
    claimed_attempt_count: int | None,
    restored_error_code: str,
    mark_delivery_fn: Callable[..., Awaitable[Any]] = mark_target_delivery,
    timeout_s: float = RETRY_DB_FINALIZE_RESERVE_S,
) -> bool:
    """Restore an unstarted retry claim to retryable ``failed`` with ``attempt_count - 1`` under a conditional guard."""
    if claimed_attempt_count is None:
        return False

    released = False

    async def _do_release() -> None:
        nonlocal released
        async with get_db_connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    UPDATE dalton_notify_deliveries
                    SET status = 'failed',
                        error_code = %s,
                        attempt_count = GREATEST(0, attempt_count - 1),
                        updated_at = NOW()
                    WHERE execution_id = %s
                      AND channel = %s
                      AND target = %s
                      AND status = 'pending'
                      AND error_code IS NULL
                      AND attempt_count = %s
                    """,
                    (
                        restored_error_code,
                        execution_id,
                        channel,
                        target,
                        int(claimed_attempt_count),
                    ),
                )
                updated_rows = (
                    cur.rowcount if isinstance(cur.rowcount, int) else 0
                )
                released = updated_rows > 0
        if released and mark_delivery_fn is not mark_target_delivery:
            await _invoke_mark_delivery(
                mark_delivery_fn,
                execution_id,
                channel,
                target,
                status="failed",
                error_code=restored_error_code,
                expected_status="pending",
                expected_attempt_count=claimed_attempt_count,
            )

    await _run_shielded_mark(_do_release(), timeout_s=timeout_s)
    return released


async def _catch_up_terminal_report_failure_alerts(
    *,
    max_attempts: int,
    lookback_hours: int,
    limit: int,
    uncertain_codes: Sequence[str],
) -> None:
    """Create failure notices for card or text rows the send page can no longer claim.

    The send scan excludes ``attempt_count >= max_attempts``. This query uses
    the same lookback and limit, then calls the same terminal insert. It does
    not send the notice; the next scan claims the new pending row. Text uses
    the same definite-failure rule as cards.
    """
    from src.dalton.database.automation_reports import (
        card_delivery_is_terminal,
        ensure_report_failure_alert,
        failure_target_snapshot_of,
    )

    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT d.execution_id,
                       d.status,
                       d.error_code,
                       d.attempt_count,
                       d.payload_json
                FROM dalton_notify_deliveries d
                WHERE COALESCE(d.payload_json ->> 'source', '') = 'automation_report'
                  AND COALESCE(d.payload_json ->> 'content_kind', '') IN ('cards', 'text')
                  AND d.status = 'failed'
                  AND (
                      d.attempt_count >= %s
                      OR COALESCE(d.error_code, '') IN ('attempts_exhausted', 'card_limit_exceeded')
                  )
                  AND COALESCE(d.error_code, '') <> ''
                  AND COALESCE(d.error_code, '') NOT IN (
                      'toggle_off',
                      'target_removed',
                      'target_revoked',
                      'target_not_routed',
                      'no_authorized_target',
                      'profile_invalid',
                      'task_disabled',
                      'dalton_disabled',
                      'report_recovered',
                      'not_started'
                  )
                  AND COALESCE(d.error_code, '') <> ALL(%s)
                  AND d.created_at >= NOW() - make_interval(hours => %s)
                  AND NOT EXISTS (
                      SELECT 1
                      FROM dalton_notify_deliveries alert
                      WHERE lower(alert.execution_id) = lower(d.execution_id)
                        AND COALESCE(alert.payload_json ->> 'source', '')
                            = 'automation_report_failure_alert'
                  )
                  -- jsonb_array_elements rejects scalars and objects. The CASE
                  -- keeps a missing or malformed snapshot from aborting the scan.
                  AND jsonb_typeof(d.payload_json -> 'failure_target_snapshot') = 'array'
                  AND EXISTS (
                      SELECT 1
                      FROM jsonb_array_elements(
                          CASE
                              WHEN jsonb_typeof(d.payload_json -> 'failure_target_snapshot') = 'array'
                              THEN d.payload_json -> 'failure_target_snapshot'
                              ELSE '[]'::jsonb
                          END
                      ) AS snapshot_item(value)
                  )
                  AND NOT EXISTS (
                      SELECT 1
                      FROM jsonb_array_elements(
                          CASE
                              WHEN jsonb_typeof(d.payload_json -> 'failure_target_snapshot') = 'array'
                              THEN d.payload_json -> 'failure_target_snapshot'
                              ELSE '[]'::jsonb
                          END
                      ) AS snapshot_item(value)
                      WHERE jsonb_typeof(snapshot_item.value) <> 'string'
                         OR btrim(snapshot_item.value #>> '{}') = ''
                  )
                ORDER BY d.updated_at ASC, d.created_at ASC
                LIMIT %s
                """,
                (
                    max(1, int(max_attempts)),
                    list(uncertain_codes),
                    int(lookback_hours),
                    max(1, int(limit)),
                ),
            )
            found = await cur.fetchall()
    seen: set[str] = set()
    for row in found or []:
        if not isinstance(row, Mapping):
            continue
        exec_id = str(row.get("execution_id") or "").strip()
        payload = row.get("payload_json")
        if not isinstance(payload, Mapping):
            continue
        if str(payload.get("source") or "") != "automation_report":
            continue
        if str(payload.get("content_kind") or "") not in {"cards", "text"}:
            continue
        if not failure_target_snapshot_of(payload):
            continue
        if not card_delivery_is_terminal(row, max_attempts=max_attempts):
            continue
        if not exec_id or exec_id in seen:
            continue
        seen.add(exec_id)
        try:
            await ensure_report_failure_alert(
                exec_id,
                max_attempts=max_attempts,
            )
            await sync_terminal_undelivered_execution(
                exec_id,
                max_attempts=max_attempts,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning(
                "[DALTON_NOTIFY] Failure alert catch-up failed for execution_id=%s",
                exec_id,
                exc_info=True,
            )


def _notify_id_is_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
    except (ValueError, AttributeError, TypeError):
        return False
    return True


async def _retry_parent_is_deleted(row: Mapping[str, Any]) -> bool:
    """Fresh read of the parent ``deleted_at`` before a retry send.

    A ``data:`` id is a job key, not an automation uuid. A missing data-task
    row is not treated as deleted. A missing automation row is deleted, which
    is what ``automation_is_soft_deleted`` already returns.
    """
    raw_auto_id = str(row.get("automation_id") or "").strip()
    payload = row.get("payload_json") if isinstance(row.get("payload_json"), Mapping) else {}
    route_key = str(payload.get("route_key") or "").strip() if isinstance(payload, Mapping) else ""
    is_data = raw_auto_id.lower().startswith("data:") or route_key.lower().startswith("data:")
    if is_data:
        source = raw_auto_id if raw_auto_id.lower().startswith("data:") else route_key
        job_key = source[5:].strip()
        if not job_key:
            return False
        async with get_db_connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT deleted_at
                    FROM dalton_data_task_defs
                    WHERE job_key = %s
                    """,
                    (job_key,),
                )
                found = await cur.fetchone()
        if not isinstance(found, Mapping):
            return False
        return found.get("deleted_at") is not None
    if not _notify_id_is_uuid(raw_auto_id):
        return False
    from src.dalton.database.automation_recycle import automation_is_soft_deleted

    return await automation_is_soft_deleted(raw_auto_id)


async def retry_failed_notify_deliveries(
    *,
    post_notify_fn: Callable[..., Awaitable[dict[str, Any]]] = post_bridge_notify,
    data_task_notify_fn: Callable[..., Awaitable[dict[str, Any]]] = post_data_task_gateway_notify,
    reconcile_data_tasks_fn: Callable[..., Awaitable[int]] | None = None,
    mark_delivery_fn: Callable[..., Awaitable[Any]] = mark_target_delivery,
    resolve_enabled_fn: Callable[[str | None], Awaitable[bool]] = resolve_dalton_notify_enabled,
    resolve_overrides_fn: Callable[[str | None], Awaitable[dict[str, bool]]] = resolve_dalton_notify_overrides,
    resolve_targets_fn: Callable[[str | None], Awaitable[list[str]]] = resolve_dalton_notify_targets,
    resolve_routes_fn: Callable[[str | None], Awaitable[dict[str, list[str]]]] = resolve_dalton_notify_routes,
    is_admin_fn: Callable[[str | None], Awaitable[bool]] | None = None,
    max_attempts: int = 3,
    lookback_hours: int = 24,
    stale_pending_minutes: int = 10,
    limit: int = 5,
    max_duration_s: float = GATEWAY_DELIVERY_READ_TIMEOUT_S + 10.0,
) -> int:
    """Scan ``dalton_notify_deliveries`` for ``failed`` or stale ``pending`` (>10m) rows and retry them.

    Re-checks user master switch, per-task override, and target configuration before
    re-sending; marks rows whose conditions no longer hold as ``skipped`` with
    ``reason`` = ``toggle_off`` or ``target_removed``. Uncertain data-task rows are
    reconciled read-only against ``dalton_channel_deliveries`` (independent of
    ``attempt_count``) and excluded from send-retry selection so unresolved uncertain
    rows never starve retryable work. Uncertain gateway completions and test pushes
    are reconciled the same way: a platform ``sent`` or ``failed`` updates the outer
    row, and ``in_flight``, ``unknown``, or a missing platform row is not resent. A saved automation report, including one still
    pending on attempt 0, is sent with ``dispatch_automation_report``; an uncertain
    report row stays on the reconciliation scan. Processes bounded batches within
    ``max_duration_s`` seconds. A card row already at the attempt cap is not on
    that send page; the same scan inserts its failure notice when the saved
    card delivery is a certain terminal failure. 会传播 ``CancelledError``，其他异常不抛出。
    """
    from src.dalton.capabilities import CapabilityId, has_capability

    if post_notify_fn is post_bridge_notify and not has_capability(
        CapabilityId.CHANNEL_GATEWAY
    ):
        return 0
    sent_count = 0
    started_at = time.monotonic()
    uncertain_codes_list = sorted(UNCERTAIN_NOTIFY_ERROR_CODES)
    custom_mark = (
        mark_delivery_fn if mark_delivery_fn is not mark_target_delivery else None
    )
    reconciler_used = False
    try:
        if reconcile_data_tasks_fn is not None or post_notify_fn is post_bridge_notify:
            reconciler = reconcile_data_tasks_fn
            if reconciler is None:
                from src.dalton.database.data_task_notifications import (
                    reconcile_uncertain_data_task_deliveries,
                )

                reconciler = reconcile_uncertain_data_task_deliveries
            reconciler_used = True
            sent_count += await reconciler(
                limit=limit,
                max_duration_s=max_duration_s,
                started_at=started_at,
                mark_delivery_fn=custom_mark,
            )
            if time.monotonic() - started_at >= max_duration_s:
                return sent_count
            from src.dalton.database.automation_notifications import (
                reconcile_uncertain_automation_notify_deliveries,
            )

            sent_count += await reconcile_uncertain_automation_notify_deliveries(
                limit=limit,
                max_duration_s=max_duration_s,
                started_at=started_at,
                mark_delivery_fn=custom_mark,
                get_connection=get_db_connection,
            )
            if time.monotonic() - started_at >= max_duration_s:
                return sent_count

        from src.dalton.capabilities import disabled_channel_names

        disabled_channels = disabled_channel_names()
        channel_filter_sql = (
            "\n                      AND LOWER(COALESCE(d.channel, '')) <> ALL(%s)"
            if disabled_channels
            else ""
        )
        query_params: list[Any] = [
            max_attempts,
            uncertain_codes_list,
            stale_pending_minutes,
            lookback_hours,
            max_attempts,
        ]
        if disabled_channels:
            query_params.append(disabled_channels)
        query_params.append(limit)

        async with get_db_connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    f"""
                    SELECT d.execution_id, d.automation_id, d.user_id,
                           d.channel, d.target, d.status, d.attempt_count,
                           d.error_code,
                           d.delivery_id,
                           d.updated_at,
                           d.payload_json,
                           a.name AS automation_name,
                           a.metadata AS automation_metadata,
                           a.workspace_id::text AS automation_workspace_id,
                           a.user_id AS automation_user_id,
                           a.scope AS automation_scope,
                           a.notify_storage_mode AS automation_notify_storage_mode,
                           a.notify_enabled AS automation_notify_enabled,
                           a.notify_routes AS automation_notify_routes,
                           ae.delivery AS execution_delivery,
                           ae.delivery_result AS execution_delivery_result,
                           -- DALTON-HOOK(data-jobs): join dalton_data_task_defs to check task/notify enabled on retry
                           dt.enabled AS data_task_enabled,
                           dt.notify_enabled AS data_task_notify_enabled,
                           dt.notify_storage_mode AS data_task_notify_storage_mode,
                           dt.notify_routes AS data_task_notify_routes
                    FROM dalton_notify_deliveries d
                    LEFT JOIN automations a
                      ON a.automation_id::text = d.automation_id
                    LEFT JOIN automation_executions ae
                      ON ae.automation_execution_id = CASE
                          WHEN d.execution_id ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
                          THEN d.execution_id::uuid
                          ELSE NULL
                      END
                    LEFT JOIN dalton_data_task_defs dt
                      ON dt.job_key = CASE
                          WHEN d.automation_id LIKE 'data:%%' THEN SUBSTRING(d.automation_id FROM 6)
                          WHEN (d.payload_json ->> 'route_key') LIKE 'data:%%' THEN SUBSTRING(d.payload_json ->> 'route_key' FROM 6)
                          ELSE NULL
                      END
                    WHERE (
                        (
                            d.status = 'failed'
                            AND d.attempt_count < %s
                            AND COALESCE(d.error_code, '') NOT IN ('attempts_exhausted', 'card_limit_exceeded')
                        )
                        OR (
                            d.status = 'pending'
                            AND d.attempt_count = 0
                            AND COALESCE(d.payload_json ->> 'source', '') IN (
                                'automation_report',
                                'automation_report_failure_alert'
                            )
                            AND (d.error_code IS NULL OR COALESCE(d.error_code, '') = '')
                        )
                        OR (
                            d.status = 'pending'
                            AND (
                                NOT (
                                    COALESCE(d.automation_id, '') LIKE 'data:%%'
                                    OR COALESCE(d.payload_json ->> 'route_key', '') LIKE 'data:%%'
                                    OR COALESCE(d.payload_json ->> 'source', '') IN (
                                        'automation_report',
                                        'automation_report_failure_alert'
                                    )
                                    OR COALESCE(d.payload_json ->> 'transport', '') = 'gateway'
                                )
                                OR COALESCE(d.error_code, '') <> ALL(%s)
                            )
                            AND d.updated_at <= NOW() - make_interval(mins => %s)
                        )
                    )
                      AND COALESCE(d.payload_json ->> 'source', '') <> 'notify_test'
                      AND COALESCE(d.payload_json ->> 'source', '') NOT IN (
                          'report_delivery_admin_notice',
                          'report_delivery_missing_profile_notice',
                          'watchlist_owner_rebind_notice',
                          'card_push'
                      )
                      AND d.created_at >= NOW() - make_interval(hours => %s)
                      AND (
                          COALESCE(d.payload_json ->> 'source', '') NOT IN (
                              'automation_report',
                              'automation_report_failure_alert'
                          )
                          OR d.attempt_count < %s
                      ){channel_filter_sql}
                    ORDER BY d.updated_at ASC, d.created_at ASC
                    LIMIT %s
                    """,
                    tuple(query_params),
                )
                candidates = await cur.fetchall()

        report_executions_seen: set[tuple[str, str]] = set()
        for row in candidates or []:
            if time.monotonic() - started_at >= max_duration_s:
                break

            exec_id = str(row.get("execution_id") or "").strip()
            ch = str(row.get("channel") or "").strip().lower()
            tgt = str(row.get("target") or "").strip()
            user_id = str(row.get("user_id") or "").strip()
            row_error_code = str(row.get("error_code") or "").strip()
            row_updated_at = row.get("updated_at")
            raw_row_status = str(row.get("status") or "").strip().lower()
            skip_expected_status: str | tuple[str, ...] = (
                raw_row_status
                if (
                    mark_delivery_fn is mark_target_delivery
                    and raw_row_status in ("failed", "pending")
                )
                else ("failed", "pending")
            )
            try:
                attempt_count = int(row.get("attempt_count") or 0)
            except (TypeError, ValueError):
                attempt_count = 0
            payload = (
                row.get("payload_json")
                if isinstance(row.get("payload_json"), Mapping)
                else {}
            )
            if not (exec_id and ch and tgt):
                continue
            if (
                raw_row_status == "failed"
                and row_error_code.lower() in NON_RETRYABLE_TERMINAL_ERROR_CODES
            ):
                continue

            automation_info = _reconstruct_automation_from_delivery_row(
                row, payload
            )
            raw_auto_id = str(row.get("automation_id") or "").strip()
            raw_route_key = (
                str(automation_info.get("route_key") or "").strip()
                if isinstance(automation_info, Mapping)
                else ""
            )
            is_data_task_row = raw_auto_id.lower().startswith(
                "data:"
            ) or raw_route_key.lower().startswith("data:")

            row_claimed = False
            claimed_attempt_count: int | None = None
            use_gateway_transport = False
            native_send_started = False
            transport_outcome_uncertain_or_sent = False
            uncertain_error_code = "delivery_uncertain"
            try:
                if await _retry_parent_is_deleted(row):
                    await _invoke_mark_delivery(
                        mark_delivery_fn,
                        exec_id,
                        ch,
                        tgt,
                        status="skipped",
                        reason="task_deleted",
                        error_code="task_deleted",
                        expected_status=skip_expected_status,
                        expected_attempt_count=attempt_count,
                        expected_updated_at=row_updated_at,
                        exclude_uncertain_data_task=True,
                    )
                    continue
                row_source = str(payload.get("source") or "")
                if row_source == "notify_test":
                    continue
                row_transport = str(payload.get("transport") or "").strip().lower()
                if (
                    row_transport == "gateway"
                    and not is_data_task_row
                    and row_source
                    not in {
                        "automation_report",
                        "automation_report_failure_alert",
                    }
                    and raw_row_status == "pending"
                    and is_uncertain_notify_error_code(row_error_code)
                ):
                    continue
                if row_source in {
                    "automation_report",
                    "automation_report_failure_alert",
                }:
                    if is_uncertain_notify_error_code(row_error_code):
                        continue
                    seen_key = (row_source, exec_id)
                    if seen_key in report_executions_seen:
                        continue
                    if (
                        _remaining_retry_wall_budget_s(
                            started_at, max_duration_s
                        )
                        < RETRY_GATEWAY_MIN_REMAINING_BUDGET_S
                    ):
                        break
                    report_executions_seen.add(seen_key)
                    pending_targets: list[str] = []
                    for cand in candidates or []:
                        if str(cand.get("execution_id") or "").strip() != exec_id:
                            continue
                        cand_payload = (
                            cand.get("payload_json")
                            if isinstance(cand.get("payload_json"), Mapping)
                            else {}
                        )
                        if str(cand_payload.get("source") or "") != row_source:
                            continue
                        if str(cand.get("status") or "").strip().lower() == "sent":
                            continue
                        cand_target = str(cand.get("target") or "").strip()
                        if cand_target:
                            pending_targets.append(cand_target)
                    report_sender = (
                        dispatch_report_failure_alert
                        if row_source == "automation_report_failure_alert"
                        else dispatch_automation_report
                    )
                    report_result = await report_sender(
                        exec_id,
                        notify_fn=data_task_notify_fn,
                        mark_fn=mark_delivery_fn,
                        max_attempts=max_attempts,
                        stale_pending_minutes=stale_pending_minutes,
                        resolve_enabled_fn=resolve_enabled_fn,
                        resolve_overrides_fn=resolve_overrides_fn,
                        resolve_targets_fn=resolve_targets_fn,
                        resolve_routes_fn=resolve_routes_fn,
                        is_admin_fn=is_admin_fn,
                        started_at=started_at,
                        max_duration_s=max_duration_s,
                    )
                    result_rows = (
                        report_result.get("results")
                        if isinstance(report_result, Mapping)
                        else None
                    )
                    sent_targets = {
                        str(item.get("target") or "")
                        for item in result_rows
                        if isinstance(item, Mapping)
                        and str(item.get("status") or "").strip().lower() == "sent"
                    } if isinstance(result_rows, list) else set()
                    sent_count += len(set(pending_targets) & sent_targets)
                    continue
                if is_data_task_row and is_uncertain_notify_error_code(row_error_code):
                    continue
                if is_data_task_row and reconciler_used:
                    from src.dalton.database.data_task_notifications import (
                        reconcile_single_data_task_delivery_row,
                    )

                    if await reconcile_single_data_task_delivery_row(
                        row,
                        uncertain_codes=uncertain_codes_list,
                        mark_delivery_fn=custom_mark,
                        allow_retry_candidate_statuses=True,
                    ):
                        sent_count += 1
                        continue
                if attempt_count >= max_attempts:
                    async with get_db_connection() as conn:
                        async with conn.cursor(row_factory=dict_row) as cur:
                            exhausted_sql = """
                                UPDATE dalton_notify_deliveries
                                SET status = 'failed',
                                    error_code = 'attempts_exhausted',
                                    updated_at = NOW()
                                WHERE execution_id = %s
                                  AND channel = %s
                                  AND target = %s
                                  AND status = 'pending'
                                  AND (
                                      NOT (
                                          COALESCE(automation_id, '') LIKE 'data:%%'
                                          OR COALESCE(payload_json ->> 'route_key', '') LIKE 'data:%%'
                                          OR COALESCE(payload_json ->> 'transport', '') = 'gateway'
                                      )
                                      OR COALESCE(error_code, '') <> ALL(%s)
                                  )
                                  AND attempt_count = %s
                                  AND attempt_count >= %s
                                  AND updated_at <= NOW() - make_interval(mins => %s)
                            """
                            exhausted_params: list[Any] = [
                                exec_id,
                                ch,
                                tgt,
                                uncertain_codes_list,
                                attempt_count,
                                max_attempts,
                                stale_pending_minutes,
                            ]
                            if row_updated_at is not None:
                                exhausted_sql += "\n                                  AND updated_at = %s"
                                exhausted_params.append(row_updated_at)
                            await cur.execute(
                                exhausted_sql,
                                tuple(exhausted_params),
                            )
                            updated_rows = (
                                cur.rowcount
                                if isinstance(cur.rowcount, int)
                                else 0
                            )
                    if (
                        updated_rows > 0
                        and mark_delivery_fn is not mark_target_delivery
                    ):
                        await _invoke_mark_delivery(
                            mark_delivery_fn,
                            exec_id,
                            ch,
                            tgt,
                            status="failed",
                            reason="attempts_exhausted",
                            error_code="attempts_exhausted",
                            expected_status="pending",
                            expected_attempt_count=attempt_count,
                            expected_updated_at=row_updated_at,
                            exclude_uncertain_data_task=True,
                        )
                    continue

                # DALTON-HOOK(data-jobs): skip retry when data task is disabled in dalton_data_task_defs
                if is_data_task_row:
                    dt_enabled = row.get("data_task_enabled")
                    dt_notify_enabled = row.get("data_task_notify_enabled")
                    if (
                        "data_task_enabled" not in row
                        and "data_task_notify_enabled" not in row
                    ):
                        data_job_key = (
                            raw_auto_id[5:].strip()
                            if raw_auto_id.lower().startswith("data:")
                            else raw_route_key[5:].strip()
                        )
                        dt_row = await _fetch_data_task_def_notify_state(data_job_key)
                        if isinstance(dt_row, Mapping):
                            dt_enabled = dt_row.get("enabled")
                            dt_notify_enabled = dt_row.get("notify_enabled")
                            if isinstance(automation_info, dict):
                                if dt_row.get("notify_storage_mode") is not None:
                                    automation_info["notify_storage_mode"] = str(
                                        dt_row.get("notify_storage_mode") or ""
                                    ).strip()
                                if "notify_enabled" in dt_row:
                                    automation_info["notify_enabled"] = dt_row.get(
                                        "notify_enabled"
                                    )
                                if "notify_routes" in dt_row:
                                    automation_info["notify_routes"] = dt_row.get(
                                        "notify_routes"
                                    )
                    if (
                        dt_enabled is False
                        or dt_notify_enabled is False
                        or ("data_task_enabled" in row and dt_enabled is None)
                    ):
                        skipped_updated = await _invoke_mark_delivery(
                            mark_delivery_fn,
                            exec_id,
                            ch,
                            tgt,
                            status="skipped",
                            reason="task_disabled",
                            error_code="task_disabled",
                            expected_status=skip_expected_status,
                            expected_attempt_count=attempt_count,
                            expected_updated_at=row_updated_at,
                            exclude_uncertain_data_task=True,
                        )
                        if skipped_updated:
                            logger.info(
                                "[DALTON_NOTIFY] Skipped retry delivery for disabled data task execution_id=%s",
                                exec_id,
                            )
                        continue

                gate_ws = str(
                    row.get("automation_workspace_id")
                    or payload.get("workspace_id")
                    or ""
                ).strip()
                gate_ok, gate_reason, _, gate_include_chats = await _resolve_unit_managed_notify_gate(
                    user_id,
                    gate_ws,
                    automation_info,
                    stamped_unit_id=str(payload.get("coverage_unit_id") or "").strip(),
                    stamped_unit_version=payload.get("coverage_unit_version"),
                    target=tgt,
                )
                if not gate_ok:
                    await _invoke_mark_delivery(
                        mark_delivery_fn,
                        exec_id,
                        ch,
                        tgt,
                        status="skipped",
                        reason=gate_reason or "not_unit_lead_analyst",
                        error_code=gate_reason or "not_unit_lead_analyst",
                        expected_status=skip_expected_status,
                        expected_attempt_count=attempt_count,
                        expected_updated_at=row_updated_at,
                        exclude_uncertain_data_task=True,
                    )
                    continue

                (
                    personal_ok,
                    personal_skip_reason,
                    allow_personal_dm_redirect,
                    is_personal_group_notice_row,
                ) = await _evaluate_personal_private_delivery_target(
                    row=row,
                    payload=payload,
                    target=tgt,
                )
                if not personal_ok:
                    skipped_updated = await _invoke_mark_delivery(
                        mark_delivery_fn,
                        exec_id,
                        ch,
                        tgt,
                        status="skipped",
                        reason=personal_skip_reason or "personal_integration_private_only",
                        error_code=personal_skip_reason or "personal_integration_private_only",
                        expected_status=skip_expected_status,
                        expected_attempt_count=attempt_count,
                        expected_updated_at=row_updated_at,
                        exclude_uncertain_data_task=True,
                    )
                    if skipped_updated:
                        logger.info(
                            "[DALTON_NOTIFY] Skipped retry delivery for execution_id=%s (reason=%s)",
                            exec_id,
                            personal_skip_reason or "personal_integration_private_only",
                        )
                    continue

                allowed, skip_reason, _ = await evaluate_user_notify_eligibility(
                    user_id,
                    automation_info,
                    target=tgt,
                    include_chat_targets=gate_include_chats,
                    allow_personal_dm_redirect=allow_personal_dm_redirect,
                    execution_delivery=row.get("execution_delivery"),
                    execution_delivery_result=row.get("execution_delivery_result"),
                    resolve_enabled_fn=resolve_enabled_fn,
                    resolve_overrides_fn=resolve_overrides_fn,
                    resolve_targets_fn=resolve_targets_fn,
                    resolve_routes_fn=resolve_routes_fn,
                    is_admin_fn=is_admin_fn,
                )
                if not allowed:
                    skipped_updated = await _invoke_mark_delivery(
                        mark_delivery_fn,
                        exec_id,
                        ch,
                        tgt,
                        status="skipped",
                        reason=skip_reason or "toggle_off",
                        error_code=skip_reason or "toggle_off",
                        expected_status=skip_expected_status,
                        expected_attempt_count=attempt_count,
                        expected_updated_at=row_updated_at,
                        exclude_uncertain_data_task=True,
                    )
                    if skipped_updated:
                        logger.info(
                            "[DALTON_NOTIFY] Skipped retry delivery for execution_id=%s (reason=%s)",
                            exec_id,
                            skip_reason or "toggle_off",
                        )
                    continue

                from src.dalton.capabilities import is_channel_target_enabled

                if not is_channel_target_enabled(tgt, channel=ch):
                    continue

                row_transport = str(payload.get("transport") or "").strip().lower()
                automation_gateway = (
                    row_transport == "gateway"
                    and not is_data_task_row
                    and row_source
                    not in {
                        "automation_report",
                        "automation_report_failure_alert",
                        "notify_test",
                    }
                )
                use_gateway_transport = (
                    (is_data_task_row and post_notify_fn is post_bridge_notify)
                    or automation_gateway
                )
                request_timeout_s = _remaining_retry_request_budget_s(
                    started_at, max_duration_s
                )
                if (
                    _remaining_retry_wall_budget_s(started_at, max_duration_s)
                    < RETRY_GATEWAY_MIN_REMAINING_BUDGET_S
                    if use_gateway_transport
                    else request_timeout_s < RETRY_MIN_REQUEST_TIMEOUT_S
                ):
                    break
                async with get_db_connection() as conn:
                    if (
                        _remaining_retry_wall_budget_s(started_at, max_duration_s)
                        < RETRY_GATEWAY_MIN_REMAINING_BUDGET_S
                        if use_gateway_transport
                        else _remaining_retry_request_budget_s(
                            started_at, max_duration_s
                        )
                        < RETRY_MIN_REQUEST_TIMEOUT_S
                    ):
                        break
                    async with conn.cursor(row_factory=dict_row) as cur:
                        claim_sql = """
                            UPDATE dalton_notify_deliveries
                            SET status = 'pending',
                                error_code = NULL,
                                attempt_count = attempt_count + 1,
                                updated_at = NOW()
                            WHERE execution_id = %s
                              AND channel = %s
                              AND target = %s
                              AND (
                                  status = 'failed'
                                  OR (
                                      status = 'pending'
                                      AND (
                                          NOT (
                                              COALESCE(automation_id, '') LIKE 'data:%%'
                                              OR COALESCE(payload_json ->> 'route_key', '') LIKE 'data:%%'
                                              OR COALESCE(payload_json ->> 'transport', '') = 'gateway'
                                          )
                                          OR COALESCE(error_code, '') <> ALL(%s)
                                      )
                                      AND updated_at <= NOW() - make_interval(mins => %s)
                                  )
                              )
                              AND attempt_count = %s
                              AND attempt_count < %s
                              -- A missing data-task row is not deleted.
                              -- Only deleted_at on that row blocks the claim.
                              -- A non-uuid id that is not a data task still claims.
                              AND (
                                  CASE
                                      WHEN lower(btrim(COALESCE(
                                          automation_id, ''
                                      ))) LIKE 'data:%%'
                                          OR lower(btrim(COALESCE(
                                              payload_json ->> 'route_key', ''
                                          ))) LIKE 'data:%%'
                                      THEN (
                                          EXISTS (
                                              SELECT 1
                                              FROM dalton_data_task_defs AS d
                                              WHERE d.job_key = (
                                                  CASE
                                                      WHEN lower(btrim(COALESCE(
                                                          automation_id, ''
                                                      ))) LIKE 'data:%%'
                                                      THEN btrim(substring(
                                                          btrim(automation_id)
                                                          FROM 6
                                                      ))
                                                      ELSE btrim(substring(
                                                          btrim(
                                                              payload_json
                                                              ->> 'route_key'
                                                          )
                                                          FROM 6
                                                      ))
                                                  END
                                              )
                                                AND d.deleted_at IS NULL
                                          )
                                          OR NOT EXISTS (
                                              SELECT 1
                                              FROM dalton_data_task_defs AS d
                                              WHERE d.job_key = (
                                                  CASE
                                                      WHEN lower(btrim(COALESCE(
                                                          automation_id, ''
                                                      ))) LIKE 'data:%%'
                                                      THEN btrim(substring(
                                                          btrim(automation_id)
                                                          FROM 6
                                                      ))
                                                      ELSE btrim(substring(
                                                          btrim(
                                                              payload_json
                                                              ->> 'route_key'
                                                          )
                                                          FROM 6
                                                      ))
                                                  END
                                              )
                                          )
                                      )
                                      WHEN btrim(COALESCE(automation_id, '')) ~* (
                                          '^[0-9a-f]{8}-[0-9a-f]{4}-'
                                          || '[0-9a-f]{4}-[0-9a-f]{4}-'
                                          || '[0-9a-f]{12}$'
                                      )
                                      THEN EXISTS (
                                          SELECT 1
                                          FROM automations AS a
                                          WHERE a.automation_id::text
                                              = dalton_notify_deliveries.automation_id
                                            AND a.deleted_at IS NULL
                                      )
                                      ELSE TRUE
                                  END
                              )
                        """
                        claim_params: list[Any] = [
                            exec_id,
                            ch,
                            tgt,
                            uncertain_codes_list,
                            stale_pending_minutes,
                            attempt_count,
                            max_attempts,
                        ]
                        if row_updated_at is not None:
                            claim_sql += "      AND updated_at = %s\n                        "
                            claim_params.append(row_updated_at)
                        claim_sql += "    RETURNING attempt_count, payload_json"
                        await cur.execute(
                            claim_sql,
                            tuple(claim_params),
                        )
                        claimed_row = await cur.fetchone()
                        if claimed_row is not None:
                            row_claimed = True
                            if isinstance(claimed_row, Mapping):
                                try:
                                    claimed_attempt_count = int(
                                        claimed_row.get("attempt_count")
                                        or (attempt_count + 1)
                                    )
                                except (TypeError, ValueError):
                                    claimed_attempt_count = attempt_count + 1
                                if isinstance(claimed_row.get("payload_json"), Mapping):
                                    if isinstance(payload, MutableMapping):
                                        payload.update(claimed_row["payload_json"])
                                    else:
                                        payload = dict(claimed_row["payload_json"])
                            else:
                                claimed_attempt_count = attempt_count + 1
                if not row_claimed:
                    continue

                request_timeout_s = _remaining_retry_request_budget_s(
                    started_at, max_duration_s
                )
                insufficient_budget = (
                    _remaining_retry_wall_budget_s(started_at, max_duration_s)
                    < RETRY_GATEWAY_MIN_REMAINING_BUDGET_S
                    if use_gateway_transport
                    else request_timeout_s < RETRY_MIN_REQUEST_TIMEOUT_S
                )
                if insufficient_budget:
                    restored_code = (
                        row_error_code
                        if (
                            row_error_code
                            and not is_uncertain_notify_error_code(
                                row_error_code
                            )
                        )
                        else "retry_budget_exhausted"
                    )
                    row_claimed = False
                    await _release_unstarted_retry_claim(
                        exec_id,
                        ch,
                        tgt,
                        claimed_attempt_count=claimed_attempt_count,
                        restored_error_code=restored_code,
                        mark_delivery_fn=mark_delivery_fn,
                    )
                    break

                if is_personal_group_notice_row:
                    from src.dalton.services.personal_integration_guard import (
                        PERSONAL_INTEGRATION_GROUP_REDIRECT_NOTICE,
                    )

                    text = PERSONAL_INTEGRATION_GROUP_REDIRECT_NOTICE
                    card = (
                        _build_feishu_personal_redirect_notice_card(
                            PERSONAL_INTEGRATION_GROUP_REDIRECT_NOTICE
                        )
                        if ch == "feishu"
                        else None
                    )
                else:
                    text = str(payload.get("text") or "")
                    card = (
                        payload.get("card")
                        if isinstance(payload.get("card"), dict)
                        else None
                    )
                wait_for_timeout_s = (
                    request_timeout_s + RETRY_CLIENT_CLASSIFY_SLACK_S
                )
                gateway_request_timeout_s = resolve_gateway_delivery_read_timeout_s(
                    request_timeout_s
                )
                gateway_wait_for_timeout_s = (
                    gateway_request_timeout_s + RETRY_CLIENT_CLASSIFY_SLACK_S
                )
                if use_gateway_transport and automation_gateway:
                    raw_delivery_id = str(row.get("delivery_id") or "").strip()
                    if not raw_delivery_id:
                        native_send_started = False
                        await _invoke_mark_delivery(
                            mark_delivery_fn,
                            exec_id,
                            ch,
                            tgt,
                            status="failed",
                            error_code="missing_delivery_id",
                            expected_status="pending",
                            expected_attempt_count=claimed_attempt_count,
                        )
                        row_claimed = False
                        continue
                    native_send_started = True
                    bridge_res = await asyncio.wait_for(
                        post_automation_gateway_notify(
                            raw_delivery_id,
                            target=tgt,
                            timeout_s=gateway_request_timeout_s,
                        ),
                        timeout=gateway_wait_for_timeout_s,
                    )
                elif use_gateway_transport:
                    native_send_started = True
                    gateway_kwargs: dict[str, Any] = {"run_id": exec_id}
                    if _callable_accepts_kwarg(
                        data_task_notify_fn, "timeout_s"
                    ):
                        gateway_kwargs["timeout_s"] = gateway_request_timeout_s
                    bridge_res = await asyncio.wait_for(
                        data_task_notify_fn([tgt], **gateway_kwargs),
                        timeout=gateway_wait_for_timeout_s,
                    )
                else:
                    bridge_res = await asyncio.wait_for(
                        dispatch_target_with_payload(
                            post_notify_fn,
                            [tgt],
                            text,
                            card,
                            payload,
                            run_id=exec_id,
                            channel=ch,
                        ),
                        timeout=wait_for_timeout_s,
                    )
                uncertain_code = extract_target_uncertain_code(tgt, bridge_res)
                if uncertain_code is not None:
                    uncertain_error_code = uncertain_code
                    transport_outcome_uncertain_or_sent = True
                    await _invoke_mark_delivery(
                        mark_delivery_fn,
                        exec_id,
                        ch,
                        tgt,
                        status="pending",
                        error_code=uncertain_code,
                        expected_status="pending",
                        expected_attempt_count=claimed_attempt_count,
                    )
                    row_claimed = False
                    continue

                if isinstance(bridge_res, Mapping) and str(
                    bridge_res.get("status") or ""
                ).strip().lower() == "skipped":
                    native_send_started = False
                    transport_outcome_uncertain_or_sent = False
                    skip_code = str(
                        bridge_res.get("error_code")
                        or bridge_res.get("code")
                        or "skipped"
                    ).strip() or "skipped"
                    await _invoke_mark_delivery(
                        mark_delivery_fn,
                        exec_id,
                        ch,
                        tgt,
                        status="skipped",
                        reason=skip_code,
                        error_code=skip_code,
                        expected_status="pending",
                        expected_attempt_count=claimed_attempt_count,
                    )
                    row_claimed = False
                    continue

                outcomes, batch_err = _evaluate_target_results([tgt], bridge_res)
                if outcomes.get(tgt) is True:
                    uncertain_error_code = "delivery_uncertain"
                    transport_outcome_uncertain_or_sent = True
                    await _invoke_mark_delivery(
                        mark_delivery_fn,
                        exec_id,
                        ch,
                        tgt,
                        status="sent",
                        error_code=None,
                        expected_status="pending",
                        expected_attempt_count=claimed_attempt_count,
                    )
                    sent_count += 1
                else:
                    native_send_started = False
                    transport_outcome_uncertain_or_sent = False
                    fail_error_code = _extract_retry_target_error_code(
                        tgt,
                        bridge_res,
                        batch_err,
                        use_gateway_transport=use_gateway_transport,
                    )
                    await _invoke_mark_delivery(
                        mark_delivery_fn,
                        exec_id,
                        ch,
                        tgt,
                        status="failed",
                        error_code=fail_error_code,
                        expected_status="pending",
                        expected_attempt_count=claimed_attempt_count,
                    )
                    if (
                        fail_error_code.lower() in NON_RETRYABLE_TERMINAL_ERROR_CODES
                        or (
                            claimed_attempt_count is not None
                            and claimed_attempt_count >= max_attempts
                        )
                    ):
                        await sync_terminal_undelivered_execution(
                            exec_id,
                            max_attempts=max_attempts,
                            fallback_entry=(ch, tgt, fail_error_code),
                        )
                row_claimed = False
            except asyncio.CancelledError:
                if row_claimed:
                    try:
                        if use_gateway_transport and native_send_started:
                            await _shielded_mark_uncertain(
                                mark_delivery_fn,
                                exec_id,
                                ch,
                                tgt,
                                error_code=uncertain_error_code,
                                expected_status="pending",
                                expected_attempt_count=claimed_attempt_count,
                            )
                        else:
                            await _shielded_mark_failed(
                                mark_delivery_fn,
                                exec_id,
                                ch,
                                tgt,
                                error_code="CancelledError",
                                expected_status="pending",
                                expected_attempt_count=claimed_attempt_count,
                            )
                    finally:
                        row_claimed = False
                raise
            except Exception as retry_exc:
                is_timeout_exc = isinstance(
                    retry_exc,
                    (
                        asyncio.TimeoutError,
                        TimeoutError,
                        httpx.TimeoutException,
                        httpx.TransportError,
                    ),
                ) and not isinstance(
                    retry_exc, (httpx.ConnectTimeout, httpx.ConnectError)
                )
                exc_code = getattr(retry_exc, "code", None)
                preserve_uncertain = bool(
                    use_gateway_transport
                    and native_send_started
                    and (
                        transport_outcome_uncertain_or_sent
                        or is_timeout_exc
                        or is_uncertain_notify_error_code(exc_code)
                    )
                )
                status_code = getattr(
                    getattr(retry_exc, "response", None), "status_code", None
                )
                err_code = (
                    str(exc_code)
                    if is_uncertain_notify_error_code(exc_code)
                    else (
                        uncertain_error_code
                        if preserve_uncertain
                        else (
                            f"http_{status_code}"
                            if status_code
                            else type(retry_exc).__name__
                        )
                    )
                )
                target_status = "pending" if preserve_uncertain else "failed"
                if row_claimed:
                    try:
                        if preserve_uncertain:
                            await _shielded_mark_uncertain(
                                mark_delivery_fn,
                                exec_id,
                                ch,
                                tgt,
                                error_code=err_code,
                                expected_status="pending",
                                expected_attempt_count=claimed_attempt_count,
                            )
                        else:
                            try:
                                await _invoke_mark_delivery(
                                    mark_delivery_fn,
                                    exec_id,
                                    ch,
                                    tgt,
                                    status=target_status,
                                    error_code=err_code,
                                    expected_status="pending",
                                    expected_attempt_count=claimed_attempt_count,
                                )
                            except asyncio.CancelledError:
                                await _shielded_mark_failed(
                                    mark_delivery_fn,
                                    exec_id,
                                    ch,
                                    tgt,
                                    error_code=err_code,
                                    expected_status="pending",
                                    expected_attempt_count=claimed_attempt_count,
                                )
                                raise
                            except Exception:
                                pass
                    finally:
                        row_claimed = False
                logger.warning(
                    "[DALTON_NOTIFY] Retry row failed for execution_id=%s: error_type=%s",
                    exec_id,
                    type(retry_exc).__name__,
                )
        await _catch_up_terminal_report_failure_alerts(
            max_attempts=max_attempts,
            lookback_hours=lookback_hours,
            limit=limit,
            uncertain_codes=uncertain_codes_list,
        )
        from src.dalton.settings import is_failure_notice_enabled

        if is_failure_notice_enabled() and time.monotonic() - started_at < max_duration_s:
            from src.dalton.notify.failure_receipts import process_due_failure_notices

            fn_stats = await process_due_failure_notices(
                limit=limit,
                max_duration_s=max(1.0, max_duration_s - (time.monotonic() - started_at)),
            )
            sent_count += int(fn_stats.get("sent") or 0)
    except Exception as scan_exc:
        logger.warning(
            "[DALTON_NOTIFY] Retry scan failed: error_type=%s",
            type(scan_exc).__name__,
        )
    return sent_count


_REPORT_AUTH_SKIP_CODES = frozenset(
    {
        "toggle_off",
        "target_removed",
        "target_revoked",
        "target_not_routed",
        "no_authorized_target",
        "profile_invalid",
        "task_disabled",
        "dalton_disabled",
        "report_recovered",
        "unit_unbound_or_archived",
        "unit_rebound",
        "unit_binding_changed",
        "not_unit_lead_analyst",
        "unit_managed_dm_only",
        "workspace_unreadable",
    }
)
# The parent card is still unresolved. Leaving the notice pending lets a later
# scan send it or skip it; marking it failed would consume the notice.
_REPORT_AUTH_HOLD_CODES = frozenset({"parent_unresolved"})
_ACCEPTED_TRANSPORT_WORDS = frozenset({"accepted", "started", "queued"})
_UNRESOLVED_ITEM_STATUSES = frozenset(
    {"in_flight", "unknown", "partial", "gateway_restarted"}
)


def _kw_if_accepted(fn: Any, values: Mapping[str, Any]) -> dict[str, Any]:
    """Keep only keyword arguments ``fn`` declares."""
    accepted: dict[str, Any] = {}
    for key, value in values.items():
        if value is None:
            continue
        if _callable_accepts_kwarg(fn, str(key)):
            accepted[str(key)] = value
    return accepted


def _coerce_claim_result(result: Any) -> tuple[bool, int | None]:
    if isinstance(result, tuple):
        claimed = bool(result[0]) if result else False
        raw_attempt = result[1] if len(result) > 1 else None
        if raw_attempt is None:
            return claimed, None
        try:
            return claimed, int(raw_attempt)
        except (TypeError, ValueError):
            return claimed, None
    return bool(result), None


def _saved_report_attempt(row: Mapping[str, Any]) -> int:
    try:
        return int(row.get("attempt_count") or 0)
    except (TypeError, ValueError):
        return 0


def _report_dispatch_timeout_s(
    started_at: float | None,
    max_duration_s: float | None,
) -> float | None:
    """Bound one gateway call. ``None`` means the remaining budget is too small to start."""
    base = resolve_gateway_delivery_read_timeout_s(float(get_notify_http_timeout_s()))
    if started_at is None or max_duration_s is None:
        return base
    raw_remaining = _remaining_retry_wall_budget_s(float(started_at), float(max_duration_s))
    if raw_remaining < RETRY_GATEWAY_MIN_REMAINING_BUDGET_S:
        return None
    return resolve_gateway_delivery_read_timeout_s(
        min(base, raw_remaining - RETRY_GATEWAY_WRITE_RESERVE_S)
    )


def _unresolved_saved_item_code(auth: Mapping[str, Any]) -> str | None:
    """Return the outer uncertain code when any saved item is still unresolved."""
    items = auth.get("items")
    if not isinstance(items, list):
        return None
    found = {
        str(item.get("existing_status") or "").strip().lower()
        for item in items
        if isinstance(item, Mapping)
    }
    for code in ("in_flight", "unknown", "partial", "gateway_restarted"):
        if code in found and code in _UNRESOLVED_ITEM_STATUSES:
            return code
    return None


def _extract_native_target_error_message(
    target: str,
    transport_res: Mapping[str, Any],
) -> str:
    results = transport_res.get("results")
    if isinstance(results, list):
        for item in results:
            if (
                isinstance(item, Mapping)
                and str(item.get("target") or "").strip() == str(target or "").strip()
            ):
                msg = str(
                    item.get("error_message") or item.get("message") or ""
                ).strip()
                if msg:
                    return msg
    return str(
        transport_res.get("error_message") or transport_res.get("message") or ""
    ).strip()


def _extract_native_target_platform_error_code(
    target: str,
    transport_res: Mapping[str, Any],
) -> str:
    results = transport_res.get("results")
    if isinstance(results, list):
        for item in results:
            if (
                isinstance(item, Mapping)
                and str(item.get("target") or "").strip() == str(target or "").strip()
            ):
                pcode = str(item.get("platform_error_code") or "").strip()
                if pcode:
                    return pcode
    return str(transport_res.get("platform_error_code") or "").strip()


def _classify_native_target_result(
    target: str,
    transport_res: Any,
) -> tuple[str, str | None]:
    """Classify one gateway response. Accepted, started, and queued are not sent."""
    uncertain = extract_target_uncertain_code(target, transport_res)
    if uncertain is not None:
        return "uncertain", uncertain
    if not isinstance(transport_res, Mapping):
        return "failed", "target_failed"
    top = str(transport_res.get("status") or "").strip().lower()
    matched: Mapping[str, Any] | None = None
    results = transport_res.get("results")
    if isinstance(results, list):
        for item in results:
            if (
                isinstance(item, Mapping)
                and str(item.get("target") or "").strip() == str(target or "").strip()
            ):
                matched = item
                break
    item_status = (
        str(matched.get("status") or "").strip().lower() if matched is not None else ""
    )
    if top in _ACCEPTED_TRANSPORT_WORDS or item_status in _ACCEPTED_TRANSPORT_WORDS:
        word = item_status if item_status in _ACCEPTED_TRANSPORT_WORDS else top
        return "failed", word
    if top == "skipped":
        code = str(
            transport_res.get("error_code") or transport_res.get("code") or "skipped"
        ).strip() or "skipped"
        return "skipped", code
    if top == "sent":
        if matched is None or (
            matched.get("ok") is not False and item_status in {"", "sent"}
        ):
            return "sent", None
        code = str(
            matched.get("error_code") or matched.get("error") or item_status or "target_failed"
        ).strip() or "target_failed"
        err_msg = _extract_native_target_error_message(target, transport_res)
        if is_card_limit_not_allowed(code, err_msg):
            return "failed", CARD_LIMIT_EXCEEDED_ERROR_CODE
        return "failed", code
    if matched is not None:
        code = str(
            matched.get("error_code") or matched.get("error") or item_status or "target_failed"
        ).strip() or "target_failed"
    else:
        code = str(
            transport_res.get("error_code") or transport_res.get("error") or "target_failed"
        ).strip() or "target_failed"
    err_msg = _extract_native_target_error_message(target, transport_res)
    if is_card_limit_not_allowed(code, err_msg):
        return "failed", CARD_LIMIT_EXCEEDED_ERROR_CODE
    return "failed", code


def _transport_exception_is_uncertain(exc: BaseException) -> bool:
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return True
    if isinstance(exc, (httpx.ConnectTimeout, httpx.ConnectError)):
        return False
    return isinstance(exc, (httpx.TimeoutException, httpx.TransportError))


def _exception_error_code(exc: BaseException) -> str:
    code = getattr(exc, "code", None)
    if is_uncertain_notify_error_code(code):
        return str(code).strip().lower()
    status_code = getattr(getattr(exc, "response", None), "status_code", None)
    if status_code:
        return f"http_{status_code}"
    return type(exc).__name__


async def _load_saved_report_rows(
    loader: Callable[..., Awaitable[Any]],
    execution_id: str,
    conn: Any,
) -> list[dict[str, Any]]:
    loaded = await loader(execution_id, **_kw_if_accepted(loader, {"conn": conn}))
    if not isinstance(loaded, list):
        return []
    return [dict(row) for row in loaded if isinstance(row, Mapping)]


_CLAIMABLE_DELIVERY_SOURCES = {
    "automation_report": "automation_report",
    "automation_report_failure_alert": "automation_report_failure_alert",
    "card_push": "card_push",
}


async def _claim_saved_delivery_source(
    execution_id: str,
    channel: str,
    target: str,
    *,
    source: str,
    max_attempts: int = 3,
    stale_pending_minutes: int = 10,
    conn: Any = None,
) -> tuple[bool, int | None]:
    """Claim one saved row of ``source``. Does not insert or rewrite the payload."""
    literal = _CLAIMABLE_DELIVERY_SOURCES.get(source)
    exec_id = (execution_id or "").strip()
    ch = (channel or "").strip().lower()
    tgt = (target or "").strip()
    if literal is None or not (exec_id and ch and tgt):
        return False, None
    bounded_attempts = max(1, int(max_attempts))
    connection_cm = get_db_connection(conn) if conn is not None else get_db_connection()
    async with connection_cm as held:
        async with held.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                UPDATE dalton_notify_deliveries
                SET status = 'pending',
                    error_code = NULL,
                    attempt_count = attempt_count + 1,
                    updated_at = NOW()
                WHERE lower(execution_id) = lower(%s)
                  AND channel = %s
                  AND target = %s
                  AND COALESCE(payload_json ->> 'source', '') = '{literal}'
                  AND attempt_count < %s
                  -- DALTON-HOOK(company-automations): a report of a deleted automation is never claimed
                  AND (
                      btrim(COALESCE(automation_id, '')) !~* (
                          '^[0-9a-f]{{8}}-[0-9a-f]{{4}}-'
                          || '[0-9a-f]{{4}}-[0-9a-f]{{4}}-'
                          || '[0-9a-f]{{12}}$'
                      )
                      OR EXISTS (
                          SELECT 1
                          FROM automations AS a
                          WHERE a.automation_id::text = dalton_notify_deliveries.automation_id
                            AND a.deleted_at IS NULL
                      )
                  )
                  AND (
                      (
                          status = 'pending'
                          AND attempt_count = 0
                          AND COALESCE(error_code, '') <> ALL(%s)
                      )
                      OR (
                          status = 'failed'
                          AND COALESCE(error_code, '') <> 'attempts_exhausted'
                          AND COALESCE(error_code, '') <> ALL(%s)
                      )
                      OR (
                          status = 'pending'
                          AND attempt_count > 0
                          AND COALESCE(error_code, '') <> ALL(%s)
                          AND updated_at <= NOW() - make_interval(mins => %s)
                      )
                  )
                RETURNING delivery_id, attempt_count
                """,
                (
                    exec_id,
                    ch,
                    tgt,
                    bounded_attempts,
                    sorted(UNCERTAIN_NOTIFY_ERROR_CODES),
                    sorted(UNCERTAIN_NOTIFY_ERROR_CODES),
                    sorted(UNCERTAIN_NOTIFY_ERROR_CODES),
                    int(stale_pending_minutes),
                ),
            )
            row = await cur.fetchone()
    if row is None:
        return False, None
    if isinstance(row, Mapping):
        raw_attempt = row.get("attempt_count")
        try:
            return True, int(raw_attempt) if raw_attempt is not None else 1
        except (TypeError, ValueError):
            return True, 1
    if isinstance(row, (tuple, list)) and len(row) >= 2 and row[1] is not None:
        try:
            return True, int(row[1])
        except (TypeError, ValueError):
            return True, 1
    return True, 1


async def claim_saved_report_delivery(
    execution_id: str,
    channel: str,
    target: str,
    *,
    max_attempts: int = 3,
    stale_pending_minutes: int = 10,
    conn: Any = None,
) -> tuple[bool, int | None]:
    """Claim one saved report row. Does not insert a row and does not rewrite the payload.

    Pending ``attempt_count = 0`` is claimable. Failed rows and stale pending rows
    are claimable while ``attempt_count`` is below ``max_attempts``. Uncertain
    native errors stay excluded. A missing report row is left missing.
    """
    return await _claim_saved_delivery_source(
        execution_id,
        channel,
        target,
        source="automation_report",
        max_attempts=max_attempts,
        stale_pending_minutes=stale_pending_minutes,
        conn=conn,
    )


async def claim_saved_failure_alert(
    execution_id: str,
    channel: str,
    target: str,
    *,
    max_attempts: int = 3,
    stale_pending_minutes: int = 10,
    conn: Any = None,
) -> tuple[bool, int | None]:
    """Claim one saved failure notice. Does not insert a row or rewrite its payload."""
    return await _claim_saved_delivery_source(
        execution_id,
        channel,
        target,
        source="automation_report_failure_alert",
        max_attempts=max_attempts,
        stale_pending_minutes=stale_pending_minutes,
        conn=conn,
    )


async def claim_saved_card_push(
    execution_id: str,
    channel: str,
    target: str,
    *,
    max_attempts: int = 3,
    stale_pending_minutes: int = 10,
    conn: Any = None,
) -> tuple[bool, int | None]:
    """Claim one saved card-push row (``execution_id`` is the push id)."""
    return await _claim_saved_delivery_source(
        execution_id,
        channel,
        target,
        source="card_push",
        max_attempts=max_attempts,
        stale_pending_minutes=stale_pending_minutes,
        conn=conn,
    )


async def _mark_saved_report_row(
    marker: Callable[..., Awaitable[Any]],
    execution_id: str,
    channel: str,
    target: str,
    *,
    status: str,
    error_code: str | None,
    expected_status: str | tuple[str, ...],
    expected_attempt_count: int | None,
    platform_error_code: str | None = None,
    error_message: str | None = None,
) -> None:
    await _invoke_mark_delivery(
        marker,
        execution_id,
        channel,
        target,
        status=status,
        error_code=error_code,
        platform_error_code=platform_error_code,
        error_message=error_message,
        expected_status=expected_status,
        expected_attempt_count=expected_attempt_count,
    )


async def _reconcile_saved_report_row(
    reconciler: Callable[..., Awaitable[Any]],
    row: Mapping[str, Any],
    conn: Any,
) -> bool:
    kwargs = _kw_if_accepted(
        reconciler,
        {"conn": conn, "allow_retry_candidate_statuses": True},
    )
    return bool(await reconciler(row, **kwargs))


async def _dispatch_one_saved_report_target(
    execution_id: str,
    row: Mapping[str, Any],
    *,
    loader: Callable[..., Awaitable[Any]],
    authorizer: Callable[..., Awaitable[Any]],
    claimer: Callable[..., Awaitable[Any]],
    marker: Callable[..., Awaitable[Any]],
    reconciler: Callable[..., Awaitable[Any]],
    notifier: Callable[..., Awaitable[Any]],
    conn: Any,
    max_attempts: int,
    stale_pending_minutes: int,
    resolve_enabled_fn: Callable[[str | None], Awaitable[bool]] | None,
    resolve_overrides_fn: Callable[[str | None], Awaitable[Mapping[str, bool]]] | None,
    resolve_targets_fn: Callable[[str | None], Awaitable[Sequence[str]]] | None,
    resolve_routes_fn: Callable[[str | None], Awaitable[Mapping[str, Sequence[str]]]] | None,
    is_admin_fn: Callable[[str | None], Awaitable[bool]] | None,
    started_at: float | None,
    max_duration_s: float | None,
) -> bool:
    """Send one saved target. Returns True when the caller should stop the batch."""
    status = str(row.get("status") or "").strip().lower()
    error_code = str(row.get("error_code") or "").strip().lower()
    attempt = _saved_report_attempt(row)
    channel = str(row.get("channel") or "").strip().lower()
    target = str(row.get("target") or "").strip()
    if not channel or not target or status in {"sent", "skipped"}:
        return False
    from src.dalton.capabilities import is_channel_target_enabled

    if not is_channel_target_enabled(target, channel=channel):
        return False
    if await _reconcile_saved_report_row(reconciler, row, conn):
        return False
    if (
        is_uncertain_notify_error_code(error_code)
        or error_code in NON_RETRYABLE_TERMINAL_ERROR_CODES
        or attempt >= max_attempts
    ):
        return False
    if _report_dispatch_timeout_s(started_at, max_duration_s) is None:
        return True

    loaded_status: str | tuple[str, ...] = (
        status if status in {"pending", "failed"} else ("pending", "failed")
    )
    claimed_attempt: int | None = None
    send_started = False
    post_send_uncertain = False
    raw_row_payload = row.get("payload_json")
    row_delivery_source = (
        str(raw_row_payload.get("source") or "").strip() or None
        if isinstance(raw_row_payload, Mapping)
        else None
    )
    try:
        auth = await authorizer(
            run_id=execution_id,
            target=target,
            **_kw_if_accepted(
                authorizer,
                {
                    "conn": conn,
                    "delivery_source": row_delivery_source,
                    "resolve_enabled_fn": resolve_enabled_fn,
                    "resolve_overrides_fn": resolve_overrides_fn,
                    "resolve_targets_fn": resolve_targets_fn,
                    "resolve_routes_fn": resolve_routes_fn,
                    "is_admin_fn": is_admin_fn,
                },
            ),
        )
        authorized = bool(auth.get("authorized")) if isinstance(auth, Mapping) else False
        if not authorized:
            code = "not_allowed"
            if isinstance(auth, Mapping):
                code = str(auth.get("code") or code).strip() or code
            if code in _REPORT_AUTH_HOLD_CODES:
                return False
            await _mark_saved_report_row(
                marker,
                execution_id,
                channel,
                target,
                status="skipped" if code in _REPORT_AUTH_SKIP_CODES else "failed",
                error_code=code,
                expected_status=loaded_status,
                expected_attempt_count=attempt,
            )
            return False

        unresolved_item = (
            _unresolved_saved_item_code(auth) if isinstance(auth, Mapping) else None
        )
        if unresolved_item:
            await _mark_saved_report_row(
                marker,
                execution_id,
                channel,
                target,
                status="pending",
                error_code=unresolved_item,
                expected_status=loaded_status,
                expected_attempt_count=attempt,
            )
            return False

        timeout_s = _report_dispatch_timeout_s(started_at, max_duration_s)
        if timeout_s is None:
            return True
        claimed, claimed_attempt = _coerce_claim_result(
            await claimer(
                execution_id,
                channel,
                target,
                **_kw_if_accepted(
                    claimer,
                    {
                        "max_attempts": max_attempts,
                        "stale_pending_minutes": stale_pending_minutes,
                    },
                ),
            )
        )
        if not claimed:
            return False
        timeout_s = _report_dispatch_timeout_s(started_at, max_duration_s)
        if timeout_s is None:
            await _release_unstarted_retry_claim(
                execution_id,
                channel,
                target,
                claimed_attempt_count=claimed_attempt,
                restored_error_code="not_started",
                mark_delivery_fn=marker,
            )
            return True

        notify_kwargs: dict[str, Any] = {"run_id": execution_id}
        if _callable_accepts_kwarg(notifier, "timeout_s"):
            notify_kwargs["timeout_s"] = timeout_s
        send_started = True
        transport = await asyncio.wait_for(
            notifier([target], **notify_kwargs),
            timeout=timeout_s + RETRY_CLIENT_CLASSIFY_SLACK_S,
        )
        kind, code = _classify_native_target_result(target, transport)
        if kind in {"sent", "uncertain"}:
            post_send_uncertain = True
        if kind == "uncertain":
            await _shielded_mark_uncertain(
                marker,
                execution_id,
                channel,
                target,
                error_code=code or "delivery_uncertain",
                expected_status="pending",
                expected_attempt_count=claimed_attempt,
            )
            return False
        if kind == "sent":
            fresh_rows = await _load_saved_report_rows(loader, execution_id, conn)
            fresh = next(
                (
                    item
                    for item in fresh_rows
                    if str(item.get("channel") or "").strip().lower() == channel
                    and str(item.get("target") or "").strip() == target
                ),
                dict(row),
            )
            if not await _reconcile_saved_report_row(reconciler, fresh, conn):
                await _shielded_mark_uncertain(
                    marker,
                    execution_id,
                    channel,
                    target,
                    error_code="delivery_uncertain",
                    expected_status="pending",
                    expected_attempt_count=claimed_attempt,
                )
            return False
        err_msg = ""
        platform_code = ""
        if kind == "failed":
            err_msg = _extract_native_target_error_message(target, transport)
            platform_code = _extract_native_target_platform_error_code(target, transport)
            if channel == "feishu" and (err_msg or platform_code):
                raw_payload = row.get("payload_json")
                report_profile = (
                    str(raw_payload.get("profile") or "").strip()
                    if isinstance(raw_payload, Mapping)
                    else ""
                )
                log_feishu_card_rejection(
                    profile=report_profile,
                    error_message=err_msg,
                    feishu_code=platform_code or None,
                    error_code=code or "target_failed",
                    execution_id=execution_id,
                    target=target,
                )
        await _mark_saved_report_row(
            marker,
            execution_id,
            channel,
            target,
            status="skipped" if kind == "skipped" else "failed",
            error_code=code or ("skipped" if kind == "skipped" else "target_failed"),
            platform_error_code=platform_code or None,
            error_message=err_msg or None,
            expected_status="pending",
            expected_attempt_count=claimed_attempt,
        )
        return False
    except asyncio.CancelledError:
        if send_started:
            await _shielded_mark_uncertain(
                marker,
                execution_id,
                channel,
                target,
                error_code="delivery_uncertain",
                expected_status="pending",
                expected_attempt_count=claimed_attempt,
            )
        elif claimed_attempt is not None:
            await _release_unstarted_retry_claim(
                execution_id,
                channel,
                target,
                claimed_attempt_count=claimed_attempt,
                restored_error_code="not_started",
                mark_delivery_fn=marker,
            )
        raise
    except Exception as exc:
        if send_started and (
            post_send_uncertain
            or _transport_exception_is_uncertain(exc)
            or is_uncertain_notify_error_code(getattr(exc, "code", None))
        ):
            uncertain_code = _exception_error_code(exc)
            if not is_uncertain_notify_error_code(uncertain_code):
                uncertain_code = "delivery_uncertain"
            await _shielded_mark_uncertain(
                marker,
                execution_id,
                channel,
                target,
                error_code=uncertain_code,
                expected_status="pending",
                expected_attempt_count=claimed_attempt,
            )
        elif claimed_attempt is not None:
            await _mark_saved_report_row(
                marker,
                execution_id,
                channel,
                target,
                status="failed",
                error_code=_exception_error_code(exc),
                expected_status="pending",
                expected_attempt_count=claimed_attempt,
            )
        else:
            await _mark_saved_report_row(
                marker,
                execution_id,
                channel,
                target,
                status="failed",
                error_code=_exception_error_code(exc),
                expected_status=loaded_status,
                expected_attempt_count=attempt,
            )
        logger.warning(
            "[DALTON_NOTIFY] Report dispatch failed for execution_id=%s target=%s: error_type=%s",
            execution_id,
            target,
            type(exc).__name__,
        )
        return False


async def dispatch_automation_report(
    execution_id: str,
    *,
    conn: Any = None,
    notify_fn: Callable[..., Awaitable[Any]] | None = None,
    reconcile_row_fn: Callable[..., Awaitable[Any]] | None = None,
    claim_fn: Callable[..., Awaitable[Any]] | None = None,
    mark_fn: Callable[..., Awaitable[Any]] | None = None,
    authorize_fn: Callable[..., Awaitable[Any]] | None = None,
    load_rows_fn: Callable[..., Awaitable[Any]] | None = None,
    create_failure_alert: bool = True,
    max_attempts: int = 3,
    stale_pending_minutes: int = 10,
    resolve_enabled_fn: Callable[[str | None], Awaitable[bool]] | None = None,
    resolve_overrides_fn: Callable[[str | None], Awaitable[Mapping[str, bool]]] | None = None,
    resolve_targets_fn: Callable[[str | None], Awaitable[Sequence[str]]] | None = None,
    resolve_routes_fn: Callable[[str | None], Awaitable[Mapping[str, Sequence[str]]]] | None = None,
    is_admin_fn: Callable[[str | None], Awaitable[bool]] | None = None,
    started_at: float | None = None,
    max_duration_s: float | None = None,
) -> dict[str, Any]:
    """Send the saved report for ``execution_id`` through the native gateway.

    The body and recipients come from the saved rows. Each eligible target is
    authorized, claimed, and posted once as
    ``notify([target], run_id=execution_id, timeout_s=...)``. The claim
    connection is released before that post. An item still ``in_flight``,
    ``unknown``, ``partial``, or ``gateway_restarted`` is not claimed or
    posted; the outer row stays pending with that uncertain code and the same
    attempt. Durable confirmation is the saved status view after every
    intended target's native items are ``sent``. When this function loads the
    saved card rows itself, a certain terminal card failure inserts one
    failure notice. Injected loaders and failure-notice sends do not.
    """
    from src.dalton.database import automation_reports as automation_reports

    exec_id = str(execution_id or "").strip()
    loader = load_rows_fn or automation_reports.load_execution_report_rows
    bounded_attempts = max(1, int(max_attempts))

    async def _after_send() -> None:
        if create_failure_alert and load_rows_fn is None:
            try:
                await automation_reports.ensure_report_failure_alert(
                    exec_id,
                    max_attempts=bounded_attempts,
                    conn=conn,
                    reconcile_row_fn=reconcile_row_fn,
                )
                await sync_terminal_undelivered_execution(
                    exec_id,
                    max_attempts=bounded_attempts,
                    conn=conn,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning(
                    "[DALTON_NOTIFY] Report failure alert was not saved for execution_id=%s",
                    exec_id,
                    exc_info=True,
                )
        elif create_failure_alert and load_rows_fn is not None and _notify_id_is_uuid(exec_id):
            try:
                latest_rows = await _load_saved_report_rows(loader, exec_id, conn)
                await sync_terminal_undelivered_execution(
                    exec_id,
                    max_attempts=bounded_attempts,
                    conn=conn,
                    rows=latest_rows,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

    return await dispatch_saved_card_batch(
        exec_id,
        load_rows_fn=loader,
        claim_fn=claim_fn or claim_saved_report_delivery,
        after_send=_after_send,
        conn=conn,
        notify_fn=notify_fn,
        reconcile_row_fn=reconcile_row_fn,
        mark_fn=mark_fn,
        authorize_fn=authorize_fn,
        max_attempts=bounded_attempts,
        stale_pending_minutes=stale_pending_minutes,
        resolve_enabled_fn=resolve_enabled_fn,
        resolve_overrides_fn=resolve_overrides_fn,
        resolve_targets_fn=resolve_targets_fn,
        resolve_routes_fn=resolve_routes_fn,
        is_admin_fn=is_admin_fn,
        started_at=started_at,
        max_duration_s=max_duration_s,
    )


async def dispatch_saved_card_batch(
    execution_id: str,
    *,
    load_rows_fn: Callable[..., Awaitable[Any]],
    claim_fn: Callable[..., Awaitable[Any]],
    after_send: Callable[[], Awaitable[None]] | None = None,
    conn: Any = None,
    notify_fn: Callable[..., Awaitable[Any]] | None = None,
    reconcile_row_fn: Callable[..., Awaitable[Any]] | None = None,
    mark_fn: Callable[..., Awaitable[Any]] | None = None,
    authorize_fn: Callable[..., Awaitable[Any]] | None = None,
    max_attempts: int = 3,
    stale_pending_minutes: int = 10,
    resolve_enabled_fn: Callable[[str | None], Awaitable[bool]] | None = None,
    resolve_overrides_fn: Callable[[str | None], Awaitable[Mapping[str, bool]]] | None = None,
    resolve_targets_fn: Callable[[str | None], Awaitable[Sequence[str]]] | None = None,
    resolve_routes_fn: Callable[[str | None], Awaitable[Mapping[str, Sequence[str]]]] | None = None,
    is_admin_fn: Callable[[str | None], Awaitable[bool]] | None = None,
    started_at: float | None = None,
    max_duration_s: float | None = None,
) -> dict[str, Any]:
    """Send every target of one saved card batch, then return its status view.

    ``load_rows_fn`` loads the batch rows (``execution_id`` = batch id) and
    ``claim_fn`` claims one row of that source. Saved reports and card pushes
    both go through here. ``after_send`` runs once after the targets, before
    the final reload.
    """
    from src.dalton.database import automation_reports as automation_reports
    from src.dalton.database.data_task_notifications import (
        authorize_data_task_notification_plan,
        reconcile_single_data_task_delivery_row,
    )

    exec_id = str(execution_id or "").strip()
    loader = load_rows_fn
    authorizer = authorize_fn or authorize_data_task_notification_plan
    claimer = claim_fn
    marker = mark_fn or mark_target_delivery
    reconciler = reconcile_row_fn or reconcile_single_data_task_delivery_row
    notifier = notify_fn or post_data_task_gateway_notify
    bounded_attempts = max(1, int(max_attempts))

    async def _saved_view() -> dict[str, Any]:
        return automation_reports.report_status_view(
            await _load_saved_report_rows(loader, exec_id, conn)
        )

    try:
        rows = await _load_saved_report_rows(loader, exec_id, conn)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.warning(
            "[DALTON_NOTIFY] Report dispatch could not load execution_id=%s",
            exec_id,
            exc_info=True,
        )
        return {
            "ok": False,
            "code": "dispatch_failed",
            "delivery_confirmed": False,
            "status": "pending",
            "targets": [],
            "results": [],
        }
    if not rows:
        return await _saved_view()

    for row in rows:
        try:
            stop = await _dispatch_one_saved_report_target(
                exec_id,
                row,
                loader=loader,
                authorizer=authorizer,
                claimer=claimer,
                marker=marker,
                reconciler=reconciler,
                notifier=notifier,
                conn=conn,
                max_attempts=bounded_attempts,
                stale_pending_minutes=int(stale_pending_minutes),
                resolve_enabled_fn=resolve_enabled_fn,
                resolve_overrides_fn=resolve_overrides_fn,
                resolve_targets_fn=resolve_targets_fn,
                resolve_routes_fn=resolve_routes_fn,
                is_admin_fn=is_admin_fn,
                started_at=started_at,
                max_duration_s=max_duration_s,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning(
                "[DALTON_NOTIFY] Report target failed for execution_id=%s",
                exec_id,
                exc_info=True,
            )
            continue
        if stop:
            break
    if after_send is not None:
        await after_send()
    try:
        return await _saved_view()
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.warning(
            "[DALTON_NOTIFY] Report dispatch could not reload execution_id=%s",
            exec_id,
            exc_info=True,
        )
        return {
            "ok": False,
            "code": "dispatch_failed",
            "delivery_confirmed": False,
            "status": "pending",
            "targets": [],
            "results": [],
        }


async def dispatch_report_failure_alert(
    execution_id: str,
    *,
    conn: Any = None,
    notify_fn: Callable[..., Awaitable[Any]] | None = None,
    reconcile_row_fn: Callable[..., Awaitable[Any]] | None = None,
    claim_fn: Callable[..., Awaitable[Any]] | None = None,
    mark_fn: Callable[..., Awaitable[Any]] | None = None,
    authorize_fn: Callable[..., Awaitable[Any]] | None = None,
    max_attempts: int = 3,
    stale_pending_minutes: int = 10,
    resolve_enabled_fn: Callable[[str | None], Awaitable[bool]] | None = None,
    resolve_overrides_fn: Callable[[str | None], Awaitable[Mapping[str, bool]]] | None = None,
    resolve_targets_fn: Callable[[str | None], Awaitable[Sequence[str]]] | None = None,
    resolve_routes_fn: Callable[[str | None], Awaitable[Mapping[str, Sequence[str]]]] | None = None,
    is_admin_fn: Callable[[str | None], Awaitable[bool]] | None = None,
    started_at: float | None = None,
    max_duration_s: float | None = None,
) -> dict[str, Any]:
    """Send one saved failure notice, or skip it when the cards recovered.

    The notice is claimed and posted through the same native plan path as a
    saved report. Its own failure retries only this row. It does not create
    another notice.
    """
    from src.dalton.database.automation_reports import (
        failure_alert_still_required,
        load_execution_failure_alert_rows,
        report_status_view,
    )

    still_required = await failure_alert_still_required(
        execution_id,
        max_attempts=max_attempts,
        conn=conn,
        reconcile_row_fn=reconcile_row_fn,
        mark_fn=mark_fn,
    )
    if not still_required:
        view = report_status_view(
            await load_execution_failure_alert_rows(execution_id, conn=conn)
        )
        if view.get("ok"):
            view["code"] = "report_recovered"
        return view
    return await dispatch_automation_report(
        execution_id,
        conn=conn,
        notify_fn=notify_fn,
        reconcile_row_fn=reconcile_row_fn,
        claim_fn=claim_fn or claim_saved_failure_alert,
        mark_fn=mark_fn,
        authorize_fn=authorize_fn,
        load_rows_fn=load_execution_failure_alert_rows,
        create_failure_alert=False,
        max_attempts=max_attempts,
        stale_pending_minutes=stale_pending_minutes,
        resolve_enabled_fn=resolve_enabled_fn,
        resolve_overrides_fn=resolve_overrides_fn,
        resolve_targets_fn=resolve_targets_fn,
        resolve_routes_fn=resolve_routes_fn,
        is_admin_fn=is_admin_fn,
        started_at=started_at,
        max_duration_s=max_duration_s,
    )


async def on_automation_settled(
    *,
    automation: Mapping[str, Any],
    execution_id: str,
    thread_id: str | None = None,
    run_id: str | None = None,
    workspace_id: str | None = None,
    final_text: str | None = None,
    coverage_unit_id: Any = None,
    coverage_unit_version: Any = None,
    execution_delivery: Any = None,
    execution_delivery_result: Any = None,
    resolve_enabled_fn: Callable[[str | None], Awaitable[bool]] = resolve_dalton_notify_enabled,
    resolve_overrides_fn: Callable[[str | None], Awaitable[dict[str, bool]]] = resolve_dalton_notify_overrides,
    resolve_targets_fn: Callable[[str | None], Awaitable[list[str]]] = resolve_dalton_notify_targets,
    resolve_routes_fn: Callable[[str | None], Awaitable[dict[str, list[str]]]] = resolve_dalton_notify_routes,
    is_admin_fn: Callable[[str | None], Awaitable[bool]] | None = None,
    get_verdict_fn: Callable[..., Awaitable[dict[str, Any] | None]] = get_verdict_for_execution,
    claim_target_fn: Callable[..., Awaitable[bool]] = claim_target_delivery,
    mark_target_fn: Callable[..., Awaitable[None]] = mark_target_delivery,
    claim_execution_fn: Callable[[str], Awaitable[bool]] | None = None,
    post_notify_fn: Callable[..., Awaitable[dict[str, Any]]] = post_bridge_notify,
    frontend_url_fn: Callable[[], str] = get_dalton_frontend_url,
    report_status_fn: Callable[..., Awaitable[bool]] | None = None,
) -> bool:
    """Send a personal Feishu Card 2.0 / Discord DM when an eligible Dalton automation completes.

    A task with a validated report profile does not build that generic message.
    The return value is whether this execution's saved report is fully sent.
    A missing or quiet report is not sent.

    Otherwise dispatches one bridge ``/notify`` request per target and records
    per-target status in ``dalton_notify_deliveries`` without touching
    ``automation_executions.delivery_result``. Any failure after claiming a
    target marks all unfinalized claimed targets as ``failed``. Returns ``True``
    iff at least one target was delivered successfully.
    """
    from src.dalton.capabilities import CapabilityId, has_capability

    if post_notify_fn is post_bridge_notify and not has_capability(
        CapabilityId.CHANNEL_GATEWAY
    ):
        return False
    ws_for_verdict = (workspace_id or "").strip() or None
    pending_targets: list[tuple[str, str]] = []
    try:
        if not isinstance(automation, Mapping) or is_excluded_automation_for_notify(
            automation
        ):
            return False

        from src.dalton.database.automation_reports import (
            automation_has_validated_report_profile,
            ensure_report_failure_alert,
            read_execution_report_confirmed,
        )
        from src.dalton.notify.delivery_mutex import execution_has_upstream_delivery

        if automation_has_validated_report_profile(automation):
            reader = report_status_fn or read_execution_report_confirmed
            confirmed = bool(await reader(execution_id))
            try:
                await ensure_report_failure_alert(execution_id)
                if not confirmed:
                    await sync_terminal_undelivered_execution(execution_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning(
                    "[DALTON_NOTIFY] Settlement did not save a report failure alert for execution_id=%s",
                    execution_id,
                    exc_info=True,
                )
            return confirmed

        if execution_has_upstream_delivery(execution_delivery, execution_delivery_result):
            logger.info(
                "[DALTON_NOTIFY] Skipping Dalton notify on settlement for execution_id=%s "
                "automation_id=%s name=%r: execution already registered upstream delivery",
                execution_id,
                str(automation.get("automation_id") or "").strip(),
                str(automation.get("name") or "").strip(),
            )
            return False

        classification = classify_automation_for_notify(automation)

        user_id = str(automation.get("user_id") or "").strip()
        ws_id_notify = str(workspace_id or automation.get("workspace_id") or "").strip()
        clean_stamped_unit_id = str(coverage_unit_id or "").strip()
        clean_stamped_unit_version = _normalize_coverage_unit_version(coverage_unit_version)
        gate_ok, _gate_reason, active_unit_id, gate_include_chats = await _resolve_unit_managed_notify_gate(
            user_id,
            ws_id_notify,
            automation,
            stamped_unit_id=clean_stamped_unit_id,
            stamped_unit_version=clean_stamped_unit_version,
        )
        if not gate_ok:
            return False
        allowed, _, targets = await evaluate_user_notify_eligibility(
            user_id,
            automation,
            include_chat_targets=gate_include_chats,
            execution_delivery=execution_delivery,
            execution_delivery_result=execution_delivery_result,
            resolve_enabled_fn=resolve_enabled_fn,
            resolve_overrides_fn=resolve_overrides_fn,
            resolve_targets_fn=resolve_targets_fn,
            resolve_routes_fn=resolve_routes_fn,
            is_admin_fn=is_admin_fn,
        )
        if not allowed or not targets:
            return False

        from src.dalton.capabilities import is_channel_target_enabled

        targets = [t for t in targets if is_channel_target_enabled(t)]
        if not targets:
            return False

        from src.dalton.services.personal_integration_guard import (
            PERSONAL_INTEGRATION_GROUP_REDIRECT_NOTICE,
            get_thread_creator_user_id,
            is_thread_personal_private,
            list_bound_personal_dm_targets,
            verify_personal_dm_target_bound,
        )

        is_personal_private_thread = bool(
            thread_id and await is_thread_personal_private(str(thread_id))
        )
        thread_creator_id: str | None = None
        dm_targets: list[str] = []
        group_redirect_targets: list[str] = []
        if is_personal_private_thread:
            thread_creator_id = await get_thread_creator_user_id(str(thread_id))
            if not thread_creator_id:
                logger.info(
                    "[DALTON_NOTIFY] Skipping private completion notify for execution_id=%s: unable to verify thread creator",
                    execution_id,
                )
                return False
            seen_dm: set[str] = set()
            seen_group: set[str] = set()
            dm_channels_present: set[str] = set()
            for tgt in targets:
                ch, cleaned_tgt = _split_target_channel(tgt)
                if _is_personal_dm_notify_target(cleaned_tgt):
                    if (
                        cleaned_tgt not in seen_dm
                        and await verify_personal_dm_target_bound(
                            thread_creator_id, cleaned_tgt
                        )
                    ):
                        dm_targets.append(cleaned_tgt)
                        seen_dm.add(cleaned_tgt)
                        dm_channels_present.add(ch)
                elif _is_group_notify_target(cleaned_tgt):
                    if cleaned_tgt not in seen_group:
                        group_redirect_targets.append(cleaned_tgt)
                        seen_group.add(cleaned_tgt)

            if group_redirect_targets:
                missing_group_channels = {
                    _split_target_channel(gt)[0]
                    for gt in group_redirect_targets
                    if _split_target_channel(gt)[0] not in dm_channels_present
                }
                if missing_group_channels or not dm_targets:
                    try:
                        personal_candidates = await resolve_targets_fn(thread_creator_id)
                    except Exception:
                        personal_candidates = []
                    try:
                        bound_candidates = await list_bound_personal_dm_targets(
                            thread_creator_id
                        )
                    except Exception:
                        bound_candidates = []
                    enabled_personal_dms: list[tuple[str, str]] = []
                    seen_cand: set[str] = set()
                    for cand in personal_candidates or []:
                        cand_ch, cleaned_cand = _split_target_channel(cand)
                        if (
                            cleaned_cand not in seen_cand
                            and _is_personal_dm_notify_target(cleaned_cand)
                            and is_channel_target_enabled(cleaned_cand)
                            and await verify_personal_dm_target_bound(
                                thread_creator_id, cleaned_cand
                            )
                        ):
                            seen_cand.add(cleaned_cand)
                            enabled_personal_dms.append((cand_ch, cleaned_cand))
                    for cand in bound_candidates or []:
                        cand_ch, cleaned_cand = _split_target_channel(cand)
                        if (
                            cleaned_cand not in seen_cand
                            and _is_personal_dm_notify_target(cleaned_cand)
                            and is_channel_target_enabled(cleaned_cand)
                        ):
                            seen_cand.add(cleaned_cand)
                            enabled_personal_dms.append((cand_ch, cleaned_cand))
                    # First match the same platform as the group target(s).
                    for cand_ch, cleaned_cand in enabled_personal_dms:
                        if cand_ch in missing_group_channels and cleaned_cand not in seen_dm:
                            dm_targets.append(cleaned_cand)
                            seen_dm.add(cleaned_cand)
                            dm_channels_present.add(cand_ch)
                    # If still no DM target at all, fall back to any enabled verified DM target of the thread creator.
                    if not dm_targets:
                        for cand_ch, cleaned_cand in enabled_personal_dms:
                            if cleaned_cand not in seen_dm:
                                dm_targets.append(cleaned_cand)
                                seen_dm.add(cleaned_cand)
                                dm_channels_present.add(cand_ch)

            if not dm_targets:
                return False

        if classification is None:
            auto_name = str(automation.get("name") or "").strip() or "定时任务"
            classification = NotifyClassification(
                category="custom",
                label_zh="定时任务",
                scope=auto_name,
            )

        verdict_row = await get_verdict_fn(
            automation_execution_id=execution_id,
            run_id=run_id,
            workspace_id=ws_for_verdict,
            # The price_move gate, the word and the payoff unlock all read the
            # same price_move-scoped row: a run may append other-trigger
            # verdicts after the price_move one, and those must not flip the
            # gate (same scope as stock-move's completion contract).
            trigger_kind="price_move"
            if classification.requires_non_no_change_verdict
            else None,
        )
        verdict_word = (
            str(verdict_row.get("word") or "").strip()
            if isinstance(verdict_row, Mapping)
            else ""
        )

        # DALTON-HOOK(payoff-assessment): a NO_CHANGE verdict whose odds moved
        # (payoff_assessment.changed=true) still reaches the PM — the thesis
        # held but the price crossed the odds card's band. Only a verdict row
        # of THIS execution/run, in THIS automation's workspace, can open that
        # door; a missing row (or one written to another workspace during the
        # run) stays muted.
        payoff_title_override: str | None = None
        if classification.requires_non_no_change_verdict:
            if not verdict_word or verdict_word.upper() == "NO_CHANGE":
                payoff = _verdict_payoff_assessment(verdict_row)
                if (
                    verdict_word
                    and payoff is not None
                    and payoff.get("changed") is True
                ):
                    payoff_title_override = _payoff_change_title(payoff)
                else:
                    logger.info(
                        "[DALTON_NOTIFY] Skipping price_move notify for execution_id=%s (verdict=%r)",
                        execution_id,
                        verdict_word or None,
                    )
                    return False

        resolved_frontend_url = frontend_url_fn()
        has_verdict_body = bool(verdict_label_zh(verdict_word))
        has_feishu_body = has_verdict_body or bool(
            extract_card_sections(
                final_text,
                classification=classification,
                thread_id=thread_id,
                workspace_id=ws_id_notify or None,
                public_base=resolved_frontend_url,
            )
        )
        has_text_body = has_verdict_body or bool(
            extract_summary_lines(
                final_text,
                min_lines=3,
                max_lines=6,
                thread_id=thread_id,
                workspace_id=ws_id_notify or None,
                public_base=resolved_frontend_url,
            )
        )
        active_targets = dm_targets if is_personal_private_thread else targets
        deliverable_targets: list[str] = []
        empty_targets: list[str] = []
        for tgt in active_targets:
            ch, _ = _split_target_channel(tgt)
            has_channel_body = has_feishu_body if ch == "feishu" else has_text_body
            if has_channel_body:
                deliverable_targets.append(tgt)
            else:
                empty_targets.append(tgt)
        if empty_targets:
            logger.info(
                "[DALTON_NOTIFY] Skipping notify for execution_id=%s targets=%d: empty_content",
                execution_id,
                len(empty_targets),
            )
            if claim_execution_fn is None:
                skip_via_gateway = _post_notify_is_bridge(post_notify_fn)
                skip_auto_id = (
                    str(automation.get("automation_id") or "").strip() or None
                )
                skip_payload_base: dict[str, Any] = {
                    "automation_name": str(automation.get("name") or "").strip(),
                    "category": classification.category,
                    "source": "automation_completion",
                    "skip_reason": "empty_content",
                }
                if thread_id and str(thread_id).strip():
                    skip_payload_base["thread_id"] = str(thread_id).strip()
                if ws_id_notify:
                    skip_payload_base["workspace_id"] = ws_id_notify
                for tgt in empty_targets:
                    ch, cleaned_tgt = _split_target_channel(tgt)
                    target_via_gateway = cleaned_tgt.startswith("weixin:") or skip_via_gateway
                    skip_payload = {
                        **skip_payload_base,
                        "transport": "gateway" if target_via_gateway else "bridge",
                    }
                    if target_via_gateway:
                        claim_res = await claim_target_delivery_with_attempt(
                            execution_id,
                            ch,
                            cleaned_tgt,
                            user_id=user_id,
                            automation_id=skip_auto_id,
                            payload=skip_payload,
                        )
                        claimed_skip = bool(claim_res[0])
                    else:
                        claimed_skip = bool(
                            await claim_target_fn(
                                execution_id,
                                ch,
                                cleaned_tgt,
                                user_id=user_id,
                                automation_id=skip_auto_id,
                                payload=skip_payload,
                            )
                        )
                    if claimed_skip:
                        pending_targets.append((ch, cleaned_tgt))
                        await _invoke_mark_delivery(
                            mark_target_fn,
                            execution_id,
                            ch,
                            cleaned_tgt,
                            status="skipped",
                            reason="empty_content",
                            error_code="empty_content",
                            expected_status="pending",
                        )
                        if (ch, cleaned_tgt) in pending_targets:
                            pending_targets.remove((ch, cleaned_tgt))
        if not deliverable_targets:
            return False
        if is_personal_private_thread:
            dm_targets = deliverable_targets
        else:
            targets = deliverable_targets

        message_text = format_notify_message(
            classification,
            verdict_word=verdict_word or None,
            final_text=final_text,
            thread_id=thread_id,
            workspace_id=ws_id_notify or None,
            frontend_base_url=resolved_frontend_url,
            title_override=payoff_title_override,
        )
        card_dict = build_feishu_notify_card(
            classification,
            verdict_word=verdict_word or None,
            final_text=final_text,
            thread_id=thread_id,
            workspace_id=ws_id_notify or None,
            frontend_base_url=resolved_frontend_url,
            title_override=payoff_title_override,
        )
        card_dict, _ = normalize_feishu_card(card_dict, strip_inline_code=True)
        via_gateway = (
            _post_notify_is_bridge(post_notify_fn) and claim_execution_fn is None
        )
        base_payload_record = {
            "text": message_text,
            "card": card_dict,
            "automation_name": str(automation.get("name") or "").strip(),
            "category": classification.category,
            "source": "automation_completion",
        }
        if thread_id and str(thread_id).strip():
            base_payload_record["thread_id"] = str(thread_id).strip()
        if ws_id_notify:
            base_payload_record["workspace_id"] = ws_id_notify
        eff_unit_id = clean_stamped_unit_id or active_unit_id
        if eff_unit_id:
            base_payload_record["coverage_unit_id"] = eff_unit_id
            base_payload_record["workspace_id"] = ws_id_notify
            if clean_stamped_unit_version:
                base_payload_record["coverage_unit_version"] = clean_stamped_unit_version
        automation_id_str = (
            str(automation.get("automation_id") or "").strip() or None
        )

        feishu_redirect_card = (
            _build_feishu_personal_redirect_notice_card(
                PERSONAL_INTEGRATION_GROUP_REDIRECT_NOTICE
            )
            if is_personal_private_thread and group_redirect_targets
            else None
        )
        execution_claimed = False

        async def _claim_and_dispatch(
            target_batch: Sequence[str],
            *,
            is_group_notice: bool,
        ) -> tuple[bool, set[str], bool]:
            nonlocal execution_claimed
            claimed_targets: list[tuple[str, str, str | None, bool]] = []
            if claim_execution_fn is not None:
                if not execution_claimed:
                    if not await claim_execution_fn(execution_id):
                        return False, set(), False
                    execution_claimed = True
                for tgt in target_batch:
                    ch, cleaned_tgt = _split_target_channel(tgt)
                    claimed_targets.append((ch, cleaned_tgt, None, False))
            else:
                for tgt in target_batch:
                    ch, cleaned_tgt = _split_target_channel(tgt)
                    target_via_gateway = cleaned_tgt.startswith("weixin:") or via_gateway
                    if is_group_notice:
                        target_payload = {
                            **base_payload_record,
                            "text": PERSONAL_INTEGRATION_GROUP_REDIRECT_NOTICE,
                            "card": feishu_redirect_card if ch == "feishu" else None,
                            "personal_private_group_notice": True,
                            "transport": "gateway" if target_via_gateway else "bridge",
                        }
                    else:
                        target_payload = {
                            **base_payload_record,
                            **(
                                {"personal_private_dm_redirect": True}
                                if is_personal_private_thread
                                else {}
                            ),
                            "transport": "gateway" if target_via_gateway else "bridge",
                        }
                    if target_via_gateway:
                        claim_res = await claim_target_delivery_with_attempt(
                            execution_id,
                            ch,
                            cleaned_tgt,
                            user_id=user_id,
                            automation_id=automation_id_str,
                            payload=target_payload,
                        )
                        if not claim_res[0]:
                            continue
                        if not claim_res.delivery_id:
                            await _invoke_mark_delivery(
                                mark_target_fn,
                                execution_id,
                                ch,
                                cleaned_tgt,
                                status="failed",
                                error_code="missing_delivery_id",
                                expected_status="pending",
                            )
                            continue
                        claimed_targets.append((ch, cleaned_tgt, claim_res.delivery_id, True))
                        pending_targets.append((ch, cleaned_tgt))
                    else:
                        if await claim_target_fn(
                            execution_id,
                            ch,
                            cleaned_tgt,
                            user_id=user_id,
                            automation_id=automation_id_str,
                            payload=target_payload,
                        ):
                            claimed_targets.append((ch, cleaned_tgt, None, False))
                            pending_targets.append((ch, cleaned_tgt))

            if not claimed_targets:
                return False, set(), False

            batch_any_sent = False
            sent_channels: set[str] = set()
            for ch, cleaned_tgt, delivery_id, target_via_gateway in claimed_targets:
                if (
                    is_personal_private_thread
                    and not is_group_notice
                    and (
                        not thread_creator_id
                        or not await verify_personal_dm_target_bound(
                            thread_creator_id, cleaned_tgt
                        )
                    )
                ):
                    if claim_execution_fn is None:
                        await _invoke_mark_delivery(
                            mark_target_fn,
                            execution_id,
                            ch,
                            cleaned_tgt,
                            status="skipped",
                            reason="personal_dm_recipient_unverified",
                            error_code="personal_dm_recipient_unverified",
                            expected_status="pending",
                        )
                        if (ch, cleaned_tgt) in pending_targets:
                            pending_targets.remove((ch, cleaned_tgt))
                    continue
                try:
                    if target_via_gateway:
                        bridge_res = await post_automation_gateway_notify(
                            str(delivery_id),
                            target=cleaned_tgt,
                        )
                    else:
                        bridge_res = await _invoke_post_notify(
                            post_notify_fn,
                            [cleaned_tgt],
                            PERSONAL_INTEGRATION_GROUP_REDIRECT_NOTICE
                            if is_group_notice
                            else message_text,
                            (feishu_redirect_card if ch == "feishu" else None)
                            if is_group_notice
                            else card_dict,
                        )
                except asyncio.CancelledError:
                    if target_via_gateway:
                        await _shielded_mark_uncertain(
                            mark_target_fn,
                            execution_id,
                            ch,
                            cleaned_tgt,
                            error_code="delivery_uncertain",
                            expected_status="pending",
                        )
                        if (ch, cleaned_tgt) in pending_targets:
                            pending_targets.remove((ch, cleaned_tgt))
                    raise
                except Exception as post_exc:
                    status_code = getattr(
                        getattr(post_exc, "response", None), "status_code", None
                    )
                    err_code = (
                        f"http_{status_code}"
                        if status_code
                        else type(post_exc).__name__
                    )
                    if claim_execution_fn is None:
                        try:
                            await _invoke_mark_delivery(
                                mark_target_fn,
                                execution_id,
                                ch,
                                cleaned_tgt,
                                status="failed",
                                error_code=err_code,
                                expected_status="pending",
                            )
                        except asyncio.CancelledError:
                            for rem_ch, rem_tgt in list(pending_targets):
                                await _shielded_mark_failed(
                                    mark_target_fn,
                                    execution_id,
                                    rem_ch,
                                    rem_tgt,
                                    error_code=err_code,
                                    expected_status="pending",
                                )
                            pending_targets.clear()
                            raise
                        except Exception:
                            pass
                        if (ch, cleaned_tgt) in pending_targets:
                            pending_targets.remove((ch, cleaned_tgt))
                    logger.error(
                        "[DALTON_NOTIFY] Notification dispatch failed for execution_id=%s: error_type=%s status_code=%s",
                        execution_id,
                        type(post_exc).__name__,
                        status_code,
                    )
                    continue

                if target_via_gateway:
                    skip_code = _notify_result_skip_code(cleaned_tgt, bridge_res)
                    if skip_code is not None:
                        try:
                            await _invoke_mark_delivery(
                                mark_target_fn,
                                execution_id,
                                ch,
                                cleaned_tgt,
                                status="skipped",
                                reason=skip_code,
                                error_code=skip_code,
                                expected_status="pending",
                            )
                        except Exception as mark_exc:
                            logger.warning(
                                "[DALTON_NOTIFY] Failed marking delivery status for execution_id=%s: error_type=%s",
                                execution_id,
                                type(mark_exc).__name__,
                            )
                        if (ch, cleaned_tgt) in pending_targets:
                            pending_targets.remove((ch, cleaned_tgt))
                        continue
                    uncertain_code = extract_target_uncertain_code(
                        cleaned_tgt, bridge_res
                    )
                    if uncertain_code is not None:
                        try:
                            await _shielded_mark_uncertain(
                                mark_target_fn,
                                execution_id,
                                ch,
                                cleaned_tgt,
                                error_code=uncertain_code,
                                expected_status="pending",
                            )
                        except Exception as mark_exc:
                            logger.warning(
                                "[DALTON_NOTIFY] Failed marking delivery status for execution_id=%s: error_type=%s",
                                execution_id,
                                type(mark_exc).__name__,
                            )
                        if (ch, cleaned_tgt) in pending_targets:
                            pending_targets.remove((ch, cleaned_tgt))
                        continue

                outcomes, batch_err = _evaluate_target_results(
                    [cleaned_tgt], bridge_res
                )
                ok = outcomes.get(cleaned_tgt, False)
                if ok:
                    batch_any_sent = True
                    sent_channels.add(ch)
                if claim_execution_fn is None:
                    if target_via_gateway and not ok:
                        recorded_error = _extract_retry_target_error_code(
                            cleaned_tgt,
                            bridge_res,
                            batch_err,
                            use_gateway_transport=True,
                        )
                    else:
                        recorded_error = None if ok else (batch_err or "target_failed")
                    try:
                        await _invoke_mark_delivery(
                            mark_target_fn,
                            execution_id,
                            ch,
                            cleaned_tgt,
                            status="sent" if ok else "failed",
                            error_code=recorded_error,
                        )
                    except Exception as mark_exc:
                        logger.warning(
                            "[DALTON_NOTIFY] Failed marking delivery status for execution_id=%s: error_type=%s",
                            execution_id,
                            type(mark_exc).__name__,
                        )
                    if (ch, cleaned_tgt) in pending_targets:
                        pending_targets.remove((ch, cleaned_tgt))

            return batch_any_sent, sent_channels, True

        if is_personal_private_thread:
            dm_any_sent, dm_sent_channels, dm_had_claims = await _claim_and_dispatch(
                dm_targets, is_group_notice=False
            )
            if not dm_had_claims:
                logger.info(
                    "[DALTON_NOTIFY] Skipping duplicate notify for execution_id=%s",
                    execution_id,
                )
                return False
            any_sent = dm_any_sent
            if dm_any_sent and group_redirect_targets:
                dm_target_channels = {_split_target_channel(t)[0] for t in dm_targets}
                eligible_groups = [
                    gt
                    for gt in group_redirect_targets
                    if (
                        _split_target_channel(gt)[0] in dm_sent_channels
                        or _split_target_channel(gt)[0] not in dm_target_channels
                    )
                ]
                if eligible_groups:
                    await _claim_and_dispatch(eligible_groups, is_group_notice=True)
            return any_sent

        any_sent, _, had_claims = await _claim_and_dispatch(
            targets, is_group_notice=False
        )
        if not had_claims:
            logger.info(
                "[DALTON_NOTIFY] Skipping duplicate notify for execution_id=%s",
                execution_id,
            )
            return False
        return any_sent
    except asyncio.CancelledError:
        if claim_execution_fn is None and pending_targets:
            for ch, cleaned_tgt in list(pending_targets):
                await _shielded_mark_failed(
                    mark_target_fn,
                    execution_id,
                    ch,
                    cleaned_tgt,
                    error_code="CancelledError",
                    expected_status="pending",
                )
            pending_targets.clear()
        raise
    except Exception as exc:
        status_code = getattr(getattr(exc, "response", None), "status_code", None)
        err_code = f"http_{status_code}" if status_code else type(exc).__name__
        if claim_execution_fn is None and pending_targets:
            try:
                for ch, cleaned_tgt in list(pending_targets):
                    try:
                        await _invoke_mark_delivery(
                            mark_target_fn,
                            execution_id,
                            ch,
                            cleaned_tgt,
                            status="failed",
                            error_code=err_code,
                            expected_status="pending",
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        pass
                    if (ch, cleaned_tgt) in pending_targets:
                        pending_targets.remove((ch, cleaned_tgt))
            except asyncio.CancelledError:
                for rem_ch, rem_tgt in list(pending_targets):
                    await _shielded_mark_failed(
                        mark_target_fn,
                        execution_id,
                        rem_ch,
                        rem_tgt,
                        error_code=err_code,
                        expected_status="pending",
                    )
                pending_targets.clear()
                raise
        logger.error(
            "[DALTON_NOTIFY] Notification dispatch failed for execution_id=%s: error_type=%s status_code=%s",
            execution_id,
            type(exc).__name__,
            status_code,
        )
        return False
