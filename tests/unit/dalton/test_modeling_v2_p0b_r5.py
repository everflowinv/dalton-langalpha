"""Round-5 regression tests for Modeling v2 P0-b acceptance fixes (normal run & resume).

Covers all 3 required items from Round 4 Codex review:
1. ``reviseModelForReport`` (``modeling_stages.js``):
   - ``changed=false`` with unchanged hash directly reads the on-disk terminal ledger and
     verifies server ``run_id``, bound path, and pre-linkage verified hash (rejecting any
     mismatch instead of returning ``ok: true``).
   - ``changed=false`` when disk hash differs from pre-linkage verified hash requires fresh
     current-run publish evidence before accepting the new hash (never overwriting the
     pre-linkage verified hash with an unverified live hash).
2. Post-edit probe (``modeling_probe.py``):
   - Only reuses an ancestor receipt when BOTH workbook and ``coord_map.json`` hashes match
     the pre-edit recorded pair; if either file changed (``unchanged_prior_pair=False``),
     even with a replayed journal entry, demands current-run publish evidence and never
     returns ``run_matched=True`` for an ancestor receipt (verified on both local-FS and
     sandbox-script paths).
3. ``earnings-deep-update`` explicit manual continuation (``check_done_tools.py``):
   - Push draft freshness uses the verified workflow run's time window rather than the
     closing conversation turn's start, accepting a push draft written after workflow start
     and before the closing turn started while enforcing both language-review rounds.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec

import openpyxl
import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DIR = REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-model" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import model_check  # noqa: E402
import model_edit  # noqa: E402
import model_fingerprint  # noqa: E402
from tests.unit.dalton.test_modeling_v2_p0b_r4 import (  # noqa: E402
    _ExecBackend,
    _make_workbook_with_chart,
    _write_two_round_language_sidecar,
    _write_valid_audit_sidecar,
    _write_valid_manual_review_json,
)


# ---------------------------------------------------------------------------
# Item 1a: reviseModelForReport changed=false + unchanged hash verifies ledger
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_r5_item1_revise_model_unchanged_verifies_terminal_ledger(
    tmp_path: Path,
) -> None:
    """When report linkage child returns ``changed=false`` and model hash is unchanged,
    ``reviseModelForReport`` directly reads the on-disk terminal ledger and checks server
    ``run_id``, bound path, and pre-linkage verified hash — rejecting any mismatch."""
    from ptc_agent.agent.middleware.background_subagent.workflow.engine import (
        WorkflowLimits,
        run_workflow_script,
    )
    from src.dalton.workflows.modeling_probe import probe_model_candidate

    stages_src = (REPO_ROOT / "workflows" / "_shared" / "modeling_stages.js").read_text(encoding="utf-8")
    rev_harness = f"{stages_src}\nreturn await reviseModelForReport(args)\n"

    async def _run_case(case_name: str, sub_ws: Path) -> dict[str, Any]:
        v01 = sub_ws / "model" / "PDD-model-v01.xlsx"
        _make_workbook_with_chart(v01)
        v01_sha = model_fingerprint.file_sha256(v01)
        r_rel = "research/2026-11-28-fc"
        dump_rel = f"{r_rel}/model_dump"
        dump_p = sub_ws / dump_rel
        dump_p.mkdir(parents=True, exist_ok=True)
        run_id = f"run-r5-reuse-{case_name}"
        backend = SimpleNamespace(workspace_dir=str(sub_ws))

        if case_name == "ledger_overwritten_run_id":
            (dump_p / "model-verification.json").write_text(
                json.dumps({
                    "schema_version": 2,
                    "run_id": "run-foreign-999",
                    "final_status": "pass",
                    "final_model_path": "model/PDD-model-v01.xlsx",
                    "final_model_sha256": v01_sha,
                }),
                encoding="utf-8",
            )
        elif case_name == "ledger_wrong_path":
            (dump_p / "model-verification.json").write_text(
                json.dumps({
                    "schema_version": 2,
                    "run_id": run_id,
                    "final_status": "pass",
                    "final_model_path": "model/PDD-model-other.xlsx",
                    "final_model_sha256": v01_sha,
                }),
                encoding="utf-8",
            )
        elif case_name == "ledger_wrong_hash":
            (dump_p / "model-verification.json").write_text(
                json.dumps({
                    "schema_version": 2,
                    "run_id": run_id,
                    "final_status": "pass",
                    "final_model_path": "model/PDD-model-v01.xlsx",
                    "final_model_sha256": "a" * 64,
                }),
                encoding="utf-8",
            )
        elif case_name == "ledger_missing":
            pass
        elif case_name == "valid_matching_ledger":
            (dump_p / "model-verification.json").write_text(
                json.dumps({
                    "schema_version": 2,
                    "run_id": run_id,
                    "final_status": "pass",
                    "final_model_path": "model/PDD-model-v01.xlsx",
                    "final_model_sha256": v01_sha,
                }),
                encoding="utf-8",
            )

        class _RevHost:
            allow_modeling_host_calls = True

            async def agent(self, prompt: str, opts: dict[str, Any]) -> Any:
                lbl = str(opts.get("label") or "")
                if lbl == "计算联动新路径":
                    return {
                        "files": [f"{dump_rel}/rev-planned.json"],
                        "summary": "next",
                        "next_path": "model/PDD-model-v02.xlsx",
                    }
                if lbl == "模型联动修订":
                    return {
                        "files": [],
                        "summary": "text only",
                        "changed": False,
                        "model_path": "model/PDD-model-v01.xlsx",
                        "model_sha256": v01_sha,
                        "recalc_status": "ok",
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
            "currentStatus": "pass",
            "reportPath": "drafts/2026-11-28-memo.md",
            "reviewFeedback": "wording polish only",
            "__run_id": run_id,
            "__workspace_root": str(sub_ws),
        }
        outcome = await run_workflow_script(
            rev_harness, params, _RevHost(), WorkflowLimits(memory_limit_mb=64, cpu_budget_s=10.0)
        )
        assert outcome.status == "completed", outcome.error
        return outcome.result

    for bad_case in (
        "ledger_overwritten_run_id",
        "ledger_wrong_path",
        "ledger_wrong_hash",
        "ledger_missing",
    ):
        res_bad = await _run_case(bad_case, tmp_path / bad_case)
        assert res_bad["ok"] is False, (bad_case, res_bad)
        assert res_bad["status"] == "failed_unusable", (bad_case, res_bad)

    res_ok = await _run_case("valid_matching_ledger", tmp_path / "valid_matching_ledger")
    assert res_ok["ok"] is True, res_ok
    assert res_ok["changed"] is False
    assert res_ok["status"] == "pass"
    assert res_ok["runId"] == "run-r5-reuse-valid_matching_ledger"


# ---------------------------------------------------------------------------
# Item 1b: reviseModelForReport changed=false + hash changed requires fresh evidence
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_r5_item1_revise_model_hash_drift_requires_fresh_publish_evidence(
    tmp_path: Path,
) -> None:
    """When report linkage child reports ``changed=false`` but disk hash at
    ``currentModelPath`` changed vs pre-linkage verified hash:
    - Without valid current-run publish evidence -> rejected (``ok=False``) without
      overwriting the prior verified hash or writing a fallback ledger.
    - With valid current-run publish evidence (fresh receipt + ``coord_map``) -> adopts
      the verified new hash and succeeds after writing the fallback ledger."""
    from ptc_agent.agent.middleware.background_subagent.workflow.engine import (
        WorkflowLimits,
        run_workflow_script,
    )
    from src.dalton.workflows.modeling_probe import probe_model_candidate

    stages_src = (REPO_ROOT / "workflows" / "_shared" / "modeling_stages.js").read_text(encoding="utf-8")
    rev_harness = f"{stages_src}\nreturn await reviseModelForReport(args)\n"

    async def _run_case(case_name: str, sub_ws: Path) -> dict[str, Any]:
        v01 = sub_ws / "model" / "PDD-model-v01.xlsx"
        _make_workbook_with_chart(v01)
        orig_sha = model_fingerprint.file_sha256(v01)
        r_rel = "research/2026-11-28-fc"
        dump_rel = f"{r_rel}/model_dump"
        cm_rel = f"{dump_rel}/coord_map.json"
        dump_p = sub_ws / dump_rel
        dump_p.mkdir(parents=True, exist_ok=True)
        run_id = f"run-r5-drift-{case_name}"
        backend = SimpleNamespace(workspace_dir=str(sub_ws))
        fallback_called = False

        # Mutate v01 on disk (different hash than orig_sha)
        if case_name == "unverified_swap":
            wb = openpyxl.load_workbook(v01)
            wb["Model - PDD"]["M5"] = 188000
            wb.save(v01)
            wb.close()
            new_sha = model_fingerprint.file_sha256(v01)
        elif case_name == "stale_run_receipt_swap":
            ed = model_edit.apply_edit_plan(
                baseline_path=v01,
                ticker="PDD",
                plan={"cell_edits": [{"sheet": "Model - PDD", "cell": "M5", "value": 188000}]},
                output_path=v01,
                workspace_dir=sub_ws,
                coord_map_out=sub_ws / cm_rel,
                expected_baseline_sha256=orig_sha,
                skip_recalc=True,
                mode="update",
                run_id="run-old-other",
                in_place=True,
            )
            new_sha = ed["candidate_sha256"]
        else:
            assert case_name == "fresh_current_run_evidence"
            ed = model_edit.apply_edit_plan(
                baseline_path=v01,
                ticker="PDD",
                plan={"cell_edits": [{"sheet": "Model - PDD", "cell": "M5", "value": 188000}]},
                output_path=v01,
                workspace_dir=sub_ws,
                coord_map_out=sub_ws / cm_rel,
                expected_baseline_sha256=orig_sha,
                skip_recalc=True,
                mode="update",
                run_id=run_id,
                in_place=True,
            )
            new_sha = ed["candidate_sha256"]

        assert new_sha != orig_sha

        class _RevHost:
            allow_modeling_host_calls = True

            async def agent(self, prompt: str, opts: dict[str, Any]) -> Any:
                nonlocal fallback_called
                lbl = str(opts.get("label") or "")
                if lbl == "计算联动新路径":
                    return {
                        "files": [f"{dump_rel}/rev-planned.json"],
                        "summary": "next",
                        "next_path": "model/PDD-model-v02.xlsx",
                    }
                if lbl == "模型联动修订":
                    return {
                        "files": [],
                        "summary": "claimed unchanged",
                        "changed": False,
                        "model_path": "model/PDD-model-v01.xlsx",
                        "model_sha256": orig_sha,
                        "recalc_status": "ok",
                    }
                if lbl == "写入降级账本":
                    fallback_called = True
                    (dump_p / "remaining-issues.md").write_text("- verified hash drift fallback\n", encoding="utf-8")
                    (dump_p / "model-verification.json").write_text(
                        json.dumps({
                            "schema_version": 2,
                            "run_id": run_id,
                            "final_status": "delivered_with_open_issues",
                            "final_model_path": "model/PDD-model-v01.xlsx",
                            "final_model_sha256": new_sha,
                            "remaining_issues_path": f"{dump_rel}/remaining-issues.md",
                        }),
                        encoding="utf-8",
                    )
                    return {
                        "files": [f"{dump_rel}/model-verification.json", f"{dump_rel}/remaining-issues.md"],
                        "summary": "fallback written",
                        "final_status": "delivered_with_open_issues",
                        "model_sha256": new_sha,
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
            "researchDir": r_rel,
            "progressPath": f"{r_rel}/.progress.json",
            "workflow": "full-coverage",
            "mode": "update",
            "currentModelPath": "model/PDD-model-v01.xlsx",
            "currentModelSha256": orig_sha,
            "currentStatus": "pass",
            "reportPath": "drafts/2026-11-28-memo.md",
            "reviewFeedback": "wording polish only",
            "__run_id": run_id,
            "__workspace_root": str(sub_ws),
        }
        outcome = await run_workflow_script(
            rev_harness, params, _RevHost(), WorkflowLimits(memory_limit_mb=64, cpu_budget_s=10.0)
        )
        assert outcome.status == "completed", outcome.error
        return {"res": outcome.result, "fallback_called": fallback_called, "new_sha": new_sha}

    r_unverified = await _run_case("unverified_swap", tmp_path / "unverified")
    assert r_unverified["res"]["ok"] is False
    assert r_unverified["res"]["status"] == "failed_unusable"
    assert r_unverified["fallback_called"] is False

    r_stale = await _run_case("stale_run_receipt_swap", tmp_path / "stale_receipt")
    assert r_stale["res"]["ok"] is False
    assert r_stale["res"]["status"] == "failed_unusable"
    assert r_stale["fallback_called"] is False

    r_fresh = await _run_case("fresh_current_run_evidence", tmp_path / "fresh_evidence")
    assert r_fresh["res"]["ok"] is True, r_fresh["res"]
    assert r_fresh["res"]["status"] == "delivered_with_open_issues"
    assert r_fresh["res"]["modelSha256"] == r_fresh["new_sha"]
    assert r_fresh["fallback_called"] is True


# ---------------------------------------------------------------------------
# Item 2: Post-edit probe rejects ancestor receipt when pair changed
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("backend_kind", ["local_fs", "sandbox_exec"])
async def test_r5_item2_post_edit_probe_rejects_ancestor_receipt_when_pair_changed(
    tmp_path: Path,
    backend_kind: str,
) -> None:
    """In post-edit probing (when prior hashes are supplied), ancestor receipts are ONLY
    allowed when BOTH workbook and ``coord_map.json`` hashes remain identical to the
    pre-edit pair. If either file changed (``unchanged_prior_pair=False``), even with a
    replayed journal entry, ``run_matched`` MUST NOT be ``True`` unless current-run
    publish evidence exists."""
    from src.dalton.workflows.modeling_probe import probe_model_candidate

    ws = tmp_path / backend_kind
    base = ws / "model" / "PDD-model-v01.xlsx"
    _make_workbook_with_chart(base)
    r_rel = "research/2026-11-28-model-PDD"
    dump_rel = f"{r_rel}/model_dump"
    cm_rel = f"{dump_rel}/coord_map.json"
    v02_rel = "model/PDD-model-v02.xlsx"
    v02 = ws / v02_rel
    cm_p = ws / cm_rel

    dm_link = ws / ".agents" / "skills" / "dalton-model"
    dm_link.mkdir(parents=True, exist_ok=True)
    (dm_link / "scripts").symlink_to(SCRIPTS_DIR)

    run1 = "run-r5-anc-1"
    run2 = "run-r5-res-2"
    run1_rel = f".agents/threads/t2222222/workflows/{run1}"
    run2_rel = f".agents/threads/t2222222/workflows/{run2}"
    (ws / run1_rel).mkdir(parents=True, exist_ok=True)
    (ws / run2_rel / "journal").mkdir(parents=True, exist_ok=True)
    (ws / run1_rel / "status.json").write_text(
        json.dumps({"run_id": run1, "name": "company-model", "status": "failed"}),
        encoding="utf-8",
    )
    # Replayed journal entry for 模型修改 1 from ancestor run1
    (ws / run2_rel / "journal" / "模型修改_1.json").write_text(
        json.dumps({"dispatches": [{"status": "ok", "resumed_from": run1_rel}]}),
        encoding="utf-8",
    )

    # Disk currently holds a valid pair published by ancestor run1
    ed1 = model_edit.apply_edit_plan(
        baseline_path=base,
        ticker="PDD",
        plan={"cell_edits": [{"sheet": "Model - PDD", "cell": "M5", "value": 125000}]},
        output_path=v02,
        workspace_dir=ws,
        coord_map_out=cm_p,
        skip_recalc=True,
        mode="update",
        run_id=run1,
    )
    h1_m = ed1["candidate_sha256"]
    h1_cm = hashlib.sha256(cm_p.read_bytes()).hexdigest().lower()

    backend: Any = SimpleNamespace(workspace_dir=str(ws)) if backend_kind == "local_fs" else _ExecBackend(ws)
    common_spec = {
        "workspace_dir": ".",
        "candidate_path": v02_rel,
        "expected_run_id": run2,
        "require_receipt": True,
        "dispatch_label": "模型修改 1",
        "bound_run_dir": run2_rel,
        "bound_resumed_from": run1_rel,
        "coord_map_path": cm_rel,
        "prior_receipt_run_id": run1,
    }

    # 1) Workbook hash changed vs pre-edit record (even though disk matches ancestor run1 receipt + replayed journal)
    res_m_changed = await probe_model_candidate(
        backend,
        {
            **common_spec,
            "prior_model_sha256": "1" * 64,
            "prior_coord_map_sha256": h1_cm,
        },
    )
    assert res_m_changed["verified"] is True
    assert res_m_changed["unchanged_prior_pair"] is False
    assert res_m_changed["run_matched"] is False

    # 2) coord_map hash changed vs pre-edit record (workbook hash matches, coord_map differs)
    res_cm_changed = await probe_model_candidate(
        backend,
        {
            **common_spec,
            "prior_model_sha256": h1_m,
            "prior_coord_map_sha256": "2" * 64,
        },
    )
    assert res_cm_changed["verified"] is True
    assert res_cm_changed["unchanged_prior_pair"] is False
    assert res_cm_changed["run_matched"] is False

    # 3) BOTH workbook and coord_map hashes match pre-edit record -> ancestor receipt allowed
    res_unchanged = await probe_model_candidate(
        backend,
        {
            **common_spec,
            "prior_model_sha256": h1_m,
            "prior_coord_map_sha256": h1_cm,
        },
    )
    assert res_unchanged["verified"] is True
    assert res_unchanged["unchanged_prior_pair"] is True
    assert res_unchanged["run_matched"] is True

    # 4) Pair changed AND current run (run2) wrote fresh publish evidence -> accepted!
    ed2 = model_edit.apply_edit_plan(
        baseline_path=v02,
        ticker="PDD",
        plan={"cell_edits": [{"sheet": "Model - PDD", "cell": "M5", "value": 126000}]},
        output_path=v02,
        workspace_dir=ws,
        coord_map_out=cm_p,
        expected_baseline_sha256=h1_m,
        skip_recalc=True,
        mode="update",
        run_id=run2,
        in_place=True,
    )
    assert ed2["candidate_sha256"] != h1_m
    res_fresh_run2 = await probe_model_candidate(
        backend,
        {
            **common_spec,
            "prior_model_sha256": h1_m,
            "prior_coord_map_sha256": h1_cm,
        },
    )
    assert res_fresh_run2["verified"] is True
    assert res_fresh_run2["unchanged_prior_pair"] is False
    assert res_fresh_run2["run_matched"] is True
    assert res_fresh_run2["receipt_run_id"] == run2


# ---------------------------------------------------------------------------
# Item 3: earnings-deep-update manual continuation push_draft window + 2-round language review
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_r5_item3_earnings_deep_update_manual_continuation_push_draft_uses_run_window(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """For ``earnings-deep-update`` explicit manual continuation (``run_id`` + ``manual=True``),
    push draft freshness is checked against the verified run's start window rather than the
    closing conversation turn's start:
    - Push draft written AFTER workflow start and BEFORE closing turn start passes freshness
      and requires BOTH language-review rounds (round 1 & round 2) to pass.
    - Missing either round 1 or round 2 language review fails the gate.
    - Push draft written BEFORE workflow start is still rejected as stale."""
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

    now = int(time.time())
    workflow_start = now - 3600       # 1 hour ago: workflow started
    push_written_at = now - 1800      # 30 min ago: push draft written in earlier turn
    closing_turn_start = now - 60     # 1 min ago: closing conversation turn started

    run_id = "deep-failed-r5"
    thread_id = "t9999999"
    failed_dir = ws / ".agents" / "threads" / thread_id / "workflows" / run_id
    (failed_dir / "journal").mkdir(parents=True, exist_ok=True)
    (failed_dir / "status.json").write_text(
        json.dumps({"run_id": run_id, "name": "earnings-deep-update", "status": "failed", "updated_at": now - 1200}),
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

    (rdir / "reconcile.json").write_text(json.dumps({"right": 5, "wrong": 0, "partial": 0}), encoding="utf-8")
    (rdir / "knowledge-revision.json").write_text(
        json.dumps({"version": 1, "updates": ["thesis", "models"], "note": "manual continuation" * 3}),
        encoding="utf-8",
    )

    push_p = push_dir / "2026-11-28-earnings-deep-2026Q3.md"
    push_p.write_text("## 结论\nPDD 2026Q3 earnings push summary.\n" * 5, encoding="utf-8")
    os.utime(push_p, (push_written_at, push_written_at))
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
    # Closing conversation turn started AFTER push_p was written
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

    # 1) Push draft written after workflow_start and before closing_turn_start, with BOTH language rounds -> PASSES!
    res_ok = await check_done_tools.run_check_done(
        workflow="earnings-deep-update",
        params={**base_params, "manual": True},
        backend=backend,
        workspace_id="ws-deep-r5",
        run_id=run_id,
        thread_id=thread_id,
        conversation_run_id="conv-turn-closing-r5",
    )
    assert res_ok["done"] is True, res_ok["missing"]

    # 2) Missing round 2 language review on push draft -> REJECTED!
    push_sha = hashlib.sha256(push_p.read_text(encoding="utf-8").encode("utf-8")).hexdigest()
    Path(f"{push_p}.language.json").write_text(
        json.dumps({"rounds": [{"round": 1, "draft_sha256": push_sha, "checked_at": "2026-11-28T10:00:00Z"}]}),
        encoding="utf-8",
    )
    res_no_r2 = await check_done_tools.run_check_done(
        workflow="earnings-deep-update",
        params={**base_params, "manual": True},
        backend=backend,
        workspace_id="ws-deep-r5",
        run_id=run_id,
        thread_id=thread_id,
        conversation_run_id="conv-turn-closing-r5",
    )
    assert res_no_r2["done"] is False
    assert any("缺少第 2 轮" in m for m in res_no_r2["missing"]), res_no_r2["missing"]

    # 3) Missing round 1 language review on push draft -> REJECTED!
    Path(f"{push_p}.language.json").write_text(
        json.dumps({"rounds": [{"round": 2, "draft_sha256": push_sha, "checked_at": "2026-11-28T10:05:00Z"}]}),
        encoding="utf-8",
    )
    res_no_r1 = await check_done_tools.run_check_done(
        workflow="earnings-deep-update",
        params={**base_params, "manual": True},
        backend=backend,
        workspace_id="ws-deep-r5",
        run_id=run_id,
        thread_id=thread_id,
        conversation_run_id="conv-turn-closing-r5",
    )
    assert res_no_r1["done"] is False
    assert any("缺少第 1 轮" in m for m in res_no_r1["missing"]), res_no_r1["missing"]

    # 4) Restore both language rounds, but set push draft mtime BEFORE workflow_start -> REJECTED as stale!
    _write_two_round_language_sidecar(push_p)
    stale_mtime = workflow_start - 600
    os.utime(push_p, (stale_mtime, stale_mtime))
    res_stale = await check_done_tools.run_check_done(
        workflow="earnings-deep-update",
        params={**base_params, "manual": True},
        backend=backend,
        workspace_id="ws-deep-r5",
        run_id=run_id,
        thread_id=thread_id,
        conversation_run_id="conv-turn-closing-r5",
    )
    assert res_stale["done"] is False
    assert any("早于本轮运行开始时间" in m for m in res_stale["missing"]), res_stale["missing"]
