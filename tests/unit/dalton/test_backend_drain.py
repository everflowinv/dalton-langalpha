"""Unit tests for Postgres-backed backend drain state, scheduler/monitor/wakeup/outbox gating, startup cleanup, and CLI."""

from __future__ import annotations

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
from src.dalton.autonomy import price_trigger as dalton_pt
from src.dalton.migrations.versions import d066_backend_drain as d066_mod
from src.dalton.services import automation_recycle
from src.server.database import automation as auto_db
from src.server.database import backend_drain as drain_db
from src.server.database import market_targets as mt_db
from src.server.database.runs import outbox as outbox_db
from src.server.database.wakeups import fire as wakeup_fire_db
from src.server.models.automation import (
    MarketType,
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
    assert "lease_expires_at TIMESTAMPTZ" in joined_up
    assert "heartbeat_at TIMESTAMPTZ" in joined_up
    assert "heartbeat_ttl_seconds INTEGER" in joined_up
    assert "CREATE TABLE IF NOT EXISTS dalton_drain_deferred_triggers" in joined_up
    assert any("DROP TABLE IF EXISTS dalton_drain_deferred_triggers" in s for s in down_sql)
    assert any("DROP TABLE IF EXISTS dalton_backend_drain" in s for s in down_sql)


# ---------------------------------------------------------------------------
# 2. Transactional drain check, lease vs wait deadline, blue/green targets
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_is_draining_in_txn_uses_advisory_lock_lease_and_heartbeat_predicate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_DRAIN_TARGET", "blue")
    conn, executed = _make_autospec_conn(
        [
            {},  # pg_advisory_xact_lock_shared('dalton_backend_drain:blue')
            {},  # pg_advisory_xact_lock_shared('dalton_backend_drain:default')
            {},  # SAVEPOINT
            {"fetchone": (1,)},
            {},  # RELEASE SAVEPOINT
        ]
    )

    result = await drain_db.is_draining_in_txn(conn, force_check=True)
    assert result is True

    lock_calls = [(sql, params) for sql, params in executed if "pg_advisory_xact_lock_shared" in sql]
    assert [p for _, p in lock_calls] == [
        ("dalton_backend_drain:blue",),
        ("dalton_backend_drain:default",),
    ]
    select_calls = [(sql, params) for sql, params in executed if "FROM dalton_backend_drain" in sql]
    assert len(select_calls) == 1
    assert "COALESCE(lease_expires_at, deadline_at)" in select_calls[0][0]
    assert "heartbeat_ttl_seconds" in select_calls[0][0]
    assert select_calls[0][1] == (["blue", "default"],)

    # UndefinedTable rolls back only the savepoint and returns False
    conn_missing, executed_missing = _make_autospec_conn(
        [
            {},
            {},
            {},
            {"raise": UndefinedTable("relation dalton_backend_drain does not exist")},
            {},
            {},
        ]
    )
    assert await drain_db.is_draining_in_txn(conn_missing, force_check=True) is False
    assert any("ROLLBACK TO SAVEPOINT dalton_backend_drain_chk" in s for s, _ in executed_missing)


def test_wait_deadline_and_lease_expiry_are_separate_during_restart_handoff() -> None:
    t0 = datetime(2026, 11, 30, 14, 0, 0, tzinfo=timezone.utc)
    row = {
        "target": "default",
        "draining": True,
        "drain_id": "deploy-1",
        "phase": "restarting",
        "started_at": t0,
        "deadline_at": t0 + timedelta(minutes=15),
        "lease_expires_at": t0 + timedelta(minutes=45),
        "heartbeat_at": t0 + timedelta(minutes=15),
        "heartbeat_ttl_seconds": 120,
        "initiator": "deploy_main.sh",
        "reason": "deploy",
        "updated_at": t0 + timedelta(minutes=15),
    }
    # At t0 + 16m: wait deadline elapsed (expired=True, remaining_seconds=0),
    # BUT lease_expires_at is still in the future -> draining stays True during restart handoff!
    after_wait = drain_db._format_drain_row(row, target="default", ref_now=t0 + timedelta(minutes=16))
    assert after_wait["expired"] is True
    assert after_wait["remaining_seconds"] == 0
    assert after_wait["lease_expired"] is False
    assert after_wait["draining"] is True

    # At t0 + 46m: safety cap lease_expires_at elapsed -> draining becomes False
    after_lease = drain_db._format_drain_row(row, target="default", ref_now=t0 + timedelta(minutes=46))
    assert after_lease["lease_expired"] is True
    assert after_lease["draining"] is False

    # Orphaned phase='draining' row with stale heartbeat -> heartbeat_stale=True, draining=False
    orphan = dict(row, phase="draining", heartbeat_at=t0 + timedelta(minutes=1))
    after_stale = drain_db._format_drain_row(orphan, target="default", ref_now=t0 + timedelta(minutes=4))
    assert after_stale["heartbeat_stale"] is True
    assert after_stale["draining"] is False


# ---------------------------------------------------------------------------
# 3. Dalton price-move automation gating (zero writes while draining)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dalton_price_move_zero_writes_while_draining_and_triggers_once_after() -> None:
    drain_flag = {"active": True}

    async def _fake_draining_txn(conn: Any, *, target: str | None = None, force_check: bool = False) -> bool:
        return drain_flag["active"]

    async def _fake_draining_svc(
        *,
        target: str | None = None,
        now: datetime | None = None,
        conn: Any = None,
        ignore_closed_pool: bool = False,
    ) -> bool:
        return drain_flag["active"]

    # 1. Direct DB-layer test: claim_dalton_price_move_firing does ZERO SQL writes while draining
    conn_drain, exec_drain = _make_autospec_conn([])
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _yield_conn():
        yield conn_drain

    with (
        patch("src.server.database.pool.get_db_connection", _yield_conn),
        patch.object(drain_db, "is_draining_in_txn", create_autospec(drain_db.is_draining_in_txn, side_effect=_fake_draining_txn)),
    ):
        exec_id, already = await dalton_pt.claim_dalton_price_move_firing(
            automation_id="11111111-1111-1111-1111-111111111111",
            user_id="user-1",
            symbol="NVDA",
            direction="down",
            trading_date_iso="2026-11-30",
            server_id="srv-1",
        )
    assert (exec_id, already) == (None, False)
    assert exec_drain == []  # Zero INSERT into dalton_price_move_firings or automation_executions!

    # 2. Service-layer test (WS & snapshot both flow into try_trigger_dalton_price_move):
    # while draining -> no Redis write, no claim call; after drain stops -> triggers once
    svc = PriceMonitorService()
    auto = {
        "automation_id": "11111111-1111-1111-1111-111111111111",
        "user_id": "user-1",
        "name": "NVDA Drop 4%",
        "trigger_type": "price",
        "metadata": {"dalton_price_move": True, "direction": "down"},
    }
    cfg = PriceTriggerConfig(
        symbol="NVDA",
        market=MarketType.STOCK,
        conditions=[
            PriceCondition(
                type=PriceConditionType.PCT_CHANGE_BELOW,
                value=4.0,
                reference="previous_close",
            )
        ],
        retrigger=RetriggerConfig(mode=RetriggerMode.RECURRING),
    )
    now = datetime(2026, 11, 30, 15, 0, tzinfo=timezone.utc)
    redis_set_mock = create_autospec(dalton_pt._set_day_lock_redis, return_value=None)
    claim_mock = create_autospec(
        dalton_pt.claim_dalton_price_move_firing,
        return_value=("exec-move-1", False),
    )
    sched_mock = create_autospec(AutomationScheduler, instance=True)
    sched_mock.server_id = "srv-1"

    with (
        patch.object(drain_db, "is_backend_draining", create_autospec(drain_db.is_backend_draining, side_effect=_fake_draining_svc)),
        patch.object(dalton_pt, "trading_session_date", create_autospec(dalton_pt.trading_session_date, return_value="2026-11-30")),
        patch.object(dalton_pt, "can_evaluate_automation", create_autospec(dalton_pt.can_evaluate_automation, return_value=True)),
        patch.object(dalton_pt, "classify_dalton_price_move", create_autospec(dalton_pt.classify_dalton_price_move, return_value="down")),
        patch.object(dalton_pt, "_redis_lock_exists", create_autospec(dalton_pt._redis_lock_exists, return_value=False)),
        patch.object(dalton_pt, "_set_day_lock_redis", redis_set_mock),
        patch.object(dalton_pt, "claim_dalton_price_move_firing", claim_mock),
        patch.object(AutomationScheduler, "get_instance", create_autospec(AutomationScheduler.get_instance, return_value=sched_mock)),
    ):
        # While draining -> returns False, zero claim calls, zero Redis writes
        fired_during_drain = await dalton_pt.try_trigger_dalton_price_move(svc, auto, cfg, 95.0, now)
        assert fired_during_drain is False
        assert claim_mock.call_count == 0
        assert redis_set_mock.call_count == 0
        assert sched_mock.dispatch.call_count == 0

        # Drain stopped -> claims once, writes Redis lock, dispatches once
        drain_flag["active"] = False
        fired_after = await dalton_pt.try_trigger_dalton_price_move(svc, auto, cfg, 95.0, now)
        assert fired_after is True
        assert claim_mock.call_count == 1
        assert redis_set_mock.call_count == 1
        assert sched_mock.dispatch.call_count == 1


# ---------------------------------------------------------------------------
# 4. Scheduler + deferred price replay, PriceMonitor, WakeupSweeper, Outbox
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scheduler_skips_while_draining_then_claims_due_and_replays_deferred_price_once() -> None:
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
    deferred_queue: list[dict[str, Any]] = [
        {
            "automation_id": "33333333-3333-3333-3333-333333333333",
            "_execution_id": "44444444-4444-4444-4444-444444444444",
            "trigger_type": "price",
        }
    ]
    dispatched: list[str] = []

    async def _fake_claim(now: datetime, server_id: str, limit: int = 10) -> list[dict[str, Any]]:
        claimed = list(due_queue)
        due_queue.clear()
        return claimed

    async def _fake_replay(*, server_id: str, limit: int = 20, conn: Any = None) -> list[dict[str, Any]]:
        replayed = list(deferred_queue)
        deferred_queue.clear()
        return replayed

    is_draining_mock = create_autospec(drain_db.is_backend_draining, side_effect=_fake_draining)
    claim_mock = create_autospec(auto_db.claim_due_automations, side_effect=_fake_claim)
    replay_mock = create_autospec(drain_db.claim_deferred_price_triggers, side_effect=_fake_replay)
    purge_mock = create_autospec(automation_recycle.purge_expired_automations_if_due, return_value=0)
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
        patch.object(drain_db, "claim_deferred_price_triggers", replay_mock),
        patch.object(automation_recycle, "purge_expired_automations_if_due", purge_mock),
        patch.object(scheduler, "_sweep_abandoned_firings", abandoned_mock),
        patch.object(automation_computer_wait, "sweep_parked", parked_mock),
        patch.object(capacity_retry, "sweep_capacity_parked", cap_parked_mock),
        patch.object(scheduler, "dispatch", dispatch_mock),
    ):
        await scheduler._poll_once()
        if scheduler._sweep_task is not None:
            await scheduler._sweep_task
            scheduler._sweep_task = None

        assert claim_mock.call_count == 0
        assert replay_mock.call_count == 0
        assert dispatched == []

        drain_flag["active"] = False
        await scheduler._poll_once()
        if scheduler._sweep_task is not None:
            await scheduler._sweep_task
            scheduler._sweep_task = None

        assert dispatched == [
            "22222222-2222-2222-2222-222222222222",
            "44444444-4444-4444-4444-444444444444",
        ]

        # Subsequent poll does not duplicate either execution
        await scheduler._poll_once()
        if scheduler._sweep_task is not None:
            await scheduler._sweep_task
            scheduler._sweep_task = None
        assert len(dispatched) == 2


@pytest.mark.asyncio
async def test_price_monitor_persists_deferred_price_hits_and_captures_targets_into_outbox() -> None:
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

    auto_row = {"automation_id": "auto-price-1", "name": "NVDA Alert"}
    price_cfg = PriceTriggerConfig(
        symbol="NVDA",
        conditions=[PriceCondition(type=PriceConditionType.PRICE_ABOVE, value=150.0)],
        retrigger=RetriggerConfig(mode=RetriggerMode.RECURRING, cooldown_seconds=14400),
    )
    acquire_mock = create_autospec(svc._acquire_lock, return_value=True)
    release_mock = create_autospec(svc._release_lock, return_value=None)
    record_deferred_mock = create_autospec(drain_db.record_deferred_price_trigger, return_value=True)
    claim_price_mock = create_autospec(auto_db.claim_price_firing, return_value="exec-price-1")
    fire_targets_mock = create_autospec(mt_db.fire_targets, return_value=[{"target_id": "tgt-1"}])
    claim_warn_mock = create_autospec(mt_db.claim_due_warnings, return_value=[])

    target_row = {
        "target_id": "tgt-1",
        "conversation_thread_id": "11111111-1111-1111-1111-111111111111",
        "symbol": "NVDA",
        "_listing": ("NVDA", "stock"),
    }
    svc._symbol_targets[("NVDA", "stock")] = [target_row]

    with (
        patch.object(drain_db, "is_backend_draining", create_autospec(drain_db.is_backend_draining, side_effect=_fake_draining)),
        patch.object(drain_db, "record_deferred_price_trigger", record_deferred_mock),
        patch.object(svc, "_acquire_lock", acquire_mock),
        patch.object(svc, "_release_lock", release_mock),
        patch.object(auto_db, "claim_price_firing", claim_price_mock),
        patch.object(mt_db, "fire_targets", fire_targets_mock),
        patch.object(mt_db, "claim_due_warnings", claim_warn_mock),
    ):
        # 1. Price automation hit during drain -> durably persisted without burning dedup lock
        await svc._try_trigger(auto_row, price_cfg, 155.0)
        assert acquire_mock.call_count == 0
        assert claim_price_mock.call_count == 0
        assert record_deferred_mock.call_count == 1
        assert record_deferred_mock.call_args.args == ("auto-price-1",)
        assert record_deferred_mock.call_args.kwargs["triggered_price"] == 155.0

        # 2. Market watch target hit during drain -> durably fired into hook_outbox (delivery held by outbox drain gate)
        await svc._fire_targets([target_row], 155.0, None)
        assert fire_targets_mock.call_count == 1

        # 3. Target expiry warnings remain paused during drain
        await svc._sweep_targets()
        assert claim_warn_mock.call_count == 0

        # 4. Race case: pre-check saw draining=False, lock acquired, drain flips on before claim -> persists deferred hit & releases lock
        drain_flag["active"] = False

        async def _claim_race(*_args: Any, **_kwargs: Any) -> None:
            drain_flag["active"] = True
            return None

        claim_price_mock.side_effect = _claim_race
        await svc._try_trigger(auto_row, price_cfg, 156.0)
        assert acquire_mock.call_count == 1
        assert release_mock.call_count == 1
        assert record_deferred_mock.call_count == 2


@pytest.mark.asyncio
async def test_wakeup_sweeper_captures_order_wakeups_while_pausing_slots_lapses_and_expiry() -> None:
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
    orders_mock = create_autospec(wakeup_fire_db.fire_order_wakeups, return_value=[{"wakeup_id": "w1"}])

    with (
        patch.object(drain_db, "is_backend_draining", create_autospec(drain_db.is_backend_draining, side_effect=_fake_draining)),
        patch.object(wakeup_fire_db, "fire_due_slots", fire_due_mock),
        patch.object(wakeup_fire_db, "claim_due_lapses", lapses_mock),
        patch.object(wakeup_fire_db, "expire_due_wakeups", expire_mock),
        patch.object(wakeup_fire_db, "fire_order_wakeups", orders_mock),
    ):
        counts_drain = await sweeper.sweep_once()
        # Timer slots, lapses, and expiry stay paused during drain; order fills are still captured into outbox
        assert fire_due_mock.call_count == 0
        assert lapses_mock.call_count == 0
        assert expire_mock.call_count == 0
        assert orders_mock.call_count == 1
        assert counts_drain["orders"] == 1

        drain_flag["active"] = False
        await sweeper.sweep_once()
        assert fire_due_mock.call_count == 1
        assert lapses_mock.call_count == 1
        assert expire_mock.call_count == 1
        assert orders_mock.call_count == 2


@pytest.mark.asyncio
async def test_outbox_claim_excludes_wakeup_and_market_target_while_draining() -> None:
    conn, executed = _make_autospec_conn([{"fetchall": []}])
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _yield_conn():
        yield conn

    with (
        patch.object(outbox_db.pool, "get_db_connection", _yield_conn),
        patch.object(drain_db, "is_draining_in_txn", create_autospec(drain_db.is_draining_in_txn, return_value=True)),
    ):
        jobs = await outbox_db.claim_outbox_jobs(limit=5, excluded_hook_types=["push"])
    assert jobs == []
    # First SQL query in claim_outbox_jobs passes excluded hook types as first param
    assert executed
    excluded_param = executed[0][1][0]
    assert set(excluded_param) == {"push", "wakeup", "market_target"}


# ---------------------------------------------------------------------------
# 5. Drain status counts (4-way automations + outbox notifications) & scoped startup cleanup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_drain_status_counts_claimed_outbox_notifications_and_4way_automations() -> None:
    t0 = datetime(2026, 11, 30, 14, 0, 0, tzinfo=timezone.utc)
    t_deadline = t0 + timedelta(minutes=15)
    t_lease = t0 + timedelta(minutes=45)
    t_now = t0 + timedelta(minutes=5)

    # Case A: claimed outbox notification ALONE must block idle and appear in in_progress_items
    conn_outbox, _ = _make_autospec_conn(
        [
            {
                "fetchone": {
                    "target": "default",
                    "draining": True,
                    "drain_id": "deploy-1",
                    "phase": "draining",
                    "started_at": t0,
                    "deadline_at": t_deadline,
                    "lease_expires_at": t_lease,
                    "heartbeat_at": t_now,
                    "heartbeat_ttl_seconds": 120,
                    "initiator": "deploy_main.sh",
                    "reason": "deploy",
                    "updated_at": t0,
                    "db_now": t_now,
                }
            },
            {"fetchone": {"cnt": 0}},  # conversations
            {"fetchone": {"cnt": 0}},  # subagents
            {"fetchone": {"cnt": 2}},  # due_automations
            {"fetchone": {"claimed_pending_cnt": 0, "running_cnt": 0, "parked_cnt": 1}},
            {"fetchone": {"claimed_cnt": 1, "pending_cnt": 3}},  # hook_outbox notifications
            {
                "fetchall": [
                    {
                        "id": "outbox-1",
                        "hook_type": "wakeup",
                        "thread_id": "thread-1",
                        "user_display": "Alice",
                        "title": "NVDA Alert Thread",
                        "started_at": t_now,
                    }
                ]
            },
        ]
    )

    status_a = await drain_db.get_drain_status(now=t_now, conn=conn_outbox)
    assert status_a["in_progress_outbox_notifications"] == 1
    assert status_a["pending_outbox_notifications"] == 3
    assert status_a["idle"] is False
    assert len(status_a["in_progress_items"]) == 1
    assert status_a["in_progress_items"][0]["kind"] == "outbox:wakeup"

    # Case B: due + parked automations + pending outbox notifications ONLY -> idle=True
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
                    "lease_expires_at": t_lease,
                    "heartbeat_at": t_now,
                    "heartbeat_ttl_seconds": 120,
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
            {"fetchone": {"claimed_cnt": 0, "pending_cnt": 4}},
        ]
    )
    status_b = await drain_db.get_drain_status(now=t_now, conn=conn_idle)
    assert status_b["pending_automations"] == 7
    assert status_b["pending_outbox_notifications"] == 4
    assert status_b["in_progress_outbox_notifications"] == 0
    assert status_b["idle"] is True
    assert status_b["in_progress_items"] == []


@pytest.mark.asyncio
async def test_clear_expired_drain_scopes_lock_and_update_to_own_slot_and_stale_heartbeat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_DRAIN_TARGET", "green")
    now = datetime(2026, 11, 30, 15, 0, 0, tzinfo=timezone.utc)
    conn, executed = _make_autospec_conn(
        [
            {},  # advisory lock default
            {},  # advisory lock green
            {"rowcount": 1},
        ]
    )
    cleared = await drain_db.clear_expired_drain(now=now, conn=conn)
    assert cleared == 1

    lock_params = [p for sql, p in executed if "pg_advisory_xact_lock" in sql]
    assert lock_params == [("dalton_backend_drain:default",), ("dalton_backend_drain:green",)]

    update_sql, update_params = executed[-1]
    assert "target = ANY(%s)" in update_sql
    assert "COALESCE(lease_expires_at, deadline_at)" in update_sql
    assert "heartbeat_ttl_seconds" in update_sql
    assert "phase = 'restarting'" in update_sql
    # Update target list matches locked target list identically (blue slot untouched!)
    assert update_params[0] == ["default", "green"]
    assert update_params[1] == now
    assert update_params[2] == now

    # Missing table returns 0 cleanly
    conn_missing, _ = _make_autospec_conn(
        [{}, {}, {"raise": UndefinedTable("relation dalton_backend_drain does not exist")}]
    )
    assert await drain_db.clear_expired_drain(conn=conn_missing) == 0


def test_setup_lifespan_clears_expired_drain_before_starting_scheduler() -> None:
    setup_src = (REPO_ROOT / "src" / "server" / "app" / "setup.py").read_text(encoding="utf-8")
    idx_clear = setup_src.index("await clear_expired_drain()")
    idx_sched = setup_src.index("await automation_scheduler.start()")
    assert idx_clear < idx_sched


# ---------------------------------------------------------------------------
# 6. CLI start / mark-restarting / status (--heartbeat-drain-id) / stop / exit 3
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cli_start_heartbeat_mark_restarting_status_stop_and_missing_table() -> None:
    t0 = datetime(2026, 11, 30, 14, 0, 0, tzinfo=timezone.utc)
    t_deadline = t0 + timedelta(minutes=15)
    t_lease = t0 + timedelta(minutes=45)

    def _factory_for(responses: list[dict[str, Any]]):
        async def _open(_dsn: str | None):
            conn, _ = _make_autospec_conn(responses)
            return conn

        return _open

    code, out, err = await drain_cli.run_cli_async(
        [
            "start",
            "--deadline-minutes",
            "15",
            "--lease-grace-minutes",
            "30",
            "--heartbeat-ttl-seconds",
            "120",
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
                        "lease_expires_at": t_lease,
                        "heartbeat_at": t0,
                        "heartbeat_ttl_seconds": 120,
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
    assert start_data["heartbeat_ttl_seconds"] == 120
    assert start_data["remaining_seconds"] == 900

    # status with --heartbeat-drain-id
    code, out, err = await drain_cli.run_cli_async(
        ["status", "--heartbeat-drain-id", "deploy-20261130-1"],
        conn_factory=_factory_for(
            [
                {"rowcount": 1},  # heartbeat UPDATE
                {
                    "fetchone": {
                        "target": "default",
                        "draining": True,
                        "drain_id": "deploy-20261130-1",
                        "phase": "draining",
                        "started_at": t0,
                        "deadline_at": t_deadline,
                        "lease_expires_at": t_lease,
                        "heartbeat_at": t0,
                        "heartbeat_ttl_seconds": 120,
                        "initiator": "ops",
                        "reason": "release d11",
                        "updated_at": t0,
                        "db_now": t0,
                    }
                },
                {"fetchone": {"cnt": 0}},
                {"fetchone": {"cnt": 0}},
                {"fetchone": {"cnt": 0}},
                {"fetchone": {"claimed_pending_cnt": 0, "running_cnt": 0, "parked_cnt": 0}},
                {"fetchone": {"claimed_cnt": 0, "pending_cnt": 0}},
            ]
        ),
    )
    assert code == 0, err
    assert json.loads(out)["idle"] is True

    # mark-restarting
    code, out, err = await drain_cli.run_cli_async(
        ["mark-restarting", "--drain-id", "deploy-20261130-1"],
        conn_factory=_factory_for(
            [
                {},
                {
                    "fetchone": {
                        "target": "default",
                        "draining": True,
                        "drain_id": "deploy-20261130-1",
                        "phase": "restarting",
                        "started_at": t0,
                        "deadline_at": t_deadline,
                        "lease_expires_at": t_lease,
                        "heartbeat_at": t0,
                        "heartbeat_ttl_seconds": 120,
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

    # stop
    code, out, err = await drain_cli.run_cli_async(
        ["stop", "--drain-id", "deploy-20261130-1"],
        conn_factory=_factory_for(
            [
                {},
                {
                    "fetchone": {
                        "target": "default",
                        "draining": False,
                        "drain_id": None,
                        "phase": "draining",
                        "started_at": None,
                        "deadline_at": None,
                        "lease_expires_at": None,
                        "heartbeat_at": None,
                        "heartbeat_ttl_seconds": None,
                        "initiator": None,
                        "reason": None,
                        "updated_at": t0,
                        "db_now": t0,
                    }
                },
            ]
        ),
    )
    assert code == 0, err
    assert json.loads(out)["draining"] is False

    # Missing table exits with code 3
    code, out, err = await drain_cli.run_cli_async(
        ["start", "--deadline-minutes", "15"],
        conn_factory=_factory_for(
            [{}, {"raise": UndefinedTable("relation dalton_backend_drain does not exist")}]
        ),
    )
    assert code == 3
    assert "dalton_backend_drain" in err
