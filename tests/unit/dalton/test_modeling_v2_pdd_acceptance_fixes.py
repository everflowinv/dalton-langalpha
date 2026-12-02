"""Regression tests for lane 167 PDD modeling v2 acceptance fixes (items 1-3)."""

from __future__ import annotations

import ast
import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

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


# ---------------------------------------------------------------------------
# Item 3: research-host /mcp/federated & /mcp/estimates Bearer token in sandbox
# ---------------------------------------------------------------------------
