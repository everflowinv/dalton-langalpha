"""Modeling v2 P0-b acceptance fixes — round-2 regression tests.

Covers all round-2 review fixes:
1. Bound candidate path & hash immutability across Stage 2b and Fix rounds.
2. Atomic coord_map.json write BEFORE publish receipt + 3-way probe binding.
3. Current .progress.json run_id precedence over stale ledger + SKILL.md alignment.
4. Annual division formula ratio precedence over IS/CF/segment default flow.
5. Sheet insertion index remapping (localSheetId / activeTab / firstSheet) +
   README & Changelog appended at the end.
6. Strict post-delivery cleanup (no fuzzy filename glob, no deleting legacy ledger rounds).
7. Structured quota-fallback eligibility (no fallback on rate_limited; explicit empty-chain
   error; strict HTTP 402 error classification ignoring filenames/durations like model_402.xlsx).
8. Modeling-only host bindings gated to built-in Dalton modeling workflows.
9. Exact changelog sheet alias matching (Exchange Rates is never mistaken for Changelog).
10. engine_safe empty-string normalization across QuickJS async/sync modeling host boundaries.
"""

from __future__ import annotations

import json
import os
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec

import openpyxl
import pytest
from lxml import etree

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DIR = REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-model" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import model_check  # noqa: E402
import model_edit  # noqa: E402
import model_fingerprint  # noqa: E402
import model_xlsx_hooks  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_is_ratio_workbook(path: Path) -> Path:
    """Create a synthetic workbook with IS unit-economics / ratio rows and true flow rows."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Model - PDD"
    ws["A1"] = "(RMB MM)"

    headers = {
        5: "2024",
        6: "2025",
        7: "2026E",
        8: "2027E",
        9: "1Q26",
        10: "2Q26",
        11: "3Q26",
        12: "4Q26E",
    }
    for ci, text in headers.items():
        ws.cell(1, ci, text)

    amt_fmt = "#,##0"
    dec_fmt = "#,##0.00"
    pct_fmt = "0.0%"

    ws.cell(2, 1, "Income statement")

    # Row 10: Total revenues (true flow)
    ws.cell(10, 4, "Total revenues")
    for ci, v in ((5, 390000), (6, 430000), (9, 100000), (10, 105000), (11, 110000), (12, 115000)):
        c = ws.cell(10, ci, v)
        c.number_format = amt_fmt
    ws.cell(10, 7, "=SUM(I10:L10)").number_format = amt_fmt
    ws.cell(10, 8, "=G10*1.1").number_format = amt_fmt

    # Row 11: Total orders (true flow)
    ws.cell(11, 4, "Total orders")
    for ci, v in ((5, 10000), (6, 11000), (9, 2500), (10, 2600), (11, 2700), (12, 2800)):
        c = ws.cell(11, ci, v)
        c.number_format = amt_fmt
    ws.cell(11, 7, "=SUM(I11:L11)").number_format = amt_fmt
    ws.cell(11, 8, "=G11*1.05").number_format = amt_fmt

    # Row 12: Revenue in RMB Bn (constant-divisor scaling flow =G10/1000, NOT ratio!)
    ws.cell(12, 4, "Total revenues (RMB Bn)")
    for ci, v in ((9, 100.0), (10, 105.0), (11, 110.0), (12, 115.0)):
        c = ws.cell(12, ci, v)
        c.number_format = dec_fmt
    ws.cell(12, 7, "=G10/1000").number_format = dec_fmt

    # Row 15: ASP (amount format, annual division =G10/G11 -> MUST be ratio!)
    ws.cell(15, 4, "ASP")
    for ci, v in ((5, 39.0), (6, 39.1), (9, 40.0), (10, 40.4), (11, 40.7), (12, 41.1)):
        c = ws.cell(15, ci, v)
        c.number_format = dec_fmt
    ws.cell(15, 7, "=G10/G11").number_format = dec_fmt
    ws.cell(15, 8, "=H10/H11").number_format = dec_fmt

    # Row 16: AOV (amount format, annual division =G10/G11 -> MUST be ratio!)
    ws.cell(16, 4, "AOV")
    for ci, v in ((5, 45.0), (6, 46.0), (9, 47.0), (10, 47.5), (11, 48.0), (12, 48.5)):
        c = ws.cell(16, ci, v)
        c.number_format = dec_fmt
    ws.cell(16, 7, "=IFERROR(G10/G11,0)").number_format = dec_fmt

    # Row 17: Fulfilled cost per order (unit cost, amount format, annual division -> MUST be ratio!)
    ws.cell(17, 4, "Fulfilled cost per order")
    for ci, v in ((5, 3.2), (6, 3.1), (9, 3.0), (10, 3.0), (11, 2.9), (12, 2.9)):
        c = ws.cell(17, ci, v)
        c.number_format = dec_fmt
    ws.cell(17, 7, "=G20/G11").number_format = dec_fmt

    # Row 20: Fulfillment costs (flow)
    ws.cell(20, 4, "Fulfillment costs")
    for ci, v in ((9, 7500), (10, 7800), (11, 7830), (12, 8120)):
        c = ws.cell(20, ci, v)
        c.number_format = amt_fmt
    ws.cell(20, 7, "=SUM(I20:L20)").number_format = amt_fmt

    # Row 25: ROIC (annual '%' masked by quarterly numeric format -> annual division wins as ratio!)
    ws.cell(25, 4, "ROIC")
    for ci in (5, 6):
        c = ws.cell(25, ci, 0.25)
        c.number_format = pct_fmt
    for ci in (9, 10, 11, 12):
        c = ws.cell(25, ci, 24.5)
        c.number_format = dec_fmt
    ws.cell(25, 7, "=IFERROR(G10/AVERAGE(F10,G10),0)").number_format = pct_fmt

    # Row 26: EV / EBITDA (numeric format, annual division -> MUST be ratio!)
    ws.cell(26, 4, "EV / EBITDA")
    for ci in (5, 6, 9, 10, 11, 12):
        c = ws.cell(26, ci, 12.5)
        c.number_format = dec_fmt
    ws.cell(26, 7, "=G10/G20").number_format = dec_fmt

    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    wb.close()
    return path


def _populate_dummy_caches(xlsx_path: Path) -> None:
    """Populate dummy cached <v> values on formula cells so build/update mode treats workbook as cached."""
    sml = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    with zipfile.ZipFile(xlsx_path, "r") as zin:
        infos = zin.infolist()
        payload = {info.filename: zin.read(info.filename) for info in infos}
    for part in list(payload):
        if not part.startswith("xl/worksheets/sheet") or not part.endswith(".xml"):
            continue
        root = etree.fromstring(payload[part])
        for c_el in root.iter(f"{{{sml}}}c"):
            if c_el.find(f"{{{sml}}}f") is not None:
                model_xlsx_hooks._apply_cached_value(c_el, None, "100")
        payload[part] = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
    with zipfile.ZipFile(xlsx_path, "w") as zout:
        for info in infos:
            zout.writestr(info, payload[info.filename], compress_type=info.compress_type)


# ---------------------------------------------------------------------------
# 1. Bound candidate path & hash immutability in Stage 2b and Fix loop
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_stage2b_and_fix_never_accept_subagent_reported_path_or_hash(
    tmp_path: Path,
) -> None:
    """Subagent self-reported candidate_path and model_sha256 in Stage 2b or Fix
    can NEVER replace the pre-bound candidate path or disk-verified SHA-256."""
    from ptc_agent.agent.middleware.background_subagent.workflow.engine import (
        WorkflowLimits,
        run_workflow_script,
    )
    from ptc_agent.agent.middleware.background_subagent.workflow.prebuilt import (
        read_assembled_workflow_file,
    )
    from src.dalton.workflows.modeling_probe import probe_model_candidate

    ws = tmp_path
    base = ws / "model" / "PDD-model-v01.xlsx"
    _make_is_ratio_workbook(base)
    _populate_dummy_caches(base)
    base_sha = model_fingerprint.file_sha256(base)

    r_rel = "research/2026-11-28-model-PDD"
    dump_dir = ws / r_rel / "model_dump"
    dump_dir.mkdir(parents=True, exist_ok=True)
    cm_path = dump_dir / "coord_map.json"
    v02 = ws / "model" / "PDD-model-v02.xlsx"

    run_id = "run-r2-fixed-path"
    ed = model_edit.apply_edit_plan(
        baseline_path=base,
        ticker="PDD",
        plan={"cell_edits": [{"sheet": "Model - PDD", "cell": "L10", "value": 120000}]},
        output_path=v02,
        workspace_dir=ws,
        coord_map_out=cm_path,
        skip_recalc=True,
        mode="update",
        run_id=run_id,
    )
    v02_sha = ed["candidate_sha256"]

    script = read_assembled_workflow_file(REPO_ROOT / "workflows" / "company-model" / "workflow.js")
    params = {
        "ticker": "PDD",
        "company": "PDD Holdings",
        "workspace_dir": ".",
        "as_of": "2026-11-28",
        "progress_path": f"{r_rel}/.progress.json",
        "mode": "update",
        "model_path": "model/PDD-model-v01.xlsx",
        "__run_id": run_id,
    }
    local_backend = SimpleNamespace(workspace_dir=str(ws))
    check_prompts: list[str] = []

    class Stage2bSpoofHost:
        allow_modeling_host_calls = True

        async def agent(self, prompt: str, opts: dict[str, Any]) -> Any:
            lbl = str(opts.get("label") or "")
            if lbl == "建模准备":
                return {
                    "files": [f"{r_rel}/model_dump/PDD-fingerprint.json"],
                    "summary": "prep ok",
                    "mode": "update",
                    "baseline_path": "model/PDD-model-v01.xlsx",
                    "baseline_sha256": base_sha,
                    "fingerprint_path": f"{r_rel}/model_dump/PDD-fingerprint.json",
                    "consensus_path": "data/consensus/snap.json",
                    "planned_output_path": "model/PDD-model-v02.xlsx",
                }
            if lbl == "模型构建与落盘":
                return {
                    "files": ["model/PDD-model-v02.xlsx", f"{r_rel}/model_dump/coord_map.json"],
                    "summary": "v02 ok",
                    "candidate_path": "model/PDD-model-v02.xlsx",
                    "model_sha256": v02_sha,
                    "recalc_status": "ok",
                }
            if lbl == "一致预期对照":
                # Malicious/buggy subtask tries to swap candidate_path back to old v01 and spoof sha!
                return {
                    "files": [
                        "model/PDD-model-v01.xlsx",
                        f"{r_rel}/model_dump/consensus-diff.md",
                        f"{r_rel}/model_dump/consensus-diff.json",
                    ],
                    "summary": "spoofed old v01",
                    "candidate_path": "model/PDD-model-v01.xlsx",
                    "model_sha256": base_sha,
                    "recalc_status": "ok",
                    "consensus_status": "ok",
                    "consensus_diff_generated": True,
                }
            if lbl == "模型本轮范围检查":
                check_prompts.append(prompt)
                return {
                    "files": [
                        f"{r_rel}/model_dump/model-check.md",
                        f"{r_rel}/model_dump/model-verification.json",
                        f"{r_rel}/model_dump/remaining-issues.md",
                    ],
                    "summary": "checked bound v02",
                    "readable": True,
                    "final_status": "delivered_with_open_issues",
                    "model_sha256": "f" * 64,  # even spoofed chk sha must not replace verified v02_sha
                    "actionable_count": 0,
                    "actionable_issues": [],
                    "missing_required_sheets": [],
                    "remaining_issues_path": f"{r_rel}/model_dump/remaining-issues.md",
                }
            raise AssertionError(f"unexpected label: {lbl}")

        def phase(self, title: str) -> None:
            pass

        def log(self, message: str) -> None:
            pass

        def last_dispatch_error(self, label: str) -> dict[str, Any] | None:
            return None

        async def probe_model_candidate(self, spec: dict[str, Any]) -> dict[str, Any]:
            return await probe_model_candidate(local_backend, spec)

    outcome = await run_workflow_script(
        script, params, Stage2bSpoofHost(), WorkflowLimits(memory_limit_mb=64, cpu_budget_s=10.0)
    )
    assert outcome.status == "completed", outcome.error
    res = outcome.result
    assert res["candidate_path"] == "model/PDD-model-v02.xlsx"
    assert res["model_sha256"] == v02_sha
    assert "consensus" in res["failed_stages"]
    assert check_prompts and '--candidate "model/PDD-model-v02.xlsx"' in check_prompts[0]
    assert '--candidate "model/PDD-model-v01.xlsx"' not in check_prompts[0]


# ---------------------------------------------------------------------------
# 2. Publish receipt written AFTER coord_map.json + 3-way verification
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_publish_receipt_written_after_coord_map_and_probe_verifies_all_three(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """model_edit.py must atomically write coord_map.json BEFORE .publish-receipt.json,
    and probe_model_candidate must reject stale/mismatched coord_map.json."""
    from src.dalton.workflows.modeling_probe import probe_model_candidate

    ws = tmp_path
    base = ws / "model" / "PDD-model-v01.xlsx"
    _make_is_ratio_workbook(base)
    _populate_dummy_caches(base)
    r_rel = "research/2026-11-28-model-PDD"
    cm_path = ws / r_rel / "model_dump" / "coord_map.json"
    cm_path.parent.mkdir(parents=True, exist_ok=True)
    v02 = ws / "model" / "PDD-model-v02.xlsx"
    rcpt_path = model_edit.publish_receipt_path(v02)

    replace_order: list[str] = []
    real_replace = os.replace

    def _recording_replace(src: Any, dst: Any) -> None:
        dst_p = Path(dst).resolve()
        if dst_p == cm_path.resolve():
            replace_order.append("coord_map")
        elif dst_p == rcpt_path.resolve():
            if str(src).endswith(".pre.tmp"):
                replace_order.append("publish_receipt_stage")
            else:
                replace_order.append("publish_receipt")
        elif dst_p == v02.resolve():
            replace_order.append("workbook")
        real_replace(src, dst)

    monkeypatch.setattr(model_edit.os, "replace", create_autospec(real_replace, side_effect=_recording_replace))

    res = model_edit.apply_edit_plan(
        baseline_path=base,
        ticker="PDD",
        plan={"cell_edits": [{"sheet": "Model - PDD", "cell": "L10", "value": 121000}]},
        output_path=v02,
        workspace_dir=ws,
        coord_map_out=cm_path,
        skip_recalc=True,
        mode="update",
        run_id="run-r2-order",
    )
    assert res["status"] == "ok"
    # Every publish_receipt replacement must occur strictly AFTER a coord_map replacement!
    assert "coord_map" in replace_order and "publish_receipt" in replace_order
    cm_indices = [i for i, k in enumerate(replace_order) if k == "coord_map"]
    rcpt_indices = [i for i, k in enumerate(replace_order) if k == "publish_receipt"]
    assert len(cm_indices) == len(rcpt_indices)
    for cm_i, rcpt_i in zip(cm_indices, rcpt_indices):
        assert cm_i < rcpt_i, f"publish_receipt replaced before coord_map: {replace_order}"

    rcpt_doc = json.loads(rcpt_path.read_text(encoding="utf-8"))
    cm_doc = json.loads(cm_path.read_text(encoding="utf-8"))
    assert cm_doc["run_id"] == "run-r2-order"
    assert rcpt_doc["coord_map_sha256"] == model_fingerprint.file_sha256(cm_path)
    assert rcpt_doc["coord_map_path"] == f"{r_rel}/model_dump/coord_map.json"

    backend = SimpleNamespace(workspace_dir=str(ws))
    probe_spec = {
        "workspace_dir": ".",
        "candidate_path": "model/PDD-model-v02.xlsx",
        "expected_run_id": "run-r2-order",
        "require_receipt": True,
        "coord_map_path": f"{r_rel}/model_dump/coord_map.json",
    }
    ok_probe = await probe_model_candidate(backend, probe_spec)
    assert ok_probe["run_matched"] is True
    assert ok_probe["coord_map_matched"] is True

    # Overwrite coord_map.json with an old round's coord_map -> MUST be rejected!
    cm_path.write_text(
        json.dumps({"run_id": "run-previous", "candidate_sha256": res["candidate_sha256"]}),
        encoding="utf-8",
    )
    stale_probe = await probe_model_candidate(backend, probe_spec)
    assert stale_probe["run_matched"] is False
    assert stale_probe["coord_map_matched"] is False


# ---------------------------------------------------------------------------
# 3. Current .progress.json run_id precedence over old ledger + SKILL.md
# ---------------------------------------------------------------------------

def test_progress_run_id_beats_old_ledger_and_skill_md_is_consistent(tmp_path: Path) -> None:
    """Same-day re-run with stale model-verification.json (run-old) and fresh
    .progress.json (run-new) must stamp run-new and not carry over old rounds."""
    ws = tmp_path
    rdir = ws / "research" / "2026-11-28-model-PDD"
    dump_dir = rdir / "model_dump"
    dump_dir.mkdir(parents=True, exist_ok=True)
    v01 = ws / "model" / "PDD-model-v01.xlsx"
    v02 = ws / "model" / "PDD-model-v02.xlsx"
    _make_is_ratio_workbook(v01)
    _make_is_ratio_workbook(v02)

    # Previous run wrote ledger with run-old
    model_check.write_fallback_ledger(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir,
        candidate_path=v01,
        kind="modeling",
        failed_stages=["check"],
        run_id="run-old",
        workflow="company-model",
    )
    # New run wrote .progress.json with run-new
    (rdir / ".progress.json").write_text(
        json.dumps({"workflow": "company-model", "run_id": "run-new", "status": "failed"}),
        encoding="utf-8",
    )
    # Manual write-ledger without --run-id must use run-new from .progress.json and NOT carry run-old rounds!
    fb = model_check.write_fallback_ledger(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir,
        candidate_path=v02,
        kind="modeling",
        failed_stages=["check", "consensus"],
        workflow="company-model",
    )
    assert fb["ledger"]["run_id"] == "run-new"
    assert len(fb["ledger"]["rounds"]) == 1
    assert fb["ledger"]["rounds"][0]["candidate_path"] == "model/PDD-model-v02.xlsx"
    assert fb["ledger"]["rounds"][0]["run_id"] == "run-new"

    # SKILL.md Section II and Section III must align on run_id vs manual: true
    skill_text = (REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-model" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    assert "已有工作流运行的续做路径" in skill_text
    assert "纯手动路径（工作流关闭且本线程未启动过工作流运行）" in skill_text
    assert "工作流已完成路径（含 `resume` 续跑完成）" in skill_text
    assert "已终止工作流的手动续做路径" in skill_text


# ---------------------------------------------------------------------------
# 4. Annual division formula ratio precedence over IS default flow
# ---------------------------------------------------------------------------

def test_annual_division_formula_ratio_overrides_income_statement_default_flow(tmp_path: Path) -> None:
    """ASP, AOV, Fulfilled cost per order, ROIC, and EV/EBITDA inside Income statement
    must classify as ratio (not flow), while true flow and constant-scaled flow remain flow."""
    wb_path = _make_is_ratio_workbook(tmp_path / "pdd_is_ratios.xlsx")
    fp = model_fingerprint.build_fingerprint(wb_path, ticker="PDD")
    lim = fp["sheets"]["Model - PDD"]["line_item_map"]

    assert lim["10"]["row_type"] == "flow"   # Total revenues
    assert lim["11"]["row_type"] == "flow"   # Total orders
    assert lim["12"]["row_type"] == "flow"   # Total revenues (RMB Bn) =G10/1000
    assert lim["20"]["row_type"] == "flow"   # Fulfillment costs

    for row_key, label in (
        ("15", "ASP"),
        ("16", "AOV"),
        ("17", "Fulfilled cost per order"),
        ("25", "ROIC"),
        ("26", "EV / EBITDA"),
    ):
        assert lim[row_key]["row_type"] == "ratio", f"{label} misclassified: {lim[row_key]}"
        assert lim[row_key]["is_subtotal_or_ratio"] is True


# ---------------------------------------------------------------------------
# 5. Sheet insert index remapping + README & Changelog appended at END
# ---------------------------------------------------------------------------

def test_sheet_insert_remaps_indices_and_changelog_appends_at_end(tmp_path: Path) -> None:
    """1) Auto-created README & Changelog lands at the end so existing localSheetId /
       activeTab / firstSheet stay untouched.
    2) Explicit _register_new_sheet_in_donor(..., insert_index=0) remaps localSheetId,
       activeTab (explicit and implicit 0), and firstSheet accurately."""
    sml = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    ws_dir = tmp_path / "ws"
    base = ws_dir / "model" / "multi_v01.xlsx"
    _make_is_ratio_workbook(base)

    # Add a second sheet, sheet-scoped definedNames, and explicit activeTab/firstSheet
    wb = openpyxl.load_workbook(base)
    ws_baba = wb.create_sheet("Model - BABA")
    ws_baba["A1"] = "(RMB MM)"
    ws_baba["B2"] = 500
    wb.save(base)
    wb.close()
    _populate_dummy_caches(base)

    # Inject localSheetId definedNames + bookViews(activeTab=1, firstSheet=0) directly in workbook.xml
    with zipfile.ZipFile(base, "r") as zin:
        infos = zin.infolist()
        payload = {info.filename: zin.read(info.filename) for info in infos}
    wb_root = etree.fromstring(payload["xl/workbook.xml"])
    bv = wb_root.find(f"{{{sml}}}bookViews")
    if bv is None:
        bv = etree.SubElement(wb_root, f"{{{sml}}}bookViews")
    wv = bv.find(f"{{{sml}}}workbookView")
    if wv is None:
        wv = etree.SubElement(bv, f"{{{sml}}}workbookView")
    wv.set("activeTab", "1")
    wv.set("firstSheet", "0")
    dns = wb_root.find(f"{{{sml}}}definedNames")
    if dns is None:
        dns = etree.SubElement(wb_root, f"{{{sml}}}definedNames")
    dn0 = etree.SubElement(dns, f"{{{sml}}}definedName", name="_xlnm.Print_Area", localSheetId="0")
    dn0.text = "'Model - PDD'!$A$1:$L$26"
    dn1 = etree.SubElement(dns, f"{{{sml}}}definedName", name="LocalMetric", localSheetId="1")
    dn1.text = "'Model - BABA'!$B$2"
    payload["xl/workbook.xml"] = etree.tostring(wb_root, xml_declaration=True, encoding="UTF-8", standalone=True)
    with zipfile.ZipFile(base, "w") as zout:
        for info in infos:
            zout.writestr(info, payload[info.filename], compress_type=info.compress_type)

    # Part A: model_edit creates README & Changelog at END -> existing indices unchanged!
    out_p = ws_dir / "model" / "multi_v02.xlsx"
    res = model_edit.apply_edit_plan(
        baseline_path=base,
        ticker="PDD",
        plan={
            "cell_edits": [{"sheet": "Model - PDD", "cell": "L10", "value": 122000}],
            "changelog_entry": {"version": "v02", "date": "2026-11-28", "summary": "update"},
        },
        output_path=out_p,
        workspace_dir=ws_dir,
        skip_recalc=True,
        mode="update",
    )
    assert res["status"] == "ok"
    with zipfile.ZipFile(out_p, "r") as zf:
        out_wb_root = etree.fromstring(zf.read("xl/workbook.xml"))
    sheet_names = [s.get("name") for s in out_wb_root.findall(f".//{{{sml}}}sheet")]
    assert sheet_names == ["Model - PDD", "Model - BABA", "README & Changelog"]
    out_wv = out_wb_root.find(f".//{{{sml}}}workbookView")
    assert out_wv is not None and out_wv.get("activeTab") == "1" and out_wv.get("firstSheet") == "0"
    out_dns = {dn.get("name"): dn.get("localSheetId") for dn in out_wb_root.findall(f".//{{{sml}}}definedName")}
    assert out_dns == {"_xlnm.Print_Area": "0", "LocalMetric": "1"}

    # Part B: Direct _register_new_sheet_in_donor with insert_index=0 shifts all indices by +1!
    with zipfile.ZipFile(base, "r") as zin:
        d_infos = zin.infolist()
        d_payload = {info.filename: zin.read(info.filename) for info in d_infos}
    model_xlsx_hooks._register_new_sheet_in_donor(d_infos, d_payload, "InsertedFirst", insert_index=0)
    ins_root = etree.fromstring(d_payload["xl/workbook.xml"])
    ins_names = [s.get("name") for s in ins_root.findall(f".//{{{sml}}}sheet")]
    assert ins_names == ["InsertedFirst", "Model - PDD", "Model - BABA"]
    ins_wv = ins_root.find(f".//{{{sml}}}workbookView")
    assert ins_wv is not None and ins_wv.get("activeTab") == "2" and ins_wv.get("firstSheet") == "1"
    ins_dns = {dn.get("name"): dn.get("localSheetId") for dn in ins_root.findall(f".//{{{sml}}}definedName")}
    assert ins_dns == {"_xlnm.Print_Area": "1", "LocalMetric": "2"}


# ---------------------------------------------------------------------------
# 6. Strict cleanup: no fuzzy filename glob, no deleting legacy ledger rounds
# ---------------------------------------------------------------------------

def test_cleanup_does_not_delete_legacy_rounds_or_fuzzy_matched_temps(tmp_path: Path) -> None:
    """cleanup_round_artifacts must NOT delete legacy candidates listed in ledger['rounds']
    whose receipts belong to another run, and must NOT fuzzy-glob temp files by stem."""
    ws = tmp_path
    model_dir = ws / "model"
    model_dir.mkdir(parents=True, exist_ok=True)
    rdir = ws / "research" / "2026-11-28-model-PDD"
    dump_dir = rdir / "model_dump"
    dump_dir.mkdir(parents=True, exist_ok=True)

    legacy_v01 = model_dir / "PDD-model-v01.xlsx"
    superseded_v02 = model_dir / "PDD-model-v02.xlsx"
    final_v03 = model_dir / "PDD-model-v03.xlsx"
    legacy_tmp = model_dir / ".PDD-pre-openpyxl-PDD-model-v01.old999.xlsx"
    unregistered_stray_tmp = model_dir / ".PDD-pre-openpyxl-PDD-model-v03.stray.xlsx"
    registered_this_round_tmp = model_dir / ".PDD-pre-openpyxl-PDD-model-v03.cur111.xlsx"
    for p in (legacy_v01, superseded_v02, final_v03, legacy_tmp, unregistered_stray_tmp, registered_this_round_tmp):
        _make_is_ratio_workbook(p)

    # Legacy receipt from run-old
    v01_rcpt = model_edit.publish_receipt_path(legacy_v01)
    v01_rcpt.write_text(
        json.dumps({"run_id": "run-old", "candidate_path": "model/PDD-model-v01.xlsx", "candidate_sha256": model_fingerprint.file_sha256(legacy_v01)}),
        encoding="utf-8",
    )
    # Superseded v02 and final v03 from run-new
    v02_rcpt = model_edit.publish_receipt_path(superseded_v02)
    v02_rcpt.write_text(
        json.dumps({"run_id": "run-new", "candidate_path": "model/PDD-model-v02.xlsx", "candidate_sha256": model_fingerprint.file_sha256(superseded_v02)}),
        encoding="utf-8",
    )
    final_sha = model_fingerprint.file_sha256(final_v03)
    v03_rcpt = model_edit.publish_receipt_path(final_v03)
    v03_rcpt.write_text(
        json.dumps({"run_id": "run-new", "candidate_path": "model/PDD-model-v03.xlsx", "candidate_sha256": final_sha}),
        encoding="utf-8",
    )
    (dump_dir / "coord_map.json").write_text(
        json.dumps({
            "run_id": "run-new",
            "candidate_sha256": final_sha,
            "round_temp_files": ["model/.PDD-pre-openpyxl-PDD-model-v03.cur111.xlsx"],
        }),
        encoding="utf-8",
    )
    # Ledger carries legacy_v01 (from run-old), superseded_v02 (from run-new), and final_v03 (from run-new)
    (dump_dir / "model-verification.json").write_text(
        json.dumps({
            "schema_version": 2,
            "run_id": "run-new",
            "final_status": "pass",
            "final_model_path": "model/PDD-model-v03.xlsx",
            "final_model_sha256": final_sha,
            "rounds": [
                {"round_index": 1, "run_id": "run-old", "candidate_path": "model/PDD-model-v01.xlsx", "model_sha256": model_fingerprint.file_sha256(legacy_v01)},
                {"round_index": 2, "run_id": "run-new", "candidate_path": "model/PDD-model-v02.xlsx", "model_sha256": model_fingerprint.file_sha256(superseded_v02)},
                {"round_index": 3, "run_id": "run-new", "candidate_path": "model/PDD-model-v03.xlsx", "model_sha256": final_sha},
            ],
        }),
        encoding="utf-8",
    )

    res = model_edit.cleanup_round_artifacts(ws, rdir)
    assert res["status"] == "ok"
    # This round's superseded v02 (+ receipt) and explicitly registered temp are cleaned
    assert not superseded_v02.exists()
    assert not v02_rcpt.exists()
    assert not registered_this_round_tmp.exists()
    # Legacy v01 (+ receipt), legacy temp, unregistered stray temp (matching final stem!), and final v03 are ALL preserved!
    assert legacy_v01.exists()
    assert v01_rcpt.exists()
    assert legacy_tmp.exists()
    assert unregistered_stray_tmp.exists()
    assert final_v03.exists()


# ---------------------------------------------------------------------------
# 7. Structured quota fallback eligibility + strict 402 error classification
# ---------------------------------------------------------------------------

def test_classify_workflow_error_ignores_filename_numbers_and_durations() -> None:
    """Numeric substrings like model_402.xlsx or 402s must never trigger quota_exhausted."""
    from src.dalton.workflows.modeling_probe import classify_workflow_error

    assert classify_workflow_error("error", "FileNotFoundError: model_402.xlsx not found") == "other"
    assert classify_workflow_error("timeout", "Subagent timed out after 402s") == "timeout"
    assert classify_workflow_error("error", "SyntaxError at line 402") == "other"
    assert classify_workflow_error("error", "ERROR: Error code: 402 - balance exhausted") == "quota_exhausted"
    assert classify_workflow_error("error", "HTTP 402 Payment Required") == "quota_exhausted"
    assert classify_workflow_error("error", "status_code=402") == "quota_exhausted"


@pytest.mark.asyncio
async def test_quota_fallback_skips_rate_limited_and_reports_empty_fallback_chain() -> None:
    """Ordinary rate_limited cooldown must NOT trigger model fallback; empty fallback
    list on quota exhaustion must explicitly report no fallback model is available."""
    from src.dalton.llm.subagent_quota_fallback import (
        is_quota_fallback_eligible,
        resolve_subagent_quota_fallback,
    )

    assert is_quota_fallback_eligible("rate_limited", "当前触发请求频率限制") is False
    assert is_quota_fallback_eligible("out_of_credit", "账户余额已用完") is True
    assert is_quota_fallback_eligible("quota_exceeded", "配额已用完") is True
    assert is_quota_fallback_eligible("plan_limit", "订阅额度已用完") is True
    assert is_quota_fallback_eligible(None, "model_402.xlsx not found") is False
    assert is_quota_fallback_eligible(None, "claude 当前触发请求频率限制") is False

    mw = SimpleNamespace(fallback_models=(), fallback_clients=(), task_models=None)

    # rate_limited -> returns original message without attempting fallback
    picked_rl, err_rl = await resolve_subagent_quota_fallback(
        mw,
        "general-purpose",
        failed_client=None,
        failed_model_name="claude-opus-oauth",
        quota_msg="claude-opus-oauth 当前触发请求频率限制",
        cooldown_reason="rate_limited",
    )
    assert picked_rl is None
    assert err_rl == "claude-opus-oauth 当前触发请求频率限制"

    # out_of_credit with empty fallback chain -> explicitly reports no fallback available
    picked_empty, err_empty = await resolve_subagent_quota_fallback(
        mw,
        "general-purpose",
        failed_client=None,
        failed_model_name="claude-opus-oauth",
        quota_msg="claude-opus-oauth 的账户余额已用完",
        cooldown_reason="out_of_credit",
    )
    assert picked_empty is None
    assert "当前无可用回退模型" in err_empty


# ---------------------------------------------------------------------------
# 8. Modeling-only host calls restricted to built-in modeling workflows
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_modeling_host_calls_hidden_from_non_modeling_and_custom_workflows() -> None:
    """Plain / custom workflows must NOT receive probeModelCandidate or lastDispatchError."""
    from ptc_agent.agent.middleware.background_subagent.workflow.engine import (
        WorkflowLimits,
        run_workflow_script,
    )

    class PlainWorkflowHost:
        allow_modeling_host_calls = False

        async def agent(self, prompt: str, opts: dict[str, Any]) -> Any:
            return "ok"

        def phase(self, title: str) -> None:
            pass

        def log(self, message: str) -> None:
            pass

        def last_dispatch_error(self, label: str) -> dict[str, Any] | None:
            return {"status": "error", "error": "boom", "category": "other"}

        async def probe_model_candidate(self, spec: dict[str, Any]) -> dict[str, Any]:
            return {"verified": True}

    script = """
    return {
      has_probe: typeof probeModelCandidate,
      has_last_err: typeof lastDispatchError,
    }
    """
    outcome = await run_workflow_script(
        script, {}, PlainWorkflowHost(), WorkflowLimits(memory_limit_mb=64, cpu_budget_s=5.0)
    )
    assert outcome.status == "completed", outcome.error
    assert outcome.result == {"has_probe": "undefined", "has_last_err": "undefined"}


# ---------------------------------------------------------------------------
# 9. Exact changelog sheet alias (Exchange Rates is NOT a changelog)
# ---------------------------------------------------------------------------

def test_exchange_rates_sheet_is_not_mistaken_for_changelog(tmp_path: Path) -> None:
    """A workbook with 'Exchange Rates' and no README & Changelog must not append
    changelog rows into 'Exchange Rates'; model_edit creates README & Changelog at end."""
    ws_dir = tmp_path / "ws"
    base = ws_dir / "model" / "fx_v01.xlsx"
    _make_is_ratio_workbook(base)
    wb = openpyxl.load_workbook(base)
    ws_fx = wb.create_sheet("Exchange Rates")
    ws_fx["A1"] = "Currency"
    ws_fx["B1"] = "Rate"
    ws_fx["A2"] = "USD/CNY"
    ws_fx["B2"] = 7.25
    wb.save(base)
    wb.close()
    _populate_dummy_caches(base)

    assert model_fingerprint.find_changelog_sheet(["Model - PDD", "Exchange Rates"]) is None
    assert model_fingerprint.find_changelog_sheet(["Model - PDD", "Change Log"]) == "Change Log"
    assert model_fingerprint.find_changelog_sheet(["Model - PDD", "README & Changelog"]) == "README & Changelog"

    out_p = ws_dir / "model" / "fx_v02.xlsx"
    res = model_edit.apply_edit_plan(
        baseline_path=base,
        ticker="PDD",
        plan={
            "cell_edits": [{"sheet": "Model - PDD", "cell": "L10", "value": 125000}],
            "changelog_entry": {"version": "v02", "date": "2026-11-28", "summary": "fx test"},
        },
        output_path=out_p,
        workspace_dir=ws_dir,
        skip_recalc=True,
        mode="update",
    )
    assert res["status"] == "ok"
    wb_out = openpyxl.load_workbook(out_p)
    try:
        assert wb_out.sheetnames == ["Model - PDD", "Exchange Rates", "README & Changelog"]
        # Exchange Rates was NEVER touched!
        assert wb_out["Exchange Rates"].max_row == 2
        assert wb_out["Exchange Rates"]["A2"].value == "USD/CNY"
        assert wb_out["README & Changelog"]["A2"].value == "v02"
    finally:
        wb_out.close()


# ---------------------------------------------------------------------------
# 10. Carbon High: engine_safe prevents QuickJS deadlock on empty strings
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_probe_host_boundary_engine_safe_handles_empty_strings_and_empty_exception() -> None:
    """Returning empty strings from probe_model_candidate or raising RuntimeError()
    (str(err) == '') must NOT deadlock quickjs_rs async host marshaling."""
    from ptc_agent.agent.middleware.background_subagent.workflow.engine import (
        WorkflowLimits,
        run_workflow_script,
    )

    class EmptyStringHost:
        allow_modeling_host_calls = True

        async def agent(self, prompt: str, opts: dict[str, Any]) -> Any:
            return "ok"

        def phase(self, title: str) -> None:
            pass

        def log(self, message: str) -> None:
            pass

        def last_dispatch_error(self, label: str) -> dict[str, Any] | None:
            return {"status": "error", "error": "", "category": "other"}

        async def probe_model_candidate(self, spec: dict[str, Any]) -> dict[str, Any]:
            if spec.get("candidate_path") == "raise_empty":
                raise RuntimeError()
            return {
                "verified": True,
                "path": "model/v02.xlsx",
                "error": "",
                "dispatch_error": {"status": "error", "error": "", "category": "other"},
            }

    script = """
    const le = lastDispatchError('stage2a')
    const okRes = await probeModelCandidate({ candidate_path: 'model/v02.xlsx' })
    let caughtErr = null
    try {
      await probeModelCandidate({ candidate_path: 'raise_empty' })
    } catch (e) {
      caughtErr = String(e)
    }
    return { le, okRes, caughtErr }
    """
    outcome = await run_workflow_script(
        script, {}, EmptyStringHost(), WorkflowLimits(memory_limit_mb=64, cpu_budget_s=5.0)
    )
    assert outcome.status == "completed", outcome.error
    assert outcome.result["le"]["error"] is None
    assert outcome.result["okRes"]["error"] is None
    assert outcome.result["okRes"]["dispatch_error"]["error"] is None
    assert "RuntimeError" in (outcome.result["caughtErr"] or "")


def test_workflow_driver_allow_modeling_host_calls_gating() -> None:
    """Only built-in Dalton modeling workflows enable modeling host bindings on WorkflowDriver."""
    from ptc_agent.agent.middleware.background_subagent.workflow.driver import (
        WorkflowDriver,
        WorkflowRunSpec,
    )
    from ptc_agent.agent.middleware.background_subagent.workflow.engine import WorkflowMeta

    def _make_driver_stub(name: str, source: str) -> WorkflowDriver:
        spec = WorkflowRunSpec(
            run_task=SimpleNamespace(task_id="run-gate-1"),
            registry=SimpleNamespace(),
            dispatcher=SimpleNamespace(),
            backend=SimpleNamespace(),
            thread_id="thread-gate",
            short_thread_id="12345678",
            script="return 1",
            meta=WorkflowMeta(name=name, description="test"),
            source=source,
        )
        return WorkflowDriver(spec)

    assert _make_driver_stub("company-model", "builtin").allow_modeling_host_calls is True
    assert _make_driver_stub("earnings-deep-update", "builtin").allow_modeling_host_calls is True
    assert _make_driver_stub("full-coverage", "prebuilt").allow_modeling_host_calls is True
    assert _make_driver_stub("company-model", "inline").allow_modeling_host_calls is False
    assert _make_driver_stub("company-model", "saved").allow_modeling_host_calls is False
    assert _make_driver_stub("topic-research", "builtin").allow_modeling_host_calls is False


@pytest.mark.asyncio
async def test_dispatch_subagent_does_not_fallback_on_rate_limited_reason() -> None:
    """dispatch_background_subagent must raise SpawnError directly on rate_limited without falling back."""
    from ptc_agent.agent.middleware.background_subagent.dispatch import (
        dispatch_background_subagent,
    )
    from ptc_agent.agent.middleware.background_subagent.spawn import SpawnError

    called_graph_on: list[Any] = []

    async def _check_detail(
        _subagent_type: str,
        *,
        user_id: str | None = None,
        client: Any = None,
    ) -> tuple[str | None, str | None]:
        return ("claude-opus-oauth 当前触发请求频率限制；可以换用其他模型派发，或稍后再派", "rate_limited")

    mw = SimpleNamespace(
        model_client_for=lambda _st: SimpleNamespace(),
        model_name_for=lambda _st: "claude-opus-oauth",
        check_dispatch_quota_detail=_check_detail,
        fallback_models=("gemini-4-neon-high-oauth",),
        fallback_clients=(),
        task_models=None,
    )
    subagent_graphs = {"general-purpose": SimpleNamespace(default_model=None)}

    with pytest.raises(SpawnError, match="请求频率限制"):
        await dispatch_background_subagent(
            mw=mw,
            subagent_graphs=subagent_graphs,
            subagent_type="general-purpose",
            description="rate limited test",
            prompt="hello",
            parent_thread_id="thread-rl",
            run_id="run-rl",
            base_configurable={"user_id": "u1"},
            graph_on=lambda st, tm: called_graph_on.append((st, tm)),
        )
    assert called_graph_on == []

