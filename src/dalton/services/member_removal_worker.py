"""Multi-worker generational-lease background worker for member removal (Lane 245 Step 2b / 2c).

Drives independent durable todos on ``dalton_member_removals`` across workers with
PostgreSQL as the single source of truth (design §5.2 & §6.1):

- **Claim**: CAS-increments ``attempt_gen`` and takes a 120s lease using
  ``FOR UPDATE SKIP LOCKED``; only claims ``supported_modes`` and
  ``supported_phases`` (Step 2b/2c: ``seal_external`` & ``trash_30d`` in
  ``sealed | trashed | restored``) with a predicate aligned directly to
  ``idx_dalton_member_removals_worker_due``.
- **Fence**: every lease renewal, todo/step commit, and failure/deferral writeback
  checks ``(removal_id, attempt_gen, phase, step)`` AND an active unexpired lease
  (``lease_expires_at > clock_timestamp()``).
- **Decoupled independent todos** (any failure records per-todo backoff in
  ``summary_json['todo_state']`` and NEVER blocks the remaining todos):
  1. ``coverage_unbound`` (``trash_30d``): unbinds active coverage units and
     reassigns ``owner_user_id`` / ``lead_analyst_user_id`` to ``actor_user_id``
     in an independent PostgreSQL transaction atomically with the fenced ledger
     commit; a fenced ``rowcount == 0`` rolls back the entire transaction.
  1b. ``coverage_restored`` (``restored`` durable fallback): restores previously
     unbound active coverage units (``status = 'active' AND workspace_id IS NULL``)
     back to their original ``workspace_id`` / ``owner_user_id`` /
     ``lead_analyst_user_id`` (rebuilding sector projections) in an independent
     PostgreSQL transaction atomically with the fenced ledger commit.
  2. ``supabase_synced``: under ``pg_advisory_xact_lock(hashtext('dalton_supabase_sync:'
     || target_user_id))``, re-reads the row without ``FOR UPDATE`` (so
     concurrent restore is never blocked during slow Supabase HTTP calls),
     converges ``sealed | trashed | transferring`` -> ban (``876600h``) and
     ``restored`` -> unban (``none``), and commits ``supabase_synced = TRUE``
     under the generational lease fence. In ``local`` / ``oss`` auth modes,
     marks converged with zero outbound HTTP calls.
  3. ``runtime_stopped``: cancels all in-flight turns/tasks/commands (no
     ``started_before`` filter), verifies preview revocation writes, stops /
     reconciles computers, and confirms durable PostgreSQL quiescence (zero
     in-progress turns/tasks, zero running commands, zero creating/starting/
     running/stopping computers) before committing ``runtime_stopped = TRUE``.
  4. ``data_tokens``: best-effort immediate settlement of owed
     ``computer_data_tokens`` tombstones via ``data_tokens.settle``; failures
     record independent state and never block todos 1–3 (``DataTokenSweeper``
     continues retrying durable tombstones independently).
  5. ``integrations``: non-blocking observation of ``dalton_integration_purge_ledger``;
     remote OAuth revocations (``process_revoke``) are owned exclusively by the
     existing ``run_integration_revoke_retry_loop`` and never gate ``runtime_stopped``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from psycopg import errors as pg_errors
from psycopg.rows import dict_row

from src.dalton.auth.sessions import account_advisory_lock_key
from src.dalton.auth.supabase_admin import (
    ban_supabase_user,
    is_supabase_admin_mode,
    unban_supabase_user,
)
from src.dalton.database import coverage_units as coverage_units_db
from src.dalton.database import member_removals as member_removals_db
from src.dalton.database import user_integrations as user_integrations_db
from src.dalton.database.team_model_catalog import acquire_catalog_shared_lock
from src.dalton.database.user_integrations import RemoteRevokeStatus
from src.dalton.services import member_transfer
from src.dalton.services.member_purge import (
    claim_next_member_purge,
    run_member_purge_row,
)
from src.dalton.services.member_runtime_stop import (
    _STOP_ATTEMPTS,
    _STOP_RETRY_S,
    stop_removed_member_work,
)
from src.dalton.settings import is_dalton_enabled
from src.server.database import computer_data_tokens as computer_data_tokens_db
from src.server.database.pool import get_db_connection
from src.server.services import data_tokens
from src.utils.concurrency import cancel_and_join

logger = logging.getLogger(__name__)

_LOG = "[MemberRemovalWorker]"

DEFAULT_POLL_INTERVAL_S: float = 30.0
DEFAULT_LEASE_SECONDS: int = 120
DEFAULT_STOP_GRACE_S: float = 30.0
DEFAULT_BACKOFF_BASE_SECONDS: int = 15
DEFAULT_BACKOFF_MAX_SECONDS: int = 3600
DEFAULT_DRAIN_BATCH_LIMIT: int = 20

RowOutcome = Literal["processed", "lease_lost", "failed"]


class LeaseLostError(RuntimeError):
    """Raised when a worker's ``attempt_gen``, ``phase``, ``step``, or lease fence fails."""


def compute_removal_backoff_seconds(attempt_count: int) -> int:
    """Exponential retry backoff (15s, 30s, 60s, ..., capped at 3600s)."""
    exp = max(0, int(attempt_count))
    return min(DEFAULT_BACKOFF_BASE_SECONDS * (2**exp), DEFAULT_BACKOFF_MAX_SECONDS)


def _default_worker_id() -> str:
    host = socket.gethostname() or "worker"
    return f"{host}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


def _format_error_message(exc: Exception) -> str:
    text = f"{type(exc).__name__}: {exc}".strip()
    return text[:500]


def _as_utc(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip())
            return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
        except ValueError:
            return None
    return None


def _load_todo_state(row: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    summary = row.get("summary_json")
    if not isinstance(summary, Mapping):
        return {}
    raw = summary.get("todo_state")
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for k, v in raw.items():
        if isinstance(k, str) and isinstance(v, Mapping):
            out[k] = dict(v)
    return out


def _is_todo_due(
    todo_state: Mapping[str, Mapping[str, Any]],
    key: str,
    now_utc: datetime,
) -> tuple[bool, datetime | None]:
    entry = todo_state.get(key)
    if not isinstance(entry, Mapping):
        return True, None
    retry_at = _as_utc(entry.get("next_retry_at"))
    if retry_at is not None and retry_at > now_utc:
        return False, retry_at
    return True, None


def _record_todo_failure(
    todo_state: dict[str, dict[str, Any]],
    key: str,
    error_message: str,
    now_utc: datetime,
) -> datetime:
    prev = todo_state.get(key) or {}
    attempts = int(prev.get("attempts") or 0)
    delay_s = compute_removal_backoff_seconds(attempts)
    retry_at = now_utc + timedelta(seconds=delay_s)
    todo_state[key] = {
        "status": "retry_pending",
        "attempts": attempts + 1,
        "next_retry_at": retry_at.isoformat(),
        "last_error": str(error_message or "unknown_error").strip()[:500],
    }
    return retry_at


def _mark_todo_done(todo_state: dict[str, dict[str, Any]], key: str) -> None:
    todo_state[key] = {
        "status": "done",
        "attempts": 0,
        "next_retry_at": None,
        "last_error": None,
    }


def _row_holds_lease(row: Mapping[str, Any]) -> bool:
    """Return True while the claimed ledger row still holds an active lease."""
    return row.get("lease_expires_at") is not None


class MemberRemovalWorker:
    """Per-worker background loop advancing decoupled durable member-removal todos."""

    _instance: MemberRemovalWorker | None = None

    def __init__(
        self,
        *,
        worker_id: str | None = None,
        supported_modes: Sequence[str] = member_removals_db.SUPPORTED_STEP2B_MODES,
        supported_phases: Sequence[str] = member_removals_db.SUPPORTED_STEP2D_PHASES,
        poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
        lease_seconds: int = DEFAULT_LEASE_SECONDS,
        stop_attempts: int = _STOP_ATTEMPTS,
        stop_retry_s: float = _STOP_RETRY_S,
    ) -> None:
        self.worker_id: str = str(worker_id or _default_worker_id()).strip()
        self.supported_modes: tuple[str, ...] = tuple(
            str(m).strip().lower() for m in supported_modes if str(m or "").strip()
        )
        self.supported_phases: tuple[str, ...] = tuple(
            str(p).strip().lower() for p in supported_phases if str(p or "").strip()
        )
        self.poll_interval_s: float = max(0.05, float(poll_interval_s))
        self.lease_seconds: int = max(1, int(lease_seconds))
        self._stop_attempts: int = max(1, int(stop_attempts))
        self._stop_retry_s: float = max(0.0, float(stop_retry_s))

        self._loop_task: asyncio.Task[None] | None = None
        self._stop_event: asyncio.Event = asyncio.Event()
        self._wake_event: asyncio.Event = asyncio.Event()
        self._warned_missing_table: bool = False

    @classmethod
    def get_instance(cls) -> MemberRemovalWorker:
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    @classmethod
    def reset_instance(cls) -> None:
        cls._instance = None

    # ---------------------------------------------------------------- lifecycle

    def start(self) -> asyncio.Task[None] | None:
        """Start the background loop (idempotent; inert when Dalton is disabled)."""
        if not is_dalton_enabled():
            return None
        if self._loop_task is not None and not self._loop_task.done():
            return self._loop_task
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        self._loop_task = asyncio.create_task(
            self._loop(),
            name="dalton-member-removal-worker",
        )
        logger.info(
            "%s started worker_id=%s modes=%s poll_interval_s=%.1f",
            _LOG,
            self.worker_id,
            ",".join(self.supported_modes),
            self.poll_interval_s,
        )
        return self._loop_task

    async def stop(self) -> None:
        """Gracefully stop the background loop."""
        task = self._loop_task
        if task is None:
            return
        self._stop_event.set()
        self._wake_event.set()
        try:
            await asyncio.wait_for(task, timeout=DEFAULT_STOP_GRACE_S)
        except TimeoutError:
            await cancel_and_join(task)
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.warning("%s loop ended with error at shutdown", _LOG, exc_info=True)
        self._loop_task = None
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()

    def wake(self) -> None:
        """Signal the idle worker loop to scan immediately."""
        self._wake_event.set()

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            self._wake_event.clear()
            try:
                await self.drain_due()
            except asyncio.CancelledError:
                raise
            except pg_errors.UndefinedTable:
                if not self._warned_missing_table:
                    logger.warning(
                        "%s dalton_member_removals table not found; waiting for migration",
                        _LOG,
                    )
                    self._warned_missing_table = True
            except Exception:
                logger.warning("%s scan pass failed", _LOG, exc_info=True)

            if self._stop_event.is_set():
                return
            try:
                await asyncio.wait_for(
                    self._wake_event.wait(),
                    timeout=self.poll_interval_s,
                )
            except TimeoutError:
                pass

    # -------------------------------------------------------------- processing

    async def drain_due(self, *, max_rows: int = DEFAULT_DRAIN_BATCH_LIMIT) -> int:
        """Claim and process due ledger rows until none remain (up to ``max_rows``)."""
        handled = 0
        for _ in range(max(1, int(max_rows))):
            if self._stop_event.is_set():
                break
            outcome = await self.process_one()
            if outcome is None:
                break
            handled += 1
        return handled

    async def process_one(self) -> RowOutcome | None:
        """Claim a single due row and advance its durable todos or 30-day purge; returns ``None`` if idle."""
        row = await member_removals_db.claim_next_member_removal(
            worker_id=self.worker_id,
            supported_modes=self.supported_modes,
            supported_phases=self.supported_phases,
            lease_seconds=self.lease_seconds,
        )
        if (
            row is None
            and "trash_30d" in self.supported_modes
            and "purging" in self.supported_phases
        ):
            row = await claim_next_member_purge(
                worker_id=self.worker_id,
                lease_seconds=self.lease_seconds,
            )
        if row is None:
            row = await member_transfer.claim_next_member_transfer(
                worker_id=self.worker_id,
                lease_seconds=self.lease_seconds,
            )
        if row is None:
            return None
        return await self.process_claimed_row(row)

    async def _renew_lease_or_raise(self, row: dict[str, Any]) -> None:
        ok = await member_removals_db.renew_member_removal_lease(
            removal_id=str(row["removal_id"]),
            expected_attempt_gen=int(row["attempt_gen"]),
            expected_phase=str(row["phase"]),
            expected_step=str(row["step"]),
            lease_seconds=self.lease_seconds,
        )
        if not ok:
            raise LeaseLostError(
                f"lease lost on removal_id={row['removal_id']} "
                f"attempt_gen={row['attempt_gen']} phase={row['phase']} step={row['step']}"
            )

    async def _check_lease_live(self, row: dict[str, Any]) -> bool:
        try:
            return await member_removals_db.renew_member_removal_lease(
                removal_id=str(row["removal_id"]),
                expected_attempt_gen=int(row["attempt_gen"]),
                expected_phase=str(row["phase"]),
                expected_step=str(row["step"]),
                lease_seconds=self.lease_seconds,
            )
        except Exception:
            logger.warning(
                "%s lease check failed for removal_id=%s",
                _LOG,
                row.get("removal_id"),
                exc_info=True,
            )
            return False

    async def _settle_member_data_tokens(
        self,
        target_user_id: str,
        *,
        on_computer_step: Callable[[], Awaitable[None]] | None = None,
    ) -> int:
        """Settle unexpired own + shared computer data token revocations for ``target_user_id``.

        Calls ``on_computer_step`` between computers (and after the last) so an
        active lease is renewed per computer and lost leases stop the loop immediately.
        """
        if not data_tokens.configured():
            return 0
        owed_rows = await member_removals_db.list_owed_data_token_revocations_for_member(
            target_user_id
        )
        settled = 0
        for orow in owed_rows:
            if self._stop_event.is_set():
                break
            computer_id = str(orow.get("computer_id") or "").strip()
            if not computer_id:
                continue
            revocation = computer_data_tokens_db.Revocation(
                computer_id=computer_id,
                users=(target_user_id,),
                generation=int(orow.get("generation") or 0),
            )
            answer = await data_tokens.settle(revocation)
            if on_computer_step is not None:
                await on_computer_step()
            if answer == "unreachable":
                raise RuntimeError(
                    f"data token revocation unreachable for computer={computer_id}"
                )
            if answer == "refused":
                logger.warning(
                    "%s platform refused data token revocation computer=%s user=%s",
                    _LOG,
                    computer_id,
                    target_user_id,
                )
            settled += 1
        return settled

    async def _inspect_member_integrations(self, target_user_id: str) -> dict[str, Any]:
        """Inspect pending third-party OAuth revocations delegated to ``run_integration_revoke_retry_loop``.

        Never invokes ``process_revoke()`` synchronously and never gates ``runtime_stopped``
        or other independent todos.
        """
        active_ledgers = await user_integrations_db.list_user_purge_ledgers(
            target_user_id,
            active_only=True,
        )
        pending_ids = [
            entry.purge_id
            for entry in active_ledgers
            if entry.remote_revoke_status
            in (RemoteRevokeStatus.PENDING, RemoteRevokeStatus.FAILED_RETRYABLE)
        ]
        return {
            "status": "delegated_to_revoke_loop" if pending_ids else "done",
            "pending_count": len(pending_ids),
        }

    async def _run_runtime_stop_todo(
        self,
        row: dict[str, Any],
        *,
        todo_state: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        """Execute runtime stop and durable quiescence check, then commit ``runtime_stopped=TRUE``."""
        target_user_id = str(row["target_user_id"])
        await self._renew_lease_or_raise(row)

        stop_report = await stop_removed_member_work(
            target_user_id,
            still_active=lambda: self._check_lease_live(row),
            stop_attempts=self._stop_attempts,
            stop_retry_s=self._stop_retry_s,
        )
        if stop_report.aborted:
            raise LeaseLostError(
                f"runtime stop aborted because lease/state changed for removal_id={row['removal_id']}"
            )
        if not stop_report.settled:
            raise RuntimeError(stop_report.pending_summary())

        next_state = dict(todo_state)
        _mark_todo_done(next_state, "runtime_stop")
        updated = await member_removals_db.commit_member_removal_todo(
            removal_id=str(row["removal_id"]),
            expected_attempt_gen=int(row["attempt_gen"]),
            expected_phase=str(row["phase"]),
            expected_step=str(row["step"]),
            runtime_stopped=True,
            summary_patch={"todo_state": next_state},
            lease_seconds=self.lease_seconds,
        )
        if updated is None:
            raise LeaseLostError(
                f"fenced out committing runtime_stopped for removal_id={row['removal_id']}"
            )
        todo_state.clear()
        todo_state.update(next_state)
        return updated

    async def _run_coverage_unbind_todo(
        self,
        row: dict[str, Any],
        *,
        todo_state: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        """Unbind active coverage units in an independent transaction with atomic fenced ledger commit."""
        removal_id = str(row["removal_id"])
        target_user_id = str(row["target_user_id"])
        actor_user_id = str(row["actor_user_id"])

        next_state = dict(todo_state)
        _mark_todo_done(next_state, "coverage_unbind")

        async with get_db_connection() as conn:
            async with conn.transaction():
                await conn.execute("SET LOCAL lock_timeout = '5s'")
                snapshots = await coverage_units_db.unbind_member_coverage_units_for_removal(
                    target_user_id=target_user_id,
                    actor_user_id=actor_user_id,
                    conn=conn,
                )
                updated = await member_removals_db.commit_member_removal_todo(
                    removal_id=removal_id,
                    expected_attempt_gen=int(row["attempt_gen"]),
                    expected_phase=str(row["phase"]),
                    expected_step=str(row["step"]),
                    coverage_unbound=True,
                    summary_patch={
                        "unbound_coverage_units": snapshots,
                        "todo_state": next_state,
                    },
                    lease_seconds=self.lease_seconds,
                    conn=conn,
                )
                if updated is None:
                    # Raising inside conn.transaction() rolls back all coverage unit writes.
                    raise LeaseLostError(
                        f"fenced out committing coverage_unbound for removal_id={removal_id}"
                    )
                todo_state.clear()
                todo_state.update(next_state)
                return updated

    async def _run_coverage_restore_todo(
        self,
        row: dict[str, Any],
        *,
        todo_state: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        """Restore unbound active coverage units in an independent transaction with atomic fenced ledger commit."""
        removal_id = str(row["removal_id"])
        target_user_id = str(row["target_user_id"])
        summary = row.get("summary_json")
        raw_snapshots = (
            summary.get("unbound_coverage_units")
            if isinstance(summary, Mapping)
            else None
        )
        snapshots = list(raw_snapshots) if isinstance(raw_snapshots, list) else []

        next_state = dict(todo_state)
        _mark_todo_done(next_state, "coverage_restore")

        async with get_db_connection() as conn:
            async with conn.transaction():
                await conn.execute("SET LOCAL lock_timeout = '5s'")
                await acquire_catalog_shared_lock(conn)
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(%s)",
                    (account_advisory_lock_key(target_user_id),),
                )
                active_phase = await member_removals_db.get_active_removal_phase(
                    target_user_id, conn=conn
                )
                if active_phase is not None:
                    logger.info(
                        "%s skipping stale coverage_restore for removal_id=%s user=%s: "
                        "superseded by newer active removal phase=%s",
                        _LOG,
                        removal_id,
                        target_user_id,
                        active_phase,
                    )
                elif snapshots:
                    await coverage_units_db.restore_member_coverage_units_from_snapshot(
                        snapshots=snapshots,
                        conn=conn,
                    )
                updated = await member_removals_db.commit_member_removal_todo(
                    removal_id=removal_id,
                    expected_attempt_gen=int(row["attempt_gen"]),
                    expected_phase=str(row["phase"]),
                    expected_step=str(row["step"]),
                    coverage_restored=True,
                    summary_patch={"todo_state": next_state},
                    lease_seconds=self.lease_seconds,
                    conn=conn,
                )
                if updated is None:
                    # Raising inside conn.transaction() rolls back all coverage unit writes.
                    raise LeaseLostError(
                        f"fenced out committing coverage_restored for removal_id={removal_id}"
                    )
                todo_state.clear()
                todo_state.update(next_state)
                return updated

    async def _run_supabase_sync_todo(
        self,
        row: dict[str, Any],
        *,
        todo_state: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        """Converge Supabase Auth ban/unban state serialized per target user via advisory lock."""
        removal_id = str(row["removal_id"])
        target_user_id = str(row["target_user_id"])
        expected_gen = int(row["attempt_gen"])
        expected_phase = str(row["phase"])
        expected_step = str(row["step"])

        next_state = dict(todo_state)
        _mark_todo_done(next_state, "supabase_sync")

        if not is_supabase_admin_mode():
            updated = await member_removals_db.commit_member_removal_todo(
                removal_id=removal_id,
                expected_attempt_gen=expected_gen,
                expected_phase=expected_phase,
                expected_step=expected_step,
                supabase_synced=True,
                summary_patch={"todo_state": next_state},
                lease_seconds=self.lease_seconds,
            )
            if updated is None:
                raise LeaseLostError(
                    f"fenced out committing local supabase_synced for removal_id={removal_id}"
                )
            todo_state.clear()
            todo_state.update(next_state)
            return updated

        async with get_db_connection() as conn:
            async with conn.transaction():
                await conn.execute("SET LOCAL lock_timeout = '5s'")
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext('dalton_supabase_sync:' || %s))",
                    (target_user_id,),
                )
                # Plain SELECT (no FOR UPDATE) so an admin restore can always commit
                # immediately even while a slow Supabase Admin API HTTP call is in flight.
                async with conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute(
                        """
                        SELECT phase,
                               step,
                               attempt_gen,
                               supabase_synced,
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
                    or str(fresh.get("phase") or "") != expected_phase
                    or str(fresh.get("step") or "") != expected_step
                    or not bool(fresh.get("lease_live"))
                ):
                    raise LeaseLostError(
                        f"superseded before Supabase sync for removal_id={removal_id}"
                    )

                if expected_phase in ("sealed", "trashed", "transferring"):
                    await ban_supabase_user(target_user_id)
                elif expected_phase == "restored":
                    active_phase = await member_removals_db.get_active_removal_phase(
                        target_user_id, conn=conn
                    )
                    if active_phase is not None:
                        logger.info(
                            "%s skipping stale supabase unban for removal_id=%s user=%s: "
                            "superseded by newer active removal phase=%s",
                            _LOG,
                            removal_id,
                            target_user_id,
                            active_phase,
                        )
                    else:
                        await unban_supabase_user(target_user_id)
                else:
                    raise LeaseLostError(
                        f"unsupported phase {expected_phase!r} for Supabase sync on removal_id={removal_id}"
                    )

                updated = await member_removals_db.commit_member_removal_todo(
                    removal_id=removal_id,
                    expected_attempt_gen=expected_gen,
                    expected_phase=expected_phase,
                    expected_step=expected_step,
                    supabase_synced=True,
                    summary_patch={"todo_state": next_state},
                    lease_seconds=self.lease_seconds,
                    conn=conn,
                )
                if updated is None:
                    raise LeaseLostError(
                        f"fenced out committing supabase_synced for removal_id={removal_id}"
                    )
                todo_state.clear()
                todo_state.update(next_state)
                return updated

    async def process_claimed_row(self, row: dict[str, Any]) -> RowOutcome:
        """Advance every due independent Step 2b todo on an already-claimed ledger row.

        Required todos (``coverage_unbind``, ``supabase_sync``, ``runtime_stop``)
        always run BEFORE optional ``data_tokens`` settlement so slow or refused
        per-computer token revocations can never starve required todos or exhaust
        their lease. The lease is renewed after every processed todo and between
        each computer during token settlement; if renewal fails, this pass stops
        immediately while already-committed todos remain durably persisted.
        """
        current = dict(row)
        removal_id = str(current["removal_id"])
        target_user_id = str(current["target_user_id"])
        claim_utc = _as_utc(current.get("updated_at")) or datetime.now(timezone.utc)
        start_mono = time.monotonic()
        todo_state = _load_todo_state(current)

        def _now_utc() -> datetime:
            elapsed = timedelta(seconds=int(max(0.0, time.monotonic() - start_mono)))
            est = claim_utc + elapsed
            row_ts = _as_utc(current.get("updated_at"))
            return max(est, row_ts) if row_ts is not None else est

        async def _renew_if_holding_lease() -> None:
            if _row_holds_lease(current):
                await self._renew_lease_or_raise(current)

        had_failure = False
        failure_errors: list[str] = []

        try:
            phase = str(current.get("phase") or "").strip().lower()
            mode = str(current.get("mode") or "").strip().lower()
            if phase == "transferring" and mode == "transfer_to_admin":
                return await member_transfer.run_member_transfer_row(
                    current,
                    lease_seconds=self.lease_seconds,
                    stop_attempts=self._stop_attempts,
                    stop_retry_s=self._stop_retry_s,
                    stop_event=self._stop_event,
                )
            if mode not in self.supported_modes or phase not in self.supported_phases:
                raise LeaseLostError(
                    f"claimed unsupported mode/phase ({mode!r}/{phase!r}) on removal_id={removal_id}"
                )

            if phase == "purging":
                return await run_member_purge_row(
                    current,
                    lease_seconds=self.lease_seconds,
                    stop_attempts=self._stop_attempts,
                    stop_retry_s=self._stop_retry_s,
                    stop_event=self._stop_event,
                )

            # Fast local observation of third-party OAuth revocations (owned by run_integration_revoke_retry_loop).
            if phase in ("sealed", "trashed"):
                try:
                    todo_state["integrations"] = await self._inspect_member_integrations(
                        target_user_id
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning(
                        "%s inspecting integration revokes failed removal_id=%s: %s",
                        _LOG,
                        removal_id,
                        _format_error_message(exc),
                    )

            # Required todo 1: coverage unit unbind (trash_30d, independent DB transaction).
            if (
                phase == "trashed"
                and mode == "trash_30d"
                and not bool(current.get("coverage_unbound"))
            ):
                cov_due, _ = _is_todo_due(todo_state, "coverage_unbind", _now_utc())
                if cov_due:
                    try:
                        current = await self._run_coverage_unbind_todo(
                            current, todo_state=todo_state
                        )
                    except (LeaseLostError, asyncio.CancelledError):
                        raise
                    except Exception as exc:
                        err_msg = _format_error_message(exc)
                        logger.warning(
                            "%s coverage_unbind failed removal_id=%s: %s",
                            _LOG,
                            removal_id,
                            err_msg,
                        )
                        _record_todo_failure(todo_state, "coverage_unbind", err_msg, _now_utc())
                        had_failure = True
                        failure_errors.append(f"coverage_unbind: {err_msg}")
                    await _renew_if_holding_lease()

            # Required todo 1b: durable fallback for coverage unit restoration (restored rows).
            if phase == "restored" and not bool(current.get("coverage_restored")):
                cov_restore_due, _ = _is_todo_due(
                    todo_state, "coverage_restore", _now_utc()
                )
                if cov_restore_due:
                    try:
                        current = await self._run_coverage_restore_todo(
                            current, todo_state=todo_state
                        )
                    except (LeaseLostError, asyncio.CancelledError):
                        raise
                    except Exception as exc:
                        err_msg = _format_error_message(exc)
                        logger.warning(
                            "%s coverage_restore failed removal_id=%s: %s",
                            _LOG,
                            removal_id,
                            err_msg,
                        )
                        _record_todo_failure(
                            todo_state, "coverage_restore", err_msg, _now_utc()
                        )
                        had_failure = True
                        failure_errors.append(f"coverage_restore: {err_msg}")
                    await _renew_if_holding_lease()

            # Required todo 2: Supabase ban / unban convergence (never blocked by runtime_stop or OAuth).
            if not bool(current.get("supabase_synced")):
                sb_due, _ = _is_todo_due(todo_state, "supabase_sync", _now_utc())
                if sb_due:
                    try:
                        current = await self._run_supabase_sync_todo(
                            current, todo_state=todo_state
                        )
                    except (LeaseLostError, asyncio.CancelledError):
                        raise
                    except Exception as exc:
                        err_msg = _format_error_message(exc)
                        logger.warning(
                            "%s supabase_sync failed removal_id=%s: %s",
                            _LOG,
                            removal_id,
                            err_msg,
                        )
                        _record_todo_failure(todo_state, "supabase_sync", err_msg, _now_utc())
                        had_failure = True
                        failure_errors.append(f"supabase_sync: {err_msg}")
                    await _renew_if_holding_lease()

            # Required todo 3: runtime stop & durable quiescence verification.
            if phase in ("sealed", "trashed") and not bool(current.get("runtime_stopped")):
                rt_due, _ = _is_todo_due(todo_state, "runtime_stop", _now_utc())
                if rt_due:
                    try:
                        current = await self._run_runtime_stop_todo(
                            current, todo_state=todo_state
                        )
                    except (LeaseLostError, asyncio.CancelledError):
                        raise
                    except Exception as exc:
                        err_msg = _format_error_message(exc)
                        logger.warning(
                            "%s runtime_stop pending/failed removal_id=%s: %s",
                            _LOG,
                            removal_id,
                            err_msg,
                        )
                        _record_todo_failure(todo_state, "runtime_stop", err_msg, _now_utc())
                        had_failure = True
                        failure_errors.append(f"runtime_stop: {err_msg}")
                    await _renew_if_holding_lease()

            # Optional todo (runs AFTER all required todos): best-effort immediate
            # market-data token settlement with per-computer lease renewal.
            # (DataTokenSweeper independently retries durable tombstones on computer_data_tokens.)
            if (
                phase in ("sealed", "trashed")
                and (todo_state.get("data_tokens") or {}).get("status") != "done"
            ):
                dt_due, _ = _is_todo_due(todo_state, "data_tokens", _now_utc())
                if dt_due:
                    try:
                        await self._settle_member_data_tokens(
                            target_user_id,
                            on_computer_step=(
                                _renew_if_holding_lease if _row_holds_lease(current) else None
                            ),
                        )
                        # A shutdown cuts the per-computer loop short; leave the todo open.
                        if not self._stop_event.is_set():
                            _mark_todo_done(todo_state, "data_tokens")
                    except (LeaseLostError, asyncio.CancelledError):
                        raise
                    except Exception as exc:
                        err_msg = _format_error_message(exc)
                        logger.warning(
                            "%s data token settlement deferred removal_id=%s (sweeper will retry): %s",
                            _LOG,
                            removal_id,
                            err_msg,
                        )
                        _record_todo_failure(todo_state, "data_tokens", err_msg, _now_utc())
                    await _renew_if_holding_lease()

            # Determine if any required boolean todo still remains incomplete on this row.
            pending_todo_keys: list[str] = []
            if phase in ("sealed", "trashed"):
                if not bool(current.get("runtime_stopped")):
                    pending_todo_keys.append("runtime_stop")
                if mode == "trash_30d" and not bool(current.get("coverage_unbound")):
                    pending_todo_keys.append("coverage_unbind")
                if not bool(current.get("supabase_synced")):
                    pending_todo_keys.append("supabase_sync")
            elif phase == "restored":
                if not bool(current.get("coverage_restored")):
                    pending_todo_keys.append("coverage_restore")
                if not bool(current.get("supabase_synced")):
                    pending_todo_keys.append("supabase_sync")

            if not pending_todo_keys:
                return "processed"

            # Release lease and schedule next retry at the earliest incomplete todo's
            # exact absolute deadline (never a relative interval shifted by writeback time).
            retry_deadlines: list[datetime] = []
            for key in pending_todo_keys:
                retry_at = _as_utc((todo_state.get(key) or {}).get("next_retry_at"))
                if retry_at is not None:
                    retry_deadlines.append(retry_at)
            if retry_deadlines:
                next_retry_at = min(retry_deadlines)
            else:
                next_retry_at = _now_utc() + timedelta(
                    seconds=compute_removal_backoff_seconds(
                        int(current.get("attempt_count") or 0)
                    )
                )

            combined_err = "; ".join(failure_errors)[:500] if failure_errors else None
            updated = await member_removals_db.record_member_removal_failure(
                removal_id=removal_id,
                expected_attempt_gen=int(current["attempt_gen"]),
                expected_phase=str(current["phase"]),
                expected_step=str(current["step"]),
                error_message=combined_err,
                next_retry_at=next_retry_at,
                summary_patch={"todo_state": todo_state},
                increment_attempt=had_failure,
            )
            if updated is None:
                raise LeaseLostError(
                    f"fenced out recording failure/deferral for removal_id={removal_id}"
                )
            return "failed" if had_failure else "processed"

        except LeaseLostError as exc:
            logger.info("%s standing down: %s", _LOG, exc)
            return "lease_lost"
        except asyncio.CancelledError:
            raise


__all__ = [
    "DEFAULT_BACKOFF_BASE_SECONDS",
    "DEFAULT_BACKOFF_MAX_SECONDS",
    "DEFAULT_DRAIN_BATCH_LIMIT",
    "DEFAULT_LEASE_SECONDS",
    "DEFAULT_POLL_INTERVAL_S",
    "LeaseLostError",
    "MemberRemovalWorker",
    "RowOutcome",
    "compute_removal_backoff_seconds",
]
