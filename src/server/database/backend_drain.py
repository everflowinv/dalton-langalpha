"""Postgres-backed backend drain state, deferred trigger replay, and live workload status queries.

Shared by Everflow production deploys, standalone core upgrades, the
``src.server.ops.drain`` CLI, ``AutomationScheduler``, ``PriceMonitorService``,
``WakeupSweeper``, ``HookOutboxDrainer``, and FastAPI lifespan startup cleanup.

All state lives in PostgreSQL (``dalton_backend_drain``) and is serialized with
transaction-scoped advisory locks (``pg_advisory_xact_lock`` on writers,
``pg_advisory_xact_lock_shared`` on claimers inside the same claim transaction)
so multi-worker processes and future blue/green backend slots share one atomic
source of truth with no read-then-claim race.

Wait deadline vs drain lease expiry:
- ``deadline_at`` is the graceful wait budget for deploy scripts (when ``expired``
  becomes True so the deploy proceeds to restart).
- ``lease_expires_at`` (default ``deadline_at + 30 minutes``) is the safety cap
  keeping new automatic claims blocked across the restart handoff window until
  the deploy explicitly stops drain or the restarted backend clears
  ``phase = 'restarting'``.
- Optional ``heartbeat_at`` + ``heartbeat_ttl_seconds`` (set by automated deploy
  scripts and refreshed on each status poll) allow PostgreSQL-native detection
  of orphaned ``phase = 'draining'`` rows without relying on host filesystem
  locks across container boundaries.
"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncIterator, Dict, List, Optional
from unittest.mock import NonCallableMock
from uuid import uuid4

from psycopg.errors import UndefinedTable
from psycopg.rows import dict_row

from src.server.database import pool as db_pool

logger = logging.getLogger(__name__)

DEFAULT_DRAIN_TARGET = "default"
DEFAULT_LEASE_GRACE_MINUTES = 30
DEFAULT_DEFERRED_TRIGGER_TTL_MINUTES = 120
DRAIN_LOCK_PREFIX = "dalton_backend_drain:"
DRAIN_OUTBOX_HOOK_TYPES = ("wakeup", "market_target")

_DRAIN_ROW_COLUMNS = (
    "target, draining, drain_id, phase, started_at, deadline_at, "
    "lease_expires_at, heartbeat_at, heartbeat_ttl_seconds, "
    "initiator, reason, updated_at"
)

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


def _active_drain_predicate_sql(ref_expr: str) -> str:
    """SQL predicate for an actively enforced drain row at clock expression ``ref_expr``."""
    return (
        "draining = TRUE "
        f"AND (COALESCE(lease_expires_at, deadline_at) IS NULL OR COALESCE(lease_expires_at, deadline_at) > {ref_expr}) "
        "AND NOT ("
        "phase = 'draining' "
        "AND heartbeat_ttl_seconds IS NOT NULL "
        "AND heartbeat_at IS NOT NULL "
        f"AND heartbeat_at + make_interval(secs => heartbeat_ttl_seconds) <= {ref_expr}"
        ")"
    )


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


@asynccontextmanager
async def _borrow_conn(conn: Any = None) -> AsyncIterator[Any]:
    """Yield caller-supplied ``conn`` or borrow one from the pool with 0 args."""
    if conn is not None:
        yield conn
        return
    async with db_pool.get_db_connection() as pooled_conn:
        yield pooled_conn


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
            "lease_expired": False,
            "heartbeat_stale": False,
            "table_ready": table_ready,
            "drain_id": None,
            "phase": "draining",
            "started_at": None,
            "deadline_at": None,
            "lease_expires_at": None,
            "heartbeat_at": None,
            "heartbeat_ttl_seconds": None,
            "remaining_seconds": None,
            "initiator": None,
            "reason": None,
            "updated_at": None,
        }

    raw_draining = bool(row.get("draining"))
    phase = str(row.get("phase") or "draining")
    started_at = _ensure_utc(row.get("started_at"))
    deadline_at = _ensure_utc(row.get("deadline_at"))
    lease_expires_at = _ensure_utc(row.get("lease_expires_at"))
    heartbeat_at = _ensure_utc(row.get("heartbeat_at"))
    hb_ttl_raw = row.get("heartbeat_ttl_seconds")
    heartbeat_ttl_seconds = (
        int(hb_ttl_raw)
        if isinstance(hb_ttl_raw, int) and not isinstance(hb_ttl_raw, bool) and hb_ttl_raw > 0
        else None
    )
    updated_at = _ensure_utc(row.get("updated_at"))

    effective_lease = lease_expires_at or deadline_at
    lease_expired = bool(raw_draining and effective_lease is not None and effective_lease <= ref_now)
    heartbeat_stale = bool(
        raw_draining
        and phase == "draining"
        and heartbeat_ttl_seconds is not None
        and heartbeat_at is not None
        and (heartbeat_at + timedelta(seconds=heartbeat_ttl_seconds)) <= ref_now
    )
    wait_expired = bool(raw_draining and deadline_at is not None and deadline_at <= ref_now)
    # ``draining`` reflects whether claims are currently blocked in Postgres (held across
    # the restart handoff window until lease_expires_at, stop, or startup cleanup).
    effective_draining = bool(raw_draining and not lease_expired and not heartbeat_stale)
    # ``expired`` reflects whether the graceful wait deadline has elapsed (deploy proceeds to restart).
    expired = bool(wait_expired or lease_expired or heartbeat_stale)

    remaining_seconds: Optional[int]
    if raw_draining and not expired and deadline_at is not None:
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
        "lease_expired": lease_expired,
        "heartbeat_stale": heartbeat_stale,
        "table_ready": table_ready,
        "drain_id": row.get("drain_id"),
        "phase": phase,
        "started_at": _iso_or_none(started_at),
        "deadline_at": _iso_or_none(deadline_at),
        "lease_expires_at": _iso_or_none(lease_expires_at),
        "heartbeat_at": _iso_or_none(heartbeat_at),
        "heartbeat_ttl_seconds": heartbeat_ttl_seconds,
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
    clock. Keeps claims blocked across the restart handoff window until
    ``lease_expires_at`` (safety cap), explicit stop, startup cleanup of
    ``phase = 'restarting'``, or stale deploy heartbeat. Wraps the table probe
    in a ``SAVEPOINT`` so a missing table (42P01 during first rollout before
    ``d066``) returns ``False`` without aborting the caller's transaction.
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
                f"""
                SELECT 1
                FROM dalton_backend_drain
                WHERE target = ANY(%s)
                  AND {_active_drain_predicate_sql("NOW()")}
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
    lease_grace_minutes: int = DEFAULT_LEASE_GRACE_MINUTES,
    heartbeat_ttl_seconds: Optional[int] = None,
    reason: str = "",
    initiator: str = "",
    drain_id: Optional[str] = None,
    target: Optional[str] = None,
    now: Optional[datetime] = None,
    conn: Any = None,
) -> Dict[str, Any]:
    """Activate backend drain state in PostgreSQL under an exclusive xact advisory lock.

    ``deadline_minutes`` controls the graceful wait budget (``deadline_at``).
    ``lease_grace_minutes`` extends ``lease_expires_at`` past ``deadline_at`` so
    old workers remain blocked during the restart handoff window until explicit
    stop or restarted-backend cleanup.
    """
    if isinstance(deadline_minutes, bool) or not isinstance(deadline_minutes, int) or deadline_minutes <= 0:
        raise ValueError("deadline_minutes must be a positive integer")
    if isinstance(lease_grace_minutes, bool) or not isinstance(lease_grace_minutes, int) or lease_grace_minutes < 0:
        raise ValueError("lease_grace_minutes must be a non-negative integer")
    if heartbeat_ttl_seconds is not None and (
        isinstance(heartbeat_ttl_seconds, bool)
        or not isinstance(heartbeat_ttl_seconds, int)
        or heartbeat_ttl_seconds <= 0
    ):
        raise ValueError("heartbeat_ttl_seconds must be a positive integer")

    clean_target = resolve_drain_target(target)
    clean_reason = str(reason or "").strip() or None
    clean_initiator = str(initiator or "").strip() or None
    clean_drain_id = (
        str(drain_id).strip()
        if drain_id is not None and str(drain_id).strip()
        else str(uuid4())
    )
    total_lease_minutes = deadline_minutes + lease_grace_minutes

    async with _borrow_conn(conn) as active_conn:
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
                        lease_expires_at = ref_now + timedelta(minutes=total_lease_minutes)
                        await cur.execute(
                            f"""
                            INSERT INTO dalton_backend_drain (
                                target, draining, drain_id, phase,
                                started_at, deadline_at, lease_expires_at,
                                heartbeat_at, heartbeat_ttl_seconds,
                                initiator, reason, updated_at
                            )
                            VALUES (%s, TRUE, %s, 'draining', %s, %s, %s, %s, %s, %s, %s, %s)
                            ON CONFLICT (target) DO UPDATE
                            SET draining = TRUE,
                                drain_id = EXCLUDED.drain_id,
                                phase = 'draining',
                                started_at = EXCLUDED.started_at,
                                deadline_at = EXCLUDED.deadline_at,
                                lease_expires_at = EXCLUDED.lease_expires_at,
                                heartbeat_at = EXCLUDED.heartbeat_at,
                                heartbeat_ttl_seconds = EXCLUDED.heartbeat_ttl_seconds,
                                initiator = EXCLUDED.initiator,
                                reason = EXCLUDED.reason,
                                updated_at = EXCLUDED.updated_at
                            RETURNING {_DRAIN_ROW_COLUMNS}, %s::timestamptz AS db_now
                            """,
                            (
                                clean_target,
                                clean_drain_id,
                                ref_now,
                                deadline_at,
                                lease_expires_at,
                                ref_now,
                                heartbeat_ttl_seconds,
                                clean_initiator,
                                clean_reason,
                                ref_now,
                                ref_now,
                            ),
                        )
                    else:
                        await cur.execute(
                            f"""
                            INSERT INTO dalton_backend_drain (
                                target, draining, drain_id, phase,
                                started_at, deadline_at, lease_expires_at,
                                heartbeat_at, heartbeat_ttl_seconds,
                                initiator, reason, updated_at
                            )
                            VALUES (
                                %s,
                                TRUE,
                                %s,
                                'draining',
                                NOW(),
                                NOW() + make_interval(mins => %s),
                                NOW() + make_interval(mins => %s),
                                NOW(),
                                %s,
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
                                lease_expires_at = EXCLUDED.lease_expires_at,
                                heartbeat_at = EXCLUDED.heartbeat_at,
                                heartbeat_ttl_seconds = EXCLUDED.heartbeat_ttl_seconds,
                                initiator = EXCLUDED.initiator,
                                reason = EXCLUDED.reason,
                                updated_at = NOW()
                            RETURNING {_DRAIN_ROW_COLUMNS}, NOW() AS db_now
                            """,
                            (
                                clean_target,
                                clean_drain_id,
                                deadline_minutes,
                                total_lease_minutes,
                                heartbeat_ttl_seconds,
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


async def heartbeat_drain(
    *,
    drain_id: str,
    target: Optional[str] = None,
    conn: Any = None,
) -> bool:
    """Refresh ``heartbeat_at`` for an active drain row matching ``drain_id``."""
    clean_target = resolve_drain_target(target)
    clean_drain_id = str(drain_id or "").strip()
    if not clean_drain_id:
        return False

    async with _borrow_conn(conn) as active_conn:
        try:
            async with active_conn.cursor() as cur:
                await cur.execute(
                    """
                    UPDATE dalton_backend_drain
                    SET heartbeat_at = NOW(),
                        updated_at = NOW()
                    WHERE target = %s
                      AND draining = TRUE
                      AND drain_id = %s
                    """,
                    (clean_target, clean_drain_id),
                )
                return int(cur.rowcount or 0) > 0
        except Exception as exc:
            if _is_undefined_table(exc):
                return False
            raise


async def mark_drain_restarting(
    *,
    target: Optional[str] = None,
    drain_id: Optional[str] = None,
    now: Optional[datetime] = None,
    conn: Any = None,
) -> Dict[str, Any]:
    """Transition an active drain row to ``phase = 'restarting'`` right before container restart.

    When the restarted backend starts up, ``clear_expired_drain()`` clears any row
    for its own target in ``phase = 'restarting'`` even if the deploy script was
    terminated before running ``stop``.
    """
    clean_target = resolve_drain_target(target)
    clean_drain_id = str(drain_id).strip() if drain_id is not None and str(drain_id).strip() else None

    async with _borrow_conn(conn) as active_conn:
        try:
            async with active_conn.transaction():
                async with active_conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute(
                        "SELECT pg_advisory_xact_lock(hashtext(%s))",
                        (_lock_key_name(clean_target),),
                    )
                    if clean_drain_id:
                        await cur.execute(
                            f"""
                            UPDATE dalton_backend_drain
                            SET phase = 'restarting',
                                heartbeat_at = NOW(),
                                updated_at = NOW()
                            WHERE target = %s
                              AND draining = TRUE
                              AND (drain_id IS NULL OR drain_id = %s)
                            RETURNING {_DRAIN_ROW_COLUMNS}, NOW() AS db_now
                            """,
                            (clean_target, clean_drain_id),
                        )
                    else:
                        await cur.execute(
                            f"""
                            UPDATE dalton_backend_drain
                            SET phase = 'restarting',
                                heartbeat_at = NOW(),
                                updated_at = NOW()
                            WHERE target = %s
                              AND draining = TRUE
                            RETURNING {_DRAIN_ROW_COLUMNS}, NOW() AS db_now
                            """,
                            (clean_target,),
                        )
                    row = await cur.fetchone()
                    if row is None:
                        await cur.execute(
                            f"""
                            SELECT {_DRAIN_ROW_COLUMNS}, NOW() AS db_now
                            FROM dalton_backend_drain
                            WHERE target = %s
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


async def stop_drain(
    *,
    target: Optional[str] = None,
    drain_id: Optional[str] = None,
    now: Optional[datetime] = None,
    conn: Any = None,
) -> Dict[str, Any]:
    """Deactivate backend drain state in PostgreSQL under an exclusive xact advisory lock.

    When ``drain_id`` is provided, only clears the row if its ``drain_id`` matches
    (or is NULL), preventing one aborted deploy from clearing another active deploy's drain.
    """
    clean_target = resolve_drain_target(target)
    clean_drain_id = str(drain_id).strip() if drain_id is not None and str(drain_id).strip() else None

    async with _borrow_conn(conn) as active_conn:
        try:
            async with active_conn.transaction():
                async with active_conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute(
                        "SELECT pg_advisory_xact_lock(hashtext(%s))",
                        (_lock_key_name(clean_target),),
                    )
                    if clean_drain_id:
                        await cur.execute(
                            f"""
                            UPDATE dalton_backend_drain
                            SET draining = FALSE,
                                drain_id = NULL,
                                phase = 'draining',
                                started_at = NULL,
                                deadline_at = NULL,
                                lease_expires_at = NULL,
                                heartbeat_at = NULL,
                                heartbeat_ttl_seconds = NULL,
                                initiator = NULL,
                                reason = NULL,
                                updated_at = NOW()
                            WHERE target = %s
                              AND (drain_id IS NULL OR drain_id = %s)
                            RETURNING {_DRAIN_ROW_COLUMNS}, NOW() AS db_now
                            """,
                            (clean_target, clean_drain_id),
                        )
                        row = await cur.fetchone()
                        cleared = row is not None
                        if row is None:
                            await cur.execute(
                                f"""
                                SELECT {_DRAIN_ROW_COLUMNS}, NOW() AS db_now
                                FROM dalton_backend_drain
                                WHERE target = %s
                                """,
                                (clean_target,),
                            )
                            row = await cur.fetchone()
                    else:
                        if now is not None:
                            ref_now = _ensure_utc(now)
                            assert ref_now is not None
                            await cur.execute(
                                f"""
                                INSERT INTO dalton_backend_drain (target, draining, phase, updated_at)
                                VALUES (%s, FALSE, 'draining', %s)
                                ON CONFLICT (target) DO UPDATE
                                SET draining = FALSE,
                                    drain_id = NULL,
                                    phase = 'draining',
                                    started_at = NULL,
                                    deadline_at = NULL,
                                    lease_expires_at = NULL,
                                    heartbeat_at = NULL,
                                    heartbeat_ttl_seconds = NULL,
                                    initiator = NULL,
                                    reason = NULL,
                                    updated_at = EXCLUDED.updated_at
                                RETURNING {_DRAIN_ROW_COLUMNS}, %s::timestamptz AS db_now
                                """,
                                (clean_target, ref_now, ref_now),
                            )
                        else:
                            await cur.execute(
                                f"""
                                INSERT INTO dalton_backend_drain (target, draining, phase, updated_at)
                                VALUES (%s, FALSE, 'draining', NOW())
                                ON CONFLICT (target) DO UPDATE
                                SET draining = FALSE,
                                    drain_id = NULL,
                                    phase = 'draining',
                                    started_at = NULL,
                                    deadline_at = NULL,
                                    lease_expires_at = NULL,
                                    heartbeat_at = NULL,
                                    heartbeat_ttl_seconds = NULL,
                                    initiator = NULL,
                                    reason = NULL,
                                    updated_at = NOW()
                                RETURNING {_DRAIN_ROW_COLUMNS}, NOW() AS db_now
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
    """Return True iff an active drain is enforced for ``target`` (or ``'default'``).

    Returns False cleanly if ``dalton_backend_drain`` has not yet been created
    (42P01), or when ``ignore_closed_pool=True`` and the app DB pool is not open
    (isolated unit tests that mock DB modules).
    """
    targets = _effective_targets(target)
    try:
        async with _borrow_conn(conn) as active_conn:
            if conn is None and not _is_real_db_conn(active_conn):
                return False
            try:
                async with active_conn.cursor() as cur:
                    if now is not None:
                        ref_now = _ensure_utc(now)
                        await cur.execute(
                            f"""
                            SELECT 1
                            FROM dalton_backend_drain
                            WHERE target = ANY(%s)
                              AND {_active_drain_predicate_sql("%s")}
                            LIMIT 1
                            """,
                            (targets, ref_now, ref_now),
                        )
                    else:
                        await cur.execute(
                            f"""
                            SELECT 1
                            FROM dalton_backend_drain
                            WHERE target = ANY(%s)
                              AND {_active_drain_predicate_sql("NOW()")}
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
    drain_id: Optional[str] = None,
    now: Optional[datetime] = None,
    clear_restarting: bool = True,
    conn: Any = None,
) -> int:
    """Clear stale or completed-restart drain rows on startup, scoped strictly to locked targets:

    1. Lease-expired rows (``COALESCE(lease_expires_at, deadline_at) <= now``).
    2. Rows marked ``phase = 'restarting'`` for this backend's target(s)
       (when ``clear_restarting=True``), meaning the deploy that set the drain
       had already moved past draining to restart this backend.
    3. Orphaned ``phase = 'draining'`` rows whose deploy-script heartbeat in
       PostgreSQL has gone stale (``heartbeat_at + heartbeat_ttl_seconds <= now``).

    Lock scope and UPDATE scope are identical (``_effective_targets(target)``),
    so restarting one blue/green slot never clears another slot's active or
    restarting drain row.
    """
    lock_targets = _effective_targets(target)
    clean_drain_id = str(drain_id).strip() if drain_id is not None and str(drain_id).strip() else None

    async with _borrow_conn(conn) as active_conn:
        try:
            async with active_conn.transaction():
                async with active_conn.cursor(row_factory=dict_row) as cur:
                    for t in lock_targets:
                        await cur.execute(
                            "SELECT pg_advisory_xact_lock(hashtext(%s))",
                            (_lock_key_name(t),),
                        )

                    stale_conditions: List[str] = []
                    params: List[Any] = []
                    if now is not None:
                        ref_now = _ensure_utc(now)
                        stale_conditions.append(
                            "(COALESCE(lease_expires_at, deadline_at) IS NOT NULL "
                            "AND COALESCE(lease_expires_at, deadline_at) <= %s)"
                        )
                        params.append(ref_now)
                        stale_conditions.append(
                            "(phase = 'draining' AND heartbeat_ttl_seconds IS NOT NULL "
                            "AND heartbeat_at IS NOT NULL "
                            "AND heartbeat_at + make_interval(secs => heartbeat_ttl_seconds) <= %s)"
                        )
                        params.append(ref_now)
                    else:
                        stale_conditions.append(
                            "(COALESCE(lease_expires_at, deadline_at) IS NOT NULL "
                            "AND COALESCE(lease_expires_at, deadline_at) <= NOW())"
                        )
                        stale_conditions.append(
                            "(phase = 'draining' AND heartbeat_ttl_seconds IS NOT NULL "
                            "AND heartbeat_at IS NOT NULL "
                            "AND heartbeat_at + make_interval(secs => heartbeat_ttl_seconds) <= NOW())"
                        )

                    if clear_restarting:
                        stale_conditions.append("(phase = 'restarting')")

                    where_parts = [
                        "draining = TRUE",
                        "target = ANY(%s)",
                        f"({' OR '.join(stale_conditions)})",
                    ]
                    params.insert(0, lock_targets)
                    if clean_drain_id:
                        where_parts.append("(drain_id IS NULL OR drain_id = %s)")
                        params.append(clean_drain_id)

                    await cur.execute(
                        f"""
                        UPDATE dalton_backend_drain
                        SET draining = FALSE,
                            drain_id = NULL,
                            phase = 'draining',
                            started_at = NULL,
                            deadline_at = NULL,
                            lease_expires_at = NULL,
                            heartbeat_at = NULL,
                            heartbeat_ttl_seconds = NULL,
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


# ---------------------------------------------------------------------------
# Deferred price-automation triggers (survives price pullback & restart)
# ---------------------------------------------------------------------------


async def record_deferred_price_trigger(
    automation_id: str,
    *,
    symbol: str,
    triggered_price: float,
    ttl_minutes: int = DEFAULT_DEFERRED_TRIGGER_TTL_MINUTES,
    conn: Any = None,
) -> bool:
    """Persist a valid price-automation hit observed during drain so it is not lost
    if the price pulls back or the backend restarts before drain ends.

    Returns True if recorded, False if the deferred table is not migrated yet or
    the pool is unopened in isolated unit tests.
    """
    try:
        async with _borrow_conn(conn) as active_conn:
            if conn is None and not _is_real_db_conn(active_conn):
                return False
            try:
                async with active_conn.cursor() as cur:
                    await cur.execute(
                        """
                        INSERT INTO dalton_drain_deferred_triggers (
                            automation_id, symbol, triggered_price, hit_at, expires_at
                        )
                        VALUES (%s, %s, %s, NOW(), NOW() + make_interval(mins => %s))
                        ON CONFLICT (automation_id) DO UPDATE
                        SET symbol = EXCLUDED.symbol,
                            triggered_price = EXCLUDED.triggered_price,
                            hit_at = NOW(),
                            expires_at = GREATEST(
                                dalton_drain_deferred_triggers.expires_at,
                                EXCLUDED.expires_at
                            )
                        """,
                        (
                            str(automation_id),
                            str(symbol).upper(),
                            float(triggered_price),
                            max(1, int(ttl_minutes)),
                        ),
                    )
                    return True
            except Exception as exc:
                if _is_undefined_table(exc):
                    return False
                raise
    except Exception as exc:
        if conn is None and _is_pool_unopened_error(exc):
            return False
        raise


async def claim_deferred_price_triggers(
    *,
    server_id: str,
    limit: int = 20,
    conn: Any = None,
) -> List[Dict[str, Any]]:
    """Atomically replay non-expired deferred price-automation hits after drain ends.

    Runs inside one transaction under ``is_draining_in_txn(conn)``:
    - If still draining, returns ``[]`` without touching deferred rows.
    - Otherwise purges expired deferred rows, locks due rows with ``FOR UPDATE SKIP LOCKED``,
      removes them, and atomically claims each eligible ``active`` price automation
      (updating ``automations`` and inserting a ``pending`` row into
      ``automation_executions``) so multi-worker replay fires each automation at most once.
    """
    try:
        async with _borrow_conn(conn) as active_conn:
            if conn is None and not _is_real_db_conn(active_conn):
                return []
            try:
                async with active_conn.transaction():
                    if await is_draining_in_txn(active_conn):
                        return []
                    async with active_conn.cursor(row_factory=dict_row) as cur:
                        await cur.execute(
                            "DELETE FROM dalton_drain_deferred_triggers WHERE expires_at <= NOW()"
                        )
                        await cur.execute(
                            """
                            WITH picked AS (
                                SELECT d.automation_id, d.symbol, d.triggered_price, d.hit_at
                                FROM dalton_drain_deferred_triggers d
                                WHERE d.expires_at > NOW()
                                ORDER BY d.hit_at ASC
                                LIMIT %s
                                FOR UPDATE OF d SKIP LOCKED
                            )
                            DELETE FROM dalton_drain_deferred_triggers t
                            USING picked p
                            WHERE t.automation_id = p.automation_id
                            RETURNING p.automation_id::text AS automation_id,
                                      p.symbol,
                                      p.triggered_price,
                                      p.hit_at
                            """,
                            (max(1, int(limit)),),
                        )
                        deferred_rows = await cur.fetchall()
                        if not deferred_rows:
                            return []

                        claimed: List[Dict[str, Any]] = []
                        for drow in deferred_rows:
                            aid = str(drow["automation_id"])
                            await cur.execute(
                                """
                                SELECT *
                                FROM automations
                                WHERE automation_id = %s
                                  AND trigger_type = 'price'
                                  AND status = 'active'
                                  AND deleted_at IS NULL
                                  AND (next_run_at IS NULL OR next_run_at <= NOW())
                                FOR UPDATE
                                """,
                                (aid,),
                            )
                            auto = await cur.fetchone()
                            if auto is None:
                                continue

                            tcfg = auto.get("trigger_config") or {}
                            retrigger = tcfg.get("retrigger") if isinstance(tcfg, dict) else {}
                            if not isinstance(retrigger, dict):
                                retrigger = {}
                            mode = str(retrigger.get("mode") or "one_shot")
                            cooldown = retrigger.get("cooldown_seconds")
                            last_run_at = _ensure_utc(auto.get("last_run_at"))
                            if (
                                mode == "recurring"
                                and isinstance(cooldown, (int, float))
                                and cooldown > 0
                                and last_run_at is not None
                                and (datetime.now(timezone.utc) - last_run_at).total_seconds() < float(cooldown)
                            ):
                                continue

                            exec_id = str(uuid4())
                            await cur.execute(
                                """
                                UPDATE automations
                                SET status = 'executing',
                                    next_run_at = NULL,
                                    last_run_at = NOW(),
                                    updated_at = NOW()
                                WHERE automation_id = %s
                                  AND status = 'active'
                                  AND deleted_at IS NULL
                                  AND (next_run_at IS NULL OR next_run_at <= NOW())
                                """,
                                (aid,),
                            )
                            if cur.rowcount == 0:
                                continue

                            await cur.execute(
                                """
                                INSERT INTO automation_executions (
                                    automation_execution_id, automation_id,
                                    status, scheduled_at, server_id, created_at,
                                    heartbeat_at, llm_model, reasoning_effort,
                                    llm_model_system_only, snapshot_taken
                                )
                                SELECT %s::uuid, a.automation_id,
                                       'pending', NOW(), %s::text, NOW(), NOW(),
                                       a.llm_model, a.reasoning_effort,
                                       COALESCE((a.metadata->>'llm_model_system_only')::boolean, FALSE),
                                       TRUE
                                FROM automations a
                                WHERE a.automation_id = %s::uuid
                                """,
                                (exec_id, server_id, aid),
                            )
                            row_out = dict(auto)
                            row_out["_execution_id"] = exec_id
                            row_out["_deferred_triggered_price"] = float(drow["triggered_price"])
                            row_out["_deferred_hit_at"] = _iso_or_none(drow.get("hit_at"))
                            claimed.append(row_out)
                        return claimed
            except Exception as exc:
                if _is_undefined_table(exc):
                    return []
                raise
    except Exception as exc:
        if conn is None and _is_pool_unopened_error(exc):
            return []
        raise


# ---------------------------------------------------------------------------
# Status & live workload counts
# ---------------------------------------------------------------------------


async def get_drain_state(
    *,
    target: Optional[str] = None,
    now: Optional[datetime] = None,
    conn: Any = None,
) -> Dict[str, Any]:
    """Read the current drain row for ``target`` without mutating it."""
    clean_target = resolve_drain_target(target)
    async with _borrow_conn(conn) as active_conn:
        try:
            async with active_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    f"""
                    SELECT {_DRAIN_ROW_COLUMNS}, NOW() AS db_now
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
    heartbeat_drain_id: Optional[str] = None,
    conn: Any = None,
) -> Dict[str, Any]:
    """Return full drain status JSON: drain flag, workload counts, and in-progress items.

    When ``heartbeat_drain_id`` is provided, refreshes ``heartbeat_at`` for the
    matching active drain row so Postgres records deploy liveness.

    Distinguishes four scheduled-automation states plus outbox notification delivery:
    - ``due_automations``: active non-price automations past ``next_run_at``, unclaimed (does not block idle).
    - ``parked_automations``: ``automation_executions`` in ``status='waiting'`` (does not block idle).
    - ``claimed_pending_automations``: ``automation_executions`` in ``status='pending'`` (blocks idle & listed).
    - ``running_automations``: ``automation_executions`` in ``status='running'`` (blocks idle & listed).
    - ``in_progress_outbox_notifications``: ``hook_outbox`` rows of ``wakeup``/``market_target``
      currently ``status='claimed'`` with live lease (blocks idle & listed).
    - ``pending_outbox_notifications``: ``hook_outbox`` rows of ``wakeup``/``market_target``
      waiting in ``status='pending'`` (does not block idle).
    """
    clean_target = resolve_drain_target(target)
    async with _borrow_conn(conn) as active_conn:
        if heartbeat_drain_id:
            await heartbeat_drain(
                drain_id=heartbeat_drain_id,
                target=clean_target,
                conn=active_conn,
            )

        drain_state = await get_drain_state(target=clean_target, now=now, conn=active_conn)

        async with active_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT count(*) AS cnt
                FROM conversation_threads ct
                WHERE {BUSY_THREADS_WHERE_SQL}
                """
            )
            in_progress_conversations = int((await cur.fetchone())["cnt"])

            await cur.execute(
                "SELECT count(*) AS cnt FROM subagent_runs WHERE status = 'in_progress'"
            )
            in_progress_subagents = int((await cur.fetchone())["cnt"])

            if now is not None:
                ref_now = _ensure_utc(now)
                await cur.execute(
                    """
                    SELECT count(*) AS cnt
                    FROM automations
                    WHERE status = 'active'
                      AND trigger_type != 'price'
                      AND next_run_at IS NOT NULL
                      AND next_run_at <= %s
                    """,
                    (ref_now,),
                )
            else:
                await cur.execute(
                    """
                    SELECT count(*) AS cnt
                    FROM automations
                    WHERE status = 'active'
                      AND trigger_type != 'price'
                      AND next_run_at IS NOT NULL
                      AND next_run_at <= NOW()
                    """
                )
            due_automations = int((await cur.fetchone())["cnt"])

            await cur.execute(
                """
                SELECT
                    count(*) FILTER (WHERE status = 'pending') AS claimed_pending_cnt,
                    count(*) FILTER (WHERE status = 'running') AS running_cnt,
                    count(*) FILTER (WHERE status = 'waiting') AS parked_cnt
                FROM automation_executions
                WHERE status IN ('pending', 'waiting', 'running')
                """
            )
            exec_counts = await cur.fetchone() or {}
            claimed_pending_automations = int(exec_counts.get("claimed_pending_cnt") or 0)
            running_automations = int(exec_counts.get("running_cnt") or 0)
            parked_automations = int(exec_counts.get("parked_cnt") or 0)
            pending_automations = due_automations + parked_automations
            active_automations = claimed_pending_automations + running_automations

            await cur.execute(
                """
                SELECT
                    count(*) FILTER (
                        WHERE status = 'claimed' AND lease_expires_at > NOW()
                    ) AS claimed_cnt,
                    count(*) FILTER (
                        WHERE status = 'pending'
                          AND (next_retry_at IS NULL OR next_retry_at <= NOW())
                    ) AS pending_cnt
                FROM hook_outbox
                WHERE hook_type = ANY(%s::varchar[])
                  AND status IN ('pending', 'claimed')
                """,
                (list(DRAIN_OUTBOX_HOOK_TYPES),),
            )
            outbox_counts = await cur.fetchone() or {}
            in_progress_outbox_notifications = int(outbox_counts.get("claimed_cnt") or 0)
            pending_outbox_notifications = int(outbox_counts.get("pending_cnt") or 0)

            in_progress_items: List[Dict[str, Any]] = []
            if include_items:
                if in_progress_conversations > 0:
                    await cur.execute(
                        f"""
                        SELECT
                            ct.conversation_thread_id::text AS id,
                            ct.conversation_thread_id::text AS thread_id,
                            COALESCE(
                                NULLIF(u.name, ''),
                                NULLIF(u.email, ''),
                                ct.user_id,
                                w.user_id,
                                'unknown'
                            ) AS user_display,
                            COALESCE(NULLIF(ct.title, ''), '(untitled)') AS title,
                            COALESCE(
                                (
                                    SELECT MIN(cr.created_at)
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
                                ct.user_id,
                                w.user_id,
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

                if in_progress_outbox_notifications > 0:
                    await cur.execute(
                        """
                        SELECT
                            o.hook_outbox_id::text AS id,
                            o.hook_type AS hook_type,
                            o.conversation_thread_id::text AS thread_id,
                            COALESCE(
                                NULLIF(u.name, ''),
                                NULLIF(u.email, ''),
                                ct.user_id,
                                w.user_id,
                                o.payload->>'user_id',
                                'unknown'
                            ) AS user_display,
                            COALESCE(NULLIF(ct.title, ''), o.hook_type) AS title,
                            COALESCE(o.updated_at, o.created_at) AS started_at
                        FROM hook_outbox o
                        LEFT JOIN conversation_threads ct
                          ON ct.conversation_thread_id = o.conversation_thread_id
                        LEFT JOIN workspaces w ON w.workspace_id = ct.workspace_id
                        LEFT JOIN users u ON u.user_id = COALESCE(ct.user_id, w.user_id)
                        WHERE o.hook_type = ANY(%s::varchar[])
                          AND o.status = 'claimed'
                          AND o.lease_expires_at > NOW()
                        ORDER BY COALESCE(o.updated_at, o.created_at) ASC NULLS LAST
                        """,
                        (list(DRAIN_OUTBOX_HOOK_TYPES),),
                    )
                    for r in await cur.fetchall():
                        in_progress_items.append(
                            {
                                "kind": f"outbox:{r.get('hook_type') or 'notification'}",
                                "id": str(r["id"]),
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
        and in_progress_outbox_notifications == 0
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
        "in_progress_outbox_notifications": in_progress_outbox_notifications,
        "pending_outbox_notifications": pending_outbox_notifications,
        "idle": idle,
        "in_progress_items": in_progress_items,
    }
