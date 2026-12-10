"""Phase 1 synchronous member-removal cutoff transaction (Lane 245 Step 2a).

Executes the entire Phase 1 cutoff inside ONE PostgreSQL transaction with a
deadlock-free lock order aligned to every concurrent writer in the codebase
(see ``docs/dalton/design/member-removal.md`` §5.1):

1. Model catalog shared advisory lock (``acquire_catalog_shared_lock``)
2. Target account session advisory lock (``account_advisory_lock_key``)
3. Lock layer ``0a``: ``dalton_user_roles`` admins + actor + target (``ORDER BY user_id COLLATE "C" ASC FOR UPDATE``)
   and ``dalton_credential_holder`` (``FOR SHARE``), re-verifying actor admin status,
   non-self, last-admin, credential-holder, and absence of an active removal row
4. Channel unbind in strictly ascending channel lock order:
   Level 1 (``lock_user_settings_in_tx``) -> Weixin helper
   (``revoke_weixin_account_on_member_removed_in_tx``) -> Level 6
   (Feishu/Discord ``dalton_channel_session_generations``) -> Level 7
   (``dalton_channel_thread_watches``, ``dalton_channel_action_tokens``,
   ``dalton_channel_context_menu_drafts``)
5. Personal automations compatible with ``soft_delete_automation`` (REST
   ``DELETE /automations/{id}``), LiveFS edits, ``begin_execution_if_not_deleted``,
   and scheduler ``claim_due_automations``:
   ``auto_db.lock_user_automations`` -> ``lock_user_profile`` ->
   ``automation_executions FOR UPDATE OF e`` -> ``automations FOR UPDATE`` ->
   snapshot + skip initial executions + pause automations -> post-pause
   ``FOR UPDATE`` re-scan to skip any executions newly inserted by
   the scheduler before ``automations`` were locked (including rows temporarily
   locked by heartbeats) + settle budget reservations
   + close watchlist reconcile jobs + cancel armed wakeups & market watch targets
6. Roster & invites cleanup, local sessions & refresh tokens revocation, MCP PAT /
   OAuth grants & refresh tokens revocation, own computer CLI/LiveFS token deletion,
   own + shared computer data token tombstones (reusing the same connection, without
   touching another member's live token on a shared computer), personal integrations
   and pending OAuth confirmations cleanup (under ``lifecycle_lock_key``) + remote
   revoke ledger, personal secret tables cleanup, CoS sharing disable,
   ``dalton_member_removals`` ledger insert, and
   ``dalton_user_role_audit(action='remove_member')`` append
7. Post-commit in-process cache evictions, best-effort MCP grant tombstones, and
   Redis Pub/Sub invalidation broadcast on ``dalton:user_roles:changed``.

This module intentionally does NOT stop running work/sandboxes, perform remote
OAuth revocations, or call Supabase Admin APIs (those belong to Step 2b).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import HTTPException
from psycopg.rows import dict_row

from src.dalton.auth.roles import (
    CredentialHolderProtectedError,
    LastAdminProtectedError,
    SelfRemovalProtectedError,
    VALID_ROLE_TIERS,
    record_role_audit,
)
from src.dalton.auth.sessions import (
    account_advisory_lock_key,
    revoke_all_user_sessions,
)
from src.dalton.company_identity import is_company_system_user
from src.dalton.database import member_removals as member_removals_db
from src.dalton.database.member_transfer_sql import home_handback_pending
from src.dalton.database.members import disable_user_cos_sharing
from src.dalton.database.team_model_catalog import acquire_catalog_shared_lock
from src.dalton.database.user_integrations import (
    LocalPurgeStatus,
    RemoteRevokeStatus,
    extract_google_project,
    insert_purge_ledger,
    lifecycle_lock_key,
)
from src.dalton.database.weixin_multi_account import (
    lock_user_settings_in_tx,
    revoke_weixin_account_on_member_removed_in_tx,
)
from src.dalton.services.automation_recycle import pre_delete_desired_status
from src.dalton.services.member_removal_state import (
    invalidate_member_removal_cache,
    publish_member_removal_changed,
)
from src.dalton.settings import is_dalton_supabase_auth_enabled
from src.server.database import automation as auto_db
from src.server.database import computer_data_tokens as computer_data_tokens_db
from src.server.database.pool import get_db_connection
from src.server.database.user_lock import lock_user_profile

logger = logging.getLogger(__name__)


class InternalTransferDisabledError(HTTPException):
    """Raised (HTTP 409) when internal member data transfer is not yet enabled."""

    def __init__(
        self,
        detail: str = "内部成员保留数据（转交管理员）稍后开放，当前请选择不保留数据。",
    ) -> None:
        super().__init__(status_code=409, detail=detail)


class RemovalModeChangedError(HTTPException):
    """Raised (HTTP 409) when the computed mode differs from the one the admin confirmed."""

    def __init__(self, detail: str = "Member removal mode changed; refresh and confirm again.") -> None:
        super().__init__(status_code=409, detail=detail)


class HomeHandbackPendingError(HTTPException):
    """Raised (HTTP 409) when a transfer would drop files still only on Home's cloud stand-in."""

    def __init__(self, detail: str = "Home stand-in still holds files not handed back.") -> None:
        super().__init__(status_code=409, detail=detail)


_PERSONAL_SECRET_TABLES: tuple[str, ...] = (
    "user_api_keys",
    "user_oauth_tokens",
    "claude_code_custody",
    "user_vault_secrets",
    "user_mcp_oauth_connections",
    "mcp_oauth_pending",
    "user_firecrawl_accounts",
    "user_ssh_keys",
    "ssh_tunnels",
)
# What the server logs in to the member's own machines with (its SSH client key) and
# what those machines dial in on (their tunnels). A transfer keeps them so the
# ``stop_and_backup`` step can still reach and back up a machine that comes back
# online; the transfer's last step (``retire_source_user``, Step 4f) deletes them.
_MACHINE_ACCESS_TABLES: frozenset[str] = frozenset({"user_ssh_keys", "ssh_tunnels"})

_INTEGRATION_PROVIDERS: tuple[str, ...] = ("feishu", "google")


def _as_utc(value: Any) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _iso_or_none(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = _as_utc(value)
        return dt.isoformat() if dt is not None else value.isoformat()
    return str(value)


def _resolve_removal_plan(
    *,
    previous_tier: str,
    keep_data: bool,
    purge_after_30d: datetime,
) -> tuple[str, str, str, datetime | None, bool]:
    """Return ``(mode, phase, step, purge_after, coverage_unbound)`` per design §1.3 & §2.1."""
    if not keep_data:
        return ("trash_30d", "trashed", "pending_ops", purge_after_30d, False)
    if previous_tier == "external":
        return ("seal_external", "sealed", "pending_ops", None, True)
    return ("transfer_to_admin", "transferring", "stop_and_backup", None, True)


async def _unbind_channels_in_tx(
    cur: Any,
    *,
    target_uid: str,
    actor_uid: str,
) -> None:
    """Unbind personal channels in strictly ascending channel lock order (Level 1 -> Weixin -> Level 6 -> Level 7)."""
    # Level 1: user channel settings advisory + row lock, clear personal delivery apps.
    await lock_user_settings_in_tx(cur, [target_uid])
    await cur.execute(
        """
        UPDATE dalton_channel_user_settings
        SET apps = '{}'::jsonb,
            updated_at = clock_timestamp()
        WHERE user_id = %s
        """,
        (target_uid,),
    )

    # Immediately invoke existing Weixin helper (Level 1 reentrant -> 3a -> 4 -> 3b -> 6/7 -> 8).
    await revoke_weixin_account_on_member_removed_in_tx(
        cur,
        user_id=target_uid,
        operator_user_id=actor_uid,
        reason="member_removed",
    )

    # Delete Weixin context tokens associated with the member's identities or Weixin accounts.
    await cur.execute(
        """
        DELETE FROM dalton_channel_weixin_context_tokens
        WHERE platform_user_id IN (
            SELECT platform_user_id
            FROM dalton_channel_identities
            WHERE user_id = %s AND platform = 'weixin'
            UNION
            SELECT ilink_user_id
            FROM dalton_channel_weixin_accounts
            WHERE user_id = %s AND ilink_user_id IS NOT NULL
            UNION
            SELECT prev_ilink_user_id
            FROM dalton_channel_weixin_accounts
            WHERE user_id = %s AND prev_ilink_user_id IS NOT NULL
        )
        """,
        (target_uid, target_uid, target_uid),
    )

    # Delete personal Feishu / Discord / legacy Weixin identities and bind codes
    # (team group bindings in dalton_channel_chat_bindings are preserved).
    await cur.execute(
        "DELETE FROM dalton_channel_identities WHERE user_id = %s",
        (target_uid,),
    )
    await cur.execute(
        "DELETE FROM dalton_channel_bind_codes WHERE user_id = %s",
        (target_uid,),
    )

    # Level 6: lock and advance Feishu/Discord session generations (Weixin already advanced by helper).
    await cur.execute(
        """
        SELECT platform, scope_key
        FROM dalton_channel_session_generations
        WHERE dalton_user_id = %s
          AND platform IN ('feishu', 'discord')
        ORDER BY platform ASC, scope_key ASC
        FOR UPDATE
        """,
        (target_uid,),
    )
    await cur.execute(
        """
        UPDATE dalton_channel_session_generations
        SET generation = generation + 1,
            override_workspace_id = NULL,
            pending_interrupt = NULL,
            selection_initialized_at = clock_timestamp(),
            last_conversation_activity_at = NULL,
            updated_at = clock_timestamp()
        WHERE dalton_user_id = %s
          AND platform IN ('feishu', 'discord')
        """,
        (target_uid,),
    )

    # Level 7: close Feishu/Discord thread watches, expire unconsumed action tokens and drafts.
    await cur.execute(
        """
        SELECT thread_id
        FROM dalton_channel_thread_watches
        WHERE dalton_user_id = %s
          AND platform IN ('feishu', 'discord')
          AND watch_active = TRUE
        ORDER BY thread_id ASC
        FOR UPDATE
        """,
        (target_uid,),
    )
    await cur.execute(
        """
        UPDATE dalton_channel_thread_watches
        SET watch_active = FALSE,
            updated_at = clock_timestamp()
        WHERE dalton_user_id = %s
          AND platform IN ('feishu', 'discord')
          AND watch_active = TRUE
        """,
        (target_uid,),
    )
    await cur.execute(
        """
        UPDATE dalton_channel_action_tokens
        SET consumed_at = COALESCE(consumed_at, clock_timestamp()),
            consumed_via = COALESCE(consumed_via, 'expired'),
            expires_at = LEAST(expires_at, clock_timestamp())
        WHERE dalton_user_id = %s
          AND consumed_at IS NULL
        """,
        (target_uid,),
    )
    await cur.execute(
        """
        UPDATE dalton_channel_context_menu_drafts
        SET consumed_at = COALESCE(consumed_at, clock_timestamp()),
            expires_at = LEAST(expires_at, clock_timestamp())
        WHERE dalton_user_id = %s
          AND consumed_at IS NULL
        """,
        (target_uid,),
    )


async def _pause_personal_automations_and_alerts_in_tx(
    conn: Any,
    cur: Any,
    *,
    target_uid: str,
) -> list[dict[str, Any]]:
    """Pause personal automations with a lock order compatible with all concurrent paths.

    Lock order:
      1. ``auto_db.lock_user_automations(target_uid, conn=conn)`` (matches LiveFS/schedule)
      2. ``lock_user_profile(cur, target_uid)`` (matches ``lock_user_preferences`` in REST
         ``DELETE /automations/{id}`` soft-delete, restore, rollback, and automation updates)
      3. ``automation_executions FOR UPDATE OF e`` (matches ``begin_execution_if_not_deleted``)
      4. ``automations FOR UPDATE`` (personal non-deleted rows)
      5. Pause ``automations`` and re-scan ``automation_executions`` with
         ``FOR UPDATE SKIP LOCKED`` to catch ``pending``/``waiting`` executions newly
         created by ``claim_due_automations`` between steps 3 and 4; a row an executor
         holds at that moment is stopped by the removal worker (Step 2b).
    Also settles pending budget reservations, closes unfinished watchlist reconcile jobs,
    and cancels armed wakeups and market watch targets.
    """
    # 1. User automation advisory lock, then user profile advisory lock (same order as
    #    LiveFS automation_file -> update_automation/soft_delete_owned_automation, and
    #    serializes cleanly with direct REST soft_delete_automation before touching rows).
    await auto_db.lock_user_automations(target_uid, conn=conn)
    await lock_user_profile(cur, target_uid)

    # 2. Lock existing pending/waiting executions FIRST (strictly FOR UPDATE OF e, aligned
    #    with begin_execution_if_not_deleted's executions -> automations order).
    await cur.execute(
        """
        SELECT e.automation_execution_id::text AS automation_execution_id,
               e.automation_id::text AS automation_id,
               e.status
        FROM automation_executions e
        JOIN automations a ON a.automation_id = e.automation_id
        WHERE a.user_id = %s
          AND a.scope <> 'company'
          AND a.deleted_at IS NULL
          AND e.status IN ('pending', 'waiting')
        ORDER BY e.automation_execution_id ASC
        FOR UPDATE OF e
        """,
        (target_uid,),
    )
    locked_exec_rows = await cur.fetchall() or []
    locked_exec_ids: list[str] = []
    unfinished_by_auto: dict[str, list[str]] = {}
    for row in locked_exec_rows:
        if not isinstance(row, Mapping):
            continue
        eid = str(row.get("automation_execution_id") or "").strip()
        aid = str(row.get("automation_id") or "").strip()
        st = str(row.get("status") or "").strip().lower()
        if eid:
            locked_exec_ids.append(eid)
        if aid and st:
            unfinished_by_auto.setdefault(aid, []).append(st)

    # 3. Lock personal automation rows.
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
        ORDER BY automation_id ASC
        FOR UPDATE
        """,
        (target_uid,),
    )
    auto_rows = await cur.fetchall() or []
    automation_ids = [
        str(r["automation_id"]).strip()
        for r in auto_rows
        if isinstance(r, Mapping) and str(r.get("automation_id") or "").strip()
    ]

    # Check any currently-running execution status (plain read) so executing automations
    # record desired_status='active' accurately in the snapshot.
    if automation_ids:
        await cur.execute(
            """
            SELECT automation_id::text AS automation_id, status
            FROM automation_executions
            WHERE automation_id = ANY(%s::uuid[])
              AND status = 'running'
            """,
            (automation_ids,),
        )
        for rrow in await cur.fetchall() or []:
            if not isinstance(rrow, Mapping):
                continue
            aid = str(rrow.get("automation_id") or "").strip()
            st = str(rrow.get("status") or "").strip().lower()
            if aid and st:
                unfinished_by_auto.setdefault(aid, []).append(st)

    automation_snapshot: list[dict[str, Any]] = []
    for arow in auto_rows:
        if not isinstance(arow, Mapping):
            continue
        aid = str(arow.get("automation_id") or "").strip()
        if not aid:
            continue
        desired = pre_delete_desired_status(arow, unfinished_by_auto.get(aid, ()))
        automation_snapshot.append(
            {
                "automation_id": aid,
                "previous_status": str(arow.get("status") or "").strip().lower(),
                "desired_status": desired,
                "trigger_type": arow.get("trigger_type"),
                "cron_expression": arow.get("cron_expression"),
                "timezone": arow.get("timezone"),
                "next_run_at": _iso_or_none(arow.get("next_run_at")),
                "disable_reason": arow.get("disable_reason"),
            }
        )

    # 4. Skip initially locked pending/waiting executions and pause all personal automations.
    if locked_exec_ids:
        await cur.execute(
            """
            UPDATE automation_executions
            SET status = 'skipped',
                skip_reason = COALESCE(NULLIF(skip_reason, ''), 'member_removed'),
                completed_at = COALESCE(completed_at, clock_timestamp()),
                error_message = COALESCE(
                    NULLIF(error_message, ''),
                    'Skipped: member removed'
                )
            WHERE automation_execution_id = ANY(%s::uuid[])
            """,
            (locked_exec_ids,),
        )

    if automation_ids:
        await cur.execute(
            """
            UPDATE automations
            SET status = 'paused',
                next_run_at = NULL,
                updated_at = clock_timestamp()
            WHERE automation_id = ANY(%s::uuid[])
            """,
            (automation_ids,),
        )

        # 5. Re-scan pending/waiting executions AFTER automations are locked and paused
        #    so an execution claim_due_automations inserted between step 2 and step 3 is
        #    also skipped. SKIP LOCKED: waiting here while holding the automation row would
        #    deadlock with the managed hand-off branch; a row an executor holds right now
        #    is stopped by the removal worker's stop step (Step 2b).
        await cur.execute(
            """
            SELECT automation_execution_id::text AS automation_execution_id
            FROM automation_executions
            WHERE automation_id = ANY(%s::uuid[])
              AND status IN ('pending', 'waiting')
            ORDER BY automation_execution_id ASC
            FOR UPDATE SKIP LOCKED
            """,
            (automation_ids,),
        )
        extra_exec_ids = [
            str(r["automation_execution_id"]).strip()
            for r in (await cur.fetchall() or [])
            if isinstance(r, Mapping) and str(r.get("automation_execution_id") or "").strip()
        ]
        if extra_exec_ids:
            await cur.execute(
                """
                UPDATE automation_executions
                SET status = 'skipped',
                    skip_reason = COALESCE(NULLIF(skip_reason, ''), 'member_removed'),
                    completed_at = COALESCE(completed_at, clock_timestamp()),
                    error_message = COALESCE(
                        NULLIF(error_message, ''),
                        'Skipped: member removed'
                    )
                WHERE automation_execution_id = ANY(%s::uuid[])
                """,
                (extra_exec_ids,),
            )

    # Settle unsettled personal budget reservations.
    await cur.execute(
        """
        UPDATE dalton_budget_reservations
        SET state = 'settled',
            settled_at = COALESCE(settled_at, clock_timestamp()),
            settled_usd = COALESCE(settled_usd, GREATEST(reserved_usd, observed_usd)),
            settle_source = COALESCE(settle_source, 'conservative')
        WHERE user_id = %s
          AND state IN ('open', 'released', 'expired')
        """,
        (target_uid,),
    )

    # Close unfinished personal watchlist reconcile jobs without violating status CHECK constraint.
    await cur.execute(
        """
        UPDATE dalton_watchlist_reconcile_jobs
        SET status = 'completed',
            yaml_synced = TRUE,
            pending_tickers = '[]'::jsonb,
            claim_token = NULL,
            claim_expires_at = NULL,
            updated_at = clock_timestamp()
        WHERE user_id = %s
          AND (status IN ('pending', 'running', 'partial') OR yaml_synced = FALSE)
        """,
        (target_uid,),
    )

    # Cancel armed wakeups and market watch targets.
    await cur.execute(
        """
        UPDATE wakeups
        SET status = 'cancelled',
            cancelled_by = 'disabled',
            cancelled_at = clock_timestamp(),
            next_fire_at = NULL,
            updated_at = clock_timestamp()
        WHERE user_id = %s
          AND status = 'armed'
        """,
        (target_uid,),
    )
    await cur.execute(
        """
        UPDATE market_watch_targets
        SET status = 'cancelled',
            updated_at = clock_timestamp()
        WHERE user_id = %s
          AND status = 'armed'
        """,
        (target_uid,),
    )

    return automation_snapshot


async def _clear_personal_integrations_and_secrets_in_tx(
    conn: Any,
    cur: Any,
    *,
    target_uid: str,
    keep_machine_access: bool = False,
) -> None:
    """Clear personal OAuth integrations (serialized with ``_finalize_connection``) and personal secret tables."""
    # Acquire per-(user, provider) lifecycle advisory locks in deterministic ascending key order
    # so any in-flight OAuth _finalize_connection either commits before our delete or wakes after
    # our commit and sees the committed dalton_member_removals ledger row.
    life_keys = sorted(
        {lifecycle_lock_key(target_uid, provider) for provider in _INTEGRATION_PROVIDERS}
    )
    for lkey in life_keys:
        await cur.execute("SELECT pg_advisory_xact_lock(%s)", (lkey,))

    await cur.execute(
        """
        SELECT user_id, provider, service, oauth_client_id,
               provider_account_id, auth_epoch, access_token, refresh_token
        FROM dalton_user_integrations
        WHERE user_id = %s
        ORDER BY provider ASC, service ASC
        FOR UPDATE
        """,
        (target_uid,),
    )
    integration_rows = await cur.fetchall() or []

    await cur.execute(
        "DELETE FROM dalton_user_integrations WHERE user_id = %s",
        (target_uid,),
    )
    await cur.execute(
        "DELETE FROM dalton_user_integration_oauth_states WHERE user_id = %s",
        (target_uid,),
    )
    await cur.execute(
        """
        DELETE FROM dalton_user_integration_pending_confirmations
        WHERE user_id = %s
        RETURNING user_id, provider, service, oauth_client_id,
                  provider_account_id, access_token, refresh_token,
                  created_at, confirm_expires_at
        """,
        (target_uid,),
    )
    pending_confirm_rows = await cur.fetchall() or []

    # Queue at most one remote OAuth revocation ledger entry per Google (google_project, sub)
    # across pending confirmations and active connections, preferring the newest pending
    # confirmation token over an older formal connection token (matching disconnect flow).
    queued_google_groups: set[tuple[str, str]] = set()
    max_epoch_by_group: dict[tuple[str, str], int] = {}
    for irow in integration_rows:
        if not isinstance(irow, Mapping):
            continue
        if str(irow.get("provider") or "").strip().lower() != "google":
            continue
        cid_i = str(irow.get("oauth_client_id") or "").strip()
        sub_i = str(irow.get("provider_account_id") or "").strip()
        if not cid_i or not sub_i:
            continue
        gkey = (extract_google_project(cid_i), sub_i)
        ep = int(irow.get("auth_epoch") or 0)
        if ep > max_epoch_by_group.get(gkey, 0):
            max_epoch_by_group[gkey] = ep

    async def _queue_google_revoke(
        row: Mapping[str, Any],
        *,
        auth_epoch_upto: int,
    ) -> None:
        provider = str(row.get("provider") or "").strip().lower()
        if provider != "google":
            return
        oauth_client_id = str(row.get("oauth_client_id") or "").strip()
        provider_account_id = str(row.get("provider_account_id") or "").strip()
        if not oauth_client_id or not provider_account_id:
            return
        group_key = (extract_google_project(oauth_client_id), provider_account_id)
        if group_key in queued_google_groups:
            return
        raw_tok = row.get("refresh_token")
        if raw_tok is None:
            raw_tok = row.get("access_token")
        if raw_tok is None:
            return
        queued_google_groups.add(group_key)
        await insert_purge_ledger(
            user_id=target_uid,
            provider="google",
            service=str(row.get("service") or "").strip().lower() or None,
            oauth_client_id=oauth_client_id,
            provider_account_id=provider_account_id,
            auth_epoch_upto=auth_epoch_upto,
            trigger_reason="member_removed",
            local_purge_status=LocalPurgeStatus.NOT_REQUIRED,
            purged_max_turn_by_thread={},
            remote_revoke_status=RemoteRevokeStatus.PENDING,
            encrypted_revoke_token=bytes(raw_tok),
            conn=conn,
        )

    epoch_min = datetime.min.replace(tzinfo=timezone.utc)
    sorted_pending = sorted(
        (r for r in pending_confirm_rows if isinstance(r, Mapping)),
        key=lambda r: (
            _as_utc(r.get("created_at")) or epoch_min,
            _as_utc(r.get("confirm_expires_at")) or epoch_min,
        ),
        reverse=True,
    )
    for prow in sorted_pending:
        cid_p = str(prow.get("oauth_client_id") or "").strip()
        sub_p = str(prow.get("provider_account_id") or "").strip()
        gkey_p = (extract_google_project(cid_p), sub_p) if cid_p and sub_p else None
        await _queue_google_revoke(
            prow,
            auth_epoch_upto=max_epoch_by_group.get(gkey_p, 0) if gkey_p is not None else 0,
        )

    for irow in integration_rows:
        if isinstance(irow, Mapping):
            await _queue_google_revoke(
                irow, auth_epoch_upto=int(irow.get("auth_epoch") or 0)
            )
    await cur.execute(
        """
        UPDATE dalton_integration_action_approvals
        SET status = 'expired',
            consumed_at = COALESCE(consumed_at, clock_timestamp())
        WHERE caller_user_id = %s
          AND status IN ('pending', 'executing')
        """,
        (target_uid,),
    )

    for table in _PERSONAL_SECRET_TABLES:
        if keep_machine_access and table in _MACHINE_ACCESS_TABLES:
            continue
        await cur.execute(f"DELETE FROM {table} WHERE user_id = %s", (target_uid,))


async def _revoke_roster_and_tokens_in_tx(
    conn: Any,
    cur: Any,
    *,
    target_uid: str,
    email_snapshot: str,
    db_now: datetime,
) -> list[tuple[str, int]]:
    """Delete roster rows, revoke invites/sessions/MCP/CLI/LiveFS/data tokens; return revoked MCP grants."""
    # 1. Roster four tables + unredeemed invites created by target.
    await cur.execute(
        "DELETE FROM dalton_user_roles WHERE user_id = %s",
        (target_uid,),
    )
    if email_snapshot:
        await cur.execute(
            "DELETE FROM dalton_members WHERE LOWER(BTRIM(email)) = LOWER(BTRIM(%s))",
            (email_snapshot,),
        )
        await cur.execute(
            "DELETE FROM dalton_roster_pending WHERE LOWER(BTRIM(email_norm)) = LOWER(BTRIM(%s))",
            (email_snapshot,),
        )
    await cur.execute(
        "DELETE FROM dalton_pending_roles_by_uuid WHERE user_id = %s",
        (target_uid,),
    )
    await cur.execute(
        """
        UPDATE dalton_invites
        SET revoked_at = clock_timestamp()
        WHERE created_by_user_id = %s
          AND used_at IS NULL
          AND revoked_at IS NULL
        """,
        (target_uid,),
    )

    # 2. Local sessions (reuses per-account advisory lock) + refresh token history.
    await revoke_all_user_sessions(
        target_uid,
        reason="member_removed",
        conn=conn,
        now=db_now,
    )
    await cur.execute(
        "DELETE FROM dalton_local_refresh_tokens WHERE user_id = %s",
        (target_uid,),
    )

    # 3. MCP OAuth grants (lock grant rows before refresh tokens, matching oauth.py lock order) + PATs.
    await cur.execute(
        """
        SELECT id
        FROM dalton_mcp_oauth_grants
        WHERE user_id = %s
          AND revoked_at IS NULL
        ORDER BY id ASC
        FOR UPDATE
        """,
        (target_uid,),
    )
    await cur.execute(
        """
        UPDATE dalton_mcp_oauth_grants
        SET revoked_at = COALESCE(revoked_at, clock_timestamp()),
            revoked_reason = COALESCE(revoked_reason, 'member_removed'),
            version = version + 1,
            updated_at = clock_timestamp()
        WHERE user_id = %s
          AND revoked_at IS NULL
        RETURNING id::text AS id, version
        """,
        (target_uid,),
    )
    revoked_mcp_grants: list[tuple[str, int]] = []
    for grow in await cur.fetchall() or []:
        if isinstance(grow, Mapping) and grow.get("id"):
            revoked_mcp_grants.append(
                (str(grow["id"]), int(grow.get("version") or 1))
            )

    await cur.execute(
        """
        UPDATE dalton_mcp_oauth_refresh_tokens
        SET revoked_at = COALESCE(revoked_at, clock_timestamp())
        WHERE user_id = %s
          AND revoked_at IS NULL
        """,
        (target_uid,),
    )
    await cur.execute(
        """
        UPDATE dalton_mcp_pats
        SET revoked_at = COALESCE(revoked_at, clock_timestamp())
        WHERE user_id = %s
          AND revoked_at IS NULL
        """,
        (target_uid,),
    )

    # 4. Own computer CLI & LiveFS tokens.
    await cur.execute(
        """
        DELETE FROM computer_cli_tokens
        WHERE computer_id IN (
            SELECT computer_id FROM computers WHERE user_id = %s
        )
        """,
        (target_uid,),
    )
    await cur.execute(
        """
        DELETE FROM livefs_tokens
        WHERE computer_id IN (
            SELECT computer_id FROM computers WHERE user_id = %s
        )
        """,
        (target_uid,),
    )

    # 5. Own + shared computer data token revocation tombstones (reusing same transaction conn).
    computer_ids = await computer_data_tokens_db.list_computers_for_member_revocation(
        target_uid, conn=conn
    )
    for cid in computer_ids:
        await computer_data_tokens_db.revoke(
            cid,
            member=target_uid,
            conn=conn,
            defer_settle=True,
        )

    return revoked_mcp_grants


async def _post_commit_invalidate(
    target_uid: str,
    revoked_mcp_grants: list[tuple[str, int]],
) -> None:
    """Evict in-process caches and broadcast cross-worker invalidations after commit."""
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

    if revoked_mcp_grants:
        try:
            from src.dalton.mcp_gateway.oauth import (
                _write_revocation_tombstone_and_purge_cache,
            )

            for grant_id, version in revoked_mcp_grants:
                try:
                    await _write_revocation_tombstone_and_purge_cache(
                        grant_id, min_version=version
                    )
                except Exception:
                    logger.debug(
                        "[member_removal_phase1] best-effort MCP grant tombstone failed grant_id=%s",
                        grant_id,
                        exc_info=True,
                    )
        except Exception:
            pass

    await publish_member_removal_changed(target_uid)


async def execute_member_removal_phase1(
    *,
    actor_user_id: str,
    target_user_id: str,
    keep_data: bool,
    client_ip: str | None = None,
    allow_internal_transfer: bool = True,
    expected_mode: str | None = None,
) -> dict[str, Any]:
    """Atomically execute Phase 1 member removal cutoff in a single PostgreSQL transaction.

    ``expected_mode`` is the mode the admin confirmed; when given and the mode
    computed under the locks differs (the tier changed meanwhile), nothing is
    written and ``RemovalModeChangedError`` is raised.

    Returns the inserted ``dalton_member_removals`` ledger row as a dict.
    """
    actor_uid = str(actor_user_id or "").strip()
    target_uid = str(target_user_id or "").strip()
    if not actor_uid or is_company_system_user(actor_uid):
        raise HTTPException(status_code=403, detail="Administrator privileges required")
    if not target_uid or is_company_system_user(target_uid):
        raise HTTPException(status_code=400, detail="Valid target_user_id is required")

    revoked_mcp_grants: list[tuple[str, int]] = []
    removal_row: dict[str, Any]

    async with get_db_connection() as conn:
        async with conn.transaction():
            # 0. Transaction lock timeout
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SET LOCAL lock_timeout = '5s'")

            # 1. Outermost model catalog shared lock
            await acquire_catalog_shared_lock(conn)

            async with conn.cursor(row_factory=dict_row) as cur:
                # 2. Target account session advisory lock (reentrant with revoke_all_user_sessions)
                await cur.execute(
                    "SELECT pg_advisory_xact_lock(%s)",
                    (account_advisory_lock_key(target_uid),),
                )

                # 3. Lock Layer 0a: lock all admins + actor + target in deterministic C-collation order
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
                admin_ids: set[str] = set()
                role_by_uid: dict[str, str] = {}
                for rrow in role_rows:
                    if not isinstance(rrow, Mapping):
                        continue
                    ruid = str(rrow.get("user_id") or "").strip()
                    rtier = str(rrow.get("tier") or "").strip().lower()
                    if ruid and rtier in VALID_ROLE_TIERS:
                        role_by_uid[ruid] = rtier
                        if rtier == "admin":
                            admin_ids.add(ruid)

                # Re-verify actor is still an active admin and not in an active removal phase.
                if actor_uid not in admin_ids or await member_removals_db.has_active_member_removal(
                    actor_uid, conn=conn
                ):
                    raise HTTPException(
                        status_code=403,
                        detail="Administrator privileges required",
                    )

                # Self-removal protection (HTTP 409).
                if target_uid == actor_uid:
                    raise SelfRemovalProtectedError()

                # Reject if target is already in an active blocking removal phase (HTTP 409).
                if await member_removals_db.has_active_member_removal(
                    target_uid, conn=conn
                ):
                    raise HTTPException(
                        status_code=409,
                        detail="Member is already removed or being removed",
                    )

                # Verify target exists in users & dalton_user_roles.
                previous_tier = role_by_uid.get(target_uid)
                await cur.execute(
                    "SELECT user_id, email, name FROM users WHERE user_id = %s",
                    (target_uid,),
                )
                user_row = await cur.fetchone()
                if previous_tier is None or not isinstance(user_row, Mapping):
                    raise HTTPException(status_code=404, detail="Member not found")

                # Last-admin protection (HTTP 409): at least 1 active admin must remain.
                if target_uid in admin_ids and len(admin_ids) <= 1:
                    raise LastAdminProtectedError()

                # Credential-holder protection (HTTP 409).
                await cur.execute(
                    """
                    SELECT holder_user_id
                    FROM dalton_credential_holder
                    WHERE singleton_id = 1
                    FOR SHARE
                    """
                )
                holder_row = await cur.fetchone()
                if (
                    isinstance(holder_row, Mapping)
                    and str(holder_row.get("holder_user_id") or "").strip() == target_uid
                ):
                    raise CredentialHolderProtectedError()

                # Read post-lock DB clock for consistent timestamps and 30-day purge deadline.
                await cur.execute(
                    """
                    SELECT clock_timestamp() AS db_now,
                           clock_timestamp() + INTERVAL '30 days' AS purge_after_30d
                    """
                )
                clock_row = await cur.fetchone()
                db_now = (
                    _as_utc(clock_row["db_now"])
                    if isinstance(clock_row, Mapping) and clock_row.get("db_now") is not None
                    else datetime.now(timezone.utc)
                )
                assert db_now is not None
                purge_after_30d = (
                    _as_utc(clock_row["purge_after_30d"])
                    if isinstance(clock_row, Mapping)
                    and clock_row.get("purge_after_30d") is not None
                    else (db_now + timedelta(days=30))
                )
                assert purge_after_30d is not None

                email_snapshot = str(user_row.get("email") or "").strip().lower()
                raw_name = user_row.get("name")
                name_snapshot = (
                    str(raw_name).strip()
                    if isinstance(raw_name, str) and raw_name.strip()
                    else None
                )

                mode, phase, step, purge_after, coverage_unbound = _resolve_removal_plan(
                    previous_tier=previous_tier,
                    keep_data=bool(keep_data),
                    purge_after_30d=purge_after_30d,
                )
                if expected_mode is not None and expected_mode != mode:
                    raise RemovalModeChangedError()
                if mode == "transfer_to_admin" and not allow_internal_transfer:
                    raise InternalTransferDisabledError()
                # An early refusal; ``transfer_db`` checks again under the stand-in lock.
                if mode == "transfer_to_admin" and await home_handback_pending(cur, target_uid):
                    raise HomeHandbackPendingError()

                # 4. Channel unbind (Level 1 -> Weixin helper -> Level 6 -> Level 7).
                await _unbind_channels_in_tx(
                    cur,
                    target_uid=target_uid,
                    actor_uid=actor_uid,
                )

                # 5. Pause personal automations (execution FOR UPDATE OF e -> lock_user_automations -> automations FOR UPDATE).
                automation_snapshot = await _pause_personal_automations_and_alerts_in_tx(
                    conn,
                    cur,
                    target_uid=target_uid,
                )

                # 6a. Roster 4 tables, unredeemed invites, local sessions & refresh tokens,
                #     MCP tokens, own CLI/LiveFS tokens, own + shared computer data tokens.
                revoked_mcp_grants = await _revoke_roster_and_tokens_in_tx(
                    conn,
                    cur,
                    target_uid=target_uid,
                    email_snapshot=email_snapshot,
                    db_now=db_now,
                )

                # 6b. Personal integrations (under lifecycle locks) & personal secret tables.
                await _clear_personal_integrations_and_secrets_in_tx(
                    conn,
                    cur,
                    target_uid=target_uid,
                    keep_machine_access=mode == "transfer_to_admin",
                )

                # 6c. Disable Chief of Staff read/write sharing toggle.
                await disable_user_cos_sharing(target_uid, conn=conn)

                # 6d. Insert authoritative ledger row in dalton_member_removals.
                removal_row = await member_removals_db.insert_member_removal(
                    target_user_id=target_uid,
                    actor_user_id=actor_uid,
                    mode=mode,
                    phase=phase,
                    step=step,
                    previous_tier=previous_tier,
                    email_snapshot=email_snapshot,
                    name_snapshot=name_snapshot,
                    purge_after=purge_after,
                    runtime_stopped=False,
                    supabase_synced=not is_dalton_supabase_auth_enabled(),
                    coverage_unbound=coverage_unbound,
                    coverage_restored=True,
                    automation_snapshot=automation_snapshot,
                    summary_json={},
                    conn=conn,
                )

                # 6e. Append tamper-proof role audit entry.
                await record_role_audit(
                    target_user_id=target_uid,
                    actor_user_id=actor_uid,
                    action="remove_member",
                    previous_tier=previous_tier,
                    new_tier=None,
                    client_ip=client_ip,
                    conn=conn,
                )

    # 7. Post-commit cache evictions and Redis Pub/Sub invalidation broadcast.
    await _post_commit_invalidate(target_uid, revoked_mcp_grants)
    return removal_row
