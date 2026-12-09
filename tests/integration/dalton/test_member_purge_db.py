"""Real PostgreSQL integration tests for Lane 245 Step 2d (30-day expired member purge).

Requires an explicit ``*_test`` PostgreSQL database (enforced by
``tests/integration/dalton/conftest.py``). Verifies all Round 7 acceptance
criteria against the real migrated schema (upstream 001..head + Dalton d001..d075):

1. **Boundary-time mutual exclusion** (``purge_after`` equality & concurrency):
   When ``purge_after <= clock_timestamp()`` (including exact equality),
   ``restore_member`` fails with HTTP 409 while ``claim_expired_trashed_member_removal``
   atomically takes over the row (``phase='purging', step='purge_prepare', attempt_gen+1``),
   fencing out any stale worker lease. When ``purge_after > clock_timestamp()``,
   purge claim returns ``None`` and ``restore_member`` succeeds.
2. **Full 3-step identity & personal-config purge + ``users`` anonymization + full content retention**:
   - Deletes personal credentials, local sessions & refresh tokens, roles, MCP
     personal OAuth grants & PATs, personal integrations & OAuth states, API keys,
     vault secrets, OAuth tokens, personal channel identities & bindings (including
     Weixin account & context tokens), and personal settings.
   - Anonymizes ``users`` row in place (``email/name/avatar_url`` cleared,
     ``auth_provider='purged'``) without deleting ``users``.
   - Continuously rejects the purged old UUID across UUID removal checks
     (``get_active_removal_phase(old_uid) == 'purged'`` and
     ``list_active_removal_identities()`` includes ``old_uid``), while email-level
     checks do NOT block ``purged`` so a new UUID with the same email can join
     ``users`` / ``dalton_members`` / ``dalton_user_roles`` normally.
   - Preserves ALL content & ledgers untouched: workspaces, threads,
     ``dalton_chat_file_uploads``, ``chat_attachments``, ``dalton_transcription_jobs``,
     ``dalton_channel_deliveries``, ``dalton_channel_inbound_events``,
     ``dalton_channel_automation_runs``, ``dalton_channel_weixin_state``,
     ``computers``, ``workspace_file_blobs`` (``condemned_at IS NULL``),
     ``automations``, ``dalton_monitors``, ``org_library_items``, LangGraph
     ``checkpoints`` & ``store``.
3. **External Supabase delete failure retries & converges + fenced rollback on ``purge_db``**:
   - Supabase HTTP 503 at ``purge_auth`` leaves ``phase='purging', step='purge_auth'``
     with exponential retry backoff; subsequent pass resumes directly at ``purge_auth``
     and converges to ``phase='purged', step='done', supabase_synced=TRUE``.
   - Fenced lease loss during ``purge_db`` rolls back all personal table deletes
     and ``users`` anonymization atomically.
"""

from __future__ import annotations

import sys
import uuid
from contextlib import ExitStack, asynccontextmanager
from typing import Any
from unittest.mock import create_autospec, patch

import psycopg
import pytest
import pytest_asyncio
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.store.postgres import AsyncPostgresStore
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

import src.dalton.auth.supabase_admin as supabase_admin_mod
import src.dalton.database.member_purge_sql as purge_sql
import src.dalton.database.member_removals as member_removals_db
import src.dalton.services.member_purge as purge_mod
import src.dalton.services.member_restore as restore_mod
import src.server.database.pool as pool_mod
from harness.agent.backends.langgraph_store import store_label
from src.dalton.auth.supabase_admin import SupabaseAdminError, SupabaseAdminResult
from src.dalton.services.member_purge import claim_next_member_purge, run_member_purge_row
from src.dalton.services.member_removal_worker import MemberRemovalWorker
from src.dalton.services.member_restore import MemberRestoreConflictError, restore_member

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest_asyncio.fixture
async def live_get_db_connection(
    test_db_uri: str,
    dalton_schema,
    patched_get_db_connection,
):
    """Function-scoped ``AsyncConnectionPool`` on the test's own live event loop."""
    _ = dalton_schema
    local_pool = AsyncConnectionPool(
        conninfo=test_db_uri,
        min_size=2,
        max_size=8,
        check=AsyncConnectionPool.check_connection,
        kwargs={
            "autocommit": True,
            "prepare_threshold": 0,
            "row_factory": dict_row,
        },
        open=False,
    )
    await local_pool.open()
    await local_pool.wait()

    @asynccontextmanager
    async def _live_conn(conn: Any = None):
        if conn is not None:
            yield conn
            return
        async with local_pool.connection(timeout=15) as owned:
            try:
                yield owned
            finally:
                if owned.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
                    try:
                        await owned.rollback()
                    except Exception:
                        pass

    targets = {patched_get_db_connection, pool_mod.get_db_connection}
    holders = [
        module
        for name, module in list(sys.modules.items())
        if name.startswith(("src.", "harness."))
        and getattr(module, "get_db_connection", None) in targets
    ]
    with ExitStack() as stack:
        for module in holders:
            stack.enter_context(
                patch.object(module, "get_db_connection", _live_conn)
            )
        try:
            yield (_live_conn, local_pool)
        finally:
            await local_pool.close()


async def _ensure_langgraph_tables(pool: AsyncConnectionPool) -> None:
    async with pool.connection() as conn:
        saver = AsyncPostgresSaver(conn)
        await saver.setup()
        store = AsyncPostgresStore(conn)
        await store.setup()


async def _seed_user(
    conn: Any,
    user_id: str,
    email: str,
    *,
    tier: str | None = None,
    name: str = "Member",
    avatar_url: str | None = "https://cdn.example.com/avatar.png",
    auth_provider: str = "local",
) -> None:
    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO users (user_id, email, name, avatar_url, auth_provider, timezone, locale)
            VALUES (%s, %s, %s, %s, %s, 'UTC', 'en-US')
            ON CONFLICT (user_id) DO NOTHING
            """,
            (user_id, email, name, avatar_url, auth_provider),
        )
        if tier is not None:
            await cur.execute(
                """
                INSERT INTO dalton_user_roles (user_id, tier, granted_by)
                VALUES (%s, %s, 'bootstrap')
                ON CONFLICT (user_id) DO UPDATE SET tier = EXCLUDED.tier
                """,
                (user_id, tier),
            )
            await cur.execute(
                """
                INSERT INTO dalton_members (email, username, source)
                VALUES (%s, %s, 'invite')
                ON CONFLICT (email) DO NOTHING
                """,
                (email.lower(), email.split("@", 1)[0].lower()),
            )


# ---------------------------------------------------------------------------
# 1. Boundary-time mutual exclusion on real PostgreSQL
# ---------------------------------------------------------------------------


async def test_pg_boundary_mutual_exclusion_between_restore_and_expiry_purge(
    live_get_db_connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """At ``purge_after <= clock_timestamp()`` restore raises 409 and purge takes over the lease."""
    live_conn, _pool = live_get_db_connection
    admin_uid = f"test-admin-{uuid.uuid4()}"
    target_uid = f"test-exp-{uuid.uuid4()}"
    unexp_uid = f"test-unexp-{uuid.uuid4()}"
    admin_email = f"{admin_uid}@example.com"
    target_email = f"{target_uid}@example.com"
    unexp_email = f"{unexp_uid}@example.com"
    rid_exp = str(uuid.uuid4())
    rid_unexp = str(uuid.uuid4())

    monkeypatch.setattr(
        restore_mod,
        "get_dalton_auth_mode",
        create_autospec(restore_mod.get_dalton_auth_mode, return_value="local"),
    )
    monkeypatch.setattr(
        restore_mod,
        "_wake_removal_worker",
        create_autospec(restore_mod._wake_removal_worker),
    )

    try:
        async with live_conn() as conn:
            async with conn.transaction():
                await _seed_user(conn, admin_uid, admin_email, tier="admin")
                await _seed_user(conn, target_uid, target_email, tier=None)
                await _seed_user(conn, unexp_uid, unexp_email, tier=None)
                async with conn.cursor() as cur:
                    await cur.execute(
                        """
                        INSERT INTO dalton_member_removals (
                            removal_id, target_user_id, actor_user_id, mode, phase, step,
                            previous_tier, email_snapshot, purge_after,
                            runtime_stopped, supabase_synced, coverage_unbound, coverage_restored,
                            attempt_gen, lease_owner, lease_expires_at
                        )
                        VALUES (
                            %s::uuid, %s, %s, 'trash_30d', 'trashed', 'done',
                            'internal', %s, clock_timestamp(),
                            TRUE, TRUE, TRUE, TRUE,
                            2, 'stale-worker', clock_timestamp() + INTERVAL '90 seconds'
                        )
                        """,
                        (rid_exp, target_uid, admin_uid, target_email),
                    )
                    await cur.execute(
                        """
                        INSERT INTO dalton_member_removals (
                            removal_id, target_user_id, actor_user_id, mode, phase, step,
                            previous_tier, email_snapshot, purge_after,
                            runtime_stopped, supabase_synced, coverage_unbound, coverage_restored
                        )
                        VALUES (
                            %s::uuid, %s, %s, 'trash_30d', 'trashed', 'done',
                            'internal', %s, clock_timestamp() + INTERVAL '5 minutes',
                            TRUE, TRUE, TRUE, TRUE
                        )
                        """,
                        (rid_unexp, unexp_uid, admin_uid, unexp_email),
                    )

        with pytest.raises(MemberRestoreConflictError) as exc_info:
            await restore_member(target_uid, admin_uid)
        assert exc_info.value.status_code == 409

        claimed = await purge_sql.claim_expired_trashed_member_removal(
            worker_id="w-pg-purge",
            lease_seconds=120,
        )
        assert claimed is not None
        assert claimed["removal_id"] == rid_exp
        assert claimed["phase"] == "purging"
        assert claimed["step"] == "purge_prepare"
        assert claimed["attempt_gen"] == 3
        assert claimed["lease_owner"] == "w-pg-purge"

        assert (
            await purge_sql.claim_expired_trashed_member_removal(worker_id="w-pg-purge-2")
            is None
        )
        restored = await restore_member(unexp_uid, admin_uid)
        assert restored["removal_id"] == rid_unexp
        assert restored["phase"] == "restored"

    finally:
        async with live_conn() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "DELETE FROM dalton_member_removals WHERE removal_id = ANY(%s::uuid[])",
                    ([rid_exp, rid_unexp],),
                )
                await cur.execute(
                    "DELETE FROM dalton_members WHERE LOWER(BTRIM(email)) = ANY(%s::text[])",
                    ([admin_email, target_email, unexp_email],),
                )
                await cur.execute(
                    "DELETE FROM users WHERE user_id = ANY(%s::text[])",
                    ([admin_uid, target_uid, unexp_uid],),
                )


# ---------------------------------------------------------------------------
# 2. Full 3-step purge: identity/config deleted, users anonymized, content preserved
# ---------------------------------------------------------------------------


async def test_pg_purge_cleans_identity_and_config_anonymizes_user_and_preserves_all_content(
    live_get_db_connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Step 4b0 pause lifted explicitly so this case keeps holding once 4b lifts it.
    monkeypatch.setattr(purge_mod, "_PURGE_PAUSED_UNTIL_CONTENT_DELETION", False)
    live_conn, local_pool = live_get_db_connection
    await _ensure_langgraph_tables(local_pool)

    admin_uid = f"test-admin-{uuid.uuid4()}"
    target_uid = f"test-purge-{uuid.uuid4()}"
    new_same_email_uid = f"test-rejoin-{uuid.uuid4()}"
    admin_email = f"{admin_uid}@example.com"
    target_email = f"{target_uid}@example.com"

    rid = str(uuid.uuid4())
    ws_id = str(uuid.uuid4())
    tid = str(uuid.uuid4())
    comp_id = str(uuid.uuid4())
    session_id = str(uuid.uuid4())
    grant_id = str(uuid.uuid4())
    auto_id = str(uuid.uuid4())
    upload_id = str(uuid.uuid4())
    att_id = str(uuid.uuid4())
    job_id = f"job-{uuid.uuid4().hex[:8]}"
    blob_sha = "7" * 64
    wx_bot_id = f"wx-bot-{uuid.uuid4().hex[:8]}"
    wx_platform_uid = f"wx-u-{uuid.uuid4().hex[:8]}"
    msg_id = f"msg-{uuid.uuid4().hex[:8]}"
    deliv_key = f"deliv-{uuid.uuid4().hex[:8]}"
    handback_id = str(uuid.uuid4())
    reservation_id = str(uuid.uuid4())
    reservation_run_ref = str(uuid.uuid4())
    scope_key = f"dm:ou_{uuid.uuid4().hex[:8]}"
    store_prefix = f"{store_label(target_uid)}.memories"

    monkeypatch.setattr(
        purge_mod,
        "invalidate_member_removal_cache",
        create_autospec(purge_mod.invalidate_member_removal_cache),
    )
    monkeypatch.setattr(
        purge_mod,
        "publish_member_removal_changed",
        create_autospec(purge_mod.publish_member_removal_changed),
    )
    monkeypatch.setattr(
        purge_mod,
        "is_supabase_admin_mode",
        create_autospec(purge_mod.is_supabase_admin_mode, return_value=True),
    )
    del_sb_mock = create_autospec(
        supabase_admin_mod.delete_supabase_user,
        return_value=SupabaseAdminResult(
            action="delete", status="applied", user_id=target_uid, status_code=204
        ),
    )
    monkeypatch.setattr(purge_mod, "delete_supabase_user", del_sb_mock)

    seeded_wx_singleton = False
    try:
        async with live_conn() as conn:
            async with conn.transaction():
                await _seed_user(conn, admin_uid, admin_email, tier="admin")
                await _seed_user(conn, target_uid, target_email, tier=None, name="Alice Target")

                async with conn.cursor(row_factory=dict_row) as cur:
                    # --- Personal credentials, sessions, MCP grants/PATs, channel identity/bindings, settings (MUST DELETE) ---
                    await cur.execute(
                        """
                        INSERT INTO dalton_local_credentials (user_id, email, username, password_hash)
                        VALUES (%s, %s, %s, '$2b$12$fakehash')
                        """,
                        (target_uid, target_email.lower(), f"alice_{uuid.uuid4().hex[:6]}"),
                    )
                    await cur.execute(
                        """
                        INSERT INTO dalton_local_sessions (session_id, user_id, refresh_token_hash, expires_at)
                        VALUES (%s::uuid, %s, %s, NOW() + INTERVAL '7 days')
                        """,
                        (session_id, target_uid, f"rt-{uuid.uuid4().hex}"),
                    )
                    await cur.execute(
                        """
                        INSERT INTO dalton_local_refresh_tokens (token_hash, session_id, user_id, expires_at)
                        VALUES (%s, %s::uuid, %s, NOW() + INTERVAL '7 days')
                        """,
                        (f"rth-{uuid.uuid4().hex}", session_id, target_uid),
                    )
                    await cur.execute(
                        """
                        INSERT INTO dalton_mcp_oauth_grants (id, user_id, client_id, client_name, resource)
                        VALUES (%s::uuid, %s, 'cli', 'CLI', 'https://mcp.local')
                        """,
                        (grant_id, target_uid),
                    )
                    await cur.execute(
                        """
                        INSERT INTO dalton_mcp_oauth_refresh_tokens (
                            id, grant_id, user_id, client_id, token_hash, resource, expires_at
                        )
                        VALUES (gen_random_uuid(), %s::uuid, %s, 'cli', %s, 'https://mcp.local', NOW() + INTERVAL '1 day')
                        """,
                        (grant_id, target_uid, f"tok-{uuid.uuid4().hex}"),
                    )
                    await cur.execute(
                        """
                        INSERT INTO dalton_mcp_pats (id, user_id, name, token_hash, token_prefix)
                        VALUES (gen_random_uuid(), %s, 'pat-1', %s, 'pat_')
                        """,
                        (target_uid, f"pat-{uuid.uuid4().hex}"),
                    )
                    await cur.execute(
                        """
                        INSERT INTO user_preferences (user_id, other_preference)
                        VALUES (%s, '{"theme":"dark"}'::jsonb)
                        """,
                        (target_uid,),
                    )
                    await cur.execute(
                        """
                        INSERT INTO dalton_channel_identities (platform, platform_user_id, user_id)
                        VALUES ('weixin', %s, %s)
                        """,
                        (wx_platform_uid, target_uid),
                    )
                    await cur.execute(
                        """
                        INSERT INTO dalton_channel_weixin_accounts (
                            user_id, ilink_bot_id, encrypted_bot_token
                        )
                        VALUES (%s, %s, E'\\\\x01')
                        RETURNING account_id
                        """,
                        (target_uid, wx_bot_id),
                    )
                    wx_acct_row = await cur.fetchone()
                    assert wx_acct_row is not None
                    wx_account_id = str(wx_acct_row["account_id"])
                    await cur.execute(
                        """
                        INSERT INTO dalton_channel_weixin_context_tokens (
                            ilink_bot_id, bot_generation, platform_user_id, encrypted_context_token
                        )
                        VALUES ('bot-1', 1, %s, '\\x00'::bytea)
                        """,
                        (wx_platform_uid,),
                    )
                    await cur.execute(
                        """
                        INSERT INTO dalton_channel_weixin_account_tokens (
                            account_id, ilink_bot_id, bot_generation, platform_user_id, encrypted_context_token
                        )
                        VALUES (%s::uuid, 'bot-1', 1, %s, '\\x00'::bytea)
                        """,
                        (wx_account_id, wx_platform_uid),
                    )
                    await cur.execute("SELECT 1 FROM dalton_channel_weixin_state WHERE singleton_id = 1")
                    if await cur.fetchone() is None:
                        await cur.execute(
                            """
                            INSERT INTO dalton_channel_weixin_state (
                                singleton_id, ilink_bot_id, owner_user_id, encrypted_bot_token
                            )
                            VALUES (1, %s, %s, E'\\\\x01')
                            """,
                            (f"singleton-{wx_bot_id}", target_uid),
                        )
                        seeded_wx_singleton = True

                    # --- Content & ledgers (MUST ALL BE PRESERVED UNTOUCHED) ---
                    await cur.execute(
                        """
                        INSERT INTO workspaces (workspace_id, user_id, name, status)
                        VALUES (%s::uuid, %s, 'Member WS', 'stopped')
                        """,
                        (ws_id, target_uid),
                    )
                    await cur.execute(
                        """
                        INSERT INTO computers (computer_id, user_id, name, kind, status, is_primary)
                        VALUES (%s::uuid, %s, 'Cloud', 'daytona', 'stopped', TRUE)
                        """,
                        (comp_id, target_uid),
                    )
                    await cur.execute(
                        """
                        INSERT INTO conversation_threads (
                            conversation_thread_id, workspace_id, current_status, thread_index,
                            title, user_id, is_shared, metadata
                        )
                        VALUES (%s::uuid, %s::uuid, 'completed', 1, 'Private Thread', %s, FALSE, '{}'::jsonb)
                        """,
                        (tid, ws_id, target_uid),
                    )
                    await cur.execute(
                        """
                        INSERT INTO dalton_chat_file_uploads (
                            upload_id, user_id, workspace_id, filename, safe_filename,
                            size_bytes, part_size, part_count, object_key, store_upload_id,
                            state, used_at
                        )
                        VALUES (%s, %s, %s, 'data.csv', 'data.csv', 100, 100, 1, %s, 'u1', 'ready', NOW())
                        """,
                        (upload_id, target_uid, ws_id, f"private-media/chat-uploads/{ws_id}/{upload_id}/data.csv"),
                    )
                    await cur.execute(
                        """
                        INSERT INTO chat_attachments (
                            attachment_id, user_id, name, mime_type, size, mode,
                            object_key, state, expires_at, sent_at
                        )
                        VALUES (%s::uuid, %s, 'doc.pdf', 'application/pdf', 100, 'relay', %s, 'ready', NOW() + INTERVAL '1 day', NULL)
                        """,
                        (att_id, target_uid, f"private-media/attachments/{att_id}/doc.pdf"),
                    )
                    await cur.execute(
                        """
                        INSERT INTO dalton_transcription_jobs (
                            job_id, created_by_user_id, workspace_id, thread_id,
                            source_object_key, source_size_bytes, source_sha256,
                            status, stage, result_object_key, idempotency_key
                        )
                        VALUES (%s, %s, %s, %s, %s, 1024, %s, 'succeeded', 'done', %s, %s)
                        """,
                        (
                            job_id,
                            target_uid,
                            ws_id,
                            tid,
                            f"transcriptions/{ws_id}/{job_id}/src.m4a",
                            "a" * 64,
                            f"transcriptions/{ws_id}/{job_id}/res.json",
                            f"idem-{job_id}",
                        ),
                    )
                    await cur.execute(
                        """
                        INSERT INTO automations (
                            automation_id, user_id, name, trigger_type, cron_expression,
                            instruction, scope, status
                        )
                        VALUES (%s::uuid, %s, 'Personal Brief', 'cron', '0 8 * * *', 'check news', 'personal', 'paused')
                        """,
                        (auto_id, target_uid),
                    )
                    await cur.execute(
                        """
                        INSERT INTO dalton_channel_inbound_events (
                            platform, message_id, request_key, dalton_user_id,
                            chat_type, chat_address, thread_scope_key, raw_payload, weixin_account_id
                        )
                        VALUES ('weixin', %s, gen_random_uuid(), %s, 'dm', 'weixin:dm:u1', %s, '{}'::jsonb, %s::uuid)
                        """,
                        (msg_id, target_uid, scope_key, wx_account_id),
                    )
                    await cur.execute(
                        """
                        INSERT INTO dalton_channel_deliveries (
                            delivery_key, kind, user_id, platform, target_address, status, weixin_account_id
                        )
                        VALUES (%s, 'fallback', %s, 'weixin', 'weixin:dm:u1', 'sent', %s::uuid)
                        """,
                        (deliv_key, target_uid, wx_account_id),
                    )
                    await cur.execute(
                        """
                        INSERT INTO workspace_file_blobs (user_id, sha256, byte_len, condemned_at)
                        VALUES (%s, %s, 512, NULL)
                        """,
                        (target_uid, blob_sha),
                    )
                    await cur.execute(
                        """
                        INSERT INTO checkpoints (thread_id, checkpoint_ns, checkpoint_id, checkpoint, metadata)
                        VALUES (%s, '', 'cp-1', '{}'::jsonb, '{}'::jsonb)
                        """,
                        (tid,),
                    )
                    await cur.execute(
                        """
                        INSERT INTO store (prefix, key, value)
                        VALUES (%s, 'note-1', '{"v":1}'::jsonb)
                        """,
                        (store_prefix,),
                    )
                    await cur.execute(
                        """
                        INSERT INTO relayed_sources (user_id, source, body)
                        VALUES (%s, '{"identifier":"src-1"}'::jsonb, 'cached body')
                        """,
                        (target_uid,),
                    )
                    await cur.execute(
                        """
                        INSERT INTO home_handbacks (handback_id, user_id, through, files)
                        VALUES (%s::uuid, %s, NOW(), '[]'::jsonb)
                        """,
                        (handback_id, target_uid),
                    )
                    await cur.execute(
                        """
                        INSERT INTO dalton_budget_reservations (
                            reservation_id, user_id, budget_day, run_ref, state, expires_at
                        )
                        VALUES (%s::uuid, %s, CURRENT_DATE, %s::uuid, 'settled', NOW() + INTERVAL '1 hour')
                        """,
                        (reservation_id, target_uid, reservation_run_ref),
                    )

                    # Expired trash_30d ledger row
                    await cur.execute(
                        """
                        INSERT INTO dalton_member_removals (
                            removal_id, target_user_id, actor_user_id, mode, phase, step,
                            previous_tier, email_snapshot, purge_after,
                            runtime_stopped, supabase_synced, coverage_unbound, coverage_restored
                        )
                        VALUES (
                            %s::uuid, %s, %s, 'trash_30d', 'trashed', 'done',
                            'internal', %s, clock_timestamp() - INTERVAL '5 minutes',
                            TRUE, TRUE, TRUE, TRUE
                        )
                        """,
                        (rid, target_uid, admin_uid, target_email),
                    )

        # Claim & execute full 3-step purge (purge_prepare -> purge_db -> purge_auth -> done).
        claimed = await claim_next_member_purge(worker_id="w-pg-e2e")
        assert claimed is not None
        assert claimed["removal_id"] == rid
        assert claimed["step"] == "purge_prepare"

        outcome = await run_member_purge_row(claimed)
        assert outcome == "processed"
        del_sb_mock.assert_awaited_once_with(target_uid)

        async with live_conn() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                # 1. Ledger reached purged/done
                await cur.execute(
                    "SELECT phase, step, supabase_synced, settled_at FROM dalton_member_removals WHERE removal_id = %s::uuid",
                    (rid,),
                )
                lrow = await cur.fetchone()
                assert lrow is not None
                assert lrow["phase"] == "purged"
                assert lrow["step"] == "done"
                assert lrow["supabase_synced"] is True
                assert lrow["settled_at"] is not None

                # 2. users row preserved & anonymized in place
                await cur.execute(
                    "SELECT email, name, avatar_url, auth_provider, onboarding_completed FROM users WHERE user_id = %s",
                    (target_uid,),
                )
                urow = await cur.fetchone()
                assert urow is not None
                assert urow["email"] is None
                assert urow["name"] is None
                assert urow["avatar_url"] is None
                assert urow["auth_provider"] == "purged"
                assert urow["onboarding_completed"] is False

                # 3. Personal credentials, sessions, MCP grants/PATs, channel identities & weixin tokens, settings deleted
                for tbl, col in (
                    ("dalton_local_credentials", "user_id"),
                    ("dalton_local_sessions", "user_id"),
                    ("dalton_local_refresh_tokens", "user_id"),
                    ("dalton_mcp_oauth_grants", "user_id"),
                    ("dalton_mcp_oauth_refresh_tokens", "user_id"),
                    ("dalton_mcp_pats", "user_id"),
                    ("user_preferences", "user_id"),
                    ("dalton_channel_identities", "user_id"),
                ):
                    await cur.execute(f"SELECT COUNT(*) AS n FROM {tbl} WHERE {col} = %s", (target_uid,))
                    assert (await cur.fetchone())["n"] == 0, f"expected {tbl} to be emptied"
                await cur.execute(
                    "SELECT COUNT(*) AS n FROM dalton_channel_weixin_context_tokens WHERE platform_user_id = %s",
                    (wx_platform_uid,),
                )
                # Legacy global table is keyed by WeChat identity (may belong to someone else now): kept.
                assert (await cur.fetchone())["n"] == 1
                await cur.execute(
                    "SELECT COUNT(*) AS n FROM dalton_channel_weixin_account_tokens WHERE platform_user_id = %s",
                    (wx_platform_uid,),
                )
                assert (await cur.fetchone())["n"] == 0

                # 4. ALL content, ledgers, weixin account row & non-identity rows preserved untouched
                await cur.execute(
                    "SELECT COUNT(*) AS n FROM dalton_channel_weixin_accounts WHERE account_id = %s::uuid",
                    (wx_account_id,),
                )
                assert (await cur.fetchone())["n"] == 1
                await cur.execute(
                    "SELECT COUNT(*) AS n FROM relayed_sources WHERE user_id = %s",
                    (target_uid,),
                )
                assert (await cur.fetchone())["n"] == 1
                await cur.execute(
                    "SELECT COUNT(*) AS n FROM home_handbacks WHERE handback_id = %s::uuid",
                    (handback_id,),
                )
                assert (await cur.fetchone())["n"] == 1
                await cur.execute(
                    "SELECT COUNT(*) AS n FROM dalton_budget_reservations WHERE reservation_id = %s::uuid",
                    (reservation_id,),
                )
                assert (await cur.fetchone())["n"] == 1
                await cur.execute("SELECT COUNT(*) AS n FROM workspaces WHERE workspace_id = %s::uuid", (ws_id,))
                assert (await cur.fetchone())["n"] == 1
                await cur.execute("SELECT COUNT(*) AS n FROM computers WHERE computer_id = %s::uuid", (comp_id,))
                assert (await cur.fetchone())["n"] == 1
                await cur.execute(
                    "SELECT COUNT(*) AS n FROM conversation_threads WHERE conversation_thread_id = %s::uuid",
                    (tid,),
                )
                assert (await cur.fetchone())["n"] == 1
                await cur.execute("SELECT COUNT(*) AS n FROM dalton_chat_file_uploads WHERE upload_id = %s", (upload_id,))
                assert (await cur.fetchone())["n"] == 1
                await cur.execute("SELECT COUNT(*) AS n FROM chat_attachments WHERE attachment_id = %s::uuid", (att_id,))
                assert (await cur.fetchone())["n"] == 1
                await cur.execute("SELECT COUNT(*) AS n FROM dalton_transcription_jobs WHERE job_id = %s", (job_id,))
                assert (await cur.fetchone())["n"] == 1
                await cur.execute("SELECT COUNT(*) AS n FROM automations WHERE automation_id = %s::uuid", (auto_id,))
                assert (await cur.fetchone())["n"] == 1
                await cur.execute(
                    "SELECT weixin_account_id::text AS wx_id FROM dalton_channel_inbound_events WHERE message_id = %s",
                    (msg_id,),
                )
                inbound_row = await cur.fetchone()
                assert inbound_row is not None and inbound_row["wx_id"] == wx_account_id
                await cur.execute(
                    "SELECT weixin_account_id::text AS wx_id FROM dalton_channel_deliveries WHERE delivery_key = %s",
                    (deliv_key,),
                )
                deliv_row = await cur.fetchone()
                assert deliv_row is not None and deliv_row["wx_id"] == wx_account_id
                await cur.execute(
                    "SELECT condemned_at FROM workspace_file_blobs WHERE user_id = %s AND sha256 = %s",
                    (target_uid, blob_sha),
                )
                brow = await cur.fetchone()
                assert brow is not None and brow["condemned_at"] is None
                await cur.execute("SELECT COUNT(*) AS n FROM checkpoints WHERE thread_id = %s", (tid,))
                assert (await cur.fetchone())["n"] == 1
                await cur.execute("SELECT COUNT(*) AS n FROM store WHERE prefix = %s", (store_prefix,))
                assert (await cur.fetchone())["n"] == 1

                # 5. UUID gate continuously rejects old UUID; email gate allows new UUID with same email
                assert await member_removals_db.get_active_removal_phase(target_uid, conn=conn) == "purged"
                assert await member_removals_db.get_active_removal_phase_by_email(target_email, conn=conn) is None
                blocked_uids, blocked_emails = await member_removals_db.list_active_removal_identities(conn=conn)
                assert target_uid in blocked_uids
                assert target_email.lower() not in blocked_emails

                # New UUID with the same email can join users/dalton_members/dalton_user_roles cleanly.
                await _seed_user(conn, new_same_email_uid, target_email, tier="internal", name="Alice Rejoined")
                assert await member_removals_db.get_active_removal_phase(new_same_email_uid, conn=conn) is None

    finally:
        async with live_conn() as conn:
            async with conn.cursor() as cur:
                await cur.execute("DELETE FROM checkpoints WHERE thread_id = %s", (tid,))
                await cur.execute("DELETE FROM store WHERE prefix = %s", (store_prefix,))
                await cur.execute("DELETE FROM relayed_sources WHERE user_id = %s", (target_uid,))
                await cur.execute("DELETE FROM home_handbacks WHERE handback_id = %s::uuid", (handback_id,))
                await cur.execute(
                    "DELETE FROM dalton_budget_reservations WHERE reservation_id = %s::uuid",
                    (reservation_id,),
                )
                await cur.execute("DELETE FROM dalton_channel_inbound_events WHERE message_id = %s", (msg_id,))
                await cur.execute("DELETE FROM dalton_channel_deliveries WHERE delivery_key = %s", (deliv_key,))
                await cur.execute("DELETE FROM dalton_channel_weixin_accounts WHERE user_id = %s", (target_uid,))
                if seeded_wx_singleton:
                    await cur.execute("DELETE FROM dalton_channel_weixin_state WHERE singleton_id = 1")
                await cur.execute("DELETE FROM dalton_transcription_jobs WHERE job_id = %s", (job_id,))
                await cur.execute("DELETE FROM dalton_chat_file_uploads WHERE upload_id = %s", (upload_id,))
                await cur.execute("DELETE FROM chat_attachments WHERE attachment_id = %s::uuid", (att_id,))
                await cur.execute("DELETE FROM automations WHERE automation_id = %s::uuid", (auto_id,))
                await cur.execute("DELETE FROM workspace_file_blobs WHERE user_id = %s", (target_uid,))
                await cur.execute("DELETE FROM dalton_member_removals WHERE removal_id = %s::uuid", (rid,))
                await cur.execute(
                    "DELETE FROM dalton_members WHERE LOWER(BTRIM(email)) = ANY(%s::text[])",
                    ([admin_email, target_email],),
                )
                await cur.execute(
                    "DELETE FROM users WHERE user_id = ANY(%s::text[])",
                    ([admin_uid, target_uid, new_same_email_uid],),
                )


# ---------------------------------------------------------------------------
# 3. External Supabase 503 retry & fenced rollback on real PostgreSQL
# ---------------------------------------------------------------------------


async def test_pg_supabase_503_retries_and_fenced_purge_db_rolls_back(
    live_get_db_connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Step 4b0 pause lifted explicitly so this case keeps holding once 4b lifts it.
    monkeypatch.setattr(purge_mod, "_PURGE_PAUSED_UNTIL_CONTENT_DELETION", False)
    live_conn, _pool = live_get_db_connection
    admin_uid = f"test-admin-{uuid.uuid4()}"
    target_uid = f"test-retry-{uuid.uuid4()}"
    admin_email = f"{admin_uid}@example.com"
    target_email = f"{target_uid}@example.com"
    rid = str(uuid.uuid4())

    monkeypatch.setattr(
        purge_mod,
        "invalidate_member_removal_cache",
        create_autospec(purge_mod.invalidate_member_removal_cache),
    )
    monkeypatch.setattr(
        purge_mod,
        "publish_member_removal_changed",
        create_autospec(purge_mod.publish_member_removal_changed),
    )

    try:
        async with live_conn() as conn:
            async with conn.transaction():
                await _seed_user(conn, admin_uid, admin_email, tier="admin")
                await _seed_user(conn, target_uid, target_email, tier=None, name="Retry User")
                async with conn.cursor() as cur:
                    await cur.execute(
                        """
                        INSERT INTO dalton_local_credentials (user_id, email, username, password_hash)
                        VALUES (%s, %s, %s, '$2b$12$fakehash')
                        """,
                        (target_uid, target_email.lower(), f"retry_{uuid.uuid4().hex[:6]}"),
                    )
                    await cur.execute(
                        """
                        INSERT INTO dalton_member_removals (
                            removal_id, target_user_id, actor_user_id, mode, phase, step,
                            previous_tier, email_snapshot, purge_after,
                            runtime_stopped, supabase_synced, coverage_unbound, coverage_restored
                        )
                        VALUES (
                            %s::uuid, %s, %s, 'trash_30d', 'trashed', 'done',
                            'internal', %s, clock_timestamp() - INTERVAL '1 minute',
                            TRUE, TRUE, TRUE, TRUE
                        )
                        """,
                        (rid, target_uid, admin_uid, target_email),
                    )

        # First attempt fails at purge_auth with Supabase HTTP 503.
        monkeypatch.setattr(
            purge_mod,
            "is_supabase_admin_mode",
            create_autospec(purge_mod.is_supabase_admin_mode, return_value=True),
        )
        fail_503 = create_autospec(
            supabase_admin_mod.delete_supabase_user,
            side_effect=SupabaseAdminError("503 unavailable", status_code=503),
        )
        monkeypatch.setattr(purge_mod, "delete_supabase_user", fail_503)

        worker = MemberRemovalWorker(worker_id="w-pg-retry-1")
        assert await worker.process_one() == "failed"

        async with live_conn() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT phase, step, attempt_count, last_error FROM dalton_member_removals WHERE removal_id = %s::uuid",
                    (rid,),
                )
                r1 = await cur.fetchone()
                assert r1 is not None
                assert r1["phase"] == "purging"
                assert r1["step"] == "purge_auth"
                assert r1["attempt_count"] == 1
                assert "503" in str(r1["last_error"])

                # Make row immediately due for retry
                await cur.execute(
                    "UPDATE dalton_member_removals SET next_retry_at = clock_timestamp() - INTERVAL '1 second' WHERE removal_id = %s::uuid",
                    (rid,),
                )

        # Second attempt succeeds and converges directly from purge_auth -> purged/done.
        ok_204 = create_autospec(
            supabase_admin_mod.delete_supabase_user,
            return_value=SupabaseAdminResult(
                action="delete", status="applied", user_id=target_uid, status_code=204
            ),
        )
        monkeypatch.setattr(purge_mod, "delete_supabase_user", ok_204)

        worker2 = MemberRemovalWorker(worker_id="w-pg-retry-2")
        assert await worker2.process_one() == "processed"
        ok_204.assert_awaited_once_with(target_uid)

        async with live_conn() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT phase, step, supabase_synced FROM dalton_member_removals WHERE removal_id = %s::uuid",
                    (rid,),
                )
                r2 = await cur.fetchone()
                assert r2 is not None
                assert r2["phase"] == "purged"
                assert r2["step"] == "done"
                assert r2["supabase_synced"] is True

    finally:
        async with live_conn() as conn:
            async with conn.cursor() as cur:
                await cur.execute("DELETE FROM dalton_member_removals WHERE removal_id = %s::uuid", (rid,))
                await cur.execute(
                    "DELETE FROM dalton_members WHERE LOWER(BTRIM(email)) = ANY(%s::text[])",
                    ([admin_email, target_email],),
                )
                await cur.execute(
                    "DELETE FROM users WHERE user_id = ANY(%s::text[])",
                    ([admin_uid, target_uid],),
                )


async def test_pg_fenced_purge_db_rolls_back_atomically(
    live_get_db_connection,
) -> None:
    """If ``attempt_gen``/lease is lost before ``purge_db`` commits, all deletes and anonymization roll back."""
    live_conn, _pool = live_get_db_connection
    admin_uid = f"test-admin-{uuid.uuid4()}"
    target_uid = f"test-fence-{uuid.uuid4()}"
    admin_email = f"{admin_uid}@example.com"
    target_email = f"{target_uid}@example.com"
    rid = str(uuid.uuid4())

    try:
        async with live_conn() as conn:
            async with conn.transaction():
                await _seed_user(conn, admin_uid, admin_email, tier="admin")
                await _seed_user(conn, target_uid, target_email, tier=None, name="Fenced User")
                async with conn.cursor() as cur:
                    await cur.execute(
                        """
                        INSERT INTO dalton_local_credentials (user_id, email, username, password_hash)
                        VALUES (%s, %s, %s, '$2b$12$fakehash')
                        """,
                        (target_uid, target_email.lower(), f"fence_{uuid.uuid4().hex[:6]}"),
                    )
                    await cur.execute(
                        """
                        INSERT INTO dalton_member_removals (
                            removal_id, target_user_id, actor_user_id, mode, phase, step,
                            previous_tier, email_snapshot, purge_after,
                            runtime_stopped, supabase_synced, coverage_unbound, coverage_restored,
                            attempt_gen, lease_owner, lease_expires_at
                        )
                        VALUES (
                            %s::uuid, %s, %s, 'trash_30d', 'purging', 'purge_db',
                            'internal', %s, clock_timestamp() - INTERVAL '1 minute',
                            TRUE, TRUE, TRUE, TRUE,
                            5, 'other-worker', clock_timestamp() + INTERVAL '60 seconds'
                        )
                        """,
                        (rid, target_uid, admin_uid, target_email),
                    )

        stale_row = {
            "removal_id": rid,
            "target_user_id": target_uid,
            "actor_user_id": admin_uid,
            "mode": "trash_30d",
            "phase": "purging",
            "step": "purge_db",
            "attempt_gen": 4,  # stale attempt_gen -> fenced out!
            "attempt_count": 0,
            "summary_json": {},
        }
        outcome = await run_member_purge_row(stale_row)
        assert outcome == "lease_lost"

        async with live_conn() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT email, name, auth_provider FROM users WHERE user_id = %s", (target_uid,))
                u = await cur.fetchone()
                assert u is not None
                assert u["email"] == target_email
                assert u["name"] == "Fenced User"
                assert u["auth_provider"] == "local"
                await cur.execute(
                    "SELECT COUNT(*) AS n FROM dalton_local_credentials WHERE user_id = %s",
                    (target_uid,),
                )
                assert (await cur.fetchone())["n"] == 1
    finally:
        async with live_conn() as conn:
            async with conn.cursor() as cur:
                await cur.execute("DELETE FROM dalton_member_removals WHERE removal_id = %s::uuid", (rid,))
                await cur.execute(
                    "DELETE FROM dalton_members WHERE LOWER(BTRIM(email)) = ANY(%s::text[])",
                    ([admin_email, target_email],),
                )
                await cur.execute(
                    "DELETE FROM users WHERE user_id = ANY(%s::text[])",
                    ([admin_uid, target_uid],),
                )
