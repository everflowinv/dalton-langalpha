"""Offline unit tests for kr-leverage-monitor Naver single-source, paused KPIs, and downstream readers."""

from __future__ import annotations

import csv
import datetime as dt
import html as html_lib
import importlib.util
import json
from pathlib import Path
import re
import subprocess
from unittest.mock import create_autospec

import numpy as np
import pandas as pd
import pytest
import requests
import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
SKILL_DIR = REPO_ROOT / "scripts" / "dalton" / "data_assets" / "skills" / "kr-leverage-monitor"
CLI_PATH = SKILL_DIR / "scripts" / "kr_leverage_monitor_cli.py"
CROSSVIEW_PATH = REPO_ROOT / "scripts" / "dalton" / "data_assets" / "scripts" / "asia_leverage_crossview.py"
SENTIMENT_CLI_PATH = (
    REPO_ROOT
    / "scripts"
    / "dalton"
    / "data_assets"
    / "skills"
    / "sentiment-dashboard"
    / "scripts"
    / "sentiment_dashboard_cli.py"
)
MANIFEST_PATH = REPO_ROOT / "plugins" / "dalton_data" / "data_jobs" / "manifest.yaml"
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "kr_leverage"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_response(*, json_data=None, text: str = "") -> requests.Response:
    resp = create_autospec(requests.Response, instance=True)
    resp.text = text if text else (json.dumps(json_data) if json_data is not None else "")
    resp.content = resp.text.encode("utf-8")
    if json_data is not None:
        resp.json.return_value = json_data
    return resp


def _read_csv_rows(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    with path.open(newline="", encoding="utf-8") as f:
        rd = csv.DictReader(f)
        assert rd.fieldnames is not None
        return list(rd.fieldnames), list(rd)


def _seed_historical_kofia_csvs(data_dir: Path) -> None:
    """Seed historical KOFIA CSVs (through 2026-11-25) that must remain untouched by Naver deposit sync."""
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "kofia_credit.csv").write_text(
        "date,credit_loan_total,credit_loan_kospi,credit_loan_kosdaq,stock_borrow_total,"
        "stock_borrow_kospi,stock_borrow_kosdaq,unknown8,collateral_loan\n"
        "2026-11-24,25877746,20020227,5857519,24341,21682,2658,0,25064614\n"
        "2026-11-25,25412277,19682178,5730099,22386,19604,2782,0,24940693\n",
        encoding="utf-8",
    )
    (data_dir / "kofia_funds.csv").write_text(
        "date,investor_deposit,deriv_deposit_unverified,cma_or_rp_unverified,"
        "unsettled_margin,forced_sell_amt,forced_sell_pct\n"
        "2026-11-24,89120000,51000000,104000000,980000,72000,7.3\n"
        "2026-11-25,89950000,51200000,104500000,990000,81000,8.2\n",
        encoding="utf-8",
    )
    (data_dir / "kofia_kospi.csv").write_text(
        "date,index_close,volume,value,mcap,foreign_mcap,foreign_pct\n"
        "2026-11-24,5006.03,194134300,15768220,4104822808,1575499520,38.382\n"
        "2026-11-25,4697.51,205390600,18291349,3847662962,1455431226,37.826\n",
        encoding="utf-8",
    )
    (data_dir / "kofia_kosdaq.csv").write_text(
        "date,index_close,volume,value,mcap,foreign_mcap,foreign_pct\n"
        "2026-11-24,665.88,441902400,5926822,381376451,41510149,10.884\n"
        "2026-11-25,650.64,441495100,5452930,372737519,40776156,10.94\n",
        encoding="utf-8",
    )
    (data_dir / "vkospi.csv").write_text(
        "date,close,open,high,low\n"
        "2026-12-08,51.27,51.91,52.02,51.26\n"
        "2026-12-10,47.09,47.8,48.1,47.09\n",
        encoding="utf-8",
    )


def test_skill_layout_freesis_and_dead_code_removed() -> None:
    assert (SKILL_DIR / "SKILL.md").is_file()
    assert (SKILL_DIR / "run.sh").is_file()
    assert (SKILL_DIR / "requirements.txt").is_file()
    assert CLI_PATH.is_file()
    assert (SKILL_DIR / "assets" / "echarts.min.js").is_file()

    src = CLI_PATH.read_text(encoding="utf-8")
    for removed in (
        "freesis.kofia.or.kr",
        "getMetaDataList.do",
        "STATSCU01000000",
        "FLOW_MARKETS",
        "fsell_pct_ma20",
        "hk_shares_hist",
    ):
        assert removed not in src

    cli = _load_module("kr_leverage_monitor_cli_layout", CLI_PATH)
    assert not hasattr(cli, "kofia_fetch")
    assert not hasattr(cli, "sync_kofia")
    assert not hasattr(cli, "KOFIA_TABLES")
    assert cli.FLOW_HEADER == ["date", *cli.FLOW_GUBUN]
    assert all("listed" not in meta for meta in cli.HK_ETP.values())
    assert all(isinstance(v, tuple) and v[1] in ("lev", "inv") for v in cli.INDEX_ETF_CODES.values())

    selftest_src = (SENTIMENT_CLI_PATH.parent / "sentiment_dashboard_selftest.py").read_text(encoding="utf-8")
    assert "research-outputs/kr-leverage/data/naver_deposit.csv" in selftest_src
    assert "research-outputs/kr-leverage/data/kofia_credit.csv" not in selftest_src


def test_workspace_resolution_matches_cron_command_tasks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cli = _load_module("kr_leverage_monitor_cli_ws", CLI_PATH)
    for var in ("DALTON_DATA_TASK_WORKSPACE", "DALTON_WORKSPACE", "OPENCLAW_WORKSPACE", "WORKDIR"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.chdir(tmp_path)
    assert cli._resolve_workspace() == tmp_path

    # DALTON_WORKSPACE takes precedence over OPENCLAW_WORKSPACE (matches cron_command_tasks.py:38)
    monkeypatch.setenv("OPENCLAW_WORKSPACE", str(tmp_path / "oc"))
    monkeypatch.setenv("DALTON_WORKSPACE", str(tmp_path / "dalton"))
    assert cli._resolve_workspace() == tmp_path / "dalton"

    monkeypatch.setenv("DALTON_DATA_TASK_WORKSPACE", str(tmp_path / "task"))
    assert cli._resolve_workspace() == tmp_path / "task"


def test_manifest_t8_title_updated_and_command_preserved() -> None:
    raw = yaml.safe_load(MANIFEST_PATH.read_text(encoding="utf-8"))
    t8 = next(t for t in raw["tasks"] if t["task_code"] == "T8")
    assert t8["job_key"] == "kr-leverage-daily"
    assert "KOFIA/Naver" not in t8["title"]
    assert "(Naver -> research-outputs/kr-leverage)" in t8["title"]
    assert t8["command"] == "bash skills/kr-leverage-monitor/run.sh run"
    assert t8["command_argv"] == ["sh", "-c", "bash skills/kr-leverage-monitor/run.sh run"]
    assert t8["secret_names"] == []


def test_naver_deposit_writes_only_naver_deposit_and_leaves_kofia_untouched(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cli = _load_module("kr_leverage_monitor_cli_dep", CLI_PATH)
    out_root = tmp_path / "research-outputs" / "kr-leverage"
    data_dir = out_root / "data"
    _seed_historical_kofia_csvs(data_dir)
    # Pre-seed naver_deposit through 2026-11-25 to verify automatic gap backfill past 14d window.
    (data_dir / "naver_deposit.csv").write_text(
        "date,customer_deposit_100mw,credit_loan_100mw\n"
        "2026-11-25,899500,249980\n",
        encoding="utf-8",
    )

    kofia_credit_before = (data_dir / "kofia_credit.csv").read_text(encoding="utf-8")
    kofia_funds_before = (data_dir / "kofia_funds.csv").read_text(encoding="utf-8")

    monkeypatch.setattr(cli, "OUT_ROOT", out_root)
    monkeypatch.setattr(cli, "DATA_DIR", data_dir)
    monkeypatch.setattr(cli, "HTML_PATH", out_root / "index.html")
    monkeypatch.setattr(cli, "TODAY", dt.date(2026, 12, 15))

    deposit_payload = json.loads((FIXTURES_DIR / "naver_trend_deposit.json").read_text(encoding="utf-8"))
    requested_urls: list[tuple[str, dict]] = []

    def _fake_get(url: str, *, headers=None, timeout=30, **kwargs) -> requests.Response:
        params = dict(kwargs.get("params") or {})
        requested_urls.append((url, params))
        if url.endswith("/trendDeposit"):
            page = int(params.get("startIdx", 0))
            return _make_response(json_data=deposit_payload if page == 0 else {"content": []})
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(cli, "get", create_autospec(cli.get, side_effect=_fake_get))

    added, total = cli.sync_naver_deposit("2026-12-01")
    assert len(requested_urls) == 1
    assert added == 9  # 2026-11-26..2026-12-08
    assert total == 10

    # naver_deposit.csv updated cleanly without duplicates.
    dep_hdr, dep_rows = _read_csv_rows(data_dir / "naver_deposit.csv")
    assert dep_hdr == cli.DEPOSIT_HEADER
    dep_dates = [r["date"] for r in dep_rows]
    assert dep_dates == sorted(set(dep_dates))
    dep_by_date = {r["date"]: r for r in dep_rows}
    assert dep_by_date["2026-11-26"]["credit_loan_100mw"] == "246110"
    assert dep_by_date["2026-12-08"]["customer_deposit_100mw"] == "913259"
    assert dep_by_date["2026-12-08"]["credit_loan_100mw"] == "243928"

    # kofia_credit.csv & kofia_funds.csv must NOT be modified by Naver sync.
    assert (data_dir / "kofia_credit.csv").read_text(encoding="utf-8") == kofia_credit_before
    assert (data_dir / "kofia_funds.csv").read_text(encoding="utf-8") == kofia_funds_before

    # Re-running is idempotent.
    dep_text = (data_dir / "naver_deposit.csv").read_text(encoding="utf-8")
    added2, total2 = cli.sync_naver_deposit("2026-12-01")
    assert added2 == 0 and total2 == 10
    assert (data_dir / "naver_deposit.csv").read_text(encoding="utf-8") == dep_text


def test_naver_index_prices_incremental_merge_and_preserves_mcap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cli = _load_module("kr_leverage_monitor_cli_idx", CLI_PATH)
    out_root = tmp_path / "research-outputs" / "kr-leverage"
    data_dir = out_root / "data"
    _seed_historical_kofia_csvs(data_dir)

    monkeypatch.setattr(cli, "OUT_ROOT", out_root)
    monkeypatch.setattr(cli, "DATA_DIR", data_dir)
    monkeypatch.setattr(cli, "TODAY", dt.date(2026, 12, 15))

    kospi_txt = (FIXTURES_DIR / "naver_sise_kospi.txt").read_text(encoding="utf-8")
    kosdaq_txt = (FIXTURES_DIR / "naver_sise_kosdaq.txt").read_text(encoding="utf-8")
    seen_starts: dict[str, str] = {}

    def _fake_get(url: str, *, headers=None, timeout=30, **kwargs) -> requests.Response:
        params = dict(kwargs.get("params") or {})
        sym = params.get("symbol")
        seen_starts[sym] = params["startTime"]
        if sym == "KOSPI":
            return _make_response(text=kospi_txt)
        if sym == "KOSDAQ":
            return _make_response(text=kosdaq_txt)
        raise AssertionError(f"Unexpected request: {url} {params}")

    monkeypatch.setattr(cli, "get", create_autospec(cli.get, side_effect=_fake_get))

    summary = cli.sync_index_prices("2026-12-01")
    assert seen_starts == {"KOSPI": "20261125", "KOSDAQ": "20261125"}
    assert summary["kofia_kospi"][0] == 5
    assert summary["kofia_kosdaq"][0] == 5

    kp_hdr, kp_rows = _read_csv_rows(data_dir / "kofia_kospi.csv")
    assert kp_hdr == cli.INDEX_HEADER
    kp_by_date = {r["date"]: r for r in kp_rows}
    assert kp_by_date["2026-11-25"]["mcap"] == "3847662962"
    assert kp_by_date["2026-11-25"]["foreign_pct"] == "37.826"
    assert kp_by_date["2026-12-10"]["index_close"] == "4915.6"
    for empty_col in ("volume", "value", "mcap", "foreign_mcap", "foreign_pct"):
        assert kp_by_date["2026-12-10"][empty_col] == ""

    summary2 = cli.sync_index_prices("2026-12-01")
    assert summary2["kofia_kospi"][0] == 0
    assert summary2["kofia_kosdaq"][0] == 0


def test_fresh_workspace_does_not_create_kofia_credit_or_funds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cli = _load_module("kr_leverage_monitor_cli_fresh", CLI_PATH)
    out_root = tmp_path / "research-outputs" / "kr-leverage"
    data_dir = out_root / "data"
    monkeypatch.setattr(cli, "OUT_ROOT", out_root)
    monkeypatch.setattr(cli, "DATA_DIR", data_dir)
    monkeypatch.setattr(cli, "HTML_PATH", out_root / "index.html")
    monkeypatch.setattr(cli, "TODAY", dt.date(2026, 12, 11))

    deposit_payload = json.loads((FIXTURES_DIR / "naver_trend_deposit.json").read_text(encoding="utf-8"))
    kospi_txt = (FIXTURES_DIR / "naver_sise_kospi.txt").read_text(encoding="utf-8")
    kosdaq_txt = (FIXTURES_DIR / "naver_sise_kosdaq.txt").read_text(encoding="utf-8")

    def _fake_get(url: str, *, headers=None, timeout=30, **kwargs) -> requests.Response:
        params = dict(kwargs.get("params") or {})
        if url.endswith("/trendDeposit"):
            return _make_response(json_data=deposit_payload if int(params.get("startIdx", 0)) == 0 else {"content": []})
        if params.get("symbol") == "KOSPI":
            return _make_response(text=kospi_txt)
        if params.get("symbol") == "KOSDAQ":
            return _make_response(text=kosdaq_txt)
        raise AssertionError(f"Unexpected request: {url} {params}")

    monkeypatch.setattr(cli, "get", create_autospec(cli.get, side_effect=_fake_get))

    cli.sync_naver_deposit("2026-11-25")
    cli.sync_index_prices("2026-11-25")

    assert (data_dir / "naver_deposit.csv").is_file()
    assert (data_dir / "kofia_kospi.csv").is_file()
    assert (data_dir / "kofia_kosdaq.csv").is_file()
    assert not (data_dir / "kofia_credit.csv").exists()
    assert not (data_dir / "kofia_funds.csv").exists()

    dash = cli.build_dashboard()
    assert dash["ok"] is True
    assert (out_root / "index.html").is_file()


def test_dashboard_paused_kpis_empty_and_excluded_from_composite_while_history_kept(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cli = _load_module("kr_leverage_monitor_cli_dash", CLI_PATH)
    out_root = tmp_path / "research-outputs" / "kr-leverage"
    data_dir = out_root / "data"
    _seed_historical_kofia_csvs(data_dir)

    monkeypatch.setattr(cli, "OUT_ROOT", out_root)
    monkeypatch.setattr(cli, "DATA_DIR", data_dir)
    monkeypatch.setattr(cli, "HTML_PATH", out_root / "index.html")
    monkeypatch.setattr(cli, "TODAY", dt.date(2026, 12, 11))

    deposit_payload = json.loads((FIXTURES_DIR / "naver_trend_deposit.json").read_text(encoding="utf-8"))
    flows_payload = json.loads((FIXTURES_DIR / "naver_flows_kospi.json").read_text(encoding="utf-8"))
    kospi_txt = (FIXTURES_DIR / "naver_sise_kospi.txt").read_text(encoding="utf-8")
    kosdaq_txt = (FIXTURES_DIR / "naver_sise_kosdaq.txt").read_text(encoding="utf-8")

    def _fake_get(url: str, *, headers=None, timeout=30, **kwargs) -> requests.Response:
        params = dict(kwargs.get("params") or {})
        page = int(params.get("startIdx", 0))
        if url.endswith("/trendDeposit"):
            return _make_response(json_data=deposit_payload if page == 0 else {"content": []})
        if url.endswith("/trend/daily"):
            return _make_response(json_data=flows_payload if page == 0 else {"content": []})
        if params.get("symbol") == "KOSPI":
            return _make_response(text=kospi_txt)
        if params.get("symbol") == "KOSDAQ":
            return _make_response(text=kosdaq_txt)
        raise AssertionError(f"Unexpected request: {url} {params}")

    monkeypatch.setattr(cli, "get", create_autospec(cli.get, side_effect=_fake_get))

    cli.sync_naver_deposit("2026-11-25")
    cli.sync_index_prices("2026-11-25")
    cli.sync_flows("2026-12-01", market_keys=("kospi",))

    dash = cli.build_dashboard()
    assert dash["ok"] is True
    html = (out_root / "index.html").read_text(encoding="utf-8")
    match = re.search(r'<script type="application/json" id="payload">(.*?)</script>', html, re.S)
    assert match is not None
    payload = json.loads(match.group(1))

    assert payload["asof"]["credit"] == "2026-12-08"
    kpis = {k["name"]: k for k in payload["kpis"]}

    # Live Naver KPIs populated from 2026-12-08 latest row.
    assert kpis["信用融资余额"]["value"] == pytest.approx(24.39, abs=0.01)
    assert kpis["投资者预托金"]["value"] == pytest.approx(91.3, abs=0.1)
    assert kpis["融资/预托金"]["value"] == pytest.approx(243928 / 913259 * 100, abs=0.1)

    # Paused KOFIA columns empty on 2026-12-08 -> KPI cards empty (None) and excluded from composite!
    for paused_kpi in ("融资/总市值", "反向卖出金额", "反向卖出/未收金", "担保融资余额"):
        assert kpis[paused_kpi]["value"] is None
        assert kpis[paused_kpi]["chg5d"] is None
        assert kpis[paused_kpi]["pct_3y"] is None
        assert kpis[paused_kpi]["pct_full"] is None

    parts = payload["composite_parts"]
    assert parts["融资/预托金"] is not None
    assert parts["融资余额"] is not None
    assert parts["融资/总市值"] is None
    assert parts["未收金/预托金"] is None
    expected_comp = round((parts["融资/预托金"] + parts["融资余额"]) / 2, 1)
    assert payload["composite"] == expected_comp

    # Historical curves still drawn through 2026-11-25 and aligned cleanly.
    assert payload["credit"]["dates"][-1] == "2026-12-08"
    assert payload["credit"]["total"][-1] == pytest.approx(24.39, abs=0.01)
    assert payload["credit"]["kospi"][-1] is None
    assert any(v is not None for v in payload["credit"]["kospi"])
    assert any(v is not None for v in payload["ratios"]["c2m"])
    assert payload["ratios"]["c2m"][-1] is None
    assert any(v is not None for v in payload["funds"]["fsell_pct"])
    assert payload["funds"]["fsell_pct"][-1] is None
    assert "shares_hist" not in payload["hk"]


def test_dashboard_single_latest_row_when_credit_blank_on_newest_deposit_day(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When newest naver_deposit row has deposit only (blank credit), KPIs & composite stay on that same date."""
    cli = _load_module("kr_leverage_monitor_cli_single_latest", CLI_PATH)
    out_root = tmp_path / "research-outputs" / "kr-leverage"
    data_dir = out_root / "data"
    _seed_historical_kofia_csvs(data_dir)
    (data_dir / "naver_deposit.csv").write_text(
        "date,customer_deposit_100mw,credit_loan_100mw\n"
        "2026-11-25,899500,249980\n"
        "2026-11-26,901840,\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(cli, "OUT_ROOT", out_root)
    monkeypatch.setattr(cli, "DATA_DIR", data_dir)
    monkeypatch.setattr(cli, "HTML_PATH", out_root / "index.html")

    dash = cli.build_dashboard()
    assert dash["ok"] is True
    html = (out_root / "index.html").read_text(encoding="utf-8")
    match = re.search(r'<script type="application/json" id="payload">(.*?)</script>', html, re.S)
    assert match is not None
    payload = json.loads(match.group(1))

    assert payload["asof"]["credit"] == "2026-11-26"
    kpis = {k["name"]: k for k in payload["kpis"]}
    assert kpis["投资者预托金"]["value"] == pytest.approx(90.2, abs=0.1)
    for empty_name in ("信用融资余额", "融资/预托金", "融资/总市值", "反向卖出金额", "反向卖出/未收金", "担保融资余额"):
        assert kpis[empty_name]["value"] is None
    assert all(v is None for v in payload["composite_parts"].values())
    assert payload["composite"] is None


def test_dashboard_latest_row_follows_deposit_csv_date_and_vkospi_same_day(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Newest deposit row with both fields empty still sets the date; VKOSPI is read on that date."""
    cli = _load_module("kr_leverage_monitor_cli_empty_latest", CLI_PATH)
    out_root = tmp_path / "research-outputs" / "kr-leverage"
    data_dir = out_root / "data"
    _seed_historical_kofia_csvs(data_dir)
    (data_dir / "naver_deposit.csv").write_text(
        "date,customer_deposit_100mw,credit_loan_100mw\n"
        "2026-11-25,899500,249980\n"
        "2026-12-08,,\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(cli, "OUT_ROOT", out_root)
    monkeypatch.setattr(cli, "DATA_DIR", data_dir)
    monkeypatch.setattr(cli, "HTML_PATH", out_root / "index.html")

    cli.build_dashboard()
    html = (out_root / "index.html").read_text(encoding="utf-8")
    match = re.search(r'<script type="application/json" id="payload">(.*?)</script>', html, re.S)
    assert match is not None
    payload = json.loads(match.group(1))

    assert payload["asof"]["credit"] == "2026-12-08"
    kpis = {k["name"]: k for k in payload["kpis"]}
    assert kpis["信用融资余额"]["value"] is None
    assert kpis["投资者预托金"]["value"] is None
    assert kpis["VKOSPI 波动率指数"]["value"] == pytest.approx(51.27)


def test_crossview_current_reading_filter_applies_to_korea_only() -> None:
    crossview = _load_module("asia_leverage_crossview_scope_test", CROSSVIEW_PATH)
    old = {"label": "旧读数", "available": True, "stale": True, "asof": "2026-11-25",
           "pct_1y": 99.0, "direction": 1, "tier": 1, "value_fmt": "1", "unit": ""}
    other = {"market": "日本", "indicators": [old], "stress": [old]}
    assert "旧读数" in crossview.evidence_line(other)
    assert "旧读数" in (crossview.stress_extremes(other) or "")
    kr = {"market": "韩国", "indicators": [old], "stress": [old], "_reading_cutoff": "2026-12-08"}
    assert crossview.evidence_line(kr) == ""
    assert crossview.stress_extremes(kr) is None


def test_crowd_evidence_shows_renormalised_weights() -> None:
    crossview = _load_module("asia_leverage_crossview_weight_test", CROSSVIEW_PATH)
    idx = pd.bdate_range("2023-01-02", periods=900)
    bal = pd.Series(np.linspace(10, 30, len(idx)), index=idx.strftime("%Y-%m-%d"))
    denom = pd.Series(np.linspace(100, 200, len(idx)), index=idx.strftime("%Y-%m-%d"))
    _, no_r = crossview.crowding_history(bal, denom, denom_cutoff=idx[-50])
    assert no_r["R"] is None and no_r["weights"] == {"L": 50, "T": 50}
    line = crossview.crowd_evidence({"crowd_components": no_r})
    assert "(权50%)" in line and "40%" not in line
    _, full_c = crossview.crowding_history(bal, denom)
    assert full_c["weights"] == {"L": 40, "T": 40, "R": 20}
    full = crossview.crowd_evidence({"crowd_components": full_c})
    assert full.count("(权40%)") == 2 and "(权20%)" in full


def test_crossview_korea_drops_stale_readings_without_deposit_file() -> None:
    crossview = _load_module("asia_leverage_crossview_nodep_test", CROSSVIEW_PATH)
    old = {"label": "旧读数", "available": True, "stale": True, "asof": "2026-11-25",
           "pct_1y": 99.0, "direction": 1, "tier": 1, "value_fmt": "1", "unit": ""}
    kr = {"market": "韩国", "indicators": [old], "stress": [old], "_reading_cutoff": ""}
    assert crossview.evidence_line(kr) == ""
    assert crossview.stress_extremes(kr) is None


def test_downstream_crossview_and_sentiment_read_naver_deposit_and_handle_paused_mcap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "research-outputs" / "kr-leverage" / "data"
    data_dir.mkdir(parents=True, exist_ok=True)

    # Build >1 year of business days through 2026-12-10; mcap stops at 2026-11-25.
    all_dates = pd.bdate_range("2025-01-02", "2026-12-10")
    dep_dates = all_dates[all_dates <= "2026-12-08"]
    mcap_dates = all_dates[all_dates <= "2026-11-25"]

    pd.DataFrame({
        "date": dep_dates.strftime("%Y-%m-%d"),
        "customer_deposit_100mw": np.linspace(800000, 913259, len(dep_dates)).round(0).astype(int),
        "credit_loan_100mw": np.linspace(200000, 243928, len(dep_dates)).round(0).astype(int),
    }).to_csv(data_dir / "naver_deposit.csv", index=False)

    # Deliberately omit kofia_credit.csv (or put different value) to prove readers read naver_deposit.csv only!
    pd.DataFrame({
        "date": mcap_dates.strftime("%Y-%m-%d"),
        "credit_loan_total": np.full(len(mcap_dates), 99999999),
    }).to_csv(data_dir / "kofia_credit.csv", index=False)

    forced_vals = np.full(len(mcap_dates), 5.0)
    forced_vals[-1] = 25.0  # 100th pctile on 2026-11-25: must NOT leak into current 极端信号
    pd.DataFrame({
        "date": mcap_dates.strftime("%Y-%m-%d"),
        "investor_deposit": np.full(len(mcap_dates), 99999999),
        "forced_sell_pct": forced_vals,
    }).to_csv(data_dir / "kofia_funds.csv", index=False)

    pd.DataFrame({
        "date": all_dates.strftime("%Y-%m-%d"),
        "close": np.full(len(all_dates), 25.0),
    }).to_csv(data_dir / "vkospi.csv", index=False)

    kospi_rows = []
    kosdaq_rows = []
    for d in all_dates:
        iso = d.strftime("%Y-%m-%d")
        has_mcap = d <= pd.Timestamp("2026-11-25")
        kospi_rows.append({"date": iso, "index_close": 4915.6 if iso == "2026-12-10" else 4700.0, "mcap": 3847662962 if has_mcap else ""})
        kosdaq_rows.append({"date": iso, "index_close": 686.7 if iso == "2026-12-10" else 650.0, "mcap": 372737519 if has_mcap else ""})
    pd.DataFrame(kospi_rows).to_csv(data_dir / "kofia_kospi.csv", index=False)
    pd.DataFrame(kosdaq_rows).to_csv(data_dir / "kofia_kosdaq.csv", index=False)

    # 1. asia_leverage_crossview.py: build_kr() + crowding_history()
    crossview = _load_module("asia_leverage_crossview_r2_test", CROSSVIEW_PATH)
    monkeypatch.setitem(crossview.DIRS, "kr", data_dir)
    monkeypatch.setattr(crossview, "TODAY", dt.date(2026, 12, 11))
    kr = crossview.build_kr()
    by_label = {item["label"]: item for item in kr["indicators"] + kr["stress"]}
    assert by_label["信用融资余额"]["asof"] == "2026-12-08"
    assert by_label["信用融资余额"]["value"] == pytest.approx(24.393, abs=1e-3)
    assert by_label["投资者预托金"]["asof"] == "2026-12-08"
    assert by_label["投资者预托金"]["value"] == pytest.approx(91.326, abs=1e-3)
    assert by_label["信用融资/两市市值"]["asof"] == "2026-11-25"
    assert kr["_chart"]["idx"].index[-1] == "2026-12-10"

    comp, last_comp = crossview.crowding_history(
        kr["_crowd"]["bal"],
        kr["_crowd"]["denom"],
        weekly=False,
        denom_cutoff=kr["_crowd"]["denom_cutoff"],
    )
    assert comp is not None and last_comp is not None
    assert last_comp["asof"] == "2026-12-08"
    # KR mcap stopped on 2026-11-25 -> R must be None on 2026-12-08 and weights renormalized over L & T only.
    assert last_comp["R"] is None
    assert last_comp["L"] is not None and last_comp["T"] is not None
    assert float(comp.iloc[-1]) == pytest.approx((last_comp["L"] + last_comp["T"]) / 2, abs=0.2)

    # Current card sections (核心指标 / 极端信号) exclude paused 11-25 mcap ratio and forced_sell_pct.
    core_line = crossview.evidence_line(kr)
    assert "信用融资余额" in core_line
    assert "信用融资/两市市值" not in core_line
    ext_line = crossview.stress_extremes(kr)
    assert ext_line is None or "强平" not in ext_line

    # Other markets without denom_cutoff preserve pre-existing ffill behavior when denom is 1 day behind.
    denom_1d_behind = pd.Series(
        np.linspace(1000.0, 1200.0, len(dep_dates) - 1),
        index=dep_dates[:-1].strftime("%Y-%m-%d"),
    )
    comp_other, last_other = crossview.crowding_history(
        kr["_crowd"]["bal"], denom_1d_behind, weekly=False
    )
    assert comp_other is not None and last_other is not None
    assert last_other["R"] is not None

    # 2. sentiment_dashboard_cli.py: asia_leverage_series() + asia_country_charts()
    upstream_sentiment_dir = REPO_ROOT / "tests" / "fixtures" / "dalton" / "sentiment_dashboard_upstream"
    monkeypatch.syspath_prepend(str(upstream_sentiment_dir))
    monkeypatch.syspath_prepend(str(SENTIMENT_CLI_PATH.parent))
    sentiment = _load_module("sentiment_dashboard_cli_r2_test", SENTIMENT_CLI_PATH)

    series_map = sentiment.asia_leverage_series(tmp_path)
    kr_credit = series_map["kr_credit_total"]
    assert kr_credit.index[-1].strftime("%Y-%m-%d") == "2026-12-08"
    assert float(kr_credit.iloc[-1]) == pytest.approx(24.3928, abs=1e-4)
    kr_ratio = series_map["kr_credit_ratio"]
    assert kr_ratio.index[-1].strftime("%Y-%m-%d") == "2026-11-25"

    # Verify asia_country_charts sets maxGapDays on the ratio series so hover past 11-25 shows "暂无数据".
    msci_series = pd.Series(np.linspace(800.0, 950.0, len(all_dates)), index=all_dates)
    monkeypatch.setattr(
        sentiment,
        "fetch_msci_levels",
        create_autospec(sentiment.fetch_msci_levels, return_value=(msci_series, "live")),
    )
    cfg = {
        "asia_leverage_charts": {
            "start": "2025-01-01",
            "countries": [
                {
                    "key": "kr",
                    "name": "韩国",
                    "msci_code": "941000",
                    "msci_currency": "KRW",
                    "msci_name": "MSCI韩国指数",
                    "msci_color": "#8fb7ff",
                    "indicators": [
                        {"id": "kr_credit_total", "label": "信用融资余额", "unit": "兆₩", "color": "#4da3ff"},
                        {"id": "kr_credit_ratio", "label": "信用融资比率", "unit": "%", "color": "#ff9d3c"},
                    ],
                }
            ],
        }
    }
    res = sentiment.asia_country_charts(tmp_path, cfg, refresh=False)
    charts_json = [
        json.loads(html_lib.unescape(m.group(1)))
        for m in re.finditer(r'data-chart="([^"]+)"', res["html"])
    ]
    assert len(charts_json) == 2
    ratio_chart = charts_json[1]
    ratio_series_payload = ratio_chart["series"][0]
    msci_series_payload = ratio_chart["series"][1]
    assert ratio_series_payload["data"][-1][0] == "2026-11-25"
    assert ratio_series_payload["maxGapDays"] == 14

    # Execute the actual generated JS hoverPoint() against the generated chart payload:
    # hovering past 2026-11-25 (including 11-26 and 12-02, within 7 days) must yield null ("暂无数据").
    js_src = sentiment.shared_panel_js()
    fn_match = re.search(r"function hoverPoint\(s,t\)\{[^\n]+\}", js_src)
    assert fn_match is not None
    node_script = (
        f"{fn_match.group(0)}\n"
        f"const ratio = {json.dumps(ratio_series_payload)};\n"
        f"const msci = {json.dumps(msci_series_payload)};\n"
        "const dates = ['2026-11-25', '2026-11-26', '2026-12-02', '2026-12-10'];\n"
        "const out = Object.fromEntries(dates.map(d => {\n"
        "  const t = +new Date(d);\n"
        "  return [d, {ratio: hoverPoint(ratio, t), msci: hoverPoint(msci, t)}];\n"
        "}));\n"
        "console.log(JSON.stringify(out));\n"
    )
    proc = subprocess.run(["node", "-e", node_script], capture_output=True, text=True, check=True, timeout=15)
    hover_results = json.loads(proc.stdout)
    assert hover_results["2026-11-25"]["ratio"] is not None
    assert hover_results["2026-11-26"]["ratio"] is None
    assert hover_results["2026-12-02"]["ratio"] is None
    assert hover_results["2026-12-10"]["ratio"] is None
    assert hover_results["2026-11-26"]["msci"] is not None
    assert hover_results["2026-12-02"]["msci"] is not None
    assert hover_results["2026-12-10"]["msci"] is not None


def test_self_test_reuses_daily_fetch_helpers(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli = _load_module("kr_leverage_monitor_cli_selftest", CLI_PATH)
    monkeypatch.setattr(cli, "TODAY", dt.date(2026, 12, 11))

    mock_flows = create_autospec(cli.fetch_flows, return_value={"2026-12-10": {"date": "2026-12-10"}})
    mock_dep = create_autospec(cli.fetch_naver_deposit, return_value={"2026-12-08": {"date": "2026-12-08"}})
    mock_idx = create_autospec(cli.fetch_index_prices, return_value={"2026-12-10": {"date": "2026-12-10", "index_close": 4915.6}})
    mock_etf = create_autospec(cli.etf_list_snapshot, return_value=[{"itemname": "KODEX 삼성전자레버리지"}])
    mock_hkex = create_autospec(cli.hkex_quote, return_value={"amt_os": "1096500000"})
    mock_filings = create_autospec(cli.fetch_hkexnews_xlsx_filings, return_value=[{"FILE_LINK": "/a.xlsx"}])
    mock_get = create_autospec(cli.get, return_value=_make_response(text="ok"))
    mock_parse = create_autospec(cli.parse_hk_lni_xlsx, return_value=[{"date": "2026-12-09", "code": "7709", "units_os": 1}])
    mock_vk = create_autospec(cli.fetch_vkospi_rows, return_value={"2026-12-10": {"date": "2026-12-10", "close": 47.09}})

    monkeypatch.setattr(cli, "fetch_flows", mock_flows)
    monkeypatch.setattr(cli, "fetch_naver_deposit", mock_dep)
    monkeypatch.setattr(cli, "fetch_index_prices", mock_idx)
    monkeypatch.setattr(cli, "etf_list_snapshot", mock_etf)
    monkeypatch.setattr(cli, "hkex_quote", mock_hkex)
    monkeypatch.setattr(cli, "fetch_hkexnews_xlsx_filings", mock_filings)
    monkeypatch.setattr(cli, "get", mock_get)
    monkeypatch.setattr(cli, "parse_hk_lni_xlsx", mock_parse)
    monkeypatch.setattr(cli, "fetch_vkospi_rows", mock_vk)

    class _Args:
        json = True

    with pytest.raises(SystemExit) as exc:
        cli.cmd_self_test(_Args())
    assert exc.value.code == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert len(out["checks"]) == 7
    mock_flows.assert_called_once_with("kospi", "2026-11-27", max_pages=1)
    mock_dep.assert_called_once_with("2026-11-27", max_pages=1)
    mock_idx.assert_called_once_with("KOSPI", "2026-11-27")
    mock_filings.assert_called_once_with("20261201", row_range=50)
    mock_vk.assert_called_once_with("2026-12-01")
