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
2. **Full identity & personal-config purge + ``users`` anonymization** (the content steps
   tombstone the member's workspace and delete its thread, checkpoints and ``store`` rows;
   Step 4b-2's ``purge_db`` deletes the plan's workspace files, share links, personal drive
   space, task, watchlist and daily plan, and ``purge_storage`` the unreferenced attachment,
   upload and transcription objects and rows, retrying after a failed object delete; a
   published workspace with its thread, files, bound task and the attachment it shows stays):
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
   - Preserves ledgers untouched: ``dalton_channel_deliveries``,
     ``dalton_channel_inbound_events``, ``dalton_channel_automation_runs``,
     ``dalton_channel_weixin_state``, ``workspace_file_blobs`` (``condemned_at IS NULL``;
     the blob GC reclaims them later).
3. **External Supabase delete failure retries & converges + fenced rollback on ``purge_db``**:
   - Supabase HTTP 503 at ``purge_auth`` leaves ``phase='purging', step='purge_auth'``
     with exponential retry backoff; subsequent pass resumes directly at ``purge_auth``
     and converges to ``phase='purged', step='done', supabase_synced=TRUE``.
   - Fenced lease loss during ``purge_db`` rolls back all personal table deletes
     and ``users`` anonymization atomically.
4. **Content steps (Step 4b-1)**: the member's own and shared-workspace private threads,
   their checkpoints and the frozen ``store`` prefixes are deleted while a colleague's
   thread in the member's workspace and a shared thread stay; a chat-upload sweep run
   after the tombstone and before ``purge_storage`` keeps the large upload steered into
   the colleague's thread and cleans the one only the member's own thread named.
"""

from __future__ import annotations

import json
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
import src.dalton.chat_upload_storage as chat_upload_storage
import src.dalton.database.chat_uploads as chat_uploads_db
import src.dalton.database.member_purge_sql as purge_sql
import src.dalton.database.member_removals as member_removals_db
import src.dalton.services.chat_uploads as chat_uploads_svc
import src.dalton.services.member_content_purge as content_purge
import src.dalton.services.member_purge as purge_mod
import src.dalton.services.member_restore as restore_mod
import src.dalton.storage_refs as storage_refs
import src.server.database.pool as pool_mod
import src.utils.storage as main_storage
import src.server.services.skill_archive_storage as skill_archive_storage
import src.server.services.writer_guard as writer_guard
from harness.agent.backends.langgraph_store import store_label
from src.dalton.auth.supabase_admin import SupabaseAdminError, SupabaseAdminResult
from src.dalton.services.member_purge import claim_next_member_purge, run_member_purge_row
from src.dalton.services.member_removal_worker import MemberRemovalWorker
from src.dalton.services.member_restore import MemberRestoreConflictError, restore_member
from src.dalton.settings import DaltonConfig
from src.server.database.home_workspace import get_home_workspace_id
from src.server.services.history.replay import lines as replay_lines
from src.server.services.workspace_manager import WorkspaceManager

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


@pytest_asyncio.fixture
async def purge_runtime(test_db_uri: str, live_get_db_connection, monkeypatch: pytest.MonkeyPatch):
    """Thread deletes go through the real mutation fence on a writer pool shaped like the
    server's (autocommit, tuple rows); a computer's removal (provider teardown) is a double
    that marks its row deleted."""
    live_conn, _local_pool = live_get_db_connection
    writer_pool = AsyncConnectionPool(
        conninfo=test_db_uri,
        min_size=1,
        max_size=4,
        kwargs={"autocommit": True, "prepare_threshold": 0},
        open=False,
    )
    await writer_pool.open()
    monkeypatch.setattr(writer_guard, "_writer_pool", writer_pool)
    manager = create_autospec(WorkspaceManager, instance=True)

    async def _remove(computer: dict[str, Any], named: Any = (), **_: Any) -> None:
        async with live_conn() as conn:
            await conn.execute(
                "UPDATE computers SET status = 'deleted' WHERE computer_id = %s::uuid",
                (str(computer["computer_id"]),),
            )

    manager.remove_computer_for_owner.side_effect = _remove
    monkeypatch.setattr(
        WorkspaceManager,
        "get_instance",
        create_autospec(WorkspaceManager.get_instance, return_value=manager),
    )
    try:
        yield manager
    finally:
        await writer_pool.close()


async def _last_error(live_conn: Any, rid: str) -> str:
    async with live_conn() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT step, last_error FROM dalton_member_removals WHERE removal_id = %s::uuid", (rid,)
            )
            return str(await cur.fetchone())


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
    purge_runtime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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
    plugin_id = str(uuid.uuid4())
    skill_key = f"user-skills/{target_uid}/{'2' * 64}.zip"
    target_mcp_scope = f"user:{target_uid}:srv:h1"
    admin_mcp_scope = f"user:{admin_uid}:srv:h1"
    shared_mcp_scope = f"brokerage:test-{uuid.uuid4().hex[:8]}:default"
    dropped_archives: list[str] = []

    async def _delete_archive(storage_key: str | None) -> bool:
        dropped_archives.append(str(storage_key))
        return True

    monkeypatch.setattr(
        skill_archive_storage,
        "delete_archive",
        create_autospec(skill_archive_storage.delete_archive, side_effect=_delete_archive),
    )
    # Step 4b-2: a published workspace (kept whole) and the member's private content rows.
    ws_pub = str(uuid.uuid4())
    t_pub = str(uuid.uuid4())
    pr_id = str(uuid.uuid4())
    auto_pub = str(uuid.uuid4())
    att_kept = str(uuid.uuid4())
    space_id = str(uuid.uuid4())
    link_code = f"m{uuid.uuid4().hex[:11]}"
    att_key = f"private-media/attachments/{att_id}/doc.pdf"
    att_kept_key = f"private-media/attachments/{att_kept}/chart.png"
    upload_key = f"private-media/chat-uploads/{ws_id}/{upload_id}/data.csv"
    asr_src = f"transcriptions/{ws_id}/{job_id}/src.m4a"
    asr_res = f"transcriptions/{ws_id}/{job_id}/res.json"

    # The buckets are doubles that record each delete; the result object fails once.
    deleted_objects: list[tuple[str, str]] = []
    fail_once = {asr_res}

    def _bucket_deleter(c: content_purge.Candidate) -> Any:
        def _delete(key: str) -> bool:
            if key in fail_once:
                fail_once.discard(key)
                return False
            deleted_objects.append((c.bucket, key))
            return True

        return _delete

    monkeypatch.setattr(
        content_purge,
        "_bucket_deleter",
        create_autospec(content_purge._bucket_deleter, side_effect=_bucket_deleter),
    )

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
                    # A personal plugin with a skill of its own, and an uploaded skill
                    # whose archive sits in object storage.
                    await cur.execute(
                        """
                        INSERT INTO user_plugins (user_plugin_id, user_id, name, source_type,
                                                  manifest, content_hash)
                        VALUES (%s::uuid, %s, 'tools', 'zip', '{}'::jsonb, 'h')
                        """,
                        (plugin_id, target_uid),
                    )
                    await cur.execute(
                        """
                        INSERT INTO user_skills (user_id, name, plugin_id, content_hash, archive_blob)
                        VALUES (%s, 'plugged', %s::uuid, %s, '\\x00'::bytea)
                        """,
                        (target_uid, plugin_id, "sha256:" + "1" * 64),
                    )
                    await cur.execute(
                        """
                        INSERT INTO user_skills (user_id, name, content_hash, archive_key)
                        VALUES (%s, 'uploaded', %s, %s)
                        """,
                        (target_uid, "sha256:" + "2" * 64, skill_key),
                    )
                    await cur.execute(
                        """
                        INSERT INTO user_subagents (user_id, name, kind, instructions, updated_by)
                        VALUES (%s, 'custom-sa', 'custom', 'be concise', 'user'),
                               (%s, 'admin-custom-sa', 'custom', 'keep me', 'user')
                        """,
                        (target_uid, admin_uid),
                    )
                    await cur.execute(
                        """
                        INSERT INTO user_subagents (user_id, name, kind, base_key, updated_by)
                        VALUES (%s, 'override-sa', 'override', 'builtin:general-purpose', 'user')
                        """,
                        (target_uid,),
                    )
                    await cur.execute(
                        """
                        INSERT INTO mcp_description_jobs (
                            scope_key, server_digest, prompt_version, user_id, server_name, tools
                        )
                        VALUES (%s, %s, 'v1', %s, 'srv', '[]'::jsonb),
                               (%s, %s, 'v1', %s, 'srv', '[]'::jsonb),
                               (%s, %s, 'v1', NULL, 'brokerage-srv', '[]'::jsonb)
                        """,
                        (
                            target_mcp_scope,
                            "d" * 64,
                            target_uid,
                            admin_mcp_scope,
                            "e" * 64,
                            admin_uid,
                            shared_mcp_scope,
                            "f" * 64,
                        ),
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
                        (upload_id, target_uid, ws_id, upload_key),
                    )
                    await cur.execute(
                        """
                        INSERT INTO chat_attachments (
                            attachment_id, user_id, name, mime_type, size, mode,
                            object_key, state, expires_at, sent_at
                        )
                        VALUES (%s::uuid, %s, 'doc.pdf', 'application/pdf', 100, 'relay', %s, 'ready', NOW() + INTERVAL '1 day', NULL)
                        """,
                        (att_id, target_uid, att_key),
                    )
                    # The member's attachment a thread of the kept, published workspace shows.
                    await cur.execute(
                        """
                        INSERT INTO chat_attachments (
                            attachment_id, user_id, name, mime_type, size, mode,
                            object_key, state, expires_at, sent_at
                        )
                        VALUES (%s::uuid, %s, 'chart.png', 'image/png', 100, 'relay', %s, 'ready', NOW() + INTERVAL '1 day', NOW())
                        """,
                        (att_kept, target_uid, att_kept_key),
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
                            asr_src,
                            "a" * 64,
                            asr_res,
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
                    # The published workspace, its thread, files and bound task stay (D2(a)).
                    await cur.execute(
                        """
                        INSERT INTO workspaces (workspace_id, user_id, name, status)
                        VALUES (%s::uuid, %s, 'Published WS', 'stopped')
                        """,
                        (ws_pub, target_uid),
                    )
                    await cur.execute(
                        """
                        INSERT INTO conversation_threads (
                            conversation_thread_id, workspace_id, current_status, thread_index,
                            title, user_id, is_shared, metadata
                        )
                        VALUES (%s::uuid, %s::uuid, 'completed', 1, 'Published Thread', %s, FALSE, '{}'::jsonb)
                        """,
                        (t_pub, ws_pub, target_uid),
                    )
                    await cur.execute(
                        """
                        INSERT INTO conversation_queries (
                            conversation_thread_id, turn_index, content, type, metadata, created_at
                        )
                        VALUES (%s::uuid, 0, 'q', 'initial', %s::jsonb, NOW())
                        """,
                        (t_pub, json.dumps({"attachments": [{"object_key": att_kept_key}]})),
                    )
                    await cur.execute(
                        """
                        INSERT INTO dalton_publish_requests (
                            publish_request_id, user_id, workspace_id, conversation_thread_id, tool_call_id,
                            ticker, kind, title, slug, draft_path, bundle_sha256, status
                        )
                        VALUES (%s::uuid, %s, %s::uuid, %s::uuid, 'tc', 'NVDA', 'topic', 'T', 'note-purge',
                                'drafts/a.md', %s, 'published')
                        """,
                        (pr_id, target_uid, ws_pub, t_pub, "0" * 64),
                    )
                    await cur.execute(
                        """
                        INSERT INTO dalton_publications (
                            publish_request_id, user_id, workspace_id, ticker, kind, title,
                            bundle_sha256, approver_user_id
                        )
                        VALUES (%s::uuid, %s, %s::uuid, 'NVDA', 'topic', 'T', %s, %s)
                        """,
                        (pr_id, target_uid, ws_pub, "0" * 64, admin_uid),
                    )
                    await cur.execute(
                        """
                        INSERT INTO automations (
                            automation_id, user_id, name, trigger_type, cron_expression,
                            instruction, scope, status, workspace_id
                        )
                        VALUES (%s::uuid, %s, 'Published Brief', 'cron', '0 9 * * *', 'refresh', 'personal', 'paused', %s::uuid)
                        """,
                        (auto_pub, target_uid, ws_pub),
                    )
                    for ws in (ws_id, ws_pub):
                        await cur.execute(
                            "INSERT INTO workspace_files (workspace_id, file_path, file_name, file_size) "
                            "VALUES (%s::uuid, 'notes.md', 'notes.md', 1)",
                            (ws,),
                        )
                    await cur.execute(
                        "INSERT INTO share_links (code, workspace_id, kind, path) "
                        "VALUES (%s, %s::uuid, 'file', 'out/report.html')",
                        (link_code, ws_id),
                    )
                    await cur.execute(
                        "INSERT INTO drive_spaces (space_id, kind, user_id) VALUES (%s::uuid, 'personal', %s)",
                        (space_id, target_uid),
                    )
                    await cur.execute(
                        "INSERT INTO dalton_coverage (user_id, ticker, name) VALUES (%s, 'NVDA', 'Nvidia')",
                        (target_uid,),
                    )
                    await cur.execute(
                        "INSERT INTO dalton_daily_plans (user_id, plan_date) VALUES (%s, CURRENT_DATE)",
                        (target_uid,),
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

        # Claim & run the purge; one object delete fails, so purge_storage backs off
        # before deleting any row.
        claimed = await claim_next_member_purge(worker_id="w-pg-e2e")
        assert claimed is not None
        assert claimed["removal_id"] == rid
        assert claimed["step"] == "purge_prepare"

        assert await run_member_purge_row(claimed) == "failed"
        assert "purge_storage" in await _last_error(live_conn, rid)
        async with live_conn() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT COUNT(*) AS n FROM dalton_transcription_jobs WHERE job_id = %s", (job_id,)
                )
                assert (await cur.fetchone())["n"] == 1
                await cur.execute(
                    "UPDATE dalton_member_removals SET next_retry_at = clock_timestamp() "
                    "WHERE removal_id = %s::uuid",
                    (rid,),
                )
        first_pass = list(deleted_objects)
        deleted_objects.clear()

        # The retry rechecks and deletes the whole frozen list again, then finishes.
        claimed = await claim_next_member_purge(worker_id="w-pg-e2e-2")
        assert claimed is not None and claimed["step"] == "purge_storage"
        outcome = await run_member_purge_row(claimed)
        assert outcome == "processed", await _last_error(live_conn, rid)
        del_sb_mock.assert_awaited_once_with(target_uid)

        private_objects = {
            ("main", att_key),
            ("chat_upload", upload_key),
            ("asr", asr_src),
            ("asr", asr_res),
        }
        assert set(deleted_objects) == private_objects
        assert set(first_pass) <= private_objects
        assert ("main", att_kept_key) not in set(first_pass) | set(deleted_objects)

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
                    ("user_skills", "user_id"),
                    ("user_subagents", "user_id"),
                    ("mcp_description_jobs", "user_id"),
                    ("user_plugins", "user_id"),
                ):
                    await cur.execute(f"SELECT COUNT(*) AS n FROM {tbl} WHERE {col} = %s", (target_uid,))
                    assert (await cur.fetchone())["n"] == 0, f"expected {tbl} to be emptied"
                # Another member's subagents and MCP description jobs (and shared
                # brokerage jobs with user_id IS NULL) must not be touched.
                await cur.execute(
                    "SELECT COUNT(*) AS n FROM user_subagents WHERE user_id = %s",
                    (admin_uid,),
                )
                assert (await cur.fetchone())["n"] == 1
                await cur.execute(
                    "SELECT scope_key, user_id FROM mcp_description_jobs WHERE scope_key = ANY(%s::text[])",
                    ([target_mcp_scope, admin_mcp_scope, shared_mcp_scope],),
                )
                remaining_jobs = {r["scope_key"]: r["user_id"] for r in await cur.fetchall()}
                assert remaining_jobs == {admin_mcp_scope: admin_uid, shared_mcp_scope: None}
                # The uploaded skill's archive object is dropped once its row is gone.
                assert dropped_archives == [skill_key]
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
                # The member's workspace is tombstoned, the computer emptied and removed,
                # and the member's own thread is gone (Step 4b-1).
                await cur.execute("SELECT status FROM workspaces WHERE workspace_id = %s::uuid", (ws_id,))
                assert (await cur.fetchone())["status"] == "deleted"
                await cur.execute(
                    "SELECT status, is_primary FROM computers WHERE computer_id = %s::uuid", (comp_id,)
                )
                crow = await cur.fetchone()
                assert crow["status"] == "deleted" and crow["is_primary"] is False
                await cur.execute(
                    "SELECT COUNT(*) AS n FROM conversation_threads WHERE conversation_thread_id = %s::uuid",
                    (tid,),
                )
                assert (await cur.fetchone())["n"] == 0
                # Step 4b-2: the private rows whose objects went are deleted; the published
                # workspace, its thread, files, bound task and the attachment it shows stay.
                for sql, key in (
                    ("SELECT COUNT(*) AS n FROM dalton_chat_file_uploads WHERE upload_id = %s", upload_id),
                    ("SELECT COUNT(*) AS n FROM chat_attachments WHERE attachment_id = %s::uuid", att_id),
                    ("SELECT COUNT(*) AS n FROM dalton_transcription_jobs WHERE job_id = %s", job_id),
                    ("SELECT COUNT(*) AS n FROM automations WHERE automation_id = %s::uuid", auto_id),
                    ("SELECT COUNT(*) AS n FROM workspace_files WHERE workspace_id = %s::uuid", ws_id),
                    ("SELECT COUNT(*) AS n FROM share_links WHERE code = %s", link_code),
                    ("SELECT COUNT(*) AS n FROM drive_spaces WHERE space_id = %s::uuid", space_id),
                    ("SELECT COUNT(*) AS n FROM dalton_coverage WHERE user_id = %s", target_uid),
                    ("SELECT COUNT(*) AS n FROM dalton_daily_plans WHERE user_id = %s", target_uid),
                ):
                    await cur.execute(sql, (key,))
                    assert (await cur.fetchone())["n"] == 0, sql
                for sql, key in (
                    ("SELECT COUNT(*) AS n FROM chat_attachments WHERE attachment_id = %s::uuid", att_kept),
                    ("SELECT COUNT(*) AS n FROM automations WHERE automation_id = %s::uuid", auto_pub),
                    ("SELECT COUNT(*) AS n FROM workspace_files WHERE workspace_id = %s::uuid", ws_pub),
                    (
                        "SELECT COUNT(*) AS n FROM conversation_threads WHERE conversation_thread_id = %s::uuid",
                        t_pub,
                    ),
                    (
                        "SELECT COUNT(*) AS n FROM workspaces WHERE workspace_id = %s::uuid AND status <> 'deleted'",
                        ws_pub,
                    ),
                ):
                    await cur.execute(sql, (key,))
                    assert (await cur.fetchone())["n"] == 1, sql
                await cur.execute(
                    "SELECT summary_json -> 'purge_storage_stats' AS s FROM dalton_member_removals "
                    "WHERE removal_id = %s::uuid",
                    (rid,),
                )
                assert (await cur.fetchone())["s"] == {"candidates": 5, "deleted": 4, "kept": 1, "rows": 3}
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
                assert (await cur.fetchone())["n"] == 0
                await cur.execute("SELECT COUNT(*) AS n FROM store WHERE prefix = %s", (store_prefix,))
                assert (await cur.fetchone())["n"] == 0
                await cur.execute(
                    "SELECT summary_json -> 'sandbox_results' AS r FROM dalton_member_removals "
                    "WHERE removal_id = %s::uuid",
                    (rid,),
                )
                assert (await cur.fetchone())["r"] == {comp_id: "retired"}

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
                await cur.execute("DELETE FROM chat_attachments WHERE attachment_id = %s::uuid", (att_kept,))
                await cur.execute("DELETE FROM dalton_coverage WHERE user_id = %s", (target_uid,))
                await cur.execute("DELETE FROM dalton_daily_plans WHERE user_id = %s", (target_uid,))
                await cur.execute("DELETE FROM workspace_file_blobs WHERE user_id = %s", (target_uid,))
                await cur.execute("DELETE FROM user_skills WHERE user_id = %s", (target_uid,))
                await cur.execute(
                    "DELETE FROM user_subagents WHERE user_id = ANY(%s::text[])",
                    ([target_uid, admin_uid],),
                )
                await cur.execute(
                    "DELETE FROM mcp_description_jobs WHERE scope_key = ANY(%s::text[])",
                    ([target_mcp_scope, admin_mcp_scope, shared_mcp_scope],),
                )
                await cur.execute("DELETE FROM user_plugins WHERE user_id = %s", (target_uid,))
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
    purge_runtime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Step 4b0 pause lifted explicitly so this case keeps holding once 4b lifts it.
    monkeypatch.setattr(purge_mod, "_PURGE_PAUSED_UNTIL_CONTENT_DELETION", False)
    live_conn, _pool = live_get_db_connection
    await _ensure_langgraph_tables(_pool)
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


# ---------------------------------------------------------------------------
# 4. Content steps (Step 4b-1) and the chat-upload sweep between tombstone and purge_storage
# ---------------------------------------------------------------------------


async def test_pg_content_steps_delete_private_threads_and_sweep_keeps_colleague_upload(
    live_get_db_connection,
    purge_runtime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live_conn, local_pool = live_get_db_connection
    await _ensure_langgraph_tables(local_pool)
    monkeypatch.setattr(purge_mod, "_PURGE_PAUSED_UNTIL_CONTENT_DELETION", False)

    def _u() -> str:
        return str(uuid.uuid4())

    admin_uid, target_uid = f"test-admin-{_u()}", f"test-content-{_u()}"
    colleague_uid, holder_uid = f"test-coll-{_u()}", f"shared-{_u()}"
    label = store_label(target_uid)
    rid = _u()
    ws_own, ws_shared, ws_pub, comp = _u(), _u(), _u(), _u()
    home = get_home_workspace_id(target_uid)
    t_own, t_coll, t_sh_private, t_sh_shared, t_pub_pi = _u(), _u(), _u(), _u(), _u()
    auto_kept, pr_id = _u(), _u()
    up_kept, up_own = _u(), _u()
    upkey_kept = f"private-media/chat-uploads/{ws_own}/{up_kept}/kept.zip"
    upkey_own = f"private-media/chat-uploads/{ws_own}/{up_own}/own.zip"
    other_prefix = f"{store_label(colleague_uid)}.memory"
    all_ws = [ws_own, home, ws_shared, ws_pub]
    all_threads = [t_own, t_coll, t_sh_private, t_sh_shared, t_pub_pi]
    # Attachments: one only the kept personal-integration thread names, one only the member's own.
    att_pi, att_own = _u(), _u()
    attkey_pi = f"private-media/attachments/{att_pi}/pi.png"
    attkey_own = f"private-media/attachments/{att_own}/own.png"
    # Artifacts in the member's workspace: one the colleague's thread made and nobody
    # published, one it made that the member published, and one the member's thread made.
    link_coll, link_pub, link_own = f"lc-{_u()[:12]}", f"lp-{_u()[:12]}", f"lo-{_u()[:12]}"
    all_links = [link_coll, link_pub, link_own]

    for name in ("invalidate_member_removal_cache", "publish_member_removal_changed"):
        monkeypatch.setattr(purge_mod, name, create_autospec(getattr(purge_mod, name)))
    monkeypatch.setattr(
        purge_mod,
        "is_supabase_admin_mode",
        create_autospec(purge_mod.is_supabase_admin_mode, return_value=False),
    )

    # The chat-upload sweep, run for real against the database; only the bucket is a double.
    deleted_keys: list[str] = []

    def _delete_object(object_key: str) -> bool:
        deleted_keys.append(object_key)
        return True

    monkeypatch.setattr(
        chat_uploads_svc,
        "get_dalton_settings",
        create_autospec(chat_uploads_svc.get_dalton_settings, return_value=DaltonConfig(enabled=True)),
    )
    monkeypatch.setattr(
        chat_upload_storage,
        "is_chat_upload_storage_configured",
        create_autospec(chat_upload_storage.is_chat_upload_storage_configured, return_value=True),
    )
    monkeypatch.setattr(
        chat_upload_storage,
        "abort_multipart_upload",
        create_autospec(chat_upload_storage.abort_multipart_upload, return_value=True),
    )
    monkeypatch.setattr(
        chat_upload_storage,
        "delete_object",
        create_autospec(chat_upload_storage.delete_object, side_effect=_delete_object),
    )
    monkeypatch.setattr(
        main_storage, "is_storage_enabled", create_autospec(main_storage.is_storage_enabled, return_value=True)
    )
    monkeypatch.setattr(
        main_storage,
        "delete_object",
        create_autospec(main_storage.delete_object, side_effect=_delete_object),
    )

    # The sweep runs as purge_storage begins: after the tombstone, before 4b-2's object step.
    seen_at_storage: dict[str, Any] = {}
    real_storage_step = purge_mod._step_purge_storage

    async def _sweep_then_storage(row: dict[str, Any], *, lease_seconds: int) -> dict[str, Any]:
        async with live_conn() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute("SELECT status FROM workspaces WHERE workspace_id = %s::uuid", (ws_own,))
                seen_at_storage["ws_status"] = (await cur.fetchone())["status"]
        seen_at_storage["swept"] = await chat_uploads_svc.sweep_expired_chat_uploads_once()
        return await real_storage_step(row, lease_seconds=lease_seconds)

    monkeypatch.setattr(
        purge_mod,
        "_step_purge_storage",
        create_autospec(real_storage_step, side_effect=_sweep_then_storage),
    )

    index = iter(range(1, 100))

    async def _thread(
        cur: Any, tid: str, ws: str, *, user_id: str | None, created_by=None, shared=False, personal=False
    ) -> None:
        await cur.execute(
            """
            INSERT INTO conversation_threads (
                conversation_thread_id, workspace_id, current_status, thread_index,
                title, user_id, created_by, workspace_shared_at, has_personal_integration_data
            )
            VALUES (%s::uuid, %s::uuid, 'completed', %s, 't', %s, %s, CASE WHEN %s THEN NOW() END, %s)
            """,
            (tid, ws, next(index), user_id, created_by, shared, personal),
        )
        await cur.execute(
            """
            INSERT INTO checkpoints (thread_id, checkpoint_ns, checkpoint_id, checkpoint, metadata)
            VALUES (%s, '', 'cp-1', '{}'::jsonb, '{}'::jsonb)
            """,
            (tid,),
        )

    try:
        async with live_conn() as conn:
            async with conn.transaction():
                await _seed_user(conn, admin_uid, f"{admin_uid}@example.com", tier="admin")
                await _seed_user(conn, target_uid, f"{target_uid}@example.com", name="Content Member")
                await _seed_user(conn, colleague_uid, f"{colleague_uid}@example.com", name="Colleague")
                async with conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute(
                        "INSERT INTO users (user_id, auth_provider) VALUES (%s, 'shared_workspace')",
                        (holder_uid,),
                    )
                    await cur.execute(
                        "INSERT INTO computers (computer_id, user_id, name, kind, status, is_primary) "
                        "VALUES (%s::uuid, %s, 'Cloud', 'daytona', 'stopped', TRUE)",
                        (comp, target_uid),
                    )
                    for ws, owner, computer in (
                        (ws_own, target_uid, comp),
                        (home, target_uid, comp),
                        (ws_shared, holder_uid, None),
                        (ws_pub, target_uid, None),
                    ):
                        await cur.execute(
                            "INSERT INTO workspaces (workspace_id, user_id, name, status, computer_id, dir_name) "
                            "VALUES (%s::uuid, %s, %s, 'stopped', %s::uuid, %s)",
                            (ws, owner, f"ws-{ws[:8]}", computer, f"ws-{ws[:8]}" if computer else None),
                        )
                    await cur.execute(
                        "INSERT INTO shared_workspaces (workspace_id, holder_id, org_id, created_by) "
                        "VALUES (%s::uuid, %s, 'org', %s)",
                        (ws_shared, holder_uid, admin_uid),
                    )
                    # A workspace holding a publication stays whole (D2(a)), including its
                    # personal-integration thread and the automation pinned to that thread.
                    await cur.execute(
                        """
                        INSERT INTO dalton_publish_requests (
                            publish_request_id, user_id, workspace_id, conversation_thread_id, tool_call_id,
                            ticker, kind, title, slug, draft_path, bundle_sha256, status
                        )
                        VALUES (%s::uuid, %s, %s::uuid, %s::uuid, 'tc', 'NVDA', 'topic', 'T', %s,
                                'drafts/a.md', %s, 'published')
                        """,
                        (pr_id, target_uid, ws_pub, t_pub_pi, f"note-{pr_id[:8]}", "0" * 64),
                    )
                    await cur.execute(
                        """
                        INSERT INTO dalton_publications (
                            publish_request_id, user_id, workspace_id, ticker, kind, title,
                            bundle_sha256, approver_user_id
                        )
                        VALUES (%s::uuid, %s, %s::uuid, 'NVDA', 'topic', 'T', %s, %s)
                        """,
                        (pr_id, target_uid, ws_pub, "0" * 64, admin_uid),
                    )
                    await _thread(cur, t_pub_pi, ws_pub, user_id=target_uid, personal=True)
                    await cur.execute(
                        """
                        INSERT INTO automations (
                            automation_id, user_id, name, trigger_type, cron_expression,
                            instruction, scope, status, workspace_id, thread_strategy, conversation_thread_id
                        )
                        VALUES (%s::uuid, %s, 'kept', 'cron', '0 8 * * *', 'x', 'personal', 'paused',
                                %s::uuid, 'continue', %s::uuid)
                        """,
                        (auto_kept, target_uid, ws_pub, t_pub_pi),
                    )
                    await _thread(cur, t_own, ws_own, user_id=target_uid)
                    # A colleague's thread in the member's workspace: it outlives the tombstone.
                    await _thread(cur, t_coll, ws_own, user_id=colleague_uid)
                    for aid, key, tid in ((att_pi, attkey_pi, t_pub_pi), (att_own, attkey_own, t_own)):
                        await cur.execute(
                            """
                            INSERT INTO chat_attachments (
                                attachment_id, user_id, name, mime_type, size, mode, object_key,
                                state, expires_at
                            )
                            VALUES (%s::uuid, %s, 'f', 'image/png', 1, 'relay', %s, 'ready',
                                    NOW() + INTERVAL '1 day')
                            """,
                            (aid, target_uid, key),
                        )
                        await cur.execute(
                            """
                            INSERT INTO conversation_queries (
                                conversation_thread_id, turn_index, content, type, metadata, created_at
                            )
                            VALUES (%s::uuid, 1, 'q', 'follow_up', %s::jsonb, NOW())
                            """,
                            (tid, json.dumps({"attachments": [{"object_key": key}]})),
                        )
                    for code, tid, published in (
                        (link_coll, t_coll, False),
                        (link_pub, t_coll, True),
                        (link_own, t_own, True),
                    ):
                        path = f"out/{code}.html"
                        # Published under the workspace's owner, the member: shared, one version.
                        await cur.execute(
                            """
                            INSERT INTO share_links (
                                code, workspace_id, kind, path, created_thread_id, shared_at, files,
                                latest_seq, shared_seq, last_comment_number
                            )
                            VALUES (%s, %s::uuid, 'file', %s, %s::uuid,
                                    CASE WHEN %s THEN NOW() END, CASE WHEN %s THEN ARRAY[%s] END,
                                    %s, %s, 1)
                            RETURNING artifact_id
                            """,
                            (
                                code, ws_own, path, tid, published, published, path,
                                int(published), int(published),
                            ),
                        )
                        artifact_id = (await cur.fetchone())["artifact_id"]
                        if published:
                            await cur.execute(
                                """
                                INSERT INTO artifact_versions (artifact_id, seq, entry_path, origin, byte_len)
                                VALUES (%s, 1, %s, 'owner', 1)
                                """,
                                (artifact_id, path),
                            )
                        await cur.execute(
                            """
                            INSERT INTO artifact_comments (artifact_id, user_id, number, path, anchor)
                            VALUES (%s, %s, 1, %s, '{}'::jsonb)
                            """,
                            (artifact_id, colleague_uid, f"out/{code}.html"),
                        )
                    await _thread(cur, t_sh_private, ws_shared, user_id=target_uid, created_by=target_uid)
                    await _thread(
                        cur, t_sh_shared, ws_shared, user_id=target_uid, created_by=target_uid, shared=True
                    )
                    for up, key in ((up_kept, upkey_kept), (up_own, upkey_own)):
                        await cur.execute(
                            """
                            INSERT INTO dalton_chat_file_uploads (
                                upload_id, user_id, workspace_id, filename, safe_filename,
                                size_bytes, part_size, part_count, object_key, store_upload_id,
                                state, used_at
                            )
                            VALUES (%s, %s, %s, 'f.zip', 'f.zip', 1, 1, 1, %s, 's', 'ready', NOW())
                            """,
                            (up, target_uid, ws_own, key),
                        )
                    # The member's own thread names its upload in the query's attachments.
                    await cur.execute(
                        """
                        INSERT INTO conversation_queries (
                            conversation_thread_id, turn_index, content, type, metadata, created_at
                        )
                        VALUES (%s::uuid, 0, 'q', 'initial', %s::jsonb, NOW())
                        """,
                        (t_own, json.dumps({"attachments": [{"upload_id": up_own}]})),
                    )
                    # The member steered the other large upload into the colleague's running turn;
                    # it lives only in the turn slice's replay lines.
                    resp_id = _u()
                    await cur.execute(
                        """
                        INSERT INTO conversation_responses (
                            conversation_response_id, conversation_thread_id, turn_index, status,
                            metadata, created_at
                        )
                        VALUES (%s::uuid, %s::uuid, 0, 'in_progress', '{}'::jsonb, NOW())
                        """,
                        (resp_id, t_coll),
                    )
                    # The turn has ended; a live run would hold the workspace's delete.
                    await cur.execute(
                        "UPDATE conversation_responses SET status = 'completed' "
                        "WHERE conversation_response_id = %s::uuid",
                        (resp_id,),
                    )
                    steer = {
                        "event": "steering_delivered",
                        "data": {"messages": [{"attachments": [{"upload_id": up_kept}]}]},
                    }
                    await cur.execute(
                        """
                        INSERT INTO turn_slices (
                            conversation_response_id, conversation_thread_id, input_checkpoint_id,
                            tail_checkpoint_id, slice_key, slice_codec, slice, lines_key, lines
                        )
                        VALUES (%s::uuid, %s::uuid, 'in', 'tail', 'k', 'none', ''::bytea, 'lk', %s)
                        """,
                        (resp_id, t_coll, replay_lines.encode([replay_lines.line_of(steer)])),
                    )
                    for prefix in (f"{label}.memory", other_prefix):
                        await cur.execute(
                            "INSERT INTO store (prefix, key, value) VALUES (%s, 'm.md', '{\"v\":1}'::jsonb)",
                            (prefix,),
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
                            'internal', %s, clock_timestamp() - INTERVAL '5 minutes',
                            TRUE, TRUE, TRUE, TRUE
                        )
                        """,
                        (rid, target_uid, admin_uid, f"{target_uid}@example.com"),
                    )

        claimed = await claim_next_member_purge(worker_id="w-pg-content")
        assert claimed is not None and claimed["removal_id"] == rid
        assert await run_member_purge_row(claimed) == "processed", await _last_error(live_conn, rid)

        # The sweep ran with the workspace already tombstoned.
        assert seen_at_storage["ws_status"] == "deleted"
        assert upkey_own in deleted_keys
        assert upkey_kept not in deleted_keys

        async with live_conn() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT phase, step, summary_json FROM dalton_member_removals WHERE removal_id = %s::uuid",
                    (rid,),
                )
                lrow = await cur.fetchone()
                assert (lrow["phase"], lrow["step"]) == ("purged", "done")
                plan = lrow["summary_json"]["content_plan"]
                assert sorted(plan["delete_thread_ids"]) == sorted([t_own, t_sh_private])
                assert plan["keep_workspace_ids"] == [ws_pub]
                assert lrow["summary_json"]["sandbox_results"] == {comp: "retired"}
                await cur.execute(
                    "SELECT conversation_thread_id::text AS tid FROM automations WHERE automation_id = %s::uuid",
                    (auto_kept,),
                )
                assert (await cur.fetchone())["tid"] == t_pub_pi

                await cur.execute(
                    "SELECT conversation_thread_id::text AS id FROM conversation_threads "
                    "WHERE conversation_thread_id = ANY(%s::uuid[])",
                    (all_threads,),
                )
                assert {r["id"] for r in await cur.fetchall()} == {t_coll, t_sh_shared, t_pub_pi}
                await cur.execute(
                    "SELECT DISTINCT thread_id FROM checkpoints WHERE thread_id = ANY(%s::text[])",
                    (all_threads,),
                )
                assert {r["thread_id"] for r in await cur.fetchall()} == {t_coll, t_sh_shared, t_pub_pi}
                await cur.execute(
                    "SELECT prefix FROM store WHERE prefix = ANY(%s::text[])",
                    ([f"{label}.memory", other_prefix],),
                )
                assert [r["prefix"] for r in await cur.fetchall()] == [other_prefix]
                await cur.execute(
                    "SELECT workspace_id::text AS id, status FROM workspaces WHERE workspace_id = ANY(%s::uuid[])",
                    (all_ws,),
                )
                statuses = {r["id"]: r["status"] for r in await cur.fetchall()}
                assert statuses[ws_own] == "deleted" and statuses[home] == "deleted"
                assert statuses[ws_shared] != "deleted"
                assert statuses[ws_pub] != "deleted"

                # The upload the colleague's surviving thread replays keeps its row and object;
                # the one only the member's own thread named is cleaned as before.
                await cur.execute(
                    "SELECT upload_id, state, cleaned_at FROM dalton_chat_file_uploads "
                    "WHERE upload_id = ANY(%s::text[])",
                    ([up_kept, up_own],),
                )
                uploads = {r["upload_id"]: r for r in await cur.fetchall()}
                assert uploads[up_kept]["state"] == "ready"
                assert uploads[up_kept]["cleaned_at"] is None
                assert uploads[up_own]["state"] == "aborted"
                assert uploads[up_own]["cleaned_at"] is not None

                # The kept workspace's personal-integration thread keeps the attachment
                # only it names, row and object; the member's own thread's goes.
                await cur.execute(
                    "SELECT attachment_id::text AS id FROM chat_attachments "
                    "WHERE attachment_id = ANY(%s::uuid[])",
                    ([att_pi, att_own],),
                )
                assert {r["id"] for r in await cur.fetchall()} == {att_pi}
                assert attkey_own in deleted_keys
                assert attkey_pi not in deleted_keys

                # The colleague's thread's unpublished artifact stays with its comment; the one
                # the member published from that thread, and the member's own thread's, are deleted.
                await cur.execute(
                    """
                    SELECT l.code,
                           (SELECT COUNT(*) FROM artifact_versions v WHERE v.artifact_id = l.artifact_id) AS versions,
                           (SELECT COUNT(*) FROM artifact_comments c WHERE c.artifact_id = l.artifact_id) AS comments
                      FROM share_links l WHERE l.code = ANY(%s::text[])
                    """,
                    (all_links,),
                )
                links = {r["code"]: (r["versions"], r["comments"]) for r in await cur.fetchall()}
                assert links == {link_coll: (0, 1)}
    finally:
        async with live_conn() as conn:
            async with conn.cursor() as cur:
                await cur.execute("DELETE FROM checkpoints WHERE thread_id = ANY(%s::text[])", (all_threads,))
                await cur.execute(
                    "DELETE FROM store WHERE prefix = ANY(%s::text[])", ([f"{label}.memory", other_prefix],)
                )
                await cur.execute(
                    "DELETE FROM conversation_threads WHERE workspace_id = ANY(%s::uuid[])", (all_ws,)
                )
                await cur.execute("DELETE FROM dalton_chat_file_uploads WHERE user_id = %s", (target_uid,))
                await cur.execute(
                    "DELETE FROM chat_attachments WHERE attachment_id = ANY(%s::uuid[])", ([att_pi, att_own],)
                )
                await cur.execute(
                    "DELETE FROM share_links WHERE code = ANY(%s::text[])", (all_links,)
                )
                await cur.execute("DELETE FROM automations WHERE automation_id = %s::uuid", (auto_kept,))
                await cur.execute("DELETE FROM dalton_member_removals WHERE removal_id = %s::uuid", (rid,))
                await cur.execute("DELETE FROM shared_workspaces WHERE workspace_id = %s::uuid", (ws_shared,))
                await cur.execute("DELETE FROM workspaces WHERE workspace_id = ANY(%s::uuid[])", (all_ws,))
                await cur.execute("DELETE FROM computers WHERE computer_id = %s::uuid", (comp,))
                await cur.execute(
                    "DELETE FROM dalton_members WHERE LOWER(BTRIM(email)) = ANY(%s::text[])",
                    ([f"{admin_uid}@example.com", f"{target_uid}@example.com", f"{colleague_uid}@example.com"],),
                )
                await cur.execute(
                    "DELETE FROM users WHERE user_id = ANY(%s::text[])",
                    ([admin_uid, target_uid, colleague_uid, holder_uid],),
                )


async def test_pg_upload_claim_and_hold_read_share_one_snapshot_across_a_tombstone_commit(
    live_get_db_connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two connections: the sweep reads its hold while the workspace is live, the tombstone
    commits on another connection, then the sweep claims. The claim must not see the
    tombstone its hold read missed, and the next sweep holds the upload outright."""
    live_conn, _pool = live_get_db_connection
    target_uid, colleague_uid = f"test-race-{uuid.uuid4()}", f"test-race-coll-{uuid.uuid4()}"
    ws, t_coll, up = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())

    real_refs = storage_refs.thread_attachment_refs
    tombstoned_between = False

    async def _refs_then_tombstone(conn: Any, thread_ids: Any, **kw: Any) -> Any:
        nonlocal tombstoned_between
        refs = await real_refs(conn, thread_ids, **kw)
        if not tombstoned_between:
            tombstoned_between = True
            async with live_conn() as other:
                await other.execute(
                    "UPDATE workspaces SET status = 'deleted' WHERE workspace_id = %s::uuid", (ws,)
                )
        return refs

    monkeypatch.setattr(
        storage_refs,
        "thread_attachment_refs",
        create_autospec(real_refs, side_effect=_refs_then_tombstone),
    )

    try:
        async with live_conn() as conn:
            async with conn.transaction():
                await _seed_user(conn, target_uid, f"{target_uid}@example.com")
                await _seed_user(conn, colleague_uid, f"{colleague_uid}@example.com")
                async with conn.cursor() as cur:
                    await cur.execute(
                        "INSERT INTO workspaces (workspace_id, user_id, name, status) "
                        "VALUES (%s::uuid, %s, 'race', 'stopped')",
                        (ws, target_uid),
                    )
                    await cur.execute(
                        """
                        INSERT INTO conversation_threads (
                            conversation_thread_id, workspace_id, current_status, thread_index, title, user_id
                        )
                        VALUES (%s::uuid, %s::uuid, 'completed', 1, 't', %s)
                        """,
                        (t_coll, ws, colleague_uid),
                    )
                    await cur.execute(
                        """
                        INSERT INTO conversation_queries (
                            conversation_thread_id, turn_index, content, type, metadata, created_at
                        )
                        VALUES (%s::uuid, 0, 'q', 'initial', %s::jsonb, NOW())
                        """,
                        (t_coll, json.dumps({"attachments": [{"upload_id": up}]})),
                    )
                    await cur.execute(
                        """
                        INSERT INTO dalton_chat_file_uploads (
                            upload_id, user_id, workspace_id, filename, safe_filename,
                            size_bytes, part_size, part_count, object_key, store_upload_id,
                            state, used_at
                        )
                        VALUES (%s, %s, %s, 'f.zip', 'f.zip', 1, 1, 1, %s, 's', 'ready', NOW())
                        """,
                        (up, target_uid, ws, f"private-media/chat-uploads/{ws}/{up}/f.zip"),
                    )

        first = await chat_uploads_db.claim_cleanup_batch(limit=100)
        assert tombstoned_between
        assert up not in {str(r["upload_id"]) for r in first}
        # A fresh snapshot sees the tombstone and the colleague's thread, and holds it.
        second = await chat_uploads_db.claim_cleanup_batch(limit=100)
        assert up not in {str(r["upload_id"]) for r in second}

        async with live_conn() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT state, claim_token, cleaned_at FROM dalton_chat_file_uploads WHERE upload_id = %s",
                    (up,),
                )
                urow = await cur.fetchone()
        assert urow["state"] == "ready"
        assert urow["claim_token"] is None and urow["cleaned_at"] is None
    finally:
        async with live_conn() as conn:
            async with conn.cursor() as cur:
                await cur.execute("DELETE FROM dalton_chat_file_uploads WHERE upload_id = %s", (up,))
                await cur.execute(
                    "DELETE FROM conversation_threads WHERE conversation_thread_id = %s::uuid", (t_coll,)
                )
                await cur.execute("DELETE FROM workspaces WHERE workspace_id = %s::uuid", (ws,))
                await cur.execute(
                    "DELETE FROM users WHERE user_id = ANY(%s::text[])", ([target_uid, colleague_uid],)
                )
