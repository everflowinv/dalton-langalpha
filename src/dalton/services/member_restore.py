"""Member restore & external unseal service (Lane 245 Step 2c).

Restores a member currently in ``sealed`` (external keep-data) or unexpired
``trashed`` (30-day recycle bin) back to active status inside ONE PostgreSQL
transaction with the same deadlock-free lock order as Phase 1 removal
(see ``docs/dalton/design/member-removal.md`` §6.1):

1. Model catalog shared advisory lock (``acquire_catalog_shared_lock``)
2. Target account session advisory lock (``account_advisory_lock_key``)
3. Lock layer ``0a``: ``dalton_user_roles`` admins + actor + target
   (``ORDER BY user_id COLLATE "C" ASC FOR UPDATE``), re-verifying actor admin
   status and absence of an active removal row for actor
4. Atomic ledger transition (``sealed`` or ``trashed`` with
   ``purge_after > clock_timestamp()`` -> ``restored``), incrementing
   ``attempt_gen``, clearing any active worker lease, setting
   ``runtime_stopped = TRUE``, ``coverage_unbound = TRUE``,
   ``coverage_restored`` based on ``summary_json['unbound_coverage_units']``,
   and ``supabase_synced = (get_dalton_auth_mode() != 'supabase')``
5. Write back ``dalton_user_roles`` (from ``previous_tier``), ``dalton_members``
   (from ``email_snapshot``), and tamper-proof role audit
   ``dalton_user_role_audit(action='set_tier', previous_tier=NULL, new_tier=...)``
6. Under ``auto_db.lock_user_automations`` -> ``lock_user_profile``, restore
   personal automations from ``automation_snapshot`` via
   ``decide_effective_state`` and ``AutomationScheduler.calculate_first_run``
   (skipping missed runs during the sealed/trashed window). Personal
   integrations and secrets remain cleared.
7. Post-commit: evict in-process caches and broadcast ``dalton:user_roles:changed``
   via Redis; if ``coverage_restored = FALSE``, immediately attempt restoration
   of unbound coverage units in an independent transaction (with
   ``MemberRemovalWorker`` providing durable fallback on crash or transient error),
   and wake the worker whenever ``supabase_synced`` or ``coverage_restored``
   still needs convergence.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException
from psycopg.rows import dict_row

from src.dalton.auth.roles import VALID_ROLE_TIERS, record_role_audit
from src.dalton.auth.sessions import account_advisory_lock_key
from src.dalton.company_identity import is_company_system_user
from src.dalton.database import automation_recycle as recycle_db
from src.dalton.database import coverage_units as coverage_units_db
from src.dalton.database import member_removals as member_removals_db
from src.dalton.database.team_model_catalog import acquire_catalog_shared_lock
from src.dalton.services.automation_recycle import decide_effective_state
from src.dalton.services.member_removal_state import (
    invalidate_member_removal_cache,
    publish_member_removal_changed,
)
from src.dalton.settings import get_dalton_auth_mode
from src.server.database import automation as auto_db
from src.server.database.pool import get_db_connection
from src.server.database.user_lock import lock_user_profile
from src.server.services.automation_scheduler import AutomationScheduler

logger = logging.getLogger(__name__)


class MemberRestoreConflictError(HTTPException):
    """Domain conflict error (HTTP 409) when a member cannot be restored."""

    def __init__(
        self,
        detail: str,
        *,
        reason: str = "not_restorable",
    ) -> None:
        super().__init__(status_code=409, detail=detail)
        self.reason = reason


class _CoverageRestoreFencedError(RuntimeError):
    """Internal rollback signal when immediate post-restore coverage commit is fenced out."""


def _as_utc(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value).strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _conflict_for_unrestorable_ledger(
    latest_row: Mapping[str, Any] | None,
    *,
    expected_removal_id: str | None = None,
) -> MemberRestoreConflictError:
    if expected_removal_id is not None:
        if latest_row is None:
            return MemberRestoreConflictError(
                "Member removal record has changed",
                reason="record_changed",
            )
        latest_id = str(latest_row.get("removal_id") or "").strip()
        phase = str(latest_row.get("phase") or "").strip().lower()
        if latest_id != expected_removal_id:
            return MemberRestoreConflictError(
                "Member removal record has changed",
                reason="record_changed",
            )
        if phase in ("trashed", "purging", "purged"):
            return MemberRestoreConflictError(
                "Member retention window has expired and can no longer be restored",
                reason="expired",
            )
        return MemberRestoreConflictError(
            "Member removal record has changed",
            reason="record_changed",
        )
    if latest_row is None:
        return MemberRestoreConflictError(
            "Member has no removal record eligible for restore",
            reason="not_found",
        )
    phase = str(latest_row.get("phase") or "").strip().lower()
    if phase in ("trashed", "purging", "purged"):
        return MemberRestoreConflictError(
            "Member retention window has expired and can no longer be restored",
            reason="expired",
        )
    return MemberRestoreConflictError(
        f"Member cannot be restored from phase '{phase or 'unknown'}'",
        reason="not_restorable",
    )


async def _restore_personal_automations_in_tx(
    conn: Any,
    cur: Any,
    *,
    target_uid: str,
    automation_snapshot: Any,
    db_now: datetime,
) -> int:
    """Restore personal automations from ``automation_snapshot`` under ``lock_user_automations``."""
    if not isinstance(automation_snapshot, list) or not automation_snapshot:
        return 0

    snap_by_id: dict[str, dict[str, Any]] = {}
    for entry in automation_snapshot:
        if not isinstance(entry, Mapping):
            continue
        aid = str(entry.get("automation_id") or "").strip()
        if aid and aid not in snap_by_id:
            snap_by_id[aid] = dict(entry)
    if not snap_by_id:
        return 0

    await auto_db.lock_user_automations(target_uid, conn=conn)
    await lock_user_profile(cur, target_uid)

    await cur.execute(
        """
        SELECT automation_id::text AS automation_id,
               status,
               trigger_type,
               cron_expression,
               timezone,
               next_run_at,
               disable_reason
        FROM automations
        WHERE user_id = %s
          AND scope <> 'company'
          AND deleted_at IS NULL
          AND automation_id = ANY(%s::uuid[])
        ORDER BY automation_id ASC
        FOR UPDATE
        """,
        (target_uid, sorted(snap_by_id)),
    )
    auto_rows = await cur.fetchall() or []
    restored_count = 0

    for arow in auto_rows:
        if not isinstance(arow, Mapping):
            continue
        aid = str(arow.get("automation_id") or "").strip()
        snap = snap_by_id.get(aid)
        if not aid or snap is None:
            continue

        trigger_type = (
            str(arow.get("trigger_type") or snap.get("trigger_type") or "cron")
            .strip()
            .lower()
            or "cron"
        )
        raw_disable = (
            arow.get("disable_reason")
            if arow.get("disable_reason") is not None
            else snap.get("disable_reason")
        )
        disable_reason = str(raw_disable) if raw_disable is not None and str(raw_disable) else None
        previous_status = str(snap.get("previous_status") or "").strip().lower()
        desired = str(snap.get("desired_status") or "paused").strip().lower()
        if desired not in ("active", "paused"):
            desired = "paused"

        snap_next_run = _as_utc(snap.get("next_run_at")) or _as_utc(
            arow.get("next_run_at")
        )
        once_when = snap_next_run if trigger_type == "once" else None

        if previous_status == "paused":
            # Use the snapshot value as-is (including NULL); runs settled during removal must not reschedule it.
            new_status: str = "paused"
            new_next_run: datetime | None = _as_utc(snap.get("next_run_at"))
        elif previous_status == "disabled":
            new_status = "disabled"
            new_next_run = None
        elif previous_status == "completed":
            new_status = "completed"
            new_next_run = None
        elif previous_status in ("active", "executing") or (
            not previous_status and desired == "active"
        ):
            once_completed = False
            if trigger_type == "once" and once_when is not None:
                once_completed = await recycle_db.once_schedule_completed(
                    aid,
                    once_when,
                    conn=conn,
                )

            has_price_claim = False
            if trigger_type == "price" and not disable_reason:
                has_price_claim = await recycle_db.has_active_price_claim(
                    aid,
                    conn=conn,
                )

            effective_desired = "active"
            cron_next: datetime | None = None
            if trigger_type == "cron" and not disable_reason:
                cron_expr = str(
                    arow.get("cron_expression") or snap.get("cron_expression") or ""
                ).strip()
                tz_name = (
                    str(arow.get("timezone") or snap.get("timezone") or "UTC").strip()
                    or "UTC"
                )
                if cron_expr:
                    try:
                        cron_next = AutomationScheduler.calculate_first_run(
                            cron_expr,
                            tz_name,
                        )
                    except Exception:
                        logger.warning(
                            "[member_restore] invalid cron_expression=%r on automation_id=%s; leaving paused",
                            cron_expr,
                            aid,
                            exc_info=True,
                        )
                        effective_desired = "paused"
                else:
                    effective_desired = "paused"

            new_status, new_next_run = decide_effective_state(
                trigger_type=trigger_type,
                desired_status=effective_desired,
                disable_reason=disable_reason,
                once_when=once_when,
                once_completed=once_completed,
                now=db_now,
                has_price_claim=has_price_claim,
                cron_next=cron_next,
                kept_once_next=once_when,
                keep_paused_once_next=True,
            )
        else:
            new_status = "paused"
            new_next_run = snap_next_run

        await cur.execute(
            """
            UPDATE automations
            SET status = %s,
                next_run_at = %s,
                updated_at = clock_timestamp()
            WHERE automation_id = %s::uuid
            """,
            (new_status, new_next_run, aid),
        )
        restored_count += 1

    return restored_count


async def _post_commit_invalidate(target_uid: str) -> None:
    """Evict in-process caches and broadcast ``dalton:user_roles:changed`` via Redis."""
    invalidate_member_removal_cache(target_uid)
    try:
        from src.dalton.access_tiers import invalidate_role_cache

        invalidate_role_cache(target_uid)
    except Exception:
        pass
    try:
        from src.dalton.invites import invalidate_team_members_cache

        invalidate_team_members_cache()
    except Exception:
        pass
    try:
        from src.dalton.credentials import invalidate_local_credential_cache

        invalidate_local_credential_cache()
    except Exception:
        pass
    await publish_member_removal_changed(target_uid)


async def _restore_coverage_units_post_commit(
    restored_row: dict[str, Any],
) -> dict[str, Any]:
    """Attempt immediate coverage-unit restoration in an independent transaction.

    On fencing loss (worker already claimed the row) or any transient DB error,
    rolls back cleanly and returns the original ``restored_row`` with
    ``coverage_restored = FALSE`` so ``MemberRemovalWorker`` completes it durably.
    """
    removal_id = str(restored_row["removal_id"])
    target_uid = str(restored_row["target_user_id"])
    expected_gen = int(restored_row["attempt_gen"])
    summary = restored_row.get("summary_json")
    raw_snapshots = (
        summary.get("unbound_coverage_units")
        if isinstance(summary, Mapping)
        else None
    )
    snapshots = list(raw_snapshots) if isinstance(raw_snapshots, list) else []

    try:
        async with get_db_connection() as conn:
            async with conn.transaction():
                await conn.execute("SET LOCAL lock_timeout = '5s'")
                await acquire_catalog_shared_lock(conn)
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(%s)",
                    (account_advisory_lock_key(target_uid),),
                )
                active_phase = await member_removals_db.get_active_removal_phase(
                    target_uid, conn=conn
                )
                if active_phase is not None:
                    logger.info(
                        "[member_restore] skipping immediate coverage_restore for removal_id=%s user=%s: "
                        "superseded by newer active removal phase=%s",
                        removal_id,
                        target_uid,
                        active_phase,
                    )
                elif snapshots:
                    await coverage_units_db.restore_member_coverage_units_from_snapshot(
                        snapshots=snapshots,
                        conn=conn,
                    )
                updated = await member_removals_db.commit_coverage_restored_without_lease(
                    removal_id=removal_id,
                    expected_attempt_gen=expected_gen,
                    conn=conn,
                )
                if updated is None:
                    raise _CoverageRestoreFencedError(
                        f"coverage restore fenced out for removal_id={removal_id} attempt_gen={expected_gen}"
                    )
                return updated
    except _CoverageRestoreFencedError as exc:
        logger.info("[member_restore] immediate coverage restore deferred to worker: %s", exc)
        return restored_row
    except Exception:
        logger.warning(
            "[member_restore] immediate coverage restore failed for removal_id=%s; "
            "MemberRemovalWorker will retry durably",
            removal_id,
            exc_info=True,
        )
        return restored_row


def _wake_removal_worker() -> None:
    try:
        from src.dalton.services.member_removal_worker import MemberRemovalWorker

        MemberRemovalWorker.get_instance().wake()
    except Exception:
        pass


async def restore_member(
    target_user_id: str,
    actor_user_id: str,
    *,
    expected_removal_id: str | None = None,
    client_ip: str | None = None,
) -> dict[str, Any]:
    """Restore a ``sealed`` or unexpired ``trashed`` member back to active status.

    When ``expected_removal_id`` is provided, matches that exact ``removal_id`` in
    the atomic ``UPDATE`` and raises :class:`MemberRestoreConflictError` with
    ``reason='record_changed'`` if the record was already restored or superseded.

    Returns the updated ``dalton_member_removals`` row as a dict.
    Raises HTTP 403 if ``actor_user_id`` is not an active admin, or
    :class:`MemberRestoreConflictError` (HTTP 409) if the member has no
    restorable ledger row or the 30-day trash window has already expired.
    """
    actor_uid = str(actor_user_id or "").strip()
    target_uid = str(target_user_id or "").strip()
    if not actor_uid or is_company_system_user(actor_uid):
        raise HTTPException(status_code=403, detail="Administrator privileges required")
    if not target_uid or is_company_system_user(target_uid):
        raise HTTPException(status_code=400, detail="Valid target_user_id is required")

    normalized_removal_id: str | None = None
    if expected_removal_id is not None:
        raw_rid = str(expected_removal_id).strip()
        if raw_rid:
            try:
                normalized_removal_id = str(uuid.UUID(raw_rid))
            except ValueError as exc:
                raise MemberRestoreConflictError(
                    "Member removal record has changed",
                    reason="record_changed",
                ) from exc

    supabase_synced_on_restore = get_dalton_auth_mode() != "supabase"
    restored_row: dict[str, Any]

    async with get_db_connection() as conn:
        async with conn.transaction():
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SET LOCAL lock_timeout = '5s'")

            # 1. Outermost model catalog shared lock (aligned with Phase 1).
            await acquire_catalog_shared_lock(conn)

            async with conn.cursor(row_factory=dict_row) as cur:
                # 2. Target account session advisory lock.
                await cur.execute(
                    "SELECT pg_advisory_xact_lock(%s)",
                    (account_advisory_lock_key(target_uid),),
                )

                # 3. Lock Layer 0a: lock all admins + actor + target in deterministic C-collation order.
                lock_ids = sorted({actor_uid, target_uid})
                await cur.execute(
                    """
                    SELECT user_id, tier
                    FROM dalton_user_roles
                    WHERE tier = 'admin' OR user_id = ANY(%s::text[])
                    ORDER BY user_id COLLATE "C" ASC
                    FOR UPDATE
                    """,
                    (lock_ids,),
                )
                role_rows = await cur.fetchall() or []
                admin_ids = {
                    str(r.get("user_id") or "").strip()
                    for r in role_rows
                    if isinstance(r, Mapping)
                    and str(r.get("tier") or "").strip().lower() == "admin"
                    and str(r.get("user_id") or "").strip()
                }
                if actor_uid not in admin_ids or await member_removals_db.has_active_member_removal(
                    actor_uid, conn=conn
                ):
                    raise HTTPException(
                        status_code=403,
                        detail="Administrator privileges required",
                    )

                # 4. Atomic ledger transition (sealed or unexpired trashed -> restored).
                updated_ledger = await member_removals_db.transition_member_removal_to_restored(
                    target_user_id=target_uid,
                    actor_user_id=actor_uid,
                    supabase_synced=supabase_synced_on_restore,
                    expected_removal_id=normalized_removal_id,
                    conn=conn,
                )
                if updated_ledger is None:
                    latest = await member_removals_db.get_latest_member_removal(
                        target_uid, conn=conn
                    )
                    raise _conflict_for_unrestorable_ledger(
                        latest,
                        expected_removal_id=normalized_removal_id,
                    )

                restored_row = updated_ledger
                previous_tier = str(restored_row.get("previous_tier") or "").strip().lower()
                if previous_tier not in VALID_ROLE_TIERS:
                    raise MemberRestoreConflictError(
                        f"Invalid previous_tier snapshot: {previous_tier!r}",
                        reason="not_restorable",
                    )
                email_snapshot = str(restored_row.get("email_snapshot") or "").strip().lower()

                # Read post-lock DB clock for automation schedule decisions.
                await cur.execute("SELECT clock_timestamp() AS db_now")
                clock_row = await cur.fetchone()
                db_now = (
                    _as_utc(clock_row["db_now"])
                    if isinstance(clock_row, Mapping) and clock_row.get("db_now") is not None
                    else datetime.now(timezone.utc)
                )
                assert db_now is not None

                # 5. Write back role & roster rows + append role audit entry.
                await cur.execute(
                    """
                    INSERT INTO dalton_user_roles (
                        user_id, tier, granted_by, created_at, updated_at
                    )
                    VALUES (%s, %s, %s, clock_timestamp(), clock_timestamp())
                    ON CONFLICT (user_id) DO UPDATE
                    SET tier = EXCLUDED.tier,
                        granted_by = EXCLUDED.granted_by,
                        updated_at = clock_timestamp()
                    """,
                    (target_uid, previous_tier, actor_uid),
                )

                if email_snapshot:
                    await cur.execute(
                        """
                        SELECT username
                        FROM dalton_local_credentials
                        WHERE user_id = %s
                        LIMIT 1
                        """,
                        (target_uid,),
                    )
                    cred_row = await cur.fetchone()
                    raw_username = (
                        cred_row.get("username") if isinstance(cred_row, Mapping) else None
                    )
                    norm_username = (
                        str(raw_username).strip().lower()
                        if isinstance(raw_username, str) and raw_username.strip()
                        else None
                    )
                    await cur.execute(
                        """
                        INSERT INTO dalton_members (
                            email, username, source, invited_by_user_id
                        )
                        VALUES (%s, %s, 'invite', %s)
                        ON CONFLICT (email) DO NOTHING
                        """,
                        (email_snapshot, norm_username, actor_uid),
                    )

                await record_role_audit(
                    target_user_id=target_uid,
                    actor_user_id=actor_uid,
                    action="set_tier",
                    previous_tier=None,
                    new_tier=previous_tier,
                    client_ip=client_ip,
                    conn=conn,
                )

                # 6. Restore personal automations from snapshot (skipping missed sealed/trashed runs).
                await _restore_personal_automations_in_tx(
                    conn,
                    cur,
                    target_uid=target_uid,
                    automation_snapshot=restored_row.get("automation_snapshot"),
                    db_now=db_now,
                )

    # 7. Post-commit cache invalidation + cross-worker Redis broadcast.
    await _post_commit_invalidate(target_uid)

    # 8. Immediate independent-transaction coverage restoration when coverage_restored is FALSE.
    if not bool(restored_row.get("coverage_restored")):
        restored_row = await _restore_coverage_units_post_commit(restored_row)

    # 9. Wake background worker if Supabase unban or durable coverage fallback is still pending.
    if not bool(restored_row.get("supabase_synced")) or not bool(
        restored_row.get("coverage_restored")
    ):
        _wake_removal_worker()

    return restored_row


__all__ = [
    "MemberRestoreConflictError",
    "restore_member",
]
