"""Unit & offline end-to-end tests for P2 step 4: `plan`, `verify`, `status`, and `model_edit.py` source_notes merge.

Exercises the full offline pipeline (`snapshot -> map -> plan -> real model_edit.py apply -> verify -> status`)
across DASH (3Q26, USD, unit inference + Q3=9M-6M cash flow derivation), UBER (4Q25, USD, Q4=FY-9M derivation),
and BABA (2QFY27, March FYE, RMB, opposite-sign costs + fraction ratio fill), plus edge cases:
- Only `status: confirmed` rows with non-empty `sources` are used.
- Same existing value skipped; different existing value preserved and reported under `与模型现有值不同`.
- Currency mismatch never written and reported under `币种不同`.
- Percent storage (`fraction` vs `points`).
- Non-flow rows (EPS, weighted-avg shares, ratios, averages, dedup KPIs) never write derived values and attach reference numbers.
- Flow cumulative subtraction (`Q2=6M-Q1`, `Q3=9M-6M`, `Q4=FY-9M`, `H2=FY-H1`) and model-actuals fallback (`减数取自模型已有实际值`).
- Existing analyst notes preserved in Notes column while full citation still goes into `source_notes`.
- Non-text/formula period header left untouched with report notice.
- `model_edit.py` merges top-level `source_notes` into `coord_map["source_notes"]` without writing extra cells.
- `verify` is advisory-only (never errors, never mutates workbook).
- `status` reads `--model` or `data/models.json`, matches header period axis, and validates against `models.schema.json`.
- Missing snapshots degrade gracefully to manual path (exit 0).
- Idempotent reruns produce byte-for-byte identical plans.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any
from unittest.mock import create_autospec
import zipfile

from lxml import etree
import openpyxl
import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DIR = REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-model" / "scripts"
AUTOFILL_SCRIPT = SCRIPTS_DIR / "model_actuals_autofill.py"
EDIT_SCRIPT = SCRIPTS_DIR / "model_edit.py"
FIXTURES_ROOT = REPO_ROOT / "tests" / "fixtures" / "dalton" / "modeling_p2"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import model_actuals_autofill  # noqa: E402
import model_fingerprint  # noqa: E402
from src.dalton.knowledge.validate import validate_schema  # noqa: E402


# ---------------------------------------------------------------------------
# Expected cell-by-cell values for the three offline company models
# ---------------------------------------------------------------------------

EXPECTED_CELLS: dict[str, dict[str, Any]] = {
    "DASH": {
        "G2": "3Q26",
        "G4": 4616.0,   # Revenue (8-K direct)
        "G5": 2171.0,   # Cost of revenue (10-Q XBRL direct)
        "G6": 134.0,    # D&A related to cost of revenue (8-K direct)
        "G8": 499.0,    # Research and development (10-Q XBRL direct)
        "G9": 765.0,    # Sales and marketing (10-Q XBRL direct)
        "G10": 426.0,   # General and administrative (10-Q XBRL direct)
        "G16": 5053.0,  # Cash and cash equivalents (10-Q XBRL instant)
        "G21": 994.0,   # Operating Cash Flow (10-Q XBRL derived Q3 = 9M - 6M: 2,532 - 1,538)
        "G22": 787.0,   # Free Cash Flow (8-K direct)
    },
    "UBER": {
        "F2": "4Q25",
        "F4": 14366.0,   # Revenue (10-K XBRL derived Q4 = FY - 9M: 52,017 - 37,651)
        "F5": 8681.0,    # Cost of revenue (8-K direct)
        "F6": 885.0,     # Research and development (10-K XBRL derived Q4 = FY - 9M: 3,402 - 2,517)
        "F7": 1354.0,    # Sales and marketing (8-K direct)
        "F8": 732.0,     # General and administrative (8-K direct)
        "F10": 296.0,    # Net Income Attributable to Stockholders (10-K XBRL derived Q4 = FY - 9M: 10,053 - 9,757)
        "F11": 0.14,     # Diluted EPS (8-K direct, per_share)
        "F21": 2883.0,   # Net cash provided by operating activities (10-K XBRL derived Q4 = FY - 9M: 10,099 - 7,216)
        "F22": -75.0,    # Purchases of property and equipment (8-K direct)
        "F23": -1614.0,  # Net cash used in investing activities (8-K direct)
        "F24": -3118.0,  # Net cash used in financing activities (8-K direct)
    },
    "BABA": {
        "G2": "2QFY27",
        "G4": 271519.0,   # Revenue (6-K direct, RMB MM)
        "G5": 168476.0,   # Cost of revenue (sign=-1, disclosed -168,476)
        "G6": 22632.0,    # Product development expenses (sign=-1)
        "G7": 41341.0,    # Sales and marketing expenses (sign=-1)
        "G8": 10097.0,    # General and administrative expenses (sign=-1)
        "G11": 64420.0,   # Net Income (6-K direct)
        "G12": 0.12,      # Adjusted EBITA margin (ratio fill -> decimal fraction 0.12, NOT 12.0)
        "G16": 192143.0,  # Cash and cash equivalents (6-K instant)
        "G17": 242415.0,  # Goodwill (6-K instant)
        "G18": 338907.0,  # Property and equipment, net (6-K instant)
        "G24": 15690.0,   # Operating Cash Flow (6-K direct)
        "G25": -19831.0,  # Investing Cash Flow (6-K direct)
    },
}


# ---------------------------------------------------------------------------
# Helpers: XML cached-value injection, CLI runners, pre-earnings model builders
# ---------------------------------------------------------------------------


def _inject_cached_values(xlsx_path: Path, values: dict[str, dict[str, tuple[str | None, str]]]) -> None:
    """Populate cached ``<v>`` values on formula cells so offline fingerprint/verify reads them."""
    sml = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    with zipfile.ZipFile(xlsx_path, "r") as zin:
        infos = zin.infolist()
        payload = {i.filename: zin.read(i.filename) for i in infos}
    wb_root = etree.fromstring(payload["xl/workbook.xml"], parser)
    rels_root = etree.fromstring(payload["xl/_rels/workbook.xml.rels"], parser)
    rid_to_target = {r.get("Id"): r.get("Target") for r in rels_root}
    for sh in wb_root.iter(f"{{{sml}}}sheet"):
        name = sh.get("name")
        if name not in values:
            continue
        rid = sh.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id")
        target = (rid_to_target.get(rid, "") or "").lstrip("/")
        part = target if target.startswith("xl/") else f"xl/{target}"
        root = etree.fromstring(payload[part], parser)
        cell_map = values[name]
        for c_el in root.iter(f"{{{sml}}}c"):
            ref = (c_el.get("r") or "").upper()
            if ref in cell_map:
                ctype, cval = cell_map[ref]
                if ctype is not None:
                    c_el.set("t", ctype)
                elif "t" in c_el.attrib:
                    del c_el.attrib["t"]
                v_el = c_el.find(f"{{{sml}}}v")
                if v_el is None:
                    v_el = etree.SubElement(c_el, f"{{{sml}}}v")
                v_el.text = cval
        payload[part] = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
    with zipfile.ZipFile(xlsx_path, "w") as zout:
        for info in infos:
            zout.writestr(info, payload[info.filename], compress_type=info.compress_type)


def _stage_and_build_snapshot(workspace_dir: Path, ticker: str, period: str, fye_month: int) -> Path:
    dst = workspace_dir / "data" / "filings" / ticker / period
    dst.mkdir(parents=True, exist_ok=True)
    src_dir = FIXTURES_ROOT / ticker
    for name in ("company_facts.json", "financials.json", "filings.json", "ex99-1.markdown.json"):
        src_file = src_dir / name
        if src_file.is_file():
            shutil.copy2(src_file, dst / name)
    res = subprocess.run(
        [
            sys.executable,
            str(AUTOFILL_SCRIPT),
            "snapshot",
            "--workspace-dir",
            str(workspace_dir),
            "--ticker",
            ticker,
            "--period",
            period,
            "--fiscal-year-end-month",
            str(fye_month),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"snapshot failed for {ticker}: {res.stderr}"
    snap_path = workspace_dir / "data" / "actuals" / ticker / f"{period}.snapshot.json"
    assert snap_path.is_file()
    return snap_path


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(AUTOFILL_SCRIPT), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _run_model_edit_apply(
    *,
    workspace_dir: Path,
    ticker: str,
    baseline: Path,
    plan_path: Path,
    out_path: Path,
    coord_map_out: Path,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(EDIT_SCRIPT),
            "apply",
            "--baseline",
            str(baseline),
            "--ticker",
            ticker,
            "--plan",
            str(plan_path),
            "--out",
            str(out_path),
            "--workspace-dir",
            str(workspace_dir),
            "--coord-map-out",
            str(coord_map_out),
            "--skip-recalc",
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def _build_small_model(
    path: Path,
    *,
    sheet_name: str,
    a1_text: str,
    period_headers: list[str],
    sections: list[tuple[str, list[dict[str, Any]]]],
    header_formulas: dict[str, str] | None = None,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = sheet_name
    ws["A1"] = a1_text

    start_col = 3
    notes_col = start_col + len(period_headers)
    cached_inject: dict[str, tuple[str | None, str]] = {}

    for idx, hdr in enumerate(period_headers):
        col_i = start_col + idx
        col_l = openpyxl.utils.get_column_letter(col_i)
        if header_formulas and hdr in header_formulas:
            ws.cell(2, col_i, header_formulas[hdr])
            cached_inject[f"{col_l}2"] = ("str", hdr)
        else:
            ws.cell(2, col_i, hdr)
    ws.cell(2, notes_col, "Notes")

    cur_row = 3
    for sec_title, row_specs in sections:
        ws.cell(cur_row, 1, sec_title)
        cur_row += 1
        for spec in row_specs:
            ws.cell(cur_row, 1, spec["label"])
            num_fmt = spec.get("num_fmt")
            vals = spec.get("values") or {}
            formulas = spec.get("formulas") or {}
            for idx, hdr in enumerate(period_headers):
                c_idx = start_col + idx
                col_l = openpyxl.utils.get_column_letter(c_idx)
                cell = ws.cell(cur_row, c_idx)
                if hdr in formulas:
                    cell.value = formulas[hdr].format(col=col_l, row=cur_row)
                    if hdr in vals and vals[hdr] is not None:
                        cached_inject[f"{col_l}{cur_row}"] = (None, str(vals[hdr]))
                elif hdr in vals and vals[hdr] is not None:
                    cell.value = vals[hdr]
                if num_fmt:
                    cell.number_format = num_fmt
            if spec.get("row_note"):
                ws.cell(cur_row, notes_col, spec["row_note"])
            cur_row += 1
        cur_row += 1

    cl = wb.create_sheet("README & Changelog")
    cl["A1"] = "Version"
    cl["A2"] = "v01"

    wb.save(path)
    wb.close()
    if cached_inject:
        _inject_cached_values(path, {sheet_name: cached_inject})
    return path


def _build_dash_pre_3q26_model(path: Path) -> Path:
    """DASH model before 3Q26 earnings: 3Q25..2Q26 actuals, 3Q26E & 4Q26E forecast, NO unit text in A1..J4."""
    headers = ["3Q25", "4Q25", "1Q26", "2Q26", "3Q26E", "4Q26E"]
    sections: list[tuple[str, list[dict[str, Any]]]] = [
        (
            "Income Statement",
            [
                {
                    "label": "Revenue",
                    "values": {"3Q25": 3446.0, "4Q25": 3955.0, "1Q26": 4036.0, "2Q26": 4454.0, "3Q26E": 4500.0},
                    "formulas": {"3Q26E": "=F4*1.01", "4Q26E": "=G4*1.02"},
                },
                {
                    "label": "Cost of revenue",
                    "values": {"3Q25": 1687.0, "4Q25": 1935.0, "1Q26": 1992.0, "2Q26": 2107.0, "3Q26E": 2120.0},
                    "formulas": {"3Q26E": "=G4*0.47", "4Q26E": "=H4*0.47"},
                },
                {
                    "label": "Depreciation and amortization related to cost of revenue",
                    "values": {"3Q25": 70.0, "4Q25": 109.0, "1Q26": 100.0, "2Q26": 124.0, "3Q26E": 128.0},
                    "formulas": {"3Q26E": "=F6*1.03", "4Q26E": "=G6*1.03"},
                },
                {
                    # Row 7: check formula row (Gross profit = Revenue - Cost of revenue - D&A related to COR)
                    "label": "Gross profit",
                    "values": {"3Q25": 1689.0, "4Q25": 1911.0, "1Q26": 1944.0, "2Q26": 2223.0, "3Q26E": 2252.0},
                    "formulas": {
                        "3Q25": "={col}4-{col}5-{col}6",
                        "4Q25": "={col}4-{col}5-{col}6",
                        "1Q26": "={col}4-{col}5-{col}6",
                        "2Q26": "={col}4-{col}5-{col}6",
                        "3Q26E": "={col}4-{col}5-{col}6",
                        "4Q26E": "={col}4-{col}5-{col}6",
                    },
                },
                {
                    "label": "Research and development",
                    "values": {"3Q25": 355.0, "4Q25": 419.0, "1Q26": 398.0, "2Q26": 535.0, "3Q26E": 510.0},
                    "formulas": {"3Q26E": "=G4*0.11", "4Q26E": "=H4*0.11"},
                },
                {
                    "label": "Sales and marketing",
                    "values": {"3Q25": 576.0, "4Q25": 707.0, "1Q26": 746.0, "2Q26": 821.0, "3Q26E": 780.0},
                    "formulas": {"3Q26E": "=G4*0.17", "4Q26E": "=H4*0.17"},
                },
                {
                    "label": "General and administrative",
                    "values": {"3Q25": 400.0, "4Q25": 480.0, "1Q26": 432.0, "2Q26": 538.0, "3Q26E": 450.0},
                    "formulas": {"3Q26E": "=G4*0.10", "4Q26E": "=H4*0.10"},
                },
                {
                    # Row 11: check ratio formula row (Gross Margin = Gross profit / Revenue)
                    "label": "Gross Margin",
                    "num_fmt": "0.0%",
                    "values": {"3Q25": 0.490, "4Q25": 0.483, "1Q26": 0.482, "2Q26": 0.499, "3Q26E": 0.500},
                    "formulas": {
                        "3Q25": "={col}7/{col}4",
                        "4Q25": "={col}7/{col}4",
                        "1Q26": "={col}7/{col}4",
                        "2Q26": "={col}7/{col}4",
                        "3Q26E": "={col}7/{col}4",
                        "4Q26E": "={col}7/{col}4",
                    },
                },
                {
                    "label": "Net Income Attributable to Common Stockholders",
                    "values": {"3Q25": 244.0, "4Q25": 213.0, "1Q26": 184.0, "2Q26": 200.0, "3Q26E": 350.0},
                    "formulas": {"3Q26E": "=G7*0.15", "4Q26E": "=H7*0.15"},
                },
                {
                    "label": "Weighted-average diluted shares",
                    "values": {"3Q25": 441.812, "4Q25": 443.0, "1Q26": 442.0, "2Q26": 439.0, "3Q26E": 440.0},
                    "formulas": {"3Q26E": "=F13", "4Q26E": "=G13"},
                },
            ],
        ),
        (
            "Balance Sheet",
            [
                {
                    # Row 16: 2 prior instant dates (3Q25, 4Q25) -> auto-confirms
                    "label": "Cash and cash equivalents",
                    "values": {"3Q25": 3279.0, "4Q25": 4378.0, "3Q26E": 4800.0},
                    "formulas": {"3Q26E": "=D16+422", "4Q26E": "=G16+200"},
                },
                {
                    # Row 17: only 1 prior instant date (4Q25) -> proposed (pending)
                    "label": "Accounts receivable, net",
                    "values": {"4Q25": 1108.0, "3Q26E": 1150.0},
                    "formulas": {"3Q26E": "=D17*1.04"},
                },
                {
                    # Row 18: only 1 prior instant date (4Q25) -> proposed (pending)
                    "label": "Goodwill",
                    "values": {"4Q25": 5519.0, "3Q26E": 5519.0},
                    "formulas": {"3Q26E": "=D18"},
                },
            ],
        ),
        (
            "Cash Flow Statement",
            [
                {
                    # Row 21: derived Q3 = 9M - 6M from 10-Q XBRL
                    "label": "Operating Cash Flow",
                    "values": {"3Q25": 871.0, "4Q25": 421.0, "1Q26": 594.0, "2Q26": 944.0, "3Q26E": 950.0},
                    "formulas": {"3Q26E": "=F21*1.01", "4Q26E": "=G21*1.01"},
                },
                {
                    # Row 22: direct from 8-K
                    "label": "Free Cash Flow",
                    "values": {"3Q25": 723.0, "4Q25": 254.0, "1Q26": 420.0, "2Q26": 742.0, "3Q26E": 750.0},
                    "formulas": {"3Q26E": "=F22*1.01", "4Q26E": "=G22*1.01"},
                },
            ],
        ),
        (
            "Operating KPIs",
            [
                {
                    "label": "Total Orders",
                    "values": {"3Q25": 776.0, "4Q25": 903.0, "1Q26": 933.0, "2Q26": 970.0, "3Q26E": 980.0},
                    "formulas": {"3Q26E": "=F25*1.01"},
                },
                {
                    "label": "Internal Cohort Retention Index",
                    "values": {"3Q25": 81.2, "4Q25": 82.4, "1Q26": 83.1, "2Q26": 84.0, "3Q26E": 84.5},
                    "formulas": {"3Q26E": "=F26+0.5"},
                },
            ],
        ),
    ]
    return _build_small_model(
        path,
        sheet_name="Model - DASH",
        a1_text="DASH Financial Model",  # omits unit scale to test §3.4 unit inference
        period_headers=headers,
        sections=sections,
    )


def _build_uber_pre_4q25_model(path: Path) -> Path:
    """UBER model before 4Q25 earnings: 2023, 2024, 4Q24 actuals; 4Q25E rolls over to 4Q25; 2026E forecast."""
    headers = ["2023", "2024", "4Q24", "4Q25E", "2026E"]
    sections: list[tuple[str, list[dict[str, Any]]]] = [
        (
            "Income Statement",
            [
                {
                    # Row 4: ambiguous in UBER fixture (GAAP Revenues vs segment Total) -> pending
                    "label": "Revenue",
                    "values": {"2023": 37281.0, "2024": 43978.0, "4Q24": 11959.0, "4Q25E": 14366.0},
                    "formulas": {"4Q25E": "=E4*1.201271", "2026E": "=D4*1.12"},
                },
                {
                    "label": "Cost of revenue",
                    "values": {"2023": 22457.0, "2024": 26651.0, "4Q24": 7234.0, "4Q25E": 8500.0},
                    "formulas": {"4Q25E": "=F4*0.60", "2026E": "=G4*0.60"},
                },
                {
                    "label": "Research and development",
                    "values": {"2023": 3164.0, "2024": 3109.0, "4Q24": 785.0, "4Q25E": 850.0},
                    "formulas": {"4Q25E": "=F4*0.06", "2026E": "=G4*0.06"},
                },
                {
                    "label": "Sales and marketing",
                    "values": {"2023": 4356.0, "2024": 4337.0, "4Q24": 1209.0, "4Q25E": 1300.0},
                    "formulas": {"4Q25E": "=F4*0.09", "2026E": "=G4*0.09"},
                },
                {
                    "label": "General and administrative",
                    "values": {"2023": 2682.0, "2024": 3639.0, "4Q24": 1114.0, "4Q25E": 800.0},
                    "formulas": {"4Q25E": "=F4*0.05", "2026E": "=G4*0.05"},
                },
                {
                    # Row 9: check formula row (Operating Income)
                    "label": "Operating Income",
                    "values": {"2023": 1110.0, "2024": 2799.0, "4Q25E": 1976.0},
                    "formulas": {
                        "2023": "={col}4-{col}5-{col}6-{col}7-{col}8-3512",
                        "2024": "={col}4-{col}5-{col}6-{col}7-{col}8-3443",
                        "4Q25E": "={col}4-{col}5-{col}6-{col}7-{col}8-940",
                        "2026E": "={col}4-{col}5-{col}6-{col}7-{col}8-3500",
                    },
                },
                {
                    "label": "Net Income Attributable to Stockholders",
                    "values": {"2023": 1887.0, "2024": 9856.0, "4Q24": 6883.0, "4Q25E": 400.0},
                    "formulas": {"4Q25E": "=F9*0.20", "2026E": "=G9*0.80"},
                },
                {
                    "label": "Diluted EPS",
                    "values": {"2023": 0.87, "2024": 4.56, "4Q24": 3.21, "4Q25E": 0.19},
                },
                {
                    "label": "Weighted-average diluted shares",
                    "values": {"2023": 2091.782, "2024": 2150.508, "4Q24": 2141.426, "4Q25E": 2110.0},
                    "formulas": {"4Q25E": "=E12", "2026E": "=F12"},
                },
            ],
        ),
        (
            "Balance Sheet",
            [
                {
                    "label": "Cash and cash equivalents",
                    "values": {"2024": 5893.0, "4Q24": 5893.0, "4Q25E": 6500.0},
                    "formulas": {"4Q25E": "=E15+607"},
                },
                {
                    "label": "Accounts receivable, net",
                    "values": {"2024": 3333.0, "4Q24": 3333.0, "4Q25E": 3600.0},
                    "formulas": {"4Q25E": "=E16*1.08"},
                },
                {
                    "label": "Goodwill",
                    "values": {"2024": 8066.0, "4Q24": 8066.0, "4Q25E": 8066.0},
                    "formulas": {"4Q25E": "=E17"},
                },
                {
                    "label": "Total Liabilities",
                    "values": {"2024": 28768.0, "4Q24": 28768.0, "4Q25E": 32000.0},
                    "formulas": {"2024": "=D15+22875", "4Q24": "=E15+22875", "4Q25E": "=F15+25500"},
                },
            ],
        ),
        (
            "Cash Flow Statement",
            [
                {
                    # Row 21: derived Q4 = FY - 9M from 10-K XBRL
                    "label": "Net cash provided by operating activities",
                    "values": {"2023": 3585.0, "2024": 7137.0, "4Q24": 1750.0, "4Q25E": 2600.0},
                    "formulas": {"4Q25E": "=E21*1.48", "2026E": "=D21*1.10"},
                },
                {
                    "label": "Purchases of property and equipment",
                    "values": {"2023": -223.0, "2024": -242.0, "4Q24": -44.0, "4Q25E": -70.0},
                    "formulas": {"4Q25E": "=E22*1.5"},
                },
                {
                    "label": "Net cash used in investing activities",
                    "values": {"2023": -3226.0, "2024": -3177.0, "4Q24": 1433.0, "4Q25E": -1000.0},
                    "formulas": {"4Q25E": "=F22-930"},
                },
                {
                    "label": "Net cash used in financing activities",
                    "values": {"2023": -95.0, "2024": -2087.0, "4Q24": -3397.0, "4Q25E": -2000.0},
                    "formulas": {"4Q25E": "=E24*0.6"},
                },
            ],
        ),
    ]
    return _build_small_model(
        path,
        sheet_name="Model - UBER",
        a1_text="USD MM (FY ends Dec)",
        period_headers=headers,
        sections=sections,
    )


def _build_baba_pre_2qfy27_model(path: Path) -> Path:
    """BABA model before 2QFY27 earnings (March FYE, RMB MM, opposite-sign costs, direct-input ratio row)."""
    headers = ["FY24", "FY25", "2QFY26", "FY26", "2QFY27E", "3QFY27E"]
    sections: list[tuple[str, list[dict[str, Any]]]] = [
        (
            "Income Statement",
            [
                {
                    "label": "Revenue",
                    "values": {"FY24": 941168.0, "FY25": 996347.0, "2QFY26": 247795.0, "FY26": 1023670.0, "2QFY27E": 265000.0},
                    "formulas": {"2QFY27E": "=E4*1.07", "3QFY27E": "=G4*1.05"},
                },
                {
                    "label": "Cost of revenue",
                    "values": {"FY24": 586323.0, "FY25": 598285.0, "2QFY26": 150781.0, "FY26": 616136.0, "2QFY27E": 162000.0},
                    "formulas": {"2QFY27E": "=G4*0.61", "3QFY27E": "=H4*0.61"},
                },
                {
                    "label": "Product development expenses",
                    "values": {"FY24": 52256.0, "FY25": 57151.0, "2QFY26": 17095.0, "FY26": 66533.0, "2QFY27E": 20000.0},
                    "formulas": {"2QFY27E": "=G4*0.075", "3QFY27E": "=H4*0.075"},
                },
                {
                    "label": "Sales and marketing expenses",
                    "values": {"FY24": 115141.0, "FY25": 144021.0, "2QFY26": 66496.0, "FY26": 245023.0, "2QFY27E": 45000.0},
                    "formulas": {"2QFY27E": "=G4*0.17", "3QFY27E": "=H4*0.17"},
                },
                {
                    "label": "General and administrative expenses",
                    "values": {"FY24": 41985.0, "FY25": 44239.0, "2QFY26": 7380.0, "FY26": 33082.0, "2QFY27E": 10000.0},
                    "formulas": {"2QFY27E": "=G4*0.038", "3QFY27E": "=H4*0.038"},
                },
                {
                    # Row 9: check formula row (Operating Income)
                    "label": "Operating Income",
                    "values": {"FY24": 113350.0, "FY25": 140905.0, "2QFY26": 5365.0, "FY26": 50150.0, "2QFY27E": 28143.0},
                    "formulas": {
                        "FY24": "={col}4-{col}5-{col}6-{col}7-{col}8-32113",
                        "FY25": "={col}4-{col}5-{col}6-{col}7-{col}8-11746",
                        "2QFY26": "={col}4-{col}5-{col}6-{col}7-{col}8-678",
                        "FY26": "={col}4-{col}5-{col}6-{col}7-{col}8-12746",
                        "2QFY27E": "={col}4-{col}5-{col}6-{col}7-{col}8+143",
                        "3QFY27E": "={col}4-{col}5-{col}6-{col}7-{col}8",
                    },
                },
                {
                    # Row 10: check ratio formula row (Operating Margin)
                    "label": "Operating Margin",
                    "num_fmt": "0.0%",
                    "values": {"2QFY26": 0.0217, "2QFY27E": 0.1062},
                    "formulas": {"2QFY26": "={col}9/{col}4", "2QFY27E": "={col}9/{col}4", "3QFY27E": "={col}9/{col}4"},
                },
                {
                    # Row 11: Net Income (fill)
                    "label": "Net Income",
                    "values": {"FY24": 71332.0, "FY25": 125976.0, "2QFY26": 20612.0, "FY26": 102127.0, "2QFY27E": 50000.0},
                    "formulas": {"2QFY27E": "=G9*1.8", "3QFY27E": "=H9*1.8"},
                },
                {
                    # Row 12: Direct-input disclosed ratio row (fill, percent_storage="fraction") -> writes 0.12
                    "label": "Adjusted EBITA margin",
                    "num_fmt": "0.0%",
                    "values": {"2QFY26": 0.04, "2QFY27E": 0.10},
                },
                {
                    # Row 13: Diluted EPADS (ambiguous in fixture -> pending)
                    "label": "Diluted EPADS",
                    "values": {"FY24": 31.24, "FY25": 53.59, "2QFY26": 8.75, "FY26": 44.0, "2QFY27E": 20.0},
                    "formulas": {"2QFY27E": "=E13*2.3"},
                },
            ],
        ),
        (
            "Balance Sheet",
            [
                {
                    "label": "Cash and cash equivalents",
                    "values": {"FY25": 145487.0, "FY26": 131530.0, "2QFY27E": 150000.0},
                    "formulas": {"2QFY27E": "=F16+18470"},
                },
                {
                    "label": "Goodwill",
                    "values": {"FY25": 255501.0, "FY26": 247378.0, "2QFY27E": 247378.0},
                    "formulas": {"2QFY27E": "=F17"},
                },
                {
                    "label": "Property and equipment, net",
                    "values": {"FY25": 203348.0, "FY26": 282699.0, "2QFY27E": 310000.0},
                    "formulas": {"2QFY27E": "=F18*1.10"},
                },
                {
                    "label": "Total Assets",
                    "values": {"FY25": 1804227.0, "FY26": 1909570.0, "2QFY27E": 2050000.0},
                    "formulas": {
                        "FY25": "=SUM({col}16:{col}18)+1199891",
                        "FY26": "=SUM({col}16:{col}18)+1247963",
                        "2QFY27E": "=SUM({col}16:{col}18)+1363620",
                    },
                },
                {
                    "label": "Total Liabilities",
                    "values": {"FY25": 714121.0, "FY26": 783300.0, "2QFY27E": 850000.0},
                    "formulas": {
                        "FY25": "={col}19-1090106",
                        "FY26": "={col}19-1126270",
                        "2QFY27E": "={col}19-1238715",
                    },
                },
                {
                    "label": "Total Equity",
                    "values": {"FY25": 1078393.0, "FY26": 1118425.0, "2QFY27E": 1190000.0},
                    "formulas": {
                        "FY25": "={col}19-{col}20-11713",
                        "FY26": "={col}19-{col}20-7845",
                        "2QFY27E": "={col}19-{col}20-7643",
                    },
                },
            ],
        ),
        (
            "Cash Flow Statement",
            [
                {
                    "label": "Operating Cash Flow",
                    "values": {"FY24": 182593.0, "FY25": 163509.0, "2QFY26": 10099.0, "FY26": 76213.0, "2QFY27E": 12000.0},
                    "formulas": {"2QFY27E": "=E24*1.2"},
                },
                {
                    "label": "Investing Cash Flow",
                    "values": {"FY24": -21824.0, "FY25": -185415.0, "2QFY26": -69652.0, "FY26": -67336.0, "2QFY27E": -25000.0},
                    "formulas": {"2QFY27E": "=E25*0.36"},
                },
                {
                    "label": "Financing Cash Flow",
                    "values": {"FY24": -108244.0, "FY25": -76215.0, "2QFY26": 10902.0, "FY26": -20573.0, "2QFY27E": 10000.0},
                    "formulas": {"2QFY27E": "=E26"},
                },
            ],
        ),
    ]
    return _build_small_model(
        path,
        sheet_name="Model - BABA",
        a1_text="RMB MM (FY ends Mar)",
        period_headers=headers,
        sections=sections,
    )


def _assert_expected_cells_written(xlsx_path: Path, sheet_name: str, expected: dict[str, Any]) -> None:
    wb = openpyxl.load_workbook(xlsx_path, data_only=False)
    try:
        ws = wb[sheet_name]
        for coord, exp_val in expected.items():
            actual_val = ws[coord].value
            if isinstance(exp_val, float):
                assert isinstance(actual_val, (int, float)), f"{sheet_name}!{coord}: expected {exp_val}, got {actual_val!r}"
                assert float(actual_val) == pytest.approx(exp_val, abs=1e-6), f"{sheet_name}!{coord}: {actual_val} != {exp_val}"
            else:
                assert actual_val == exp_val, f"{sheet_name}!{coord}: {actual_val!r} != {exp_val!r}"
    finally:
        wb.close()


# ---------------------------------------------------------------------------
# 1. Three-company offline end-to-end: snapshot -> map -> plan -> apply -> verify -> status
# ---------------------------------------------------------------------------


def test_dash_e2e_autofill_derived_cashflow_rollover_verify_status_and_idempotency(tmp_path: Path) -> None:
    """DASH: unit inference, Q3=9M-6M cash flow derivation & citation, rollover_actual_cells, verify, status, idempotency."""
    ws = tmp_path / "ws_dash"
    _stage_and_build_snapshot(ws, "DASH", "2026Q3", 12)
    base_model = _build_dash_pre_3q26_model(ws / "model" / "DASH-model-v01.xlsx")

    # Step 1: map (infers USD 1,000,000 from historical values)
    r_map = _run_cli("map", "--workspace-dir", str(ws), "--ticker", "DASH", "--model", str(base_model))
    assert r_map.returncode == 0, r_map.stderr

    # Step 2: plan (read-only on baseline)
    base_sha_before = model_fingerprint.file_sha256(base_model)
    plan_p = ws / "research" / "r1" / "model_dump" / "actuals_plan.json"
    rep_p = ws / "research" / "r1" / "model_dump" / "actuals-fill-report.md"
    r_plan1 = _run_cli(
        "plan",
        "--workspace-dir",
        str(ws),
        "--ticker",
        "DASH",
        "--model",
        str(base_model),
        "--periods",
        "FY2026Q3",
        "--out",
        str(plan_p),
        "--report",
        str(rep_p),
    )
    assert r_plan1.returncode == 0, r_plan1.stderr
    assert model_fingerprint.file_sha256(base_model) == base_sha_before  # read-only!
    plan_sum1 = json.loads(r_plan1.stdout)
    assert plan_sum1["ok"] is True and plan_sum1["skipped"] is False
    assert plan_sum1["filled_cells"] == 9
    assert plan_sum1["derived_cells"] == 1
    assert plan_p.is_file() and rep_p.is_file()

    plan_bytes_1 = plan_p.read_bytes()
    plan_doc = json.loads(plan_bytes_1.decode("utf-8"))
    assert plan_doc["rollover_actual_cols"] == {"Model - DASH": ["G"]}
    assert "Model - DASH!G" in plan_doc["source_notes"]
    assert "Model - DASH!G21" in plan_doc["source_notes"]
    assert "披露衍生值" in plan_doc["source_notes"]["Model - DASH!G21"]
    assert "Q3 = 9M − 6M" in plan_doc["source_notes"]["Model - DASH!G21"]

    # Check derived OCF cell_edit carries `< 披露衍生值 Q3 = 9M − 6M...` note
    ocf_edits = [e for e in plan_doc["cell_edits"] if e["cell"] == "G21"]
    assert len(ocf_edits) == 1
    assert ocf_edits[0]["value"] == pytest.approx(994.0)
    assert ocf_edits[0]["note"].startswith("< 披露衍生值 Q3 = 9M − 6M")
    assert "2,532" in ocf_edits[0]["note"] and "1,538" in ocf_edits[0]["note"]

    # Step 3: real model_edit.py apply
    cand_model = ws / "model" / "DASH-model-v02.xlsx"
    cm_path = ws / "research" / "r1" / "model_dump" / "coord_map.json"
    r_apply = _run_model_edit_apply(
        workspace_dir=ws,
        ticker="DASH",
        baseline=base_model,
        plan_path=plan_p,
        out_path=cand_model,
        coord_map_out=cm_path,
    )
    assert r_apply.returncode == 0, f"model_edit apply failed: {r_apply.stderr}\n{r_apply.stdout}"
    _assert_expected_cells_written(cand_model, "Model - DASH", EXPECTED_CELLS["DASH"])

    # Verify Notes column received the derived note on row 21 (col I)
    wb_chk = openpyxl.load_workbook(cand_model, data_only=False)
    try:
        note_val = wb_chk["Model - DASH"]["I21"].value
        assert isinstance(note_val, str) and note_val.startswith("< 披露衍生值 Q3 = 9M − 6M")
    finally:
        wb_chk.close()

    # Verify coord_map: every written data cell is in rollover_actual_cells, and top-level source_notes merged
    cm_doc = json.loads(cm_path.read_text(encoding="utf-8"))
    expected_data_coords = sorted(c for c in EXPECTED_CELLS["DASH"] if c != "G2")
    assert cm_doc["rollover_actual_cells"]["Model - DASH"] == expected_data_coords
    assert "Model - DASH!G" in cm_doc["source_notes"]
    assert "Model - DASH!G21" in cm_doc["source_notes"]
    assert "披露衍生值 Q3 = 9M − 6M" in cm_doc["source_notes"]["Model - DASH!G21"]

    # Simulate post-recalc cached values for check formula rows (Gross profit G7=2311, Gross Margin G11=2311/4616)
    _inject_cached_values(cand_model, {"Model - DASH": {"G7": (None, "2311.0"), "G11": (None, str(2311.0 / 4616.0))}})

    # Step 4: verify (advisory, appends to fill report, does not mutate workbook)
    cand_sha_before_verify = model_fingerprint.file_sha256(cand_model)
    r_ver = _run_cli(
        "verify",
        "--workspace-dir",
        str(ws),
        "--ticker",
        "DASH",
        "--model",
        str(cand_model),
        "--periods",
        "FY2026Q3",
        "--report",
        str(rep_p),
    )
    assert r_ver.returncode == 0, r_ver.stderr
    assert model_fingerprint.file_sha256(cand_model) == cand_sha_before_verify
    ver_sum = json.loads(r_ver.stdout)
    assert ver_sum["checked"] == 2
    assert ver_sum["matched"] == 2
    assert ver_sum["mismatched"] == 0
    assert "## 合计行比对结果" in rep_p.read_text(encoding="utf-8")

    # Step 5: status matches post-apply header (3Q26 -> FY2026Q3, 2026-09-30)
    r_stat = _run_cli("status", "--workspace-dir", str(ws), "--ticker", "DASH", "--model", str(cand_model))
    assert r_stat.returncode == 0, r_stat.stderr
    stat_doc = json.loads(r_stat.stdout)
    assert stat_doc["ticker"] == "DASH"
    assert stat_doc["model_path"] == "model/DASH-model-v02.xlsx"
    assert stat_doc["model_sha256"] == cand_sha_before_verify
    assert stat_doc["actuals_through"] == {"period": "FY2026Q3", "period_end": "2026-09-30"}
    assert stat_doc["basis"] == {"currency": "USD", "unit_scale": 1_000_000, "status": "declared"}
    assert stat_doc["mapping"]["confirmed"] >= 11

    # Step 6: Idempotent second run (map -> plan on same baseline produces identical plan bytes)
    r_map2 = _run_cli("map", "--workspace-dir", str(ws), "--ticker", "DASH", "--model", str(base_model))
    assert r_map2.returncode == 0, r_map2.stderr
    plan_p2 = ws / "research" / "r1" / "model_dump" / "actuals_plan_2.json"
    r_plan2 = _run_cli(
        "plan",
        "--workspace-dir",
        str(ws),
        "--ticker",
        "DASH",
        "--model",
        str(base_model),
        "--periods",
        "FY2026Q3",
        "--out",
        str(plan_p2),
    )
    assert r_plan2.returncode == 0, r_plan2.stderr
    assert plan_p2.read_bytes() == plan_bytes_1

    # And running plan against the ALREADY-APPLIED candidate skips every cell cleanly (same value)
    r_plan_again = _run_cli(
        "plan",
        "--workspace-dir",
        str(ws),
        "--ticker",
        "DASH",
        "--model",
        str(cand_model),
        "--periods",
        "FY2026Q3",
        "--out",
        str(ws / "research" / "r1" / "model_dump" / "actuals_plan_again.json"),
    )
    assert r_plan_again.returncode == 0, r_plan_again.stderr
    again_sum = json.loads(r_plan_again.stdout)
    assert again_sum["skipped"] is True
    assert again_sum["reason"] == "all_cells_already_match"
    assert again_sum["skipped_same_value"] == 9


def test_uber_e2e_autofill_q4_fy_minus_9m_derivation_rollover_verify_and_status(tmp_path: Path) -> None:
    """UBER: Q4 = FY - 9M derivation & citation, rollover_actual_cells, verify, status, idempotency."""
    ws = tmp_path / "ws_uber"
    _stage_and_build_snapshot(ws, "UBER", "2025Q4", 12)
    base_model = _build_uber_pre_4q25_model(ws / "model" / "UBER-model-v01.xlsx")

    r_map = _run_cli("map", "--workspace-dir", str(ws), "--ticker", "UBER", "--model", str(base_model))
    assert r_map.returncode == 0, r_map.stderr

    plan_p = ws / "research" / "r1" / "model_dump" / "actuals_plan.json"
    rep_p = ws / "research" / "r1" / "model_dump" / "actuals-fill-report.md"
    r_plan = _run_cli(
        "plan",
        "--workspace-dir",
        str(ws),
        "--ticker",
        "UBER",
        "--model",
        str(base_model),
        "--periods",
        "FY2025Q4",
        "--out",
        str(plan_p),
        "--report",
        str(rep_p),
    )
    assert r_plan.returncode == 0, r_plan.stderr
    plan_sum = json.loads(r_plan.stdout)
    assert plan_sum["ok"] is True and plan_sum["skipped"] is False
    assert plan_sum["filled_cells"] == 11
    assert plan_sum["derived_cells"] == 4  # Revenue (F4), R&D (F6), Net Income (F10), OCF (F21)

    plan_bytes_1 = plan_p.read_bytes()
    plan_doc = json.loads(plan_bytes_1.decode("utf-8"))
    assert plan_doc["rollover_actual_cols"] == {"Model - UBER": ["F"]}

    for coord, expected_val, min_str, sub_str in (
        ("F4", 14366.0, "52,017", "37,651"),
        ("F6", 885.0, "3,402", "2,517"),
        ("F10", 296.0, "10,053", "9,757"),
        ("F21", 2883.0, "10,099", "7,216"),
    ):
        hits = [e for e in plan_doc["cell_edits"] if e["cell"] == coord]
        assert len(hits) == 1
        assert hits[0]["value"] == pytest.approx(expected_val)
        assert hits[0]["note"].startswith("< 披露衍生值 Q4 = FY − 9M")
        assert min_str in hits[0]["note"] and sub_str in hits[0]["note"]
        assert "10-K" in hits[0]["note"] and "10-Q" in hits[0]["note"]
        assert f"Model - UBER!{coord}" in plan_doc["source_notes"]
        assert "Q4 = FY − 9M" in plan_doc["source_notes"][f"Model - UBER!{coord}"]

    cand_model = ws / "model" / "UBER-model-v02.xlsx"
    cm_path = ws / "research" / "r1" / "model_dump" / "coord_map.json"
    r_apply = _run_model_edit_apply(
        workspace_dir=ws,
        ticker="UBER",
        baseline=base_model,
        plan_path=plan_p,
        out_path=cand_model,
        coord_map_out=cm_path,
    )
    assert r_apply.returncode == 0, f"model_edit apply failed: {r_apply.stderr}\n{r_apply.stdout}"
    _assert_expected_cells_written(cand_model, "Model - UBER", EXPECTED_CELLS["UBER"])

    cm_doc = json.loads(cm_path.read_text(encoding="utf-8"))
    expected_data_coords = sorted(c for c in EXPECTED_CELLS["UBER"] if c != "F2")
    assert cm_doc["rollover_actual_cells"]["Model - UBER"] == expected_data_coords
    assert "Model - UBER!F" in cm_doc["source_notes"]
    assert "Q4 = FY − 9M" in cm_doc["source_notes"]["Model - UBER!F21"]

    # Simulate recalculated Operating Income check row (F9 = 1774.0)
    _inject_cached_values(cand_model, {"Model - UBER": {"F9": (None, "1774.0")}})
    r_ver = _run_cli(
        "verify",
        "--workspace-dir",
        str(ws),
        "--ticker",
        "UBER",
        "--model",
        str(cand_model),
        "--periods",
        "FY2025Q4",
        "--report",
        str(rep_p),
    )
    assert r_ver.returncode == 0, r_ver.stderr
    ver_sum = json.loads(r_ver.stdout)
    assert ver_sum["checked"] == 1 and ver_sum["matched"] == 1 and ver_sum["mismatched"] == 0

    r_stat = _run_cli("status", "--workspace-dir", str(ws), "--ticker", "UBER", "--model", str(cand_model))
    assert r_stat.returncode == 0, r_stat.stderr
    stat_doc = json.loads(r_stat.stdout)
    assert stat_doc["actuals_through"] == {"period": "FY2025Q4", "period_end": "2025-12-31"}
    assert stat_doc["basis"] == {"currency": "USD", "unit_scale": 1_000_000, "status": "header"}

    # Second run produces identical plan
    plan_p2 = ws / "research" / "r1" / "model_dump" / "actuals_plan_2.json"
    r_plan2 = _run_cli(
        "plan",
        "--workspace-dir",
        str(ws),
        "--ticker",
        "UBER",
        "--model",
        str(base_model),
        "--periods",
        "FY2025Q4",
        "--out",
        str(plan_p2),
    )
    assert r_plan2.returncode == 0, r_plan2.stderr
    assert plan_p2.read_bytes() == plan_bytes_1


def test_baba_e2e_autofill_march_fye_sign_flip_fraction_ratio_verify_and_status(tmp_path: Path) -> None:
    """BABA: March FYE date matching, RMB sign=-1 expenses, ratio fill written as fraction (0.12), verify & status."""
    ws = tmp_path / "ws_baba"
    _stage_and_build_snapshot(ws, "BABA", "FY2027Q2", 3)
    base_model = _build_baba_pre_2qfy27_model(ws / "model" / "BABA-model-v01.xlsx")

    r_map = _run_cli("map", "--workspace-dir", str(ws), "--ticker", "BABA", "--model", str(base_model))
    assert r_map.returncode == 0, r_map.stderr

    # Analyst/agent confirms the single-prior-quarter ratio row `Adjusted EBITA margin` (proposed -> confirmed)
    map_p = ws / "data" / "actuals" / "BABA" / "mapping.json"
    map_doc = json.loads(map_p.read_text(encoding="utf-8"))
    ebita_row = next(r for r in map_doc["rows"] if r["label"] == "Adjusted EBITA margin")
    assert ebita_row["role"] == "fill"
    assert ebita_row["value_kind"] == "percent"
    assert ebita_row["percent_storage"] == "fraction"
    assert ebita_row["status"] == "proposed" and ebita_row.get("candidates")
    ebita_row["status"] = "confirmed"
    ebita_row["confirmed_by"] = "agent"
    ebita_row["sources"] = ebita_row["candidates"][0]["sources"]
    ebita_row["sign"] = 1
    map_p.write_text(json.dumps(map_doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    plan_p = ws / "research" / "r1" / "model_dump" / "actuals_plan.json"
    rep_p = ws / "research" / "r1" / "model_dump" / "actuals-fill-report.md"
    r_plan = _run_cli(
        "plan",
        "--workspace-dir",
        str(ws),
        "--ticker",
        "BABA",
        "--model",
        str(base_model),
        "--periods",
        "FY2027Q2",
        "--out",
        str(plan_p),
        "--report",
        str(rep_p),
    )
    assert r_plan.returncode == 0, r_plan.stderr
    plan_sum = json.loads(r_plan.stdout)
    assert plan_sum["ok"] is True and plan_sum["skipped"] is False
    assert plan_sum["filled_cells"] == 12
    assert plan_sum["derived_cells"] == 0

    plan_bytes_1 = plan_p.read_bytes()
    plan_doc = json.loads(plan_bytes_1.decode("utf-8"))
    assert plan_doc["rollover_actual_cols"] == {"Model - BABA": ["G"]}
    ratio_edit = next(e for e in plan_doc["cell_edits"] if e["cell"] == "G12")
    assert ratio_edit["value"] == pytest.approx(0.12)  # fraction, NOT 12.0!

    cand_model = ws / "model" / "BABA-model-v02.xlsx"
    cm_path = ws / "research" / "r1" / "model_dump" / "coord_map.json"
    r_apply = _run_model_edit_apply(
        workspace_dir=ws,
        ticker="BABA",
        baseline=base_model,
        plan_path=plan_p,
        out_path=cand_model,
        coord_map_out=cm_path,
    )
    assert r_apply.returncode == 0, f"model_edit apply failed: {r_apply.stderr}\n{r_apply.stdout}"
    _assert_expected_cells_written(cand_model, "Model - BABA", EXPECTED_CELLS["BABA"])

    # Every non-ratio detail fill cell appears in rollover_actual_cells
    cm_doc = json.loads(cm_path.read_text(encoding="utf-8"))
    expected_non_ratio_coords = sorted(c for c in EXPECTED_CELLS["BABA"] if c not in ("G2", "G12"))
    assert cm_doc["rollover_actual_cells"]["Model - BABA"] == expected_non_ratio_coords
    assert "Model - BABA!G" in cm_doc["source_notes"]

    # Simulate recalculated check rows (Operating Income G9, Operating Margin G10, Total Liabilities G20, Total Equity G21)
    _inject_cached_values(
        cand_model,
        {
            "Model - BABA": {
                "G9": (None, "29116.0"),
                "G10": (None, str(29116.0 / 271519.0)),
                "G19": (None, "2137085.0"),
                "G20": (None, "898370.0"),
                "G21": (None, "1231072.0"),
            }
        },
    )
    r_ver = _run_cli(
        "verify",
        "--workspace-dir",
        str(ws),
        "--ticker",
        "BABA",
        "--model",
        str(cand_model),
        "--periods",
        "FY2027Q2",
        "--report",
        str(rep_p),
    )
    assert r_ver.returncode == 0, r_ver.stderr
    ver_sum = json.loads(r_ver.stdout)
    assert ver_sum["checked"] == 3  # Operating Income, Total Liabilities, Total Equity (Operating Margin had 1 prior quarter)
    assert ver_sum["matched"] == 3
    assert ver_sum["mismatched"] == 0

    r_stat = _run_cli("status", "--workspace-dir", str(ws), "--ticker", "BABA", "--model", str(cand_model))
    assert r_stat.returncode == 0, r_stat.stderr
    stat_doc = json.loads(r_stat.stdout)
    assert stat_doc["actuals_through"] == {"period": "FY2027Q2", "period_end": "2026-09-30"}
    assert stat_doc["basis"] == {"currency": "CNY", "unit_scale": 1_000_000, "status": "header"}

    # Second run (map preserves agent-confirmed ratio row -> plan is byte-for-byte identical)
    r_map2 = _run_cli("map", "--workspace-dir", str(ws), "--ticker", "BABA", "--model", str(base_model))
    assert r_map2.returncode == 0, r_map2.stderr
    plan_p2 = ws / "research" / "r1" / "model_dump" / "actuals_plan_2.json"
    r_plan2 = _run_cli(
        "plan",
        "--workspace-dir",
        str(ws),
        "--ticker",
        "BABA",
        "--model",
        str(base_model),
        "--periods",
        "FY2027Q2",
        "--out",
        str(plan_p2),
    )
    assert r_plan2.returncode == 0, r_plan2.stderr
    assert plan_p2.read_bytes() == plan_bytes_1


# ---------------------------------------------------------------------------
# 2. Edge cases: no snapshots, confirmed-only, conflicts, currency, percent,
#    direct-only non-flow, cumulative diff & model fallback, notes, headers
# ---------------------------------------------------------------------------


def test_plan_and_verify_graceful_when_no_snapshots(tmp_path: Path) -> None:
    """Missing snapshots degrade cleanly to manual path (exit 0, skipped=True, no error)."""
    ws = tmp_path / "ws_empty"
    model_p = _build_small_model(
        ws / "model" / "ACME-model-v01.xlsx",
        sheet_name="Model",
        a1_text="USD MM",
        period_headers=["1Q26", "2Q26", "3Q26E"],
        sections=[("Income Statement", [{"label": "Revenue", "values": {"1Q26": 100.0, "2Q26": 110.0}}])],
    )
    out_p = ws / "out" / "plan.json"
    rep_p = ws / "out" / "report.md"

    r_plan = _run_cli(
        "plan",
        "--workspace-dir",
        str(ws),
        "--ticker",
        "ACME",
        "--model",
        str(model_p),
        "--periods",
        "FY2026Q3",
        "--out",
        str(out_p),
        "--report",
        str(rep_p),
    )
    assert r_plan.returncode == 0, r_plan.stderr
    sum_p = json.loads(r_plan.stdout)
    assert sum_p["ok"] is True and sum_p["skipped"] is True and sum_p["reason"] == "no_snapshots"
    assert sum_p["plan_path"] is None
    assert not out_p.exists()
    assert rep_p.is_file() and "本轮未使用自动填充" in rep_p.read_text(encoding="utf-8")

    r_ver = _run_cli(
        "verify",
        "--workspace-dir",
        str(ws),
        "--ticker",
        "ACME",
        "--model",
        str(model_p),
        "--periods",
        "FY2026Q3",
        "--report",
        str(rep_p),
    )
    assert r_ver.returncode == 0, r_ver.stderr
    assert json.loads(r_ver.stdout)["checked"] == 0


def test_plan_rules_confirmed_only_conflicts_currency_percent_direct_only_notes_and_headers(tmp_path: Path) -> None:
    """Comprehensive check of §5 & §6.1–§6.2 rules on synthetic controlled snapshot + mapping."""
    ws = tmp_path / "ws_rules"
    model_p = _build_small_model(
        ws / "model" / "ACME-model-v01.xlsx",
        sheet_name="Model",
        a1_text="USD MM",
        period_headers=["1Q26", "2Q26", "3Q26", "4Q26E"],
        sections=[
            (
                "Income Statement",
                [
                    # Row 4: same existing value in 3Q26 (300.0) -> skipped; formula header in 4Q26E
                    {"label": "Revenue", "values": {"1Q26": 100.0, "2Q26": 200.0, "3Q26": 300.0, "4Q26E": 350.0}},
                    # Row 5: different existing value in 3Q26 (999.0 vs 150.0) -> conflict, NOT overwritten
                    {"label": "Cost of revenue", "values": {"1Q26": 50.0, "2Q26": 100.0, "3Q26": 999.0, "4Q26E": 170.0}},
                    # Row 6: currency mismatch (EUR vs USD) -> NOT written
                    {"label": "Foreign Sales", "values": {"1Q26": 10.0, "2Q26": 20.0}},
                    # Row 7: percent_storage="points" -> 2.2% writes 2.2
                    {"label": "Take Rate Points", "values": {"1Q26": 2.0, "2Q26": 2.1}},
                    # Row 8: percent_storage="fraction" -> 2.2% writes 0.022
                    {"label": "Take Rate Fraction", "num_fmt": "0.0%", "values": {"1Q26": 0.02, "2Q26": 0.021}},
                    # Row 9: direct-only EPS with ONLY derived fact -> pending + reference number
                    {"label": "Diluted EPS", "values": {"1Q26": 0.5, "2Q26": 0.6}},
                    # Row 10: flow derived via model actuals fallback (9M=600, model Q1=100, Q2=200 -> Q3=300),
                    #         WITH existing analyst note -> analyst note MUST be preserved
                    {
                        "label": "Operating Cash Flow",
                        "values": {"1Q26": 100.0, "2Q26": 200.0},
                        "row_note": "分析师说明：含递延税项调整",
                    },
                    # Row 11: flow derived via snapshot 9M - 6M (500 - 320 = 180), empty note -> note written
                    {"label": "Capex", "values": {"1Q26": 150.0, "2Q26": 170.0}},
                    # Row 12: status="proposed" -> MUST be ignored
                    {"label": "Unconfirmed Row", "values": {"1Q26": 10.0, "2Q26": 12.0}},
                    # Row 13: status="confirmed" with empty sources=[] -> MUST be skipped
                    {"label": "Empty Sources Row", "values": {"1Q26": 5.0, "2Q26": 6.0}},
                ],
            )
        ],
    )

    snap_p = ws / "data" / "actuals" / "ACME" / "2026Q3.snapshot.json"
    snap_p.parent.mkdir(parents=True, exist_ok=True)
    snap_p.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "ticker": "ACME",
                "period": "2026Q3",
                "fiscal_year_end_month": 12,
                "sources": [
                    {
                        "source_id": "10-Q-2026Q3",
                        "kind": "xbrl",
                        "form": "10-Q",
                        "accession_no": "0000000001-26-000003",
                        "filed": "2026-11-05",
                        "path": "data/filings/ACME/2026Q3/company_facts.json",
                    },
                    {
                        "source_id": "10-Q-2026Q2",
                        "kind": "xbrl",
                        "form": "10-Q",
                        "accession_no": "0000000001-26-000002",
                        "filed": "2026-08-05",
                        "path": "data/filings/ACME/2026Q2/company_facts.json",
                    },
                    {
                        "source_id": "8-K-2026Q3",
                        "kind": "table",
                        "form": "8-K",
                        "document_type": "EX-99.1",
                        "accession_no": "0000000001-26-000004",
                        "path": "data/filings/ACME/2026Q3/ex99-1.md",
                    },
                ],
                "facts": [
                    {
                        "fact_id": "f1",
                        "source_id": "10-Q-2026Q3",
                        "concept": "us-gaap:Revenues",
                        "label": "Revenue",
                        "statement": "income",
                        "dimension": None,
                        "period": {"type": "duration", "start": "2026-07-01", "end": "2026-09-30", "span": "3M"},
                        "value": 300_000_000,
                        "unit_scale": 1,
                        "currency": "USD",
                        "value_kind": "money",
                        "derived": False,
                        "restated": False,
                        "locator": {"table": None, "row": None, "col": None},
                    },
                    {
                        "fact_id": "f1b",
                        "source_id": "10-Q-2026Q3",
                        "concept": "us-gaap:Revenues",
                        "label": "Revenue",
                        "statement": "income",
                        "dimension": None,
                        "period": {"type": "duration", "start": "2026-10-01", "end": "2026-12-31", "span": "3M"},
                        "value": 400_000_000,
                        "unit_scale": 1,
                        "currency": "USD",
                        "value_kind": "money",
                        "derived": False,
                        "restated": False,
                        "locator": {"table": None, "row": None, "col": None},
                    },
                    {
                        "fact_id": "f2",
                        "source_id": "10-Q-2026Q3",
                        "concept": "us-gaap:CostOfRevenue",
                        "label": "Cost of revenue",
                        "statement": "income",
                        "dimension": None,
                        "period": {"type": "duration", "start": "2026-07-01", "end": "2026-09-30", "span": "3M"},
                        "value": 150_000_000,
                        "unit_scale": 1,
                        "currency": "USD",
                        "value_kind": "money",
                        "derived": False,
                        "restated": False,
                        "locator": {"table": None, "row": None, "col": None},
                    },
                    {
                        "fact_id": "f3",
                        "source_id": "10-Q-2026Q3",
                        "concept": "acme:ForeignSales",
                        "label": "Foreign Sales",
                        "statement": "income",
                        "dimension": None,
                        "period": {"type": "duration", "start": "2026-07-01", "end": "2026-09-30", "span": "3M"},
                        "value": 25_000_000,
                        "unit_scale": 1,
                        "currency": "EUR",
                        "value_kind": "money",
                        "derived": False,
                        "restated": False,
                        "locator": {"table": None, "row": None, "col": None},
                    },
                    {
                        "fact_id": "f4",
                        "source_id": "8-K-2026Q3",
                        "concept": None,
                        "label": "Take Rate",
                        "statement": "operating",
                        "dimension": None,
                        "period": {"type": "duration", "start": "2026-07-01", "end": "2026-09-30", "span": "3M"},
                        "value": 2.2,
                        "unit_scale": 0.01,
                        "currency": None,
                        "value_kind": "percent",
                        "derived": False,
                        "restated": False,
                        "locator": {"table": "KPIs", "row": 1, "col": 1},
                    },
                    {
                        "fact_id": "f5",
                        "source_id": "10-Q-2026Q3",
                        "concept": "us-gaap:EarningsPerShareDiluted",
                        "label": "Diluted EPS",
                        "statement": "income",
                        "dimension": None,
                        "period": {"type": "duration", "start": "2026-07-01", "end": "2026-09-30", "span": "3M"},
                        "value": 0.72,
                        "unit_scale": 1,
                        "currency": "USD",
                        "value_kind": "per_share",
                        "derived": True,
                        "derivation_method": "9M_minus_H1",
                        "restated": False,
                        "locator": {"table": None, "row": None, "col": None},
                    },
                    {
                        "fact_id": "f6",
                        "source_id": "10-Q-2026Q3",
                        "concept": "us-gaap:NetCashProvidedByUsedInOperatingActivities",
                        "label": "Operating Cash Flow",
                        "statement": "cash",
                        "dimension": None,
                        "period": {"type": "duration", "start": "2026-01-01", "end": "2026-09-30", "span": "9M"},
                        "value": 600_000_000,
                        "unit_scale": 1,
                        "currency": "USD",
                        "value_kind": "money",
                        "derived": False,
                        "restated": False,
                        "locator": {"table": None, "row": None, "col": None},
                    },
                    {
                        "fact_id": "f7a",
                        "source_id": "10-Q-2026Q3",
                        "concept": "us-gaap:PaymentsToAcquirePropertyPlantAndEquipment",
                        "label": "Capex",
                        "statement": "cash",
                        "dimension": None,
                        "period": {"type": "duration", "start": "2026-01-01", "end": "2026-09-30", "span": "9M"},
                        "value": 500_000_000,
                        "unit_scale": 1,
                        "currency": "USD",
                        "value_kind": "money",
                        "derived": False,
                        "restated": False,
                        "locator": {"table": None, "row": None, "col": None},
                    },
                    {
                        "fact_id": "f7b",
                        "source_id": "10-Q-2026Q2",
                        "concept": "us-gaap:PaymentsToAcquirePropertyPlantAndEquipment",
                        "label": "Capex",
                        "statement": "cash",
                        "dimension": None,
                        "period": {"type": "duration", "start": "2026-01-01", "end": "2026-06-30", "span": "6M"},
                        "value": 320_000_000,
                        "unit_scale": 1,
                        "currency": "USD",
                        "value_kind": "money",
                        "derived": False,
                        "restated": False,
                        "locator": {"table": None, "row": None, "col": None},
                    },
                    {
                        "fact_id": "f8",
                        "source_id": "10-Q-2026Q3",
                        "concept": "acme:Unconfirmed",
                        "label": "Unconfirmed Row",
                        "statement": "income",
                        "dimension": None,
                        "period": {"type": "duration", "start": "2026-07-01", "end": "2026-09-30", "span": "3M"},
                        "value": 99_000_000,
                        "unit_scale": 1,
                        "currency": "USD",
                        "value_kind": "money",
                        "derived": False,
                        "restated": False,
                        "locator": {"table": None, "row": None, "col": None},
                    },
                ],
                "warnings": [],
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    map_p = ws / "data" / "actuals" / "ACME" / "mapping.json"
    map_p.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "ticker": "ACME",
                "model_basis": {
                    "fiscal_year_end_month": 12,
                    "percent_storage": "fraction",
                    "sheets": {"Model": {"currency": "USD", "unit_scale": 1_000_000, "status": "confirmed"}},
                },
                "rows": [
                    {
                        "row_key": "Model|income_statement|Revenue",
                        "sheet": "Model", "section": "income_statement", "label": "Revenue", "row_hint": 4,
                        "row_type": "flow", "role": "fill", "value_kind": "money", "scale": None, "sign": 1,
                        "percent_storage": None, "status": "confirmed",
                        "sources": [{"kind": "xbrl", "concept": "us-gaap:Revenues"}],
                    },
                    {
                        "row_key": "Model|income_statement|Cost of revenue",
                        "sheet": "Model", "section": "income_statement", "label": "Cost of revenue", "row_hint": 5,
                        "row_type": "flow", "role": "fill", "value_kind": "money", "scale": None, "sign": 1,
                        "percent_storage": None, "status": "confirmed",
                        "sources": [{"kind": "xbrl", "concept": "us-gaap:CostOfRevenue"}],
                    },
                    {
                        "row_key": "Model|income_statement|Foreign Sales",
                        "sheet": "Model", "section": "income_statement", "label": "Foreign Sales", "row_hint": 6,
                        "row_type": "flow", "role": "fill", "value_kind": "money", "scale": None, "sign": 1,
                        "percent_storage": None, "status": "confirmed",
                        "sources": [{"kind": "xbrl", "concept": "acme:ForeignSales"}],
                    },
                    {
                        "row_key": "Model|income_statement|Take Rate Points",
                        "sheet": "Model", "section": "income_statement", "label": "Take Rate Points", "row_hint": 7,
                        "row_type": "ratio", "role": "fill", "value_kind": "percent", "scale": None, "sign": 1,
                        "percent_storage": "points", "status": "confirmed",
                        "sources": [{"kind": "table", "document_type": "EX-99.1", "table": "KPIs", "statement": "operating", "label": "Take Rate", "dimension": None}],
                    },
                    {
                        "row_key": "Model|income_statement|Take Rate Fraction",
                        "sheet": "Model", "section": "income_statement", "label": "Take Rate Fraction", "row_hint": 8,
                        "row_type": "ratio", "role": "fill", "value_kind": "percent", "scale": None, "sign": 1,
                        "percent_storage": "fraction", "status": "confirmed",
                        "sources": [{"kind": "table", "document_type": "EX-99.1", "table": "KPIs", "statement": "operating", "label": "Take Rate", "dimension": None}],
                    },
                    {
                        "row_key": "Model|income_statement|Diluted EPS",
                        "sheet": "Model", "section": "income_statement", "label": "Diluted EPS", "row_hint": 9,
                        "row_type": "eps", "role": "fill", "value_kind": "per_share", "scale": 1, "sign": 1,
                        "percent_storage": None, "status": "confirmed",
                        "sources": [{"kind": "xbrl", "concept": "us-gaap:EarningsPerShareDiluted"}],
                    },
                    {
                        "row_key": "Model|income_statement|Operating Cash Flow",
                        "sheet": "Model", "section": "income_statement", "label": "Operating Cash Flow", "row_hint": 10,
                        "row_type": "flow", "role": "fill", "value_kind": "money", "scale": None, "sign": 1,
                        "percent_storage": None, "status": "confirmed",
                        "sources": [{"kind": "xbrl", "concept": "us-gaap:NetCashProvidedByUsedInOperatingActivities"}],
                    },
                    {
                        "row_key": "Model|income_statement|Capex",
                        "sheet": "Model", "section": "income_statement", "label": "Capex", "row_hint": 11,
                        "row_type": "flow", "role": "fill", "value_kind": "money", "scale": None, "sign": 1,
                        "percent_storage": None, "status": "confirmed",
                        "sources": [{"kind": "xbrl", "concept": "us-gaap:PaymentsToAcquirePropertyPlantAndEquipment"}],
                    },
                    {
                        "row_key": "Model|income_statement|Unconfirmed Row",
                        "sheet": "Model", "section": "income_statement", "label": "Unconfirmed Row", "row_hint": 12,
                        "row_type": "flow", "role": "fill", "value_kind": "money", "scale": None, "sign": 1,
                        "percent_storage": None, "status": "proposed",
                        "sources": [{"kind": "xbrl", "concept": "acme:Unconfirmed"}],
                    },
                    {
                        "row_key": "Model|income_statement|Empty Sources Row",
                        "sheet": "Model", "section": "income_statement", "label": "Empty Sources Row", "row_hint": 13,
                        "row_type": "flow", "role": "fill", "value_kind": "money", "scale": None, "sign": 1,
                        "percent_storage": None, "status": "confirmed",
                        "sources": [],
                    },
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    # Build fingerprint and mark F2 as a formula header so plan sees a non-text/formula forecast header
    fp = model_fingerprint.build_fingerprint(model_p, ticker="ACME")
    fp["sheets"]["Model"]["cells"]["F2"] = {
        "category": "formula",
        "subcategory": "same_sheet",
        "formula": '="4Q26E"',
        "cached_value": "4Q26E",
        "cached_t": "str",
        "role_norm": {},
        "has_comment": False,
        "is_subtotal_or_ratio_row": False,
    }
    fp_p = ws / "out" / "acme_fp.json"
    fp_p.parent.mkdir(parents=True, exist_ok=True)
    fp_p.write_text(json.dumps(fp, indent=2), encoding="utf-8")

    plan_p = ws / "out" / "plan.json"
    rep_p = ws / "out" / "fill_report.md"
    r_plan = _run_cli(
        "plan",
        "--workspace-dir",
        str(ws),
        "--ticker",
        "ACME",
        "--fingerprint",
        str(fp_p),
        "--periods",
        "FY2026Q3,FY2026Q4",
        "--out",
        str(plan_p),
        "--report",
        str(rep_p),
    )
    assert r_plan.returncode == 0, r_plan.stderr
    plan_doc = json.loads(plan_p.read_text(encoding="utf-8"))
    by_cell = {e["cell"]: e for e in plan_doc["cell_edits"]}

    # E4 (same value 300.0) skipped; E5 (conflict 999.0 vs 150.0) NOT overwritten; E6 (EUR!=USD) NOT written
    assert "E4" not in by_cell
    assert "E5" not in by_cell
    assert "E6" not in by_cell
    # E12 (proposed) and E13 (empty sources) NOT written
    assert "E12" not in by_cell
    assert "E13" not in by_cell
    # E9 (EPS with only derived fact) NOT written
    assert "E9" not in by_cell

    # Percent storage: points -> 2.2, fraction -> 0.022
    assert by_cell["E7"]["value"] == pytest.approx(2.2)
    assert by_cell["E8"]["value"] == pytest.approx(0.022)

    # Model-actuals fallback derivation (E10 = 600 - (100+200) = 300): analyst note preserved (no "note" on edit), citation in source_notes
    assert by_cell["E10"]["value"] == pytest.approx(300.0)
    assert "note" not in by_cell["E10"]
    assert "减数取自模型已有实际值" in plan_doc["source_notes"]["Model!E10"]
    assert "披露衍生值 Q3 = 9M − 6M" in plan_doc["source_notes"]["Model!E10"]

    # Snapshot 9M - 6M derivation (E11 = 500 - 320 = 180): empty note cell -> note written
    assert by_cell["E11"]["value"] == pytest.approx(180.0)
    assert by_cell["E11"]["note"].startswith("< 披露衍生值 Q3 = 9M − 6M")
    assert "500" in by_cell["E11"]["note"] and "320" in by_cell["E11"]["note"]

    # Formula header F2 (="4Q26E") MUST NOT be edited, and entire col F goes pending (prevents C03)
    assert "F2" not in by_cell
    assert "F4" not in by_cell

    rep_txt = rep_p.read_text(encoding="utf-8")
    assert "与模型现有值不同" in rep_txt and "Cost of revenue" in rep_txt
    assert "币种不同" in rep_txt and "Foreign Sales" in rep_txt
    assert "非流量行无直接披露" in rep_txt and "Diluted EPS" in rep_txt and "0.72" in rep_txt
    assert "表头提示" in rep_txt and "F2" in rep_txt

    # Apply via model_edit.py and verify analyst note on G10 is preserved verbatim!
    cand_p = ws / "model" / "ACME-model-v02.xlsx"
    cm_p = ws / "out" / "cm.json"
    r_app = _run_model_edit_apply(
        workspace_dir=ws,
        ticker="ACME",
        baseline=model_p,
        plan_path=plan_p,
        out_path=cand_p,
        coord_map_out=cm_p,
    )
    assert r_app.returncode == 0, r_app.stderr
    wb_after = openpyxl.load_workbook(cand_p, data_only=False)
    try:
        assert wb_after["Model"]["G10"].value == "分析师说明：含递延税项调整"
        assert str(wb_after["Model"]["G11"].value).startswith("< 披露衍生值 Q3 = 9M − 6M")
        assert wb_after["Model"]["F2"].value == "4Q26E"  # untouched since F2 was not in cell_edits
    finally:
        wb_after.close()


def test_backfill_mode_omits_rollover_actual_cols_and_supports_period_ranges(tmp_path: Path) -> None:
    """--mode backfill omits rollover_actual_cols and supports 2026Q1..2026Q2 range."""
    ws = tmp_path / "ws_bf"
    model_p = _build_small_model(
        ws / "model" / "BFCO-model-v01.xlsx",
        sheet_name="Model",
        a1_text="USD MM",
        period_headers=["1Q26", "2Q26", "3Q26E"],
        sections=[("Income Statement", [{"label": "Revenue", "values": {"3Q26E": 150.0}, "formulas": {"3Q26E": "=D4*1.05"}}])],
    )
    snap_p = ws / "data" / "actuals" / "BFCO" / "2026Q2.snapshot.json"
    snap_p.parent.mkdir(parents=True, exist_ok=True)
    snap_p.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "ticker": "BFCO",
                "period": "2026Q2",
                "fiscal_year_end_month": 12,
                "sources": [{"source_id": "10-Q-2026Q2", "kind": "xbrl", "form": "10-Q", "accession_no": "0001-26-0002", "path": "data/filings/BFCO/2026Q2/cf.json"}],
                "facts": [
                    {
                        "fact_id": "f1", "source_id": "10-Q-2026Q2", "concept": "us-gaap:Revenues", "label": "Revenue",
                        "statement": "income", "dimension": None,
                        "period": {"type": "duration", "start": "2026-01-01", "end": "2026-03-31", "span": "3M"},
                        "value": 100_000_000, "unit_scale": 1, "currency": "USD", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": None, "row": None, "col": None},
                    },
                    {
                        "fact_id": "f2", "source_id": "10-Q-2026Q2", "concept": "us-gaap:Revenues", "label": "Revenue",
                        "statement": "income", "dimension": None,
                        "period": {"type": "duration", "start": "2026-01-01", "end": "2026-06-30", "span": "6M"},
                        "value": 240_000_000, "unit_scale": 1, "currency": "USD", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": None, "row": None, "col": None},
                    },
                ],
                "warnings": [],
            }
        ),
        encoding="utf-8",
    )
    map_p = ws / "data" / "actuals" / "BFCO" / "mapping.json"
    map_p.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "ticker": "BFCO",
                "model_basis": {"fiscal_year_end_month": 12, "percent_storage": "fraction", "sheets": {"Model": {"currency": "USD", "unit_scale": 1_000_000, "status": "confirmed"}}},
                "rows": [
                    {
                        "row_key": "Model|income_statement|Revenue",
                        "sheet": "Model", "section": "income_statement", "label": "Revenue", "row_hint": 4,
                        "row_type": "flow", "role": "fill", "value_kind": "money", "scale": None, "sign": 1,
                        "percent_storage": None, "status": "confirmed",
                        "sources": [{"kind": "xbrl", "concept": "us-gaap:Revenues"}],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    plan_p = ws / "out" / "bf_plan.json"
    r_plan = _run_cli(
        "plan",
        "--workspace-dir",
        str(ws),
        "--ticker",
        "BFCO",
        "--model",
        str(model_p),
        "--periods",
        "2026Q1..2026Q2",
        "--mode",
        "backfill",
        "--out",
        str(plan_p),
    )
    assert r_plan.returncode == 0, r_plan.stderr
    plan_doc = json.loads(plan_p.read_text(encoding="utf-8"))
    assert "rollover_actual_cols" not in plan_doc
    by_cell = {e["cell"]: e for e in plan_doc["cell_edits"]}
    assert by_cell["C4"]["value"] == pytest.approx(100.0)
    # Q2 = 6M - Q1 = 240 - 100 = 140
    assert by_cell["D4"]["value"] == pytest.approx(140.0)
    assert by_cell["D4"]["note"].startswith("< 披露衍生值 Q2 = 6M − Q1")


def test_verify_advisory_only_on_mismatch_and_model_edit_source_notes_no_extra_cells(tmp_path: Path) -> None:
    """verify reports mismatch without failing or mutating workbook; model_edit merges top-level source_notes cleanly."""
    ws = tmp_path / "ws_ver"
    model_p = _build_small_model(
        ws / "model" / "VCO-model-v01.xlsx",
        sheet_name="Model",
        a1_text="USD MM",
        period_headers=["2Q26", "3Q26E"],
        sections=[
            (
                "Income Statement",
                [
                    {"label": "Revenue", "values": {"2Q26": 100.0, "3Q26E": 110.0}, "formulas": {"3Q26E": "=C4*1.1"}},
                    {
                        "label": "Operating Income",
                        "values": {"2Q26": 20.0, "3Q26E": 999.0},
                        "formulas": {"2Q26": "=C4*0.2", "3Q26E": "=D4*0.2"},
                    },
                ],
            )
        ],
    )
    # Apply a plan with top-level source_notes and verify no extra cells are touched
    plan_p = ws / "out" / "sn_plan.json"
    plan_p.parent.mkdir(parents=True, exist_ok=True)
    plan_p.write_text(
        json.dumps(
            {
                "mode": "update",
                "rollover_actual_cols": {"Model": ["D"]},
                "cell_edits": [
                    {"sheet": "Model", "cell": "D2", "value": "3Q26", "style_from": "C2"},
                    {"sheet": "Model", "cell": "D4", "value": 120.0, "style_from": "C4"},
                ],
                "source_notes": {
                    "Model!D": "10-Q 3Q26 (acc 0001-26-0003), 2026-07-01..2026-09-30, USD",
                    "Model!D4": "Direct 10-Q XBRL Revenues",
                },
            }
        ),
        encoding="utf-8",
    )
    cand_p = ws / "model" / "VCO-model-v02.xlsx"
    cm_p = ws / "out" / "cm.json"
    r_app = _run_model_edit_apply(
        workspace_dir=ws,
        ticker="VCO",
        baseline=model_p,
        plan_path=plan_p,
        out_path=cand_p,
        coord_map_out=cm_p,
    )
    assert r_app.returncode == 0, r_app.stderr
    cm_doc = json.loads(cm_p.read_text(encoding="utf-8"))
    # Only D2 and D4 touched; top-level source_notes merged verbatim without writing any Notes column cell
    assert cm_doc["touched_cells"] == {"Model": ["D2", "D4"]}
    assert cm_doc["source_notes"]["Model!D"] == "10-Q 3Q26 (acc 0001-26-0003), 2026-07-01..2026-09-30, USD"
    assert cm_doc["source_notes"]["Model!D4"] == "Direct 10-Q XBRL Revenues"

    # Now run verify with a deliberately mismatched cached value (999.0 vs disclosed 30.0)
    snap_p = ws / "data" / "actuals" / "VCO" / "2026Q3.snapshot.json"
    snap_p.parent.mkdir(parents=True, exist_ok=True)
    snap_p.write_text(
        json.dumps(
            {
                "schema_version": 1, "ticker": "VCO", "period": "2026Q3", "fiscal_year_end_month": 12,
                "sources": [{"source_id": "10-Q", "kind": "xbrl", "form": "10-Q", "path": "data/filings/VCO/cf.json"}],
                "facts": [
                    {
                        "fact_id": "f1", "source_id": "10-Q", "concept": "us-gaap:OperatingIncomeLoss",
                        "label": "Operating Income", "statement": "income", "dimension": None,
                        "period": {"type": "duration", "start": "2026-07-01", "end": "2026-09-30", "span": "3M"},
                        "value": 30_000_000, "unit_scale": 1, "currency": "USD", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": None, "row": None, "col": None},
                    }
                ],
                "warnings": [],
            }
        ),
        encoding="utf-8",
    )
    map_p = ws / "data" / "actuals" / "VCO" / "mapping.json"
    map_p.write_text(
        json.dumps(
            {
                "schema_version": 1, "ticker": "VCO",
                "model_basis": {"fiscal_year_end_month": 12, "percent_storage": "fraction", "sheets": {"Model": {"currency": "USD", "unit_scale": 1_000_000, "status": "confirmed"}}},
                "rows": [
                    {
                        "row_key": "Model|income_statement|Operating Income",
                        "sheet": "Model", "section": "income_statement", "label": "Operating Income", "row_hint": 5,
                        "row_type": "flow", "role": "check", "value_kind": "money", "scale": None, "sign": 1,
                        "percent_storage": None, "status": "confirmed",
                        "sources": [{"kind": "xbrl", "concept": "us-gaap:OperatingIncomeLoss"}],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    rep_p = ws / "out" / "fill.md"
    rep_p.write_text("# Fill Report\n\nExisting content.\n", encoding="utf-8")
    sha_before = model_fingerprint.file_sha256(cand_p)
    r_ver = _run_cli(
        "verify",
        "--workspace-dir",
        str(ws),
        "--ticker",
        "VCO",
        "--model",
        str(cand_p),
        "--periods",
        "FY2026Q3",
        "--report",
        str(rep_p),
    )
    assert r_ver.returncode == 0, r_ver.stderr  # advisory: never errors on mismatch!
    assert model_fingerprint.file_sha256(cand_p) == sha_before  # read-only!
    vdoc = json.loads(r_ver.stdout)
    assert vdoc["checked"] == 1 and vdoc["mismatched"] == 1 and vdoc["matched"] == 0
    rep_txt = rep_p.read_text(encoding="utf-8")
    assert "Existing content." in rep_txt and "## 合计行比对结果" in rep_txt and "差异" in rep_txt


def test_status_reads_models_json_annual_fallback_and_schema_validates(tmp_path: Path) -> None:
    """status defaults to data/models.json current version, handles annual-only models, and matches models.schema.json."""
    ws = tmp_path / "ws_stat"
    model_p = _build_small_model(
        ws / "model" / "ANN-model-v03.xlsx",
        sheet_name="Model",
        a1_text="USD MM",
        period_headers=["FY2024", "FY2025", "FY2026E"],
        sections=[("Income Statement", [{"label": "Revenue", "values": {"FY2024": 100.0, "FY2025": 120.0}}])],
    )
    models_json = ws / "data" / "models.json"
    models_json.parent.mkdir(parents=True, exist_ok=True)
    models_json.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "current": "v3",
                "versions": [
                    {
                        "id": "v3",
                        "path": "model/ANN-model-v03.xlsx",
                        "created_at": "2026-12-08T10:00:00Z",
                        "reason": "FY25 actuals",
                        "recalculated": True,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    r_stat = _run_cli("status", "--workspace-dir", str(ws), "--ticker", "ANN")
    assert r_stat.returncode == 0, r_stat.stderr
    sdoc = json.loads(r_stat.stdout)
    assert sdoc["model_path"] == "model/ANN-model-v03.xlsx"
    assert sdoc["model_sha256"] == model_fingerprint.file_sha256(model_p)
    assert sdoc["actuals_through"] == {"period": "FY2025", "period_end": "2025-12-31"}
    assert sdoc["basis"] == {"currency": "USD", "unit_scale": 1_000_000, "status": "header"}
    assert sdoc["mapping"] == {"confirmed": 0, "pending": 0, "skip": 0}

    # Verify both annual ("FY2025") and 2/4-digit quarterly forms validate; 3-digit years are rejected
    for at_obj in (
        {**sdoc["actuals_through"], "source": "autofill"},
        {"period": "FY2026Q3", "period_end": "2026-09-30", "source": "autofill"},
        {"period": "FY26Q3", "period_end": "2026-09-30", "source": "autofill"},
        {"period": "2QFY27", "period_end": "2026-09-30", "source": "autofill"},
        {"period": "2QFY2027", "period_end": "2026-09-30", "source": "autofill"},
        {"period": "3Q26", "period_end": "2026-09-30", "source": "manual"},
    ):
        doc_to_val = {
            "schema_version": 1,
            "current": "v3",
            "versions": [
                {
                    "id": "v3",
                    "path": "model/ANN-model-v03.xlsx",
                    "created_at": "2026-12-08T10:00:00Z",
                    "reason": "Actuals update",
                    "recalculated": True,
                    "actuals_through": at_obj,
                }
            ],
        }
        assert validate_schema("models", doc_to_val) == [], f"Schema rejected {at_obj}"

    for bad_period in ("2QFY202", "FY202Q3", "2QFY20271"):
        bad_doc = {
            "schema_version": 1,
            "current": "v3",
            "versions": [
                {
                    "id": "v3",
                    "path": "model/ANN-model-v03.xlsx",
                    "created_at": "2026-12-08T10:00:00Z",
                    "reason": "Bad period",
                    "actuals_through": {"period": bad_period},
                }
            ],
        }
        assert len(validate_schema("models", bad_doc)) > 0, f"Schema should reject {bad_period}"


def test_autofill_script_neutrality_and_stdlib_only_top_level_imports() -> None:
    """Script contains no company/data-source names and only stdlib top-level imports."""
    src = AUTOFILL_SCRIPT.read_text(encoding="utf-8")
    tree = ast.parse(src)
    stdlib_names = set(sys.stdlib_module_names)
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                assert top in stdlib_names, f"Non-stdlib top-level import: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            top = (node.module or "").split(".")[0]
            assert top in stdlib_names, f"Non-stdlib top-level import: {node.module}"

    low = src.lower()
    for forbidden in ("dalton_sec", "dalton_cnhk", "everflow", "alphaengine", "doordash", "alibaba"):
        assert forbidden not in low, f"Forbidden token {forbidden!r} found in {AUTOFILL_SCRIPT.name}"


def test_build_status_uses_autospec_when_model_fingerprint_mocked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Demonstrates strict create_autospec double compatibility for build_status."""
    fake_model = tmp_path / "model" / "FAKE-model-v01.xlsx"
    fake_model.parent.mkdir(parents=True, exist_ok=True)
    fake_model.write_bytes(b"placeholder-xlsx-bytes")

    stub_fp = create_autospec(model_fingerprint.build_fingerprint, return_value={
        "source_path": str(fake_model),
        "source_sha256": model_actuals_autofill._file_sha256(fake_model),
        "naming_mode": "single_company",
        "sheet_order": [{"name": "Model", "company_tag": None}],
        "sheets": {
            "Model": {
                "period_axis": {
                    "header_row": 2,
                    "fiscal_year_end_month": 12,
                    "fiscal_year_end_explicit": True,
                    "unit_text": "USD MM",
                    "unit_scale_parsed": 1_000_000,
                    "columns": {
                        "C": {"col_index": 3, "raw": "3Q26", "normalized": "3Q26", "kind": "quarter", "year": 2026, "quarter": 3, "is_forecast": False},
                        "D": {"col_index": 4, "raw": "4Q26E", "normalized": "4Q26", "kind": "quarter", "year": 2026, "quarter": 4, "is_forecast": True},
                    },
                },
                "line_item_map": {"4": {"row": 4, "label": "Revenue", "section": "income_statement", "row_type": "flow"}},
                "cells": {},
            }
        },
    })
    monkeypatch.setattr(model_fingerprint, "build_fingerprint", stub_fp)

    out = model_actuals_autofill.build_status(workspace_dir=tmp_path, ticker="FAKE", model_path=fake_model)
    assert out["actuals_through"] == {"period": "FY2026Q3", "period_end": "2026-09-30"}
    assert out["basis"]["status"] == "header"
    stub_fp.assert_called_once()


# ---------------------------------------------------------------------------
# 3. Round-2 review fixes (7 safety guards: never write uncertain numbers)
# ---------------------------------------------------------------------------


def test_r2_1_bare_quarter_ambiguous_on_non_dec_fye_goes_pending(tmp_path: Path) -> None:
    """Item 1: bare quarter '2025Q3' on March-FYE model matching BOTH 3QFY25 (fiscal) and 2QFY26 (calendar) goes pending."""
    ws = tmp_path / "ws_r2_1"
    model_p = _build_small_model(
        ws / "model" / "MAR-model-v01.xlsx",
        sheet_name="Model",
        a1_text="CNY MM (FY ends Mar)",
        period_headers=["1QFY25", "3QFY25E", "2QFY26E"],
        sections=[
            (
                "Income Statement",
                [
                    {
                        "label": "Revenue",
                        "values": {"1QFY25": 100.0, "3QFY25E": 120.0, "2QFY26E": 130.0},
                        "formulas": {"3QFY25E": "=C4*1.2", "2QFY26E": "=D4*1.08"},
                    }
                ],
            )
        ],
    )
    snap_p = ws / "data" / "actuals" / "MAR" / "2025Q3.snapshot.json"
    snap_p.parent.mkdir(parents=True, exist_ok=True)
    snap_p.write_text(
        json.dumps(
            {
                "schema_version": 1, "ticker": "MAR", "period": "2025Q3", "fiscal_year_end_month": 3,
                "sources": [{"source_id": "6-K", "kind": "table", "form": "6-K", "path": "data/filings/MAR/r.md"}],
                "facts": [
                    {
                        "fact_id": "f1", "source_id": "6-K", "concept": None, "label": "Revenue", "statement": "income",
                        "dimension": None, "period": {"type": "duration", "start": "2024-10-01", "end": "2024-12-31", "span": "3M"},
                        "value": 125.0, "unit_scale": 1_000_000, "currency": "CNY", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": "IS", "row": 1, "col": 1},
                    },
                    {
                        "fact_id": "f2", "source_id": "6-K", "concept": None, "label": "Revenue", "statement": "income",
                        "dimension": None, "period": {"type": "duration", "start": "2025-07-01", "end": "2025-09-30", "span": "3M"},
                        "value": 135.0, "unit_scale": 1_000_000, "currency": "CNY", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": "IS", "row": 1, "col": 2},
                    },
                ],
                "warnings": [],
            }
        ),
        encoding="utf-8",
    )
    map_p = ws / "data" / "actuals" / "MAR" / "mapping.json"
    map_p.write_text(
        json.dumps(
            {
                "schema_version": 1, "ticker": "MAR",
                "model_basis": {"fiscal_year_end_month": 3, "percent_storage": "fraction", "sheets": {"Model": {"currency": "CNY", "unit_scale": 1_000_000, "status": "confirmed"}}},
                "rows": [
                    {
                        "row_key": "Model|income_statement|Revenue", "sheet": "Model", "section": "income_statement",
                        "label": "Revenue", "row_hint": 4, "row_type": "flow", "role": "fill", "value_kind": "money",
                        "scale": None, "sign": 1, "percent_storage": None, "status": "confirmed",
                        "sources": [{"kind": "table", "table": "IS", "statement": "income", "label": "Revenue", "dimension": None}],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    # Ambiguous bare "2025Q3" matches BOTH D(3QFY25E) and E(2QFY26E) -> skipped & reported pending!
    fp = model_fingerprint.build_fingerprint(model_p, ticker="MAR")
    res_amb = model_actuals_autofill.build_plan(workspace_dir=ws, ticker="MAR", fingerprint=fp, periods_args=["2025Q3"])
    assert res_amb["skipped"] is True and res_amb["filled_cells"] == 0
    assert "同时匹配财年口径列" in res_amb["report_md"]

    # Explicit "FY2025Q3" is unambiguous -> writes D4 = 125.0
    res_ok = model_actuals_autofill.build_plan(workspace_dir=ws, ticker="MAR", fingerprint=fp, periods_args=["FY2025Q3"])
    assert res_ok["skipped"] is False and res_ok["filled_cells"] == 1
    assert any(e["cell"] == "D4" and e["value"] == pytest.approx(125.0) for e in res_ok["plan"]["cell_edits"])


def test_r2_2_model_subtrahend_rejects_pending_cell_and_any_formula_allows_only_constants(tmp_path: Path) -> None:
    """Item 2 + R4 Item 3: diff subtrahend accepts ONLY confirmed actual constants not in pending_cells; formulas (cached or not) and pending_cells are rejected."""
    ws = tmp_path / "ws_r2_2"
    model_formula = _build_small_model(
        ws / "model" / "SUB-model-v01.xlsx",
        sheet_name="Model",
        a1_text="USD MM",
        period_headers=["1Q26", "2Q26", "3Q26E"],
        sections=[
            (
                "Cash Flow Statement",
                [
                    {
                        "label": "Operating Cash Flow",
                        "values": {"1Q26": 100.0, "2Q26": 200.0, "3Q26E": 250.0},
                        "formulas": {"2Q26": "=C4*2", "3Q26E": "=D4*1.25"},
                    }
                ],
            )
        ],
    )
    model_const = _build_small_model(
        ws / "model" / "SUB-model-v02.xlsx",
        sheet_name="Model",
        a1_text="USD MM",
        period_headers=["1Q26", "2Q26", "3Q26E"],
        sections=[
            (
                "Cash Flow Statement",
                [
                    {
                        "label": "Operating Cash Flow",
                        "values": {"1Q26": 100.0, "2Q26": 200.0, "3Q26E": 250.0},
                        "formulas": {"3Q26E": "=D4*1.25"},
                    }
                ],
            )
        ],
    )
    snap_p = ws / "data" / "actuals" / "SUB" / "2026Q3.snapshot.json"
    snap_p.parent.mkdir(parents=True, exist_ok=True)
    snap_p.write_text(
        json.dumps(
            {
                "schema_version": 1, "ticker": "SUB", "period": "2026Q3", "fiscal_year_end_month": 12,
                "sources": [{"source_id": "10-Q", "kind": "xbrl", "form": "10-Q", "path": "data/filings/SUB/cf.json"}],
                "facts": [
                    {
                        "fact_id": "f1", "source_id": "10-Q",
                        "concept": "us-gaap:NetCashProvidedByUsedInOperatingActivities", "label": "Operating Cash Flow",
                        "statement": "cash", "dimension": None,
                        "period": {"type": "duration", "start": "2026-01-01", "end": "2026-09-30", "span": "9M"},
                        "value": 600_000_000, "unit_scale": 1, "currency": "USD", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": None, "row": None, "col": None},
                    }
                ],
                "warnings": [],
            }
        ),
        encoding="utf-8",
    )
    map_p = ws / "data" / "actuals" / "SUB" / "mapping.json"
    base_map = {
        "schema_version": 1, "ticker": "SUB",
        "model_basis": {"fiscal_year_end_month": 12, "percent_storage": "fraction", "sheets": {"Model": {"currency": "USD", "unit_scale": 1_000_000, "status": "confirmed"}}},
        "rows": [
            {
                "row_key": "Model|cash_flow|Operating Cash Flow", "sheet": "Model", "section": "cash_flow",
                "label": "Operating Cash Flow", "row_hint": 4, "row_type": "flow", "role": "fill",
                "value_kind": "money", "scale": None, "sign": 1, "percent_storage": None, "status": "confirmed",
                "sources": [{"kind": "xbrl", "concept": "us-gaap:NetCashProvidedByUsedInOperatingActivities"}],
            }
        ],
    }

    # Case A: D4 is listed in pending_cells (unfilled during prior rollover) -> MUST NOT be used as subtrahend
    map_p.write_text(json.dumps({**base_map, "pending_cells": ["Model!D4"]}), encoding="utf-8")
    fp_const = model_fingerprint.build_fingerprint(model_const, ticker="SUB")
    res_pending = model_actuals_autofill.build_plan(workspace_dir=ws, ticker="SUB", fingerprint=fp_const, periods_args=["FY2026Q3"])
    assert res_pending["skipped"] is True and res_pending["filled_cells"] == 0
    assert "D4" in res_pending["report_md"] and "pending_cells" in res_pending["report_md"]

    # Case B: D4 is a cached formula NOT in pending_cells -> ALSO rejected per R4 Item 3
    map_p.write_text(json.dumps(base_map), encoding="utf-8")
    fp_formula = model_fingerprint.build_fingerprint(model_formula, ticker="SUB")
    res_formula = model_actuals_autofill.build_plan(workspace_dir=ws, ticker="SUB", fingerprint=fp_formula, periods_args=["FY2026Q3"])
    assert res_formula["skipped"] is True and res_formula["filled_cells"] == 0
    assert "D4" in res_formula["report_md"] and "无论有无缓存均不作差分减数" in res_formula["report_md"]

    # Case C: D4 is a confirmed actual constant NOT in pending_cells -> ALLOWED (600 - 300 = 300)
    res_ok = model_actuals_autofill.build_plan(workspace_dir=ws, ticker="SUB", fingerprint=fp_const, periods_args=["FY2026Q3"])
    assert res_ok["skipped"] is False and res_ok["filled_cells"] == 1
    assert any(e["cell"] == "E4" and e["value"] == pytest.approx(300.0) for e in res_ok["plan"]["cell_edits"])


def test_r2_3_already_actual_column_uncached_formula_never_overwritten(tmp_path: Path) -> None:
    """Item 3 + R3 Item 4: formula cell in an ALREADY-ACTUAL column (even with cached_value=None) is NEVER overwritten."""
    ws = tmp_path / "ws_r2_3"
    model_p = _build_small_model(
        ws / "model" / "UF-model-v01.xlsx",
        sheet_name="Model",
        a1_text="USD MM",
        period_headers=["2Q26", "3Q26"],
        sections=[
            (
                "Income Statement",
                [
                    # D4 has a formula with NO cached_value in an actual column ("3Q26")!
                    {"label": "Revenue", "values": {"2Q26": 100.0}, "formulas": {"3Q26": "=C4*1.1"}},
                ],
            )
        ],
    )
    snap_p = ws / "data" / "actuals" / "UF" / "2026Q3.snapshot.json"
    snap_p.parent.mkdir(parents=True, exist_ok=True)
    snap_p.write_text(
        json.dumps(
            {
                "schema_version": 1, "ticker": "UF", "period": "2026Q3", "fiscal_year_end_month": 12,
                "sources": [{"source_id": "10-Q", "kind": "xbrl", "form": "10-Q", "path": "data/filings/UF/cf.json"}],
                "facts": [
                    {
                        "fact_id": "f1", "source_id": "10-Q", "concept": "us-gaap:Revenues", "label": "Revenue",
                        "statement": "income", "dimension": None,
                        "period": {"type": "duration", "start": "2026-07-01", "end": "2026-09-30", "span": "3M"},
                        "value": 120_000_000, "unit_scale": 1, "currency": "USD", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": None, "row": None, "col": None},
                    }
                ],
                "warnings": [],
            }
        ),
        encoding="utf-8",
    )
    map_p = ws / "data" / "actuals" / "UF" / "mapping.json"
    map_p.write_text(
        json.dumps(
            {
                "schema_version": 1, "ticker": "UF",
                "model_basis": {"fiscal_year_end_month": 12, "percent_storage": "fraction", "sheets": {"Model": {"currency": "USD", "unit_scale": 1_000_000, "status": "confirmed"}}},
                "rows": [
                    {
                        "row_key": "Model|income_statement|Revenue", "sheet": "Model", "section": "income_statement",
                        "label": "Revenue", "row_hint": 4, "row_type": "flow", "role": "fill", "value_kind": "money",
                        "scale": None, "sign": 1, "percent_storage": None, "status": "confirmed",
                        "sources": [{"kind": "xbrl", "concept": "us-gaap:Revenues"}],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    fp = model_fingerprint.build_fingerprint(model_p, ticker="UF")
    assert fp["sheets"]["Model"]["cells"]["D4"]["category"] == "formula"
    assert fp["sheets"]["Model"]["cells"]["D4"]["cached_value"] is None
    res = model_actuals_autofill.build_plan(workspace_dir=ws, ticker="UF", fingerprint=fp, periods_args=["FY2026Q3"])
    assert res["skipped"] is True and res["filled_cells"] == 0
    assert res["conflict_existing_value"] == 1
    assert "与模型现有值不同" in res["report_md"] and "=C4*1.1" in res["report_md"]


def test_r2_4_unknown_currency_money_and_per_share_not_written(tmp_path: Path) -> None:
    """Item 4: money & per_share facts with currency=None are never written and go pending."""
    ws = tmp_path / "ws_r2_4"
    model_p = _build_small_model(
        ws / "model" / "NCY-model-v01.xlsx",
        sheet_name="Model",
        a1_text="USD MM",
        period_headers=["2Q26", "3Q26E"],
        sections=[
            (
                "Income Statement",
                [
                    {"label": "Revenue", "values": {"2Q26": 100.0, "3Q26E": 110.0}},
                    {"label": "Diluted EPS", "values": {"2Q26": 1.0, "3Q26E": 1.1}},
                ],
            )
        ],
    )
    snap_p = ws / "data" / "actuals" / "NCY" / "2026Q3.snapshot.json"
    snap_p.parent.mkdir(parents=True, exist_ok=True)
    snap_p.write_text(
        json.dumps(
            {
                "schema_version": 1, "ticker": "NCY", "period": "2026Q3", "fiscal_year_end_month": 12,
                "sources": [{"source_id": "10-Q", "kind": "xbrl", "form": "10-Q", "path": "data/filings/NCY/cf.json"}],
                "facts": [
                    {
                        "fact_id": "f1", "source_id": "10-Q", "concept": "us-gaap:Revenues", "label": "Revenue",
                        "statement": "income", "dimension": None,
                        "period": {"type": "duration", "start": "2026-07-01", "end": "2026-09-30", "span": "3M"},
                        "value": 120_000_000, "unit_scale": 1, "currency": None, "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": None, "row": None, "col": None},
                    },
                    {
                        "fact_id": "f2", "source_id": "10-Q", "concept": "us-gaap:EarningsPerShareDiluted", "label": "Diluted EPS",
                        "statement": "income", "dimension": None,
                        "period": {"type": "duration", "start": "2026-07-01", "end": "2026-09-30", "span": "3M"},
                        "value": 1.25, "unit_scale": 1, "currency": None, "value_kind": "per_share",
                        "derived": False, "restated": False, "locator": {"table": None, "row": None, "col": None},
                    },
                ],
                "warnings": [],
            }
        ),
        encoding="utf-8",
    )
    map_p = ws / "data" / "actuals" / "NCY" / "mapping.json"
    map_p.write_text(
        json.dumps(
            {
                "schema_version": 1, "ticker": "NCY",
                "model_basis": {"fiscal_year_end_month": 12, "percent_storage": "fraction", "sheets": {"Model": {"currency": "USD", "unit_scale": 1_000_000, "status": "confirmed"}}},
                "rows": [
                    {
                        "row_key": "Model|income_statement|Revenue", "sheet": "Model", "section": "income_statement",
                        "label": "Revenue", "row_hint": 4, "row_type": "flow", "role": "fill", "value_kind": "money",
                        "scale": None, "sign": 1, "percent_storage": None, "status": "confirmed",
                        "sources": [{"kind": "xbrl", "concept": "us-gaap:Revenues"}],
                    },
                    {
                        "row_key": "Model|income_statement|Diluted EPS", "sheet": "Model", "section": "income_statement",
                        "label": "Diluted EPS", "row_hint": 5, "row_type": "eps", "role": "fill", "value_kind": "per_share",
                        "scale": 1, "sign": 1, "percent_storage": None, "status": "confirmed",
                        "sources": [{"kind": "xbrl", "concept": "us-gaap:EarningsPerShareDiluted"}],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    fp = model_fingerprint.build_fingerprint(model_p, ticker="NCY")
    res = model_actuals_autofill.build_plan(workspace_dir=ws, ticker="NCY", fingerprint=fp, periods_args=["FY2026Q3"])
    assert res["skipped"] is True and res["filled_cells"] == 0
    assert res["pending_items"] == 2
    assert "currency 为空" in res["report_md"]


def test_r2_5_newer_snapshot_diff_preferred_and_conflict_goes_pending(tmp_path: Path) -> None:
    """Item 5: newer snapshot cumulative diff beats older derived when equal, and goes pending with both values when conflicting."""
    ws = tmp_path / "ws_r2_5"
    model_p = _build_small_model(
        ws / "model" / "SNP-model-v01.xlsx",
        sheet_name="Model",
        a1_text="USD MM",
        period_headers=["3Q25", "4Q25E"],
        sections=[
            (
                "Income Statement",
                [
                    {"label": "Revenue", "values": {"3Q25": 100.0, "4Q25E": 110.0}},
                    {"label": "Operating Expense", "values": {"3Q25": 40.0, "4Q25E": 45.0}},
                ],
            )
        ],
    )
    snap_dir = ws / "data" / "actuals" / "SNP"
    snap_dir.mkdir(parents=True, exist_ok=True)
    # Older snapshot (2025Q4): pre-derived Q4 Revenue = 100, OpEx = 50
    (snap_dir / "2025Q4.snapshot.json").write_text(
        json.dumps(
            {
                "schema_version": 1, "ticker": "SNP", "period": "2025Q4", "fiscal_year_end_month": 12,
                "sources": [{"source_id": "10-K-OLD", "kind": "xbrl", "form": "10-K", "accession_no": "0001-26-0001", "path": "data/filings/SNP/old.json"}],
                "facts": [
                    {
                        "fact_id": "f1", "source_id": "10-K-OLD", "concept": "us-gaap:Revenues", "label": "Revenue",
                        "statement": "income", "dimension": None,
                        "period": {"type": "duration", "start": "2025-10-01", "end": "2025-12-31", "span": "3M"},
                        "value": 100_000_000, "unit_scale": 1, "currency": "USD", "value_kind": "money",
                        "derived": True, "derivation_method": "FY_minus_9M", "restated": False,
                        "locator": {"table": None, "row": None, "col": None},
                    },
                    {
                        "fact_id": "f2", "source_id": "10-K-OLD", "concept": "us-gaap:OperatingExpenses", "label": "Operating Expense",
                        "statement": "income", "dimension": None,
                        "period": {"type": "duration", "start": "2025-10-01", "end": "2025-12-31", "span": "3M"},
                        "value": 50_000_000, "unit_scale": 1, "currency": "USD", "value_kind": "money",
                        "derived": True, "derivation_method": "FY_minus_9M", "restated": False,
                        "locator": {"table": None, "row": None, "col": None},
                    },
                ],
                "warnings": [],
            }
        ),
        encoding="utf-8",
    )
    # Newer snapshot (2026Q1): cumulative FY & 9M for 2025 -> Revenue diff = 500 - 400 = 100 (agrees!),
    # OpEx diff = 220 - 150 = 70 (conflicts with old derived 50!)
    (snap_dir / "2026Q1.snapshot.json").write_text(
        json.dumps(
            {
                "schema_version": 1, "ticker": "SNP", "period": "2026Q1", "fiscal_year_end_month": 12,
                "sources": [{"source_id": "10-K-NEW", "kind": "xbrl", "form": "10-K", "accession_no": "0001-26-0099", "path": "data/filings/SNP/new.json"}],
                "facts": [
                    {
                        "fact_id": "g0", "source_id": "10-K-NEW", "concept": "us-gaap:Revenues", "label": "Revenue",
                        "statement": "income", "dimension": None,
                        "period": {"type": "duration", "start": "2026-01-01", "end": "2026-03-31", "span": "3M"},
                        "value": 130_000_000, "unit_scale": 1, "currency": "USD", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": None, "row": None, "col": None},
                    },
                    {
                        "fact_id": "g1", "source_id": "10-K-NEW", "concept": "us-gaap:Revenues", "label": "Revenue",
                        "statement": "income", "dimension": None,
                        "period": {"type": "duration", "start": "2025-01-01", "end": "2025-12-31", "span": "12M"},
                        "value": 500_000_000, "unit_scale": 1, "currency": "USD", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": None, "row": None, "col": None},
                    },
                    {
                        "fact_id": "g2", "source_id": "10-K-NEW", "concept": "us-gaap:Revenues", "label": "Revenue",
                        "statement": "income", "dimension": None,
                        "period": {"type": "duration", "start": "2025-01-01", "end": "2025-09-30", "span": "9M"},
                        "value": 400_000_000, "unit_scale": 1, "currency": "USD", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": None, "row": None, "col": None},
                    },
                    {
                        "fact_id": "g3", "source_id": "10-K-NEW", "concept": "us-gaap:OperatingExpenses", "label": "Operating Expense",
                        "statement": "income", "dimension": None,
                        "period": {"type": "duration", "start": "2025-01-01", "end": "2025-12-31", "span": "12M"},
                        "value": 220_000_000, "unit_scale": 1, "currency": "USD", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": None, "row": None, "col": None},
                    },
                    {
                        "fact_id": "g4", "source_id": "10-K-NEW", "concept": "us-gaap:OperatingExpenses", "label": "Operating Expense",
                        "statement": "income", "dimension": None,
                        "period": {"type": "duration", "start": "2025-01-01", "end": "2025-09-30", "span": "9M"},
                        "value": 150_000_000, "unit_scale": 1, "currency": "USD", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": None, "row": None, "col": None},
                    },
                ],
                "warnings": [],
            }
        ),
        encoding="utf-8",
    )
    (snap_dir / "mapping.json").write_text(
        json.dumps(
            {
                "schema_version": 1, "ticker": "SNP",
                "model_basis": {"fiscal_year_end_month": 12, "percent_storage": "fraction", "sheets": {"Model": {"currency": "USD", "unit_scale": 1_000_000, "status": "confirmed"}}},
                "rows": [
                    {
                        "row_key": "Model|income_statement|Revenue", "sheet": "Model", "section": "income_statement",
                        "label": "Revenue", "row_hint": 4, "row_type": "flow", "role": "fill", "value_kind": "money",
                        "scale": None, "sign": 1, "percent_storage": None, "status": "confirmed",
                        "sources": [{"kind": "xbrl", "concept": "us-gaap:Revenues"}],
                    },
                    {
                        "row_key": "Model|income_statement|Operating Expense", "sheet": "Model", "section": "income_statement",
                        "label": "Operating Expense", "row_hint": 5, "row_type": "flow", "role": "fill", "value_kind": "money",
                        "scale": None, "sign": 1, "percent_storage": None, "status": "confirmed",
                        "sources": [{"kind": "xbrl", "concept": "us-gaap:OperatingExpenses"}],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    fp = model_fingerprint.build_fingerprint(model_p, ticker="SNP")
    res = model_actuals_autofill.build_plan(workspace_dir=ws, ticker="SNP", fingerprint=fp, periods_args=["FY2025Q4"])
    assert res["skipped"] is False and res["filled_cells"] == 1
    by_cell = {e["cell"]: e for e in res["plan"]["cell_edits"]}
    # Revenue agrees (100 == 100) -> uses newer snapshot (acc 0001-26-0099)
    assert by_cell["D4"]["value"] == pytest.approx(100.0)
    assert "0001-26-0099" in by_cell["D4"]["note"]
    # Operating Expense conflicts (old derived 50 vs new diff 70) -> NOT written, BOTH numbers listed in report
    assert "D5" not in by_cell
    assert "50" in res["report_md"] and "70" in res["report_md"] and "不一致" in res["report_md"]


def test_r2_6_annual_26e_converts_to_fy26_and_ratio_forecast_formula_preserved(tmp_path: Path) -> None:
    """Item 6: annual '26E' becomes 'FY26' (recognized by model_edit -> rollover_actual_cells); ratio forecast formula preserved."""
    ws = tmp_path / "ws_r2_6"
    model_p = _build_small_model(
        ws / "model" / "C03-model-v01.xlsx",
        sheet_name="Model",
        a1_text="USD MM",
        period_headers=["FY25", "26E"],
        sections=[
            (
                "Income Statement",
                [
                    {"label": "Revenue", "values": {"FY25": 100.0, "26E": 110.0}, "formulas": {"26E": "=C4*1.1"}},
                    {
                        # Ratio row with constant actual in FY25, but a FORECAST FORMULA in 26E -> must NOT overwrite!
                        "label": "Adjusted Margin",
                        "num_fmt": "0.0%",
                        "values": {"FY25": 0.15, "26E": 0.16},
                        "formulas": {"26E": "=C5+0.01"},
                    },
                ],
            )
        ],
    )
    snap_p = ws / "data" / "actuals" / "C03" / "FY2026.snapshot.json"
    snap_p.parent.mkdir(parents=True, exist_ok=True)
    snap_p.write_text(
        json.dumps(
            {
                "schema_version": 1, "ticker": "C03", "period": "FY2026", "fiscal_year_end_month": 12,
                "sources": [{"source_id": "10-K", "kind": "xbrl", "form": "10-K", "path": "data/filings/C03/cf.json"}],
                "facts": [
                    {
                        "fact_id": "f1", "source_id": "10-K", "concept": "us-gaap:Revenues", "label": "Revenue",
                        "statement": "income", "dimension": None,
                        "period": {"type": "duration", "start": "2026-01-01", "end": "2026-12-31", "span": "12M"},
                        "value": 125_000_000, "unit_scale": 1, "currency": "USD", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": None, "row": None, "col": None},
                    },
                    {
                        "fact_id": "f2", "source_id": "10-K", "concept": "c03:AdjustedMargin", "label": "Adjusted Margin",
                        "statement": "income", "dimension": None,
                        "period": {"type": "duration", "start": "2026-01-01", "end": "2026-12-31", "span": "12M"},
                        "value": 18.0, "unit_scale": 0.01, "currency": None, "value_kind": "percent",
                        "derived": False, "restated": False, "locator": {"table": None, "row": None, "col": None},
                    },
                ],
                "warnings": [],
            }
        ),
        encoding="utf-8",
    )
    map_p = ws / "data" / "actuals" / "C03" / "mapping.json"
    map_p.write_text(
        json.dumps(
            {
                "schema_version": 1, "ticker": "C03",
                "model_basis": {"fiscal_year_end_month": 12, "percent_storage": "fraction", "sheets": {"Model": {"currency": "USD", "unit_scale": 1_000_000, "status": "confirmed"}}},
                "rows": [
                    {
                        "row_key": "Model|income_statement|Revenue", "sheet": "Model", "section": "income_statement",
                        "label": "Revenue", "row_hint": 4, "row_type": "flow", "role": "fill", "value_kind": "money",
                        "scale": None, "sign": 1, "percent_storage": None, "status": "confirmed",
                        "sources": [{"kind": "xbrl", "concept": "us-gaap:Revenues"}],
                    },
                    {
                        "row_key": "Model|income_statement|Adjusted Margin", "sheet": "Model", "section": "income_statement",
                        "label": "Adjusted Margin", "row_hint": 5, "row_type": "ratio", "role": "fill", "value_kind": "percent",
                        "scale": None, "sign": 1, "percent_storage": "fraction", "status": "confirmed",
                        "sources": [{"kind": "xbrl", "concept": "c03:AdjustedMargin"}],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    plan_p = ws / "out" / "plan.json"
    rep_p = ws / "out" / "report.md"
    r_plan = _run_cli(
        "plan", "--workspace-dir", str(ws), "--ticker", "C03", "--model", str(model_p),
        "--periods", "FY2026", "--out", str(plan_p), "--report", str(rep_p),
    )
    assert r_plan.returncode == 0, r_plan.stderr
    plan_doc = json.loads(plan_p.read_text(encoding="utf-8"))
    by_cell = {e["cell"]: e for e in plan_doc["cell_edits"]}
    assert by_cell["D2"]["value"] == "FY26"  # editor-recognized annual form (NOT bare "26")
    assert by_cell["D4"]["value"] == pytest.approx(125.0)
    assert "D5" not in by_cell  # ratio forecast formula preserved!
    assert "比率行目标格当前为预测公式" in rep_p.read_text(encoding="utf-8")

    # Real model_edit.py apply recognizes "FY26" and registers D4 in rollover_actual_cells!
    cand_p = ws / "model" / "C03-model-v02.xlsx"
    cm_p = ws / "out" / "cm.json"
    r_app = _run_model_edit_apply(
        workspace_dir=ws, ticker="C03", baseline=model_p, plan_path=plan_p, out_path=cand_p, coord_map_out=cm_p,
    )
    assert r_app.returncode == 0, r_app.stderr
    cm_doc = json.loads(cm_p.read_text(encoding="utf-8"))
    assert cm_doc["rollover_actual_cells"] == {"Model": ["D4"]}
    wb_after = openpyxl.load_workbook(cand_p, data_only=False)
    try:
        assert wb_after["Model"]["D2"].value == "FY26"
        assert wb_after["Model"]["D5"].value == "=C5+0.01"  # formula untouched
    finally:
        wb_after.close()


def test_r2_7_declared_basis_without_fye_does_not_skip_non_dec_fye_check(tmp_path: Path) -> None:
    """Item 7 (grok): model_basis declared without fiscal_year_end_month must NOT treat fallback 12 as declared."""
    import model_basis

    ws = tmp_path / "ws_r2_7"
    # Header omits FYE; declare currency/unit_scale WITHOUT fiscal_year_end_month
    model_basis.declare_model_basis(workspace_dir=ws, ticker="FYE", sheet="Model", currency="CNY", unit_scale=1_000_000)

    # Model with NO matching historical values to confirm March FYE -> must refuse & go pending!
    model_p = _build_small_model(
        ws / "model" / "FYE-model-v01.xlsx",
        sheet_name="Model",
        a1_text="RMB MM",  # NO explicit FYE in header
        period_headers=["2QFY26", "2QFY27E"],
        sections=[("Income Statement", [{"label": "Revenue", "values": {"2QFY26": 99999.0, "2QFY27E": 200.0}}])],
    )
    snap_p = ws / "data" / "actuals" / "FYE" / "FY2027Q2.snapshot.json"
    snap_p.parent.mkdir(parents=True, exist_ok=True)
    snap_p.write_text(
        json.dumps(
            {
                "schema_version": 1, "ticker": "FYE", "period": "FY2027Q2", "fiscal_year_end_month": 3,
                "sources": [{"source_id": "6-K", "kind": "table", "form": "6-K", "path": "data/filings/FYE/r.md"}],
                "facts": [
                    {
                        "fact_id": "f1", "source_id": "6-K", "concept": None, "label": "Revenue", "statement": "income",
                        "dimension": None, "period": {"type": "duration", "start": "2025-07-01", "end": "2025-09-30", "span": "3M"},
                        "value": 250.0, "unit_scale": 1_000_000, "currency": "CNY", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": "IS", "row": 1, "col": 1},
                    },
                    {
                        "fact_id": "f2", "source_id": "6-K", "concept": None, "label": "Revenue", "statement": "income",
                        "dimension": None, "period": {"type": "duration", "start": "2026-07-01", "end": "2026-09-30", "span": "3M"},
                        "value": 280.0, "unit_scale": 1_000_000, "currency": "CNY", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": "IS", "row": 1, "col": 2},
                    },
                ],
                "warnings": [],
            }
        ),
        encoding="utf-8",
    )
    map_p = ws / "data" / "actuals" / "FYE" / "mapping.json"
    map_p.write_text(
        json.dumps(
            {
                "schema_version": 1, "ticker": "FYE",
                "model_basis": {"fiscal_year_end_month": 3, "percent_storage": "fraction", "sheets": {"Model": {"currency": "CNY", "unit_scale": 1_000_000, "status": "confirmed"}}},
                "rows": [
                    {
                        "row_key": "Model|income_statement|Revenue", "sheet": "Model", "section": "income_statement",
                        "label": "Revenue", "row_hint": 4, "row_type": "flow", "role": "fill", "value_kind": "money",
                        "scale": None, "sign": 1, "percent_storage": None, "status": "confirmed",
                        "sources": [{"kind": "table", "table": "IS", "statement": "income", "label": "Revenue", "dimension": None}],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    # Case A: historical value 99999 != 250 -> cannot confirm March FYE -> refused (does NOT silently default to 12!)
    fp_bad = model_fingerprint.build_fingerprint(model_p, ticker="FYE")
    res_bad = model_actuals_autofill.build_plan(workspace_dir=ws, ticker="FYE", fingerprint=fp_bad, periods_args=["FY2027Q2"])
    assert res_bad["skipped"] is True and res_bad["filled_cells"] == 0
    assert "历史数值比对无法唯一确认" in res_bad["report_md"]

    # Case B: historical value matches 250 at 2QFY26 (2025-07-01..2025-09-30) -> confirms March FYE & fills 280!
    model_ok = _build_small_model(
        ws / "model" / "FYE-model-v02.xlsx",
        sheet_name="Model",
        a1_text="RMB MM",
        period_headers=["2QFY26", "2QFY27E"],
        sections=[("Income Statement", [{"label": "Revenue", "values": {"2QFY26": 250.0, "2QFY27E": 260.0}}])],
    )
    fp_ok = model_fingerprint.build_fingerprint(model_ok, ticker="FYE")
    res_ok = model_actuals_autofill.build_plan(workspace_dir=ws, ticker="FYE", fingerprint=fp_ok, periods_args=["FY2027Q2"])
    assert res_ok["skipped"] is False and res_ok["filled_cells"] == 1
    assert any(e["cell"] == "D4" and e["value"] == pytest.approx(280.0) for e in res_ok["plan"]["cell_edits"])


# ---------------------------------------------------------------------------
# 4. Round-3 review fixes (4 targeted safety guards)
# ---------------------------------------------------------------------------


def test_r3_1a_old_direct_vs_new_diff_conflict_goes_pending_with_all_values(tmp_path: Path) -> None:
    """R3 Item 1a: old snapshot direct value 100 vs new snapshot cumulative diff 130 -> pending listing both."""
    ws = tmp_path / "ws_r3_1a"
    model_p = _build_small_model(
        ws / "model" / "CMP-model-v01.xlsx",
        sheet_name="Model",
        a1_text="USD MM",
        period_headers=["3Q25", "4Q25E"],
        sections=[
            (
                "Income Statement",
                [
                    {"label": "Revenue", "values": {"3Q25": 90.0, "4Q25E": 110.0}},
                    {"label": "Gross Profit", "values": {"3Q25": 50.0, "4Q25E": 60.0}},
                ],
            )
        ],
    )
    snap_dir = ws / "data" / "actuals" / "CMP"
    snap_dir.mkdir(parents=True, exist_ok=True)
    # Older snapshot (2025Q4): direct Revenue = 100, direct Gross Profit = 200
    (snap_dir / "2025Q4.snapshot.json").write_text(
        json.dumps(
            {
                "schema_version": 1, "ticker": "CMP", "period": "2025Q4", "fiscal_year_end_month": 12,
                "sources": [{"source_id": "10-Q-OLD", "kind": "xbrl", "form": "10-Q", "accession_no": "0001-25-0001", "path": "data/filings/CMP/old.json"}],
                "facts": [
                    {
                        "fact_id": "f1", "source_id": "10-Q-OLD", "concept": "us-gaap:Revenues", "label": "Revenue",
                        "statement": "income", "dimension": None,
                        "period": {"type": "duration", "start": "2025-10-01", "end": "2025-12-31", "span": "3M"},
                        "value": 100_000_000, "unit_scale": 1, "currency": "USD", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": None, "row": None, "col": None},
                    },
                    {
                        "fact_id": "f2", "source_id": "10-Q-OLD", "concept": "us-gaap:GrossProfit", "label": "Gross Profit",
                        "statement": "income", "dimension": None,
                        "period": {"type": "duration", "start": "2025-10-01", "end": "2025-12-31", "span": "3M"},
                        "value": 200_000_000, "unit_scale": 1, "currency": "USD", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": None, "row": None, "col": None},
                    },
                ],
                "warnings": [],
            }
        ),
        encoding="utf-8",
    )
    # Newer snapshot (2026Q1): Revenue cumulative FY=530, 9M=400 -> diff=130 (conflicts with old direct 100!);
    # Gross Profit cumulative FY=800, 9M=600 -> diff=200 (agrees with old direct 200 -> writes newer snapshot!)
    (snap_dir / "2026Q1.snapshot.json").write_text(
        json.dumps(
            {
                "schema_version": 1, "ticker": "CMP", "period": "2026Q1", "fiscal_year_end_month": 12,
                "sources": [{"source_id": "10-K-NEW", "kind": "xbrl", "form": "10-K", "accession_no": "0001-26-0099", "path": "data/filings/CMP/new.json"}],
                "facts": [
                    {
                        "fact_id": "g1", "source_id": "10-K-NEW", "concept": "us-gaap:Revenues", "label": "Revenue",
                        "statement": "income", "dimension": None,
                        "period": {"type": "duration", "start": "2025-01-01", "end": "2025-12-31", "span": "12M"},
                        "value": 530_000_000, "unit_scale": 1, "currency": "USD", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": None, "row": None, "col": None},
                    },
                    {
                        "fact_id": "g2", "source_id": "10-K-NEW", "concept": "us-gaap:Revenues", "label": "Revenue",
                        "statement": "income", "dimension": None,
                        "period": {"type": "duration", "start": "2025-01-01", "end": "2025-09-30", "span": "9M"},
                        "value": 400_000_000, "unit_scale": 1, "currency": "USD", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": None, "row": None, "col": None},
                    },
                    {
                        "fact_id": "g3", "source_id": "10-K-NEW", "concept": "us-gaap:GrossProfit", "label": "Gross Profit",
                        "statement": "income", "dimension": None,
                        "period": {"type": "duration", "start": "2025-01-01", "end": "2025-12-31", "span": "12M"},
                        "value": 800_000_000, "unit_scale": 1, "currency": "USD", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": None, "row": None, "col": None},
                    },
                    {
                        "fact_id": "g4", "source_id": "10-K-NEW", "concept": "us-gaap:GrossProfit", "label": "Gross Profit",
                        "statement": "income", "dimension": None,
                        "period": {"type": "duration", "start": "2025-01-01", "end": "2025-09-30", "span": "9M"},
                        "value": 600_000_000, "unit_scale": 1, "currency": "USD", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": None, "row": None, "col": None},
                    },
                ],
                "warnings": [],
            }
        ),
        encoding="utf-8",
    )
    (snap_dir / "mapping.json").write_text(
        json.dumps(
            {
                "schema_version": 1, "ticker": "CMP",
                "model_basis": {"fiscal_year_end_month": 12, "percent_storage": "fraction", "sheets": {"Model": {"currency": "USD", "unit_scale": 1_000_000, "status": "confirmed"}}},
                "rows": [
                    {
                        "row_key": "Model|income_statement|Revenue", "sheet": "Model", "section": "income_statement",
                        "label": "Revenue", "row_hint": 4, "row_type": "flow", "role": "fill", "value_kind": "money",
                        "scale": None, "sign": 1, "percent_storage": None, "status": "confirmed",
                        "sources": [{"kind": "xbrl", "concept": "us-gaap:Revenues"}],
                    },
                    {
                        "row_key": "Model|income_statement|Gross Profit", "sheet": "Model", "section": "income_statement",
                        "label": "Gross Profit", "row_hint": 5, "row_type": "flow", "role": "fill", "value_kind": "money",
                        "scale": None, "sign": 1, "percent_storage": None, "status": "confirmed",
                        "sources": [{"kind": "xbrl", "concept": "us-gaap:GrossProfit"}],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    fp = model_fingerprint.build_fingerprint(model_p, ticker="CMP")
    res = model_actuals_autofill.build_plan(workspace_dir=ws, ticker="CMP", fingerprint=fp, periods_args=["FY2025Q4"])
    assert res["skipped"] is False and res["filled_cells"] == 1
    by_cell = {e["cell"]: e for e in res["plan"]["cell_edits"]}
    # Revenue: old direct 100 vs new diff 130 -> NOT written, both values + sources + snapshots listed in report
    assert "D4" not in by_cell
    rep = res["report_md"]
    assert "100" in rep and "130" in rep and "10-Q-OLD" in rep and "10-K-NEW" in rep
    assert "2025Q4.snapshot.json" in rep and "2026Q1.snapshot.json" in rep
    # Gross Profit: old direct 200 == new diff 200 -> writes newer snapshot (acc 0001-26-0099)
    assert by_cell["D5"]["value"] == pytest.approx(200.0)
    assert "0001-26-0099" in by_cell["D5"]["note"]


def test_r3_1b_preferred_source_old_diff_vs_table_new_diff_conflict_goes_pending(tmp_path: Path) -> None:
    """R3 Item 1b: preferred XBRL source old diff 100 vs secondary table source new diff 130 -> pending listing both."""
    ws = tmp_path / "ws_r3_1b"
    model_p = _build_small_model(
        ws / "model" / "SRC-model-v01.xlsx",
        sheet_name="Model",
        a1_text="USD MM",
        period_headers=["3Q25", "4Q25E"],
        sections=[("Income Statement", [{"label": "Revenue", "values": {"3Q25": 90.0, "4Q25E": 110.0}}])],
    )
    snap_dir = ws / "data" / "actuals" / "SRC"
    snap_dir.mkdir(parents=True, exist_ok=True)
    # Older snapshot (2025Q4): preferred XBRL source cumulative FY=500, 9M=400 -> diff=100
    (snap_dir / "2025Q4.snapshot.json").write_text(
        json.dumps(
            {
                "schema_version": 1, "ticker": "SRC", "period": "2025Q4", "fiscal_year_end_month": 12,
                "sources": [{"source_id": "10-K-OLD", "kind": "xbrl", "form": "10-K", "path": "data/filings/SRC/old.json"}],
                "facts": [
                    {
                        "fact_id": "x1", "source_id": "10-K-OLD", "concept": "us-gaap:Revenues", "label": "Revenue",
                        "statement": "income", "dimension": None,
                        "period": {"type": "duration", "start": "2025-01-01", "end": "2025-12-31", "span": "12M"},
                        "value": 500_000_000, "unit_scale": 1, "currency": "USD", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": None, "row": None, "col": None},
                    },
                    {
                        "fact_id": "x2", "source_id": "10-K-OLD", "concept": "us-gaap:Revenues", "label": "Revenue",
                        "statement": "income", "dimension": None,
                        "period": {"type": "duration", "start": "2025-01-01", "end": "2025-09-30", "span": "9M"},
                        "value": 400_000_000, "unit_scale": 1, "currency": "USD", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": None, "row": None, "col": None},
                    },
                ],
                "warnings": [],
            }
        ),
        encoding="utf-8",
    )
    # Newer snapshot (2026Q1): table source cumulative FY=530, 9M=400 -> diff=130
    (snap_dir / "2026Q1.snapshot.json").write_text(
        json.dumps(
            {
                "schema_version": 1, "ticker": "SRC", "period": "2026Q1", "fiscal_year_end_month": 12,
                "sources": [{"source_id": "8-K-NEW", "kind": "table", "form": "8-K", "path": "data/filings/SRC/new.md"}],
                "facts": [
                    {
                        "fact_id": "t1", "source_id": "8-K-NEW", "concept": None, "label": "Revenue",
                        "statement": "income", "dimension": None,
                        "period": {"type": "duration", "start": "2025-01-01", "end": "2025-12-31", "span": "12M"},
                        "value": 530.0, "unit_scale": 1_000_000, "currency": "USD", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": "IS", "row": 1, "col": 1},
                    },
                    {
                        "fact_id": "t2", "source_id": "8-K-NEW", "concept": None, "label": "Revenue",
                        "statement": "income", "dimension": None,
                        "period": {"type": "duration", "start": "2025-01-01", "end": "2025-09-30", "span": "9M"},
                        "value": 400.0, "unit_scale": 1_000_000, "currency": "USD", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": "IS", "row": 1, "col": 2},
                    },
                ],
                "warnings": [],
            }
        ),
        encoding="utf-8",
    )
    (snap_dir / "mapping.json").write_text(
        json.dumps(
            {
                "schema_version": 1, "ticker": "SRC",
                "model_basis": {"fiscal_year_end_month": 12, "percent_storage": "fraction", "sheets": {"Model": {"currency": "USD", "unit_scale": 1_000_000, "status": "confirmed"}}},
                "rows": [
                    {
                        "row_key": "Model|income_statement|Revenue", "sheet": "Model", "section": "income_statement",
                        "label": "Revenue", "row_hint": 4, "row_type": "flow", "role": "fill", "value_kind": "money",
                        "scale": None, "sign": 1, "percent_storage": None, "status": "confirmed",
                        "sources": [
                            {"kind": "xbrl", "concept": "us-gaap:Revenues"},
                            {"kind": "table", "table": "IS", "statement": "income", "label": "Revenue", "dimension": None},
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    fp = model_fingerprint.build_fingerprint(model_p, ticker="SRC")
    res = model_actuals_autofill.build_plan(workspace_dir=ws, ticker="SRC", fingerprint=fp, periods_args=["FY2025Q4"])
    assert res["skipped"] is True and res["filled_cells"] == 0
    rep = res["report_md"]
    assert "100" in rep and "130" in rep and "10-K-OLD" in rep and "8-K-NEW" in rep
    assert "2025Q4.snapshot.json" in rep and "2026Q1.snapshot.json" in rep


def test_r3_2a_value_match_inferred_fye_does_not_skip_historical_verification(tmp_path: Path) -> None:
    """R3 Item 2a: model_basis entry persisted with confirmed_by='value_match' must NOT skip historical FYE check."""
    import model_basis

    ws = tmp_path / "ws_r3_2a"
    # Auto-inferred basis (confirmed_by="value_match") WITH fiscal_year_end_month=3
    model_basis.record_inferred_model_basis(
        workspace_dir=ws,
        ticker="INF",
        sheet="Model",
        currency="CNY",
        unit_scale=1_000_000,
        evidence=[{"row": "Revenue", "period": "2QFY26"}],
        fiscal_year_end_month=3,
    )
    model_p = _build_small_model(
        ws / "model" / "INF-model-v01.xlsx",
        sheet_name="Model",
        a1_text="RMB MM",  # Header omits FYE
        period_headers=["2QFY26", "2QFY27E"],
        sections=[("Income Statement", [{"label": "Revenue", "values": {"2QFY26": 99999.0, "2QFY27E": 200.0}}])],
    )
    snap_p = ws / "data" / "actuals" / "INF" / "FY2027Q2.snapshot.json"
    snap_p.parent.mkdir(parents=True, exist_ok=True)
    snap_p.write_text(
        json.dumps(
            {
                "schema_version": 1, "ticker": "INF", "period": "FY2027Q2", "fiscal_year_end_month": 3,
                "sources": [{"source_id": "6-K", "kind": "table", "form": "6-K", "path": "data/filings/INF/r.md"}],
                "facts": [
                    {
                        "fact_id": "f1", "source_id": "6-K", "concept": None, "label": "Revenue", "statement": "income",
                        "dimension": None, "period": {"type": "duration", "start": "2025-07-01", "end": "2025-09-30", "span": "3M"},
                        "value": 250.0, "unit_scale": 1_000_000, "currency": "CNY", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": "IS", "row": 1, "col": 1},
                    },
                    {
                        "fact_id": "f2", "source_id": "6-K", "concept": None, "label": "Revenue", "statement": "income",
                        "dimension": None, "period": {"type": "duration", "start": "2026-07-01", "end": "2026-09-30", "span": "3M"},
                        "value": 280.0, "unit_scale": 1_000_000, "currency": "CNY", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": "IS", "row": 1, "col": 2},
                    },
                ],
                "warnings": [],
            }
        ),
        encoding="utf-8",
    )
    (ws / "data" / "actuals" / "INF" / "mapping.json").write_text(
        json.dumps(
            {
                "schema_version": 1, "ticker": "INF",
                "model_basis": {"fiscal_year_end_month": 3, "percent_storage": "fraction", "sheets": {"Model": {"currency": "CNY", "unit_scale": 1_000_000, "status": "confirmed", "confirmed_by": "value_match"}}},
                "rows": [
                    {
                        "row_key": "Model|income_statement|Revenue", "sheet": "Model", "section": "income_statement",
                        "label": "Revenue", "row_hint": 4, "row_type": "flow", "role": "fill", "value_kind": "money",
                        "scale": None, "sign": 1, "percent_storage": None, "status": "confirmed",
                        "sources": [{"kind": "table", "table": "IS", "statement": "income", "label": "Revenue", "dimension": None}],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    fp = model_fingerprint.build_fingerprint(model_p, ticker="INF")
    res = model_actuals_autofill.build_plan(workspace_dir=ws, ticker="INF", fingerprint=fp, periods_args=["FY2027Q2"])
    assert res["skipped"] is True and res["filled_cells"] == 0
    assert "历史数值比对无法唯一确认" in res["report_md"]


def test_r3_2b_unknown_fye_does_not_assume_december_for_fiscal_labeled_header(tmp_path: Path) -> None:
    """R3 Item 2b: when snapshot, header, and declaration all omit FYE, fiscal-labeled '2QFY26E' goes pending (never assumes 12)."""
    ws = tmp_path / "ws_r3_2b"
    model_p = _build_small_model(
        ws / "model" / "NOF-model-v01.xlsx",
        sheet_name="Model",
        a1_text="CNY MM",  # Header omits FYE
        period_headers=["1QFY26", "2QFY26E"],
        sections=[("Income Statement", [{"label": "Revenue", "values": {"1QFY26": 100.0, "2QFY26E": 120.0}}])],
    )
    snap_p = ws / "data" / "actuals" / "NOF" / "FY2026Q2.snapshot.json"
    snap_p.parent.mkdir(parents=True, exist_ok=True)
    snap_p.write_text(
        json.dumps(
            {
                "schema_version": 1, "ticker": "NOF", "period": "FY2026Q2", "fiscal_year_end_month": None,
                "sources": [{"source_id": "6-K", "kind": "table", "form": "6-K", "path": "data/filings/NOF/r.md"}],
                "facts": [
                    {
                        "fact_id": "f1", "source_id": "6-K", "concept": None, "label": "Revenue", "statement": "income",
                        "dimension": None, "period": {"type": "duration", "start": "2026-04-01", "end": "2026-06-30", "span": "3M"},
                        "value": 150.0, "unit_scale": 1_000_000, "currency": "CNY", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": "IS", "row": 1, "col": 1},
                    }
                ],
                "warnings": [],
            }
        ),
        encoding="utf-8",
    )
    (ws / "data" / "actuals" / "NOF" / "mapping.json").write_text(
        json.dumps(
            {
                "schema_version": 1, "ticker": "NOF",
                "model_basis": {"fiscal_year_end_month": None, "percent_storage": "fraction", "sheets": {"Model": {"currency": "CNY", "unit_scale": 1_000_000, "status": "confirmed"}}},
                "rows": [
                    {
                        "row_key": "Model|income_statement|Revenue", "sheet": "Model", "section": "income_statement",
                        "label": "Revenue", "row_hint": 4, "row_type": "flow", "role": "fill", "value_kind": "money",
                        "scale": None, "sign": 1, "percent_storage": None, "status": "confirmed",
                        "sources": [{"kind": "table", "table": "IS", "statement": "income", "label": "Revenue", "dimension": None}],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    fp = model_fingerprint.build_fingerprint(model_p, ticker="NOF")
    res = model_actuals_autofill.build_plan(workspace_dir=ws, ticker="NOF", fingerprint=fp, periods_args=["FY2026Q2"])
    assert res["skipped"] is True and res["filled_cells"] == 0
    assert "不假定 12 月" in res["report_md"]


def test_r3_3_prior_round_pending_cell_recorded_and_blocked_as_next_round_subtrahend(tmp_path: Path) -> None:
    """R3 Item 3: unwritten cell in rolled-over col is recorded in mapping.json pending_cells and rejected as next-round subtrahend."""
    ws = tmp_path / "ws_r3_3"
    v1_model = _build_small_model(
        ws / "model" / "PND-model-v01.xlsx",
        sheet_name="Model",
        a1_text="USD MM",
        period_headers=["1Q26", "2Q26E", "3Q26E"],
        sections=[
            (
                "Cash Flow Statement",
                [
                    {
                        "label": "Revenue",
                        "values": {"1Q26": 100.0, "2Q26E": 110.0, "3Q26E": 120.0},
                        "formulas": {"2Q26E": "=C4*1.1", "3Q26E": "=D4*1.1"},
                    },
                    {
                        # Unfilled during 2Q26 rollover -> stays forecast formula "=C5*2" (cached 200) -> pending_cells
                        "label": "Operating Cash Flow",
                        "values": {"1Q26": 100.0, "2Q26E": 200.0, "3Q26E": 250.0},
                        "formulas": {"2Q26E": "=C5*2", "3Q26E": "=D5*1.25"},
                    },
                ],
            )
        ],
    )
    snap_dir = ws / "data" / "actuals" / "PND"
    snap_dir.mkdir(parents=True, exist_ok=True)
    # Round 1 snapshot (2026Q2): only Revenue disclosed; Operating Cash Flow missing -> D5 stays pending!
    (snap_dir / "2026Q2.snapshot.json").write_text(
        json.dumps(
            {
                "schema_version": 1, "ticker": "PND", "period": "2026Q2", "fiscal_year_end_month": 12,
                "sources": [{"source_id": "10-Q-Q2", "kind": "xbrl", "form": "10-Q", "path": "data/filings/PND/q2.json"}],
                "facts": [
                    {
                        "fact_id": "q2r", "source_id": "10-Q-Q2", "concept": "us-gaap:Revenues", "label": "Revenue",
                        "statement": "income", "dimension": None,
                        "period": {"type": "duration", "start": "2026-04-01", "end": "2026-06-30", "span": "3M"},
                        "value": 120_000_000, "unit_scale": 1, "currency": "USD", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": None, "row": None, "col": None},
                    }
                ],
                "warnings": [],
            }
        ),
        encoding="utf-8",
    )
    map_p = snap_dir / "mapping.json"
    map_p.write_text(
        json.dumps(
            {
                "schema_version": 1, "ticker": "PND",
                "model_basis": {"fiscal_year_end_month": 12, "percent_storage": "fraction", "sheets": {"Model": {"currency": "USD", "unit_scale": 1_000_000, "status": "confirmed"}}},
                "rows": [
                    {
                        "row_key": "Model|cash_flow|Revenue", "sheet": "Model", "section": "cash_flow",
                        "label": "Revenue", "row_hint": 4, "row_type": "flow", "role": "fill", "value_kind": "money",
                        "scale": None, "sign": 1, "percent_storage": None, "status": "confirmed",
                        "sources": [{"kind": "xbrl", "concept": "us-gaap:Revenues"}],
                    },
                    {
                        "row_key": "Model|cash_flow|Operating Cash Flow", "sheet": "Model", "section": "cash_flow",
                        "label": "Operating Cash Flow", "row_hint": 5, "row_type": "flow", "role": "fill", "value_kind": "money",
                        "scale": None, "sign": 1, "percent_storage": None, "status": "confirmed",
                        "sources": [{"kind": "xbrl", "concept": "us-gaap:NetCashProvidedByUsedInOperatingActivities"}],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    # Round 1: plan & apply for FY2026Q2 (plan is read-only on mapping.json; reconcile-pending at delivery records Model!D5)
    plan1_p = ws / "out" / "plan1.json"
    r1 = _run_cli(
        "plan", "--workspace-dir", str(ws), "--ticker", "PND", "--model", str(v1_model),
        "--periods", "FY2026Q2", "--out", str(plan1_p),
    )
    assert r1.returncode == 0, r1.stderr
    map_after_plan = json.loads(map_p.read_text(encoding="utf-8"))
    assert "pending_cells" not in map_after_plan  # plan NEVER mutates mapping.json!

    v2_model = ws / "model" / "PND-model-v02.xlsx"
    cm1_p = ws / "out" / "cm1.json"
    r_app = _run_model_edit_apply(
        workspace_dir=ws, ticker="PND", baseline=v1_model, plan_path=plan1_p, out_path=v2_model,
        coord_map_out=cm1_p,
    )
    assert r_app.returncode == 0, r_app.stderr
    # Simulate recalc leaving cached value 200.0 on the untouched forecast formula D5 ("=C5*2")
    _inject_cached_values(v2_model, {"Model": {"D5": ("=C5*2", "200.0")}})

    # Settle pending_cells ONCE at delivery against final v2_model + cumulative coord_map
    r_rec = _run_cli(
        "reconcile-pending", "--workspace-dir", str(ws), "--ticker", "PND",
        "--model", str(v2_model), "--coord-map", str(cm1_p),
    )
    assert r_rec.returncode == 0, r_rec.stderr
    map_after_r1 = json.loads(map_p.read_text(encoding="utf-8"))
    assert "Model!D5" in (map_after_r1.get("pending_cells") or [])
    assert "Model!D4" not in (map_after_r1.get("pending_cells") or [])

    # Round 2 snapshot (2026Q3): Revenue direct=140, OCF only 9M=600 (needs model 1Q26+2Q26 = C5+D5)
    (snap_dir / "2026Q3.snapshot.json").write_text(
        json.dumps(
            {
                "schema_version": 1, "ticker": "PND", "period": "2026Q3", "fiscal_year_end_month": 12,
                "sources": [{"source_id": "10-Q-Q3", "kind": "xbrl", "form": "10-Q", "path": "data/filings/PND/q3.json"}],
                "facts": [
                    {
                        "fact_id": "q3r", "source_id": "10-Q-Q3", "concept": "us-gaap:Revenues", "label": "Revenue",
                        "statement": "income", "dimension": None,
                        "period": {"type": "duration", "start": "2026-07-01", "end": "2026-09-30", "span": "3M"},
                        "value": 140_000_000, "unit_scale": 1, "currency": "USD", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": None, "row": None, "col": None},
                    },
                    {
                        "fact_id": "q3c", "source_id": "10-Q-Q3",
                        "concept": "us-gaap:NetCashProvidedByUsedInOperatingActivities", "label": "Operating Cash Flow",
                        "statement": "cash", "dimension": None,
                        "period": {"type": "duration", "start": "2026-01-01", "end": "2026-09-30", "span": "9M"},
                        "value": 600_000_000, "unit_scale": 1, "currency": "USD", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": None, "row": None, "col": None},
                    },
                ],
                "warnings": [],
            }
        ),
        encoding="utf-8",
    )

    fp_v2 = model_fingerprint.build_fingerprint(v2_model, ticker="PND")
    res2 = model_actuals_autofill.build_plan(workspace_dir=ws, ticker="PND", fingerprint=fp_v2, periods_args=["FY2026Q3"])
    assert res2["skipped"] is False and res2["filled_cells"] == 1
    by_cell2 = {e["cell"]: e for e in res2["plan"]["cell_edits"]}
    assert by_cell2["E4"]["value"] == pytest.approx(140.0)
    assert "E5" not in by_cell2  # D5 was pending in Round 1 -> blocked as subtrahend!
    assert "D5" in res2["report_md"] and "pending_cells" in res2["report_md"]


def test_r3_4_formula_overwrite_policy_actual_col_never_vs_rollover_detail_replaced_and_ratio_preserved(
    tmp_path: Path,
) -> None:
    """R3 Item 4: formula cells in already-actual cols are NEVER overwritten; rolling-over detail forecast formulas ARE replaced (§6.3 rollover_actual_cells), while rolling-over ratio forecast formulas are preserved/pending."""
    ws = tmp_path / "ws_r3_4"
    model_p = _build_small_model(
        ws / "model" / "POL-model-v01.xlsx",
        sheet_name="Model",
        a1_text="USD MM",
        period_headers=["1Q26", "2Q26", "3Q26E"],
        sections=[
            (
                "Income Statement",
                [
                    {
                        # Row 4 (detail fill): 2Q26 is ALREADY actual with formula -> NEVER overwrite;
                        #                      3Q26E is rolling over with forecast formula -> REPLACE & register rollover_actual_cells!
                        "label": "Revenue",
                        "values": {"1Q26": 100.0, "2Q26": 110.0, "3Q26E": 121.0},
                        "formulas": {"2Q26": "=C4*1.1", "3Q26E": "=D4*1.1"},
                    },
                    {
                        # Row 5 (ratio fill): 3Q26E is rolling over with ratio forecast formula -> PRESERVE & pending!
                        "label": "Adjusted Margin",
                        "num_fmt": "0.0%",
                        "values": {"1Q26": 0.15, "2Q26": 0.16, "3Q26E": 0.17},
                        "formulas": {"3Q26E": "=D5+0.01"},
                    },
                ],
            )
        ],
    )
    snap_p = ws / "data" / "actuals" / "POL" / "2026Q3.snapshot.json"
    snap_p.parent.mkdir(parents=True, exist_ok=True)
    snap_p.write_text(
        json.dumps(
            {
                "schema_version": 1, "ticker": "POL", "period": "2026Q3", "fiscal_year_end_month": 12,
                "sources": [{"source_id": "10-Q", "kind": "xbrl", "form": "10-Q", "path": "data/filings/POL/cf.json"}],
                "facts": [
                    {
                        "fact_id": "f1", "source_id": "10-Q", "concept": "us-gaap:Revenues", "label": "Revenue",
                        "statement": "income", "dimension": None,
                        "period": {"type": "duration", "start": "2026-04-01", "end": "2026-06-30", "span": "3M"},
                        "value": 115_000_000, "unit_scale": 1, "currency": "USD", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": None, "row": None, "col": None},
                    },
                    {
                        "fact_id": "f2", "source_id": "10-Q", "concept": "us-gaap:Revenues", "label": "Revenue",
                        "statement": "income", "dimension": None,
                        "period": {"type": "duration", "start": "2026-07-01", "end": "2026-09-30", "span": "3M"},
                        "value": 130_000_000, "unit_scale": 1, "currency": "USD", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": None, "row": None, "col": None},
                    },
                    {
                        "fact_id": "f3", "source_id": "10-Q", "concept": "pol:AdjustedMargin", "label": "Adjusted Margin",
                        "statement": "income", "dimension": None,
                        "period": {"type": "duration", "start": "2026-07-01", "end": "2026-09-30", "span": "3M"},
                        "value": 19.0, "unit_scale": 0.01, "currency": None, "value_kind": "percent",
                        "derived": False, "restated": False, "locator": {"table": None, "row": None, "col": None},
                    },
                ],
                "warnings": [],
            }
        ),
        encoding="utf-8",
    )
    (ws / "data" / "actuals" / "POL" / "mapping.json").write_text(
        json.dumps(
            {
                "schema_version": 1, "ticker": "POL",
                "model_basis": {"fiscal_year_end_month": 12, "percent_storage": "fraction", "sheets": {"Model": {"currency": "USD", "unit_scale": 1_000_000, "status": "confirmed"}}},
                "rows": [
                    {
                        "row_key": "Model|income_statement|Revenue", "sheet": "Model", "section": "income_statement",
                        "label": "Revenue", "row_hint": 4, "row_type": "flow", "role": "fill", "value_kind": "money",
                        "scale": None, "sign": 1, "percent_storage": None, "status": "confirmed",
                        "sources": [{"kind": "xbrl", "concept": "us-gaap:Revenues"}],
                    },
                    {
                        "row_key": "Model|income_statement|Adjusted Margin", "sheet": "Model", "section": "income_statement",
                        "label": "Adjusted Margin", "row_hint": 5, "row_type": "ratio", "role": "fill", "value_kind": "percent",
                        "scale": None, "sign": 1, "percent_storage": "fraction", "status": "confirmed",
                        "sources": [{"kind": "xbrl", "concept": "pol:AdjustedMargin"}],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    plan_p = ws / "out" / "plan.json"
    rep_p = ws / "out" / "report.md"
    r_plan = _run_cli(
        "plan", "--workspace-dir", str(ws), "--ticker", "POL", "--model", str(model_p),
        "--periods", "FY2026Q2,FY2026Q3", "--out", str(plan_p), "--report", str(rep_p),
    )
    assert r_plan.returncode == 0, r_plan.stderr
    plan_doc = json.loads(plan_p.read_text(encoding="utf-8"))
    by_cell = {e["cell"]: e for e in plan_doc["cell_edits"]}
    # 1. Already-actual col (2Q26) formula D4 is NEVER overwritten
    assert "D4" not in by_cell
    # 2. Rolling-over col (3Q26E -> 3Q26) detail forecast formula E4 IS replaced with 130.0
    assert by_cell["E2"]["value"] == "3Q26"
    assert by_cell["E4"]["value"] == pytest.approx(130.0)
    # 3. Rolling-over col (3Q26E -> 3Q26) ratio forecast formula E5 is NOT overwritten
    assert "E5" not in by_cell

    # Apply via real model_edit.py and confirm E4 is in rollover_actual_cells while D4 & E5 formulas remain untouched
    cand_p = ws / "model" / "POL-model-v02.xlsx"
    cm_p = ws / "out" / "cm.json"
    r_app = _run_model_edit_apply(
        workspace_dir=ws, ticker="POL", baseline=model_p, plan_path=plan_p, out_path=cand_p, coord_map_out=cm_p,
    )
    assert r_app.returncode == 0, r_app.stderr
    cm_doc = json.loads(cm_p.read_text(encoding="utf-8"))
    assert cm_doc["rollover_actual_cells"] == {"Model": ["E4"]}
    wb_after = openpyxl.load_workbook(cand_p, data_only=False)
    try:
        assert wb_after["Model"]["D4"].value == "=C4*1.1"
        assert wb_after["Model"]["E4"].value == pytest.approx(130.0)
        assert wb_after["Model"]["E5"].value == "=D5+0.01"
    finally:
        wb_after.close()


# ---------------------------------------------------------------------------
# 5. Round-4 final review fixes (3 targeted safety guards)
# ---------------------------------------------------------------------------


def test_r4_1_cumulative_diff_compares_all_subtrahends_and_model_fallback_before_writing(tmp_path: Path) -> None:
    """R4 Item 1: cumulative diff collects ALL (min, sub) pairs across snapshots/sources AND model-actuals fallback diff; any disagreement goes pending listing all values."""
    # Part A: Two snapshots have conflicting 9M subtrahends (old 9M=400 vs restated 9M=430) for same FY=530 -> 130 vs 100 -> pending!
    ws_a = tmp_path / "ws_r4_1a"
    model_a = _build_small_model(
        ws_a / "model" / "DIF-model-v01.xlsx",
        sheet_name="Model",
        a1_text="USD MM",
        period_headers=["3Q25", "4Q25E"],
        sections=[("Income Statement", [{"label": "Revenue", "values": {"3Q25": 90.0, "4Q25E": 110.0}}])],
    )
    sdir_a = ws_a / "data" / "actuals" / "DIF"
    sdir_a.mkdir(parents=True, exist_ok=True)
    (sdir_a / "2025Q3.snapshot.json").write_text(
        json.dumps(
            {
                "schema_version": 1, "ticker": "DIF", "period": "2025Q3", "fiscal_year_end_month": 12,
                "sources": [{"source_id": "10-Q-Q3", "kind": "xbrl", "form": "10-Q", "path": "data/filings/DIF/q3.json"}],
                "facts": [
                    {
                        "fact_id": "s0", "source_id": "10-Q-Q3", "concept": "us-gaap:Revenues", "label": "Revenue",
                        "statement": "income", "dimension": None,
                        "period": {"type": "duration", "start": "2025-01-01", "end": "2025-09-30", "span": "9M"},
                        "value": 400_000_000, "unit_scale": 1, "currency": "USD", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": None, "row": None, "col": None},
                    }
                ],
                "warnings": [],
            }
        ),
        encoding="utf-8",
    )
    (sdir_a / "2025Q4.snapshot.json").write_text(
        json.dumps(
            {
                "schema_version": 1, "ticker": "DIF", "period": "2025Q4", "fiscal_year_end_month": 12,
                "sources": [{"source_id": "10-K-FY", "kind": "xbrl", "form": "10-K", "path": "data/filings/DIF/fy.json"}],
                "facts": [
                    {
                        "fact_id": "m1", "source_id": "10-K-FY", "concept": "us-gaap:Revenues", "label": "Revenue",
                        "statement": "income", "dimension": None,
                        "period": {"type": "duration", "start": "2025-01-01", "end": "2025-12-31", "span": "12M"},
                        "value": 530_000_000, "unit_scale": 1, "currency": "USD", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": None, "row": None, "col": None},
                    },
                    {
                        "fact_id": "s1", "source_id": "10-K-FY", "concept": "us-gaap:Revenues", "label": "Revenue",
                        "statement": "income", "dimension": None,
                        "period": {"type": "duration", "start": "2025-01-01", "end": "2025-09-30", "span": "9M"},
                        "value": 430_000_000, "unit_scale": 1, "currency": "USD", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": None, "row": None, "col": None},
                    },
                ],
                "warnings": [],
            }
        ),
        encoding="utf-8",
    )
    (sdir_a / "mapping.json").write_text(
        json.dumps(
            {
                "schema_version": 1, "ticker": "DIF",
                "model_basis": {"fiscal_year_end_month": 12, "percent_storage": "fraction", "sheets": {"Model": {"currency": "USD", "unit_scale": 1_000_000, "status": "confirmed"}}},
                "rows": [
                    {
                        "row_key": "Model|income_statement|Revenue", "sheet": "Model", "section": "income_statement",
                        "label": "Revenue", "row_hint": 4, "row_type": "flow", "role": "fill", "value_kind": "money",
                        "scale": None, "sign": 1, "percent_storage": None, "status": "confirmed",
                        "sources": [{"kind": "xbrl", "concept": "us-gaap:Revenues"}],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    fp_a = model_fingerprint.build_fingerprint(model_a, ticker="DIF")
    res_a = model_actuals_autofill.build_plan(workspace_dir=ws_a, ticker="DIF", fingerprint=fp_a, periods_args=["FY2025Q4"])
    assert res_a["skipped"] is True and res_a["filled_cells"] == 0
    assert "100" in res_a["report_md"] and "130" in res_a["report_md"]

    # Part B: Snapshot cumulative diff (600 - 300 = 300) vs model-actuals fallback diff (600 - (100 + 220) = 280) -> pending!
    ws_b = tmp_path / "ws_r4_1b"
    model_b = _build_small_model(
        ws_b / "model" / "MDF-model-v01.xlsx",
        sheet_name="Model",
        a1_text="USD MM",
        period_headers=["1Q26", "2Q26", "3Q26E"],
        sections=[
            (
                "Cash Flow Statement",
                [{"label": "Operating Cash Flow", "values": {"1Q26": 100.0, "2Q26": 220.0, "3Q26E": 250.0}}],
            )
        ],
    )
    sdir_b = ws_b / "data" / "actuals" / "MDF"
    sdir_b.mkdir(parents=True, exist_ok=True)
    (sdir_b / "2026Q3.snapshot.json").write_text(
        json.dumps(
            {
                "schema_version": 1, "ticker": "MDF", "period": "2026Q3", "fiscal_year_end_month": 12,
                "sources": [{"source_id": "10-Q-Q3", "kind": "xbrl", "form": "10-Q", "path": "data/filings/MDF/q3.json"}],
                "facts": [
                    {
                        "fact_id": "m9", "source_id": "10-Q-Q3", "concept": "us-gaap:NetCashProvidedByUsedInOperatingActivities",
                        "label": "Operating Cash Flow", "statement": "cash", "dimension": None,
                        "period": {"type": "duration", "start": "2026-01-01", "end": "2026-09-30", "span": "9M"},
                        "value": 600_000_000, "unit_scale": 1, "currency": "USD", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": None, "row": None, "col": None},
                    },
                    {
                        "fact_id": "s6", "source_id": "10-Q-Q3", "concept": "us-gaap:NetCashProvidedByUsedInOperatingActivities",
                        "label": "Operating Cash Flow", "statement": "cash", "dimension": None,
                        "period": {"type": "duration", "start": "2026-01-01", "end": "2026-06-30", "span": "6M"},
                        "value": 300_000_000, "unit_scale": 1, "currency": "USD", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": None, "row": None, "col": None},
                    },
                ],
                "warnings": [],
            }
        ),
        encoding="utf-8",
    )
    (sdir_b / "mapping.json").write_text(
        json.dumps(
            {
                "schema_version": 1, "ticker": "MDF",
                "model_basis": {"fiscal_year_end_month": 12, "percent_storage": "fraction", "sheets": {"Model": {"currency": "USD", "unit_scale": 1_000_000, "status": "confirmed"}}},
                "rows": [
                    {
                        "row_key": "Model|cash_flow|Operating Cash Flow", "sheet": "Model", "section": "cash_flow",
                        "label": "Operating Cash Flow", "row_hint": 4, "row_type": "flow", "role": "fill", "value_kind": "money",
                        "scale": None, "sign": 1, "percent_storage": None, "status": "confirmed",
                        "sources": [{"kind": "xbrl", "concept": "us-gaap:NetCashProvidedByUsedInOperatingActivities"}],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    fp_b = model_fingerprint.build_fingerprint(model_b, ticker="MDF")
    res_b = model_actuals_autofill.build_plan(workspace_dir=ws_b, ticker="MDF", fingerprint=fp_b, periods_args=["FY2026Q3"])
    assert res_b["skipped"] is True and res_b["filled_cells"] == 0
    assert "300" in res_b["report_md"] and "280" in res_b["report_md"]


def test_r4_2_fye_declaration_checks_only_this_sheets_own_declared_entry(tmp_path: Path) -> None:
    """R4 Item 2: only THIS sheet's own non-value_match fiscal_year_end_month counts as declared; global or another sheet's inferred/declared FYE does NOT."""
    import model_basis

    ws = tmp_path / "ws_r4_2"
    # OtherSheet has inferred FYE=3 (sets top-level model_basis.fiscal_year_end_month=3),
    # while THIS sheet ("Model") is declared WITHOUT fiscal_year_end_month!
    model_basis.record_inferred_model_basis(
        workspace_dir=ws,
        ticker="SHF",
        sheet="OtherSheet",
        currency="CNY",
        unit_scale=1_000_000,
        evidence=[{"row": "Revenue", "period": "2QFY26"}],
        fiscal_year_end_month=3,
    )
    model_basis.declare_model_basis(
        workspace_dir=ws,
        ticker="SHF",
        sheet="Model",
        currency="CNY",
        unit_scale=1_000_000,
    )

    model_p = _build_small_model(
        ws / "model" / "SHF-model-v01.xlsx",
        sheet_name="Model",
        a1_text="RMB MM",  # Header omits FYE
        period_headers=["2QFY26", "2QFY27E"],
        sections=[("Income Statement", [{"label": "Revenue", "values": {"2QFY26": 99999.0, "2QFY27E": 200.0}}])],
    )
    snap_p = ws / "data" / "actuals" / "SHF" / "FY2027Q2.snapshot.json"
    snap_p.parent.mkdir(parents=True, exist_ok=True)
    snap_p.write_text(
        json.dumps(
            {
                "schema_version": 1, "ticker": "SHF", "period": "FY2027Q2", "fiscal_year_end_month": 3,
                "sources": [{"source_id": "6-K", "kind": "table", "form": "6-K", "path": "data/filings/SHF/r.md"}],
                "facts": [
                    {
                        "fact_id": "f1", "source_id": "6-K", "concept": None, "label": "Revenue", "statement": "income",
                        "dimension": None, "period": {"type": "duration", "start": "2025-07-01", "end": "2025-09-30", "span": "3M"},
                        "value": 250.0, "unit_scale": 1_000_000, "currency": "CNY", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": "IS", "row": 1, "col": 1},
                    },
                    {
                        "fact_id": "f2", "source_id": "6-K", "concept": None, "label": "Revenue", "statement": "income",
                        "dimension": None, "period": {"type": "duration", "start": "2026-07-01", "end": "2026-09-30", "span": "3M"},
                        "value": 280.0, "unit_scale": 1_000_000, "currency": "CNY", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": "IS", "row": 1, "col": 2},
                    },
                ],
                "warnings": [],
            }
        ),
        encoding="utf-8",
    )
    (ws / "data" / "actuals" / "SHF" / "mapping.json").write_text(
        json.dumps(
            {
                "schema_version": 1, "ticker": "SHF",
                "model_basis": {"fiscal_year_end_month": 3, "percent_storage": "fraction", "sheets": {"Model": {"currency": "CNY", "unit_scale": 1_000_000, "status": "confirmed"}}},
                "rows": [
                    {
                        "row_key": "Model|income_statement|Revenue", "sheet": "Model", "section": "income_statement",
                        "label": "Revenue", "row_hint": 4, "row_type": "flow", "role": "fill", "value_kind": "money",
                        "scale": None, "sign": 1, "percent_storage": None, "status": "confirmed",
                        "sources": [{"kind": "table", "table": "IS", "statement": "income", "label": "Revenue", "dimension": None}],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    # Case A: global FYE=3 (from OtherSheet value_match) does NOT count as declared for Model -> historical check rejects!
    fp = model_fingerprint.build_fingerprint(model_p, ticker="SHF")
    res_unchecked = model_actuals_autofill.build_plan(workspace_dir=ws, ticker="SHF", fingerprint=fp, periods_args=["FY2027Q2"])
    assert res_unchecked["skipped"] is True and res_unchecked["filled_cells"] == 0
    assert "历史数值比对无法唯一确认" in res_unchecked["report_md"]

    # Case B: explicitly declare fiscal_year_end_month=3 on Model's OWN sheet entry -> now counts as declared!
    model_basis.declare_model_basis(
        workspace_dir=ws,
        ticker="SHF",
        sheet="Model",
        currency="CNY",
        unit_scale=1_000_000,
        fiscal_year_end_month=3,
    )
    res_declared = model_actuals_autofill.build_plan(workspace_dir=ws, ticker="SHF", fingerprint=fp, periods_args=["FY2027Q2"])
    assert res_declared["skipped"] is False and res_declared["filled_cells"] == 1
    assert any(e["cell"] == "D4" and e["value"] == pytest.approx(280.0) for e in res_declared["plan"]["cell_edits"])
    # OtherSheet (still value_match) still does NOT inherit Model's sheet-level declaration
    assert model_actuals_autofill._get_explicitly_declared_fye(ws, "SHF", sheet="OtherSheet") is None


def test_r4_3_formula_cell_never_used_as_diff_subtrahend_even_with_cached_value_and_not_pending(tmp_path: Path) -> None:
    """R4 Item 3: legacy model where analyst manually flipped header to actual while leaving a cached forecast formula -> formula is NEVER used as diff subtrahend."""
    ws = tmp_path / "ws_r4_3"
    model_p = _build_small_model(
        ws / "model" / "LEG-model-v01.xlsx",
        sheet_name="Model",
        a1_text="USD MM",
        period_headers=["1Q26", "2Q26", "3Q26E"],
        sections=[
            (
                "Cash Flow Statement",
                [
                    {
                        # 2Q26 header manually turned actual by analyst, D4 still holds cached forecast formula "=C4*2" (200.0)
                        "label": "Operating Cash Flow",
                        "values": {"1Q26": 100.0, "2Q26": 200.0, "3Q26E": 250.0},
                        "formulas": {"2Q26": "=C4*2", "3Q26E": "=D4*1.25"},
                    }
                ],
            )
        ],
    )
    snap_p = ws / "data" / "actuals" / "LEG" / "2026Q3.snapshot.json"
    snap_p.parent.mkdir(parents=True, exist_ok=True)
    snap_p.write_text(
        json.dumps(
            {
                "schema_version": 1, "ticker": "LEG", "period": "2026Q3", "fiscal_year_end_month": 12,
                "sources": [{"source_id": "10-Q", "kind": "xbrl", "form": "10-Q", "path": "data/filings/LEG/cf.json"}],
                "facts": [
                    {
                        "fact_id": "f1", "source_id": "10-Q",
                        "concept": "us-gaap:NetCashProvidedByUsedInOperatingActivities", "label": "Operating Cash Flow",
                        "statement": "cash", "dimension": None,
                        "period": {"type": "duration", "start": "2026-01-01", "end": "2026-09-30", "span": "9M"},
                        "value": 600_000_000, "unit_scale": 1, "currency": "USD", "value_kind": "money",
                        "derived": False, "restated": False, "locator": {"table": None, "row": None, "col": None},
                    }
                ],
                "warnings": [],
            }
        ),
        encoding="utf-8",
    )
    # Note: pending_cells is empty (legacy manual rollover) — D4 MUST STILL be rejected because it is a formula!
    (ws / "data" / "actuals" / "LEG" / "mapping.json").write_text(
        json.dumps(
            {
                "schema_version": 1, "ticker": "LEG",
                "model_basis": {"fiscal_year_end_month": 12, "percent_storage": "fraction", "sheets": {"Model": {"currency": "USD", "unit_scale": 1_000_000, "status": "confirmed"}}},
                "rows": [
                    {
                        "row_key": "Model|cash_flow|Operating Cash Flow", "sheet": "Model", "section": "cash_flow",
                        "label": "Operating Cash Flow", "row_hint": 4, "row_type": "flow", "role": "fill",
                        "value_kind": "money", "scale": None, "sign": 1, "percent_storage": None, "status": "confirmed",
                        "sources": [{"kind": "xbrl", "concept": "us-gaap:NetCashProvidedByUsedInOperatingActivities"}],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    fp = model_fingerprint.build_fingerprint(model_p, ticker="LEG")
    assert fp["sheets"]["Model"]["cells"]["D4"]["category"] == "formula"
    assert fp["sheets"]["Model"]["cells"]["D4"]["cached_value"] == pytest.approx(200.0)
    res = model_actuals_autofill.build_plan(workspace_dir=ws, ticker="LEG", fingerprint=fp, periods_args=["FY2026Q3"])
    assert res["skipped"] is True and res["filled_cells"] == 0
    assert "D4" in res["report_md"] and "无论有无缓存均不作差分减数" in res["report_md"]



def test_reconcile_pending_skips_write_when_mapping_changed_since_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If mapping.json changes between read and write, reconcile leaves it untouched."""
    import hashlib
    import types

    ws = tmp_path / "ws_reconcile_race"
    map_p = ws / "data" / "actuals" / "ACME" / "mapping.json"
    map_p.parent.mkdir(parents=True, exist_ok=True)
    map_p.write_text(
        json.dumps({"schema_version": 1, "ticker": "ACME", "rows": [], "pending_cells": ["Model!D5", "Model!D6"]}),
        encoding="utf-8",
    )
    original_bytes = map_p.read_bytes()
    fp_doc: dict[str, Any] = {
        "sheets": {
            "Model": {
                "period_axis": {"columns": {"D": {"header": "3Q26", "is_forecast": False}}},
                "cells": {
                    "D5": {"category": "input", "subcategory": "hist_actual", "formula": None, "cached_value": 0.25},
                    "D6": {
                        "category": "input",
                        "subcategory": "consensus_snapshot",
                        "formula": None,
                        "cached_value": 300.0,
                    },
                },
            }
        }
    }

    real_sha256 = hashlib.sha256
    calls: list[bytes] = []

    def _sha256(data: bytes = b"") -> Any:
        calls.append(data)
        # Second hash (just before writing) sees different content: another run rewrote the file.
        return real_sha256(data if len(calls) == 1 else data + b"changed")

    fake_sha256 = create_autospec(_sha256, side_effect=_sha256)
    monkeypatch.setattr(model_actuals_autofill, "hashlib", types.SimpleNamespace(sha256=fake_sha256))

    res = model_actuals_autofill.reconcile_pending_cells(
        workspace_dir=ws,
        ticker="ACME",
        fingerprint=fp_doc,
        coord_map={"touched_cells": {"Model": ["D5", "D6"]}},
    )
    assert fake_sha256.call_count == 2
    assert res["ok"] is False
    assert res["updated"] is False
    assert "mapping.json changed since it was read" in res["error"]
    assert map_p.read_bytes() == original_bytes
