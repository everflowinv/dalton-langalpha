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


def _make_backend_autospec(
    root: Path,
    *,
    write_ok: bool = True,
    use_upload_only: bool = False,
) -> Any:
    """Build an autospec of the REAL ``SandboxBackend`` interface (no fabricated methods)."""
    from deepagents.backends.protocol import FileDownloadResponse, FileUploadResponse
    from ptc_agent.agent.backends.sandbox import SandboxBackend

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
            "currency": "RMB",
            "accounting_basis": "gaap",
            "source": "dalton_sec",
            "citation": "SEC 6-K 3Q26 (in thousands)",
        },
        {
            "metric": "Net Income",
            "period": "9M2026",
            "value": 300.0,
            "unit_scale": 1e6,
            "currency": "RMB",
            "accounting_basis": "gaap",
            "source": "dalton_sec",
            "citation": "SEC 6-K 9M2026",
        },
        {
            "metric": "Net Income",
            "period": "6M2026",
            "value": 180.0,
            "unit_scale": 1e6,
            "currency": "RMB",
            "accounting_basis": "gaap",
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

    def _write_audit_pair(sha: str, pass_cnt: int, fail_cnt: int, miss_cnt: int, items: list[dict[str, Any]]) -> None:
        dump_a = rdir_a / "model_dump"
        dump_a.mkdir(parents=True, exist_ok=True)
        (dump_a / "model-audit.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "ticker": "PDD",
                    "model_path": "model/PDD-model-v01.xlsx",
                    "model_sha256": sha,
                    "counts": {"PASS": pass_cnt, "FAIL": fail_cnt, "MISSING_EVIDENCE": miss_cnt},
                    "items": items,
                }
            ),
            encoding="utf-8",
        )
        (dump_a / "model-audit.md").write_text(
            f"# Audit\n- **model_sha256**：`{sha}`\n- **核验汇总**：PASS = `{pass_cnt}` | FAIL = `{fail_cnt}` | MISSING_EVIDENCE = `{miss_cnt}`\n",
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
                    {"sheet": "Model - PDD", "cell": "F2", "period": "3Q26", "label": "Total Revenue", "verdict": "FAIL", "reason": "单位抄错"},
                    {"sheet": "Model - PDD", "cell": "F4", "period": "3Q26", "label": "Net Income", "verdict": "FAIL", "reason": "差分算错"},
                    {"sheet": "Model - PDD", "cell": "F3", "period": "3Q26", "label": "Operating Income", "verdict": "MISSING_EVIDENCE", "reason": "未披露"},
                ],
            )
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
        f"# Model Audit\n- **model_sha256**：`{sha_v01}`\n- **核验汇总**：PASS = `2` | FAIL = `0` | MISSING_EVIDENCE = `0`\n",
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
        f"# Model Audit\n- **model_sha256**：`{sha_v02}`\n- **核验汇总**：PASS = `2` | FAIL = `0` | MISSING_EVIDENCE = `0`\n",
        encoding="utf-8",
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
    from ptc_agent.agent.backends.sandbox import SandboxBackend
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
    ws_m["A1"] = "RMB MM"
    ws_m["E1"] = "FY2024"
    ws_m["F1"] = "FY2025"
    ws_m["G1"] = "3Q25"
    ws_m["H1"] = "Notes"

    # Row 2: Total Revenue (FY2024 has STALE pre-restatement 800; FY2025 wrongly copied comparative 850 instead of 1000)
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
    ws_m["H4"] = "< 累计拆单季 Q3=9M-H1"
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

    # (1) Comparative check: FY2025 (F2=850) must NOT match 2024 comparative 850 -> FAIL against true FY2025=1000
    assert by_cell["F2"]["verdict"] == "FAIL"
    assert by_cell["F2"]["expected_value"] == pytest.approx(1000.0)

    # (2) Restatement check: FY2024 (E2=800 stale) must NOT falsely PASS on superseded 2025-02-20 filing -> FAIL against restated 850
    assert by_cell["E2"]["verdict"] == "FAIL"
    assert by_cell["E2"]["expected_value"] == pytest.approx(850.0)

    # (3) Multi-currency check: E3 matches CNY 200 -> PASS; F3 has only USD 300 in SEC -> MISSING_EVIDENCE (not PASS!)
    assert by_cell["E3"]["verdict"] == "PASS"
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
        json.dumps({"model_sha256": s1, "counts": {"PASS": 2, "FAIL": 0, "MISSING_EVIDENCE": 0}, "items": []}),
        encoding="utf-8",
    )
    (dump1 / "model-audit.md").write_text(
        f"# Audit\n- **model_sha256**：`{s1}`\n- **核验汇总**：PASS = `2` | FAIL = `0` | MISSING_EVIDENCE = `0`\n",
        encoding="utf-8",
    )
    u1 = model_check.update_p1_ledger(
        workspace_dir=ws1, ticker="PDD", research_dir=rdir1, candidate_path=v1,
        enabled_stages=["check", "consensus", "audit"], run_id="run-chain-1",
    )
    assert u1["failed_stages"] == []
    assert u1["audit_counts"] == {"PASS": 2, "FAIL": 0, "MISSING_EVIDENCE": 0}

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
        json.dumps({"model_sha256": bs1, "counts": {"PASS": 2, "FAIL": 0, "MISSING_EVIDENCE": 0}, "items": []}),
        encoding="utf-8",
    )
    (dump2 / "model-audit.md").write_text(
        f"# Audit\n- **model_sha256**：`{bs1}`\n- **核验汇总**：PASS = `2` | FAIL = `0` | MISSING_EVIDENCE = `0`\n",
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
        "counts": {"PASS": 2, "FAIL": 0, "MISSING_EVIDENCE": 0},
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
    from ptc_agent.agent.subagents.definition import SubagentDefinition
    from ptc_agent.agent.subagents.merge import ResolvedSubagents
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
    from ptc_agent.agent.subagents.compiler import SubagentCompiler
    from ptc_agent.agent.subagents.merge import BaseSubagent, merge_subagents, plugin_definition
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


@pytest.mark.asyncio
async def test_p1_r2_item7_paid_model_skipped_and_single_switch_shared_between_predispatch_and_runtime(
    tmp_path: Path,
) -> None:
    """Item 7:
    (1) Paid model in mw.fallback_models is rejected by $0 subscription-pool gate; only $0 pool model is chosen;
    (2) When pre-dispatch already switched once (task.quota_fallback_used=True) and the switched child
        hits quota exhaustion again at runtime, WorkflowDriver MUST NOT perform a second model switch."""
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
    from src.config.models import WorkflowOrchestrationConfig
    from src.dalton.llm.subagent_quota_fallback import resolve_subagent_quota_fallback
    from src.dalton.llm.unattended_fallback import (
        FallbackAdmissionResult,
        SubscriptionAvailability,
    )

    paid_client = SimpleNamespace(metadata={"manifest_model": "claude-opus-4-paid-api"})
    pool_client = SimpleNamespace(metadata={"manifest_model": "gpt-6.2-sol-oauth"})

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
            "ptc_agent.agent.middleware.model_resilience.check_oauth_quota_cooldown",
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
    with patch("src.dalton.settings.is_dalton_enabled", autospec=True, return_value=True):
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
        json.dumps({"touched_cells": {"Model - PDD": ["F2"]}}), encoding="utf-8"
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
    assert res["counts"]["PASS"] == 1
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
        json.dumps({"model_sha256": sha, "counts": {"PASS": 2, "FAIL": 0, "MISSING_EVIDENCE": 0}, "items": []}),
        encoding="utf-8",
    )
    # Tampered model-audit.md claims FAIL = 1 while JSON says FAIL = 0!
    (dump / "model-audit.md").write_text(
        f"# Audit\n- **model_sha256**：`{sha}`\n- **核验汇总**：PASS = `2` | FAIL = `1` | MISSING_EVIDENCE = `0`\n",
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
    from ptc_agent.agent.middleware.background_subagent.workflow.driver import (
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
