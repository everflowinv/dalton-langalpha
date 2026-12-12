"""Unit tests for `dalton-ai-chain-daily` CLI, references, registry, and Core release exclusion."""

from __future__ import annotations

from contextlib import redirect_stdout
import importlib.util
import io
import json
from pathlib import Path
import re
import shutil
import sys
import tarfile

import pytest
import yaml

from harness.agent.middleware.skills import dalton_registry
from src.dalton.capabilities import CapabilityId
from src.dalton.database.automation_reports import REPORT_PROFILES
from src.dalton.report_skills import (
    clear_report_skills_cache,
    report_profile_catalog,
    report_skills,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
SKILL_NAME = "dalton-ai-chain-daily"
PROFILE = "ai-chain-daily"
SKILL_ROOT = REPO_ROOT / "plugins" / "dalton" / "skills" / SKILL_NAME
CLI_PATH = SKILL_ROOT / "scripts" / "ai_chain_cli.py"
UNIVERSE_PATH = SKILL_ROOT / "references" / "universe.json"
CRON_SPEC_PATH = SKILL_ROOT / "references" / "cron-spec.yaml"
SEVERITY_PATH = SKILL_ROOT / "references" / "severity.md"
EXCLUSIONS_PATH = REPO_ROOT / "scripts" / "standalone" / "release_exclusions.py"
VERIFIER_PATH = REPO_ROOT / "scripts" / "standalone" / "verify_release_tarball.py"

_FORBIDDEN_RECIPIENT_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_])(?:oc|ou)_[0-9a-f]{10,}|discord:(?:channel|user):[0-9]{15,})",
    re.IGNORECASE,
)


def _load_module(name: str, path: Path):
    cached = sys.modules.get(name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _run_cli(argv: list[str]) -> tuple[int, dict]:
    cli = _load_module("dalton_ai_chain_cli_under_test", CLI_PATH)
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = cli.main(argv)
    return code, json.loads(buf.getvalue())


@pytest.fixture(autouse=True)
def _reset_report_skills_cache():
    clear_report_skills_cache()
    yield
    clear_report_skills_cache()


# ---------------------------------------------------------------------------
# 1. plan: scheduled ET 08:50 window, single source of truth & Serper/X params
# ---------------------------------------------------------------------------


def test_plan_scheduled_et_0850_window_and_flag_positions(tmp_path: Path) -> None:
    # 2026-12-07 is a Monday: Fri 08:50 ET -> Mon 08:50 ET.
    code, res = _run_cli(["--workspace-dir", str(tmp_path), "--json", "plan", "--date", "2026-12-07"])
    assert code == 0 and res["ok"] is True
    assert res["report_profile"] == PROFILE
    assert res["report_run_id"] == "ai-chain-daily-2026-12-07"
    win = res["window"]
    assert win["tz"] == "America/New_York"
    assert win["lookback_days"] == 3
    assert win["start_iso"] == "2026-12-04T08:50:00-05:00"
    assert win["end_iso"] == "2026-12-07T08:50:00-05:00"
    assert win["start_time_utc"] == "2026-12-04T13:50:00Z"
    assert win["end_time_utc"] == "2026-12-07T13:50:00Z"

    # Flags after subcommand + default date still anchored to 08:50 ET (never wall-clock time).
    code2, res2 = _run_cli(["plan", "--workspace-dir", str(tmp_path), "--json"])
    assert code2 == 0 and res2["ok"] is True
    assert "T08:50:00-" in res2["window"]["end_iso"]
    assert "T08:50:00-" in res2["window"]["start_iso"]


def test_plan_derives_queries_from_universe_and_uses_serper_and_x_bounds(tmp_path: Path) -> None:
    code, res = _run_cli(["plan", "--workspace-dir", str(tmp_path), "--json", "--date", "2026-12-10"])
    assert code == 0 and res["ok"] is True
    q = res["queries"]
    assert set(q) == {"sec", "research_all", "x", "web_news", "price"}

    # All 6 hyperscalers (incl. META, MSFT, GOOGL, AMZN, ORCL, AAPL) appear in sec, price & X queries.
    for ticker in ("META", "MSFT", "GOOGL", "AMZN", "ORCL", "AAPL"):
        assert ticker in q["sec"]["tickers"]
        assert ticker in q["price"]["tickers"]
        assert ticker in q["x"]["queries"][2]

    # X primary carries only search parameters (no hardcoded connector tool or duplicate UTC bounds).
    assert q["x"]["primary"] == {
        "since": "2026-12-09",
        "until": "2026-12-11",
        "count": 50,
    }
    assert "fallback" not in q["x"]
    assert q["x"]["supplement"] == {"tool": "x_search", "from_date": "2026-12-09", "to_date": "2026-12-10"}

    # WebSearch uses Serper search_type="news" and omits ignored `topic`.
    assert q["web_news"]["search_type"] == "news"
    assert "topic" not in q["web_news"]

    # Price fetches >= 90 trading days (6mo) and uses yf_market earnings calendar.
    assert q["price"]["history_period"] == "6mo"
    assert q["price"]["anomaly_gate"]["lookback_trading_days"] == 90
    assert q["price"]["anomaly_gate"]["cooldown_trading_days"] == 5
    assert q["price"]["earnings_calendar"] == {
        "tool": "yf_market.get_earnings_calendar",
        "start": "2026-12-10",
        "end": "2026-12-17",
    }
    assert res["universe_summary"]["total_companies"] == 407


# ---------------------------------------------------------------------------
# 2. ingest: pre-write validation, dedupe, window filter, 5-trading-day cooldown
# ---------------------------------------------------------------------------


def test_ingest_rejects_bad_urls_links_and_price_dates_before_writing_ledger(tmp_path: Path) -> None:
    inp = tmp_path / "bad.json"
    inp.write_text(
        json.dumps(
            {
                "report_date": "2026-12-10",
                "events": [
                    {
                        "source": "sec",
                        "source_id": "0001-bad-url",
                        "severity": "high",
                        "company_id": "NVDA-US",
                        "title": "占位链接测试",
                        "quantified_delta": "+10%",
                        "url": "https://example.com/fake",
                    },
                    {
                        "source": "web_news",
                        "source_id": "bad-md-link",
                        "severity": "low",
                        "company_id": "TSM-US",
                        "title": "摘要含坏链",
                        "summary": "见 [详情](javascript:alert(1)) 以及 oc_0123456789abcdef012345",
                    },
                    {
                        "source": "price",
                        "source_id": "NVDA-US:2026-12-10",
                        "kind": "price_move",
                        "company_id": "NVDA-US",
                        "title": "缺真实交易日",
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    code, res = _run_cli(
        ["ingest", "--workspace-dir", str(tmp_path), "--json", "--date", "2026-12-10", "--input", "bad.json"]
    )
    assert code == 1 and res["ok"] is False and res["code"] == "validation_failed"
    joined = "\n".join(res["errors"])
    assert "placeholder host" in joined
    assert "non-http(s)" in joined
    assert "feishu_chat_id" in joined
    assert "trading_date" in joined
    # Ledger and health were NOT touched, so fixing bad.json and re-running works cleanly.
    assert not (tmp_path / "state" / "ai-chain" / "events.jsonl").exists()
    assert not (tmp_path / "state" / "ai-chain" / "source_health.json").exists()


def test_ingest_rejects_company_name_placeholder_link_and_succeeds_after_fix(tmp_path: Path) -> None:
    inp = tmp_path / "company_link.json"
    event = {
        "source": "web_news",
        "source_id": "reuters-co-1",
        "severity": "medium",
        "company_id": "CUSTOM-US",
        "company_name": "Acme AI [官网](https://example.com/bad)",
        "title": "扩产公告",
        "quantified_delta": "产能上调 20%",
        "url": "https://www.reuters.com/technology/acme-ai-expansion/",
    }
    inp.write_text(json.dumps({"report_date": "2026-12-10", "events": [event]}, ensure_ascii=False), encoding="utf-8")

    code_bad, res_bad = _run_cli(
        ["ingest", "--workspace-dir", str(tmp_path), "--json", "--date", "2026-12-10", "--input", "company_link.json"]
    )
    assert code_bad == 1 and res_bad["ok"] is False and res_bad["code"] == "validation_failed"
    assert any("company_name" in e and "placeholder host" in e for e in res_bad["errors"])
    assert not (tmp_path / "state" / "ai-chain" / "events.jsonl").exists()

    event["company_name"] = "Acme AI"
    inp.write_text(json.dumps({"report_date": "2026-12-10", "events": [event]}, ensure_ascii=False), encoding="utf-8")
    code_ok, res_ok = _run_cli(
        ["ingest", "--workspace-dir", str(tmp_path), "--json", "--date", "2026-12-10", "--input", "company_link.json"]
    )
    assert code_ok == 0 and res_ok["ok"] is True and res_ok["ingested"] == 1
    assert len((tmp_path / "state" / "ai-chain" / "events.jsonl").read_text(encoding="utf-8").splitlines()) == 1


def test_ingest_rejects_placeholder_link_in_source_gap_reason(tmp_path: Path) -> None:
    inp = tmp_path / "gap_link.json"
    status = {"x": {"status": "partial", "scanned": 3, "failed_subsources": [{"name": "x-timeline", "reason": "限流 [详情](https://example.com/bad)"}]}}
    inp.write_text(json.dumps({"report_date": "2026-12-10", "events": [], "source_status": status}, ensure_ascii=False), encoding="utf-8")
    code, res = _run_cli(["ingest", "--workspace-dir", str(tmp_path), "--json", "--date", "2026-12-10", "--input", "gap_link.json"])
    assert code == 1 and res["code"] == "validation_failed"
    assert any(e.startswith("source_status.x.failed_subsources[0].reason") for e in res["errors"])
    assert not (tmp_path / "state" / "ai-chain").exists() or not any((tmp_path / "state" / "ai-chain").iterdir())


def test_ingest_non_cn_hk_us_price_cooldown_counts_weekdays(tmp_path: Path) -> None:
    # 2026-11-24 (Tue) -> 2026-12-01 (Tue) spans US Thanksgiving (Thu 2026-11-26) but is 5 weekdays.
    # 2330-TT is non-CN/HK/US, so cooldown counts weekdays (Mon-Fri) and must NOT skip 2026-12-01.
    for day, fname in (("2026-11-24", "tw1.json"), ("2026-12-01", "tw2.json")):
        p = tmp_path / fname
        p.write_text(
            json.dumps(
                {
                    "report_date": day,
                    "events": [
                        {
                            "source": "price",
                            "source_id": f"2330-TT:{day}",
                            "kind": "price_move",
                            "company_id": "2330-TT",
                            "trading_date": day,
                            "title": "单日异动 +5.1%",
                            "quantified_delta": "+5.1%",
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    code1, res1 = _run_cli(["ingest", "--workspace-dir", str(tmp_path), "--json", "--date", "2026-11-24", "--input", "tw1.json"])
    assert code1 == 0 and res1["ingested"] == 1
    code2, res2 = _run_cli(["ingest", "--workspace-dir", str(tmp_path), "--json", "--date", "2026-12-01", "--input", "tw2.json"])
    assert code2 == 0 and res2["ingested"] == 1 and res2["cooldown_skipped"] == 0


def test_ingest_dedupe_severity_window_filter_and_trading_day_cooldown(tmp_path: Path) -> None:
    # Day 1 (Thu 2026-12-03): ingest a price_move for SNDK-US on trading_date 2026-12-03.
    day1 = tmp_path / "d1.json"
    day1.write_text(
        json.dumps(
            {
                "report_date": "2026-12-04",
                "events": [
                    {
                        "source": "price",
                        "source_id": "SNDK-US:2026-12-03",
                        "kind": "price_move",
                        "severity": "high",
                        "company_id": "SNDK-US",
                        "trading_date": "2026-12-03",
                        "title": "单日上涨 12.3%",
                        "quantified_delta": "+12.3%（z=+3.4）",
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    code1, res1 = _run_cli(
        ["ingest", "--workspace-dir", str(tmp_path), "--json", "--date", "2026-12-04", "--input", "d1.json"]
    )
    assert code1 == 0 and res1["ingested"] == 1 and res1["forced_low_price"] == 1

    # Day 2 (Wed 2026-12-09, only 4 US trading days after 2026-12-03: Dec 4, 7, 8, 9) -> cooldown skips!
    # Also test: same-batch duplicate, out-of-window published_at, unquantified downgrade, and 5th trading day (Dec 10) allowed.
    day2 = tmp_path / "d2.json"
    day2.write_text(
        json.dumps(
            {
                "report_date": "2026-12-10",
                "events": [
                    {
                        "source": "price",
                        "source_id": "SNDK-US:2026-12-09",
                        "kind": "price_move",
                        "company_id": "SNDK-US",
                        "trading_date": "2026-12-09",
                        "title": "4 个交易日内再次异动（应被冷却跳过）",
                    },
                    {
                        "source": "price",
                        "source_id": "SNDK-US:2026-12-10",
                        "kind": "price_move",
                        "company_id": "SNDK-US",
                        "trading_date": "2026-12-10",
                        "title": "满 5 个交易日异动（允许入账）",
                        "quantified_delta": "+10.5%",
                    },
                    {
                        "source": "sec",
                        "source_id": "0001045810-26-000101",
                        "severity": "high",
                        "company_id": "NVDA-US",
                        "title": "季度指引上调",
                        "quantified_delta": "指引上调 8% 至 USD 48.0B",
                        "published_at": "2026-12-10T11:00:00Z",
                        "url": "https://www.sec.gov/Archives/edgar/data/1045810/000104581026000101/index.htm",
                    },
                    {
                        "source": "SEC",
                        "source_id": "0001045810-26-000101",
                        "severity": "high",
                        "company_id": "NVDA-US",
                        "title": "重复项",
                        "quantified_delta": "重复",
                    },
                    {
                        "source": "x",
                        "source_id": "1999999999999999999",
                        "severity": "low",
                        "company_id": "NVDA-US",
                        "title": "窗口外的旧帖",
                        "published_at": "2026-12-08T10:00:00Z",
                    },
                    {
                        "source": "web_news",
                        "source_id": "reuters-unquant",
                        "severity": "medium",
                        "company_id": "TSM-US",
                        "title": "无量化数字的新闻",
                        "url": "https://www.reuters.com/technology/tsmc-update/",
                    },
                ],
                "upcoming_earnings": [
                    {"company_id": "AVGO-US", "earnings_date": "2026-12-11", "session": "AMC"}
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    code2, res2 = _run_cli(
        ["ingest", "--workspace-dir", str(tmp_path), "--json", "--date", "2026-12-10", "--input", "d2.json"]
    )
    assert code2 == 0 and res2["ok"] is True
    assert res2["ingested"] == 3
    assert res2["cooldown_skipped"] == 1
    assert res2["duplicates_skipped"] == 1
    assert res2["out_of_window_skipped"] == 1
    assert res2["downgraded_unquantified"] == 1
    assert res2["upcoming_earnings_saved"] == 1
    assert res2["by_severity"] == {"high": 1, "medium": 0, "low": 2}


def test_ingest_partial_scanned_and_missed_trading_day_streak(tmp_path: Path) -> None:
    # 1. Mon/Wed/Thu with Tue missed -> NOT consecutive 3 ran trading days (streak = 2).
    # 2. Fri/Mon/Tue (Dec 4, 7, 8) -> consecutive 3 ran US trading days -> flagged stale.
    # 3. `partial` with scanned > 0 -> NOT stale, even across 3 days.
    for day in ("2026-12-04", "2026-12-07", "2026-12-08"):
        inp = tmp_path / f"h-{day}.json"
        inp.write_text(
            json.dumps(
                {
                    "report_date": day,
                    "source_status": {
                        "sec": {"ok": True, "status": "ok", "scanned": 0},
                        "research_all": {
                            "ok": True,
                            "status": "partial",
                            "scanned": 12,
                            "failed_subsources": [{"source": "alphaengine", "reason": "超时"}],
                        },
                        "x": {"ok": False, "status": "disabled", "scanned": 0, "reason": "社区数据源未开启"},
                    },
                    "events": [],
                }
            ),
            encoding="utf-8",
        )
        code, res = _run_cli(["ingest", "--workspace-dir", str(tmp_path), "--json", "--date", day, "--input", inp.name])
        assert code == 0
        if day == "2026-12-08":
            assert [s["source"] for s in res["stale_sources"]] == ["sec"]

    # Skip Wed Dec 9, run Thu Dec 10 with web_news=0 after Mon Dec 7 & Tue Dec 8? Test fresh workspace for missed day.
    ws2 = tmp_path / "ws2"
    ws2.mkdir()
    for day in ("2026-12-07", "2026-12-09", "2026-12-10"):  # Tue Dec 8 missed!
        inp = ws2 / f"m-{day}.json"
        inp.write_text(
            json.dumps({"report_date": day, "source_status": {"sec": {"ok": True, "status": "ok", "scanned": 0}}, "events": []}),
            encoding="utf-8",
        )
        code, res = _run_cli(["ingest", "--workspace-dir", str(ws2), "--json", "--date", day, "--input", inp.name])
        assert code == 0 and res["stale_sources"] == []


# ---------------------------------------------------------------------------
# 3. render & check: channel-agnostic Markdown, upcoming_earnings, quiet vs non-quiet
# ---------------------------------------------------------------------------


def test_render_and_check_material_day_with_partial_gaps_and_earnings(tmp_path: Path) -> None:
    inp = tmp_path / "in.json"
    inp.write_text(
        json.dumps(
            {
                "report_date": "2026-12-10",
                "source_status": {
                    "sec": {"ok": True, "status": "ok", "scanned": 10},
                    "research_all": {
                        "ok": True,
                        "status": "partial",
                        "scanned": 14,
                        "failed_subsources": [{"source": "alphaengine", "reason": "请求超时"}],
                    },
                    "x": {"ok": True, "status": "ok", "scanned": 20},
                    "web_news": {"ok": True, "status": "ok", "scanned": 18},
                    "price": {"ok": True, "status": "ok", "scanned": 130},
                },
                "events": [
                    {
                        "source": "sec",
                        "source_id": "0001045810-26-000201",
                        "severity": "high",
                        "company_id": "NVDA-US",
                        "title": "Blackwell Ultra 产能指引更新",
                        "quantified_delta": "2026Q4 机架出货预期上调 15%",
                        "summary": "即使在行业（平静日）背景下，8-K 仍披露机架产能上修。",
                        "url": "https://www.sec.gov/Archives/edgar/data/1045810/000104581026000201/index.htm",
                    },
                    {
                        "source": "price",
                        "source_id": "MU-US:2026-12-09",
                        "kind": "price_move",
                        "company_id": "MU-US",
                        "trading_date": "2026-12-09",
                        "title": "单日上涨 6.2%",
                        "quantified_delta": "+6.2%（z=+3.1）",
                    },
                ],
                "upcoming_earnings": [
                    {"company_id": "AVGO-US", "earnings_date": "2026-12-11", "session": "AMC"}
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    assert _run_cli(["ingest", "--workspace-dir", str(tmp_path), "--json", "--date", "2026-12-10", "--input", "in.json"])[0] == 0

    code_r, res_r = _run_cli(["render", "--workspace-dir", str(tmp_path), "--json", "--date", "2026-12-10"])
    assert code_r == 0 and res_r["ok"] is True
    assert res_r["is_quiet"] is False and res_r["material"] == "yes"
    assert res_r["highlights_path"] == "reports/ai-chain/2026-12-10-highlights.md"
    assert res_r["upcoming_earnings_count"] == 1
    assert any(g["source"] == "alphaengine" for g in res_r["data_gaps"])
    assert not (tmp_path / "reports" / "ai-chain" / "2026-12-10-cards.json").exists()

    md_text = (tmp_path / res_r["report_path"]).read_text(encoding="utf-8")
    assert "## 即将公布财报" in md_text and "2026-12-11：博通（AVGO）（AMC）" in md_text
    assert "🟡 **alphaengine**：请求超时" in md_text
    assert "扫描 14 条" in md_text
    assert "X 动态（x-timeline / x_search）" in md_text
    assert "x_api" not in md_text

    # Literal "（平静日）" in summary must NOT fool check into treating this as a quiet day.
    code_c, res_c = _run_cli(["check", "--workspace-dir", str(tmp_path), "--json", "--date", "2026-12-10"])
    assert code_c == 0 and res_c["ok"] is True and res_c["is_quiet"] is False and res_c["errors"] == []


def test_render_quiet_day_with_earnings_and_preserves_bad_url_for_check(tmp_path: Path) -> None:
    inp = tmp_path / "q.json"
    inp.write_text(
        json.dumps(
            {
                "report_date": "2026-12-11",
                "events": [],
                "upcoming_earnings": [{"company_id": "ORCL-US", "earnings_date": "2026-12-14"}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    assert _run_cli(["ingest", "--workspace-dir", str(tmp_path), "--json", "--date", "2026-12-11", "--input", "q.json"])[0] == 0
    code_r, res_r = _run_cli(["render", "--workspace-dir", str(tmp_path), "--json", "--date", "2026-12-11"])
    assert code_r == 0 and res_r["is_quiet"] is True and res_r["material"] == "no" and res_r["highlights_path"] is None
    code_c, res_c = _run_cli(["check", "--workspace-dir", str(tmp_path), "--json", "--date", "2026-12-11"])
    assert code_c == 0 and res_c["ok"] is True and res_c["is_quiet"] is True

    # If a placeholder URL exists in the ledger directly, render must NOT drop it silently; check catches it.
    ledger = tmp_path / "state" / "ai-chain" / "events.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text(
        json.dumps(
            {
                "id": "abc", "dedupe_key": "web_news::1", "report_date": "2026-12-11", "event_date": "2026-12-11",
                "source": "web_news", "source_id": "1", "kind": "web_news", "severity": "medium",
                "company_id": "NVDA-US", "ticker": "NVDA", "title": "测试", "quantified_delta": "+5%",
                "url": "https://example.com/placeholder",
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    assert _run_cli(["render", "--workspace-dir", str(tmp_path), "--json", "--date", "2026-12-11"])[0] == 0
    code_bad, res_bad = _run_cli(["check", "--workspace-dir", str(tmp_path), "--json", "--date", "2026-12-11"])
    assert code_bad == 1 and res_bad["ok"] is False
    assert any("placeholder host" in e for e in res_bad["errors"])


# ---------------------------------------------------------------------------
# 4. Path security: relative escape AND symlink escape for state files/dirs
# ---------------------------------------------------------------------------


def test_cli_blocks_relative_and_symlink_escapes_for_ledger_and_health(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    outside = tmp_path / "outside"
    ws.mkdir()
    outside.mkdir()

    code, res = _run_cli(["ingest", "--workspace-dir", str(ws), "--json", "--date", "2026-12-10", "--input", "../outside.json"])
    assert code == 1 and res["code"] == "path_escape"

    # Symlinked state/ai-chain directory pointing outside workspace.
    (ws / "state").mkdir()
    (ws / "state" / "ai-chain").symlink_to(outside)
    inp = ws / "ok.json"
    inp.write_text(json.dumps({"report_date": "2026-12-10", "events": []}), encoding="utf-8")

    code_ing, res_ing = _run_cli(["ingest", "--workspace-dir", str(ws), "--json", "--date", "2026-12-10", "--input", "ok.json"])
    assert code_ing == 1 and res_ing["code"] == "path_escape"
    code_ren, res_ren = _run_cli(["render", "--workspace-dir", str(ws), "--json", "--date", "2026-12-10"])
    assert code_ren == 1 and res_ren["code"] == "path_escape"

    # Real directory with symlinked leaf file `source_health.json` pointing outside workspace.
    (ws / "state" / "ai-chain").unlink()
    (ws / "state" / "ai-chain").mkdir()
    outside_health = outside / "health.json"
    outside_health.write_text("{}\n", encoding="utf-8")
    (ws / "state" / "ai-chain" / "source_health.json").symlink_to(outside_health)

    code_h, res_h = _run_cli(["ingest", "--workspace-dir", str(ws), "--json", "--date", "2026-12-10", "--input", "ok.json"])
    assert code_h == 1 and res_h["code"] == "path_escape"


# ---------------------------------------------------------------------------
# 5. Skill metadata, single source of truth, registry, Core exclusion & report_skills
# ---------------------------------------------------------------------------


def test_skill_files_universe_cron_spec_and_no_recipients() -> None:
    for p in (SKILL_ROOT / "SKILL.md", UNIVERSE_PATH, SEVERITY_PATH, CRON_SPEC_PATH, CLI_PATH):
        assert p.is_file()

    universe = json.loads(UNIVERSE_PATH.read_text(encoding="utf-8"))
    all_companies = [c for sec in universe["sectors"] for c in sec["companies"]]
    company_ids = [c["company_id"] for c in all_companies]
    assert len(all_companies) == universe["total_companies"] == 407
    assert len(set(company_ids)) == 407  # zero duplicates
    assert all(isinstance(ref, str) and ref in set(company_ids) for ref in universe["hyperscaler_capex_watch"])

    cron = yaml.safe_load(CRON_SPEC_PATH.read_text(encoding="utf-8"))
    auto = cron["automations"][0]
    assert auto["schedule"] == "50 8 * * 1-5"
    assert auto["tz"] == "America/New_York"
    assert auto["model_tier"] == "standard"
    assert "report_profile" not in auto
    assert "report_run_id" not in auto
    assert any("report_profiles" in note and "report_run_id" in note for note in cron["notes"])

    skill_text = (SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8")
    assert "x_api" not in skill_text
    assert "X_BEARER_TOKEN" not in skill_text
    assert 'operation="search"' in skill_text
    assert 'operation="tweet"' in skill_text
    assert "count=COUNT" in skill_text
    assert "count=50" not in skill_text
    assert "has_more" in skill_text and "truncated" in skill_text and "oldest_returned_at" in skill_text
    assert "X 时间线检索可能未取全" in skill_text
    assert "summary_excerpt" in skill_text and "唯一来源" in skill_text
    assert "DALTON_CAP:community_sources" in skill_text
    assert "DALTON_CAP:batch4_connectors" not in skill_text

    for path in SKILL_ROOT.rglob("*"):
        if path.is_file() and path.suffix in {".md", ".yaml", ".yml", ".json"}:
            assert not _FORBIDDEN_RECIPIENT_RE.search(path.read_text(encoding="utf-8")), f"Recipient ID leaked in {path}"


def test_skill_registered_everflow_only_trimmed_from_core_and_report_skills(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    meta = dalton_registry.read_skill_frontmatter(SKILL_NAME)
    assert meta["name"] == SKILL_NAME
    assert meta["release"] == "everflow_only"
    assert meta["report_profiles"] == [PROFILE]
    assert meta["requires_capabilities"] == ["fund_automations"]
    assert SKILL_NAME in dalton_registry.DALTON_SKILL_DEFINITIONS
    assert dalton_registry.DALTON_SKILL_CAPABILITY_MAP[SKILL_NAME] == CapabilityId.FUND_AUTOMATIONS

    declared = report_skills()
    assert SKILL_NAME in declared and declared[SKILL_NAME].profiles() == (PROFILE,)
    assert PROFILE in REPORT_PROFILES
    catalog_entries = {p["profile"]: p for p in report_profile_catalog()["profiles"]}
    assert catalog_entries[PROFILE]["skill"] == SKILL_NAME
    assert catalog_entries[PROFILE]["label"] == {"zh-CN": "AI 产业链日报", "en-US": "AI Supply Chain Daily"}

    exclusions = _load_module("_ai_chain_release_exclusions", EXCLUSIONS_PATH)
    assert SKILL_NAME in exclusions.trimmed_skill_names()
    assert f"plugins/dalton/skills/{SKILL_NAME}" in exclusions.RELEASE_DENY_PATHS
    assert PROFILE in exclusions.core_source_skill_name_terms(exclusions.trimmed_skill_names())

    verifier = _load_module("_ai_chain_release_verifier", VERIFIER_PATH)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in (
            (exclusions.TRIMMED_SKILLS_FILE, f"{SKILL_NAME}\n".encode("utf-8")),
            (f"plugins/dalton/skills/{SKILL_NAME}/SKILL.md", b"---\nname: dalton-ai-chain-daily\n---\n"),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    buf.seek(0)
    assert any(SKILL_NAME in v for v in verifier.inspect_tarball(fileobj=buf))

    monkeypatch.setenv("APP_ENV", "core")
    monkeypatch.setenv("DALTON_PROFILE", "core")
    monkeypatch.setenv("DALTON_CAP_FUND_AUTOMATIONS", "false")
    assert dalton_registry.is_dalton_skill_enabled(SKILL_NAME) is False
    assert SKILL_NAME not in report_skills() and PROFILE not in REPORT_PROFILES

    skills_dir = tmp_path / "skills"
    shutil.copytree(dalton_registry.DALTON_SKILLS_DIR, skills_dir)
    shutil.rmtree(skills_dir / SKILL_NAME)
    monkeypatch.setattr(dalton_registry, "DALTON_SKILLS_DIR", skills_dir)
    monkeypatch.setenv("DALTON_CAP_FUND_AUTOMATIONS", "true")
    clear_report_skills_cache()
    assert SKILL_NAME not in report_skills() and PROFILE not in REPORT_PROFILES
