"""Real PostgreSQL integration tests for Lane 245 Step 2c (member restore & durable coverage recovery).

Requires an explicit ``*_test`` PostgreSQL database (enforced by
``tests/integration/dalton/conftest.py``). Verifies all Step 2c acceptance criteria
against real PostgreSQL schema, constraints, triggers, and concurrency:

1. **Immediate restore during slow/timing-out Supabase ban + stale worker fencing**:
   Worker A claims a ``sealed`` row (``attempt_gen=1``) and blocks inside a slow
   ``ban_supabase_user`` call under ``dalton_supabase_sync:<uid>``; ``restore_member``
   commits immediately (``attempt_gen=2``, ``phase='restored'``, ``lease_owner=NULL``,
   ``runtime_stopped=TRUE``, ``supabase_synced=FALSE``); Worker A's commit, lease
   renewal, and failure writeback at ``attempt_gen=1`` all fail; Worker B then
   claims the ``restored`` row (``attempt_gen=3``) and converges ``unban_supabase_user``.
2. **Crash after restore commit recovered durably by Worker**:
   Real Phase 1 + Step 2b worker unbind on company & sector coverage units
   (plus a third unit rebound by another user while trashed); simulated crash
   immediately after ``restore_member`` commits leaves ``coverage_restored=FALSE``;
   ``MemberRemovalWorker`` scans ``phase='restored' AND NOT coverage_restored``,
   restores unbound company & sector units, rebuilds ``dalton_sector_members``
   projection from ``dalton_knowledge_versions``, skips the rebound unit, and
   commits ``coverage_restored=TRUE``.
3. **Automations restore original active/paused intent & skip missed runs**:
   Real Phase 1 pause + ``restore_member`` verifies active cron tasks get a future
   ``next_run_at > NOW()``, paused & disabled tasks keep their state, expired
   one-shots become ``paused`` with ``next_run_at=NULL``, and future one-shots
   return to ``active``.
4. **Expired ``trashed`` (``purge_after <= clock_timestamp()``) returns HTTP 409**:
   ``restore_member`` raises :class:`MemberRestoreConflictError` (409) with zero
   role/roster/ledger mutations.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
import uuid
from contextlib import ExitStack, asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import create_autospec, patch

import psycopg
import pytest
import pytest_asyncio
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

import src.dalton.auth.supabase_admin as supabase_admin_mod
import src.dalton.database.member_removals as member_removals_db
import src.dalton.services.member_removal_phase1 as phase1_mod
import src.dalton.services.member_removal_worker as worker_mod
import src.dalton.services.member_restore as restore_mod
import src.server.database.pool as pool_mod
from src.dalton.services.member_removal_phase1 import execute_member_removal_phase1
from src.dalton.services.member_removal_worker import LeaseLostError, MemberRemovalWorker
from src.dalton.services.member_restore import (
    MemberRestoreConflictError,
    restore_member,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest_asyncio.fixture
async def live_get_db_connection(
    test_db_uri: str,
    dalton_schema,
    patched_get_db_connection,
):
    """Function-scoped ``AsyncConnectionPool`` on the test's own live event loop.

    The session-scoped ``test_db_pool`` (``min_size=1``) is bound to the session
    fixture loop, so concurrent multi-connection tests can stall for 30s waiting
    for a second slot (``PoolTimeout``). Opening a dedicated ``min_size=2, max_size=8``
    pool on the test's own event loop avoids cross-loop pool contention without
    modifying production code.
    """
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
        if name.startswith(("src.", "ptc_agent."))
        and getattr(module, "get_db_connection", None) in targets
    ]
    with ExitStack() as stack:
        for module in holders:
            stack.enter_context(
                patch.object(module, "get_db_connection", _live_conn)
            )
        try:
            yield _live_conn
        finally:
            await local_pool.close()


async def _seed_user_and_role(
    conn: Any,
    user_id: str,
    email: str,
    tier: str,
    *,
    name: str = "Member",
    granted_by: str = "bootstrap",
) -> None:
    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO users (user_id, email, name, auth_provider, timezone)
            VALUES (%s, %s, %s, 'local', 'UTC')
            ON CONFLICT (user_id) DO NOTHING
            """,
            (user_id, email, name),
        )
        await cur.execute(
            """
            INSERT INTO dalton_user_roles (user_id, tier, granted_by)
            VALUES (%s, %s, %s)
            ON CONFLICT (user_id) DO UPDATE SET tier = EXCLUDED.tier
            """,
            (user_id, tier, granted_by),
        )
        await cur.execute(
            """
            INSERT INTO dalton_members (email, username, source)
            VALUES (%s, %s, 'invite')
            ON CONFLICT (email) DO NOTHING
            """,
            (email.lower(), email.split("@", 1)[0].lower()),
        )


async def _cleanup(
    conn: Any,
    *,
    user_ids: list[str],
    emails: list[str],
    removal_ids: list[str],
    unit_ids: list[str],
    ws_ids: list[str],
) -> None:
    async with conn.cursor() as cur:
        if removal_ids:
            await cur.execute(
                "DELETE FROM dalton_member_removals WHERE removal_id = ANY(%s::uuid[])",
                (removal_ids,),
            )
        if unit_ids:
            await cur.execute(
                "DELETE FROM dalton_sector_members WHERE sector_unit_id = ANY(%s::uuid[])",
                (unit_ids,),
            )
            await cur.execute(
                "DELETE FROM dalton_coverage_units WHERE unit_id = ANY(%s::uuid[])",
                (unit_ids,),
            )
        if ws_ids:
            await cur.execute(
                "DELETE FROM workspaces WHERE workspace_id = ANY(%s::uuid[])",
                (ws_ids,),
            )
        if emails:
            await cur.execute(
                "DELETE FROM dalton_members WHERE LOWER(BTRIM(email)) = ANY(%s::text[])",
                ([e.lower() for e in emails],),
            )
        if user_ids:
            await cur.execute(
                "DELETE FROM dalton_member_removals WHERE target_user_id = ANY(%s::text[])",
                (user_ids,),
            )
            await cur.execute(
                "DELETE FROM dalton_user_sharing WHERE user_id = ANY(%s::text[])",
                (user_ids,),
            )
            await cur.execute(
                "DELETE FROM users WHERE user_id = ANY(%s::text[])",
                (user_ids,),
            )


async def test_pg_restore_during_slow_supabase_ban_and_stale_worker_fenced(
    live_get_db_connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Restore commits immediately during a slow Supabase ban; stale worker is fenced out and next pass unbans."""
    admin_uid = f"test-admin-{uuid.uuid4()}"
    target_uid = f"test-ext-{uuid.uuid4()}"
    admin_email = f"{admin_uid}@example.com"
    target_email = f"{target_uid}@example.com"
    rid = str(uuid.uuid4())
    ban_task: asyncio.Task[Any] | None = None
    release_ban = asyncio.Event()

    monkeypatch.setattr(
        restore_mod,
        "get_dalton_auth_mode",
        create_autospec(restore_mod.get_dalton_auth_mode, return_value="supabase"),
    )
    monkeypatch.setattr(
        restore_mod,
        "_wake_removal_worker",
        create_autospec(restore_mod._wake_removal_worker),
    )
    monkeypatch.setattr(
        worker_mod,
        "is_supabase_admin_mode",
        create_autospec(worker_mod.is_supabase_admin_mode, return_value=True),
    )

    try:
        async with live_get_db_connection() as conn:
            async with conn.transaction():
                await _seed_user_and_role(conn, admin_uid, admin_email, "admin", name="Admin")
                async with conn.cursor() as cur:
                    await cur.execute(
                        """
                        INSERT INTO users (user_id, email, name, auth_provider, timezone)
                        VALUES (%s, %s, 'Sealed External', 'supabase', 'UTC')
                        ON CONFLICT (user_id) DO NOTHING
                        """,
                        (target_uid, target_email),
                    )
                await member_removals_db.insert_member_removal(
                    removal_id=rid,
                    target_user_id=target_uid,
                    actor_user_id=admin_uid,
                    mode="seal_external",
                    phase="sealed",
                    step="pending_ops",
                    previous_tier="external",
                    email_snapshot=target_email,
                    runtime_stopped=True,
                    supabase_synced=False,
                    coverage_unbound=True,
                    coverage_restored=True,
                    conn=conn,
                )

        # Worker A claims at attempt_gen = 1 and blocks inside ban_supabase_user
        claimed_a = await member_removals_db.claim_next_member_removal(
            worker_id="worker-a", lease_seconds=120
        )
        assert claimed_a is not None
        assert int(claimed_a["attempt_gen"]) == 1

        ban_started = asyncio.Event()

        async def _slow_ban(uid: str) -> supabase_admin_mod.SupabaseAdminResult:
            ban_started.set()
            await release_ban.wait()
            return supabase_admin_mod.SupabaseAdminResult(
                action="ban", status="applied", user_id=uid, status_code=200
            )

        ban_mock = create_autospec(worker_mod.ban_supabase_user, side_effect=_slow_ban)
        unban_mock = create_autospec(
            worker_mod.unban_supabase_user,
            return_value=supabase_admin_mod.SupabaseAdminResult(
                action="unban", status="applied", user_id=target_uid, status_code=200
            ),
        )
        monkeypatch.setattr(worker_mod, "ban_supabase_user", ban_mock)
        monkeypatch.setattr(worker_mod, "unban_supabase_user", unban_mock)

        worker_a = MemberRemovalWorker(worker_id="worker-a", stop_retry_s=0.0)
        ban_task = asyncio.create_task(
            worker_a._run_supabase_sync_todo(claimed_a, todo_state={})
        )
        await asyncio.wait_for(ban_started.wait(), timeout=5.0)

        # Admin restores immediately while Worker A is stalled inside ban HTTP!
        restored = await asyncio.wait_for(restore_member(target_uid, admin_uid), timeout=5.0)
        assert restored["phase"] == "restored"
        assert restored["step"] == "done"
        assert int(restored["attempt_gen"]) == 2
        assert restored["lease_owner"] is None
        assert restored["runtime_stopped"] is True
        assert restored["supabase_synced"] is False

        # Release stalled ban -> Worker A is fenced out by attempt_gen=2!
        release_ban.set()
        with pytest.raises(LeaseLostError):
            await asyncio.wait_for(ban_task, timeout=5.0)
        ban_task = None

        assert (
            await member_removals_db.renew_member_removal_lease(
                removal_id=rid,
                expected_attempt_gen=1,
                expected_phase="sealed",
                expected_step="pending_ops",
            )
            is False
        )
        assert (
            await member_removals_db.record_member_removal_failure(
                removal_id=rid,
                expected_attempt_gen=1,
                expected_phase="sealed",
                expected_step="pending_ops",
                error_message="ban timeout",
                backoff_seconds=30,
            )
            is None
        )

        # Worker B claims the restored row at attempt_gen=3 and unbans on Supabase
        worker_b = MemberRemovalWorker(worker_id="worker-b", stop_retry_s=0.0)
        outcome_b = await worker_b.process_one()
        assert outcome_b == "processed"
        unban_mock.assert_awaited_once_with(target_uid)

        settled = await member_removals_db.get_member_removal_by_id(rid)
        assert settled is not None
        assert settled["phase"] == "restored"
        assert int(settled["attempt_gen"]) == 3
        assert settled["supabase_synced"] is True
        assert settled["lease_owner"] is None

        # Verify role, roster, and audit persisted in real PostgreSQL
        async with live_get_db_connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT tier, granted_by FROM dalton_user_roles WHERE user_id = %s",
                    (target_uid,),
                )
                role_row = await cur.fetchone()
                await cur.execute(
                    "SELECT email FROM dalton_members WHERE LOWER(BTRIM(email)) = LOWER(BTRIM(%s))",
                    (target_email,),
                )
                member_row = await cur.fetchone()
                await cur.execute(
                    """
                    SELECT action, previous_tier, new_tier
                    FROM dalton_user_role_audit
                    WHERE target_user_id = %s
                    ORDER BY audit_id DESC
                    LIMIT 1
                    """,
                    (target_uid,),
                )
                audit_row = await cur.fetchone()
        assert role_row is not None and role_row["tier"] == "external"
        assert member_row is not None
        assert audit_row is not None
        assert audit_row["action"] == "set_tier"
        assert audit_row["previous_tier"] is None
        assert audit_row["new_tier"] == "external"
    finally:
        release_ban.set()
        if ban_task is not None and not ban_task.done():
            ban_task.cancel()
            try:
                await ban_task
            except (asyncio.CancelledError, LeaseLostError, Exception):
                pass
        async with live_get_db_connection() as conn:
            async with conn.transaction():
                await _cleanup(
                    conn,
                    user_ids=[admin_uid, target_uid],
                    emails=[admin_email, target_email],
                    removal_ids=[rid],
                    unit_ids=[],
                    ws_ids=[],
                )


async def test_pg_crash_after_restore_commit_recovered_by_worker_and_skips_rebound_unit(
    patched_get_db_connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Crash after restore commit leaves ``coverage_restored=FALSE``; Worker restores unbound units & sector projection and skips rebound units."""
    suffix = uuid.uuid4().hex[:6].upper()
    admin_uid = f"test-admin-{uuid.uuid4()}"
    target_uid = f"test-target-{uuid.uuid4()}"
    other_uid = f"test-other-{uuid.uuid4()}"
    admin_email = f"{admin_uid}@example.com"
    target_email = f"{target_uid}@example.com"
    other_email = f"{other_uid}@example.com"

    ws_comp = str(uuid.uuid4())
    ws_sector = str(uuid.uuid4())
    ws_rebound_orig = str(uuid.uuid4())
    ws_other = str(uuid.uuid4())
    unit_comp = str(uuid.uuid4())
    unit_sector = str(uuid.uuid4())
    unit_rebound = str(uuid.uuid4())
    rid: str | None = None

    monkeypatch.setattr(
        phase1_mod,
        "is_dalton_supabase_auth_enabled",
        create_autospec(phase1_mod.is_dalton_supabase_auth_enabled, return_value=False),
    )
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
    monkeypatch.setattr(
        worker_mod,
        "is_supabase_admin_mode",
        create_autospec(worker_mod.is_supabase_admin_mode, return_value=False),
    )

    try:
        async with patched_get_db_connection() as conn:
            async with conn.transaction():
                await _seed_user_and_role(conn, admin_uid, admin_email, "admin", name="Admin")
                await _seed_user_and_role(conn, target_uid, target_email, "internal", name="Target")
                await _seed_user_and_role(conn, other_uid, other_email, "internal", name="Other")
                async with conn.cursor() as cur:
                    for wid, uid, wname in (
                        (ws_comp, target_uid, "Comp WS"),
                        (ws_sector, target_uid, "Sector WS"),
                        (ws_rebound_orig, target_uid, "Rebound Orig WS"),
                        (ws_other, other_uid, "Other WS"),
                    ):
                        await cur.execute(
                            """
                            INSERT INTO workspaces (workspace_id, user_id, name, status)
                            VALUES (%s::uuid, %s, %s, 'stopped')
                            """,
                            (wid, uid, wname),
                        )
                    await cur.execute(
                        """
                        INSERT INTO dalton_coverage_units (
                            unit_id, kind, owner_user_id, created_by_user_id,
                            lead_analyst_user_id, slug, display_name, workspace_id,
                            ticker, ticker_key, status
                        )
                        VALUES
                            (%s::uuid, 'company', %s, %s, %s, %s, 'Comp Co', %s::uuid, %s, %s, 'active'),
                            (%s::uuid, 'sector', %s, %s, %s, %s, 'Tech Sector', %s::uuid, NULL, NULL, 'active'),
                            (%s::uuid, 'company', %s, %s, %s, %s, 'Rebound Co', %s::uuid, %s, %s, 'active')
                        """,
                        (
                            unit_comp,
                            target_uid,
                            target_uid,
                            target_uid,
                            f"co-{unit_comp[:8]}",
                            ws_comp,
                            f"CA{suffix}",
                            f"CA{suffix}",
                            unit_sector,
                            target_uid,
                            target_uid,
                            target_uid,
                            f"sec-{unit_sector[:8]}",
                            ws_sector,
                            unit_rebound,
                            target_uid,
                            target_uid,
                            target_uid,
                            f"rb-{unit_rebound[:8]}",
                            ws_rebound_orig,
                            f"RB{suffix}",
                            f"RB{suffix}",
                        ),
                    )
                    sector_doc = {
                        "members": [
                            {"id": "nvda-1", "name": "NVIDIA", "ticker": "NVDA"},
                            {"id": "msft-2", "name": "Microsoft", "ticker": "MSFT"},
                        ]
                    }
                    doc_json = json.dumps(sector_doc)
                    doc_sha = hashlib.sha256(doc_json.encode("utf-8")).hexdigest()
                    await cur.execute(
                        """
                        INSERT INTO dalton_knowledge_versions (
                            user_id, workspace_id, doc_key, version_no, source,
                            content, content_sha256, reason, schema_valid
                        )
                        VALUES (%s, %s::uuid, 'sector', 1, 'server', %s::jsonb, %s, 'seed sector', TRUE)
                        """,
                        (target_uid, ws_sector, doc_json, doc_sha),
                    )
                    await cur.execute(
                        """
                        INSERT INTO dalton_sector_members (
                            sector_unit_id, member_id, member_name, ticker, synced_version_no
                        )
                        VALUES (%s::uuid, 'nvda-1', 'NVIDIA', 'NVDA', 1)
                        """,
                        (unit_sector,),
                    )

        # Phase 1 removal (trash_30d)
        removal = await execute_member_removal_phase1(
            actor_user_id=admin_uid,
            target_user_id=target_uid,
            keep_data=False,
        )
        rid = str(removal["removal_id"])

        # Mark runtime_stopped=TRUE so Step 2b worker unbinds coverage units immediately
        async with patched_get_db_connection() as conn:
            async with conn.transaction():
                await conn.execute(
                    "UPDATE dalton_member_removals SET runtime_stopped = TRUE WHERE removal_id = %s::uuid",
                    (rid,),
                )

        worker_unbind = MemberRemovalWorker(worker_id="w-unbind", stop_retry_s=0.0)
        assert await worker_unbind.process_one() == "processed"

        # Another member rebinds unit_rebound to ws_other while target is in trash
        async with patched_get_db_connection() as conn:
            async with conn.transaction():
                await conn.execute(
                    """
                    UPDATE dalton_coverage_units
                    SET workspace_id = %s::uuid,
                        owner_user_id = %s,
                        lead_analyst_user_id = %s
                    WHERE unit_id = %s::uuid
                    """,
                    (ws_other, other_uid, other_uid, unit_rebound),
                )

        # Simulate crash immediately after restore_member commits tx 1 (before immediate tx 2 runs)
        async def _simulate_crash(restored_row: dict[str, Any]) -> dict[str, Any]:
            return restored_row

        monkeypatch.setattr(
            restore_mod,
            "_restore_coverage_units_post_commit",
            create_autospec(
                restore_mod._restore_coverage_units_post_commit,
                side_effect=_simulate_crash,
            ),
        )

        restored = await restore_member(target_uid, admin_uid)
        assert restored["phase"] == "restored"
        assert restored["coverage_restored"] is False

        # Background worker recovers coverage_restored durably!
        worker_recover = MemberRemovalWorker(worker_id="w-recover", stop_retry_s=0.0)
        assert await worker_recover.process_one() == "processed"

        settled = await member_removals_db.get_member_removal_by_id(rid)
        assert settled is not None
        assert settled["coverage_restored"] is True
        assert settled["lease_owner"] is None

        async with patched_get_db_connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT unit_id::text AS unit_id, workspace_id::text AS workspace_id,
                           owner_user_id, lead_analyst_user_id
                    FROM dalton_coverage_units
                    WHERE unit_id = ANY(%s::uuid[])
                    """,
                    ([unit_comp, unit_sector, unit_rebound],),
                )
                units = {r["unit_id"]: dict(r) for r in await cur.fetchall()}
                await cur.execute(
                    """
                    SELECT member_id, ticker
                    FROM dalton_sector_members
                    WHERE sector_unit_id = %s::uuid
                    ORDER BY position ASC
                    """,
                    (unit_sector,),
                )
                sector_rows = [dict(r) for r in await cur.fetchall()]

        assert units[unit_comp]["workspace_id"] == ws_comp
        assert units[unit_comp]["owner_user_id"] == target_uid
        assert units[unit_comp]["lead_analyst_user_id"] == target_uid

        assert units[unit_sector]["workspace_id"] == ws_sector
        assert units[unit_sector]["owner_user_id"] == target_uid
        assert units[unit_sector]["lead_analyst_user_id"] == target_uid
        assert [(r["member_id"], r["ticker"]) for r in sector_rows] == [
            ("nvda-1", "NVDA"),
            ("msft-2", "MSFT"),
        ]

        # Rebound unit untouched
        assert units[unit_rebound]["workspace_id"] == ws_other
        assert units[unit_rebound]["owner_user_id"] == other_uid
        assert units[unit_rebound]["lead_analyst_user_id"] == other_uid
    finally:
        async with patched_get_db_connection() as conn:
            async with conn.transaction():
                await _cleanup(
                    conn,
                    user_ids=[admin_uid, target_uid, other_uid],
                    emails=[admin_email, target_email, other_email],
                    removal_ids=[rid] if rid else [],
                    unit_ids=[unit_comp, unit_sector, unit_rebound],
                    ws_ids=[ws_comp, ws_sector, ws_rebound_orig, ws_other],
                )


async def test_pg_restore_automations_preserves_original_intent_and_skips_missed_runs(
    patched_get_db_connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real Phase 1 pause + ``restore_member`` restores active/paused/disabled/once automations and recalculates future cron."""
    admin_uid = f"test-admin-{uuid.uuid4()}"
    target_uid = f"test-target-{uuid.uuid4()}"
    admin_email = f"{admin_uid}@example.com"
    target_email = f"{target_uid}@example.com"

    auto_cron_active = str(uuid.uuid4())
    auto_cron_paused = str(uuid.uuid4())
    auto_disabled = str(uuid.uuid4())
    auto_once_past = str(uuid.uuid4())
    auto_once_future = str(uuid.uuid4())
    rid: str | None = None

    now_utc = datetime.now(timezone.utc)
    past_time = now_utc - timedelta(days=3)
    future_time = now_utc + timedelta(days=5)

    monkeypatch.setattr(
        phase1_mod,
        "is_dalton_supabase_auth_enabled",
        create_autospec(phase1_mod.is_dalton_supabase_auth_enabled, return_value=False),
    )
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
        async with patched_get_db_connection() as conn:
            async with conn.transaction():
                await _seed_user_and_role(conn, admin_uid, admin_email, "admin", name="Admin")
                await _seed_user_and_role(conn, target_uid, target_email, "internal", name="Target")
                async with conn.cursor() as cur:
                    await cur.execute(
                        """
                        INSERT INTO automations (
                            automation_id, user_id, name, trigger_type,
                            cron_expression, timezone, next_run_at, instruction,
                            status, disable_reason, scope
                        )
                        VALUES
                            (%s::uuid, %s, 'Active Cron', 'cron', '0 9 * * *', 'UTC', %s, 'Run daily', 'active', NULL, 'personal'),
                            (%s::uuid, %s, 'Paused Cron', 'cron', '0 10 * * *', 'UTC', NULL, 'Stay paused', 'paused', NULL, 'personal'),
                            (%s::uuid, %s, 'Disabled Cron', 'cron', '0 11 * * *', 'UTC', NULL, 'Stay disabled', 'disabled', 'model_retired', 'personal'),
                            (%s::uuid, %s, 'Expired Once', 'once', NULL, 'UTC', %s, 'Missed once', 'active', NULL, 'personal'),
                            (%s::uuid, %s, 'Future Once', 'once', NULL, 'UTC', %s, 'Future once', 'active', NULL, 'personal')
                        """,
                        (
                            auto_cron_active,
                            target_uid,
                            past_time,
                            auto_cron_paused,
                            target_uid,
                            auto_disabled,
                            target_uid,
                            auto_once_past,
                            target_uid,
                            past_time,
                            auto_once_future,
                            target_uid,
                            future_time,
                        ),
                    )

        removal = await execute_member_removal_phase1(
            actor_user_id=admin_uid,
            target_user_id=target_uid,
            keep_data=False,
        )
        rid = str(removal["removal_id"])

        before_restore = datetime.now(timezone.utc)
        await restore_member(target_uid, admin_uid)

        async with patched_get_db_connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT automation_id::text AS automation_id, status, next_run_at
                    FROM automations
                    WHERE automation_id = ANY(%s::uuid[])
                    """,
                    (
                        [
                            auto_cron_active,
                            auto_cron_paused,
                            auto_disabled,
                            auto_once_past,
                            auto_once_future,
                        ],
                    ),
                )
                rows = {r["automation_id"]: dict(r) for r in await cur.fetchall()}

        assert rows[auto_cron_active]["status"] == "active"
        assert rows[auto_cron_active]["next_run_at"] is not None
        assert rows[auto_cron_active]["next_run_at"] > before_restore

        assert rows[auto_cron_paused]["status"] == "paused"
        assert rows[auto_cron_paused]["next_run_at"] is None

        assert rows[auto_disabled]["status"] == "disabled"
        assert rows[auto_disabled]["next_run_at"] is None

        assert rows[auto_once_past]["status"] == "paused"
        assert rows[auto_once_past]["next_run_at"] is None

        assert rows[auto_once_future]["status"] == "active"
        assert rows[auto_once_future]["next_run_at"] is not None
        assert abs((rows[auto_once_future]["next_run_at"] - future_time).total_seconds()) < 1.0
    finally:
        async with patched_get_db_connection() as conn:
            async with conn.transaction():
                await _cleanup(
                    conn,
                    user_ids=[admin_uid, target_uid],
                    emails=[admin_email, target_email],
                    removal_ids=[rid] if rid else [],
                    unit_ids=[],
                    ws_ids=[],
                )


async def test_pg_restore_expired_trashed_returns_409(
    patched_get_db_connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Restoring a ``trashed`` row whose ``purge_after`` has already passed raises 409 without side effects."""
    admin_uid = f"test-admin-{uuid.uuid4()}"
    target_uid = f"test-expired-{uuid.uuid4()}"
    admin_email = f"{admin_uid}@example.com"
    target_email = f"{target_uid}@example.com"
    rid = str(uuid.uuid4())

    monkeypatch.setattr(
        restore_mod,
        "get_dalton_auth_mode",
        create_autospec(restore_mod.get_dalton_auth_mode, return_value="local"),
    )

    try:
        async with patched_get_db_connection() as conn:
            async with conn.transaction():
                await _seed_user_and_role(conn, admin_uid, admin_email, "admin", name="Admin")
                async with conn.cursor() as cur:
                    await cur.execute(
                        """
                        INSERT INTO users (user_id, email, name, auth_provider, timezone)
                        VALUES (%s, %s, 'Expired Member', 'local', 'UTC')
                        ON CONFLICT (user_id) DO NOTHING
                        """,
                        (target_uid, target_email),
                    )
                await member_removals_db.insert_member_removal(
                    removal_id=rid,
                    target_user_id=target_uid,
                    actor_user_id=admin_uid,
                    mode="trash_30d",
                    phase="trashed",
                    step="done",
                    previous_tier="internal",
                    email_snapshot=target_email,
                    purge_after=datetime.now(timezone.utc) - timedelta(minutes=1),
                    runtime_stopped=True,
                    supabase_synced=True,
                    coverage_unbound=True,
                    coverage_restored=True,
                    conn=conn,
                )

        with pytest.raises(MemberRestoreConflictError) as exc_info:
            await restore_member(target_uid, admin_uid)
        assert exc_info.value.status_code == 409
        assert exc_info.value.reason == "expired"

        fresh = await member_removals_db.get_member_removal_by_id(rid)
        assert fresh is not None
        assert fresh["phase"] == "trashed"
        async with patched_get_db_connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT 1 FROM dalton_user_roles WHERE user_id = %s",
                    (target_uid,),
                )
                assert await cur.fetchone() is None
    finally:
        async with patched_get_db_connection() as conn:
            async with conn.transaction():
                await _cleanup(
                    conn,
                    user_ids=[admin_uid, target_uid],
                    emails=[admin_email, target_email],
                    removal_ids=[rid],
                    unit_ids=[],
                    ws_ids=[],
                )


async def test_pg_stale_restored_row_superseded_by_newer_removal_does_not_rebind_or_unban(
    live_get_db_connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Restore -> remove again -> retrying the older ``restored`` row marks its todos done without rebinding coverage or unbanning."""
    suffix = uuid.uuid4().hex[:6].upper()
    admin_uid = f"test-admin-{uuid.uuid4()}"
    target_uid = f"test-target-{uuid.uuid4()}"
    admin_email = f"{admin_uid}@example.com"
    target_email = f"{target_uid}@example.com"
    ws_comp = str(uuid.uuid4())
    ws_sector = str(uuid.uuid4())
    unit_comp = str(uuid.uuid4())
    unit_sector = str(uuid.uuid4())
    rid_1: str | None = None
    rid_2: str | None = None

    monkeypatch.setattr(
        phase1_mod,
        "is_dalton_supabase_auth_enabled",
        create_autospec(phase1_mod.is_dalton_supabase_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        restore_mod,
        "get_dalton_auth_mode",
        create_autospec(restore_mod.get_dalton_auth_mode, return_value="supabase"),
    )
    monkeypatch.setattr(
        restore_mod,
        "_wake_removal_worker",
        create_autospec(restore_mod._wake_removal_worker),
    )
    monkeypatch.setattr(
        worker_mod,
        "is_supabase_admin_mode",
        create_autospec(worker_mod.is_supabase_admin_mode, return_value=True),
    )
    ban_mock = create_autospec(
        worker_mod.ban_supabase_user,
        return_value=supabase_admin_mod.SupabaseAdminResult(
            action="ban", status="applied", user_id=target_uid, status_code=200
        ),
    )
    unban_mock = create_autospec(
        worker_mod.unban_supabase_user,
        return_value=supabase_admin_mod.SupabaseAdminResult(
            action="unban", status="applied", user_id=target_uid, status_code=200
        ),
    )
    monkeypatch.setattr(worker_mod, "ban_supabase_user", ban_mock)
    monkeypatch.setattr(worker_mod, "unban_supabase_user", unban_mock)

    try:
        async with live_get_db_connection() as conn:
            async with conn.transaction():
                await _seed_user_and_role(conn, admin_uid, admin_email, "admin", name="Admin")
                await _seed_user_and_role(conn, target_uid, target_email, "internal", name="Target")
                async with conn.cursor() as cur:
                    for wid, wname in ((ws_comp, "Comp WS"), (ws_sector, "Sector WS")):
                        await cur.execute(
                            """
                            INSERT INTO workspaces (workspace_id, user_id, name, status)
                            VALUES (%s::uuid, %s, %s, 'stopped')
                            """,
                            (wid, target_uid, wname),
                        )
                    await cur.execute(
                        """
                        INSERT INTO dalton_coverage_units (
                            unit_id, kind, owner_user_id, created_by_user_id,
                            lead_analyst_user_id, slug, display_name, workspace_id,
                            ticker, ticker_key, status
                        )
                        VALUES
                            (%s::uuid, 'company', %s, %s, %s, %s, 'Comp Co', %s::uuid, %s, %s, 'active'),
                            (%s::uuid, 'sector', %s, %s, %s, %s, 'Sector Co', %s::uuid, NULL, NULL, 'active')
                        """,
                        (
                            unit_comp,
                            target_uid,
                            target_uid,
                            target_uid,
                            f"co-{unit_comp[:8]}",
                            ws_comp,
                            f"SR{suffix}",
                            f"SR{suffix}",
                            unit_sector,
                            target_uid,
                            target_uid,
                            target_uid,
                            f"sec-{unit_sector[:8]}",
                            ws_sector,
                        ),
                    )
                    sector_doc = {
                        "members": [
                            {"id": "aapl-1", "name": "Apple", "ticker": "AAPL"},
                        ]
                    }
                    doc_json = json.dumps(sector_doc)
                    doc_sha = hashlib.sha256(doc_json.encode("utf-8")).hexdigest()
                    await cur.execute(
                        """
                        INSERT INTO dalton_knowledge_versions (
                            user_id, workspace_id, doc_key, version_no, source,
                            content, content_sha256, reason, schema_valid
                        )
                        VALUES (%s, %s::uuid, 'sector', 1, 'server', %s::jsonb, %s, 'seed sector', TRUE)
                        """,
                        (target_uid, ws_sector, doc_json, doc_sha),
                    )
                    await cur.execute(
                        """
                        INSERT INTO dalton_sector_members (
                            sector_unit_id, member_id, member_name, ticker, synced_version_no
                        )
                        VALUES (%s::uuid, 'aapl-1', 'Apple', 'AAPL', 1)
                        """,
                        (unit_sector,),
                    )

        # Round 1: remove member and let worker unbind coverage units + ban on Supabase
        removal_1 = await execute_member_removal_phase1(
            actor_user_id=admin_uid,
            target_user_id=target_uid,
            keep_data=False,
        )
        rid_1 = str(removal_1["removal_id"])
        async with live_get_db_connection() as conn:
            async with conn.transaction():
                await conn.execute(
                    "UPDATE dalton_member_removals SET runtime_stopped = TRUE WHERE removal_id = %s::uuid",
                    (rid_1,),
                )
        worker_1 = MemberRemovalWorker(worker_id="w-round1", stop_retry_s=0.0)
        assert await worker_1.process_one() == "processed"
        ban_mock.assert_awaited_once_with(target_uid)

        # Restore member with simulated crash/backoff so rid_1 stays restored with both todos pending
        async def _simulate_backoff(restored_row: dict[str, Any]) -> dict[str, Any]:
            return restored_row

        monkeypatch.setattr(
            restore_mod,
            "_restore_coverage_units_post_commit",
            create_autospec(
                restore_mod._restore_coverage_units_post_commit,
                side_effect=_simulate_backoff,
            ),
        )
        restored_1 = await restore_member(target_uid, admin_uid)
        assert restored_1["phase"] == "restored"
        assert restored_1["coverage_restored"] is False
        assert restored_1["supabase_synced"] is False

        # Round 2: member is removed AGAIN before rid_1's restore todos retry!
        removal_2 = await execute_member_removal_phase1(
            actor_user_id=admin_uid,
            target_user_id=target_uid,
            keep_data=False,
        )
        rid_2 = str(removal_2["removal_id"])
        # Mark rid_2's todos done (as if round-2 unbind & ban already converged) so worker claims rid_1 next
        async with live_get_db_connection() as conn:
            async with conn.transaction():
                await conn.execute(
                    """
                    UPDATE dalton_member_removals
                    SET runtime_stopped = TRUE,
                        coverage_unbound = TRUE,
                        supabase_synced = TRUE,
                        step = 'done'
                    WHERE removal_id = %s::uuid
                    """,
                    (rid_2,),
                )

        # Worker now retries the stale restored row rid_1 -> must NOT rebind coverage units or call unban!
        worker_2 = MemberRemovalWorker(worker_id="w-stale-retry", stop_retry_s=0.0)
        assert await worker_2.process_one() == "processed"

        unban_mock.assert_not_awaited()
        stale_after = await member_removals_db.get_member_removal_by_id(rid_1)
        assert stale_after is not None
        assert stale_after["coverage_restored"] is True
        assert stale_after["supabase_synced"] is True
        assert stale_after["lease_owner"] is None

        active_after = await member_removals_db.get_member_removal_by_id(rid_2)
        assert active_after is not None
        assert active_after["phase"] == "trashed"

        async with live_get_db_connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT unit_id::text AS unit_id, workspace_id::text AS workspace_id,
                           owner_user_id, lead_analyst_user_id
                    FROM dalton_coverage_units
                    WHERE unit_id = ANY(%s::uuid[])
                    """,
                    ([unit_comp, unit_sector],),
                )
                units = {r["unit_id"]: dict(r) for r in await cur.fetchall()}
                await cur.execute(
                    "SELECT COUNT(*) AS cnt FROM dalton_sector_members WHERE sector_unit_id = %s::uuid",
                    (unit_sector,),
                )
                sector_cnt = int((await cur.fetchone())["cnt"])

        assert units[unit_comp]["workspace_id"] is None
        assert units[unit_comp]["owner_user_id"] == admin_uid
        assert units[unit_sector]["workspace_id"] is None
        assert units[unit_sector]["owner_user_id"] == admin_uid
        assert sector_cnt == 0
    finally:
        async with live_get_db_connection() as conn:
            async with conn.transaction():
                await _cleanup(
                    conn,
                    user_ids=[admin_uid, target_uid],
                    emails=[admin_email, target_email],
                    removal_ids=[r for r in (rid_1, rid_2) if r],
                    unit_ids=[unit_comp, unit_sector],
                    ws_ids=[ws_comp, ws_sector],
                )
