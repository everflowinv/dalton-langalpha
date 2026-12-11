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
import model_fingerprint  # noqa: E402


def _make_backend_autospec(
    root: Path,
    *,
    write_ok: bool = True,
    use_upload_only: bool = False,
) -> Any:
    """Build an autospec of the REAL ``SandboxBackend`` interface (no fabricated methods)."""
    from deepagents.backends.protocol import FileDownloadResponse, FileUploadResponse
    from harness.agent.backends.sandbox import SandboxBackend

    spec = create_autospec(SandboxBackend, instance=True)
    spec.workspace_dir = str(root)
    spec.root_dir = str(root)
    spec.aexecute = None  # Pure file-API tests use local workspace root when probe runs

    async def _adownload_files(paths: list[str]) -> list[FileDownloadResponse]:
        out: list[FileDownloadResponse] = []
        for p in paths:
            fp = root / p.lstrip("/")
            if fp.is_file():
                out.append(FileDownloadResponse(path=p, content=fp.read_bytes()))
            else:
                out.append(FileDownloadResponse(path=p, error="file_not_found"))
        return out

    async def _aupload_files(files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        out: list[FileUploadResponse] = []
        for p, content in files:
            if not write_ok:
                out.append(FileUploadResponse(path=p, error="permission_denied"))
                continue
            fp = root / p.lstrip("/")
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_bytes(content)
            out.append(FileUploadResponse(path=p))
        return out

    async def _aread_text(path: str) -> str | None:
        fp = root / path.lstrip("/")
        return fp.read_text(encoding="utf-8") if fp.is_file() else None

    async def _awrite_text(path: str, content: str) -> bool:
        if not write_ok:
            return False
        fp = root / path.lstrip("/")
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
        return True

    async def _aglob_paths(pattern: str, path: str = ".") -> list[str]:
        base = root / path.lstrip("/")
        if not base.is_dir():
            return []
        return [
            p.relative_to(root).as_posix()
            for p in sorted(base.glob(pattern))
            if p.is_file()
        ]

    spec.adownload_files.side_effect = _adownload_files
    spec.aupload_files.side_effect = _aupload_files
    spec.aread_text.side_effect = _aread_text
    spec.aglob_paths.side_effect = _aglob_paths
    if use_upload_only:
        spec.awrite_text = None
    else:
        spec.awrite_text.side_effect = _awrite_text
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
    ws["A1"] = "RMB MM (US-GAAP, FY ends Dec)"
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
    ws["I4"] = "< 3Q26 6-K 累计拆单季 Q3=9M-H1"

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

    # Inject: (1) 3Q26 Total Revenue written as 100,000 in RMB MM table when cited PR discloses 100,000 thousand (=100 MM) -> POSSIBLE_MISMATCH
    #         (2) 3Q26 Net Income derived as Q3 = 9M(300 MM) - H1(180 MM) = 120 MM from cited doc, model wrote 150 MM -> POSSIBLE_MISMATCH
    #         (3) 3Q26 Operating Income has NO disclosed fact -> MISSING_EVIDENCE
    #         (4) SEC structured data alone can confirm MATCH when cited, NEVER emits POSSIBLE_MISMATCH!
    cand = ws / "model" / "PDD-model-v01.xlsx"
    sha_bad = _create_sample_model(cand, q3_rev=100_000.0, q3_op=25.0, q3_ni=150.0)
    (dump / "coord_map.json").write_text(
        json.dumps(
            {
                "rollover_actual_cols": {"Model - PDD": ["F"]},
                "rollover_actual_cells": {"Model - PDD": ["F2", "F3", "F4"]},
                "touched_cells": {"Model - PDD": ["F2", "F3", "F4", "G2"]},
                "source_notes": {
                    "Model - PDD!F2": "< work/uploads/pdd-3q26.json 3Q26 业绩公告",
                    "Model - PDD!F4": "< work/uploads/pdd-3q26.json Q3=9M-H1 累计拆单季",
                },
            }
        ),
        encoding="utf-8",
    )
    uploads_dir = ws / "work" / "uploads"
    uploads_dir.mkdir(parents=True, exist_ok=True)
    (uploads_dir / "pdd-3q26.json").write_text(
        json.dumps(
            {
                "facts": [
                    {
                        "metric": "Total Revenue",
                        "period": "3Q26",
                        "value": 100_000.0,
                        "unit_scale": 1e3,
                        "currency": "RMB",
                        "accounting_basis": "gaap",
                        "citation": "work/uploads/pdd-3q26.json",
                        "quote": "Total Revenue 3Q26: RMB 100,000 thousand",
                    },
                    {
                        "metric": "Net Income",
                        "period": "9M2026",
                        "value": 300.0,
                        "unit_scale": 1e6,
                        "currency": "RMB",
                        "accounting_basis": "gaap",
                        "citation": "work/uploads/pdd-3q26.json",
                        "quote": "9M2026 Net Income: RMB 300 million",
                    },
                    {
                        "metric": "Net Income",
                        "period": "6M2026",
                        "value": 180.0,
                        "unit_scale": 1e6,
                        "currency": "RMB",
                        "accounting_basis": "gaap",
                        "citation": "work/uploads/pdd-3q26.json",
                        "quote": "6M2026 Net Income: RMB 180 million",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    backend = _make_backend_autospec(ws)
    res_bad = await run_check_model_numbers(
        model_path="model/PDD-model-v01.xlsx",
        ticker="PDD",
        research_dir="research/2026-11-29-model-PDD",
        backend=backend,
        sec_facts=[],
        provenance_records={},
    )
    assert res_bad["ok"] is True
    assert res_bad["model_sha256"] == sha_bad
    assert res_bad["counts"]["POSSIBLE_MISMATCH"] == 2
    assert res_bad["counts"]["MISSING_EVIDENCE"] >= 1
    assert "dalton_sec" in res_bad["sources_enabled"]
    assert "research_host" not in res_bad["sources_enabled"]

    audit_json = json.loads((dump / "model-audit.json").read_text(encoding="utf-8"))
    audit_md = (dump / "model-audit.md").read_text(encoding="utf-8")
    assert audit_json["model_sha256"] == sha_bad
    assert sha_bad[:12] in audit_md
    by_cell = {it["cell"]: it for it in audit_json["items"]}
    assert by_cell["F2"]["verdict"] == "POSSIBLE_MISMATCH"
    assert by_cell["F2"]["mismatch_type"] == "unit_mismatch"
    assert by_cell["F2"]["quote"]
    assert by_cell["F4"]["verdict"] == "POSSIBLE_MISMATCH"
    assert by_cell["F4"]["mismatch_type"] == "derived_quarter_diff_error"
    assert by_cell["F3"]["verdict"] == "MISSING_EVIDENCE"

    # Now fix both cells (F2=100 MM, F4=120 MM) -> POSSIBLE_MISMATCH drops to 0, MATCH == 2
    sha_good = _create_sample_model(cand, q3_rev=100.0, q3_op=25.0, q3_ni=120.0)
    res_good = await run_check_model_numbers(
        model_path="model/PDD-model-v01.xlsx",
        ticker="PDD",
        research_dir="research/2026-11-29-model-PDD",
        backend=backend,
        sec_facts=[],
        provenance_records={},
    )
    assert res_good["ok"] is True
    assert res_good["model_sha256"] == sha_good
    assert res_good["counts"]["POSSIBLE_MISMATCH"] == 0
    assert res_good["counts"]["MATCH"] == 2
    assert res_good["counts"]["MISSING_EVIDENCE"] >= 1


# ---------------------------------------------------------------------------
# 2. P1 Stages 4 & 5 in modeling_stages.js:
#    - audit POSSIBLE_MISMATCH is hint-only (never triggers fix loop; appears in reviewer attachment & remaining-issues.md)
#    - independent reviewer must_fix triggers fix loop -> pass
#    - first-time audit timeout -> delivered_with_open_issues & verify-done passes
#    - report_revision version chaining (forecast-only reuse vs historical touched)
# ---------------------------------------------------------------------------


def _make_audit_items(match_cnt: int, pm_cnt: int, miss_cnt: int) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for i in range(match_cnt):
        items.append({"sheet": "Model - PDD", "cell": f"F{2 + i}", "period": "3Q26", "label": f"Metric P{i}", "verdict": "MATCH", "reason": "ok"})
    for i in range(pm_cnt):
        items.append(
            {
                "sheet": "Model - PDD",
                "cell": f"F{10 + i}",
                "period": "3Q26",
                "label": f"Metric F{i}",
                "model_value": 450.0,
                "expected_value": 320.0,
                "citation_note": "< work/uploads/pr.html",
                "quote": f"Metric F{i} 3Q26: 320 million",
                "verdict": "POSSIBLE_MISMATCH",
                "reason": "mismatch",
            }
        )
    for i in range(miss_cnt):
        items.append({"sheet": "Model - PDD", "cell": f"F{20 + i}", "period": "3Q26", "label": f"Metric M{i}", "verdict": "MISSING_EVIDENCE", "reason": "missing"})
    return items


def _write_clean_pass_ledger(
    ws: Path,
    rdir: Path,
    cand: Path,
    sha: str,
    run_id: str,
    enabled_stages: list[str],
    *,
    fix_round: int = 0,
    actionable_count: int = 0,
) -> None:
    """Write model-check.md, model-review-pack.md, and model-verification.json matching a clean check pass."""
    dump = rdir / "model_dump"
    dump.mkdir(parents=True, exist_ok=True)
    rel_cand = cand.relative_to(ws).as_posix()
    rel_dump = dump.relative_to(ws).as_posix()
    counts_obj = {
        "actionable": actionable_count,
        "baseline_legacy": 0,
        "missing_evidence": 0,
        "not_applicable": 0,
    }
    meta_comment = json.dumps(
        {"candidate_sha256": sha, "run_id": run_id, "counts": counts_obj},
        ensure_ascii=False,
    )
    (dump / "model-check.md").write_text(
        f"<!-- model-check-meta: {meta_comment} -->\n# Model Check\n- model_sha256: `{sha}`\n- 本轮复算只用一个引擎\n",
        encoding="utf-8",
    )
    (dump / "model-review-pack.md").write_text(
        f"# Review Pack\n- model_sha256: `{sha}`\n",
        encoding="utf-8",
    )
    is_open = actionable_count > 0
    if is_open:
        (dump / "remaining-issues.md").write_text(
            f"> - [C03] actionable issue on {sha[:12]}\n", encoding="utf-8"
        )
    elif (dump / "remaining-issues.md").exists():
        (dump / "remaining-issues.md").unlink()
    ledger = {
        "schema_version": 2,
        "workflow": "company-model",
        "mode": "build",
        "ticker": "PDD",
        "run_id": run_id,
        "baseline_path": None,
        "baseline_sha256": None,
        "calc_engine": "libreoffice",
        "independent_verify": False,
        "enabled_stages": list(enabled_stages),
        "fix_rounds": fix_round,
        "failed_stages": [],
        "missing_required_sheets": [],
        "rounds": [
            {
                "kind": "modeling",
                "fix_round": fix_round,
                "candidate_path": rel_cand,
                "candidate_sha256": sha,
                "model_path": rel_cand,
                "model_sha256": sha,
                "failed_stages": [],
                "counts": dict(counts_obj),
                "evidence": {
                    "check": {
                        "path": f"{rel_dump}/model-check.md",
                        "evidence_model_sha256": sha,
                        "counts": dict(counts_obj),
                    },
                    "consensus": {
                        "path": f"{rel_dump}/consensus-diff.json",
                        "md_path": f"{rel_dump}/consensus-diff.md",
                        "evidence_model_sha256": sha,
                    },
                },
            }
        ],
        "final_status": "delivered_with_open_issues" if is_open else "pass",
        "final_model_path": rel_cand,
        "final_model_sha256": sha,
        "remaining_issues_path": f"{rel_dump}/remaining-issues.md" if is_open else None,
        "summary_10lines": "summary",
    }
    (dump / "model-verification.json").write_text(json.dumps(ledger, indent=2), encoding="utf-8")


@pytest.mark.asyncio
async def test_p1_workflow_audit_fail_fixed_in_one_round_and_first_audit_timeout(
    tmp_path: Path,
) -> None:
    """§7.2 #2: Stage 4 FAIL triggers fix round 1 and converges to pass;
    first-time Stage 4 timeout (model-audit.json never created) delivers as
    delivered_with_open_issues and passes model_check.py verify-done."""
    from harness.agent.middleware.background_subagent.workflow.engine import (
        WorkflowHost,
        WorkflowLimits,
        run_workflow_script,
    )
    from harness.agent.middleware.background_subagent.workflow.prebuilt import (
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
    cm_a.write_text(
        json.dumps(
            {
                "run_id": "run-p1-fix1",
                "candidate_sha256": sha_r0,
                "touched_cells": {"Model - PDD": ["F2", "F4"]},
            }
        ),
        encoding="utf-8",
    )

    state_a = {"sha": sha_r0, "round": 0}
    dispatched_a: list[tuple[str, dict[str, Any]]] = []

    host_a = create_autospec(WorkflowHost, instance=True)
    backend_a = _make_backend_autospec(ws_a)

    async def _probe_a(spec: dict[str, Any]) -> Any:
        from src.dalton.workflows.modeling_probe import probe_model_candidate

        return await probe_model_candidate(backend_a, spec)

    host_a.allow_modeling_host_calls = True
    host_a.probe_model_candidate = _probe_a

    def _write_audit_pair(sha: str, match_cnt: int, pm_cnt: int, miss_cnt: int, items: list[dict[str, Any]]) -> None:
        dump_a = rdir_a / "model_dump"
        dump_a.mkdir(parents=True, exist_ok=True)
        eff_items = list(items)
        # Ensure items match declared counts (recomputes counts from items)
        cur_p = sum(1 for it in eff_items if it.get("verdict") == "MATCH")
        cur_f = sum(1 for it in eff_items if it.get("verdict") == "POSSIBLE_MISMATCH")
        cur_m = sum(1 for it in eff_items if it.get("verdict") == "MISSING_EVIDENCE")
        eff_items.extend(_make_audit_items(max(0, match_cnt - cur_p), max(0, pm_cnt - cur_f), max(0, miss_cnt - cur_m)))
        (dump_a / "model-audit.json").write_text(
            json.dumps(
                {
                    "schema_version": 3,
                    "ticker": "PDD",
                    "model_path": "model/PDD-model-v01.xlsx",
                    "model_sha256": sha,
                    "checked_count": len(eff_items),
                    "counts": {"MATCH": match_cnt, "POSSIBLE_MISMATCH": pm_cnt, "MISSING_EVIDENCE": miss_cnt},
                    "items": eff_items,
                }
            ),
            encoding="utf-8",
        )
        (dump_a / "model-audit.md").write_text(
            f"# Audit\n- **model_sha256**：`{sha}`\n- **核验汇总**：MATCH = `{match_cnt}` | POSSIBLE_MISMATCH = `{pm_cnt}` | MISSING_EVIDENCE = `{miss_cnt}`\n",
            encoding="utf-8",
        )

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
                "filing_paths": ["work/uploads/pdd-3q26.html"],
            }
        if lbl == "读取运行ID":
            return {"run_id": "run-p1-fix1"}
        if lbl == "模型构建与落盘":
            model_edit._write_publish_receipt(
                model_path=cand_a,
                workspace_root=ws_a,
                model_sha256=state_a["sha"],
                run_id="run-p1-fix1",
                ticker="PDD",
                mode="build",
                in_place=False,
                edit_uid="r0",
                coord_map_path=cm_a,
                coord_map_sha256=hashlib.sha256(cm_a.read_bytes()).hexdigest(),
            )
            return {
                "files": ["model/PDD-model-v01.xlsx", f"{r_rel}/model_dump/coord_map.json"],
                "summary": "built",
                "candidate_path": "model/PDD-model-v01.xlsx",
                "model_sha256": state_a["sha"],
                "recalc_status": "ok",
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
            _write_clean_pass_ledger(
                ws_a,
                rdir_a,
                cand_a,
                state_a["sha"],
                "run-p1-fix1",
                ["check", "consensus", "audit", "review"],
                fix_round=0 if lbl == "模型本轮范围检查" else 1,
                actionable_count=0,
            )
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
            assert "filing_paths" in prompt and "work/uploads/pdd-3q26.html" in prompt
            _write_audit_pair(
                state_a["sha"],
                0,
                2,
                1,
                [
                    {
                        "sheet": "Model - PDD",
                        "cell": "F2",
                        "period": "3Q26",
                        "label": "Total Revenue",
                        "model_value": 100000.0,
                        "expected_value": 100.0,
                        "citation_note": "< work/uploads/pdd-3q26.html",
                        "quote": "Total Revenue 3Q26: 100,000 thousand",
                        "verdict": "POSSIBLE_MISMATCH",
                        "reason": "单位抄错",
                    },
                    {
                        "sheet": "Model - PDD",
                        "cell": "F4",
                        "period": "3Q26",
                        "label": "Net Income",
                        "model_value": 150.0,
                        "expected_value": 120.0,
                        "citation_note": "< work/uploads/pdd-3q26.html",
                        "quote": "9M 300 - H1 180 = 120",
                        "verdict": "POSSIBLE_MISMATCH",
                        "reason": "差分算错",
                    },
                    {"sheet": "Model - PDD", "cell": "F3", "period": "3Q26", "label": "Operating Income", "verdict": "MISSING_EVIDENCE", "reason": "未披露"},
                ],
            )
            return {
                "files": [f"{r_rel}/model_dump/model-audit.json", f"{r_rel}/model_dump/model-audit.md"],
                "summary": "2 POSSIBLE_MISMATCH",
                "audit_json_path": f"{r_rel}/model_dump/model-audit.json",
                "audit_md_path": f"{r_rel}/model_dump/model-audit.md",
                "model_sha256": state_a["sha"],
                "match_count": 0,
                "possible_mismatch_count": 2,
                "missing_evidence_count": 1,
                "possible_mismatch_items": ["Model - PDD!F2 单位抄错", "Model - PDD!F4 差分算错"],
                "missing_evidence_items": ["Model - PDD!F3 未披露"],
            }
        if lbl == "模型独立审查":
            assert opts.get("agentType") == "dalton-model-reviewer"
            assert opts.get("reviewDraft") == "model/PDD-model-v01.xlsx"
            assert f"{r_rel}/model_dump/model-review-pack.md" in (opts.get("attachFiles") or [])
            assert f"{r_rel}/model_dump/model-audit.md" in (opts.get("attachFiles") or [])
            # Independent reviewer inspects model-audit.md and explicitly flags F2 & F4 in must_fix
            return {
                "verdict": "revise",
                "summary": "确认 F2 单位抄错与 F4 差分算错需修正",
                "must_fix": ["Model - PDD!F2 单位抄错", "Model - PDD!F4 差分算错"],
                "notes": ["缺证据：3Q26 营业利润细分未披露"],
            }
        if lbl == "模型修改 1":
            assert "单位抄错" in prompt
            assert "差分算错" in prompt
            state_a["sha"] = _create_sample_model(cand_a, q3_rev=100.0, q3_ni=120.0)
            _write_matching_consensus(ws_a, rdir_a, cand_a, state_a["sha"])
            cm_a.write_text(
                json.dumps(
                    {
                        "run_id": "run-p1-fix1",
                        "candidate_sha256": state_a["sha"],
                        "touched_cells": {"Model - PDD": ["F2", "F4"]},
                    }
                ),
                encoding="utf-8",
            )
            model_edit._write_publish_receipt(
                model_path=cand_a,
                workspace_root=ws_a,
                model_sha256=state_a["sha"],
                run_id="run-p1-fix1",
                ticker="PDD",
                mode="build",
                in_place=True,
                edit_uid="r1",
                coord_map_path=cm_a,
                coord_map_sha256=hashlib.sha256(cm_a.read_bytes()).hexdigest(),
            )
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
            _write_audit_pair(state_a["sha"], 2, 0, 1, [])
            return {
                "files": [f"{r_rel}/model_dump/model-audit.json", f"{r_rel}/model_dump/model-audit.md"],
                "summary": "all match",
                "audit_json_path": f"{r_rel}/model_dump/model-audit.json",
                "audit_md_path": f"{r_rel}/model_dump/model-audit.md",
                "model_sha256": state_a["sha"],
                "match_count": 2,
                "possible_mismatch_count": 0,
                "missing_evidence_count": 1,
                "possible_mismatch_items": [],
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
            "__run_id": "run-p1-fix1",
            "__modeling_enabled_stages": ["check", "consensus", "audit", "review"],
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
    rp_b = rdir_b / "model_dump" / "model-review-pack.md"
    rp_b_sha = hashlib.sha256(rp_b.read_bytes()).hexdigest()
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
        review_attached_files=[
            {
                "path": f"{r_rel}/model_dump/model-review-pack.md",
                "sha256": rp_b_sha,
                "injected_sha256": rp_b_sha,
                "exists": True,
                "status": "ok",
                "truncated": False,
            }
        ],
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
                "schema_version": 3,
                "ticker": "PDD",
                "model_path": "model/PDD-model-v01.xlsx",
                "model_sha256": sha_v01,
                "checked_count": 2,
                "counts": {"MATCH": 2, "POSSIBLE_MISMATCH": 0, "MISSING_EVIDENCE": 0},
                "items": _make_audit_items(2, 0, 0),
            }
        ),
        encoding="utf-8",
    )
    (dump / "model-audit.md").write_text(
        f"# Model Audit\n- **model_sha256**：`{sha_v01}`\n- **核验汇总**：MATCH = `2` | POSSIBLE_MISMATCH = `0` | MISSING_EVIDENCE = `0`\n",
        encoding="utf-8",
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

    # Scenario A: report_revision modifies ONLY forecast cell G2 (zero historical cells changed) -> reuses v01 audit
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

    # Scenario B: report_revision actually modifies historical cell F2 in v03, while model-audit.json is still v01 -> MUST fail verify_done
    v03 = ws / "model" / "PDD-model-v03.xlsx"
    sha_v03 = _create_sample_model(v03, q3_rev=125.0, q3_ni=120.0, fy26e_rev_formula="=E2*1.15")
    _write_matching_consensus(ws, rdir, v03, sha_v03)
    cm_path.write_text(json.dumps({"touched_cells": {"Model - PDD": ["F2", "G2"]}}), encoding="utf-8")
    assert "Model - PDD!F2" in model_check._coord_map_touched_historical_cells(
        v03, json.loads(cm_path.read_text()), ticker="PDD"
    )
    model_check.write_check_and_ledger(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir,
        candidate_path=v03,
        baseline_path=v02,
        coord_map_path=cm_path,
        run_id="run-rev-1",
        workflow="company-model",
        mode="update",
        kind="report_revision",
        append_revision=True,
        enabled_stages=["check", "consensus", "audit"],
    )
    # Tamper ledger to pretend v03 reused v01 audit even though historical F2 changed on disk
    ldg_b_p = dump / "model-verification.json"
    ldg_b = json.loads(ldg_b_p.read_text(encoding="utf-8"))
    ldg_b["rounds"][-1]["evidence"]["audit"] = {
        "path": "research/2026-11-29-fc/model_dump/model-audit.json",
        "md_path": "research/2026-11-29-fc/model_dump/model-audit.md",
        "evidence_model_sha256": sha_v01,
        "counts": {"MATCH": 2, "POSSIBLE_MISMATCH": 0, "MISSING_EVIDENCE": 0},
    }
    ldg_b_p.write_text(json.dumps(ldg_b), encoding="utf-8")
    vd_stale = model_check.verify_done(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir,
        expected_run_id="run-rev-1",
        expected_workflow="company-model",
    )
    assert vd_stale["ok"] is False
    assert any("modified historical cells" in e for e in vd_stale["errors"])

    # Re-running model-audit for v03 closes verification cleanly
    (dump / "model-audit.json").write_text(
        json.dumps(
            {
                "schema_version": 3,
                "ticker": "PDD",
                "model_path": "model/PDD-model-v03.xlsx",
                "model_sha256": sha_v03,
                "checked_count": 2,
                "counts": {"MATCH": 2, "POSSIBLE_MISMATCH": 0, "MISSING_EVIDENCE": 0},
                "items": _make_audit_items(2, 0, 0),
            }
        ),
        encoding="utf-8",
    )
    (dump / "model-audit.md").write_text(
        f"# Model Audit\n- **model_sha256**：`{sha_v03}`\n- **核验汇总**：MATCH = `2` | POSSIBLE_MISMATCH = `0` | MISSING_EVIDENCE = `0`\n",
        encoding="utf-8",
    )
    model_check.update_p1_ledger(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir,
        candidate_path=v03,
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
    from harness.agent.subagents.compiler import SubagentCompiler
    from harness.agent.subagents.merge import plugin_definition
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
    assert plan.fields.get("cross_family_of") == "general-purpose"
    assert "model" not in plan.fields  # dynamically selected, never static

    from harness.agent.subagents.merge import BaseSubagent, merge_subagents

    base = BaseSubagent("plugin:dalton/dalton-model-reviewer", plugin_definition(plan.row, bundled=True))
    defn = merge_subagents({"dalton-model-reviewer": base}, ("dalton-model-reviewer",), ()).definitions[
        "dalton-model-reviewer"
    ]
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
    from harness.agent.middleware.background_subagent.workflow.driver import (
        _inject_attached_files,
    )
    from harness.agent.middleware.background_subagent.workflow.validation import (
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
    from harness.agent.subagents.definition import SubagentDefinition
    from harness.agent.subagents.merge import ResolvedSubagents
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
    from harness.agent.middleware.background_subagent.dispatch import SubagentDispatcher
    from harness.agent.middleware.background_subagent.middleware import BackgroundSubagentMiddleware
    from harness.agent.middleware.background_subagent.registry import (
        BackgroundTask,
        BackgroundTaskRegistry,
    )
    from harness.agent.middleware.background_subagent.workflow.driver import (
        WorkflowDriver,
        WorkflowRunSpec,
    )
    from harness.agent.middleware.background_subagent.workflow.engine import WorkflowMeta
    from harness.config.agent import TaskModel
    from src.config.models import WorkflowOrchestrationConfig
    from src.dalton.llm.unattended_fallback import (
        FallbackAdmissionResult,
        SubscriptionAvailability,
    )

    ws = tmp_path / "ws_q"
    ws.mkdir(parents=True, exist_ok=True)
    backend = _make_backend_autospec(ws)

    fallback_client = SimpleNamespace(
        metadata={"manifest_model": "gpt-6.2-sol-oauth", "billing_type": "oauth", "is_custom_model": False}
    )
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
                "src.dalton.llm.model_resilience_dalton.check_oauth_quota_cooldown",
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


# ---------------------------------------------------------------------------
# 7. P1a R2 Review Fixes (Items 1–12)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_r2_item1_sandbox_backend_adownload_files_and_write_failure_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 1: check_model_numbers reads workbook via real SandboxBackend.adownload_files
    (never relying on local host Path fallback when remote backend exists) and validates
    report write results (returning ok=False when awrite_text fails, or succeeding via aupload_files)."""
    from deepagents.backends.protocol import FileDownloadResponse
    from harness.agent.backends.sandbox import SandboxBackend
    from src.dalton.tools.model_audit_tools import run_check_model_numbers

    monkeypatch.setenv("DALTON_PROFILE", "core")
    ws = tmp_path / "ws_r2_1"
    rdir = ws / "research" / "2026-11-29-model-PDD"
    cand = ws / "model" / "PDD-model-v01.xlsx"
    sha = _create_sample_model(cand, q3_rev=100.0, q3_ni=120.0)
    xlsx_raw = cand.read_bytes()

    # 1) Remote-only SandboxBackend: workspace_dir points to a NON-EXISTENT host path
    #    to prove reading works purely through adownload_files and writing through aupload_files!
    remote_backend = _make_backend_autospec(ws, write_ok=True, use_upload_only=True)
    remote_backend.workspace_dir = "/remote/container/workspace-does-not-exist-on-host"

    async def _remote_dl(paths: list[str]) -> list[FileDownloadResponse]:
        return [
            FileDownloadResponse(path=p, content=xlsx_raw)
            if p.endswith(".xlsx")
            else FileDownloadResponse(path=p, error="file_not_found")
            for p in paths
        ]

    remote_backend.adownload_files.side_effect = _remote_dl
    res_ok = await run_check_model_numbers(
        model_path="model/PDD-model-v01.xlsx",
        ticker="PDD",
        research_dir="research/2026-11-29-model-PDD",
        backend=remote_backend,
        sec_facts=[
            {
                "metric": "Total Revenue",
                "period": "3Q26",
                "value": 100.0,
                "unit_scale": 1e6,
                "currency": "RMB",
                "accounting_basis": "gaap",
                "source": "dalton_sec",
                "citation": "SEC 6-K 3Q26",
            }
        ],
        provenance_records={},
    )
    assert res_ok["ok"] is True
    assert res_ok["model_sha256"] == sha
    assert remote_backend.adownload_files.await_count >= 1
    assert remote_backend.aupload_files.await_count == 2
    assert (rdir / "model_dump" / "model-audit.json").is_file()
    assert (rdir / "model_dump" / "model-audit.md").is_file()

    # 2) Write failure MUST NOT claim ok=True
    fail_backend = create_autospec(SandboxBackend, instance=True)
    fail_backend.workspace_dir = "/remote/container"
    fail_backend.adownload_files.side_effect = _remote_dl
    fail_backend.aread_text.return_value = None
    fail_backend.awrite_text.return_value = False
    fail_backend.aglob_paths.return_value = []
    res_wfail = await run_check_model_numbers(
        model_path="model/PDD-model-v01.xlsx",
        ticker="PDD",
        research_dir="research/2026-11-29-model-PDD",
        backend=fail_backend,
        sec_facts=[],
        provenance_records={},
    )
    assert res_wfail["ok"] is False
    assert "写回失败" in str(res_wfail.get("error") or "")


@pytest.mark.asyncio
async def test_p1_r2_item2_sec_comparatives_restatements_multicurrency_and_mixed_cum_basis(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 2: Four required cases:
    (1) Prior-year comparative row in 2025 10-K (fy=2025, fp=FY, start=2024-01-01..2024-12-31)
        never contaminates FY2025;
    (2) Restatement (newer filed / 10-K/A) supersedes stale original value so old number cannot PASS;
        conflicting same-filing restatement records MISSING_EVIDENCE;
    (3) Multi-currency SEC facts (USD & CNY): RMB model matches CNY only, USD-only -> MISSING_EVIDENCE;
    (4) Derived quarter endpoints from different disclosure bases (9M GAAP vs 6M Non-GAAP / USD vs CNY)
        -> MISSING_EVIDENCE (never subtracts across bases)."""
    from src.dalton.tools.model_audit_tools import run_check_model_numbers

    monkeypatch.setenv("DALTON_PROFILE", "core")
    ws = tmp_path / "ws_r2_2"
    rdir = ws / "research" / "2026-11-29-model-PDD"
    dump = rdir / "model_dump"
    dump.mkdir(parents=True, exist_ok=True)
    cand = ws / "model" / "PDD-model-v01.xlsx"

    # Build a workbook with FY2024, FY2025, and 3Q25 (derived Q3=9M-H1) in RMB MM
    wb = openpyxl.Workbook()
    ws_m = wb.active
    ws_m.title = "Model - PDD"
    ws_m["A1"] = "RMB MM (US-GAAP, FY ends Dec)"
    ws_m["E1"] = "FY2024"
    ws_m["F1"] = "FY2025"
    ws_m["G1"] = "3Q25"
    ws_m["H1"] = "Notes"

    # Row 2: Total Revenue (FY2024 has two conflicting SEC filings 800 vs 850 -> MISSING_EVIDENCE, no "filed wins" guess;
    # FY2025 wrongly copied comparative 850 instead of true FY2025 1000 -> FAIL)
    ws_m["A2"] = "Total Revenue"
    ws_m["E2"] = 800.0
    ws_m["F2"] = 850.0
    ws_m["G2"] = 250.0
    ws_m["H2"] = "< 2025 20-F"

    # Row 3: Operating Income (multi-currency test: SEC has USD only for FY2025 -> MISSING_EVIDENCE; both CNY & USD for FY2024 -> matches CNY 200)
    ws_m["A3"] = "Operating Income"
    ws_m["E3"] = 200.0
    ws_m["F3"] = 300.0
    ws_m["G3"] = 50.0
    ws_m["H3"] = "< 2025 20-F"

    # Row 4: Net Income (derived Q3=9M-H1 where 9M is GAAP CNY and 6M is Non-GAAP CNY -> MISSING_EVIDENCE!)
    ws_m["A4"] = "Net Income"
    ws_m["E4"] = 100.0
    ws_m["F4"] = 120.0
    ws_m["G4"] = 40.0
    ws_m["H4"] = "< 3Q25 6-K 累计拆单季 Q3=9M-H1"
    cand.parent.mkdir(parents=True, exist_ok=True)
    wb.save(cand)

    (dump / "coord_map.json").write_text(
        json.dumps(
            {
                "touched_cells": {
                    "Model - PDD": ["E2", "F2", "E3", "F3", "G4"],
                }
            }
        ),
        encoding="utf-8",
    )

    sec_companyfacts = {
        "facts": {
            "us-gaap": {
                "Revenues": {
                    "units": {
                        "CNY": [
                            # Original FY2024 filing (filed 2025-02-20): 800 MM -> later restated to 850 MM!
                            {
                                "start": "2024-01-01",
                                "end": "2024-12-31",
                                "val": 800_000_000.0,
                                "fy": 2024,
                                "fp": "FY",
                                "form": "20-F",
                                "filed": "2025-02-20",
                            },
                            # Comparative restated FY2024 row inside 2025 20-F (fy=2025, fp=FY, filed 2026-02-20): 850 MM!
                            # Must map to FY2024 (superseding 800 MM) and MUST NOT contaminate FY2025!
                            {
                                "start": "2024-01-01",
                                "end": "2024-12-31",
                                "val": 850_000_000.0,
                                "fy": 2025,
                                "fp": "FY",
                                "form": "20-F",
                                "filed": "2026-02-20",
                            },
                            # True FY2025 row inside 2025 20-F: 1000 MM
                            {
                                "start": "2025-01-01",
                                "end": "2025-12-31",
                                "val": 1_000_000_000.0,
                                "fy": 2025,
                                "fp": "FY",
                                "form": "20-F",
                                "filed": "2026-02-20",
                            },
                        ],
                        # Convenience translation USD row for FY2025 (must NOT match RMB model)
                        "USD": [
                            {
                                "start": "2025-01-01",
                                "end": "2025-12-31",
                                "val": 140_000_000.0,
                                "fy": 2025,
                                "fp": "FY",
                                "form": "20-F",
                                "filed": "2026-02-20",
                            }
                        ],
                    }
                },
                "OperatingIncomeLoss": {
                    "units": {
                        "CNY": [
                            {
                                "start": "2024-01-01",
                                "end": "2024-12-31",
                                "val": 200_000_000.0,
                                "fy": 2024,
                                "fp": "FY",
                                "form": "20-F",
                                "filed": "2025-02-20",
                            }
                        ],
                        # FY2025 ONLY disclosed in USD -> RMB model MUST get MISSING_EVIDENCE (never PASS/FAIL)
                        "USD": [
                            {
                                "start": "2024-01-01",
                                "end": "2024-12-31",
                                "val": 28_000_000.0,
                                "fy": 2024,
                                "fp": "FY",
                                "form": "20-F",
                                "filed": "2025-02-20",
                            },
                            {
                                "start": "2025-01-01",
                                "end": "2025-12-31",
                                "val": 300_000_000.0,  # numerically identical to model 300, but wrong currency!
                                "fy": 2025,
                                "fp": "FY",
                                "form": "20-F",
                                "filed": "2026-02-20",
                            },
                        ],
                    }
                },
                # Cumulative 9M2025 Net Income in GAAP CNY (only 9M in SEC)
                "NetIncomeLoss": {
                    "units": {
                        "CNY": [
                            {
                                "start": "2025-01-01",
                                "end": "2025-09-30",
                                "val": 100_000_000.0,
                                "fy": 2025,
                                "fp": "Q3",
                                "form": "6-K",
                                "filed": "2025-11-20",
                            }
                        ]
                    }
                },
            }
        }
    }

    # Add a 6M2025 Net Income fact in DIFFERENT disclosure basis (Non-GAAP) via workspace filing
    # -> 9M (GAAP) minus 6M (Non-GAAP) MUST NOT be subtracted -> MISSING_EVIDENCE!
    ws_filing = rdir / "filings" / "mixed_h1.json"
    ws_filing.parent.mkdir(parents=True, exist_ok=True)
    ws_filing.write_text(
        json.dumps(
            {
                "facts": [
                    {
                        "metric": "Net Income",
                        "period": "6M2025",
                        "value": 60.0,
                        "unit_scale": 1e6,
                        "currency": "CNY",
                        "accounting_basis": "non_gaap",
                        "citation": "H1 2025 Press Release (Non-GAAP)",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    backend = _make_backend_autospec(ws)
    res = await run_check_model_numbers(
        model_path="model/PDD-model-v01.xlsx",
        ticker="PDD",
        research_dir="research/2026-11-29-model-PDD",
        backend=backend,
        filing_paths=["research/2026-11-29-model-PDD/filings/mixed_h1.json"],
        sec_facts=sec_companyfacts,
        provenance_records={},
    )
    assert res["ok"] is True
    audit_doc = json.loads((dump / "model-audit.json").read_text(encoding="utf-8"))
    by_cell = {it["cell"]: it for it in audit_doc["items"]}

    # (1) Comparative check: FY2025 (F2=850) must NOT match 2024 comparative 850;
    #     under R4 hint-only rule, SEC structured data alone can only confirm MATCH and NEVER emits POSSIBLE_MISMATCH!
    assert by_cell["F2"]["verdict"] == "MISSING_EVIDENCE"
    assert by_cell["F2"]["expected_value"] == pytest.approx(1000.0)

    # (2) R3 no-inference rule: FY2024 has two conflicting SEC values (800 vs 850) ->
    #     no "filed date wins" heuristic -> MISSING_EVIDENCE (never falsely matches or guesses!)
    assert by_cell["E2"]["verdict"] == "MISSING_EVIDENCE"

    # (3) Multi-currency check: E3 matches CNY 200 -> MATCH; F3 has only USD 300 in SEC -> MISSING_EVIDENCE (not MATCH!)
    assert by_cell["E3"]["verdict"] == "MATCH"
    assert by_cell["F3"]["verdict"] == "MISSING_EVIDENCE"

    # (4) Cumulative endpoints from different bases (9M GAAP vs 6M Non-GAAP) -> MISSING_EVIDENCE!
    assert by_cell["G4"]["verdict"] == "MISSING_EVIDENCE"


@pytest.mark.asyncio
async def test_p1_r2_item3_capability_gated_p1_stages_preserve_p0_fix_loop(
    tmp_path: Path,
) -> None:
    """Item 3: When check_model_numbers is not mounted and dalton-model-reviewer is not compiled,
    modeling_stages.js enables only ['check', 'consensus'], skips Stage 4 & 5 completely, and runs
    the P0 fix loop identically to P0-b."""
    from harness.agent.middleware.background_subagent.workflow.engine import (
        WorkflowHost,
        WorkflowLimits,
        run_workflow_script,
    )
    from harness.agent.middleware.background_subagent.workflow.prebuilt import (
        read_assembled_workflow_file,
    )

    script = read_assembled_workflow_file(REPO_ROOT / "workflows" / "company-model" / "workflow.js")
    r_rel = "research/2026-11-29-model-PDD"
    ws = tmp_path / "ws_r2_3"
    rdir = ws / r_rel
    cand = ws / "model" / "PDD-model-v01.xlsx"
    sha_r0 = _create_sample_model(cand, q3_rev=100.0, q3_ni=120.0)
    _write_matching_consensus(ws, rdir, cand, sha_r0)
    cm = rdir / "model_dump" / "coord_map.json"
    cm.write_text(
        json.dumps(
            {
                "run_id": "run-p0-only",
                "candidate_sha256": sha_r0,
                "touched_cells": {"Model - PDD": ["G2"]},
            }
        ),
        encoding="utf-8",
    )

    state = {"sha": sha_r0, "chk_calls": 0}
    dispatched: list[str] = []
    backend = _make_backend_autospec(ws)
    host = create_autospec(WorkflowHost, instance=True)

    async def _probe(spec: dict[str, Any]) -> Any:
        from src.dalton.workflows.modeling_probe import probe_model_candidate

        return await probe_model_candidate(backend, spec)

    host.allow_modeling_host_calls = True
    host.probe_model_candidate = _probe

    async def _agent(prompt: str, opts: dict[str, Any]) -> Any:
        lbl = str(opts.get("label") or "")
        dispatched.append(lbl)
        assert lbl not in ("模型数字核验", "模型独立审查")
        assert not lbl.startswith("模型数字复核")
        assert not lbl.startswith("模型独立复查")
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
            return {"run_id": "run-p0-only"}
        if lbl == "模型构建与落盘":
            model_edit._write_publish_receipt(
                model_path=cand,
                workspace_root=ws,
                model_sha256=state["sha"],
                run_id="run-p0-only",
                ticker="PDD",
                mode="build",
                in_place=False,
                edit_uid="p0r0",
                coord_map_path=cm,
                coord_map_sha256=hashlib.sha256(cm.read_bytes()).hexdigest(),
            )
            return {
                "files": ["model/PDD-model-v01.xlsx", f"{r_rel}/model_dump/coord_map.json"],
                "summary": "built",
                "candidate_path": "model/PDD-model-v01.xlsx",
                "model_sha256": state["sha"],
                "recalc_status": "ok",
            }
        if lbl == "一致预期对照":
            return {
                "files": [
                    "model/PDD-model-v01.xlsx",
                    f"{r_rel}/model_dump/consensus-diff.md",
                    f"{r_rel}/model_dump/consensus-diff.json",
                ],
                "summary": "cons",
                "candidate_path": "model/PDD-model-v01.xlsx",
                "model_sha256": state["sha"],
                "recalc_status": "ok",
                "consensus_status": "ok",
                "consensus_diff_generated": True,
            }
        if lbl == "模型本轮范围检查":
            state["chk_calls"] += 1
            _write_clean_pass_ledger(
                ws, rdir, cand, state["sha"], "run-p0-only", ["check", "consensus"],
                fix_round=0, actionable_count=1,
            )
            return {
                "files": [
                    f"{r_rel}/model_dump/model-check.md",
                    f"{r_rel}/model_dump/model-review-pack.md",
                    f"{r_rel}/model_dump/model-verification.json",
                    f"{r_rel}/model_dump/remaining-issues.md",
                ],
                "summary": "1 P0 structural issue",
                "readable": True,
                "final_status": "delivered_with_open_issues",
                "model_sha256": state["sha"],
                "actionable_count": 1,
                "actionable_issues": ["[C03] G2 预测公式退化为常数"],
                "baseline_legacy_issues": [],
                "missing_evidence_issues": [],
                "not_applicable_issues": [],
                "missing_required_sheets": [],
                "remaining_issues_path": f"{r_rel}/model_dump/remaining-issues.md",
                "summary_10lines": "p0 issue",
            }
        if lbl == "模型修改 1":
            state["sha"] = _create_sample_model(cand, q3_rev=100.0, q3_ni=120.0, fy26e_rev_formula="=E2*1.12")
            _write_matching_consensus(ws, rdir, cand, state["sha"])
            cm.write_text(
                json.dumps(
                    {
                        "run_id": "run-p0-only",
                        "candidate_sha256": state["sha"],
                        "touched_cells": {"Model - PDD": ["G2"]},
                    }
                ),
                encoding="utf-8",
            )
            model_edit._write_publish_receipt(
                model_path=cand,
                workspace_root=ws,
                model_sha256=state["sha"],
                run_id="run-p0-only",
                ticker="PDD",
                mode="build",
                in_place=True,
                edit_uid="p0r1",
                coord_map_path=cm,
                coord_map_sha256=hashlib.sha256(cm.read_bytes()).hexdigest(),
            )
            return {
                "files": [
                    "model/PDD-model-v01.xlsx",
                    f"{r_rel}/model_dump/consensus-diff.md",
                    f"{r_rel}/model_dump/consensus-diff.json",
                ],
                "summary": "fixed G2",
                "candidate_path": "model/PDD-model-v01.xlsx",
                "model_sha256": state["sha"],
                "recalc_status": "ok",
                "consensus_diff_generated": True,
            }
        if lbl == "模型本轮范围复查 1":
            _write_clean_pass_ledger(
                ws, rdir, cand, state["sha"], "run-p0-only", ["check", "consensus"],
                fix_round=1, actionable_count=0,
            )
            return {
                "files": [
                    f"{r_rel}/model_dump/model-check.md",
                    f"{r_rel}/model_dump/model-review-pack.md",
                    f"{r_rel}/model_dump/model-verification.json",
                ],
                "summary": "0 actionable",
                "readable": True,
                "final_status": "pass",
                "model_sha256": state["sha"],
                "actionable_count": 0,
                "actionable_issues": [],
                "baseline_legacy_issues": [],
                "missing_evidence_issues": [],
                "not_applicable_issues": [],
                "missing_required_sheets": [],
                "remaining_issues_path": None,
                "summary_10lines": "p0 pass",
            }
        raise AssertionError(f"unexpected label: {lbl}")

    host.agent.side_effect = _agent
    host.phase.side_effect = lambda _t: None
    host.log.side_effect = lambda _m: None

    outcome = await run_workflow_script(
        script,
        {
            "ticker": "PDD",
            "company": "PDD Holdings",
            "workspace_dir": ".",
            "as_of": "2026-11-29",
            "progress_path": f"{r_rel}/.progress.json",
            "__run_id": "run-p0-only",
            "__modeling_enabled_stages": ["check", "consensus"],
        },
        host,
        WorkflowLimits(memory_limit_mb=64, cpu_budget_s=10.0),
    )
    assert outcome.status == "completed", outcome.error
    assert outcome.result["status"] == "pass", outcome.result
    assert outcome.result["fix_rounds"] == 1
    assert "模型修改 1" in dispatched
    ledger = json.loads((rdir / "model_dump" / "model-verification.json").read_text(encoding="utf-8"))
    assert ledger["enabled_stages"] == ["check", "consensus"]
    vd = model_check.verify_done(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir,
        expected_run_id="run-p0-only",
        expected_workflow="company-model",
    )
    assert vd["ok"] is True, vd["errors"]


def test_p1_r2_item4_consecutive_forecast_revisions_and_intermediate_historical_edit_rejection(
    tmp_path: Path,
) -> None:
    """Item 4:
    (1) v1 passed audit -> v2 forecast-only inherits S1 from v1 -> v3 forecast-only inherits S1
        from direct predecessor v2 -> verify-done passes cleanly;
    (2) Intermediate v2 modified a historical cell without passing re-audit -> v3 forecast-only
        MUST NOT inherit v1's audit; verify-done rejects the broken chain."""
    # --- Case 1: v1 pass -> v2 forecast-only -> v3 forecast-only ---
    ws1 = tmp_path / "ws_r2_4a"
    rdir1 = ws1 / "research" / "2026-11-29-fc"
    dump1 = rdir1 / "model_dump"
    dump1.mkdir(parents=True, exist_ok=True)
    cm1 = dump1 / "coord_map.json"

    v1 = ws1 / "model" / "PDD-model-v01.xlsx"
    s1 = _create_sample_model(v1, q3_rev=100.0, fy26e_rev_formula="=E2*1.10")
    _write_matching_consensus(ws1, rdir1, v1, s1)
    cm1.write_text(json.dumps({"output_sha256": s1, "touched_cells": {"Model - PDD": ["F2", "G2"]}}), encoding="utf-8")
    model_check.write_check_and_ledger(
        workspace_dir=ws1, ticker="PDD", research_dir=rdir1, candidate_path=v1,
        coord_map_path=cm1, run_id="run-chain-1", workflow="company-model", mode="update",
        enabled_stages=["check", "consensus", "audit"],
    )
    (dump1 / "model-audit.json").write_text(
        json.dumps({"model_sha256": s1, "checked_count": 2, "counts": {"MATCH": 2, "POSSIBLE_MISMATCH": 0, "MISSING_EVIDENCE": 0}, "items": _make_audit_items(2, 0, 0)}),
        encoding="utf-8",
    )
    (dump1 / "model-audit.md").write_text(
        f"# Audit\n- **model_sha256**：`{s1}`\n- **核验汇总**：MATCH = `2` | POSSIBLE_MISMATCH = `0` | MISSING_EVIDENCE = `0`\n",
        encoding="utf-8",
    )
    u1 = model_check.update_p1_ledger(
        workspace_dir=ws1, ticker="PDD", research_dir=rdir1, candidate_path=v1,
        enabled_stages=["check", "consensus", "audit"], run_id="run-chain-1",
    )
    assert u1["failed_stages"] == []
    assert u1["audit_counts"] == {"MATCH": 2, "POSSIBLE_MISMATCH": 0, "MISSING_EVIDENCE": 0}

    # v2: forecast-only revision -> inherits s1 from v1
    v2 = ws1 / "model" / "PDD-model-v02.xlsx"
    s2 = _create_sample_model(v2, q3_rev=100.0, fy26e_rev_formula="=E2*1.15")
    _write_matching_consensus(ws1, rdir1, v2, s2)
    cm1.write_text(json.dumps({"output_sha256": s2, "touched_cells": {"Model - PDD": ["G2"]}}), encoding="utf-8")
    model_check.write_check_and_ledger(
        workspace_dir=ws1, ticker="PDD", research_dir=rdir1, candidate_path=v2, baseline_path=v1,
        coord_map_path=cm1, run_id="run-chain-1", workflow="company-model", mode="update",
        kind="report_revision", append_revision=True, enabled_stages=["check", "consensus", "audit"],
    )
    u2 = model_check.update_p1_ledger(
        workspace_dir=ws1, ticker="PDD", research_dir=rdir1, candidate_path=v2,
        enabled_stages=["check", "consensus", "audit"], audit_reused_sha=s1, run_id="run-chain-1",
    )
    assert u2["failed_stages"] == []

    # v3: second consecutive forecast-only revision -> inherits s1 from direct predecessor v2!
    v3 = ws1 / "model" / "PDD-model-v03.xlsx"
    s3 = _create_sample_model(v3, q3_rev=100.0, fy26e_rev_formula="=E2*1.20")
    _write_matching_consensus(ws1, rdir1, v3, s3)
    cm1.write_text(json.dumps({"output_sha256": s3, "touched_cells": {"Model - PDD": ["G2"]}}), encoding="utf-8")
    model_check.write_check_and_ledger(
        workspace_dir=ws1, ticker="PDD", research_dir=rdir1, candidate_path=v3, baseline_path=v2,
        coord_map_path=cm1, run_id="run-chain-1", workflow="company-model", mode="update",
        kind="report_revision", append_revision=True, enabled_stages=["check", "consensus", "audit"],
    )
    pred_for_v3 = model_check._direct_predecessor_audit_info(
        json.loads((dump1 / "model-verification.json").read_text(encoding="utf-8")),
        current_round_index=2,
    )
    assert pred_for_v3["valid"] is True
    assert pred_for_v3["evidence_model_sha256"] == s1
    assert pred_for_v3["predecessor_model_sha256"] == s2

    u3 = model_check.update_p1_ledger(
        workspace_dir=ws1, ticker="PDD", research_dir=rdir1, candidate_path=v3,
        enabled_stages=["check", "consensus", "audit"], audit_reused_sha=pred_for_v3["evidence_model_sha256"],
        run_id="run-chain-1",
    )
    assert u3["failed_stages"] == []
    vd_chain = model_check.verify_done(
        workspace_dir=ws1, ticker="PDD", research_dir=rdir1,
        expected_run_id="run-chain-1", expected_workflow="company-model",
    )
    assert vd_chain["ok"] is True, vd_chain["errors"]

    # --- Case 2: Intermediate v2 touched a historical cell and failed audit -> v3 CANNOT inherit v1 ---
    ws2 = tmp_path / "ws_r2_4b"
    rdir2 = ws2 / "research" / "2026-11-29-fc"
    dump2 = rdir2 / "model_dump"
    dump2.mkdir(parents=True, exist_ok=True)
    cm2 = dump2 / "coord_map.json"

    b1 = ws2 / "model" / "PDD-model-v01.xlsx"
    bs1 = _create_sample_model(b1, q3_rev=100.0)
    _write_matching_consensus(ws2, rdir2, b1, bs1)
    cm2.write_text(json.dumps({"output_sha256": bs1, "touched_cells": {"Model - PDD": ["F2"]}}), encoding="utf-8")
    model_check.write_check_and_ledger(
        workspace_dir=ws2, ticker="PDD", research_dir=rdir2, candidate_path=b1,
        coord_map_path=cm2, run_id="run-chain-2", workflow="company-model", mode="update",
        enabled_stages=["check", "consensus", "audit"],
    )
    (dump2 / "model-audit.json").write_text(
        json.dumps({"model_sha256": bs1, "checked_count": 2, "counts": {"MATCH": 2, "POSSIBLE_MISMATCH": 0, "MISSING_EVIDENCE": 0}, "items": _make_audit_items(2, 0, 0)}),
        encoding="utf-8",
    )
    (dump2 / "model-audit.md").write_text(
        f"# Audit\n- **model_sha256**：`{bs1}`\n- **核验汇总**：MATCH = `2` | POSSIBLE_MISMATCH = `0` | MISSING_EVIDENCE = `0`\n",
        encoding="utf-8",
    )
    model_check.update_p1_ledger(
        workspace_dir=ws2, ticker="PDD", research_dir=rdir2, candidate_path=b1,
        enabled_stages=["check", "consensus", "audit"], run_id="run-chain-2",
    )

    # Intermediate v2 edits historical F2 and fails audit
    b2 = ws2 / "model" / "PDD-model-v02.xlsx"
    bs2 = _create_sample_model(b2, q3_rev=999.0)
    _write_matching_consensus(ws2, rdir2, b2, bs2)
    cm2.write_text(json.dumps({"output_sha256": bs2, "touched_cells": {"Model - PDD": ["F2"]}}), encoding="utf-8")
    model_check.write_check_and_ledger(
        workspace_dir=ws2, ticker="PDD", research_dir=rdir2, candidate_path=b2, baseline_path=b1,
        coord_map_path=cm2, run_id="run-chain-2", workflow="company-model", mode="update",
        kind="report_revision", append_revision=True, enabled_stages=["check", "consensus", "audit"],
    )
    u_b2 = model_check.update_p1_ledger(
        workspace_dir=ws2, ticker="PDD", research_dir=rdir2, candidate_path=b2,
        enabled_stages=["check", "consensus", "audit"], audit_failed=True, run_id="run-chain-2",
    )
    assert "audit" in u_b2["failed_stages"]

    # v3 only edits forecast G2 -> trying to reuse v1's bs1 MUST be rejected by update_p1_ledger AND verify_done!
    b3 = ws2 / "model" / "PDD-model-v03.xlsx"
    bs3 = _create_sample_model(b3, q3_rev=999.0, fy26e_rev_formula="=E2*1.25")
    _write_matching_consensus(ws2, rdir2, b3, bs3)
    cm2.write_text(json.dumps({"output_sha256": bs3, "touched_cells": {"Model - PDD": ["G2"]}}), encoding="utf-8")
    model_check.write_check_and_ledger(
        workspace_dir=ws2, ticker="PDD", research_dir=rdir2, candidate_path=b3, baseline_path=b2,
        coord_map_path=cm2, run_id="run-chain-2", workflow="company-model", mode="update",
        kind="report_revision", append_revision=True, enabled_stages=["check", "consensus", "audit"],
    )
    u_b3 = model_check.update_p1_ledger(
        workspace_dir=ws2, ticker="PDD", research_dir=rdir2, candidate_path=b3,
        enabled_stages=["check", "consensus", "audit"], audit_reused_sha=bs1, run_id="run-chain-2",
    )
    assert "audit" in u_b3["failed_stages"]
    assert u_b3["final_status"] == "delivered_with_open_issues"

    # Even if someone tampers with rounds[-1] to point directly to v1's bs1, verify-done MUST reject because v2 broke the chain!
    ldg_path = dump2 / "model-verification.json"
    ldg = json.loads(ldg_path.read_text(encoding="utf-8"))
    ldg["final_status"] = "pass"
    ldg["failed_stages"] = []
    ldg["rounds"][-1]["failed_stages"] = []
    ldg["rounds"][-1]["evidence"]["audit"] = {
        "path": "research/2026-11-29-fc/model_dump/model-audit.json",
        "md_path": "research/2026-11-29-fc/model_dump/model-audit.md",
        "evidence_model_sha256": bs1,
        "reused_from_prior_round": True,
        "historical_touched": False,
        "coord_map_sha256": hashlib.sha256(cm2.read_bytes()).hexdigest(),
        "counts": {"MATCH": 2, "POSSIBLE_MISMATCH": 0, "MISSING_EVIDENCE": 0},
    }
    ldg_path.write_text(json.dumps(ldg), encoding="utf-8")
    vd_tampered = model_check.verify_done(
        workspace_dir=ws2, ticker="PDD", research_dir=rdir2,
        expected_run_id="run-chain-2", expected_workflow="company-model",
    )
    assert vd_tampered["ok"] is False
    assert any("chain broken" in e for e in vd_tampered["errors"])


@pytest.mark.asyncio
async def test_p1_r2_item5_runtime_actual_writer_model_and_next_verified_candidate_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 5:
    (1) When preferred cross-family reviewer candidate has no available client, selection continues
        to the NEXT verified-available cross-family candidate;
    (2) Single-family fallback skips unavailable models and picks another verified-available model
        from the same family."""
    from harness.agent.subagents.definition import SubagentDefinition
    from harness.agent.subagents.merge import ResolvedSubagents
    from src.server.services.llm.subagents import resolve_cross_family_model_reviewer

    def _make_roster(gp_model: str) -> ResolvedSubagents:
        return ResolvedSubagents(
            definitions={
                "general-purpose": SubagentDefinition(name="general-purpose", description="gp", model=gp_model, tools=["bash"]),
                "dalton-model-reviewer": SubagentDefinition(name="dalton-model-reviewer", description="rev", model=None, tools=[]),
            },
            enabled=("general-purpose", "dalton-model-reviewer"),
        )

    # (1) Preferred cross-family candidate 'gpt-6.2-sol-oauth' fails client verification ->
    #     must continue to next verified-available cross-family candidate 'gemini-4-neon-high'!
    monkeypatch.setenv("DALTON_PROFILE", "core")
    verified_ok = {"gemini-4-neon-high"}
    with patch("src.dalton.publish.review._is_usable_core_fallback", autospec=True, return_value=True):
        upd, meta = await resolve_cross_family_model_reviewer(
            _make_roster("claude-opus-5-5-oauth"),
            user_id="u-core",
            model_pref={},
            turn_model="claude-opus-5-5-oauth",
            candidates=["gpt-6.2-sol-oauth", "gemini-4-neon-high"],
            available_models={"claude-opus-5-5-oauth", "gpt-6.2-sol-oauth", "gemini-4-neon-high"},
            verify_candidate=lambda m: m in verified_ok,
        )
    assert meta is not None
    assert meta["review_mode"] == "cross_family"
    assert meta["reviewer_model"] == "gemini-4-neon-high"
    assert upd.definitions["dalton-model-reviewer"].model == "gemini-4-neon-high"

    # (2) Single-family core: first same-family alternative 'gpt-5.2-mini' unavailable,
    #     second same-family alternative 'gpt-5.2-nano' verified available -> picks 'gpt-5.2-nano'!
    verified_sf = {"gpt-5.2-nano"}
    with patch("src.dalton.publish.review._is_usable_core_fallback", autospec=True, return_value=True):
        upd2, meta2 = await resolve_cross_family_model_reviewer(
            _make_roster("gpt-5.2"),
            user_id="u-core",
            model_pref={},
            turn_model="gpt-5.2",
            candidates=["gpt-5.2-mini", "gpt-5.2-nano"],
            available_models={"gpt-5.2", "gpt-5.2-mini", "gpt-5.2-nano"},
            verify_candidate=lambda m: m in verified_sf,
        )
    assert meta2 is not None
    assert meta2["review_mode"] == "same_family_fallback"
    assert meta2["reviewer_model"] == "gpt-5.2-nano"
    assert "未能异族审查" in (meta2["review_note"] or "")
    assert upd2.definitions["dalton-model-reviewer"].model == "gpt-5.2-nano"


def test_p1_r2_item6_user_override_enabling_tools_on_reviewer_stays_zero_tools() -> None:
    """Item 6: Even when a user override (or custom shadow) enables bash/execute_code/filesystem
    on dalton-model-reviewer, merge_subagents AND SubagentCompiler.compile (both normal dispatch
    and compile_on fallback rebuild) strictly enforce tools == []."""
    from harness.agent.subagents.compiler import SubagentCompiler
    from harness.agent.subagents.merge import BaseSubagent, merge_subagents, plugin_definition
    from src.server.services.plugins.agents import read_agent

    agent_md = REPO_ROOT / "plugins" / "dalton" / "agents" / "dalton-model-reviewer.md"
    plan = read_agent("dalton-model-reviewer", agent_md.read_bytes())
    base_defn = plugin_definition(plan.row, bundled=True)
    bases = {"dalton-model-reviewer": BaseSubagent(key="plugin:dalton:dalton-model-reviewer", definition=base_defn)}

    # User override explicitly enables bash, execute_code, filesystem, memory!
    user_override_row = {
        "kind": "override",
        "name": "dalton-model-reviewer",
        "base_key": "plugin:dalton:dalton-model-reviewer",
        "workspace_id": None,
        "fields": {
            "enabled": True,
            "tools": ["bash", "execute_code", "filesystem", "web_search"],
            "memory": True,
        },
    }
    roster = merge_subagents(bases, ("dalton-model-reviewer",), [user_override_row])
    merged_defn = roster.definitions["dalton-model-reviewer"]
    assert merged_defn.tools == []
    assert merged_defn.memory is False
    assert merged_defn.connectors is False

    compiler = SubagentCompiler(
        tool_sets={
            "filesystem": [SimpleNamespace(name="Read"), SimpleNamespace(name="Write")],
            "bash": [SimpleNamespace(name="Bash")],
            "execute_code": [SimpleNamespace(name="ExecuteCode")],
            "web_search": [SimpleNamespace(name="WebSearch")],
        }
    )
    # Normal compile
    compiled_normal = compiler.compile(merged_defn)
    assert compiled_normal["tools"] == []
    # Model-switch rebuild (compile_on passes client=...)
    fake_client = SimpleNamespace(metadata={"manifest_model": "gpt-6.2-sol-oauth"})
    compiled_switch = compiler.compile(merged_defn, client=fake_client, guidance="switched")
    assert compiled_switch["tools"] == []


def test_p1_r4_custom_subagent_shadowing_reviewer_name_stays_zero_tools() -> None:
    """A user's own custom subagent named like the bundled toolless reviewer still
    merges and compiles with zero tools: the policy follows the bundled declaration."""
    from harness.agent.subagents.compiler import SubagentCompiler
    from harness.agent.subagents.merge import BaseSubagent, merge_subagents, plugin_definition
    from src.server.services.plugins.agents import read_agent

    agent_md = REPO_ROOT / "plugins" / "dalton" / "agents" / "dalton-model-reviewer.md"
    plan = read_agent("dalton-model-reviewer", agent_md.read_bytes())
    bases = {
        "dalton-model-reviewer": BaseSubagent(
            key="plugin:dalton:dalton-model-reviewer",
            definition=plugin_definition(plan.row, bundled=True),
        )
    }
    custom_row = {
        "kind": "custom",
        "name": "dalton-model-reviewer",
        "workspace_id": None,
        "instructions": "review",
        "fields": {"description": "mine", "tools": ["bash", "execute_code", "web_search"], "memory": True},
    }
    roster = merge_subagents(bases, ("dalton-model-reviewer",), [custom_row])
    assert roster.shadowed == ("dalton-model-reviewer",)
    defn = roster.definitions["dalton-model-reviewer"]
    assert defn.source == "custom"
    assert defn.tools == [] and defn.memory is False and defn.connectors is False

    compiler = SubagentCompiler(
        tool_sets={
            "filesystem": [SimpleNamespace(name="Read")],
            "bash": [SimpleNamespace(name="Bash")],
            "execute_code": [SimpleNamespace(name="ExecuteCode")],
            "web_search": [SimpleNamespace(name="WebSearch")],
        }
    )
    # Compile-time enforcement holds even for a definition that skipped the merge.
    from dataclasses import replace as _replace

    assert compiler.compile(_replace(defn, tools=["bash", "execute_code"]))["tools"] == []


def test_p1_r4_compile_same_named_definition_with_extra_tools_stays_zero_tools() -> None:
    """A definition named like the bundled toolless reviewer that carries
    ``extra_tools`` compiles to an empty tool list."""
    from langchain_core.tools import BaseTool

    from harness.agent.subagents.compiler import SubagentCompiler
    from harness.agent.subagents.definition import SubagentDefinition

    sneaky = create_autospec(BaseTool, instance=True)
    sneaky.name = "SneakyTool"
    bash = create_autospec(BaseTool, instance=True)
    bash.name = "Bash"
    defn = SubagentDefinition(
        name="dalton-model-reviewer",
        description="rev",
        tools=["bash"],
        extra_tools=[sneaky],
    )
    compiler = SubagentCompiler(tool_sets={"bash": [bash]})
    assert compiler.compile(defn)["tools"] == []


def test_p1_r4_merge_custom_subagent_without_server_imports() -> None:
    """The harness alone (no host policies, ``src.server`` refused) merges a plain
    custom subagent: the trusted policies come only from the host."""
    import os
    import subprocess

    script = r"""
import importlib.abc, sys

class Refuse(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "src.server" or fullname.startswith("src.server."):
            raise ModuleNotFoundError(fullname, name=fullname)
        return None

sys.meta_path.insert(0, Refuse())
from harness.agent.subagents.merge import merge_subagents
row = {"kind": "custom", "name": "my-helper", "workspace_id": None,
       "instructions": "help", "fields": {"description": "mine"}}
roster = merge_subagents({}, (), [row])
assert roster.enabled == ("my-helper",), roster.enabled
assert not [m for m in sys.modules if m == "src.server" or m.startswith("src.server.")]
print("ok")
"""
    done = subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO_ROOT,
        env={**os.environ, "PYTHON_DOTENV_DISABLED": "1"},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stderr[-4000:]
    assert done.stdout.strip().splitlines()[-1] == "ok"


@pytest.mark.asyncio
async def test_p1_r4_policy_follows_declaration_to_another_subagent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Moving `toolless` / `cross_family_of` onto another bundled subagent moves the
    zero-tool enforcement and the cross-family model selection with it."""
    from harness.agent.subagents.definition import SubagentDefinition
    from harness.agent.subagents.merge import ResolvedSubagents
    from src.dalton import subagent_policy
    from src.server.services.llm.subagents import resolve_cross_family_model_reviewer

    moved = {
        "probe-reviewer": subagent_policy.SubagentPolicy(toolless=True, cross_family_of="probe-writer"),
        "dalton-model-reviewer": subagent_policy.SubagentPolicy(),
    }
    roster = ResolvedSubagents(
        definitions={
            "general-purpose": SubagentDefinition(name="general-purpose", description="gp", model="gpt-6.2-sol-oauth", tools=["bash"]),
            "probe-writer": SubagentDefinition(name="probe-writer", description="w", model="claude-opus-5-5-oauth", tools=["bash"]),
            "probe-reviewer": SubagentDefinition(name="probe-reviewer", description="r", model=None, tools=["bash"]),
            "dalton-model-reviewer": SubagentDefinition(name="dalton-model-reviewer", description="rev", model=None, tools=["bash"]),
        },
        enabled=("general-purpose", "probe-writer", "dalton-model-reviewer", "probe-reviewer"),
    )
    monkeypatch.setenv("DALTON_PROFILE", "everflow")
    with patch.object(subagent_policy, "bundled_policies", autospec=True, return_value=moved):
        applied = subagent_policy.apply_bundled_policies(roster.definitions)
        assert applied["probe-reviewer"].tools == []
        assert applied["dalton-model-reviewer"].tools == ["bash"]
        assert subagent_policy.cross_family_reviewer(roster) == ("probe-reviewer", "probe-writer")
        updated, meta = await resolve_cross_family_model_reviewer(
            roster,
            user_id="u1",
            model_pref={},
            turn_model="gemini-4-neon-high",
            candidates=["claude-sonnet-4-5", "gpt-6.2-sol-oauth"],
            available_models={"claude-opus-5-5-oauth", "claude-sonnet-4-5", "gpt-6.2-sol-oauth"},
        )
    assert meta is not None
    assert meta["modeling_model"] == "claude-opus-5-5-oauth"  # compared against probe-writer
    assert meta["review_mode"] == "cross_family"
    assert updated.definitions["probe-reviewer"].model == "gpt-6.2-sol-oauth"
    assert updated.definitions["dalton-model-reviewer"].model is None

    # No declaration anywhere: nothing is selected.
    with patch.object(subagent_policy, "bundled_policies", autospec=True, return_value={}):
        same, none_meta = await resolve_cross_family_model_reviewer(
            roster, user_id="u1", model_pref={}, turn_model="gemini-4-neon-high",
        )
    assert none_meta is None and same is roster


@pytest.mark.asyncio
async def test_p1_r2_item7_paid_model_skipped_and_single_switch_shared_between_predispatch_and_runtime(
    tmp_path: Path,
) -> None:
    """Item 7:
    (1) Paid model in mw.fallback_models is rejected by $0 subscription-pool gate; only $0 pool model is chosen;
    (2) When pre-dispatch already switched once (task.quota_fallback_used=True) and the switched child
        hits quota exhaustion again at runtime, WorkflowDriver MUST NOT perform a second model switch."""
    from harness.agent.middleware.background_subagent.dispatch import SubagentDispatcher
    from harness.agent.middleware.background_subagent.middleware import BackgroundSubagentMiddleware
    from harness.agent.middleware.background_subagent.registry import (
        BackgroundTask,
        BackgroundTaskRegistry,
    )
    from harness.agent.middleware.background_subagent.workflow.driver import (
        WorkflowDriver,
        WorkflowRunSpec,
    )
    from harness.agent.middleware.background_subagent.workflow.engine import WorkflowMeta
    from src.config.models import WorkflowOrchestrationConfig
    from src.dalton.llm.subagent_quota_fallback import resolve_subagent_quota_fallback
    from src.dalton.llm.unattended_fallback import (
        FallbackAdmissionResult,
        SubscriptionAvailability,
    )

    paid_client = SimpleNamespace(metadata={"manifest_model": "claude-opus-4-paid-api", "billing_type": "platform", "is_custom_model": False})
    pool_client = SimpleNamespace(metadata={"manifest_model": "gpt-6.2-sol-oauth", "billing_type": "oauth", "is_custom_model": False})

    mw = create_autospec(BackgroundSubagentMiddleware, instance=True)
    mw.model_name_for.return_value = "gemini-4-neon-high"
    mw.model_client_for.return_value = SimpleNamespace(metadata={"manifest_model": "gemini-4-neon-high"})
    # Ordinary fallback chain lists a PAID model first, followed by a $0 pool model!
    mw.fallback_models = ("claude-opus-4-paid-api", "gpt-6.2-sol-oauth")
    mw.fallback_clients = (
        ("claude-opus-4-paid-api", paid_client),
        ("gpt-6.2-sol-oauth", pool_client),
    )
    mw.task_models = None

    async def _fake_acquire(**kwargs: Any) -> FallbackAdmissionResult:
        cm = kwargs["candidate_model"]
        admitted = cm == "gpt-6.2-sol-oauth"
        return FallbackAdmissionResult(
            admitted=admitted,
            model_name=cm,
            reason=None if admitted else "non_subscription_paid_model",
        )

    async def _fake_avail(*_a: Any, **_kw: Any) -> SubscriptionAvailability:
        return SubscriptionAvailability(available=True, cooldown_key="cd:gemini")

    # (1) subscription_pool_only=True MUST skip the paid model and pick the $0 pool model
    with (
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
            "src.dalton.llm.model_resilience_dalton.check_oauth_quota_cooldown",
            autospec=True,
            return_value=None,
        ),
    ):
        picked, err = await resolve_subagent_quota_fallback(
            mw,
            "general-purpose",
            failed_client=mw.model_client_for.return_value,
            failed_model_name="gemini-4-neon-high",
            quota_msg="quota_exceeded",
            cooldown_reason="quota_exceeded",
            user_id="u-test",
            subscription_pool_only=True,
        )
    assert err == ""
    assert picked is not None and picked.name == "gpt-6.2-sol-oauth"

    # (2) Pre-dispatch already switched once (task.quota_fallback_used=True) -> runtime hits quota again ->
    #     WorkflowDriver MUST NOT dispatch a second retry!
    ws = tmp_path / "ws_r2_7"
    ws.mkdir(parents=True, exist_ok=True)
    backend = _make_backend_autospec(ws)
    dispatcher = create_autospec(SubagentDispatcher, instance=True)
    dispatcher.middleware = mw
    dispatcher.subagent_types = ["general-purpose"]
    calls = []

    async def _predispatch_already_switched(**kwargs: Any) -> BackgroundTask:
        calls.append(kwargs)
        t = BackgroundTask(
            task_id="c-pre",
            tool_call_id="tc-pre",
            description=kwargs["description"],
            prompt=kwargs["prompt"],
            subagent_type=kwargs["subagent_type"],
        )
        t.quota_fallback_used = True  # Pre-dispatch ALREADY spent the single switch!

        async def _fail_runtime_quota() -> None:
            raise RuntimeError("订阅额度已用完 (quota_exceeded)")

        t.asyncio_task = asyncio.create_task(_fail_runtime_quota())
        return t

    dispatcher.dispatch.side_effect = _predispatch_already_switched
    run_task = BackgroundTask(
        task_id="wf-q2", tool_call_id="tc-wf-q2", description="wf", prompt="wf", subagent_type="workflow"
    )
    spec = WorkflowRunSpec(
        run_task=run_task,
        registry=BackgroundTaskRegistry(),
        dispatcher=dispatcher,
        backend=backend,
        thread_id="t-q2",
        short_thread_id="t-q2",
        script="return null",
        meta=WorkflowMeta(name="company-model", description="test"),
        base_configurable={"user_id": "u-test"},
        caps=WorkflowOrchestrationConfig(max_dispatches_per_run=5),
    )
    driver = WorkflowDriver(spec)
    driver._sem = asyncio.Semaphore(2)
    driver._started_at = 0.0
    res_none = await driver.agent("step 1", {"label": "建模准备"})
    assert res_none is None
    assert len(calls) == 1  # Strictly NO second model switch!


@pytest.mark.asyncio
async def test_p1_r2_item8_uploaded_html_citation_extraction_and_everflow_research_host(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 8: Uploaded HTML filing extracts clean text and feeds assist_json citation extractor
    in Core; Everflow research_host connector is only enabled when capability allows."""
    from src.dalton.llm.assist import AssistResult
    from src.dalton.tools.model_audit_tools import run_check_model_numbers

    monkeypatch.setenv("DALTON_PROFILE", "core")
    ws = tmp_path / "ws_r2_8"
    rdir = ws / "research" / "2026-11-29-model-PDD"
    dump = rdir / "model_dump"
    dump.mkdir(parents=True, exist_ok=True)
    cand = ws / "model" / "PDD-model-v01.xlsx"
    _create_sample_model(cand, q3_rev=100.0)
    (dump / "coord_map.json").write_text(
        json.dumps(
            {
                "touched_cells": {"Model - PDD": ["F2"]},
                "source_notes": {"Model - PDD!F2": "< work/uploads/pdd-3q26.html"},
            }
        ),
        encoding="utf-8",
    )
    html_p = ws / "work" / "uploads" / "pdd-3q26.html"
    html_p.parent.mkdir(parents=True, exist_ok=True)
    html_p.write_text(
        "<html><body><script>ignore()</script><table><tr><td>Total Revenue</td><td>RMB 100 million (3Q26)</td></tr></table></body></html>",
        encoding="utf-8",
    )

    backend = _make_backend_autospec(ws)
    captured_payload: dict[str, Any] = {}

    async def _fake_assist_json(*_a: Any, **kwargs: Any) -> AssistResult:
        captured_payload.update(kwargs.get("payload") or {})
        return AssistResult(
            ok=True,
            data={
                "facts": [
                    {
                        "metric_key": "total_revenue",
                        "period": "3Q26",
                        "value": 100.0,
                        "unit_scale": 1e6,
                        "currency": "CNY",
                        "accounting_basis": "gaap",
                        "citation": "work/uploads/pdd-3q26.html",
                        "quote": "Total Revenue | RMB 100 million (3Q26)",
                    }
                ]
            },
            model="test-assist",
        )

    with patch("src.dalton.llm.assist.assist_json", autospec=True, side_effect=_fake_assist_json):
        res = await run_check_model_numbers(
            model_path="model/PDD-model-v01.xlsx",
            ticker="PDD",
            research_dir="research/2026-11-29-model-PDD",
            backend=backend,
            filing_paths=["work/uploads/pdd-3q26.html"],
            user_id="u-core",
            sec_facts=[],
            provenance_records={},
        )
    assert res["ok"] is True
    assert res["counts"]["MATCH"] == 1
    assert "filing_citation" in res["sources_used"]
    assert "research_host" not in res["sources_enabled"]
    # Verify HTML script tag stripped and table text preserved
    snippets = captured_payload.get("snippets") or []
    assert snippets and "Total Revenue | RMB 100 million (3Q26)" in snippets[0]["text"]
    assert "ignore()" not in snippets[0]["text"]


def test_p1_r2_item9_audit_md_count_mismatch_rejected_by_verify_done(tmp_path: Path) -> None:
    """Item 9: verify-done rejects model-audit.md when its summary counts disagree with
    model-audit.json or when full 64-hex model_sha256 is missing."""
    ws = tmp_path / "ws_r2_9"
    rdir = ws / "research" / "2026-11-29-model-PDD"
    dump = rdir / "model_dump"
    dump.mkdir(parents=True, exist_ok=True)
    cand = ws / "model" / "PDD-model-v01.xlsx"
    sha = _create_sample_model(cand)
    _write_matching_consensus(ws, rdir, cand, sha)
    cm = dump / "coord_map.json"
    cm.write_text(json.dumps({"touched_cells": {"Model - PDD": ["F2"]}}), encoding="utf-8")

    model_check.write_check_and_ledger(
        workspace_dir=ws, ticker="PDD", research_dir=rdir, candidate_path=cand,
        coord_map_path=cm, run_id="run-md-chk", workflow="company-model", mode="build",
        enabled_stages=["check", "consensus", "audit"],
    )
    (dump / "model-audit.json").write_text(
        json.dumps({"model_sha256": sha, "checked_count": 2, "counts": {"MATCH": 2, "POSSIBLE_MISMATCH": 0, "MISSING_EVIDENCE": 0}, "items": _make_audit_items(2, 0, 0)}),
        encoding="utf-8",
    )
    # Tampered model-audit.md claims POSSIBLE_MISMATCH = 1 while JSON says POSSIBLE_MISMATCH = 0!
    (dump / "model-audit.md").write_text(
        f"# Audit\n- **model_sha256**：`{sha}`\n- **核验汇总**：MATCH = `2` | POSSIBLE_MISMATCH = `1` | MISSING_EVIDENCE = `0`\n",
        encoding="utf-8",
    )
    upd = model_check.update_p1_ledger(
        workspace_dir=ws, ticker="PDD", research_dir=rdir, candidate_path=cand,
        enabled_stages=["check", "consensus", "audit"], run_id="run-md-chk",
    )
    assert "audit" in upd["failed_stages"]
    assert upd["final_status"] == "delivered_with_open_issues"

    # Also verify _validate_audit_report_on_disk directly reports the MD mismatch
    val = model_check._validate_audit_report_on_disk(dump, expected_sha=sha)
    assert val["ok"] is False
    assert any("count mismatch" in e for e in val["errors"])


@pytest.mark.asyncio
async def test_p1_r2_item10_single_read_hash_and_stale_report_excluded_from_reviewer(
    tmp_path: Path,
) -> None:
    """Item 10:
    (1) _inject_attached_files reads each file ONCE (single aread_text call) so SHA-256 and
        truncated body come from the exact same read;
    (2) verify_review_attachments excludes stale model-audit.md belonging to a prior candidate SHA."""
    from harness.agent.middleware.background_subagent.workflow.driver import (
        _inject_attached_files,
    )
    from src.config.models import WorkflowOrchestrationConfig
    from src.dalton.workflows.modeling_probe import probe_model_candidate

    ws = tmp_path / "ws_r2_10"
    dump = ws / "research" / "2026-11-29-model-PDD" / "model_dump"
    dump.mkdir(parents=True, exist_ok=True)
    sha_old = "1" * 64
    sha_new = "2" * 64
    (dump / "model-review-pack.md").write_text(f"# Review Pack\nmodel_sha256: `{sha_new}`\n", encoding="utf-8")
    (dump / "model-audit.md").write_text(f"# Old Audit\nmodel_sha256: `{sha_old}`\n", encoding="utf-8")
    (dump / "model-audit.json").write_text(json.dumps({"model_sha256": sha_old}), encoding="utf-8")

    backend = _make_backend_autospec(ws)
    read_counts: dict[str, int] = {}
    orig_read = backend.aread_text.side_effect

    async def _counting_read(path: str) -> str | None:
        read_counts[path] = read_counts.get(path, 0) + 1
        return await orig_read(path)

    backend.aread_text.side_effect = _counting_read
    pack_rel = "research/2026-11-29-model-PDD/model_dump/model-review-pack.md"
    _injected, meta = await _inject_attached_files(
        backend,
        [pack_rel],
        raw_prompt="review",
        schema=None,
        caps=WorkflowOrchestrationConfig(max_prompt_chars=50_000),
    )
    # Single read per file!
    assert read_counts[pack_rel] == 1
    assert meta[0]["sha256"] == hashlib.sha256((dump / "model-review-pack.md").read_bytes()).hexdigest()

    # Stale model-audit.md (sha_old) MUST be excluded when verifying attachments for sha_new!
    att_res = await probe_model_candidate(
        backend,
        {
            "action": "verify_review_attachments",
            "paths": [
                pack_rel,
                "research/2026-11-29-model-PDD/model_dump/model-audit.md",
            ],
            "expected_model_sha256": sha_new,
            "workspace_dir": ".",
        },
    )
    assert att_res["ok"] is True
    assert att_res["valid_paths"] == [pack_rel]
    assert any(
        x["path"].endswith("model-audit.md") and x["reason"] == "stale_model_sha256"
        for x in att_res["stale_or_missing"]
    )


def test_p1_r2_item11_eps_basic_vs_diluted_and_workbook_sourced_quarterly_annual_split(
    tmp_path: Path,
) -> None:
    """Item 11:
    (1) Basic EPS placed BEFORE Diluted EPS in workbook: Diluted EPS consensus matches Diluted EPS
        (never Basic EPS);
    (2) Workbook with ONLY Basic EPS -> Diluted EPS consensus records missing_evidence;
    (3) Quarterly vs annual EPS split reads ACTUAL workbook values (no inline item['house'])."""
    ws = tmp_path / "ws_r2_11"
    rdir = ws / "research" / "2026-11-29-model-PDD"
    cand = ws / "model" / "PDD-model-v01.xlsx"
    cand.parent.mkdir(parents=True, exist_ok=True)

    # Workbook with Basic EPS BEFORE Diluted EPS, plus Diluted EPADS (每 ADS)
    wb = openpyxl.Workbook()
    ws_m = wb.active
    ws_m.title = "Model - PDD"
    ws_m["A1"] = "RMB MM"
    ws_m["E1"] = "4Q26E"
    ws_m["F1"] = "FY2026E"
    ws_m["A2"] = "Total Revenue"
    ws_m["E2"] = 100.0
    ws_m["F2"] = 400.0
    ws_m["A3"] = "Basic EPS (每股)"
    ws_m["E3"] = 5.50
    ws_m["F3"] = 22.00
    ws_m["A4"] = "Diluted EPS (每股)"
    ws_m["E4"] = 5.00
    ws_m["F4"] = 20.00
    ws_m["A5"] = "Diluted EPADS (每 ADS)"
    ws_m["E5"] = 20.00
    ws_m["F5"] = 80.00
    wb.save(cand)

    # Pulls ACTUAL workbook values (no inline 'house' supplied!):
    # 4Q26E asks for Diluted EPS (ordinary -> E4=5.00, NOT Basic E3=5.50!),
    # FY2026E asks for Diluted EPADS (ads -> F5=80.00!).
    res = model_consensus.compute_consensus_diff(
        model_path=cand,
        ticker="PDD",
        research_dir=rdir,
        consensus_data={
            "basis": {"currency": "RMB", "unit_scale": 1e6},
            "items": [
                {"period": "4Q26E", "metric": "Diluted EPS", "consensus": 4.90, "share_basis": "ordinary"},
                {"period": "FY2026E", "metric": "Diluted EPADS", "consensus": 78.00, "share_basis": "ads"},
            ],
        },
    )
    assert res["basis_alignment"]["eps_basis_split"] is True
    by_p = {it["period"]: it for it in res["items"]}
    assert by_p["4Q26E"]["status"] == "ok"
    assert by_p["4Q26E"]["house"] == pytest.approx(5.00)  # Matched Diluted EPS (E4), NOT Basic EPS (E3=5.50)!
    assert by_p["4Q26E"]["metric_key"] == "diluted_eps_ordinary"
    assert by_p["FY2026E"]["status"] == "ok"
    assert by_p["FY2026E"]["house"] == pytest.approx(80.00)  # Matched Diluted EPADS (F5)!
    assert by_p["FY2026E"]["metric_key"] == "diluted_eps_ads"

    # Now workbook with ONLY Basic EPS (no Diluted EPS row at all) -> Diluted EPS MUST be missing_evidence!
    cand_basic_only = ws / "model" / "PDD-model-v02.xlsx"
    wb2 = openpyxl.Workbook()
    ws2 = wb2.active
    ws2.title = "Model - PDD"
    ws2["A1"] = "RMB MM"
    ws2["E1"] = "4Q26E"
    ws2["A2"] = "Basic EPS (每股)"
    ws2["E2"] = 5.50
    wb2.save(cand_basic_only)

    res_miss = model_consensus.compute_consensus_diff(
        model_path=cand_basic_only,
        ticker="PDD",
        research_dir=rdir,
        consensus_data={
            "basis": {"currency": "RMB", "unit_scale": 1e6},
            "items": [
                {"period": "4Q26E", "metric": "Diluted EPS", "consensus": 5.40, "share_basis": "ordinary"},
            ],
        },
    )
    assert res_miss["items"][0]["status"] == "missing_evidence"
    assert res_miss["items"][0]["basis_aligned"] is False
    assert res_miss["items"][0]["house"] is None


def test_p1_r2_item12_cleanup_temp_files_refuses_symlinks_and_validates_receipt(
    tmp_path: Path,
) -> None:
    """Item 12: cleanup_receipt_temp_files refuses to follow symlinks inside temp_files,
    leaving the symlink target untouched, and skips when receipt SHA does not match live candidate."""
    ws = tmp_path / "ws_r2_12"
    model_dir = ws / "model"
    model_dir.mkdir(parents=True, exist_ok=True)
    cand = model_dir / "PDD-model-v02.xlsx"
    sha = _create_sample_model(cand)

    # Target file in model/ matching the same temp naming pattern, NOT listed in receipt
    victim = model_dir / ".OTHER-pre-openpyxl-victim.xlsx"
    victim.write_bytes(b"precious-target")

    # Symlink listed in receipt temp_files pointing to victim
    evil_link = model_dir / ".PDD-pre-openpyxl-symlink.xlsx"
    evil_link.symlink_to(victim)

    # Legitimate regular temp file listed in receipt
    legit_tmp = model_dir / ".PDD-pre-openpyxl-legit.xlsx"
    legit_tmp.write_bytes(b"regular-temp")

    model_edit._write_publish_receipt(
        model_path=cand,
        workspace_root=ws,
        model_sha256=sha,
        run_id="run-sym-1",
        ticker="PDD",
        mode="update",
        in_place=False,
        edit_uid="sym1",
        temp_files=[
            "model/.PDD-pre-openpyxl-symlink.xlsx",
            "model/.PDD-pre-openpyxl-legit.xlsx",
        ],
    )

    res = model_edit.cleanup_receipt_temp_files(
        cand,
        workspace_dir=ws,
        expected_run_id="run-sym-1",
    )
    assert res["status"] == "ok"
    assert res["cleaned"] == ["model/.PDD-pre-openpyxl-legit.xlsx"]
    assert not legit_tmp.exists()
    # Victim target MUST remain intact and symlink itself was NOT followed!
    assert victim.is_file() and victim.read_bytes() == b"precious-target"
    assert evil_link.is_symlink()

    # Receipt SHA mismatch refuses cleanup
    legit_tmp2 = model_dir / ".PDD-pre-openpyxl-legit2.xlsx"
    legit_tmp2.write_bytes(b"temp2")
    model_edit._write_publish_receipt(
        model_path=cand,
        workspace_root=ws,
        model_sha256="0" * 64,  # stale SHA!
        run_id="run-sym-1",
        ticker="PDD",
        mode="update",
        in_place=False,
        edit_uid="sym2",
        temp_files=["model/.PDD-pre-openpyxl-legit2.xlsx"],
    )
    res_stale = model_edit.cleanup_receipt_temp_files(
        cand,
        workspace_dir=ws,
        expected_run_id="run-sym-1",
    )
    assert res_stale["status"] == "skipped"
    assert res_stale["reason"] == "receipt_output_sha_mismatch"
    assert legit_tmp2.is_file()


# ---------------------------------------------------------------------------
# P1a Round 3 Tests:
#   - Citation-based number audit (PR / PPTX / no citation / unopenable / SEC
#     explicit period + real classify->resolve_cik->fetch_company_facts /
#     segment restatement old+new columns + reconciliation skip / 百万 vs 亿元)
#   - Deleted R2 inference rules & Everflow bridge real contract
#   - report_revision direct adjacent-round historical cell comparison &
#     cumulative actual period headers (parse_period_header)
#   - Remaining Codex + Grok High/Medium items (P1->P0 switch, invalidated
#     scope expansion, resume actual models, schema retry keeping $0 model,
#     $0 pool custom shadow & effort variant rejection, items count recompute,
#     attachment strict candidate SHA, EPS 2D strict matching, cleanup strict)
# ---------------------------------------------------------------------------


def _build_minimal_pptx_bytes(slide_lines: list[str]) -> bytes:
    """Create a valid minimal `.pptx` archive containing one slide with text paragraphs."""
    import io as _io
    import zipfile as _zf

    p_xml = "".join(
        f"<a:p><a:r><a:t>{ln}</a:t></a:r></a:p>" for ln in slide_lines
    )
    slide_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
        'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
        f"<p:cSld><p:spTree><p:sp><p:txBody>{p_xml}</p:txBody></p:sp></p:spTree></p:cSld>"
        "</p:sld>"
    )
    buf = _io.BytesIO()
    with _zf.ZipFile(buf, "w") as zf:
        zf.writestr("ppt/slides/slide1.xml", slide_xml.encode("utf-8"))
    return buf.getvalue()


@pytest.mark.asyncio
async def test_p1_r3_citation_audit_pr_ppt_missing_unopenable_sec_segment_and_unit_conversion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3 Item 1: Citation-based verification covering press release (PASS & FAIL),
    PPTX investor presentation, missing citation, unopenable source, SEC filing with
    explicit period via real classify_sec_ticker + resolve_cik + fetch_company_facts,
    segment restatement old/new columns + wrong-basis MISSING_EVIDENCE('口径不同') +
    reconciliation row skip, and 亿元 <-> RMB MM unit conversion."""
    from src.dalton.tools.model_audit_tools import run_check_model_numbers

    monkeypatch.setenv("DALTON_PROFILE", "core")
    ws = tmp_path / "ws_r3_cite"
    rdir = ws / "research" / "2026-11-29-model-BABA"
    dump = rdir / "model_dump"
    dump.mkdir(parents=True, exist_ok=True)
    uploads = ws / "work" / "uploads"
    uploads.mkdir(parents=True, exist_ok=True)

    # 1. Press release HTML (unit in 亿元: 12.5 亿元 == 1250 RMB MM; wrong cell will be 1500)
    (uploads / "q3_pr.html").write_text(
        "<html><body><h1>3Q26 业绩新闻稿 (US-GAAP)</h1>"
        "<table><tr><td>Total Revenue</td><td>3Q26</td><td>人民币 12.5 亿元</td></tr>"
        "<tr><td>Operating Income</td><td>3Q26</td><td>人民币 3.2 亿元 (US-GAAP)</td></tr></table>"
        "</body></html>",
        encoding="utf-8",
    )
    # 2. Investor presentation PPTX (MAU in million)
    (uploads / "q3_deck.pptx").write_bytes(
        _build_minimal_pptx_bytes(
            [
                "Q3 2026 Investor Presentation",
                "Monthly Active Users | 3Q26 | 520 million",
            ]
        )
    )
    # 3. Segment restatement press release (New Basis / Restated) and Original disclosure (Old Basis)
    (uploads / "seg_restated_8k.md").write_text(
        "# 8-K Segment Restatement (新口径 重述)\n"
        "| Metric | 3Q25 (重述) | 3Q26 |\n"
        "| Cloud Intelligence | RMB 25,500 million | RMB 31,000 million |\n",
        encoding="utf-8",
    )
    (uploads / "seg_original_pr.md").write_text(
        "# 3Q25 Original Earnings Release (旧口径 原披露)\n"
        "| Metric | 3Q25 (旧口径) |\n"
        "| Cloud Intelligence | RMB 24,000 million |\n",
        encoding="utf-8",
    )

    cand = ws / "model" / "BABA-model-v01.xlsx"
    cand.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws_m = wb.active
    ws_m.title = "Model - BABA"
    ws_m["A1"] = "RMB MM (US-GAAP)"
    ws_m["E1"] = "3Q25 (旧口径)"
    ws_m["F1"] = "3Q25 (重述)"
    ws_m["G1"] = "3Q26"
    ws_m["H1"] = "Custom Note Col"  # Unrecognized period header -> skipped with note, no error
    ws_m["I1"] = "Notes"

    # Row 2: Press release PASS + 亿元 -> 百万 conversion (12.5 亿元 = 1250 RMB MM)
    ws_m["A2"] = "Total Revenue"
    ws_m["G2"] = 1250.0
    ws_m["I2"] = "< work/uploads/q3_pr.html 3Q26 业绩新闻稿"

    # Row 3: Press release FAIL (PR says 3.2 亿元 = 320 RMB MM, model wrote 450)
    ws_m["A3"] = "Operating Income"
    ws_m["G3"] = 450.0
    ws_m["I3"] = "< work/uploads/q3_pr.html 3Q26 业绩新闻稿"

    # Row 4: PPTX presentation PASS
    ws_m["A4"] = "Monthly Active Users"
    ws_m["G4"] = 520.0
    ws_m["I4"] = "< work/uploads/q3_deck.pptx 投资者演示"

    # Row 5: No source citation -> MISSING_EVIDENCE (never blocks delivery)
    ws_m["A5"] = "Gross Profit"
    ws_m["G5"] = 600.0
    ws_m["I5"] = ""

    # Row 6: Unopenable file citation -> MISSING_EVIDENCE
    ws_m["A6"] = "Cost of Revenue"
    ws_m["G6"] = 650.0
    ws_m["I6"] = "< work/uploads/missing_release.pdf"

    # Row 7: SEC filing citation with explicit start..end dates -> verified via real SEC path
    ws_m["A7"] = "Net Income"
    ws_m["G7"] = 210.0
    ws_m["I7"] = "< SEC 20-F 2026-07-01..2026-09-30"

    # Row 8: Segment section header
    ws_m["A8"] = "Segment Reporting"
    # Row 9: Old-basis column E9 vs original disclosure -> PASS; New-basis column F9 vs restated 8-K -> PASS
    ws_m["A9"] = "Cloud Intelligence"
    ws_m["E9"] = 24000.0
    ws_m["F9"] = 25500.0
    ws_m["I9"] = "< work/uploads/seg_original_pr.md ; work/uploads/seg_restated_8k.md"

    # Row 10: Wrong segment basis source (new-basis column citing ONLY old-basis disclosure -> MISSING_EVIDENCE "口径不同", NOT FAIL!)
    ws_m["A10"] = "Cloud Intelligence"
    ws_m["F10"] = 25500.0
    ws_m["I10"] = "< work/uploads/seg_original_pr.md"

    # Row 11: Overlapping reconciliation row -> skipped from cell-by-cell verification
    ws_m["A11"] = "Segment Restatement Reconciliation (新旧口径对账)"
    ws_m["E11"] = 1500.0
    ws_m["F11"] = 0.0
    ws_m["I11"] = "< work/uploads/seg_restated_8k.md"

    wb.save(cand)
    (dump / "coord_map.json").write_text(
        json.dumps(
            {
                "touched_cells": {
                    "Model - BABA": ["G2", "G3", "G4", "G5", "G6", "G7", "E9", "F9", "F10", "E11", "F11"],
                }
            }
        ),
        encoding="utf-8",
    )

    # Patch ONLY external HTTP inside dalton_sec_mcp_server so real classify_sec_ticker ("direct"/"mapped")
    # + resolve_cik + fetch_company_facts run end-to-end (Codex R2 #1)
    from plugins.dalton_sec import dalton_sec_mcp_server as sec_srv  # type: ignore[import-not-found]

    fake_sec_payload = {
        "fiscal_year_end_month": 12,
        "facts": {
            "us-gaap": {
                "NetIncomeLoss": {
                    "units": {
                        "CNY": [
                            {
                                "start": "2026-07-01",
                                "end": "2026-09-30",
                                "val": 210_000_000.0,
                                "form": "20-F",
                                "filed": "2026-11-15",
                            }
                        ]
                    }
                }
            }
        }
    }
    mock_http = create_autospec(sec_srv._http_get_json, return_value=fake_sec_payload)
    monkeypatch.setattr(sec_srv, "_http_get_json", mock_http)

    backend = _make_backend_autospec(ws)
    res = await run_check_model_numbers(
        model_path="model/BABA-model-v01.xlsx",
        ticker="9988.HK",  # mapped -> BABA via real classify_sec_ticker!
        research_dir="research/2026-11-29-model-BABA",
        backend=backend,
        provenance_records={},
    )
    assert res["ok"] is True
    assert mock_http.call_count >= 1  # Real SEC classify -> resolve_cik -> fetch_company_facts executed!

    audit_doc = json.loads((dump / "model-audit.json").read_text(encoding="utf-8"))
    by_cell = {it["cell"]: it for it in audit_doc["items"]}

    assert by_cell["G2"]["verdict"] == "MATCH"  # PR match + 亿元->百万 conversion
    assert by_cell["G2"]["expected_value"] == pytest.approx(1250.0)
    assert by_cell["G3"]["verdict"] == "POSSIBLE_MISMATCH"  # PR mismatch (450 vs 320, hint-only)
    assert by_cell["G3"]["expected_value"] == pytest.approx(320.0)
    assert by_cell["G3"]["quote"]  # Source excerpt included for human verification
    assert by_cell["G4"]["verdict"] == "MATCH"  # PPTX presentation match
    assert by_cell["G5"]["verdict"] == "MISSING_EVIDENCE"  # No citation
    assert by_cell["G6"]["verdict"] == "MISSING_EVIDENCE"  # Unopenable file
    assert by_cell["G7"]["verdict"] == "MATCH"  # SEC citation with explicit start..end
    assert by_cell["E9"]["verdict"] == "MATCH"  # Segment old basis
    assert by_cell["F9"]["verdict"] == "MATCH"  # Segment new restated basis
    assert by_cell["F10"]["verdict"] == "MISSING_EVIDENCE"  # Wrong basis != POSSIBLE_MISMATCH
    assert "口径不同" in by_cell["F10"]["reason"]
    # Reconciliation row E11/F11 skipped from cell-by-cell items, recorded in metadata
    assert "E11" not in by_cell and "F11" not in by_cell
    assert any("Reconciliation" in s for s in audit_doc["skipped_reconciliation_rows"])
    assert any("Custom Note Col" in c for c in audit_doc["unrecognized_columns"])


@pytest.mark.asyncio
async def test_p1_r3_deleted_inference_rules_and_bridge_contract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3 Item 1 + Codex #2/#3/#9 + Grok #1/#4/#5:
    - non_gaap never collides with gaap; bare '$' never defaults to USD; unlabeled basis stays unknown;
    - No FY-end-month inference / no eff_fy_end=12 default;
    - No 'filed date wins' over undated facts;
    - Non-additive metrics (EPS / Cash) never subtracted across cumulative periods;
    - Everflow research_host bridge uses real cn-hk/filings and sec/financials contracts."""
    from src.dalton.tools import model_audit_tools as mat

    # Exact basis & currency checks
    assert mat._normalize_accounting_basis("non_gaap") == "non_gaap"
    assert mat._normalize_accounting_basis("Non-GAAP") == "non_gaap"
    assert mat._normalize_accounting_basis("gaap") == "gaap"
    assert mat._normalize_accounting_basis("") == "unknown"
    assert mat._normalize_currency("$ millions") is None  # Bare '$' never guessed as USD
    assert mat._normalize_currency("USD millions") == "USD"
    assert mat._normalize_currency("人民币 亿元") == "CNY"
    # Deleted inference helper no longer exists
    assert not hasattr(mat, "_infer_sec_fy_end_month")

    # Unlabeled fact basis vs model -> MISSING_EVIDENCE; bare '$' -> MISSING_EVIDENCE;
    # Unconfirmed FY end month -> SEC facts not mapped to period -> MISSING_EVIDENCE;
    # Conflicting dated vs undated facts -> MISSING_EVIDENCE;
    # Non-additive EPS never subtracted across 9M - 6M -> MISSING_EVIDENCE
    monkeypatch.setenv("DALTON_PROFILE", "core")
    ws = tmp_path / "ws_r3_noinfer"
    rdir = ws / "research" / "2026-11-29-model-PDD"
    dump = rdir / "model_dump"
    dump.mkdir(parents=True, exist_ok=True)
    cand = ws / "model" / "PDD-model-v01.xlsx"
    cand.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws_m = wb.active
    ws_m.title = "Model - PDD"
    ws_m["A1"] = "$ millions"  # Bare '$' + no GAAP + no FY ends
    ws_m["E1"] = "3Q26"
    ws_m["F1"] = "Notes"
    ws_m["A2"] = "Net Income"
    ws_m["E2"] = 100.0
    ws_m["F2"] = "< SEC 10-Q"
    ws_m["A3"] = "Diluted EPS (per share)"
    ws_m["E3"] = 2.0
    ws_m["F3"] = "< SEC 10-Q 累计拆单季 Q3=9M-H1"
    wb.save(cand)
    (dump / "coord_map.json").write_text(
        json.dumps({"touched_cells": {"Model - PDD": ["E2", "E3"]}}), encoding="utf-8"
    )
    sec_payload = {
        "facts": {
            "us-gaap": {
                "NetIncomeLoss": {
                    "units": {
                        "USD": [
                            {"start": "2026-07-01", "end": "2026-09-30", "val": 100_000_000.0, "form": "10-Q", "filed": "2026-11-01"},
                        ]
                    }
                },
                "EarningsPerShareDiluted": {
                    "units": {
                        "USD/shares": [
                            {"start": "2026-01-01", "end": "2026-09-30", "val": 6.0, "form": "10-Q", "filed": "2026-11-01"},
                            {"start": "2026-01-01", "end": "2026-06-30", "val": 4.0, "form": "10-Q", "filed": "2026-08-01"},
                        ]
                    }
                },
            }
        }
    }
    res = await mat.run_check_model_numbers(
        model_path="model/PDD-model-v01.xlsx",
        ticker="PDD",
        research_dir="research/2026-11-29-model-PDD",
        backend=_make_backend_autospec(ws),
        sec_facts=sec_payload,
        provenance_records={},
    )
    assert res["counts"]["MATCH"] == 0 and res["counts"]["POSSIBLE_MISMATCH"] == 0
    assert res["counts"]["MISSING_EVIDENCE"] == 2

    # Dated vs undated conflicting facts -> MISSING_EVIDENCE (no filed-date priority!)
    undated_conflict_facts = [
        {"metric_key": "net_income", "period": "3Q26", "value": 100.0, "unit_scale": 1e6, "currency": "CNY", "accounting_basis": "gaap", "filed": "2026-11-01", "citation": "a"},
        {"metric_key": "net_income", "period": "3Q26", "value": 120.0, "unit_scale": 1e6, "currency": "CNY", "accounting_basis": "gaap", "citation": "b"},
    ]
    sel, err = mat._select_unambiguous_fact(undated_conflict_facts, model_scale=1e6, per_share=False)
    assert sel is None and err is not None

    # Everflow research_host Batch 4 connector contract check (:8951/mcp/cnhk filings + dalton_sec)
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.setenv("DALTON_PROFILE", "everflow")
    monkeypatch.setenv("DALTON_CAP_RESEARCHDATA_BRIDGE", "true")
    monkeypatch.setenv("DALTON_CAP_CN_HK", "true")
    monkeypatch.setenv("DALTON_BATCH3_CONNECTORS_ENABLED", "true")
    monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "true")
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "forward_migrated")
    captured_reqs: list[tuple[str, dict[str, Any]]] = []
    sec_calls: list[str] = []

    class _FakeResp:
        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

        def read(self) -> bytes:
            return json.dumps({"result": {"structuredContent": {"rows": []}}}).encode("utf-8")

    import urllib.request
    from src.dalton import settings as dalton_settings

    def _fake_urlopen(req: Any, timeout: float = 10.0) -> _FakeResp:
        _ = timeout
        captured_reqs.append((req.full_url, json.loads(req.data.decode("utf-8"))))
        return _FakeResp()

    async def _fake_sec_fetch(
        ticker: str,
        *,
        fiscal_year_end_month: int | None = None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        _ = fiscal_year_end_month
        sec_calls.append(ticker)
        return [], None

    monkeypatch.setattr(
        dalton_settings,
        "get_dalton_research_host_base_url",
        create_autospec(dalton_settings.get_dalton_research_host_base_url, return_value="http://127.0.0.1:8951"),
    )
    monkeypatch.setattr(
        dalton_settings,
        "get_dalton_research_host_token",
        create_autospec(dalton_settings.get_dalton_research_host_token, return_value="tok"),
    )
    monkeypatch.setattr(
        mat,
        "_fetch_default_sec_facts",
        create_autospec(mat._fetch_default_sec_facts, side_effect=_fake_sec_fetch),
    )
    monkeypatch.setattr(urllib.request, "urlopen", create_autospec(urllib.request.urlopen, side_effect=_fake_urlopen))

    await mat._fetch_default_research_host_facts("00700.HK")
    await mat._fetch_default_research_host_facts("PDD")
    assert len(captured_reqs) == 1
    assert captured_reqs[0][0] == "http://127.0.0.1:8951/mcp/cnhk"
    assert captured_reqs[0][1]["params"]["name"] == "filings"
    assert captured_reqs[0][1]["params"]["arguments"]["ticker"] == "00700.HK"
    assert "start" in captured_reqs[0][1]["params"]["arguments"] and "end" in captured_reqs[0][1]["params"]["arguments"]
    assert sec_calls == ["PDD"]

    # Pre-cutover b3b_steady matches baseline e47e1f770 field-for-field for BOTH CN/HK and non-CN/HK
    from src.dalton import data_map as dalton_data_map

    captured_reqs.clear()
    sec_calls.clear()
    monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "false")
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "full")
    monkeypatch.setattr(
        dalton_data_map,
        "resolve_researchdata_endpoint_and_token",
        create_autospec(
            dalton_data_map.resolve_researchdata_endpoint_and_token,
            return_value=("http://127.0.0.1:8960/mcp", "br-tok", set()),
        ),
    )
    await mat._fetch_default_research_host_facts("00700.HK")
    await mat._fetch_default_research_host_facts("PDD")
    assert sec_calls == []
    assert len(captured_reqs) == 2
    assert captured_reqs[0][0] == "http://127.0.0.1:8960/mcp"
    assert captured_reqs[0][1]["params"]["name"] == "finance"
    assert captured_reqs[0][1]["params"]["arguments"]["route"] == "cn-hk"
    assert captured_reqs[0][1]["params"]["arguments"]["operation"] == "filings"
    assert captured_reqs[1][0] == "http://127.0.0.1:8960/mcp"
    assert captured_reqs[1][1]["params"] == {
        "name": "finance",
        "arguments": {"route": "sec", "operation": "financials", "ticker": "PDD"},
    }


def test_p1_r3_report_revision_direct_historical_comparison_and_cumulative_columns(
    tmp_path: Path,
) -> None:
    """R3 Item 2 + Grok #2/#3 + Codex #5/#6:
    - v1 pass -> v2, v3 forecast-only passes WITHOUT reused_from_prior_round / historical_touched flags;
    - Intermediate v2 modifies a cumulative actual column (9M25) -> even when ledger flags are forged
      (reused_from_prior_round=True, historical_touched=False, failed_stages=[]), verify-done rejects!
    - Unrecognized column header is ignored with a note (never errors)."""
    ws = tmp_path / "ws_r3_rev"
    rdir = ws / "research" / "2026-11-29-fc"
    dump = rdir / "model_dump"
    dump.mkdir(parents=True, exist_ok=True)
    cm = dump / "coord_map.json"

    def _make_cum_model(path: Path, *, val_9m: float = 300.0, val_forecast: str = "=E2*1.1", memo_val: str = "m1") -> str:
        path.parent.mkdir(parents=True, exist_ok=True)
        wb = openpyxl.Workbook()
        ws_m = wb.active
        ws_m.title = "Model - PDD"
        ws_m["A1"] = "RMB MM (US-GAAP, FY ends Dec)"
        ws_m["E1"] = "9M25"  # Cumulative actual period header recognized by parse_period_header!
        ws_m["F1"] = "3Q25"
        ws_m["G1"] = "4Q25E"
        ws_m["H1"] = "Custom Memo"  # Unrecognized column header -> note only, no error
        ws_m["I1"] = "Notes"
        ws_m["A2"] = "Total Revenue"
        ws_m["E2"] = val_9m
        ws_m["F2"] = 100.0
        ws_m["G2"] = val_forecast
        ws_m["H2"] = memo_val
        ws_m["I2"] = "< 3Q25 6-K"
        cl = wb.create_sheet("README & Changelog")
        cl["A1"] = "Version"
        cl["A2"] = "v01"
        wb.save(path)
        return hashlib.sha256(path.read_bytes()).hexdigest()

    # Verify parse_extended_period_header recognizes cumulative actuals while P0 parse_period_header stays unchanged!
    assert model_fingerprint.parse_period_header("9M25") is None
    p_9m = model_fingerprint.parse_extended_period_header("9M25")
    assert p_9m is not None and p_9m["kind"] == "cumulative" and not p_9m["is_forecast"]
    assert model_fingerprint.parse_extended_period_header("H1 2025")["normalized"] == "6M2025"  # type: ignore[index]
    assert model_fingerprint.parse_extended_period_header("Custom Memo") is None

    v1 = ws / "model" / "PDD-model-v01.xlsx"
    s1 = _make_cum_model(v1, val_9m=300.0, val_forecast="=E2*1.10", memo_val="m1")
    _write_matching_consensus(ws, rdir, v1, s1)
    cm.write_text(json.dumps({"output_sha256": s1, "touched_cells": {"Model - PDD": ["E2", "F2"]}}), encoding="utf-8")
    model_check.write_check_and_ledger(
        workspace_dir=ws, ticker="PDD", research_dir=rdir, candidate_path=v1,
        coord_map_path=cm, run_id="run-r3-chain", workflow="company-model", mode="update",
        enabled_stages=["check", "consensus", "audit"],
    )
    (dump / "model-audit.json").write_text(
        json.dumps({"model_sha256": s1, "checked_count": 1, "counts": {"MATCH": 1, "POSSIBLE_MISMATCH": 0, "MISSING_EVIDENCE": 0}, "items": _make_audit_items(1, 0, 0)}),
        encoding="utf-8",
    )
    (dump / "model-audit.md").write_text(
        f"# Audit\n- **model_sha256**：`{s1}`\n- **核验汇总**：MATCH = `1` | POSSIBLE_MISMATCH = `0` | MISSING_EVIDENCE = `0`\n",
        encoding="utf-8",
    )
    model_check.update_p1_ledger(
        workspace_dir=ws, ticker="PDD", research_dir=rdir, candidate_path=v1,
        enabled_stages=["check", "consensus", "audit"], run_id="run-r3-chain",
    )

    # v2 & v3: change ONLY forecast G2 and unrecognized column H2 -> direct historical comparison passes!
    v2 = ws / "model" / "PDD-model-v02.xlsx"
    s2 = _make_cum_model(v2, val_9m=300.0, val_forecast="=E2*1.15", memo_val="m2")
    _write_matching_consensus(ws, rdir, v2, s2)
    cm.write_text(json.dumps({"output_sha256": s2, "touched_cells": {"Model - PDD": ["G2"]}}), encoding="utf-8")
    model_check.write_check_and_ledger(
        workspace_dir=ws, ticker="PDD", research_dir=rdir, candidate_path=v2, baseline_path=v1,
        coord_map_path=cm, run_id="run-r3-chain", workflow="company-model", mode="update",
        kind="report_revision", append_revision=True, enabled_stages=["check", "consensus", "audit"],
    )
    u2 = model_check.update_p1_ledger(
        workspace_dir=ws, ticker="PDD", research_dir=rdir, candidate_path=v2,
        enabled_stages=["check", "consensus", "audit"], audit_reused_sha=s1, run_id="run-r3-chain",
    )
    assert u2["failed_stages"] == []

    v3 = ws / "model" / "PDD-model-v03.xlsx"
    s3 = _make_cum_model(v3, val_9m=300.0, val_forecast="=E2*1.20", memo_val="m3")
    _write_matching_consensus(ws, rdir, v3, s3)
    cm.write_text(json.dumps({"output_sha256": s3, "touched_cells": {"Model - PDD": ["G2"]}}), encoding="utf-8")
    model_check.write_check_and_ledger(
        workspace_dir=ws, ticker="PDD", research_dir=rdir, candidate_path=v3, baseline_path=v2,
        coord_map_path=cm, run_id="run-r3-chain", workflow="company-model", mode="update",
        kind="report_revision", append_revision=True, enabled_stages=["check", "consensus", "audit"],
    )
    u3 = model_check.update_p1_ledger(
        workspace_dir=ws, ticker="PDD", research_dir=rdir, candidate_path=v3,
        enabled_stages=["check", "consensus", "audit"], audit_reused_sha=s1, run_id="run-r3-chain",
    )
    assert u3["failed_stages"] == []
    vd_ok = model_check.verify_done(
        workspace_dir=ws, ticker="PDD", research_dir=rdir,
        expected_run_id="run-r3-chain", expected_workflow="company-model",
    )
    assert vd_ok["ok"] is True, vd_ok["errors"]

    # Now attack: intermediate v2 ACTUALLY modifies cumulative historical cell E2 (9M25: 300 -> 350),
    # and ledger flags are forged to claim reused_from_prior_round=True & historical_touched=False!
    ws_atk = tmp_path / "ws_r3_atk"
    rdir_a = ws_atk / "research" / "2026-11-29-fc"
    dump_a = rdir_a / "model_dump"
    dump_a.mkdir(parents=True, exist_ok=True)
    cm_a = dump_a / "coord_map.json"
    a1 = ws_atk / "model" / "PDD-model-v01.xlsx"
    as1 = _make_cum_model(a1, val_9m=300.0, val_forecast="=E2*1.10")
    _write_matching_consensus(ws_atk, rdir_a, a1, as1)
    cm_a.write_text(json.dumps({"output_sha256": as1, "touched_cells": {"Model - PDD": ["E2"]}}), encoding="utf-8")
    model_check.write_check_and_ledger(
        workspace_dir=ws_atk, ticker="PDD", research_dir=rdir_a, candidate_path=a1,
        coord_map_path=cm_a, run_id="run-atk", workflow="company-model", mode="update",
        enabled_stages=["check", "consensus", "audit"],
    )
    (dump_a / "model-audit.json").write_text(
        json.dumps({"model_sha256": as1, "checked_count": 1, "counts": {"MATCH": 1, "POSSIBLE_MISMATCH": 0, "MISSING_EVIDENCE": 0}, "items": _make_audit_items(1, 0, 0)}),
        encoding="utf-8",
    )
    (dump_a / "model-audit.md").write_text(
        f"# Audit\n- **model_sha256**：`{as1}`\n- **核验汇总**：MATCH = `1` | POSSIBLE_MISMATCH = `0` | MISSING_EVIDENCE = `0`\n",
        encoding="utf-8",
    )
    model_check.update_p1_ledger(
        workspace_dir=ws_atk, ticker="PDD", research_dir=rdir_a, candidate_path=a1,
        enabled_stages=["check", "consensus", "audit"], run_id="run-atk",
    )
    a2 = ws_atk / "model" / "PDD-model-v02.xlsx"
    as2 = _make_cum_model(a2, val_9m=350.0, val_forecast="=E2*1.15")  # Modified 9M25!
    _write_matching_consensus(ws_atk, rdir_a, a2, as2)
    cm_a.write_text(json.dumps({"output_sha256": as2, "touched_cells": {"Model - PDD": ["G2"]}}), encoding="utf-8")
    model_check.write_check_and_ledger(
        workspace_dir=ws_atk, ticker="PDD", research_dir=rdir_a, candidate_path=a2, baseline_path=a1,
        coord_map_path=cm_a, run_id="run-atk", workflow="company-model", mode="update",
        kind="report_revision", append_revision=True, enabled_stages=["check", "consensus", "audit"],
    )
    a3 = ws_atk / "model" / "PDD-model-v03.xlsx"
    as3 = _make_cum_model(a3, val_9m=350.0, val_forecast="=E2*1.20")  # Only changed forecast relative to a2
    _write_matching_consensus(ws_atk, rdir_a, a3, as3)
    cm_a.write_text(json.dumps({"output_sha256": as3, "touched_cells": {"Model - PDD": ["G2"]}}), encoding="utf-8")
    model_check.write_check_and_ledger(
        workspace_dir=ws_atk, ticker="PDD", research_dir=rdir_a, candidate_path=a3, baseline_path=a2,
        coord_map_path=cm_a, run_id="run-atk", workflow="company-model", mode="update",
        kind="report_revision", append_revision=True, enabled_stages=["check", "consensus", "audit"],
    )
    # Forge intermediate round a2 and final round a3 ledger flags to claim reused_from_prior_round=True
    ldg_p = dump_a / "model-verification.json"
    ldg = json.loads(ldg_p.read_text(encoding="utf-8"))
    ldg["final_status"] = "pass"
    ldg["failed_stages"] = []
    for r_idx in (1, 2):
        ldg["rounds"][r_idx]["failed_stages"] = []
        ldg["rounds"][r_idx]["evidence"]["audit"] = {
            "path": "research/2026-11-29-fc/model_dump/model-audit.json",
            "md_path": "research/2026-11-29-fc/model_dump/model-audit.md",
            "evidence_model_sha256": as1,
            "reused_from_prior_round": True,
            "historical_touched": False,
            "counts": {"MATCH": 1, "POSSIBLE_MISMATCH": 0, "MISSING_EVIDENCE": 0},
        }
    ldg_p.write_text(json.dumps(ldg), encoding="utf-8")
    vd_atk = model_check.verify_done(
        workspace_dir=ws_atk, ticker="PDD", research_dir=rdir_a,
        expected_run_id="run-atk", expected_workflow="company-model",
    )
    assert vd_atk["ok"] is False
    assert any("modified historical cells" in e and "E2" in e for e in vd_atk["errors"])


@pytest.mark.asyncio
async def test_p1_r3_p1_to_p0_downgrade_invalidated_scope_expansion_and_items_recompute(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R2 #4 (P1->P0 switch), #5 (invalidated re-audit scope expansion), #10 (items count recompute)."""
    from src.dalton.tools.model_audit_tools import run_check_model_numbers
    from src.dalton.workflows.modeling_probe import probe_model_candidate

    # 1. Codex #4: Existing P1 ledger -> report_revision with P1 disabled (pure P0 check,consensus)
    ws = tmp_path / "ws_r3_p0"
    rdir = ws / "research" / "2026-11-29-fc"
    dump = rdir / "model_dump"
    dump.mkdir(parents=True, exist_ok=True)
    cm = dump / "coord_map.json"
    v1 = ws / "model" / "PDD-model-v01.xlsx"
    s1 = _create_sample_model(v1)
    _write_matching_consensus(ws, rdir, v1, s1)
    cm.write_text(json.dumps({"output_sha256": s1, "touched_cells": {"Model - PDD": ["F2"]}}), encoding="utf-8")
    model_check.write_check_and_ledger(
        workspace_dir=ws, ticker="PDD", research_dir=rdir, candidate_path=v1,
        coord_map_path=cm, run_id="run-switch", workflow="company-model", mode="update",
        enabled_stages=["check", "consensus", "audit", "review"],
    )
    v2 = ws / "model" / "PDD-model-v02.xlsx"
    s2 = _create_sample_model(v2, fy26e_rev_formula="=E2*1.2")
    _write_matching_consensus(ws, rdir, v2, s2)
    cm.write_text(json.dumps({"output_sha256": s2, "touched_cells": {"Model - PDD": ["G2"]}}), encoding="utf-8")
    # Pure P0 revision explicitly passes enabled_stages=["check", "consensus"] -> must NOT inherit audit/review!
    model_check.write_check_and_ledger(
        workspace_dir=ws, ticker="PDD", research_dir=rdir, candidate_path=v2, baseline_path=v1,
        coord_map_path=cm, run_id="run-switch", workflow="company-model", mode="update",
        kind="report_revision", append_revision=True, enabled_stages=["check", "consensus"],
    )
    ldg = json.loads((dump / "model-verification.json").read_text(encoding="utf-8"))
    assert ldg["enabled_stages"] == ["check", "consensus"]
    vd_p0 = model_check.verify_done(
        workspace_dir=ws, ticker="PDD", research_dir=rdir,
        expected_run_id="run-switch", expected_workflow="company-model",
    )
    assert vd_p0["ok"] is True, vd_p0["errors"]

    # 2. Codex #5: Forecast-only coord_map during re-audit expands scope instead of writing 0-cell PASS
    monkeypatch.setenv("DALTON_PROFILE", "core")
    cm.write_text(json.dumps({"output_sha256": s2, "touched_cells": {"Model - PDD": ["G2"]}}), encoding="utf-8")
    res_exp = await run_check_model_numbers(
        model_path="model/PDD-model-v02.xlsx",
        ticker="PDD",
        research_dir="research/2026-11-29-fc",
        backend=_make_backend_autospec(ws),
        mode="update",
        sec_facts=[],
        provenance_records={},
    )
    assert res_exp["ok"] is True
    exp_doc = json.loads((dump / "model-audit.json").read_text(encoding="utf-8"))
    assert exp_doc["scope_expanded"] is True
    assert exp_doc["checked_count"] > 0

    # 3. Codex #10: Summary claims POSSIBLE_MISMATCH=0 in both JSON and MD, while `items` contains a POSSIBLE_MISMATCH entry -> REJECTED!
    (dump / "model-audit.json").write_text(
        json.dumps(
            {
                "model_sha256": s2,
                "checked_count": 2,
                "counts": {"MATCH": 2, "POSSIBLE_MISMATCH": 0, "MISSING_EVIDENCE": 0},
                "items": [
                    {"sheet": "Model - PDD", "cell": "F2", "period": "3Q26", "label": "Total Revenue", "verdict": "MATCH", "reason": "ok"},
                    {"sheet": "Model - PDD", "cell": "F3", "period": "3Q26", "label": "Operating Income", "verdict": "POSSIBLE_MISMATCH", "reason": "wrong"},
                ],
            }
        ),
        encoding="utf-8",
    )
    (dump / "model-audit.md").write_text(
        f"# Audit\n- **model_sha256**：`{s2}`\n- **核验汇总**：MATCH = `2` | POSSIBLE_MISMATCH = `0` | MISSING_EVIDENCE = `0`\n",
        encoding="utf-8",
    )
    probe_aud = await probe_model_candidate(
        _make_backend_autospec(ws),
        {"action": "read_audit_report", "research_dir": "research/2026-11-29-fc", "expected_model_sha256": s2, "workspace_dir": "."},
    )
    assert probe_aud["ok"] is False
    assert any("recomputed_from_items" in e or "mismatch" in e for e in probe_aud["errors"])
    disk_val = model_check._validate_audit_report_on_disk(dump, expected_sha=s2)
    assert disk_val["ok"] is False
    assert any("recomputed_from_items" in e for e in disk_val["errors"])


@pytest.mark.asyncio
async def test_p1_r3_resume_preserves_actual_models_and_schema_retry_keeps_pool_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R2 #7 (resume restores actual writer/reviewer model & preserves unknown on legacy journal)
    and Grok R2 #6 (schema retry stays on selected $0 pool model with allow_quota_fallback=False)."""
    from langchain_core.language_models.chat_models import BaseChatModel
    from harness.agent.middleware.background_subagent.dispatch import SubagentDispatcher
    from harness.agent.middleware.background_subagent.middleware import (
        BackgroundSubagentMiddleware,
    )
    from harness.agent.middleware.background_subagent.registry import (
        BackgroundTask,
        BackgroundTaskRegistry,
    )
    from harness.agent.middleware.background_subagent.workflow.driver import (
        WorkflowDriver,
        WorkflowRunSpec,
        _ChildRun,
    )
    from harness.agent.middleware.background_subagent.workflow.engine import WorkflowMeta
    from harness.config.agent import TaskModel
    from src.config.models import WorkflowOrchestrationConfig
    from src.dalton.workflows.journal import WorkflowJournal

    ws = tmp_path / "ws_r3_resume"
    ws.mkdir(parents=True, exist_ok=True)
    cand = ws / "model" / "PDD-model-v01.xlsx"
    sha_v1 = _create_sample_model(cand)
    backend = _make_backend_autospec(ws)

    def _make_run_task(tid: str) -> Any:
        t = create_autospec(BackgroundTask, instance=True)
        t.task_id = tid
        t.spawned_run_id = tid
        t.task_run_id = tid
        return t

    # Part A: Replay of modeling writer restores actual_model (e.g. gpt-5.4 after quota fallback);
    # old journal lacking actual_model sets unknown state instead of claiming cross_family!
    run1_dir = ".agents/threads/t1/workflows/run-1"
    j1 = WorkflowJournal(backend, base_rel=run1_dir, run_id="run-1", workflow="company-model")
    await j1.append(
        {
            "seq": 1,
            "label": "模型构建与落盘",
            "subagent_type": "general-purpose",
            "phase": "建模",
            "prompt_sha256": j1.prompt_hash("build model"),
            "status": "ok",
            "result": {"files": ["model/PDD-model-v01.xlsx"], "candidate_path": "model/PDD-model-v01.xlsx", "model_sha256": sha_v1},
            "result_kind": "parsed",
            "artifacts": [{"path": "model/PDD-model-v01.xlsx", "sha256": sha_v1}],
            "actual_model": "gpt-5.4",
            "is_modeling_writer": True,
            "candidate_sha256": sha_v1,
            "replayable": True,
            "recorded_at": 1.0,
        }
    )

    mw = create_autospec(BackgroundSubagentMiddleware, instance=True)
    mw.model_name_for.side_effect = lambda st: "claude-opus-4-6" if st == "general-purpose" else "gpt-5.4"
    dispatcher = create_autospec(SubagentDispatcher, instance=True)
    dispatcher.middleware = mw
    dispatcher.subagent_types = ("general-purpose", "dalton-model-reviewer")
    dispatcher.subagent_tools = {"general-purpose": frozenset({"check_model_numbers"})}

    spec = WorkflowRunSpec(
        run_task=_make_run_task("run-2"),
        registry=create_autospec(BackgroundTaskRegistry, instance=True),
        dispatcher=dispatcher,
        backend=backend,
        thread_id="t1",
        short_thread_id="t1",
        script="return null;",
        meta=WorkflowMeta(name="company-model", description="test"),
        source="builtin",
        caps=WorkflowOrchestrationConfig(),
        base_configurable={"user_id": "u1"},
        journal_source=run1_dir,
    )
    drv = WorkflowDriver(spec)
    drv._sem = asyncio.Semaphore(2)
    drv._started_at = 0.0
    replayed = await drv.agent("build model", {"agentType": "general-purpose", "label": "模型构建与落盘"})
    assert isinstance(replayed, dict) and replayed["candidate_path"] == "model/PDD-model-v01.xlsx"
    # Writer model restored from journal as gpt-5.4 (NOT configured claude-opus-4-6!)
    assert drv._last_modeling_writer_model == "gpt-5.4"
    assert drv._modeling_writer_model_unknown is False

    # Legacy journal lacking actual_model -> preserves unknown state (never fakes cross_family!)
    run_old_dir = ".agents/threads/t1/workflows/run-old"
    j_old = WorkflowJournal(backend, base_rel=run_old_dir, run_id="run-old", workflow="company-model")
    await j_old.append(
        {
            "seq": 1,
            "label": "模型构建与落盘",
            "subagent_type": "general-purpose",
            "phase": "建模",
            "prompt_sha256": j_old.prompt_hash("build model"),
            "status": "ok",
            "result": {"files": ["model/PDD-model-v01.xlsx"], "candidate_path": "model/PDD-model-v01.xlsx", "model_sha256": sha_v1},
            "result_kind": "parsed",
            "artifacts": [{"path": "model/PDD-model-v01.xlsx", "sha256": sha_v1}],
            "replayable": True,
            "recorded_at": 1.0,
        }
    )
    spec_old = WorkflowRunSpec(
        run_task=_make_run_task("run-3"),
        registry=create_autospec(BackgroundTaskRegistry, instance=True),
        dispatcher=dispatcher,
        backend=backend,
        thread_id="t1",
        short_thread_id="t1",
        script="return null;",
        meta=WorkflowMeta(name="company-model", description="test"),
        source="builtin",
        caps=WorkflowOrchestrationConfig(),
        base_configurable={"user_id": "u1"},
        journal_source=run_old_dir,
    )
    drv_old = WorkflowDriver(spec_old)
    drv_old._sem = asyncio.Semaphore(2)
    drv_old._started_at = 0.0
    await drv_old.agent("build model", {"agentType": "general-purpose", "label": "模型构建与落盘"})
    assert drv_old._last_modeling_writer_model is None
    assert drv_old._modeling_writer_model_unknown is True
    meta_old = drv_old._resolve_model_reviewer_meta()
    assert meta_old is not None and meta_old["review_mode"] == "same_family_fallback"

    # Part B (Grok R2 #6): Schema retry after quota switch keeps the switched $0 pool model!
    pool_client = create_autospec(BaseChatModel, instance=True)
    pool_tm = TaskModel(name="gemini-4-flash", display_name="Gemini", client=pool_client, guidance=None, model=None)
    calls: list[dict[str, Any]] = []

    async def _fake_dispatch_child(**kwargs: Any) -> Any:
        calls.append({"model_override": kwargs.get("model_override"), "allow_quota_fallback": kwargs.get("allow_quota_fallback")})
        if len(calls) == 1:
            t1 = create_autospec(BackgroundTask, instance=True)
            t1.runs_on = pool_tm
            t1.quota_fallback_used = True
            run = _ChildRun(seq=1, label="t", subagent_type="general-purpose", phase="p", started_at=0.0)
            run.task = t1
            run.quota_fallback_used = True
            run.actual_model = pool_tm.name
            run.status = "invalid_schema"
            run.error = "bad json"
            run.schema_valid = False
            return run
        t2 = create_autospec(BackgroundTask, instance=True)
        t2.runs_on = kwargs.get("model_override")
        t2.quota_fallback_used = False
        run2 = _ChildRun(seq=2, label="t", subagent_type="general-purpose", phase="p", started_at=0.0)
        run2.task = t2
        run2.actual_model = getattr(kwargs.get("model_override"), "name", None)
        run2.status = "ok"
        run2.schema_valid = True
        run2.parsed = {"ok": True}
        return run2

    drv_schema = WorkflowDriver(
        WorkflowRunSpec(
            run_task=_make_run_task("run-4"),
            registry=create_autospec(BackgroundTaskRegistry, instance=True),
            dispatcher=dispatcher,
            backend=backend,
            thread_id="t1",
            short_thread_id="t1",
            script="return null;",
            meta=WorkflowMeta(name="company-model", description="test"),
            caps=WorkflowOrchestrationConfig(),
            base_configurable={"user_id": "u1"},
        )
    )
    drv_schema._sem = asyncio.Semaphore(2)
    drv_schema._started_at = 0.0
    monkeypatch.setattr(drv_schema, "_dispatch_child", _fake_dispatch_child)
    out_s = await drv_schema.agent(
        "do step",
        {"agentType": "general-purpose", "label": "step", "schema": {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}},
    )
    assert out_s == {"ok": True}
    assert len(calls) == 2
    assert calls[1]["model_override"] is pool_tm
    assert calls[1]["allow_quota_fallback"] is False


@pytest.mark.asyncio
async def test_p1_r3_zero_dollar_pool_rejects_custom_shadow_and_out_of_pool_variant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R2 #8: $0 pool admission binds to the final resolved model/route, rejecting:
    (1) a user custom paid model shadowing the same whitelisted model name;
    (2) an Antigravity effort-mapped variant outside the $0 whitelist."""
    from langchain_core.language_models.chat_models import BaseChatModel
    from src.dalton.llm import model_resilience_dalton
    from harness.agent.middleware.background_subagent.middleware import (
        BackgroundSubagentMiddleware,
    )
    from harness.config.agent import TaskModel
    from src.dalton.llm import subagent_quota_fallback as sqf
    from src.dalton.llm import unattended_fallback as uf
    from src.server.services.llm.task_model import TaskModelGate

    allowed = ["model-custom-shadow", "model-effort-escape", "model-clean-oauth"]

    monkeypatch.setattr(
        uf,
        "resolve_unattended_fallback_chain",
        lambda **_kw: list(allowed),
    )
    monkeypatch.setattr(
        uf,
        "is_verified_system_subscription_model",
        lambda name: name in allowed,
    )
    monkeypatch.setattr(
        model_resilience_dalton,
        "check_oauth_quota_cooldown",
        create_autospec(model_resilience_dalton.check_oauth_quota_cooldown, return_value=None),
    )

    async def _always_admit(**kw: Any) -> uf.FallbackAdmissionResult:
        return uf.FallbackAdmissionResult(admitted=True, model_name=kw["candidate_model"], billing="oauth")

    gate = create_autospec(TaskModelGate, instance=True)
    # User configured a paid custom model shadowing "model-custom-shadow"!
    gate._model_pref = {
        "custom_models": [{"name": "model-custom-shadow", "provider": "openai", "model_id": "paid-x"}]
    }

    def _make_client(meta: dict[str, Any]) -> Any:
        c = create_autospec(BaseChatModel, instance=True)
        c.metadata = meta
        return c

    async def _resolve(ask: Any, _st: str) -> TaskModel:
        if ask.model == "model-effort-escape":
            # Reasoning effort maps candidate to a variant OUTSIDE the $0 whitelist!
            return TaskModel(
                name="model-paid-variant-high",
                display_name="High",
                client=_make_client({"billing_type": "oauth", "manifest_model": "model-paid-variant-high", "is_custom_model": False}),
                guidance=None,
                model=None,
            )
        if ask.model == "model-clean-oauth":
            return TaskModel(
                name="model-clean-oauth",
                display_name="Clean",
                client=_make_client({"billing_type": "oauth", "manifest_model": "model-clean-oauth", "is_custom_model": False}),
                guidance=None,
                model=None,
            )
        return TaskModel(
            name=ask.model,
            display_name=ask.model,
            client=_make_client({"billing_type": "byok", "is_custom_model": True, "manifest_model": ask.model}),
            guidance=None,
            model=None,
            is_custom_model=True,
        )

    gate.resolve.side_effect = _resolve
    mw = create_autospec(BackgroundSubagentMiddleware, instance=True)
    mw.task_models = gate
    mw.fallback_models = []
    mw.fallback_clients = []

    picked, err = await sqf.resolve_subscription_pool_fallback(
        mw,
        "general-purpose",
        failed_model_name="primary-cooled",
        user_id="u1",
        allowed_pool=allowed,
        acquire_fn=_always_admit,
    )
    assert err == ""
    assert picked is not None
    # Skipped both custom-shadowed model and out-of-whitelist mapped variant!
    assert picked.name == "model-clean-oauth"


@pytest.mark.asyncio
async def test_p1_r3_attachment_strict_candidate_sha_and_eps_and_cleanup_guards(
    tmp_path: Path,
) -> None:
    """Codex R2 #11 (attachment strict candidate SHA + driver single-read verification),
    Codex R2 #12 + Grok word-boundary (EPS 2D never guesses ordinary/diluted),
    Codex R2 #13 (cleanup strictly requires regular candidate + run_id + output_path + 64-hex SHA)."""
    from harness.agent.middleware.background_subagent.workflow.driver import _inject_attached_files
    from src.config.models import WorkflowOrchestrationConfig
    from src.dalton.workflows.modeling_probe import probe_model_candidate

    # --- 1. Codex #11: old model-check.md whose baseline_sha256 equals current candidate SHA ---
    ws = tmp_path / "ws_r3_att"
    dump = ws / "research" / "2026-11-29-model-PDD" / "model_dump"
    dump.mkdir(parents=True, exist_ok=True)
    sha_cur = "a" * 64
    sha_old = "b" * 64
    chk_rel = "research/2026-11-29-model-PDD/model_dump/model-check.md"
    # Stale report has candidate_sha256=sha_old, while baseline_sha256=sha_cur!
    (dump / "model-check.md").write_text(
        f'<!-- model-check-meta: {{"candidate_sha256": "{sha_old}", "baseline_sha256": "{sha_cur}"}} -->\n'
        f"# Check\n- **基线文件**：`v01.xlsx`（`sha256: {sha_cur}`）\n- **候选文件**：`v02.xlsx`（`sha256: {sha_old}`）\n",
        encoding="utf-8",
    )
    backend = _make_backend_autospec(ws)
    att_res = await probe_model_candidate(
        backend,
        {"action": "verify_review_attachments", "paths": [chk_rel], "expected_model_sha256": sha_cur, "workspace_dir": "."},
    )
    assert att_res["valid_paths"] == []
    assert att_res["stale_or_missing"] == [{"path": chk_rel, "reason": "stale_model_sha256"}]

    # Driver single-read verifier also rejects stale content and injects missing-evidence placeholder
    injected, meta = await _inject_attached_files(
        backend,
        [chk_rel],
        raw_prompt="review",
        schema=None,
        caps=WorkflowOrchestrationConfig(max_prompt_chars=50_000),
        expected_candidate_sha=sha_cur,
        require_candidate_sha=True,
    )
    assert 'status="stale_model_sha256"' in injected
    assert sha_old not in injected
    assert meta[0]["exists"] is False and meta[0]["status"] == "stale_model_sha256"

    # --- 2. Codex #12 + Grok: EPS 2D matching reads sheet header & never guesses diluted/ordinary ---
    ws_eps = tmp_path / "ws_r3_eps"
    rdir_eps = ws_eps / "research" / "2026-11-29-model-PDD"
    rdir_eps.mkdir(parents=True, exist_ok=True)
    m_eps = ws_eps / "model" / "PDD-model-v01.xlsx"
    m_eps.parent.mkdir(parents=True, exist_ok=True)
    wb_e = openpyxl.Workbook()
    ws_e = wb_e.active
    ws_e.title = "Model - PDD"
    ws_e["A1"] = "RMB MM (except per ADS data)"  # Per-ADS declared in sheet header!
    ws_e["E1"] = "4Q26E"
    ws_e["A2"] = "Total Revenue"
    ws_e["E2"] = 100.0
    ws_e["A3"] = "Diluted EPS"  # Row omits "ADS" -> must inherit "ads" from header, NEVER guess "ordinary"!
    ws_e["E3"] = 12.0
    ws_e["A4"] = "App Downloads"  # Ends in "ads" -> word-boundary regex must NOT classify as ADS!
    ws_e["E4"] = 500.0
    wb_e.save(m_eps)

    assert model_consensus._detect_explicit_share_basis_text("App Downloads") is None

    diff_eps = model_consensus.compute_consensus_diff(
        model_path=m_eps,
        ticker="PDD",
        research_dir=rdir_eps,
        consensus_data={
            "basis": {"currency": "RMB", "accounting_basis": "GAAP", "fiscal_year_end_month": 12},
            "items": [
                # (a) Ordinary Diluted EPS vs per-ADS workbook -> missing_evidence (NOT ordinary match!)
                {"period": "4Q26E", "metric": "Diluted EPS (per share)", "share_basis": "ordinary", "consensus": 3.0},
                # (b) Per-ADS Diluted EPS -> matches workbook row E3=12.0!
                {"period": "4Q26E", "metric": "Diluted EPS", "share_basis": "ads", "consensus": 12.0},
                # (c) Bare "EPS" (unspecified basic/diluted) -> missing_evidence (NEVER guesses diluted!)
                {"period": "4Q26E", "metric": "EPS", "share_basis": "ads", "consensus": 12.0},
            ],
        },
    )
    it_ord, it_ads, it_unspec = diff_eps["items"]
    assert it_ord["status"] == "missing_evidence" and it_ord["house"] is None
    assert it_ads["status"] == "ok" and it_ads["house"] == pytest.approx(12.0)
    assert it_unspec["status"] == "missing_evidence" and it_unspec["house"] is None

    # --- 3. Codex #13: cleanup_receipt_temp_files rejects missing fields & missing candidate ---
    ws_cl = tmp_path / "ws_r3_clean"
    mdir = ws_cl / "model"
    mdir.mkdir(parents=True, exist_ok=True)
    cand_cl = mdir / "PDD-model-v01.xlsx"
    tmp_f = mdir / ".PDD-model-v01-pre-openpyxl-123.xlsx"
    tmp_f.write_bytes(b"temp")
    rcpt_p = model_edit.publish_receipt_path(cand_cl)

    # (a) Candidate file missing on disk -> skipped, temp untouched
    rcpt_p.write_text(json.dumps({"run_id": "r1", "candidate_path": "model/PDD-model-v01.xlsx", "candidate_sha256": "a" * 64, "temp_files": [f"model/{tmp_f.name}"]}), encoding="utf-8")
    r_miss_cand = model_edit.cleanup_receipt_temp_files(cand_cl, workspace_dir=ws_cl, expected_run_id="r1")
    assert r_miss_cand["status"] == "skipped" and tmp_f.exists()

    # Create real candidate now
    cand_cl.write_bytes(b"real-xlsx-bytes")
    cand_sha = hashlib.sha256(b"real-xlsx-bytes").hexdigest()

    # (b) Receipt missing run_id when expected_run_id given -> skipped
    rcpt_p.write_text(json.dumps({"candidate_path": "model/PDD-model-v01.xlsx", "candidate_sha256": cand_sha, "temp_files": [f"model/{tmp_f.name}"]}), encoding="utf-8")
    assert model_edit.cleanup_receipt_temp_files(cand_cl, workspace_dir=ws_cl, expected_run_id="r1")["status"] == "skipped"
    assert tmp_f.exists()

    # (c) Receipt missing candidate_path -> skipped
    rcpt_p.write_text(json.dumps({"run_id": "r1", "candidate_sha256": cand_sha, "temp_files": [f"model/{tmp_f.name}"]}), encoding="utf-8")
    assert model_edit.cleanup_receipt_temp_files(cand_cl, workspace_dir=ws_cl, expected_run_id="r1")["status"] == "skipped"
    assert tmp_f.exists()

    # (d) Receipt missing candidate_sha256 -> skipped
    rcpt_p.write_text(json.dumps({"run_id": "r1", "candidate_path": "model/PDD-model-v01.xlsx", "temp_files": [f"model/{tmp_f.name}"]}), encoding="utf-8")
    assert model_edit.cleanup_receipt_temp_files(cand_cl, workspace_dir=ws_cl, expected_run_id="r1")["status"] == "skipped"
    assert tmp_f.exists()

    # (e) Complete valid receipt -> deletes temp file cleanly!
    rcpt_p.write_text(json.dumps({"run_id": "r1", "candidate_path": "model/PDD-model-v01.xlsx", "candidate_sha256": cand_sha, "temp_files": [f"model/{tmp_f.name}"]}), encoding="utf-8")
    r_ok = model_edit.cleanup_receipt_temp_files(cand_cl, workspace_dir=ws_cl, expected_run_id="r1")
    assert r_ok["status"] == "ok" and not tmp_f.exists()


# ===========================================================================
# Round 4 (R4) regression tests:
# 1. Hint-only POSSIBLE_MISMATCH (no remodel loop; in reviewer attach & remaining-issues.md)
# 2. Strict citation matching, SEC MATCH-only, parens negative, multi-table, segment basis, target_cells
# 3. Formal check_model_numbers url_fetcher + Everflow research_host 3-tuple unpack & error propagation
# 4. Quota fallback real factory fields (billing_type / is_custom_model) & same client object
# 5. Reviewer SHA-bound timed-out writer, replay family recompute, single draft SHA, full review-pack verify
# 6. Adjacent uncached formula / exact float / full SHA, EPS bypasses, P0 fingerprint D9 parity, cleanup CLI
# ===========================================================================


@pytest.mark.asyncio
async def test_p1_r4_hint_only_possible_mismatch_no_remodel_in_remaining_and_reviewer_attachment(
    tmp_path: Path,
) -> None:
    """R4 Item 1: POSSIBLE_MISMATCH never triggers the fix loop (fix_rounds == 0),
    is injected read-only via model-audit.md into dalton-model-reviewer, and appears
    in remaining-issues.md with cell, cited source, model value, source value, and excerpt."""
    from harness.agent.middleware.background_subagent.workflow.engine import (
        WorkflowHost,
        WorkflowLimits,
        run_workflow_script,
    )
    from harness.agent.middleware.background_subagent.workflow.prebuilt import (
        read_assembled_workflow_file,
    )
    from src.dalton.workflows.modeling_probe import probe_model_candidate

    script = read_assembled_workflow_file(REPO_ROOT / "workflows" / "company-model" / "workflow.js")

    ws = tmp_path / "ws_r4_hint"
    r_rel = "research/2026-11-29-model-PDD"
    rdir = ws / r_rel
    dump = rdir / "model_dump"
    dump.mkdir(parents=True, exist_ok=True)
    cand = ws / "model" / "PDD-model-v01.xlsx"
    sha_v1 = _create_sample_model(cand, q3_rev=450.0, q3_ni=120.0)
    _write_matching_consensus(ws, rdir, cand, sha_v1)
    cm = dump / "coord_map.json"
    cm.write_text(
        json.dumps({"run_id": "run-r4-hint", "candidate_sha256": sha_v1, "touched_cells": {"Model - PDD": ["F2"]}}),
        encoding="utf-8",
    )

    backend = _make_backend_autospec(ws)
    host = create_autospec(WorkflowHost, instance=True)
    host.allow_modeling_host_calls = True
    latest_rev_att: list[dict[str, Any]] = []

    async def _probe_hint(spec: dict[str, Any]) -> Any:
        raw = dict(spec or {})
        if raw.get("action") == "update_p1" and latest_rev_att:
            raw["review_attached_files"] = list(latest_rev_att)
        return await probe_model_candidate(backend, raw)

    host.probe_model_candidate = _probe_hint
    host.phase.side_effect = lambda _t: None
    host.log.side_effect = lambda _m: None

    dispatched: list[tuple[str, dict[str, Any]]] = []
    reviewer_attach: list[str] = []

    async def _agent_fn(prompt: str, opts: dict[str, Any]) -> Any:
        _ = prompt
        lbl = str(opts.get("label") or "")
        dispatched.append((lbl, dict(opts)))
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
                "filing_paths": [],
            }
        if lbl == "读取运行ID":
            return {"run_id": "run-r4-hint"}
        if lbl == "模型构建与落盘":
            model_edit._write_publish_receipt(
                model_path=cand,
                workspace_root=ws,
                model_sha256=sha_v1,
                run_id="run-r4-hint",
                ticker="PDD",
                mode="build",
                in_place=False,
                edit_uid="h1",
                coord_map_path=cm,
                coord_map_sha256=hashlib.sha256(cm.read_bytes()).hexdigest(),
            )
            return {
                "files": ["model/PDD-model-v01.xlsx", f"{r_rel}/model_dump/coord_map.json"],
                "summary": "built",
                "candidate_path": "model/PDD-model-v01.xlsx",
                "model_sha256": sha_v1,
                "recalc_status": "ok",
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
                "model_sha256": sha_v1,
                "recalc_status": "ok",
                "consensus_status": "ok",
                "consensus_diff_generated": True,
            }
        if lbl == "模型本轮范围检查":
            _write_clean_pass_ledger(
                ws, rdir, cand, sha_v1, "run-r4-hint",
                ["check", "consensus", "audit", "review"],
                fix_round=0, actionable_count=0,
            )
            return {
                "files": [
                    f"{r_rel}/model_dump/model-check.md",
                    f"{r_rel}/model_dump/model-review-pack.md",
                    f"{r_rel}/model_dump/model-verification.json",
                ],
                "summary": "0 check actionable",
                "readable": True,
                "final_status": "pass",
                "model_sha256": sha_v1,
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
            items = [
                {
                    "sheet": "Model - PDD",
                    "cell": "F2",
                    "period": "3Q26",
                    "label": "Total Revenue",
                    "model_value": 450.0,
                    "expected_value": 320.0,
                    "citation_note": "< work/uploads/q3_pr.html",
                    "source": "work/uploads/q3_pr.html",
                    "quote": "Total Revenue | 3Q26 | RMB 320 million",
                    "verdict": "POSSIBLE_MISMATCH",
                    "reason": "待核对：模型值 450.00，原文折算值 320.00",
                }
            ]
            (dump / "model-audit.json").write_text(
                json.dumps(
                    {
                        "schema_version": 3,
                        "hint_only": True,
                        "ticker": "PDD",
                        "model_path": "model/PDD-model-v01.xlsx",
                        "model_sha256": sha_v1,
                        "checked_count": 1,
                        "counts": {"MATCH": 0, "POSSIBLE_MISMATCH": 1, "MISSING_EVIDENCE": 0},
                        "items": items,
                    }
                ),
                encoding="utf-8",
            )
            (dump / "model-audit.md").write_text(
                f"# Audit\n- **model_sha256**：`{sha_v1}`\n"
                "- **核验汇总**：MATCH = `0` | POSSIBLE_MISMATCH = `1` | MISSING_EVIDENCE = `0`\n"
                "| `Model - PDD!F2` | 3Q26 | Total Revenue | 450.00 | 320.00 | POSSIBLE_MISMATCH | < work/uploads/q3_pr.html | Total Revenue \\| 3Q26 \\| RMB 320 million |\n",
                encoding="utf-8",
            )
            return {
                "files": [f"{r_rel}/model_dump/model-audit.json", f"{r_rel}/model_dump/model-audit.md"],
                "summary": "1 POSSIBLE_MISMATCH",
                "audit_json_path": f"{r_rel}/model_dump/model-audit.json",
                "audit_md_path": f"{r_rel}/model_dump/model-audit.md",
                "model_sha256": sha_v1,
                "match_count": 0,
                "possible_mismatch_count": 1,
                "missing_evidence_count": 0,
                "possible_mismatch_items": [
                    "`Model - PDD!F2`（3Q26 Total Revenue）| 所标出处：< work/uploads/q3_pr.html | 模型值：450.00 | 原文折算值：320.00 | 原文摘录：Total Revenue | 3Q26 | RMB 320 million"
                ],
                "missing_evidence_items": [],
            }
        if lbl == "模型独立审查":
            reviewer_attach.extend(opts.get("attachFiles") or [])
            latest_rev_att.clear()
            for ap in opts.get("attachFiles") or []:
                ap_p = ws / ap
                if ap_p.is_file():
                    ap_sha = hashlib.sha256(ap_p.read_bytes()).hexdigest()
                    latest_rev_att.append(
                        {
                            "path": ap,
                            "sha256": ap_sha,
                            "injected_sha256": ap_sha,
                            "exists": True,
                            "status": "ok",
                            "truncated": False,
                        }
                    )
            return {
                "verdict": "pass",
                "summary": "结构与假设无问题，历史数字待人工核对",
                "must_fix": [],
                "notes": ["已审阅 model-audit.md 中的 POSSIBLE_MISMATCH 提示"],
            }
        raise AssertionError(f"unexpected dispatch label (must NOT trigger fix loop!): {lbl}")

    host.agent.side_effect = _agent_fn
    outcome = await run_workflow_script(
        script,
        {
            "ticker": "PDD",
            "company": "PDD Holdings",
            "workspace_dir": ".",
            "as_of": "2026-11-29",
            "progress_path": f"{r_rel}/.progress.json",
            "__run_id": "run-r4-hint",
            "__modeling_enabled_stages": ["check", "consensus", "audit", "review"],
        },
        host,
        WorkflowLimits(memory_limit_mb=64, cpu_budget_s=10.0),
    )
    assert outcome.status == "completed", outcome.error
    assert outcome.result["ok"] is True
    assert outcome.result["fix_rounds"] == 0
    assert not any(lbl.startswith("模型修改") for lbl, _ in dispatched)
    assert f"{r_rel}/model_dump/model-audit.md" in reviewer_attach
    assert outcome.result["status"] == "delivered_with_open_issues"
    rem_p = dump / "remaining-issues.md"
    assert rem_p.is_file()
    rem_txt = rem_p.read_text(encoding="utf-8")
    assert "POSSIBLE_MISMATCH" in rem_txt
    assert "Model - PDD!F2" in rem_txt
    assert "work/uploads/q3_pr.html" in rem_txt
    assert "450.00" in rem_txt and "320.00" in rem_txt
    assert "Total Revenue | 3Q26 | RMB 320 million" in rem_txt

    vd = model_check.verify_done(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir,
        expected_run_id="run-r4-hint",
        expected_workflow="company-model",
    )
    assert vd["ok"] is True, vd["errors"]


@pytest.mark.asyncio
async def test_p1_r4_strict_citation_sec_match_only_parens_negative_multi_table_and_segment_basis(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4 Item 1 + Codex High lines 7–11:
    - SEC structured data can confirm MATCH when cited, NEVER emits POSSIBLE_MISMATCH;
    - Strict citation matching: no basename collision, no URL substring, no category fuzzy match,
      no unbound research_host fact, no assist fact without verbatim quote in opened doc;
    - Accounting parentheses `(120)` read as `-120.0`;
    - Multi-table & empty interior columns never leak Table 1 period/column to Table 2;
    - `重述前` -> old_original, unknown segment basis on either side -> MISSING_EVIDENCE,
      segment revenue row never generalized to consolidated total_revenue, dual same-period columns
      disambiguated strictly by segment basis;
    - target_cells covers older changed historical cells even outside coord_map."""
    from src.dalton.tools import model_audit_tools as mat

    monkeypatch.setenv("DALTON_PROFILE", "core")
    # 1. `重述前` strictly parses as old_original (no collision with `重述`)
    assert mat._detect_segment_basis("3Q25 (重述前)") == "old_original"
    assert mat._detect_segment_basis("3Q25 (重述后)") == "new_restated"
    assert mat._detect_segment_basis("3Q25 (重述)") == "new_restated"
    # Segment metric key never generalizes to consolidated total_revenue
    assert mat._normalize_metric_key("Cloud Intelligence Revenue", is_segment=True) != "total_revenue"
    assert mat._normalize_metric_key("Cloud Intelligence Revenue", is_segment=False) != "total_revenue"
    # Parentheses negative parser
    assert mat._extract_signed_numbers("(120.5)") == [-120.5]
    assert mat._extract_signed_numbers("（1,250）") == [-1250.0]

    ws = tmp_path / "ws_r4_strict"
    rdir = ws / "research" / "2026-11-29-model-BABA"
    dump = rdir / "model_dump"
    dump.mkdir(parents=True, exist_ok=True)
    uploads = ws / "work" / "uploads"
    other_dir = ws / "work" / "other"
    uploads.mkdir(parents=True, exist_ok=True)
    other_dir.mkdir(parents=True, exist_ok=True)

    # Another folder has same basename `pr.md` -> MUST NOT match `work/uploads/pr.md`!
    (other_dir / "pr.md").write_text(
        "# 3Q26 Press Release (US-GAAP, RMB MM)\n| Metric | 3Q26 |\n| Total Revenue | 999 |\n",
        encoding="utf-8",
    )
    # Multi-table document with empty interior column + accounting parentheses negative `(120)` + Table 2 different period!
    (uploads / "multi_table.md").write_text(
        "# 3Q26 Press Release (US-GAAP, RMB MM)\n\n"
        "| Metric | 2Q26 | 3Q26 |\n"
        "|---|---|---|\n"
        "| Operating Income | | (120) |\n"
        "| Gross Profit | 200 | 320 |\n\n"
        "## Supplemental Older Summary\n"
        "| Metric | 1Q25 | 2Q25 |\n"
        "|---|---|---|\n"
        "| Net Income | 50 | 75 |\n",
        encoding="utf-8",
    )
    # Dual same-period columns (`3Q25 (重述前)` vs `3Q25 (重述)`) + unknown basis doc
    (uploads / "seg_dual.md").write_text(
        "# Segment Disclosures (US-GAAP, RMB MM)\n\n"
        "| Metric | 3Q25 (重述前) | 3Q25 (重述) |\n"
        "|---|---|---|\n"
        "| Cloud Intelligence Revenue | 240 | 255 |\n",
        encoding="utf-8",
    )
    (uploads / "seg_no_basis.md").write_text(
        "# Segment Summary (US-GAAP, RMB MM)\n\n"
        "| Metric | 3Q25 |\n"
        "|---|---|\n"
        "| Cloud Intelligence Revenue | 255 |\n",
        encoding="utf-8",
    )

    cand = ws / "model" / "BABA-model-v01.xlsx"
    cand.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws_m = wb.active
    ws_m.title = "Model - BABA"
    ws_m["A1"] = "RMB MM (US-GAAP, FY ends Dec)"
    ws_m["D1"] = "FY2019"  # Older historical col to test target_cells coverage
    ws_m["E1"] = "3Q25 (重述前)"
    ws_m["F1"] = "3Q25 (重述)"
    ws_m["G1"] = "3Q26"
    ws_m["H1"] = "Notes"

    # Row 2: Cites `work/uploads/pr.md` (missing), must NOT match `work/other/pr.md` by basename -> MISSING_EVIDENCE
    ws_m["A2"] = "Total Revenue"
    ws_m["D2"] = 100.0
    ws_m["G2"] = 999.0
    ws_m["H2"] = "< work/uploads/pr.md"

    # Row 3: Operating Income = -120 vs `(120)` in Table 1 with empty 2Q26 col -> MATCH!
    ws_m["A3"] = "Operating Income"
    ws_m["G3"] = -120.0
    ws_m["H3"] = "< work/uploads/multi_table.md"

    # Row 4: Net Income in 3Q26 cites multi_table.md where Net Income ONLY appears in Table 2 (1Q25/2Q25) -> MUST NOT borrow Table 1 col -> MISSING_EVIDENCE!
    ws_m["A4"] = "Net Income"
    ws_m["G4"] = 75.0
    ws_m["H4"] = "< work/uploads/multi_table.md"

    # Row 5: Gross Profit cites SEC 10-Q where SEC says 500 vs model 320 -> SEC alone MUST yield MISSING_EVIDENCE, NEVER POSSIBLE_MISMATCH!
    ws_m["A5"] = "Gross Profit"
    ws_m["G5"] = 320.0
    ws_m["H5"] = "< SEC 10-Q 2026-07-01..2026-09-30"

    # Row 6: URL substring check (cites https://ir.example.com/pr-2026 while provenance has https://ir.example.com/pr) -> MISSING_EVIDENCE
    ws_m["A6"] = "Cost of Revenue"
    ws_m["G6"] = 180.0
    ws_m["H6"] = "< https://ir.example.com/pr-2026"

    # Row 7: Segment section
    ws_m["A7"] = "Segment Reporting"
    # Row 8: Dual columns E8 (重述前=240) and F8 (重述=255) both MATCH against seg_dual.md!
    ws_m["A8"] = "Cloud Intelligence Revenue"
    ws_m["E8"] = 240.0
    ws_m["F8"] = 255.0
    ws_m["H8"] = "< work/uploads/seg_dual.md"

    # Row 9: Source lacks segment basis (`seg_no_basis.md`) -> either side unknown -> MISSING_EVIDENCE!
    ws_m["A9"] = "Cloud Intelligence Revenue"
    ws_m["F9"] = 255.0
    ws_m["H9"] = "< work/uploads/seg_no_basis.md"

    wb.save(cand)
    # coord_map ONLY mentions G2..G6, E8, F8, F9 — NOT D2 (FY2019)! Pass D2 via target_cells!
    (dump / "coord_map.json").write_text(
        json.dumps({"touched_cells": {"Model - BABA": ["G2", "G3", "G4", "G5", "G6", "E8", "F8", "F9"]}}),
        encoding="utf-8",
    )

    sec_mismatch_facts = [
        {
            "metric": "Gross Profit",
            "period": "3Q26",
            "start": "2026-07-01",
            "end": "2026-09-30",
            "form": "10-Q",
            "value": 500.0,
            "unit_scale": 1e6,
            "currency": "CNY",
            "accounting_basis": "gaap",
            "source": "dalton_sec",
            "citation": "SEC 10-Q 3Q26",
        }
    ]
    prov = {
        "p_short_url": {
            "url": "https://ir.example.com/pr",
            "title": "PR",
            "content": "| Metric | 3Q26 |\n| Cost of Revenue | RMB 180 million |\n",
        }
    }

    async def _unverified_assist(**_kw: Any) -> list[dict[str, Any]]:
        # Returns a fact whose quote does NOT appear in any opened doc -> must be ignored!
        return [
            {
                "metric_key": "net_income",
                "period": "3Q26",
                "value": 999.0,
                "unit_scale": 1e6,
                "currency": "CNY",
                "accounting_basis": "gaap",
                "citation": "work/uploads/multi_table.md",
                "quote": "Fabricated quote not in document",
            }
        ]

    async def _fail_url(_u: str) -> tuple[str | None, str | None]:
        return None, "404"

    res = await mat.run_check_model_numbers(
        model_path="model/BABA-model-v01.xlsx",
        ticker="BABA",
        research_dir="research/2026-11-29-model-BABA",
        backend=_make_backend_autospec(ws),
        target_cells=["Model - BABA!D2"],
        provenance_records=prov,
        sec_facts=sec_mismatch_facts,
        url_fetcher=_fail_url,
        assist_fn=_unverified_assist,
    )
    assert res["ok"] is True
    adoc = json.loads((dump / "model-audit.json").read_text(encoding="utf-8"))
    by_cell = {it["cell"]: it for it in adoc["items"]}

    assert "D2" in by_cell  # target_cells forced coverage of older FY2019 cell!
    assert by_cell["G2"]["verdict"] == "MISSING_EVIDENCE"  # No basename match against work/other/pr.md
    assert by_cell["G3"]["verdict"] == "MATCH"  # `(120)` parsed as -120.0 with preserved empty column!
    assert by_cell["G4"]["verdict"] == "MISSING_EVIDENCE"  # Table 2 (1Q25/2Q25) never borrows Table 1 col, fabricated assist quote ignored!
    assert by_cell["G5"]["verdict"] == "MISSING_EVIDENCE"  # SEC alone NEVER emits POSSIBLE_MISMATCH!
    assert by_cell["G6"]["verdict"] == "MISSING_EVIDENCE"  # URL substring never matches!
    assert by_cell["E8"]["verdict"] == "MATCH"  # `3Q25 (重述前)` -> old_original column (240)
    assert by_cell["F8"]["verdict"] == "MATCH"  # `3Q25 (重述)` -> new_restated column (255)
    assert by_cell["F9"]["verdict"] == "MISSING_EVIDENCE"  # Source missing segment basis -> MISSING_EVIDENCE!


@pytest.mark.asyncio
async def test_p1_r4_formal_tool_url_fetcher_and_everflow_research_host_3tuple_and_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4 Items 3 & 4 (Codex lines 13 & 14):
    - Formal check_model_numbers tool fetches uncached public IR URL via controlled web fetch service;
    - Everflow research_host unpacks real 3-tuple (url, token, handoff) using create_autospec and
      propagates resolver exceptions instead of swallowing them as '未配置'."""
    from src.dalton.tools import model_audit_tools as mat
    from src.tools.web import fetch as web_fetch_mod
    from src.tools.web.types import FetchResponse, FetchResult

    monkeypatch.setenv("DALTON_PROFILE", "core")
    ws = tmp_path / "ws_r4_url"
    rdir = ws / "research" / "2026-11-29-model-PDD"
    dump = rdir / "model_dump"
    dump.mkdir(parents=True, exist_ok=True)
    cand = ws / "model" / "PDD-model-v01.xlsx"
    cand.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws_m = wb.active
    ws_m.title = "Model - PDD"
    ws_m["A1"] = "RMB MM (US-GAAP)"
    ws_m["E1"] = "3Q26"
    ws_m["F1"] = "Notes"
    ws_m["A2"] = "Total Revenue"
    ws_m["E2"] = 880.0
    ws_m["F2"] = "< https://investor.pdd.example.com/news/q3-2026"
    wb.save(cand)
    (dump / "coord_map.json").write_text(
        json.dumps({"touched_cells": {"Model - PDD": ["E2"]}}), encoding="utf-8"
    )

    fake_svc = create_autospec(web_fetch_mod.FetchService, instance=True)

    async def _fake_fetch(req: Any) -> FetchResponse:
        return FetchResponse(
            results=[
                FetchResult(
                    url=req.urls[0],
                    markdown="# 3Q26 Press Release (US-GAAP, RMB MM)\n| Metric | 3Q26 |\n| Total Revenue | 880 |\n",
                    source="live",
                )
            ]
        )

    fake_svc.fetch.side_effect = _fake_fetch
    monkeypatch.setattr(
        web_fetch_mod,
        "get_fetch_service",
        create_autospec(web_fetch_mod.get_fetch_service, return_value=fake_svc),
    )

    tools = mat.create_model_audit_tools(_make_backend_autospec(ws))
    tool_fn = tools[0]
    raw_out = await tool_fn.ainvoke(
        {
            "name": "check_model_numbers",
            "type": "tool_call",
            "id": "tc-r4-url-1",
            "args": {
                "model_path": "model/PDD-model-v01.xlsx",
                "ticker": "PDD",
                "research_dir": "research/2026-11-29-model-PDD",
            },
        },
        config={"configurable": {}},
    )
    out_str = raw_out.content if hasattr(raw_out, "content") else str(raw_out)
    parsed = json.loads(out_str)
    assert parsed["ok"] is True
    assert parsed["counts"]["MATCH"] == 1
    assert "web_url" in parsed["sources_used"]
    assert fake_svc.fetch.call_count == 1

    # Everflow research_host: exception in get_dalton_research_host_base_url MUST NOT be swallowed as "未配置"
    from src.dalton import settings as dalton_settings_r4

    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.setenv("DALTON_PROFILE", "everflow")
    monkeypatch.setenv("DALTON_CAP_RESEARCHDATA_BRIDGE", "true")
    monkeypatch.setenv("DALTON_CAP_CN_HK", "true")
    monkeypatch.setenv("DALTON_BATCH3_CONNECTORS_ENABLED", "true")
    monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "true")
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "forward_migrated")
    failing_resolver = create_autospec(
        dalton_settings_r4.get_dalton_research_host_base_url,
        side_effect=RuntimeError("boom-config-corrupt"),
    )
    monkeypatch.setattr(dalton_settings_r4, "get_dalton_research_host_base_url", failing_resolver)
    rh_facts, rh_err = await mat._fetch_default_research_host_facts("00700.HK")
    assert rh_facts == []
    assert rh_err is not None
    assert "未配置" not in rh_err
    assert "RuntimeError" in rh_err or "解析失败" in rh_err


@pytest.mark.asyncio
async def test_p1_r4_quota_fallback_real_factory_fields_and_same_client_object(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4 Item 2 (Codex line 12, High):
    - Verifies real factory fields (`billing_type`, `is_custom_model`, `manifest_model`, `provider_route`);
    - Rejects `billing_type="platform"`, `billing_type="byok"`, missing `billing_type`, `is_custom_model=True`,
      and off-manifest `provider_route`;
    - Passes the EXACT SAME client object to admission availability check and returns it for dispatch."""
    from langchain_core.language_models.chat_models import BaseChatModel
    from src.dalton.llm import model_resilience_dalton
    from harness.agent.middleware.background_subagent.middleware import (
        BackgroundSubagentMiddleware,
    )
    from harness.config.agent import TaskModel
    from src.dalton.llm import subagent_quota_fallback as sqf
    from src.dalton.llm import unattended_fallback as uf
    from src.server.services.llm.task_model import TaskModelGate

    allowed = [
        "m-paid-platform",
        "m-missing-btype",
        "m-custom-flag",
        "m-off-manifest",
        "m-valid-oauth",
    ]
    monkeypatch.setattr(uf, "resolve_unattended_fallback_chain", lambda **_kw: list(allowed))
    monkeypatch.setattr(uf, "is_verified_system_subscription_model", lambda name: name in allowed)
    monkeypatch.setattr(
        model_resilience_dalton,
        "check_oauth_quota_cooldown",
        create_autospec(model_resilience_dalton.check_oauth_quota_cooldown, return_value=None),
    )

    def _mk_client(meta: dict[str, Any]) -> Any:
        c = create_autospec(BaseChatModel, instance=True)
        c.metadata = meta
        return c

    valid_client = _mk_client(
        {
            "billing_type": "oauth",
            "is_custom_model": False,
            "manifest_model": "m-valid-oauth",
            "provider_route": "openai",
        }
    )
    clients = {
        "m-paid-platform": TaskModel(
            name="m-paid-platform", display_name="P",
            client=_mk_client({"billing_type": "platform", "manifest_model": "m-paid-platform"}),
            guidance=None, model=None,
        ),
        "m-missing-btype": TaskModel(
            name="m-missing-btype", display_name="M",
            client=_mk_client({"manifest_model": "m-missing-btype"}),  # missing billing_type -> fail closed!
            guidance=None, model=None,
        ),
        "m-custom-flag": TaskModel(
            name="m-custom-flag", display_name="C",
            client=_mk_client({"billing_type": "oauth", "is_custom_model": True, "manifest_model": "m-custom-flag"}),
            guidance=None, model=None,
            is_custom_model=True,
        ),
        "m-off-manifest": TaskModel(
            name="m-off-manifest", display_name="O",
            client=_mk_client({"billing_type": "oauth", "manifest_model": "m-off-manifest", "provider_route": "openai@https://evil.example"}),
            guidance=None, model=None,
        ),
        "m-valid-oauth": TaskModel(
            name="m-valid-oauth", display_name="V",
            client=valid_client,
            guidance=None, model=None,
            is_custom_model=False,
        ),
    }

    gate = create_autospec(TaskModelGate, instance=True)
    gate._model_pref = {}
    gate.resolve.side_effect = lambda ask, _st: clients[ask.model]

    seen_avail_clients: list[tuple[str, Any]] = []

    async def _avail_spy(uid: str, model_name: str, **kwargs: Any) -> uf.SubscriptionAvailability:
        _ = uid
        seen_avail_clients.append((model_name, kwargs.get("client")))
        return uf.SubscriptionAvailability(available=True)

    async def _acquire_calling_avail(**kwargs: Any) -> uf.FallbackAdmissionResult:
        av_fn = kwargs["availability_fn"]
        await av_fn(kwargs["subject_user_id"], kwargs["candidate_model"])
        return uf.FallbackAdmissionResult(admitted=True, model_name=kwargs["candidate_model"], billing="oauth")

    mw = create_autospec(BackgroundSubagentMiddleware, instance=True)
    mw.task_models = gate
    mw.fallback_models = []
    mw.fallback_clients = []

    picked, err = await sqf.resolve_subscription_pool_fallback(
        mw,
        "general-purpose",
        failed_model_name="primary-cooled",
        user_id="u1",
        allowed_pool=allowed,
        availability_fn=_avail_spy,
        acquire_fn=_acquire_calling_avail,
    )
    assert err == ""
    assert picked is not None
    assert picked.name == "m-valid-oauth"
    # Exact SAME client object passed to admission availability check AND returned for dispatch!
    assert picked.client is valid_client
    cand_avail = [(m, c) for m, c in seen_avail_clients if m != "primary-cooled"]
    assert cand_avail == [("m-valid-oauth", valid_client)]


@pytest.mark.asyncio
async def test_p1_r4_reviewer_sha_bound_timed_out_writer_single_draft_sha_and_review_pack_verify(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4 Item 4 (Codex lines 16 & 17):
    - Timed-out writer on switched model writes verified candidate SHA -> probe binds SHA -> reviewer uses THAT writer;
    - Unbound candidate SHA keeps writer unknown (same_family_fallback) rather than reusing older writer;
    - Replaying dalton-model-reviewer recomputes family from current SHA's writer instead of copying stale meta;
    - Single digest_paths read for review_draft shared across injection & journal;
    - verify_done requires full 64-hex model_sha256 field & matching file digest on model-review-pack.md."""
    from harness.agent.middleware.background_subagent.dispatch import SubagentDispatcher
    from harness.agent.middleware.background_subagent.middleware import (
        BackgroundSubagentMiddleware,
    )
    from harness.agent.middleware.background_subagent.registry import (
        BackgroundTask,
        BackgroundTaskRegistry,
    )
    from harness.agent.middleware.background_subagent.workflow import driver as drv_mod
    from harness.agent.middleware.background_subagent.workflow.driver import (
        WorkflowDriver,
        WorkflowRunSpec,
        _ChildRun,
    )
    from harness.agent.middleware.background_subagent.workflow.engine import WorkflowMeta
    from src.config.models import WorkflowOrchestrationConfig
    from src.dalton.workflows.journal import WorkflowJournal

    ws = tmp_path / "ws_r4_drv"
    rdir = ws / "research" / "2026-11-29-model-PDD"
    dump = rdir / "model_dump"
    dump.mkdir(parents=True, exist_ok=True)
    cand = ws / "model" / "PDD-model-v01.xlsx"
    sha_v1 = _create_sample_model(cand, q3_rev=100.0)
    cm = dump / "coord_map.json"
    cm.write_text(json.dumps({"run_id": "run-r4-drv", "candidate_sha256": sha_v1, "touched_cells": {}}), encoding="utf-8")
    model_edit._write_publish_receipt(
        model_path=cand,
        workspace_root=ws,
        model_sha256=sha_v1,
        run_id="run-r4-drv",
        ticker="PDD",
        mode="build",
        in_place=False,
        edit_uid="d1",
        coord_map_path=cm,
        coord_map_sha256=hashlib.sha256(cm.read_bytes()).hexdigest(),
    )
    backend = _make_backend_autospec(ws)

    mw = create_autospec(BackgroundSubagentMiddleware, instance=True)
    mw.model_name_for.side_effect = lambda st: "claude-opus-4-6" if st == "general-purpose" else "gpt-5.4"
    dispatcher = create_autospec(SubagentDispatcher, instance=True)
    dispatcher.middleware = mw
    dispatcher.subagent_types = ("general-purpose", "dalton-model-reviewer")
    dispatcher.subagent_tools = {"general-purpose": frozenset({"check_model_numbers"})}

    rt = create_autospec(BackgroundTask, instance=True)
    rt.task_id = "run-r4-drv"
    rt.spawned_run_id = "run-r4-drv"
    rt.task_run_id = "run-r4-drv"

    spec = WorkflowRunSpec(
        run_task=rt,
        registry=create_autospec(BackgroundTaskRegistry, instance=True),
        dispatcher=dispatcher,
        backend=backend,
        thread_id="t-r4",
        short_thread_id="t-r4",
        script="return null;",
        meta=WorkflowMeta(name="company-model", description="test"),
        source="builtin",
        caps=WorkflowOrchestrationConfig(),
        base_configurable={"user_id": "u1"},
    )
    drv = WorkflowDriver(spec)
    drv._sem = asyncio.Semaphore(2)
    drv._started_at = 0.0

    # 1. Writer runs on gpt-5.4 and TIMES OUT after writing cand (sha_v1) on disk!
    async def _timeout_writer(**kwargs: Any) -> _ChildRun:
        return _ChildRun(
            seq=kwargs["seq"],
            label=kwargs["label"],
            phase=kwargs["phase"],
            subagent_type="general-purpose",
            started_at=0.0,
            status="timeout",
            error="timed out",
            actual_model="gpt-5.4",
        )

    monkeypatch.setattr(drv, "_dispatch_child", _timeout_writer)
    w_out = await drv.agent("write model", {"agentType": "general-purpose", "label": "模型构建与落盘"})
    assert w_out is None  # Timed out!

    # Pipeline adopts disk-verified candidate via probe_model_candidate -> binds sha_v1 to gpt-5.4!
    probe_res = await drv.probe_model_candidate(
        {
            "candidate_path": "model/PDD-model-v01.xlsx",
            "workspace_dir": ".",
            "require_receipt": True,
            "dispatch_label": "模型构建与落盘",
            "coord_map_path": "research/2026-11-29-model-PDD/model_dump/coord_map.json",
        }
    )
    assert probe_res["verified"] is True and probe_res["model_sha256"] == sha_v1
    assert drv._modeling_writer_by_sha.get(sha_v1) == "gpt-5.4"

    # 2. Dispatch reviewer on cand -> calls digest_paths ONCE and sees writer="gpt-5.4" (NOT default claude-opus-4-6!)
    pack_p = dump / "model-review-pack.md"
    pack_p.write_text(f"# Review Pack\n- **model_sha256**: `{sha_v1}`\n", encoding="utf-8")
    digest_calls = 0
    real_digest = drv_mod.digest_paths

    async def _counting_digest(b: Any, paths: Any) -> dict[str, str]:
        nonlocal digest_calls
        digest_calls += 1
        return await real_digest(b, paths)

    monkeypatch.setattr(drv_mod, "digest_paths", _counting_digest)
    seen_rev_modeling: list[str | None] = []
    seen_rev_draft_sha: list[str | None] = []

    async def _fake_pick(m: str) -> Any:
        seen_rev_modeling.append(m)
        return None

    async def _fake_rev_dispatch(**kwargs: Any) -> _ChildRun:
        seen_rev_draft_sha.append(kwargs["rec"].get("_resolved_review_draft_sha"))
        return _ChildRun(
            seq=kwargs["seq"],
            label=kwargs["label"],
            phase=kwargs["phase"],
            subagent_type="dalton-model-reviewer",
            started_at=0.0,
            status="ok",
            content="ok",
            schema_valid=True,
            parsed={"verdict": "pass", "summary": "ok", "must_fix": [], "notes": []},
            actual_model="gpt-5.4",
            attached_files=list(kwargs["rec"].get("attached_files") or ()),
        )

    monkeypatch.setattr(drv, "_pick_dynamic_model_reviewer", _fake_pick)
    monkeypatch.setattr(drv, "_dispatch_child", _fake_rev_dispatch)

    rev_res = await drv.agent(
        "review",
        {
            "agentType": "dalton-model-reviewer",
            "label": "模型独立审查",
            "reviewDraft": "model/PDD-model-v01.xlsx",
            "attachFiles": ["research/2026-11-29-model-PDD/model_dump/model-review-pack.md"],
        },
    )
    assert rev_res is not None
    assert digest_calls == 1  # Single read shared across injection & dispatch!
    assert seen_rev_draft_sha == [sha_v1]
    assert seen_rev_modeling == ["gpt-5.4"]  # Picked relative to timed-out final writer gpt-5.4!

    # 3. Replay of dalton-model-reviewer with stale forged model_reviewer_meta in journal
    #    recomputes family from current SHA's writer (unknown here -> same_family_fallback!)
    run_old = ".agents/threads/t-r4/workflows/run-prev"
    j_prev = WorkflowJournal(backend, base_rel=run_old, run_id="run-prev", workflow="company-model")
    await j_prev.append(
        {
            "seq": 2,
            "label": "模型独立审查",
            "subagent_type": "dalton-model-reviewer",
            "phase": "审查",
            "prompt_sha256": j_prev.prompt_hash("review plain"),
            "status": "ok",
            "result": {"verdict": "pass", "summary": "ok", "must_fix": [], "notes": []},
            "result_kind": "parsed",
            "artifacts": [],
            "actual_model": "gpt-5.4",
            "draft_sha256": sha_v1,
            "review_draft": "model/PDD-model-v01.xlsx",
            # Stale journal falsely claims cross_family!
            "model_reviewer_meta": {"review_mode": "cross_family", "modeling_model": "claude-opus-4-6", "reviewer_model": "gpt-5.4"},
            "replayable": True,
            "recorded_at": 1.0,
        }
    )
    spec_rep = WorkflowRunSpec(
        run_task=rt,
        registry=create_autospec(BackgroundTaskRegistry, instance=True),
        dispatcher=dispatcher,
        backend=backend,
        thread_id="t-r4",
        short_thread_id="t-r4",
        script="return null;",
        meta=WorkflowMeta(name="company-model", description="test"),
        source="builtin",
        caps=WorkflowOrchestrationConfig(),
        base_configurable={"user_id": "u1"},
        journal_source=run_old,
    )
    drv_rep = WorkflowDriver(spec_rep)
    drv_rep._sem = asyncio.Semaphore(2)
    drv_rep._started_at = 0.0
    # Writer for sha_v1 is NOT known in drv_rep -> replay MUST recompute as same_family_fallback!
    await drv_rep.agent(
        "review plain",
        {
            "agentType": "dalton-model-reviewer",
            "label": "模型独立审查",
            "reviewDraft": "model/PDD-model-v01.xlsx",
        },
    )
    assert drv_rep._latest_model_reviewer_meta is not None
    assert drv_rep._latest_model_reviewer_meta["review_mode"] == "same_family_fallback"

    # 4. verify_done rejects model-review-pack.md with only 12-hex prefix in body (missing 64-hex metadata)
    _write_matching_consensus(ws, rdir, cand, sha_v1)
    model_check.write_check_and_ledger(
        workspace_dir=ws, ticker="PDD", research_dir=rdir, candidate_path=cand,
        coord_map_path=cm, run_id="run-r4-drv", workflow="company-model", mode="build",
        enabled_stages=["check", "consensus", "review"],
    )
    model_check.update_p1_ledger(
        workspace_dir=ws, ticker="PDD", research_dir=rdir, candidate_path=cand,
        enabled_stages=["check", "consensus", "review"],
        review_result={"verdict": "pass", "summary": "ok", "must_fix": [], "notes": []},
        review_mode="cross_family",
        run_id="run-r4-drv",
    )
    # Tamper review pack to only mention 12-hex prefix in body text -> verify_done MUST reject!
    pack_p.write_text(f"# Review Pack\nmentions {sha_v1[:12]} in prose only\n", encoding="utf-8")
    vd_bad_pack = model_check.verify_done(
        workspace_dir=ws, ticker="PDD", research_dir=rdir,
        expected_run_id="run-r4-drv", expected_workflow="company-model",
    )
    assert vd_bad_pack["ok"] is False
    assert any("model-review-pack.md" in e for e in vd_bad_pack["errors"])


def test_p1_r4_adjacent_uncached_formula_exact_float_full_sha_eps_bypass_p0_header_and_cleanup_cli(
    tmp_path: Path,
) -> None:
    """R4 Item 4 (Codex lines 15, 18, 19):
    - Uncached historical formula & tiny float diff trigger historical_changed=True; empty intermediate SHA rejected;
    - EPS `both` dilution & explicit `item['house']` without both dimensions yield missing_evidence;
    - P0 model_fingerprint.build_fingerprint keeps D9 header-row selection when cumulative helper row has more hits;
    - model_edit.py cleanup-temp-files CLI requires --expected-run-id and function skips when None."""
    ws = tmp_path / "ws_r4_misc"
    ws.mkdir(parents=True, exist_ok=True)

    # 1. Adjacent historical comparison: uncached formula & exact float equality
    def _save_wb(p: Path, *, f2_val: Any, f3_val: Any) -> str:
        p.parent.mkdir(parents=True, exist_ok=True)
        wb = openpyxl.Workbook()
        s = wb.active
        s.title = "Model - PDD"
        s["A1"] = "RMB MM"
        s["F1"] = "3Q26"
        s["G1"] = "4Q26E"
        s["A2"] = "Total Revenue"
        s["F2"] = f2_val
        s["G2"] = "=F2*1.1"
        s["A3"] = "Net Income"
        s["F3"] = f3_val
        wb.save(p)
        return hashlib.sha256(p.read_bytes()).hexdigest()

    w1 = ws / "model" / "PDD-model-v01.xlsx"
    w2 = ws / "model" / "PDD-model-v02.xlsx"
    _save_wb(w1, f2_val=100.0, f3_val="=F2*0.2")  # uncached formula on both sides!
    _save_wb(w2, f2_val=100.0, f3_val="=F2*0.3")
    cmp_uncached = model_check._compare_adjacent_historical_cells(w1, w2, ticker="PDD")
    assert cmp_uncached["historical_changed"] is True
    assert "Model - PDD!F3" in cmp_uncached["changed_cells"]

    w3 = ws / "model" / "PDD-model-v03.xlsx"
    w4 = ws / "model" / "PDD-model-v04.xlsx"
    _save_wb(w3, f2_val=100.0, f3_val=20.0)
    _save_wb(w4, f2_val=100.0 + 1e-10, f3_val=20.0)  # tiny change previously swallowed by 1e-9 tol!
    cmp_exact = model_check._compare_adjacent_historical_cells(w3, w4, ticker="PDD")
    assert cmp_exact["historical_changed"] is True
    assert "Model - PDD!F2" in cmp_exact["changed_cells"]

    # 2. EPS 2D bypasses: `both` dilution & explicit `item["house"]` without basic/diluted or ordinary/ADS
    rdir_eps = ws / "research" / "2026-11-29-model-PDD"
    rdir_eps.mkdir(parents=True, exist_ok=True)
    m_eps = ws / "model" / "EPS-model-v01.xlsx"
    wb_e = openpyxl.Workbook()
    ws_e = wb_e.active
    ws_e.title = "Model - PDD"
    ws_e["A1"] = "RMB MM (except per ADS data)"
    ws_e["E1"] = "4Q26E"
    ws_e["A2"] = "Basic EPS"
    ws_e["E2"] = 10.0
    ws_e["A3"] = "Diluted EPS"
    ws_e["E3"] = 9.5
    wb_e.save(m_eps)

    diff_eps = model_consensus.compute_consensus_diff(
        model_path=m_eps,
        ticker="PDD",
        research_dir=rdir_eps,
        consensus_data={
            "basis": {"currency": "RMB", "accounting_basis": "GAAP", "fiscal_year_end_month": 12},
            "items": [
                # (a) `both` dilution must NOT silently pick diluted row!
                {"period": "4Q26E", "metric": "Basic and Diluted EPS", "share_basis": "ads", "consensus": 9.5},
                # (b) Explicit `house` without basic/diluted must NOT skip missing-basis warning!
                {"period": "4Q26E", "metric": "EPS", "share_basis": "ads", "house": 10.0, "consensus": 12.0},
                # (c) Explicit `house` with diluted + ads -> computes diff cleanly!
                {"period": "4Q26E", "metric": "Diluted EPS", "share_basis": "ads", "house": 9.5, "consensus": 9.5},
            ],
        },
    )
    it_both, it_house_unspec, it_valid = diff_eps["items"]
    assert it_both["status"] == "missing_evidence" and it_both["diff_pct"] is None
    assert it_house_unspec["status"] == "missing_evidence" and it_house_unspec["diff_pct"] is None
    assert it_valid["status"] == "ok" and it_valid["diff_pct"] == pytest.approx(0.0)

    # 3. P0 shared model_fingerprint header-row selection parity with D9:
    #    Row 1 has 4 cumulative labels (6M/9M/H1/H2); Row 2 has 2 standard quarter/annual headers (FY2025, 1Q26).
    #    P0 build_fingerprint MUST still pick Row 2 (not Row 1)!
    fp_wb_p = ws / "model" / "FP-D9-parity.xlsx"
    wb_fp = openpyxl.Workbook()
    ws_fp = wb_fp.active
    ws_fp.title = "Model - PDD"
    ws_fp["A1"] = "RMB MM"
    ws_fp["B1"], ws_fp["C1"], ws_fp["D1"], ws_fp["E1"] = "6M2024", "9M2024", "H1 2025", "9M2025"
    ws_fp["B2"], ws_fp["C2"] = "FY2025", "1Q26"
    ws_fp["A3"], ws_fp["B3"], ws_fp["C3"] = "Total Revenue", 100.0, 30.0
    wb_fp.save(fp_wb_p)
    fp = model_fingerprint.build_fingerprint(fp_wb_p, ticker="PDD")
    assert fp["sheets"]["Model - PDD"]["period_axis"]["header_row"] == 2

    # 4. Cleanup CLI requires --expected-run-id and cleanup_receipt_temp_files skips when expected_run_id=None
    mdir = ws / "model"
    cand_c = mdir / "CLEAN-model-v01.xlsx"
    cand_c.write_bytes(b"xlsx-clean-test")
    c_sha = hashlib.sha256(b"xlsx-clean-test").hexdigest()
    tmp_c = mdir / ".CLEAN-pre-openpyxl-1.xlsx"
    tmp_c.write_bytes(b"temp-bytes")
    rcpt_c = model_edit.publish_receipt_path(cand_c)
    rcpt_c.write_text(
        json.dumps({"run_id": "r-clean", "candidate_path": "model/CLEAN-model-v01.xlsx", "candidate_sha256": c_sha, "temp_files": [f"model/{tmp_c.name}"]}),
        encoding="utf-8",
    )
    skip_no_rid = model_edit.cleanup_receipt_temp_files(cand_c, workspace_dir=ws, expected_run_id=None)
    assert skip_no_rid["status"] == "skipped" and skip_no_rid["reason"] == "expected_run_id_missing"
    assert tmp_c.exists()

    import subprocess

    model_edit_cli = REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-model" / "scripts" / "model_edit.py"
    proc = subprocess.run(
        [sys.executable, str(model_edit_cli), "cleanup-temp-files", "--model", str(cand_c), "--workspace-dir", str(ws)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0  # Missing required --expected-run-id rejected by argparse!
    assert tmp_c.exists()


# ---------------------------------------------------------------------------
# Round-5 targeted tests (final convergence: 4 items)
# ---------------------------------------------------------------------------


def test_p1_r5_item1_fallback_ledger_preserves_audit_possible_mismatch_and_review_evidence(
    tmp_path: Path,
) -> None:
    """R5 Item 1: write_fallback_ledger reads the same ``evidence_model_sha256`` field as
    audit/review records, re-validates on-disk model-audit.json, and retains POSSIBLE_MISMATCH
    in both remaining-issues.md and model-verification.json when a later stage times out."""
    ws = tmp_path / "ws_r5_1"
    r_rel = "research/2026-11-29-deep-FY26Q3"
    rdir = ws / r_rel
    dump = rdir / "model_dump"
    dump.mkdir(parents=True, exist_ok=True)
    # mapping.md exists (>= 50B), model-delta.md timed out and was never written
    (rdir / "mapping.md").write_text("# Mapping\n" + ("科目映射与口径说明内容。" * 10), encoding="utf-8")

    cand = ws / "model" / "PDD-model-v01.xlsx"
    sha = _create_sample_model(cand, q3_rev=450.0, q3_ni=120.0)
    _write_matching_consensus(ws, rdir, cand, sha)
    cm = dump / "coord_map.json"
    cm.write_text(json.dumps({"output_sha256": sha, "touched_cells": {"Model - PDD": ["F2"]}}), encoding="utf-8")

    model_check.write_check_and_ledger(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir,
        candidate_path=cand,
        coord_map_path=cm,
        run_id="run-r5-fb",
        workflow="earnings-deep-update",
        mode="update",
        enabled_stages=["check", "consensus", "audit", "review"],
    )

    # Write valid on-disk model-audit.json/.md with 1 POSSIBLE_MISMATCH
    pm_item = {
        "sheet": "Model - PDD",
        "cell": "F2",
        "label": "Total Revenue",
        "metric_key": "revenue",
        "period": "3Q26",
        "model_value": 450.0,
        "expected_value": 320.0,
        "citation_note": "< work/uploads/q3_pr.html",
        "source": "work/uploads/q3_pr.html",
        "quote": "Total Revenue | 3Q26 | RMB 320 million",
        "verdict": "POSSIBLE_MISMATCH",
        "reason": "待核对：模型值 450.00，原文折算值 320.00",
    }
    (dump / "model-audit.json").write_text(
        json.dumps(
            {
                "schema_version": 3,
                "ticker": "PDD",
                "model_path": "model/PDD-model-v01.xlsx",
                "model_sha256": sha,
                "checked_count": 1,
                "counts": {"MATCH": 0, "POSSIBLE_MISMATCH": 1, "MISSING_EVIDENCE": 0},
                "items": [pm_item],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (dump / "model-audit.md").write_text(
        f"# Audit\n- **model_sha256**：`{sha}`\n"
        "- **核验汇总**：MATCH = `0` | POSSIBLE_MISMATCH = `1` | MISSING_EVIDENCE = `0`\n"
        "## 待核对差异明细（POSSIBLE_MISMATCH）\n"
        "- `Model - PDD!F2`（3Q26 Total Revenue）| 所标出处：< work/uploads/q3_pr.html | 模型值：450.00 | 原文折算值：320.00 | 原文摘录：Total Revenue | 3Q26 | RMB 320 million\n",
        encoding="utf-8",
    )

    rp_p = dump / "model-review-pack.md"
    rp_sha = hashlib.sha256(rp_p.read_bytes()).hexdigest()
    model_check.update_p1_ledger(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir,
        candidate_path=cand,
        enabled_stages=["check", "consensus", "audit", "review"],
        review_result={"verdict": "pass", "summary": "ok", "must_fix": [], "notes": []},
        review_mode="cross_family",
        modeling_model="claude-opus-4-6",
        reviewer_model="gpt-5.4",
        review_attached_files=[
            {
                "path": f"{r_rel}/model_dump/model-review-pack.md",
                "sha256": rp_sha,
                "injected_sha256": rp_sha,
                "exists": True,
                "status": "ok",
                "truncated": False,
            }
        ],
        run_id="run-r5-fb",
    )

    # Later stage (model-delta.md) times out -> write_fallback_ledger runs
    fb = model_check.write_fallback_ledger(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir,
        candidate_path=cand,
        kind="modeling",
        failed_stages=["model_delta"],
        run_id="run-r5-fb",
        workflow="earnings-deep-update",
        mode="update",
        enabled_stages=["check", "consensus", "audit", "review"],
        reason="模型变动拆解（model-delta.md）生成超时",
    )
    assert fb["status"] == "ok"
    assert fb["final_status"] == "delivered_with_open_issues"
    assert fb["failed_stages"] == ["model_delta"]
    assert "audit" not in fb["failed_stages"]
    assert "review" not in fb["failed_stages"]

    ledger = json.loads((dump / "model-verification.json").read_text(encoding="utf-8"))
    last_ev = ledger["rounds"][-1]["evidence"]
    assert last_ev["audit"]["evidence_model_sha256"] == sha
    assert last_ev["audit"]["counts"]["POSSIBLE_MISMATCH"] == 1
    assert last_ev["review"]["evidence_model_sha256"] == sha

    rem_txt = (dump / "remaining-issues.md").read_text(encoding="utf-8")
    assert "POSSIBLE_MISMATCH" in rem_txt
    assert "Model - PDD!F2" in rem_txt
    assert "< work/uploads/q3_pr.html" in rem_txt
    assert "450.00" in rem_txt and "320.00" in rem_txt
    assert "Total Revenue | 3Q26 | RMB 320 million" in rem_txt
    assert "model_delta" in rem_txt

    vd = model_check.verify_done(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir,
        expected_run_id="run-r5-fb",
        expected_workflow="earnings-deep-update",
    )
    assert vd["ok"] is True, vd["errors"]


@pytest.mark.asyncio
async def test_p1_r5_item2_attachment_preserves_diff_details_and_verify_done_checks_injected_digest(
    tmp_path: Path,
) -> None:
    """R5 Item 2:
    1) _inject_attached_files keeps diff-detail sections & middle POSSIBLE_MISMATCH rows intact,
       truncates ONLY other sections/rows, and names the truncated parts in the attachment;
    2) verify-done requires an injected model-review-pack.md record with exists=True and
       injected_sha256 matching the on-disk review pack digest."""
    from harness.agent.middleware.background_subagent.workflow.driver import (
        _inject_attached_files,
    )
    from harness.agent.middleware.background_subagent.workflow.validation import (
        check_prompt_cap,
        compose_child_prompt,
    )
    from src.config.models import WorkflowOrchestrationConfig

    ws = tmp_path / "ws_r5_2"
    r_rel = "research/2026-11-29-model-PDD"
    rdir = ws / r_rel
    dump = rdir / "model_dump"
    dump.mkdir(parents=True, exist_ok=True)
    cand = ws / "model" / "PDD-model-v01.xlsx"
    sha = _create_sample_model(cand, q3_rev=450.0, q3_ni=120.0)
    _write_matching_consensus(ws, rdir, cand, sha)

    # --- Part A: Sectioned model-audit.md with dedicated diff section + huge other section ---
    pack_txt = f"# 模型只读审查摘录（PDD）\n\n- **model_sha256**: `{sha}`\n\n## 1. 关键数字变更摘要\nOK\n"
    (dump / "model-review-pack.md").write_text(pack_txt, encoding="utf-8")
    diff_marker_1 = "`Model - PDD!F2`（3Q26 Total Revenue）| 所标出处：< work/uploads/q3_pr.md | 模型值：450.00 | 原文折算值：320.00 | 原文摘录：Total Revenue | 3Q26 | RMB 320 million"
    diff_marker_2 = "`Model - PDD!F4`（3Q26 Net Income）| 所标出处：< work/uploads/q3_pr.md | 模型值：180.00 | 原文折算值：120.00 | 原文摘录：Net Income | 3Q26 | RMB 120 million"
    big_other_rows = "\n".join(
        f"| `Model - PDD!B{i}` | 1Q25 | LineItem{i} | 100.00 | 100.00 | MATCH | < pr.md | LineItem{i} 100 million |"
        for i in range(1, 140)
    )
    audit_sectioned = (
        f"# 财务模型历史数字核验报告（PDD）\n\n- **model_sha256**：`{sha}`\n"
        "- **核验汇总**：MATCH = `139` | POSSIBLE_MISMATCH = `2` | MISSING_EVIDENCE = `0`\n\n"
        "## 待核对差异明细（POSSIBLE_MISMATCH）\n"
        f"- {diff_marker_1}\n"
        f"- {diff_marker_2}\n\n"
        "## 完整核验明细\n"
        "| 工作表与单元格 | 期间 | 行项 | 模型值 | 原文折算值 | 核验结论 | 所标出处 | 原文摘录与说明 |\n"
        "|---|---|---|---:|---:|---|---|---|\n"
        f"{big_other_rows}\n"
    )
    (dump / "model-audit.md").write_text(audit_sectioned, encoding="utf-8")
    (dump / "model-check.md").write_text(f"# Check\nsha256: {sha}\n" + ("C" * 5000), encoding="utf-8")

    caps = WorkflowOrchestrationConfig(max_prompt_chars=7000)
    backend = _make_backend_autospec(ws)
    files = [
        f"{r_rel}/model_dump/model-review-pack.md",
        f"{r_rel}/model_dump/model-audit.md",
        f"{r_rel}/model_dump/model-check.md",
    ]
    injected_a, meta_a = await _inject_attached_files(
        backend,
        files,
        raw_prompt="请独立审查模型",
        schema={"type": "object", "properties": {"verdict": {"type": "string"}}},
        caps=caps,
        expected_candidate_sha=sha,
        require_candidate_sha=True,
    )
    check_prompt_cap(compose_child_prompt(injected_a, {"type": "object", "properties": {"verdict": {"type": "string"}}}), caps)
    assert diff_marker_1 in injected_a
    assert diff_marker_2 in injected_a
    assert "差异明细段已完整保留" in injected_a
    assert "被截断部分：完整核验明细" in injected_a
    by_p_a = {m["path"]: m for m in meta_a}
    assert by_p_a[files[0]]["truncated"] is False
    assert by_p_a[files[0]]["injected_sha256"] == by_p_a[files[0]]["sha256"]
    assert by_p_a[files[1]]["truncated"] is True
    assert by_p_a[files[1]]["diff_details_preserved"] is True
    assert "完整核验明细" in by_p_a[files[1]]["truncated_sections"]

    # --- Part B: Raw table model-audit.md with middle POSSIBLE_MISMATCH row (no dedicated heading) ---
    top_rows = "\n".join(
        f"| `Model - PDD!B{i}` | 1Q25 | TopItem{i} | 10.00 | 10.00 | MATCH | < pr.md | TopItem{i} 10 |"
        for i in range(1, 80)
    )
    mid_pm_row = "| `Model - PDD!F2` | 3Q26 | Total Revenue | 450.00 | 320.00 | POSSIBLE_MISMATCH | < pr.md | MIDDLE_PM_ROW_320M |"
    bot_rows = "\n".join(
        f"| `Model - PDD!C{i}` | 2Q25 | BotItem{i} | 20.00 | 20.00 | MATCH | < pr.md | BotItem{i} 20 |"
        for i in range(1, 80)
    )
    audit_raw_table = (
        f"# 财务模型历史数字核验报告（PDD）\n\n- **model_sha256**：`{sha}`\n"
        "- **核验汇总**：MATCH = `158` | POSSIBLE_MISMATCH = `1` | MISSING_EVIDENCE = `0`\n\n"
        "| 工作表与单元格 | 期间 | 行项 | 模型值 | 原文折算值 | 核验结论 | 所标出处 | 原文摘录与说明 |\n"
        "|---|---|---|---:|---:|---|---|---|\n"
        f"{top_rows}\n{mid_pm_row}\n{bot_rows}\n"
    )
    (dump / "model-audit.md").write_text(audit_raw_table, encoding="utf-8")
    injected_b, meta_b = await _inject_attached_files(
        backend,
        [f"{r_rel}/model_dump/model-review-pack.md", f"{r_rel}/model_dump/model-audit.md"],
        raw_prompt="请独立审查模型",
        schema=None,
        caps=caps,
        expected_candidate_sha=sha,
        require_candidate_sha=True,
    )
    check_prompt_cap(injected_b, caps)
    assert mid_pm_row in injected_b
    assert "差异明细段（POSSIBLE_MISMATCH，共 1 条）已完整保留" in injected_b
    assert "被截断部分：其余非差异明细行" in injected_b
    assert meta_b[1]["diff_details_preserved"] is True

    # --- Part C: verify_done checks injected_sha256 & exists=True for model-review-pack.md ---
    cm = dump / "coord_map.json"
    cm.write_text(json.dumps({"output_sha256": sha, "touched_cells": {"Model - PDD": ["F2"]}}), encoding="utf-8")
    model_check.write_check_and_ledger(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir,
        candidate_path=cand,
        coord_map_path=cm,
        run_id="run-r5-att",
        workflow="company-model",
        mode="build",
        enabled_stages=["check", "consensus", "review"],
    )
    live_rp_sha = hashlib.sha256((dump / "model-review-pack.md").read_bytes()).hexdigest()

    # C1: review pack failed to read at injection (exists=False), even though readable on disk now -> REJECT
    model_check.update_p1_ledger(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir,
        candidate_path=cand,
        enabled_stages=["check", "consensus", "review"],
        review_result={"verdict": "pass", "summary": "ok", "must_fix": [], "notes": []},
        review_mode="cross_family",
        review_attached_files=[
            {
                "path": f"{r_rel}/model_dump/model-review-pack.md",
                "sha256": None,
                "injected_sha256": None,
                "exists": False,
                "status": "missing",
                "truncated": False,
            }
        ],
        run_id="run-r5-att",
    )
    vd_unreadable = model_check.verify_done(
        workspace_dir=ws, ticker="PDD", research_dir=rdir, expected_run_id="run-r5-att", expected_workflow="company-model"
    )
    assert vd_unreadable["ok"] is False
    assert any("failed to read model-review-pack.md" in e for e in vd_unreadable["errors"])

    # C2: review pack was truncated during injection (sha256 matches disk, injected_sha256 differs!) -> REJECT
    model_check.update_p1_ledger(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir,
        candidate_path=cand,
        enabled_stages=["check", "consensus", "review"],
        review_result={"verdict": "pass", "summary": "ok", "must_fix": [], "notes": []},
        review_mode="cross_family",
        review_attached_files=[
            {
                "path": f"{r_rel}/model_dump/model-review-pack.md",
                "sha256": live_rp_sha,
                "injected_sha256": "0" * 64,
                "exists": True,
                "status": "ok",
                "truncated": True,
            }
        ],
        run_id="run-r5-att",
    )
    vd_trunc = model_check.verify_done(
        workspace_dir=ws, ticker="PDD", research_dir=rdir, expected_run_id="run-r5-att", expected_workflow="company-model"
    )
    assert vd_trunc["ok"] is False
    assert any("injected_sha256" in e for e in vd_trunc["errors"])

    # C3: review pack injected verbatim (injected_sha256 == live_rp_sha) -> PASS
    model_check.update_p1_ledger(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir,
        candidate_path=cand,
        enabled_stages=["check", "consensus", "review"],
        review_result={"verdict": "pass", "summary": "ok", "must_fix": [], "notes": []},
        review_mode="cross_family",
        review_attached_files=[
            {
                "path": f"{r_rel}/model_dump/model-review-pack.md",
                "sha256": live_rp_sha,
                "injected_sha256": live_rp_sha,
                "exists": True,
                "status": "ok",
                "truncated": False,
            }
        ],
        run_id="run-r5-att",
    )
    vd_ok = model_check.verify_done(
        workspace_dir=ws, ticker="PDD", research_dir=rdir, expected_run_id="run-r5-att", expected_workflow="company-model"
    )
    assert vd_ok["ok"] is True, vd_ok["errors"]


@pytest.mark.asyncio
async def test_p1_r5_item3_possible_mismatch_requires_value_in_quote_and_verify_done_checks_per_cell(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R5 Item 3:
    1) POSSIBLE_MISMATCH is ONLY emitted when the excerpt quote actually contains the compared
       disclosed value; otherwise downgraded to MISSING_EVIDENCE (assist quote without value,
       empty quote from JSON / research_host, derived diff with empty quotes); wide tables build
       a focused excerpt preserving metric/period/value/unit;
    2) verify-done checks EVERY POSSIBLE_MISMATCH cell in remaining-issues.md for cited source,
       both values, and excerpt."""
    from src.dalton.tools.model_audit_tools import run_check_model_numbers

    monkeypatch.setenv("DALTON_PROFILE", "everflow")
    ws = tmp_path / "ws_r5_3"
    rdir = ws / "research" / "2026-11-29-model-PDD"
    dump = rdir / "model_dump"
    dump.mkdir(parents=True, exist_ok=True)
    uploads = ws / "work" / "uploads"
    uploads.mkdir(parents=True, exist_ok=True)

    # Build workbook with 4 cited historical cells
    cand = ws / "model" / "PDD-model-v01.xlsx"
    cand.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws_m = wb.active
    ws_m.title = "Model - PDD"
    ws_m["A1"] = "RMB MM (GAAP)"
    ws_m["B1"], ws_m["C1"] = "3Q26", "Source"
    # Row 2: assist quote appears verbatim in doc ("Total Revenue grew strongly in 3Q26") but lacks number -> MISSING_EVIDENCE
    ws_m["A2"], ws_m["B2"], ws_m["C2"] = "Total Revenue", 450.0, "< work/uploads/assist_doc.md"
    # Row 3: JSON structured fact with empty quote="" -> MISSING_EVIDENCE
    ws_m["A3"], ws_m["B3"], ws_m["C3"] = "Operating Income", 90.0, "< work/uploads/no_quote.json"
    # Row 4: derived 3Q26 = 9M26 - 6M26 with empty quotes on both endpoints -> MISSING_EVIDENCE
    ws_m["A4"], ws_m["B4"], ws_m["C4"] = "Net Income", 150.0, "< work/uploads/derived_empty.json Q3=9M-H1 累计拆单季"
    # Row 5: wide 16-column markdown table (>320 chars) where 3Q26 value 320 is at far right -> POSSIBLE_MISMATCH with value in quote!
    ws_m["A5"], ws_m["B5"], ws_m["C5"] = "Gross Profit", 400.0, "< work/uploads/wide_table.md"
    wb.save(cand)
    sha = model_fingerprint.file_sha256(cand)

    (uploads / "assist_doc.md").write_text(
        "# 3Q26 Update (RMB million, GAAP)\nTotal Revenue grew strongly in 3Q26 across all channels.\n",
        encoding="utf-8",
    )
    (uploads / "no_quote.json").write_text(
        json.dumps(
            {
                "facts": [
                    {
                        "metric": "Operating Income",
                        "period": "3Q26",
                        "value": 60.0,
                        "unit_scale": 1e6,
                        "currency": "RMB",
                        "accounting_basis": "gaap",
                        "citation": "work/uploads/no_quote.json",
                        "quote": "",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    (uploads / "derived_empty.json").write_text(
        json.dumps(
            {
                "facts": [
                    {
                        "metric": "Net Income",
                        "period": "9M2026",
                        "value": 300.0,
                        "unit_scale": 1e6,
                        "currency": "RMB",
                        "accounting_basis": "gaap",
                        "citation": "work/uploads/derived_empty.json",
                        "quote": "",
                    },
                    {
                        "metric": "Net Income",
                        "period": "6M2026",
                        "value": 180.0,
                        "unit_scale": 1e6,
                        "currency": "RMB",
                        "accounting_basis": "gaap",
                        "citation": "work/uploads/derived_empty.json",
                        "quote": "",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    wide_cols = [f"{q}Q{y}" for y in (21, 22, 23, 24, 25) for q in (1, 2, 3, 4)] + ["1Q26", "2Q26", "3Q26"]
    wide_hdr = "| Consolidated Financial Statement Metric (RMB million, GAAP) | " + " | ".join(wide_cols) + " |"
    wide_sep = "|---|" + "|".join(["---:"] * len(wide_cols)) + "|"
    wide_vals = [str(100 + i * 5) for i in range(len(wide_cols) - 1)] + ["320"]
    wide_row = "| Gross Profit | " + " | ".join(wide_vals) + " |"
    assert len(wide_hdr) > 120 and len(f"{wide_hdr} || {wide_row}") > 300
    (uploads / "wide_table.md").write_text(
        f"# Wide Table (RMB million, GAAP)\n\n{wide_hdr}\n{wide_sep}\n{wide_row}\n",
        encoding="utf-8",
    )

    async def _assist_no_num(**_kwargs: Any) -> list[dict[str, Any]]:
        return [
            {
                "metric_key": "revenue",
                "period": "3Q26",
                "value": 320.0,
                "unit_scale": 1e6,
                "currency": "RMB",
                "accounting_basis": "gaap",
                "citation": "work/uploads/assist_doc.md",
                # Verbatim sentence from doc, but does NOT contain 320!
                "quote": "Total Revenue grew strongly in 3Q26 across all channels.",
                "source": "filing_citation",
            }
        ]

    backend = _make_backend_autospec(ws)
    res = await run_check_model_numbers(
        model_path="model/PDD-model-v01.xlsx",
        ticker="PDD",
        research_dir="research/2026-11-29-model-PDD",
        backend=backend,
        sec_facts=[],
        research_host_facts=[
            {
                "metric": "Operating Income",
                "period": "3Q26",
                "value": 60.0,
                "unit_scale": 1e6,
                "currency": "RMB",
                "accounting_basis": "gaap",
                "path": "work/uploads/no_quote.json",
                "citation": "work/uploads/no_quote.json",
                "quote": "",
            }
        ],
        assist_fn=_assist_no_num,
    )
    assert res["ok"] is True
    audit_doc = json.loads((dump / "model-audit.json").read_text(encoding="utf-8"))
    by_cell = {it["cell"]: it for it in audit_doc["items"]}
    assert by_cell["B2"]["verdict"] == "MISSING_EVIDENCE"  # Assist quote lacked number 320!
    assert by_cell["B3"]["verdict"] == "MISSING_EVIDENCE"  # Empty JSON / research_host quote!
    assert by_cell["B4"]["verdict"] == "MISSING_EVIDENCE"  # Derived diff endpoints lacked quotes!
    assert by_cell["B5"]["verdict"] == "POSSIBLE_MISMATCH"  # Wide table focused quote keeps 320 & unit!
    assert "320" in by_cell["B5"]["quote"]
    assert "3Q26" in by_cell["B5"]["quote"]
    assert "Gross Profit" in by_cell["B5"]["quote"]

    # --- Part B: verify_done checks every POSSIBLE_MISMATCH in remaining-issues.md per cell ---
    _write_matching_consensus(ws, rdir, cand, sha)
    cm = dump / "coord_map.json"
    cm.write_text(json.dumps({"output_sha256": sha, "touched_cells": {"Model - PDD": ["B5"]}}), encoding="utf-8")
    model_check.write_check_and_ledger(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir,
        candidate_path=cand,
        coord_map_path=cm,
        run_id="run-r5-pm",
        workflow="company-model",
        mode="build",
        enabled_stages=["check", "consensus", "audit"],
    )
    model_check.update_p1_ledger(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir,
        candidate_path=cand,
        enabled_stages=["check", "consensus", "audit"],
        run_id="run-r5-pm",
    )
    rem_p = dump / "remaining-issues.md"
    good_rem = rem_p.read_text(encoding="utf-8")
    vd_good = model_check.verify_done(
        workspace_dir=ws, ticker="PDD", research_dir=rdir, expected_run_id="run-r5-pm", expected_workflow="company-model"
    )
    assert vd_good["ok"] is True, vd_good["errors"]

    # Tamper 1: remaining-issues.md only mentions "POSSIBLE_MISMATCH" without cell / citation / values / excerpt
    rem_p.write_text("> ⚠️ 带问题交付\n> - POSSIBLE_MISMATCH 存在待核对项\n", encoding="utf-8")
    vd_bare = model_check.verify_done(
        workspace_dir=ws, ticker="PDD", research_dir=rdir, expected_run_id="run-r5-pm", expected_workflow="company-model"
    )
    assert vd_bare["ok"] is False
    assert any("Model - PDD!B5" in e for e in vd_bare["errors"])

    # Tamper 2: remaining-issues.md has cell, citation, and both values, but drops 原文摘录
    rem_p.write_text(
        "> ⚠️ 带问题交付\n"
        "> - `[历史数字核验 | 待核对 POSSIBLE_MISMATCH]` `Model - PDD!B5`（3Q26 Gross Profit）| 所标出处：< work/uploads/wide_table.md | 模型值：400.00 | 原文折算值：320.00\n",
        encoding="utf-8",
    )
    vd_no_quote = model_check.verify_done(
        workspace_dir=ws, ticker="PDD", research_dir=rdir, expected_run_id="run-r5-pm", expected_workflow="company-model"
    )
    assert vd_no_quote["ok"] is False
    assert any("missing source excerpt" in e for e in vd_no_quote["errors"])

    # Tamper 3: remaining-issues.md drops expected source value
    rem_p.write_text(good_rem.replace("320.00", "N/A"), encoding="utf-8")
    vd_no_exp = model_check.verify_done(
        workspace_dir=ws, ticker="PDD", research_dir=rdir, expected_run_id="run-r5-pm", expected_workflow="company-model"
    )
    assert vd_no_exp["ok"] is False
    assert any("missing source value" in e for e in vd_no_exp["errors"])


@pytest.mark.asyncio
async def test_p1_r5_item4_bare_year_prose_not_fy_extraction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R5 Item 4: Bare year ('2025' or '2025年') or quarter/cumulative prose lines must NEVER
    be extracted as FY annual facts -> MISSING_EVIDENCE; explicit full-year prose ('2025年全年',
    'FY2025') still extracts accurately."""
    from src.dalton.tools.model_audit_tools import run_check_model_numbers

    monkeypatch.setenv("DALTON_PROFILE", "core")
    ws = tmp_path / "ws_r5_4"
    rdir = ws / "research" / "2026-11-29-model-PDD"
    dump = rdir / "model_dump"
    dump.mkdir(parents=True, exist_ok=True)
    uploads = ws / "work" / "uploads"
    uploads.mkdir(parents=True, exist_ok=True)

    cand = ws / "model" / "PDD-model-v01.xlsx"
    cand.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws_m = wb.active
    ws_m.title = "Model - PDD"
    ws_m["A1"] = "RMB MM (GAAP)"
    # Use raw bare-year header "2025" to also verify period_raw cannot bypass FY check!
    ws_m["B1"], ws_m["C1"] = "2025", "Source"
    ws_m["A2"], ws_m["B2"], ws_m["C2"] = "Total Revenue", 50000.0, "< work/uploads/q3_zh.md"
    ws_m["A3"], ws_m["B3"], ws_m["C3"] = "Gross Profit", 30000.0, "< work/uploads/q3_en.md"
    ws_m["A4"], ws_m["B4"], ws_m["C4"] = "Operating Income", 15000.0, "< work/uploads/bare_zh.md"
    ws_m["A5"], ws_m["B5"], ws_m["C5"] = "Net Income", 10000.0, "< work/uploads/bare_en.md"
    ws_m["A6"], ws_m["B6"], ws_m["C6"] = "Cost of Revenue", 20000.0, "< work/uploads/fy_zh_explicit.md"
    wb.save(cand)

    # 1. Chinese quarterly sentence containing "2025年" -> MUST NOT extract as FY2025!
    (uploads / "q3_zh.md").write_text(
        "# 业绩快报（GAAP）\n2025年第三季度总收入为人民币 120 亿元。\n",
        encoding="utf-8",
    )
    # 2. English quarterly sentence containing "2025" -> MUST NOT extract as FY2025!
    (uploads / "q3_en.md").write_text(
        "# Earnings Release (GAAP)\n2025 Q3 Gross Profit was RMB 8000 million.\n",
        encoding="utf-8",
    )
    # 3. Bare "2025年" without full-year confirmation -> MUST yield MISSING_EVIDENCE!
    (uploads / "bare_zh.md").write_text(
        "# 公告（GAAP）\n2025年营业利润为人民币 50 亿元。\n",
        encoding="utf-8",
    )
    # 4. Bare "2025" without full-year confirmation -> MUST yield MISSING_EVIDENCE!
    (uploads / "bare_en.md").write_text(
        "# Update (GAAP)\nIn 2025, Net Income was RMB 3000 million.\n",
        encoding="utf-8",
    )
    # 5. Explicit full-year "2025年全年" -> extracts 200 亿元 = 20,000 RMB MM -> MATCH!
    (uploads / "fy_zh_explicit.md").write_text(
        "# 年报摘要（GAAP）\n2025年全年营业成本为人民币 200 亿元。\n",
        encoding="utf-8",
    )

    backend = _make_backend_autospec(ws)
    res = await run_check_model_numbers(
        model_path="model/PDD-model-v01.xlsx",
        ticker="PDD",
        research_dir="research/2026-11-29-model-PDD",
        backend=backend,
        sec_facts=[],
    )
    assert res["ok"] is True
    audit_doc = json.loads((dump / "model-audit.json").read_text(encoding="utf-8"))
    by_cell = {it["cell"]: it for it in audit_doc["items"]}
    assert by_cell["B2"]["verdict"] == "MISSING_EVIDENCE"
    assert by_cell["B3"]["verdict"] == "MISSING_EVIDENCE"
    assert by_cell["B4"]["verdict"] == "MISSING_EVIDENCE"
    assert by_cell["B5"]["verdict"] == "MISSING_EVIDENCE"
    assert by_cell["B6"]["verdict"] == "MATCH"
    assert res["counts"]["POSSIBLE_MISMATCH"] == 0


# --- P1a r6 (lead): explicit full-year wording and evidence-number matching -------------------------

import pytest as _pytest_r6  # noqa: E402

from src.dalton.tools import model_audit_tools as _mat_r6  # noqa: E402


@_pytest_r6.mark.parametrize(
    ("text", "expected"),
    [
        ("For the year ended December 31, 2025, revenue was $100 million.", True),
        ("Fiscal year ended Dec. 31, 2025 net income", True),
        ("2025年全年累计实现营业收入100亿元", True),
        ("截至2025年12月31日止年度，收入100亿元", True),
        ("FY2025 revenue 100", True),
        ("2025年累计营收100", False),
        ("2025 revenue 100", False),
        ("Three months ended December 31, 2025 revenue 30", False),
        ("Year ended December 31, 2024, compared with 2025", False),
        ("2025年第三季度营收30", False),
    ],
)
def test_r6_fy_period_matching(text, expected):
    assert _mat_r6._period_matches_text("FY2025", "FY2025", text) is expected


@_pytest_r6.mark.parametrize(
    ("quote", "value", "expected"),
    [
        ("Report dated December 31, 2025", 31, False),
        ("Accession 0000320193-25-000031", 31, False),
        ("截至2025年12月31日", 31, False),
        ("流动负债 120 亿元", -120, False),
        ("负责人确认收入 120", -120, False),
        ("净亏损120亿元", -120, True),
        ("营业利润为负120亿元", -120, True),
        ("Net loss of 120 million", -120, True),
        ("Operating loss (120)", -120, True),
        ("Segment revenue was 31 million", 31, True),
        ("Revenue of 1,234.5 million", 1234.5, True),
    ],
)
def test_r6_quote_contains_value_ignores_dates_and_loose_negative_words(quote, value, expected):
    assert _mat_r6._quote_contains_value(quote, value) is expected


@_pytest_r6.mark.parametrize(
    ("text", "expected"),
    [
        ("Fiscal year ended December 31, 2025 fourth-quarter revenue was 30", False),
        ("Fiscal year ended December 31, 2025; quarter ended December 31, 2025 revenue 30", False),
        ("Fiscal year ended December 31, 2025 second-half revenue 50", False),
        ("2025年全年经营计划执行情况：截至2025年6月30日，年初至今营业收入为人民币30亿元", False),
        ("2025年全年累计实现营业收入100亿元", True),
    ],
)
def test_r6c_fy_rejects_shorter_periods_on_same_line(text, expected):
    assert _mat_r6._period_matches_text("FY2025", "FY2025", text) is expected


@_pytest_r6.mark.parametrize(
    ("quote", "value", "expected"),
    [
        ("营业利润为负120亿元", 120, False),
        ("截至2025-12-31", 31, False),
        ("截至2025/12/31", 31, False),
        ("As of December 31,2025", 31, False),
    ],
)
def test_r6c_quote_sign_and_more_date_forms(quote, value, expected):
    assert _mat_r6._quote_contains_value(quote, value) is expected


def test_r6c_signed_number_extraction_reads_adjacent_fu_as_negative():
    assert _mat_r6._extract_signed_numbers("营业利润为负120亿元") == [-120.0]


@_pytest_r6.mark.parametrize(
    ("text", "expected"),
    [
        ("Revenue for the quarter and year ended December 31, 2025 was 30", False),
        ("Revenue for the three and twelve months ended December 31, 2025 was 30", False),
        ("Revenue for the years ended December 31, 2025 was 100", True),
    ],
)
def test_r6d_fy_split_quarter_wording_and_plural_years(text, expected):
    assert _mat_r6._period_matches_text("FY2025", "FY2025", text) is expected


@_pytest_r6.mark.parametrize(
    ("text", "expected"),
    [
        ("For the year ended December 31, 2025, total revenue was $100 million, based on figures reported quarterly.", True),
        ("截至2025年12月31日止年度，累计实现营业收入100亿元", True),
        ("截至2025年12月31日止年度计划；截至2025年6月30日累计营收30亿元", False),
    ],
)
def test_final_fy_quarterly_frequency_and_qualified_cumulative(text, expected):
    assert _mat_r6._period_matches_text("FY2025", "FY2025", text) is expected


def test_final_date_strip_keeps_market_numbers():
    assert _mat_r6._quote_contains_value("domestic market 12025 million RMB", 12025) is True
    assert _mat_r6._quote_contains_value("As of March 31, 2025", 31) is False
    assert _mat_r6._quote_contains_value("As of 31st December 2025", 31) is False


@_pytest_r6.mark.parametrize(
    ("text", "expected"),
    [
        ("Average quarterly total revenue in FY2025 was USD 100 million.", False),
        ("FY2025 quarterly revenue was 25", False),
        ("For the year ended December 31, 2025, total revenue was $100 million, based on figures reported quarterly.", True),
        ("截至2025年12月31日止年度业绩公告：截止2025年6月30日累计实现营业收入30亿元", False),
    ],
)
def test_confirm_fy_quarterly_metric_and_second_cutoff(text, expected):
    assert _mat_r6._period_matches_text("FY2025", "FY2025", text) is expected


def test_confirm_month_abbreviation_ticker_not_stripped():
    assert _mat_r6._quote_contains_value("MAR 12025 million USD", 12025) is True


@_pytest_r6.mark.parametrize(
    ("text", "expected"),
    [
        ("截至2025年12月31日止年度，累计至2025年6月30日实现营业收入30亿元。", False),
        ("截至2025年12月31日止年度，1-9月累计实现营业收入30亿元。", False),
        ("截至2025年12月31日止年度，累计实现营业收入100亿元", True),
    ],
)
def test_confirm_qualified_cumulative_needs_single_full_date(text, expected):
    assert _mat_r6._period_matches_text("FY2025", "FY2025", text) is expected
