"""SQL for the unified company task API.

Company agent rows must match both ``scope = 'company'`` and the fixed company
user. Script rows are limited to caller-supplied manifest job keys. Reads do
not insert or seed. Script schedule writes update an existing definition row
and may cancel queued runs; they do not insert a definition.
"""

from __future__ import annotations

from datetime import UTC, datetime
import json
from typing import Any
import uuid

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID
from src.server.database.pool import get_db_connection

COMPANY_DISMISSED_EXECUTIONS_PREF_KEY = "dalton_company_dismissed_executions"
_MAX_VIEWER_COMPANY_DISMISSALS = 500


def _clean_uuid(raw: Any) -> str | None:
    try:
        return str(uuid.UUID(str(raw)))
    except (ValueError, TypeError, AttributeError):
        return None


async def find_present_job_keys(
    job_keys: list[str],
    *,
    conn: Any = None,
) -> set[str]:
    """Return manifest keys that have a definition row, including soft-deleted rows."""
    if not job_keys:
        return set()
    async with get_db_connection(conn) as db_conn:
        async with db_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT job_key
                FROM dalton_data_task_defs
                WHERE job_key = ANY(%s)
                """,
                (list(job_keys),),
            )
            rows = await cur.fetchall()
    return {str(row["job_key"]) for row in rows if row.get("job_key")}


async def list_company_agent_rows(
    *,
    status: str | None = None,
    include_deleted: bool = False,
    conn: Any = None,
) -> list[dict[str, Any]]:
    """Return every non-deleted company agent, optionally filtered by ``automations.status``.

    The caller sorts and pages the merged catalog. This query is not itself a page.
    """
    from src.server.database.automation import AUTOMATION_COLUMNS, _last_execution_join

    deleted_sql = (
        "automations.deleted_at IS NOT NULL"
        if include_deleted
        else "automations.deleted_at IS NULL"
    )
    where_parts = [
        deleted_sql,
        "automations.scope = 'company'",
        "automations.user_id = %s",
    ]
    params: list[Any] = [COMPANY_SYSTEM_USER_ID]
    if status:
        where_parts.append("automations.status = %s")
        params.append(status)
    where_clause = " AND ".join(where_parts)
    async with get_db_connection(conn) as db_conn:
        async with db_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT {AUTOMATION_COLUMNS}, le.last_execution
                FROM automations
                {_last_execution_join("automations")}
                WHERE {where_clause}
                """,
                tuple(params),
            )
            rows = await cur.fetchall()
    return [dict(row) for row in rows]


async def list_company_attention_agent_rows(
    *,
    dismissed_execution_ids: list[str] | None = None,
    include_dalton: bool = True,
    report_skill_regex: str | None = None,
    limit: int = 100,
    conn: Any = None,
) -> tuple[list[dict[str, Any]], int]:
    """Return bounded DB-filtered company agent rows that may need attention, plus candidate total."""
    from src.dalton.database.company_automations import (
        ATTENTION_CANDIDATE_MAX_LIMIT,
        build_agent_attention_sql_predicate,
    )
    from src.server.database.automation import AUTOMATION_COLUMNS, _last_execution_join

    safe_limit = max(1, min(int(limit), ATTENTION_CANDIDATE_MAX_LIMIT))
    attention_sql, attention_params = build_agent_attention_sql_predicate(
        include_dalton=include_dalton,
        include_route_warning_candidates=include_dalton,
        report_skill_regex=report_skill_regex,
        company_route_check=True,
        dismissed_execution_ids=dismissed_execution_ids,
    )
    where_clause = (
        "automations.deleted_at IS NULL"
        " AND automations.scope = 'company'"
        " AND automations.user_id = %s"
        f" AND {attention_sql}"
    )
    params: list[Any] = [COMPANY_SYSTEM_USER_ID, *attention_params]
    join_sql = _last_execution_join("automations")
    async with get_db_connection(conn) as db_conn:
        async with db_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT COUNT(*) AS cnt
                FROM automations
                {join_sql}
                WHERE {where_clause}
                """,
                tuple(params),
            )
            count_row = await cur.fetchone()
            total = int((count_row or {}).get("cnt", 0))
            if total == 0:
                return [], 0
            await cur.execute(
                f"""
                SELECT {AUTOMATION_COLUMNS}, le.last_execution
                FROM automations
                {join_sql}
                WHERE {where_clause}
                ORDER BY automations.updated_at DESC, automations.automation_id ASC
                LIMIT %s
                """,
                (*params, safe_limit),
            )
            rows = await cur.fetchall()
    return [dict(row) for row in rows], total


async def list_company_attention_script_rows(
    job_keys: list[str],
    *,
    dismissed_execution_ids: list[str] | None = None,
    include_dalton: bool = True,
    limit: int = 100,
    conn: Any = None,
) -> tuple[list[dict[str, Any]], int]:
    """Return bounded DB-filtered company script definitions with their latest run that may need attention."""
    from src.dalton.database.company_automations import ATTENTION_CANDIDATE_MAX_LIMIT

    if not job_keys:
        return [], 0
    safe_limit = max(1, min(int(limit), ATTENTION_CANDIDATE_MAX_LIMIT))
    cleaned_dismissed = [
        str(eid).strip().lower()
        for eid in (dismissed_execution_ids or [])
        if str(eid or "").strip()
    ]
    params: list[Any] = [list(job_keys)]
    if cleaned_dismissed:
        not_dismissed_sql = (
            "(lr.run_id IS NULL OR NOT (LOWER(lr.run_id::text) = ANY(%s)))"
        )
    else:
        not_dismissed_sql = "TRUE"

    def _append_dismissed() -> None:
        if cleaned_dismissed:
            params.append(cleaned_dismissed)

    or_parts: list[str] = [
        f"(d.enabled = FALSE AND {not_dismissed_sql})",
    ]
    _append_dismissed()

    or_parts.append(
        f"(lr.run_id IS NOT NULL"
        f" AND lr.status IN ('failed', 'timed_out', 'timeout')"
        f" AND {not_dismissed_sql})"
    )
    _append_dismissed()

    or_parts.append(
        f"(lr.run_id IS NOT NULL"
        f" AND lr.status = 'succeeded'"
        f" AND lr.notify_status = 'failed'"
        f" AND {not_dismissed_sql})"
    )
    _append_dismissed()

    if include_dalton:
        or_parts.append(
            f"(lr.run_id IS NOT NULL"
            f" AND lr.status = 'succeeded'"
            f" AND {not_dismissed_sql}"
            f" AND EXISTS ("
            f"   SELECT 1 FROM dalton_notify_deliveries dnd"
            f"   WHERE dnd.execution_id = lr.run_id::text"
            f"     AND dnd.status IN ('failed', 'pending')"
            f"     AND COALESCE(dnd.payload_json->>'source', '') <> 'automation_report_failure_alert'"
            f" ))"
        )
        _append_dismissed()

    lateral_sql = """
        LEFT JOIN LATERAL (
            SELECT
                r.run_id,
                r.job_key,
                r.status,
                r.exit_code,
                r.failure_reason,
                r.notify_status,
                r.triggered_by_user_id,
                r.log_tail,
                r.trigger_source,
                r.scheduled_slot_utc,
                r.started_at,
                r.completed_at,
                r.created_at
            FROM dalton_data_task_runs r
            WHERE r.job_key = d.job_key
            ORDER BY r.created_at DESC, r.run_id ASC
            LIMIT 1
        ) lr ON TRUE
    """
    where_clause = (
        "d.deleted_at IS NULL"
        " AND d.job_key = ANY(%s)"
        " AND d.paused_by_user = FALSE"
        " AND (lr.status IS NULL OR lr.status NOT IN ('queued', 'starting', 'running', 'pending'))"
        f" AND ({' OR '.join(or_parts)})"
    )
    async with get_db_connection(conn) as db_conn:
        async with db_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT COUNT(*) AS cnt
                FROM dalton_data_task_defs d
                {lateral_sql}
                WHERE {where_clause}
                """,
                tuple(params),
            )
            count_row = await cur.fetchone()
            total = int((count_row or {}).get("cnt", 0))
            if total == 0:
                return [], 0
            await cur.execute(
                f"""
                SELECT
                    d.job_key,
                    d.title,
                    d.cron_expr,
                    d.timezone,
                    d.enabled,
                    d.paused_by_user,
                    d.notify_enabled,
                    d.notify_routes,
                    d.notify_storage_mode,
                    d.config_version,
                    d.active_version,
                    d.updated_by,
                    d.updated_at,
                    d.migration_state,
                    d.deleted_at,
                    d.deleted_by,
                    CASE
                        WHEN lr.run_id IS NULL THEN NULL
                        ELSE jsonb_build_object(
                            'run_id', lr.run_id,
                            'job_key', lr.job_key,
                            'status', lr.status,
                            'exit_code', lr.exit_code,
                            'failure_reason', lr.failure_reason,
                            'notify_status', lr.notify_status,
                            'triggered_by_user_id', lr.triggered_by_user_id,
                            'log_tail', lr.log_tail,
                            'trigger_source', lr.trigger_source,
                            'scheduled_slot_utc', lr.scheduled_slot_utc,
                            'started_at', lr.started_at,
                            'completed_at', lr.completed_at,
                            'created_at', lr.created_at
                        )
                    END AS latest_run
                FROM dalton_data_task_defs d
                {lateral_sql}
                WHERE {where_clause}
                ORDER BY d.updated_at DESC, d.job_key ASC
                LIMIT %s
                """,
                (*params, safe_limit),
            )
            rows = await cur.fetchall()
    return [dict(row) for row in rows], total


async def get_company_agent_execution_by_id(
    automation_id: str,
    execution_id: str,
    *,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Read one execution belonging to a live company agent."""
    clean_auto = _clean_uuid(automation_id)
    clean_exec = _clean_uuid(execution_id)
    if clean_auto is None or clean_exec is None:
        return None
    async with get_db_connection(conn) as db_conn:
        async with db_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT
                    e.automation_execution_id,
                    e.automation_id,
                    e.status,
                    e.completed_at,
                    e.delivery_result,
                    e.dismissed_at
                FROM automation_executions e
                JOIN automations a ON a.automation_id = e.automation_id
                WHERE e.automation_execution_id = %s::uuid
                  AND e.automation_id = %s::uuid
                  AND a.scope = 'company'
                  AND a.user_id = %s
                  AND a.deleted_at IS NULL
                """,
                (clean_exec, clean_auto, COMPANY_SYSTEM_USER_ID),
            )
            row = await cur.fetchone()
    return dict(row) if row else None


async def get_script_run_by_id(
    job_key: str,
    run_id: str,
    *,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Read one run belonging to a manifest data script."""
    clean_run = _clean_uuid(run_id)
    if clean_run is None or not job_key:
        return None
    async with get_db_connection(conn) as db_conn:
        async with db_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT
                    r.run_id,
                    r.job_key,
                    r.status,
                    r.notify_status,
                    r.completed_at,
                    r.created_at
                FROM dalton_data_task_runs r
                JOIN dalton_data_task_defs d ON d.job_key = r.job_key
                WHERE r.run_id = %s::uuid
                  AND r.job_key = %s
                  AND d.deleted_at IS NULL
                """,
                (clean_run, job_key),
            )
            row = await cur.fetchone()
    return dict(row) if row else None


async def load_viewer_company_dismissals(
    user_id: str,
    *,
    conn: Any = None,
) -> dict[str, str]:
    """Return viewer-scoped dismissed company execution timestamps keyed by lowercase execution id."""
    cleaned_uid = str(user_id or "").strip()
    if not cleaned_uid:
        return {}
    try:
        async with get_db_connection(conn) as db_conn:
            async with db_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT other_preference->%s::text AS dismissed "
                    "FROM user_preferences WHERE user_id = %s",
                    (COMPANY_DISMISSED_EXECUTIONS_PREF_KEY, cleaned_uid),
                )
                row = await cur.fetchone()
    except Exception:
        return {}
    raw = (row or {}).get("dismissed")
    if not isinstance(raw, dict):
        return {}
    result: dict[str, str] = {}
    for k, v in raw.items():
        clean_k = str(k or "").strip().lower()
        clean_v = str(v or "").strip()
        if clean_k and clean_v:
            result[clean_k] = clean_v
    return result


async def record_viewer_company_dismissal(
    user_id: str,
    execution_id: str,
    *,
    conn: Any = None,
) -> str:
    """Persist a viewer-scoped dismissal timestamp for a company agent or script execution."""
    cleaned_uid = str(user_id or "").strip()
    cleaned_exec = str(execution_id or "").strip().lower()
    if not cleaned_uid or not cleaned_exec:
        raise ValueError("user_id and execution_id are required")
    now_iso = datetime.now(UTC).isoformat()

    existing = await load_viewer_company_dismissals(cleaned_uid, conn=conn)
    dismissed_at = existing.get(cleaned_exec) or now_iso
    merged = dict(existing)
    merged[cleaned_exec] = dismissed_at
    if len(merged) > _MAX_VIEWER_COMPANY_DISMISSALS:
        ordered = sorted(merged.items(), key=lambda kv: kv[1], reverse=True)
        merged = dict(ordered[:_MAX_VIEWER_COMPANY_DISMISSALS])
    payload_json = json.dumps(merged)

    async with get_db_connection(conn) as db_conn:
        async with db_conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO user_preferences (
                    user_preference_id, user_id, other_preference, created_at, updated_at
                )
                VALUES (
                    gen_random_uuid(),
                    %s,
                    jsonb_build_object(%s::text, %s::jsonb),
                    NOW(),
                    NOW()
                )
                ON CONFLICT (user_id) DO UPDATE
                SET other_preference = jsonb_set(
                    COALESCE(user_preferences.other_preference, '{}'::jsonb),
                    ARRAY[%s::text],
                    %s::jsonb,
                    true
                ),
                updated_at = NOW()
                """,
                (
                    cleaned_uid,
                    COMPANY_DISMISSED_EXECUTIONS_PREF_KEY,
                    payload_json,
                    COMPANY_DISMISSED_EXECUTIONS_PREF_KEY,
                    payload_json,
                ),
            )
    return dismissed_at


async def get_company_agent_detail(
    automation_id: str,
    *,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Return one company-owned agent, including a soft-deleted row.

    A row matches only when both ``scope`` and ``user_id`` are the company
    identity. ``deleted_at`` is left for the caller so a refusal can happen
    before a not-found answer.
    """
    from src.server.database.automation import AUTOMATION_COLUMNS, _last_execution_join

    clean_id = _clean_uuid(automation_id)
    if clean_id is None:
        return None
    async with get_db_connection(conn) as db_conn:
        async with db_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT {AUTOMATION_COLUMNS}, le.last_execution
                FROM automations
                {_last_execution_join("automations")}
                WHERE automations.automation_id = %s::uuid
                  AND automations.scope = 'company'
                  AND automations.user_id = %s
                """,
                (clean_id, COMPANY_SYSTEM_USER_ID),
            )
            row = await cur.fetchone()
    return dict(row) if row else None


async def get_automation_owner_identity(
    automation_id: str,
    *,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Return owner, scope, workspace, and deleted_at for any automation id."""
    clean_id = _clean_uuid(automation_id)
    if clean_id is None:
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
                    deleted_at
                FROM automations
                WHERE automation_id = %s::uuid
                """,
                (clean_id,),
            )
            row = await cur.fetchone()
    return dict(row) if row else None


_DEF_READ_COLUMNS = """
    job_key,
    title,
    cron_expr,
    timezone,
    enabled,
    paused_by_user,
    notify_enabled,
    notify_routes,
    notify_storage_mode,
    config_version,
    active_version,
    updated_by,
    updated_at,
    migration_state,
    deleted_at,
    deleted_by
"""


async def list_active_manifest_def_rows(
    job_keys: list[str],
    *,
    include_deleted: bool = False,
    conn: Any = None,
) -> list[dict[str, Any]]:
    """Return definition rows whose keys are in ``job_keys``.

    ``include_deleted`` selects only soft-deleted rows. The default stays
    ``deleted_at IS NULL``.
    """
    if not job_keys:
        return []
    deleted_sql = "deleted_at IS NOT NULL" if include_deleted else "deleted_at IS NULL"
    async with get_db_connection(conn) as db_conn:
        async with db_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT {_DEF_READ_COLUMNS}
                FROM dalton_data_task_defs
                WHERE {deleted_sql}
                  AND job_key = ANY(%s)
                """,
                (list(job_keys),),
            )
            rows = await cur.fetchall()
    return [dict(row) for row in rows]


async def get_script_def_row(
    job_key: str,
    *,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Return one definition row, including a soft-deleted row."""
    async with get_db_connection(conn) as db_conn:
        async with db_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT {_DEF_READ_COLUMNS}
                FROM dalton_data_task_defs
                WHERE job_key = %s
                """,
                (job_key,),
            )
            row = await cur.fetchone()
    return dict(row) if row else None


async def get_script_history_row(
    job_key: str,
    *,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Read script version counters and audit_history without writing."""
    async with get_db_connection(conn) as db_conn:
        async with db_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT
                    job_key,
                    config_version,
                    active_version,
                    audit_history,
                    updated_at,
                    deleted_at
                FROM dalton_data_task_defs
                WHERE job_key = %s
                """,
                (job_key,),
            )
            row = await cur.fetchone()
    return dict(row) if row else None


async def list_latest_script_runs(
    job_keys: list[str],
    *,
    conn: Any = None,
) -> dict[str, dict[str, Any]]:
    """Return the newest run per active manifest job.

    Newest is ``created_at DESC, run_id ASC``, the same tie break as the
    company execution feed. A soft-deleted definition contributes no run.
    """
    if not job_keys:
        return {}
    async with get_db_connection(conn) as db_conn:
        async with db_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT DISTINCT ON (r.job_key)
                    r.run_id,
                    r.job_key,
                    r.status,
                    r.exit_code,
                    r.failure_reason,
                    r.notify_status,
                    r.triggered_by_user_id,
                    r.log_tail,
                    r.trigger_source,
                    r.scheduled_slot_utc,
                    r.started_at,
                    r.completed_at,
                    r.created_at
                FROM dalton_data_task_runs r
                JOIN dalton_data_task_defs d ON d.job_key = r.job_key
                WHERE d.deleted_at IS NULL
                  AND r.job_key = ANY(%s)
                ORDER BY r.job_key, r.created_at DESC, r.run_id ASC
                """,
                (list(job_keys),),
            )
            rows = await cur.fetchall()
    return {str(row["job_key"]): dict(row) for row in rows if row.get("job_key")}


async def list_company_agent_execution_window(
    *,
    automation_id: str | None = None,
    thread_id: str | None = None,
    status: str | None = None,
    fetch_limit: int,
    conn: Any = None,
) -> list[dict[str, Any]]:
    """Return the newest company-agent executions, already ordered for the merge.

    ``fetch_limit`` is the global window ``offset + limit + 1``. Any row in the
    global top of that size is inside the top of its own engine, so the caller
    can merge this window with the script window.
    """
    from src.server.database.automation import EXECUTION_COLUMNS

    if fetch_limit < 1:
        return []
    async with get_db_connection(conn) as db_conn:
        async with db_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT
                    {EXECUTION_COLUMNS},
                    a.name AS automation_name,
                    a.trigger_type,
                    COALESCE(t.workspace_id, a.workspace_id) AS workspace_id,
                    'agent' AS engine_kind
                FROM automation_executions e
                JOIN automations a ON a.automation_id = e.automation_id
                LEFT JOIN conversation_threads t
                    ON t.conversation_thread_id = e.conversation_thread_id
                WHERE a.user_id = %s
                  AND a.scope = 'company'
                  AND a.deleted_at IS NULL
                  AND (%s::uuid IS NULL OR e.automation_id = %s::uuid)
                  AND (%s::uuid IS NULL OR e.conversation_thread_id = %s::uuid)
                  AND (%s::text IS NULL OR e.status = %s)
                ORDER BY e.created_at DESC, e.automation_execution_id ASC
                LIMIT %s
                """,
                (
                    COMPANY_SYSTEM_USER_ID,
                    automation_id,
                    automation_id,
                    thread_id,
                    thread_id,
                    status,
                    status,
                    fetch_limit,
                ),
            )
            rows = await cur.fetchall()
    return [dict(row) for row in rows]


async def list_script_execution_window(
    *,
    job_keys: list[str],
    job_key: str | None = None,
    status: str | None = None,
    fetch_limit: int,
    conn: Any = None,
) -> list[dict[str, Any]]:
    """Return the newest manifest-script runs, ordered for the company merge."""
    if fetch_limit < 1 or not job_keys:
        return []
    async with get_db_connection(conn) as db_conn:
        async with db_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT
                    r.run_id AS automation_execution_id,
                    ('data:' || r.job_key) AS automation_id,
                    d.title AS automation_name,
                    r.status,
                    r.scheduled_slot_utc AS scheduled_at,
                    r.started_at,
                    r.completed_at,
                    r.created_at,
                    r.exit_code,
                    r.failure_reason,
                    r.notify_status,
                    r.triggered_by_user_id,
                    r.log_tail,
                    r.trigger_source,
                    'script' AS engine_kind
                FROM dalton_data_task_runs r
                JOIN dalton_data_task_defs d ON d.job_key = r.job_key
                WHERE d.deleted_at IS NULL
                  AND d.job_key = ANY(%s)
                  AND (%s::text IS NULL OR r.job_key = %s)
                  AND (%s::text IS NULL OR r.status = %s)
                ORDER BY r.created_at DESC, r.run_id ASC
                LIMIT %s
                """,
                (
                    list(job_keys),
                    job_key,
                    job_key,
                    status,
                    status,
                    fetch_limit,
                ),
            )
            rows = await cur.fetchall()
    return [dict(row) for row in rows]


async def read_user_model_preferences(
    user_ids: list[str],
    *,
    conn: Any = None,
) -> dict[str, Any]:
    """Return ``model_preference`` for the given users.

    A missing row is omitted. Database errors propagate; this function does not
    turn a failed preference read into an empty route list.
    """
    cleaned = [str(user_id) for user_id in user_ids if str(user_id or "").strip()]
    if not cleaned:
        return {}
    async with get_db_connection(conn) as db_conn:
        async with db_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT user_id, model_preference
                FROM user_preferences
                WHERE user_id = ANY(%s)
                """,
                (cleaned,),
            )
            rows = await cur.fetchall()
    return {str(row["user_id"]): row.get("model_preference") for row in rows}


_DEF_LOCK_COLUMNS = _DEF_READ_COLUMNS + ",\n    audit_history"


def _require_write_conn(conn: Any) -> None:
    """Definition writes must stay on the caller's open transaction."""
    if conn is None:
        raise RuntimeError("script definition writes require the caller's transaction")


async def lock_script_def_for_update(
    job_key: str,
    *,
    conn: Any,
) -> dict[str, Any] | None:
    """Lock one existing definition row. Does not insert a missing row."""
    _require_write_conn(conn)
    async with get_db_connection(conn) as db_conn:
        async with db_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT {_DEF_LOCK_COLUMNS}
                FROM dalton_data_task_defs
                WHERE job_key = %s
                FOR UPDATE
                """,
                (job_key,),
            )
            row = await cur.fetchone()
    return dict(row) if row else None


async def update_locked_script_def(
    job_key: str,
    *,
    enabled: bool,
    paused_by_user: bool,
    cron_expr: str,
    timezone: str,
    config_version: int,
    active_version: int,
    updated_by: str,
    audit_history: list[Any],
    expected_config_version: int,
    conn: Any,
) -> bool:
    """Update schedule and version columns of the row locked by the caller.

    Notification, cos, command, migration, and deletion columns are not written.
    ``False`` means the locked version no longer matches ``expected_config_version``.
    """
    _require_write_conn(conn)
    async with get_db_connection(conn) as db_conn:
        async with db_conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE dalton_data_task_defs
                SET
                    enabled = %s,
                    paused_by_user = %s,
                    cron_expr = %s,
                    timezone = %s,
                    config_version = %s,
                    active_version = %s,
                    updated_by = %s,
                    audit_history = %s,
                    updated_at = NOW()
                WHERE job_key = %s
                  AND config_version = %s
                """,
                (
                    enabled,
                    paused_by_user,
                    cron_expr,
                    timezone,
                    config_version,
                    active_version,
                    updated_by,
                    Jsonb(audit_history),
                    job_key,
                    expected_config_version,
                ),
            )
            return cur.rowcount == 1


async def cancel_queued_script_runs(
    job_key: str,
    *,
    failure_reason: str,
    trigger_source: str | None = None,
    conn: Any,
) -> int:
    """Cancel queued runs that have not started. Leave starting and running rows."""
    _require_write_conn(conn)
    sql = """
        UPDATE dalton_data_task_runs
        SET
            status = 'cancelled',
            failure_reason = %s,
            notify_status = 'skipped',
            completed_at = NOW(),
            updated_at = NOW()
        WHERE job_key = %s
          AND status = 'queued'
    """
    params: list[Any] = [failure_reason, job_key]
    if trigger_source is not None:
        sql += " AND trigger_source = %s"
        params.append(trigger_source)
    async with get_db_connection(conn) as db_conn:
        async with db_conn.cursor() as cur:
            await cur.execute(sql, tuple(params))
            return int(cur.rowcount or 0)
