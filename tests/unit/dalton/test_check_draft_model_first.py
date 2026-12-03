"""Round 4 model-first `check_draft` & `publish_report` tests.

Covers:
- All 8 Codex R3 High counterexamples + Codex R3 Medium (never marked verified / never misclassified as missing)
- Mechanical verification unit tests (verbatim quote, unit conversion, .xlsx ratio/headers, range endpoints,
  direction signs, derived formula arithmetic, extraction of bare <10 and unit-bearing 4-digit numbers)
- Paragraph & whole-draft signed cache invalidation (upstream period cue, cited source, uncited workspace
  source, HMAC tamper, failure/timeout/missing-item/uncertain exclusion)
- `publish_report` shared audit & Design §7.3 blocking policy (blocks contradicted/unverified, passes uncertain)
- Top-20 high-confidence cap and merged broken reference summary

All test doubles use `unittest.mock.create_autospec`.
"""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from typing import Any
from unittest.mock import create_autospec

import pytest

from src.dalton import auth as dalton_auth
from src.dalton.llm.assist import AssistResult, assist_json
from src.dalton.publish import audit as audit_mod
from src.dalton.publish import service as publish_svc
from src.dalton.publish.audit import (
    _build_judge_batch_payload,
    _estimate_json_tokens,
    _split_judge_batches_by_budget,
    aaudit_draft,
    render_audit_md,
    try_load_reusable_audit_from_md,
    verify_llm_judge_verdict,
)
from src.dalton.publish.match import (
    read_model_cell,
    retrieve_candidate_sources,
    values_within_tolerance,
)
from src.dalton.publish.numbers import ExtractedFigure, extract_figures


def _make_stub_judge(monkeypatch: pytest.MonkeyPatch, fn: Any) -> Any:
    stub = create_autospec(assist_json, side_effect=fn)
    monkeypatch.setattr(audit_mod, "assist_json", stub)
    return stub


# ---------------------------------------------------------------------------
# Codex R3 High #1: No auto-pairing of unrelated operands (20/100, tax rate bp)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_codex_r3_h1_unrelated_operands_never_verified_and_real_conflict_caught(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same line has 营收 20 亿, 现金 100 亿, and 海外收入占比 20% [引用1] (source says 35%).
    Must NEVER auto-verify 20% via 20/100; model-first catches source_conflict on 20%."""
    thesis_doc = {
        "evidence": [
            {
                "id": "E-OVERSEAS",
                "period": "FY2025",
                "fact": "FY2025 海外收入占比为 35%。",
                "figures": [{"metric": "海外收入占比", "value": 35.0, "unit": "pct", "period": "FY2025"}],
            },
            {
                "id": "E-REV-CASH",
                "period": "FY2025",
                "fact": "FY2025 营收 20 亿元，现金 100 亿元。",
                "figures": [
                    {"metric": "营业收入", "value": 20.0, "unit": "CNY_100mn", "period": "FY2025"},
                    {"metric": "现金", "value": 100.0, "unit": "CNY_100mn", "period": "FY2025"},
                ],
            },
        ]
    }
    draft = (
        "## 业务结构\n\n"
        "FY2025 营收 20 亿元 [引用2]，现金 100 亿元 [引用2]，海外收入占比 20% [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-OVERSEAS\n"
        "[引用2]: evidence:E-REV-CASH\n"
    )
    # Without LLM judge, 20% is never auto-paired as 20/100
    res_no_llm = await aaudit_draft(draft, thesis_doc=thesis_doc, use_llm_judge=False, user_id="local-dev-user")
    assert not any(m["raw"] == "20%" for m in res_no_llm.matches)

    async def _judge(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        items = []
        for f in payload["figures"]:
            if f["raw"] == "20%":
                items.append({
                    "id": f["id"], "verdict": "contradicted", "matched_source_id": "E-OVERSEAS",
                    "quote": "FY2025 海外收入占比为 35%。", "quote_number_raw": "35%",
                    "explanation": "来源海外收入占比为 35%，与 20% 冲突",
                })
            elif f["raw"] == "20 亿元":
                items.append({
                    "id": f["id"], "verdict": "supported", "matched_source_id": "E-REV-CASH",
                    "quote": "FY2025 营收 20 亿元", "quote_number_raw": "20 亿元", "explanation": "ok",
                })
            else:
                items.append({
                    "id": f["id"], "verdict": "supported", "matched_source_id": "E-REV-CASH",
                    "quote": "现金 100 亿元", "quote_number_raw": "100 亿元", "explanation": "ok",
                })
        return AssistResult(ok=True, data={"items": items}, model="m")

    _make_stub_judge(monkeypatch, _judge)
    res = await aaudit_draft(draft, thesis_doc=thesis_doc, use_llm_judge=True, user_id="local-dev-user")
    assert res.matched == 2
    assert len(res.contradicted) == 1
    assert res.contradicted[0]["raw"] == "20%"
    assert res.contradicted[0]["reason"] == "source_conflict"
    assert not any(m["raw"] == "20%" for m in res.matches)

    # Two periods of tax rate (17% and 15%) must never verify gross margin +200bp;
    # source actually shows gross margin only rose 50bp (30.0% -> 30.5%) -> conflict or uncertain, NEVER verified or missing
    thesis_tax = {
        "evidence": [
            {
                "id": "E-TAX",
                "fact": "FY2024 有效税率 17%，FY2025 有效税率 15%；FY2024 毛利率 30.0%，FY2025 毛利率 30.5%，毛利率同比提升 50bp。",
                "figures": [],
            }
        ]
    }
    draft_bp = "## 盈利\n\nFY2025 毛利率同比提升 200bp [引用1]。\n\n## 引用\n[引用1]: evidence:E-TAX\n"

    # Without LLM judge, tax rate 17% - 15% = 200bp is never auto-paired
    res_bp_no_llm = await aaudit_draft(draft_bp, thesis_doc=thesis_tax, use_llm_judge=False, user_id="local-dev-user")
    assert res_bp_no_llm.matched == 0

    async def _judge_bp_conflict(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        return AssistResult(
            ok=True,
            data={
                "items": [
                    {
                        "id": f["id"],
                        "verdict": "contradicted",
                        "matched_source_id": "E-TAX",
                        "quote": "毛利率同比提升 50bp。",
                        "quote_number_raw": "50bp",
                        "direction": 1,
                        "quote_direction": 1,
                        "explanation": "来源毛利率同比提升 50bp，与 200bp 冲突",
                    }
                    for f in payload["figures"]
                ]
            },
            model="m",
        )

    _make_stub_judge(monkeypatch, _judge_bp_conflict)
    res_bp = await aaudit_draft(draft_bp, thesis_doc=thesis_tax, use_llm_judge=True, user_id="local-dev-user")
    assert res_bp.matched == 0
    assert len(res_bp.contradicted) == 1
    assert len(res_bp.unverified) == 0

    # If model wrongly tries derived with mismatched arithmetic (30.5% - 30.0% = +50bp != 200bp) -> uncertain, NEVER verified
    async def _judge_bp_bad_derived(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        return AssistResult(
            ok=True,
            data={
                "items": [
                    {
                        "id": f["id"],
                        "verdict": "derived",
                        "quote_number_raw": None,
                        "formula": "bp_diff",
                        "operands": [
                            {"source_id": "E-TAX", "quote": "FY2025 毛利率 30.5%", "quote_number_raw": "30.5%"},
                            {"source_id": "E-TAX", "quote": "FY2024 毛利率 30.0%", "quote_number_raw": "30.0%"},
                        ],
                        "explanation": "毛利率变动",
                    }
                    for f in payload["figures"]
                ]
            },
            model="m",
        )

    _make_stub_judge(monkeypatch, _judge_bp_bad_derived)
    res_bp_unc = await aaudit_draft(draft_bp, thesis_doc=thesis_tax, use_llm_judge=True, user_id="local-dev-user")
    assert res_bp_unc.matched == 0
    assert len(res_bp_unc.uncertain) == 1
    assert len(res_bp_unc.unverified) == 0


# ---------------------------------------------------------------------------
# Codex R3 High #2: Cross-entity & cross-segment must NOT verify
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_codex_r3_h2_cross_entity_and_cross_segment_never_verified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """'FY2025 美团营收 100 亿元' citing '京东营收 100 亿元，美团营收 300 亿元' must report conflict,
    never verified via JD's 100; '国内收入占比 40%' vs '海外收入占比 40%，国内收入占比 60%' must report conflict
    (and omitting quote_number_raw must become uncertain, NEVER verified or missing)."""
    thesis_doc = {
        "evidence": [
            {"id": "E-ENTITY", "period": "FY2025", "fact": "FY2025 京东营收 100 亿元，美团营收 300 亿元。", "figures": []},
            {"id": "E-SEG", "period": "FY2025", "fact": "FY2025 海外收入占比为 40%，国内收入占比为 60%。", "figures": []},
        ]
    }
    draft = (
        "## 同业与分部\n\n"
        "FY2025 美团营收 100 亿元 [引用1]。\n"
        "FY2025 国内收入占比 40% [引用2]。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-ENTITY\n"
        "[引用2]: evidence:E-SEG\n"
    )
    # Deterministic path must NOT auto-verify either figure
    res_no_llm = await aaudit_draft(draft, thesis_doc=thesis_doc, use_llm_judge=False, user_id="local-dev-user")
    assert res_no_llm.matched == 0

    async def _judge(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        items = []
        for f in payload["figures"]:
            if f["raw"] == "100 亿元":
                items.append({
                    "id": f["id"], "verdict": "contradicted", "matched_source_id": "E-ENTITY",
                    "quote": "美团营收 300 亿元", "quote_number_raw": "300 亿元",
                    "explanation": "来源中美团营收为 300 亿元（100 亿元为京东营收）",
                })
            else:
                items.append({
                    "id": f["id"], "verdict": "contradicted", "matched_source_id": "E-SEG",
                    "quote": "国内收入占比为 60%。", "quote_number_raw": "60%",
                    "explanation": "来源中国内收入占比为 60%（40% 为海外收入占比）",
                })
        return AssistResult(ok=True, data={"items": items}, model="m")

    _make_stub_judge(monkeypatch, _judge)
    res = await aaudit_draft(draft, thesis_doc=thesis_doc, use_llm_judge=True, user_id="local-dev-user")
    assert res.matched == 0
    assert len(res.contradicted) == 2
    assert {c["raw"] for c in res.contradicted} == {"100 亿元", "40%"}
    assert len(res.unverified) == 0


# ---------------------------------------------------------------------------
# Codex R3 High #3: Cross-period quote & no growth_ok bypass
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_codex_r3_h3_cross_period_and_no_growth_ok_bypass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FY2025 营收 100 亿 vs 'FY2024 营收 100 亿、FY2025 营收 300 亿' must flag conflict;
    '营收同比增长 15%' vs '净利润同比增长 15%，营收同比增长 25%' must flag conflict (NEVER verified or missing)."""
    thesis_doc = {
        "evidence": [
            {"id": "E-PER", "fact": "FY2024 营收 100 亿元，FY2025 营收 300 亿元。", "figures": []},
            {"id": "E-GRW", "period": "FY2025", "fact": "FY2025 净利润同比增长 15%，营收同比增长 25%。", "figures": []},
        ]
    }
    draft = (
        "## 期间与增速\n\n"
        "FY2025 营收 100 亿元 [引用1]。\n"
        "FY2025 营收同比增长 15% [引用2]。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-PER\n"
        "[引用2]: evidence:E-GRW\n"
    )

    async def _judge(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        items = []
        for f in payload["figures"]:
            if f["raw"] == "100 亿元":
                items.append({
                    "id": f["id"], "verdict": "contradicted", "matched_source_id": "E-PER",
                    "quote": "FY2025 营收 300 亿元", "quote_number_raw": "300 亿元",
                    "explanation": "FY2025 营收为 300 亿元，100 亿元为 FY2024",
                })
            else:
                items.append({
                    "id": f["id"], "verdict": "contradicted", "matched_source_id": "E-GRW",
                    "quote": "营收同比增长 25%。", "quote_number_raw": "25%",
                    "direction": 1, "quote_direction": 1,
                    "explanation": "来源中营收同比增长 25%（15% 为净利润增速）",
                })
        return AssistResult(ok=True, data={"items": items}, model="m")

    _make_stub_judge(monkeypatch, _judge)
    res = await aaudit_draft(draft, thesis_doc=thesis_doc, use_llm_judge=True, user_id="local-dev-user")
    assert res.matched == 0
    assert len(res.contradicted) == 2
    assert {c["raw"] for c in res.contradicted} == {"100 亿元", "15%"}
    assert len(res.unverified) == 0


# ---------------------------------------------------------------------------
# Codex R3 High #4: Assumption tag never swallows sibling fact or model cell conflict
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_codex_r3_h4_assumption_never_swallows_fact_or_model_cell_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """'假设 WACC 8% [assumption] 且实际毛利率 30%' must keep 30% audited;
    'WACC 10% [假设] [引用1]' citing model cell 12% MUST report source_conflict
    even if the model attempts to mark it exempt."""
    draft_mix = "## 盈利与估值\n\n假设 WACC 8% [assumption] 且实际毛利率 30%。\n"
    figs = extract_figures(draft_mix)
    assert [f.raw for f in figs] == ["8%", "30%"]
    assert all(not f.exempt for f in figs), "Extraction must not regex-exempt prose assumptions"

    async def _judge_mix(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        items = []
        for f in payload["figures"]:
            if f["raw"] == "8%":
                items.append({"id": f["id"], "verdict": "exempt", "explanation": "作者折现率假设"})
            else:
                items.append({"id": f["id"], "verdict": "unverified", "explanation": "实际毛利率无来源"})
        return AssistResult(ok=True, data={"items": items}, model="m")

    _make_stub_judge(monkeypatch, _judge_mix)
    res_mix = await aaudit_draft(draft_mix, thesis_doc={"evidence": []}, use_llm_judge=True, user_id="local-dev-user")
    assert res_mix.exempt == 1
    assert len(res_mix.unverified) == 1
    assert res_mix.unverified[0]["raw"] == "30%"

    # Model cell conflict: WACC 10% [假设] [引用1] vs cell 12%
    model_cells = {
        "model/dcf.xlsx#Summary!B5": {
            "metric": "WACC",
            "value": 12.0,
            "unit": "pct",
            "period": "FY2025",
            "row_label": "WACC",
            "col_label": "FY2025",
        }
    }
    draft_cell = (
        "## 估值模型\n\n"
        "WACC 10% [假设] [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: model:model/dcf.xlsx#Summary!B5\n"
    )

    async def _judge_tries_exempt(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        return AssistResult(
            ok=True,
            data={"items": [{"id": f["id"], "verdict": "exempt", "explanation": "带[假设]标签"} for f in payload["figures"]]},
            model="m",
        )

    _make_stub_judge(monkeypatch, _judge_tries_exempt)
    res_cell = await aaudit_draft(draft_cell, model_cells=model_cells, use_llm_judge=True, user_id="local-dev-user")
    assert len(res_cell.contradicted) == 1, f"Model cell conflict must override exempt: {res_cell.to_dict()}"
    assert res_cell.contradicted[0]["raw"] == "10%"
    assert res_cell.contradicted[0]["reason"] == "source_conflict"
    assert res_cell.exempt == 0


# ---------------------------------------------------------------------------
# Codex R3 High #5: Unsigned negative direction ('同比下降 15%' vs '+15%')
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_codex_r3_h5_unsigned_decline_conflicts_with_positive_growth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """'FY2025 营收同比下降 15%' vs source '+15%' must report source_conflict, NEVER verified."""
    thesis_doc = {
        "evidence": [
            {"id": "E-GROW", "period": "FY2025", "fact": "FY2025 营收同比增长 15%。", "figures": []}
        ]
    }
    draft = (
        "## 业绩\n\n"
        "FY2025 营收同比下降 15% [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-GROW\n"
    )

    async def _judge_dir(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        return AssistResult(
            ok=True,
            data={
                "items": [
                    {
                        "id": f["id"],
                        "verdict": "contradicted",
                        "matched_source_id": "E-GROW",
                        "quote": "FY2025 营收同比增长 15%。",
                        "quote_number_raw": "15%",
                        "direction": -1,
                        "quote_direction": 1,
                        "explanation": "草稿为下降 15%，来源为增长 15%，方向相反",
                    }
                    for f in payload["figures"]
                ]
            },
            model="m",
        )

    _make_stub_judge(monkeypatch, _judge_dir)
    res = await aaudit_draft(draft, thesis_doc=thesis_doc, use_llm_judge=True, user_id="local-dev-user")
    assert res.matched == 0
    assert len(res.contradicted) == 1
    assert res.contradicted[0]["reason"] == "source_conflict"

    # Even if model mistakenly says "supported" with direction=-1 and quote_direction=1,
    # mechanical verification refuses to mark verified (returns uncertain)
    fig = extract_figures(draft)[0]
    cands = [{"source_id": "E-GROW", "kind": "evidence", "text": "FY2025 营收同比增长 15%。"}]
    bucket, _ = verify_llm_judge_verdict(
        fig,
        {
            "verdict": "supported",
            "matched_source_id": "E-GROW",
            "quote": "FY2025 营收同比增长 15%。",
            "quote_number_raw": "15%",
            "direction": -1,
            "quote_direction": 1,
        },
        cands,
    )
    assert bucket != "verified"
    assert bucket == "uncertain"


# ---------------------------------------------------------------------------
# Codex R3 High #6: No top-8 truncation & deduplicated actual-JSON token budget
# ---------------------------------------------------------------------------


def test_codex_r3_h6_candidate_recall_keeps_guidance_and_deduplicates_batch_json() -> None:
    """8 actual-revenue 100 亿 records must NOT push 1 guidance-revenue 80 亿 record out;
    50 figures sharing 8 ~1000-char sources deduplicate into candidate_sources_pool."""
    fig = ExtractedFigure(
        id="F-001",
        raw="100 亿元",
        value=100.0,
        decimals=0,
        unit="CNY_100mn",
        scale=1e8,
        currency="CNY",
        metric="",
        period="FY2025",
        label_hint="reported",
        location={"line": 3, "sentence": "FY2025 管理层指引营收 100 亿元。"},
    )
    evidence_list = [
        {"id": f"E-ACT-{i}", "period": "FY2025", "fact": f"FY2025 实际营收 100 亿元（附注 {i}）。", "figures": []}
        for i in range(8)
    ]
    evidence_list.append(
        {"id": "E-GUID", "period": "FY2025", "fact": "FY2025 管理层指引营收 80 亿元。", "figures": []}
    )
    cands = retrieve_candidate_sources(fig, thesis_doc={"evidence": evidence_list})
    cand_ids = [c["source_id"] for c in cands]
    assert "E-GUID" in cand_ids, f"Guidance source was truncated: {cand_ids}"
    assert cand_ids[0] == "E-GUID", f"Higher keyword overlap guidance source should rank first: {cand_ids}"

    # 50 items sharing 8 ~1000-char sources: deduplicated payload stays compact (<< 430k chars)
    shared_cands = [
        {"source_id": f"E-SHARED-{k}", "ref": f"evidence:E-SHARED-{k}", "kind": "evidence", "text": f"来源{k}：" + ("营收数据 " * 200)}
        for k in range(8)
    ]
    batch_items = [(i, fig, shared_cands) for i in range(50)]
    payload, _ = _build_judge_batch_payload(batch_items, section_title="核心财务")
    assert len(payload["candidate_sources_pool"]) == 8
    assert all("candidate_sources" not in item for item in payload["figures"])
    assert all(len(item["candidate_source_ids"]) == 8 for item in payload["figures"])
    actual_tokens = _estimate_json_tokens(json.dumps(payload, ensure_ascii=False))
    assert actual_tokens < 15000, f"Deduplicated batch should be compact, got {actual_tokens} tokens"

    # Oversized unique sources split strictly by actual serialized JSON token budget
    big_items = [(i, fig, [{"source_id": f"E-BIG-{i}", "text": "x" * 12000}]) for i in range(10)]
    batches = _split_judge_batches_by_budget(big_items, max_items=50, token_budget=10000, section_title="S")
    assert len(batches) >= 4
    assert sum(len(b) for b in batches) == 10
    for b in batches:
        bp, _ = _build_judge_batch_payload(b, section_title="S")
        assert _estimate_json_tokens(json.dumps(bp, ensure_ascii=False)) <= 10000 or len(b) == 1


# ---------------------------------------------------------------------------
# Codex R3 High #7: 10x transcription error is source_conflict, NOT unverified
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_codex_r3_h7_tenfold_transcription_error_is_conflict_not_unverified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Draft says 100 亿元, source says 10 亿元 (same dimension). Must be source_conflict,
    NEVER downgraded to unverified / unit_mismatch."""
    fig_100 = ExtractedFigure(
        id="F-001", raw="100 亿元", value=100.0, decimals=0, unit="CNY_100mn", scale=1e8,
        currency="CNY", metric="", period="FY2025", label_hint="reported",
    )
    ok, is_unit_mismatch, _ = values_within_tolerance(fig_100, 10.0, "CNY_100mn")
    assert ok is False
    assert is_unit_mismatch is False

    thesis_doc = {
        "evidence": [
            {"id": "E-10X", "period": "FY2025", "fact": "FY2025 营业收入为 10 亿元。", "figures": []}
        ]
    }
    draft = "## 财务\n\nFY2025 营业收入为 100 亿元 [引用1]。\n\n## 引用\n[引用1]: evidence:E-10X\n"

    async def _judge_10x(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        return AssistResult(
            ok=True,
            data={
                "items": [
                    {
                        "id": f["id"],
                        "verdict": "contradicted",
                        "matched_source_id": "E-10X",
                        "quote": "FY2025 营业收入为 10 亿元。",
                        "quote_number_raw": "10 亿元",
                        "explanation": "草稿 100 亿元与来源 10 亿元相差十倍",
                    }
                    for f in payload["figures"]
                ]
            },
            model="m",
        )

    _make_stub_judge(monkeypatch, _judge_10x)
    res = await aaudit_draft(draft, thesis_doc=thesis_doc, use_llm_judge=True, user_id="local-dev-user")
    assert len(res.contradicted) == 1, f"10x error must be conflict, got {res.to_dict()}"
    assert res.contradicted[0]["reason"] == "source_conflict"
    assert len(res.unverified) == 0


# ---------------------------------------------------------------------------
# Codex R3 High #8: Upstream period context change invalidates paragraph cache
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_codex_r3_h8_upstream_period_cue_change_invalidates_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Changing '以下数字均为 FY2025' -> '以下数字均为 FY2024' must invalidate cache
    for unchanged downstream '当期营收 100 亿元 [引用1]' and catch the FY2024 conflict."""
    thesis_doc = {
        "evidence": [
            {"id": "E-PER-CTX", "fact": "FY2025 营收 100 亿元；FY2024 营收 80 亿元。", "figures": []}
        ]
    }
    draft_fy25 = (
        "## 财务概览\n\n"
        "以下数字均为 FY2025。\n\n"
        "当期营收 100 亿元 [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-PER-CTX\n"
    )
    draft_fy24 = (
        "## 财务概览\n\n"
        "以下数字均为 FY2024。\n\n"
        "当期营收 100 亿元 [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-PER-CTX\n"
    )

    seen_prefixes: list[str] = []

    async def _judge_ctx(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        items = []
        for f in payload["figures"]:
            ctx = str(f.get("context_prefix") or "")
            seen_prefixes.append(ctx)
            if "FY2024" in ctx:
                items.append({
                    "id": f["id"], "verdict": "contradicted", "matched_source_id": "E-PER-CTX",
                    "quote": "FY2024 营收 80 亿元", "quote_number_raw": "80 亿元",
                    "explanation": "上文口径为 FY2024，来源 FY2024 营收 80 亿元",
                })
            else:
                items.append({
                    "id": f["id"], "verdict": "supported", "matched_source_id": "E-PER-CTX",
                    "quote": "FY2025 营收 100 亿元", "quote_number_raw": "100 亿元",
                    "explanation": "匹配 FY2025 营收",
                })
        return AssistResult(ok=True, data={"items": items}, model="m")

    _make_stub_judge(monkeypatch, _judge_ctx)
    res1 = await aaudit_draft(draft_fy25, thesis_doc=thesis_doc, use_llm_judge=True, user_id="local-dev-user")
    assert res1.matched == 1
    assert res1.passed

    res2 = await aaudit_draft(
        draft_fy24,
        thesis_doc=thesis_doc,
        use_llm_judge=True,
        previous_paragraph_cache=res1.paragraph_cache,
        user_id="local-dev-user",
    )
    assert len(seen_prefixes) == 2, "Downstream paragraph must NOT hit cache after upstream period change"
    assert "FY2024" in seen_prefixes[1]
    assert len(res2.contradicted) == 1
    assert res2.matched == 0


# ---------------------------------------------------------------------------
# Codex R3 Medium: Transient errors / timeouts / uncertain NEVER cached
#                  (neither paragraph cache nor .audit.md signed cache)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_codex_r3_medium_transient_error_never_cached_in_paragraph_or_audit_md(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ConnectError / timeout / missing item / uncertain must NEVER enter paragraph cache
    AND must NOT write reusable whole-draft cache block in .audit.md."""
    monkeypatch.setenv("DALTON_AUDIT_CACHE_KEY", "unit-test-r4-no-cache-errors")

    class _BackendProto:
        async def aread_text(self, path: str) -> str | None: ...
        async def awrite_text(self, path: str, content: str) -> None: ...

    thesis_doc = {
        "evidence": [
            {"id": "E-REV", "period": "FY2025", "fact": "FY2025 营业收入为 500 亿元。", "figures": []},
            {"id": "E-GP", "period": "FY2025", "fact": "FY2025 毛利润为 200 亿元。", "figures": []},
        ]
    }
    draft = (
        "## 核心财务\n\n"
        "FY2025 营业收入达到 500 亿元 [引用1]。\n\n"
        "FY2025 毛利润达到 200 亿元 [引用2]。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-REV\n"
        "[引用2]: evidence:E-GP\n"
    )
    files_store: dict[str, str] = {"drafts/err.md": draft}
    backend = create_autospec(_BackendProto, instance=True)
    backend.aread_text.side_effect = lambda p: files_store.get(p)
    backend.awrite_text.side_effect = lambda p, c: files_store.__setitem__(p, c)
    monkeypatch.setattr(
        publish_svc,
        "verify_workspace_access",
        create_autospec(dalton_auth.verify_workspace_access, return_value={"workspace_id": "ws-1"}),
    )

    round_num = 1
    judge_calls = 0

    async def _flaky(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        nonlocal judge_calls
        judge_calls += 1
        if round_num == 1:
            return AssistResult(ok=False, error="ConnectError: upstream reset", model="m")
        items = []
        for f in payload["figures"]:
            if f["raw"] == "500 亿元":
                items.append({
                    "id": f["id"], "verdict": "supported", "matched_source_id": "E-REV",
                    "quote": "FY2025 营业收入为 500 亿元。", "quote_number_raw": "500 亿元", "explanation": "ok",
                })
            else:
                items.append({
                    "id": f["id"], "verdict": "supported", "matched_source_id": "E-GP",
                    "quote": "FY2025 毛利润为 200 亿元。", "quote_number_raw": "200 亿元", "explanation": "ok",
                })
        return AssistResult(ok=True, data={"items": items}, model="m")

    _make_stub_judge(monkeypatch, _flaky)

    # Round 1: fails with ConnectError -> neither paragraph cache nor .audit.md whole-draft cache persists it
    r1 = await publish_svc.run_check_draft(
        workspace_id="ws-1",
        draft_path="drafts/err.md",
        backend=backend,
        thesis_doc=thesis_doc,
        models_doc={},
        provenance_records={},
        use_llm_judge=True,
        user_id="local-dev-user",
    )
    assert r1["ok"] is True
    assert r1["audit"]["uncertain"] == 2
    assert "<!-- dalton:audit-cache" not in files_store["drafts/err.audit.md"]

    # Round 2: same unchanged draft MUST re-run (reused=False) and succeed
    round_num = 2
    r2 = await publish_svc.run_check_draft(
        workspace_id="ws-1",
        draft_path="drafts/err.md",
        backend=backend,
        thesis_doc=thesis_doc,
        models_doc={},
        provenance_records={},
        use_llm_judge=True,
        user_id="local-dev-user",
    )
    assert r2["reused"] is False
    assert r2["audit"]["matched"] == 2
    assert r2["audit"]["unmatched"] == []
    assert "<!-- dalton:audit-cache" in files_store["drafts/err.audit.md"]

    # Round 3: clean completed result IS reused without calling LLM again
    calls_before = judge_calls
    r3 = await publish_svc.run_check_draft(
        workspace_id="ws-1",
        draft_path="drafts/err.md",
        backend=backend,
        thesis_doc=thesis_doc,
        models_doc={},
        provenance_records={},
        use_llm_judge=True,
        user_id="local-dev-user",
    )
    assert r3["reused"] is True
    assert judge_calls == calls_before


# ---------------------------------------------------------------------------
# Mechanical verification unit tests
# ---------------------------------------------------------------------------


def test_mechanical_verification_quote_units_ratio_ranges_and_derived() -> None:
    """Unit tests for verify_llm_judge_verdict: verbatim quote check, unit conversion,
    .xlsx ratio conversion, range endpoints, contradicted->verified flip, and derived arithmetic."""
    fig_rev = ExtractedFigure(
        id="F-001", raw="8.45 亿元", value=8.45, decimals=2, unit="CNY_100mn", scale=1e8, currency="CNY",
        metric="", period="", label_hint="reported",
        location={"line": 2, "sentence": "3Q26 营业利润为 8.45 亿元。"},
    )
    cands_rev = [{"source_id": "E-1", "kind": "evidence", "text": "3Q26 营业利润为 845.0 百万元。"}]

    # 1. Unit conversion: 8.45 亿元 == 845.0 百万元 -> verified
    b_ok, _ = verify_llm_judge_verdict(
        fig_rev,
        {"verdict": "supported", "matched_source_id": "E-1", "quote": "3Q26 营业利润为 845.0 百万元。", "quote_number_raw": "845.0 百万元"},
        cands_rev,
    )
    assert b_ok == "verified"

    # 2. Model says contradicted (`numeric_mismatch`), but after unit conversion values are equal -> upgraded to verified
    b_flip, _ = verify_llm_judge_verdict(
        fig_rev,
        {
            "verdict": "contradicted",
            "conflict_type": "numeric_mismatch",
            "matched_source_id": "E-1",
            "quote": "3Q26 营业利润为 845.0 百万元。",
            "quote_number_raw": "845.0 百万元",
            "explanation": "8.45 亿元 vs 845.0 百万元",
        },
        cands_rev,
    )
    assert b_flip == "verified"

    # 3. Verbatim quote mismatch -> uncertain (even on contradicted)
    b_bad_q, out_bad_q = verify_llm_judge_verdict(
        fig_rev,
        {"verdict": "contradicted", "matched_source_id": "E-1", "quote": "编造的原文 999 百万元", "quote_number_raw": "999 百万元"},
        cands_rev,
    )
    assert b_bad_q == "uncertain"
    assert out_bad_q["incomplete_reason"] == "verify_failed"

    # 4. quote_number_raw missing from quote -> uncertain
    b_bad_num, _ = verify_llm_judge_verdict(
        fig_rev,
        {"verdict": "supported", "matched_source_id": "E-1", "quote": "3Q26 营业利润为 845.0 百万元。", "quote_number_raw": "8.45 亿元"},
        cands_rev,
    )
    assert b_bad_num == "uncertain"

    # 5. .xlsx stored_as_ratio=True: draft 15% matches cell 0.15
    fig_pct = ExtractedFigure(
        id="F-002", raw="15%", value=15.0, decimals=0, unit="pct", scale=1.0, currency=None,
        metric="", period="", label_hint="reported",
        location={"line": 3, "sentence": "FY2025 营业利润率 15%。"},
    )
    cands_cell = [{
        "source_id": "model:model/dcf.xlsx#IS!C10",
        "kind": "model",
        "text": "模型单元格 model:model/dcf.xlsx#IS!C10 [行: Operating Margin | 列: FY2025] 值=0.15 单位=pct(比例存储)",
        "cell_value": 0.15,
        "cell_unit": "pct",
        "stored_as_ratio": True,
    }]
    b_ratio, _ = verify_llm_judge_verdict(
        fig_pct,
        {
            "verdict": "supported",
            "matched_source_id": "model:model/dcf.xlsx#IS!C10",
            "quote": "值=0.15 单位=pct(比例存储)",
            "quote_number_raw": "0.15",
        },
        cands_cell,
    )
    assert b_ratio == "verified"

    # 6. Range endpoint-by-endpoint check: 10～20 vs 18～22 conflicts; vs 10～20 verifies
    fig_rng = extract_figures("## 指引\n\nFY2025 资本开支指引 10～20 亿港元。\n")[0]
    cands_rng = [
        {"source_id": "E-DIFF", "kind": "evidence", "text": "FY2025 资本开支指引 18～22 亿港元。"},
        {"source_id": "E-SAME", "kind": "evidence", "text": "FY2025 资本开支指引 10～20 亿港元。"},
    ]
    b_rdiff_sup, _ = verify_llm_judge_verdict(
        fig_rng,
        {"verdict": "supported", "matched_source_id": "E-DIFF", "quote": "FY2025 资本开支指引 18～22 亿港元。", "quote_number_raw": "18～22 亿港元"},
        cands_rng,
    )
    assert b_rdiff_sup == "uncertain"
    b_rdiff_con, _ = verify_llm_judge_verdict(
        fig_rng,
        {"verdict": "contradicted", "matched_source_id": "E-DIFF", "quote": "FY2025 资本开支指引 18～22 亿港元。", "quote_number_raw": "18～22 亿港元"},
        cands_rng,
    )
    assert b_rdiff_con == "contradicted"
    b_rsame, _ = verify_llm_judge_verdict(
        fig_rng,
        {"verdict": "supported", "matched_source_id": "E-SAME", "quote": "FY2025 资本开支指引 10～20 亿港元。", "quote_number_raw": "10～20 亿港元"},
        cands_rng,
    )
    assert b_rsame == "verified"

    # 7. Derived formula pure arithmetic verification
    fig_grw = ExtractedFigure(
        id="F-003", raw="15.0%", value=15.0, decimals=1, unit="pct", scale=1.0, currency=None,
        metric="", period="", label_hint="reported",
        location={"line": 4, "sentence": "3Q26 总营收同比增速 15.0%。"},
    )
    cands_grw = [{"source_id": "E-G", "kind": "evidence", "text": "3Q26 总营收 1150.0 亿元，3Q25 总营收 1000.0 亿元。"}]
    b_der_ok, _ = verify_llm_judge_verdict(
        fig_grw,
        {
            "verdict": "derived",
            "formula": "growth",
            "operands": [
                {"source_id": "E-G", "quote": "3Q26 总营收 1150.0 亿元", "quote_number_raw": "1150.0 亿元"},
                {"source_id": "E-G", "quote": "3Q25 总营收 1000.0 亿元", "quote_number_raw": "1000.0 亿元"},
            ],
        },
        cands_grw,
    )
    assert b_der_ok == "verified"

    # Wrong arithmetic rejected -> uncertain
    b_der_bad, _ = verify_llm_judge_verdict(
        fig_grw,
        {
            "verdict": "derived",
            "formula": "growth",
            "operands": [
                {"source_id": "E-G", "quote": "3Q25 总营收 1000.0 亿元", "quote_number_raw": "1000.0 亿元"},
                {"source_id": "E-G", "quote": "3Q26 总营收 1150.0 亿元", "quote_number_raw": "1150.0 亿元"},
            ],
        },
        cands_grw,
    )
    assert b_der_bad == "uncertain"


def test_extraction_preserves_small_int_and_unit_bearing_four_digit_numbers() -> None:
    """'出货 8 台' and '单店收入 2024 元' are extracted; bare standalone year '2024 年' is skipped."""
    draft = "## 经营数据\n\n2024 年公司出货 8 台，单店收入 2024 元。\n"
    figs = extract_figures(draft)
    raws = [f.raw for f in figs]
    assert "8" in raws or any("8" in r for r in raws), f"Expected '8' extracted, got {raws}"
    assert "2024 元" in raws, f"Expected '2024 元' extracted, got {raws}"
    assert "2024" not in raws, f"Bare year '2024 年' should be skipped, got {raws}"


def test_read_model_cell_extracts_row_col_headers_and_sheet_unit_note() -> None:
    """read_model_cell reads cached value plus row header, column header, and sheet unit note."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="IS" sheetId="1" r:id="rId1"/></sheets></workbook>',
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>',
        )
        zf.writestr(
            "xl/sharedStrings.xml",
            '<?xml version="1.0"?><sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<si><t>单位：人民币百万元</t></si>'
            '<si><t>FY2025</t></si>'
            '<si><t>营业收入</t></si>'
            '</sst>',
        )
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            '<?xml version="1.0"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<sheetData>'
            '<row r="1"><c r="A1" t="s"><v>0</v></c></row>'
            '<row r="2"><c r="B2" t="s"><v>1</v></c></row>'
            '<row r="3"><c r="A3" t="s"><v>2</v></c><c r="B3"><v>8450</v></c></row>'
            '</sheetData></worksheet>',
        )
    res = read_model_cell(buf.getvalue(), "IS", "B3")
    val, unit_hint, err = res
    assert err is None
    assert val == 8450.0
    assert unit_hint == "CNY_mn"
    assert res.row_label == "营业收入"
    assert res.col_label == "FY2025"
    assert "百万元" in res.sheet_unit_note


# ---------------------------------------------------------------------------
# Cache invalidation unit tests (cited source, uncited workspace source, HMAC)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_paragraph_cache_invalidation_by_participating_sources_and_draft_edit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Paragraph cache hashes ALL candidate sources participating in judging:
    1) Editing E-B (which participated as a candidate even for the paragraph citing E-A) invalidates ALL paragraphs;
    2) Editing draft text in paragraph 2 while sources stay unchanged reuses cached paragraphs 1 & 3."""
    thesis_v1 = {
        "evidence": [
            {"id": "E-A", "period": "FY2025", "fact": "FY2025 营收 500 亿元。", "figures": []},
            {"id": "E-B", "period": "FY2025", "fact": "FY2025 净利润 80 亿元。", "figures": []},
        ]
    }
    thesis_v2 = {
        "evidence": [
            {"id": "E-A", "period": "FY2025", "fact": "FY2025 营收 500 亿元。", "figures": []},
            {"id": "E-B", "period": "FY2025", "fact": "FY2025 净利润 300 亿元。", "figures": []},
        ]
    }
    draft = (
        "## 业绩\n\n"
        "FY2025 营收 500 亿元 [引用1]。\n\n"
        "FY2025 净利润 80 亿元 [引用2]。\n\n"
        "FY2025 资本开支 40 亿元。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-A\n"
        "[引用2]: evidence:E-B\n"
    )
    judged_rounds: list[list[str]] = []

    async def _judge(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        figs = payload["figures"]
        judged_rounds.append([f["raw"] for f in figs])
        items = []
        for f in figs:
            if f["raw"] == "500 亿元":
                items.append({"id": f["id"], "verdict": "supported", "matched_source_id": "E-A", "quote": "FY2025 营收 500 亿元。", "quote_number_raw": "500 亿元"})
            elif f["raw"] == "80 亿元":
                items.append({"id": f["id"], "verdict": "supported", "matched_source_id": "E-B", "quote": "FY2025 净利润 80 亿元。", "quote_number_raw": "80 亿元"})
            else:
                items.append({"id": f["id"], "verdict": "unverified", "quote_number_raw": None, "explanation": "无来源"})
        return AssistResult(ok=True, data={"items": items}, model="m")

    _make_stub_judge(monkeypatch, _judge)
    r1 = await aaudit_draft(draft, thesis_doc=thesis_v1, use_llm_judge=True, user_id="local-dev-user")
    assert sorted(judged_rounds[0]) == ["40 亿元", "500 亿元", "80 亿元"]

    # 1. Updating E-B (which participated as a candidate in judging paragraph 1 too) MUST invalidate paragraph 1 too
    judged_rounds.clear()
    await aaudit_draft(
        draft,
        thesis_doc=thesis_v2,
        use_llm_judge=True,
        previous_paragraph_cache=r1.paragraph_cache,
        user_id="local-dev-user",
    )
    rejudged = sorted(raw for batch in judged_rounds for raw in batch)
    assert rejudged == ["40 亿元", "500 亿元", "80 亿元"], f"All paragraphs sharing modified candidate pool must re-run: {rejudged}"

    # 2. Editing only the last paragraph in the draft while sources stay at thesis_v1 reuses cached paragraphs 1 & 2
    judged_rounds.clear()
    draft_edited = draft.replace("FY2025 资本开支 40 亿元。", "FY2025 资本开支修正为 40 亿元。")
    await aaudit_draft(
        draft_edited,
        thesis_doc=thesis_v1,
        use_llm_judge=True,
        previous_paragraph_cache=r1.paragraph_cache,
        user_id="local-dev-user",
    )
    rejudged_edit = sorted(raw for batch in judged_rounds for raw in batch)
    assert rejudged_edit == ["40 亿元"], f"Only edited paragraph should re-run when sources are unchanged: {rejudged_edit}"


def test_audit_md_hmac_tamper_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tampering with signed .audit.md cache block causes try_load_reusable_audit_from_md to return None."""
    monkeypatch.setenv("DALTON_AUDIT_CACHE_KEY", "unit-test-hmac-key")
    draft = "## 业绩\n\nFY2025 营业收入 100 亿元。\n"
    thesis = {"evidence": [{"id": "E-1", "fact": "FY2025 营业收入 100 亿元。"}]}
    draft_sha = hashlib.sha256(draft.encode("utf-8")).hexdigest()
    inputs_sha = audit_mod.compute_audit_inputs_sha256(draft_markdown=draft, thesis_doc=thesis)
    eff_model, _fb, eff_pv, cfg_sha = audit_mod.compute_audit_config_fingerprint(use_llm_judge=True)
    res = audit_mod.AuditResult(
        draft_sha256=draft_sha,
        figures=1,
        matched=1,
        exempt=0,
        matches=[{"id": "F-001", "raw": "100 亿元", "ref": "E-1", "kind": "supported", "line": 3}],
        inputs_sha256=inputs_sha,
        config_sha256=cfg_sha,
        audit_model=eff_model,
        prompt_version=eff_pv,
    )
    md = render_audit_md(res, draft_path="drafts/t.md")
    fp = (eff_model, _fb, eff_pv, cfg_sha)
    assert try_load_reusable_audit_from_md(
        md, draft_markdown=draft, thesis_doc=thesis, config_fingerprint=fp
    ) is not None
    tampered = md.replace('"matched": 1', '"matched": 99')
    assert try_load_reusable_audit_from_md(
        tampered, draft_markdown=draft, thesis_doc=thesis, config_fingerprint=fp
    ) is None


# ---------------------------------------------------------------------------
# Design §7.3: publish_report blocking policy (blocks contradicted/unverified, passes uncertain)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_publish_blocking_policy_design_7_3(monkeypatch: pytest.MonkeyPatch) -> None:
    """contradicted & objective unverified block (passed=False); uncertain passes (passed=True)
    so publish_report can deliver the approval card to PM with uncertain items attached."""
    thesis_doc = {
        "evidence": [
            {"id": "E-POL", "period": "FY2025", "fact": "FY2025 营业收入为 500 亿元。", "figures": []}
        ]
    }
    draft = "## 财务\n\nFY2025 营业收入为 500 亿元 [引用1]。\n\n## 引用\n[引用1]: evidence:E-POL\n"

    # 1. Uncertain (timeout / judge error) -> passed=True, NOT cached
    async def _judge_timeout(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        return AssistResult(ok=False, error="TimeoutError", error_kind="timeout", model="m")

    _make_stub_judge(monkeypatch, _judge_timeout)
    res_unc = await aaudit_draft(draft, thesis_doc=thesis_doc, use_llm_judge=True, user_id="local-dev-user")
    assert len(res_unc.uncertain) == 1
    assert res_unc.passed is True
    assert "<!-- dalton:audit-cache" not in render_audit_md(res_unc, draft_path="drafts/p.md")

    # 2. Objective unverified -> passed=False
    async def _judge_unv(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        return AssistResult(ok=True, data={"items": [{"id": f["id"], "verdict": "unverified", "explanation": "missing"} for f in payload["figures"]]}, model="m")

    _make_stub_judge(monkeypatch, _judge_unv)
    res_unv = await aaudit_draft(draft, thesis_doc=thesis_doc, use_llm_judge=True, user_id="local-dev-user")
    assert len(res_unv.unverified) == 1
    assert res_unv.passed is False

    # 3. Contradicted -> passed=False
    draft_bad = "## 财务\n\nFY2025 营业收入为 600 亿元 [引用1]。\n\n## 引用\n[引用1]: evidence:E-POL\n"

    async def _judge_con(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        return AssistResult(
            ok=True,
            data={"items": [{"id": f["id"], "verdict": "contradicted", "matched_source_id": "E-POL", "quote": "FY2025 营业收入为 500 亿元。", "quote_number_raw": "500 亿元"} for f in payload["figures"]]},
            model="m",
        )

    _make_stub_judge(monkeypatch, _judge_con)
    res_con = await aaudit_draft(draft_bad, thesis_doc=thesis_doc, use_llm_judge=True, user_id="local-dev-user")
    assert len(res_con.contradicted) == 1
    assert res_con.passed is False


# ---------------------------------------------------------------------------
# Report top-20 cap & merged broken refs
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


# ---------------------------------------------------------------------------
# Round 5 tightening: Codex R4 (6 High + 1 Medium) & Grok R4 (3 High + 2 Medium)
# ---------------------------------------------------------------------------


def test_r5_whole_number_token_required_quote_number_raw_source_id_and_excel_cell_value() -> None:
    """Codex R4 High #1 & Grok R4 High #1:
    - quote_number_raw is required in schema, prompt, and mechanical verification;
    - must match as a whole numeric token in the specified source_id (no truncation of -15% -> 15%,
      1100 -> 100, 1,100 -> 100, 12.34 -> 12 / 34);
    - unknown or empty source_id NEVER falls back to another candidate;
    - Excel candidates read the cell's own value, NEVER a number in the row header."""
    # Schema & prompt require quote_number_raw
    assert "quote_number_raw" in audit_mod.JUDGE_SCHEMA["required"]
    assert "quote_number_raw" in audit_mod.BATCH_JUDGE_SCHEMA["properties"]["items"]["items"]["required"]
    assert "quote_number_raw" in audit_mod._JUDGE_INSTRUCTIONS

    # 1. Truncating -15% -> 15% (both inside "-15%" quote and truncated "15%" quote) must NEVER verify
    fig_pos15 = extract_figures("## 业绩\n\nFY2025 营收同比增长 15%。\n")[0]
    cands_neg = [{"source_id": "E-NEG", "kind": "evidence", "text": "FY2025 营收变动 -15%。"}]
    for bad_q in ("营收变动 -15%。", "15%"):
        b_trunc, det_trunc = verify_llm_judge_verdict(
            fig_pos15,
            {"verdict": "supported", "matched_source_id": "E-NEG", "quote": bad_q, "quote_number_raw": "15%"},
            cands_neg,
        )
        assert b_trunc == "uncertain", f"Truncating -15% to 15% ({bad_q!r}) must fail: {b_trunc}"
        assert det_trunc["incomplete_reason"] == "verify_failed"

    # Preserving explicit sign "-15%" keeps sign negative -> cannot verify positive +15%, confirms conflict
    b_neg_sup, _ = verify_llm_judge_verdict(
        fig_pos15,
        {"verdict": "supported", "matched_source_id": "E-NEG", "quote": "FY2025 营收变动 -15%。", "quote_number_raw": "-15%"},
        cands_neg,
    )
    assert b_neg_sup == "uncertain"
    b_neg_con, _ = verify_llm_judge_verdict(
        fig_pos15,
        {"verdict": "contradicted", "matched_source_id": "E-NEG", "quote": "FY2025 营收变动 -15%。", "quote_number_raw": "-15%"},
        cands_neg,
    )
    assert b_neg_con == "contradicted"

    # 2. Truncating 1100 亿元 -> 100 亿元, 1,100 亿元 -> 100 亿元, 12.34 亿元 -> 12 / 34 must NEVER verify
    fig_100 = extract_figures("## 业绩\n\nFY2025 营收 100 亿元。\n")[0]
    for src_txt, q_txt in (
        ("FY2025 营收 1100 亿元。", "FY2025 营收 1100 亿元。"),
        ("FY2025 营收 1100 亿元。", "100 亿元"),
        ("FY2025 营收 1,100 亿元。", "FY2025 营收 1,100 亿元。"),
    ):
        b_1100, _ = verify_llm_judge_verdict(
            fig_100,
            {"verdict": "supported", "matched_source_id": "E-BIG", "quote": q_txt, "quote_number_raw": "100 亿元"},
            [{"source_id": "E-BIG", "kind": "evidence", "text": src_txt}],
        )
        assert b_1100 == "uncertain", f"Truncating {src_txt!r} -> '100 亿元' must fail"

    fig_12 = extract_figures("## 业绩\n\nFY2025 利润 12 亿元。\n")[0]
    b_dec, _ = verify_llm_judge_verdict(
        fig_12,
        {"verdict": "supported", "matched_source_id": "E-DEC", "quote": "FY2025 利润 12.34 亿元。", "quote_number_raw": "12"},
        [{"source_id": "E-DEC", "kind": "evidence", "text": "FY2025 利润 12.34 亿元。"}],
    )
    assert b_dec == "uncertain"

    # 3. Grok R4 High #1: missing/empty quote_number_raw on supported OR contradicted -> uncertain (never falls back to whole sentence)
    cands_cross_per = [{"source_id": "E-CP", "kind": "evidence", "text": "FY2024 营收 100 亿元，FY2025 营收 300 亿元。"}]
    cands_cross_ent = [{"source_id": "E-CE", "kind": "evidence", "text": "FY2025 京东营收 100 亿元，美团营收 300 亿元。"}]
    for cands_pair, sid in ((cands_cross_per, "E-CP"), (cands_cross_ent, "E-CE")):
        for v_kind in ("supported", "contradicted"):
            b_empty, det_empty = verify_llm_judge_verdict(
                fig_100,
                {"verdict": v_kind, "matched_source_id": sid, "quote": cands_pair[0]["text"], "quote_number_raw": ""},
                cands_pair,
            )
            assert b_empty == "uncertain", f"{v_kind} with empty quote_number_raw must be uncertain"
            assert det_empty["incomplete_reason"] == "verify_failed"

    # 4. Empty or unknown source_id NEVER falls back to arbitrary candidate (supported, contradicted, derived)
    cands_real = [{"source_id": "E-REAL", "kind": "evidence", "text": "FY2025 营收 100 亿元，净利润 20 亿元。"}]
    for bad_sid in ("", "E-UNKNOWN"):
        b_sup, _ = verify_llm_judge_verdict(
            fig_100,
            {"verdict": "supported", "matched_source_id": bad_sid, "quote": "FY2025 营收 100 亿元", "quote_number_raw": "100 亿元"},
            cands_real,
        )
        assert b_sup == "uncertain"
        b_con, _ = verify_llm_judge_verdict(
            fig_100,
            {"verdict": "contradicted", "matched_source_id": bad_sid, "quote": "净利润 20 亿元", "quote_number_raw": "20 亿元"},
            cands_real,
        )
        assert b_con == "uncertain"
        fig_20p = extract_figures("## 盈利\n\nFY2025 净利率 20%。\n")[0]
        b_der, _ = verify_llm_judge_verdict(
            fig_20p,
            {
                "verdict": "derived",
                "formula": "ratio",
                "operands": [
                    {"source_id": bad_sid, "quote": "净利润 20 亿元", "quote_number_raw": "20 亿元"},
                    {"source_id": "E-REAL", "quote": "FY2025 营收 100 亿元", "quote_number_raw": "100 亿元"},
                ],
            },
            cands_real,
        )
        assert b_der == "uncertain"

    # 5. Codex R4 High #1: Excel candidate row header "12%" must NEVER verify draft "12%" when cell value is 10%
    fig_12p = extract_figures("## 盈利\n\nFY2025 毛利率 12%。\n")[0]
    fig_10p = extract_figures("## 盈利\n\nFY2025 毛利率 10%。\n")[0]
    excel_cands = [
        {
            "source_id": "model/dcf.xlsx#IS!B5",
            "ref": "model:model/dcf.xlsx#IS!B5",
            "kind": "model",
            "text": "model:model/dcf.xlsx#IS!B5 | 行头: 目标毛利率 12% | 列头: FY2025 | 数值: 10% (raw 0.1)",
            "cell_value": 0.10,
            "cell_unit": "pct",
            "stored_as_ratio": True,
        }
    ]
    b_hdr, _ = verify_llm_judge_verdict(
        fig_12p,
        {
            "verdict": "supported",
            "matched_source_id": "model/dcf.xlsx#IS!B5",
            "quote": "行头: 目标毛利率 12%",
            "quote_number_raw": "12%",
        },
        excel_cands,
    )
    assert b_hdr == "uncertain", "Excel row header number 12% must NEVER verify draft when cell value is 10%"

    b_cell_con, _ = verify_llm_judge_verdict(
        fig_12p,
        {
            "verdict": "contradicted",
            "matched_source_id": "model/dcf.xlsx#IS!B5",
            "quote": "数值: 10% (raw 0.1)",
            "quote_number_raw": "10%",
        },
        excel_cands,
    )
    assert b_cell_con == "contradicted"

    b_cell_ok, _ = verify_llm_judge_verdict(
        fig_10p,
        {
            "verdict": "supported",
            "matched_source_id": "model/dcf.xlsx#IS!B5",
            "quote": "数值: 10% (raw 0.1)",
            "quote_number_raw": "10%",
        },
        excel_cands,
    )
    assert b_cell_ok == "verified"


def test_r5_direction_applied_to_range_endpoints_opposite_sign_before_tol_and_no_default_same_sign() -> None:
    """Codex R4 High #2 & Grok R4 High #2:
    - direction applies to BOTH ends of a range (下降 15–20% vs 增长 15–20%, 下降 8–12% vs 增长 8–12%);
    - opposite signs fail BEFORE tolerance (+0.02% vs -0.02%);
    - missing model direction infers from explicit sign or words (下降/减少/净流出);
    - undetermined directional figure returns uncertain (never defaults to same sign)."""
    # 1. Range direction: 下降 15–20% vs 增长 15–20% (with AND without explicit model direction)
    fig_dec_rng = extract_figures("## 业绩\n\nFY2025 营收同比下降 15–20%。\n")[0]
    cands_inc_rng = [{"source_id": "E-RNG", "kind": "evidence", "text": "FY2025 营收同比增长 15–20%。"}]
    for dir_kwargs in ({"direction": -1, "quote_direction": 1}, {}):
        b_sup, _ = verify_llm_judge_verdict(
            fig_dec_rng,
            {"verdict": "supported", "matched_source_id": "E-RNG", "quote": "FY2025 营收同比增长 15–20%。", "quote_number_raw": "15–20%", **dir_kwargs},
            cands_inc_rng,
        )
        assert b_sup == "uncertain", f"Opposite-direction range must NEVER verify ({dir_kwargs})"
        b_con, _ = verify_llm_judge_verdict(
            fig_dec_rng,
            {"verdict": "contradicted", "matched_source_id": "E-RNG", "quote": "FY2025 营收同比增长 15–20%。", "quote_number_raw": "15–20%", **dir_kwargs},
            cands_inc_rng,
        )
        assert b_con == "contradicted", f"Opposite-direction range must confirm conflict ({dir_kwargs})"

    # Grok R4 High #2: 下降 8–12% vs 增长 8–12%
    fig_8_12 = extract_figures("## 业绩\n\nFY2025 营收下降 8–12%。\n")[0]
    b_8_12, _ = verify_llm_judge_verdict(
        fig_8_12,
        {"verdict": "supported", "matched_source_id": "E-812", "quote": "FY2025 营收增长 8–12%。", "quote_number_raw": "8–12%", "direction": -1, "quote_direction": 1},
        [{"source_id": "E-812", "kind": "evidence", "text": "FY2025 营收增长 8–12%。"}],
    )
    assert b_8_12 == "uncertain"

    # Same-direction negative range verifies cleanly
    b_same_neg_rng, _ = verify_llm_judge_verdict(
        fig_dec_rng,
        {"verdict": "supported", "matched_source_id": "E-DEC-RNG", "quote": "FY2025 营收同比下降 15–20%。", "quote_number_raw": "15–20%"},
        [{"source_id": "E-DEC-RNG", "kind": "evidence", "text": "FY2025 营收同比下降 15–20%。"}],
    )
    assert b_same_neg_rng == "verified"

    # 2. +0.02% vs -0.02% rejected BEFORE tolerance
    fig_pos_small = extract_figures("## 利润率\n\nFY2025 利润率变动 +0.02%。\n")[0]
    ok_tol, _, _ = values_within_tolerance(fig_pos_small, -0.02, "pct")
    assert ok_tol is False
    cands_neg_small = [{"source_id": "E-SM", "kind": "evidence", "text": "FY2025 利润率变动 -0.02%。"}]
    assert verify_llm_judge_verdict(
        fig_pos_small,
        {"verdict": "supported", "matched_source_id": "E-SM", "quote": "FY2025 利润率变动 -0.02%。", "quote_number_raw": "-0.02%"},
        cands_neg_small,
    )[0] == "uncertain"
    assert verify_llm_judge_verdict(
        fig_pos_small,
        {"verdict": "contradicted", "matched_source_id": "E-SM", "quote": "FY2025 利润率变动 -0.02%。", "quote_number_raw": "-0.02%"},
        cands_neg_small,
    )[0] == "contradicted"

    # 3. Missing model direction: 同比下降 15% vs 同比增长 15% and 净流出 50 亿元 vs 净流入 50 亿元 NEVER verify
    fig_dec15 = extract_figures("## 业绩\n\nFY2025 营收同比下降 15%。\n")[0]
    assert verify_llm_judge_verdict(
        fig_dec15,
        {"verdict": "supported", "matched_source_id": "E-G15", "quote": "FY2025 营收同比增长 15%。", "quote_number_raw": "15%"},
        [{"source_id": "E-G15", "kind": "evidence", "text": "FY2025 营收同比增长 15%。"}],
    )[0] == "uncertain"

    fig_outflow = extract_figures("## 现金流\n\nFY2025 经营现金流净流出 50 亿元。\n")[0]
    assert verify_llm_judge_verdict(
        fig_outflow,
        {"verdict": "supported", "matched_source_id": "E-INF", "quote": "FY2025 经营现金流净流入 50 亿元。", "quote_number_raw": "50 亿元"},
        [{"source_id": "E-INF", "kind": "evidence", "text": "FY2025 经营现金流净流入 50 亿元。"}],
    )[0] == "uncertain"

    # 4. Undetermined direction (同比 15% with no sign, no rise/fall word, and no model direction) -> uncertain (never defaults to same sign)
    fig_ambig = extract_figures("## 业绩\n\nFY2025 营收同比 15%。\n")[0]
    b_ambig, det_ambig = verify_llm_judge_verdict(
        fig_ambig,
        {"verdict": "supported", "matched_source_id": "E-AMB", "quote": "FY2025 营收同比 15%。", "quote_number_raw": "15%"},
        [{"source_id": "E-AMB", "kind": "evidence", "text": "FY2025 营收同比 15%。"}],
    )
    assert b_ambig == "uncertain"
    assert det_ambig["incomplete_reason"] == "verify_failed"

    # 5. Same line with two identical "15%" gets distinct char_span and per-clause directions
    same_line_figs = extract_figures("## 业绩\n\nFY2025 营收同比增长 15%，净利润同比下降 15%。\n")
    assert len(same_line_figs) == 2
    assert same_line_figs[0].location["char_start"] < same_line_figs[1].location["char_start"]
    payload, _ = _build_judge_batch_payload([(0, same_line_figs[0], []), (1, same_line_figs[1], [])], section_title="业绩")
    assert payload["figures"][0]["char_span"] != payload["figures"][1]["char_span"]
    # Second "15%" (净利润同比下降 15%) must NOT verify against "+15%"
    assert verify_llm_judge_verdict(
        same_line_figs[1],
        {"verdict": "supported", "matched_source_id": "E-POS", "quote": "FY2025 净利润 +15%。", "quote_number_raw": "+15%"},
        [{"source_id": "E-POS", "kind": "evidence", "text": "FY2025 净利润 +15%。"}],
    )[0] == "uncertain"


@pytest.mark.asyncio
async def test_r5_exempt_with_external_footnote_must_verify_and_catch_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R4 High #3 & Grok R4 High #3:
    'WACC 10% [假设] [引用1]' citing an external source (12%) MUST NOT be silently exempted:
    - exempt without quote/quote_number_raw -> uncertain (not exempt);
    - exempt with quote pointing to 12% -> contradicted (same-dimension conflict);
    - exempt with quote pointing to 10% -> exempt;
    - uncited pure assumption -> still exempt."""
    thesis_conflict = {"evidence": [{"id": "E-WACC", "fact": "财报附注披露折现率 WACC 为 12%。", "figures": []}]}
    thesis_match = {"evidence": [{"id": "E-WACC", "fact": "财报附注披露折现率 WACC 为 10%。", "figures": []}]}
    draft = "## 估值\n\nWACC 10% [假设] [引用1]。\n\n## 引用\n[引用1]: evidence:E-WACC\n"

    # 1. Model returns exempt WITHOUT quote/quote_number_raw -> uncertain, NEVER exempt
    async def _judge_bare_exempt(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        return AssistResult(
            ok=True,
            data={"items": [{"id": f["id"], "verdict": "exempt", "quote_number_raw": None, "explanation": "作者假设"} for f in payload["figures"]]},
            model="m",
        )

    _make_stub_judge(monkeypatch, _judge_bare_exempt)
    r_bare = await aaudit_draft(draft, thesis_doc=thesis_conflict, use_llm_judge=True, user_id="local-dev-user")
    assert r_bare.exempt == 0
    assert len(r_bare.uncertain) == 1

    # 2. Model returns exempt WITH quote pointing to 12% -> contradicted (overrides exempt!)
    async def _judge_exempt_with_12(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        return AssistResult(
            ok=True,
            data={
                "items": [
                    {
                        "id": f["id"],
                        "verdict": "exempt",
                        "matched_source_id": "E-WACC",
                        "quote": "财报附注披露折现率 WACC 为 12%。",
                        "quote_number_raw": "12%",
                        "explanation": "带假设标签",
                    }
                    for f in payload["figures"]
                ]
            },
            model="m",
        )

    _make_stub_judge(monkeypatch, _judge_exempt_with_12)
    r_con = await aaudit_draft(draft, thesis_doc=thesis_conflict, use_llm_judge=True, user_id="local-dev-user")
    assert r_con.exempt == 0
    assert len(r_con.contradicted) == 1
    assert r_con.contradicted[0]["reason"] == "source_conflict"
    assert r_con.passed is False

    # 3. External source agrees (10%) and model cites it -> exempt passes
    async def _judge_exempt_with_10(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        return AssistResult(
            ok=True,
            data={
                "items": [
                    {
                        "id": f["id"],
                        "verdict": "exempt",
                        "matched_source_id": "E-WACC",
                        "quote": "财报附注披露折现率 WACC 为 10%。",
                        "quote_number_raw": "10%",
                        "explanation": "与附注一致的作者假设",
                    }
                    for f in payload["figures"]
                ]
            },
            model="m",
        )

    _make_stub_judge(monkeypatch, _judge_exempt_with_10)
    r_ok = await aaudit_draft(draft, thesis_doc=thesis_match, use_llm_judge=True, user_id="local-dev-user")
    assert r_ok.exempt == 1
    assert r_ok.passed is True


@pytest.mark.asyncio
async def test_r5_recall_no_20_cap_and_dedup_by_snippet_not_source_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R4 High #4 & Grok R4 Medium #2:
    1) >30 candidates are NOT truncated at 20 (all candidates recalled; batching slices by token budget);
    2) Two figures recalling different snippets from the SAME long provenance source send BOTH snippets
       in candidate_sources_pool (deduped by snippet, not by source_id), so neither becomes missing."""
    # 1. 35 evidence records: uncited target beyond rank 20 is still recalled
    fig_target = extract_figures("## 业绩\n\nFY2025 研发费用 42 亿元。\n")[0]
    ev_many = [
        {"id": f"E-PAD-{i:02d}", "period": "FY2025", "fact": f"FY2025 研发费用相关附注第 {i} 项为 {100 + i} 亿元。", "figures": []}
        for i in range(34)
    ]
    ev_many.append({"id": "E-NEEDLE", "period": "FY2025", "fact": "补充披露：研发支出四十二亿（42 亿元）。", "figures": []})
    cands_all = retrieve_candidate_sources(fig_target, thesis_doc={"evidence": ev_many})
    assert len(cands_all) == 35
    assert "E-NEEDLE" in [c["source_id"] for c in cands_all]

    # 2. Same long source with two distant figures: BOTH snippets sent in batch pool & BOTH verify
    filler = "无关财务附注说明文字。" * 250  # ~2500 chars separating the two figures
    long_body = f"业绩摘要：FY2025 营业收入为 500 亿元。{filler}现金流附注：FY2025 自由现金流为 80 亿元。"
    prov = {"P-LONG": {"body": long_body, "result_sha256": "sha-long"}}
    draft = "## 财务\n\nFY2025 营业收入为 500 亿元。\nFY2025 自由现金流为 80 亿元。\n"

    seen_pool_texts: list[str] = []

    async def _judge_long(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        pool_entries = payload.get("candidate_sources_pool") or []
        seen_pool_texts.extend(str(p.get("text") or "") for p in pool_entries)
        items = []
        for f in payload["figures"]:
            if f["raw"] == "500 亿元":
                assert any("500 亿元" in t for t in seen_pool_texts)
                items.append({
                    "id": f["id"], "verdict": "supported", "matched_source_id": "P-LONG",
                    "quote": "FY2025 营业收入为 500 亿元。", "quote_number_raw": "500 亿元", "explanation": "ok",
                })
            else:
                assert any("80 亿元" in t for t in seen_pool_texts), "Second snippet of long source was dropped!"
                items.append({
                    "id": f["id"], "verdict": "supported", "matched_source_id": "P-LONG",
                    "quote": "FY2025 自由现金流为 80 亿元。", "quote_number_raw": "80 亿元", "explanation": "ok",
                })
        return AssistResult(ok=True, data={"items": items}, model="m")

    _make_stub_judge(monkeypatch, _judge_long)
    res = await aaudit_draft(draft, provenance_records=prov, use_llm_judge=True, user_id="local-dev-user")
    assert len(seen_pool_texts) == 2, f"Expected both snippets of P-LONG in pool, got {len(seen_pool_texts)}"
    assert res.matched == 2
    assert len(res.unverified) == 0


@pytest.mark.asyncio
async def test_r5_paragraph_cache_includes_all_section_cues_and_standalone_year_cue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R4 High #5 & Grok R4 Medium #1:
    1) Standalone year cue '2024年。' -> '2025年。' invalidates downstream paragraph cache;
    2) Section's first cue sentence '以下数字均为 FY2025。' is NEVER dropped after >4 intervening cue sentences."""
    thesis_doc = {"evidence": [{"id": "E-Y", "fact": "FY2025 营收 100 亿元；FY2024 营收 80 亿元。", "figures": []}]}

    # 1. Standalone year cue: "2024年。" -> "2025年。"
    draft_2024 = "## 业绩\n\n2024年。\n\n当期营收 100 亿元 [引用1]。\n\n## 引用\n[引用1]: evidence:E-Y\n"
    draft_2025 = "## 业绩\n\n2025年。\n\n当期营收 100 亿元 [引用1]。\n\n## 引用\n[引用1]: evidence:E-Y\n"

    seen_ctx: list[str] = []

    async def _judge_y(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        items = []
        for f in payload["figures"]:
            ctx = str(f.get("context_prefix") or "")
            seen_ctx.append(ctx)
            if "2024" in ctx:
                items.append({
                    "id": f["id"], "verdict": "contradicted", "matched_source_id": "E-Y",
                    "quote": "FY2024 营收 80 亿元", "quote_number_raw": "80 亿元", "explanation": "2024 冲突",
                })
            else:
                items.append({
                    "id": f["id"], "verdict": "supported", "matched_source_id": "E-Y",
                    "quote": "FY2025 营收 100 亿元", "quote_number_raw": "100 亿元", "explanation": "2025 匹配",
                })
        return AssistResult(ok=True, data={"items": items}, model="m")

    _make_stub_judge(monkeypatch, _judge_y)
    r_24 = await aaudit_draft(draft_2024, thesis_doc=thesis_doc, use_llm_judge=True, user_id="local-dev-user")
    assert len(r_24.contradicted) == 1
    r_25 = await aaudit_draft(
        draft_2025, thesis_doc=thesis_doc, use_llm_judge=True, previous_paragraph_cache=r_24.paragraph_cache, user_id="local-dev-user"
    )
    assert len(seen_ctx) == 2, "Standalone year cue change must invalidate downstream paragraph cache"
    assert "2024年" in seen_ctx[0] and "2025年" in seen_ctx[1]
    assert r_25.matched == 1

    # 2. Grok R4 Medium #1: first cue sentence followed by 5 intervening period/currency cue sentences
    intervening = "\n\n".join(
        [
            "本表货币单位为人民币。",
            "参考口径为 Non-GAAP 经调整口径。",
            "历史基准期涵盖 FY2022。",
            "对比期包含 FY2023 通用会计准则。",
            "港币汇率按期末人民币口径折算。",
        ]
    )
    draft_long_25 = f"## 财务概览\n\n以下数字均为 FY2025。\n\n{intervening}\n\n当期营收 100 亿元 [引用1]。\n\n## 引用\n[引用1]: evidence:E-Y\n"
    draft_long_24 = f"## 财务概览\n\n以下数字均为 FY2024。\n\n{intervening}\n\n当期营收 100 亿元 [引用1]。\n\n## 引用\n[引用1]: evidence:E-Y\n"

    seen_ctx.clear()
    r_l1 = await aaudit_draft(draft_long_25, thesis_doc=thesis_doc, use_llm_judge=True, user_id="local-dev-user")
    assert r_l1.matched == 1
    r_l2 = await aaudit_draft(
        draft_long_24, thesis_doc=thesis_doc, use_llm_judge=True, previous_paragraph_cache=r_l1.paragraph_cache, user_id="local-dev-user"
    )
    assert len(seen_ctx) == 2, "Changing the first section cue after >4 intervening cues must invalidate cache"
    assert "以下数字均为 FY2024。" in seen_ctx[1]
    assert len(r_l2.contradicted) == 1


@pytest.mark.asyncio
async def test_r5_wrong_id_not_bound_and_bad_response_opted_out_of_journal_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R4 High #6:
    1) Single-figure batch returning a wrong item ID is NOT bound to the sole figure (becomes missing_item);
    2) Missing item / wrong ID / verify_failed calls mark_journal_response_non_replayable so upstream
       dalton_llm_journal refuses to replay it (is_journal_response_replayable returns False);
    3) If a replayed journal response fails verification, it marks non-replayable and retries once."""
    from src.dalton.database.llm_journal import is_journal_response_replayable, mark_journal_response_non_replayable

    # Upstream journal replay predicate rejects replayable=False while preserving row
    assert is_journal_response_replayable({"kind": "json", "data": {"items": []}}) is True
    assert is_journal_response_replayable({"kind": "json", "data": {"items": []}, "replayable": False}) is False

    figs = extract_figures("## 业绩\n\nFY2025 营收 100 亿元。\n")
    assert len(figs) == 1
    cands = [{"source_id": "E-1", "kind": "evidence", "text": "FY2025 营收 100 亿元。"}]
    batch_items = [(0, figs[0], cands)]

    marked_invocations: list[tuple[str, str]] = []

    async def _fake_mark(invocation_id: str, *, reason: str = "", conn: Any = None) -> bool:
        marked_invocations.append((invocation_id, reason))
        return True

    monkeypatch.setattr(
        audit_mod,
        "mark_journal_response_non_replayable",
        create_autospec(mark_journal_response_non_replayable, side_effect=_fake_mark),
    )

    # 1. Wrong ID in single-figure batch -> NOT bound -> missing_item + journal marked non-replayable
    async def _judge_wrong_id(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        return AssistResult(
            ok=True,
            data={
                "items": [
                    {
                        "id": "WRONG-999",
                        "verdict": "supported",
                        "matched_source_id": "E-1",
                        "quote": "FY2025 营收 100 亿元。",
                        "quote_number_raw": "100 亿元",
                        "explanation": "wrong id",
                    }
                ]
            },
            model="m",
            invocation_id="inv-wrong-id",
        )

    _make_stub_judge(monkeypatch, _judge_wrong_id)
    res_wrong = await audit_mod.judge_figures_batch_with_llm(batch_items, section_title="业绩", user_id="local-dev-user")
    assert res_wrong[0][0] == "uncertain"
    assert res_wrong[0][1]["incomplete_reason"] == "missing_item"
    assert marked_invocations == [("inv-wrong-id", "missing_item")]

    # 2. Replayed response that fails mechanical verification -> marks non-replayable and retries once with fresh call
    marked_invocations.clear()
    call_count = 0

    async def _judge_replayed_bad_then_good(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return AssistResult(
                ok=True,
                data={
                    "items": [
                        {
                            "id": "J-001",
                            "verdict": "supported",
                            "matched_source_id": "E-1",
                            "quote": "编造引文 999 亿元",
                            "quote_number_raw": "999 亿元",
                            "explanation": "stale bad replay",
                        }
                    ]
                },
                model="m",
                replayed=True,
                cached=True,
                invocation_id="inv-stale-bad",
            )
        return AssistResult(
            ok=True,
            data={
                "items": [
                    {
                        "id": "J-001",
                        "verdict": "supported",
                        "matched_source_id": "E-1",
                        "quote": "FY2025 营收 100 亿元。",
                        "quote_number_raw": "100 亿元",
                        "explanation": "fresh ok",
                    }
                ]
            },
            model="m",
            replayed=False,
            invocation_id="inv-fresh-ok",
        )

    _make_stub_judge(monkeypatch, _judge_replayed_bad_then_good)
    res_retry = await audit_mod.judge_figures_batch_with_llm(batch_items, section_title="业绩", user_id="local-dev-user")
    assert call_count == 2
    assert marked_invocations == [("inv-stale-bad", "verify_failed")]
    assert res_retry[0][0] == "verified"

    # 3. mark_journal_response_non_replayable updates response.replayable=false on state='done' without altering billing
    executed_sql: list[tuple[str, Any]] = []

    class _CurProto:
        rowcount: int = 1
        async def __aenter__(self) -> "_CurProto": ...
        async def __aexit__(self, *args: Any) -> None: ...
        async def execute(self, sql: str, params: Any = None) -> None: ...

    class _ConnProto:
        def cursor(self) -> _CurProto: ...

    cur_mock = create_autospec(_CurProto, instance=True)
    cur_mock.rowcount = 1
    cur_mock.__aenter__.return_value = cur_mock
    cur_mock.execute.side_effect = lambda sql, params=None: executed_sql.append((sql, params))
    conn_mock = create_autospec(_ConnProto, instance=True)
    conn_mock.cursor.return_value = cur_mock

    ok_marked = await mark_journal_response_non_replayable("inv-123", reason="verify_failed", conn=conn_mock)
    assert ok_marked is True
    assert len(executed_sql) == 1
    sql_txt, sql_params = executed_sql[0]
    assert "'replayable', false" in sql_txt
    assert "state = 'done'" in sql_txt
    assert "cash_usd" not in sql_txt and "usage" not in sql_txt
    assert sql_params == ("verify_failed", "inv-123")


# ---------------------------------------------------------------------------
# Round 6 mechanical verification closure tests (all 8 items)
# ---------------------------------------------------------------------------


def test_r6_1_expand_full_source_number_sign_parens_currency_scale_and_range() -> None:
    """R6 Item 1: Locate model's quoted number in source, expand both sides to the full source
    numeric expression (sign, accounting parens, currency, scale/unit, range endpoints), and
    compare using the expanded source value; truncated parts never pass."""
    # 1. "$100 million" truncated to "$100" must NOT verify draft "$100"
    fig_usd100 = extract_figures("## Financials\n\nFY2025 revenue was $100.\n")[0]
    cands_100m = [{"source_id": "E-100M", "kind": "evidence", "text": "FY2025 revenue was $100 million."}]
    b_sup, det_sup = verify_llm_judge_verdict(
        fig_usd100,
        {"verdict": "supported", "matched_source_id": "E-100M", "quote": "$100", "quote_number_raw": "$100"},
        cands_100m,
    )
    assert b_sup == "uncertain"
    assert det_sup["incomplete_reason"] == "verify_failed"
    b_con, _ = verify_llm_judge_verdict(
        fig_usd100,
        {"verdict": "contradicted", "matched_source_id": "E-100M", "quote": "$100", "quote_number_raw": "$100"},
        cands_100m,
    )
    assert b_con == "contradicted"

    # 2. Accounting negative "(15%)" truncated to "15%" must NOT verify draft "15%"
    fig_15p = extract_figures("## Margin\n\nFY2025 operating margin was 15%.\n")[0]
    cands_paren = [{"source_id": "E-PAR", "kind": "evidence", "text": "FY2025 operating margin was (15%)."}]
    b_par, det_par = verify_llm_judge_verdict(
        fig_15p,
        {"verdict": "supported", "matched_source_id": "E-PAR", "quote": "15%", "quote_number_raw": "15%"},
        cands_paren,
    )
    assert b_par == "uncertain"
    assert det_par["incomplete_reason"] == "verify_failed"

    # Accounting negative "($100 million)" truncated to "$100 million" must NOT verify draft "$100 million"
    fig_pos_100m = extract_figures("## Cash\n\nFY2025 FCF was $100 million.\n")[0]
    b_par_m, _ = verify_llm_judge_verdict(
        fig_pos_100m,
        {"verdict": "supported", "matched_source_id": "E-PARM", "quote": "$100 million", "quote_number_raw": "$100 million"},
        [{"source_id": "E-PARM", "kind": "evidence", "text": "FY2025 FCF was ($100 million)."}],
    )
    assert b_par_m == "uncertain"

    # 3. Range "15%–20%" truncated to "15%" (or "20%") must NOT verify scalar draft "15%"
    cands_rng = [{"source_id": "E-RNG", "kind": "evidence", "text": "FY2025 guidance margin is 15%–20%."}]
    b_rng, det_rng = verify_llm_judge_verdict(
        fig_15p,
        {"verdict": "supported", "matched_source_id": "E-RNG", "quote": "15%", "quote_number_raw": "15%"},
        cands_rng,
    )
    assert b_rng == "uncertain"
    assert det_rng["incomplete_reason"] == "verify_failed"

    # 4. Chinese scale "100 亿元" truncated to "100" must NOT verify draft "100 元"
    fig_100yuan = extract_figures("## 财务\n\nFY2025 营收 100 元。\n")[0]
    b_yi, _ = verify_llm_judge_verdict(
        fig_100yuan,
        {"verdict": "supported", "matched_source_id": "E-YI", "quote": "营收 100", "quote_number_raw": "100"},
        [{"source_id": "E-YI", "kind": "evidence", "text": "FY2025 营收 100 亿元。"}],
    )
    assert b_yi == "uncertain"


def test_r6_2_direction_conflict_with_clear_text_returns_uncertain() -> None:
    """R6 Item 2: When model's direction contradicts clear text direction words
    (下降/减少/净流出/negative sign/accounting parens), return uncertain."""
    # 1. "同比下降 15%" vs "同比增长 15%" with model forcing both directions to +1
    fig_dec = extract_figures("## 业绩\n\nFY2025 营收同比下降 15%。\n")[0]
    b1, d1 = verify_llm_judge_verdict(
        fig_dec,
        {
            "verdict": "supported", "matched_source_id": "E-UP",
            "quote": "FY2025 营收同比增长 15%。", "quote_number_raw": "15%",
            "direction": 1, "quote_direction": 1,
        },
        [{"source_id": "E-UP", "kind": "evidence", "text": "FY2025 营收同比增长 15%。"}],
    )
    assert b1 == "uncertain"
    assert d1["incomplete_reason"] == "verify_failed"

    # 2. Range "同比下降 8–12%" vs "同比增长 8–12%" with model forcing both directions to +1
    fig_dec_rng = extract_figures("## 业绩\n\nFY2025 营收同比下降 8–12%。\n")[0]
    b2, _ = verify_llm_judge_verdict(
        fig_dec_rng,
        {
            "verdict": "supported", "matched_source_id": "E-UP-R",
            "quote": "FY2025 营收同比增长 8–12%。", "quote_number_raw": "8–12%",
            "direction": 1, "quote_direction": 1,
        },
        [{"source_id": "E-UP-R", "kind": "evidence", "text": "FY2025 营收同比增长 8–12%。"}],
    )
    assert b2 == "uncertain"

    # 3. "减少" & "净流出" contradicting model direction +1
    fig_reduce = extract_figures("## 成本\n\nFY2025 研发费用减少 20 亿元。\n")[0]
    b3, _ = verify_llm_judge_verdict(
        fig_reduce,
        {
            "verdict": "supported", "matched_source_id": "E-ADD",
            "quote": "FY2025 研发费用增加 20 亿元。", "quote_number_raw": "20 亿元",
            "direction": 1, "quote_direction": 1,
        },
        [{"source_id": "E-ADD", "kind": "evidence", "text": "FY2025 研发费用增加 20 亿元。"}],
    )
    assert b3 == "uncertain"

    fig_inflow = extract_figures("## 现金流\n\nFY2025 经营现金流净流入 50 亿元。\n")[0]
    b4, _ = verify_llm_judge_verdict(
        fig_inflow,
        {
            "verdict": "supported", "matched_source_id": "E-OUT",
            "quote": "50 亿元", "quote_number_raw": "50 亿元",
            "direction": 1, "quote_direction": 1,
        },
        [{"source_id": "E-OUT", "kind": "evidence", "text": "FY2025 经营现金流净流出 50 亿元。"}],
    )
    assert b4 == "uncertain"

    # 4. Explicit minus sign "-15%" and accounting "(15%)" with wrong model quote_direction=+1
    fig_inc = extract_figures("## 业绩\n\nFY2025 营收同比增长 15%。\n")[0]
    for src_txt, q_raw in (("FY2025 营收变动 -15%。", "-15%"), ("FY2025 营收变动 (15%)。", "(15%)")):
        b_s, _ = verify_llm_judge_verdict(
            fig_inc,
            {
                "verdict": "contradicted", "matched_source_id": "E-SIGN",
                "quote": src_txt, "quote_number_raw": q_raw,
                "direction": 1, "quote_direction": 1,
            },
            [{"source_id": "E-SIGN", "kind": "evidence", "text": src_txt}],
        )
        assert b_s == "uncertain"

    # 5. Parenthetical direction clause "（同比下降 15%）" does NOT taint preceding "100 亿元"
    figs_paren_clause = extract_figures("## 业绩\n\nFY2025 营收 100 亿元（同比下降 15%）。\n")
    assert len(figs_paren_clause) == 2
    b_rev_ok, _ = verify_llm_judge_verdict(
        figs_paren_clause[0],
        {
            "verdict": "supported", "matched_source_id": "E-REV",
            "quote": "FY2025 营收 100 亿元。", "quote_number_raw": "100 亿元",
            "direction": 1, "quote_direction": 1,
        },
        [{"source_id": "E-REV", "kind": "evidence", "text": "FY2025 营收 100 亿元。"}],
    )
    assert b_rev_ok == "verified"


@pytest.mark.asyncio
async def test_r6_3_short_prov_id_and_footnoted_figure_only_accepts_cited_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R6 Item 3: Footnoted figures accept ONLY the exact resolved cited source (full ID match);
    short prov: IDs resolve consistently into is_cited so another source cannot exempt or verify."""
    prov = {
        "abc12345-0000-0000-0000-000000000001": {"body": "估值附注披露 WACC 为 12%。", "result_sha256": "sha-wacc-12"},
        "other999-0000-0000-0000-000000000002": {"body": "参考口径 WACC 为 10%。", "result_sha256": "sha-wacc-10"},
    }
    draft = (
        "## 估值\n\n"
        "WACC 10% [假设] [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: prov:abc12345\n"
    )
    fig = extract_figures(draft)[0]
    cands = retrieve_candidate_sources(fig, provenance_records=prov)
    cited_ids = [c["source_id"] for c in cands if c.get("is_cited")]
    assert cited_ids == ["abc12345-0000-0000-0000-000000000001"]

    # 1. Model cites OTHER source (10%) for exempt -> blocked (uncertain, NOT exempt)
    async def _judge_other_exempt(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        return AssistResult(
            ok=True,
            data={
                "items": [{
                    "id": f["id"], "verdict": "exempt",
                    "matched_source_id": "other999-0000-0000-0000-000000000002",
                    "quote": "参考口径 WACC 为 10%。", "quote_number_raw": "10%",
                    "explanation": "假设",
                } for f in payload["figures"]]
            },
            model="m",
        )

    _make_stub_judge(monkeypatch, _judge_other_exempt)
    r_other = await aaudit_draft(draft, provenance_records=prov, use_llm_judge=True, user_id="local-dev-user")
    assert r_other.exempt == 0
    assert len(r_other.uncertain) == 1

    # 2. Model returns short prefix as matched_source_id -> rejected (must match full ID)
    async def _judge_short_id(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        return AssistResult(
            ok=True,
            data={
                "items": [{
                    "id": f["id"], "verdict": "exempt",
                    "matched_source_id": "abc12345",
                    "quote": "估值附注披露 WACC 为 12%。", "quote_number_raw": "12%",
                    "explanation": "short id",
                } for f in payload["figures"]]
            },
            model="m",
        )

    _make_stub_judge(monkeypatch, _judge_short_id)
    r_short = await aaudit_draft(draft, provenance_records=prov, use_llm_judge=True, user_id="local-dev-user")
    assert r_short.exempt == 0
    assert len(r_short.uncertain) == 1

    # 3. Model cites full ID of cited source (12%) -> conflict caught!
    async def _judge_full_cited(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        return AssistResult(
            ok=True,
            data={
                "items": [{
                    "id": f["id"], "verdict": "exempt",
                    "matched_source_id": "abc12345-0000-0000-0000-000000000001",
                    "quote": "估值附注披露 WACC 为 12%。", "quote_number_raw": "12%",
                    "explanation": "与所引来源冲突",
                } for f in payload["figures"]]
            },
            model="m",
        )

    _make_stub_judge(monkeypatch, _judge_full_cited)
    r_con = await aaudit_draft(draft, provenance_records=prov, use_llm_judge=True, user_id="local-dev-user")
    assert len(r_con.contradicted) == 1
    assert r_con.exempt == 0

    # 4. Non-exempt footnoted figure also rejects uncited source on supported
    draft_fact = "## 业绩\n\nFY2025 营收 100 亿元 [引用1]。\n\n## 引用\n[引用1]: prov:abc12345\n"
    prov_fact = {
        "abc12345-0000-0000-0000-000000000001": {"body": "FY2025 营收 200 亿元。"},
        "other999-0000-0000-0000-000000000002": {"body": "FY2025 营收 100 亿元。"},
    }

    async def _judge_wrong_src_sup(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        return AssistResult(
            ok=True,
            data={
                "items": [{
                    "id": f["id"], "verdict": "supported",
                    "matched_source_id": "other999-0000-0000-0000-000000000002",
                    "quote": "FY2025 营收 100 亿元。", "quote_number_raw": "100 亿元",
                    "explanation": "wrong source",
                } for f in payload["figures"]]
            },
            model="m",
        )

    _make_stub_judge(monkeypatch, _judge_wrong_src_sup)
    r_sup_wrong = await aaudit_draft(draft_fact, provenance_records=prov_fact, use_llm_judge=True, user_id="local-dev-user")
    assert r_sup_wrong.matched == 0
    assert len(r_sup_wrong.uncertain) == 1


@pytest.mark.asyncio
async def test_r6_4_long_cited_source_sent_in_full_and_truncated_never_unverified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R6 Item 4: When a footnoted long source has no same-value recall hit, send ALL segments
    within token budget; never mark unverified if the cited source was not read in full."""
    filler = "公司业务与行业背景说明段落，无营收数据。" * 450  # ~9,000 Chinese chars
    long_body = f"财报摘要前言。{filler}核心财务数据：FY2025 营业收入为 300 亿元。"
    prov = {"P-FULL-LONG": {"body": long_body, "result_sha256": "sha-full-long"}}
    draft = "## 业绩\n\nFY2025 营业收入为 100 亿元 [引用1]。\n\n## 引用\n[引用1]: prov:P-FULL-LONG\n"

    # 1. Full cited source is chunked and ALL text (including tail 300 亿元) reaches judge -> conflict!
    seen_texts: list[str] = []

    async def _judge_chunks(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        pool_texts = [str(p.get("text") or "") for p in payload.get("candidate_sources_pool") or []]
        seen_texts.extend(pool_texts)
        items = []
        for f in payload["figures"]:
            if any("300 亿元" in t for t in pool_texts):
                items.append({
                    "id": f["id"], "verdict": "contradicted", "matched_source_id": "P-FULL-LONG",
                    "quote": "核心财务数据：FY2025 营业收入为 300 亿元。", "quote_number_raw": "300 亿元",
                    "explanation": "原文后文写 300 亿元，与草稿 100 亿元冲突",
                })
            else:
                items.append({"id": f["id"], "verdict": "unverified", "quote_number_raw": None, "explanation": "本段未见"})
        return AssistResult(ok=True, data={"items": items}, model="m")

    _make_stub_judge(monkeypatch, _judge_chunks)
    r_con = await aaudit_draft(draft, provenance_records=prov, use_llm_judge=True, user_id="local-dev-user")
    assert any("300 亿元" in t for t in seen_texts), "Tail of long cited source must be sent to judge"
    assert len(r_con.contradicted) == 1
    assert len(r_con.unverified) == 0

    # 2. If cited candidate is truncated (not read in full), model "unverified" MUST become "uncertain"
    fig_100 = extract_figures(draft)[0]
    b_trunc, det_trunc = verify_llm_judge_verdict(
        fig_100,
        {"verdict": "unverified", "quote_number_raw": None, "explanation": "开头没看到"},
        [{"source_id": "P-FULL-LONG", "kind": "prov", "text": "财报摘要前言。", "is_cited": True, "source_truncated": True}],
    )
    assert b_trunc == "uncertain"
    assert det_trunc["incomplete_reason"] == "source_truncated"


@pytest.mark.asyncio
async def test_r6_5_single_item_over_budget_splits_into_multiple_calls_and_merges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R6 Item 5: A single figure whose candidates exceed the token budget (e.g. a huge cited
    source chunked in full) is sliced into multiple budget-bounded LLM calls; any conflict wins
    immediately; unverified only if all miss; meanwhile 299 zero-relevance provenance records on
    an uncited figure are filtered out rather than exploding into 16 single-figure calls."""
    # 0. Verify 299 zero-relevance provenance records do NOT explode uncited aaudit_draft
    pad_txt = "公司财报与行业调研补充资料说明文字，记录常规披露内容与历史对比数据。" * 30
    prov_300: dict[str, dict[str, Any]] = {
        f"P-{i:03d}": {"body": f"来源{i:03d}：{pad_txt}"} for i in range(299)
    }
    prov_300["P-299"] = {"body": f"来源299：{pad_txt} FY2025 营业收入为 300 亿元。"}
    draft_uncited = "## 业绩\n\nFY2025 营业收入为 100 亿元。\n"

    fig_u = extract_figures(draft_uncited)[0]
    cands_all = retrieve_candidate_sources(fig_u, provenance_records=prov_300)
    full_payload, _ = _build_judge_batch_payload([(0, fig_u, cands_all)], section_title="业绩")
    assert _estimate_json_tokens(json.dumps(full_payload, ensure_ascii=False)) > 20000
    batches_u = _split_judge_batches_by_budget([(0, fig_u, cands_all)], max_items=50, token_budget=20000, section_title="业绩")
    assert len(batches_u) > 1
    for b in batches_u:
        bp, _ = _build_judge_batch_payload(b, section_title="业绩")
        assert _estimate_json_tokens(json.dumps(bp, ensure_ascii=False)) <= 20000

    uncited_calls = 0

    async def _judge_uncited_pruned(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        nonlocal uncited_calls
        uncited_calls += 1
        pool = payload.get("candidate_sources_pool") or []
        f_id = payload["figures"][0]["id"]
        assert any(p.get("source_id") == "P-299" for p in pool)
        return AssistResult(
            ok=True,
            data={
                "items": [{
                    "id": f_id, "verdict": "contradicted", "matched_source_id": "P-299",
                    "quote": "FY2025 营业收入为 300 亿元。", "quote_number_raw": "300 亿元",
                    "explanation": "冲突",
                }]
            },
            model="m",
        )

    _make_stub_judge(monkeypatch, _judge_uncited_pruned)
    r_pruned = await aaudit_draft(draft_uncited, provenance_records=prov_300, use_llm_judge=True, user_id="local-dev-user")
    assert uncited_calls == 1, f"Zero-relevance provenance noise must not explode into many calls, got {uncited_calls}"
    assert len(r_pruned.contradicted) == 1

    # 1. Single figure citing a genuinely huge source (> token budget) slices into multiple budget-bounded calls
    huge_filler = "".join(f"第{k:03d}段公司年报附注与行业合规披露常规描述，不涉及营业收入具体金额。" for k in range(600))
    prov_huge = {
        "P-HUGE": {"body": f"年报前言。{huge_filler} 核心披露：FY2025 营业收入为 300 亿元。"}
    }
    draft = "## 业绩\n\nFY2025 营业收入为 100 亿元 [引用1]。\n\n## 引用\n[引用1]: prov:P-HUGE\n"
    fig = extract_figures(draft)[0]
    cands = retrieve_candidate_sources(fig, provenance_records=prov_huge)
    batches = _split_judge_batches_by_budget([(0, fig, cands)], max_items=50, section_title="业绩")
    assert len(batches) > 1
    for b in batches:
        bp, _ = _build_judge_batch_payload(b, section_title="业绩")
        assert _estimate_json_tokens(json.dumps(bp, ensure_ascii=False)) <= audit_mod._JUDGE_BATCH_TOKEN_BUDGET

    # 2. Any slice finding conflict -> final verdict is contradicted (even if another slice errors!)
    call_count = 0

    async def _judge_one_conflict(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        nonlocal call_count
        call_count += 1
        assert _estimate_json_tokens(json.dumps(payload, ensure_ascii=False)) <= audit_mod._JUDGE_BATCH_TOKEN_BUDGET
        pool = payload.get("candidate_sources_pool") or []
        f_id = payload["figures"][0]["id"]
        if any("300 亿元" in str(p.get("text") or "") for p in pool):
            return AssistResult(
                ok=True,
                data={
                    "items": [{
                        "id": f_id, "verdict": "contradicted", "matched_source_id": "P-HUGE",
                        "quote": "FY2025 营业收入为 300 亿元。", "quote_number_raw": "300 亿元",
                        "explanation": "冲突",
                    }]
                },
                model="m",
            )
        if call_count == 1:
            return AssistResult(ok=False, error="transient error", model="m")
        return AssistResult(ok=True, data={"items": [{"id": f_id, "verdict": "unverified", "quote_number_raw": None, "explanation": "未命中"}]}, model="m")

    _make_stub_judge(monkeypatch, _judge_one_conflict)
    r_con = await aaudit_draft(draft, provenance_records=prov_huge, use_llm_judge=True, user_id="local-dev-user")
    assert call_count == len(batches)
    assert len(r_con.contradicted) == 1
    assert len(r_con.unverified) == 0

    # 3. All slices succeed and all miss -> unverified
    async def _judge_all_miss(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        f_id = payload["figures"][0]["id"]
        return AssistResult(ok=True, data={"items": [{"id": f_id, "verdict": "unverified", "quote_number_raw": None, "explanation": "未命中"}]}, model="m")

    _make_stub_judge(monkeypatch, _judge_all_miss)
    r_miss = await aaudit_draft(draft, provenance_records=prov_huge, use_llm_judge=True, user_id="local-dev-user")
    assert len(r_miss.unverified) == 1
    assert len(r_miss.contradicted) == 0
    assert len(r_miss.uncertain) == 0

    # 4. One slice fails while others miss -> uncertain (NOT unverified)
    err_calls = 0

    async def _judge_one_err_rest_miss(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        nonlocal err_calls
        err_calls += 1
        f_id = payload["figures"][0]["id"]
        if err_calls == 1:
            return AssistResult(ok=False, error="timeout", model="m")
        return AssistResult(ok=True, data={"items": [{"id": f_id, "verdict": "unverified", "quote_number_raw": None, "explanation": "未命中"}]}, model="m")

    _make_stub_judge(monkeypatch, _judge_one_err_rest_miss)
    r_inc = await aaudit_draft(draft, provenance_records=prov_huge, use_llm_judge=True, user_id="local-dev-user")
    assert len(r_inc.uncertain) == 1
    assert len(r_inc.unverified) == 0


@pytest.mark.asyncio
async def test_r6_6_paragraph_cache_key_includes_full_upstream_relative_period_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R6 Item 6: Paragraph cache key & context_prefix include full upstream prose context
    (including English/Chinese relative period transitions like latest/previous quarter, 本季度/上一季度)."""
    thesis_doc = {
        "evidence": [
            {"id": "E-Q", "fact": "Latest quarter revenue was $100 million; previous quarter revenue was $80 million.", "figures": []}
        ]
    }
    draft_latest = "## Results\n\nWe turn to the latest quarter.\n\nRevenue reached $100 million [引用1].\n\n## 引用\n[引用1]: evidence:E-Q\n"
    draft_prev = "## Results\n\nWe turn to the previous quarter.\n\nRevenue reached $100 million [引用1].\n\n## 引用\n[引用1]: evidence:E-Q\n"

    seen_ctx: list[str] = []

    async def _judge_rel(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        items = []
        for f in payload["figures"]:
            ctx = str(f.get("context_prefix") or "")
            seen_ctx.append(ctx)
            if "previous quarter" in ctx or "上一季度" in ctx:
                items.append({
                    "id": f["id"], "verdict": "contradicted", "matched_source_id": "E-Q",
                    "quote": "previous quarter revenue was $80 million", "quote_number_raw": "$80 million",
                    "explanation": "上一季度为 80M",
                })
            else:
                items.append({
                    "id": f["id"], "verdict": "supported", "matched_source_id": "E-Q",
                    "quote": "Latest quarter revenue was $100 million", "quote_number_raw": "$100 million",
                    "explanation": "本季度为 100M",
                })
        return AssistResult(ok=True, data={"items": items}, model="m")

    _make_stub_judge(monkeypatch, _judge_rel)
    r1 = await aaudit_draft(draft_latest, thesis_doc=thesis_doc, use_llm_judge=True, user_id="local-dev-user")
    assert r1.matched == 1
    r2 = await aaudit_draft(
        draft_prev, thesis_doc=thesis_doc, use_llm_judge=True,
        previous_paragraph_cache=r1.paragraph_cache, user_id="local-dev-user",
    )
    assert len(seen_ctx) == 2
    assert "We turn to the latest quarter." in seen_ctx[0]
    assert "We turn to the previous quarter." in seen_ctx[1]
    assert len(r2.contradicted) == 1

    # Chinese relative period: 本季度 -> 上一季度
    seen_ctx.clear()
    draft_cn_cur = "## 季度回顾\n\n本季度表现如下。\n\n营收 $100 million [引用1]。\n\n## 引用\n[引用1]: evidence:E-Q\n"
    draft_cn_prev = "## 季度回顾\n\n上一季度表现如下。\n\n营收 $100 million [引用1]。\n\n## 引用\n[引用1]: evidence:E-Q\n"
    rc1 = await aaudit_draft(draft_cn_cur, thesis_doc=thesis_doc, use_llm_judge=True, user_id="local-dev-user")
    assert rc1.matched == 1
    rc2 = await aaudit_draft(
        draft_cn_prev, thesis_doc=thesis_doc, use_llm_judge=True,
        previous_paragraph_cache=rc1.paragraph_cache, user_id="local-dev-user",
    )
    assert len(seen_ctx) == 2
    assert "本季度表现如下。" in seen_ctx[0]
    assert "上一季度表现如下。" in seen_ctx[1]
    assert len(rc2.contradicted) == 1


@pytest.mark.asyncio
async def test_r6_7_assist_json_marks_both_initial_and_repair_parse_failures_non_replayable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R6 Item 7: When both initial and repair responses fail structured parsing, BOTH
    journal invocations are marked non-replayable while preserving billing/usage records."""
    from src.dalton.database import llm_journal as journal_mod
    from src.dalton.llm import assist as assist_mod
    from src.dalton.llm.complete import DaltonCompleteResult, dalton_complete

    marked: list[tuple[str, str]] = []

    async def _fake_mark(invocation_id: str, *, reason: str = "", conn: Any = None) -> bool:
        marked.append((invocation_id, reason))
        return True

    monkeypatch.setattr(
        journal_mod,
        "mark_journal_response_non_replayable",
        create_autospec(journal_mod.mark_journal_response_non_replayable, side_effect=_fake_mark),
    )

    call_n = 0

    async def _bad_complete(*args: Any, **kwargs: Any) -> DaltonCompleteResult:
        nonlocal call_n
        call_n += 1
        return DaltonCompleteResult(
            ok=True,
            text='{"wrong_key": 1}',
            model="test-model",
            status="done",
            cash_usd=0.01 * call_n,
            usage={"input_tokens": 100, "output_tokens": 20},
            invocation_id=f"inv-bad-{call_n}",
        )

    monkeypatch.setattr(
        assist_mod,
        "dalton_complete",
        create_autospec(dalton_complete, side_effect=_bad_complete),
    )

    schema = {
        "type": "object",
        "properties": {"items": {"type": "array"}},
        "required": ["items"],
        "additionalProperties": False,
    }
    res = await assist_mod.assist_json(
        task="audit.judge",
        instructions="return items",
        payload={"figures": []},
        schema=schema,
        user_id="local-dev-user",
        model="test-model",
        llm_service=object(),
    )
    assert res.ok is False
    assert call_n == 2
    assert len(marked) == 2
    assert marked[0][0] == "inv-bad-1"
    assert marked[1][0] == "inv-bad-2"
    assert res.cost_usd == pytest.approx(0.03)
    assert res.invocation_id == "inv-bad-2"


@pytest.mark.asyncio
async def test_r6_8_source_read_failure_becomes_uncertain_skips_cache_and_not_broken_ref(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R6 Item 8: Provenance / evidence read errors mark affected items as uncertain and skip
    caching, NEVER flagging them as broken references (引用失效)."""
    monkeypatch.setenv("DALTON_AUDIT_CACHE_KEY", "unit-test-r6-source-read-err")

    class _BackendProto:
        async def aread_text(self, path: str) -> str | None: ...
        async def awrite_text(self, path: str, content: str) -> None: ...

    # Case A: Provenance DB query fails -> prov:P-001 becomes uncertain, NOT broken_ref, no cache written
    draft_prov = "## 业绩\n\nFY2025 营收 100 亿元 [引用1]。\n\n## 引用\n[引用1]: prov:P-001\n"
    files_a: dict[str, str] = {"drafts/prov_err.md": draft_prov}
    backend_a = create_autospec(_BackendProto, instance=True)
    backend_a.aread_text.side_effect = lambda p: files_a.get(p)
    backend_a.awrite_text.side_effect = lambda p, c: files_a.__setitem__(p, c)

    monkeypatch.setattr(
        publish_svc,
        "verify_workspace_access",
        create_autospec(dalton_auth.verify_workspace_access, return_value={"workspace_id": "ws-1"}),
    )
    monkeypatch.setattr(
        publish_svc.db_knowledge,
        "latest_valid_version",
        create_autospec(publish_svc.db_knowledge.latest_valid_version, return_value=None),
    )

    monkeypatch.setattr(
        publish_svc,
        "get_db_connection",
        create_autospec(publish_svc.get_db_connection, side_effect=RuntimeError("postgres connection timeout")),
    )

    res_a = await publish_svc.run_check_draft(
        workspace_id="ws-1",
        draft_path="drafts/prov_err.md",
        backend=backend_a,
        models_doc={},
        use_llm_judge=True,
        user_id="local-dev-user",
    )
    assert res_a["ok"] is True
    aud_a = res_a["audit"]
    assert aud_a["uncertain"] == 1
    assert aud_a["unverified"] == 0
    assert aud_a["broken_ref_keys"] == []
    assert aud_a["uncertain_items"][0]["incomplete_reason"] == "source_read_error"
    assert "<!-- dalton:audit-cache" not in files_a["drafts/prov_err.audit.md"]
    assert "drafts/prov_err.audit.cache.json" not in files_a

    # Case B: Evidence ref file read raises OSError -> affected evidence item becomes uncertain, skips cache
    draft_ev = "## 业绩\n\nFY2025 营收 100 亿元 [引用1]。\n\n## 引用\n[引用1]: evidence:E-REF-ERR\n"
    thesis_ev = {
        "evidence": [{
            "id": "E-REF-ERR",
            "fact": "详见附件财报正文。",
            "source": {"ref": "research/filing.md"},
            "figures": [],
        }]
    }
    files_b: dict[str, str] = {"drafts/ev_err.md": draft_ev}

    async def _read_b(path: str) -> str | None:
        if path == "research/filing.md":
            raise OSError("sandbox read I/O error")
        return files_b.get(path)

    backend_b = create_autospec(_BackendProto, instance=True)
    backend_b.aread_text.side_effect = _read_b
    backend_b.awrite_text.side_effect = lambda p, c: files_b.__setitem__(p, c)

    async def _judge_unv(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        return AssistResult(
            ok=True,
            data={"items": [{"id": f["id"], "verdict": "unverified", "quote_number_raw": None, "explanation": "附件未读到"} for f in payload["figures"]]},
            model="m",
        )

    _make_stub_judge(monkeypatch, _judge_unv)
    res_b = await publish_svc.run_check_draft(
        workspace_id="ws-1",
        draft_path="drafts/ev_err.md",
        backend=backend_b,
        thesis_doc=thesis_ev,
        models_doc={},
        provenance_records={},
        use_llm_judge=True,
        user_id="local-dev-user",
    )
    assert res_b["ok"] is True
    aud_b = res_b["audit"]
    assert aud_b["uncertain"] == 1
    assert aud_b["unverified"] == 0
    assert aud_b["broken_ref_keys"] == []
    assert aud_b["uncertain_items"][0]["incomplete_reason"] == "source_read_error"
    assert "<!-- dalton:audit-cache" not in files_b["drafts/ev_err.audit.md"]
    assert "drafts/ev_err.audit.cache.json" not in files_b
