"""Real PostgreSQL integration tests for Lane 245 Step 2b (MemberRemovalWorker & coverage unbind).

Requires an explicit ``*_test`` PostgreSQL database (enforced by
``tests/integration/dalton/conftest.py``). Verifies real database concurrency,
generational lease fencing, transactional rollback, and schema constraints:

1. **Expired-lease stale worker blocked by ``attempt_gen``**: Worker A claims a
   ``trash_30d`` row (``attempt_gen=1``), its lease expires, and Worker B reclaims
   it (``attempt_gen=2``). Worker A's lease renewal, todo commit, failure writeback,
   and coverage-unit unbind transaction are all fenced out — and Worker A's
   coverage-unit unbind transaction rolls back cleanly in Postgres so Worker B's
   state is never corrupted.
2. **Exactly one winner between two concurrent workers**: Two workers invoke
   ``claim_next_member_removal`` concurrently against one due row; under
   ``FOR UPDATE SKIP LOCKED`` exactly one claims it and the other gets ``None``.
   Also verifies an unsupported ``transfer_to_admin`` row is not claimed.
3. **Coverage unit unbind satisfies ``NOT NULL`` constraints**: Active company
   unit, active sector unit (with ``dalton_sector_members`` projection), and
   unbound unit owned/led by target are unbound/reassigned to ``actor_user_id``
   in an independent transaction while satisfying ``d041`` ``NOT NULL`` constraints
   on ``owner_user_id``, ``lead_analyst_user_id``, and ``created_by_user_id``,
   atomically committing ``coverage_unbound = TRUE`` and snapshot metadata.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any
from unittest.mock import create_autospec

import pytest
from psycopg.rows import dict_row

import src.dalton.database.coverage_units as coverage_units_db  # noqa: F401
import src.dalton.database.member_removals as member_removals_db
import src.dalton.services.member_removal_worker as worker_mod
from src.dalton.services.member_removal_worker import MemberRemovalWorker

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def _seed_user(conn, user_id: str, email: str, name: str = "Member") -> None:
    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO users (user_id, email, name, auth_provider, timezone)
            VALUES (%s, %s, %s, 'local', 'UTC')
            ON CONFLICT (user_id) DO NOTHING
            """,
            (user_id, email, name),
        )


async def _cleanup(
    conn,
    *,
    user_ids: list[str],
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
        if user_ids:
            await cur.execute(
                "DELETE FROM dalton_member_removals WHERE target_user_id = ANY(%s::text[])",
                (user_ids,),
            )
            await cur.execute(
                "DELETE FROM users WHERE user_id = ANY(%s::text[])",
                (user_ids,),
            )


async def test_pg_two_workers_only_one_claims_and_ignores_unsupported_mode(
    patched_get_db_connection,
) -> None:
    """Two concurrent workers racing on one due row yield exactly one claim; ``transfer_to_admin`` is skipped."""
    uid_1 = f"test-u-{uuid.uuid4()}"
    uid_2 = f"test-u-{uuid.uuid4()}"
    admin_uid = f"test-admin-{uuid.uuid4()}"
    rid_due = str(uuid.uuid4())
    rid_transfer = str(uuid.uuid4())

    try:
        async with patched_get_db_connection() as conn:
            async with conn.transaction():
                await member_removals_db.insert_member_removal(
                    removal_id=rid_due,
                    target_user_id=uid_1,
                    actor_user_id=admin_uid,
                    mode="seal_external",
                    phase="sealed",
                    step="pending_ops",
                    previous_tier="external",
                    email_snapshot=f"{uid_1}@example.com",
                    runtime_stopped=False,
                    supabase_synced=True,
                    coverage_unbound=True,
                    conn=conn,
                )
                await member_removals_db.insert_member_removal(
                    removal_id=rid_transfer,
                    target_user_id=uid_2,
                    actor_user_id=admin_uid,
                    mode="transfer_to_admin",
                    phase="transferring",
                    step="stop_and_backup",
                    previous_tier="internal",
                    email_snapshot=f"{uid_2}@example.com",
                    runtime_stopped=False,
                    supabase_synced=False,
                    coverage_unbound=True,
                    conn=conn,
                )

        claim_a, claim_b = await asyncio.gather(
            member_removals_db.claim_next_member_removal(worker_id="worker-a", lease_seconds=120),
            member_removals_db.claim_next_member_removal(worker_id="worker-b", lease_seconds=120),
        )
        winners = [c for c in (claim_a, claim_b) if c is not None]
        assert len(winners) == 1
        assert winners[0]["removal_id"] == rid_due
        assert int(winners[0]["attempt_gen"]) == 1
        assert winners[0]["lease_owner"] in ("worker-a", "worker-b")

        # Subsequent claim ignores the unsupported transfer_to_admin row
        claim_c = await member_removals_db.claim_next_member_removal(
            worker_id="worker-c", lease_seconds=120
        )
        assert claim_c is None
        transfer_row = await member_removals_db.get_member_removal_by_id(rid_transfer)
        assert transfer_row is not None
        assert int(transfer_row["attempt_gen"]) == 0
        assert transfer_row["lease_owner"] is None
    finally:
        async with patched_get_db_connection() as conn:
            async with conn.transaction():
                await _cleanup(
                    conn,
                    user_ids=[uid_1, uid_2, admin_uid],
                    removal_ids=[rid_due, rid_transfer],
                    unit_ids=[],
                    ws_ids=[],
                )


async def test_pg_expired_lease_stale_worker_fenced_and_rolls_back_coverage_unbind(
    patched_get_db_connection,
) -> None:
    """A stale worker whose lease expired and was reclaimed is intercepted by ``attempt_gen`` and rolls back."""
    suffix = uuid.uuid4().hex[:6].upper()
    admin_uid = f"test-admin-{uuid.uuid4()}"
    target_uid = f"test-target-{uuid.uuid4()}"
    ws_id = str(uuid.uuid4())
    unit_id = str(uuid.uuid4())
    rid = str(uuid.uuid4())
    ticker = f"TS{suffix}"

    try:
        async with patched_get_db_connection() as conn:
            async with conn.transaction():
                await _seed_user(conn, admin_uid, f"{admin_uid}@example.com", "Admin")
                await _seed_user(conn, target_uid, f"{target_uid}@example.com", "Target")
                async with conn.cursor() as cur:
                    await cur.execute(
                        """
                        INSERT INTO workspaces (workspace_id, user_id, name, status)
                        VALUES (%s::uuid, %s, 'Target WS', 'stopped')
                        """,
                        (ws_id, target_uid),
                    )
                    await cur.execute(
                        """
                        INSERT INTO dalton_coverage_units (
                            unit_id, kind, owner_user_id, created_by_user_id,
                            lead_analyst_user_id, slug, display_name, workspace_id,
                            ticker, ticker_key, status
                        )
                        VALUES (
                            %s::uuid, 'company', %s, %s,
                            %s, %s, 'Test Co', %s::uuid,
                            %s, %s, 'active'
                        )
                        """,
                        (
                            unit_id,
                            target_uid,
                            target_uid,
                            target_uid,
                            f"co-{unit_id[:8]}",
                            ws_id,
                            ticker,
                            ticker,
                        ),
                    )
                await member_removals_db.insert_member_removal(
                    removal_id=rid,
                    target_user_id=target_uid,
                    actor_user_id=admin_uid,
                    mode="trash_30d",
                    phase="trashed",
                    step="pending_ops",
                    previous_tier="internal",
                    email_snapshot=f"{target_uid}@example.com",
                    runtime_stopped=True,
                    supabase_synced=True,
                    coverage_unbound=False,
                    conn=conn,
                )

        # Worker A claims at attempt_gen = 1
        claimed_a = await member_removals_db.claim_next_member_removal(
            worker_id="worker-a", lease_seconds=120
        )
        assert claimed_a is not None
        assert int(claimed_a["attempt_gen"]) == 1

        # Simulate Worker A stalling past lease expiry
        async with patched_get_db_connection() as conn:
            async with conn.transaction():
                await conn.execute(
                    """
                    UPDATE dalton_member_removals
                    SET lease_expires_at = clock_timestamp() - INTERVAL '5 seconds'
                    WHERE removal_id = %s::uuid
                    """,
                    (rid,),
                )

        # Worker B reclaims at attempt_gen = 2
        claimed_b = await member_removals_db.claim_next_member_removal(
            worker_id="worker-b", lease_seconds=120
        )
        assert claimed_b is not None
        assert int(claimed_b["attempt_gen"]) == 2
        assert claimed_b["lease_owner"] == "worker-b"

        # Stale Worker A attempts renewal, commit, failure writeback, and coverage unbind -> ALL blocked!
        assert (
            await member_removals_db.renew_member_removal_lease(
                removal_id=rid,
                expected_attempt_gen=1,
                expected_phase="trashed",
                expected_step="pending_ops",
            )
            is False
        )
        assert (
            await member_removals_db.commit_member_removal_todo(
                removal_id=rid,
                expected_attempt_gen=1,
                expected_phase="trashed",
                expected_step="pending_ops",
                coverage_unbound=True,
            )
            is None
        )
        assert (
            await member_removals_db.record_member_removal_failure(
                removal_id=rid,
                expected_attempt_gen=1,
                expected_phase="trashed",
                expected_step="pending_ops",
                error_message="stale error",
                backoff_seconds=30,
            )
            is None
        )

        # Stale Worker A runs process_claimed_row with its old attempt_gen=1 snapshot -> lease_lost & rollback!
        worker_a = MemberRemovalWorker(worker_id="worker-a", stop_retry_s=0.0)
        outcome_a = await worker_a.process_claimed_row(claimed_a)
        assert outcome_a == "lease_lost"

        # Verify PostgreSQL rolled back Worker A's coverage unit update and kept Worker B's lease intact
        async with patched_get_db_connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT workspace_id::text AS workspace_id, owner_user_id, lead_analyst_user_id
                    FROM dalton_coverage_units
                    WHERE unit_id = %s::uuid
                    """,
                    (unit_id,),
                )
                unit_row = await cur.fetchone()
        assert unit_row is not None
        assert unit_row["workspace_id"] == ws_id
        assert unit_row["lead_analyst_user_id"] == target_uid

        fresh_ledger = await member_removals_db.get_member_removal_by_id(rid)
        assert fresh_ledger is not None
        assert int(fresh_ledger["attempt_gen"]) == 2
        assert fresh_ledger["lease_owner"] == "worker-b"
        assert fresh_ledger["coverage_unbound"] is False
        assert fresh_ledger["last_error"] is None
    finally:
        async with patched_get_db_connection() as conn:
            async with conn.transaction():
                await _cleanup(
                    conn,
                    user_ids=[admin_uid, target_uid],
                    removal_ids=[rid],
                    unit_ids=[unit_id],
                    ws_ids=[ws_id],
                )


async def test_pg_coverage_unit_unbind_satisfies_not_null_and_clears_sector_projection(
    patched_get_db_connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real Postgres coverage unit unbind clears workspace_id & sector projection and satisfies NOT NULL."""
    suffix = uuid.uuid4().hex[:6].upper()
    admin_uid = f"test-admin-{uuid.uuid4()}"
    target_uid = f"test-target-{uuid.uuid4()}"
    ws_comp = str(uuid.uuid4())
    ws_sector = str(uuid.uuid4())
    unit_comp = str(uuid.uuid4())
    unit_sector = str(uuid.uuid4())
    unit_unbound = str(uuid.uuid4())
    rid = str(uuid.uuid4())
    ticker_comp = f"CP{suffix}"
    ticker_unb = f"UB{suffix}"

    monkeypatch.setattr(
        worker_mod,
        "is_supabase_admin_mode",
        create_autospec(worker_mod.is_supabase_admin_mode, return_value=False),
    )

    try:
        async with patched_get_db_connection() as conn:
            async with conn.transaction():
                await _seed_user(conn, admin_uid, f"{admin_uid}@example.com", "Admin")
                await _seed_user(conn, target_uid, f"{target_uid}@example.com", "Target")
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
                            (%s::uuid, 'company', %s, %s, %s, %s, 'Comp Unit', %s::uuid, %s, %s, 'active'),
                            (%s::uuid, 'sector', %s, %s, %s, %s, 'Sector Unit', %s::uuid, NULL, NULL, 'active'),
                            (%s::uuid, 'company', %s, %s, %s, %s, 'Unbound Unit', NULL, %s, %s, 'active')
                        """,
                        (
                            unit_comp,
                            target_uid,
                            target_uid,
                            target_uid,
                            f"co-{unit_comp[:8]}",
                            ws_comp,
                            ticker_comp,
                            ticker_comp,
                            unit_sector,
                            target_uid,
                            target_uid,
                            target_uid,
                            f"sec-{unit_sector[:8]}",
                            ws_sector,
                            unit_unbound,
                            target_uid,
                            target_uid,
                            target_uid,
                            f"unb-{unit_unbound[:8]}",
                            ticker_unb,
                            ticker_unb,
                        ),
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
                await member_removals_db.insert_member_removal(
                    removal_id=rid,
                    target_user_id=target_uid,
                    actor_user_id=admin_uid,
                    mode="trash_30d",
                    phase="trashed",
                    step="pending_ops",
                    previous_tier="internal",
                    email_snapshot=f"{target_uid}@example.com",
                    runtime_stopped=True,
                    supabase_synced=True,
                    coverage_unbound=False,
                    conn=conn,
                )

        worker = MemberRemovalWorker(worker_id="w-cov", stop_retry_s=0.0)
        outcome = await worker.process_one()
        assert outcome == "processed"

        # Verify all three units satisfy NOT NULL (reassigned to admin) and bound ones have workspace_id IS NULL
        async with patched_get_db_connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT unit_id::text AS unit_id, workspace_id::text AS workspace_id,
                           owner_user_id, lead_analyst_user_id, created_by_user_id
                    FROM dalton_coverage_units
                    WHERE unit_id = ANY(%s::uuid[])
                    ORDER BY unit_id ASC
                    """,
                    ([unit_comp, unit_sector, unit_unbound],),
                )
                units = {r["unit_id"]: dict(r) for r in await cur.fetchall()}

                await cur.execute(
                    "SELECT COUNT(*) AS cnt FROM dalton_sector_members WHERE sector_unit_id = %s::uuid",
                    (unit_sector,),
                )
                sector_cnt = int((await cur.fetchone())["cnt"])

        for uid in (unit_comp, unit_sector, unit_unbound):
            assert units[uid]["workspace_id"] is None
            assert units[uid]["owner_user_id"] == admin_uid
            assert units[uid]["lead_analyst_user_id"] == admin_uid
            assert units[uid]["created_by_user_id"] == target_uid

        assert sector_cnt == 0

        settled = await member_removals_db.get_member_removal_by_id(rid)
        assert settled is not None
        assert settled["coverage_unbound"] is True
        assert settled["step"] == "done"
        assert settled["settled_at"] is not None
        assert settled["lease_owner"] is None
        unbound_snap: list[dict[str, Any]] = settled["summary_json"]["unbound_coverage_units"]
        assert {s["unit_id"] for s in unbound_snap} == {unit_comp, unit_sector, unit_unbound}
    finally:
        async with patched_get_db_connection() as conn:
            async with conn.transaction():
                await _cleanup(
                    conn,
                    user_ids=[admin_uid, target_uid],
                    removal_ids=[rid],
                    unit_ids=[unit_comp, unit_sector, unit_unbound],
                    ws_ids=[ws_comp, ws_sector],
                )


async def test_pg_expired_lease_blocks_failure_writeback_before_reclaim(
    patched_get_db_connection,
) -> None:
    """Fix 5: Expired lease cannot write failure/backoff even before any new worker reclaims."""
    admin_uid = f"test-admin-{uuid.uuid4()}"
    target_uid = f"test-target-{uuid.uuid4()}"
    rid = str(uuid.uuid4())

    try:
        async with patched_get_db_connection() as conn:
            async with conn.transaction():
                await member_removals_db.insert_member_removal(
                    removal_id=rid,
                    target_user_id=target_uid,
                    actor_user_id=admin_uid,
                    mode="seal_external",
                    phase="sealed",
                    step="pending_ops",
                    previous_tier="external",
                    email_snapshot=f"{target_uid}@example.com",
                    runtime_stopped=True,
                    supabase_synced=False,
                    coverage_unbound=True,
                    conn=conn,
                )

        claimed = await member_removals_db.claim_next_member_removal(
            worker_id="worker-exp", lease_seconds=120
        )
        assert claimed is not None
        assert int(claimed["attempt_gen"]) == 1

        # Expire lease WITHOUT reclaiming by another worker (attempt_gen remains 1)
        async with patched_get_db_connection() as conn:
            async with conn.transaction():
                await conn.execute(
                    """
                    UPDATE dalton_member_removals
                    SET lease_expires_at = clock_timestamp() - INTERVAL '5 seconds'
                    WHERE removal_id = %s::uuid
                    """,
                    (rid,),
                )

        failed = await member_removals_db.record_member_removal_failure(
            removal_id=rid,
            expected_attempt_gen=1,
            expected_phase="sealed",
            expected_step="pending_ops",
            error_message="late failure after expiry",
            backoff_seconds=30,
        )
        assert failed is None

        fresh = await member_removals_db.get_member_removal_by_id(rid)
        assert fresh is not None
        assert int(fresh["attempt_count"]) == 0
        assert fresh["last_error"] is None
    finally:
        async with patched_get_db_connection() as conn:
            async with conn.transaction():
                await _cleanup(
                    conn,
                    user_ids=[admin_uid, target_uid],
                    removal_ids=[rid],
                    unit_ids=[],
                    ws_ids=[],
                )


async def test_pg_concurrent_removal_commit_vs_edit_start_preserves_history_or_exposes_run(
    patched_get_db_connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4 Fix 2 (real PostgreSQL): Phase 1 removal commit and edit/fork START serialize on
    ``account_advisory_lock_key(target_user_id)``:
    - When Phase 1 commits first, edit START returns HTTP 403 (``AccountSuspended``) and
      original thread history (queries, responses, ``latest_checkpoint_id``) is 100% preserved.
    - When edit START commits first, its ``in_progress`` run is committed before Phase 1
      and guaranteed to be visible to ``open_runs_of_user`` for runtime stop.
    """
    from src.dalton.auth.sessions import account_advisory_lock_key
    import src.dalton.services.member_runtime_stop as runtime_stop_mod
    import src.server.database.runs.lifecycle as tl_db
    from src.server.services.account import AccountSuspended

    monkeypatch.setattr(
        runtime_stop_mod,
        "is_dalton_enabled",
        create_autospec(runtime_stop_mod.is_dalton_enabled, return_value=True),
    )

    async def _seed_thread_with_history(
        conn: Any,
        *,
        admin_uid: str,
        target_uid: str,
        ws_id: str,
        thread_id: str,
    ) -> tuple[str, str, str, str]:
        q0, r0, q1, r1 = (str(uuid.uuid4()) for _ in range(4))
        await _seed_user(conn, admin_uid, f"{admin_uid}@example.com", "Admin")
        await _seed_user(conn, target_uid, f"{target_uid}@example.com", "Target")
        async with conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO workspaces (workspace_id, user_id, name, status)
                VALUES (%s::uuid, %s, 'Edit Race WS', 'stopped')
                """,
                (ws_id, target_uid),
            )
            await cur.execute(
                """
                INSERT INTO conversation_threads (
                    conversation_thread_id, workspace_id, user_id, current_status,
                    thread_index, latest_checkpoint_id
                )
                VALUES (%s::uuid, %s::uuid, %s, 'completed', 1, 'cp-1')
                """,
                (thread_id, ws_id, target_uid),
            )
            for idx, (qid, rid_row) in enumerate(((q0, r0), (q1, r1))):
                await cur.execute(
                    """
                    INSERT INTO conversation_queries (
                        conversation_query_id, conversation_thread_id, turn_index, content, type, created_at
                    )
                    VALUES (%s::uuid, %s::uuid, %s, %s, 'initial', NOW())
                    """,
                    (qid, thread_id, idx, f"prompt-{idx}"),
                )
                await cur.execute(
                    """
                    INSERT INTO conversation_responses (
                        conversation_response_id, conversation_thread_id, turn_index,
                        status, attempt_no, request_key, user_id, created_at
                    )
                    VALUES (%s::uuid, %s::uuid, %s, 'in_progress', 1, %s, %s, NOW())
                    """,
                    (rid_row, thread_id, idx, str(uuid.uuid4()), target_uid),
                )
                await cur.execute(
                    "UPDATE conversation_responses SET status = 'completed' "
                    "WHERE conversation_response_id = %s::uuid",
                    (rid_row,),
                )
        return q0, r0, q1, r1

    async def _read_history(
        conn: Any, thread_id: str
    ) -> tuple[list[int], list[tuple[int, str]], str | None]:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT turn_index FROM conversation_queries WHERE conversation_thread_id = %s::uuid ORDER BY turn_index",
                (thread_id,),
            )
            q_turns = [int(r["turn_index"]) for r in (await cur.fetchall() or [])]
            await cur.execute(
                "SELECT turn_index, status FROM conversation_responses WHERE conversation_thread_id = %s::uuid ORDER BY turn_index, attempt_no",
                (thread_id,),
            )
            r_rows = [
                (int(r["turn_index"]), str(r["status"]))
                for r in (await cur.fetchall() or [])
            ]
            await cur.execute(
                "SELECT latest_checkpoint_id FROM conversation_threads WHERE conversation_thread_id = %s::uuid",
                (thread_id,),
            )
            th = await cur.fetchone()
            cp = th["latest_checkpoint_id"] if th else None
        return q_turns, r_rows, cp

    # --- Subtest A: deterministic Phase 1 acquires account_advisory_lock_key first while edit START waits ---
    admin_uid = f"test-admin-{uuid.uuid4()}"
    target_uid = f"test-target-{uuid.uuid4()}"
    ws_id = str(uuid.uuid4())
    thread_id = str(uuid.uuid4())
    run_id = str(uuid.uuid4())
    rid = str(uuid.uuid4())
    try:
        async with patched_get_db_connection() as conn:
            async with conn.transaction():
                await _seed_thread_with_history(
                    conn,
                    admin_uid=admin_uid,
                    target_uid=target_uid,
                    ws_id=ws_id,
                    thread_id=thread_id,
                )

        phase1_locked = asyncio.Event()

        async def _phase1_first() -> None:
            async with patched_get_db_connection() as conn:
                async with conn.transaction():
                    async with conn.cursor() as cur:
                        await cur.execute(
                            "SELECT pg_advisory_xact_lock(%s)",
                            (account_advisory_lock_key(target_uid),),
                        )
                    phase1_locked.set()
                    await asyncio.sleep(0.08)
                    await member_removals_db.insert_member_removal(
                        removal_id=rid,
                        target_user_id=target_uid,
                        actor_user_id=admin_uid,
                        mode="trash_30d",
                        phase="trashed",
                        step="pending_ops",
                        previous_tier="internal",
                        email_snapshot=f"{target_uid}@example.com",
                        runtime_stopped=False,
                        supabase_synced=True,
                        coverage_unbound=True,
                        conn=conn,
                    )

        async def _edit_start_second() -> int:
            await phase1_locked.wait()
            try:
                await tl_db.start_run(
                    run_id=run_id,
                    thread_id=thread_id,
                    request_key=str(uuid.uuid4()),
                    query=tl_db.QuerySpec(
                        query_id=str(uuid.uuid4()),
                        content="edited turn 1",
                        query_type="initial",
                    ),
                    fork=tl_db.ForkSpec(
                        from_turn=1,
                        checkpoint_id="cp-edit",
                        branch_tip="cp-1",
                    ),
                    user_id=target_uid,
                )
                return 200
            except AccountSuspended as exc:
                return int(exc.status_code)

        _, status_code = await asyncio.gather(_phase1_first(), _edit_start_second())
        assert status_code == 403

        async with patched_get_db_connection() as conn:
            q_turns, r_rows, cp = await _read_history(conn, thread_id)
        # History MUST be 100% preserved — zero truncation occurred!
        assert q_turns == [0, 1]
        assert r_rows == [(0, "completed"), (1, "completed")]
        assert cp == "cp-1"
        open_runs = await tl_db.open_runs_of_user(target_uid, started_before=None)
        assert open_runs == []
    finally:
        async with patched_get_db_connection() as conn:
            async with conn.transaction():
                await _cleanup(
                    conn,
                    user_ids=[admin_uid, target_uid],
                    removal_ids=[rid],
                    unit_ids=[],
                    ws_ids=[ws_id],
                )

    # --- Subtest B: 6 rounds barrier-synchronized concurrent Phase 1 commit vs edit START ---
    for _round in range(6):
        admin_uid = f"test-admin-{uuid.uuid4()}"
        target_uid = f"test-target-{uuid.uuid4()}"
        ws_id = str(uuid.uuid4())
        thread_id = str(uuid.uuid4())
        run_id = str(uuid.uuid4())
        rid = str(uuid.uuid4())

        try:
            async with patched_get_db_connection() as conn:
                async with conn.transaction():
                    await _seed_thread_with_history(
                        conn,
                        admin_uid=admin_uid,
                        target_uid=target_uid,
                        ws_id=ws_id,
                        thread_id=thread_id,
                    )

            barrier = asyncio.Barrier(2)

            async def _commit_removal() -> None:
                await barrier.wait()
                async with patched_get_db_connection() as conn:
                    async with conn.transaction():
                        async with conn.cursor() as cur:
                            await cur.execute(
                                "SELECT pg_advisory_xact_lock(%s)",
                                (account_advisory_lock_key(target_uid),),
                            )
                        await member_removals_db.insert_member_removal(
                            removal_id=rid,
                            target_user_id=target_uid,
                            actor_user_id=admin_uid,
                            mode="trash_30d",
                            phase="trashed",
                            step="pending_ops",
                            previous_tier="internal",
                            email_snapshot=f"{target_uid}@example.com",
                            runtime_stopped=False,
                            supabase_synced=True,
                            coverage_unbound=True,
                            conn=conn,
                        )

            async def _attempt_edit_start() -> str:
                await barrier.wait()
                try:
                    await tl_db.start_run(
                        run_id=run_id,
                        thread_id=thread_id,
                        request_key=str(uuid.uuid4()),
                        query=tl_db.QuerySpec(
                            query_id=str(uuid.uuid4()),
                            content="edited turn 1",
                            query_type="initial",
                        ),
                        fork=tl_db.ForkSpec(
                            from_turn=1,
                            checkpoint_id="cp-edit",
                            branch_tip="cp-1",
                        ),
                        user_id=target_uid,
                    )
                    return "admitted"
                except AccountSuspended as exc:
                    assert exc.status_code == 403
                    return "rejected"

            _, start_outcome = await asyncio.gather(_commit_removal(), _attempt_edit_start())

            open_runs = await tl_db.open_runs_of_user(target_uid, started_before=None)
            open_ids = {str(r["conversation_response_id"]) for r in open_runs}
            async with patched_get_db_connection() as conn:
                q_turns, r_rows, cp = await _read_history(conn, thread_id)

            if start_outcome == "rejected":
                # 403 rejected -> original history completely intact and no open run!
                assert run_id not in open_ids
                assert q_turns == [0, 1]
                assert r_rows == [(0, "completed"), (1, "completed")]
                assert cp == "cp-1"
            else:
                # Edit START completed before Phase 1 -> committed open run is visible to runtime stop!
                assert run_id in open_ids
                assert cp == "cp-edit"
        finally:
            async with patched_get_db_connection() as conn:
                async with conn.transaction():
                    await _cleanup(
                        conn,
                        user_ids=[admin_uid, target_uid],
                        removal_ids=[rid],
                        unit_ids=[],
                        ws_ids=[ws_id],
                    )
