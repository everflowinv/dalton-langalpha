"""Postgres-backed backend drain state and live workload status queries.

Shared by Everflow production deploys, standalone core upgrades, the
``src.server.ops.drain`` CLI, ``AutomationScheduler``, and FastAPI lifespan
startup cleanup.

All state lives in PostgreSQL (``dalton_backend_drain``) so multi-worker
processes and future blue/green backend pairs read the exact same truth.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from psycopg.errors import UndefinedTable
from psycopg.rows import dict_row

from src.server.database.pool import get_db_connection

logger = logging.getLogger(__name__)

DEFAULT_DRAIN_TARGET = "default"

# Matches scripts/dalton/ops/prod/backend_busy_threads.sql: stale >15m
# automation threads whose executions are all terminal and have no live
# response do not count as active work.
BUSY_THREADS_WHERE_SQL = """
    ct.current_status = 'in_progress'
    AND NOT (
        ct.updated_at < NOW() - INTERVAL '15 minutes'
        AND EXISTS (
            SELECT 1
            FROM automation_executions ae
            WHERE ae.conversation_thread_id = ct.conversation_thread_id
        )
        AND NOT EXISTS (
            SELECT 1
            FROM automation_executions ae
            WHERE ae.conversation_thread_id = ct.conversation_thread_id
              AND ae.status NOT IN ('completed', 'failed', 'skipped', 'cancelled', 'timeout')
        )
        AND NOT EXISTS (
            SELECT 1
            FROM conversation_responses cr
            WHERE cr.conversation_thread_id = ct.conversation_thread_id
              AND cr.status = 'in_progress'
        )
    )
"""


class DrainTableMissingError(RuntimeError):
    """Raised when ``dalton_backend_drain`` has not been migrated yet (42P01)."""


def _is_undefined_table(exc: BaseException) -> bool:
    return isinstance(exc, UndefinedTable) or getattr(exc, "sqlstate", None) == "42P01"


def _ensure_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso_or_none(dt: Optional[datetime]) -> Optional[str]:
    norm = _ensure_utc(dt)
    return norm.isoformat() if norm is not None else None


def _format_drain_row(
    row: Optional[Dict[str, Any]],
    *,
    target: str,
    ref_now: datetime,
    table_ready: bool = True,
) -> Dict[str, Any]:
    if not row:
        return {
            "target": target,
            "draining": False,
            "raw_draining": False,
            "expired": False,
            "table_ready": table_ready,
            "started_at": None,
            "deadline_at": None,
            "remaining_seconds": None,
            "initiator": None,
            "reason": None,
            "updated_at": None,
        }

    raw_draining = bool(row.get("draining"))
    started_at = _ensure_utc(row.get("started_at"))
    deadline_at = _ensure_utc(row.get("deadline_at"))
    updated_at = _ensure_utc(row.get("updated_at"))
    expired = bool(raw_draining and deadline_at is not None and deadline_at <= ref_now)
    effective_draining = bool(raw_draining and not expired)
    remaining_seconds: Optional[int]
    if effective_draining and deadline_at is not None:
        remaining_seconds = max(0, int((deadline_at - ref_now).total_seconds()))
    elif expired:
        remaining_seconds = 0
    else:
        remaining_seconds = None

    return {
        "target": str(row.get("target") or target),
        "draining": effective_draining,
        "raw_draining": raw_draining,
        "expired": expired,
        "table_ready": table_ready,
        "started_at": _iso_or_none(started_at),
        "deadline_at": _iso_or_none(deadline_at),
        "remaining_seconds": remaining_seconds,
        "initiator": row.get("initiator"),
        "reason": row.get("reason"),
        "updated_at": _iso_or_none(updated_at),
    }


async def start_drain(
    *,
    deadline_minutes: int,
    reason: str = "",
    initiator: str = "",
    target: str = DEFAULT_DRAIN_TARGET,
    now: Optional[datetime] = None,
    conn: Any = None,
) -> Dict[str, Any]:
    """Activate backend drain state in PostgreSQL for ``deadline_minutes``."""
    if isinstance(deadline_minutes, bool) or not isinstance(deadline_minutes, int) or deadline_minutes <= 0:
        raise ValueError("deadline_minutes must be a positive integer")
    clean_target = str(target or DEFAULT_DRAIN_TARGET).strip() or DEFAULT_DRAIN_TARGET
    clean_reason = str(reason or "").strip() or None
    clean_initiator = str(initiator or "").strip() or None

    async with get_db_connection(conn) as active_conn:
        try:
            async with active_conn.cursor(row_factory=dict_row) as cur:
                if now is not None:
                    ref_now = _ensure_utc(now)
                    assert ref_now is not None
                    deadline_at = ref_now + timedelta(minutes=deadline_minutes)
                    await cur.execute(
                        """
                        INSERT INTO dalton_backend_drain (
                            target, draining, started_at, deadline_at,
                            initiator, reason, updated_at
                        )
                        VALUES (%s, TRUE, %s, %s, %s, %s, %s)
                        ON CONFLICT (target) DO UPDATE
                        SET draining = TRUE,
                            started_at = EXCLUDED.started_at,
                            deadline_at = EXCLUDED.deadline_at,
                            initiator = EXCLUDED.initiator,
                            reason = EXCLUDED.reason,
                            updated_at = EXCLUDED.updated_at
                        RETURNING target, draining, started_at, deadline_at,
                                  initiator, reason, updated_at, %s::timestamptz AS db_now
                        """,
                        (
                            clean_target,
                            ref_now,
                            deadline_at,
                            clean_initiator,
                            clean_reason,
                            ref_now,
                            ref_now,
                        ),
                    )
                else:
                    await cur.execute(
                        """
                        INSERT INTO dalton_backend_drain (
                            target, draining, started_at, deadline_at,
                            initiator, reason, updated_at
                        )
                        VALUES (
                            %s,
                            TRUE,
                            NOW(),
                            NOW() + make_interval(mins => %s),
                            %s,
                            %s,
                            NOW()
                        )
                        ON CONFLICT (target) DO UPDATE
                        SET draining = TRUE,
                            started_at = EXCLUDED.started_at,
                            deadline_at = EXCLUDED.deadline_at,
                            initiator = EXCLUDED.initiator,
                            reason = EXCLUDED.reason,
                            updated_at = EXCLUDED.updated_at
                        RETURNING target, draining, started_at, deadline_at,
                                  initiator, reason, updated_at, NOW() AS db_now
                        """,
                        (clean_target, deadline_minutes, clean_initiator, clean_reason),
                    )
                row = await cur.fetchone()
        except Exception as exc:
            if _is_undefined_table(exc):
                raise DrainTableMissingError(
                    "dalton_backend_drain table does not exist (run Dalton migration d066)"
                ) from exc
            raise

    row_dict = dict(row) if row else None
    db_now = _ensure_utc(row_dict.get("db_now")) if row_dict else None
    ref = db_now or _ensure_utc(now) or datetime.now(timezone.utc)
    return _format_drain_row(row_dict, target=clean_target, ref_now=ref)


async def stop_drain(
    *,
    target: str = DEFAULT_DRAIN_TARGET,
    now: Optional[datetime] = None,
    conn: Any = None,
) -> Dict[str, Any]:
    """Clear backend drain state in PostgreSQL."""
    clean_target = str(target or DEFAULT_DRAIN_TARGET).strip() or DEFAULT_DRAIN_TARGET
    async with get_db_connection(conn) as active_conn:
        try:
            async with active_conn.cursor(row_factory=dict_row) as cur:
                if now is not None:
                    ref_now = _ensure_utc(now)
                    assert ref_now is not None
                    await cur.execute(
                        """
                        INSERT INTO dalton_backend_drain (
                            target, draining, started_at, deadline_at,
                            initiator, reason, updated_at
                        )
                        VALUES (%s, FALSE, NULL, NULL, NULL, NULL, %s)
                        ON CONFLICT (target) DO UPDATE
                        SET draining = FALSE,
                            started_at = NULL,
                            deadline_at = NULL,
                            initiator = NULL,
                            reason = NULL,
                            updated_at = EXCLUDED.updated_at
                        RETURNING target, draining, started_at, deadline_at,
                                  initiator, reason, updated_at, %s::timestamptz AS db_now
                        """,
                        (clean_target, ref_now, ref_now),
                    )
                else:
                    await cur.execute(
                        """
                        INSERT INTO dalton_backend_drain (
                            target, draining, started_at, deadline_at,
                            initiator, reason, updated_at
                        )
                        VALUES (%s, FALSE, NULL, NULL, NULL, NULL, NOW())
                        ON CONFLICT (target) DO UPDATE
                        SET draining = FALSE,
                            started_at = NULL,
                            deadline_at = NULL,
                            initiator = NULL,
                            reason = NULL,
                            updated_at = NOW()
                        RETURNING target, draining, started_at, deadline_at,
                                  initiator, reason, updated_at, NOW() AS db_now
                        """,
                        (clean_target,),
                    )
                row = await cur.fetchone()
        except Exception as exc:
            if _is_undefined_table(exc):
                raise DrainTableMissingError(
                    "dalton_backend_drain table does not exist (run Dalton migration d066)"
                ) from exc
            raise

    row_dict = dict(row) if row else None
    db_now = _ensure_utc(row_dict.get("db_now")) if row_dict else None
    ref = db_now or _ensure_utc(now) or datetime.now(timezone.utc)
    return _format_drain_row(row_dict, target=clean_target, ref_now=ref)


async def is_backend_draining(
    *,
    target: str = DEFAULT_DRAIN_TARGET,
    now: Optional[datetime] = None,
    conn: Any = None,
) -> bool:
    """Return True iff an active, non-expired drain is set for ``target``.

    Returns False cleanly if ``dalton_backend_drain`` has not yet been created
    (e.g. during the first rollout before migration d066 runs).
    """
    clean_target = str(target or DEFAULT_DRAIN_TARGET).strip() or DEFAULT_DRAIN_TARGET
    async with get_db_connection(conn) as active_conn:
        try:
            async with active_conn.cursor() as cur:
                if now is not None:
                    ref_now = _ensure_utc(now)
                    await cur.execute(
                        """
                        SELECT 1
                        FROM dalton_backend_drain
                        WHERE target = %s
                          AND draining = TRUE
                          AND (deadline_at IS NULL OR deadline_at > %s)
                        LIMIT 1
                        """,
                        (clean_target, ref_now),
                    )
                else:
                    await cur.execute(
                        """
                        SELECT 1
                        FROM dalton_backend_drain
                        WHERE target = %s
                          AND draining = TRUE
                          AND (deadline_at IS NULL OR deadline_at > NOW())
                        LIMIT 1
                        """,
                        (clean_target,),
                    )
                return await cur.fetchone() is not None
        except Exception as exc:
            if _is_undefined_table(exc):
                return False
            raise


async def clear_expired_drain(
    *,
    target: Optional[str] = None,
    now: Optional[datetime] = None,
    conn: Any = None,
) -> int:
    """Clear expired drain rows (``draining = TRUE AND deadline_at <= now``).

    Active non-expired drain rows are left untouched so restarting one worker
    never prematurely cancels an in-progress drain window. Returns the number
    of rows cleared.
    """
    async with get_db_connection(conn) as active_conn:
        try:
            async with active_conn.cursor() as cur:
                where_parts = [
                    "draining = TRUE",
                    "deadline_at IS NOT NULL",
                ]
                params: List[Any] = []
                if now is not None:
                    where_parts.append("deadline_at <= %s")
                    params.append(_ensure_utc(now))
                else:
                    where_parts.append("deadline_at <= NOW()")
                if target is not None:
                    where_parts.append("target = %s")
                    params.append(str(target).strip() or DEFAULT_DRAIN_TARGET)
                await cur.execute(
                    f"""
                    UPDATE dalton_backend_drain
                    SET draining = FALSE,
                        started_at = NULL,
                        deadline_at = NULL,
                        initiator = NULL,
                        reason = NULL,
                        updated_at = NOW()
                    WHERE {' AND '.join(where_parts)}
                    """,
                    tuple(params),
                )
                return int(cur.rowcount or 0)
        except Exception as exc:
            if _is_undefined_table(exc):
                return 0
            raise


async def get_drain_state(
    *,
    target: str = DEFAULT_DRAIN_TARGET,
    now: Optional[datetime] = None,
    conn: Any = None,
) -> Dict[str, Any]:
    """Read the current drain row for ``target`` without mutating it."""
    clean_target = str(target or DEFAULT_DRAIN_TARGET).strip() or DEFAULT_DRAIN_TARGET
    async with get_db_connection(conn) as active_conn:
        try:
            async with active_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT target, draining, started_at, deadline_at,
                           initiator, reason, updated_at, NOW() AS db_now
                    FROM dalton_backend_drain
                    WHERE target = %s
                    """,
                    (clean_target,),
                )
                row = await cur.fetchone()
        except Exception as exc:
            if _is_undefined_table(exc):
                ref = _ensure_utc(now) or datetime.now(timezone.utc)
                return _format_drain_row(None, target=clean_target, ref_now=ref, table_ready=False)
            raise

    row_dict = dict(row) if row else None
    db_now = _ensure_utc(row_dict.get("db_now")) if row_dict else None
    ref = _ensure_utc(now) or db_now or datetime.now(timezone.utc)
    return _format_drain_row(row_dict, target=clean_target, ref_now=ref, table_ready=True)


async def get_drain_status(
    *,
    target: str = DEFAULT_DRAIN_TARGET,
    now: Optional[datetime] = None,
    include_items: bool = True,
    conn: Any = None,
) -> Dict[str, Any]:
    """Return full drain status JSON: drain flag, workload counts, and in-progress items."""
    clean_target = str(target or DEFAULT_DRAIN_TARGET).strip() or DEFAULT_DRAIN_TARGET
    async with get_db_connection(conn) as active_conn:
        drain_state = await get_drain_state(target=clean_target, now=now, conn=active_conn)

        async with active_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT count(*) AS cnt
                FROM conversation_threads ct
                WHERE {BUSY_THREADS_WHERE_SQL}
                """
            )
            conv_row = await cur.fetchone()
            in_progress_conversations = int((conv_row or {}).get("cnt") or 0)

            await cur.execute(
                """
                SELECT count(*) AS cnt
                FROM subagent_runs
                WHERE status = 'in_progress'
                """
            )
            sub_row = await cur.fetchone()
            in_progress_subagents = int((sub_row or {}).get("cnt") or 0)

            if now is not None:
                await cur.execute(
                    """
                    SELECT count(*) AS cnt
                    FROM automations
                    WHERE status = 'active'
                      AND deleted_at IS NULL
                      AND trigger_type <> 'price'
                      AND next_run_at IS NOT NULL
                      AND next_run_at <= %s
                    """,
                    (_ensure_utc(now),),
                )
            else:
                await cur.execute(
                    """
                    SELECT count(*) AS cnt
                    FROM automations
                    WHERE status = 'active'
                      AND deleted_at IS NULL
                      AND trigger_type <> 'price'
                      AND next_run_at IS NOT NULL
                      AND next_run_at <= NOW()
                    """
                )
            due_row = await cur.fetchone()
            due_automations = int((due_row or {}).get("cnt") or 0)

            await cur.execute(
                """
                SELECT
                    count(*) FILTER (WHERE status IN ('pending', 'waiting')) AS pending_cnt,
                    count(*) FILTER (WHERE status = 'running') AS running_cnt
                FROM automation_executions
                WHERE status IN ('pending', 'waiting', 'running')
                """
            )
            exec_row = await cur.fetchone()
            pending_automation_executions = int((exec_row or {}).get("pending_cnt") or 0)
            running_automations = int((exec_row or {}).get("running_cnt") or 0)
            pending_automations = due_automations + pending_automation_executions

            in_progress_items: List[Dict[str, Any]] = []
            if include_items and (
                in_progress_conversations > 0
                or in_progress_subagents > 0
                or running_automations > 0
            ):
                if in_progress_conversations > 0:
                    await cur.execute(
                        f"""
                        SELECT
                            ct.conversation_thread_id::text AS id,
                            ct.conversation_thread_id::text AS thread_id,
                            COALESCE(
                                NULLIF(u.name, ''),
                                NULLIF(u.email, ''),
                                COALESCE(ct.user_id, w.user_id),
                                'unknown'
                            ) AS user_display,
                            COALESCE(NULLIF(ct.title, ''), '(untitled)') AS title,
                            COALESCE(
                                (
                                    SELECT MAX(cr.created_at)
                                    FROM conversation_responses cr
                                    WHERE cr.conversation_thread_id = ct.conversation_thread_id
                                      AND cr.status = 'in_progress'
                                ),
                                ct.updated_at,
                                ct.created_at
                            ) AS started_at
                        FROM conversation_threads ct
                        LEFT JOIN workspaces w ON w.workspace_id = ct.workspace_id
                        LEFT JOIN users u ON u.user_id = COALESCE(ct.user_id, w.user_id)
                        WHERE {BUSY_THREADS_WHERE_SQL}
                        ORDER BY started_at ASC NULLS LAST
                        """
                    )
                    for r in await cur.fetchall():
                        in_progress_items.append(
                            {
                                "kind": "conversation",
                                "id": str(r["id"]),
                                "thread_id": str(r["thread_id"]),
                                "user": str(r["user_display"] or "unknown"),
                                "title": str(r["title"] or "(untitled)"),
                                "started_at": _iso_or_none(r.get("started_at")),
                            }
                        )

                if in_progress_subagents > 0:
                    await cur.execute(
                        """
                        SELECT
                            sr.task_run_id::text AS id,
                            sr.thread_id::text AS thread_id,
                            sr.task_id AS task_id,
                            COALESCE(
                                NULLIF(u.name, ''),
                                NULLIF(u.email, ''),
                                COALESCE(ct.user_id, w.user_id),
                                'unknown'
                            ) AS user_display,
                            COALESCE(
                                NULLIF(st.description, ''),
                                NULLIF(ct.title, ''),
                                sr.task_id
                            ) AS title,
                            sr.started_at AS started_at
                        FROM subagent_runs sr
                        LEFT JOIN subagent_tasks st
                          ON st.thread_id = sr.thread_id AND st.task_id = sr.task_id
                        LEFT JOIN conversation_threads ct
                          ON ct.conversation_thread_id = sr.thread_id
                        LEFT JOIN workspaces w ON w.workspace_id = ct.workspace_id
                        LEFT JOIN users u ON u.user_id = COALESCE(ct.user_id, w.user_id)
                        WHERE sr.status = 'in_progress'
                        ORDER BY sr.started_at ASC NULLS LAST
                        """
                    )
                    for r in await cur.fetchall():
                        in_progress_items.append(
                            {
                                "kind": "subagent",
                                "id": str(r["id"]),
                                "thread_id": str(r["thread_id"]),
                                "task_id": str(r["task_id"]),
                                "user": str(r["user_display"] or "unknown"),
                                "title": str(r["title"] or "(untitled)"),
                                "started_at": _iso_or_none(r.get("started_at")),
                            }
                        )

                if running_automations > 0:
                    await cur.execute(
                        """
                        SELECT
                            ae.automation_execution_id::text AS id,
                            ae.automation_id::text AS automation_id,
                            ae.conversation_thread_id::text AS thread_id,
                            COALESCE(
                                NULLIF(u.name, ''),
                                NULLIF(u.email, ''),
                                a.user_id,
                                'unknown'
                            ) AS user_display,
                            COALESCE(NULLIF(a.name, ''), ae.automation_id::text) AS title,
                            COALESCE(ae.started_at, ae.created_at) AS started_at
                        FROM automation_executions ae
                        JOIN automations a ON a.automation_id = ae.automation_id
                        LEFT JOIN users u ON u.user_id = a.user_id
                        WHERE ae.status = 'running'
                        ORDER BY COALESCE(ae.started_at, ae.created_at) ASC NULLS LAST
                        """
                    )
                    for r in await cur.fetchall():
                        in_progress_items.append(
                            {
                                "kind": "automation",
                                "id": str(r["id"]),
                                "automation_id": str(r["automation_id"]),
                                "thread_id": str(r["thread_id"]) if r.get("thread_id") else None,
                                "user": str(r["user_display"] or "unknown"),
                                "title": str(r["title"] or "(untitled)"),
                                "started_at": _iso_or_none(r.get("started_at")),
                            }
                        )

    idle = (
        in_progress_conversations == 0
        and in_progress_subagents == 0
        and running_automations == 0
    )
    return {
        **drain_state,
        "in_progress_conversations": in_progress_conversations,
        "in_progress_subagents": in_progress_subagents,
        "pending_automations": pending_automations,
        "due_automations": due_automations,
        "pending_automation_executions": pending_automation_executions,
        "running_automations": running_automations,
        "idle": idle,
        "in_progress_items": in_progress_items,
    }
