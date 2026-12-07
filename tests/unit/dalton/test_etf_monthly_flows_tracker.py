"""Unit tests for etf_monthly_flows_tracker.py and manifest.yaml updates."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import re

import pytest

from src.dalton.data_jobs.manifest import MANIFEST_PATH, load_data_task_manifest

REPO_ROOT = Path(__file__).resolve().parents[3]
TRACKER_PATH = (
    REPO_ROOT / "scripts" / "dalton" / "data_assets" / "scripts" / "etf_monthly_flows_tracker.py"
)


def _load_tracker(tmp_path: Path):
    spec = importlib.util.spec_from_file_location("_test_etf_monthly_flows_tracker", TRACKER_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.ETF_FEATURES_CONFIG_PATH = str(tmp_path / "config" / "etf_characteristics.json")
    mod._ETF_FEATURES_CACHE = None
    return mod


def test_etf_feature_uses_trusted_cache_only_and_ignores_legacy_templates(tmp_path: Path) -> None:
    mod = _load_tracker(tmp_path)
    assert not hasattr(mod, "synthesize_feature_via_rule")
    assert not hasattr(mod, "dalton_llm_complete")
    assert not hasattr(mod, "query_llm_for_feature")
    assert not hasattr(mod, "save_etf_characteristic")

    # Missing cache file -> returns None and never creates/writes the cache file.
    assert mod.get_etf_feature("QLTY", "GMO U.S. Quality ETF") is None
    cache_path = Path(mod.ETF_FEATURES_CONFIG_PATH)
    assert not cache_path.exists()

    # Trusted entry returned; known legacy rule templates and "精选配置 " prefix ignored.
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    raw_cache = {
        "GOOD": "高股息红利低波筛选美股现金牛龙头",
        "QLTY": "投资美国主流可转换债券，兼顾权益上涨弹性与债券票息托底防护",
        "TLH": "量化或主动筛选高盈利能力、强自由现金流且估值具备安全边际的价值蓝筹",
        "EWG": "聚焦大盘与超大盘行业领军巨头，提供高流动性与高确定性的核心资产敞口",
        "THRO": "精选配置 iShares U.S. Thematic Rotation Active ETF，提供特定资产类别的流动性与风险收益敞口",
        "GENERIC": "提供特定资产类别的主动或被动指数化风险收益敞口",
    }
    cache_path.write_text(json.dumps(raw_cache, ensure_ascii=False), encoding="utf-8")
    mod._ETF_FEATURES_CACHE = None

    assert mod.get_etf_feature("good", "Good ETF") == "高股息红利低波筛选美股现金牛龙头"
    assert mod.get_etf_feature("QLTY", "GMO U.S. Quality ETF") is None
    assert mod.get_etf_feature("TLH", "iShares 10-20 Year Treasury Bond ETF") is None
    assert mod.get_etf_feature("EWG", "iShares MSCI Germany ETF") is None
    assert mod.get_etf_feature("THRO", "iShares U.S. Thematic Rotation Active ETF") is None
    assert mod.get_etf_feature("GENERIC", "Generic ETF") is None
    assert mod.get_etf_feature("MISSING", "Uncached ETF") is None

    # Cache file is never mutated on reads.
    assert json.loads(cache_path.read_text(encoding="utf-8")) == raw_cache


@pytest.mark.parametrize(
    ("ticker", "desc", "expected"),
    [
        ("TAFM", "T. Rowe Price Tax-Free Municipal ETF", "固收与债券配置"),
        ("MUB", "iShares National Muni Bond ETF", "固收与债券配置"),
        ("SHM", "SPDR Nuveen Bloomberg Short Term Municipal Bond ETF", "固收与债券配置"),
        ("SOXL", "Direxion Daily Semiconductor Bull 3X Shares", "杠杆/反向"),
        ("NVDL", "GraniteShares 2x Long NVDA Daily ETF", "杠杆/反向"),
        ("TZA", "Direxion Daily Small Cap Bear 3X Shares", "杠杆/反向"),
        ("SH", "ProShares Short Inverse S&P500 ETF", "杠杆/反向"),
        ("SSO", "ProShares Leveraged S&P 500 ETF", "杠杆/反向"),
        ("EWG", "iShares MSCI Germany ETF", "海外单一国别/区域市场"),
        ("EWD", "iShares MSCI Sweden ETF", "海外单一国别/区域市场"),
        ("EWJ", "iShares MSCI Japan ETF", "海外单一国别/区域市场"),
        ("EWU", "iShares MSCI UK ETF", "海外单一国别/区域市场"),
        ("INDA", "iShares MSCI India ETF", "海外单一国别/区域市场"),
        ("EWZ", "iShares MSCI Brazil ETF", "海外单一国别/区域市场"),
        ("VWO", "Vanguard FTSE Emerging Markets ETF", "海外单一国别/区域市场"),
        ("IDEQ", "Invesco International Developed Equity ETF", "海外单一国别/区域市场"),
        ("QLTY", "GMO U.S. Quality ETF", "因子策略"),
        ("MTUM", "iShares MSCI USA Momentum Factor ETF", "因子策略"),
        ("USMV", "iShares MSCI USA Min Vol Factor ETF", "因子策略"),
    ],
)
def test_infer_strategy_tag_new_rules(tmp_path: Path, ticker: str, desc: str, expected: str) -> None:
    mod = _load_tracker(tmp_path)
    assert mod.infer_strategy_tag(ticker, desc) == expected


def test_build_card_cache_hit_template_ignored_missing_omitted_price_return_and_source_note(
    tmp_path: Path,
) -> None:
    mod = _load_tracker(tmp_path)
    cache_path = Path(mod.ETF_FEATURES_CONFIG_PATH)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(
        json.dumps(
            {
                "IBIT": "贝莱德现货比特币信托，合规托管锚定比特币现货价格",
                "SOXL": "精选配置 Direxion Daily Semiconductor Bull 3X Shares，提供特定资产类别的流动性与风险收益敞口",
                "ETF1": "可信缓存特点：第十一名折叠面板展示用",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    mod._ETF_FEATURES_CACHE = None

    records = [
        {
            "ticker": "SOXL",
            "description": "Direxion Daily Semiconductor Bull 3X Shares",
            "aum": 3_000_000_000,
            "fund_flow": 900_000_000,
            "nav_return": None,
            "perf_return": -32.9,
            "close": 25.0,
            "shares_outstanding": 120_000_000,
            "category": "Trading",
            "asset_class": "equity",
            "exchange": "NYSE",
        },
        {
            "ticker": "IBIT",
            "description": "iShares Bitcoin Trust ETF",
            "aum": 4_000_000_000,
            "fund_flow": 600_000_000,
            "nav_return": 5.2,
            "perf_return": 5.8,
            "close": 50.0,
            "shares_outstanding": 80_000_000,
            "category": "Crypto",
            "asset_class": "crypto",
            "exchange": "NASDAQ",
        },
    ]
    # Add 10 more items so rank 11-12 appear in the collapsible panel (ETF0 uncached + price fallback, ETF1 cached).
    for i in range(10):
        records.append(
            {
                "ticker": f"ETF{i}",
                "description": f"Acme Quality Alpha ETF {i}",
                "aum": 2_000_000_000,
                "fund_flow": 100_000_000 + i * 10_000_000,
                "nav_return": None if i == 0 else 2.0,
                "perf_return": -4.5 if i == 0 else 2.5,
                "close": 40.0,
                "shares_outstanding": 50_000_000,
                "category": "Equity",
                "asset_class": "equity",
                "exchange": "NASDAQ",
            }
        )

    df = mod.calculate_top_etfs(records, min_beginning_aum=1_000_000_000, top_n=20)

    # Verify flow_pct formula is unchanged for price-fallback row SOXL (r = -0.329).
    soxl = df[df["ticker"] == "SOXL"].iloc[0]
    expected_r = -0.329
    expected_aum0 = (3_000_000_000 - 900_000_000 * (1.0 + expected_r / 2.0)) / (1.0 + expected_r)
    expected_flow_pct = (900_000_000 / expected_aum0) * 100.0
    assert soxl["flow_pct"] == pytest.approx(expected_flow_pct)
    assert bool(soxl["ret_is_price"]) is True

    ibit = df[df["ticker"] == "IBIT"].iloc[0]
    assert bool(ibit["ret_is_price"]) is False

    card = mod.build_card(df, window="1M", min_aum_b=1.0)
    elements = card["body"]["elements"]

    # Data source footer is truthful.
    footer = elements[-1]["content"]
    assert footer == "数据源：TradingView ETF 资金流（1 个月）与规模 · NAV 总回报（缺失时用价格涨跌，标「（价格）」） · Modified Dietz 推算期初规模"
    card_1y = mod.build_card(df, window="1Y", min_aum_b=1.0)
    assert "资金流（1 年）" in card_1y["body"]["elements"][-1]["content"]
    assert "SEC Form N-CEN" not in footer

    # Top-10 SOXL: legacy template ignored -> no "特点:" line, price return marked.
    soxl_el = next(el["content"] for el in elements if el.get("tag") == "markdown" and "SOXL" in el["content"])
    assert "特点:" not in soxl_el
    assert "精选配置 " not in soxl_el
    assert "1月回报（价格）: -32.9%" in soxl_el
    assert "分类: 杠杆/反向" in soxl_el

    # Top-10 IBIT: trusted cache hit -> shows "特点:", NAV return NOT marked as price.
    ibit_el = next(el["content"] for el in elements if el.get("tag") == "markdown" and "IBIT" in el["content"])
    assert "· 特点: 贝莱德现货比特币信托，合规托管锚定比特币现货价格" in ibit_el
    assert "1月回报: +5.2%" in ibit_el
    assert "（价格）" not in ibit_el

    # Rank 11+ collapsible panel: ETF0 uncached -> no "特点:" + price marked; ETF1 cached -> shows "特点:".
    panel = next(el for el in elements if el.get("tag") == "collapsible_panel")
    etf0_el = next(el["content"] for el in panel["elements"] if "ETF0" in el["content"])
    assert "1月回报（价格） -4.5%" in etf0_el
    assert "特点:" not in etf0_el

    etf1_el = next(el["content"] for el in panel["elements"] if "ETF1" in el["content"])
    assert "· 特点: 可信缓存特点：第十一名折叠面板展示用" in etf1_el


def test_manifest_titles_and_t76_has_no_backend_secrets_or_schedule_times() -> None:
    assert MANIFEST_PATH.is_file()
    manifest = load_data_task_manifest()

    # No task in manifest.yaml should still use its raw English job_key as title.
    for entry in manifest.tasks:
        assert entry.title.strip(), f"{entry.task_code} missing title"
        assert entry.title != entry.job_key, f"{entry.task_code} still has English key title"

    # Updated titles must not embed clock times, weekdays, or calendar dates.
    updated_codes = {
        "T21", "T22", "T26", "T32", "T40", "T44", "T52", "T54", "T20", "T76",
        "T42", "T58", "T9", "T73", "T36", "T16", "T83", "T35", "T2", "T41",
        "T23", "T43", "T24", "T38", "T34", "T60", "T61",
    }
    forbidden_schedule_re = re.compile(r"(?:\d{1,2}:\d{2}|每月\s*\d+\s*日)")
    by_code = manifest.by_task_code()
    for code in updated_codes:
        title = by_code[code].title
        assert len(title) <= 30, f"{code} title too long: {title}"
        assert not forbidden_schedule_re.search(title), f"{code} title contains schedule time/date: {title}"

    # T76 must not carry INTERNAL_SERVICE_TOKEN, backend env, or backend_network.
    t76 = by_code["T76"]
    assert t76.job_key == "us-etf-monthly-flows"
    assert t76.title == "美股 ETF 资金净流入月榜"
    assert t76.secret_names == []
    assert t76.env == {}
    assert not hasattr(t76, "backend_network")
