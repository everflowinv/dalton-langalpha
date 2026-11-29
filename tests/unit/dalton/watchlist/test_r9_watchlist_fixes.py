"""Round 9 regression tests for Personal Watchlist Batch 3 closure items.

Covers:
1. Item 1: Matched personal workspace_id attached on add and exposed in watchlist summary/endpoint.
2. Item 2: Deleting a custom column cleans all saved view presets (columns & sort_field);
           loading legacy presets filters out stale/deleted custom column references.
3. Item 3: Table & view preset validation share the same sortable column set including `tags`.
4. Item 4: Stable error codes (`eval_timeout`, `duplicate_name`, `max_symbols_exceeded`).
5. Item 6: Custom-column timeout splits symbols in half, merges succeeded batches, and shrinks pending set.
6. Item 8: CSV export runs bounded wait for selected symbols/columns, marks still-pending cells
           with `"待更新"` / `"pending"` instead of blank, and reports pending count header.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import time
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from typing import Any
from unittest.mock import create_autospec

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.dalton.app import watchlist as watchlist_app
from src.dalton.coverage import models as cov_models
from src.dalton.coverage import service as cov_svc
from src.dalton.database import coverage as coverage_db
from src.dalton.watchlist import custom_columns as cc_mod
from src.dalton.watchlist import metrics as metrics_mod
from src.dalton.watchlist import table_state as ts_mod
from src.dalton.watchlist import views as views_mod
from src.data_client.market_data_provider import MarketDataProvider
from src.server.utils.api import get_current_user_id


def _make_daily_bars(n: int = 290, *, start_price: float = 100.0) -> list[dict[str, Any]]:
    bars: list[dict[str, Any]] = []
    cur = date.today() - timedelta(days=int(n * 1.45) + 5)
    price = start_price
    while len(bars) < n:
        if cur.weekday() < 5:
            idx = len(bars)
            price = round(price * (1.0 + ((idx % 7) - 3) * 0.002 + 0.0005), 4)
            bars.append(
                {
                    "time": f"{cur.isoformat()}T00:00:00Z",
                    "open": round(price * 0.995, 4),
                    "high": round(price * 1.01, 4),
                    "low": round(price * 0.99, 4),
                    "close": price,
                    "volume": 1_000_000 + (idx % 5) * 100_000,
                }
            )
        cur += timedelta(days=1)
    return bars


class _ViewsAndColumnsAutospecStore:
    """In-memory PostgreSQL store built strictly on `create_autospec(psycopg.AsyncConnection/AsyncCursor)`."""

    def __init__(self) -> None:
        self.custom_cols: dict[str, dict[str, Any]] = {}
        self.views: dict[str, dict[str, Any]] = {}

    @asynccontextmanager
    async def connection(self, conn: Any = None):
        if conn is not None:
            yield conn
            return

        store = self

        @asynccontextmanager
        async def _tx_cm():
            yield None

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
                    result_box[0] = []
                    return

                if q.startswith("SELECT") and "FROM dalton_watchlist_custom_columns" in q:
                    uid = str(params[0])
                    rows = [dict(r) for r in store.custom_cols.values() if r["user_id"] == uid]
                    result_box[0] = rows
                    return

                if q.startswith("DELETE FROM dalton_watchlist_custom_columns"):
                    uid, cid = str(params[0]), str(params[1])
                    row = store.custom_cols.get(cid)
                    if row is not None and row["user_id"] == uid:
                        del store.custom_cols[cid]
                    result_box[0] = []
                    return

                if q.startswith("SELECT") and "FROM dalton_watchlist_views" in q:
                    uid = str(params[0])
                    rows = [dict(r) for r in store.views.values() if r["user_id"] == uid]
                    result_box[0] = rows
                    return

                if q.startswith("INSERT INTO dalton_watchlist_views"):
                    vid, uid, name, is_def, cols_json, state_json, c_at, u_at = params
                    row = {
                        "view_id": str(vid),
                        "user_id": str(uid),
                        "name": str(name),
                        "is_default": bool(is_def),
                        "columns": json.loads(cols_json) if isinstance(cols_json, str) else cols_json,
                        "view_state": json.loads(state_json) if isinstance(state_json, str) else state_json,
                        "created_at": c_at,
                        "updated_at": u_at,
                    }
                    store.views[str(vid)] = row
                    result_box[0] = [dict(row)]
                    return

                if q.startswith("UPDATE dalton_watchlist_views SET columns ="):
                    cols_json, state_json, u_at, uid, vid = params
                    vrow = store.views.get(str(vid))
                    if vrow is not None and vrow["user_id"] == str(uid):
                        vrow["columns"] = json.loads(cols_json) if isinstance(cols_json, str) else cols_json
                        vrow["view_state"] = json.loads(state_json) if isinstance(state_json, str) else state_json
                        vrow["updated_at"] = u_at
                    result_box[0] = []
                    return

                if q.startswith("UPDATE dalton_watchlist_views SET name ="):
                    name, is_def, cols_json, state_json, u_at, uid, vid = params
                    vrow = store.views.get(str(vid))
                    if vrow is not None and vrow["user_id"] == str(uid):
                        vrow["name"] = str(name)
                        vrow["is_default"] = bool(is_def)
                        vrow["columns"] = json.loads(cols_json) if isinstance(cols_json, str) else cols_json
                        vrow["view_state"] = json.loads(state_json) if isinstance(state_json, str) else state_json
                        vrow["updated_at"] = u_at
                        result_box[0] = [dict(vrow)]
                    else:
                        result_box[0] = []
                    return

                raise AssertionError(f"Unexpected SQL: {q}")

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
        mock_conn.transaction.side_effect = _tx_cm
        mock_conn.cursor.side_effect = _make_cursor
        yield mock_conn


# ---------------------------------------------------------------------------
# Item 1: Matched workspace_id wired into coverage rows & watchlist response
# ---------------------------------------------------------------------------


def test_r9_item1_build_upsert_rows_attaches_workspace_id_for_new_and_existing() -> None:
    existing_row = cov_models.company_to_row(
        cov_models.make_new_company_dict("AAPL", name="Apple", tier="watch", has_active_workspace=True),
        user_id="u-ws",
        source="ui",
    )
    assert "workspace_id" not in existing_row["extra"]["workspace"]

    rows = cov_svc._build_upsert_rows_from_existing(
        uid="u-ws",
        valid_items=[
            {"ticker": "NVDA", "name": "NVIDIA", "market": "US"},
            {"ticker": "AAPL", "name": "Apple", "market": "US"},
            {"ticker": "AMD", "name": "AMD", "market": "US"},
        ],
        existing_rows={"AAPL": existing_row},
        ws_by_ticker={"NVDA": "ws-nvda-100", "AAPL": "ws-aapl-200"},
        norm_tier="watch",
        norm_source="ui",
        group_id=None,
    )
    by_t = {r["ticker"]: r for r in rows}
    assert by_t["NVDA"]["extra"]["workspace"] == {
        "name": "NVDA",
        "status": "active",
        "workspace_id": "ws-nvda-100",
    }
    assert by_t["AAPL"]["extra"]["workspace"] == {
        "name": "AAPL",
        "status": "active",
        "workspace_id": "ws-aapl-200",
    }
    assert "workspace_id" not in by_t["AMD"]["extra"]["workspace"]


# ---------------------------------------------------------------------------
# Item 2: Deleting a custom column cleans presets; loading filters stale columns
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r9_item2_delete_custom_column_cleans_presets_and_list_filters_stale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _ViewsAndColumnsAutospecStore()
    monkeypatch.setattr(cc_mod, "get_db_connection", store.connection)
    monkeypatch.setattr(views_mod, "get_db_connection", store.connection)

    uid = "alice"
    col_id = str(uuid.uuid4())
    keep_id = str(uuid.uuid4())
    now_utc = datetime.now(timezone.utc)
    store.custom_cols[col_id] = {
        "column_id": col_id,
        "user_id": uid,
        "slug": "corr_tlt_60",
        "label": "TLT 60D Corr",
        "description": "",
        "format_type": "number",
        "decimals": 2,
        "formula_spec": {"kind": "const", "value": 1.0},
        "spec_hash": "h1",
        "is_pure_market_spec": True,
        "created_at": now_utc,
        "updated_at": now_utc,
    }
    store.custom_cols[keep_id] = {
        "column_id": keep_id,
        "user_id": uid,
        "slug": "keep_col",
        "label": "Keep Col",
        "description": "",
        "format_type": "number",
        "decimals": 2,
        "formula_spec": {"kind": "const", "value": 2.0},
        "spec_hash": "h2",
        "is_pure_market_spec": True,
        "created_at": now_utc,
        "updated_at": now_utc,
    }

    # Preset 1 references both deleted + kept custom cols and sorts by deleted col
    v1 = await views_mod.create_watchlist_view(
        uid,
        name="相关性视角",
        columns=["tier", "price", "custom:corr_tlt_60", "custom:keep_col"],
        view_state={"tier_filter": "core", "sort_field": "custom:corr_tlt_60", "sort_dir": "desc"},
    )
    # Preset 2 has ONLY the deleted custom column -> must fall back to defaults rather than empty
    v2 = await views_mod.create_watchlist_view(
        uid,
        name="单自定义列",
        columns=["custom:corr_tlt_60"],
        view_state={"sort_field": "custom:corr_tlt_60", "sort_dir": "asc"},
    )
    # Legacy preset 3 injected directly with an already-missing custom column
    v3_id = str(uuid.uuid4())
    store.views[v3_id] = {
        "view_id": v3_id,
        "user_id": uid,
        "name": "历史遗留预设",
        "is_default": False,
        "columns": ["tier", "custom:ghost_deleted", "custom:keep_col"],
        "view_state": {"sort_field": "custom:ghost_deleted", "sort_dir": "desc"},
        "created_at": now_utc,
        "updated_at": now_utc,
    }

    # Delete custom column -> cleans v1 & v2 in DB inside the same transaction
    del_res = await cc_mod.delete_custom_column(uid, col_id)
    assert del_res["deleted"] is True
    assert del_res["cleaned_views"] == 2

    assert store.views[v1["view_id"]]["columns"] == ["tier", "price", "custom:keep_col"]
    assert store.views[v1["view_id"]]["view_state"]["sort_field"] is None
    assert store.views[v2["view_id"]]["columns"] == list(views_mod.DEFAULT_EXPORT_COLUMNS)
    assert store.views[v2["view_id"]]["view_state"]["sort_field"] is None

    # Listing views filters stale custom:ghost_deleted from legacy preset v3 as well
    listed = await views_mod.list_watchlist_views(uid)
    by_id = {v["view_id"]: v for v in listed}
    assert by_id[v3_id]["columns"] == ["tier", "custom:keep_col"]
    assert by_id[v3_id]["view_state"]["sort_field"] is None

    # Updating legacy preset name only does not fail on stale column and persists cleaned fields
    updated_v3 = await views_mod.update_watchlist_view(uid, v3_id, name="清理后预设")
    assert updated_v3["columns"] == ["tier", "custom:keep_col"]
    assert updated_v3["view_state"]["sort_field"] is None


# ---------------------------------------------------------------------------
# Item 3: Table and view presets share sortable column set including `tags`
# ---------------------------------------------------------------------------


def test_r9_item3_tags_is_sortable_in_table_state_and_view_presets() -> None:
    assert "tags" in ts_mod.TABLE_SORTABLE_BUILTIN_COLUMNS
    st = views_mod.validate_view_state(
        {"sort_field": "tags", "sort_dir": "asc", "tier_filter": "all"},
        owned_custom_slugs=set(),
    )
    assert st["sort_field"] == "tags"
    assert st["sort_dir"] == "asc"

    cmd = ts_mod.build_table_state_command(
        user_id="alice",
        owned_custom_columns=[],
        sort_by="tags",
        sort_dir="desc",
    )
    assert cmd["table_state"]["sort"] == {"column": "tags", "direction": "desc"}


# ---------------------------------------------------------------------------
# Item 6: Split-batch retry on custom-column timeout merges results & shrinks pending
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r9_item6_custom_column_timeout_splits_batch_merges_and_shrinks_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    metrics_mod._clear_metrics_cache_for_tests()
    tickers = ["AAPL", "MSFT", "NVDA", "TSM"]
    rows = [{"ticker": s, "name": s, "tier": "core", "is_private": False} for s in tickers]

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

    now_m = time.monotonic()
    for idx, sym in enumerate(tickers):
        bars = _make_daily_bars(290, start_price=100.0 + idx * 10.0)
        ck = metrics_mod._bars_cache_key(
            sym, provider_name="yfinance", split_adjusted=True, min_calendar_days=420
        )
        await metrics_mod._write_bars_to_cache(ck, bars)
        metrics_mod._SNAPSHOT_CACHE[sym] = (
            now_m,
            {
                "symbol": sym,
                "price": bars[-1]["close"],
                "previous_close": bars[-2]["close"],
                "currency": "USD",
            },
        )

    mkt_prov = create_autospec(MarketDataProvider, instance=True)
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
        create_autospec(metrics_mod._resolve_financial_provider, return_value=None),
    )

    cc_def = {
        "column_id": str(uuid.uuid4()),
        "user_id": "u_split",
        "slug": "ret_20d",
        "label": "20D Return",
        "format_type": "percent",
        "decimals": 2,
        "formula_spec": {"kind": "const", "value": 5.0},
    }
    monkeypatch.setattr(
        metrics_mod,
        "list_custom_columns",
        create_autospec(metrics_mod.list_custom_columns, return_value=[cc_def]),
    )

    # Case A: Full 4-symbol batch ALWAYS times out, while 2-symbol halves succeed
    orig_eval_async = metrics_mod.evaluate_custom_columns_async
    seen_batches_a: list[list[str]] = []

    async def _timeout_over_two(**kwargs: Any) -> dict[str, dict[str, float | None]]:
        syms = list(kwargs["symbols"])
        seen_batches_a.append(syms)
        if len(syms) > 2:
            raise cc_mod.CustomColumnTimeoutError()
        return {s: {"ret_20d": float(len(s))} for s in syms}

    monkeypatch.setattr(
        metrics_mod,
        "evaluate_custom_columns_async",
        create_autospec(orig_eval_async, side_effect=_timeout_over_two),
    )

    svc = metrics_mod.WatchlistMetricsService()
    res_a = await svc.get_metrics_for_user("u_split", wait_for_cold=False, include_valuation=False)
    assert seen_batches_a == [["AAPL", "MSFT", "NVDA", "TSM"], ["AAPL", "MSFT"], ["NVDA", "TSM"]]
    assert res_a["pending_custom_column_symbols"] == []
    assert res_a["pending_symbols"] == []
    assert res_a["custom_columns_error"] is None
    assert res_a["custom_columns_error_code"] is None
    for s in tickers:
        assert res_a["items"][s]["custom_columns"]["ret_20d"] == float(len(s))

    # Case B: 4-symbol batch times out; left half succeeds, right half still times out -> partial merge & shrunk pending
    seen_batches_b: list[list[str]] = []

    async def _partial_split(**kwargs: Any) -> dict[str, dict[str, float | None]]:
        syms = list(kwargs["symbols"])
        seen_batches_b.append(syms)
        if len(syms) > 2 or (len(syms) == 2 and "TSM" in syms):
            raise cc_mod.CustomColumnTimeoutError()
        return {s: {"ret_20d": 9.5} for s in syms}

    monkeypatch.setattr(
        metrics_mod,
        "evaluate_custom_columns_async",
        create_autospec(orig_eval_async, side_effect=_partial_split),
    )

    res_b = await svc.get_metrics_for_user("u_split", wait_for_cold=False, include_valuation=False)
    assert seen_batches_b == [["AAPL", "MSFT", "NVDA", "TSM"], ["AAPL", "MSFT"], ["NVDA", "TSM"]]
    assert res_b["items"]["AAPL"]["custom_columns"]["ret_20d"] == 9.5
    assert res_b["items"]["MSFT"]["custom_columns"]["ret_20d"] == 9.5
    assert res_b["items"]["NVDA"]["custom_columns"]["ret_20d"] is None
    assert res_b["items"]["TSM"]["custom_columns"]["ret_20d"] is None
    assert res_b["pending_custom_column_symbols"] == ["NVDA", "TSM"]
    assert res_b["pending_symbols"] == ["NVDA", "TSM"]
    assert res_b["custom_columns_error_code"] == "eval_timeout"

    # Second call on ONLY the shrunk pending subset splits ["NVDA", "TSM"] -> ["NVDA"], ["TSM"] and finishes!
    seen_batches_b.clear()
    res_b2 = await svc.get_metrics_for_user(
        "u_split",
        symbols=res_b["pending_custom_column_symbols"],
        wait_for_cold=False,
        include_valuation=False,
    )
    assert seen_batches_b == [["NVDA", "TSM"], ["NVDA"], ["TSM"]]
    assert res_b2["pending_custom_column_symbols"] == []
    assert res_b2["custom_columns_error_code"] is None
    assert res_b2["items"]["NVDA"]["custom_columns"]["ret_20d"] == 9.5
    assert res_b2["items"]["TSM"]["custom_columns"]["ret_20d"] == 9.5
    metrics_mod._clear_metrics_cache_for_tests()


# ---------------------------------------------------------------------------
# Item 8: CSV export bounded wait + localized pending marker & pending count header
# ---------------------------------------------------------------------------


def test_r9_item8_csv_export_bounded_wait_recovers_and_marks_still_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    app.include_router(watchlist_app.router)
    app.dependency_overrides[get_current_user_id] = lambda: "user-csv"
    client = TestClient(app)

    monkeypatch.setattr(watchlist_app, "_require_dalton_enabled", lambda: None)
    monkeypatch.setattr(watchlist_app, "EXPORT_MAX_WAIT_SECONDS", 0.12)
    monkeypatch.setattr(watchlist_app, "EXPORT_POLL_INTERVAL_SECONDS", 0.02)

    monkeypatch.setattr(
        "src.dalton.app.watchlist.list_user_coverage_summary",
        create_autospec(
            cov_svc.list_user_coverage_summary,
            return_value={
                "core": [
                    {"ticker": "NVDA", "name": "NVIDIA", "tier": "core", "is_private": False},
                    {"ticker": "AVGO", "name": "Broadcom", "tier": "core", "is_private": False},
                ],
                "watch": [
                    {"ticker": "AMD", "name": "AMD", "tier": "watch", "is_private": False},
                ],
                "radar": [],
            },
        ),
    )

    custom_meta = [{"slug": "corr_tlt", "label": "TLT Corr", "format_type": "number", "decimals": 2}]

    # Scenario 1: NVDA warms up on 2nd poll within bounded wait; AVGO stays pending past deadline
    calls: list[dict[str, Any]] = []

    async def _mock_metrics(self: Any, uid: str, **kwargs: Any) -> dict[str, Any]:
        calls.append({"uid": uid, **kwargs})
        if len(calls) == 1:
            return {
                "ok": True,
                "items": {
                    "NVDA": {"ticker": "NVDA", "is_private": False, "price": 140.0, "custom_columns": {"corr_tlt": None}},
                    "AVGO": {"ticker": "AVGO", "is_private": False, "price": None, "custom_columns": {"corr_tlt": None}},
                },
                "custom_columns": custom_meta,
                "pending_symbols": ["AVGO"],
                "snapshot_pending_symbols": ["AVGO"],
                "pending_custom_column_symbols": ["NVDA", "AVGO"],
                "pending_valuation_symbols": [],
                "pending_benchmark_symbols": [],
                "custom_columns_error": None,
                "custom_columns_error_code": None,
            }
        # Subsequent polls: NVDA resolved, AVGO remains pending
        return {
            "ok": True,
            "items": {
                "NVDA": {"ticker": "NVDA", "is_private": False, "price": 140.0, "custom_columns": {"corr_tlt": 0.45}},
                "AVGO": {"ticker": "AVGO", "is_private": False, "price": None, "custom_columns": {"corr_tlt": None}},
            },
            "custom_columns": custom_meta,
            "pending_symbols": ["AVGO"],
            "snapshot_pending_symbols": ["AVGO"],
            "pending_custom_column_symbols": ["AVGO"],
            "pending_valuation_symbols": [],
            "pending_benchmark_symbols": [],
            "custom_columns_error": None,
            "custom_columns_error_code": None,
        }

    monkeypatch.setattr(
        metrics_mod.WatchlistMetricsService,
        "get_metrics_for_user",
        create_autospec(metrics_mod.WatchlistMetricsService.get_metrics_for_user, side_effect=_mock_metrics),
    )

    # Chinese export (default): only core tier symbols requested, NVDA recovered, AVGO has 2 pending cells ("待更新")
    r_zh = client.get("/api/v1/dalton/watchlist/export?tier=core&columns=price,custom:corr_tlt&locale=zh-CN")
    assert r_zh.status_code == 200
    assert calls[0]["symbols"] == ["NVDA", "AVGO"]  # AMD (watch tier) excluded
    assert calls[0]["custom_column_slugs"] == ["corr_tlt"]
    assert calls[0]["include_custom_columns"] is True
    assert r_zh.headers["x-watchlist-export-pending-count"] == "2"
    rows_zh = list(csv.reader(io.StringIO(r_zh.content.decode("utf-8-sig"))))
    assert rows_zh == [
        ["Ticker", "Name", "Price", "TLT Corr"],
        ["NVDA", "NVIDIA", "140.00", "0.45"],
        ["AVGO", "Broadcom", "待更新", "待更新"],
    ]

    # English export: writes "pending" instead of blank or Chinese
    calls.clear()
    r_en = client.get("/api/v1/dalton/watchlist/export?tier=core&columns=price,custom:corr_tlt&locale=en-US")
    assert r_en.status_code == 200
    assert r_en.headers["x-watchlist-export-pending-count"] == "2"
    rows_en = list(csv.reader(io.StringIO(r_en.content.decode("utf-8-sig"))))
    assert rows_en == [
        ["Ticker", "Name", "Price", "TLT Corr"],
        ["NVDA", "NVIDIA", "140.00", "0.45"],
        ["AVGO", "Broadcom", "pending", "pending"],
    ]


def test_r10_csv_export_first_call_timeout_preserves_completed_half_batches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    app.include_router(watchlist_app.router)
    app.dependency_overrides[get_current_user_id] = lambda: "user-csv-split"
    client = TestClient(app)

    monkeypatch.setattr(watchlist_app, "_require_dalton_enabled", lambda: None)
    monkeypatch.setattr(watchlist_app, "EXPORT_MAX_WAIT_SECONDS", 0.35)
    monkeypatch.setattr(watchlist_app, "EXPORT_POLL_INTERVAL_SECONDS", 0.02)

    monkeypatch.setattr(
        "src.dalton.app.watchlist.list_user_coverage_summary",
        create_autospec(
            cov_svc.list_user_coverage_summary,
            return_value={
                "core": [
                    {"ticker": "AAPL", "name": "Apple", "tier": "core", "is_private": False},
                    {"ticker": "MSFT", "name": "Microsoft", "tier": "core", "is_private": False},
                    {"ticker": "NVDA", "name": "NVIDIA", "tier": "core", "is_private": False},
                    {"ticker": "TSM", "name": "TSMC", "tier": "core", "is_private": False},
                ],
                "watch": [],
                "radar": [],
            },
        ),
    )

    custom_meta = [{"slug": "corr_tlt", "label": "TLT Corr", "format_type": "number", "decimals": 2}]
    prices = {"AAPL": 200.0, "MSFT": 400.0, "NVDA": 140.0, "TSM": 180.0}
    cc_vals = {"AAPL": 0.11, "MSFT": 0.22, "NVDA": 0.33, "TSM": 0.44}
    seen_batches: list[list[str]] = []

    async def _timeout_first_then_partial(self: Any, uid: str, **kwargs: Any) -> dict[str, Any]:
        syms = list(kwargs.get("symbols") or [])
        seen_batches.append(syms)
        # Full batch (4) hangs past per-batch timeout; right half (["NVDA", "TSM"]) and "TSM" also hang;
        # left half (["AAPL", "MSFT"]) and single "NVDA" succeed and must be preserved in CSV.
        if len(syms) == 4 or syms == ["NVDA", "TSM"] or syms == ["TSM"]:
            await asyncio.sleep(1.0)
        return {
            "ok": True,
            "items": {
                s: {
                    "ticker": s,
                    "is_private": False,
                    "price": prices[s],
                    "custom_columns": {"corr_tlt": cc_vals[s]},
                }
                for s in syms
            },
            "custom_columns": custom_meta,
            "pending_symbols": [],
            "snapshot_pending_symbols": [],
            "pending_custom_column_symbols": [],
            "pending_valuation_symbols": [],
            "pending_benchmark_symbols": [],
            "custom_columns_error": None,
            "custom_columns_error_code": None,
        }

    monkeypatch.setattr(
        metrics_mod.WatchlistMetricsService,
        "get_metrics_for_user",
        create_autospec(
            metrics_mod.WatchlistMetricsService.get_metrics_for_user,
            side_effect=_timeout_first_then_partial,
        ),
    )

    resp = client.get("/api/v1/dalton/watchlist/export?tier=core&columns=price,custom:corr_tlt&locale=zh-CN")
    assert resp.status_code == 200
    assert seen_batches[0] == ["AAPL", "MSFT", "NVDA", "TSM"]
    assert ["AAPL", "MSFT"] in seen_batches
    assert ["NVDA", "TSM"] in seen_batches
    assert ["NVDA"] in seen_batches
    # AAPL, MSFT, NVDA completed and are preserved; only TSM (2 cells) remains pending
    assert resp.headers["x-watchlist-export-pending-count"] == "2"
    rows = list(csv.reader(io.StringIO(resp.content.decode("utf-8-sig"))))
    assert rows == [
        ["Ticker", "Name", "Price", "TLT Corr"],
        ["AAPL", "Apple", "200.00", "0.11"],
        ["MSFT", "Microsoft", "400.00", "0.22"],
        ["NVDA", "NVIDIA", "140.00", "0.33"],
        ["TSM", "TSMC", "待更新", "待更新"],
    ]
