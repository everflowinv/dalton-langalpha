"""Unit tests for scripts/dalton/ops/prod/refresh_etf_features.py."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import stat
import sys
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec

import pytest

from src.dalton.access_tiers import get_primary_admin_user_id
from src.dalton.llm.complete import DaltonCompleteResult, dalton_complete

REPO_ROOT = Path(__file__).resolve().parents[3]
REFRESH_SCRIPT_PATH = (
    REPO_ROOT / "scripts" / "dalton" / "ops" / "prod" / "refresh_etf_features.py"
)


def _load_refresh_module() -> Any:
    spec = importlib.util.spec_from_file_location("_test_refresh_etf_features", REFRESH_SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _sample_records() -> list[dict[str, Any]]:
    return [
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
        {
            "ticker": "QLTY",
            "description": "GMO U.S. Quality ETF",
            "aum": 2_500_000_000,
            "fund_flow": 400_000_000,
            "nav_return": 3.1,
            "perf_return": 3.0,
            "close": 35.0,
            "shares_outstanding": 71_000_000,
            "category": "Equity",
            "asset_class": "equity",
            "exchange": "NYSE",
        },
        {
            "ticker": "TAFM",
            "description": "T. Rowe Price Tax-Free Municipal ETF",
            "aum": 2_000_000_000,
            "fund_flow": 250_000_000,
            "nav_return": 1.2,
            "perf_return": 1.1,
            "close": 50.0,
            "shares_outstanding": 40_000_000,
            "category": "Bond",
            "asset_class": "fixed_income",
            "exchange": "NASDAQ",
        },
    ]


def _make_tracker_stub(mod: Any, records: list[dict[str, Any]]) -> Any:
    real_tracker = mod.load_tracker_module()
    fetch_double = create_autospec(real_tracker.fetch_etf_data, return_value=records)
    return SimpleNamespace(
        fetch_etf_data=fetch_double,
        calculate_top_etfs=real_tracker.calculate_top_etfs,
        infer_strategy_tag=real_tracker.infer_strategy_tag,
    )


def test_clean_etf_feature_text_rejects_suspicious_tokens_newlines_and_overlong() -> None:
    mod = _load_refresh_module()

    # Strips outer whitespace, quotes, prefixes, trailing period; preserves numeric +/- signs.
    assert (
        mod.clean_etf_feature_text('  · 特点: "SOXL: +3倍做多与-1倍对冲半导体。"  ', ticker="SOXL")
        == "+3倍做多与-1倍对冲半导体"
    )
    assert (
        mod.clean_etf_feature_text("特点：-2倍反向追踪纳斯达克100日内表现", ticker="SQQQ")
        == "-2倍反向追踪纳斯达克100日内表现"
    )

    # Discard-on-doubt: any forbidden char/token/newline returns None (no partial replacement).
    rejected_samples = [
        "特点：参考 h**tt**ps://evil.example/a 三倍做多半导体",
        "参考 ht_tp_s://bad.org/x 三倍做多半导体",
        "三倍做多半导体 https://example.com 杠杆工具",
        "三倍做多半导体 WWW.example.com 杠杆工具",
        "三倍做多[费城半导体](evil)日内杠杆",
        "三倍做多`半导体`日内杠杆工具",
        "三倍做多**半导体**日内杠杆工具",
        "三倍做多_半导体_日内杠杆工具",
        "# 三倍做多半导体日内杠杆工具",
        "三倍做多半导体 | 日内杠杆工具",
        "<at id=all></at> 三倍做多半导体",
        "三倍做多半导体<font>杠杆</font>",
        "第一行说明\n第二行补充",
        "第一行说明\r第二行补充",
        # > 35 chars is discarded rather than truncated.
        "主动精选美股高自由现金流与高净资产收益率龙头企业并叠加低波防御因子的长期复合增长策略",
        "特点：",
        "   ",
    ]
    for sample in rejected_samples:
        assert mod.clean_etf_feature_text(sample, ticker="SOXL") is None, f"should reject: {sample!r}"


@pytest.mark.asyncio
async def test_refresh_refuses_to_overwrite_corrupted_or_non_object_cache(
    tmp_path: Path,
) -> None:
    mod = _load_refresh_module()
    cache_file = tmp_path / "config" / "etf_characteristics.json"
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    tracker_stub = _make_tracker_stub(mod, _sample_records())
    complete_double = create_autospec(dalton_complete)
    admin_double = create_autospec(get_primary_admin_user_id, return_value="admin-1")

    for damaged in ("{broken json", '["not", "an", "object"]', ""):
        cache_file.write_text(damaged, encoding="utf-8")
        summary = await mod.refresh_etf_features(
            cache_path=cache_file,
            limit=50,
            tracker_mod=tracker_stub,
            complete_fn=complete_double,
            admin_user_id_fn=admin_double,
        )
        assert summary.cache_unreadable is True
        assert summary.added == 0
        assert cache_file.read_text(encoding="utf-8") == damaged
        assert complete_double.call_count == 0
        assert admin_double.call_count == 0


@pytest.mark.asyncio
async def test_refresh_preserves_raw_cache_keys_and_never_overwrites_existing_values(
    tmp_path: Path,
) -> None:
    mod = _load_refresh_module()
    cache_file = tmp_path / "config" / "etf_characteristics.json"
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    initial_cache = {
        "IBIT": "贝莱德现货比特币信托，合规托管锚定比特币现货价格",
        "custom_lower": "保留小写键且不被规范化",
        "_meta": {"source": "manual", "version": 2},
        "SOXL": "   ",  # blank value -> eligible to fill
        "TAFM": "",  # empty value -> eligible to fill
    }
    cache_file.write_text(json.dumps(initial_cache, ensure_ascii=False), encoding="utf-8")

    tracker_stub = _make_tracker_stub(mod, _sample_records())
    seen_calls: list[dict[str, Any]] = []

    async def _fake_complete(*args: Any, **kwargs: Any) -> DaltonCompleteResult:
        del args
        seen_calls.append(kwargs)
        prompt = str(kwargs.get("user_prompt") or "")
        if "标的代码: SOXL" in prompt:
            return DaltonCompleteResult(
                ok=True,
                status="done",
                text="特点：+3倍做多费城半导体指数的日内杠杆工具。",
                model=str(kwargs.get("model") or ""),
            )
        if "标的代码: QLTY" in prompt:
            return DaltonCompleteResult(
                ok=True,
                status="done",
                text="主动精选美股高盈利质量蓝筹的权益组合",
                model=str(kwargs.get("model") or ""),
            )
        # Rejected by discard-on-doubt cleaner (contains markdown emphasis).
        return DaltonCompleteResult(
            ok=True,
            status="done",
            text="配置**免税**美国市政债券",
            model=str(kwargs.get("model") or ""),
        )

    complete_double = create_autospec(dalton_complete, side_effect=_fake_complete)
    admin_double = create_autospec(get_primary_admin_user_id, return_value="admin-1")

    summary = await mod.refresh_etf_features(
        cache_path=cache_file,
        limit=50,
        tracker_mod=tracker_stub,
        complete_fn=complete_double,
        admin_user_id_fn=admin_double,
    )

    # IBIT skipped; SOXL (blank) + QLTY (missing) added; TAFM discarded -> failed=1.
    assert summary.added == 2
    assert summary.skipped == 1
    assert summary.failed == 1
    assert complete_double.call_count == 3
    assert all("IBIT" not in str(c["user_prompt"]) for c in seen_calls)
    assert all(c["model"] == mod.PREFERRED_LLM_MODEL for c in seen_calls)
    assert all(c["user_id"] == "admin-1" for c in seen_calls)
    assert all(c["slot"] == "background" for c in seen_calls)

    # Raw keys/types preserved verbatim; new values written with mode 0o644.
    saved = json.loads(cache_file.read_text(encoding="utf-8"))
    assert saved["IBIT"] == "贝莱德现货比特币信托，合规托管锚定比特币现货价格"
    assert saved["custom_lower"] == "保留小写键且不被规范化"
    assert saved["_meta"] == {"source": "manual", "version": 2}
    assert saved["SOXL"] == "+3倍做多费城半导体指数的日内杠杆工具"
    assert saved["QLTY"] == "主动精选美股高盈利质量蓝筹的权益组合"
    assert saved["TAFM"] == ""
    assert stat.S_IMODE(cache_file.stat().st_mode) == 0o644
    assert [p.name for p in cache_file.parent.iterdir()] == ["etf_characteristics.json"]

    # Direct merge must never overwrite an existing non-empty value even if passed in new_features.
    written = mod.write_characteristics_cache_atomic(
        cache_file,
        {"IBIT": "试图覆盖已有值", "custom_lower": "试图覆盖小写键"},
    )
    assert written == 0
    after = json.loads(cache_file.read_text(encoding="utf-8"))
    assert after["IBIT"] == "贝莱德现货比特币信托，合规托管锚定比特币现货价格"
    assert after["custom_lower"] == "保留小写键且不被规范化"


@pytest.mark.asyncio
async def test_refresh_dry_run_limit_and_cli_exit_codes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    mod = _load_refresh_module()
    cache_file = tmp_path / "config" / "etf_characteristics.json"
    tracker_stub = _make_tracker_stub(mod, _sample_records())
    complete_double = create_autospec(dalton_complete)
    admin_double = create_autospec(get_primary_admin_user_id, return_value="admin-1")

    summary = await mod.refresh_etf_features(
        cache_path=cache_file,
        limit=2,
        dry_run=True,
        tracker_mod=tracker_stub,
        complete_fn=complete_double,
        admin_user_id_fn=admin_double,
    )

    assert summary.added == 0
    assert summary.skipped == 0
    assert summary.failed == 0
    assert len(summary.candidates) == 2
    assert complete_double.call_count == 0
    assert admin_double.call_count == 0
    assert not cache_file.exists()

    # CLI --dry-run exits 0 without opening DB or writing.
    monkeypatch.setattr(
        mod,
        "load_tracker_module",
        create_autospec(mod.load_tracker_module, return_value=tracker_stub),
    )
    args_dry = mod.build_parser().parse_args(
        ["--dry-run", "--limit", "2", "--cache-path", str(cache_file)]
    )
    assert await mod._run_cli(args_dry) == 0
    out_dry = capsys.readouterr().out
    assert "SOXL" in out_dry
    assert "新增 0 条 / 跳过 0 条 / 失败 0 条" in out_dry
    assert not cache_file.exists()

    # Exit code rules: failed > 0 and added == 0 -> non-zero; partial success -> 0; all skipped -> 0.
    class _DummyPool:
        async def open(self) -> None:
            return None

        async def close(self) -> None:
            return None

    import src.server.database.pool as pool_mod

    monkeypatch.setattr(
        pool_mod,
        "get_or_create_pool",
        create_autospec(pool_mod.get_or_create_pool, return_value=_DummyPool()),
    )

    orig_refresh = mod.refresh_etf_features
    args_live = mod.build_parser().parse_args(["--limit", "2", "--cache-path", str(cache_file)])

    # 1) failed > 0 and added == 0 -> exit code 1.
    monkeypatch.setattr(
        mod,
        "refresh_etf_features",
        create_autospec(orig_refresh, return_value=mod.RefreshSummary(added=0, skipped=1, failed=2)),
    )
    assert await mod._run_cli(args_live) == 1
    assert "新增 0 条 / 跳过 1 条 / 失败 2 条" in capsys.readouterr().out

    # 2) failed > 0 and added > 0 -> exit code 0.
    monkeypatch.setattr(
        mod,
        "refresh_etf_features",
        create_autospec(orig_refresh, return_value=mod.RefreshSummary(added=1, skipped=1, failed=1)),
    )
    assert await mod._run_cli(args_live) == 0
    assert "新增 1 条 / 跳过 1 条 / 失败 1 条" in capsys.readouterr().out

    # 3) failed == 0 and added == 0 -> exit code 0.
    monkeypatch.setattr(
        mod,
        "refresh_etf_features",
        create_autospec(orig_refresh, return_value=mod.RefreshSummary(added=0, skipped=2, failed=0)),
    )
    assert await mod._run_cli(args_live) == 0
    assert "新增 0 条 / 跳过 2 条 / 失败 0 条" in capsys.readouterr().out
