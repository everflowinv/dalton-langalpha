"""Tests for check_draft model-first batching (30–50/batch, token-bounded, concurrency 8,
split-half timeout retry), incremental paragraph cache, non-verifiable skip rules,
report categorization, and tool signature stability.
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
from src.dalton.publish import service as publish_svc
from src.dalton.publish.audit import (
    aaudit_draft,
    judge_figures_batch_with_llm,
    render_audit_md,
)
from src.dalton.publish.numbers import extract_figures, normalize_period
from src.dalton.settings import get_dalton_config
from src.dalton.tools.publish_tools import check_draft


# ---------------------------------------------------------------------------
# 1. Batch judging: 50 figures in 1 call, concurrency 8, single-batch timeout
#    splits in half and retries once (all doubles via create_autospec)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_batch_judge_50_figures_single_call(monkeypatch: pytest.MonkeyPatch) -> None:
    """50 figures in one section are judged in a single audit.judge LLM call
    with deduplicated candidate_sources_pool."""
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
    pool_sizes: list[int] = []

    async def _fake_assist(
        task: str,
        instructions: str,
        payload: dict[str, Any],
        schema: dict[str, Any],
        **kwargs: Any,
    ) -> AssistResult:
        assert task == "audit.judge"
        figs = payload.get("figures") or []
        judge_batch_sizes.append(len(figs))
        pool_sizes.append(len(payload.get("candidate_sources_pool") or []))
        items = []
        for f in figs:
            raw_val = f["raw"]
            sent = f.get("sentence") or ""
            tag = sent.split("业务分项")[1].split(" ")[0]
            quote = f"3Q26 业务分项{tag} 收入为 {raw_val}"
            items.append(
                {
                    "id": f["id"],
                    "verdict": "supported",
                    "matched_source_id": "E-BATCH-50",
                    "quote": quote,
                    "quote_number_raw": raw_val,
                    "explanation": "exact match",
                }
            )
        return AssistResult(ok=True, data={"items": items}, model="test-model")

    stub = create_autospec(assist_json, side_effect=_fake_assist)
    monkeypatch.setattr(audit_mod, "assist_json", stub)

    res = await aaudit_draft(
        draft,
        thesis_doc=thesis_doc,
        use_llm_judge=True,
        user_id="local-dev-user",
    )
    assert judge_batch_sizes == [50], f"Expected 1 judge call of 50 figures, got {judge_batch_sizes}"
    assert pool_sizes == [1], f"Shared source should be sent once in pool, got {pool_sizes}"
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
        assert task == "audit.judge"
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
        items = [
            {"id": f["id"], "verdict": "unverified", "explanation": "stub"}
            for f in payload.get("figures") or []
        ]
        return AssistResult(ok=True, data={"items": items}, model="test-model")

    stub = create_autospec(assist_json, side_effect=_fake_assist)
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
                        "quote": (f.get("sentence") or "").rstrip("。"),
                        "quote_number_raw": f["raw"],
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
# 2. Incremental paragraph cache: editing 1 paragraph only re-audits that paragraph
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_incremental_paragraph_cache_only_reaudits_modified_paragraph(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After editing 1 paragraph out of 3, run_check_draft reuses the 2 unchanged paragraphs
    and sends ONLY the edited paragraph's figures to audit.judge."""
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
        assert task == "audit.judge"
        figs = payload.get("figures") or []
        calls_log.append((task, [f["raw"] for f in figs]))
        quote_map = {
            "650.0 亿元": "3Q26 核心商业收入 650.0 亿元",
            "91.5 亿元": "3Q26 经营利润 91.5 亿元",
            "42.0 亿元": "3Q26 自由现金流 42.0 亿元",
        }
        items = []
        for f in figs:
            raw_v = f["raw"]
            if raw_v in quote_map:
                items.append(
                    {
                        "id": f["id"],
                        "verdict": "supported",
                        "matched_source_id": "E-INC-01",
                        "quote": quote_map[raw_v],
                        "quote_number_raw": raw_v,
                        "explanation": "matched",
                    }
                )
            else:
                items.append({"id": f["id"], "verdict": "unverified", "explanation": "not found"})
        return AssistResult(ok=True, data={"items": items}, model="test-model")

    stub = create_autospec(assist_json, side_effect=_fake_assist)
    monkeypatch.setattr(audit_mod, "assist_json", stub)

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

    judge_raws = [r for t, raws in calls_log if t == "audit.judge" for r in raws]
    assert judge_raws == ["91.5 亿元"], f"Only edited paragraph should be judged, got {judge_raws}"


# ---------------------------------------------------------------------------
# 3. Skip rules: dates, years, quarter tags, citations, section numbers,
#    tickers, exhibit codes, and call times never enter the LLM
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_skip_rules_exclude_non_verifiable_numbers_from_extraction_and_llm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit non-data tokens are skipped and never sent to LLM;
    the actual financial figure 8.45 亿元 enters audit.judge once and verifies cleanly."""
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
        assert task == "audit.judge"
        items = []
        for f in payload.get("figures") or []:
            sent_raws.append(str(f.get("raw") or ""))
            items.append(
                {
                    "id": f["id"],
                    "verdict": "supported",
                    "matched_source_id": "E-SKIP-01",
                    "quote": "3Q26 GAAP 营业利润为 845.0 CNY_mn。",
                    "quote_number_raw": "845.0 CNY_mn",
                    "explanation": "8.45 亿元 == 845.0 CNY_mn",
                }
            )
        return AssistResult(ok=True, data={"items": items}, model="m")

    stub = create_autospec(assist_json, side_effect=_capture_assist)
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
    assert sent_raws == ["8.45 亿元"], f"Only 8.45 亿元 should enter audit.judge, got {sent_raws}"


# ---------------------------------------------------------------------------
# 4. Report readability (unverified reason breakdown) & check_draft signature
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


# ---------------------------------------------------------------------------
# 5. Offline batch scheduling, variable latency, single-batch timeout isolation,
#    and bounded recall under noisy provenance (lane 145 round 9)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_batch_scheduling_variable_latency_and_single_batch_timeout_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Offline reproducible test using create_autospec(assist_json):
    1) Latency scales with batch size; with 300 irrelevant noise provenance records,
       batching stays compact (never collapses to 1-figure slices) and completes all
       120 figures well inside the total deadline while strictly obeying audit_concurrency.
    2) One batch timing out splits once into two halves and recovers without delaying
       or breaking other concurrent batches.
    3) Even when one batch permanently times out after split retry, all other batches
       still complete and verify cleanly.
    4) Once the total deadline expires, unstarted queued batches stop immediately
       without issuing extra assist_json calls.
    """
    import json
    import time

    from src.dalton.publish.audit import (
        _JUDGE_BATCH_TOKEN_BUDGET,
        _build_judge_batch_payload,
        _estimate_json_tokens,
        _split_judge_batches_by_budget,
    )
    from src.dalton.publish.match import retrieve_candidate_sources

    # Build 6 sections x 20 figures (90 cited + 30 uncited) + 300 noisy provenance records
    sec_letters = "ABCDEFGH"
    item_letters = "ABCDEFGHIJKLMNOPQRST"
    draft_lines: list[str] = ["# 综合研究报告"]
    ev_list: list[dict[str, Any]] = []
    ref_lines: list[str] = ["## 引用"]
    ref_num = 1
    for sec_i in range(1, 7):
        sec_code = sec_letters[sec_i - 1]
        draft_lines.append(f"\n## 分部{sec_code}业务分析")
        draft_lines.append("本节财务数据均按人民币口径列示，历史财务数据均经审计复核。" * 4)
        ev_id = f"E-SEC-{sec_code}"
        fact_parts: list[str] = []
        for item_j in range(20):
            val = sec_i * 100 + item_j + 0.5
            tag = f"{sec_code}{item_letters[item_j]}"
            fact_parts.append(f"FY2025 分项{tag}收入 为 {val:.1f} 亿元")
            if item_j < 15:
                draft_lines.append(f"FY2025 分项{tag}收入 达到 {val:.1f} 亿元 [引用{ref_num}]。")
                ref_lines.append(f"[引用{ref_num}]: evidence:{ev_id}")
                ref_num += 1
            else:
                draft_lines.append(f"FY2025 分项{tag}收入 达到 {val:.1f} 亿元。")
        ev_list.append({"id": ev_id, "period": "FY2025", "fact": "；".join(fact_parts), "figures": []})

    draft_text = "\n".join(draft_lines) + "\n\n" + "\n".join(ref_lines) + "\n"
    thesis_doc = {"evidence": ev_list}
    noise_body = "宏观行业背景与监管政策常规综述文字，不含具体公司分项业绩。" * 25
    prov_noise = {f"P-NOISE-{i:03d}": {"body": f"背景资料{i:03d}：{noise_body}"} for i in range(300)}

    # --- Scenario A: Variable latency by batch size + 1 transient timeout splits & recovers ---
    in_flight = 0
    max_in_flight = 0
    seen_calls: list[tuple[str, int, int]] = []
    sec2_failed_once = False

    async def _variable_latency_assist(
        task: str,
        instructions: str,
        payload: dict[str, Any],
        schema: dict[str, Any],
        **kwargs: Any,
    ) -> AssistResult:
        nonlocal in_flight, max_in_flight, sec2_failed_once
        assert task == "audit.judge"
        flist = payload.get("figures") or []
        sec_title = str(payload.get("section_title") or "")
        tok_est = _estimate_json_tokens(json.dumps(payload, ensure_ascii=False))
        assert tok_est <= _JUDGE_BATCH_TOKEN_BUDGET
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        seen_calls.append((sec_title, len(flist), tok_est))
        try:
            # Latency grows with batch size (smaller split batches return faster)
            await asyncio.sleep(0.003 * len(flist) + 0.000001 * tok_est)
        finally:
            in_flight -= 1

        if sec_title == "分部B业务分析" and len(flist) > 1 and not sec2_failed_once:
            sec2_failed_once = True
            return AssistResult(ok=False, error="TimeoutError: batch timed out", error_kind="timeout", model="m")

        pool_by_id = {str(p["source_id"]): str(p["text"]) for p in (payload.get("candidate_sources_pool") or [])}
        items = []
        for f in flist:
            sent = str(f.get("sentence") or "")
            tag = sent.split("分项")[1].split("收入")[0]
            sid = f"E-SEC-{tag[0]}"
            assert sid in pool_by_id
            items.append(
                {
                    "id": f["id"],
                    "verdict": "supported",
                    "matched_source_id": sid,
                    "quote": f"FY2025 分项{tag}收入 为 {f['raw']}",
                    "quote_number_raw": f["raw"],
                    "explanation": "ok",
                }
            )
        return AssistResult(ok=True, data={"items": items}, model="m")

    monkeypatch.setattr(audit_mod, "assist_json", create_autospec(assist_json, side_effect=_variable_latency_assist))
    t0 = time.monotonic()
    res_ok = await aaudit_draft(
        draft_text,
        thesis_doc=thesis_doc,
        provenance_records=prov_noise,
        use_llm_judge=True,
        user_id="local-dev-user",
        deadline=t0 + 15.0,
    )
    elapsed_ok = time.monotonic() - t0
    assert elapsed_ok < 10.0
    assert sec2_failed_once is True
    assert max_in_flight <= get_dalton_config().publish.audit_concurrency
    assert len(seen_calls) <= 25, f"Batching must stay compact despite 300 noise provs, got {len(seen_calls)} calls"
    assert res_ok.matched == 120
    assert res_ok.timed_out_count == 0
    assert len(res_ok.uncertain) == 0

    # --- Scenario B: One section permanently times out; other 5 sections still complete cleanly ---
    sec3_calls: list[int] = []

    async def _one_section_permanent_timeout(
        task: str,
        instructions: str,
        payload: dict[str, Any],
        schema: dict[str, Any],
        **kwargs: Any,
    ) -> AssistResult:
        flist = payload.get("figures") or []
        sec_title = str(payload.get("section_title") or "")
        await asyncio.sleep(0.002 * len(flist))
        if sec_title == "分部C业务分析":
            sec3_calls.append(len(flist))
            return AssistResult(ok=False, error="TimeoutError: persistent", error_kind="timeout", model="m")
        items = []
        for f in flist:
            sent = str(f.get("sentence") or "")
            tag = sent.split("分项")[1].split("收入")[0]
            sid = f"E-SEC-{tag[0]}"
            items.append(
                {
                    "id": f["id"],
                    "verdict": "supported",
                    "matched_source_id": sid,
                    "quote": f"FY2025 分项{tag}收入 为 {f['raw']}",
                    "quote_number_raw": f["raw"],
                    "explanation": "ok",
                }
            )
        return AssistResult(ok=True, data={"items": items}, model="m")

    monkeypatch.setattr(
        audit_mod, "assist_json", create_autospec(assist_json, side_effect=_one_section_permanent_timeout)
    )
    res_iso = await aaudit_draft(
        draft_text,
        thesis_doc=thesis_doc,
        provenance_records=prov_noise,
        use_llm_judge=True,
        user_id="local-dev-user",
        deadline=time.monotonic() + 15.0,
    )
    # Section 3 (20 figures) timed out and split once; the other 5 sections (100 figures) all verified!
    assert res_iso.matched == 100
    assert res_iso.timed_out_count == 20
    assert len(sec3_calls) >= 2 and all(sz <= 20 for sz in sec3_calls)

    # --- Scenario C: Shared oversized cited source packs across figures with varying sentence lengths + sentence_ref dedup ---
    huge_filler = "".join(f"第{k:03d}段公司年报行业与治理结构通用描述，不包含核心营收数据。" for k in range(600))
    prov_shared_huge = {"P-BIG": {"body": f"年报开头。{huge_filler} 财务附注：指标A 10 亿元，指标B 20 亿元，指标C 30 亿元。"}}
    long_shared_sent = (
        "综合披露背景说明，本段汇总公司各核心业务分部的经审计财务口径并列示对应金额以供投资委员会复核："
        "指标A 为 11 亿元、指标B 为 21 亿元，且同步列示参考基数 31 亿元，以上均引自经审计年报原文附注 [引用1]。"
    )
    draft_shared = (
        "## 财务\n\n"
        f"{long_shared_sent}\n"
        "指标D 为 41 亿元 [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: prov:P-BIG\n"
    )
    shared_figs = extract_figures(draft_shared)
    assert len(shared_figs) == 4
    shared_items = [(i, f, retrieve_candidate_sources(f, provenance_records=prov_shared_huge)) for i, f in enumerate(shared_figs)]
    single_slices = _split_judge_batches_by_budget([shared_items[0]], max_items=50, section_title="财务")
    packed_batches = _split_judge_batches_by_budget(shared_items, max_items=50, section_title="财务")
    assert len(single_slices) > 1
    assert len(packed_batches) == len(single_slices), (
        f"Shared oversized cited source should pack all 4 figures into shared slices, got {len(packed_batches)} vs {len(single_slices)}"
    )
    saw_sentence_ref = False
    for b in packed_batches:
        idxs = [it[0] for it in b]
        assert len(idxs) == len(set(idxs)), "Same figure index must never appear twice in one batch"
        bp, _ = _build_judge_batch_payload(b, section_title="财务")
        assert _estimate_json_tokens(json.dumps(bp, ensure_ascii=False)) <= _JUDGE_BATCH_TOKEN_BUDGET
        if any("sentence_ref" in fe for fe in bp["figures"]):
            saw_sentence_ref = True
    assert saw_sentence_ref, "Repeated long sentence in the same batch must deduplicate via sentence_ref"

    # --- Scenario D: Past-deadline stops queued batches immediately without calling assist_json ---
    cfg = get_dalton_config()
    monkeypatch.setattr(cfg.publish, "audit_concurrency", 1)
    monkeypatch.setattr(audit_mod, "_DEADLINE_GRACE_S", 0.05)
    calls_before_deadline = 0

    async def _slow_first_batch(
        task: str,
        instructions: str,
        payload: dict[str, Any],
        schema: dict[str, Any],
        **kwargs: Any,
    ) -> AssistResult:
        nonlocal calls_before_deadline
        calls_before_deadline += 1
        await asyncio.sleep(0.15)
        return AssistResult(
            ok=True,
            data={"items": [{"id": f["id"], "verdict": "unverified", "quote_number_raw": None, "explanation": "ok"} for f in payload["figures"]]},
            model="m",
        )

    monkeypatch.setattr(audit_mod, "assist_json", create_autospec(assist_json, side_effect=_slow_first_batch))
    small_draft = "\n".join(f"## 第{i}节\nFY2025 指标{i} 为 {10 + i} 亿元。\n" for i in range(1, 7))
    res_dl = await aaudit_draft(
        small_draft,
        thesis_doc={"evidence": []},
        use_llm_judge=True,
        user_id="local-dev-user",
        deadline=time.monotonic() + 0.12,
    )
    # Only the 1st batch started before deadline; the remaining 5 queued batches never called assist_json
    assert calls_before_deadline == 1, f"Queued past-deadline batches must not call assist_json, got {calls_before_deadline}"
    assert res_dl.timed_out_count >= 5


# ---------------------------------------------------------------------------
# 6. Round 10 offline regression tests (blind r9 Kuaishou shapes + B1-B8)
# ---------------------------------------------------------------------------


def _build_minimal_xlsx_bytes(sheets: dict[str, list[list[Any]]]) -> bytes:
    """Create a valid stdlib-only .xlsx archive with cached numeric values and shared strings."""
    import io
    import zipfile
    from xml.sax.saxutils import escape

    shared_strings: list[str] = []
    ss_idx: dict[str, int] = {}

    def _ss(text: str) -> int:
        if text not in ss_idx:
            ss_idx[text] = len(shared_strings)
            shared_strings.append(text)
        return ss_idx[text]

    def _col(idx: int) -> str:
        out: list[str] = []
        n = idx
        while n > 0:
            n, rem = divmod(n - 1, 26)
            out.append(chr(ord("A") + rem))
        return "".join(reversed(out))

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        wb_sheets_xml: list[str] = []
        rels_xml: list[str] = []
        for s_i, (sname, rows) in enumerate(sheets.items(), start=1):
            wb_sheets_xml.append(
                f'<sheet name="{escape(sname)}" sheetId="{s_i}" r:id="rId{s_i}"/>'
            )
            rels_xml.append(
                f'<Relationship Id="rId{s_i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{s_i}.xml"/>'
            )
            row_xml_parts: list[str] = []
            for r_i, row in enumerate(rows, start=1):
                c_parts: list[str] = []
                for c_i, val in enumerate(row, start=1):
                    if val is None:
                        continue
                    coord = f"{_col(c_i)}{r_i}"
                    if isinstance(val, (int, float)) and not isinstance(val, bool):
                        c_parts.append(f'<c r="{coord}"><v>{val}</v></c>')
                    else:
                        idx_s = _ss(str(val))
                        c_parts.append(f'<c r="{coord}" t="s"><v>{idx_s}</v></c>')
                if c_parts:
                    row_xml_parts.append(f'<row r="{r_i}">{"".join(c_parts)}</row>')
            ws_xml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f'<sheetData>{"".join(row_xml_parts)}</sheetData></worksheet>'
            )
            zf.writestr(f"xl/worksheets/sheet{s_i}.xml", ws_xml)

        wb_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheets>{"".join(wb_sheets_xml)}</sheets></workbook>'
        )
        zf.writestr("xl/workbook.xml", wb_xml)
        wb_rels = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f'{"".join(rels_xml)}</Relationships>'
        )
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        ss_items = "".join(f"<si><t>{escape(s)}</t></si>" for s in shared_strings)
        zf.writestr(
            "xl/sharedStrings.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f"{ss_items}</sst>",
        )
    return buf.getvalue()


@pytest.mark.asyncio
async def test_r10_a2_sheet_only_model_ref_and_space_in_sheet_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A2-1 (blind r9 Kuaishou shape): model refs pointing only to a worksheet
    (`model:model/1024.HK-model-v02.xlsx!Valuation` or `#Valuation Summary`) and
    multi-word sheet names with spaces (`#Valuation Summary!C4`) resolve cleanly
    to relevant cells on that sheet instead of failing with `模型单元格坐标无效`."""
    from src.dalton.publish.match import parse_model_spec, retrieve_candidate_sources
    from src.dalton.publish.numbers import extract_figures, parse_footnotes
    from src.dalton.publish.service import _load_referenced_model_cells
    from src.ptc_agent.agent.backends.sandbox import SandboxBackend

    xlsx_bytes = _build_minimal_xlsx_bytes(
        {
            "Valuation Summary": [
                ["指标", "单位：亿元", "FY26E", "FY27E"],
                ["基础净现金", "CNY_100mn", 998.48, 950.0],
                ["核心业务估值（港元/股）", "HKD_per_share", 20.1, 24.6],
            ],
            "Income Statement": [
                ["项目", "单位：亿元", "3Q26", "9M26"],
                ["集团总收入", "CNY_100mn", 315.92, 1008.43],
                ["直播收入", "CNY_100mn", 77.52, 240.0],
            ],
        }
    )

    draft = (
        "## 估值与财务\n\n"
        "FY26E 基础净现金为 998.48 亿元 [引用1]，9M26 集团总收入为 1,008.43 亿元 [引用2]，"
        "FY27E 核心业务估值为 24.6 港元/股 [引用3]。\n\n"
        "## 引用\n"
        "[引用1]: model:model/1024.HK-model-v02.xlsx!Valuation（估值汇总）\n"
        "[引用2]: model:model/1024.HK-model-v02.xlsx#Income Statement\n"
        "[引用3]: model:model/1024.HK-model-v02.xlsx#Valuation Summary!D3 说明\n"
    )

    fns = parse_footnotes(draft)
    assert fns["引用1"] == "model:model/1024.HK-model-v02.xlsx!Valuation"
    assert fns["引用2"] == "model:model/1024.HK-model-v02.xlsx#Income Statement"
    assert fns["引用3"] == "model:model/1024.HK-model-v02.xlsx#Valuation Summary!D3"
    assert parse_model_spec("model/1024.HK-model-v02.xlsx!Valuation") == (
        "model/1024.HK-model-v02.xlsx",
        "Valuation",
        "",
    )

    backend = create_autospec(SandboxBackend, instance=True)
    backend.adownload_file_bytes.side_effect = (
        lambda p: xlsx_bytes if p == "model/1024.HK-model-v02.xlsx" else None
    )
    loaded_cells = await _load_referenced_model_cells(backend, draft)
    assert "model/1024.HK-model-v02.xlsx#Valuation Summary!C2" in loaded_cells
    assert "model/1024.HK-model-v02.xlsx#Income Statement!D2" in loaded_cells
    assert "model/1024.HK-model-v02.xlsx#Valuation Summary!D3" in loaded_cells

    figs = extract_figures(draft)
    assert len(figs) == 3
    cands_val = retrieve_candidate_sources(figs[0], model_cells=loaded_cells)
    assert any(c["source_id"] == "model/1024.HK-model-v02.xlsx#Valuation Summary!C2" and c["is_cited"] for c in cands_val)
    cands_inc = retrieve_candidate_sources(figs[1], model_cells=loaded_cells)
    assert any(c["source_id"] == "model/1024.HK-model-v02.xlsx#Income Statement!D2" and c["is_cited"] for c in cands_inc)

    # Full aaudit_draft run: zero "模型单元格坐标无效" broken refs
    async def _sheet_judge(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        pool = {c["source_id"]: c for c in payload["candidate_sources_pool"]}
        items = []
        for f in payload["figures"]:
            cids = f["candidate_source_ids"]
            matched_c = next(
                (pool[cid] for cid in cids if str(round(f["value"], 2)) in pool[cid]["text"]),
                pool[cids[0]],
            )
            num_tok = str(matched_c["text"]).split("数值:")[-1].strip().split()[0]
            items.append({
                "id": f["id"],
                "verdict": "supported",
                "matched_source_id": matched_c["source_id"],
                "quote": matched_c["text"],
                "quote_number_raw": num_tok,
                "explanation": "sheet cell match",
            })
        return AssistResult(ok=True, data={"items": items}, model="m")

    monkeypatch.setattr(audit_mod, "assist_json", create_autospec(assist_json, side_effect=_sheet_judge))
    res = await aaudit_draft(draft, model_cells=loaded_cells, use_llm_judge=True, user_id="local-dev-user")
    assert res.matched == 3
    assert res.broken_ref_keys == []
    assert len(res.unverified) == 0


@pytest.mark.asyncio
async def test_r10_a2_unreadable_cited_source_falls_back_and_still_flags_invalid_ref(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A2-2 (blind r9 Kuaishou shape): when cited keys (`prov:peers_usd_20261123`,
    `evidence:ks_3q26_interim`) do not exist, recall falls back to uncited sources so
    real matches verify and real injected conflicts (`17.3 倍` vs `15.7 倍`, `同比增长 11.1%`
    vs `同比下降 11.1%`) are judged `contradicted`, while the report still warns `引用失效`."""
    thesis_doc = {
        "evidence": [
            {
                "id": "E-20261123-04",
                "period": "3Q26",
                "fact": "快手 3Q26 线上营销服务收入 178.71 亿元，同比下降 11.1%。",
                "figures": [],
            }
        ]
    }
    prov_records = {
        "uuid-peers-001": {
            "body": "全球同业估值对照（2026-11-23）：Meta 毛利率 81.0%、OPM 37.8%、NTM P/E 15.7 倍。",
            "result_sha256": "sha-peers",
        }
    }
    draft = (
        "## 核心业务与全球对照\n\n"
        "3Q26 线上营销服务收入 178.71 亿元（同比增长 11.1%） [引用33]。\n"
        "全球坐标对照：Meta NTM P/E 17.3 倍 [引用46]。\n\n"
        "## 引用\n"
        "[引用33]: evidence:ks_3q26_interim\n"
        "[引用46]: prov:peers_usd_20261123\n"
    )

    async def _fallback_judge(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        pool = {c["source_id"]: c for c in payload["candidate_sources_pool"]}
        items = []
        for f in payload["figures"]:
            cids = f["candidate_source_ids"]
            if f["raw"] == "178.71 亿元":
                assert "E-20261123-04" in cids
                items.append({
                    "id": f["id"], "verdict": "supported", "matched_source_id": "E-20261123-04",
                    "quote": pool["E-20261123-04"]["text"], "quote_number_raw": "178.71 亿元",
                    "explanation": "matched via fallback",
                })
            elif f["raw"] == "11.1%":
                assert "E-20261123-04" in cids
                items.append({
                    "id": f["id"], "verdict": "contradicted", "matched_source_id": "E-20261123-04",
                    "quote": pool["E-20261123-04"]["text"], "quote_number_raw": "11.1%",
                    "direction": 1, "quote_direction": -1,
                    "explanation": "草稿写同比增长 11.1%，原文为同比下降 11.1%",
                })
            elif f["raw"] == "17.3 倍":
                assert "uuid-peers-001" in cids
                items.append({
                    "id": f["id"], "verdict": "contradicted", "matched_source_id": "uuid-peers-001",
                    "quote": pool["uuid-peers-001"]["text"], "quote_number_raw": "15.7 倍",
                    "explanation": "Meta NTM P/E 原文为 15.7 倍，不是 17.3 倍",
                })
        return AssistResult(ok=True, data={"items": items}, model="m")

    monkeypatch.setattr(audit_mod, "assist_json", create_autospec(assist_json, side_effect=_fallback_judge))
    res = await aaudit_draft(
        draft,
        thesis_doc=thesis_doc,
        provenance_records=prov_records,
        use_llm_judge=True,
        user_id="local-dev-user",
    )
    assert res.matched == 1
    assert len(res.contradicted) == 2
    assert {c["raw"] for c in res.contradicted} == {"11.1%", "17.3 倍"}
    assert len(res.unverified) == 0
    # Invalid citations are STILL surfaced in broken_ref_keys and rendered in the report!
    assert "evidence:ks_3q26_interim" in res.broken_ref_keys
    assert "prov:peers_usd_20261123" in res.broken_ref_keys
    md = render_audit_md(res, draft_path="drafts/ks.md")
    assert "引用失效" in md
    assert "`evidence:ks_3q26_interim`" in md
    assert "`prov:peers_usd_20261123`" in md


def test_r10_b1_window_preserves_full_number_and_mechanical_verify_checks_original_source() -> None:
    """B1: 500-char hit window never truncates `120000 万元` into `1200`, and mechanical
    verification checks quote/number boundaries against the original untrimmed source text."""
    from src.dalton.publish.audit import verify_llm_judge_verdict
    from src.dalton.publish.match import _extract_hit_window, retrieve_candidate_sources
    from src.dalton.publish.numbers import extract_figures

    # Construct a body where index 500 lands strictly inside "120000 万元" right after "1200"
    prefix = "甲" * 496
    orig_body = f"{prefix}120000 万元，后续说明文字" + ("乙" * 200)
    assert orig_body[496:500] == "1200"

    draft_fig = extract_figures("FY2025 指标为 1,200 万元。")[0]
    win = _extract_hit_window(orig_body, draft_fig, window=500, has_val_hit=False)
    assert "120000 万元" in win, f"Window truncated numeric token or unit: {win[-40:]!r}"

    # Even if an adversarial/truncated candidate snippet ends at "1200", carrying `source_full_text`
    # causes mechanical verification to check boundaries against the original untrimmed source and reject.
    cands_from_recall = retrieve_candidate_sources(
        draft_fig,
        provenance_records={"p-big": {"body": orig_body}},
        limit=8,
    )
    assert cands_from_recall and cands_from_recall[0].get("source_full_text") == orig_body

    fake_truncated_cand = [{
        "source_id": "p-big",
        "kind": "prov",
        "text": orig_body[:500],  # Artificially cuts "120000" into "1200"
        "source_full_text": orig_body,
        "source_truncated": True,
        "is_cited": False,
    }]
    bucket, detail = verify_llm_judge_verdict(
        draft_fig,
        {
            "verdict": "supported",
            "matched_source_id": "p-big",
            "quote": orig_body[490:500],  # "...1200"
            "quote_number_raw": "1200",
            "explanation": "false truncated match",
        },
        fake_truncated_cand,
    )
    assert bucket == "uncertain", f"Truncated boundary match must never verify: {(bucket, detail)}"


def test_r10_b2_alias_groups_separate_distinct_metrics() -> None:
    """B2: Alias groups must never merge FCF/OCF, target_price/share_price, cash/total_debt, or DAU/MAU."""
    from src.dalton.publish.match import _alias_groups_in_text

    assert _alias_groups_in_text("自由现金流").isdisjoint(_alias_groups_in_text("经营现金流"))
    assert _alias_groups_in_text("free cash flow").isdisjoint(_alias_groups_in_text("operating cash flow"))
    assert _alias_groups_in_text("目标价").isdisjoint(_alias_groups_in_text("收盘价"))
    assert _alias_groups_in_text("现金").isdisjoint(_alias_groups_in_text("总负债"))
    assert _alias_groups_in_text("日活").isdisjoint(_alias_groups_in_text("月活"))
    assert _alias_groups_in_text("DAU").isdisjoint(_alias_groups_in_text("MAU"))
    # Same-caliber synonyms still group together
    assert _alias_groups_in_text("经营现金流") == _alias_groups_in_text("operating cash flow")
    assert _alias_groups_in_text("自由现金流") == _alias_groups_in_text("FCF")


def test_r10_b3_recall_ranking_prioritizes_period_metric_and_preserves_conflicts() -> None:
    """B3 (blind r9 E-08 shape): uncited recall prioritizes period+metric alignment ahead of
    value hits and keyword overlap, and preserves same-metric different-value conflict sources
    within the bounded candidate limit."""
    from src.dalton.publish.match import retrieve_candidate_sources
    from src.dalton.publish.numbers import extract_figures

    # Blind r9 E-08 shape: draft says "FY25 经营现金流 107.35 亿元" (true FY25 OCF is 280 亿元; 107.35 is 9M26)
    fig = extract_figures("FY25 经营现金流同比下滑至 107.35 亿元。")[0]

    prov: dict[str, dict[str, Any]] = {}
    # 10 long prose keyword-noise records (wrong period, wrong metric, high Chinese bigram overlap)
    for i in range(10):
        prov[f"p-noise-{i}"] = {
            "body": f"行业背景观察：同比下滑趋势显著，现金回款与经营波动分析第 {i} 篇，FY23 数据综述。"
        }
    # 6 wrong-period exact value hits (9M26 OCF = 107.35 亿元)
    for i in range(6):
        prov[f"p-val-9m26-{i}"] = {
            "body": f"9M26 经营现金流净流入 107.35 亿元（来源 {i}）。"
        }
    # 1 true conflict source: SAME period (FY25) + SAME metric (经营现金流), DIFFERENT value (280.5 亿元)
    prov["p-conflict-fy25-ocf"] = {
        "body": "FY25 经营现金流净流入 280.50 亿元。"
    }
    # 1 unrelated metric (自由现金流) with same period FY25 (must NOT alias-match 经营现金流!)
    prov["p-fcf-fy25"] = {
        "body": "FY25 自由现金流 117.74 亿元。"
    }

    cands = retrieve_candidate_sources(fig, provenance_records=prov, limit=8)
    cand_ids = [c["source_id"] for c in cands]
    assert len(cand_ids) <= 8
    assert cand_ids[0] == "p-conflict-fy25-ocf", f"Same-period same-metric conflict must rank #1: {cand_ids}"

    # Even when 8+ records have SAME period + SAME metric + SAME value (matching), a same-metric
    # different-value conflict source must still be preserved inside the bounded cap.
    prov_crowded: dict[str, dict[str, Any]] = {
        f"p-same-{i}": {"body": f"FY25 经营现金流同比下滑至 107.35 亿元（口径 {i}）。"}
        for i in range(8)
    }
    prov_crowded["p-true-conflict"] = {"body": "FY25 经营现金流为 280.50 亿元。"}
    cands_crowded = retrieve_candidate_sources(fig, provenance_records=prov_crowded, limit=8)
    crowded_ids = [c["source_id"] for c in cands_crowded]
    assert len(crowded_ids) <= 8
    assert "p-true-conflict" in crowded_ids, f"Same-metric conflict source was dropped under cap: {crowded_ids}"


def test_r10_b4_mixed_footnotes_retain_facts_ledger_via_shared_resolver() -> None:
    """B4: Mixing traditional footnotes and `[引用N]` (including `f:./facts.md#key` and scoped
    facts delegation) uses the exact same resolver for pre-check and recall and retains every
    resolvable facts ledger entry."""
    from src.dalton.publish.match import match_figures, retrieve_candidate_sources
    from src.dalton.publish.numbers import extract_figures, parse_facts_ledger

    facts_md = (
        '<!-- DALTON-FACTS-FILE path="research/ks/facts.md" -->\n'
        "<!-- FACTS-LEDGER -->\n"
        "| id | metric | period | value | unit | ref |\n"
        "| --- | --- | --- | --- | --- | --- |\n"
        "| rev_3q26 | 集团总收入 | 3Q26 | 315.92 | CNY_100mn | f:rev_base |\n"
        "| rev_base | 集团总收入 | 3Q26 | 315.92 | CNY_100mn | 3Q26中报 |\n"
        "<!-- END -->\n"
        "<!-- /DALTON-FACTS-FILE -->\n"
    )
    thesis_doc = {
        "evidence": [
            {"id": "E-KS-01", "period": "3Q26", "fact": "3Q26 集团总收入 315.92 亿元。", "figures": []}
        ]
    }
    draft = (
        "## 财务\n\n"
        "3Q26 集团总收入为 315.92 亿元 [引用1][^f1]。\n\n"
        "[^f1]: f:./research/ks/facts.md#rev_3q26\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-KS-01\n"
    )
    figs = extract_figures(draft)
    ledger = parse_facts_ledger(facts_md)
    outcomes = match_figures(figs, thesis_doc=thesis_doc, facts_ledger=ledger)
    assert not outcomes[0].lock_unverified and not outcomes[0].broken_ref_keys

    cands = retrieve_candidate_sources(figs[0], thesis_doc=thesis_doc, facts_ledger=ledger, limit=8)
    cand_ids = {c["source_id"] for c in cands if c.get("is_cited")}
    assert "E-KS-01" in cand_ids
    assert "research/ks/facts.md#rev_3q26" in cand_ids
    assert "research/ks/facts.md#rev_base" in cand_ids


@pytest.mark.asyncio
async def test_r10_b5_b6_b7_b8_worker_cancel_shared_batch_deadline_no_post_deadline_write_and_wording(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B5: Caller cancellation stops claiming new batches, cancels workers, and awaits exit.
    B6 & B7: One shared per-batch deadline bounds primary/fallback/repair and suppresses post-deadline
    verification DB writes (`_mark_journal_non_replayable`).
    B8: `render_audit_md` uses `另有未能判断`."""
    import time

    from src.dalton.publish.audit import (
        AuditResult,
        _judge_single_batch_call,
        render_audit_md,
    )

    # --- B5: Caller cancellation cancels active workers and claims no further batches ---
    cfg = get_dalton_config()
    monkeypatch.setattr(cfg.publish, "audit_concurrency", 2)
    started_batches = 0
    worker_cancelled_count = 0
    all_started = asyncio.Event()

    async def _blocking_assist(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        nonlocal started_batches, worker_cancelled_count
        started_batches += 1
        if started_batches >= 2:
            all_started.set()
        try:
            await asyncio.sleep(10.0)
        except asyncio.CancelledError:
            worker_cancelled_count += 1
            raise
        return AssistResult(ok=True, data={"items": []}, model="m")

    monkeypatch.setattr(audit_mod, "assist_json", create_autospec(assist_json, side_effect=_blocking_assist))
    draft_many = "\n".join(f"## 第{i}节\nFY2025 指标{i} 为 {10 + i} 亿元。\n" for i in range(1, 9))
    outer_task = asyncio.create_task(
        aaudit_draft(draft_many, thesis_doc={"evidence": []}, use_llm_judge=True, user_id="local-dev-user")
    )
    await asyncio.wait_for(all_started.wait(), timeout=2.0)
    outer_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await outer_task
    # All active workers were cancelled & awaited before outer_task exited, and no queued batches started after cancel.
    assert worker_cancelled_count == 2
    assert started_batches == 2

    # --- B6 & B7: Shared per-batch deadline + no _mark_journal_non_replayable write after deadline ---
    captured_deadlines: list[float | None] = []
    mark_non_replayable_mock = create_autospec(audit_mod._mark_journal_non_replayable, return_value=None)
    monkeypatch.setattr(audit_mod, "_mark_journal_non_replayable", mark_non_replayable_mock)

    async def _slow_bad_verdict(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        captured_deadlines.append(kw.get("deadline"))
        await asyncio.sleep(0.08)
        # Missing item triggers bad_reasons=['missing_item'], which would call _mark_journal_non_replayable if within deadline
        return AssistResult(ok=True, data={"items": []}, model="m", invocation_id="inv-late-1")

    monkeypatch.setattr(audit_mod, "assist_json", create_autospec(assist_json, side_effect=_slow_bad_verdict))
    fig = extract_figures("FY2025 营收 100 亿元。")[0]
    t_before = time.monotonic()
    overall_dl = t_before + 100.0
    await _judge_single_batch_call(
        [(0, fig, [])],
        section_title="财务",
        user_id="local-dev-user",
        deadline=overall_dl,
        audit_model="m",
        audit_fallbacks=["fb1"],
        batch_timeout_s=0.04,
    )
    # B7: assist_json received the tighter per-batch deadline (~t_before + 0.04), NOT overall_dl (+100s)
    assert len(captured_deadlines) == 1 and captured_deadlines[0] is not None
    assert captured_deadlines[0] < t_before + 1.0
    # B6: Because the response returned after batch_deadline expired, _mark_journal_non_replayable was NOT called
    mark_non_replayable_mock.assert_not_awaited()

    # --- B8: render_audit_md count line wording ---
    aud_unc = AuditResult(
        draft_sha256="a" * 64,
        figures=2,
        matched=1,
        exempt=0,
        matches=[{"id": "F-001", "raw": "10", "line": 1}],
        uncertain=[{"id": "F-002", "raw": "20", "line": 2, "reason": "uncertain", "hint": "h"}],
    )
    md_unc = render_audit_md(aud_unc, draft_path="drafts/w.md")
    assert "另有未能判断 1" in md_unc
    assert "另有无法判断" not in md_unc


# ---------------------------------------------------------------------------
# 7. Round 11 offline regression tests (blind r10 missed 5 errors + dedup/pre-verify)
# ---------------------------------------------------------------------------


def test_r11_e01_magnitude_conflict_in_markdown_table_inherits_header_unit() -> None:
    """r10 E-01 (F-103) shape: markdown table row '| 9M26 | 97,237 | ... | 3,606 |' inherits
    CNY_mn from the multiline table header/caption so mechanical verify confirms the 10x
    magnitude conflict (10,084.3 亿元 vs 97,237 百万元) instead of downgrading to uncertain.
    Also verifies single-currency scaled tokens ('17,871 百万', '17,948M') without mixing currencies."""
    from src.dalton.publish.audit import verify_llm_judge_verdict

    ref_table_body = (
        "### 分部业绩（单位：人民币百万元）\n"
        "| 期间 | 国内收入 | 国内经营利润（OPM） | 海外收入 | 海外经营利润 | 未分摊项目 | 集团经营利润 |\n"
        "| --- | --- | --- | --- | --- | --- | --- |\n"
        "| 9M26 | 97,237 | 7,246（7.5%） | 3,606 | (79) | (450) | 6,717 |\n\n"
        "### 盈利汇总（百万元）\n"
        "| 指标 | FY23 | FY24 | FY25 |\n"
        "| --- | --- | --- | --- |\n"
        "| Non-IFRS 经调整净利润 | 10,271 | 17,716 | 20,647 |\n"
    )
    cand_table = [{
        "source_id": "E-20261123-04",
        "kind": "evidence",
        "text": f"分部数据 | Ref(sources/ks_3q26.md): {ref_table_body}",
        "source_full_text": ref_table_body,
        "source_base_text": "分部数据",
        "is_cited": False,
        "citation_fallback": True,
    }]

    # E-01: 9M26 集团总收入 10,084.3 亿元 (10x error vs 1,008.43 亿元)
    fig_e01 = extract_figures("9M26 集团总收入 10,084.3 亿元中，国内分部占 96.4%。\n")[0]
    b_e01, det_e01 = verify_llm_judge_verdict(
        fig_e01,
        {
            "verdict": "contradicted",
            "matched_source_id": "E-20261123-04",
            "quote": "| 9M26 | 97,237 | 7,246（7.5%） | 3,606 | (79) | (450) | 6,717 |",
            "quote_number_raw": "97,237",
            "explanation": "9M26 国内 97,237 百万元 + 海外 3,606 百万元 = 1,008.43 亿元，草稿 10,084.3 亿元高出 10 倍",
        },
        cand_table,
    )
    assert b_e01 == "contradicted", f"E-01 must stay contradicted, got {(b_e01, det_e01)}"
    assert det_e01["reason"] == "source_conflict"

    # Also resolves table-header-unit verification (F-100 shape: 102.71 亿元 == 10,271 百万元)
    fig_f100 = extract_figures("FY23 Non-IFRS 经调整净利润为 102.71 亿元。\n")[0]
    b_f100, _ = verify_llm_judge_verdict(
        fig_f100,
        {
            "verdict": "supported",
            "matched_source_id": "E-20261123-04",
            "quote": "| Non-IFRS 经调整净利润 | 10,271 | 17,716 | 20,647 |",
            "quote_number_raw": "10,271",
            "explanation": "10,271 百万元 == 102.71 亿元",
        },
        cand_table,
    )
    assert b_f100 == "verified"

    # Single-currency scaled tokens ('17,948M', '17,871 百万') verify against 亿元; mixed currency stays blocked
    fig_notes = extract_figures("供应链应付票据 179.48 亿元。\n")[0]
    b_cny, _ = verify_llm_judge_verdict(
        fig_notes,
        {
            "verdict": "supported",
            "matched_source_id": "E-CNY",
            "quote": "供应链应付票据 17,948M",
            "quote_number_raw": "17,948M",
            "explanation": "17,948M 人民币 == 179.48 亿元",
        },
        [{"source_id": "E-CNY", "kind": "evidence", "text": "快手 3Q26 人民币负债明细：供应链应付票据 17,948M。"}],
    )
    assert b_cny == "verified"

    b_mixed, _ = verify_llm_judge_verdict(
        fig_notes,
        {
            "verdict": "supported",
            "matched_source_id": "E-MIX",
            "quote": "供应链应付票据 17,948M",
            "quote_number_raw": "17,948M",
            "explanation": "mixed currency must not guess",
        },
        [{"source_id": "E-MIX", "kind": "evidence", "text": "汇率说明：美元 USD 与人民币 CNY 并列，供应链应付票据 17,948M。"}],
    )
    assert b_mixed == "uncertain", "Mixed-currency source must never silently assume CNY"


def test_r11_e03_and_e08_period_errors_and_transition_level_direction() -> None:
    """r10 E-03 (F-117) & E-08 (F-203) shapes:
    1) Transition endpoints ('由 1Q24 的 57.3% 下滑至 3Q26 的 51.0%', '同比下滑至 107.35 亿元',
       '同比大降 84% 至 7.90 亿元') are treated as positive levels, not negative deltas.
    2) Period misattribution where numeric values match (1Q24 vs 1Q25 for 57.3%; FY25 vs 9M26/9M
       for 107.35 亿元) MUST stay `contradicted` and NEVER flip to `verified`."""
    from src.dalton.publish.audit import _JUDGE_INSTRUCTIONS, verify_llm_judge_verdict

    assert "PERIOD MISATTRIBUTION" in _JUDGE_INSTRUCTIONS

    # E-03: "由 1Q24 的 57.3% 下滑至 3Q26 的 51.0%" (truth: 1Q25)
    figs_l39 = extract_figures(
        "导致 DAU/MAU 粘性连续四个季度由 1Q24 的 57.3% 下滑至 3Q26 的 51.0%。\n"
    )
    fig_573, fig_510 = figs_l39[0], figs_l39[1]
    assert fig_573.raw == "57.3%" and fig_573.period == "1Q24"
    assert fig_510.raw == "51.0%" and fig_510.period == "3Q26"
    cand_e03 = [{"source_id": "E-20261123-01", "kind": "evidence", "text": "快手 DAU/MAU 由 1Q25 的 57.3% 四连降至 3Q26 的 51.0%。"}]

    for dir_kw in ({"direction": 1, "quote_direction": 1}, {}):
        b_e03, det_e03 = verify_llm_judge_verdict(
            fig_573,
            {
                "verdict": "contradicted",
                "matched_source_id": "E-20261123-01",
                "quote": "由 1Q25 的 57.3% 四连降至 3Q26 的 51.0%",
                "quote_number_raw": "57.3%",
                "explanation": "草稿将 57.3% 写为 1Q24，但来源明确记载为 1Q25",
                **dir_kw,
            },
            cand_e03,
        )
        assert b_e03 == "contradicted", f"E-03 period conflict must stay contradicted ({dir_kw}): {(b_e03, det_e03)}"

    # Adjacent endpoint F-118 (3Q26 51.0%) verifies cleanly without direction failure
    b_510, _ = verify_llm_judge_verdict(
        fig_510,
        {
            "verdict": "supported",
            "matched_source_id": "E-20261123-01",
            "quote": "四连降至 3Q26 的 51.0%",
            "quote_number_raw": "51.0%",
            "direction": 1,
            "quote_direction": 1,
            "explanation": "3Q26 DAU/MAU 为 51.0%",
        },
        cand_e03,
    )
    assert b_510 == "verified"

    # E-08: "第一，FY25 经营现金流同比下滑至 107.35 亿元" (truth: 9M26 / 2026 年前三季度)
    fig_e08 = extract_figures("第一，FY25 经营现金流同比下滑至 107.35 亿元。\n")[0]
    assert fig_e08.period == "FY2025"
    cand_e08 = [{"source_id": "de62d7c4-0f13-4d83-9064-9882e6f849fa", "kind": "prov", "text": "2026 年前三季度净流入107.35亿元。"}]
    for quote_str in ("2026 年前三季度净流入107.35亿元", "前三季度净流入107.35亿元"):
        b_e08, det_e08 = verify_llm_judge_verdict(
            fig_e08,
            {
                "verdict": "contradicted",
                "matched_source_id": "de62d7c4-0f13-4d83-9064-9882e6f849fa",
                "quote": quote_str,
                "quote_number_raw": "107.35亿元",
                "direction": 1,
                "quote_direction": 1,
                "explanation": "草稿将 107.35 亿元归属 FY25，但来源明确说明为 2026 年前三季度（9M26）",
            },
            cand_e08,
        )
        assert b_e08 == "contradicted", f"E-08 period conflict must stay contradicted ({quote_str!r}): {(b_e08, det_e08)}"

    # Transition-to target after delta: "同比大降 84% 至 7.90 亿元" -> 7.90 亿元 is positive level (+1)
    figs_drop = extract_figures("Non-IFRS 经调整净利润同比大降 84% 至 7.90 亿元。\n")
    b_lvl, _ = verify_llm_judge_verdict(
        figs_drop[1],
        {
            "verdict": "supported",
            "matched_source_id": "E-NI",
            "quote": "经调整净利润 7.90 亿元",
            "quote_number_raw": "7.90 亿元",
            "direction": 1,
            "quote_direction": 1,
            "explanation": "match",
        },
        [{"source_id": "E-NI", "kind": "evidence", "text": "3Q26 经调整净利润 7.90 亿元。"}],
    )
    assert b_lvl == "verified"


def test_r11_e04_scalar_cited_ratio_supplemental_recall_and_derived_conflict() -> None:
    """r10 E-04 (F-054) shape: when a derived ratio ('153.9%') cites only scalar CNY_mn facts
    (`net_cash_basic`, `net_cash_strict`) whose dimension is incompatible with `pct`, recall keeps
    the cited scalars AND supplements with bounded uncited recall (`E-20261123-06` with RMB market
    cap 73,453 百万), and `verify_llm_judge_verdict` confirms derived-formula `contradicted`."""
    from src.dalton.publish.audit import verify_llm_judge_verdict
    from src.dalton.publish.match import retrieve_candidate_sources
    from src.dalton.publish.numbers import parse_facts_ledger

    facts_md = (
        "<!-- FACTS-LEDGER -->\n"
        "| id | metric | period | value | unit | ref |\n"
        "| --- | --- | --- | --- | --- | --- |\n"
        "| net_cash_basic | 基础净现金 | 3Q26 | 99848.0 | CNY_mn | 3Q26中报 |\n"
        "| net_cash_strict | 严格净现金 | 3Q26 | 49762.0 | CNY_mn | 3Q26中报 |\n"
        "<!-- END -->\n"
    )
    thesis_doc = {
        "evidence": [
            {
                "id": "E-20261123-06",
                "period": "3Q26",
                "fact": "2026-11-23 快手总市值约人民币 73,453 百万，基础净现金 99,848 百万元。",
                "figures": [],
            }
        ]
    }
    draft = (
        "## 摘要\n\n"
        "3Q26 基础净现金 998.48 亿元（相当于人民币市值的 153.9%），严格净现金降至 497.62 亿元 [引用19][引用3]。\n\n"
        "## 引用\n"
        "[引用19]: f:net_cash_basic\n"
        "[引用3]: f:net_cash_strict\n"
    )
    figs = extract_figures(draft)
    ledger = parse_facts_ledger(facts_md)
    fig_cash, fig_ratio = figs[0], figs[1]
    assert fig_cash.raw == "998.48 亿元"
    assert fig_ratio.raw == "153.9%"

    # Same-dimension scalar figure (998.48 亿元) stays strictly cited-only
    cands_cash = retrieve_candidate_sources(fig_cash, thesis_doc=thesis_doc, facts_ledger=ledger, limit=8)
    assert {c["source_id"] for c in cands_cash} == {"net_cash_basic", "net_cash_strict"}

    # Incompatible-dimension ratio figure (153.9%) supplements cited scalars with market-cap source
    cands_ratio = retrieve_candidate_sources(fig_ratio, thesis_doc=thesis_doc, facts_ledger=ledger, limit=8)
    cids_ratio = {c["source_id"] for c in cands_ratio}
    assert "net_cash_basic" in cids_ratio
    assert "E-20261123-06" in cids_ratio

    # Mechanical verification confirms derived formula conflict: 99848.0 / 73453 = 135.93% != 153.9%
    b_con, det_con = verify_llm_judge_verdict(
        fig_ratio,
        {
            "verdict": "contradicted",
            "formula": "ratio",
            "quote_number_raw": None,
            "operands": [
                {"source_id": "net_cash_basic", "quote": "基础净现金 (3Q26): 99848.0 CNY_mn", "quote_number_raw": "99848.0 CNY_mn"},
                {"source_id": "E-20261123-06", "quote": "总市值约人民币 73,453 百万", "quote_number_raw": "人民币 73,453 百万"},
            ],
            "explanation": "99,848 / 73,453 = 135.9%，而非草稿写的 153.9%",
        },
        cands_ratio,
    )
    assert b_con == "contradicted", f"Derived formula conflict must verify as contradicted: {(b_con, det_con)}"
    assert det_con["reason"] == "source_conflict"

    # Guard: if draft had true value 135.9%, contradicted with same operands is rejected (not false conflict)
    fig_true = extract_figures("3Q26 基础净现金 998.48 亿元（相当于人民币市值的 135.9%）。\n")[1]
    b_guard, _ = verify_llm_judge_verdict(
        fig_true,
        {
            "verdict": "contradicted",
            "formula": "ratio",
            "quote_number_raw": None,
            "operands": [
                {"source_id": "net_cash_basic", "quote": "基础净现金 (3Q26): 99848.0 CNY_mn", "quote_number_raw": "99848.0 CNY_mn"},
                {"source_id": "E-20261123-06", "quote": "总市值约人民币 73,453 百万", "quote_number_raw": "人民币 73,453 百万"},
            ],
            "explanation": "false conflict",
        },
        cands_ratio,
    )
    assert b_guard == "uncertain"


@pytest.mark.asyncio
async def test_r11_e10_workbook_scan_comparable_companies_and_local_entity_recall(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """r10 E-10 (F-265) shape:
    1) `_load_referenced_model_cells` scans all worksheets of referenced `.xlsx` workbooks so
       unreferenced peer rows in `Comparable Companies` (Meta NTM P/E 15.7x) are loaded, and parses
       English sheet-level unit notes ('All figures in RMB millions' -> CNY_mn).
    2) Local-clause entity scoring ranks Meta's NTM P/E (15.7x) ahead of Alphabet's (17.3x) even
       when both appear in the same multi-company sentence with a broken `prov:` citation."""
    from src.dalton.publish.match import retrieve_candidate_sources
    from src.dalton.publish.service import _load_referenced_model_cells
    from src.ptc_agent.agent.backends.sandbox import SandboxBackend

    xlsx_bytes = _build_minimal_xlsx_bytes(
        {
            "Comparable Companies": [
                ["Company", "Gross Margin (%)", "OPM (%)", "NTM P/E (x)", "EV / EBITDA (x)"],
                ["Meta Platforms", 81.0, 37.8, 15.7, 12.6],
                ["Alphabet", 58.2, 33.3, 17.3, 13.1],
                ["Snap", 59.2, 0.1, 45.0, 22.0],
                ["1024.HK / Kuaishou (FY27E)", 48.7, 8.9, 13.5, 1.27],
            ],
            "Revenue Model": [
                ["Kuaishou Revenue Model (All figures in RMB millions)", None, None],
                ["Line Item", "FY26E", "FY27E"],
                ["FY27E Online Marketing Gross Profit", 48000.0, 52194.59],
            ],
        }
    )

    draft = (
        "## 行业与竞争\n\n"
        "全球坐标对照 [引用46]：Meta（毛利率 81.0%、OPM 37.8%、NTM P/E 17.3 倍）与 "
        "Alphabet（OPM 33.3%、NTM P/E 17.3 倍）表现强劲；快手 FY27E EV/EBITDA 为 1.27 倍 [引用47]。\n\n"
        "## 引用\n"
        "[引用46]: prov:peers_usd_20261123\n"
        "[引用47]: model:model/1024.HK-model-v02.xlsx#Comparable Companies!E5\n"
    )
    backend = create_autospec(SandboxBackend, instance=True)
    backend.adownload_file_bytes.side_effect = (
        lambda p: xlsx_bytes if p == "model/1024.HK-model-v02.xlsx" else None
    )
    loaded_cells = await _load_referenced_model_cells(backend, draft)

    # Full workbook scan loaded Meta's NTM P/E cell AND parsed English RMB millions unit note
    meta_key = "model/1024.HK-model-v02.xlsx#Comparable Companies!D2"
    assert meta_key in loaded_cells and loaded_cells[meta_key]["value"] == pytest.approx(15.7)
    assert loaded_cells[meta_key].get("from_workbook_scan") is True
    rev_key = "model/1024.HK-model-v02.xlsx#Revenue Model!C3"
    assert rev_key in loaded_cells and loaded_cells[rev_key]["unit"] == "CNY_mn"

    figs = extract_figures(draft)
    fig_meta_pe = next(f for f in figs if f.raw == "17.3 倍")
    cands_meta = retrieve_candidate_sources(fig_meta_pe, model_cells=loaded_cells, limit=8)
    assert cands_meta, "Fallback recall should find Comparable Companies cells"
    assert cands_meta[0]["source_id"] == meta_key, (
        f"Meta NTM P/E (15.7x) must rank #1 ahead of Alphabet (17.3x), got {[c['source_id'] for c in cands_meta[:4]]}"
    )

    # End-to-end aaudit_draft catches Meta 17.3 倍 as contradicted and flags broken prov ref
    async def _judge_e10(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        pool = {c["source_id"]: c for c in payload["candidate_sources_pool"]}
        items = []
        for f in payload["figures"]:
            cids = f["candidate_source_ids"]
            if f["raw"] == "17.3 倍" and meta_key in cids and f["char_span"][0] < 55:
                items.append({
                    "id": f["id"],
                    "verdict": "contradicted",
                    "matched_source_id": meta_key,
                    "quote": pool[meta_key]["text"],
                    "quote_number_raw": "15.7",
                    "explanation": "Meta NTM P/E 为 15.7 倍，草稿误写为 Alphabet 的 17.3 倍",
                })
            else:
                items.append({"id": f["id"], "verdict": "unverified", "quote_number_raw": None, "explanation": "stub"})
        return AssistResult(ok=True, data={"items": items}, model="m")

    monkeypatch.setattr(audit_mod, "assist_json", create_autospec(assist_json, side_effect=_judge_e10))
    res = await aaudit_draft(draft, model_cells=loaded_cells, use_llm_judge=True, user_id="local-dev-user")
    assert any(c["raw"] == "17.3 倍" and c["ref"] == meta_key for c in res.contradicted)
    assert "prov:peers_usd_20261123" in res.broken_ref_keys


@pytest.mark.asyncio
async def test_r11_pool_span_dedup_context_prefix_append_and_mechanical_pre_verify(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Latency compression checks:
    1) Overlapping hit windows of the same long evidence ref_body merge into 1 contiguous snippet
       with base_text emitted once, cutting payload tokens dramatically.
    2) Consecutive paragraphs deduplicate shared context_prefix via context_prefix_ref + context_prefix_append.
    3) Exact-cited scalar model cell matching value+unit+period+metric is mechanically pre-verified
       without calling assist_json, while period/value mismatches still go to LLM."""
    import json
    from src.dalton.publish.audit import _build_judge_batch_payload, _estimate_json_tokens
    from src.dalton.publish.match import retrieve_candidate_sources

    # 1. Overlapping hit-window span merging + single base_text emission
    long_ref = (
        ("前置背景描述" * 80)
        + " 3Q26 指标甲 111.1 亿元；3Q26 指标乙 222.2 亿元；3Q26 指标丙 333.3 亿元；3Q26 指标丁 444.4 亿元。"
        + ("后续说明文字" * 80)
    )
    thesis_doc = {
        "evidence": [
            {
                "id": "E-SHARED-LONG",
                "period": "3Q26",
                "fact": "UNIQUE_BASE_HEADER：" + ("很长的证据摘要内容用于验证不会重复拼接" * 8),
                "source": {"ref": {"path": "sources/ks.md"}},
                "figures": [],
            }
        ]
    }
    ev_bodies = {"sources/ks.md": long_ref}
    draft_multi = (
        "## 业绩\n\n"
        "3Q26 指标甲 111.1 亿元，3Q26 指标乙 222.2 亿元，3Q26 指标丙 333.3 亿元，3Q26 指标丁 444.4 亿元。\n"
    )
    figs_m = extract_figures(draft_multi)
    batch_items = [
        (i, f, retrieve_candidate_sources(f, thesis_doc=thesis_doc, evidence_ref_bodies=ev_bodies, limit=8))
        for i, f in enumerate(figs_m)
    ]
    payload, local_map = _build_judge_batch_payload(batch_items, section_title="业绩")
    pool = payload["candidate_sources_pool"]
    assert len(pool) == 1, f"Overlapping windows of the same source must merge into 1 snippet, got {len(pool)}"
    assert pool[0]["text"].count("UNIQUE_BASE_HEADER") == 1
    assert _estimate_json_tokens(json.dumps(payload, ensure_ascii=False)) < 3000

    # 2. Incremental context_prefix_ref + context_prefix_append
    p1 = "第一段背景口径说明：" + ("详细分析文字" * 25)
    p2 = "第二段补充口径说明：" + ("进一步说明文字" * 25)
    f_a = extract_figures("3Q26 收入 10 亿元。\n")[0]
    f_b = extract_figures("3Q26 收入 20 亿元。\n")[0]
    f_a.location["context_prefix"] = p1
    f_b.location["context_prefix"] = f"{p1}\n{p2}"
    p_ctx, _ = _build_judge_batch_payload([(0, f_a, []), (1, f_b, [])], section_title="测试")
    assert p_ctx["figures"][0]["context_prefix"] == p1
    assert p_ctx["figures"][1].get("context_prefix_ref") == "J-001"
    assert p_ctx["figures"][1].get("context_prefix_append") == p2
    assert "context_prefix" not in p_ctx["figures"][1]

    # 3. Mechanical pre-verification skips LLM only when period+metric+value+unit all match
    draft_pre = (
        "## 财务\n\n"
        "FY27E 营业收入为 1,230.6 亿元 [引用1]。\n"
        "FY25 营业收入为 1,230.6 亿元 [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: model:model/m.xlsx#IS!C2\n"
    )
    model_cells_pre = {
        "model/m.xlsx#IS!C2": {
            "value": 123060.0,
            "unit": "CNY_mn",
            "currency": "CNY",
            "stored_as_ratio": False,
            "period": "FY2027",
            "metric": "营业收入",
            "row_label": "营业收入",
            "col_label": "FY27E",
            "recalculated": True,
            "from_xlsx": True,
        }
    }
    sent_to_llm: list[tuple[str, str]] = []

    async def _judge_capture(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        items = []
        for f in payload["figures"]:
            sent_to_llm.append((f["raw"], str(f.get("sentence") or "")))
            items.append({
                "id": f["id"],
                "verdict": "contradicted",
                "matched_source_id": "model/m.xlsx#IS!C2",
                "quote": payload["candidate_sources_pool"][0]["text"],
                "quote_number_raw": "123060.0",
                "explanation": "草稿写 FY25，模型单元格为 FY2027",
            })
        return AssistResult(ok=True, data={"items": items}, model="m")

    monkeypatch.setattr(audit_mod, "assist_json", create_autospec(assist_json, side_effect=_judge_capture))
    res_pre = await aaudit_draft(
        draft_pre,
        model_cells=model_cells_pre,
        use_llm_judge=True,
        user_id="local-dev-user",
    )
    # FY27E exact match was mechanically pre-verified (never sent to LLM); FY25 period mismatch went to LLM and was caught!
    assert res_pre.matched == 1
    assert len(res_pre.contradicted) == 1
    assert res_pre.labeling.get("pre_verified_figures") == 1
    assert len(sent_to_llm) == 1 and "FY25" in sent_to_llm[0][1]

