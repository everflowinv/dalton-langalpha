"""Unit & offline acceptance tests for Modeling v2 Step 1 (C03 rollover / recast / driver-input fixes).

Covers:
1. Fingerprint: `has_hist_actual_inputs` / `hist_actual_input_kinds` / `has_ratio_formula` tracked
   without early-returning in shared `is_subtotal_or_ratio_row` (preserving C04/C08 protection).
2. Rollover & recast actual columns:
   - Disclosed totals/OCF with non-sum/reversed-plug formulas and post-edit actual headers exempt;
   - Same-column SUM/+ subtotal with populated details STILL blocked even if row has historical inputs;
   - Clearing partial or all proxy deps when a peer same-column sum structure is usable STILL blocked;
   - Historical actual column only exempt when registered in `recast_actual_cells` AND post-edit header is actual;
   - Rollover column still carrying `E` forecast header NOT registered and NOT exempt;
   - General-formatted ratio row (`营收占比`, division formula `=J4/J3`) blocked.
3. Forecast `driver_input`:
   - Same-row carry-forward (`=J11`, `=K11+0.01`) on ratio/assumption row exempt;
   - Amount growth formula (`=G5*(1+0.05)`) even with `driver_input` style STILL blocked;
   - Cross-row ratio (`=K7/K3`) switched to `driver_input` exempt only when referenced by a real
     same-column amount formula, NOT when only referenced by a check formula (`=IF(...,"OK","CHECK")`);
   - Valid YoY (`t-4`) driver exempt, while `YoY` row holding `QoQ` (`t-1`) driver blocked.
4. Offline acceptance against `.agy/evidence/` BABA workbooks + `BQ3` negative test.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
import shutil
import sys
from typing import Any
import warnings
import zipfile

from lxml import etree
import openpyxl
from openpyxl.styles import Font, PatternFill
from openpyxl.workbook.defined_name import DefinedName
import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DIR = REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-model" / "scripts"
REFS_DIR = REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-model" / "references"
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


mfp = _load_mod("model_fingerprint_c03", SCRIPTS_DIR / "model_fingerprint.py")
medit = _load_mod("model_edit_c03", SCRIPTS_DIR / "model_edit.py")
mchk = _load_mod("model_check_c03", SCRIPTS_DIR / "model_check.py")
mstyle = _load_mod("model_style_c03", SCRIPTS_DIR / "model_style.py")


def _style_driver(cell: Any, num_fmt: str = "0.0%") -> None:
    cell.font = Font(color=mstyle.ASSUMP_FONT)
    cell.fill = PatternFill(fill_type="solid", start_color=mstyle.ASSUMP_FILL, end_color=mstyle.ASSUMP_FILL)
    cell.number_format = num_fmt


def _build_segment_workbook(path: Path) -> Path:
    """Create a synthetic multi-quarter segment model matching BABA rollover / recast / forecast shapes.

    Columns:
      E: 2Q25 (hist actual — already disclosed on new segment basis)
      F: 3Q25 (hist actual — baseline still uses cross-block proxy formulas)
      G: 4Q25 (hist actual — not recast on new segment basis)
      H: 1Q26 (hist actual — not recast on new segment basis)
      I: 2Q26 (hist actual — disclosed on new segment basis)
      J: 3Q26E (forecast in baseline -> rolled over to 3Q26 actual in candidate)
      K: 4Q26E (forecast)
      L: 1Q27E (forecast)
    """
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Model - ACME"

    ws["A1"] = "(RMB MM)"
    headers = {
        "E": "2Q25",
        "F": "3Q25",
        "G": "4Q25",
        "H": "1Q26",
        "I": "2Q26",
        "J": "3Q26E",
        "K": "4Q26E",
        "L": "1Q27E",
    }
    for col, lbl in headers.items():
        ws[f"{col}1"] = lbl

    ws["A2"] = "Segment Reporting"

    # Row 3: Pure subtotal Revenue (always formula in every historical column -> has_hist_actual_inputs=False)
    ws["B3"] = "Revenue"
    ws["E3"] = "=E4+E5"
    ws["F3"] = "=F12+F13"  # proxy via old segment + reconciliation
    ws["G3"] = "=G12+G13"
    ws["H3"] = "=H12+H13"
    ws["I3"] = "=I4+I5"
    ws["J3"] = "=J12+J13"
    ws["K3"] = "=K4+K5"
    ws["L3"] = "=L4+L5"

    # Row 4: Core commerce (disclosed input in 2Q25/2Q26, proxy =F20 in 3Q25)
    ws["C4"] = "Core commerce"
    ws["E4"] = 800.0
    ws["F4"] = "=F20"
    ws["G4"] = "=G20"
    ws["H4"] = "=H20"
    ws["I4"] = 900.0
    ws["J4"] = "=J20"
    ws["K4"] = "=G4*(1+K6)"
    ws["L4"] = "=H4*(1+L6)"

    # Row 5: Global wholesale (disclosed input in 2Q25/2Q26, prior-col proxy in 3Q25, growth formula in forecast)
    ws["C5"] = "Global wholesale"
    ws["E5"] = 200.0
    ws["F5"] = "=E5"
    ws["G5"] = "=F5"
    ws["H5"] = "=G5"
    ws["I5"] = 220.0
    ws["J5"] = "=F5*(1+0.05)"
    ws["K5"] = "=G5*(1+0.05)"
    ws["L5"] = "=H5*(1+0.05)"

    # Row 6: YoY Change for Core commerce
    ws["D6"] = "YoY Change"
    for col in ("E", "F", "G", "H", "I", "J", "K", "L"):
        ws[f"{col}6"].number_format = "0.0%"
    ws["I6"] = "=I4/E4-1"
    ws["J6"] = "=J4/F4-1"
    ws["K6"] = "=K4/G4-1"
    ws["L6"] = "=L4/H4-1"

    # Row 7: Adj. EBITA (disclosed input in 2Q25/2Q26, =SUM(col8:col9) in 3Q25 and 3Q26E)
    ws["B7"] = "Adj. EBITA"
    ws["E7"] = 180.0
    ws["F7"] = "=SUM(F8:F9)"
    ws["G7"] = "=SUM(G8:G9)"
    ws["H7"] = "=SUM(H8:H9)"
    ws["I7"] = 210.0
    ws["J7"] = "=SUM(J8:J9)"
    ws["K7"] = "=SUM(K8:K9)"
    ws["L7"] = "=SUM(L8:L9)"

    # Rows 8-9: EBITA components / reconciliation
    ws["C8"] = "Legacy EBITA"
    ws["C9"] = "Reconciliation"
    for col in ("E", "F", "G", "H", "I", "J", "K", "L"):
        ws[f"{col}8"] = 170.0
        ws[f"{col}9"] = 10.0

    # Row 10: Adj. EBITA margin (cross-row ratio in baseline forecast K10/L10)
    ws["D10"] = "Adj. EBITA margin"
    for col in ("E", "F", "G", "H", "I", "J", "K", "L"):
        ws[f"{col}10"] = f"={col}7/{col}3"
        ws[f"{col}10"].number_format = "0.0%"

    # Row 11: Unallocated % (same-row continuation assumption in baseline forecast K11/L11)
    ws["D11"] = "As % of Cloud"
    for col in ("E", "F", "G", "H", "I", "J"):
        ws[f"{col}11"] = -0.30
        ws[f"{col}11"].number_format = "0.0%"
    ws["K11"] = "=J11"
    ws["K11"].number_format = "0.0%"
    ws["L11"] = "=K11+0.01"
    ws["L11"].number_format = "0.0%"

    # Rows 12-13: Old segment revenue total & reconciliation
    ws["C12"] = "Old segment total"
    ws["C13"] = "Reconciliation"
    for col in ("E", "F", "G", "H", "I", "J", "K", "L"):
        ws[f"{col}12"] = 990.0
        ws[f"{col}13"] = 10.0

    # Row 14: General-formatted Chinese share/ratio row (no '%' format, formula =col4/col3)
    ws["D14"] = "核心商业占比"
    ws["E14"] = 0.80  # historical input on General format, but row has division formulas!
    for col in ("F", "G", "H", "I", "J", "K", "L"):
        ws[f"{col}14"] = f"={col}4/{col}3"

    # Row 15: Operating cash flow (direct disclosed input in all historical quarters, SUM in forecast)
    ws["B15"] = "Operating cash flow"
    for col in ("E", "F", "G", "H", "I"):
        ws[f"{col}15"] = 250.0
    for col in ("J", "K", "L"):
        ws[f"{col}15"] = f"=SUM({col}16:{col}17)"
    ws["C16"] = "Cash profit"
    ws["C17"] = "Other items"
    for col in ("E", "F", "G", "H", "I", "J", "K", "L"):
        ws[f"{col}16"] = 240.0
        ws[f"{col}17"] = 10.0

    # Rows 20-22: Old segment detail breakdown rows
    ws["C20"] = "Old China retail"
    ws["C21"] = "Old wholesale A"
    ws["C22"] = "Old wholesale B"
    for col in ("E", "F", "G", "H", "I", "J", "K", "L"):
        ws[f"{col}20"] = 810.0
        ws[f"{col}21"] = 110.0
        ws[f"{col}22"] = 95.0

    # Row 25: Discontinued-breakdown row (NO historical actual inputs; old breakdown rows 26-27 cleared in J)
    ws["B25"] = "Total new-disclosed biz"
    ws["C26"] = "Discontinued child A"
    ws["C27"] = "Discontinued child B"
    for col in ("E", "F", "G", "H", "I", "J", "K", "L"):
        ws[f"{col}25"] = f"={col}26+{col}27"
        ws[f"{col}26"] = 60.0
        ws[f"{col}27"] = 40.0

    # Row 30: First-time reverse-dependency row (NO historical actual inputs; plug row 32 references J30 in cand)
    ws["B30"] = "Total first-time plug biz"
    ws["C31"] = "Core piece"
    ws["C32"] = "Plug adjustment"
    for col in ("E", "F", "G", "H", "I", "J", "K", "L"):
        ws[f"{col}30"] = f"={col}31+{col}32"
        ws[f"{col}31"] = 80.0
        ws[f"{col}32"] = 20.0

    # Row 35: Subtotal row that had a historical input in 2Q25 (E35), while J35='=J36+J37' has populated details
    ws["B35"] = "Subtotal with hist input"
    ws["C36"] = "Child X"
    ws["C37"] = "Child Y"
    ws["E35"] = 300.0
    for col in ("F", "G", "H", "I", "J", "K", "L"):
        ws[f"{col}35"] = f"={col}36+{col}37"
    for col in ("E", "F", "G", "H", "I", "J", "K", "L"):
        ws[f"{col}36"] = 180.0
        ws[f"{col}37"] = 120.0

    for r in (3, 4, 5, 7, 8, 9, 12, 13, 15, 16, 17, 20, 21, 22, 25, 26, 27, 30, 31, 32, 35, 36, 37):
        for col in ("E", "F", "G", "H", "I", "J", "K", "L"):
            ws[f"{col}{r}"].number_format = "#,##0"

    wb.create_sheet("README & Changelog")
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    wb.close()

    # Populate cached <v> values on formula cells so baseline is not treated as an uncached template.
    sml = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    with zipfile.ZipFile(path, "r") as zin:
        entries = {info.filename: zin.read(info.filename) for info in zin.infolist()}
        infos = zin.infolist()
    sheet_xml = entries["xl/worksheets/sheet1.xml"]
    root = etree.fromstring(sheet_xml)
    for c_el in root.iter(f"{{{sml}}}c"):
        if c_el.find(f"{{{sml}}}f") is not None:
            v_el = c_el.find(f"{{{sml}}}v")
            if v_el is None:
                v_el = etree.SubElement(c_el, f"{{{sml}}}v")
            v_el.text = "100"
    entries["xl/worksheets/sheet1.xml"] = etree.tostring(root, encoding="UTF-8", xml_declaration=True)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for info in infos:
            zout.writestr(info, entries[info.filename])
    return path


def _c03_actionable(res: dict[str, Any]) -> list[dict[str, Any]]:
    return [f for f in res["findings"] if f["check_id"] == "C03" and f["severity_class"] == "actionable"]


def test_fingerprint_tracks_hist_inputs_and_ratio_formulas_without_relaxing_shared_subtotal_flag(
    tmp_path: Path,
) -> None:
    base = _build_segment_workbook(tmp_path / "base.xlsx")
    fp = mfp.build_fingerprint(base, ticker="ACME")
    lim = fp["sheets"]["Model - ACME"]["line_item_map"]

    # Pure subtotal Revenue (always formula in hist)
    assert lim["3"]["has_hist_actual_inputs"] is False
    assert lim["3"]["hist_actual_input_kinds"] == []
    assert lim["3"]["is_subtotal_or_ratio"] is True

    # Disclosed totals/OCF keep is_subtotal_or_ratio=True for C04/C08, while exposing hist_actual_input_kinds
    for r in ("7", "15"):
        assert lim[r]["has_hist_actual_inputs"] is True
        assert lim[r]["hist_actual_input_kinds"] == ["quarter"]
        assert lim[r]["is_subtotal_or_ratio"] is True

    # General-formatted Chinese share row with division formula (=F4/F3) is flagged via formula evidence
    assert lim["14"]["has_ratio_formula"] is True
    assert lim["14"]["has_hist_actual_inputs"] is False
    assert lim["14"]["is_subtotal_or_ratio"] is True

    # Percent ratio rows remain locked even when historical quarters carry numeric inputs (Row 11)
    for r in ("6", "10", "11"):
        assert lim[r]["has_hist_actual_inputs"] is False
        assert lim[r]["is_subtotal_or_ratio"] is True


def test_rollover_and_recast_actual_constants_exempt_and_subtotal_guards_enforced(tmp_path: Path) -> None:
    ws_dir = tmp_path / "ws"
    base = _build_segment_workbook(ws_dir / "model" / "acme_v01.xlsx")

    # 1. Valid rollover (col J: 3Q26) + valid historical recast (col F: 3Q25)
    plan_ok = {
        "rollover_actual_cols": {"Model - ACME": ["J"]},
        "cell_edits": [
            # Edit cell values BEFORE updating J1 header to verify post-edit header classification!
            {"sheet": "Model - ACME", "cell": "F3", "value": "=F4+F5"},
            {"sheet": "Model - ACME", "cell": "F13", "value": "=F3-F12"},
            {"sheet": "Model - ACME", "cell": "F4", "value": 820.0, "style_role": "historical_actual"},
            {"sheet": "Model - ACME", "cell": "F5", "value": 205.0, "style_role": "historical_actual"},
            {"sheet": "Model - ACME", "cell": "F7", "value": 195.0, "style_role": "historical_actual"},
            {"sheet": "Model - ACME", "cell": "F9", "value": "=F7-F8"},
            {"sheet": "Model - ACME", "cell": "J3", "value": "=J4+J5"},
            {"sheet": "Model - ACME", "cell": "J13", "value": "=J3-J12"},
            {"sheet": "Model - ACME", "cell": "J4", "value": 920.0, "style_role": "historical_actual"},
            {"sheet": "Model - ACME", "cell": "J5", "value": 230.0, "style_role": "historical_actual"},
            {"sheet": "Model - ACME", "cell": "J7", "value": 215.0, "style_role": "historical_actual"},
            {"sheet": "Model - ACME", "cell": "J9", "value": "=J7-J8"},
            {"sheet": "Model - ACME", "cell": "J15", "value": 265.0, "style_role": "historical_actual"},
            {"sheet": "Model - ACME", "cell": "J17", "value": "=J15-J16"},
            # Discontinued breakdown (J26, J27 cleared -> J25 constant allowed)
            {"sheet": "Model - ACME", "cell": "J26", "value": None},
            {"sheet": "Model - ACME", "cell": "J27", "value": None},
            {"sheet": "Model - ACME", "cell": "J25", "value": 105.0, "style_role": "historical_actual"},
            # Reverse plug (J32='=J30-J31' -> J30 constant allowed without circular ref)
            {"sheet": "Model - ACME", "cell": "J30", "value": 110.0, "style_role": "historical_actual"},
            {"sheet": "Model - ACME", "cell": "J32", "value": "=J30-J31"},
            # Update rollover header last -> post-edit header is actual "3Q26"
            {"sheet": "Model - ACME", "cell": "J1", "value": "3Q26"},
        ],
    }
    res_ok = medit.apply_edit_plan(
        baseline_path=base,
        ticker="ACME",
        plan=plan_ok,
        workspace_dir=ws_dir,
        skip_recalc=True,
    )
    cm_ok = res_ok["coord_map"]
    for cell in ("J4", "J5", "J7", "J15"):
        assert cell in cm_ok["rollover_actual_cells"]["Model - ACME"]
    for cell in ("F4", "F5", "F7"):
        assert cell in cm_ok["recast_actual_cells"]["Model - ACME"]
    assert "F3" not in cm_ok["recast_actual_cells"]["Model - ACME"]

    # Incremental fix merge preserves recast_actual_cells and clears overwritten formula cell
    merged = medit._merge_coord_maps(
        cm_ok,
        {
            "ops": [],
            "touched_cells": {"Model - ACME": ["F7"]},
            "touched_formula_cells": {"Model - ACME": ["F7"]},
            "rollover_actual_cells": {},
            "recast_actual_cells": {},
        },
    )
    assert "F4" in merged["recast_actual_cells"]["Model - ACME"]
    assert "F7" not in merged["recast_actual_cells"]["Model - ACME"]

    chk_ok = mchk.run_checks(
        candidate_path=res_ok["candidate_path"],
        baseline_path=base,
        ticker="ACME",
        coord_map=cm_ok,
        mode="update",
    )
    assert _c03_actionable(chk_ok) == [], _c03_actionable(chk_ok)

    # 2. Historical actual column WITHOUT recast_actual_cells registration -> BLOCKED!
    cm_no_recast = dict(cm_ok)
    cm_no_recast["recast_actual_cells"] = {}
    chk_unreg = mchk.run_checks(
        candidate_path=res_ok["candidate_path"],
        baseline_path=base,
        ticker="ACME",
        coord_map=cm_no_recast,
        mode="update",
    )
    assert {"F4", "F5", "F7"} <= {f["cell"] for f in _c03_actionable(chk_unreg)}


def test_incremental_in_place_fix_preserves_recast_registration_and_drops_when_invalidated(
    tmp_path: Path,
) -> None:
    """Two-round in-place edit:
    - Round 1 converts F4/F5 from proxy formulas to disclosed constants -> registered in recast_actual_cells.
    - Round 2 edits F4 to a revised numeric constant (825.0) while F1 stays actual '3Q25' -> F4 remains in
      recast_actual_cells and C03 against the ORIGINAL baseline reports 0 actionable!
    - Round 3 turns F1 header into forecast '3Q25E' -> F4/F5 are dropped from recast_actual_cells.
    """
    ws_dir = tmp_path / "ws"
    base = _build_segment_workbook(ws_dir / "model" / "acme_v01.xlsx")
    cm_path = ws_dir / "research" / "acme" / "model_dump" / "coord_map.json"

    # Round 1: initial recast on F4, F5
    r1 = medit.apply_edit_plan(
        baseline_path=base,
        ticker="ACME",
        plan={
            "cell_edits": [
                {"sheet": "Model - ACME", "cell": "F3", "value": "=F4+F5"},
                {"sheet": "Model - ACME", "cell": "F13", "value": "=F3-F12"},
                {"sheet": "Model - ACME", "cell": "F4", "value": 820.0, "style_role": "historical_actual"},
                {"sheet": "Model - ACME", "cell": "F5", "value": 205.0, "style_role": "historical_actual"},
            ],
        },
        workspace_dir=ws_dir,
        coord_map_out=cm_path,
        skip_recalc=True,
    )
    cand = Path(r1["candidate_path"])
    cm1 = r1["coord_map"]
    assert {"F4", "F5"} <= set(cm1["recast_actual_cells"]["Model - ACME"])

    # Round 2: in-place fix round updating F4 (820.0 -> 825.0) with candidate as baseline + prior_coord_map
    cand_sha1 = mfp.file_sha256(cand)
    r2 = medit.apply_edit_plan(
        baseline_path=cand,
        output_path=cand,
        ticker="ACME",
        plan={
            "cell_edits": [
                {"sheet": "Model - ACME", "cell": "F4", "value": 825.0, "style_role": "historical_actual"},
            ],
        },
        workspace_dir=ws_dir,
        in_place=True,
        expected_baseline_sha256=cand_sha1,
        prior_coord_map=cm1,
        coord_map_out=cm_path,
        skip_recalc=True,
    )
    cm2 = r2["coord_map"]
    assert {"F4", "F5"} <= set(cm2["recast_actual_cells"]["Model - ACME"])

    # C03 check against the ORIGINAL baseline using merged coord_map -> 0 actionable!
    chk2 = mchk.run_checks(
        candidate_path=cand,
        baseline_path=base,
        ticker="ACME",
        coord_map=cm2,
        mode="update",
    )
    assert _c03_actionable(chk2) == [], _c03_actionable(chk2)

    # Round 3: changing F1 header to forecast '3Q25E' invalidates untouched prior recast cells F4/F5
    cand_sha2 = mfp.file_sha256(cand)
    r3 = medit.apply_edit_plan(
        baseline_path=cand,
        output_path=cand,
        ticker="ACME",
        plan={
            "cell_edits": [
                {"sheet": "Model - ACME", "cell": "F1", "value": "3Q25E"},
            ],
        },
        workspace_dir=ws_dir,
        in_place=True,
        expected_baseline_sha256=cand_sha2,
        prior_coord_map=cm2,
        coord_map_out=cm_path,
        skip_recalc=True,
    )
    cm3 = r3["coord_map"]
    assert "F4" not in (cm3["recast_actual_cells"].get("Model - ACME") or [])
    assert "F5" not in (cm3["recast_actual_cells"].get("Model - ACME") or [])


def test_c03_blocks_populated_subtotal_with_hist_input_partial_cleared_proxy_and_general_ratio(
    tmp_path: Path,
) -> None:
    ws_dir = tmp_path / "ws"
    base = _build_segment_workbook(ws_dir / "model" / "acme_v01.xlsx")

    # Negative suite covering review items 1 & 3:
    # - J35: Row 35 has hist input (E35=300), baseline J35='=J36+J37' with populated J36/J37 -> BLOCKED!
    # - F3: Baseline proxy '=F12+F13', F12 cleared (partial) AND peer actual E3='=E4+E5' usable -> BLOCKED!
    # - J3: Baseline proxy '=J12+J13', BOTH J12 & J13 cleared, but peer E3='=E4+E5' usable -> BLOCKED!
    # - J14: General-formatted '核心商业占比' (=J4/J3) converted to constant -> BLOCKED!
    # - J10: Percent margin ratio converted to constant -> BLOCKED!
    plan_bad = {
        "rollover_actual_cols": {"Model - ACME": ["J"]},
        "cell_edits": [
            {"sheet": "Model - ACME", "cell": "J1", "value": "3Q26"},
            # Row 35: hist input exists, details J36/J37 intact, subtotal overwritten with constant
            {"sheet": "Model - ACME", "cell": "J35", "value": 300.0, "style_role": "historical_actual"},
            # F3: partial proxy dep cleared (F12=None, F13 kept) + peer sum F4/F5 populated
            {"sheet": "Model - ACME", "cell": "F4", "value": 820.0, "style_role": "historical_actual"},
            {"sheet": "Model - ACME", "cell": "F5", "value": 205.0, "style_role": "historical_actual"},
            {"sheet": "Model - ACME", "cell": "F12", "value": None},
            {"sheet": "Model - ACME", "cell": "F3", "value": 1025.0, "style_role": "historical_actual"},
            # J3: ALL old proxy deps cleared (J12=None, J13=None), but peer sum J4/J5 populated
            {"sheet": "Model - ACME", "cell": "J4", "value": 920.0, "style_role": "historical_actual"},
            {"sheet": "Model - ACME", "cell": "J5", "value": 230.0, "style_role": "historical_actual"},
            {"sheet": "Model - ACME", "cell": "J12", "value": None},
            {"sheet": "Model - ACME", "cell": "J13", "value": None},
            {"sheet": "Model - ACME", "cell": "J3", "value": 1150.0, "style_role": "historical_actual"},
            # J14: General-formatted Chinese share/ratio row (=J4/J3) overwritten with constant
            {"sheet": "Model - ACME", "cell": "J14", "value": 0.80},
            # J10: Percent margin ratio overwritten with constant
            {"sheet": "Model - ACME", "cell": "J10", "value": 0.187, "is_percent": True},
        ],
    }
    res_bad = medit.apply_edit_plan(
        baseline_path=base,
        ticker="ACME",
        plan=plan_bad,
        workspace_dir=ws_dir,
        skip_recalc=True,
    )
    cm_bad = res_bad["coord_map"]
    assert "F3" not in (cm_bad["recast_actual_cells"].get("Model - ACME") or [])
    assert "J3" not in (cm_bad["rollover_actual_cells"].get("Model - ACME") or [])
    assert "J14" not in (cm_bad["rollover_actual_cells"].get("Model - ACME") or [])
    assert "J10" not in (cm_bad["rollover_actual_cells"].get("Model - ACME") or [])

    chk_bad = mchk.run_checks(
        candidate_path=res_bad["candidate_path"],
        baseline_path=base,
        ticker="ACME",
        coord_map=cm_bad,
        mode="update",
    )
    bad_cells = {f["cell"] for f in _c03_actionable(chk_bad)}
    assert {"J35", "F3", "J3", "J14", "J10"} <= bad_cells, _c03_actionable(chk_bad)


def test_recast_and_rollover_require_post_edit_actual_header_without_e(tmp_path: Path) -> None:
    ws_dir = tmp_path / "ws"
    base = _build_segment_workbook(ws_dir / "model" / "acme_v01.xlsx")

    # Edit F1 header to forecast "3Q25E", and leave J1 as forecast "3Q26E" (not rolled over to actual header!)
    plan = {
        "rollover_actual_cols": {"Model - ACME": ["J"]},
        "cell_edits": [
            {"sheet": "Model - ACME", "cell": "F1", "value": "3Q25E"},
            {"sheet": "Model - ACME", "cell": "F4", "value": 820.0, "style_role": "historical_actual"},
            {"sheet": "Model - ACME", "cell": "J4", "value": 920.0, "style_role": "historical_actual"},
        ],
    }
    res = medit.apply_edit_plan(
        baseline_path=base,
        ticker="ACME",
        plan=plan,
        workspace_dir=ws_dir,
        skip_recalc=True,
    )
    cm = res["coord_map"]
    # Neither F4 (header turned forecast) nor J4 (header still forecast 3Q26E) may be registered!
    assert "F4" not in (cm["recast_actual_cells"].get("Model - ACME") or [])
    assert "J4" not in (cm["rollover_actual_cells"].get("Model - ACME") or [])

    chk = mchk.run_checks(
        candidate_path=res["candidate_path"],
        baseline_path=base,
        ticker="ACME",
        coord_map=cm,
        mode="update",
    )
    bad_cells = {f["cell"] for f in _c03_actionable(chk)}
    assert {"F4", "J4"} <= bad_cells, _c03_actionable(chk)


def test_forecast_driver_input_transitions_and_negative_guards(tmp_path: Path) -> None:
    base = _build_segment_workbook(tmp_path / "base.xlsx")
    cand = tmp_path / "cand.xlsx"
    shutil.copyfile(base, cand)

    wb = openpyxl.load_workbook(cand, data_only=False)
    ws = wb["Model - ACME"]

    # 1. VALID: Same-row continuation assumption on ratio row -> explicit driver_input (K11 was =J11, L11 was =K11+0.01)
    ws["K11"] = -0.31
    _style_driver(ws["K11"])
    ws["L11"] = -0.31
    _style_driver(ws["L11"])

    # 2. VALID: Cross-row margin ratio -> driver_input driving real amount formula K7='=K3*K10'
    ws["K10"] = 0.185
    _style_driver(ws["K10"])
    ws["K7"] = "=K3*K10"

    # 3. VALID: YoY driver_input driving L4='=H4*(1+L6)' (H is 1Q26 = t-4 of L=1Q27E -> valid YoY!)
    ws["L6"] = 0.12
    _style_driver(ws["L6"])
    ws["L4"] = "=H4*(1+L6)"

    # 4. INVALID: YoY row K6 holds QoQ driver_input driving K4='=J4*(1+K6)' (J is 3Q26 = t-1 of K=4Q26E!)
    ws["K6"] = 0.22
    _style_driver(ws["K6"])
    ws["K4"] = "=J4*(1+K6)"

    # 5. INVALID (Item 2 neg 1): Amount growth formula K5='=G5*(1+0.05)' overwritten with driver_input style constant!
    ws["K5"] = 250.0
    _style_driver(ws["K5"], num_fmt="#,##0")

    # 6. INVALID (Item 2 neg 2): Cross-row margin ratio L10='=L7/L3' switched to driver_input, ONLY referenced by
    #    a validation check formula L40='=IF(ABS(L10-0.18)<0.01,"OK","CHECK")' (NOT a real amount formula)!
    ws["L10"] = 0.18
    _style_driver(ws["L10"])
    ws["B40"] = "Margin check"
    ws["L40"] = '=IF(ABS(L10-0.18)<0.01,"OK","CHECK")'

    # 7. INVALID: Forecast amount formula L5 overwritten with plain constant (not driver_input)
    ws["L5"] = 260.0

    wb.save(cand)
    wb.close()

    chk = mchk.run_checks(
        candidate_path=cand,
        baseline_path=base,
        ticker="ACME",
        mode="update",
    )
    act = _c03_actionable(chk)
    act_by_cell = {f["cell"]: f["message"] for f in act}

    for ok_cell in ("K11", "L11", "K10", "L6"):
        assert ok_cell not in act_by_cell, f"Unexpected C03 actionable on {ok_cell}: {act_by_cell.get(ok_cell)}"

    assert "K6" in act_by_cell
    assert "QoQ" in act_by_cell["K6"] and "YoY" in act_by_cell["K6"]
    assert "K5" in act_by_cell
    assert "L10" in act_by_cell
    assert "L5" in act_by_cell


def test_yoy_fallback_formula_reported_only_when_it_can_only_fall_back_to_prior_quarter(tmp_path: Path) -> None:
    """IF(ISNUMBER(t-4),t-4,t-1)*(1+YoY) is QoQ only when t-4 is empty and no other base is referenced."""
    base = _build_segment_workbook(tmp_path / "base.xlsx")
    cases: dict[str, tuple[str, Any]] = {
        "empty_t4": ("=IF(ISNUMBER(G4),G4,J4)*(1+K6)", None),
        "text_t4": ("=IF(ISNUMBER(G4),G4,J4)*(1+K6)", "n/a"),
        "text_formula_t4": ("=IF(ISNUMBER(G4),G4,J4)*(1+K6)", '="n.a."'),
        "present_t4": ("=IF(ISNUMBER(G4),G4,J4)*(1+K6)", "keep"),
        "cross_sheet_base": ("=IF(ISNUMBER(G4),G4,IF(ISNUMBER(History!$C$4),History!$C$4,J4))*(1+K6)", None),
        "same_sheet_other_row_base": ("=IF(ISNUMBER(G4),G4,IF(ISNUMBER(G20),G20,J4))*(1+K6)", None),
        "numeric_t4": ("=IF(ISNUMBER(G4),G4,J4)*(1+K6)", 950.0),
        "named_range_base": ("=IF(ISNUMBER(G4),G4,IF(ISNUMBER(PriorYearRevenue),PriorYearRevenue,J4))*(1+K6)", None),
        "index_whole_column_base": (
            "=IF(ISNUMBER(G4),G4,IF(ISNUMBER(INDEX(History!$C:$C,4)),INDEX(History!$C:$C,4),J4))*(1+K6)",
            None,
        ),
    }
    flagged: dict[str, bool] = {}
    for name, (k4_formula, g4) in cases.items():
        cand = tmp_path / f"cand_{name}.xlsx"
        shutil.copyfile(base, cand)
        wb = openpyxl.load_workbook(cand, data_only=False)
        ws = wb["Model - ACME"]
        if "History" not in wb.sheetnames:
            wb.create_sheet("History")["C4"] = 850.0
        if name == "named_range_base":
            wb.defined_names["PriorYearRevenue"] = DefinedName("PriorYearRevenue", attr_text="History!$C$4")
        ws["K6"] = 0.22
        _style_driver(ws["K6"])
        ws["K4"] = k4_formula
        if g4 != "keep":
            ws["G4"] = g4
        wb.save(cand)
        wb.close()
        if name == "text_formula_t4":
            _set_cached_text(cand, "Model - ACME", "G4", "n.a.")
        chk = mchk.run_checks(candidate_path=cand, baseline_path=base, ticker="ACME", mode="update")
        flagged[name] = any(f["cell"] == "K6" and "QoQ" in f["message"] for f in _c03_actionable(chk))
    assert flagged == {
        "empty_t4": True,
        "text_t4": True,
        "text_formula_t4": True,
        "present_t4": False,
        "cross_sheet_base": False,
        "same_sheet_other_row_base": False,
        "numeric_t4": False,
        "named_range_base": False,
        "index_whole_column_base": False,
    }


def _set_cached_text(path: Path, sheet_name: str, coord: str, text: str) -> None:
    """Give a formula cell a cached string result, as Excel leaves after recalculation."""
    sml = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    wb = openpyxl.load_workbook(path, read_only=True)
    sheet_idx = wb.sheetnames.index(sheet_name) + 1
    wb.close()
    part = f"xl/worksheets/sheet{sheet_idx}.xml"
    with zipfile.ZipFile(path, "r") as zin:
        infos = zin.infolist()
        entries = {info.filename: zin.read(info.filename) for info in infos}
    root = etree.fromstring(entries[part])
    for c_el in root.iter(f"{{{sml}}}c"):
        if c_el.get("r") == coord:
            c_el.set("t", "str")
            v_el = c_el.find(f"{{{sml}}}v")
            if v_el is None:
                v_el = etree.SubElement(c_el, f"{{{sml}}}v")
            v_el.text = text
    entries[part] = etree.tostring(root, encoding="UTF-8", xml_declaration=True)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for info in infos:
            zout.writestr(info, entries[info.filename])


@pytest.mark.skipif(
    not (EVIDENCE_BASE.is_file() and EVIDENCE_CAND.is_file()),
    reason="Offline BABA evidence workbooks not present under .agy/evidence/",
)
def test_offline_baba_evidence_c03_tightened_and_intercepts_corrupt_bq3(tmp_path: Path) -> None:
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
        act = _c03_actionable(res)
        expected_cells = {"BV7", "BW7", "BV16", "BW16", "BV19", "BW19", "BQ18", "BU18"}
        assert {f["cell"] for f in act} == expected_cells, act

        # Negative test: corrupt BQ3 pure subtotal formula to constant -> must be intercepted!
        corrupt_cand = tmp_path / "ecom_v02_corrupt_bq3.xlsx"
        shutil.copyfile(EVIDENCE_CAND, corrupt_cand)
        wb = openpyxl.load_workbook(corrupt_cand, data_only=False)
        wb["Model - BABA"]["BQ3"].value = 193429.0
        wb.save(corrupt_cand)
        wb.close()

        res_neg = mchk.run_checks(
            candidate_path=corrupt_cand,
            baseline_path=EVIDENCE_BASE,
            ticker="BABA",
            fingerprint=base_fp,
            coord_map=cm,
            mode="update",
        )
        act_neg = _c03_actionable(res_neg)
        assert {f["cell"] for f in act_neg} == expected_cells | {"BQ3"}, act_neg


def test_skill_references_document_missing_yoy_base_and_driver_alignment() -> None:
    roll_text = (REFS_DIR / "rollforward.md").read_text(encoding="utf-8")
    fc_text = (REFS_DIR / "forecast-rules.md").read_text(encoding="utf-8")

    same_rule = "缺上年同季基数时同比行留空；需要环比就另起一行驱动。"
    assert same_rule in roll_text
    assert same_rule in fc_text
    assert "或在变更记录写明口径后再用公式承接" not in roll_text
    assert "若已经把同行延续公式改成驱动假设，则套驱动格式；若已经把反算比率改成驱动假设，则套驱动格式，并由同列金额行引用它。" in fc_text
