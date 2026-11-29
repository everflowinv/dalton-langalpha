"""Unit tests for Modeling v2 P1a:
- Server-side historical disclosure number verification (`check_model_numbers`),
- Workflow read-only attachment injection (`attachFiles` + controlled truncation),
- Zero-tool independent model reviewer (`dalton-model-reviewer`, `tools == []`),
- Dynamic cross-family reviewer model selection + single-family fallback (`未能异族审查`),
- P1 Stages 4 & 5 wired into `modeling_stages.js` (including `report_revision` version chaining),
- Acceptance follow-ups 3a (subscription `$0` pool quota retry once), 3b (receipt `temp_files` cleanup),
  and 3c (`consensus-diff` EPS unit & quarterly/annual split).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec, patch

import openpyxl
import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
MODEL_SCRIPTS_DIR = REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-model" / "scripts"
if str(MODEL_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(MODEL_SCRIPTS_DIR))

import model_check  # noqa: E402
import model_consensus  # noqa: E402
import model_edit  # noqa: E402


class _LocalWorkspaceBackend:
    """Minimal workspace backend interface for autospec-backed tests."""

    def __init__(self, root: Path) -> None:
        self.workspace_dir = str(root)
        self._root = root

    async def aread_bytes(self, path: str) -> bytes | None:
        p = self._root / path.lstrip("/")
        return p.read_bytes() if p.is_file() else None

    async def aread_text(self, path: str) -> str | None:
        p = self._root / path.lstrip("/")
        return p.read_text(encoding="utf-8") if p.is_file() else None

    async def awrite_text(self, path: str, content: str) -> bool:
        p = self._root / path.lstrip("/")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return True


def _make_backend_autospec(root: Path) -> Any:
    impl = _LocalWorkspaceBackend(root)
    spec = create_autospec(_LocalWorkspaceBackend, instance=True)
    spec.workspace_dir = str(root)
    spec.aread_bytes.side_effect = impl.aread_bytes
    spec.aread_text.side_effect = impl.aread_text
    spec.awrite_text.side_effect = impl.awrite_text
    return spec


def _create_sample_model(
    path: Path,
    *,
    q3_rev: float = 100.0,
    q3_op: float = 25.0,
    q3_ni: float = 120.0,
    fy26e_rev_formula: str = "=E2*1.1",
    dyn_formula: str | None = None,
    eps_label: str = "Diluted EPADS (每 ADS)",
    q4_eps: float = 10.0,
    fy26_eps: float = 40.0,
) -> str:
    """Create a realistic minimal company workbook with historical, derived-quarter, and forecast columns."""
    path.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Model - PDD"
    ws["A1"] = "RMB MM"
    ws["E1"] = "2Q26"
    ws["F1"] = "3Q26"
    ws["G1"] = "4Q26E"
    ws["H1"] = "FY2026E"
    ws["I1"] = "Notes"

    ws["A2"] = "Total Revenue"
    ws["E2"] = 90.0
    ws["F2"] = q3_rev
    ws["G2"] = fy26e_rev_formula
    ws["H2"] = "=E2+F2+G2"
    ws["I2"] = "< 3Q26 6-K"

    ws["A3"] = "Operating Income"
    ws["E3"] = 20.0
    ws["F3"] = q3_op
    ws["G3"] = "=G2*0.25"
    ws["H3"] = "=E3+F3+G3"
    ws["I3"] = "< 3Q26 6-K"

    ws["A4"] = "Net Income"
    ws["E4"] = 60.0
    ws["F4"] = q3_ni
    ws["G4"] = "=G3*0.8"
    ws["H4"] = "=E4+F4+G4"
    ws["I4"] = "< 累计拆单季 Q3=9M-H1"

    ws["A5"] = eps_label
    ws["E5"] = 8.0
    ws["F5"] = 9.0
    ws["G5"] = q4_eps
    ws["H5"] = fy26_eps
    ws["I5"] = "< per ADS"

    if dyn_formula:
        ws["A6"] = "Dynamic Check Row"
        ws["G6"] = dyn_formula

    cl = wb.create_sheet("README & Changelog")
    cl["A1"] = "Version"
    cl["B1"] = "Date"
    cl["C1"] = "Summary"
    cl["A2"] = "v01"
    cl["B2"] = "2026-11-29"
    cl["C2"] = "Updated 3Q26 actuals and 4Q26E forecast"

    wb.save(path)
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_matching_consensus(
    ws: Path,
    rdir: Path,
    model_path: Path,
    model_sha: str,
) -> None:
    dump = rdir / "model_dump"
    dump.mkdir(parents=True, exist_ok=True)
    cd = {
        "schema_version": 1,
        "status": "ok",
        "ticker": "PDD",
        "model_path": str(model_path),
        "model_sha256": model_sha,
        "items": [],
        "exceeds_count": 0,
        "missing_rationale_count": 0,
    }
    (dump / "consensus-diff.json").write_text(json.dumps(cd), encoding="utf-8")
    (dump / "consensus-diff.md").write_text(
        f"# House vs Consensus Diff (PDD)\n\n- sha256: `{model_sha}`\n",
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# 1. Server-side check_model_numbers: unit error, derived-quarter error,
#    MISSING_EVIDENCE on unavailable sources, and capability gating
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_check_model_numbers_catches_unit_and_derived_diff_errors_and_core_gating(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§7.2 #2: unit transcription error (1000x) and Q3=9M-H1 arithmetic diff error both report FAIL;
    fixing them clears FAIL to 0; unavailable source records MISSING_EVIDENCE (never FAIL);
    DALTON_PROFILE=core excludes Everflow research_host and uses public dalton_sec."""
    from src.dalton.tools import DALTON_TOOL_REGISTRY
    from src.dalton.tools.model_audit_tools import run_check_model_numbers

    # Registered in DALTON_TOOL_REGISTRY as CORE_CAPABILITY
    reg_entries = [e for e in DALTON_TOOL_REGISTRY if "check_model_numbers" in e.tool_names]
    assert len(reg_entries) == 1
    assert reg_entries[0].capability is None  # CORE_CAPABILITY

    monkeypatch.setenv("DALTON_PROFILE", "core")
    ws = tmp_path / "ws"
    rdir = ws / "research" / "2026-11-29-model-PDD"
    dump = rdir / "model_dump"
    dump.mkdir(parents=True, exist_ok=True)

    # Inject: (1) 3Q26 Total Revenue written as 100,000 in RMB MM table when disclosure is 100,000 thousand (=100 MM) -> unit_mismatch FAIL
    #         (2) 3Q26 Net Income derived as Q3 = 9M(300 MM) - H1(180 MM) = 120 MM, model wrote 150 MM -> derived_quarter_diff_error FAIL
    #         (3) 3Q26 Operating Income has NO disclosed fact -> MISSING_EVIDENCE (never FAIL)
    cand = ws / "model" / "PDD-model-v01.xlsx"
    sha_bad = _create_sample_model(cand, q3_rev=100_000.0, q3_op=25.0, q3_ni=150.0)
    (dump / "coord_map.json").write_text(
        json.dumps(
            {
                "rollover_actual_cols": {"Model - PDD": ["F"]},
                "rollover_actual_cells": {"Model - PDD": ["F2", "F3", "F4"]},
                "touched_cells": {"Model - PDD": ["F2", "F3", "F4", "G2"]},
            }
        ),
        encoding="utf-8",
    )

    sec_facts = [
        {
            "metric": "Total Revenue",
            "period": "3Q26",
            "value": 100_000.0,
            "unit_scale": 1e3,
            "source": "dalton_sec",
            "citation": "SEC 6-K 3Q26 (in thousands)",
        },
        {
            "metric": "Net Income",
            "period": "9M2026",
            "value": 300.0,
            "unit_scale": 1e6,
            "source": "dalton_sec",
            "citation": "SEC 6-K 9M2026",
        },
        {
            "metric": "Net Income",
            "period": "6M2026",
            "value": 180.0,
            "unit_scale": 1e6,
            "source": "dalton_sec",
            "citation": "SEC 6-K H1 2026",
        },
    ]

    backend = _make_backend_autospec(ws)
    res_bad = await run_check_model_numbers(
        model_path="model/PDD-model-v01.xlsx",
        ticker="PDD",
        research_dir="research/2026-11-29-model-PDD",
        backend=backend,
        sec_facts=sec_facts,
        provenance_records={},
    )
    assert res_bad["ok"] is True
    assert res_bad["model_sha256"] == sha_bad
    assert res_bad["counts"]["FAIL"] == 2
    assert res_bad["counts"]["MISSING_EVIDENCE"] >= 1
    assert "dalton_sec" in res_bad["sources_enabled"]
    assert "research_host" not in res_bad["sources_enabled"]

    audit_json = json.loads((dump / "model-audit.json").read_text(encoding="utf-8"))
    audit_md = (dump / "model-audit.md").read_text(encoding="utf-8")
    assert audit_json["model_sha256"] == sha_bad
    assert sha_bad[:12] in audit_md
    by_cell = {it["cell"]: it for it in audit_json["items"]}
    assert by_cell["F2"]["verdict"] == "FAIL"
    assert by_cell["F2"]["failure_type"] == "unit_mismatch"
    assert by_cell["F4"]["verdict"] == "FAIL"
    assert by_cell["F4"]["failure_type"] == "derived_quarter_diff_error"
    assert by_cell["F3"]["verdict"] == "MISSING_EVIDENCE"

    # Now fix both cells (F2=100 MM, F4=120 MM) -> FAIL drops to 0, PASS == 2
    sha_good = _create_sample_model(cand, q3_rev=100.0, q3_op=25.0, q3_ni=120.0)
    res_good = await run_check_model_numbers(
        model_path="model/PDD-model-v01.xlsx",
        ticker="PDD",
        research_dir="research/2026-11-29-model-PDD",
        backend=backend,
        sec_facts=sec_facts,
        provenance_records={},
    )
    assert res_good["ok"] is True
    assert res_good["model_sha256"] == sha_good
    assert res_good["counts"]["FAIL"] == 0
    assert res_good["counts"]["PASS"] == 2
    assert res_good["counts"]["MISSING_EVIDENCE"] >= 1


# ---------------------------------------------------------------------------
# 2. P1 Stages 4 & 5 in modeling_stages.js:
#    - audit FAIL fixed in 1 round -> pass
#    - first-time audit timeout -> delivered_with_open_issues & verify-done passes
#    - report_revision version chaining (forecast-only reuse vs historical touched)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_workflow_audit_fail_fixed_in_one_round_and_first_audit_timeout(
    tmp_path: Path,
) -> None:
    """§7.2 #2: Stage 4 FAIL triggers fix round 1 and converges to pass;
    first-time Stage 4 timeout (model-audit.json never created) delivers as
    delivered_with_open_issues and passes model_check.py verify-done."""
    from ptc_agent.agent.middleware.background_subagent.workflow.engine import (
        WorkflowHost,
        WorkflowLimits,
        run_workflow_script,
    )
    from ptc_agent.agent.middleware.background_subagent.workflow.prebuilt import (
        read_assembled_workflow_file,
    )

    script = read_assembled_workflow_file(REPO_ROOT / "workflows" / "company-model" / "workflow.js")
    r_rel = "research/2026-11-29-model-PDD"

    # --- Case A: Audit FAIL on round 0 -> fixed in round 1 -> PASS ---
    ws_a = tmp_path / "ws_a"
    rdir_a = ws_a / r_rel
    cand_a = ws_a / "model" / "PDD-model-v01.xlsx"
    sha_r0 = _create_sample_model(cand_a, q3_rev=100_000.0, q3_ni=150.0)
    _write_matching_consensus(ws_a, rdir_a, cand_a, sha_r0)
    cm_a = rdir_a / "model_dump" / "coord_map.json"
    cm_a.write_text(json.dumps({"touched_cells": {"Model - PDD": ["F2", "F4"]}}), encoding="utf-8")

    state_a = {"sha": sha_r0, "round": 0}
    dispatched_a: list[tuple[str, dict[str, Any]]] = []

    host_a = create_autospec(WorkflowHost, instance=True)

    async def _agent_a(prompt: str, opts: dict[str, Any]) -> Any:
        lbl = str(opts.get("label") or "")
        dispatched_a.append((lbl, dict(opts)))
        if lbl == "建模准备":
            return {
                "files": [f"{r_rel}/model_dump/PDD-fingerprint.json"],
                "summary": "prep",
                "mode": "build",
                "baseline_path": None,
                "baseline_sha256": None,
                "fingerprint_path": f"{r_rel}/model_dump/PDD-fingerprint.json",
                "consensus_path": None,
                "planned_output_path": "model/PDD-model-v01.xlsx",
            }
        if lbl == "读取运行ID":
            return {"run_id": "run-p1-fix1"}
        if lbl == "模型构建与落盘":
            return {
                "files": ["model/PDD-model-v01.xlsx", f"{r_rel}/model_dump/coord_map.json"],
                "summary": "built",
                "candidate_path": "model/PDD-model-v01.xlsx",
                "model_sha256": state_a["sha"],
                "recalc_status": "ok",
            }
        if lbl == "核验候选落盘":
            return {
                "path": "model/PDD-model-v01.xlsx",
                "exists": True,
                "readable": True,
                "model_sha256": state_a["sha"],
                "run_matched": True,
            }
        if lbl == "一致预期对照":
            return {
                "files": [
                    "model/PDD-model-v01.xlsx",
                    f"{r_rel}/model_dump/consensus-diff.md",
                    f"{r_rel}/model_dump/consensus-diff.json",
                ],
                "summary": "cons ok",
                "candidate_path": "model/PDD-model-v01.xlsx",
                "model_sha256": state_a["sha"],
                "recalc_status": "ok",
                "consensus_status": "ok",
                "consensus_diff_generated": True,
            }
        if lbl in ("模型本轮范围检查", "模型本轮范围复查 1"):
            return {
                "files": [
                    f"{r_rel}/model_dump/model-check.md",
                    f"{r_rel}/model_dump/model-review-pack.md",
                    f"{r_rel}/model_dump/model-verification.json",
                ],
                "summary": "0 check actionable",
                "readable": True,
                "final_status": "pass",
                "model_sha256": state_a["sha"],
                "actionable_count": 0,
                "actionable_issues": [],
                "baseline_legacy_issues": [],
                "missing_evidence_issues": [],
                "not_applicable_issues": [],
                "missing_required_sheets": [],
                "remaining_issues_path": None,
                "summary_10lines": "summary",
            }
        if lbl == "模型数字核验":
            return {
                "files": [f"{r_rel}/model_dump/model-audit.json", f"{r_rel}/model_dump/model-audit.md"],
                "summary": "2 FAIL",
                "audit_json_path": f"{r_rel}/model_dump/model-audit.json",
                "audit_md_path": f"{r_rel}/model_dump/model-audit.md",
                "model_sha256": state_a["sha"],
                "pass_count": 0,
                "fail_count": 2,
                "missing_evidence_count": 1,
                "fail_items": ["Model - PDD!F2 单位抄错", "Model - PDD!F4 差分算错"],
                "missing_evidence_items": ["Model - PDD!F3 未披露"],
            }
        if lbl == "模型独立审查":
            assert opts.get("agentType") == "dalton-model-reviewer"
            assert opts.get("reviewDraft") == "model/PDD-model-v01.xlsx"
            assert f"{r_rel}/model_dump/model-review-pack.md" in (opts.get("attachFiles") or [])
            return {
                "verdict": "pass",
                "summary": "结构与假设无额外问题",
                "must_fix": [],
                "notes": ["缺证据：3Q26 营业利润细分未披露"],
            }
        if lbl == "模型修改 1":
            assert "Model - PDD!F2 单位抄错" in prompt
            assert "Model - PDD!F4 差分算错" in prompt
            state_a["sha"] = _create_sample_model(cand_a, q3_rev=100.0, q3_ni=120.0)
            _write_matching_consensus(ws_a, rdir_a, cand_a, state_a["sha"])
            return {
                "files": [
                    "model/PDD-model-v01.xlsx",
                    f"{r_rel}/model_dump/consensus-diff.md",
                    f"{r_rel}/model_dump/consensus-diff.json",
                ],
                "summary": "fixed F2 & F4",
                "candidate_path": "model/PDD-model-v01.xlsx",
                "model_sha256": state_a["sha"],
                "recalc_status": "ok",
                "consensus_diff_generated": True,
            }
        if lbl == "模型数字复核 1":
            return {
                "files": [f"{r_rel}/model_dump/model-audit.json", f"{r_rel}/model_dump/model-audit.md"],
                "summary": "all pass",
                "audit_json_path": f"{r_rel}/model_dump/model-audit.json",
                "audit_md_path": f"{r_rel}/model_dump/model-audit.md",
                "model_sha256": state_a["sha"],
                "pass_count": 2,
                "fail_count": 0,
                "missing_evidence_count": 1,
                "fail_items": [],
                "missing_evidence_items": [],
            }
        if lbl == "模型独立复查 1":
            return {"verdict": "pass", "summary": "通过", "must_fix": [], "notes": []}
        raise AssertionError(f"unexpected label: {lbl}")

    host_a.agent.side_effect = _agent_a
    host_a.phase.side_effect = lambda _t: None
    host_a.log.side_effect = lambda _m: None

    outcome_a = await run_workflow_script(
        script,
        {
            "ticker": "PDD",
            "company": "PDD Holdings",
            "workspace_dir": ".",
            "as_of": "2026-11-29",
            "progress_path": f"{r_rel}/.progress.json",
        },
        host_a,
        WorkflowLimits(memory_limit_mb=64, cpu_budget_s=10.0),
    )
    assert outcome_a.status == "completed", outcome_a.error
    assert outcome_a.result["ok"] is True
    assert outcome_a.result["status"] == "pass"
    assert outcome_a.result["fix_rounds"] == 1
    assert any(lbl == "模型数字核验" for lbl, _ in dispatched_a)
    assert any(lbl == "模型独立审查" for lbl, _ in dispatched_a)
    assert any(lbl == "模型修改 1" for lbl, _ in dispatched_a)
    assert any(lbl == "模型数字复核 1" for lbl, _ in dispatched_a)

    # --- Case B: First-time audit timeout (model-audit.json NEVER created) -> verify-done passes ---
    ws_b = tmp_path / "ws_b"
    rdir_b = ws_b / r_rel
    cand_b = ws_b / "model" / "PDD-model-v01.xlsx"
    sha_b = _create_sample_model(cand_b, q3_rev=100.0, q3_ni=120.0)
    _write_matching_consensus(ws_b, rdir_b, cand_b, sha_b)
    (rdir_b / "model_dump" / "coord_map.json").write_text(
        json.dumps({"touched_cells": {"Model - PDD": ["F2"]}}), encoding="utf-8"
    )
    # Write real check + review-pack + ledger via model_check
    model_check.write_check_and_ledger(
        workspace_dir=ws_b,
        ticker="PDD",
        research_dir=rdir_b,
        candidate_path=cand_b,
        coord_map_path=rdir_b / "model_dump" / "coord_map.json",
        run_id="run-audit-timeout",
        workflow="company-model",
        mode="build",
        enabled_stages=["check", "consensus", "audit", "review"],
    )
    # Stage 4 timed out (model-audit.json never created!), Stage 5 passed in single-family core mode
    upd = model_check.update_p1_ledger(
        workspace_dir=ws_b,
        ticker="PDD",
        research_dir=rdir_b,
        candidate_path=cand_b,
        enabled_stages=["check", "consensus", "audit", "review"],
        audit_failed=True,
        review_result={"verdict": "pass", "summary": "ok", "must_fix": [], "notes": ["缺证据：数字核验超时"]},
        review_mode="same_family_fallback",
        review_note="未能异族审查（核心安装仅单一模型家族可用）",
        run_id="run-audit-timeout",
    )
    assert upd["final_status"] == "delivered_with_open_issues"
    assert "audit" in upd["failed_stages"]
    assert not (rdir_b / "model_dump" / "model-audit.json").exists()

    vd = model_check.verify_done(
        workspace_dir=ws_b,
        ticker="PDD",
        research_dir=rdir_b,
        expected_run_id="run-audit-timeout",
        expected_workflow="company-model",
    )
    assert vd["ok"] is True, vd["errors"]
    assert vd["final_status"] == "delivered_with_open_issues"
    assert "audit" in vd["failed_stages"]


def test_p1_report_revision_audit_version_chaining(tmp_path: Path) -> None:
    """§7.2 #2: report_revision touching ONLY forecast cells validly reuses prior passed
    model-audit.json; report_revision touching historical actual cells MUST re-run
    check_model_numbers or verify_done rejects the stale audit hash."""
    ws = tmp_path / "ws_rev"
    rdir = ws / "research" / "2026-11-29-fc"
    dump = rdir / "model_dump"
    dump.mkdir(parents=True, exist_ok=True)

    # Round 1: initial modeling passed with model-audit.json bound to v01
    v01 = ws / "model" / "PDD-model-v01.xlsx"
    sha_v01 = _create_sample_model(v01, q3_rev=100.0, q3_ni=120.0)
    _write_matching_consensus(ws, rdir, v01, sha_v01)
    cm_path = dump / "coord_map.json"
    cm_path.write_text(json.dumps({"touched_cells": {"Model - PDD": ["F2", "G2"]}}), encoding="utf-8")

    model_check.write_check_and_ledger(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir,
        candidate_path=v01,
        coord_map_path=cm_path,
        run_id="run-rev-1",
        workflow="company-model",
        mode="update",
        enabled_stages=["check", "consensus", "audit", "review"],
    )
    (dump / "model-audit.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "ticker": "PDD",
                "model_path": "model/PDD-model-v01.xlsx",
                "model_sha256": sha_v01,
                "counts": {"PASS": 2, "FAIL": 0, "MISSING_EVIDENCE": 0},
                "items": [],
            }
        ),
        encoding="utf-8",
    )
    (dump / "model-audit.md").write_text(
        f"# Model Audit\n- model_sha256: `{sha_v01}`\n", encoding="utf-8"
    )
    model_check.update_p1_ledger(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir,
        candidate_path=v01,
        enabled_stages=["check", "consensus", "audit", "review"],
        review_result={"verdict": "pass", "summary": "ok", "must_fix": [], "notes": []},
        review_mode="cross_family",
        run_id="run-rev-1",
    )

    # Scenario A: report_revision modifies ONLY forecast cell G2 (zero historical cells touched) -> reuses v01 audit
    v02 = ws / "model" / "PDD-model-v02.xlsx"
    sha_v02 = _create_sample_model(v02, q3_rev=100.0, q3_ni=120.0, fy26e_rev_formula="=E2*1.15")
    _write_matching_consensus(ws, rdir, v02, sha_v02)
    cm_path.write_text(json.dumps({"touched_cells": {"Model - PDD": ["G2"]}}), encoding="utf-8")

    assert model_check._coord_map_touched_historical_cells(v02, json.loads(cm_path.read_text()), ticker="PDD") == []

    model_check.write_check_and_ledger(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir,
        candidate_path=v02,
        baseline_path=v01,
        coord_map_path=cm_path,
        run_id="run-rev-1",
        workflow="company-model",
        mode="update",
        kind="report_revision",
        append_revision=True,
        enabled_stages=["check", "consensus", "audit"],
    )
    model_check.update_p1_ledger(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir,
        candidate_path=v02,
        enabled_stages=["check", "consensus", "audit"],
        audit_reused_sha=sha_v01,
        run_id="run-rev-1",
    )
    vd_forecast = model_check.verify_done(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir,
        expected_run_id="run-rev-1",
        expected_workflow="company-model",
    )
    assert vd_forecast["ok"] is True, vd_forecast["errors"]

    # Scenario B: report_revision touches historical cell F2, but model-audit.json is still v01 -> MUST fail verify_done
    cm_path.write_text(json.dumps({"touched_cells": {"Model - PDD": ["F2", "G2"]}}), encoding="utf-8")
    assert "Model - PDD!F2" in model_check._coord_map_touched_historical_cells(
        v02, json.loads(cm_path.read_text()), ticker="PDD"
    )
    vd_stale = model_check.verify_done(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir,
        expected_run_id="run-rev-1",
        expected_workflow="company-model",
    )
    assert vd_stale["ok"] is False
    assert any("modified historical cells" in e for e in vd_stale["errors"])

    # Re-running model-audit for v02 closes verification cleanly
    (dump / "model-audit.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "ticker": "PDD",
                "model_path": "model/PDD-model-v02.xlsx",
                "model_sha256": sha_v02,
                "counts": {"PASS": 2, "FAIL": 0, "MISSING_EVIDENCE": 0},
                "items": [],
            }
        ),
        encoding="utf-8",
    )
    (dump / "model-audit.md").write_text(
        f"# Model Audit\n- model_sha256: `{sha_v02}`\n", encoding="utf-8"
    )
    model_check.update_p1_ledger(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir,
        candidate_path=v02,
        enabled_stages=["check", "consensus", "audit"],
        run_id="run-rev-1",
    )
    vd_fresh = model_check.verify_done(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir,
        expected_run_id="run-rev-1",
        expected_workflow="company-model",
    )
    assert vd_fresh["ok"] is True, vd_fresh["errors"]


# ---------------------------------------------------------------------------
# 3. Zero-tool reviewer (tools == []), attachFiles + controlled truncation,
#    model-review-pack.md, cross-family selection & single-family fallback
# ---------------------------------------------------------------------------


def test_p1_toolless_model_reviewer_compiles_with_empty_tools_and_excluded_from_static_pin(
    tmp_path: Path,
) -> None:
    """§7.2 #3: dalton-model-reviewer.md parses cleanly without warnings, compiles to
    tools == [], and apply_role_models.py refuses to pin a static model: onto it."""
    from ptc_agent.agent.subagents.compiler import SubagentCompiler
    from ptc_agent.agent.subagents.merge import plugin_definition
    from scripts.dalton import apply_role_models
    from src.server.services.plugins.agents import read_agent

    agent_md = REPO_ROOT / "plugins" / "dalton" / "agents" / "dalton-model-reviewer.md"
    assert agent_md.is_file()
    raw = agent_md.read_bytes()
    plan = read_agent("dalton-model-reviewer", raw)
    assert plan.skip_code is None
    assert plan.diagnostics == []
    assert plan.fields.get("tools") == []
    assert plan.fields.get("toolless") is True
    assert "model" not in plan.fields  # dynamically selected, never static

    defn = plugin_definition(plan.row, bundled=True)
    assert defn.tools == []
    assert defn.memory is False

    dummy_tool = SimpleNamespace(name="Read")
    compiler = SubagentCompiler(
        tool_sets={
            "filesystem": [dummy_tool],
            "bash": [SimpleNamespace(name="Bash")],
            "execute_code": [SimpleNamespace(name="ExecuteCode")],
            "web_search": [SimpleNamespace(name="WebSearch")],
        }
    )
    compiled = compiler.compile(defn)
    assert compiled["name"] == "dalton-model-reviewer"
    assert compiled["tools"] == []

    # apply_role_models must refuse to overwrite dalton-model-reviewer.md
    copy_md = tmp_path / "dalton-model-reviewer.md"
    copy_md.write_bytes(raw)
    assert apply_role_models._update_reviewer_frontmatter_model(copy_md, "gpt-6.2-sol-oauth") is False
    assert "model:" not in copy_md.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_p1_driver_attach_files_injection_controlled_truncation_and_missing_marker(
    tmp_path: Path,
) -> None:
    """§7.2 #3 & §8.6: validate_dispatch validates attachFiles; _inject_attached_files reads
    read-only files, marks missing files, preserves model-review-pack.md, truncates oversized
    files 70%/30% with explicit Chinese truncation notice, and stays within max_prompt_chars."""
    from ptc_agent.agent.middleware.background_subagent.workflow.driver import (
        _inject_attached_files,
    )
    from ptc_agent.agent.middleware.background_subagent.workflow.validation import (
        DispatchValidationError,
        check_prompt_cap,
        compose_child_prompt,
        validate_dispatch,
    )
    from src.config.models import WorkflowOrchestrationConfig

    caps = WorkflowOrchestrationConfig(max_prompt_chars=6000)
    assert WorkflowOrchestrationConfig().max_prompt_chars == 400_000

    # Validation rejects traversal & absolute paths
    for bad_attach in ([], ["../secret.md"], ["/etc/passwd"], ["a.md"] * 11):
        with pytest.raises(DispatchValidationError):
            validate_dispatch(
                prompt="review",
                opts={"agentType": "dalton-model-reviewer", "attachFiles": bad_attach},
                known_subagent_types=["dalton-model-reviewer"],
                default_subagent_type="general-purpose",
                caps=caps,
            )

    ws = tmp_path / "ws_att"
    dump = ws / "research" / "2026-11-29-model-PDD" / "model_dump"
    dump.mkdir(parents=True, exist_ok=True)
    pack_text = "# Review Pack\nHEAD_PACK_MARKER\nTAIL_PACK_MARKER"
    check_text = "CHK_HEAD_" + ("X" * 8000) + "_CHK_TAIL"
    cons_text = "# Consensus Diff\nshort diff table"
    (dump / "model-review-pack.md").write_text(pack_text, encoding="utf-8")
    (dump / "model-check.md").write_text(check_text, encoding="utf-8")
    (dump / "consensus-diff.md").write_text(cons_text, encoding="utf-8")
    # model-audit.md intentionally omitted to test missing marker!

    backend = _make_backend_autospec(ws)
    files = [
        "research/2026-11-29-model-PDD/model_dump/model-review-pack.md",
        "research/2026-11-29-model-PDD/model_dump/model-check.md",
        "research/2026-11-29-model-PDD/model_dump/model-audit.md",
        "research/2026-11-29-model-PDD/model_dump/consensus-diff.md",
    ]
    rec = validate_dispatch(
        prompt="请审查模型",
        opts={
            "agentType": "dalton-model-reviewer",
            "attachFiles": files,
            "schema": {"type": "object", "properties": {"verdict": {"type": "string"}}},
        },
        known_subagent_types=["dalton-model-reviewer"],
        default_subagent_type="general-purpose",
        caps=caps,
    )
    assert rec["attach_files"] == files

    injected, meta = await _inject_attached_files(
        backend,
        rec["attach_files"],
        raw_prompt=rec["raw_prompt"],
        schema=rec["schema"],
        caps=caps,
    )
    final_prompt = compose_child_prompt(injected, rec["schema"])
    # Must pass check_prompt_cap with 2,000-char retry reserve intact!
    check_prompt_cap(final_prompt, caps)
    assert len(final_prompt) <= caps.max_prompt_chars

    # model-review-pack.md preserved verbatim; missing model-audit.md marked; long model-check.md truncated 70/30
    assert "HEAD_PACK_MARKER" in injected and "TAIL_PACK_MARKER" in injected
    assert "[文件未生成：research/2026-11-29-model-PDD/model_dump/model-audit.md]" in injected
    assert "已按 max_prompt_chars 截断" in injected
    assert "CHK_HEAD_" in injected and "_CHK_TAIL" in injected
    by_p = {m["path"]: m for m in meta}
    assert by_p[files[0]]["truncated"] is False
    assert by_p[files[0]]["sha256"] == hashlib.sha256(pack_text.encode("utf-8")).hexdigest()
    assert by_p[files[1]]["truncated"] is True
    assert by_p[files[2]]["exists"] is False


def test_p1_review_pack_includes_summary_drivers_dynamic_deps_and_user_request(
    tmp_path: Path,
) -> None:
    """§6.3: model-review-pack.md binds model_sha256 and contains key summary, driver/changelog,
    INDIRECT/OFFSET formula with upstream/downstream dependency excerpts, forecast samples, and user request."""
    ws = tmp_path / "ws_pack"
    rdir = ws / "research" / "2026-11-29-model-PDD"
    cand = ws / "model" / "PDD-model-v01.xlsx"
    sha = _create_sample_model(cand, dyn_formula='=INDIRECT("G"&2)+E2')
    cm = rdir / "model_dump" / "coord_map.json"
    cm.parent.mkdir(parents=True, exist_ok=True)
    cm.write_text(json.dumps({"touched_cells": {"Model - PDD": ["G2", "G6"]}}), encoding="utf-8")
    _write_matching_consensus(ws, rdir, cand, sha)

    res = model_check.write_check_and_ledger(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir,
        candidate_path=cand,
        coord_map_path=cm,
        workflow="company-model",
        mode="build",
        manual=True,
        user_request="请把 4Q26E 货币化率保持在 4.2% 并核对每 ADS 稀释口径",
    )
    pack = Path(res["review_pack_path"]).read_text(encoding="utf-8")
    assert sha in pack
    assert "INDIRECT" in pack
    assert "README & Changelog" in pack
    assert "Updated 3Q26 actuals" in pack
    assert "<user_verbatim_request>" in pack
    assert "4Q26E 货币化率保持在 4.2%" in pack


@pytest.mark.asyncio
async def test_p1_cross_family_model_selection_and_core_single_family_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """§7.2 #3 & lead decision: pick reviewer from a different family than the ACTUAL
    modeling subagent's effective model; under single-family DALTON_PROFILE=core,
    pick another model in the same family and record '未能异族审查' without blocking."""
    from ptc_agent.agent.subagents.definition import SubagentDefinition
    from ptc_agent.agent.subagents.merge import ResolvedSubagents
    from src.server.services.llm.subagents import resolve_cross_family_model_reviewer

    def _make_roster(gp_model: str | None) -> ResolvedSubagents:
        gp = SubagentDefinition(name="general-purpose", description="gp", model=gp_model, tools=["bash"])
        rev = SubagentDefinition(name="dalton-model-reviewer", description="rev", model=None, tools=[])
        return ResolvedSubagents(
            definitions={"general-purpose": gp, "dalton-model-reviewer": rev},
            enabled=("general-purpose", "dalton-model-reviewer"),
        )

    # Case 1: main turn is gemini, but general-purpose actually runs anthropic -> must pick non-anthropic (e.g. openai/gemini)
    monkeypatch.setenv("DALTON_PROFILE", "everflow")
    roster_1 = _make_roster("claude-opus-5-5-oauth")
    updated_1, meta_1 = await resolve_cross_family_model_reviewer(
        roster_1,
        user_id="u1",
        model_pref={},
        turn_model="gemini-4-neon-high",
        candidates=["claude-sonnet-4-5", "gpt-6.2-sol-oauth", "gemini-4-neon-high"],
        available_models={"claude-opus-5-5-oauth", "claude-sonnet-4-5", "gpt-6.2-sol-oauth", "gemini-4-neon-high"},
    )
    assert meta_1 is not None
    assert meta_1["modeling_model"] == "claude-opus-5-5-oauth"
    assert meta_1["review_mode"] == "cross_family"
    assert meta_1["reviewer_model"] == "gpt-6.2-sol-oauth"
    assert meta_1["reviewer_family"] != meta_1["modeling_family"]
    assert meta_1["review_note"] is None
    assert updated_1.definitions["dalton-model-reviewer"].model == "gpt-6.2-sol-oauth"

    # Case 2: DALTON_PROFILE=core with ONLY one family available (two OpenAI models) ->
    # picks the OTHER model in same family and records "未能异族审查"
    monkeypatch.setenv("DALTON_PROFILE", "core")
    roster_2 = _make_roster("gpt-5.2")
    with patch("src.dalton.publish.review._is_usable_core_fallback", autospec=True, return_value=True):
        updated_2, meta_2 = await resolve_cross_family_model_reviewer(
            roster_2,
            user_id="u-core",
            model_pref={},
            turn_model="gpt-5.2",
            candidates=["gpt-5.2", "gpt-5.2-mini"],
            available_models={"gpt-5.2", "gpt-5.2-mini"},
        )
    assert meta_2 is not None
    assert meta_2["review_mode"] == "same_family_fallback"
    assert meta_2["reviewer_model"] == "gpt-5.2-mini"
    assert meta_2["reviewer_model"] != meta_2["modeling_model"]
    assert meta_2["review_note"] and "未能异族审查" in meta_2["review_note"]
    assert updated_2.definitions["dalton-model-reviewer"].model == "gpt-5.2-mini"


# ---------------------------------------------------------------------------
# 4. Acceptance follow-up 3a: subscription $0 pool quota retry ONCE
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_followup_3a_workflow_quota_cooldown_retries_once_on_subscription_pool(
    tmp_path: Path,
) -> None:
    """3a: When a workflow subagent hits subscription quota cooldown, WorkflowDriver
    picks the next usable model from the authorized $0 subscription pool and retries ONCE;
    if the retry also fails, it stops retrying and returns None for main-session fallback."""
    from ptc_agent.agent.middleware.background_subagent.dispatch import SubagentDispatcher
    from ptc_agent.agent.middleware.background_subagent.middleware import BackgroundSubagentMiddleware
    from ptc_agent.agent.middleware.background_subagent.registry import (
        BackgroundTask,
        BackgroundTaskRegistry,
    )
    from ptc_agent.agent.middleware.background_subagent.workflow.driver import (
        WorkflowDriver,
        WorkflowRunSpec,
    )
    from ptc_agent.agent.middleware.background_subagent.workflow.engine import WorkflowMeta
    from ptc_agent.config.agent import TaskModel
    from src.config.models import WorkflowOrchestrationConfig
    from src.dalton.llm.unattended_fallback import (
        FallbackAdmissionResult,
        SubscriptionAvailability,
    )

    ws = tmp_path / "ws_q"
    ws.mkdir(parents=True, exist_ok=True)
    backend = _make_backend_autospec(ws)

    fallback_client = SimpleNamespace(metadata={"manifest_model": "gpt-6.2-sol-oauth"})
    fallback_tm = TaskModel(
        name="gpt-6.2-sol-oauth",
        display_name="GPT 6.2",
        client=fallback_client,
        guidance=None,
        model=None,
    )

    mw = create_autospec(BackgroundSubagentMiddleware, instance=True)
    mw.model_name_for.return_value = "gemini-4-neon-high"
    mw.model_client_for.return_value = SimpleNamespace(metadata={"manifest_model": "gemini-4-neon-high"})
    mw.fallback_models = ()
    mw.fallback_clients = (("gpt-6.2-sol-oauth", fallback_client),)
    mw.task_models = None

    dispatcher = create_autospec(SubagentDispatcher, instance=True)
    dispatcher.middleware = mw
    dispatcher.subagent_types = ["general-purpose"]

    dispatch_calls: list[Any] = []

    async def _run_case(second_succeeds: bool) -> Any:
        dispatch_calls.clear()
        registry = BackgroundTaskRegistry()
        run_task = BackgroundTask(
            task_id="wf-q1",
            tool_call_id="tc-wf-q1",
            description="wf",
            prompt="wf",
            subagent_type="workflow",
        )

        async def _fake_dispatch(**kwargs: Any) -> BackgroundTask:
            override = kwargs.get("model_override")
            dispatch_calls.append(override)
            idx = len(dispatch_calls)
            child_task = BackgroundTask(
                task_id=f"c-{idx}",
                tool_call_id=f"tc-{idx}",
                description=kwargs["description"],
                prompt=kwargs["prompt"],
                subagent_type=kwargs["subagent_type"],
            )
            if idx == 1:
                async def _fail_quota() -> None:
                    raise RuntimeError("订阅额度已用完 (quota_exceeded)")

                child_task.asyncio_task = asyncio.create_task(_fail_quota())
            elif second_succeeds:
                async def _ok_ret() -> str:
                    return "ok-on-fallback"

                child_task.asyncio_task = asyncio.create_task(_ok_ret())
                child_task.terminal_status = "completed"
            else:
                async def _fail_again() -> None:
                    raise RuntimeError("订阅额度已用完 (quota_exceeded)")

                child_task.asyncio_task = asyncio.create_task(_fail_again())
            return child_task

        dispatcher.dispatch.side_effect = _fake_dispatch

        spec = WorkflowRunSpec(
            run_task=run_task,
            registry=registry,
            dispatcher=dispatcher,
            backend=backend,
            thread_id="t-q1",
            short_thread_id="t-q1",
            script="return await agent('step 1', { label: '建模准备' })",
            meta=WorkflowMeta(name="company-model", description="test"),
            base_configurable={"user_id": "u-test"},
            caps=WorkflowOrchestrationConfig(max_dispatches_per_run=5),
        )
        driver = WorkflowDriver(spec)
        driver._sem = asyncio.Semaphore(2)
        driver._started_at = 0.0

        async def _fake_acquire(**kwargs: Any) -> FallbackAdmissionResult:
            return FallbackAdmissionResult(admitted=True, model_name=kwargs["candidate_model"])

        async def _fake_avail(*_a: Any, **_kw: Any) -> SubscriptionAvailability:
            return SubscriptionAvailability(available=True, cooldown_key="cd:gemini")

        with (
            patch("src.dalton.settings.is_dalton_enabled", autospec=True, return_value=True),
            patch(
                "src.dalton.llm.unattended_fallback.resolve_unattended_fallback_chain",
                autospec=True,
                return_value=["gpt-6.2-sol-oauth"],
            ),
            patch(
                "src.dalton.llm.unattended_fallback.acquire_fallback_candidate_live",
                autospec=True,
                side_effect=_fake_acquire,
            ),
            patch(
                "src.dalton.llm.unattended_fallback.inspect_subscription_availability",
                autospec=True,
                side_effect=_fake_avail,
            ),
            patch(
                "ptc_agent.agent.middleware.model_resilience.check_oauth_quota_cooldown",
                autospec=True,
                return_value=None,
            ),
        ):
            return await driver.agent("step 1", {"label": "建模准备"})

    # Subcase 1: First fails with quota cooldown -> retries ONCE on $0 pool fallback -> succeeds
    res_ok = await _run_case(second_succeeds=True)
    assert res_ok == "ok-on-fallback"
    assert len(dispatch_calls) == 2
    assert dispatch_calls[0] is None
    assert dispatch_calls[1] is not None and dispatch_calls[1].name == fallback_tm.name

    # Subcase 2: Retry ALSO fails -> stops after 1 retry (2 total dispatches) and returns None
    res_fail = await _run_case(second_succeeds=False)
    assert res_fail is None
    assert len(dispatch_calls) == 2


# ---------------------------------------------------------------------------
# 5. Acceptance follow-up 3b: pre-delivery cleanup of publish receipt temp_files
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_followup_3b_cleanup_receipt_temp_files_deletes_only_existing_listed_files(
    tmp_path: Path,
) -> None:
    """3b: Pre-delivery cleanup removes ONLY `model/.<TICKER>-pre-openpyxl-*.xlsx` files
    listed in the candidate's publish receipt `temp_files` that still exist on disk."""
    from src.dalton.workflows.modeling_probe import probe_model_candidate

    ws = tmp_path / "ws_clean"
    model_dir = ws / "model"
    model_dir.mkdir(parents=True, exist_ok=True)
    cand = model_dir / "PDD-model-v02.xlsx"
    sha = _create_sample_model(cand)

    listed_exists_1 = model_dir / ".PDD-pre-openpyxl-PDD-model-v02.abc1.xlsx"
    listed_exists_2 = model_dir / ".PDD-pre-openpyxl-PDD-model-v02.abc2-inc.xlsx"
    listed_missing = model_dir / ".PDD-pre-openpyxl-PDD-model-v02.gone.xlsx"
    unlisted_temp = model_dir / ".JD-pre-openpyxl-JD-model-v01.other.xlsx"

    listed_exists_1.write_bytes(b"tmp1")
    listed_exists_2.write_bytes(b"tmp2")
    unlisted_temp.write_bytes(b"other-run")

    # Write publish receipt referencing the two existing + one already-deleted temp files
    model_edit._write_publish_receipt(
        model_path=cand,
        workspace_root=ws,
        model_sha256=sha,
        run_id="run-clean-1",
        ticker="PDD",
        mode="update",
        in_place=False,
        edit_uid="abc1",
        temp_files=[
            "model/.PDD-pre-openpyxl-PDD-model-v02.abc1.xlsx",
            "model/.PDD-pre-openpyxl-PDD-model-v02.gone.xlsx",
        ],
    )
    # Second in-place write merges temp_files rather than dropping the first one!
    model_edit._write_publish_receipt(
        model_path=cand,
        workspace_root=ws,
        model_sha256=sha,
        run_id="run-clean-1",
        ticker="PDD",
        mode="update",
        in_place=True,
        edit_uid="abc2",
        temp_files=["model/.PDD-pre-openpyxl-PDD-model-v02.abc2-inc.xlsx"],
    )

    backend = _make_backend_autospec(ws)
    res = await probe_model_candidate(
        backend,
        {
            "action": "cleanup_temp_files",
            "candidate_path": "model/PDD-model-v02.xlsx",
            "workspace_dir": ".",
            "expected_run_id": "run-clean-1",
        },
    )
    assert res["ok"] is True
    assert sorted(res["cleaned"]) == [
        "model/.PDD-pre-openpyxl-PDD-model-v02.abc1.xlsx",
        "model/.PDD-pre-openpyxl-PDD-model-v02.abc2-inc.xlsx",
    ]
    assert not listed_exists_1.exists()
    assert not listed_exists_2.exists()
    assert not listed_missing.exists()
    # Unlisted file and final candidate MUST remain untouched!
    assert unlisted_temp.is_file()
    assert cand.is_file()


# ---------------------------------------------------------------------------
# 6. Acceptance follow-up 3c: consensus-diff EPS unit (每股 / 每 ADS) & split
# ---------------------------------------------------------------------------


def test_p1_followup_3c_consensus_diff_eps_unit_and_quarterly_annual_split(
    tmp_path: Path,
) -> None:
    """3c: consensus-diff.md/.json explicitly shows 每股 / 每 ADS on EPS rows, and when
    quarterly and annual EPS use different share bases, splits them into two separate rows."""
    ws = tmp_path / "ws_eps"
    rdir = ws / "research" / "2026-11-29-model-PDD"
    cand = ws / "model" / "PDD-model-v01.xlsx"
    _create_sample_model(cand, eps_label="Diluted EPADS (每 ADS)", q4_eps=18.0, fy26_eps=72.0)

    # Case 1: Same share basis (每 ADS) for both quarterly and annual
    res_same = model_consensus.compute_consensus_diff(
        model_path=cand,
        ticker="PDD",
        research_dir=rdir,
        consensus_data={
            "basis": {"currency": "RMB", "share_basis": "ads", "unit_scale": 1e6},
            "items": [
                {"period": "4Q26E", "metric": "Diluted EPS", "consensus": 17.5, "share_basis": "ads"},
                {"period": "FY2026E", "metric": "Diluted EPS", "consensus": 70.0, "share_basis": "ads"},
            ],
        },
    )
    md_same = (rdir / "model_dump" / "consensus-diff.md").read_text(encoding="utf-8")
    assert res_same["basis_alignment"]["eps_basis_split"] is False
    for it in res_same["items"]:
        assert "每 ADS" in it["unit"]
        assert "每 ADS" in it["metric"]
    assert "| Period | Metric | Unit |" in md_same
    assert "每 ADS" in md_same

    # Case 2: Quarterly uses 每股 (ordinary) while annual uses 每 ADS -> split into two distinct rows!
    res_split = model_consensus.compute_consensus_diff(
        model_path=cand,
        ticker="PDD",
        research_dir=rdir,
        consensus_data={
            "basis": {"currency": "RMB", "unit_scale": 1e6},
            "items": [
                {
                    "period": "4Q26E",
                    "metric": "Diluted EPS",
                    "house": 4.5,
                    "consensus": 4.4,
                    "share_basis": "ordinary",
                },
                {
                    "period": "FY2026E",
                    "metric": "Diluted EPS",
                    "house": 72.0,
                    "consensus": 70.0,
                    "share_basis": "ads",
                },
            ],
        },
    )
    md_split = (rdir / "model_dump" / "consensus-diff.md").read_text(encoding="utf-8")
    assert res_split["basis_alignment"]["eps_basis_split"] is True
    by_p = {it["period"]: it for it in res_split["items"]}
    assert by_p["4Q26E"]["metric_key"] == "diluted_eps_ordinary"
    assert "每股" in by_p["4Q26E"]["unit"] and "每股" in by_p["4Q26E"]["metric"]
    assert by_p["FY2026E"]["metric_key"] == "diluted_eps_ads"
    assert "每 ADS" in by_p["FY2026E"]["unit"] and "每 ADS" in by_p["FY2026E"]["metric"]
    assert "拆分为两行" in md_split
