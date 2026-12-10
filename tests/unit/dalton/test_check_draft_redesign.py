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
    from harness.agent.backends.sandbox import SandboxBackend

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
    from harness.agent.backends.sandbox import SandboxBackend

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
            sent_txt = str(f.get("sentence") or "")
            sent_to_llm.append((f["raw"], sent_txt))
            if "FY27E" in sent_txt:
                items.append({
                    "id": f["id"],
                    "verdict": "supported",
                    "matched_source_id": "model/m.xlsx#IS!C2",
                    "quote": payload["candidate_sources_pool"][0]["text"],
                    "quote_number_raw": "123060.0",
                    "explanation": "FY27E 营业收入一致",
                })
            else:
                items.append({
                    "id": f["id"],
                    "verdict": "contradicted",
                    "conflict_type": "period_mismatch",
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
    # R13: explicit model cells ALWAYS enter LLM judge batch (never bypassed); FY27E verifies & FY25 contradicts!
    assert res_pre.matched == 1
    assert len(res_pre.contradicted) == 1
    assert len(sent_to_llm) == 2
    assert any("FY27E" in s for _, s in sent_to_llm) and any("FY25" in s for _, s in sent_to_llm)


# ---------------------------------------------------------------------------
# R12: Zero false verifications, formula & cross-entity recall, HK orig FP fix,
#      and latency optimizations (all doubles via create_autospec)
# ---------------------------------------------------------------------------


def test_r12_dfdq_e08_date_period_mismatch_never_false_verifies() -> None:
    """r11 DFDQ E-08 (F-099) shape: balance-sheet as-of date mismatch
    ('存货 312.61 亿元（截至 2025 年 12 月 31 日）' vs '截至2026-09-30合同负债466.74亿元、存货312.61亿元')
    MUST stay contradicted when model says contradicted, and MUST downgrade to uncertain (NEVER verified)
    even if model mistakenly returns supported."""
    from src.dalton.publish.audit import verify_llm_judge_verdict

    draft = (
        "## 公司与商业模式\n\n"
        "截至 2026 年 9 月 30 日，公司合并资产负债表持有合同负债 466.74 亿元与存货 312.61 亿元（截至 2025 年 12 月 31 日） [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-20261130-01\n"
    )
    figs = extract_figures(draft)
    fig_liab, fig_inv = figs[0], figs[1]
    assert fig_liab.raw == "466.74 亿元" and fig_inv.raw == "312.61 亿元"
    cands = [{
        "source_id": "E-20261130-01",
        "ref": "evidence:E-20261130-01",
        "kind": "evidence",
        "text": "截至2026-09-30合同负债466.74亿元、存货312.61亿元",
        "is_cited": True,
    }]

    # 1. Model outputs contradicted -> MUST stay contradicted (never flipped to verified)
    b_con, det_con = verify_llm_judge_verdict(
        fig_inv,
        {
            "verdict": "contradicted",
            "matched_source_id": "E-20261130-01",
            "quote": "截至2026-09-30合同负债466.74亿元、存货312.61亿元",
            "quote_number_raw": "312.61亿元",
            "metric": "存货",
            "period": "2025-12-31",
            "explanation": "草稿将存货归属截至 2025-12-31，但来源明确记载为截至 2026-09-30",
        },
        cands,
    )
    assert b_con == "contradicted", f"DFDQ E-08 date mismatch must stay contradicted: {(b_con, det_con)}"

    # 2. Even if model wrongly outputs supported -> MUST NOT verify (downgrades to uncertain)
    b_sup, det_sup = verify_llm_judge_verdict(
        fig_inv,
        {
            "verdict": "supported",
            "matched_source_id": "E-20261130-01",
            "quote": "截至2026-09-30合同负债466.74亿元、存货312.61亿元",
            "quote_number_raw": "312.61亿元",
            "metric": "存货",
            "period": "2025-12-31",
            "explanation": "matched",
        },
        cands,
    )
    assert b_sup == "uncertain", f"Date mismatch on supported must NEVER verify: {(b_sup, det_sup)}"

    # 3. Adjacent same-date figure (466.74 亿元, 2026-09-30 vs 2026-09-30) still verifies cleanly
    b_ok, _ = verify_llm_judge_verdict(
        fig_liab,
        {
            "verdict": "supported",
            "matched_source_id": "E-20261130-01",
            "quote": "截至2026-09-30合同负债466.74亿元",
            "quote_number_raw": "466.74亿元",
            "metric": "合同负债",
            "period": "2026-09-30",
            "explanation": "exact match",
        },
        cands,
    )
    assert b_ok == "verified"


def test_r12_crwd_e10_gaap_vs_nongaap_caliber_mismatch_never_false_verifies() -> None:
    """r11 CRWD E-10 (F-044) shape: accounting basis mismatch ('Non-GAAP 订阅毛利率达到 77.8%' vs
    'GAAP 订阅毛利率 77.8%') MUST stay contradicted on contradicted, MUST NOT verify on supported,
    and same-unit same-value contradicted NEVER flips to verified."""
    from src.dalton.publish.audit import verify_llm_judge_verdict

    draft = (
        "## 公司与商业模式\n\n"
        "2Q27 订阅收入占总收入的 95.2%，Non-GAAP 订阅毛利率达到 77.8% [引用2]。\n\n"
        "## 引用\n"
        "[引用2]: evidence:E-20261120-02\n"
    )
    fig_gm = extract_figures(draft)[1]
    assert fig_gm.raw == "77.8%" and fig_gm.period == "2Q27"
    cands = [{
        "source_id": "E-20261120-02",
        "ref": "evidence:E-20261120-02",
        "kind": "evidence",
        "text": "2Q27 GAAP 订阅毛利率 77.8%",
        "is_cited": True,
    }]

    # 1. Model outputs contradicted -> stays contradicted (never flipped to verified)
    b_con, det_con = verify_llm_judge_verdict(
        fig_gm,
        {
            "verdict": "contradicted",
            "matched_source_id": "E-20261120-02",
            "quote": "2Q27 GAAP 订阅毛利率 77.8%",
            "quote_number_raw": "77.8%",
            "metric": "Non-GAAP 订阅毛利率",
            "period": "2Q27",
            "explanation": "草稿写 Non-GAAP 订阅毛利率 77.8%，但来源原文为 GAAP 订阅毛利率 77.8%",
        },
        cands,
    )
    assert b_con == "contradicted", f"CRWD E-10 basis conflict must stay contradicted: {(b_con, det_con)}"

    # 2. Even if model mistakenly outputs supported -> rejected as uncertain (NEVER verified)
    b_sup, det_sup = verify_llm_judge_verdict(
        fig_gm,
        {
            "verdict": "supported",
            "matched_source_id": "E-20261120-02",
            "quote": "2Q27 GAAP 订阅毛利率 77.8%",
            "quote_number_raw": "77.8%",
            "metric": "Non-GAAP 订阅毛利率",
            "period": "2Q27",
            "explanation": "matched",
        },
        cands,
    )
    assert b_sup == "uncertain", f"GAAP vs Non-GAAP mismatch on supported must NEVER verify: {(b_sup, det_sup)}"

    # 3. Same-unit same-value contradicted without explicit basis/period conflict -> uncertain (NEVER verified)
    fig_peer = extract_figures("2Q27 公司营业利润率 25.3%。\n")[0]
    b_same, _ = verify_llm_judge_verdict(
        fig_peer,
        {
            "verdict": "contradicted",
            "matched_source_id": "E-P",
            "quote": "2Q27 同业公司营业利润率 25.3%。",
            "quote_number_raw": "25.3%",
            "explanation": "25.3% 属于同业而非本公司",
        },
        [{"source_id": "E-P", "kind": "evidence", "text": "2Q27 同业公司营业利润率 25.3%。"}],
    )
    assert b_same == "uncertain"


def test_r12_three_formula_misses_hk_e09_dfdq_e04_crwd_e09() -> None:
    """r11 formula miss shapes across all 3 drafts:
    1) HK E-09 (F-126): ARPU / divide (178.71 亿元 / 4.173 亿 = 42.83 元 != 32.8 元);
    2) DFDQ E-04 (F-005): JSON snake_case key unit suffix (`_hkd_mn`: 49558.3 -> 495.58 亿港元 != 459.58 亿港元)
       + multiply formula (14.33 港元 * 3,458.36 百万股 = 495.58 亿港元) + F-003 shares & F-004 FX pair guards;
    3) CRWD E-09 (F-166): range hyphen endpoint (`3.43亿美元-3.47亿美元`) + draft premise operand (`source_id='draft'`)."""
    from src.dalton.publish.audit import verify_llm_judge_verdict

    # --- 1. HK E-09: ARPU divide (178.71 / 4.173 = 42.83 元 vs draft 32.8 元) ---
    fig_arpu = extract_figures("3Q26 收入 178.71 亿元，每 DAU 季度线上营销收入由 3Q25 的 48.3 元降至 32.8 元。\n")[2]
    assert fig_arpu.raw == "32.8 元"
    cand_arpu = [{"source_id": "E-KS", "kind": "evidence", "text": "3Q26 线上营销收入 178.71 亿元，平均 DAU 为 4.173 亿。"}]
    for f_name in ("divide", "ratio"):
        b_arpu, det_arpu = verify_llm_judge_verdict(
            fig_arpu,
            {
                "verdict": "contradicted",
                "formula": f_name,
                "quote_number_raw": None,
                "operands": [
                    {"source_id": "E-KS", "quote": "3Q26 线上营销收入 178.71 亿元", "quote_number_raw": "178.71 亿元"},
                    {"source_id": "E-KS", "quote": "平均 DAU 为 4.173 亿", "quote_number_raw": "4.173 亿"},
                ],
                "explanation": "178.71 亿元 / 4.173 亿 = 42.8 元，而非草稿 32.8 元",
            },
            cand_arpu,
        )
        assert b_arpu == "contradicted", f"HK E-09 ({f_name}) must be contradicted: {(b_arpu, det_arpu)}"

    # Bare same-scale operands (exact r11 log shape: 178.71 / 4.173)
    cand_bare = [{"source_id": "E-KS2", "kind": "evidence", "text": "3Q26 广告 178.71（亿），DAU 4.173（亿）。"}]
    b_bare, det_bare = verify_llm_judge_verdict(
        fig_arpu,
        {
            "verdict": "contradicted",
            "formula": "ratio",
            "quote_number_raw": None,
            "operands": [
                {"source_id": "E-KS2", "quote": "3Q26 广告 178.71", "quote_number_raw": "178.71"},
                {"source_id": "E-KS2", "quote": "DAU 4.173", "quote_number_raw": "4.173"},
            ],
            "explanation": "178.71 / 4.173 = 42.83 元 != 32.8 元",
        },
        cand_bare,
    )
    assert b_bare == "contradicted", f"Bare same-scale ARPU divide conflict failed: {(b_bare, det_bare)}"

    # --- 2. DFDQ E-04: JSON `_hkd_mn` unit suffix + multiply formula + F-003/F-004 guards ---
    fig_mcap = extract_figures("截至 2026 年 11 月 30 日，港股隐含总市值为 459.58 亿港元。\n")[0]
    cand_json = [{"source_id": "E-20261130-05", "kind": "evidence", "text": '{"h_anchored_market_cap_hkd_mn": 49558.3}'}]
    b_json, det_json = verify_llm_judge_verdict(
        fig_mcap,
        {
            "verdict": "contradicted",
            "matched_source_id": "E-20261130-05",
            "quote": '"h_anchored_market_cap_hkd_mn": 49558.3',
            "quote_number_raw": "49558.3",
            "explanation": "来源为 49,558.3 百万港元即 495.58 亿港元，非 459.58 亿港元",
        },
        cand_json,
    )
    assert b_json == "contradicted", f"DFDQ E-04 JSON _hkd_mn conflict failed: {(b_json, det_json)}"

    cand_mul = [
        {"source_id": "E-PX", "kind": "evidence", "text": "2026-11-30 基准价 14.33 港元，公司 A+H 总股本 3,458.36 百万股。"}
    ]
    b_mul, det_mul = verify_llm_judge_verdict(
        fig_mcap,
        {
            "verdict": "contradicted",
            "formula": "multiply",
            "quote_number_raw": None,
            "operands": [
                {"source_id": "E-PX", "quote": "基准价 14.33 港元", "quote_number_raw": "14.33 港元"},
                {"source_id": "E-PX", "quote": "总股本 3,458.36 百万股", "quote_number_raw": "3,458.36 百万股"},
            ],
            "explanation": "14.33 港元 * 3,458.36 百万股 = 495.58 亿港元 != 459.58 亿港元",
        },
        cand_mul,
    )
    assert b_mul == "contradicted", f"DFDQ E-04 multiply conflict failed: {(b_mul, det_mul)}"

    # F-003 (3,458.36 百万股 in currency-mentioning source) & F-004 (FX pair CNY/HKD = 1.1767)
    figs_l5 = extract_figures("公司 A+H 总股本为 3,458.36 百万股，当日即期汇率 CNY/HKD 为 1.1767。\n")
    b_f3, _ = verify_llm_judge_verdict(
        figs_l5[0],
        {"verdict": "supported", "matched_source_id": "E-PX", "quote": "公司 A+H 总股本 3,458.36 百万股", "quote_number_raw": "3,458.36 百万"},
        cand_mul,
    )
    assert b_f3 == "verified", "Share count 百万股 must not inherit currency from nearby 港元"
    b_f4, _ = verify_llm_judge_verdict(
        figs_l5[1],
        {"verdict": "supported", "matched_source_id": "E-FX", "quote": "即期汇率 CNY/HKD = 1.1767", "quote_number_raw": "1.1767"},
        [{"source_id": "E-FX", "kind": "evidence", "text": "2026-11-30 即期汇率 CNY/HKD = 1.1767"}],
    )
    assert b_f4 == "verified", "FX pair CNY/HKD must not attach CNY currency unit to exchange rate"

    # --- 3. CRWD E-09: range hyphen endpoint + draft premise operand ---
    sent_crwd = (
        "据此，我们取 3.75 亿美元作为 3Q27 财报匹配市场高预期的检验基准，"
        "该数值较指引上限高出约 18.1%（推导细节见附注）[假设]。\n"
    )
    fig_181 = extract_figures(sent_crwd)[1]
    assert fig_181.raw == "18.1%"
    cand_crwd = [{
        "source_id": "E-20261120-09",
        "kind": "evidence",
        "text": "2027财年Q3指引如下：a. 年度经常性收入区间为**61.84亿美元-61.88亿美元**，同比增长26%，对应净新增ARR区间为**3.43亿美元-3.47亿美元**，同比增长29%-31%",
    }]
    b_crwd, det_crwd = verify_llm_judge_verdict(
        fig_181,
        {
            "verdict": "contradicted",
            "formula": "variance",
            "quote_number_raw": None,
            "operands": [
                {"source_id": "draft", "quote": "我们取 3.75 亿美元作为 3Q27 财报匹配市场高预期的检验基准", "quote_number_raw": "3.75 亿美元"},
                {"source_id": "E-20261120-09", "quote": "对应净新增ARR区间为**3.43亿美元-3.47亿美元**", "quote_number_raw": "3.47亿美元"},
            ],
            "explanation": "(3.75 - 3.47) / 3.47 = 8.1%，而非草稿写的 18.1%",
        },
        cand_crwd,
    )
    assert b_crwd == "contradicted", f"CRWD E-09 range-endpoint + draft-premise conflict failed: {(b_crwd, det_crwd)}"

    # Guard: draft operand is NEVER allowed to verify via `derived`
    b_no_self_ver, _ = verify_llm_judge_verdict(
        extract_figures("我们取 3.75 亿美元作为检验基准，较指引上限高出约 8.1%。\n")[1],
        {
            "verdict": "derived",
            "formula": "variance",
            "quote_number_raw": None,
            "operands": [
                {"source_id": "draft", "quote": "我们取 3.75 亿美元作为检验基准", "quote_number_raw": "3.75 亿美元"},
                {"source_id": "E-20261120-09", "quote": "对应净新增ARR区间为**3.43亿美元-3.47亿美元**", "quote_number_raw": "3.47亿美元"},
            ],
            "explanation": "self-verify attempt",
        },
        cand_crwd,
    )
    assert b_no_self_ver == "uncertain"


def test_r12_hk_e10_meta_fwd_pe_recall_beats_dim_incompatible_and_alphabet() -> None:
    """r11 HK E-10 (F-265) shape: Meta NTM P/E 17.3 倍 with broken prov citation recalls
    `Comparable Companies!I12` (META Fwd P/E 15.7 x, period=3Q26) inside limit=8 ahead of
    Meta's dimension-incompatible Margin cells and Alphabet's 17.3 x."""
    from src.dalton.publish.match import retrieve_candidate_sources

    draft = (
        "## 行业与竞争\n\n"
        "全球坐标对照：Meta（毛利率 81.0%、OPM 37.8%、NTM P/E 17.3 倍）与 Alphabet（OPM 33.3%、NTM P/E 17.3 倍） [引用46]。\n\n"
        "## 引用\n"
        "[引用46]: prov:peers_usd_20261123\n"
    )
    figs = extract_figures(draft)
    fig_meta_pe = next(f for f in figs if f.raw == "17.3 倍" and f.period == "NTM")
    model_cells: dict[str, dict[str, Any]] = {
        "model/1024.HK.xlsx#Comparable Companies!G12": {"row_label": "META / Meta Platforms, Inc. (3Q26)", "col_label": "Gross Margin (%)", "metric": "META / Meta Platforms, Inc. (3Q26)", "period": "3Q26", "value": 0.81, "unit": "pct", "stored_as_ratio": True},
        "model/1024.HK.xlsx#Comparable Companies!H12": {"row_label": "META / Meta Platforms, Inc. (3Q26)", "col_label": "Op Margin (%)", "metric": "META / Meta Platforms, Inc. (3Q26)", "period": "3Q26", "value": 0.378, "unit": "pct", "stored_as_ratio": True},
        "model/1024.HK.xlsx#Comparable Companies!I12": {"row_label": "META / Meta Platforms, Inc. (3Q26)", "col_label": "Fwd P/E (x)", "metric": "META / Meta Platforms, Inc. (3Q26)", "period": "3Q26", "value": 15.7, "unit": "x", "stored_as_ratio": False},
        "model/1024.HK.xlsx#Comparable Companies!I13": {"row_label": "GOOGL / Alphabet Inc. (3Q26)", "col_label": "Fwd P/E (x)", "metric": "GOOGL / Alphabet Inc. (3Q26)", "period": "3Q26", "value": 17.3, "unit": "x", "stored_as_ratio": False},
    }
    for row_i, peer in enumerate(("Tencent", "Bilibili", "PDD", "Alibaba", "Snap", "Baidu", "JD", "NetEase"), start=14):
        model_cells[f"model/1024.HK.xlsx#Comparable Companies!I{row_i}"] = {
            "row_label": f"{peer} (3Q26)", "col_label": "Fwd P/E (x)", "metric": f"{peer} (3Q26)",
            "period": "3Q26", "value": 12.0 + row_i * 0.1, "unit": "x", "stored_as_ratio": False,
        }
    cands = retrieve_candidate_sources(fig_meta_pe, model_cells=model_cells, limit=8)
    cids = [c["source_id"] for c in cands]
    assert "model/1024.HK.xlsx#Comparable Companies!I12" in cids, f"Meta Fwd P/E must be recalled: {cids}"
    assert cids[0] == "model/1024.HK.xlsx#Comparable Companies!I12", f"Meta Fwd P/E should rank #1: {cids}"


def test_r12_hk_orig_ten_exempt_model_cell_false_positives_eliminated() -> None:
    """r11 HK orig 10 false conflicts shape (F-724/725/733/760/780/800/1351/1449/1455/1459):
    when an `[假设]` figure shares a sentence or table cell with a model-cell citation belonging
    to a DIFFERENT figure/metric (or is a price-band range around a scalar model cell),
    `_check_cited_model_conflict` MUST NOT fabricate `contradicted`, while a genuine same-metric
    conflict (`WACC 10% [假设] [引用1]` vs `WACC 12%`) still returns `contradicted`."""
    from src.dalton.publish.audit import verify_llm_judge_verdict

    # 1. F-1351: Target net debt weight 0% in same sentence as WACC 12.73% [引用186] -> B21 (Active WACC 12.73%)
    draft_wacc = (
        "## 附录\n\n"
        "净现金公司目标净债务权重 0%（不虚增债务税盾），得出基准 WACC 12.73% [引用186]。\n\n"
        "## 引用\n"
        "[引用186]: model:model/1024.HK-model-v02.xlsx#DCF Inputs!B21\n"
    )
    fig_0pct = extract_figures(draft_wacc)[0]
    assert fig_0pct.raw == "0%"
    cand_b21 = [{
        "source_id": "model/1024.HK-model-v02.xlsx#DCF Inputs!B21",
        "kind": "model",
        "text": "model:model/1024.HK-model-v02.xlsx#DCF Inputs!B21 | 行头: Active WACC (Used in DCF) | 指标: Active WACC (Used in DCF) | 数值: 12.73% (raw 0.1273)",
        "cell_value": 0.1273,
        "cell_unit": "pct",
        "stored_as_ratio": True,
        "metric": "Active WACC (Used in DCF)",
        "is_cited": True,
    }]
    b_0, _ = verify_llm_judge_verdict(
        fig_0pct,
        {"verdict": "exempt", "metric": "目标净债务权重假设", "quote_number_raw": None, "explanation": "作者资本结构假设"},
        cand_b21,
    )
    assert b_0 != "contradicted", "Unrelated 0% assumption must not conflict with WACC 12.73% cell"

    # 2. F-760: Price band 10.92–12.81 [假设] in same table cell as 11.86 [引用7] -> B22 (11.8647 HKD)
    draft_band = (
        "## 财务预测与估值\n\n"
        "| 情景 | 除息目标价与价带（港元） |\n"
        "| --- | --- |\n"
        "| 悲观 | 11.86 [引用7]（价带 10.92–12.81 [假设]） |\n\n"
        "## 引用\n"
        "[引用7]: model:model/1024.HK-model-v02.xlsx#Valuation Summary!B22\n"
    )
    figs_band = extract_figures(draft_band)
    fig_band = next(f for f in figs_band if "10.92" in f.raw)
    cand_b22 = [{
        "source_id": "model/1024.HK-model-v02.xlsx#Valuation Summary!B22",
        "kind": "model",
        "text": "model:model/1024.HK-model-v02.xlsx#Valuation Summary!B22 | 行头: SOTP Implied Ex-Div Value per Diluted Share (HKD) | 指标: SOTP Implied Ex-Div Value per Diluted Share (HKD) | 数值: 11.864668 HKD",
        "cell_value": 11.864668,
        "cell_unit": "HKD",
        "cell_currency": "HKD",
        "stored_as_ratio": False,
        "metric": "SOTP Implied Ex-Div Value per Diluted Share (HKD)",
        "is_cited": True,
    }]
    b_band, _ = verify_llm_judge_verdict(
        fig_band,
        {"verdict": "exempt", "metric": "悲观价带", "quote_number_raw": None, "explanation": "±8% 价带假设"},
        cand_b22,
    )
    assert b_band != "contradicted", "±8% price band range must not conflict with point target cell B22"

    # 3. F-1459: Upgraded hypothetical SOTP 14.82 港元 in sentence already containing model base 11.86 港元 [引用7]
    draft_upg = (
        "## 附录\n\n"
        "在当前悲观除息 SOTP 11.86 港元基础上 [引用7]，核心盈利上修贡献 +1.67 港元，合计重估悲观除息 SOTP = 14.82 港元。\n\n"
        "## 引用\n"
        "[引用7]: model:model/1024.HK-model-v02.xlsx#Valuation Summary!B22\n"
    )
    figs_upg = extract_figures(draft_upg)
    fig_1482 = next(f for f in figs_upg if f.raw == "14.82 港元")
    b_upg, _ = verify_llm_judge_verdict(
        fig_1482,
        {"verdict": "exempt", "metric": "升级路径重估悲观除息 SOTP", "quote_number_raw": None, "explanation": "假设重估"},
        cand_b22,
    )
    assert b_upg != "contradicted", "Hypothetical upgraded SOTP must not conflict when 11.86 in same sentence matches B22"

    # 4. Regression guard: genuine conflict WACC 10% [假设] [引用1] vs B5 (WACC 12%) STILL contradicts
    draft_real = "## 估值\n\nWACC 10% [假设] [引用1]。\n\n## 引用\n[引用1]: model:model/dcf.xlsx#Summary!B5\n"
    fig_real = extract_figures(draft_real)[0]
    cand_b5 = [{
        "source_id": "model/dcf.xlsx#Summary!B5",
        "kind": "model",
        "text": "model:model/dcf.xlsx#Summary!B5 | 行头: WACC | 指标: WACC | 数值: 12% (raw 0.12)",
        "cell_value": 0.12,
        "cell_unit": "pct",
        "stored_as_ratio": True,
        "metric": "WACC",
        "is_cited": True,
    }]
    b_real, _ = verify_llm_judge_verdict(
        fig_real,
        {"verdict": "exempt", "metric": "WACC", "quote_number_raw": None, "explanation": "作者假设"},
        cand_b5,
    )
    assert b_real == "contradicted"


@pytest.mark.asyncio
async def test_r12_speedups_dedup_preverify_facts_batch_cap_and_ref_dedup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify r12 latency optimizations without sacrificing accuracy:
    1) Intra-draft exact duplicate footnoted figures call assist_json once and independently verify all occurrences;
    2) Structured `f:` facts ledger citations mechanically pre-verify without calling LLM;
    3) Range `has_value_match` avoids full-file chunk explosion on long cited evidence;
    4) Shared `Ref(...)` attachment bodies across multiple E-xx deduplicate in batch payload;
    5) Multi-source batches (`pool_len >= 2`) cap at `<= 16` figures and `stage_timings_ms` is recorded."""
    from src.dalton.publish.audit import _build_judge_batch_payload, _split_judge_batches_by_budget
    from src.dalton.publish.match import SourceParseCache, retrieve_candidate_sources

    # 1 + 2: Same-context intra-draft dedup (within identical section & context_prefix) + explicit model cell enters LLM
    model_cells_pre2 = {
        "model/m.xlsx#BS!C5": {
            "value": 99848.0,
            "unit": "CNY_mn",
            "currency": "CNY",
            "stored_as_ratio": False,
            "period": "3Q26",
            "metric": "基础净现金",
            "row_label": "基础净现金",
            "col_label": "3Q26",
            "recalculated": True,
            "from_xlsx": True,
        }
    }
    thesis_doc = {
        "evidence": [
            {"id": "E-REV", "period": "2Q27", "fact": "2Q27 营业收入 14.71 亿美元。", "figures": []},
        ]
    }
    draft = (
        "## 摘要\n\n"
        "2Q27 公司总收入 14.71 亿美元 [引用1]。\n"
        "2Q27 公司总收入 14.71 亿美元 [引用1]。\n"
        "3Q26 基础净现金 998.48 亿元 [引用2]。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-REV\n"
        "[引用2]: model:model/m.xlsx#BS!C5\n"
    )
    judged_raws: list[str] = []

    async def _judge_dedup(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        items = []
        pool_map = {p["source_id"]: p["text"] for p in payload["candidate_sources_pool"]}
        for f in payload["figures"]:
            judged_raws.append(f["raw"])
            if f["raw"] == "14.71 亿美元":
                items.append({
                    "id": f["id"],
                    "verdict": "supported",
                    "matched_source_id": "E-REV",
                    "quote": "2Q27 营业收入 14.71 亿美元。",
                    "quote_number_raw": "14.71 亿美元",
                    "metric": "公司总收入",
                    "period": "2Q27",
                    "explanation": "exact match",
                })
            else:
                items.append({
                    "id": f["id"],
                    "verdict": "supported",
                    "matched_source_id": "model/m.xlsx#BS!C5",
                    "quote": pool_map["model/m.xlsx#BS!C5"],
                    "quote_number_raw": "99848.0",
                    "metric": "基础净现金",
                    "period": "3Q26",
                    "explanation": "exact model cell match",
                })
        return AssistResult(ok=True, data={"items": items}, model="m")

    monkeypatch.setattr(audit_mod, "assist_json", create_autospec(assist_json, side_effect=_judge_dedup))
    res = await aaudit_draft(
        draft,
        thesis_doc=thesis_doc,
        model_cells=model_cells_pre2,
        use_llm_judge=True,
        user_id="local-dev-user",
    )
    assert res.matched == 3
    assert judged_raws == ["14.71 亿美元", "998.48 亿元"], f"Expected same-context dedup + model cell in LLM, got {judged_raws}"
    assert res.labeling.get("dedup_reused_figures") == 1
    assert isinstance(res.labeling.get("stage_timings_ms"), dict)
    assert "llm_judge_ms" in res.labeling["stage_timings_ms"]

    # 3: Range has_value_match prevents full-file chunk explosion on long cited evidence
    long_body = ("其他说明文字与表格背景。" * 400) + "\n3Q27 NNARR 区间为 3.43亿美元-3.47亿美元。\n" + ("附注说明。" * 400)
    fig_rng = extract_figures("## 估值\n\n3Q27 NNARR 指引为 3.43 亿至 3.47 亿美元 [引用1]。\n\n## 引用\n[引用1]: evidence:E-RNG\n")[0]
    cache = SourceParseCache()
    assert cache.has_value_match(long_body, fig_rng) is True
    cands_rng = retrieve_candidate_sources(
        fig_rng,
        thesis_doc={"evidence": [{"id": "E-RNG", "period": "3Q27", "fact": "3Q27 指引", "source": {"ref": {"path": "sources/q3.md"}}}]},
        evidence_ref_bodies={"sources/q3.md": long_body},
        source_cache=cache,
    )
    assert len(cands_rng) == 1, f"Matched range must stay a single window, not explode into chunks: {len(cands_rng)}"

    # 4: Cross-source_id Ref(...) dedup in batch payload
    shared_ref = "财报正文详细披露数据与附注说明内容。" * 50
    f1 = extract_figures("2Q27 收入 10 亿元。\n")[0]
    f2 = extract_figures("2Q27 利润 5 亿元。\n")[0]
    payload_ref, _ = _build_judge_batch_payload(
        [
            (0, f1, [{"source_id": "E-1", "kind": "evidence", "text": f"摘要A | Ref(sources/10q.md): {shared_ref}"}]),
            (1, f2, [{"source_id": "E-2", "kind": "evidence", "text": f"摘要B | Ref(sources/10q.md): {shared_ref}"}]),
        ],
        section_title="财务",
    )
    pool_by_sid = {p["source_id"]: p for p in payload_ref["candidate_sources_pool"]}
    assert pool_by_sid["E-2"].get("same_text_as_source_id") == "E-1"
    assert "摘要B" in pool_by_sid["E-2"]["text"]
    assert len(pool_by_sid["E-2"]["text"]) < 100

    # 5: Multi-source batch cap (pool_len >= 2 caps at <= 16 figures)
    multi_items = [
        (i, f1, [
            {"source_id": "E-A", "kind": "evidence", "text": "来源 A 数据"},
            {"source_id": "E-B", "kind": "evidence", "text": "来源 B 数据"},
        ])
        for i in range(40)
    ]
    multi_batches = _split_judge_batches_by_budget(multi_items, max_items=50, section_title="估值与赔率")
    assert all(len(b) <= 16 for b in multi_batches), f"Multi-source batches must cap <= 16: {[len(b) for b in multi_batches]}"


# ---------------------------------------------------------------------------
# R13: Closing all review-constructed false-verification paths (zero false verifications)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r13_item1_explicit_model_cell_never_bypasses_llm_and_checks_as_of_date(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R13 #1: Explicit model cell citations MUST enter the LLM judge batch (never bypass via
    same-value + shared-alias + same-FY), and conflicting as-of dates between draft and model cell
    MUST NEVER verify."""
    from src.dalton.publish.audit import verify_llm_judge_verdict

    # 1. Different entity (draft 美团 vs cell row_label 京东营收), same value + shared `revenue` alias + same FY25
    draft = (
        "## 财务分析\n\n"
        "FY25 美团营业收入为 100.0 亿元 [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: model:model/peers.xlsx#Comp!C4\n"
    )
    model_cells = {
        "model/peers.xlsx#Comp!C4": {
            "value": 10000.0,
            "unit": "CNY_mn",
            "currency": "CNY",
            "stored_as_ratio": False,
            "period": "FY2025",
            "metric": "京东营收",
            "row_label": "京东营收",
            "col_label": "FY25",
            "recalculated": True,
            "from_xlsx": True,
        }
    }
    sent_to_llm: list[str] = []

    async def _judge_entity(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        items = []
        cell_txt = payload["candidate_sources_pool"][0]["text"]
        for f in payload["figures"]:
            sent_to_llm.append(f["raw"])
            items.append({
                "id": f["id"],
                "verdict": "contradicted",
                "conflict_type": "semantic_mismatch",
                "matched_source_id": "model/peers.xlsx#Comp!C4",
                "quote": cell_txt,
                "quote_number_raw": "10000.0",
                "explanation": "草稿写美团营收，模型单元格行头为京东营收，主体错配",
            })
        return AssistResult(ok=True, data={"items": items}, model="m")

    monkeypatch.setattr(audit_mod, "assist_json", create_autospec(assist_json, side_effect=_judge_entity))
    res = await aaudit_draft(draft, model_cells=model_cells, use_llm_judge=True, user_id="local-dev-user")
    assert sent_to_llm == ["100.0 亿元"], "Explicit model cell MUST enter LLM batch, never mechanically bypass"
    assert res.matched == 0, f"Cross-entity model cell must NEVER verify: {res.to_dict()}"

    # 2. Both sides parse as-of date (2025-06-30 vs 2025-12-31) with same FY25 -> MUST NOT verify even on `supported`
    draft_dt = (
        "## 资产负债表\n\n"
        "FY25 存货为 312.61 亿元（截至 2025 年 6 月 30 日） [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: model:model/bs.xlsx#BS!C8\n"
    )
    fig_dt = extract_figures(draft_dt)[0]
    cand_dt = [{
        "source_id": "model/bs.xlsx#BS!C8",
        "kind": "model",
        "text": "model:model/bs.xlsx#BS!C8 | 行头: 存货 | 列头: FY25 (2025-12-31) | 指标: 存货 | 期间: FY2025 | 数值: 312.61 CNY_100mn",
        "cell_value": 312.61,
        "cell_unit": "CNY_100mn",
        "cell_currency": "CNY",
        "stored_as_ratio": False,
        "period": "FY2025",
        "raw_period": "FY2025",
        "row_label": "存货",
        "col_label": "FY25 (2025-12-31)",
        "metric": "存货",
        "is_cited": True,
    }]
    b_dt, _ = verify_llm_judge_verdict(
        fig_dt,
        {
            "verdict": "supported",
            "matched_source_id": "model/bs.xlsx#BS!C8",
            "quote": "数值: 312.61 CNY_100mn",
            "quote_number_raw": "312.61",
            "explanation": "matched",
        },
        cand_dt,
    )
    assert b_dt == "uncertain", f"Conflicting as-of dates on model cell must NEVER verify: {b_dt}"


@pytest.mark.asyncio
async def test_r13_item2_cross_section_and_context_dedup_never_reuses_verdict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R13 #2: Identical sentences in different sections, under different preceding context paragraphs,
    or in different table rows/cols MUST be judged separately (never reuse verdicts across contexts)."""
    thesis_doc = {
        "evidence": [
            {"id": "E-JD", "period": "FY2025", "fact": "FY25 京东营收 100 亿元；FY25 美团营收 200 亿元。", "figures": []},
        ]
    }
    draft = (
        "## 京东分析\n\n"
        "FY25 公司营业收入 100 亿元 [引用1]。\n\n"
        "## 美团分析\n\n"
        "FY25 公司营业收入 100 亿元 [引用1]。\n\n"
        "## 同业对比\n\n"
        "以下先讨论京东核心业务。\n\n"
        "FY25 公司营业收入 100 亿元 [引用1]。\n\n"
        "以下转而讨论美团核心业务。\n\n"
        "FY25 公司营业收入 100 亿元 [引用1]。\n\n"
        "| 公司 | FY25 营收 |\n"
        "| --- | --- |\n"
        "| 京东 | 100 亿元 [引用1] |\n"
        "| 美团 | 100 亿元 [引用1] |\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-JD\n"
    )
    judged_contexts: list[tuple[str, str, str]] = []

    async def _judge_each(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        items = []
        for f in payload["figures"]:
            sec = str(f.get("section") or "")
            row = str(f.get("table_row") or "")
            ctx = str(f.get("context_prefix") or f.get("context_prefix_append") or "")
            judged_contexts.append((sec, row, ctx))
            is_meituan = ("美团" in row) if row else (("美团" in sec) or ("美团" in ctx))
            if is_meituan:
                items.append({
                    "id": f["id"],
                    "verdict": "contradicted",
                    "conflict_type": "numeric_mismatch",
                    "matched_source_id": "E-JD",
                    "quote": "FY25 美团营收 200 亿元",
                    "quote_number_raw": "200 亿元",
                    "explanation": "美团 FY25 营收应为 200 亿元而非 100 亿元",
                })
            else:
                items.append({
                    "id": f["id"],
                    "verdict": "supported",
                    "matched_source_id": "E-JD",
                    "quote": "FY25 京东营收 100 亿元",
                    "quote_number_raw": "100 亿元",
                    "explanation": "京东 FY25 营收一致",
                })
        return AssistResult(ok=True, data={"items": items}, model="m")

    monkeypatch.setattr(audit_mod, "assist_json", create_autospec(assist_json, side_effect=_judge_each))
    res = await aaudit_draft(draft, thesis_doc=thesis_doc, use_llm_judge=True, user_id="local-dev-user")
    assert len(judged_contexts) == 6, f"All 6 distinct contexts must be judged separately, got {len(judged_contexts)}: {judged_contexts}"
    assert res.matched == 3
    assert len(res.contradicted) == 3
    assert not res.labeling.get("dedup_reused_figures")


def test_r13_item3_contradicted_semantic_mismatch_and_is_cell_never_flip_to_verified() -> None:
    """R13 #3: `contradicted` on semantic mismatch (entity/segment/guidance/caliber), missing `conflict_type`,
    or `is_cell` without real unit conversion MUST NEVER flip to `verified`."""
    from src.dalton.publish.audit import verify_llm_judge_verdict

    fig_seg = extract_figures("3Q26 云业务收入 8.45 亿元。\n")[0]
    cand_grp = [{"source_id": "E-1", "kind": "evidence", "text": "3Q26 集团总收入 845.0 百万元。"}]

    # 1. Structured `conflict_type: "semantic_mismatch"` with unit conversion -> MUST NOT flip to verified
    b_sem, _ = verify_llm_judge_verdict(
        fig_seg,
        {
            "verdict": "contradicted",
            "conflict_type": "semantic_mismatch",
            "matched_source_id": "E-1",
            "quote": "3Q26 集团总收入 845.0 百万元。",
            "quote_number_raw": "845.0 百万元",
            "explanation": "845 百万元是集团整体而非单一业务",
        },
        cand_grp,
    )
    assert b_sem == "uncertain"

    # 2. Missing `conflict_type` even on unit conversion -> MUST NOT flip to verified
    b_none, _ = verify_llm_judge_verdict(
        fig_seg,
        {
            "verdict": "contradicted",
            "matched_source_id": "E-1",
            "quote": "3Q26 集团总收入 845.0 百万元。",
            "quote_number_raw": "845.0 百万元",
            "explanation": "来源不同",
        },
        cand_grp,
    )
    assert b_none == "uncertain"

    # 3. `is_cell=True` with SAME unit/scale and `numeric_mismatch` -> `is_cell` alone MUST NOT flip
    fig_mn = extract_figures("3Q26 实际收入 845.0 百万元。\n")[0]
    cand_cell = [{
        "source_id": "model/m.xlsx#IS!C3",
        "kind": "model",
        "text": "model:model/m.xlsx#IS!C3 | 行头: 管理层指引收入 | 列头: 3Q26 | 数值: 845.0 CNY_mn",
        "cell_value": 845.0,
        "cell_unit": "CNY_mn",
        "cell_currency": "CNY",
        "stored_as_ratio": False,
        "period": "3Q26",
        "metric": "管理层指引收入",
    }]
    b_cell, _ = verify_llm_judge_verdict(
        fig_mn,
        {
            "verdict": "contradicted",
            "conflict_type": "numeric_mismatch",
            "matched_source_id": "model/m.xlsx#IS!C3",
            "quote": "数值: 845.0 CNY_mn",
            "quote_number_raw": "845.0",
            "explanation": "模型单元格为管理层指引而非实际",
        },
        cand_cell,
    )
    assert b_cell == "uncertain"

    # 4. `numeric_mismatch` + unit conversion BUT explanation names guidance/segment semantic conflict -> MUST NOT flip
    b_exp, _ = verify_llm_judge_verdict(
        fig_seg,
        {
            "verdict": "contradicted",
            "conflict_type": "numeric_mismatch",
            "matched_source_id": "E-1",
            "quote": "3Q26 集团总收入 845.0 百万元。",
            "quote_number_raw": "845.0 百万元",
            "explanation": "草稿写分部收入，来源为集团指引口径",
        },
        cand_grp,
    )
    assert b_exp == "uncertain"

    # 5. Pure `numeric_mismatch` + genuine unit conversion + no semantic conflict -> flips to verified
    b_ok, _ = verify_llm_judge_verdict(
        extract_figures("3Q26 集团总收入 8.45 亿元。\n")[0],
        {
            "verdict": "contradicted",
            "conflict_type": "numeric_mismatch",
            "matched_source_id": "E-1",
            "quote": "3Q26 集团总收入 845.0 百万元。",
            "quote_number_raw": "845.0 百万元",
            "explanation": "8.45 亿元与 845.0 百万元数值不同",
        },
        cand_grp,
    )
    assert b_ok == "verified"


def test_r13_item4_accounting_basis_verified_from_raw_text_over_model_fields() -> None:
    """R13 #4: Explicit GAAP/Non-GAAP qualifiers in draft & source raw text MUST take precedence
    over model-supplied `metric` / `quote_metric_raw` fields (which may only supplement when raw text is silent)."""
    from src.dalton.publish.audit import verify_llm_judge_verdict

    fig_ng = extract_figures("2Q27 Non-GAAP 订阅毛利率达到 77.8%。\n")[0]
    cand_g = [{"source_id": "E-1", "kind": "evidence", "text": "公司披露 2Q27 GAAP 订阅毛利率为 77.8%。"}]

    # Model tries to hide GAAP/Non-GAAP conflict by stripping GAAP from `quote` and overwriting `metric`/`quote_metric_raw`
    b_hid, _ = verify_llm_judge_verdict(
        fig_ng,
        {
            "verdict": "supported",
            "matched_source_id": "E-1",
            "quote": "订阅毛利率为 77.8%",
            "quote_number_raw": "77.8%",
            "metric": "GAAP 订阅毛利率",
            "quote_metric_raw": "Non-GAAP 订阅毛利率",
            "explanation": "matched",
        },
        cand_g,
    )
    assert b_hid == "uncertain", "Model-filled fields must NEVER override explicit raw-text GAAP vs Non-GAAP qualifiers"

    # Model-filled field still supplements when draft raw text has NO explicit basis qualifier
    fig_plain = extract_figures("2Q27 订阅毛利率达到 77.8%。\n")[0]
    b_supp, _ = verify_llm_judge_verdict(
        fig_plain,
        {
            "verdict": "supported",
            "matched_source_id": "E-1",
            "quote": "2Q27 GAAP 订阅毛利率为 77.8%",
            "quote_number_raw": "77.8%",
            "metric": "Non-GAAP 订阅毛利率",
            "explanation": "matched",
        },
        cand_g,
    )
    assert b_supp == "uncertain", "Model-filled basis should still act as supplement when raw text is silent"


def test_r13_item5_table_verification_aligns_exact_cell_and_no_cross_table_fallback() -> None:
    """R13 #5: Markdown table verification must align to the exact row & column of the located number,
    read THAT column's header unit & period, refuse to verify on unaligned/ambiguous cells, and NEVER
    fall back to scanning another table's header unit."""
    from src.dalton.publish.audit import verify_llm_judge_verdict

    multi_col_table = (
        "### 经营汇总\n"
        "| 指标 | FY24（百万元） | FY25（亿元） | 占比（%） |\n"
        "| --- | --- | --- | --- |\n"
        "| 业务A | 100 | 200 | 50 |\n"
        "| 业务B | 100 | 100 | 100 |\n"
    )
    cand_tbl = [{
        "source_id": "E-TBL",
        "kind": "evidence",
        "text": multi_col_table,
        "source_full_text": multi_col_table,
    }]

    # 1. Exact column unit & period: `100` in col 1 is FY24 百万元 (= 1 亿元), NOT FY25 and NOT 100 亿元
    fig_fy25_wrong = extract_figures("FY25 业务A收入为 1.00 亿元。\n")[0]
    b_wrong_p, _ = verify_llm_judge_verdict(
        fig_fy25_wrong,
        {
            "verdict": "supported",
            "matched_source_id": "E-TBL",
            "quote": "| 业务A | 100 | 200 | 50 |",
            "quote_number_raw": "100",
            "explanation": "100 百万元 == 1 亿元",
        },
        cand_tbl,
    )
    assert b_wrong_p == "uncertain", "FY24 column cell must NEVER verify an FY25 draft figure"

    # Control: FY24 业务A 1.00 亿元 matches col 1 (FY24 百万元) cleanly
    fig_fy24_ok = extract_figures("FY24 业务A收入为 1.00 亿元。\n")[0]
    b_ok_p, _ = verify_llm_judge_verdict(
        fig_fy24_ok,
        {
            "verdict": "supported",
            "matched_source_id": "E-TBL",
            "quote": "| 业务A | 100 | 200 | 50 |",
            "quote_number_raw": "100",
            "explanation": "FY24 100 百万元 == 1 亿元",
        },
        cand_tbl,
    )
    assert b_ok_p == "verified"

    # 2. Col 3 (`50` under `占比（%）`) inherits `pct`, NOT `百万元` from col 1
    fig_pct_wrong_unit = extract_figures("业务A金额 0.50 亿元。\n")[0]
    b_col3_bad, _ = verify_llm_judge_verdict(
        fig_pct_wrong_unit,
        {
            "verdict": "supported",
            "matched_source_id": "E-TBL",
            "quote": "| 业务A | 100 | 200 | 50 |",
            "quote_number_raw": "50",
            "explanation": "50 百万元",
        },
        cand_tbl,
    )
    assert b_col3_bad == "uncertain", "Percentage column must NOT inherit 百万元 from another column"

    # 3. Ambiguous duplicate value across different columns in `业务B` (`| 业务B | 100 | 100 | 100 |`) -> MUST NOT verify
    fig_ambig = extract_figures("FY25 业务B收入为 100 亿元。\n")[0]
    b_ambig, _ = verify_llm_judge_verdict(
        fig_ambig,
        {
            "verdict": "supported",
            "matched_source_id": "E-TBL",
            "quote": "| 业务B | 100 | 100 | 100 |",
            "quote_number_raw": "100",
            "explanation": "matched",
        },
        cand_tbl,
    )
    assert b_ambig == "uncertain", "Ambiguous quote matching multiple distinct columns must NEVER verify"

    # 4. Broken/unaligned table row MUST NOT fall back to scanning another table's unit and MUST NOT verify
    two_tables = (
        "### 表一（单位：人民币百万元）\n"
        "| 指标 | FY25 |\n"
        "| --- | --- |\n"
        "| 参考项 | 999 |\n\n"
        "### 表二（损坏表格，无表头分隔行）\n"
        "| 业务C | 100 |\n"
    )
    cand_broken_tbl = [{
        "source_id": "E-BRK",
        "kind": "evidence",
        "text": two_tables,
        "source_full_text": two_tables,
    }]
    fig_brk = extract_figures("FY25 业务C收入 1.00 亿元。\n")[0]
    b_brk, _ = verify_llm_judge_verdict(
        fig_brk,
        {
            "verdict": "supported",
            "matched_source_id": "E-BRK",
            "quote": "| 业务C | 100 |",
            "quote_number_raw": "100",
            "explanation": "matched",
        },
        cand_broken_tbl,
    )
    assert b_brk == "uncertain", "Unaligned table row must NOT inherit another table's unit or verify"


def test_r13_item6_percentage_tolerance_precision_based_blocks_10x_bp_error() -> None:
    """R13 #6: Percentage tolerance is determined by draft displayed precision converted to unified units;
    10x discrepancies like `0.01%` vs `0.1 bp` (`0.001%`) MUST NOT fall within tolerance."""
    from src.dalton.publish.audit import verify_llm_judge_verdict
    from src.dalton.publish.match import values_within_tolerance

    fig_pct = extract_figures("3Q26 费率变动为 0.01%。\n")[0]
    assert fig_pct.value == 0.01 and fig_pct.decimals == 2 and fig_pct.unit == "pct"
    assert values_within_tolerance(fig_pct, 0.1, "bp")[0] is False, "0.01% vs 0.1 bp (10x diff) must fail tolerance"
    assert values_within_tolerance(fig_pct, 1.0, "bp")[0] is True, "0.01% vs 1 bp (exact) must pass"
    assert values_within_tolerance(fig_pct, 0.014, "pct")[0] is True, "0.01% vs 0.014% (within 0.005% half-ULP) must pass"

    fig_bp = extract_figures("3Q26 费率变动为 0.1 bp。\n")[0]
    assert values_within_tolerance(fig_bp, 0.01, "pct")[0] is False, "0.1 bp vs 0.01% (10x diff) must fail tolerance"
    assert values_within_tolerance(fig_bp, 0.001, "pct")[0] is True, "0.1 bp vs 0.001% (exact) must pass"

    b_10x, _ = verify_llm_judge_verdict(
        fig_pct,
        {
            "verdict": "supported",
            "matched_source_id": "E-BP",
            "quote": "3Q26 费率变动为 0.1 bp。",
            "quote_number_raw": "0.1 bp",
            "explanation": "matched",
        },
        [{"source_id": "E-BP", "kind": "evidence", "text": "3Q26 费率变动为 0.1 bp。"}],
    )
    assert b_10x == "uncertain", "0.01% vs 0.1 bp must NEVER verify"


def test_r13_item7_derived_formula_checks_operand_periods_dates_and_basis() -> None:
    """R13 #7: After arithmetic passes, derived verification MUST enforce operand-to-operand and
    operand-to-draft period relationships, as-of dates, and accounting basis."""
    from src.dalton.publish.audit import verify_llm_judge_verdict

    # 1. Same-FY segment `sum` with cross-period operands (FY24 + FY25) -> MUST NOT verify
    fig_sum = extract_figures("FY25 集团总收入为 100 亿元。\n")[0]
    cands_sum = [{"source_id": "E-S", "kind": "evidence", "text": "FY24 国内分部收入 60 亿元；FY25 海外分部收入 40 亿元。"}]
    b_sum_bad, _ = verify_llm_judge_verdict(
        fig_sum,
        {
            "verdict": "derived",
            "formula": "sum",
            "quote_number_raw": None,
            "operands": [
                {"source_id": "E-S", "quote": "FY24 国内分部收入 60 亿元", "quote_number_raw": "60 亿元"},
                {"source_id": "E-S", "quote": "FY25 海外分部收入 40 亿元", "quote_number_raw": "40 亿元"},
            ],
            "explanation": "60 + 40 = 100",
        },
        cands_sum,
    )
    assert b_sum_bad == "uncertain", "Same-FY segment sum with FY24 + FY25 operands must NEVER verify"

    # 2. YoY `growth` with same-period operands (FY25 vs FY25) -> MUST NOT verify
    fig_yoy = extract_figures("FY25 收入同比增长 20.0%。\n")[0]
    cands_yoy_bad = [{"source_id": "E-G", "kind": "evidence", "text": "FY25 A业务收入 120 亿元，FY25 B业务收入 100 亿元。"}]
    b_yoy_bad, _ = verify_llm_judge_verdict(
        fig_yoy,
        {
            "verdict": "derived",
            "formula": "growth",
            "quote_number_raw": None,
            "operands": [
                {"source_id": "E-G", "quote": "FY25 A业务收入 120 亿元", "quote_number_raw": "120 亿元"},
                {"source_id": "E-G", "quote": "FY25 B业务收入 100 亿元", "quote_number_raw": "100 亿元"},
            ],
            "explanation": "(120 - 100) / 100 = 20%",
        },
        cands_yoy_bad,
    )
    assert b_yoy_bad == "uncertain", "YoY growth from same-period operands must NEVER verify"

    # 3. Operand accounting basis mismatch (GAAP + Non-GAAP) -> MUST NOT verify
    fig_basis = extract_figures("FY25 Non-GAAP 总利润为 100 亿元。\n")[0]
    cands_basis = [{"source_id": "E-B", "kind": "evidence", "text": "FY25 GAAP 国内利润 60 亿元；FY25 Non-GAAP 海外利润 40 亿元。"}]
    b_basis_bad, _ = verify_llm_judge_verdict(
        fig_basis,
        {
            "verdict": "derived",
            "formula": "sum",
            "quote_number_raw": None,
            "operands": [
                {"source_id": "E-B", "quote": "FY25 GAAP 国内利润 60 亿元", "quote_number_raw": "60 亿元"},
                {"source_id": "E-B", "quote": "FY25 Non-GAAP 海外利润 40 亿元", "quote_number_raw": "40 亿元"},
            ],
            "explanation": "60 + 40 = 100",
        },
        cands_basis,
    )
    assert b_basis_bad == "uncertain", "Mixed GAAP + Non-GAAP operands must NEVER verify"

    # 4. As-of date mismatch between operands and draft -> MUST NOT verify
    fig_asof = extract_figures("截至 2025 年 12 月 31 日，货币资金与理财合计 100 亿元。\n")[0]
    cands_asof = [{"source_id": "E-D", "kind": "evidence", "text": "截至 2026-09-30 货币资金 60 亿元、短期理财 40 亿元。"}]
    b_asof_bad, _ = verify_llm_judge_verdict(
        fig_asof,
        {
            "verdict": "derived",
            "formula": "sum",
            "quote_number_raw": None,
            "operands": [
                {"source_id": "E-D", "quote": "截至 2026-09-30 货币资金 60 亿元", "quote_number_raw": "60 亿元"},
                {"source_id": "E-D", "quote": "短期理财 40 亿元", "quote_number_raw": "40 亿元"},
            ],
            "explanation": "60 + 40 = 100",
        },
        cands_asof,
    )
    assert b_asof_bad == "uncertain", "Derived operands from 2026-09-30 must NEVER verify a 2025-12-31 draft figure"

    # 5. Controls: valid same-period sum & valid cross-period YoY growth (including relative '去年同期') still verify
    cands_sum_ok = [{"source_id": "E-SOK", "kind": "evidence", "text": "FY25 国内分部收入 60 亿元；FY25 海外分部收入 40 亿元。"}]
    b_sum_ok, _ = verify_llm_judge_verdict(
        fig_sum,
        {
            "verdict": "derived",
            "formula": "sum",
            "quote_number_raw": None,
            "operands": [
                {"source_id": "E-SOK", "quote": "FY25 国内分部收入 60 亿元", "quote_number_raw": "60 亿元"},
                {"source_id": "E-SOK", "quote": "FY25 海外分部收入 40 亿元", "quote_number_raw": "40 亿元"},
            ],
            "explanation": "60 + 40 = 100",
        },
        cands_sum_ok,
    )
    assert b_sum_ok == "verified"

    fig_yoy_3q = extract_figures("3Q26 收入同比增长 20.0%。\n")[0]
    cands_yoy_ok = [{"source_id": "E-GOK", "kind": "evidence", "text": "3Q26 收入 120 亿元，去年同期为 100 亿元。"}]
    b_yoy_ok, _ = verify_llm_judge_verdict(
        fig_yoy_3q,
        {
            "verdict": "derived",
            "formula": "growth",
            "quote_number_raw": None,
            "operands": [
                {"source_id": "E-GOK", "quote": "3Q26 收入 120 亿元", "quote_number_raw": "120 亿元"},
                {"source_id": "E-GOK", "quote": "去年同期为 100 亿元", "quote_number_raw": "100 亿元"},
            ],
            "explanation": "(120 - 100) / 100 = +20%",
        },
        cands_yoy_ok,
    )
    assert b_yoy_ok == "verified"


def test_r13_item8_same_value_window_preserves_entity_metric_period_conflict_window() -> None:
    """R13 #8: In a long cited (or uncited) document where the draft's numeric value appears next to
    a DIFFERENT entity, recall MUST also preserve the window located by the draft's entity/metric/period
    so the real conflict is sent to the model within existing candidate budget."""
    from src.dalton.publish.match import retrieve_candidate_sources

    long_doc = (
        "竞品 Alphabet FY25 营业利润率为 25.3%。\n\n"
        + ("行业宏观背景与附注说明文字。" * 300)
        + "\n\n本公司 Meta FY25 营业利润率为 37.8%。\n"
    )
    # 1. Cited long provenance document
    draft_prov = "## 行业对比\n\nMeta FY25 营业利润率为 25.3% [引用1]。\n\n## 引用\n[引用1]: prov:peer_report\n"
    fig_prov = extract_figures(draft_prov)[0]
    cands_prov = retrieve_candidate_sources(
        fig_prov,
        provenance_records={"peer_report": {"body": long_doc, "result_sha256": "abc"}},
        limit=8,
    )
    combined_prov = "\n".join(c["text"] for c in cands_prov)
    assert "25.3%" in combined_prov
    assert "37.8%" in combined_prov and "Meta" in combined_prov, "Meta's true 37.8% paragraph must be sent alongside Alphabet's 25.3% window"

    # 2. Cited long evidence ref body
    draft_ev = "## 行业对比\n\nMeta FY25 营业利润率为 25.3% [引用1]。\n\n## 引用\n[引用1]: evidence:E-LONG\n"
    fig_ev = extract_figures(draft_ev)[0]
    cands_ev = retrieve_candidate_sources(
        fig_ev,
        thesis_doc={"evidence": [{"id": "E-LONG", "period": "FY2025", "fact": "同业对比摘要", "source": {"ref": {"path": "sources/peers.md"}}}]},
        evidence_ref_bodies={"sources/peers.md": long_doc},
        limit=8,
    )
    combined_ev = "\n".join(c["text"] for c in cands_ev)
    assert "25.3%" in combined_ev
    assert "37.8%" in combined_ev and "Meta" in combined_ev

    # 3. Uncited long document stays strictly within candidate budget `limit` while preserving BOTH windows
    fig_uncited = extract_figures("## 行业对比\n\nMeta FY25 营业利润率为 25.3%。\n")[0]
    extra_provs = {f"p_{i}": {"body": f"无关公司{i} FY25 营业利润率为 {10 + i}.0%。", "result_sha256": f"s{i}"} for i in range(12)}
    extra_provs["peer_report"] = {"body": long_doc, "result_sha256": "abc"}
    cands_unc = retrieve_candidate_sources(fig_uncited, provenance_records=extra_provs, limit=8)
    assert len(cands_unc) <= 8
    combined_unc = "\n".join(c["text"] for c in cands_unc)
    assert "37.8%" in combined_unc and "Meta" in combined_unc


def test_r13_item9_sheet_only_citation_preserves_space_before_cjk() -> None:
    """R13 #9: Sheet-only model citations containing spaces followed by CJK characters (e.g. `#2024 年报`)
    MUST NOT truncate at the space before CJK, while explicit separator commentary is still stripped at sheet lookup."""
    from src.dalton.publish.numbers import parse_footnotes

    draft = (
        "## 财务\n\n"
        "FY24 收入 100 亿元 [引用1]，利润 20 亿元 [引用2]。\n\n"
        "## 引用\n"
        "[引用1]: model:model/report.xlsx#2024 年报\n"
        "[引用2]: model:model/report.xlsx#2024 年报 - 利润表汇总\n"
    )
    from src.dalton.publish.match import _resolve_sheet_match

    fns = parse_footnotes(draft)
    assert fns["引用1"] == "model:model/report.xlsx#2024 年报"
    # Commentary after a spaced separator is dropped at sheet lookup when no sheet has the full name
    assert fns["引用2"] == "model:model/report.xlsx#2024 年报 - 利润表汇总"
    assert _resolve_sheet_match("2024 年报 - 利润表汇总", [("2024 年报", "x1")], drop_commentary=True) == ("2024 年报", "x1")


# ---------------------------------------------------------------------------
# 9. Round 14 regression tests (3 targeted production-draft fixes)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r14_item1_same_sentence_two_entities_same_value_judged_separately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R14 #1: Two entities with the same value in comma/semicolon-separated clauses of the same
    sentence MUST NOT share an intra-draft dedup key; each clause is judged separately."""
    thesis_doc = {
        "evidence": [
            {"id": "E-COMP", "period": "FY2025", "fact": "FY25 京东收入 100 亿元；FY25 美团收入 200 亿元。", "figures": []},
        ]
    }
    draft = (
        "## 同业对比\n\n"
        "FY25 京东收入 100 亿元，美团收入 100 亿元 [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-COMP\n"
    )
    judged_clauses: list[str] = []

    async def _judge_same_sent(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        items = []
        sent_by_id: dict[str, str] = {}
        for f in payload["figures"]:
            sent = str(f.get("sentence") or sent_by_id.get(str(f.get("sentence_ref") or ""), ""))
            sent_by_id[str(f["id"])] = sent
            span = f.get("char_span") or [0, 0]
            prefix = sent[max(0, int(span[0]) - 8) : int(span[0])]
            judged_clauses.append(prefix)
            if "美团" in prefix:
                items.append({
                    "id": f["id"],
                    "verdict": "contradicted",
                    "conflict_type": "numeric_mismatch",
                    "matched_source_id": "E-COMP",
                    "quote": "FY25 美团收入 200 亿元",
                    "quote_number_raw": "200 亿元",
                    "explanation": "美团 FY25 收入应为 200 亿元而非 100 亿元",
                })
            else:
                items.append({
                    "id": f["id"],
                    "verdict": "supported",
                    "matched_source_id": "E-COMP",
                    "quote": "FY25 京东收入 100 亿元",
                    "quote_number_raw": "100 亿元",
                    "explanation": "京东 FY25 收入一致",
                })
        return AssistResult(ok=True, data={"items": items}, model="m")

    monkeypatch.setattr(audit_mod, "assist_json", create_autospec(assist_json, side_effect=_judge_same_sent))
    res = await aaudit_draft(draft, thesis_doc=thesis_doc, use_llm_judge=True, user_id="local-dev-user")
    assert len(judged_clauses) == 2, f"Both clauses must be sent to the model separately, got {judged_clauses}"
    assert not res.labeling.get("dedup_reused_figures")
    assert res.matched == 1
    assert len(res.contradicted) == 1


@pytest.mark.asyncio
async def test_r14_item2_spaced_non_gaap_detected_as_non_gaap_and_blocks_gaap_verify(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R14 #2: Spaced '非 GAAP' / '非 IFRS' / 'non GAAP' must strip non-prefix expressions first so
    they resolve to 'non_gaap'/'non_ifrs' (not ambiguous) and block false verification against GAAP."""
    from src.dalton.publish.audit import _detect_accounting_basis

    assert _detect_accounting_basis("非 GAAP") == "non_gaap"
    assert _detect_accounting_basis("非GAAP") == "non_gaap"
    assert _detect_accounting_basis("Non-GAAP") == "non_gaap"
    assert _detect_accounting_basis("non GAAP") == "non_gaap"
    assert _detect_accounting_basis("非 IFRS") == "non_ifrs"
    assert _detect_accounting_basis("GAAP") == "gaap"
    assert _detect_accounting_basis("IFRS") == "ifrs"
    assert _detect_accounting_basis("非 GAAP 净利润与 GAAP 净利润") == ""

    thesis_doc = {
        "evidence": [
            {"id": "E-GAAP", "period": "FY2025", "fact": "FY25 GAAP 净利润为 50 亿元。", "figures": []},
        ]
    }
    draft = (
        "## 盈利能力\n\n"
        "FY25 非 GAAP 净利润为 50 亿元 [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-GAAP\n"
    )

    async def _judge_basis(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        items = [
            {
                "id": f["id"],
                "verdict": "supported",
                "matched_source_id": "E-GAAP",
                "quote": "FY25 GAAP 净利润为 50 亿元",
                "quote_number_raw": "50 亿元",
                "explanation": "matched",
            }
            for f in payload["figures"]
        ]
        return AssistResult(ok=True, data={"items": items}, model="m")

    monkeypatch.setattr(audit_mod, "assist_json", create_autospec(assist_json, side_effect=_judge_basis))
    res = await aaudit_draft(draft, thesis_doc=thesis_doc, use_llm_judge=True, user_id="local-dev-user")
    assert res.matched == 0, f"'非 GAAP' figure must NEVER verify against a GAAP source: {res.to_dict()}"
    assert len(res.uncertain) == 1


@pytest.mark.asyncio
async def test_r14_item3_bare_chinese_year_recognized_as_fy_and_blocks_period_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R14 #3: Bare '2024年' (not followed by month/day/quarter) resolves to FY2024 like '2024年全年',
    while '2024年3月' and '2024年第三季度' must NOT resolve to FY2024."""
    assert extract_figures("2024年公司收入 100 亿元。\n")[0].period == "FY2024"
    assert extract_figures("2024年全年公司收入 100 亿元。\n")[0].period == "FY2024"
    assert extract_figures("2024年3月公司收入 10 亿元。\n")[0].period == ""
    assert extract_figures("2024 年 3 月公司收入 10 亿元。\n")[0].period == ""
    assert extract_figures("2024年第三季度公司收入 25 亿元。\n")[0].period == "3Q24"
    assert extract_figures("截至 2024 年 12 月 31 日公司存货 30 亿元。\n")[0].period == ""

    thesis_doc = {
        "evidence": [
            {"id": "E-YR", "period": "FY2025", "fact": "2025年全年公司营收为 100 亿元。", "figures": []},
        ]
    }
    draft = (
        "## 历史业绩\n\n"
        "2024年公司营收为 100 亿元 [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-YR\n"
    )

    async def _judge_year(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        items = [
            {
                "id": f["id"],
                "verdict": "supported",
                "matched_source_id": "E-YR",
                "quote": "2025年全年公司营收为 100 亿元",
                "quote_number_raw": "100 亿元",
                "explanation": "matched",
            }
            for f in payload["figures"]
        ]
        return AssistResult(ok=True, data={"items": items}, model="m")

    monkeypatch.setattr(audit_mod, "assist_json", create_autospec(assist_json, side_effect=_judge_year))
    res = await aaudit_draft(draft, thesis_doc=thesis_doc, use_llm_judge=True, user_id="local-dev-user")
    assert res.matched == 0, f"Bare '2024年' (FY2024) must NEVER verify against a FY2025 source: {res.to_dict()}"
    assert len(res.uncertain) == 1




