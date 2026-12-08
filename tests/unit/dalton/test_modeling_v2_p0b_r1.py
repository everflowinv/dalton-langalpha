"""Modeling v2 P0-b production acceptance fix round-1 regression tests.

Covers:
1. Deterministic host-side candidate probe (no LLM dispatch), real error
   classification (quota_exhausted / timeout / other), and pre-dispatch
   subagent quota-cooldown fallback along the configured fallback chain.
2. Manual continuation ledger ``run_id`` alignment via ``.progress.json``.
3. Line-item dominant number format majority vote & EPS / share-count regexes
   (synthetic PDD rows 45, 46, 48, 65, 76, 80, 83, 87).
4. Auto-creating ``README & Changelog`` at index 0 in ``model_edit.py``.
5. ``vs Consensus`` post-snapshot recalculation cache backfill & post-delivery
   cleanup of this round's temp / superseded files in ``model/``.
"""

from __future__ import annotations

import json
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
import model_consensus  # noqa: E402
import model_edit  # noqa: E402
import model_fingerprint  # noqa: E402
import model_xlsx_hooks  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_pdd_regression_workbook(path: Path) -> Path:
    """Create a synthetic workbook capturing PDD sheet rows 45, 46, 48, 65, 76, 80, 83, 87
    (labels, formulas, and stray historical '%' formats — without storing the real workbook)."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Model - PDD"

    ws["A1"] = "(RMB MM)"
    # Historical annual cols (E, F, G) + quarterly-backed annual cols (H=2026E, I=2027E)
    # + quarterly cols (J..M = 1Q26..4Q26E, N..Q = 1Q27E..4Q27E)
    headers = {
        5: "2023",
        6: "2024",
        7: "2025",
        8: "2026E",
        9: "2027E",
        10: "1Q26",
        11: "2Q26",
        12: "3Q26",
        13: "4Q26E",
        14: "1Q27E",
        15: "2Q27E",
        16: "3Q27E",
        17: "4Q27E",
    }
    for ci, text in headers.items():
        ws.cell(1, ci, text)

    ws.cell(2, 1, "Income statement")

    amt_fmt = "#,##0"
    eps_fmt = "0.00"
    pct_fmt = "0.0%"

    # Row 10: Total revenues (anchor for EPS & ratio)
    ws.cell(10, 4, "Total revenues")
    for ci, v in ((5, 247639), (6, 393836), (7, 431846)):
        c = ws.cell(10, ci, v)
        c.number_format = amt_fmt
    for ci, v in ((10, 100000), (11, 105000), (12, 108341), (13, 116871)):
        c = ws.cell(10, ci, v)
        c.number_format = amt_fmt
    c_h10 = ws.cell(10, 8, "=SUM(J10:M10)")
    c_h10.number_format = amt_fmt

    # Row 40: Net income
    ws.cell(40, 4, "Net income")
    for ci, v in ((10, 25000), (11, 27000), (12, 29541), (13, 30000)):
        c = ws.cell(40, ci, v)
        c.number_format = amt_fmt
    c_h40 = ws.cell(40, 8, "=SUM(J40:M40)")
    c_h40.number_format = amt_fmt

    # Row 45: Basic (weighted-average shares -> =AVERAGE(J45:M45))
    ws.cell(45, 4, "Basic")
    for ci, v in ((5, 5500), (6, 5550), (7, 5600), (10, 5610), (11, 5620), (12, 5634), (13, 5645)):
        c = ws.cell(45, ci, v)
        c.number_format = amt_fmt
    c_h45 = ws.cell(45, 8, "=AVERAGE(J45:M45)")
    c_h45.number_format = amt_fmt

    # Row 46: Diluted (weighted-average shares -> =AVERAGE(J46:M46))
    ws.cell(46, 4, "Diluted")
    for ci, v in ((5, 5800), (6, 5850), (7, 5880), (10, 5890), (11, 5900), (12, 5910), (13, 5911)):
        c = ws.cell(46, ci, v)
        c.number_format = amt_fmt
    c_h46 = ws.cell(46, 8, "=AVERAGE(J46:M46)")
    c_h46.number_format = amt_fmt

    # Row 48: Net income per share (EPS -> annual formula H40/H46*4, NOT sum of quarters)
    ws.cell(48, 4, "Net income per share")
    for ci, v in ((10, 4.24), (11, 4.58), (12, 5.00), (13, 5.08)):
        c = ws.cell(48, ci, v)
        c.number_format = eps_fmt
    c_h48 = ws.cell(48, 8, "=H40/H46*4")
    c_h48.number_format = eps_fmt

    # Row 65: Non-GAAP net income per share
    ws.cell(65, 4, "Non-GAAP net income per share")
    for ci, v in ((10, 4.50), (11, 4.80), (12, 5.26), (13, 5.40)):
        c = ws.cell(65, ci, v)
        c.number_format = eps_fmt
    c_h65 = ws.cell(65, 8, "=H40/H46*4.2")
    c_h65.number_format = eps_fmt

    # Row 70: Real ratio row (Operating margin) - must STILL classify as ratio!
    ws.cell(70, 4, "Operating margin")
    for ci in (5, 6, 7, 10, 11, 12, 13):
        c = ws.cell(70, ci, 0.28)
        c.number_format = pct_fmt
    c_h70 = ws.cell(70, 8, "=H40/H10")
    c_h70.number_format = pct_fmt

    # Operating / business submodel rows where historical annual columns carry stray '%' format
    # while populated quarterly & current annual columns carry amount format '#,##0':
    ws.cell(74, 1, "Operating metrics")

    # Row 76: GMV (flow row with stray '%' on first historical annual cols E, F, G!)
    ws.cell(76, 4, "GMV")
    for ci, v in ((5, 4000000), (6, 4800000), (7, 5400000)):
        c = ws.cell(76, ci, v)
        c.number_format = pct_fmt  # stray '%' format on historical annual cols
    for ci, v in ((10, 1400000), (11, 1500000), (12, 1550000), (13, 1650000)):
        c = ws.cell(76, ci, v)
        c.number_format = amt_fmt
    c_h76 = ws.cell(76, 8, "=SUM(J76:M76)")
    c_h76.number_format = amt_fmt

    # Row 80: Daily Volume (average row with stray '%' on E)
    ws.cell(80, 4, "Daily Volume")
    c_e80 = ws.cell(80, 5, 100)
    c_e80.number_format = pct_fmt
    for ci, v in ((10, 110), (11, 115), (12, 120), (13, 125)):
        c = ws.cell(80, ci, v)
        c.number_format = amt_fmt
    c_h80 = ws.cell(80, 8, "=AVERAGE(J80:M80)")
    c_h80.number_format = amt_fmt

    # Row 83: Commission fees (flow row with stray '%' on E, F)
    ws.cell(83, 4, "Commission fees")
    for ci, v in ((5, 90000), (6, 150000)):
        c = ws.cell(83, ci, v)
        c.number_format = pct_fmt
    for ci, v in ((10, 42000), (11, 45000), (12, 48522), (13, 52000)):
        c = ws.cell(83, ci, v)
        c.number_format = amt_fmt
    c_h83 = ws.cell(83, 8, "=SUM(J83:M83)")
    c_h83.number_format = amt_fmt

    # Row 87: S&M (flow row with stray '%' on E, F, G)
    ws.cell(87, 4, "S&M")
    for ci, v in ((5, 82000), (6, 111000), (7, 120000)):
        c = ws.cell(87, ci, v)
        c.number_format = pct_fmt
    for ci, v in ((10, 29000), (11, 30000), (12, 31000), (13, 33000)):
        c = ws.cell(87, ci, v)
        c.number_format = amt_fmt
    c_h87 = ws.cell(87, 8, "=SUM(J87:M87)")
    c_h87.number_format = amt_fmt

    wb.save(path)
    wb.close()

    # Stamp cached values on formula cells so model_check can evaluate C10 deterministically
    cached_vals = {
        "H10": "430212",
        "H40": "111541",
        "H45": "5627.25",
        "H46": "5902.75",
        "H48": "75.59",
        "H65": "79.36",
        "H70": "0.25927",
        "H76": "6100000",
        "H80": "117.5",
        "H83": "187522",
        "H87": "123000",
    }
    infos, payload = model_xlsx_hooks._read_package(path)
    parts = model_xlsx_hooks._sheet_parts(payload)
    sh_part = parts["Model - PDD"]
    root = etree.fromstring(payload[sh_part], model_xlsx_hooks._XML)
    sml = model_xlsx_hooks._SML
    for c_el in root.iter(f"{{{sml}}}c"):
        ref = (c_el.get("r") or "").upper()
        if ref in cached_vals:
            model_xlsx_hooks._apply_cached_value(c_el, None, cached_vals[ref])
    payload[sh_part] = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
    with zipfile.ZipFile(path, "w") as zout:
        for info in infos:
            zout.writestr(info, payload[info.filename], compress_type=info.compress_type)
    return path


# ---------------------------------------------------------------------------
# 1A & 1B: Deterministic candidate probe + real error classification
# ---------------------------------------------------------------------------

def test_classify_workflow_error_categories() -> None:
    from src.dalton.workflows.modeling_probe import classify_workflow_error

    assert classify_workflow_error(
        "error", "ERROR: Error code: 402 - {'error': 'Grok Build usage balance exhausted'}"
    ) == "quota_exhausted"
    assert classify_workflow_error(
        "error", "grok-4.7-oauth 的账户余额已用完；可以换用其他模型派发，或充值后再派"
    ) == "quota_exhausted"
    assert classify_workflow_error("timeout", "Timed out after 1800s") == "timeout"
    assert classify_workflow_error("error", "subagent crashed unexpectedly") == "other"


@pytest.mark.asyncio
async def test_deterministic_candidate_probe_adopts_v02_after_402_without_llm_dispatch(
    tmp_path: Path,
) -> None:
    """When stage2a writes v02 + matching publish receipt and then dies on 402 balance
    exhausted, WorkflowDriver's deterministic probeModelCandidate verifies v02 on disk
    with ZERO LLM subagent dispatches for '核验候选落盘' and adopts it cleanly."""
    from ptc_agent.agent.middleware.background_subagent.workflow.engine import (
        WorkflowLimits,
        run_workflow_script,
    )
    from ptc_agent.agent.middleware.background_subagent.workflow.prebuilt import (
        read_assembled_workflow_file,
    )
    from src.dalton.workflows.modeling_probe import (
        classify_workflow_error,
        probe_model_candidate,
    )

    ws = tmp_path
    model_dir = ws / "model"
    model_dir.mkdir(parents=True, exist_ok=True)
    base = ws / "ecom_20261008.xlsx"
    _make_pdd_regression_workbook(base)
    cand = model_dir / "ecom_20261008_v02.xlsx"
    _make_pdd_regression_workbook(cand)
    cand_sha = model_fingerprint.file_sha256(cand)
    base_sha = model_fingerprint.file_sha256(base)

    run_id = "aPpOOQ"
    r_rel = "research/2026-11-28-model-PDD"
    dump_dir = ws / r_rel / "model_dump"
    dump_dir.mkdir(parents=True, exist_ok=True)
    cm_path = dump_dir / "coord_map.json"
    cm_text = json.dumps(
        {"run_id": run_id, "candidate_sha256": cand_sha, "touched_cells": {}},
        indent=2,
    ) + "\n"
    cm_path.write_text(cm_text, encoding="utf-8")
    cm_sha = model_fingerprint.file_sha256(cm_path)
    # Write matching publish receipt on disk (exactly as model_edit.py does)
    rcpt_path = model_edit.publish_receipt_path(cand)
    rcpt_path.write_text(
        json.dumps(
            {
                "run_id": run_id,
                "candidate_path": "model/ecom_20261008_v02.xlsx",
                "candidate_abs_path": str(cand),
                "candidate_sha256": cand_sha,
                "coord_map_path": f"{r_rel}/model_dump/coord_map.json",
                "coord_map_abs_path": str(cm_path),
                "coord_map_sha256": cm_sha,
            }
        ),
        encoding="utf-8",
    )

    script = read_assembled_workflow_file(REPO_ROOT / "workflows" / "company-model" / "workflow.js")
    params = {
        "ticker": "PDD",
        "company": "PDD Holdings",
        "workspace_dir": ".",
        "as_of": "2026-11-28",
        "progress_path": f"{r_rel}/.progress.json",
        "mode": "update",
        "model_path": "ecom_20261008.xlsx",
        "__run_id": run_id,
    }

    local_backend = SimpleNamespace(workspace_dir=str(ws))
    dispatched_labels: list[str] = []
    last_errors: dict[str, dict[str, Any]] = {}

    class DeterministicHost:
        allow_modeling_host_calls = True

        async def agent(self, prompt: str, opts: dict[str, Any]) -> Any:
            label = str(opts.get("label") or "")
            dispatched_labels.append(label)
            if label == "建模准备":
                return {
                    "files": [f"{r_rel}/model_dump/PDD-fingerprint.json"],
                    "summary": "prep ok",
                    "mode": "update",
                    "baseline_path": "ecom_20261008.xlsx",
                    "baseline_sha256": base_sha,
                    "fingerprint_path": f"{r_rel}/model_dump/PDD-fingerprint.json",
                    "consensus_path": "data/consensus/2026-11-28_2356.json",
                    "planned_output_path": "model/ecom_20261008_v02.xlsx",
                    "baseline_health_warning": None,
                }
            if label == "模型构建与落盘":
                err = "ERROR: Error code: 402 - {'error': 'Grok Build usage balance exhausted'}"
                last_errors[label] = {
                    "status": "error",
                    "error": err,
                    "category": classify_workflow_error("error", err),
                }
                return None
            if label == "一致预期对照":
                return {
                    "files": [
                        "model/ecom_20261008_v02.xlsx",
                        f"{r_rel}/model_dump/consensus-diff.md",
                        f"{r_rel}/model_dump/consensus-diff.json",
                    ],
                    "summary": "cons ok",
                    "candidate_path": "model/ecom_20261008_v02.xlsx",
                    "model_sha256": cand_sha,
                    "recalc_status": "ok",
                    "consensus_status": "ok",
                    "consensus_diff_generated": True,
                }
            if label == "模型本轮范围检查":
                dump_dir_p = ws / r_rel / "model_dump"
                dump_dir_p.mkdir(parents=True, exist_ok=True)
                (dump_dir_p / "remaining-issues.md").write_text("- recalc degraded\n", encoding="utf-8")
                (dump_dir_p / "model-verification.json").write_text(
                    json.dumps({
                        "schema_version": 2,
                        "run_id": run_id,
                        "final_status": "delivered_with_open_issues",
                        "final_model_path": "model/ecom_20261008_v02.xlsx",
                        "final_model_sha256": cand_sha,
                        "remaining_issues_path": f"{r_rel}/model_dump/remaining-issues.md",
                    }),
                    encoding="utf-8",
                )
                return {
                    "files": [
                        f"{r_rel}/model_dump/model-check.md",
                        f"{r_rel}/model_dump/model-verification.json",
                        f"{r_rel}/model_dump/remaining-issues.md",
                    ],
                    "summary": "checked with recalc degraded",
                    "readable": True,
                    "final_status": "delivered_with_open_issues",
                    "model_sha256": cand_sha,
                    "actionable_count": 0,
                    "actionable_issues": [],
                    "baseline_legacy_issues": [],
                    "missing_evidence_issues": [],
                    "not_applicable_issues": [],
                    "missing_required_sheets": [],
                    "remaining_issues_path": f"{r_rel}/model_dump/remaining-issues.md",
                    "summary_10lines": "v02 adopted",
                }
            raise AssertionError(f"unexpected LLM dispatch: {label}")

        def phase(self, title: str) -> None:
            pass

        def log(self, message: str) -> None:
            pass

        def last_dispatch_error(self, label: str) -> dict[str, Any] | None:
            return last_errors.get(label)

        async def probe_model_candidate(self, spec: dict[str, Any]) -> dict[str, Any]:
            disp_lbl = str(spec.get("dispatch_label") or "")
            return await probe_model_candidate(
                local_backend,
                spec,
                last_dispatch_error=last_errors.get(disp_lbl),
            )

    outcome = await run_workflow_script(
        script, params, DeterministicHost(), WorkflowLimits(memory_limit_mb=64, cpu_budget_s=10.0)
    )
    assert outcome.status == "completed", outcome.error
    res = outcome.result
    assert res["ok"] is True
    assert res["status"] == "delivered_with_open_issues"
    assert res["candidate_path"] == "model/ecom_20261008_v02.xlsx"
    assert res["model_sha256"] == cand_sha
    # Deterministic probe NEVER dispatches an LLM subagent for 核验候选落盘
    assert "核验候选落盘" not in dispatched_labels


@pytest.mark.asyncio
async def test_failure_reason_reports_quota_exhausted_not_timeout_when_no_candidate(
    tmp_path: Path,
) -> None:
    """When stage2a fails on 402 balance exhausted without writing v02, failure_reason
    must classify as quota_exhausted ('额度耗尽'), NOT '候选核验超时'."""
    from ptc_agent.agent.middleware.background_subagent.workflow.engine import (
        WorkflowLimits,
        run_workflow_script,
    )
    from ptc_agent.agent.middleware.background_subagent.workflow.prebuilt import (
        read_assembled_workflow_file,
    )
    from src.dalton.workflows.modeling_probe import (
        classify_workflow_error,
        probe_model_candidate,
    )

    ws = tmp_path
    base = ws / "ecom_20261008.xlsx"
    _make_pdd_regression_workbook(base)
    base_sha = model_fingerprint.file_sha256(base)
    r_rel = "research/2026-11-28-model-PDD"
    (ws / r_rel / "model_dump").mkdir(parents=True, exist_ok=True)
    script = read_assembled_workflow_file(REPO_ROOT / "workflows" / "company-model" / "workflow.js")
    params = {
        "ticker": "PDD",
        "company": "PDD Holdings",
        "workspace_dir": ".",
        "as_of": "2026-11-28",
        "progress_path": f"{r_rel}/.progress.json",
        "mode": "update",
        "model_path": "ecom_20261008.xlsx",
        "__run_id": "aPpOOQ",
    }

    local_backend = SimpleNamespace(workspace_dir=str(ws))
    last_errors: dict[str, dict[str, Any]] = {}

    class QuotaFailHost:
        allow_modeling_host_calls = True

        async def agent(self, prompt: str, opts: dict[str, Any]) -> Any:
            label = str(opts.get("label") or "")
            if label == "建模准备":
                return {
                    "files": [f"{r_rel}/model_dump/PDD-fingerprint.json"],
                    "summary": "prep ok",
                    "mode": "update",
                    "baseline_path": "ecom_20261008.xlsx",
                    "baseline_sha256": base_sha,
                    "fingerprint_path": f"{r_rel}/model_dump/PDD-fingerprint.json",
                    "consensus_path": "data/consensus/2026-11-28_2356.json",
                    "planned_output_path": "model/ecom_20261008_v02.xlsx",
                    "baseline_health_warning": None,
                }
            if label == "模型构建与落盘":
                err = "ERROR: Error code: 402 - {'error': 'Grok Build usage balance exhausted'}"
                last_errors[label] = {
                    "status": "error",
                    "error": err,
                    "category": classify_workflow_error("error", err),
                }
                return None
            raise AssertionError(f"unexpected dispatch: {label}")

        def phase(self, title: str) -> None:
            pass

        def log(self, message: str) -> None:
            pass

        def last_dispatch_error(self, label: str) -> dict[str, Any] | None:
            return last_errors.get(label)

        async def probe_model_candidate(self, spec: dict[str, Any]) -> dict[str, Any]:
            disp_lbl = str(spec.get("dispatch_label") or "")
            return await probe_model_candidate(
                local_backend,
                spec,
                last_dispatch_error=last_errors.get(disp_lbl),
            )

    outcome = await run_workflow_script(
        script, params, QuotaFailHost(), WorkflowLimits(memory_limit_mb=64, cpu_budget_s=10.0)
    )
    assert outcome.status == "completed", outcome.error
    res = outcome.result
    assert res["status"] == "failed_unusable"
    assert res["failure_category"] == "quota_exhausted"
    assert "额度耗尽" in res["failure_reason"]
    assert "超时" not in res["failure_reason"]


# ---------------------------------------------------------------------------
# 1C: Subagent dispatch quota-cooldown fallback
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_subagent_dispatch_falls_back_when_primary_in_quota_cooldown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When grok-4.7-oauth is in Redis cooldown, dispatch_background_subagent switches to the
    next non-cooled-down model in fallback_models via task_models + graph_on, skipping
    cooled-down/refused candidates; when all fallbacks fail, raises SpawnError clearly."""
    from ptc_agent.agent.middleware.background_subagent import dispatch as dispatch_mod
    from ptc_agent.agent.middleware.background_subagent.middleware import (
        BackgroundSubagentMiddleware,
    )
    from ptc_agent.agent.middleware.background_subagent.spawn import SpawnError
    from ptc_agent.config.agent import TaskAsk, TaskModel, TaskModelRefused, TaskModelResolver
    from src.dalton.llm.oauth_refresh import OAuthRebuildSpec, tag_oauth_client
    from src.utils.cache.redis_cache import RedisCacheClient

    def _oauth_client(model_name: str, provider: str, cred_id: str) -> Any:
        c = SimpleNamespace(
            model=model_name,
            metadata={
                "billing_type": "oauth",
                "pricing_provider": provider,
                "manifest_model": model_name,
            },
        )
        tag_oauth_client(
            c,
            OAuthRebuildSpec(
                user_id="u-fb",
                model_name=model_name,
                provider=provider,
                account_id=f"acct-{cred_id}",
                credential_id=cred_id,
            ),
        )
        return c

    grok_client = _oauth_client("grok-4.7-oauth", "xai-grok-oauth", "cred-grok")
    cooled_fb = _oauth_client("gemini-4-neon-high-oauth", "antigravity-oauth", "cred-ag")
    healthy_fb = _oauth_client("claude-opus-5-5-oauth", "claude-oauth", "cred-claude")

    store = {
        "dalton:quota_exhausted:u-fb:xai-grok-oauth:model:grok-4.7-oauth:cred-grok": {
            "expires_at": 1_900_000_000.0,
            "model": "grok-4.7-oauth",
            "status_code": 402,
            "refusal": {"reason": "out_of_credit"},
        },
        "dalton:quota_exhausted:u-fb:antigravity-oauth:vendor:google:cred-ag": {
            "expires_at": 1_900_000_000.0,
            "model": "gemini-4-neon-high-oauth",
            "status_code": 429,
            "refusal": {"reason": "plan_limit"},
        },
    }
    fake_cache = create_autospec(RedisCacheClient, instance=True)
    fake_cache.get.side_effect = lambda key: store.get(key)
    monkeypatch.setattr("src.utils.cache.redis_cache.get_cache_client", lambda: fake_cache)
    monkeypatch.setattr("ptc_agent.agent.middleware.model_resilience.time.time", lambda: 1_800_000_000.0)
    monkeypatch.setattr("src.dalton.credentials.get_team_credential_holder_id", lambda: None)

    resolver = create_autospec(TaskModelResolver, instance=True)

    async def _resolve(ask: TaskAsk, subagent_type: str):
        _ = subagent_type
        if ask.model == "policy-denied-model":
            return TaskModelRefused("denied", "policy refused")
        if ask.model == "gemini-4-neon-high-oauth":
            return TaskModel(
                name="gemini-4-neon-high-oauth",
                display_name="Gemini 4 Neon High",
                client=cooled_fb,
                guidance=None,
                model=None,
            )
        if ask.model == "claude-opus-5-5-oauth":
            return TaskModel(
                name="claude-opus-5-5-oauth",
                display_name="Claude Opus 5.5",
                client=healthy_fb,
                guidance=None,
                model=None,
            )
        return None

    resolver.resolve.side_effect = _resolve

    mw = BackgroundSubagentMiddleware(
        subagent_types=frozenset({"general-purpose"}),
        default_model_client=grok_client,
        subagent_clients={"general-purpose": grok_client},
        task_models=resolver,
        fallback_models=("policy-denied-model", "gemini-4-neon-high-oauth", "claude-opus-5-5-oauth"),
    )

    compiled_calls: list[tuple[str, str]] = []
    fallback_graph = object()

    def _graph_on(sub_type: str, tm: TaskModel) -> Any:
        compiled_calls.append((sub_type, tm.name))
        return fallback_graph

    spawned_args: list[Any] = []

    async def _fake_spawn(_mw, task, runner, **_kw):
        spawned_args.append((task, runner))

    monkeypatch.setattr(dispatch_mod, "spawn_task_writer", _fake_spawn)

    task = await dispatch_mod.dispatch_background_subagent(
        mw,
        {"general-purpose": object()},
        subagent_type="general-purpose",
        description="model check",
        prompt="run check",
        parent_thread_id="t-1",
        run_id="r-1",
        base_configurable={"user_id": "u-fb"},
        graph_on=_graph_on,
    )
    assert compiled_calls == [("general-purpose", "claude-opus-5-5-oauth")]
    assert task.runs_on is not None and task.runs_on.name == "claude-opus-5-5-oauth"
    assert len(spawned_args) == 1

    # Case 2: All fallbacks unavailable/cooled-down -> clear SpawnError, no registration
    mw_no_fb = BackgroundSubagentMiddleware(
        subagent_types=frozenset({"general-purpose"}),
        default_model_client=grok_client,
        subagent_clients={"general-purpose": grok_client},
        task_models=resolver,
        fallback_models=("policy-denied-model", "gemini-4-neon-high-oauth"),
    )
    reg_spy = create_autospec(mw_no_fb.registry.register)
    monkeypatch.setattr(mw_no_fb.registry, "register", reg_spy)

    with pytest.raises(SpawnError) as exc_info:
        await dispatch_mod.dispatch_background_subagent(
            mw_no_fb,
            {"general-purpose": object()},
            subagent_type="general-purpose",
            description="model check",
            prompt="run check",
            parent_thread_id="t-1",
            run_id="r-1",
            base_configurable={"user_id": "u-fb"},
            graph_on=_graph_on,
        )
    msg = str(exc_info.value)
    assert "grok-4.7-oauth 的账户余额已用完" in msg
    assert "已按回退链尝试" in msg
    assert reg_spy.call_count == 0


# ---------------------------------------------------------------------------
# 2: Manual continuation ledger run_id consistency via .progress.json
# ---------------------------------------------------------------------------

def test_manual_continuation_reads_run_id_from_progress_json_and_passes_verify_done(
    tmp_path: Path,
) -> None:
    """When .progress.json holds a workflow run_id (e.g. aPpOOQ) and manual continuation
    invokes write_check_and_ledger / write_fallback_ledger without --run-id, the ledger
    records run_id='aPpOOQ' so verify_done matches; pure manual (no .progress.json) keeps None."""
    ws = tmp_path
    model_dir = ws / "model"
    model_dir.mkdir(parents=True, exist_ok=True)
    cand = model_dir / "ecom_20261008_v03.xlsx"
    _make_pdd_regression_workbook(cand)

    # Case A: .progress.json exists from workflow run aPpOOQ
    rdir = ws / "research" / "2026-11-28-model-PDD"
    rdir.mkdir(parents=True, exist_ok=True)
    (rdir / ".progress.json").write_text(
        json.dumps({"workflow": "company-model", "run_id": "aPpOOQ", "status": "completed"}),
        encoding="utf-8",
    )

    fb = model_check.write_fallback_ledger(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir,
        candidate_path=cand,
        kind="modeling",
        failed_stages=["check", "consensus"],
        run_id=None,
        workflow="company-model",
    )
    assert fb["ledger"]["run_id"] == "aPpOOQ"
    vd = model_check.verify_done(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir,
        expected_run_id="aPpOOQ",
        expected_workflow="company-model",
    )
    assert vd["ok"] is True, vd["errors"]

    # Also verify write_check_and_ledger without explicit run_id picks up aPpOOQ
    rdir2 = ws / "research" / "2026-11-28-model-PDD-chk"
    rdir2.mkdir(parents=True, exist_ok=True)
    (rdir2 / ".progress.json").write_text(
        json.dumps({"workflow": "company-model", "run_id": "aPpOOQ", "status": "completed"}),
        encoding="utf-8",
    )
    chk = model_check.write_check_and_ledger(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir2,
        candidate_path=cand,
        run_id=None,
        workflow="company-model",
    )
    assert chk["ledger"]["run_id"] == "aPpOOQ"
    vd2 = model_check.verify_done(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir2,
        expected_run_id="aPpOOQ",
        expected_workflow="company-model",
    )
    assert vd2["ok"] is True, vd2["errors"]

    # Case B: Pure manual run (no .progress.json) keeps run_id=None and passes manual=True
    rdir_manual = ws / "research" / "2026-11-28-model-PDD-manual"
    rdir_manual.mkdir(parents=True, exist_ok=True)
    fb_m = model_check.write_fallback_ledger(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir_manual,
        candidate_path=cand,
        kind="modeling",
        failed_stages=["check", "consensus"],
        run_id=None,
        workflow="company-model",
    )
    assert fb_m["ledger"]["run_id"] is None
    vd_m = model_check.verify_done(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir_manual,
        manual=True,
        expected_workflow="company-model",
    )
    assert vd_m["ok"] is True, vd_m["errors"]


# ---------------------------------------------------------------------------
# 3: Line-item inference regression on PDD rows 45, 46, 48, 65, 76, 80, 83, 87
# ---------------------------------------------------------------------------

def test_pdd_rows_dominant_format_and_shares_eps_line_item_inference(tmp_path: Path) -> None:
    """Regression test using synthetic PDD rows 45, 46, 48, 65, 76, 80, 83, 87:
    - Majority-vote dominant number format prevents stray historical '%' from turning
      GMV (76), Daily Volume (80), Commission fees (83), S&M (87) into ratio rows.
    - Basic (45) / Diluted (46) shares and Net income per share (48) / Non-GAAP (65)
      are no longer misclassified as flow rows."""
    wb_path = _make_pdd_regression_workbook(tmp_path / "pdd_synth.xlsx")
    fp = model_fingerprint.build_fingerprint(wb_path, ticker="PDD")
    lim = fp["sheets"]["Model - PDD"]["line_item_map"]

    assert lim["45"]["row_type"] == "average"
    assert lim["46"]["row_type"] == "average"
    assert lim["48"]["row_type"] == "eps"
    assert lim["65"]["row_type"] == "eps"
    assert lim["70"]["row_type"] == "ratio"
    assert lim["76"]["row_type"] == "flow"
    assert lim["76"]["num_fmt"] == "#,##0"
    assert lim["80"]["row_type"] == "average"
    assert lim["83"]["row_type"] == "flow"
    assert lim["87"]["row_type"] == "flow"

    # Run full C10 check touching annual col H -> ZERO C10 actionable false positives
    cm = {
        "ops": [],
        "touched_cells": {
            "Model - PDD": [f"H{r}" for r in (45, 46, 48, 65, 70, 76, 80, 83, 87)]
        },
        "rollover_actual_cells": {},
        "added_period_cols": {},
    }
    res = model_check.run_checks(
        candidate_path=wb_path,
        ticker="PDD",
        baseline_path=wb_path,
        fingerprint=fp,
        coord_map=cm,
    )
    c10_actionable = [
        f for f in res["findings"] if f.get("check") == "C10" and f["severity_class"] == "actionable"
    ]
    assert c10_actionable == [], c10_actionable


# ---------------------------------------------------------------------------
# 4: Auto-create README & Changelog in model_edit.py
# ---------------------------------------------------------------------------

def test_model_edit_creates_readme_changelog_at_index_0_when_missing(tmp_path: Path) -> None:
    """Workbooks without a README & Changelog sheet get one auto-created at index 0
    with standard headers and the current changelog entry, clearing C01 cleanly."""
    ws = tmp_path
    base = ws / "ecom_base.xlsx"
    # Build base with Model - PDD + non-target Model - JD and stamped cached values
    _make_pdd_regression_workbook(base)
    wb = openpyxl.load_workbook(base)
    ws_jd = wb.create_sheet("Model - JD")
    ws_jd["A1"] = "(RMB MM)"
    ws_jd["D4"] = "Total revenues"
    ws_jd["E4"] = 999999
    wb.save(base)
    wb.close()
    # Re-stamp cached values on Model - PDD after openpyxl save
    infos, payload = model_xlsx_hooks._read_package(base)
    parts = model_xlsx_hooks._sheet_parts(payload)
    sh_part = parts["Model - PDD"]
    root = etree.fromstring(payload[sh_part], model_xlsx_hooks._XML)
    sml = model_xlsx_hooks._SML
    for c_el in root.iter(f"{{{sml}}}c"):
        if c_el.find(f"{{{sml}}}f") is not None:
            model_xlsx_hooks._apply_cached_value(c_el, None, "100")
    payload[sh_part] = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
    with zipfile.ZipFile(base, "w") as zout:
        for info in infos:
            zout.writestr(info, payload[info.filename], compress_type=info.compress_type)

    fp = model_fingerprint.build_fingerprint(base, ticker="PDD")
    out_p = ws / "model" / "ecom_base_v02.xlsx"
    plan = {
        "cell_edits": [
            {"sheet": "Model - PDD", "cell": "M10", "value": 117000, "role": "driver_assumption"}
        ],
        "changelog_entry": {
            "version": "v02",
            "date": "2026-11-28",
            "baseline": "ecom_base.xlsx",
            "summary": "Updated PDD 3Q26 actuals and 4Q26E forecast",
            "drivers": "Raised 4Q26E revenue to 117,000",
            "consensus_rationale": "Within ±5% of Street consensus",
        },
    }
    res = model_edit.apply_edit_plan(
        baseline_path=base,
        ticker="PDD",
        plan=plan,
        output_path=out_p,
        workspace_dir=ws,
        fingerprint=fp,
        skip_recalc=True,
        mode="update",
    )
    assert res["status"] == "ok"

    wb_out = openpyxl.load_workbook(out_p, data_only=False)
    try:
        assert wb_out.sheetnames == ["Model - PDD", "Model - JD", "README & Changelog"]
        ws_rm = wb_out["README & Changelog"]
        headers = [ws_rm.cell(1, c).value for c in range(1, 7)]
        assert headers == [
            "Version",
            "Date",
            "Baseline",
            "Scope",
            "Key Driver Changes & Rationale",
            "Consensus Diff Rationale",
        ]
        row2 = [ws_rm.cell(2, c).value for c in range(1, 7)]
        assert row2 == [
            "v02",
            "2026-11-28",
            "ecom_base.xlsx",
            "Updated PDD 3Q26 actuals and 4Q26E forecast",
            "Raised 4Q26E revenue to 117,000",
            "Within ±5% of Street consensus",
        ]
    finally:
        wb_out.close()

    chk = model_check.run_checks(
        candidate_path=out_p,
        ticker="PDD",
        baseline_path=base,
        fingerprint=fp,
        coord_map=res["coord_map"],
    )
    c01_actionable = [
        f for f in chk["findings"] if f.get("check") == "C01" and f["severity_class"] == "actionable"
    ]
    assert c01_actionable == [], c01_actionable


# ---------------------------------------------------------------------------
# 5A: vs Consensus!E2:E9 post-snapshot recalc / cache backfill
# ---------------------------------------------------------------------------

def test_consensus_write_snapshot_backfills_diff_caches_via_recalculate_keep_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """model_consensus.write_consensus_snapshot runs recalculate_keep_cache on the
    consensus sheet so E2:E9 diff formulas get cached <v> values while untouched sheets
    keep byte-for-byte donor caches."""
    wb_path = tmp_path / "model" / "PDD-model-v02.xlsx"
    wb_path.parent.mkdir(parents=True, exist_ok=True)
    _make_pdd_regression_workbook(wb_path)

    # Pre-seed an existing 'vs Consensus' sheet with C2:C3 House formulas and E2:E3 Diff formulas
    wb = openpyxl.load_workbook(wb_path)
    ws_c = wb.create_sheet("vs Consensus")
    for idx, h in enumerate(
        ["Period", "Metric", "House", "Consensus Snapshot", "Diff %", "Source Type", "As-Of Date", "Rationale"],
        start=1,
    ):
        ws_c.cell(1, idx, h)
    ws_c.cell(2, 1, "4Q26E")
    ws_c.cell(2, 2, "Total Revenue")
    ws_c.cell(2, 3, "='Model - PDD'!M10")
    ws_c.cell(2, 4, 120000)
    ws_c.cell(2, 5, '=IFERROR((C2-D2)/D2,"")')
    wb.save(wb_path)
    wb.close()

    # Fake recalc_mod whose recalculate_keep_cache writes computed cache values for vs Consensus!C2 & E2
    recalc_calls: list[dict[str, Any]] = []

    def _fake_recalc_keep_cache(recalc_mod, src, timeout, flags, spec, **_kw):
        recalc_calls.append(dict(spec or {}))
        infos, payload = model_xlsx_hooks._read_package(src)
        parts = model_xlsx_hooks._sheet_parts(payload)
        sh_part = parts["vs Consensus"]
        root = etree.fromstring(payload[sh_part], model_xlsx_hooks._XML)
        sml = model_xlsx_hooks._SML
        for c_el in root.iter(f"{{{sml}}}c"):
            ref = (c_el.get("r") or "").upper()
            if ref == "C2":
                model_xlsx_hooks._apply_cached_value(c_el, None, "116871")
            elif ref == "E2":
                model_xlsx_hooks._apply_cached_value(c_el, None, "-0.037767")
        payload[sh_part] = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
        with zipfile.ZipFile(src, "w") as zout:
            for info in infos:
                zout.writestr(info, payload[info.filename], compress_type=info.compress_type)
        return {"status": "success", "written": True, "engine": "libreoffice"}

    monkeypatch.setattr(model_consensus.model_xlsx_hooks, "recalculate_keep_cache", _fake_recalc_keep_cache)

    res = model_consensus.write_consensus_snapshot(
        model_path=wb_path,
        consensus_data={
            "source_type": "Yahoo",
            "as_of_date": "2026-11-28",
            "basis": {"currency": "RMB", "unit": "RMB MM"},
            "items": [{"period": "4Q26E", "metric": "Total Revenue", "consensus": 121458}],
        },
        recalc_mod_override=SimpleNamespace(),
    )
    assert res["status"] == "ok"
    assert res["recalc_status"] == "success"
    assert len(recalc_calls) == 1
    assert "Model - PDD" in recalc_calls[0]["skip_sheets"]
    assert "E2" in recalc_calls[0]["touched_formula_cells"]["vs Consensus"]

    # Confirm E2 now has a populated cached <v> value in the saved OOXML
    states = model_xlsx_hooks.extract_raw_xml_cell_states(wb_path, {"vs Consensus"})
    assert states["vs Consensus"]["E2"]["has_v"] is True
    assert float(states["vs Consensus"]["E2"]["v"]) == pytest.approx(-0.037767)


# ---------------------------------------------------------------------------
# 5B: Post-delivery cleanup of this round's temp & superseded model files
# ---------------------------------------------------------------------------

def test_cleanup_round_artifacts_removes_only_this_rounds_temp_and_superseded_files(
    tmp_path: Path,
) -> None:
    """After delivery succeeds (verify_done ok=True), cleanup removes this round's
    .<name>-pre-openpyxl-*.xlsx temp files and superseded intermediate versions,
    while NEVER deleting baseline, final delivered model, or unrelated run files."""
    ws = tmp_path
    model_dir = ws / "model"
    model_dir.mkdir(parents=True, exist_ok=True)
    rdir = ws / "research" / "2026-11-28-model-PDD"
    dump_dir = rdir / "model_dump"
    dump_dir.mkdir(parents=True, exist_ok=True)

    baseline = model_dir / "ecom_20261008_v01.xlsx"
    superseded_v02 = model_dir / "ecom_20261008_v02.xlsx"
    final_v03 = model_dir / "ecom_20261008_v03.xlsx"
    other_run_file = model_dir / "OTHER-model-v01.xlsx"
    other_run_temp = model_dir / ".OTHER-pre-openpyxl-OTHER-model-v01.xyz.xlsx"
    for p in (baseline, superseded_v02, final_v03, other_run_file, other_run_temp):
        _make_pdd_regression_workbook(p)

    # Temp pre-openpyxl files from THIS round
    tmp_v02 = model_dir / ".PDD-pre-openpyxl-ecom_20261008_v02.abc123.xlsx"
    tmp_v03 = model_dir / ".PDD-pre-openpyxl-ecom_20261008_v03.def456-inc.xlsx"
    _make_pdd_regression_workbook(tmp_v02)
    _make_pdd_regression_workbook(tmp_v03)

    # Publish receipts for v02 (superseded, same run_id) and v03 (final)
    v02_rcpt = model_edit.publish_receipt_path(superseded_v02)
    v02_rcpt.write_text(
        json.dumps(
            {
                "run_id": "aPpOOQ",
                "candidate_path": "model/ecom_20261008_v02.xlsx",
                "candidate_sha256": model_fingerprint.file_sha256(superseded_v02),
            }
        ),
        encoding="utf-8",
    )
    v03_rcpt = model_edit.publish_receipt_path(final_v03)
    v03_rcpt.write_text(
        json.dumps(
            {
                "run_id": "aPpOOQ",
                "candidate_path": "model/ecom_20261008_v03.xlsx",
                "candidate_sha256": model_fingerprint.file_sha256(final_v03),
            }
        ),
        encoding="utf-8",
    )
    (dump_dir / "coord_map.json").write_text(
        json.dumps(
            {
                "run_id": "aPpOOQ",
                "candidate_sha256": model_fingerprint.file_sha256(final_v03),
                "cache_donor_path": str(tmp_v03),
                "round_temp_files": [
                    "model/.PDD-pre-openpyxl-ecom_20261008_v02.abc123.xlsx",
                    "model/.PDD-pre-openpyxl-ecom_20261008_v03.def456-inc.xlsx",
                ],
            }
        ),
        encoding="utf-8",
    )

    model_check.write_fallback_ledger(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir,
        candidate_path=superseded_v02,
        baseline_path=baseline,
        kind="modeling",
        failed_stages=["check", "consensus"],
        run_id="aPpOOQ",
        workflow="company-model",
    )
    model_check.write_fallback_ledger(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir,
        candidate_path=final_v03,
        baseline_path=baseline,
        kind="modeling",
        failed_stages=["check", "consensus"],
        run_id="aPpOOQ",
        workflow="company-model",
    )

    vd = model_check.verify_done(
        workspace_dir=ws,
        ticker="PDD",
        research_dir=rdir,
        expected_run_id="aPpOOQ",
        expected_workflow="company-model",
    )
    assert vd["ok"] is True, vd["errors"]
    # verify_done is strictly read-only: files are NOT deleted before full delivery check passes
    assert tmp_v02.exists()
    assert superseded_v02.exists()

    # Post-delivery cleanup removes this round's temps and superseded v02 (+ its receipt)
    clean_res = model_edit.cleanup_round_artifacts(
        ws, rdir, expected_run_id="aPpOOQ"
    )
    assert clean_res["status"] == "ok"
    assert not tmp_v02.exists()
    assert not tmp_v03.exists()
    assert not superseded_v02.exists()
    assert not v02_rcpt.exists()

    # Protected & unrelated files remain intact
    assert baseline.exists()
    assert final_v03.exists()
    assert v03_rcpt.exists()
    assert other_run_file.exists()
    assert other_run_temp.exists()


@pytest.mark.asyncio
async def test_task_init_falls_back_on_default_model_cooldown_but_respects_explicit_pin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task tool init falls back when the subagent's default model is in quota cooldown,
    but refuses cleanly when the caller explicitly pinned the cooled-down model."""
    from langchain_core.messages import ToolMessage
    from ptc_agent.agent.middleware.background_subagent import task_actions
    from ptc_agent.agent.middleware.background_subagent.middleware import (
        BackgroundSubagentMiddleware,
    )
    from ptc_agent.config.agent import TaskAsk, TaskModel, TaskModelResolver
    from src.dalton.llm.oauth_refresh import OAuthRebuildSpec, tag_oauth_client
    from src.utils.cache.redis_cache import RedisCacheClient

    def _oauth_client(model_name: str, provider: str, cred_id: str) -> Any:
        c = SimpleNamespace(
            model=model_name,
            metadata={
                "billing_type": "oauth",
                "pricing_provider": provider,
                "manifest_model": model_name,
            },
        )
        tag_oauth_client(
            c,
            OAuthRebuildSpec(
                user_id="u-task",
                model_name=model_name,
                provider=provider,
                account_id=f"acct-{cred_id}",
                credential_id=cred_id,
            ),
        )
        return c

    grok_client = _oauth_client("grok-4.7-oauth", "xai-grok-oauth", "cred-g")
    claude_client = _oauth_client("claude-opus-5-5-oauth", "claude-oauth", "cred-c")

    store = {
        "dalton:quota_exhausted:u-task:xai-grok-oauth:model:grok-4.7-oauth:cred-g": {
            "expires_at": 1_900_000_000.0,
            "model": "grok-4.7-oauth",
            "status_code": 402,
            "refusal": {"reason": "out_of_credit"},
        },
    }
    fake_cache = create_autospec(RedisCacheClient, instance=True)
    fake_cache.get.side_effect = lambda key: store.get(key)
    monkeypatch.setattr("src.utils.cache.redis_cache.get_cache_client", lambda: fake_cache)
    monkeypatch.setattr("ptc_agent.agent.middleware.model_resilience.time.time", lambda: 1_800_000_000.0)
    monkeypatch.setattr("src.dalton.credentials.get_team_credential_holder_id", lambda: None)

    resolver = create_autospec(TaskModelResolver, instance=True)

    async def _resolve(ask: TaskAsk, subagent_type: str):
        _ = subagent_type
        if ask.model == "claude-opus-5-5-oauth":
            return TaskModel(
                name="claude-opus-5-5-oauth",
                display_name="Claude Opus 5.5",
                client=claude_client,
                guidance=None,
                model=None,
            )
        if ask.model == "grok-4.7-oauth":
            return TaskModel(
                name="grok-4.7-oauth",
                display_name="Grok 4.7",
                client=grok_client,
                guidance=None,
                model=None,
            )
        return None

    resolver.resolve.side_effect = _resolve

    mw = BackgroundSubagentMiddleware(
        subagent_types=frozenset({"general-purpose"}),
        default_model_client=grok_client,
        subagent_clients={"general-purpose": grok_client},
        task_models=resolver,
        fallback_models=("claude-opus-5-5-oauth",),
    )

    spawned_tasks: list[Any] = []

    async def _fake_spawn_writer(_mw, task, *_a, **_kw):
        spawned_tasks.append(task)
        return None

    monkeypatch.setattr(task_actions, "_spawn_writer", _fake_spawn_writer)

    async def _dummy_handler(_req):
        return ToolMessage(content="ok", tool_call_id="tc-1", name="Task")

    # 1. Default model (no explicit model arg) -> falls back to claude-opus-5-5-oauth
    req_default = SimpleNamespace(
        tool_call={
            "id": "tc-default",
            "name": "Task",
            "args": {
                "action": "init",
                "subagent_type": "general-purpose",
                "description": "run check",
                "prompt": "check model",
            },
        },
        runtime=SimpleNamespace(config={"configurable": {"thread_id": "t-1", "user_id": "u-task"}}),
    )
    reply_ok = await task_actions.handle_task_action(mw, req_default, _dummy_handler)
    assert isinstance(reply_ok, ToolMessage)
    assert reply_ok.status != "error"
    assert len(spawned_tasks) == 1
    assert spawned_tasks[0].runs_on is not None
    assert spawned_tasks[0].runs_on.name == "claude-opus-5-5-oauth"

    # 2. Explicit model="grok-4.7-oauth" -> refuses cleanly without overriding user's explicit pin
    req_pinned = SimpleNamespace(
        tool_call={
            "id": "tc-pinned",
            "name": "Task",
            "args": {
                "action": "init",
                "subagent_type": "general-purpose",
                "description": "run check",
                "prompt": "check model",
                "model": "grok-4.7-oauth",
            },
        },
        runtime=SimpleNamespace(config={"configurable": {"thread_id": "t-1", "user_id": "u-task"}}),
    )
    reply_refused = await task_actions.handle_task_action(mw, req_pinned, _dummy_handler)
    assert isinstance(reply_refused, ToolMessage)
    assert reply_refused.status == "error"
    assert "grok-4.7-oauth 的账户余额已用完" in str(reply_refused.content)

