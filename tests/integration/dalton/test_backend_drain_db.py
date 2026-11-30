"""Real PostgreSQL integration tests for Postgres-backed backend drain mode (d066)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from uuid import uuid4

import psycopg
import pytest

from src.server.database import backend_drain as drain_db
from src.server.ops import drain as drain_cli
from src.server.services.automation_scheduler import AutomationScheduler

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def _reset_drain_state(test_db_uri: str) -> None:
    async with await psycopg.AsyncConnection.connect(test_db_uri, autocommit=True) as conn:
        await conn.execute("DELETE FROM dalton_backend_drain")


async def test_d066_drain_lifecycle_and_expired_cleanup(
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
            now=t0,
            conn=conn,
        )
        assert started["draining"] is True
        assert started["expired"] is False
        assert started["initiator"] == "pytest"
        assert started["reason"] == "integration test"
        assert await drain_db.is_backend_draining(now=t0 + timedelta(minutes=5), conn=conn) is True

        # Active non-expired drain is NOT cleared by clear_expired_drain
        assert await drain_db.clear_expired_drain(now=t0 + timedelta(minutes=5), conn=conn) == 0
        assert await drain_db.is_backend_draining(now=t0 + timedelta(minutes=5), conn=conn) is True

        # Expired drain IS cleared by clear_expired_drain
        assert await drain_db.clear_expired_drain(now=t0 + timedelta(minutes=16), conn=conn) == 1
        assert await drain_db.is_backend_draining(now=t0 + timedelta(minutes=5), conn=conn) is False

        # Explicit stop clears an active drain immediately
        await drain_db.start_drain(
            deadline_minutes=15,
            reason="stop test",
            initiator="pytest",
            now=t0,
            conn=conn,
        )
        stopped = await drain_db.stop_drain(now=t0 + timedelta(seconds=10), conn=conn)
        assert stopped["draining"] is False
        assert await drain_db.is_backend_draining(now=t0 + timedelta(seconds=10), conn=conn) is False


async def test_scheduler_and_cli_with_real_postgres_workload(
    dalton_schema, test_db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _reset_drain_state(test_db_uri)
    user_id = f"drain-test-{uuid4().hex[:8]}"
    workspace_id = str(uuid4())
    thread_id = str(uuid4())
    response_id = str(uuid4())
    task_run_id = str(uuid4())
    automation_due_id = str(uuid4())
    automation_run_id = str(uuid4())
    exec_run_id = str(uuid4())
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
                (%s, %s, 'Running Automation', 'run.json', 'once', 'run active', 'active', NULL, %s)
            """,
            (
                automation_due_id,
                user_id,
                now - timedelta(minutes=1),
                workspace_id,
                automation_run_id,
                user_id,
                workspace_id,
            ),
        )
        await conn.execute(
            """
            INSERT INTO automation_executions (
                automation_execution_id, automation_id, status, scheduled_at, started_at
            )
            VALUES (%s, %s, 'running', %s, %s)
            """,
            (exec_run_id, automation_run_id, now - timedelta(minutes=3), now - timedelta(minutes=3)),
        )

    try:
        # CLI start
        code, out, err = await drain_cli.run_cli_async(
            ["start", "--deadline-minutes", "10", "--reason", "real pg test", "--dsn", test_db_uri]
        )
        assert code == 0, err
        assert json.loads(out)["draining"] is True

        # CLI status reflects live counts + items
        code, out, err = await drain_cli.run_cli_async(["status", "--dsn", test_db_uri])
        assert code == 0, err
        status = json.loads(out)
        assert status["draining"] is True
        assert status["in_progress_conversations"] >= 1
        assert status["in_progress_subagents"] >= 1
        assert status["due_automations"] >= 1
        assert status["pending_automations"] >= 1
        assert status["running_automations"] >= 1
        assert status["idle"] is False
        titles = {item["title"] for item in status["in_progress_items"]}
        assert {"Active Analysis", "Gather filings", "Running Automation"}.issubset(titles)

        # While draining, AutomationScheduler._poll_once does NOT claim automation_due_id
        scheduler = AutomationScheduler()
        dispatched: list[str] = []
        monkeypatch.setattr(
            scheduler,
            "dispatch",
            lambda automation, execution_id, *, name, claim_token=None: dispatched.append(
                str(automation["automation_id"])
            ),
        )
        await scheduler._poll_once()
        if scheduler._sweep_task is not None:
            await scheduler._sweep_task
            scheduler._sweep_task = None
        assert automation_due_id not in dispatched

        # Stop drain via CLI -> scheduler now claims automation_due_id exactly once
        code, out, err = await drain_cli.run_cli_async(["stop", "--dsn", test_db_uri])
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
            await conn.execute("DELETE FROM automation_executions WHERE automation_id IN (%s, %s)", (automation_due_id, automation_run_id))
            await conn.execute("DELETE FROM automations WHERE automation_id IN (%s, %s)", (automation_due_id, automation_run_id))
            await conn.execute("DELETE FROM users WHERE user_id = %s", (user_id,))
            await conn.execute("DELETE FROM dalton_backend_drain")
