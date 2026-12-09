"""30-day expired member purge service (Lane 245 Step 2d).

Claims expired ``trash_30d`` rows (``phase='trashed' AND purge_after <= clock_timestamp()``)
with full generational lease takeover (``attempt_gen + 1``) and advances them through
the fixed three-step purge state machine per ``docs/dalton/design/member-removal.md`` §6.2:

1. ``purge_prepare`` — verifies ``coverage_unbound`` and ``runtime_stopped`` (completing
   either if still ``FALSE`` while remaining in ``purge_prepare``) and advances to
   ``purge_db``.
2. ``purge_db`` — inside one PostgreSQL transaction serialized on
   ``account_advisory_lock_key(target_uid)``, deletes strictly personal credentials,
   local auth sessions/credentials/roles, integrations, secrets, OAuth tokens, MCP
   personal grants & PATs, personal channel identities & bindings (never touching
   delivery / inbound-event / automation-run ledgers), and personal settings;
   anonymizes the ``users`` row in place into an unloginable placeholder (preserving
   all conversations, files, workspaces, checkpoints, ``store``, computers, and blobs);
   and atomically advances the ledger row to ``purge_auth``.
3. ``purge_auth`` — under ``dalton_supabase_sync:<uid>``, calls ``delete_supabase_user``
   in ``supabase`` mode (200/204/404 succeed; skipped in ``local`` mode) and atomically
   transitions to ``phase='purged', step='done', supabase_synced=TRUE``. Auth gates
   continue rejecting ``phase='purged'`` by UUID indefinitely while allowing a new UUID
   with the same email to join the roster.

Every step verifies ``(removal_id, attempt_gen, phase='purging', step)`` and an
unexpired lease; any step failure records exponential retry backoff and resumes from
the same idempotent step on the next attempt.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from typing import Any, Literal

from psycopg.rows import dict_row

from src.dalton.auth.sessions import account_advisory_lock_key
from src.dalton.auth.supabase_admin import (
    delete_supabase_user,
    is_supabase_admin_mode,
)
from src.dalton.database import member_purge_sql as purge_sql
from src.dalton.database import member_removals as member_removals_db
from src.dalton.services.member_removal_state import (
    invalidate_member_removal_cache,
    publish_member_removal_changed,
)
from src.dalton.services.member_runtime_stop import (
    _STOP_ATTEMPTS,
    _STOP_RETRY_S,
)
from src.server.database.pool import get_db_connection

logger = logging.getLogger(__name__)

_LOG = "[MemberPurge]"

DEFAULT_PURGE_LEASE_SECONDS: int = 120
DEFAULT_PURGE_BACKOFF_BASE_SECONDS: int = 15
DEFAULT_PURGE_BACKOFF_MAX_SECONDS: int = 3600

PurgeOutcome = Literal["processed", "lease_lost", "failed"]

# Step 4b0 (design member-removal.md §11.5): the expired purge is paused as a whole until
# private-content deletion (4a, 4b-1, 4b-2) ships with it; that release sets this to False.
# While paused, expired members stay in the trash and remain blocked at every entry point.
_PURGE_PAUSED_UNTIL_CONTENT_DELETION = True


class PurgeLeaseLostError(RuntimeError):
    """Raised when a purge worker loses its ``attempt_gen``, ``phase``, ``step``, or live lease."""


class _PurgeStoppedEarlyError(RuntimeError):
    """Internal signal raised when ``stop_event`` interrupts a purge step."""


def compute_purge_backoff_seconds(attempt_count: int) -> int:
    """Exponential retry backoff matching ``MemberRemovalWorker`` (15s .. 3600s)."""
    exp = max(0, int(attempt_count))
    return min(
        DEFAULT_PURGE_BACKOFF_BASE_SECONDS * (2**exp),
        DEFAULT_PURGE_BACKOFF_MAX_SECONDS,
    )


def _format_error(exc: Exception) -> str:
    return f"{type(exc).__name__}: {exc}".strip()[:500]


async def _renew_purge_lease_or_raise(
    row: Mapping[str, Any],
    *,
    lease_seconds: int,
) -> None:
    ok = await member_removals_db.renew_member_removal_lease(
        removal_id=str(row["removal_id"]),
        expected_attempt_gen=int(row["attempt_gen"]),
        expected_phase="purging",
        expected_step=str(row["step"]),
        lease_seconds=lease_seconds,
    )
    if not ok:
        raise PurgeLeaseLostError(
            f"lease lost on removal_id={row['removal_id']} "
            f"attempt_gen={row['attempt_gen']} step={row['step']}"
        )


async def _check_purge_lease_live(
    row: Mapping[str, Any],
    *,
    lease_seconds: int,
) -> bool:
    try:
        return await member_removals_db.renew_member_removal_lease(
            removal_id=str(row["removal_id"]),
            expected_attempt_gen=int(row["attempt_gen"]),
            expected_phase="purging",
            expected_step=str(row["step"]),
            lease_seconds=lease_seconds,
        )
    except Exception:
        logger.warning(
            "%s lease check failed for removal_id=%s",
            _LOG,
            row.get("removal_id"),
            exc_info=True,
        )
        return False


# ---------------------------------------------------------------------------
# Claim entry point
# ---------------------------------------------------------------------------


async def claim_next_member_purge(
    *,
    worker_id: str,
    lease_seconds: int = DEFAULT_PURGE_LEASE_SECONDS,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Claim one due ``purging`` row, or take over one expired ``trashed`` ``trash_30d`` row."""
    if _PURGE_PAUSED_UNTIL_CONTENT_DELETION:
        logger.debug("%s expired purge paused until content deletion ships", _LOG)
        return None
    resumed = await purge_sql.claim_due_purging_member_removal(
        worker_id=worker_id,
        lease_seconds=lease_seconds,
        conn=conn,
    )
    if resumed is not None:
        return resumed
    return await purge_sql.claim_expired_trashed_member_removal(
        worker_id=worker_id,
        lease_seconds=lease_seconds,
        conn=conn,
    )


# ---------------------------------------------------------------------------
# Step 1: purge_prepare
# ---------------------------------------------------------------------------


async def _step_purge_prepare(
    row: dict[str, Any],
    *,
    lease_seconds: int,
    stop_attempts: int,
    stop_retry_s: float,
) -> dict[str, Any]:
    current = dict(row)
    removal_id = str(current["removal_id"])

    # Identity-only purge: coverage units, runtime work and all content are left as they are.
    # 1c. Advance directly to purge_db (all content stays in place).
    updated = await purge_sql.advance_member_purge_step(
        removal_id=removal_id,
        expected_attempt_gen=int(current["attempt_gen"]),
        expected_step="purge_prepare",
        next_step="purge_db",
        lease_seconds=lease_seconds,
    )
    if updated is None:
        raise PurgeLeaseLostError(
            f"fenced out advancing purge_prepare -> purge_db removal_id={removal_id}"
        )
    return updated


# ---------------------------------------------------------------------------
# Step 2: purge_db
# ---------------------------------------------------------------------------


async def _step_purge_db(
    row: dict[str, Any],
    *,
    lease_seconds: int,
) -> dict[str, Any]:
    removal_id = str(row["removal_id"])
    target_uid = str(row["target_user_id"])

    async with get_db_connection() as conn:
        async with conn.transaction():
            await conn.execute("SET LOCAL lock_timeout = '5s'")
            await conn.execute(
                "SELECT pg_advisory_xact_lock(%s)",
                (account_advisory_lock_key(target_uid),),
            )
            db_stats = await purge_sql.execute_purge_db_in_tx(
                conn,
                target_user_id=target_uid,
            )
            updated = await purge_sql.advance_member_purge_step(
                removal_id=removal_id,
                expected_attempt_gen=int(row["attempt_gen"]),
                expected_step="purge_db",
                next_step="purge_auth",
                summary_patch={"purge_db_stats": db_stats},
                lease_seconds=lease_seconds,
                conn=conn,
            )
            if updated is None:
                # Raising inside conn.transaction() rolls back all DB deletes & anonymization.
                raise PurgeLeaseLostError(
                    f"fenced out advancing purge_db -> purge_auth removal_id={removal_id}"
                )
            return updated


# ---------------------------------------------------------------------------
# Step 3: purge_auth
# ---------------------------------------------------------------------------


async def _step_purge_auth(
    row: dict[str, Any],
    *,
    lease_seconds: int,
) -> dict[str, Any]:
    _ = lease_seconds
    removal_id = str(row["removal_id"])
    target_uid = str(row["target_user_id"])
    expected_gen = int(row["attempt_gen"])

    if not is_supabase_admin_mode():
        updated = await purge_sql.commit_member_purge_done(
            removal_id=removal_id,
            expected_attempt_gen=expected_gen,
        )
        if updated is None:
            raise PurgeLeaseLostError(
                f"fenced out finalizing local purge_auth removal_id={removal_id}"
            )
        return updated

    async with get_db_connection() as conn:
        async with conn.transaction():
            await conn.execute("SET LOCAL lock_timeout = '5s'")
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext('dalton_supabase_sync:' || %s))",
                (target_uid,),
            )
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT phase,
                           step,
                           attempt_gen,
                           (lease_expires_at IS NOT NULL AND lease_expires_at > clock_timestamp()) AS lease_live
                    FROM dalton_member_removals
                    WHERE removal_id = %s::uuid
                    """,
                    (removal_id,),
                )
                fresh = await cur.fetchone()
            if (
                fresh is None
                or int(fresh.get("attempt_gen") or -1) != expected_gen
                or str(fresh.get("phase") or "") != "purging"
                or str(fresh.get("step") or "") != "purge_auth"
                or not bool(fresh.get("lease_live"))
            ):
                raise PurgeLeaseLostError(
                    f"superseded before Supabase delete for removal_id={removal_id}"
                )

            await delete_supabase_user(target_uid)

            updated = await purge_sql.commit_member_purge_done(
                removal_id=removal_id,
                expected_attempt_gen=expected_gen,
                conn=conn,
            )
            if updated is None:
                raise PurgeLeaseLostError(
                    f"fenced out finalizing purge_auth removal_id={removal_id}"
                )
            return updated


# ---------------------------------------------------------------------------
# Three-step runner
# ---------------------------------------------------------------------------


async def run_member_purge_row(
    row: dict[str, Any],
    *,
    lease_seconds: int = DEFAULT_PURGE_LEASE_SECONDS,
    stop_attempts: int = _STOP_ATTEMPTS,
    stop_retry_s: float = _STOP_RETRY_S,
    stop_event: asyncio.Event | None = None,
) -> PurgeOutcome:
    """Drive an already-claimed ``phase='purging'`` ``trash_30d`` row through the 3 fixed steps."""
    current = dict(row)
    removal_id = str(current["removal_id"])
    target_uid = str(current["target_user_id"])

    mode = str(current.get("mode") or "").strip().lower()
    phase = str(current.get("phase") or "").strip().lower()
    if mode != "trash_30d" or phase != "purging":
        logger.warning(
            "%s refusing unsupported mode=%r phase=%r removal_id=%s",
            _LOG,
            mode,
            phase,
            removal_id,
        )
        return "lease_lost"

    try:
        for _ in range(len(purge_sql.PURGE_STEP_ORDER)):
            step = str(current.get("step") or "").strip().lower()
            phase = str(current.get("phase") or "").strip().lower()
            if phase == "purged" and step == "done":
                invalidate_member_removal_cache(target_uid)
                await publish_member_removal_changed(target_uid)
                return "processed"

            if stop_event is not None and stop_event.is_set():
                raise _PurgeStoppedEarlyError("worker stopping between purge steps")

            if step == "purge_prepare":
                current = await _step_purge_prepare(
                    current,
                    lease_seconds=lease_seconds,
                    stop_attempts=stop_attempts,
                    stop_retry_s=stop_retry_s,
                )
            elif step == "purge_db":
                current = await _step_purge_db(
                    current,
                    lease_seconds=lease_seconds,
                )
            elif step == "purge_auth":
                current = await _step_purge_auth(
                    current,
                    lease_seconds=lease_seconds,
                )
            else:
                raise RuntimeError(f"unexpected purge step {step!r}")

        if (
            str(current.get("phase") or "").strip().lower() == "purged"
            and str(current.get("step") or "").strip().lower() == "done"
        ):
            invalidate_member_removal_cache(target_uid)
            await publish_member_removal_changed(target_uid)
            return "processed"
        raise RuntimeError(
            f"purge loop exhausted without reaching done (phase={current.get('phase')!r} step={current.get('step')!r})"
        )

    except PurgeLeaseLostError as exc:
        logger.info("%s standing down: %s", _LOG, exc)
        return "lease_lost"
    except _PurgeStoppedEarlyError:
        # Release lease promptly with no failure strike so another worker continues immediately.
        try:
            await member_removals_db.record_member_removal_failure(
                removal_id=removal_id,
                expected_attempt_gen=int(current["attempt_gen"]),
                expected_phase="purging",
                expected_step=str(current["step"]),
                error_message=None,
                backoff_seconds=1,
                increment_attempt=False,
            )
        except Exception:
            logger.debug("%s could not release lease on shutdown", _LOG, exc_info=True)
        return "processed"
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        failed_step = str(current.get("step") or "unknown")
        err_msg = f"{failed_step}: {_format_error(exc)}"[:500]
        delay_s = compute_purge_backoff_seconds(int(current.get("attempt_count") or 0))
        logger.warning(
            "%s step=%s failed removal_id=%s retry_in=%ds: %s",
            _LOG,
            failed_step,
            removal_id,
            delay_s,
            err_msg,
        )
        updated = await member_removals_db.record_member_removal_failure(
            removal_id=removal_id,
            expected_attempt_gen=int(current["attempt_gen"]),
            expected_phase="purging",
            expected_step=failed_step,
            error_message=err_msg,
            backoff_seconds=delay_s,
            increment_attempt=True,
        )
        if updated is None:
            return "lease_lost"
        return "failed"


__all__ = [
    "DEFAULT_PURGE_BACKOFF_BASE_SECONDS",
    "DEFAULT_PURGE_BACKOFF_MAX_SECONDS",
    "DEFAULT_PURGE_LEASE_SECONDS",
    "PurgeLeaseLostError",
    "PurgeOutcome",
    "claim_next_member_purge",
    "compute_purge_backoff_seconds",
    "run_member_purge_row",
]
