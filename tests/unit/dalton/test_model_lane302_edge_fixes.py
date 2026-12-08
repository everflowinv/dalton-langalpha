"""Targeted unit tests for lane 302 modeling continuation edge fixes (r1 + r2 review fixes):
1. Second-engine gridcraft retry & fullCalcOnLoad clear bound strictly to explicit new builds with
   LibreOffice success evidence; existing models (incl. empty-cache workbooks) stay unchanged;
   honest checked=0 reporting.
2. Same-hash baseline treated as no-baseline; same-hash fingerprint + string --baseline fallback.
3. Structured estimate-table consensus parsing without guessing unit_scale, relative period without
   period_end, or EPS dilution; non-Dec FY parity between write-snapshot and diff; plural
   field_status error -> source_error wording.
4. Single-company extraction active ONLY on explicit --extract-single <TARGET>; target/shared
   sheet deletions still trigger C01 actionable while non-target deletions summarize into 1 C14.
5. Sanity-check §3 judgment-retention examples & skill doc guidance.
"""

from __future__ import annotations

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
MODEL_SCRIPTS_DIR = REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-model" / "scripts"
if str(MODEL_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(MODEL_SCRIPTS_DIR))

import model_check  # noqa: E402
import model_consensus  # noqa: E402
import model_edit  # noqa: E402
import model_fingerprint  # noqa: E402
import model_xlsx_hooks  # noqa: E402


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


def _has_full_calc_on_load(xlsx_path: Path) -> bool:
    sml = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    with zipfile.ZipFile(xlsx_path, "r") as zf:
        wb_root = etree.fromstring(zf.read("xl/workbook.xml"), parser)
    calc = wb_root.find(f"{{{sml}}}calcPr")
    return calc is not None and calc.get("fullCalcOnLoad") in ("1", "true", "True")


def _build_simple_model(
    path: Path,
    *,
    ticker: str = "ACME",
    error_cell: bool = False,
    fy_end_label: str = "Dec",
    q_col_label: str = "4Q26E",
    y_col_label: str = "2026E",
    inject_caches: bool = True,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = f"Model - {ticker}"
    ws["A1"] = f"USD MM (FY ends {fy_end_label})"
    ws["D1"] = "3Q26"
    ws["E1"] = q_col_label
    ws["F1"] = y_col_label
    ws["G1"] = "Notes"

    ws["A2"] = "Total Revenue"
    ws["D2"] = 1000.0
    ws["E2"] = "=D2*1.2"
    ws["F2"] = "=D2+E2+2300"

    ws["A3"] = "Diluted EPS (per share)"
    ws["D3"] = 1.00
    ws["E3"] = "=1/0" if error_cell else "=D3*1.25"
    ws["F3"] = "=D3+E3+2.0"

    ws["A4"] = "Basic EPS (per share)"
    ws["D4"] = 1.05
    ws["E4"] = "=D4*1.2"
    ws["F4"] = "=D4+E4+2.1"

    cl = wb.create_sheet("README & Changelog")
    cl["A1"] = "Version"
    cl["B1"] = "Date"
    cl["C1"] = "Summary"
    cl["A2"] = "v01"
    cl["B2"] = "2026-12-08"
    cl["C2"] = "Initial build"

    wb.save(path)
    wb.close()
    if inject_caches:
        _inject_cached_values(
            path,
            {
                f"Model - {ticker}": {
                    "E2": (None, "1200.0"),
                    "F2": (None, "4500.0"),
                    "E3": ("e", "#DIV/0!") if error_cell else (None, "1.25"),
                    "F3": (None, "4.25"),
                    "E4": (None, "1.26"),
                    "F4": (None, "4.41"),
                }
            },
        )
    return path


# ---------------------------------------------------------------------------
# 1. Second-engine gridcraft retry bound to explicit new build + LO evidence
# ---------------------------------------------------------------------------


def test_gridcraft_retry_bound_to_explicit_new_build_and_lo_success_and_keeps_empty_existing_unchanged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "ws"
    rdir = ws / "research" / "2026-12-08-model-ACME"
    cand = _build_simple_model(ws / "model" / "ACME-model-v01.xlsx", ticker="ACME")
    assert _has_full_calc_on_load(cand) is True

    observed_fcol_flags: list[bool] = []
    fake_run = create_autospec(subprocess.run, spec_set=True)

    def _run_realistic_gridcraft(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        checked_xlsx = Path(cmd[2])
        has_fcol = _has_full_calc_on_load(checked_xlsx)
        observed_fcol_flags.append(has_fcol)
        if has_fcol:
            calc_obj = {
                "formulaCells": 6,
                "checked": 0,
                "matched": 0,
                "mismatched": 0,
                "noOracle": 6,
                "mismatches": [],
            }
        else:
            calc_obj = {
                "formulaCells": 6,
                "checked": 6,
                "matched": 6,
                "mismatched": 0,
                "noOracle": 0,
                "mismatches": [],
            }
        payload = {
            "schema": "gridcraft-check/1",
            "files": [{"path": str(checked_xlsx), "opened": True, "calc": calc_obj}],
            "totals": {"opened": 1, **{k: v for k, v in calc_obj.items() if k != "mismatches"}},
        }
        return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")

    fake_run.side_effect = _run_realistic_gridcraft
    fake_find_gc = create_autospec(model_edit.find_gridcraft_cli, return_value="/usr/local/bin/gridcraft-cli")
    monkeypatch.setattr(model_edit, "find_gridcraft_cli", fake_find_gc)
    monkeypatch.setattr(model_check.subprocess, "run", fake_run)

    # 1a. Explicit new build WITH LibreOffice success evidence -> retries on temp copy without fullCalcOnLoad
    cm_ok = rdir / "model_dump" / "coord_map_ok.json"
    cm_ok.parent.mkdir(parents=True, exist_ok=True)
    cm_ok.write_text(
        json.dumps({"explicit_new_build": True, "recalc_result": {"status": "success", "engine": "libreoffice"}}),
        encoding="utf-8",
    )
    res_ok = model_check.write_check_and_ledger(
        workspace_dir=ws,
        ticker="ACME",
        research_dir=rdir,
        candidate_path=cand,
        coord_map_path=cm_ok,
        mode="build",
        manual=True,
    )
    assert observed_fcol_flags == [True, False]
    assert _has_full_calc_on_load(cand) is True, "Original candidate file must stay untouched on disk"
    assert res_ok["independent_verify"] is True
    assert res_ok["calc_engine"] == "libreoffice+gridcraft"

    # 1b. Explicit new build WITHOUT LibreOffice recalc evidence -> does NOT retry, honest checked=0 report
    observed_fcol_flags.clear()
    res_no_lo = model_check.write_check_and_ledger(
        workspace_dir=ws,
        ticker="ACME",
        research_dir=rdir,
        candidate_path=cand,
        mode="build",
        manual=True,
    )
    assert observed_fcol_flags == [True], "Missing LO success evidence must not trigger temp-copy retry"
    assert res_no_lo["independent_verify"] is False
    assert res_no_lo["calc_engine"] == "libreoffice"
    check_md = (rdir / "model_dump" / "model-check.md").read_text(encoding="utf-8")
    assert "LibreOffice + gridcraft 双引擎交叉核验" not in check_md
    assert "没有可比对的缓存值" in check_md
    assert "noOracle=6" in check_md

    # 1c. Existing empty-cache workbook in update mode: neither model_edit nor model_check strips fullCalcOnLoad
    observed_fcol_flags.clear()
    empty_base = _build_simple_model(
        ws / "model" / "ACME-existing-empty-v01.xlsx",
        ticker="ACME",
        inject_caches=False,
    )
    assert _has_full_calc_on_load(empty_base) is True
    out_upd = ws / "model" / "ACME-existing-empty-v02.xlsx"

    fake_recalc = create_autospec(model_xlsx_hooks.recalculate_keep_cache)

    def _fake_recalc_write(recalc_mod: Any, src: Path, timeout: int, flags: set[str], spec: dict[str, Any] | None, **kw: Any) -> dict[str, Any]:
        # Simulate LibreOffice writing cached values onto a copy while preserving <calcPr>
        staged = src.with_name(src.name + ".mockrecalc.tmp")
        shutil.copyfile(src, staged)
        _inject_cached_values(
            staged,
            {"Model - ACME": {"E2": (None, "1200.0"), "F2": (None, "4500.0"), "E3": (None, "1.25"), "F3": (None, "4.25"), "E4": (None, "1.26"), "F4": (None, "4.41")}},
        )
        if callable(kw.get("on_before_replace")):
            kw["on_before_replace"](staged)
        staged.replace(src)
        if callable(kw.get("on_after_replace")):
            kw["on_after_replace"]()
        return {"status": "success", "engine": "libreoffice", "kept_cache_count": 0}

    fake_recalc.side_effect = _fake_recalc_write
    monkeypatch.setattr(model_xlsx_hooks, "recalculate_keep_cache", fake_recalc)
    fake_find_gc.return_value = None

    edit_res = model_edit.apply_edit_plan(
        baseline_path=empty_base,
        ticker="ACME",
        plan={"cell_edits": [{"sheet": "Model - ACME", "cell": "D2", "value": 1000.0}]},
        output_path=out_upd,
        workspace_dir=ws,
        mode="update",
    )
    assert edit_res["coord_map"]["explicit_new_build"] is False
    assert _has_full_calc_on_load(out_upd) is True, "Existing empty-cache model in update mode must preserve fullCalcOnLoad"

    fake_find_gc.return_value = "/usr/local/bin/gridcraft-cli"
    res_existing = model_check.run_checks(
        candidate_path=out_upd,
        baseline_path=empty_base,
        coord_map=edit_res["coord_map"],
        ticker="ACME",
        mode="update",
    )
    assert observed_fcol_flags == [True], "Existing empty-cache model in update mode must not trigger retry strip"
    assert res_existing["independent_verify"] is False

    # 1d. IronCalc success (NOT LibreOffice) on explicit new build: neither clears fullCalcOnLoad nor retries strip
    observed_fcol_flags.clear()
    out_ic = ws / "model" / "ACME-ironcalc-v01.xlsx"

    def _fake_recalc_ironcalc(recalc_mod: Any, src: Path, timeout: int, flags: set[str], spec: dict[str, Any] | None, **kw: Any) -> dict[str, Any]:
        staged = src.with_name(src.name + ".ic.tmp")
        shutil.copyfile(src, staged)
        _inject_cached_values(
            staged,
            {"Model - ACME": {"E2": (None, "1200.0"), "F2": (None, "4500.0"), "E3": (None, "1.25"), "F3": (None, "4.25"), "E4": (None, "1.26"), "F4": (None, "4.41")}},
        )
        if callable(kw.get("on_before_replace")):
            kw["on_before_replace"](staged)
        staged.replace(src)
        if callable(kw.get("on_after_replace")):
            kw["on_after_replace"]()
        return {"status": "success", "engine": "ironcalc", "kept_cache_count": 0}

    fake_recalc.side_effect = _fake_recalc_ironcalc
    fake_find_gc.return_value = None
    ic_edit_res = model_edit.apply_edit_plan(
        baseline_path=empty_base,
        ticker="ACME",
        plan={"cell_edits": [{"sheet": "Model - ACME", "cell": "D2", "value": 1000.0}]},
        output_path=out_ic,
        workspace_dir=ws,
        mode="build",
    )
    assert _has_full_calc_on_load(out_ic) is True, "IronCalc success must NOT clear fullCalcOnLoad"
    fake_find_gc.return_value = "/usr/local/bin/gridcraft-cli"
    res_ic = model_check.run_checks(
        candidate_path=out_ic,
        coord_map=ic_edit_res["coord_map"],
        ticker="ACME",
        mode="build",
    )
    assert observed_fcol_flags == [True], "IronCalc success must NOT trigger temp-copy retry strip"
    assert res_ic["independent_verify"] is False
    assert res_ic["calc_engine"] == "libreoffice"


# ---------------------------------------------------------------------------
# 2. Same-hash baseline treated as no-baseline & string --baseline fallback
# ---------------------------------------------------------------------------


def test_same_hash_baseline_and_string_baseline_fallback_on_stale_fingerprint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        model_edit, "find_gridcraft_cli", create_autospec(model_edit.find_gridcraft_cli, return_value=None)
    )
    v01 = _build_simple_model(tmp_path / "model" / "ACME-model-v01.xlsx", ticker="ACME", error_cell=False)
    cand = _build_simple_model(tmp_path / "model" / "ACME-model-v02.xlsx", ticker="ACME", error_cell=True)
    cand_fp = model_fingerprint.build_fingerprint(cand, ticker="ACME")

    # 2a. Passing candidate itself as both baseline & fingerprint -> treated as no-baseline (actionable)
    res_same = model_check.run_checks(
        candidate_path=cand,
        baseline_path=cand,
        fingerprint=cand_fp,
        ticker="ACME",
        mode="update",
    )
    assert res_same["baseline_sha256"] is None
    assert res_same["baseline_path"] is None
    c13_act = [f for f in res_same["findings"] if f["check_id"] == "C13" and f["severity_class"] == "actionable"]
    assert any(f.get("cell") == "E3" for f in c13_act), res_same["findings"]
    assert any("同一文件" in n for n in res_same["optional_notices"])

    # 2b. Passing string --baseline v01 alongside candidate's own fingerprint -> falls back to v01 cleanly
    res_fb = model_check.run_checks(
        candidate_path=str(cand),
        baseline_path=str(v01),
        fingerprint=cand_fp,
        ticker="ACME",
        mode="update",
    )
    assert res_fb["baseline_sha256"] == model_fingerprint.file_sha256(v01)
    assert any("改用 --baseline" in n for n in res_fb["optional_notices"])
    assert any(
        f["check_id"] == "C13" and f["severity_class"] == "actionable" and f.get("cell") == "E3"
        for f in res_fb["findings"]
    )


# ---------------------------------------------------------------------------
# 3. Structured consensus: no inferred scale/period/dilution, non-Dec FY parity,
#    plural field_status -> source_error wording
# ---------------------------------------------------------------------------


def test_consensus_no_inferred_scale_or_period_or_dilution_and_non_dec_fy_parity(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    # Non-December FY model (FY ends Mar: 2026-12-31 is 3Q27E, 2027-03-31 is 2027E)
    cand = _build_simple_model(
        ws / "model" / "ACME-model-v01.xlsx",
        ticker="ACME",
        fy_end_label="Mar",
        q_col_label="3Q27E",
        y_col_label="2027E",
    )

    # 3a. Undeclared unit_scale on million-scale revenue + relative period without period_end + undeclared EPS dilution
    rdir_unaligned = ws / "research" / "2026-12-08-model-ACME-unaligned"
    unaligned_payload = {
        "ok": True,
        "ticker": "ACME",
        "data": {
            "ticker": "ACME",
            "fetched_at": "2026-12-08T10:00:00-05:00",
            "source": "External Estimates Feed",
            "revenue_estimate": {
                # Million-scale number with NO unit_scale/unit declaration -> must keep raw value & mark missing_evidence
                "3Q27E": {"avg": 1180.0, "currency": "USD"},
                # Relative key with NO period_end -> must NOT guess from fetched_at -> missing_evidence
                "0q": {"avg": 1180.0, "currency": "USD", "unit": "USD MM"},
            },
            "earnings_estimate": {
                # No dilution / eps_type declared -> must NOT assume Diluted EPS
                "3Q27E": {"avg": 1.25, "currency": "USD", "share_basis": "ordinary"},
            },
        },
    }
    diff_un = model_consensus.compute_consensus_diff(
        model_path=cand,
        ticker="ACME",
        research_dir=rdir_unaligned,
        consensus_data=unaligned_payload,
    )
    assert diff_un["status"] == "missing_evidence"
    assert diff_un["exceeds_count"] == 0
    assert diff_un["missing_rationale_count"] == 0
    by_pm = {(it["period"], it["metric"]): it for it in diff_un["items"]}
    # Million-scale revenue without declared unit_scale: raw value kept, missing_evidence, no rework
    rev_undecl = by_pm[("3Q27E", "Total Revenue")]
    assert rev_undecl["status"] == "missing_evidence"
    assert rev_undecl["consensus"] == 1180.0
    assert rev_undecl["exceeds_threshold"] is False
    assert any("unit_scale undeclared" in w for w in rev_undecl["basis_warnings"])
    md_un = (rdir_unaligned / "model_dump" / "consensus-diff.md").read_text(encoding="utf-8")
    assert "unit_scale undeclared" in md_un
    # Relative period without period_end: not guessed, missing_evidence
    rel_unver = by_pm[("0q", "Total Revenue")]
    assert rel_unver["status"] == "missing_evidence"
    assert any("period_end" in w for w in rel_unver["basis_warnings"])
    # Undeclared EPS dilution: neutral metric "EPS", missing_evidence (not assumed Diluted EPS)
    eps_unspec = by_pm[("3Q27E", "EPS（每股）")]
    assert eps_unspec["status"] == "missing_evidence"
    assert eps_unspec["eps_dilution"] == "unspecified"
    assert any("dilution basis unspecified" in w for w in eps_unspec["basis_warnings"])

    # 3b. Non-Dec FY with explicit period_end, basis scale + row-level scale override, and explicit basic EPS
    rdir_ok = ws / "research" / "2026-12-08-model-ACME-ok"
    aligned_payload = {
        "ok": True,
        "ticker": "ACME",
        "data": {
            "ticker": "ACME",
            "fetched_at": "2026-12-08T10:00:00-05:00",
            "source": "External Estimates Feed",
            "basis": {"currency": "USD", "unit_scale": 1},
            "revenue_estimate": {
                # 2026-12-31 under FY ends Mar -> 3Q27E; uses basis unit_scale=1 -> scales to 1180.0 MM
                "0q": {"avg": 1180000000.0, "period_end": "2026-12-31"},
                # Row-level unit="USD MM" overrides basis unit_scale=1 -> stays 4450.0 MM (2027-03-31 -> 2027E)
                "0y": {"avg": 4450.0, "period_end": "2027-03-31", "unit": "USD MM"},
            },
            "earnings_estimate": {
                # Explicit basic EPS -> matches Basic EPS row cleanly (NOT ambiguous "both")
                "0q": {"avg": 1.25, "period_end": "2026-12-31", "eps_type": "basic", "share_basis": "ordinary"},
            },
        },
    }
    snap_res = model_consensus.write_consensus_snapshot(
        model_path=cand,
        ticker="ACME",
        consensus_data=aligned_payload,
        skip_recalc=True,
    )
    assert snap_res["status"] == "ok"
    diff_ok = model_consensus.compute_consensus_diff(
        model_path=cand,
        ticker="ACME",
        research_dir=rdir_ok,
        consensus_data=aligned_payload,
    )
    assert diff_ok["status"] == "ok", diff_ok
    ok_by_pm = {(it["period"], it["metric_key"]): it for it in diff_ok["items"]}
    assert abs(ok_by_pm[("3Q27E", "total_revenue")]["consensus"] - 1180.0) < 1e-6
    assert abs(ok_by_pm[("2027E", "total_revenue")]["consensus"] - 4450.0) < 1e-6
    assert ok_by_pm[("3Q27E", "basic_eps")]["basis_aligned"] is True
    assert ok_by_pm[("3Q27E", "basic_eps")]["eps_dilution"] == "basic"

    # Verify write-snapshot wrote the exact same non-Dec FY periods & aligned monetary numbers as diff!
    wb_snap = openpyxl.load_workbook(cand, data_only=False)
    try:
        ws_c = wb_snap["vs Consensus"]
        snap_rows = {
            (str(ws_c.cell(r, 1).value).strip(), str(ws_c.cell(r, 2).value).strip()): ws_c.cell(r, 4).value
            for r in range(2, ws_c.max_row + 1)
            if ws_c.cell(r, 1).value
        }
    finally:
        wb_snap.close()
    assert abs(float(snap_rows[("3Q27E", "Total Revenue")]) - 1180.0) < 1e-6
    assert abs(float(snap_rows[("2027E", "Total Revenue")]) - 4450.0) < 1e-6
    assert abs(float(snap_rows[("3Q27E", "Basic EPS（每股）")]) - 1.25) < 1e-6

    # 3b-2. items payload with missing unit_scale & relative "0q" -> missing_evidence, no threshold,
    #       AND updating an existing snapshot row with missing_evidence CLEARS its diff formula!
    wb_pre = openpyxl.load_workbook(cand, data_only=False)
    ws_pre = wb_pre["vs Consensus"]
    rev_row_idx = next(
        r for r in range(2, ws_pre.max_row + 1)
        if str(ws_pre.cell(r, 1).value).strip() == "3Q27E" and str(ws_pre.cell(r, 2).value).strip() == "Total Revenue"
    )
    ws_pre.cell(rev_row_idx, 3, "='Model - ACME'!E2")
    ws_pre.cell(rev_row_idx, 5, f"=(C{rev_row_idx}-D{rev_row_idx})/ABS(D{rev_row_idx})")
    wb_pre.save(cand)
    wb_pre.close()

    items_bad_payload = {
        "source_type": "Market Consensus",
        "as_of_date": "2026-12-08",
        "basis": {"currency": "USD"},
        "items": [
            {"period": "3Q27E", "metric": "Total Revenue", "consensus": 500.0},  # undeclared unit_scale!
            {"period": "0q", "metric": "Total Revenue", "consensus": 1180.0, "unit_scale": 1000000},  # relative 0q!
        ],
    }
    rdir_items_bad = ws / "research" / "2026-12-08-model-ACME-items-bad"
    diff_items_bad = model_consensus.compute_consensus_diff(
        model_path=cand,
        ticker="ACME",
        research_dir=rdir_items_bad,
        consensus_data=items_bad_payload,
    )
    assert diff_items_bad["status"] == "missing_evidence"
    assert diff_items_bad["exceeds_count"] == 0
    assert diff_items_bad["missing_rationale_count"] == 0
    assert all(it["status"] == "missing_evidence" and it["exceeds_threshold"] is False for it in diff_items_bad["items"])

    model_consensus.write_consensus_snapshot(
        model_path=cand,
        ticker="ACME",
        consensus_data=items_bad_payload,
        skip_recalc=True,
    )
    wb_after = openpyxl.load_workbook(cand, data_only=False)
    try:
        ws_after = wb_after["vs Consensus"]
        # Existing matched row (3Q27E Total Revenue) MUST have its diff formula cleared on missing_evidence!
        assert ws_after.cell(rev_row_idx, 5).value is None
        # Newly appended row (0q Total Revenue) MUST NOT carry a diff formula either!
        q0_row = next(
            r for r in range(2, ws_after.max_row + 1)
            if str(ws_after.cell(r, 1).value).strip() == "0q"
        )
        assert ws_after.cell(q0_row, 5).value is None
    finally:
        wb_after.close()

    # 3b-3. Mixed EPS share bases with unspecified dilution must NOT relabel as Diluted EPS
    rdir_eps_mix = ws / "research" / "2026-12-08-model-ACME-eps-mix"
    diff_eps_mix = model_consensus.compute_consensus_diff(
        model_path=cand,
        ticker="ACME",
        research_dir=rdir_eps_mix,
        consensus_data={
            "source_type": "Market Consensus",
            "as_of_date": "2026-12-08",
            "basis": {"currency": "USD"},
            "items": [
                {"period": "3Q27E", "metric": "EPS", "consensus": 1.25, "share_basis": "ordinary"},
                {"period": "2027E", "metric": "Diluted EPADS", "consensus": 8.0, "eps_type": "diluted", "share_basis": "ads"},
            ],
        },
    )
    ord_eps_row = next(it for it in diff_eps_mix["items"] if it["share_basis"] == "ordinary")
    assert "Diluted" not in ord_eps_row["metric"]
    assert "口径待核实" in ord_eps_row["metric"]

    # 3b-4. Multi-company workbook: write-snapshot --ticker selects the target company's Model sheet (FY + scale)
    multi_wb_path = ws / "model" / "Sector_Multi_Snap_v01.xlsx"
    wb_m = openpyxl.Workbook()
    ws_m1 = wb_m.active
    ws_m1.title = "Model - ALPHA"
    ws_m1["A1"] = "USD MM (FY ends Dec)"
    ws_m1["D1"] = "4Q26E"
    ws_m1["A2"] = "Total Revenue"
    ws_m1["D2"] = 100.0
    ws_m2 = wb_m.create_sheet("Model - BETA")
    ws_m2["A1"] = "USD Bn (FY ends Mar)"
    ws_m2["D1"] = "3Q27E"
    ws_m2["A2"] = "Total Revenue"
    ws_m2["D2"] = 2.5
    wb_m.save(multi_wb_path)
    wb_m.close()

    multi_payload = {
        "source_type": "External Estimates Feed",
        "as_of_date": "2026-12-08",
        "basis": {"currency": "USD", "unit_scale": 1000000},
        "revenue_estimate": {
            "0q": {"avg": 2600.0, "period_end": "2026-12-31"},
        },
    }
    model_consensus.write_consensus_snapshot(
        model_path=multi_wb_path,
        ticker="BETA",
        consensus_data=multi_payload,
        skip_recalc=True,
    )
    wb_m_after = openpyxl.load_workbook(multi_wb_path, data_only=False)
    try:
        ws_mc = wb_m_after["vs Consensus"]
        # Under BETA (FY ends Mar, USD Bn): 2026-12-31 -> 3Q27E, 2600 MM -> 2.6 Bn!
        assert ws_mc.cell(2, 1).value == "3Q27E"
        assert abs(float(ws_mc.cell(2, 4).value) - 2.6) < 1e-6
    finally:
        wb_m_after.close()

    # 3c. Plural field_status error -> source_error & summary shows 「来源返回错误」
    rdir_err = ws / "research" / "2026-12-08-model-ACME-err"
    diff_err = model_consensus.compute_consensus_diff(
        model_path=cand,
        ticker="ACME",
        research_dir=rdir_err,
        consensus_data={
            "source": "External Estimates Feed",
            "revenue_estimates": {},
            "earnings_estimates": {},
            "field_status": {"revenue_estimates": "error", "earnings_estimates": "empty"},
        },
    )
    assert diff_err["empty_reason"] == "source_error"
    md_err = (rdir_err / "model_dump" / "consensus-diff.md").read_text(encoding="utf-8")
    assert "来源返回错误" in md_err
    summary_txt = model_check._render_summary_10lines(
        {
            "candidate_path": str(cand),
            "candidate_sha256": "a" * 64,
            "baseline_path": None,
            "baseline_sha256": None,
            "counts": {"actionable": 0, "baseline_legacy": 0, "missing_evidence": 1, "not_applicable": 0},
            "independent_verify": False,
        },
        "ACME",
        consensus_diff=diff_err,
    )
    assert "数据来源返回错误" in summary_txt


# ---------------------------------------------------------------------------
# 4. Single-company extraction ONLY when --extract-single <TARGET> is passed;
#    target/shared sheet deletions still report C01 actionable
# ---------------------------------------------------------------------------


def _build_multi_company_baseline(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws_a = wb.active
    ws_a.title = "Model - ALPHA"
    ws_a["A1"] = "USD MM (FY ends Dec)"
    ws_a["D1"] = "3Q26"
    ws_a["E1"] = "4Q26E"
    ws_a["F1"] = "Notes"
    ws_a["A2"] = "Total Revenue"
    ws_a["D2"] = 500.0
    ws_a["E2"] = "=D2*1.1"

    ws_va = wb.create_sheet("Valuation - ALPHA")
    ws_va["A1"] = "Target EV/EBITDA"
    ws_va["B1"] = 12.0

    ws_comps = wb.create_sheet("Comps")
    ws_comps["A1"] = "Peer Comparison"
    ws_comps["B1"] = 10.0

    ws_comps_fy = wb.create_sheet("Comps - FY26")
    ws_comps_fy["A1"] = "Peer Comparison FY26"
    ws_comps_fy["B1"] = 11.0

    for peer in ("BETA", "GAMMA"):
        ws_p = wb.create_sheet(f"Model - {peer}")
        ws_p["A1"] = "USD MM (FY ends Dec)"
        for r in range(2, 22):
            ws_p.cell(r, 1, f"{peer} Line {r}")
            ws_p.cell(r, 2, float(r * 10))
            ws_p.cell(r, 3, f"=B{r}*1.05")

    cl = wb.create_sheet("README & Changelog")
    cl["A1"] = "Version"
    cl["B1"] = "Summary"
    cl["A2"] = "v01"
    cl["B2"] = "Multi-company sector baseline"

    wb.save(path)
    wb.close()
    _inject_cached_values(path, {"Model - ALPHA": {"E2": (None, "550.0")}})
    return path


def test_extract_single_requires_explicit_flag_and_flags_dropped_target_or_shared_sheets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        model_edit, "find_gridcraft_cli", create_autospec(model_edit.find_gridcraft_cli, return_value=None)
    )
    base = _build_multi_company_baseline(tmp_path / "model" / "Sector_Model_v01.xlsx")

    # 4a. Clean extraction keeping ALPHA sheets + Comps + Changelog, dropping ONLY BETA & GAMMA
    cand_clean = tmp_path / "model" / "ALPHA-model-v02.xlsx"
    wb = openpyxl.load_workbook(base, data_only=False)
    del wb["Model - BETA"]
    del wb["Model - GAMMA"]
    wb["Model - ALPHA"]["E2"] = "=D2*1.15"
    wb["README & Changelog"]["A3"] = "v02"
    wb["README & Changelog"]["B3"] = "Extracted ALPHA standalone model"
    wb.save(cand_clean)
    wb.close()
    _inject_cached_values(cand_clean, {"Model - ALPHA": {"E2": (None, "575.0")}})

    # WITHOUT --extract-single: no auto-detection -> C01 actionable fires for missing sheets!
    res_no_flag = model_check.run_checks(
        candidate_path=cand_clean,
        baseline_path=base,
        ticker="ALPHA",
        mode="update",
    )
    assert res_no_flag["extract_single"] is False
    assert any(
        f["check_id"] == "C01" and f["severity_class"] == "actionable" and "Missing baseline sheets" in f["message"]
        for f in res_no_flag["findings"]
    )

    # WITH --extract-single: dropped confirmed peer sheets -> 1 C14 not_applicable summary, 0 C01/C14 actionable
    res_with_flag = model_check.run_checks(
        candidate_path=cand_clean,
        baseline_path=base,
        ticker="ALPHA",
        mode="update",
        extract_single=True,
    )
    assert res_with_flag["extract_single"] is True
    assert set(res_with_flag["dropped_sheets"]) == {"Model - BETA", "Model - GAMMA"}
    c01_c14_act = [
        f for f in res_with_flag["findings"]
        if f["check_id"] in ("C01", "C14") and f["severity_class"] == "actionable"
    ]
    assert c01_c14_act == [], c01_c14_act
    c14_summary = [
        f for f in res_with_flag["findings"]
        if f["check_id"] == "C14" and f["severity_class"] == "not_applicable"
    ]
    assert len(c14_summary) == 1
    assert "Model - BETA" in c14_summary[0]["message"]
    assert "Model - GAMMA" in c14_summary[0]["message"]

    # 4b. With --extract-single, deleting a TARGET sheet (Valuation - ALPHA), a SHARED sheet (Comps),
    #     or a period-suffixed sheet with no Model - FY26 peer (Comps - FY26) MUST report C01 actionable!
    cand_missing_shared = tmp_path / "model" / "ALPHA-model-v03.xlsx"
    wb2 = openpyxl.load_workbook(cand_clean, data_only=False)
    del wb2["Valuation - ALPHA"]
    del wb2["Comps"]
    del wb2["Comps - FY26"]
    wb2.save(cand_missing_shared)
    wb2.close()
    _inject_cached_values(cand_missing_shared, {"Model - ALPHA": {"E2": (None, "575.0")}})

    res_missing = model_check.run_checks(
        candidate_path=cand_missing_shared,
        baseline_path=base,
        ticker="ALPHA",
        mode="update",
        extract_single=True,
    )
    c01_act = [f for f in res_missing["findings"] if f["check_id"] == "C01" and f["severity_class"] == "actionable"]
    assert len(c01_act) == 1, c01_act
    assert "Valuation - ALPHA" in c01_act[0]["message"]
    assert "Comps" in c01_act[0]["message"]
    assert "Comps - FY26" in c01_act[0]["message"]
    c14_act = [f for f in res_missing["findings"] if f["check_id"] == "C14" and f["severity_class"] == "actionable"]
    assert c14_act == [], c14_act

    # 4c. With --extract-single, candidate missing the target company's Model sheet MUST report C01 actionable!
    cand_no_target_model = tmp_path / "model" / "ALPHA-model-v04.xlsx"
    wb3 = openpyxl.load_workbook(cand_clean, data_only=False)
    del wb3["Model - ALPHA"]
    wb3.save(cand_no_target_model)
    wb3.close()
    res_no_model = model_check.run_checks(
        candidate_path=cand_no_target_model,
        baseline_path=base,
        ticker="ALPHA",
        mode="update",
        extract_single=True,
    )
    assert any(
        f["check_id"] == "C01" and f["severity_class"] == "actionable" and "target company model sheet" in f["message"].lower()
        for f in res_no_model["findings"]
    ), res_no_model["findings"]


# ---------------------------------------------------------------------------
# 5. Documentation checks (sanity-check.md §3 & SKILL.md)
# ---------------------------------------------------------------------------


def test_sanity_check_and_skill_docs_cover_retention_examples_and_explicit_extract_single() -> None:
    sanity = (REPO_ROOT / "plugins/dalton/skills/dalton-model/references/sanity-check.md").read_text(encoding="utf-8")
    assert "允许与一致预期存在差异" in sanity
    assert "业绩会" in sanity and "指引" in sanity
    assert "高频跟踪数据" in sanity

    skill = (REPO_ROOT / "plugins/dalton/skills/dalton-model/SKILL.md").read_text(encoding="utf-8")
    assert "--extract-single" in skill
    assert "--extract-single <目标标识>" not in skill
    assert "write-snapshot --model <当前候选路径> --ticker <TICKER>" in skill
    assert "自动识别" not in skill
    assert "省略 `--baseline` 与 `--fingerprint`" in skill


# ---------------------------------------------------------------------------
# 6. The comparison file format documented in references/sanity-check.md §1
# ---------------------------------------------------------------------------
def test_documented_items_file_format_compares_cleanly(tmp_path: Path) -> None:
    doc = (
        Path(__file__).resolve().parents[3]
        / "plugins/dalton/skills/dalton-model/references/sanity-check.md"
    ).read_text(encoding="utf-8")
    block = doc.split("```json", 1)[1].split("```", 1)[0]
    documented = json.loads(block)
    assert {"source_type", "as_of_date", "basis", "items"} <= set(documented)

    # Use the documented JSON object directly (only replacing the date placeholder)
    documented["as_of_date"] = documented["as_of_date"].replace("YYYY-MM-DD", "2026-12-08")

    # Model headers use FY2026E and 4Q26E matching the documented JSON items
    cand = _build_simple_model(
        tmp_path / "ws" / "model" / "ACME-model-v01.xlsx",
        q_col_label="4Q26E",
        y_col_label="FY2026E",
    )
    diff = model_consensus.compute_consensus_diff(
        model_path=cand,
        ticker="ACME",
        research_dir=tmp_path / "ws" / "research" / "2026-12-08-model-ACME",
        consensus_data=documented,
    )
    assert diff["status"] == "ok", diff
    by_pm = {(it["period"], it["metric_key"]): it for it in diff["items"]}
    fy_rev = by_pm[("FY2026E", "total_revenue")]
    q4_eps = by_pm[("4Q26E", "diluted_eps")]
    assert fy_rev["basis_aligned"] is True
    assert fy_rev["house"] is not None and abs(fy_rev["house"] - 4500.0) < 1e-6
    assert abs(fy_rev["consensus"] - 52300.0) < 1e-6
    assert q4_eps["basis_aligned"] is True
    assert q4_eps["house"] is not None and abs(q4_eps["house"] - 1.25) < 1e-6
    assert abs(q4_eps["consensus"] - 0.71) < 1e-6


def test_workflow_passes_extract_single_when_prep_reports_it() -> None:
    src = (Path(__file__).resolve().parents[3] / "workflows/_shared/modeling_stages.js").read_text(encoding="utf-8")
    assert "extract_single: { type: 'boolean' }" in src
    assert "const extractSingle = prep.extract_single === true" in src
    assert "if (extractSingle && baselinePath) chkCmdParts.push('--extract-single')" in src
