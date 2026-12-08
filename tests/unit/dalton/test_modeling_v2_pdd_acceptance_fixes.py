"""Regression tests for lane 167 PDD modeling v2 acceptance fixes (items 1-3)."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import openpyxl
import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
MODEL_SCRIPTS_DIR = REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-model" / "scripts"
if str(MODEL_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(MODEL_SCRIPTS_DIR))

import model_consensus  # noqa: E402
import model_edit  # noqa: E402


def _make_pdd_workbook(path: Path, *, eps_label: str = "Diluted EPADS (每 ADS)") -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Model - PDD"
    ws["A1"] = "RMB in millions, except per ADS data"
    ws["A2"] = "Line Item"
    ws["B2"] = "4Q26E"
    ws["C2"] = "FY2026E"
    ws["A3"] = "Total Revenue"
    ws["B3"] = 120000.0
    ws["C3"] = 450000.0
    ws["A4"] = eps_label
    ws["B4"] = 18.0
    ws["C4"] = 72.0
    wb.save(path)
    wb.close()
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ---------------------------------------------------------------------------
# Item 1: pre-openpyxl temp file cleanup & accurate publish receipt temp_files
# ---------------------------------------------------------------------------


def test_item1_publish_receipt_only_lists_existing_temp_files_and_cleanup_prunes_receipt(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws_item1"
    mdir = ws / "model"
    mdir.mkdir(parents=True, exist_ok=True)
    cand = mdir / "China_Ecommerce_v04.xlsx"
    sha = _make_pdd_workbook(cand)

    t_exist = mdir / ".PDD-pre-openpyxl-China_Ecommerce_v04.run1.xlsx"
    t_exist.write_bytes(b"temp-donor")
    t_missing_rel = "model/.PDD-pre-openpyxl-China_Ecommerce_v04.gone.xlsx"

    rcpt = model_edit._write_publish_receipt(
        model_path=cand,
        workspace_root=ws,
        model_sha256=sha,
        run_id="run-item1",
        ticker="PDD",
        mode="update",
        in_place=False,
        edit_uid="u1",
        temp_files=[f"model/{t_exist.name}", t_missing_rel],
    )
    doc_before = json.loads(rcpt.read_text(encoding="utf-8"))
    assert doc_before.get("temp_files") == [f"model/{t_exist.name}"]

    res = model_edit.cleanup_receipt_temp_files(
        cand,
        workspace_dir=ws,
        expected_run_id="run-item1",
    )
    assert res["status"] == "ok"
    assert res["cleaned"] == [f"model/{t_exist.name}"]
    assert res["remaining_temp_files"] == []
    assert not t_exist.exists()

    doc_after = json.loads(rcpt.read_text(encoding="utf-8"))
    assert "temp_files" not in doc_after


def test_item1_apply_edit_plan_cleans_donor_temp_file_on_pre_publish_failure(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws_fail"
    mdir = ws / "model"
    base = mdir / "PDD-model-v01.xlsx"
    _make_pdd_workbook(base)
    out = mdir / "PDD-model-v02.xlsx"

    # Trigger a failure after donor_path is created (invalid sheet in cell_edits fails during wb edit)
    bad_plan = {
        "ops": [],
        "cell_edits": [
            {"sheet": "NoSuchSheet", "cell": "B3", "value": 999},
        ],
    }
    with pytest.raises(ValueError, match="Unknown sheet"):
        model_edit.apply_edit_plan(
            baseline_path=base,
            ticker="PDD",
            plan=bad_plan,
            output_path=out,
            workspace_dir=ws,
            mode="update",
            skip_recalc=True,
        )

    leftovers = list(mdir.glob(".*pre-openpyxl*.xlsx")) + list(mdir.glob("*.editing.tmp.xlsx"))
    assert leftovers == []


def test_item1_modeling_stages_cleans_temp_files_in_finally_on_success_and_failure() -> None:
    src = (REPO_ROOT / "workflows" / "_shared" / "modeling_stages.js").read_text(encoding="utf-8")
    # Both runModelingPipeline and reviseModelForReport must clean up temp files in finally blocks
    assert src.count("} finally {") >= 2
    assert src.count("_mCleanupReceiptTempFiles(") >= 3  # definition + 2 finally loops


# ---------------------------------------------------------------------------
# Item 2: consensus table EPS unit consistency & explicit row label units
# ---------------------------------------------------------------------------


def test_item2_chinese_eps_label_with_ads_basis_and_snapshot_row_labels(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws_item2"
    rdir = ws / "research" / "2026-11-29-model-PDD"
    cand = ws / "model" / "PDD-model-v01.xlsx"
    _make_pdd_workbook(cand, eps_label="Diluted EPADS (每 ADS)")

    # 1. compute_consensus_diff: Chinese generic label "每股收益" with ADS basis must resolve to ads (not ordinary!)
    res = model_consensus.compute_consensus_diff(
        model_path=cand,
        ticker="PDD",
        research_dir=rdir,
        consensus_data={
            "basis": {"currency": "RMB", "share_basis": "ads", "eps_type": "diluted", "unit_scale": 1e6},
            "items": [
                {"period": "4Q26E", "metric": "每股收益", "consensus": 17.5},
                {"period": "FY2026E", "metric": "每股收益", "consensus": 70.0, "share_basis": "ads"},
            ],
        },
    )
    assert res["basis_alignment"]["aligned"] is True
    assert res["basis_alignment"]["eps_basis_split"] is False
    for it in res["items"]:
        assert it["share_basis"] == "ads"
        assert it["unit"] == "RMB/每 ADS"
        assert it["metric"] == "每股收益（每 ADS）"

    # 2. write_consensus_snapshot: writes explicit （每股）/（每 ADS） onto Metric cell in Excel and stays idempotent
    snap_payload = {
        "basis": {"currency": "RMB"},
        "items": [
            {"period": "4Q26E", "metric": "每股收益", "consensus": 4.4, "share_basis": "ordinary"},
            {"period": "FY2026E", "metric": "每股收益", "consensus": 70.0, "share_basis": "ads"},
        ],
    }
    model_consensus.write_consensus_snapshot(
        model_path=cand,
        consensus_data=snap_payload,
        skip_recalc=True,
    )
    # Second write updates in place rather than duplicating rows
    model_consensus.write_consensus_snapshot(
        model_path=cand,
        consensus_data={
            "basis": {"currency": "RMB"},
            "items": [
                {"period": "4Q26E", "metric": "每股收益", "consensus": 4.5, "share_basis": "ordinary"},
                {"period": "FY2026E", "metric": "每股收益", "consensus": 71.0, "share_basis": "ads"},
            ],
        },
        skip_recalc=True,
    )
    wb = openpyxl.load_workbook(cand, data_only=False)
    try:
        vs = wb["vs Consensus"]
        rows = [
            (vs.cell(r, 1).value, vs.cell(r, 2).value, vs.cell(r, 4).value)
            for r in range(2, vs.max_row + 1)
            if vs.cell(r, 1).value is not None
        ]
    finally:
        wb.close()
    assert rows == [
        ("4Q26E", "每股收益（每股）", 4.5),
        ("FY2026E", "每股收益（每 ADS）", 71.0),
    ]

    # 3. Skill guidance mentions unified EPS basis or explicit unit on row label
    sanity_md = (
        REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-model" / "references" / "sanity-check.md"
    ).read_text(encoding="utf-8")
    assert "EPS（每 ADS）" in sanity_md


def test_item2_existing_unlabeled_sheet_basis_matching_and_diff_guard(
    tmp_path: Path,
) -> None:
    """R2 #1: Existing unlabeled EPS rows never get blindly overwritten by a mismatched basis;
    matched rows get explicit unit labels, ADS & ordinary occupy separate rows, and diff is
    computed ONLY when House formula basis matches external consensus basis."""
    ws = tmp_path / "ws_item2_existing"
    cand = ws / "model" / "PDD-model-v01.xlsx"
    _make_pdd_workbook(cand, eps_label="Diluted EPADS (每 ADS)")

    # Seed an existing legacy "vs Consensus" table with an unlabeled "每股收益" row pointing to ADS B4
    wb = openpyxl.load_workbook(cand)
    vs = wb.create_sheet("vs Consensus")
    headers = [
        "Period",
        "Metric",
        "House",
        "Consensus Snapshot",
        "Diff %",
        "Source Type",
        "As-Of Date",
        "Rationale",
    ]
    for idx, h in enumerate(headers, start=1):
        vs.cell(1, idx, h)
    vs.cell(2, 1, "4Q26E")
    vs.cell(2, 2, "每股收益")
    vs.cell(2, 3, "='Model - PDD'!B4")
    vs.cell(2, 4, 17.0)
    vs.cell(2, 5, "=(C2-D2)/ABS(D2)")
    vs.cell(2, 6, "Market Consensus")
    vs.cell(2, 7, "2026-11-28")
    wb.save(cand)
    wb.close()

    # Write BOTH ordinary (4.5) and ads (17.5) for the same period 4Q26E
    payload = {
        "basis": {"currency": "RMB"},
        "items": [
            {
                "period": "4Q26E",
                "metric": "每股收益",
                "consensus": 4.5,
                "share_basis": "ordinary",
                "eps_type": "diluted",
                "house_formula": "='Model - PDD'!B4",  # mismatched ADS formula on ordinary row
            },
            {
                "period": "4Q26E",
                "metric": "每股收益",
                "consensus": 17.5,
                "share_basis": "ads",
                "eps_type": "diluted",
            },
        ],
    }
    model_consensus.write_consensus_snapshot(model_path=cand, consensus_data=payload, skip_recalc=True)
    # Re-run to verify idempotency (no duplicate rows or duplicated rationale)
    model_consensus.write_consensus_snapshot(model_path=cand, consensus_data=payload, skip_recalc=True)

    wb_chk = openpyxl.load_workbook(cand, data_only=False)
    try:
        vs_chk = wb_chk["vs Consensus"]
        rows = [
            (
                vs_chk.cell(r, 1).value,
                vs_chk.cell(r, 2).value,
                vs_chk.cell(r, 3).value,
                vs_chk.cell(r, 4).value,
                vs_chk.cell(r, 5).value,
                vs_chk.cell(r, 8).value,
            )
            for r in range(2, vs_chk.max_row + 1)
            if vs_chk.cell(r, 1).value is not None
        ]
    finally:
        wb_chk.close()

    assert len(rows) == 2
    # Row 2 (existing ADS House formula): upgraded label, updated consensus, diff formula kept
    assert rows[0][0] == "4Q26E"
    assert rows[0][1] == "每股收益（每 ADS）"
    assert rows[0][2] == "='Model - PDD'!B4"
    assert rows[0][3] == 17.5
    assert isinstance(rows[0][4], str) and rows[0][4].startswith("=")
    # Row 3 (ordinary): separate row, diff left blank due to ADS vs ordinary mismatch, rationale explains why
    assert rows[1][0] == "4Q26E"
    assert rows[1][1] == "每股收益（每股）"
    assert rows[1][3] == 4.5
    assert rows[1][4] is None
    assert rows[1][5] and "口径不同" in rows[1][5]
    assert rows[1][5].count("口径不同") == 1

    # Also verify: an existing unlabeled row WITHOUT a verifiable House formula is NEVER hijacked
    cand2 = ws / "model" / "PDD-model-v02.xlsx"
    _make_pdd_workbook(cand2, eps_label="Diluted EPADS (每 ADS)")
    wb2 = openpyxl.load_workbook(cand2)
    vs2 = wb2.create_sheet("vs Consensus")
    for idx, h in enumerate(headers, start=1):
        vs2.cell(1, idx, h)
    vs2.cell(2, 1, "4Q26E")
    vs2.cell(2, 2, "每股收益")
    vs2.cell(2, 4, 17.0)
    wb2.save(cand2)
    wb2.close()

    model_consensus.write_consensus_snapshot(
        model_path=cand2,
        consensus_data={
            "basis": {"currency": "RMB"},
            "items": [
                {"period": "4Q26E", "metric": "每股收益", "consensus": 17.5, "share_basis": "ads"},
                {"period": "4Q26E", "metric": "每股收益", "consensus": 4.5, "share_basis": "ordinary"},
            ],
        },
        skip_recalc=True,
    )
    wb2_chk = openpyxl.load_workbook(cand2, data_only=False)
    try:
        vs2_chk = wb2_chk["vs Consensus"]
        rows2 = [
            (vs2_chk.cell(r, 1).value, vs2_chk.cell(r, 2).value, vs2_chk.cell(r, 4).value, vs2_chk.cell(r, 5).value, vs2_chk.cell(r, 8).value)
            for r in range(2, vs2_chk.max_row + 1)
            if vs2_chk.cell(r, 1).value is not None
        ]
    finally:
        wb2_chk.close()

    # Old ambiguous row 2 left untouched; ADS and ordinary each get their own row
    assert rows2[0][:3] == ("4Q26E", "每股收益", 17.0)
    assert rows2[1][:4] == ("4Q26E", "每股收益（每 ADS）", 17.5, None)
    assert rows2[2][:4] == ("4Q26E", "每股收益（每股）", 4.5, None)
    assert rows2[2][4] and "口径不同" in rows2[2][4]

    # Also verify: an existing mis-wired ordinary row pointing to ADS formula has its bogus diff cleared
    cand3 = ws / "model" / "PDD-model-v03.xlsx"
    _make_pdd_workbook(cand3, eps_label="Diluted EPADS (每 ADS)")
    wb3 = openpyxl.load_workbook(cand3)
    vs3 = wb3.create_sheet("vs Consensus")
    for idx, h in enumerate(headers, start=1):
        vs3.cell(1, idx, h)
    vs3.cell(2, 1, "4Q26E")
    vs3.cell(2, 2, "每股收益（每股）")
    vs3.cell(2, 3, "='Model - PDD'!B4")
    vs3.cell(2, 4, 4.4)
    vs3.cell(2, 5, "=(C2-D2)/ABS(D2)")
    wb3.save(cand3)
    wb3.close()

    model_consensus.write_consensus_snapshot(
        model_path=cand3,
        consensus_data={
            "basis": {"currency": "RMB"},
            "items": [{"period": "4Q26E", "metric": "每股收益", "consensus": 4.5, "share_basis": "ordinary"}],
        },
        skip_recalc=True,
    )
    wb3_chk = openpyxl.load_workbook(cand3, data_only=False)
    try:
        vs3_chk = wb3_chk["vs Consensus"]
        assert vs3_chk["D2"].value == 4.5
        assert vs3_chk["E2"].value is None
        assert vs3_chk["H2"].value and "口径不同" in str(vs3_chk["H2"].value)
    finally:
        wb3_chk.close()


def test_item2_rationale_metric_key_consistent_between_snapshot_and_diff(
    tmp_path: Path,
) -> None:
    """R2 #2: write-snapshot and diff share the same basis-aware metric key so rationales
    entered in Excel on 每股收益（每 ADS）/ 每股收益（每股） rows are read back without cross-talk."""
    ws = tmp_path / "ws_item2_rat"
    rdir = ws / "research" / "2026-11-29-model-PDD"
    cand = ws / "model" / "PDD-model-v01.xlsx"
    _make_pdd_workbook(cand, eps_label="Diluted EPADS (每 ADS)")

    # Add a second ordinary EPS row on Model - PDD so both ADS and ordinary align in diff
    wb_m = openpyxl.load_workbook(cand)
    ws_m = wb_m["Model - PDD"]
    ws_m["A5"] = "Diluted EPS (每股)"
    ws_m["B5"] = 4.5
    ws_m["C5"] = 18.0
    wb_m.save(cand)
    wb_m.close()

    consensus_payload = {
        "basis": {"currency": "RMB", "eps_type": "diluted", "unit_scale": 1e6},
        "items": [
            {"period": "4Q26E", "metric": "每股收益", "consensus": 12.0, "share_basis": "ads"},
            {"period": "4Q26E", "metric": "每股收益", "consensus": 3.0, "share_basis": "ordinary"},
        ],
    }
    model_consensus.write_consensus_snapshot(
        model_path=cand,
        consensus_data=consensus_payload,
        skip_recalc=True,
    )

    # Analyst fills distinct rationales in Excel for the two basis rows
    wb_e = openpyxl.load_workbook(cand)
    vs = wb_e["vs Consensus"]
    for r in range(2, vs.max_row + 1):
        lbl = str(vs.cell(r, 2).value or "")
        if "每 ADS" in lbl:
            vs.cell(r, 8, "ADS口径：Temu 补贴退坡慢于市场预期")
        elif "每股" in lbl:
            vs.cell(r, 8, "每股口径：普通股股本稀释节奏差异")
    wb_e.save(cand)
    wb_e.close()

    # Re-run diff with the original JSON (no inline rationale) -> both rationales must be read back
    diff1 = model_consensus.compute_consensus_diff(
        model_path=cand,
        ticker="PDD",
        research_dir=rdir,
        consensus_data=consensus_payload,
    )
    assert diff1["exceeds_count"] == 2
    assert diff1["missing_rationale_count"] == 0
    by_sb = {it["share_basis"]: it for it in diff1["items"]}
    assert by_sb["ads"]["rationale"] == "ADS口径：Temu 补贴退坡慢于市场预期"
    assert by_sb["ads"]["missing_rationale"] is False
    assert by_sb["ordinary"]["rationale"] == "每股口径：普通股股本稀释节奏差异"
    assert by_sb["ordinary"]["missing_rationale"] is False

    # Clear ONLY the ordinary row's rationale -> ADS rationale must NOT leak into ordinary
    wb_e2 = openpyxl.load_workbook(cand)
    vs2 = wb_e2["vs Consensus"]
    for r in range(2, vs2.max_row + 1):
        lbl = str(vs2.cell(r, 2).value or "")
        if "（每股）" in lbl:
            vs2.cell(r, 8).value = None
    wb_e2.save(cand)
    wb_e2.close()

    diff2 = model_consensus.compute_consensus_diff(
        model_path=cand,
        ticker="PDD",
        research_dir=rdir,
        consensus_data=consensus_payload,
    )
    assert diff2["exceeds_count"] == 2
    assert diff2["missing_rationale_count"] == 1
    by_sb2 = {it["share_basis"]: it for it in diff2["items"]}
    assert by_sb2["ads"]["rationale"] == "ADS口径：Temu 补贴退坡慢于市场预期"
    assert by_sb2["ads"]["missing_rationale"] is False
    assert by_sb2["ordinary"]["rationale"] == ""
    assert by_sb2["ordinary"]["missing_rationale"] is True
