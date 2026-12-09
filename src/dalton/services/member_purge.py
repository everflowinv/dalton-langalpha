"""30-day expired member purge service (Lane 245 Step 2d, content steps from Step 4b-1).

Claims expired ``trash_30d`` rows (``phase='trashed' AND purge_after <= clock_timestamp()``)
with full generational lease takeover (``attempt_gen + 1``) and advances them through
the fixed purge state machine of ``docs/dalton/design/member-removal.md`` §6.2 and §11.3:

1. ``purge_prepare`` — finishes ``runtime_stopped`` and ``coverage_unbound`` if either is
   still ``FALSE`` (staying in ``purge_prepare``), then freezes the content plan
   (``member_content_purge.compute_content_plan``) into ``summary_json.content_plan``
   in the transaction that advances to ``purge_sandboxes``. Every later step works
   from that plan only, so a retried step redoes the same lists.
2. ``purge_sandboxes`` — tombstones the plan's workspaces and removes its computers left
   empty; per-computer results go to ``summary_json.sandbox_results``.
3. ``purge_checkpoints`` — deletes the plan's threads with their checkpoints, then the
   frozen ``store`` prefixes in the transaction that advances to ``purge_db``.
4. ``purge_db`` — inside one PostgreSQL transaction serialized on
   ``account_advisory_lock_key(target_uid)``, deletes the plan's content rows
   (``workspace_files`` and share links of its workspaces, its personal drive spaces and
   automations, the member's personal watchlist and daily plans), strictly personal
   credentials, sessions, integrations, secrets, personal channel identities and settings
   (never delivery / inbound-event / automation-run ledgers), anonymizes the ``users`` row
   in place, and atomically advances to ``purge_storage``.
5. ``purge_storage`` — rechecks the plan's candidate objects against everything that
   survives, deletes the unreferenced ones bucket by bucket, then their attachment, upload
   and transcription rows in the transaction that advances to ``purge_auth``.
6. ``purge_auth`` — under ``dalton_supabase_sync:<uid>``, calls ``delete_supabase_user``
   in ``supabase`` mode (200/204/404 succeed; skipped in ``local`` mode) and atomically
   transitions to ``phase='purged', step='done', supabase_synced=TRUE``.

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
from src.dalton.database import coverage_units as coverage_units_db
from src.dalton.database import member_content_sql as content_sql
from src.dalton.database import member_purge_sql as purge_sql
from src.dalton.database import member_removals as member_removals_db
from src.dalton.services import member_content_purge as content_purge
from src.dalton.services.member_removal_state import (
    invalidate_member_removal_cache,
    publish_member_removal_changed,
)
from src.dalton.services.member_runtime_stop import (
    _STOP_ATTEMPTS,
    _STOP_RETRY_S,
    stop_removed_member_work,
)
from src.server.database.pool import get_db_connection

logger = logging.getLogger(__name__)

_LOG = "[MemberPurge]"

DEFAULT_PURGE_LEASE_SECONDS: int = 120
DEFAULT_PURGE_BACKOFF_BASE_SECONDS: int = 15
DEFAULT_PURGE_BACKOFF_MAX_SECONDS: int = 3600

PurgeOutcome = Literal["processed", "lease_lost", "failed"]

# Step 4b0 (design member-removal.md §11.5) paused the expired purge as a whole until
# private-content deletion shipped; 4a, 4b-1 and 4b-2 ship together and lift it. Setting
# this back to True pauses it again: expired members then stay in the trash, blocked at
# every entry point, and rows already purging wait where they are.
_PURGE_PAUSED_UNTIL_CONTENT_DELETION = False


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


async def _advance_or_raise(
    row: Mapping[str, Any],
    *,
    next_step: str,
    lease_seconds: int,
    conn: Any = None,
    **fields: Any,
) -> dict[str, Any]:
    updated = await purge_sql.advance_member_purge_step(
        removal_id=str(row["removal_id"]),
        expected_attempt_gen=int(row["attempt_gen"]),
        expected_step=str(row["step"]),
        next_step=next_step,
        lease_seconds=lease_seconds,
        conn=conn,
        **fields,
    )
    if updated is None:
        # Raised inside a transaction, it rolls back what the step wrote there.
        raise PurgeLeaseLostError(
            f"fenced out advancing {row['step']} -> {next_step} removal_id={row['removal_id']}"
        )
    return updated


async def _fence_in_tx_or_raise(row: Mapping[str, Any], conn: Any) -> None:
    """First statement of a content write's transaction: still ours, or roll back."""
    if not await purge_sql.lock_live_member_purge(
        conn,
        removal_id=str(row["removal_id"]),
        expected_attempt_gen=int(row["attempt_gen"]),
        expected_step=str(row["step"]),
    ):
        raise PurgeLeaseLostError(
            f"claim taken over before a {row['step']} write removal_id={row['removal_id']}"
        )


def _frozen_plan(row: Mapping[str, Any]) -> content_purge.ContentPlan:
    plan = (row.get("summary_json") or {}).get("content_plan")
    if not isinstance(plan, Mapping):
        raise RuntimeError(f"no frozen content plan on removal_id={row['removal_id']}")
    return content_purge.ContentPlan.from_dict(plan)


async def _step_purge_prepare(
    row: dict[str, Any],
    *,
    lease_seconds: int,
    stop_attempts: int,
    stop_retry_s: float,
) -> dict[str, Any]:
    current = dict(row)
    target_uid = str(current["target_user_id"])

    # 1a. The worker's runtime stop, for a row that entered purging before it finished.
    if not bool(current.get("runtime_stopped")):
        await _renew_purge_lease_or_raise(current, lease_seconds=lease_seconds)
        report = await stop_removed_member_work(
            target_uid,
            still_active=lambda: _check_purge_lease_live(current, lease_seconds=lease_seconds),
            stop_attempts=stop_attempts,
            stop_retry_s=stop_retry_s,
        )
        if report.aborted:
            raise PurgeLeaseLostError(
                f"runtime stop aborted because lease/state changed for removal_id={current['removal_id']}"
            )
        if not report.settled:
            raise RuntimeError(report.pending_summary())
        current = await _advance_or_raise(
            current, next_step="purge_prepare", runtime_stopped=True, lease_seconds=lease_seconds
        )

    # 1b. The worker's coverage unbind, in its own transaction with the fenced commit.
    if not bool(current.get("coverage_unbound")):
        async with get_db_connection() as conn:
            async with conn.transaction():
                await conn.execute("SET LOCAL lock_timeout = '5s'")
                await coverage_units_db.unbind_member_coverage_units_for_removal(
                    target_user_id=target_uid,
                    actor_user_id=str(current["actor_user_id"]),
                    conn=conn,
                )
                current = await _advance_or_raise(
                    current,
                    next_step="purge_prepare",
                    coverage_unbound=True,
                    lease_seconds=lease_seconds,
                    conn=conn,
                )

    # 1c. Freeze the content plan once, in the transaction that advances.
    async with get_db_connection() as conn:
        async with conn.transaction():
            patch = None
            if "content_plan" not in (current.get("summary_json") or {}):
                plan = await content_purge.compute_content_plan(conn, target_uid)
                patch = {"content_plan": plan.to_dict()}
            return await _advance_or_raise(
                current,
                next_step="purge_sandboxes",
                summary_patch=patch,
                lease_seconds=lease_seconds,
                conn=conn,
            )


async def _step_purge_sandboxes(
    row: dict[str, Any],
    *,
    lease_seconds: int,
) -> dict[str, Any]:
    results = await content_purge.purge_sandboxes(
        _frozen_plan(row),
        renew=lambda: _renew_purge_lease_or_raise(row, lease_seconds=lease_seconds),
        fence=lambda conn: _fence_in_tx_or_raise(row, conn),
    )
    return await _advance_or_raise(
        row,
        next_step="purge_checkpoints",
        summary_patch={"sandbox_results": results},
        lease_seconds=lease_seconds,
    )


async def _step_purge_checkpoints(
    row: dict[str, Any],
    *,
    lease_seconds: int,
) -> dict[str, Any]:
    plan = _frozen_plan(row)
    threads = await content_purge.delete_plan_threads(
        plan,
        renew=lambda: _renew_purge_lease_or_raise(row, lease_seconds=lease_seconds),
    )
    async with get_db_connection() as conn:
        async with conn.transaction():
            store_rows = await content_sql.delete_store_prefixes(conn, plan.store_prefixes)
            return await _advance_or_raise(
                row,
                next_step="purge_db",
                summary_patch={
                    "purge_checkpoints_stats": {"threads": threads, "store_rows": store_rows}
                },
                lease_seconds=lease_seconds,
                conn=conn,
            )


# ---------------------------------------------------------------------------
# Step 4: purge_db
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
            plan = _frozen_plan(row)
            skill_archives = await purge_sql.select_skill_archive_keys(conn, target_uid)
            db_stats = await purge_sql.execute_purge_content_in_tx(
                conn,
                target_user_id=target_uid,
                workspace_ids=plan.delete_workspace_ids,
                thread_ids=plan.delete_thread_ids,
                drive_space_ids=plan.drive_space_ids,
                automation_ids=plan.automation_ids,
            )
            db_stats.update(
                await purge_sql.execute_purge_db_in_tx(
                    conn,
                    target_user_id=target_uid,
                )
            )
            db_stats["skill_archives"] = len(skill_archives)
            updated = await purge_sql.advance_member_purge_step(
                removal_id=removal_id,
                expected_attempt_gen=int(row["attempt_gen"]),
                expected_step="purge_db",
                next_step="purge_storage",
                summary_patch={"purge_db_stats": db_stats},
                lease_seconds=lease_seconds,
                conn=conn,
            )
            if updated is None:
                # Raising inside conn.transaction() rolls back all DB deletes & anonymization.
                raise PurgeLeaseLostError(
                    f"fenced out advancing purge_db -> purge_storage removal_id={removal_id}"
                )
    await content_purge.drop_skill_archives(target_uid, skill_archives)
    return updated


async def _step_purge_storage(
    row: dict[str, Any],
    *,
    lease_seconds: int,
) -> dict[str, Any]:
    plan = _frozen_plan(row)
    rows, stats = await content_purge.delete_unreferenced_objects(
        plan,
        renew=lambda: _renew_purge_lease_or_raise(row, lease_seconds=lease_seconds),
    )
    async with get_db_connection() as conn:
        async with conn.transaction():
            stats["rows"] = await content_sql.delete_candidate_rows(conn, plan.user_id, rows)
            return await _advance_or_raise(
                row,
                next_step="purge_auth",
                summary_patch={"purge_storage_stats": stats},
                lease_seconds=lease_seconds,
                conn=conn,
            )


# ---------------------------------------------------------------------------
# Step 6: purge_auth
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
# Runner
# ---------------------------------------------------------------------------


async def run_member_purge_row(
    row: dict[str, Any],
    *,
    lease_seconds: int = DEFAULT_PURGE_LEASE_SECONDS,
    stop_attempts: int = _STOP_ATTEMPTS,
    stop_retry_s: float = _STOP_RETRY_S,
    stop_event: asyncio.Event | None = None,
) -> PurgeOutcome:
    """Drive an already-claimed ``phase='purging'`` ``trash_30d`` row through the fixed steps."""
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
            elif step == "purge_sandboxes":
                current = await _step_purge_sandboxes(
                    current,
                    lease_seconds=lease_seconds,
                )
            elif step == "purge_checkpoints":
                current = await _step_purge_checkpoints(
                    current,
                    lease_seconds=lease_seconds,
                )
            elif step == "purge_storage":
                current = await _step_purge_storage(
                    current,
                    lease_seconds=lease_seconds,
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
