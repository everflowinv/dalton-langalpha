"""Internal member transfer (``transfer_to_admin``), first half: Lane 245 Step 4c.

Claims ``phase = 'transferring'`` rows (which ``claim_next_member_removal`` never
selects) under the same generational lease as the other removal work, and drives
the first two steps of ``docs/dalton/design/member-removal.md`` §3.3:

1. ``stop_and_backup`` — stops the member's computers, which backs their files
   up, and confirms nothing of theirs still runs. A machine of the member's own
   that does not answer would be settled as stopped with no backup, so while one
   with backups on is running and unreachable the step waits under the usual
   retry backoff for it to come back (Phase 1 keeps the member's SSH key and
   tunnels for a transfer so it can still log in then). Each computer's backup
   state is written to the row as its stop starts (``pending``, with a lease long
   enough for the whole stop) and ends (``complete``, ``missing``, or ``unknown``
   when the stop reported no skipped count). The step moves on only when every
   recorded computer is ``complete`` (or keeps no backups): a stopped computer's
   backup cannot be redone by a retry, so the row is kept at ``stop_and_backup``
   with ``kept:backup_missing`` for an admin to resolve. Computers not yet stopped
   keep the usual short retry backoff.
2. ``copy_ws_blobs`` — copies every blob the member's workspaces point at (loose
   files and pack chunks) to the recipient's key with ``store_blob_by_copy``,
   using ``workspace_file_blobs.byte_len``; a digest the recipient already holds
   is skipped, so a rerun copies nothing twice.

Before every step the recipient is checked again: an admin who has since been
removed or demoted stops the transfer with the member's assets untouched. Nothing
here changes ownership; the row then waits at ``transfer_db`` (Step 4d).
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Literal

from harness.core.sandbox.providers import MACHINE_KINDS
from src.dalton.database import member_removals as member_removals_db
from src.dalton.database import member_transfer_sql as transfer_sql
from src.dalton.services.member_purge import compute_purge_backoff_seconds
from src.dalton.services.member_runtime_stop import (
    _STOP_ATTEMPTS,
    _STOP_RETRY_S,
    ComputerStopWatch,
    stop_removed_member_work,
)
from src.server.database.blob_keys import blob_key
from src.server.database.workspace_file_blobs import store_blob_by_copy

logger = logging.getLogger(__name__)

_LOG = "[MemberTransfer]"

DEFAULT_TRANSFER_LEASE_SECONDS: int = 120
COPY_BATCH_SIZE: int = 200
# How long a row waits that only a later step (transfer_db, Step 4d) or an admin can move on.
PARKED_RETRY_SECONDS: int = 3600

# summary_json key holding each stopped computer's backup state, written as each stop ends.
BACKUP_STATE_KEY: str = "transfer_backup"
# ``complete``: the stop's backup covered every workspace; ``backup_off``: its owner keeps
# no backups there. Anything else (``pending``, ``missing``, ``unknown``) holds the step.
_RESOLVED_BACKUP_STATES: frozenset[str] = frozenset({"complete", "backup_off"})

TransferOutcome = Literal["processed", "lease_lost", "failed"]

_LIVE_COMPUTER_STATUSES: frozenset[str] = frozenset({"running", "starting", "stopping"})


class TransferLeaseLostError(RuntimeError):
    """Raised when this worker no longer holds the row's generation, step or lease."""


class RecipientInvalidError(RuntimeError):
    """The admin receiving the assets is no longer an active admin."""


class BackupMissingError(RuntimeError):
    """A computer was stopped but its stop-time backup left workspaces behind."""

    def __init__(self, states: Mapping[str, str]) -> None:
        self.states = dict(states)
        listed = ",".join(f"{cid}={st}" for cid, st in sorted(self.states.items()))
        super().__init__(
            f"kept:backup_missing computers={listed}: stopped without a confirmed complete "
            "file backup, which no retry can redo; an admin must back these up (or accept the "
            f"loss) and set their entries in summary_json.{BACKUP_STATE_KEY} to 'complete' "
            "before the transfer continues"
        )


class _StoppedEarlyError(RuntimeError):
    """``stop_event`` interrupted the transfer between steps."""


def _format_error(exc: Exception) -> str:
    return f"{type(exc).__name__}: {exc}".strip()[:500]


async def _renew_or_raise(row: Mapping[str, Any], *, lease_seconds: int) -> None:
    ok = await member_removals_db.renew_member_removal_lease(
        removal_id=str(row["removal_id"]),
        expected_attempt_gen=int(row["attempt_gen"]),
        expected_phase="transferring",
        expected_step=str(row["step"]),
        lease_seconds=lease_seconds,
    )
    if not ok:
        raise TransferLeaseLostError(
            f"lease lost on removal_id={row['removal_id']} "
            f"attempt_gen={row['attempt_gen']} step={row['step']}"
        )


async def _lease_live(row: Mapping[str, Any], *, lease_seconds: int) -> bool:
    try:
        await _renew_or_raise(row, lease_seconds=lease_seconds)
        return True
    except TransferLeaseLostError:
        return False
    except Exception:
        logger.warning(
            "%s lease check failed for removal_id=%s",
            _LOG,
            row.get("removal_id"),
            exc_info=True,
        )
        return False


async def claim_next_member_transfer(
    *,
    worker_id: str,
    lease_seconds: int = DEFAULT_TRANSFER_LEASE_SECONDS,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Claim one due ``transferring`` row; ``None`` when there is none."""
    return await transfer_sql.claim_due_transferring_member_removal(
        worker_id=worker_id,
        lease_seconds=lease_seconds,
        conn=conn,
    )


async def _require_recipient(row: Mapping[str, Any]) -> None:
    actor = str(row.get("actor_user_id") or "")
    if not await transfer_sql.recipient_is_active_admin(actor):
        raise RecipientInvalidError(
            f"recipient {actor} is no longer an active admin; transfer halted, source assets kept"
        )


# ---------------------------------------------------------------------------
# Step 1: stop_and_backup
# ---------------------------------------------------------------------------


async def _unreachable_own_machines(
    target_uid: str,
    renew: Callable[[], Awaitable[None]],
) -> list[str]:
    """Running machines of the member's own, with backups on, that do not answer now.

    Each probe can take its full timeout, so the lease is renewed before every one.
    """
    from src.server.database.computer import get_computers_for_user
    from src.server.services.computer_manager import ComputerManager

    candidates = [
        c
        for c in await get_computers_for_user(target_uid)
        if c.get("kind") in MACHINE_KINDS
        and str(c.get("status") or "").lower() in _LIVE_COMPUTER_STATUSES
        and c.get("files_backup", True) is not False
        and c.get("provider_ref")
    ]
    if not candidates:
        return []
    manager = ComputerManager.get_instance()
    offline: list[str] = []
    for c in candidates:
        await renew()
        binding = manager._binding_from_computer("", c)
        if await manager._owner_machine_state(binding) is None:
            offline.append(str(c["computer_id"]))
    return offline


async def _backup_off_computers(target_uid: str) -> set[str]:
    """Computers whose owner turned file backups off: their last backup is what is kept."""
    from src.server.database.computer import get_computers_for_user

    return {
        str(c["computer_id"])
        for c in await get_computers_for_user(target_uid)
        if c.get("files_backup", True) is False
    }


def _stop_lease_seconds(lease_seconds: int) -> int:
    """A lease long enough for one computer's whole stop, its backup included."""
    from src.server.services.computer_manager._lifecycle import _effective_stop_deadline_s

    return max(int(lease_seconds), math.ceil(_effective_stop_deadline_s()) + 60)


async def _step_stop_and_backup(
    row: dict[str, Any],
    *,
    lease_seconds: int,
    stop_attempts: int,
    stop_retry_s: float,
) -> dict[str, Any]:
    target_uid = str(row["target_user_id"])
    removal_id = str(row["removal_id"])
    gen = int(row["attempt_gen"])
    stop_lease_s = _stop_lease_seconds(lease_seconds)

    async def _renew() -> None:
        await _renew_or_raise(row, lease_seconds=lease_seconds)

    offline = await _unreachable_own_machines(target_uid, _renew)
    if offline:
        raise RuntimeError(
            "waiting for the member's own machine to come back for its backup: "
            + ", ".join(offline)
        )
    backup_off = await _backup_off_computers(target_uid)

    summary = row.get("summary_json")
    earlier = summary.get(BACKUP_STATE_KEY) if isinstance(summary, Mapping) else None
    records: dict[str, str] = dict(earlier) if isinstance(earlier, Mapping) else {}

    async def _record(computer_id: str, state: str) -> bool:
        # Each write also extends the lease to cover the stop that follows it.
        try:
            ok = await transfer_sql.record_transfer_computer_backup(
                removal_id=removal_id,
                expected_attempt_gen=gen,
                computer_id=computer_id,
                state=state,
                lease_seconds=stop_lease_s,
            )
        except Exception:
            logger.warning("%s recording backup state failed", _LOG, exc_info=True)
            return False
        if ok:
            records[computer_id] = state
        return ok

    async def _after(computer_id: str, result: str) -> bool:
        return await _record(computer_id, "backup_off" if computer_id in backup_off else result)

    report = await stop_removed_member_work(
        target_uid,
        still_active=lambda: _lease_live(row, lease_seconds=stop_lease_s),
        stop_attempts=stop_attempts,
        stop_retry_s=stop_retry_s,
        watch=ComputerStopWatch(
            before=lambda cid: _record(cid, "pending"),
            after=_after,
        ),
    )
    if report.aborted:
        raise TransferLeaseLostError(
            f"runtime stop aborted because lease/state changed for removal_id={removal_id}"
        )
    # Computers not yet stopped retry under the usual short backoff first.
    if not report.settled:
        raise RuntimeError(report.pending_summary())
    # A computer whose backup is missing or unknown is stopped by now, and no later pass
    # stops it again to redo the backup, so only an admin can let the transfer on.
    unresolved = {
        cid: state
        for cid, state in records.items()
        if state not in _RESOLVED_BACKUP_STATES
    }
    if unresolved:
        raise BackupMissingError(unresolved)

    updated = await transfer_sql.advance_member_transfer_step(
        removal_id=str(row["removal_id"]),
        expected_attempt_gen=int(row["attempt_gen"]),
        expected_step="stop_and_backup",
        next_step="copy_ws_blobs",
        runtime_stopped=True,
        summary_patch={
            "transfer_stop": {
                "stopped_computers": report.stopped_computers,
                "cancelled_turns": report.cancelled_turns,
                "cancelled_tasks": report.cancelled_tasks,
                "stopped_commands": report.stopped_commands,
            }
        },
        lease_seconds=lease_seconds,
    )
    if updated is None:
        raise TransferLeaseLostError(
            f"fenced out advancing stop_and_backup -> copy_ws_blobs removal_id={row['removal_id']}"
        )
    return updated


# ---------------------------------------------------------------------------
# Step 2: copy_ws_blobs
# ---------------------------------------------------------------------------


async def _step_copy_ws_blobs(
    row: dict[str, Any],
    *,
    lease_seconds: int,
    stop_event: asyncio.Event | None,
) -> dict[str, Any]:
    target_uid = str(row["target_user_id"])
    actor_uid = str(row["actor_user_id"])
    copied = 0
    copied_bytes = 0

    # Each copy is checked against the lease first, so a worker that lost the row to
    # another stops before it copies anything the new holder is also copying.
    await _renew_or_raise(row, lease_seconds=lease_seconds)
    while True:
        batch = await transfer_sql.list_uncopied_workspace_blobs(
            target_user_id=target_uid,
            actor_user_id=actor_uid,
            limit=COPY_BATCH_SIZE,
        )
        if not batch:
            break
        for sha256, byte_len in batch:
            await _renew_or_raise(row, lease_seconds=lease_seconds)
            await store_blob_by_copy(
                actor_uid, sha256, blob_key(target_uid, sha256), byte_len
            )
            copied += 1
            copied_bytes += byte_len
        if stop_event is not None and stop_event.is_set():
            raise _StoppedEarlyError("worker stopping during copy_ws_blobs")

    updated = await transfer_sql.advance_member_transfer_step(
        removal_id=str(row["removal_id"]),
        expected_attempt_gen=int(row["attempt_gen"]),
        expected_step="copy_ws_blobs",
        next_step="transfer_db",
        summary_patch={"transfer_blobs": {"copied": copied, "bytes": copied_bytes}},
        lease_seconds=lease_seconds,
    )
    if updated is None:
        raise TransferLeaseLostError(
            f"fenced out advancing copy_ws_blobs -> transfer_db removal_id={row['removal_id']}"
        )
    return updated


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------


async def _release(
    current: Mapping[str, Any],
    *,
    error_message: str | None,
    backoff_seconds: int,
    increment_attempt: bool,
) -> dict[str, Any] | None:
    return await member_removals_db.record_member_removal_failure(
        removal_id=str(current["removal_id"]),
        expected_attempt_gen=int(current["attempt_gen"]),
        expected_phase="transferring",
        expected_step=str(current["step"]),
        error_message=error_message,
        backoff_seconds=backoff_seconds,
        increment_attempt=increment_attempt,
    )


async def run_member_transfer_row(
    row: dict[str, Any],
    *,
    lease_seconds: int = DEFAULT_TRANSFER_LEASE_SECONDS,
    stop_attempts: int = _STOP_ATTEMPTS,
    stop_retry_s: float = _STOP_RETRY_S,
    stop_event: asyncio.Event | None = None,
) -> TransferOutcome:
    """Drive an already-claimed ``transferring`` row through ``stop_and_backup`` and
    ``copy_ws_blobs``; it then waits at ``transfer_db``."""
    current = dict(row)
    removal_id = str(current["removal_id"])
    mode = str(current.get("mode") or "").strip().lower()
    phase = str(current.get("phase") or "").strip().lower()
    if mode != "transfer_to_admin" or phase != "transferring":
        logger.warning(
            "%s refusing unsupported mode=%r phase=%r removal_id=%s",
            _LOG,
            mode,
            phase,
            removal_id,
        )
        return "lease_lost"

    try:
        while True:
            step = str(current.get("step") or "").strip().lower()
            if stop_event is not None and stop_event.is_set():
                raise _StoppedEarlyError("worker stopping between transfer steps")
            if step == "stop_and_backup":
                await _require_recipient(current)
                current = await _step_stop_and_backup(
                    current,
                    lease_seconds=lease_seconds,
                    stop_attempts=stop_attempts,
                    stop_retry_s=stop_retry_s,
                )
            elif step == "copy_ws_blobs":
                await _require_recipient(current)
                current = await _step_copy_ws_blobs(
                    current,
                    lease_seconds=lease_seconds,
                    stop_event=stop_event,
                )
            else:
                # transfer_db onwards arrives with Step 4d: park the row, no failure strike.
                updated = await _release(
                    current,
                    error_message=None,
                    backoff_seconds=PARKED_RETRY_SECONDS,
                    increment_attempt=False,
                )
                return "lease_lost" if updated is None else "processed"

    except TransferLeaseLostError as exc:
        logger.info("%s standing down: %s", _LOG, exc)
        return "lease_lost"
    except BackupMissingError as exc:
        logger.error("%s removal_id=%s %s", _LOG, removal_id, exc)
        updated = await _release(
            current,
            error_message=f"stop_and_backup: {exc}"[:500],
            backoff_seconds=PARKED_RETRY_SECONDS,
            increment_attempt=True,
        )
        return "lease_lost" if updated is None else "failed"
    except _StoppedEarlyError:
        try:
            await _release(
                current, error_message=None, backoff_seconds=1, increment_attempt=False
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
        log = logger.error if isinstance(exc, RecipientInvalidError) else logger.warning
        log(
            "%s step=%s failed removal_id=%s retry_in=%ds: %s",
            _LOG,
            failed_step,
            removal_id,
            delay_s,
            err_msg,
        )
        updated = await _release(
            current,
            error_message=err_msg,
            backoff_seconds=delay_s,
            increment_attempt=True,
        )
        if updated is None:
            return "lease_lost"
        return "failed"


__all__ = [
    "DEFAULT_TRANSFER_LEASE_SECONDS",
    "RecipientInvalidError",
    "TransferLeaseLostError",
    "TransferOutcome",
    "claim_next_member_transfer",
    "run_member_transfer_row",
]
