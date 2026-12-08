"""Unit tests for P2 step 2: disclosure snapshot generation (`model_actuals_autofill.py snapshot`).

Verifies:
- Unified snapshot JSON schema (§4.1) and stable output path ``data/actuals/<TICKER>/<PERIOD>.snapshot.json``.
- 36 manually verified facts read directly from the DASH, UBER, and BABA Markdown (`ex99-1.markdown.json`)
  and XBRL (`company_facts.json`, `financials.json`) fixtures.
- Round-2 strictness and edge cases:
  - Fixed-width plain text (`ex99-1.json`) skipped as a whole source with warning prompting `format="markdown"`.
  - Dual-currency tables: per-column currency (`RMB` -> `CNY`, `US$` -> `USD`), count rows (`Trips`/`Orders`)
    keep `value_kind="count"` and `currency=None`.
  - Split `%` columns, footnote markers (`%(2)`, `(1)` not read as -1), and duplicate column deduplication.
  - Chinese scale terms (`千万元`, `十万元`, `百亿元`, `千元`), narrative prose ignored for table scale.
  - `"As of and for the three months ended ..."` parsed as `3M` duration (not `instant`).
  - Non-December `fiscal_year_end_month` for bare quarter labels (`Q2 2026`) and `(YTD)` start date,
    and unknown `fiscal_year_end_month` (`None`) skipping fiscal-dependent tables/columns with warnings and 0 facts.
  - `financials.json` balance-sheet columns always `instant` even with `(Q3)`/`(FY)` tags; untagged 10-K/20-F
    columns resolved via `fiscal_year_end_month` or skipped; missing currency warned; mixed currencies on same
    accession in `company_facts.json` preserved per fact without overwriting.
  - Derived single-quarter start date = prior cumulative period end + 1 day.
  - Bad data cell (`12x`), unrecognized currency (`Canadian dollars`), ambiguous bare `$` (doc mentions both
    `HK$` and `US$`), and `except share data` without share unit -> whole table produces 0 facts + warning.
  - Determinism across repeated runs, non-zero exit when sources are missing, and plugin neutrality.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any, Callable

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT_PATH = REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-model" / "scripts" / "model_actuals_autofill.py"
FIXTURES_ROOT = REPO_ROOT / "tests" / "fixtures" / "dalton" / "modeling_p2"

VALID_SPANS = {"3M", "6M", "9M", "12M", "instant"}
VALID_VALUE_KINDS = {"money", "per_share", "shares", "count", "percent"}


def _run_snapshot_cli(
    workspace_dir: Path,
    *,
    ticker: str,
    period: str,
    fye_month: int | None = None,
    extra_args: list[str] | None = None,
) -> subprocess.CompletedProcess[str]:
    cmd = [
        sys.executable,
        str(SCRIPT_PATH),
        "snapshot",
        "--workspace-dir",
        str(workspace_dir),
        "--ticker",
        ticker,
        "--period",
        period,
    ]
    if fye_month is not None:
        cmd.extend(["--fiscal-year-end-month", str(fye_month)])
    if extra_args:
        cmd.extend(extra_args)
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def _stage_markdown_fixture_workspace(tmp_path: Path, ticker: str, period: str) -> Path:
    """Copy XBRL + Markdown press-release fixtures into ``data/filings/<TICKER>/<period>/``."""
    dst = tmp_path / "data" / "filings" / ticker / period
    dst.mkdir(parents=True, exist_ok=True)
    src_dir = FIXTURES_ROOT / ticker
    for name in ("company_facts.json", "financials.json", "filings.json", "ex99-1.markdown.json"):
        src_file = src_dir / name
        if src_file.is_file():
            shutil.copy2(src_file, dst / name)
    return dst


def _assert_snapshot_schema(
    snap: dict[str, Any],
    *,
    ticker: str,
    period: str,
    fye_month: int | None,
    allow_empty_facts: bool = False,
) -> None:
    assert snap["schema_version"] == 1
    assert snap["ticker"] == ticker
    assert snap["period"] == period
    assert snap["fiscal_year_end_month"] == fye_month
    assert isinstance(snap["sources"], list) and len(snap["sources"]) >= 1
    assert isinstance(snap["facts"], list)
    if not allow_empty_facts:
        assert len(snap["facts"]) >= 1
    assert isinstance(snap["warnings"], list)

    source_ids = set()
    for src in snap["sources"]:
        assert src["source_id"]
        assert src["kind"] in ("xbrl", "table")
        assert "path" in src
        source_ids.add(src["source_id"])

    seen_fact_ids = set()
    for fact in snap["facts"]:
        fid = fact["fact_id"]
        assert fid not in seen_fact_ids
        seen_fact_ids.add(fid)
        assert fact["source_id"] in source_ids
        assert isinstance(fact["label"], str) and fact["label"].strip()
        p = fact["period"]
        assert p["type"] in ("duration", "instant")
        assert p["span"] in VALID_SPANS
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", p["end"])
        if p["type"] == "instant":
            assert p["start"] is None and p["span"] == "instant"
        else:
            assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", p["start"])
            assert p["span"] != "instant"
        assert isinstance(fact["value"], (int, float)) and not isinstance(fact["value"], bool)
        assert not math.isnan(fact["value"]) and not math.isinf(fact["value"])
        assert isinstance(fact["unit_scale"], (int, float)) and fact["unit_scale"] > 0
        assert fact["value_kind"] in VALID_VALUE_KINDS
        assert isinstance(fact["derived"], bool)
        assert isinstance(fact["restated"], bool)
        loc = fact["locator"]
        assert set(loc.keys()) == {"table", "row", "col"}


def _find_unique_fact(
    facts: list[dict[str, Any]],
    predicate: Callable[[dict[str, Any]], bool],
    desc: str,
) -> dict[str, Any]:
    matches = [f for f in facts if predicate(f)]
    assert len(matches) == 1, f"{desc}: expected 1 matching fact, got {len(matches)}: {matches[:3]}"
    return matches[0]


@pytest.fixture(scope="module")
def three_company_snapshots(tmp_path_factory: pytest.TempPathFactory) -> dict[str, dict[str, Any]]:
    """Generate snapshots once for DASH, UBER, and BABA using Markdown press-release fixtures."""
    out: dict[str, dict[str, Any]] = {}
    configs = [
        ("DASH", "2026Q3", 12),
        ("UBER", "2025Q4", 12),
        ("BABA", "FY2027Q2", 3),
    ]
    for ticker, period, fye in configs:
        ws = tmp_path_factory.mktemp(f"ws_{ticker}")
        _stage_markdown_fixture_workspace(ws, ticker, period)
        res = _run_snapshot_cli(ws, ticker=ticker, period=period, fye_month=fye)
        assert res.returncode == 0, f"{ticker} snapshot failed: {res.stderr}"
        snap_path = ws / "data" / "actuals" / ticker / f"{period}.snapshot.json"
        assert snap_path.is_file()
        raw_text = snap_path.read_text(encoding="utf-8")
        assert "NaN" not in raw_text and "Infinity" not in raw_text
        snap = json.loads(raw_text)
        _assert_snapshot_schema(snap, ticker=ticker, period=period, fye_month=fye)
        out[ticker] = snap
    return out


# ---------------------------------------------------------------------------
# 36 manually verified facts read directly from DASH, UBER, and BABA fixtures
# ---------------------------------------------------------------------------


def test_dash_manually_verified_facts(three_company_snapshots: dict[str, dict[str, Any]]) -> None:
    """12 manually verified DASH facts across company_facts.json, financials.json, and ex99-1.markdown.json."""
    snap = three_company_snapshots["DASH"]
    facts = snap["facts"]

    # #1 DASH company_facts.json -> Revenues (us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax), 2026Q3 = 4616000000 USD
    f1 = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] is None
        and f["concept"] == "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
        "#1 DASH Q3 2026 XBRL Revenue",
    )
    assert f1["value"] == 4616000000
    assert f1["unit_scale"] == 1
    assert f1["currency"] == "USD"
    assert f1["value_kind"] == "money"
    assert f1["derived"] is False
    assert f1["period"] == {"type": "duration", "start": "2026-07-01", "end": "2026-09-30", "span": "3M"}

    # #2 DASH company_facts.json -> NetCashProvidedByUsedInOperatingActivities, 2026Q3 derived (9M_minus_H1) = 994000000 USD;
    #    derived start date adjusted to day after H1 end (2026-06-30 + 1d = 2026-07-01), matching direct Q3 period key
    f2 = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] is None
        and f["concept"] == "us-gaap:NetCashProvidedByUsedInOperatingActivities",
        "#2 DASH Q3 2026 derived OCF",
    )
    assert f2["value"] == 994000000
    assert f2["unit_scale"] == 1
    assert f2["currency"] == "USD"
    assert f2["derived"] is True
    assert f2["period"] == {"type": "duration", "start": "2026-07-01", "end": "2026-09-30", "span": "3M"}

    # #3 DASH company_facts.json -> EarningsPerShareDiluted, 2026Q3 = 1.06 USD/shares
    f3 = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] is None and f["concept"] == "us-gaap:EarningsPerShareDiluted",
        "#3 DASH Q3 2026 XBRL Diluted EPS",
    )
    assert f3["value"] == pytest.approx(1.06)
    assert f3["unit_scale"] == 1
    assert f3["currency"] == "USD"
    assert f3["value_kind"] == "per_share"

    # #4 DASH company_facts.json -> WeightedAverageNumberOfDilutedSharesOutstanding, 2026Q3 = 440314000 shares
    f4 = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] is None
        and f["concept"] == "us-gaap:WeightedAverageNumberOfDilutedSharesOutstanding",
        "#4 DASH Q3 2026 XBRL Diluted Shares",
    )
    assert f4["value"] == 440314000
    assert f4["unit_scale"] == 1
    assert f4["currency"] is None
    assert f4["value_kind"] == "shares"

    # #5 DASH financials.json -> income statement row 0 ('Revenue'), col '2026-09-30 (YTD)' = 13106000000.0 (9M cumulative)
    f5 = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "income"
        and f["dimension"] is None
        and f["concept"] == "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax"
        and f["period"]["span"] == "9M"
        and f["period"]["end"] == "2026-09-30",
        "#5 DASH 9M 2026 financials Revenue",
    )
    assert f5["value"] == 13106000000.0
    assert f5["period"] == {"type": "duration", "start": "2026-01-01", "end": "2026-09-30", "span": "9M"}
    assert f5["currency"] == "USD"

    # #6 DASH financials.json -> income statement row 2 ('International', srt:StatementGeographicalAxis), col '2026-09-30 (Q3)' = 997000000.0
    f6 = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "income"
        and f["dimension"] is not None
        and "International" in f["dimension"]
        and f["period"]["span"] == "3M"
        and f["period"]["end"] == "2026-09-30",
        "#6 DASH Q3 2026 International Revenue (dimensional)",
    )
    assert f6["value"] == 997000000.0
    assert f6["currency"] == "USD"

    # #7 DASH ex99-1.markdown.json -> Table #1 (L30) 'Total Orders', Three Months Ended Sept. 30, 2026 = 993 (in millions, count)
    f7 = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "table_1"
        and f["label"] == "Total Orders"
        and f["period"]["end"] == "2026-09-30",
        "#7 DASH Key Metrics Q3 2026 Total Orders",
    )
    assert f7["value"] == 993
    assert f7["unit_scale"] == 1_000_000
    assert f7["currency"] is None
    assert f7["value_kind"] == "count"

    # #8 DASH ex99-1.markdown.json -> Table #1 (L36) 'Net Revenue Margin' (split % col: | 13.6 |  | % |), Q3 2026 = 13.6%
    f8 = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "table_1"
        and f["label"] == "Net Revenue Margin"
        and f["period"]["end"] == "2026-09-30",
        "#8 DASH Key Metrics Q3 2026 Net Revenue Margin (split %)",
    )
    assert f8["value"] == pytest.approx(13.6)
    assert f8["unit_scale"] == pytest.approx(0.01)
    assert f8["currency"] is None
    assert f8["value_kind"] == "percent"

    # #9 DASH ex99-1.markdown.json -> Table #1 (L32) 'Marketplace GOV', Three Months Ended Sept. 30, 2026 = $33,941 million
    f9 = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "table_1"
        and f["label"] == "Marketplace GOV"
        and f["period"]["end"] == "2026-09-30",
        "#9 DASH Key Metrics Q3 2026 Marketplace GOV",
    )
    assert f9["value"] == 33941
    assert f9["unit_scale"] == 1_000_000
    assert f9["currency"] == "USD"
    assert f9["value_kind"] == "money"

    # #10 DASH ex99-1.markdown.json -> CONDENSED CONSOLIDATED BALANCE SHEETS (L292) 'Accumulated deficit', Sep 30, 2026 = (4,520) -> -4520 ($ in millions)
    f10 = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "CONDENSED CONSOLIDATED BALANCE SHEETS"
        and f["label"] == "Accumulated deficit"
        and f["period"]["end"] == "2026-09-30",
        "#10 DASH Balance Sheet Accumulated deficit (parenthesized negative)",
    )
    assert f10["value"] == -4520
    assert f10["unit_scale"] == 1_000_000
    assert f10["currency"] == "USD"
    assert f10["period"]["span"] == "instant"

    # #11 DASH ex99-1.markdown.json -> CONDENSED CONSOLIDATED STATEMENTS OF OPERATIONS (L325) 'Diluted' EPS, 9M ended Sep 30, 2026 = $1.93
    f11 = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "CONDENSED CONSOLIDATED STATEMENTS OF OPERATIONS"
        and f["value_kind"] == "per_share"
        and "diluted" in f["label"].lower()
        and f["period"]["span"] == "9M"
        and f["period"]["end"] == "2026-09-30",
        "#11 DASH Operations 9M 2026 Diluted EPS",
    )
    assert f11["value"] == pytest.approx(1.93)
    assert f11["unit_scale"] == 1
    assert f11["currency"] == "USD"

    # #12 DASH ex99-1.markdown.json -> CONDENSED CONSOLIDATED STATEMENTS OF OPERATIONS (L328) 'Diluted' shares (in thousands), 3M ended Sep 30, 2026 = 440,314
    f12 = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "CONDENSED CONSOLIDATED STATEMENTS OF OPERATIONS"
        and f["value_kind"] == "shares"
        and "diluted" in f["label"].lower()
        and f["period"]["span"] == "3M"
        and f["period"]["end"] == "2026-09-30",
        "#12 DASH Operations 3M 2026 Diluted Shares (thousands)",
    )
    assert f12["value"] == 440314
    assert f12["unit_scale"] == 1000
    assert f12["currency"] is None


def test_uber_manually_verified_facts(three_company_snapshots: dict[str, dict[str, Any]]) -> None:
    """12 manually verified UBER facts across company_facts.json, financials.json, and ex99-1.markdown.json."""
    snap = three_company_snapshots["UBER"]
    facts = snap["facts"]

    # #13 UBER company_facts.json -> Revenues, 2025Q4 derived (FY_minus_9M) = 14366000000 USD;
    #     derived start date adjusted to day after 9M end (2025-09-30 + 1d = 2025-10-01)
    f13 = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] is None and f["concept"] == "us-gaap:Revenues",
        "#13 UBER Q4 2025 derived XBRL Revenue",
    )
    assert f13["value"] == 14366000000
    assert f13["unit_scale"] == 1
    assert f13["currency"] == "USD"
    assert f13["derived"] is True
    assert f13["period"] == {"type": "duration", "start": "2025-10-01", "end": "2025-12-31", "span": "3M"}

    # #14 UBER company_facts.json -> OperatingIncomeLoss, 2025Q4 derived (FY_minus_9M) = 1774000000 USD
    f14 = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] is None and f["concept"] == "us-gaap:OperatingIncomeLoss",
        "#14 UBER Q4 2025 derived XBRL Operating Income",
    )
    assert f14["value"] == 1774000000
    assert f14["derived"] is True
    assert f14["period"] == {"type": "duration", "start": "2025-10-01", "end": "2025-12-31", "span": "3M"}

    # #15 UBER financials.json -> 10-K income statement row 0 ('Revenue'), col '2025-12-31 (FY)' = 52017000000.0
    f15 = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "income"
        and f["dimension"] is None
        and f["concept"] == "us-gaap:Revenues"
        and f["period"]["end"] == "2025-12-31",
        "#15 UBER FY2025 financials Revenue",
    )
    assert f15["value"] == 52017000000.0
    assert f15["period"] == {"type": "duration", "start": "2025-01-01", "end": "2025-12-31", "span": "12M"}

    # #16 UBER financials.json -> 10-K income statement row 1 ('Operating Segments - Mobility'), col '2025-12-31 (FY)' = 29670000000.0
    f16 = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "income"
        and f["dimension"] is not None
        and "Mobility" in f["dimension"]
        and f["period"]["end"] == "2025-12-31",
        "#16 UBER FY2025 Mobility Revenue (dimensional)",
    )
    assert f16["value"] == 29670000000.0
    assert f16["currency"] == "USD"

    # #17 UBER ex99-1.markdown.json -> Financial and Operational Highlights for Fourth Quarter 2025 (L59), 'Trips', Q4 2025 = 3,751 (millions, count)
    f17 = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "Financial and Operational Highlights for Fourth Quarter 2025"
        and f["label"] == "Trips"
        and f["period"]["end"] == "2025-12-31",
        "#17 UBER 4Q25 Trips (count)",
    )
    assert f17["value"] == 3751
    assert f17["unit_scale"] == 1_000_000
    assert f17["currency"] is None
    assert f17["value_kind"] == "count"

    # #18 UBER ex99-1.markdown.json -> Full Year 2025 Financial and Operational Highlights (L84), 'Gross Bookings', FY2025 = $193,454 million
    f18 = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "Full Year 2025 Financial and Operational Highlights"
        and f["label"] == "Gross Bookings"
        and f["period"]["end"] == "2025-12-31",
        "#18 UBER FY2025 Gross Bookings",
    )
    assert f18["value"] == 193454
    assert f18["unit_scale"] == 1_000_000
    assert f18["currency"] == "USD"

    # #19 UBER ex99-1.markdown.json -> Adjusted EBITDA and Segment Adjusted EBITDA (L128), 'Mobility', Q4 2025 = $2,203 million
    f19 = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "Adjusted EBITDA and Segment Adjusted EBITDA"
        and f["label"] == "Mobility"
        and f["period"]["end"] == "2025-12-31",
        "#19 UBER 4Q25 Mobility Segment Adjusted EBITDA",
    )
    assert f19["value"] == 2203
    assert f19["unit_scale"] == 1_000_000
    assert f19["currency"] == "USD"

    # #20 UBER ex99-1.markdown.json -> Adjusted EBITDA and Segment Adjusted EBITDA (L131), 'Corporate G&A and Platform R&D (1)', Q4 2025 = (731) -> -731
    f20 = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "Adjusted EBITDA and Segment Adjusted EBITDA"
        and "corporate" in f["label"].lower()
        and f["period"]["end"] == "2025-12-31",
        "#20 UBER 4Q25 Corporate G&A Adjusted EBITDA (parenthesized negative)",
    )
    assert f20["value"] == -731
    assert f20["unit_scale"] == 1_000_000
    assert f20["currency"] == "USD"

    # #21 UBER ex99-1.markdown.json -> CONDENSED CONSOLIDATED BALANCE SHEETS (L198), 'Cash and cash equivalents', As of Dec 31, 2025 = $7,105 million
    f21 = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "CONDENSED CONSOLIDATED BALANCE SHEETS"
        and f["label"] == "Cash and cash equivalents"
        and f["period"]["end"] == "2025-12-31",
        "#21 UBER Balance Sheet 2025-12-31 Cash",
    )
    assert f21["value"] == 7105
    assert f21["unit_scale"] == 1_000_000
    assert f21["currency"] == "USD"
    assert f21["period"]["span"] == "instant"

    # #22 UBER ex99-1.markdown.json -> CONDENSED CONSOLIDATED STATEMENTS OF OPERATIONS (L269), 'Diluted' shares (in thousands), Q4 2025 = 2,106,011
    f22 = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "CONDENSED CONSOLIDATED STATEMENTS OF OPERATIONS"
        and f["value_kind"] == "shares"
        and "diluted" in f["label"].lower()
        and f["period"]["span"] == "3M"
        and f["period"]["end"] == "2025-12-31",
        "#22 UBER Operations Q4 2025 Diluted Shares (thousands)",
    )
    assert f22["value"] == 2106011
    assert f22["unit_scale"] == 1000
    assert f22["currency"] is None

    # #23 UBER ex99-1.markdown.json -> Effective tax rate table (L385, split % col: | (14) | % |), 'GAAP effective tax rate', Q4 2025 = -14%
    f23 = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "table_11"
        and f["label"] == "GAAP effective tax rate"
        and f["period"]["span"] == "3M"
        and f["period"]["end"] == "2025-12-31",
        "#23 UBER 4Q25 GAAP effective tax rate (split % + parenthesized negative)",
    )
    assert f23["value"] == -14
    assert f23["unit_scale"] == pytest.approx(0.01)
    assert f23["currency"] is None
    assert f23["value_kind"] == "percent"

    # #24 UBER ex99-1.markdown.json -> Effective tax rate table (L387), 'Non-GAAP effective tax rate (1)', FY2025 = 22%
    f24 = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "table_11"
        and f["label"].startswith("Non-GAAP effective tax rate")
        and f["period"]["span"] == "12M"
        and f["period"]["end"] == "2025-12-31",
        "#24 UBER FY2025 Non-GAAP effective tax rate",
    )
    assert f24["value"] == 22
    assert f24["unit_scale"] == pytest.approx(0.01)
    assert f24["currency"] is None
    assert f24["value_kind"] == "percent"


def test_baba_manually_verified_facts(three_company_snapshots: dict[str, dict[str, Any]]) -> None:
    """12 manually verified BABA facts across 20-F financials.json and complete 6-K ex99-1.markdown.json."""
    snap = three_company_snapshots["BABA"]
    facts = snap["facts"]

    # #25 BABA financials.json -> 20-F income statement row 0 ('Revenue'), col '2026-03-31 (FY)' = 1023670000000.0 (FY ended March 31, 2026)
    f25 = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "income"
        and f["dimension"] is None
        and f["concept"] == "us-gaap:Revenues"
        and f["period"]["end"] == "2026-03-31",
        "#25 BABA FY2026 20-F Revenue",
    )
    assert f25["value"] == 1023670000000.0
    assert f25["period"] == {"type": "duration", "start": "2025-04-01", "end": "2026-03-31", "span": "12M"}

    # #26 BABA financials.json -> 20-F income statement baba:EarningsPerAdsDiluted, col '2026-03-31 (FY)' = 44.0
    f26 = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "income"
        and f["concept"] == "baba:EarningsPerAdsDiluted"
        and f["period"]["end"] == "2026-03-31",
        "#26 BABA FY2026 Diluted EPADS",
    )
    assert f26["value"] == pytest.approx(44.0)
    assert f26["value_kind"] == "per_share"

    # #27 BABA ex99-1.markdown.json -> SEPTEMBER QUARTER SUMMARY FINANCIAL RESULTS (L165), 'Revenue' RMB col, 3M ended Sep 30, 2026 = RMB 271,519 million
    f27 = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "SEPTEMBER QUARTER SUMMARY FINANCIAL RESULTS"
        and f["label"] == "Revenue"
        and f["period"]["end"] == "2026-09-30"
        and f["currency"] == "CNY",
        "#27 BABA Summary 3M Revenue (RMB)",
    )
    assert f27["value"] == 271519
    assert f27["unit_scale"] == 1_000_000
    assert f27["currency"] == "CNY"
    assert f27["period"] == {"type": "duration", "start": "2026-07-01", "end": "2026-09-30", "span": "3M"}

    # #28 BABA ex99-1.markdown.json -> SEPTEMBER QUARTER SUMMARY FINANCIAL RESULTS (L165), 'Revenue' US$ col (dual-currency per-column currency!), 3M ended Sep 30, 2026 = US$40,498 million
    f28 = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "SEPTEMBER QUARTER SUMMARY FINANCIAL RESULTS"
        and f["label"] == "Revenue"
        and f["period"]["end"] == "2026-09-30"
        and f["currency"] == "USD",
        "#28 BABA Summary 3M Revenue (USD column)",
    )
    assert f28["value"] == 40498
    assert f28["unit_scale"] == 1_000_000
    assert f28["currency"] == "USD"

    # #29 BABA ex99-1.markdown.json -> SEPTEMBER QUARTER SUMMARY FINANCIAL RESULTS (L167), 'Operating margin' (split % col: | 11 | % |), 3M ended Sep 30, 2026 = 11%
    f29 = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "SEPTEMBER QUARTER SUMMARY FINANCIAL RESULTS"
        and f["label"] == "Operating margin"
        and f["period"]["end"] == "2026-09-30",
        "#29 BABA Summary 3M Operating margin (split %)",
    )
    assert f29["value"] == 11
    assert f29["unit_scale"] == pytest.approx(0.01)
    assert f29["currency"] is None
    assert f29["value_kind"] == "percent"

    # #30 BABA ex99-1.markdown.json -> SEPTEMBER QUARTER SUMMARY FINANCIAL RESULTS (L178), 'Non-GAAP diluted earnings per ADS(1)(4)', 3M ended Sep 30, 2026 = RMB 8.10
    f30 = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "SEPTEMBER QUARTER SUMMARY FINANCIAL RESULTS"
        and f["label"].startswith("Non-GAAP diluted earnings per ADS")
        and f["period"]["end"] == "2026-09-30"
        and f["currency"] == "CNY",
        "#30 BABA Summary 3M Non-GAAP Diluted EPADS (RMB)",
    )
    assert f30["value"] == pytest.approx(8.1)
    assert f30["unit_scale"] == 1
    assert f30["value_kind"] == "per_share"

    # #31 BABA ex99-1.markdown.json -> UNAUDITED CONSOLIDATED INCOME STATEMENTS (L870), 'Cost of revenue' (split parenthesized negative | (168,476 | ) |), 3M ended Sep 30, 2026 = -168,476 RMB million
    f31 = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "UNAUDITED CONSOLIDATED INCOME STATEMENTS"
        and f["label"] == "Cost of revenue"
        and f["period"]["span"] == "3M"
        and f["period"]["end"] == "2026-09-30"
        and f["currency"] == "CNY",
        "#31 BABA Income Statement 3M Cost of revenue (split parenthesized negative)",
    )
    assert f31["value"] == -168476
    assert f31["unit_scale"] == 1_000_000
    assert f31["currency"] == "CNY"

    # #32 BABA ex99-1.markdown.json -> UNAUDITED CONSOLIDATED INCOME STATEMENTS (L869), 'Revenue', 6M ended Sep 30, 2026 = RMB 540,472 million (6M cumulative starting 2026-04-01)
    f32 = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "UNAUDITED CONSOLIDATED INCOME STATEMENTS"
        and f["label"] == "Revenue"
        and f["period"]["span"] == "6M"
        and f["period"]["end"] == "2026-09-30"
        and f["currency"] == "CNY",
        "#32 BABA Income Statement 6M Revenue (RMB)",
    )
    assert f32["value"] == 540472
    assert f32["unit_scale"] == 1_000_000
    assert f32["period"] == {"type": "duration", "start": "2026-04-01", "end": "2026-09-30", "span": "6M"}

    # #33 BABA ex99-1.markdown.json -> UNAUDITED CONSOLIDATED INCOME STATEMENTS (L897), Diluted weighted-average shares (million shares), 3M ended Sep 30, 2026 = 19,777 million
    f33 = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "UNAUDITED CONSOLIDATED INCOME STATEMENTS"
        and f["value_kind"] == "shares"
        and "diluted" in f["label"].lower()
        and f["period"]["span"] == "3M"
        and f["period"]["end"] == "2026-09-30",
        "#33 BABA Income Statement 3M Diluted Shares (million shares)",
    )
    assert f33["value"] == 19777
    assert f33["unit_scale"] == 1_000_000
    assert f33["currency"] is None

    # #34 BABA ex99-1.markdown.json -> UNAUDITED CONSOLIDATED BALANCE SHEETS (L928), 'Cash and cash equivalents', As of Sep 30, 2026 = RMB 192,143 million
    f34 = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "UNAUDITED CONSOLIDATED BALANCE SHEETS"
        and f["label"] == "Cash and cash equivalents"
        and f["period"]["end"] == "2026-09-30"
        and f["currency"] == "CNY",
        "#34 BABA Balance Sheet 2026-09-30 Cash (RMB)",
    )
    assert f34["value"] == 192143
    assert f34["unit_scale"] == 1_000_000
    assert f34["period"]["span"] == "instant"

    # #35 BABA ex99-1.markdown.json -> UNAUDITED CONDENSED CONSOLIDATED STATEMENTS OF CASH FLOWS (L984), 'Net cash used in investing activities', 3M ended Sep 30, 2026 = (19,831) -> -19831 RMB million
    f35 = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "UNAUDITED CONDENSED CONSOLIDATED STATEMENTS OF CASH FLOWS"
        and f["label"] == "Net cash used in investing activities"
        and f["period"]["span"] == "3M"
        and f["period"]["end"] == "2026-09-30"
        and f["currency"] == "CNY",
        "#35 BABA Cash Flows 3M Investing Cash Flow (RMB)",
    )
    assert f35["value"] == -19831
    assert f35["unit_scale"] == 1_000_000
    assert f35["currency"] == "CNY"

    # #36 BABA ex99-1.markdown.json -> Free cash flow reconciliation (L1073), 'Free cash flow', 6M ended Sep 30, 2026 = (79,142) -> -79142 RMB million
    f36 = _find_unique_fact(
        facts,
        lambda f: "free cash flow" in (f["locator"]["table"] or "").lower()
        and f["label"] == "Free cash flow"
        and f["period"]["span"] == "6M"
        and f["period"]["end"] == "2026-09-30"
        and f["currency"] == "CNY",
        "#36 BABA 6M Free Cash Flow (RMB parenthesized negative)",
    )
    assert f36["value"] == -79142
    assert f36["unit_scale"] == 1_000_000
    assert f36["currency"] == "CNY"

    # Verify EPS computation numerator rows stay money (scale=1e6), NOT per_share
    eps_num = _find_unique_fact(
        facts,
        lambda f: "computation of basic and diluted" in (f["locator"]["table"] or "")
        and "for computing net income per ordinary share — basic" in f["label"]
        and f["period"]["end"] == "2026-09-30",
        "BABA EPS computation numerator stays money",
    )
    assert eps_num["value"] == 75072
    assert eps_num["unit_scale"] == 1_000_000
    assert eps_num["value_kind"] == "money"
    assert eps_num["currency"] == "CNY"


# ---------------------------------------------------------------------------
# Round-2 mandatory edge-case tests
# ---------------------------------------------------------------------------


def test_fixed_width_text_fixture_skipped_whole_source(tmp_path: Path) -> None:
    """Original fixed-width ex99-1.json (format='text' or plain text) produces 0 facts and 1 warning prompting format='markdown'."""
    for ticker in ("DASH", "UBER", "BABA"):
        ws = tmp_path / f"fw_{ticker}"
        dst = ws / "data" / "filings" / ticker / "2026Q3"
        dst.mkdir(parents=True, exist_ok=True)
        shutil.copy2(FIXTURES_ROOT / ticker / "ex99-1.json", dst / "ex99-1.json")

        res = _run_snapshot_cli(ws, ticker=ticker, period="2026Q3", fye_month=12)
        assert res.returncode == 0, res.stderr
        snap = json.loads((ws / "data" / "actuals" / ticker / "2026Q3.snapshot.json").read_text(encoding="utf-8"))
        _assert_snapshot_schema(snap, ticker=ticker, period="2026Q3", fye_month=12, allow_empty_facts=True)
        assert snap["facts"] == []
        assert any("format='markdown'" in w for w in snap["warnings"])

    # Explicit format="text" JSON is skipped even if text contains a stray pipe character
    ws_explicit = tmp_path / "fw_explicit"
    p = ws_explicit / "data" / "filings" / "ACME" / "2026Q3" / "release.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(
        json.dumps(
            {
                "form": "8-K",
                "filing_date": "2026-10-30",
                "format": "text",
                "text": "| Metric | Three Months Ended Sept 30, 2026 |\n| --- | --- |\n| Revenue | $100 |\n",
            }
        ),
        encoding="utf-8",
    )
    res = _run_snapshot_cli(ws_explicit, ticker="ACME", period="2026Q3", fye_month=12)
    assert res.returncode == 0, res.stderr
    snap = json.loads((ws_explicit / "data" / "actuals" / "ACME" / "2026Q3.snapshot.json").read_text(encoding="utf-8"))
    assert snap["facts"] == []
    assert any("format='markdown'" in w for w in snap["warnings"])


def test_dual_currency_count_rows_split_percent_footnotes_and_dedup(tmp_path: Path) -> None:
    """Dual-currency table preserves per-column currency, count rows stay currency=None, footnotes '(1)' never read as -1, duplicate cols deduped."""
    md = tmp_path / "data" / "filings" / "DUAL" / "2026Q3" / "release.md"
    md.parent.mkdir(parents=True, exist_ok=True)
    md.write_text(
        "\n".join(
            [
                "### Quarterly Summary",
                "| (in millions, except percentages) | Three Months Ended September 30, 2026 RMB | Three Months Ended September 30, 2026 RMB | Three Months Ended September 30, 2026 US$ | Three Months Ended September 30, 2026 US$ | YoY % Change |  |",
                "| --- | --- | --- | --- | --- | --- | --- |",
                "| Revenue | 20,000 | (1) | 2,800 | (1) | 15 | %(2) |",
                "| Trips | 450 |  | — |  | 20 | % |",
                "| Operating margin | 12.5 | % | — |  | 1.5 | % |",
                "| Restructuring | — | (1) | — |  | — |  |",
                "",
                "### Duplicate Column Dedup Table",
                "| (USD in millions) | Three Months Ended September 30, 2026 | Three Months Ended September 30, 2026 |",
                "| --- | --- | --- |",
                "| Revenue | 500 | 500 |",
                "| Net income | 80 | 80 |",
            ]
        ),
        encoding="utf-8",
    )

    res = _run_snapshot_cli(tmp_path, ticker="DUAL", period="2026Q3", fye_month=12)
    assert res.returncode == 0, res.stderr
    snap = json.loads((tmp_path / "data" / "actuals" / "DUAL" / "2026Q3.snapshot.json").read_text(encoding="utf-8"))
    facts = snap["facts"]

    # Per-column currency in dual-currency table
    rev_cny = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "Quarterly Summary" and f["label"] == "Revenue" and f["currency"] == "CNY",
        "Dual-currency Revenue CNY",
    )
    assert rev_cny["value"] == 20000 and rev_cny["unit_scale"] == 1_000_000
    rev_usd = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "Quarterly Summary" and f["label"] == "Revenue" and f["currency"] == "USD",
        "Dual-currency Revenue USD",
    )
    assert rev_usd["value"] == 2800 and rev_usd["unit_scale"] == 1_000_000

    # Trips count row keeps value_kind='count' and currency=None even in a dual-currency table
    trips = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "Quarterly Summary" and f["label"] == "Trips",
        "Dual-currency Trips count",
    )
    assert trips["value"] == 450
    assert trips["unit_scale"] == 1_000_000
    assert trips["value_kind"] == "count"
    assert trips["currency"] is None

    # Split % column merged cleanly
    margin = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "Quarterly Summary" and f["label"] == "Operating margin",
        "Dual-currency Operating margin",
    )
    assert margin["value"] == pytest.approx(12.5)
    assert margin["unit_scale"] == pytest.approx(0.01)
    assert margin["value_kind"] == "percent"

    # Footnote "(1)" next to "—" MUST NOT be read as -1
    assert not any(f["label"] == "Restructuring" for f in facts)

    # Identical duplicate columns deduplicated to exactly 1 fact per row
    dedup_rev = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "Duplicate Column Dedup Table" and f["label"] == "Revenue",
        "Deduped duplicate column Revenue",
    )
    assert dedup_rev["value"] == 500


def test_as_of_and_for_three_months_and_chinese_scales_and_prose_isolation(tmp_path: Path) -> None:
    """'As of and for the three months' -> 3M; '千万元'/'十万元'/'百亿元' longest-match; prose numbers ignored for table scale."""
    md = tmp_path / "data" / "filings" / "CNCO" / "2026Q3" / "release.md"
    md.parent.mkdir(parents=True, exist_ok=True)
    md.write_text(
        "\n".join(
            [
                "### Combined Heading Table",
                "(USD in millions)",
                "| Metric | As of and for the three months ended September 30, 2026 | As of and for the three months ended September 30, 2025 |",
                "| --- | --- | --- |",
                "| Revenue | $1,250 | $1,100 |",
                "",
                "### 业绩表（人民币千万元）",
                "| 科目 | 截至2026年9月30日止三个月 |",
                "| --- | --- |",
                "| 营业收入 | 85 |",
                "",
                "### 费用表（人民币十万元）",
                "| 科目 | 截至2026年9月30日止六个月 |",
                "| --- | --- |",
                "| 研发费用 | (42) |",
                "",
                "### 资产规模（人民币百亿元）",
                "| 科目 | 于2026年9月30日 |",
                "| --- | --- |",
                "| 总资产 | 12 |",
                "",
                "• Revenue in the quarter increased 20% to $500 million compared with the prior year.",
                "| Metric | Three Months Ended September 30, 2026 |",
                "| --- | --- |",
                "| Operating income | $90 |",
            ]
        ),
        encoding="utf-8",
    )

    res = _run_snapshot_cli(tmp_path, ticker="CNCO", period="2026Q3", fye_month=12)
    assert res.returncode == 0, res.stderr
    snap = json.loads((tmp_path / "data" / "actuals" / "CNCO" / "2026Q3.snapshot.json").read_text(encoding="utf-8"))
    facts = snap["facts"]

    # "As of and for the three months ended September 30, 2026" -> 3M duration, NOT instant
    f_asof = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "Combined Heading Table" and f["period"]["end"] == "2026-09-30",
        "As of and for three months",
    )
    assert f_asof["period"] == {"type": "duration", "start": "2026-07-01", "end": "2026-09-30", "span": "3M"}
    assert f_asof["value"] == 1250

    # 千万元 = 1e7, 十万元 = 1e5, 百亿元 = 1e10
    f_qw = _find_unique_fact(facts, lambda f: f["label"] == "营业收入", "千万元")
    assert f_qw["value"] == 85 and f_qw["unit_scale"] == 10_000_000 and f_qw["currency"] == "CNY"

    f_sw = _find_unique_fact(facts, lambda f: f["label"] == "研发费用", "十万元")
    assert f_sw["value"] == -42 and f_sw["unit_scale"] == 100_000 and f_sw["currency"] == "CNY"

    f_by = _find_unique_fact(facts, lambda f: f["label"] == "总资产", "百亿元")
    assert f_by["value"] == 12 and f_by["unit_scale"] == 10_000_000_000 and f_by["currency"] == "CNY"
    assert f_by["period"]["span"] == "instant"

    # Table below bullet prose '$500 million' MUST NOT borrow unit scale from prose -> 0 facts + warning
    assert not any(f["label"] == "Operating income" for f in facts)
    assert any("unit scale" in w for w in snap["warnings"])


def test_non_december_fye_and_unknown_fye_handling(tmp_path: Path) -> None:
    """Bare quarter ('Q2 2026') and (YTD) follow fiscal_year_end_month; unknown FYE skips fiscal-dependent items with 0 facts + warning."""
    # Case A: fye_month = 3 (March FYE) -> Q2 2026 ends 2025-09-30 (start 2025-07-01), YTD at 2025-09-30 is 6M starting 2025-04-01
    ws_mar = tmp_path / "ws_mar"
    fdir = ws_mar / "data" / "filings" / "MARCO" / "FY2026Q2"
    fdir.mkdir(parents=True, exist_ok=True)
    (fdir / "release.md").write_text(
        "\n".join(
            [
                "### Quarterly Highlights (USD in millions)",
                "| Metric | Q2 2026 | Q2 2025 |",
                "| --- | --- | --- |",
                "| Revenue | $1,000 | $900 |",
            ]
        ),
        encoding="utf-8",
    )
    (fdir / "financials.json").write_text(
        json.dumps(
            {
                "form": "10-Q",
                "rows": [
                    {
                        "form": "10-Q",
                        "filing_date": "2025-11-05",
                        "accession_no": "0000000001-25-000001",
                        "currency": "USD",
                        "statements": {
                            "income": [
                                {
                                    "concept": "us-gaap_Revenues",
                                    "label": "Revenue",
                                    "abstract": False,
                                    "dimension": False,
                                    "2025-09-30 (YTD)": 1950000000.0,
                                }
                            ],
                            "balance": [
                                {
                                    "concept": "us-gaap_Assets",
                                    "label": "Total assets",
                                    "abstract": False,
                                    "dimension": False,
                                    "2025-09-30 (Q2)": 5000000000.0,
                                }
                            ],
                            "cash": [],
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    r_mar = _run_snapshot_cli(ws_mar, ticker="MARCO", period="FY2026Q2", fye_month=3)
    assert r_mar.returncode == 0, r_mar.stderr
    snap_mar = json.loads((ws_mar / "data" / "actuals" / "MARCO" / "FY2026Q2.snapshot.json").read_text(encoding="utf-8"))
    facts_mar = snap_mar["facts"]

    q2_fact = _find_unique_fact(
        facts_mar,
        lambda f: f["locator"]["table"] == "Quarterly Highlights (USD in millions)" and f["value"] == 1000,
        "March-FYE bare Q2 2026",
    )
    assert q2_fact["period"] == {"type": "duration", "start": "2025-07-01", "end": "2025-09-30", "span": "3M"}

    ytd_fact = _find_unique_fact(
        facts_mar,
        lambda f: f["locator"]["table"] == "income" and f["concept"] == "us-gaap:Revenues",
        "March-FYE YTD at Sep 30",
    )
    assert ytd_fact["period"] == {"type": "duration", "start": "2025-04-01", "end": "2025-09-30", "span": "6M"}

    # Balance sheet column even with "(Q2)" tag MUST be instant
    bs_fact = _find_unique_fact(
        facts_mar,
        lambda f: f["locator"]["table"] == "balance" and f["concept"] == "us-gaap:Assets",
        "Balance sheet tagged (Q2) stays instant",
    )
    assert bs_fact["period"] == {"type": "instant", "start": None, "end": "2025-09-30", "span": "instant"}

    # Case B: fiscal_year_end_month OMITTED (and absent from XBRL) -> DO NOT assume 12; skip fiscal-dependent table & YTD col
    ws_unk = tmp_path / "ws_unk"
    shutil.copytree(ws_mar / "data", ws_unk / "data")
    r_unk = _run_snapshot_cli(ws_unk, ticker="MARCO", period="FY2026Q2", fye_month=None)
    assert r_unk.returncode == 0, r_unk.stderr
    snap_unk = json.loads((ws_unk / "data" / "actuals" / "MARCO" / "FY2026Q2.snapshot.json").read_text(encoding="utf-8"))
    assert snap_unk["fiscal_year_end_month"] is None
    # Table with bare Q2 2026 and financials YTD column both skipped with 0 facts for them; balance sheet instant still works
    assert not any(f["locator"]["table"] == "Quarterly Highlights (USD in millions)" for f in snap_unk["facts"])
    assert not any(f["locator"]["table"] == "income" for f in snap_unk["facts"])
    assert any(f["locator"]["table"] == "balance" for f in snap_unk["facts"])
    assert any("fiscal_year_end_month" in w for w in snap_unk["warnings"])


def test_bad_cell_unknown_currency_ambiguous_dollar_and_except_shares_all_skip_whole_table(tmp_path: Path) -> None:
    """Any bad cell ('12x'), unknown currency ('Canadian dollars'), ambiguous bare '$', or unscaled excepted shares -> 0 facts + warnings."""
    fdir = tmp_path / "data" / "filings" / "BADCO" / "2026Q3"
    fdir.mkdir(parents=True, exist_ok=True)

    (fdir / "bad_cases.md").write_text(
        "\n".join(
            [
                "### Bad Cell Table",
                "(USD in millions)",
                "| Metric | Three Months Ended September 30, 2026 | Three Months Ended September 30, 2025 |",
                "| --- | --- | --- |",
                "| Revenue | $1,000 | $900 |",
                "| Valuation multiple | 12x | 10x |",
                "",
                "### Unknown Currency Table",
                "(in millions of Canadian dollars)",
                "| Metric | Three Months Ended September 30, 2026 |",
                "| --- | --- |",
                "| Revenue | $500 |",
                "",
                "### Missing Currency Table",
                "(in millions)",
                "| Metric | Three Months Ended September 30, 2026 |",
                "| --- | --- |",
                "| Revenue | 500 |",
                "",
                "### Except Share Without Share Unit",
                "(USD in millions, except share and per share data)",
                "| Metric | Three Months Ended September 30, 2026 |",
                "| --- | --- |",
                "| Revenue | $1,000 |",
                "| Weighted-average diluted shares outstanding | 250 |",
            ]
        ),
        encoding="utf-8",
    )

    # Separate file where prose mentions BOTH HK$ and US$, making bare '$' in its table ambiguous
    (fdir / "ambiguous_dollar.md").write_text(
        "\n".join(
            [
                "Proceeds were HK$80 billion (US$10.3 billion).",
                "",
                "### Ambiguous Dollar Table",
                "(in millions)",
                "| Metric | Three Months Ended September 30, 2026 |",
                "| --- | --- |",
                "| Revenue | $1,000 |",
            ]
        ),
        encoding="utf-8",
    )

    res = _run_snapshot_cli(tmp_path, ticker="BADCO", period="2026Q3", fye_month=12)
    assert res.returncode == 0, res.stderr
    snap = json.loads((tmp_path / "data" / "actuals" / "BADCO" / "2026Q3.snapshot.json").read_text(encoding="utf-8"))

    # Tables 1, 2, 3, and Ambiguous Dollar Table emit ZERO facts;
    # Except Share Without Share Unit skips only the share row while preserving Revenue ($1,000M USD).
    assert not any(f["locator"]["table"] == "Bad Cell Table" for f in snap["facts"])
    assert not any(f["locator"]["table"] == "Unknown Currency Table" for f in snap["facts"])
    assert not any(f["locator"]["table"] == "Missing Currency Table" for f in snap["facts"])
    assert not any(f["locator"]["table"] == "Ambiguous Dollar Table" for f in snap["facts"])
    assert not any(f["value_kind"] == "shares" for f in snap["facts"])
    exc_rev = _find_unique_fact(
        snap["facts"],
        lambda f: f["locator"]["table"] == "Except Share Without Share Unit" and f["label"] == "Revenue",
        "Revenue kept when only share row lacks scale",
    )
    assert exc_rev["value"] == 1000 and exc_rev["unit_scale"] == 1_000_000 and exc_rev["currency"] == "USD"
    assert len(snap["warnings"]) == 5
    assert any("unreadable cell '12x'" in w for w in snap["warnings"])
    assert any("unrecognized currency 'Canadian dollars'" in w for w in snap["warnings"])
    assert any("missing/unrecognized currency" in w for w in snap["warnings"])
    assert any("skipped share row" in w and "missing share unit scale" in w for w in snap["warnings"])
    assert any("ambiguous bare '$' currency" in w for w in snap["warnings"])


def test_company_facts_mixed_currencies_same_accession_not_overwritten(tmp_path: Path) -> None:
    """Two facts under the same accession with different units keep their own currencies and warn for financials fallback."""
    fdir = tmp_path / "data" / "filings" / "MIX" / "2026Q3"
    fdir.mkdir(parents=True, exist_ok=True)
    (fdir / "company_facts.json").write_text(
        json.dumps(
            {
                "data": [
                    {
                        "ticker": "MIX",
                        "fiscal_year_end_month": 12,
                        "concepts": {
                            "Revenues": {
                                "status": "ok",
                                "resolved_concept": "us-gaap:Revenues",
                                "label": "Revenues",
                                "facts": [
                                    {
                                        "val": 1000,
                                        "unit": "CNY",
                                        "start": "2026-07-01",
                                        "end": "2026-09-30",
                                        "form": "6-K",
                                        "filed": "2026-11-01",
                                        "accession_no": "0000000002-26-000001",
                                    }
                                ],
                            },
                            "OperatingIncomeLoss": {
                                "status": "ok",
                                "resolved_concept": "us-gaap:OperatingIncomeLoss",
                                "label": "Operating Income",
                                "facts": [
                                    {
                                        "val": 200,
                                        "unit": "USD",
                                        "start": "2026-07-01",
                                        "end": "2026-09-30",
                                        "form": "6-K",
                                        "filed": "2026-11-01",
                                        "accession_no": "0000000002-26-000001",
                                    }
                                ],
                            },
                        },
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    (fdir / "financials.json").write_text(
        json.dumps(
            {
                "form": "20-F",
                "rows": [
                    {
                        "form": "20-F",
                        "filing_date": "2026-11-01",
                        "accession_no": "0000000002-26-000001",
                        "statements": {
                            "income": [
                                {
                                    "concept": "us-gaap_NetIncomeLoss",
                                    "label": "Net income",
                                    "abstract": False,
                                    "dimension": False,
                                    "2025-12-31": 500.0,
                                }
                            ],
                            "balance": [],
                            "cash": [],
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    res = _run_snapshot_cli(tmp_path, ticker="MIX", period="2026Q3", fye_month=12)
    assert res.returncode == 0, res.stderr
    snap = json.loads((tmp_path / "data" / "actuals" / "MIX" / "2026Q3.snapshot.json").read_text(encoding="utf-8"))
    facts = snap["facts"]

    f_rev = _find_unique_fact(facts, lambda f: f["concept"] == "us-gaap:Revenues", "MIX Revenues CNY")
    f_oi = _find_unique_fact(facts, lambda f: f["concept"] == "us-gaap:OperatingIncomeLoss", "MIX OI USD")
    f_ni = _find_unique_fact(facts, lambda f: f["concept"] == "us-gaap:NetIncomeLoss", "MIX Net income untagged 20-F")

    assert f_rev["currency"] == "CNY"
    assert f_oi["currency"] == "USD"
    # Untagged 20-F column resolved via fye_month=12 -> 12M, and currency left None + warning because accession had mixed currencies
    assert f_ni["period"] == {"type": "duration", "start": "2025-01-01", "end": "2025-12-31", "span": "12M"}
    assert f_ni["currency"] is None
    assert any("multiple currencies" in w for w in snap["warnings"])


def test_html_colspan_table(tmp_path: Path) -> None:
    """HTML <table> with colspan headers, parenthesized negatives, and dashes parses cleanly."""
    fdir = tmp_path / "data" / "filings" / "HTMLCO" / "2026Q3"
    fdir.mkdir(parents=True, exist_ok=True)
    (fdir / "release.html").write_text(
        """
        <html><body>
        <h3>Consolidated Statements of Operations</h3>
        <p>(USD in millions)</p>
        <table>
          <tr><th>Line Item</th><th colspan="2">Three Months Ended September 30,</th></tr>
          <tr><th></th><th>2026</th><th>2025</th></tr>
          <tr><td>Revenue</td><td>$2,450</td><td>$2,100</td></tr>
          <tr><td>Operating loss</td><td>(250)</td><td>(310)</td></tr>
          <tr><td>Restructuring</td><td>—</td><td>(15)</td></tr>
        </table>
        </body></html>
        """,
        encoding="utf-8",
    )

    res = _run_snapshot_cli(tmp_path, ticker="HTMLCO", period="2026Q3", fye_month=12)
    assert res.returncode == 0, res.stderr
    snap = json.loads((tmp_path / "data" / "actuals" / "HTMLCO" / "2026Q3.snapshot.json").read_text(encoding="utf-8"))
    facts = snap["facts"]

    loss = _find_unique_fact(
        facts,
        lambda f: f["label"] == "Operating loss" and f["period"]["end"] == "2026-09-30",
        "HTML operating loss",
    )
    assert loss["value"] == -250
    assert loss["unit_scale"] == 1_000_000
    assert loss["currency"] == "USD"
    assert loss["period"] == {"type": "duration", "start": "2026-07-01", "end": "2026-09-30", "span": "3M"}
    assert not any(f["label"] == "Restructuring" and f["period"]["end"] == "2026-09-30" for f in facts)


def test_real_fixtures_warnings_have_zero_facts_from_skipped_tables(
    three_company_snapshots: dict[str, dict[str, Any]],
) -> None:
    """Table-level skips emit zero facts; row-level duplicate skips drop only those rows; opening/closing cash are instant."""
    dash = three_company_snapshots["DASH"]
    # DASH NON-GAAP FINANCIAL MEASURES skips only the indistinguishable duplicate adjustment rows while keeping Adjusted cost of revenue
    assert any("[NON-GAAP FINANCIAL MEASURES]" in w and "skipped" in w for w in dash["warnings"])
    assert not any(
        f["locator"]["table"] == "NON-GAAP FINANCIAL MEASURES" and f["label"] == "Allocated overhead"
        for f in dash["facts"]
    )
    assert any(
        f["locator"]["table"] == "NON-GAAP FINANCIAL MEASURES" and f["label"] == "Adjusted cost of revenue"
        for f in dash["facts"]
    )
    # DASH balance sheet disambiguates current vs non-current Operating lease liabilities
    dash_cur_lease = _find_unique_fact(
        dash["facts"],
        lambda f: f["locator"]["table"] == "CONDENSED CONSOLIDATED BALANCE SHEETS"
        and f["label"] == "Current liabilities - Operating lease liabilities"
        and f["period"]["end"] == "2026-09-30",
        "DASH Current Operating lease liabilities",
    )
    dash_nc_lease = _find_unique_fact(
        dash["facts"],
        lambda f: f["locator"]["table"] == "CONDENSED CONSOLIDATED BALANCE SHEETS"
        and f["label"] == "Non-current liabilities - Operating lease liabilities"
        and f["period"]["end"] == "2026-09-30",
        "DASH Non-current Operating lease liabilities",
    )
    assert dash_cur_lease["value"] == 104
    assert dash_nc_lease["value"] == 466
    # DASH cash flow beginning-of-period cash uses period start date (2026-01-01) as instant
    dash_beg_cash = _find_unique_fact(
        dash["facts"],
        lambda f: f["locator"]["table"] == "CONDENSED CONSOLIDATED STATEMENTS OF CASH FLOWS"
        and f["label"] == "Beginning of period"
        and f["period"]["end"] == "2026-01-01",
        "DASH Cash Flows Beginning of period instant",
    )
    assert dash_beg_cash["period"] == {"type": "instant", "start": None, "end": "2026-01-01", "span": "instant"}

    uber = three_company_snapshots["UBER"]
    assert any("[table_10]" in w for w in uber["warnings"])
    assert not any(f["locator"]["table"] == "table_10" for f in uber["facts"])
    # UBER balance sheet disambiguates current vs non-current Restricted cash and cash equivalents
    uber_nc_rcash = _find_unique_fact(
        uber["facts"],
        lambda f: f["locator"]["table"] == "CONDENSED CONSOLIDATED BALANCE SHEETS"
        and f["label"] == "Non-current assets - Restricted cash and cash equivalents"
        and f["period"]["end"] == "2025-12-31",
        "UBER Non-current Restricted cash",
    )
    assert uber_nc_rcash["value"] == 1911

    baba = three_company_snapshots["BABA"]
    assert any("0 XBRL facts extracted" in w for w in baba["warnings"])
    assert any("without explicit currency metadata" in w for w in baba["warnings"])
    assert any("[table_28]" in w for w in baba["warnings"])
    assert not any(f["locator"]["table"] == "table_28" for f in baba["facts"])
    # BABA Cash Flows ending cash 232,778 (CNY) is emitted ONCE as instant 2026-09-30 (not duplicated as 3M & 6M)
    baba_end_cash = _find_unique_fact(
        baba["facts"],
        lambda f: f["locator"]["table"] == "UNAUDITED CONDENSED CONSOLIDATED STATEMENTS OF CASH FLOWS"
        and "end of period" in f["label"].lower()
        and f["currency"] == "CNY"
        and f["period"]["end"] == "2026-09-30",
        "BABA Cash Flows ending cash 232,778 deduplicated instant",
    )
    assert baba_end_cash["value"] == 232778
    assert baba_end_cash["period"] == {"type": "instant", "start": None, "end": "2026-09-30", "span": "instant"}


# ---------------------------------------------------------------------------
# Round-3 strictness tests (items 1-10: skip whole table whenever ambiguous)
# ---------------------------------------------------------------------------


def test_r3_item1_truncated_source_skips_last_table_and_truncated_numeric_row(tmp_path: Path) -> None:
    """truncated=True skips the last table; a row ending mid-number skips its table with 0 facts."""
    # Case A: truncated JSON source with 2 tables -> Table 1 kept, Table 2 (last) skipped
    src_dir = tmp_path / "data" / "filings" / "TRNC" / "2026Q3"
    src_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "form": "8-K",
        "accession_no": "0000000001-26-000001",
        "format": "markdown",
        "truncated": True,
        "total_chars": 5000,
        "text": "\n".join(
            [
                "### Table One (USD in millions)",
                "| Metric | Three Months Ended September 30, 2026 |",
                "| --- | --- |",
                "| Revenue | 1,200 |",
                "",
                "### Table Two Truncated (USD in millions)",
                "| Metric | Three Months Ended September 30, 2026 |",
                "| --- | --- |",
                "| Revenue | 900 |",
                "| Net income | 120 |",
            ]
        ),
    }
    (src_dir / "ex99-1.json").write_text(json.dumps(payload), encoding="utf-8")

    res = _run_snapshot_cli(tmp_path, ticker="TRNC", period="2026Q3", fye_month=12)
    assert res.returncode == 0, res.stderr
    snap = json.loads((tmp_path / "data" / "actuals" / "TRNC" / "2026Q3.snapshot.json").read_text(encoding="utf-8"))
    assert len(snap["facts"]) == 1
    assert snap["facts"][0]["locator"]["table"] == "Table One (USD in millions)"
    assert not any(f["locator"]["table"] == "Table Two Truncated (USD in millions)" for f in snap["facts"])
    assert any("skipped last table" in w and "truncated" in w for w in snap["warnings"])

    # Case B: non-truncated file where a table row is cut off mid-number (no closing pipe)
    src_dir2 = tmp_path / "data" / "filings" / "TRNC2" / "2026Q3"
    src_dir2.mkdir(parents=True, exist_ok=True)
    (src_dir2 / "release.md").write_text(
        "\n".join(
            [
                "### Cut Off Row Table (USD in millions)",
                "| Metric | Three Months Ended September 30, 2025 | Three Months Ended September 30, 2026 |",
                "| --- | --- | --- |",
                "| Revenue | 1,000 | 1,200 |",
                "| Net income | 100 | 56",
            ]
        ),
        encoding="utf-8",
    )
    res2 = _run_snapshot_cli(tmp_path, ticker="TRNC2", period="2026Q3", fye_month=12)
    assert res2.returncode == 0, res2.stderr
    snap2 = json.loads((tmp_path / "data" / "actuals" / "TRNC2" / "2026Q3.snapshot.json").read_text(encoding="utf-8"))
    assert snap2["facts"] == []
    assert any("truncated" in w for w in snap2["warnings"])


def test_r3_item2_split_column_merge_strict_header_and_left_corner_footnote_distinction(tmp_path: Path) -> None:
    """Split '$'/'%' across mismatched headers skips table; '(1)' under left-corner period is -1, under Notes is footnote."""
    src_dir = tmp_path / "data" / "filings" / "SPLT" / "2026Q3"
    src_dir.mkdir(parents=True, exist_ok=True)
    (src_dir / "release.md").write_text(
        "\n".join(
            [
                "### Mismatched Prefix Split (USD in millions)",
                "| Metric | Three Months Ended September 30, 2025 | Three Months Ended September 30, 2026 |",
                "| --- | --- | --- |",
                "| Revenue | $ | 100 |",
                "",
                "### Mismatched Suffix Split (USD in millions)",
                "| Metric | Three Months Ended September 30, 2025 | Three Months Ended September 30, 2026 |",
                "| --- | --- | --- |",
                "| Operating margin | 25 | % |",
                "",
                "### Left Corner Period Negative One (USD in millions)",
                "| Three Months Ended | September 30, 2025 | September 30, 2026 | Notes |",
                "| --- | --- | --- | --- |",
                "| Net income (loss) | 100 | (1) | (1) |",
            ]
        ),
        encoding="utf-8",
    )

    res = _run_snapshot_cli(tmp_path, ticker="SPLT", period="2026Q3", fye_month=12)
    assert res.returncode == 0, res.stderr
    snap = json.loads((tmp_path / "data" / "actuals" / "SPLT" / "2026Q3.snapshot.json").read_text(encoding="utf-8"))
    facts = snap["facts"]

    assert not any(f["locator"]["table"] == "Mismatched Prefix Split (USD in millions)" for f in facts)
    assert not any(f["locator"]["table"] == "Mismatched Suffix Split (USD in millions)" for f in facts)
    assert any("Mismatched Prefix Split" in w for w in snap["warnings"])
    assert any("Mismatched Suffix Split" in w for w in snap["warnings"])

    neg_one = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "Left Corner Period Negative One (USD in millions)"
        and f["period"]["end"] == "2026-09-30",
        "Negative (1) in dated column with left-corner span",
    )
    assert neg_one["value"] == -1
    assert neg_one["period"] == {"type": "duration", "start": "2026-07-01", "end": "2026-09-30", "span": "3M"}
    # Notes column '(1)' is ignored (total only 2 facts: 2025=100, 2026=-1)
    tbl3_facts = [f for f in facts if f["locator"]["table"] == "Left Corner Period Negative One (USD in millions)"]
    assert len(tbl3_facts) == 2


def test_r3_item3_duplicate_column_dedup_compares_raw_text(tmp_path: Path) -> None:
    """Duplicate period columns with differing raw cell text ('100%' vs '100', or '100' vs '12x') skip entire table."""
    src_dir = tmp_path / "data" / "filings" / "DUPR" / "2026Q3"
    src_dir.mkdir(parents=True, exist_ok=True)
    (src_dir / "release.md").write_text(
        "\n".join(
            [
                "### Percent Vs Number Dup (USD in millions)",
                "| Metric | Three Months Ended September 30, 2026 | Three Months Ended September 30, 2026 |",
                "| --- | --- | --- |",
                "| Revenue | 100% | 100 |",
                "",
                "### Bad Cell In Dup Col (USD in millions)",
                "| Metric | Three Months Ended September 30, 2026 | Three Months Ended September 30, 2026 |",
                "| --- | --- | --- |",
                "| Revenue | 100 | 12x |",
            ]
        ),
        encoding="utf-8",
    )

    res = _run_snapshot_cli(tmp_path, ticker="DUPR", period="2026Q3", fye_month=12)
    assert res.returncode == 0, res.stderr
    snap = json.loads((tmp_path / "data" / "actuals" / "DUPR" / "2026Q3.snapshot.json").read_text(encoding="utf-8"))
    assert snap["facts"] == []
    assert any("Percent Vs Number Dup" in w and "conflicting duplicate" in w for w in snap["warnings"])
    assert any("Bad Cell In Dup Col" in w and "conflicting duplicate" in w for w in snap["warnings"])


def test_r3_item4_per_column_unit_override_no_cross_section_caption_and_consistent_inheritance(tmp_path: Path) -> None:
    """Column unit overrides title; caption stops at immediate title; consistent partial col units & title currency inherit; conflicting partial units skip."""
    src_dir = tmp_path / "data" / "filings" / "UNIT" / "2026Q3"
    src_dir.mkdir(parents=True, exist_ok=True)
    (src_dir / "release.md").write_text(
        "\n".join(
            [
                "### Column Overrides Title (USD in millions)",
                "| Metric | Three Months Ended September 30, 2025 (in thousands) | Three Months Ended September 30, 2026 (in millions) |",
                "| --- | --- | --- |",
                "| Revenue | 500,000 | 600 |",
                "",
                "## Earlier Section (USD in thousands)",
                "",
                "### Table Without Own Unit",
                "| Metric | Three Months Ended September 30, 2026 USD |",
                "| --- | --- |",
                "| Revenue | 300 |",
                "",
                "### Consistent Partial Column Unit Inherited",
                "| Metric | Three Months Ended September 30, 2025 (USD in millions) | Three Months Ended September 30, 2026 USD |",
                "| --- | --- | --- |",
                "| Revenue | 100 | 120 |",
                "",
                "### Conflicting Partial Column Units",
                "| Metric | Three Months Ended September 30, 2024 (USD in thousands) | Three Months Ended September 30, 2025 (USD in millions) | Three Months Ended September 30, 2026 USD |",
                "| --- | --- | --- | --- |",
                "| Revenue | 90,000 | 100 | 120 |",
                "",
                "### Title Currency Inherited By Omitting Column (USD in millions)",
                "| Metric | Three Months Ended September 30, 2025 USD | Three Months Ended September 30, 2026 |",
                "| --- | --- | --- |",
                "| Revenue | 700 | 850 |",
            ]
        ),
        encoding="utf-8",
    )

    res = _run_snapshot_cli(tmp_path, ticker="UNIT", period="2026Q3", fye_month=12)
    assert res.returncode == 0, res.stderr
    snap = json.loads((tmp_path / "data" / "actuals" / "UNIT" / "2026Q3.snapshot.json").read_text(encoding="utf-8"))
    facts = snap["facts"]

    f25 = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "Column Overrides Title (USD in millions)" and f["period"]["end"] == "2025-09-30",
        "Col header (in thousands) overrides title (in millions)",
    )
    f26 = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "Column Overrides Title (USD in millions)" and f["period"]["end"] == "2026-09-30",
        "Col header (in millions)",
    )
    assert f25["unit_scale"] == 1_000 and f25["value"] == 500000
    assert f26["unit_scale"] == 1_000_000 and f26["value"] == 600

    # Consistent partial column unit inherited onto 2026 column
    inh26 = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "Consistent Partial Column Unit Inherited" and f["period"]["end"] == "2026-09-30",
        "2026 col inherits consistent (in millions) unit from 2025 col",
    )
    assert inh26["unit_scale"] == 1_000_000 and inh26["value"] == 120 and inh26["currency"] == "USD"

    # Title currency inherited onto 2026 column when 2025 column repeated USD
    ccy26 = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "Title Currency Inherited By Omitting Column (USD in millions)"
        and f["period"]["end"] == "2026-09-30",
        "2026 col inherits USD from table title",
    )
    assert ccy26["value"] == 850 and ccy26["currency"] == "USD" and ccy26["unit_scale"] == 1_000_000

    assert not any(f["locator"]["table"] == "Table Without Own Unit" for f in facts)
    assert not any(f["locator"]["table"] == "Conflicting Partial Column Units" for f in facts)
    assert any("Table Without Own Unit" in w and "unit scale" in w for w in snap["warnings"])
    assert any("Conflicting Partial Column Units" in w and "unit scale" in w for w in snap["warnings"])


def test_r3_item5_except_per_share_without_share_unit_skips_only_share_row(tmp_path: Path) -> None:
    """Table with 'except per share data' skips only unscaled share rows; monetary rows use table scale and EPS uses 1."""
    src_dir = tmp_path / "data" / "filings" / "EXPS" / "2026Q3"
    src_dir.mkdir(parents=True, exist_ok=True)
    (src_dir / "release.md").write_text(
        "\n".join(
            [
                "### Operations (USD in millions, except per share data)",
                "| Metric | Three Months Ended September 30, 2026 |",
                "| --- | --- |",
                "| Revenue | 1,000 |",
                "| Weighted-average diluted shares outstanding | 250 |",
                "| Diluted EPS | 1.50 |",
            ]
        ),
        encoding="utf-8",
    )

    res = _run_snapshot_cli(tmp_path, ticker="EXPS", period="2026Q3", fye_month=12)
    assert res.returncode == 0, res.stderr
    snap = json.loads((tmp_path / "data" / "actuals" / "EXPS" / "2026Q3.snapshot.json").read_text(encoding="utf-8"))
    facts = snap["facts"]
    rev = _find_unique_fact(facts, lambda f: f["label"] == "Revenue", "Revenue emitted despite unscaled share row")
    eps = _find_unique_fact(facts, lambda f: f["label"] == "Diluted EPS", "EPS emitted with scale 1")
    assert rev["value"] == 1000 and rev["unit_scale"] == 1_000_000 and rev["currency"] == "USD"
    assert eps["value"] == pytest.approx(1.50) and eps["unit_scale"] == 1 and eps["currency"] == "USD"
    assert not any(f["value_kind"] == "shares" for f in facts)
    assert any("skipped share row" in w and "missing share unit scale" in w for w in snap["warnings"])


def test_r3_item6_currency_mixed_cols_generic_x_dollar_and_financials_row_unit_strictness(tmp_path: Path) -> None:
    """Mixed column currencies skip table; any X$ in doc makes bare '$' skip; financials row unit='CAD' skips statement without USD override."""
    # Part A: Mixed column currency + bare '$' with MX$ in prose
    src_dir = tmp_path / "data" / "filings" / "CCY3" / "2026Q3"
    src_dir.mkdir(parents=True, exist_ok=True)
    (src_dir / "release.md").write_text(
        "\n".join(
            [
                "Regional pricing was quoted at MX$18 per unit during the quarter.",
                "",
                "### Mixed Currency Columns (in millions)",
                "| Metric | Three Months Ended September 30, 2025 RMB | Three Months Ended September 30, 2026 |",
                "| --- | --- | --- |",
                "| Revenue | 100 | 120 |",
                "",
                "### Bare Dollar With MX Dollar In Doc (in millions)",
                "| Metric | Three Months Ended September 30, 2026 |",
                "| --- | --- |",
                "| Revenue | $ 400 |",
            ]
        ),
        encoding="utf-8",
    )

    res = _run_snapshot_cli(tmp_path, ticker="CCY3", period="2026Q3", fye_month=12)
    assert res.returncode == 0, res.stderr
    snap = json.loads((tmp_path / "data" / "actuals" / "CCY3" / "2026Q3.snapshot.json").read_text(encoding="utf-8"))
    assert snap["facts"] == []
    assert any("Mixed Currency Columns" in w and "mixed currency" in w for w in snap["warnings"])
    assert any("Bare Dollar With MX Dollar In Doc" in w and "ambiguous bare '$'" in w for w in snap["warnings"])

    # Part B: financials.json row with explicit unit='CAD' must NOT be overwritten by accession's USD -> skip statement
    src_dir2 = tmp_path / "data" / "filings" / "CADF" / "2026Q3"
    src_dir2.mkdir(parents=True, exist_ok=True)
    (src_dir2 / "company_facts.json").write_text(
        json.dumps(
            {
                "concepts": {
                    "Assets": {
                        "status": "ok",
                        "resolved_concept": "us-gaap:Assets",
                        "label": "Assets",
                        "facts": [
                            {
                                "val": 9000,
                                "end": "2026-09-30",
                                "form": "10-Q",
                                "filed": "2026-11-01",
                                "accession_no": "0000000099-26-000001",
                                "unit": "USD",
                            }
                        ],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    (src_dir2 / "financials.json").write_text(
        json.dumps(
            {
                "rows": [
                    {
                        "form": "10-Q",
                        "filing_date": "2026-11-01",
                        "accession_no": "0000000099-26-000001",
                        "statements": {
                            "income": [
                                {"concept": "us-gaap_Revenues", "label": "Revenues", "unit": "CAD", "2026-09-30 (Q3)": 500},
                                {"concept": "us-gaap_NetIncomeLoss", "label": "Net income", "2026-09-30 (Q3)": 50},
                            ],
                            "balance": [
                                {"concept": "us-gaap_Cash", "label": "Cash", "2026-09-30 (Q3)": 1000},
                            ],
                        },
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    res2 = _run_snapshot_cli(tmp_path, ticker="CADF", period="2026Q3", fye_month=12)
    assert res2.returncode == 0, res2.stderr
    snap2 = json.loads((tmp_path / "data" / "actuals" / "CADF" / "2026Q3.snapshot.json").read_text(encoding="utf-8"))
    # Entire income statement skipped (0 income facts); balance statement still emits Cash=1000 USD
    assert not any(f["locator"]["table"] == "income" for f in snap2["facts"])
    assert any("skipped statement 'income'" in w and "CAD" in w for w in snap2["warnings"])
    bal_cash = _find_unique_fact(
        snap2["facts"],
        lambda f: f["locator"]["table"] == "balance" and f["label"] == "Cash",
        "CADF balance Cash",
    )
    assert bal_cash["value"] == 1000 and bal_cash["currency"] == "USD"


def test_r3_item7_ytd_column_balance_sheet_section_instant_and_beginning_cash(tmp_path: Path) -> None:
    """(YTD) column resolves via fye or skips when fye unknown; Balance Sheet section forces instant; beginning row uses start date."""
    src_dir = tmp_path / "data" / "filings" / "PER3" / "2026Q3"
    src_dir.mkdir(parents=True, exist_ok=True)
    (src_dir / "release.md").write_text(
        "\n".join(
            [
                "### YTD Table (USD in millions)",
                "| Metric | 2026-09-30 (YTD) |",
                "| --- | --- |",
                "| Revenue | 3,000 |",
                "",
                "### Summary With Balance Sheet Section (USD in millions)",
                "| Metric | 2026-09-30 (Q3) |",
                "| --- | --- |",
                "| Revenue | 1,500 |",
                "| Financial Position |  |",
                "| Cash and cash equivalents | 4,200 |",
                "",
                "### Cash Flows (RMB in millions)",
                "| Metric | Nine Months Ended September 30, 2026 |",
                "| --- | --- |",
                "| Operating cash flow | 800 |",
                "| 期初现金及现金等价物 | 2,100 |",
            ]
        ),
        encoding="utf-8",
    )

    # Run 1: with fye_month=3 -> YTD resolves to 6M (2026-04-01..2026-09-30)
    res_fye3 = _run_snapshot_cli(tmp_path, ticker="PER3", period="2026Q3", fye_month=3)
    assert res_fye3.returncode == 0, res_fye3.stderr
    snap3 = json.loads((tmp_path / "data" / "actuals" / "PER3" / "2026Q3.snapshot.json").read_text(encoding="utf-8"))

    ytd_rev = _find_unique_fact(
        snap3["facts"],
        lambda f: f["locator"]["table"] == "YTD Table (USD in millions)",
        "YTD Revenue with fye=3",
    )
    assert ytd_rev["period"] == {"type": "duration", "start": "2026-04-01", "end": "2026-09-30", "span": "6M"}

    sec_bal = _find_unique_fact(
        snap3["facts"],
        lambda f: f["locator"]["table"] == "Summary With Balance Sheet Section (USD in millions)"
        and f["label"] == "Cash and cash equivalents",
        "Balance Sheet section row forced instant",
    )
    assert sec_bal["period"] == {"type": "instant", "start": None, "end": "2026-09-30", "span": "instant"}
    assert sec_bal["statement"] == "balance"

    beg_cn = _find_unique_fact(
        snap3["facts"],
        lambda f: f["locator"]["table"] == "Cash Flows (RMB in millions)" and f["label"] == "期初现金及现金等价物",
        "Chinese beginning-of-period cash instant at period start",
    )
    assert beg_cn["period"] == {"type": "instant", "start": None, "end": "2026-01-01", "span": "instant"}
    assert beg_cn["value"] == 2100 and beg_cn["currency"] == "CNY"

    # Run 2: without fye_month -> YTD Table skipped with 0 facts + warning
    out_nofye = tmp_path / "data" / "actuals" / "PER3" / "nofye.snapshot.json"
    res_no = _run_snapshot_cli(tmp_path, ticker="PER3", period="2026Q3", fye_month=None, extra_args=["--out", str(out_nofye)])
    assert res_no.returncode == 0, res_no.stderr
    snap_no = json.loads(out_nofye.read_text(encoding="utf-8"))
    assert not any(f["locator"]["table"] == "YTD Table (USD in millions)" for f in snap_no["facts"])
    assert any("YTD Table" in w and "fiscal_year_end_month" in w for w in snap_no["warnings"])


def test_r3_item8_count_keywords_and_ambiguous_mixed_table_skipped(tmp_path: Path) -> None:
    """Generic count labels stay count with currency=None; mixed table with indistinguishable row or '$' on count skips table."""
    src_dir = tmp_path / "data" / "filings" / "CNT3" / "2026Q3"
    src_dir.mkdir(parents=True, exist_ok=True)
    (src_dir / "release.md").write_text(
        "\n".join(
            [
                "### Operating Highlights (RMB in millions)",
                "| Metric | Three Months Ended September 30, 2026 |",
                "| --- | --- |",
                "| Number of customers | 85 |",
                "| Active users | 120 |",
                "| 员工人数 | 12 |",
                "| Revenue | 5,000 |",
                "",
                "### Ambiguous Mixed Metrics (USD in millions)",
                "| Metric | Three Months Ended September 30, 2026 |",
                "| --- | --- |",
                "| Active users | 120 |",
                "| Platform volume index | 450 |",
                "",
                "### Count With Dollar Symbol (USD in millions)",
                "| Metric | Three Months Ended September 30, 2026 |",
                "| --- | --- |",
                "| Active customers | $ 50 |",
            ]
        ),
        encoding="utf-8",
    )

    res = _run_snapshot_cli(tmp_path, ticker="CNT3", period="2026Q3", fye_month=12)
    assert res.returncode == 0, res.stderr
    snap = json.loads((tmp_path / "data" / "actuals" / "CNT3" / "2026Q3.snapshot.json").read_text(encoding="utf-8"))
    facts = snap["facts"]

    for lbl, expected in (("Number of customers", 85), ("Active users", 120), ("员工人数", 12)):
        cf = _find_unique_fact(
            facts,
            lambda f, lbl=lbl: f["locator"]["table"] == "Operating Highlights (RMB in millions)" and f["label"] == lbl,
            f"Count row {lbl}",
        )
        assert cf["value"] == expected
        assert cf["value_kind"] == "count"
        assert cf["currency"] is None

    rev = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "Operating Highlights (RMB in millions)" and f["label"] == "Revenue",
        "Revenue in mixed highlights",
    )
    assert rev["value"] == 5000 and rev["value_kind"] == "money" and rev["currency"] == "CNY"

    assert not any(f["locator"]["table"] == "Ambiguous Mixed Metrics (USD in millions)" for f in facts)
    assert not any(f["locator"]["table"] == "Count With Dollar Symbol (USD in millions)" for f in facts)
    assert any("Ambiguous Mixed Metrics" in w and "distinguished" in w for w in snap["warnings"])
    assert any("Count With Dollar Symbol" in w and "ambiguous count row" in w for w in snap["warnings"])


def test_r3_item9_html_sup_sub_footnotes_excluded_from_numbers(tmp_path: Path) -> None:
    """HTML <sup> and <sub> footnote tags inside table cells are never concatenated into numeric values."""
    src_dir = tmp_path / "data" / "filings" / "HTML" / "2026Q3"
    src_dir.mkdir(parents=True, exist_ok=True)
    (src_dir / "release.html").write_text(
        """<html><body>
        <h3>Quarterly Financial Summary (USD in millions)</h3>
        <table>
          <tr><th>Metric</th><th>Three Months Ended September 30, 2026</th></tr>
          <tr><td>Revenue<sup>(1)</sup></td><td>1,234<sup>1</sup></td></tr>
          <tr><td>Operating income</td><td>567<sub>(2)</sub></td></tr>
          <tr><td>Operating margin</td><td>12.5<sup>(3)</sup>%</td></tr>
        </table>
        </body></html>""",
        encoding="utf-8",
    )

    res = _run_snapshot_cli(tmp_path, ticker="HTML", period="2026Q3", fye_month=12)
    assert res.returncode == 0, res.stderr
    snap = json.loads((tmp_path / "data" / "actuals" / "HTML" / "2026Q3.snapshot.json").read_text(encoding="utf-8"))
    facts = snap["facts"]

    rev = _find_unique_fact(facts, lambda f: f["label"] == "Revenue", "HTML Revenue without sup")
    assert rev["value"] == 1234 and rev["currency"] == "USD" and rev["unit_scale"] == 1_000_000
    oi = _find_unique_fact(facts, lambda f: f["label"] == "Operating income", "HTML OI without sub")
    assert oi["value"] == 567
    margin = _find_unique_fact(facts, lambda f: f["label"] == "Operating margin", "HTML margin without sup")
    assert margin["value"] == pytest.approx(12.5) and margin["value_kind"] == "percent"


def test_r3_item10_duplicate_row_labels_disambiguated_by_section_or_row_skipped(tmp_path: Path) -> None:
    """Same label in different sections gets '<section> - <label>'; indistinguishable duplicate rows are skipped while other rows emit."""
    src_dir = tmp_path / "data" / "filings" / "DUPL" / "2026Q3"
    src_dir.mkdir(parents=True, exist_ok=True)
    (src_dir / "release.md").write_text(
        "\n".join(
            [
                "### Disambiguated Balance Sheet (USD in millions)",
                "| Line item | As of September 30, 2026 |",
                "| --- | --- |",
                "| Current assets: |  |",
                "| Other assets | 150 |",
                "| Non-current assets: |  |",
                "| Other assets | 450 |",
                "",
                "### Indistinguishable Duplicate Rows (USD in millions)",
                "| Line item | Three Months Ended September 30, 2026 |",
                "| --- | --- |",
                "| Revenue | 1,000 |",
                "| Other expenses | 30 |",
                "| Other expenses | 70 |",
            ]
        ),
        encoding="utf-8",
    )

    res = _run_snapshot_cli(tmp_path, ticker="DUPL", period="2026Q3", fye_month=12)
    assert res.returncode == 0, res.stderr
    snap = json.loads((tmp_path / "data" / "actuals" / "DUPL" / "2026Q3.snapshot.json").read_text(encoding="utf-8"))
    facts = snap["facts"]

    cur_oa = _find_unique_fact(facts, lambda f: f["label"] == "Current assets - Other assets", "Current Other assets")
    nc_oa = _find_unique_fact(facts, lambda f: f["label"] == "Non-current assets - Other assets", "Non-current Other assets")
    assert cur_oa["value"] == 150 and nc_oa["value"] == 450
    assert cur_oa["period"]["span"] == "instant"

    # Revenue in the second table still emits; only the 2 indistinguishable "Other expenses" rows are skipped
    rev = _find_unique_fact(
        facts,
        lambda f: f["locator"]["table"] == "Indistinguishable Duplicate Rows (USD in millions)" and f["label"] == "Revenue",
        "Revenue kept when duplicate rows skipped",
    )
    assert rev["value"] == 1000
    assert not any(f["label"] == "Other expenses" for f in facts)
    assert any("Indistinguishable Duplicate Rows" in w and "skipped 2 duplicate indistinguishable" in w for w in snap["warnings"])


# ---------------------------------------------------------------------------
# Round-4 tests (US$ + bare '$', financial condition, opening/closing cash, monetary guard)
# ---------------------------------------------------------------------------


def test_r4_us_dollar_and_bare_dollar_compatible_and_financial_condition_balance_sheet(tmp_path: Path) -> None:
    """US$ in prose does not make bare '$' ambiguous; Statements of Financial Condition & 财务状况表 are instant balance sheets."""
    src_dir = tmp_path / "data" / "filings" / "USD4" / "2026Q3"
    src_dir.mkdir(parents=True, exist_ok=True)
    (src_dir / "release.md").write_text(
        "\n".join(
            [
                "The company raised US$500 million in senior notes during the quarter.",
                "",
                "### Statements of Financial Condition (in millions)",
                "| Metric | 2026-09-30 (Q3) |",
                "| --- | --- |",
                "| Total assets | $ 8,500 |",
                "",
                "### 合并财务状况表（人民币百万元）",
                "| 项目 | 2026年9月30日（Q3） |",
                "| --- | --- |",
                "| 资产总计 | 12,300 |",
            ]
        ),
        encoding="utf-8",
    )

    res = _run_snapshot_cli(tmp_path, ticker="USD4", period="2026Q3", fye_month=12)
    assert res.returncode == 0, res.stderr
    snap = json.loads((tmp_path / "data" / "actuals" / "USD4" / "2026Q3.snapshot.json").read_text(encoding="utf-8"))
    facts = snap["facts"]

    f_en = _find_unique_fact(facts, lambda f: f["label"] == "Total assets", "Financial Condition Total assets")
    assert f_en["value"] == 8500 and f_en["currency"] == "USD" and f_en["statement"] == "balance"
    assert f_en["period"] == {"type": "instant", "start": None, "end": "2026-09-30", "span": "instant"}

    f_cn = _find_unique_fact(facts, lambda f: f["label"] == "资产总计", "财务状况表 资产总计")
    assert f_cn["value"] == 12300 and f_cn["currency"] == "CNY" and f_cn["statement"] == "balance"
    assert f_cn["period"] == {"type": "instant", "start": None, "end": "2026-09-30", "span": "instant"}


def test_r4_opening_year_vs_period_change_guard_and_ending_cash_dedup(tmp_path: Path) -> None:
    """beginning of year uses fiscal year start; beginning of period uses period start; change rows keep duration; ending cash is deduplicated instant."""
    src_dir = tmp_path / "data" / "filings" / "CASH4" / "FY2027Q2"
    src_dir.mkdir(parents=True, exist_ok=True)
    (src_dir / "release.md").write_text(
        "\n".join(
            [
                "### Cash Flows Summary (RMB in millions)",
                "| Metric | Three Months Ended September 30, 2026 | Six Months Ended September 30, 2026 |",
                "| --- | --- | --- |",
                "| Cash at beginning of fiscal year | 10,000 | 10,000 |",
                "| 年初现金余额 | 10,000 | 10,000 |",
                "| Cash at beginning of period | 11,500 | 10,000 |",
                "| Increase from beginning of period | 1,200 | 2,700 |",
                "| 较期初增长 | 1,200 | 2,700 |",
                "| Cash at end of period | 12,700 | 12,700 |",
                "| 期末现金余额 | 12,700 | 12,700 |",
            ]
        ),
        encoding="utf-8",
    )

    res = _run_snapshot_cli(tmp_path, ticker="CASH4", period="FY2027Q2", fye_month=3)
    assert res.returncode == 0, res.stderr
    snap = json.loads((tmp_path / "data" / "actuals" / "CASH4" / "FY2027Q2.snapshot.json").read_text(encoding="utf-8"))
    facts = snap["facts"]

    # beginning of fiscal year / 年初 -> fiscal year start 2026-04-01 (deduplicated across 3M & 6M cols)
    f_fy_en = _find_unique_fact(facts, lambda f: f["label"] == "Cash at beginning of fiscal year", "beginning of fiscal year")
    assert f_fy_en["period"] == {"type": "instant", "start": None, "end": "2026-04-01", "span": "instant"}
    f_fy_cn = _find_unique_fact(facts, lambda f: f["label"] == "年初现金余额", "年初现金余额")
    assert f_fy_cn["period"] == {"type": "instant", "start": None, "end": "2026-04-01", "span": "instant"}

    # beginning of period -> 2026-07-01 (from 3M col) and 2026-04-01 (from 6M col)
    f_bp_3m = _find_unique_fact(
        facts,
        lambda f: f["label"] == "Cash at beginning of period" and f["period"]["end"] == "2026-07-01",
        "beginning of 3M period",
    )
    f_bp_6m = _find_unique_fact(
        facts,
        lambda f: f["label"] == "Cash at beginning of period" and f["period"]["end"] == "2026-04-01",
        "beginning of 6M period",
    )
    assert f_bp_3m["value"] == 11500 and f_bp_3m["period"]["span"] == "instant"
    assert f_bp_6m["value"] == 10000 and f_bp_6m["period"]["span"] == "instant"

    # Change/delta rows keep duration (NOT instant!)
    f_inc_en = _find_unique_fact(
        facts,
        lambda f: f["label"] == "Increase from beginning of period" and f["period"]["span"] == "3M",
        "Increase from beginning of period keeps 3M duration",
    )
    assert f_inc_en["value"] == 1200 and f_inc_en["period"] == {"type": "duration", "start": "2026-07-01", "end": "2026-09-30", "span": "3M"}
    f_inc_cn = _find_unique_fact(
        facts,
        lambda f: f["label"] == "较期初增长" and f["period"]["span"] == "6M",
        "较期初增长 keeps 6M duration",
    )
    assert f_inc_cn["value"] == 2700 and f_inc_cn["period"] == {"type": "duration", "start": "2026-04-01", "end": "2026-09-30", "span": "6M"}

    # Ending cash deduplicated across 3M & 6M into a single instant 2026-09-30 fact
    f_end_en = _find_unique_fact(facts, lambda f: f["label"] == "Cash at end of period", "Cash at end of period deduplicated")
    assert f_end_en["value"] == 12700 and f_end_en["period"] == {"type": "instant", "start": None, "end": "2026-09-30", "span": "instant"}
    f_end_cn = _find_unique_fact(facts, lambda f: f["label"] == "期末现金余额", "期末现金余额 deduplicated")
    assert f_end_cn["value"] == 12700 and f_end_cn["period"] == {"type": "instant", "start": None, "end": "2026-09-30", "span": "instant"}


def test_r4_count_words_with_monetary_words_classified_as_money(tmp_path: Path) -> None:
    """Labels mixing count words with monetary terms (sales/revenue/fee/GMV/收入/费/额/销售) are classified as money, not count."""
    src_dir = tmp_path / "data" / "filings" / "MON4" / "2026Q3"
    src_dir.mkdir(parents=True, exist_ok=True)
    (src_dir / "release.md").write_text(
        "\n".join(
            [
                "### Operating Highlights (RMB in millions)",
                "| Metric | Three Months Ended September 30, 2026 |",
                "| --- | --- |",
                "| Active users | 120 |",
                "| Active user sales | 4,500 |",
                "| Customer fee | 320 |",
                "| Order GMV | 18,000 |",
                "| 客户费 | 210 |",
                "| 订单额 | 9,800 |",
                "| 会员销售额 | 3,400 |",
            ]
        ),
        encoding="utf-8",
    )

    res = _run_snapshot_cli(tmp_path, ticker="MON4", period="2026Q3", fye_month=12)
    assert res.returncode == 0, res.stderr
    snap = json.loads((tmp_path / "data" / "actuals" / "MON4" / "2026Q3.snapshot.json").read_text(encoding="utf-8"))
    facts = snap["facts"]

    f_cnt = _find_unique_fact(facts, lambda f: f["label"] == "Active users", "Active users count")
    assert f_cnt["value_kind"] == "count" and f_cnt["currency"] is None

    for lbl, exp in (
        ("Active user sales", 4500),
        ("Customer fee", 320),
        ("Order GMV", 18000),
        ("客户费", 210),
        ("订单额", 9800),
        ("会员销售额", 3400),
    ):
        fm = _find_unique_fact(facts, lambda f, lbl=lbl: f["label"] == lbl, f"Monetary row {lbl}")
        assert fm["value"] == exp
        assert fm["value_kind"] == "money"
        assert fm["currency"] == "CNY"


# ---------------------------------------------------------------------------
# Round-5 targeted fixes (count suffix priority, weighted-avg shares, balance variants)
# ---------------------------------------------------------------------------


def test_r5_item1_explicit_count_suffix_and_number_of_override_monetary_chars(tmp_path: Path) -> None:
    """Labels ending in 数/人数/数量/户数/家数 or containing 'number of'/'count of' stay count even with 费/额."""
    src_dir = tmp_path / "data" / "filings" / "CNT5" / "2026Q3"
    src_dir.mkdir(parents=True, exist_ok=True)
    (src_dir / "release.md").write_text(
        "\n".join(
            [
                "### Operating Highlights (RMB in millions)",
                "| Metric | Three Months Ended September 30, 2026 |",
                "| --- | --- |",
                "| 付费会员数 | 58 |",
                "| 高额户数 | 12 |",
                "| 活跃门店家数 | 4.5 |",
                "| Number of fee-paying subscribers | 58 |",
                "| Count of revenue-generating accounts | 21 |",
                "| 服务费 | 950 |",
                "| 收费 | 320 |",
            ]
        ),
        encoding="utf-8",
    )

    res = _run_snapshot_cli(tmp_path, ticker="CNT5", period="2026Q3", fye_month=12)
    assert res.returncode == 0, res.stderr
    snap = json.loads((tmp_path / "data" / "actuals" / "CNT5" / "2026Q3.snapshot.json").read_text(encoding="utf-8"))
    facts = snap["facts"]

    for lbl, exp in (
        ("付费会员数", 58),
        ("高额户数", 12),
        ("活跃门店家数", 4.5),
        ("Number of fee-paying subscribers", 58),
        ("Count of revenue-generating accounts", 21),
    ):
        fc = _find_unique_fact(facts, lambda f, lbl=lbl: f["label"] == lbl, f"Priority count row {lbl}")
        assert fc["value"] == pytest.approx(exp)
        assert fc["value_kind"] == "count"
        assert fc["currency"] is None

    for lbl, exp in (("服务费", 950), ("收费", 320)):
        fm = _find_unique_fact(facts, lambda f, lbl=lbl: f["label"] == lbl, f"Monetary fee row {lbl}")
        assert fm["value"] == exp
        assert fm["value_kind"] == "money"
        assert fm["currency"] == "CNY"


def test_r5_item2_weighted_average_ordinary_shares_and_ads_not_per_share(tmp_path: Path) -> None:
    """Weighted average ordinary shares / ADS / 加权平均股 rows are classified as shares (never per_share); unscaled ones skip row while EPS emits."""
    src_dir = tmp_path / "data" / "filings" / "SHR5" / "2026Q1"
    src_dir.mkdir(parents=True, exist_ok=True)
    (src_dir / "release.md").write_text(
        "\n".join(
            [
                "### Condensed Consolidated Statements of Operations (RMB in thousands, except per share data)",
                "| Metric | Three Months Ended March 31, 2026 |",
                "| --- | --- |",
                "| Net revenues | 18,500,000 |",
                "| Basic net income per ordinary share | 0.42 |",
                "| Weighted average number of ordinary shares used in computing net income per ordinary share — basic | 3,275,963,218 |",
                "| Weighted-average ADSs — diluted | 1,091,987,739 |",
                "| 加权平均普通股 | 3,275,963,218 |",
                "",
                "### EPS Schedule With Declared Share Scale (RMB in millions, except per share data)",
                "| Metric | Three Months Ended March 31, 2026 |",
                "| --- | --- |",
                "| Weighted average number of ordinary shares (million shares) | 3,276 |",
                "| Basic net income per ordinary share | 0.42 |",
            ]
        ),
        encoding="utf-8",
    )

    res = _run_snapshot_cli(tmp_path, ticker="SHR5", period="2026Q1", fye_month=12)
    assert res.returncode == 0, res.stderr
    snap = json.loads((tmp_path / "data" / "actuals" / "SHR5" / "2026Q1.snapshot.json").read_text(encoding="utf-8"))
    facts = snap["facts"]

    # Table 1: all 3 unscaled weighted-average share rows skipped as shares (never misclassified as per_share), while Revenue & EPS emit
    t1_facts = [f for f in facts if "Condensed Consolidated Statements of Operations" in (f["locator"]["table"] or "")]
    assert len(t1_facts) == 2
    t1_rev = _find_unique_fact(t1_facts, lambda f: f["label"] == "Net revenues", "Table 1 Revenue")
    t1_eps = _find_unique_fact(t1_facts, lambda f: f["label"] == "Basic net income per ordinary share", "Table 1 EPS")
    assert t1_rev["value"] == 18500000 and t1_rev["unit_scale"] == 1_000 and t1_rev["currency"] == "CNY"
    assert t1_eps["value"] == pytest.approx(0.42) and t1_eps["value_kind"] == "per_share" and t1_eps["unit_scale"] == 1
    assert sum(1 for w in snap["warnings"] if "skipped share row" in w) == 3

    # Table 2: weighted-average ordinary shares WITH declared (million shares) emits as shares
    t2_sh = _find_unique_fact(
        facts,
        lambda f: f["label"] == "Weighted average number of ordinary shares (million shares)",
        "Table 2 scaled weighted-avg ordinary shares",
    )
    assert t2_sh["value"] == 3276 and t2_sh["value_kind"] == "shares" and t2_sh["unit_scale"] == 1_000_000 and t2_sh["currency"] is None


def test_r5_item3_beginning_ending_balance_and_comma_variants(tmp_path: Path) -> None:
    """Beginning/Ending balance, Balance at beginning/end, Cash ..., beginning/end, and 期初/期末余额 resolve to instant."""
    src_dir = tmp_path / "data" / "filings" / "BAL5" / "2026Q2"
    src_dir.mkdir(parents=True, exist_ok=True)
    (src_dir / "release.md").write_text(
        "\n".join(
            [
                "### Cash Flows Table A (RMB in thousands)",
                "| Metric | Six Months Ended June 30, 2026 |",
                "| --- | --- |",
                "| Beginning balance | 312,651 |",
                "| Ending balance | 307,528 |",
                "| Balance at beginning of period | 312,651 |",
                "| Balance at end of period | 307,528 |",
                "| Cash and cash equivalents, beginning of period | 312,651 |",
                "| Cash and cash equivalents, end of period | 307,528 |",
                "| 期初余额 | 312,651 |",
                "| 期末余额 | 307,528 |",
                "",
                "### Cash Flows Table B (RMB in thousands)",
                "| Metric | Three Months Ended September 30, 2026 |",
                "| --- | --- |",
                "| Balance at beginning of year | 312,651 |",
                "| Balance at end of year | 305,000 |",
            ]
        ),
        encoding="utf-8",
    )

    res = _run_snapshot_cli(tmp_path, ticker="BAL5", period="2026Q2", fye_month=12)
    assert res.returncode == 0, res.stderr
    snap = json.loads((tmp_path / "data" / "actuals" / "BAL5" / "2026Q2.snapshot.json").read_text(encoding="utf-8"))
    facts = snap["facts"]

    for lbl in (
        "Beginning balance",
        "Balance at beginning of period",
        "Cash and cash equivalents, beginning of period",
        "期初余额",
    ):
        fb = _find_unique_fact(facts, lambda f, lbl=lbl: f["label"] == lbl, f"Opening instant {lbl}")
        assert fb["value"] == 312651
        assert fb["period"] == {"type": "instant", "start": None, "end": "2026-01-01", "span": "instant"}

    for lbl in (
        "Ending balance",
        "Balance at end of period",
        "Cash and cash equivalents, end of period",
        "期末余额",
    ):
        fe = _find_unique_fact(facts, lambda f, lbl=lbl: f["label"] == lbl, f"Closing instant {lbl}")
        assert fe["value"] == 307528
        assert fe["period"] == {"type": "instant", "start": None, "end": "2026-06-30", "span": "instant"}

    f_by = _find_unique_fact(facts, lambda f: f["label"] == "Balance at beginning of year", "Balance at beginning of year")
    assert f_by["period"] == {"type": "instant", "start": None, "end": "2026-01-01", "span": "instant"}
    f_ey = _find_unique_fact(facts, lambda f: f["label"] == "Balance at end of year", "Balance at end of year")
    assert f_ey["period"] == {"type": "instant", "start": None, "end": "2026-09-30", "span": "instant"}


def test_deterministic_repeated_runs(tmp_path: Path) -> None:
    """Running snapshot twice on identical inputs produces byte-for-byte identical JSON."""
    _stage_markdown_fixture_workspace(tmp_path, "DASH", "2026Q3")
    out1 = tmp_path / "data" / "actuals" / "DASH" / "run1.snapshot.json"
    out2 = tmp_path / "data" / "actuals" / "DASH" / "run2.snapshot.json"

    r1 = _run_snapshot_cli(tmp_path, ticker="DASH", period="2026Q3", fye_month=12, extra_args=["--out", str(out1)])
    r2 = _run_snapshot_cli(tmp_path, ticker="DASH", period="2026Q3", fye_month=12, extra_args=["--out", str(out2)])
    assert r1.returncode == 0 and r2.returncode == 0
    assert out1.read_bytes() == out2.read_bytes()


def test_missing_sources_exits_nonzero(tmp_path: Path) -> None:
    """When no disclosure files exist, snapshot exits non-zero without writing a snapshot."""
    res = _run_snapshot_cli(tmp_path, ticker="NONE", period="2026Q3", fye_month=12)
    assert res.returncode != 0
    assert not (tmp_path / "data" / "actuals" / "NONE" / "2026Q3.snapshot.json").exists()


def test_script_is_profile_neutral_and_has_no_hardcoded_companies_or_company_jargon() -> None:
    """Script reads files only: no hardcoded company names/tickers/company jargon, no profile/capability/vendor references."""
    src = SCRIPT_PATH.read_text(encoding="utf-8")
    forbidden_tokens = [
        "src.dalton.profile",
        "src.dalton.capabilities",
        "dalton_cnhk",
        "dalton_sec",
        "researchdata_bridge",
        "DoorDash",
        "Alibaba",
        "Deliveroo",
        "Instacart",
        "Ant Group",
        "88VIP",
        "mapc",
    ]
    for tok in forbidden_tokens:
        assert tok.lower() not in src.lower(), f"Forbidden token {tok!r} found in {SCRIPT_PATH.name}"
    for ticker in ("DASH", "UBER", "BABA", "MSFT", "AAPL", "GOOGL", "NVDA"):
        assert not re.search(rf"\b{ticker}\b", src), f"Hardcoded ticker {ticker!r} found in {SCRIPT_PATH.name}"
