"""Round-4 regression tests for Modeling v2 P0-b acceptance fixes (narrowed scope).

Covers all 8 required items from Round 3 Codex review:
1. Donor cache restore + recalculation operate strictly on temp copies, and every
   replacement boundary (Boundary 0: during temp donor restore/recalc; Boundary 1:
   after staging pair & pending_transition, before cand replace; Boundary 2:
   between cand replace and coord_map replace; Boundary 3: between coord_map
   replace and receipt commit) preserves a recoverable full pair and passes
   triple-binding verification.
2. Server-fixed ``run_id`` + direct on-disk terminal ledger verification across
   normal check, check-timeout fallback, ``model-delta.md`` fallback, and
   ``reviseModelForReport`` (both normal check and fallback) — rejects stale
   child ``run_id`` and wrong-version files.
3. Scoped cleanup generates deletion candidates strictly from ``ledger["rounds"]``
   superseded rounds of this run, verifying receipt + live hash + knowledge-layer
   ``data/models.json`` registration — never deleting candidates appearing only in
   side publish receipts.
4. Resumed fix loop preserves an unchanged pre-fix verified file pair when the fix
   subagent exits before writing (degrading cleanly), and demands fresh publish
   evidence whenever disk changes.
5. Normalized absolute path comparison anchored to host ``__workspace_root`` —
   rejects same-name files in other directories or traversal paths.
6. Complete end-to-end manual continuation (``run_id=<terminated>`` + ``manual=True``)
   for BOTH ``full-coverage`` and ``earnings-deep-update`` sharing one verified run
   context across all stage & closing gates (including language review).
7. Explicit ``--manual`` flag on ``model_check.py check`` and ``write-ledger`` writes
   ``run_id=null`` ignoring stale ``.progress.json`` and stale ledgers; ``SKILL.md``
   pure-manual examples use ``--manual``.
8. ``docs/dalton/features/modeling-v2.md`` aligns changelog sheet placement with
   implementation (append at end when missing, keep existing sheets in place).
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec

import openpyxl
import pytest
from lxml import etree
from openpyxl.chart import BarChart, Reference

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DIR = REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-model" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import model_check  # noqa: E402
import model_edit  # noqa: E402
import model_fingerprint  # noqa: E402
import model_xlsx_hooks  # noqa: E402


def _make_workbook_with_chart(path: Path, *, cached_n5: str = "450000") -> None:
    """Create a realistic workbook with formulas, cached values, and a chart."""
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

    chart = BarChart()
    chart.title = "PDD Revenue"
    data = Reference(ws, min_col=5, max_col=9, min_row=5, max_row=5)
    chart.add_data(data, from_rows=True)
    ws.add_chart(chart, "E10")

    ws_jd = wb.create_sheet("Model - JD")
    ws_jd["A1"] = "(RMB MM)"
    ws_jd["D4"] = "Total Revenue"
    ws_jd["E4"] = 250000

    wb.save(path)
    wb.close()

    infos, payload = model_xlsx_hooks._read_package(path)
    parts = model_xlsx_hooks._sheet_parts(payload)
    sml = model_xlsx_hooks._SML
    sh_part = parts["Model - PDD"]
    root = etree.fromstring(payload[sh_part], model_xlsx_hooks._XML)
    for c_el in root.iter(f"{{{sml}}}c"):
        ref = (c_el.get("r") or "").upper()
        if ref == "I5":
            model_xlsx_hooks._apply_cached_value(c_el, None, "410000")
        elif ref == "N5":
            model_xlsx_hooks._apply_cached_value(c_el, None, cached_n5)
    payload[sh_part] = etree.tostring(
        root, xml_declaration=True, encoding="UTF-8", standalone=True
    )
    with zipfile.ZipFile(path, "w") as zout:
        for info in infos:
            zout.writestr(info, payload[info.filename], compress_type=info.compress_type)


def _make_full_coverage_update_workbook(path: Path) -> None:
    """Create a workbook with all required full-coverage update sheets."""
    _make_workbook_with_chart(path)
    wb = openpyxl.load_workbook(path)
    for sheet_name in ("Facts", "Guidance vs Actual", "Street vs House", "Checks"):
        if sheet_name not in wb.sheetnames:
            ws = wb.create_sheet(sheet_name)
            ws["A1"] = sheet_name
    wb.save(path)
    wb.close()


class _ExecBackend:
    """Minimal workspace backend supporting real `aexecute` + read/glob."""

    def __init__(self, workspace_dir: Path) -> None:
        self.workspace_dir = str(workspace_dir)

    async def aread_text(self, path: str) -> str | None:
        p = Path(self.workspace_dir) / path
        if not p.is_file():
            return None
        return p.read_text(encoding="utf-8")

    async def aexecute(self, command: str, *, timeout: int | None = None) -> Any:
        import re as _re

        cmd = _re.sub(r"(^|[;&|]\s*)python3?\s+", rf"\1{sys.executable} ", command)
        if sys.platform == "darwin":
            cmd = cmd.replace("stat -c %Y ", "stat -f %m ")
        proc = subprocess.run(
            ["bash", "-c", cmd],
            cwd=self.workspace_dir,
            capture_output=True,
            text=True,
            check=False,
        )
        return SimpleNamespace(exit_code=proc.returncode, output=proc.stdout + proc.stderr)

    async def aglob_paths(self, pattern: str, path: str = ".") -> list[str]:
        root = Path(self.workspace_dir)
        base = root / path if path and path != "." else root
        return sorted(
            p.relative_to(root).as_posix()
            for p in base.glob(pattern)
        )


def _fake_recalc_producing_copy(
    recalc_mod: Any,
    src: Path,
    timeout: int,
    flags: set[str],
    spec: dict[str, Any] | None,
    *,
    on_before_replace: Any = None,
    on_after_replace: Any = None,
) -> dict[str, Any]:
    """Deterministic temp-copy recalc stub that invokes replacement hooks."""
    staged = src.with_name(src.name + ".recalc.tmp")
    infos, payload = model_xlsx_hooks._read_package(src)
    parts = model_xlsx_hooks._sheet_parts(payload)
    sh_part = parts["Model - PDD"]
    root = etree.fromstring(payload[sh_part], model_xlsx_hooks._XML)
    for c_el in root.iter(f"{{{model_xlsx_hooks._SML}}}c"):
        if (c_el.get("r") or "").upper() == "N5":
            model_xlsx_hooks._apply_cached_value(c_el, None, "455000")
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


# ---------------------------------------------------------------------------
# Item 1: Temp-copy donor restore & recalc + EVERY replacement boundary crash
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_r4_boundary0_donor_restore_and_recalc_run_on_temp_copy_leaving_formal_pair_intact(
    tmp_path: Path,
) -> None:
    """Boundary 0: donor cache restore + recalc inside `recalculate_keep_cache` run
    strictly on temp copies; if soffice times out after donor cache restore would
    have modified chart caches, formal `cand` on disk is untouched and triple-binding
    still passes."""
    from src.dalton.workflows.modeling_probe import probe_model_candidate

    ws = tmp_path
    base = ws / "model" / "PDD-model-v01.xlsx"
    _make_workbook_with_chart(base, cached_n5="450000")
    r_rel = "research/2026-11-28-model-PDD"
    cm_rel = f"{r_rel}/model_dump/coord_map.json"
    cm_path = ws / cm_rel
    cand = ws / "model" / "PDD-model-v02.xlsx"
    run_id = "run-r4-b0"

    ed = model_edit.apply_edit_plan(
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
    pre_bytes = cand.read_bytes()
    pre_sha = ed["candidate_sha256"]

    # Build a donor whose cached value differs so restore_donor_cache would change bytes if run in-place
    donor = ws / "model" / ".donor-diff.xlsx"
    _make_workbook_with_chart(donor, cached_n5="499999")

    real_recalc_mod = model_edit._load_module(
        "_dalton_xlsx_recalc_r4_b0", model_edit._locate_xlsx_script("recalc.py")
    )

    def _timeout_soffice(*_a: Any, **_kw: Any) -> Path:
        raise subprocess.TimeoutExpired(cmd="soffice", timeout=5)

    stub_recalc = SimpleNamespace(
        read_package=real_recalc_mod.read_package,
        sheet_parts=real_recalc_mod.sheet_parts,
        collect_formulas=real_recalc_mod.collect_formulas,
        external_references=real_recalc_mod.external_references,
        external_names=real_recalc_mod.external_names,
        computed_values=real_recalc_mod.computed_values,
        refresh_charts=real_recalc_mod.refresh_charts,
        shutil=SimpleNamespace(which=lambda _cmd: "/usr/bin/soffice"),
        soffice_calculate=_timeout_soffice,
        MAX_LISTED=real_recalc_mod.MAX_LISTED,
    )

    hooks_called = {"before": 0, "after": 0}
    res = model_xlsx_hooks.recalculate_keep_cache(
        stub_recalc,
        cand,
        5,
        set(),
        {
            "cache_donor_path": str(donor),
            "skip_sheets": ["Model - JD"],
            "touched_formula_cells": {"Model - PDD": ["N5"]},
            "touched_cells": {"Model - PDD": ["M5"]},
        },
        on_before_replace=lambda _p: hooks_called.__setitem__("before", hooks_called["before"] + 1),
        on_after_replace=lambda: hooks_called.__setitem__("after", hooks_called["after"] + 1),
    )
    assert res["status"] == "recalc_failed"
    assert res["written"] is False
    assert hooks_called == {"before": 0, "after": 0}
    # Formal workbook on disk was NEVER modified byte-for-byte!
    assert cand.read_bytes() == pre_bytes
    assert model_fingerprint.file_sha256(cand) == pre_sha

    spec = {
        "workspace_dir": ".",
        "candidate_path": "model/PDD-model-v02.xlsx",
        "expected_run_id": run_id,
        "require_receipt": True,
        "coord_map_path": cm_rel,
        "transition_receipt_path": f"{r_rel}/model_dump/consensus-snapshot-receipt.json",
    }
    for backend in (SimpleNamespace(workspace_dir=str(ws)), _ExecBackend(ws)):
        pr = await probe_model_candidate(backend, spec)
        assert pr["run_matched"] is True and pr["coord_map_matched"] is True
        assert pr["model_sha256"] == pre_sha


@pytest.mark.asyncio
async def test_r4_boundary1_crash_after_staging_before_cand_replace_recovers_pre_pair(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Boundary 1: crash after writing staged workbook + staged coord_map + staging
    pending_transition, right BEFORE `os.replace(staged_model, cand)`. Formal pre-pair
    (M1, C1) stays intact, passes triple-binding, and `recover_pending_transition`
    cleans up staged temp files cleanly."""
    from src.dalton.workflows.modeling_probe import probe_model_candidate

    ws = tmp_path
    base = ws / "model" / "PDD-model-v01.xlsx"
    _make_workbook_with_chart(base)
    r_rel = "research/2026-11-28-model-PDD"
    cm_rel = f"{r_rel}/model_dump/coord_map.json"
    cm_path = ws / cm_rel
    cand = ws / "model" / "PDD-model-v02.xlsx"
    run_id = "run-r4-b1"

    real_replace = os.replace

    def _crash_on_recalc_cand_replace(src: Any, dst: Any) -> None:
        if Path(dst).resolve() == cand.resolve() and str(src).endswith(".recalc.tmp"):
            raise OSError("simulated crash before recalc cand replace")
        real_replace(src, dst)

    with monkeypatch.context() as mp:
        mp.setattr(model_edit.model_xlsx_hooks, "recalculate_keep_cache", _fake_recalc_producing_copy)
        mp.setattr(os, "replace", _crash_on_recalc_cand_replace)
        with pytest.raises(OSError, match="simulated crash before recalc cand replace"):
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

    rcpt_path = model_edit.publish_receipt_path(cand)
    rcpt_before = json.loads(rcpt_path.read_text(encoding="utf-8"))
    assert "pending_transition" in rcpt_before
    staged_cm_rel = rcpt_before["pending_transition"]["staged_coord_map_path"]
    assert (ws / staged_cm_rel).is_file()
    pre_sha = rcpt_before["candidate_sha256"]
    assert model_fingerprint.file_sha256(cand) == pre_sha

    spec = {
        "workspace_dir": ".",
        "candidate_path": "model/PDD-model-v02.xlsx",
        "expected_run_id": run_id,
        "require_receipt": True,
        "coord_map_path": cm_rel,
        "transition_receipt_path": f"{r_rel}/model_dump/consensus-snapshot-receipt.json",
    }
    # Even before recovery, formal pre-pair passes triple-binding
    pr_before = await probe_model_candidate(SimpleNamespace(workspace_dir=str(ws)), spec)
    assert pr_before["run_matched"] is True and pr_before["coord_map_matched"] is True
    assert pr_before["model_sha256"] == pre_sha

    # Recovery clears pending_transition and cleans up unused staged temp files
    rec = model_edit.recover_pending_transition(cand, coord_map_path=cm_path, workspace_dir=ws)
    assert rec["recovered"] is True and rec["status"] == "recovered_pre"
    assert not (ws / staged_cm_rel).exists()
    rcpt_after = json.loads(rcpt_path.read_text(encoding="utf-8"))
    assert "pending_transition" not in rcpt_after

    for backend in (SimpleNamespace(workspace_dir=str(ws)), _ExecBackend(ws)):
        pr_after = await probe_model_candidate(backend, spec)
        assert pr_after["run_matched"] is True and pr_after["coord_map_matched"] is True
        assert pr_after["model_sha256"] == pre_sha


@pytest.mark.asyncio
async def test_r4_boundary2_crash_between_cand_and_coord_map_replace_recovers_post_pair(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Boundary 2: crash right AFTER `os.replace(staged_model, cand)` and BEFORE
    `os.replace(staged_cm, coord_map.json)`. Because `staged_cm` was persisted
    before replacing `cand`, both `recover_pending_transition` and `probe_model_candidate`
    recover the complete `(M2, C2)` pair and pass triple-binding verification."""
    from src.dalton.workflows.modeling_probe import probe_model_candidate

    for mode_name in ("explicit_recover", "probe_local_recover", "probe_exec_recover"):
        ws = tmp_path / mode_name
        base = ws / "model" / "PDD-model-v01.xlsx"
        _make_workbook_with_chart(base)
        r_rel = "research/2026-11-28-model-PDD"
        cm_rel = f"{r_rel}/model_dump/coord_map.json"
        cm_path = ws / cm_rel
        cand = ws / "model" / "PDD-model-v02.xlsx"
        run_id = f"run-r4-b2-{mode_name}"

        real_replace = os.replace

        def _crash_on_recalc_cm_replace(src: Any, dst: Any) -> None:
            if Path(dst).resolve() == cm_path.resolve() and ".save_as_recalc.staged.tmp" in str(src):
                raise OSError("simulated crash between cand and coord_map replace")
            real_replace(src, dst)

        with monkeypatch.context() as mp:
            mp.setattr(model_edit.model_xlsx_hooks, "recalculate_keep_cache", _fake_recalc_producing_copy)
            mp.setattr(model_edit.os, "replace", _crash_on_recalc_cm_replace)
            with pytest.raises(OSError, match="simulated crash between cand and coord_map replace"):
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

        post_sha = model_fingerprint.file_sha256(cand)
        rcpt_doc = json.loads(model_edit.publish_receipt_path(cand).read_text(encoding="utf-8"))
        assert rcpt_doc["candidate_sha256"] != post_sha
        assert rcpt_doc["pending_transition"]["post_model_sha256"] == post_sha
        assert (ws / rcpt_doc["pending_transition"]["staged_coord_map_path"]).is_file()

        spec = {
            "workspace_dir": ".",
            "candidate_path": "model/PDD-model-v02.xlsx",
            "expected_run_id": run_id,
            "require_receipt": True,
            "coord_map_path": cm_rel,
            "transition_receipt_path": f"{r_rel}/model_dump/consensus-snapshot-receipt.json",
        }
        if mode_name == "explicit_recover":
            rec = model_edit.recover_pending_transition(cand, coord_map_path=cm_path, workspace_dir=ws)
            assert rec["recovered"] is True and rec["status"] == "recovered_post"
            assert rec["model_sha256"] == post_sha
            pr = await probe_model_candidate(SimpleNamespace(workspace_dir=str(ws)), spec)
        elif mode_name == "probe_local_recover":
            pr = await probe_model_candidate(SimpleNamespace(workspace_dir=str(ws)), spec)
        else:
            pr = await probe_model_candidate(_ExecBackend(ws), spec)

        assert pr["run_matched"] is True and pr["coord_map_matched"] is True
        assert pr["model_sha256"] == post_sha
        cm_after = json.loads(cm_path.read_text(encoding="utf-8"))
        assert cm_after["candidate_sha256"] == post_sha


@pytest.mark.asyncio
async def test_r4_boundary3_crash_between_coord_map_and_receipt_commit_recovers_post_pair(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Boundary 3: crash right AFTER both `cand` and `coord_map.json` were replaced,
    BEFORE committing `publish-receipt.json`. Passes triple-binding immediately AND
    `recover_pending_transition` commits the receipt cleanly."""
    from src.dalton.workflows.modeling_probe import probe_model_candidate

    ws = tmp_path
    base = ws / "model" / "PDD-model-v01.xlsx"
    _make_workbook_with_chart(base)
    r_rel = "research/2026-11-28-model-PDD"
    cm_rel = f"{r_rel}/model_dump/coord_map.json"
    cm_path = ws / cm_rel
    cand = ws / "model" / "PDD-model-v02.xlsx"
    rcpt_path = model_edit.publish_receipt_path(cand)
    run_id = "run-r4-b3"

    real_replace = os.replace
    commits = {"n": 0}

    def _crash_on_recalc_rcpt_commit(src: Any, dst: Any) -> None:
        if Path(dst).resolve() == rcpt_path.resolve() and not str(src).endswith(".pre.tmp"):
            commits["n"] += 1
            if commits["n"] == 2:
                raise OSError("simulated crash before receipt commit")
        real_replace(src, dst)

    with monkeypatch.context() as mp:
        mp.setattr(model_edit.model_xlsx_hooks, "recalculate_keep_cache", _fake_recalc_producing_copy)
        mp.setattr(model_edit.os, "replace", _crash_on_recalc_rcpt_commit)
        with pytest.raises(OSError, match="simulated crash before receipt commit"):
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

    post_sha = model_fingerprint.file_sha256(cand)
    spec = {
        "workspace_dir": ".",
        "candidate_path": "model/PDD-model-v02.xlsx",
        "expected_run_id": run_id,
        "require_receipt": True,
        "coord_map_path": cm_rel,
        "transition_receipt_path": f"{r_rel}/model_dump/consensus-snapshot-receipt.json",
    }
    pr_pre = await probe_model_candidate(SimpleNamespace(workspace_dir=str(ws)), spec)
    assert pr_pre["run_matched"] is True and pr_pre["coord_map_matched"] is True
    assert pr_pre["model_sha256"] == post_sha

    rec = model_edit.recover_pending_transition(cand, coord_map_path=cm_path, workspace_dir=ws)
    assert rec["recovered"] is True and rec["status"] == "committed_post"
    rcpt_after = json.loads(rcpt_path.read_text(encoding="utf-8"))
    assert "pending_transition" not in rcpt_after
    assert rcpt_after["candidate_sha256"] == post_sha

    for backend in (SimpleNamespace(workspace_dir=str(ws)), _ExecBackend(ws)):
        pr_after = await probe_model_candidate(backend, spec)
        assert pr_after["run_matched"] is True and pr_after["coord_map_matched"] is True
        assert pr_after["model_sha256"] == post_sha


# ---------------------------------------------------------------------------
# Item 2: Server-fixed run_id + direct terminal ledger check on all branches
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_r4_terminal_ledger_rejects_stale_run_id_and_wrong_version_across_all_branches(
    tmp_path: Path,
) -> None:
    """Item 2: server fixes `run_id`; before returning `ok: true`, normal check,
    check fallback, `model-delta` fallback, and `reviseModelForReport` (normal +
    fallback) directly read `model-verification.json` on disk and refuse `ok: true`
    when a child returns a stale `run_id` or reads another file version."""
    from ptc_agent.agent.middleware.background_subagent.workflow.engine import (
        WorkflowLimits,
        run_workflow_script,
    )
    from src.dalton.workflows.modeling_probe import probe_model_candidate

    stages_src = (REPO_ROOT / "workflows" / "_shared" / "modeling_stages.js").read_text(encoding="utf-8")
    pipe_harness = f"{stages_src}\nreturn await runModelingPipeline(args)\n"
    rev_harness = f"{stages_src}\nreturn await reviseModelForReport(args)\n"

    async def _run_pipe(case_name: str, sub_ws: Path) -> dict[str, Any]:
        base = sub_ws / "model" / "PDD-model-v01.xlsx"
        _make_workbook_with_chart(base)
        base_sha = model_fingerprint.file_sha256(base)
        r_rel = "research/2026-11-28-deep-2026Q3"
        dump_rel = f"{r_rel}/model_dump"
        cm_rel = f"{dump_rel}/coord_map.json"
        v02_rel = "model/PDD-model-v02.xlsx"
        v02 = sub_ws / v02_rel
        run_id = f"run-r4-srv-{case_name}"
        backend = SimpleNamespace(workspace_dir=str(sub_ws))

        ed = model_edit.apply_edit_plan(
            baseline_path=base,
            ticker="PDD",
            plan={"cell_edits": [{"sheet": "Model - PDD", "cell": "M5", "value": 122000}]},
            output_path=v02,
            workspace_dir=sub_ws,
            coord_map_out=sub_ws / cm_rel,
            skip_recalc=True,
            mode="update",
            run_id=run_id,
        )
        h_v02 = ed["candidate_sha256"]
        wrong_sha = "b" * 64

        class _Host:
            allow_modeling_host_calls = True

            async def agent(self, prompt: str, opts: dict[str, Any]) -> Any:
                lbl = str(opts.get("label") or "")
                dump_p = sub_ws / dump_rel
                dump_p.mkdir(parents=True, exist_ok=True)
                if lbl == "建模准备":
                    return {
                        "files": [f"{dump_rel}/PDD-fingerprint.json", f"{r_rel}/mapping.md"],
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
                        "model_sha256": h_v02,
                        "recalc_status": "ok",
                    }
                if lbl == "一致预期对照":
                    return {
                        "files": [v02_rel, f"{dump_rel}/consensus-diff.md", f"{dump_rel}/consensus-diff.json"],
                        "summary": "cons",
                        "candidate_path": v02_rel,
                        "model_sha256": h_v02,
                        "recalc_status": "ok",
                        "consensus_status": "ok",
                        "consensus_diff_generated": True,
                    }
                if lbl == "模型本轮范围检查":
                    if case_name == "check_fallback_stale_run_id":
                        raise RuntimeError("check timed out")
                    ledger_rid = "run-old-stale" if case_name == "check_stale_ledger_run_id" else run_id
                    ledger_sha = wrong_sha if case_name == "check_wrong_version_sha" else h_v02
                    (dump_p / "model-verification.json").write_text(
                        json.dumps({
                            "schema_version": 2,
                            "run_id": ledger_rid,
                            "final_status": "pass",
                            "final_model_path": v02_rel,
                            "final_model_sha256": ledger_sha,
                        }),
                        encoding="utf-8",
                    )
                    return {
                        "files": [f"{dump_rel}/model-check.md", f"{dump_rel}/model-verification.json"],
                        "summary": "checked",
                        "readable": True,
                        "final_status": "pass",
                        "model_sha256": wrong_sha if case_name == "check_wrong_version_sha" else h_v02,
                        "actionable_count": 0,
                        "actionable_issues": [],
                        "missing_required_sheets": [],
                        "remaining_issues_path": None,
                    }
                if lbl == "模型变动拆解":
                    if case_name == "delta_fallback_wrong_version":
                        raise RuntimeError("delta timed out")
                    return {"files": [f"{r_rel}/model-delta.md"], "summary": "delta ok"}
                if lbl == "写入降级账本":
                    (dump_p / "remaining-issues.md").write_text("- open issue\n", encoding="utf-8")
                    if case_name == "check_fallback_stale_run_id":
                        (dump_p / "model-verification.json").write_text(
                            json.dumps({
                                "schema_version": 2,
                                "run_id": "run-old-stale",
                                "final_status": "delivered_with_open_issues",
                                "final_model_path": v02_rel,
                                "final_model_sha256": h_v02,
                                "remaining_issues_path": f"{dump_rel}/remaining-issues.md",
                            }),
                            encoding="utf-8",
                        )
                        return {
                            "files": [f"{dump_rel}/model-verification.json", f"{dump_rel}/remaining-issues.md"],
                            "summary": "stale fb",
                            "final_status": "delivered_with_open_issues",
                            "model_sha256": h_v02,
                            "run_id": "run-old-stale",
                        }
                    if case_name == "delta_fallback_wrong_version":
                        (dump_p / "model-verification.json").write_text(
                            json.dumps({
                                "schema_version": 2,
                                "run_id": run_id,
                                "final_status": "delivered_with_open_issues",
                                "final_model_path": "model/PDD-model-v01.xlsx",
                                "final_model_sha256": base_sha,
                                "remaining_issues_path": f"{dump_rel}/remaining-issues.md",
                            }),
                            encoding="utf-8",
                        )
                        return {
                            "files": [f"{dump_rel}/model-verification.json", f"{dump_rel}/remaining-issues.md"],
                            "summary": "wrong version fb",
                            "final_status": "delivered_with_open_issues",
                            "model_sha256": base_sha,
                            "run_id": run_id,
                        }
                raise AssertionError(f"unexpected label {lbl!r}")

            def phase(self, title: str) -> None:
                pass

            def log(self, message: str) -> None:
                pass

            def last_dispatch_error(self, label: str) -> dict[str, Any] | None:
                return None

            async def probe_model_candidate(self, spec: dict[str, Any]) -> dict[str, Any]:
                return await probe_model_candidate(backend, spec)

        params = {
            "workspaceDir": ".",
            "ticker": "PDD",
            "company": "PDD Holdings",
            "researchDir": r_rel,
            "progressPath": f"{r_rel}/.progress.json",
            "workflow": "earnings-deep-update",
            "mode": "update",
            "modelPath": "model/PDD-model-v01.xlsx",
            "deepNotes": True,
            "__run_id": run_id,
            "__workspace_root": str(sub_ws),
        }
        outcome = await run_workflow_script(
            pipe_harness, params, _Host(), WorkflowLimits(memory_limit_mb=64, cpu_budget_s=10.0)
        )
        assert outcome.status == "completed", outcome.error
        return outcome.result

    # 1) Normal check reads another version file -> MUST reject (ok=False)
    r1 = await _run_pipe("check_wrong_version_sha", tmp_path / "p1")
    assert r1["ok"] is False and r1["status"] == "failed_unusable"

    # 2) Normal check leaves stale run_id in on-disk ledger -> MUST reject and keep server run_id
    r2 = await _run_pipe("check_stale_ledger_run_id", tmp_path / "p2")
    assert r2["ok"] is False and r2["status"] == "failed_unusable"
    assert r2["run_id"] == "run-r4-srv-check_stale_ledger_run_id"

    # 3) Check timeout fallback returns old run_id -> MUST reject and NOT overwrite server run_id
    r3 = await _run_pipe("check_fallback_stale_run_id", tmp_path / "p3")
    assert r3["ok"] is False and r3["status"] == "failed_unusable"
    assert r3["run_id"] == "run-r4-srv-check_fallback_stale_run_id"

    # 4) model-delta.md fallback writes ledger for wrong file version -> MUST reject
    r4 = await _run_pipe("delta_fallback_wrong_version", tmp_path / "p4")
    assert r4["ok"] is False and r4["status"] == "failed_unusable"

    # 5) Positive control: matching run_id + path + live sha on disk -> ok=True
    r5 = await _run_pipe("valid_ok", tmp_path / "p5")
    assert r5["ok"] is True and r5["status"] == "pass"

    # 6) reviseModelForReport: normal check reads wrong version OR fallback writes stale run_id -> ok=False!
    async def _run_rev(rev_case: str, sub_ws: Path) -> dict[str, Any]:
        v01 = sub_ws / "model" / "PDD-model-v01.xlsx"
        _make_workbook_with_chart(v01)
        v01_sha = model_fingerprint.file_sha256(v01)
        r_rel = "research/2026-11-28-fc"
        dump_rel = f"{r_rel}/model_dump"
        cm_rel = f"{dump_rel}/coord_map.json"
        v02_rel = "model/PDD-model-v02.xlsx"
        v02 = sub_ws / v02_rel
        run_id = f"run-r4-rev-{rev_case}"
        backend = SimpleNamespace(workspace_dir=str(sub_ws))

        ed = model_edit.apply_edit_plan(
            baseline_path=v01,
            ticker="PDD",
            plan={"cell_edits": [{"sheet": "Model - PDD", "cell": "M5", "value": 124000}]},
            output_path=v02,
            workspace_dir=sub_ws,
            coord_map_out=sub_ws / cm_rel,
            skip_recalc=True,
            mode="update",
            run_id=run_id,
        )
        h_v02 = ed["candidate_sha256"]

        class _RevHost:
            allow_modeling_host_calls = True

            async def agent(self, prompt: str, opts: dict[str, Any]) -> Any:
                lbl = str(opts.get("label") or "")
                dump_p = sub_ws / dump_rel
                dump_p.mkdir(parents=True, exist_ok=True)
                if lbl == "计算联动新路径":
                    return {"files": [f"{dump_rel}/rev-planned.json"], "summary": "next", "next_path": v02_rel}
                if lbl == "模型联动修订":
                    return {"files": [v02_rel, cm_rel], "summary": "edited", "changed": True, "model_path": v02_rel, "model_sha256": h_v02, "recalc_status": "ok"}
                if lbl == "模型联动差异刷新":
                    return {"files": [f"{dump_rel}/consensus-diff.md", f"{dump_rel}/consensus-diff.json"], "summary": "diff", "consensus_diff_generated": True}
                if lbl == "核验差异表落盘":
                    return {"path": f"{dump_rel}/consensus-diff.json", "json_ok": True, "md_ok": True, "matched": True}
                if lbl == "模型联动报告同步":
                    return {"files": ["drafts/2026-11-28-memo.md"], "summary": "synced", "report_sha256": "c" * 64}
                if lbl == "核验报告同步落盘":
                    return {"path": "drafts/2026-11-28-memo.md", "exists": True, "synced": True, "report_sha256": "c" * 64}
                if lbl == "模型联动修订检查":
                    if rev_case == "rev_fallback_stale_rid":
                        raise RuntimeError("rev check timed out")
                    (dump_p / "model-verification.json").write_text(
                        json.dumps({
                            "schema_version": 2,
                            "run_id": run_id,
                            "final_status": "pass",
                            "final_model_path": v02_rel,
                            "final_model_sha256": v01_sha if rev_case == "rev_check_wrong_sha" else h_v02,
                        }),
                        encoding="utf-8",
                    )
                    return {
                        "files": [f"{dump_rel}/model-check.md", f"{dump_rel}/model-verification.json"],
                        "summary": "rev checked",
                        "readable": True,
                        "final_status": "pass",
                        "model_sha256": v01_sha if rev_case == "rev_check_wrong_sha" else h_v02,
                        "actionable_count": 0,
                        "actionable_issues": [],
                        "missing_required_sheets": [],
                        "remaining_issues_path": None,
                    }
                if lbl == "写入降级账本":
                    (dump_p / "remaining-issues.md").write_text("- rev timeout\n", encoding="utf-8")
                    (dump_p / "model-verification.json").write_text(
                        json.dumps({
                            "schema_version": 2,
                            "run_id": "run-old-rev",
                            "final_status": "delivered_with_open_issues",
                            "final_model_path": v02_rel,
                            "final_model_sha256": h_v02,
                            "remaining_issues_path": f"{dump_rel}/remaining-issues.md",
                        }),
                        encoding="utf-8",
                    )
                    return {
                        "files": [f"{dump_rel}/model-verification.json", f"{dump_rel}/remaining-issues.md"],
                        "summary": "fb",
                        "final_status": "delivered_with_open_issues",
                        "model_sha256": h_v02,
                        "run_id": "run-old-rev",
                    }
                raise AssertionError(f"unexpected label {lbl!r}")

            def phase(self, title: str) -> None:
                pass

            def log(self, message: str) -> None:
                pass

            def last_dispatch_error(self, label: str) -> dict[str, Any] | None:
                return None

            async def probe_model_candidate(self, spec: dict[str, Any]) -> dict[str, Any]:
                return await probe_model_candidate(backend, spec)

        params = {
            "workspaceDir": ".",
            "ticker": "PDD",
            "researchDir": r_rel,
            "progressPath": f"{r_rel}/.progress.json",
            "workflow": "full-coverage",
            "mode": "update",
            "currentModelPath": "model/PDD-model-v01.xlsx",
            "currentModelSha256": v01_sha,
            "reportPath": "drafts/2026-11-28-memo.md",
            "reviewFeedback": "adjust Q4",
            "__run_id": run_id,
            "__workspace_root": str(sub_ws),
        }
        outcome = await run_workflow_script(
            rev_harness, params, _RevHost(), WorkflowLimits(memory_limit_mb=64, cpu_budget_s=10.0)
        )
        assert outcome.status == "completed", outcome.error
        return outcome.result

    rv1 = await _run_rev("rev_check_wrong_sha", tmp_path / "rv1")
    assert rv1["ok"] is False and rv1["status"] == "failed_unusable"
    rv2 = await _run_rev("rev_fallback_stale_rid", tmp_path / "rv2")
    assert rv2["ok"] is False and rv2["status"] == "failed_unusable"
    assert rv2["runId"] == "run-r4-rev-rev_fallback_stale_rid"
    rv3 = await _run_rev("rev_valid_ok", tmp_path / "rv3")
    assert rv3["ok"] is True and rv3["status"] == "pass"


# ---------------------------------------------------------------------------
# Item 3: Cleanup deletes ONLY verified superseded rounds in ledger["rounds"]
# ---------------------------------------------------------------------------

def test_r4_cleanup_only_deletes_verified_superseded_rounds_never_side_receipts_or_knowledge_registered(
    tmp_path: Path,
) -> None:
    """Item 3: candidates appearing ONLY in side publish receipts (even with matching
    `run_id` and hash), or registered in `data/models.json`, or whose hash/receipt
    does not match `ledger["rounds"]`, are NEVER deleted."""
    ws = tmp_path
    model_dir = ws / "model"
    model_dir.mkdir(parents=True, exist_ok=True)
    rdir = ws / "research" / "2026-11-28-model-PDD"
    dump_dir = rdir / "model_dump"
    dump_dir.mkdir(parents=True, exist_ok=True)
    run_id = "run-r4-clean"

    base_v01 = model_dir / "PDD-model-v01.xlsx"
    superseded_v02 = model_dir / "PDD-model-v02.xlsx"
    knowledge_v03 = model_dir / "PDD-model-v03.xlsx"
    side_receipt_v04 = model_dir / "PDD-model-v04.xlsx"
    hash_drift_v05 = model_dir / "PDD-model-v05.xlsx"
    final_v06 = model_dir / "PDD-model-v06.xlsx"
    for p in (base_v01, superseded_v02, knowledge_v03, side_receipt_v04, hash_drift_v05, final_v06):
        _make_workbook_with_chart(p)

    # Give each file a valid publish receipt for THIS same run_id
    for p in (superseded_v02, knowledge_v03, side_receipt_v04, hash_drift_v05, final_v06):
        rcpt = model_edit.publish_receipt_path(p)
        rcpt.write_text(
            json.dumps({
                "run_id": run_id,
                "candidate_path": p.relative_to(ws).as_posix(),
                "candidate_sha256": model_fingerprint.file_sha256(p),
            }),
            encoding="utf-8",
        )

    # Register knowledge_v03 and final_v06 in data/models.json
    (ws / "data").mkdir(parents=True, exist_ok=True)
    (ws / "data" / "models.json").write_text(
        json.dumps({
            "schema_version": 1,
            "current": "v06",
            "versions": [
                {"id": "v03", "path": "model/PDD-model-v03.xlsx"},
                {"id": "v06", "path": "model/PDD-model-v06.xlsx"},
            ],
        }),
        encoding="utf-8",
    )

    final_sha = model_fingerprint.file_sha256(final_v06)
    (dump_dir / "model-verification.json").write_text(
        json.dumps({
            "schema_version": 2,
            "run_id": run_id,
            "baseline_path": "model/PDD-model-v01.xlsx",
            "final_status": "pass",
            "final_model_path": "model/PDD-model-v06.xlsx",
            "final_model_sha256": final_sha,
            "rounds": [
                {
                    "round_index": 1,
                    "run_id": run_id,
                    "candidate_path": "model/PDD-model-v02.xlsx",
                    "model_sha256": model_fingerprint.file_sha256(superseded_v02),
                },
                {
                    "round_index": 2,
                    "run_id": run_id,
                    "candidate_path": "model/PDD-model-v03.xlsx",
                    "model_sha256": model_fingerprint.file_sha256(knowledge_v03),
                },
                {
                    "round_index": 3,
                    "run_id": run_id,
                    "candidate_path": "model/PDD-model-v05.xlsx",
                    "model_sha256": "f" * 64,  # hash drift vs disk!
                },
                {
                    "round_index": 4,
                    "run_id": run_id,
                    "candidate_path": "model/PDD-model-v06.xlsx",
                    "model_sha256": final_sha,
                },
            ],
        }),
        encoding="utf-8",
    )

    res = model_edit.cleanup_round_artifacts(ws, rdir, expected_run_id=run_id)
    assert res["status"] == "ok"
    # ONLY superseded_v02 (+ its receipt) is deleted
    assert not superseded_v02.exists()
    assert not model_edit.publish_receipt_path(superseded_v02).exists()
    # Side-receipt-only candidate (v04) and its receipt are PRESERVED!
    assert side_receipt_v04.exists()
    assert model_edit.publish_receipt_path(side_receipt_v04).exists()
    # Knowledge-registered (v03), hash-drifted (v05), baseline (v01), and final (v06) are ALL PRESERVED!
    assert knowledge_v03.exists()
    assert hash_drift_v05.exists()
    assert base_v01.exists()
    assert final_v06.exists()


# ---------------------------------------------------------------------------
# Item 4: Resumed fix loop keeps unchanged verified pair, rejects changed disk
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_r4_resume_fix_exit_without_write_preserves_verified_pair_and_rejects_changed_disk(
    tmp_path: Path,
) -> None:
    """Item 4:
    - Case A: `run-2` resumed from `run-1` (Stage 2a replayed from `run-1`). Fix child
      exits due to quota/timeout BEFORE touching disk -> pair unchanged -> keeps candidate
      and degrades cleanly to `delivered_with_open_issues`.
    - Case B: same resumed run, fix child mutates workbook on disk without producing a
      fresh `run-2` publish receipt -> disk changed -> rejected as `failed_unusable`."""
    from ptc_agent.agent.middleware.background_subagent.workflow.engine import (
        WorkflowLimits,
        run_workflow_script,
    )
    from ptc_agent.agent.middleware.background_subagent.workflow.prebuilt import (
        read_assembled_workflow_file,
    )
    from src.dalton.workflows.modeling_probe import probe_model_candidate

    script = read_assembled_workflow_file(REPO_ROOT / "workflows" / "company-model" / "workflow.js")

    async def _run_resumed_fix(case_name: str, sub_ws: Path) -> dict[str, Any]:
        base = sub_ws / "model" / "PDD-model-v01.xlsx"
        _make_workbook_with_chart(base)
        base_sha = model_fingerprint.file_sha256(base)
        r_rel = "research/2026-11-28-model-PDD"
        dump_rel = f"{r_rel}/model_dump"
        cm_rel = f"{dump_rel}/coord_map.json"
        v02_rel = "model/PDD-model-v02.xlsx"
        v02 = sub_ws / v02_rel

        run1 = "run-r4-anc-1"
        run2 = "run-r4-res-2"
        run1_rel = f".agents/threads/t1111111/workflows/{run1}"
        run2_rel = f".agents/threads/t1111111/workflows/{run2}"
        (sub_ws / run1_rel).mkdir(parents=True, exist_ok=True)
        (sub_ws / run2_rel / "journal").mkdir(parents=True, exist_ok=True)
        (sub_ws / run1_rel / "status.json").write_text(
            json.dumps({"run_id": run1, "name": "company-model", "status": "failed"}),
            encoding="utf-8",
        )
        # Stage 2a was replayed from run1; 模型修改 1 was NOT replayed (fresh failure in run2)
        (sub_ws / run2_rel / "journal" / "模型构建与落盘.json").write_text(
            json.dumps({"dispatches": [{"status": "ok", "resumed_from": run1_rel}]}),
            encoding="utf-8",
        )
        (sub_ws / run2_rel / "journal" / "模型修改_1.json").write_text(
            json.dumps({"dispatches": [{"status": "error", "error": "HTTP 402 quota_exceeded"}]}),
            encoding="utf-8",
        )

        # Candidate + coord_map + publish receipt were written by ancestor run1
        ed = model_edit.apply_edit_plan(
            baseline_path=base,
            ticker="PDD",
            plan={"cell_edits": [{"sheet": "Model - PDD", "cell": "M5", "value": 122000}]},
            output_path=v02,
            workspace_dir=sub_ws,
            coord_map_out=sub_ws / cm_rel,
            skip_recalc=True,
            mode="update",
            run_id=run1,
        )
        h1 = ed["candidate_sha256"]
        backend = SimpleNamespace(workspace_dir=str(sub_ws))

        class _Host:
            allow_modeling_host_calls = True

            async def agent(self, prompt: str, opts: dict[str, Any]) -> Any:
                lbl = str(opts.get("label") or "")
                dump_p = sub_ws / dump_rel
                dump_p.mkdir(parents=True, exist_ok=True)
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
                        "summary": "replayed build",
                        "candidate_path": v02_rel,
                        "model_sha256": h1,
                        "recalc_status": "ok",
                    }
                if lbl == "一致预期对照":
                    return {
                        "files": [v02_rel, f"{dump_rel}/consensus-diff.md", f"{dump_rel}/consensus-diff.json"],
                        "summary": "cons",
                        "candidate_path": v02_rel,
                        "model_sha256": h1,
                        "recalc_status": "ok",
                        "consensus_status": "ok",
                        "consensus_diff_generated": True,
                    }
                if lbl == "模型本轮范围检查":
                    (dump_p / "remaining-issues.md").write_text("- [C03] 1 actionable\n", encoding="utf-8")
                    (dump_p / "model-verification.json").write_text(
                        json.dumps({
                            "schema_version": 2,
                            "run_id": run2,
                            "final_status": "delivered_with_open_issues",
                            "final_model_path": v02_rel,
                            "final_model_sha256": h1,
                            "remaining_issues_path": f"{dump_rel}/remaining-issues.md",
                        }),
                        encoding="utf-8",
                    )
                    return {
                        "files": [f"{dump_rel}/model-check.md", f"{dump_rel}/model-verification.json", f"{dump_rel}/remaining-issues.md"],
                        "summary": "1 actionable",
                        "readable": True,
                        "final_status": "delivered_with_open_issues",
                        "model_sha256": h1,
                        "actionable_count": 1,
                        "actionable_issues": ["[C03] 1 actionable"],
                        "missing_required_sheets": [],
                        "remaining_issues_path": f"{dump_rel}/remaining-issues.md",
                    }
                if lbl == "模型修改 1":
                    if case_name == "changed_without_new_receipt":
                        wb = openpyxl.load_workbook(v02)
                        wb["Model - PDD"]["M5"] = 199000
                        wb.save(v02)
                        wb.close()
                    raise RuntimeError("HTTP 402 quota_exceeded before writing")
                if lbl == "写入降级账本":
                    live_sha = model_fingerprint.file_sha256(v02)
                    (dump_p / "remaining-issues.md").write_text("- fix quota degraded\n", encoding="utf-8")
                    (dump_p / "model-verification.json").write_text(
                        json.dumps({
                            "schema_version": 2,
                            "run_id": run2,
                            "final_status": "delivered_with_open_issues",
                            "final_model_path": v02_rel,
                            "final_model_sha256": live_sha,
                            "remaining_issues_path": f"{dump_rel}/remaining-issues.md",
                        }),
                        encoding="utf-8",
                    )
                    return {
                        "files": [f"{dump_rel}/model-verification.json", f"{dump_rel}/remaining-issues.md"],
                        "summary": "degraded ledger",
                        "final_status": "delivered_with_open_issues",
                        "model_sha256": live_sha,
                        "run_id": run2,
                    }
                raise AssertionError(f"unexpected label {lbl!r}")

            def phase(self, title: str) -> None:
                pass

            def log(self, message: str) -> None:
                pass

            def last_dispatch_error(self, label: str) -> dict[str, Any] | None:
                if label == "模型修改 1":
                    return {"status": "error", "error": "HTTP 402 quota_exceeded", "category": "quota_exhausted"}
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
            "__run_id": run2,
            "__run_dir": run2_rel,
            "__resumed_from": run1_rel,
            "__workspace_root": str(sub_ws),
        }
        outcome = await run_workflow_script(
            script, params, _Host(), WorkflowLimits(memory_limit_mb=64, cpu_budget_s=10.0)
        )
        assert outcome.status == "completed", outcome.error
        return {"res": outcome.result, "h1": h1, "run2": run2}

    # Case A: fix exited before writing (disk pair unchanged) -> preserved & degraded delivery!
    out_unchanged = await _run_resumed_fix("unchanged_disk", tmp_path / "case_unchanged")
    assert out_unchanged["res"]["ok"] is True
    assert out_unchanged["res"]["status"] == "delivered_with_open_issues"
    assert out_unchanged["res"]["model_sha256"] == out_unchanged["h1"]
    assert out_unchanged["res"]["run_id"] == out_unchanged["run2"]
    assert "fix" in out_unchanged["res"]["failed_stages"]

    # Case B: disk changed during fix without new run2 publish evidence -> failed_unusable!
    out_changed = await _run_resumed_fix("changed_without_new_receipt", tmp_path / "case_changed")
    assert out_changed["res"]["ok"] is False
    assert out_changed["res"]["status"] == "failed_unusable"


# ---------------------------------------------------------------------------
# Item 5: Normalized absolute path comparison anchored to host workspace root
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_r4_bound_path_requires_normalized_workspace_root_rejects_same_name_in_other_dir() -> None:
    """Item 5: `_mSameBoundPath` / `_mHasPath` resolve absolute paths against the
    host-provided `__workspace_root` and compare normalized full paths — never
    matching a same-name file in another workspace or temporary directory."""
    from ptc_agent.agent.middleware.background_subagent.workflow.engine import (
        WorkflowLimits,
        run_workflow_script,
    )

    stages_src = (REPO_ROOT / "workflows" / "_shared" / "modeling_stages.js").read_text(encoding="utf-8")
    probe_js = (
        stages_src
        + """
const boundModel = 'model/PDD-model-v02.xlsx'
const boundLedger = 'research/2026-11-28-model-PDD/model_dump/model-verification.json'
return {
  same_exact_abs: _mSameBoundPath('/ws/team-a/model/PDD-model-v02.xlsx', boundModel, '.'),
  same_dot_slash_abs: _mSameBoundPath('/ws/team-a/./model//PDD-model-v02.xlsx', boundModel, '.'),
  same_rel: _mSameBoundPath('./model/PDD-model-v02.xlsx', boundModel, '.'),
  other_tmp_same_suffix: _mSameBoundPath('/tmp/other/model/PDD-model-v02.xlsx', boundModel, '.'),
  other_ws_same_suffix: _mSameBoundPath('/ws/team-b/model/PDD-model-v02.xlsx', boundModel, '.'),
  nested_subdir_same_suffix: _mSameBoundPath('/ws/team-a/nested/model/PDD-model-v02.xlsx', boundModel, '.'),
  traversal_escape: _mSameBoundPath('/ws/team-a/../team-b/model/PDD-model-v02.xlsx', boundModel, '.'),
  has_ledger_other_dir: _mHasPath(['/tmp/other/research/2026-11-28-model-PDD/model_dump/model-verification.json'], boundLedger, '.'),
  has_ledger_real_dir: _mHasPath(['/ws/team-a/research/2026-11-28-model-PDD/model_dump/model-verification.json'], boundLedger, '.'),
}
"""
    )

    class _NoopHost:
        allow_modeling_host_calls = False

        async def agent(self, prompt: str, opts: dict[str, Any]) -> Any:
            return None

        def phase(self, title: str) -> None:
            pass

        def log(self, message: str) -> None:
            pass

    outcome = await run_workflow_script(
        probe_js,
        {"__workspace_root": "/ws/team-a"},
        _NoopHost(),
        WorkflowLimits(memory_limit_mb=64, cpu_budget_s=5.0),
    )
    assert outcome.status == "completed", outcome.error
    res = outcome.result
    assert res["same_exact_abs"] is True
    assert res["same_dot_slash_abs"] is True
    assert res["same_rel"] is True
    assert res["other_tmp_same_suffix"] is False
    assert res["other_ws_same_suffix"] is False
    assert res["nested_subdir_same_suffix"] is False
    assert res["traversal_escape"] is False
    assert res["has_ledger_other_dir"] is False
    assert res["has_ledger_real_dir"] is True

    # Without __workspace_root, absolute paths are never matched by suffix
    outcome_no_root = await run_workflow_script(
        probe_js,
        {},
        _NoopHost(),
        WorkflowLimits(memory_limit_mb=64, cpu_budget_s=5.0),
    )
    assert outcome_no_root.status == "completed", outcome_no_root.error
    assert outcome_no_root.result["same_exact_abs"] is False
    assert outcome_no_root.result["other_tmp_same_suffix"] is False
    assert outcome_no_root.result["same_rel"] is True


# ---------------------------------------------------------------------------
# Item 6: Complete manual continuation for full-coverage & earnings-deep-update
# ---------------------------------------------------------------------------

def _write_two_round_language_sidecar(path: Path) -> None:
    sha = hashlib.sha256(path.read_text(encoding="utf-8").encode("utf-8")).hexdigest()
    sidecar = Path(f"{path}.language.json")
    sidecar.write_text(
        json.dumps({
            "rounds": [
                {"round": 1, "draft_sha256": sha, "checked_at": "2026-11-28T10:00:00Z"},
                {"round": 2, "draft_sha256": sha, "checked_at": "2026-11-28T10:05:00Z"},
            ]
        }),
        encoding="utf-8",
    )


def _write_valid_audit_sidecar(draft_path: Path) -> None:
    sha = hashlib.sha256(draft_path.read_text(encoding="utf-8").encode("utf-8")).hexdigest()
    audit_path = draft_path.with_name(draft_path.name[:-3] + ".audit.md")
    audit_path.write_text(
        f"<!-- draft_sha256: {sha} -->\n"
        f"# 核验报告\n"
        f"- draft_sha256: `{sha}`\n"
        f"- FAIL: 0\n"
        f"- PASS: 10\n",
        encoding="utf-8",
    )


def _write_valid_manual_review_json(review_path: Path, draft_path: Path) -> None:
    sha = hashlib.sha256(draft_path.read_text(encoding="utf-8").encode("utf-8")).hexdigest()
    items = [{"check": i, "result": "pass", "reason": "ok", "lines": []} for i in range(1, 10)]
    review_path.write_text(
        json.dumps({
            "verdict": "pass",
            "summary": "all 9 review checks passed",
            "items": items,
            "must_fix": [],
            "nice_to_have": [],
            "draft_sha256": sha,
        }),
        encoding="utf-8",
    )


@pytest.mark.asyncio
async def test_r4_full_coverage_terminated_run_manual_continuation_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 6 (full-coverage): terminated (`failed`) run with `run_id` + `manual=True`
    shares one verified run context across model ledger, mode check, review gate,
    and language review gate (`done=True`). Same failed run without `manual=True`
    or a `running` run with `manual=True` are strictly rejected."""
    from src.dalton.tools import check_done_tools

    ws = tmp_path
    r_rel = "research/2026-11-28-fc"
    rdir = ws / r_rel
    rdir.mkdir(parents=True, exist_ok=True)
    drafts_dir = ws / "drafts"
    drafts_dir.mkdir(parents=True, exist_ok=True)

    # Symlink dalton-model scripts & create minimal stub validators for full-coverage scripts
    dm_link = ws / ".agents" / "skills" / "dalton-model"
    dm_link.mkdir(parents=True, exist_ok=True)
    (dm_link / "scripts").symlink_to(SCRIPTS_DIR)

    fc_scripts = ws / ".agents" / "skills" / "dalton-full-coverage" / "scripts"
    fc_scripts.mkdir(parents=True, exist_ok=True)
    for stub_name in ("facts.py", "research_structure.py", "validate_memo.py"):
        (fc_scripts / stub_name).write_text("import sys\nsys.exit(0)\n", encoding="utf-8")

    # Stage artifacts + two-round language review sidecars
    facts_p = rdir / "facts.md"
    facts_p.write_text(("facts line\n" * 60) + "\n<!-- FACTS-LEDGER -->\n", encoding="utf-8")
    q_p = rdir / "questions.md"
    q_p.write_text("question agenda\n" * 30, encoding="utf-8")
    for branch in ("ea.md", "eb.md", "ec.md", "ed.md"):
        bp = rdir / branch
        bp.write_text(("evidence branch content\n" * 20) + "\n<!-- 完成 -->\n", encoding="utf-8")
        _write_two_round_language_sidecar(bp)
    _write_two_round_language_sidecar(facts_p)
    _write_two_round_language_sidecar(q_p)

    # Full-coverage model workbook + terminal ledger bound to the terminated run_id
    cand = ws / "model" / "PDD-model-v02.xlsx"
    _make_full_coverage_update_workbook(cand)
    run_id = "fc-failed-r4"
    thread_id = "t8888888"

    failed_dir = ws / ".agents" / "threads" / thread_id / "workflows" / run_id
    (failed_dir / "journal").mkdir(parents=True, exist_ok=True)
    (failed_dir / "status.json").write_text(
        json.dumps({"run_id": run_id, "name": "full-coverage", "status": "failed", "updated_at": time.time()}),
        encoding="utf-8",
    )
    (failed_dir / "args.json").write_text(
        json.dumps({"ticker": "PDD", "as_of": "2026-11-28", "workspace_dir": "."}),
        encoding="utf-8",
    )
    (failed_dir / "journal" / "建模准备.json").write_text(
        json.dumps({
            "dispatches": [
                {
                    "seq": 1,
                    "label": "建模准备",
                    "status": "ok",
                    "recorded_at": time.time() - 60,
                    "result": {"mode": "update", "files": [f"{r_rel}/facts.md"]},
                }
            ]
        }),
        encoding="utf-8",
    )

    running_dir = ws / ".agents" / "threads" / thread_id / "workflows" / "fc-running-r4"
    running_dir.mkdir(parents=True, exist_ok=True)
    (running_dir / "status.json").write_text(
        json.dumps({"run_id": "fc-running-r4", "name": "full-coverage", "status": "running", "updated_at": time.time()}),
        encoding="utf-8",
    )

    model_check.write_fallback_ledger(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir,
        candidate_path=cand,
        kind="modeling",
        failed_stages=["check", "consensus"],
        run_id=run_id,
        workflow="full-coverage",
        mode="update",
    )

    memo_p = drafts_dir / "2026-11-28-memo.md"
    memo_p.write_text("# PDD Full Coverage Memo\n" + ("analysis paragraph\n" * 40), encoding="utf-8")
    _write_two_round_language_sidecar(memo_p)
    _write_valid_audit_sidecar(memo_p)
    _write_valid_manual_review_json(rdir / "review.json", memo_p)
    (rdir / "knowledge-revision.json").write_text(
        json.dumps({"version": 1, "updates": ["thesis", "models"], "note": "manual continuation" * 3}),
        encoding="utf-8",
    )

    backend = _ExecBackend(ws)

    kv_stub = create_autospec(check_done_tools._check_knowledge_versions, side_effect=lambda _w, docs, _s: {d: True for d in docs})
    verdict_stub = create_autospec(check_done_tools._check_verdicts, return_value=[{"word": "NO_CHANGE"}])
    draft_stub = create_autospec(check_done_tools._check_draft_sidecar, return_value="")
    monkeypatch.setattr(check_done_tools, "_check_knowledge_versions", kv_stub)
    monkeypatch.setattr(check_done_tools, "_check_verdicts", verdict_stub)
    monkeypatch.setattr(check_done_tools, "_check_draft_sidecar", draft_stub)
    monkeypatch.setattr(
        "src.dalton.workflows.company_routing.routing_hint_for_check",
        create_autospec(
            __import__("src.dalton.workflows.company_routing", fromlist=["routing_hint_for_check"]).routing_hint_for_check,
            return_value=None,
        ),
    )

    # 1) Terminated full-coverage run WITH manual=True -> PASSES all gates (incl. language review)!
    res_ok = await check_done_tools.run_check_done(
        workflow="full-coverage",
        params={"ticker": "PDD", "workspace_dir": ".", "as_of": "2026-11-28", "manual": True},
        backend=backend,
        workspace_id="ws-fc-r4",
        run_id=run_id,
        thread_id=thread_id,
    )
    assert res_ok["done"] is True, res_ok["missing"]

    # 2) Same failed run WITHOUT manual=True -> REJECTED!
    res_no_manual = await check_done_tools.run_check_done(
        workflow="full-coverage",
        params={"ticker": "PDD", "workspace_dir": ".", "as_of": "2026-11-28"},
        backend=backend,
        workspace_id="ws-fc-r4",
        run_id=run_id,
        thread_id=thread_id,
    )
    assert res_no_manual["done"] is False
    assert any("非 completed" in m for m in res_no_manual["missing"])

    # 3) Running run WITH manual=True -> STILL REJECTED!
    res_running = await check_done_tools.run_check_done(
        workflow="full-coverage",
        params={"ticker": "PDD", "workspace_dir": ".", "as_of": "2026-11-28", "manual": True},
        backend=backend,
        workspace_id="ws-fc-r4",
        run_id="fc-running-r4",
        thread_id=thread_id,
    )
    assert res_running["done"] is False


@pytest.mark.asyncio
async def test_r4_earnings_deep_update_terminated_run_manual_continuation_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 6 (earnings-deep-update): terminated (`failed`) run with `run_id` + `manual=True`
    shares one verified run context across args validation, model ledger + verify-done,
    review gate, language review gate, and push draft gate (`done=True`)."""
    from src.dalton.tools import check_done_tools

    ws = tmp_path
    r_rel = "research/2026-11-28-deep-2026Q3"
    rdir = ws / r_rel
    rdir.mkdir(parents=True, exist_ok=True)
    drafts_dir = ws / "drafts"
    drafts_dir.mkdir(parents=True, exist_ok=True)
    push_dir = ws / "research" / "push"
    push_dir.mkdir(parents=True, exist_ok=True)

    dm_link = ws / ".agents" / "skills" / "dalton-model"
    dm_link.mkdir(parents=True, exist_ok=True)
    (dm_link / "scripts").symlink_to(SCRIPTS_DIR)

    base = ws / "model" / "PDD-model-v01.xlsx"
    cand = ws / "model" / "PDD-model-v02.xlsx"
    _make_workbook_with_chart(base)
    _make_workbook_with_chart(cand)

    run_id = "deep-failed-r4"
    thread_id = "t7777777"
    failed_dir = ws / ".agents" / "threads" / thread_id / "workflows" / run_id
    (failed_dir / "journal").mkdir(parents=True, exist_ok=True)
    (failed_dir / "status.json").write_text(
        json.dumps({"run_id": run_id, "name": "earnings-deep-update", "status": "failed", "updated_at": time.time()}),
        encoding="utf-8",
    )
    (failed_dir / "args.json").write_text(
        json.dumps({
            "ticker": "PDD",
            "quarter": "2026Q3",
            "workspace_dir": ".",
            "release_date": "2026-11-28",
            "model_path": "model/PDD-model-v01.xlsx",
        }),
        encoding="utf-8",
    )
    now = int(time.time())
    workflow_start = now - 3600
    prior_turn_push_mtime = now - 1800
    closing_turn_start = now - 60

    (failed_dir / "journal" / "建模准备.json").write_text(
        json.dumps({
            "dispatches": [
                {
                    "seq": 1,
                    "label": "建模准备",
                    "status": "ok",
                    "recorded_at": workflow_start,
                    "result": {"files": [f"{r_rel}/mapping.md"]},
                }
            ]
        }),
        encoding="utf-8",
    )

    running_dir = ws / ".agents" / "threads" / thread_id / "workflows" / "deep-running-r4"
    running_dir.mkdir(parents=True, exist_ok=True)
    (running_dir / "status.json").write_text(
        json.dumps({"run_id": "deep-running-r4", "name": "earnings-deep-update", "status": "running", "updated_at": time.time()}),
        encoding="utf-8",
    )

    # All deep-update stage artifacts + two-round language review sidecars
    draft_p = drafts_dir / "2026-11-28-deep-2026Q3.md"
    draft_p.write_text("# PDD 2026Q3 Deep Earnings Update\n" + ("detailed analysis\n" * 40), encoding="utf-8")
    _write_two_round_language_sidecar(draft_p)
    _write_valid_audit_sidecar(draft_p)
    _write_valid_manual_review_json(rdir / "review.json", draft_p)

    for fname, body in (
        ("mapping.md", "mapping line items between filing and model\n" * 5),
        ("model-delta.md", "EPS delta decomposition and valuation changes\n" * 5),
        ("thesis-calibration.md", "thesis calibration details\n" * 10),
        ("management-delta.md", "management commentary delta\n" * 5),
        ("reconcile.md", "reconciliation summary\n" * 5),
    ):
        fp = rdir / fname
        fp.write_text(body, encoding="utf-8")
        _write_two_round_language_sidecar(fp)

    (rdir / "reconcile.json").write_text(
        json.dumps({"right": 5, "wrong": 0, "partial": 0}),
        encoding="utf-8",
    )
    (rdir / "knowledge-revision.json").write_text(
        json.dumps({"version": 1, "updates": ["thesis", "models"], "note": "manual continuation" * 3}),
        encoding="utf-8",
    )
    push_p = push_dir / "2026-11-28-earnings-deep-2026Q3.md"
    push_p.write_text("## 结论\nPDD 2026Q3 earnings push summary.\n" * 5, encoding="utf-8")
    os.utime(push_p, (prior_turn_push_mtime, prior_turn_push_mtime))
    _write_two_round_language_sidecar(push_p)

    model_check.write_fallback_ledger(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir,
        candidate_path=cand,
        baseline_path=base,
        kind="modeling",
        failed_stages=["check", "consensus"],
        run_id=run_id,
        workflow="earnings-deep-update",
        mode="update",
    )

    backend = _ExecBackend(ws)
    kv_stub = create_autospec(check_done_tools._check_knowledge_versions, side_effect=lambda _w, docs, _s: {d: True for d in docs})
    verdict_stub = create_autospec(check_done_tools._check_verdicts, return_value=[{"word": "NO_CHANGE"}])
    draft_stub = create_autospec(check_done_tools._check_draft_sidecar, return_value="")
    # Closing conversation turn started AFTER push_p was written in the prior turn
    push_since_stub = create_autospec(check_done_tools._push_draft_since_epoch, return_value=closing_turn_start)
    monkeypatch.setattr(check_done_tools, "_check_knowledge_versions", kv_stub)
    monkeypatch.setattr(check_done_tools, "_check_verdicts", verdict_stub)
    monkeypatch.setattr(check_done_tools, "_check_draft_sidecar", draft_stub)
    monkeypatch.setattr(check_done_tools, "_push_draft_since_epoch", push_since_stub)
    monkeypatch.setattr(
        "src.dalton.workflows.company_routing.routing_hint_for_check",
        create_autospec(
            __import__("src.dalton.workflows.company_routing", fromlist=["routing_hint_for_check"]).routing_hint_for_check,
            return_value=None,
        ),
    )

    base_params = {
        "ticker": "PDD",
        "quarter": "2026Q3",
        "workspace_dir": ".",
        "release_date": "2026-11-28",
        "model_path": "model/PDD-model-v01.xlsx",
    }

    # 1) Terminated earnings-deep-update run WITH manual=True -> PASSES all gates!
    res_ok = await check_done_tools.run_check_done(
        workflow="earnings-deep-update",
        params={**base_params, "manual": True},
        backend=backend,
        workspace_id="ws-deep-r4",
        run_id=run_id,
        thread_id=thread_id,
    )
    assert res_ok["done"] is True, res_ok["missing"]

    # 2) Same failed run WITHOUT manual=True -> REJECTED!
    res_no_manual = await check_done_tools.run_check_done(
        workflow="earnings-deep-update",
        params=base_params,
        backend=backend,
        workspace_id="ws-deep-r4",
        run_id=run_id,
        thread_id=thread_id,
    )
    assert res_no_manual["done"] is False
    assert any("非 completed" in m for m in res_no_manual["missing"])

    # 3) Running run WITH manual=True -> STILL REJECTED!
    res_running = await check_done_tools.run_check_done(
        workflow="earnings-deep-update",
        params={**base_params, "manual": True},
        backend=backend,
        workspace_id="ws-deep-r4",
        run_id="deep-running-r4",
        thread_id=thread_id,
    )
    assert res_running["done"] is False


# ---------------------------------------------------------------------------
# Item 7 & 8: Explicit --manual flag + SKILL.md & modeling-v2.md alignment
# ---------------------------------------------------------------------------

def test_r4_model_check_manual_flag_writes_null_run_id_and_docs_aligned(
    tmp_path: Path,
) -> None:
    """Items 7 & 8:
    - `model_check.py check --manual` and `write-ledger --manual` write `run_id=null`,
      ignoring stale `.progress.json` and stale existing ledgers from another thread,
      and pass `verify-done --manual`.
    - Combining `--manual` with `--run-id` fails cleanly.
    - `SKILL.md` pure-manual examples pass `--manual` for both `check` and `write-ledger`.
    - `modeling-v2.md` states changelog is appended at the end when missing while
      existing sheets keep their position."""
    ws = tmp_path
    cand = ws / "model" / "PDD-model-v02.xlsx"
    _make_workbook_with_chart(cand)
    rdir = ws / "research" / "2026-11-28-model-PDD"
    dump_dir = rdir / "model_dump"
    dump_dir.mkdir(parents=True, exist_ok=True)

    # Seed stale .progress.json and stale ledger from another thread!
    (rdir / ".progress.json").write_text(
        json.dumps({"run_id": "other-thread-run-999", "workflow": "company-model"}),
        encoding="utf-8",
    )
    (dump_dir / "model-verification.json").write_text(
        json.dumps({
            "schema_version": 2,
            "workflow": "company-model",
            "run_id": "other-thread-run-999",
            "rounds": [{"round_index": 1, "run_id": "other-thread-run-999", "candidate_path": "model/OLD.xlsx"}],
            "final_status": "pass",
        }),
        encoding="utf-8",
    )

    # 1) CLI `check --manual` ignores stale .progress.json & ledger -> run_id=null
    rc_chk = model_check.main([
        "check",
        "--workspace", str(ws),
        "--ticker", "PDD",
        "--research-dir", str(rdir),
        "--candidate", str(cand),
        "--workflow", "company-model",
        "--mode", "update",
        "--manual",
    ])
    assert rc_chk == 0
    ledger_chk = json.loads((dump_dir / "model-verification.json").read_text(encoding="utf-8"))
    assert ledger_chk["run_id"] is None
    assert all(r.get("run_id") is None for r in ledger_chk["rounds"])
    vd_chk = model_check.verify_done(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir,
        expected_workflow="company-model",
        manual=True,
    )
    assert vd_chk["ok"] is True, vd_chk["errors"]

    # Re-seed stale ledger with foreign run_id before testing write-ledger --manual
    (dump_dir / "model-verification.json").write_text(
        json.dumps({
            "schema_version": 2,
            "workflow": "company-model",
            "run_id": "other-thread-run-999",
            "rounds": [{"round_index": 1, "run_id": "other-thread-run-999", "candidate_path": "model/OLD.xlsx"}],
            "final_status": "pass",
        }),
        encoding="utf-8",
    )

    # 2) CLI `write-ledger --manual` ignores stale .progress.json & stale ledger -> run_id=null & drops foreign rounds
    rc_wl = model_check.main([
        "write-ledger",
        "--workspace", str(ws),
        "--ticker", "PDD",
        "--research-dir", str(rdir),
        "--candidate", str(cand),
        "--kind", "modeling",
        "--failed-stages", "check,consensus",
        "--workflow", "company-model",
        "--mode", "update",
        "--manual",
    ])
    assert rc_wl == 0
    ledger_wl = json.loads((dump_dir / "model-verification.json").read_text(encoding="utf-8"))
    assert ledger_wl["run_id"] is None
    assert len(ledger_wl["rounds"]) == 1
    assert ledger_wl["rounds"][0]["run_id"] is None
    vd_wl = model_check.verify_done(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir,
        expected_workflow="company-model",
        manual=True,
    )
    assert vd_wl["ok"] is True, vd_wl["errors"]

    # 3) Combining --manual with --run-id fails cleanly
    rc_conflict = model_check.main([
        "write-ledger",
        "--workspace", str(ws),
        "--ticker", "PDD",
        "--research-dir", str(rdir),
        "--candidate", str(cand),
        "--failed-stages", "check",
        "--run-id", "conflict-rid",
        "--manual",
    ])
    assert rc_conflict == 1

    # 4) SKILL.md pure-manual examples include --manual for both check and write-ledger
    skill_text = (REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-model" / "SKILL.md").read_text(encoding="utf-8")
    assert "model_check.py check" in skill_text and "--manual" in skill_text
    assert "model_check.py write-ledger" in skill_text
    manual_sec = skill_text.split("纯手动路径", 1)[1].split("已有工作流运行的续做路径", 1)[0]
    assert "model_check.py check" in manual_sec and "--manual" in manual_sec
    assert "model_check.py write-ledger" in manual_sec and manual_sec.count("--manual") >= 2

    # 5) modeling-v2.md aligns changelog placement with implementation
    doc_text = (REPO_ROOT / "docs" / "dalton" / "features" / "modeling-v2.md").read_text(encoding="utf-8")
    assert "在最前面的 `README & Changelog`" not in doc_text
    assert "变更记录表缺失时追加到工作簿末尾，已有的表保持原位" in doc_text
