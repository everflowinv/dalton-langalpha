"""Coverage step 2: the daily tracker reads the house model beside consensus.

The packet carries ``house_model`` (the ``model_status.py`` output) and a
「本方模型」 section next to the consensus and back-out sections. The last test
times the driver-only edit sequence the skill text describes, on a fixture model.
"""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import shutil
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import openpyxl
import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SKILLS = REPO_ROOT / "plugins" / "dalton" / "skills"
TRACKER_SCRIPTS = SKILLS / "dalton-bullbear-tracker" / "scripts"
MODEL_SCRIPTS = SKILLS / "dalton-model" / "scripts"
REGRESSION = REPO_ROOT / "tests" / "unit" / "dalton" / "fixtures" / "bullbear_regression"
FIXTURE_XLSX = REPO_ROOT / "tests" / "fixtures" / "dalton" / "china_ecommerce_baseline_fixture.xlsx"


def _load_collect() -> Any:
    name = "bullbear_tracker_collect_house_model_test"
    spec = importlib.util.spec_from_file_location(name, TRACKER_SCRIPTS / "collect.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


collect_mod = _load_collect()


def _write_json(path: Path, doc: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")


def _model_workspace(ws: Path) -> Path:
    model = ws / "model" / "ABC-model-v02.xlsx"
    model.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    wb.active.title = "Model"
    wb.active["A1"] = "Diluted EPS"
    wb.save(model)
    _write_json(
        ws / "data" / "models.json",
        {
            "schema_version": 1,
            "current": "v02",
            "versions": [
                {
                    "id": "v02",
                    "path": "model/ABC-model-v02.xlsx",
                    "created_at": "2026-11-05T10:00:00+00:00",
                    "reason": "季度更新",
                    "recalculated": True,
                    "actuals_through": {"period": "3Q26", "period_end": "2026-09-30", "source": "manual"},
                    "key_outputs": [
                        {"name": "Diluted EPS", "cell": "Model!F40", "value": 7.1, "unit": "per_share",
                         "period": "FY2027", "kind": "output", "basis": "Non-GAAP"},
                        {"name": "云收入增速", "cell": "Model!F25", "value": 0.18, "unit": "pct",
                         "period": "FY2027", "kind": "driver"},
                    ],
                }
            ],
        },
    )
    return ws


def _packet_with(house: dict[str, Any]) -> dict[str, Any]:
    packet = json.loads((REGRESSION / "MSFT.packet.json").read_text(encoding="utf-8"))
    packet["house_model"] = house
    return packet


def test_packet_lists_consensus_and_house_model_with_sources(tmp_path: Path) -> None:
    status = collect_mod.house_model_status(_model_workspace(tmp_path / "ws"))
    assert status["has_model"] is True
    assert status["version"] == "v02"
    assert "workspace_dir" not in status
    assert [k["name"] for k in status["house"]] == ["Diluted EPS"]
    assert [k["name"] for k in status["drivers"]] == ["云收入增速"]

    md = collect_mod.render_packet_md(_packet_with(status))
    consensus_at = md.index("\n## 一致预期\n")
    backout_at = md.index("\n## 隐含费用（一致预期倒推）\n")
    house_at = md.index("\n## 本方模型\n")
    assert consensus_at < backout_at < house_at
    house_section = md[house_at:md.index("\n## 内部库\n")]
    assert "本方模型 v02（实际值到 3Q26，11-05 登记）" in house_section
    assert "- FY2027 Diluted EPS：7.1 per_share" in house_section
    assert "- FY2027 云收入增速：0.18 pct" in house_section


def test_packet_without_model_says_numbers_come_from_consensus(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    status = collect_mod.house_model_status(ws)
    assert status["has_model"] is False
    md = collect_mod.render_packet_md(_packet_with(status))
    house_section = md[md.index("\n## 本方模型\n"):md.index("\n## 内部库\n")]
    assert "本方模型：尚未建立，本节数字来自一致预期" in house_section
    # The consensus sections are unchanged by the missing model.
    assert "\n## 一致预期\n" in md
    assert "修正差值" in md


def _assert_no_outside_paths(status: dict[str, Any], *forbidden: str) -> None:
    """Neither packet.json nor packet.md may carry the workspace root or a path outside it."""
    packet = _packet_with(status)
    texts = (json.dumps(packet["house_model"], ensure_ascii=False), collect_mod.render_packet_md(packet))
    for text in texts:
        for bad in forbidden:
            assert bad not in text


def test_unreadable_model_status_script_still_yields_a_packet_section(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret_dir = tmp_path / "outside-secret"
    monkeypatch.setattr(collect_mod, "MODEL_STATUS_PATH", secret_dir / "model_status.py")
    monkeypatch.delitem(sys.modules, "dalton_model_status_for_bullbear_tracker", raising=False)
    ws = tmp_path / "ws"
    ws.mkdir()
    status = collect_mod.house_model_status(ws)
    assert status["has_model"] is False
    assert status["hints"] == [
        "读取模型状态时出错（FileNotFoundError）：本次按没有模型处理，数字来源写一致预期。"
    ]
    md = collect_mod.render_packet_md(_packet_with(status))
    assert "本方模型：尚未建立，本节数字来自一致预期" in md
    _assert_no_outside_paths(status, str(tmp_path), "outside-secret")


def test_packet_keeps_only_workspace_relative_paths(tmp_path: Path) -> None:
    ws = _model_workspace(tmp_path / "ws")
    model = ws / "model" / "ABC-model-v02.xlsx"
    sha = hashlib.sha256(model.read_bytes()).hexdigest()
    diff_dir = ws / "research" / "2026-11-27-fix-ABC" / "model_dump"
    # Written in another workspace root (e.g. the sandbox), plus a source outside any workspace.
    _write_json(diff_dir / "consensus-diff.json", {
        "model_sha256": sha,
        "model_path": "/home/other-root/model/ABC-model-v02.xlsx",
        "consensus_source": "/home/other-root/data/consensus/2026-11-27_0900_items.json",
        "generated_at": "2026-11-27T10:00:00+00:00",
        "items": [],
    })
    status = collect_mod.house_model_status(ws)
    report = status["vs_consensus"]
    assert report["report"] == "research/2026-11-27-fix-ABC/model_dump/consensus-diff.json"
    assert report["model_path"] == "model/ABC-model-v02.xlsx"
    assert report["consensus_source"] == "data/consensus/2026-11-27_0900_items.json"
    assert "workspace_dir" not in status
    _assert_no_outside_paths(status, str(tmp_path), "other-root")

    # A source outside the workspace is dropped; one inside this workspace becomes relative.
    _write_json(diff_dir / "consensus-diff.json", {
        "model_sha256": sha,
        "model_path": str(model),
        "consensus_source": "/etc/private/consensus.json",
        "generated_at": "2026-11-27T10:00:00+00:00",
        "items": [],
    })
    status = collect_mod.house_model_status(ws)
    assert status["vs_consensus"]["model_path"] == "model/ABC-model-v02.xlsx"
    assert "consensus_source" not in status["vs_consensus"]
    _assert_no_outside_paths(status, str(tmp_path), "/etc/private")


def test_missing_model_file_hint_names_a_relative_path(tmp_path: Path) -> None:
    ws = _model_workspace(tmp_path / "ws")
    (ws / "model" / "ABC-model-v02.xlsx").unlink()
    status = collect_mod.house_model_status(ws)
    assert status["has_model"] is False
    assert any("file not found: model/ABC-model-v02.xlsx" in h for h in status["hints"]), status["hints"]
    _assert_no_outside_paths(status, str(tmp_path))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("详见/Users/alice/x.xlsx", "详见（路径已省略）"),
        ("file not found: /Users/alice/My Models/x v2.xlsx", "file not found: （路径已省略）"),
        ("打不开 /tmp/a b/x.json 无法读取", "打不开 （路径已省略） 无法读取"),
        ("research/2026-11-27-fix-ABC/data/x.json", "research/2026-11-27-fix-ABC/data/x.json"),
        ("Non-GAAP/GAAP 本方/一致预期 1/2", "Non-GAAP/GAAP 本方/一致预期 1/2"),
    ],
)
def test_outside_paths_are_omitted_whatever_precedes_them(text: str, expected: str) -> None:
    assert collect_mod._relative_text(text, ["/ws/root"]) == expected
    assert collect_mod._relative_text("见/ws/root/model/a b.xlsx", ["/ws/root"]) == "见model/a b.xlsx"


def test_outside_path_in_registered_text_never_reaches_the_packet(tmp_path: Path) -> None:
    ws = _model_workspace(tmp_path / "ws")
    registry = json.loads((ws / "data" / "models.json").read_text(encoding="utf-8"))
    registry["versions"][0]["key_outputs"][0]["name"] = "EPS（详见/Users/alice/Shared Models/x.xlsx）"
    _write_json(ws / "data" / "models.json", registry)
    status = collect_mod.house_model_status(ws)
    assert status["house"][0]["name"] == "EPS（详见（路径已省略））"
    _assert_no_outside_paths(status, str(tmp_path), "/Users/alice", "Shared Models")


def test_invalid_models_json_hint_names_only_the_error_type(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / "data").mkdir(parents=True)
    (ws / "data" / "models.json").write_text("{not json", encoding="utf-8")
    status = collect_mod.house_model_status(ws)
    assert status["has_model"] is False
    assert status["hints"] == [
        "模型登记 data/models.json 无法解析（JSONDecodeError）：本次按没有模型处理，数字来源写一致预期。"
    ]
    _assert_no_outside_paths(status, str(tmp_path))


# ---------------------------------------------------------------------------
# Driver-only edit (「定点修改」) on a fixture model: full order, timed 3 times.
# ---------------------------------------------------------------------------

_CONSENSUS_ITEMS = {
    "source_type": "Market Consensus",
    "as_of_date": "2026-11-27",
    "basis": {
        "fiscal_year_end_month": 12,
        "currency": "RMB",
        "unit": "RMB MM",
        "accounting_basis": "GAAP",
        "share_basis": "ordinary",
        "reflects_latest_earnings": True,
    },
    "items": [
        {"period": "2026E", "metric": "Total Revenue", "consensus": 12000.0, "rationale": "Inline"},
    ],
}


def _cli(script: str, *args: str, cwd: Path) -> dict[str, Any]:
    proc = subprocess.run(
        [sys.executable, str(MODEL_SCRIPTS / script), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        timeout=600,
    )
    assert proc.returncode == 0, f"{script} {args[:1]} failed:\n{proc.stdout[-2000:]}\n{proc.stderr[-2000:]}"
    out = proc.stdout.strip()
    try:
        return json.loads(out) if out else {}
    except ValueError:
        return {"stdout": out}


def _fixpoint_round(ws: Path, *, skip_recalc: bool) -> float:
    """One driver-only edit: next path → fingerprint → apply (2 driver cells) → diff → check --manual."""
    ticker = "JD"
    base_rel = "model/China_Ecommerce_v01.xlsx"
    rdir_rel = "research/2026-11-27-fix-JD"
    (ws / "model").mkdir(parents=True)
    (ws / rdir_rel / "model_dump").mkdir(parents=True)
    shutil.copyfile(FIXTURE_XLSX, ws / base_rel)
    _write_json(ws / "data" / "consensus" / "2026-11-27_0900_items.json", _CONSENSUS_ITEMS)
    plan = {
        "cell_edits": [
            {"sheet": "Model - JD", "cell": "I25", "value": 0.09},
            {"sheet": "Model - JD", "cell": "I26", "value": 0.075},
        ],
        "changelog_entry": {
            "version": "v02",
            "date": "2026-11-27",
            "baseline": "China_Ecommerce_v01.xlsx",
            "summary": "定点修改：零售与物流 2028E 增速",
        },
    }
    _write_json(ws / rdir_rel / "model_dump" / "fix_plan.json", plan)
    fp = f"{rdir_rel}/model_dump/{ticker}-fingerprint.json"
    coord = f"{rdir_rel}/model_dump/coord_map.json"

    started = time.perf_counter()
    nxt = _cli("model_edit.py", "next-path", "--workspace-dir", ".", "--ticker", ticker,
               "--baseline", base_rel, cwd=ws)
    new_path = str(nxt.get("next_path") or "")
    assert new_path, nxt
    _cli("model_fingerprint.py", base_rel, "--ticker", ticker, "--out", fp, cwd=ws)
    apply_args = [
        "apply", "--baseline", base_rel, "--ticker", ticker,
        "--plan", f"{rdir_rel}/model_dump/fix_plan.json", "--out", new_path,
        "--workspace-dir", ".", "--fingerprint", fp, "--coord-map-out", coord, "--mode", "update",
    ]
    applied = _cli("model_edit.py", *apply_args, *(["--skip-recalc"] if skip_recalc else []), cwd=ws)
    _cli("model_consensus.py", "diff", "--model", new_path, "--ticker", ticker, "--research-dir", rdir_rel,
         "--consensus", "data/consensus/2026-11-27_0900_items.json", cwd=ws)
    checked = _cli("model_check.py", "check", "--workspace", ".", "--ticker", ticker, "--research-dir", rdir_rel,
         "--candidate", new_path, "--baseline", base_rel, "--fingerprint", fp, "--coord-map", coord,
         "--workflow", "company-model", "--mode", "update", "--fix-round", "0", "--manual", cwd=ws)
    elapsed = time.perf_counter() - started

    # The skill registers when recalc and check are usable; the fixture also yields a comparable diff.
    if not skip_recalc:
        assert applied.get("recalc_status") == "success", applied
    diff_doc = json.loads((ws / rdir_rel / "model_dump" / "consensus-diff.json").read_text(encoding="utf-8"))
    assert diff_doc.get("empty_reason") != "not_run"
    assert checked.get("final_status") not in (None, "failed_unusable"), checked

    # The registration step is knowledge_update(doc="models"); here the registry is written directly.
    rel_new = Path(new_path)
    rel_new = rel_new.relative_to(ws) if rel_new.is_absolute() else rel_new
    wb = openpyxl.load_workbook(ws / rel_new)
    try:
        assert wb["Model - JD"]["I25"].value == 0.09
        assert wb["Model - JD"]["I26"].value == 0.075
    finally:
        wb.close()
    base_version = {"id": "v01", "path": base_rel, "created_at": "2026-11-01T00:00:00+00:00",
                    "reason": "初版", "recalculated": True}
    new_version = copy.deepcopy(base_version) | {
        "id": "v02", "path": rel_new.as_posix(), "created_at": "2026-11-27T10:00:00+00:00",
        "reason": "定点修改",
    }
    _write_json(ws / "data" / "models.json",
                {"schema_version": 1, "current": "v02", "versions": [base_version, new_version]})
    status = collect_mod.house_model_status(ws)
    assert status["has_model"] is True and status["version"] == "v02"
    assert isinstance(status["vs_consensus"], dict), status["hints"]
    return elapsed


def test_driver_only_edit_full_order_is_timed_on_fixture_model(tmp_path: Path) -> None:
    skip_recalc = shutil.which("soffice") is None
    timings = [_fixpoint_round(tmp_path / f"ws{i}", skip_recalc=skip_recalc) for i in range(3)]
    median = statistics.median(timings)
    print(
        "FIXPOINT_TIMING "
        + json.dumps({"runs_s": [round(t, 2) for t in timings], "median_s": round(median, 2),
                      "recalc": "skipped (no soffice)" if skip_recalc else "libreoffice"})
    )
    # The design keeps the in-run edit only if the median stays within 8 minutes.
    assert median < 480
