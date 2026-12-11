"""Real PostgreSQL: migration d080 adds/drops ``data_gaps`` and appends gaps in-place.

Run against a *_test database (TEST_DB_* or DALTON_TEST_PG_DSN), e.g.
  TEST_DB_NAME=lane481_test uv run pytest -m integration \
      tests/integration/dalton/test_execution_data_gaps_db.py -v
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from alembic import command
from psycopg.rows import dict_row

from src.dalton.database.execution_data_gaps import append_automation_execution_data_gaps
from tests.integration.dalton._isolated_migration_db import async_isolated_dalton_db

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def _column_info(db_conn, table_name: str, column_name: str) -> dict | None:
    async with db_conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            """
            SELECT data_type, is_nullable
            FROM information_schema.columns
            WHERE table_schema = 'public'
              AND table_name = %s
              AND column_name = %s
            """,
            (table_name, column_name),
        )
        return await cur.fetchone()


async def test_d080_migration_upgrade_downgrade_and_append_gaps(
    db_conn,
    test_db_uri: str,
) -> None:
    import psycopg

    user_id = f"gaps-user-{uuid.uuid4().hex[:8]}"
    workspace_id = str(uuid.uuid4())
    thread_id = str(uuid.uuid4())
    run_id = str(uuid.uuid4())
    automation_id = str(uuid.uuid4())
    execution_id = str(uuid.uuid4())

    try:
        # At head (d080): both run tables have nullable jsonb data_gaps.
        for table in ("automation_executions", "dalton_data_task_runs"):
            info = await _column_info(db_conn, table, "data_gaps")
            assert info is not None, f"{table}.data_gaps missing at head"
            assert info["data_type"] == "jsonb"
            assert info["is_nullable"] == "YES"

        # Seed user + workspace + automation + running execution row and verify two append calls accumulate.
        async with db_conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO users (user_id, email, name, created_at, updated_at)
                VALUES (%s, %s, 'Data Gaps Test', NOW(), NOW())
                """,
                (user_id, f"{user_id}@example.com"),
            )
            await cur.execute(
                """
                INSERT INTO workspaces (workspace_id, user_id, name, status, created_at, updated_at)
                VALUES (%s::uuid, %s, %s, 'stopped', NOW(), NOW())
                """,
                (workspace_id, user_id, f"ws-{user_id}"),
            )
            await cur.execute(
                """
                INSERT INTO automations (
                    automation_id, user_id, name, trigger_type, cron_expression,
                    timezone, instruction, workspace_id, thread_strategy, status
                )
                VALUES (%s::uuid, %s, 'Data Gaps Test', 'cron', '0 8 * * *',
                        'UTC', 'test', %s::uuid, 'new', 'active')
                """,
                (automation_id, user_id, workspace_id),
            )
            await cur.execute(
                """
                INSERT INTO automation_executions (
                    automation_execution_id, automation_id, status,
                    conversation_thread_id, conversation_response_id, scheduled_at, started_at
                )
                VALUES (%s::uuid, %s::uuid, 'running', %s::uuid, %s::uuid, NOW(), NOW())
                """,
                (execution_id, automation_id, thread_id, run_id),
            )

        first = await append_automation_execution_data_gaps(
            user_id=user_id,
            workspace_id=workspace_id,
            thread_id=thread_id,
            run_id=run_id,
            automation_id=automation_id,
            execution_id=execution_id,
            gaps=[{"item": "韩国信用余额", "reason": "接口超时", "source": "kr-leverage"}],
            conn=db_conn,
        )
        assert first["ok"] is True
        assert first["count"] == 1
        assert first["added"] == 1
        assert first["truncated"] == 0

        second = await append_automation_execution_data_gaps(
            user_id=user_id,
            workspace_id=workspace_id,
            thread_id=thread_id,
            run_id=run_id,
            automation_id=automation_id,
            execution_id=execution_id,
            gaps=[{"item": "研报摘要", "reason": "上游限流"}],
            conn=db_conn,
        )
        assert second["ok"] is True
        assert second["count"] == 2
        assert second["added"] == 1
        assert second["truncated"] == 0
        assert second["data_gaps"] == [
            {"item": "韩国信用余额", "reason": "接口超时", "source": "kr-leverage"},
            {"item": "研报摘要", "reason": "上游限流"},
        ]

        async with db_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT data_gaps FROM automation_executions WHERE automation_execution_id = %s::uuid",
                (execution_id,),
            )
            stored = await cur.fetchone()
        assert stored is not None
        assert stored["data_gaps"] == second["data_gaps"]

        # Verify d080 -> d079 -> d080 round-trip on an isolated DB (avoids crossing irreversible d082).
        async with async_isolated_dalton_db(
            test_db_uri, target_revision="d080", prefix="d080_mig"
        ) as (iso_dsn, iso_cfg):
            await asyncio.to_thread(command.downgrade, iso_cfg, "d079")
            async with await psycopg.AsyncConnection.connect(iso_dsn, autocommit=True) as iso_conn:
                for table in ("automation_executions", "dalton_data_task_runs"):
                    assert await _column_info(iso_conn, table, "data_gaps") is None

            await asyncio.to_thread(command.upgrade, iso_cfg, "d080")
            async with await psycopg.AsyncConnection.connect(iso_dsn, autocommit=True) as iso_conn:
                for table in ("automation_executions", "dalton_data_task_runs"):
                    info = await _column_info(iso_conn, table, "data_gaps")
                    assert info is not None
                    assert info["data_type"] == "jsonb"
                    assert info["is_nullable"] == "YES"
    finally:
        async with db_conn.cursor() as cur:
            await cur.execute(
                "DELETE FROM automation_executions WHERE automation_execution_id = %s::uuid",
                (execution_id,),
            )
            await cur.execute(
                "DELETE FROM automations WHERE automation_id = %s::uuid",
                (automation_id,),
            )
            await cur.execute(
                "DELETE FROM workspaces WHERE workspace_id = %s::uuid",
                (workspace_id,),
            )
            await cur.execute(
                "DELETE FROM users WHERE user_id = %s",
                (user_id,),
            )
