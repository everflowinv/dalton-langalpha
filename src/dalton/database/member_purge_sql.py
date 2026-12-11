"""Raw psycopg3 SQL for 30-day expired member purge (Lane 245 Step 2d).

Implements the PostgreSQL ledger claim/fencing queries and ``purge_db``
single-transaction identity & personal-config cleanup + ``users`` row
anonymization per ``docs/dalton/design/member-removal.md`` §6.2 and §10:

- Never executes ``DELETE FROM users`` and never deletes attachments/uploads/
  transcriptions (``purge_storage`` takes those with their objects), storage
  objects, content-addressed blobs, or channel delivery / inbound-event /
  automation-run ledgers. The member's private workspaces, threads and
  ``store`` rows go in the earlier ``purge_sandboxes`` and ``purge_checkpoints``
  steps; ``execute_purge_content_in_tx`` deletes the content rows the plan
  frozen in ``purge_prepare`` lists (design §11.3).
- Deletes strictly personal credentials, local auth sessions/credentials/roles,
  integrations, secrets, OAuth tokens, MCP personal grants & PATs, personal
  channel identities & bindings, and personal settings, then anonymizes the
  ``users`` row in place.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from src.dalton.database.member_removals import (
    _LEDGER_COLS,
    _normalize_row,
)
from src.server.database.pool import get_db_connection

PURGE_STEP_ORDER: tuple[str, ...] = (
    "purge_prepare",
    "purge_sandboxes",
    "purge_checkpoints",
    "purge_db",
    "purge_storage",
    "purge_auth",
    "done",
)
PURGE_ACTIVE_STEPS: frozenset[str] = frozenset(PURGE_STEP_ORDER[:-1])


# ---------------------------------------------------------------------------
# Ledger claim & fenced step transitions (design §6.2)
# ---------------------------------------------------------------------------


async def claim_expired_trashed_member_removal(
    *,
    worker_id: str,
    lease_seconds: int = 120,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Atomically claim one expired ``trash_30d`` row (``purge_after <= clock_timestamp()``).

    Performs full lease takeover per design §6.2: transitions ``phase='trashed'``
    to ``phase='purging', step='purge_prepare'``, increments ``attempt_gen``
    (immediately fencing out any lingering ``trashed``-phase worker), and sets
    a fresh lease. Mutually exclusive with ``restore_member`` which requires
    ``purge_after > clock_timestamp()``.
    """
    wid = str(worker_id or "").strip()
    if not wid:
        raise ValueError("worker_id is required")
    lease_s = max(1, int(lease_seconds))

    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                UPDATE dalton_member_removals
                SET phase = 'purging',
                    step = 'purge_prepare',
                    attempt_gen = attempt_gen + 1,
                    lease_owner = %(worker_id)s,
                    lease_expires_at = clock_timestamp() + make_interval(secs => %(lease_seconds)s),
                    attempt_count = 0,
                    last_error = NULL,
                    next_retry_at = clock_timestamp(),
                    updated_at = clock_timestamp()
                WHERE removal_id = (
                    SELECT removal_id
                    FROM dalton_member_removals
                    WHERE phase = 'trashed'
                      AND mode = 'trash_30d'
                      AND purge_after <= clock_timestamp()
                    ORDER BY purge_after ASC, removal_id ASC
                    FOR UPDATE SKIP LOCKED
                    LIMIT 1
                )
                RETURNING {_LEDGER_COLS}
                """,
                {
                    "worker_id": wid,
                    "lease_seconds": lease_s,
                },
            )
            return _normalize_row(await cur.fetchone())


async def claim_due_purging_member_removal(
    *,
    worker_id: str,
    lease_seconds: int = 120,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Atomically claim one due ``phase='purging'`` ``trash_30d`` row for resume/retry.

    Uses ``FOR UPDATE SKIP LOCKED`` and increments ``attempt_gen``. Aligned with
    ``idx_dalton_member_removals_worker_due``.
    """
    wid = str(worker_id or "").strip()
    if not wid:
        raise ValueError("worker_id is required")
    lease_s = max(1, int(lease_seconds))

    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                UPDATE dalton_member_removals
                SET attempt_gen = attempt_gen + 1,
                    lease_owner = %(worker_id)s,
                    lease_expires_at = clock_timestamp() + make_interval(secs => %(lease_seconds)s),
                    updated_at = clock_timestamp()
                WHERE removal_id = (
                    SELECT removal_id
                    FROM dalton_member_removals
                    WHERE phase = 'purging'
                      AND mode = 'trash_30d'
                      AND next_retry_at <= clock_timestamp()
                      AND (
                          lease_expires_at IS NULL
                          OR lease_expires_at <= clock_timestamp()
                      )
                    ORDER BY next_retry_at ASC, removal_id ASC
                    FOR UPDATE SKIP LOCKED
                    LIMIT 1
                )
                RETURNING {_LEDGER_COLS}
                """,
                {
                    "worker_id": wid,
                    "lease_seconds": lease_s,
                },
            )
            return _normalize_row(await cur.fetchone())


async def advance_member_purge_step(
    *,
    removal_id: str,
    expected_attempt_gen: int,
    expected_step: str,
    next_step: str,
    runtime_stopped: bool | None = None,
    coverage_unbound: bool | None = None,
    summary_patch: Mapping[str, Any] | None = None,
    lease_seconds: int = 120,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Advance (or checkpoint progress within) ``phase='purging'`` under live-lease fence.

    Fences on ``removal_id``, ``attempt_gen``, ``phase = 'purging'``,
    ``step = expected_step``, AND ``lease_expires_at > clock_timestamp()``.
    Returns the updated row, or ``None`` if fenced out.
    """
    rid = str(removal_id or "").strip()
    if not rid:
        return None
    exp_step = str(expected_step or "").strip().lower()
    nxt_step = str(next_step or "").strip().lower()
    if exp_step not in PURGE_ACTIVE_STEPS or nxt_step not in PURGE_ACTIVE_STEPS:
        raise ValueError(f"Invalid purge step transition: {expected_step!r} -> {next_step!r}")
    lease_s = max(1, int(lease_seconds))
    patch_payload = Jsonb(dict(summary_patch)) if summary_patch is not None else None

    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                UPDATE dalton_member_removals
                SET step = %(next_step)s,
                    runtime_stopped = COALESCE(%(runtime_stopped)s::boolean, runtime_stopped),
                    coverage_unbound = COALESCE(%(coverage_unbound)s::boolean, coverage_unbound),
                    summary_json = CASE
                        WHEN %(summary_patch)s::jsonb IS NOT NULL
                        THEN COALESCE(summary_json, '{{}}'::jsonb) || %(summary_patch)s::jsonb
                        ELSE summary_json
                    END,
                    lease_expires_at = clock_timestamp() + make_interval(secs => %(lease_seconds)s),
                    attempt_count = 0,
                    last_error = NULL,
                    updated_at = clock_timestamp()
                WHERE removal_id = %(removal_id)s::uuid
                  AND attempt_gen = %(expected_attempt_gen)s
                  AND phase = 'purging'
                  AND step = %(expected_step)s
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at > clock_timestamp()
                RETURNING {_LEDGER_COLS}
                """,
                {
                    "removal_id": rid,
                    "expected_attempt_gen": int(expected_attempt_gen),
                    "expected_step": exp_step,
                    "next_step": nxt_step,
                    "runtime_stopped": runtime_stopped,
                    "coverage_unbound": coverage_unbound,
                    "summary_patch": patch_payload,
                    "lease_seconds": lease_s,
                },
            )
            return _normalize_row(await cur.fetchone())


async def lock_live_member_purge(
    conn: Any,
    *,
    removal_id: str,
    expected_attempt_gen: int,
    expected_step: str,
) -> bool:
    """Lock the ledger row inside the caller's write transaction if this worker still holds it.

    ``FOR UPDATE`` keeps a takeover (``attempt_gen + 1``) from landing before the
    caller commits; ``False`` means the claim is gone and the caller must roll back.
    """
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            """
            SELECT removal_id
            FROM dalton_member_removals
            WHERE removal_id = %(removal_id)s::uuid
              AND attempt_gen = %(expected_attempt_gen)s
              AND phase = 'purging'
              AND step = %(expected_step)s
              AND lease_expires_at IS NOT NULL
              AND lease_expires_at > clock_timestamp()
            FOR UPDATE
            """,
            {
                "removal_id": str(removal_id),
                "expected_attempt_gen": int(expected_attempt_gen),
                "expected_step": str(expected_step),
            },
        )
        return await cur.fetchone() is not None


async def commit_member_purge_done(
    *,
    removal_id: str,
    expected_attempt_gen: int,
    summary_patch: Mapping[str, Any] | None = None,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Atomically finalize ``phase='purging', step='purge_auth'`` -> ``phase='purged', step='done'``."""
    rid = str(removal_id or "").strip()
    if not rid:
        return None
    patch_payload = Jsonb(dict(summary_patch)) if summary_patch is not None else None

    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                UPDATE dalton_member_removals
                SET phase = 'purged',
                    step = 'done',
                    supabase_synced = TRUE,
                    settled_at = clock_timestamp(),
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    attempt_count = 0,
                    last_error = NULL,
                    summary_json = CASE
                        WHEN %(summary_patch)s::jsonb IS NOT NULL
                        THEN COALESCE(summary_json, '{{}}'::jsonb) || %(summary_patch)s::jsonb
                        ELSE summary_json
                    END,
                    updated_at = clock_timestamp()
                WHERE removal_id = %(removal_id)s::uuid
                  AND attempt_gen = %(expected_attempt_gen)s
                  AND phase = 'purging'
                  AND step = 'purge_auth'
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at > clock_timestamp()
                RETURNING {_LEDGER_COLS}
                """,
                {
                    "removal_id": rid,
                    "expected_attempt_gen": int(expected_attempt_gen),
                    "summary_patch": patch_payload,
                },
            )
            return _normalize_row(await cur.fetchone())


# ---------------------------------------------------------------------------
# Step 2 (purge_db): Identity & personal-config cleanup + users anonymization
# ---------------------------------------------------------------------------


# Strictly personal identity, credential, integration, secret, OAuth, MCP
# personal grant/PAT, channel identity/binding, and personal settings tables
# deleted by user_id in child-before-parent order.
#
# Content, workspace, thread, checkpoint, store, computer/sandbox, attachment /
# upload / transcription, blob, and channel delivery / inbound-event /
# automation-run / watch / audit ledger tables are intentionally untouched.
_PERSONAL_IDENTITY_AND_CONFIG_TABLES_IN_ORDER: tuple[tuple[str, str], ...] = (
    # Local auth credentials, sessions & roles
    ("dalton_local_refresh_tokens", "user_id"),
    ("dalton_local_sessions", "user_id"),
    ("dalton_local_credentials", "user_id"),
    ("dalton_user_roles", "user_id"),
    ("dalton_pending_roles_by_uuid", "user_id"),
    # MCP personal OAuth grants & PATs (child refresh tokens before grants)
    ("dalton_mcp_oauth_refresh_tokens", "user_id"),
    ("dalton_mcp_oauth_grants", "user_id"),
    ("dalton_mcp_pats", "user_id"),
    # Personal integrations (credentials & OAuth state only; audit ledgers kept)
    ("dalton_user_integrations", "user_id"),
    ("dalton_user_integration_oauth_states", "user_id"),
    ("dalton_user_integration_pending_confirmations", "user_id"),
    # Personal channel identities & bindings ONLY (never delete deliveries,
    # inbound events, automation runs, thread watches, session generations,
    # background runs, action tokens, context-menu drafts, or weixin_state).
    ("dalton_channel_weixin_login_sessions", "user_id"),
    # Weixin account rows stay (ledgers reference them via SET NULL FKs); their tokens
    # are deleted separately in execute_purge_db_in_tx.
    ("dalton_channel_identities", "user_id"),
    ("dalton_channel_user_settings", "user_id"),
    ("dalton_channel_bind_codes", "user_id"),
    # Personal API keys, OAuth tokens, vault secrets, MCP connectors & SSH keys
    ("user_api_keys", "user_id"),
    ("user_firecrawl_accounts", "user_id"),
    ("claude_code_plan", "user_id"),
    ("claude_code_custody", "user_id"),
    ("user_oauth_tokens", "user_id"),
    ("user_vault_secrets", "user_id"),
    ("user_mcp_tool_schemas", "user_id"),
    ("user_mcp_builtin_disables", "user_id"),
    ("mcp_oauth_pending", "user_id"),
    ("mcp_description_jobs", "user_id"),
    ("user_ssh_keys", "user_id"),
    ("ssh_tunnels", "user_id"),
    ("user_mcp_servers", "user_id"),
    # Personal skills before the plugins that own some of them (``ON DELETE RESTRICT``);
    # ``plugin_subagents`` go with their plugin. The skills' archive objects are dropped
    # after commit (``select_skill_archive_keys``).
    ("user_skills", "user_id"),
    ("user_subagents", "user_id"),
    ("user_plugins", "user_id"),
    # Personal settings & preferences
    ("user_preferences", "user_id"),
    ("dalton_user_settings", "user_id"),
    ("onboarding_progress", "user_id"),
    ("push_devices", "user_id"),
    ("trading_permissions", "user_id"),
    ("dalton_plugin_disable_overrides", "user_id"),
    ("dalton_user_sharing", "user_id"),
    ("dalton_budget_task_caps", "user_id"),
    ("dalton_budget_config", "user_id"),
)


async def select_skill_archive_keys(conn: Any, user_id: str) -> list[str]:
    """Object keys of the member's skill archives, read before ``execute_purge_db_in_tx``
    deletes their rows, for the caller to drop once that commits."""
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT DISTINCT archive_key FROM user_skills"
            " WHERE user_id = %s AND archive_key IS NOT NULL ORDER BY archive_key",
            (str(user_id),),
        )
        return [str(r["archive_key"]) for r in await cur.fetchall()]


async def execute_purge_db_in_tx(
    conn: Any,
    *,
    target_user_id: str,
) -> dict[str, int]:
    """Execute Step 2 (``purge_db``): delete personal credentials/config and anonymize ``users``.

    Never deletes ``users``, ``workspaces``, threads, attachments/uploads/transcriptions,
    computers, blobs, or any delivery/inbound/automation-run ledgers. Caller MUST hold an
    open transaction and commit the fenced ledger advance (``purge_db -> purge_storage``)
    inside the SAME transaction so a lost lease rolls back every change atomically.
    """
    uid = str(target_user_id or "").strip()
    stats: dict[str, int] = {}

    async with conn.cursor() as cur:
        # 1. The legacy global dalton_channel_weixin_context_tokens table is keyed by WeChat
        #    identity, which another member may hold by now, so it is left untouched.
        weixin_tokens_deleted = 0
        await cur.execute(
            """
            DELETE FROM dalton_channel_weixin_account_tokens
            WHERE account_id IN (
                SELECT account_id
                FROM dalton_channel_weixin_accounts
                WHERE user_id = %s
            )
            """,
            (uid,),
        )
        weixin_tokens_deleted += max(0, int(cur.rowcount or 0))
        stats["weixin_token_rows"] = weixin_tokens_deleted

        # 2. Delete strictly personal identity, credential, integration, channel
        #    identity/binding, and settings tables in child-before-parent order.
        #    Note: dalton_members and dalton_roster_pending were already cleaned in
        #    Phase 1 and are NOT re-deleted by email_snapshot here so a new UUID
        #    with the same email can join the roster normally.
        personal_deleted = 0
        await cur.execute(
            "DELETE FROM dalton_channel_weixin_account_tokens WHERE account_id IN "
            "(SELECT account_id FROM dalton_channel_weixin_accounts WHERE user_id = %s)",
            (uid,),
        )
        personal_deleted = max(0, int(cur.rowcount or 0))
        for table_name, user_col in _PERSONAL_IDENTITY_AND_CONFIG_TABLES_IN_ORDER:
            await cur.execute(
                f"DELETE FROM {table_name} WHERE {user_col} = %s",
                (uid,),
            )
            personal_deleted += max(0, int(cur.rowcount or 0))
        stats["personal_config_rows"] = personal_deleted

        # 3. Anonymize users row in place into an unloginable placeholder so
        #    all workspaces, threads, files, and team assets stay intact in place.
        await cur.execute(
            """
            UPDATE users
            SET email = NULL,
                name = NULL,
                avatar_url = NULL,
                timezone = NULL,
                locale = NULL,
                last_login_at = NULL,
                computer_choice = NULL,
                onboarding_completed = FALSE,
                byok_enabled = FALSE,
                personalization_completed = FALSE,
                auth_provider = 'purged',
                updated_at = clock_timestamp()
            WHERE user_id = %s
            """,
            (uid,),
        )
        stats["users_anonymized"] = max(0, int(cur.rowcount or 0))

    return stats


# Per-user tables the expired purge deletes outright (design §3.2 row 8, §11.1 P7):
# personal watchlist (``dalton_coverage`` before ``dalton_coverage_groups``) and daily plans.
_PERSONAL_CONTENT_TABLES_IN_ORDER: tuple[str, ...] = (
    "dalton_coverage",
    "dalton_coverage_groups",
    "dalton_earnings_calendar_mirror",
    "dalton_watchlist_tier_policies",
    "dalton_watchlist_reconcile_jobs",
    "dalton_watchlist_custom_columns",
    "dalton_watchlist_views",
    "dalton_watchlist_user_state",
    "dalton_watchlist_confirm_snapshots",
    "dalton_daily_plans",
)


async def execute_purge_content_in_tx(
    conn: Any,
    *,
    target_user_id: str,
    workspace_ids: Sequence[str],
    thread_ids: Sequence[str],
    drive_space_ids: Sequence[str],
    automation_ids: Sequence[str],
) -> dict[str, int]:
    """Delete the frozen plan's content rows (design §11.3 ``purge_db``) in the caller's transaction.

    ``workspace_files`` and ``share_links`` of the plan's workspaces (``W_del``;
    the links cascade to artifacts, comments, monitors, shared documents and
    org library items) except those a colleague's thread made and the member
    never published: a link whose ``created_thread_id`` names a thread still
    there and outside the plan's ``thread_ids`` (``T_del``), never shared and
    with no version cut, stays with its comments. A link in the member's
    workspace is published under the member as its owner, so a shared or
    versioned one is the member's share and goes (D1(a)). The plan's personal
    drive spaces (cascading their entries, contents and versions) and automations (cascading executions), and
    the member's personal watchlist and daily plans. Attachment, upload and
    transcription rows wait for ``purge_storage``. Rows already gone delete
    nothing, so a retried step converges.
    """
    uid = str(target_user_id or "").strip()
    stats: dict[str, int] = {}
    async with conn.cursor() as cur:
        for name, sql, ids, *extra in (
            (
                "workspace_files",
                "DELETE FROM workspace_files WHERE workspace_id = ANY(%s::uuid[])",
                workspace_ids,
            ),
            (
                "share_links",
                "DELETE FROM share_links sl WHERE sl.workspace_id = ANY(%s::uuid[]) "
                "AND NOT (sl.shared_at IS NULL AND sl.latest_seq = 0 "
                "AND EXISTS (SELECT 1 FROM conversation_threads t "
                "WHERE t.conversation_thread_id = sl.created_thread_id "
                "AND NOT (t.conversation_thread_id = ANY(%s::uuid[]))))",
                workspace_ids,
                list(thread_ids),
            ),
            (
                "drive_spaces",
                "DELETE FROM drive_spaces WHERE space_id = ANY(%s::uuid[])",
                drive_space_ids,
            ),
            (
                "automations",
                "DELETE FROM automations WHERE automation_id = ANY(%s::uuid[])",
                automation_ids,
            ),
        ):
            stats[name] = 0
            if ids:
                await cur.execute(sql, (list(ids), *extra))
                stats[name] = max(0, int(cur.rowcount or 0))
        personal = 0
        for table_name in _PERSONAL_CONTENT_TABLES_IN_ORDER:
            await cur.execute(f"DELETE FROM {table_name} WHERE user_id = %s", (uid,))
            personal += max(0, int(cur.rowcount or 0))
        stats["personal_content_rows"] = personal
    return stats


__all__ = [
    "PURGE_ACTIVE_STEPS",
    "PURGE_STEP_ORDER",
    "advance_member_purge_step",
    "claim_due_purging_member_removal",
    "claim_expired_trashed_member_removal",
    "commit_member_purge_done",
    "execute_purge_content_in_tx",
    "execute_purge_db_in_tx",
    "lock_live_member_purge",
    "select_skill_archive_keys",
]
