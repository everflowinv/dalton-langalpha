"""``dalton-model/scripts/model_shared.py``: read-only shared-assumption & pair check.

Fixtures use two fictional companies (AAA, BBB) and one reconciliation workspace.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import openpyxl
import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DIR = REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-model" / "scripts"

WS_AAA = "11111111-0000-4000-8000-000000000001"
WS_BBB = "22222222-0000-4000-8000-000000000002"


def _load() -> Any:
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    spec = importlib.util.spec_from_file_location(
        "model_shared_under_test", SCRIPTS_DIR / "model_shared.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    prev = sys.dont_write_bytecode
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = prev
    return mod


msh = _load()


def _write_json(path: Path, doc: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")


def _write_workbook(
    ws: Path,
    rel: str = "model/recon-model-v01.xlsx",
    cells: dict[str, dict[str, Any]] | None = None,
) -> None:
    target = ws / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    first = True
    for sheet_name, mapping in (cells or {"Recon": {"A1": "Item"}}).items():
        sh = wb.active if first else wb.create_sheet(sheet_name)
        sh.title = sheet_name
        first = False
        for coord, val in mapping.items():
            sh[coord] = val
    wb.save(target)


def _registry(
    ws: Path,
    *,
    vid: str = "v1",
    path: str = "model/recon-model-v01.xlsx",
    key_outputs: list[dict[str, Any]] | None = None,
    shared_inputs: list[dict[str, Any]] | None = None,
) -> None:
    version: dict[str, Any] = {
        "id": vid,
        "path": path,
        "created_at": "2026-12-01T12:00:00Z",
        "reason": "reconciliation update",
    }
    if key_outputs is not None:
        version["key_outputs"] = key_outputs
    if shared_inputs is not None:
        version["shared_inputs"] = shared_inputs
    _write_json(
        ws / "data" / "models.json",
        {"schema_version": 1, "current": vid, "versions": [version]},
    )


def _ref(ws_id: str, entry_id: str, version_no: int = 3, relation: str = "assumes") -> dict[str, Any]:
    return {
        "workspace_id": ws_id,
        "doc_key": "models",
        "version_no": version_no,
        "entry_id": entry_id,
        "relation": relation,
    }


def _shared_input(
    *,
    name: str,
    ws_id: str,
    entry_id: str,
    own_value: float | None = 100.0,
    owner_label: str = "AAA v02",
    owner_value: float | None = None,
    unit: str = "USD_bn",
    period: str = "FY2027",
    cell: str | None = None,
    pair_id: str | None = None,
    side: str | None = None,
    tolerance: float | None = None,
    version_no: int = 3,
    adopted: bool = True,
    note: str | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "name": name,
        "ref": _ref(ws_id, entry_id, version_no=version_no),
        "owner_label": owner_label,
        "unit": unit,
        "period": period,
        "adopted": adopted,
    }
    if own_value is not None:
        item["own_value"] = own_value
    if owner_value is not None:
        item["owner_value"] = owner_value
    if cell is not None:
        item["cell"] = cell
    if pair_id is not None:
        item["pair_id"] = pair_id
    if side is not None:
        item["side"] = side
    if tolerance is not None:
        item["tolerance"] = tolerance
    if note is not None:
        item["note"] = note
    return item


def _run(ws: Path, *args: str, capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    assert msh.main(["--workspace", str(ws), *args]) == 0
    return json.loads(capsys.readouterr().out)


def _tree(ws: Path) -> dict[str, float]:
    return {str(p.relative_to(ws)): p.stat().st_mtime for p in ws.rglob("*")}


def test_reconciliation_workspace_tied_off_incomplete_stale_and_cell_check(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Two fictional companies (AAA, BBB) reconciled inside one workspace."""
    recon = tmp_path / "recon"
    _write_workbook(
        recon,
        cells={
            "Pair Sheet": {
                "B2": 100.0,
                "B3": 100.4,  # tied within default 0.5% tolerance
                "B5": 200.0,
                "B6": 215.0,  # off (diff 15 > 1.075)
                "B8": 55.0,  # mismatch vs registered own_value 50.0
                "B9": 50.0,
                "B11": None,  # empty cell -> cell_matches is None
            }
        },
    )
    _registry(
        recon,
        key_outputs=[
            {
                "name": "去重后合计",
                "cell": "Pair Sheet!D2",
                "value": 300.0,
                "unit": "USD_bn",
                "period": "FY2027",
                "basis": "Non-GAAP",
                "shared_id": "deduped_total_fy2027",
            },
            {
                "name": "内部辅助项",
                "cell": "Pair Sheet!D3",
                "value": 10.0,
            },
        ],
        shared_inputs=[
            # Pair 1: tied (2 items omitting side -> assigned a, b in order; 0.4 <= 0.502)
            _shared_input(
                name="AAA 对 BBB 供给收入",
                ws_id=WS_AAA,
                entry_id="supply_rev_bbb_fy2027",
                own_value=100.0,
                owner_label="AAA v02",
                cell="'Pair Sheet'!$B$2",
                pair_id="aaa_bbb_supply",
            ),
            _shared_input(
                name="BBB 向 AAA 采购成本",
                ws_id=WS_BBB,
                entry_id="supply_cost_aaa_fy2027",
                own_value=100.4,
                owner_label="BBB v04",
                cell="'Pair Sheet'!B3",
                pair_id="aaa_bbb_supply",
            ),
            # Pair 2: off (diff 15 > default 0.5% of 215 = 1.075)
            _shared_input(
                name="AAA 出租容量",
                ws_id=WS_AAA,
                entry_id="leased_out_fy2027",
                own_value=200.0,
                owner_label="AAA v02",
                cell="'Pair Sheet'!B5",
                pair_id="capacity_lease",
                side="a",
            ),
            _shared_input(
                name="BBB 租入容量",
                ws_id=WS_BBB,
                entry_id="leased_in_fy2027",
                own_value=215.0,
                owner_label="BBB v04",
                cell="'Pair Sheet'!B6",
                pair_id="capacity_lease",
                side="b",
            ),
            # Pair 3: stale (agenda has open re-review for AAA's equity_value) + cell mismatch on B8
            _shared_input(
                name="AAA 持股市值",
                ws_id=WS_AAA,
                entry_id="equity_stake_fy2027",
                own_value=50.0,
                owner_label="AAA v02",
                cell="'Pair Sheet'!B8",
                pair_id="cross_holding",
                side="a",
            ),
            _shared_input(
                name="BBB 对应股权价值",
                ws_id=WS_BBB,
                entry_id="equity_value_fy2027",
                own_value=50.0,
                owner_label="BBB v04",
                cell="'Pair Sheet'!B9",
                pair_id="cross_holding",
                side="b",
            ),
            # Pair 4: incomplete (missing side b) + empty cell B11
            _shared_input(
                name="AAA 预付款余额",
                ws_id=WS_AAA,
                entry_id="prepay_fy2027",
                own_value=30.0,
                owner_label="AAA v02",
                cell="'Pair Sheet'!B11",
                pair_id="prepayment_pair",
                side="a",
            ),
            # Ordinary shared input (no pair_id)
            _shared_input(
                name="行业基准增速",
                ws_id=WS_AAA,
                entry_id="sector_growth_fy2027",
                own_value=12.0,
                unit="pct",
                owner_label="AAA v02",
            ),
        ],
    )
    _write_json(
        recon / "data" / "agenda.json",
        {
            "schema_version": 2,
            "open_questions": [
                {
                    "id": "Q-001",
                    "question": "【模型】共用假设待复核：AAA 持股市值已更新到 v03",
                    "origin": "model",
                    "status": "open",
                    "source_ref": {
                        "workspace_id": WS_AAA,
                        "doc_key": "models",
                        "version_no": 4,
                        "entry_id": "equity_stake_fy2027",
                        "relation": "assumes",
                    },
                },
                {
                    "id": "Q-002",
                    "question": "【模型】已关闭的复核不应触发 stale",
                    "origin": "model",
                    "status": "resolved",
                    "source_ref": {
                        "workspace_id": WS_AAA,
                        "doc_key": "models",
                        "version_no": 3,
                        "entry_id": "supply_rev_bbb_fy2027",
                        "relation": "assumes",
                    },
                },
            ],
        },
    )

    before = _tree(recon)
    out = _run(recon, capsys=capsys)
    assert _tree(recon) == before  # read-only

    assert out["has_model"] is True
    assert out["version"] == "v1"
    assert "owners_latest" not in out

    # Only key_outputs with shared_id appear in owned[]
    assert [o["shared_id"] for o in out["owned"]] == ["deduped_total_fy2027"]
    assert out["owned"][0]["basis"] == "Non-GAAP"

    by_name = {i["name"]: i for i in out["inputs"]}
    assert by_name["AAA 对 BBB 供给收入"]["cell_value"] == 100.0
    assert by_name["AAA 对 BBB 供给收入"]["cell_matches"] is True
    assert by_name["AAA 对 BBB 供给收入"]["pending_review"] is False
    assert by_name["AAA 持股市值"]["cell_value"] == 55.0
    assert by_name["AAA 持股市值"]["cell_matches"] is False
    assert by_name["AAA 持股市值"]["pending_review"] is True
    assert by_name["AAA 预付款余额"]["cell_value"] is None
    assert by_name["AAA 预付款余额"]["cell_matches"] is None
    assert by_name["行业基准增速"]["cell_value"] is None
    assert by_name["行业基准增速"]["cell_matches"] is None

    pairs = {p["pair_id"]: p for p in out["pairs"]}
    assert list(pairs) == ["aaa_bbb_supply", "capacity_lease", "cross_holding", "prepayment_pair"]

    assert pairs["aaa_bbb_supply"]["status"] == "tied"
    assert pairs["aaa_bbb_supply"]["sum_a"] == pytest.approx(100.0)
    assert pairs["aaa_bbb_supply"]["sum_b"] == pytest.approx(100.4)
    assert pairs["aaa_bbb_supply"]["tolerance"] == pytest.approx(100.4 * 0.005)
    assert pairs["aaa_bbb_supply"]["tolerance_source"] == "default_0.5pct"

    assert pairs["capacity_lease"]["status"] == "off"
    assert pairs["capacity_lease"]["diff"] == pytest.approx(-15.0)
    assert pairs["capacity_lease"]["abs_diff"] == pytest.approx(15.0)

    assert pairs["cross_holding"]["status"] == "stale"
    assert pairs["cross_holding"]["has_pending_review"] is True
    assert pairs["cross_holding"]["diff"] == pytest.approx(0.0)

    assert pairs["prepayment_pair"]["status"] == "incomplete"
    assert pairs["prepayment_pair"]["sum_a"] == pytest.approx(30.0)
    assert pairs["prepayment_pair"]["sum_b"] is None

    hints = out["hints"]
    assert any("capacity_lease" in h and "对不上" in h for h in hints)
    assert any("cross_holding" in h and "stale" in h for h in hints)
    assert any("prepayment_pair" in h and "incomplete" in h for h in hints)
    assert any("不一致" in h and "'Pair Sheet'!B8" in h for h in hints)
    assert any("未读到缓存数值" in h and "'Pair Sheet'!B11" in h for h in hints)


def test_multi_item_side_sum_and_explicit_tolerance_max(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Three items on side a summed against one item on side b, plus explicit tolerance."""
    _write_workbook(tmp_path)
    _registry(
        tmp_path,
        shared_inputs=[
            # 3 items on side a: 40 + 35 + 25 = 100 vs side b: 100.3 (default tol = 0.5015 -> tied)
            _shared_input(
                name="供给方一", ws_id=WS_AAA, entry_id="sup_1", own_value=40.0,
                pair_id="total_supply_vs_demand", side="a",
            ),
            _shared_input(
                name="供给方二", ws_id=WS_AAA, entry_id="sup_2", own_value=35.0,
                pair_id="total_supply_vs_demand", side="a",
            ),
            _shared_input(
                name="供给方三", ws_id=WS_AAA, entry_id="sup_3", own_value=25.0,
                pair_id="total_supply_vs_demand", side="a",
            ),
            _shared_input(
                name="需求方合计", ws_id=WS_BBB, entry_id="dem_total", own_value=100.3,
                pair_id="total_supply_vs_demand", side="b",
            ),
            # Explicit tolerance takes the max across items in the pair (max(1.0, 3.0) = 3.0 -> tied)
            _shared_input(
                name="甲方口径", ws_id=WS_AAA, entry_id="m_a", own_value=100.0,
                pair_id="custom_tol_tied", side="a", tolerance=1.0,
            ),
            _shared_input(
                name="乙方口径", ws_id=WS_BBB, entry_id="m_b", own_value=102.5,
                pair_id="custom_tol_tied", side="b", tolerance=3.0,
            ),
            # Explicit tolerance = 0 catches small diff -> off
            _shared_input(
                name="严格甲方", ws_id=WS_AAA, entry_id="s_a", own_value=100.0,
                pair_id="strict_zero_tol", side="a", tolerance=0.0,
            ),
            _shared_input(
                name="严格乙方", ws_id=WS_BBB, entry_id="s_b", own_value=100.1,
                pair_id="strict_zero_tol", side="b",
            ),
        ],
    )
    out = _run(tmp_path, capsys=capsys)
    pairs = {p["pair_id"]: p for p in out["pairs"]}

    p_sum = pairs["total_supply_vs_demand"]
    assert len(p_sum["side_a"]) == 3 and len(p_sum["side_b"]) == 1
    assert p_sum["sum_a"] == pytest.approx(100.0)
    assert p_sum["sum_b"] == pytest.approx(100.3)
    assert p_sum["abs_diff"] == pytest.approx(0.3)
    assert p_sum["status"] == "tied"

    p_custom = pairs["custom_tol_tied"]
    assert p_custom["tolerance"] == pytest.approx(3.0)
    assert p_custom["tolerance_source"] == "explicit"
    assert p_custom["status"] == "tied"

    p_strict = pairs["strict_zero_tol"]
    assert p_strict["tolerance"] == pytest.approx(0.0)
    assert p_strict["tolerance_source"] == "explicit"
    assert p_strict["status"] == "off"


def test_owners_snapshot_reports_latest_version_and_value(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_workbook(tmp_path)
    _registry(
        tmp_path,
        shared_inputs=[
            _shared_input(
                name="AAA 收入", ws_id=WS_AAA, entry_id="rev_fy2027",
                own_value=100.0, version_no=3, pair_id="rev_cost",
            ),
            _shared_input(
                name="BBB 成本", ws_id=WS_BBB, entry_id="cost_fy2027",
                own_value=100.0, version_no=5, pair_id="rev_cost",
            ),
        ],
    )
    owners_file = tmp_path / "data" / "shared" / "owners.json"
    _write_json(
        owners_file,
        [
            {
                "ok": True,
                "workspace_id": WS_AAA,
                "doc": "models",
                "version": 4,
                "latest_version_no": 6,
                "content": {
                    "schema_version": 1,
                    "current": "v4",
                    "versions": [
                        {
                            "id": "v4",
                            "path": "model/AAA-model-v04.xlsx",
                            "created_at": "2026-12-05T12:00:00Z",
                            "reason": "raised",
                            "key_outputs": [
                                {
                                    "name": "总收入",
                                    "cell": "Model!F10",
                                    "value": 112.0,
                                    "unit": "USD_bn",
                                    "period": "FY2027",
                                    "shared_id": "rev_fy2027",
                                }
                            ],
                        }
                    ],
                },
            },
            {
                "ok": True,
                "workspace_id": WS_BBB,
                "doc": "models",
                "version": 5,
                "content": {
                    "schema_version": 1,
                    "current": "v2",
                    "versions": [
                        {
                            "id": "v2",
                            "path": "model/BBB-model-v02.xlsx",
                            "created_at": "2026-12-02T12:00:00Z",
                            "reason": "latest",
                            "key_outputs": [
                                {
                                    "name": "总成本",
                                    "cell": "Model!F12",
                                    "value": 100.0,
                                    "unit": "USD_bn",
                                    "period": "FY2027",
                                    "shared_id": "cost_fy2027",
                                }
                            ],
                        }
                    ],
                },
            },
        ],
    )

    out = _run(tmp_path, "--owners", "data/shared/owners.json", capsys=capsys)
    latest = {row["entry_id"]: row for row in out["owners_latest"]}
    assert latest["rev_fy2027"]["owner_latest_valid_version_no"] == 4
    assert latest["rev_fy2027"]["owner_model_version"] == "v4"
    assert latest["rev_fy2027"]["owner_latest_valid_value"] == 112.0
    assert latest["rev_fy2027"]["version_matches"] is False
    assert latest["cost_fy2027"]["version_matches"] is True
    assert any("1 条引用的拥有方已出新版本" in h for h in out["hints"])


def test_owners_snapshot_requires_list_and_skips_invalid_items(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_workbook(tmp_path)
    _registry(
        tmp_path,
        shared_inputs=[
            _shared_input(
                name="AAA 收入", ws_id=WS_AAA, entry_id="rev_fy2027",
                own_value=100.0, version_no=3,
            ),
            _shared_input(
                name="BBB 成本", ws_id=WS_BBB, entry_id="cost_fy2027",
                own_value=100.0, version_no=3,
            ),
        ],
    )
    valid_aaa = {
        "ok": True,
        "workspace_id": WS_AAA,
        "doc": "models",
        "version": 4,
        "latest_version_no": 5,
        "content": {
            "schema_version": 1,
            "current": "v4",
            "versions": [
                {
                    "id": "v4",
                    "path": "model/AAA-model-v04.xlsx",
                    "created_at": "2026-12-05T12:00:00Z",
                    "reason": "raised",
                    "key_outputs": [
                        {
                            "name": "总收入",
                            "cell": "Model!F10",
                            "value": 115.0,
                            "unit": "USD_bn",
                            "period": "FY2027",
                            "shared_id": "rev_fy2027",
                        }
                    ],
                }
            ],
        },
    }
    owners_file = tmp_path / "data" / "shared" / "owners.json"

    # Non-list roots (single payload, wrapper dict, dict keyed by workspace_id) are rejected with a hint.
    for bad_shape in (valid_aaa, {"owners": [valid_aaa]}, {WS_AAA: valid_aaa}):
        _write_json(owners_file, bad_shape)
        out_bad = _run(tmp_path, "--owners", "data/shared/owners.json", capsys=capsys)
        assert out_bad["owners_latest"] == []
        assert any("格式无效" in h for h in out_bad["hints"])

    # Invalid entries inside a list (ok=false, missing doc, float/bool version) are skipped with a hint
    # while valid entries in the same list are still processed.
    bbb_content = {
        "schema_version": 1,
        "current": "v2",
        "versions": [
            {
                "id": "v2",
                "path": "model/BBB-model-v02.xlsx",
                "created_at": "2026-12-05T12:00:00Z",
                "reason": "latest",
                "key_outputs": [
                    {
                        "name": "总成本",
                        "cell": "Model!F12",
                        "value": 100.0,
                        "shared_id": "cost_fy2027",
                    }
                ],
            }
        ],
    }
    mixed_list = [
        valid_aaa,
        {"ok": False, "workspace_id": WS_BBB, "doc": "models", "version": 4, "content": bbb_content},
        {"ok": True, "workspace_id": WS_BBB, "version": 4, "content": bbb_content},
        {"ok": True, "workspace_id": WS_BBB, "doc": "models", "version": 3.9, "content": bbb_content},
        {"ok": True, "workspace_id": WS_BBB, "doc": "models", "version": True, "content": bbb_content},
    ]
    _write_json(owners_file, mixed_list)
    out = _run(tmp_path, "--owners", "data/shared/owners.json", capsys=capsys)
    by_entry = {row["entry_id"]: row for row in out["owners_latest"]}
    assert by_entry["rev_fy2027"]["owner_found"] is True
    assert by_entry["rev_fy2027"]["owner_latest_valid_version_no"] == 4
    assert by_entry["rev_fy2027"]["owner_latest_valid_value"] == 115.0
    assert by_entry["cost_fy2027"]["owner_found"] is False
    assert by_entry["cost_fy2027"]["owner_latest_valid_version_no"] is None
    assert any("有 4 项不符合" in h and "已跳过" in h for h in out["hints"])


def test_current_version_lookup_matches_verbatim_without_stripping(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_workbook(tmp_path)
    _write_json(
        tmp_path / "data" / "models.json",
        {
            "schema_version": 1,
            "current": " v1 ",
            "versions": [
                {
                    "id": "v1",
                    "path": "model/recon-model-v01.xlsx",
                    "created_at": "2026-12-01T12:00:00Z",
                    "reason": "initial",
                }
            ],
        },
    )
    out = _run(tmp_path, capsys=capsys)
    assert out["has_model"] is False
    assert out["version"] is None
    assert any("找不到当前版本" in h for h in out["hints"])
    assert msh._current_version_from_doc(
        {"current": " v1 ", "versions": [{"id": "v1"}]}
    ) is None


def test_paths_outside_workspace_are_skipped_with_hints(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ws = tmp_path / "ws"
    outside_wb = tmp_path / "outside.xlsx"
    _write_workbook(tmp_path, rel="outside.xlsx", cells={"Recon": {"B2": 100.0}})
    outside_owners = tmp_path / "outside_owners.json"
    _write_json(outside_owners, [])

    _registry(
        ws,
        path="../outside.xlsx",
        shared_inputs=[
            _shared_input(
                name="AAA 收入", ws_id=WS_AAA, entry_id="rev",
                own_value=100.0, cell="Recon!B2", pair_id="p1",
            ),
            _shared_input(
                name="BBB 成本", ws_id=WS_BBB, entry_id="cost",
                own_value=100.0, pair_id="p1",
            ),
        ],
    )
    out = _run(ws, "--owners", "../outside_owners.json", capsys=capsys)
    assert out["has_model"] is False
    assert out["inputs"][0]["cell_value"] is None
    assert out["inputs"][0]["cell_matches"] is None
    assert out["owners_latest"] == []
    assert any("模型路径" in h and "超出工作区目录" in h for h in out["hints"])
    assert any("拥有方快照路径" in h and "超出工作区目录" in h for h in out["hints"])

    # Symlink inside workspace pointing outside workspace is also rejected.
    link_wb = ws / "model" / "escape-link.xlsx"
    link_wb.parent.mkdir(parents=True, exist_ok=True)
    link_wb.symlink_to(outside_wb)
    _registry(
        ws,
        path="model/escape-link.xlsx",
        shared_inputs=[
            _shared_input(
                name="AAA 收入", ws_id=WS_AAA, entry_id="rev",
                own_value=100.0, cell="Recon!B2",
            )
        ],
    )
    out_link = _run(ws, capsys=capsys)
    assert out_link["has_model"] is False
    assert out_link["inputs"][0]["cell_value"] is None
    assert any("超出工作区目录" in h for h in out_link["hints"])


def test_basis_mismatch_unit_or_period_marks_incomplete_with_hint(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_workbook(tmp_path)
    _registry(
        tmp_path,
        shared_inputs=[
            # Unit mismatch (both sides filled, different units) -> incomplete
            _shared_input(
                name="甲方十亿", ws_id=WS_AAA, entry_id="u_a",
                own_value=100.0, unit="USD_bn", period="FY2027", pair_id="unit_diff", side="a",
            ),
            _shared_input(
                name="乙方百万", ws_id=WS_BBB, entry_id="u_b",
                own_value=100.0, unit="USD_mn", period="FY2027", pair_id="unit_diff", side="b",
            ),
            # Period mismatch (both sides filled, different periods) -> incomplete
            _shared_input(
                name="甲方26年", ws_id=WS_AAA, entry_id="p_a",
                own_value=50.0, unit="USD_bn", period="FY2026", pair_id="period_diff", side="a",
            ),
            _shared_input(
                name="乙方27年", ws_id=WS_BBB, entry_id="p_b",
                own_value=50.0, unit="USD_bn", period="FY2027", pair_id="period_diff", side="b",
            ),
            # One side omits unit/period -> not a mismatch, still tied
            {
                "name": "甲方带口径",
                "ref": _ref(WS_AAA, "ok_a"),
                "own_value": 80.0,
                "unit": "USD_bn",
                "period": "FY2027",
                "pair_id": "one_side_omitted",
                "side": "a",
            },
            {
                "name": "乙方省口径",
                "ref": _ref(WS_BBB, "ok_b"),
                "own_value": 80.0,
                "pair_id": "one_side_omitted",
                "side": "b",
            },
        ],
    )
    out = _run(tmp_path, capsys=capsys)
    pairs = {p["pair_id"]: p for p in out["pairs"]}
    assert pairs["unit_diff"]["status"] == "incomplete"
    assert pairs["unit_diff"]["unit_mismatch"] is True
    assert pairs["unit_diff"]["diff"] is None
    assert pairs["period_diff"]["status"] == "incomplete"
    assert pairs["period_diff"]["period_mismatch"] is True
    assert pairs["period_diff"]["diff"] is None
    assert pairs["one_side_omitted"]["status"] == "tied"
    assert any(
        "unit_diff" in h and "period_diff" in h and "口径不一致，请按换算后的单位和期间登记" in h
        for h in out["hints"]
    )


def test_pending_review_requires_model_origin_and_models_doc_key(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_workbook(tmp_path)
    _registry(
        tmp_path,
        shared_inputs=[
            _shared_input(name="非model来源", ws_id=WS_AAA, entry_id="e1", own_value=10.0, pair_id="p_non_model", side="a"),
            _shared_input(name="非model对侧", ws_id=WS_BBB, entry_id="e1_b", own_value=10.0, pair_id="p_non_model", side="b"),
            _shared_input(name="非models文档", ws_id=WS_AAA, entry_id="e2", own_value=10.0, pair_id="p_non_models_doc", side="a"),
            _shared_input(name="非models对侧", ws_id=WS_BBB, entry_id="e2_b", own_value=10.0, pair_id="p_non_models_doc", side="b"),
            _shared_input(name="缺doc_key", ws_id=WS_AAA, entry_id="e3", own_value=10.0, pair_id="p_no_dockey", side="a"),
            _shared_input(name="缺doc_key对侧", ws_id=WS_BBB, entry_id="e3_b", own_value=10.0, pair_id="p_no_dockey", side="b"),
            _shared_input(name="命中项", ws_id=WS_AAA, entry_id="e4", own_value=10.0, pair_id="p_match", side="a"),
            _shared_input(name="命中对侧", ws_id=WS_BBB, entry_id="e4_b", own_value=10.0, pair_id="p_match", side="b"),
        ],
    )
    _write_json(
        tmp_path / "data" / "agenda.json",
        {
            "schema_version": 2,
            "open_questions": [
                {
                    "id": "Q-1",
                    "origin": "analyst",
                    "status": "open",
                    "source_ref": {"workspace_id": WS_AAA, "doc_key": "models", "entry_id": "e1"},
                },
                {
                    "id": "Q-2",
                    "origin": "model",
                    "status": "open",
                    "source_ref": {"workspace_id": WS_AAA, "doc_key": "thesis", "entry_id": "e2"},
                },
                {
                    "id": "Q-3",
                    "origin": "model",
                    "status": "open",
                    "source_ref": {"workspace_id": WS_AAA, "entry_id": "e3"},
                },
                {
                    "id": "Q-4",
                    "origin": "model",
                    "status": "open",
                    "source_ref": {"workspace_id": WS_AAA, "doc_key": "models", "entry_id": "e4"},
                },
            ],
        },
    )
    out = _run(tmp_path, capsys=capsys)
    by_name = {i["name"]: i for i in out["inputs"]}
    assert by_name["非model来源"]["pending_review"] is False
    assert by_name["非models文档"]["pending_review"] is False
    assert by_name["缺doc_key"]["pending_review"] is False
    assert by_name["命中项"]["pending_review"] is True

    pairs = {p["pair_id"]: p for p in out["pairs"]}
    assert pairs["p_non_model"]["status"] == "tied"
    assert pairs["p_non_models_doc"]["status"] == "tied"
    assert pairs["p_no_dockey"]["status"] == "tied"
    assert pairs["p_match"]["status"] == "stale"


def test_explicit_zero_tolerance_uses_exact_comparison(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write_workbook(tmp_path)
    _registry(
        tmp_path,
        shared_inputs=[
            # Tiny diff (1e-10 < 1e-9) with explicit tolerance=0 must be off (no fixed 1e-9 slack).
            _shared_input(
                name="甲方精确", ws_id=WS_AAA, entry_id="z_a",
                own_value=100.0, pair_id="zero_tol_tiny_diff", side="a", tolerance=0.0,
            ),
            _shared_input(
                name="乙方微差", ws_id=WS_BBB, entry_id="z_b",
                own_value=100.0000000001, pair_id="zero_tol_tiny_diff", side="b",
            ),
            # Exact decimal sum (0.1 + 0.2 == 0.3) with explicit tolerance=0 is tied.
            _shared_input(
                name="分项1", ws_id=WS_AAA, entry_id="d_1",
                own_value=0.1, pair_id="zero_tol_exact_sum", side="a", tolerance=0.0,
            ),
            _shared_input(
                name="分项2", ws_id=WS_AAA, entry_id="d_2",
                own_value=0.2, pair_id="zero_tol_exact_sum", side="a",
            ),
            _shared_input(
                name="合计", ws_id=WS_BBB, entry_id="d_b",
                own_value=0.3, pair_id="zero_tol_exact_sum", side="b",
            ),
            # Large ints beyond 2**53 must not lose precision through float().
            _shared_input(
                name="大整数甲方", ws_id=WS_AAA, entry_id="big_a",
                own_value=9007199254740992, pair_id="zero_tol_large_int", side="a", tolerance=0,
            ),
            _shared_input(
                name="大整数乙方", ws_id=WS_BBB, entry_id="big_b",
                own_value=9007199254740993, pair_id="zero_tol_large_int", side="b",
            ),
            # Multi-item large-integer sum preserves exact Decimal precision too.
            _shared_input(
                name="大整数分项1", ws_id=WS_AAA, entry_id="big_s1",
                own_value=9007199254740990, pair_id="zero_tol_large_int_sum", side="a", tolerance=0,
            ),
            _shared_input(
                name="大整数分项2", ws_id=WS_AAA, entry_id="big_s2",
                own_value=2, pair_id="zero_tol_large_int_sum", side="a",
            ),
            _shared_input(
                name="大整数合计", ws_id=WS_BBB, entry_id="big_sb",
                own_value=9007199254740993, pair_id="zero_tol_large_int_sum", side="b",
            ),
        ],
    )
    out = _run(tmp_path, capsys=capsys)
    pairs = {p["pair_id"]: p for p in out["pairs"]}
    assert pairs["zero_tol_tiny_diff"]["status"] == "off"
    assert pairs["zero_tol_tiny_diff"]["tolerance"] == 0
    assert pairs["zero_tol_exact_sum"]["status"] == "tied"
    assert pairs["zero_tol_exact_sum"]["abs_diff"] == 0
    assert pairs["zero_tol_large_int"]["status"] == "off"
    assert pairs["zero_tol_large_int"]["sum_a"] == 9007199254740992
    assert pairs["zero_tol_large_int"]["sum_b"] == 9007199254740993
    assert pairs["zero_tol_large_int"]["diff"] == -1
    assert pairs["zero_tol_large_int"]["abs_diff"] == 1
    assert pairs["zero_tol_large_int_sum"]["status"] == "off"
    assert pairs["zero_tol_large_int_sum"]["abs_diff"] == 1


def test_zero_padded_cell_coord_reads_cached_value(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Shared cell parser/reader resolves zero-padded coords like ``Model!B01`` to ``B1``."""
    _write_workbook(tmp_path, cells={"Model": {"B1": 42.5}})
    _registry(
        tmp_path,
        shared_inputs=[
            _shared_input(
                name="AAA 基准输入",
                ws_id=WS_AAA,
                entry_id="base_input",
                own_value=42.5,
                cell="Model!B01",
            )
        ],
    )
    out = _run(tmp_path, capsys=capsys)
    assert out["inputs"][0]["cell_value"] == 42.5
    assert out["inputs"][0]["cell_matches"] is True


def test_no_model_no_shared_items_and_missing_workbook_exit_normally(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # 1. No data/models.json
    empty_ws = tmp_path / "empty"
    empty_ws.mkdir()
    out_empty = _run(empty_ws, capsys=capsys)
    assert out_empty["has_model"] is False
    assert out_empty["owned"] == [] and out_empty["inputs"] == [] and out_empty["pairs"] == []
    assert any("尚未登记" in h for h in out_empty["hints"])

    # 2. Model exists, but has no shared_id and no shared_inputs
    no_shared_ws = tmp_path / "no_shared"
    _write_workbook(no_shared_ws)
    _registry(
        no_shared_ws,
        key_outputs=[{"name": "EPS", "cell": "Recon!A1", "value": 5.0}],
    )
    out_no_shared = _run(no_shared_ws, capsys=capsys)
    assert out_no_shared["has_model"] is True
    assert out_no_shared["owned"] == [] and out_no_shared["inputs"] == [] and out_no_shared["pairs"] == []
    assert any("尚未登记共用输出或共用假设输入" in h for h in out_no_shared["hints"])

    # 3. Registry has pairs & cells, but workbook file is missing
    missing_wb_ws = tmp_path / "missing_wb"
    _registry(
        missing_wb_ws,
        shared_inputs=[
            _shared_input(
                name="AAA 收入", ws_id=WS_AAA, entry_id="rev",
                own_value=80.0, cell="Recon!B2", pair_id="p1",
            ),
            _shared_input(
                name="BBB 成本", ws_id=WS_BBB, entry_id="cost",
                own_value=80.0, cell="Recon!B3", pair_id="p1",
            ),
        ],
    )
    out_missing = _run(missing_wb_ws, capsys=capsys)
    assert out_missing["has_model"] is False
    assert len(out_missing["inputs"]) == 2
    assert all(i["cell_value"] is None and i["cell_matches"] is None for i in out_missing["inputs"])
    assert out_missing["pairs"][0]["status"] == "tied"
    assert any("无法读取" in h and "跳过" in h for h in out_missing["hints"])


def test_markdown_output_renders_one_line_per_pair_with_design_2_5_phrasing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``--md`` renders one line per reconciliation pair using the §2.5 sentence pattern."""
    recon = tmp_path / "recon_md"
    _write_workbook(recon)
    _registry(
        recon,
        vid="v2",
        shared_inputs=[
            # 1. tied
            _shared_input(
                name="AAA 对 BBB 供给收入",
                ws_id=WS_AAA,
                entry_id="supply_rev",
                own_value=100.0,
                owner_label="AAA v02",
                pair_id="aaa_bbb_supply",
                side="a",
            ),
            _shared_input(
                name="BBB 向 AAA 采购成本",
                ws_id=WS_BBB,
                entry_id="supply_cost",
                own_value=100.2,
                owner_label="BBB v04",
                pair_id="aaa_bbb_supply",
                side="b",
            ),
            # 2. off (with explicit note)
            _shared_input(
                name="AAA 出租容量",
                ws_id=WS_AAA,
                entry_id="leased_out",
                own_value=200.0,
                owner_label="AAA v02",
                pair_id="capacity_lease",
                side="a",
                note="AAA 含备选批次",
            ),
            _shared_input(
                name="BBB 租入容量",
                ws_id=WS_BBB,
                entry_id="leased_in",
                own_value=215.0,
                owner_label="BBB v04",
                pair_id="capacity_lease",
                side="b",
            ),
            # 3. stale
            _shared_input(
                name="AAA 持股市值",
                ws_id=WS_AAA,
                entry_id="stake_val",
                own_value=50.0,
                owner_label="AAA v02",
                pair_id="cross_holding",
                side="a",
            ),
            _shared_input(
                name="BBB 对应股权价值",
                ws_id=WS_BBB,
                entry_id="equity_val",
                own_value=50.0,
                owner_label="BBB v04",
                pair_id="cross_holding",
                side="b",
            ),
            # 4. incomplete (missing side b)
            _shared_input(
                name="AAA 预付款",
                ws_id=WS_AAA,
                entry_id="prepay",
                own_value=30.0,
                owner_label="AAA v02",
                pair_id="prepay_pair",
                side="a",
            ),
            # 5. multi-item sum on side a vs single item on side b (off, no note -> 待核查)
            _shared_input(
                name="供给批次一",
                ws_id=WS_AAA,
                entry_id="sup_1",
                own_value=40.0,
                owner_label="AAA v02",
                pair_id="total_supply_vs_demand",
                side="a",
            ),
            _shared_input(
                name="供给批次二",
                ws_id=WS_AAA,
                entry_id="sup_2",
                own_value=30.0,
                owner_label="AAA v02",
                pair_id="total_supply_vs_demand",
                side="a",
            ),
            _shared_input(
                name="需求方合计",
                ws_id=WS_BBB,
                entry_id="dem_total",
                own_value=80.0,
                owner_label="BBB v04",
                pair_id="total_supply_vs_demand",
                side="b",
            ),
            # 6. standalone inputs (no pair_id): assumes, derived_from, adopted=False
            _shared_input(
                name="行业基准增速",
                ws_id=WS_AAA,
                entry_id="sector_growth",
                own_value=12.0,
                owner_label="AAA v02",
                unit="pct",
            ),
            {
                "name": "持股对应价值",
                "ref": _ref(WS_BBB, "total_equity", version_no=4, relation="derived_from"),
                "owner_label": "BBB v04",
                "owner_value": 180.0,
                "own_value": 3.6,
                "unit": "USD_bn",
                "period": "FY2027",
                "adopted": True,
                "note": "持股 2%",
            },
            _shared_input(
                name="独立折现率",
                ws_id=WS_AAA,
                entry_id="disc_rate",
                owner_value=9.0,
                own_value=10.5,
                owner_label="AAA v02",
                unit="pct",
                adopted=False,
                note="本模型采用更高风险溢价",
            ),
        ],
    )
    _write_json(
        recon / "data" / "agenda.json",
        {
            "schema_version": 2,
            "open_questions": [
                {
                    "id": "Q-001",
                    "question": "【模型】共用假设待复核：AAA 持股市值已更新到 v03",
                    "origin": "model",
                    "status": "open",
                    "source_ref": {
                        "workspace_id": WS_AAA,
                        "doc_key": "models",
                        "version_no": 4,
                        "entry_id": "stake_val",
                        "relation": "assumes",
                    },
                }
            ],
        },
    )

    before = _tree(recon)
    assert msh.main(["--workspace", str(recon), "--md"]) == 0
    md = capsys.readouterr().out
    assert _tree(recon) == before  # read-only

    lines = md.splitlines()
    assert lines[0] == "共用假设与对账（当前版本 v2）"

    # Exactly one bullet line per pair, following design 2.5 sentence structure.
    pair_lines = {
        pid: [line for line in lines if f" {pid}" in line]
        for pid in (
            "aaa_bbb_supply",
            "capacity_lease",
            "cross_holding",
            "prepay_pair",
            "total_supply_vs_demand",
        )
    }
    for pid, matched in pair_lines.items():
        assert len(matched) == 1, f"expected 1 line for {pid}, got {matched}"

    assert (
        pair_lines["capacity_lease"][0]
        == "- [对不上] capacity_lease（FY2027）：AAA 模型 v02 记 200 USD_bn，"
        "BBB 模型 v04 记 215 USD_bn，差 15 USD_bn；说明：AAA 含备选批次；原因：待核查"
    )
    assert (
        pair_lines["aaa_bbb_supply"][0]
        == "- [对上] aaa_bbb_supply（FY2027）：AAA 模型 v02 记 100 USD_bn，"
        "BBB 模型 v04 记 100.2 USD_bn，差 0.2 USD_bn（容许内）"
    )
    assert (
        pair_lines["cross_holding"][0]
        == "- [待复核] cross_holding（FY2027）：AAA 模型 v02 记 50 USD_bn，"
        "BBB 模型 v04 记 50 USD_bn，差 0 USD_bn；原因：拥有方已出新版本待复核"
    )
    assert (
        pair_lines["prepay_pair"][0]
        == "- [信息不全] prepay_pair（FY2027）：AAA 模型 v02 记 30 USD_bn，"
        "b 侧缺失；原因：缺一侧或数值"
    )
    assert (
        pair_lines["total_supply_vs_demand"][0]
        == "- [对不上] total_supply_vs_demand（FY2027）：AAA 模型 v02（2 项合计）记 70 USD_bn，"
        "BBB 模型 v04 记 80 USD_bn，差 10 USD_bn；原因：待核查"
    )

    # Standalone inputs render cleanly without disrupting pair lines.
    assert "- [沿用] 行业基准增速（FY2027）：沿用 AAA 模型 v02（12 pct）" in lines
    assert (
        "- [换算采用] 持股对应价值（FY2027）：由 BBB 模型 v04（180 USD_bn）按「持股 2%」换算为 3.6 USD_bn"
        in lines
    )
    assert (
        "- [独立取值] 独立折现率（FY2027）：本模型取 10.5 pct（AAA 模型 v02 为 9 pct，理由：本模型采用更高风险溢价）"
        in lines
    )
    assert any(line.startswith("> ") and "capacity_lease" in line for line in lines)


def test_markdown_output_handles_empty_workspace(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    empty_ws = tmp_path / "empty_md"
    empty_ws.mkdir()
    assert msh.main(["--workspace", str(empty_ws), "--md"]) == 0
    md = capsys.readouterr().out
    lines = md.splitlines()
    assert lines[0] == "共用假设与对账：工作区尚未登记本方模型"
    assert any(line.startswith("> ") and "尚未登记" in line for line in lines)


def test_markdown_output_collapses_multiline_note_into_single_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Newlines inside ``note`` are collapsed to a single space so each pair stays on one line."""
    ws = tmp_path / "multiline_note_md"
    _write_workbook(ws)
    _registry(
        ws,
        vid="v1",
        shared_inputs=[
            _shared_input(
                name="AAA 供给收入",
                ws_id=WS_AAA,
                entry_id="rev_ml",
                own_value=100.0,
                owner_label="AAA v02",
                pair_id="multiline_pair",
                side="a",
                note="第一行口径说明\n第二行补充\r\n  第三行注记",
            ),
            _shared_input(
                name="BBB 采购成本",
                ws_id=WS_BBB,
                entry_id="cost_ml",
                own_value=120.0,
                owner_label="BBB v04",
                pair_id="multiline_pair",
                side="b",
            ),
            _shared_input(
                name="独立折现率",
                ws_id=WS_AAA,
                entry_id="disc_ml",
                owner_value=9.0,
                own_value=10.5,
                owner_label="AAA v02",
                unit="pct",
                adopted=False,
                note="高风险溢价\n详见底稿第 3 节",
            ),
        ],
    )

    assert msh.main(["--workspace", str(ws), "--md"]) == 0
    md = capsys.readouterr().out
    lines = md.splitlines()

    bullet_lines = [line for line in lines if line.startswith("- ")]
    assert len(bullet_lines) == 2
    assert (
        bullet_lines[0]
        == "- [对不上] multiline_pair（FY2027）：AAA 模型 v02 记 100 USD_bn，"
        "BBB 模型 v04 记 120 USD_bn，差 20 USD_bn；"
        "说明：第一行口径说明 第二行补充 第三行注记；原因：待核查"
    )
    assert (
        bullet_lines[1]
        == "- [独立取值] 独立折现率（FY2027）：本模型取 10.5 pct"
        "（AAA 模型 v02 为 9 pct，理由：高风险溢价 详见底稿第 3 节）"
    )
    assert all("第二行补充" in line for line in bullet_lines[:1])


def test_markdown_off_pair_keeps_conversion_note_separate_from_reason(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An ``off`` pair carries conversion ``note`` under 说明 and leaves 原因 as 待核查."""
    ws = tmp_path / "off_conv_md"
    _write_workbook(ws)
    _registry(
        ws,
        vid="v3",
        shared_inputs=[
            _shared_input(
                name="AAA 财年换算收入",
                ws_id=WS_AAA,
                entry_id="rev_conv",
                own_value=150.0,
                owner_label="AAA v05",
                pair_id="calendarized_supply",
                side="a",
                note="按自然年折算：3/4×FY27 + 1/4×FY28",
            ),
            _shared_input(
                name="BBB 自然年成本",
                ws_id=WS_BBB,
                entry_id="cost_conv",
                own_value=165.0,
                owner_label="BBB v02",
                pair_id="calendarized_supply",
                side="b",
            ),
        ],
    )

    assert msh.main(["--workspace", str(ws), "--md"]) == 0
    lines = capsys.readouterr().out.splitlines()
    pair_lines = [line for line in lines if "calendarized_supply" in line and line.startswith("- ")]
    assert pair_lines == [
        "- [对不上] calendarized_supply（FY2027）：AAA 模型 v05 记 150 USD_bn，"
        "BBB 模型 v02 记 165 USD_bn，差 15 USD_bn；"
        "说明：按自然年折算：3/4×FY27 + 1/4×FY28；原因：待核查"
    ]


def test_owners_snapshot_accepts_fenced_cross_workspace_strings(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``--owners`` unwraps ``EXTERNAL_UNTRUSTED_CONTENT`` fenced strings from cross-workspace reads."""
    from src.dalton.tools.colleague_workspace_tools import (
        wrap_external_untrusted_content,
    )

    _write_workbook(tmp_path)
    _registry(
        tmp_path,
        shared_inputs=[
            _shared_input(
                name="AAA 供给收入",
                ws_id=WS_AAA,
                entry_id="rev_fy2027",
                own_value=100.0,
                version_no=3,
            ),
            _shared_input(
                name="BBB 采购成本",
                ws_id=WS_BBB,
                entry_id="cost_fy2027",
                own_value=100.0,
                version_no=5,
            ),
        ],
    )
    aaa_payload = {
        "ok": True,
        "workspace_id": WS_AAA,
        "doc": "models",
        "version": 4,
        "content": {
            "schema_version": 1,
            "current": "v4",
            "versions": [
                {
                    "id": "v4",
                    "path": "model/AAA-model-v04.xlsx",
                    "created_at": "2026-12-05T12:00:00Z",
                    "reason": "raised",
                    "key_outputs": [
                        {
                            "name": "总收入",
                            "cell": "Model!F10",
                            "value": 118.0,
                            "unit": "USD_bn",
                            "period": "FY2027",
                            "shared_id": "rev_fy2027",
                        }
                    ],
                }
            ],
        },
    }
    fenced_aaa = wrap_external_untrusted_content(
        f"colleague_knowledge:{WS_AAA}/models",
        json.dumps(aaa_payload, ensure_ascii=False),
    )
    bad_fenced = wrap_external_untrusted_content(
        f"colleague_knowledge:{WS_BBB}/models",
        "not-valid-json",
    )
    owners_file = tmp_path / "data" / "shared" / "owners.json"
    _write_json(owners_file, [fenced_aaa, bad_fenced])

    out = _run(tmp_path, "--owners", "data/shared/owners.json", capsys=capsys)
    by_entry = {row["entry_id"]: row for row in out["owners_latest"]}
    assert by_entry["rev_fy2027"]["owner_found"] is True
    assert by_entry["rev_fy2027"]["entry_found"] is True
    assert by_entry["rev_fy2027"]["owner_latest_valid_version_no"] == 4
    assert by_entry["rev_fy2027"]["owner_model_version"] == "v4"
    assert by_entry["rev_fy2027"]["owner_latest_valid_value"] == 118.0
    assert by_entry["rev_fy2027"]["version_matches"] is False
    assert by_entry["cost_fy2027"]["owner_found"] is False
    assert any("有 1 项不符合" in h and "已跳过" in h for h in out["hints"])
