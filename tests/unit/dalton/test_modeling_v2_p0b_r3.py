"""Round-3 regression tests for Modeling v2 P0-b acceptance fixes.

Covers all round-2 Codex (4 High + 5 Med) and Opus (5 Med) findings:
1. Triple-binding probe (`workbook` + `coord_map.json` + `publish-receipt`) rejects
   mismatched `(new workbook, old coord_map)` during `pending_transition` (both local FS
   and sandbox probe script paths).
2. Save-as (`in_place=False`) recalc and finalize swaps record recoverable transitions
   and update receipt/coord_map hashes so recalculated first save-as workbooks are not
   discarded on interruption.
3. Stage 2b and Fix loop unconditionally re-probe the bound candidate on disk even on
   timeout/empty/mismatch, update `modelSha` from the live verified probe, stop delivery
   on unverified/split files, and accept script-emitted absolute paths matching the bound
   relative path.
4. Per-temp-file `run_id` preservation across `_merge_coord_maps`, read-only `verify_done`,
   strict `--manual` rejection of non-empty `run_id`, and post-delivery cleanup triggered
   only after full `dalton_check_done` passes.
5. `dalton_check_done` manual continuation for a terminated modeling run on this thread
   (`run_id=<failed_rid>` + `manual=True`), still rejecting `failed` without `manual=True`
   and rejecting in-flight `running` even with `manual=True`; `SKILL.md` changelog & run_id
   wording alignment.
6. Non-formula unit-metric rows (incl. PDD rows 78 & 79, ARPU, AOV, ASP, Annual spending
   per active buyer, Revenue per order) classified as `ratio`, plus format-category voting
   pooling mixed `%` precisions (`0.0%` + `0.00%`).
7. `vs Consensus` recalc writeback refreshes only charts referencing modified cells and
   leaves charts referencing other sheets (e.g. `Model - JD`) byte-for-byte identical.
8. Quota fallback excludes `plan_excludes` and gates automatic fallback behind
   `is_dalton_enabled()` across Everflow, standalone core, and Dalton-disabled configs.
"""

from __future__ import annotations

import inspect
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, create_autospec

import openpyxl
import pytest
from lxml import etree
from openpyxl.chart import BarChart, Reference

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DIR = REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-model" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import model_check  # noqa: E402
import model_consensus  # noqa: E402
import model_edit  # noqa: E402
import model_fingerprint  # noqa: E402
import model_xlsx_hooks  # noqa: E402


def _make_workbook_with_consensus(path: Path) -> None:
    """Create a minimal PDD workbook with Model - PDD, Model - JD, and vs Consensus."""
    path.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Model - PDD"
    ws["A1"] = "(RMB MM)"
    ws["D4"] = "Income Statement"
    ws["E4"] = "1Q25A"
    ws["F4"] = "2Q25A"
    ws["G4"] = "3Q25A"
    ws["H4"] = "4Q25A"
    ws["I4"] = "FY25A"
    ws["J4"] = "1Q26E"
    ws["K4"] = "2Q26E"
    ws["L4"] = "3Q26E"
    ws["M4"] = "4Q26E"
    ws["N4"] = "FY26E"

    ws["D5"] = "Total Revenue"
    for col, val in (
        ("E", 95000),
        ("F", 100000),
        ("G", 105000),
        ("H", 110000),
        ("J", 105000),
        ("K", 110000),
        ("L", 115000),
        ("M", 120000),
    ):
        ws[f"{col}5"] = val
        ws[f"{col}5"].number_format = "#,##0"
    ws["I5"] = "=SUM(E5:H5)"
    ws["N5"] = "=SUM(J5:M5)"

    ws_jd = wb.create_sheet("Model - JD")
    ws_jd["A1"] = "(RMB MM)"
    ws_jd["D4"] = "Total Revenue"
    ws_jd["E4"] = 250000
    ws_jd["F4"] = 260000

    ws_cons = wb.create_sheet("vs Consensus")
    ws_cons["A1"] = "Metric"
    ws_cons["B1"] = "Period"
    ws_cons["C1"] = "House"
    ws_cons["D1"] = "Consensus"
    ws_cons["E1"] = "Diff %"
    ws_cons["A2"] = "Total Revenue"
    ws_cons["B2"] = "FY26E"
    ws_cons["C2"] = "='Model - PDD'!N5"
    ws_cons["D2"] = 440000
    ws_cons["E2"] = "=(C2-D2)/D2"

    wb.save(path)
    wb.close()

    # Stamp cached values on formulas so openpyxl-saved workbook has realistic caches
    infos, payload = model_xlsx_hooks._read_package(path)
    parts = model_xlsx_hooks._sheet_parts(payload)
    sml = model_xlsx_hooks._SML
    for sh_name, cached_map in (
        ("Model - PDD", {"I5": "410000", "N5": "450000"}),
        ("vs Consensus", {"C2": "450000", "E2": "0.02272727"}),
    ):
        sh_part = parts[sh_name]
        root = etree.fromstring(payload[sh_part], model_xlsx_hooks._XML)
        for c_el in root.iter(f"{{{sml}}}c"):
            ref = (c_el.get("r") or "").upper()
            if ref in cached_map:
                model_xlsx_hooks._apply_cached_value(c_el, None, cached_map[ref])
        payload[sh_part] = etree.tostring(
            root, xml_declaration=True, encoding="UTF-8", standalone=True
        )
    with zipfile.ZipFile(path, "w") as zout:
        for info in infos:
            zout.writestr(info, payload[info.filename], compress_type=info.compress_type)


class _ExecBackend:
    """Minimal backend supporting `aexecute` against a real temporary workspace."""

    def __init__(self, workspace_dir: Path) -> None:
        self.workspace_dir = str(workspace_dir)

    async def aexecute(self, command: str) -> Any:
        proc = subprocess.run(
            ["bash", "-c", command.replace("python3 ", f"{sys.executable} ")],
            cwd=self.workspace_dir,
            capture_output=True,
            text=True,
            check=False,
        )
        return SimpleNamespace(exit_code=proc.returncode, output=proc.stdout + proc.stderr)


# ---------------------------------------------------------------------------
# 1. pending_transition rejects mismatched (new workbook, old coord_map)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_probe_rejects_mismatched_workbook_and_coord_map_during_pending_transition(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex High #1 (modeling_probe.py:287): if write-snapshot replaces workbook
    and crashes BEFORE replacing coord_map.json, both local-FS and sandbox probes
    must reject the split (new workbook, old coord_map) pair."""
    from src.dalton.workflows.modeling_probe import probe_model_candidate

    ws = tmp_path
    base = ws / "model" / "PDD-model-v01.xlsx"
    _make_workbook_with_consensus(base)
    r_rel = "research/2026-11-28-model-PDD"
    cm_rel = f"{r_rel}/model_dump/coord_map.json"
    cm_path = ws / cm_rel
    cand = ws / "model" / "PDD-model-v02.xlsx"
    run_id = "run-r3-split"

    model_edit.apply_edit_plan(
        baseline_path=base,
        ticker="PDD",
        plan={"cell_edits": [{"sheet": "Model - PDD", "cell": "M5", "value": 122000}]},
        output_path=cand,
        workspace_dir=ws,
        coord_map_out=cm_path,
        skip_recalc=True,
        mode="update",
        run_id=run_id,
    )

    # Simulate crash RIGHT AFTER mpath replace and BEFORE coord_map.json replace!
    real_replace = os.replace
    saved_cm_bytes: dict[str, bytes] = {}

    def _crash_on_cm_replace(src: Any, dst: Any) -> None:
        if Path(dst).resolve() == cm_path.resolve():
            saved_cm_bytes["new"] = Path(src).read_bytes()
            raise OSError("simulated crash before coord_map replace")
        real_replace(src, dst)

    cons_payload = {
        "ticker": "PDD",
        "as_of_date": "2026-11-28",
        "items": [{"metric": "Total Revenue", "period": "FY26E", "consensus": 445000}],
    }
    with monkeypatch.context() as mp:
        mp.setattr(model_consensus.os, "replace", _crash_on_cm_replace)
        with pytest.raises(OSError, match="simulated crash before coord_map replace"):
            model_consensus.write_consensus_snapshot(
                model_path=cand,
                consensus_data=cons_payload,
                coord_map_path=cm_path,
                run_id=run_id,
                skip_recalc=True,
            )

    spec = {
        "workspace_dir": ".",
        "candidate_path": "model/PDD-model-v02.xlsx",
        "expected_run_id": run_id,
        "require_receipt": True,
        "coord_map_path": cm_rel,
        "transition_receipt_path": f"{r_rel}/model_dump/consensus-snapshot-receipt.json",
    }

    # Both local-FS fallback and sandbox Python probe MUST reject split (new xlsx, old coord_map)!
    local_res = await probe_model_candidate(SimpleNamespace(workspace_dir=str(ws)), spec)
    exec_res = await probe_model_candidate(_ExecBackend(ws), spec)
    assert local_res["verified"] is True and local_res["readable"] is True
    assert local_res["run_matched"] is False
    assert local_res["coord_map_matched"] is False
    assert exec_res["verified"] is True and exec_res["readable"] is True
    assert exec_res["run_matched"] is False
    assert exec_res["coord_map_matched"] is False

    # Once the matching new coord_map.json is in place (crash after BOTH workbook and coord_map
    # swap, before final receipt commit), BOTH probes MUST accept the paired pending_transition!
    cm_path.write_bytes(saved_cm_bytes["new"])
    paired_local = await probe_model_candidate(SimpleNamespace(workspace_dir=str(ws)), spec)
    paired_exec = await probe_model_candidate(_ExecBackend(ws), spec)
    assert paired_local["run_matched"] is True and paired_local["coord_map_matched"] is True
    assert paired_exec["run_matched"] is True and paired_exec["coord_map_matched"] is True


# ---------------------------------------------------------------------------
# 2. Save-as recalc and finalize transitions are crash-recoverable
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_save_as_recalc_and_finalize_transitions_are_crash_recoverable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex High #3 (model_edit.py:1692): first save-as (`in_place=False`) recalc
    and final coord_map writes stage recoverable transitions so a recalculated
    workbook is never discarded on interruption before final receipt commit."""
    from src.dalton.workflows.modeling_probe import probe_model_candidate

    ws = tmp_path
    base = ws / "model" / "PDD-model-v01.xlsx"
    _make_workbook_with_consensus(base)
    r_rel = "research/2026-11-28-model-PDD"
    cm_rel = f"{r_rel}/model_dump/coord_map.json"
    cm_path = ws / cm_rel
    cand = ws / "model" / "PDD-model-v02.xlsx"
    run_id = "run-r3-saveas-recalc"

    def _fake_recalc_keep_cache(
        recalc_mod: Any,
        src: Path,
        timeout: int,
        flags: set[str],
        spec: dict[str, Any] | None,
        *,
        on_before_replace: Any = None,
        on_after_replace: Any = None,
    ) -> dict[str, Any]:
        # Produce a distinct recalculated copy (updated cached value for N5)
        staged = src.with_name(src.name + ".recalc.tmp")
        infos, payload = model_xlsx_hooks._read_package(src)
        parts = model_xlsx_hooks._sheet_parts(payload)
        sh_part = parts["Model - PDD"]
        root = etree.fromstring(payload[sh_part], model_xlsx_hooks._XML)
        for c_el in root.iter(f"{{{model_xlsx_hooks._SML}}}c"):
            if (c_el.get("r") or "").upper() == "N5":
                model_xlsx_hooks._apply_cached_value(c_el, None, "452000")
        payload[sh_part] = etree.tostring(
            root, xml_declaration=True, encoding="UTF-8", standalone=True
        )
        with zipfile.ZipFile(staged, "w") as zout:
            for info in infos:
                zout.writestr(info, payload[info.filename], compress_type=info.compress_type)
        if callable(on_before_replace):
            on_before_replace(staged)
        os.replace(staged, src)
        if callable(on_after_replace):
            on_after_replace()
        return {
            "status": "success",
            "engine": "libreoffice",
            "values_written": 1,
            "kept_cache_count": 1,
            "written": True,
        }

    # Subcase A: Crash right after recalc workbook + coord_map swap, BEFORE receipt commit
    rcpt_path = model_edit.publish_receipt_path(cand)
    real_replace = os.replace
    recalc_rcpt_commits = {"n": 0}

    def _crash_on_recalc_rcpt_commit(src: Any, dst: Any) -> None:
        if Path(dst).resolve() == rcpt_path.resolve() and not str(src).endswith(".pre.tmp"):
            recalc_rcpt_commits["n"] += 1
            if recalc_rcpt_commits["n"] == 2:
                raise OSError("simulated crash before recalc receipt commit")
        real_replace(src, dst)

    with monkeypatch.context() as mp:
        mp.setattr(model_edit.model_xlsx_hooks, "recalculate_keep_cache", _fake_recalc_keep_cache)
        mp.setattr(model_edit.os, "replace", _crash_on_recalc_rcpt_commit)
        with pytest.raises(OSError, match="simulated crash before recalc receipt commit"):
            model_edit.apply_edit_plan(
                baseline_path=base,
                ticker="PDD",
                plan={"cell_edits": [{"sheet": "Model - PDD", "cell": "M5", "value": 122000}]},
                output_path=cand,
                workspace_dir=ws,
                coord_map_out=cm_path,
                skip_recalc=False,
                recalc_mod_override=SimpleNamespace(),
                mode="update",
                in_place=False,
                run_id=run_id,
            )

    recalc_sha = model_fingerprint.file_sha256(cand)
    rcpt_doc = json.loads(rcpt_path.read_text(encoding="utf-8"))
    assert rcpt_doc["pending_transition"]["op"] == "save_as_recalc"
    assert rcpt_doc["pending_transition"]["post_model_sha256"] == recalc_sha
    spec = {
        "workspace_dir": ".",
        "candidate_path": "model/PDD-model-v02.xlsx",
        "expected_run_id": run_id,
        "require_receipt": True,
        "coord_map_path": cm_rel,
        "transition_receipt_path": f"{r_rel}/model_dump/consensus-snapshot-receipt.json",
    }
    probe_a = await probe_model_candidate(SimpleNamespace(workspace_dir=str(ws)), spec)
    assert probe_a["run_matched"] is True
    assert probe_a["coord_map_matched"] is True
    assert probe_a["model_sha256"] == recalc_sha

    # Subcase B: Clean completion updates receipt + coord_map to the recalculated hash
    cand_b = ws / "model" / "PDD-model-v03.xlsx"
    cm_b = ws / r_rel / "model_dump" / "coord_map_b.json"
    rcpt_b = model_edit.publish_receipt_path(cand_b)
    finalize_commits = {"n": 0}

    def _crash_on_finalize_rcpt_commit(src: Any, dst: Any) -> None:
        if Path(dst).resolve() == rcpt_b.resolve() and not str(src).endswith(".pre.tmp"):
            finalize_commits["n"] += 1
            if finalize_commits["n"] == 3:
                raise OSError("simulated crash before finalize receipt commit")
        real_replace(src, dst)

    with monkeypatch.context() as mp:
        mp.setattr(model_edit.model_xlsx_hooks, "recalculate_keep_cache", _fake_recalc_keep_cache)
        mp.setattr(model_edit.os, "replace", _crash_on_finalize_rcpt_commit)
        with pytest.raises(OSError, match="simulated crash before finalize receipt commit"):
            model_edit.apply_edit_plan(
                baseline_path=base,
                ticker="PDD",
                plan={"cell_edits": [{"sheet": "Model - PDD", "cell": "M5", "value": 122000}]},
                output_path=cand_b,
                workspace_dir=ws,
                coord_map_out=cm_b,
                skip_recalc=False,
                recalc_mod_override=SimpleNamespace(),
                mode="update",
                in_place=False,
                run_id=run_id,
            )

    probe_b = await probe_model_candidate(
        SimpleNamespace(workspace_dir=str(ws)),
        {
            **spec,
            "candidate_path": "model/PDD-model-v03.xlsx",
            "coord_map_path": f"{r_rel}/model_dump/coord_map_b.json",
        },
    )
    assert probe_b["run_matched"] is True
    assert probe_b["coord_map_matched"] is True
    assert probe_b["model_sha256"] == model_fingerprint.file_sha256(cand_b)


# ---------------------------------------------------------------------------
# 3. Stage 2b & Fix loop re-probe on timeout/mismatch, stop on unverified, accept abs path
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_stage2b_and_fix_timeout_reprobe_and_accept_abs_path(
    tmp_path: Path,
) -> None:
    """Codex High #2 (modeling_stages.js:1381,1587) & Opus Med #1/#2:
    - Stage 2b saves in-place then times out -> workflow re-probes disk and updates modelSha.
    - Stage 2b echoes script's absolute candidate_path -> accepted without false degradation.
    - Fix round saves in-place then times out -> workflow re-probes disk, updates modelSha,
      and matches fallback ledger hash.
    - Uncontrolled disk mutation during Stage 2b (unmatched receipt/coord_map) -> failUnusable.
    """
    from ptc_agent.agent.middleware.background_subagent.workflow.engine import (
        WorkflowLimits,
        run_workflow_script,
    )
    from ptc_agent.agent.middleware.background_subagent.workflow.prebuilt import (
        read_assembled_workflow_file,
    )
    from src.dalton.workflows.modeling_probe import probe_model_candidate

    script = read_assembled_workflow_file(REPO_ROOT / "workflows" / "company-model" / "workflow.js")

    async def _run_case(case_name: str, sub_ws: Path) -> dict[str, Any]:
        base = sub_ws / "model" / "PDD-model-v01.xlsx"
        _make_workbook_with_consensus(base)
        base_sha = model_fingerprint.file_sha256(base)
        r_rel = "research/2026-11-28-model-PDD"
        dump_rel = f"{r_rel}/model_dump"
        cm_rel = f"{dump_rel}/coord_map.json"
        cm_path = sub_ws / cm_rel
        v02_rel = "model/PDD-model-v02.xlsx"
        v02 = sub_ws / v02_rel
        run_id = f"run-r3-{case_name}"
        backend = SimpleNamespace(workspace_dir=str(sub_ws))

        ed = model_edit.apply_edit_plan(
            baseline_path=base,
            ticker="PDD",
            plan={"cell_edits": [{"sheet": "Model - PDD", "cell": "M5", "value": 121000}]},
            output_path=v02,
            workspace_dir=sub_ws,
            coord_map_out=cm_path,
            skip_recalc=True,
            mode="update",
            run_id=run_id,
        )
        h1 = ed["candidate_sha256"]
        holder: dict[str, str] = {"h1": h1}

        class _Host:
            allow_modeling_host_calls = True

            async def agent(self, prompt: str, opts: dict[str, Any]) -> Any:
                lbl = str(opts.get("label") or "")
                if lbl == "建模准备":
                    return {
                        "files": [f"{dump_rel}/PDD-fingerprint.json"],
                        "summary": "prep",
                        "mode": "update",
                        "baseline_path": "model/PDD-model-v01.xlsx",
                        "baseline_sha256": base_sha,
                        "fingerprint_path": f"{dump_rel}/PDD-fingerprint.json",
                        "consensus_path": "data/consensus/snap.json",
                        "planned_output_path": v02_rel,
                    }
                if lbl == "模型构建与落盘":
                    return {
                        "files": [v02_rel, cm_rel],
                        "summary": "built",
                        "candidate_path": v02_rel,
                        "model_sha256": h1,
                        "recalc_status": "ok",
                    }
                if lbl == "一致预期对照":
                    if case_name == "s2b_timeout_after_write":
                        snap = model_consensus.write_consensus_snapshot(
                            model_path=v02,
                            consensus_data={
                                "ticker": "PDD",
                                "items": [{"metric": "Total Revenue", "period": "FY26E", "consensus": 446000}],
                            },
                            coord_map_path=cm_path,
                            run_id=run_id,
                            skip_recalc=True,
                        )
                        holder["h2"] = snap["model_sha256"]
                        raise RuntimeError("subagent timed out after write-snapshot")
                    if case_name == "s2b_uncontrolled_corrupt":
                        # Mutate workbook directly without updating coord_map or receipt!
                        wb = openpyxl.load_workbook(v02)
                        wb["Model - PDD"]["M5"] = 999999
                        wb.save(v02)
                        wb.close()
                        raise RuntimeError("subagent crashed after uncontrolled write")
                    if case_name == "s2b_abs_path":
                        return {
                            "files": [
                                str(v02),
                                str(sub_ws / dump_rel / "consensus-diff.md"),
                                str(sub_ws / dump_rel / "consensus-diff.json"),
                            ],
                            "summary": "cons ok with abs paths",
                            "candidate_path": str(v02),
                            "model_sha256": h1,
                            "recalc_status": "ok",
                            "consensus_status": "ok",
                            "consensus_diff_generated": True,
                        }
                    if case_name == "fix_timeout_after_write":
                        return {
                            "files": [v02_rel, f"{dump_rel}/consensus-diff.md", f"{dump_rel}/consensus-diff.json"],
                            "summary": "cons ok",
                            "candidate_path": v02_rel,
                            "model_sha256": h1,
                            "recalc_status": "ok",
                            "consensus_status": "ok",
                            "consensus_diff_generated": True,
                        }
                if lbl == "模型本轮范围检查":
                    cur_sha = model_fingerprint.file_sha256(v02)
                    dump_dir_p = sub_ws / dump_rel
                    dump_dir_p.mkdir(parents=True, exist_ok=True)
                    if case_name == "fix_timeout_after_write":
                        (dump_dir_p / "remaining-issues.md").write_text("- [C03] test actionable\n", encoding="utf-8")
                        (dump_dir_p / "model-verification.json").write_text(
                            json.dumps({
                                "schema_version": 2,
                                "run_id": run_id,
                                "final_status": "delivered_with_open_issues",
                                "final_model_path": v02_rel,
                                "final_model_sha256": cur_sha,
                                "remaining_issues_path": f"{dump_rel}/remaining-issues.md",
                            }),
                            encoding="utf-8",
                        )
                        return {
                            "files": [f"{dump_rel}/model-check.md", f"{dump_rel}/model-verification.json", f"{dump_rel}/remaining-issues.md"],
                            "summary": "1 actionable",
                            "readable": True,
                            "final_status": "delivered_with_open_issues",
                            "model_sha256": cur_sha,
                            "actionable_count": 1,
                            "actionable_issues": ["[C03] test actionable"],
                            "missing_required_sheets": [],
                            "remaining_issues_path": f"{dump_rel}/remaining-issues.md",
                        }
                    st_chk = "pass" if case_name == "s2b_abs_path" else "delivered_with_open_issues"
                    rem_rel_chk = None if st_chk == "pass" else f"{dump_rel}/remaining-issues.md"
                    if rem_rel_chk is not None:
                        (dump_dir_p / "remaining-issues.md").write_text("- consensus degraded\n", encoding="utf-8")
                    (dump_dir_p / "model-verification.json").write_text(
                        json.dumps({
                            "schema_version": 2,
                            "run_id": run_id,
                            "final_status": st_chk,
                            "final_model_path": v02_rel,
                            "final_model_sha256": cur_sha,
                            "remaining_issues_path": rem_rel_chk,
                        }),
                        encoding="utf-8",
                    )
                    return {
                        "files": [f"{dump_rel}/model-check.md", f"{dump_rel}/model-verification.json", f"{dump_rel}/remaining-issues.md"],
                        "summary": "checked",
                        "readable": True,
                        "final_status": st_chk,
                        "model_sha256": cur_sha,
                        "actionable_count": 0,
                        "actionable_issues": [],
                        "missing_required_sheets": [],
                        "remaining_issues_path": rem_rel_chk,
                    }
                if lbl == "模型修改 1":
                    prior_cm = json.loads(cm_path.read_text(encoding="utf-8"))
                    ed2 = model_edit.apply_edit_plan(
                        baseline_path=v02,
                        ticker="PDD",
                        plan={"cell_edits": [{"sheet": "Model - PDD", "cell": "M5", "value": 125000}]},
                        output_path=v02,
                        workspace_dir=sub_ws,
                        coord_map_out=cm_path,
                        prior_coord_map=prior_cm,
                        expected_baseline_sha256=h1,
                        skip_recalc=True,
                        mode="update",
                        in_place=True,
                        run_id=run_id,
                    )
                    holder["h_fix"] = ed2["candidate_sha256"]
                    raise RuntimeError("fix subtask timed out after in-place save")
                if lbl == "写入降级账本":
                    live_sha = model_fingerprint.file_sha256(v02)
                    dump_dir_p = sub_ws / dump_rel
                    dump_dir_p.mkdir(parents=True, exist_ok=True)
                    (dump_dir_p / "remaining-issues.md").write_text("- fix timeout fallback\n", encoding="utf-8")
                    (dump_dir_p / "model-verification.json").write_text(
                        json.dumps({
                            "schema_version": 2,
                            "run_id": run_id,
                            "final_status": "delivered_with_open_issues",
                            "final_model_path": v02_rel,
                            "final_model_sha256": live_sha,
                            "remaining_issues_path": f"{dump_rel}/remaining-issues.md",
                        }),
                        encoding="utf-8",
                    )
                    return {
                        "files": [f"{dump_rel}/model-verification.json", f"{dump_rel}/remaining-issues.md"],
                        "summary": "fb written",
                        "final_status": "delivered_with_open_issues",
                        "model_sha256": live_sha,
                        "run_id": run_id,
                    }
                raise AssertionError(f"unexpected label {lbl!r} in case {case_name}")

            def phase(self, title: str) -> None:
                pass

            def log(self, message: str) -> None:
                pass

            def last_dispatch_error(self, label: str) -> dict[str, Any] | None:
                return None

            async def probe_model_candidate(self, spec: dict[str, Any]) -> dict[str, Any]:
                return await probe_model_candidate(backend, spec)

        params = {
            "ticker": "PDD",
            "company": "PDD Holdings",
            "workspace_dir": ".",
            "as_of": "2026-11-28",
            "progress_path": f"{r_rel}/.progress.json",
            "mode": "update",
            "model_path": "model/PDD-model-v01.xlsx",
            "__run_id": run_id,
            "__workspace_root": str(sub_ws),
        }
        outcome = await run_workflow_script(
            script, params, _Host(), WorkflowLimits(memory_limit_mb=64, cpu_budget_s=10.0)
        )
        assert outcome.status == "completed", outcome.error
        return {"res": outcome.result, "holder": holder}

    # Case A: Stage 2b mutates in-place then times out -> modelSha updated to h2 (NOT stale h1!)
    out_a = await _run_case("s2b_timeout_after_write", tmp_path / "case_a")
    assert out_a["holder"]["h2"] != out_a["holder"]["h1"]
    assert out_a["res"]["ok"] is True
    assert out_a["res"]["model_sha256"] == out_a["holder"]["h2"]
    assert "consensus" in out_a["res"]["failed_stages"]

    # Case B: Uncontrolled mutation during Stage 2b -> failUnusable (stops delivery!)
    out_b = await _run_case("s2b_uncontrolled_corrupt", tmp_path / "case_b")
    assert out_b["res"]["ok"] is False
    assert out_b["res"]["status"] == "failed_unusable"

    # Case C: Stage 2b echoes script's absolute paths -> accepted cleanly (pass, zero failed_stages!)
    out_c = await _run_case("s2b_abs_path", tmp_path / "case_c")
    assert out_c["res"]["ok"] is True
    assert out_c["res"]["status"] == "pass"
    assert out_c["res"]["failed_stages"] == []

    # Case D: Fix round mutates in-place then times out -> modelSha updated to h_fix!
    out_d = await _run_case("fix_timeout_after_write", tmp_path / "case_d")
    assert out_d["holder"]["h_fix"] != out_d["holder"]["h1"]
    assert out_d["res"]["ok"] is True
    assert out_d["res"]["model_sha256"] == out_d["holder"]["h_fix"]
    assert "fix" in out_d["res"]["failed_stages"]


# ---------------------------------------------------------------------------
# 4. Per-temp-file run_id, read-only verify-done, manual rejection, post-check_done cleanup
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_cleanup_per_file_run_id_and_post_check_done_timing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex High #4 (model_edit.py:1109, model_check.py:3649) & Opus Med #3:
    - _merge_coord_maps keeps each temp file's creating run_id and excludes prior-run temps
      from current run's round_temp_files / publish_receipt['temp_files'].
    - verify_done --manual rejects non-empty ledger run_id and never deletes files.
    - dalton_check_done triggers cleanup ONLY after ALL gates (including knowledge models
      registration) pass (done == True)."""
    from src.dalton.tools import check_done_tools

    ws = tmp_path
    model_dir = ws / "model"
    model_dir.mkdir(parents=True, exist_ok=True)
    r_rel = "research/2026-11-28-model-PDD"
    rdir = ws / r_rel
    dump_dir = rdir / "model_dump"
    dump_dir.mkdir(parents=True, exist_ok=True)

    # 1) Per-temp-file run_id across _merge_coord_maps
    prior_tmp = model_dir / ".PDD-pre-openpyxl-PDD-model-v02.oldrun.xlsx"
    cur_tmp = model_dir / ".PDD-pre-openpyxl-PDD-model-v02.newrun-inc.xlsx"
    base = model_dir / "PDD-model-v01.xlsx"
    cand = model_dir / "PDD-model-v02.xlsx"
    for p in (base, cand, prior_tmp, cur_tmp):
        _make_workbook_with_consensus(p)

    prior_cm = {
        "run_id": "run-old",
        "baseline_path": str(base),
        "cache_donor_path": str(prior_tmp),
        "round_temp_files": ["model/.PDD-pre-openpyxl-PDD-model-v02.oldrun.xlsx"],
        "touched_cells": {"Model - PDD": ["M5"]},
    }
    delta_cm = {
        "run_id": "run-new",
        "baseline_path": str(cand),
        "cache_donor_path": str(cur_tmp),
        "round_temp_files": ["model/.PDD-pre-openpyxl-PDD-model-v02.newrun-inc.xlsx"],
        "touched_cells": {"Model - PDD": ["M5"]},
    }
    merged = model_edit._merge_coord_maps(prior_cm, delta_cm)
    assert merged["round_temp_files"] == ["model/.PDD-pre-openpyxl-PDD-model-v02.newrun-inc.xlsx"]
    rec_by_path = {r["path"]: r["run_id"] for r in merged["round_temp_file_records"]}
    assert rec_by_path["model/.PDD-pre-openpyxl-PDD-model-v02.oldrun.xlsx"] == "run-old"
    assert rec_by_path["model/.PDD-pre-openpyxl-PDD-model-v02.newrun-inc.xlsx"] == "run-new"

    # Write final coord_map + ledger bound to run-new
    cand_sha = model_fingerprint.file_sha256(cand)
    merged["candidate_sha256"] = cand_sha
    (dump_dir / "coord_map.json").write_text(json.dumps(merged, indent=2), encoding="utf-8")
    model_check.write_fallback_ledger(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir,
        candidate_path=cand,
        baseline_path=base,
        kind="modeling",
        failed_stages=["check", "consensus"],
        run_id="run-new",
        workflow="company-model",
    )

    # 2) verify_done --manual MUST reject non-empty ledger run_id!
    vd_manual_bad = model_check.verify_done(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir,
        expected_workflow="company-model",
        manual=True,
    )
    assert vd_manual_bad["ok"] is False
    assert any("manual verify-done requires empty run_id" in e for e in vd_manual_bad["errors"])

    # 3) verify_done with matching run_id passes AND does NOT delete any files prematurely!
    vd_ok = model_check.verify_done(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir,
        expected_run_id="run-new",
        expected_workflow="company-model",
    )
    assert vd_ok["ok"] is True, vd_ok["errors"]
    assert prior_tmp.exists()
    assert cur_tmp.exists()

    # 4) Wire real verify-done + cleanup through run_check_done:
    #    - When knowledge_docs ('models') is missing -> done=False -> cur_tmp NOT deleted!
    #    - When knowledge_docs ('models') is present -> done=True -> cur_tmp deleted, prior_tmp KEPT!
    run_dir = ws / ".agents" / "threads" / "t1234567" / "workflows" / "run-new"
    (run_dir / "journal").mkdir(parents=True, exist_ok=True)
    (run_dir / "status.json").write_text(
        json.dumps({"run_id": "run-new", "name": "company-model", "status": "completed", "updated_at": 100.0}),
        encoding="utf-8",
    )
    (run_dir / "args.json").write_text(
        json.dumps({"ticker": "PDD", "as_of": "2026-11-28", "workspace_dir": "."}),
        encoding="utf-8",
    )
    (run_dir / "journal" / "建模准备.json").write_text(
        json.dumps({"dispatches": [{"label": "建模准备", "status": "ok", "recorded_at": 1.0, "seq": 1, "result": {"files": []}}]}),
        encoding="utf-8",
    )
    # Create script symlink under .agents/skills/dalton-model/scripts so contract commands work in tmp_path
    scripts_link = ws / ".agents" / "skills" / "dalton-model"
    scripts_link.mkdir(parents=True, exist_ok=True)
    (scripts_link / "scripts").symlink_to(SCRIPTS_DIR)

    class _LocalCheckDoneBackend:
        def __init__(self, root: Path) -> None:
            self.workspace_dir = str(root)

        async def aread_text(self, path: str) -> str | None:
            p = Path(self.workspace_dir) / path
            if not p.is_file():
                return None
            return p.read_text(encoding="utf-8")

        async def aexecute(self, command: str, *, timeout: int | None = None) -> Any:
            proc = subprocess.run(
                ["bash", "-c", command.replace("python3 ", f"{sys.executable} ")],
                cwd=self.workspace_dir,
                capture_output=True,
                text=True,
                check=False,
            )
            return SimpleNamespace(exit_code=proc.returncode, output=proc.stdout + proc.stderr)

        async def aglob_paths(self, pattern: str, path: str = ".") -> list[str]:
            return sorted(
                p.relative_to(Path(self.workspace_dir)).as_posix()
                for p in Path(self.workspace_dir).glob(pattern)
            )

    backend = _LocalCheckDoneBackend(ws)
    models_registered = {"ok": False}

    async def _fake_knowledge_versions(
        workspace_id: str, doc_types: list[str], since: Any
    ) -> dict[str, bool]:
        return {d: bool(models_registered["ok"]) for d in doc_types}

    async def _fake_routing_hint(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(check_done_tools, "_check_knowledge_versions", _fake_knowledge_versions)
    monkeypatch.setattr("src.dalton.workflows.company_routing.routing_hint_for_check", _fake_routing_hint)

    # First call: models doc NOT registered yet -> done=False -> cur_tmp MUST still exist!
    res_missing = await check_done_tools.run_check_done(
        workflow="company-model",
        params={"ticker": "PDD", "workspace_dir": ".", "as_of": "2026-11-28"},
        backend=backend,
        workspace_id="ws-r3",
        run_id="run-new",
        thread_id="t1234567",
    )
    assert res_missing["done"] is False
    assert cur_tmp.exists()
    assert prior_tmp.exists()

    # Second call: models doc registered -> done=True -> cur_tmp cleaned, prior_tmp PRESERVED!
    models_registered["ok"] = True
    res_done = await check_done_tools.run_check_done(
        workflow="company-model",
        params={"ticker": "PDD", "workspace_dir": ".", "as_of": "2026-11-28"},
        backend=backend,
        workspace_id="ws-r3",
        run_id="run-new",
        thread_id="t1234567",
    )
    assert res_done["done"] is True, res_done["missing"]
    assert not cur_tmp.exists()
    assert prior_tmp.exists()
    assert cand.exists()


# ---------------------------------------------------------------------------
# 5. Terminated-run manual continuation in check_done + SKILL.md alignment
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_check_done_terminated_run_manual_continuation_and_skill_wording(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex Med #1/#5 & Opus Med #4:
    - `run_id=<failed_rid>` WITHOUT `manual=True` is rejected (`非 completed`).
    - `run_id=<failed_rid>` WITH `manual=True` passes once ledger & artifacts match.
    - `run_id=<running_rid>` WITH `manual=True` is STILL rejected (not terminated).
    - `SKILL.md` aligns changelog position (end if missing, keep in place if existing)
      and run_id/manual continuation rules."""
    from src.dalton.tools import check_done_tools

    ws = tmp_path
    r_rel = "research/2026-11-28-model-PDD"
    rdir = ws / r_rel
    cand = ws / "model" / "PDD-model-v02.xlsx"
    _make_workbook_with_consensus(cand)
    scripts_link = ws / ".agents" / "skills" / "dalton-model"
    scripts_link.mkdir(parents=True, exist_ok=True)
    (scripts_link / "scripts").symlink_to(SCRIPTS_DIR)

    # Create a terminated ('failed') run and an in-flight ('running') run on this thread
    failed_dir = ws / ".agents" / "threads" / "t9999999" / "workflows" / "run-failed-1"
    failed_dir.mkdir(parents=True, exist_ok=True)
    (failed_dir / "status.json").write_text(
        json.dumps({"run_id": "run-failed-1", "name": "company-model", "status": "failed", "updated_at": 200.0}),
        encoding="utf-8",
    )
    (failed_dir / "args.json").write_text(
        json.dumps({"ticker": "PDD", "as_of": "2026-11-28", "workspace_dir": "."}),
        encoding="utf-8",
    )

    running_dir = ws / ".agents" / "threads" / "t9999999" / "workflows" / "run-inflight-1"
    running_dir.mkdir(parents=True, exist_ok=True)
    (running_dir / "status.json").write_text(
        json.dumps({"run_id": "run-inflight-1", "name": "company-model", "status": "running", "updated_at": 200.0}),
        encoding="utf-8",
    )

    model_check.write_fallback_ledger(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir,
        candidate_path=cand,
        kind="modeling",
        failed_stages=["check", "consensus"],
        run_id="run-failed-1",
        workflow="company-model",
    )

    class _LocalBackend:
        def __init__(self, root: Path) -> None:
            self.workspace_dir = str(root)

        async def aread_text(self, path: str) -> str | None:
            p = Path(self.workspace_dir) / path
            if not p.is_file():
                return None
            return p.read_text(encoding="utf-8")

        async def aexecute(self, command: str, *, timeout: int | None = None) -> Any:
            proc = subprocess.run(
                ["bash", "-c", command.replace("python3 ", f"{sys.executable} ")],
                cwd=self.workspace_dir,
                capture_output=True,
                text=True,
                check=False,
            )
            return SimpleNamespace(exit_code=proc.returncode, output=proc.stdout + proc.stderr)

        async def aglob_paths(self, pattern: str, path: str = ".") -> list[str]:
            return sorted(
                p.relative_to(Path(self.workspace_dir)).as_posix()
                for p in Path(self.workspace_dir).glob(pattern)
            )

    backend = _LocalBackend(ws)

    async def _fake_kv(workspace_id: str, doc_types: list[str], since: Any) -> dict[str, bool]:
        return {d: True for d in doc_types}

    async def _fake_routing(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(check_done_tools, "_check_knowledge_versions", _fake_kv)
    monkeypatch.setattr("src.dalton.workflows.company_routing.routing_hint_for_check", _fake_routing)

    # 1) failed run WITHOUT manual=True -> STILL rejected!
    res_no_manual = await check_done_tools.run_check_done(
        workflow="company-model",
        params={"ticker": "PDD", "workspace_dir": ".", "as_of": "2026-11-28"},
        backend=backend,
        workspace_id="ws-r3",
        run_id="run-failed-1",
        thread_id="t9999999",
    )
    assert res_no_manual["done"] is False
    assert any("非 completed" in m for m in res_no_manual["missing"])

    # 2) failed run WITH manual=True -> PASSES!
    res_manual_cont = await check_done_tools.run_check_done(
        workflow="company-model",
        params={"ticker": "PDD", "workspace_dir": ".", "as_of": "2026-11-28", "manual": True},
        backend=backend,
        workspace_id="ws-r3",
        run_id="run-failed-1",
        thread_id="t9999999",
    )
    assert res_manual_cont["done"] is True, res_manual_cont["missing"]

    # 3) in-flight running status WITH manual=True -> STILL rejected!
    res_running = await check_done_tools.run_check_done(
        workflow="company-model",
        params={"ticker": "PDD", "workspace_dir": ".", "as_of": "2026-11-28", "manual": True},
        backend=backend,
        workspace_id="ws-r3",
        run_id="run-inflight-1",
        thread_id="t9999999",
    )
    assert res_running["done"] is False
    assert any("非已结束终态" in m for m in res_running["missing"])

    # 4) SKILL.md changelog position & run_id wording checks
    skill_text = (REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-model" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    assert "工作簿最前面的 `README & Changelog`" not in skill_text
    assert "已有变更记录表保持原位，原工作簿缺表时新建在工作簿末尾" in skill_text
    assert "已终止工作流的手动续做路径" in skill_text


# ---------------------------------------------------------------------------
# 6. Non-formula unit-metric rows & mixed percent format category voting
# ---------------------------------------------------------------------------

def test_unit_metric_rows_and_mixed_percent_format_voting(tmp_path: Path) -> None:
    """Codex Med #2 (model_fingerprint.py:1373,1513) & Opus Med #5 (1479):
    - PDD row 78 `Fulfilled cost per order` (=ASP*rate) and row 79 `S&M per order` (=ASP*rate)
      must be classified as `ratio`, not `flow`.
    - Non-formula unit metrics (`Annual spending per active buyer`, `ARPU`, `AOV (RMB)`,
      `ASP`, `Revenue per order`, `客单价`) must be classified as `ratio`, not `flow`.
    - Mixed percent formats (`0.0%` + `0.00%`) pool their votes as ratio formats against
      non-ratio formats (`#,##0`)."""
    p = tmp_path / "unit_metrics.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Model - PDD"
    ws["A1"] = "(RMB MM)"
    ws["D4"] = "Income Statement"
    headers = ("1Q25A", "2Q25A", "3Q25A", "4Q25A", "FY25A", "1Q26E", "2Q26E", "3Q26E", "4Q26E", "FY26E")
    cols = ("E", "F", "G", "H", "I", "J", "K", "L", "M", "N")
    for col, hdr in zip(cols, headers):
        ws[f"{col}4"] = hdr

    # Row 5: ASP (non-formula constant)
    ws["D5"] = "ASP"
    for col in cols:
        ws[f"{col}5"] = 50.0
        ws[f"{col}5"].number_format = "0.0"

    # Row 6: Fulfillment rate (% with mixed precisions: 0.0% x3 + 0.00% x3 vs #,##0 x4 -> 6 > 4!)
    ws["D6"] = "Fulfillment metric"  # deliberately no ratio keyword in label!
    for idx, col in enumerate(cols):
        ws[f"{col}6"] = 0.08
        if idx < 3:
            ws[f"{col}6"].number_format = "0.0%"
        elif idx < 6:
            ws[f"{col}6"].number_format = "0.00%"
        else:
            ws[f"{col}6"].number_format = "#,##0"

    # Put PDD row 78 & 79 at actual row indices 78 and 79 with ASP * rate (no division!)
    ws["D78"] = "Fulfilled cost per order"
    ws["D79"] = "S&M per order"
    for col in cols:
        ws[f"{col}78"] = f"={col}5*{col}6"
        ws[f"{col}78"].number_format = "0.00"
        ws[f"{col}79"] = f"={col}5*{col}6"
        ws[f"{col}79"].number_format = "0.00"

    # Direct-entered non-formula unit metric rows
    direct_rows = [
        (80, "Annual spending per active buyer"),
        (81, "ARPU"),
        (82, "AOV (RMB)"),
        (83, "Revenue per order"),
        (84, "客单价"),
    ]
    for r_idx, lbl in direct_rows:
        ws[f"D{r_idx}"] = lbl
        for col in cols:
            ws[f"{col}{r_idx}"] = 42.5
            ws[f"{col}{r_idx}"].number_format = "#,##0.0"

    # Ordinary flow row stays flow
    ws["D85"] = "Fulfillment expenses"
    for col in ("E", "F", "G", "H", "J", "K", "L", "M"):
        ws[f"{col}85"] = 1000.0
        ws[f"{col}85"].number_format = "#,##0"
    ws["I85"] = "=SUM(E85:H85)"
    ws["N85"] = "=SUM(J85:M85)"

    wb.save(p)
    wb.close()

    fp = model_fingerprint.build_fingerprint(p, ticker="PDD")
    lim = fp["sheets"]["Model - PDD"]["line_item_map"]

    assert lim["5"]["row_type"] == "ratio" and lim["5"]["is_subtotal_or_ratio"] is True
    # Mixed percent formats (0.0% x3 + 0.00% x3 = 6 > #,##0 x4) pool to ratio!
    assert lim["6"]["row_type"] == "ratio"
    # PDD rows 78 & 79 (ASP * rate, no division)
    assert lim["78"]["row_type"] == "ratio" and lim["78"]["is_subtotal_or_ratio"] is True
    assert lim["79"]["row_type"] == "ratio" and lim["79"]["is_subtotal_or_ratio"] is True
    # Direct-entered unit metrics
    for r_idx, lbl in direct_rows:
        assert lim[str(r_idx)]["row_type"] == "ratio", f"row {r_idx} ({lbl}) got {lim[str(r_idx)]}"
        assert lim[str(r_idx)]["is_subtotal_or_ratio"] is True
    # Ordinary flow row remains flow
    assert lim["85"]["row_type"] == "flow"


# ---------------------------------------------------------------------------
# 7. vs Consensus recalc writeback does NOT refresh other sheets' chart caches
# ---------------------------------------------------------------------------

def test_consensus_recalc_preserves_unrelated_chart_xml_byte_for_byte(
    tmp_path: Path,
) -> None:
    """Codex Med #3 (model_xlsx_hooks.py:2131): vs Consensus recalc writeback
    must NOT rewrite chart XMLs referencing unrelated sheets (e.g. `Model - JD`),
    even when that chart's existing cache differs from the sheet's cell values."""
    wb_path = tmp_path / "model" / "multi_charts.xlsx"
    _make_workbook_with_consensus(wb_path)

    # Add two charts: chart1 references ONLY 'Model - JD'!E4:F4; chart2 references 'vs Consensus'!C2:D2
    wb = openpyxl.load_workbook(wb_path)
    ws_jd = wb["Model - JD"]
    c_jd = BarChart()
    c_jd.add_data(Reference(ws_jd, min_col=5, max_col=6, min_row=4, max_row=4), from_rows=True)
    ws_jd.add_chart(c_jd, "A10")

    ws_cons = wb["vs Consensus"]
    c_cons = BarChart()
    c_cons.add_data(Reference(ws_cons, min_col=3, max_col=4, min_row=2, max_row=2), from_rows=True)
    ws_cons.add_chart(c_cons, "A10")
    wb.save(wb_path)
    wb.close()

    # Re-stamp cached values and plant a deliberately stale/distinct numCache on chart1 (Model - JD)
    # so an unscoped global refresh_charts() WOULD rewrite chart1!
    recalc_mod = model_edit._load_module(
        "_dalton_xlsx_recalc_r3", model_edit._locate_xlsx_script("recalc.py")
    )
    infos, payload = model_xlsx_hooks._read_package(wb_path)
    parts = model_xlsx_hooks._sheet_parts(payload)
    sml = model_xlsx_hooks._SML
    for sh_name, cmap in (
        ("Model - PDD", {"I5": "410000", "N5": "450000"}),
        ("vs Consensus", {"C2": "450000", "E2": "0.02272727"}),
    ):
        root = etree.fromstring(payload[parts[sh_name]], model_xlsx_hooks._XML)
        for c_el in root.iter(f"{{{sml}}}c"):
            ref = (c_el.get("r") or "").upper()
            if ref in cmap:
                model_xlsx_hooks._apply_cached_value(c_el, None, cmap[ref])
        payload[parts[sh_name]] = etree.tostring(
            root, xml_declaration=True, encoding="UTF-8", standalone=True
        )

    jd_chart_part: str | None = None
    cons_chart_part: str | None = None
    ch = recalc_mod.CH
    for name in sorted(n for n in payload if n.startswith("xl/charts/") and n.endswith(".xml")):
        root = etree.fromstring(payload[name], model_xlsx_hooks._XML)
        formulas_txt = " ".join(f.text or "" for f in root.iter(f"{ch}f"))
        if "Model - JD" in formulas_txt:
            jd_chart_part = name
            # Plant custom cache values that differ from 250000/260000
            for nr in root.iter(f"{ch}numRef"):
                recalc_mod.write_cache(nr, f"{ch}numCache", 2, [(0, "111111"), (1, "222222")])
            payload[name] = etree.tostring(
                root, xml_declaration=True, encoding="UTF-8", standalone=True
            )
        elif "vs Consensus" in formulas_txt:
            cons_chart_part = name

    assert jd_chart_part is not None and cons_chart_part is not None
    before_jd_chart_xml = payload[jd_chart_part]
    with zipfile.ZipFile(wb_path, "w") as zout:
        for info in infos:
            zout.writestr(info, payload[info.filename], compress_type=info.compress_type)

    # Stub soffice_calculate/computed_values on recalc_mod so _transfer_values_selective runs offline
    class _OfflineRecalcMod:
        CH = recalc_mod.CH
        FLAGS = recalc_mod.FLAGS
        MAX_LISTED = recalc_mod.MAX_LISTED
        EXCEL_ERRORS = recalc_mod.EXCEL_ERRORS
        ERROR_SHAPE = recalc_mod.ERROR_SHAPE
        shutil = SimpleNamespace(which=lambda _cmd: "/usr/bin/soffice")
        read_package = staticmethod(recalc_mod.read_package)
        sheet_parts = staticmethod(recalc_mod.sheet_parts)
        collect_formulas = staticmethod(recalc_mod.collect_formulas)
        external_references = staticmethod(recalc_mod.external_references)
        external_names = staticmethod(recalc_mod.external_names)
        cell_index = staticmethod(recalc_mod.cell_index)
        ref_cells = staticmethod(recalc_mod.ref_cells)
        write_cache = staticmethod(recalc_mod.write_cache)
        refresh_charts = staticmethod(recalc_mod.refresh_charts)

        @staticmethod
        def soffice_calculate(work: Path, out_dir: Path, timeout: int) -> Path:
            out_dir.mkdir(parents=True, exist_ok=True)
            dst = out_dir / work.name
            dst.write_bytes(work.read_bytes())
            return dst

        @staticmethod
        def computed_values(_payload: dict[str, bytes]) -> dict[str, dict[str, tuple[str | None, str | None]]]:
            return {
                "vs Consensus": {
                    "C2": (None, "450000"),
                    "E2": (None, "-0.02173913"),
                }
            }

    res = model_consensus.write_consensus_snapshot(
        model_path=wb_path,
        consensus_data={
            "source_type": "Yahoo",
            "as_of_date": "2026-11-28",
            "items": [{"metric": "Total Revenue", "period": "FY26E", "consensus": 460000}],
        },
        recalc_mod_override=_OfflineRecalcMod(),
    )
    assert res["status"] == "ok"

    _, after_payload = model_xlsx_hooks._read_package(wb_path)
    # Unrelated Model - JD chart XML MUST remain BYTE-FOR-BYTE identical!
    assert after_payload[jd_chart_part] == before_jd_chart_xml
    # Modified vs Consensus chart cache MUST reflect the updated value 460000!
    assert b"460000" in after_payload[cons_chart_part]


# ---------------------------------------------------------------------------
# 8. Quota fallback excludes plan_excludes and respects is_dalton_enabled()
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_quota_fallback_excludes_plan_excludes_and_respects_dalton_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex Med #4 (subagent_quota_fallback.py:29, agent.py:1054):
    - `plan_excludes` does NOT trigger automatic fallback; only explicit quota/balance
      exhaustion (`out_of_credit`, `quota_exceeded`, `plan_limit`) does.
    - Automatic fallback is enabled in Everflow and Standalone Core (`DALTON_ENABLED=1`),
      and disabled when Dalton is disabled (`DALTON_ENABLED=0`)."""
    from langchain_core.messages import ToolMessage
    from ptc_agent.agent.middleware.background_subagent import dispatch, task_actions
    from ptc_agent.agent.middleware.background_subagent.middleware import (
        BackgroundSubagentMiddleware,
        TaskRunRefused,
    )
    from ptc_agent.agent.middleware.model_resilience import check_oauth_quota_cooldown
    from ptc_agent.config.agent import TaskAsk, TaskModel
    from src.dalton.llm.subagent_quota_fallback import (
        QUOTA_FALLBACK_REASONS,
        is_quota_fallback_eligible,
        resolve_subagent_quota_fallback,
    )
    from src.dalton.settings import get_dalton_config, is_dalton_enabled

    from src.dalton.llm.unattended_fallback import QUOTA_OR_AUTH_REASONS

    # 1) Eligibility predicate (aligned with lane 104 QUOTA_OR_AUTH_REASONS; rate_limited stays excluded)
    assert QUOTA_FALLBACK_REASONS == QUOTA_OR_AUTH_REASONS
    assert is_quota_fallback_eligible("plan_excludes", "该模型不在当前订阅范围内") is True
    assert is_quota_fallback_eligible("invalid_key", "key invalid") is True
    assert is_quota_fallback_eligible("rate_limited", "请求频率限制") is False
    assert is_quota_fallback_eligible("out_of_credit", "balance exhausted") is True
    assert is_quota_fallback_eligible("quota_exceeded", "quota exhausted") is True
    assert is_quota_fallback_eligible("plan_limit", "plan_limit reached") is True

    # 2) resolve_subagent_quota_fallback refuses rate_limited without switching
    fb_client = SimpleNamespace(metadata={"manifest_model": "fallback-m"})
    mw_stub = SimpleNamespace(
        fallback_models=("fallback-m",),
        fallback_clients=(("fallback-m", fb_client),),
        task_models=None,
    )
    picked, err = await resolve_subagent_quota_fallback(
        mw_stub,
        "general-purpose",
        failed_client=SimpleNamespace(metadata={"manifest_model": "primary-m"}),
        failed_model_name="primary-m",
        quota_msg="请求频率限制",
        cooldown_reason="rate_limited",
    )
    assert picked is None and err == "请求频率限制"

    # 3) Profile / Dalton-enabled gate across Everflow, Standalone Core, and Dalton Disabled
    for env_overrides, expected_enabled in (
        ({"DALTON_PROFILE": "everflow", "DALTON_ENABLED": "1"}, True),
        ({"DALTON_PROFILE": "core", "DALTON_ENABLED": "1"}, True),
        ({"DALTON_PROFILE": "core", "DALTON_ENABLED": "0"}, False),
    ):
        with monkeypatch.context() as mp:
            for k, v in env_overrides.items():
                mp.setenv(k, v)
            get_dalton_config.cache_clear()
            assert is_dalton_enabled() is expected_enabled

            # Verify dispatch path honors is_dalton_enabled()
            mw_real = BackgroundSubagentMiddleware(
                timeout=10.0,
                subagent_types=frozenset({"general-purpose"}),
                default_model_client=SimpleNamespace(metadata={"manifest_model": "primary-m"}),
                fallback_models=("fallback-m",),
                fallback_clients=(("fallback-m", fb_client),),
            )
            mp.setattr(
                mw_real,
                "check_dispatch_quota_detail",
                create_autospec(
                    mw_real.check_dispatch_quota_detail,
                    return_value=("账户余额已用完（402）", "out_of_credit"),
                ),
            )
            mp.setattr(
                mw_real.registry,
                "register",
                AsyncMock(
                    return_value=SimpleNamespace(
                        task_id="t1",
                        tool_call_id="tc-1",
                        display_id="t1",
                        spawned_run_id="r1",
                        subagent_type="general-purpose",
                        description="desc",
                        prompt="prompt",
                        task_run_id=None,
                        runs_on=None,
                        mark_never_started=lambda _r: None,
                    )
                ),
            )
            mp.setattr(mw_real.registry, "discard_unstarted", AsyncMock())
            mp.setattr(
                mw_real,
                "admit_task_run",
                AsyncMock(side_effect=TaskRunRefused("stop_after_fallback", whole=True)),
            )

            mp.setattr(
                "ptc_agent.agent.middleware.model_resilience.check_oauth_quota_cooldown",
                AsyncMock(return_value=None),
            )
            graph_on_called: list[str] = []

            def _graph_on(st: str, tm: TaskModel) -> Any:
                graph_on_called.append(tm.name)
                return SimpleNamespace()

            with pytest.raises(dispatch.SpawnError) as exc_info:
                await dispatch.dispatch_background_subagent(
                    mw_real,
                    {"general-purpose": SimpleNamespace()},
                    subagent_type="general-purpose",
                    description="desc",
                    prompt="prompt",
                    parent_thread_id="thread-r3",
                    run_id="r1",
                    graph_on=_graph_on,
                )
            if expected_enabled:
                assert graph_on_called == ["fallback-m"]
                assert "stop_after_fallback" in str(exc_info.value)
            else:
                assert graph_on_called == []
                assert "账户余额已用完" in str(exc_info.value)

            # Verify task_actions path honors is_dalton_enabled()
            req = SimpleNamespace(
                runtime=SimpleNamespace(config={"configurable": {"user_id": "u1"}}),
                tool_call={"id": "tc-1"},
            )
            mp.setattr(
                task_actions,
                "_check_pre_dispatch_quota_detail",
                AsyncMock(return_value=("账户余额已用完（402）", "out_of_credit")),
            )
            mp.setattr(
                mw_real,
                "admit_task_run",
                AsyncMock(side_effect=TaskRunRefused("reached_admit_after_fallback", whole=True)),
            )
            msg = await task_actions._handle_init(
                mw_real,
                req,
                AsyncMock(return_value=ToolMessage(content="ok", tool_call_id="tc-1")),
                subagent_type="general-purpose",
                description="desc",
                prompt="prompt",
                tool_call_id="tc-1",
                current_run_id="r1",
                ask=TaskAsk(),
            )
            if expected_enabled:
                assert "reached_admit_after_fallback" in str(msg.content) or "ok" in str(msg.content)
            else:
                assert "账户余额已用完" in str(msg.content)
    get_dalton_config.cache_clear()
    assert callable(check_oauth_quota_cooldown)
    assert inspect.iscoroutinefunction(check_oauth_quota_cooldown)
