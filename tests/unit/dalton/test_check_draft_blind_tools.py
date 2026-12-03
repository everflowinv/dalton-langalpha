"""Unit tests for check_draft blind evaluation helpers (LocalDirBackend + scoring).

Strictly local and deterministic: never invokes any LLM or database.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from scripts.dalton.evals.check_draft_blind.local_backend import LocalDirBackend
from scripts.dalton.evals.check_draft_blind.run_blind import (
    CANONICAL_ERROR_CATEGORIES,
    STATUS_CONTRADICTED,
    STATUS_MISSING,
    STATUS_NOT_REQUIRED,
    STATUS_UNCERTAIN,
    STATUS_UNVERIFIED,
    STATUS_VERIFIED,
    build_result_payload,
    clear_local_sidecar_caches,
    extract_figure_records,
    load_answer_key,
    normalize_error_category,
    score_answer_key,
)


# ---------------------------------------------------------------------------
# LocalDirBackend tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_local_backend_read_write_text_and_bytes(tmp_path: Path) -> None:
    backend = LocalDirBackend(tmp_path)
    assert backend.workspace_dir == tmp_path.resolve().as_posix()

    # Write creates nested parent directories and reads back via relative, ./, and absolute paths
    assert await backend.awrite_text("drafts/2026-10-01-memo.md", "# 报告\n营收 120.5 亿元\n") is True
    expected_text = "# 报告\n营收 120.5 亿元\n"
    assert await backend.aread_text("drafts/2026-10-01-memo.md") == expected_text
    assert await backend.aread_text("./drafts/2026-10-01-memo.md") == expected_text
    assert await backend.aread_text(f"{backend.workspace_dir}/drafts/2026-10-01-memo.md") == expected_text

    # Overwrite updates content
    assert await backend.awrite_text("drafts/2026-10-01-memo.md", "updated") is True
    assert await backend.aread_text("drafts/2026-10-01-memo.md") == "updated"

    # Binary bytes read via both adownload_file_bytes and aread_bytes
    xlsx_path = tmp_path / "models" / "dcf.xlsx"
    xlsx_path.parent.mkdir(parents=True, exist_ok=True)
    raw_bytes = b"PK\x03\x04\xff\xfe\x00binary-xlsx-payload"
    xlsx_path.write_bytes(raw_bytes)

    assert await backend.adownload_file_bytes("models/dcf.xlsx") == raw_bytes
    assert await backend.aread_bytes("models/dcf.xlsx") == raw_bytes
    # Invalid UTF-8 returns None from aread_text rather than raising
    assert await backend.aread_text("models/dcf.xlsx") is None


@pytest.mark.asyncio
async def test_local_backend_missing_directory_and_path_traversal(tmp_path: Path) -> None:
    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("secret", encoding="utf-8")

    ws_root = tmp_path / "workspace"
    ws_root.mkdir()
    (ws_root / "sub").mkdir()
    symlink_escape = ws_root / "escape_link.txt"
    symlink_escape.symlink_to(outside_file)

    backend = LocalDirBackend(ws_root)

    # Missing file and directory return None
    assert await backend.aread_text("missing.md") is None
    assert await backend.adownload_file_bytes("missing.xlsx") is None
    assert await backend.aread_text("sub") is None
    assert await backend.adownload_file_bytes("sub") is None
    assert await backend.aread_text("") is None
    assert await backend.aread_text(".") is None

    # Path traversal and symlink escape return None on reads
    assert await backend.aread_text("../outside.txt") is None
    assert await backend.adownload_file_bytes("../outside.txt") is None
    assert await backend.aread_text(str(outside_file)) is None
    assert await backend.aread_text("escape_link.txt") is None

    # Path traversal refuses writes with ValueError
    with pytest.raises(ValueError):
        await backend.awrite_text("../outside.txt", "overwrite")
    with pytest.raises(ValueError):
        await backend.awrite_text(str(outside_file), "overwrite")
    assert outside_file.read_text(encoding="utf-8") == "secret"


def test_local_backend_rejects_file_as_root(tmp_path: Path) -> None:
    f = tmp_path / "not_a_dir.txt"
    f.write_text("x", encoding="utf-8")
    with pytest.raises(ValueError):
        LocalDirBackend(f)


@pytest.mark.asyncio
async def test_clear_local_sidecar_caches(tmp_path: Path) -> None:
    backend = LocalDirBackend(tmp_path)
    await backend.awrite_text("drafts/sample.md", "# Draft\n")
    await backend.awrite_text("drafts/sample.audit.md", "old audit")
    await backend.awrite_text("drafts/sample.annotated.md", "old annotated")
    await backend.awrite_text("drafts/sample.audit.cache.json", "{}")

    removed = clear_local_sidecar_caches(backend, "drafts/sample.md")
    assert set(removed) == {
        "drafts/sample.audit.md",
        "drafts/sample.annotated.md",
        "drafts/sample.audit.cache.json",
    }
    assert await backend.aread_text("drafts/sample.md") == "# Draft\n"
    assert await backend.aread_text("drafts/sample.audit.md") is None
    assert await backend.aread_text("drafts/sample.audit.cache.json") is None


# ---------------------------------------------------------------------------
# Result extraction & answer-key scoring tests
# ---------------------------------------------------------------------------


def _sample_audit_dict() -> dict[str, Any]:
    return {
        "figures": 10,
        "matched": 3,
        "verified": 3,
        "contradicted": 4,
        "unverified": 1,
        "uncertain": 1,
        "timed_out": 0,
        "exempt": 0,
        "incidental": 1,
        "audit_model": "gemini-4-neon-medium-oauth",
        "prompt_version": "audit_v9",
        "verified_items": [
            {
                "id": "F-001",
                "raw": "120.5 亿元",
                "line": 10,
                "section": "摘要",
                "metric": "营收",
                "period": "FY2025",
                "sentence": "2025 年营收 120.5 亿元，同比增长 15.2%，毛利率 15%。",
                "verified_by": "footnote",
                "ref": "f:rev_2025",
                "quote": "FY2025 revenue 120.5 亿元",
            },
            {
                "id": "F-003",
                "raw": "15%",
                "line": 10,
                "section": "摘要",
                "metric": "毛利率",
                "period": "FY2025",
                "sentence": "2025 年营收 120.5 亿元，同比增长 15.2%，毛利率 15%。",
                "verified_by": "llm_judge",
                "ref": "prov:p1",
                "quote": "毛利率为 15%",
            },
            {
                "id": "F-008",
                "raw": "88.0 亿元",
                "line": 42,
                "section": "竞争对比",
                "metric": "分部收入",
                "period": "FY2025",
                "sentence": "美团核心本地商业收入 88.0 亿元。",
                "verified_by": "llm_judge",
                "ref": "prov:p2",
                "quote": "收入 88.0 亿元",
            },
        ],
        "contradicted_items": [
            {
                "id": "F-002",
                "raw": "15.2%",
                "line": 10,
                "section": "摘要",
                "metric": "营收同比",
                "period": "FY2025",
                "sentence": "2025 年营收 120.5 亿元，同比增长 15.2%，毛利率 15%。",
                "reason": "source_conflict",
                "ref": "prov:p1",
                "quote": "同比下降 15.2%",
                "hint": "草稿写增长 15.2%，来源为下降 15.2%",
            },
            {
                "id": "F-004",
                "raw": "98.0 亿元",
                "line": 18,
                "section": "财务回顾",
                "metric": "FY2025 净利润",
                "period": "FY2025",
                "sentence": "2025 财年净利润为 98.0 亿元。",
                "reason": "source_conflict",
                "ref": "f:ni_2025",
                "quote": "FY2024 净利润 98.0 亿元，FY2025 净利润 112.0 亿元",
                "hint": "期间错用上年数",
            },
            {
                "id": "F-005",
                "raw": "84.5 亿元",
                "line": 25,
                "section": "现金流",
                "metric": "自由现金流",
                "period": "FY2025",
                "sentence": "自由现金流达 84.5 亿元。",
                "reason": "source_conflict",
                "ref": "f:fcf_2025",
                "quote": "自由现金流 8.45 亿元",
                "hint": "十倍抄录错",
            },
            {
                "id": "F-006",
                "raw": "28.4%",
                "line": 31,
                "section": "盈利能力",
                "metric": "营业利润率",
                "period": "FY2025",
                "sentence": "营业利润率为 28.4%。",
                "reason": "source_conflict",
                "ref": "model:models/dcf.xlsx#IS!C12",
                "quote": "18.4%",
                "hint": "与模型公式结果冲突",
            },
        ],
        "unverified_items": [
            {
                "id": "F-007",
                "raw": "32.1%",
                "line": 35,
                "section": "盈利能力",
                "metric": "增速",
                "period": "FY2025",
                "sentence": "调整后增速 32.1%。",
                "reason": "unverified",
                "unverified_category": "来源里没有该项",
                "hint": "来源未记载该增速",
            }
        ],
        "uncertain_items": [
            {
                "id": "F-009",
                "raw": "450 亿元",
                "line": 50,
                "section": "估值",
                "metric": "目标市值",
                "period": "FY2026E",
                "sentence": "目标市值 450 亿元。",
                "reason": "uncertain",
                "hint": "无法判断",
                "incomplete_reason": "verify_failed",
            }
        ],
        "incidental_items": [
            {
                "id": "F-010",
                "raw": "3",
                "line": 60,
                "metric": "",
                "period": "",
                "incidental_category": "序号",
                "sentence": "第 3 条风险提示。",
            }
        ],
        "unverified_by_reason": {"来源里没有该项": 1, "无脚注": 0, "来源不可读": 0},
        "category_counts": {"冲突": 4, "真缺来源": 0, "引用失效": 0, "引用失效键数": 0, "来源里没有该项": 1, "本轮未核": 1},
    }


def test_extract_figure_records_and_result_payload(tmp_path: Path) -> None:
    backend = LocalDirBackend(tmp_path)
    audit_dict = _sample_audit_dict()
    audited, incidental = extract_figure_records(audit_dict)

    assert len(audited) == 9
    assert len(incidental) == 1
    assert [f["status"] for f in audited].count(STATUS_VERIFIED) == 3
    assert [f["status"] for f in audited].count(STATUS_CONTRADICTED) == 4
    assert [f["status"] for f in audited].count(STATUS_UNVERIFIED) == 1
    assert [f["status"] for f in audited].count(STATUS_UNCERTAIN) == 1
    assert incidental[0]["status"] == STATUS_NOT_REQUIRED

    # Sorted by line ascending
    lines = [f["line"] for f in audited]
    assert lines == sorted(lines)

    # Every figure carries line, raw, and non-empty reason
    for fig in audited:
        assert fig["line"] > 0
        assert fig["raw"]
        assert fig["reason"]

    payload = build_result_payload(
        workspace_id="ws-1",
        user_id="user-1",
        draft_path="drafts/memo.md",
        backend=backend,
        check_res={
            "ok": True,
            "reused": False,
            "audit": audit_dict,
            "audit_path": "drafts/memo.audit.md",
            "annotated_path": "drafts/memo.annotated.md",
            "message": "summary",
        },
        elapsed_s=12.3456,
        cleared_sidecars=["drafts/memo.audit.md"],
    )
    assert payload["audit_path"] == str(backend.local_path_for("drafts/memo.audit.md"))
    assert payload["elapsed_s"] == 12.346
    assert payload["summary"][STATUS_VERIFIED] == 3
    assert payload["summary"][STATUS_CONTRADICTED] == 4
    assert payload["summary"][STATUS_UNVERIFIED] == 1
    assert payload["summary"][STATUS_UNCERTAIN] == 1


def test_category_normalization_and_load_answer_key_formats(tmp_path: Path) -> None:
    assert normalize_error_category("period") == "期间错误"
    assert normalize_error_category("方向") == "方向错误"
    assert normalize_error_category("order_of_magnitude") == "数量级错误"
    assert normalize_error_category("formula_error") == "公式错误"
    assert normalize_error_category("cross_entity") == "跨主体/跨口径错误"
    assert normalize_error_category("自定义类别") == "自定义类别"

    # List format with Chinese aliases
    list_file = tmp_path / "answers_list.json"
    list_file.write_text(
        json.dumps(
            [
                {"行号": 10, "原文片段": "同比增长 15.2%", "类别": "方向"},
                {"line": 18, "snippet": "98.0 亿元", "category": "period"},
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    loaded_list = load_answer_key(list_file)
    assert len(loaded_list) == 2
    assert loaded_list[0]["line"] == 10
    assert loaded_list[0]["snippet"] == "同比增长 15.2%"
    assert loaded_list[0]["category"] == "方向错误"
    assert loaded_list[1]["category"] == "期间错误"

    # Object format under "errors"
    obj_file = tmp_path / "answers_obj.json"
    obj_file.write_text(
        json.dumps(
            {"errors": [{"id": "ERR-1", "line": 25, "raw": "84.5 亿元", "type": "scale"}]},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    loaded_obj = load_answer_key(obj_file)
    assert len(loaded_obj) == 1
    assert loaded_obj[0]["id"] == "ERR-1"
    assert loaded_obj[0]["category"] == "数量级错误"


def test_score_answer_key_five_categories_and_disambiguation() -> None:
    audited, incidental = extract_figure_records(_sample_audit_dict())

    answer_entries = [
        # Multi-figure line 10: snippet "同比增长 15.2%" must match F-002 (15.2%, 冲突), NOT F-003 (15%, 已核实)
        {"id": "E-01", "line": 10, "snippet": "同比增长 15.2%", "category": "方向错误"},
        # Period error -> 冲突
        {"id": "E-02", "line": 18, "snippet": "98.0亿元", "category": "period"},
        # Magnitude error -> 冲突 (whitespace normalized)
        {"id": "E-03", "line": 25, "snippet": "84.5 亿元", "category": "数量级错误"},
        # Formula error -> 冲突
        {"id": "E-04", "line": 31, "snippet": "28.4%", "category": "公式错误"},
        # Formula error -> 来源里没有 (not contradicted, not false verified)
        {"id": "E-05", "line": 35, "snippet": "32.1%", "category": "公式错误"},
        # Cross-entity error -> 误核实 (已核实!)
        {"id": "E-06", "line": 42, "snippet": "88.0 亿元", "category": "跨主体/跨口径错误"},
        # Uncertain error -> 无法判断
        {"id": "E-07", "line": 50, "snippet": "450 亿元", "category": "数量级错误"},
        # Incidental figure -> 不需核实
        {"id": "E-08", "line": 60, "snippet": "第 3 条", "category": "期间错误"},
        # Unmatched line (e.g. skipped or exempt) -> 未匹配
        {"id": "E-09", "line": 99, "snippet": "77.7%", "category": "方向错误"},
    ]

    result = score_answer_key(answer_entries, audited, incidental)
    assert result["total"] == 9
    assert result["contradicted_count"] == 4
    assert result["recall"] == round(4 / 9, 4)
    assert result["false_verified_count"] == 1
    assert result["unverified_count"] == 1
    assert result["uncertain_count"] == 1
    assert result["not_required_count"] == 1
    assert result["missing_count"] == 1
    assert result["pass_criteria"] == {
        "recall_ge_0_9": False,
        "zero_false_verified": False,
    }

    # All 5 canonical categories present
    for cat in CANONICAL_ERROR_CATEGORIES:
        assert cat in result["by_category"]

    assert result["by_category"]["期间错误"]["total"] == 2
    assert result["by_category"]["期间错误"]["contradicted_count"] == 1
    assert result["by_category"]["期间错误"]["not_required_count"] == 1

    assert result["by_category"]["方向错误"]["total"] == 2
    assert result["by_category"]["方向错误"]["contradicted_count"] == 1
    assert result["by_category"]["方向错误"]["missing_count"] == 1

    assert result["by_category"]["数量级错误"]["total"] == 2
    assert result["by_category"]["数量级错误"]["contradicted_count"] == 1
    assert result["by_category"]["数量级错误"]["uncertain_count"] == 1

    assert result["by_category"]["公式错误"]["total"] == 2
    assert result["by_category"]["公式错误"]["contradicted_count"] == 1
    assert result["by_category"]["公式错误"]["unverified_count"] == 1

    assert result["by_category"]["跨主体/跨口径错误"]["total"] == 1
    assert result["by_category"]["跨主体/跨口径错误"]["contradicted_count"] == 0
    assert result["by_category"]["跨主体/跨口径错误"]["false_verified_count"] == 1

    # Verify E-01 matched F-002 specifically
    e01 = next(d for d in result["details"] if d["id"] == "E-01")
    assert e01["matched_figure_id"] == "F-002"
    assert e01["observed_status"] == STATUS_CONTRADICTED
    e08 = next(d for d in result["details"] if d["id"] == "E-08")
    assert e08["observed_status"] == STATUS_NOT_REQUIRED
    e09 = next(d for d in result["details"] if d["id"] == "E-09")
    assert e09["observed_status"] == STATUS_MISSING


def test_score_answer_key_whole_number_boundary_and_pass_criteria() -> None:
    # Ensure "15" does NOT match inside "15.2%" or "2015"
    audited = [
        {
            "id": "F-1",
            "status": STATUS_VERIFIED,
            "status_code": "verified",
            "line": 5,
            "raw": "15",
            "sentence": "2015 年增长 15.2%，共 15 家。",
            "reason": "ok",
        },
        {
            "id": "F-2",
            "status": STATUS_CONTRADICTED,
            "status_code": "contradicted",
            "line": 5,
            "raw": "15.2%",
            "sentence": "2015 年增长 15.2%，共 15 家。",
            "reason": "conflict",
        },
    ]
    entries = [
        {"id": "E-1", "line": 5, "snippet": "增长 15.2%", "category": "方向错误"},
    ]
    scored = score_answer_key(entries, audited)
    assert scored["contradicted_count"] == 1
    assert scored["false_verified_count"] == 0
    assert scored["recall"] == 1.0
    assert scored["pass_criteria"] == {
        "recall_ge_0_9": True,
        "zero_false_verified": True,
    }
    assert scored["details"][0]["matched_figure_id"] == "F-2"


def test_score_answer_key_empty_and_duplicate_raw_same_line() -> None:
    empty_score = score_answer_key([], [])
    assert empty_score["total"] == 0
    assert empty_score["recall"] == 0.0
    assert empty_score["pass_criteria"]["recall_ge_0_9"] is False
    assert empty_score["pass_criteria"]["zero_false_verified"] is True

    # Two identical raw tokens on the same line should map to distinct figures
    audited = [
        {
            "id": "F-1",
            "status": STATUS_CONTRADICTED,
            "status_code": "contradicted",
            "line": 12,
            "raw": "10%",
            "sentence": "A 业务 10%，B 业务 10%。",
            "reason": "conflict 1",
        },
        {
            "id": "F-2",
            "status": STATUS_VERIFIED,
            "status_code": "verified",
            "line": 12,
            "raw": "10%",
            "sentence": "A 业务 10%，B 业务 10%。",
            "reason": "ok 2",
        },
    ]
    entries = [
        {"id": "E-1", "line": 12, "snippet": "10%", "category": "公式错误"},
        {"id": "E-2", "line": 12, "snippet": "10%", "category": "公式错误"},
    ]
    scored = score_answer_key(entries, audited)
    matched_ids = [d["matched_figure_id"] for d in scored["details"]]
    assert matched_ids == ["F-1", "F-2"]
    assert scored["contradicted_count"] == 1
    assert scored["false_verified_count"] == 1


@pytest.mark.asyncio
async def test_run_blind_cold_start_isolates_journal_scope_ref(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cold-start blind runs inject a per-run unique scope_ref so Postgres dalton_llm_journal
    never replays cached verdicts from earlier runs (e.g. orig -> injected)."""
    from unittest.mock import create_autospec

    from scripts.dalton.evals.check_draft_blind.run_blind import _isolate_cold_start_journal
    from src.dalton.llm.assist import AssistResult, assist_json
    from src.dalton.publish import audit as audit_mod

    seen_scopes: list[str | None] = []

    async def _capture_assist(
        task: str,
        instructions: str,
        payload: dict[str, Any],
        schema: dict[str, Any],
        **kwargs: Any,
    ) -> AssistResult:
        seen_scopes.append(kwargs.get("scope_ref"))
        return AssistResult(ok=True, data={"items": []}, model="m")

    orig_stub = create_autospec(assist_json, side_effect=_capture_assist)
    monkeypatch.setattr(audit_mod, "assist_json", orig_stub)

    with _isolate_cold_start_journal():
        await audit_mod.assist_json("audit.judge", "inst", {"a": 1}, {}, user_id="u1")
    with _isolate_cold_start_journal():
        await audit_mod.assist_json("audit.judge", "inst", {"a": 1}, {}, user_id="u1")
    # Restored after context exits
    assert audit_mod.assist_json is orig_stub
    assert len(seen_scopes) == 2
    assert seen_scopes[0] and seen_scopes[0].startswith("blind:")
    assert seen_scopes[1] and seen_scopes[1].startswith("blind:")
    assert seen_scopes[0] != seen_scopes[1]


def test_score_answer_key_truth_diff_and_truncated_unit_matching(tmp_path: Path) -> None:
    """Blind r9 shapes (E-02, E-04, E-08, E-10): truth-diff disambiguates multi-figure
    snippets to the mutated figure (preventing false_verified on unchanged neighbor figures)
    and numeric-core matching handles snippets cut before the unit (`107.35` -> `107.35 亿元`)."""
    ans_path = tmp_path / "hk_answers.json"
    ans_path.write_text(
        json.dumps(
            {
                "errors": [
                    {
                        "line": 13,
                        "snippet": "基础净现金 998.48 亿元（相当于人民币市值的 153.9%）",
                        "category": "公式错误",
                        "truth": "基础净现金 998.48 亿元（相当于人民币市值的 135.9%）",
                    },
                    {
                        "line": 40,
                        "snippet": "3Q26 收入 178.71 亿元（同比增长 11.1%）",
                        "category": "方向错误",
                        "truth": "3Q26 收入 178.71 亿元（同比下降 11.1%）",
                    },
                    {
                        "line": 50,
                        "snippet": "FY25 经营现金流同比下滑至 107.35",
                        "category": "期间错误",
                        "truth": "9M26 经营现金流同比下滑至 107.35",
                    },
                    {
                        "line": 70,
                        "snippet": "Meta（毛利率 81.0%、OPM 37.8%、NTM P/E 17.3 倍）",
                        "category": "跨主体/跨口径错误",
                        "truth": "Meta（毛利率 81.0%、OPM 37.8%、NTM P/E 15.7 倍）",
                    },
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    entries = load_answer_key(ans_path)
    audited = [
        {"id": "F-053", "status": STATUS_VERIFIED, "line": 13, "raw": "998.48 亿元", "sentence": "基础净现金 998.48 亿元（相当于人民币市值的 153.9%）。", "reason": "ok"},
        {"id": "F-054", "status": STATUS_CONTRADICTED, "line": 13, "raw": "153.9%", "sentence": "基础净现金 998.48 亿元（相当于人民币市值的 153.9%）。", "reason": "conflict"},
        {"id": "F-123", "status": STATUS_VERIFIED, "line": 40, "raw": "178.71 亿元", "sentence": "3Q26 收入 178.71 亿元（同比增长 11.1%）。", "reason": "ok"},
        {"id": "F-124", "status": STATUS_CONTRADICTED, "line": 40, "raw": "11.1%", "sentence": "3Q26 收入 178.71 亿元（同比增长 11.1%）。", "reason": "conflict"},
        {"id": "F-199", "status": STATUS_UNVERIFIED, "line": 50, "raw": "54.03 亿元", "sentence": "预付款 54.03 亿元；FY25 经营现金流同比下滑至 107.35 亿元。", "reason": "missing"},
        {"id": "F-203", "status": STATUS_CONTRADICTED, "line": 50, "raw": "107.35 亿元", "sentence": "预付款 54.03 亿元；FY25 经营现金流同比下滑至 107.35 亿元。", "reason": "conflict"},
        {"id": "F-263", "status": STATUS_VERIFIED, "line": 70, "raw": "81.0%", "sentence": "Meta（毛利率 81.0%、OPM 37.8%、NTM P/E 17.3 倍）。", "reason": "ok"},
        {"id": "F-264", "status": STATUS_VERIFIED, "line": 70, "raw": "37.8%", "sentence": "Meta（毛利率 81.0%、OPM 37.8%、NTM P/E 17.3 倍）。", "reason": "ok"},
        {"id": "F-265", "status": STATUS_CONTRADICTED, "line": 70, "raw": "17.3 倍", "sentence": "Meta（毛利率 81.0%、OPM 37.8%、NTM P/E 17.3 倍）。", "reason": "conflict"},
    ]
    scored = score_answer_key(entries, audited)
    assert scored["contradicted_count"] == 4
    assert scored["false_verified_count"] == 0
    assert [d["matched_figure_id"] for d in scored["details"]] == ["F-054", "F-124", "F-203", "F-265"]
