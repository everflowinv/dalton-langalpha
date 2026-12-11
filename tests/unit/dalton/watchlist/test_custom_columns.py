"""Unit tests for Personal Watchlist Batch 3:
- CustomColumnEngine closed JSON AST validation, early O(16)/depth-5 pre-scan, limits, DAG,
  pure math, div-by-zero, huge-int range checks, preloaded zero-I/O timezones
- Strict deadline enforcement (pre/post-op + final check before cache publish) & worker thread execution
- Bounded in-process TTL/LRU cache (no write-only Redis path), per-user isolation (no cross-user sharing),
  unrounded DAG propagation, live-price/valuation cache bypass
- Explicit transaction boundary around advisory lock + read + validate + write (with `create_autospec`)
- Metrics service: 420d built-in stability when enabling >252d custom window, >500/empty pre-fetch guards,
  private benchmark filtering, removal of `custom_columns_override`
- Chat tools (`watchlist_query_metrics`, `watchlist_manage_columns`, `watchlist_apply_table_state`):
  mounting gate, caller identity checks, unified Chinese LangChain validation errors,
  and canonical `range_52w` table IDs
- 300-symbol performance & resilience across hot cache, cold cache, and simulated upstream 429 (§11 #2)
"""

from __future__ import annotations

import asyncio
import gc
import inspect
import json
import math
import threading
import time
import uuid
import zoneinfo
from contextlib import asynccontextmanager
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import httpx
import psycopg
import pytest
import yaml

from src.dalton.app.watchlist import router as watchlist_router
from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID
from src.dalton.database import coverage as coverage_db
from src.dalton.tools import build_dalton_tools
from src.dalton.tools import watchlist_tools as wl_tools_mod
from src.dalton.watchlist import consensus as consensus_mod
from src.dalton.watchlist import custom_columns as cc_mod
from src.dalton.watchlist import metrics as metrics_mod
from src.dalton.watchlist import table_state as ts_mod
from src.data_client.financial_data_provider import FinancialDataProvider
from src.data_client.market_data_provider import MarketDataProvider
from tests.conftest import create_test_app


# ---------------------------------------------------------------------------
# Helpers: synthetic split-adjusted bars & create_autospec transactional store
# ---------------------------------------------------------------------------
def _make_daily_bars(
    num_days: int = 260,
    *,
    start_price: float = 100.0,
    drift: float = 0.001,
    osc: float = 0.015,
    phase: float = 0.0,
    base_volume: float = 1_000_000.0,
    end_date: date = date(2026, 11, 27),
) -> list[dict[str, Any]]:
    bars: list[dict[str, Any]] = []
    dates: list[date] = []
    d = end_date
    while len(dates) < num_days:
        if d.weekday() < 5:
            dates.append(d)
        d -= timedelta(days=1)
    dates.reverse()

    price = start_price
    for idx, dt in enumerate(dates):
        ret = drift + osc * math.sin((idx + phase) * 0.27)
        price = max(1.0, price * (1.0 + ret))
        vol = base_volume * (2.0 if idx >= num_days - 5 else 1.0)
        bars.append(
            {
                "date": dt.isoformat(),
                "close": round(price, 4),
                "high": round(price * 1.015, 4),
                "low": round(price * 0.985, 4),
                "volume": vol,
            }
        )
    return bars


class _TransactionalAutospecDbStore:
    """In-memory PostgreSQL store built strictly on `create_autospec(psycopg.AsyncConnection/AsyncCursor)`.

    Enforces real transaction-scoped locking semantics:
    - `pg_advisory_xact_lock` MUST run inside an active `conn.transaction()`
      (raises `AssertionError` if called under autocommit!).
    - Acquires real `asyncio.Lock` instances held until transaction exit (never a no-op).
    - Rolls back staged table mutations on exception inside a transaction.
    """

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}  # column_id -> row
        self.view_rows: dict[str, dict[str, Any]] = {}  # view_id -> row
        self.coverage_rows: dict[str, list[dict[str, Any]]] = {}  # user_id -> rows
        self._locks: dict[str, asyncio.Lock] = {}
        self.tx_count = 0
        self.advisory_lock_calls = 0

    def _get_lock(self, key: str) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    @asynccontextmanager
    async def connection(self, conn: Any = None):
        if conn is not None:
            yield conn
            return

        store = self
        state: dict[str, Any] = {
            "in_tx": False,
            "held_locks": [],
            "snapshot_rows": None,
        }

        @asynccontextmanager
        async def _tx_cm():
            nested = state["in_tx"]
            if not nested:
                store.tx_count += 1
                state["in_tx"] = True
                state["held_locks"] = []
                state["snapshot_rows"] = {k: dict(v) for k, v in store.rows.items()}
            try:
                yield None
            except BaseException:
                if not nested and state["snapshot_rows"] is not None:
                    store.rows = state["snapshot_rows"]
                raise
            finally:
                if not nested:
                    state["in_tx"] = False
                    state["snapshot_rows"] = None
                    while state["held_locks"]:
                        lk = state["held_locks"].pop()
                        lk.release()

        def _make_cursor(**_kwargs: Any):
            cur = create_autospec(psycopg.AsyncCursor, instance=True)
            result_box: list[list[dict[str, Any]]] = [[]]

            async def _aenter(_self: Any = None):
                return cur

            async def _aexit(_self: Any = None, *_args: Any) -> bool:
                return False

            async def _execute(sql: str, params: tuple[Any, ...] = ()) -> None:
                q = " ".join(sql.split())
                if "pg_advisory_xact_lock" in q:
                    assert state["in_tx"], "pg_advisory_xact_lock MUST run inside explicit transaction()"
                    uid = str(params[0])
                    lk = store._get_lock(f"custom_cols:{uid}")
                    if lk not in state["held_locks"]:
                        await lk.acquire()
                        state["held_locks"].append(lk)
                    store.advisory_lock_calls += 1
                    result_box[0] = []
                    return

                if q.startswith("SELECT") and "FROM dalton_coverage" in q:
                    uid = str(params[0])
                    result_box[0] = [dict(r) for r in store.coverage_rows.get(uid, [])]
                    return

                if q.startswith("SELECT") and "FROM dalton_watchlist_custom_columns" in q:
                    uid = str(params[0])
                    if "AND column_id =" in q:
                        cid = str(params[1])
                        row = store.rows.get(cid)
                        result_box[0] = [dict(row)] if row and row["user_id"] == uid else []
                    elif "AND slug =" in q:
                        slug = str(params[1])
                        result_box[0] = [
                            dict(r)
                            for r in store.rows.values()
                            if r["user_id"] == uid and r["slug"] == slug
                        ]
                    else:
                        rows = [dict(r) for r in store.rows.values() if r["user_id"] == uid]
                        rows.sort(key=lambda r: (str(r["created_at"]), str(r["slug"])))
                        result_box[0] = rows
                    return

                if q.startswith("INSERT INTO dalton_watchlist_custom_columns"):
                    (
                        col_id,
                        uid,
                        slug,
                        label,
                        desc,
                        fmt,
                        dec,
                        spec_json,
                        spec_hash,
                        is_pure,
                        created_at,
                        updated_at,
                    ) = params
                    row = {
                        "column_id": str(col_id),
                        "user_id": str(uid),
                        "slug": str(slug),
                        "label": str(label),
                        "description": desc,
                        "format_type": str(fmt),
                        "decimals": int(dec),
                        "formula_spec": json.loads(spec_json) if isinstance(spec_json, str) else spec_json,
                        "spec_hash": str(spec_hash),
                        "is_pure_market_spec": bool(is_pure),
                        "created_at": created_at,
                        "updated_at": updated_at,
                    }
                    store.rows[str(col_id)] = row
                    result_box[0] = [dict(row)]
                    return

                if q.startswith("UPDATE dalton_watchlist_custom_columns"):
                    (
                        label,
                        desc,
                        fmt,
                        dec,
                        spec_json,
                        spec_hash,
                        is_pure,
                        updated_at,
                        uid,
                        cid,
                    ) = params
                    row = store.rows.get(str(cid))
                    if row is None or row["user_id"] != str(uid):
                        result_box[0] = []
                        return
                    row.update(
                        {
                            "label": str(label),
                            "description": desc,
                            "format_type": str(fmt),
                            "decimals": int(dec),
                            "formula_spec": json.loads(spec_json) if isinstance(spec_json, str) else spec_json,
                            "spec_hash": str(spec_hash),
                            "is_pure_market_spec": bool(is_pure),
                            "updated_at": updated_at,
                        }
                    )
                    result_box[0] = [dict(row)]
                    return

                if q.startswith("DELETE FROM dalton_watchlist_custom_columns"):
                    uid, cid = str(params[0]), str(params[1])
                    row = store.rows.get(cid)
                    if row is not None and row["user_id"] == uid:
                        del store.rows[cid]
                    result_box[0] = []
                    return

                if q.startswith("SELECT") and "FROM dalton_watchlist_views" in q:
                    uid = str(params[0])
                    vrows = [dict(r) for r in store.view_rows.values() if r["user_id"] == uid]
                    result_box[0] = vrows
                    return

                if q.startswith("UPDATE dalton_watchlist_views"):
                    cols_json, state_json, updated_at, uid, vid = params
                    vrow = store.view_rows.get(str(vid))
                    if vrow is not None and vrow["user_id"] == str(uid):
                        vrow["columns"] = json.loads(cols_json) if isinstance(cols_json, str) else cols_json
                        vrow["view_state"] = json.loads(state_json) if isinstance(state_json, str) else state_json
                        vrow["updated_at"] = updated_at
                    result_box[0] = []
                    return

                raise AssertionError(f"Unexpected SQL in autospec store: {q}")

            async def _fetchall() -> list[dict[str, Any]]:
                return list(result_box[0])

            async def _fetchone() -> dict[str, Any] | None:
                return result_box[0][0] if result_box[0] else None

            cur.__aenter__.side_effect = _aenter
            cur.__aexit__.side_effect = _aexit
            cur.execute.side_effect = _execute
            cur.fetchall.side_effect = _fetchall
            cur.fetchone.side_effect = _fetchone
            return cur

        mock_conn = create_autospec(psycopg.AsyncConnection, instance=True)
        mock_conn.cursor.side_effect = _make_cursor
        mock_conn.transaction.side_effect = _tx_cm
        yield mock_conn


# ---------------------------------------------------------------------------
# 1. Strict AST validation, huge-int range check, early O(16)/depth-5 pre-scan
# ---------------------------------------------------------------------------
def test_ast_rejects_unknown_fields_invalid_types_and_huge_integers() -> None:
    for bad_spec in (
        {"kind": "const", "value": 1.0, "unknown": "x"},
        {"kind": "col_ref", "ref": "chg_1m", "evil": "__import__('os')"},
        {"kind": "series_op", "op": "drawdown_from_high", "window_days": 252, "extra_arg": True},
        {
            "kind": "binary_op",
            "op": "add",
            "left": {"kind": "const", "value": 1},
            "right": {"kind": "const", "value": 2},
            "inject": 1,
        },
        "chg_1m + 1",
        {"kind": "eval", "expr": "1+1"},
        {"kind": "const", "value": True},
        {"kind": "const", "value": "12.5"},
        {"kind": "const", "value": float("inf")},
        {"kind": "const", "value": float("nan")},
        {"kind": "const", "value": 1e13},
        # Row 11: 401-digit integer must raise CustomColumnValidationError (Chinese), NOT OverflowError
        {"kind": "const", "value": 10**400},
        {"kind": "const", "value": -(10**400)},
        {"kind": "series_op", "op": "rolling_corr", "window_days": "252", "benchmark": "TLT"},
        {"kind": "series_op", "op": "rolling_corr", "window_days": True, "benchmark": "TLT"},
    ):
        with pytest.raises(cc_mod.CustomColumnValidationError) as exc_info:
            cc_mod.CustomColumnEngine.validate_spec(bad_spec)
        # Every validation error message must be readable Chinese
        assert any("\u4e00" <= ch <= "\u9fff" for ch in exc_info.value.message), (
            f"Expected Chinese message for {bad_spec!r}, got: {exc_info.value.message!r}"
        )


def test_raw_prescan_stops_at_16th_node_or_5th_depth_before_pydantic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Row 8: Iterative raw dict scan stops immediately at 16th node or 5th depth BEFORE Pydantic."""
    leaf = {"kind": "const", "value": 1.0}

    # Build a wide binary tree with 31 nodes (depth 5) and a 120-deep skewed tree
    d2 = {"kind": "binary_op", "op": "add", "left": leaf, "right": leaf}  # 3 nodes, depth 2
    d3 = {"kind": "binary_op", "op": "add", "left": d2, "right": d2}  # 7 nodes, depth 3
    d4_full = {"kind": "binary_op", "op": "add", "left": d3, "right": d3}  # 15 nodes, depth 4
    d5_wide = {"kind": "binary_op", "op": "add", "left": d4_full, "right": d4_full}  # 31 nodes, depth 5

    # Build a wide dict with 16+ nodes at depth <= 4 (by adding a 16th node on a skewed depth-4 tree)
    # Note: maximum binary tree of depth 4 has 15 nodes; any 16-node binary tree has depth >= 5.
    # Test both depth=5 (9 nodes) -> stops at depth 5, and wide tree with max_depth=6 -> stops at 16th node.
    depth5_small = {
        "kind": "binary_op",
        "op": "add",
        "left": {
            "kind": "binary_op",
            "op": "add",
            "left": {
                "kind": "binary_op",
                "op": "add",
                "left": {"kind": "binary_op", "op": "add", "left": leaf, "right": leaf},
                "right": leaf,
            },
            "right": leaf,
        },
        "right": leaf,
    }

    # Spy on Pydantic TypeAdapter.validate_python to ensure it is NEVER called on oversized trees
    validate_spy = create_autospec(cc_mod._EXPR_NODE_ADAPTER.validate_python)
    monkeypatch.setattr(cc_mod._EXPR_NODE_ADAPTER, "validate_python", validate_spy)

    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_d5:
        cc_mod.CustomColumnEngine.validate_spec(depth5_small)
    assert exc_d5.value.code == "ast_too_deep"
    assert validate_spy.call_count == 0

    # Deep 120-level tree stops at depth 5 before Pydantic
    deep = leaf
    for _ in range(120):
        deep = {"kind": "binary_op", "op": "add", "left": deep, "right": leaf}
    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_deep:
        cc_mod.CustomColumnEngine.validate_spec(deep)
    assert exc_deep.value.code == "ast_too_deep"
    assert validate_spy.call_count == 0

    # Wide tree hits node_count > 15 when max_depth allows deeper scan
    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_wide:
        cc_mod._precheck_raw_ast_structure(d5_wide, max_nodes=15, max_depth=10)
    assert exc_wide.value.code == "ast_too_many_nodes"
    assert validate_spy.call_count == 0


@pytest.mark.asyncio
async def test_structure_precheck_runs_before_db_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Row 8: `create_custom_column` & `update_custom_column` reject invalid AST BEFORE `get_db_connection`."""
    db_spy = create_autospec(cc_mod.get_db_connection)
    monkeypatch.setattr(cc_mod, "get_db_connection", db_spy)

    leaf = {"kind": "const", "value": 1.0}
    deep = leaf
    for _ in range(10):
        deep = {"kind": "binary_op", "op": "add", "left": deep, "right": leaf}

    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_c:
        await cc_mod.create_custom_column(
            "alice",
            slug="too_deep",
            label="太深",
            formula_spec=deep,
        )
    assert exc_c.value.code == "ast_too_deep"
    assert db_spy.call_count == 0

    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_u:
        await cc_mod.update_custom_column(
            "alice",
            str(uuid.uuid4()),
            formula_spec={"kind": "const", "value": 10**400},
        )
    assert exc_u.value.code == "invalid_spec"
    assert db_spy.call_count == 0


def test_ast_window_and_benchmark_limits() -> None:
    assert cc_mod.CustomColumnEngine.validate_spec(
        {"kind": "series_op", "op": "sma_deviation", "window_days": 2}
    ).max_window_days == 2
    assert cc_mod.CustomColumnEngine.validate_spec(
        {"kind": "series_op", "op": "sma_deviation", "window_days": 756}
    ).max_window_days == 756

    for bad_w in (0, 1, -10, 757, 1000):
        with pytest.raises(cc_mod.CustomColumnValidationError) as exc_w:
            cc_mod.CustomColumnEngine.validate_spec(
                {"kind": "series_op", "op": "sma_deviation", "window_days": bad_w}
            )
        assert exc_w.value.code == "invalid_window_days"

    def _corr(b: str) -> dict[str, Any]:
        return {"kind": "series_op", "op": "rolling_corr", "window_days": 60, "benchmark": b}

    three_bench = {
        "kind": "binary_op",
        "op": "add",
        "left": {"kind": "binary_op", "op": "add", "left": _corr("TLT"), "right": _corr("SPY")},
        "right": _corr("QQQ"),
    }
    assert cc_mod.CustomColumnEngine.validate_spec(three_bench).benchmarks == ("QQQ", "SPY", "TLT")

    four_bench = {
        "kind": "binary_op",
        "op": "add",
        "left": {"kind": "binary_op", "op": "add", "left": _corr("TLT"), "right": _corr("SPY")},
        "right": {"kind": "binary_op", "op": "add", "left": _corr("QQQ"), "right": _corr("GLD")},
    }
    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_4b:
        cc_mod.CustomColumnEngine.validate_spec(four_bench)
    assert exc_4b.value.code == "too_many_benchmarks"

    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_no_b:
        cc_mod.CustomColumnEngine.validate_spec(
            {"kind": "series_op", "op": "rolling_corr", "window_days": 60}
        )
    assert exc_no_b.value.code == "invalid_benchmark"

    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_extra_b:
        cc_mod.CustomColumnEngine.validate_spec(
            {"kind": "series_op", "op": "drawdown_from_high", "window_days": 252, "benchmark": "SPY"}
        )
    assert exc_extra_b.value.code == "invalid_benchmark"


def test_dag_cycle_detection_strict_ownership_and_missing_user_id_rejected() -> None:
    """Row 9: Every column definition must have `user_id == current_user` (missing `user_id` rejected)."""
    col_a = {
        "user_id": "alice",
        "slug": "col_a",
        "formula_spec": {"kind": "col_ref", "ref": "chg_1m"},
    }
    col_b = {
        "user_id": "alice",
        "slug": "col_b",
        "formula_spec": {"kind": "col_ref", "ref": "custom:col_a"},
    }
    col_no_owner = {
        "slug": "orphan_col",
        "formula_spec": {"kind": "const", "value": 1.0},
    }

    # Direct self-reference & indirect cycle rejected
    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_self:
        cc_mod.CustomColumnEngine.validate_spec(
            {"kind": "col_ref", "ref": "custom:col_a"},
            user_id="alice",
            existing_columns=[col_a],
            self_slug="col_a",
        )
    assert exc_self.value.code == "circular_reference"

    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_cycle:
        cc_mod.CustomColumnEngine.validate_spec(
            {"kind": "col_ref", "ref": "custom:col_b"},
            user_id="alice",
            existing_columns=[col_a, col_b],
            self_slug="col_a",
        )
    assert exc_cycle.value.code == "circular_reference"

    # Missing user_id rejected in validate_spec, evaluate_columns, and build_table_state_command
    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_no_uid_val:
        cc_mod.CustomColumnEngine.validate_spec(
            {"kind": "col_ref", "ref": "custom:orphan_col"},
            user_id="alice",
            existing_columns=[col_no_owner],
            self_slug="new_col",
        )
    assert exc_no_uid_val.value.code == "cross_user_or_unknown_col_ref"

    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_no_uid_eval:
        cc_mod.CustomColumnEngine.evaluate_columns(
            user_id="alice",
            columns=[col_no_owner],
            symbols=["NVDA"],
            bars_by_symbol={"NVDA": _make_daily_bars(30)},
        )
    assert exc_no_uid_eval.value.code == "cross_user_or_unknown_col_ref"

    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_no_uid_ts:
        ts_mod.build_table_state_command(
            user_id="alice",
            owned_custom_columns=[col_no_owner],
            sort_by="custom:orphan_col",
        )
    assert exc_no_uid_ts.value.code == "cross_user_or_unknown_col_ref"

    # Cross-user column rejected
    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_foreign:
        cc_mod.CustomColumnEngine.evaluate_columns(
            user_id="bob",
            columns=[col_a],
            symbols=["NVDA"],
            bars_by_symbol={"NVDA": _make_daily_bars(30)},
        )
    assert exc_foreign.value.code == "cross_user_or_unknown_col_ref"

    # Confirm `custom_columns_override` was removed from WatchlistMetricsService.get_metrics_for_user
    sig = inspect.signature(metrics_mod.WatchlistMetricsService.get_metrics_for_user)
    assert "custom_columns_override" not in sig.parameters


# ---------------------------------------------------------------------------
# 2. All 10 series_op ops, binary_op, div-by-zero, zero-I/O timezone preload
# ---------------------------------------------------------------------------
def test_all_series_ops_binary_ops_div_zero_and_zero_zoneinfo_io(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Row 10: Preloaded timezones mean zero `ZoneInfo(...)` constructor calls inside the interpreter."""
    cc_mod._clear_custom_column_cache_for_tests()
    sym_bars = _make_daily_bars(260, start_price=120.0, drift=0.0015, osc=0.02, phase=0.0)
    bench_bars = _make_daily_bars(260, start_price=95.0, drift=0.0004, osc=0.015, phase=0.3)

    # Forbid any runtime ZoneInfo instantiation while evaluating across US, HK, CN, JP, UK symbols
    def _forbid_zoneinfo(_key: str) -> Any:
        raise AssertionError("ZoneInfo file I/O must not run inside custom column interpreter")

    monkeypatch.setattr(zoneinfo, "ZoneInfo", _forbid_zoneinfo)

    columns = [
        {
            "user_id": "alice",
            "slug": f"op_{op}",
            "decimals": 4,
            "formula_spec": (
                {"kind": "series_op", "op": op, "window_days": 60, "benchmark": "TLT"}
                if op in cc_mod.BENCHMARK_SERIES_OPS
                else {"kind": "series_op", "op": op, "window_days": 60}
            ),
        }
        for op in sorted(cc_mod.ALLOWED_SERIES_OPS)
    ]
    columns.extend(
        [
            {
                "user_id": "alice",
                "slug": "div_exact_zero",
                "decimals": 2,
                "formula_spec": {
                    "kind": "binary_op",
                    "op": "div",
                    "left": {"kind": "col_ref", "ref": "chg_1m"},
                    "right": {"kind": "const", "value": 0.0},
                },
            },
            {
                "user_id": "alice",
                "slug": "div_tiny_zero",
                "decimals": 2,
                "formula_spec": {
                    "kind": "binary_op",
                    "op": "div",
                    "left": {"kind": "const", "value": 100.0},
                    "right": {"kind": "const", "value": 1e-13},
                },
            },
        ]
    )

    symbols = ["NVDA", "0700.HK", "600519.SS", "7203.T", "AZN.L"]
    out = cc_mod.CustomColumnEngine.evaluate_columns(
        user_id="alice",
        columns=columns,
        symbols=symbols,
        bars_by_symbol={s: sym_bars for s in symbols},
        metrics_by_symbol={s: {"price": sym_bars[-1]["close"], "chg_1m": 8.5} for s in symbols},
        benchmark_bars={"TLT": bench_bars},
    )

    nvda = out["NVDA"]
    for op in cc_mod.ALLOWED_SERIES_OPS:
        val = nvda[f"op_{op}"]
        assert val is not None and math.isfinite(val), f"Expected finite value for {op}, got {val}"
    assert -1.0 <= nvda["op_rolling_corr"] <= 1.0  # type: ignore[operator]
    assert nvda["op_drawdown_from_high"] <= 0.0  # type: ignore[operator]
    assert nvda["op_rebound_from_low"] >= 0.0  # type: ignore[operator]
    assert nvda["op_realized_volatility"] > 0.0  # type: ignore[operator]
    assert 0.0 <= nvda["op_relative_rsi"] <= 100.0  # type: ignore[operator]
    assert nvda["op_volume_ratio"] > 1.0  # type: ignore[operator]
    assert nvda["div_exact_zero"] is None
    assert nvda["div_tiny_zero"] is None


# ---------------------------------------------------------------------------
# 3. Timeout after last op discards result & cache; runs in worker thread
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_timeout_after_last_op_discards_cache_and_runs_in_worker_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Row 3: Last op finishing past deadline raises CustomColumnTimeoutError with ZERO cache writes;
    `evaluate_custom_columns_async` executes on a worker thread off the event loop."""
    cc_mod._clear_custom_column_cache_for_tests()
    col = {
        "user_id": "alice",
        "slug": "dd_60",
        "decimals": 2,
        "formula_spec": {"kind": "series_op", "op": "drawdown_from_high", "window_days": 60},
    }
    bars = _make_daily_bars(70)

    # Case A: Last operator enters BEFORE deadline (t=100.5 <= 102.0) and finishes AFTER deadline (t=102.5)
    clock_state = {"t": 100.0}
    orig_op = cc_mod._SERIES_OP_TABLE["drawdown_from_high"]

    def _slow_last_op(sym_s: Any, win: int, bench_s: Any) -> float | None:
        res = orig_op(sym_s, win, bench_s)
        clock_state["t"] = 102.5  # Exceeds deadline=102.0 right as the last op returns
        return res

    fake_monotonic = create_autospec(time.monotonic, side_effect=lambda: clock_state["t"])
    monkeypatch.setattr(cc_mod.time, "monotonic", fake_monotonic)
    monkeypatch.setitem(cc_mod._SERIES_OP_TABLE, "drawdown_from_high", _slow_last_op)

    with pytest.raises(cc_mod.CustomColumnTimeoutError) as exc_to:
        cc_mod.CustomColumnEngine.evaluate_columns(
            user_id="alice",
            columns=[col],
            symbols=["NVDA"],
            bars_by_symbol={"NVDA": bars},
            timeout_seconds=2.0,
            use_cache=True,
        )
    assert exc_to.value.code == "evaluation_timeout"
    assert len(cc_mod._CUSTOM_COL_VALUE_CACHE) == 0  # Result discarded; nothing published to cache!

    # Case B: Restore clock & verify `evaluate_custom_columns_async` runs on a non-main worker thread
    monkeypatch.undo()
    cc_mod._clear_custom_column_cache_for_tests()
    main_tid = threading.get_ident()
    eval_threads: list[int] = []
    orig_eval = cc_mod.CustomColumnEngine.evaluate_columns

    def _spy_eval(*args: Any, **kwargs: Any) -> dict[str, dict[str, float | None]]:
        eval_threads.append(threading.get_ident())
        return orig_eval(*args, **kwargs)

    monkeypatch.setattr(cc_mod.CustomColumnEngine, "evaluate_columns", staticmethod(_spy_eval))
    out = await cc_mod.evaluate_custom_columns_async(
        user_id="alice",
        columns=[col],
        symbols=["NVDA"],
        bars_by_symbol={"NVDA": bars},
    )
    assert out["NVDA"]["dd_60"] is not None
    assert eval_threads and eval_threads[0] != main_tid


# ---------------------------------------------------------------------------
# 4. Cache: NO Redis write path, bounded capacity + TTL eviction, NO cross-user
#    sharing, live price/valuation bypass, UNROUNDED DAG propagation
# ---------------------------------------------------------------------------
def test_cache_no_redis_bounded_lru_per_user_live_bypass_and_unrounded_dag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rows 4 & 5:
    - Write-only Redis path removed (`_get_redis_cache_client` gone).
    - Bounded in-process cache evicts expired & LRU entries beyond capacity.
    - No cross-user cache sharing (Alice & Bob have distinct keys even for pure series_op).
    - Live price & valuation formulas (`col_ref(price)`, `col_ref(pe_fy1)`, and dependents) never cache.
    - Dependent columns receive UNROUNDED upstream values; display decimals apply only on output,
      and changing upstream decimals invalidates downstream cache keys.
    """
    cc_mod._clear_custom_column_cache_for_tests()
    assert not hasattr(cc_mod, "_get_redis_cache_client")

    bars = _make_daily_bars(260)
    tlt = _make_daily_bars(260, phase=3.5)

    # 1. Per-user cache keys: Alice and Bob NEVER share cache
    pure_spec = cc_mod.CustomColumnEngine.validate_spec(
        {"kind": "series_op", "op": "rolling_corr", "window_days": 252, "benchmark": "TLT"}
    )
    alice_key = cc_mod.build_custom_column_cache_key(
        user_id="alice",
        spec_hash=pure_spec.spec_hash,
        symbol="NVDA",
        provider="yfinance",
        price_treatment="split_adjusted",
        input_version="2026-11-27",
    )
    bob_key = cc_mod.build_custom_column_cache_key(
        user_id="bob",
        spec_hash=pure_spec.spec_hash,
        symbol="NVDA",
        provider="yfinance",
        price_treatment="split_adjusted",
        input_version="2026-11-27",
    )
    assert alice_key != bob_key
    assert ":public:" not in alice_key
    assert ":alice:" in alice_key and ":bob:" in bob_key

    # 2. Live price & valuation formulas are NEVER cached (always reflect updated quote / valuation)
    price_col = {
        "user_id": "alice",
        "slug": "price_x2",
        "decimals": 2,
        "formula_spec": {
            "kind": "binary_op",
            "op": "mul",
            "left": {"kind": "col_ref", "ref": "price"},
            "right": {"kind": "const", "value": 2.0},
        },
    }
    pe_col = {
        "user_id": "alice",
        "slug": "pe_spread",
        "decimals": 2,
        "formula_spec": {
            "kind": "binary_op",
            "op": "sub",
            "left": {"kind": "col_ref", "ref": "pe_fy1"},
            "right": {"kind": "col_ref", "ref": "pe_fy2"},
        },
    }
    dep_on_price = {
        "user_id": "alice",
        "slug": "price_x2_plus1",
        "decimals": 2,
        "formula_spec": {
            "kind": "binary_op",
            "op": "add",
            "left": {"kind": "col_ref", "ref": "custom:price_x2"},
            "right": {"kind": "const", "value": 1.0},
        },
    }
    out1 = cc_mod.CustomColumnEngine.evaluate_columns(
        user_id="alice",
        columns=[price_col, pe_col, dep_on_price],
        symbols=["NVDA"],
        bars_by_symbol={"NVDA": bars},
        metrics_by_symbol={"NVDA": {"price": 100.0, "pe_fy1": 30.0, "pe_fy2": 22.0}},
        use_cache=True,
    )
    assert out1["NVDA"]["price_x2"] == 200.0
    assert out1["NVDA"]["pe_spread"] == 8.0
    assert out1["NVDA"]["price_x2_plus1"] == 201.0
    assert len(cc_mod._CUSTOM_COL_VALUE_CACHE) == 0  # Live-price / valuation formulas NOT cached!

    # Quote & valuation change -> immediately reflected with ZERO staleness
    out2 = cc_mod.CustomColumnEngine.evaluate_columns(
        user_id="alice",
        columns=[price_col, pe_col, dep_on_price],
        symbols=["NVDA"],
        bars_by_symbol={"NVDA": bars},
        metrics_by_symbol={"NVDA": {"price": 125.5, "pe_fy1": 35.0, "pe_fy2": 25.0}},
        use_cache=True,
    )
    assert out2["NVDA"]["price_x2"] == 251.0
    assert out2["NVDA"]["pe_spread"] == 10.0
    assert out2["NVDA"]["price_x2_plus1"] == 252.0

    # 3. Dependent columns receive UNROUNDED values; changing upstream decimals updates output & cache key
    cc_mod._clear_custom_column_cache_for_tests()
    col_base_dec0 = {
        "user_id": "alice",
        "slug": "base_corr",
        "decimals": 0,  # Displays rounded integer (e.g. 1.0 or 0.0), but passes UNROUNDED float downstream
        "formula_spec": {
            "kind": "series_op",
            "op": "rolling_corr",
            "window_days": 60,
            "benchmark": "TLT",
        },
    }
    col_scaled = {
        "user_id": "alice",
        "slug": "corr_x100",
        "decimals": 2,
        "formula_spec": {
            "kind": "binary_op",
            "op": "mul",
            "left": {"kind": "col_ref", "ref": "custom:base_corr"},
            "right": {"kind": "const", "value": 100.0},
        },
    }
    # Compute exact unrounded reference
    raw_ref = cc_mod.CustomColumnEngine.evaluate_columns(
        user_id="alice",
        columns=[{**col_base_dec0, "decimals": 6}],
        symbols=["NVDA"],
        bars_by_symbol={"NVDA": bars},
        benchmark_bars={"TLT": tlt},
        use_cache=False,
    )["NVDA"]["base_corr"]
    assert raw_ref is not None and abs(raw_ref - round(raw_ref, 0)) > 0.05

    res_dec0 = cc_mod.CustomColumnEngine.evaluate_columns(
        user_id="alice",
        columns=[col_base_dec0, col_scaled],
        symbols=["NVDA"],
        bars_by_symbol={"NVDA": bars},
        benchmark_bars={"TLT": tlt},
        use_cache=True,
    )["NVDA"]
    assert res_dec0["base_corr"] == round(raw_ref, 0)
    # Downstream MUST use unrounded value (NOT round(raw_ref, 0) * 100)!
    assert abs(res_dec0["corr_x100"] - round(raw_ref * 100.0, 2)) <= 0.02  # type: ignore[operator]
    keys_before = set(cc_mod._CUSTOM_COL_VALUE_CACHE.keys())

    # Change base_corr decimals 0 -> 2: base_corr output updates immediately AND downstream cache key changes
    col_base_dec2 = {**col_base_dec0, "decimals": 2}
    res_dec2 = cc_mod.CustomColumnEngine.evaluate_columns(
        user_id="alice",
        columns=[col_base_dec2, col_scaled],
        symbols=["NVDA"],
        bars_by_symbol={"NVDA": bars},
        benchmark_bars={"TLT": tlt},
        use_cache=True,
    )["NVDA"]
    assert res_dec2["base_corr"] == round(raw_ref, 2)
    assert abs(res_dec2["corr_x100"] - round(raw_ref * 100.0, 2)) <= 0.02  # type: ignore[operator]
    keys_after = set(cc_mod._CUSTOM_COL_VALUE_CACHE.keys())
    assert keys_after != keys_before  # Downstream key changed because dep decimals are in effective hash!

    # 4. Bounded capacity + TTL eviction on in-process cache
    cc_mod._clear_custom_column_cache_for_tests()
    monkeypatch.setattr(cc_mod, "CUSTOM_COL_CACHE_MAX_ENTRIES", 5)
    monkeypatch.setattr(cc_mod, "CUSTOM_COL_CACHE_TTL_SECONDS", 10.0)
    cc_mod._cache_put_many({f"k{i}": float(i) for i in range(8)}, now_m=100.0)
    assert len(cc_mod._CUSTOM_COL_VALUE_CACHE) == 5
    # Expired entries purged on read and write
    assert cc_mod._cache_get("k7", now_m=115.0) is None
    cc_mod._cache_put_many({"fresh": 99.0}, now_m=115.0)
    assert list(cc_mod._CUSTOM_COL_VALUE_CACHE.keys()) == ["fresh"]


# ---------------------------------------------------------------------------
# 5. Metrics service: 420d built-in isolation on >252d window, >500/empty guards,
#    private benchmark filtering
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_long_window_preserves_warm_420d_builtins_and_fetch_guards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rows 6 & 7:
    - Built-in indicators keep 420-day bars & exact Wilder RSI when enabling >252d custom column.
    - Warm 420-day cache is NOT invalidated; upstream only fetches the long window for the custom column.
    - >500 symbols and empty batches skip custom fetches BEFORE planning.
    - Private (`is_private=True`) benchmark symbols are NEVER sent to upstream.
    """
    metrics_mod._clear_metrics_cache_for_tests()
    bars_850 = _make_daily_bars(620, start_price=80.0, drift=0.001, osc=0.025, phase=0.2)
    bars_420 = bars_850[-290:]  # Standard 420 calendar days (~290 trading days)

    rows = [
        {"ticker": "NVDA", "name": "NVIDIA", "tier": "core", "is_private": False},
        {"ticker": "AAPL", "name": "Apple", "tier": "watch", "is_private": False},
        {"ticker": "SPCX", "name": "SpaceX", "tier": "core", "is_private": True},
    ]
    monkeypatch.setattr(
        coverage_db,
        "list_coverage_rows",
        create_autospec(coverage_db.list_coverage_rows, return_value=rows),
    )
    monkeypatch.setattr(
        coverage_db,
        "get_earnings_calendar_mirror",
        create_autospec(coverage_db.get_earnings_calendar_mirror, return_value=None),
    )
    monkeypatch.setattr(
        metrics_mod,
        "_resolve_financial_provider",
        create_autospec(
            metrics_mod._resolve_financial_provider,
            return_value=FinancialDataProvider(financial=None),
        ),
    )

    daily_calls: list[tuple[str, str | None]] = []
    mkt_prov = create_autospec(MarketDataProvider, instance=True)

    async def _snaps(
        symbols: list[str], asset_type: str = "stocks", user_id: str | None = None
    ) -> list[dict[str, Any]]:
        _ = (asset_type, user_id)
        sym = symbols[0]
        p = bars_420[-1]["close"]
        return [{"symbol": sym, "price": p, "previous_close": p * 0.99, "currency": "USD"}]

    async def _daily(
        symbol: str,
        from_date: str | None = None,
        to_date: str | None = None,
        is_index: bool = False,
        user_id: str | None = None,
    ) -> list[dict[str, Any]]:
        _ = (to_date, is_index, user_id)
        daily_calls.append((symbol, from_date))
        # Distinguish 420-day vs >420-day lookback request
        if from_date and (date.today() - date.fromisoformat(from_date)).days > 450:
            return bars_850
        return bars_420

    mkt_prov.get_snapshots.side_effect = _snaps
    mkt_prov.get_daily.side_effect = _daily
    monkeypatch.setattr(
        metrics_mod,
        "_resolve_provider_and_key",
        create_autospec(
            metrics_mod._resolve_provider_and_key,
            return_value=(mkt_prov, "yfinance", True),
        ),
    )

    # Phase 1: Warm 420-day cache with NO custom columns
    orig_list_custom_columns = metrics_mod.list_custom_columns
    monkeypatch.setattr(
        metrics_mod,
        "list_custom_columns",
        create_autospec(orig_list_custom_columns, return_value=[]),
    )
    svc = metrics_mod.WatchlistMetricsService()
    baseline = await svc.get_metrics_for_user("alice", wait_for_cold=True, include_valuation=False)
    base_nvda = baseline["items"]["NVDA"]
    assert base_nvda["rsi_14d"] is not None and base_nvda["rsi_30d"] is not None
    assert len(daily_calls) == 2  # NVDA + AAPL (420d); SPCX skipped!
    assert all(sym != "SPCX" for sym, _ in daily_calls)

    # Phase 2: Enable a >252d custom column (500d volatility) + a custom column using private SPCX as benchmark
    daily_calls.clear()
    mkt_prov.get_snapshots.reset_mock()
    long_cols = [
        {
            "column_id": str(uuid.uuid4()),
            "user_id": "alice",
            "slug": "vol_500d",
            "label": "500日波动率",
            "decimals": 2,
            "formula_spec": {
                "kind": "series_op",
                "op": "realized_volatility",
                "window_days": 500,
            },
        },
        {
            "column_id": str(uuid.uuid4()),
            "user_id": "alice",
            "slug": "corr_spcx",
            "label": "SPCX 相关性",
            "decimals": 2,
            "formula_spec": {
                "kind": "series_op",
                "op": "rolling_corr",
                "window_days": 60,
                "benchmark": "SPCX",
            },
        },
    ]
    monkeypatch.setattr(
        metrics_mod,
        "list_custom_columns",
        create_autospec(orig_list_custom_columns, return_value=long_cols),
    )
    with_long = await svc.get_metrics_for_user("alice", wait_for_cold=True, include_valuation=False)
    after_nvda = with_long["items"]["NVDA"]

    # Built-in indicators MUST remain bit-for-bit identical (420d cache & calculation untouched!)
    for k in ("rsi_14d", "rsi_30d", "chg_1m", "chg_3m", "position_52w", "high_52w", "low_52w"):
        assert after_nvda[k] == base_nvda[k], f"Built-in {k} drifted when enabling >252d custom column"
    # Long custom column computed accurately; private SPCX benchmark yields None and was NEVER sent upstream
    assert after_nvda["custom_columns"]["vol_500d"] is not None
    assert after_nvda["custom_columns"]["corr_spcx"] is None
    assert mkt_prov.get_snapshots.call_count == 0  # Snapshots remained warm
    assert len(daily_calls) == 2  # ONLY the 2 long-window fetches (NVDA & AAPL); 0 re-fetches of 420d, 0 SPCX!
    assert all(sym in ("NVDA", "AAPL") for sym, _ in daily_calls)
    assert all((date.today() - date.fromisoformat(fd)).days > 450 for _, fd in daily_calls if fd)

    # Phase 3: Empty listed batch (only private SPCX requested) -> 0 upstream calls
    daily_calls.clear()
    empty_res = await svc.get_metrics_for_user(
        "alice", symbols=["SPCX"], wait_for_cold=False, include_valuation=False
    )
    assert empty_res["items"]["SPCX"]["status"] == "unlisted"
    assert daily_calls == []
    assert mkt_prov.get_snapshots.call_count == 0

    # Phase 4: 501 listed symbols -> custom column plan refused BEFORE fetching long bars or benchmarks
    daily_calls.clear()
    cols_with_bench = [
        {
            "column_id": str(uuid.uuid4()),
            "user_id": "alice",
            "slug": "corr_tlt_500",
            "label": "TLT 500d",
            "decimals": 2,
            "formula_spec": {
                "kind": "series_op",
                "op": "rolling_corr",
                "window_days": 500,
                "benchmark": "TLT",
            },
        }
    ]
    monkeypatch.setattr(
        metrics_mod,
        "list_custom_columns",
        create_autospec(orig_list_custom_columns, return_value=cols_with_bench),
    )
    syms_501 = [f"T{i:03d}" for i in range(501)]
    res_501 = await svc.get_metrics_for_user(
        "alice", symbols=syms_501, wait_for_cold=False, include_valuation=False
    )
    assert res_501["custom_columns_error"] is not None
    assert "500" in res_501["custom_columns_error"]
    assert res_501["pending_benchmark_symbols"] == []
    # Ensure neither TLT benchmark nor any >420d long bar warmup was scheduled
    await asyncio.sleep(0.02)
    assert all(sym != "TLT" for sym, _ in daily_calls)
    assert all((date.today() - date.fromisoformat(fd)).days <= 450 for _, fd in daily_calls if fd)


# ---------------------------------------------------------------------------
# 6. Explicit transaction CRUD, concurrent serialization, REST routes
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_crud_explicit_tx_serialization_25_limit_and_rest_routes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Row 1: Create/update/delete wrap advisory lock + read + validate + write in explicit transaction."""
    store = _TransactionalAutospecDbStore()
    monkeypatch.setattr(cc_mod, "get_db_connection", store.connection)

    c1 = await cc_mod.create_custom_column(
        "alice",
        slug="dd_52w",
        label="距52周高点回撤",
        description="近252交易日距高点回撤",
        format_type="percent",
        decimals=1,
        formula_spec={"kind": "series_op", "op": "drawdown_from_high", "window_days": 252},
    )
    assert c1["user_id"] == "alice"
    assert store.tx_count == 1
    assert store.advisory_lock_calls == 1

    c2 = await cc_mod.create_custom_column(
        "alice",
        slug="dd_double",
        label="双倍回撤",
        formula_spec={
            "kind": "binary_op",
            "op": "mul",
            "left": {"kind": "col_ref", "ref": "custom:dd_52w"},
            "right": {"kind": "const", "value": 2},
        },
    )
    assert c2["slug"] == "dd_double"
    assert c2["is_pure_market_spec"] is False
    assert store.tx_count == 2

    # Cannot delete c1 while c2 depends on it (still ran inside explicit tx)
    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_in_use:
        await cc_mod.delete_custom_column("alice", c1["column_id"])
    assert exc_in_use.value.code == "column_in_use"
    assert store.tx_count == 3

    # Rename c1 succeeds
    renamed = await cc_mod.update_custom_column("alice", c1["column_id"], label="52W 回撤幅度")
    assert renamed["label"] == "52W 回撤幅度"
    assert store.tx_count == 4

    # Updating c1 -> c2 detects cycle and rolls back cleanly
    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_cyc:
        await cc_mod.update_custom_column(
            "alice",
            c1["column_id"],
            formula_spec={"kind": "col_ref", "ref": "custom:dd_double"},
        )
    assert exc_cyc.value.code == "circular_reference"

    # Bob isolation & system user forbidden
    assert await cc_mod.list_custom_columns("bob") == []
    with pytest.raises(cc_mod.CustomColumnNotFoundError):
        await cc_mod.update_custom_column("bob", c1["column_id"], label="劫持名称")
    with pytest.raises(cc_mod.CustomColumnNotFoundError):
        await cc_mod.delete_custom_column("bob", c1["column_id"])
    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_sys:
        await cc_mod.create_custom_column(
            COMPANY_SYSTEM_USER_ID,
            slug="sys_col",
            label="系统列",
            formula_spec={"kind": "const", "value": 1},
        )
    assert exc_sys.value.code == "company_system_forbidden"

    # Seed Alice to 24 columns, then concurrently create 2 columns -> strictly 1 succeeds, 1 hits cap
    for i in range(22):
        await cc_mod.create_custom_column(
            "alice",
            slug=f"extra_{i}",
            label=f"列{i}",
            formula_spec={"kind": "const", "value": float(i)},
        )
    assert len(await cc_mod.list_custom_columns("alice")) == 24
    r_pair = await asyncio.gather(
        cc_mod.create_custom_column(
            "alice", slug="race_25a", label="竞态A", formula_spec={"kind": "const", "value": 1.0}
        ),
        cc_mod.create_custom_column(
            "alice", slug="race_25b", label="竞态B", formula_spec={"kind": "const", "value": 2.0}
        ),
        return_exceptions=True,
    )
    ok_res = [r for r in r_pair if isinstance(r, dict)]
    err_res = [r for r in r_pair if isinstance(r, cc_mod.CustomColumnValidationError)]
    assert len(ok_res) == 1
    assert len(err_res) == 1 and err_res[0].code == "max_columns_exceeded"
    assert len(await cc_mod.list_custom_columns("alice")) == 25

    # Concurrent A->B and B->A updates for Bob -> strictly 1 succeeds, 1 hits circular_reference
    bob_a = await cc_mod.create_custom_column(
        "bob", slug="col_a", label="A", formula_spec={"kind": "const", "value": 1.0}
    )
    bob_b = await cc_mod.create_custom_column(
        "bob", slug="col_b", label="B", formula_spec={"kind": "const", "value": 2.0}
    )
    u_pair = await asyncio.gather(
        cc_mod.update_custom_column(
            "bob", bob_a["column_id"], formula_spec={"kind": "col_ref", "ref": "custom:col_b"}
        ),
        cc_mod.update_custom_column(
            "bob", bob_b["column_id"], formula_spec={"kind": "col_ref", "ref": "custom:col_a"}
        ),
        return_exceptions=True,
    )
    u_ok = [r for r in u_pair if isinstance(r, dict)]
    u_err = [r for r in u_pair if isinstance(r, cc_mod.CustomColumnValidationError)]
    assert len(u_ok) == 1
    assert len(u_err) == 1 and u_err[0].code == "circular_reference"

    # FastAPI endpoints via create_test_app
    app = create_test_app(watchlist_router)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r_create = await client.post(
            "/api/v1/dalton/watchlist/custom-columns",
            json={
                "slug": "corr_tlt_252",
                "label": "TLT 相关性",
                "format_type": "number",
                "decimals": 2,
                "formula_spec": {
                    "kind": "series_op",
                    "op": "rolling_corr",
                    "window_days": 252,
                    "benchmark": "TLT",
                },
            },
        )
        assert r_create.status_code == 200
        created_id = r_create.json()["column"]["column_id"]

        r_list = await client.get("/api/v1/dalton/watchlist/custom-columns")
        assert r_list.status_code == 200
        assert r_list.json()["count"] == 1

        r_patch = await client.patch(
            f"/api/v1/dalton/watchlist/custom-columns/{created_id}",
            json={"label": "TLT 252日相关性"},
        )
        assert r_patch.status_code == 200
        assert r_patch.json()["column"]["label"] == "TLT 252日相关性"

        r_bad = await client.post(
            "/api/v1/dalton/watchlist/custom-columns",
            json={
                "slug": "bad_col",
                "label": "坏列",
                "formula_spec": {"kind": "const", "value": 1, "rogue": True},
            },
        )
        assert r_bad.status_code == 400

        r_foreign = await client.delete(f"/api/v1/dalton/watchlist/custom-columns/{c1['column_id']}")
        assert r_foreign.status_code == 404

        r_del = await client.delete(f"/api/v1/dalton/watchlist/custom-columns/{created_id}")
        assert r_del.status_code == 200
        assert r_del.json()["deleted"] is True


# ---------------------------------------------------------------------------
# 7. Chat tools: fail-closed server-side thread verification, unified Chinese
#    LangChain validation errors, canonical range_52w, and rich-share redaction
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_watchlist_chat_tools_validation_range52w_and_mounting_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Batch 3 chat tools:
    - Mounting gate withholds tools when `allow_personal_watchlist=False`.
    - Caller identity check rejects missing `user_id` and company system user.
    - LangChain args_schema type errors return readable Chinese JSON errors.
    - `watchlist_apply_table_state` emits canonical `range_52w` across show/hide/sort;
      `watchlist_query_metrics` maps `range_52w` -> `position_52w` only on value extraction.
    """
    metrics_mod._clear_metrics_cache_for_tests()
    store = _TransactionalAutospecDbStore()
    monkeypatch.setattr(cc_mod, "get_db_connection", store.connection)
    monkeypatch.setattr(coverage_db, "get_db_connection", store.connection)

    # Mounting gate: withheld when allow_personal_watchlist=False
    for role in ("chief_of_staff", "analyst"):
        allowed_names = {
            t.name for t in build_dalton_tools(role, allow_personal_watchlist=True)
        }
        blocked_names = {
            t.name for t in build_dalton_tools(role, allow_personal_watchlist=False)
        }
        for tname in (
            "watchlist_query_metrics",
            "watchlist_manage_columns",
            "watchlist_apply_table_state",
        ):
            assert tname in allowed_names
            assert tname not in blocked_names

    tools = {t.name: t for t in wl_tools_mod.build_watchlist_tools()}
    create_tool = tools["watchlist_manage_columns"]
    table_tool = tools["watchlist_apply_table_state"]
    query_tool = tools["watchlist_query_metrics"]

    # 1. Caller identity checks: missing user_id and company system user are rejected
    for bad_cfg, expected_code in (
        ({"configurable": {}}, "missing_user_id"),
        ({"configurable": {"user_id": COMPANY_SYSTEM_USER_ID}}, "company_system_forbidden"),
    ):
        for tool_obj, args in (
            (
                create_tool,
                {
                    "action": "create_column",
                    "slug": "x",
                    "label": "X",
                    "formula_spec": {"kind": "const", "value": 1},
                },
            ),
            (table_tool, {"tier_filter": "core"}),
            (query_tool, {"tier": "all"}),
        ):
            res = json.loads(await tool_obj.ainvoke(args, config=bad_cfg))
            assert res["ok"] is False
            assert res["code"] == expected_code

    alice_cfg = {"configurable": {"user_id": "alice"}}
    bob_cfg = {"configurable": {"user_id": "bob"}}

    # 2. Unified Chinese LangChain schema validation errors (never crash with raw English Pydantic error)
    lc_err_create = json.loads(
        await create_tool.ainvoke(
            {
                "action": "create_column",
                "slug": "bad",
                "label": "坏",
                "formula_spec": "not-a-dict",
            },
            config=alice_cfg,
        )
    )
    assert lc_err_create["ok"] is False
    assert lc_err_create["code"] == "invalid_arguments"
    assert "formula_spec" in lc_err_create["error"]
    assert any("\u4e00" <= ch <= "\u9fff" for ch in lc_err_create["error"])

    lc_err_table = json.loads(
        await table_tool.ainvoke({"show_columns": "rsi_14d"}, config=alice_cfg)
    )
    assert lc_err_table["ok"] is False
    assert lc_err_table["code"] == "invalid_arguments"
    assert "show_columns" in lc_err_table["error"]

    lc_err_query = json.loads(
        await query_tool.ainvoke({"limit": "ten"}, config=alice_cfg)
    )
    assert lc_err_query["ok"] is False
    assert lc_err_query["code"] == "invalid_arguments"
    assert "limit" in lc_err_query["error"]

    # 3. Create custom column
    create_args = {
        "action": "create_column",
        "slug": "corr_tlt_252d",
        "label": "TLT 252日相关性",
        "format_type": "number",
        "decimals": 2,
        "formula_spec": {
            "kind": "series_op",
            "op": "rolling_corr",
            "window_days": 252,
            "benchmark": "TLT",
        },
    }
    create_raw_out = await create_tool.ainvoke(create_args, config=alice_cfg)
    ok_res = json.loads(create_raw_out)
    assert ok_res["ok"] is True
    assert ok_res["column_key"] == "custom:corr_tlt_252d"

    # 4. `watchlist_apply_table_state` uniformly uses `range_52w` across show & sort
    ts_range = json.loads(
        await table_tool.ainvoke(
            {
                "show_columns": ["range_52w", "custom:corr_tlt_252d"],
                "sort_by": "range_52w",
                "sort_dir": "desc",
                "tier_filter": "watch",
            },
            config=alice_cfg,
        )
    )
    assert ts_range["ok"] is True
    assert ts_range["table_state"]["show_columns"] == ["range_52w", "custom:corr_tlt_252d"]
    assert ts_range["table_state"]["sort"] == {"column": "range_52w", "direction": "desc"}

    # Passing metric alias `position_52w` also canonicalizes to `range_52w` in table directive
    ts_alias = json.loads(
        await table_tool.ainvoke({"sort_by": "position_52w", "sort_dir": "asc"}, config=alice_cfg)
    )
    assert ts_alias["ok"] is True
    assert ts_alias["table_state"]["sort"] == {"column": "range_52w", "direction": "asc"}

    # Bob cannot reference Alice's custom column
    ts_foreign = json.loads(
        await table_tool.ainvoke({"sort_by": "custom:corr_tlt_252d"}, config=bob_cfg)
    )
    assert ts_foreign["ok"] is False
    assert ts_foreign["code"] == "cross_user_or_unknown_col_ref"

    # 5. `watchlist_query_metrics` maps `range_52w` -> `position_52w` on sort value extraction
    nvda_bars = _make_daily_bars(260, start_price=130.0, drift=0.002, osc=0.02, phase=0.0)
    aapl_bars = _make_daily_bars(260, start_price=210.0, drift=-0.001, osc=0.02, phase=math.pi)
    tlt_bars = _make_daily_bars(260, start_price=92.0, drift=0.0003, osc=0.02, phase=0.0)

    store.coverage_rows["alice"] = [
        {
            "ticker": "NVDA",
            "name": "NVIDIA",
            "tier": "core",
            "tags": ["conviction"],
            "is_private": False,
        },
        {
            "ticker": "AAPL",
            "name": "Apple",
            "tier": "watch",
            "tags": ["consumer"],
            "is_private": False,
        },
    ]
    monkeypatch.setattr(
        coverage_db,
        "get_earnings_calendar_mirror",
        create_autospec(coverage_db.get_earnings_calendar_mirror, return_value=None),
    )
    mkt_prov = create_autospec(MarketDataProvider, instance=True)

    async def _snaps(
        symbols: list[str], asset_type: str = "stocks", user_id: str | None = None
    ) -> list[dict[str, Any]]:
        _ = (asset_type, user_id)
        sym = symbols[0]
        p = nvda_bars[-1]["close"] if sym == "NVDA" else aapl_bars[-1]["close"]
        return [{"symbol": sym, "price": p, "previous_close": p * 0.99, "currency": "USD"}]

    async def _daily(
        symbol: str,
        from_date: str | None = None,
        to_date: str | None = None,
        is_index: bool = False,
        user_id: str | None = None,
    ) -> list[dict[str, Any]]:
        _ = (from_date, to_date, is_index, user_id)
        return {"NVDA": nvda_bars, "AAPL": aapl_bars, "TLT": tlt_bars}.get(symbol, [])

    mkt_prov.get_snapshots.side_effect = _snaps
    mkt_prov.get_daily.side_effect = _daily
    monkeypatch.setattr(
        metrics_mod,
        "_resolve_provider_and_key",
        create_autospec(
            metrics_mod._resolve_provider_and_key,
            return_value=(mkt_prov, "yfinance", True),
        ),
    )
    monkeypatch.setattr(
        metrics_mod,
        "_resolve_financial_provider",
        create_autospec(
            metrics_mod._resolve_financial_provider,
            return_value=FinancialDataProvider(financial=None),
        ),
    )
    monkeypatch.setattr(
        consensus_mod.WatchlistConsensusAdapter,
        "get_valuation",
        create_autospec(
            consensus_mod.WatchlistConsensusAdapter.get_valuation,
            return_value={"status": "ok", "pe_fy1": 30.5, "pe_fy2": 24.0, "eps_growth_fy2": 27.1},
        ),
    )

    query_args = {"sort_by": "range_52w", "sort_dir": "desc", "tag": None, "wait_for_cold": True}
    query_raw_out = await query_tool.ainvoke(query_args, config=alice_cfg)
    q_res = json.loads(query_raw_out)
    assert q_res["ok"] is True
    assert q_res["returned_count"] == 2
    assert q_res["rows"][0]["position_52w"] >= q_res["rows"][1]["position_52w"]


# ---------------------------------------------------------------------------
# 8. Settings registry separation check (Row 13)
# ---------------------------------------------------------------------------
def test_settings_registry_separates_custom_column_create_and_patch() -> None:
    """Row 13: PATCH fields registered separately (changed via watchlist_manage_columns); create tool registered separately."""
    repo_root = Path(__file__).resolve().parents[4]
    data = yaml.safe_load((repo_root / "src" / "dalton" / "settings_registry.yaml").read_text("utf-8"))
    by_key = {item["key"]: item for item in data["settings"]}

    assert "dalton.watchlist.custom_column" not in by_key
    create_entry = by_key["dalton.watchlist.custom_column.create"]
    update_entry = by_key["dalton.watchlist.custom_column.update"]

    assert create_entry["cos"] == "tool:watchlist_manage_columns"
    assert "routes" not in create_entry
    assert update_entry["cos"] == "tool:watchlist_manage_columns"
    assert update_entry["routes"] == ["PATCH /api/v1/dalton/watchlist/custom-columns/{column_id}"]
    assert set(update_entry["route_fields"]) == {
        "label",
        "description",
        "format_type",
        "decimals",
        "formula_spec",
    }


# ---------------------------------------------------------------------------
# 9. 300-symbol performance & 429 resilience benchmark (§11 #2)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_300_symbols_hot_cold_and_429_rate_limit_with_custom_columns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Measure 300-symbol watchlist + custom columns across cold cache, hot cache, and simulated 429."""
    metrics_mod._clear_metrics_cache_for_tests()
    tickers = [f"STK{i:03d}" for i in range(1, 301)]
    rows = [
        {
            "ticker": sym,
            "name": f"Company {sym}",
            "tier": "core" if idx < 50 else ("watch" if idx < 200 else "radar"),
            "is_private": False,
        }
        for idx, sym in enumerate(tickers)
    ]
    bars_map = {
        sym: _make_daily_bars(260, start_price=50.0 + (idx % 100), phase=(idx % 7) * 0.4)
        for idx, sym in enumerate(tickers)
    }
    tlt_bars = _make_daily_bars(260, start_price=95.0, phase=0.0)

    custom_cols = [
        {
            "column_id": str(uuid.uuid4()),
            "user_id": "bench_user",
            "slug": "corr_tlt_252d",
            "label": "TLT 252日相关性",
            "format_type": "number",
            "decimals": 2,
            "formula_spec": {
                "kind": "series_op",
                "op": "rolling_corr",
                "window_days": 252,
                "benchmark": "TLT",
            },
            "is_pure_market_spec": True,
        },
        {
            "column_id": str(uuid.uuid4()),
            "user_id": "bench_user",
            "slug": "dd_52w",
            "label": "距52周高点回撤",
            "format_type": "percent",
            "decimals": 1,
            "formula_spec": {
                "kind": "series_op",
                "op": "drawdown_from_high",
                "window_days": 252,
            },
            "is_pure_market_spec": True,
        },
    ]

    monkeypatch.setattr(
        coverage_db,
        "list_coverage_rows",
        create_autospec(coverage_db.list_coverage_rows, return_value=rows),
    )
    monkeypatch.setattr(
        coverage_db,
        "get_earnings_calendar_mirror",
        create_autospec(coverage_db.get_earnings_calendar_mirror, return_value=None),
    )
    monkeypatch.setattr(
        metrics_mod,
        "list_custom_columns",
        create_autospec(metrics_mod.list_custom_columns, return_value=custom_cols),
    )

    # --- Scenario A: Cold cache (bounded concurrency) ---
    active_bar_fetches = {"cur": 0, "peak": 0}
    mkt_cold = create_autospec(MarketDataProvider, instance=True)

    async def _cold_snaps(
        symbols: list[str], asset_type: str = "stocks", user_id: str | None = None
    ) -> list[dict[str, Any]]:
        _ = (asset_type, user_id)
        await asyncio.sleep(0.001)
        sym = symbols[0]
        p = bars_map[sym][-1]["close"]
        return [{"symbol": sym, "price": p, "previous_close": p * 0.99, "currency": "USD"}]

    async def _cold_daily(
        symbol: str,
        from_date: str | None = None,
        to_date: str | None = None,
        is_index: bool = False,
        user_id: str | None = None,
    ) -> list[dict[str, Any]]:
        _ = (from_date, to_date, is_index, user_id)
        active_bar_fetches["cur"] += 1
        active_bar_fetches["peak"] = max(active_bar_fetches["peak"], active_bar_fetches["cur"])
        try:
            await asyncio.sleep(0.002)
            return tlt_bars if symbol == "TLT" else bars_map.get(symbol, [])
        finally:
            active_bar_fetches["cur"] -= 1

    mkt_cold.get_snapshots.side_effect = _cold_snaps
    mkt_cold.get_daily.side_effect = _cold_daily
    orig_resolve_provider = metrics_mod._resolve_provider_and_key
    monkeypatch.setattr(
        metrics_mod,
        "_resolve_provider_and_key",
        create_autospec(
            orig_resolve_provider,
            return_value=(mkt_cold, "yfinance", True),
        ),
    )
    monkeypatch.setattr(
        metrics_mod,
        "_resolve_financial_provider",
        create_autospec(
            metrics_mod._resolve_financial_provider,
            return_value=FinancialDataProvider(financial=None),
        ),
    )

    svc = metrics_mod.WatchlistMetricsService()
    t0_cold = time.perf_counter()
    res_cold = await svc.get_metrics_for_user(
        "bench_user",
        wait_for_cold=True,
        include_valuation=False,
    )
    cold_ms = (time.perf_counter() - t0_cold) * 1000.0
    assert res_cold["ok"] is True
    assert len(res_cold["items"]) == 300
    assert active_bar_fetches["peak"] <= metrics_mod.MAX_BAR_CONCURRENCY
    assert all(
        res_cold["items"][s]["custom_columns"]["corr_tlt_252d"] is not None
        and res_cold["items"][s]["custom_columns"]["dd_52w"] is not None
        for s in tickers
    )
    assert cold_ms < 5000.0

    # --- Scenario B: Hot cache (zero upstream calls) ---
    mkt_cold.get_snapshots.reset_mock()
    mkt_cold.get_daily.reset_mock()
    t0_hot = time.perf_counter()
    res_hot = await svc.get_metrics_for_user(
        "bench_user",
        wait_for_cold=False,
        include_valuation=False,
    )
    hot_ms = (time.perf_counter() - t0_hot) * 1000.0
    assert res_hot["ok"] is True
    assert len(res_hot["items"]) == 300
    assert res_hot["pending_symbols"] == []
    assert mkt_cold.get_snapshots.call_count == 0
    assert mkt_cold.get_daily.call_count == 0
    assert all(
        res_hot["items"][s]["custom_columns"]["corr_tlt_252d"] is not None
        for s in tickers
    )
    assert hot_ms < 500.0

    # --- Scenario C: Simulated upstream HTTP 429 rate limiting on 30% of symbols ---
    metrics_mod._clear_metrics_cache_for_tests()
    throttled = set(tickers[:90])
    mkt_429 = create_autospec(MarketDataProvider, instance=True)

    async def _snaps_429(
        symbols: list[str], asset_type: str = "stocks", user_id: str | None = None
    ) -> list[dict[str, Any]]:
        _ = (asset_type, user_id)
        sym = symbols[0]
        if sym in throttled:
            raise RuntimeError("HTTP 429 Too Many Requests")
        p = bars_map[sym][-1]["close"]
        return [{"symbol": sym, "price": p, "previous_close": p * 0.99, "currency": "USD"}]

    async def _daily_429(
        symbol: str,
        from_date: str | None = None,
        to_date: str | None = None,
        is_index: bool = False,
        user_id: str | None = None,
    ) -> list[dict[str, Any]]:
        _ = (from_date, to_date, is_index, user_id)
        if symbol in throttled:
            raise RuntimeError("HTTP 429 Too Many Requests")
        return tlt_bars if symbol == "TLT" else bars_map.get(symbol, [])

    mkt_429.get_snapshots.side_effect = _snaps_429
    mkt_429.get_daily.side_effect = _daily_429
    monkeypatch.setattr(
        metrics_mod,
        "_resolve_provider_and_key",
        create_autospec(
            orig_resolve_provider,
            return_value=(mkt_429, "yfinance", True),
        ),
    )

    t0_429 = time.perf_counter()
    res_429 = await svc.get_metrics_for_user(
        "bench_user",
        wait_for_cold=True,
        include_valuation=False,
    )
    rl_ms = (time.perf_counter() - t0_429) * 1000.0
    assert res_429["ok"] is True
    assert len(res_429["items"]) == 300
    assert set(res_429["pending_symbols"]) == throttled
    ok_syms = [s for s in tickers if s not in throttled]
    assert len(ok_syms) == 210
    assert all(
        res_429["items"][s]["status"] == "ok"
        and res_429["items"][s]["custom_columns"]["corr_tlt_252d"] is not None
        for s in ok_syms
    )
    assert all(
        res_429["items"][s]["status"] == "warming"
        and res_429["items"][s]["custom_columns"]["corr_tlt_252d"] is None
        for s in throttled
    )
    assert rl_ms < 5000.0
    bars_map.clear()
    metrics_mod._clear_metrics_cache_for_tests()
    gc.collect()


# ---------------------------------------------------------------------------
# 12. Round 3 Item 3: Pre-submission deadline (thread-pool queue overflow) &
#     post-lock deadline check (cache lock wait timeout)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r3_item3_threadpool_queue_timeout_and_cache_lock_wait_timeout() -> None:
    """R3 Item 3:
    1. When thread-pool queuing exceeds the budget, `evaluate_custom_columns_async`
       times out within the pre-submission deadline AND the late-starting worker writes
       ZERO entries to `_CUSTOM_COL_VALUE_CACHE`.
    2. When waiting on `_CUSTOM_COL_CACHE_LOCK` pushes past deadline, `_cache_put_many`
       re-checks deadline after acquiring the lock, raises `CustomColumnTimeoutError`,
       and writes ZERO entries to `_CUSTOM_COL_VALUE_CACHE`.
    """
    from concurrent.futures import ThreadPoolExecutor

    cc_mod._clear_custom_column_cache_for_tests()
    bars = _make_daily_bars(60)
    col = {
        "user_id": "alice",
        "slug": "dd_20",
        "decimals": 2,
        "formula_spec": {"kind": "series_op", "op": "drawdown_from_high", "window_days": 20},
    }

    # --- 1. Thread-pool queuing exceeds budget ---
    blocker_started = threading.Event()
    release_blocker = threading.Event()
    single_pool = ThreadPoolExecutor(max_workers=1)
    loop = asyncio.get_running_loop()
    orig_executor = getattr(loop, "_default_executor", None)
    loop.set_default_executor(single_pool)
    try:
        def _block_worker() -> None:
            blocker_started.set()
            release_blocker.wait(timeout=2.0)

        blocker_fut = loop.run_in_executor(single_pool, _block_worker)
        assert blocker_started.wait(timeout=1.0)

        t0 = time.monotonic()
        with pytest.raises(cc_mod.CustomColumnTimeoutError):
            await cc_mod.evaluate_custom_columns_async(
                user_id="alice",
                columns=[col],
                symbols=["NVDA"],
                bars_by_symbol={"NVDA": bars},
                timeout_seconds=0.06,
                use_cache=True,
            )
        elapsed = time.monotonic() - t0
        assert elapsed < 0.25, f"Expected timeout near 0.06s, took {elapsed:.3f}s"

        # Release the worker so the queued evaluate_columns job actually runs on the worker thread;
        # it MUST observe the expired shared deadline immediately and write ZERO cache entries.
        release_blocker.set()
        await blocker_fut
        # Drain the queued task on the 1-worker pool
        await loop.run_in_executor(single_pool, lambda: None)
        assert len(cc_mod._CUSTOM_COL_VALUE_CACHE) == 0
    finally:
        release_blocker.set()
        if orig_executor is not None:
            loop.set_default_executor(orig_executor)
        else:
            loop._default_executor = None
        single_pool.shutdown(wait=True)

    # --- 2. Timeout while waiting to acquire `_CUSTOM_COL_CACHE_LOCK` ---
    cc_mod._clear_custom_column_cache_for_tests()
    lock_acquired = threading.Event()
    release_lock = threading.Event()

    def _hold_cache_lock() -> None:
        with cc_mod._CUSTOM_COL_CACHE_LOCK:
            lock_acquired.set()
            release_lock.wait(timeout=2.0)

    holder = threading.Thread(target=_hold_cache_lock, daemon=True)
    holder.start()
    assert lock_acquired.wait(timeout=1.0)

    def _release_after_budget() -> None:
        time.sleep(0.14)
        release_lock.set()

    releaser = threading.Thread(target=_release_after_budget, daemon=True)
    releaser.start()
    try:
        # `evaluate_columns` computes fast, then blocks on `_CUSTOM_COL_CACHE_LOCK` inside `_cache_put_many`
        # until after the 0.06s deadline expires -> MUST raise and MUST NOT populate cache!
        with pytest.raises(cc_mod.CustomColumnTimeoutError):
            cc_mod.CustomColumnEngine.evaluate_columns(
                user_id="alice",
                columns=[col],
                symbols=["NVDA"],
                bars_by_symbol={"NVDA": bars},
                timeout_seconds=0.06,
                use_cache=True,
            )
        assert len(cc_mod._CUSTOM_COL_VALUE_CACHE) == 0
    finally:
        release_lock.set()
        holder.join(timeout=2.0)
        releaser.join(timeout=2.0)


# ---------------------------------------------------------------------------
# 14. Round 3 Item 5: Transitive DAG benchmark & daily-history cache invalidation,
#     plus skipping cache for unversionable bar histories
# ---------------------------------------------------------------------------
def test_r3_item5_dag_benchmark_and_history_version_cache_invalidation() -> None:
    """R3 Item 5:
    - Downstream column `corr_x100` depends on `custom:base_corr` (which references benchmark `TLT`)
      and has NO benchmark of its own.
    - Updating `TLT` (both last bar AND an earlier historical bar with identical last bar)
      invalidates BOTH `base_corr` and `corr_x100` immediately.
    - Revising an earlier daily bar on `NVDA` (identical last bar) invalidates cache.
    - Undated/unversionable bars bypass cache completely (zero cache writes).
    """
    cc_mod._clear_custom_column_cache_for_tests()
    nvda_bars = _make_daily_bars(120, start_price=100.0, drift=0.002, osc=0.02, phase=0.0)
    tlt_v1 = _make_daily_bars(120, start_price=95.0, drift=0.0005, osc=0.025, phase=0.2)
    # tlt_v2 alters ONLY middle historical bars (last bar date/close/length are IDENTICAL to tlt_v1!)
    tlt_v2 = [dict(b) for b in tlt_v1]
    for idx in range(60, 115):
        tlt_v2[idx]["close"] = round(tlt_v2[idx]["close"] * (1.0 + (0.04 if idx % 2 == 0 else -0.04)), 4)
    assert tlt_v2[-1] == tlt_v1[-1] and len(tlt_v2) == len(tlt_v1)

    col_base = {
        "user_id": "alice",
        "slug": "base_corr",
        "decimals": 4,
        "formula_spec": {
            "kind": "series_op",
            "op": "rolling_corr",
            "window_days": 60,
            "benchmark": "TLT",
        },
    }
    col_downstream = {
        "user_id": "alice",
        "slug": "corr_x100",
        "decimals": 2,
        "formula_spec": {
            "kind": "binary_op",
            "op": "mul",
            "left": {"kind": "col_ref", "ref": "custom:base_corr"},
            "right": {"kind": "const", "value": 100.0},
        },
    }

    out_v1 = cc_mod.CustomColumnEngine.evaluate_columns(
        user_id="alice",
        columns=[col_base, col_downstream],
        symbols=["NVDA"],
        bars_by_symbol={"NVDA": nvda_bars},
        benchmark_bars={"TLT": tlt_v1},
        use_cache=True,
    )["NVDA"]
    assert out_v1["base_corr"] is not None and out_v1["corr_x100"] is not None
    assert len(cc_mod._CUSTOM_COL_VALUE_CACHE) == 2

    # Reference without cache for updated benchmark tlt_v2
    ref_v2 = cc_mod.CustomColumnEngine.evaluate_columns(
        user_id="alice",
        columns=[col_base, col_downstream],
        symbols=["NVDA"],
        bars_by_symbol={"NVDA": nvda_bars},
        benchmark_bars={"TLT": tlt_v2},
        use_cache=False,
    )["NVDA"]
    assert ref_v2["corr_x100"] != out_v1["corr_x100"]

    # Cached evaluation with tlt_v2 MUST refresh BOTH upstream base_corr AND downstream corr_x100!
    out_v2 = cc_mod.CustomColumnEngine.evaluate_columns(
        user_id="alice",
        columns=[col_base, col_downstream],
        symbols=["NVDA"],
        bars_by_symbol={"NVDA": nvda_bars},
        benchmark_bars={"TLT": tlt_v2},
        use_cache=True,
    )["NVDA"]
    assert out_v2["base_corr"] == ref_v2["base_corr"]
    assert out_v2["corr_x100"] == ref_v2["corr_x100"]

    # Unversionable bars (missing date field) -> computes cleanly, writes ZERO entries to cache
    cc_mod._clear_custom_column_cache_for_tests()
    undated_bars = [{"close": b["close"], "high": b["high"], "low": b["low"], "volume": b["volume"]} for b in nvda_bars]
    dd_col = {
        "user_id": "alice",
        "slug": "dd_20",
        "decimals": 2,
        "formula_spec": {"kind": "series_op", "op": "drawdown_from_high", "window_days": 20},
    }
    res_undated = cc_mod.CustomColumnEngine.evaluate_columns(
        user_id="alice",
        columns=[dd_col],
        symbols=["NVDA"],
        bars_by_symbol={"NVDA": undated_bars},
        use_cache=True,
    )["NVDA"]
    assert res_undated["dd_20"] is not None
    assert len(cc_mod._CUSTOM_COL_VALUE_CACHE) == 0


# ---------------------------------------------------------------------------
# 15. Round 3 Item 7: wait_for_cold=False marks cold long bars / benchmarks
#     pending and transitions cold -> warm on re-poll
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r3_item7_wait_for_cold_false_long_bars_and_benchmark_cold_to_warm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3 Item 7:
    - Under `wait_for_cold=False`, when 420d bars & snapshot are already warm but long-window
      daily bars or external benchmark bars are still warming in the background, the response
      marks affected symbols in `pending_symbols` (and benchmarks in `pending_benchmark_symbols`).
    - Once background warmup finishes, the next `wait_for_cold=False` poll returns empty
      `pending_symbols`/`pending_benchmark_symbols` and populated custom column values.
    """
    metrics_mod._clear_metrics_cache_for_tests()
    cc_mod._clear_custom_column_cache_for_tests()

    bars_long = _make_daily_bars(560, start_price=100.0, drift=0.001, osc=0.02, phase=0.1)
    bars_420 = bars_long[-290:]
    tlt_long = _make_daily_bars(560, start_price=92.0, drift=0.0004, osc=0.02, phase=1.2)

    rows = [{"ticker": "NVDA", "name": "NVIDIA", "tier": "core", "is_private": False}]
    monkeypatch.setattr(
        coverage_db,
        "list_coverage_rows",
        create_autospec(coverage_db.list_coverage_rows, return_value=rows),
    )
    monkeypatch.setattr(
        coverage_db,
        "get_earnings_calendar_mirror",
        create_autospec(coverage_db.get_earnings_calendar_mirror, return_value=None),
    )

    # Pre-warm NVDA 420d bars and snapshot so ONLY long bars & benchmark TLT are cold
    ck_420 = metrics_mod._bars_cache_key(
        "NVDA", provider_name="yfinance", split_adjusted=True, min_calendar_days=420
    )
    await metrics_mod._write_bars_to_cache(ck_420, bars_420)
    metrics_mod._SNAPSHOT_CACHE["NVDA"] = (
        time.monotonic(),
        {"symbol": "NVDA", "price": bars_420[-1]["close"], "previous_close": bars_420[-2]["close"], "currency": "USD"},
    )

    warmup_gate = asyncio.Event()
    mkt_prov = create_autospec(MarketDataProvider, instance=True)

    async def _daily_gated(
        symbol: str,
        from_date: str | None = None,
        to_date: str | None = None,
        is_index: bool = False,
        user_id: str | None = None,
    ) -> list[dict[str, Any]]:
        _ = (from_date, to_date, is_index, user_id)
        await warmup_gate.wait()
        return tlt_long if symbol == "TLT" else bars_long

    mkt_prov.get_daily.side_effect = _daily_gated
    mkt_prov.get_snapshots.return_value = []
    monkeypatch.setattr(
        metrics_mod,
        "_resolve_provider_and_key",
        create_autospec(
            metrics_mod._resolve_provider_and_key,
            return_value=(mkt_prov, "yfinance", True),
        ),
    )
    monkeypatch.setattr(
        metrics_mod,
        "_resolve_financial_provider",
        create_autospec(
            metrics_mod._resolve_financial_provider,
            return_value=FinancialDataProvider(financial=None),
        ),
    )

    long_corr_col = {
        "column_id": str(uuid.uuid4()),
        "user_id": "u_warm",
        "slug": "corr_tlt_500",
        "label": "TLT 500日相关性",
        "format_type": "number",
        "decimals": 2,
        "formula_spec": {
            "kind": "series_op",
            "op": "rolling_corr",
            "window_days": 500,
            "benchmark": "TLT",
        },
    }
    orig_list_custom_columns = metrics_mod.list_custom_columns
    monkeypatch.setattr(
        metrics_mod,
        "list_custom_columns",
        create_autospec(orig_list_custom_columns, return_value=[long_corr_col]),
    )

    svc = metrics_mod.WatchlistMetricsService()

    # 1. Cold pass (`wait_for_cold=False`): NVDA long bars & TLT benchmark are warming -> pending!
    res_cold = await svc.get_metrics_for_user(
        "u_warm", wait_for_cold=False, include_valuation=False
    )
    assert res_cold["ok"] is True
    assert res_cold["pending_symbols"] == ["NVDA"]
    assert res_cold["pending_benchmark_symbols"] == ["TLT"]
    assert res_cold["items"]["NVDA"]["custom_columns"]["corr_tlt_500"] is None

    # 2. Release background warmup tasks and wait for them to complete
    warmup_gate.set()
    inflight = list(metrics_mod._INFLIGHT_BARS.values())
    if inflight:
        await asyncio.gather(*inflight)

    # 3. Warm pass (`wait_for_cold=False`): pending clears and custom column is populated!
    res_warm = await svc.get_metrics_for_user(
        "u_warm", wait_for_cold=False, include_valuation=False
    )
    assert res_warm["ok"] is True
    assert res_warm["pending_symbols"] == []
    assert res_warm["pending_benchmark_symbols"] == []
    assert isinstance(res_warm["items"]["NVDA"]["custom_columns"]["corr_tlt_500"], float)

    # 4. Also verify long-bars-only (no benchmark) marks NVDA pending while warming
    metrics_mod._clear_metrics_cache_for_tests()
    await metrics_mod._write_bars_to_cache(ck_420, bars_420)
    metrics_mod._SNAPSHOT_CACHE["NVDA"] = (
        time.monotonic(),
        {"symbol": "NVDA", "price": bars_420[-1]["close"], "previous_close": bars_420[-2]["close"], "currency": "USD"},
    )
    warmup_gate.clear()
    long_dd_col = {
        "column_id": str(uuid.uuid4()),
        "user_id": "u_warm",
        "slug": "dd_500",
        "label": "500日回撤",
        "format_type": "percent",
        "decimals": 1,
        "formula_spec": {"kind": "series_op", "op": "drawdown_from_high", "window_days": 500},
    }
    monkeypatch.setattr(
        metrics_mod,
        "list_custom_columns",
        create_autospec(orig_list_custom_columns, return_value=[long_dd_col]),
    )
    res_long_cold = await svc.get_metrics_for_user(
        "u_warm", wait_for_cold=False, include_valuation=False
    )
    assert res_long_cold["pending_symbols"] == ["NVDA"]
    assert res_long_cold["pending_benchmark_symbols"] == []
    assert res_long_cold["items"]["NVDA"]["custom_columns"]["dd_500"] is None

    warmup_gate.set()
    inflight2 = list(metrics_mod._INFLIGHT_BARS.values())
    if inflight2:
        await asyncio.gather(*inflight2)

    res_long_warm = await svc.get_metrics_for_user(
        "u_warm", wait_for_cold=False, include_valuation=False
    )
    assert res_long_warm["pending_symbols"] == []
    assert isinstance(res_long_warm["items"]["NVDA"]["custom_columns"]["dd_500"], float)
    metrics_mod._clear_metrics_cache_for_tests()
    cc_mod._clear_custom_column_cache_for_tests()



# ---------------------------------------------------------------------------
# 18. Round 4 Item 3: Atomic cache publish step (zero writes on publish timeout)
# ---------------------------------------------------------------------------
def test_r4_item3_atomic_cache_publish_phase_timeout_zero_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4 Item 3 (Codex Row 4):
    Directly exercises the cache publish phase (`_cache_put_many` / `evaluate_columns` publish)
    rather than blocking in `_cache_get`:
    1. `_cache_get` completes with zero contention, then `_CUSTOM_COL_CACHE_LOCK` is held past
       deadline right before `_cache_put_many` -> raises `CustomColumnTimeoutError`, 0 entries written.
    2. `_cache_put_many` acquires `_CUSTOM_COL_CACHE_LOCK` BEFORE deadline, then monotonic clock
       crosses deadline DURING eviction (before the single commit decision) -> raises
       `CustomColumnTimeoutError`, strictly 0 entries from the batch written.
    """
    cc_mod._clear_custom_column_cache_for_tests()
    bars = _make_daily_bars(60)
    col = {
        "user_id": "alice",
        "slug": "dd_20",
        "decimals": 2,
        "formula_spec": {"kind": "series_op", "op": "drawdown_from_high", "window_days": 20},
    }

    # --- Case 1: Lock contention specifically at publish phase (AFTER `_cache_get` succeeded) ---
    cache_get_calls = 0
    orig_cache_get = cc_mod._cache_get
    orig_cache_put_many = cc_mod._cache_put_many
    lock_acquired = threading.Event()
    release_lock = threading.Event()
    holder_thread: list[threading.Thread] = []

    def _wrapped_cache_get(cache_key: str, now_m: float) -> float | None:
        nonlocal cache_get_calls
        cache_get_calls += 1
        return orig_cache_get(cache_key, now_m)

    def _wrapped_put_many(
        entries: Any,
        now_m: float | None = None,
        *,
        deadline: float | None = None,
    ) -> None:
        assert cache_get_calls >= 1  # Prove `_cache_get` already completed cleanly

        def _hold_lock() -> None:
            with cc_mod._CUSTOM_COL_CACHE_LOCK:
                lock_acquired.set()
                release_lock.wait(timeout=2.0)

        t = threading.Thread(target=_hold_lock, daemon=True)
        holder_thread.append(t)
        t.start()
        assert lock_acquired.wait(timeout=1.0)
        threading.Timer(0.12, release_lock.set).start()
        return orig_cache_put_many(entries, now_m=now_m, deadline=deadline)

    monkeypatch.setattr(
        cc_mod,
        "_cache_get",
        create_autospec(orig_cache_get, side_effect=_wrapped_cache_get),
    )
    monkeypatch.setattr(
        cc_mod,
        "_cache_put_many",
        create_autospec(orig_cache_put_many, side_effect=_wrapped_put_many),
    )
    try:
        with pytest.raises(cc_mod.CustomColumnTimeoutError):
            cc_mod.CustomColumnEngine.evaluate_columns(
                user_id="alice",
                columns=[col],
                symbols=["NVDA"],
                bars_by_symbol={"NVDA": bars},
                timeout_seconds=0.05,
                use_cache=True,
            )
        assert cache_get_calls == 1
        assert len(cc_mod._CUSTOM_COL_VALUE_CACHE) == 0
    finally:
        release_lock.set()
        for t in holder_thread:
            t.join(timeout=2.0)

    # --- Case 2: Lock acquired BEFORE deadline, deadline crossed DURING eviction before commit ---
    cc_mod._clear_custom_column_cache_for_tests()
    monkeypatch.setattr(cc_mod, "_cache_put_many", orig_cache_put_many)
    monkeypatch.setattr(cc_mod, "_cache_get", orig_cache_get)

    fake_clock = [100.0]
    orig_monotonic = cc_mod.time.monotonic
    orig_evict = cc_mod._evict_expired_cache_entries_locked

    def _evict_crosses_deadline(now_m: float) -> None:
        orig_evict(now_m)
        # Advance clock past deadline (100.0 + 0.05 = 100.05) during eviction BEFORE commit!
        fake_clock[0] = 100.20

    monkeypatch.setattr(
        cc_mod.time,
        "monotonic",
        create_autospec(orig_monotonic, side_effect=lambda: fake_clock[0]),
    )
    monkeypatch.setattr(
        cc_mod,
        "_evict_expired_cache_entries_locked",
        create_autospec(orig_evict, side_effect=_evict_crosses_deadline),
    )

    with pytest.raises(cc_mod.CustomColumnTimeoutError):
        cc_mod._cache_put_many(
            {"k1": 1.25, "k2": 2.50, "k3": 3.75},
            deadline=100.05,
        )
    # Strictly ZERO entries of the batch were written to the shared cache!
    assert len(cc_mod._CUSTOM_COL_VALUE_CACHE) == 0


# ---------------------------------------------------------------------------
# 19. Round 4 Item 4: Lossless bar fingerprint refreshes downstream on sub-1e-6 revision
# ---------------------------------------------------------------------------
def test_r4_item4_lossless_bar_fingerprint_sub_6_decimal_revision_refreshes_downstream() -> None:
    """R4 Item 4 (Codex Row 5):
    Revising a historical close from `0.1000001` to `0.1000004` (both identical under `:.6f`)
    must produce a distinct lossless fingerprint and refresh BOTH upstream and downstream
    amplifying custom columns immediately under `use_cache=True`.
    """
    cc_mod._clear_custom_column_cache_for_tests()
    base_dates = [date(2025, 1, 2) + timedelta(days=i) for i in range(40)]

    def _make_penny_bars(rev_close: float) -> list[dict[str, Any]]:
        out = []
        for idx, d in enumerate(base_dates):
            px = rev_close if idx == 20 else 0.1 + idx * 0.001
            out.append({"date": d.isoformat(), "close": px, "high": px * 1.01, "low": px * 0.99, "volume": 1000.0})
        return out

    sym_v1 = _make_penny_bars(0.1000001)
    sym_v2 = _make_penny_bars(0.1000004)
    bench_v1 = _make_penny_bars(0.1000001)
    bench_v2 = _make_penny_bars(0.1000004)

    # Confirm the two revised values collide under naive `:.6f` yet differ under lossless encoding
    assert f"{0.1000001:.6f}" == f"{0.1000004:.6f}"
    assert cc_mod._bars_history_version(sym_v1, symbol="NVDA") != cc_mod._bars_history_version(sym_v2, symbol="NVDA")

    col_up = {
        "user_id": "alice",
        "slug": "sma_dev_30",
        "decimals": 4,
        "formula_spec": {"kind": "series_op", "op": "sma_deviation", "window_days": 30},
    }
    col_down = {
        "user_id": "alice",
        "slug": "amp_dev",
        "decimals": 4,
        "formula_spec": {
            "kind": "binary_op",
            "op": "mul",
            "left": {"kind": "col_ref", "ref": "custom:sma_dev_30"},
            "right": {"kind": "const", "value": 100000.0},
        },
    }
    col_bench_up = {
        "user_id": "alice",
        "slug": "rel_ret_20",
        "decimals": 4,
        "formula_spec": {
            "kind": "series_op",
            "op": "relative_return",
            "window_days": 20,
            "benchmark": "TLT",
        },
    }
    col_bench_down = {
        "user_id": "alice",
        "slug": "amp_rel_ret",
        "decimals": 4,
        "formula_spec": {
            "kind": "binary_op",
            "op": "mul",
            "left": {"kind": "col_ref", "ref": "custom:rel_ret_20"},
            "right": {"kind": "const", "value": 100000.0},
        },
    }

    # 1. Symbol sub-6-decimal revision refreshes downstream `amp_dev`
    out_s1 = cc_mod.CustomColumnEngine.evaluate_columns(
        user_id="alice",
        columns=[col_up, col_down],
        symbols=["NVDA"],
        bars_by_symbol={"NVDA": sym_v1},
        use_cache=True,
    )["NVDA"]
    ref_s2 = cc_mod.CustomColumnEngine.evaluate_columns(
        user_id="alice",
        columns=[col_up, col_down],
        symbols=["NVDA"],
        bars_by_symbol={"NVDA": sym_v2},
        use_cache=False,
    )["NVDA"]
    assert ref_s2["amp_dev"] != out_s1["amp_dev"]

    out_s2 = cc_mod.CustomColumnEngine.evaluate_columns(
        user_id="alice",
        columns=[col_up, col_down],
        symbols=["NVDA"],
        bars_by_symbol={"NVDA": sym_v2},
        use_cache=True,
    )["NVDA"]
    assert out_s2["amp_dev"] == ref_s2["amp_dev"]

    # 2. Benchmark sub-6-decimal revision refreshes downstream `amp_rel_ret`
    # Use window_days=19 so index 20 (`len-20`) is the start anchor of `relative_return`!
    col_bench_up["formula_spec"]["window_days"] = 19
    out_b1 = cc_mod.CustomColumnEngine.evaluate_columns(
        user_id="alice",
        columns=[col_bench_up, col_bench_down],
        symbols=["NVDA"],
        bars_by_symbol={"NVDA": sym_v1},
        benchmark_bars={"TLT": bench_v1},
        use_cache=True,
    )["NVDA"]
    ref_b2 = cc_mod.CustomColumnEngine.evaluate_columns(
        user_id="alice",
        columns=[col_bench_up, col_bench_down],
        symbols=["NVDA"],
        bars_by_symbol={"NVDA": sym_v1},
        benchmark_bars={"TLT": bench_v2},
        use_cache=False,
    )["NVDA"]
    assert ref_b2["amp_rel_ret"] != out_b1["amp_rel_ret"]

    out_b2 = cc_mod.CustomColumnEngine.evaluate_columns(
        user_id="alice",
        columns=[col_bench_up, col_bench_down],
        symbols=["NVDA"],
        bars_by_symbol={"NVDA": sym_v1},
        benchmark_bars={"TLT": bench_v2},
        use_cache=True,
    )["NVDA"]
    assert out_b2["amp_rel_ret"] == ref_b2["amp_rel_ret"]


# ---------------------------------------------------------------------------
# 20. Round 4 Item 5: Custom-column timeout + benchmark warmup -> pending_symbols & short-poll recovery
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r4_item5_timeout_during_benchmark_warmup_populates_pending_and_recovers_on_short_poll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4 Item 5 (Codex Row 6):
    - Symbol `NVDA` own 420d bars & snapshot are warm; ONLY external benchmark `TLT` is warming.
    - Simultaneously, `evaluate_custom_columns_async` times out (`CustomColumnTimeoutError`).
    - Response MUST STILL include `NVDA` in `pending_symbols` (independent of `custom_columns_error`),
      so client short-polling triggers; once `TLT` warmup completes, the short poll recovers the
      custom column value and clears `pending_symbols` and `pending_benchmark_symbols`.
    """
    metrics_mod._clear_metrics_cache_for_tests()
    cc_mod._clear_custom_column_cache_for_tests()

    nvda_bars = _make_daily_bars(290, start_price=100.0, drift=0.001, osc=0.02, phase=0.1)
    tlt_bars = _make_daily_bars(290, start_price=92.0, drift=0.0005, osc=0.02, phase=0.9)

    rows = [{"ticker": "NVDA", "name": "NVIDIA", "tier": "core", "is_private": False}]
    monkeypatch.setattr(
        coverage_db,
        "list_coverage_rows",
        create_autospec(coverage_db.list_coverage_rows, return_value=rows),
    )
    monkeypatch.setattr(
        coverage_db,
        "get_earnings_calendar_mirror",
        create_autospec(coverage_db.get_earnings_calendar_mirror, return_value=None),
    )

    # Pre-warm NVDA 420d bars & snapshot so ONLY external benchmark TLT is cold
    ck_nvda = metrics_mod._bars_cache_key(
        "NVDA", provider_name="yfinance", split_adjusted=True, min_calendar_days=420
    )
    await metrics_mod._write_bars_to_cache(ck_nvda, nvda_bars)
    metrics_mod._SNAPSHOT_CACHE["NVDA"] = (
        time.monotonic(),
        {"symbol": "NVDA", "price": nvda_bars[-1]["close"], "previous_close": nvda_bars[-2]["close"], "currency": "USD"},
    )

    warmup_gate = asyncio.Event()
    mkt_prov = create_autospec(MarketDataProvider, instance=True)

    async def _daily_gated(
        symbol: str,
        from_date: str | None = None,
        to_date: str | None = None,
        is_index: bool = False,
        user_id: str | None = None,
    ) -> list[dict[str, Any]]:
        _ = (from_date, to_date, is_index, user_id)
        await warmup_gate.wait()
        return tlt_bars if symbol == "TLT" else nvda_bars

    mkt_prov.get_daily.side_effect = _daily_gated
    mkt_prov.get_snapshots.return_value = []
    monkeypatch.setattr(
        metrics_mod,
        "_resolve_provider_and_key",
        create_autospec(
            metrics_mod._resolve_provider_and_key,
            return_value=(mkt_prov, "yfinance", True),
        ),
    )
    monkeypatch.setattr(
        metrics_mod,
        "_resolve_financial_provider",
        create_autospec(
            metrics_mod._resolve_financial_provider,
            return_value=FinancialDataProvider(financial=None),
        ),
    )

    bench_col = {
        "column_id": str(uuid.uuid4()),
        "user_id": "u_timeout_bench",
        "slug": "corr_tlt_60",
        "label": "TLT 60日相关性",
        "format_type": "number",
        "decimals": 2,
        "formula_spec": {
            "kind": "series_op",
            "op": "rolling_corr",
            "window_days": 60,
            "benchmark": "TLT",
        },
    }
    monkeypatch.setattr(
        metrics_mod,
        "list_custom_columns",
        create_autospec(metrics_mod.list_custom_columns, return_value=[bench_col]),
    )

    orig_eval_async = metrics_mod.evaluate_custom_columns_async
    call_count = 0

    async def _timeout_first_then_real(*args: Any, **kwargs: Any) -> dict[str, dict[str, float | None]]:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise cc_mod.CustomColumnTimeoutError()
        return await orig_eval_async(*args, **kwargs)

    monkeypatch.setattr(
        metrics_mod,
        "evaluate_custom_columns_async",
        create_autospec(orig_eval_async, side_effect=_timeout_first_then_real),
    )

    svc = metrics_mod.WatchlistMetricsService()

    # 1. First poll: custom columns time out WHILE external benchmark `TLT` is warming
    res_timeout = await svc.get_metrics_for_user(
        "u_timeout_bench", wait_for_cold=False, include_valuation=False
    )
    assert res_timeout["ok"] is True
    assert res_timeout["custom_columns_error"] is not None
    assert res_timeout["pending_benchmark_symbols"] == ["TLT"]
    assert res_timeout["pending_symbols"] == ["NVDA"]
    assert res_timeout["items"]["NVDA"]["custom_columns"]["corr_tlt_60"] is None

    # 2. Benchmark finishes warming in background
    warmup_gate.set()
    inflight = list(metrics_mod._INFLIGHT_BARS.values())
    if inflight:
        await asyncio.gather(*inflight)

    # 3. Short-interval subset poll for `res_timeout["pending_symbols"]` recovers the column value!
    res_recovered = await svc.get_metrics_for_user(
        "u_timeout_bench",
        symbols=res_timeout["pending_symbols"],
        wait_for_cold=False,
        include_valuation=False,
    )
    assert res_recovered["ok"] is True
    assert res_recovered["custom_columns_error"] is None
    assert res_recovered["pending_symbols"] == []
    assert res_recovered["pending_benchmark_symbols"] == []
    assert isinstance(res_recovered["items"]["NVDA"]["custom_columns"]["corr_tlt_60"], float)
    metrics_mod._clear_metrics_cache_for_tests()
    cc_mod._clear_custom_column_cache_for_tests()


# ---------------------------------------------------------------------------
# 24. Round 5 Item 4 (Codex Row 6): Async timeout & cache commit share one
#     state decision through `evaluate_custom_columns_async`
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_r5_item4_async_timeout_and_cache_commit_single_decision_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R5 Item 4 (Codex Row 6):
    Through `evaluate_custom_columns_async`:
    1. Commit wins before async timeout expires, even though worker thread finishes returning
       past the deadline -> caller receives the committed result (NO timeout) and cache holds it.
    2. Async timeout wins BEFORE the single commit decision (even though worker already entered
       `_cache_put_many` and acquired `_CUSTOM_COL_CACHE_LOCK`) -> caller receives
       `CustomColumnTimeoutError` and cache has strictly ZERO entries written.
    """
    cc_mod._clear_custom_column_cache_for_tests()
    bars = _make_daily_bars(60)
    col = {
        "user_id": "alice",
        "slug": "dd_20_async",
        "decimals": 2,
        "formula_spec": {"kind": "series_op", "op": "drawdown_from_high", "window_days": 20},
    }

    # --- Case 1: Commit wins first; worker delays returning past async timeout ---
    orig_put_many = cc_mod._cache_put_many
    committed_ev = threading.Event()

    def _commit_then_delay_return(
        entries: Any,
        now_m: float | None = None,
        *,
        deadline: float | None = None,
        publish_gate: Any = None,
    ) -> None:
        orig_put_many(entries, now_m=now_m, deadline=deadline, publish_gate=publish_gate)
        committed_ev.set()
        # Stall worker AFTER commit succeeded so outer asyncio.wait(timeout=...) fires first!
        time.sleep(0.09)

    monkeypatch.setattr(
        cc_mod,
        "_cache_put_many",
        create_autospec(orig_put_many, side_effect=_commit_then_delay_return),
    )

    res = await cc_mod.evaluate_custom_columns_async(
        user_id="alice",
        columns=[col],
        symbols=["NVDA"],
        bars_by_symbol={"NVDA": bars},
        timeout_seconds=0.04,
        use_cache=True,
    )
    assert committed_ev.is_set()
    assert isinstance(res["NVDA"]["dd_20_async"], float)
    assert len(cc_mod._CUSTOM_COL_VALUE_CACHE) == 1

    # --- Case 2: Timeout wins BEFORE commit decision while worker is inside `_cache_put_many` ---
    cc_mod._clear_custom_column_cache_for_tests()
    monkeypatch.setattr(cc_mod, "_cache_put_many", orig_put_many)

    orig_evict = cc_mod._evict_expired_cache_entries_locked
    orig_eval_cols = cc_mod.CustomColumnEngine.evaluate_columns
    entered_evict = threading.Event()
    release_evict = threading.Event()
    worker_finished = threading.Event()

    def _stall_in_evict_before_commit(now_m: float) -> None:
        orig_evict(now_m)
        entered_evict.set()
        # Hold inside `_cache_put_many` BEFORE `publish_gate.try_commit(...)` until async timeout wins
        release_evict.wait(timeout=2.0)

    def _track_worker_exit(*args: Any, **kwargs: Any) -> dict[str, dict[str, float | None]]:
        try:
            return orig_eval_cols(*args, **kwargs)
        finally:
            worker_finished.set()

    monkeypatch.setattr(
        cc_mod,
        "_evict_expired_cache_entries_locked",
        create_autospec(orig_evict, side_effect=_stall_in_evict_before_commit),
    )
    monkeypatch.setattr(
        cc_mod.CustomColumnEngine,
        "evaluate_columns",
        create_autospec(orig_eval_cols, side_effect=_track_worker_exit),
    )

    try:
        with pytest.raises(cc_mod.CustomColumnTimeoutError):
            await cc_mod.evaluate_custom_columns_async(
                user_id="alice",
                columns=[col],
                symbols=["NVDA"],
                bars_by_symbol={"NVDA": bars},
                timeout_seconds=0.04,
                use_cache=True,
            )
    finally:
        release_evict.set()

    assert entered_evict.is_set()
    assert worker_finished.wait(timeout=2.0)
    # Timeout won the shared gate -> strictly ZERO cache entries written!
    assert len(cc_mod._CUSTOM_COL_VALUE_CACHE) == 0
    cc_mod._clear_custom_column_cache_for_tests()
