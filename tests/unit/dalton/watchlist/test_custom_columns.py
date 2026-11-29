"""Unit tests for Personal Watchlist Batch 3 Round 1:
- CustomColumnEngine closed JSON AST validation, limits, DAG, pure math, div-by-zero, 2s timeout
- Public vs private cache key isolation (§6.4 #3)
- Per-user CRUD service & FastAPI routes (`/api/v1/dalton/watchlist/custom-columns*`)
- Chat tools (`watchlist_query_metrics`, `watchlist_create_custom_column`, `watchlist_apply_table_state`)
  and private-session boundary enforcement
- 300-symbol performance & resilience across hot cache, cold cache, and simulated upstream 429 (§11 #2)
"""

from __future__ import annotations

import asyncio
import gc
import json
import math
import time
import uuid
from contextlib import asynccontextmanager
from datetime import date, timedelta
from typing import Any
from unittest.mock import create_autospec

import httpx
import pytest

from src.dalton.app.watchlist import router as watchlist_router
from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID
from src.dalton.database import coverage as coverage_db
from src.dalton.tools import build_dalton_tools
from src.dalton.tools import watchlist_tools as wl_tools_mod
from src.dalton.watchlist import consensus as consensus_mod
from src.dalton.watchlist import custom_columns as cc_mod
from src.dalton.watchlist import metrics as metrics_mod
from src.dalton.watchlist import privacy as privacy_mod
from src.data_client.financial_data_provider import FinancialDataProvider
from src.data_client.market_data_provider import MarketDataProvider
from tests.conftest import create_test_app


# ---------------------------------------------------------------------------
# Helpers: synthetic split-adjusted bars & in-memory fake DB store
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
    # Collect weekday dates ending at end_date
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


class _InMemoryCustomColumnStore:
    """In-memory PostgreSQL fake specifically for `dalton_watchlist_custom_columns` SQL."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}  # column_id -> row

    @asynccontextmanager
    async def connection(self, conn: Any = None):
        if conn is not None:
            yield conn
            return
        store = self

        class _FakeCursor:
            def __init__(self) -> None:
                self._result: list[dict[str, Any]] = []

            async def __aenter__(self) -> _FakeCursor:
                return self

            async def __aexit__(self, *args: Any) -> bool:
                return False

            async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
                q = " ".join(sql.split())
                if "pg_advisory_xact_lock" in q:
                    self._result = []
                    return
                if q.startswith("SELECT") and "FROM dalton_watchlist_custom_columns" in q:
                    uid = str(params[0])
                    if "AND column_id =" in q:
                        cid = str(params[1])
                        row = store.rows.get(cid)
                        self._result = [dict(row)] if row and row["user_id"] == uid else []
                    elif "AND slug =" in q:
                        slug = str(params[1])
                        self._result = [
                            dict(r)
                            for r in store.rows.values()
                            if r["user_id"] == uid and r["slug"] == slug
                        ]
                    else:
                        rows = [dict(r) for r in store.rows.values() if r["user_id"] == uid]
                        rows.sort(key=lambda r: (str(r["created_at"]), str(r["slug"])))
                        self._result = rows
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
                    self._result = [dict(row)]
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
                        self._result = []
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
                    self._result = [dict(row)]
                    return
                if q.startswith("DELETE FROM dalton_watchlist_custom_columns"):
                    uid, cid = str(params[0]), str(params[1])
                    row = store.rows.get(cid)
                    if row is not None and row["user_id"] == uid:
                        del store.rows[cid]
                    self._result = []
                    return
                raise AssertionError(f"Unexpected SQL in fake store: {q}")

            async def fetchall(self) -> list[dict[str, Any]]:
                return list(self._result)

            async def fetchone(self) -> dict[str, Any] | None:
                return self._result[0] if self._result else None

        class _FakeConn:
            def cursor(self, **_kwargs: Any) -> _FakeCursor:
                return _FakeCursor()

        yield _FakeConn()


# ---------------------------------------------------------------------------
# 1. Strict AST validation & resource limits (§6.4 #1, #2)
# ---------------------------------------------------------------------------
def test_ast_rejects_unknown_fields_and_invalid_types() -> None:
    # Unknown field on each node kind (extra="forbid")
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
        "chg_1m + 1",  # string formulas strictly forbidden
        {"kind": "eval", "expr": "1+1"},
        {"kind": "const", "value": True},  # bool rejected in strict mode
        {"kind": "const", "value": "12.5"},  # string rejected in strict mode
        {"kind": "const", "value": float("inf")},
        {"kind": "const", "value": float("nan")},
        {"kind": "const", "value": 1e13},
        {"kind": "series_op", "op": "rolling_corr", "window_days": "252", "benchmark": "TLT"},
        {"kind": "series_op", "op": "rolling_corr", "window_days": True, "benchmark": "TLT"},
    ):
        with pytest.raises(cc_mod.CustomColumnValidationError):
            cc_mod.CustomColumnEngine.validate_spec(bad_spec)


def test_ast_rejects_depth_node_count_window_and_benchmark_limits() -> None:
    # 1. Depth > 4 (skewed chain: 9 nodes, depth 5)
    leaf = {"kind": "const", "value": 1.0}
    depth4 = {
        "kind": "binary_op",
        "op": "add",
        "left": {
            "kind": "binary_op",
            "op": "add",
            "left": {
                "kind": "binary_op",
                "op": "add",
                "left": leaf,
                "right": leaf,
            },
            "right": leaf,
        },
        "right": leaf,
    }
    parsed4 = cc_mod.CustomColumnEngine.validate_spec(depth4)
    assert parsed4.depth == 4
    assert parsed4.node_count == 7

    depth5 = {"kind": "binary_op", "op": "add", "left": depth4, "right": leaf}
    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_d5:
        cc_mod.CustomColumnEngine.validate_spec(depth5)
    assert exc_d5.value.code == "ast_too_deep"

    # Adversarial deep dict (120 nested levels) rejected iteratively before RecursionError
    deep = leaf
    for _ in range(120):
        deep = {"kind": "binary_op", "op": "add", "left": deep, "right": leaf}
    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_deep:
        cc_mod.CustomColumnEngine.validate_spec(deep)
    assert exc_deep.value.code == "ast_too_deep"

    # 2. Node count > 15 (full depth-4 binary tree = 15 nodes allowed; adding 1 more layer -> 17 nodes rejected)
    d2 = {"kind": "binary_op", "op": "add", "left": leaf, "right": leaf}  # 3 nodes, depth 2
    d3 = {"kind": "binary_op", "op": "add", "left": d2, "right": d2}  # 7 nodes, depth 3
    d4_full = {"kind": "binary_op", "op": "add", "left": d3, "right": d3}  # 15 nodes, depth 4
    parsed15 = cc_mod.CustomColumnEngine.validate_spec(d4_full)
    assert parsed15.node_count == 15
    assert parsed15.depth == 4

    over15 = {"kind": "binary_op", "op": "add", "left": d4_full, "right": leaf}  # 17 nodes
    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_nodes:
        cc_mod.CustomColumnEngine.validate_spec(over15)
    assert exc_nodes.value.code == "ast_too_many_nodes"

    # 3. window_days bounds (2..756)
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

    # 4. Benchmark limits (<= 3 distinct benchmarks) & required/forbidden benchmark checks
    def _corr(b: str) -> dict[str, Any]:
        return {"kind": "series_op", "op": "rolling_corr", "window_days": 60, "benchmark": b}

    three_bench = {
        "kind": "binary_op",
        "op": "add",
        "left": {"kind": "binary_op", "op": "add", "left": _corr("TLT"), "right": _corr("SPY")},
        "right": _corr("QQQ"),
    }
    parsed_3b = cc_mod.CustomColumnEngine.validate_spec(three_bench)
    assert parsed_3b.benchmarks == ("QQQ", "SPY", "TLT")

    four_bench = {
        "kind": "binary_op",
        "op": "add",
        "left": {"kind": "binary_op", "op": "add", "left": _corr("TLT"), "right": _corr("SPY")},
        "right": {"kind": "binary_op", "op": "add", "left": _corr("QQQ"), "right": _corr("GLD")},
    }
    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_4b:
        cc_mod.CustomColumnEngine.validate_spec(four_bench)
    assert exc_4b.value.code == "too_many_benchmarks"

    # Benchmark op missing benchmark -> rejected
    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_no_b:
        cc_mod.CustomColumnEngine.validate_spec(
            {"kind": "series_op", "op": "rolling_corr", "window_days": 60}
        )
    assert exc_no_b.value.code == "invalid_benchmark"

    # Single-series op given benchmark -> rejected
    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_extra_b:
        cc_mod.CustomColumnEngine.validate_spec(
            {"kind": "series_op", "op": "drawdown_from_high", "window_days": 252, "benchmark": "SPY"}
        )
    assert exc_extra_b.value.code == "invalid_benchmark"


def test_dag_cycle_detection_and_cross_user_reference_rejection() -> None:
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

    # Direct self-reference rejected
    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_self:
        cc_mod.CustomColumnEngine.validate_spec(
            {"kind": "col_ref", "ref": "custom:col_a"},
            user_id="alice",
            existing_columns=[col_a],
            self_slug="col_a",
        )
    assert exc_self.value.code == "circular_reference"

    # Indirect cycle on update (col_a -> col_b -> col_a) rejected
    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_cycle:
        cc_mod.CustomColumnEngine.validate_spec(
            {"kind": "col_ref", "ref": "custom:col_b"},
            user_id="alice",
            existing_columns=[col_a, col_b],
            self_slug="col_a",
        )
    assert exc_cycle.value.code == "circular_reference"

    # Cross-user syntax rejected (`custom:alice:col_a`)
    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_syntax:
        cc_mod.CustomColumnEngine.validate_spec(
            {"kind": "col_ref", "ref": "custom:alice:col_a"},
            user_id="bob",
            existing_columns=[],
            self_slug="bob_col",
        )
    assert exc_syntax.value.code == "cross_user_or_unknown_col_ref"

    # Bob referencing Alice's slug when Bob doesn't own it -> rejected
    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_missing:
        cc_mod.CustomColumnEngine.validate_spec(
            {"kind": "col_ref", "ref": "custom:col_a"},
            user_id="bob",
            existing_columns=[],
            self_slug="bob_col",
        )
    assert exc_missing.value.code == "cross_user_or_unknown_col_ref"

    # Passing Alice's column row under Bob's user_id rejected in validate_spec & evaluate_columns
    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_foreign:
        cc_mod.CustomColumnEngine.validate_spec(
            {"kind": "col_ref", "ref": "custom:col_a"},
            user_id="bob",
            existing_columns=[col_a],
            self_slug="bob_col",
        )
    assert exc_foreign.value.code == "cross_user_or_unknown_col_ref"

    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_eval_foreign:
        cc_mod.CustomColumnEngine.evaluate_columns(
            user_id="bob",
            columns=[col_a],
            symbols=["NVDA"],
            bars_by_symbol={"NVDA": _make_daily_bars(30)},
        )
    assert exc_eval_foreign.value.code == "cross_user_or_unknown_col_ref"


# ---------------------------------------------------------------------------
# 2. All 10 series_op ops, binary_op, division by zero, topological order, 2s timeout
# ---------------------------------------------------------------------------
def test_all_series_ops_binary_ops_div_zero_and_dag_evaluation() -> None:
    cc_mod._clear_custom_column_cache_for_tests()
    sym_bars = _make_daily_bars(260, start_price=120.0, drift=0.0015, osc=0.02, phase=0.0)
    bench_bars = _make_daily_bars(260, start_price=95.0, drift=0.0004, osc=0.015, phase=0.3)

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
    # Add division-by-zero & near-zero & DAG dependent column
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
            {
                "user_id": "alice",
                "slug": "derived_combo",
                "decimals": 4,
                "formula_spec": {
                    "kind": "binary_op",
                    "op": "sub",
                    "left": {"kind": "col_ref", "ref": "custom:op_rolling_corr"},
                    "right": {"kind": "const", "value": 0.5},
                },
            },
        ]
    )

    out = cc_mod.CustomColumnEngine.evaluate_columns(
        user_id="alice",
        columns=columns,
        symbols=["NVDA"],
        bars_by_symbol={"NVDA": sym_bars},
        metrics_by_symbol={"NVDA": {"price": sym_bars[-1]["close"], "chg_1m": 8.5}},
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

    # Division by zero / near-zero outputs None
    assert nvda["div_exact_zero"] is None
    assert nvda["div_tiny_zero"] is None

    # DAG dependent column equals rolling_corr - 0.5
    assert nvda["derived_combo"] == round(nvda["op_rolling_corr"] - 0.5, 4)  # type: ignore[operator]


def test_symbol_limit_500_and_2s_timeout_enforcement(monkeypatch: pytest.MonkeyPatch) -> None:
    cc_mod._clear_custom_column_cache_for_tests()
    col = {
        "user_id": "alice",
        "slug": "dd_60",
        "decimals": 2,
        "formula_spec": {"kind": "series_op", "op": "drawdown_from_high", "window_days": 60},
    }

    # > 500 symbols rejected immediately
    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_501:
        cc_mod.CustomColumnEngine.evaluate_columns(
            user_id="alice",
            columns=[col],
            symbols=[f"S{i:03d}" for i in range(501)],
            bars_by_symbol={},
        )
    assert exc_501.value.code == "too_many_symbols"

    # Simulated clock advance exceeding 2.0s triggers CustomColumnTimeoutError
    ticks = iter([100.0, 100.1, 102.5, 102.6, 102.7])
    fake_monotonic = create_autospec(time.monotonic, side_effect=lambda: next(ticks, 103.0))
    monkeypatch.setattr(cc_mod.time, "monotonic", fake_monotonic)

    bars = _make_daily_bars(70)
    with pytest.raises(cc_mod.CustomColumnTimeoutError) as exc_to:
        cc_mod.CustomColumnEngine.evaluate_columns(
            user_id="alice",
            columns=[col],
            symbols=["NVDA", "AAPL", "MSFT"],
            bars_by_symbol={"NVDA": bars, "AAPL": bars, "MSFT": bars},
            timeout_seconds=10.0,  # clamped to MAX_EVAL_TIMEOUT_SECONDS (2.0s)
            use_cache=False,
        )
    assert exc_to.value.code == "evaluation_timeout"


# ---------------------------------------------------------------------------
# 3. Public vs Private cache key isolation (§6.4 #3)
# ---------------------------------------------------------------------------
def test_public_vs_private_cache_key_isolation() -> None:
    cc_mod._clear_custom_column_cache_for_tests()

    # Pure market spec: case-normalized benchmark yields identical spec_hash & shared public cache key
    pure_a = cc_mod.CustomColumnEngine.validate_spec(
        {"kind": "series_op", "op": "rolling_corr", "window_days": 252, "benchmark": "tlt"}
    )
    pure_b = cc_mod.CustomColumnEngine.validate_spec(
        {"kind": "series_op", "op": "rolling_corr", "window_days": 252, "benchmark": "TLT"}
    )
    assert pure_a.is_pure_market_spec is True
    assert pure_a.spec_hash == pure_b.spec_hash

    pub_key = cc_mod.build_custom_column_cache_key(
        spec_hash=pure_a.spec_hash,
        symbol="NVDA",
        provider="yfinance",
        price_treatment="split_adjusted",
        bar_date="2026-11-27",
        is_pure_market_spec=True,
    )
    assert ":public:" in pub_key
    assert "alice" not in pub_key
    assert "bob" not in pub_key

    # Non-pure spec referencing another custom column -> is_pure_market_spec=False & requires user_id
    base_col = {
        "user_id": "alice",
        "slug": "base_corr",
        "decimals": 3,
        "formula_spec": pure_a.canonical_spec,
    }
    priv_spec = cc_mod.CustomColumnEngine.validate_spec(
        {
            "kind": "binary_op",
            "op": "mul",
            "left": {"kind": "col_ref", "ref": "custom:base_corr"},
            "right": {"kind": "const", "value": 2.0},
        },
        user_id="alice",
        existing_columns=[base_col],
        self_slug="double_corr",
    )
    assert priv_spec.is_pure_market_spec is False

    # User-enriched built-in (pe_fy1) also uses private cache key
    pe_spec = cc_mod.CustomColumnEngine.validate_spec({"kind": "col_ref", "ref": "pe_fy1"})
    assert pe_spec.is_pure_market_spec is False

    with pytest.raises(ValueError, match="user_id is required"):
        cc_mod.build_custom_column_cache_key(
            spec_hash=priv_spec.spec_hash,
            symbol="NVDA",
            provider="yfinance",
            price_treatment="split_adjusted",
            bar_date="2026-11-27",
            is_pure_market_spec=False,
            user_id=None,
        )

    alice_key = cc_mod.build_custom_column_cache_key(
        spec_hash=priv_spec.spec_hash,
        symbol="NVDA",
        provider="yfinance",
        price_treatment="split_adjusted",
        bar_date="2026-11-27",
        is_pure_market_spec=False,
        user_id="alice",
    )
    bob_key = cc_mod.build_custom_column_cache_key(
        spec_hash=priv_spec.spec_hash,
        symbol="NVDA",
        provider="yfinance",
        price_treatment="split_adjusted",
        bar_date="2026-11-27",
        is_pure_market_spec=False,
        user_id="bob",
    )
    assert ":private:v1:alice:" in alice_key
    assert ":private:v1:bob:" in bob_key
    assert alice_key != bob_key

    # Verify runtime cache writes separate public vs private keys across Alice and Bob
    bars = _make_daily_bars(260)
    tlt = _make_daily_bars(260, phase=0.5)
    alice_writes: dict[str, float] = {}
    cc_mod.CustomColumnEngine.evaluate_columns(
        user_id="alice",
        columns=[
            base_col,
            {
                "user_id": "alice",
                "slug": "double_corr",
                "decimals": 3,
                "formula_spec": priv_spec.canonical_spec,
            },
        ],
        symbols=["NVDA"],
        bars_by_symbol={"NVDA": bars},
        benchmark_bars={"TLT": tlt},
        cache_writes_out=alice_writes,
    )
    assert any(":public:" in k for k in alice_writes)
    assert any(":private:v1:alice:" in k for k in alice_writes)

    # Bob evaluating the exact same pure spec hits the shared public cache (no new write!)
    bob_writes: dict[str, float] = {}
    bob_out = cc_mod.CustomColumnEngine.evaluate_columns(
        user_id="bob",
        columns=[
            {
                "user_id": "bob",
                "slug": "bob_corr",
                "decimals": 3,
                "formula_spec": pure_b.canonical_spec,
            }
        ],
        symbols=["NVDA"],
        bars_by_symbol={"NVDA": bars},
        benchmark_bars={"TLT": tlt},
        cache_writes_out=bob_writes,
    )
    assert bob_out["NVDA"]["bob_corr"] is not None
    assert bob_writes == {}  # Served directly from shared public cache!


# ---------------------------------------------------------------------------
# 4. CRUD service & REST API isolation, rename, delete, 25-column limit
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_crud_service_isolation_25_limit_and_rest_routes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _InMemoryCustomColumnStore()
    monkeypatch.setattr(cc_mod, "get_db_connection", store.connection)

    # Create for Alice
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
    assert c1["is_pure_market_spec"] is True

    # Dependent column c2 referencing custom:dd_52w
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
    assert c2["is_pure_market_spec"] is False

    # Cannot delete c1 while c2 depends on it
    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_in_use:
        await cc_mod.delete_custom_column("alice", c1["column_id"])
    assert exc_in_use.value.code == "column_in_use"

    # Rename c1 succeeds and preserves slug
    renamed = await cc_mod.update_custom_column(
        "alice",
        c1["column_id"],
        label="52W 回撤幅度",
    )
    assert renamed["label"] == "52W 回撤幅度"
    assert renamed["slug"] == "dd_52w"

    # Updating c1 to reference c2 triggers cycle detection
    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_cyc:
        await cc_mod.update_custom_column(
            "alice",
            c1["column_id"],
            formula_spec={"kind": "col_ref", "ref": "custom:dd_double"},
        )
    assert exc_cyc.value.code == "circular_reference"

    # Bob cannot list, rename, or delete Alice's columns
    assert await cc_mod.list_custom_columns("bob") == []
    with pytest.raises(cc_mod.CustomColumnNotFoundError):
        await cc_mod.update_custom_column("bob", c1["column_id"], label="劫持名称")
    with pytest.raises(cc_mod.CustomColumnNotFoundError):
        await cc_mod.delete_custom_column("bob", c1["column_id"])

    # System user rejected
    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_sys:
        await cc_mod.create_custom_column(
            COMPANY_SYSTEM_USER_ID,
            slug="sys_col",
            label="系统列",
            formula_spec={"kind": "const", "value": 1},
        )
    assert exc_sys.value.code == "company_system_forbidden"

    # 25-column per-user limit enforced (Alice already has 2; add 23 more -> 25 ok, 26th rejected)
    for i in range(23):
        await cc_mod.create_custom_column(
            "alice",
            slug=f"extra_{i}",
            label=f"列{i}",
            formula_spec={"kind": "const", "value": float(i)},
        )
    with pytest.raises(cc_mod.CustomColumnValidationError) as exc_26:
        await cc_mod.create_custom_column(
            "alice",
            slug="extra_26",
            label="超限列",
            formula_spec={"kind": "const", "value": 26.0},
        )
    assert exc_26.value.code == "max_columns_exceeded"

    # FastAPI endpoints via create_test_app (user_id="test-user-123")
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

        # Unknown field rejected with 422 / 400
        r_bad = await client.post(
            "/api/v1/dalton/watchlist/custom-columns",
            json={
                "slug": "bad_col",
                "label": "坏列",
                "formula_spec": {"kind": "const", "value": 1, "rogue": True},
            },
        )
        assert r_bad.status_code == 400

        # Cannot touch Alice's column
        r_foreign = await client.delete(f"/api/v1/dalton/watchlist/custom-columns/{c1['column_id']}")
        assert r_foreign.status_code == 404

        r_del = await client.delete(f"/api/v1/dalton/watchlist/custom-columns/{created_id}")
        assert r_del.status_code == 200
        assert r_del.json()["deleted"] is True


# ---------------------------------------------------------------------------
# 5. Chat tools & private-session boundary enforcement
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_watchlist_chat_tools_privacy_and_functionality(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    metrics_mod._clear_metrics_cache_for_tests()
    store = _InMemoryCustomColumnStore()
    monkeypatch.setattr(cc_mod, "get_db_connection", store.connection)

    # 1. Mounting gate: withheld when allow_personal_watchlist=False for both roles
    for role in ("chief_of_staff", "analyst"):
        allowed_names = {
            t.name for t in build_dalton_tools(role, enabled=True, allow_personal_watchlist=True)
        }
        blocked_names = {
            t.name for t in build_dalton_tools(role, enabled=True, allow_personal_watchlist=False)
        }
        for tname in (
            "watchlist_query_metrics",
            "watchlist_create_custom_column",
            "watchlist_apply_table_state",
        ):
            assert tname in allowed_names
            assert tname not in blocked_names

    # Verify privacy helper integration
    assert not privacy_mod.is_personal_watchlist_turn_allowed(
        own_data=True, thread_is_shared=True, user_id="alice", workspace_owner_id="alice"
    )
    assert not privacy_mod.is_personal_watchlist_turn_allowed(
        own_data=True, thread_is_shared=False, user_id="alice", workspace_owner_id="bob"
    )

    tools = {t.name: t for t in wl_tools_mod.build_watchlist_tools()}
    create_tool = tools["watchlist_create_custom_column"]
    table_tool = tools["watchlist_apply_table_state"]
    query_tool = tools["watchlist_query_metrics"]

    # 2. Runtime defense-in-depth rejects shared thread, foreign workspace, own_data=False, system user
    for bad_cfg in (
        {"configurable": {"user_id": "alice", "thread_is_shared": True}},
        {"configurable": {"user_id": "alice", "is_shared": True}},
        {"configurable": {"user_id": "alice", "own_data": False}},
        {"configurable": {"user_id": "alice", "workspace_owner_id": "bob"}},
        {"configurable": {"user_id": COMPANY_SYSTEM_USER_ID}},
    ):
        for tool_obj, args in (
            (
                create_tool,
                {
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
            assert res["code"] in ("private_session_required", "company_system_forbidden")

    # 3. `watchlist_create_custom_column`: readable Chinese error on bad AST, then succeeds on fix
    alice_cfg = {"configurable": {"user_id": "alice", "workspace_owner_id": "alice"}}
    bad_res = json.loads(
        await create_tool.ainvoke(
            {
                "slug": "corr_tlt",
                "label": "TLT 相关性",
                "formula_spec": {
                    "kind": "series_op",
                    "op": "rolling_corr",
                    "window_days": 999,
                    "benchmark": "TLT",
                },
            },
            config=alice_cfg,
        )
    )
    assert bad_res["ok"] is False
    assert bad_res["code"] == "invalid_window_days"
    assert "756" in bad_res["error"]
    assert "hint" in bad_res

    ok_res = json.loads(
        await create_tool.ainvoke(
            {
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
            },
            config=alice_cfg,
        )
    )
    assert ok_res["ok"] is True
    assert ok_res["column_key"] == "custom:corr_tlt_252d"

    # 4. `watchlist_apply_table_state`: validates owned custom column, built-ins, errors
    ts_ok = json.loads(
        await table_tool.ainvoke(
            {
                "sort_by": "custom:corr_tlt_252d",
                "sort_dir": "desc",
                "show_columns": ["custom:corr_tlt_252d", "rsi_14d"],
                "hide_columns": ["chg_3m"],
                "tier_filter": "watch",
            },
            config=alice_cfg,
        )
    )
    assert ts_ok["ok"] is True
    assert ts_ok["type"] == "watchlist_table_state"
    assert ts_ok["table_state"]["sort"] == {"column": "custom:corr_tlt_252d", "direction": "desc"}
    assert ts_ok["table_state"]["tier_filter"] == "watch"

    # Bob cannot reference Alice's custom column in table state
    bob_cfg = {"configurable": {"user_id": "bob", "workspace_owner_id": "bob"}}
    ts_foreign = json.loads(
        await table_tool.ainvoke({"sort_by": "custom:corr_tlt_252d"}, config=bob_cfg)
    )
    assert ts_foreign["ok"] is False
    assert ts_foreign["code"] == "cross_user_or_unknown_col_ref"

    # Cannot hide fixed column symbol_name or overlap show/hide
    ts_hide_fixed = json.loads(
        await table_tool.ainvoke({"hide_columns": ["symbol_name"]}, config=alice_cfg)
    )
    assert ts_hide_fixed["ok"] is False
    ts_overlap = json.loads(
        await table_tool.ainvoke(
            {"show_columns": ["rsi_14d"], "hide_columns": ["rsi_14d"]},
            config=alice_cfg,
        )
    )
    assert ts_overlap["ok"] is False

    # 5. `watchlist_query_metrics`: returns built-in + custom column values & sorts by custom:<slug>
    nvda_bars = _make_daily_bars(260, start_price=130.0, drift=0.002, osc=0.02, phase=0.0)
    aapl_bars = _make_daily_bars(260, start_price=210.0, drift=0.0005, osc=0.02, phase=math.pi)
    tlt_bars = _make_daily_bars(260, start_price=92.0, drift=0.0003, osc=0.02, phase=0.0)

    monkeypatch.setattr(
        coverage_db,
        "list_coverage_rows",
        create_autospec(
            coverage_db.list_coverage_rows,
            return_value=[
                {"ticker": "NVDA", "name": "NVIDIA", "tier": "core", "tags": ["ai"], "is_private": False},
                {"ticker": "AAPL", "name": "Apple", "tier": "watch", "tags": ["consumer"], "is_private": False},
            ],
        ),
    )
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

    q_res = json.loads(
        await query_tool.ainvoke(
            {"sort_by": "custom:corr_tlt_252d", "sort_dir": "desc", "wait_for_cold": True},
            config=alice_cfg,
        )
    )
    assert q_res["ok"] is True
    assert q_res["returned_count"] == 2
    assert q_res["rows"][0]["ticker"] == "NVDA"  # NVDA is in-phase with TLT -> higher correlation
    assert q_res["rows"][1]["ticker"] == "AAPL"  # AAPL is opposite phase -> lower correlation
    nvda_corr = q_res["rows"][0]["custom_columns"]["corr_tlt_252d"]
    aapl_corr = q_res["rows"][1]["custom_columns"]["corr_tlt_252d"]
    assert nvda_corr is not None and aapl_corr is not None and nvda_corr > aapl_corr


# ---------------------------------------------------------------------------
# 6. 300-symbol performance & 429 resilience benchmark (§11 #2)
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
        custom_columns_override=custom_cols,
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

    # --- Scenario B: Hot cache (zero upstream calls, < 150ms target) ---
    mkt_cold.get_snapshots.reset_mock()
    mkt_cold.get_daily.reset_mock()
    t0_hot = time.perf_counter()
    res_hot = await svc.get_metrics_for_user(
        "bench_user",
        wait_for_cold=False,
        include_valuation=False,
        custom_columns_override=custom_cols,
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
    assert hot_ms < 500.0  # Generous CI guard; typically < 50ms

    # --- Scenario C: Simulated upstream HTTP 429 rate limiting on 30% of symbols ---
    metrics_mod._clear_metrics_cache_for_tests()
    throttled = set(tickers[:90])  # 30% hit 429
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
        custom_columns_override=custom_cols,
    )
    rl_ms = (time.perf_counter() - t0_429) * 1000.0
    assert res_429["ok"] is True
    assert len(res_429["items"]) == 300
    assert set(res_429["pending_symbols"]) == throttled
    # Unaffected 210 symbols still succeed with custom column values
    ok_syms = [s for s in tickers if s not in throttled]
    assert len(ok_syms) == 210
    assert all(
        res_429["items"][s]["status"] == "ok"
        and res_429["items"][s]["custom_columns"]["corr_tlt_252d"] is not None
        for s in ok_syms
    )
    # Throttled symbols degrade cleanly to warming/None without crashing or caching errors
    assert all(
        res_429["items"][s]["status"] == "warming"
        and res_429["items"][s]["custom_columns"]["corr_tlt_252d"] is None
        for s in throttled
    )
    assert rl_ms < 5000.0
    bars_map.clear()
    metrics_mod._clear_metrics_cache_for_tests()
    gc.collect()
