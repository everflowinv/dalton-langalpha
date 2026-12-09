"""Unit tests for Modeling P2 Step 5 (including Round-2 review fixes):
- Dual-profile actuals source hints (Core public-only, Everflow B4, B3b with
  ``researchdata_bridge``, and ``cn_hk`` without ``researchdata_bridge``).
- Proprietary-term isolation & script neutrality.
- Staging prefill isolation (``model_edit.py apply --staging --skip-recalc``):
  writes to ``model_dump/actuals_prefill.xlsx`` with no publish receipt, no
  ``model/`` version consumption, and preserved ``<calcPr>``.
- Stage 2a timeout after writing only staging prefill: never adopts the prefill
  file, falls back to clean manual modeling from the original baseline.
- Isolated optional autofill prep (Stage 1b) timeout/error: required prep stays
  intact, Stage 2a dispatches normally on manual path, ``actuals.used=False``.
- ``actuals.used`` determined by actual application in the final candidate's
  ``coord_map.json`` (disk truth overrides subagent self-report).
- ``pending_cells`` reconciliation after final model save (clears manually
  filled actual constants, retains remaining formulas and untouched constants).
- ``status`` failure / empty output omits ``actuals_through`` and registers
  normally via ``knowledge_update(doc="models")``; legacy and new records pass.
"""

from __future__ import annotations

import copy
from datetime import UTC, datetime
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import time
from typing import Any
from unittest.mock import create_autospec
import xml.etree.ElementTree as ET
import zipfile

import openpyxl
import pytest

from harness.agent.middleware.background_subagent.workflow.engine import (
    WorkflowHost,
    WorkflowHostError,
    WorkflowLimits,
    compile_check,
    run_workflow_script,
)
from src.dalton import capabilities as cap_mod
from src.dalton.capabilities import CapabilityId, effective_capabilities
from src.dalton.content_assembly import read_assembled_text
from src.dalton.profile import DeploymentProfile, resolve_profile
from src.dalton.workflows.modeling_lock import bind_script_run_context
from src.dalton.workflows.modeling_probe import probe_model_candidate

REPO_ROOT = Path(__file__).resolve().parents[3]
MODELING_STAGES_JS = REPO_ROOT / "workflows" / "_shared" / "modeling_stages.js"
COMPANY_MODEL_JS = REPO_ROOT / "workflows" / "company-model" / "workflow.js"
DEEP_UPDATE_JS = REPO_ROOT / "workflows" / "earnings-deep-update" / "workflow.js"
FULL_COVERAGE_JS = REPO_ROOT / "workflows" / "full-coverage" / "workflow.js"
SKILL_DIR = REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-model"
SCRIPTS_DIR = SKILL_DIR / "scripts"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import model_actuals_autofill  # noqa: E402
import model_edit  # noqa: E402
import model_fingerprint  # noqa: E402

PROPRIETARY_TERMS: tuple[str, ...] = (
    "dalton_cnhk",
    "researchdata",
    "alphaengine",
    "guidepoint",
    "sales-notes",
    "tmtb",
    "funda-ai",
    "funda ai",
    "feishu",
    "weixin",
    "seed-asr",
    "dalton-13f-tracker",
    "everflow",
)


def _clean_profile_env(monkeypatch: pytest.MonkeyPatch, *, profile: str) -> None:
    """Reset profile & capability env vars to test Core vs Everflow cleanly."""
    for key in list(cap_mod.CAPABILITY_CONTROL_ENV_KEYS):
        monkeypatch.delenv(key, raising=False)
    for k in (
        "DALTON_PROFILE",
        "APP_ENV",
        "DALTON_HOST_PLATFORM",
        "DALTON_CAP_CN_HK",
        "DALTON_CAP_ESTIMATES",
        "DALTON_CAP_RESEARCHDATA_BRIDGE",
        "DALTON_RESEARCH_HOST_URL",
        "DALTON_RESEARCH_HOST_BASE_URL",
        "DALTON_RESEARCH_HOST_TOKEN",
        "DALTON_RESEARCH_ADMIN_TOKEN",
        "DALTON_BATCH3_CONNECTORS",
        "DALTON_BATCH4_CONNECTORS",
        "DALTON_BATCH4_CONNECTORS_ENABLED",
        "DALTON_BRIDGE_MCP_MODE",
    ):
        monkeypatch.delenv(k, raising=False)
    if profile == "core":
        monkeypatch.setenv("DALTON_PROFILE", "core")
        monkeypatch.setenv("APP_ENV", "core")
    else:
        monkeypatch.setenv("DALTON_PROFILE", "everflow")
        monkeypatch.setenv("APP_ENV", "dalton")


def _extract_js_function_body(assembled_js: str, fn_name: str) -> str:
    marker = f"function {fn_name}()"
    idx = assembled_js.index(marker)
    end = assembled_js.index("\n}", idx) + 2
    return assembled_js[idx:end]


# ---------------------------------------------------------------------------
# 1. Dual-profile actuals source hints, bridge gate & proprietary isolation
# ---------------------------------------------------------------------------


def test_actuals_source_hint_two_profiles_bridge_gate_and_proprietary_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Core emits public sources only; Everflow B4 adds dalton_cnhk.filings;
    legacy rollback emits researchdata.finance ONLY when researchdata_bridge is ON."""
    # --- 1. Core profile ---
    _clean_profile_env(monkeypatch, profile="core")
    assert resolve_profile() is DeploymentProfile.CORE
    core_caps = effective_capabilities()
    assert CapabilityId.CN_HK not in core_caps

    core_stages = read_assembled_text(MODELING_STAGES_JS, capabilities=core_caps)
    assert "DALTON_CAP" not in core_stages
    core_fn = _extract_js_function_body(core_stages, "_mActualsSourceHint")
    assert "dalton_sec" in core_fn
    assert "work/uploads/" in core_fn
    assert "data/filings/" in core_fn
    assert "港交所公告" in core_fn
    for forbidden in PROPRIETARY_TERMS:
        assert forbidden not in core_fn.lower(), f"Core _mActualsSourceHint leaked {forbidden!r}"

    for wf_path in (COMPANY_MODEL_JS, DEEP_UPDATE_JS, FULL_COVERAGE_JS):
        assembled_wf = read_assembled_text(wf_path, capabilities=core_caps)
        assert "DALTON_CAP" not in assembled_wf
        assert "DALTON_INCLUDE" not in assembled_wf
        for forbidden in PROPRIETARY_TERMS:
            assert forbidden not in assembled_wf.lower(), f"Core {wf_path.name} leaked {forbidden!r}"
        compile_check(assembled_wf)

    for md_path in sorted(SKILL_DIR.rglob("*.md")):
        assembled_md = read_assembled_text(md_path, capabilities=core_caps)
        assert "DALTON_CAP" not in assembled_md
        for forbidden in PROPRIETARY_TERMS:
            assert forbidden not in assembled_md.lower(), f"Core {md_path.name} leaked {forbidden!r}"

    core_rollforward = read_assembled_text(SKILL_DIR / "references" / "rollforward.md", capabilities=core_caps)
    assert "model_actuals_autofill.py snapshot" in core_rollforward
    assert "model_actuals_autofill.py map" in core_rollforward
    assert "model_actuals_autofill.py plan" in core_rollforward
    assert "model_actuals_autofill.py status" in core_rollforward
    assert "actuals_prefill.xlsx" in core_rollforward
    assert "dalton_cnhk" not in core_rollforward
    assert "researchdata" not in core_rollforward

    # --- 2. Everflow profile (production Batch 4 connectors) ---
    _clean_profile_env(monkeypatch, profile="everflow")
    monkeypatch.setenv("DALTON_HOST_PLATFORM", "macos")
    monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "true")
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "discord_only")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_BASE_URL", "http://127.0.0.1:8951")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_TOKEN", "test-b4-token")
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", "test-admin-token")
    assert resolve_profile() is DeploymentProfile.EVERFLOW
    ef_caps = effective_capabilities()
    assert CapabilityId.CN_HK in ef_caps

    ef_stages = read_assembled_text(MODELING_STAGES_JS, capabilities=ef_caps)
    assert "DALTON_CAP" not in ef_stages
    ef_fn = _extract_js_function_body(ef_stages, "_mActualsSourceHint")
    assert "dalton_sec" in ef_fn
    assert "dalton_cnhk.filings" in ef_fn
    assert "仅用公告原文" in ef_fn
    assert "researchdata.finance(" not in ef_fn

    for wf_path in (COMPANY_MODEL_JS, DEEP_UPDATE_JS, FULL_COVERAGE_JS):
        compile_check(read_assembled_text(wf_path, capabilities=ef_caps))

    ef_rollforward = read_assembled_text(SKILL_DIR / "references" / "rollforward.md", capabilities=ef_caps)
    assert "dalton_cnhk.filings" in ef_rollforward
    assert "只用公告原文" in ef_rollforward

    ef_skill = read_assembled_text(SKILL_DIR / "SKILL.md", capabilities=ef_caps)
    assert "dalton_cnhk" not in ef_skill
    assert "researchdata" not in ef_skill
    assert "actuals_through" in ef_skill
    assert "actuals-fill-report.md" in ef_skill
    assert "直接列出并继续交付" in ef_skill
    assert "直接省略 `actuals_through`" in ef_skill

    # --- 3. Legacy rollback (cn_hk ON, batch4_connectors OFF, researchdata_bridge ON) ---
    monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "false")
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "")
    rb_caps = ef_caps | frozenset({CapabilityId.RESEARCHDATA_BRIDGE})
    rb_stages = read_assembled_text(MODELING_STAGES_JS, capabilities=rb_caps)
    rb_fn = _extract_js_function_body(rb_stages, "_mActualsSourceHint")
    assert 'researchdata.finance(route="cn-hk", operation="filings"' in rb_fn
    assert "dalton_cnhk" not in rb_fn
    rb_roll = read_assembled_text(SKILL_DIR / "references" / "rollforward.md", capabilities=rb_caps)
    assert '`route="cn-hk"`、`operation="filings"`' in rb_roll
    assert "dalton_cnhk" not in rb_roll

    # --- 4. Item 7: cn_hk ON, batch4_connectors OFF, researchdata_bridge OFF -> MUST NOT emit researchdata.finance ---
    no_bridge_caps = frozenset({CapabilityId.CN_HK})
    nb_stages = read_assembled_text(MODELING_STAGES_JS, capabilities=no_bridge_caps)
    nb_fn = _extract_js_function_body(nb_stages, "_mActualsSourceHint")
    assert "researchdata.finance" not in nb_fn
    assert "dalton_cnhk" not in nb_fn
    assert "dalton_sec" in nb_fn
    nb_roll = read_assembled_text(SKILL_DIR / "references" / "rollforward.md", capabilities=no_bridge_caps)
    assert "researchdata.finance" not in nb_roll
    assert "dalton_cnhk" not in nb_roll


def test_p2_scripts_remain_neutral_without_source_or_company_names() -> None:
    """Shared scripts under dalton-model/scripts contain no data-source or company names."""
    for script_name in ("model_actuals_autofill.py", "model_basis.py"):
        text = (SKILL_DIR / "scripts" / script_name).read_text(encoding="utf-8").lower()
        for forbidden in ("dalton_sec", "dalton_cnhk", "researchdata", "everflow", "doordash", "alibaba"):
            assert forbidden not in text, f"{script_name} must not contain {forbidden!r}"


# ---------------------------------------------------------------------------
# 2. Staging prefill isolation (model_edit.py --staging --skip-recalc)
# ---------------------------------------------------------------------------


def _inject_cached_formula_values(xlsx_path: Path, cached: dict[str, float]) -> None:
    """Write ``<v>`` cached values onto formula cells in sheet1.xml so the
    synthetic workbook behaves like a normal Excel-saved baseline."""
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    ET.register_namespace("", ns)
    with zipfile.ZipFile(xlsx_path, "r") as zin:
        items = {name: zin.read(name) for name in zin.namelist()}
    root = ET.fromstring(items["xl/worksheets/sheet1.xml"])
    for cell in root.findall(f".//{{{ns}}}c"):
        coord = cell.attrib.get("r")
        if coord in cached and cell.find(f"{{{ns}}}f") is not None:
            v_el = cell.find(f"{{{ns}}}v")
            if v_el is None:
                v_el = ET.SubElement(cell, f"{{{ns}}}v")
            v_el.text = str(cached[coord])
    items["xl/worksheets/sheet1.xml"] = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    with zipfile.ZipFile(xlsx_path, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for name, data in items.items():
            zout.writestr(name, data)


def test_model_edit_staging_writes_to_model_dump_without_receipt_or_version_slot(
    tmp_path: Path,
) -> None:
    """Item 1: ``--staging --skip-recalc`` writes prefill to ``<R>/model_dump/actuals_prefill.xlsx``
    with no publish receipt, no ``model/`` version slot consumed, and preserves ``<calcPr>``;
    subsequent modeling apply from staging merges ``actuals_prefill_applied=True``."""
    ws = tmp_path / "ws_staging"
    base_path = ws / "model" / "ACME-model-v01.xlsx"
    base_path.parent.mkdir(parents=True, exist_ok=True)

    wb = openpyxl.Workbook()
    wb.calculation.fullCalcOnLoad = False
    ws0 = wb.active
    ws0.title = "Model"
    ws0["A1"] = "USD MM"
    ws0["B2"] = "2Q26"
    ws0["C2"] = "3Q26E"
    ws0["A3"] = "Revenue"
    ws0["B3"] = 100.0
    ws0["C3"] = "=B3*1.1"
    ws0["A4"] = "Operating expenses"
    ws0["B4"] = 40.0
    ws0["C4"] = "=B4*1.05"
    wb.save(base_path)
    _inject_cached_formula_values(base_path, {"C3": 110.0, "C4": 42.0})
    base_sha = model_fingerprint.file_sha256(base_path)
    base_fp = model_fingerprint.build_fingerprint(base_path, ticker="ACME")

    dump_dir = ws / "research" / "2026-12-09-model-ACME" / "model_dump"
    staging_path = dump_dir / "actuals_prefill.xlsx"
    staging_cm_path = dump_dir / "actuals_prefill_coord_map.json"

    prefill_plan = {
        "mode": "update",
        "rollover_actual_cols": {"Model": ["C"]},
        "cell_edits": [
            {"sheet": "Model", "cell": "C2", "value": "3Q26", "style_from": "B2"},
            {"sheet": "Model", "cell": "C3", "value": 125.0, "style_from": "B3"},
        ],
        "source_notes": {"Model!C": "10-Q 3Q26"},
    }
    res_stage = model_edit.apply_edit_plan(
        baseline_path=base_path,
        ticker="ACME",
        plan=prefill_plan,
        output_path=staging_path,
        workspace_dir=ws,
        fingerprint=base_fp,
        coord_map_out=staging_cm_path,
        expected_baseline_sha256=base_sha,
        skip_recalc=True,
        mode="update",
        staging=True,
    )
    assert res_stage["status"] == "ok"
    assert res_stage["staging"] is True
    assert res_stage["publish_receipt_path"] is None
    assert staging_path.is_file()
    assert not model_edit.publish_receipt_path(staging_path).exists()
    # model/ still contains ONLY v01 (no v02 consumed, no receipt written!)
    assert sorted(p.name for p in (ws / "model").iterdir()) == ["ACME-model-v01.xlsx"]
    # Staging coord_map records actuals_prefill_applied=True and preserves original baseline
    stage_cm = json.loads(staging_cm_path.read_text(encoding="utf-8"))
    assert stage_cm["actuals_prefill_applied"] is True
    assert stage_cm["staging"] is True
    assert Path(stage_cm["baseline_path"]).resolve() == base_path.resolve()
    assert "C3" in (stage_cm.get("rollover_actual_cells") or {}).get("Model", [])
    # Staging --skip-recalc did NOT force fullCalcOnLoad=1
    stage_fp = model_fingerprint.build_fingerprint(staging_path, ticker="ACME")
    assert not stage_fp["calc_properties"].get("full_calc_on_load")

    # Subsequent real modeling apply from staging_path -> model/ACME-model-v02.xlsx
    final_path = ws / "model" / "ACME-model-v02.xlsx"
    final_cm_path = dump_dir / "coord_map.json"
    modeling_plan = {
        "mode": "update",
        "cell_edits": [
            {"sheet": "Model", "cell": "C4", "value": 45.0, "style_from": "B4"},
        ],
    }
    res_final = model_edit.apply_edit_plan(
        baseline_path=staging_path,
        ticker="ACME",
        plan=modeling_plan,
        output_path=final_path,
        workspace_dir=ws,
        fingerprint=stage_fp,
        prior_coord_map=stage_cm,
        coord_map_out=final_cm_path,
        skip_recalc=True,
        mode="update",
        run_id="run-stage-test",
    )
    assert res_final["status"] == "ok"
    assert final_path.is_file()
    assert model_edit.publish_receipt_path(final_path).is_file()
    final_cm = json.loads(final_cm_path.read_text(encoding="utf-8"))
    assert final_cm["actuals_prefill_applied"] is True
    assert "staging" not in final_cm
    assert Path(final_cm["baseline_path"]).resolve() == base_path.resolve()
    assert "C3" in final_cm["rollover_actual_cells"]["Model"]
    assert "C4" in final_cm["touched_cells"]["Model"]


# ---------------------------------------------------------------------------
# 3. Workflow pipeline execution: Codex & Grok review scenarios
# ---------------------------------------------------------------------------


def _write_minimal_xlsx_and_ledger(
    ws: Path,
    r_rel: str,
    cand_rel: str,
    run_id: str,
    *,
    actuals_prefill_applied: bool = False,
    final_cells: dict[str, Any] | None = None,
    coord_map_extra: dict[str, Any] | None = None,
) -> str:
    cand_path = ws / cand_rel
    cand_path.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    wb.calculation.fullCalcOnLoad = False
    ws0 = wb.active
    ws0.title = "Model"
    ws0["A1"] = "USD MM"
    ws0["B2"] = "2Q26"
    ws0["C2"] = "3Q26"
    ws0["A3"] = "Revenue"
    ws0["B3"] = 100.0
    ws0["C3"] = 125.0
    if final_cells:
        for coord, val in final_cells.items():
            ws0[coord] = val
    wb.save(cand_path)
    sha = hashlib.sha256(cand_path.read_bytes()).hexdigest()

    dump_dir = ws / r_rel / "model_dump"
    dump_dir.mkdir(parents=True, exist_ok=True)
    cm_path = dump_dir / "coord_map.json"
    cm_obj: dict[str, Any] = {
        "run_id": run_id,
        "candidate_sha256": sha,
        "touched_cells": {"Model": ["C3"]},
    }
    if actuals_prefill_applied:
        cm_obj["actuals_prefill_applied"] = True
    if coord_map_extra:
        cm_obj.update(coord_map_extra)
    cm_bytes = json.dumps(cm_obj).encode("utf-8")
    cm_path.write_bytes(cm_bytes)
    cm_sha = hashlib.sha256(cm_bytes).hexdigest()

    stem = cand_path.stem
    receipt_path = cand_path.parent / f".{stem}.publish-receipt.json"
    receipt_path.write_text(
        json.dumps(
            {
                "run_id": run_id,
                "candidate_path": cand_rel,
                "candidate_sha256": sha,
                "coord_map_path": f"{r_rel}/model_dump/coord_map.json",
                "coord_map_sha256": cm_sha,
            }
        ),
        encoding="utf-8",
    )

    (dump_dir / "consensus-diff.json").write_text(
        json.dumps({"model_sha256": sha, "diffs": []}),
        encoding="utf-8",
    )
    (dump_dir / "consensus-diff.md").write_text(
        f"# Consensus Diff\n- model_sha256: `{sha}`\n",
        encoding="utf-8",
    )
    (dump_dir / "model-check.md").write_text("# Check\nAll clear.\n", encoding="utf-8")
    (dump_dir / "model-review-pack.md").write_text("# Review Pack\n", encoding="utf-8")
    (dump_dir / "model-verification.json").write_text(
        json.dumps(
            {
                "workflow": "company-model",
                "run_id": run_id,
                "final_status": "pass",
                "final_model_path": cand_rel,
                "final_model_sha256": sha,
                "failed_stages": [],
                "fix_rounds": 0,
                "rounds": [
                    {
                        "kind": "modeling",
                        "candidate_path": cand_rel,
                        "model_sha256": sha,
                        "failed_stages": [],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return sha


def _make_backend_autospec(root: Path) -> Any:
    """Build a ``create_autospec`` double of ``SandboxBackend`` backed by ``root``."""
    from deepagents.backends.protocol import FileDownloadResponse, FileUploadResponse
    from harness.agent.backends.sandbox import SandboxBackend

    spec = create_autospec(SandboxBackend, instance=True)
    spec.workspace_dir = str(root)
    spec.root_dir = str(root)
    spec.aexecute = None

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
            fp = root / p.lstrip("/")
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_bytes(content)
            out.append(FileUploadResponse(path=p, error=None))
        return out

    spec.adownload_files.side_effect = _adownload_files
    spec.aupload_files.side_effect = _aupload_files
    return spec


async def _run_company_model_scenario(
    tmp_path: Path,
    *,
    run_id: str,
    actuals_prep_response: dict[str, Any] | Exception | None,
    stage2a_behavior: str = "normal",
    disk_actuals_prefill_applied: bool = False,
    stage2a_extra: dict[str, Any] | None = None,
    plan_doc: dict[str, Any] | None = None,
    final_cells: dict[str, Any] | None = None,
    coord_map_extra: dict[str, Any] | None = None,
    initial_mapping: dict[str, Any] | None = None,
    probe_override: Any = None,
    run_deadline_at: float | None = None,
) -> tuple[dict[str, Any], list[tuple[str, str]], Path]:
    ws = tmp_path / run_id
    r_rel = "research/2026-12-09-model-ACME"
    base_rel = "model/ACME-model-v01.xlsx"
    cand_rel = "model/ACME-model-v02.xlsx"
    base_path = ws / base_rel
    base_path.parent.mkdir(parents=True, exist_ok=True)
    base_path.write_bytes(b"baseline-bytes")
    base_sha = hashlib.sha256(base_path.read_bytes()).hexdigest()

    if plan_doc is not None:
        plan_p = ws / r_rel / "model_dump" / "actuals_plan.json"
        plan_p.parent.mkdir(parents=True, exist_ok=True)
        plan_p.write_text(json.dumps(plan_doc, indent=2, ensure_ascii=False), encoding="utf-8")
    if initial_mapping is not None:
        map_p = ws / "data" / "actuals" / "ACME" / "mapping.json"
        map_p.parent.mkdir(parents=True, exist_ok=True)
        map_p.write_text(json.dumps(initial_mapping, indent=2, ensure_ascii=False), encoding="utf-8")

    state: dict[str, Any] = {"cand_sha": None}
    if stage2a_behavior == "normal":
        state["cand_sha"] = _write_minimal_xlsx_and_ledger(
            ws,
            r_rel,
            cand_rel,
            run_id,
            actuals_prefill_applied=disk_actuals_prefill_applied,
            final_cells=final_cells,
            coord_map_extra=coord_map_extra,
        )

    script = read_assembled_text(COMPANY_MODEL_JS, capabilities=frozenset())
    host = create_autospec(WorkflowHost, instance=True)
    host.allow_modeling_host_calls = True
    dispatched: list[tuple[str, str]] = []
    last_errors: dict[str, dict[str, Any]] = {}

    async def _agent(prompt: str, opts: dict[str, Any]) -> Any:
        lbl = str(opts.get("label") or "")
        dispatched.append((lbl, prompt))
        if lbl == "建模准备":
            return {
                "files": [f"{r_rel}/model_dump/ACME-fingerprint.json"],
                "summary": "准备完成",
                "mode": "update",
                "baseline_path": base_rel,
                "baseline_sha256": base_sha,
                "fingerprint_path": f"{r_rel}/model_dump/ACME-fingerprint.json",
                "consensus_path": "data/consensus/2026-12-09_items.json",
                "planned_output_path": cand_rel,
                "baseline_health_warning": None,
                "extract_single": False,
            }
        if lbl == "实际值自动填充准备":
            if isinstance(actuals_prep_response, Exception):
                msg = str(actuals_prep_response)
                last_errors[lbl] = {
                    "status": "timeout" if "timed out" in msg.lower() else "error",
                    "error": msg,
                }
                raise WorkflowHostError(msg)
            return actuals_prep_response
        if lbl == "模型构建与落盘":
            if stage2a_behavior in ("prefill_only_timeout_then_manual_ok", "prefill_only_timeout_then_manual_fail"):
                # Simulate subagent writing ONLY the staging prefill workbook and timing out before plannedCandPath!
                prefill_p = ws / r_rel / "model_dump" / "actuals_prefill.xlsx"
                prefill_p.parent.mkdir(parents=True, exist_ok=True)
                wb = openpyxl.Workbook()
                wb.save(prefill_p)
                msg = "timed out after writing actuals_prefill.xlsx"
                last_errors[lbl] = {"status": "timeout", "error": msg}
                raise WorkflowHostError(msg)
            return {
                "files": [cand_rel, f"{r_rel}/model_dump/coord_map.json"],
                "summary": "模型已落盘",
                "candidate_path": cand_rel,
                "model_sha256": state["cand_sha"],
                "recalc_status": "ok",
                **(stage2a_extra or {}),
            }
        if lbl == "模型构建与落盘（手工回退）":
            if stage2a_behavior == "prefill_only_timeout_then_manual_fail":
                msg = "manual fallback also failed"
                last_errors[lbl] = {"status": "error", "error": msg}
                raise WorkflowHostError(msg)
            state["cand_sha"] = _write_minimal_xlsx_and_ledger(
                ws,
                r_rel,
                cand_rel,
                run_id,
                actuals_prefill_applied=False,
                final_cells=final_cells,
                coord_map_extra=coord_map_extra,
            )
            return {
                "files": [cand_rel, f"{r_rel}/model_dump/coord_map.json"],
                "summary": "手工回退建模已落盘",
                "candidate_path": cand_rel,
                "model_sha256": state["cand_sha"],
                "recalc_status": "ok",
            }
        if lbl == "一致预期对照":
            return {
                "files": [
                    cand_rel,
                    f"{r_rel}/model_dump/coord_map.json",
                    f"{r_rel}/model_dump/consensus-diff.md",
                    f"{r_rel}/model_dump/consensus-diff.json",
                ],
                "summary": "一致预期对照完成",
                "candidate_path": cand_rel,
                "model_sha256": state["cand_sha"],
                "recalc_status": "ok",
                "consensus_status": "ok",
                "consensus_diff_generated": True,
            }
        if lbl == "模型本轮范围检查":
            return {
                "files": [
                    f"{r_rel}/model_dump/model-check.md",
                    f"{r_rel}/model_dump/model-review-pack.md",
                    f"{r_rel}/model_dump/model-verification.json",
                ],
                "summary": "检查通过",
                "readable": True,
                "final_status": "pass",
                "model_sha256": state["cand_sha"],
                "actionable_count": 0,
                "actionable_issues": [],
                "baseline_legacy_issues": [],
                "missing_evidence_issues": [],
                "not_applicable_issues": [],
                "missing_required_sheets": [],
                "remaining_issues_path": None,
                "summary_10lines": "ACME v02 更新完成",
                "run_id": run_id,
            }
        raise AssertionError(f"Unexpected agent label: {lbl}")

    backend = _make_backend_autospec(ws)

    async def _probe(payload: dict[str, Any]) -> dict[str, Any]:
        if probe_override is not None:
            over = await probe_override(payload)
            if over is not None:
                return over
        return await probe_model_candidate(backend, payload)

    host.agent.side_effect = _agent
    host.phase.side_effect = lambda _t: None
    host.log.side_effect = lambda _m: None
    host.probe_model_candidate = _probe
    host.last_dispatch_error = lambda lbl: last_errors.get(lbl)

    script_args = bind_script_run_context(
        {
            "ticker": "ACME",
            "company": "Acme Corp",
            "workspace_dir": ".",
            "as_of": "2026-12-09",
            "model_path": base_rel,
            "progress_path": f"{r_rel}/.progress.json",
        },
        run_id=run_id,
        run_dir=r_rel,
        modeling_enabled_stages=["check", "consensus"],
        run_deadline_at=run_deadline_at,
    )
    outcome = await run_workflow_script(
        script,
        script_args,
        host,
        WorkflowLimits(memory_limit_mb=64, cpu_budget_s=10.0),
    )
    assert outcome.status == "completed", outcome.error
    assert isinstance(outcome.result, dict), outcome.result
    return outcome.result, dispatched, ws


@pytest.mark.asyncio
async def test_prefill_timeout_never_adopts_prefill_and_falls_back_to_manual(
    tmp_path: Path,
) -> None:
    """Codex + Grok High #1: Stage 2a writes only staging ``actuals_prefill.xlsx`` then times out.
    Pipeline NEVER adopts the prefill file and falls back to clean manual modeling from original baseline."""
    r_rel = "research/2026-12-09-model-ACME"
    prefill_prep = {
        "summary": "已生成预填计划",
        "actuals_plan_path": f"{r_rel}/model_dump/actuals_plan.json",
        "actuals_report_path": f"{r_rel}/model_dump/actuals-fill-report.md",
        "actuals_periods": ["FY2026Q3"],
        "actuals_period_end": "2026-09-30",
        "actuals_filled_cells": 30,
        "actuals_derived_cells": 5,
        "actuals_pending_rows": 2,
        "actuals_skipped_reason": None,
    }

    # Case A: Stage 2a times out after staging prefill -> retries manual path -> passes with actuals.used=False
    res_ok, disp_ok, ws_ok = await _run_company_model_scenario(
        tmp_path,
        run_id="run-r2-prefill-timeout-recover",
        actuals_prep_response=prefill_prep,
        stage2a_behavior="prefill_only_timeout_then_manual_ok",
    )
    labels_ok = [lbl for lbl, _ in disp_ok]
    assert "模型构建与落盘" in labels_ok
    assert "模型构建与落盘（手工回退）" in labels_ok
    first_s2a_prompt = next(p for lbl, p in disp_ok if lbl == "模型构建与落盘")
    fallback_s2a_prompt = next(p for lbl, p in disp_ok if lbl == "模型构建与落盘（手工回退）")
    assert "actuals_prefill.xlsx" in first_s2a_prompt and "--staging --skip-recalc" in first_s2a_prompt
    assert "actuals_prefill.xlsx" not in fallback_s2a_prompt and "--skip-recalc" not in fallback_s2a_prompt
    assert (ws_ok / r_rel / "model_dump" / "actuals_prefill.xlsx").is_file()
    assert res_ok["ok"] is True
    assert res_ok["status"] == "pass"
    assert res_ok["failed_stages"] == []
    assert res_ok["actuals"]["used"] is False
    assert "超时" in (res_ok["actuals"]["skipped_reason"] or "")

    # Case B: Manual fallback ALSO fails -> fails_unusable, NEVER adopts actuals_prefill.xlsx!
    res_fail, _, ws_fail = await _run_company_model_scenario(
        tmp_path,
        run_id="run-r2-prefill-timeout-unusable",
        actuals_prep_response=prefill_prep,
        stage2a_behavior="prefill_only_timeout_then_manual_fail",
    )
    assert (ws_fail / r_rel / "model_dump" / "actuals_prefill.xlsx").is_file()
    assert res_fail["ok"] is False
    assert res_fail["status"] == "failed_unusable"
    assert res_fail["candidate_path"] is None
    assert res_fail["actuals"]["used"] is False


@pytest.mark.asyncio
async def test_autofill_prep_timeout_still_dispatches_stage2a_and_passes(
    tmp_path: Path,
) -> None:
    """Codex High #2: Required prep succeeds, optional autofill prep (Stage 1b) times out ->
    Stage 2a still dispatches on the clean manual path, failed_stages stays empty, actuals.used=False."""
    res, dispatched, _ = await _run_company_model_scenario(
        tmp_path,
        run_id="run-r2-autofill-prep-timeout",
        actuals_prep_response=RuntimeError("subagent timed out after 120s"),
        stage2a_behavior="normal",
        disk_actuals_prefill_applied=False,
    )
    labels = [lbl for lbl, _ in dispatched]
    assert labels[:3] == ["建模准备", "实际值自动填充准备", "模型构建与落盘"]
    s2a_prompt = next(p for lbl, p in dispatched if lbl == "模型构建与落盘")
    assert "--staging" not in s2a_prompt
    assert "actuals_plan.json" not in s2a_prompt
    assert res["ok"] is True
    assert res["status"] == "pass"
    assert res["failed_stages"] == []
    assert res["actuals"] == {
        "used": False,
        "period": None,
        "period_end": None,
        "filled_cells": None,
        "derived_cells": None,
        "pending_rows": None,
        "report_path": None,
        "skipped_reason": "实际值自动填充准备超时，已跳过并改走手工路径",
    }


@pytest.mark.asyncio
async def test_no_disclosure_fallback_and_actuals_used_verified_from_disk(
    tmp_path: Path,
) -> None:
    """No disclosure files keeps pipeline identical to today;
    actuals.used is True ONLY when the final candidate's coord_map confirms prefill was applied."""
    r_rel = "research/2026-12-09-model-ACME"

    # A. No disclosure files -> identical manual path
    res_manual, disp_manual, _ = await _run_company_model_scenario(
        tmp_path,
        run_id="run-r2-no-disclosures",
        actuals_prep_response={
            "summary": "本轮未使用自动填充：无对应期间披露文件",
            "actuals_plan_path": None,
            "actuals_report_path": None,
            "actuals_periods": [],
            "actuals_period_end": None,
            "actuals_skipped_reason": "无对应期间披露文件",
        },
        disk_actuals_prefill_applied=False,
    )
    assert res_manual["ok"] is True and res_manual["status"] == "pass"
    assert res_manual["failed_stages"] == []
    assert res_manual["actuals"] == {
        "used": False,
        "period": None,
        "period_end": None,
        "filled_cells": None,
        "derived_cells": None,
        "pending_rows": None,
        "report_path": None,
        "skipped_reason": "无对应期间披露文件",
    }
    s2a_manual = next(p for lbl, p in disp_manual if lbl == "模型构建与落盘")
    assert "--skip-recalc" not in s2a_manual and "actuals_prefill.xlsx" not in s2a_manual

    # B. Prefill values retained in final model -> actuals.used=True at delivery; Stage 2a does NOT run verify
    prep_ok = {
        "summary": "已生成预填计划",
        "actuals_plan_path": f"{r_rel}/model_dump/actuals_plan.json",
        "actuals_report_path": f"{r_rel}/model_dump/actuals-fill-report.md",
        "actuals_periods": ["FY2026Q2", "FY2026Q3"],
        "actuals_period_end": "2026-09-30",
        "actuals_filled_cells": 46,
        "actuals_derived_cells": 9,
        "actuals_pending_rows": 3,
        "actuals_skipped_reason": None,
    }
    default_plan_doc = {
        "mode": "update",
        "cell_edits": [
            {"sheet": "Model", "cell": "C2", "value": "3Q26"},
            {"sheet": "Model", "cell": "C3", "value": 125.0},
        ],
    }

    async def _verify_ok_override(payload: dict[str, Any]) -> dict[str, Any] | None:
        if payload.get("action") == "verify_actuals":
            assert payload.get("periods") == ["FY2026Q2", "FY2026Q3"]
            return {
                "ok": True,
                "status": "ok",
                "checked": 2,
                "matched": 2,
                "mismatched": 0,
                "uncalculated": 0,
                "missing_disclosed": 0,
                "report_path": f"{r_rel}/model_dump/actuals-fill-report.md",
                "reason": None,
            }
        return None

    res_auto, disp_auto, _ = await _run_company_model_scenario(
        tmp_path,
        run_id="run-r2-autofill-confirmed",
        actuals_prep_response=prep_ok,
        plan_doc=default_plan_doc,
        final_cells={"C2": "3Q26", "C3": 125.0},
        stage2a_extra={"actuals_applied": True},
        probe_override=_verify_ok_override,
    )
    assert res_auto["ok"] is True and res_auto["status"] == "pass"
    assert res_auto["actuals"]["used"] is True
    assert res_auto["actuals"]["period"] == "FY2026Q3"
    assert res_auto["actuals"]["period_end"] == "2026-09-30"
    assert res_auto["actuals"]["filled_cells"] == 46
    assert res_auto["actuals"]["derived_cells"] == 9
    assert res_auto["actuals"]["pending_rows"] == 3
    assert res_auto["actuals"]["report_path"] == f"{r_rel}/model_dump/actuals-fill-report.md"
    assert res_auto["actuals"]["skipped_reason"] is None
    assert res_auto["actuals"]["verify"]["status"] == "ok"
    assert f"{r_rel}/model_dump/actuals-fill-report.md" in res_auto["artifacts"]
    s2a_auto = next(p for lbl, p in disp_auto if lbl == "模型构建与落盘")
    # R3 Item 1: Stage 2a prompt no longer puts verify on its return path!
    assert "model_actuals_autofill.py verify" not in s2a_auto

    # C. R3 Item 3: Missing plan file (determination fails) -> actuals.used=False with reason
    res_plan_missing, _, _ = await _run_company_model_scenario(
        tmp_path,
        run_id="run-r3-plan-missing",
        actuals_prep_response=prep_ok,
        plan_doc=None,  # actuals_plan.json absent -> determination fails
        disk_actuals_prefill_applied=True,  # even if coord_map flag were set, final check fails -> False!
        stage2a_extra={"actuals_applied": True},
    )
    assert res_plan_missing["ok"] is True and res_plan_missing["status"] == "pass"
    assert res_plan_missing["actuals"]["used"] is False
    assert res_plan_missing["actuals"]["report_path"] is None
    assert res_plan_missing["actuals"]["skipped_reason"]


@pytest.mark.asyncio
async def test_verify_timeout_does_not_affect_modeling_pass(tmp_path: Path) -> None:
    """R3 Item 1: Optional verify times out at delivery -> modeling & recalc stay pass,
    failed_stages remains empty, actuals.verify records status='failed' with timeout reason."""
    r_rel = "research/2026-12-09-model-ACME"
    prep_ok = {
        "summary": "已生成预填计划",
        "actuals_plan_path": f"{r_rel}/model_dump/actuals_plan.json",
        "actuals_report_path": f"{r_rel}/model_dump/actuals-fill-report.md",
        "actuals_periods": ["FY2026Q3"],
        "actuals_period_end": "2026-09-30",
        "actuals_filled_cells": 12,
        "actuals_derived_cells": 2,
        "actuals_pending_rows": 1,
        "actuals_skipped_reason": None,
    }
    plan_doc = {
        "mode": "update",
        "cell_edits": [
            {"sheet": "Model", "cell": "C2", "value": "3Q26"},
            {"sheet": "Model", "cell": "C3", "value": 125.0},
        ],
    }

    async def _verify_timeout(payload: dict[str, Any]) -> dict[str, Any] | None:
        if payload.get("action") == "verify_actuals":
            raise TimeoutError("verify timed out after 30s")
        return None

    res, dispatched, _ = await _run_company_model_scenario(
        tmp_path,
        run_id="run-r3-verify-timeout",
        actuals_prep_response=prep_ok,
        plan_doc=plan_doc,
        final_cells={"C2": "3Q26", "C3": 125.0},
        probe_override=_verify_timeout,
    )
    s2a_prompt = next(p for lbl, p in dispatched if lbl == "模型构建与落盘")
    assert "model_actuals_autofill.py verify" not in s2a_prompt
    assert res["ok"] is True
    assert res["status"] == "pass"
    assert res["failed_stages"] == []
    assert res["actuals"]["used"] is True
    assert res["actuals"]["verify"]["status"] == "failed"
    assert "超时" in (res["actuals"]["verify"]["reason"] or "")


@pytest.mark.asyncio
async def test_row_insert_shifts_pending_cell_only_once_d6_to_d7(tmp_path: Path) -> None:
    """R3 Item 2: Inserting a row above row 6 shifts pending cell D6 -> D7 ONCE at delivery
    (never double-shifted to D8 even when verify runs)."""
    r_rel = "research/2026-12-09-model-ACME"
    prep_ok = {
        "summary": "已生成预填计划",
        "actuals_plan_path": f"{r_rel}/model_dump/actuals_plan.json",
        "actuals_report_path": f"{r_rel}/model_dump/actuals-fill-report.md",
        "actuals_periods": ["FY2026Q3"],
        "actuals_period_end": "2026-09-30",
        "actuals_filled_cells": 1,
        "actuals_derived_cells": 0,
        "actuals_pending_rows": 1,
        "actuals_skipped_reason": None,
    }
    plan_doc = {
        "mode": "update",
        "cell_edits": [{"sheet": "Model", "cell": "C3", "value": 125.0}],
    }
    initial_mapping = {
        "schema_version": 1,
        "ticker": "ACME",
        "rows": [],
        "pending_cells": ["Model!D6"],
    }
    # After inserting 1 row at row 6, baseline D6 moves to D7 (still a formula =C7*1.1)
    final_cells = {
        "C2": "2Q26",
        "D2": "3Q26",
        "C3": 125.0,
        "A7": "Other Expense",
        "C7": 50.0,
        "D7": "=C7*1.1",
    }
    coord_map_extra = {
        "ops": [{"op": "insert_rows", "sheet": "Model", "at": 6, "count": 1}],
        "touched_cells": {"Model": ["C3"]},
    }

    async def _verify_noop(payload: dict[str, Any]) -> dict[str, Any] | None:
        if payload.get("action") == "verify_actuals":
            return {"ok": True, "status": "ok", "checked": 0, "matched": 0, "mismatched": 0, "uncalculated": 0, "missing_disclosed": 0, "report_path": None, "reason": None}
        return None

    res, _, ws = await _run_company_model_scenario(
        tmp_path,
        run_id="run-r3-single-shift",
        actuals_prep_response=prep_ok,
        plan_doc=plan_doc,
        final_cells=final_cells,
        coord_map_extra=coord_map_extra,
        initial_mapping=initial_mapping,
        probe_override=_verify_noop,
    )
    assert res["ok"] is True and res["status"] == "pass"
    map_doc = json.loads((ws / "data" / "actuals" / "ACME" / "mapping.json").read_text(encoding="utf-8"))
    assert map_doc.get("pending_cells") == ["Model!D7"]


@pytest.mark.asyncio
async def test_prefill_failure_manual_fill_still_clears_pending_cell(tmp_path: Path) -> None:
    """R3 Item 2: Even when prefill fails and falls back to manual (actuals.used=False),
    delivery still reconciles pending_cells ONCE and clears the manually filled cell D5."""
    r_rel = "research/2026-12-09-model-ACME"
    prefill_prep = {
        "summary": "已生成预填计划",
        "actuals_plan_path": f"{r_rel}/model_dump/actuals_plan.json",
        "actuals_report_path": f"{r_rel}/model_dump/actuals-fill-report.md",
        "actuals_periods": ["FY2026Q3"],
        "actuals_period_end": "2026-09-30",
        "actuals_filled_cells": 1,
        "actuals_derived_cells": 0,
        "actuals_pending_rows": 1,
        "actuals_skipped_reason": None,
    }
    initial_mapping = {
        "schema_version": 1,
        "ticker": "ACME",
        "rows": [],
        "pending_cells": ["Model!D5", "Model!D6"],
    }
    # Manual fallback fills D5=250.0 (touched) while leaving D6 as forecast formula
    final_cells = {
        "C2": "2Q26",
        "D2": "3Q26",
        "A5": "Operating Expense",
        "C5": 200.0,
        "D5": 250.0,
        "A6": "Other Expense",
        "C6": 50.0,
        "D6": "=C6*1.1",
    }
    coord_map_extra = {"touched_cells": {"Model": ["D5"]}}

    res, _, ws = await _run_company_model_scenario(
        tmp_path,
        run_id="run-r3-manual-clears-pending",
        actuals_prep_response=prefill_prep,
        stage2a_behavior="prefill_only_timeout_then_manual_ok",
        final_cells=final_cells,
        coord_map_extra=coord_map_extra,
        initial_mapping=initial_mapping,
    )
    assert res["ok"] is True and res["status"] == "pass"
    assert res["actuals"]["used"] is False
    map_doc = json.loads((ws / "data" / "actuals" / "ACME" / "mapping.json").read_text(encoding="utf-8"))
    assert map_doc.get("pending_cells") == ["Model!D6"]


@pytest.mark.asyncio
async def test_prefill_cells_overwritten_by_manual_values_sets_actuals_used_false(tmp_path: Path) -> None:
    """R3 Item 3: Even if coord_map inherited actuals_prefill_applied=True and header C2 matches,
    when all numeric prefill cells are replaced by manual values in the final model,
    actuals.used MUST be False at delivery."""
    r_rel = "research/2026-12-09-model-ACME"
    prep_ok = {
        "summary": "已生成预填计划",
        "actuals_plan_path": f"{r_rel}/model_dump/actuals_plan.json",
        "actuals_report_path": f"{r_rel}/model_dump/actuals-fill-report.md",
        "actuals_periods": ["FY2026Q3"],
        "actuals_period_end": "2026-09-30",
        "actuals_filled_cells": 2,
        "actuals_derived_cells": 0,
        "actuals_pending_rows": 0,
        "actuals_skipped_reason": None,
    }
    plan_doc = {
        "mode": "update",
        "cell_edits": [
            {"sheet": "Model", "cell": "C2", "value": "3Q26"},
            {"sheet": "Model", "cell": "C3", "value": 125.0},
            {"sheet": "Model", "cell": "C4", "value": 45.0},
        ],
    }
    # Final model keeps header "3Q26" and even sets actuals_prefill_applied=True in coord_map,
    # BUT both numeric prefill cells C3 and C4 were overwritten with manual values!
    res, _, _ = await _run_company_model_scenario(
        tmp_path,
        run_id="run-r3-prefill-overwritten",
        actuals_prep_response=prep_ok,
        plan_doc=plan_doc,
        disk_actuals_prefill_applied=True,
        final_cells={"C2": "3Q26", "C3": 999.0, "C4": 888.0},
        stage2a_extra={"actuals_applied": True},
    )
    assert res["ok"] is True and res["status"] == "pass"
    assert res["actuals"]["used"] is False
    assert res["actuals"]["report_path"] is None
    assert "未保留" in (res["actuals"]["skipped_reason"] or "")


@pytest.mark.asyncio
async def test_delivery_optional_steps_skipped_when_remaining_budget_insufficient(
    tmp_path: Path,
) -> None:
    """R4 Item 1: When remaining global deadline budget is below the 90s reserve,
    all three optional delivery steps (check_used, pending_sync, verify) are skipped
    immediately without invoking probe actions, and modeling status stays 'pass'.
    When budget is sufficient, each step receives a bounded timeout <= remaining - 90s."""
    r_rel = "research/2026-12-09-model-ACME"
    prep_ok = {
        "summary": "已生成预填计划",
        "actuals_plan_path": f"{r_rel}/model_dump/actuals_plan.json",
        "actuals_report_path": f"{r_rel}/model_dump/actuals-fill-report.md",
        "actuals_periods": ["FY2026Q3"],
        "actuals_period_end": "2026-09-30",
        "actuals_filled_cells": 2,
        "actuals_derived_cells": 0,
        "actuals_pending_rows": 0,
        "actuals_skipped_reason": None,
    }
    plan_doc = {
        "mode": "update",
        "cell_edits": [{"sheet": "Model", "cell": "C3", "value": 125.0}],
    }

    # Case A: Remaining time < 90s -> all 3 optional steps skipped, pass unchanged
    called_actions_low: list[str] = []

    async def _track_low(payload: dict[str, Any]) -> dict[str, Any] | None:
        act = payload.get("action")
        if act:
            called_actions_low.append(str(act))
        return None

    res_low, _, _ = await _run_company_model_scenario(
        tmp_path,
        run_id="run-r4-low-budget",
        actuals_prep_response=prep_ok,
        plan_doc=plan_doc,
        final_cells={"C2": "3Q26", "C3": 125.0},
        run_deadline_at=time.time() + 45.0,
        probe_override=_track_low,
    )
    assert res_low["ok"] is True
    assert res_low["status"] == "pass"
    assert res_low["failed_stages"] == []
    assert "check_actuals_used" not in called_actions_low
    assert "reconcile_actuals_pending" not in called_actions_low
    assert "verify_actuals" not in called_actions_low
    assert res_low["actuals"]["check_used"]["status"] == "skipped"
    assert res_low["actuals"]["check_used"]["reason"]
    assert res_low["actuals"]["pending_sync"]["status"] == "skipped"
    assert res_low["actuals"]["pending_sync"]["reason"]
    assert res_low["actuals"]["verify"]["status"] == "skipped"
    assert res_low["actuals"]["verify"]["reason"]

    # Case B: Remaining time ~105s (~15s above reserve) -> each optional step gets timeout <= 15s
    seen_timeouts: dict[str, float] = {}

    async def _track_ok(payload: dict[str, Any]) -> dict[str, Any] | None:
        act = str(payload.get("action") or "")
        if act in ("check_actuals_used", "reconcile_actuals_pending", "verify_actuals"):
            seen_timeouts[act] = float(payload.get("timeout_seconds") or 0)
            if act == "verify_actuals":
                return {
                    "ok": True,
                    "status": "ok",
                    "checked": 1,
                    "matched": 1,
                    "mismatched": 0,
                    "uncalculated": 0,
                    "missing_disclosed": 0,
                    "report_path": f"{r_rel}/model_dump/actuals-fill-report.md",
                    "reason": None,
                }
        return None

    res_ok, _, _ = await _run_company_model_scenario(
        tmp_path,
        run_id="run-r4-bounded-timeout",
        actuals_prep_response=prep_ok,
        plan_doc=plan_doc,
        final_cells={"C2": "3Q26", "C3": 125.0},
        run_deadline_at=time.time() + 105.0,
        probe_override=_track_ok,
    )
    assert res_ok["ok"] is True and res_ok["status"] == "pass"
    assert set(seen_timeouts) == {"check_actuals_used", "reconcile_actuals_pending", "verify_actuals"}
    # check_used and verify get a bounded step timeout; the pending-cells sync runs
    # without one (a timed-out write could land after the next run), and is only
    # skipped up front when the run is near its deadline.
    for act in ("check_actuals_used", "verify_actuals"):
        t_val = seen_timeouts[act]
        assert 1 <= t_val <= 15, f"{act} received unbounded timeout {t_val}"
    assert seen_timeouts["reconcile_actuals_pending"] == 0


def test_update_mode_existing_actual_column_not_in_rollover_and_not_marked_pending(
    tmp_path: Path,
) -> None:
    """R4 Item 2: In update mode, an already-actual column (not forecast rolling over)
    is NOT included in rollover_actual_cols, so its existing untouched actual values
    are NOT written into mapping.json pending_cells."""
    ws = tmp_path / "ws_r4_existing_actual"
    base_model = ws / "model" / "ACME-model-v01.xlsx"
    base_model.parent.mkdir(parents=True, exist_ok=True)

    wb = openpyxl.Workbook()
    wb.calculation.fullCalcOnLoad = False
    ws0 = wb.active
    ws0.title = "Model"
    ws0["A1"] = "USD MM"
    ws0["B2"] = "1Q26"
    ws0["C2"] = "2Q26"  # Already an actual column (no 'E' suffix!)
    ws0["A3"] = "Income Statement"
    ws0["A4"] = "Revenue"
    ws0["B4"] = 100.0
    ws0["C4"] = 120.0   # Existing confirmed actual value (not touched in this plan)
    ws0["A5"] = "Operating Expense"
    ws0["B5"] = 40.0
    ws0["C5"] = None    # Missing actual cell filled in this plan
    wb.save(base_model)

    snap_dir = ws / "data" / "actuals" / "ACME"
    snap_dir.mkdir(parents=True, exist_ok=True)
    (snap_dir / "2026Q2.snapshot.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "ticker": "ACME",
                "period": "2026Q2",
                "fiscal_year_end_month": 12,
                "sources": [
                    {
                        "source_id": "10-Q-Q2",
                        "kind": "xbrl",
                        "form": "10-Q",
                        "path": "data/filings/ACME/q2.json",
                    }
                ],
                "facts": [
                    {
                        "fact_id": "opex-q2",
                        "source_id": "10-Q-Q2",
                        "concept": "us-gaap:OperatingExpenses",
                        "label": "Operating Expense",
                        "statement": "income",
                        "dimension": None,
                        "period": {"type": "duration", "start": "2026-04-01", "end": "2026-06-30", "span": "3M"},
                        "value": 45_000_000,
                        "unit_scale": 1,
                        "currency": "USD",
                        "value_kind": "money",
                        "derived": False,
                        "restated": False,
                        "locator": {"table": None, "row": None, "col": None},
                    }
                ],
                "warnings": [],
            }
        ),
        encoding="utf-8",
    )
    map_p = snap_dir / "mapping.json"
    map_p.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "ticker": "ACME",
                "model_basis": {
                    "fiscal_year_end_month": 12,
                    "percent_storage": "fraction",
                    "sheets": {"Model": {"currency": "USD", "unit_scale": 1_000_000, "status": "confirmed"}},
                },
                "rows": [
                    {
                        "row_key": "Model|income_statement|Revenue",
                        "sheet": "Model",
                        "section": "income_statement",
                        "label": "Revenue",
                        "row_hint": 4,
                        "row_type": "flow",
                        "role": "fill",
                        "value_kind": "money",
                        "scale": None,
                        "sign": 1,
                        "percent_storage": None,
                        "status": "confirmed",
                        "sources": [{"kind": "xbrl", "concept": "us-gaap:Revenues"}],
                    },
                    {
                        "row_key": "Model|income_statement|Operating Expense",
                        "sheet": "Model",
                        "section": "income_statement",
                        "label": "Operating Expense",
                        "row_hint": 5,
                        "row_type": "flow",
                        "role": "fill",
                        "value_kind": "money",
                        "scale": None,
                        "sign": 1,
                        "percent_storage": None,
                        "status": "confirmed",
                        "sources": [{"kind": "xbrl", "concept": "us-gaap:OperatingExpenses"}],
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    fp_base = model_fingerprint.build_fingerprint(base_model, ticker="ACME")
    plan_res = model_actuals_autofill.build_plan(
        workspace_dir=ws,
        ticker="ACME",
        fingerprint=fp_base,
        periods_args=["FY2026Q2"],
        mode="update",
    )
    assert plan_res["skipped"] is False
    plan_doc = plan_res["plan"]
    assert isinstance(plan_doc, dict)
    # Column C was already an actual column -> MUST NOT be added to rollover_actual_cols!
    assert "rollover_actual_cols" not in plan_doc
    assert any(e["cell"] == "C5" and e["value"] == pytest.approx(45.0) for e in plan_doc["cell_edits"])

    cand_model = ws / "model" / "ACME-model-v02.xlsx"
    cm_path = ws / "research" / "r1" / "model_dump" / "coord_map.json"
    cm_path.parent.mkdir(parents=True, exist_ok=True)
    app_res = model_edit.apply_edit_plan(
        baseline_path=base_model,
        ticker="ACME",
        plan=plan_doc,
        output_path=cand_model,
        workspace_dir=ws,
        fingerprint=fp_base,
        coord_map_out=cm_path,
        skip_recalc=True,
        mode="update",
    )
    assert app_res["status"] == "ok"
    cm_doc = json.loads(cm_path.read_text(encoding="utf-8"))
    assert not cm_doc.get("rollover_actual_cols")

    fp_final = model_fingerprint.build_fingerprint(cand_model, ticker="ACME")
    rec = model_actuals_autofill.reconcile_pending_cells(
        workspace_dir=ws,
        ticker="ACME",
        fingerprint=fp_final,
        coord_map=cm_doc,
    )
    assert rec["ok"] is True
    assert rec["remaining"] == []
    final_map = json.loads(map_p.read_text(encoding="utf-8"))
    assert "Model!C4" not in (final_map.get("pending_cells") or [])


def test_driver_input_constant_not_treated_as_confirmed_actual_in_reconcile_pending(
    tmp_path: Path,
) -> None:
    """R4 Item 3: A numeric constant cell whose fingerprint ``subcategory`` is
    ``driver_input`` (or ``consensus_snapshot``) MUST NOT be treated as a confirmed
    actual value and stays in ``mapping.json['pending_cells']``."""
    ws = tmp_path / "ws_r4_driver_subcat"
    map_p = ws / "data" / "actuals" / "ACME" / "mapping.json"
    map_p.parent.mkdir(parents=True, exist_ok=True)
    map_p.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "ticker": "ACME",
                "rows": [],
                "pending_cells": ["Model!D5", "Model!D6"],
            }
        ),
        encoding="utf-8",
    )

    fp_driver: dict[str, Any] = {
        "sheets": {
            "Model": {
                "period_axis": {"columns": {"D": {"header": "3Q26", "is_forecast": False}}},
                "cells": {
                    "D5": {
                        "category": "input",
                        "subcategory": "driver_input",
                        "formula": None,
                        "cached_value": 0.25,
                    },
                    "D6": {
                        "category": "input",
                        "subcategory": "consensus_snapshot",
                        "formula": None,
                        "cached_value": 300.0,
                    },
                },
            }
        }
    }
    cm_doc = {"touched_cells": {"Model": ["D5", "D6"]}}

    res1 = model_actuals_autofill.reconcile_pending_cells(
        workspace_dir=ws,
        ticker="ACME",
        fingerprint=fp_driver,
        coord_map=cm_doc,
    )
    assert res1["ok"] is True
    assert res1["cleared"] == []
    assert res1["remaining"] == ["Model!D5", "Model!D6"]

    # Once replaced by a genuine historical actual constant (subcategory='hist_actual'), it clears
    fp_actual = copy.deepcopy(fp_driver)
    fp_actual["sheets"]["Model"]["cells"]["D5"]["subcategory"] = "hist_actual"
    res2 = model_actuals_autofill.reconcile_pending_cells(
        workspace_dir=ws,
        ticker="ACME",
        fingerprint=fp_actual,
        coord_map=cm_doc,
    )
    assert res2["ok"] is True
    assert res2["cleared"] == ["Model!D5"]
    assert res2["remaining"] == ["Model!D6"]


# ---------------------------------------------------------------------------
# 4. Item 6: pending_cells reconciled against final model & coord_map
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pending_cells_reconcile_clears_manually_filled_and_keeps_unfilled(
    tmp_path: Path,
) -> None:
    """Item 6: After final model save, cells manually filled as actual constants
    (and touched in coord_map) are cleared from mapping.json pending_cells, while
    remaining formulas and untouched forecast constants stay pending."""
    ws = tmp_path / "ws_reconcile"
    model_path = ws / "model" / "ACME-model-v02.xlsx"
    model_path.parent.mkdir(parents=True, exist_ok=True)

    wb = openpyxl.Workbook()
    wb.calculation.fullCalcOnLoad = False
    ws0 = wb.active
    ws0.title = "Model"
    ws0["A1"] = "USD MM"
    ws0["C2"] = "2Q26"
    ws0["D2"] = "3Q26"
    ws0["A5"] = "Operating Expense"
    ws0["C5"] = 200.0
    ws0["D5"] = 250.0          # Manually filled actual constant (in coord_map touched_cells) -> CLEAR
    ws0["A6"] = "Other Expense"
    ws0["C6"] = 50.0
    ws0["D6"] = "=C6*1.1"      # Still forecast formula -> KEEP
    ws0["A7"] = "Legacy Estimate"
    ws0["C7"] = 10.0
    ws0["D7"] = 12.0           # Untouched pre-rollover constant (NOT in coord_map) -> KEEP
    wb.save(model_path)

    map_path = ws / "data" / "actuals" / "ACME" / "mapping.json"
    map_path.parent.mkdir(parents=True, exist_ok=True)
    map_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "ticker": "ACME",
                "rows": [],
                "pending_cells": ["Model!D5", "Model!D6", "Model!D7"],
            }
        ),
        encoding="utf-8",
    )

    cm_path = ws / "research" / "2026-12-09-model-ACME" / "model_dump" / "coord_map.json"
    cm_path.parent.mkdir(parents=True, exist_ok=True)
    cm_path.write_text(
        json.dumps({"touched_cells": {"Model": ["D5"]}, "rollover_actual_cells": {"Model": []}}),
        encoding="utf-8",
    )

    backend = _make_backend_autospec(ws)
    res = await probe_model_candidate(
        backend,
        {
            "action": "reconcile_actuals_pending",
            "workspace_dir": ".",
            "ticker": "ACME",
            "candidate_path": "model/ACME-model-v02.xlsx",
            "coord_map_path": "research/2026-12-09-model-ACME/model_dump/coord_map.json",
        },
    )
    assert res["ok"] is True
    assert res["updated"] is True
    assert res["cleared"] == ["Model!D5"]
    assert res["remaining"] == ["Model!D6", "Model!D7"]

    updated_map = json.loads(map_path.read_text(encoding="utf-8"))
    assert updated_map["pending_cells"] == ["Model!D6", "Model!D7"]

    # Also verify CLI ``reconcile-pending`` is idempotent when run again
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS_DIR / "model_actuals_autofill.py"),
            "reconcile-pending",
            "--workspace-dir",
            str(ws),
            "--ticker",
            "ACME",
            "--model",
            str(model_path),
            "--coord-map",
            str(cm_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    cli_out = json.loads(proc.stdout)
    assert cli_out["ok"] is True and cli_out["updated"] is False
    assert cli_out["remaining"] == ["Model!D6", "Model!D7"]


# ---------------------------------------------------------------------------
# 5. Item 4: status failure still registers cleanly via knowledge_update
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_status_failure_omits_actuals_through_and_knowledge_update_accepts_both(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Grok #4: When ``model_actuals_autofill.py status`` fails or returns empty,
    omitting ``actuals_through`` registers normally via ``knowledge_update(doc="models")``;
    records with ``actuals_through`` (autofill/manual) and legacy records both pass."""
    from src.dalton.database import knowledge as db_knowledge
    from src.dalton.database import verdicts as db_verdicts
    from src.dalton.tools.knowledge_tools import create_knowledge_tools
    from src.server.database import workspace as db_workspace

    # 1. Confirm `status` failing on a missing model exits non-zero (error case)
    proc_fail = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS_DIR / "model_actuals_autofill.py"),
            "status",
            "--workspace-dir",
            str(tmp_path),
            "--ticker",
            "ACME",
            "--model",
            str(tmp_path / "model" / "nonexistent.xlsx"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_fail.returncode != 0

    store: dict[str, list[dict[str, Any]]] = {}

    async def fake_latest_version(workspace_id: str, doc_key: str) -> dict[str, Any] | None:
        rows = store.get(doc_key, [])
        return rows[-1] if rows else None

    async def fake_latest_valid_version(workspace_id: str, doc_key: str) -> dict[str, Any] | None:
        rows = [r for r in store.get(doc_key, []) if r.get("schema_valid", True)]
        return rows[-1] if rows else None

    async def fake_list_all_latest(workspace_id: str, valid_only: bool = False) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for k, rows in store.items():
            filtered = [r for r in rows if r.get("schema_valid", True)] if valid_only else rows
            if filtered:
                out[k] = filtered[-1]
        return out

    async def fake_insert_version(
        *,
        user_id: str,
        workspace_id: str,
        doc_key: str,
        base_version_no: int | None,
        content: dict[str, Any],
        content_sha256: str,
        ops: list[dict[str, Any]] | None,
        reason: str,
        evidence_refs: list[dict[str, Any]] | None = None,
        source: str = "tool",
        warnings: list[dict[str, Any]] | None = None,
        schema_valid: bool = True,
        edited_path: str | None = None,
        thread_id: str | None = None,
        run_id: str | None = None,
        tool_call_id: str | None = None,
        enforce_base: bool = False,
    ) -> dict[str, Any]:
        rows = store.setdefault(doc_key, [])
        v_no = len(rows) + 1
        row = {
            "knowledge_version_id": f"kv-{doc_key}-{v_no}",
            "workspace_id": workspace_id,
            "doc_key": doc_key,
            "version_no": v_no,
            "base_version_no": base_version_no,
            "content": copy.deepcopy(content),
            "content_sha256": content_sha256,
            "ops": ops,
            "reason": reason,
            "source": source,
            "warnings": warnings or [],
            "schema_valid": schema_valid,
            "edited_path": edited_path,
            "files_written_at": None,
            "created_at": datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC),
        }
        rows.append(row)
        return row

    async def fake_mark_files_written(kv_id: str) -> None:
        for rows in store.values():
            for r in rows:
                if r["knowledge_version_id"] == kv_id:
                    r["files_written_at"] = datetime.now(UTC)

    async def fake_list_verdicts(workspace_id: str, limit: int = 60) -> list[dict[str, Any]]:
        return []

    async def fake_get_workspace(workspace_id: str) -> dict[str, Any] | None:
        return {"workspace_id": workspace_id, "user_id": "u-test", "name": "ACME"}

    monkeypatch.setattr(db_knowledge, "latest_version", create_autospec(db_knowledge.latest_version, side_effect=fake_latest_version))
    monkeypatch.setattr(db_knowledge, "latest_valid_version", create_autospec(db_knowledge.latest_valid_version, side_effect=fake_latest_valid_version))
    monkeypatch.setattr(db_knowledge, "list_all_latest_for_workspace", create_autospec(db_knowledge.list_all_latest_for_workspace, side_effect=fake_list_all_latest))
    monkeypatch.setattr(db_knowledge, "insert_version", create_autospec(db_knowledge.insert_version, side_effect=fake_insert_version))
    monkeypatch.setattr(db_knowledge, "mark_files_written", create_autospec(db_knowledge.mark_files_written, side_effect=fake_mark_files_written))
    monkeypatch.setattr(db_verdicts, "list_verdicts", create_autospec(db_verdicts.list_verdicts, side_effect=fake_list_verdicts))
    monkeypatch.setattr(db_workspace, "get_workspace", create_autospec(db_workspace.get_workspace, side_effect=fake_get_workspace))

    class _MemoryFS:
        def __init__(self) -> None:
            self.files: dict[str, str] = {}

        async def aread_text(self, path: str) -> str | None:
            return self.files.get(path)

        async def awrite_text(self, path: str, content: str) -> None:
            self.files[path] = content

    backend = _MemoryFS()
    tools = {t.name: t for t in create_knowledge_tools(filesystem_backend=backend)}
    update_tool = tools["knowledge_update"]
    read_tool = tools["knowledge_read"]

    cfg = {
        "configurable": {
            "user_id": "u-test",
            "workspace_id": "ws-acme",
            "turn_admitted_workspace_id": "ws-acme",
            "thread_id": "t-p2",
            "run_id": "r-p2",
        }
    }

    # 2. Register v01 omitting actuals_through (e.g. legacy record or status failed) -> succeeds
    legacy_models = {
        "schema_version": 1,
        "current": "v01",
        "versions": [
            {
                "id": "v01",
                "path": "model/ACME-model-v01.xlsx",
                "created_at": "2026-11-01T10:00:00Z",
                "reason": "初始建模（status 不可用时省略 actuals_through）",
                "recalculated": True,
            }
        ],
    }
    res1 = await update_tool.ainvoke(
        {
            "name": "knowledge_update",
            "args": {
                "doc": "models",
                "ops": [{"op": "create", "value": legacy_models}],
                "reason": "登记旧格式初始模型",
                "base_version": None,
            },
            "id": "tc-models-1",
            "type": "tool_call",
        },
        config=cfg,
    )
    assert "Saved models v1" in str(res1.content if hasattr(res1, "content") else res1)

    # 3. Append v02 with actuals_through (source="autofill") -> succeeds
    res2 = await update_tool.ainvoke(
        {
            "name": "knowledge_update",
            "args": {
                "doc": "models",
                "ops": [
                    {
                        "op": "append",
                        "path": "/versions",
                        "value": {
                            "id": "v02",
                            "path": "model/ACME-model-v02.xlsx",
                            "created_at": "2026-12-09T02:10:00Z",
                            "reason": "3Q26 业绩更新",
                            "recalculated": True,
                            "actuals_through": {
                                "period": "FY2026Q3",
                                "period_end": "2026-09-30",
                                "source": "autofill",
                            },
                        },
                    },
                    {"op": "set", "path": "/current", "value": "v02"},
                ],
                "reason": "登记 3Q26 自动填充更新版本",
                "base_version": 1,
            },
            "id": "tc-models-2",
            "type": "tool_call",
        },
        config=cfg,
    )
    assert "Saved models v2" in str(res2.content if hasattr(res2, "content") else res2)

    # 4. Append v03 omitting actuals_through after a status failure -> succeeds cleanly!
    res3 = await update_tool.ainvoke(
        {
            "name": "knowledge_update",
            "args": {
                "doc": "models",
                "ops": [
                    {
                        "op": "append",
                        "path": "/versions",
                        "value": {
                            "id": "v03",
                            "path": "model/ACME-model-v03.xlsx",
                            "created_at": "2026-12-09T04:00:00Z",
                            "reason": "status 报错时省略 actuals_through 照常登记",
                            "recalculated": True,
                        },
                    },
                    {"op": "set", "path": "/current", "value": "v03"},
                ],
                "reason": "status 失败仍正常登记新版本",
                "base_version": 2,
            },
            "id": "tc-models-3",
            "type": "tool_call",
        },
        config=cfg,
    )
    assert "Saved models v3" in str(res3.content if hasattr(res3, "content") else res3)

    read_res = await read_tool.ainvoke(
        {
            "name": "knowledge_read",
            "args": {"doc": "models"},
            "id": "tc-models-read",
            "type": "tool_call",
        },
        config=cfg,
    )
    read_out = json.loads(str(read_res.content if hasattr(read_res, "content") else read_res))
    versions = read_out["content"]["versions"]
    assert len(versions) == 3
    assert "actuals_through" not in versions[0]
    assert versions[1]["actuals_through"] == {
        "period": "FY2026Q3",
        "period_end": "2026-09-30",
        "source": "autofill",
    }
    assert "actuals_through" not in versions[2]

    # 5. Reject unknown extra property inside actuals_through
    res_bad = await update_tool.ainvoke(
        {
            "name": "knowledge_update",
            "args": {
                "doc": "models",
                "ops": [
                    {
                        "op": "append",
                        "path": "/versions",
                        "value": {
                            "id": "v04",
                            "path": "model/ACME-model-v04.xlsx",
                            "created_at": "2026-12-09T05:00:00Z",
                            "reason": "非法字段测试",
                            "actuals_through": {
                                "period": "FY2026Q3",
                                "extra_key": "forbidden",
                            },
                        },
                    }
                ],
                "reason": "测试额外字段被拒绝",
                "base_version": 3,
            },
            "id": "tc-models-bad",
            "type": "tool_call",
        },
        config=cfg,
    )
    out_bad = str(res_bad.content if hasattr(res_bad, "content") else res_bad)
    assert "Saved models v4" not in out_bad, out_bad
    assert "extra_key" in out_bad or "schema" in out_bad.lower() or "validation" in out_bad.lower()
