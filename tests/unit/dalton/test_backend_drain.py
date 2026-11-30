"""Unit tests for Postgres-backed backend drain state, scheduler/monitor/wakeup gating, startup cleanup, and CLI."""

from __future__ import annotations

import fcntl
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec, patch

import psycopg
import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from psycopg.errors import UndefinedTable

from src.dalton.automations import capacity_retry
from src.dalton.migrations.versions import d066_backend_drain as d066_mod
from src.dalton.services import automation_recycle
from src.server.database import automation as auto_db
from src.server.database import backend_drain as drain_db
from src.server.database import market_targets as mt_db
from src.server.database.wakeups import fire as wakeup_fire_db
from src.server.models.automation import (
    PriceCondition,
    PriceConditionType,
    PriceTriggerConfig,
    RetriggerConfig,
    RetriggerMode,
)
from src.server.ops import drain as drain_cli
from src.server.services import automation_computer_wait
from src.server.services.automation_scheduler import AutomationScheduler
from src.server.services.price_monitor import PriceMonitorService
from src.server.services.wakeups.sweep import WakeupSweeper

REPO_ROOT = Path(__file__).resolve().parents[3]


def _make_autospec_conn(
    responses: list[dict[str, Any]],
) -> tuple[Any, list[tuple[str, Any]]]:
    """Build a ``create_autospec`` AsyncConnection + AsyncCursor recording SQL calls."""
    queue = list(responses)
    executed: list[tuple[str, Any]] = []
    state: dict[str, Any] = {"current": {}, "rowcount": 0}

    cur = create_autospec(psycopg.AsyncCursor, instance=True)
    cur.__aenter__.return_value = cur
    cur.__aexit__.return_value = False

    async def _execute(sql: Any, params: Any = None) -> Any:
        executed.append((str(sql), params))
        if not queue:
            state["current"] = {}
            cur.rowcount = 0
            return cur
        nxt = queue.pop(0)
        if "raise" in nxt:
            raise nxt["raise"]
        state["current"] = nxt
        cur.rowcount = int(nxt.get("rowcount", 0))
        return cur

    async def _fetchone() -> Any:
        return state["current"].get("fetchone")

    async def _fetchall() -> list[Any]:
        return list(state["current"].get("fetchall") or [])

    cur.execute.side_effect = _execute
    cur.fetchone.side_effect = _fetchone
    cur.fetchall.side_effect = _fetchall
    cur.rowcount = 0

    tx = create_autospec(psycopg.AsyncTransaction, instance=True)
    tx.__aenter__.return_value = tx
    tx.__aexit__.return_value = False

    conn = create_autospec(psycopg.AsyncConnection, instance=True)
    conn.__aenter__.return_value = conn
    conn.__aexit__.return_value = False
    conn.cursor.return_value = cur
    conn.transaction.return_value = tx
    return conn, executed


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
    assert "drain_id TEXT" in joined_up
    assert "phase TEXT NOT NULL DEFAULT 'draining'" in joined_up
    assert any("DROP TABLE IF EXISTS dalton_backend_drain" in s for s in down_sql)


# ---------------------------------------------------------------------------
# 2. Transactional drain check (advisory lock + savepoint + blue/green target)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_is_draining_in_txn_uses_advisory_shared_lock_savepoint_and_slot_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_DRAIN_TARGET", "blue")
    conn, executed = _make_autospec_conn(
        [
            {},  # pg_advisory_xact_lock_shared('dalton_backend_drain:blue')
            {},  # pg_advisory_xact_lock_shared('dalton_backend_drain:default')
            {},  # SAVEPOINT
            {"fetchone": (1,)},  # SELECT 1 FROM dalton_backend_drain ...
            {},  # RELEASE SAVEPOINT
        ]
    )

    result = await drain_db.is_draining_in_txn(conn, force_check=True)
    assert result is True

    sqls = [sql for sql, _ in executed]
    lock_calls = [(sql, params) for sql, params in executed if "pg_advisory_xact_lock_shared" in sql]
    assert len(lock_calls) == 2
    assert [p for _, p in lock_calls] == [
        ("dalton_backend_drain:blue",),
        ("dalton_backend_drain:default",),
    ]
    assert any("SAVEPOINT dalton_backend_drain_chk" in s for s in sqls)
    assert any("RELEASE SAVEPOINT dalton_backend_drain_chk" in s for s in sqls)
    select_calls = [(sql, params) for sql, params in executed if "FROM dalton_backend_drain" in sql]
    assert len(select_calls) == 1
    assert "NOW()" in select_calls[0][0]
    assert select_calls[0][1] == (["blue", "default"],)

    # UndefinedTable rolls back only the savepoint and returns False
    conn_missing, executed_missing = _make_autospec_conn(
        [
            {},  # lock blue
            {},  # lock default
            {},  # SAVEPOINT
            {"raise": UndefinedTable("relation dalton_backend_drain does not exist")},
            {},  # ROLLBACK TO SAVEPOINT
            {},  # RELEASE SAVEPOINT
        ]
    )
    assert await drain_db.is_draining_in_txn(conn_missing, force_check=True) is False
    missing_sqls = [sql for sql, _ in executed_missing]
    assert any("ROLLBACK TO SAVEPOINT dalton_backend_drain_chk" in s for s in missing_sqls)


# ---------------------------------------------------------------------------
# 3. Scheduler, PriceMonitor, and WakeupSweeper drain gating
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scheduler_skips_claiming_and_parked_sweeps_while_draining_then_resumes() -> None:
    scheduler = AutomationScheduler()
    drain_flag = {"active": True}

    async def _fake_draining(
        *,
        target: str | None = None,
        now: datetime | None = None,
        conn: Any = None,
        ignore_closed_pool: bool = False,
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


@pytest.mark.asyncio
async def test_price_monitor_defers_triggers_targets_and_warnings_while_draining() -> None:
    svc = PriceMonitorService()
    drain_flag = {"active": True}

    async def _fake_draining(
        *,
        target: str | None = None,
        now: datetime | None = None,
        conn: Any = None,
        ignore_closed_pool: bool = False,
    ) -> bool:
        return drain_flag["active"]

    auto_row = {
        "automation_id": "auto-price-1",
        "name": "NVDA Alert",
    }
    price_cfg = PriceTriggerConfig(
        symbol="NVDA",
        conditions=[PriceCondition(type=PriceConditionType.PRICE_ABOVE, value=150.0)],
        retrigger=RetriggerConfig(mode=RetriggerMode.RECURRING, cooldown_seconds=14400),
    )
    acquire_mock = create_autospec(svc._acquire_lock, return_value=True)
    release_mock = create_autospec(svc._release_lock, return_value=None)
    claim_price_mock = create_autospec(auto_db.claim_price_firing, return_value="exec-price-1")
    fire_targets_mock = create_autospec(mt_db.fire_targets, return_value=[])
    fire_wakeups_mock = create_autospec(wakeup_fire_db.fire_price_wakeups, return_value=[])
    claim_warn_mock = create_autospec(mt_db.claim_due_warnings, return_value=[])

    thread_uuid = "11111111-1111-1111-1111-111111111111"
    target_row = {
        "target_id": "tgt-1",
        "conversation_thread_id": thread_uuid,
        "symbol": "NVDA",
        "_listing": ("NVDA", "stock"),
    }
    svc._symbol_targets[("NVDA", "stock")] = [target_row]

    with (
        patch.object(drain_db, "is_backend_draining", create_autospec(drain_db.is_backend_draining, side_effect=_fake_draining)),
        patch.object(svc, "_acquire_lock", acquire_mock),
        patch.object(svc, "_release_lock", release_mock),
        patch.object(auto_db, "claim_price_firing", claim_price_mock),
        patch.object(mt_db, "fire_targets", fire_targets_mock),
        patch.object(wakeup_fire_db, "fire_price_wakeups", fire_wakeups_mock),
        patch.object(mt_db, "claim_due_warnings", claim_warn_mock),
    ):
        # 1. Price automation trigger deferred while draining (lock NOT acquired)
        await svc._try_trigger(auto_row, price_cfg, 155.0)
        assert acquire_mock.call_count == 0
        assert claim_price_mock.call_count == 0

        # 2. Market watch target deferred while draining (target NOT dropped from memory)
        await svc._fire_targets([target_row], 155.0, None)
        assert fire_targets_mock.call_count == 0
        assert fire_wakeups_mock.call_count == 0
        assert len(svc._symbol_targets[("NVDA", "stock")]) == 1

        # 3. Target expiry warnings deferred while draining
        await svc._sweep_targets()
        assert claim_warn_mock.call_count == 0

        # 4. Race case: pre-check saw draining=False, lock acquired, then drain flips on before claim returns None -> lock released!
        drain_flag["active"] = False

        async def _claim_race(*_args: Any, **_kwargs: Any) -> None:
            drain_flag["active"] = True
            return None

        claim_price_mock.side_effect = _claim_race
        await svc._try_trigger(auto_row, price_cfg, 155.0)
        assert acquire_mock.call_count == 1
        assert claim_price_mock.call_count == 1
        assert release_mock.call_count == 1

        # 5. Race case on target claim: fire_targets returns [] while drain flipped on -> reload requested
        svc._targets_reload_threads.clear()
        drain_flag["active"] = True
        await svc._claim_targets([target_row], 155.0, None)
        assert thread_uuid in svc._targets_reload_threads


@pytest.mark.asyncio
async def test_wakeup_sweeper_skips_while_draining_then_resumes() -> None:
    sweeper = WakeupSweeper()
    drain_flag = {"active": True}

    async def _fake_draining(
        *,
        target: str | None = None,
        now: datetime | None = None,
        conn: Any = None,
        ignore_closed_pool: bool = False,
    ) -> bool:
        return drain_flag["active"]

    fire_due_mock = create_autospec(wakeup_fire_db.fire_due_slots, return_value=[])
    lapses_mock = create_autospec(wakeup_fire_db.claim_due_lapses, return_value=[])
    expire_mock = create_autospec(wakeup_fire_db.expire_due_wakeups, return_value=0)
    orders_mock = create_autospec(wakeup_fire_db.fire_order_wakeups, return_value=[])

    with (
        patch.object(drain_db, "is_backend_draining", create_autospec(drain_db.is_backend_draining, side_effect=_fake_draining)),
        patch.object(wakeup_fire_db, "fire_due_slots", fire_due_mock),
        patch.object(wakeup_fire_db, "claim_due_lapses", lapses_mock),
        patch.object(wakeup_fire_db, "expire_due_wakeups", expire_mock),
        patch.object(wakeup_fire_db, "fire_order_wakeups", orders_mock),
    ):
        await sweeper.sweep_once()
        assert fire_due_mock.call_count == 0
        assert lapses_mock.call_count == 0
        assert expire_mock.call_count == 0
        assert orders_mock.call_count == 0

        drain_flag["active"] = False
        await sweeper.sweep_once()
        assert fire_due_mock.call_count == 1
        assert lapses_mock.call_count == 1
        assert expire_mock.call_count == 1
        assert orders_mock.call_count == 1


# ---------------------------------------------------------------------------
# 4. Drain status 4-way automation counts, claimed-pending blocks idle, startup cleanup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_drain_status_4way_automation_split_and_claimed_pending_blocks_idle() -> None:
    t0 = datetime(2026, 11, 30, 14, 0, 0, tzinfo=timezone.utc)
    t_deadline = t0 + timedelta(minutes=15)
    t_now = t0 + timedelta(minutes=5)

    # Case A: claimed-pending execution ALONE must make idle=False and appear in in_progress_items
    conn_claimed, _ = _make_autospec_conn(
        [
            {
                "fetchone": {
                    "target": "default",
                    "draining": True,
                    "drain_id": "deploy-1",
                    "phase": "draining",
                    "started_at": t0,
                    "deadline_at": t_deadline,
                    "initiator": "deploy_main.sh",
                    "reason": "deploy abc123",
                    "updated_at": t0,
                    "db_now": t_now,
                }
            },
            {"fetchone": {"cnt": 0}},  # conversations
            {"fetchone": {"cnt": 0}},  # subagents
            {"fetchone": {"cnt": 2}},  # due_automations
            {"fetchone": {"claimed_pending_cnt": 1, "running_cnt": 0, "parked_cnt": 3}},
            {
                "fetchall": [
                    {
                        "id": "exec-pending-1",
                        "automation_id": "auto-claimed-1",
                        "thread_id": None,
                        "exec_status": "pending",
                        "user_display": "Alice",
                        "title": "Pre-Open Briefing",
                        "started_at": t0 + timedelta(minutes=4),
                    }
                ]
            },
        ]
    )

    status_a = await drain_db.get_drain_status(now=t_now, conn=conn_claimed)
    assert status_a["draining"] is True
    assert status_a["drain_id"] == "deploy-1"
    assert status_a["phase"] == "draining"
    assert status_a["due_automations"] == 2
    assert status_a["parked_automations"] == 3
    assert status_a["pending_automations"] == 5
    assert status_a["claimed_pending_automations"] == 1
    assert status_a["running_automations"] == 0
    assert status_a["active_automations"] == 1
    assert status_a["idle"] is False
    assert len(status_a["in_progress_items"]) == 1
    assert status_a["in_progress_items"][0]["kind"] == "automation"
    assert status_a["in_progress_items"][0]["status"] == "pending"
    assert status_a["in_progress_items"][0]["title"] == "Pre-Open Briefing"

    # Case B: due + parked ONLY (no claimed_pending, no running, no conv, no sub) -> idle=True
    conn_idle, _ = _make_autospec_conn(
        [
            {
                "fetchone": {
                    "target": "default",
                    "draining": True,
                    "drain_id": "deploy-1",
                    "phase": "draining",
                    "started_at": t0,
                    "deadline_at": t_deadline,
                    "initiator": "deploy_main.sh",
                    "reason": "deploy",
                    "updated_at": t0,
                    "db_now": t_now,
                }
            },
            {"fetchone": {"cnt": 0}},
            {"fetchone": {"cnt": 0}},
            {"fetchone": {"cnt": 5}},
            {"fetchone": {"claimed_pending_cnt": 0, "running_cnt": 0, "parked_cnt": 2}},
        ]
    )

    status_b = await drain_db.get_drain_status(now=t_now, conn=conn_idle)
    assert status_b["due_automations"] == 5
    assert status_b["parked_automations"] == 2
    assert status_b["pending_automations"] == 7
    assert status_b["claimed_pending_automations"] == 0
    assert status_b["running_automations"] == 0
    assert status_b["active_automations"] == 0
    assert status_b["idle"] is True
    assert status_b["in_progress_items"] == []


@pytest.mark.asyncio
async def test_clear_expired_drain_handles_expired_restarting_and_deploy_lock(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 11, 30, 15, 0, 0, tzinfo=timezone.utc)

    # Unlocked deploy lock file -> deploy-initiated rows are cleared in addition to expired & restarting
    lock_file = tmp_path / "deploy_main.lock"
    lock_file.write_text("")
    conn_unlocked, exec_unlocked = _make_autospec_conn(
        [
            {},  # advisory xact lock
            {"rowcount": 1},
        ]
    )
    cleared = await drain_db.clear_expired_drain(
        now=now,
        conn=conn_unlocked,
        deploy_lock_path=str(lock_file),
    )
    assert cleared == 1
    update_sql, update_params = exec_unlocked[1]
    assert "phase = 'restarting'" in update_sql
    assert "initiator LIKE %s" in update_sql
    assert update_params[0] == now

    # Held deploy lock file -> deploy-initiated phase='draining' row is NOT cleared (only expired or restarting)
    with open(lock_file, "a+") as held_fd:
        fcntl.flock(held_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            conn_locked, exec_locked = _make_autospec_conn([{}, {"rowcount": 0}])
            cleared_locked = await drain_db.clear_expired_drain(
                now=now,
                conn=conn_locked,
                deploy_lock_path=str(lock_file),
            )
            assert cleared_locked == 0
            locked_sql, _ = exec_locked[1]
            assert "phase = 'restarting'" in locked_sql
            assert "initiator LIKE %s" not in locked_sql
        finally:
            fcntl.flock(held_fd.fileno(), fcntl.LOCK_UN)

    # Missing table (before d066) returns 0 cleanly
    conn_missing, _ = _make_autospec_conn(
        [{}, {"raise": UndefinedTable("relation dalton_backend_drain does not exist")}]
    )
    assert await drain_db.clear_expired_drain(conn=conn_missing) == 0


def test_setup_lifespan_clears_expired_drain_before_starting_scheduler() -> None:
    setup_src = (REPO_ROOT / "src" / "server" / "app" / "setup.py").read_text(encoding="utf-8")
    idx_clear = setup_src.index("await clear_expired_drain(")
    idx_sched = setup_src.index("await automation_scheduler.start()")
    assert idx_clear < idx_sched


# ---------------------------------------------------------------------------
# 5. CLI start / mark-restarting / status / stop (drain_id, timeout, exit 3)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cli_start_mark_restarting_status_stop_and_missing_table() -> None:
    t0 = datetime(2026, 11, 30, 14, 0, 0, tzinfo=timezone.utc)
    t_deadline = t0 + timedelta(minutes=15)

    def _factory_for(responses: list[dict[str, Any]]):
        async def _open(_dsn: str | None):
            conn, _ = _make_autospec_conn(responses)
            return conn

        return _open

    # start with --drain-id and --timeout-seconds
    code, out, err = await drain_cli.run_cli_async(
        [
            "start",
            "--deadline-minutes",
            "15",
            "--drain-id",
            "deploy-20261130-1",
            "--reason",
            "release d11",
            "--initiator",
            "ops",
            "--timeout-seconds",
            "12",
        ],
        conn_factory=_factory_for(
            [
                {},  # advisory lock
                {
                    "fetchone": {
                        "target": "default",
                        "draining": True,
                        "drain_id": "deploy-20261130-1",
                        "phase": "draining",
                        "started_at": t0,
                        "deadline_at": t_deadline,
                        "initiator": "ops",
                        "reason": "release d11",
                        "updated_at": t0,
                        "db_now": t0,
                    }
                },
            ]
        ),
    )
    assert code == 0, err
    start_data = json.loads(out)
    assert start_data["draining"] is True
    assert start_data["drain_id"] == "deploy-20261130-1"
    assert start_data["phase"] == "draining"
    assert start_data["remaining_seconds"] == 900

    # mark-restarting
    code, out, err = await drain_cli.run_cli_async(
        ["mark-restarting", "--drain-id", "deploy-20261130-1"],
        conn_factory=_factory_for(
            [
                {},  # advisory lock
                {
                    "fetchone": {
                        "target": "default",
                        "draining": True,
                        "drain_id": "deploy-20261130-1",
                        "phase": "restarting",
                        "started_at": t0,
                        "deadline_at": t_deadline,
                        "initiator": "ops",
                        "reason": "release d11",
                        "updated_at": t0,
                        "db_now": t0,
                    }
                },
            ]
        ),
    )
    assert code == 0, err
    assert json.loads(out)["phase"] == "restarting"

    # stop with --drain-id
    code, out, err = await drain_cli.run_cli_async(
        ["stop", "--drain-id", "deploy-20261130-1"],
        conn_factory=_factory_for(
            [
                {},  # advisory lock
                {
                    "fetchone": {
                        "target": "default",
                        "draining": False,
                        "drain_id": "deploy-20261130-1",
                        "phase": "draining",
                        "started_at": t0,
                        "deadline_at": t_deadline,
                        "initiator": "ops",
                        "reason": "release d11",
                        "updated_at": t0,
                        "db_now": t0,
                    }
                },
            ]
        ),
    )
    assert code == 0, err
    assert json.loads(out)["draining"] is False

    # Missing table on start exits with code 3
    code, out, err = await drain_cli.run_cli_async(
        ["start", "--deadline-minutes", "15"],
        conn_factory=_factory_for(
            [{}, {"raise": UndefinedTable("relation dalton_backend_drain does not exist")}]
        ),
    )
    assert code == 3
    assert "dalton_backend_drain" in err
