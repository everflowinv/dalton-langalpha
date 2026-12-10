"""``dalton-model/scripts/model_status.py``: the read-only entry point for house-model numbers."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import openpyxl
import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DIR = REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-model" / "scripts"


def _load() -> Any:
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    spec = importlib.util.spec_from_file_location(
        "model_status_under_test", SCRIPTS_DIR / "model_status.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    prev = sys.dont_write_bytecode
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = prev  # the script sets it for its own process only
    return mod


ms = _load()


def _write_json(path: Path, doc: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")


def _write_model(ws: Path, rel: str = "model/ABC-model-v02.xlsx") -> None:
    target = ws / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    wb.active.title = "Model"
    wb.active["A1"] = "Total Revenue"
    wb.save(target)


def _version(**extra: Any) -> dict[str, Any]:
    created = (datetime.now(UTC) - timedelta(days=10)).isoformat()
    return {
        "id": "v02",
        "path": "model/ABC-model-v02.xlsx",
        "created_at": created,
        "reason": "季度更新",
        "recalculated": True,
        **extra,
    }


def _registry(ws: Path, version: dict[str, Any]) -> None:
    _write_json(
        ws / "data" / "models.json",
        {"schema_version": 1, "current": version["id"], "versions": [version]},
    )


def _run(ws: Path, *args: str, capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    assert ms.main(["--workspace-dir", str(ws), *args]) == 0
    return json.loads(capsys.readouterr().out)


def _tree(ws: Path) -> dict[str, float]:
    return {str(p.relative_to(ws)): p.stat().st_mtime for p in ws.rglob("*")}


def _diff_report(
    ws: Path, *, sha: str, consensus: str, generated: str, items: list[dict[str, Any]]
) -> None:
    _write_json(
        ws
        / "research"
        / f"{generated[:10]}-model-ABC"
        / "model_dump"
        / "consensus-diff.json",
        {
            "schema_version": 1,
            "status": "ok",
            "model_path": "/sandbox/ws/model/ABC-model-v02.xlsx",
            "model_sha256": sha,
            "consensus_source": consensus,
            "as_of_date": generated[:10],
            "generated_at": generated,
            "items": items,
        },
    )


def _sha(ws: Path) -> str:
    return hashlib.sha256(
        (ws / "model" / "ABC-model-v02.xlsx").read_bytes()
    ).hexdigest()


def test_no_model_exits_normally_with_hint(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = _run(tmp_path, capsys=capsys)
    assert out["has_model"] is False
    assert out["lagging"] == "unknown"
    assert out["house"] == [] and out["vs_consensus"] == "unknown"
    assert any("尚未建立" in h for h in out["hints"])

    assert ms.main(["--workspace-dir", str(tmp_path), "--md"]) == 0
    assert "本方模型：尚未建立，本节数字来自一致预期" in capsys.readouterr().out


def test_model_without_new_fields(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_model(tmp_path)
    _registry(
        tmp_path,
        _version(
            key_outputs=[
                {
                    "name": "DCF 基准每股价值",
                    "cell": "DCF!G18",
                    "value": 675.5,
                    "unit": "USD",
                    "period": "FY2027",
                }
            ]
        ),
    )
    out = _run(tmp_path, "--latest-disclosed", "3Q26", capsys=capsys)
    assert out["has_model"] is True
    assert out["version"] == "v02" and out["path"] == "model/ABC-model-v02.xlsx"
    assert out["age_days"] == 10
    assert out["actuals_through"] is None
    assert out["lagging"] == "unknown"
    assert out["house"][0]["name"] == "DCF 基准每股价值" and out["drivers"] == []
    assert out["vs_consensus"] == "unknown"
    assert any("actuals_through" in h for h in out["hints"])
    assert any("model_consensus.py diff" in h for h in out["hints"])


def test_lagging_only_from_an_explicit_latest_disclosed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_model(tmp_path)
    _registry(
        tmp_path,
        _version(
            actuals_through={
                "period": "FY2026Q2",
                "period_end": "2026-06-30",
                "source": "autofill",
            }
        ),
    )

    out = _run(tmp_path, "--latest-disclosed", "3Q26", capsys=capsys)
    assert out["lagging"] is True
    assert out["latest_disclosed"] == {"period": "3Q26", "source": "argument"}
    assert any("2Q26" in h and "3Q26" in h for h in out["hints"])
    assert (
        ms.main(
            ["--workspace-dir", str(tmp_path), "--latest-disclosed", "3Q26", "--md"]
        )
        == 0
    )
    assert "实际值到 2Q26，3Q26 实际值待更新" in capsys.readouterr().out

    out = _run(tmp_path, "--latest-disclosed", "2Q26", capsys=capsys)
    assert out["lagging"] is False

    # A consensus file's earliest forecast quarter is no evidence of what has been disclosed.
    _write_json(
        tmp_path / "data" / "consensus" / "2026-11-20_0900_items.json",
        {"items": [{"period": "4Q26E", "metric": "Total Revenue", "consensus": 1}]},
    )
    out = _run(tmp_path, capsys=capsys)
    assert out["lagging"] == "unknown" and out["latest_disclosed"] is None


def test_corrupt_registry_and_corrupt_workbook(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "models.json").write_text("{not json", encoding="utf-8")
    out = _run(tmp_path, capsys=capsys)
    assert out["has_model"] is False
    assert any("无法解析" in h for h in out["hints"])

    _registry(tmp_path, _version())
    (tmp_path / "model").mkdir()
    (tmp_path / "model" / "ABC-model-v02.xlsx").write_bytes(b"not a workbook")
    out = _run(tmp_path, capsys=capsys)
    assert out["has_model"] is False
    assert out["version"] == "v02"
    assert any("无法读取" in h for h in out["hints"])


def test_malformed_list_fields_degrade_with_hints(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_model(tmp_path)
    _registry(tmp_path, _version(key_outputs=1, shared_inputs=1))
    out = _run(tmp_path, capsys=capsys)
    assert out["has_model"] is True
    assert out["house"] == [] and out["shared_inputs"] == []
    assert any("key_outputs 不是列表" in h for h in out["hints"])
    assert any("shared_inputs 不是列表" in h for h in out["hints"])


def test_key_outputs_keep_shared_id_and_shared_inputs_pass_through(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_model(tmp_path)
    shared = {
        "name": "被投公司股权总价值",
        "ref": {"doc_key": "models", "entry_id": "equity_value"},
        "adopted": True,
    }
    _registry(
        tmp_path,
        _version(
            key_outputs=[
                {
                    "name": "Total Revenue",
                    "cell": "Model!F10",
                    "value": 120.0,
                    "unit": "USD_bn",
                    "period": "FY2027",
                    "kind": "output",
                    "basis": "GAAP",
                    "shared_id": "total_revenue_fy2027",
                },
                {
                    "name": "云收入增速",
                    "cell": "Model!F12",
                    "value": 0.25,
                    "unit": "pct",
                    "period": "FY2027",
                    "kind": "driver",
                    "shared_id": "cloud_growth_fy2027",
                },
            ],
            shared_inputs=[shared],
        ),
    )
    out = _run(tmp_path, capsys=capsys)
    assert (
        out["house"][0]["shared_id"] == "total_revenue_fy2027"
        and out["house"][0]["basis"] == "GAAP"
    )
    assert [(d["name"], d["shared_id"]) for d in out["drivers"]] == [
        ("云收入增速", "cloud_growth_fy2027")
    ]
    assert out["shared_inputs"] == [shared]
    assert any("引用 1 个共用假设" in h and "model_shared.py" in h for h in out["hints"])


def test_shared_summary_hint_counts_pending_and_off_pairs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ws_aaa = "11111111-0000-4000-8000-000000000001"
    ws_bbb = "22222222-0000-4000-8000-000000000002"
    _write_model(tmp_path)
    _registry(
        tmp_path,
        _version(
            shared_inputs=[
                {
                    "name": "AAA 供给",
                    "ref": {
                        "workspace_id": ws_aaa,
                        "doc_key": "models",
                        "version_no": 1,
                        "entry_id": "supply_fy2027",
                        "relation": "assumes",
                    },
                    "own_value": 100.0,
                    "pair_id": "pair_off",
                    "side": "a",
                },
                {
                    "name": "BBB 采购",
                    "ref": {
                        "workspace_id": ws_bbb,
                        "doc_key": "models",
                        "version_no": 1,
                        "entry_id": "demand_fy2027",
                        "relation": "assumes",
                    },
                    "own_value": 120.0,
                    "pair_id": "pair_off",
                    "side": "b",
                },
                {
                    "name": "AAA 股权价值",
                    "ref": {
                        "workspace_id": ws_aaa,
                        "doc_key": "models",
                        "version_no": 1,
                        "entry_id": "equity_value",
                        "relation": "derived_from",
                    },
                    "own_value": 50.0,
                },
            ]
        ),
    )
    _write_json(
        tmp_path / "data" / "agenda.json",
        {
            "schema_version": 2,
            "open_questions": [
                {
                    "id": "Q-001",
                    "question": "【模型】共用假设待复核：AAA 股权价值已更新到 v02",
                    "origin": "model",
                    "status": "open",
                    "source_ref": {
                        "workspace_id": ws_aaa,
                        "doc_key": "models",
                        "version_no": 2,
                        "entry_id": "equity_value",
                        "relation": "derived_from",
                    },
                }
            ],
        },
    )
    out = _run(tmp_path, capsys=capsys)
    assert any(
        "本模型引用 3 个共用假设，其中 1 条待复核；1 个对账对里 1 个对不上" in h
        and "model_shared.py" in h
        for h in out["hints"]
    )


def test_vs_consensus_carries_the_matching_diff_report(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_model(tmp_path)
    _registry(tmp_path, _version(actuals_through={"period": "3Q26"}))
    cons = "data/consensus/2026-12-01_0900_items.json"
    rows = [
        {
            "period": "FY2027E",
            "metric": "Total Revenue",
            "house": 120.0,
            "consensus": 110.0,
            "diff_pct": 0.0909,
            "threshold": "±5.0%",
            "exceeds_threshold": True,
            "status": "ok",
            "source_type": "市场一致预期",
            "rationale": "业绩会刚上调指引，一致预期仍在滞后更新",
            "missing_rationale": False,
        },
        {
            "period": "FY2027E",
            "metric": "Operating Margin",
            "diff_bp": 100.0,
            "comparison_mode": "bp",
            "threshold": "±150bp (near breakeven)",
            "exceeds_threshold": False,
            "status": "ok",
            "source_type": "个别卖方（某机构 11-30）",
            "rationale": "",
        },
    ]
    _diff_report(
        tmp_path,
        sha=_sha(tmp_path),
        consensus=f"/sandbox/ws/{cons}",
        generated="2026-12-01T10:00:00+00:00",
        items=rows,
    )
    # An older report for another model file is ignored.
    _diff_report(
        tmp_path,
        sha="0" * 64,
        consensus=f"/sandbox/ws/{cons}",
        generated="2026-12-05T10:00:00+00:00",
        items=[],
    )

    before = _tree(tmp_path)
    out = _run(tmp_path, "--latest-disclosed", "3Q26", capsys=capsys)
    assert _tree(tmp_path) == before  # read-only

    report = out["vs_consensus"]
    assert (
        report["report"]
        == "research/2026-12-01-model-ABC/model_dump/consensus-diff.json"
    )
    assert report["status"] == "ok" and report["as_of_date"] == "2026-12-01"
    rev, margin = report["items"]
    assert rev["exceeds_threshold"] is True and rev["rationale"].startswith(
        "业绩会刚上调指引"
    )
    assert margin["threshold"] == "±150bp (near breakeven)" and margin[
        "source_type"
    ].startswith("个别卖方")
    assert any(
        "FY2027E Total Revenue" in h and "市场一致预期" in h and "已登记理由" in h
        for h in out["hints"]
    )

    # The named comparison file must be the one the report was made from.
    out = _run(tmp_path, "--consensus", cons, capsys=capsys)
    assert out["vs_consensus"]["report"].startswith("research/2026-12-01")
    out = _run(
        tmp_path,
        "--consensus",
        "data/consensus/2026-12-08_0900_items.json",
        capsys=capsys,
    )
    assert out["vs_consensus"] == "unknown"
    assert any("model_consensus.py diff" in h for h in out["hints"])

    # The model file changed in place after the report: the report no longer applies.
    wb = openpyxl.load_workbook(tmp_path / "model" / "ABC-model-v02.xlsx")
    wb.active["A2"] = "changed"
    wb.save(tmp_path / "model" / "ABC-model-v02.xlsx")
    out = _run(tmp_path, capsys=capsys)
    assert out["vs_consensus"] == "unknown"


def test_consensus_match_uses_the_resolved_path_not_a_suffix(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_model(tmp_path)
    _registry(tmp_path, _version(actuals_through={"period": "3Q26"}))
    cons = "data/consensus/2026-12-01_0900_items.json"
    # Same relative suffix, but under another workspace's root.
    _diff_report(
        tmp_path,
        sha=_sha(tmp_path),
        consensus=f"/other/ws/{cons}",
        generated="2026-12-01T10:00:00+00:00",
        items=[],
    )
    out = _run(tmp_path, "--consensus", cons, capsys=capsys)
    assert out["vs_consensus"] == "unknown"

    # The same file named by a relative path in the report, or absolutely on the command line.
    _diff_report(
        tmp_path,
        sha=_sha(tmp_path),
        consensus=cons,
        generated="2026-12-02T10:00:00+00:00",
        items=[],
    )
    out = _run(tmp_path, "--consensus", str(tmp_path / cons), capsys=capsys)
    assert out["vs_consensus"]["report"].startswith("research/2026-12-02")


def test_not_run_report_is_skipped_and_diagnostics_are_kept(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_model(tmp_path)
    _registry(tmp_path, _version(actuals_through={"period": "3Q26"}))
    cons = "data/consensus/2026-12-01_0900_items.json"
    row = {
        "period": "FY2027E",
        "metric": "Total Revenue",
        "status": "missing_evidence",
        "basis_warnings": ["currency mismatch: model='USD' vs consensus='CNY'"],
    }
    _diff_report(
        tmp_path,
        sha=_sha(tmp_path),
        consensus=f"/sandbox/ws/{cons}",
        generated="2026-12-01T10:00:00+00:00",
        items=[row],
    )
    # A newer report written while the comparison file was missing.
    not_run = tmp_path / "research" / "2026-12-05-model-ABC" / "model_dump" / "consensus-diff.json"
    _write_json(
        not_run,
        {
            "schema_version": 1,
            "status": "missing_evidence",
            "empty_reason": "not_run",
            "model_path": "/sandbox/ws/model/ABC-model-v02.xlsx",
            "model_sha256": _sha(tmp_path),
            "consensus_source": f"/sandbox/ws/{cons}",
            "generated_at": "2026-12-05T10:00:00+00:00",
            "items": [],
        },
    )
    out = _run(tmp_path, capsys=capsys)
    report = out["vs_consensus"]
    assert report["report"].startswith("research/2026-12-01")
    assert report["items"][0]["basis_warnings"] == row["basis_warnings"]
    assert report["model_path"] == "/sandbox/ws/model/ABC-model-v02.xlsx"

    # Only the not_run report left: no report, with the command to run.
    (tmp_path / "research" / "2026-12-01-model-ABC" / "model_dump" / "consensus-diff.json").unlink()
    out = _run(tmp_path, capsys=capsys)
    assert out["vs_consensus"] == "unknown"
    assert any("model_consensus.py diff" in h for h in out["hints"])

    # A ran-but-empty report is carried with its empty_reason.
    _write_json(
        not_run,
        {
            "status": "missing_evidence",
            "empty_reason": "source_empty",
            "model_path": "/sandbox/ws/model/ABC-model-v02.xlsx",
            "model_sha256": _sha(tmp_path),
            "consensus_source": f"/sandbox/ws/{cons}",
            "generated_at": "2026-12-05T10:00:00+00:00",
            "items": [],
        },
    )
    out = _run(tmp_path, capsys=capsys)
    assert out["vs_consensus"]["empty_reason"] == "source_empty"


def test_model_todos_from_agenda(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def q(
        qid: str, text: str, status: str = "open", origin: str = "analyst"
    ) -> dict[str, Any]:
        return {
            "id": qid,
            "question": text,
            "status": status,
            "origin": origin,
            "urgency": "this_week",
        }

    _write_json(
        tmp_path / "data" / "agenda.json",
        {
            "schema_version": 2,
            "open_questions": [
                q("Q-001", "【模型】3Q26 实际值待更新"),
                q("Q-002", "共用假设待复核", origin="model"),
                q("Q-003", "【模型】已处理", status="resolved"),
                q("Q-004", "管理层怎么看价格战"),
            ],
        },
    )
    out = _run(tmp_path, capsys=capsys)
    assert [t["id"] for t in out["todos"]] == ["Q-001", "Q-002"]
    assert any("2 条模型待办" in h for h in out["hints"])


def test_parse_period_accepts_calendar_quarter_labels() -> None:
    """The earnings calendar writes `Q3 2026` / `FQ3 2026`; they read as fiscal 3Q26."""
    assert ms.parse_period("Q3 2026") == (2026, 3, False)
    assert ms.parse_period("FQ3 2026") == (2026, 3, False)
    assert ms.parse_period("FY26Q3") == ms.parse_period("3Q26")


@pytest.mark.parametrize("all_caps", [False, True], ids=["core", "all-capabilities"])
def test_lagging_fixture_sends_the_weekly_review_to_the_update_branch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], all_caps: bool
) -> None:
    """The weekly review runs ``dalton-thesis-delta``: with ``lagging=true`` it skips the
    short-circuit, takes the material-change branch and updates the model first."""
    from src.dalton.capabilities import CapabilityId
    from src.dalton.content_assembly import assemble_markdown_text

    _write_model(tmp_path)
    _registry(
        tmp_path,
        _version(actuals_through={"period": "FY2026Q2", "period_end": "2026-06-30"}),
    )
    out = _run(tmp_path, "--latest-disclosed", "3Q26", capsys=capsys)
    assert out["lagging"] is True

    skills = REPO_ROOT / "plugins" / "dalton" / "skills"
    caps = frozenset(CapabilityId) if all_caps else frozenset()
    text = assemble_markdown_text(
        (skills / "dalton-thesis-delta" / "SKILL.md").read_text(encoding="utf-8"), capabilities=caps
    )
    rule_ref = "`.agents/skills/dalton-model/SKILL.md`「运行开头看模型是否落后」"
    step1 = text.index("### 第 1 步")
    step2 = text.index("### 第 2 步")
    branch_a = text.index("#### 分支 A")
    branch_b = text.index("#### 分支 B")
    check = text.index("**先看本方模型**", step1)
    assert check < step2
    assert rule_ref in text[check:step2]
    assert "material=yes" in text[check:step2] and "跳过下面的快速短路" in text[check:step2]
    first_item = text[branch_a:branch_b].split("\n")[1]
    assert first_item.startswith("0. **模型落后时先更新模型**") and rule_ref in first_item
    assert "dalton-model" in text.split("---", 2)[1]  # depends_on_skills keeps model_status.py installed

    # The rule it points to: a run with time to spare and write access updates, then registers.
    model_text = assemble_markdown_text(
        (skills / "dalton-model" / "SKILL.md").read_text(encoding="utf-8"), capabilities=caps
    )
    rule = model_text[model_text.index("### 运行开头看模型是否落后") : model_text.index("### 定点修改")]
    time_to_spare = next(line for line in rule.splitlines() if line.startswith("- 时间够、能写工作区"))
    assert '`mode="update"`' in time_to_spare
    assert "「三、收尾登记、完成核对与回复格式」第 1 条登记新版本" in time_to_spare
