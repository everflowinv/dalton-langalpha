"""Regression tests for lane 145 check_draft redesign: metric-period matching, unit conversion,
batch judging (50/batch, concurrency 8, split-half timeout retry), paragraph incremental cache,
non-verifiable figure skipping, and categorized audit report rendering.
"""

from __future__ import annotations

import asyncio
import inspect
from typing import Any
from unittest.mock import create_autospec

import pytest

from src.dalton import auth as dalton_auth
from src.dalton.llm.assist import AssistResult, assist_json
from src.dalton.publish import audit as audit_mod
from src.dalton.publish import numbers as numbers_mod
from src.dalton.publish import service as publish_svc
from src.dalton.publish.audit import (
    aaudit_draft,
    classify_unverified_reason,
    judge_figures_batch_with_llm,
    render_audit_md,
)
from src.dalton.publish.numbers import extract_figures, normalize_period
from src.dalton.settings import get_dalton_config
from src.dalton.tools.publish_tools import check_draft


# ---------------------------------------------------------------------------
# 1. Real false-positive regressions: metric + period first, unit conversion,
#    derived percentages, and true conflicts only on same metric + same period
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_false_positive_variance_pct_vs_revenue_cny_mn_is_unverified_not_conflict() -> None:
    """Real prod case #1: '总营收指引中点较一致预期差异 2.8%' vs evidence '2210.0 CNY_mn'
    must be unverified ('来源里没有该项'), never source_conflict or unit mismatch."""
    thesis_doc = {
        "evidence": [
            {
                "id": "E-REV-01",
                "period": "4Q26",
                "fact": "4Q26 总营收为 2210.0 CNY_mn。",
                "figures": [
                    {
                        "metric": "总营收",
                        "value": 2210.0,
                        "unit": "CNY_mn",
                        "period": "4Q26",
                        "label": "reported",
                    }
                ],
            }
        ]
    }
    draft = (
        "# 财报点评\n\n"
        "4Q26 总营收指引中点较一致预期差异 2.8% [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-REV-01\n"
    )
    res = await aaudit_draft(
        draft,
        thesis_doc=thesis_doc,
        use_llm_judge=False,
        user_id="local-dev-user",
    )
    assert len(res.contradicted) == 0, f"Unexpected conflicts: {res.contradicted}"
    assert len(res.unverified) == 1
    item = res.unverified[0]
    assert item["raw"] == "2.8%"
    assert item["reason"] == "unverified"
    assert "量纲" not in str(item.get("hint") or "")
    assert classify_unverified_reason(item) == "来源里没有该项"


@pytest.mark.asyncio
async def test_false_positive_gaap_op_income_vs_non_gaap_or_segment_or_other_period() -> None:
    """Real prod case #2: 'GAAP 营业利润 8.45 亿元' vs Non-GAAP / segment / other period '1076.21 CNY_mn'
    must be unverified ('来源里没有该项'), never source_conflict; while same metric + same period
    845.0 CNY_mn verifies cleanly and differing same-metric same-period value IS source_conflict."""
    # Case A: Evidence only has Non-GAAP 营业利润 1076.21 CNY_mn (different accounting basis)
    thesis_non_gaap = {
        "evidence": [
            {
                "id": "E-OP-01",
                "period": "3Q26",
                "fact": "3Q26 Non-GAAP 营业利润为 1076.21 CNY_mn。",
                "figures": [
                    {
                        "metric": "Non-GAAP 营业利润",
                        "value": 1076.21,
                        "unit": "CNY_mn",
                        "period": "3Q26",
                        "label": "reported",
                    }
                ],
            },
            {
                "id": "E-OP-SEG",
                "period": "3Q26",
                "fact": "3Q26 核心本地商业营业利润为 1076.21 CNY_mn。",
                "figures": [
                    {
                        "metric": "核心本地商业营业利润",
                        "value": 1076.21,
                        "unit": "CNY_mn",
                        "period": "3Q26",
                        "label": "reported",
                    }
                ],
            },
            {
                "id": "E-OP-OTHER-P",
                "period": "2Q26",
                "fact": "2Q26 GAAP 营业利润为 1076.21 CNY_mn。",
                "figures": [
                    {
                        "metric": "GAAP 营业利润",
                        "value": 1076.21,
                        "unit": "CNY_mn",
                        "period": "2Q26",
                        "label": "reported",
                    }
                ],
            },
            {
                "id": "E-OP-MATCH",
                "period": "3Q26",
                "fact": "3Q26 Non-GAAP 营业利润为 1076.21 CNY_mn；3Q26 GAAP 营业利润为 845.0 CNY_mn。",
                "figures": [
                    {
                        "metric": "Non-GAAP 营业利润",
                        "value": 1076.21,
                        "unit": "CNY_mn",
                        "period": "3Q26",
                        "label": "reported",
                    },
                    {
                        "metric": "GAAP 营业利润",
                        "value": 845.0,
                        "unit": "CNY_mn",
                        "period": "3Q26",
                        "label": "reported",
                    },
                ],
            },
            {
                "id": "E-OP-CONFLICT",
                "period": "3Q26",
                "fact": "3Q26 GAAP 营业利润为 1076.21 CNY_mn。",
                "figures": [
                    {
                        "metric": "GAAP 营业利润",
                        "value": 1076.21,
                        "unit": "CNY_mn",
                        "period": "3Q26",
                        "label": "reported",
                    }
                ],
            },
        ]
    }

    draft_unverified = (
        "# 财报点评\n\n"
        "3Q26 GAAP 营业利润为 8.45 亿元 [引用1]。\n"
        "3Q26 GAAP 营业利润为 8.45 亿元 [引用2]。\n"
        "3Q26 GAAP 营业利润为 8.45 亿元 [引用3]。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-OP-01\n"
        "[引用2]: evidence:E-OP-SEG\n"
        "[引用3]: evidence:E-OP-OTHER-P\n"
    )
    res_unv = await aaudit_draft(
        draft_unverified,
        thesis_doc=thesis_non_gaap,
        use_llm_judge=False,
        user_id="local-dev-user",
    )
    assert len(res_unv.contradicted) == 0, f"Expected 0 conflicts, got: {res_unv.contradicted}"
    assert len(res_unv.unverified) == 3
    assert all(classify_unverified_reason(u) == "来源里没有该项" for u in res_unv.unverified)

    # Case B: Unit conversion 8.45 亿元 == 845.0 CNY_mn == 845 百万元 == 845,000,000 元; % == pct == bps
    draft_match = (
        "# 单位换算核验\n\n"
        "3Q26 GAAP 营业利润为 8.45 亿元 [引用1]，折合 845 百万元 [引用1] 或 845,000,000 元 [引用1]。\n"
        "3Q26 毛利率变动 2.8% [引用2]，即 2.8 pct [引用2] 或 280 bps [引用2]。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-OP-MATCH\n"
        "[引用2]: evidence:E-PCT-MATCH\n"
    )
    thesis_with_pct = {
        "evidence": [
            *thesis_non_gaap["evidence"],
            {
                "id": "E-PCT-MATCH",
                "period": "3Q26",
                "fact": "3Q26 毛利率变动 2.8 pct。",
                "figures": [
                    {
                        "metric": "毛利率变动",
                        "value": 2.8,
                        "unit": "pct",
                        "period": "3Q26",
                        "label": "reported",
                    }
                ],
            },
        ]
    }
    res_match = await aaudit_draft(
        draft_match,
        thesis_doc=thesis_with_pct,
        use_llm_judge=False,
        user_id="local-dev-user",
    )
    assert res_match.passed, f"Unexpected unmatched: {res_match.unmatched}"
    assert res_match.matched == 6

    # Case C: True conflict when EXACT same metric + same period + compatible dimension disagree
    draft_conflict = (
        "# 真实冲突\n\n"
        "3Q26 GAAP 营业利润为 8.45 亿元 [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-OP-CONFLICT\n"
    )
    res_conf = await aaudit_draft(
        draft_conflict,
        thesis_doc=thesis_non_gaap,
        use_llm_judge=False,
        user_id="local-dev-user",
    )
    assert len(res_conf.contradicted) == 1
    assert res_conf.contradicted[0]["reason"] == "source_conflict"


@pytest.mark.asyncio
async def test_derived_percentage_computed_from_source_raw_values(monkeypatch: pytest.MonkeyPatch) -> None:
    """Derived percentages are NOT guessed deterministically without explicit operands;
    they verify as ``derived`` when the judge supplies an explicit formula + two verbatim anchored operands."""
    thesis_doc = {
        "evidence": [
            {
                "id": "E-GUID-CONS",
                "period": "4Q26",
                "fact": "4Q26 总营收指引中点为 2250.0 CNY_mn，市场一致预期总营收为 2188.7 CNY_mn。",
                "figures": [
                    {"metric": "总营收指引中点", "value": 2250.0, "unit": "CNY_mn", "period": "4Q26"},
                    {"metric": "一致预期总营收", "value": 2188.7, "unit": "CNY_mn", "period": "4Q26"},
                ],
            },
            {
                "id": "E-REV-YOY",
                "fact": "3Q26 总营收为 1150.0 CNY_mn，3Q25 总营收为 1000.0 CNY_mn。",
                "figures": [
                    {"metric": "总营收", "value": 1150.0, "unit": "CNY_mn", "period": "3Q26"},
                    {"metric": "总营收", "value": 1000.0, "unit": "CNY_mn", "period": "3Q25"},
                ],
            },
            {
                "id": "E-OPM",
                "period": "3Q26",
                "fact": "3Q26 GAAP 营业利润 845.0 CNY_mn，总营收 8450.0 CNY_mn。",
                "figures": [
                    {"metric": "GAAP 营业利润", "value": 845.0, "unit": "CNY_mn", "period": "3Q26"},
                    {"metric": "总营收", "value": 8450.0, "unit": "CNY_mn", "period": "3Q26"},
                ],
            },
        ]
    }
    draft = (
        "# 百分比计算核验\n\n"
        "4Q26 总营收指引中点较一致预期差异 2.8% [引用1]。\n"
        "3Q26 总营收同比增速 15.0% [引用2]。\n"
        "3Q26 GAAP 营业利润率 10.0% [引用3]。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-GUID-CONS\n"
        "[引用2]: evidence:E-REV-YOY\n"
        "[引用3]: evidence:E-OPM\n"
    )
    # Without LLM explicit operands, derived ratios are NOT brute-forced from source items
    res_no_llm = await aaudit_draft(
        draft, thesis_doc=thesis_doc, use_llm_judge=False, user_id="local-dev-user"
    )
    assert res_no_llm.matched == 0
    assert len(res_no_llm.unverified) == 3

    async def _derived_assist(
        task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kwargs: Any
    ) -> AssistResult:
        if task == "audit.label_figures":
            return AssistResult(
                ok=True,
                data={
                    "items": [
                        {"id": f["id"], "metric": f.get("metric") or "", "period": f.get("period") or "", "unit": "pct", "kind": "derived"}
                        for f in payload.get("extracted_figures") or []
                    ],
                    "extra_figures": [],
                },
                model="test-model",
            )
        items = []
        for f in payload.get("figures") or []:
            raw = f["raw"]
            if raw == "2.8%":
                items.append({
                    "id": f["id"], "verdict": "derived", "formula": "variance", "quote_metric_raw": "总营收指引中点",
                    "operands": [
                        {"source_id": "E-GUID-CONS", "quote": "4Q26 总营收指引中点为 2250.0 CNY_mn", "quote_number_raw": "2250.0", "quote_metric_raw": "总营收指引中点", "period": "4Q26"},
                        {"source_id": "E-GUID-CONS", "quote": "市场一致预期总营收为 2188.7 CNY_mn", "quote_number_raw": "2188.7", "quote_metric_raw": "市场一致预期总营收", "period": "4Q26"},
                    ],
                    "explanation": "(2250.0 - 2188.7) / 2188.7 = 2.8%",
                })
            elif raw == "15.0%":
                items.append({
                    "id": f["id"], "verdict": "derived", "formula": "growth", "quote_metric_raw": "总营收",
                    "operands": [
                        {"source_id": "E-REV-YOY", "quote": "3Q26 总营收为 1150.0 CNY_mn", "quote_number_raw": "1150.0", "quote_metric_raw": "总营收", "period": "3Q26"},
                        {"source_id": "E-REV-YOY", "quote": "3Q25 总营收为 1000.0 CNY_mn", "quote_number_raw": "1000.0", "quote_metric_raw": "总营收", "period": "3Q25"},
                    ],
                    "explanation": "(1150 - 1000) / 1000 = 15.0%",
                })
            else:
                items.append({
                    "id": f["id"], "verdict": "derived", "formula": "ratio", "quote_metric_raw": "GAAP 营业利润",
                    "operands": [
                        {"source_id": "E-OPM", "quote": "3Q26 GAAP 营业利润 845.0 CNY_mn", "quote_number_raw": "845.0", "quote_metric_raw": "GAAP 营业利润", "period": "3Q26"},
                        {"source_id": "E-OPM", "quote": "总营收 8450.0 CNY_mn", "quote_number_raw": "8450.0", "quote_metric_raw": "总营收", "period": "3Q26"},
                    ],
                    "explanation": "845 / 8450 = 10.0%",
                })
        return AssistResult(ok=True, data={"items": items}, model="test-model")

    stub = create_autospec(assist_json, side_effect=_derived_assist)
    monkeypatch.setattr(numbers_mod, "assist_json", stub)
    monkeypatch.setattr(audit_mod, "assist_json", stub)

    res = await aaudit_draft(
        draft, thesis_doc=thesis_doc, use_llm_judge=True, user_id="local-dev-user"
    )
    assert res.passed, f"Unexpected unmatched: {res.unmatched}"
    assert res.matched == 3
    assert all(m["kind"] == "derived" for m in res.matches)


# ---------------------------------------------------------------------------
# 2. Batch judging: 50 figures in 1 call, concurrency 8, single-batch timeout
#    splits in half and retries once (all doubles via create_autospec)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_batch_judge_50_figures_single_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """50 unfootnoted figures in one section must be judged in a single audit.judge LLM call."""
    assert get_dalton_config().publish.audit_concurrency == 8
    assert get_dalton_config().publish.audit_judge_batch_size == 50

    lines = ["## 核心业绩"]
    ev_figures: list[dict[str, Any]] = []
    fact_parts: list[str] = []
    letters = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    for idx in range(50):
        tag = letters[idx // 26] + letters[idx % 26]
        val = 101.0 + idx
        lines.append(f"3Q26 业务分项{tag} 收入达到 {val:.1f} 亿元。")
        ev_figures.append(
            {"metric": f"业务分项{tag} 收入", "value": val * 100.0, "unit": "CNY_mn", "period": "3Q26"}
        )
        fact_parts.append(f"3Q26 业务分项{tag} 收入为 {val:.1f} 亿元")
    draft = "\n".join(lines) + "\n"
    thesis_doc = {
        "evidence": [
            {
                "id": "E-BATCH-50",
                "period": "3Q26",
                "fact": "；".join(fact_parts),
                "figures": ev_figures,
            }
        ]
    }

    judge_batch_sizes: list[int] = []

    async def _fake_assist(
        task: str,
        instructions: str,
        payload: dict[str, Any],
        schema: dict[str, Any],
        **kwargs: Any,
    ) -> AssistResult:
        if task == "audit.label_figures":
            return AssistResult(
                ok=True,
                data={
                    "items": [
                        {
                            "id": f["id"],
                            "metric": f.get("metric") or "",
                            "period": "3Q26",
                            "unit": f.get("unit") or "CNY_100mn",
                            "kind": "reported",
                        }
                        for f in payload.get("extracted_figures") or []
                    ],
                    "extra_figures": [],
                },
                model="test-model",
            )
        if task == "audit.judge":
            figs = payload.get("figures") or []
            judge_batch_sizes.append(len(figs))
            items = []
            for f in figs:
                raw_val = f["raw"]
                quote = f"3Q26 {f['metric']}为 {raw_val}"
                items.append(
                    {
                        "id": f["id"],
                        "verdict": "supported",
                        "matched_source_id": "E-BATCH-50",
                        "quote": quote,
                        "quote_number_raw": raw_val,
                        "quote_metric_raw": f["metric"],
                        "explanation": "exact match",
                    }
                )
            return AssistResult(ok=True, data={"items": items}, model="test-model")
        return AssistResult(ok=False, error="unexpected")

    stub = create_autospec(assist_json, side_effect=_fake_assist)
    monkeypatch.setattr(numbers_mod, "assist_json", stub)
    monkeypatch.setattr(audit_mod, "assist_json", stub)

    res = await aaudit_draft(
        draft,
        thesis_doc=thesis_doc,
        use_llm_judge=True,
        user_id="local-dev-user",
    )
    assert judge_batch_sizes == [50], f"Expected 1 judge call of 50 figures, got {judge_batch_sizes}"
    assert res.matched == 50
    assert len(res.unmatched) == 0


@pytest.mark.asyncio
async def test_batch_judge_concurrency_reaches_8(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default audit_concurrency=8 allows 8 concurrent audit.judge batches in flight simultaneously."""
    sections = []
    ev_fact_parts = []
    for s in range(1, 9):
        sections.append(f"## 第{s}节\n3Q26 指标S{s} 为 {200 + s}.0 亿元。\n")
        ev_fact_parts.append(f"3Q26 指标S{s} 为 {200 + s}.0 亿元")
    draft = "\n".join(sections)
    thesis_doc = {
        "evidence": [
            {
                "id": "E-CONC-8",
                "period": "3Q26",
                "fact": "；".join(ev_fact_parts),
                "figures": [],
            }
        ]
    }

    in_flight = 0
    max_in_flight = 0
    barrier_reached = asyncio.Event()

    async def _fake_assist(
        task: str,
        instructions: str,
        payload: dict[str, Any],
        schema: dict[str, Any],
        **kwargs: Any,
    ) -> AssistResult:
        nonlocal in_flight, max_in_flight
        if task == "audit.label_figures":
            return AssistResult(
                ok=True,
                data={
                    "items": [
                        {
                            "id": f["id"],
                            "metric": f.get("metric") or "",
                            "period": "3Q26",
                            "kind": "reported",
                        }
                        for f in payload.get("extracted_figures") or []
                    ],
                    "extra_figures": [],
                },
                model="test-model",
            )
        if task == "audit.judge":
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            if in_flight >= 8:
                barrier_reached.set()
            try:
                await asyncio.wait_for(barrier_reached.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                pass
            finally:
                in_flight -= 1
            items = []
            for f in payload.get("figures") or []:
                items.append(
                    {
                        "id": f["id"],
                        "verdict": "unverified",
                        "quote_metric_raw": "",
                        "explanation": "stub",
                    }
                )
            return AssistResult(ok=True, data={"items": items}, model="test-model")
        return AssistResult(ok=False, error="unexpected")

    stub = create_autospec(assist_json, side_effect=_fake_assist)
    monkeypatch.setattr(numbers_mod, "assist_json", stub)
    monkeypatch.setattr(audit_mod, "assist_json", stub)

    await aaudit_draft(
        draft,
        thesis_doc=thesis_doc,
        use_llm_judge=True,
        user_id="local-dev-user",
    )
    assert max_in_flight == 8, f"Expected peak concurrency 8, observed {max_in_flight}"


@pytest.mark.asyncio
async def test_batch_judge_single_timeout_splits_in_half_and_retries_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a 50-figure batch times out, judge_figures_batch_with_llm splits into 25 + 25 and retries once.
    If a half still times out, it does not split a second time."""
    letters = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    tags = [letters[i // 26] + letters[i % 26] for i in range(50)]
    draft_lines = [f"3Q26 指标{tag} 为 {11 + i}.0 亿元。" for i, tag in enumerate(tags)]
    figs = extract_figures("\n".join(draft_lines))
    assert len(figs) == 50

    source_text = "；".join(f"3Q26 指标{tag} 为 {11 + i}.0 亿元" for i, tag in enumerate(tags))
    cands = [{"source_id": "E-SPLIT", "ref": "evidence:E-SPLIT", "kind": "evidence", "text": source_text}]
    batch_items = [(i, fig, cands) for i, fig in enumerate(figs)]

    # Scenario 1: 50 times out -> splits into 25 + 25 -> both succeed
    seen_sizes_1: list[int] = []

    async def _timeout_then_ok(
        task: str,
        instructions: str,
        payload: dict[str, Any],
        schema: dict[str, Any],
        **kwargs: Any,
    ) -> AssistResult:
        flist = payload.get("figures") or []
        seen_sizes_1.append(len(flist))
        if len(flist) == 50:
            return AssistResult(ok=False, error="TimeoutError: timed out", error_kind="timeout", model="m")
        return AssistResult(
            ok=True,
            data={
                "items": [
                    {
                        "id": f["id"],
                        "verdict": "supported",
                        "matched_source_id": "E-SPLIT",
                        "quote": f"3Q26 {f['metric']} 为 {f['raw']}",
                        "quote_number_raw": f["raw"],
                        "quote_metric_raw": f["metric"],
                        "explanation": "ok",
                    }
                    for f in flist
                ]
            },
            model="m",
        )

    monkeypatch.setattr(audit_mod, "assist_json", create_autospec(assist_json, side_effect=_timeout_then_ok))
    res1 = await judge_figures_batch_with_llm(
        batch_items,
        section_title="业绩",
        user_id="local-dev-user",
    )
    assert seen_sizes_1 == [50, 25, 25]
    assert len(res1) == 50
    assert all(bucket == "verified" for bucket, _ in res1.values())

    # Scenario 2: Always times out -> splits ONCE (50 -> 25 + 25) and stops, never recursing to 12/13
    seen_sizes_2: list[int] = []

    async def _always_timeout(
        task: str,
        instructions: str,
        payload: dict[str, Any],
        schema: dict[str, Any],
        **kwargs: Any,
    ) -> AssistResult:
        flist = payload.get("figures") or []
        seen_sizes_2.append(len(flist))
        return AssistResult(ok=False, error="TimeoutError: timed out", error_kind="timeout", model="m")

    monkeypatch.setattr(audit_mod, "assist_json", create_autospec(assist_json, side_effect=_always_timeout))
    res2 = await judge_figures_batch_with_llm(
        batch_items,
        section_title="业绩",
        user_id="local-dev-user",
    )
    assert seen_sizes_2 == [50, 25, 25]
    assert len(res2) == 50
    assert all(bucket == "uncertain" for bucket, _ in res2.values())


# ---------------------------------------------------------------------------
# 3. Incremental paragraph cache: editing 1 paragraph only re-audits that paragraph
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_incremental_paragraph_cache_only_reaudits_modified_paragraph(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After editing 1 paragraph out of 3, run_check_draft reuses the 2 unchanged paragraphs
    and sends ONLY the edited paragraph's figures to Step B and Step D."""
    monkeypatch.setenv("DALTON_AUDIT_CACHE_KEY", "unit-test-incremental-cache-key")

    class _BackendProto:
        async def aread_text(self, path: str) -> str | None: ...
        async def awrite_text(self, path: str, content: str) -> None: ...

    draft_v1 = (
        "# 深度点评\n\n"
        "## 第一节：收入\n"
        "3Q26 核心商业收入达到 650.0 亿元。\n\n"
        "## 第二节：利润\n"
        "3Q26 经营利润达到 85.0 亿元。\n\n"
        "## 第三节：现金流\n"
        "3Q26 自由现金流达到 42.0 亿元。\n"
    )
    draft_v2 = (
        "# 深度点评\n\n"
        "## 第一节：收入\n"
        "3Q26 核心商业收入达到 650.0 亿元。\n\n"
        "## 第二节：利润\n"
        "3Q26 经营利润修正为 91.5 亿元，利润表现超预期。\n\n"
        "## 第三节：现金流\n"
        "3Q26 自由现金流达到 42.0 亿元。\n"
    )
    thesis_doc = {
        "evidence": [
            {
                "id": "E-INC-01",
                "period": "3Q26",
                "fact": (
                    "3Q26 核心商业收入 650.0 亿元；"
                    "3Q26 经营利润 91.5 亿元；"
                    "3Q26 自由现金流 42.0 亿元。"
                ),
                "figures": [],
            }
        ]
    }
    files_store: dict[str, str] = {"drafts/review.md": draft_v1}
    backend = create_autospec(_BackendProto, instance=True)
    backend.aread_text.side_effect = lambda p: files_store.get(p)
    backend.awrite_text.side_effect = lambda p, c: files_store.__setitem__(p, c)

    monkeypatch.setattr(
        publish_svc,
        "verify_workspace_access",
        create_autospec(dalton_auth.verify_workspace_access, return_value={"workspace_id": "ws-1"}),
    )

    calls_log: list[tuple[str, list[str]]] = []

    async def _fake_assist(
        task: str,
        instructions: str,
        payload: dict[str, Any],
        schema: dict[str, Any],
        **kwargs: Any,
    ) -> AssistResult:
        if task == "audit.label_figures":
            raws = [f["raw"] for f in payload.get("extracted_figures") or []]
            calls_log.append((task, raws))
            return AssistResult(
                ok=True,
                data={
                    "items": [
                        {
                            "id": f["id"],
                            "metric": f.get("metric") or "",
                            "period": "3Q26",
                            "kind": "reported",
                        }
                        for f in payload.get("extracted_figures") or []
                    ],
                    "extra_figures": [],
                },
                model="test-model",
            )
        if task == "audit.judge":
            figs = payload.get("figures") or []
            raws = [f["raw"] for f in figs]
            calls_log.append((task, raws))
            items = []
            for f in figs:
                raw_v = f["raw"]
                quote_map = {
                    "650.0 亿元": ("核心商业收入", "3Q26 核心商业收入 650.0 亿元"),
                    "91.5 亿元": ("经营利润", "3Q26 经营利润 91.5 亿元"),
                    "42.0 亿元": ("自由现金流", "3Q26 自由现金流 42.0 亿元"),
                }
                if raw_v in quote_map:
                    m_raw, q_txt = quote_map[raw_v]
                    items.append(
                        {
                            "id": f["id"],
                            "verdict": "supported",
                            "matched_source_id": "E-INC-01",
                            "quote": q_txt,
                            "quote_number_raw": raw_v,
                            "quote_metric_raw": m_raw,
                            "explanation": "matched",
                        }
                    )
                else:
                    items.append(
                        {
                            "id": f["id"],
                            "verdict": "unverified",
                            "quote_metric_raw": "",
                            "explanation": "not found",
                        }
                    )
            return AssistResult(ok=True, data={"items": items}, model="test-model")
        return AssistResult(ok=False, error="unexpected")

    stub = create_autospec(assist_json, side_effect=_fake_assist)
    monkeypatch.setattr(numbers_mod, "assist_json", stub)
    monkeypatch.setattr(audit_mod, "assist_json", stub)

    # Round 1: audits all 3 paragraphs and writes cache sidecar next to .audit.md
    r1 = await publish_svc.run_check_draft(
        workspace_id="ws-1",
        draft_path="drafts/review.md",
        backend=backend,
        thesis_doc=thesis_doc,
        models_doc={},
        provenance_records={},
        use_llm_judge=True,
        user_id="local-dev-user",
    )
    assert r1["ok"] is True
    assert "drafts/review.audit.md" in files_store
    assert "drafts/review.audit.cache.json" in files_store
    assert r1["audit"]["matched"] == 2
    assert r1["audit"]["unverified"] == 1

    # Round 2: modify ONLY Section 2 paragraph; unchanged Sections 1 & 3 must NOT enter Step B or Step D
    calls_log.clear()
    files_store["drafts/review.md"] = draft_v2
    r2 = await publish_svc.run_check_draft(
        workspace_id="ws-1",
        draft_path="drafts/review.md",
        backend=backend,
        thesis_doc=thesis_doc,
        models_doc={},
        provenance_records={},
        use_llm_judge=True,
        user_id="local-dev-user",
    )
    assert r2["ok"] is True
    assert r2["audit"]["matched"] == 3
    assert r2["audit"]["unverified"] == 0
    assert r2["audit"]["labeling"].get("cached_figures", 0) == 2

    label_raws = [r for t, raws in calls_log if t == "audit.label_figures" for r in raws]
    judge_raws = [r for t, raws in calls_log if t == "audit.judge" for r in raws]
    assert label_raws == ["91.5 亿元"], f"Only edited paragraph should be labeled, got {label_raws}"
    assert judge_raws == ["91.5 亿元"], f"Only edited paragraph should be judged, got {judge_raws}"


# ---------------------------------------------------------------------------
# 4. Skip rules: dates, years, quarter tags, citations, section numbers,
#    rankings, and call times never enter the LLM
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_skip_rules_exclude_non_verifiable_numbers_from_extraction_and_llm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit non-data tokens (dates, years, quarter labels, [引用N], section numbers,
    tickers, EX-99.1 exhibit codes, and earnings call times) are skipped and never sent to LLM;
    rankings (e.g. Top 10) are NOT hard-skipped and are left for paragraph-level LLM judgment."""
    assert normalize_period("FY26Q3") == "3Q26"
    assert normalize_period("FY2026Q3") == "3Q26"
    assert normalize_period("3QFY26") == "3Q26"
    assert normalize_period("2026年三季度") == "3Q26"

    draft = (
        "# 1.2 美团（3690.HK）FY26Q3 深度点评\n\n"
        "## 2.1 业绩回顾\n"
        "本报告发布于 2026-11-30（2026年11月30日，Nov 30, 2026），覆盖 2025-2027E 财年与 3Q26、FY2026、Q3 2026，附件见 EX-99.1。\n"
        "业绩电话会于北京时间 20:00（8:00 AM ET / 晚上 8 点 30 分 / UTC+8）召开，详见第 3.2 节、Section 4.1、表 2 及图 15，参考 [引用1] 与 [引用12]。\n"
        "3Q26 GAAP 营业利润为 8.45 亿元 [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-SKIP-01\n"
        "[引用12]: evidence:E-SKIP-01\n"
    )
    figs = extract_figures(draft)
    assert [f.raw for f in figs] == ["8.45 亿元"]

    sent_raws: list[str] = []

    async def _capture_assist(
        task: str,
        instructions: str,
        payload: dict[str, Any],
        schema: dict[str, Any],
        **kwargs: Any,
    ) -> AssistResult:
        for f in payload.get("extracted_figures") or payload.get("figures") or []:
            sent_raws.append(str(f.get("raw") or ""))
        if task == "audit.label_figures":
            return AssistResult(ok=True, data={"items": [], "extra_figures": []}, model="m")
        return AssistResult(ok=True, data={"items": []}, model="m")

    stub = create_autospec(assist_json, side_effect=_capture_assist)
    monkeypatch.setattr(numbers_mod, "assist_json", stub)
    monkeypatch.setattr(audit_mod, "assist_json", stub)

    thesis_doc = {
        "evidence": [
            {
                "id": "E-SKIP-01",
                "period": "3Q26",
                "fact": "3Q26 GAAP 营业利润为 845.0 CNY_mn。",
                "figures": [
                    {"metric": "GAAP 营业利润", "value": 845.0, "unit": "CNY_mn", "period": "3Q26"}
                ],
            }
        ]
    }
    res = await aaudit_draft(
        draft,
        thesis_doc=thesis_doc,
        use_llm_judge=True,
        user_id="local-dev-user",
    )
    assert res.passed
    assert res.matched == 1
    assert sent_raws == [], f"Skipped tokens or pre-matched figure should not enter LLM, got {sent_raws}"


# ---------------------------------------------------------------------------
# 5. Report readability (unverified reason breakdown) & check_draft signature
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_audit_report_categorizes_unverified_reasons_and_preserves_summary_and_signature() -> None:
    """Audit report separates unverified into 来源里没有该项 / 无脚注 / 来源不可读,
    keeps one-line summary format, and keeps check_draft tool signature unchanged."""
    thesis_doc = {
        "evidence": [
            {
                "id": "E-RPT-01",
                "period": "3Q26",
                "fact": "3Q26 总营收 2210.0 CNY_mn。",
                "figures": [
                    {"metric": "总营收", "value": 2210.0, "unit": "CNY_mn", "period": "3Q26"}
                ],
            }
        ]
    }
    draft = (
        "# 报告可读性测试\n\n"
        "3Q26 总营收指引中点较一致预期差异 2.8% [引用1]。\n"
        "3Q26 资本开支达到 120 亿元。\n"
        "3Q26 净利润达到 50 亿元 [引用9]。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-RPT-01\n"
    )
    res = await aaudit_draft(
        draft,
        thesis_doc=thesis_doc,
        use_llm_judge=False,
        user_id="local-dev-user",
    )
    assert len(res.contradicted) == 0
    assert len(res.unverified) == 3
    by_reason = res.to_dict()["unverified_by_reason"]
    assert by_reason == {
        "来源里没有该项": 1,
        "无脚注": 1,
        "来源不可读": 1,
    }

    md = render_audit_md(res, draft_path="drafts/rpt.md")
    assert "**未核实原因分类**：来源里没有该项 1 / 无脚注 1 / 来源不可读 1" in md
    assert "未核实：来源里没有该项" in md
    assert "未核实：无脚注" in md
    assert "未核实：来源不可读" in md

    summary = res.summary_line("drafts/rpt.audit.md")
    assert summary == "共 3 个数字：已核实 0 / 冲突 0 / 未核实 3 / 不需核实 0 → drafts/rpt.audit.md"

    # check_draft tool signature stays unchanged
    sig = inspect.signature(check_draft.coroutine)
    assert list(sig.parameters.keys())[:2] == ["draft_path", "facts_path"]
