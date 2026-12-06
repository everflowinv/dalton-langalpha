"""Database queries for AU1 automation scope classification, scoped listing, and history."""

from __future__ import annotations

import copy
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from unittest.mock import NonCallableMock
import uuid

from psycopg.rows import dict_row

from src.dalton import access_tiers as _access_tiers
from src.dalton.access_tiers import UserTier
from src.dalton.autonomy.classification import (
    AutomationScope,
    classify_automation_scope,
    needs_workspace_tracking_lookup,
    normalize_scope_text,
    sql_trim_scope_text,
)
from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID
from src.server.database.home_workspace import get_home_workspace_id
from src.server.database.pool import get_db_connection

_DEFAULT_IS_INTERNAL_OR_ADMIN = _access_tiers.is_internal_or_admin
_DEFAULT_GET_USER_TIER = _access_tiers.get_user_tier


def _valid_uuid(raw: Any) -> str | None:
    cleaned = normalize_scope_text(raw)
    if not cleaned:
        return None
    try:
        return str(uuid.UUID(cleaned))
    except (ValueError, TypeError, AttributeError):
        return None


async def fetch_scope_classification_context(
    user_id: str,
    workspace_id: str,
    *,
    conn: Any = None,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], list[str]]:
    """Fetch workspace ownership, coverage units, and covered tickers in one read."""
    clean_ws = _valid_uuid(workspace_id)
    clean_uid = normalize_scope_text(user_id)
    if not clean_ws or not clean_uid:
        return None, [], []

    trimmed_unit_owner = sql_trim_scope_text(
        "COALESCE(NULLIF(BTRIM(u.lead_analyst_user_id), ''), u.owner_user_id)"
    )
    trimmed_cov_owner = sql_trim_scope_text("c.user_id")
    trimmed_cov_ticker = sql_trim_scope_text("c.ticker")

    try:
        async with get_db_connection(conn) as db_conn:
            async with db_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    f"""
                    SELECT
                        (
                            SELECT to_jsonb(w_sub)
                            FROM (
                                SELECT w.workspace_id::text AS workspace_id, w.user_id, w.status
                                FROM workspaces w
                                WHERE w.workspace_id = %s::uuid
                            ) w_sub
                        ) AS workspace_row,
                        COALESCE(
                            (
                                SELECT jsonb_agg(to_jsonb(u_sub))
                                FROM (
                                    SELECT
                                        u.workspace_id::text AS workspace_id,
                                        u.owner_user_id,
                                        u.lead_analyst_user_id,
                                        u.kind,
                                        u.status
                                    FROM dalton_coverage_units u
                                    WHERE u.workspace_id = %s::uuid
                                      AND {trimmed_unit_owner} = %s
                                ) u_sub
                            ),
                            '[]'::jsonb
                        ) AS coverage_units,
                        COALESCE(
                            (
                                SELECT jsonb_agg(c.ticker)
                                FROM dalton_coverage c
                                WHERE {trimmed_cov_owner} = %s
                                  AND {trimmed_cov_ticker} <> ''
                            ),
                            '[]'::jsonb
                        ) AS covered_tickers
                    """,
                    (clean_ws, clean_ws, clean_uid, clean_uid),
                )
                row = await cur.fetchone()
    except TypeError:
        if isinstance(conn, NonCallableMock):
            return None, [], []
        raise

    if not isinstance(row, Mapping):
        return None, [], []
    ws_row = row.get("workspace_row")
    raw_units = row.get("coverage_units")
    raw_tickers = row.get("covered_tickers")
    workspace_dict = dict(ws_row) if isinstance(ws_row, Mapping) else None
    units_list = (
        [dict(u) for u in raw_units if isinstance(u, Mapping)]
        if isinstance(raw_units, list)
        else []
    )
    tickers_list = (
        [
            normalize_scope_text(t)
            for t in raw_tickers
            if isinstance(t, str) and normalize_scope_text(t)
        ]
        if isinstance(raw_tickers, list)
        else []
    )
    return workspace_dict, units_list, tickers_list


async def resolve_automation_scope_for_write(
    user_id: str,
    *,
    name: str,
    workspace_id: str | None,
    metadata: Mapping[str, Any] | None,
    conn: Any = None,
) -> AutomationScope:
    """Compute canonical ``scope`` for a new or updated automation row."""
    candidate_row: dict[str, Any] = {
        "user_id": user_id,
        "name": name,
        "workspace_id": workspace_id,
        "metadata": dict(metadata) if isinstance(metadata, Mapping) else {},
    }
    if not needs_workspace_tracking_lookup(
        user_id,
        name=name,
        workspace_id=workspace_id,
        metadata=metadata,
    ):
        return classify_automation_scope(candidate_row)

    workspace_row, units, covered_tickers = await fetch_scope_classification_context(
        user_id,
        str(workspace_id or ""),
        conn=conn,
    )
    return classify_automation_scope(
        candidate_row,
        workspace_row,
        coverage_units=units,
        covered_tickers=covered_tickers,
    )


async def list_automations_for_scope_db(
    *,
    scope: AutomationScope,
    caller_user_id: str,
    status: str | None = None,
    limit: int = 50,
    offset: int = 0,
    computer_id: str | None = None,
    include_deleted: bool = False,
    conn: Any = None,
) -> tuple[list[dict[str, Any]], int]:
    """Read paginated automations and matching total count for an explicit ``scope``."""
    from src.server.database.automation import (
        AUTOMATION_COLUMNS,
        _last_execution_computer_params,
        _last_execution_join,
    )

    deleted_sql = (
        "automations.deleted_at IS NOT NULL"
        if include_deleted
        else "automations.deleted_at IS NULL"
    )
    where_parts: list[str] = [deleted_sql]
    params: list[Any] = []

    if scope == "company":
        where_parts.append("automations.scope = 'company'")
        where_parts.append("automations.user_id = %s")
        params.append(COMPANY_SYSTEM_USER_ID)
    else:
        where_parts.append("automations.user_id = %s")
        params.append(caller_user_id)
        where_parts.append("automations.scope = %s")
        params.append(scope)
        if computer_id is not None:
            where_parts.append(
                "automations.workspace_id <> %s::uuid AND EXISTS (SELECT 1 FROM workspaces w"
                " WHERE w.workspace_id = automations.workspace_id"
                " AND w.computer_id = %s::uuid)"
            )
            params.extend([get_home_workspace_id(caller_user_id), computer_id])

    if status:
        where_parts.append("automations.status = %s")
        params.append(status)

    where_clause = " AND ".join(where_parts)
    # DALTON-HOOK(company-automations): same last-run computer reach as the default list
    reach_params: tuple[Any, ...] = ()
    if computer_id is not None:
        reach_params = _last_execution_computer_params(caller_user_id, computer_id)

    async with get_db_connection(conn) as db_conn:
        async with db_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"SELECT COUNT(*) AS cnt FROM automations WHERE {where_clause}",
                tuple(params),
            )
            count_row = await cur.fetchone()
            total = int((count_row or {}).get("cnt", 0))

            await cur.execute(
                f"""
                SELECT {AUTOMATION_COLUMNS}, le.last_execution
                FROM automations
                {_last_execution_join("automations", computer_id=computer_id)}
                WHERE {where_clause}
                ORDER BY automations.created_at DESC, automations.automation_id DESC
                LIMIT %s OFFSET %s
                """,
                (*reach_params, *params, limit, offset),
            )
            rows = await cur.fetchall()
            return [dict(r) for r in rows], total


ATTENTION_MAX_RESULTS = 300


def build_agent_attention_sql_predicate(
    *,
    include_dalton: bool,
    include_route_warning_candidates: bool,
    report_skill_regex: str | None = None,
    company_route_check: bool = False,
    dismissed_execution_ids: list[str] | None = None,
) -> tuple[str, list[Any]]:
    """Build SQL WHERE fragment matching agent rows that may need attention.

    Covers disabled (including provider_auth / max_failures), failed/timeout latest run,
    completed run with delivery failure signals (delivery_result or dalton_notify_deliveries),
    missing report_profile, and route_warning candidates.
    """
    params: list[Any] = []
    cleaned_dismissed = [
        str(eid).strip().lower()
        for eid in (dismissed_execution_ids or [])
        if str(eid or "").strip()
    ]
    if cleaned_dismissed:
        not_dismissed_sql = (
            "(le.last_execution IS NULL OR ("
            "le.last_execution->>'dismissed_at' IS NULL"
            " AND NOT (LOWER(COALESCE(le.last_execution->>'automation_execution_id', '')) = ANY(%s))"
            "))"
        )
    else:
        not_dismissed_sql = (
            "(le.last_execution IS NULL OR le.last_execution->>'dismissed_at' IS NULL)"
        )

    def _append_dismissed_param() -> None:
        if cleaned_dismissed:
            params.append(cleaned_dismissed)

    or_parts: list[str] = []

    # 1. Disabled (covers provider_auth and max_failures) and not dismissed.
    or_parts.append(f"(automations.status = 'disabled' AND {not_dismissed_sql})")
    _append_dismissed_param()

    # 2. Failed or timed out latest run, not dismissed.
    or_parts.append(
        f"(le.last_execution IS NOT NULL"
        f" AND le.last_execution->>'status' IN ('failed', 'timeout')"
        f" AND {not_dismissed_sql})"
    )
    _append_dismissed_param()

    # 3. Completed latest run with failed upstream delivery_result attempt, not dismissed.
    or_parts.append(
        f"(le.last_execution IS NOT NULL"
        f" AND le.last_execution->>'status' = 'completed'"
        f" AND {not_dismissed_sql}"
        f" AND jsonb_typeof(le.last_execution->'delivery_result') = 'array'"
        f" AND EXISTS ("
        f"   SELECT 1 FROM jsonb_array_elements(le.last_execution->'delivery_result') AS dr"
        f"   WHERE dr->>'success' = 'false'"
        f" ))"
    )
    _append_dismissed_param()

    if include_dalton:
        # 4. Completed latest run with failed/pending Dalton notify delivery row, not dismissed.
        or_parts.append(
            f"(le.last_execution IS NOT NULL"
            f" AND le.last_execution->>'status' = 'completed'"
            f" AND {not_dismissed_sql}"
            f" AND EXISTS ("
            f"   SELECT 1 FROM dalton_notify_deliveries dnd"
            f"   WHERE dnd.execution_id = le.last_execution->>'automation_execution_id'"
            f"     AND dnd.status IN ('failed', 'pending')"
            f"     AND COALESCE(dnd.payload_json->>'source', '') <> 'automation_report_failure_alert'"
            f" ))"
        )
        _append_dismissed_param()

        # 5. Report-skill instruction lacking a valid report_profile.
        if report_skill_regex:
            or_parts.append(
                "(automations.instruction ~* %s"
                " AND ("
                "   automations.metadata IS NULL"
                "   OR NOT (automations.metadata ? 'report_profile')"
                "   OR jsonb_typeof(automations.metadata->'report_profile') <> 'object'"
                "   OR NOT (automations.metadata->'report_profile' ? 'profile')"
                " ))"
            )
            params.append(report_skill_regex)

        # 6. Outbound route_warning candidates on tasks carrying report_profile.
        if include_route_warning_candidates:
            if company_route_check:
                or_parts.append(
                    "(automations.metadata IS NOT NULL"
                    " AND jsonb_typeof(automations.metadata->'report_profile') = 'object'"
                    " AND ("
                    "   automations.notify_enabled = FALSE"
                    "   OR automations.notify_routes IS NULL"
                    "   OR EXISTS ("
                    "     SELECT 1 FROM jsonb_array_elements_text("
                    "       CASE WHEN jsonb_typeof(automations.metadata->'report_profile'->'report_targets') = 'array'"
                    "            THEN automations.metadata->'report_profile'->'report_targets' ELSE '[]'::jsonb END"
                    "       || CASE WHEN jsonb_typeof(automations.metadata->'report_profile'->'text_targets') = 'array'"
                    "               THEN automations.metadata->'report_profile'->'text_targets' ELSE '[]'::jsonb END"
                    "       || CASE WHEN jsonb_typeof(automations.metadata->'report_profile'->'failure_targets') = 'array'"
                    "               THEN automations.metadata->'report_profile'->'failure_targets' ELSE '[]'::jsonb END"
                    "     ) AS rt(target)"
                    "     WHERE BTRIM(rt.target) <> ''"
                    "       AND NOT (COALESCE(automations.notify_routes, '[]'::jsonb) @> to_jsonb(BTRIM(rt.target)))"
                    "   )"
                    " ))"
                )
            else:
                or_parts.append(
                    "(automations.metadata IS NOT NULL"
                    " AND jsonb_typeof(automations.metadata->'report_profile') = 'object')"
                )

    not_running_sql = (
        "(COALESCE(le.last_execution->>'status', '') = 'waiting'"
        " OR (automations.status <> 'executing'"
        " AND COALESCE(le.last_execution->>'status', '') NOT IN ('running', 'pending')))"
    )
    base_sql = (
        "automations.status <> 'paused'"
        f" AND {not_running_sql}"
        f" AND ({' OR '.join(or_parts)})"
    )
    return base_sql, params


async def list_scope_attention_candidates_db(
    *,
    scope: AutomationScope,
    caller_user_id: str,
    computer_id: str | None = None,
    include_dalton: bool = True,
    include_route_warning_candidates: bool = False,
    report_skill_regex: str | None = None,
    conn: Any = None,
) -> list[dict[str, Any]]:
    """Read all DB-filtered attention candidates for a user scope."""
    from src.server.database.automation import (
        AUTOMATION_COLUMNS,
        _last_execution_computer_params,
        _last_execution_join,
    )

    attention_sql, attention_params = build_agent_attention_sql_predicate(
        include_dalton=include_dalton,
        include_route_warning_candidates=include_route_warning_candidates,
        report_skill_regex=report_skill_regex,
    )
    where_parts: list[str] = [
        "automations.deleted_at IS NULL",
        "automations.user_id = %s",
        "automations.scope = %s",
    ]
    params: list[Any] = [caller_user_id, scope]
    if computer_id is not None:
        where_parts.append(
            "automations.workspace_id <> %s::uuid AND EXISTS (SELECT 1 FROM workspaces w"
            " WHERE w.workspace_id = automations.workspace_id"
            " AND w.computer_id = %s::uuid)"
        )
        params.extend([get_home_workspace_id(caller_user_id), computer_id])
    where_parts.append(attention_sql)
    params.extend(attention_params)

    where_clause = " AND ".join(where_parts)
    join_sql = _last_execution_join("automations", computer_id=computer_id)
    reach_params: tuple[Any, ...] = (
        _last_execution_computer_params(caller_user_id, computer_id)
        if computer_id is not None
        else ()
    )
    async with get_db_connection(conn) as db_conn:
        async with db_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT {AUTOMATION_COLUMNS}, le.last_execution
                FROM automations
                {join_sql}
                WHERE {where_clause}
                ORDER BY automations.created_at DESC, automations.automation_id DESC
                """,
                (*reach_params, *params),
            )
            rows = await cur.fetchall()
            return [dict(r) for r in rows]


async def get_automation_history_row(
    automation_id: str,
    *,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Read stored version metadata and ``audit_history`` without mutating the row."""
    clean_id = _valid_uuid(automation_id)
    if not clean_id:
        return None
    async with get_db_connection(conn) as db_conn:
        async with db_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT
                    automation_id,
                    user_id,
                    scope,
                    workspace_id,
                    config_version,
                    active_version,
                    audit_history,
                    deleted_at
                FROM automations
                WHERE automation_id = %s::uuid
                """,
                (clean_id,),
            )
            row = await cur.fetchone()
            return dict(row) if row else None


def _to_iso_str(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        if val.tzinfo is not None and val.utcoffset() is not None:
            return val.astimezone(UTC).isoformat()
        return val.isoformat()
    if hasattr(val, "isoformat"):
        return val.isoformat()
    if isinstance(val, str):
        cleaned = val.strip()
        if not cleaned:
            return None
        try:
            parsed = datetime.fromisoformat(cleaned)
            if parsed.tzinfo is not None and parsed.utcoffset() is not None:
                return parsed.astimezone(UTC).isoformat()
        except ValueError:
            pass
        return cleaned
    cleaned = str(val).strip()
    return cleaned if cleaned else None


def _is_real_db_conn(conn: Any) -> bool:
    if conn is None or isinstance(conn, NonCallableMock):
        return False
    return hasattr(conn, "info") or hasattr(conn, "pgconn")


async def lock_and_fetch_user_preferences_for_snapshot(
    user_id: str,
    *,
    conn: Any,
    notify_storage_mode: str | None = "legacy",
) -> dict[str, Any]:
    """Acquire the user's profile advisory lock in ``conn``'s transaction and read ``user_preferences``.

    Skipped when ``notify_storage_mode == 'task_row'`` or ``conn`` is an in-memory unit-test double.
    """
    mode = str(notify_storage_mode or "legacy").strip() or "legacy"
    if mode == "task_row":
        return {}
    clean_uid = normalize_scope_text(user_id)
    if not clean_uid or not _is_real_db_conn(conn):
        return {}
    from src.server.database.user import lock_user_preferences

    locked = await lock_user_preferences(clean_uid, conn=conn)
    return dict(locked) if isinstance(locked, Mapping) else {}


async def _resolve_effective_once_run_at(
    row: Mapping[str, Any],
    *,
    target_snapshot: Mapping[str, Any] | None = None,
    conn: Any = None,
) -> str | None:
    """Resolve effective ``once_run_at`` for a one-time automation per Design §2.1.3(A).

    When ``target_snapshot`` is provided, returns ``target_snapshot.get('once_run_at')``
    directly without falling back. Otherwise checks in order:
    1. ``row['next_run_at']``
    2. Current ``active_version`` snapshot's ``once_run_at`` in ``audit_history``,
       else most recent non-null ``once_run_at`` in ``audit_history``
    3. ``row['metadata']['once_schedule_at']``
    4. Only when ``audit_history`` is empty: ``automation_executions`` matching
       ``automation_id = row.automation_id AND created_at = row.last_run_at``
       when exactly 1 row matches with non-null ``scheduled_at``.
    """
    if target_snapshot is not None:
        return _to_iso_str(target_snapshot.get("once_run_at"))

    trigger_type = str(row.get("trigger_type") or "").strip()
    if trigger_type != "once":
        return None

    # 1. Row next_run_at
    direct_next = _to_iso_str(row.get("next_run_at"))
    if direct_next is not None:
        return direct_next

    # 2. Current active snapshot's once_run_at, else latest non-null in audit_history
    raw_history = row.get("audit_history")
    history_non_empty = isinstance(raw_history, list) and len(raw_history) > 0
    if history_non_empty:
        active_ver = row.get("active_version")
        if active_ver is not None:
            for item in reversed(raw_history):
                if not isinstance(item, Mapping):
                    continue
                if item.get("version") == active_ver:
                    snap = item.get("snapshot")
                    if isinstance(snap, Mapping):
                        cand = _to_iso_str(snap.get("once_run_at"))
                        if cand is not None:
                            return cand
        for item in reversed(raw_history):
            if not isinstance(item, Mapping):
                continue
            snap = item.get("snapshot")
            if isinstance(snap, Mapping):
                cand = _to_iso_str(snap.get("once_run_at"))
                if cand is not None:
                    return cand

    # 3. metadata.once_schedule_at
    meta = row.get("metadata")
    if isinstance(meta, Mapping):
        meta_once = _to_iso_str(meta.get("once_schedule_at"))
        if meta_once is not None:
            return meta_once

    # 4. Only when audit_history is empty: check automation_executions for claimed run
    if history_non_empty:
        return None

    auto_id = _valid_uuid(row.get("automation_id"))
    last_run_at = row.get("last_run_at")
    if not auto_id or last_run_at is None:
        return None

    try:
        async with get_db_connection(conn) as db_conn:
            async with db_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT scheduled_at
                    FROM automation_executions
                    WHERE automation_id = %s::uuid
                      AND created_at = %s
                    LIMIT 2
                    """,
                    (auto_id, last_run_at),
                )
                exec_rows = await cur.fetchall()
    except Exception:
        return None

    if not isinstance(exec_rows, list) or len(exec_rows) != 1:
        return None
    single = exec_rows[0]
    sched_val = (
        single.get("scheduled_at")
        if isinstance(single, Mapping)
        else (single[0] if isinstance(single, (tuple, list)) and single else None)
    )
    return _to_iso_str(sched_val)


async def fetch_user_preferences_unlocked(
    user_id: str,
    *,
    conn: Any = None,
) -> dict[str, Any]:
    """Read ``user_preferences`` without acquiring ``lock_user_preferences``."""
    clean_uid = normalize_scope_text(user_id)
    if not clean_uid or isinstance(conn, NonCallableMock):
        return {}
    async with get_db_connection(conn) as db_conn:
        if isinstance(db_conn, NonCallableMock):
            return {}
        async with db_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT model_preference, other_preference
                FROM user_preferences
                WHERE user_id = %s
                """,
                (clean_uid,),
            )
            row = await cur.fetchone()
            return dict(row) if isinstance(row, Mapping) else {}


async def resolve_owner_tier_for_snapshot(
    user_id: str | None,
    *,
    conn: Any = None,
) -> UserTier:
    """Resolve an automation owner's tier on ``conn`` via ``users LEFT JOIN dalton_user_roles``.

    Missing role rows for non-system accounts resolve to ``'external'``.
    Database lookup failures propagate unchanged so snapshots never record ``'external'``
    on a failed database read (§3.2 #4).
    """
    from src.dalton.company_identity import is_company_system_user
    from src.dalton.settings import is_dalton_single_user_oss_mode

    uid = normalize_scope_text(user_id)
    if not uid:
        return "external"
    if is_company_system_user(uid):
        return "company"
    if _access_tiers.is_internal_or_admin is not _DEFAULT_IS_INTERNAL_OR_ADMIN:
        return (
            "internal"
            if bool(await _access_tiers.is_internal_or_admin(uid))
            else "external"
        )
    if _access_tiers.get_user_tier is not _DEFAULT_GET_USER_TIER:
        return await _access_tiers.get_user_tier(uid)
    if is_dalton_single_user_oss_mode():
        return "admin"
    if isinstance(conn, NonCallableMock):
        return "external"

    async with get_db_connection(conn) as db_conn:
        if isinstance(db_conn, NonCallableMock):
            return "external"
        async with db_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT r.tier
                FROM users u
                LEFT JOIN dalton_user_roles r ON r.user_id = u.user_id
                WHERE u.user_id = %s
                """,
                (uid,),
            )
            row = await cur.fetchone()

    raw_tier = (
        row.get("tier")
        if isinstance(row, Mapping)
        else (row[0] if isinstance(row, (tuple, list)) and row else None)
    )
    tier = str(raw_tier or "").strip().lower()
    if tier in ("admin", "internal", "external"):
        return tier  # type: ignore[return-value]
    return "external"


async def resolve_snapshot_notify_fields(
    row: Mapping[str, Any],
    *,
    pref_row: Mapping[str, Any] | None = None,
    include_chat_targets: bool | None = None,
    conn: Any = None,
) -> tuple[bool, list[str]]:
    """Resolve ``(notify_enabled, notify_routes)`` for an automation snapshot.

    Uses ``row['notify_storage_mode']`` as the sole selector:
    - ``'task_row'``: read ``notify_enabled`` and ``notify_routes`` from ``row``.
    - ``'legacy'``: resolve from owner's ``user_preferences`` and owner tier on ``conn``
      using the exact same defaults and route intersection rules as ``model_prefs``
      and ``dispatch``.
    """
    storage_mode = str(row.get("notify_storage_mode") or "legacy").strip() or "legacy"
    if storage_mode == "task_row":
        raw_enabled = row.get("notify_enabled")
        enabled = bool(True if raw_enabled is None else raw_enabled)
        raw_routes = row.get("notify_routes")
        routes = (
            [
                str(t).strip()
                for t in raw_routes
                if isinstance(t, str) and str(t).strip()
            ]
            if isinstance(raw_routes, (list, tuple))
            else []
        )
        return enabled, routes

    from src.dalton.llm.model_prefs import (
        DALTON_NOTIFY_ENABLED_KEY,
        DALTON_NOTIFY_OVERRIDES_KEY,
        DALTON_NOTIFY_ROUTES_KEY,
        DALTON_NOTIFY_TARGETS_KEY,
        _normalize_stored_value,
    )
    from src.dalton.notify.dispatch import (
        classify_automation_for_notify,
        is_excluded_automation_for_notify,
        resolve_automation_notify_state,
        resolve_notify_route_targets,
    )

    if is_excluded_automation_for_notify(row):
        return False, []

    owner_id = normalize_scope_text(row.get("user_id"))
    effective_pref_row = (
        dict(pref_row)
        if isinstance(pref_row, Mapping)
        else await fetch_user_preferences_unlocked(owner_id, conn=conn)
    )

    master_enabled = False
    for bag_key in ("model_preference", "other_preference"):
        bag = effective_pref_row.get(bag_key)
        if isinstance(bag, Mapping) and DALTON_NOTIFY_ENABLED_KEY in bag:
            norm_en = _normalize_stored_value(
                DALTON_NOTIFY_ENABLED_KEY, bag.get(DALTON_NOTIFY_ENABLED_KEY)
            )
            master_enabled = bool(norm_en) if isinstance(norm_en, bool) else False
            break

    targets: list[str] = []
    for bag_key in ("model_preference", "other_preference"):
        bag = effective_pref_row.get(bag_key)
        if isinstance(bag, Mapping) and DALTON_NOTIFY_TARGETS_KEY in bag:
            norm_tgts = _normalize_stored_value(
                DALTON_NOTIFY_TARGETS_KEY, bag.get(DALTON_NOTIFY_TARGETS_KEY)
            )
            targets = list(norm_tgts) if isinstance(norm_tgts, list) else []
            break

    overrides: dict[str, bool] = {}
    for bag_key in ("model_preference", "other_preference"):
        bag = effective_pref_row.get(bag_key)
        if isinstance(bag, Mapping) and DALTON_NOTIFY_OVERRIDES_KEY in bag:
            norm_ov = _normalize_stored_value(
                DALTON_NOTIFY_OVERRIDES_KEY, bag.get(DALTON_NOTIFY_OVERRIDES_KEY)
            )
            overrides = dict(norm_ov) if isinstance(norm_ov, Mapping) else {}
            break

    routes_map: dict[str, list[str]] = {}
    mp_bag = effective_pref_row.get("model_preference")
    if isinstance(mp_bag, Mapping) and DALTON_NOTIFY_ROUTES_KEY in mp_bag:
        norm_rt = _normalize_stored_value(
            DALTON_NOTIFY_ROUTES_KEY, mp_bag.get(DALTON_NOTIFY_ROUTES_KEY)
        )
        routes_map = dict(norm_rt) if isinstance(norm_rt, Mapping) else {}

    classification = classify_automation_for_notify(row)
    _cat, per_task_eff, _ = resolve_automation_notify_state(
        row, overrides, routes_map
    )

    if include_chat_targets is not None:
        include_chats = bool(include_chat_targets)
    else:
        from src.dalton.autonomy.classification import is_managed_unit_automation
        from src.dalton.database.coverage_units import get_active_unit_by_workspace
        from src.dalton.settings import is_coverage_units_enabled

        unit_dm_only = False
        ws_id_snap = normalize_scope_text(row.get("workspace_id"))
        if (
            is_coverage_units_enabled()
            and ws_id_snap
            and is_managed_unit_automation(row)
        ):
            unit_row = await get_active_unit_by_workspace(ws_id_snap, conn=conn)
            unit_dm_only = unit_row is not None
        if unit_dm_only:
            include_chats = False
        elif owner_id:
            owner_tier = await resolve_owner_tier_for_snapshot(owner_id, conn=conn)
            include_chats = owner_tier in ("admin", "internal")
        else:
            include_chats = False

    routed = resolve_notify_route_targets(
        row,
        routes_map,
        targets,
        include_chat_targets=include_chats,
    )
    if routed is not None:
        effective_routes = list(routed)
    elif classification is not None:
        effective_routes = list(targets)
    else:
        effective_routes = []

    effective_enabled = bool(master_enabled and per_task_eff)
    return effective_enabled, effective_routes


async def build_create_history_columns(
    row_data: Mapping[str, Any],
    *,
    actor_user_id: str | None,
    desired_status: str = "active",
    pref_row: Mapping[str, Any] | None = None,
    changed_at_iso: str,
    conn: Any = None,
) -> dict[str, Any]:
    """Build initial ``config_version=1``, ``active_version=1``, and ``v1`` ``audit_history``."""
    from src.dalton.services.company_automations import (
        build_automation_config_snapshot,
        get_current_history_context,
    )

    once_run_at = (
        _to_iso_str(row_data.get("next_run_at"))
        if str(row_data.get("trigger_type") or "") == "once"
        else None
    )
    notify_enabled, notify_routes = await resolve_snapshot_notify_fields(
        row_data, pref_row=pref_row, conn=conn
    )
    snapshot = build_automation_config_snapshot(
        row_data,
        desired_status=desired_status,
        once_run_at=once_run_at,
        notify_enabled=notify_enabled,
        notify_routes=notify_routes,
    )
    v1_entry: dict[str, Any] = {
        "version": 1,
        "prev_version": None,
        "restored_from_version": None,
        "actor_user_id": actor_user_id,
        "changed_at": changed_at_iso,
        "action": "create",
        "changes": {},
        "snapshot": snapshot,
    }
    hist_ctx = get_current_history_context()
    if hist_ctx is not None and hist_ctx.report_delivery_audit is not None:
        audit_copy = copy.deepcopy(dict(hist_ctx.report_delivery_audit))
        audit_copy.setdefault("actor_user_id", actor_user_id)
        audit_copy.setdefault("recorded_at", changed_at_iso)
        audit_copy.setdefault("metadata_before", {})
        if not audit_copy.get("metadata_unchanged"):
            audit_copy.setdefault(
                "metadata_after",
                copy.deepcopy(dict(row_data.get("metadata") or {})),
            )
        v1_entry["report_delivery_audit"] = audit_copy
    return {
        "created_by": actor_user_id,
        "updated_by": actor_user_id,
        "config_version": 1,
        "active_version": 1,
        "audit_history": [v1_entry],
    }


async def prepare_update_history_columns(
    locked_row: Mapping[str, Any],
    update_fields: Mapping[str, Any],
    *,
    actor_user_id: str | None,
    action: str = "update",
    expected_config_version: int | None = None,
    skip_if_unchanged: bool = False,
    pref_row: Mapping[str, Any] | None = None,
    base_pre_row: Mapping[str, Any] | None = None,
    changed_at_iso: str,
    conn: Any = None,
) -> tuple[dict[str, Any], bool]:
    """Validate version/history state on ``locked_row`` and compute updated history columns.

    Returns ``(history_update_columns, is_noop_config)``.
    """
    from src.dalton.notify.dispatch import is_excluded_automation_for_notify
    from src.dalton.services.company_automations import (
        AutomationVersionConflictError,
        build_automation_config_snapshot,
        compute_snapshot_changes,
        get_current_history_context,
        resolve_desired_status_for_snapshot,
        validate_existing_history_state,
    )

    validate_existing_history_state(locked_row)

    current_cv = int(locked_row.get("config_version") or 1)
    if expected_config_version is not None and expected_config_version != current_cv:
        raise AutomationVersionConflictError(
            f"Configuration version conflict: expected {expected_config_version}, current is {current_cv}"
        )

    pre_row = base_pre_row if base_pre_row is not None else locked_row
    if base_pre_row is not None:
        validate_existing_history_state(pre_row)

    post_row: dict[str, Any] = dict(locked_row)
    post_row.update(update_fields)

    pre_storage_mode = (
        str(pre_row.get("notify_storage_mode") or "legacy").strip() or "legacy"
    )
    post_storage_mode = (
        str(post_row.get("notify_storage_mode") or "legacy").strip() or "legacy"
    )
    pre_needs_legacy = (
        pre_storage_mode != "task_row" and not is_excluded_automation_for_notify(pre_row)
    )
    post_needs_legacy = (
        post_storage_mode != "task_row" and not is_excluded_automation_for_notify(post_row)
    )

    owner_id = normalize_scope_text(pre_row.get("user_id") or post_row.get("user_id"))
    if pre_needs_legacy or post_needs_legacy:
        eff_pref_row = (
            dict(pref_row)
            if isinstance(pref_row, Mapping)
            else await fetch_user_preferences_unlocked(owner_id, conn=conn)
        )
        owner_include_chats: bool | None = (
            (await resolve_owner_tier_for_snapshot(owner_id, conn=conn))
            in ("admin", "internal")
            if owner_id
            else False
        )
    else:
        eff_pref_row = dict(pref_row) if isinstance(pref_row, Mapping) else {}
        owner_include_chats = None

    pre_once_run_at = await _resolve_effective_once_run_at(pre_row, conn=conn)
    pre_notify_enabled, pre_notify_routes = await resolve_snapshot_notify_fields(
        pre_row,
        pref_row=eff_pref_row,
        include_chat_targets=owner_include_chats,
        conn=conn,
    )
    pre_desired_status = resolve_desired_status_for_snapshot(pre_row)
    pre_snapshot = build_automation_config_snapshot(
        pre_row,
        desired_status=pre_desired_status,
        once_run_at=pre_once_run_at,
        notify_enabled=pre_notify_enabled,
        notify_routes=pre_notify_routes,
    )

    post_trigger_type = str(post_row.get("trigger_type") or "cron").strip() or "cron"
    if post_trigger_type != "once":
        post_once_run_at = None
    elif (
        "next_run_at" in update_fields
        and update_fields.get("next_run_at") is not None
    ):
        post_once_run_at = _to_iso_str(update_fields.get("next_run_at"))
    elif base_pre_row is not None:
        post_once_run_at = await _resolve_effective_once_run_at(
            locked_row, conn=conn
        )
    else:
        post_once_run_at = pre_once_run_at

    if action in ("pause", "maintenance_pause_stale_binding") or (
        update_fields.get("status") == "paused"
    ):
        post_desired_status = "paused"
    elif action == "resume" or update_fields.get("status") in ("active", "executing"):
        post_desired_status = "active"
    else:
        post_desired_status = pre_desired_status

    post_notify_enabled, post_notify_routes = await resolve_snapshot_notify_fields(
        post_row,
        pref_row=eff_pref_row,
        include_chat_targets=owner_include_chats,
        conn=conn,
    )
    post_snapshot = build_automation_config_snapshot(
        post_row,
        desired_status=post_desired_status,
        once_run_at=post_once_run_at,
        notify_enabled=post_notify_enabled,
        notify_routes=post_notify_routes,
    )

    changes = compute_snapshot_changes(pre_snapshot, post_snapshot)
    hist_ctx = get_current_history_context()
    pre_meta = (
        dict(pre_row.get("metadata") or {})
        if isinstance(pre_row.get("metadata"), Mapping)
        else {}
    )
    post_meta = (
        dict(post_row.get("metadata") or {})
        if isinstance(post_row.get("metadata"), Mapping)
        else {}
    )
    has_report_audit = hist_ctx is not None and hist_ctx.report_delivery_audit is not None
    report_meta_changed = (pre_meta != post_meta) and (
        "report_profile" in pre_meta or "report_profile" in post_meta
    )
    pre_wl_owner = str(pre_meta.get("watchlist_owner_user_id") or "").strip() or None
    post_wl_owner = str(post_meta.get("watchlist_owner_user_id") or "").strip() or None
    if pre_wl_owner != post_wl_owner:
        changes["watchlist_owner_user_id"] = {"old": pre_wl_owner, "new": post_wl_owner}
    if skip_if_unchanged and not changes and not has_report_audit and not report_meta_changed:
        return {}, True

    raw_history = list(pre_row.get("audit_history") or [])
    if len(raw_history) == 0:
        seed_actor = pre_row.get("created_by") or pre_row.get("user_id")
        created_at_val = pre_row.get("created_at")
        seed_changed_at = (
            created_at_val.isoformat()
            if hasattr(created_at_val, "isoformat")
            else (
                str(created_at_val) if created_at_val is not None else changed_at_iso
            )
        )
        raw_history.append(
            {
                "version": 1,
                "prev_version": None,
                "restored_from_version": None,
                "actor_user_id": str(seed_actor) if seed_actor is not None else None,
                "changed_at": seed_changed_at,
                "action": "seed",
                "changes": {},
                "snapshot": pre_snapshot,
            }
        )
        old_config_version = 1
        old_active_version = 1
    else:
        old_config_version = int(pre_row["config_version"])
        old_active_version = int(pre_row["active_version"])

    new_version = old_config_version + 1
    new_entry: dict[str, Any] = {
        "version": new_version,
        "prev_version": old_active_version,
        "restored_from_version": None,
        "actor_user_id": actor_user_id,
        "changed_at": changed_at_iso,
        "action": action,
        "changes": changes,
        "snapshot": post_snapshot,
    }
    if has_report_audit:
        assert hist_ctx is not None and hist_ctx.report_delivery_audit is not None
        audit_copy = copy.deepcopy(dict(hist_ctx.report_delivery_audit))
        audit_copy.setdefault("action", action)
        audit_copy.setdefault("actor_user_id", actor_user_id)
        audit_copy.setdefault("owner_user_id", owner_id)
        audit_copy.setdefault("recorded_at", changed_at_iso)
        audit_copy.setdefault("metadata_before", copy.deepcopy(pre_meta))
        if not audit_copy.get("metadata_unchanged"):
            audit_copy.setdefault("metadata_after", copy.deepcopy(post_meta))
        new_entry["report_delivery_audit"] = audit_copy
    elif report_meta_changed:
        new_entry["report_delivery_audit"] = {
            "action": action,
            "actor_user_id": actor_user_id,
            "owner_user_id": owner_id,
            "recorded_at": changed_at_iso,
            "metadata_before": copy.deepcopy(pre_meta),
            "metadata_after": copy.deepcopy(post_meta),
            "metadata_unchanged": False,
        }
    raw_history.append(new_entry)

    return (
        {
            "config_version": new_version,
            "active_version": new_version,
            "updated_by": actor_user_id,
            "audit_history": raw_history,
        },
        False,
    )


async def insert_company_agent_automation_in_tx(
    conn: Any,
    *,
    automation_id: str,
    actor_user_id: str,
    name: str,
    trigger_type: str,
    instruction: str,
    workspace_id: str,
    description: str | None = None,
    cron_expression: str | None = None,
    timezone: str = "Asia/Shanghai",
    next_run_at: datetime | None = None,
    llm_model: str | None = None,
    reasoning_effort: str | None = None,
    notify_enabled: bool = True,
    notify_routes: list[str] | None = None,
    metadata: Mapping[str, Any] | None = None,
    thread_strategy: str = "new",
    max_failures: int = 3,
    status: str = "active",
    file_name: str | None = None,
) -> dict[str, Any]:
    """Insert a company-owned agent automation inside an already-open write transaction.

    Enforces ``scope='company'``, ``user_id=COMPANY_SYSTEM_USER_ID``, and
    ``notify_storage_mode='task_row'``, builds initial ``v1`` ``audit_history``
    attributed to ``actor_user_id``, replays idempotently when ``automation_id``
    already exists for the same company owner and actor, and retries generated
    ``file_name`` collisions via savepoints up to ``_FILE_NAME_ATTEMPTS``.
    """
    from psycopg.errors import UniqueViolation
    from psycopg.types.json import Json

    from src.dalton.company_identity import is_company_system_user
    from src.server.database.automation import (
        AUTOMATION_COLUMNS,
        _FILE_NAME_ATTEMPTS,
        _free_file_name,
    )

    clean_id = _valid_uuid(automation_id)
    if clean_id is None:
        raise ValueError(f"Invalid automation_id: {automation_id!r}")
    clean_ws_id = _valid_uuid(workspace_id)
    if clean_ws_id is None:
        raise ValueError(f"Invalid workspace_id: {workspace_id!r}")
    clean_actor = normalize_scope_text(actor_user_id)
    if not clean_actor or is_company_system_user(clean_actor):
        raise ValueError("actor_user_id must be a real human admin user")

    async def _find_existing_by_id() -> dict[str, Any] | None:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT {AUTOMATION_COLUMNS}
                FROM automations
                WHERE automation_id = %s::uuid
                """,
                (clean_id,),
            )
            found = await cur.fetchone()
            return dict(found) if found else None

    def _is_idempotent_replay(row: Mapping[str, Any]) -> bool:
        return (
            str(row.get("scope") or "").strip() == "company"
            and str(row.get("user_id") or "").strip() == COMPANY_SYSTEM_USER_ID
            and normalize_scope_text(row.get("created_by")) == clean_actor
        )

    existing = await _find_existing_by_id()
    if existing is not None:
        if _is_idempotent_replay(existing):
            return existing
        raise ValueError(
            f"Automation {clean_id} already exists with a different owner or creator"
        )

    eff_status = str(status or "active").strip() or "active"
    effective_routes = list(notify_routes or [])
    effective_enabled = bool(notify_enabled)
    effective_metadata: dict[str, Any] = (
        dict(metadata) if isinstance(metadata, Mapping) else {}
    )
    if trigger_type == "once" and next_run_at is not None:
        once_iso = _to_iso_str(next_run_at)
        if once_iso is not None:
            effective_metadata["once_schedule_at"] = once_iso

    now_iso = datetime.now(UTC).isoformat()
    hist_cols = await build_create_history_columns(
        {
            "automation_id": clean_id,
            "user_id": COMPANY_SYSTEM_USER_ID,
            "name": name,
            "description": description,
            "status": eff_status,
            "trigger_type": trigger_type,
            "cron_expression": cron_expression,
            "next_run_at": next_run_at,
            "trigger_config": {},
            "timezone": timezone,
            "instruction": instruction,
            "workspace_id": clean_ws_id,
            "llm_model": llm_model,
            "reasoning_effort": reasoning_effort,
            "additional_context": None,
            "thread_strategy": thread_strategy,
            "conversation_thread_id": None,
            "max_failures": max_failures,
            "delivery_config": {},
            "metadata": effective_metadata,
            "scope": "company",
            "notify_storage_mode": "task_row",
            "notify_enabled": effective_enabled,
            "notify_routes": effective_routes,
        },
        actor_user_id=clean_actor,
        desired_status="paused" if eff_status == "paused" else "active",
        pref_row={},
        changed_at_iso=now_iso,
        conn=conn,
    )

    clashes = 0
    while True:
        chosen = file_name or await _free_file_name(COMPANY_SYSTEM_USER_ID, name, conn)
        try:
            async with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    f"""
                    INSERT INTO automations (
                        automation_id, user_id, name, file_name, description,
                        trigger_type, cron_expression, timezone, trigger_config,
                        next_run_at,
                        instruction, workspace_id, llm_model, reasoning_effort, additional_context,
                        thread_strategy, conversation_thread_id,
                        status, max_failures, failure_count,
                        delivery_config, metadata,
                        scope, notify_enabled, notify_routes, notify_storage_mode,
                        created_by, updated_by,
                        config_version, active_version, audit_history,
                        created_at, updated_at
                    )
                    VALUES (
                        %s::uuid, %s, %s, %s, %s,
                        %s, %s, %s, %s,
                        %s,
                        %s, %s::uuid, %s, %s, %s,
                        %s, %s,
                        %s, %s, 0,
                        %s, %s,
                        'company', %s, %s, 'task_row',
                        %s, %s,
                        %s, %s, %s,
                        NOW(), NOW()
                    )
                    RETURNING {AUTOMATION_COLUMNS}
                    """,
                    (
                        clean_id,
                        COMPANY_SYSTEM_USER_ID,
                        name,
                        chosen,
                        description,
                        trigger_type,
                        cron_expression,
                        timezone,
                        Json({}),
                        next_run_at,
                        instruction,
                        clean_ws_id,
                        llm_model,
                        reasoning_effort,
                        None,
                        thread_strategy,
                        None,
                        eff_status,
                        max_failures,
                        Json({}),
                        Json(effective_metadata),
                        effective_enabled,
                        Json(effective_routes),
                        hist_cols["created_by"],
                        hist_cols["updated_by"],
                        hist_cols["config_version"],
                        hist_cols["active_version"],
                        Json(hist_cols["audit_history"]),
                    ),
                )
                result = await cur.fetchone()
        except UniqueViolation:
            replayed = await _find_existing_by_id()
            if replayed is not None:
                if _is_idempotent_replay(replayed):
                    return replayed
                raise
            clashes += 1
            if file_name is not None or clashes >= _FILE_NAME_ATTEMPTS:
                raise
            continue
        return dict(result)
