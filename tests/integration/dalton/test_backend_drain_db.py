"""Real PostgreSQL integration tests for Postgres-backed backend drain mode (d066)."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import create_autospec
from uuid import uuid4

import psycopg
import pytest

from src.server.database import automation as auto_db
from src.server.database import backend_drain as drain_db
from src.server.database import market_targets as mt_db
from src.server.database.wakeups import fire as wakeup_fire_db
from src.server.ops import drain as drain_cli
from src.server.services.automation_scheduler import AutomationScheduler

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def _reset_drain_state(test_db_uri: str) -> None:
    async with await psycopg.AsyncConnection.connect(test_db_uri, autocommit=True) as conn:
        await conn.execute("DELETE FROM dalton_backend_drain")


async def test_d066_drain_lifecycle_restarting_and_expired_cleanup(
    dalton_schema, test_db_uri: str
) -> None:
    await _reset_drain_state(test_db_uri)
    async with await psycopg.AsyncConnection.connect(test_db_uri, autocommit=True) as conn:
        t0 = datetime.now(timezone.utc)

        # Initially not draining
        assert await drain_db.is_backend_draining(conn=conn) is False

        # Start drain -> active
        started = await drain_db.start_drain(
            deadline_minutes=15,
            reason="integration test",
            initiator="pytest",
            drain_id="deploy-int-1",
            now=t0,
            conn=conn,
        )
        assert started["draining"] is True
        assert started["expired"] is False
        assert started["drain_id"] == "deploy-int-1"
        assert started["phase"] == "draining"
        assert await drain_db.is_backend_draining(now=t0 + timedelta(minutes=5), conn=conn) is True

        # Active non-expired phase='draining' row is NOT cleared by clear_expired_drain
        assert await drain_db.clear_expired_drain(now=t0 + timedelta(minutes=5), conn=conn) == 0
        assert await drain_db.is_backend_draining(now=t0 + timedelta(minutes=5), conn=conn) is True

        # Wrong drain_id must NOT clear another deploy's drain row
        mismatch = await drain_db.stop_drain(drain_id="wrong-id", conn=conn)
        assert mismatch["cleared"] is False
        assert await drain_db.is_backend_draining(now=t0 + timedelta(minutes=5), conn=conn) is True

        # Marking phase='restarting' allows startup cleanup to clear even before deadline
        marked = await drain_db.mark_drain_restarting(drain_id="deploy-int-1", conn=conn)
        assert marked["phase"] == "restarting"
        assert await drain_db.clear_expired_drain(now=t0 + timedelta(minutes=5), conn=conn) == 1
        assert await drain_db.is_backend_draining(now=t0 + timedelta(minutes=5), conn=conn) is False

        # Expired drain IS cleared by clear_expired_drain
        await drain_db.start_drain(
            deadline_minutes=15,
            reason="expiry test",
            initiator="pytest",
            drain_id="deploy-int-2",
            now=t0,
            conn=conn,
        )
        assert await drain_db.clear_expired_drain(now=t0 + timedelta(minutes=16), conn=conn) == 1
        assert await drain_db.is_backend_draining(now=t0 + timedelta(minutes=5), conn=conn) is False

        # Matching drain_id stops drain cleanly
        await drain_db.start_drain(
            deadline_minutes=15,
            reason="stop test",
            initiator="pytest",
            drain_id="deploy-int-3",
            now=t0,
            conn=conn,
        )
        stopped = await drain_db.stop_drain(drain_id="deploy-int-3", now=t0 + timedelta(seconds=10), conn=conn)
        assert stopped["cleared"] is True
        assert stopped["draining"] is False
        assert await drain_db.is_backend_draining(now=t0 + timedelta(seconds=10), conn=conn) is False


async def test_drain_start_and_claim_interleaving_is_race_free_on_real_postgres(
    dalton_schema, patched_get_db_connection, test_db_uri: str
) -> None:
    """Two independent connections interleaving ``drain start`` and ``claim_due_automations``:

    1. Conn A observes not-draining before the claim transaction.
    2. Conn B starts a transaction, acquires the exclusive drain advisory lock, writes
       ``draining = TRUE``, and pauses before COMMIT.
    3. Conn A enters ``claim_due_automations``; its shared advisory lock waits for Conn B.
    4. Conn B commits; Conn A resumes, sees ``draining = TRUE`` inside its own transaction,
       and returns ``[]`` (zero claims slip through).
    5. After ``stop_drain``, two concurrent ``claim_due_automations`` calls claim the due
       automation exactly once across both connections.
    """
    await _reset_drain_state(test_db_uri)
    user_id = f"drain-race-{uuid4().hex[:8]}"
    workspace_id = str(uuid4())
    automation_id = str(uuid4())
    now = datetime.now(timezone.utc)

    async with await psycopg.AsyncConnection.connect(test_db_uri, autocommit=True) as setup_conn:
        await setup_conn.execute(
            "INSERT INTO users (user_id, email, name) VALUES (%s, %s, %s)",
            (user_id, f"{user_id}@example.com", "Race Tester"),
        )
        await setup_conn.execute(
            "INSERT INTO workspaces (workspace_id, user_id, name, status) VALUES (%s, %s, %s, 'running')",
            (workspace_id, user_id, "Race WS"),
        )
        await setup_conn.execute(
            """
            INSERT INTO automations (
                automation_id, user_id, name, file_name, trigger_type, instruction,
                status, next_run_at, workspace_id
            )
            VALUES (%s, %s, 'Race Automation', 'race.json', 'once', 'run once', 'active', %s, %s)
            """,
            (automation_id, user_id, now - timedelta(minutes=1), workspace_id),
        )

    try:
        # Step 1: pre-check sees not draining
        assert await drain_db.is_backend_draining() is False

        # Step 2: Conn B starts exclusive-locked drain transaction and holds before COMMIT
        conn_b = await psycopg.AsyncConnection.connect(test_db_uri, autocommit=False)
        try:
            async with conn_b.cursor() as cur:
                await cur.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s))",
                    ("dalton_backend_drain:default",),
                )
                await cur.execute(
                    """
                    INSERT INTO dalton_backend_drain (
                        target, draining, drain_id, phase, started_at, deadline_at, initiator, reason, updated_at
                    )
                    VALUES ('default', TRUE, 'race-drain-1', 'draining', NOW(), NOW() + INTERVAL '15 minutes', 'pytest', 'race', NOW())
                    ON CONFLICT (target) DO UPDATE SET
                        draining = TRUE,
                        drain_id = EXCLUDED.drain_id,
                        phase = 'draining',
                        started_at = EXCLUDED.started_at,
                        deadline_at = EXCLUDED.deadline_at,
                        updated_at = NOW()
                    """
                )

            # Step 3: Launch claim_due_automations concurrently while Conn B holds the lock
            claim_task = asyncio.create_task(
                auto_db.claim_due_automations(now=datetime.now(timezone.utc), server_id="worker-a")
            )
            # Give claim_task a brief moment to enter DB and block on pg_advisory_xact_lock_shared
            await asyncio.sleep(0.15)
            assert not claim_task.done(), "claim_due_automations must wait on drain advisory lock"

            # Step 4: Conn B commits -> claim_task unblocks, sees draining=TRUE, returns []
            await conn_b.commit()
            claimed_while_draining = await claim_task
            assert claimed_while_draining == []
        finally:
            await conn_b.close()

        # Verify no execution row was created
        async with await psycopg.AsyncConnection.connect(test_db_uri, autocommit=True) as check_conn:
            async with check_conn.cursor() as cur:
                await cur.execute(
                    "SELECT count(*) FROM automation_executions WHERE automation_id = %s",
                    (automation_id,),
                )
                assert (await cur.fetchone())[0] == 0

        # Step 5: Stop drain -> two concurrent claimers claim the due automation exactly once
        await drain_db.stop_drain(drain_id="race-drain-1")
        r1, r2 = await asyncio.gather(
            auto_db.claim_due_automations(now=datetime.now(timezone.utc), server_id="worker-1"),
            auto_db.claim_due_automations(now=datetime.now(timezone.utc), server_id="worker-2"),
        )
        claimed_ids = [str(row["automation_id"]) for row in (r1 + r2)]
        assert claimed_ids.count(automation_id) == 1
    finally:
        async with await psycopg.AsyncConnection.connect(test_db_uri, autocommit=True) as cleanup_conn:
            await cleanup_conn.execute(
                "DELETE FROM automation_executions WHERE automation_id = %s", (automation_id,)
            )
            await cleanup_conn.execute(
                "DELETE FROM automations WHERE automation_id = %s", (automation_id,)
            )
            await cleanup_conn.execute("DELETE FROM users WHERE user_id = %s", (user_id,))
            await cleanup_conn.execute("DELETE FROM dalton_backend_drain")


async def test_price_and_wakeup_claimers_respect_drain_and_recover_once(
    dalton_schema, patched_get_db_connection, test_db_uri: str
) -> None:
    """Price automation, market target, and wakeup claimers skip under drain and fire once after."""
    await _reset_drain_state(test_db_uri)
    user_id = f"drain-pw-{uuid4().hex[:8]}"
    workspace_id = str(uuid4())
    thread_id = str(uuid4())
    price_auto_id = str(uuid4())
    target_id = str(uuid4())
    wakeup_id = str(uuid4())
    now = datetime.now(timezone.utc)

    async with await psycopg.AsyncConnection.connect(test_db_uri, autocommit=True) as conn:
        await conn.execute(
            "INSERT INTO users (user_id, email, name) VALUES (%s, %s, %s)",
            (user_id, f"{user_id}@example.com", "PW Tester"),
        )
        await conn.execute(
            "INSERT INTO workspaces (workspace_id, user_id, name, status) VALUES (%s, %s, %s, 'running')",
            (workspace_id, user_id, "PW WS"),
        )
        await conn.execute(
            """
            INSERT INTO conversation_threads (
                conversation_thread_id, workspace_id, user_id, current_status, thread_index, title
            )
            VALUES (%s, %s, %s, 'completed', 1, 'PW Thread')
            """,
            (thread_id, workspace_id, user_id),
        )
        await conn.execute(
            """
            INSERT INTO automations (
                automation_id, user_id, name, file_name, trigger_type, trigger_config,
                instruction, status, workspace_id
            )
            VALUES (%s, %s, 'NVDA Price Alert', 'nvda.json', 'price', '{}'::jsonb, 'check nvda', 'active', %s)
            """,
            (price_auto_id, user_id, workspace_id),
        )
        await conn.execute(
            """
            INSERT INTO market_targets (
                target_id, conversation_thread_id, workspace_id, user_id, symbol, market,
                kind, value, status, expires_at
            )
            VALUES (%s, %s, %s, %s, 'NVDA', 'stock', 'above', 150.0, 'armed', %s)
            """,
            (target_id, thread_id, workspace_id, user_id, now + timedelta(days=1)),
        )
        await conn.execute(
            """
            INSERT INTO wakeups (
                wakeup_id, conversation_thread_id, workspace_id, user_id, kind, status,
                reason, next_fire_at
            )
            VALUES (%s, %s, %s, %s, 'at', 'armed', 'follow up', %s)
            """,
            (wakeup_id, thread_id, workspace_id, user_id, now - timedelta(minutes=1)),
        )

    try:
        await drain_db.start_drain(deadline_minutes=10, reason="pw drain test", initiator="pytest")

        assert await auto_db.claim_price_firing(price_auto_id, server_id="w1") is None
        assert await mt_db.fire_targets([target_id], 155.0) == []
        assert await wakeup_fire_db.fire_due_slots(now=datetime.now(timezone.utc)) == []

        await drain_db.stop_drain()

        exec_id = await auto_db.claim_price_firing(price_auto_id, server_id="w1")
        assert exec_id is not None
        fired_targets = await mt_db.fire_targets([target_id], 155.0)
        assert [str(r["target_id"]) for r in fired_targets] == [target_id]
        # Second fire does not duplicate
        assert await mt_db.fire_targets([target_id], 156.0) == []

        fired_wakeups = await wakeup_fire_db.fire_due_slots(now=datetime.now(timezone.utc))
        assert any(str(r.get("wakeup_id")) == wakeup_id for r in fired_wakeups)
    finally:
        async with await psycopg.AsyncConnection.connect(test_db_uri, autocommit=True) as conn:
            await conn.execute("DELETE FROM wakeups WHERE wakeup_id = %s", (wakeup_id,))
            await conn.execute("DELETE FROM market_targets WHERE target_id = %s", (target_id,))
            await conn.execute(
                "DELETE FROM automation_executions WHERE automation_id = %s", (price_auto_id,)
            )
            await conn.execute("DELETE FROM automations WHERE automation_id = %s", (price_auto_id,))
            await conn.execute("DELETE FROM users WHERE user_id = %s", (user_id,))
            await conn.execute("DELETE FROM dalton_backend_drain")


async def test_scheduler_and_cli_with_real_postgres_workload(
    dalton_schema, patched_get_db_connection, test_db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _reset_drain_state(test_db_uri)
    user_id = f"drain-test-{uuid4().hex[:8]}"
    workspace_id = str(uuid4())
    thread_id = str(uuid4())
    response_id = str(uuid4())
    task_run_id = str(uuid4())
    automation_due_id = str(uuid4())
    automation_claimed_id = str(uuid4())
    automation_run_id = str(uuid4())
    automation_parked_id = str(uuid4())
    exec_claimed_id = str(uuid4())
    exec_run_id = str(uuid4())
    exec_parked_id = str(uuid4())
    now = datetime.now(timezone.utc)

    async with await psycopg.AsyncConnection.connect(test_db_uri, autocommit=True) as conn:
        await conn.execute(
            "INSERT INTO users (user_id, email, name) VALUES (%s, %s, %s)",
            (user_id, f"{user_id}@example.com", "Drain Tester"),
        )
        await conn.execute(
            "INSERT INTO workspaces (workspace_id, user_id, name, status) VALUES (%s, %s, %s, 'running')",
            (workspace_id, user_id, "Drain WS"),
        )
        await conn.execute(
            """
            INSERT INTO conversation_threads (
                conversation_thread_id, workspace_id, user_id, current_status, thread_index, title
            )
            VALUES (%s, %s, %s, 'in_progress', 1, 'Active Analysis')
            """,
            (thread_id, workspace_id, user_id),
        )
        await conn.execute(
            """
            INSERT INTO conversation_responses (
                conversation_response_id, conversation_thread_id, turn_index, status, created_at
            )
            VALUES (%s, %s, 1, 'in_progress', %s)
            """,
            (response_id, thread_id, now - timedelta(minutes=2)),
        )
        await conn.execute(
            """
            INSERT INTO subagent_tasks (thread_id, task_id, description, subagent_type)
            VALUES (%s, 't1', 'Gather filings', 'research')
            """,
            (thread_id,),
        )
        await conn.execute(
            """
            INSERT INTO subagent_runs (task_run_id, thread_id, task_id, parent_run_id, status, started_at)
            VALUES (%s, %s, 't1', %s, 'in_progress', %s)
            """,
            (task_run_id, thread_id, response_id, now - timedelta(minutes=1)),
        )
        await conn.execute(
            """
            INSERT INTO automations (
                automation_id, user_id, name, file_name, trigger_type, instruction,
                status, next_run_at, workspace_id
            )
            VALUES
                (%s, %s, 'Due Automation', 'due.json', 'once', 'run due', 'active', %s, %s),
                (%s, %s, 'Claimed Pending Automation', 'claimed.json', 'once', 'run claimed', 'active', NULL, %s),
                (%s, %s, 'Running Automation', 'run.json', 'once', 'run active', 'active', NULL, %s),
                (%s, %s, 'Parked Automation', 'parked.json', 'once', 'run parked', 'active', NULL, %s)
            """,
            (
                automation_due_id,
                user_id,
                now - timedelta(minutes=1),
                workspace_id,
                automation_claimed_id,
                user_id,
                workspace_id,
                automation_run_id,
                user_id,
                workspace_id,
                automation_parked_id,
                user_id,
                workspace_id,
            ),
        )
        await conn.execute(
            """
            INSERT INTO automation_executions (
                automation_execution_id, automation_id, status, scheduled_at, started_at
            )
            VALUES
                (%s, %s, 'pending', %s, NULL),
                (%s, %s, 'running', %s, %s),
                (%s, %s, 'waiting', %s, NULL)
            """,
            (
                exec_claimed_id,
                automation_claimed_id,
                now - timedelta(seconds=30),
                exec_run_id,
                automation_run_id,
                now - timedelta(minutes=3),
                now - timedelta(minutes=3),
                exec_parked_id,
                automation_parked_id,
                now - timedelta(minutes=5),
            ),
        )

    try:
        # CLI start
        code, out, err = await drain_cli.run_cli_async(
            [
                "start",
                "--deadline-minutes",
                "10",
                "--drain-id",
                "cli-int-1",
                "--reason",
                "real pg test",
                "--dsn",
                test_db_uri,
            ]
        )
        assert code == 0, err
        assert json.loads(out)["draining"] is True

        # CLI status reflects 4-way automation counts + live items (including claimed pending!)
        code, out, err = await drain_cli.run_cli_async(["status", "--dsn", test_db_uri])
        assert code == 0, err
        status = json.loads(out)
        assert status["draining"] is True
        assert status["in_progress_conversations"] >= 1
        assert status["in_progress_subagents"] >= 1
        assert status["due_automations"] >= 1
        assert status["parked_automations"] >= 1
        assert status["claimed_pending_automations"] >= 1
        assert status["running_automations"] >= 1
        assert status["active_automations"] >= 2
        assert status["idle"] is False
        titles = {item["title"] for item in status["in_progress_items"]}
        assert {
            "Active Analysis",
            "Gather filings",
            "Claimed Pending Automation",
            "Running Automation",
        }.issubset(titles)
        assert "Parked Automation" not in titles

        # While draining, AutomationScheduler._poll_once does NOT claim automation_due_id
        scheduler = AutomationScheduler()
        dispatched: list[str] = []
        dispatch_mock = create_autospec(
            scheduler.dispatch,
            side_effect=lambda automation, execution_id, *, name, claim_token=None: dispatched.append(
                str(automation["automation_id"])
            ),
        )
        monkeypatch.setattr(scheduler, "dispatch", dispatch_mock)
        await scheduler._poll_once()
        if scheduler._sweep_task is not None:
            await scheduler._sweep_task
            scheduler._sweep_task = None
        assert automation_due_id not in dispatched

        # Stop drain via CLI -> scheduler now claims automation_due_id exactly once
        code, out, err = await drain_cli.run_cli_async(
            ["stop", "--drain-id", "cli-int-1", "--dsn", test_db_uri]
        )
        assert code == 0, err
        assert json.loads(out)["draining"] is False

        await scheduler._poll_once()
        if scheduler._sweep_task is not None:
            await scheduler._sweep_task
            scheduler._sweep_task = None
        assert dispatched.count(automation_due_id) == 1

        # Second poll does not duplicate it
        await scheduler._poll_once()
        if scheduler._sweep_task is not None:
            await scheduler._sweep_task
            scheduler._sweep_task = None
        assert dispatched.count(automation_due_id) == 1
    finally:
        async with await psycopg.AsyncConnection.connect(test_db_uri, autocommit=True) as conn:
            await conn.execute(
                "DELETE FROM automation_executions WHERE automation_id IN (%s, %s, %s, %s)",
                (automation_due_id, automation_claimed_id, automation_run_id, automation_parked_id),
            )
            await conn.execute(
                "DELETE FROM automations WHERE automation_id IN (%s, %s, %s, %s)",
                (automation_due_id, automation_claimed_id, automation_run_id, automation_parked_id),
            )
            await conn.execute("DELETE FROM users WHERE user_id = %s", (user_id,))
            await conn.execute("DELETE FROM dalton_backend_drain")
