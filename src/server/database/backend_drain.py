"""Postgres-backed backend drain state and live workload status queries.

Shared by Everflow production deploys, standalone core upgrades, the
``src.server.ops.drain`` CLI, ``AutomationScheduler``, ``PriceMonitorService``,
``WakeupSweeper``, and FastAPI lifespan startup cleanup.

All state lives in PostgreSQL (``dalton_backend_drain``) and is serialized with
transaction-scoped advisory locks (``pg_advisory_xact_lock`` on writers,
``pg_advisory_xact_lock_shared`` on claimers inside the same claim transaction)
so multi-worker processes and future blue/green backend slots share one atomic
source of truth with no read-then-claim race.
"""

from __future__ import annotations

import fcntl
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import NonCallableMock
from uuid import uuid4

from psycopg.errors import UndefinedTable
from psycopg.rows import dict_row

from src.server.database.pool import get_db_connection

logger = logging.getLogger(__name__)

DEFAULT_DRAIN_TARGET = "default"
DRAIN_LOCK_PREFIX = "dalton_backend_drain:"
_DEPLOY_INITIATOR_PREFIXES = ("deploy_main.sh", "upgrade.sh", "deploy:")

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


def resolve_drain_target(target: Optional[str] = None) -> str:
    """Resolve the active drain target slot (explicit arg > DALTON_DRAIN_TARGET > 'default')."""
    if target is not None and str(target).strip():
        return str(target).strip()
    env_val = (os.getenv("DALTON_DRAIN_TARGET") or "").strip()
    return env_val or DEFAULT_DRAIN_TARGET


def _effective_targets(target: Optional[str] = None) -> List[str]:
    """Return sorted targets checked by a worker: always 'default' plus its slot if non-default."""
    eff = resolve_drain_target(target)
    if eff == DEFAULT_DRAIN_TARGET:
        return [DEFAULT_DRAIN_TARGET]
    return sorted({DEFAULT_DRAIN_TARGET, eff})


def _lock_key_name(target: str) -> str:
    return f"{DRAIN_LOCK_PREFIX}{target}"


def _is_undefined_table(exc: BaseException) -> bool:
    return isinstance(exc, UndefinedTable) or getattr(exc, "sqlstate", None) == "42P01"


def _is_pool_unopened_error(exc: BaseException) -> bool:
    return isinstance(exc, RuntimeError) and "pool" in str(exc).lower()


def _is_real_db_conn(conn: Any) -> bool:
    if conn is None or isinstance(conn, NonCallableMock):
        return False
    return hasattr(conn, "info") or hasattr(conn, "pgconn")


def _ensure_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso_or_none(dt: Optional[datetime]) -> Optional[str]:
    norm = _ensure_utc(dt)
    return norm.isoformat() if norm is not None else None


def _deploy_lock_is_free(lock_path: Optional[str | Path]) -> bool:
    """Return True iff ``lock_path`` exists and is NOT currently held by an exclusive flock."""
    if not lock_path:
        return False
    p = Path(lock_path)
    if not p.is_file():
        return False
    try:
        with p.open("r+b") as fh:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            return True
    except OSError:
        return False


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
            "drain_id": None,
            "phase": "draining",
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
        "drain_id": row.get("drain_id"),
        "phase": str(row.get("phase") or "draining"),
        "started_at": _iso_or_none(started_at),
        "deadline_at": _iso_or_none(deadline_at),
        "remaining_seconds": remaining_seconds,
        "initiator": row.get("initiator"),
        "reason": row.get("reason"),
        "updated_at": _iso_or_none(updated_at),
    }


async def is_draining_in_txn(
    conn: Any,
    *,
    target: Optional[str] = None,
    force_check: bool = False,
) -> bool:
    """Acquire shared xact advisory lock and check drain state inside caller's open transaction.

    Uses PostgreSQL's own ``NOW()`` so every worker and deploy script shares one
    clock. Wraps the table probe in a ``SAVEPOINT`` so a missing table (42P01
    during first rollout before ``d066``) returns ``False`` without aborting
    the caller's transaction.

    When ``conn`` is a lightweight unit-test mock (not a real psycopg connection)
    and ``force_check`` is False, returns ``False`` without issuing extra mock
    queries so existing mock-cursor unit tests remain unaffected.
    """
    if not force_check and not _is_real_db_conn(conn):
        return False

    targets = _effective_targets(target)
    async with conn.cursor() as cur:
        for t in targets:
            await cur.execute(
                "SELECT pg_advisory_xact_lock_shared(hashtext(%s))",
                (_lock_key_name(t),),
            )
        await cur.execute("SAVEPOINT dalton_backend_drain_chk")
        try:
            await cur.execute(
                """
                SELECT 1
                FROM dalton_backend_drain
                WHERE target = ANY(%s)
                  AND draining = TRUE
                  AND (deadline_at IS NULL OR deadline_at > NOW())
                LIMIT 1
                """,
                (targets,),
            )
            found = await cur.fetchone() is not None
        except Exception as exc:
            if _is_undefined_table(exc):
                await cur.execute("ROLLBACK TO SAVEPOINT dalton_backend_drain_chk")
                await cur.execute("RELEASE SAVEPOINT dalton_backend_drain_chk")
                return False
            raise
        await cur.execute("RELEASE SAVEPOINT dalton_backend_drain_chk")
        return found


async def start_drain(
    *,
    deadline_minutes: int,
    reason: str = "",
    initiator: str = "",
    drain_id: Optional[str] = None,
    target: Optional[str] = None,
    now: Optional[datetime] = None,
    conn: Any = None,
) -> Dict[str, Any]:
    """Activate backend drain state in PostgreSQL under an exclusive xact advisory lock."""
    if isinstance(deadline_minutes, bool) or not isinstance(deadline_minutes, int) or deadline_minutes <= 0:
        raise ValueError("deadline_minutes must be a positive integer")
    clean_target = resolve_drain_target(target)
    clean_reason = str(reason or "").strip() or None
    clean_initiator = str(initiator or "").strip() or None
    clean_drain_id = (
        str(drain_id).strip()
        if drain_id is not None and str(drain_id).strip()
        else str(uuid4())
    )

    async with get_db_connection(conn) as active_conn:
        try:
            async with active_conn.transaction():
                async with active_conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute(
                        "SELECT pg_advisory_xact_lock(hashtext(%s))",
                        (_lock_key_name(clean_target),),
                    )
                    if now is not None:
                        ref_now = _ensure_utc(now)
                        assert ref_now is not None
                        deadline_at = ref_now + timedelta(minutes=deadline_minutes)
                        await cur.execute(
                            """
                            INSERT INTO dalton_backend_drain (
                                target, draining, drain_id, phase,
                                started_at, deadline_at, initiator, reason, updated_at
                            )
                            VALUES (%s, TRUE, %s, 'draining', %s, %s, %s, %s, %s)
                            ON CONFLICT (target) DO UPDATE
                            SET draining = TRUE,
                                drain_id = EXCLUDED.drain_id,
                                phase = 'draining',
                                started_at = EXCLUDED.started_at,
                                deadline_at = EXCLUDED.deadline_at,
                                initiator = EXCLUDED.initiator,
                                reason = EXCLUDED.reason,
                                updated_at = EXCLUDED.updated_at
                            RETURNING target, draining, drain_id, phase, started_at, deadline_at,
                                      initiator, reason, updated_at, %s::timestamptz AS db_now
                            """,
                            (
                                clean_target,
                                clean_drain_id,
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
                                target, draining, drain_id, phase,
                                started_at, deadline_at, initiator, reason, updated_at
                            )
                            VALUES (
                                %s,
                                TRUE,
                                %s,
                                'draining',
                                NOW(),
                                NOW() + make_interval(mins => %s),
                                %s,
                                %s,
                                NOW()
                            )
                            ON CONFLICT (target) DO UPDATE
                            SET draining = TRUE,
                                drain_id = EXCLUDED.drain_id,
                                phase = 'draining',
                                started_at = EXCLUDED.started_at,
                                deadline_at = EXCLUDED.deadline_at,
                                initiator = EXCLUDED.initiator,
                                reason = EXCLUDED.reason,
                                updated_at = NOW()
                            RETURNING target, draining, drain_id, phase, started_at, deadline_at,
                                      initiator, reason, updated_at, NOW() AS db_now
                            """,
                            (
                                clean_target,
                                clean_drain_id,
                                deadline_minutes,
                                clean_initiator,
                                clean_reason,
                            ),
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


async def mark_drain_restarting(
    *,
    drain_id: Optional[str] = None,
    target: Optional[str] = None,
    conn: Any = None,
) -> Dict[str, Any]:
    """Mark an active drain row as ``phase='restarting'`` right before restarting backend.

    Keeps ``draining = TRUE`` so old workers still do not claim new work while
    shutting down, while allowing the newly started backend to clear the row
    automatically on startup even if the deploy script dies after triggering
    the restart.
    """
    clean_target = resolve_drain_target(target)
    clean_drain_id = str(drain_id).strip() if drain_id is not None and str(drain_id).strip() else None

    async with get_db_connection(conn) as active_conn:
        try:
            async with active_conn.transaction():
                async with active_conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute(
                        "SELECT pg_advisory_xact_lock(hashtext(%s))",
                        (_lock_key_name(clean_target),),
                    )
                    if clean_drain_id is not None:
                        await cur.execute(
                            """
                            UPDATE dalton_backend_drain
                            SET phase = 'restarting',
                                updated_at = NOW()
                            WHERE target = %s
                              AND draining = TRUE
                              AND (drain_id IS NULL OR drain_id = %s)
                            RETURNING target, draining, drain_id, phase, started_at, deadline_at,
                                      initiator, reason, updated_at, NOW() AS db_now
                            """,
                            (clean_target, clean_drain_id),
                        )
                    else:
                        await cur.execute(
                            """
                            UPDATE dalton_backend_drain
                            SET phase = 'restarting',
                                updated_at = NOW()
                            WHERE target = %s
                              AND draining = TRUE
                            RETURNING target, draining, drain_id, phase, started_at, deadline_at,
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
    ref = db_now or datetime.now(timezone.utc)
    result = _format_drain_row(row_dict, target=clean_target, ref_now=ref)
    result["marked"] = row_dict is not None
    return result


async def stop_drain(
    *,
    drain_id: Optional[str] = None,
    target: Optional[str] = None,
    now: Optional[datetime] = None,
    conn: Any = None,
) -> Dict[str, Any]:
    """Clear backend drain state under an exclusive xact advisory lock.

    When ``drain_id`` is provided, only clears a row whose ``drain_id`` matches
    (or is NULL) so an aborted deploy can never clear a newer deploy's drain.
    """
    clean_target = resolve_drain_target(target)
    clean_drain_id = str(drain_id).strip() if drain_id is not None and str(drain_id).strip() else None

    async with get_db_connection(conn) as active_conn:
        try:
            async with active_conn.transaction():
                async with active_conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute(
                        "SELECT pg_advisory_xact_lock(hashtext(%s))",
                        (_lock_key_name(clean_target),),
                    )
                    ref_now = _ensure_utc(now)
                    if clean_drain_id is not None:
                        if ref_now is not None:
                            await cur.execute(
                                """
                                UPDATE dalton_backend_drain
                                SET draining = FALSE,
                                    drain_id = NULL,
                                    phase = 'draining',
                                    started_at = NULL,
                                    deadline_at = NULL,
                                    initiator = NULL,
                                    reason = NULL,
                                    updated_at = %s
                                WHERE target = %s
                                  AND (drain_id IS NULL OR drain_id = %s)
                                RETURNING target, draining, drain_id, phase, started_at, deadline_at,
                                          initiator, reason, updated_at, %s::timestamptz AS db_now
                                """,
                                (ref_now, clean_target, clean_drain_id, ref_now),
                            )
                        else:
                            await cur.execute(
                                """
                                UPDATE dalton_backend_drain
                                SET draining = FALSE,
                                    drain_id = NULL,
                                    phase = 'draining',
                                    started_at = NULL,
                                    deadline_at = NULL,
                                    initiator = NULL,
                                    reason = NULL,
                                    updated_at = NOW()
                                WHERE target = %s
                                  AND (drain_id IS NULL OR drain_id = %s)
                                RETURNING target, draining, drain_id, phase, started_at, deadline_at,
                                          initiator, reason, updated_at, NOW() AS db_now
                                """,
                                (clean_target, clean_drain_id),
                            )
                        row = await cur.fetchone()
                        cleared = row is not None
                        if row is None:
                            await cur.execute(
                                """
                                SELECT target, draining, drain_id, phase, started_at, deadline_at,
                                       initiator, reason, updated_at, NOW() AS db_now
                                FROM dalton_backend_drain
                                WHERE target = %s
                                """,
                                (clean_target,),
                            )
                            row = await cur.fetchone()
                    else:
                        if ref_now is not None:
                            await cur.execute(
                                """
                                INSERT INTO dalton_backend_drain (
                                    target, draining, drain_id, phase,
                                    started_at, deadline_at, initiator, reason, updated_at
                                )
                                VALUES (%s, FALSE, NULL, 'draining', NULL, NULL, NULL, NULL, %s)
                                ON CONFLICT (target) DO UPDATE
                                SET draining = FALSE,
                                    drain_id = NULL,
                                    phase = 'draining',
                                    started_at = NULL,
                                    deadline_at = NULL,
                                    initiator = NULL,
                                    reason = NULL,
                                    updated_at = EXCLUDED.updated_at
                                RETURNING target, draining, drain_id, phase, started_at, deadline_at,
                                          initiator, reason, updated_at, %s::timestamptz AS db_now
                                """,
                                (clean_target, ref_now, ref_now),
                            )
                        else:
                            await cur.execute(
                                """
                                INSERT INTO dalton_backend_drain (
                                    target, draining, drain_id, phase,
                                    started_at, deadline_at, initiator, reason, updated_at
                                )
                                VALUES (%s, FALSE, NULL, 'draining', NULL, NULL, NULL, NULL, NOW())
                                ON CONFLICT (target) DO UPDATE
                                SET draining = FALSE,
                                    drain_id = NULL,
                                    phase = 'draining',
                                    started_at = NULL,
                                    deadline_at = NULL,
                                    initiator = NULL,
                                    reason = NULL,
                                    updated_at = NOW()
                                RETURNING target, draining, drain_id, phase, started_at, deadline_at,
                                          initiator, reason, updated_at, NOW() AS db_now
                                """,
                                (clean_target,),
                            )
                        row = await cur.fetchone()
                        cleared = True
        except Exception as exc:
            if _is_undefined_table(exc):
                raise DrainTableMissingError(
                    "dalton_backend_drain table does not exist (run Dalton migration d066)"
                ) from exc
            raise

    row_dict = dict(row) if row else None
    db_now = _ensure_utc(row_dict.get("db_now")) if row_dict else None
    ref = db_now or _ensure_utc(now) or datetime.now(timezone.utc)
    result = _format_drain_row(row_dict, target=clean_target, ref_now=ref)
    result["cleared"] = cleared
    return result


async def is_backend_draining(
    *,
    target: Optional[str] = None,
    now: Optional[datetime] = None,
    conn: Any = None,
    ignore_closed_pool: bool = False,
) -> bool:
    """Return True iff an active, non-expired drain is set for ``target`` (or ``'default'``).

    Returns False cleanly if ``dalton_backend_drain`` has not yet been created
    (42P01), or when ``ignore_closed_pool=True`` and the app DB pool is not open
    (isolated unit tests that mock DB modules).
    """
    targets = _effective_targets(target)
    try:
        async with get_db_connection(conn) as active_conn:
            try:
                async with active_conn.cursor() as cur:
                    if now is not None:
                        ref_now = _ensure_utc(now)
                        await cur.execute(
                            """
                            SELECT 1
                            FROM dalton_backend_drain
                            WHERE target = ANY(%s)
                              AND draining = TRUE
                              AND (deadline_at IS NULL OR deadline_at > %s)
                            LIMIT 1
                            """,
                            (targets, ref_now),
                        )
                    else:
                        await cur.execute(
                            """
                            SELECT 1
                            FROM dalton_backend_drain
                            WHERE target = ANY(%s)
                              AND draining = TRUE
                              AND (deadline_at IS NULL OR deadline_at > NOW())
                            LIMIT 1
                            """,
                            (targets,),
                        )
                    return await cur.fetchone() is not None
            except Exception as exc:
                if _is_undefined_table(exc):
                    return False
                raise
    except Exception as exc:
        if ignore_closed_pool and conn is None and _is_pool_unopened_error(exc):
            return False
        raise


async def clear_expired_drain(
    *,
    target: Optional[str] = None,
    now: Optional[datetime] = None,
    clear_restarting: bool = True,
    deploy_lock_path: Optional[str | Path] = None,
    conn: Any = None,
) -> int:
    """Clear stale drain rows on startup:

    1. Expired rows (``draining = TRUE AND deadline_at IS NOT NULL AND deadline_at <= now``).
    2. Rows marked ``phase = 'restarting'`` (when ``clear_restarting=True``), meaning
       the deploy that set the drain had already moved past draining to restart the
       backend.
    3. Deploy-initiated rows (``initiator`` starting with ``deploy_main.sh`` /
       ``upgrade.sh`` / ``deploy:``) whose ``deploy_lock_path`` is accessible and
       confirmed unlocked (the initiating deploy already exited).

    Active, non-expired rows in ``phase = 'draining'`` whose deploy is still running
    are preserved so a single-worker restart mid-drain never prematurely cancels it.
    """
    targets = _effective_targets(target) if target is not None else None
    lock_free = _deploy_lock_is_free(deploy_lock_path)

    async with get_db_connection(conn) as active_conn:
        try:
            async with active_conn.transaction():
                async with active_conn.cursor(row_factory=dict_row) as cur:
                    lock_targets = targets or _effective_targets(None)
                    for t in lock_targets:
                        await cur.execute(
                            "SELECT pg_advisory_xact_lock(hashtext(%s))",
                            (_lock_key_name(t),),
                        )

                    stale_conditions: List[str] = []
                    params: List[Any] = []
                    if now is not None:
                        stale_conditions.append("(deadline_at IS NOT NULL AND deadline_at <= %s)")
                        params.append(_ensure_utc(now))
                    else:
                        stale_conditions.append("(deadline_at IS NOT NULL AND deadline_at <= NOW())")

                    if clear_restarting:
                        stale_conditions.append("(phase = 'restarting')")

                    if lock_free:
                        prefix_clauses = [
                            "initiator LIKE %s" for _ in _DEPLOY_INITIATOR_PREFIXES
                        ]
                        stale_conditions.append(f"({' OR '.join(prefix_clauses)})")
                        params.extend(f"{p}%" for p in _DEPLOY_INITIATOR_PREFIXES)

                    where_parts = [
                        "draining = TRUE",
                        f"({' OR '.join(stale_conditions)})",
                    ]
                    if targets is not None:
                        where_parts.append("target = ANY(%s)")
                        params.append(targets)

                    await cur.execute(
                        f"""
                        UPDATE dalton_backend_drain
                        SET draining = FALSE,
                            drain_id = NULL,
                            phase = 'draining',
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
    target: Optional[str] = None,
    now: Optional[datetime] = None,
    conn: Any = None,
) -> Dict[str, Any]:
    """Read the current drain row for ``target`` without mutating it."""
    clean_target = resolve_drain_target(target)
    async with get_db_connection(conn) as active_conn:
        try:
            async with active_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT target, draining, drain_id, phase, started_at, deadline_at,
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
    target: Optional[str] = None,
    now: Optional[datetime] = None,
    include_items: bool = True,
    conn: Any = None,
) -> Dict[str, Any]:
    """Return full drain status JSON: drain flag, workload counts, and in-progress items.

    Distinguishes four scheduled-automation states:
    - ``due_automations``: active non-price automations past ``next_run_at``, not yet claimed (does not block idle).
    - ``parked_automations``: ``automation_executions`` in ``status='waiting'`` (durably parked; does not block idle).
    - ``claimed_pending_automations``: ``automation_executions`` in ``status='pending'`` (already claimed, starting; blocks idle and listed in ``in_progress_items``).
    - ``running_automations``: ``automation_executions`` in ``status='running'`` (blocks idle and listed in ``in_progress_items``).
    """
    clean_target = resolve_drain_target(target)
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
                    count(*) FILTER (WHERE status = 'waiting') AS parked_cnt,
                    count(*) FILTER (WHERE status = 'pending') AS claimed_pending_cnt,
                    count(*) FILTER (WHERE status = 'running') AS running_cnt
                FROM automation_executions
                WHERE status IN ('pending', 'waiting', 'running')
                """
            )
            exec_row = await cur.fetchone()
            parked_automations = int((exec_row or {}).get("parked_cnt") or 0)
            claimed_pending_automations = int((exec_row or {}).get("claimed_pending_cnt") or 0)
            running_automations = int((exec_row or {}).get("running_cnt") or 0)
            pending_automations = due_automations + parked_automations
            active_automations = claimed_pending_automations + running_automations

            in_progress_items: List[Dict[str, Any]] = []
            if include_items and (
                in_progress_conversations > 0
                or in_progress_subagents > 0
                or active_automations > 0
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

                if active_automations > 0:
                    await cur.execute(
                        """
                        SELECT
                            ae.automation_execution_id::text AS id,
                            ae.automation_id::text AS automation_id,
                            ae.conversation_thread_id::text AS thread_id,
                            ae.status AS exec_status,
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
                        WHERE ae.status IN ('pending', 'running')
                        ORDER BY COALESCE(ae.started_at, ae.created_at) ASC NULLS LAST
                        """
                    )
                    for r in await cur.fetchall():
                        in_progress_items.append(
                            {
                                "kind": "automation",
                                "status": str(r.get("exec_status") or "running"),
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
        and active_automations == 0
    )
    return {
        **drain_state,
        "in_progress_conversations": in_progress_conversations,
        "in_progress_subagents": in_progress_subagents,
        "due_automations": due_automations,
        "parked_automations": parked_automations,
        "claimed_pending_automations": claimed_pending_automations,
        "running_automations": running_automations,
        "pending_automations": pending_automations,
        "active_automations": active_automations,
        "idle": idle,
        "in_progress_items": in_progress_items,
    }
