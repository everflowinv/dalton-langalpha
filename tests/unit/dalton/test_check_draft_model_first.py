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

    # Two periods of tax rate (17% and 15%) must never verify gross margin +200bp
    thesis_tax = {
        "evidence": [
            {"id": "E-TAX", "fact": "FY2024 有效税率 17%，FY2025 有效税率 15%。", "figures": []}
        ]
    }
    draft_bp = "## 盈利\n\nFY2025 毛利率同比提升 200bp [引用1]。\n\n## 引用\n[引用1]: evidence:E-TAX\n"

    async def _judge_bp(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        return AssistResult(
            ok=True,
            data={"items": [{"id": f["id"], "verdict": "unverified", "explanation": "来源仅含有效税率，不含毛利率"} for f in payload["figures"]]},
            model="m",
        )

    _make_stub_judge(monkeypatch, _judge_bp)
    res_bp = await aaudit_draft(draft_bp, thesis_doc=thesis_tax, use_llm_judge=True, user_id="local-dev-user")
    assert res_bp.matched == 0
    assert len(res_bp.unverified) == 1


# ---------------------------------------------------------------------------
# Codex R3 High #2: Cross-entity & cross-segment must NOT verify
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_codex_r3_h2_cross_entity_and_cross_segment_never_verified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """'FY2025 美团营收 100 亿元' citing '京东营收 100 亿元，美团营收 300 亿元' must report conflict,
    never verified via JD's 100; '国内收入占比 40%' vs '海外收入占比 40%' must NOT verify."""
    thesis_doc = {
        "evidence": [
            {"id": "E-ENTITY", "period": "FY2025", "fact": "FY2025 京东营收 100 亿元，美团营收 300 亿元。", "figures": []},
            {"id": "E-SEG", "period": "FY2025", "fact": "FY2025 海外收入占比为 40%。", "figures": []},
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
                    "id": f["id"], "verdict": "unverified",
                    "explanation": "来源仅给出海外收入占比 40%，未提供国内收入占比",
                })
        return AssistResult(ok=True, data={"items": items}, model="m")

    _make_stub_judge(monkeypatch, _judge)
    res = await aaudit_draft(draft, thesis_doc=thesis_doc, use_llm_judge=True, user_id="local-dev-user")
    assert res.matched == 0
    assert len(res.contradicted) == 1
    assert res.contradicted[0]["raw"] == "100 亿元"
    assert len(res.unverified) == 1
    assert res.unverified[0]["raw"] == "40%"


# ---------------------------------------------------------------------------
# Codex R3 High #3: Cross-period quote & no growth_ok bypass
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_codex_r3_h3_cross_period_and_no_growth_ok_bypass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FY2025 营收 100 亿 vs 'FY2024 营收 100 亿、FY2025 营收 300 亿' must flag conflict;
    '营收同比增长 15%' vs '净利润同比增长 15%' must NOT verify."""
    thesis_doc = {
        "evidence": [
            {"id": "E-PER", "fact": "FY2024 营收 100 亿元，FY2025 营收 300 亿元。", "figures": []},
            {"id": "E-GRW", "period": "FY2025", "fact": "FY2025 净利润同比增长 15%。", "figures": []},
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
                    "id": f["id"], "verdict": "unverified",
                    "explanation": "来源仅给出净利润同比增长 15%，无营收增速",
                })
        return AssistResult(ok=True, data={"items": items}, model="m")

    _make_stub_judge(monkeypatch, _judge)
    res = await aaudit_draft(draft, thesis_doc=thesis_doc, use_llm_judge=True, user_id="local-dev-user")
    assert res.matched == 0
    assert len(res.contradicted) == 1
    assert res.contradicted[0]["raw"] == "100 亿元"
    assert len(res.unverified) == 1
    assert res.unverified[0]["raw"] == "15%"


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

    # 2. Model says contradicted, but after unit conversion values are equal -> upgraded to verified
    b_flip, _ = verify_llm_judge_verdict(
        fig_rev,
        {"verdict": "contradicted", "matched_source_id": "E-1", "quote": "3Q26 营业利润为 845.0 百万元。", "quote_number_raw": "845.0 百万元"},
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
async def test_paragraph_cache_invalidation_by_cited_source_and_uncited_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Editing E-B invalidates ONLY the paragraph citing E-B (paragraph citing E-A hits cache);
    editing any workspace source invalidates an uncited paragraph."""
    thesis_v1 = {
        "evidence": [
            {"id": "E-A", "period": "FY2025", "fact": "FY2025 营收 500 亿元。", "figures": []},
            {"id": "E-B", "period": "FY2025", "fact": "FY2025 净利润 80 亿元。", "figures": []},
        ]
    }
    thesis_v2 = {
        "evidence": [
            {"id": "E-A", "period": "FY2025", "fact": "FY2025 营收 500 亿元。", "figures": []},
            {"id": "E-B", "period": "FY2025", "fact": "FY2025 净利润 90 亿元。", "figures": []},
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
                items.append({"id": f["id"], "verdict": "unverified", "explanation": "无来源"})
        return AssistResult(ok=True, data={"items": items}, model="m")

    _make_stub_judge(monkeypatch, _judge)
    r1 = await aaudit_draft(draft, thesis_doc=thesis_v1, use_llm_judge=True, user_id="local-dev-user")
    assert sorted(judged_rounds[0]) == ["40 亿元", "500 亿元", "80 亿元"]

    # Update E-B only: paragraph 1 (citing E-A) MUST hit cache; paragraph 2 (citing E-B) & paragraph 3 (uncited) re-run
    judged_rounds.clear()
    await aaudit_draft(
        draft,
        thesis_doc=thesis_v2,
        use_llm_judge=True,
        previous_paragraph_cache=r1.paragraph_cache,
        user_id="local-dev-user",
    )
    rejudged = sorted(raw for batch in judged_rounds for raw in batch)
    assert "500 亿元" not in rejudged, f"Paragraph citing untouched E-A should hit cache: {rejudged}"
    assert rejudged == ["40 亿元", "80 亿元"]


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
