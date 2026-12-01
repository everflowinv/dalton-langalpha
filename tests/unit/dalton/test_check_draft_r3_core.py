"""Round 3 core rules & Codex review counterexample tests for `check_draft`.

Every Codex High (1–6) and Medium issue has at least one dedicated counterexample test
asserting that invalid claims are NEVER marked verified and real conflicts are NEVER swallowed.
All test doubles use `unittest.mock.create_autospec`.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import create_autospec

import pytest

from src.dalton.llm.assist import AssistResult, assist_json
from src.dalton.publish import audit as audit_mod
from src.dalton.publish import numbers as numbers_mod
from src.dalton.publish.audit import (
    _split_judge_batches_by_budget,
    aaudit_draft,
    render_audit_md,
    verify_llm_judge_verdict,
)
from src.dalton.publish.match import retrieve_candidate_sources
from src.dalton.publish.numbers import ExtractedFigure, extract_figures


# ---------------------------------------------------------------------------
# Codex High #1: Direct same-caliber conflict ALWAYS overrides derived;
#                derived requires explicit anchored operands & matching units/periods
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_codex_high1_direct_conflict_never_overridden_by_coincidental_ratio() -> None:
    """Draft claims overseas revenue share is 20% while cited evidence states 35%;
    a separate table in the same section has 20 亿元 and 100 亿元.
    Must report `source_conflict`, never mark verified via 20/100 or downgrade to unverified."""
    thesis_doc = {
        "evidence": [
            {
                "id": "E-OVERSEAS",
                "period": "FY2025",
                "fact": "FY2025 海外收入占比为 35%。",
                "figures": [
                    {"metric": "海外收入占比", "value": 35.0, "unit": "pct", "period": "FY2025"}
                ],
            },
            {
                "id": "E-TABLE",
                "period": "FY2025",
                "fact": "FY2025 收入为 20 亿元，现金为 100 亿元。",
                "figures": [
                    {"metric": "营业收入", "value": 20.0, "unit": "CNY_100mn", "period": "FY2025"},
                    {"metric": "现金", "value": 100.0, "unit": "CNY_100mn", "period": "FY2025"},
                ],
            },
        ]
    }
    draft = (
        "## 业务结构\n\n"
        "FY2025 海外收入占比为 20% [引用1]。\n\n"
        "| 指标 | FY2025 |\n"
        "|---|---|\n"
        "| 营业收入（亿元） | 20 [引用2] |\n"
        "| 现金（亿元） | 100 [引用2] |\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-OVERSEAS\n"
        "[引用2]: evidence:E-TABLE\n"
    )
    res = await aaudit_draft(
        draft, thesis_doc=thesis_doc, use_llm_judge=False, user_id="local-dev-user"
    )
    assert len(res.contradicted) == 1, f"Expected direct conflict on 20%, got {res.to_dict()}"
    assert res.contradicted[0]["raw"] == "20%"
    assert res.contradicted[0]["reason"] == "source_conflict"
    assert not any(m["raw"] == "20%" for m in res.matches)


@pytest.mark.asyncio
async def test_codex_high1_bp_diff_rejects_unrelated_tax_rate_and_market_share() -> None:
    """Gross margin YoY change 200bp must NOT verify from FY2024 tax rate 17% and FY2025 market share 15%,
    neither deterministically nor when proposed by the LLM judge."""
    thesis_doc = {
        "evidence": [
            {
                "id": "E-MIXED",
                "fact": "FY2024 有效税率为 17%，FY2025 市占率为 15%。",
                "figures": [
                    {"metric": "有效税率", "value": 17.0, "unit": "pct", "period": "FY2024"},
                    {"metric": "市占率", "value": 15.0, "unit": "pct", "period": "FY2025"},
                ],
            }
        ]
    }
    draft = (
        "## 盈利能力\n\n"
        "FY2025 毛利率同比变动 200bp [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-MIXED\n"
    )
    res = await aaudit_draft(
        draft, thesis_doc=thesis_doc, use_llm_judge=False, user_id="local-dev-user"
    )
    assert res.matched == 0
    assert len(res.unverified) == 1

    fig = extract_figures(draft)[0]
    cands = [{"source_id": "E-MIXED", "kind": "evidence", "text": "FY2024 有效税率为 17%，FY2025 市占率为 15%。"}]
    bucket, _ = verify_llm_judge_verdict(
        fig,
        {
            "verdict": "derived",
            "formula": "bp_diff",
            "quote_metric_raw": "毛利率同比变动",
            "operands": [
                {"source_id": "E-MIXED", "quote": "FY2024 有效税率为 17%", "quote_number_raw": "17%", "quote_metric_raw": "有效税率", "period": "FY2024"},
                {"source_id": "E-MIXED", "quote": "FY2025 市占率为 15%", "quote_number_raw": "15%", "quote_metric_raw": "市占率", "period": "FY2025"},
            ],
            "explanation": "17% - 15% = 200bp",
        },
        cands,
    )
    assert bucket == "uncertain"

    # Missing operand also stays uncertain
    bucket_missing, _ = verify_llm_judge_verdict(
        fig,
        {
            "verdict": "derived",
            "formula": "bp_diff",
            "quote_metric_raw": "毛利率同比变动",
            "operands": [
                {"source_id": "E-MIXED", "quote": "FY2025 市占率为 15%", "quote_number_raw": "15%", "quote_metric_raw": "市占率", "period": "FY2025"},
            ],
            "explanation": "missing prior operand",
        },
        cands,
    )
    assert bucket_missing == "uncertain"


# ---------------------------------------------------------------------------
# Codex High #2: Symmetric caliber threshold for BOTH support and conflict
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_codex_high2_guidance_must_not_verify_against_actual_and_must_flag_conflict() -> None:
    """Draft claims guidance revenue is 100 亿港元; cited source has actual revenue 100 亿港元
    and guidance revenue 80 亿港元. Must NOT match actual 100; must flag conflict against guidance 80."""
    thesis_doc = {
        "evidence": [
            {
                "id": "E-GUID",
                "period": "FY2025",
                "fact": "FY2025 实际营收 100 亿港元，管理层指引营收 80 亿港元。",
                "figures": [
                    {"metric": "实际营收", "value": 100.0, "unit": "HKD_100mn", "period": "FY2025"},
                    {"metric": "管理层指引营收", "value": 80.0, "unit": "HKD_100mn", "period": "FY2025"},
                ],
            }
        ]
    }
    draft = (
        "## 业绩指引\n\n"
        "FY2025 管理层指引营收为 100 亿港元 [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-GUID\n"
    )
    res = await aaudit_draft(
        draft, thesis_doc=thesis_doc, use_llm_judge=False, user_id="local-dev-user"
    )
    assert res.matched == 0, f"Guidance must not match actual revenue: {res.matches}"
    assert len(res.contradicted) == 1
    assert res.contradicted[0]["reason"] == "source_conflict"


@pytest.mark.asyncio
async def test_codex_high2_model_cell_different_metric_same_value_must_not_verify() -> None:
    """Draft claims WACC 10% citing a model cell whose metric is 税率 10% -> must NOT verify."""
    model_cells = {
        "model/dcf.xlsx#Assumptions!B4": {
            "metric": "税率",
            "value": 10.0,
            "unit": "pct",
            "period": "FY2025",
        }
    }
    draft = (
        "## 估值假设\n\n"
        "FY2025 WACC 为 10% [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: model:model/dcf.xlsx#Assumptions!B4\n"
    )
    res = await aaudit_draft(
        draft, model_cells=model_cells, use_llm_judge=False, user_id="local-dev-user"
    )
    assert res.matched == 0, f"Tax rate cell must not verify WACC: {res.matches}"
    assert len(res.unverified) == 1


# ---------------------------------------------------------------------------
# Codex High #3: Single-position quote anchoring (blocks period/metric/table splicing)
# ---------------------------------------------------------------------------


def test_codex_high3_quote_anchoring_blocks_period_metric_and_table_splicing() -> None:
    """Source + table header/clause + metric + period + number must lie at ONE verbatim position."""
    fig_rev_25 = ExtractedFigure(
        id="F-001",
        raw="100 亿元",
        value=100.0,
        decimals=0,
        unit="CNY_100mn",
        scale=1e8,
        currency="CNY",
        metric="营业收入",
        period="FY2025",
        label_hint="reported",
        location={"line": 3, "sentence": "FY2025 营业收入为 100 亿元。"},
    )

    # 1. Cross-period splicing in prose: FY2024 has 100 亿, FY2025 has 300 亿
    quote_periods = "FY2024 营业收入 100 亿元，FY2025 营业收入 300 亿元。"
    cands_p = [{"source_id": "E-P", "kind": "evidence", "text": quote_periods}]
    b_sup, _ = verify_llm_judge_verdict(
        fig_rev_25,
        {
            "verdict": "supported",
            "matched_source_id": "E-P",
            "quote": quote_periods,
            "quote_number_raw": "100 亿元",
            "quote_metric_raw": "营业收入",
            "explanation": "matched 100",
        },
        cands_p,
    )
    assert b_sup == "uncertain", "Cross-period spliced quote must NOT verify"

    # Same-position contradicted on FY2025 300 亿元 IS accepted
    b_con, _ = verify_llm_judge_verdict(
        fig_rev_25,
        {
            "verdict": "contradicted",
            "matched_source_id": "E-P",
            "quote": quote_periods,
            "quote_number_raw": "300 亿元",
            "quote_metric_raw": "营业收入",
            "explanation": "FY2025 revenue is 300 亿元, not 100 亿元",
        },
        cands_p,
    )
    assert b_con == "contradicted"

    # 2. Cross-metric splicing in prose: FY2025 revenue 300 亿, gross profit 100 亿
    quote_metrics = "FY2025 营业收入 300 亿元，毛利 100 亿元。"
    cands_m = [{"source_id": "E-M", "kind": "evidence", "text": quote_metrics}]
    b_met, _ = verify_llm_judge_verdict(
        fig_rev_25,
        {
            "verdict": "supported",
            "matched_source_id": "E-M",
            "quote": quote_metrics,
            "quote_number_raw": "100 亿元",
            "quote_metric_raw": "营业收入",
            "explanation": "spliced metric",
        },
        cands_m,
    )
    assert b_met == "uncertain", "Cross-metric spliced quote must NOT verify"

    # 3. Table-header splicing: FY2024 column is 100 亿, FY2025 column is 300 亿
    quote_table = "| 指标 | FY2024 | FY2025 |\n|---|---|---|\n| 营业收入（亿元） | 100 | 300 |"
    cands_t = [{"source_id": "E-T", "kind": "evidence", "text": quote_table}]
    b_tbl, _ = verify_llm_judge_verdict(
        fig_rev_25,
        {
            "verdict": "supported",
            "matched_source_id": "E-T",
            "quote": quote_table,
            "quote_number_raw": "100",
            "quote_metric_raw": "营业收入",
            "explanation": "wrong column",
        },
        cands_t,
    )
    assert b_tbl == "uncertain", "Wrong table column must NOT verify"


# ---------------------------------------------------------------------------
# Codex High #4: Assumption tag scopes ONLY to its number; model cell conflicts preserved
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_codex_high4_assumption_tag_single_number_and_model_cell_conflict() -> None:
    """In '毛利率 30%，本方假设折现率 8% [assumption]', 8% is exempt while 30% is audited;
    a figure citing a model cell with a differing value MUST report source_conflict."""
    draft_assump = (
        "## 盈利与估值\n\n"
        "FY2025 毛利率 30%，本方假设折现率 8% [assumption]。\n"
    )
    figs = extract_figures(draft_assump)
    by_raw = {f.raw: f for f in figs}
    assert by_raw["8%"].exempt is True
    assert by_raw["30%"].exempt is False

    # Model cell conflict must never be swallowed into exempt or missing_annotation
    model_cells = {
        "model/dcf.xlsx#Summary!B5": {
            "metric": "WACC",
            "value": 12.0,
            "unit": "pct",
            "period": "FY2025",
        }
    }
    draft_model = (
        "## 估值模型\n\n"
        "FY2025 WACC 为 10% [model-derived] [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: model:model/dcf.xlsx#Summary!B5\n"
    )
    res = await aaudit_draft(
        draft_model, model_cells=model_cells, use_llm_judge=False, user_id="local-dev-user"
    )
    assert len(res.contradicted) == 1, f"Model cell conflict was swallowed: {res.to_dict()}"
    assert res.contradicted[0]["raw"] == "10%"
    assert res.contradicted[0]["reason"] == "source_conflict"


# ---------------------------------------------------------------------------
# Codex High #5: Preserve unit-bearing ranges/nodes, endpoint comparison, explicit sign
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_codex_high5_ranges_process_node_endpoint_comparison_and_explicit_sign() -> None:
    """8-12 亿港元 and 3nm are extracted; overlapping ranges 10～20 vs 18～22 conflict;
    explicit negative −15% never matches +15%."""
    # 1. Extraction preserves 8-12 亿港元 (not skipped as short date) and 3nm (not hard-skipped)
    extract_draft = (
        "## 行业与指引\n\n"
        "FY2025 资本开支指引 8-12 亿港元，先进制程 3nm 良率提升，公司位列 Top 10。\n"
        "详见 EX-99.1（0700.HK，截至 10-12）。\n"
    )
    figs = extract_figures(extract_draft)
    raws = [f.raw for f in figs]
    assert any("8-12" in r for r in raws), f"Range 8-12 亿港元 was dropped: {raws}"
    rng_fig = next(f for f in figs if "8-12" in f.raw)
    assert rng_fig.location.get("range_low") == 8.0
    assert rng_fig.location.get("range_high") == 12.0
    assert any(r == "3nm" for r in raws), f"3nm was hard-skipped: {raws}"
    assert "10" in raws, f"Top 10 should not be hard-skipped: {raws}"
    assert not any("99.1" in r or "0700" in r or "12" == r for r in raws), f"Explicit non-data leaked: {raws}"

    # 2. Overlapping ranges 10～20 亿港元 vs 18～22 亿港元 MUST conflict (endpoint-by-endpoint)
    thesis_rng = {
        "evidence": [
            {
                "id": "E-RNG-DIFF",
                "period": "FY2025",
                "fact": "FY2025 资本开支指引 18～22 亿港元。",
                "figures": [],
            },
            {
                "id": "E-RNG-SAME",
                "period": "FY2025",
                "fact": "FY2025 资本开支指引 10～20 亿港元。",
                "figures": [],
            },
            {
                "id": "E-SIGN",
                "period": "FY2025",
                "fact": "FY2025 营业收入同比增速为 +15%。",
                "figures": [
                    {"metric": "营业收入同比增速", "value": 15.0, "unit": "pct", "period": "FY2025"}
                ],
            },
        ]
    }
    draft_cmp = (
        "## 对比\n\n"
        "FY2025 资本开支指引 10～20 亿港元 [引用1]。\n"
        "FY2025 资本开支指引 10～20 亿港元 [引用2]。\n"
        "FY2025 营业收入同比下降 −15% [引用3]。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-RNG-DIFF\n"
        "[引用2]: evidence:E-RNG-SAME\n"
        "[引用3]: evidence:E-SIGN\n"
    )
    res = await aaudit_draft(
        draft_cmp, thesis_doc=thesis_rng, use_llm_judge=False, user_id="local-dev-user"
    )
    assert res.matched == 1
    assert res.matches[0]["ref"] == "E-RNG-SAME"
    conflict_raws = {c["raw"] for c in res.contradicted}
    assert "10～20 亿港元" in conflict_raws, f"Overlapping range should conflict: {res.to_dict()}"
    assert "−15%" in conflict_raws, f"Explicit −15% vs +15% must conflict: {res.to_dict()}"


# ---------------------------------------------------------------------------
# Codex High #6: Candidate ranking (citation -> metric/period/subject -> value last)
#                & token-budgeted batching without 5-candidate truncation
# ---------------------------------------------------------------------------


def test_codex_high6_candidate_ranking_and_token_budget_batching() -> None:
    """5 cross-period/cross-metric records with matching value 100 must rank AFTER
    1 same-metric/same-period conflicting record with value 80; batches split by token budget."""
    fig = ExtractedFigure(
        id="F-001",
        raw="100 亿元",
        value=100.0,
        decimals=0,
        unit="CNY_100mn",
        scale=1e8,
        currency="CNY",
        metric="营业收入",
        period="FY2025",
        label_hint="reported",
        location={"line": 3, "sentence": "FY2025 营业收入为 100 亿元。"},
    )
    evidence_list = [
        {
            "id": f"E-NOISE-{i}",
            "period": "FY2022",
            "fact": f"FY2022 研发费用为 100 亿元（记录 {i}）。",
            "figures": [{"metric": "研发费用", "value": 100.0, "unit": "CNY_100mn", "period": "FY2022"}],
        }
        for i in range(5)
    ]
    evidence_list.append(
        {
            "id": "E-TRUE-CONFLICT",
            "period": "FY2025",
            "fact": "FY2025 营业收入为 80 亿元。",
            "figures": [{"metric": "营业收入", "value": 80.0, "unit": "CNY_100mn", "period": "FY2025"}],
        }
    )
    cands = retrieve_candidate_sources(fig, thesis_doc={"evidence": evidence_list})
    assert cands, "Expected candidate sources"
    assert cands[0]["source_id"] == "E-TRUE-CONFLICT", (
        f"Same-metric/same-period conflict source must rank first, got {[c['source_id'] for c in cands]}"
    )

    # Token budget splits oversized batches instead of dropping candidates
    big_items = [
        (i, fig, [{"source_id": f"E-{i}", "text": "x" * 9000}])
        for i in range(10)
    ]
    batches = _split_judge_batches_by_budget(big_items, max_items=50, token_budget=10000)
    assert len(batches) >= 3
    assert sum(len(b) for b in batches) == 10


# ---------------------------------------------------------------------------
# Codex Medium: Failed / timed-out / omitted paragraphs are NEVER cached
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_codex_medium_transient_error_not_cached_and_rejudged_next_round(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When assist_json fails with ConnectError on round 1, that paragraph is NOT written to
    the paragraph cache and MUST be re-queued on round 2 even if draft & sources are unchanged."""
    thesis_doc = {
        "evidence": [
            {
                "id": "E-REV",
                "period": "FY2025",
                "fact": "FY2025 营业收入为 500 亿元。",
                "figures": [{"metric": "营业收入", "value": 500.0, "unit": "CNY_100mn", "period": "FY2025"}],
            },
            {
                "id": "E-GP",
                "period": "FY2025",
                "fact": "FY2025 毛利润为 200 亿元。",
                "figures": [{"metric": "毛利润", "value": 200.0, "unit": "CNY_100mn", "period": "FY2025"}],
            },
        ]
    }
    draft = (
        "## 核心财务\n\n"
        "FY2025 营业收入达到 500 亿元 [引用1]。\n\n"
        "FY2025 毛利润达到 200 亿元。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-REV\n"
    )

    round_num = 1
    judged_by_round: dict[int, list[str]] = {1: [], 2: []}

    async def _flaky_assist(
        task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kwargs: Any
    ) -> AssistResult:
        if task == "audit.label_figures":
            return AssistResult(
                ok=True,
                data={
                    "items": [
                        {"id": f["id"], "metric": f.get("metric") or "毛利润", "period": "FY2025", "unit": "CNY_100mn", "kind": "reported"}
                        for f in payload.get("extracted_figures") or []
                    ],
                    "extra_figures": [],
                },
                model="test-model",
            )
        figs = payload.get("figures") or []
        judged_by_round[round_num].extend(f["raw"] for f in figs)
        if round_num == 1:
            return AssistResult(ok=False, error="ConnectError: upstream reset", model="test-model")
        return AssistResult(
            ok=True,
            data={
                "items": [
                    {
                        "id": f["id"],
                        "verdict": "supported",
                        "matched_source_id": "E-GP",
                        "quote": "FY2025 毛利润为 200 亿元。",
                        "quote_number_raw": "200 亿元",
                        "quote_metric_raw": "毛利润",
                        "explanation": "exact match",
                    }
                    for f in figs
                ]
            },
            model="test-model",
        )

    stub = create_autospec(assist_json, side_effect=_flaky_assist)
    monkeypatch.setattr(numbers_mod, "assist_json", stub)
    monkeypatch.setattr(audit_mod, "assist_json", stub)

    res1 = await aaudit_draft(draft, thesis_doc=thesis_doc, use_llm_judge=True, user_id="local-dev-user")
    assert res1.matched == 1
    assert res1.unjudged_this_round_count == 1
    assert judged_by_round[1] == ["200 亿元"]
    # Footnoted paragraph (500 亿元) IS cached; failed paragraph (200 亿元) MUST NOT be cached
    cached_raws = [
        f["raw"]
        for entry in (res1.paragraph_cache or {}).get("paragraphs", {}).values()
        for f in entry.get("figures", [])
    ]
    assert "500 亿元" in cached_raws
    assert "200 亿元" not in cached_raws

    round_num = 2
    res2 = await aaudit_draft(
        draft,
        thesis_doc=thesis_doc,
        use_llm_judge=True,
        previous_paragraph_cache=res1.paragraph_cache,
        user_id="local-dev-user",
    )
    assert judged_by_round[2] == ["200 亿元"], "Failed paragraph must be re-judged on round 2"
    assert res2.matched == 2
    assert res2.passed


# ---------------------------------------------------------------------------
# Preserved features: merged broken refs, top-20 cap, structured reasons
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_preserved_merged_broken_refs_and_top_20_cap() -> None:
    """Broken references collapse into a single summary line using structured `broken_ref_keys`,
    and the top high-confidence issue table is capped at 20 rows."""
    lines = ["## 执行摘要", ""]
    for i in range(1, 26):
        lines.append(f"FY2025 指标{i} 为 {100 + i} 亿元。")
    lines.append("FY2025 营业收入为 50 亿元 [引用1]。")
    lines.append("FY2025 净利润为 10 亿元 [引用1]。")
    lines.append("")
    lines.append("## 引用")
    lines.append("[引用1]: evidence:E-MISSING-KEY")
    draft = "\n".join(lines) + "\n"

    res = await aaudit_draft(
        draft, thesis_doc={"evidence": []}, use_llm_judge=False, user_id="local-dev-user"
    )
    assert res.broken_ref_keys == ["evidence:E-MISSING-KEY"]
    assert len(res.broken_ref_items) == 2
    assert len(res.high_confidence_issues(limit=20)) == 20

    md = render_audit_md(res, draft_path="drafts/test.md")
    assert "引用失效（合并 1 条，共 2 个数字受影响；未核实：来源不可读）" in md
    assert "`evidence:E-MISSING-KEY`" in md
    assert "最多 20 条" in md
