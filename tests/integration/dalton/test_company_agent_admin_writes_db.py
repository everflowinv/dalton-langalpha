"""Real PostgreSQL integration tests for Lane 249 Step 1 admin company agent writes.

Run outside the sandbox against an explicit ``*_test`` PostgreSQL database:
    uv run pytest tests/integration/dalton/test_company_agent_admin_writes_db.py -v --tb=short
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import create_autospec
from uuid import uuid4

from fastapi import HTTPException
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
import pytest
import pytest_asyncio

from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID
from src.dalton.database import team_model_catalog as catalog_db
from src.dalton.services import company_agent_writes as writes
from src.server.database import automation as auto_db
from src.server.database import pool as pool_mod
from src.server.database.user_lock import lock_user_writes
from tests.integration.dalton.test_au1_company_foundation_db import (
    _insert_computer,
    _insert_user,
    _insert_user_role,
    au1_live_pool as _foundation_au1_live_pool,
)

pytestmark = pytest.mark.integration

ADMIN_ID = "u-l249-admin"
COMPANY_COMPUTER_ID = "24900000-0000-4000-8000-000000000001"


@pytest_asyncio.fixture
async def au1_live_pool(
    dalton_schema,
    cleanup_dalton_tables,
    test_db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
):
    raw = getattr(_foundation_au1_live_pool, "__wrapped__", _foundation_au1_live_pool)
    generator = raw(dalton_schema, cleanup_dalton_tables, test_db_uri)
    pool = await anext(generator)

    @asynccontextmanager
    async def _use_live_pool(conn: Any = None):
        if conn is not None:
            yield conn
            return
        async with pool.connection() as live_conn:
            yield live_conn

    monkeypatch.setattr(writes, "get_db_connection", _use_live_pool)
    try:
        yield pool
    finally:
        await anext(generator, None)


def _wire_admin_runtime(
    monkeypatch: pytest.MonkeyPatch,
    *,
    computer_id: str = COMPANY_COMPUTER_ID,
):
    from src.dalton import capabilities as cap_mod
    from src.dalton import settings as dalton_settings_mod

    monkeypatch.setattr(
        writes,
        "get_dalton_auth_mode",
        create_autospec(dalton_settings_mod.get_dalton_auth_mode, return_value="local"),
    )
    monkeypatch.setattr(
        writes.membership_service,
        "teams_door_open",
        create_autospec(writes.membership_service.teams_door_open, return_value=False),
    )
    monkeypatch.setattr(
        writes,
        "has_capability",
        create_autospec(cap_mod.has_capability, return_value=True),
    )
    wm = create_autospec(writes.WorkspaceManager, instance=True)
    wm.ensure_primary_computer.return_value = {"computer_id": computer_id}
    wm.resolve_binding.return_value = None
    monkeypatch.setattr(
        writes.WorkspaceManager,
        "get_instance",
        create_autospec(writes.WorkspaceManager.get_instance, return_value=wm),
    )
    return wm


async def _seed_admin_and_company_computer(pool: AsyncConnectionPool) -> None:
    async with pool.connection() as conn:
        await _insert_user(conn, ADMIN_ID, "admin249@example.com")
        await _insert_user_role(conn, ADMIN_ID, "admin")
        await _insert_computer(conn, COMPANY_COMPUTER_ID, COMPANY_SYSTEM_USER_ID, "company-primary")
        await conn.execute(
            "UPDATE computers SET is_primary = TRUE, provider_ref = 'prov-249' WHERE computer_id = %s::uuid",
            (COMPANY_COMPUTER_ID,),
        )


@pytest.mark.asyncio
async def test_create_same_name_pending_cards_sequentially_on_single_connection_pool(
    au1_live_pool: AsyncConnectionPool,
    test_db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
):
    """Two pending cards with the same planned_workspace_name succeed sequentially
    on a single-connection pool (max_size=1) without borrowing a second connection."""
    await _seed_admin_and_company_computer(au1_live_pool)
    _wire_admin_runtime(monkeypatch)

    single_pool = AsyncConnectionPool(
        conninfo=test_db_uri,
        min_size=1,
        max_size=1,
        timeout=5.0,
        open=False,
    )
    await single_pool.open(wait=True)

    @asynccontextmanager
    async def _single_conn(conn: Any = None):
        if conn is not None:
            yield conn
            return
        async with single_pool.connection() as c:
            yield c

    from src.server.database import workspace as ws_db
    from src.server.database import workspace_folders as ws_folders_db

    monkeypatch.setattr(pool_mod, "get_db_connection", _single_conn)
    monkeypatch.setattr(writes, "get_db_connection", _single_conn)
    monkeypatch.setattr(auto_db, "get_db_connection", _single_conn)
    monkeypatch.setattr(ws_db, "get_db_connection", _single_conn)
    monkeypatch.setattr(ws_folders_db, "get_db_connection", _single_conn)

    try:
        r1 = await asyncio.wait_for(
            writes.create_company_agent_for_admin(
                ADMIN_ID,
                name="Daily Market Brief",
                instruction="Run daily brief 1.",
                cron_expression="0 9 * * *",
                planned_automation_id=str(uuid4()),
                planned_workspace_name="Daily Market Brief",
            ),
            timeout=10.0,
        )
        r2 = await asyncio.wait_for(
            writes.create_company_agent_for_admin(
                ADMIN_ID,
                name="Daily Market Brief",
                instruction="Run daily brief 2.",
                cron_expression="0 10 * * *",
                planned_automation_id=str(uuid4()),
                planned_workspace_name="Daily Market Brief",
            ),
            timeout=10.0,
        )
        assert r1["workspace_id"] != r2["workspace_id"]
        async with single_pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT workspace_id::text, name FROM workspaces WHERE workspace_id = ANY(%s::uuid[])",
                ([r1["workspace_id"], r2["workspace_id"]],),
            )
            ws_by_id = {row["workspace_id"]: row["name"] for row in await cur.fetchall()}
        assert ws_by_id[str(r1["workspace_id"])] == "Daily Market Brief"
        assert ws_by_id[str(r2["workspace_id"])] == "Daily Market Brief-2"
    finally:
        await single_pool.close()


@pytest.mark.asyncio
async def test_real_unique_index_conflict_reuses_same_conn_on_single_connection_pool(
    au1_live_pool: AsyncConnectionPool,
    test_db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
):
    """Codex #3: a real PostgreSQL UniqueViolation on idx_workspaces_user_name_key inside
    create_workspace_on_computer rolls back its savepoint and queries _name_taken on the
    passed conn (never borrowing a second connection on a max_size=1 pool)."""
    from src.server.database import workspace as ws_db
    from src.server.database import workspace_folders as ws_folders_db
    from src.server.database.workspace_names import WorkspaceNameTaken

    await _seed_admin_and_company_computer(au1_live_pool)
    _wire_admin_runtime(monkeypatch)

    single_pool = AsyncConnectionPool(
        conninfo=test_db_uri,
        min_size=1,
        max_size=1,
        timeout=5.0,
        open=False,
    )
    await single_pool.open(wait=True)

    @asynccontextmanager
    async def _single_conn(conn: Any = None):
        if conn is not None:
            yield conn
            return
        async with single_pool.connection() as c:
            yield c

    monkeypatch.setattr(pool_mod, "get_db_connection", _single_conn)
    monkeypatch.setattr(writes, "get_db_connection", _single_conn)
    monkeypatch.setattr(auto_db, "get_db_connection", _single_conn)
    monkeypatch.setattr(ws_db, "get_db_connection", _single_conn)
    monkeypatch.setattr(ws_folders_db, "get_db_connection", _single_conn)

    try:
        first = await asyncio.wait_for(
            writes.create_company_agent_for_admin(
                ADMIN_ID,
                name="Clash Brief",
                instruction="Seed conflicting workspace.",
                cron_expression="0 9 * * *",
                planned_workspace_name="Clash Brief",
            ),
            timeout=10.0,
        )
        first_ws_id = str(first["workspace_id"])

        # 1. Direct create_workspace_on_computer hits REAL idx_workspaces_user_name_key
        #    inside an open outer transaction on the sole pool connection.
        async with single_pool.connection() as outer_conn, outer_conn.transaction():
            with pytest.raises(WorkspaceNameTaken) as taken_exc:
                await asyncio.wait_for(
                    ws_db.create_workspace_on_computer(
                        COMPANY_SYSTEM_USER_ID,
                        "Clash Brief",
                        COMPANY_COMPUTER_ID,
                        conn=outer_conn,
                    ),
                    timeout=5.0,
                )
            assert taken_exc.value.workspace_id == first_ws_id
            assert taken_exc.value.name == "Clash Brief"
            # Outer transaction remains clean and usable on the same connection.
            async with outer_conn.cursor() as cur:
                await cur.execute("SELECT 1")
                assert (await cur.fetchone())[0] == 1

        # 2. End-to-end create_company_agent_for_admin hits REAL UniqueViolation
        #    when the initial pre-check misses the holder, rolls back savepoint,
        #    re-queries on the same conn, and commits "Clash Brief-2" on max_size=1.
        real_fetch_keys = writes._fetch_live_workspace_name_keys_in_tx
        calls = {"n": 0}

        async def _miss_first_fetch(user_id: str, *, conn: Any) -> set[str]:
            calls["n"] += 1
            if calls["n"] == 1:
                return set()
            return await real_fetch_keys(user_id, conn=conn)

        monkeypatch.setattr(
            writes,
            "_fetch_live_workspace_name_keys_in_tx",
            create_autospec(real_fetch_keys, side_effect=_miss_first_fetch),
        )

        second = await asyncio.wait_for(
            writes.create_company_agent_for_admin(
                ADMIN_ID,
                name="Clash Brief",
                instruction="Survives real unique index clash.",
                cron_expression="0 10 * * *",
                planned_workspace_name="Clash Brief",
            ),
            timeout=10.0,
        )
        assert calls["n"] >= 2
        async with single_pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT name FROM workspaces WHERE workspace_id = %s::uuid",
                (second["workspace_id"],),
            )
            ws_row = await cur.fetchone()
        assert ws_row is not None
        assert ws_row["name"] == "Clash Brief-2"
    finally:
        await single_pool.close()


@pytest.mark.asyncio
async def test_concurrent_create_and_automation_file_save_lock_order_no_deadlock(
    au1_live_pool: AsyncConnectionPool,
    monkeypatch: pytest.MonkeyPatch,
):
    """Concurrent auto-workspace create and AutomationFile save on COMPANY_SYSTEM_USER_ID
    follow the exact same lock order (catalog -> lock_user_automations -> lock_user_writes)
    and never deadlock in real PostgreSQL."""
    await _seed_admin_and_company_computer(au1_live_pool)
    _wire_admin_runtime(monkeypatch)

    file_locked = asyncio.Event()
    release_file = asyncio.Event()

    async def _automation_file_tx() -> None:
        async with au1_live_pool.connection() as conn, conn.transaction():
            await catalog_db.acquire_catalog_shared_lock(conn)
            await auto_db.lock_user_automations(COMPANY_SYSTEM_USER_ID, conn=conn)
            file_locked.set()
            await asyncio.sleep(0.05)
            async with conn.cursor() as cur:
                await lock_user_writes(cur, COMPANY_SYSTEM_USER_ID)
            await release_file.wait()

    file_task = asyncio.create_task(_automation_file_tx())
    await file_locked.wait()

    create_task = asyncio.create_task(
        writes.create_company_agent_for_admin(
            ADMIN_ID,
            name="Concurrent Lock Order Task",
            instruction="Verify deadlock freedom.",
            cron_expression="0 9 * * *",
            planned_automation_id=str(uuid4()),
        )
    )
    await asyncio.sleep(0.1)
    assert not create_task.done()
    release_file.set()

    await asyncio.wait_for(file_task, timeout=10.0)
    created = await asyncio.wait_for(create_task, timeout=10.0)
    assert created["scope"] == "company"
    assert created["user_id"] == COMPANY_SYSTEM_USER_ID


@pytest.mark.asyncio
async def test_concurrent_admin_demotion_for_share_vs_for_update(
    au1_live_pool: AsyncConnectionPool,
    monkeypatch: pytest.MonkeyPatch,
):
    """Demoting an admin via FOR UPDATE serializes strictly against the writer's
    dalton_user_roles FOR SHARE lock and aborts the write with forbidden_admin_revoked."""
    await _seed_admin_and_company_computer(au1_live_pool)
    _wire_admin_runtime(monkeypatch)

    demote_locked = asyncio.Event()
    commit_demote = asyncio.Event()

    async def _demote_tx() -> None:
        async with au1_live_pool.connection() as conn, conn.transaction():
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT tier FROM dalton_user_roles WHERE user_id = %s FOR UPDATE",
                    (ADMIN_ID,),
                )
                demote_locked.set()
                await commit_demote.wait()
                await cur.execute(
                    "UPDATE dalton_user_roles SET tier = 'internal' WHERE user_id = %s",
                    (ADMIN_ID,),
                )

    demote_task = asyncio.create_task(_demote_tx())
    await demote_locked.wait()

    write_task = asyncio.create_task(
        writes.create_company_agent_for_admin(
            ADMIN_ID,
            name="Revoked Admin Task",
            instruction="Must not commit.",
            cron_expression="0 9 * * *",
        )
    )
    await asyncio.sleep(0.1)
    assert not write_task.done()
    commit_demote.set()

    await asyncio.wait_for(demote_task, timeout=10.0)
    with pytest.raises(HTTPException) as exc:
        await asyncio.wait_for(write_task, timeout=10.0)
    assert exc.value.status_code == 403
    assert exc.value.detail["code"] == "forbidden_admin_revoked"

    async with au1_live_pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            "SELECT COUNT(*) FROM automations WHERE user_id = %s",
            (COMPANY_SYSTEM_USER_ID,),
        )
        assert (await cur.fetchone())[0] == 0
        await cur.execute(
            "SELECT COUNT(*) FROM workspaces WHERE user_id = %s AND status <> 'deleted'",
            (COMPANY_SYSTEM_USER_ID,),
        )
        assert (await cur.fetchone())[0] == 0


@pytest.mark.asyncio
async def test_create_rollback_merged_update_and_same_conn_soft_delete_real_pg(
    au1_live_pool: AsyncConnectionPool,
    monkeypatch: pytest.MonkeyPatch,
):
    """Verify rollback atomicity, single-version merged update, and same-conn soft delete."""
    await _seed_admin_and_company_computer(au1_live_pool)
    _wire_admin_runtime(monkeypatch)

    # 1. Failed automation insert rolls back workspace creation atomically (zero orphan workspace).
    orig_insert = writes.company_auto_db.insert_company_agent_automation_in_tx
    monkeypatch.setattr(
        writes.company_auto_db,
        "insert_company_agent_automation_in_tx",
        create_autospec(orig_insert, side_effect=RuntimeError("boom in callback")),
    )
    with pytest.raises(RuntimeError, match="boom in callback"):
        await writes.create_company_agent_for_admin(
            ADMIN_ID,
            name="Rollback Check",
            instruction="Should leave zero workspace.",
            cron_expression="0 9 * * *",
        )
    async with au1_live_pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            "SELECT COUNT(*) FROM workspaces WHERE user_id = %s AND status <> 'deleted'",
            (COMPANY_SYSTEM_USER_ID,),
        )
        assert (await cur.fetchone())[0] == 0

    # 2. Restore real insert -> create -> merged update -> same-conn soft delete.
    monkeypatch.setattr(
        writes.company_auto_db,
        "insert_company_agent_automation_in_tx",
        orig_insert,
    )
    created = await writes.create_company_agent_for_admin(
        ADMIN_ID,
        name="Lifecycle Task",
        instruction="Initial prompt.",
        cron_expression="0 9 * * *",
    )
    auto_id = str(created["automation_id"])
    assert created["config_version"] == 1

    updated = await writes.update_company_agent_for_admin(
        ADMIN_ID,
        auto_id,
        expected_config_version=1,
        name="Lifecycle Task v2",
        notify_enabled=False,
        notify_routes=["feishu:chat:oc_realpg"],
    )
    assert updated["config_version"] == 2
    assert updated["name"] == "Lifecycle Task v2"
    assert updated["notify_enabled"] is False
    assert updated["notify_routes"] == ["feishu:chat:oc_realpg"]

    deleted = await writes.delete_company_agent_for_admin(
        ADMIN_ID,
        auto_id,
        expected_config_version=2,
    )
    assert deleted.deleted_at is not None
    assert deleted.deleted_by == ADMIN_ID
    assert deleted.config_version == 3
