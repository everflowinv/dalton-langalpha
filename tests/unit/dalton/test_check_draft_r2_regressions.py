"""Round 2 regression tests for check_draft driven by production flag_sample.json (180 items).

Covers all 7 Round 2 requirements:
1. Markdown table row+column matching & cell-local cumulative note isolation.
2. Derived figure formula recomputation (shares, diffs, ratios, multiples, growth) and missing-component classification.
3. Parsing fixes (negative prefix wording, ranges, scales/raw numbers, comparison periods, non-figure skipping, trailing citations, broker/peer model-cell rule).
4. Author judgements & model outputs (annotated -> exempt, unannotated -> missing_annotation, not missing source).
5. Evidence key parsing (vendor labels, tickers, SEC accession IDs) & single merged broken-ref line.
6. Timeout prioritization (conflict candidates & summary/first sections first; unjudged collapsed to top count).
7. High-confidence report capped at 20 rows sorted by impact, preserving file paths and one-line summary_line.
Plus: all 6 TRUE-missing items still reported, and full 180-item fixture statistics test with create_autospec LLM stub.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import pytest

from src.dalton.llm.assist import AssistResult, assist_json
from src.dalton.publish import audit as audit_mod
from src.dalton.publish import numbers as numbers_mod
from src.dalton.publish.audit import (
    AuditResult,
    aaudit_draft,
    is_broken_ref_item,
    is_derived_missing_item,
    is_missing_annotation_item,
    is_true_missing_item,
    render_audit_md,
)
from src.dalton.publish.match import (
    MatchOutcome,
    apply_author_judgement_classification,
    apply_derived_figure_matching,
    match_figures,
)
from src.dalton.publish.numbers import extract_figures, is_non_evidence_key

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "check_draft_flag_sample.json"

# 1-indexed positions of the 6 confirmed TRUE-missing items in flag_sample.json
TRUE_MISSING_INDICES_1BASED = (70, 96, 103, 105, 115, 155)


def _load_flag_sample() -> list[dict[str, Any]]:
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


def _sample_record(idx_1based: int) -> dict[str, Any]:
    return _load_flag_sample()[idx_1based - 1]


def _make_uncertain_assist_stub():
    """Return a create_autospec stub for assist_json that returns 'uncertain' (无法判断)."""
    stub = create_autospec(assist_json, spec_set=True)

    async def _side_effect(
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
                            "period": f.get("period") or "",
                            "unit": f.get("unit") or "other",
                            "kind": "reported",
                        }
                        for f in payload.get("extracted_figures") or []
                    ],
                    "extra_figures": [],
                },
                model="test-stub",
            )
        if task == "audit.judge":
            figs = payload.get("figures") or []
            return AssistResult(
                ok=True,
                data={
                    "items": [
                        {
                            "id": f["id"],
                            "verdict": "uncertain",
                            "matched_source_id": "",
                            "quote": "",
                            "quote_number_raw": "",
                            "quote_metric_raw": "",
                            "explanation": "无法判断",
                        }
                        for f in figs
                    ]
                },
                model="test-stub",
            )
        return AssistResult(ok=False, error="unexpected task")

    stub.side_effect = _side_effect
    return stub


def _normalize_raw_for_lookup(raw: str) -> str:
    return re.sub(r"[\s,，+＋\-−]", "", str(raw or "")).lower()


def _find_outcome_for_sample_raw(outcomes: list[MatchOutcome], sample_raw: str) -> MatchOutcome | None:
    """Locate the MatchOutcome corresponding to ``sample_raw`` (supporting merged ranges & unit-attached spans)."""
    target = str(sample_raw or "").strip()
    if not target:
        return None
    for o in outcomes:
        if o.figure.raw == target:
            return o
    norm_t = _normalize_raw_for_lookup(target)
    # Only allow substring match when target isn't a short bare integer (avoid '3' matching '3Q 550 亿...')
    if norm_t and not re.fullmatch(r"\d{1,3}", norm_t):
        for o in outcomes:
            norm_r = _normalize_raw_for_lookup(o.figure.raw)
            if norm_r == norm_t or norm_t in norm_r:
                return o
    # Fallback by numeric value match (only when target has a clear numeric value)
    m_num = re.fullmatch(r"[+\-−]?(\d+(?:,\d{3})*(?:\.\d+)?)\s*(?:%|％|x|倍|元|美元|港元|亿元|亿美元|百万元|百万美元|万|亿|bp|bps)?", target, re.IGNORECASE)
    if m_num:
        val = float(m_num.group(1).replace(",", ""))
        for o in outcomes:
            loc = o.figure.location or {}
            if abs(abs(o.figure.value) - val) <= 1e-6:
                return o
            if loc.get("range_low") is not None and loc.get("range_high") is not None:
                if abs(abs(float(loc["range_low"])) - val) <= 1e-6 or abs(abs(float(loc["range_high"])) - val) <= 1e-6:
                    return o
    return None


def _build_sources_from_sample_record(rec: dict[str, Any]) -> tuple[str, dict[str, Any], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Reconstruct draft snippet + thesis_doc + model_cells + provenance_records from a single sample record."""
    item = rec["item"]
    sent = str(item.get("sentence") or "")
    hint = str(item.get("hint") or "")
    cands = item.get("candidates") or []

    # Build synthetic citation definitions for any `[引用N]` appearing in the sentence
    fn_nums = list(dict.fromkeys(re.findall(r"\[引用(\d+)\]", sent)))
    ref_lines: list[str] = []

    evidence_by_id: dict[str, dict[str, Any]] = {}
    model_cells: dict[str, dict[str, Any]] = {}
    provenance_records: dict[str, dict[str, Any]] = {}

    ev_ids: list[str] = []
    model_ids: list[str] = []
    prov_ids: list[str] = []

    for c in cands:
        cid = str(c.get("id") or "").strip()
        ckind = str(c.get("kind") or "").strip()
        if not cid:
            continue
        if ckind == "evidence":
            if cid not in evidence_by_id:
                evidence_by_id[cid] = {"id": cid, "fact": "", "figures": []}
                ev_ids.append(cid)
            if c.get("value") is not None:
                evidence_by_id[cid]["figures"].append(
                    {
                        "metric": str(c.get("metric") or ""),
                        "period": str(c.get("period") or ""),
                        "value": c.get("value"),
                        "unit": str(c.get("unit") or "other"),
                    }
                )
        elif ckind == "model":
            norm_cid = cid.replace("!", "#", 1)
            if norm_cid not in model_cells:
                model_ids.append(norm_cid)
            model_cells[norm_cid] = {
                "value": c.get("value"),
                "unit": str(c.get("unit") or "other"),
                "period": str(c.get("period") or ""),
                "metric": str(c.get("metric") or ""),
                "from_xlsx": True,
            }
        elif ckind == "prov":
            if cid not in provenance_records:
                prov_ids.append(cid)
                provenance_records[cid] = {"body": ""}
            if c.get("value") is not None:
                provenance_records[cid]["body"] += f" {c.get('period') or ''} {c.get('value')} {c.get('unit') or ''}"

    # Also detect broken evidence/prov keys mentioned in the old hint
    broken_target: str | None = None
    m_ev_nf = re.search(r"Evidence\s+([^\s]+)\s+not found", hint)
    if m_ev_nf:
        broken_target = f"evidence:{m_ev_nf.group(1)}"
    else:
        m_prov_nf = re.search(r"Provenance record\s+([^\s]+)\s+not found", hint)
        if m_prov_nf:
            broken_target = f"prov:{m_prov_nf.group(1)}"

    # Map footnote numbers to available targets
    targets_pool: list[str] = []
    if broken_target:
        targets_pool.append(broken_target)
    targets_pool.extend(f"evidence:{eid}" for eid in ev_ids)
    targets_pool.extend(f"model:{mid}" for mid in model_ids)
    targets_pool.extend(f"prov:{pid}" for pid in prov_ids)

    if fn_nums and targets_pool:
        for i, fnum in enumerate(fn_nums):
            tgt = targets_pool[min(i, len(targets_pool) - 1)]
            ref_lines.append(f"[引用{fnum}]: {tgt}")
    elif fn_nums and "没有对应项" in hint:
        # Preserve that the draft had a `## 引用` section where `[引用N]` was genuinely missing
        ref_lines.append("[引用999]: evidence:E-OTHER")
    elif fn_nums:
        # Timed-out records in flag_sample.json had empty candidates[] despite carrying `[引用N]` in the draft;
        # provide stub evidence entries so the fixture preserves footnote presence rather than faking unfootnoted.
        for fnum in fn_nums:
            stub_id = f"E-STUB-{fnum}"
            evidence_by_id[stub_id] = {"id": stub_id, "fact": "", "figures": []}
            ref_lines.append(f"[引用{fnum}]: evidence:{stub_id}")

    # Wrap isolated Markdown table rows with a minimal N-column header so table parsing runs as in real drafts
    if sent.lstrip().startswith("|"):
        n_cols = max(2, len([c for c in sent.strip().strip("|").split("|")]))
        hdr = "| " + " | ".join(f"列{i + 1}" for i in range(n_cols)) + " |"
        sep = "| " + " | ".join("---" for _ in range(n_cols)) + " |"
        draft = f"{hdr}\n{sep}\n{sent}"
    else:
        draft = sent
    if ref_lines:
        draft = f"{draft}\n\n## 引用\n\n" + "\n".join(ref_lines) + "\n"

    thesis_doc = {"evidence": list(evidence_by_id.values())}
    return draft, thesis_doc, model_cells, provenance_records


# =============================================================================
# Item 1: Markdown table row+col matching & cell-local cumulative note isolation
# =============================================================================


def test_r2_item1_table_row_col_segment_isolation():
    """#012 (中国即时零售 587.57 亿元 vs AI云 609.73 亿元) and #041 (摊销 16.21 亿元 vs Non-IFRS 营业利润 680.73 亿元)
    must NOT be flagged as source_conflict when the cited source contains a different segment/line item."""
    rec12 = _sample_record(12)
    sent12 = rec12["item"]["sentence"]
    draft12 = (
        "## 核心业务\n\n"
        "| 业务分部 | 3Q26 收入 | 同比增速 | 较预期 |\n"
        "|---|---|---|---|\n"
        f"{sent12}\n\n"
        "## 引用\n\n"
        "[引用1]: evidence:E-20261121-01\n"
        "[引用2]: evidence:E-20261121-02\n"
    )
    thesis12 = {
        "evidence": [
            {
                "id": "E-20261121-01",
                "fact": "3Q26 AI 云业务收入 609.73 亿元，同比增长 31.2%。",
                "figures": [
                    {"metric": "AI 云业务收入", "period": "3Q26", "value": 609.73, "unit": "CNY_100mn"},
                ],
            }
        ]
    }
    figs12 = extract_figures(draft12)
    outs12 = match_figures(figs12, thesis_doc=thesis12)
    o12 = _find_outcome_for_sample_raw(outs12, "587.57 亿元")
    assert o12 is not None
    assert "中国即时零售" in o12.figure.metric
    assert o12.figure.period == "3Q26"
    assert o12.reason != "source_conflict"

    # #041: amortization 16.21 亿元 vs Non-IFRS operating profit 680.73 亿元
    rec41 = _sample_record(41)
    sent41 = rec41["item"]["sentence"]
    draft41 = f"{sent41}\n\n## 引用\n[引用1]: evidence:E-20261118-01\n"
    thesis41 = {
        "evidence": [
            {
                "id": "E-20261118-01",
                "fact": "3Q26 Non-IFRS 营业利润 680.73 亿元。",
                "figures": [
                    {"metric": "Non-IFRS 营业利润", "period": "3Q26", "value": 680.73, "unit": "CNY_100mn"},
                ],
            }
        ]
    }
    outs41 = match_figures(extract_figures(draft41), thesis_doc=thesis41)
    o41 = _find_outcome_for_sample_raw(outs41, "16.21 亿元")
    assert o41 is not None
    assert o41.reason != "source_conflict"


def test_r2_item1_table_cell_cumulative_note_not_treated_as_quarter():
    """#017: '409.19 亿元' (3Q26 FCF) and cell-internal '前三季度累计约 791.28 亿元' (9M26 cumulative)
    must be separated by period & cumulative qualifier so 3Q26 never conflicts with 9M26."""
    rec17 = _sample_record(17)
    sent17 = rec17["item"]["sentence"]
    draft17 = (
        "## 现金流\n\n"
        "| 指标 | 1Q26 | 2Q26 | 3Q26 | 备注 |\n"
        "|---|---|---|---|---|\n"
        f"{sent17}\n\n"
        "## 引用\n"
        "[引用11]: evidence:E-20261121-08\n"
    )
    thesis17 = {
        "evidence": [
            {
                "id": "E-20261121-08",
                "fact": "2026年前三季度累计自由现金流 791.28 亿元。",
                "figures": [
                    {"metric": "自由现金流（累计）", "period": "9M26", "value": 791.28, "unit": "CNY_100mn"},
                ],
            }
        ]
    }
    figs17 = extract_figures(draft17)
    outs17 = match_figures(figs17, thesis_doc=thesis17)
    o_q = _find_outcome_for_sample_raw(outs17, "409.19 亿元")
    assert o_q is not None
    assert o_q.figure.period == "3Q26"
    assert o_q.reason != "source_conflict"

    o_cum = _find_outcome_for_sample_raw(outs17, "791.28 亿元")
    if o_cum is not None:
        # Cell-local cumulative note must NOT inherit single-quarter 3Q26
        assert o_cum.figure.period != "3Q26"


def test_r2_item1_party_and_stock_vs_flow_mismatch_no_conflict():
    """#044 (BofA 4.24 美元 vs median 4.39), #016 (Citi 78.5 百万美元 vs consensus 81.0),
    and #056 (净现金增加 116.8 亿元 vs 净现金余额 1,752.2 亿元) must NOT raise source_conflict."""
    # #044: BofA estimate vs median
    rec44 = _sample_record(44)
    draft44 = f"{rec44['item']['sentence']}\n\n## 引用\n[引用1]: evidence:E-20261106-04\n"
    thesis44 = {
        "evidence": [
            {
                "id": "E-20261106-04",
                "fact": "FY27 Non-GAAP EPS 中位数为 4.39 美元。",
                "figures": [
                    {"metric": "FY27 Non-GAAP EPS 中位数", "period": "FY2027", "value": 4.39, "unit": "per_share"},
                ],
            }
        ]
    }
    o44 = _find_outcome_for_sample_raw(match_figures(extract_figures(draft44), thesis_doc=thesis44), "4.24 美元")
    assert o44 is not None
    assert o44.reason != "source_conflict"

    # #016: Citi vs consensus
    rec16 = _sample_record(16)
    draft16 = f"{rec16['item']['sentence']}\n\n## 引用\n[引用4]: evidence:E-20261116-04\n"
    thesis16 = {
        "evidence": [
            {
                "id": "E-20261116-04",
                "fact": "3Q26 一致预期收入 81.0 百万美元。",
                "figures": [
                    {"metric": "一致预期收入", "period": "3Q26", "value": 81.0, "unit": "USD_mn"},
                ],
            }
        ]
    }
    o16 = _find_outcome_for_sample_raw(match_figures(extract_figures(draft16), thesis_doc=thesis16), "78.5 百万美元")
    assert o16 is not None
    assert o16.reason != "source_conflict"

    # #056: flow (净现金增加 116.8 亿元) vs stock (净现金余额 1,752.2 亿元)
    rec56 = _sample_record(56)
    draft56 = f"{rec56['item']['sentence']}\n\n## 引用\n[引用1]: evidence:E-20261124-01\n"
    thesis56 = {
        "evidence": [
            {
                "id": "E-20261124-01",
                "fact": "3Q26 净现金余额 1,752.2 亿元。",
                "figures": [
                    {"metric": "净现金", "period": "3Q26", "value": 1752.2, "unit": "CNY_100mn"},
                ],
            }
        ]
    }
    o56 = _find_outcome_for_sample_raw(match_figures(extract_figures(draft56), thesis_doc=thesis56), "116.8 亿元")
    assert o56 is not None
    assert o56.reason != "source_conflict"


# =============================================================================
# Item 2: Derived figures verified by formula
# =============================================================================


def test_r2_item2_derived_share_and_ratio_recomputed():
    """#001 (38.1% = 0.2096/0.5497) and #042 (55.09% = 80.68/146.44) must pass as derived ('已核实（推算）')."""
    # #001
    rec1 = _sample_record(1)
    draft1 = (
        "| 区间 | 总回报 | 对数总回报 | 盈利贡献 | 估值贡献 | 驱动因素 |\n"
        "|---|---|---|---|---|---|\n"
        f"{rec1['item']['sentence']}\n"
    )
    outs1 = apply_derived_figure_matching(match_figures(extract_figures(draft1)))
    o1 = _find_outcome_for_sample_raw(outs1, "38.1%")
    assert o1 is not None
    assert o1.matched is True
    assert o1.kind == "derived"
    assert "已核实（推算）" in o1.excerpt

    # #042 (with table header supplying 百万元 unit and total revenue 146.44 CNY_mn in evidence)
    rec42 = _sample_record(42)
    draft42 = (
        "| 维度 | 项目 | 2025 收入（百万元） | 收入占比 | 同比 | 毛利率 | 1H26 收入（百万元） | 占比 | 同比 | 毛利率 |\n"
        "|---|---|---|---|---|---|---|---|---|---|\n"
        f"{rec42['item']['sentence']}\n\n"
        "## 引用\n"
        "[引用3]: evidence:E-20261109-03\n"
        "[引用2]: evidence:E-20261109-02\n"
    )
    thesis42 = {
        "evidence": [
            {
                "id": "E-20261109-03",
                "fact": "2025年总收入 146.44 百万元，靶点及因子类蛋白收入 80.68 百万元。",
                "figures": [
                    {"metric": "总收入", "period": "FY2025", "value": 146.44, "unit": "CNY_mn"},
                    {"metric": "靶点及因子类蛋白收入", "period": "FY2025", "value": 80.68, "unit": "CNY_mn"},
                ],
            }
        ]
    }
    outs42 = apply_derived_figure_matching(match_figures(extract_figures(draft42), thesis_doc=thesis42))
    o42 = _find_outcome_for_sample_raw(outs42, "55.09%")
    assert o42 is not None
    assert o42.matched is True
    assert o42.kind == "derived"
    assert "已核实（推算）" in o42.excerpt


def test_r2_item2_derived_diff_and_multiple_recomputed():
    """#011 (5,157 万美元 = 5.966亿 - 5.45亿), #064 (-76.69 亿美元 = -55.96 - 20.73),
    #055 (9.4 倍 = 169.76 / 18.04), and #008 (-13.15 亿美元 = 6.15 - 19.30) must verify as derived."""
    # #011
    rec11 = _sample_record(11)
    draft11 = (
        f"{rec11['item']['sentence']}\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-20261108-01\n"
        "[引用2]: evidence:E-20261108-02\n"
        "[引用3]: evidence:E-20261108-03\n"
        "[引用5]: evidence:E-20261108-05\n"
        "[引用8]: evidence:E-20261108-08\n"
    )
    thesis11 = {
        "evidence": [
            {"id": "E-20261108-01", "fact": "3Q26 Strategic Portfolio 收入 596.6 百万美元。", "figures": [{"metric": "Strategic Portfolio 收入", "period": "3Q26", "value": 596.6, "unit": "USD_mn"}]},
            {"id": "E-20261108-02", "fact": "指引文件", "figures": []},
            {"id": "E-20261108-03", "fact": "3Q26 官方指引中点 545.0 百万美元。", "figures": [{"metric": "官方指引中点", "period": "3Q26", "value": 545.0, "unit": "USD_mn"}]},
            {"id": "E-20261108-05", "fact": "卖方共识", "figures": []},
            {"id": "E-20261108-08", "fact": "卖方共识", "figures": []},
        ]
    }
    outs11 = apply_derived_figure_matching(match_figures(extract_figures(draft11), thesis_doc=thesis11))
    o11 = _find_outcome_for_sample_raw(outs11, "5,157 万美元")
    assert o11 is not None
    assert o11.matched is True
    assert o11.kind == "derived"

    # #064: -76.69 = -55.96 - 20.73
    rec64 = _sample_record(64)
    draft64 = (
        f"{rec64['item']['sentence']}\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-UBER-1\n"
        "[引用4]: evidence:E-UBER-1\n"
        "[引用5]: evidence:E-UBER-5\n"
        "[引用11]: evidence:E-UBER-1\n"
        "[引用25]: evidence:E-UBER-1\n"
        "[引用27]: evidence:E-UBER-27\n"
        "[引用28]: evidence:E-UBER-28\n"
        "[引用29]: evidence:E-UBER-1\n"
        "[引用30]: evidence:E-UBER-1\n"
    )
    thesis64 = {
        "evidence": [
            {"id": "E-UBER-1", "fact": "3Q26 经营租赁负债 20.73 亿美元，基础净现金 -55.96 亿美元。", "figures": []},
            {"id": "E-UBER-5", "fact": "收盘价 68.78 美元。", "figures": []},
            {"id": "E-UBER-27", "fact": "稀释股数 20.503 亿股。", "figures": []},
            {"id": "E-UBER-28", "fact": "3Q26 严格口径企业价值参考。", "figures": []},
        ]
    }
    outs64 = apply_derived_figure_matching(match_figures(extract_figures(draft64), thesis_doc=thesis64))
    o64 = _find_outcome_for_sample_raw(outs64, "-76.69 亿美元")
    assert o64 is not None
    assert o64.matched is True
    assert o64.kind == "derived"

    # #055: 9.4 倍 = 169.76 / 18.04
    rec55 = _sample_record(55)
    draft55 = (
        f"{rec55['item']['sentence']}\n\n"
        "## 引用\n"
        "[引用3]: evidence:E-20261106-03\n"
        "[引用5]: evidence:E-20261106-05\n"
        "[引用6]: evidence:E-20261106-06\n"
        "[引用7]: evidence:E-20261106-12\n"
        "[引用12]: evidence:E-20261106-12\n"
        "[引用20]: evidence:E-20261106-12\n"
    )
    thesis55 = {
        "evidence": [
            {"id": "E-20261106-03", "fact": "10-Q 封面普通股 1.970 亿股。", "figures": []},
            {"id": "E-20261106-05", "fact": "FY27 EPS 9.42 美元。", "figures": []},
            {"id": "E-20261106-06", "fact": "2026-11-05 收盘价 169.76 美元。", "figures": [{"metric": "收盘价", "period": "", "value": 169.76, "unit": "USD"}]},
            {"id": "E-20261106-12", "fact": "Bernstein FY28 EPS 18.04 美元。", "figures": [{"metric": "Bernstein FY28 EPS", "period": "FY2028", "value": 18.04, "unit": "per_share"}]},
        ]
    }
    outs55 = apply_derived_figure_matching(match_figures(extract_figures(draft55), thesis_doc=thesis55))
    o55 = _find_outcome_for_sample_raw(outs55, "9.4 倍")
    assert o55 is not None
    assert o55.matched is True
    assert o55.kind == "derived"

    # #008: -13.15 亿美元 = 6.15 - 19.30
    rec8 = _sample_record(8)
    draft8 = (
        f"{rec8['item']['sentence']}\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-20261120-01\n"
        "[引用4]: evidence:E-20261120-04\n"
        "[引用8]: evidence:E-20261120-08\n"
        "[引用12]: evidence:E-20261120-12\n"
    )
    thesis8 = {
        "evidence": [
            {"id": "E-20261120-01", "fact": "2Q27 递延收入 19.30 亿美元。", "figures": [{"metric": "递延收入", "period": "2Q27", "value": 19.30, "unit": "USD_100mn"}]},
            {"id": "E-20261120-04", "fact": "2Q27 净现金 6.15 亿美元。", "figures": [{"metric": "净现金", "period": "2Q27", "value": 6.15, "unit": "USD_100mn"}]},
            {"id": "E-20261120-08", "fact": "股价 USD 106.73。", "figures": []},
            {"id": "E-20261120-12", "fact": "同业估值表。", "figures": []},
        ]
    }
    outs8 = apply_derived_figure_matching(match_figures(extract_figures(draft8), thesis_doc=thesis8))
    o8 = _find_outcome_for_sample_raw(outs8, "-13.15 亿美元")
    assert o8 is not None
    assert o8.matched is True
    assert o8.kind == "derived"


def test_r2_item2_derived_missing_components_unverified_not_conflict():
    """An explicitly derived figure whose components are absent must be '未核实（推算，缺组成项）', never conflict or true_missing."""
    draft = (
        "按本稿计算，3Q26 归母净现金流差额推算为 14.2 亿元 [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-1\n"
    )
    thesis = {
        "evidence": [
            {
                "id": "E-1",
                "fact": "3Q26 经营现金流 80.0 亿元。",
                "figures": [{"metric": "经营现金流", "period": "3Q26", "value": 80.0, "unit": "CNY_100mn"}],
            }
        ]
    }
    outs = apply_derived_figure_matching(match_figures(extract_figures(draft), thesis_doc=thesis))
    o = _find_outcome_for_sample_raw(outs, "14.2 亿元")
    assert o is not None
    assert o.matched is False
    assert o.reason == "unverified"
    assert "未核实（推算，缺组成项）" in o.hint
    assert is_derived_missing_item({"reason": o.reason, "hint": o.hint})
    assert not is_true_missing_item({"reason": o.reason, "hint": o.hint})


# =============================================================================
# Item 3: Parsing fixes & non-figure filtering
# =============================================================================


def test_r2_item3_negative_prefix_range_scale_and_comparison_period():
    """#035 ('净流出 344.72 亿元' = -344.72), #004 ('+21%–23%' vs midpoint 22.0),
    #028 ('-4.2%（较 2Q26 的 -3.0% 走阔）' not tagged 2Q26), and #146 ('9,545.50' CNY_mn vs 9,545,499,792.61)."""
    # #035: 净流出 344.72 亿元 matches -344.72 CNY_100mn
    rec35 = _sample_record(35)
    draft35 = f"{rec35['item']['sentence']}\n\n## 引用\n[引用1]: evidence:E-20261121-02\n[引用2]: evidence:E-20261121-02\n"
    thesis35 = {
        "evidence": [
            {
                "id": "E-20261121-02",
                "fact": "3Q26 自由现金流为 -344.72 亿元。",
                "figures": [
                    {"metric": "自由现金流", "period": "3Q26", "value": -344.72, "unit": "CNY_100mn"},
                ],
            }
        ]
    }
    outs35 = match_figures(extract_figures(draft35), thesis_doc=thesis35)
    o35 = _find_outcome_for_sample_raw(outs35, "344.72 亿元")
    assert o35 is not None
    assert o35.figure.value == pytest.approx(-344.72)
    assert o35.matched is True

    # #004: +21%–23% matches midpoint 22.0 pct
    rec4 = _sample_record(4)
    draft4 = (
        f"{rec4['item']['sentence']}\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-20261108-04\n"
        "[引用4]: evidence:E-20261108-04\n"
        "[引用5]: evidence:E-20261108-04\n"
        "[引用8]: evidence:E-20261108-04\n"
        "[引用11]: evidence:E-20261108-04\n"
    )
    thesis4 = {
        "evidence": [
            {
                "id": "E-20261108-04",
                "fact": "4Q26 Vector 环比指引中点 22.0%。",
                "figures": [
                    {"metric": "Vector 环比", "period": "4Q26", "value": 22.0, "unit": "pct"},
                ],
            }
        ]
    }
    outs4 = match_figures(extract_figures(draft4), thesis_doc=thesis4)
    o4 = _find_outcome_for_sample_raw(outs4, "+21%")
    assert o4 is not None
    assert o4.figure.location.get("range_low") == pytest.approx(21.0)
    assert o4.figure.location.get("range_high") == pytest.approx(23.0)
    assert o4.matched is True

    # #028: '-4.2%（较 2Q26 的 -3.0% 走阔）' must NOT take 2Q26 as period
    rec28 = _sample_record(28)
    figs28 = extract_figures(rec28["item"]["sentence"])
    f28 = next((f for f in figs28 if f.raw == "-4.2%"), None)
    assert f28 is not None
    assert f28.period != "2Q26"

    # #146: 9,545.50 CNY_mn matches unscaled raw financial statement value 9,545,499,792.61
    rec146 = _sample_record(146)
    assert "9,545.50" in rec146["item"]["sentence"]
    draft146 = (
        "### 货币资金明细（百万元）\n\n"
        "| 项目 | 2025 年末（百万元） |\n"
        "|---|---|\n"
        "| 现金等价物 | 9,545.50 [引用1] |\n\n"
        "## 引用\n"
        "[引用1]: prov:p146\n"
    )
    prov146 = {
        "p146": {
            "body": "2025 年末资产负债表附注：现金等价物余额 9,545,499,792.61（币种：人民币元）。"
        }
    }
    outs146 = match_figures(extract_figures(draft146), provenance_records=prov146)
    o146 = _find_outcome_for_sample_raw(outs146, "9,545.50")
    assert o146 is not None
    assert o146.matched is True


def test_r2_item3_nonfigures_skipped():
    """EX-99.1, 40–28/22nm (#032), 3Q (#111), 过去 12 个季度 (#010), 252 个交易日 (#097),
    Top 100 (#080), and ticker 5347.TWO (#045) must NOT be extracted as financial figures."""
    # #010: 过去 12 个季度
    figs10 = extract_figures(_sample_record(10)["item"]["sentence"])
    assert not any(f.raw == "12" for f in figs10)

    # #032: 40–28/22nm
    figs32 = extract_figures(_sample_record(32)["item"]["sentence"])
    assert not any(f.raw in ("40", "28", "22") for f in figs32)

    # #080: Top 100
    figs80 = extract_figures(_sample_record(80)["item"]["sentence"])
    assert not any(f.raw == "100" for f in figs80)

    # #097: 252 个交易日 & 52 周
    figs97 = extract_figures(_sample_record(97)["item"]["sentence"])
    assert not any(f.raw in ("252", "52") for f in figs97)

    # #111: 3Q 购建
    figs111 = extract_figures(_sample_record(111)["item"]["sentence"])
    assert not any(f.raw == "3" for f in figs111)

    # EX-99.1 and stock ticker 5347.TWO (#045)
    ex_figs = extract_figures("详见 8-K 附件 EX-99.1 与 Item 2.02，同业世界先进（VIS，5347.TWO）收盘 121.50 新台币。")
    assert not any(f.raw in ("99.1", "2.02", "5347") for f in ex_figs)
    assert any("121.50" in f.raw and f.currency == "TWD" for f in ex_figs)


def test_r2_item3_trailing_citation_and_broker_peer_model_rule():
    """#116 trailing sentence-end citation attaches; #066 (高盛目标价 116 港元) and #100 (同业华住收盘 50.65 美元)
    must NOT be rejected by the model-cell-only rule."""
    # #116: semicolon-joined sentence with trailing [引用25]
    rec116 = _sample_record(116)
    draft116 = f"{rec116['item']['sentence']}\n\n## 引用\n[引用25]: evidence:E-ACMR-25\n[引用24]: evidence:E-ACMR-24\n"
    figs116 = extract_figures(draft116)
    f116 = next((f for f in figs116 if f.raw == "19.07%"), None)
    assert f116 is not None
    assert "evidence:E-ACMR-25" in f116.footnote_targets

    # #066: broker target price (高盛 116 港元) matches evidence without model-cell-only rejection
    rec66 = _sample_record(66)
    draft66 = (
        "| 机构 | 日期 | 评级 | 目标价 | 变动 |\n"
        "|---|---|---|---|---|\n"
        f"{rec66['item']['sentence']}\n\n"
        "## 引用\n"
        "[引用8]: evidence:E-GS-08\n"
    )
    thesis66 = {
        "evidence": [
            {
                "id": "E-GS-08",
                "fact": "高盛（GS）将目标价由 123 港元下调至 116 港元。",
                "figures": [{"metric": "高盛目标价", "period": "", "value": 116.0, "unit": "HKD"}],
            }
        ]
    }
    o66 = _find_outcome_for_sample_raw(match_figures(extract_figures(draft66), thesis_doc=thesis66), "116 港元")
    assert o66 is not None
    assert o66.matched is True

    # #100: peer spot price (同业对比：华住 50.65 美元) matches evidence without model-cell-only rejection
    rec100 = _sample_record(100)
    sent100 = rec100["item"]["sentence"].replace("50.65 美元（", "50.65 美元 [引用9]（", 1)
    draft100 = (
        "| 同业 | 收盘价 | FY26E 增速 | FY27E 增速 | 业务倍数 | FY26E EPS | FY27E EPS | P/E | EV/EBITDA |\n"
        "|---|---|---|---|---|---|---|---|---|\n"
        f"{sent100}\n\n"
        "## 引用\n"
        "[引用9]: evidence:E-HTHT-09\n"
    )
    thesis100 = {
        "evidence": [
            {
                "id": "E-HTHT-09",
                "fact": "同业对比：华住（HTHT）11-10 收盘价 50.65 美元。",
                "figures": [{"metric": "同业对比：华住（HTHT） 收盘价", "period": "", "value": 50.65, "unit": "USD"}],
            }
        ]
    }
    o100 = _find_outcome_for_sample_raw(match_figures(extract_figures(draft100), thesis_doc=thesis100), "50.65 美元")
    assert o100 is not None
    assert o100.matched is True


# =============================================================================
# Item 4: Author judgement & model outputs
# =============================================================================


def test_r2_item4_annotated_judgement_and_model_cell_exempt():
    """Valuation assumptions / judgements / model outputs with explicit annotations
    ([assumption], [judgement], [model-derived], [假设], or inline model cell) become exempt ('不需核实')."""
    draft = (
        "- 折现模型采用资本成本 WACC 8.1% 与永续增长 2.0% [assumption]。\n"
        "- 本方给予 2028E 基准情景目标倍数 27x P/E [judgement]。\n"
        "- 模型输出 FY2027E 归母净利润 6.17 亿元 [model-derived]（见 `model/VAL.xlsx#Scenarios!E41`）。\n"
        "- 若毛利率回落至 40% 以下则触发改判 [假设]。\n"
    )
    outs = apply_author_judgement_classification(match_figures(extract_figures(draft)))
    for raw in ("8.1%", "27x", "6.17 亿元", "40%"):
        o = _find_outcome_for_sample_raw(outs, raw)
        assert o is not None, f"missing {raw}"
        assert o.matched is True
        assert o.kind == "exempt"
        assert o.figure.exempt is True


def test_r2_item4_unannotated_judgement_missing_annotation_not_missing_source():
    """Unannotated production judgement/model items (#149 WACC 8.1%, #157 27x Base P/E,
    #162 40% 改判阈值, #159 3.19 本方 EPS, #118 p=0.00002, #170 Bull 情景 +51.9% 至 +66.4%)
    must be flagged as 'missing_annotation' ('缺标注'), NOT '无脚注' (true_missing) or 'source_conflict'."""
    cases = [
        (149, "8.1%"),
        (157, "27x"),
        (162, "40%"),
        (159, "3.19"),
        (118, "0.00002"),
        (170, "+51.9%"),
    ]
    for idx1, raw in cases:
        sent = _sample_record(idx1)["item"]["sentence"]
        if sent.lstrip().startswith("|"):
            draft = f"| 项目 | 估值假设 | 目标价 | 上行空间 |\n|---|---|---|---|\n{sent}\n"
        else:
            draft = sent
        outs = apply_author_judgement_classification(
            apply_derived_figure_matching(match_figures(extract_figures(draft)))
        )
        o = _find_outcome_for_sample_raw(outs, raw)
        assert o is not None, f"#{idx1} raw={raw} not extracted"
        assert o.reason == "missing_annotation", f"#{idx1} expected missing_annotation, got {o.reason} ({o.hint})"
        assert is_missing_annotation_item({"reason": o.reason, "hint": o.hint})
        assert not is_true_missing_item({"reason": o.reason, "hint": o.hint})


# =============================================================================
# Item 5: Evidence key parsing & single merged broken-ref line
# =============================================================================


def test_r2_item5_non_evidence_keys_not_parsed_as_evidence_ids():
    """#078 (Yahoo), #099 (ACMR), and #121/#134 (SEC accession IDs) must NOT be looked up
    as thesis.json Evidence IDs or emit 'Evidence <X> not found in thesis.json'."""
    assert is_non_evidence_key("Yahoo") == "label"
    assert is_non_evidence_key("ACMR") == "label"
    assert is_non_evidence_key("sec:MELI:0001099590-26-000029") == "prov"
    assert is_non_evidence_key("sec:CPNG:0001834584-26-000012") == "prov"
    assert is_non_evidence_key("E-20261121-01") == ""

    # #078: [引用1] points to prose vendor label 'Yahoo Finance' -> NOT parsed as evidence:Yahoo
    rec78 = _sample_record(78)
    draft78 = (
        f"{rec78['item']['sentence']} [引用1]\n\n"
        "## 引用\n\n"
        "[引用1]: Yahoo Finance 共识数据\n"
    )
    figs78 = extract_figures(draft78)
    assert not any("evidence:Yahoo" in t for f in figs78 for t in f.footnote_targets)
    outs78 = match_figures(figs78, thesis_doc={"evidence": []})
    assert not any("Evidence Yahoo not found" in (o.hint or "") for o in outs78)

    # #099: bare ticker ACMR
    draft99 = (
        f"{_sample_record(99)['item']['sentence']} [引用2]\n\n"
        "## 引用\n\n"
        "[引用2]: ACMR 公告\n"
    )
    figs99 = extract_figures(draft99)
    assert not any("evidence:ACMR" in t for f in figs99 for t in f.footnote_targets)

    # #121: SEC accession number resolves via provenance_records instead of failing as 'Evidence sec:... not found'
    rec121 = _sample_record(121)
    draft121 = (
        f"{rec121['item']['sentence']}\n\n"
        "## 引用\n\n"
        "[引用2]: evidence:sec:MELI:0001099590-26-000029\n"
        "[引用3]: evidence:sec:MELI:0001099590-26-000029\n"
    )
    prov121 = {
        "sec:MELI:0001099590-26-000029": {
            "body": "3Q26 1P 自营产品收入为 15.45 亿美元 ($1.545 billion)."
        }
    }
    outs121 = match_figures(extract_figures(draft121), thesis_doc={"evidence": []}, provenance_records=prov121)
    assert not any("Evidence sec:MELI" in (o.hint or "") for o in outs121)
    o121 = _find_outcome_for_sample_raw(outs121, "15.45 亿美元")
    assert o121 is not None
    assert o121.matched is True


def test_r2_item5_broken_ref_keys_merged_into_single_report_line():
    """Multiple figures citing missing reference keys must collapse into ONE merged '引用失效' line
    in render_audit_md rather than repeating per figure or polluting the top high-confidence table."""
    draft = (
        "## 摘要\n\n"
        "3Q26 收入 100.0 亿元 [引用1]，营业利润 20.0 亿元 [引用1]，"
        "净利润 15.0 亿元 [引用2]，自由现金流 12.0 亿元 [引用2]。\n\n"
        "## 引用\n\n"
        "[引用1]: evidence:E-MISSING-AAA\n"
        "[引用2]: prov:prov-missing-bbb\n"
    )
    figs = extract_figures(draft)
    outs = match_figures(figs, thesis_doc={"evidence": []}, provenance_records={})
    res = audit_mod._build_audit_result("test", figs, outs)
    assert len(res.broken_ref_items) == 4
    assert res.broken_ref_keys == ["evidence:E-MISSING-AAA", "prov:prov-missing-bbb"]
    assert res.high_confidence_issues() == []

    md = render_audit_md(res)
    # Collapsed into a single merged line listing both broken keys
    broken_lines = [ln for ln in md.splitlines() if ln.startswith("- **引用失效")]
    assert len(broken_lines) == 1
    assert "evidence:E-MISSING-AAA" in broken_lines[0]
    assert "prov:prov-missing-bbb" in broken_lines[0]
    # Top issue table must NOT repeat the 4 figures row-by-row
    assert "100.0 亿元" not in md
    assert "20.0 亿元" not in md


# =============================================================================
# Item 6: Timeout prioritization & '本轮未核' summary
# =============================================================================


@pytest.mark.asyncio
async def test_r2_item6_deadline_prioritizes_conflicts_and_lead_section_and_collapses_unjudged(
    monkeypatch: pytest.MonkeyPatch,
):
    """Under a tight deadline, conflict candidates and summary/lead section figures are sent to Step D
    before later body sections, and remaining unjudged figures appear only as a '本轮未核' count at top."""
    draft = (
        "# 深度报告\n\n"
        "## 核心摘要\n\n"
        "3Q26 摘要指标营收 123.4 亿元，毛利率 45.6%。\n\n"
        "## 附录与补充\n\n"
        "3Q26 附录数据 A 为 11.1 亿元，B 为 22.2 亿元，C 为 33.3 亿元，D 为 44.4 亿元，E 为 55.5 亿元。\n"
        "3Q26 营业收入 999.0 亿元 [引用1]。\n\n"
        "## 引用\n\n"
        "[引用1]: evidence:E-CONFLICT\n"
    )
    thesis_doc = {
        "evidence": [
            {
                "id": "E-CONFLICT",
                "fact": "3Q26 营业收入 500.0 亿元。",
                "figures": [{"metric": "营业收入", "period": "3Q26", "value": 500.0, "unit": "CNY_100mn"}],
            }
        ]
    }

    seen_batches: list[list[str]] = []
    stub = create_autospec(assist_json, spec_set=True)
    judge_calls = {"n": 0}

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
                            "period": f.get("period") or "3Q26",
                            "unit": f.get("unit") or "CNY_100mn",
                            "kind": "reported",
                        }
                        for f in payload.get("extracted_figures") or []
                    ],
                    "extra_figures": [],
                },
                model="test-stub",
            )
        if task == "audit.judge":
            figs = payload.get("figures") or []
            seen_batches.append([str(f.get("raw") or "") for f in figs])
            judge_calls["n"] += 1
            if judge_calls["n"] == 1:
                return AssistResult(
                    ok=True,
                    data={
                        "items": [
                            {
                                "id": f["id"],
                                "verdict": "uncertain",
                                "matched_source_id": "",
                                "quote": "",
                                "quote_number_raw": "",
                                "quote_metric_raw": "",
                                "explanation": "无法判断",
                            }
                            for f in figs
                        ]
                    },
                    model="test-stub",
                )
            return AssistResult(ok=False, error="timed out")
        return AssistResult(ok=False, error="unexpected task")

    stub.side_effect = _fake_assist
    monkeypatch.setattr(numbers_mod, "assist_json", stub)
    monkeypatch.setattr(audit_mod, "assist_json", stub)
    # Override config batch size & concurrency so batch priority order is deterministic
    cfg = audit_mod.get_dalton_config()
    monkeypatch.setattr(cfg.publish, "audit_judge_batch_size", 2)
    monkeypatch.setattr(cfg.publish, "audit_concurrency", 1)

    res = await aaudit_draft(
        draft,
        thesis_doc=thesis_doc,
        use_llm_judge=True,
        user_id="local-dev-user",
    )
    # First Step D batch MUST prioritize the conflict candidate (999.0 亿元) and/or lead summary section,
    # NOT start with appendix figures.
    assert seen_batches, "expected Step D to be invoked"
    assert any(r in seen_batches[0] for r in ("999.0 亿元", "123.4 亿元", "45.6%"))
    assert res.figures > 0

    # Render with deadline-timed-out figures -> collapsed into '本轮未核' count, not listed row-by-row
    timed_out_res = AuditResult(
        draft_sha256="deadbeef",
        figures=4,
        matched=1,
        exempt=0,
        matches=[{"id": "fig-1", "raw": "100 亿元", "kind": "evidence", "section": "核心摘要"}],
        uncertain=[
            {"id": "fig-2", "raw": "22.2 亿元", "reason": "uncertain", "hint": "核验未完成（截止时间已到）— 交由 PM 决定", "section": "附录"},
            {"id": "fig-3", "raw": "33.3 亿元", "reason": "uncertain", "hint": "核验未完成（截止时间已到）— 交由 PM 决定", "section": "附录"},
            {"id": "fig-4", "raw": "44.4 亿元", "reason": "uncertain", "hint": "核验未完成（截止时间已到）— 交由 PM 决定", "section": "附录"},
        ],
    )
    md = render_audit_md(timed_out_res)
    assert "本轮未核" in md
    assert "3 个" in md
    assert "22.2 亿元" not in md
    assert "33.3 亿元" not in md
    assert "44.4 亿元" not in md


# =============================================================================
# Item 7: High-confidence report capped at 20, sorted by impact, summary_line preserved
# =============================================================================


def test_r2_item7_report_caps_high_confidence_at_20_sorts_by_impact_and_preserves_summary_line():
    """Top report table lists ONLY contradicted + true_missing, sorted by impact (summary & valuation first),
    capped at 20 rows, with category counts and preserved one-line summary_line."""
    contradicted_items: list[dict[str, Any]] = []
    unverified_items: list[dict[str, Any]] = []

    # 15 appendix true_missing items
    for i in range(15):
        unverified_items.append(
            {
                "id": f"fig-app-{i}",
                "raw": f"{100 + i} 亿元",
                "metric": f"附录指标{i}",
                "period": "3Q26",
                "line": 200 + i,
                "section": "附录说明",
                "reason": "unverified",
                "hint": "无引用，未在来源中找到",
                "candidates": [],
            }
        )
    # 8 valuation true_missing items
    for i in range(8):
        unverified_items.append(
            {
                "id": f"fig-val-{i}",
                "raw": f"{20 + i} 美元",
                "metric": f"估值指标{i}",
                "period": "FY2027",
                "line": 80 + i,
                "section": "估值与目标价",
                "reason": "unverified",
                "hint": "无引用，未在来源中找到",
                "candidates": [],
            }
        )
    # 3 summary contradicted items (highest impact)
    for i in range(3):
        contradicted_items.append(
            {
                "id": f"fig-sum-{i}",
                "raw": f"{50 + i} 亿元",
                "metric": f"核心营收{i}",
                "period": "3Q26",
                "line": 10 + i,
                "section": "核心摘要",
                "reason": "source_conflict",
                "hint": f"数值与来源 E-{i} 冲突",
                "candidates": [],
            }
        )
    # Plus non-high-confidence items (missing_annotation, broken_ref) that must NOT enter top table
    unverified_items.append(
        {
            "id": "fig-ann-1",
            "raw": "8.1%",
            "metric": "WACC",
            "period": "",
            "line": 50,
            "section": "估值",
            "reason": "missing_annotation",
            "hint": "缺标注：作者判断或模型输出",
            "candidates": [],
        }
    )
    unverified_items.append(
        {
            "id": "fig-brk-1",
            "raw": "77.7 亿元",
            "metric": "收入",
            "period": "3Q26",
            "line": 60,
            "section": "核心摘要",
            "reason": "unverified",
            "hint": "Evidence E-GONE not found in thesis.json",
            "candidates": [],
        }
    )

    all_unmatched = contradicted_items + unverified_items
    res = AuditResult(
        draft_sha256="cafebabe",
        figures=len(all_unmatched),
        matched=0,
        exempt=0,
        unmatched=all_unmatched,
        contradicted=contradicted_items,
        unverified=unverified_items,
    )
    top = res.high_confidence_issues(limit=20)
    assert len(top) == 20
    # First 3 must be summary conflicts; next 8 must be valuation true_missing; remaining 9 from appendix
    assert [it["id"] for it in top[:3]] == ["fig-sum-0", "fig-sum-1", "fig-sum-2"]
    assert all(it["id"].startswith("fig-val-") for it in top[3:11])
    assert all(it["id"].startswith("fig-app-") for it in top[11:])
    assert not any(it["id"] in ("fig-ann-1", "fig-brk-1") for it in top)

    md = render_audit_md(res)
    assert "高置信问题" in md
    assert "仅展示前 20 条" in md
    assert "77.7 亿元" not in md
    assert "E-GONE" in md  # merged broken-ref line
    # Preserved one-line summary_line contract
    sline = res.summary_line("drafts/cap-test.audit.md")
    assert "\n" not in sline
    assert "drafts/cap-test.audit.md" in sline
    assert "已核实" in sline


# =============================================================================
# All 6 TRUE-missing items still reported
# =============================================================================


def test_r2_all_six_true_missing_items_still_reported():
    """All 6 confirmed TRUE-missing items (#70, #96, #103, #105, #115, #155) in flag_sample.json
    must still be reported as true_missing (unverified, 无脚注)."""
    for idx1 in TRUE_MISSING_INDICES_1BASED:
        rec = _sample_record(idx1)
        sent = rec["item"]["sentence"]
        raw = rec["item"]["raw"]
        draft = f"| 领域 | 规模 | 说明 |\n|---|---|---|\n{sent}\n" if sent.lstrip().startswith("|") else sent
        figs = extract_figures(draft)
        outs = match_figures(figs, thesis_doc={"evidence": []})
        outs = apply_derived_figure_matching(outs)
        outs = apply_author_judgement_classification(outs)
        o = _find_outcome_for_sample_raw(outs, raw)
        assert o is not None, f"TRUE-missing #{idx1} ({raw}) was unexpectedly dropped by extract_figures"
        assert o.matched is False, f"TRUE-missing #{idx1} ({raw}) was falsely matched ({o.kind}: {o.excerpt})"
        item_dict = {
            "status": "unverified" if o.reason != "source_conflict" else "contradicted",
            "reason": o.reason,
            "hint": o.hint,
        }
        assert is_true_missing_item(item_dict), (
            f"TRUE-missing #{idx1} ({raw}) no longer reported as true_missing: reason={o.reason!r} hint={o.hint!r}"
        )


# =============================================================================
# Full 180-item flag_sample.json statistics comparison test
# =============================================================================


async def evaluate_flag_sample_new_logic(
    sample: list[dict[str, Any]],
) -> tuple[Counter[str], Counter[str], list[int], int]:
    """Run all 180 records of flag_sample.json through the new deterministic pipeline + create_autospec LLM stub.

    Returns ``(old_counts, new_counts, caught_true_missing_indices, llm_stub_calls)``.
    """
    assist_stub = _make_uncertain_assist_stub()
    old_counts: Counter[str] = Counter()
    new_counts: Counter[str] = Counter()
    caught_true_missing: list[int] = []

    for idx1, rec in enumerate(sample, start=1):
        old_counts[rec["kind"]] += 1
        item = rec["item"]
        raw = str(item.get("raw") or "")
        draft, thesis_doc, model_cells, prov_records = _build_sources_from_sample_record(rec)

        figs = extract_figures(draft)
        outs = match_figures(
            figs,
            thesis_doc=thesis_doc,
            model_cells=model_cells,
            provenance_records=prov_records,
        )
        outs = apply_derived_figure_matching(outs)
        outs = apply_author_judgement_classification(outs)

        o = _find_outcome_for_sample_raw(outs, raw)
        if o is None:
            new_counts["skipped_nonfigure"] += 1
            continue

        if o.matched:
            if o.kind == "exempt":
                new_counts["exempt"] += 1
            elif o.kind == "derived":
                new_counts["verified_derived"] += 1
            else:
                new_counts["verified_source"] += 1
            continue

        # For items eligible for Step D LLM judging, invoke create_autospec(assist_json) returning '无法判断'
        if not o.lock_unverified and o.reason in ("unverified", "source_conflict") and o.candidates:
            llm_res = await assist_stub(
                "audit.judge",
                "judge figure against candidates",
                {"figures": [{"id": o.figure.id, "raw": o.figure.raw}]},
                {},
                user_id="local-dev-user",
            )
            assert llm_res.ok and llm_res.data["items"][0]["verdict"] == "uncertain"

        entry = {
            "status": "contradicted" if o.reason == "source_conflict" else "unverified",
            "reason": o.reason,
            "hint": o.hint,
        }
        if o.reason == "source_conflict":
            new_counts["contradicted"] += 1
        elif is_missing_annotation_item(entry):
            new_counts["missing_annotation"] += 1
        elif is_broken_ref_item(entry):
            new_counts["broken_ref"] += 1
        elif is_derived_missing_item(entry):
            new_counts["derived_missing"] += 1
        elif is_true_missing_item(entry):
            new_counts["true_missing"] += 1
            if idx1 in TRUE_MISSING_INDICES_1BASED:
                caught_true_missing.append(idx1)
        else:
            new_counts["unverified_not_in_source"] += 1

    return old_counts, new_counts, caught_true_missing, assist_stub.call_count


@pytest.mark.asyncio
async def test_r2_full_180_flag_sample_statistics_comparison(
    monkeypatch: pytest.MonkeyPatch,
):
    """Run the entire 180-item flag_sample.json fixture through the new logic (with create_autospec LLM stub
    returning '无法判断') and verify massive false-alarm reduction while preserving all 6 TRUE-missing items."""
    sample = _load_flag_sample()
    assert len(sample) == 180

    # Also verify aaudit_draft itself executes end-to-end with create_autospec(assist_json) returning '无法判断'
    stub = _make_uncertain_assist_stub()
    monkeypatch.setattr(numbers_mod, "assist_json", stub)
    monkeypatch.setattr(audit_mod, "assist_json", stub)
    smoke_res = await aaudit_draft(
        "## 摘要\n\n3Q26 收入 100 亿元，AI Mode 月活超过 10 亿。\n",
        thesis_doc={"evidence": []},
        use_llm_judge=True,
        user_id="local-dev-user",
    )
    assert stub.called
    assert len(smoke_res.contradicted) == 0

    old_counts, new_counts, caught_true_missing, llm_calls = await evaluate_flag_sample_new_logic(sample)
    assert llm_calls > 0

    # Old baseline counts in flag_sample.json
    assert old_counts == {"contradicted": 60, "unverified": 80, "uncertain": 40}

    # New logic: zero false conflicts on the 60 old contradicted items
    assert new_counts["contradicted"] == 0

    # All 6 confirmed TRUE-missing items MUST still be caught
    assert sorted(caught_true_missing) == list(TRUE_MISSING_INDICES_1BASED)

    # High-confidence issues (contradicted + true_missing) drop dramatically from 180 flagged items
    high_conf_total = new_counts["contradicted"] + new_counts["true_missing"]
    assert high_conf_total <= 50, f"expected high-confidence flags <= 50, got {high_conf_total}: {dict(new_counts)}"

    # Every new bucket is active on the 180-item production sample
    assert new_counts["verified_derived"] >= 5
    assert new_counts["skipped_nonfigure"] >= 5
    assert new_counts["missing_annotation"] >= 6
    assert new_counts["derived_missing"] >= 5
    assert new_counts["broken_ref"] >= 40
