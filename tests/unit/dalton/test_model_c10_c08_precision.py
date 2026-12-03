"""Unit & offline acceptance tests for Modeling v2 Step 3 (C10/C08 precision + Step 1 carry-over fixes).

Covers:
1. Step 1 carry-over:
   - `model_fingerprint.is_ratio_formula()` strips Excel string literals before checking `/` and cell refs
     (e.g. `=IF(F4="N/A",F5,F6)` is NOT a ratio formula).
   - `model_edit.py` classifies touched formulas, rollover_actual_cells, and
     recast_actual_cells using post-loop final cell values and headers (so formula -> number on the
     same cell within one plan is registered in `recast_actual_cells`, not `touched_formula_cells`).
2. C10 precision:
   - `_classify_section()` classifies `Cash position` / `Net cash` / `Liquidity` / `Working capital` /
     `Debt schedule` / `现金头寸` / `净现金` as `"balance_sheet"`.
   - `_EXPLICIT_BALANCE_LABEL_RE` covers standalone balance labels (`Net cash`, `Cash and cash
     equivalents`, NWC); cash-flow activity labels (`Change in NWC`, `... from operating activities`)
     stay flow. `_ENDING_LABEL_RE` keeps only ending / end of period / 期末 / share counts.
   - Explicit `formula_hint_type` (`ending_balance`, `flow`, `average`, `ratio`, or direct same-col mirror)
     takes precedence over `section_default_flow` / `section_default_ending`.
   - `Reconciliation` / `口径调节` rows are classified as `row_type == "reconciliation"` and skipped by C10.
   - Real transitional-year annual sum mismatches (`Adj. EBITA` + linked CF `Adj. EBITA`) stay actionable.
3. C08 precision:
   - Exempts `%` formatted / `ratio` row / ratio-label `driver_input` `0.0%` forecast assumptions.
   - Exempts rows whose baseline forecast columns already use constant `0` (mapped across row insertions).
   - Still flags new bare `0` on amount rows whose baseline forecast was non-zero/formula/blank.
4. Offline acceptance against `.agy/evidence/` BABA workbooks:
   - C10 actionable == `{"R187", "R226"}` (zero false positives on `Net cash` / `Reconciliation`).
   - C08 actionable == the 8 newly written bare `0` amount cells in rows 229-230 (BW-BZ230, T/U229, T/U230).
5. Skill docs (`SKILL.md`, `forecast-rules.md`, `rollforward.md`) coverage check.
"""

from __future__ import annotations

import importlib.util
import sys
import warnings
import zipfile
from pathlib import Path
from typing import Any

import openpyxl
import pytest
from lxml import etree
from openpyxl.styles import Font, PatternFill

REPO_ROOT = Path(__file__).resolve().parents[3]
SKILL_DIR = REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-model"
SCRIPTS_DIR = SKILL_DIR / "scripts"
REFS_DIR = SKILL_DIR / "references"
EVIDENCE_BASE = REPO_ROOT / ".agy" / "evidence" / "original_ecom_20261008.xlsx"
EVIDENCE_CAND = REPO_ROOT / ".agy" / "evidence" / "ecom_20261008_v02.xlsx"


def _load_mod(name: str, path: Path) -> Any:
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


mfp = _load_mod("model_fingerprint_c10_c08", SCRIPTS_DIR / "model_fingerprint.py")
medit = _load_mod("model_edit_c10_c08", SCRIPTS_DIR / "model_edit.py")
mchk = _load_mod("model_check_c10_c08", SCRIPTS_DIR / "model_check.py")
mstyle = _load_mod("model_style_c10_c08", SCRIPTS_DIR / "model_style.py")


def _style_driver(cell: Any, num_fmt: str = "0.0%") -> None:
    cell.font = Font(color=mstyle.ASSUMP_FONT)
    cell.fill = PatternFill(fill_type="solid", start_color=mstyle.ASSUMP_FILL, end_color=mstyle.ASSUMP_FILL)
    cell.number_format = num_fmt


def _inject_cached_values(xlsx_path: Path, cached_by_coord: dict[str, str]) -> None:
    """Write explicit OOXML <v> cached values for formula cells on sheet1."""
    sml = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    with zipfile.ZipFile(xlsx_path, "r") as zin:
        infos = zin.infolist()
        payload = {i.filename: zin.read(i.filename) for i in infos}
    root = etree.fromstring(payload["xl/worksheets/sheet1.xml"])
    want = {k.upper(): str(v) for k, v in cached_by_coord.items()}
    for c_el in root.iter(f"{{{sml}}}c"):
        ref = (c_el.get("r") or "").upper()
        if ref in want:
            v_el = c_el.find(f"{{{sml}}}v")
            if v_el is None:
                v_el = etree.SubElement(c_el, f"{{{sml}}}v")
            v_el.text = want[ref]
    payload["xl/worksheets/sheet1.xml"] = etree.tostring(
        root, xml_declaration=True, encoding="UTF-8", standalone=True
    )
    with zipfile.ZipFile(xlsx_path, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for info in infos:
            zout.writestr(info.filename, payload[info.filename])


# ---------------------------------------------------------------------------
# 1. Step 1 carry-over fixes
# ---------------------------------------------------------------------------


def test_is_ratio_formula_ignores_slash_inside_string_literals() -> None:
    assert mfp.is_ratio_formula('=IF(F4="N/A",F5,F6)') is False
    assert mfp.is_ratio_formula('=IF(F4="A1/B1",F5,0)') is False
    assert mfp.is_ratio_formula('=IF(F4="N/A",F5+F6,F7)') is False
    assert mfp.is_ratio_formula('=IF(F4="N/A",F5/F6,0)') is True
    assert mfp.is_ratio_formula("=F5/F6") is True
    assert mfp.is_ratio_formula("=F5/1000") is False
    assert mfp.is_ratio_formula("") is False
    assert mfp.is_ratio_formula(None) is False


def test_model_edit_same_cell_formula_then_number_uses_final_value_and_header(tmp_path: Path) -> None:
    """Same-plan edits writing formula then number to one cell must register in recast_actual_cells."""
    base = tmp_path / "base.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Model - ACME"
    ws["A1"] = "(RMB MM)"
    ws["E1"] = "2Q25"
    ws["F1"] = "3Q25"
    ws["G1"] = "4Q25E"

    ws["B2"] = "Segment Reporting"
    ws["C4"] = "Core commerce"
    ws["E4"] = 800.0
    ws["F4"] = "=F10"
    ws["G4"] = "=G10"

    ws["C5"] = "Global wholesale"
    ws["E5"] = 200.0
    ws["F5"] = "=F11"
    ws["G5"] = "=G11"

    ws["C10"] = "Old core"
    ws["C11"] = "Old wholesale"
    for col in ("E", "F", "G"):
        ws[f"{col}10"] = 810.0
        ws[f"{col}11"] = 205.0
        for r in (4, 5, 10, 11):
            ws[f"{col}{r}"].number_format = "#,##0"

    wb.create_sheet("README & Changelog")
    wb.save(base)
    wb.close()
    _inject_cached_values(base, {"F4": "810", "G4": "810", "F5": "205", "G5": "205"})

    fp = mfp.build_fingerprint(base, ticker="ACME")
    out = tmp_path / "model" / "ACME-model-v01.xlsx"
    cm_out = tmp_path / "coord_map.json"
    plan = {
        "rollover_actual_cols": {"Model - ACME": ["G"]},
        "cell_edits": [
            # Formula FIRST, then numeric actual -> final value is numeric -> recast_actual_cells!
            {"sheet": "Model - ACME", "cell": "F4", "value": "=F10+1"},
            {"sheet": "Model - ACME", "cell": "F4", "value": 850.0},
            # Number FIRST, then formula -> final value is formula -> touched_formula_cells, NOT recast!
            {"sheet": "Model - ACME", "cell": "F5", "value": 215.0},
            {"sheet": "Model - ACME", "cell": "F5", "value": "=F11+2"},
            # Rollover col G: formula then number BEFORE header G1 turns actual -> rollover_actual_cells!
            {"sheet": "Model - ACME", "cell": "G4", "value": "=G10+5"},
            {"sheet": "Model - ACME", "cell": "G4", "value": 900.0},
            {"sheet": "Model - ACME", "cell": "G1", "value": "4Q25"},
        ],
    }
    res = medit.apply_edit_plan(
        baseline_path=base,
        ticker="ACME",
        plan=plan,
        output_path=out,
        workspace_dir=tmp_path,
        fingerprint=fp,
        coord_map_out=cm_out,
        skip_recalc=True,
        mode="update",
    )
    cm = res["coord_map"]

    assert "F4" in (cm["recast_actual_cells"].get("Model - ACME") or [])
    assert "F4" not in (cm["touched_formula_cells"].get("Model - ACME") or [])

    assert "F5" in (cm["touched_formula_cells"].get("Model - ACME") or [])
    assert "F5" not in (cm["recast_actual_cells"].get("Model - ACME") or [])

    assert "G4" in (cm["rollover_actual_cells"].get("Model - ACME") or [])
    assert "G4" not in (cm["touched_formula_cells"].get("Model - ACME") or [])


# ---------------------------------------------------------------------------
# 2. Fingerprint section / label / priority / reconciliation classification
# ---------------------------------------------------------------------------


def test_fingerprint_cash_position_section_ending_priority_and_reconciliation(tmp_path: Path) -> None:
    for header in (
        "Cash flow statement",
        "Net cash flow",
        "现金流量表",
        "净现金流量",
        "经营净现金流",
    ):
        assert mfp._classify_section(header) == "cash_flow", header

    for header in (
        "Cash position (RMB mm)",
        "Net cash",
        "Liquidity summary",
        "Working capital",
        "Debt schedule",
        "现金头寸",
        "净现金",
    ):
        assert mfp._classify_section(header) == "balance_sheet", header

    path = tmp_path / "fp_stock_recon.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Model - TEST"
    ws["A1"] = "(RMB MM)"
    for col, hdr in (("E", "2026E"), ("G", "1Q26"), ("H", "2Q26"), ("I", "3Q26"), ("J", "4Q26E")):
        ws[f"{col}1"] = hdr

    # Section 1: Group P&L (income_statement -> section_default_flow=True)
    ws["A2"] = "Group P&L"
    ws["B3"] = "Adj. EBITA"
    ws["E3"] = "=SUM(G3:J3)"
    for col, val in (("G", 100.0), ("H", 110.0), ("I", 120.0), ("J", 130.0)):
        ws[f"{col}3"] = val

    # Unlabeled-stock row directly under Group P&L with annual =J4 -> formula_hint_type beats section_default_flow!
    ws["B4"] = "Treasury buffer"
    ws["E4"] = "=J4"
    for col, val in (("G", 50.0), ("H", 55.0), ("I", 60.0), ("J", 65.0)):
        ws[f"{col}4"] = val

    # Reconciliation rows
    ws["B5"] = "Reconciliation"
    ws["E5"] = "=SUM(G5:J5)"
    ws["B6"] = "新旧口径调节"
    ws["E6"] = "=SUM(G6:J6)"
    for r in (5, 6):
        for col in ("G", "H", "I", "J"):
            ws[f"{col}{r}"] = 10.0

    # Section 2: Cash position (balance_sheet)
    ws["A8"] = "Cash position (RMB mm)"
    ws["B9"] = "Cash and cash equivalents"
    ws["B10"] = "Net cash"
    ws["E10"] = "=J10"
    ws["B11"] = "NWC"
    for r, v in ((9, 200.0), (10, 155.0), (11, -80.0)):
        for col in ("G", "H", "I", "J"):
            ws[f"{col}{r}"] = v

    # Blank row 12, then unheaded Cash Flow block under Cash position (mirroring Model - BABA)
    ws["B13"] = "Adj. EBITA"
    ws["E13"] = "=E3"
    for col in ("G", "H", "I", "J"):
        ws[f"{col}13"] = f"={col}3"

    ws["B14"] = "Change in NWC"
    ws["E14"] = "=SUM(G14:J14)"
    for col in ("G", "H", "I", "J"):
        ws[f"{col}14"] = -5.0

    wb.save(path)
    wb.close()

    fp = mfp.build_fingerprint(path, ticker="TEST")
    lim = fp["sheets"]["Model - TEST"]["line_item_map"]

    assert lim["3"]["row_type"] == "flow"
    assert lim["4"]["section"] == "income_statement"
    assert lim["4"]["formula_hint_type"] == "ending_balance"
    assert lim["4"]["row_type"] == "ending_balance"
    assert lim["5"]["row_type"] == "reconciliation"
    assert lim["6"]["row_type"] == "reconciliation"
    assert lim["9"]["section"] == "balance_sheet"
    assert lim["9"]["row_type"] == "ending_balance"
    assert lim["10"]["section"] == "balance_sheet"
    assert lim["10"]["row_type"] == "ending_balance"
    assert lim["11"]["row_type"] == "ending_balance"
    # Unheaded CF rows under Cash position stay flow (no false missing_evidence / ending_balance)
    assert lim["13"]["row_type"] == "flow"
    assert lim["14"]["row_type"] == "flow"


def test_fingerprint_cash_flow_activity_labels_stay_flow_while_ending_conflicts(tmp_path: Path) -> None:
    """Review item 1: cash-flow activity lines stay flow; explicit ending/period-end labels stay ending_balance
    and still conflict with annual =SUM(quarters)."""
    path = tmp_path / "cf_activity_labels.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Model - CF"
    ws["A1"] = "(RMB MM)"
    for col, hdr in (("E", "2026E"), ("G", "1Q26"), ("H", "2Q26"), ("I", "3Q26"), ("J", "4Q26E")):
        ws[f"{col}1"] = hdr

    ws["A2"] = "Cash flow statement"
    cf_labels = [
        "Net cash provided by operating activities",
        "Net cash used in investing activities",
        "Net increase in cash and cash equivalents",
        "Proceeds from borrowings",
        "Purchases of short-term investments",
        "(Increase)/decrease in working capital",
        "经营净现金流",
        "购买短期投资",
    ]
    for idx, label in enumerate(cf_labels, start=3):
        ws[f"B{idx}"] = label
        ws[f"E{idx}"] = f"=SUM(G{idx}:J{idx})"
        for col in ("G", "H", "I", "J"):
            ws[f"{col}{idx}"] = 100.0

    # Explicit ending / period-end labels with =Q4 -> ending_balance
    end_ok_labels = [
        "Cash position",
        "Net cash",
        "Cash and cash equivalents, end of period",
        "期末现金",
        "净现金（期末）",
    ]
    base_r = 3 + len(cf_labels)
    for offset, label in enumerate(end_ok_labels):
        r = base_r + offset
        ws[f"B{r}"] = label
        ws[f"E{r}"] = f"=J{r}"
        for col in ("G", "H", "I", "J"):
            ws[f"{col}{r}"] = 200.0

    # Explicit ending / 期末 labels with =SUM(G:J) -> still report missing_evidence conflict!
    conflict_r1 = base_r + len(end_ok_labels)
    conflict_r2 = conflict_r1 + 1
    ws[f"B{conflict_r1}"] = "Cash and cash equivalents, end of period"
    ws[f"E{conflict_r1}"] = f"=SUM(G{conflict_r1}:J{conflict_r1})"
    ws[f"B{conflict_r2}"] = "期末现金"
    ws[f"E{conflict_r2}"] = f"=SUM(G{conflict_r2}:J{conflict_r2})"
    for r in (conflict_r1, conflict_r2):
        for col in ("G", "H", "I", "J"):
            ws[f"{col}{r}"] = 200.0

    wb.save(path)
    wb.close()

    fp = mfp.build_fingerprint(path, ticker="CF")
    lim = fp["sheets"]["Model - CF"]["line_item_map"]

    for idx, label in enumerate(cf_labels, start=3):
        assert lim[str(idx)]["row_type"] == "flow", (label, lim[str(idx)])
    for offset, label in enumerate(end_ok_labels):
        r = base_r + offset
        assert lim[str(r)]["row_type"] == "ending_balance", (label, lim[str(r)])
    assert lim[str(conflict_r1)]["row_type"] == "missing_evidence"
    assert lim[str(conflict_r2)]["row_type"] == "missing_evidence"


def test_c10_preserves_baseline_flow_basis_when_candidate_changes_sum_to_q4(tmp_path: Path) -> None:
    """Review item 2: changing a baseline flow row's annual formula from =SUM(H3:K3) to =K3 must still trigger C10."""
    base = _build_c10_c08_workbook(tmp_path / "base_flow.xlsx", corrupt_transition_ebita=False)
    cand = _build_c10_c08_workbook(tmp_path / "cand_q4_bug.xlsx", corrupt_transition_ebita=False)

    wb = openpyxl.load_workbook(cand, data_only=False)
    ws = wb["Model - ACME"]
    ws["E3"] = "=K3"  # BUG: replaced =SUM(H3:K3) with =K3 (Q4 only)!
    wb.save(cand)
    wb.close()
    _inject_cached_values(
        cand,
        {
            "E3": "38210",
            "F3": str(38210.0 * 1.1),
            "E6": "20000",
            "E9": "155",
            "E11": "38210",
            "H11": "5102",
            "I11": "27329",
            "J11": "32636",
            "K11": "38210",
            "E12": "30",
            "F12": "30",
            "E13": "-5",
        },
    )

    res = mchk.run_checks(
        candidate_path=cand,
        baseline_path=base,
        ticker="ACME",
        coord_map={"touched_cells": {"Model - ACME": ["E3", "E11"]}},
        mode="update",
    )
    c10_act = [f for f in res["findings"] if f["check_id"] == "C10" and f["severity_class"] == "actionable"]
    assert {"E3", "E11"} <= {f["cell"] for f in c10_act}, c10_act


@pytest.mark.parametrize(
    "label",
    [
        "Net cash provided by operating activities",
        "Cash flows generated from operating activities",
        "Net cash from operating activities",
        "Net cash generated by investing activities",
    ],
)
def test_c10_cash_flow_activity_label_overrides_q4_formula_without_baseline_row(tmp_path: Path, label: str) -> None:
    """R3 item 1: cash-flow activity label stays flow even when candidate writes annual =J3 and row is absent in baseline."""
    base = tmp_path / "base_cf_new_row.xlsx"
    cand = tmp_path / "cand_cf_new_row.xlsx"

    for p, include_new_row in ((base, False), (cand, True)):
        wb = openpyxl.Workbook()
        ws = wb.active
        assert ws is not None
        ws.title = "Model - CF"
        ws["A1"] = "(RMB MM)"
        for col, hdr in (("E", "2026E"), ("G", "1Q26"), ("H", "2Q26"), ("I", "3Q26"), ("J", "4Q26E")):
            ws[f"{col}1"] = hdr
        ws["A2"] = "Cash flow statement"
        if include_new_row:
            ws["B3"] = label
            ws["E3"] = "=J3"
            for col in ("G", "H", "I", "J"):
                ws[f"{col}3"] = 100.0
                ws[f"{col}3"].number_format = "#,##0"
            ws["E3"].number_format = "#,##0"
            ws["B4"] = "Cash and cash equivalents, beginning of period"
            ws["E4"] = "=G4"
            ws["B5"] = "Cash and cash equivalents, end of period"
            ws["E5"] = "=J5"
            for r in (4, 5):
                for col in ("G", "H", "I", "J"):
                    ws[f"{col}{r}"] = 200.0
                    ws[f"{col}{r}"].number_format = "#,##0"
                ws[f"E{r}"].number_format = "#,##0"
        wb.create_sheet("README & Changelog")
        wb.save(p)
        wb.close()

    _inject_cached_values(cand, {"E3": "100", "E4": "200", "E5": "200"})

    fp_cand = mfp.build_fingerprint(cand, ticker="CF")
    lim = fp_cand["sheets"]["Model - CF"]["line_item_map"]
    assert lim["3"]["row_type"] == "flow", lim["3"]
    assert lim["4"]["row_type"] == "not_applicable", lim["4"]
    assert lim["5"]["row_type"] == "ending_balance", lim["5"]

    res = mchk.run_checks(
        candidate_path=cand,
        baseline_path=base,
        ticker="CF",
        coord_map={"touched_cells": {"Model - CF": ["E3", "G3", "H3", "I3", "J3", "E4", "E5"]}},
        mode="update",
    )
    c10_act = [f for f in res["findings"] if f["check_id"] == "C10" and f["severity_class"] == "actionable"]
    assert {f["cell"] for f in c10_act} == {"E3"}, c10_act


def test_fingerprint_share_change_labels_stay_flow(tmp_path: Path) -> None:
    """R3 item 3: share-change rows (Net Change in Shares / Change in shares outstanding) stay flow, not ending_balance."""
    base = tmp_path / "base_share_change.xlsx"
    cand = tmp_path / "cand_share_change.xlsx"
    for p, include_rows in ((base, False), (cand, True)):
        wb = openpyxl.Workbook()
        ws = wb.active
        assert ws is not None
        ws.title = "Model - SHR"
        ws["A1"] = "(MM)"
        for col, hdr in (("E", "2026E"), ("G", "1Q26"), ("H", "2Q26"), ("I", "3Q26"), ("J", "4Q26E")):
            ws[f"{col}1"] = hdr

        ws["A2"] = "Balance Sheet"
        if include_rows:
            ws["B3"] = "Basic shares"
            ws["E3"] = "=J3"
            ws["B4"] = "Ending shares"
            ws["E4"] = "=J4"
            ws["B5"] = "Net Change in Shares"
            ws["E5"] = "=SUM(G5:J5)"
            ws["B6"] = "Change in shares outstanding"
            ws["E6"] = "=J6"  # even with a wrong =J6 formula, share-change stays flow
            ws["B7"] = "股数变动"
            ws["E7"] = "=SUM(G7:J7)"
            for r in (3, 4, 5, 6, 7):
                for col in ("G", "H", "I", "J"):
                    ws[f"{col}{r}"] = 10.0
                    ws[f"{col}{r}"].number_format = "#,##0"
                ws[f"E{r}"].number_format = "#,##0"
        wb.create_sheet("README & Changelog")
        wb.save(p)
        wb.close()
    _inject_cached_values(cand, {"E3": "10", "E4": "10", "E5": "40", "E6": "10", "E7": "40"})

    fp = mfp.build_fingerprint(cand, ticker="SHR")
    lim = fp["sheets"]["Model - SHR"]["line_item_map"]
    assert lim["3"]["row_type"] == "ending_balance", lim["3"]
    assert lim["4"]["row_type"] == "ending_balance", lim["4"]
    assert lim["5"]["row_type"] == "flow", lim["5"]
    assert lim["6"]["row_type"] == "flow", lim["6"]
    assert lim["7"]["row_type"] == "flow", lim["7"]

    res = mchk.run_checks(
        candidate_path=cand,
        baseline_path=base,
        ticker="SHR",
        coord_map={"touched_cells": {"Model - SHR": ["E3", "E4", "E5", "E6", "E7"]}},
        mode="update",
    )
    c10_act = [f for f in res["findings"] if f["check_id"] == "C10" and f["severity_class"] == "actionable"]
    assert {f["cell"] for f in c10_act} == {"E6"}, c10_act


def test_c10_checks_segment_reconciliation_adjustment_line(tmp_path: Path) -> None:
    """R3 item 2: Segment Reconciliation – Stock-based compensation is a flow adjustment checked by C10."""
    assert mfp._is_reconciliation_row_label("Reconciliation") is True
    assert mfp._is_reconciliation_row_label("Segment Reconciliation") is True
    assert mfp._is_reconciliation_row_label("Old vs. new basis reconciliation") is True
    assert mfp._is_reconciliation_row_label("新旧口径调节") is True
    assert mfp._is_reconciliation_row_label("Segment Reconciliation – Stock-based compensation") is False
    assert mfp._is_reconciliation_row_label("新旧口径调节 - 股权激励") is False

    base = _build_c10_c08_workbook(tmp_path / "base_recon_adj.xlsx", corrupt_transition_ebita=False)
    cand = _build_c10_c08_workbook(tmp_path / "cand_recon_adj.xlsx", corrupt_transition_ebita=False)

    for p, ann_f, ann_cached in (
        (base, "=SUM(H16:K16)", "400"),
        (cand, "=999", "999"),
    ):
        wb = openpyxl.load_workbook(p, data_only=False)
        ws = wb["Model - ACME"]
        ws["A15"] = "Non-GAAP"
        ws["B16"] = "Segment Reconciliation – Stock-based compensation"
        ws["E16"] = ann_f
        for col in ("H", "I", "J", "K"):
            ws[f"{col}16"] = 100.0
            ws[f"{col}16"].number_format = "#,##0"
        ws["E16"].number_format = "#,##0"
        wb.save(p)
        wb.close()
        _inject_cached_values(p, {"E16": ann_cached, "E3": "103277", "E6": "20000", "E9": "155", "E11": "103277", "H11": "5102", "I11": "27329", "J11": "32636", "K11": "38210", "E12": "30", "F12": "30", "E13": "-5"})

    fp_cand = mfp.build_fingerprint(cand, ticker="ACME")
    assert fp_cand["sheets"]["Model - ACME"]["line_item_map"]["6"]["row_type"] == "reconciliation"
    assert fp_cand["sheets"]["Model - ACME"]["line_item_map"]["16"]["row_type"] == "flow"

    res = mchk.run_checks(
        candidate_path=cand,
        baseline_path=base,
        ticker="ACME",
        coord_map={"touched_cells": {"Model - ACME": ["E6", "E16"]}},
        mode="update",
    )
    c10_act = [f for f in res["findings"] if f["check_id"] == "C10" and f["severity_class"] == "actionable"]
    assert {f["cell"] for f in c10_act} == {"E16"}, c10_act


# ---------------------------------------------------------------------------
# 3. C10 & C08 precision unit tests
# ---------------------------------------------------------------------------


def _build_c10_c08_workbook(path: Path, *, corrupt_transition_ebita: bool = False) -> Path:
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Model - ACME"
    ws["A1"] = "(RMB MM)"
    ws["E1"] = "2026E"
    ws["F1"] = "2027E"
    ws["H1"] = "1Q26"
    ws["I1"] = "2Q26"
    ws["J1"] = "3Q26"
    ws["K1"] = "4Q26E"
    ws["M1"] = "Notes"

    # Section 1: Group P&L
    ws["A2"] = "Group P&L"
    # Row 3: Adj. EBITA (transitional year)
    ws["B3"] = "Adj. EBITA"
    ws["E3"] = "=134030" if corrupt_transition_ebita else "=SUM(H3:K3)"
    ws["F3"] = "=E3*1.1"
    for col, v in (("H", 5102.0), ("I", 27329.0), ("J", 32636.0), ("K", 38210.0)):
        ws[f"{col}3"] = v

    # Row 4: YoY Change (ratio row, %)
    ws["C4"] = "YoY Change"
    ws["F4"] = 0.05
    _style_driver(ws["F4"], num_fmt="0.0%")
    ws["K4"] = 0.08
    _style_driver(ws["K4"], num_fmt="0.0%")

    # Row 5: Margin assumption (General format, driver_input, ratio keyword in label)
    ws["C5"] = "Target margin"
    ws["F5"] = 0.15
    _style_driver(ws["F5"], num_fmt="General")

    # Row 6: Reconciliation row (skipped by C10 even when annual != 4Q sum)
    ws["C6"] = "Reconciliation"
    ws["E6"] = "=20000"
    for col, v in (("H", 1000.0), ("I", 2000.0), ("J", 3000.0), ("K", 50000.0)):
        ws[f"{col}6"] = v

    # Section 2: Cash position (balance_sheet)
    ws["A8"] = "Cash position (RMB mm)"
    ws["B9"] = "Net cash"
    ws["E9"] = "=K9"
    for col, v in (("H", 220.0), ("I", 205.0), ("J", 198.0), ("K", 155.0)):
        ws[f"{col}9"] = v

    # Unheaded CF block below Cash position
    ws["B11"] = "Adj. EBITA"
    ws["E11"] = "=E3"
    for col in ("H", "I", "J", "K"):
        ws[f"{col}11"] = f"={col}3"

    # Row 12: Change in NWC (baseline forecast is non-zero formula/value, NO baseline 0 convention)
    ws["B12"] = "Change in NWC"
    ws["E12"] = "=SUM(H12:K12)"
    ws["F12"] = "=E12"
    for col, v in (("H", 100.0), ("I", -200.0), ("J", 50.0), ("K", 80.0)):
        ws[f"{col}12"] = v

    # Row 13: Other items (baseline forecast ALREADY uses constant 0 convention!)
    ws["B13"] = "Other items"
    ws["E13"] = "=SUM(H13:K13)"
    ws["F13"] = 0.0
    _style_driver(ws["F13"], num_fmt="#,##0")
    for col, v in (("H", -10.0), ("I", 5.0), ("J", 0.0), ("K", 0.0)):
        ws[f"{col}13"] = v

    # Row 14: One-off cash item (baseline non-zero, candidate writes 0 WITH note -> exempt!)
    ws["B14"] = "One-off cash item"
    ws["F14"] = 25.0
    _style_driver(ws["F14"], num_fmt="#,##0")

    for r in (3, 6, 9, 11, 12, 13, 14):
        for col in ("E", "F", "H", "I", "J", "K"):
            if ws[f"{col}{r}"].number_format == "General":
                ws[f"{col}{r}"].number_format = "#,##0"

    wb.create_sheet("README & Changelog")
    wb.save(path)
    wb.close()

    ebita_ann = "134030" if corrupt_transition_ebita else "103277"
    _inject_cached_values(
        path,
        {
            "E3": ebita_ann,
            "F3": str(float(ebita_ann) * 1.1),
            "E6": "20000",
            "E9": "155",
            "E11": ebita_ann,
            "H11": "5102",
            "I11": "27329",
            "J11": "32636",
            "K11": "38210",
            "E12": "30",
            "F12": "30",
            "E13": "-5",
        },
    )
    return path


def test_c10_and_c08_precision_synthetic(tmp_path: Path) -> None:
    base = _build_c10_c08_workbook(tmp_path / "base.xlsx", corrupt_transition_ebita=False)
    cand = _build_c10_c08_workbook(tmp_path / "cand.xlsx", corrupt_transition_ebita=True)

    # Apply C08 edits on candidate:
    # - F4 (0.0% YoY Change) -> exempt
    # - F5 (0 on General-formatted driver_input with "margin" label) -> exempt
    # - F12 (Change in NWC, baseline was non-zero formula =E12, no note) -> ACTIONABLE
    # - F13 (Other items, baseline already had forecast 0 input) -> exempt
    # - F14 (One-off cash item, new 0 WITH note in M14) -> exempt
    wb = openpyxl.load_workbook(cand, data_only=False)
    ws = wb["Model - ACME"]
    ws["F4"] = 0.0
    _style_driver(ws["F4"], num_fmt="0.0%")
    ws["F5"] = 0.0
    _style_driver(ws["F5"], num_fmt="General")
    ws["F12"] = 0.0
    _style_driver(ws["F12"], num_fmt="#,##0")
    ws["F13"] = 0.0
    _style_driver(ws["F13"], num_fmt="#,##0")
    ws["F14"] = 0.0
    _style_driver(ws["F14"], num_fmt="#,##0")
    ws["M14"] = "<Assume zero in outer year"
    wb.save(cand)
    wb.close()
    _inject_cached_values(
        cand,
        {
            "E3": "134030",
            "F3": str(134030.0 * 1.1),
            "E6": "20000",
            "E9": "155",
            "E11": "134030",
            "H11": "5102",
            "I11": "27329",
            "J11": "32636",
            "K11": "38210",
            "E12": "30",
            "E13": "-5",
        },
    )

    cm = {
        "touched_cells": {
            "Model - ACME": ["E3", "E6", "E9", "E11", "F4", "F5", "F12", "F13", "F14", "M14"],
        },
    }
    res = mchk.run_checks(
        candidate_path=cand,
        baseline_path=base,
        ticker="ACME",
        coord_map=cm,
        mode="update",
    )
    c10_act = [f for f in res["findings"] if f["check_id"] == "C10" and f["severity_class"] == "actionable"]
    c10_me = [f for f in res["findings"] if f["check_id"] == "C10" and f["severity_class"] == "missing_evidence"]
    c08_act = [f for f in res["findings"] if f["check_id"] == "C08" and f["severity_class"] == "actionable"]

    # C10: Net cash (E9) and Reconciliation (E6) clean; transitional Adj. EBITA (E3) + linked CF (E11) caught!
    assert {f["cell"] for f in c10_act} == {"E3", "E11"}, c10_act
    assert c10_me == [], c10_me

    # C08: Only F12 (Change in NWC) flagged; F4 (0.0%), F5 (ratio driver), F13 (baseline 0), F14 (noted) exempt!
    assert {f["cell"] for f in c08_act} == {"F12"}, c08_act


def test_c08_baseline_zero_is_cell_exact_and_requires_distinct_baseline(tmp_path: Path) -> None:
    """Review item 5: C08 baseline-zero exemption only applies to the SAME (row, col) cell when a distinct
    baseline exists — never to other columns on the same row and never when coord_map-only has no baseline."""
    base = _build_c10_c08_workbook(tmp_path / "base_shift.xlsx", corrupt_transition_ebita=False)
    cand = tmp_path / "cand_shift.xlsx"

    wb = openpyxl.load_workbook(base, data_only=False)
    ws = wb["Model - ACME"]
    ws.insert_rows(12, 1)  # shifts old row 12 (Change in NWC) -> 13, old row 13 (Other items) -> 14
    ws["B12"] = "Inserted row"
    ws["G1"] = "2028E"
    ws["F13"] = 0.0  # Change in NWC (shifted from 12 -> 13): NOT baseline-zero -> actionable
    _style_driver(ws["F13"], num_fmt="#,##0")
    ws["F14"] = 0.0  # Other items (shifted from F13 -> F14): SAME cell WAS baseline-zero -> exempt
    _style_driver(ws["F14"], num_fmt="#,##0")
    ws["G14"] = 0.0  # Other items new col G14 (was blank in baseline): DIFFERENT col -> ACTIONABLE!
    _style_driver(ws["G14"], num_fmt="#,##0")
    wb.save(cand)
    wb.close()

    cm = {
        "ops": [{"op": "insert_rows", "sheet": "Model - ACME", "at": 12, "count": 1}],
        "touched_cells": {"Model - ACME": ["F13", "F14", "G14"]},
    }
    res = mchk.run_checks(
        candidate_path=cand,
        baseline_path=base,
        ticker="ACME",
        coord_map=cm,
        mode="update",
    )
    c08_act = [f for f in res["findings"] if f["check_id"] == "C08" and f["severity_class"] == "actionable"]
    assert {f["cell"] for f in c08_act} == {"F13", "G14"}, c08_act

    # Without a distinct baseline (coord_map only), candidate must NOT exempt its own bare 0 (F14)!
    res_no_base = mchk.run_checks(
        candidate_path=cand,
        baseline_path=None,
        fingerprint=None,
        ticker="ACME",
        coord_map={"touched_cells": {"Model - ACME": ["F13", "F14", "G14"]}},
        mode="update",
    )
    c08_no_base = [
        f for f in res_no_base["findings"]
        if f["check_id"] == "C08" and f["severity_class"] == "actionable"
    ]
    assert {f["cell"] for f in c08_no_base} == {"F13", "F14", "G14"}, c08_no_base


def test_c08_ratio_exemption_blocks_amount_zero_on_tricky_labels(tmp_path: Path) -> None:
    """Review item 6 & R3 item 4: amount-formatted 0 on tricky labels and General-formatted
    'Interest on 5% senior notes' must still require a note in C08."""
    base = _build_c10_c08_workbook(tmp_path / "base_c08_tricky.xlsx", corrupt_transition_ebita=False)
    cand = _build_c10_c08_workbook(tmp_path / "cand_c08_tricky.xlsx", corrupt_transition_ebita=False)

    tricky_rows = [
        (16, "汇率损益", "#,##0"),
        (17, "Corporate overhead", "#,##0"),
        (18, "Interest rate swap", "#,##0"),
        (19, "Growth investments", "#,##0"),
        (20, "Corporate overhead", "General"),
        (21, "Interest on 5% senior notes", "General"),
    ]
    for p, val in ((base, 50.0), (cand, 0.0)):
        wb = openpyxl.load_workbook(p, data_only=False)
        ws = wb["Model - ACME"]
        for r, lbl, nf in tricky_rows:
            ws[f"B{r}"] = lbl
            ws[f"F{r}"] = val
            _style_driver(ws[f"F{r}"], num_fmt=nf)
        # Positive control: % formatted 0.0% on growth row -> exempt
        ws["B22"] = "Revenue growth"
        ws["F22"] = 0.0 if val == 0.0 else 0.1
        _style_driver(ws["F22"], num_fmt="0.0%")
        wb.save(p)
        wb.close()

    res = mchk.run_checks(
        candidate_path=cand,
        baseline_path=base,
        ticker="ACME",
        coord_map={"touched_cells": {"Model - ACME": ["F16", "F17", "F18", "F19", "F20", "F21", "F22"]}},
        mode="update",
    )
    c08_act = [f for f in res["findings"] if f["check_id"] == "C08" and f["severity_class"] == "actionable"]
    assert {f["cell"] for f in c08_act} == {"F16", "F17", "F18", "F19", "F20", "F21"}, c08_act


# ---------------------------------------------------------------------------
# 4. Offline acceptance on .agy/evidence/ BABA workbooks
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not (EVIDENCE_BASE.is_file() and EVIDENCE_CAND.is_file()),
    reason="Offline BABA evidence workbooks not present under .agy/evidence/",
)
def test_offline_baba_evidence_c10_and_c08_precision() -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        base_fp = mfp.build_fingerprint(EVIDENCE_BASE, ticker="BABA")
        cm = {
            "ops": [{"op": "insert_columns", "sheet": "Model - BABA", "at": "T", "count": 2}],
            "rollover_actual_cols": {"Model - BABA": ["BT", "BU"]},
            "added_period_cols": {"Model - BABA": ["T", "U", "BX", "BY", "BZ"]},
            "recast_actual_cells": {
                "Model - BABA": ["BQ6", "BQ15", "BQ18", "BQ24", "BQ156", "BQ162", "BQ164"],
            },
        }
        res = mchk.run_checks(
            candidate_path=EVIDENCE_CAND,
            baseline_path=EVIDENCE_BASE,
            ticker="BABA",
            fingerprint=base_fp,
            coord_map=cm,
            mode="update",
        )
        c10_act = [f for f in res["findings"] if f["check_id"] == "C10" and f["severity_class"] == "actionable"]
        c10_me = [f for f in res["findings"] if f["check_id"] == "C10" and f["severity_class"] == "missing_evidence"]
        c08_act = [f for f in res["findings"] if f["check_id"] == "C08" and f["severity_class"] == "actionable"]

        assert {f["cell"] for f in c10_act} == {"R187", "R226"}, c10_act
        assert c10_me == [], c10_me
        # U10, U16, U163, BV163 (0.0%) and BV230 (same cell was 0 in baseline) are exempt;
        # newly written / previously blank 0s on Row 229 & Row 230 stay actionable.
        assert {f["cell"] for f in c08_act} == {
            "BW230", "BX230", "BY230", "BZ230", "T229", "T230", "U229", "U230",
        }, c08_act


# ---------------------------------------------------------------------------
# 5. Skill docs coverage
# ---------------------------------------------------------------------------


def test_skill_docs_cover_transitional_year_reconciliation_and_outer_zero_note() -> None:
    skill_text = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    fc_text = (REFS_DIR / "forecast-rules.md").read_text(encoding="utf-8")
    roll_text = (REFS_DIR / "rollforward.md").read_text(encoding="utf-8")

    for text in (skill_text, fc_text, roll_text):
        assert "过渡财年" in text
        assert "=SUM(AW15:AZ15)" in text
        assert "引用同一行的四个实际季度合并格" in text
        assert "=SUM(Q1:Q4)" not in text
    assert "显式预测为 `0`" in fc_text and "最右备注列" in fc_text
    assert "Reconciliation" in roll_text and "留空" in roll_text
