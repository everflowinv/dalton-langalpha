"""Unit tests for Postgres-backed backend drain state, scheduler gating, startup cleanup, and CLI."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec, patch

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from psycopg.errors import UndefinedTable

from src.dalton.automations import capacity_retry
from src.dalton.migrations.versions import d066_backend_drain as d066_mod
from src.dalton.services import automation_recycle
from src.server.database import automation as auto_db
from src.server.database import backend_drain as drain_db
from src.server.ops import drain as drain_cli
from src.server.services import automation_computer_wait
from src.server.services.automation_scheduler import AutomationScheduler

REPO_ROOT = Path(__file__).resolve().parents[3]


class _FakeCursor:
    """Minimal async cursor recording SQL/params and returning scripted results."""

    def __init__(self, responses: list[dict[str, Any]]) -> None:
        self._responses = list(responses)
        self.executed: list[tuple[str, Any]] = []
        self._current: dict[str, Any] = {}
        self.rowcount: int = 0

    async def __aenter__(self) -> "_FakeCursor":
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        return False

    async def execute(self, sql: str, params: Any = None) -> None:
        self.executed.append((sql, params))
        if not self._responses:
            self._current = {}
            self.rowcount = 0
            return
        nxt = self._responses.pop(0)
        if "raise" in nxt:
            raise nxt["raise"]
        self._current = nxt
        self.rowcount = int(nxt.get("rowcount", 0))

    async def fetchone(self) -> Any:
        return self._current.get("fetchone")

    async def fetchall(self) -> list[Any]:
        return list(self._current.get("fetchall") or [])


class _FakeConn:
    """Minimal async connection supporting ``async with conn`` and ``conn.cursor(...)``."""

    def __init__(self, responses: list[dict[str, Any]]) -> None:
        self.cursor_obj = _FakeCursor(responses)

    async def __aenter__(self) -> "_FakeConn":
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        return False

    def cursor(self, row_factory: Any = None) -> _FakeCursor:
        return self.cursor_obj


# ---------------------------------------------------------------------------
# 1. Migration d066 & single Alembic head
# ---------------------------------------------------------------------------


def test_d066_migration_single_head_and_ddl() -> None:
    assert d066_mod.revision == "d066"
    assert d066_mod.down_revision == "d065"

    cfg = Config(str(REPO_ROOT / "src" / "dalton" / "alembic.ini"))
    cfg.set_main_option("script_location", str(REPO_ROOT / "src" / "dalton" / "migrations"))
    script_dir = ScriptDirectory.from_config(cfg)
    assert script_dir.get_heads() == ["d066"]

    up_sql: list[str] = []
    down_sql: list[str] = []
    exec_up = create_autospec(d066_mod.op.execute, side_effect=up_sql.append)
    exec_down = create_autospec(d066_mod.op.execute, side_effect=down_sql.append)

    with patch.object(d066_mod.op, "execute", exec_up):
        d066_mod.upgrade()
    with patch.object(d066_mod.op, "execute", exec_down):
        d066_mod.downgrade()

    joined_up = "\n".join(up_sql)
    assert "CREATE TABLE IF NOT EXISTS dalton_backend_drain" in joined_up
    assert "started_at TIMESTAMPTZ" in joined_up
    assert "deadline_at TIMESTAMPTZ" in joined_up
    assert "initiator TEXT" in joined_up
    assert "reason TEXT" in joined_up
    assert any("DROP TABLE IF EXISTS dalton_backend_drain" in s for s in down_sql)


# ---------------------------------------------------------------------------
# 2. Scheduler drain gating: skips claiming while draining, resumes cleanly
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scheduler_skips_claiming_and_parked_sweeps_while_draining_then_resumes() -> None:
    scheduler = AutomationScheduler()
    drain_flag = {"active": True}

    async def _fake_draining(
        *,
        target: str = drain_db.DEFAULT_DRAIN_TARGET,
        now: datetime | None = None,
        conn: Any = None,
    ) -> bool:
        return drain_flag["active"]

    due_queue: list[dict[str, Any]] = [
        {
            "automation_id": "11111111-1111-1111-1111-111111111111",
            "_execution_id": "22222222-2222-2222-2222-222222222222",
            "trigger_type": "once",
            "cron_expression": None,
            "timezone": "UTC",
        }
    ]
    dispatched: list[str] = []

    async def _fake_claim(
        now: datetime,
        server_id: str,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        claimed = list(due_queue)
        due_queue.clear()
        return claimed

    is_draining_mock = create_autospec(
        drain_db.is_backend_draining, side_effect=_fake_draining
    )
    claim_mock = create_autospec(auto_db.claim_due_automations, side_effect=_fake_claim)
    purge_mock = create_autospec(
        automation_recycle.purge_expired_automations_if_due, return_value=0
    )
    abandoned_mock = create_autospec(scheduler._sweep_abandoned_firings, return_value=None)
    parked_mock = create_autospec(automation_computer_wait.sweep_parked, return_value=None)
    cap_parked_mock = create_autospec(capacity_retry.sweep_capacity_parked, return_value=None)
    dispatch_mock = create_autospec(
        scheduler.dispatch,
        side_effect=lambda automation, execution_id, *, name, claim_token=None: dispatched.append(
            execution_id
        ),
    )

    with (
        patch.object(drain_db, "is_backend_draining", is_draining_mock),
        patch.object(auto_db, "claim_due_automations", claim_mock),
        patch.object(automation_recycle, "purge_expired_automations_if_due", purge_mock),
        patch.object(scheduler, "_sweep_abandoned_firings", abandoned_mock),
        patch.object(automation_computer_wait, "sweep_parked", parked_mock),
        patch.object(capacity_retry, "sweep_capacity_parked", cap_parked_mock),
        patch.object(scheduler, "dispatch", dispatch_mock),
    ):
        # Pass 1: draining=True -> must NOT claim due automations or dispatch parked firings
        await scheduler._poll_once()
        if scheduler._sweep_task is not None:
            await scheduler._sweep_task
            scheduler._sweep_task = None

        assert claim_mock.call_count == 0
        assert len(due_queue) == 1
        assert dispatched == []
        assert abandoned_mock.call_count == 1
        assert parked_mock.call_count == 0
        assert cap_parked_mock.call_count == 0

        # Pass 2: drain stopped -> due automation is claimed once and dispatched
        drain_flag["active"] = False
        await scheduler._poll_once()
        if scheduler._sweep_task is not None:
            await scheduler._sweep_task
            scheduler._sweep_task = None

        assert claim_mock.call_count == 1
        assert dispatched == ["22222222-2222-2222-2222-222222222222"]
        assert parked_mock.call_count == 1
        assert cap_parked_mock.call_count == 1

        # Pass 3: subsequent poll does not duplicate already-claimed execution
        await scheduler._poll_once()
        if scheduler._sweep_task is not None:
            await scheduler._sweep_task
            scheduler._sweep_task = None

        assert claim_mock.call_count == 2
        assert dispatched == ["22222222-2222-2222-2222-222222222222"]


# ---------------------------------------------------------------------------
# 3. Drain status counts, interrupted items, and expired startup cleanup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_drain_status_counts_and_in_progress_items() -> None:
    t0 = datetime(2026, 11, 30, 14, 0, 0, tzinfo=timezone.utc)
    t_deadline = t0 + timedelta(minutes=15)
    t_now = t0 + timedelta(minutes=5)

    conn = _FakeConn(
        [
            # 1. get_drain_state
            {
                "fetchone": {
                    "target": "default",
                    "draining": True,
                    "started_at": t0,
                    "deadline_at": t_deadline,
                    "initiator": "deploy_main.sh",
                    "reason": "deploy abc123",
                    "updated_at": t0,
                    "db_now": t_now,
                }
            },
            # 2. in_progress_conversations count
            {"fetchone": {"cnt": 1}},
            # 3. in_progress_subagents count
            {"fetchone": {"cnt": 2}},
            # 4. due_automations count
            {"fetchone": {"cnt": 3}},
            # 5. automation_executions pending/waiting & running counts
            {"fetchone": {"pending_cnt": 1, "running_cnt": 1}},
            # 6. conversation items
            {
                "fetchall": [
                    {
                        "id": "thread-1",
                        "thread_id": "thread-1",
                        "user_display": "Alice",
                        "title": "NVDA Deep Dive",
                        "started_at": t0 - timedelta(minutes=3),
                    }
                ]
            },
            # 7. subagent items
            {
                "fetchall": [
                    {
                        "id": "task-run-1",
                        "thread_id": "thread-1",
                        "task_id": "t1",
                        "user_display": "Alice",
                        "title": "Pull Q3 filings",
                        "started_at": t0 - timedelta(minutes=2),
                    },
                    {
                        "id": "task-run-2",
                        "thread_id": "thread-1",
                        "task_id": "t2",
                        "user_display": "Alice",
                        "title": "Check peers",
                        "started_at": t0 - timedelta(minutes=1),
                    },
                ]
            },
            # 8. running automation items
            {
                "fetchall": [
                    {
                        "id": "exec-1",
                        "automation_id": "auto-1",
                        "thread_id": "thread-auto-1",
                        "user_display": "system@dalton",
                        "title": "Daily Market Brief",
                        "started_at": t0 - timedelta(minutes=4),
                    }
                ]
            },
        ]
    )

    status = await drain_db.get_drain_status(now=t_now, conn=conn)

    assert status["draining"] is True
    assert status["expired"] is False
    assert status["table_ready"] is True
    assert status["remaining_seconds"] == 600
    assert status["initiator"] == "deploy_main.sh"
    assert status["reason"] == "deploy abc123"
    assert status["in_progress_conversations"] == 1
    assert status["in_progress_subagents"] == 2
    assert status["due_automations"] == 3
    assert status["pending_automation_executions"] == 1
    assert status["pending_automations"] == 4
    assert status["running_automations"] == 1
    assert status["idle"] is False
    assert len(status["in_progress_items"]) == 4
    kinds = [item["kind"] for item in status["in_progress_items"]]
    assert kinds == ["conversation", "subagent", "subagent", "automation"]
    assert status["in_progress_items"][0]["user"] == "Alice"
    assert status["in_progress_items"][0]["title"] == "NVDA Deep Dive"
    assert status["in_progress_items"][3]["title"] == "Daily Market Brief"


@pytest.mark.asyncio
async def test_get_drain_status_is_idle_when_only_pending_automations_exist() -> None:
    t_now = datetime(2026, 11, 30, 14, 5, 0, tzinfo=timezone.utc)
    conn = _FakeConn(
        [
            {
                "fetchone": {
                    "target": "default",
                    "draining": True,
                    "started_at": t_now - timedelta(minutes=2),
                    "deadline_at": t_now + timedelta(minutes=13),
                    "initiator": "deploy_main.sh",
                    "reason": "deploy",
                    "updated_at": t_now - timedelta(minutes=2),
                    "db_now": t_now,
                }
            },
            {"fetchone": {"cnt": 0}},
            {"fetchone": {"cnt": 0}},
            {"fetchone": {"cnt": 5}},
            {"fetchone": {"pending_cnt": 2, "running_cnt": 0}},
        ]
    )

    status = await drain_db.get_drain_status(now=t_now, conn=conn)
    assert status["draining"] is True
    assert status["pending_automations"] == 7
    assert status["running_automations"] == 0
    assert status["in_progress_conversations"] == 0
    assert status["in_progress_subagents"] == 0
    assert status["idle"] is True
    assert status["in_progress_items"] == []


@pytest.mark.asyncio
async def test_clear_expired_drain_sql_targets_only_expired_rows_and_handles_missing_table() -> None:
    now = datetime(2026, 11, 30, 15, 0, 0, tzinfo=timezone.utc)
    conn_ok = _FakeConn([{"rowcount": 1}])
    cleared = await drain_db.clear_expired_drain(now=now, conn=conn_ok)
    assert cleared == 1
    sql, params = conn_ok.cursor_obj.executed[0]
    assert "UPDATE dalton_backend_drain" in sql
    assert "draining = TRUE" in sql
    assert "deadline_at IS NOT NULL" in sql
    assert "deadline_at <= %s" in sql
    assert params == (now,)

    # Missing table (before d066) returns 0 cleanly
    conn_missing = _FakeConn([{"raise": UndefinedTable("relation dalton_backend_drain does not exist")}])
    assert await drain_db.clear_expired_drain(conn=conn_missing) == 0

    conn_missing_read = _FakeConn(
        [{"raise": UndefinedTable("relation dalton_backend_drain does not exist")}]
    )
    assert await drain_db.is_backend_draining(conn=conn_missing_read) is False


def test_setup_lifespan_clears_expired_drain_before_starting_scheduler() -> None:
    setup_src = (REPO_ROOT / "src" / "server" / "app" / "setup.py").read_text(encoding="utf-8")
    idx_clear = setup_src.index("await clear_expired_drain()")
    idx_sched = setup_src.index("await automation_scheduler.start()")
    assert idx_clear < idx_sched


# ---------------------------------------------------------------------------
# 4. CLI start / status / stop and exit code 3 on missing table
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cli_start_status_stop_and_missing_table_exit_code() -> None:
    t0 = datetime(2026, 11, 30, 14, 0, 0, tzinfo=timezone.utc)
    t_deadline = t0 + timedelta(minutes=15)

    async def _conn_for(responses: list[dict[str, Any]]) -> _FakeConn:
        return _FakeConn(responses)

    # start
    code, out, err = await drain_cli.run_cli_async(
        ["start", "--deadline-minutes", "15", "--reason", "release d11", "--initiator", "ops"],
        conn_factory=lambda _dsn: _conn_for(
            [
                {
                    "fetchone": {
                        "target": "default",
                        "draining": True,
                        "started_at": t0,
                        "deadline_at": t_deadline,
                        "initiator": "ops",
                        "reason": "release d11",
                        "updated_at": t0,
                        "db_now": t0,
                    }
                }
            ]
        ),
    )
    assert code == 0, err
    start_data = json.loads(out)
    assert start_data["draining"] is True
    assert start_data["reason"] == "release d11"
    assert start_data["initiator"] == "ops"
    assert start_data["remaining_seconds"] == 900

    # status (expired row reported cleanly)
    code, out, err = await drain_cli.run_cli_async(
        ["status"],
        conn_factory=lambda _dsn: _conn_for(
            [
                {
                    "fetchone": {
                        "target": "default",
                        "draining": True,
                        "started_at": t0,
                        "deadline_at": t_deadline,
                        "initiator": "ops",
                        "reason": "release d11",
                        "updated_at": t0,
                        "db_now": t_deadline + timedelta(seconds=5),
                    }
                },
                {"fetchone": {"cnt": 0}},
                {"fetchone": {"cnt": 0}},
                {"fetchone": {"cnt": 0}},
                {"fetchone": {"pending_cnt": 0, "running_cnt": 0}},
            ]
        ),
    )
    assert code == 0, err
    status_data = json.loads(out)
    assert status_data["draining"] is False
    assert status_data["expired"] is True
    assert status_data["idle"] is True

    # stop
    code, out, err = await drain_cli.run_cli_async(
        ["stop"],
        conn_factory=lambda _dsn: _conn_for(
            [
                {
                    "fetchone": {
                        "target": "default",
                        "draining": False,
                        "started_at": None,
                        "deadline_at": None,
                        "initiator": None,
                        "reason": None,
                        "updated_at": t_deadline,
                        "db_now": t_deadline,
                    }
                }
            ]
        ),
    )
    assert code == 0, err
    assert json.loads(out)["draining"] is False

    # missing table -> exit code 3
    code, out, err = await drain_cli.run_cli_async(
        ["start", "--deadline-minutes", "15", "--reason", "first rollout"],
        conn_factory=lambda _dsn: _conn_for(
            [{"raise": UndefinedTable("relation dalton_backend_drain does not exist")}]
        ),
    )
    assert code == drain_cli.EXIT_TABLE_MISSING
    assert out == ""
    assert "dalton_backend_drain" in err
