"""Real PostgreSQL integration tests for Postgres-backed backend drain mode (d066)."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import create_autospec
from uuid import uuid4

import psycopg
import pytest

from src.dalton.autonomy import price_trigger as dalton_pt
from src.server.database import automation as auto_db
from src.server.database import backend_drain as drain_db
from src.packs.finance.database import market_targets as mt_db
from src.server.database.runs import outbox as outbox_db
from src.server.database.wakeups import arm as wakeups_arm
from src.server.database.wakeups import fire as wakeup_fire_db
from src.server.ops import drain as drain_cli
from src.server.services.automation_scheduler import AutomationScheduler

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def _reset_drain_state(test_db_uri: str) -> None:
    async with await psycopg.AsyncConnection.connect(test_db_uri, autocommit=True) as conn:
        await conn.execute("DELETE FROM dalton_backend_drain")


async def test_d066_drain_lifecycle_lease_grace_heartbeat_and_slot_scoped_cleanup(
    dalton_schema, test_db_uri: str
) -> None:
    await _reset_drain_state(test_db_uri)
    async with await psycopg.AsyncConnection.connect(test_db_uri, autocommit=True) as conn:
        t0 = datetime.now(timezone.utc)

        assert await drain_db.is_backend_draining(conn=conn) is False

        # Start drain with 15m wait deadline + 30m lease grace + 120s heartbeat TTL
        started = await drain_db.start_drain(
            deadline_minutes=15,
            lease_grace_minutes=30,
            heartbeat_ttl_seconds=120,
            reason="integration test",
            initiator="pytest",
            drain_id="deploy-int-1",
            now=t0,
            conn=conn,
        )
        assert started["draining"] is True
        assert started["expired"] is False
        assert started["lease_expired"] is False
        assert started["drain_id"] == "deploy-int-1"
        assert started["phase"] == "draining"
        assert await drain_db.is_backend_draining(now=t0 + timedelta(seconds=60), conn=conn) is True

        # Active non-stale phase='draining' row is NOT cleared by clear_expired_drain
        assert await drain_db.clear_expired_drain(now=t0 + timedelta(seconds=60), conn=conn) == 0

        # Orphaned phase='draining' row whose heartbeat exceeds TTL IS treated as stale and cleared
        assert await drain_db.is_backend_draining(now=t0 + timedelta(seconds=130), conn=conn) is False
        assert await drain_db.clear_expired_drain(now=t0 + timedelta(seconds=130), conn=conn) == 1

        # Wait deadline vs lease grace separation across restart handoff:
        await drain_db.start_drain(
            deadline_minutes=15,
            lease_grace_minutes=30,
            reason="handoff test",
            initiator="pytest",
            drain_id="deploy-int-2",
            now=t0,
            conn=conn,
        )
        await drain_db.mark_drain_restarting(drain_id="deploy-int-2", conn=conn)
        # At t0 + 20m (past 15m wait deadline, inside 45m lease cap): still draining for old workers!
        state_mid = await drain_db.get_drain_state(now=t0 + timedelta(minutes=20), conn=conn)
        assert state_mid["expired"] is True
        assert state_mid["lease_expired"] is False
        assert state_mid["draining"] is True
        assert await drain_db.is_backend_draining(now=t0 + timedelta(minutes=20), conn=conn) is True

        # Wrong drain_id must NOT stop it
        mismatch = await drain_db.stop_drain(drain_id="wrong-id", conn=conn)
        assert mismatch["cleared"] is False

        # Blue/green isolation & restarting preservation:
        # Startup clear_expired_drain() must NOT clear non-expired 'restarting' rows on any slot,
        # and green must NOT clear default or blue even when lease has expired.
        await drain_db.start_drain(
            deadline_minutes=15,
            target="blue",
            drain_id="deploy-blue-1",
            now=t0,
            conn=conn,
        )
        await drain_db.mark_drain_restarting(target="blue", drain_id="deploy-blue-1", conn=conn)
        assert await drain_db.clear_expired_drain(target="default", now=t0 + timedelta(minutes=20), conn=conn) == 0
        assert await drain_db.clear_expired_drain(target="blue", now=t0 + timedelta(minutes=20), conn=conn) == 0
        assert await drain_db.is_backend_draining(target="default", now=t0 + timedelta(minutes=20), conn=conn) is True
        assert await drain_db.is_backend_draining(target="blue", now=t0 + timedelta(minutes=20), conn=conn) is True

        # Normal exit is stopped explicitly by deploy script with matching target + drain_id
        stopped_default = await drain_db.stop_drain(target="default", drain_id="deploy-int-2", conn=conn)
        assert stopped_default["cleared"] is True
        assert await drain_db.is_backend_draining(target="default", now=t0 + timedelta(minutes=20), conn=conn) is False
        assert await drain_db.is_backend_draining(target="blue", now=t0 + timedelta(minutes=20), conn=conn) is True

        # Lease expiry cleanup is strictly scoped to own slot (green cannot clear expired blue)
        assert await drain_db.clear_expired_drain(target="green", now=t0 + timedelta(minutes=50), conn=conn) == 0
        assert await drain_db.clear_expired_drain(target="blue", now=t0 + timedelta(minutes=50), conn=conn) == 1
        assert await drain_db.is_backend_draining(target="blue", now=t0 + timedelta(minutes=20), conn=conn) is False


async def test_drain_start_and_claim_interleaving_is_race_free_on_real_postgres(
    dalton_schema, patched_get_db_connection, test_db_uri: str
) -> None:
    """Two independent connections interleaving ``drain start`` and ``claim_due_automations``."""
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
        assert await drain_db.is_backend_draining() is False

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
                        target, draining, drain_id, phase, started_at, deadline_at,
                        lease_expires_at, initiator, reason, updated_at
                    )
                    VALUES (
                        'default', TRUE, 'race-drain-1', 'draining', NOW(),
                        NOW() + INTERVAL '15 minutes', NOW() + INTERVAL '45 minutes',
                        'pytest', 'race', NOW()
                    )
                    ON CONFLICT (target) DO UPDATE SET
                        draining = TRUE,
                        drain_id = EXCLUDED.drain_id,
                        phase = 'draining',
                        started_at = EXCLUDED.started_at,
                        deadline_at = EXCLUDED.deadline_at,
                        lease_expires_at = EXCLUDED.lease_expires_at,
                        updated_at = NOW()
                    """
                )

            claim_task = asyncio.create_task(
                auto_db.claim_due_automations(now=datetime.now(timezone.utc), server_id="worker-a")
            )
            await asyncio.sleep(0.15)
            assert not claim_task.done(), "claim_due_automations must wait on drain advisory lock"

            await conn_b.commit()
            assert await claim_task == []
        finally:
            await conn_b.close()

        async with await psycopg.AsyncConnection.connect(test_db_uri, autocommit=True) as check_conn:
            async with check_conn.cursor() as cur:
                await cur.execute(
                    "SELECT count(*) FROM automation_executions WHERE automation_id = %s",
                    (automation_id,),
                )
                assert (await cur.fetchone())[0] == 0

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
    """Real PG test covering Dalton price-move zero-write gating, regular price
    skip-then-claim gating, market_watch_targets + wakeups durable outbox capture,
    and outbox drain gating."""
    await _reset_drain_state(test_db_uri)
    user_id = f"drain-pw-{uuid4().hex[:8]}"
    workspace_id = str(uuid4())
    thread_id = str(uuid4())
    price_auto_id = str(uuid4())
    dalton_move_auto_id = str(uuid4())
    now = datetime.now(timezone.utc)
    today_iso = now.date().isoformat()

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
            VALUES
                (%s, %s, 'NVDA Price Alert', 'nvda.json', 'price', '{}'::jsonb, 'check nvda', 'active', %s),
                (%s, %s, 'NVDA Drop 4%%', 'nvda-move.json', 'price', '{}'::jsonb, 'check move', 'active', %s)
            """,
            (price_auto_id, user_id, workspace_id, dalton_move_auto_id, user_id, workspace_id),
        )

    # Create real market_watch_targets row and real wakeups rows using repo helpers
    target = await mt_db.arm_target(
        thread_id=thread_id,
        user_id=user_id,
        symbol="NVDA",
        market="stock",
        kind="above",
        value=150.0,
        pct_from=None,
        armed_price=140.0,
        expires_at=now + timedelta(days=1),
        warn_at=now + timedelta(hours=12),
        max_armed=10,
    )
    assert target is not None
    target_id = str(target["target_id"])

    armed_wakeups = await wakeups_arm.arm_wakeups(
        thread_id,
        user_id,
        [
            wakeups_arm.WakeupSpec(
                kind="at",
                label="due timer wakeup",
                timezone="UTC",
                schedule=(now - timedelta(minutes=1),),
            ),
            wakeups_arm.WakeupSpec(
                kind="price",
                label="nvda price wakeup",
                symbol="NVDA",
                market="stock",
                price_kind="above",
                price_value=150.0,
                armed_price=140.0,
                warn_at=now + timedelta(hours=12),
                expires_at=now + timedelta(days=1),
            ),
        ],
    )
    at_wakeup_id = str(armed_wakeups[0]["wakeup_id"])
    price_wakeup_id = str(armed_wakeups[1]["wakeup_id"])

    try:
        await drain_db.start_drain(deadline_minutes=10, reason="pw drain test", initiator="pytest")

        # 1. Dalton price-move: ZERO writes while draining (does not burn daily slot!)
        assert await dalton_pt.claim_dalton_price_move_firing(
            automation_id=dalton_move_auto_id,
            user_id=user_id,
            symbol="NVDA",
            direction="down",
            trading_date_iso=today_iso,
            server_id="w1",
        ) == (None, False)
        async with await psycopg.AsyncConnection.connect(test_db_uri, autocommit=True) as check_conn:
            async with check_conn.cursor() as cur:
                await cur.execute(
                    "SELECT count(*) FROM dalton_price_move_firings WHERE user_id = %s",
                    (user_id,),
                )
                assert (await cur.fetchone())[0] == 0

        # 2. Regular price automation: direct claim refused while draining
        assert await auto_db.claim_price_firing(price_auto_id, server_id="w1") is None

        # 3. Timer wakeup slot stays due (not fired during drain)
        assert await wakeup_fire_db.fire_due_slots() == []

        # 4. Market target & price wakeup hits during drain durably enqueue into hook_outbox,
        #    while claim_outbox_jobs holds delivery until drain stops!
        fired_targets = await mt_db.fire_targets([target_id], 155.0)
        assert [str(r["target_id"]) for r in fired_targets] == [target_id]
        fired_pw = await wakeup_fire_db.fire_price_wakeups([price_wakeup_id], 155.0)
        assert [str(r["wakeup_id"]) for r in fired_pw] == [price_wakeup_id]

        # Outbox must NOT claim wakeup or market_target while draining!
        claimed_during_drain = await outbox_db.claim_outbox_jobs(limit=20)
        assert not any(
            j["hook_type"] in ("wakeup", "market_target")
            and str(j["conversation_thread_id"]) == thread_id
            for j in claimed_during_drain
        )

        # --- Stop drain: every deferred item recovers and fires EXACTLY ONCE ---
        await drain_db.stop_drain()

        # 1b. Dalton price-move fires once, second call dedups (already_triggered=True)
        move_exec_id, move_already = await dalton_pt.claim_dalton_price_move_firing(
            automation_id=dalton_move_auto_id,
            user_id=user_id,
            symbol="NVDA",
            direction="down",
            trading_date_iso=today_iso,
            server_id="w1",
        )
        assert move_exec_id is not None and move_already is False
        assert await dalton_pt.claim_dalton_price_move_firing(
            automation_id=dalton_move_auto_id,
            user_id=user_id,
            symbol="NVDA",
            direction="down",
            trading_date_iso=today_iso,
            server_id="w1",
        ) == (None, True)

        # 2b. Regular price automation claims naturally once after drain ends
        price_exec_id = await auto_db.claim_price_firing(price_auto_id, server_id="w1")
        assert price_exec_id is not None
        assert await auto_db.claim_price_firing(price_auto_id, server_id="w1") is None

        # 3b. Due timer wakeup fires once
        fired_slots = await wakeup_fire_db.fire_due_slots()
        assert any(str(r.get("wakeup_id")) == at_wakeup_id for r in fired_slots)

        # 4b. Outbox now claims the queued market_target + wakeup jobs, and while claimed they count as busy!
        claimed_after = await outbox_db.claim_outbox_jobs(limit=20)
        thread_jobs = [
            j for j in claimed_after if str(j["conversation_thread_id"]) == thread_id
        ]
        assert {"market_target", "wakeup"}.issubset({j["hook_type"] for j in thread_jobs})
        status_claimed = await drain_db.get_drain_status()
        assert status_claimed["in_progress_outbox_notifications"] >= 2
        assert status_claimed["idle"] is False
    finally:
        async with await psycopg.AsyncConnection.connect(test_db_uri, autocommit=True) as conn:
            await conn.execute("DELETE FROM hook_outbox WHERE conversation_thread_id = %s", (thread_id,))
            await conn.execute("DELETE FROM wakeups WHERE conversation_thread_id = %s", (thread_id,))
            await conn.execute("DELETE FROM market_watch_targets WHERE conversation_thread_id = %s", (thread_id,))
            await conn.execute("DELETE FROM dalton_price_move_firings WHERE user_id = %s", (user_id,))
            await conn.execute(
                "DELETE FROM automation_executions WHERE automation_id IN (%s, %s)",
                (price_auto_id, dalton_move_auto_id),
            )
            await conn.execute(
                "DELETE FROM automations WHERE automation_id IN (%s, %s)",
                (price_auto_id, dalton_move_auto_id),
            )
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
        code, out, err = await drain_cli.run_cli_async(
            [
                "start",
                "--deadline-minutes",
                "10",
                "--heartbeat-ttl-seconds",
                "120",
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

        code, out, err = await drain_cli.run_cli_async(
            ["status", "--heartbeat-drain-id", "cli-int-1", "--dsn", test_db_uri]
        )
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
