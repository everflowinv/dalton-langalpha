"""Unit tests for modeling P2 step 1: model_basis declaration/resolver, expanded header unit scan,
consensus alignment integration, peer-aware percent magnitude notice, and models schema actuals_through.

Uses synthetic small workbooks and fictional ticker symbols only.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
import sys
from unittest.mock import create_autospec
import zipfile

from lxml import etree
import openpyxl
import pytest

from src.dalton.knowledge.validate import validate_schema

REPO_ROOT = Path(__file__).resolve().parents[3]
MODEL_SCRIPTS_DIR = REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-model" / "scripts"
if str(MODEL_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(MODEL_SCRIPTS_DIR))

import model_basis  # noqa: E402
import model_check  # noqa: E402
import model_consensus  # noqa: E402
import model_edit  # noqa: E402
import model_fingerprint  # noqa: E402
import model_style  # noqa: E402


def _inject_cached_values(xlsx_path: Path, values: dict[str, dict[str, tuple[str | None, str]]]) -> None:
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


def _build_synthetic_model(
    path: Path,
    *,
    ticker: str = "FICTA",
    a1_text: str | None = None,
    extra_header_cells: dict[str, str] | None = None,
    header_row: int = 1,
    rev_q3: float = 1000.0,
    rev_q4: float = 1200.0,
    rev_fy: float = 4500.0,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws = wb.active
    sheet_name = f"Model - {ticker}"
    ws.title = sheet_name
    if a1_text is not None:
        ws["A1"] = a1_text
    if extra_header_cells:
        for coord, text in extra_header_cells.items():
            ws[coord] = text

    ws.cell(header_row, 4, "3Q26")
    ws.cell(header_row, 5, "4Q26E")
    ws.cell(header_row, 6, "2026E")
    ws.cell(header_row, 7, "Notes")

    rev_r = header_row + 1
    ws.cell(rev_r, 1, "Total Revenue")
    ws.cell(rev_r, 4, rev_q3)
    ws.cell(rev_r, 5, f"=D{rev_r}*1.2")
    ws.cell(rev_r, 6, f"=D{rev_r}+E{rev_r}+2300")

    eps_r = header_row + 2
    ws.cell(eps_r, 1, "Diluted EPS (per share)")
    ws.cell(eps_r, 4, 1.00)
    ws.cell(eps_r, 5, f"=D{eps_r}*1.25")
    ws.cell(eps_r, 6, f"=D{eps_r}+E{eps_r}+2.0")

    cl = wb.create_sheet("README & Changelog")
    cl["A1"] = "Version"
    cl["B1"] = "Date"
    cl["C1"] = "Summary"
    cl["A2"] = "v01"
    cl["B2"] = "2026-12-08"
    cl["C2"] = "Initial synthetic model"

    wb.save(path)
    wb.close()
    _inject_cached_values(
        path,
        {
            sheet_name: {
                f"E{rev_r}": (None, str(rev_q4)),
                f"F{rev_r}": (None, str(rev_fy)),
                f"E{eps_r}": (None, "1.25"),
                f"F{eps_r}": (None, "4.25"),
            }
        },
    )
    return path


def test_model_basis_module_uses_stdlib_only() -> None:
    src = (MODEL_SCRIPTS_DIR / "model_basis.py").read_text(encoding="utf-8")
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


def test_missing_a1_unit_unaligned_before_declare_and_aligned_after_declare(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = tmp_path / "ws_ficta"
    model_p = _build_synthetic_model(
        ws / "model" / "FICTA-model-v01.xlsx",
        ticker="FICTA",
        a1_text="FICTA Financial Model",  # no recognizable unit text
    )
    # Seed existing mapping file with unrelated `rows` payload to verify preservation
    mapping_p = ws / "data" / "model_line_mapping_FICTA.json"
    mapping_p.parent.mkdir(parents=True, exist_ok=True)
    mapping_p.write_text(
        json.dumps({"rows": [{"row": 2, "label": "Total Revenue", "concept": "revenue"}]}, indent=2),
        encoding="utf-8",
    )

    consensus_payload = {
        "source_type": "Market Consensus",
        "as_of_date": "2026-12-08",
        "basis": {"currency": "USD", "unit_scale": 1_000_000},
        "items": [
            {"period": "4Q26E", "metric": "Total Revenue", "consensus": 1150.0},
            {"period": "2026E", "metric": "Total Revenue", "consensus": 4400.0},
        ],
    }

    # 1. Before declaration: diff flags model unit missing & suggests model_basis.py show / declare
    rdir_before = ws / "research" / "2026-12-08-before"
    diff_before = model_consensus.compute_consensus_diff(
        model_path=model_p,
        ticker="FICTA",
        research_dir=rdir_before,
        consensus_data=consensus_payload,
    )
    assert diff_before["status"] == "missing_evidence"
    assert diff_before["basis_alignment"]["aligned"] is False
    assert diff_before["basis_alignment"]["checks"]["model_basis"]["status"] == "unknown"
    assert diff_before["unaligned_count"] == 2
    assert any(
        "model_basis.py show" in w and "declare" in w
        for w in diff_before["basis_alignment"]["warnings"]
    )
    for it in diff_before["items"]:
        assert it["status"] == "missing_evidence"
        assert any("model_basis.py show" in w and "declare" in w for w in it["basis_warnings"])

    # 2. CLI `show` prints conclusion + header & recent revenue magnitude evidence
    rc_show = model_basis.main(["show", "--workspace", str(ws), "--ticker", "FICTA", "--model", str(model_p)])
    assert rc_show == 0
    show_out = capsys.readouterr().out
    assert "status: unknown" in show_out
    assert "FICTA Financial Model" in show_out
    assert "3Q26=1,000.00 (10^3)" in show_out
    assert f'--workspace "{ws.resolve()}"' in show_out

    # 3. CLI `declare` writes confirmed declaration while preserving `rows`
    rc_decl = model_basis.main(
        [
            "declare",
            "--workspace",
            str(ws),
            "--ticker",
            "FICTA",
            "--sheet",
            "Model - FICTA",
            "--currency",
            "USD",
            "--unit-scale",
            "1000000",
            "--percent-storage",
            "fraction",
            "--evidence",
            "3Q26 revenue 1,000 matches USD millions",
        ]
    )
    assert rc_decl == 0
    _ = capsys.readouterr()

    saved_doc = json.loads(mapping_p.read_text(encoding="utf-8"))
    assert saved_doc["rows"] == [{"row": 2, "label": "Total Revenue", "concept": "revenue"}]
    sheet_decl = saved_doc["model_basis"]["sheets"]["Model - FICTA"]
    assert sheet_decl["currency"] == "USD"
    assert sheet_decl["unit_scale"] == 1_000_000
    assert sheet_decl["status"] == "confirmed"
    assert sheet_decl["confirmed_by"] == "declared"
    assert saved_doc["model_basis"]["percent_storage"] == "fraction"

    # 4. After declaration: both diff and write-snapshot align cleanly and produce normal diff table
    rdir_after = ws / "research" / "2026-12-08-after"
    diff_after = model_consensus.compute_consensus_diff(
        model_path=model_p,
        ticker="FICTA",
        research_dir=rdir_after,
        consensus_data=consensus_payload,
    )
    assert diff_after["status"] == "ok"
    assert diff_after["basis_alignment"]["aligned"] is True
    assert diff_after["basis_alignment"]["checks"]["model_basis"]["status"] == "declared"
    assert diff_after["unaligned_count"] == 0
    by_p = {it["period"]: it for it in diff_after["items"]}
    assert by_p["4Q26E"]["house"] == pytest.approx(1200.0)
    assert by_p["4Q26E"]["consensus"] == pytest.approx(1150.0)
    assert by_p["4Q26E"]["diff_pct"] == pytest.approx((1200.0 - 1150.0) / 1150.0)
    assert by_p["2026E"]["diff_pct"] == pytest.approx((4500.0 - 4400.0) / 4400.0)

    md_text = (rdir_after / "model_dump" / "consensus-diff.md").read_text(encoding="utf-8")
    assert "Basis alignment**: ALIGNED" in md_text
    assert "4Q26E" in md_text and "2026E" in md_text

    # write-snapshot shares the exact same resolver & alignment
    snap_res = model_consensus.write_consensus_snapshot(
        model_path=model_p,
        consensus_data=consensus_payload,
        ticker="FICTA",
        skip_recalc=True,
    )
    assert snap_res["written_count"] == 2
    wb_snap = openpyxl.load_workbook(model_p, data_only=False)
    try:
        ws_snap = wb_snap["vs Consensus"]
        # Diff formula cell E2 populated (not left blank as unaligned)
        assert isinstance(ws_snap["E2"].value, str) and ws_snap["E2"].value.startswith("=")
    finally:
        wb_snap.close()


def test_declaration_vs_header_conflict_returns_conflict_with_both_sides(tmp_path: Path) -> None:
    ws = tmp_path / "ws_fictb"
    model_p = _build_synthetic_model(
        ws / "model" / "FICTB-model-v01.xlsx",
        ticker="FICTB",
        a1_text="FICTB (RMB '000)",
    )
    model_basis.declare_model_basis(
        workspace_dir=ws,
        ticker="FICTB",
        sheet="Model - FICTB",
        currency="USD",
        unit_scale=1_000_000,
    )
    fp = model_fingerprint.build_fingerprint(model_p, ticker="FICTB")
    resolved = model_basis.resolve_model_basis(ws, "FICTB", "Model - FICTB", fp)
    assert resolved["status"] == "conflict"
    assert resolved["currency"] is None
    assert resolved["unit_scale"] is None
    # Both declared side and header side must appear in detail
    assert "USD" in resolved["detail"] and "1000000" in resolved["detail"]
    assert "CNY" in resolved["detail"] and "1000" in resolved["detail"]

    rdir = ws / "research" / "2026-12-08-conflict"
    diff_res = model_consensus.compute_consensus_diff(
        model_path=model_p,
        ticker="FICTB",
        research_dir=rdir,
        consensus_data={
            "source_type": "Market Consensus",
            "as_of_date": "2026-12-08",
            "basis": {"currency": "USD", "unit_scale": 1_000_000},
            "items": [{"period": "4Q26E", "metric": "Total Revenue", "consensus": 1200.0}],
        },
    )
    assert diff_res["status"] == "missing_evidence"
    assert diff_res["basis_alignment"]["aligned"] is False
    assert diff_res["basis_alignment"]["checks"]["model_basis"]["status"] == "conflict"
    assert diff_res["unaligned_count"] == 1
    item_warns = diff_res["items"][0]["basis_warnings"]
    assert any("USD" in w and "CNY" in w and "model_basis.py show" in w for w in item_warns)


def test_existing_a1_unit_header_behavior_unchanged(tmp_path: Path) -> None:
    ws = tmp_path / "ws_acme"
    model_p = _build_synthetic_model(
        ws / "model" / "ACME-model-v01.xlsx",
        ticker="ACME",
        a1_text="USD MM (FY ends Dec)",
    )
    fp = model_fingerprint.build_fingerprint(model_p, ticker="ACME")
    resolved = model_basis.resolve_model_basis(ws, "ACME", "Model - ACME", fp)
    assert resolved["status"] == "header"
    assert resolved["currency"] == "USD"
    assert resolved["unit_scale"] == 1_000_000
    assert resolved["fiscal_year_end_month"] == 12

    rdir = ws / "research" / "2026-12-08-a1"
    diff_res = model_consensus.compute_consensus_diff(
        model_path=model_p,
        ticker="ACME",
        research_dir=rdir,
        consensus_data={
            "source_type": "Market Consensus",
            "as_of_date": "2026-12-08",
            "basis": {"currency": "USD", "unit_scale": 1},
            "items": [{"period": "4Q26E", "metric": "Total Revenue", "consensus": 1_200_000_000.0}],
        },
    )
    assert diff_res["status"] == "ok"
    assert diff_res["basis_alignment"]["aligned"] is True
    assert diff_res["basis_alignment"]["checks"]["model_basis"]["status"] == "header"
    assert diff_res["items"][0]["diff_pct"] == pytest.approx(0.0)


def test_header_unit_in_b2_recognized_by_fingerprint_and_consensus(tmp_path: Path) -> None:
    ws = tmp_path / "ws_fictc"
    model_p = _build_synthetic_model(
        ws / "model" / "FICTC-model-v01.xlsx",
        ticker="FICTC",
        a1_text="FICTC Summary Model",  # note: "Summary" must NOT falsely match "mm"
        extra_header_cells={"B2": "($ in millions, except per share data)"},
        header_row=3,
    )
    fp = model_fingerprint.build_fingerprint(model_p, ticker="FICTC")
    p_axis = fp["sheets"]["Model - FICTC"]["period_axis"]
    assert p_axis["unit_text"] == "($ in millions, except per share data)"
    assert p_axis["unit_text_cell"] == "B2"
    assert p_axis["unit_scale_parsed"] == 1e6
    assert p_axis["unit_scale_explicit"] is True

    resolved = model_basis.resolve_model_basis(ws, "FICTC", "Model - FICTC", fp)
    assert resolved["status"] == "header"
    assert resolved["currency"] == "USD"
    assert resolved["unit_scale"] == 1_000_000

    rdir = ws / "research" / "2026-12-08-b2"
    diff_res = model_consensus.compute_consensus_diff(
        model_path=model_p,
        ticker="FICTC",
        research_dir=rdir,
        consensus_data={
            "source_type": "Market Consensus",
            "as_of_date": "2026-12-08",
            "basis": {"currency": "USD", "unit_scale": 1_000_000},
            "items": [{"period": "4Q26E", "metric": "Total Revenue", "consensus": 1200.0}],
        },
    )
    assert diff_res["status"] == "ok"
    assert diff_res["basis_alignment"]["aligned"] is True
    assert diff_res["items"][0]["diff_pct"] == pytest.approx(0.0)


def test_percent_magnitude_notice_hits_and_avoids_false_positive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        model_edit, "find_gridcraft_cli", create_autospec(model_edit.find_gridcraft_cli, return_value=None)
    )
    ws = tmp_path / "ws_pct"
    base = ws / "model" / "QPIX-model-v01.xlsx"
    cand = ws / "model" / "QPIX-model-v02.xlsx"
    base.parent.mkdir(parents=True, exist_ok=True)

    def _make_pct_wb(path: Path, *, margin_g: float, hyper_g: float) -> None:
        wb = openpyxl.Workbook()
        ws_m = wb.active
        ws_m.title = "Model - QPIX"
        ws_m["A1"] = "USD MM (FY ends Dec)"
        ws_m["E1"] = "2Q26"
        ws_m["F1"] = "3Q26"
        ws_m["G1"] = "4Q26E"

        # Row 2: normal fraction margin row (<1 in prior periods) -> writing 12.5 (>1.5) MUST trigger advisory notice
        ws_m["A2"] = "Operating Margin"
        ws_m["E2"] = 0.11
        ws_m["E2"].number_format = "0.0%"
        ws_m["F2"] = 0.12
        ws_m["F2"].number_format = "0.0%"
        ws_m["G2"] = margin_g
        model_style.apply_cell_style(ws_m["G2"], "driver_assumption", is_percent=True)

        # Row 3: genuine >100% YoY growth row (peers >= 1) -> writing 1.8 (>1.5) MUST NOT false-alarm
        ws_m["A3"] = "Hyper Growth YoY"
        ws_m["E3"] = 2.4
        ws_m["E3"].number_format = "0.0%"
        ws_m["F3"] = 1.9
        ws_m["F3"].number_format = "0.0%"
        ws_m["G3"] = hyper_g
        model_style.apply_cell_style(ws_m["G3"], "driver_assumption", is_percent=True)

        cl = wb.create_sheet("README & Changelog")
        cl["A1"] = "Version"
        cl["A2"] = "v01"
        if path == cand:
            cl["A3"] = "v02"
        wb.save(path)
        wb.close()

    _make_pct_wb(base, margin_g=0.125, hyper_g=1.7)
    _make_pct_wb(cand, margin_g=12.5, hyper_g=1.8)

    res = model_check.run_checks(
        candidate_path=cand,
        baseline_path=base,
        coord_map={"ops": [], "touched_cells": {"Model - QPIX": ["G2", "G3"]}},
        ticker="QPIX",
        mode="update",
    )
    # Never actionable (advisory only, never blocks delivery)
    pct_actionable = [
        f
        for f in res["findings"]
        if f["severity_class"] == "actionable" and f.get("cell") in ("G2", "G3")
    ]
    assert pct_actionable == []

    pct_notices = [n for n in res["optional_notices"] if "请核对单位：" in n]
    assert len(pct_notices) == 1
    assert "Model - QPIX!G2" in pct_notices[0]
    assert not any("Model - QPIX!G3" in n for n in pct_notices)


def test_models_schema_accepts_with_and_without_actuals_through() -> None:
    legacy_doc = {
        "schema_version": 1,
        "current": "v1",
        "versions": [
            {
                "id": "v1",
                "path": "model/FICTA-model-v01.xlsx",
                "created_at": "2026-12-08T10:00:00Z",
                "reason": "Initial model",
                "recalculated": True,
            }
        ],
    }
    assert validate_schema("models", legacy_doc) == []

    with_actuals_doc = {
        "schema_version": 1,
        "current": "v2",
        "versions": [
            legacy_doc["versions"][0],
            {
                "id": "v2",
                "path": "model/FICTA-model-v02.xlsx",
                "created_at": "2026-12-08T12:00:00Z",
                "reason": "Roll forward 3Q26 actuals",
                "recalculated": True,
                "actuals_through": {
                    "period": "3Q26",
                    "period_end": "2026-09-30",
                    "source": "3Q26 earnings filing",
                },
            },
        ],
    }
    assert validate_schema("models", with_actuals_doc) == []

    # Invalid extra key inside actuals_through is rejected
    bad_doc = {
        "schema_version": 1,
        "versions": [
            {
                "id": "v3",
                "path": "model/FICTA-model-v03.xlsx",
                "created_at": "2026-12-08T12:00:00Z",
                "reason": "Bad actuals_through",
                "actuals_through": {
                    "period": "3Q26",
                    "unexpected_field": "nope",
                },
            }
        ],
    }
    assert len(validate_schema("models", bad_doc)) > 0


# ---------------------------------------------------------------------------
# Round 2 review fixes: unit/currency parsing table, A1/header-row scan guard,
# FY-end conflict, strict declare, overall unconfirmed status, currency aliases,
# case-insensitive sheet reuse & show --workspace hint.
# ---------------------------------------------------------------------------

_UNIT_PARSE_MATRIX: list[tuple[str, float | None, str | None]] = [
    # Concatenated currency + scale forms
    ("USDmm", 1e6, "USD"),
    ("RMBmm", 1e6, "CNY"),
    ("HKDmm", 1e6, "HKD"),
    ("CNYmm", 1e6, "CNY"),
    ("EURmm", 1e6, "EUR"),
    ("USDm", 1e6, "USD"),
    ("HKDm", 1e6, "HKD"),
    ("RMBm", 1e6, "CNY"),
    ("USDbn", 1e9, "USD"),
    ("US$bn", 1e9, "USD"),
    ("USDk", 1e3, "USD"),
    # HKD spaced/concatenated forms and Chinese prefix adjacent to currency+scale
    ("HK $ in millions", 1e6, "HKD"),
    ("HK$ in millions", 1e6, "HKD"),
    ("HK $m", 1e6, "HKD"),
    ("单位RMBm", 1e6, "CNY"),
    ("单位：RMBm", 1e6, "CNY"),
    # Legacy forms with non-trailing parens / preposition abbreviations
    ("figures in k", 1e3, None),
    ("(in m) except per share", 1e6, None),
    ("in b) FY24", 1e9, None),
    # Standard forms
    ("USD MM (FY ends Dec)", 1e6, "USD"),
    ("人民币百万元", 1e6, "CNY"),
    ("RMB '000", 1e3, "CNY"),
    ("(in thousands)", 1e3, None),
    ("$ in Millions except per share", 1e6, "USD"),
    ("USD", 1.0, "USD"),
    # False-positive guard (must NOT parse as million or currency)
    ("Summary", None, None),
]


@pytest.mark.parametrize(("text", "expected_scale", "expected_ccy"), _UNIT_PARSE_MATRIX)
def test_unit_and_currency_parse_matrix(
    tmp_path: Path,
    text: str,
    expected_scale: float | None,
    expected_ccy: str | None,
) -> None:
    scale, explicit = model_basis.parse_unit_scale(None, text)
    assert explicit is True
    assert scale == expected_scale
    assert model_basis.parse_currency(text) == expected_ccy

    fp = {
        "sheets": {
            "Model - T": {
                "period_axis": {
                    "unit_text": text,
                    "unit_scale_parsed": scale,
                    "fiscal_year_end_month": 12,
                    "fiscal_year_end_explicit": False,
                }
            }
        }
    }
    res = model_basis.resolve_model_basis(tmp_path, "T", "Model - T", fp)
    if expected_scale is not None:
        assert res["status"] == "header"
        assert res["unit_scale"] == expected_scale
        assert res["currency"] == expected_ccy
    else:
        assert res["status"] == "unknown"
        assert res["unit_scale"] is None
        assert res["currency"] is None


def test_header_scan_keeps_parseable_a1_and_skips_data_rows(tmp_path: Path) -> None:
    ws = tmp_path / "ws_scan"

    # 1. Parseable bare-currency A1 ("USD") MUST NOT be overridden by B2 ("($ in millions)")
    m_a1 = _build_synthetic_model(
        ws / "model" / "FICTD-model-v01.xlsx",
        ticker="FICTD",
        a1_text="USD",
        extra_header_cells={"B2": "($ in millions)"},
        header_row=3,
    )
    fp_a1 = model_fingerprint.build_fingerprint(m_a1, ticker="FICTD")
    ax_a1 = fp_a1["sheets"]["Model - FICTD"]["period_axis"]
    assert ax_a1["unit_text"] == "USD"
    assert ax_a1["unit_text_cell"] == "A1"
    assert ax_a1["unit_scale_parsed"] == 1.0

    # 2. Unparseable A1 ("Financial Model"), B1="USD", B2="Amounts in millions", periods on row 3 -> USD millions
    m_pref = _build_synthetic_model(
        ws / "model" / "FICTE-model-v01.xlsx",
        ticker="FICTE",
        a1_text="Financial Model",
        extra_header_cells={"B1": "USD", "B2": "Amounts in millions"},
        header_row=3,
    )
    fp_pref = model_fingerprint.build_fingerprint(m_pref, ticker="FICTE")
    ax_pref = fp_pref["sheets"]["Model - FICTE"]["period_axis"]
    assert ax_pref["unit_text"] == "Amounts in millions"
    assert ax_pref["unit_text_cell"] == "B2"
    assert ax_pref["unit_scale_parsed"] == 1e6
    assert ax_pref["header_currency"] == "USD"
    res_pref = model_basis.resolve_model_basis(ws, "FICTE", "Model - FICTE", fp_pref)
    assert res_pref["status"] == "header"
    assert res_pref["currency"] == "USD"
    assert res_pref["unit_scale"] == 1_000_000

    # 3. Unparseable A1 with header_row=1: data row 2 carrying "(USD MM)" in label MUST NOT be scanned
    m_data = ws / "model" / "FICTF-model-v01.xlsx"
    m_data.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws_l = wb.active
    ws_l.title = "Model - FICTF"
    ws_l["A1"] = "FICTF Model"
    ws_l["D1"] = "3Q26"
    ws_l["E1"] = "4Q26E"
    ws_l["A2"] = "Total Revenue (USD MM)"
    ws_l["D2"] = 1000.0
    ws_l["E2"] = 1200.0
    wb.save(m_data)
    wb.close()

    fp_data = model_fingerprint.build_fingerprint(m_data, ticker="FICTF")
    ax_data = fp_data["sheets"]["Model - FICTF"]["period_axis"]
    assert ax_data["unit_scale_parsed"] is None
    assert ax_data["unit_text_cell"] is None
    resolved_data = model_basis.resolve_model_basis(ws, "FICTF", "Model - FICTF", fp_data)
    assert resolved_data["status"] == "unknown"


def test_fiscal_year_end_month_conflict_detected_and_blocks_relative_periods(tmp_path: Path) -> None:
    ws = tmp_path / "ws_fy"
    model_p = _build_synthetic_model(
        ws / "model" / "FICTG-model-v01.xlsx",
        ticker="FICTG",
        a1_text="USD MM (FY ends Dec)",
    )
    # Seed an existing vs Consensus row for 4Q26E so we verify conflict does NOT touch it via relative `0q`
    wb_seed = openpyxl.load_workbook(model_p, data_only=False)
    try:
        ws_c = wb_seed.create_sheet("vs Consensus")
        for col_i, hdr in enumerate(
            ["Period", "Metric", "House", "Consensus Snapshot", "Diff %", "Source Type", "As-Of Date", "Rationale"],
            start=1,
        ):
            ws_c.cell(1, col_i, hdr)
        ws_c["A2"] = "4Q26E"
        ws_c["B2"] = "Total Revenue"
        ws_c["C2"] = "='Model - FICTG'!E2"
        ws_c["D2"] = 1111.0
        ws_c["E2"] = "=(C2-D2)/ABS(D2)"
        wb_seed.save(model_p)
    finally:
        wb_seed.close()

    model_basis.declare_model_basis(
        workspace_dir=ws,
        ticker="FICTG",
        sheet="Model - FICTG",
        currency="USD",
        unit_scale=1_000_000,
        fiscal_year_end_month=3,
    )
    fp = model_fingerprint.build_fingerprint(model_p, ticker="FICTG")
    resolved = model_basis.resolve_model_basis(ws, "FICTG", "Model - FICTG", fp)
    assert resolved["status"] == "conflict"
    assert "3" in resolved["detail"] and "12" in resolved["detail"]

    # 1. diff under FY conflict: relative periods (even with period_end / endDate) stay unmapped & missing_evidence,
    #    while absolute period keeps its label.
    rdir_c = ws / "research" / "2026-12-08-fy-conflict"
    diff_c = model_consensus.compute_consensus_diff(
        model_path=model_p,
        ticker="FICTG",
        research_dir=rdir_c,
        consensus_data={
            "source_type": "Market Consensus",
            "as_of_date": "2026-12-08",
            "basis": {"currency": "USD", "unit_scale": 1_000_000},
            "items": [
                {"period": "0q", "period_end": "2026-12-31", "metric": "Total Revenue", "consensus": 1250.0},
                {"period": "+1q", "endDate": "2027-03-31", "metric": "Total Revenue", "consensus": 1300.0},
                {"period": "4Q26E", "metric": "Total Revenue", "consensus": 1200.0},
            ],
        },
    )
    assert diff_c["status"] == "missing_evidence"
    assert diff_c["basis_alignment"]["aligned"] is False
    periods_out = [it["period"] for it in diff_c["items"]]
    assert periods_out == ["0q", "+1q", "4Q26E"]
    for rel_it in diff_c["items"][:2]:
        assert rel_it["status"] == "missing_evidence"
        assert rel_it["house"] is None
        assert any("conflict" in w for w in rel_it["basis_warnings"])

    # 2. write-snapshot under FY conflict with ONLY relative period: does NOT update 4Q26E or append 0q
    sha_before = model_fingerprint.file_sha256(model_p)
    snap_rel_only = model_consensus.write_consensus_snapshot(
        model_path=model_p,
        ticker="FICTG",
        consensus_data={
            "source_type": "Market Consensus",
            "as_of_date": "2026-12-08",
            "basis": {"currency": "USD", "unit_scale": 1_000_000},
            "items": [
                {"period": "0q", "period_end": "2026-12-31", "metric": "Total Revenue", "consensus": 9999.0},
            ],
        },
        skip_recalc=True,
    )
    assert snap_rel_only["status"] == "missing_evidence"
    assert snap_rel_only["written_count"] == 0
    assert len(snap_rel_only.get("skipped_items") or []) == 1
    assert snap_rel_only["skipped_items"][0]["period"] == "0q"
    assert model_fingerprint.file_sha256(model_p) == sha_before
    wb_after = openpyxl.load_workbook(model_p, data_only=False)
    try:
        ws_c_after = wb_after["vs Consensus"]
        assert ws_c_after["D2"].value == 1111.0
        assert ws_c_after.max_row == 2
    finally:
        wb_after.close()

    # 3. Non-explicit header FY end does NOT conflict with declared fiscal_year_end_month
    model_no_fy = _build_synthetic_model(
        ws / "model" / "FICTG-model-v02.xlsx",
        ticker="FICTG",
        a1_text="USD MM",
    )
    fp_no_fy = model_fingerprint.build_fingerprint(model_no_fy, ticker="FICTG")
    resolved_ok = model_basis.resolve_model_basis(ws, "FICTG", "Model - FICTG", fp_no_fy)
    assert resolved_ok["status"] == "declared"
    assert resolved_ok["fiscal_year_end_month"] == 3


def test_declare_refuses_corrupt_or_unreadable_mapping_file(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "ws_corrupt"
    mpath = ws / "data" / "model_line_mapping_FICTH.json"
    mpath.parent.mkdir(parents=True, exist_ok=True)
    raw_corrupt = "{broken json"
    mpath.write_text(raw_corrupt, encoding="utf-8")

    rc = model_basis.main(
        [
            "declare",
            "--workspace",
            str(ws),
            "--ticker",
            "FICTH",
            "--sheet",
            "Model - FICTH",
            "--currency",
            "USD",
            "--unit-scale",
            "1000000",
        ]
    )
    assert rc != 0
    err_out = capsys.readouterr().err
    assert "JSON" in err_out or "原文件未修改" in err_out
    assert mpath.read_text(encoding="utf-8") == raw_corrupt

    # Unreadable file (OSError) also exits non-zero without touching the file
    mpath_ro = ws / "data" / "model_line_mapping_FICTI.json"
    mpath_ro.write_text('{"rows": []}\n', encoding="utf-8")
    orig_read_text = Path.read_text
    fake_read_text = create_autospec(Path.read_text)

    def _fail_on_target(self_path: Path, *args: object, **kwargs: object) -> str:
        if self_path.resolve() == mpath_ro.resolve():
            raise OSError("permission denied")
        return orig_read_text(self_path, *args, **kwargs)

    fake_read_text.side_effect = _fail_on_target
    monkeypatch.setattr(Path, "read_text", fake_read_text)
    rc_ro = model_basis.main(
        [
            "declare",
            "--workspace",
            str(ws),
            "--ticker",
            "FICTI",
            "--sheet",
            "Model - FICTI",
            "--currency",
            "USD",
            "--unit-scale",
            "1000000",
        ]
    )
    assert rc_ro != 0
    err_ro = capsys.readouterr().err
    assert "无法读取" in err_ro
    monkeypatch.undo()
    assert mpath_ro.read_text(encoding="utf-8") == '{"rows": []}\n'


def test_unknown_basis_marks_overall_diff_unaligned_while_preserving_item_results(tmp_path: Path) -> None:
    ws = tmp_path / "ws_eps_unk"
    model_p = _build_synthetic_model(
        ws / "model" / "FICTJ-model-v01.xlsx",
        ticker="FICTJ",
        a1_text="FICTJ Financial Model",  # unknown unit/currency
    )
    rdir = ws / "research" / "2026-12-08-eps-unk"
    diff_res = model_consensus.compute_consensus_diff(
        model_path=model_p,
        ticker="FICTJ",
        research_dir=rdir,
        consensus_data={
            "source_type": "Market Consensus",
            "as_of_date": "2026-12-08",
            "items": [
                {
                    "period": "4Q26E",
                    "metric": "Diluted EPS",
                    "consensus": 1.20,
                    "eps_type": "diluted",
                    "share_basis": "ordinary",
                }
            ],
        },
    )
    # Overall status MUST NOT be ALIGNED / ok when model basis is unknown
    assert diff_res["status"] == "missing_evidence"
    assert diff_res["basis_alignment"]["aligned"] is False
    assert diff_res["basis_alignment"]["checks"]["model_basis"]["status"] == "unknown"
    md_text = (rdir / "model_dump" / "consensus-diff.md").read_text(encoding="utf-8")
    assert "Basis alignment**: ALIGNED" not in md_text
    assert "UNALIGNED (missing_evidence)" in md_text
    # Per-item EPS comparison result is still preserved
    assert len(diff_res["items"]) == 1
    assert diff_res["items"][0]["house"] == pytest.approx(1.25)
    assert diff_res["items"][0]["consensus"] == pytest.approx(1.20)
    assert diff_res["items"][0]["diff_pct"] == pytest.approx((1.25 - 1.20) / 1.20)


def test_currency_alias_normalization_across_declare_conflict_snapshot_and_diff(tmp_path: Path) -> None:
    assert model_basis.normalize_currency("RMB") == "CNY"
    assert model_basis.normalize_currency("CNY") == "CNY"
    assert model_basis.normalize_currency("人民币") == "CNY"
    assert model_basis.normalize_currency("港元") == "HKD"
    assert model_basis.normalize_currency("港币") == "HKD"
    assert model_basis.normalize_currency("HK$") == "HKD"
    assert model_basis.normalize_currency("US$") == "USD"
    assert model_basis.normalize_currency("美元") == "USD"

    ws = tmp_path / "ws_ccy"
    model_p = _build_synthetic_model(
        ws / "model" / "FICTK-model-v01.xlsx",
        ticker="FICTK",
        a1_text="FICTK (RMB MM)",
    )
    # Declare with alias "人民币" -> stored canonically as "CNY", agrees with header "RMB MM" (no conflict)
    decl_res = model_basis.declare_model_basis(
        workspace_dir=ws,
        ticker="FICTK",
        sheet="Model - FICTK",
        currency="人民币",
        unit_scale=1_000_000,
    )
    assert decl_res["model_basis"]["sheets"]["Model - FICTK"]["currency"] == "CNY"

    fp = model_fingerprint.build_fingerprint(model_p, ticker="FICTK")
    resolved = model_basis.resolve_model_basis(ws, "FICTK", "Model - FICTK", fp)
    assert resolved["status"] == "declared"
    assert resolved["currency"] == "CNY"

    # Both diff and write-snapshot treat consensus currency alias ("RMB" / "人民币") as aligned with "CNY"
    cons_payload = {
        "source_type": "Market Consensus",
        "as_of_date": "2026-12-08",
        "basis": {"currency": "RMB", "unit_scale": 1_000_000},
        "items": [
            {"period": "4Q26E", "metric": "Total Revenue", "consensus": 1200.0},
            {"period": "2026E", "metric": "Total Revenue", "consensus": 4500.0, "currency": "人民币"},
        ],
    }
    rdir = ws / "research" / "2026-12-08-ccy"
    diff_res = model_consensus.compute_consensus_diff(
        model_path=model_p,
        ticker="FICTK",
        research_dir=rdir,
        consensus_data=cons_payload,
    )
    assert diff_res["status"] == "ok"
    assert diff_res["basis_alignment"]["aligned"] is True
    assert diff_res["unaligned_count"] == 0

    snap_res = model_consensus.write_consensus_snapshot(
        model_path=model_p,
        consensus_data=cons_payload,
        ticker="FICTK",
        skip_recalc=True,
    )
    assert snap_res["written_count"] == 2
    wb = openpyxl.load_workbook(model_p, data_only=False)
    try:
        ws_c = wb["vs Consensus"]
        assert isinstance(ws_c["E2"].value, str) and ws_c["E2"].value.startswith("=")
        assert isinstance(ws_c["E3"].value, str) and ws_c["E3"].value.startswith("=")
    finally:
        wb.close()


def test_declare_sheet_case_insensitive_reuses_existing_key_and_percent_storage_normalization(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws_ci"
    model_basis.declare_model_basis(
        workspace_dir=ws,
        ticker="FICTL",
        sheet="Model - FICTL",
        currency="USD",
        unit_scale=1_000,
        percent_storage="points",
    )
    res2 = model_basis.declare_model_basis(
        workspace_dir=ws,
        ticker="FICTL",
        sheet="model - fictl",
        currency="US$",
        unit_scale=1_000_000,
        percent_storage="fraction",
    )
    assert res2["sheet"] == "Model - FICTL"
    mpath = ws / "data" / "model_line_mapping_FICTL.json"
    doc = json.loads(mpath.read_text(encoding="utf-8"))
    sheets = doc["model_basis"]["sheets"]
    assert list(sheets.keys()) == ["Model - FICTL"]
    assert sheets["Model - FICTL"]["currency"] == "USD"
    assert sheets["Model - FICTL"]["unit_scale"] == 1_000_000
    assert doc["model_basis"]["percent_storage"] == "fraction"

    # Legacy `decimal` stored in an existing declaration resolves as `fraction`
    doc["model_basis"]["percent_storage"] = "decimal"
    mpath.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    resolved_legacy = model_basis.resolve_model_basis(ws, "FICTL", "Model - FICTL", {})
    assert resolved_legacy["status"] == "declared"
    assert resolved_legacy["percent_storage"] == "fraction"


def test_unit_conflict_with_agreeing_fiscal_year_keeps_relative_period_mapping(tmp_path: Path) -> None:
    ws = tmp_path / "ws_unit_conflict"
    model_p = _build_synthetic_model(
        ws / "model" / "FICTH-model-v01.xlsx",
        ticker="FICTH",
        a1_text="USD MM (FY ends Dec)",
    )
    model_basis.declare_model_basis(
        workspace_dir=ws,
        ticker="FICTH",
        sheet="Model - FICTH",
        currency="USD",
        unit_scale=1_000,
        fiscal_year_end_month=12,
    )
    fp = model_fingerprint.build_fingerprint(model_p, ticker="FICTH")
    resolved = model_basis.resolve_model_basis(ws, "FICTH", "Model - FICTH", fp)
    assert resolved["status"] == "conflict"
    assert resolved["fiscal_year_end_month"] == 12

    diff = model_consensus.compute_consensus_diff(
        model_path=model_p,
        ticker="FICTH",
        research_dir=ws / "research" / "2026-12-08-unit-conflict",
        consensus_data={
            "source_type": "Market Consensus",
            "as_of_date": "2026-12-08",
            "basis": {"currency": "USD", "unit_scale": 1_000_000},
            "items": [{"period": "0q", "period_end": "2026-12-31", "metric": "Total Revenue", "consensus": 1250.0}],
        },
    )
    # The unit conflict still keeps the comparison unaligned, but the period itself resolves.
    assert diff["basis_alignment"]["aligned"] is False
    assert diff["items"][0]["period"] == "4Q26E"
