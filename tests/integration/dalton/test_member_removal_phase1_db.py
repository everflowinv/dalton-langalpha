"""Real PostgreSQL integration tests for Lane 245 Step 2a (Phase 1 synchronous cutoff).

Requires an explicit ``*_test`` PostgreSQL database (enforced by
``tests/integration/dalton/conftest.py``). Verifies real database locking,
concurrency, and transaction atomicity:

1. Two administrators mutually removing each other concurrently serialize cleanly
   under Level 0a ``ORDER BY user_id COLLATE "C" ASC FOR UPDATE`` without deadlock;
   exactly one succeeds and the other is rejected.
2. Repeated concurrent runs of ``execute_member_removal_phase1`` vs
   ``soft_delete_automation`` (REST ``DELETE /automations/{id}``) complete without
   PostgreSQL deadlock under ``lock_user_automations -> lock_user_profile``.
3. Repeated concurrent runs of ``execute_member_removal_phase1`` vs
   ``begin_execution_if_not_deleted`` complete without PostgreSQL deadlock under
   ``FOR UPDATE OF e -> automations FOR UPDATE -> post-pause rescan (SKIP LOCKED)``.
4. Shared computer data token revocation finds the removed member even after another
   member replaced ``computer_data_tokens.user_id``, records ONLY the removed member
   in ``revoke_users`` on the same transaction connection, leaves the other member's
   live token (``user_id``, ``expires_at``, ``held_by``, ``tokens_until``) intact,
   does not touch shared computers where only the other member minted (even when the
   removed member is in ``shared_workspace_members`` / ``command_runs``), and rolls
   back atomically on mid-transaction failure.
5. Concurrent ``import_env_roster_to_db`` and ``execute_member_removal_phase1``
   serialize cleanly without writing back ``env_import`` roles for the removed member.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import create_autospec

import pytest
from fastapi import HTTPException
from psycopg.rows import dict_row

import src.dalton.auth.bootstrap as bootstrap_mod
import src.dalton.auth.roles as roles_mod
import src.dalton.services.automation_recycle as recycle_mod
import src.dalton.services.member_removal_phase1 as phase1_mod
from src.server.database import automation_executions as exec_db
from src.server.database import computer_data_tokens as data_tokens_db

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def _seed_user_and_role(
    conn,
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
            (email, email.split("@", 1)[0]),
        )


async def _cleanup_users(conn, user_ids: list[str], emails: list[str]) -> None:
    async with conn.cursor() as cur:
        await cur.execute(
            "DELETE FROM dalton_member_removals WHERE target_user_id = ANY(%s::text[])",
            (user_ids,),
        )
        await cur.execute(
            "DELETE FROM dalton_credential_holder WHERE holder_user_id = ANY(%s::text[])",
            (user_ids,),
        )
        await cur.execute(
            "DELETE FROM dalton_user_sharing WHERE user_id = ANY(%s::text[])",
            (user_ids,),
        )
        if emails:
            await cur.execute(
                "DELETE FROM dalton_members WHERE LOWER(BTRIM(email)) = ANY(%s::text[])",
                ([e.lower() for e in emails],),
            )
            await cur.execute(
                "DELETE FROM dalton_roster_pending WHERE email_norm = ANY(%s::text[])",
                ([e.lower() for e in emails],),
            )
        await cur.execute(
            "DELETE FROM dalton_pending_roles_by_uuid WHERE user_id = ANY(%s::text[])",
            (user_ids,),
        )
        await cur.execute(
            "DELETE FROM dalton_coverage_units WHERE owner_user_id = ANY(%s::text[]) OR lead_analyst_user_id = ANY(%s::text[])",
            (user_ids, user_ids),
        )
        await cur.execute(
            "DELETE FROM workspaces WHERE user_id = ANY(%s::text[])",
            (user_ids,),
        )
        await cur.execute(
            "DELETE FROM users WHERE user_id = ANY(%s::text[])",
            (user_ids,),
        )


async def test_concurrent_mutual_admin_removal_serializes_cleanly(
    patched_get_db_connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    suffix = uuid.uuid4().hex[:8]
    admin_a = f"p1-mut-a-{suffix}"
    admin_b = f"p1-mut-b-{suffix}"
    email_a = f"p1-mut-a-{suffix}@example.test"
    email_b = f"p1-mut-b-{suffix}@example.test"

    monkeypatch.setattr(
        phase1_mod,
        "publish_member_removal_changed",
        create_autospec(phase1_mod.publish_member_removal_changed),
    )

    try:
        async with patched_get_db_connection() as conn:
            await _seed_user_and_role(conn, admin_a, email_a, "admin", name="Admin A")
            await _seed_user_and_role(conn, admin_b, email_b, "admin", name="Admin B")

        barrier = asyncio.Barrier(2)

        async def _run(actor: str, target: str) -> tuple[str, Any]:
            await barrier.wait()
            try:
                res = await phase1_mod.execute_member_removal_phase1(
                    actor_user_id=actor,
                    target_user_id=target,
                    keep_data=False,
                )
                return ("ok", res)
            except HTTPException as exc:
                return ("http_error", exc.status_code)

        outcomes = await asyncio.gather(
            _run(admin_a, admin_b),
            _run(admin_b, admin_a),
        )
        ok_results = [o for o in outcomes if o[0] == "ok"]
        err_results = [o for o in outcomes if o[0] == "http_error"]

        assert len(ok_results) == 1
        assert len(err_results) == 1
        assert err_results[0][1] in (403, 409)

        async with patched_get_db_connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT user_id FROM dalton_user_roles WHERE user_id = ANY(%s::text[]) AND tier = 'admin'",
                    ([admin_a, admin_b],),
                )
                remaining_admins = [r["user_id"] for r in await cur.fetchall()]
                await cur.execute(
                    "SELECT target_user_id, phase FROM dalton_member_removals WHERE target_user_id = ANY(%s::text[])",
                    ([admin_a, admin_b],),
                )
                removal_rows = await cur.fetchall()

        assert len(remaining_admins) == 1
        assert len(removal_rows) == 1
        assert removal_rows[0]["phase"] == "trashed"
        assert removal_rows[0]["target_user_id"] != remaining_admins[0]
    finally:
        async with patched_get_db_connection() as conn:
            await _cleanup_users(conn, [admin_a, admin_b], [email_a, email_b])


async def test_phase1_concurrent_with_soft_delete_automation_repeated_no_deadlock(
    patched_get_db_connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """5 consecutive rounds of Phase 1 vs REST soft_delete_automation must never deadlock."""
    monkeypatch.setattr(
        phase1_mod,
        "publish_member_removal_changed",
        create_autospec(phase1_mod.publish_member_removal_changed),
    )

    for _round in range(5):
        suffix = uuid.uuid4().hex[:8]
        admin_uid = f"p1-sd-adm-{suffix}"
        target_uid = f"p1-sd-tgt-{suffix}"
        admin_email = f"p1-sd-adm-{suffix}@example.test"
        target_email = f"p1-sd-tgt-{suffix}@example.test"
        auto_id = str(uuid.uuid4())
        exec_id = str(uuid.uuid4())

        try:
            async with patched_get_db_connection() as conn:
                await _seed_user_and_role(conn, admin_uid, admin_email, "admin")
                await _seed_user_and_role(conn, target_uid, target_email, "internal")
                async with conn.cursor() as cur:
                    await cur.execute(
                        """
                        INSERT INTO automations (
                            automation_id, user_id, name, trigger_type,
                            cron_expression, timezone, instruction, status, scope
                        )
                        VALUES (
                            %s::uuid, %s, 'Soft Delete Race', 'cron',
                            '0 9 * * *', 'UTC', 'Check market', 'active', 'personal'
                        )
                        """,
                        (auto_id, target_uid),
                    )
                    await cur.execute(
                        """
                        INSERT INTO automation_executions (
                            automation_execution_id, automation_id, status, scheduled_at
                        )
                        VALUES (%s::uuid, %s::uuid, 'pending', NOW())
                        """,
                        (exec_id, auto_id),
                    )

            barrier = asyncio.Barrier(2)

            async def _remove():
                await barrier.wait()
                return await phase1_mod.execute_member_removal_phase1(
                    actor_user_id=admin_uid,
                    target_user_id=target_uid,
                    keep_data=False,
                )

            async def _soft_delete():
                await barrier.wait()
                return await recycle_mod.soft_delete_automation(
                    auto_id,
                    actor_user_id=target_uid,
                    expected_config_version=None,
                    owner_user_id=target_uid,
                    company=False,
                )

            removal_row, _deleted = await asyncio.gather(_remove(), _soft_delete())
            assert removal_row["phase"] == "trashed"

            async with patched_get_db_connection() as conn:
                async with conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute(
                        "SELECT status, deleted_at FROM automations WHERE automation_id = %s::uuid",
                        (auto_id,),
                    )
                    arow = await cur.fetchone()
                    await cur.execute(
                        "SELECT status FROM automation_executions WHERE automation_execution_id = %s::uuid",
                        (exec_id,),
                    )
                    erow = await cur.fetchone()

            assert arow["status"] == "paused"
            assert erow["status"] == "skipped"
        finally:
            async with patched_get_db_connection() as conn:
                await _cleanup_users(conn, [admin_uid, target_uid], [admin_email, target_email])


async def test_phase1_concurrent_with_begin_execution_if_not_deleted_no_deadlock(
    patched_get_db_connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """5 consecutive rounds of Phase 1 vs begin_execution_if_not_deleted must never deadlock."""
    monkeypatch.setattr(
        phase1_mod,
        "publish_member_removal_changed",
        create_autospec(phase1_mod.publish_member_removal_changed),
    )

    for _round in range(5):
        suffix = uuid.uuid4().hex[:8]
        admin_uid = f"p1-auto-adm-{suffix}"
        target_uid = f"p1-auto-tgt-{suffix}"
        admin_email = f"p1-auto-adm-{suffix}@example.test"
        target_email = f"p1-auto-tgt-{suffix}@example.test"
        auto_id = str(uuid.uuid4())
        exec_id = str(uuid.uuid4())

        try:
            async with patched_get_db_connection() as conn:
                await _seed_user_and_role(conn, admin_uid, admin_email, "admin")
                await _seed_user_and_role(conn, target_uid, target_email, "internal")
                async with conn.cursor() as cur:
                    await cur.execute(
                        """
                        INSERT INTO automations (
                            automation_id, user_id, name, trigger_type,
                            cron_expression, timezone, instruction, status, scope
                        )
                        VALUES (
                            %s::uuid, %s, 'Concurrent Task', 'cron',
                            '0 9 * * *', 'UTC', 'Check market', 'executing', 'personal'
                        )
                        """,
                        (auto_id, target_uid),
                    )
                    await cur.execute(
                        """
                        INSERT INTO automation_executions (
                            automation_execution_id, automation_id, status, scheduled_at
                        )
                        VALUES (%s::uuid, %s::uuid, 'pending', NOW())
                        """,
                        (exec_id, auto_id),
                    )

            barrier = asyncio.Barrier(2)

            async def _remove():
                await barrier.wait()
                return await phase1_mod.execute_member_removal_phase1(
                    actor_user_id=admin_uid,
                    target_user_id=target_uid,
                    keep_data=False,
                )

            async def _begin_exec():
                await barrier.wait()
                return await exec_db.begin_execution_if_not_deleted(
                    exec_id,
                    started_at=datetime.now(timezone.utc),
                )

            removal_row, begin_result = await asyncio.gather(_remove(), _begin_exec())
            assert removal_row["phase"] == "trashed"

            async with patched_get_db_connection() as conn:
                async with conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute(
                        "SELECT status, next_run_at FROM automations WHERE automation_id = %s::uuid",
                        (auto_id,),
                    )
                    arow = await cur.fetchone()
                    await cur.execute(
                        "SELECT status FROM automation_executions WHERE automation_execution_id = %s::uuid",
                        (exec_id,),
                    )
                    erow = await cur.fetchone()

            assert arow["status"] == "paused"
            assert arow["next_run_at"] is None
            if begin_result is None:
                assert erow["status"] == "skipped"
            else:
                assert erow["status"] == "running"
        finally:
            async with patched_get_db_connection() as conn:
                await _cleanup_users(conn, [admin_uid, target_uid], [admin_email, target_email])


async def test_phase1_concurrent_with_managed_unit_handoff_begin_execution_no_deadlock(
    patched_get_db_connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """5 consecutive rounds of Phase 1 vs managed-unit begin_execution_if_not_deleted
    (taking the handoff-rejection branch that updates both automation_executions and
    automations) must never deadlock, and post-commit execution must never enter running."""
    monkeypatch.setattr(
        phase1_mod,
        "publish_member_removal_changed",
        create_autospec(phase1_mod.publish_member_removal_changed),
    )

    for _round in range(5):
        suffix = uuid.uuid4().hex[:8]
        admin_uid = f"p1-mgd-adm-{suffix}"
        target_uid = f"p1-mgd-tgt-{suffix}"
        admin_email = f"p1-mgd-adm-{suffix}@example.test"
        target_email = f"p1-mgd-tgt-{suffix}@example.test"
        ws_id = str(uuid.uuid4())
        unit_id = str(uuid.uuid4())
        auto_id = str(uuid.uuid4())
        exec_id = str(uuid.uuid4())
        # Second managed automation whose lead IS still target_uid to verify post-commit refusal
        ws_post_id = str(uuid.uuid4())
        unit_post_id = str(uuid.uuid4())
        auto_post_id = str(uuid.uuid4())
        exec_post_id = str(uuid.uuid4())
        exec_post_fresh_id = str(uuid.uuid4())

        try:
            async with patched_get_db_connection() as conn:
                await _seed_user_and_role(conn, admin_uid, admin_email, "admin")
                await _seed_user_and_role(conn, target_uid, target_email, "internal")
                async with conn.cursor() as cur:
                    await cur.execute(
                        """
                        INSERT INTO workspaces (workspace_id, user_id, name, status)
                        VALUES (%s::uuid, %s, 'Managed Handoff WS', 'running'),
                               (%s::uuid, %s, 'Managed Post WS', 'running')
                        """,
                        (ws_id, target_uid, ws_post_id, target_uid),
                    )
                    await cur.execute(
                        """
                        INSERT INTO dalton_coverage_units (
                            unit_id, kind, owner_user_id, created_by_user_id,
                            lead_analyst_user_id, slug, display_name, workspace_id,
                            ticker, ticker_key, status
                        )
                        VALUES (
                            %s::uuid, 'sector', %s, %s,
                            %s, %s, 'Handoff Sector', %s::uuid,
                            NULL, NULL, 'active'
                        ), (
                            %s::uuid, 'sector', %s, %s,
                            %s, %s, 'Owned Sector', %s::uuid,
                            NULL, NULL, 'active'
                        )
                        """,
                        (
                            unit_id,
                            target_uid,
                            target_uid,
                            admin_uid,  # lead mismatch -> triggers handoff branch + restored UPDATE automations
                            f"p1-handoff-{suffix}",
                            ws_id,
                            unit_post_id,
                            target_uid,
                            target_uid,
                            target_uid,
                            f"p1-owned-{suffix}",
                            ws_post_id,
                        ),
                    )
                    await cur.execute(
                        """
                        INSERT INTO automations (
                            automation_id, user_id, name, trigger_type,
                            cron_expression, timezone, instruction, workspace_id,
                            status, scope, metadata
                        )
                        VALUES (
                            %s::uuid, %s, 'Managed Handoff Task', 'cron',
                            '0 9 * * *', 'UTC', 'Check sector', %s::uuid,
                            'executing', 'personal', %s::jsonb
                        ), (
                            %s::uuid, %s, 'Managed Owned Task', 'cron',
                            '0 10 * * *', 'UTC', 'Check owned sector', %s::uuid,
                            'active', 'personal', %s::jsonb
                        )
                        """,
                        (
                            auto_id,
                            target_uid,
                            ws_id,
                            json.dumps({"dalton_kind": "sector_watch", "unit_id": unit_id}),
                            auto_post_id,
                            target_uid,
                            ws_post_id,
                            json.dumps({"dalton_kind": "sector_watch", "unit_id": unit_post_id}),
                        ),
                    )
                    await cur.execute(
                        """
                        INSERT INTO automation_executions (
                            automation_execution_id, automation_id, status, scheduled_at
                        )
                        VALUES (%s::uuid, %s::uuid, 'pending', NOW()),
                               (%s::uuid, %s::uuid, 'pending', NOW())
                        """,
                        (exec_id, auto_id, exec_post_id, auto_post_id),
                    )

            barrier = asyncio.Barrier(2)

            async def _remove():
                await barrier.wait()
                return await phase1_mod.execute_member_removal_phase1(
                    actor_user_id=admin_uid,
                    target_user_id=target_uid,
                    keep_data=False,
                )

            async def _begin_managed():
                await barrier.wait()
                return await exec_db.begin_execution_if_not_deleted(
                    exec_id,
                    started_at=datetime.now(timezone.utc),
                )

            removal_row, begin_result = await asyncio.gather(_remove(), _begin_managed())
            assert removal_row["phase"] == "trashed"
            assert begin_result is None

            # After Phase 1 commits, calling begin_execution_if_not_deleted on the
            # existing execution or even a newly inserted pending execution of the
            # paused managed automation must NEVER transition to running.
            post_existing = await exec_db.begin_execution_if_not_deleted(
                exec_post_id,
                started_at=datetime.now(timezone.utc),
            )
            assert post_existing is None

            async with patched_get_db_connection() as conn:
                async with conn.cursor() as cur:
                    await cur.execute(
                        """
                        INSERT INTO automation_executions (
                            automation_execution_id, automation_id, status, scheduled_at
                        )
                        VALUES (%s::uuid, %s::uuid, 'pending', NOW())
                        """,
                        (exec_post_fresh_id, auto_post_id),
                    )
            post_fresh = await exec_db.begin_execution_if_not_deleted(
                exec_post_fresh_id,
                started_at=datetime.now(timezone.utc),
            )
            assert post_fresh is None

            async with patched_get_db_connection() as conn:
                async with conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute(
                        "SELECT status, next_run_at FROM automations WHERE automation_id = ANY(%s::uuid[])",
                        ([auto_id, auto_post_id],),
                    )
                    arows = await cur.fetchall()
                    await cur.execute(
                        "SELECT automation_execution_id::text AS eid, status FROM automation_executions WHERE automation_execution_id = ANY(%s::uuid[])",
                        ([exec_id, exec_post_id, exec_post_fresh_id],),
                    )
                    erows = {r["eid"]: r["status"] for r in await cur.fetchall()}

            assert all(r["status"] == "paused" and r["next_run_at"] is None for r in arows)
            assert erows[exec_id] == "skipped"
            assert erows[exec_post_id] == "skipped"
            assert erows[exec_post_fresh_id] == "skipped"
        finally:
            async with patched_get_db_connection() as conn:
                await _cleanup_users(conn, [admin_uid, target_uid], [admin_email, target_email])


async def test_phase1_revokes_shared_computer_data_token_without_harming_other_member_and_rolls_back(
    patched_get_db_connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    suffix = uuid.uuid4().hex[:8]
    admin_uid = f"p1-dt-adm-{suffix}"
    target_uid = f"p1-dt-tgt-{suffix}"
    other_uid = f"p1-dt-oth-{suffix}"
    holder_uid = f"shared-{uuid.uuid4()}"
    holder_b_only = f"shared-{uuid.uuid4()}"
    admin_email = f"p1-dt-adm-{suffix}@example.test"
    target_email = f"p1-dt-tgt-{suffix}@example.test"
    other_email = f"p1-dt-oth-{suffix}@example.test"
    shared_cid = str(uuid.uuid4())
    shared_cid_b_only = str(uuid.uuid4())
    own_cid = str(uuid.uuid4())
    ws_b_only = str(uuid.uuid4())

    monkeypatch.setattr(
        phase1_mod,
        "publish_member_removal_changed",
        create_autospec(phase1_mod.publish_member_removal_changed),
    )

    try:
        async with patched_get_db_connection() as conn:
            await _seed_user_and_role(conn, admin_uid, admin_email, "admin")
            await _seed_user_and_role(conn, target_uid, target_email, "internal")
            await _seed_user_and_role(conn, other_uid, other_email, "internal")
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    INSERT INTO users (user_id, auth_provider)
                    VALUES (%s, 'shared_workspace'), (%s, 'shared_workspace')
                    """,
                    (holder_uid, holder_b_only),
                )
                await cur.execute(
                    """
                    INSERT INTO computers (computer_id, user_id, status, provider_ref)
                    VALUES (%s::uuid, %s, 'running', 'sb-shared'),
                           (%s::uuid, %s, 'running', 'sb-b-only'),
                           (%s::uuid, %s, 'running', 'sb-own')
                    """,
                    (shared_cid, holder_uid, shared_cid_b_only, holder_b_only, own_cid, target_uid),
                )
                await cur.execute(
                    """
                    INSERT INTO workspaces (workspace_id, user_id, name, status, computer_id)
                    VALUES (%s::uuid, %s, 'B Only Desk', 'running', %s::uuid)
                    """,
                    (ws_b_only, holder_b_only, shared_cid_b_only),
                )
                await cur.execute(
                    """
                    INSERT INTO shared_workspaces (workspace_id, holder_id, org_id, created_by)
                    VALUES (%s::uuid, %s, 'org', %s)
                    """,
                    (ws_b_only, holder_b_only, other_uid),
                )
                # target_uid is a member of ws_b_only, but NEVER minted a data token on shared_cid_b_only!
                await cur.execute(
                    """
                    INSERT INTO shared_workspace_members (workspace_id, user_id, role, added_by)
                    VALUES (%s::uuid, %s, 'member', %s), (%s::uuid, %s, 'manager', %s)
                    """,
                    (ws_b_only, target_uid, other_uid, ws_b_only, other_uid, other_uid),
                )

        # shared_cid: target mints first, then other_uid replaces and holds 'sb-shared'
        exp1 = datetime.now(timezone.utc) + timedelta(hours=1)
        exp2 = datetime.now(timezone.utc) + timedelta(hours=1, minutes=5)
        s1 = await data_tokens_db.save(shared_cid, target_uid, "sb-shared", exp1, 0)
        assert s1.serving and s1.generation == 1
        s2 = await data_tokens_db.save(shared_cid, other_uid, "sb-shared", exp2, 1)
        assert s2.serving and s2.generation == 2
        assert await data_tokens_db.mark_held(shared_cid, 2, "sb-shared")

        # shared_cid_b_only: ONLY other_uid ever minted
        sb = await data_tokens_db.save(shared_cid_b_only, other_uid, "sb-b-only", exp2, 0)
        assert sb.serving and sb.generation == 1
        assert await data_tokens_db.mark_held(shared_cid_b_only, 1, "sb-b-only")

        # own_cid: target's own computer
        s_own = await data_tokens_db.save(own_cid, target_uid, "sb-own", exp1, 0)
        assert s_own.serving and s_own.generation == 1

        # 1. Verify full rollback when role audit fails at the end of Phase 1
        failing_audit = create_autospec(
            roles_mod.record_role_audit,
            side_effect=RuntimeError("simulated audit failure"),
        )
        with monkeypatch.context() as mp:
            mp.setattr(phase1_mod, "record_role_audit", failing_audit)
            with pytest.raises(RuntimeError, match="simulated audit failure"):
                await phase1_mod.execute_member_removal_phase1(
                    actor_user_id=admin_uid,
                    target_user_id=target_uid,
                    keep_data=False,
                )

        async with patched_get_db_connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT tier FROM dalton_user_roles WHERE user_id = %s",
                    (target_uid,),
                )
                assert await cur.fetchone() is not None
                await cur.execute(
                    "SELECT revoke_until FROM computer_data_tokens WHERE computer_id = %s::uuid",
                    (shared_cid,),
                )
                assert (await cur.fetchone())["revoke_until"] is None
                await cur.execute(
                    "SELECT 1 FROM dalton_member_removals WHERE target_user_id = %s",
                    (target_uid,),
                )
                assert await cur.fetchone() is None

        # 2. Succeed cleanly:
        #    - shared_cid: ONLY target_uid in revoke_users; other_uid's live token fields stay intact!
        #    - shared_cid_b_only: completely untouched!
        row = await phase1_mod.execute_member_removal_phase1(
            actor_user_id=admin_uid,
            target_user_id=target_uid,
            keep_data=False,
        )
        assert row["phase"] == "trashed"

        async with patched_get_db_connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT user_id, expires_at, held_by, tokens_until,
                           revoke_until, revoke_users, revoke_attempted_at, generation
                    FROM computer_data_tokens
                    WHERE computer_id = %s::uuid
                    """,
                    (shared_cid,),
                )
                shared_row = await cur.fetchone()
                await cur.execute(
                    """
                    SELECT user_id, expires_at, held_by, tokens_until,
                           revoke_until, revoke_users, generation
                    FROM computer_data_tokens
                    WHERE computer_id = %s::uuid
                    """,
                    (shared_cid_b_only,),
                )
                b_only_row = await cur.fetchone()
                await cur.execute(
                    """
                    SELECT user_id, expires_at, held_by, revoke_until, revoke_users
                    FROM computer_data_tokens
                    WHERE computer_id = %s::uuid
                    """,
                    (own_cid,),
                )
                own_row = await cur.fetchone()

        assert shared_row["user_id"] == other_uid
        assert shared_row["expires_at"] is not None
        assert shared_row["held_by"] == "sb-shared"
        assert shared_row["tokens_until"] is not None
        assert shared_row["revoke_until"] is not None
        assert shared_row["revoke_users"] == [target_uid]
        assert other_uid not in shared_row["revoke_users"]
        assert shared_row["revoke_attempted_at"] is None

        assert b_only_row["user_id"] == other_uid
        assert b_only_row["expires_at"] is not None
        assert b_only_row["held_by"] == "sb-b-only"
        assert b_only_row["revoke_until"] is None
        assert b_only_row["revoke_users"] is None
        assert b_only_row["generation"] == 1

        assert own_row["expires_at"] is None
        assert own_row["held_by"] is None
        assert own_row["revoke_until"] is not None
        assert target_uid in (own_row["revoke_users"] or [])

        # Confirming target_uid's revocation settles A without disturbing B's held token
        # Even if C -> B handovers occur BEFORE background claim_revocations runs!
        member_c = f"p1-dt-c-{suffix}"
        email_c = f"p1-dt-c-{suffix}@example.test"
        async with patched_get_db_connection() as conn:
            await _seed_user_and_role(conn, member_c, email_c, "internal")

        exp3 = datetime.now(timezone.utc) + timedelta(hours=1, minutes=10)
        exp4 = datetime.now(timezone.utc) + timedelta(hours=1, minutes=15)
        gen_after_a = int(shared_row["generation"])
        sc = await data_tokens_db.save(shared_cid, member_c, "sb-shared", exp3, gen_after_a)
        assert sc.serving and sc.generation == gen_after_a + 1
        sb2 = await data_tokens_db.save(shared_cid, other_uid, "sb-shared", exp4, sc.generation)
        assert sb2.serving and sb2.generation == gen_after_a + 2
        assert await data_tokens_db.mark_held(shared_cid, sb2.generation, "sb-shared")

        claimed = await data_tokens_db.claim_revocations(
            retry_after=timedelta(seconds=60), limit=50
        )
        claimed_shared = [r for r in claimed if r.computer_id == shared_cid]
        assert len(claimed_shared) == 1
        assert claimed_shared[0].users == (target_uid,)

        in_service = await data_tokens_db.revoked(claimed_shared[0], (target_uid,))
        assert in_service is False
        after_settle = await data_tokens_db.load(shared_cid)
        assert after_settle.user_id == other_uid
        assert after_settle.held_by == "sb-shared"
        assert after_settle.expires_at is not None

        # Verify B -> A handover, remove A (and settle A), then remove B still finds B's old token!
        shared_cid_ba = str(uuid.uuid4())
        holder_ba = f"shared-{uuid.uuid4()}"
        member_a2 = f"p1-dt-a2-{suffix}"
        email_a2 = f"p1-dt-a2-{suffix}@example.test"
        async with patched_get_db_connection() as conn:
            await _seed_user_and_role(conn, member_a2, email_a2, "internal")
            async with conn.cursor() as cur:
                await cur.execute(
                    "INSERT INTO users (user_id, auth_provider) VALUES (%s, 'shared_workspace')",
                    (holder_ba,),
                )
                await cur.execute(
                    "INSERT INTO computers (computer_id, user_id, status, provider_ref) VALUES (%s::uuid, %s, 'running', 'sb-ba')",
                    (shared_cid_ba, holder_ba),
                )
        s_ba1 = await data_tokens_db.save(shared_cid_ba, other_uid, "sb-ba", exp1, 0)
        assert s_ba1.serving and s_ba1.generation == 1
        s_ba2 = await data_tokens_db.save(shared_cid_ba, member_a2, "sb-ba", exp2, 1)
        assert s_ba2.serving and s_ba2.generation == 2

        await phase1_mod.execute_member_removal_phase1(
            actor_user_id=admin_uid,
            target_user_id=member_a2,
            keep_data=False,
        )
        claimed_a2 = [
            r
            for r in await data_tokens_db.claim_revocations(
                retry_after=timedelta(seconds=60), limit=50
            )
            if r.computer_id == shared_cid_ba
        ]
        assert len(claimed_a2) == 1 and claimed_a2[0].users == (member_a2,)
        await data_tokens_db.revoked(claimed_a2[0], (member_a2,))

        # B's prior mint history MUST still be discoverable and revocable when B is removed
        assert shared_cid_ba in await data_tokens_db.list_computers_for_member_revocation(other_uid)
        await phase1_mod.execute_member_removal_phase1(
            actor_user_id=admin_uid,
            target_user_id=other_uid,
            keep_data=False,
        )
        claimed_b = [
            r
            for r in await data_tokens_db.claim_revocations(
                retry_after=timedelta(seconds=60), limit=50
            )
            if r.computer_id == shared_cid_ba
        ]
        assert len(claimed_b) == 1 and claimed_b[0].users == (other_uid,)
    finally:
        async with patched_get_db_connection() as conn:
            extra_uids = [u for u in (locals().get("member_c"), locals().get("member_a2"), locals().get("holder_ba")) if u]
            extra_emails = [e for e in (locals().get("email_c"), locals().get("email_a2")) if e]
            await _cleanup_users(
                conn,
                [admin_uid, target_uid, other_uid, holder_uid, holder_b_only, *extra_uids],
                [admin_email, target_email, other_email, *extra_emails],
            )


async def test_phase1_serializes_with_roster_import_without_writing_back_role(
    patched_get_db_connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    suffix = uuid.uuid4().hex[:8]
    admin_uid = f"p1-imp-adm-{suffix}"
    target_uid = f"p1-imp-tgt-{suffix}"
    admin_email = f"p1-imp-adm-{suffix}@example.test"
    target_email = f"p1-imp-tgt-{suffix}@example.test"

    monkeypatch.setattr(
        phase1_mod,
        "publish_member_removal_changed",
        create_autospec(phase1_mod.publish_member_removal_changed),
    )

    try:
        async with patched_get_db_connection() as conn:
            await _seed_user_and_role(conn, admin_uid, admin_email, "admin")
            await _seed_user_and_role(
                conn, target_uid, target_email, "external", granted_by="member_seed"
            )
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    INSERT INTO dalton_roster_import_state (singleton_id, roles_sealed, holder_sealed)
                    VALUES (1, FALSE, TRUE)
                    ON CONFLICT (singleton_id) DO UPDATE
                    SET roles_sealed = FALSE, holder_sealed = TRUE
                    """
                )

        barrier = asyncio.Barrier(2)

        async def _remove():
            await barrier.wait()
            return await phase1_mod.execute_member_removal_phase1(
                actor_user_id=admin_uid,
                target_user_id=target_uid,
                keep_data=True,
            )

        async def _import():
            await barrier.wait()
            return await bootstrap_mod.import_env_roster_to_db(seal=False)

        removal_row, _import_res = await asyncio.gather(_remove(), _import())
        assert removal_row["phase"] == "sealed"

        # Regardless of serialization order, target_uid must NOT have a role after both finish
        async with patched_get_db_connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT tier FROM dalton_user_roles WHERE user_id = %s",
                    (target_uid,),
                )
                assert await cur.fetchone() is None
    finally:
        async with patched_get_db_connection() as conn:
            await _cleanup_users(conn, [admin_uid, target_uid], [admin_email, target_email])


async def test_phase1_transfer_refused_while_home_handback_owed(
    patched_get_db_connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep-data for an internal member waits until Home's stand-in files are handed back."""
    suffix = uuid.uuid4().hex[:8]
    admin_uid = f"p1-hb-adm-{suffix}"
    target_uid = f"p1-hb-tgt-{suffix}"
    admin_email = f"p1-hb-adm-{suffix}@example.test"
    target_email = f"p1-hb-tgt-{suffix}@example.test"

    monkeypatch.setattr(
        phase1_mod,
        "publish_member_removal_changed",
        create_autospec(phase1_mod.publish_member_removal_changed),
    )

    try:
        async with patched_get_db_connection() as conn:
            await _seed_user_and_role(conn, admin_uid, admin_email, "admin")
            await _seed_user_and_role(conn, target_uid, target_email, "internal")
            async with conn.cursor() as cur:
                await cur.execute(
                    "INSERT INTO home_away (user_id, last_away_at) VALUES (%s, NOW())",
                    (target_uid,),
                )

        with pytest.raises(phase1_mod.HomeHandbackPendingError):
            await phase1_mod.execute_member_removal_phase1(
                actor_user_id=admin_uid,
                target_user_id=target_uid,
                keep_data=True,
                expected_mode="transfer_to_admin",
            )
        async with patched_get_db_connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    "SELECT 1 FROM dalton_member_removals WHERE target_user_id = %s",
                    (target_uid,),
                )
                assert await cur.fetchone() is None
                await cur.execute(
                    "UPDATE home_away SET handed_back_through = last_away_at WHERE user_id = %s",
                    (target_uid,),
                )

        removal_row = await phase1_mod.execute_member_removal_phase1(
            actor_user_id=admin_uid,
            target_user_id=target_uid,
            keep_data=True,
            expected_mode="transfer_to_admin",
        )
        assert removal_row["mode"] == "transfer_to_admin"
        assert removal_row["phase"] == "transferring"
    finally:
        async with patched_get_db_connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "DELETE FROM home_away WHERE user_id = ANY(%s::text[])",
                    ([admin_uid, target_uid],),
                )
            await _cleanup_users(conn, [admin_uid, target_uid], [admin_email, target_email])


async def test_phase1_transfer_ignores_gave_up_notice_once_a_later_handback_finished(
    patched_get_db_connection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hand-back gave up (``failed`` notice on the stand-in's computer), then a later one
    finished with nothing new to report and kept that notice: only the first state refuses."""
    from psycopg.types.json import Jsonb

    from src.server.database.home_workspace import HOME_STAND_IN_KEY, get_home_stand_in_id

    suffix = uuid.uuid4().hex[:8]
    admin_uid = f"p1-gu-adm-{suffix}"
    target_uid = f"p1-gu-tgt-{suffix}"
    admin_email = f"p1-gu-adm-{suffix}@example.test"
    target_email = f"p1-gu-tgt-{suffix}@example.test"
    computer = str(uuid.uuid4())
    gave_up_at = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)

    monkeypatch.setattr(
        phase1_mod,
        "publish_member_removal_changed",
        create_autospec(phase1_mod.publish_member_removal_changed),
    )

    try:
        async with patched_get_db_connection() as conn:
            await _seed_user_and_role(conn, admin_uid, admin_email, "admin")
            await _seed_user_and_role(conn, target_uid, target_email, "internal")
            async with conn.cursor() as cur:
                await cur.execute(
                    "INSERT INTO computers (computer_id, user_id, name, kind, status, is_primary)"
                    " VALUES (%s::uuid, %s, 'Cloud', 'daytona', 'stopped', FALSE)",
                    (computer, target_uid),
                )
                await cur.execute(
                    "INSERT INTO workspaces (workspace_id, user_id, name, config, computer_id,"
                    " dir_name, status) VALUES (%s, %s, 'Home', %s::jsonb, %s::uuid,"
                    " '.home-stand-in', 'stopped')",
                    (
                        get_home_stand_in_id(target_uid),
                        target_uid,
                        Jsonb({HOME_STAND_IN_KEY: True}),
                        computer,
                    ),
                )
                # As ``fail_handback`` leaves it on giving up.
                await cur.execute(
                    "INSERT INTO home_away (user_id, last_away_at, handed_back_through,"
                    " last_handback) VALUES (%s, %s, %s, %s)",
                    (
                        target_uid,
                        gave_up_at - timedelta(hours=4),
                        gave_up_at - timedelta(hours=4),
                        Jsonb(
                            {
                                "handback_id": str(uuid.uuid4()),
                                "folder": None,
                                "files": 0,
                                "left_on_cloud": [],
                                "unreadable": [],
                                "failed": True,
                                "cloud_computer_id": computer,
                                "created_at": gave_up_at.isoformat(),
                            }
                        ),
                    ),
                )

        with pytest.raises(phase1_mod.HomeHandbackPendingError):
            await phase1_mod.execute_member_removal_phase1(
                actor_user_id=admin_uid,
                target_user_id=target_uid,
                keep_data=True,
                expected_mode="transfer_to_admin",
            )

        # The member used Home again and that hand-back finished; ``_record`` had
        # nothing new, so ``finish_handback`` kept the gave-up notice.
        async with patched_get_db_connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "UPDATE home_away SET last_away_at = %s, handed_back_through = %s"
                    " WHERE user_id = %s",
                    (
                        gave_up_at + timedelta(hours=1),
                        gave_up_at + timedelta(hours=2),
                        target_uid,
                    ),
                )

        removal_row = await phase1_mod.execute_member_removal_phase1(
            actor_user_id=admin_uid,
            target_user_id=target_uid,
            keep_data=True,
            expected_mode="transfer_to_admin",
        )
        assert removal_row["phase"] == "transferring"
    finally:
        async with patched_get_db_connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute("DELETE FROM home_away WHERE user_id = %s", (target_uid,))
                await cur.execute("DELETE FROM workspaces WHERE user_id = %s", (target_uid,))
                await cur.execute("DELETE FROM computers WHERE user_id = %s", (target_uid,))
            await _cleanup_users(conn, [admin_uid, target_uid], [admin_email, target_email])
