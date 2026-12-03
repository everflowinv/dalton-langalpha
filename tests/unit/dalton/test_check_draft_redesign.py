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

    # --- Scenario C: Shared oversized cited source packs across figures by slice position ---
    huge_filler = "".join(f"第{k:03d}段公司年报行业与治理结构通用描述，不包含核心营收数据。" for k in range(600))
    prov_shared_huge = {"P-BIG": {"body": f"年报开头。{huge_filler} 财务附注：指标A 10 亿元，指标B 20 亿元，指标C 30 亿元。"}}
    draft_shared = (
        "## 财务\n\n"
        "指标A 为 11 亿元 [引用1]。\n"
        "指标B 为 21 亿元 [引用1]。\n"
        "指标C 为 31 亿元 [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: prov:P-BIG\n"
    )
    shared_figs = extract_figures(draft_shared)
    assert len(shared_figs) == 3
    shared_items = [(i, f, retrieve_candidate_sources(f, provenance_records=prov_shared_huge)) for i, f in enumerate(shared_figs)]
    single_slices = _split_judge_batches_by_budget([shared_items[0]], max_items=50, section_title="财务")
    packed_batches = _split_judge_batches_by_budget(shared_items, max_items=50, section_title="财务")
    assert len(single_slices) > 1
    assert len(packed_batches) < len(single_slices) * 3, (
        f"Shared oversized cited source should pack across figures by slice, got {len(packed_batches)} vs {len(single_slices) * 3}"
    )
    for b in packed_batches:
        idxs = [it[0] for it in b]
        assert len(idxs) == len(set(idxs)), "Same figure index must never appear twice in one batch"
        bp, _ = _build_judge_batch_payload(b, section_title="财务")
        assert _estimate_json_tokens(json.dumps(bp, ensure_ascii=False)) <= _JUDGE_BATCH_TOKEN_BUDGET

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
    # Give enough time for subprocess extract/match, then set deadline tightly inside assist_json via deadline arg
    # Wait: use a short draft of 6 sections with concurrency=1 and deadline=now+0.5s after warm extract
    small_draft = "\n".join(f"## 第{i}节\nFY2025 指标{i} 为 {10 + i} 亿元。\n" for i in range(1, 7))
    monkeypatch.setattr(
        audit_mod,
        "run_in_heavy_subprocess",
        create_autospec(
            audit_mod.run_in_heavy_subprocess,
            side_effect=lambda fn, *a, **kw: fn(*a, **{k: v for k, v in kw.items() if k not in ("timeout_s", "deadline", "label")}),
        ),
    )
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
