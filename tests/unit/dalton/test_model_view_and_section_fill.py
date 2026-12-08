"""Unit tests for modeling formatting, view repair, advisory checks, and C04 comparison role.

All tests use small synthetic workbooks constructed in-memory.
"""

from __future__ import annotations

import importlib.util
import sys
import zipfile
from pathlib import Path

import openpyxl
from lxml import etree
from openpyxl.styles import Font, PatternFill
from openpyxl.worksheet.views import Pane, Selection

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DIR = REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-model" / "scripts"
_SML = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"


def _load_mod(name: str, path: Path):
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


ms = _load_mod("model_style", SCRIPTS_DIR / "model_style.py")
mfp = _load_mod("model_fingerprint", SCRIPTS_DIR / "model_fingerprint.py")
medit = _load_mod("model_edit", SCRIPTS_DIR / "model_edit.py")
mchk = _load_mod("model_check", SCRIPTS_DIR / "model_check.py")
extract_tpl = _load_mod("extract_default_template", SCRIPTS_DIR / "extract_default_template.py")


def _build_small_model_sheet(
    ws: openpyxl.worksheet.worksheet.Worksheet,
    *,
    label_cols: int = 3,
    section_full: bool = True,
    partial_cols_by_row: dict[int, int] | None = None,
) -> int:
    """Populate a small synthetic model sheet with configurable label column count."""
    ws.views.sheetView[0].showGridLines = False
    ws["A1"] = "($ MM)"
    periods_ann = ["2025", "2026E"]
    periods_q = ["1Q25", "2Q25", "3Q25", "4Q25", "1Q26E", "2Q26E"]
    c_start = label_cols + 1
    for offset, label in enumerate(periods_ann):
        ws.cell(1, c_start + offset, label)
    q_start = c_start + len(periods_ann) + 1  # 1 spacer col
    for offset, label in enumerate(periods_q):
        ws.cell(1, q_start + offset, label)
    note_col = q_start + len(periods_q)
    ws.cell(1, note_col, "Notes")

    data_cols = (*range(c_start, c_start + len(periods_ann)), *range(q_start, note_col))
    fc_q_start = q_start + 4  # 1Q26E

    # Section A (row 3)
    ws.cell(3, 1, "Income Statement")
    ws.cell(3, 1).font = Font(name="Arial", size=8, bold=True, color="000000")
    ws.cell(3, 1).fill = PatternFill(fill_type="solid", fgColor=ms.SEC_REPORT_FILL)

    ws.cell(4, label_cols, "Total Revenue")
    for c in data_cols:
        if c < fc_q_start:
            ws.cell(4, c, 100 + c)
        else:
            prev_l = openpyxl.utils.get_column_letter(c - 1)
            ws.cell(4, c, f"={prev_l}4*1.05")

    # Section B (row 6)
    ws.cell(6, 1, "Segment A")
    ws.cell(6, 1).font = Font(name="Arial", size=8, bold=True, color="FFFFFF")
    ws.cell(6, 1).fill = PatternFill(fill_type="solid", fgColor=ms.SEC_SEGMENT_FILL)

    ws.cell(7, label_cols, "Segment A Revenue")
    for c in data_cols:
        ws.cell(7, c, 50 + c)

    partial = partial_cols_by_row or {}
    for sec_row, sec_fill in ((3, ms.SEC_REPORT_FILL), (6, ms.SEC_SEGMENT_FILL)):
        if sec_row in partial:
            limit = partial[sec_row]
        elif section_full:
            limit = note_col
        else:
            limit = 1
        for c in range(2, limit + 1):
            ws.cell(sec_row, c).fill = PatternFill(fill_type="solid", fgColor=sec_fill)

    return note_col


def _inject_cached_v(
    xlsx_path: Path,
    sheet_xml_path: str,
    cell_values: dict[str, str],
    *,
    str_cells: set[str] | None = None,
) -> None:
    """Inject cached <v> values into formula cells to verify preservation across edits/repairs."""
    str_set = str_cells or set()
    with zipfile.ZipFile(xlsx_path, "r") as zin:
        infos = zin.infolist()
        payload = {zi.filename: zin.read(zi.filename) for zi in infos}
    root = etree.fromstring(payload[sheet_xml_path])
    for c_el in root.iter(f"{{{_SML}}}c"):
        ref = c_el.get("r")
        if ref in cell_values:
            if ref in str_set:
                c_el.set("t", "str")
            v_el = c_el.find(f"{{{_SML}}}v")
            if v_el is None:
                v_el = etree.SubElement(c_el, f"{{{_SML}}}v")
            v_el.text = cell_values[ref]
    payload[sheet_xml_path] = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
    with zipfile.ZipFile(xlsx_path, "w") as zout:
        for zi in infos:
            zout.writestr(zi, payload[zi.filename])


def test_read_freeze_panes_uses_pane_splits_not_scrolled_top_left_cell(tmp_path: Path) -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Model - ACME"
    _build_small_model_sheet(ws, label_cols=3)
    # Frozen at xSplit=3, ySplit=1 (D2) while viewport is scrolled far down-right
    ws.views.sheetView[0].pane = Pane(
        xSplit=3,
        ySplit=1,
        topLeftCell="Z25",
        activePane="bottomRight",
        state="frozen",
    )
    ws.views.sheetView[0].selection = [
        Selection(pane="bottomRight", activeCell="Z25", sqref="Z25")
    ]

    # Non-frozen split window must report (0, 0) / None
    ws_split = wb.create_sheet("SplitOnly")
    ws_split["A1"] = "Header"
    ws_split.views.sheetView[0].pane = Pane(xSplit=2400, ySplit=1800, state="split")

    xlsx = tmp_path / "scrolled_base.xlsx"
    wb.save(xlsx)

    wb_re = openpyxl.load_workbook(xlsx, data_only=False)
    try:
        ws_re = wb_re["Model - ACME"]
        assert ws_re.freeze_panes == "Z25"
        assert ms.read_freeze_splits(ws_re) == (3, 1)
        assert ms.read_freeze_panes(ws_re) == "D2"
        assert ms.read_freeze_splits(wb_re["SplitOnly"]) == (0, 0)
        assert ms.read_freeze_panes(wb_re["SplitOnly"]) is None
    finally:
        wb_re.close()

    prof = ms.profile_workbook_style(xlsx)
    assert prof["sheet_overrides"]["Model - ACME"]["freeze_panes"] == "D2"
    assert prof["sheet_overrides"]["SplitOnly"]["freeze_panes"] is None

    tpl_prof = extract_tpl._clone_style_profile(xlsx, company_tag="ACME")
    assert tpl_prof["freeze_panes"] == "D2"

    fp = mfp.build_fingerprint(xlsx, ticker="ACME")
    assert fp["sheets"]["Model - ACME"]["freeze_panes"]["x_split"] == 3
    assert fp["sheets"]["Model - ACME"]["freeze_panes"]["y_split"] == 1
    assert fp["sheets"]["SplitOnly"]["freeze_panes"]["x_split"] == 0
    assert fp["sheets"]["SplitOnly"]["freeze_panes"]["y_split"] == 0


def test_apply_section_row_style_and_apply_cell_style_fill_entire_row() -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Model"
    note_col = _build_small_model_sheet(ws, label_cols=3, section_full=False)

    ms.apply_cell_style(ws["A3"], "sec_report")
    for c in range(1, note_col + 1):
        assert ms.get_cell_fill_rgb(ws.cell(3, c)) == ms.SEC_REPORT_FILL

    end_c = ms.apply_section_row_style(ws, 6, "sec_segment")
    assert end_c == note_col
    assert ws["A6"].font.bold is True
    assert ms.get_cell_font_rgb(ws["A6"]) == ms.SEC_SEGMENT_FONT
    for c in range(1, note_col + 1):
        assert ms.get_cell_fill_rgb(ws.cell(6, c)) == ms.SEC_SEGMENT_FILL

    ws.cell(9, 1, "Custom Block")
    ms.apply_section_row_style(ws, 9, fill_color="D9E1F2", font_color="1F4E79")
    assert ms.get_cell_font_rgb(ws["A9"]) == "1F4E79"
    for c in range(1, note_col + 1):
        assert ms.get_cell_fill_rgb(ws.cell(9, c)) == "D9E1F2"


def test_model_check_emits_advisory_notices_only_for_freeze_bounds_and_partial_sections(tmp_path: Path) -> None:
    """Freeze-bounds and partial section-fill checks are advisory optional_notices, never actionable."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Model - ACME"
    note_col = _build_small_model_sheet(ws, label_cols=3, partial_cols_by_row={3: 1, 6: 5})
    # Oversized freeze line exceeding detected label columns (3) and header row (1)
    ws.views.sheetView[0].pane = Pane(
        xSplit=8,
        ySplit=6,
        topLeftCell="I7",
        activePane="bottomRight",
        state="frozen",
    )
    ws_rm = wb.create_sheet("README & Changelog")
    ws_rm["A1"] = "Version"
    ws_rm["A2"] = "v01"
    ms.set_freeze_panes(ws_rm, freeze_cell="A2")

    base_path = tmp_path / "base.xlsx"
    cand_path = tmp_path / "cand.xlsx"
    wb.save(base_path)
    _inject_cached_v(base_path, "xl/worksheets/sheet1.xml", {"K4": "115.5", "L4": "121.275"})
    extract_tpl._strip_calc_full_on_load(base_path)
    ws_rm["A3"] = "v02"
    wb.save(cand_path)
    _inject_cached_v(cand_path, "xl/worksheets/sheet1.xml", {"K4": "115.5", "L4": "121.275"})
    extract_tpl._strip_calc_full_on_load(cand_path)

    base_fp = mfp.build_fingerprint(base_path, ticker="ACME")
    cm = {
        "ops": [],
        "touched_cells": {},
        "added_period_cols": {},
        "rollover_actual_cols": {},
        "rollover_actual_cells": {},
        "cache_donor_path": str(base_path),
    }

    res = mchk.run_checks(
        candidate_path=cand_path,
        baseline_path=base_path,
        fingerprint=base_fp,
        coord_map=cm,
        ticker="ACME",
        mode="update",
    )

    # Neither freeze-bounds nor partial section fills produce any C05/C06 or actionable findings
    c05_c06_findings = [f for f in res["findings"] if f["check_id"] in ("C05", "C06")]
    assert c05_c06_findings == []
    assert res["counts"]["actionable"] == 0
    res_build = mchk.run_checks(
        candidate_path=cand_path,
        baseline_path=base_path,
        fingerprint=base_fp,
        coord_map=cm,
        ticker="ACME",
        mode="build",
    )
    assert [f for f in res_build["findings"] if f["check_id"] in ("C05", "C06")] == []

    # Both appear in optional_notices and rendered markdown report for reference
    notices = res["optional_notices"]
    joined = "\n".join(notices)
    assert "冻结线 (8, 6) 超出标签列与表头行区域（标签列 3、表头第 1 行）" in joined
    assert f"1/{note_col} 列" in joined
    assert f"5/{note_col} 列" in joined
    md = mchk._render_check_md(res, "ACME", [])
    assert "## 可选提示（不产生 actionable）" in md
    assert "冻结线 (8, 6) 超出标签列与表头行区域" in md


def test_fix_view_repairs_freeze_scroll_and_sections_without_altering_formulas_or_cache(tmp_path: Path) -> None:
    wb = openpyxl.Workbook()

    # Sheet 1: oversized freeze (8, 6) + partial section fills (1 col and 5 cols)
    ws_a = wb.active
    ws_a.title = "Model - A"
    note_col = _build_small_model_sheet(ws_a, label_cols=3, partial_cols_by_row={3: 1, 6: 5})
    ws_a.views.sheetView[0].pane = Pane(
        xSplit=8,
        ySplit=6,
        topLeftCell="I7",
        activePane="bottomRight",
        state="frozen",
    )
    ws_a.views.sheetView[0].selection = [
        Selection(pane="bottomRight", activeCell="I7", sqref="I7")
    ]

    # Sheet 2: valid freeze (3, 1) scrolled far down + partial section fill
    ws_b = wb.create_sheet("Model - B")
    _build_small_model_sheet(ws_b, label_cols=3, partial_cols_by_row={6: 5})
    ws_b.views.sheetView[0].pane = Pane(
        xSplit=3,
        ySplit=1,
        topLeftCell="E99",
        activePane="bottomRight",
        state="frozen",
    )
    ws_b.views.sheetView[0].selection = [
        Selection(pane="bottomRight", activeCell="E99", sqref="E99")
    ]

    # Sheet 3: blank divider untouched
    wb.create_sheet("Divider>>")

    in_path = tmp_path / "broken.xlsx"
    out_path = tmp_path / "fixed.xlsx"
    wb.save(in_path)

    # First forecast quarter is col 11 (K) and col 12 (L)
    _inject_cached_v(in_path, "xl/worksheets/sheet1.xml", {"K4": "115.5", "L4": "121.275"})
    _inject_cached_v(in_path, "xl/worksheets/sheet2.xml", {"K4": "115.5"})
    orig_bytes = in_path.read_bytes()

    assert ms.main(["fix-view", str(in_path), "--out", str(in_path)]) == 1
    assert ms.main(["fix-view", str(in_path), "--out", str(out_path)]) == 0
    assert in_path.read_bytes() == orig_bytes
    assert out_path.is_file()

    pal = ms.extract_theme_palette(out_path)
    wb_fixed = openpyxl.load_workbook(out_path, data_only=False)
    try:
        a_ws = wb_fixed["Model - A"]
        assert ms.read_freeze_splits(a_ws) == (3, 1)
        assert ms.read_freeze_panes(a_ws) == "D2"
        # Latest historical quarter is 4Q25 at col 10 (J); scroll starts 2 cols earlier at col 8 (H2), active J2
        assert a_ws.views.sheetView[0].pane.topLeftCell == "H2"
        assert a_ws.views.sheetView[0].selection[-1].activeCell == "J2"
        assert a_ws.views.sheetView[0].showGridLines is False
        assert a_ws["K4"].value == "=J4*1.05"
        assert a_ws["L4"].value == "=K4*1.05"
        a_secs = ms.detect_section_header_rows(a_ws, pal)
        assert len(a_secs) == 2
        assert all(s["is_full"] and s["filled_cols"] == note_col for s in a_secs)

        b_ws = wb_fixed["Model - B"]
        assert ms.read_freeze_splits(b_ws) == (3, 1)
        assert b_ws.views.sheetView[0].pane.topLeftCell == "H2"
        assert b_ws.views.sheetView[0].selection[-1].activeCell == "J2"
        b_secs = ms.detect_section_header_rows(b_ws, pal)
        assert len(b_secs) == 2
        assert all(s["is_full"] and s["filled_cols"] == note_col for s in b_secs)

        assert wb_fixed["Divider>>"].views.sheetView[0].pane is None
    finally:
        wb_fixed.close()

    wb_val = openpyxl.load_workbook(out_path, data_only=True)
    try:
        assert abs(float(wb_val["Model - A"]["K4"].value) - 115.5) < 1e-6
        assert abs(float(wb_val["Model - A"]["L4"].value) - 121.275) < 1e-6
        assert abs(float(wb_val["Model - B"]["K4"].value) - 115.5) < 1e-6
    finally:
        wb_val.close()

    with zipfile.ZipFile(in_path, "r") as zin, zipfile.ZipFile(out_path, "r") as zout:
        assert zin.read("xl/worksheets/sheet3.xml") == zout.read("xl/worksheets/sheet3.xml")


def test_model_edit_preserves_freeze_line_and_resets_scroll_and_fills_new_section(tmp_path: Path) -> None:
    ws_dir = tmp_path / "ws"
    (ws_dir / "model").mkdir(parents=True)
    base_path = ws_dir / "model" / "ACME-model-v01.xlsx"
    out_path = ws_dir / "model" / "ACME-model-v02.xlsx"

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Model - ACME"
    note_col = _build_small_model_sheet(ws, label_cols=3, section_full=True)
    ws.views.sheetView[0].pane = Pane(
        xSplit=3,
        ySplit=1,
        topLeftCell="E99",
        activePane="bottomRight",
        state="frozen",
    )
    ws.views.sheetView[0].selection = [
        Selection(pane="bottomRight", activeCell="E99", sqref="E99")
    ]
    ws_other = wb.create_sheet("Model - PEER")
    ws_other["A1"] = "Keep"
    ws_other.views.sheetView[0].pane = Pane(
        xSplit=3,
        ySplit=1,
        topLeftCell="E99",
        activePane="bottomRight",
        state="frozen",
    )
    wb.save(base_path)
    _inject_cached_v(base_path, "xl/worksheets/sheet1.xml", {"K4": "115.5", "L4": "121.275"})

    fp = mfp.build_fingerprint(base_path, ticker="ACME")
    plan = {
        "cell_edits": [
            {"sheet": "Model - ACME", "cell": "A9", "value": "Segment B", "style_role": "sec_submodel"},
            {"sheet": "Model - ACME", "cell": "C10", "value": "Segment B Volume"},
        ],
    }
    medit.apply_edit_plan(
        baseline_path=base_path,
        plan=plan,
        output_path=out_path,
        ticker="ACME",
        workspace_dir=ws_dir,
        fingerprint=fp,
        skip_recalc=True,
    )

    wb_out = openpyxl.load_workbook(out_path, data_only=False)
    try:
        ws_out = wb_out["Model - ACME"]
        assert ms.read_freeze_splits(ws_out) == (3, 1)
        assert ws_out.views.sheetView[0].pane.topLeftCell == "H2"
        assert ws_out.views.sheetView[0].selection[-1].activeCell == "J2"
        for c in range(1, note_col + 1):
            assert ms.get_cell_fill_rgb(ws_out.cell(9, c)) == ms.SEC_SUBMODEL_FILL
        assert wb_out["Model - PEER"].views.sheetView[0].pane.topLeftCell == "E99"
    finally:
        wb_out.close()


def test_c04_consensus_comparison_role_avoids_false_positives_and_catches_real_leaks(tmp_path: Path) -> None:
    """Items 1 & 2: Consensus block ends at first blank row; comparison outputs are recognized by
    row label or text verdict (with graph safety guards), while House forecasts referencing
    consensus (e.g. CapEx = ConsensusRev * HistCapEx / HistRev) are still flagged.
    """
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Model - ACME"
    ws["A1"] = "($ MM)"
    ws["D1"] = "2025"
    ws["E1"] = "2026E"
    ws["F1"] = "2027E"

    # External consensus reference block placed ABOVE Income Statement, terminated by blank row 7
    ws["A2"] = "Street Consensus"
    ws["A2"].fill = PatternFill(fill_type="solid", fgColor=ms.SEC_REPORT_FILL)
    ws["C3"] = "Revenue"
    ws["E3"] = 1100.0
    ws["F3"] = 1250.0
    # Comparison rows identified by row label (Beat/Miss, Diff $, Diff %) and text verdict (=IF(...,"Beat","Miss"))
    ws["C4"] = "vs Consensus %"
    ws["E4"] = "=E8/E3-1"
    ws["F4"] = "=IFERROR((F8-F3)/ABS(F3),0)"
    ws["C5"] = "Diff ($)"
    ws["E5"] = "=E8-E3"
    ws["C6"] = "Beat / Miss Status"
    ws["E6"] = '=IF(E8>=E3,"Beat","Miss")'
    # Row 7 intentionally BLANK -> terminates consensus block!

    # House rows right after blank row 7 (NO section header above row 8 to test blank-row boundary!)
    ws["C8"] = "Total Revenue"
    ws["D8"] = 1000.0
    ws["E8"] = "=D8*1.12"
    ws["F8"] = "=E8*1.10"
    ws["C9"] = "Net Income"
    ws["D9"] = 200.0
    ws["E9"] = "=E8*0.2"
    ws["F9"] = "=F8*0.2"
    ws["C10"] = "CapEx"
    ws["D10"] = 80.0
    ws["E10"] = "=E8*0.08"

    # Dedicated consensus sheet too, referenced by a cross-sheet comparison cell on Model
    ws_cons = wb.create_sheet("vs Consensus")
    ws_cons["A1"] = "Period"
    ws_cons["B1"] = "Metric"
    ws_cons["C1"] = "House"
    ws_cons["D1"] = "Consensus Snapshot"
    ws_cons["E1"] = "Source"
    ws_cons["F1"] = "As-Of Date"
    ws_cons["A2"] = "2026E"
    ws_cons["B2"] = "Total Revenue"
    ws_cons["C2"] = "='Model - ACME'!E8"
    ws_cons["D2"] = 1100.0
    ws_cons["E2"] = "Bloomberg"
    ws_cons["F2"] = "2026-12-01"
    ws["C11"] = "Surprise %"
    ws["E11"] = "=E8/'vs Consensus'!D2-1"

    ws_rm = wb.create_sheet("README & Changelog")
    ws_rm["A1"] = "Version"
    ws_rm["A2"] = "v01"

    clean_path = tmp_path / "clean_compare.xlsx"
    wb.save(clean_path)
    _inject_cached_v(
        clean_path,
        "xl/worksheets/sheet1.xml",
        {
            "E4": "0.01818",
            "F4": "-0.0144",
            "E5": "20.0",
            "E8": "1120.0",
            "F8": "1232.0",
            "E9": "224.0",
            "F9": "246.4",
            "E10": "89.6",
            "E11": "0.01818",
        },
    )

    clean_fp = mfp.build_fingerprint(clean_path, ticker="ACME")
    # Blank row 7 ended the consensus block, so row 8 Total Revenue is a House anchor (NOT snapshot!)
    assert clean_fp["sheets"]["Model - ACME"]["semantic_anchors"]["total_revenue_row"] == 8
    snap_cells = set(clean_fp["sheets"]["Model - ACME"]["semantic_anchors"]["consensus_snapshot_cells"])
    assert {"E3", "F3"} == snap_cells
    assert "D8" not in snap_cells
    assert clean_fp["sheets"]["Model - ACME"]["cells"]["E3"]["subcategory"] == "consensus_snapshot"

    cm_clean = {
        "ops": [],
        "touched_cells": {
            "Model - ACME": ["E3", "F3", "E4", "F4", "E5", "E6", "E11"],
        },
        "added_period_cols": {},
        "rollover_actual_cols": {},
        "rollover_actual_cells": {},
        "cache_donor_path": str(clean_path),
    }
    res_clean = mchk.run_checks(
        candidate_path=clean_path,
        baseline_path=clean_path,
        fingerprint=clean_fp,
        coord_map=cm_clean,
        ticker="ACME",
        mode="update",
    )
    c04_clean = [f for f in res_clean["findings"] if f["check_id"] == "C04"]
    assert c04_clean == []

    # Inject genuine C04 violations:
    # 1) Hard-coded House Total Revenue (F8, right after blank row 7) equal to consensus snapshot (1250.0)
    # 2) House Net Income (E9) referencing consensus snapshot (=E3*0.2)
    # 3) House CapEx (E10) = Consensus Revenue * Historical CapEx / Historical Revenue (=E3*D10/D8)
    # 4) Driver labeled "Diff Growth" feeding House forecast (E12 -> E13) — NOT a leaf comparison!
    faulty_path = tmp_path / "faulty_leak.xlsx"
    wb_bad = openpyxl.load_workbook(clean_path, data_only=False)
    ws_bad = wb_bad["Model - ACME"]
    ws_bad["F8"] = 1250.0
    ws_bad["E9"] = "=E3*0.2"
    ws_bad["E10"] = "=E3*D10/D8"
    ws_bad["C12"] = "Diff Growth"
    ws_bad["E12"] = "=E3/D8-1"
    ws_bad["C13"] = "Derived Forecast"
    ws_bad["E13"] = "=D8*(1+E12)"
    wb_bad.save(faulty_path)
    wb_bad.close()

    cm_bad = {
        "ops": [],
        "touched_cells": {
            "Model - ACME": ["F8", "E9", "E10", "E12", "E13"],
        },
        "added_period_cols": {},
        "rollover_actual_cols": {},
        "rollover_actual_cells": {},
        "cache_donor_path": str(clean_path),
    }
    res_bad = mchk.run_checks(
        candidate_path=faulty_path,
        baseline_path=clean_path,
        fingerprint=clean_fp,
        coord_map=cm_bad,
        ticker="ACME",
        mode="update",
    )
    c04_bad_cells = {
        f["cell"]
        for f in res_bad["findings"]
        if f["check_id"] == "C04" and f["severity_class"] == "actionable"
    }
    assert {"F8", "E9", "E10", "E12", "E13"}.issubset(c04_bad_cells)
    assert not ({"E3", "F3", "E4", "F4", "E5", "E6", "E11"} & c04_bad_cells)


def test_sparse_sheet_scanning_does_not_materialize_empty_cells() -> None:
    """Item 3: Scanning a sparse sheet (80 period headers + 1 cell at row 10000) keeps len(ws._cells) unchanged."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "SparseModel"
    for i in range(80):
        yr = 2000 + (i // 4)
        q = (i % 4) + 1
        ws.cell(1, 5 + i, f"{q}Q{yr % 100:02d}")
    ws.cell(10000, 1, "Footer Note")
    before_count = len(ws._cells)
    assert before_count == 81

    struct = ms._detect_sheet_period_structure(ws)
    assert struct["header_row"] == 1
    assert ms.find_section_end_col(ws, structure=struct) == 84
    assert ms.detect_section_header_rows(ws, structure=struct) == []
    assert mfp._parse_fy_end_month(ws) == (12, False)
    assert mfp._detect_consensus_snapshot_cells(ws, ws.title, {}, period_cols=struct["period_cols"], header_row=1) == []
    assert len(ws._cells) == before_count


def test_fix_view_leaves_unfrozen_and_split_sheets_untouched(tmp_path: Path) -> None:
    """Item 4: fix-view only adjusts views whose pane.state is frozen/frozenSplit."""
    wb = openpyxl.Workbook()
    ws_unfrozen = wb.active
    ws_unfrozen.title = "NoPane"
    _build_small_model_sheet(ws_unfrozen, label_cols=3, section_full=True)

    ws_split = wb.create_sheet("SplitPane")
    _build_small_model_sheet(ws_split, label_cols=3, section_full=True)
    ws_split.views.sheetView[0].pane = Pane(xSplit=2400, ySplit=1800, state="split")

    ws_frozen = wb.create_sheet("FrozenPane")
    _build_small_model_sheet(ws_frozen, label_cols=3, section_full=True)
    ws_frozen.views.sheetView[0].pane = Pane(
        xSplit=8, ySplit=5, topLeftCell="I6", activePane="bottomRight", state="frozen"
    )

    in_p = tmp_path / "mixed_views.xlsx"
    out_p = tmp_path / "mixed_views_fixed.xlsx"
    wb.save(in_p)

    res = ms.fix_workbook_view(in_p, out_p)
    assert "NoPane" not in res["sheets"]
    assert "SplitPane" not in res["sheets"]
    assert "FrozenPane" in res["sheets"]

    wb_out = openpyxl.load_workbook(out_p, data_only=False)
    try:
        assert wb_out["NoPane"].views.sheetView[0].pane is None
        sp = wb_out["SplitPane"].views.sheetView[0].pane
        assert sp is not None and sp.state == "split" and sp.xSplit == 2400 and sp.ySplit == 1800
        assert ms.read_freeze_splits(wb_out["FrozenPane"]) == (3, 1)
    finally:
        wb_out.close()


def test_section_fill_preserves_inherited_style_and_merges_consistently(tmp_path: Path) -> None:
    """Item 5: Section fill preserves inherited column/row style (changing only fill), skips cross-row
    merge interiors without creating/altering <c>, counts same-row merges once at master, and
    reports coverage identical to re-reading.
    """
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Model"
    ws["A1"] = "($ MM)"
    for idx, label in enumerate(("2025", "2026E", "2027E", "2028E"), start=4):
        ws.cell(1, idx, label)
    # Give column E (col 5) an inherited column style (italic font + percent format)
    ws.column_dimensions["E"].font = Font(name="Calibri", size=10, italic=True)
    ws.column_dimensions["E"].number_format = "0.0%"

    # Section header on row 3: A3:B3 merged horizontally (same-row merge); F2:F4 merged vertically (cross-row merge!)
    ws["A3"] = "Section One"
    ws["A3"].font = Font(name="Arial", size=8, bold=True)
    ws["A3"].fill = PatternFill(fill_type="solid", fgColor=ms.SEC_REPORT_FILL)
    ws.merge_cells("A3:B3")
    ws["F2"] = "Vertical Banner"
    ws.merge_cells("F2:F4")

    # Verify openpyxl fill_section_row leaves F3 untouched (cross-row merge interior)
    wb_opy = openpyxl.Workbook()
    ws_opy = wb_opy.active
    ws_opy["A1"] = "($ MM)"
    for idx, label in enumerate(("2025", "2026E", "2027E", "2028E"), start=4):
        ws_opy.cell(1, idx, label)
    ws_opy["A3"] = "Section One"
    ws_opy["A3"].fill = PatternFill(fill_type="solid", fgColor=ms.SEC_REPORT_FILL)
    ws_opy.merge_cells("A3:B3")
    ws_opy["F2"] = "Vertical Banner"
    ws_opy.merge_cells("F2:F4")
    ms.fill_section_row(ws_opy, 3)
    assert ms.get_cell_fill_rgb(ws_opy["C3"]) == ms.SEC_REPORT_FILL
    assert ms.get_cell_fill_rgb(ws_opy["G3"]) == ms.SEC_REPORT_FILL
    assert ms.get_cell_fill_rgb(ws_opy["F3"]) is None

    in_p = tmp_path / "merges_in.xlsx"
    out_p = tmp_path / "merges_out.xlsx"
    wb.save(in_p)

    # Inject explicit <col style> on col 5 (E) if openpyxl wrote one, and check before/after
    rep = ms.fix_workbook_view(in_p, out_p)
    sec_rep = rep["sheets"]["Model"]["fixed_sections"]
    assert len(sec_rep) == 1
    # Columns A..G = 7 cols; B3 is same-row merge interior (-1), F3 is cross-row merge interior (-1) -> 5 fillable slots
    assert sec_rep[0]["before_cols"] == 1
    assert sec_rep[0]["after_cols"] == 5

    # Re-read output and confirm report matches re-read coverage exactly
    wb_re = openpyxl.load_workbook(out_p, data_only=False)
    try:
        re_secs = ms.detect_section_header_rows(wb_re["Model"])
        assert len(re_secs) == 1
        assert re_secs[0]["filled_cols"] == sec_rep[0]["after_cols"] == 5
        assert re_secs[0]["expected_cols"] == 5
        assert re_secs[0]["is_full"] is True
        # Inherited column E style preserved while fill was applied
        e3 = wb_re["Model"]["E3"]
        assert ms.get_cell_fill_rgb(e3) == ms.SEC_REPORT_FILL
        assert e3.number_format == "0.0%"
        assert e3.font.italic is True
    finally:
        wb_re.close()

    # Confirm XML never created/modified <c r="F3"> or <c r="B3">
    with zipfile.ZipFile(out_p, "r") as zf:
        sroot = etree.fromstring(zf.read("xl/worksheets/sheet1.xml"))
        row3_refs = {
            c.get("r")
            for row in sroot.iter(f"{{{_SML}}}row")
            if row.get("r") == "3"
            for c in row.findall(f"{{{_SML}}}c")
        }
        assert "F3" not in row3_refs
        assert "B3" not in row3_refs
        assert {"A3", "C3", "D3", "E3", "G3"}.issubset(row3_refs)


def test_style_from_fills_full_row_only_for_section_header_rows(tmp_path: Path) -> None:
    """Item 6: model_edit style_from extends fill across the row only when both source and target
    have the section-header row role; ordinary labeled data rows only style the single target cell.
    """
    ws_dir = tmp_path / "ws"
    (ws_dir / "model").mkdir(parents=True)
    base_p = ws_dir / "model" / "ACME-model-v01.xlsx"
    out_p = ws_dir / "model" / "ACME-model-v02.xlsx"

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Model - ACME"
    note_col = _build_small_model_sheet(ws, label_cols=3, section_full=True)
    # Row 4 is a data row (has values in period cols); add a colored label in A4 (NOT a section header)
    ws["A4"] = "Highlight"
    ws["A4"].fill = PatternFill(fill_type="solid", fgColor="D9E1F2")
    wb.save(base_p)
    _inject_cached_v(base_p, "xl/worksheets/sheet1.xml", {"K4": "115.5", "L4": "121.275"})

    fp = mfp.build_fingerprint(base_p, ticker="ACME")
    plan = {
        "cell_edits": [
            # True section copy: A3 (section header) -> A9 (new section header, no data in other cols)
            {"sheet": "Model - ACME", "cell": "A9", "value": "New Section", "style_from": "A3"},
            # Ordinary data-row label: A3 -> A7 (row 7 has numeric data -> NOT a section row!)
            {"sheet": "Model - ACME", "cell": "A7", "value": "Tag", "style_from": "A3"},
            # Copying non-section colored label A4 -> A10 -> only styles A10
            {"sheet": "Model - ACME", "cell": "A10", "value": "Plain Label", "style_from": "A4"},
        ]
    }
    medit.apply_edit_plan(
        baseline_path=base_p,
        plan=plan,
        output_path=out_p,
        ticker="ACME",
        workspace_dir=ws_dir,
        fingerprint=fp,
        skip_recalc=True,
    )

    wb_out = openpyxl.load_workbook(out_p, data_only=False)
    try:
        w = wb_out["Model - ACME"]
        # Row 9 (true section header) filled across full row
        assert all(ms.get_cell_fill_rgb(w.cell(9, c)) == ms.SEC_REPORT_FILL for c in range(1, note_col + 1))
        # Row 7 (data row) only styled A7, not B7..
        assert ms.get_cell_fill_rgb(w["A7"]) == ms.SEC_REPORT_FILL
        assert ms.get_cell_fill_rgb(w["B7"]) is None
        # Row 10 (copied from non-section cell A4) only styled A10
        assert ms.get_cell_fill_rgb(w["A10"]) == "D9E1F2"
        assert ms.get_cell_fill_rgb(w["B10"]) is None
    finally:
        wb_out.close()


def test_find_section_end_col_uses_period_header_or_contiguous_block_and_subs_template(tmp_path: Path) -> None:
    """Items 7 & 8: Section right boundary comes from the period header row when present,
    or the contiguous non-empty block when absent; Subs template uses the same range function.
    """
    wb = openpyxl.Workbook()
    ws_p = wb.active
    ws_p.title = "WithPeriods"
    ws_p["A1"] = "($ MM)"
    ws_p["D1"] = "2025"
    ws_p["E1"] = "2026E"
    ws_p["F1"] = "Notes"
    ws_p["Z10"] = "Stray note outside header"
    assert ms.find_section_end_col(ws_p, row=3) == 6  # period header row ends at F (6)

    ws_np = wb.create_sheet("NoPeriods")
    # Block 1 (rows 1..3): spans cols 1..5
    ws_np["A1"] = "Header"
    ws_np["E1"] = "ColE"
    ws_np["A2"] = "Section 1"
    ws_np["D3"] = 10
    # Row 4 blank separator
    # Block 2 (rows 5..6): spans cols 1..8
    ws_np["A5"] = "Section 2"
    ws_np["H6"] = 20
    assert ms.find_section_end_col(ws_np, row=2) == 5
    assert ms.find_section_end_col(ws_np, row=5) == 8

    # Item 8: extract_default_template Subs sheet fills section row dynamically to header row's right col
    fixture = REPO_ROOT / "tests" / "fixtures" / "dalton" / "china_ecommerce_baseline_fixture.xlsx"
    out_tpl = tmp_path / "tpl.xlsx"
    res = extract_tpl.extract_default_template(fixture, out_tpl, company_tag="JD")
    assert res["status"] == "ok"
    wb_tpl = openpyxl.load_workbook(out_tpl, data_only=False)
    try:
        ws_subs = wb_tpl["Subs"]
        expected_subs_end = ms.find_section_end_col(ws_subs, row=3)
        secs = ms.detect_section_header_rows(ws_subs)
        assert len(secs) == 1
        assert secs[0]["last_data_col"] == expected_subs_end
        assert secs[0]["is_full"] is True
    finally:
        wb_tpl.close()


def test_c04_label_and_cached_text_only_and_vs_consensus_diff_col(tmp_path: Path) -> None:
    """R5 Item 1: C04 comparison exemption relies strictly on comparison label (row/col) or cached text value.
    Formula string literals (IFERROR/IF with "NM"/"skip") do NOT exempt normal House rows, while `*`/`+`
    scaling (`=10000*(E4/E3-1)`) and range diffs (`=SUM(E4:E6)-SUM(E3:E3)`) on comparison-labeled rows
    and touched `Diff`/`Diff %` columns on consensus-named sheets are NOT flagged.
    """
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Model - ACME"
    ws["A1"] = "($ MM)"
    ws["D1"] = "2025"
    ws["E1"] = "2026E"

    # Standalone consensus snapshot row (E3)
    ws["C3"] = "Consensus Revenue"
    ws["E3"] = 1000.0
    # House segment rows (E4:E6) + House Total Revenue (E8)
    ws["C4"] = "Segment A"
    ws["D4"] = 450.0
    ws["E4"] = 500.0
    ws["C5"] = "Segment B"
    ws["D5"] = 350.0
    ws["E5"] = 400.0
    ws["C6"] = "Segment C"
    ws["D6"] = 180.0
    ws["E6"] = 200.0
    ws["C8"] = "Total Revenue"
    ws["D8"] = 980.0
    ws["E8"] = "=SUM(E4:E6)"

    # Comparison rows that MUST NOT be flagged:
    # 1) Label "vs Consensus (bps)" with `*` scaling
    ws["C7"] = "vs Consensus (bps)"
    ws["E7"] = "=10000*(E4/E3-1)"
    # 2) Label "Diff" with SUM range refs
    ws["C9"] = "Diff"
    ws["E9"] = "=SUM(E4:E6)-SUM(E3:E3)"
    # 3) Generic label "Status" whose CACHED VALUE itself is text ("Beat")
    ws["C12"] = "Status"
    ws["E12"] = '=IF(E8>=E3,"Beat","Miss")'

    # Normal House rows referencing snapshot with quoted strings inside formulas -> MUST BE FLAGGED:
    ws["C10"] = "CapEx"
    ws["D10"] = 80.0
    ws["E10"] = '=IFERROR(E3*D10/D8,"NM")'
    ws["C11"] = "CapEx Alt"
    ws["D11"] = 80.0
    ws["E11"] = '=IF(E3*D10/D8>0,E3*D10/D8,"skip")'

    # Consensus-named sheet matching template layout (Period | Metric | House | Consensus Snapshot | Diff % | ...)
    ws_cons = wb.create_sheet("vs Consensus")
    ws_cons["A1"] = "Period"
    ws_cons["B1"] = "Metric"
    ws_cons["C1"] = "House"
    ws_cons["D1"] = "Consensus Snapshot"
    ws_cons["E1"] = "Diff %"
    ws_cons["F1"] = "Source Type"
    ws_cons["G1"] = "As-Of Date"
    ws_cons["A2"] = "2026E"
    ws_cons["B2"] = "Total Revenue"
    ws_cons["C2"] = "='Model - ACME'!E8"
    ws_cons["D2"] = 1000.0
    ws_cons["E2"] = '=IF(OR(D2="",D2=0),"",(C2-D2)/ABS(D2))'
    ws_cons["F2"] = "Bloomberg"
    ws_cons["G2"] = "2026-12-01"
    # Row 3: Diff column (plain "Diff") touched in this round -> must NOT be flagged
    ws_cons["A3"] = "2026E"
    ws_cons["B3"] = "Segment A"
    ws_cons["C3"] = "='Model - ACME'!E4"
    ws_cons["D3"] = 480.0
    ws_cons["E3"] = "=100*(C3-D3)/ABS(D3)"
    ws_cons["F3"] = "Bloomberg"
    ws_cons["G3"] = "2026-12-01"

    ws_rm = wb.create_sheet("README & Changelog")
    ws_rm["A1"] = "Version"
    ws_rm["A2"] = "v01"

    cand_p = tmp_path / "r5_c04_cand.xlsx"
    wb.save(cand_p)
    _inject_cached_v(
        cand_p,
        "xl/worksheets/sheet1.xml",
        {
            "E7": "-5000.0",
            "E8": "1100.0",
            "E9": "100.0",
            "E10": "81.63",
            "E11": "81.63",
            "E12": "Beat",
        },
        str_cells={"E12"},
    )
    _inject_cached_v(
        cand_p,
        "xl/worksheets/sheet2.xml",
        {"C2": "1100.0", "E2": "0.1", "C3": "500.0", "E3": "4.1667"},
    )

    cand_fp = mfp.build_fingerprint(cand_p, ticker="ACME")
    cm = {
        "ops": [],
        "touched_cells": {
            "Model - ACME": ["E7", "E9", "E10", "E11", "E12"],
            "vs Consensus": ["E2", "E3"],
        },
        "added_period_cols": {},
        "rollover_actual_cols": {},
        "rollover_actual_cells": {},
        "cache_donor_path": str(cand_p),
    }
    res = mchk.run_checks(
        candidate_path=cand_p,
        baseline_path=cand_p,
        fingerprint=cand_fp,
        coord_map=cm,
        ticker="ACME",
        mode="update",
    )
    c04_act = {
        (f["sheet"], f["cell"])
        for f in res["findings"]
        if f["check_id"] == "C04" and f["severity_class"] == "actionable"
    }
    assert ("Model - ACME", "E10") in c04_act
    assert ("Model - ACME", "E11") in c04_act
    assert ("Model - ACME", "E7") not in c04_act
    assert ("Model - ACME", "E9") not in c04_act
    assert ("Model - ACME", "E12") not in c04_act
    assert ("vs Consensus", "E2") not in c04_act
    assert ("vs Consensus", "E3") not in c04_act

    # If a House forecast depends on a comparison row (E7), BOTH E7 and downstream E13 are flagged
    wb_dep = openpyxl.load_workbook(cand_p, data_only=False)
    ws_dep = wb_dep["Model - ACME"]
    ws_dep["C13"] = "Derived Forecast"
    ws_dep["E13"] = "=E8*(1+E7/10000)"
    # And if a non-comparison House cell on vs Consensus references snapshot D2, it is flagged too
    wb_dep["vs Consensus"]["C4"] = "=D2*1.05"
    wb_dep["vs Consensus"]["A4"] = "2026E"
    wb_dep["vs Consensus"]["B4"] = "Bad House"
    dep_p = tmp_path / "r5_c04_dep.xlsx"
    wb_dep.save(dep_p)
    wb_dep.close()

    cm_dep = {
        "ops": [],
        "touched_cells": {
            "Model - ACME": ["E7", "E13"],
            "vs Consensus": ["C4", "E2"],
        },
        "added_period_cols": {},
        "rollover_actual_cols": {},
        "rollover_actual_cells": {},
        "cache_donor_path": str(cand_p),
    }
    res_dep = mchk.run_checks(
        candidate_path=dep_p,
        baseline_path=cand_p,
        fingerprint=cand_fp,
        coord_map=cm_dep,
        ticker="ACME",
        mode="update",
    )
    c04_dep = {
        (f["sheet"], f["cell"])
        for f in res_dep["findings"]
        if f["check_id"] == "C04" and f["severity_class"] == "actionable"
    }
    assert ("Model - ACME", "E7") in c04_dep
    assert ("Model - ACME", "E13") in c04_dep
    assert ("vs Consensus", "C4") in c04_dep
    assert ("vs Consensus", "E2") not in c04_dep


def test_c04_snapshot_candidate_only_consensus_sheet_boundary_and_whole_word(tmp_path: Path) -> None:
    """R5 Item 2:
    - C04 builds snapshot set strictly from candidate (never merges stale coords from base_fp).
    - Consensus-named sheet snapshot scan terminates at blank row or next section header.
    - Section keywords use whole-word matching so 'Non-consensus' is NOT treated as a consensus block.
    """
    # 1) Whole-word section keyword test + consensus-named sheet boundary test
    wb = openpyxl.Workbook()
    ws_m = wb.active
    ws_m.title = "Model - ACME"
    ws_m["A1"] = "($ MM)"
    ws_m["D1"] = "2025"
    ws_m["E1"] = "2026E"
    ws_m["A2"] = "Non-consensus Adjustments"
    ws_m["A2"].fill = PatternFill(fill_type="solid", fgColor=ms.SEC_REPORT_FILL)
    ws_m["C3"] = "Non-consensus Revenue"
    ws_m["E3"] = 999.0
    ws_m["A5"] = "Street Consensus"
    ws_m["A5"].fill = PatternFill(fill_type="solid", fgColor=ms.SEC_REPORT_FILL)
    ws_m["C6"] = "Revenue"
    ws_m["E6"] = 1000.0

    ws_c = wb.create_sheet("vs Consensus")
    ws_c["A1"] = "Period"
    ws_c["B1"] = "Metric"
    ws_c["C1"] = "House"
    ws_c["D1"] = "Consensus Snapshot"
    ws_c["E1"] = "Diff %"
    ws_c["A2"] = "2026E"
    ws_c["B2"] = "Total Revenue"
    ws_c["C2"] = "='Model - ACME'!E3"
    ws_c["D2"] = 1000.0
    ws_c["E2"] = "=(C2-D2)/ABS(D2)"
    # Row 3 BLANK -> terminates consensus table on vs Consensus!
    ws_c["A4"] = "Internal Note"
    ws_c["D4"] = 555.0
    # Second consensus table terminated immediately by next section header (no blank row)
    ws_c["A6"] = "Period"
    ws_c["B6"] = "Metric"
    ws_c["D6"] = "Street"
    ws_c["A7"] = "2027E"
    ws_c["B7"] = "Total Revenue"
    ws_c["D7"] = 1200.0
    ws_c["A8"] = "Income Statement"
    ws_c["A8"].fill = PatternFill(fill_type="solid", fgColor=ms.SEC_REPORT_FILL)
    ws_c["A9"] = "2027E"
    ws_c["D9"] = 1300.0

    p = tmp_path / "boundaries.xlsx"
    wb.save(p)
    fp = mfp.build_fingerprint(p, ticker="ACME")

    assert mfp._classify_section("Non-consensus") is None
    assert mfp._classify_section("Non-consensus Adjustments") is None
    assert mfp._classify_section("Street Consensus") == "consensus"

    m_snaps = set(fp["sheets"]["Model - ACME"]["semantic_anchors"]["consensus_snapshot_cells"])
    assert m_snaps == {"E6"}
    assert "E3" not in m_snaps

    c_snaps = set(fp["sheets"]["vs Consensus"]["semantic_anchors"]["consensus_snapshot_cells"])
    assert c_snaps == {"D2", "D7"}
    assert "D4" not in c_snaps
    assert "D9" not in c_snaps

    # 2) Candidate-only snapshot set: coordinate E3 was a snapshot in baseline, now repurposed as House in candidate
    wb_base = openpyxl.Workbook()
    ws_b = wb_base.active
    ws_b.title = "Model - ACME"
    ws_b["A1"] = "($ MM)"
    ws_b["D1"] = "2025"
    ws_b["E1"] = "2026E"
    ws_b["A2"] = "Street Consensus"
    ws_b["C3"] = "Revenue"
    ws_b["E3"] = 1000.0
    ws_b["C5"] = "Total Revenue"
    ws_b["D5"] = 900.0
    ws_b["E5"] = "=D5*1.1"
    wb_base.create_sheet("README & Changelog")["A1"] = "Version"
    base_p = tmp_path / "base_snap.xlsx"
    wb_base.save(base_p)
    base_fp = mfp.build_fingerprint(base_p, ticker="ACME")
    assert base_fp["sheets"]["Model - ACME"]["semantic_anchors"]["consensus_snapshot_cells"] == ["E3"]

    wb_cand = openpyxl.load_workbook(base_p, data_only=False)
    ws_cand = wb_cand["Model - ACME"]
    ws_cand["A2"] = "House Drivers"
    ws_cand["C3"] = "Driver Volume"
    ws_cand["E3"] = 1000.0
    ws_cand["E5"] = "=E3*1.2"
    cand_p = tmp_path / "cand_repurposed.xlsx"
    wb_cand.save(cand_p)
    wb_cand.close()

    res = mchk.run_checks(
        candidate_path=cand_p,
        baseline_path=base_p,
        fingerprint=base_fp,
        coord_map={
            "ops": [],
            "touched_cells": {"Model - ACME": ["A2", "C3", "E3", "E5"]},
            "added_period_cols": {},
            "rollover_actual_cols": {},
            "rollover_actual_cells": {},
            "cache_donor_path": str(base_p),
        },
        ticker="ACME",
        mode="update",
    )
    c04_findings = [f for f in res["findings"] if f["check_id"] == "C04"]
    assert c04_findings == []


def test_fill_section_row_inherits_col_or_row_style_and_xml_col_ranges_uncapped() -> None:
    """R5 Item 3:
    - openpyxl fill_section_row inherits column style (falling back to row style) on newly created cells.
    - XML column style range lookup handles wide <col min="1" max="5000"/> without a 2000-column cutoff.
    """
    wb = openpyxl.Workbook()
    ws = wb.active
    ws["A1"] = "($ MM)"
    for idx, label in enumerate(("2025", "2026E", "2027E"), start=3):
        ws.cell(1, idx, label)

    ws.column_dimensions["D"].font = Font(name="Calibri", size=10, italic=True)
    ws.column_dimensions["D"].number_format = "0.0%"
    ws.row_dimensions[3].font = Font(name="Georgia", size=11, bold=True)
    ws.row_dimensions[3].number_format = "#,##0"

    ws["A3"] = "Section Header"
    ws["A3"].fill = PatternFill(fill_type="solid", fgColor=ms.SEC_REPORT_FILL)
    ws["E3"] = "Existing"
    ws["E3"].font = Font(name="Courier New", size=9)
    ws["E3"].number_format = "@"

    ms.fill_section_row(ws, 3, end_col=5, skip_col=1)

    # Newly created cell in col D inherits col D style (col takes precedence over row) + fill
    assert ms.get_cell_fill_rgb(ws["D3"]) == ms.SEC_REPORT_FILL
    assert ws["D3"].font.name == "Calibri" and ws["D3"].font.italic is True
    assert ws["D3"].number_format == "0.0%"

    # Newly created cell in col C (no col style) falls back to row 3 style + fill
    assert ms.get_cell_fill_rgb(ws["C3"]) == ms.SEC_REPORT_FILL
    assert ws["C3"].font.name == "Georgia" and ws["C3"].font.bold is True
    assert ws["C3"].number_format == "#,##0"

    # Existing styled cell E3 preserves its own font/number_format and only updates fill
    assert ms.get_cell_fill_rgb(ws["E3"]) == ms.SEC_REPORT_FILL
    assert ws["E3"].font.name == "Courier New"
    assert ws["E3"].number_format == "@"

    # XML <col min="1" max="5000" style="7"/> works past col 2001 with no c_min + 2000 cap
    sh_xml = etree.fromstring(
        f'<worksheet xmlns="{_SML}"><cols>'
        '<col min="1" max="5000" style="7"/>'
        '<col min="2400" max="2600" style="9"/>'
        "</cols></worksheet>"
    )
    ranges = ms._col_style_ranges_from_sheet_xml(sh_xml)
    assert ms._lookup_col_style_xf(ranges, 2005) == 7
    assert ms._lookup_col_style_xf(ranges, 2500) == 9
    assert ms._lookup_col_style_xf(ranges, 5000) == 7
    assert ms._lookup_col_style_xf(ranges, 5001) is None


def test_fix_view_preserves_frozen_splits_when_no_period_header_found(tmp_path: Path) -> None:
    """R5 Item 4: When no period header row is found on a frozen sheet, fix-view preserves
    the original frozen column/row split and only repositions the viewport scroll cells.
    """
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Summary"
    ws["A1"] = "Key"
    ws["B1"] = "Value"
    ws["C1"] = "Notes"
    ws["A2"] = "Ticker"
    ws["B2"] = "ACME"
    ws["C2"] = "Reference"
    ws.views.sheetView[0].pane = Pane(
        xSplit=3, ySplit=2, topLeftCell="Z99", activePane="bottomRight", state="frozen"
    )
    ws.views.sheetView[0].selection = [Selection(pane="bottomRight", activeCell="Z99", sqref="Z99")]

    in_p = tmp_path / "no_period_in.xlsx"
    out_p = tmp_path / "no_period_out.xlsx"
    wb.save(in_p)

    rep = ms.fix_workbook_view(in_p, out_p)
    v_rep = rep["sheets"]["Summary"]["view"]
    assert v_rep["old_splits"] == [3, 2]
    assert v_rep["new_splits"] == [3, 2]
    assert v_rep["top_left_cell"] == "D3"
    assert v_rep["active_cell"] == "D3"

    wb_out = openpyxl.load_workbook(out_p, data_only=False)
    try:
        ws_out = wb_out["Summary"]
        assert ms.read_freeze_splits(ws_out) == (3, 2)
        assert ws_out.views.sheetView[0].pane.topLeftCell == "D3"
    finally:
        wb_out.close()
