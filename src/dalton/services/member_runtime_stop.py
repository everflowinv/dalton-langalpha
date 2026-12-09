"""Runtime stop, durable quiescence check, and START/execution gates for removed members (Lane 245 Step 2b).

Unlike ``account_suspension.stop_account_work`` (which filters by ``started_before``
to protect a concurrent reinstatement), ``stop_removed_member_work`` cancels ALL
currently open turns, subagent tasks, and background commands of the removed member
with ``started_before=None`` — catching turns admitted after Phase 1 started and
before Phase 1 committed, as well as any execution skipped by Phase 1's
``SKIP LOCKED`` secondary scan (design §4 #8 & §10).

Quiescence is judged strictly by durable PostgreSQL state and confirmed preview
revocations:
- A background command with a stop mark whose ``command_runs.status`` is still
  ``'running'`` (awaiting ``CommandWatcher``) keeps ``settled=False`` until a
  subsequent pass observes zero ``'running'`` rows.
- A computer in ``'stopping'`` (including one left behind by a crashed worker)
  runs through ``ComputerManager.reconcile_stopping_computer()`` and keeps
  ``settled=False`` until PostgreSQL confirms no ``creating | starting | running
  | stopping`` computers remain.
- A failed Redis write from ``preview_capabilities.revoke()`` (returning ``False``)
  keeps ``settled=False`` so the worker retries until preview revocation succeeds.

Before every step (and before every computer stop retry), it re-checks
``still_active`` (by default a live uncached read of ``dalton_member_removals``) so
a restored member never has newly started work stopped.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from psycopg import errors as pg_errors
from psycopg.rows import dict_row

from src.dalton.company_identity import is_company_system_user
from src.dalton.services.member_removal_state import (
    MEMBER_REMOVAL_FORBIDDEN_DETAIL,
    is_user_access_revoked,
)
from src.dalton.settings import is_dalton_enabled
from src.server.database.pool import get_db_connection

logger = logging.getLogger(__name__)

_LOG = "[member_runtime_stop]"

_STOP_ATTEMPTS = 4
_STOP_RETRY_S = 15.0

_TRANSIENT_COMPUTER_STATUSES: frozenset[str] = frozenset(
    {"creating", "starting", "running", "stopping"}
)


BackupResult = str  # "complete" | "missing" | "unknown"


def stop_backup_result(result: Any) -> BackupResult:
    """What a stop said of its file backup: ``unknown`` unless it reported a skipped count."""
    if isinstance(result, dict) and result.get("backup_skipped_workspaces") is not None:
        return "missing" if int(result["backup_skipped_workspaces"]) > 0 else "complete"
    return "unknown"


@dataclass(frozen=True)
class ComputerStopWatch:
    """Called around each computer's stop, for a caller that must keep what each one did.

    ``before(computer_id)`` runs before every stop attempt and ``after(computer_id,
    backup_result)`` once the computer is stopped (``unknown`` for one a reconcile settled
    without a stop of ours). Either returning False aborts the pass.
    """

    before: Callable[[str], Awaitable[bool]]
    after: Callable[[str, BackupResult], Awaitable[bool]]


@dataclass
class RuntimeStopReport:
    """Summary of one ``stop_removed_member_work`` pass."""

    user_id: str
    skipped_executions: int = 0
    aborted_uploads: int = 0
    cancelled_turns: int = 0
    cancelled_tasks: int = 0
    stopped_commands: int = 0
    revoked_previews: int = 0
    failed_previews: list[str] = field(default_factory=list)
    stopped_computers: int = 0
    failed_computers: list[str] = field(default_factory=list)
    remaining_runs: int = 0
    remaining_tasks: int = 0
    remaining_commands: int = 0
    remaining_computers: int = 0
    errors: list[str] = field(default_factory=list)
    aborted: bool = False

    @property
    def settled(self) -> bool:
        """True iff every action succeeded AND durable DB state shows zero active work."""
        return (
            not self.aborted
            and not self.failed_previews
            and not self.failed_computers
            and not self.errors
            and self.remaining_runs == 0
            and self.remaining_tasks == 0
            and self.remaining_commands == 0
            and self.remaining_computers == 0
        )

    def pending_summary(self) -> str:
        """Human-readable summary of why ``settled`` is False."""
        parts: list[str] = list(self.errors)
        if self.failed_previews:
            parts.append(f"failed_previews={len(self.failed_previews)}")
        if self.failed_computers:
            parts.append(f"failed_computers={len(self.failed_computers)}")
        if self.remaining_runs:
            parts.append(f"remaining_runs={self.remaining_runs}")
        if self.remaining_tasks:
            parts.append(f"remaining_tasks={self.remaining_tasks}")
        if self.remaining_commands:
            parts.append(f"remaining_commands={self.remaining_commands}")
        if self.remaining_computers:
            parts.append(f"remaining_computers={self.remaining_computers}")
        return "; ".join(parts) or "runtime stop incomplete"


async def _skip_lingering_personal_executions(user_id: str) -> int:
    """Skip any pending/waiting personal automation executions left by Phase 1's SKIP LOCKED scan.

    Uses ``FOR UPDATE OF e SKIP LOCKED`` strictly on ``automation_executions`` (never
    acquires ``automations FOR UPDATE``) so it cannot deadlock with ``begin_execution_if_not_deleted``.
    """
    async with get_db_connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                WITH target AS (
                    SELECT e.automation_execution_id
                    FROM automation_executions e
                    JOIN automations a ON a.automation_id = e.automation_id
                    WHERE a.user_id = %s
                      AND a.scope <> 'company'
                      AND a.deleted_at IS NULL
                      AND e.status IN ('pending', 'waiting')
                    ORDER BY e.automation_execution_id ASC
                    FOR UPDATE OF e SKIP LOCKED
                )
                UPDATE automation_executions e
                SET status = 'skipped',
                    skip_reason = COALESCE(NULLIF(e.skip_reason, ''), 'member_removed'),
                    completed_at = COALESCE(e.completed_at, clock_timestamp()),
                    error_message = COALESCE(
                        NULLIF(e.error_message, ''),
                        'Skipped: member removed'
                    )
                FROM target
                WHERE e.automation_execution_id = target.automation_execution_id
                """,
                (user_id,),
            )
            return max(0, int(cur.rowcount or 0))


async def _abort_unfinished_uploads(user_id: str) -> int:
    """Mark in-flight ``uploading`` workspace file uploads as ``aborted`` so UploadSweeper reaps them."""
    try:
        async with get_db_connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    UPDATE workspace_file_uploads
                    SET state = 'aborted',
                        error = COALESCE(NULLIF(error, ''), 'member_removed'),
                        updated_at = NOW()
                    WHERE user_id = %s
                      AND state = 'uploading'
                      AND cleaned_at IS NULL
                    """,
                    (user_id,),
                )
                return max(0, int(cur.rowcount or 0))
    except pg_errors.UndefinedTable:
        return 0


async def _cancel_all_turns(user_id: str) -> int:
    """Cancel every in-progress turn for ``user_id`` without ``started_before`` filtering."""
    from src.server.database.runs.lifecycle import open_runs_of_user
    from src.server.services.cancel_dispatch import cancel_workflow

    runs = await open_runs_of_user(user_id, started_before=None)
    count = 0
    for run in runs:
        await cancel_workflow(
            str(run["conversation_thread_id"]),
            str(run["conversation_response_id"]),
            by="suspension",
        )
        count += 1
    return count


async def _cancel_all_tasks(user_id: str) -> int:
    """Cancel every in-progress subagent task for ``user_id`` without ``started_before`` filtering."""
    from src.server.database.runs.subagent_runs import open_task_runs_of_user
    from src.server.services.cancel_dispatch import cancel_subagent_task

    runs = await open_task_runs_of_user(user_id, started_before=None)
    count = 0
    for run in runs:
        await cancel_subagent_task(
            str(run["thread_id"]),
            str(run["task_id"]),
            task_run_id=str(run["task_run_id"]),
        )
        count += 1
    return count


async def _stop_all_commands(user_id: str) -> int:
    """Mark every running background command of ``user_id`` to stop without ``started_before`` filtering."""
    from src.server.database.runs import command_runs as cr_db

    marked = await cr_db.request_stops(
        user_id=user_id,
        by="suspended",
        started_before=None,
    )
    if marked:
        logger.info(
            "%s marked %d running commands to stop user=%s",
            _LOG,
            len(marked),
            user_id,
        )
    return len(marked)


async def _load_user_computers(user_id: str) -> list[dict[str, Any]]:
    from src.server.database.computer import get_computers_for_user

    return await get_computers_for_user(user_id)


async def _revoke_computer_previews(
    computers: list[dict[str, Any]],
) -> tuple[int, list[str]]:
    """Revoke preview capabilities for every computer; return ``(revoked_count, failed_refs)``."""
    from src.server.services.preview_capabilities import revoke

    revoked = 0
    failed: list[str] = []
    for computer in computers:
        provider_ref = computer.get("provider_ref")
        if not provider_ref:
            continue
        ok = await revoke(provider_ref)
        if ok is False:
            failed.append(str(provider_ref))
        else:
            revoked += 1
    return revoked, failed


async def _stop_one_computer(
    manager: Any,
    computer_id: str,
    check_active: Callable[[], Awaitable[bool]],
    *,
    stop_attempts: int,
    stop_retry_s: float,
    watch: ComputerStopWatch | None = None,
) -> tuple[str, bool, str | None]:
    """Stop one computer with bounded retries; returns ``(computer_id, settled_stopped, error_or_None)``.

    A computer left in ``creating | starting | running | stopping`` is NOT considered settled.
    """
    attempts = max(1, int(stop_attempts))
    for attempt in range(attempts):
        if attempt > 0 and not await check_active():
            return (computer_id, False, "aborted")
        if watch is not None and not await watch.before(computer_id):
            return (computer_id, False, "aborted")
        try:
            result = await manager.stop_computer(computer_id)
            if isinstance(result, dict):
                st = str(result.get("status") or "").strip().lower()
                if st in _TRANSIENT_COMPUTER_STATUSES:
                    raise RuntimeError(f"computer still {st} after stop_computer")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if attempt == attempts - 1:
                logger.warning(
                    "%s computer %s not stopped after %d attempt(s): %s",
                    _LOG,
                    computer_id,
                    attempts,
                    exc,
                )
                return (computer_id, False, f"{type(exc).__name__}: {exc}")
            if stop_retry_s > 0:
                await asyncio.sleep(stop_retry_s)
            continue
        if watch is not None and not await watch.after(
            computer_id, stop_backup_result(result)
        ):
            return (computer_id, False, "aborted")
        return (computer_id, True, None)
    return (computer_id, False, "exhausted stop attempts")


async def _reconcile_and_stop_stopping_computer(
    manager: Any,
    computer_id: str,
    check_active: Callable[[], Awaitable[bool]],
    *,
    stop_attempts: int,
    stop_retry_s: float,
    watch: ComputerStopWatch | None = None,
) -> tuple[str, bool, str | None]:
    """Reconcile a computer in ``stopping`` via existing recovery; stop it if it bounced back to ``running``."""
    from src.server.models.computer import ComputerStatus

    if not await check_active():
        return (computer_id, False, "aborted")
    if watch is not None and not await watch.before(computer_id):
        return (computer_id, False, "aborted")
    try:
        reconciled = await manager.reconcile_stopping_computer(computer_id)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning(
            "%s reconcile_stopping_computer failed computer=%s: %s",
            _LOG,
            computer_id,
            exc,
        )
        return (computer_id, False, f"reconcile_stopping: {type(exc).__name__}: {exc}")

    st = (
        str(reconciled.get("status") or "").strip().lower()
        if isinstance(reconciled, dict)
        else ""
    )
    if st in (ComputerStatus.RUNNING, ComputerStatus.STARTING):
        return await _stop_one_computer(
            manager,
            computer_id,
            check_active,
            stop_attempts=stop_attempts,
            stop_retry_s=stop_retry_s,
            watch=watch,
        )
    if st in _TRANSIENT_COMPUTER_STATUSES:
        return (computer_id, False, f"computer still {st}")
    if watch is not None and not await watch.after(computer_id, "unknown"):
        return (computer_id, False, "aborted")
    return (computer_id, True, None)


async def _stop_active_computers(
    computers: list[dict[str, Any]],
    check_active: Callable[[], Awaitable[bool]],
    *,
    stop_attempts: int,
    stop_retry_s: float,
    watch: ComputerStopWatch | None = None,
) -> tuple[int, list[str], list[str], bool]:
    from src.server.models.computer import ComputerStatus
    from src.server.services.computer_manager import ComputerManager

    active_ids: list[str] = []
    stopping_ids: list[str] = []
    creating_ids: list[str] = []
    for c in computers:
        cid = str(c.get("computer_id") or "").strip()
        if not cid:
            continue
        st = str(c.get("status") or "").strip().lower()
        if st in (ComputerStatus.RUNNING, ComputerStatus.STARTING):
            active_ids.append(cid)
        elif st == ComputerStatus.STOPPING:
            stopping_ids.append(cid)
        elif st == ComputerStatus.CREATING:
            creating_ids.append(cid)

    if not active_ids and not stopping_ids and not creating_ids:
        return 0, [], [], False

    manager = ComputerManager.get_instance()
    tasks = [
        _stop_one_computer(
            manager,
            cid,
            check_active,
            stop_attempts=stop_attempts,
            stop_retry_s=stop_retry_s,
            watch=watch,
        )
        for cid in active_ids
    ] + [
        _reconcile_and_stop_stopping_computer(
            manager,
            cid,
            check_active,
            stop_attempts=stop_attempts,
            stop_retry_s=stop_retry_s,
            watch=watch,
        )
        for cid in stopping_ids
    ]

    results = await asyncio.gather(*tasks) if tasks else []
    stopped = 0
    failed: list[str] = list(creating_ids)
    errors: list[str] = [f"computer {cid}: computer still creating" for cid in creating_ids]
    aborted = False
    for cid, ok, err in results:
        if ok:
            stopped += 1
        elif err == "aborted":
            aborted = True
        else:
            failed.append(cid)
            if err:
                errors.append(f"computer {cid}: {err}")
    return stopped, failed, errors, aborted


async def _read_durable_active_work(user_id: str) -> tuple[int, int, int, int]:
    """Read durable PostgreSQL counts of remaining open work for ``user_id``.

    Returns ``(remaining_runs, remaining_tasks, remaining_commands, remaining_computers)``.
    """
    async with get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT
                    (
                        SELECT COUNT(*)
                        FROM conversation_responses
                        WHERE user_id = %(u)s AND status = 'in_progress'
                    ) AS remaining_runs,
                    (
                        SELECT COUNT(*)
                        FROM subagent_runs
                        WHERE user_id = %(u)s AND status = 'in_progress'
                    ) AS remaining_tasks,
                    (
                        SELECT COUNT(*)
                        FROM command_runs
                        WHERE user_id = %(u)s AND status = 'running'
                    ) AS remaining_commands,
                    (
                        SELECT COUNT(*)
                        FROM computers
                        WHERE user_id = %(u)s
                          AND status IN ('creating', 'starting', 'running', 'stopping')
                    ) AS remaining_computers
                """,
                {"u": user_id},
            )
            row = await cur.fetchone()
    if not row:
        return 0, 0, 0, 0
    return (
        int(row.get("remaining_runs") or 0),
        int(row.get("remaining_tasks") or 0),
        int(row.get("remaining_commands") or 0),
        int(row.get("remaining_computers") or 0),
    )


async def stop_removed_member_work(
    user_id: str,
    *,
    still_active: Callable[[], Awaitable[bool]] | None = None,
    stop_attempts: int = _STOP_ATTEMPTS,
    stop_retry_s: float = _STOP_RETRY_S,
    watch: ComputerStopWatch | None = None,
) -> RuntimeStopReport:
    """Cancel all in-flight work of a removed member (no ``started_before`` filter),
    revoke preview capabilities, stop/reconcile computers, and verify durable quiescence.
    """
    uid = str(user_id or "").strip()
    report = RuntimeStopReport(user_id=uid)
    if not uid or is_company_system_user(uid):
        return report

    async def _default_still_active() -> bool:
        return await is_user_access_revoked(uid, bypass_cache=True)

    check_active = still_active if still_active is not None else _default_still_active

    # 1. Skip lingering pending/waiting personal automation executions (from Phase 1 SKIP LOCKED).
    if not await check_active():
        report.aborted = True
        return report
    try:
        report.skipped_executions = await _skip_lingering_personal_executions(uid)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning(
            "%s skipping lingering executions failed user=%s",
            _LOG,
            uid,
            exc_info=True,
        )
        report.errors.append(f"executions: {type(exc).__name__}: {exc}")

    # 2. Abort unfinished browser-to-storage workspace file uploads.
    if not await check_active():
        report.aborted = True
        return report
    try:
        report.aborted_uploads = await _abort_unfinished_uploads(uid)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning(
            "%s aborting unfinished uploads failed user=%s",
            _LOG,
            uid,
            exc_info=True,
        )
        report.errors.append(f"uploads: {type(exc).__name__}: {exc}")

    # 3. Cancel ALL in-progress turns (started_before=None).
    if not await check_active():
        report.aborted = True
        return report
    try:
        report.cancelled_turns = await _cancel_all_turns(uid)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning(
            "%s cancelling turns failed user=%s",
            _LOG,
            uid,
            exc_info=True,
        )
        report.errors.append(f"turns: {type(exc).__name__}: {exc}")

    # 4. Cancel ALL in-progress subagent tasks (started_before=None).
    if not await check_active():
        report.aborted = True
        return report
    try:
        report.cancelled_tasks = await _cancel_all_tasks(uid)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning(
            "%s cancelling tasks failed user=%s",
            _LOG,
            uid,
            exc_info=True,
        )
        report.errors.append(f"tasks: {type(exc).__name__}: {exc}")

    # 5. Stop ALL running background commands (started_before=None).
    if not await check_active():
        report.aborted = True
        return report
    try:
        report.stopped_commands = await _stop_all_commands(uid)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning(
            "%s stopping commands failed user=%s",
            _LOG,
            uid,
            exc_info=True,
        )
        report.errors.append(f"commands: {type(exc).__name__}: {exc}")

    # 6. Load computers, revoke previews (checking Redis write outcome), and stop/reconcile computers.
    if not await check_active():
        report.aborted = True
        return report
    try:
        computers = await _load_user_computers(uid)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning(
            "%s loading computers failed user=%s",
            _LOG,
            uid,
            exc_info=True,
        )
        report.errors.append(f"computers_load: {type(exc).__name__}: {exc}")
        return report

    if not await check_active():
        report.aborted = True
        return report
    try:
        revoked_count, failed_refs = await _revoke_computer_previews(computers)
        report.revoked_previews = revoked_count
        if failed_refs:
            report.failed_previews.extend(failed_refs)
            report.errors.append(f"previews: revoke failed for {', '.join(failed_refs)}")
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning(
            "%s revoking previews failed user=%s",
            _LOG,
            uid,
            exc_info=True,
        )
        report.errors.append(f"previews: {type(exc).__name__}: {exc}")

    if not await check_active():
        report.aborted = True
        return report
    try:
        stopped, failed, comp_errors, aborted = await _stop_active_computers(
            computers,
            check_active,
            stop_attempts=stop_attempts,
            stop_retry_s=stop_retry_s,
            watch=watch,
        )
        report.stopped_computers = stopped
        report.failed_computers.extend(failed)
        report.errors.extend(comp_errors)
        if aborted:
            report.aborted = True
            return report
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning(
            "%s stopping computers failed user=%s",
            _LOG,
            uid,
            exc_info=True,
        )
        report.errors.append(f"computers_stop: {type(exc).__name__}: {exc}")

    # 7. Verify durable PostgreSQL quiescence (commands exited, computers stopped, runs/tasks closed).
    if not await check_active():
        report.aborted = True
        return report
    try:
        rem_runs, rem_tasks, rem_cmds, rem_comps = await _read_durable_active_work(uid)
        report.remaining_runs = rem_runs
        report.remaining_tasks = rem_tasks
        report.remaining_commands = rem_cmds
        report.remaining_computers = rem_comps
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning(
            "%s durable quiescence verification failed user=%s",
            _LOG,
            uid,
            exc_info=True,
        )
        report.errors.append(f"quiescence_check: {type(exc).__name__}: {exc}")

    return report


def _raise_member_removed_suspended() -> None:
    from src.server.services.account import ACCOUNT_SUSPENDED, AccountSuspended

    raise AccountSuspended(
        status_code=403,
        detail={
            "message": MEMBER_REMOVAL_FORBIDDEN_DETAIL,
            "type": ACCOUNT_SUSPENDED,
        },
    )


async def refuse_automation_if_member_removed(user_id: str | None) -> None:
    """Upstream hook for ``AutomationExecutor``: refuse firing if ``user_id`` is in an active removal phase.

    Raises :class:`src.server.services.account.AccountSuspended` so the executor settles the
    execution cleanly as ``Outcome.SUSPENDED`` (skipped, zero failure strike, no channel delivery).
    """
    if not is_dalton_enabled():
        return
    uid = str(user_id or "").strip()
    if not uid or is_company_system_user(uid):
        return
    if await is_user_access_revoked(uid, bypass_cache=True):
        _raise_member_removed_suspended()


async def refuse_run_start_if_member_removed_tx(
    conn: Any,
    user_id: str | None,
) -> None:
    """Upstream hook at the top of ``tl_db.start_run``: serialize START with Phase 1 under
    ``account_advisory_lock_key(user_id)`` and check ``dalton_member_removals`` before
    any fork/regeneration history truncation or run-row writes.

    Raises :class:`src.server.services.account.AccountSuspended` (HTTP 403) when the
    member is in an active blocking removal phase so START rolls back cleanly without
    truncating thread history or inserting conversation rows.
    """
    if not is_dalton_enabled():
        return
    uid = str(user_id or "").strip()
    if not uid or is_company_system_user(uid):
        return

    from src.dalton.auth.sessions import account_advisory_lock_key

    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT pg_advisory_xact_lock(%s)",
            (account_advisory_lock_key(uid),),
        )
    if await is_user_access_revoked(uid, conn=conn):
        _raise_member_removed_suspended()


async def is_notification_turn_blocked_by_member_removal(
    user_id: str | None,
) -> bool:
    """Upstream hook for ``post_notification_turn``: return True if ``user_id`` is in an active removal phase."""
    if not is_dalton_enabled():
        return False
    uid = str(user_id or "").strip()
    if not uid or is_company_system_user(uid):
        return False
    return await is_user_access_revoked(uid, bypass_cache=True)


__all__ = [
    "RuntimeStopReport",
    "is_notification_turn_blocked_by_member_removal",
    "refuse_automation_if_member_removed",
    "refuse_run_start_if_member_removed_tx",
    "stop_removed_member_work",
]
