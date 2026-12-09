"""Unit tests for same-day source-lag retry scheduling, structured lag gating, claim expiry,
deferred alert flushing, and waiting-for-source monitor serialization (lane 329)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import types
from typing import Any
from unittest.mock import create_autospec
from zoneinfo import ZoneInfo

import pandas as pd
import psycopg
import pytest

from scripts.dalton.monitor_feeds.pm_cockpit import collect as pm_collect
from src.dalton.data_jobs import scheduler as sched_mod
from src.dalton.data_jobs.container_runner import (
    build_container_create_config,
    build_path_map,
)
from src.dalton.data_jobs.manifest import load_data_task_manifest
from src.dalton.monitors import data_job_registry, service as monitor_service
from src.dalton.monitors.models import MonitorRecord

CN_TZ = ZoneInfo("Asia/Shanghai")


def _make_autospec_db(cursor_side_effects: list[dict[str, Any]] | None = None):
    """Create autospecced psycopg AsyncConnection and AsyncCursor with step playback."""
    conn = create_autospec(psycopg.AsyncConnection, instance=True)
    conn.closed = False
    steps = list(cursor_side_effects or [])
    state: dict[str, Any] = {"executed": [], "tx_commits": 0, "tx_rollbacks": 0}

    @asynccontextmanager
    async def _transaction():
        try:
            yield
        except Exception:
            state["tx_rollbacks"] += 1
            raise
        else:
            state["tx_commits"] += 1

    conn.transaction.side_effect = _transaction

    @asynccontextmanager
    async def _cursor_ctx(*, binary: bool = False, row_factory: Any = None):
        cur = create_autospec(psycopg.AsyncCursor, instance=True)
        current_step: dict[str, Any] = {}

        async def _execute(
            query: Any,
            params: Any = None,
            *,
            prepare: bool | None = None,
            binary: bool | None = None,
        ):
            nonlocal current_step
            if "pg_advisory_xact_lock_shared" in str(query):
                cur.rowcount = 1
                current_step = {}
                return
            state["executed"].append((str(query), params))
            current_step = steps.pop(0) if steps else {}
            cur.rowcount = current_step.get("rowcount", 1)
            if current_step.get("error") is not None:
                raise current_step["error"]

        async def _fetchone():
            return current_step.get("fetchone", None)

        async def _fetchall():
            return current_step.get("fetchall", [])

        cur.execute.side_effect = _execute
        cur.fetchone.side_effect = _fetchone
        cur.fetchall.side_effect = _fetchall
        yield cur

    conn.cursor.side_effect = _cursor_ctx
    return conn, state


def _pm_def_row() -> dict[str, Any]:
    return {
        "job_key": "pm-market-state",
        "cron_expr": "15 17 * * 1-5",
        "timezone": "America/New_York",
        "timeout_seconds": 2400,
        "enabled": True,
        "paused_by_user": False,
        "runner": "container",
        "deleted_at": None,
    }


def _structured_lag_detail(
    frozen_dir: Path | None = None,
    *,
    target_trade_date: str = "2026-12-08",
    source_lag_only: bool = True,
    failure_categories: list[str] | None = None,
    cn_err: str | None = None,
) -> dict[str, Any]:
    err_text = cn_err or (
        "申万行业行情未更新（上次成功：2026-12-08 06:15:00 北京时间，"
        f"原因：hist 801010: 申万行业日线滞后（最新 2026-12-07，目标 {target_trade_date}））"
    )
    return {
        "frozen_dir": str(frozen_dir) if frozen_dir is not None else "/tmp/frozen",
        "last_error": err_text,
        "source_lag_only": source_lag_only,
        "source_lag_target_trade_date": target_trade_date,
        "panels": {
            "pm-market-state": {"status": "published", "published_seq": 10},
            "cn-sector-rotation": {
                "status": "failed",
                "error": err_text,
                "source_lag_only": source_lag_only,
                "failure_categories": failure_categories or (["sw_hist_lag"] if source_lag_only else ["sw_hist_fetch_error"]),
                "target_trade_date": target_trade_date,
            },
        },
    }


def _make_cn_cfg() -> dict[str, Any]:
    return {
        "l2_cn": {
            "levels": ["first"],
            "min_constituents": 5,
            "benchmark_code": "000300",
            "benchmark_label": "CSI300",
            "valuation_start": "2026-11-01",
        }
    }


def _make_sw_ak(
    *,
    codes: list[str],
    bench_dates: list[str],
    hist_by_code: dict[str, Any],
) -> Any:
    first_df = pd.DataFrame(
        [
            {
                "行业代码": f"{c}.SI",
                "行业名称": f"行业{c}",
                "成份个数": 10,
                "TTM(滚动)市盈率": 15.0,
                "市净率": 1.8,
                "静态股息率": 2.0,
            }
            for c in codes
        ]
    )
    bench_df = pd.DataFrame({"date": bench_dates, "close": [4000.0] * len(bench_dates)})

    def _index_hist_sw(symbol: str, period: str = "day") -> pd.DataFrame:
        spec = hist_by_code[symbol]
        if isinstance(spec, Exception):
            raise spec
        return pd.DataFrame(
            {
                "日期": spec,
                "收盘": [100.0] * len(spec),
                "成交额": [1e9] * len(spec),
            }
        )

    ak = types.SimpleNamespace(
        stock_zh_index_daily_tx=lambda symbol: bench_df.copy(),
        stock_zh_index_daily_em=lambda symbol: bench_df.copy(),
        sw_index_first_info=lambda: first_df.copy(),
        index_hist_sw=_index_hist_sw,
    )
    return ak


def test_manifest_configures_source_lag_retry_only_for_pm_market_state() -> None:
    manifest = load_data_task_manifest()
    by_key = manifest.by_job_key()

    pm = by_key["pm-market-state"]
    assert pm.task_code == "T84"
    assert pm.source_lag_retry_crons == ["30 12 * * *", "30 18 * * *"]
    assert pm.source_lag_retry_timezone == "Asia/Shanghai"
    assert pm.effective_source_lag_retry_timezone == "Asia/Shanghai"

    for entry in manifest.tasks:
        if entry.job_key != "pm-market-state":
            assert entry.source_lag_retry_crons == []


# ---------------------------------------------------------------------------
# Item 1: Retry pins the morning run's target trade date (06:15 -> 16:00 arrives -> 18:30 succeeds!)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_item1_evening_retry_pins_morning_target_date_and_succeeds_without_alert(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """06:15 target=2026-12-08 -> 16:00 Shenwan publishes 12-08 -> 18:30 retry STILL queries 12-08
    via pinned DALTON_SOURCE_LAG_TARGET_DATE -> fetch_cn succeeds and publish emits NO alert."""
    monkeypatch.setenv("DALTON_ARTIFACT_PUBLISHING_ENABLED", "1")
    monkeypatch.setenv("DALTON_CAP_DATA_JOBS", "1")
    monkeypatch.setattr(pm_collect.time, "sleep", lambda _s: None)

    # Normal morning run (06:15 CST on 2026-12-09, no env var) resolves target = 2026-12-08
    monkeypatch.delenv(pm_collect.SOURCE_LAG_TARGET_DATE_ENV, raising=False)
    assert pm_collect._resolve_cn_closed_trade_date(
        now=datetime(2026, 12, 9, 6, 15, tzinfo=CN_TZ)
    ) == date(2026, 12, 8)

    # 1. Enqueue 18:30 CST retry from a morning lag run targeting 2026-12-08 -> persists target date
    morning_detail = _structured_lag_detail(target_trade_date="2026-12-08", source_lag_only=True)
    evening_slot_utc = datetime(2026, 12, 9, 18, 30, tzinfo=CN_TZ).astimezone(timezone.utc)
    conn_enq, state_enq = _make_autospec_db(
        [
            {"fetchall": [_pm_def_row()]},
            {"fetchone": _pm_def_row()},
            {
                "fetchone": {
                    "run_id": "11111111-1111-4111-8111-111111111111",
                    "status": "succeeded",
                    "monitor_publish_status": "partial_failed",
                    "monitor_publish_detail": json.dumps(morning_detail, ensure_ascii=False),
                }
            },
            {"rowcount": 1, "fetchone": {"run_id": "22222222-2222-4222-8222-222222222222"}},
        ]
    )
    enqueued = await sched_mod.enqueue_due_cron_tasks(conn_enq, now_utc=evening_slot_utc)
    assert enqueued == ["22222222-2222-4222-8222-222222222222"]
    insert_params = state_enq["executed"][3][1]
    assert insert_params["triggered_by_user_id"] == sched_mod.SOURCE_LAG_RETRY_TRIGGERED_BY
    seeded_detail = json.loads(insert_params["monitor_publish_detail"])
    assert seeded_detail["source_lag_target_trade_date"] == "2026-12-08"

    # 2. Claiming that queued retry populates extra_env with DALTON_SOURCE_LAG_TARGET_DATE=2026-12-08
    conn_claim, _ = _make_autospec_db(
        [
            {"fetchone": {"slot_id": 1, "generation": 1, "slot_state": "idle", "active_run_id": None, "active_job_key": None}},
            {"fetchall": []},  # expire_low_memory_runs
            {
                "fetchall": [
                    {
                        "run_id": "22222222-2222-4222-8222-222222222222",
                        "job_key": "pm-market-state",
                        "trigger_source": "cron",
                        "triggered_by_user_id": sched_mod.SOURCE_LAG_RETRY_TRIGGERED_BY,
                        "scheduled_slot_utc": evening_slot_utc,
                        "deadline_utc": evening_slot_utc + timedelta(seconds=2400),
                        "low_mem_since_utc": None,
                        "monitor_publish_detail": seeded_detail,
                        "enabled": True,
                        "paused_by_user": False,
                        "runner": "container",
                        "command_argv": ["/app/.venv/bin/python", "/app/scripts/dalton/monitor_feeds/pm_cockpit/run.py"],
                        "workdir": "/workspace",
                        "timeout_seconds": 2400,
                        "no_output_timeout_seconds": 1800,
                        "required_secrets": [],
                        "notify_enabled": False,
                        "timezone": "America/New_York",
                        "deleted_at": None,
                    }
                ]
            },
            {"rowcount": 1, "fetchone": {"generation": 2}},  # UPDATE slot
            {"fetchone": {"enabled": True, "paused_by_user": False, "deleted_at": None}},  # SELECT def FOR SHARE
            {"rowcount": 1},  # UPDATE run SET status = 'starting'
        ]
    )
    claimed = await sched_mod.claim_next_queued_run(
        conn_claim, now_utc=evening_slot_utc, available_memory_mb=4096
    )
    assert claimed is not None
    assert claimed.extra_env == {sched_mod.SOURCE_LAG_TARGET_DATE_ENV: "2026-12-08"}

    # Container config injects DALTON_SOURCE_LAG_TARGET_DATE=2026-12-08
    cfg = build_container_create_config(
        job_key=claimed.job_key,
        run_id=claimed.run_id,
        generation=claimed.generation,
        command_argv=claimed.command_argv,
        extra_env=claimed.extra_env,
        path_map=build_path_map(host_var_dir=tmp_path / "h", backend_var_dir=tmp_path / "b"),
    )
    assert "DALTON_SOURCE_LAG_TARGET_DATE=2026-12-08" in cfg["Env"]

    # 3. Inside the container at 18:30 CST (after 15:00 A-share close!), Shenwan has 12-08 (not yet 12-09).
    #    Because DALTON_SOURCE_LAG_TARGET_DATE=2026-12-08 is set, fetch_cn targets 2026-12-08 and SUCCEEDS!
    monkeypatch.setenv(pm_collect.SOURCE_LAG_TARGET_DATE_ENV, "2026-12-08")
    evening_cn_now = datetime(2026, 12, 9, 18, 30, tzinfo=CN_TZ)
    ak_arrived_1208 = _make_sw_ak(
        codes=["801010", "801020"],
        bench_dates=["2026-12-07", "2026-12-08", "2026-12-09"],
        hist_by_code={
            "801010": ["2026-12-07", "2026-12-08"],
            "801020": ["2026-12-07", "2026-12-08"],
        },
    )
    res_cn = pm_collect.fetch_cn(
        _make_cn_cfg(),
        raw_dir=tmp_path / "raw_1830",
        ak_module=ak_arrived_1208,
        now=evening_cn_now,
    )
    assert res_cn["ok"] is True
    assert res_cn["target_trade_date"] == "2026-12-08"
    assert res_cn["last_date"] == "2026-12-08"

    # 4. Publishing the succeeded 18:30 retry emits ZERO ops alert
    frozen_dir = tmp_path / "frozen"
    frozen_dir.mkdir(parents=True)
    monkeypatch.setattr(
        monitor_service,
        "republish_data_job_monitor",
        create_autospec(
            monitor_service.republish_data_job_monitor,
            return_value={
                "status": "published",
                "cut": True,
                "error": None,
                "panel_results": {
                    "pm-market-state": {"status": "unchanged", "published_seq": 10},
                    "cn-sector-rotation": {"status": "published", "published_seq": 11},
                },
            },
        ),
    )
    settle_spy = create_autospec(sched_mod.settle_monitor_publish_run_tx, return_value=True)
    alert_spy = create_autospec(sched_mod._emit_monitor_publish_ops_alert, return_value=True)
    monkeypatch.setattr(sched_mod, "settle_monitor_publish_run_tx", settle_spy)
    monkeypatch.setattr(sched_mod, "_emit_monitor_publish_ops_alert", alert_spy)

    claimed_pub = sched_mod.ClaimedMonitorPublishRun(
        run_id="22222222-2222-4222-8222-222222222222",
        job_key="pm-market-state",
        status="succeeded",
        failure_reason=None,
        scheduled_slot_utc=evening_slot_utc,
        completed_at=evening_slot_utc,
        attempts=1,
        claim_epoch=1,
        detail={"frozen_dir": str(frozen_dir), "panels": {"pm-market-state": {"status": "pending"}, "cn-sector-rotation": {"status": "pending"}}},
    )
    conn_pub, _ = _make_autospec_db([])
    st = await sched_mod.execute_claimed_monitor_publish(
        conn_pub,
        claimed_pub,
        path_map=build_path_map(host_var_dir=tmp_path / "h", backend_var_dir=tmp_path / "b"),
        now_utc=evening_slot_utc,
    )
    assert st == "published"
    alert_spy.assert_not_awaited()


# ---------------------------------------------------------------------------
# Item 2: Full structured source_lag_only — 3 lags + 4th timeout (truncated!) -> immediate alert
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_item2_three_lags_plus_fourth_timeout_sets_source_lag_only_false_and_alerts_immediately(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """First 3 codes lag (filling truncated errors[:3]), 4th code times out ->
    source_lag_only MUST be False, and scheduler alerts immediately without deferring."""
    monkeypatch.setenv("DALTON_ARTIFACT_PUBLISHING_ENABLED", "1")
    monkeypatch.setenv("DALTON_CAP_DATA_JOBS", "1")
    monkeypatch.setattr(pm_collect.time, "sleep", lambda _s: None)
    monkeypatch.delenv(pm_collect.SOURCE_LAG_TARGET_DATE_ENV, raising=False)

    ak_mixed = _make_sw_ak(
        codes=["801010", "801020", "801030", "801040"],
        bench_dates=["2026-12-07", "2026-12-08"],
        hist_by_code={
            "801010": ["2026-12-07"],  # lag #1
            "801020": ["2026-12-07"],  # lag #2
            "801030": ["2026-12-07"],  # lag #3
            "801040": TimeoutError("akshare read timed out"),  # error #4 (truncated from reason!)
        },
    )
    res_cn = pm_collect.fetch_cn(
        _make_cn_cfg(),
        raw_dir=tmp_path / "raw_mixed",
        ak_module=ak_mixed,
        as_of_date=date(2026, 12, 8),
    )
    assert res_cn["ok"] is False
    # Truncated display reason only mentions the first 3 lags (no timeout text!)
    assert "timed out" not in (res_cn["error"] or "")
    assert "滞后" in (res_cn["error"] or "")
    # Structured result captures the full error list -> source_lag_only MUST be False!
    assert res_cn["source_lag_only"] is False
    assert "sw_hist_fetch_error" in res_cn["failure_categories"]
    assert "sw_hist_lag" in res_cn["failure_categories"]
    assert res_cn["source_status"]["source_lag_only"] is False

    # Write status.json and verify inspect_binding_source_health propagates source_lag_only=False
    status_path = tmp_path / "state" / "monitor-feeds" / "pm_cockpit" / "status.json"
    status_path.parent.mkdir(parents=True, exist_ok=True)
    status_path.write_text(
        json.dumps(
            {
                "sources": {
                    "cn": res_cn["source_status"],
                    "cn_valuation": {"ok": True, "stale": False, "label": "申万行业估值"},
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    cn_binding = data_job_registry.get_registered_monitor_binding_by_slug(
        "pm-market-state", "cn-sector-rotation"
    )
    assert cn_binding is not None
    health = data_job_registry.inspect_binding_source_health(tmp_path, cn_binding)
    assert health["ok"] is False
    assert health["source_lag_only"] is False
    assert "sw_hist_fetch_error" in health["failure_categories"]

    # Scheduler MUST emit alert immediately at 06:21 CST (even though display text says '滞后')
    frozen_dir = tmp_path / "frozen"
    frozen_dir.mkdir(parents=True)
    monkeypatch.setattr(
        monitor_service,
        "republish_data_job_monitor",
        create_autospec(
            monitor_service.republish_data_job_monitor,
            return_value={
                "status": "partial_failed",
                "cut": False,
                "error": health["error"],
                "panel_results": {
                    "pm-market-state": {"status": "published", "published_seq": 10},
                    "cn-sector-rotation": {
                        "status": "failed",
                        "error": health["error"],
                        "source_lag_only": False,
                        "failure_categories": health["failure_categories"],
                        "target_trade_date": "2026-12-08",
                    },
                },
            },
        ),
    )
    settle_spy = create_autospec(sched_mod.settle_monitor_publish_run_tx, return_value=True)
    alert_spy = create_autospec(sched_mod._emit_monitor_publish_ops_alert, return_value=True)
    monkeypatch.setattr(sched_mod, "settle_monitor_publish_run_tx", settle_spy)
    monkeypatch.setattr(sched_mod, "_emit_monitor_publish_ops_alert", alert_spy)

    morning_slot_utc = datetime(2026, 12, 9, 6, 15, tzinfo=CN_TZ).astimezone(timezone.utc)
    morning_now_utc = datetime(2026, 12, 9, 6, 21, tzinfo=CN_TZ).astimezone(timezone.utc)
    claimed = sched_mod.ClaimedMonitorPublishRun(
        run_id="33333333-3333-4333-8333-333333333333",
        job_key="pm-market-state",
        status="succeeded",
        failure_reason=None,
        scheduled_slot_utc=morning_slot_utc,
        completed_at=morning_slot_utc,
        attempts=sched_mod.MAX_MONITOR_PUBLISH_ATTEMPTS,
        claim_epoch=3,
        detail={"frozen_dir": str(frozen_dir), "panels": {"pm-market-state": {"status": "published"}, "cn-sector-rotation": {"status": "pending"}}},
    )
    conn_pub, _ = _make_autospec_db([])
    st = await sched_mod.execute_claimed_monitor_publish(
        conn_pub,
        claimed,
        path_map=build_path_map(host_var_dir=tmp_path / "h", backend_var_dir=tmp_path / "b"),
        now_utc=morning_now_utc,
    )
    assert st == "partial_failed"
    alert_spy.assert_awaited_once()
    assert "已当天补跑" not in alert_spy.await_args.kwargs["detail_text"]


# ---------------------------------------------------------------------------
# Item 3: Only Shenwan industry daily & valuation daily lag count (NOT CSI300 or US)
# ---------------------------------------------------------------------------


def test_item3_only_shenwan_daily_and_valuation_lag_count_as_source_lag_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CSI 300 benchmark lag and US lag MUST set source_lag_only=False (immediate alert)."""
    monkeypatch.setattr(pm_collect.time, "sleep", lambda _s: None)
    monkeypatch.delenv(pm_collect.SOURCE_LAG_TARGET_DATE_ENV, raising=False)

    # 1. Pure Shenwan industry daily lag (benchmark up to date!) -> source_lag_only=True
    ak_sw_lag = _make_sw_ak(
        codes=["801010"],
        bench_dates=["2026-12-07", "2026-12-08"],
        hist_by_code={"801010": ["2026-12-07"]},
    )
    res_sw_only = pm_collect.fetch_cn(
        _make_cn_cfg(),
        raw_dir=tmp_path / "raw_sw_only",
        ak_module=ak_sw_lag,
        as_of_date=date(2026, 12, 8),
    )
    assert res_sw_only["source_lag_only"] is True
    assert res_sw_only["failure_categories"] == ["sw_hist_lag"]

    # 2. CSI 300 benchmark lags (even if Shenwan industry is fresh or lagging) -> source_lag_only=False!
    ak_bench_lag = _make_sw_ak(
        codes=["801010"],
        bench_dates=["2026-12-07"],  # CSI 300 lags target 2026-12-08!
        hist_by_code={"801010": ["2026-12-07", "2026-12-08"]},
    )
    res_bench_lag = pm_collect.fetch_cn(
        _make_cn_cfg(),
        raw_dir=tmp_path / "raw_bench_lag",
        ak_module=ak_bench_lag,
        as_of_date=date(2026, 12, 8),
    )
    assert res_bench_lag["ok"] is False
    assert res_bench_lag["source_lag_only"] is False
    assert "benchmark_error" in res_bench_lag["failure_categories"]

    # 3. US lag -> source_lag_only=False!
    us_cfg = {
        "l1_us": {"benchmark": "SPY", "components": [{"num": "SPY"}]},
        "l2_us": {"benchmark": "SPY", "groups": {"core": {"SPY": "S&P 500"}}},
    }
    us_dates = pd.bdate_range("2026-08-01", "2026-12-07")
    fake_yf = types.SimpleNamespace(
        download=lambda *a, **kw: pd.DataFrame({"Adj Close": [500.0] * len(us_dates)}, index=us_dates)
    )
    res_us_lag = pm_collect.fetch_us(
        us_cfg,
        raw_dir=tmp_path / "raw_us_lag",
        yf_module=fake_yf,
        as_of_date=date(2026, 12, 8),
    )
    assert res_us_lag["ok"] is False
    assert res_us_lag["source_lag_only"] is False
    assert res_us_lag["source_status"]["source_lag_only"] is False
    assert "us_lag" in res_us_lag["failure_categories"]


# ---------------------------------------------------------------------------
# Item 4: Deferred alerts ALWAYS fire after last retry window (missed / low-mem / query error)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_item4_flush_expired_source_lag_alerts_covers_missed_window_and_query_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """1) Missed retry window / low-memory skip flushes deferred alert with '当天补跑未能执行'.
    2) DB error when counting retries writes '补跑后仍未发布' (NEVER '0 次').
    3) Same-day success resolves deferred row with ZERO alert."""
    monkeypatch.setenv("DALTON_ARTIFACT_PUBLISHING_ENABLED", "1")
    monkeypatch.setenv("DALTON_CAP_DATA_JOBS", "1")

    morning_slot_utc = datetime(2026, 12, 9, 6, 15, tzinfo=CN_TZ).astimezone(timezone.utc)
    last_retry_utc = datetime(2026, 12, 9, 18, 30, tzinfo=CN_TZ).astimezone(timezone.utc)
    after_window_utc = datetime(2026, 12, 9, 19, 0, tzinfo=CN_TZ).astimezone(timezone.utc)
    deferred_detail = {
        **_structured_lag_detail(),
        "source_lag_alert_deferred": True,
        "source_lag_alert_sent": False,
        "source_lag_waiting": True,
        "source_lag_last_retry_utc": last_retry_utc.isoformat(),
    }

    alert_spy = create_autospec(sched_mod._emit_monitor_publish_ops_alert, return_value=True)
    clear_spy = create_autospec(monitor_service.clear_data_job_monitors_waiting_for_source, return_value=None)
    monkeypatch.setattr(sched_mod, "_emit_monitor_publish_ops_alert", alert_spy)
    monkeypatch.setattr(monitor_service, "clear_data_job_monitors_waiting_for_source", clear_spy)

    # Case A: 12:30 missed, 18:30 skipped for low memory -> 19:00 flush fires alert ("补跑未能执行")
    conn_flush, _ = _make_autospec_db(
        [
            {
                "fetchall": [
                    {
                        "run_id": "aaaa1111-1111-4111-8111-111111111111",
                        "job_key": "pm-market-state",
                        "scheduled_slot_utc": morning_slot_utc,
                        "completed_at": morning_slot_utc,
                        "monitor_publish_detail": deferred_detail,
                    }
                ]
            },
            {
                "fetchall": [
                    {
                        "run_id": "aaaa1111-1111-4111-8111-111111111111",
                        "status": "succeeded",
                        "triggered_by_user_id": None,
                        "monitor_publish_status": "partial_failed",
                        "monitor_publish_detail": deferred_detail,
                        "scheduled_slot_utc": morning_slot_utc,
                    },
                    {
                        "run_id": "bbbb2222-2222-4222-8222-222222222222",
                        "status": "skipped_low_memory",
                        "triggered_by_user_id": sched_mod.SOURCE_LAG_RETRY_TRIGGERED_BY,
                        "monitor_publish_status": "not_applicable",
                        "monitor_publish_detail": {},
                        "scheduled_slot_utc": last_retry_utc,
                    },
                ]
            },
            {"rowcount": 1},  # UPDATE claim alert lease
            {"rowcount": 1},  # UPDATE mark source_lag_alert_sent = True after emit succeeds
        ]
    )
    flushed = await sched_mod.flush_expired_source_lag_alerts(conn_flush, now_utc=after_window_utc)
    assert flushed == ["aaaa1111-1111-4111-8111-111111111111"]
    clear_spy.assert_awaited_once()
    alert_spy.assert_awaited_once()
    assert "补跑未能执行" in alert_spy.await_args.kwargs["detail_text"]

    # Case B: Same-day retry succeeded -> resolves deferred row without alerting
    alert_spy.reset_mock()
    conn_ok, state_ok = _make_autospec_db(
        [
            {
                "fetchall": [
                    {
                        "run_id": "aaaa1111-1111-4111-8111-111111111111",
                        "job_key": "pm-market-state",
                        "scheduled_slot_utc": morning_slot_utc,
                        "completed_at": morning_slot_utc,
                        "monitor_publish_detail": deferred_detail,
                    }
                ]
            },
            {
                "fetchall": [
                    {
                        "run_id": "cccc3333-3333-4333-8333-333333333333",
                        "status": "succeeded",
                        "triggered_by_user_id": sched_mod.SOURCE_LAG_RETRY_TRIGGERED_BY,
                        "monitor_publish_status": "published",
                        "monitor_publish_detail": {},
                        "scheduled_slot_utc": last_retry_utc,
                    }
                ]
            },
            {"rowcount": 1},  # UPDATE mark source_lag_resolved = True
        ]
    )
    assert await sched_mod.flush_expired_source_lag_alerts(conn_ok, now_utc=after_window_utc) == []
    alert_spy.assert_not_awaited()
    assert "source_lag_resolved" in state_ok["executed"][2][1]["detail"]

    # Case C: Retry count DB query fails during final execute_claimed_monitor_publish -> '补跑后仍未发布' (NOT '0 次')
    alert_spy.reset_mock()
    frozen_dir = tmp_path / "frozen_err"
    frozen_dir.mkdir(parents=True)
    lag_detail = _structured_lag_detail(frozen_dir)
    cn_err = lag_detail["panels"]["cn-sector-rotation"]["error"]
    monkeypatch.setattr(
        monitor_service,
        "republish_data_job_monitor",
        create_autospec(
            monitor_service.republish_data_job_monitor,
            return_value={
                "status": "partial_failed",
                "cut": False,
                "error": cn_err,
                "panel_results": lag_detail["panels"],
            },
        ),
    )
    monkeypatch.setattr(
        sched_mod,
        "settle_monitor_publish_run_tx",
        create_autospec(sched_mod.settle_monitor_publish_run_tx, return_value=True),
    )
    conn_count_fail, _ = _make_autospec_db([{"error": RuntimeError("db blip")}])
    claimed_last = sched_mod.ClaimedMonitorPublishRun(
        run_id="dddd4444-4444-4444-8444-444444444444",
        job_key="pm-market-state",
        status="succeeded",
        failure_reason=None,
        scheduled_slot_utc=last_retry_utc,
        completed_at=after_window_utc,
        attempts=sched_mod.MAX_MONITOR_PUBLISH_ATTEMPTS,
        claim_epoch=3,
        detail={"frozen_dir": str(frozen_dir), "panels": {"pm-market-state": {"status": "unchanged"}, "cn-sector-rotation": {"status": "pending"}}},
    )
    await sched_mod.execute_claimed_monitor_publish(
        conn_count_fail,
        claimed_last,
        path_map=build_path_map(host_var_dir=tmp_path / "h", backend_var_dir=tmp_path / "b"),
        now_utc=after_window_utc,
    )
    alert_spy.assert_awaited_once()
    msg = alert_spy.await_args.kwargs["detail_text"]
    assert "补跑后仍未发布" in msg
    assert "0 次" not in msg


# ---------------------------------------------------------------------------
# Item 5: In-transaction claim deadline guard prevents cross-day retry start & flushes alert
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_item5_claim_rejects_expired_source_lag_retry_in_tx_and_flushes_alert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a queued source-lag retry expires before/during claim (e.g. across midnight),
    the in-tx UPDATE affects 0 rows, rolls back the slot, cancels with 'source_lag_retry_expired',
    and flushes the deferred alert."""
    evening_slot_utc = datetime(2026, 12, 9, 18, 30, tzinfo=CN_TZ).astimezone(timezone.utc)
    deadline_utc = evening_slot_utc + timedelta(seconds=2400)  # 19:10 CST
    next_day_utc = datetime(2026, 12, 10, 0, 5, tzinfo=CN_TZ).astimezone(timezone.utc)

    flush_spy = create_autospec(sched_mod.flush_expired_source_lag_alerts, return_value=["orig-run"])
    monkeypatch.setattr(sched_mod, "flush_expired_source_lag_alerts", flush_spy)

    # Case 1: Pre-claim expired across midnight -> cancelled and flushed, NEVER claimed
    conn_pre, state_pre = _make_autospec_db(
        [
            {"fetchone": {"slot_id": 1, "generation": 1, "slot_state": "idle", "active_run_id": None, "active_job_key": None}},
            {"fetchall": []},  # expire_low_memory_runs
            {
                "fetchall": [
                    {
                        "run_id": "eeee5555-5555-4555-8555-555555555555",
                        "job_key": "pm-market-state",
                        "trigger_source": "cron",
                        "triggered_by_user_id": sched_mod.SOURCE_LAG_RETRY_TRIGGERED_BY,
                        "scheduled_slot_utc": evening_slot_utc,
                        "deadline_utc": deadline_utc,
                        "low_mem_since_utc": None,
                        "monitor_publish_detail": {"source_lag_target_trade_date": "2026-12-08"},
                        "enabled": True,
                        "paused_by_user": False,
                        "runner": "container",
                        "command_argv": ["python", "run.py"],
                        "workdir": "/workspace",
                        "timeout_seconds": 2400,
                        "no_output_timeout_seconds": 1800,
                        "required_secrets": [],
                        "notify_enabled": False,
                        "timezone": "America/New_York",
                        "deleted_at": None,
                    }
                ]
            },
            {"rowcount": 1},  # UPDATE status = 'cancelled', failure_reason = 'source_lag_retry_expired'
        ]
    )
    claimed_pre = await sched_mod.claim_next_queued_run(
        conn_pre, now_utc=next_day_utc, available_memory_mb=4096
    )
    assert claimed_pre is None
    assert any("source_lag_retry_expired" in sql for sql, _ in state_pre["executed"])
    flush_spy.assert_awaited_once()
    assert flush_spy.await_args.kwargs["job_key"] == "pm-market-state"

    # Case 2: In-transaction deadline guard (rowcount=0 on UPDATE ... status='starting')
    # passes pre-claim check and expires INSIDE the claim transaction -> rolls back slot,
    # marks 'source_lag_retry_expired', and flushes deferred alert!
    flush_spy.reset_mock()
    # Set deadline 2s in the past relative to real wall clock, but pass pre-claim via clock progression:
    real_now = datetime.now(timezone.utc)
    tx_dl = real_now - timedelta(seconds=2)
    tx_slot = tx_dl - timedelta(seconds=2400)
    pre_check_tick = [0]
    orig_coerce = sched_mod._coerce_utc_datetime

    def _advancing_coerce(val: Any) -> datetime | None:
        dt = orig_coerce(val)
        # First call is pre-claim deadline check -> appear 5s in the future so pre-claim passes
        if val is tx_dl and pre_check_tick[0] == 0:
            pre_check_tick[0] += 1
            return real_now + timedelta(seconds=5)
        return dt

    monkeypatch.setattr(sched_mod, "_coerce_utc_datetime", _advancing_coerce)
    conn_tx, state_tx = _make_autospec_db(
        [
            {"fetchone": {"slot_id": 1, "generation": 1, "slot_state": "idle", "active_run_id": None, "active_job_key": None}},
            {"fetchall": []},
            {
                "fetchall": [
                    {
                        "run_id": "ffff6666-6666-4666-8666-666666666666",
                        "job_key": "pm-market-state",
                        "trigger_source": "cron",
                        "triggered_by_user_id": sched_mod.SOURCE_LAG_RETRY_TRIGGERED_BY,
                        "scheduled_slot_utc": tx_slot,
                        "deadline_utc": tx_dl,
                        "low_mem_since_utc": None,
                        "monitor_publish_detail": {"source_lag_target_trade_date": "2026-12-08"},
                        "enabled": True,
                        "paused_by_user": False,
                        "runner": "container",
                        "command_argv": ["python", "run.py"],
                        "workdir": "/workspace",
                        "timeout_seconds": 2400,
                        "no_output_timeout_seconds": 1800,
                        "required_secrets": [],
                        "notify_enabled": False,
                        "timezone": "America/New_York",
                        "deleted_at": None,
                    }
                ]
            },
            {"rowcount": 1, "fetchone": {"generation": 2}},  # UPDATE slot
            {"fetchone": {"enabled": True, "paused_by_user": False, "deleted_at": None}},  # SELECT def FOR SHARE
            {"rowcount": 0},  # UPDATE runs returns 0 rows due to clock_timestamp() < r.deadline_utc guard -> rollback!
            {"rowcount": 1},  # _cancel_expired_source_lag_retry UPDATE
        ]
    )
    claimed_tx = await sched_mod.claim_next_queued_run(
        conn_tx, now_utc=None, available_memory_mb=4096
    )
    assert claimed_tx is None
    assert state_tx["tx_rollbacks"] == 1
    update_sql, update_params = state_tx["executed"][5]
    assert "source_lag_retry_user" in update_sql
    assert "clock_timestamp() < r.deadline_utc" in update_sql
    assert "NOW() < r.deadline_utc" not in update_sql
    assert update_params["source_lag_retry_user"] == sched_mod.SOURCE_LAG_RETRY_TRIGGERED_BY
    assert any("source_lag_retry_expired" in sql for sql, _ in state_tx["executed"])
    flush_spy.assert_awaited_once()
    assert flush_spy.await_args.kwargs["job_key"] == "pm-market-state"


# ---------------------------------------------------------------------------
# Item 6 (backend): serialize_monitor exposes source_lag_waiting & next retry time
# ---------------------------------------------------------------------------


def test_item6_serialize_monitor_exposes_waiting_for_source_fields() -> None:
    now_dt = datetime(2026, 12, 9, 0, 0, tzinfo=timezone.utc)
    waiting_rec = MonitorRecord(
        monitor_id="mon-cn",
        slug="cn-sector-rotation",
        artifact_id="art-cn",
        owner_user_id="system",
        title="A股申万行业强弱与估值",
        category="cn",
        sort_order=35,
        visibility="company",
        published_seq=5,
        keep_updated=True,
        source_kind="data_job",
        source_ref="pm-market-state",
        acl_revision=1,
        created_at=now_dt,
        updated_at=now_dt,
        last_publish_error="等待数据源（将于 12:30 自动补跑）：申万行业日线滞后",
        last_publish_failed_at=now_dt,
    )
    ser = monitor_service.serialize_monitor(waiting_rec)
    assert ser["source_lag_waiting"] is True
    assert ser["source_lag_next_retry_time"] == "12:30"
    assert ser["has_recent_publish_issue"] is False

    failed_rec = MonitorRecord(
        monitor_id="mon-cn",
        slug="cn-sector-rotation",
        artifact_id="art-cn",
        owner_user_id="system",
        title="A股申万行业强弱与估值",
        category="cn",
        sort_order=35,
        visibility="company",
        published_seq=5,
        keep_updated=True,
        source_kind="data_job",
        source_ref="pm-market-state",
        acl_revision=1,
        created_at=now_dt,
        updated_at=now_dt,
        last_publish_error="HTTP 502 Bad Gateway",
        last_publish_failed_at=now_dt,
    )
    ser_fail = monitor_service.serialize_monitor(failed_rec)
    assert ser_fail["source_lag_waiting"] is False
    assert ser_fail["source_lag_next_retry_time"] is None
    assert ser_fail["has_recent_publish_issue"] is True


@pytest.mark.asyncio
async def test_already_succeeded_today_skips_retry() -> None:
    """When today's latest run already published/unchanged, retry does NOT run."""
    noon_slot_utc = datetime(2026, 12, 9, 12, 30, tzinfo=CN_TZ).astimezone(timezone.utc)
    conn_ok, state_ok = _make_autospec_db(
        [
            {"fetchall": [_pm_def_row()]},
            {"fetchone": _pm_def_row()},
            {
                "fetchone": {
                    "run_id": "66666666-6666-4666-8666-666666666666",
                    "status": "succeeded",
                    "monitor_publish_status": "published",
                    "monitor_publish_detail": {},
                }
            },
        ]
    )
    assert await sched_mod.enqueue_due_cron_tasks(conn_ok, now_utc=noon_slot_utc) == []
    assert not any("INSERT INTO dalton_data_task_runs" in sql for sql, _ in state_ok["executed"])


# ---------------------------------------------------------------------------
# Round 3 fixes (codex round-2 review): 4 minimal regression tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r3_1_deferred_alert_send_first_releases_lease_on_gateway_failure_and_retries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """1) flush_expired_source_lag_alerts: gateway failure releases claim lease and keeps
    source_lag_alert_sent=False so next tick retries and succeeds.
    2) execute_claimed_monitor_publish: gateway failure on final retry leaves source_lag_alert_sent=False."""
    monkeypatch.setenv("DALTON_ARTIFACT_PUBLISHING_ENABLED", "1")
    monkeypatch.setenv("DALTON_CAP_DATA_JOBS", "1")

    morning_slot_utc = datetime(2026, 12, 9, 6, 15, tzinfo=CN_TZ).astimezone(timezone.utc)
    last_retry_utc = datetime(2026, 12, 9, 18, 30, tzinfo=CN_TZ).astimezone(timezone.utc)
    after_window_utc = datetime(2026, 12, 9, 19, 0, tzinfo=CN_TZ).astimezone(timezone.utc)
    deferred_detail = {
        **_structured_lag_detail(),
        "source_lag_panels": ["cn-sector-rotation"],
        "source_lag_alert_deferred": True,
        "source_lag_alert_sent": False,
        "source_lag_waiting": True,
        "source_lag_last_retry_utc": last_retry_utc.isoformat(),
    }

    # First attempt: gateway returns False -> lease released, NOT marked sent!
    orig_emit = sched_mod._emit_monitor_publish_ops_alert
    alert_fail_spy = create_autospec(orig_emit, return_value=False)
    clear_spy = create_autospec(monitor_service.clear_data_job_monitors_waiting_for_source, return_value=None)
    monkeypatch.setattr(sched_mod, "_emit_monitor_publish_ops_alert", alert_fail_spy)
    monkeypatch.setattr(monitor_service, "clear_data_job_monitors_waiting_for_source", clear_spy)

    conn_fail, state_fail = _make_autospec_db(
        [
            {
                "fetchall": [
                    {
                        "run_id": "1111aaaa-1111-4111-8111-111111111111",
                        "job_key": "pm-market-state",
                        "scheduled_slot_utc": morning_slot_utc,
                        "completed_at": morning_slot_utc,
                        "monitor_publish_detail": deferred_detail,
                    }
                ]
            },
            {
                "fetchall": [
                    {
                        "run_id": "1111aaaa-1111-4111-8111-111111111111",
                        "status": "succeeded",
                        "triggered_by_user_id": None,
                        "monitor_publish_status": "partial_failed",
                        "monitor_publish_detail": deferred_detail,
                        "scheduled_slot_utc": morning_slot_utc,
                    }
                ]
            },
            {"rowcount": 1},  # claim lease
            {"rowcount": 1},  # release lease on failure
        ]
    )
    assert await sched_mod.flush_expired_source_lag_alerts(conn_fail, now_utc=after_window_utc) == []
    alert_fail_spy.assert_awaited_once()
    clear_spy.assert_not_awaited()
    claim_detail = json.loads(state_fail["executed"][2][1]["detail"])
    assert claim_detail["source_lag_alert_claiming_token"]
    assert claim_detail["source_lag_alert_lease_expires_utc"]
    released_detail = json.loads(state_fail["executed"][3][1]["detail"])
    assert released_detail["source_lag_alert_sent"] is False
    assert "source_lag_alert_claiming_token" not in released_detail

    # Second attempt (next tick): gateway returns True -> marked source_lag_alert_sent=True!
    alert_ok_spy = create_autospec(orig_emit, return_value=True)
    monkeypatch.setattr(sched_mod, "_emit_monitor_publish_ops_alert", alert_ok_spy)
    conn_ok, state_ok = _make_autospec_db(
        [
            {
                "fetchall": [
                    {
                        "run_id": "1111aaaa-1111-4111-8111-111111111111",
                        "job_key": "pm-market-state",
                        "scheduled_slot_utc": morning_slot_utc,
                        "completed_at": morning_slot_utc,
                        "monitor_publish_detail": released_detail,
                    }
                ]
            },
            {
                "fetchall": [
                    {
                        "run_id": "1111aaaa-1111-4111-8111-111111111111",
                        "status": "succeeded",
                        "triggered_by_user_id": None,
                        "monitor_publish_status": "partial_failed",
                        "monitor_publish_detail": released_detail,
                        "scheduled_slot_utc": morning_slot_utc,
                    }
                ]
            },
            {"rowcount": 1},  # claim lease
            {"rowcount": 1},  # mark sent
        ]
    )
    assert await sched_mod.flush_expired_source_lag_alerts(conn_ok, now_utc=after_window_utc) == [
        "1111aaaa-1111-4111-8111-111111111111"
    ]
    final_detail = json.loads(state_ok["executed"][3][1]["detail"])
    assert final_detail["source_lag_alert_sent"] is True
    clear_spy.assert_awaited_once()

    # Final retry in execute_claimed_monitor_publish when gateway fails -> stays unsent!
    frozen_dir = tmp_path / "frozen_gw_fail"
    frozen_dir.mkdir(parents=True)
    lag_detail = _structured_lag_detail(frozen_dir)
    cn_err = lag_detail["panels"]["cn-sector-rotation"]["error"]
    monkeypatch.setattr(
        monitor_service,
        "republish_data_job_monitor",
        create_autospec(
            monitor_service.republish_data_job_monitor,
            return_value={
                "status": "partial_failed",
                "cut": False,
                "error": cn_err,
                "panel_results": lag_detail["panels"],
            },
        ),
    )
    settle_spy = create_autospec(sched_mod.settle_monitor_publish_run_tx, return_value=True)
    monkeypatch.setattr(sched_mod, "settle_monitor_publish_run_tx", settle_spy)
    monkeypatch.setattr(
        sched_mod,
        "_emit_monitor_publish_ops_alert",
        create_autospec(orig_emit, return_value=False),
    )
    conn_final, state_final = _make_autospec_db([{"fetchone": {"cnt": 2}}])
    claimed_last = sched_mod.ClaimedMonitorPublishRun(
        run_id="2222bbbb-2222-4222-8222-222222222222",
        job_key="pm-market-state",
        status="succeeded",
        failure_reason=None,
        scheduled_slot_utc=last_retry_utc,
        completed_at=after_window_utc,
        attempts=sched_mod.MAX_MONITOR_PUBLISH_ATTEMPTS,
        claim_epoch=3,
        detail={"frozen_dir": str(frozen_dir), "panels": {"pm-market-state": {"status": "unchanged"}, "cn-sector-rotation": {"status": "pending"}}},
    )
    await sched_mod.execute_claimed_monitor_publish(
        conn_final,
        claimed_last,
        path_map=build_path_map(host_var_dir=tmp_path / "h", backend_var_dir=tmp_path / "b"),
        now_utc=after_window_utc,
    )
    settled_d = settle_spy.await_args.kwargs["detail"]
    assert settled_d["source_lag_alert_deferred"] is True
    assert settled_d["source_lag_alert_sent"] is False
    # No post-emit UPDATE setting source_lag_alert_sent=True
    assert len(state_final["executed"]) == 1


@pytest.mark.asyncio
async def test_r3_2_panel_level_resolution_skips_bogus_and_duplicate_shenwan_alerts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Case A: Evening retry publishes CN panel while US panel fails (partial_failed) ->
    morning CN deferred row resolves without firing bogus Shenwan alert.
    Case B: Evening retry fails CN panel with non-lag error and immediate alert succeeds ->
    morning CN deferred row resolves without duplicate alert."""
    morning_slot_utc = datetime(2026, 12, 9, 6, 15, tzinfo=CN_TZ).astimezone(timezone.utc)
    last_retry_utc = datetime(2026, 12, 9, 18, 30, tzinfo=CN_TZ).astimezone(timezone.utc)
    after_window_utc = datetime(2026, 12, 9, 19, 0, tzinfo=CN_TZ).astimezone(timezone.utc)
    morning_detail = {
        **_structured_lag_detail(),
        "source_lag_panels": ["cn-sector-rotation"],
        "source_lag_alert_deferred": True,
        "source_lag_alert_sent": False,
        "source_lag_waiting": True,
        "source_lag_last_retry_utc": last_retry_utc.isoformat(),
    }

    alert_spy = create_autospec(sched_mod._emit_monitor_publish_ops_alert, return_value=True)
    monkeypatch.setattr(sched_mod, "_emit_monitor_publish_ops_alert", alert_spy)

    # Case A: Evening retry -> CN published, US failed (whole run is partial_failed!)
    conn_us_fail, state_us_fail = _make_autospec_db(
        [
            {
                "fetchall": [
                    {
                        "run_id": "aaaa0001-1111-4111-8111-111111111111",
                        "job_key": "pm-market-state",
                        "scheduled_slot_utc": morning_slot_utc,
                        "completed_at": morning_slot_utc,
                        "monitor_publish_detail": morning_detail,
                    }
                ]
            },
            {
                "fetchall": [
                    {
                        "run_id": "aaaa0002-2222-4222-8222-222222222222",
                        "status": "succeeded",
                        "triggered_by_user_id": sched_mod.SOURCE_LAG_RETRY_TRIGGERED_BY,
                        "monitor_publish_status": "partial_failed",
                        "monitor_publish_detail": {
                            "ops_alert_sent": True,
                            "ops_alert_sent_panels": ["pm-market-state"],
                            "panels": {
                                "pm-market-state": {"status": "failed", "error": "yfinance timeout", "source_lag_only": False},
                                "cn-sector-rotation": {"status": "published", "published_seq": 11},
                            },
                        },
                        "scheduled_slot_utc": last_retry_utc,
                    }
                ]
            },
            {"rowcount": 1},  # mark morning row resolved
        ]
    )
    assert await sched_mod.flush_expired_source_lag_alerts(conn_us_fail, now_utc=after_window_utc) == []
    alert_spy.assert_not_awaited()
    assert json.loads(state_us_fail["executed"][2][1]["detail"])["source_lag_resolved"] is True

    # Case B: Evening retry -> CN had non-lag error and immediate alert ALREADY succeeded
    conn_cn_nonlag, state_cn_nonlag = _make_autospec_db(
        [
            {
                "fetchall": [
                    {
                        "run_id": "aaaa0001-1111-4111-8111-111111111111",
                        "job_key": "pm-market-state",
                        "scheduled_slot_utc": morning_slot_utc,
                        "completed_at": morning_slot_utc,
                        "monitor_publish_detail": morning_detail,
                    }
                ]
            },
            {
                "fetchall": [
                    {
                        "run_id": "aaaa0003-3333-4333-8333-333333333333",
                        "status": "succeeded",
                        "triggered_by_user_id": sched_mod.SOURCE_LAG_RETRY_TRIGGERED_BY,
                        "monitor_publish_status": "partial_failed",
                        "monitor_publish_detail": {
                            "ops_alert_sent": True,
                            "ops_alert_sent_panels": ["cn-sector-rotation"],
                            "panels": {
                                "pm-market-state": {"status": "unchanged", "published_seq": 10},
                                "cn-sector-rotation": {"status": "failed", "error": "HTTP 500", "source_lag_only": False},
                            },
                        },
                        "scheduled_slot_utc": last_retry_utc,
                    }
                ]
            },
            {"rowcount": 1},  # mark morning row resolved
        ]
    )
    assert await sched_mod.flush_expired_source_lag_alerts(conn_cn_nonlag, now_utc=after_window_utc) == []
    alert_spy.assert_not_awaited()
    assert json.loads(state_cn_nonlag["executed"][2][1]["detail"])["source_lag_resolved"] is True


def test_r3_3_cn_valuation_daily_does_not_short_circuit_on_l1_lag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When L1 valuation lags (12-07 < 12-08) AND L2 valuation raises TimeoutError,
    fetch_cn_valuation MUST still fetch L2 and classify source_lag_only=False."""
    monkeypatch.setattr(pm_collect.time, "sleep", lambda _s: None)
    monkeypatch.delenv(pm_collect.SOURCE_LAG_TARGET_DATE_ENV, raising=False)

    called_syms: list[str] = []
    l1_lag_df = pd.DataFrame(
        [{"指数代码": "801010.SI", "发布日期": "2026-12-07", "市盈率": 15.0, "市净率": 1.8, "股息率": 2.0}]
    )
    weekly_ok_df = pd.DataFrame(
        [{"指数代码": "801010.SI", "发布日期": "2026-12-04", "市盈率": 15.0, "市净率": 1.8, "股息率": 2.0}]
    )

    def _daily_sw(symbol: str, start_date: str, end_date: str) -> pd.DataFrame:
        called_syms.append(symbol)
        if symbol == "一级行业":
            return l1_lag_df.copy()
        raise TimeoutError("L2 valuation gateway timeout")

    fake_ak = types.SimpleNamespace(
        index_analysis_week_month_sw=lambda symbol="week": pd.DataFrame({"date": ["2026-12-04"]}),
        index_analysis_weekly_sw=lambda symbol, date: weekly_ok_df.copy(),
        index_analysis_daily_sw=_daily_sw,
    )
    cfg = {"l2_cn": {"valuation_start": "2026-12-01"}}
    res = pm_collect.fetch_cn_valuation(
        cfg,
        raw_dir=tmp_path / "raw_val_mixed",
        ak_module=fake_ak,
        as_of_date=date(2026, 12, 8),
    )
    assert called_syms == ["一级行业", "二级行业"]
    assert res["ok"] is False
    assert res["source_lag_only"] is False
    assert "sw_val_daily_error" in res["failure_categories"]

    # Contrast: when BOTH L1 and L2 purely lag (and weekly is clean) -> source_lag_only=True
    called_syms.clear()
    fake_ak_pure_lag = types.SimpleNamespace(
        index_analysis_week_month_sw=lambda symbol="week": pd.DataFrame({"date": ["2026-12-04"]}),
        index_analysis_weekly_sw=lambda symbol, date: weekly_ok_df.copy(),
        index_analysis_daily_sw=lambda symbol, start_date, end_date: (
            called_syms.append(symbol) or l1_lag_df.copy()
        ),
    )
    res_lag = pm_collect.fetch_cn_valuation(
        cfg,
        raw_dir=tmp_path / "raw_val_pure_lag",
        ak_module=fake_ak_pure_lag,
        as_of_date=date(2026, 12, 8),
    )
    assert called_syms == ["一级行业", "二级行业"]
    assert res_lag["ok"] is False
    assert res_lag["source_lag_only"] is True
    assert res_lag["failure_categories"] == ["sw_val_daily_lag"]


# ---------------------------------------------------------------------------
# Round 4: Whole-run failure on monitor-publish data jobs emits alert / defers pure Shenwan lag
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r4_whole_run_failure_with_non_lag_panel_emits_monitor_publish_alert_immediately(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both panels fail (US non-lag error + CN lag, exit code 1) -> evaluate_task_run sets
    source_lag_only=False and execute_claimed_monitor_publish emits monitor_publish_failed immediately."""
    from src.dalton.data_jobs.evaluators import TaskEvaluationContext, evaluate_task_run

    monkeypatch.setenv("DALTON_ARTIFACT_PUBLISHING_ENABLED", "1")
    monkeypatch.setenv("DALTON_CAP_DATA_JOBS", "1")

    failure_summary = (
        "美股行情：数据未更新（上次成功：2026-12-08，原因：yfinance 超时）；"
        "申万行业行情：数据未更新（上次成功：2026-12-08，原因：申万行业日线滞后）"
    )
    stdout_doc = {
        "ok": False,
        "publish_ok": False,
        "failure_summary": failure_summary,
        "panels": {
            "pm-market-state": {"ok": False},
            "cn-sector-rotation": {"ok": False},
        },
        "sources": {
            "us": {"ok": False, "stale": True, "source_lag_only": False},
            "cn": {
                "ok": False,
                "stale": True,
                "source_lag_only": True,
                "target_trade_date": "2026-12-08",
            },
            "cn_valuation": {
                "ok": False,
                "stale": True,
                "source_lag_only": True,
                "target_trade_date": "2026-12-08",
            },
        },
        "overall": {
            "ok": False,
            "stale": True,
            "stale_sources": ["us", "cn", "cn_valuation"],
            "reason": failure_summary,
        },
    }
    eval_res = evaluate_task_run(
        TaskEvaluationContext(
            job_key="pm-market-state",
            exit_code=1,
            stdout=json.dumps(stdout_doc, ensure_ascii=False) + "\n",
        )
    )
    assert eval_res.status == "failed"
    assert eval_res.details["source_lag_only"] is False

    maybe_pub_spy = create_autospec(
        monitor_service.maybe_publish_data_job_monitor, return_value=None
    )
    settle_spy = create_autospec(sched_mod.settle_monitor_publish_run_tx, return_value=True)
    alert_spy = create_autospec(sched_mod._emit_monitor_publish_ops_alert, return_value=True)
    monkeypatch.setattr(monitor_service, "maybe_publish_data_job_monitor", maybe_pub_spy)
    monkeypatch.setattr(sched_mod, "settle_monitor_publish_run_tx", settle_spy)
    monkeypatch.setattr(sched_mod, "_emit_monitor_publish_ops_alert", alert_spy)

    morning_slot_utc = datetime(2026, 12, 9, 6, 15, tzinfo=CN_TZ).astimezone(timezone.utc)
    morning_now_utc = datetime(2026, 12, 9, 6, 21, tzinfo=CN_TZ).astimezone(timezone.utc)
    claimed_failed = sched_mod.ClaimedMonitorPublishRun(
        run_id="99990001-1111-4111-8111-111111111111",
        job_key="pm-market-state",
        status="failed",
        failure_reason=eval_res.failure_reason,
        scheduled_slot_utc=morning_slot_utc,
        completed_at=morning_now_utc,
        attempts=1,
        claim_epoch=1,
        detail={
            "terminal_status": "failed",
            "failure_reason": eval_res.failure_reason,
            "panels": {
                "pm-market-state": {"status": "pending"},
                "cn-sector-rotation": {"status": "pending"},
            },
        },
    )
    conn_pub, _ = _make_autospec_db([{"rowcount": 1}])
    st = await sched_mod.execute_claimed_monitor_publish(
        conn_pub,
        claimed_failed,
        path_map=build_path_map(host_var_dir=tmp_path / "h", backend_var_dir=tmp_path / "b"),
        now_utc=morning_now_utc,
    )
    assert st == "failed"
    maybe_pub_spy.assert_awaited_once()
    assert settle_spy.await_args.kwargs["next_status"] == "failed"
    alert_spy.assert_awaited_once()
    assert alert_spy.await_args.kwargs["status"] == "failed"
    assert "yfinance 超时" in alert_spy.await_args.kwargs["detail_text"]


@pytest.mark.asyncio
async def test_r4_whole_run_failure_pure_shenwan_lag_defers_alert_and_schedules_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Whole-run exit-code-1 failure caused ONLY by Shenwan late publish -> defers alert,
    marks waiting status, and enqueues the 12:30 CST retry with pinned target trade date."""
    from src.dalton.data_jobs.evaluators import TaskEvaluationContext, evaluate_task_run

    monkeypatch.setenv("DALTON_ARTIFACT_PUBLISHING_ENABLED", "1")
    monkeypatch.setenv("DALTON_CAP_DATA_JOBS", "1")

    lag_summary = "申万行业行情：数据未更新（上次成功：2026-12-08，原因：hist 801010: 申万行业日线滞后）"
    stdout_doc = {
        "ok": False,
        "publish_ok": False,
        "failure_summary": lag_summary,
        "panels": {
            "cn-sector-rotation": {"ok": False},
        },
        "sources": {
            "cn": {
                "ok": False,
                "stale": True,
                "source_lag_only": True,
                "target_trade_date": "2026-12-08",
            },
            "cn_valuation": {
                "ok": False,
                "stale": True,
                "source_lag_only": True,
                "target_trade_date": "2026-12-08",
            },
            "pm_compute": {"ok": True, "stale": False},
            "pm_render": {"ok": True, "stale": False},
        },
        "overall": {
            "ok": False,
            "stale": True,
            "stale_sources": ["cn", "cn_valuation"],
            "reason": lag_summary,
        },
    }
    eval_res = evaluate_task_run(
        TaskEvaluationContext(
            job_key="pm-market-state",
            exit_code=1,
            stdout=json.dumps(stdout_doc, ensure_ascii=False) + "\n",
        )
    )
    assert eval_res.status == "failed"
    assert eval_res.details["source_lag_only"] is True
    assert eval_res.details["source_lag_target_trade_date"] == "2026-12-08"
    assert eval_res.details["source_lag_panels"] == ["cn-sector-rotation"]

    maybe_pub_spy = create_autospec(
        monitor_service.maybe_publish_data_job_monitor, return_value=None
    )
    waiting_spy = create_autospec(
        monitor_service.mark_data_job_monitors_waiting_for_source, return_value=None
    )
    settle_spy = create_autospec(sched_mod.settle_monitor_publish_run_tx, return_value=True)
    alert_spy = create_autospec(sched_mod._emit_monitor_publish_ops_alert, return_value=True)
    monkeypatch.setattr(monitor_service, "maybe_publish_data_job_monitor", maybe_pub_spy)
    monkeypatch.setattr(monitor_service, "mark_data_job_monitors_waiting_for_source", waiting_spy)
    monkeypatch.setattr(sched_mod, "settle_monitor_publish_run_tx", settle_spy)
    monkeypatch.setattr(sched_mod, "_emit_monitor_publish_ops_alert", alert_spy)

    morning_slot_utc = datetime(2026, 12, 9, 6, 15, tzinfo=CN_TZ).astimezone(timezone.utc)
    morning_now_utc = datetime(2026, 12, 9, 6, 21, tzinfo=CN_TZ).astimezone(timezone.utc)
    claimed_lag_failed = sched_mod.ClaimedMonitorPublishRun(
        run_id="99990002-2222-4222-8222-222222222222",
        job_key="pm-market-state",
        status="failed",
        failure_reason=eval_res.failure_reason,
        scheduled_slot_utc=morning_slot_utc,
        completed_at=morning_now_utc,
        attempts=1,
        claim_epoch=1,
        detail={
            "terminal_status": "failed",
            "failure_reason": eval_res.failure_reason,
            "source_lag_only": True,
            "source_lag_target_trade_date": "2026-12-08",
            "source_lag_panels": ["cn-sector-rotation"],
            "panels": {
                "pm-market-state": {"status": "pending"},
                "cn-sector-rotation": {"status": "pending"},
            },
        },
    )
    conn_pub, _ = _make_autospec_db([])
    st = await sched_mod.execute_claimed_monitor_publish(
        conn_pub,
        claimed_lag_failed,
        path_map=build_path_map(host_var_dir=tmp_path / "h", backend_var_dir=tmp_path / "b"),
        now_utc=morning_now_utc,
    )
    assert st == "failed"
    alert_spy.assert_not_awaited()
    waiting_spy.assert_awaited_once()
    assert waiting_spy.await_args.kwargs["next_retry_label"] == "12:30"
    settled_detail = settle_spy.await_args.kwargs["detail"]
    assert settled_detail["source_lag_alert_deferred"] is True
    assert settled_detail["source_lag_waiting"] is True
    assert settled_detail["source_lag_target_trade_date"] == "2026-12-08"

    # At 12:30 CST, enqueue_due_cron_tasks sees today's latest whole-run lag failure and queues retry!
    noon_slot_utc = datetime(2026, 12, 9, 12, 30, tzinfo=CN_TZ).astimezone(timezone.utc)
    conn_enq, state_enq = _make_autospec_db(
        [
            {"fetchall": [_pm_def_row()]},
            {"fetchone": _pm_def_row()},
            {
                "fetchone": {
                    "run_id": claimed_lag_failed.run_id,
                    "status": "failed",
                    "monitor_publish_status": "failed",
                    "monitor_publish_detail": json.dumps(settled_detail, ensure_ascii=False),
                }
            },
            {"rowcount": 1, "fetchone": {"run_id": "99990003-3333-4333-8333-333333333333"}},
        ]
    )
    enqueued = await sched_mod.enqueue_due_cron_tasks(conn_enq, now_utc=noon_slot_utc)
    assert enqueued == ["99990003-3333-4333-8333-333333333333"]
    insert_params = state_enq["executed"][3][1]
    assert insert_params["triggered_by_user_id"] == sched_mod.SOURCE_LAG_RETRY_TRIGGERED_BY
    assert json.loads(insert_params["monitor_publish_detail"])["source_lag_target_trade_date"] == "2026-12-08"
