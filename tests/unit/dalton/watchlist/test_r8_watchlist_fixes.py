"""Unit tests for lane 131 round 8 fixes (Items 2, 4, 5).

Covers:
- Item 4: custom column timeout when bars & benchmarks are already warm populates
  `pending_symbols` and `pending_custom_column_symbols` and recovers on short poll.
- Item 5: `_user_workspace_tickers` uses `ws_db.get_workspaces_for_user` preserving
  owner & non-deleted constraints, and adding a ticker with an existing owned workspace
  attaches `workspace_id` to the newly added watchlist entry.
- Item 2 (backend): `dalton_watchlist_views` view presets CRUD validation and
  `/api/v1/dalton/watchlist/views` + `/api/v1/dalton/watchlist/export` CSV export.
"""

from __future__ import annotations

import csv
import io
import math
import time
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from typing import Any
from unittest.mock import create_autospec

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.dalton.app.watchlist import router as watchlist_router
from src.dalton.coverage import service as cov_svc
from src.dalton.database import coverage as coverage_db
from src.dalton.watchlist import custom_columns as cc_mod
from src.dalton.watchlist import metrics as metrics_mod
from src.dalton.watchlist import policies as policies_mod
from src.dalton.watchlist import reconciler as reconciler_mod
from src.dalton.watchlist import service as service_mod
from src.dalton.watchlist import views as views_mod
from src.data_client.financial_data_provider import FinancialDataProvider
from src.data_client.market_data_provider import MarketDataProvider
from src.server.database import workspace as ws_db
from src.server.utils.api import get_current_user_id


def _make_daily_bars(
    n: int,
    *,
    start_price: float = 100.0,
    drift: float = 0.001,
    osc: float = 0.02,
    phase: float = 0.0,
) -> list[dict[str, Any]]:
    bars: list[dict[str, Any]] = []
    cur_date = date(2025, 1, 2)
    price = start_price
    idx = 0
    while len(bars) < n:
        if cur_date.weekday() < 5:
            ret = drift + osc * math.sin(idx * 0.27 + phase)
            price = max(1.0, price * (1.0 + ret))
            bars.append(
                {
                    "date": cur_date.isoformat(),
                    "open": round(price * 0.995, 4),
                    "high": round(price * 1.01, 4),
                    "low": round(price * 0.99, 4),
                    "close": round(price, 4),
                    "volume": 1_000_000 + idx * 1_000,
                }
            )
            idx += 1
        cur_date += timedelta(days=1)
    return bars


# ---------------------------------------------------------------------------
# Item 4: Warm-data custom column timeout populates pending_symbols for retry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_custom_column_timeout_with_warm_bars_and_benchmarks_populates_pending_and_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    metrics_mod._clear_metrics_cache_for_tests()
    cc_mod._clear_custom_column_cache_for_tests()

    nvda_bars = _make_daily_bars(290, start_price=100.0, drift=0.001, osc=0.02, phase=0.2)
    tlt_bars = _make_daily_bars(290, start_price=92.0, drift=0.0005, osc=0.02, phase=0.7)

    rows = [
        {"ticker": "NVDA", "name": "NVIDIA", "tier": "core", "is_private": False},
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

    # Pre-warm BOTH NVDA and TLT bars + NVDA snapshot so nothing is cold
    ck_nvda = metrics_mod._bars_cache_key(
        "NVDA", provider_name="yfinance", split_adjusted=True, min_calendar_days=420
    )
    ck_tlt = metrics_mod._bars_cache_key(
        "TLT", provider_name="yfinance", split_adjusted=True, min_calendar_days=420
    )
    await metrics_mod._write_bars_to_cache(ck_nvda, nvda_bars)
    await metrics_mod._write_bars_to_cache(ck_tlt, tlt_bars)
    metrics_mod._SNAPSHOT_CACHE["NVDA"] = (
        time.monotonic(),
        {
            "symbol": "NVDA",
            "price": nvda_bars[-1]["close"],
            "previous_close": nvda_bars[-2]["close"],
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
        create_autospec(
            metrics_mod._resolve_financial_provider,
            return_value=FinancialDataProvider(financial=None),
        ),
    )

    bench_col = {
        "column_id": str(uuid.uuid4()),
        "user_id": "u_warm_timeout",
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
    res_timeout = await svc.get_metrics_for_user(
        "u_warm_timeout", wait_for_cold=False, include_valuation=False
    )
    assert res_timeout["ok"] is True
    assert res_timeout["custom_columns_error"] is not None
    assert res_timeout["pending_benchmark_symbols"] == []
    assert res_timeout["pending_symbols"] == ["NVDA"]
    assert res_timeout["pending_custom_column_symbols"] == ["NVDA"]
    assert res_timeout["items"]["NVDA"]["custom_columns"]["corr_tlt_60"] is None

    # Short-poll subset recovers custom column value and clears pending lists
    res_recovered = await svc.get_metrics_for_user(
        "u_warm_timeout",
        symbols=res_timeout["pending_symbols"],
        wait_for_cold=False,
        include_valuation=False,
    )
    assert res_recovered["ok"] is True
    assert res_recovered["custom_columns_error"] is None
    assert res_recovered["pending_symbols"] == []
    assert res_recovered["pending_custom_column_symbols"] == []
    assert isinstance(res_recovered["items"]["NVDA"]["custom_columns"]["corr_tlt_60"], float)


@pytest.mark.asyncio
async def test_custom_column_validation_error_does_not_mark_symbols_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    metrics_mod._clear_metrics_cache_for_tests()
    nvda_bars = _make_daily_bars(290, start_price=100.0)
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
    ck_nvda = metrics_mod._bars_cache_key(
        "NVDA", provider_name="yfinance", split_adjusted=True, min_calendar_days=420
    )
    await metrics_mod._write_bars_to_cache(ck_nvda, nvda_bars)
    metrics_mod._SNAPSHOT_CACHE["NVDA"] = (
        time.monotonic(),
        {"symbol": "NVDA", "price": nvda_bars[-1]["close"], "previous_close": nvda_bars[-2]["close"], "currency": "USD"},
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
        create_autospec(
            metrics_mod._resolve_financial_provider,
            return_value=FinancialDataProvider(financial=None),
        ),
    )
    col = {
        "column_id": str(uuid.uuid4()),
        "user_id": "u_val_err",
        "slug": "dd_60",
        "label": "回撤",
        "format_type": "percent",
        "decimals": 1,
        "formula_spec": {"kind": "series_op", "op": "drawdown_from_high", "window_days": 60},
    }
    monkeypatch.setattr(
        metrics_mod,
        "list_custom_columns",
        create_autospec(metrics_mod.list_custom_columns, return_value=[col]),
    )
    monkeypatch.setattr(
        metrics_mod,
        "evaluate_custom_columns_async",
        create_autospec(
            metrics_mod.evaluate_custom_columns_async,
            side_effect=cc_mod.CustomColumnValidationError("invalid_spec", "bad formula"),
        ),
    )

    res = await metrics_mod.WatchlistMetricsService().get_metrics_for_user(
        "u_val_err", wait_for_cold=False, include_valuation=False
    )
    assert res["custom_columns_error"] == "bad formula"
    assert res["pending_symbols"] == []
    assert res["pending_custom_column_symbols"] == []


# ---------------------------------------------------------------------------
# Item 5: _user_workspace_tickers uses get_workspaces_for_user + add associates workspace
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_user_workspace_tickers_uses_get_workspaces_for_user_and_filters_owner_and_deleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    get_ws_mock = create_autospec(
        ws_db.get_workspaces_for_user,
        return_value=(
            [
                {"workspace_id": "ws-nvda", "user_id": "u-owner", "name": "nvda", "status": "running"},
                {"workspace_id": "ws-del", "user_id": "u-owner", "name": "AAPL", "status": "deleted"},
                {"workspace_id": "ws-home", "user_id": "u-owner", "name": "Home", "status": "running"},
                {"workspace_id": "ws-other", "user_id": "u-other", "name": "MSFT", "status": "running"},
                {"workspace_id": "ws-tsm", "user_id": "u-owner", "name": "TSM", "status": "stopped"},
            ],
            5,
        ),
    )
    monkeypatch.setattr(ws_db, "get_workspaces_for_user", get_ws_mock)

    mapping = await cov_svc._user_workspace_tickers("u-owner")
    assert mapping == {"NVDA": "ws-nvda", "TSM": "ws-tsm"}
    get_ws_mock.assert_awaited_once_with(
        user_id="u-owner",
        limit=None,
        include_deleted=False,
        include_home=False,
    )


@pytest.mark.asyncio
async def test_add_ticker_with_existing_owned_same_name_workspace_attaches_workspace_link(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Adding a ticker whose owner already has a non-deleted same-name workspace
    records the workspace association on preview and resulting watchlist summary."""
    uid = "u-ws-link"
    existing_rows: list[dict[str, Any]] = []

    get_ws_mock = create_autospec(
        ws_db.get_workspaces_for_user,
        return_value=(
            [
                {"workspace_id": "ws-nvda-1", "user_id": uid, "name": "NVDA", "status": "running"},
                {"workspace_id": "ws-del-1", "user_id": uid, "name": "AMD", "status": "deleted"},
            ],
            2,
        ),
    )
    monkeypatch.setattr(ws_db, "get_workspaces_for_user", get_ws_mock)

    monkeypatch.setattr(
        coverage_db,
        "list_coverage_rows",
        create_autospec(coverage_db.list_coverage_rows, side_effect=lambda _u, conn=None: list(existing_rows)),
    )
    monkeypatch.setattr(
        coverage_db,
        "list_coverage_groups",
        create_autospec(coverage_db.list_coverage_groups, return_value=[]),
    )
    monkeypatch.setattr(
        coverage_db,
        "get_earnings_calendar_mirror",
        create_autospec(coverage_db.get_earnings_calendar_mirror, return_value=None),
    )
    monkeypatch.setattr(
        coverage_db,
        "acquire_coverage_advisory_lock",
        create_autospec(coverage_db.acquire_coverage_advisory_lock, return_value=None),
    )

    async def _fake_upsert_rows(
        _u: str, rows: list[dict[str, Any]], conn: Any = None
    ) -> tuple[int, list[dict[str, Any]]]:
        stored = [dict(r) for r in rows]
        existing_rows.extend(stored)
        return len(stored), stored

    monkeypatch.setattr(
        coverage_db,
        "upsert_coverage_rows",
        create_autospec(coverage_db.upsert_coverage_rows, side_effect=_fake_upsert_rows),
    )
    monkeypatch.setattr(
        service_mod,
        "validate_and_enrich_tickers",
        create_autospec(
            service_mod.validate_and_enrich_tickers,
            return_value=(
                [
                    {"ticker": "NVDA", "name": "NVIDIA Corp", "market": "US"},
                    {"ticker": "AMD", "name": "AMD", "market": "US"},
                ],
                [],
            ),
        ),
    )
    monkeypatch.setattr(
        service_mod,
        "get_user_tier_policies",
        create_autospec(service_mod.get_user_tier_policies, return_value=policies_mod.DEFAULT_TIER_POLICIES),
    )
    monkeypatch.setattr(
        service_mod,
        "get_user_roster_state",
        create_autospec(service_mod.get_user_roster_state, return_value={"roster_revision": 1}),
    )
    monkeypatch.setattr(
        service_mod,
        "bump_user_roster_revision",
        create_autospec(service_mod.bump_user_roster_revision, return_value=2),
    )
    monkeypatch.setattr(
        service_mod,
        "list_all_user_automations",
        create_autospec(service_mod.list_all_user_automations, return_value=[]),
    )
    monkeypatch.setattr(
        service_mod,
        "resolve_company_workspace_id",
        create_autospec(service_mod.resolve_company_workspace_id, return_value=None),
    )
    monkeypatch.setattr(
        service_mod,
        "resolve_workspace_tracking_owner",
        create_autospec(service_mod.resolve_workspace_tracking_owner, return_value=uid),
    )
    monkeypatch.setattr(
        service_mod,
        "insert_reconcile_job",
        create_autospec(
            service_mod.insert_reconcile_job,
            return_value={"job_id": "job-ws-1", "status": "pending"},
        ),
    )
    monkeypatch.setattr(
        reconciler_mod.TierPolicyReconciler,
        "reconcile_job",
        create_autospec(
            reconciler_mod.TierPolicyReconciler.reconcile_job,
            return_value={"status": "completed", "failed_items": [], "yaml_synced": True},
        ),
    )

    class _FakeConn:
        @asynccontextmanager
        async def transaction(self):
            yield self

    @asynccontextmanager
    async def _fake_db_conn():
        yield _FakeConn()

    monkeypatch.setattr(coverage_db, "get_db_connection", _fake_db_conn)

    svc = service_mod.WatchlistMutationService()
    preview = await svc.preview_mutation(uid, action="add", tickers=["NVDA", "AMD"], tier="watch")
    assert preview["ok"] is True
    by_ticker_prev = {item["ticker"]: item for item in preview["affected_tickers"]}
    assert by_ticker_prev["NVDA"]["has_workspace"] is True
    assert by_ticker_prev["NVDA"]["workspace_id"] == "ws-nvda-1"
    assert by_ticker_prev["AMD"]["has_workspace"] is False
    assert by_ticker_prev["AMD"]["workspace_id"] is None

    result = await svc.execute_mutation(
        uid, action="add", tickers=["NVDA", "AMD"], tier="watch", source="ui"
    )
    assert result["ok"] is True
    assert result["added_tickers"] == ["NVDA", "AMD"]
    stored_by_ticker = {r["ticker"]: r for r in existing_rows}
    assert stored_by_ticker["NVDA"]["extra"]["workspace"] == {
        "name": "NVDA",
        "status": "active",
        "workspace_id": "ws-nvda-1",
    }
    assert stored_by_ticker["AMD"]["extra"]["workspace"]["status"] != "active"
    assert "workspace_id" not in stored_by_ticker["AMD"]["extra"]["workspace"]

    summary = await cov_svc.list_user_coverage_summary(uid)
    watch_by_ticker = {c["ticker"]: c for c in summary["watch"]}
    assert watch_by_ticker["NVDA"]["workspace"] == {
        "name": "NVDA",
        "status": "active",
        "workspace_id": "ws-nvda-1",
    }
    assert watch_by_ticker["NVDA"]["workspace_id"] == "ws-nvda-1"
    assert watch_by_ticker["AMD"]["workspace"]["status"] != "active"
    assert watch_by_ticker["AMD"]["workspace_id"] is None


# ---------------------------------------------------------------------------
# Item 2 (backend): Watchlist view presets CRUD & CSV export endpoints
# ---------------------------------------------------------------------------


def test_render_watchlist_csv_supports_tier_custom_columns_and_formula_neutralization() -> None:
    companies = [
        {
            "ticker": "NVDA",
            "name": "=HYPERLINK(bad)",
            "tier": "core",
            "is_private": False,
            "tags": ["+ai", "semis"],
        },
        {
            "ticker": "SPCX",
            "name": "SpaceX",
            "tier": "core",
            "is_private": True,
            "tags": [],
        },
        {
            "ticker": "NET",
            "name": "Cloudflare",
            "tier": "radar",
            "is_private": False,
            "tags": ["cloud"],
        },
    ]
    metrics_by_ticker = {
        "NVDA": {
            "ticker": "NVDA",
            "is_private": False,
            "price": 138.4,
            "chg_1d": -2.35,
            "pe_fy1": 31.2,
            "valuation": {"status": "ok"},
            "custom_columns": {"corr_tlt_252d": 0.42},
        },
        "SPCX": {"ticker": "SPCX", "is_private": True, "custom_columns": {}},
        "NET": {
            "ticker": "NET",
            "is_private": False,
            "price": 112.5,
            "chg_1d": 1.1,
            "pe_fy1": None,
            "valuation": {"status": "loss"},
            "custom_columns": {"corr_tlt_252d": -0.15},
        },
    }
    custom_cols = [
        {
            "slug": "corr_tlt_252d",
            "label": "TLT 252日相关性",
            "format_type": "number",
            "decimals": 2,
        }
    ]

    csv_text = views_mod.render_watchlist_csv(
        companies=companies,
        metrics_by_ticker=metrics_by_ticker,
        custom_columns=custom_cols,
        columns=["tier", "price", "chg_1d", "pe_fy1", "tags", "custom:corr_tlt_252d"],
        tier_filter="core",
    )
    rows = list(csv.reader(io.StringIO(csv_text)))
    assert rows[0] == ["Ticker", "Name", "Tier", "Price", "1D%", "FY1 P/E", "Tags", "TLT 252日相关性"]
    assert len(rows) == 3  # header + NVDA + SPCX (NET filtered out)
    # Formula injection neutralized on free-text name & tags, negative number preserved
    assert rows[1] == ["NVDA", "'=HYPERLINK(bad)", "core", "138.40", "-2.35%", "31.2x", "'+ai; semis", "0.42"]
    assert rows[2] == ["SPCX", "SpaceX", "core", "Unlisted", "", "Unlisted", "", ""]


def test_watchlist_views_and_export_endpoints(monkeypatch: pytest.MonkeyPatch) -> None:
    app = FastAPI()
    app.dependency_overrides[get_current_user_id] = lambda: "u-views"
    app.include_router(watchlist_router)
    client = TestClient(app)

    vid = str(uuid.uuid4())
    sample_view = {
        "view_id": vid,
        "user_id": "u-views",
        "name": "估值对比",
        "is_default": False,
        "columns": ["tier", "price", "pe_fy1"],
        "view_state": {"tier_filter": "core", "sort_field": "pe_fy1", "sort_dir": "asc"},
        "created_at": datetime.now(timezone.utc).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }

    monkeypatch.setattr(
        "src.dalton.app.watchlist.list_watchlist_views",
        create_autospec(views_mod.list_watchlist_views, return_value=[sample_view]),
    )
    monkeypatch.setattr(
        "src.dalton.app.watchlist.create_watchlist_view",
        create_autospec(views_mod.create_watchlist_view, return_value=sample_view),
    )
    monkeypatch.setattr(
        "src.dalton.app.watchlist.update_watchlist_view",
        create_autospec(views_mod.update_watchlist_view, return_value={**sample_view, "name": "估值对比2"}),
    )
    monkeypatch.setattr(
        "src.dalton.app.watchlist.delete_watchlist_view",
        create_autospec(
            views_mod.delete_watchlist_view,
            return_value={"ok": True, "deleted": True, "view_id": vid},
        ),
    )
    monkeypatch.setattr(
        "src.dalton.app.watchlist.list_user_coverage_summary",
        create_autospec(
            cov_svc.list_user_coverage_summary,
            return_value={
                "core": [{"ticker": "NVDA", "name": "NVIDIA", "tier": "core", "is_private": False}],
                "watch": [],
                "radar": [],
            },
        ),
    )
    monkeypatch.setattr(
        metrics_mod.WatchlistMetricsService,
        "get_metrics_for_user",
        create_autospec(
            metrics_mod.WatchlistMetricsService.get_metrics_for_user,
            return_value={
                "ok": True,
                "items": {"NVDA": {"ticker": "NVDA", "is_private": False, "price": 140.0}},
                "custom_columns": [],
            },
        ),
    )

    r_list = client.get("/api/v1/dalton/watchlist/views")
    assert r_list.status_code == 200
    assert r_list.json()["count"] == 1

    r_create = client.post(
        "/api/v1/dalton/watchlist/views",
        json={"name": "估值对比", "columns": ["tier", "price", "pe_fy1"]},
    )
    assert r_create.status_code == 200
    assert r_create.json()["view"]["view_id"] == vid

    r_patch = client.patch(
        f"/api/v1/dalton/watchlist/views/{vid}",
        json={"name": "估值对比2"},
    )
    assert r_patch.status_code == 200
    assert r_patch.json()["view"]["name"] == "估值对比2"

    r_del = client.delete(f"/api/v1/dalton/watchlist/views/{vid}")
    assert r_del.status_code == 200
    assert r_del.json()["deleted"] is True

    r_exp = client.get("/api/v1/dalton/watchlist/export?tier=core&columns=tier,price")
    assert r_exp.status_code == 200
    assert r_exp.headers["content-type"].startswith("text/csv")
    assert "attachment; filename=\"watchlist.csv\"" in r_exp.headers["content-disposition"]
    body = r_exp.content.decode("utf-8-sig")
    parsed = list(csv.reader(io.StringIO(body)))
    assert parsed == [["Ticker", "Name", "Tier", "Price"], ["NVDA", "NVIDIA", "core", "140.00"]]


def test_view_validation_rejects_unknown_custom_columns_and_system_user() -> None:
    cols = views_mod.validate_view_columns(
        ["tier", "position_52w", "custom:corr_tlt_252d", "tier"],
        owned_custom_slugs={"corr_tlt_252d"},
    )
    assert cols == ["tier", "range_52w", "custom:corr_tlt_252d"]

    with pytest.raises(views_mod.WatchlistViewValidationError) as exc_unknown:
        views_mod.validate_view_columns(["custom:other_user_col"], owned_custom_slugs=set())
    assert exc_unknown.value.code == "unknown_custom_column"

    st = views_mod.validate_view_state(
        {
            "tier_filter": "watch",
            "sort_field": "custom:corr_tlt_252d",
            "sort_dir": "asc",
            "grouped_by_tier": True,
            "holdings_only": False,
        },
        owned_custom_slugs={"corr_tlt_252d"},
    )
    assert st == {
        "tier_filter": "watch",
        "sort_field": "custom:corr_tlt_252d",
        "sort_dir": "asc",
        "grouped_by_tier": True,
        "holdings_only": False,
    }

    with pytest.raises(views_mod.WatchlistViewValidationError) as exc_sys:
        views_mod._require_human_user("system:dalton-company")
    assert exc_sys.value.code == "invalid_user"
