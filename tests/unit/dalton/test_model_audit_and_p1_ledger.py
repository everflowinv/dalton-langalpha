"""Unit tests for Modeling v2 Step 2:
- update-p1 ENAMETOOLONG-safe JSON arg/file loading & compact CLI stdout;
- modeling_probe.run_update_p1_ledger temp-file argument passing & trailing JSON extraction;
- modeling_stages.js data/filings/6-K prep hint, data/sec/** auto-discovery,
  p1_ledger failure attribution (never forging audit/review) & non-blocking rework loop;
- model_audit_tools.py zero-edit sheet skip, section-block header & coord_map.source_notes
  backtracking, form+date workspace filing matching, 160k char limit, recursive data/filings
  & data/sec discovery, single-ended period date parsing;
- model_edit.py source_notes collection into coord-map.json and preservation across merges.
"""

from __future__ import annotations

import errno
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any
from unittest.mock import create_autospec

import openpyxl
import pytest

_SCRIPTS_DIR = (
    Path(__file__).resolve().parents[3]
    / "plugins"
    / "dalton"
    / "skills"
    / "dalton-model"
    / "scripts"
)
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import model_check  # type: ignore[import-not-found]  # noqa: E402
import model_edit  # type: ignore[import-not-found]  # noqa: E402
import model_fingerprint  # type: ignore[import-not-found]  # noqa: E402


def _make_backend_autospec(
    root: Path,
    *,
    aexecute_fn: Any = None,
) -> Any:
    """Build a create_autospec double of the real SandboxBackend interface."""
    from deepagents.backends.protocol import FileDownloadResponse, FileUploadResponse
    from ptc_agent.agent.backends.sandbox import SandboxBackend

    spec = create_autospec(SandboxBackend, instance=True)
    spec.workspace_dir = str(root)
    spec.root_dir = str(root)
    if aexecute_fn is None:
        spec.aexecute = None
    else:
        spec.aexecute.side_effect = aexecute_fn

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
            out.append(FileUploadResponse(path=p))
        return out

    async def _aread_text(path: str) -> str | None:
        fp = root / path.lstrip("/")
        return fp.read_text(encoding="utf-8") if fp.is_file() else None

    async def _awrite_text(path: str, content: str) -> bool:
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
    spec.awrite_text.side_effect = _awrite_text
    spec.aglob_paths.side_effect = _aglob_paths
    return spec


def _make_long_chinese_review_result() -> dict[str, Any]:
    """Build a >1,000-byte UTF-8 Chinese review_result matching the 6 BABA must_fix items."""
    must_fix = [
        "Model - BABA!S22 与 S31：2027E 电商新旧分部重叠对账行勾稽异常，旧分部在 2Q27E 后留空导致对账行直接等于新分部全额，请修正对账行公式并在停更季度留空。",
        "Model - BABA!R187 与 R226：2026E 集团调整后 EBITA 仍沿用旧分部年度公式（134,030 百万元），与 1Q26-4Q26E 四季合并合计（103,277 百万元）不一致，需改为四季合计公式并联动现金流起点 R226。",
        "vs Consensus 工作表：集团总收入映射误指向第 58 行旧中国电商收入而非第 182 行集团总收入，请修正行号映射并重跑一致预期对照。",
        "README & Changelog：变更记录称未写入一致预期快照，与实际已生成 vs Consensus 工作表状态不一致，请同步更正变更说明。",
        "Model - BABA!BV7/BW7/BV16/BW16/BV19/BW19：在 YoY Change 同比行直接填入 4Q26E 与 1Q27E 环比（QoQ）增速常数导致同比与环比口径混写，请将缺去年同期基数的 YoY 行留空并拆分环比辅助驱动行。",
        "Model - BABA!T229/U229：外推预测期 Change in NWC 填写裸 0 且同行备注列缺失假设说明，请补充中性营运资本假设依据或留空。",
    ]
    res = {
        "verdict": "revise",
        "summary": "本轮审阅发现 6 项必须修复的模型结构、年度勾稽与一致预期映射问题，请按清单逐项修订后复查。",
        "must_fix": must_fix,
        "notes": [
            "3Q26 资产负债表细分项与部分旧分部历史披露缺证据，待后续补充核验。",
            "一致预期为 3 月财年而模型为 12 月自然年，已标记口径未对齐。",
        ],
    }
    assert len(json.dumps(res, ensure_ascii=False).encode("utf-8")) > 1000
    return res


def _create_baba_like_workbook(
    path: Path,
    *,
    include_subs_sheet: bool = True,
    with_ca3_note: bool = True,
    cloud_note: str | None = None,
    with_forecast_formulas: bool = True,
) -> str:
    """Create a multi-sheet BABA-like workbook with Model - BABA and untouched Subs - BABA."""
    path.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Model - BABA"

    ws["A1"] = "(RMB mm)"
    ws["B1"] = "3Q25"
    ws["C1"] = "2Q26"
    ws["D1"] = "3Q26"
    ws["E1"] = "4Q26E"
    ws["F1"] = "Notes"

    # Section block 1: Alibaba E-commerce Group (header row 2, first data row 3 with CA3-like note)
    ws["A2"] = "Alibaba E-commerce Group"
    ws["A3"] = "Revenue"
    ws["B3"] = 193429.0
    ws["C3"] = 205862.0
    ws["D3"] = 197237.0
    ws["E3"] = "=D3*1.05" if with_forecast_formulas else 207098.85
    if with_ca3_note:
        ws["F3"] = (
            "<New segment actuals: 6-K EX-99.1 filed 2026-11-19 "
            "(quarter ended 2026-09-30) and the recast quarter ended 2025-09-30. "
            "Dec-2025 and Mar-2026 were not recast."
        )

    ws["A4"] = "Customer management"
    ws["B4"] = 78855.0
    ws["C4"] = 82547.0
    ws["D4"] = 75033.0
    ws["E4"] = "=D4*1.02" if with_forecast_formulas else 76533.66

    ws["A5"] = "China quick commerce (闪购，盒马，部分天猫超市)"
    ws["B5"] = 48126.0
    ws["C5"] = 53295.0
    ws["D5"] = 58757.0
    ws["E5"] = "=D5*1.05" if with_forecast_formulas else 61694.85

    ws["A6"] = "Global wholesale"
    ws["B6"] = 13450.0
    ws["C6"] = 13906.0
    ws["D6"] = 14260.0
    ws["E6"] = "=D6*1.03" if with_forecast_formulas else 14687.8

    # Section block 2: AI Cloud and Compute Services (no row-level note unless provided)
    ws["A8"] = "AI Cloud and Compute Services"
    ws["A9"] = "Cloud Intelligence Revenue"
    ws["B9"] = 39824.0
    ws["C9"] = 48437.0
    ws["D9"] = 60973.0
    ws["E9"] = "=D9*1.1" if with_forecast_formulas else 67070.3
    if cloud_note:
        ws["F9"] = cloud_note

    if include_subs_sheet:
        ws_sub = wb.create_sheet("Subs - BABA")
        ws_sub["A1"] = "(RMB mm)"
        ws_sub["B1"] = "FY2022"
        ws_sub["C1"] = "FY2023"
        ws_sub["D1"] = "Notes"
        ws_sub["A2"] = "Total Revenue"
        ws_sub["B2"] = 853062.0
        ws_sub["C2"] = 868687.0
        ws_sub["D2"] = "<< Company disclosed"
        ws_sub["A3"] = "Operating Income"
        ws_sub["B3"] = 69638.0
        ws_sub["C3"] = 100351.0
        ws_sub["D3"] = "<< GSe"

    wb.save(path)
    return model_fingerprint.file_sha256(path)


def _seed_ledger_and_audit(
    ws: Path,
    rdir: Path,
    cand: Path,
    sha: str,
    *,
    missing_items_count: int = 364,
    run_id: str = "run-step2",
) -> None:
    """Create a valid P0 check ledger + matching consensus + disk audit report."""
    dump = rdir / "model_dump"
    dump.mkdir(parents=True, exist_ok=True)

    (dump / "consensus-diff.json").write_text(
        json.dumps({"model_sha256": sha, "diffs": []}),
        encoding="utf-8",
    )
    (dump / "consensus-diff.md").write_text(
        f"# Consensus Diff\n- **model_sha256**：`{sha}`\n",
        encoding="utf-8",
    )
    cm = dump / "coord_map.json"
    cm.write_text(
        json.dumps({"output_sha256": sha, "touched_cells": {"Model - BABA": ["D3"]}}),
        encoding="utf-8",
    )
    model_check.write_check_and_ledger(
        workspace_dir=ws,
        ticker="BABA",
        research_dir=rdir,
        candidate_path=cand,
        coord_map_path=cm,
        run_id=run_id,
        workflow="company-model",
        mode="update",
        enabled_stages=["check", "consensus", "audit", "review"],
    )

    items = [
        {
            "sheet": "Model - BABA",
            "cell": f"D{10 + i}",
            "period": "3Q26",
            "label": f"Metric {i}",
            "verdict": "MISSING_EVIDENCE",
            "reason": "未披露",
        }
        for i in range(missing_items_count)
    ]
    (dump / "model-audit.json").write_text(
        json.dumps(
            {
                "schema_version": 3,
                "ticker": "BABA",
                "model_path": str(cand.relative_to(ws)),
                "model_sha256": sha,
                "checked_count": len(items),
                "counts": {"MATCH": 0, "POSSIBLE_MISMATCH": 0, "MISSING_EVIDENCE": len(items)},
                "items": items,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (dump / "model-audit.md").write_text(
        f"# Audit\n- **model_sha256**：`{sha}`\n"
        f"- **核验汇总**：MATCH = `0` | POSSIBLE_MISMATCH = `0` | MISSING_EVIDENCE = `{len(items)}`\n",
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# 1. model_check.py update-p1: ENAMETOOLONG immunity & compact CLI stdout
# ---------------------------------------------------------------------------


def test_update_p1_cli_handles_long_chinese_json_under_enametoolong_and_omits_huge_missing_list(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ws = tmp_path / "ws_p1_cli"
    rdir = ws / "research" / "2026-12-02-baba"
    cand = ws / "model" / "BABA-model-v02.xlsx"
    sha = _create_baba_like_workbook(cand)
    _seed_ledger_and_audit(ws, rdir, cand, sha, missing_items_count=364, run_id="run-enametoolong")

    review_res = _make_long_chinese_review_result()
    raw_review_json = json.dumps(review_res, ensure_ascii=False)
    attached = [
        {"path": "research/2026-12-02-baba/model_dump/model-review-pack.md", "sha256": "a" * 64},
        {"path": "research/2026-12-02-baba/model_dump/model-audit.md", "sha256": "b" * 64},
    ]

    # Simulate Python <= 3.12 Linux behavior where Path.is_file() raises ENAMETOOLONG for >255-byte args.
    orig_is_file = Path.is_file

    def _py312_is_file(self: Path) -> bool:
        if len(str(self).encode("utf-8")) > 255:
            raise OSError(errno.ENAMETOOLONG, "File name too long", str(self))
        return orig_is_file(self)

    is_file_mock = create_autospec(Path.is_file, side_effect=_py312_is_file)
    monkeypatch.setattr(Path, "is_file", is_file_mock)

    rc = model_check.main(
        [
            "update-p1",
            "--workspace",
            str(ws),
            "--ticker",
            "BABA",
            "--research-dir",
            str(rdir),
            "--candidate",
            str(cand),
            "--enabled-stages",
            "check,consensus,audit,review",
            "--review-json",
            raw_review_json,
            "--review-attached-files-json",
            json.dumps(attached, ensure_ascii=False),
            "--run-id",
            "run-enametoolong",
        ]
    )
    assert rc == 0
    out_text = capsys.readouterr().out
    payload = json.loads(out_text)
    assert payload["status"] == "ok"
    assert payload["failed_stages"] == []
    assert payload["p1_actionable_count"] >= 6
    assert "audit_missing_evidence_items" not in payload
    assert len(out_text) < 8000

    # Also verify _load_json_arg_or_file catches ENAMETOOLONG even for non-brace long bogus paths
    with pytest.raises((ValueError, OSError)):
        model_check._load_json_arg_or_file("nonexistent_" + ("x" * 300) + ".json")


# ---------------------------------------------------------------------------
# 2. modeling_probe.run_update_p1_ledger: temp JSON files + trailing JSON parse
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_update_p1_ledger_writes_temp_files_and_parses_trailing_json_with_warnings(
    tmp_path: Path,
) -> None:
    from src.dalton.workflows.modeling_probe import run_update_p1_ledger

    ws = tmp_path / "ws_probe"
    rdir_rel = "research/2026-12-02-baba"
    rdir = ws / rdir_rel
    cand = ws / "model" / "BABA-model-v02.xlsx"
    sha = _create_baba_like_workbook(cand)
    _seed_ledger_and_audit(ws, rdir, cand, sha, missing_items_count=40, run_id="run-probe-p1")

    review_res = _make_long_chinese_review_result()
    attached = [
        {"path": f"{rdir_rel}/model_dump/model-review-pack.md", "sha256": "c" * 64},
    ]

    captured_cmds: list[str] = []

    class _ExecResult:
        def __init__(self, exit_code: int, output: str) -> None:
            self.exit_code = exit_code
            self.output = output

    async def _fake_execute(cmd: str) -> _ExecResult:
        captured_cmds.append(cmd)
        # Verify CLI received short temp file paths rather than inline >1000-byte JSON
        assert ".tmp_review_result.json" in cmd
        assert ".tmp_review_attached.json" in cmd
        assert "2027E 电商新旧分部重叠对账行" not in cmd

        rev_file = rdir / "model_dump" / ".tmp_review_result.json"
        att_file = rdir / "model_dump" / ".tmp_review_attached.json"
        assert rev_file.is_file()
        assert att_file.is_file()
        loaded_rev = json.loads(rev_file.read_text(encoding="utf-8"))
        loaded_att = json.loads(att_file.read_text(encoding="utf-8"))

        res = model_check.update_p1_ledger(
            workspace_dir=ws,
            ticker="BABA",
            research_dir=rdir,
            candidate_path=cand,
            enabled_stages=["check", "consensus", "audit", "review"],
            review_result=loaded_rev,
            review_attached_files=loaded_att,
            run_id="run-probe-p1",
        )
        cli_out = {k: v for k, v in res.items() if k not in ("ledger", "audit_missing_evidence_items")}
        noisy_output = (
            "/usr/local/lib/python3.12/site-packages/openpyxl/reader/drawings.py:67: UserWarning: "
            "wmf image format is not supported so the image is being dropped\n"
            "  warn(msg)\n"
            "/usr/local/lib/python3.12/site-packages/openpyxl/worksheet/_reader.py:329: UserWarning: "
            "Conditional Formatting extension is not supported {ignored}\n"
            + json.dumps(cli_out, indent=2, ensure_ascii=False)
            + "\n"
        )
        return _ExecResult(0, noisy_output)

    backend = _make_backend_autospec(ws, aexecute_fn=_fake_execute)
    out = await run_update_p1_ledger(
        backend,
        {
            "action": "update_p1",
            "workspace_dir": ".",
            "ticker": "BABA",
            "research_dir": rdir_rel,
            "candidate_path": "model/BABA-model-v02.xlsx",
            "enabled_stages": ["check", "consensus", "audit", "review"],
            "review_result": review_res,
            "review_attached_files": attached,
            "expected_run_id": "run-probe-p1",
        },
    )

    assert len(captured_cmds) == 1
    assert out["ok"] is True
    assert out["status"] == "ok"
    assert out["failed_stages"] == []
    assert out["p1_actionable_count"] >= 6
    assert "audit_missing_evidence_items" not in out


# ---------------------------------------------------------------------------
# 3. modeling_stages.js: data/filings hint, data/sec/** discovery,
#    p1_ledger attribution (not forging audit/review) & rework loop continuation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_modeling_stages_p1_ledger_failure_records_p1_ledger_and_continues_rework(
    tmp_path: Path,
) -> None:
    from ptc_agent.agent.middleware.background_subagent.workflow.engine import (
        WorkflowHost,
        WorkflowLimits,
        run_workflow_script,
    )
    from ptc_agent.agent.middleware.background_subagent.workflow.prebuilt import (
        read_assembled_workflow_file,
    )
    from src.dalton.workflows.modeling_probe import probe_model_candidate

    repo_root = Path(__file__).resolve().parents[3]
    script = read_assembled_workflow_file(repo_root / "workflows" / "company-model" / "workflow.js")

    ws = tmp_path / "ws_wf_p1_ledger"
    r_rel = "research/2026-12-02-model-BABA"
    rdir = ws / r_rel
    dump = rdir / "model_dump"
    dump.mkdir(parents=True, exist_ok=True)
    cand = ws / "model" / "BABA-model-v02.xlsx"
    cm = dump / "coord_map.json"
    sha_v1 = _create_baba_like_workbook(cand)
    state = {"sha": sha_v1, "update_p1_calls": 0}

    def _write_matching_consensus(sha: str) -> None:
        (dump / "consensus-diff.json").write_text(json.dumps({"model_sha256": sha, "diffs": []}), encoding="utf-8")
        (dump / "consensus-diff.md").write_text(f"# Consensus\n- **model_sha256**：`{sha}`\n", encoding="utf-8")

    def _write_audit_pair(sha: str) -> None:
        (dump / "model-audit.json").write_text(
            json.dumps(
                {
                    "schema_version": 3,
                    "ticker": "BABA",
                    "model_path": "model/BABA-model-v02.xlsx",
                    "model_sha256": sha,
                    "checked_count": 1,
                    "counts": {"MATCH": 1, "POSSIBLE_MISMATCH": 0, "MISSING_EVIDENCE": 0},
                    "items": [
                        {
                            "sheet": "Model - BABA",
                            "cell": "D3",
                            "period": "3Q26",
                            "label": "Revenue",
                            "verdict": "MATCH",
                            "reason": "ok",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        (dump / "model-audit.md").write_text(
            f"# Audit\n- **model_sha256**：`{sha}`\n- **核验汇总**：MATCH = `1` | POSSIBLE_MISMATCH = `0` | MISSING_EVIDENCE = `0`\n",
            encoding="utf-8",
        )

    def _write_clean_pass_ledger(sha: str, fix_r: int, failed_stages_arg: list[str] | None = None) -> tuple[str, list[str]]:
        f_list = [s for s in (failed_stages_arg or []) if s]
        status_out = "delivered_with_open_issues" if f_list else "pass"
        rem_rel = f"{r_rel}/model_dump/remaining-issues.md" if f_list else None
        check_meta = json.dumps(
            {
                "candidate_sha256": sha,
                "baseline_sha256": None,
                "run_id": "run-p1l",
                "counts": {"actionable": 0, "baseline_legacy": 0, "missing_evidence": 0, "not_applicable": 0},
                "failed_stages": f_list,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        (dump / "model-check.md").write_text(
            f"<!-- model-check-meta: {check_meta} -->\n"
            f"# Model Check\n- **candidate_sha256**：`{sha}`\n- **run_id**：`run-p1l`\n"
            f"- **counts**：actionable=`0`, baseline_legacy=`0`, missing_evidence=`0`, not_applicable=`0`\n",
            encoding="utf-8",
        )
        (dump / "model-review-pack.md").write_text(
            f"# Model Review Pack\n- **model_sha256**：`{sha}`\n",
            encoding="utf-8",
        )
        if rem_rel:
            (dump / "remaining-issues.md").write_text(
                f"> - `[阶段降级记录]` 阶段 `{', '.join(f_list)}` 失败（SHA: `{sha[:12]}`）\n",
                encoding="utf-8",
            )
        (dump / "model-verification.json").write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "ticker": "BABA",
                    "workflow": "company-model",
                    "mode": "build",
                    "run_id": "run-p1l",
                    "final_status": status_out,
                    "final_model_path": "model/BABA-model-v02.xlsx",
                    "final_model_sha256": sha,
                    "enabled_stages": ["check", "consensus", "audit", "review"],
                    "failed_stages": f_list,
                    "remaining_issues_path": rem_rel,
                    "rounds": [
                        {
                            "round_index": fix_r,
                            "kind": "modeling",
                            "run_id": "run-p1l",
                            "candidate_path": "model/BABA-model-v02.xlsx",
                            "model_sha256": sha,
                            "final_status": status_out,
                            "counts": {
                                "actionable": 0,
                                "baseline_legacy": 0,
                                "missing_evidence": 0,
                                "not_applicable": 0,
                            },
                            "failed_stages": f_list,
                            "evidence": {
                                "check": {
                                    "evidence_model_sha256": sha,
                                    "counts": {
                                        "actionable": 0,
                                        "baseline_legacy": 0,
                                        "missing_evidence": 0,
                                        "not_applicable": 0,
                                    },
                                },
                                "consensus": {"evidence_model_sha256": sha},
                            },
                        }
                    ],
                },
                indent=2,
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        out_files = [
            f"{r_rel}/model_dump/model-check.md",
            f"{r_rel}/model_dump/model-review-pack.md",
            f"{r_rel}/model_dump/model-verification.json",
        ]
        if rem_rel:
            out_files.append(rem_rel)
        return status_out, out_files

    _write_matching_consensus(state["sha"])
    cm.write_text(
        json.dumps({"run_id": "run-p1l", "candidate_sha256": state["sha"], "touched_cells": {"Model - BABA": ["D3"]}}),
        encoding="utf-8",
    )

    backend = _make_backend_autospec(ws)
    host = create_autospec(WorkflowHost, instance=True)
    host.allow_modeling_host_calls = True

    async def _probe(spec: dict[str, Any]) -> Any:
        if isinstance(spec, dict) and spec.get("action") == "update_p1":
            state["update_p1_calls"] += 1
            if state["update_p1_calls"] == 1:
                # Simulate round 0 update-p1 failure even though audit & review BOTH succeeded!
                return {"ok": False, "error": "simulated update-p1 ledger failure"}
        return await probe_model_candidate(backend, spec)

    host.probe_model_candidate = _probe

    dispatched: list[tuple[str, str]] = []
    round0_fallback_failed_stages: list[str] = []

    async def _agent(prompt: str, opts: dict[str, Any]) -> Any:
        lbl = str(opts.get("label") or "")
        dispatched.append((lbl, prompt))
        if lbl == "建模准备":
            assert "优先复用工具已保存的原文路径" in prompt
            assert "data/filings/" in prompt
            assert "6-K EX-99.1" in prompt
            return {
                "files": [
                    f"{r_rel}/model_dump/BABA-fingerprint.json",
                    "data/sec/BABA/20-F/2026.md",
                    "data/filings/BABA_6K_2026-11-19_EX99_1.md",
                ],
                "summary": "prep ok",
                "mode": "build",
                "baseline_path": None,
                "baseline_sha256": None,
                "fingerprint_path": f"{r_rel}/model_dump/BABA-fingerprint.json",
                "consensus_path": None,
                "planned_output_path": "model/BABA-model-v02.xlsx",
            }
        if lbl == "读取运行ID":
            return {"run_id": "run-p1l"}
        if lbl == "模型构建与落盘":
            model_edit._write_publish_receipt(
                model_path=cand,
                workspace_root=ws,
                model_sha256=state["sha"],
                run_id="run-p1l",
                ticker="BABA",
                mode="build",
                in_place=False,
                edit_uid="r0",
                coord_map_path=cm,
                coord_map_sha256=hashlib.sha256(cm.read_bytes()).hexdigest(),
            )
            return {
                "files": ["model/BABA-model-v02.xlsx", f"{r_rel}/model_dump/coord_map.json"],
                "summary": "built",
                "candidate_path": "model/BABA-model-v02.xlsx",
                "model_sha256": state["sha"],
                "recalc_status": "ok",
            }
        if lbl == "一致预期对照":
            return {
                "files": [
                    "model/BABA-model-v02.xlsx",
                    f"{r_rel}/model_dump/consensus-diff.json",
                    f"{r_rel}/model_dump/consensus-diff.md",
                ],
                "summary": "cons ok",
                "candidate_path": "model/BABA-model-v02.xlsx",
                "model_sha256": state["sha"],
                "recalc_status": "ok",
                "consensus_status": "ok",
                "consensus_diff_generated": True,
            }
        if lbl in ("模型本轮范围检查", "模型本轮范围复查 1"):
            fix_r = 0 if lbl == "模型本轮范围检查" else 1
            # Actually consume --failed-stages from prompt (regression test for A1!)
            parsed_failed: list[str] = []
            if "--failed-stages" in prompt:
                raw_fs = prompt.split("--failed-stages", 1)[1].strip()
                if raw_fs.startswith('"'):
                    raw_fs = raw_fs[1:].split('"', 1)[0]
                else:
                    raw_fs = raw_fs.split()[0]
                parsed_failed = [x.strip() for x in raw_fs.split(",") if x.strip()]
            if fix_r == 1:
                assert "p1_ledger" in parsed_failed
            chk_st, chk_files = _write_clean_pass_ledger(state["sha"], fix_r, parsed_failed)
            return {
                "files": chk_files,
                "summary": "check ok",
                "readable": True,
                "final_status": chk_st,
                "model_sha256": state["sha"],
                "actionable_count": 0,
                "actionable_issues": [],
                "baseline_legacy_issues": [],
                "missing_evidence_issues": [],
                "not_applicable_issues": [],
                "missing_required_sheets": [],
                "remaining_issues_path": (f"{r_rel}/model_dump/remaining-issues.md" if parsed_failed else None),
                "summary_10lines": "ok",
            }
        if lbl in ("模型数字核验", "模型数字复核 1"):
            # Verify data/sec/** auto-discovered file was passed into filing_paths!
            assert "data/sec/BABA/20-F/2026.md" in prompt
            assert "data/filings/BABA_6K_2026-11-19_EX99_1.md" in prompt
            _write_audit_pair(state["sha"])
            return {
                "files": [f"{r_rel}/model_dump/model-audit.json", f"{r_rel}/model_dump/model-audit.md"],
                "summary": "audit ok",
                "audit_json_path": f"{r_rel}/model_dump/model-audit.json",
                "audit_md_path": f"{r_rel}/model_dump/model-audit.md",
                "model_sha256": state["sha"],
                "match_count": 1,
                "possible_mismatch_count": 0,
                "missing_evidence_count": 0,
                "possible_mismatch_items": [],
                "missing_evidence_items": [],
            }
        if lbl == "模型独立审查":
            return {
                "verdict": "revise",
                "summary": "R187 需修订",
                "must_fix": ["Model - BABA!R187 2026E 集团 EBITA 需改为四季合计"],
                "notes": [],
            }
        if lbl == "写入降级账本":
            # Verify round 0 fallback ledger recorded p1_ledger (NOT audit/review) AND passed review must_fix!
            assert "--failed-stages" in prompt
            failed_arg_segment = prompt.split("--failed-stages", 1)[1].split("--", 1)[0]
            assert "p1_ledger" in failed_arg_segment
            assert "audit" not in failed_arg_segment
            assert "review" not in failed_arg_segment
            assert "--review-json" in prompt
            assert "Model - BABA!R187" in prompt
            round0_fallback_failed_stages.append("p1_ledger")
            fb = model_check.write_fallback_ledger(
                workspace_dir=ws,
                ticker="BABA",
                research_dir=rdir,
                candidate_path=cand,
                failed_stages=["p1_ledger"],
                enabled_stages=["check", "consensus", "audit", "review"],
                run_id="run-p1l",
                workflow="company-model",
                mode="build",
                review_result={
                    "verdict": "revise",
                    "summary": "R187 需修订",
                    "must_fix": ["Model - BABA!R187 2026E 集团 EBITA 需改为四季合计"],
                    "notes": [],
                },
                reason="P1 账本更新失败（p1_ledger）",
            )
            return {
                "files": [f"{r_rel}/model_dump/model-verification.json", f"{r_rel}/model_dump/remaining-issues.md"],
                "summary": "fallback written",
                "final_status": fb["final_status"],
                "ledger_path": f"{r_rel}/model_dump/model-verification.json",
                "remaining_issues_path": f"{r_rel}/model_dump/remaining-issues.md",
            }
        if lbl == "模型修改 1":
            # Rework loop MUST run despite round 0 p1_ledger failure!
            state["sha"] = _create_baba_like_workbook(cand, cloud_note="< 6-K EX-99.1 filed 2026-11-19")
            _write_matching_consensus(state["sha"])
            cm.write_text(
                json.dumps(
                    {
                        "run_id": "run-p1l",
                        "candidate_sha256": state["sha"],
                        "touched_cells": {"Model - BABA": ["D3", "D9"]},
                    }
                ),
                encoding="utf-8",
            )
            model_edit._write_publish_receipt(
                model_path=cand,
                workspace_root=ws,
                model_sha256=state["sha"],
                run_id="run-p1l",
                ticker="BABA",
                mode="build",
                in_place=True,
                edit_uid="r1",
                coord_map_path=cm,
                coord_map_sha256=hashlib.sha256(cm.read_bytes()).hexdigest(),
            )
            return {
                "files": ["model/BABA-model-v02.xlsx", f"{r_rel}/model_dump/coord_map.json"],
                "summary": "fixed",
                "candidate_path": "model/BABA-model-v02.xlsx",
                "model_sha256": state["sha"],
                "recalc_status": "ok",
                "consensus_diff_generated": True,
            }
        if lbl == "模型独立复查 1":
            return {
                "verdict": "pass",
                "summary": "all fixed",
                "must_fix": [],
                "notes": [],
            }
        if lbl == "生成模型变更说明":
            (rdir / "model-delta.md").write_text("# Model Delta\n- Fixed R187.\n", encoding="utf-8")
            return {"files": [f"{r_rel}/model-delta.md"], "summary": "delta ok"}
        if lbl == "登记模型版本":
            return {"files": ["data/models.json"], "summary": "registered"}
        raise AssertionError(f"Unexpected dispatch label: {lbl}")

    host.agent.side_effect = _agent
    host.phase.side_effect = lambda _t: None
    host.log.side_effect = lambda _m: None

    outcome = await run_workflow_script(
        script,
        {
            "ticker": "BABA",
            "company": "Alibaba",
            "workspace_dir": ".",
            "as_of": "2026-12-02",
            "progress_path": f"{r_rel}/.progress.json",
            "__run_id": "run-p1l",
            "__modeling_enabled_stages": ["check", "consensus", "audit", "review"],
        },
        host,
        WorkflowLimits(memory_limit_mb=64, cpu_budget_s=10.0),
    )
    assert outcome.status == "completed", outcome.error
    labels = [lbl for lbl, _ in dispatched]
    assert "写入降级账本" in labels
    assert round0_fallback_failed_stages == ["p1_ledger"]
    assert "模型修改 1" in labels
    assert outcome.result["fix_rounds"] == 1
    assert outcome.result["failed_stages"] == []
    assert outcome.result["status"] == "pass"

    # Verify A3:
    # (a) Fallback ledger given review_result preserves review verdict + must_fix and passes verify_done();
    # (b) Fallback ledger WITHOUT review_result records "review" as failed_stages;
    # (c) Tampered ledger with failed_stages=["p1_ledger"] and missing review evidence is REJECTED by verify_done().
    ws_fb = tmp_path / "ws_fb_p1l"
    rdir_fb = ws_fb / r_rel
    cand_fb = ws_fb / "model" / "BABA-model-v02.xlsx"
    sha_fb = _create_baba_like_workbook(cand_fb, with_forecast_formulas=False)
    _seed_ledger_and_audit(ws_fb, rdir_fb, cand_fb, sha_fb, missing_items_count=5, run_id="run-fb-p1l")
    rev_payload = _make_long_chinese_review_result()
    fb_res = model_check.write_fallback_ledger(
        workspace_dir=ws_fb,
        ticker="BABA",
        research_dir=rdir_fb,
        candidate_path=cand_fb,
        failed_stages=["p1_ledger"],
        enabled_stages=["check", "consensus", "audit", "review"],
        run_id="run-fb-p1l",
        workflow="company-model",
        mode="update",
        review_result=rev_payload,
        reason="P1 账本更新失败（p1_ledger）",
    )
    assert fb_res["failed_stages"] == ["p1_ledger"]
    rem_fb_txt = (rdir_fb / "model_dump" / "remaining-issues.md").read_text(encoding="utf-8")
    assert "Model - BABA!R187 与 R226" in rem_fb_txt
    assert "REVIEW" in rem_fb_txt
    vd = model_check.verify_done(
        workspace_dir=ws_fb,
        ticker="BABA",
        research_dir=rdir_fb,
        expected_run_id="run-fb-p1l",
        expected_workflow="company-model",
    )
    assert vd["ok"] is True, vd["errors"]
    assert vd["failed_stages"] == ["p1_ledger"]

    # (b) No review evidence -> review MUST be marked failed (never hidden by p1_ledger!)
    ws_fb2 = tmp_path / "ws_fb_no_rev"
    rdir_fb2 = ws_fb2 / r_rel
    cand_fb2 = ws_fb2 / "model" / "BABA-model-v02.xlsx"
    sha_fb2 = _create_baba_like_workbook(cand_fb2, with_forecast_formulas=False)
    _seed_ledger_and_audit(ws_fb2, rdir_fb2, cand_fb2, sha_fb2, missing_items_count=2, run_id="run-fb-norev")
    fb_norev = model_check.write_fallback_ledger(
        workspace_dir=ws_fb2,
        ticker="BABA",
        research_dir=rdir_fb2,
        candidate_path=cand_fb2,
        failed_stages=["p1_ledger"],
        enabled_stages=["check", "consensus", "audit", "review"],
        run_id="run-fb-norev",
        workflow="company-model",
        mode="update",
        reason="P1 账本更新失败且无审查证据",
    )
    assert "p1_ledger" in fb_norev["failed_stages"]
    assert "review" in fb_norev["failed_stages"]

    # (c) Tampered ledger omitting evidence["review"] while claiming failed_stages=["p1_ledger"] -> verify_done REJECTS!
    ldg_p = rdir_fb / "model_dump" / "model-verification.json"
    tampered = json.loads(ldg_p.read_text(encoding="utf-8"))
    tampered["rounds"][-1]["evidence"].pop("review", None)
    ldg_p.write_text(json.dumps(tampered, indent=2, ensure_ascii=False), encoding="utf-8")
    vd_bad = model_check.verify_done(
        workspace_dir=ws_fb,
        ticker="BABA",
        research_dir=rdir_fb,
        expected_run_id="run-fb-p1l",
        expected_workflow="company-model",
    )
    assert vd_bad["ok"] is False
    assert any("review" in e for e in vd_bad["errors"])


# ---------------------------------------------------------------------------
# 4. model_audit_tools.py: zero-edit sheet skip, CA3 block backtracking,
#    form+date matching, 160k char limit, recursive discovery, single-ended date
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_audit_skips_zero_edit_sheet_inherits_section_note_and_matches_6k_over_24k(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton.tools import model_audit_tools as mat

    monkeypatch.setenv("DALTON_PROFILE", "core")
    ws = tmp_path / "ws_audit_baba"
    rdir_rel = "research/2026-12-02-baba"
    dump = ws / rdir_rel / "model_dump"
    dump.mkdir(parents=True, exist_ok=True)
    cand = ws / "model" / "BABA-model-v02.xlsx"
    _create_baba_like_workbook(cand, include_subs_sheet=True, with_ca3_note=True)

    # Place 6-K EX-99.1 inside nested data/filings/ subdirectory with >40,000 chars padding before the segment table
    # (exceeds old 24,000 char cap, well within new 160,000 char cap) AND place a 20-F inside nested data/sec/BABA/
    filings_sub = ws / "data" / "filings" / "2026"
    filings_sub.mkdir(parents=True, exist_ok=True)
    sec_sub = ws / "data" / "sec" / "BABA"
    sec_sub.mkdir(parents=True, exist_ok=True)

    padding = ("Alibaba Group Holding Limited Form 6-K EX-99.1 narrative filler. " * 650) + "\n\n"
    assert len(padding) > 40_000
    (filings_sub / "BABA_6K_2026-11-19_EX99_1.md").write_text(
        "# Alibaba Group Holding Limited Form 6-K EX-99.1 (Filed 2026-11-19)\n"
        "New segment basis (restated) — Three Months Ended September 30, 2026 (in RMB millions, US-GAAP)\n\n"
        + padding
        + "## Segment Revenue (New segment / restated, RMB million)\n"
        "| Metric | 3Q25 (Restated) | 2Q26 | 3Q26 |\n"
        "|---|---:|---:|---:|\n"
        "| Revenue | 193,429 | 205,862 | 197,237 |\n"
        "| Customer management | 78,855 | 82,547 | 75,033 |\n"
        "| China quick commerce | 48,126 | 53,295 | 58,757 |\n"
        "| Global wholesale | 13,450 | 13,906 | 14,260 |\n"
        "| Cloud Intelligence Revenue | 39,824 | 48,437 | 60,973 |\n",
        encoding="utf-8",
    )
    (sec_sub / "BABA_20-F_2026-06-26.md").write_text(
        "# Form 20-F Annual Report (FY2026)\n| Metric | FY2026 |\n| Revenue | 999,999 |\n",
        encoding="utf-8",
    )

    # coord_map ONLY touches Model - BABA (Subs - BABA has zero edits!)
    # Include sheet-level source_notes so AI Cloud row (D9, different section block) also resolves via coord_map!
    (dump / "coord_map.json").write_text(
        json.dumps(
            {
                "rollover_actual_cols": {"Model - BABA": ["D"]},
                "touched_cells": {
                    "Model - BABA": ["B3", "B4", "B5", "B6", "D3", "D4", "D5", "D6", "D9"],
                },
                "source_notes": {
                    "Model - BABA": (
                        "<New segment actuals: 6-K EX-99.1 filed 2026-11-19 "
                        "(quarter ended 2026-09-30) and the recast quarter ended 2025-09-30."
                    )
                },
            }
        ),
        encoding="utf-8",
    )

    backend = _make_backend_autospec(ws)

    # Verify recursive discovery sees both data/filings/** and data/sec/**
    discovered = await mat._discover_workspace_filing_paths(backend)
    assert "data/filings/2026/BABA_6K_2026-11-19_EX99_1.md" in discovered
    assert "data/sec/BABA/BABA_20-F_2026-06-26.md" in discovered

    # Verify single-ended period date parsing
    spec_iso = mat._parse_citation_spec(
        "<New segment actuals: 6-K EX-99.1 filed 2026-11-19 (quarter ended 2026-09-30)"
    )
    assert spec_iso["explicit_start"] == "2026-07-01"
    assert spec_iso["explicit_end"] == "2026-09-30"
    assert "2026-11-19" in spec_iso["cited_dates"]
    assert "6-K" in spec_iso["doc_forms"]

    spec_en = mat._parse_citation_spec("< 6-K EX-99.1 Three Months Ended September 30, 2026")
    assert spec_en["explicit_start"] == "2026-07-01"
    assert spec_en["explicit_end"] == "2026-09-30"

    res = await mat.run_check_model_numbers(
        model_path="model/BABA-model-v02.xlsx",
        ticker="BABA",
        research_dir=rdir_rel,
        backend=backend,
        mode="update",
        sec_facts=[],
        provenance_records={},
    )
    assert res["ok"] is True
    adoc = json.loads((dump / "model-audit.json").read_text(encoding="utf-8"))
    assert adoc["scope_expanded"] is False

    # 1. Zero-edit sheet Subs - BABA MUST NOT appear anywhere in audit items!
    sheets_audited = {it["sheet"] for it in adoc["items"]}
    assert "Subs - BABA" not in sheets_audited
    assert sheets_audited == {"Model - BABA"}

    by_cell = {it["cell"]: it for it in adoc["items"]}
    # 2. Section-block first row (D3) + child rows inheriting CA3 (D4, D5, D6) + recast 3Q25 (B4, B5, B6) -> MATCH!
    for coord in ("B3", "B4", "B5", "B6", "D3", "D4", "D5", "D6"):
        assert by_cell[coord]["verdict"] == "MATCH", f"{coord}: {by_cell[coord]}"
    # 3. Separate section block row D9 resolved via coord_map["source_notes"] sheet fallback -> MATCH!
    assert by_cell["D9"]["verdict"] == "MATCH", f"D9: {by_cell['D9']}"


# ---------------------------------------------------------------------------
# 5. model_edit.py: auto-collects newly added <... source notes into coord_map
#    and preserves them across incremental merges
# ---------------------------------------------------------------------------


def test_model_edit_collects_and_merges_source_notes_in_coord_map(tmp_path: Path) -> None:
    ws = tmp_path / "ws_edit_notes"
    base = ws / "model" / "BABA-model-v01.xlsx"
    _create_baba_like_workbook(
        base,
        include_subs_sheet=False,
        with_ca3_note=False,
        with_forecast_formulas=False,
    )

    fp_path = ws / "model_dump" / "fp.json"
    fp_path.parent.mkdir(parents=True, exist_ok=True)
    fp = model_fingerprint.build_fingerprint(base, ticker="BABA")
    fp_path.write_text(json.dumps(fp, ensure_ascii=False), encoding="utf-8")

    plan1 = {
        "cell_edits": [
            {"sheet": "Model - BABA", "cell": "D3", "value": 197237.0},
            {
                "sheet": "Model - BABA",
                "cell": "F3",
                "value": "<New segment actuals: 6-K EX-99.1 filed 2026-11-19 (quarter ended 2026-09-30)",
            },
            {
                "sheet": "Model - BABA",
                "cell": "D9",
                "value": 60973.0,
                "note": "< 6-K EX-99.1 filed 2026-11-19 cloud segment actual",
            },
        ]
    }
    cand = ws / "model" / "BABA-model-v02.xlsx"
    cm_path = ws / "model_dump" / "coord_map.json"
    model_edit.apply_edit_plan(
        baseline_path=base,
        ticker="BABA",
        plan=plan1,
        output_path=cand,
        workspace_dir=ws,
        fingerprint=fp,
        coord_map_out=cm_path,
        mode="update",
        skip_recalc=True,
    )
    cm1 = json.loads(cm_path.read_text(encoding="utf-8"))
    sn1 = cm1.get("source_notes") or {}
    assert sn1["Model - BABA!F3"].startswith("<New segment actuals: 6-K EX-99.1")
    assert sn1["Model - BABA!D9"] == "< 6-K EX-99.1 filed 2026-11-19 cloud segment actual"
    assert "6-K EX-99.1 filed 2026-11-19" in sn1["Model - BABA"]

    # Second incremental fix round (--in-place --prior-coord-map) without re-writing notes must preserve source_notes!
    cand_sha = model_fingerprint.file_sha256(cand)
    fp2 = model_fingerprint.build_fingerprint(cand, ticker="BABA")
    plan2 = {
        "cell_edits": [
            {"sheet": "Model - BABA", "cell": "E3", "value": 208000.0},
        ]
    }
    model_edit.apply_edit_plan(
        baseline_path=cand,
        ticker="BABA",
        plan=plan2,
        output_path=cand,
        in_place=True,
        expected_baseline_sha256=cand_sha,
        prior_coord_map=cm1,
        workspace_dir=ws,
        fingerprint=fp2,
        coord_map_out=cm_path,
        mode="update",
        skip_recalc=True,
    )
    cm2 = json.loads(cm_path.read_text(encoding="utf-8"))
    sn2 = cm2.get("source_notes") or {}
    assert sn2["Model - BABA!F3"] == sn1["Model - BABA!F3"]
    assert sn2["Model - BABA!D9"] == sn1["Model - BABA!D9"]
    assert sn2["Model - BABA"] == sn1["Model - BABA"]


# ---------------------------------------------------------------------------
# Round 2 review regression tests (A2, A4, A5, B6-B10, C11)
# ---------------------------------------------------------------------------


def test_update_p1_cli_returns_error_on_corrupt_or_missing_review_json_file(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A4: Explicit --review-json file that fails to read or parse returns CLI error (rc=1)
    so driver records p1_ledger rather than blaming review."""
    ws = tmp_path / "ws_bad_rev_file"
    rdir = ws / "research" / "2026-12-02-baba"
    cand = ws / "model" / "BABA-model-v02.xlsx"
    sha = _create_baba_like_workbook(cand, with_forecast_formulas=False)
    _seed_ledger_and_audit(ws, rdir, cand, sha, missing_items_count=1, run_id="run-a4")

    corrupt = rdir / "model_dump" / "corrupt_review.json"
    corrupt.write_text("{not valid json", encoding="utf-8")

    for bad_arg in (str(corrupt), str(rdir / "model_dump" / "does_not_exist.json")):
        rc = model_check.main(
            [
                "update-p1",
                "--workspace",
                str(ws),
                "--ticker",
                "BABA",
                "--research-dir",
                str(rdir),
                "--candidate",
                str(cand),
                "--enabled-stages",
                "check,consensus,audit,review",
                "--review-json",
                bad_arg,
                "--run-id",
                "run-a4",
            ]
        )
        captured = capsys.readouterr()
        assert rc == 1
        err_obj = json.loads(captured.err)
        assert err_obj["status"] == "error"
        assert "--review-json" in err_obj["message"]

    # Ledger must NOT have been mutated to blame "review"
    ldg = json.loads((rdir / "model_dump" / "model-verification.json").read_text(encoding="utf-8"))
    assert "review" not in (ldg.get("failed_stages") or [])


@pytest.mark.asyncio
async def test_modeling_stages_a2_non_p1_ledger_blocks_rework_and_a5_prep_hint_gated(
    tmp_path: Path,
) -> None:
    """A2: Only p1_ledger is exempt from blocking rework; audit failure still blocks rework.
    A5: Stage 1 data/filings/6-K hint appears ONLY when audit is enabled."""
    from ptc_agent.agent.middleware.background_subagent.workflow.engine import (
        WorkflowHost,
        WorkflowLimits,
        run_workflow_script,
    )
    from ptc_agent.agent.middleware.background_subagent.workflow.prebuilt import (
        read_assembled_workflow_file,
    )
    from src.dalton.workflows.modeling_probe import probe_model_candidate

    repo_root = Path(__file__).resolve().parents[3]
    script = read_assembled_workflow_file(repo_root / "workflows" / "company-model" / "workflow.js")

    # Part 1 (A5): audit disabled (P0 only) -> prep prompt MUST NOT include data/filings/ or 6-K EX-99.1 hint
    r_rel = "research/2026-12-02-model-BABA"
    host_p0 = create_autospec(WorkflowHost, instance=True)
    host_p0.allow_modeling_host_calls = True
    prep_prompts_p0: list[str] = []

    async def _agent_p0(prompt: str, opts: dict[str, Any]) -> Any:
        lbl = str(opts.get("label") or "")
        if lbl == "建模准备":
            prep_prompts_p0.append(prompt)
            return None  # Stop immediately after inspecting prepPrompt
        raise AssertionError(f"Unexpected label: {lbl}")

    host_p0.agent.side_effect = _agent_p0
    host_p0.phase.side_effect = lambda _t: None
    host_p0.log.side_effect = lambda _m: None

    await run_workflow_script(
        script,
        {
            "ticker": "BABA",
            "company": "Alibaba",
            "workspace_dir": ".",
            "as_of": "2026-12-02",
            "progress_path": f"{r_rel}/.progress.json",
            "__run_id": "run-a5-p0",
            "__modeling_enabled_stages": ["check", "consensus"],
        },
        host_p0,
        WorkflowLimits(memory_limit_mb=64, cpu_budget_s=10.0),
    )
    assert len(prep_prompts_p0) == 1
    assert "data/filings/" not in prep_prompts_p0[0]
    assert "6-K EX-99.1" not in prep_prompts_p0[0]

    # Part 2 (A2): audit fails (non-p1_ledger failure) + review returns must_fix -> rework loop MUST NOT run!
    ws_a2 = tmp_path / "ws_a2"
    rdir_a2 = ws_a2 / r_rel
    dump_a2 = rdir_a2 / "model_dump"
    dump_a2.mkdir(parents=True, exist_ok=True)
    cand_a2 = ws_a2 / "model" / "BABA-model-v02.xlsx"
    cm_a2 = dump_a2 / "coord_map.json"
    sha_a2 = _create_baba_like_workbook(cand_a2, with_forecast_formulas=False)
    (dump_a2 / "consensus-diff.json").write_text(json.dumps({"model_sha256": sha_a2, "diffs": []}), encoding="utf-8")
    (dump_a2 / "consensus-diff.md").write_text(f"# Consensus\n- **model_sha256**：`{sha_a2}`\n", encoding="utf-8")
    cm_a2.write_text(
        json.dumps({"run_id": "run-a2", "candidate_sha256": sha_a2, "touched_cells": {"Model - BABA": ["D3"]}}),
        encoding="utf-8",
    )

    backend_a2 = _make_backend_autospec(ws_a2)
    host_a2 = create_autospec(WorkflowHost, instance=True)
    host_a2.allow_modeling_host_calls = True

    async def _probe_a2(spec: dict[str, Any]) -> Any:
        return await probe_model_candidate(backend_a2, spec)

    host_a2.probe_model_candidate = _probe_a2
    labels_a2: list[str] = []

    async def _agent_a2(prompt: str, opts: dict[str, Any]) -> Any:
        lbl = str(opts.get("label") or "")
        labels_a2.append(lbl)
        if lbl == "建模准备":
            return {
                "files": [f"{r_rel}/model_dump/BABA-fingerprint.json"],
                "summary": "prep",
                "mode": "update",
                "baseline_path": None,
                "baseline_sha256": None,
                "fingerprint_path": f"{r_rel}/model_dump/BABA-fingerprint.json",
                "consensus_path": None,
                "planned_output_path": "model/BABA-model-v02.xlsx",
            }
        if lbl == "模型构建与落盘":
            model_edit._write_publish_receipt(
                model_path=cand_a2,
                workspace_root=ws_a2,
                model_sha256=sha_a2,
                run_id="run-a2",
                ticker="BABA",
                mode="update",
                in_place=False,
                edit_uid="r0",
                coord_map_path=cm_a2,
                coord_map_sha256=hashlib.sha256(cm_a2.read_bytes()).hexdigest(),
            )
            return {
                "files": ["model/BABA-model-v02.xlsx", f"{r_rel}/model_dump/coord_map.json"],
                "summary": "built",
                "candidate_path": "model/BABA-model-v02.xlsx",
                "model_sha256": sha_a2,
                "recalc_status": "ok",
            }
        if lbl == "一致预期对照":
            return {
                "files": [
                    "model/BABA-model-v02.xlsx",
                    f"{r_rel}/model_dump/consensus-diff.json",
                    f"{r_rel}/model_dump/consensus-diff.md",
                ],
                "summary": "cons",
                "candidate_path": "model/BABA-model-v02.xlsx",
                "model_sha256": sha_a2,
                "recalc_status": "ok",
                "consensus_status": "ok",
                "consensus_diff_generated": True,
            }
        if lbl == "模型本轮范围检查":
            (dump_a2 / "model-check.md").write_text(
                f"# Check\n- **candidate_sha256**：`{sha_a2}`\n- **run_id**：`run-a2`\n"
                "- **counts**：actionable=`0`, baseline_legacy=`0`, missing_evidence=`0`, not_applicable=`0`\n",
                encoding="utf-8",
            )
            (dump_a2 / "model-review-pack.md").write_text(
                f"# Review Pack\n- **model_sha256**：`{sha_a2}`\n",
                encoding="utf-8",
            )
            (dump_a2 / "model-verification.json").write_text(
                json.dumps(
                    {
                        "schema_version": 2,
                        "ticker": "BABA",
                        "workflow": "company-model",
                        "mode": "update",
                        "run_id": "run-a2",
                        "final_status": "pass",
                        "final_model_path": "model/BABA-model-v02.xlsx",
                        "final_model_sha256": sha_a2,
                        "enabled_stages": ["check", "consensus", "audit", "review"],
                        "failed_stages": [],
                        "remaining_issues_path": None,
                        "rounds": [
                            {
                                "round_index": 0,
                                "kind": "modeling",
                                "run_id": "run-a2",
                                "candidate_path": "model/BABA-model-v02.xlsx",
                                "model_sha256": sha_a2,
                                "final_status": "pass",
                                "counts": {"actionable": 0, "baseline_legacy": 0, "missing_evidence": 0, "not_applicable": 0},
                                "failed_stages": [],
                                "evidence": {
                                    "check": {
                                        "evidence_model_sha256": sha_a2,
                                        "counts": {"actionable": 0, "baseline_legacy": 0, "missing_evidence": 0, "not_applicable": 0},
                                    },
                                    "consensus": {"evidence_model_sha256": sha_a2},
                                },
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            return {
                "files": [
                    f"{r_rel}/model_dump/model-check.md",
                    f"{r_rel}/model_dump/model-review-pack.md",
                    f"{r_rel}/model_dump/model-verification.json",
                ],
                "summary": "chk",
                "readable": True,
                "final_status": "pass",
                "model_sha256": sha_a2,
                "actionable_count": 0,
                "actionable_issues": [],
                "baseline_legacy_issues": [],
                "missing_evidence_issues": [],
                "not_applicable_issues": [],
                "missing_required_sheets": [],
                "remaining_issues_path": None,
                "summary_10lines": "ok",
            }
        if lbl == "模型数字核验":
            return None  # Audit stage genuinely fails!
        if lbl == "模型独立审查":
            return {
                "verdict": "revise",
                "summary": "needs fix",
                "must_fix": ["Model - BABA!R187 需修订"],
                "notes": [],
            }
        if lbl == "生成模型变更说明":
            (rdir_a2 / "model-delta.md").write_text("# Delta\n- ok\n", encoding="utf-8")
            return {"files": [f"{r_rel}/model-delta.md"], "summary": "delta"}
        if lbl == "登记模型版本":
            return {"files": ["data/models.json"], "summary": "reg"}
        raise AssertionError(f"Unexpected dispatch label: {lbl}")

    host_a2.agent.side_effect = _agent_a2
    host_a2.phase.side_effect = lambda _t: None
    host_a2.log.side_effect = lambda _m: None

    outcome_a2 = await run_workflow_script(
        script,
        {
            "ticker": "BABA",
            "company": "Alibaba",
            "workspace_dir": ".",
            "as_of": "2026-12-02",
            "progress_path": f"{r_rel}/.progress.json",
            "__run_id": "run-a2",
            "__modeling_enabled_stages": ["check", "consensus", "audit", "review"],
        },
        host_a2,
        WorkflowLimits(memory_limit_mb=64, cpu_budget_s=10.0),
    )
    assert outcome_a2.status == "completed", outcome_a2.error
    assert "模型修改 1" not in labels_a2
    assert outcome_a2.result["fix_rounds"] == 0
    assert "audit" in outcome_a2.result["failed_stages"]


@pytest.mark.asyncio
async def test_audit_b6_b7_issuer_binding_filed_date_lock_exhibit_and_multi_doc_ambiguity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B6 & B7 negative cases:
    - Foreign-ticker filename (case-insensitive, e.g. pdd_6k_...) excluded even if body mentions BABA;
    - Unconfirmed issuer filename/text never enters MATCH set;
    - Older 6-K mentioning period-end 2025-09-30 does NOT match recast cell citing filed 2026-11-19;
    - Wrong exhibit (EX-99.2 vs cited EX-99.1) does NOT match;
    - Multiple matching candidate docs (or multi-doc where only 1 extracts a number) stay MISSING_EVIDENCE.
    """
    from src.dalton.tools import model_audit_tools as mat

    monkeypatch.setenv("DALTON_PROFILE", "core")
    ws = tmp_path / "ws_b6_b7"
    rdir_rel = "research/2026-12-02-baba"
    dump = ws / rdir_rel / "model_dump"
    dump.mkdir(parents=True, exist_ok=True)
    filings = ws / "data" / "filings"
    filings.mkdir(parents=True, exist_ok=True)

    cand = ws / "model" / "BABA-model-v02.xlsx"
    cand.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws_m = wb.active
    ws_m.title = "Model - BABA"
    ws_m["A1"] = "(RMB mm) US-GAAP"
    ws_m["B1"] = "3Q25"
    ws_m["C1"] = "3Q26"
    ws_m["D1"] = "Notes"

    # Row 2: Cites 6-K EX-99.1 filed 2026-11-19 (quarter ended 2026-09-30) and recast 2025-09-30
    # Workspace has ONLY foreign pdd_6k_..., unconfirmed issuer 6k_..., old 2025-11-15 6-K, and EX-99.2 -> ALL MUST FAIL TO MATCH!
    ws_m["A2"] = "Revenue"
    ws_m["B2"] = 193429.0
    ws_m["C2"] = 197237.0
    ws_m["D2"] = (
        "<New segment actuals: 6-K EX-99.1 filed 2026-11-19 "
        "(quarter ended 2026-09-30) and recast quarter ended 2025-09-30."
    )

    # Row 3: Explicitly cites TWO competing docs, only ONE contains the number -> B7 bullet 3 -> MISSING_EVIDENCE!
    ws_m["A3"] = "Customer management"
    ws_m["C3"] = 75033.0
    ws_m["D3"] = "< data/filings/BABA_dup_a.md ; data/filings/BABA_dup_b.md"

    # Row 4: Cites 6-K filed 2026-10-01 where TWO BABA 6-K files match -> cannot uniquely lock -> MISSING_EVIDENCE!
    ws_m["A4"] = "Global wholesale"
    ws_m["C4"] = 14260.0
    ws_m["D4"] = "< 6-K EX-99.1 filed 2026-10-01"

    wb.save(cand)
    (dump / "coord_map.json").write_text(
        json.dumps({"touched_cells": {"Model - BABA": ["B2", "C2", "C3", "C4"]}}),
        encoding="utf-8",
    )

    # 1. Foreign company file (lowercase `pdd_`) whose body explicitly mentions BABA!
    (filings / "pdd_6k_2026-11-19_ex99_1.md").write_text(
        "# PDD Form 6-K EX-99.1 (Filed 2026-11-19, peer benchmark vs BABA)\n"
        "New segment basis (restated) RMB million US-GAAP\n"
        "| Metric | 3Q25 (Restated) | 3Q26 |\n"
        "| Revenue | 193,429 | 197,237 |\n",
        encoding="utf-8",
    )
    # 2. Unconfirmed issuer file (no ticker anywhere in filename/text)
    (filings / "6k_2026-11-19_ex99_1.md").write_text(
        "# Form 6-K EX-99.1 (Filed 2026-11-19)\n"
        "New segment basis (restated) RMB million US-GAAP\n"
        "| Metric | 3Q25 (Restated) | 3Q26 |\n"
        "| Revenue | 193,429 | 197,237 |\n",
        encoding="utf-8",
    )
    # 3. Older BABA 6-K from 2025-11-15 mentioning quarter ended 2025-09-30 (MUST NOT match filed 2026-11-19!)
    (filings / "BABA_6K_2025-11-15_EX99_1.md").write_text(
        "# BABA Form 6-K EX-99.1 (Filed 2025-11-15, quarter ended 2025-09-30)\n"
        "New segment basis (restated) RMB million US-GAAP\n"
        "| Metric | 3Q25 (Restated) |\n"
        "| Revenue | 193,429 |\n",
        encoding="utf-8",
    )
    # 4. Wrong exhibit BABA EX-99.2 filed 2026-11-19 (cited EX-99.1!)
    (filings / "BABA_6K_2026-11-19_EX99_2.md").write_text(
        "# BABA Form 6-K EX-99.2 (Filed 2026-11-19)\n"
        "New segment basis (restated) RMB million US-GAAP\n"
        "| Metric | 3Q25 (Restated) | 3Q26 |\n"
        "| Revenue | 193,429 | 197,237 |\n",
        encoding="utf-8",
    )
    # 5. Competing multi-doc pair where only BABA_dup_a has the number
    (filings / "BABA_dup_a.md").write_text(
        "# BABA PR A (RMB million, US-GAAP)\n| Metric | 3Q26 |\n| Customer management | 75,033 |\n",
        encoding="utf-8",
    )
    (filings / "BABA_dup_b.md").write_text(
        "# BABA PR B (RMB million, US-GAAP)\nNo segment table here.\n",
        encoding="utf-8",
    )
    # 6. Ambiguous duplicate 6-K files for filed 2026-10-01
    (filings / "BABA_6K_2026-10-01_EX99_1_v1.md").write_text(
        "# BABA Form 6-K EX-99.1 (Filed 2026-10-01, RMB million, US-GAAP)\n| Metric | 3Q26 |\n| Global wholesale | 14,260 |\n",
        encoding="utf-8",
    )
    (filings / "BABA_6K_2026-10-01_EX99_1_v2.md").write_text(
        "# BABA Form 6-K EX-99.1 (Filed 2026-10-01, RMB million, US-GAAP)\n| Metric | 3Q26 |\n| Global wholesale | 14,260 |\n",
        encoding="utf-8",
    )

    res = await mat.run_check_model_numbers(
        model_path="model/BABA-model-v02.xlsx",
        ticker="BABA",
        research_dir=rdir_rel,
        backend=_make_backend_autospec(ws),
        mode="update",
        sec_facts=[],
        provenance_records={},
    )
    assert res["ok"] is True
    adoc = json.loads((dump / "model-audit.json").read_text(encoding="utf-8"))
    by_cell = {it["cell"]: it for it in adoc["items"]}
    assert by_cell["B2"]["verdict"] == "MISSING_EVIDENCE"
    assert by_cell["C2"]["verdict"] == "MISSING_EVIDENCE"
    assert by_cell["C3"]["verdict"] == "MISSING_EVIDENCE"
    assert by_cell["C4"]["verdict"] == "MISSING_EVIDENCE"


@pytest.mark.asyncio
async def test_audit_b8_b9_b10_period_conflict_block_boundary_and_half_year(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B8: Inherited block note inherits document only (not header row period); conflicting citation dates skip SEC.
    B9: Uncached formula subtotal row inside a segment block does NOT reset section_block_note.
    B10: half-year and 半年度 parse as 6 months (not 12 months).
    """
    from src.dalton.tools import model_audit_tools as mat

    # B10: half-year / 半年度 -> 6 months
    sp_en = mat._parse_citation_spec("< 6-K half-year ended 2026-06-30")
    assert sp_en["explicit_start"] == "2026-01-01"
    assert sp_en["explicit_end"] == "2026-06-30"
    sp_zh = mat._parse_citation_spec("< 中报 截至2026年6月30日止半年度")
    assert sp_zh["explicit_start"] == "2026-01-01"
    assert sp_zh["explicit_end"] == "2026-06-30"

    monkeypatch.setenv("DALTON_PROFILE", "core")
    ws = tmp_path / "ws_b8_b9"
    rdir_rel = "research/2026-12-02-baba"
    dump = ws / rdir_rel / "model_dump"
    dump.mkdir(parents=True, exist_ok=True)
    filings = ws / "data" / "filings"
    filings.mkdir(parents=True, exist_ok=True)
    (filings / "BABA_6K_2026-11-19_EX99_1.md").write_text(
        "# BABA Form 6-K EX-99.1 (Filed 2026-11-19, RMB million, US-GAAP, New segment restated)\n"
        "| Metric | 3Q25 | 3Q26 |\n"
        "| Customer management | 78,855 | 75,033 |\n",
        encoding="utf-8",
    )

    cand = ws / "model" / "BABA-model-v02.xlsx"
    cand.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws_m = wb.active
    ws_m.title = "Model - BABA"
    ws_m["A1"] = "(RMB mm) US-GAAP"
    ws_m["B1"] = "3Q25"
    ws_m["C1"] = "3Q26"
    ws_m["D1"] = "FY2026"
    ws_m["E1"] = "Notes"

    # Section block 1: row 2 header, row 3 first data row with CA3-like note mentioning quarter ended 2026-09-30
    ws_m["A2"] = "Alibaba E-commerce Group"
    ws_m["A3"] = "Revenue"
    ws_m["B3"] = 193429.0
    ws_m["C3"] = 197237.0
    ws_m["E3"] = "<New segment actuals: 6-K EX-99.1 filed 2026-11-19 (quarter ended 2026-09-30)"

    # Row 4: Uncached formula subtotal row (ws_v cached value is None, ws_f has "=B5+B5"!)
    # MUST NOT reset section_block_note for Row 5 below!
    ws_m["A4"] = "Subtotal E-commerce"
    ws_m["B4"] = "=B5"
    ws_m["C4"] = "=C5"

    # Row 5: Customer management inherits document from Row 3 (NOT Row 3's 2026-09-30 period!)
    ws_m["A5"] = "Customer management"
    ws_m["B5"] = 78855.0
    ws_m["C5"] = 75033.0

    # Row 7: Direct SEC citation with 3Q26 dates placed on a 3Q25 cell (B7) and FY2026 cell (D7) -> period conflict -> NO SEC MATCH!
    ws_m["A7"] = "Net Income"
    ws_m["B7"] = 210.0
    ws_m["D7"] = 210.0
    ws_m["E7"] = "< SEC 20-F 2026-07-01..2026-09-30"

    wb.save(cand)
    (dump / "coord_map.json").write_text(
        json.dumps({"touched_cells": {"Model - BABA": ["B5", "C5", "B7", "D7"]}}),
        encoding="utf-8",
    )

    sec_facts = [
        {
            "metric": "Net Income",
            "period": "3Q26",
            "start": "2026-07-01",
            "end": "2026-09-30",
            "form": "20-F",
            "value": 210.0,
            "unit_scale": 1e6,
            "currency": "CNY",
            "accounting_basis": "gaap",
            "source": "dalton_sec",
            "citation": "SEC 20-F 3Q26",
        }
    ]
    res = await mat.run_check_model_numbers(
        model_path="model/BABA-model-v02.xlsx",
        ticker="BABA",
        research_dir=rdir_rel,
        backend=_make_backend_autospec(ws),
        mode="update",
        sec_facts=sec_facts,
        provenance_records={},
    )
    assert res["ok"] is True
    adoc = json.loads((dump / "model-audit.json").read_text(encoding="utf-8"))
    by_cell = {it["cell"]: it for it in adoc["items"]}

    # B9: Uncached formula row 4 did NOT break block inheritance -> B5 & C5 inherit 6-K doc and MATCH!
    assert by_cell["B5"]["verdict"] == "MATCH", by_cell["B5"]
    assert by_cell["C5"]["verdict"] == "MATCH", by_cell["C5"]
    # B8: Conflicting dates (2026-07-01..2026-09-30 on 3Q25 B7 and annual FY2026 D7) do NOT match SEC 3Q26 fact!
    assert by_cell["B7"]["verdict"] == "MISSING_EVIDENCE", by_cell["B7"]
    assert by_cell["D7"]["verdict"] == "MISSING_EVIDENCE", by_cell["D7"]


@pytest.mark.asyncio
async def test_audit_c11_note_only_sheet_and_recalc_changed_formula_sheet_included_while_untouched_skipped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C11:
    - Sheet with ONLY note-column edits still audits historical cells covered by that note;
    - Untouched sheet whose historical formula cached value changed vs baseline IS merged into audit scope;
    - Completely untouched sheet with no coord records and unchanged values stays skipped.
    """
    from src.dalton.tools import model_audit_tools as mat

    monkeypatch.setenv("DALTON_PROFILE", "core")
    ws = tmp_path / "ws_c11"
    rdir_rel = "research/2026-12-02-baba"
    dump = ws / rdir_rel / "model_dump"
    dump.mkdir(parents=True, exist_ok=True)
    filings = ws / "data" / "filings"
    filings.mkdir(parents=True, exist_ok=True)
    (filings / "BABA_6K_2026-11-19_EX99_1.md").write_text(
        "# BABA Form 6-K EX-99.1 (Filed 2026-11-19, RMB million, US-GAAP, New segment restated)\n"
        "| Metric | 3Q26 |\n"
        "| Revenue | 197,237 |\n"
        "| Group Total Revenue | 271,519 |\n",
        encoding="utf-8",
    )

    def _write_wb_with_cached_formula(
        path: Path,
        *,
        summary_cached_val: float,
    ) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        wb = openpyxl.Workbook()
        ws1 = wb.active
        ws1.title = "Model - BABA"
        ws1["A1"] = "(RMB mm) US-GAAP"
        ws1["B1"] = "3Q26"
        ws1["C1"] = "Notes"
        ws1["A2"] = "Alibaba E-commerce Group"
        ws1["A3"] = "Revenue"
        ws1["B3"] = 197237.0
        ws1["C3"] = "<New segment actuals: 6-K EX-99.1 filed 2026-11-19"

        ws2 = wb.create_sheet("Summary - BABA")
        ws2["A1"] = "(RMB mm) US-GAAP"
        ws2["B1"] = "3Q26"
        ws2["C1"] = "Notes"
        ws2["A2"] = "Group Total Revenue"
        ws2["B2"] = "='Model - BABA'!B3+74282"
        ws2["C2"] = "<New segment actuals: 6-K EX-99.1 filed 2026-11-19"

        ws3 = wb.create_sheet("Subs - BABA")
        ws3["A1"] = "(RMB mm) US-GAAP"
        ws3["B1"] = "FY2023"
        ws3["C1"] = "Notes"
        ws3["A2"] = "Total Revenue"
        ws3["B2"] = 868687.0
        ws3["C2"] = "<< Company disclosed"

        wb.save(path)
        # Inject cached numeric value into Summary - BABA!B2 XML so data_only=True sees recalculated cache!
        import zipfile as _zf

        with _zf.ZipFile(path, "r") as zin:
            entries = {n: zin.read(n) for n in zin.namelist()}
        sheet2_xml = entries["xl/worksheets/sheet2.xml"].decode("utf-8")
        sheet2_xml = sheet2_xml.replace(
            "</f><v></v></c>",
            f"</f><v>{summary_cached_val}</v></c>",
        )
        entries["xl/worksheets/sheet2.xml"] = sheet2_xml.encode("utf-8")
        with _zf.ZipFile(path, "w", _zf.ZIP_DEFLATED) as zout:
            for n, b in entries.items():
                zout.writestr(n, b)

    base = ws / "model" / "BABA-model-v01.xlsx"
    cand = ws / "model" / "BABA-model-v02.xlsx"
    _write_wb_with_cached_formula(base, summary_cached_val=260000.0)
    _write_wb_with_cached_formula(cand, summary_cached_val=271519.0)

    # coord_map touches ONLY the note column C3 on Model - BABA (neither Summary - BABA nor Subs - BABA listed!)
    (dump / "coord_map.json").write_text(
        json.dumps(
            {
                "baseline_path": "model/BABA-model-v01.xlsx",
                "touched_cells": {"Model - BABA": ["C3"]},
            }
        ),
        encoding="utf-8",
    )

    res = await mat.run_check_model_numbers(
        model_path="model/BABA-model-v02.xlsx",
        ticker="BABA",
        research_dir=rdir_rel,
        backend=_make_backend_autospec(ws),
        mode="update",
        sec_facts=[],
        provenance_records={},
    )
    assert res["ok"] is True
    adoc = json.loads((dump / "model-audit.json").read_text(encoding="utf-8"))
    by_ref = {f"{it['sheet']}!{it['cell']}": it for it in adoc["items"]}

    # 1. Note-only sheet Model - BABA still audited B3 covered by C3 -> MATCH!
    assert by_ref["Model - BABA!B3"]["verdict"] == "MATCH"
    # 2. Untouched sheet Summary - BABA whose recalculated formula B2 changed (260000 -> 271519) WAS merged in -> MATCH!
    assert by_ref["Summary - BABA!B2"]["verdict"] == "MATCH"
    # 3. Untouched sheet Subs - BABA with zero coord records & unchanged value STILL skipped!
    assert not any(it["sheet"] == "Subs - BABA" for it in adoc["items"])


# ---------------------------------------------------------------------------
# Round 3: 6 review fixes (letter-col unmap, full ledger failed_stages,
# write-ledger review-json error, all-entry issuer binding, SEC lock/period,
# same-sheet audit coordinate union)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r3_1_rollover_insert_and_delete_columns_letter_at_unmap_and_recalc_formula(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3 #1: insert_columns / delete_columns with letter ``at`` (e.g. "T") never crash with int("T"),
    reuse model_edit mapping rules, and accurately detect recalc-changed shifted historical formulas."""
    from src.dalton.tools import model_audit_tools as mat

    monkeypatch.setenv("DALTON_PROFILE", "core")

    ops = [
        {"sheet": "Model - BABA", "op": "insert_columns", "at": "T", "count": 1},
        {"sheet": "Model - BABA", "op": "delete_columns", "at": "B", "count": 1},
    ]
    # Forward map + inverse unmap round-trip check for letter-based ops
    # Baseline col 20 ("T") -> insert at T(20) => 21 -> delete at B(2) => 20
    assert model_edit.map_coord(ops, "Model - BABA", 5, 20) == (5, 20)
    assert model_edit.unmap_coord(ops, "Model - BABA", 5, 20) == (5, 20)
    assert mat._unmap_coord_via_ops(ops, "Model - BABA", 5, 20) == (5, 20)
    # Newly inserted column sits at col 20 after insert, then shifts to col 19 after delete at B(2)
    assert model_edit.unmap_coord(ops, "Model - BABA", 5, 19) is None
    assert mat._unmap_coord_via_ops(ops, "Model - BABA", 5, 19) is None
    # Baseline col 3 ("C") -> insert at T => 3 -> delete at B(2) => 2 ("B")
    assert model_edit.map_coord(ops, "Model - BABA", 5, 3) == (5, 2)
    assert mat._unmap_coord_via_ops(ops, "Model - BABA", 5, 2) == (5, 3)

    # End-to-end check_model_numbers with letter insert_columns shifting historical formula columns
    ws = tmp_path / "ws_r3_1"
    rdir_rel = "research/2026-12-03-baba"
    dump = ws / rdir_rel / "model_dump"
    dump.mkdir(parents=True, exist_ok=True)
    filings = ws / "data" / "filings"
    filings.mkdir(parents=True, exist_ok=True)
    (filings / "BABA_6K_2026-11-19_EX99_1.md").write_text(
        "# BABA Form 6-K EX-99.1 (Filed 2026-11-19, RMB million, US-GAAP)\n"
        "| Metric | 2Q26 | 3Q26 |\n"
        "| Operating Income | 30,000 | 35,000 |\n"
        "| Net Income | 22,000 | 25,000 |\n",
        encoding="utf-8",
    )

    def _save_with_cache(path: Path, *, rows: list[tuple[str, list[tuple[str, float]]]], cols: list[str]) -> None:
        import zipfile as _zf

        path.parent.mkdir(parents=True, exist_ok=True)
        wb = openpyxl.Workbook()
        ws1 = wb.active
        ws1.title = "Model - BABA"
        ws1["A1"] = "(RMB mm) US-GAAP"
        for idx, hdr in enumerate(cols, start=2):
            ws1.cell(1, idx, hdr)
        ws1.cell(1, len(cols) + 2, "Notes")
        cache_targets: list[tuple[str, float]] = []
        for r_i, (lbl, vals) in enumerate(rows, start=2):
            ws1.cell(r_i, 1, lbl)
            for c_off, (raw_f, cached_v) in enumerate(vals, start=2):
                ws1.cell(r_i, c_off, raw_f)
                if isinstance(raw_f, str) and raw_f.startswith("="):
                    cache_targets.append((f"{openpyxl.utils.get_column_letter(c_off)}{r_i}", cached_v))
            ws1.cell(r_i, len(cols) + 2, "< 6-K EX-99.1 filed 2026-11-19")
        wb.save(path)
        if cache_targets:
            with _zf.ZipFile(path, "r") as zin:
                entries = {n: zin.read(n) for n in zin.namelist()}
            xml = entries["xl/worksheets/sheet1.xml"].decode("utf-8")
            for coord_k, cv in cache_targets:
                xml = re.sub(
                    rf'(<c r="{coord_k}"[^>]*><f>[^<]*</f>)<v></v>(</c>)',
                    rf"\g<1><v>{cv}</v>\g<2>",
                    xml,
                )
            entries["xl/worksheets/sheet1.xml"] = xml.encode("utf-8")
            with _zf.ZipFile(path, "w", _zf.ZIP_DEFLATED) as zout:
                for n, b in entries.items():
                    zout.writestr(n, b)

    base = ws / "model" / "BABA-model-v01.xlsx"
    cand = ws / "model" / "BABA-model-v02.xlsx"
    # Baseline cols: B=1Q26, C=2Q26
    _save_with_cache(
        base,
        cols=["1Q26", "2Q26"],
        rows=[
            ("Operating Income", [("=10000+10000", 20000.0), ("=15000+15000", 30000.0)]),
            ("Net Income", [("=8000+8000", 16000.0), ("=10000+10000", 20000.0)]),
        ],
    )
    # Candidate inserts 1 column at "C" (rollover 3Q26), shifting old C(2Q26) -> D(2Q26).
    # Operating Income at D2 stays 30000 (unchanged vs baseline C2); Net Income at D3 changes 20000 -> 22000!
    _save_with_cache(
        cand,
        cols=["1Q26", "3Q26", "2Q26"],
        rows=[
            ("Operating Income", [("=10000+10000", 20000.0), ("=17500+17500", 35000.0), ("=15000+15000", 30000.0)]),
            ("Net Income", [("=8000+8000", 16000.0), ("=12500+12500", 25000.0), ("=11000+11000", 22000.0)]),
        ],
    )
    (dump / "coord_map.json").write_text(
        json.dumps(
            {
                "baseline_path": "model/BABA-model-v01.xlsx",
                "ops": [{"sheet": "Model - BABA", "op": "insert_columns", "at": "C", "count": 1}],
                "touched_cells": {"Model - BABA": ["C2", "C3"]},
            }
        ),
        encoding="utf-8",
    )
    res = await mat.run_check_model_numbers(
        model_path="model/BABA-model-v02.xlsx",
        ticker="BABA",
        research_dir=rdir_rel,
        backend=_make_backend_autospec(ws),
        mode="update",
        sec_facts=[],
        provenance_records={},
    )
    assert res["ok"] is True
    adoc = json.loads((dump / "model-audit.json").read_text(encoding="utf-8"))
    by_cell = {it["cell"]: it for it in adoc["items"]}
    # Newly inserted C2/C3 and shifted changed formula D3 are audited and MATCH; shifted unchanged D2 is skipped!
    assert by_cell["C2"]["verdict"] == "MATCH"
    assert by_cell["C3"]["verdict"] == "MATCH"
    assert by_cell["D3"]["verdict"] == "MATCH"
    assert "D2" not in by_cell


@pytest.mark.asyncio
async def test_r3_2_rework_and_delivery_use_full_verified_ledger_failed_stages(
    tmp_path: Path,
) -> None:
    """R3 #2:
    - Rework decision and delivery use the complete verified ledger failed_stages (including ``recalc``),
      exempting ONLY ``p1_ledger``;
    - ``writeFallbackLedger`` returns the actual ledger ``failed_stages`` from disk, not the passed-in list.
    """
    from ptc_agent.agent.middleware.background_subagent.workflow.engine import (
        WorkflowHost,
        WorkflowLimits,
        run_workflow_script,
    )
    from ptc_agent.agent.middleware.background_subagent.workflow.prebuilt import (
        read_assembled_workflow_file,
    )
    from src.dalton.workflows import modeling_probe as mp

    repo_root = Path(__file__).resolve().parents[3]
    script = read_assembled_workflow_file(repo_root / "workflows" / "company-model" / "workflow.js")

    def _run_case(ws: Path, *, run_id: str, mode: str) -> tuple[Any, list[str]]:
        r_rel = "research/2026-12-03-model-BABA"
        cand_rel = "model/BABA-model-v02.xlsx"
        cand_p = ws / cand_rel
        dump = ws / r_rel / "model_dump"
        dump.mkdir(parents=True, exist_ok=True)
        sha = _create_baba_like_workbook(cand_p, with_forecast_formulas=False)
        cm = dump / "coord_map.json"
        cm.write_text(
            json.dumps({"run_id": run_id, "candidate_sha256": sha, "touched_cells": {"Model - BABA": ["D3"]}}),
            encoding="utf-8",
        )
        (dump / "consensus-diff.json").write_text(json.dumps({"model_sha256": sha, "diffs": []}), encoding="utf-8")
        (dump / "consensus-diff.md").write_text(f"# Consensus\n- **model_sha256**：`{sha}`\n", encoding="utf-8")
        (dump / "model-audit.json").write_text(
            json.dumps(
                {
                    "schema_version": 3,
                    "ticker": "BABA",
                    "model_path": cand_rel,
                    "model_sha256": sha,
                    "checked_count": 1,
                    "counts": {"MATCH": 1, "POSSIBLE_MISMATCH": 0, "MISSING_EVIDENCE": 0},
                    "items": [{"sheet": "Model - BABA", "cell": "D3", "period": "3Q26", "label": "Revenue", "verdict": "MATCH", "reason": "ok"}],
                }
            ),
            encoding="utf-8",
        )
        (dump / "model-audit.md").write_text(
            f"# Audit\n- **model_sha256**：`{sha}`\n- **核验汇总**：MATCH = `1` | POSSIBLE_MISMATCH = `0` | MISSING_EVIDENCE = `0`\n",
            encoding="utf-8",
        )
        (dump / "model-review-pack.md").write_text(f"# Pack\n- **model_sha256**：`{sha}`\n", encoding="utf-8")
        init_f = ["recalc"] if mode == "recalc_from_p1" else []
        check_meta = json.dumps(
            {
                "candidate_sha256": sha,
                "baseline_sha256": None,
                "run_id": run_id,
                "counts": {"actionable": 0, "baseline_legacy": 0, "missing_evidence": 0, "not_applicable": 0},
                "failed_stages": init_f,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        (dump / "model-check.md").write_text(f"<!-- model-check-meta: {check_meta} -->\n# Check\n", encoding="utf-8")
        (dump / "remaining-issues.md").write_text("> - `[阶段降级记录]` open\n", encoding="utf-8")
        (dump / "model-verification.json").write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "ticker": "BABA",
                    "workflow": "company-model",
                    "mode": "update",
                    "run_id": run_id,
                    "final_status": "delivered_with_open_issues",
                    "final_model_path": cand_rel,
                    "final_model_sha256": sha,
                    "remaining_issues_path": f"{r_rel}/model_dump/remaining-issues.md",
                    "enabled_stages": ["check", "consensus", "audit", "review"],
                    "failed_stages": init_f,
                    "rounds": [{"round_index": 1, "model_sha256": sha, "failed_stages": init_f, "evidence": {}}],
                }
            ),
            encoding="utf-8",
        )

        backend = _make_backend_autospec(ws)
        host = create_autospec(WorkflowHost, instance=True)
        host.allow_modeling_host_calls = True
        labels: list[str] = []

        async def _probe(spec: dict[str, Any]) -> Any:
            if spec.get("action") == "update_p1":
                if mode == "recalc_from_p1":
                    return {
                        "ok": True,
                        "status": "ok",
                        "final_status": "delivered_with_open_issues",
                        "failed_stages": ["recalc"],
                        "remaining_issues_path": f"{r_rel}/model_dump/remaining-issues.md",
                    }
                return {"ok": False, "error": "simulated update-p1 crash"}
            return await mp.probe_model_candidate(backend, spec)

        host.probe_model_candidate = _probe

        async def _agent(_prompt: str, opts: dict[str, Any]) -> Any:
            lbl = str(opts.get("label") or "")
            labels.append(lbl)
            if lbl == "建模准备":
                return {"files": [f"{r_rel}/model_dump/BABA-fingerprint.json"], "summary": "prep", "mode": "update", "baseline_path": None, "baseline_sha256": None, "fingerprint_path": f"{r_rel}/model_dump/BABA-fingerprint.json", "consensus_path": None, "planned_output_path": cand_rel}
            if lbl == "模型构建与落盘":
                model_edit._write_publish_receipt(
                    model_path=cand_p,
                    workspace_root=ws,
                    model_sha256=sha,
                    run_id=run_id,
                    ticker="BABA",
                    mode="update",
                    in_place=False,
                    edit_uid="r0",
                    coord_map_path=cm,
                    coord_map_sha256=hashlib.sha256(cm.read_bytes()).hexdigest(),
                )
                return {"files": [cand_rel, f"{r_rel}/model_dump/coord_map.json"], "summary": "built", "candidate_path": cand_rel, "model_sha256": sha, "recalc_status": "ok"}
            if lbl == "一致预期对照":
                return {"files": [f"{r_rel}/model_dump/consensus-diff.json", f"{r_rel}/model_dump/consensus-diff.md"], "summary": "ok"}
            if lbl == "模型本轮范围检查":
                return {"files": [f"{r_rel}/model_dump/model-check.md", f"{r_rel}/model_dump/model-review-pack.md", f"{r_rel}/model_dump/model-verification.json", f"{r_rel}/model_dump/remaining-issues.md"], "summary": "checked", "readable": True, "final_status": "delivered_with_open_issues", "model_sha256": sha, "actionable_count": 0, "actionable_issues": [], "baseline_legacy_issues": [], "missing_evidence_issues": [], "not_applicable_issues": [], "missing_required_sheets": [], "remaining_issues_path": f"{r_rel}/model_dump/remaining-issues.md", "run_id": run_id}
            if lbl == "模型数字核验":
                return {"files": [f"{r_rel}/model_dump/model-audit.json", f"{r_rel}/model_dump/model-audit.md"], "summary": "ok", "audit_json_path": f"{r_rel}/model_dump/model-audit.json", "audit_md_path": f"{r_rel}/model_dump/model-audit.md", "model_sha256": sha, "match_count": 1, "possible_mismatch_count": 0, "missing_evidence_count": 0, "possible_mismatch_items": [], "missing_evidence_items": []}
            if lbl == "模型独立审查":
                return {"verdict": "revise", "summary": "must fix", "must_fix": ["Fix forecast growth driver"], "notes": []}
            if lbl == "写入降级账本":
                # Write real fallback ledger on disk WITHOUT review evidence -> writes ["p1_ledger", "review"]!
                # Omit failed_stages in subagent reply so workflow MUST read the real ledger on disk.
                model_check.write_fallback_ledger(
                    workspace_dir=str(ws),
                    ticker="BABA",
                    research_dir=str(ws / r_rel),
                    candidate_path=str(cand_p),
                    kind="modeling",
                    failed_stages=["p1_ledger"],
                    enabled_stages=["check", "consensus", "audit", "review"],
                    run_id=run_id,
                    review_result=None,
                    reason="fallback without review evidence",
                )
                return {
                    "files": [f"{r_rel}/model_dump/model-verification.json", f"{r_rel}/model_dump/remaining-issues.md"],
                    "summary": "fallback written",
                    "final_status": "delivered_with_open_issues",
                    "model_sha256": sha,
                    "run_id": run_id,
                }
            raise AssertionError(f"Unexpected subagent call (rework must be blocked): {lbl}")

        host.agent.side_effect = _agent
        host.phase.side_effect = lambda _t: None
        host.log.side_effect = lambda _m: None
        coro = run_workflow_script(
            script,
            {
                "ticker": "BABA",
                "company": "Alibaba",
                "workspace_dir": ".",
                "as_of": "2026-12-03",
                "progress_path": f"{r_rel}/.progress.json",
                "__run_id": run_id,
                "__modeling_enabled_stages": ["check", "consensus", "audit", "review"],
            },
            host,
            WorkflowLimits(memory_limit_mb=64, cpu_budget_s=10.0),
        )
        return coro, labels

    # Subcase A: p1Upd returns full failed_stages=["recalc"] -> blocks rework & delivered in final output
    coro_a, labels_a = _run_case(tmp_path / "ws_r3_2a", run_id="run-r3-2a", mode="recalc_from_p1")
    out_a = await coro_a
    assert out_a.status == "completed", out_a.error
    assert out_a.result["status"] == "delivered_with_open_issues"
    assert out_a.result["fix_rounds"] == 0
    assert "模型修改 1" not in labels_a
    assert "recalc" in out_a.result["failed_stages"]

    # Subcase B: writeFallbackLedger writes ["p1_ledger", "review"] on disk -> workflow reads actual list,
    # blocks rework, and delivers ["p1_ledger", "review"] (NOT passed-in ["p1_ledger"])!
    coro_b, labels_b = _run_case(tmp_path / "ws_r3_2b", run_id="run-r3-2b", mode="fallback_review_missing")
    out_b = await coro_b
    assert out_b.status == "completed", out_b.error
    assert out_b.result["status"] == "delivered_with_open_issues"
    assert out_b.result["fix_rounds"] == 0
    assert "模型修改 1" not in labels_b
    assert set(out_b.result["failed_stages"]) == {"p1_ledger", "review"}


def test_r3_3_write_ledger_cli_rejects_corrupt_or_missing_review_json_without_writing_ledger(
    tmp_path: Path,
) -> None:
    """R3 #3: ``write-ledger`` shares ``update-p1``'s ``--review-json`` parsing/error logic;
    on missing/corrupt/wrong-type file it prints JSON error to stderr, returns 1, and writes NO ledger."""
    ws = tmp_path / "ws_r3_3"
    rdir = ws / "research" / "2026-12-03-baba"
    dump = rdir / "model_dump"
    dump.mkdir(parents=True, exist_ok=True)
    cand = ws / "model" / "BABA-model-v01.xlsx"
    _create_baba_like_workbook(cand)

    corrupt_f = dump / "bad_review.json"
    corrupt_f.write_text("{broken json", encoding="utf-8")
    list_f = dump / "list_review.json"
    list_f.write_text('["not-an-object"]', encoding="utf-8")
    bad_att_f = dump / "bad_att.json"
    bad_att_f.write_text('{"not": "a-list"}', encoding="utf-8")

    script = Path(__file__).resolve().parents[3] / "plugins" / "dalton" / "skills" / "dalton-model" / "scripts" / "model_check.py"
    cases = [
        ["--review-json", str(dump / "does_not_exist.json")],
        ["--review-json", str(corrupt_f)],
        ["--review-json", str(list_f)],
        ["--review-attached-files-json", str(bad_att_f)],
    ]
    for extra in cases:
        proc = subprocess.run(
            [
                sys.executable,
                str(script),
                "write-ledger",
                "--workspace",
                str(ws),
                "--ticker",
                "BABA",
                "--research-dir",
                str(rdir),
                "--candidate",
                str(cand),
                "--failed-stages",
                "p1_ledger",
                "--enabled-stages",
                "check,consensus,audit,review",
                "--manual",
                *extra,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 1, f"expected rc=1 for {extra}, got {proc.returncode}"
        err_obj = json.loads(proc.stderr.strip().splitlines()[-1])
        assert err_obj["status"] == "error"
        assert not (dump / "model-verification.json").exists()
        assert not (dump / "remaining-issues.md").exists()


@pytest.mark.asyncio
async def test_r3_4_issuer_binding_blocks_exact_path_and_any_filename_segment_case_insensitive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3 #4:
    - Exact-path citation pointing to a foreign-ticker file is excluded -> MISSING_EVIDENCE;
    - Foreign tickers in ANY filename segment (not just first segment, case-insensitive) are excluded;
    - Target-company file with ticker in a later segment still matches -> MATCH.
    """
    from src.dalton.tools import model_audit_tools as mat

    monkeypatch.setenv("DALTON_PROFILE", "core")
    ws = tmp_path / "ws_r3_4"
    rdir_rel = "research/2026-12-03-baba"
    dump = ws / rdir_rel / "model_dump"
    dump.mkdir(parents=True, exist_ok=True)
    filings = ws / "data" / "filings"
    filings.mkdir(parents=True, exist_ok=True)

    # Foreign-company filings with foreign ticker in first, middle, and late segments (mixed case)
    (filings / "JD_6K_2026-11-19_EX99_1.md").write_text(
        "# JD Form 6-K EX-99.1 (Filed 2026-11-19, RMB million, US-GAAP)\n"
        "Mentions peer BABA.\n"
        "| Metric | 3Q26 |\n| Total Revenue | 100,000 |\n",
        encoding="utf-8",
    )
    (filings / "2026-11-19_jd_6k_ex99_1.md").write_text(
        "# JD Form 6-K EX-99.1 (Filed 2026-11-19, RMB million, US-GAAP)\n"
        "Mentions peer BABA.\n"
        "| Metric | 3Q26 |\n| Gross Profit | 40,000 |\n",
        encoding="utf-8",
    )
    (filings / "6k_2026-11-20_pdd_ex99_1.md").write_text(
        "# PDD Form 6-K EX-99.1 (Filed 2026-11-20, RMB million, US-GAAP)\n"
        "Mentions peer BABA.\n"
        "| Metric | 3Q26 |\n| Operating Income | 30,000 |\n",
        encoding="utf-8",
    )
    (filings / "6k_2026-11-21_0700.hk_ex99_1.md").write_text(
        "# Tencent 0700.HK Form 6-K EX-99.1 (Filed 2026-11-21, RMB million, US-GAAP)\n"
        "Mentions peer BABA.\n"
        "| Metric | 3Q26 |\n| Net Income | 25,000 |\n",
        encoding="utf-8",
    )
    # Valid BABA filing with ticker in a later segment (lowercase)
    (filings / "2026-11-22_baba_6k_ex99_1.md").write_text(
        "# Alibaba Group (BABA) Form 6-K EX-99.1 (Filed 2026-11-22, RMB million, US-GAAP)\n"
        "| Metric | 3Q26 |\n| Cost of Revenue | 60,000 |\n",
        encoding="utf-8",
    )

    cand = ws / "model" / "BABA-model-v01.xlsx"
    cand.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws_m = wb.active
    ws_m.title = "Model - BABA"
    ws_m["A1"], ws_m["B1"], ws_m["C1"] = "(RMB mm) US-GAAP", "3Q26", "Notes"
    # Row 2: Exact path pointing to JD file -> MUST be excluded!
    ws_m["A2"], ws_m["B2"], ws_m["C2"] = "Total Revenue", 100000.0, "< data/filings/JD_6K_2026-11-19_EX99_1.md"
    # Row 3: Exact path pointing to file with lowercase foreign ticker in middle segment -> MUST be excluded!
    ws_m["A3"], ws_m["B3"], ws_m["C3"] = "Gross Profit", 40000.0, "< data/filings/2026-11-19_jd_6k_ex99_1.md"
    # Row 4: Form+date citing 2026-11-20 where only pdd file exists (late segment) -> MUST be excluded!
    ws_m["A4"], ws_m["B4"], ws_m["C4"] = "Operating Income", 30000.0, "< 6-K EX-99.1 filed 2026-11-20"
    # Row 5: Form+date citing 2026-11-21 where only 0700.hk file exists (late segment) -> MUST be excluded!
    ws_m["A5"], ws_m["B5"], ws_m["C5"] = "Net Income", 25000.0, "< 6-K EX-99.1 filed 2026-11-21"
    # Row 6: Form+date citing 2026-11-22 where 2026-11-22_baba_6k_ex99_1.md exists -> MUST MATCH!
    ws_m["A6"], ws_m["B6"], ws_m["C6"] = "Cost of Revenue", 60000.0, "< 6-K EX-99.1 filed 2026-11-22"
    wb.save(cand)
    (dump / "coord_map.json").write_text(
        json.dumps({"touched_cells": {"Model - BABA": ["B2", "B3", "B4", "B5", "B6"]}}),
        encoding="utf-8",
    )

    res = await mat.run_check_model_numbers(
        model_path="model/BABA-model-v01.xlsx",
        ticker="BABA",
        research_dir=rdir_rel,
        backend=_make_backend_autospec(ws),
        mode="update",
        sec_facts=[],
        provenance_records={},
    )
    assert res["ok"] is True
    adoc = json.loads((dump / "model-audit.json").read_text(encoding="utf-8"))
    by_cell = {it["cell"]: it for it in adoc["items"]}
    assert by_cell["B2"]["verdict"] == "MISSING_EVIDENCE"
    assert by_cell["B3"]["verdict"] == "MISSING_EVIDENCE"
    assert by_cell["B4"]["verdict"] == "MISSING_EVIDENCE"
    assert by_cell["B5"]["verdict"] == "MISSING_EVIDENCE"
    assert by_cell["B6"]["verdict"] == "MATCH"


@pytest.mark.asyncio
async def test_r3_5_sec_cannot_bypass_ambiguous_doc_period_mismatch_unlabeled_fact_or_derived_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3 #5:
    - Ambiguous local docs return MISSING_EVIDENCE immediately before SEC fallback;
    - Unlabeled SEC fact (period='') is NOT accepted solely by start/end date match;
    - Derived quarter diff (FY - 9M) shares citation period conflict & form/filing-date identity checks.
    """
    from src.dalton.tools import model_audit_tools as mat

    monkeypatch.setenv("DALTON_PROFILE", "core")
    ws = tmp_path / "ws_r3_5"
    rdir_rel = "research/2026-12-03-baba"
    dump = ws / rdir_rel / "model_dump"
    dump.mkdir(parents=True, exist_ok=True)
    filings = ws / "data" / "filings"
    filings.mkdir(parents=True, exist_ok=True)
    # Two competing 6-K files for same date -> ambiguous!
    (filings / "BABA_6K_2026-11-19_a.md").write_text(
        "# BABA Form 6-K (Filed 2026-11-19, RMB million, US-GAAP)\n| Metric | 3Q26 |\n| Total Revenue | 100,000 |\n",
        encoding="utf-8",
    )
    (filings / "BABA_6K_2026-11-19_b.md").write_text(
        "# BABA Form 6-K (Filed 2026-11-19, RMB million, US-GAAP)\n| Metric | 3Q26 |\n| Total Revenue | 100,000 |\n",
        encoding="utf-8",
    )

    # Sheet 1 (with FY ends Dec 31): tests ambiguous doc + SEC fallback, derived date conflict, derived wrong form, derived valid MATCH
    cand = ws / "model" / "BABA-model-v01.xlsx"
    cand.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws1 = wb.active
    ws1.title = "Model - BABA"
    ws1["A1"] = "(RMB mm) US-GAAP (FY ends Dec 31)"
    ws1["B1"], ws1["C1"], ws1["D1"] = "3Q26", "4Q25", "Notes"
    # Row 2 (B2): cites 6-K filed 2026-11-19 -> ambiguous local docs; SEC also has exact matching 3Q26 6-K fact -> MUST stay MISSING_EVIDENCE!
    ws1["A2"], ws1["B2"], ws1["D2"] = "Total Revenue", 100000.0, "< SEC 6-K filed 2026-11-19"
    # Row 3 (C3): 4Q25 derived Q4=FY-9M with conflicting explicit date 2025-07-01..2025-09-30 (3Q25) -> MUST skip derived SEC -> MISSING_EVIDENCE!
    ws1["A3"], ws1["C3"], ws1["D3"] = "Operating Income", 30000.0, "< SEC 10-K 10-Q 2025-07-01..2025-09-30 Q4=FY-9M 累计拆单季"
    # Row 4 (C4): 4Q25 derived Q4=FY-9M citing ONLY 20-F while SEC facts are 10-K/10-Q -> form mismatch -> MISSING_EVIDENCE!
    ws1["A4"], ws1["C4"], ws1["D4"] = "Gross Profit", 40000.0, "< SEC 20-F Q4=FY-9M 累计拆单季"
    # Row 5 (C5): 4Q25 derived Q4=FY-9M citing 10-K and 10-Q with matching FY2025 & 9M2025 facts -> MATCH!
    ws1["A5"], ws1["C5"], ws1["D5"] = "Net Income", 25000.0, "< SEC 10-K 10-Q Q4=FY-9M 累计拆单季"

    # Sheet 2 (NO FY ends): tests unlabeled SEC fact (period='') with matching start..end on wrong quarter 2Q26 -> MISSING_EVIDENCE!
    ws2 = wb.create_sheet("NoFY - BABA")
    ws2["A1"] = "(RMB mm) US-GAAP"
    ws2["B1"], ws2["C1"] = "2Q26", "Notes"
    ws2["A2"], ws2["B2"], ws2["C2"] = "Net Income", 210.0, "< SEC 20-F 2026-07-01..2026-09-30"
    wb.save(cand)

    (dump / "coord_map.json").write_text(
        json.dumps(
            {
                "touched_cells": {
                    "Model - BABA": ["B2", "C3", "C4", "C5"],
                    "NoFY - BABA": ["B2"],
                }
            }
        ),
        encoding="utf-8",
    )

    sec_payload = {
        "facts": {
            "us-gaap": {
                "NetIncomeLoss": {
                    "units": {
                        "CNY": [
                            # No fiscal_year_end_month on payload -> period="" on NoFY - BABA!
                            {"start": "2026-07-01", "end": "2026-09-30", "val": 210_000_000.0, "form": "20-F", "filed": "2026-11-15"},
                        ]
                    }
                }
            }
        }
    }
    # First verify NoFY - BABA!B2 via raw companyfacts (unlabeled period) -> MISSING_EVIDENCE
    res_nofy = await mat.run_check_model_numbers(
        model_path="model/BABA-model-v01.xlsx",
        ticker="BABA",
        research_dir=rdir_rel,
        backend=_make_backend_autospec(ws),
        mode="update",
        target_cells=["NoFY - BABA!B2"],
        sec_facts=sec_payload,
        provenance_records={},
    )
    assert res_nofy["ok"] is True
    adoc_nofy = json.loads((dump / "model-audit.json").read_text(encoding="utf-8"))
    by_nofy = {f"{it['sheet']}!{it['cell']}": it for it in adoc_nofy["items"]}
    assert by_nofy["NoFY - BABA!B2"]["verdict"] == "MISSING_EVIDENCE"

    # Next verify Model - BABA rows (ambiguous lock + derived SEC shared gates)
    sec_list = [
        {"metric": "Total Revenue", "period": "3Q26", "form": "6-K", "filed": "2026-11-19", "value": 100000.0, "unit_scale": 1e6, "currency": "CNY", "accounting_basis": "gaap", "source": "dalton_sec", "citation": "SEC 6-K 3Q26 (filed 2026-11-19)"},
        {"metric": "Operating Income", "period": "FY2025", "form": "10-K", "start": "2025-01-01", "end": "2025-12-31", "value": 120000.0, "unit_scale": 1e6, "currency": "CNY", "accounting_basis": "gaap", "source": "dalton_sec", "citation": "SEC 10-K FY2025"},
        {"metric": "Operating Income", "period": "9M2025", "form": "10-Q", "start": "2025-01-01", "end": "2025-09-30", "value": 90000.0, "unit_scale": 1e6, "currency": "CNY", "accounting_basis": "gaap", "source": "dalton_sec", "citation": "SEC 10-Q 9M2025"},
        {"metric": "Gross Profit", "period": "FY2025", "form": "10-K", "start": "2025-01-01", "end": "2025-12-31", "value": 160000.0, "unit_scale": 1e6, "currency": "CNY", "accounting_basis": "gaap", "source": "dalton_sec", "citation": "SEC 10-K FY2025"},
        {"metric": "Gross Profit", "period": "9M2025", "form": "10-Q", "start": "2025-01-01", "end": "2025-09-30", "value": 120000.0, "unit_scale": 1e6, "currency": "CNY", "accounting_basis": "gaap", "source": "dalton_sec", "citation": "SEC 10-Q 9M2025"},
        {"metric": "Net Income", "period": "FY2025", "form": "10-K", "start": "2025-01-01", "end": "2025-12-31", "value": 100000.0, "unit_scale": 1e6, "currency": "CNY", "accounting_basis": "gaap", "source": "dalton_sec", "citation": "SEC 10-K FY2025"},
        {"metric": "Net Income", "period": "9M2025", "form": "10-Q", "start": "2025-01-01", "end": "2025-09-30", "value": 75000.0, "unit_scale": 1e6, "currency": "CNY", "accounting_basis": "gaap", "source": "dalton_sec", "citation": "SEC 10-Q 9M2025"},
    ]
    res_sec = await mat.run_check_model_numbers(
        model_path="model/BABA-model-v01.xlsx",
        ticker="BABA",
        research_dir=rdir_rel,
        backend=_make_backend_autospec(ws),
        mode="update",
        sec_facts=sec_list,
        provenance_records={},
    )
    assert res_sec["ok"] is True
    adoc_sec = json.loads((dump / "model-audit.json").read_text(encoding="utf-8"))
    by_sec = {f"{it['sheet']}!{it['cell']}": it for it in adoc_sec["items"]}
    assert by_sec["Model - BABA!B2"]["verdict"] == "MISSING_EVIDENCE"
    assert "无法唯一锁定" in by_sec["Model - BABA!B2"]["reason"]
    assert by_sec["Model - BABA!C3"]["verdict"] == "MISSING_EVIDENCE"
    assert by_sec["Model - BABA!C4"]["verdict"] == "MISSING_EVIDENCE"
    assert by_sec["Model - BABA!C5"]["verdict"] == "MATCH"
    assert by_sec["Model - BABA!C5"]["check_type"] == "derived_quarter_diff_sec"


@pytest.mark.asyncio
async def test_r3_6_audit_unions_value_edits_recalc_formula_changes_and_citation_covered_cells_on_same_sheet(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3 #6: On a single sheet with value edits + recalc-changed formula + note-column citation edits,
    all three sets are unioned into the audited coordinates while untouched cells remain excluded."""
    import zipfile as _zf
    from src.dalton.tools import model_audit_tools as mat

    monkeypatch.setenv("DALTON_PROFILE", "core")
    ws = tmp_path / "ws_r3_6"
    rdir_rel = "research/2026-12-03-baba"
    dump = ws / rdir_rel / "model_dump"
    dump.mkdir(parents=True, exist_ok=True)
    filings = ws / "data" / "filings"
    filings.mkdir(parents=True, exist_ok=True)
    (filings / "BABA_6K_2026-11-19_EX99_1.md").write_text(
        "# BABA Form 6-K EX-99.1 (Filed 2026-11-19, RMB million, US-GAAP)\n"
        "| Metric | 3Q25 | 2Q26 | 3Q26 |\n"
        "| Total Revenue | 236,503 | 247,795 | 250,000 |\n"
        "| Gross Profit | 90,000 | 95,000 | 98,000 |\n"
        "| Operating Income | 35,000 | 38,000 | 40,000 |\n"
        "| Net Income | 20,000 | 22,000 | 24,000 |\n",
        encoding="utf-8",
    )

    def _build_union_wb(path: Path, *, gp_2q26_cached: float) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        wb = openpyxl.Workbook()
        ws1 = wb.active
        ws1.title = "Model - BABA"
        ws1["A1"] = "(RMB mm) US-GAAP"
        ws1["B1"], ws1["C1"], ws1["D1"], ws1["E1"] = "3Q25", "2Q26", "3Q26", "Notes"
        # Row 2: Value edit ONLY at B2 (D2 untouched)
        ws1["A2"], ws1["B2"], ws1["C2"], ws1["D2"], ws1["E2"] = (
            "Total Revenue",
            236503.0,
            247795.0,
            250000.0,
            "< 6-K EX-99.1 filed 2026-11-19",
        )
        # Row 3: Formula cell at C3 changes after recalc (NOT in coord_map touched_cells!)
        ws1["A3"], ws1["B3"], ws1["C3"], ws1["D3"], ws1["E3"] = (
            "Gross Profit",
            90000.0,
            "=B3+5000",
            98000.0,
            "< 6-K EX-99.1 filed 2026-11-19",
        )
        # Row 4: ONLY note column E4 is in touched_cells -> covers B4, C4, D4!
        ws1["A4"], ws1["B4"], ws1["C4"], ws1["D4"], ws1["E4"] = (
            "Operating Income",
            35000.0,
            38000.0,
            40000.0,
            "< 6-K EX-99.1 filed 2026-11-19",
        )
        # Row 5: Completely untouched row -> must stay skipped!
        ws1["A5"], ws1["B5"], ws1["C5"], ws1["D5"], ws1["E5"] = (
            "Net Income",
            20000.0,
            22000.0,
            24000.0,
            "< 6-K EX-99.1 filed 2026-11-19",
        )
        wb.save(path)
        with _zf.ZipFile(path, "r") as zin:
            entries = {n: zin.read(n) for n in zin.namelist()}
        xml = entries["xl/worksheets/sheet1.xml"].decode("utf-8")
        xml = xml.replace("</f><v></v></c>", f"</f><v>{gp_2q26_cached}</v></c>")
        entries["xl/worksheets/sheet1.xml"] = xml.encode("utf-8")
        with _zf.ZipFile(path, "w", _zf.ZIP_DEFLATED) as zout:
            for n, b in entries.items():
                zout.writestr(n, b)

    base = ws / "model" / "BABA-model-v01.xlsx"
    cand = ws / "model" / "BABA-model-v02.xlsx"
    _build_union_wb(base, gp_2q26_cached=91000.0)
    _build_union_wb(cand, gp_2q26_cached=95000.0)

    (dump / "coord_map.json").write_text(
        json.dumps(
            {
                "baseline_path": "model/BABA-model-v01.xlsx",
                # Value edit B2 + note-column edit E4 (while C3 is recalc-changed formula!)
                "touched_cells": {"Model - BABA": ["B2", "E4"]},
            }
        ),
        encoding="utf-8",
    )

    res = await mat.run_check_model_numbers(
        model_path="model/BABA-model-v02.xlsx",
        ticker="BABA",
        research_dir=rdir_rel,
        backend=_make_backend_autospec(ws),
        mode="update",
        sec_facts=[],
        provenance_records={},
    )
    assert res["ok"] is True
    adoc = json.loads((dump / "model-audit.json").read_text(encoding="utf-8"))
    audited_cells = {it["cell"]: it["verdict"] for it in adoc["items"]}
    # Union of value edit (B2), recalc-changed formula (C3), and note-column covered row (B4, C4, D4)!
    assert audited_cells == {
        "B2": "MATCH",
        "C3": "MATCH",
        "B4": "MATCH",
        "C4": "MATCH",
        "D4": "MATCH",
    }

