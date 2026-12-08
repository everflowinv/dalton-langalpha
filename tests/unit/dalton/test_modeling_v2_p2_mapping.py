"""Unit tests for P2 step 3: line-item mapping (`model_actuals_autofill.py map`).

Generates three realistic small Excel models via openpyxl (DASH, UBER, BABA) with
Income Statement, Balance Sheet, and Cash Flow Statement rows populated from the
comparable historical periods in the step-2 disclosure fixtures, and verifies:
- §3.4 unit inference when A1..J4 has no unit declaration (DASH -> USD 1,000,000
  persisted via ``model_basis.record_inferred_model_basis``; ambiguous / non-power-of-10
  cases are NOT written to ``model_basis`` and are explained in the Markdown report).
- §4.2–§4.3 candidate matching, decision table (`confirmed`, `proposed`, `ambiguous`,
  `unmapped`), `fill` vs `check` role classification, row scale/sign/percent_storage,
  and `mapping.json` schema at ``data/actuals/<TICKER>/mapping.json``.
- §4.5 reuse & change detection:
  1. Model row renamed / deleted -> ``ambiguous``
  2. Disclosure concept / table label missing -> ``stale`` with fresh candidates
  3. Comparable-period discrepancy or ``restated: true`` -> stays ``confirmed`` with
     note and listed under ``口径变化`` in the report
  4. Unmatched disclosed items listed under ``披露了但模型没有对应行``
  5. Analyst/agent manual overrides (``confirmed_by: agent|analyst``, ``skip``) preserved
- Idempotency: second run with unchanged inputs produces byte-for-byte identical ``mapping.json``.
- BABA (March fiscal year-end, RMB): periods matched strictly by start/end dates across
  20-F annual XBRL and 6-K quarterly tables, USD convenience columns ignored, opposite-sign
  expense convention gets ``sign = -1``.
- Fault isolation: malformed row/sheet does not block remaining rows; stdlib-only & neutral.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any
import zipfile

from lxml import etree
import openpyxl

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DIR = REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-model" / "scripts"
AUTOFILL_SCRIPT = SCRIPTS_DIR / "model_actuals_autofill.py"
FIXTURES_ROOT = REPO_ROOT / "tests" / "fixtures" / "dalton" / "modeling_p2"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import model_actuals_autofill  # noqa: E402
import model_basis  # noqa: E402
import model_fingerprint  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers: XML cached-value injection, CLI runners, synthetic openpyxl builders
# ---------------------------------------------------------------------------


def _inject_cached_values(xlsx_path: Path, values: dict[str, dict[str, tuple[str | None, str]]]) -> None:
    """Populate cached ``<v>`` values on formula cells so ``model_fingerprint`` reads them offline."""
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


def _run_map_cli(
    workspace_dir: Path,
    *,
    ticker: str,
    model_path: Path | None = None,
    fingerprint_path: Path | None = None,
    snapshots_arg: Path | None = None,
    report_path: Path | None = None,
    extra_args: list[str] | None = None,
) -> subprocess.CompletedProcess[str]:
    cmd = [
        sys.executable,
        str(AUTOFILL_SCRIPT),
        "map",
        "--workspace-dir",
        str(workspace_dir),
        "--ticker",
        ticker,
    ]
    if model_path is not None:
        cmd.extend(["--model", str(model_path)])
    if fingerprint_path is not None:
        cmd.extend(["--fingerprint", str(fingerprint_path)])
    if snapshots_arg is not None:
        cmd.extend(["--snapshots", str(snapshots_arg)])
    if report_path is not None:
        cmd.extend(["--report", str(report_path)])
    if extra_args:
        cmd.extend(extra_args)
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def _write_fingerprint_json(model_path: Path, ticker: str, out_path: Path) -> Path:
    fp = model_fingerprint.build_fingerprint(model_path, ticker=ticker)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(fp, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return out_path


def _build_small_model(
    path: Path,
    *,
    sheet_name: str,
    a1_text: str,
    period_headers: list[str],
    sections: list[tuple[str, list[dict[str, Any]]]],
) -> Path:
    """Create a structured 3-statement workbook with openpyxl + injected formula caches."""
    path.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = sheet_name
    ws["A1"] = a1_text

    # Row 2: period headers starting at column C (col 3)
    start_col = 3
    for idx, hdr in enumerate(period_headers):
        ws.cell(2, start_col + idx, hdr)
    ws.cell(2, start_col + len(period_headers), "Notes")

    cached_inject: dict[str, tuple[str | None, str]] = {}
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
            cur_row += 1
        cur_row += 1  # blank separator row between sections

    cl = wb.create_sheet("README & Changelog")
    cl["A1"] = "Version"
    cl["A2"] = "v01"

    wb.save(path)
    wb.close()
    if cached_inject:
        _inject_cached_values(path, {sheet_name: cached_inject})
    return path


def _build_dash_small_model(path: Path, *, rename_rd_label: str | None = None) -> Path:
    """Build DASH small 3-statement model with NO unit text in A1..J4 (to test unit inference)."""
    headers = ["3Q25", "4Q25", "1Q26", "2Q26", "3Q26", "4Q26E"]
    rd_label = rename_rd_label or "Research and development"
    sections: list[tuple[str, list[dict[str, Any]]]] = [
        (
            "Income Statement",
            [
                {
                    "label": "Revenue",
                    "values": {"3Q25": 3446.0, "4Q25": 3955.0, "1Q26": 4036.0, "2Q26": 4454.0, "3Q26": 4616.0},
                    "formulas": {"4Q26E": "={col}4*1.05"},
                },
                {
                    "label": "Cost of revenue",
                    "values": {"3Q25": 1687.0, "4Q25": 1935.0, "1Q26": 1992.0, "2Q26": 2107.0, "3Q26": 2171.0},
                    "formulas": {"4Q26E": "={col}4*0.47"},
                },
                {
                    "label": rd_label,
                    "values": {"3Q25": 355.0, "4Q25": 419.0, "1Q26": 398.0, "2Q26": 535.0, "3Q26": 499.0},
                    "formulas": {"4Q26E": "={col}4*0.11"},
                },
                {
                    "label": "Sales and marketing",
                    "values": {"3Q25": 576.0, "4Q25": 707.0, "1Q26": 746.0, "2Q26": 821.0, "3Q26": 765.0},
                    "formulas": {"4Q26E": "={col}4*0.17"},
                },
                {
                    "label": "General and administrative",
                    "values": {"3Q25": 400.0, "4Q25": 480.0, "1Q26": 432.0, "2Q26": 538.0, "3Q26": 426.0},
                    "formulas": {"4Q26E": "={col}4*0.10"},
                },
                {
                    "label": "Operating Income",
                    "values": {"3Q25": 258.0, "3Q26": 442.0},
                    "formulas": {
                        "3Q25": "={col}4-{col}5-{col}6-{col}7-{col}8-170",
                        "3Q26": "={col}4-{col}5-{col}6-{col}7-{col}8-313",
                        "4Q26E": "={col}4-{col}5-{col}6-{col}7-{col}8",
                    },
                },
                {
                    "label": "Net Income Attributable to Common Stockholders",
                    "values": {"3Q25": 244.0, "4Q25": 213.0, "1Q26": 184.0, "2Q26": 200.0, "3Q26": 466.0},
                    "formulas": {"4Q26E": "={col}9*0.95"},
                },
                {
                    "label": "Diluted EPS",
                    "values": {"3Q25": 0.55, "3Q26": 1.06},
                    "formulas": {"4Q26E": "={col}10/{col}12"},
                },
                {
                    "label": "Weighted-average diluted shares",
                    "values": {"3Q25": 441.812, "4Q25": 443.0, "1Q26": 442.0, "2Q26": 439.0, "3Q26": 440.314},
                    "formulas": {"4Q26E": "=G12"},
                },
            ],
        ),
        (
            "Balance Sheet",
            [
                {
                    "label": "Cash and cash equivalents",
                    "values": {"3Q25": 3279.0, "4Q25": 4378.0, "3Q26": 5053.0},
                },
                {
                    "label": "Accounts receivable, net",
                    "values": {"4Q25": 1108.0, "3Q26": 1212.0},
                },
                {
                    "label": "Goodwill",
                    "values": {"4Q25": 5519.0, "3Q26": 5530.0},
                },
                {
                    "label": "Accounts payable",
                    "values": {"4Q25": 397.0, "3Q26": 333.0},
                },
                {
                    "label": "Total Assets",
                    "values": {"4Q25": 19659.0, "3Q26": 20580.0},
                    "formulas": {"4Q25": "=SUM({col}15:{col}17)+8654", "3Q26": "=SUM({col}15:{col}17)+8785"},
                },
                {
                    "label": "Total Liabilities",
                    "values": {"4Q25": 9613.0, "3Q26": 9853.0},
                    "formulas": {"4Q25": "={col}18+9216", "3Q26": "={col}18+9520"},
                },
            ],
        ),
        (
            "Cash Flow Statement",
            [
                {
                    "label": "Operating Cash Flow",
                    "values": {"3Q25": 871.0, "4Q25": 421.0, "1Q26": 594.0, "2Q26": 944.0, "3Q26": 994.0},
                },
                {
                    "label": "Free Cash Flow",
                    "values": {"3Q25": 723.0, "4Q25": 254.0, "1Q26": 420.0, "2Q26": 742.0, "3Q26": 787.0},
                },
            ],
        ),
        (
            "Operating KPIs",
            [
                {
                    "label": "Total Orders",
                    "values": {"3Q25": 776.0, "4Q25": 903.0, "1Q26": 933.0, "2Q26": 970.0, "3Q26": 993.0},
                },
                {
                    "label": "Internal Cohort Retention Index",
                    "values": {"3Q25": 81.2, "4Q25": 82.4, "1Q26": 83.1, "2Q26": 84.0, "3Q26": 84.8},
                },
            ],
        ),
    ]
    return _build_small_model(
        path,
        sheet_name="Model - DASH",
        a1_text="DASH Financial Model",  # intentionally omits unit scale to exercise §3.4 unit inference
        period_headers=headers,
        sections=sections,
    )


def _build_uber_small_model(path: Path) -> Path:
    """Build UBER small 3-statement model covering annual (12M) and Q4 (3M) comparable periods."""
    headers = ["2023", "2024", "4Q24", "2025", "4Q25", "2026E"]
    sections: list[tuple[str, list[dict[str, Any]]]] = [
        (
            "Income Statement",
            [
                {
                    "label": "Revenue",
                    "values": {"2023": 37281.0, "2024": 43978.0, "4Q24": 11959.0, "2025": 52017.0, "4Q25": 14366.0},
                    "formulas": {"2026E": "={col}4*1.12"},
                },
                {
                    "label": "Cost of revenue",
                    "values": {"2023": 22457.0, "2024": 26651.0, "4Q24": 7234.0, "2025": 31338.0, "4Q25": 8681.0},
                },
                {
                    "label": "Research and development",
                    "values": {"2023": 3164.0, "2024": 3109.0, "4Q24": 785.0, "2025": 3402.0, "4Q25": 885.0},
                },
                {
                    "label": "Sales and marketing",
                    "values": {"2023": 4356.0, "2024": 4337.0, "4Q24": 1209.0, "2025": 4898.0, "4Q25": 1354.0},
                },
                {
                    "label": "General and administrative",
                    "values": {"2023": 2682.0, "2024": 3639.0, "4Q24": 1114.0, "2025": 3241.0, "4Q25": 732.0},
                },
                {
                    "label": "Operating Income",
                    "values": {"2023": 1110.0, "2024": 2799.0, "2025": 5565.0, "4Q25": 1774.0},
                    "formulas": {
                        "2023": "={col}4-{col}5-{col}6-{col}7-{col}8-3512",
                        "2024": "={col}4-{col}5-{col}6-{col}7-{col}8-3443",
                        "2025": "={col}4-{col}5-{col}6-{col}7-{col}8-3573",
                        "4Q25": "={col}4-{col}5-{col}6-{col}7-{col}8-940",
                    },
                },
                {
                    "label": "Net Income Attributable to Stockholders",
                    "values": {"2023": 1887.0, "2024": 9856.0, "4Q24": 6883.0, "2025": 10053.0, "4Q25": 296.0},
                },
                {
                    "label": "Diluted EPS",
                    "values": {"2023": 0.87, "2024": 4.56, "4Q24": 3.21, "2025": 4.73, "4Q25": 0.14},
                },
                {
                    "label": "Weighted-average diluted shares",
                    "values": {
                        "2023": 2091.782,
                        "2024": 2150.508,
                        "4Q24": 2141.426,
                        "2025": 2119.689,
                        "4Q25": 2106.011,
                    },
                },
            ],
        ),
        (
            "Balance Sheet",
            [
                {
                    "label": "Cash and cash equivalents",
                    "values": {"2024": 5893.0, "4Q24": 5893.0, "2025": 7105.0, "4Q25": 7105.0},
                },
                {
                    "label": "Accounts receivable, net",
                    "values": {"2024": 3333.0, "4Q24": 3333.0, "2025": 3827.0, "4Q25": 3827.0},
                },
                {
                    "label": "Goodwill",
                    "values": {"2024": 8066.0, "4Q24": 8066.0, "2025": 8931.0, "4Q25": 8931.0},
                },
                {
                    "label": "Total Assets",
                    "values": {"2024": 51244.0, "4Q24": 51244.0, "2025": 61802.0, "4Q25": 61802.0},
                    "formulas": {
                        "2024": "=SUM({col}15:{col}17)+33952",
                        "4Q24": "=SUM({col}15:{col}17)+33952",
                        "2025": "=SUM({col}15:{col}17)+41939",
                        "4Q25": "=SUM({col}15:{col}17)+41939",
                    },
                },
                {
                    "label": "Total Liabilities",
                    "values": {"2024": 28768.0, "4Q24": 28768.0, "2025": 33719.0, "4Q25": 33719.0},
                    "formulas": {
                        "2024": "={col}18-22476",
                        "4Q24": "={col}18-22476",
                        "2025": "={col}18-28083",
                        "4Q25": "={col}18-28083",
                    },
                },
                {
                    "label": "Total Equity",
                    "values": {"2024": 22383.0, "4Q24": 22383.0, "2025": 27918.0, "4Q25": 27918.0},
                    "formulas": {
                        "2024": "={col}18-{col}19-93",
                        "4Q24": "={col}18-{col}19-93",
                        "2025": "={col}18-{col}19-165",
                        "4Q25": "={col}18-{col}19-165",
                    },
                },
            ],
        ),
        (
            "Cash Flow Statement",
            [
                {
                    "label": "Net cash provided by operating activities",
                    "values": {"2023": 3585.0, "2024": 7137.0, "4Q24": 1750.0, "2025": 10099.0, "4Q25": 2883.0},
                },
                {
                    "label": "Purchases of property and equipment",
                    "values": {"2023": -223.0, "2024": -242.0, "4Q24": -44.0, "2025": -336.0, "4Q25": -75.0},
                },
                {
                    "label": "Net cash used in investing activities",
                    "values": {"2023": -3226.0, "2024": -3177.0, "4Q24": 1433.0, "2025": -3564.0, "4Q25": -1614.0},
                },
                {
                    "label": "Net cash used in financing activities",
                    "values": {"2023": -95.0, "2024": -2087.0, "4Q24": -3397.0, "2025": -5713.0, "4Q25": -3118.0},
                },
                {
                    "label": "Free Cash Flow",
                    "values": {"2024": 6895.0, "4Q24": 1706.0, "2025": 9763.0, "4Q25": 2808.0},
                    "formulas": {
                        "2024": "={col}23+{col}24",
                        "4Q24": "={col}23+{col}24",
                        "2025": "={col}23+{col}24",
                        "4Q25": "={col}23+{col}24",
                    },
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


def _build_baba_small_model(path: Path, *, explicit_fye_in_header: bool = True) -> Path:
    """Build BABA small 3-statement model (March FYE, RMB millions, opposite-sign costs)."""
    headers = ["FY24", "FY25", "2QFY26", "FY26", "2QFY27", "3QFY27E"]
    a1_text = "RMB MM (FY ends Mar)" if explicit_fye_in_header else "RMB MM"
    sections: list[tuple[str, list[dict[str, Any]]]] = [
        (
            "Income Statement",
            [
                {
                    "label": "Revenue",
                    "values": {"FY24": 941168.0, "FY25": 996347.0, "2QFY26": 247795.0, "FY26": 1023670.0, "2QFY27": 271519.0},
                },
                {
                    # Positive expenses in model vs negative expenses in disclosure -> sign = -1
                    "label": "Cost of revenue",
                    "values": {"FY24": 586323.0, "FY25": 598285.0, "2QFY26": 150781.0, "FY26": 616136.0, "2QFY27": 168476.0},
                },
                {
                    "label": "Product development expenses",
                    "values": {"FY24": 52256.0, "FY25": 57151.0, "2QFY26": 17095.0, "FY26": 66533.0, "2QFY27": 22632.0},
                },
                {
                    "label": "Sales and marketing expenses",
                    "values": {"FY24": 115141.0, "FY25": 144021.0, "2QFY26": 66496.0, "FY26": 245023.0, "2QFY27": 41341.0},
                },
                {
                    "label": "General and administrative expenses",
                    "values": {"FY24": 41985.0, "FY25": 44239.0, "2QFY26": 7380.0, "FY26": 33082.0, "2QFY27": 10097.0},
                },
                {
                    "label": "Operating Income",
                    "values": {"FY24": 113350.0, "FY25": 140905.0, "2QFY26": 5365.0, "FY26": 50150.0, "2QFY27": 29116.0},
                    "formulas": {
                        "FY24": "={col}4-{col}5-{col}6-{col}7-{col}8-32113",
                        "FY25": "={col}4-{col}5-{col}6-{col}7-{col}8-11746",
                        "2QFY26": "={col}4-{col}5-{col}6-{col}7-{col}8-678",
                        "FY26": "={col}4-{col}5-{col}6-{col}7-{col}8-12746",
                        "2QFY27": "={col}4-{col}5-{col}6-{col}7-{col}8+143",
                    },
                },
                {
                    "label": "Operating Margin",
                    "num_fmt": "0.0%",
                    "values": {"2QFY26": 0.0217, "2QFY27": 0.1072},
                    "formulas": {"2QFY26": "={col}9/{col}4", "2QFY27": "={col}9/{col}4"},
                },
                {
                    "label": "Net Income",
                    "values": {"FY24": 71332.0, "FY25": 125976.0, "2QFY26": 20612.0, "FY26": 102127.0, "2QFY27": 64420.0},
                },
                {
                    "label": "Diluted EPADS",
                    "values": {"FY24": 31.24, "FY25": 53.59, "2QFY26": 8.75, "FY26": 44.0, "2QFY27": 25.94},
                },
            ],
        ),
        (
            "Balance Sheet",
            [
                {
                    "label": "Cash and cash equivalents",
                    "values": {"FY25": 145487.0, "FY26": 131530.0, "2QFY27": 192143.0},
                },
                {
                    "label": "Goodwill",
                    "values": {"FY25": 255501.0, "FY26": 247378.0, "2QFY27": 242415.0},
                },
                {
                    "label": "Property and equipment, net",
                    "values": {"FY25": 203348.0, "FY26": 282699.0, "2QFY27": 338907.0},
                },
                {
                    "label": "Total Assets",
                    "values": {"FY25": 1804227.0, "FY26": 1909570.0, "2QFY27": 2137085.0},
                    "formulas": {
                        "FY25": "=SUM({col}15:{col}17)+1199891",
                        "FY26": "=SUM({col}15:{col}17)+1247963",
                        "2QFY27": "=SUM({col}15:{col}17)+1363620",
                    },
                },
                {
                    "label": "Total Liabilities",
                    "values": {"FY25": 714121.0, "FY26": 783300.0, "2QFY27": 898370.0},
                    "formulas": {
                        "FY25": "={col}18-1090106",
                        "FY26": "={col}18-1126270",
                        "2QFY27": "={col}18-1238715",
                    },
                },
                {
                    "label": "Total Equity",
                    "values": {"FY25": 1078393.0, "FY26": 1118425.0, "2QFY27": 1231072.0},
                    "formulas": {
                        "FY25": "={col}18-{col}19-11713",
                        "FY26": "={col}18-{col}19-7845",
                        "2QFY27": "={col}18-{col}19-7643",
                    },
                },
            ],
        ),
        (
            "Cash Flow Statement",
            [
                {
                    "label": "Operating Cash Flow",
                    "values": {"FY24": 182593.0, "FY25": 163509.0, "2QFY26": 10099.0, "FY26": 76213.0, "2QFY27": 15690.0},
                },
                {
                    "label": "Investing Cash Flow",
                    "values": {"FY24": -21824.0, "FY25": -185415.0, "2QFY26": -69652.0, "FY26": -67336.0, "2QFY27": -19831.0},
                },
                {
                    "label": "Financing Cash Flow",
                    "values": {"FY24": -108244.0, "FY25": -76215.0, "2QFY26": 10902.0, "FY26": -20573.0, "2QFY27": 52695.0},
                },
            ],
        ),
    ]
    return _build_small_model(
        path,
        sheet_name="Model - BABA",
        a1_text=a1_text,
        period_headers=headers,
        sections=sections,
    )


def _rows_by_label(mapping_doc: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {r["label"]: r for r in mapping_doc["rows"]}


# ---------------------------------------------------------------------------
# 1. Three-company first-run mapping acceptance (DASH, UBER, BABA)
# ---------------------------------------------------------------------------


def test_dash_first_run_confirms_major_items_infers_usd_millions_and_idempotent_rerun(tmp_path: Path) -> None:
    """DASH: unit inferred to USD 1,000,000 & written via model_basis.py; major 3-statement items confirmed; 2nd run identical."""
    ws = tmp_path / "ws_dash"
    _stage_and_build_snapshot(ws, "DASH", "2026Q3", 12)
    model_p = _build_dash_small_model(ws / "model" / "DASH-model-v01.xlsx")
    fp_p = _write_fingerprint_json(model_p, "DASH", ws / "tmp" / "dash_fp.json")
    report_p = ws / "research" / "r1" / "model_dump" / "actuals-mapping-report.md"

    # Before map: model_basis is unknown (A1 has no unit text)
    fp_dict = json.loads(fp_p.read_text(encoding="utf-8"))
    basis_before = model_basis.resolve_model_basis(ws, "DASH", "Model - DASH", fp_dict)
    assert basis_before["status"] == "unknown"

    # First run
    res1 = _run_map_cli(
        ws,
        ticker="DASH",
        model_path=model_p,
        fingerprint_path=fp_p,
        snapshots_arg=ws / "data" / "actuals" / "DASH",
        report_path=report_p,
    )
    assert res1.returncode == 0, res1.stderr
    stdout1 = json.loads(res1.stdout)
    assert stdout1["ok"] is True

    mapping_p = ws / "data" / "actuals" / "DASH" / "mapping.json"
    assert mapping_p.is_file()
    assert report_p.is_file()
    raw_run1 = mapping_p.read_bytes()
    doc1 = json.loads(raw_run1.decode("utf-8"))

    # Unit inference succeeded uniquely -> USD / 1,000,000 persisted via model_basis.py
    basis_after = model_basis.resolve_model_basis(ws, "DASH", "Model - DASH", fp_dict)
    assert basis_after["status"] == "declared"
    assert basis_after["currency"] == "USD"
    assert basis_after["unit_scale"] == 1_000_000

    mb_sheet = doc1["model_basis"]["sheets"]["Model - DASH"]
    assert mb_sheet["currency"] == "USD"
    assert mb_sheet["unit_scale"] == 1_000_000
    assert mb_sheet["status"] == "confirmed"
    assert mb_sheet["confirmed_by"] == "value_match"

    # Verify major lines across Income Statement, Balance Sheet, Cash Flow, and KPIs
    by_lbl = _rows_by_label(doc1)
    expected_confirmed_fill = [
        "Revenue",
        "Cost of revenue",
        "Research and development",
        "Sales and marketing",
        "General and administrative",
        "Diluted EPS",
        "Cash and cash equivalents",
        "Accounts receivable, net",
        "Goodwill",
        "Accounts payable",
        "Operating Cash Flow",
        "Free Cash Flow",
    ]
    for lbl in expected_confirmed_fill:
        row = by_lbl[lbl]
        assert row["role"] == "fill", f"{lbl} expected role=fill"
        assert row["status"] == "confirmed", f"{lbl} expected confirmed, got {row['status']}: {row}"
        assert row["confirmed_by"] == "value_match"
        assert len(row["sources"]) >= 1
        assert len(row["match_evidence"]["periods"]) >= 2
        for src in row["sources"]:
            if src.get("kind") == "table":
                assert src.get("source_file"), f"table source missing source_file: {src}"
                assert src.get("table"), f"table source missing table locator: {src}"
                assert src.get("statement"), f"table source missing statement: {src}"

    # Check rows: Operating Income & Total Liabilities confirm uniquely; Total Assets equals Total L&E -> ambiguous (no label tiebreak)
    for check_lbl in ("Operating Income", "Total Liabilities"):
        row = by_lbl[check_lbl]
        assert row["role"] == "check", f"{check_lbl} expected role=check"
        assert row["status"] == "confirmed", f"{check_lbl} expected confirmed, got {row['status']}: {row}"
        assert row["confirmed_by"] == "value_match"
    assert by_lbl["Total Assets"]["role"] == "check"
    assert by_lbl["Total Assets"]["status"] == "ambiguous"
    assert len(by_lbl["Total Assets"].get("candidates") or []) >= 2

    # DASH NCI is $1M (inside 1M rounding tolerance), so NetIncomeLoss & ProfitLoss both match -> ambiguous
    assert by_lbl["Net Income Attributable to Common Stockholders"]["status"] == "ambiguous"

    # Unscaled shares / count rows require multi-scale trial -> capped at proposed (never auto-confirmed)
    assert by_lbl["Diluted EPS"]["value_kind"] == "per_share"
    assert by_lbl["Diluted EPS"]["scale"] == 1
    assert by_lbl["Weighted-average diluted shares"]["value_kind"] == "shares"
    assert by_lbl["Weighted-average diluted shares"]["status"] == "proposed"
    assert by_lbl["Weighted-average diluted shares"]["scale"] == 1_000_000
    assert by_lbl["Total Orders"]["value_kind"] == "count"
    assert by_lbl["Total Orders"]["status"] == "proposed"
    assert by_lbl["Total Orders"]["scale"] == 1_000_000
    assert by_lbl["Revenue"]["scale"] is None  # inherits sheet unit_scale

    # Custom internal row with no disclosure match -> unmapped (graceful, non-blocking)
    assert by_lbl["Internal Cohort Retention Index"]["status"] == "unmapped"

    # Report contains required sections including unmatched disclosed items
    rep_text = report_p.read_text(encoding="utf-8")
    assert "## 单位声明与推断" in rep_text
    assert "## 已确认映射" in rep_text
    assert "## 口径变化" in rep_text
    assert "## 披露了但模型没有对应行" in rep_text

    # Second run with identical inputs -> byte-for-byte identical mapping.json
    res2 = _run_map_cli(
        ws,
        ticker="DASH",
        model_path=model_p,
        fingerprint_path=fp_p,
        snapshots_arg=ws / "data" / "actuals" / "DASH",
        report_path=report_p,
    )
    assert res2.returncode == 0, res2.stderr
    assert mapping_p.read_bytes() == raw_run1


def test_uber_first_run_maps_annual_and_quarterly_three_statements(tmp_path: Path) -> None:
    """UBER: annual (12M) and Q4 (3M) lines across all 3 statements confirm cleanly."""
    ws = tmp_path / "ws_uber"
    _stage_and_build_snapshot(ws, "UBER", "2025Q4", 12)
    model_p = _build_uber_small_model(ws / "model" / "UBER-model-v01.xlsx")
    fp_p = _write_fingerprint_json(model_p, "UBER", ws / "tmp" / "uber_fp.json")
    report_p = ws / "research" / "r1" / "model_dump" / "actuals-mapping-report.md"

    res = _run_map_cli(
        ws,
        ticker="UBER",
        model_path=model_p,
        fingerprint_path=fp_p,
        snapshots_arg=ws / "data" / "actuals" / "UBER",
        report_path=report_p,
    )
    assert res.returncode == 0, res.stderr
    doc = json.loads((ws / "data" / "actuals" / "UBER" / "mapping.json").read_text(encoding="utf-8"))
    by_lbl = _rows_by_label(doc)

    assert doc["model_basis"]["sheets"]["Model - UBER"]["currency"] == "USD"
    assert doc["model_basis"]["sheets"]["Model - UBER"]["unit_scale"] == 1_000_000

    for lbl in (
        "Cost of revenue",
        "Research and development",
        "Sales and marketing",
        "General and administrative",
        "Operating Income",
        "Net Income Attributable to Stockholders",
        "Diluted EPS",
        "Cash and cash equivalents",
        "Accounts receivable, net",
        "Goodwill",
        "Total Liabilities",
        "Total Equity",
        "Net cash provided by operating activities",
        "Purchases of property and equipment",
        "Net cash used in investing activities",
        "Net cash used in financing activities",
    ):
        assert by_lbl[lbl]["status"] == "confirmed", f"UBER {lbl} got {by_lbl[lbl]}"
        assert by_lbl[lbl]["confirmed_by"] == "value_match"

    # Revenue matches both GAAP Revenues and segment breakdown 'Total' -> ambiguous (with us-gaap:Revenues listed first)
    assert by_lbl["Revenue"]["status"] == "ambiguous"
    assert any(
        s.get("kind") == "xbrl" and s.get("concept") == "us-gaap:Revenues"
        for c in by_lbl["Revenue"]["candidates"]
        for s in c.get("sources") or []
    )
    # Total Assets equals Total L&E -> ambiguous; Free Cash Flow appears in both Non-GAAP recon and operating highlights -> ambiguous;
    # unscaled diluted shares -> proposed
    assert by_lbl["Total Assets"]["status"] == "ambiguous"
    assert by_lbl["Free Cash Flow"]["status"] == "ambiguous"
    assert by_lbl["Weighted-average diluted shares"]["status"] == "proposed"
    # Check rows carry role='check'
    for check_lbl in ("Operating Income", "Total Assets", "Total Liabilities", "Total Equity", "Free Cash Flow"):
        assert by_lbl[check_lbl]["role"] == "check"


def test_baba_march_fye_rmb_matches_by_start_end_dates_and_detects_sign(tmp_path: Path) -> None:
    """BABA (FYE March, RMB): matches 20-F annual + 6-K Sep quarter by start/end dates even without FYE in A1."""
    ws = tmp_path / "ws_baba"
    _stage_and_build_snapshot(ws, "BABA", "FY2027Q2", 3)
    # Deliberately omit "(FY ends Mar)" from A1 to prove snapshot FYE=3 + start/end date matching works
    model_p = _build_baba_small_model(ws / "model" / "BABA-model-v01.xlsx", explicit_fye_in_header=False)
    fp_p = _write_fingerprint_json(model_p, "BABA", ws / "tmp" / "baba_fp.json")
    report_p = ws / "research" / "r1" / "model_dump" / "actuals-mapping-report.md"

    res = _run_map_cli(
        ws,
        ticker="BABA",
        model_path=model_p,
        fingerprint_path=fp_p,
        snapshots_arg=ws / "data" / "actuals" / "BABA",
        report_path=report_p,
    )
    assert res.returncode == 0, res.stderr
    doc = json.loads((ws / "data" / "actuals" / "BABA" / "mapping.json").read_text(encoding="utf-8"))
    by_lbl = _rows_by_label(doc)

    assert doc["model_basis"]["fiscal_year_end_month"] == 3
    assert doc["model_basis"]["sheets"]["Model - BABA"]["currency"] == "CNY"
    assert doc["model_basis"]["sheets"]["Model - BABA"]["unit_scale"] == 1_000_000

    # Revenue matches across both 20-F annual (FY24/FY25/FY26) and 6-K quarterly (2QFY26/2QFY27)
    rev = by_lbl["Revenue"]
    assert rev["status"] == "confirmed"
    assert "2QFY26" in rev["match_evidence"]["periods"] or "2QFY27" in rev["match_evidence"]["periods"]
    assert "FY26" in rev["match_evidence"]["periods"]
    assert any(s["kind"] == "xbrl" for s in rev["sources"])
    assert any(s["kind"] == "table" for s in rev["sources"])

    # Opposite-sign cost/expense lines (positive in model vs negative in disclosure) -> sign = -1
    for exp_lbl in (
        "Cost of revenue",
        "Product development expenses",
        "Sales and marketing expenses",
        "General and administrative expenses",
    ):
        assert by_lbl[exp_lbl]["status"] == "confirmed", f"BABA {exp_lbl}: {by_lbl[exp_lbl]}"
        assert by_lbl[exp_lbl]["sign"] == -1, f"BABA {exp_lbl} expected sign=-1"

    # Ratio row keeps fraction storage and confirms
    op_m = by_lbl["Operating Margin"]
    assert op_m["role"] == "check"
    assert op_m["value_kind"] == "percent"
    assert op_m["percent_storage"] == "fraction"
    assert op_m["status"] == "confirmed"

    # Balance sheet & cash flow lines confirm via date matching
    # (Total Assets -> ambiguous due to A == L+E; Diluted EPADS & Financing Cash Flow have different 20-F vs 6-K labels
    # on disjoint periods so they are no longer stitched -> ambiguous)
    for lbl in (
        "Operating Income",
        "Net Income",
        "Cash and cash equivalents",
        "Goodwill",
        "Property and equipment, net",
        "Total Liabilities",
        "Total Equity",
        "Operating Cash Flow",
        "Investing Cash Flow",
    ):
        assert by_lbl[lbl]["status"] == "confirmed", f"BABA {lbl} got {by_lbl[lbl]}"
    assert by_lbl["Total Assets"]["role"] == "check"
    assert by_lbl["Total Assets"]["status"] == "ambiguous"
    assert by_lbl["Diluted EPADS"]["status"] == "ambiguous"
    assert by_lbl["Financing Cash Flow"]["status"] == "ambiguous"


# ---------------------------------------------------------------------------
# 2. Reuse & change detection (§4.5): renamed row -> ambiguous, missing concept -> stale,
#    comparable-period mismatch -> 口径变化, manual overrides preserved
# ---------------------------------------------------------------------------


def test_reuse_detects_three_changes_and_preserves_manual_overrides(tmp_path: Path) -> None:
    """Verify all three §4.5 reuse checks plus preservation of agent/analyst/skip overrides."""
    ws = tmp_path / "ws_changes"
    snap_p = _stage_and_build_snapshot(ws, "DASH", "2026Q3", 12)
    model_v1 = _build_dash_small_model(ws / "model" / "DASH-model-v01.xlsx")
    fp_v1 = _write_fingerprint_json(model_v1, "DASH", ws / "tmp" / "fp_v1.json")
    rep_v1 = ws / "research" / "r1" / "mapping-report.md"

    # Initial run
    res1 = _run_map_cli(
        ws,
        ticker="DASH",
        model_path=model_v1,
        fingerprint_path=fp_v1,
        snapshots_arg=snap_p,
        report_path=rep_v1,
    )
    assert res1.returncode == 0, res1.stderr

    # Manually edit mapping.json:
    # - Set "Internal Cohort Retention Index" to confirmed_by="analyst"
    # - Set "Accounts payable" to confirmed_by="agent" with custom note
    # - Set "Free Cash Flow" to status="skip"
    mapping_p = ws / "data" / "actuals" / "DASH" / "mapping.json"
    doc = json.loads(mapping_p.read_text(encoding="utf-8"))
    for row in doc["rows"]:
        if row["label"] == "Internal Cohort Retention Index":
            row["status"] = "confirmed"
            row["confirmed_by"] = "analyst"
            row["sources"] = [{"kind": "table", "document_type": "EX-99.1", "statement": "other", "label": "Custom Metric", "dimension": None}]
            row["note"] = "analyst confirmed custom mapping"
        elif row["label"] == "Accounts payable":
            row["confirmed_by"] = "agent"
            row["note"] = "agent verified against 10-Q"
        elif row["label"] == "Free Cash Flow":
            row["status"] = "skip"
            row["note"] = "manual analyst override"
    mapping_p.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # Change 1: Rename "Research and development" in model v2 -> old row_key becomes `ambiguous`
    model_v2 = _build_dash_small_model(
        ws / "model" / "DASH-model-v02.xlsx",
        rename_rd_label="Technology and product engineering",
    )
    fp_v2 = _write_fingerprint_json(model_v2, "DASH", ws / "tmp" / "fp_v2.json")

    # Change 2 & 3 on a new snapshot:
    # - Rename Sales and marketing concept & table labels -> "Sales and marketing" becomes `stale` with new candidates
    # - Modify comparable 3Q25 Revenue (3446 -> 3620) -> "Revenue" stays `confirmed` and lands in `口径变化`
    snap_v2_data = json.loads(snap_p.read_text(encoding="utf-8"))
    for fact in snap_v2_data["facts"]:
        lbl_low = str(fact.get("label") or "").lower()
        concept = str(fact.get("concept") or "")
        # Change 2: replace S&M concept and label with a brand new name (keeping values so candidate search finds it!)
        if concept == "us-gaap:SellingAndMarketingExpense" or "sales and marketing" in lbl_low:
            if fact.get("concept"):
                fact["concept"] = "us-gaap:CustomerAcquisitionAndMarketingExpense"
            fact["label"] = "Customer acquisition and brand marketing"
        # Change 3: alter 3Q25 Revenue disclosed value (3446 -> 3620)
        if (
            concept == "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax"
            or lbl_low == "revenue"
        ) and fact["period"]["span"] == "3M" and fact["period"]["end"] == "2025-09-30":
            fact["value"] = 3620_000_000 if fact["unit_scale"] == 1 else 3620

    snap_v2_p = ws / "tmp" / "2026Q3_modified.snapshot.json"
    snap_v2_p.write_text(json.dumps(snap_v2_data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    rep_v2 = ws / "research" / "r2" / "mapping-report.md"
    res2 = _run_map_cli(
        ws,
        ticker="DASH",
        model_path=model_v2,
        fingerprint_path=fp_v2,
        snapshots_arg=snap_v2_p,
        report_path=rep_v2,
    )
    assert res2.returncode == 0, res2.stderr
    summary2 = json.loads(res2.stdout)
    assert summary2["row_changes"] >= 1
    assert summary2["stale_rows"] >= 1
    assert summary2["basis_changes"] >= 1

    doc2 = json.loads(mapping_p.read_text(encoding="utf-8"))
    by_key2 = {r["row_key"]: r for r in doc2["rows"]}
    rep_text2 = rep_v2.read_text(encoding="utf-8")

    # Assert Change 1: old "Research and development" row_key turned into `ambiguous`,
    # and the renamed row at the same row_hint is NOT auto-confirmed again
    old_rd = by_key2["Model - DASH|income_statement|Research and development"]
    assert old_rd["status"] == "ambiguous"
    new_rd = by_key2["Model - DASH|income_statement|Technology and product engineering"]
    assert new_rd["status"] != "confirmed"
    assert "## 模型行改名或删除" in rep_text2
    assert "Model - DASH|income_statement|Research and development" in rep_text2

    # Assert Change 2: "Sales and marketing" turned into `stale` and re-listed new candidate
    sm = by_key2["Model - DASH|income_statement|Sales and marketing"]
    assert sm["status"] == "stale"
    assert len(sm.get("candidates") or []) >= 1
    assert any(
        "Customer acquisition" in str(c.get("label") or "")
        or any(
            s.get("concept") == "us-gaap:CustomerAcquisitionAndMarketingExpense"
            for s in (c.get("sources") or [])
        )
        for c in sm["candidates"]
    )
    assert "## 失效映射（stale" in rep_text2

    # Assert Change 3: "Revenue" stayed `confirmed`, added note, and appeared in 口径变化
    rev = by_key2["Model - DASH|income_statement|Revenue"]
    assert rev["status"] == "confirmed"
    assert "可比期披露值与模型不一致" in rev["note"]
    assert "## 口径变化" in rep_text2
    assert "3446" in rep_text2 and "3620" in rep_text2

    # Assert manual overrides (`confirmed_by: analyst|agent`, `skip`) are preserved verbatim
    manual_analyst = by_key2["Model - DASH|operating_kpi|Internal Cohort Retention Index"]
    assert manual_analyst["status"] == "confirmed"
    assert manual_analyst["confirmed_by"] == "analyst"
    assert manual_analyst["note"] == "analyst confirmed custom mapping"

    manual_agent = by_key2["Model - DASH|balance_sheet|Accounts payable"]
    assert manual_agent["status"] == "confirmed"
    assert manual_agent["confirmed_by"] == "agent"
    assert manual_agent["note"] == "agent verified against 10-Q"

    manual_skip = by_key2["Model - DASH|cash_flow|Free Cash Flow"]
    assert manual_skip["status"] == "skip"
    assert manual_skip["note"] == "manual analyst override"


# ---------------------------------------------------------------------------
# 3. Decision-table & unit-inference edge cases (§3.4 & §4.3)
# ---------------------------------------------------------------------------


def test_decision_table_proposed_ambiguous_unmapped_and_ambiguous_unit_not_persisted(tmp_path: Path) -> None:
    """Verify proposed (1-period + label & label-only), ambiguous (tied segments), unmapped, and uncertain unit inference."""
    ws = tmp_path / "ws_edge"
    # Synthetic snapshot with:
    # - 1 period for "Revenue" (tests 1-period + label -> proposed)
    # - 2 periods for two distinct segments with IDENTICAL values (tests ambiguous)
    # - 0 matching periods for "Goodwill" (tests label-only -> proposed)
    # - 1 extra disclosed item "New Segment Revenue" (tests unmatched disclosed section)
    snap = {
        "schema_version": 1,
        "ticker": "ACME",
        "period": "2026Q2",
        "fiscal_year_end_month": 12,
        "sources": [
            {"source_id": "10-Q-2026Q2", "kind": "xbrl", "form": "10-Q", "path": "data/filings/ACME/2026Q2/cf.json"},
            {"source_id": "8-K-2026Q2", "kind": "table", "form": "8-K", "document_type": "EX-99.1", "path": "data/filings/ACME/2026Q2/pr.md"},
        ],
        "facts": [
            # Only 1 comparable period for Revenue -> proposed (1-period + label match)
            {
                "fact_id": "f0001",
                "source_id": "10-Q-2026Q2",
                "concept": "us-gaap:Revenues",
                "label": "Revenue",
                "statement": "income",
                "dimension": None,
                "period": {"type": "duration", "start": "2026-01-01", "end": "2026-03-31", "span": "3M"},
                "value": 500_000_000,
                "unit_scale": 1,
                "currency": "USD",
                "value_kind": "money",
                "derived": False,
                "restated": False,
                "locator": {"table": None, "row": None, "col": None},
            },
            # Two segments with identical numbers in Q1 and Q2 -> ambiguous
            {
                "fact_id": "f0002",
                "source_id": "8-K-2026Q2",
                "concept": None,
                "label": "Region Alpha Revenue",
                "statement": "segment",
                "dimension": "Region Alpha",
                "period": {"type": "duration", "start": "2026-01-01", "end": "2026-03-31", "span": "3M"},
                "value": 250,
                "unit_scale": 1_000_000,
                "currency": "USD",
                "value_kind": "money",
                "derived": False,
                "restated": False,
                "locator": {"table": "Segments", "row": 1, "col": 1},
            },
            {
                "fact_id": "f0003",
                "source_id": "8-K-2026Q2",
                "concept": None,
                "label": "Region Alpha Revenue",
                "statement": "segment",
                "dimension": "Region Alpha",
                "period": {"type": "duration", "start": "2026-04-01", "end": "2026-06-30", "span": "3M"},
                "value": 260,
                "unit_scale": 1_000_000,
                "currency": "USD",
                "value_kind": "money",
                "derived": False,
                "restated": False,
                "locator": {"table": "Segments", "row": 1, "col": 2},
            },
            {
                "fact_id": "f0004",
                "source_id": "8-K-2026Q2",
                "concept": None,
                "label": "Region Beta Revenue",
                "statement": "segment",
                "dimension": "Region Beta",
                "period": {"type": "duration", "start": "2026-01-01", "end": "2026-03-31", "span": "3M"},
                "value": 250,
                "unit_scale": 1_000_000,
                "currency": "USD",
                "value_kind": "money",
                "derived": False,
                "restated": False,
                "locator": {"table": "Segments", "row": 2, "col": 1},
            },
            {
                "fact_id": "f0005",
                "source_id": "8-K-2026Q2",
                "concept": None,
                "label": "Region Beta Revenue",
                "statement": "segment",
                "dimension": "Region Beta",
                "period": {"type": "duration", "start": "2026-04-01", "end": "2026-06-30", "span": "3M"},
                "value": 260,
                "unit_scale": 1_000_000,
                "currency": "USD",
                "value_kind": "money",
                "derived": False,
                "restated": False,
                "locator": {"table": "Segments", "row": 2, "col": 2},
            },
            # Goodwill only in Q2 (model has no Q2 BS history yet -> label-only proposed)
            {
                "fact_id": "f0006",
                "source_id": "10-Q-2026Q2",
                "concept": "us-gaap:Goodwill",
                "label": "Goodwill",
                "statement": "balance",
                "dimension": None,
                "period": {"type": "instant", "start": None, "end": "2026-06-30", "span": "instant"},
                "value": 900_000_000,
                "unit_scale": 1,
                "currency": "USD",
                "value_kind": "money",
                "derived": False,
                "restated": False,
                "locator": {"table": None, "row": None, "col": None},
            },
            # Extra disclosed item not in model -> unmatched section
            {
                "fact_id": "f0007",
                "source_id": "8-K-2026Q2",
                "concept": None,
                "label": "Cloud Services Revenue",
                "statement": "segment",
                "dimension": "Cloud Services",
                "period": {"type": "duration", "start": "2026-04-01", "end": "2026-06-30", "span": "3M"},
                "value": 120,
                "unit_scale": 1_000_000,
                "currency": "USD",
                "value_kind": "money",
                "derived": False,
                "restated": False,
                "locator": {"table": "Segments", "row": 3, "col": 2},
            },
        ],
        "warnings": [],
    }
    snap_p = ws / "data" / "actuals" / "ACME" / "2026Q2.snapshot.json"
    snap_p.parent.mkdir(parents=True, exist_ok=True)
    snap_p.write_text(json.dumps(snap, indent=2) + "\n", encoding="utf-8")

    # Part A: Explicit USD MM model -> tests proposed / ambiguous / unmapped
    model_a = _build_small_model(
        ws / "model" / "ACME-model-v01.xlsx",
        sheet_name="Model - ACME",
        a1_text="USD MM",
        period_headers=["1Q26", "2Q26", "3Q26E"],
        sections=[
            (
                "Income Statement",
                [
                    {"label": "Revenue", "values": {"1Q26": 500.0}},
                    {"label": "Mystery Line", "values": {"1Q26": 77.0, "2Q26": 88.0}},
                ],
            ),
            (
                "Segments",
                [
                    {"label": "Core Division", "values": {"1Q26": 250.0, "2Q26": 260.0}},
                ],
            ),
            (
                "Balance Sheet",
                [
                    {"label": "Goodwill", "values": {"1Q26": 850.0}},
                ],
            ),
        ],
    )
    fp_a = _write_fingerprint_json(model_a, "ACME", ws / "tmp" / "acme_a.json")
    rep_a = ws / "tmp" / "rep_a.md"
    res_a = _run_map_cli(ws, ticker="ACME", fingerprint_path=fp_a, snapshots_arg=snap_p, report_path=rep_a)
    assert res_a.returncode == 0, res_a.stderr
    doc_a = json.loads((ws / "data" / "actuals" / "ACME" / "mapping.json").read_text(encoding="utf-8"))
    by_lbl_a = _rows_by_label(doc_a)

    assert by_lbl_a["Revenue"]["status"] == "proposed"
    assert len(by_lbl_a["Revenue"].get("candidates") or []) >= 1
    assert by_lbl_a["Core Division"]["status"] == "ambiguous"
    assert len(by_lbl_a["Core Division"].get("candidates") or []) == 2
    assert by_lbl_a["Goodwill"]["status"] == "proposed"  # label-only match
    assert by_lbl_a["Mystery Line"]["status"] == "unmapped"
    assert "Cloud Services Revenue" in rep_a.read_text(encoding="utf-8")

    # Part B: Model with NO unit declaration and FX-mismatched values (ratio 7.2x, not power of 10)
    # -> MUST NOT write to model_basis store, sets status="proposed", explains in report
    ws_fx = tmp_path / "ws_fx"
    snap_fx = ws_fx / "data" / "actuals" / "FXCO" / "2026Q2.snapshot.json"
    snap_fx.parent.mkdir(parents=True, exist_ok=True)
    snap_fx_doc = dict(snap, ticker="FXCO")
    snap_fx.write_text(json.dumps(snap_fx_doc, indent=2) + "\n", encoding="utf-8")

    model_fx = _build_small_model(
        ws_fx / "model" / "FXCO-model-v01.xlsx",
        sheet_name="Model - FXCO",
        a1_text="FXCO Model",  # no unit text
        period_headers=["1Q26", "2Q26"],
        sections=[
            (
                "Income Statement",
                [
                    # 500M USD disclosed vs 3600 (RMB ~7.2x) in model -> ratio not power of 10
                    {"label": "Revenue", "values": {"1Q26": 3600.0}},
                ],
            ),
        ],
    )
    fp_fx = _write_fingerprint_json(model_fx, "FXCO", ws_fx / "tmp" / "fx_fp.json")
    rep_fx = ws_fx / "tmp" / "fx_rep.md"
    res_fx = _run_map_cli(ws_fx, ticker="FXCO", fingerprint_path=fp_fx, snapshots_arg=snap_fx, report_path=rep_fx)
    assert res_fx.returncode == 0, res_fx.stderr

    # Must NOT have written a confirmed declaration to model_basis.py store
    fp_fx_dict = json.loads(fp_fx.read_text(encoding="utf-8"))
    basis_fx = model_basis.resolve_model_basis(ws_fx, "FXCO", "Model - FXCO", fp_fx_dict)
    assert basis_fx["status"] == "unknown"
    assert not (ws_fx / "data" / "model_line_mapping_FXCO.json").exists()

    doc_fx = json.loads((ws_fx / "data" / "actuals" / "FXCO" / "mapping.json").read_text(encoding="utf-8"))
    assert doc_fx["model_basis"]["sheets"]["Model - FXCO"]["status"] == "proposed"
    rep_fx_text = rep_fx.read_text(encoding="utf-8")
    assert "未写入 model_basis" in rep_fx_text


def test_script_stays_stdlib_only_and_neutral_and_fault_isolated(tmp_path: Path) -> None:
    """Verify stdlib-only top-level imports, fault isolation for bad row entries, and neutral synonym table."""
    src = AUTOFILL_SCRIPT.read_text(encoding="utf-8")
    tree = ast.parse(src)
    top_imports: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                top_imports.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            top_imports.add(node.module.split(".")[0])
    non_stdlib = top_imports - set(sys.stdlib_module_names)
    assert non_stdlib == set(), f"Unexpected third-party top-level imports: {non_stdlib}"

    # Verify fault isolation: corrupt row entry inside fingerprint does not crash other rows
    ws = tmp_path / "ws_fault"
    snap_p = _stage_and_build_snapshot(ws, "DASH", "2026Q3", 12)
    model_p = _build_dash_small_model(ws / "model" / "DASH-model-v01.xlsx")
    fp = model_fingerprint.build_fingerprint(model_p, ticker="DASH")
    # Inject a malformed non-dict row and a row with non-numeric row key into line_item_map
    fp["sheets"]["Model - DASH"]["line_item_map"]["bad_row"] = {"row": "not_an_int", "label": "Broken Row"}
    fp["sheets"]["Model - DASH"]["line_item_map"]["999"] = "corrupt_entry"

    result = model_actuals_autofill.build_mapping(
        workspace_dir=ws,
        ticker="DASH",
        fingerprint=fp,
        snapshots_args=[str(snap_p)],
    )
    by_lbl = _rows_by_label(result["mapping"])
    # Good rows still map normally
    assert by_lbl["Revenue"]["status"] == "confirmed"
    assert by_lbl["Cash and cash equivalents"]["status"] == "confirmed"


def test_bilingual_chinese_labels_restated_flag_model_only_cli_and_basis_helper_guard(tmp_path: Path) -> None:
    """Verify Chinese synonym matching (new model -> proposed), restated=true -> 口径变化, --model without --fingerprint, and model_basis guard."""
    ws = tmp_path / "ws_extra"
    snap_p = _stage_and_build_snapshot(ws, "BABA", "FY2027Q2", 3)

    # 1. New model with Chinese labels and NO historical actuals -> label-only `proposed` via generic bilingual synonyms
    cn_model = _build_small_model(
        ws / "model" / "BABA-cn-v01.xlsx",
        sheet_name="Model - BABA",
        a1_text="人民币百万元 (财年截止3月)",
        period_headers=["3QFY27E", "4QFY27E"],
        sections=[
            (
                "利润表",
                [
                    {"label": "营业收入", "values": {"3QFY27E": 280000.0}},
                    {"label": "营业成本", "values": {"3QFY27E": 170000.0}},
                    {"label": "研发费用", "values": {"3QFY27E": 23000.0}},
                ],
            ),
            (
                "资产负债表",
                [
                    {"label": "货币资金", "values": {"3QFY27E": 200000.0}},
                    {"label": "商誉", "values": {"3QFY27E": 240000.0}},
                ],
            ),
            (
                "现金流量表",
                [
                    {"label": "经营现金流", "values": {"3QFY27E": 18000.0}},
                ],
            ),
        ],
    )
    # Invoke CLI with `--model` ONLY (no `--fingerprint`)
    res_cn = _run_map_cli(ws, ticker="BABA", model_path=cn_model, snapshots_arg=snap_p)
    assert res_cn.returncode == 0, res_cn.stderr
    cn_doc = json.loads((ws / "data" / "actuals" / "BABA" / "mapping.json").read_text(encoding="utf-8"))
    cn_by_lbl = _rows_by_label(cn_doc)
    for zh_lbl in ("营业收入", "营业成本", "研发费用", "货币资金", "商誉", "经营现金流"):
        assert cn_by_lbl[zh_lbl]["status"] == "proposed", f"{zh_lbl}: {cn_by_lbl[zh_lbl]}"
        assert len(cn_by_lbl[zh_lbl].get("candidates") or []) >= 1

    # 2. XBRL `restated: true` triggers 口径变化 even when numeric values match
    ws_r = tmp_path / "ws_restated"
    snap_dash = _stage_and_build_snapshot(ws_r, "DASH", "2026Q3", 12)
    snap_r_data = json.loads(snap_dash.read_text(encoding="utf-8"))
    for fact in snap_r_data["facts"]:
        if fact.get("concept") == "us-gaap:ResearchAndDevelopmentExpense" and fact["period"]["end"] == "2025-09-30":
            fact["restated"] = True
    snap_dash.write_text(json.dumps(snap_r_data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    dash_m = _build_dash_small_model(ws_r / "model" / "DASH-model-v01.xlsx")
    rep_r = ws_r / "tmp" / "restated-report.md"
    res_r = _run_map_cli(ws_r, ticker="DASH", model_path=dash_m, snapshots_arg=snap_dash, report_path=rep_r)
    assert res_r.returncode == 0, res_r.stderr
    assert json.loads(res_r.stdout)["basis_changes"] >= 1
    assert "restated=true" in rep_r.read_text(encoding="utf-8")

    # 3. `model_basis.record_inferred_model_basis` never overwrites an existing manual `declared` entry
    ws_mb = tmp_path / "ws_mb"
    model_basis.declare_model_basis(
        workspace_dir=ws_mb,
        ticker="DEMO",
        sheet="Model - DEMO",
        currency="USD",
        unit_scale=1_000,
        evidence="manual analyst declaration",
    )
    res_inf = model_basis.record_inferred_model_basis(
        workspace_dir=ws_mb,
        ticker="DEMO",
        sheet="Model - DEMO",
        currency="USD",
        unit_scale=1_000_000,
        evidence=[{"cell": "C4", "label": "Revenue", "period": "3Q25", "model_value": 100.0, "disclosed_value": 1e8, "disclosed_unit": "USD", "source_id": "s1"}],
    )
    assert res_inf["status"] == "preserved"
    resolved_after = model_basis.resolve_model_basis(ws_mb, "DEMO", "Model - DEMO", {})
    assert resolved_after["unit_scale"] == 1_000


# ---------------------------------------------------------------------------
# 4. Round-2 review hardening tests (items 1-9)
# ---------------------------------------------------------------------------


def _make_fact(
    fid: str,
    *,
    source_id: str,
    label: str,
    statement: str,
    period: dict[str, Any],
    value: float,
    unit_scale: float = 1_000_000,
    currency: str | None = "USD",
    value_kind: str = "money",
    concept: str | None = None,
    dimension: str | None = None,
    table: str | None = "Main Table",
    restated: bool = False,
) -> dict[str, Any]:
    return {
        "fact_id": fid,
        "source_id": source_id,
        "concept": concept,
        "label": label,
        "statement": statement,
        "dimension": dimension,
        "period": period,
        "value": value,
        "unit_scale": unit_scale,
        "currency": currency,
        "value_kind": value_kind,
        "derived": False,
        "restated": restated,
        "locator": {"table": table, "row": 1, "col": 1},
    }


def _dur(start: str, end: str, span: str) -> dict[str, Any]:
    return {"type": "duration", "start": start, "end": end, "span": span}


def test_r2_item1_numeric_evidence_tightening(tmp_path: Path) -> None:
    """Same-value candidates -> ambiguous (no label tiebreak); near-zero ignored & undetermined sign -> sign=None/proposed;
    4Q25+FY2025 same end date counts as 1 period; cross-kind & multi-scale trial capped at proposed."""
    ws = tmp_path / "ws_r2_num"
    src_tbl = {"source_id": "pr-2025", "kind": "table", "form": "8-K", "document_type": "EX-99.1", "path": "data/filings/NUM/2025Q4/pr.md"}
    snap = {
        "schema_version": 1,
        "ticker": "NUM",
        "period": "2025Q4",
        "fiscal_year_end_month": 12,
        "sources": [src_tbl],
        "facts": [
            # 1a. Two distinct lines with IDENTICAL values across 2 periods: exact label 'Revenue' vs unrelated 'Metric Z'
            _make_fact("f1", source_id="pr-2025", label="Revenue", statement="income", period=_dur("2024-10-01", "2024-12-31", "3M"), value=500, table="IS"),
            _make_fact("f2", source_id="pr-2025", label="Revenue", statement="income", period=_dur("2025-10-01", "2025-12-31", "3M"), value=600, table="IS"),
            _make_fact("f3", source_id="pr-2025", label="Metric Z", statement="income", period=_dur("2024-10-01", "2024-12-31", "3M"), value=500, table="IS"),
            _make_fact("f4", source_id="pr-2025", label="Metric Z", statement="income", period=_dur("2025-10-01", "2025-12-31", "3M"), value=600, table="IS"),
            # 1b. Near-zero values (< 5 units of scale=1M): must NOT count as matching evidence
            _make_fact("f5", source_id="pr-2025", label="Restructuring", statement="income", period=_dur("2024-10-01", "2024-12-31", "3M"), value=1.0, table="IS"),
            _make_fact("f6", source_id="pr-2025", label="Restructuring", statement="income", period=_dur("2025-10-01", "2025-12-31", "3M"), value=2.0, table="IS"),
            # 1c. Same end date 2025-12-31 (4Q25 + FY2025): only 1 distinct period end date -> cannot confirm!
            _make_fact("f7", source_id="pr-2025", label="Research and development", statement="income", period=_dur("2025-10-01", "2025-12-31", "3M"), value=120, table="IS"),
            _make_fact("f8", source_id="pr-2025", label="Research and development", statement="income", period=_dur("2025-01-01", "2025-12-31", "12M"), value=450, table="IS"),
            # 1d. Cross-kind (model count vs disclosed money) in operating_kpi -> max proposed
            _make_fact("f9", source_id="pr-2025", label="Active Orders Value", statement="operating", period=_dur("2024-10-01", "2024-12-31", "3M"), value=800, value_kind="money", table="KPI"),
            _make_fact("f10", source_id="pr-2025", label="Active Orders Value", statement="operating", period=_dur("2025-10-01", "2025-12-31", "3M"), value=920, value_kind="money", table="KPI"),
            # 1e. Unscaled shares row (requires multi-scale trial) -> max proposed
            _make_fact("f11", source_id="pr-2025", label="Weighted-average shares - Diluted", statement="income", period=_dur("2024-10-01", "2024-12-31", "3M"), value=200_000, unit_scale=1_000, currency=None, value_kind="shares", table="IS"),
            _make_fact("f12", source_id="pr-2025", label="Weighted-average shares - Diluted", statement="income", period=_dur("2025-10-01", "2025-12-31", "3M"), value=210_000, unit_scale=1_000, currency=None, value_kind="shares", table="IS"),
            # 1f. Near-zero on model side + 6M on disclosed side (within 5-unit boundary -> sign indeterminate)
            _make_fact("f13", source_id="pr-2025", label="Other expense", statement="income", period=_dur("2024-10-01", "2024-12-31", "3M"), value=5.2, table="IS"),
            _make_fact("f14", source_id="pr-2025", label="Other expense", statement="income", period=_dur("2025-10-01", "2025-12-31", "3M"), value=5.4, table="IS"),
        ],
        "warnings": [],
    }
    snap_p = ws / "data" / "actuals" / "NUM" / "2025Q4.snapshot.json"
    snap_p.parent.mkdir(parents=True, exist_ok=True)
    snap_p.write_text(json.dumps(snap, indent=2) + "\n", encoding="utf-8")

    model_p = _build_small_model(
        ws / "model" / "NUM-model-v01.xlsx",
        sheet_name="Model - NUM",
        a1_text="USD MM",
        period_headers=["4Q24", "4Q25", "FY2025"],
        sections=[
            (
                "Income Statement",
                [
                    {"label": "Revenue", "values": {"4Q24": 500.0, "4Q25": 600.0}},
                    {"label": "Restructuring", "values": {"4Q24": 1.0, "4Q25": 2.0}},
                    {"label": "Research and development", "values": {"4Q25": 120.0, "FY2025": 450.0}},
                    {"label": "Weighted-average diluted shares", "values": {"4Q24": 200.0, "4Q25": 210.0}},
                    # Model has 4.5 (< 5.0 min_mag) vs disclosed 5.2/5.4 (diff <= 1.0 tol) -> matched but sign cannot be determined!
                    {"label": "Other expense", "values": {"4Q24": 4.5, "4Q25": 4.6}},
                ],
            ),
            (
                "Operating KPIs",
                [
                    {"label": "Total Orders", "values": {"4Q24": 800.0, "4Q25": 920.0}},
                ],
            ),
        ],
    )
    fp = model_fingerprint.build_fingerprint(model_p, ticker="NUM")
    res = model_actuals_autofill.build_mapping(workspace_dir=ws, ticker="NUM", fingerprint=fp, snapshots_args=[str(snap_p)])
    by_lbl = _rows_by_label(res["mapping"])

    # Equal-value candidates -> ambiguous even though "Revenue" has label_score=1.0 vs "Metric Z"=0.0
    assert by_lbl["Revenue"]["status"] == "ambiguous"
    assert len(by_lbl["Revenue"]["candidates"]) == 2
    # Near-zero (1.0, 2.0 < 5 units) NOT counted as numeric match -> label-only proposed, sign=None
    assert by_lbl["Restructuring"]["status"] == "proposed"
    assert by_lbl["Restructuring"]["sign"] is None
    assert all(c["matched_periods"] == [] for c in by_lbl["Restructuring"]["candidates"])
    # 4Q25 & FY2025 share 2025-12-31 -> counts as only 1 distinct period -> proposed (not confirmed!)
    assert by_lbl["Research and development"]["status"] == "proposed"
    # Multi-scale trial on unscaled shares -> proposed
    assert by_lbl["Weighted-average diluted shares"]["status"] == "proposed"
    # Cross-kind count vs money -> proposed
    assert by_lbl["Total Orders"]["status"] == "proposed"
    # Sign undetermined -> sign is None and capped at proposed
    assert by_lbl["Other expense"]["status"] == "proposed"
    assert by_lbl["Other expense"]["sign"] is None


def test_r2_item2_and_item8_table_traceability_and_no_cross_item_merge(tmp_path: Path) -> None:
    """Main vs appendix same-name tables carry source_file+table and re-verify against the exact same table;
    EBITDA vs Adjusted EBITDA are separate synonyms and never merge across disjoint periods."""
    ws = tmp_path / "ws_r2_src"
    src_tbl = {"source_id": "pr-1", "kind": "table", "form": "8-K", "document_type": "EX-99.1", "path": "data/filings/TRC/2026Q2/release.md"}
    snap_v1 = {
        "schema_version": 1,
        "ticker": "TRC",
        "period": "2026Q2",
        "fiscal_year_end_month": 12,
        "sources": [src_tbl],
        "facts": [
            # Main table vs Appendix table both have statement="income", label="Revenue", DIFFERENT values
            _make_fact("f1", source_id="pr-1", label="Revenue", statement="income", period=_dur("2026-01-01", "2026-03-31", "3M"), value=1000, table="Main Income Statement"),
            _make_fact("f2", source_id="pr-1", label="Revenue", statement="income", period=_dur("2026-04-01", "2026-06-30", "3M"), value=1100, table="Main Income Statement"),
            _make_fact("f3", source_id="pr-1", label="Revenue", statement="income", period=_dur("2026-01-01", "2026-03-31", "3M"), value=950, table="Appendix Non-Core Table"),
            _make_fact("f4", source_id="pr-1", label="Revenue", statement="income", period=_dur("2026-04-01", "2026-06-30", "3M"), value=1020, table="Appendix Non-Core Table"),
            # Disjoint periods: Q1 has EBITDA, Q2 has Adjusted EBITDA -> MUST NOT merge into 1 candidate
            _make_fact("f5", source_id="pr-1", label="EBITDA", statement="non_gaap", period=_dur("2026-01-01", "2026-03-31", "3M"), value=200, table="Non-GAAP"),
            _make_fact("f6", source_id="pr-1", label="Adjusted EBITDA", statement="non_gaap", period=_dur("2026-04-01", "2026-06-30", "3M"), value=240, table="Non-GAAP"),
        ],
        "warnings": [],
    }
    snap_p1 = ws / "data" / "actuals" / "TRC" / "2026Q2.snapshot.json"
    snap_p1.parent.mkdir(parents=True, exist_ok=True)
    snap_p1.write_text(json.dumps(snap_v1, indent=2) + "\n", encoding="utf-8")

    model_p = _build_small_model(
        ws / "model" / "TRC-model-v01.xlsx",
        sheet_name="Model - TRC",
        a1_text="USD MM",
        period_headers=["1Q26", "2Q26"],
        sections=[
            (
                "Income Statement",
                [
                    {"label": "Revenue", "values": {"1Q26": 1000.0, "2Q26": 1100.0}},
                ],
            ),
            (
                "Segments",
                [
                    {"label": "EBITDA", "values": {"1Q26": 200.0, "2Q26": 240.0}},
                ],
            ),
        ],
    )
    fp_p = _write_fingerprint_json(model_p, "TRC", ws / "tmp" / "fp.json")
    r1 = _run_map_cli(ws, ticker="TRC", fingerprint_path=fp_p, snapshots_arg=snap_p1)
    assert r1.returncode == 0, r1.stderr
    doc1 = json.loads((ws / "data" / "actuals" / "TRC" / "mapping.json").read_text(encoding="utf-8"))
    by_lbl1 = _rows_by_label(doc1)

    # Revenue confirmed with exact table identifier (source_file + table + statement)
    rev1 = by_lbl1["Revenue"]
    assert rev1["status"] == "confirmed"
    assert rev1["sources"][0]["source_file"] == "release.md"
    assert rev1["sources"][0]["table"] == "Main Income Statement"
    assert rev1["sources"][0]["statement"] == "income"

    # EBITDA & Adjusted EBITDA stayed separate -> NEVER merged into a 2-period confirmed candidate
    assert by_lbl1["EBITDA"]["status"] != "confirmed"

    # Re-verify with snapshot v2 where Main Income Statement drops Revenue while Appendix keeps it -> MUST become stale!
    snap_v2 = json.loads(json.dumps(snap_v1))
    snap_v2["facts"] = [f for f in snap_v2["facts"] if f["locator"]["table"] != "Main Income Statement"]
    snap_p2 = ws / "tmp" / "2026Q2_no_main.snapshot.json"
    snap_p2.write_text(json.dumps(snap_v2, indent=2) + "\n", encoding="utf-8")

    r2 = _run_map_cli(ws, ticker="TRC", fingerprint_path=fp_p, snapshots_arg=snap_p2)
    assert r2.returncode == 0, r2.stderr
    doc2 = json.loads((ws / "data" / "actuals" / "TRC" / "mapping.json").read_text(encoding="utf-8"))
    assert _rows_by_label(doc2)["Revenue"]["status"] == "stale"

    # Item 8 synonym table audit: EBITDA != Adjusted EBITDA, non-generic items removed
    assert model_actuals_autofill._canonical_synonym_key("EBITDA") == "ebitda"
    assert model_actuals_autofill._canonical_synonym_key("Adjusted EBITDA") == "adjusted_ebitda"
    for removed in (
        "technology and content",
        "senior notes",
        "convertible notes",
        "restricted cash and escrow receivables",
    ):
        assert model_actuals_autofill._canonical_synonym_key(removed) is None, f"{removed!r} should not be in generic synonyms"


def test_r2_item3_cy_column_skipped_for_non_december_fye(tmp_path: Path) -> None:
    """For non-December FYE companies, CY2025 calendar-year columns are skipped and noted in report."""
    ws = tmp_path / "ws_r2_cy"
    src_tbl = {"source_id": "pr-fy", "kind": "table", "form": "6-K", "document_type": "EX-99.1", "path": "data/filings/MAR/FY26/pr.md"}
    snap = {
        "schema_version": 1,
        "ticker": "MAR",
        "period": "FY2026",
        "fiscal_year_end_month": 3,
        "sources": [src_tbl],
        "facts": [
            _make_fact("f1", source_id="pr-fy", label="Revenue", statement="income", period=_dur("2024-04-01", "2025-03-31", "12M"), value=1000, currency="CNY", table="IS"),
            _make_fact("f2", source_id="pr-fy", label="Revenue", statement="income", period=_dur("2025-04-01", "2026-03-31", "12M"), value=1200, currency="CNY", table="IS"),
        ],
        "warnings": [],
    }
    snap_p = ws / "data" / "actuals" / "MAR" / "FY2026.snapshot.json"
    snap_p.parent.mkdir(parents=True, exist_ok=True)
    snap_p.write_text(json.dumps(snap, indent=2) + "\n", encoding="utf-8")

    # Model has ONLY CY2025 and FY26 (March FYE): CY2025 must be skipped, leaving only 1 period -> proposed (not confirmed!)
    model_p = _build_small_model(
        ws / "model" / "MAR-model-v01.xlsx",
        sheet_name="Model - MAR",
        a1_text="RMB MM (FY ends Mar)",
        period_headers=["CY2025", "FY26"],
        sections=[
            ("Income Statement", [{"label": "Revenue", "values": {"CY2025": 1000.0, "FY26": 1200.0}}]),
        ],
    )
    fp_p = _write_fingerprint_json(model_p, "MAR", ws / "tmp" / "fp.json")
    res = _run_map_cli(ws, ticker="MAR", fingerprint_path=fp_p, snapshots_arg=snap_p)
    assert res.returncode == 0, res.stderr
    doc = json.loads((ws / "data" / "actuals" / "MAR" / "mapping.json").read_text(encoding="utf-8"))
    # CY2025 was skipped, so only FY26 matched -> proposed (cannot confirm on 1 fiscal period!)
    assert _rows_by_label(doc)["Revenue"]["status"] == "proposed"
    # Default report path written automatically and notes skipped CY2025 column
    default_rep = ws / "data" / "actuals" / "MAR" / "mapping-report.md"
    assert default_rep.is_file()
    assert "CY2025" in default_rep.read_text(encoding="utf-8")


def test_r2_item4_inline_row_unit_does_not_vote_for_sheet_unit(tmp_path: Path) -> None:
    """Rows whose own label declares a unit (e.g. '(USD millions)') do NOT vote to infer the sheet unit."""
    ws = tmp_path / "ws_r2_inline"
    src_tbl = {"source_id": "pr-1", "kind": "table", "form": "8-K", "document_type": "EX-99.1", "path": "data/filings/INL/2026Q2/pr.md"}
    snap = {
        "schema_version": 1,
        "ticker": "INL",
        "period": "2026Q2",
        "fiscal_year_end_month": 12,
        "sources": [src_tbl],
        "facts": [
            _make_fact("f1", source_id="pr-1", label="Revenue", statement="income", period=_dur("2026-01-01", "2026-03-31", "3M"), value=500, table="IS"),
            _make_fact("f2", source_id="pr-1", label="Revenue", statement="income", period=_dur("2026-04-01", "2026-06-30", "3M"), value=600, table="IS"),
            _make_fact("f3", source_id="pr-1", label="Cost of revenue", statement="income", period=_dur("2026-01-01", "2026-03-31", "3M"), value=250, table="IS"),
            _make_fact("f4", source_id="pr-1", label="Cost of revenue", statement="income", period=_dur("2026-04-01", "2026-06-30", "3M"), value=300, table="IS"),
        ],
        "warnings": [],
    }
    snap_p = ws / "data" / "actuals" / "INL" / "2026Q2.snapshot.json"
    snap_p.parent.mkdir(parents=True, exist_ok=True)
    snap_p.write_text(json.dumps(snap, indent=2) + "\n", encoding="utf-8")

    model_p = _build_small_model(
        ws / "model" / "INL-model-v01.xlsx",
        sheet_name="Model - INL",
        a1_text="INL Model",  # no sheet-level unit declaration
        period_headers=["1Q26", "2Q26"],
        sections=[
            (
                "Income Statement",
                [
                    {"label": "Revenue (USD millions)", "values": {"1Q26": 500.0, "2Q26": 600.0}},
                    {"label": "Cost of revenue (USD millions)", "values": {"1Q26": 250.0, "2Q26": 300.0}},
                ],
            ),
        ],
    )
    fp = model_fingerprint.build_fingerprint(model_p, ticker="INL")
    res = model_actuals_autofill.build_mapping(workspace_dir=ws, ticker="INL", fingerprint=fp, snapshots_args=[str(snap_p)])
    # Sheet unit MUST NOT be inferred or written to model_basis
    assert res["mapping"]["model_basis"]["sheets"]["Model - INL"]["status"] == "proposed"
    assert not (ws / "data" / "model_line_mapping_INL.json").exists()
    assert model_basis.resolve_model_basis(ws, "INL", "Model - INL", fp)["status"] == "unknown"


def test_r2_item5_and_item6_manual_ambiguous_rename_sign_flip_and_stale_sticky(tmp_path: Path) -> None:
    """Analyst changing confirmed -> ambiguous is preserved; renamed row does NOT duplicate-confirm;
    sign flip enters 口径变化; stale stays stale even when older snapshot remains in --snapshots dir."""
    ws = tmp_path / "ws_r2_reuse"
    src_v1 = {"source_id": "pr-q1", "kind": "table", "form": "8-K", "document_type": "EX-99.1", "path": "data/filings/REU/2026Q1/pr.md"}
    snap_v1 = {
        "schema_version": 1,
        "ticker": "REU",
        "period": "2026Q1",
        "fiscal_year_end_month": 12,
        "sources": [src_v1],
        "facts": [
            _make_fact("f1", source_id="pr-q1", label="Revenue", statement="income", period=_dur("2025-10-01", "2025-12-31", "3M"), value=500, table="IS"),
            _make_fact("f2", source_id="pr-q1", label="Revenue", statement="income", period=_dur("2026-01-01", "2026-03-31", "3M"), value=600, table="IS"),
            _make_fact("f3", source_id="pr-q1", label="Sales and marketing", statement="income", period=_dur("2025-10-01", "2025-12-31", "3M"), value=100, table="IS"),
            _make_fact("f4", source_id="pr-q1", label="Sales and marketing", statement="income", period=_dur("2026-01-01", "2026-03-31", "3M"), value=120, table="IS"),
            _make_fact("f5", source_id="pr-q1", label="Research and development", statement="income", period=_dur("2025-10-01", "2025-12-31", "3M"), value=80, table="IS"),
            _make_fact("f6", source_id="pr-q1", label="Research and development", statement="income", period=_dur("2026-01-01", "2026-03-31", "3M"), value=90, table="IS"),
            _make_fact("f7", source_id="pr-q1", label="Operating income", statement="income", period=_dur("2025-10-01", "2025-12-31", "3M"), value=150, table="IS"),
            _make_fact("f8", source_id="pr-q1", label="Operating income", statement="income", period=_dur("2026-01-01", "2026-03-31", "3M"), value=180, table="IS"),
        ],
        "warnings": [],
    }
    snap_dir = ws / "data" / "actuals" / "REU"
    snap_dir.mkdir(parents=True, exist_ok=True)
    (snap_dir / "2026Q1.snapshot.json").write_text(json.dumps(snap_v1, indent=2) + "\n", encoding="utf-8")

    model_v1 = _build_small_model(
        ws / "model" / "REU-v1.xlsx",
        sheet_name="Model - REU",
        a1_text="USD MM",
        period_headers=["4Q25", "1Q26"],
        sections=[
            (
                "Income Statement",
                [
                    {"label": "Revenue", "values": {"4Q25": 500.0, "1Q26": 600.0}},
                    {"label": "Sales and marketing", "values": {"4Q25": 100.0, "1Q26": 120.0}},
                    {"label": "Research and development", "values": {"4Q25": 80.0, "1Q26": 90.0}},
                    {"label": "Operating income", "values": {"4Q25": 150.0, "1Q26": 180.0}},
                ],
            ),
        ],
    )
    fp_v1 = _write_fingerprint_json(model_v1, "REU", ws / "tmp" / "fp1.json")
    assert _run_map_cli(ws, ticker="REU", fingerprint_path=fp_v1, snapshots_arg=snap_dir).returncode == 0

    # Analyst edits mapping.json:
    # - Demotes Revenue from confirmed -> ambiguous (with confirmed_by="analyst")
    # - Marks Research and development as confirmed_by="analyst" (then we rename that row in model_v2!)
    mp = snap_dir / "mapping.json"
    doc = json.loads(mp.read_text(encoding="utf-8"))
    for row in doc["rows"]:
        if row["label"] == "Revenue":
            row["status"] = "ambiguous"
            row["confirmed_by"] = "analyst"
            row["note"] = "analyst flagged wrong match"
        elif row["label"] == "Research and development":
            row["confirmed_by"] = "analyst"
            row["note"] = "analyst verified R&D"
    mp.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # Add newer snapshot 2026Q2 (keeping 2026Q1 in snap_dir!):
    # - Sales and marketing is renamed in disclosure -> becomes stale
    # - Operating income flips sign in 1Q26 (+180 -> -180) -> sign flip in 口径变化!
    src_v2 = {"source_id": "pr-q2", "kind": "table", "form": "8-K", "document_type": "EX-99.1", "path": "data/filings/REU/2026Q2/pr.md"}
    snap_v2 = {
        "schema_version": 1,
        "ticker": "REU",
        "period": "2026Q2",
        "fiscal_year_end_month": 12,
        "sources": [src_v2],
        "facts": [
            _make_fact("g1", source_id="pr-q2", label="Revenue", statement="income", period=_dur("2026-04-01", "2026-06-30", "3M"), value=650, table="IS"),
            _make_fact("g2", source_id="pr-q2", label="Customer Acquisition", statement="income", period=_dur("2026-04-01", "2026-06-30", "3M"), value=130, table="IS"),
            _make_fact("g3", source_id="pr-q2", label="Research and development", statement="income", period=_dur("2026-04-01", "2026-06-30", "3M"), value=95, table="IS"),
            _make_fact("g4", source_id="pr-q2", label="Operating income", statement="income", period=_dur("2026-01-01", "2026-03-31", "3M"), value=-180, table="IS"),
            _make_fact("g5", source_id="pr-q2", label="Operating income", statement="income", period=_dur("2026-04-01", "2026-06-30", "3M"), value=200, table="IS"),
        ],
        "warnings": [],
    }
    (snap_dir / "2026Q2.snapshot.json").write_text(json.dumps(snap_v2, indent=2) + "\n", encoding="utf-8")

    # Model v2 renames row 6 ("Research and development" -> "Tech Engineering") at the exact same row_hint
    model_v2 = _build_small_model(
        ws / "model" / "REU-v2.xlsx",
        sheet_name="Model - REU",
        a1_text="USD MM",
        period_headers=["4Q25", "1Q26"],
        sections=[
            (
                "Income Statement",
                [
                    {"label": "Revenue", "values": {"4Q25": 500.0, "1Q26": 600.0}},
                    {"label": "Sales and marketing", "values": {"4Q25": 100.0, "1Q26": 120.0}},
                    {"label": "Tech Engineering", "values": {"4Q25": 80.0, "1Q26": 90.0}},
                    {"label": "Operating income", "values": {"4Q25": 150.0, "1Q26": 180.0}},
                ],
            ),
        ],
    )
    fp_v2 = _write_fingerprint_json(model_v2, "REU", ws / "tmp" / "fp2.json")

    # Run 2
    r2 = _run_map_cli(ws, ticker="REU", fingerprint_path=fp_v2, snapshots_arg=snap_dir)
    assert r2.returncode == 0, r2.stderr
    s2 = json.loads(r2.stdout)
    assert s2["basis_changes"] >= 1
    doc2 = json.loads(mp.read_text(encoding="utf-8"))
    by_lbl2 = _rows_by_label(doc2)

    # Analyst-demoted ambiguous row preserved verbatim (NOT re-confirmed)
    assert by_lbl2["Revenue"]["status"] == "ambiguous"
    assert by_lbl2["Revenue"]["confirmed_by"] == "analyst"
    assert by_lbl2["Revenue"]["note"] == "analyst flagged wrong match"

    # Renamed analyst row occupied by row_hint -> NO duplicate auto-confirmed "Tech Engineering" row
    assert "Tech Engineering" not in by_lbl2
    assert by_lbl2["Research and development"]["confirmed_by"] == "analyst"

    # Sign flip (+180 vs -180) flagged in 口径变化
    rep_text = (snap_dir / "mapping-report.md").read_text(encoding="utf-8")
    assert "符号翻转" in rep_text

    # Sales and marketing became stale
    assert by_lbl2["Sales and marketing"]["status"] == "stale"

    # Run 3 with BOTH 2026Q1 (old) and 2026Q2 (latest) still in snap_dir -> stale MUST STAY stale (no bounce back!)
    r3 = _run_map_cli(ws, ticker="REU", fingerprint_path=fp_v2, snapshots_arg=snap_dir)
    assert r3.returncode == 0, r3.stderr
    doc3 = json.loads(mp.read_text(encoding="utf-8"))
    assert _rows_by_label(doc3)["Sales and marketing"]["status"] == "stale"


def test_r2_item7_and_item9_wrong_ticker_skipped_and_no_snapshots_exits_zero(tmp_path: Path) -> None:
    """Snapshots with mismatched ticker are skipped & noted; when no valid snapshots exist, map exits 0 with default report."""
    ws = tmp_path / "ws_r2_empty"
    model_p = _build_small_model(
        ws / "model" / "TGT-model-v01.xlsx",
        sheet_name="Model - TGT",
        a1_text="USD MM",
        period_headers=["1Q26", "2Q26"],
        sections=[("Income Statement", [{"label": "Revenue", "values": {"1Q26": 100.0, "2Q26": 110.0}}])],
    )
    fp_p = _write_fingerprint_json(model_p, "TGT", ws / "tmp" / "fp.json")

    # Place ONLY another ticker's snapshot in the snapshots directory
    snap_dir = ws / "data" / "actuals" / "TGT"
    snap_dir.mkdir(parents=True, exist_ok=True)
    other_snap = {
        "schema_version": 1,
        "ticker": "OTHER",
        "period": "2026Q2",
        "fiscal_year_end_month": 12,
        "sources": [{"source_id": "s1", "kind": "table", "path": "p.md"}],
        "facts": [
            _make_fact("f1", source_id="s1", label="Revenue", statement="income", period=_dur("2026-01-01", "2026-03-31", "3M"), value=100, table="IS"),
        ],
        "warnings": [],
    }
    (snap_dir / "2026Q2.snapshot.json").write_text(json.dumps(other_snap, indent=2) + "\n", encoding="utf-8")

    res = _run_map_cli(ws, ticker="TGT", fingerprint_path=fp_p, snapshots_arg=snap_dir)
    assert res.returncode == 0, res.stderr
    summary = json.loads(res.stdout)
    assert summary["ok"] is True
    assert summary["skipped"] is True

    # Default report path written with both wrong-ticker skip notice AND no-snapshot notice
    default_rep = snap_dir / "mapping-report.md"
    assert default_rep.is_file()
    rep_text = default_rep.read_text(encoding="utf-8")
    assert "OTHER" in rep_text and "TGT" in rep_text
    assert "暂无披露快照，未做映射" in rep_text

    # Also test completely empty snapshots directory (0 files) -> exit code 0 + default report
    ws2 = tmp_path / "ws_r2_zero"
    res_zero = _run_map_cli(ws2, ticker="ZERO", fingerprint_path=fp_p)
    assert res_zero.returncode == 0, res_zero.stderr
    zero_rep = ws2 / "data" / "actuals" / "ZERO" / "mapping-report.md"
    assert zero_rep.is_file()
    assert "暂无披露快照，未做映射" in zero_rep.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 5. Round-3 final hardening tests (items 1-6)
# ---------------------------------------------------------------------------


def test_r3_item1_label_conflict_or_zero_score_never_confirms(tmp_path: Path) -> None:
    """Unique 2-period numeric match with conflicting synonym group (Adjusted EBITDA vs EBITDA) or label_score=0 -> proposed."""
    ws = tmp_path / "ws_r3_lbl"
    src_tbl = {"source_id": "pr-1", "kind": "table", "form": "8-K", "document_type": "EX-99.1", "path": "data/filings/LBL/2026Q2/pr.md"}
    snap = {
        "schema_version": 1,
        "ticker": "LBL",
        "period": "2026Q2",
        "fiscal_year_end_month": 12,
        "sources": [src_tbl],
        "facts": [
            # Candidate is unadjusted EBITDA, while model row is Adjusted EBITDA -> different synonym groups -> proposed!
            _make_fact("f1", source_id="pr-1", label="EBITDA", statement="operating", period=_dur("2026-01-01", "2026-03-31", "3M"), value=300, table="Summary"),
            _make_fact("f2", source_id="pr-1", label="EBITDA", statement="operating", period=_dur("2026-04-01", "2026-06-30", "3M"), value=350, table="Summary"),
            # Candidate has completely unrelated label (label_score == 0) matching 2 periods -> proposed!
            _make_fact("f3", source_id="pr-1", label="Depreciation expense", statement="income", period=_dur("2026-01-01", "2026-03-31", "3M"), value=75, table="IS"),
            _make_fact("f4", source_id="pr-1", label="Depreciation expense", statement="income", period=_dur("2026-04-01", "2026-06-30", "3M"), value=82, table="IS"),
        ],
        "warnings": [],
    }
    snap_p = ws / "data" / "actuals" / "LBL" / "2026Q2.snapshot.json"
    snap_p.parent.mkdir(parents=True, exist_ok=True)
    snap_p.write_text(json.dumps(snap, indent=2) + "\n", encoding="utf-8")

    model_p = _build_small_model(
        ws / "model" / "LBL-model-v01.xlsx",
        sheet_name="Model - LBL",
        a1_text="USD MM",
        period_headers=["1Q26", "2Q26"],
        sections=[
            ("Segments", [{"label": "Adjusted EBITDA", "values": {"1Q26": 300.0, "2Q26": 350.0}}]),
            ("Income Statement", [{"label": "Marketing Rebates", "values": {"1Q26": 75.0, "2Q26": 82.0}}]),
        ],
    )
    fp = model_fingerprint.build_fingerprint(model_p, ticker="LBL")
    res = model_actuals_autofill.build_mapping(workspace_dir=ws, ticker="LBL", fingerprint=fp, snapshots_args=[str(snap_p)])
    by_lbl = _rows_by_label(res["mapping"])

    assert by_lbl["Adjusted EBITDA"]["status"] == "proposed"
    assert by_lbl["Marketing Rebates"]["status"] == "proposed"


def test_r3_item2_combined_subtotal_and_component_never_stitched_across_disjoint_periods(tmp_path: Path) -> None:
    """Combined total ('Accounts payable and accrued liabilities current') and component ('Accrued expenses')
    on disjoint periods MUST NOT merge into one 2-period confirmed candidate."""
    assert model_actuals_autofill._canonical_synonym_key("accounts payable and accrued liabilities current") is None

    ws = tmp_path / "ws_r3_stitch"
    src_xbrl = {"source_id": "10-K-1", "kind": "xbrl", "form": "10-K", "path": "data/filings/STC/2026Q1/fin.json"}
    src_tbl = {"source_id": "8-K-1", "kind": "table", "form": "8-K", "document_type": "EX-99.1", "path": "data/filings/STC/2026Q1/pr.md"}
    snap = {
        "schema_version": 1,
        "ticker": "STC",
        "period": "2026Q1",
        "fiscal_year_end_month": 12,
        "sources": [src_xbrl, src_tbl],
        "facts": [
            # Period 1 (2025-12-31): combined subtotal from XBRL
            _make_fact(
                "f1",
                source_id="10-K-1",
                concept="us-gaap:AccountsPayableAndAccruedLiabilitiesCurrent",
                label="Accounts payable and accrued liabilities current",
                statement="balance",
                period={"type": "instant", "start": None, "end": "2025-12-31", "span": "instant"},
                value=400,
                table="balance",
            ),
            # Period 2 (2026-03-31): component only from press-release table
            _make_fact(
                "f2",
                source_id="8-K-1",
                label="Accrued expenses",
                statement="balance",
                period={"type": "instant", "start": None, "end": "2026-03-31", "span": "instant"},
                value=180,
                table="Balance Sheet",
            ),
            # Also test two same-synonym-group labels with DIFFERENT normalized labels on disjoint periods:
            # 'Operating expenses' (Q1) vs 'Total costs and expenses' (Q2) -> MUST NOT stitch!
            _make_fact(
                "f3",
                source_id="10-K-1",
                concept="us-gaap:OperatingExpenses",
                label="Operating expenses",
                statement="income",
                period=_dur("2025-10-01", "2025-12-31", "3M"),
                value=300,
                table="income",
            ),
            _make_fact(
                "f4",
                source_id="8-K-1",
                label="Total costs and expenses",
                statement="income",
                period=_dur("2026-01-01", "2026-03-31", "3M"),
                value=320,
                table="Income Statement",
            ),
        ],
        "warnings": [],
    }
    snap_p = ws / "data" / "actuals" / "STC" / "2026Q1.snapshot.json"
    snap_p.parent.mkdir(parents=True, exist_ok=True)
    snap_p.write_text(json.dumps(snap, indent=2) + "\n", encoding="utf-8")

    model_p = _build_small_model(
        ws / "model" / "STC-model-v01.xlsx",
        sheet_name="Model - STC",
        a1_text="USD MM",
        period_headers=["4Q25", "1Q26"],
        sections=[
            ("Balance Sheet", [{"label": "Accrued expenses", "values": {"4Q25": 400.0, "1Q26": 180.0}}]),
            ("Income Statement", [{"label": "Operating expenses", "values": {"4Q25": 300.0, "1Q26": 320.0}}]),
        ],
    )
    fp = model_fingerprint.build_fingerprint(model_p, ticker="STC")
    res = model_actuals_autofill.build_mapping(workspace_dir=ws, ticker="STC", fingerprint=fp, snapshots_args=[str(snap_p)])
    by_lbl = _rows_by_label(res["mapping"])

    assert by_lbl["Accrued expenses"]["status"] != "confirmed"
    assert by_lbl["Operating expenses"]["status"] != "confirmed"


def test_r3_item3_reuse_rechecks_uniqueness_for_auto_confirmed_but_preserves_manual(tmp_path: Path) -> None:
    """On reuse, if the latest snapshot introduces another candidate matching the same comparable periods,
    auto-confirmed (`value_match`) row downgrades to `proposed` (unified Round-4 rule), while manual `analyst` row stays `confirmed`."""
    ws = tmp_path / "ws_r3_uniq"
    src_v1 = {"source_id": "pr-1", "kind": "table", "form": "8-K", "document_type": "EX-99.1", "path": "data/filings/UNQ/2026Q1/pr.md"}
    snap_v1 = {
        "schema_version": 1,
        "ticker": "UNQ",
        "period": "2026Q1",
        "fiscal_year_end_month": 12,
        "sources": [src_v1],
        "facts": [
            _make_fact("f1", source_id="pr-1", label="Revenue", statement="income", period=_dur("2025-10-01", "2025-12-31", "3M"), value=500, table="IS"),
            _make_fact("f2", source_id="pr-1", label="Revenue", statement="income", period=_dur("2026-01-01", "2026-03-31", "3M"), value=600, table="IS"),
            _make_fact("f3", source_id="pr-1", label="Cost of revenue", statement="income", period=_dur("2025-10-01", "2025-12-31", "3M"), value=250, table="IS"),
            _make_fact("f4", source_id="pr-1", label="Cost of revenue", statement="income", period=_dur("2026-01-01", "2026-03-31", "3M"), value=300, table="IS"),
        ],
        "warnings": [],
    }
    snap_dir = ws / "data" / "actuals" / "UNQ"
    snap_dir.mkdir(parents=True, exist_ok=True)
    (snap_dir / "2026Q1.snapshot.json").write_text(json.dumps(snap_v1, indent=2) + "\n", encoding="utf-8")

    model_p = _build_small_model(
        ws / "model" / "UNQ-v1.xlsx",
        sheet_name="Model - UNQ",
        a1_text="USD MM",
        period_headers=["4Q25", "1Q26"],
        sections=[
            (
                "Income Statement",
                [
                    {"label": "Revenue", "values": {"4Q25": 500.0, "1Q26": 600.0}},
                    {"label": "Cost of revenue", "values": {"4Q25": 250.0, "1Q26": 300.0}},
                ],
            ),
        ],
    )
    fp_p = _write_fingerprint_json(model_p, "UNQ", ws / "tmp" / "fp.json")
    assert _run_map_cli(ws, ticker="UNQ", fingerprint_path=fp_p, snapshots_arg=snap_dir).returncode == 0

    # Mark Cost of revenue as analyst-confirmed; leave Revenue as auto `value_match`
    mp = snap_dir / "mapping.json"
    doc1 = json.loads(mp.read_text(encoding="utf-8"))
    assert _rows_by_label(doc1)["Revenue"]["status"] == "confirmed"
    for r in doc1["rows"]:
        if r["label"] == "Cost of revenue":
            r["confirmed_by"] = "analyst"
    mp.write_text(json.dumps(doc1, indent=2) + "\n", encoding="utf-8")

    # Latest snapshot introduces competing same-value lines for BOTH Revenue and Cost of revenue
    src_v2 = {"source_id": "pr-2", "kind": "table", "form": "8-K", "document_type": "EX-99.1", "path": "data/filings/UNQ/2026Q2/pr.md"}
    snap_v2 = {
        "schema_version": 1,
        "ticker": "UNQ",
        "period": "2026Q2",
        "fiscal_year_end_month": 12,
        "sources": [src_v2],
        "facts": [
            _make_fact("g1", source_id="pr-2", label="Revenue", statement="income", period=_dur("2025-10-01", "2025-12-31", "3M"), value=500, table="IS"),
            _make_fact("g2", source_id="pr-2", label="Revenue", statement="income", period=_dur("2026-01-01", "2026-03-31", "3M"), value=600, table="IS"),
            _make_fact("g3", source_id="pr-2", label="Gross Billings", statement="income", period=_dur("2025-10-01", "2025-12-31", "3M"), value=500, table="IS"),
            _make_fact("g4", source_id="pr-2", label="Gross Billings", statement="income", period=_dur("2026-01-01", "2026-03-31", "3M"), value=600, table="IS"),
            _make_fact("g5", source_id="pr-2", label="Cost of revenue", statement="income", period=_dur("2025-10-01", "2025-12-31", "3M"), value=250, table="IS"),
            _make_fact("g6", source_id="pr-2", label="Cost of revenue", statement="income", period=_dur("2026-01-01", "2026-03-31", "3M"), value=300, table="IS"),
            _make_fact("g7", source_id="pr-2", label="Direct Fulfillment", statement="income", period=_dur("2025-10-01", "2025-12-31", "3M"), value=250, table="IS"),
            _make_fact("g8", source_id="pr-2", label="Direct Fulfillment", statement="income", period=_dur("2026-01-01", "2026-03-31", "3M"), value=300, table="IS"),
        ],
        "warnings": [],
    }
    (snap_dir / "2026Q2.snapshot.json").write_text(json.dumps(snap_v2, indent=2) + "\n", encoding="utf-8")

    assert _run_map_cli(ws, ticker="UNQ", fingerprint_path=fp_p, snapshots_arg=snap_dir).returncode == 0
    doc2 = json.loads(mp.read_text(encoding="utf-8"))
    by_lbl2 = _rows_by_label(doc2)

    # Auto-confirmed Revenue downgraded to proposed (listing competing candidates); manual analyst Cost of revenue unaffected!
    assert by_lbl2["Revenue"]["status"] == "proposed"
    assert by_lbl2["Revenue"]["confirmed_by"] is None
    assert len(by_lbl2["Revenue"]["candidates"]) >= 2
    assert by_lbl2["Cost of revenue"]["status"] == "confirmed"
    assert by_lbl2["Cost of revenue"]["confirmed_by"] == "analyst"


def test_r3_item4_same_title_tables_distinguished_by_table_index(tmp_path: Path) -> None:
    """Two tables in the same file with identical titles get distinct table_index and never cross-talk on re-verification."""
    ws = tmp_path / "ws_r3_dup_tbl"
    src_tbl = {"source_id": "pr-1", "kind": "table", "form": "8-K", "document_type": "EX-99.1", "path": "data/filings/DUP/2026Q2/pr.md"}
    # Both tables carry the exact same locator.table="Summary", row=1 -> table_index=1 vs table_index=2
    snap_v1 = {
        "schema_version": 1,
        "ticker": "DUP",
        "period": "2026Q2",
        "fiscal_year_end_month": 12,
        "sources": [src_tbl],
        "facts": [
            # Table #1 (table_index=1): Revenue = 1000, 1100
            _make_fact("f1", source_id="pr-1", label="Revenue", statement="income", period=_dur("2026-01-01", "2026-03-31", "3M"), value=1000, table="Summary"),
            _make_fact("f2", source_id="pr-1", label="Revenue", statement="income", period=_dur("2026-04-01", "2026-06-30", "3M"), value=1100, table="Summary"),
            # Table #2 (table_index=2): SAME title "Summary", SAME label "Revenue", DIFFERENT values = 800, 850
            _make_fact("f3", source_id="pr-1", label="Revenue", statement="income", period=_dur("2026-01-01", "2026-03-31", "3M"), value=800, table="Summary"),
            _make_fact("f4", source_id="pr-1", label="Revenue", statement="income", period=_dur("2026-04-01", "2026-06-30", "3M"), value=850, table="Summary"),
        ],
        "warnings": [],
    }
    snap_p1 = ws / "data" / "actuals" / "DUP" / "2026Q2.snapshot.json"
    snap_p1.parent.mkdir(parents=True, exist_ok=True)
    snap_p1.write_text(json.dumps(snap_v1, indent=2) + "\n", encoding="utf-8")

    model_p = _build_small_model(
        ws / "model" / "DUP-v1.xlsx",
        sheet_name="Model - DUP",
        a1_text="USD MM",
        period_headers=["1Q26", "2Q26"],
        sections=[("Income Statement", [{"label": "Revenue", "values": {"1Q26": 800.0, "2Q26": 850.0}}])],
    )
    fp_p = _write_fingerprint_json(model_p, "DUP", ws / "tmp" / "fp.json")
    assert _run_map_cli(ws, ticker="DUP", fingerprint_path=fp_p, snapshots_arg=snap_p1).returncode == 0
    mp = ws / "data" / "actuals" / "DUP" / "mapping.json"
    doc1 = json.loads(mp.read_text(encoding="utf-8"))
    rev1 = _rows_by_label(doc1)["Revenue"]
    assert rev1["status"] == "confirmed"
    assert rev1["sources"][0]["table"] == "Summary"
    assert rev1["sources"][0]["table_index"] == 2

    # In v2, Table #1 keeps Revenue (1000, 1100) while Table #2 changes its value -> re-verify reads Table #2 only!
    # First: if Table #1 changes (1000 -> 9999) while Table #2 stays (800, 850) -> ZERO basis_changes for our row!
    snap_v2 = json.loads(json.dumps(snap_v1))
    snap_v2["facts"][0]["value"] = 9999
    snap_p2 = ws / "tmp" / "v2_tbl1_changed.snapshot.json"
    snap_p2.write_text(json.dumps(snap_v2, indent=2) + "\n", encoding="utf-8")
    r2 = _run_map_cli(ws, ticker="DUP", fingerprint_path=fp_p, snapshots_arg=snap_p2)
    assert r2.returncode == 0, r2.stderr
    assert json.loads(r2.stdout)["basis_changes"] == 0

    # Second: if Table #2 is removed (only Table #1 remains at table_index=1) -> MUST become stale (never silently read Table #1)!
    snap_v3 = json.loads(json.dumps(snap_v1))
    snap_v3["facts"] = snap_v3["facts"][:2]
    snap_p3 = ws / "tmp" / "v3_tbl2_gone.snapshot.json"
    snap_p3.write_text(json.dumps(snap_v3, indent=2) + "\n", encoding="utf-8")
    r3 = _run_map_cli(ws, ticker="DUP", fingerprint_path=fp_p, snapshots_arg=snap_p3)
    assert r3.returncode == 0, r3.stderr
    doc3 = json.loads(mp.read_text(encoding="utf-8"))
    assert _rows_by_label(doc3)["Revenue"]["status"] == "stale"

    # Also verify snapshot CLI disambiguates two same-title Markdown tables with (#1) and (#2)
    ws_md = tmp_path / "ws_r3_md_dup"
    md_p = ws_md / "data" / "filings" / "DUPM" / "2026Q2" / "pr.md"
    md_p.parent.mkdir(parents=True, exist_ok=True)
    md_p.write_text(
        "\n".join(
            [
                "### Summary",
                "(USD in millions)",
                "| Metric | Three Months Ended March 31, 2026 |",
                "| --- | --- |",
                "| Revenue | 1,000 |",
                "",
                "### Summary",
                "(USD in millions)",
                "| Metric | Three Months Ended March 31, 2026 |",
                "| --- | --- |",
                "| Revenue | 800 |",
            ]
        ),
        encoding="utf-8",
    )
    rs = subprocess.run(
        [sys.executable, str(AUTOFILL_SCRIPT), "snapshot", "--workspace-dir", str(ws_md), "--ticker", "DUPM", "--period", "2026Q2", "--fiscal-year-end-month", "12"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert rs.returncode == 0, rs.stderr
    snap_md = json.loads((ws_md / "data" / "actuals" / "DUPM" / "2026Q2.snapshot.json").read_text(encoding="utf-8"))
    tbl_names = [f["locator"]["table"] for f in snap_md["facts"]]
    assert tbl_names == ["Summary (#1)", "Summary (#2)"]


def test_r3_item5_either_side_near_zero_excluded_from_evidence(tmp_path: Path) -> None:
    """When EITHER model value OR disclosed value is below the near-zero floor (5 units), that period does NOT count as a match."""
    ws = tmp_path / "ws_r3_nz"
    src_tbl = {"source_id": "pr-1", "kind": "table", "form": "8-K", "document_type": "EX-99.1", "path": "data/filings/NZR/2026Q2/pr.md"}
    snap = {
        "schema_version": 1,
        "ticker": "NZR",
        "period": "2026Q2",
        "fiscal_year_end_month": 12,
        "sources": [src_tbl],
        "facts": [
            # Period 1: model=4.5 (<5) vs disclosed=5.2 (>=5), diff=0.7 <= 1.0 -> model side near-zero -> NOT counted!
            _make_fact("f1", source_id="pr-1", label="Other income", statement="income", period=_dur("2026-01-01", "2026-03-31", "3M"), value=5.2, table="IS"),
            # Period 2: model=5.2 (>=5) vs disclosed=4.5 (<5), diff=0.7 <= 1.0 -> disclosed side near-zero -> NOT counted!
            _make_fact("f2", source_id="pr-1", label="Other income", statement="income", period=_dur("2026-04-01", "2026-06-30", "3M"), value=4.5, table="IS"),
        ],
        "warnings": [],
    }
    snap_p = ws / "data" / "actuals" / "NZR" / "2026Q2.snapshot.json"
    snap_p.parent.mkdir(parents=True, exist_ok=True)
    snap_p.write_text(json.dumps(snap, indent=2) + "\n", encoding="utf-8")

    model_p = _build_small_model(
        ws / "model" / "NZR-v1.xlsx",
        sheet_name="Model - NZR",
        a1_text="USD MM",
        period_headers=["1Q26", "2Q26"],
        sections=[("Income Statement", [{"label": "Other income", "values": {"1Q26": 4.5, "2Q26": 5.2}}])],
    )
    fp = model_fingerprint.build_fingerprint(model_p, ticker="NZR")
    res = model_actuals_autofill.build_mapping(workspace_dir=ws, ticker="NZR", fingerprint=fp, snapshots_args=[str(snap_p)])
    row = _rows_by_label(res["mapping"])["Other income"]
    assert row["status"] == "proposed"
    assert row["sign"] is None
    assert all(c["matched_periods"] == [] for c in row["candidates"])


def test_r3_item6_nongaap_table_title_classified_before_formal_income_statement(tmp_path: Path) -> None:
    """'Non-GAAP Statements of Operations' and 'Adjusted Income Statement' classify as non_gaap, NEVER formal income."""
    assert model_actuals_autofill._classify_table_statement("Non-GAAP Statements of Operations") == "non_gaap"
    assert model_actuals_autofill._classify_table_statement("Adjusted Income Statement") == "non_gaap"
    assert model_actuals_autofill._classify_table_statement("Reconciliation of GAAP to Non-GAAP Statements of Operations") == "non_gaap"
    assert model_actuals_autofill._classify_table_statement("Condensed Consolidated Statements of Operations") == "income"

    # End-to-end snapshot check: Markdown table titled 'Non-GAAP Statements of Operations' emits statement='non_gaap'
    ws = tmp_path / "ws_r3_ng"
    md_p = ws / "data" / "filings" / "NGA" / "2026Q2" / "pr.md"
    md_p.parent.mkdir(parents=True, exist_ok=True)
    md_p.write_text(
        "\n".join(
            [
                "### Non-GAAP Statements of Operations",
                "(USD in millions)",
                "| Metric | Three Months Ended March 31, 2026 | Three Months Ended June 30, 2026 |",
                "| --- | --- | --- |",
                "| Revenue | 500 | 600 |",
            ]
        ),
        encoding="utf-8",
    )
    rs = subprocess.run(
        [sys.executable, str(AUTOFILL_SCRIPT), "snapshot", "--workspace-dir", str(ws), "--ticker", "NGA", "--period", "2026Q2", "--fiscal-year-end-month", "12"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert rs.returncode == 0, rs.stderr
    snap = json.loads((ws / "data" / "actuals" / "NGA" / "2026Q2.snapshot.json").read_text(encoding="utf-8"))
    assert len(snap["facts"]) == 2
    assert all(f["statement"] == "non_gaap" for f in snap["facts"])


# ---------------------------------------------------------------------------
# 6. Round-4 wrap-up tests (items 1-3)
# ---------------------------------------------------------------------------


def test_r4_item1_prepended_table_does_not_stale_unique_table(tmp_path: Path) -> None:
    """When a table's title is unique in a file, it is identified by source_file + table (no table_index);
    prepending a new table before it in the next quarter MUST NOT mark the row `stale`."""
    ws = tmp_path / "ws_r4_tbl"
    src_v1 = {"source_id": "pr-q1", "kind": "table", "form": "8-K", "document_type": "EX-99.1", "path": "data/filings/ORD/2026Q1/pr.md"}
    snap_v1 = {
        "schema_version": 1,
        "ticker": "ORD",
        "period": "2026Q1",
        "fiscal_year_end_month": 12,
        "sources": [src_v1],
        "facts": [
            _make_fact("f1", source_id="pr-q1", label="Revenue", statement="income", period=_dur("2025-10-01", "2025-12-31", "3M"), value=500, table="Consolidated Statements of Operations"),
            _make_fact("f2", source_id="pr-q1", label="Revenue", statement="income", period=_dur("2026-01-01", "2026-03-31", "3M"), value=600, table="Consolidated Statements of Operations"),
        ],
        "warnings": [],
    }
    snap_dir = ws / "data" / "actuals" / "ORD"
    snap_dir.mkdir(parents=True, exist_ok=True)
    snap_p1 = snap_dir / "2026Q1.snapshot.json"
    snap_p1.write_text(json.dumps(snap_v1, indent=2) + "\n", encoding="utf-8")

    model_p = _build_small_model(
        ws / "model" / "ORD-v1.xlsx",
        sheet_name="Model - ORD",
        a1_text="USD MM",
        period_headers=["4Q25", "1Q26"],
        sections=[("Income Statement", [{"label": "Revenue", "values": {"4Q25": 500.0, "1Q26": 600.0}}])],
    )
    fp_p = _write_fingerprint_json(model_p, "ORD", ws / "tmp" / "fp.json")
    assert _run_map_cli(ws, ticker="ORD", fingerprint_path=fp_p, snapshots_arg=snap_p1).returncode == 0
    mp = snap_dir / "mapping.json"
    doc1 = json.loads(mp.read_text(encoding="utf-8"))
    rev1 = _rows_by_label(doc1)["Revenue"]
    assert rev1["status"] == "confirmed"
    assert rev1["sources"][0]["table"] == "Consolidated Statements of Operations"
    assert "table_index" not in rev1["sources"][0]

    # Next quarter prepends an unrelated "Key Highlights" table BEFORE "Consolidated Statements of Operations"
    src_v2 = {"source_id": "pr-q2", "kind": "table", "form": "8-K", "document_type": "EX-99.1", "path": "data/filings/ORD/2026Q2/pr.md"}
    snap_v2 = {
        "schema_version": 1,
        "ticker": "ORD",
        "period": "2026Q2",
        "fiscal_year_end_month": 12,
        "sources": [src_v2],
        "facts": [
            _make_fact("h1", source_id="pr-q2", label="Active Users", statement="operating", period=_dur("2026-04-01", "2026-06-30", "3M"), value=50, value_kind="count", currency=None, table="Key Highlights"),
            _make_fact("g1", source_id="pr-q2", label="Revenue", statement="income", period=_dur("2025-10-01", "2025-12-31", "3M"), value=500, table="Consolidated Statements of Operations"),
            _make_fact("g2", source_id="pr-q2", label="Revenue", statement="income", period=_dur("2026-01-01", "2026-03-31", "3M"), value=600, table="Consolidated Statements of Operations"),
            _make_fact("g3", source_id="pr-q2", label="Revenue", statement="income", period=_dur("2026-04-01", "2026-06-30", "3M"), value=650, table="Consolidated Statements of Operations"),
        ],
        "warnings": [],
    }
    snap_p2 = snap_dir / "2026Q2.snapshot.json"
    snap_p2.write_text(json.dumps(snap_v2, indent=2) + "\n", encoding="utf-8")

    r2 = _run_map_cli(ws, ticker="ORD", fingerprint_path=fp_p, snapshots_arg=snap_p2)
    assert r2.returncode == 0, r2.stderr
    doc2 = json.loads(mp.read_text(encoding="utf-8"))
    rev2 = _rows_by_label(doc2)["Revenue"]
    assert rev2["status"] == "confirmed"
    assert rev2["sources"][0]["table"] == "Consolidated Statements of Operations"
    assert "table_index" not in rev2["sources"][0]


def test_r4_item2_weak_label_similarity_never_confirms(tmp_path: Path) -> None:
    """Unique 2-period value match MUST also satisfy label agreement (same synonym key OR lexical score >= 0.5);
    'Accrued expenses' vs 'Accounts payable and accrued liabilities current' stays `proposed`."""
    ws = tmp_path / "ws_r4_lbl"
    src_xbrl = {"source_id": "10-Q-1", "kind": "xbrl", "form": "10-Q", "path": "data/filings/WKL/2026Q1/cf.json"}
    snap = {
        "schema_version": 1,
        "ticker": "WKL",
        "period": "2026Q1",
        "fiscal_year_end_month": 12,
        "sources": [src_xbrl],
        "facts": [
            _make_fact(
                "f1",
                source_id="10-Q-1",
                concept="us-gaap:AccountsPayableAndAccruedLiabilitiesCurrent",
                label="Accounts payable and accrued liabilities current",
                statement="balance",
                period={"type": "instant", "start": None, "end": "2025-12-31", "span": "instant"},
                value=400,
                table="balance",
            ),
            _make_fact(
                "f2",
                source_id="10-Q-1",
                concept="us-gaap:AccountsPayableAndAccruedLiabilitiesCurrent",
                label="Accounts payable and accrued liabilities current",
                statement="balance",
                period={"type": "instant", "start": None, "end": "2026-03-31", "span": "instant"},
                value=420,
                table="balance",
            ),
            _make_fact(
                "f3",
                source_id="10-Q-1",
                concept="us-gaap:AccountsPayableCurrent",
                label="Accounts payable",
                statement="balance",
                period={"type": "instant", "start": None, "end": "2025-12-31", "span": "instant"},
                value=150,
                table="balance",
            ),
            _make_fact(
                "f4",
                source_id="10-Q-1",
                concept="us-gaap:AccountsPayableCurrent",
                label="Accounts payable",
                statement="balance",
                period={"type": "instant", "start": None, "end": "2026-03-31", "span": "instant"},
                value=165,
                table="balance",
            ),
        ],
        "warnings": [],
    }
    snap_p = ws / "data" / "actuals" / "WKL" / "2026Q1.snapshot.json"
    snap_p.parent.mkdir(parents=True, exist_ok=True)
    snap_p.write_text(json.dumps(snap, indent=2) + "\n", encoding="utf-8")

    model_p = _build_small_model(
        ws / "model" / "WKL-v1.xlsx",
        sheet_name="Model - WKL",
        a1_text="USD MM",
        period_headers=["4Q25", "1Q26"],
        sections=[
            (
                "Balance Sheet",
                [
                    {"label": "Accrued expenses", "values": {"4Q25": 400.0, "1Q26": 420.0}},
                    {"label": "Accounts payable", "values": {"4Q25": 150.0, "1Q26": 165.0}},
                ],
            ),
        ],
    )
    fp = model_fingerprint.build_fingerprint(model_p, ticker="WKL")
    res = model_actuals_autofill.build_mapping(workspace_dir=ws, ticker="WKL", fingerprint=fp, snapshots_args=[str(snap_p)])
    by_lbl = _rows_by_label(res["mapping"])

    assert by_lbl["Accrued expenses"]["status"] == "proposed"
    assert by_lbl["Accrued expenses"]["confirmed_by"] is None
    assert "0.50" in by_lbl["Accrued expenses"]["note"]
    assert by_lbl["Accounts payable"]["status"] == "confirmed"


def test_r4_item3_reuse_unified_rule_demotes_legacy_mismatch_and_restated_with_new_peer(tmp_path: Path) -> None:
    """Unified reuse rule for `value_match`:
    (a) Legacy auto-confirmed `Adjusted EBITDA -> EBITDA` is downgraded to `proposed` on reuse;
    (b) Auto-confirmed `Revenue` restated + new competing candidate matching old numbers is downgraded to `proposed`
        (and still reports 口径变化);
    (c) Manual `analyst` row is unaffected."""
    ws = tmp_path / "ws_r4_reuse"
    snap_dir = ws / "data" / "actuals" / "UNI"
    snap_dir.mkdir(parents=True, exist_ok=True)

    src_v1 = {"source_id": "pr-q1", "kind": "table", "form": "8-K", "document_type": "EX-99.1", "path": "data/filings/UNI/2026Q1/pr.md"}
    snap_v1 = {
        "schema_version": 1,
        "ticker": "UNI",
        "period": "2026Q1",
        "fiscal_year_end_month": 12,
        "sources": [src_v1],
        "facts": [
            _make_fact("f1", source_id="pr-q1", label="Revenue", statement="income", period=_dur("2025-10-01", "2025-12-31", "3M"), value=500, table="IS"),
            _make_fact("f2", source_id="pr-q1", label="Revenue", statement="income", period=_dur("2026-01-01", "2026-03-31", "3M"), value=600, table="IS"),
            _make_fact("f3", source_id="pr-q1", label="EBITDA", statement="operating", period=_dur("2025-10-01", "2025-12-31", "3M"), value=200, table="KPI"),
            _make_fact("f4", source_id="pr-q1", label="EBITDA", statement="operating", period=_dur("2026-01-01", "2026-03-31", "3M"), value=220, table="KPI"),
            _make_fact("f5", source_id="pr-q1", label="Cost of revenue", statement="income", period=_dur("2025-10-01", "2025-12-31", "3M"), value=250, table="IS"),
            _make_fact("f6", source_id="pr-q1", label="Cost of revenue", statement="income", period=_dur("2026-01-01", "2026-03-31", "3M"), value=300, table="IS"),
        ],
        "warnings": [],
    }
    (snap_dir / "2026Q1.snapshot.json").write_text(json.dumps(snap_v1, indent=2) + "\n", encoding="utf-8")

    model_p = _build_small_model(
        ws / "model" / "UNI-v1.xlsx",
        sheet_name="Model - UNI",
        a1_text="USD MM",
        period_headers=["4Q25", "1Q26"],
        sections=[
            (
                "Income Statement",
                [
                    {"label": "Revenue", "values": {"4Q25": 500.0, "1Q26": 600.0}},
                    {"label": "Cost of revenue", "values": {"4Q25": 250.0, "1Q26": 300.0}},
                ],
            ),
            (
                "Segments",
                [
                    {"label": "Adjusted EBITDA", "values": {"4Q25": 200.0, "1Q26": 220.0}},
                ],
            ),
        ],
    )
    fp_p = _write_fingerprint_json(model_p, "UNI", ws / "tmp" / "fp.json")
    assert _run_map_cli(ws, ticker="UNI", fingerprint_path=fp_p, snapshots_arg=snap_dir).returncode == 0

    # Simulate legacy mapping.json:
    # - Adjusted EBITDA had a legacy `value_match` confirmation pointing at unadjusted EBITDA
    # - Cost of revenue is manually confirmed by `analyst`
    mp = snap_dir / "mapping.json"
    doc1 = json.loads(mp.read_text(encoding="utf-8"))
    for row in doc1["rows"]:
        if row["label"] == "Adjusted EBITDA":
            row["status"] = "confirmed"
            row["confirmed_by"] = "value_match"
            row["sources"] = [
                {
                    "kind": "table",
                    "source_file": "pr.md",
                    "document_type": "EX-99.1",
                    "table": "KPI",
                    "statement": "operating",
                    "label": "EBITDA",
                    "dimension": None,
                }
            ]
            row["sign"] = 1
        elif row["label"] == "Cost of revenue":
            row["confirmed_by"] = "analyst"
    mp.write_text(json.dumps(doc1, indent=2) + "\n", encoding="utf-8")

    # Latest snapshot 2026Q2:
    # - Revenue is restated on 1Q26 (600 -> 620) AND a new same-value candidate "Total Revenue" (500, 600) appears
    # - EBITDA still exists unchanged (200, 220)
    # - Cost of revenue is also restated + new peer, but is `analyst`-confirmed so MUST stay `confirmed`
    src_v2 = {"source_id": "pr-q2", "kind": "table", "form": "8-K", "document_type": "EX-99.1", "path": "data/filings/UNI/2026Q2/pr.md"}
    snap_v2 = {
        "schema_version": 1,
        "ticker": "UNI",
        "period": "2026Q2",
        "fiscal_year_end_month": 12,
        "sources": [src_v2],
        "facts": [
            _make_fact("g1", source_id="pr-q2", label="Revenue", statement="income", period=_dur("2025-10-01", "2025-12-31", "3M"), value=500, table="IS"),
            _make_fact("g2", source_id="pr-q2", label="Revenue", statement="income", period=_dur("2026-01-01", "2026-03-31", "3M"), value=620, table="IS"),
            _make_fact("g3", source_id="pr-q2", label="Total Revenue", statement="income", period=_dur("2025-10-01", "2025-12-31", "3M"), value=500, table="IS"),
            _make_fact("g4", source_id="pr-q2", label="Total Revenue", statement="income", period=_dur("2026-01-01", "2026-03-31", "3M"), value=600, table="IS"),
            _make_fact("g5", source_id="pr-q2", label="EBITDA", statement="operating", period=_dur("2025-10-01", "2025-12-31", "3M"), value=200, table="KPI"),
            _make_fact("g6", source_id="pr-q2", label="EBITDA", statement="operating", period=_dur("2026-01-01", "2026-03-31", "3M"), value=220, table="KPI"),
            _make_fact("g7", source_id="pr-q2", label="Cost of revenue", statement="income", period=_dur("2025-10-01", "2025-12-31", "3M"), value=250, table="IS"),
            _make_fact("g8", source_id="pr-q2", label="Cost of revenue", statement="income", period=_dur("2026-01-01", "2026-03-31", "3M"), value=315, table="IS"),
            _make_fact("g9", source_id="pr-q2", label="Direct Costs", statement="income", period=_dur("2025-10-01", "2025-12-31", "3M"), value=250, table="IS"),
            _make_fact("g10", source_id="pr-q2", label="Direct Costs", statement="income", period=_dur("2026-01-01", "2026-03-31", "3M"), value=300, table="IS"),
        ],
        "warnings": [],
    }
    (snap_dir / "2026Q2.snapshot.json").write_text(json.dumps(snap_v2, indent=2) + "\n", encoding="utf-8")

    r2 = _run_map_cli(ws, ticker="UNI", fingerprint_path=fp_p, snapshots_arg=snap_dir)
    assert r2.returncode == 0, r2.stderr
    assert json.loads(r2.stdout)["basis_changes"] >= 1
    doc2 = json.loads(mp.read_text(encoding="utf-8"))
    by_lbl2 = _rows_by_label(doc2)

    # (a) Legacy Adjusted EBITDA -> EBITDA is no longer confirmed
    assert by_lbl2["Adjusted EBITDA"]["status"] == "proposed"
    assert by_lbl2["Adjusted EBITDA"]["confirmed_by"] is None
    assert len(by_lbl2["Adjusted EBITDA"]["candidates"]) >= 1

    # (b) Restated Revenue + new same-value peer is no longer confirmed, lists recomputed candidate, and notes 口径变化
    assert by_lbl2["Revenue"]["status"] == "proposed"
    assert by_lbl2["Revenue"]["confirmed_by"] is None
    assert any(c["label"] == "Total Revenue" for c in by_lbl2["Revenue"]["candidates"])
    assert "可比期披露值与模型不一致" in by_lbl2["Revenue"]["note"]

    # (c) Manual analyst Cost of revenue stays confirmed
    assert by_lbl2["Cost of revenue"]["status"] == "confirmed"
    assert by_lbl2["Cost of revenue"]["confirmed_by"] == "analyst"





def test_unadjusted_chinese_title_is_not_non_gaap() -> None:
    """「未经调整」 is a GAAP statement title; only 「经调整」 marks non-GAAP."""
    import importlib.util
    import sys
    from pathlib import Path

    path = Path(__file__).resolve().parents[3] / "plugins/dalton/skills/dalton-model/scripts/model_actuals_autofill.py"
    spec = importlib.util.spec_from_file_location("_maf_unadj", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_maf_unadj"] = mod
    spec.loader.exec_module(mod)
    assert mod._classify_table_statement("未经调整利润表") != "non_gaap"
    assert mod._classify_table_statement("经调整净利润调节表") == "non_gaap"
