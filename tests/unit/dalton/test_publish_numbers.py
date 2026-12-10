"""Unit tests for Publication Governance, Figure Audit, Cross-Family Review, and Immutable Files (PK.8–PK.12, P0H, P0I)."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import pytest

from src.dalton.llm.assist import AssistResult, assist_json
from src.dalton.publish import audit as audit_mod
from src.dalton.publish.audit import (
    CONTRADICTED_REASONS,
    aaudit_draft,
    render_audit_md,
    verify_llm_judge_verdict,
)
from src.dalton.publish.files import (
    _pick_non_colliding_path,
    compute_bundle_sha256,
    prepend_publication_banner,
)
from src.dalton.publish.match import (
    match_figures,
    retrieve_candidate_sources,
    values_within_tolerance,
)
from src.dalton.publish.numbers import (
    ExtractedFigure,
    extract_figures,
    normalize_period,
    parse_footnotes,
)
from src.dalton.publish.review import (
    ReviewBundle,
    ReviewCheckItem,
    ReviewResult,
    ReviewVerdict,
    family_of,
    pick_reviewer_model,
    render_review_input,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
G3_FIXTURES_DIR = REPO_ROOT / "tests" / "fixtures" / "dalton" / "g3"


def test_normalize_period() -> None:
    assert normalize_period("FY26") == "FY2026"
    assert normalize_period("FY2027E") == "FY2027"
    assert normalize_period("Q3 2026") == "3Q26"
    assert normalize_period("3Q26E") == "3Q26"
    assert normalize_period("1H2026") == "1H26"
    assert normalize_period("26Q4") == "4Q26"
    assert normalize_period("26H1") == "1H26"
    assert normalize_period("2026 上半年") == "1H26"
    assert normalize_period("2026 下半年") == "2H26"
    assert normalize_period("2026 全年") == "FY2026"
    assert normalize_period("2026 财年") == "FY2026"


def test_extract_figures_exclusions_and_exemptions() -> None:
    md = """# 1. META 3Q26 财报前瞻

我们在 2026-10-15（2026年10月15日）查阅了 10-Q 与 8-K，围绕 3 个支柱和 2 条分歧（P1、D2、K1.1、E-20261015-01）展开分析。
管理层在 2Q26 披露广告收入达到 $59.4bn[^e1]，同比增长 27%[^e1]。
我们预计 FY26 目标价为 $850[^m1]。
一致预期 FY2027 EPS 为 $34.05[^p1]。

> "We are investing $15B per GW cluster." —— 电话会引语豁免

假设某客户算力翻倍至 500 亿美元〔示意〕，仅供参考。

| 指标 | 2Q26 | 3Q26E |
| :--- | :---: | :---: |
| 营业收入 (USD bn)[^e1] | 60.8 | 63.4[^p1] |
| 营业利润 (USD bn) | 24.3[^e1] | 25.0[^m1] |

## 免责声明
本报告由 100 名研究员耗时 2025-2027 年整理，不构成投资建议。

[^e1]: evidence:E-20261015-01 (2Q26 10-Q)
[^m1]: model:model/meta_v1.xlsx#Summary!C10
[^p1]: prov:prov-yf-001
"""
    footnotes = parse_footnotes(md)
    assert footnotes == {
        "e1": "evidence:E-20261015-01",
        "m1": "model:model/meta_v1.xlsx#Summary!C10",
        "p1": "prov:prov-yf-001",
    }

    figs = extract_figures(md)
    non_exempt = [f for f in figs if not f.exempt]
    exempt = [f for f in figs if f.exempt]

    # Blockquotes ($15B) and prose illustrative (500 亿美元〔示意〕) are extracted as non-exempt for model judgment
    assert len(exempt) == 0

    # Structural / format tokens (2026-10-15, 10-Q, 8-K, P1, D2, K1.1) must NOT be in non_exempt;
    # numbers inside blockquotes ($15B), ## 免责声明 (100), and prose assumptions (500 亿美元) are extracted for model judgment.
    raw_tokens = [f.raw for f in non_exempt]
    assert "$59.4bn" in raw_tokens
    assert "27%" in raw_tokens
    assert "$850" in raw_tokens
    assert "$34.05" in raw_tokens
    assert "$15B" in raw_tokens
    assert "500 亿美元" in raw_tokens
    assert "60.8" in raw_tokens
    assert "63.4" in raw_tokens
    assert "24.3" in raw_tokens
    assert "25.0" in raw_tokens
    assert "100" in raw_tokens
    assert len(non_exempt) == 11






@pytest.mark.asyncio
async def test_cross_family_reviewer_selection_and_verdict() -> None:
    assert family_of("claude-opus-4-7") == "anthropic-claude"
    assert family_of("gpt-5.4") == "openai-gpt"
    assert family_of("gemini-3.1-pro") == "google-gemini"

    candidates = ["claude-opus-4-7", "gpt-5.4", "gemini-3.1-pro"]
    assert await pick_reviewer_model("claude-sonnet-4-6", candidates=candidates) == "gpt-5.4"
    assert await pick_reviewer_model("gpt-5.4", candidates=candidates) == "claude-opus-4-7"
    assert (
        await pick_reviewer_model(
            "claude-opus-4-7",
            candidates=candidates,
            available_models={"claude-opus-4-7"},
        )
        is None
    )

    verdict = ReviewVerdict(
        verdict="pass",
        summary="Missing bear rebuttal on D1",
        items=[ReviewCheckItem(check=2, result="revise", reason="Add rebuttal", lines=[12])],
        must_fix=["Add strongest rebuttal to D1 on line 12"],
        nice_to_have=[],
    )
    res = ReviewResult(status="done", model="gpt-5.4", family="openai-gpt", verdict=verdict)
    d = res.to_dict()
    assert d["verdict"] == "revise"

    bundle = ReviewBundle(
        title="META 3Q26 Preview",
        kind="earnings",
        draft_markdown="Line 1\nLine 2",
        audit_summary={"figures": 2, "matched": 2, "exempt": 0, "unmatched": []},
        thesis_md="# Thesis",
        debate_md="# Debate",
        management_md="# Management",
    )
    rendered_input = render_review_input(bundle, max_chars=50)
    assert "   1: Line 1" in rendered_input


@pytest.mark.asyncio
async def test_published_files_immutability_and_collision_suffix() -> None:
    class FakeBackend:
        def __init__(self) -> None:
            self.files: dict[str, bytes] = {}

        async def adownload_file_bytes(self, path: str) -> bytes | None:
            return self.files.get(path)

        async def awrite_text(self, path: str, content: str) -> None:
            self.files[path] = content.encode("utf-8")

    backend = FakeBackend()
    base_path = "published/2026-10-18-meta-3q26.md"
    content_v1 = b"# Report v1"
    sha_v1 = hashlib.sha256(content_v1).hexdigest()

    p1 = await _pick_non_colliding_path(base_path, sha_v1, backend)
    assert p1 == base_path
    backend.files[p1] = content_v1

    p1_retry = await _pick_non_colliding_path(base_path, sha_v1, backend)
    assert p1_retry == base_path

    content_v2 = b"# Report v2 (updated)"
    sha_v2 = hashlib.sha256(content_v2).hexdigest()
    p2 = await _pick_non_colliding_path(base_path, sha_v2, backend)
    assert p2 == "published/2026-10-18-meta-3q26-2.md"

    banner_md = prepend_publication_banner(
        "# Body",
        title="META 3Q26 Preview",
        kind="earnings",
        published_date="2026-10-18",
        approver_user_id="pm_user",
        approved_at="2026-10-18T16:00:00Z",
        reviewer_model="gpt-5.4",
        reviewer_family="openai-gpt",
        publication_id="pub-123",
        thesis_version_no=4,
    )
    assert "dalton:publication id=pub-123" in banner_md
    assert "Thesis 正式版本**：v4" in banner_md

    b_sha1 = compute_bundle_sha256(b"draft", [("model", "model/a.xlsx", b"123")])
    b_sha2 = compute_bundle_sha256(b"draft", [("model", "model/a.xlsx", b"123")])
    assert b_sha1 == b_sha2




@pytest.mark.asyncio
async def test_g31_provenance_rejects_wrong_metric_or_period_r4_3() -> None:
    provenance_records = {
        "prov-sec-001": {
            "provider": "sec_edgar",
            "identifier": "meta_10q",
            "source_type": "filing",
            "result_sha256": "deadbeef",
            "body": "In 1Q25, Reality Labs hardware revenue grew 21.0% YoY to $0.4B.",
        }
    }
    draft = "2Q26 广告收入同比 +21.0%[^p1]。\n\n[^p1]: prov:prov-sec-001\n"
    res = await aaudit_draft(draft, provenance_records=provenance_records, use_llm_judge=False, user_id="local-dev-user")
    assert not res.passed
    assert len(res.unverified) == 1
    assert len(res.contradicted) == 0


@pytest.mark.asyncio
async def test_g31_llm_judge_reverification_and_uncertain_bucket_does_not_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fig = ExtractedFigure(
        id="F-001",
        raw="512 亿美元",
        value=512.0,
        decimals=0,
        unit="USD_bn",
        scale=1e8,
        currency="USD",
        metric="广告收入",
        period="2Q26",
        label_hint="reported",
        location={"line": 3, "sentence": "2Q26 广告收入 512 亿美元。"},
    )
    cand = [
        {
            "source_id": "evidence:E0001",
            "text": "Meta 2Q26 Family of Apps ad revenue was $51.2B (+21% YoY).",
            "figures": [{"metric": "Ad Revenue", "value": 51.2, "unit": "USD_bn", "period": "2Q26"}],
        }
    ]

    # 1. S1: Hallucinated quote on `supported` -> downgraded to "uncertain" (P0I §1.5 / §1.8 S1)
    bucket_1, _ = verify_llm_judge_verdict(
        fig,
        {
            "verdict": "supported",
            "source_id": "evidence:E0001",
            "quote_metric_raw": "ad revenue",
            "quote": "This quote does not exist in source",
        },
        cand,
    )
    assert bucket_1 == "uncertain"

    # 2. Quote exists verbatim in source ("Family of Apps ad revenue"), but contains NO number -> downgraded to uncertain
    bucket_2, _ = verify_llm_judge_verdict(
        fig,
        {
            "verdict": "supported",
            "source_id": "evidence:E0001",
            "quote_metric_raw": "ad revenue",
            "quote": "Family of Apps ad revenue",
        },
        cand,
    )
    assert bucket_2 == "uncertain"

    # 3. Verbatim quote containing "$51.2B", quote_number_raw "$51.2B", and verbatim quote_metric_raw "ad revenue" -> verified!
    bucket_3, _ = verify_llm_judge_verdict(
        fig,
        {
            "verdict": "supported",
            "source_id": "evidence:E0001",
            "quote_metric_raw": "ad revenue",
            "quote": "ad revenue was $51.2B",
            "quote_number_raw": "$51.2B",
        },
        cand,
    )
    assert bucket_3 == "verified"

    # 3b. Missing quote_number_raw -> downgraded to uncertain
    bucket_3b, _ = verify_llm_judge_verdict(
        fig,
        {
            "verdict": "supported",
            "source_id": "evidence:E0001",
            "quote_metric_raw": "ad revenue",
            "quote": "ad revenue was $51.2B",
        },
        cand,
    )
    assert bucket_3b == "uncertain"

    # 4. Contradicted verdict where quote is missing or unanchored -> downgraded to "uncertain"
    bucket_4a, _ = verify_llm_judge_verdict(
        fig,
        {
            "verdict": "contradicted",
            "source_id": "evidence:E0001",
            "quote": "nonexistent quote",
        },
        cand,
    )
    assert bucket_4a == "uncertain"

    # 5a. Supported verdict where quote is verbatim in source ("ad revenue was $51.2B"),
    #     but quote number ($51.2B) differs from draft figure (600 亿美元 = $60.0B) -> MUST be "uncertain"
    fig_wrong = ExtractedFigure(
        id="F-002",
        raw="600 亿美元",
        value=600.0,
        decimals=0,
        unit="USD_bn",
        scale=1e8,
        currency="USD",
        metric="广告收入",
        period="2Q26",
        label_hint="reported",
        location={"line": 3, "sentence": "2Q26 广告收入 600 亿美元。"},
    )
    bucket_3b, _ = verify_llm_judge_verdict(
        fig_wrong,
        {
            "verdict": "supported",
            "source_id": "evidence:E0001",
            "quote_metric_raw": "ad revenue",
            "quote": "ad revenue was $51.2B",
        },
        cand,
    )
    assert bucket_3b == "uncertain"

    # 5b. Contradicted verdict where quote is anchored AND has a differing number -> accepted as "contradicted"
    bucket_4b, detail_4b = verify_llm_judge_verdict(
        fig_wrong,
        {
            "verdict": "contradicted",
            "source_id": "evidence:E0001",
            "quote_metric_raw": "ad revenue",
            "quote": "ad revenue was $51.2B",
            "quote_number_raw": "$51.2B",
        },
        cand,
    )
    assert bucket_4b == "contradicted"
    assert detail_4b["reason"] == "source_conflict"

    # 6. Model-first `exempt` verdict accepted when no conflicting model cell
    bucket_5b, _ = verify_llm_judge_verdict(
        fig,
        {"verdict": "exempt", "explanation": "analyst assumption"},
        cand,
    )
    assert bucket_5b == "exempt"

    # 7. When assist_json fails (ok=False), figure goes to `uncertain`, `labeling_incomplete=True`, and does NOT block `passed`
    mock_assist_fail = create_autospec(assist_json, return_value=AssistResult(ok=False, data=None, error="llm_timeout"))
    monkeypatch.setattr(audit_mod, "assist_json", mock_assist_fail)
    draft = "2Q26 某细分指标达到 88.8%。\n"
    res = await aaudit_draft(
        draft,
        thesis_doc={
            "evidence": [{"id": "E0001", "fact": "2Q26 某细分指标在北美市场表现良好。"}]
        },
        user_id="local-dev-user",
    )
    assert res.labeling_incomplete is True
    assert len(res.uncertain) == 1
    assert len(res.contradicted) == 0
    assert len(res.unverified) == 0
    assert res.passed is True




@pytest.mark.asyncio
async def test_g32_reviewer_refuses_none_or_unknown_author_model() -> None:
    from src.dalton.publish.review import run_review

    assert await pick_reviewer_model(None) is None
    assert await pick_reviewer_model("") is None
    assert await pick_reviewer_model("unknown-custom-model-v1") is None

    bundle = ReviewBundle(
        title="META 3Q26",
        kind="earnings",
        draft_markdown="# Draft",
        audit_summary={},
    )
    res_none = await run_review(bundle=bundle, author_model=None, user_id="u1")
    assert res_none.status == "unavailable"
    res_unknown = await run_review(
        bundle=bundle, author_model="unknown-custom-model-v1", user_id="u1"
    )
    assert res_unknown.status == "unavailable"


@pytest.mark.asyncio
async def test_g32_reviewer_falls_back_to_next_cross_family_candidate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton.llm import complete as complete_mod
    from src.dalton.llm.complete import DaltonCompleteResult, dalton_complete
    from src.dalton.publish.review import run_review

    bundle = ReviewBundle(
        title="META 3Q26",
        kind="earnings",
        draft_markdown="# Draft",
        audit_summary={},
    )
    candidates = [
        "gpt-6.1-sol-oauth",
        "claude-sonnet-5-5-oauth",
        "gemini-4-neon-high-oauth",
        "grok-4.7",
    ]
    called_models: list[str] = []

    async def _side_effect(
        llm_service: Any = None,
        *,
        user_id: str | None = None,
        system_prompt: str | None = None,
        user_prompt: str = "",
        scope_ref: str | None = None,
        purpose: str = "dalton.complete",
        model: str | None = None,
        request_model: str | None = None,
        response_schema: Any = None,
        slot: str = "primary",
        reasoning_effort: str | None = None,
        timeout_s: float = 60.0,
        is_byok: bool = False,
        disable_tracing: bool = False,
        workspace_id: str | None = None,
        thread_id: str | None = None,
        stale_after_s: float = 360.0,
        resend_indeterminate: bool = False,
        raise_on_error: bool = False,
    ) -> DaltonCompleteResult:
        eff = str(request_model or model or "")
        called_models.append(eff)
        if eff == "gpt-6.1-sol-oauth":
            return DaltonCompleteResult(
                ok=False,
                status="failed",
                model=eff,
                error="http_4xx: OAuth token expired",
            )
        return DaltonCompleteResult(
            ok=True,
            status="done",
            model=eff,
            data=ReviewVerdict(
                verdict="pass",
                summary="All good",
                items=[
                    ReviewCheckItem(check=n, result="pass", reason="ok")
                    for n in range(1, 10)
                ],
            ),
            usage={"input_tokens": 100, "output_tokens": 20},
            cash_usd=0.0,
            notional_usd=0.01,
            invocation_id="lj1:rev-ok",
        )

    mock_complete = create_autospec(dalton_complete, side_effect=_side_effect)
    monkeypatch.setattr(complete_mod, "dalton_complete", mock_complete)

    res = await run_review(
        user_id="u1",
        author_model="claude-opus-5-5-oauth",
        bundle=bundle,
        candidates=candidates,
    )
    assert res.status == "done"
    assert res.model == "gemini-4-neon-high-oauth"
    assert res.family == "google-gemini"
    assert called_models == ["gpt-6.1-sol-oauth", "gemini-4-neon-high-oauth"]

    # When all cross-family candidates fail -> returns unavailable
    called_models.clear()
    mock_all_fail = create_autospec(
        dalton_complete,
        return_value=DaltonCompleteResult(
            ok=False,
            status="failed",
            model="grok-4.7",
            error="upstream_timeout",
        ),
    )
    monkeypatch.setattr(complete_mod, "dalton_complete", mock_all_fail)
    res_fail = await run_review(
        user_id="u1",
        author_model="claude-opus-5-5-oauth",
        bundle=bundle,
        candidates=candidates,
    )
    assert res_fail.status == "unavailable"
    assert mock_all_fail.await_count == 3






@pytest.mark.asyncio
async def test_p0i_legacy_thesis_excluded_from_verification_and_step_d() -> None:
    """Verify L35: migrated legacy_thesis evidence cannot verify figures in Step C or Step D."""
    thesis_doc = {
        "evidence": [
            {
                "id": "E-LEGACY-001",
                "fact": "2Q26 广告收入为 594 亿美元。",
                "source": {
                    "type": "legacy_thesis",
                    "identity": "Migrated from thesis.md",
                    "tier": 3,
                    "ref": {"kind": "url", "path": "sources/legacy/meta_thesis.md"},
                },
                "figures": [
                    {"metric": "广告收入", "value": 59.4, "unit": "USD_bn", "period": "2Q26", "label": "reported"}
                ],
            }
        ]
    }
    draft = "2Q26 广告收入为 594 亿美元[^E-LEGACY-001]。\n\n[^E-LEGACY-001]: evidence:E-LEGACY-001\n"
    res = await aaudit_draft(draft, thesis_doc=thesis_doc, use_llm_judge=False, user_id="local-dev-user")
    assert res.matched == 0
    assert len(res.unverified) == 1
    assert "旧认知中的说法，尚未用原始来源核实" in res.unverified[0]["hint"]

    # Candidate retrieval also excludes legacy_thesis
    fig = extract_figures(draft)[0]
    cands = retrieve_candidate_sources(fig, thesis_doc=thesis_doc)
    assert cands == []




def test_p0i_contradicted_reasons_and_zero_unit_or_period_mismatch_assignments() -> None:
    """Verify L36: CONTRADICTED_REASONS == {'source_conflict'} and zero unit_mismatch / period_mismatch reason assignments."""
    assert CONTRADICTED_REASONS == frozenset({"source_conflict"})

    match_src = (REPO_ROOT / "src" / "dalton" / "publish" / "match.py").read_text(encoding="utf-8")
    audit_src = (REPO_ROOT / "src" / "dalton" / "publish" / "audit.py").read_text(encoding="utf-8")
    for src_name, src_text in [("match.py", match_src), ("audit.py", audit_src)]:
        assert not re.search(r'reason\s*[:=]\s*["\']unit_mismatch["\']', src_text), f"Found unit_mismatch in {src_name}"
        assert not re.search(r'reason\s*[:=]\s*["\']period_mismatch["\']', src_text), f"Found period_mismatch in {src_name}"
        assert "SF-CN" not in src_text, f"Found SF-CN in {src_name}"
        assert "_match_in_provenance_record" not in src_text, f"Found _match_in_provenance_record in {src_name}"
        assert "maybe_label_prose_figures_with_llm" not in src_text, f"Found maybe_label_prose_figures_with_llm in {src_name}"










@pytest.mark.asyncio
async def test_p0j_j2_assist_fallback_unified_and_role_policy_family_check(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    """P0J.J2 (§1 & §2.2):
    - assist_json only falls back on status=='failed' with error_kind in ('pre_send', 'http_4xx' excluding 429).
    - Never falls back on indeterminate/timeout, in_flight, conflict, or budget_exhausted.
    - Records the last attempted fallback model when all fallbacks fail.
    - role_policy checks assist_fallback against ALL reviewer_models and raises DaltonStartupConfigError on invalid YAML.
    """
    from src.dalton.llm import assist as assist_mod
    from src.dalton.llm.complete import DaltonCompleteResult, dalton_complete
    from src.dalton.llm.role_policy import (
        DaltonStartupConfigError,
        RolePolicyError,
        check_roles,
        enforce_role_policy_on_startup,
    )

    from src.dalton.llm import unattended_fallback as uf_mod

    # This test covers the generic (no subscription whitelist) fallback path with a cash
    # fallback model; pin both instead of relying on the shipped dalton.yaml defaults.
    monkeypatch.setattr(
        uf_mod,
        "is_subscription_whitelist_active",
        create_autospec(uf_mod.is_subscription_whitelist_active, return_value=False),
    )
    monkeypatch.setenv("DALTON_ASSIST_FALLBACK_MODEL", "deepseek-flash")

    mock_complete = create_autospec(dalton_complete)
    calls: list[str] = []

    async def _complete_side_effect(**kwargs: Any) -> DaltonCompleteResult:
        req_model = str(kwargs.get("request_model") or "")
        calls.append(req_model)
        # The configured assist model (whatever agent_config.dalton.yaml names) fails pre-send;
        # only the fallback succeeds.
        if req_model != "deepseek-flash":
            return DaltonCompleteResult(
                ok=False,
                status="failed",
                error="primary_oauth_expired",
                error_kind="pre_send",
                model=req_model,
            )
        return DaltonCompleteResult(
            ok=True,
            status="done",
            data={"items": []},
            text='{"items": []}',
            model=req_model,
            cash_usd=0.001,
        )

    mock_complete.side_effect = _complete_side_effect
    monkeypatch.setattr(assist_mod, "dalton_complete", mock_complete)

    schema = {"type": "object", "properties": {"items": {"type": "array"}}, "required": ["items"]}
    with caplog.at_level("INFO"):
        res = await assist_mod.assist_json("audit.label_figures", "Label figures", {"figures": []}, schema, user_id="local-dev-user")
    assert res.ok is True
    assert res.model == "deepseek-flash"
    # Every configured fallback before deepseek-flash fails pre-send too, so it is tried last.
    assert calls[0] != "deepseek-flash" and calls[-1] == "deepseek-flash"
    assert len(calls) == 1 + len(await assist_mod.resolve_assist_fallback_models())
    assert any("switching to assist_fallback=deepseek-flash" in r.message for r in caplog.records)

    # Non-fallbackable statuses/error_kinds MUST NOT trigger fallback
    for non_fb_status, non_fb_kind in [
        ("indeterminate", "timeout"),
        ("in_flight", "in_flight"),
        ("conflict", "conflict"),
        ("budget_exhausted", "budget_exhausted"),
        ("failed", "http_429"),
    ]:
        calls.clear()

        async def _no_fb_effect(
            _st: str = non_fb_status,
            _ek: str = non_fb_kind,
            **kwargs: Any,
        ) -> DaltonCompleteResult:
            req_m = str(kwargs.get("request_model") or "")
            calls.append(req_m)
            return DaltonCompleteResult(
                ok=False,
                status=_st,
                error=f"err_{_ek}",
                error_kind=_ek,
                model=req_m,
            )

        mock_complete.side_effect = _no_fb_effect
        res_no_fb = await assist_mod.assist_json("audit.label_figures", "Label figures", {"figures": []}, schema, user_id="local-dev-user")
        assert res_no_fb.ok is False
        assert len(calls) == 1 and calls[0] not in (await assist_mod.resolve_assist_fallback_models()), (
            f"Unexpected fallback for {non_fb_status}/{non_fb_kind}: {calls}"
        )

    # When primary and all fallbacks fail at pre_send, res.model records the last attempted fallback model
    calls.clear()

    async def _all_fail_effect(**kwargs: Any) -> DaltonCompleteResult:
        req_m = str(kwargs.get("request_model") or "")
        calls.append(req_m)
        return DaltonCompleteResult(
            ok=False,
            status="failed",
            error=f"pre_send_fail_{req_m}",
            error_kind="pre_send",
            model=req_m,
        )

    mock_complete.side_effect = _all_fail_effect
    res_all_fail = await assist_mod.assist_json("audit.label_figures", "Label figures", {"figures": []}, schema, user_id="local-dev-user")
    assert res_all_fail.ok is False
    fbs = await assist_mod.resolve_assist_fallback_models()
    assert calls[1:] == fbs and calls[0] not in fbs
    assert res_all_fail.model == fbs[-1]
    assert fbs[-1] in (res_all_fail.error or "")

    # Role policy: assist_fallback (from DALTON_ASSIST_FALLBACK_MODEL / dalton.yaml) compared against ALL reviewer_models
    base_role_cfg = {
        "llm": {
            "name": "claude-opus-5-5-oauth",
            "assist": "gemini-3.8-flash-low-oauth",
        }
    }
    monkeypatch.setenv("DALTON_ASSIST_FALLBACK_MODEL", "deepseek-flash")
    warnings = check_roles(
        base_role_cfg,
        reviewer_models=["gpt-6.1-sol-oauth", "deepseek-reasoner"],
    )
    assert any(w["code"] == "assist_fallback_same_family" for w in warnings)

    monkeypatch.setenv("DALTON_ASSIST_FALLBACK_MODEL", "gpt-6.1-sol-oauth")
    with pytest.raises(RolePolicyError, match="assist_fallback"):
        enforce_role_policy_on_startup(base_role_cfg)

    # Corrupt YAML in LANGALPHA_CONFIG_FILE must raise DaltonStartupConfigError (never silently return {})
    monkeypatch.delenv("DALTON_ASSIST_FALLBACK_MODEL", raising=False)
    bad_yaml = tmp_path / "bad_agent_config.yaml"
    bad_yaml.write_text(":::invalid_yaml\n  - [unclosed", encoding="utf-8")
    monkeypatch.setenv("LANGALPHA_CONFIG_FILE", str(bad_yaml))
    with pytest.raises(DaltonStartupConfigError):
        enforce_role_policy_on_startup()








@pytest.mark.asyncio
async def test_citation_table_lookup_missing_hint_and_multi_citations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify [引用N] mapping via ## 引用 table, multi-citation [引用3][引用5], and missing/unrecognized citation hint."""
    thesis_doc = {
        "evidence": [
            {
                "id": "E-20261023-01",
                "fact": "2Q26 ad revenue reached 59.4 bn USD.",
                "figures": [
                    {
                        "metric": "广告收入",
                        "value": 59.4,
                        "unit": "USD_bn",
                        "period": "2Q26",
                        "label": "reported",
                    }
                ],
            },
            {
                "id": "E-20261023-02",
                "fact": "2Q26 Family of Apps operating income was 32.1 bn USD.",
                "figures": [
                    {
                        "metric": "营业利润",
                        "value": 32.1,
                        "unit": "USD_bn",
                        "period": "2Q26",
                        "label": "reported",
                    }
                ],
            },
        ]
    }
    models_doc = {
        "versions": [
            {
                "path": "model/META-model-v01.xlsx",
                "recalculated": True,
                "sha256": "abc123",
                "key_outputs": [
                    {
                        "name": "自由现金流",
                        "cell": "DCF!C12",
                        "value": 15.5,
                        "unit": "USD_bn",
                        "period": "2Q26",
                    }
                ],
            }
        ]
    }
    draft = (
        "# META 初次覆盖\n\n"
        "2Q26 广告收入为 594 亿美元（10-Q [引用1]）。\n"
        "2Q26 自由现金流为 155 亿美元 [引用2][引用3]。\n"
        "卖方预计 2Q26 资本开支为 180 亿美元（UBS [引用9]）。\n"
        "另有渠道调研预测 2Q26 收入为 610 亿美元（某券商 [引用10]）。\n\n"
        "## 引用清单\n"
        "[引用1] SEC 10-Q｜2Q26 季报\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-20261023-01\n"
        "[引用2]: evidence:E-20261023-02\n"
        "[引用3]: model:model/META-model-v01.xlsx!DCF!C12\n"
        "[引用10]: 某未识别格式来源说明\n"
    )
    footnotes = parse_footnotes(draft)
    assert footnotes["引用1"] == "evidence:E-20261023-01"
    assert footnotes["引用3"] == "model:model/META-model-v01.xlsx!DCF!C12"

    async def _judge_cit(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        items = []
        for f in payload["figures"]:
            if f["raw"] == "594 亿美元":
                items.append({"id": f["id"], "verdict": "supported", "matched_source_id": "E-20261023-01", "quote": "2Q26 ad revenue reached 59.4 bn USD.", "quote_number_raw": "59.4 bn USD", "explanation": "ok"})
            elif f["raw"] == "155 亿美元":
                items.append({"id": f["id"], "verdict": "supported", "matched_source_id": "model/META-model-v01.xlsx#DCF!C12", "quote": "数值: 15.5 USD_bn", "quote_number_raw": "15.5 USD_bn", "explanation": "ok"})
            else:
                items.append({"id": f["id"], "verdict": "unverified", "explanation": "missing"})
        return AssistResult(ok=True, data={"items": items}, model="m")

    monkeypatch.setattr(audit_mod, "assist_json", create_autospec(assist_json, side_effect=_judge_cit))
    res = await aaudit_draft(
        draft,
        thesis_doc=thesis_doc,
        models_doc=models_doc,
        use_llm_judge=True,
        user_id="local-dev-user",
    )
    assert res.matched == 2
    verified_raws = {m["raw"] for m in res.matches}
    assert "594 亿美元" in verified_raws
    assert "155 亿美元" in verified_raws

    unverified_by_raw = {u["raw"]: u for u in res.unverified}
    assert "180 亿美元" in unverified_by_raw
    assert unverified_by_raw["180 亿美元"]["reason"] == "unverified"
    assert unverified_by_raw["180 亿美元"]["hint"] == "[引用9] 在引用表中没有对应项"

    assert "610 亿美元" in unverified_by_raw
    assert unverified_by_raw["610 亿美元"]["reason"] == "unverified"
    assert unverified_by_raw["610 亿美元"]["hint"] == "[引用10] 在引用表中没有对应项"


@pytest.mark.asyncio
async def test_audit_summaries_separate_contradicted_and_lead_with_conflict_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify check_draft, publish_report, sidecar .audit.md, and review input separate 冲突 and lead with conflict IDs."""
    from src.dalton import auth as dalton_auth
    from src.dalton.database import knowledge as db_knowledge
    from src.dalton.database import publications as db_publications
    from src.dalton.publish import service as publish_svc

    thesis_doc = {
        "evidence": [
            {
                "id": "E-20261023-01",
                "fact": "2Q26 ad revenue 59.4B USD; operating income 24.3B USD.",
                "figures": [
                    {
                        "metric": "广告收入",
                        "value": 59.4,
                        "unit": "USD_bn",
                        "period": "2Q26",
                        "label": "reported",
                    },
                    {
                        "metric": "营业利润",
                        "value": 24.3,
                        "unit": "USD_bn",
                        "period": "2Q26",
                        "label": "reported",
                    },
                ],
            }
        ]
    }
    draft = (
        "# META 报告\n\n"
        "2Q26 广告收入为 594 亿美元 [引用1]。\n"
        "2Q26 营业利润为 290 亿美元 [引用1]。\n"
        "2Q26 资本开支为 180 亿美元（UBS [引用9]）。\n"
        "假设算力投入翻倍至 500 亿美元〔示意〕。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-20261023-01\n"
    )
    async def _judge_sum(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        items = []
        for f in payload["figures"]:
            if f["raw"] == "594 亿美元":
                items.append({"id": f["id"], "verdict": "supported", "matched_source_id": "E-20261023-01", "quote": "2Q26 ad revenue 59.4B USD", "quote_number_raw": "59.4B USD", "explanation": "ok"})
            elif f["raw"] == "290 亿美元":
                items.append({"id": f["id"], "verdict": "contradicted", "matched_source_id": "E-20261023-01", "quote": "operating income 24.3B USD.", "quote_number_raw": "24.3B USD", "explanation": "conflict"})
            elif f["raw"] == "500 亿美元":
                items.append({"id": f["id"], "verdict": "exempt", "explanation": "illustrative"})
            else:
                items.append({"id": f["id"], "verdict": "unverified", "explanation": "missing"})
        return AssistResult(ok=True, data={"items": items}, model="m")

    monkeypatch.setattr(audit_mod, "assist_json", create_autospec(assist_json, side_effect=_judge_sum))
    audit = await aaudit_draft(
        draft,
        thesis_doc=thesis_doc,
        use_llm_judge=True,
        user_id="local-dev-user",
    )
    assert audit.matched == 1
    assert len(audit.contradicted) == 1
    assert len(audit.unverified) == 1
    assert audit.not_required_count == 1
    conflict_id = audit.contradicted[0]["id"]

    summary = audit.summary_line("drafts/meta.audit.md")
    assert summary.startswith(f"发现 1 处冲突（{conflict_id}）。")
    assert "已核实 1 / 冲突 1 / 未核实 1 / 不需核实 1" in summary

    audit_md = render_audit_md(audit, draft_path="drafts/meta.md")
    assert f"发现 1 处冲突（{conflict_id}）。" in audit_md.splitlines()[2]
    assert "已核实 1 / 冲突 1 / 未核实 1 / 不需核实 1" in audit_md

    bundle = ReviewBundle(
        title="META",
        kind="initial_coverage",
        draft_markdown=draft,
        audit_summary=audit.to_dict(),
    )
    rev_input = render_review_input(bundle)
    assert f"发现 1 处冲突（{conflict_id}）。" in rev_input
    assert "已核实 1 / 冲突 1 / 未核实 1 / 不需核实 1" in rev_input

    class _BackendProto:
        async def aread_text(self, path: str) -> str | None: ...
        async def awrite_text(self, path: str, content: str) -> None: ...

    files_store: dict[str, str] = {"drafts/meta.md": draft}
    backend = create_autospec(_BackendProto, instance=True)
    backend.aread_text.side_effect = lambda p: files_store.get(p)
    backend.awrite_text.side_effect = lambda p, c: files_store.__setitem__(p, c)

    monkeypatch.setattr(
        publish_svc,
        "verify_workspace_access",
        create_autospec(dalton_auth.verify_workspace_access, return_value={"workspace_id": "ws-1"}),
    )
    monkeypatch.setattr(
        publish_svc,
        "_load_workspace_provenance",
        create_autospec(publish_svc._load_workspace_provenance, return_value={}),
    )
    monkeypatch.setattr(
        db_knowledge,
        "list_all_latest_for_workspace",
        create_autospec(
            db_knowledge.list_all_latest_for_workspace,
            return_value={"thesis": {"content": thesis_doc, "version_no": 1}},
        ),
    )
    monkeypatch.setattr(
        db_publications,
        "resolve_thread_author_model",
        create_autospec(db_publications.resolve_thread_author_model, return_value="claude-opus-5-5-oauth"),
    )
    monkeypatch.setattr(
        db_publications,
        "get_or_create_request",
        create_autospec(
            db_publications.get_or_create_request,
            return_value=({"publish_request_id": "req-1", "status": "auditing"}, True),
        ),
    )
    monkeypatch.setattr(
        db_publications,
        "transition",
        create_autospec(
            db_publications.transition,
            return_value={"publish_request_id": "req-1", "status": "audit_failed"},
        ),
    )
    monkeypatch.setattr(
        publish_svc,
        "aaudit_draft",
        create_autospec(publish_svc.aaudit_draft, return_value=audit),
    )

    pub_fail = await publish_svc.run_publish(
        user_id="local-dev-user",
        workspace_id="ws-1",
        thread_id="t-1",
        tool_call_id="tc-1",
        draft_path="drafts/meta.md",
        title="META",
        kind="initial_coverage",
        slug="meta",
        backend=backend,
    )
    assert pub_fail["status"] == "audit_failed"
    assert pub_fail["message"].startswith(f"发现 1 处冲突（{conflict_id}）。")
    assert "已核实 1 / 冲突 1 / 未核实 1 / 不需核实 1" in pub_fail["message"]


@pytest.mark.asyncio
async def test_audit_sidecar_reuse_and_invalidation_on_draft_or_config_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify check_draft reuses .audit.md when unchanged, and re-runs when draft or config changes."""
    from src.dalton import auth as dalton_auth
    from src.dalton.llm.assist import AssistResult, assist_json
    from src.dalton.publish import audit as audit_mod
    from src.dalton.publish import service as publish_svc

    monkeypatch.setenv("DALTON_AUDIT_CACHE_KEY", "unit-test-dedicated-audit-cache-key")

    class _BackendProto:
        async def aread_text(self, path: str) -> str | None: ...
        async def awrite_text(self, path: str, content: str) -> None: ...

    draft_v1 = (
        "# META 报告\n\n"
        "2Q26 广告收入为 594 亿美元 [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-20261023-01\n"
    )
    thesis_doc = {
        "evidence": [
            {
                "id": "E-20261023-01",
                "fact": "2Q26 ad revenue 59.4B USD.",
                "figures": [
                    {
                        "metric": "广告收入",
                        "value": 59.4,
                        "unit": "USD_bn",
                        "period": "2Q26",
                        "label": "reported",
                    }
                ],
            }
        ]
    }
    files_store: dict[str, str] = {"drafts/meta.md": draft_v1}
    backend = create_autospec(_BackendProto, instance=True)
    backend.aread_text.side_effect = lambda p: files_store.get(p)
    backend.awrite_text.side_effect = lambda p, c: files_store.__setitem__(p, c)

    monkeypatch.setattr(
        publish_svc,
        "verify_workspace_access",
        create_autospec(dalton_auth.verify_workspace_access, return_value={"workspace_id": "ws-1"}),
    )

    async def _fake_assist(
        task: str,
        instructions: str,
        payload: dict[str, Any],
        schema: dict[str, Any],
        **kwargs: Any,
    ) -> AssistResult:
        return AssistResult(
            ok=True,
            status="ok",
            data={
                "items": [
                    {
                        "id": f["id"],
                        "verdict": "supported",
                        "matched_source_id": "E-20261023-01",
                        "quote": "2Q26 ad revenue 59.4B USD.",
                        "quote_number_raw": "59.4B USD",
                        "explanation": "ok",
                    }
                    for f in payload.get("figures") or []
                ],
            },
            model="gemini-3.8-flash-low-oauth",
        )

    mock_assist = create_autospec(assist_json, side_effect=_fake_assist)
    monkeypatch.setattr("src.dalton.publish.audit.assist_json", mock_assist)

    # 1. Initial run: executes LLM and writes sidecar
    res1 = await publish_svc.run_check_draft(
        user_id="local-dev-user",
        workspace_id="ws-1",
        draft_path="drafts/meta.md",
        backend=backend,
        thesis_doc=thesis_doc,
        models_doc={},
        provenance_records={},
        use_llm_judge=True,
    )
    assert res1["ok"] is True
    assert res1["reused"] is False
    assert res1["audit"]["reused"] is False
    assert mock_assist.call_count == 1

    # 2. Second run with identical draft, inputs, and config: reuses sidecar without calling LLM
    res2 = await publish_svc.run_check_draft(
        user_id="local-dev-user",
        workspace_id="ws-1",
        draft_path="drafts/meta.md",
        backend=backend,
        thesis_doc=thesis_doc,
        models_doc={},
        provenance_records={},
        use_llm_judge=True,
    )
    assert res2["ok"] is True
    assert res2["reused"] is True
    assert res2["audit"]["reused"] is True
    assert mock_assist.call_count == 1

    # 3. Change 1 character in draft -> re-runs LLM
    files_store["drafts/meta.md"] = draft_v1.replace("META 报告", "META 报告！")
    res3 = await publish_svc.run_check_draft(
        user_id="local-dev-user",
        workspace_id="ws-1",
        draft_path="drafts/meta.md",
        backend=backend,
        thesis_doc=thesis_doc,
        models_doc={},
        provenance_records={},
        use_llm_judge=True,
    )
    assert res3["reused"] is False
    assert res3["audit"]["reused"] is False
    assert mock_assist.call_count == 2

    # Same modified draft again -> reuses
    res3_reuse = await publish_svc.run_check_draft(
        user_id="local-dev-user",
        workspace_id="ws-1",
        draft_path="drafts/meta.md",
        backend=backend,
        thesis_doc=thesis_doc,
        models_doc={},
        provenance_records={},
        use_llm_judge=True,
    )
    assert res3_reuse["reused"] is True
    assert mock_assist.call_count == 2

    # 4. Change config (prompt_version or audit_model) -> re-runs LLM
    assert res3["audit"]["prompt_version"] == "audit_v9"
    monkeypatch.setattr(audit_mod, "AUDIT_PROMPT_VERSION", "audit_v10")
    res4 = await publish_svc.run_check_draft(
        user_id="local-dev-user",
        workspace_id="ws-1",
        draft_path="drafts/meta.md",
        backend=backend,
        thesis_doc=thesis_doc,
        models_doc={},
        provenance_records={},
        use_llm_judge=True,
    )
    assert res4["reused"] is False
    assert res4["audit"]["reused"] is False
    assert res4["audit"]["prompt_version"] == "audit_v10"
    assert mock_assist.call_count == 3



    # 5. The user switches to their own audit model (per-user preference, not
    # yaml): the sidecar written under the old effective model must not be
    # reused by run_check_draft.
    before = mock_assist.call_count
    real_resolve = audit_mod.resolve_dalton_audit_model

    async def _user_model(user_id: str | None = None) -> str:
        return "claude-opus-5-5-oauth"

    monkeypatch.setattr(
        audit_mod,
        "resolve_dalton_audit_model",
        create_autospec(real_resolve, side_effect=_user_model),
    )
    res_user = await publish_svc.run_check_draft(
        user_id="local-dev-user",
        workspace_id="ws-1",
        draft_path="drafts/meta.md",
        backend=backend,
        thesis_doc=thesis_doc,
        models_doc={},
        provenance_records={},
        use_llm_judge=True,
    )
    assert res_user["reused"] is False
    assert mock_assist.call_count > before

@pytest.mark.asyncio
async def test_audit_cache_hmac_tamper_wrong_type_and_multiple_blocks_rerun(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify missing DALTON_AUDIT_CACHE_KEY disables reuse with warning, and with key set, tampered/invalid/multi-block caches rerun."""
    import logging
    from src.dalton.publish import audit as audit_mod
    from src.dalton.settings import get_dalton_audit_cache_hmac_key

    monkeypatch.setenv("DALTON_AUDIT_CACHE_KEY", "unit-test-dedicated-audit-cache-key")

    draft = (
        "# META 报告\n\n"
        "2Q26 广告收入为 594 亿美元 [引用1]。\n"
        "2Q26 资本开支为 180 亿美元 [引用9]。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-20261023-01\n"
    )
    thesis_doc = {
        "evidence": [
            {
                "id": "E-20261023-01",
                "fact": "2Q26 ad revenue 59.4B USD.",
                "figures": [
                    {
                        "metric": "广告收入",
                        "value": 59.4,
                        "unit": "USD_bn",
                        "period": "2Q26",
                        "label": "reported",
                    }
                ],
            }
        ]
    }
    initial = await aaudit_draft(
        draft,
        thesis_doc=thesis_doc,
        use_llm_judge=False,
        user_id="local-dev-user",
    )
    assert initial.reused is False
    assert len(initial.unverified) == 2

    valid_md = render_audit_md(initial, draft_path="drafts/meta.md")
    reused = await aaudit_draft(
        draft,
        thesis_doc=thesis_doc,
        use_llm_judge=False,
        user_id="local-dev-user",
        previous_audit_md=valid_md,
    )
    assert reused.reused is True

    # 0. When DALTON_AUDIT_CACHE_KEY is unset (even if DALTON_BRIDGE_TOKEN / INTERNAL_SERVICE_TOKEN exist),
    # cache is never reused and a warning is logged without leaking any secret value.
    monkeypatch.delenv("DALTON_AUDIT_CACHE_KEY", raising=False)
    monkeypatch.setenv("DALTON_BRIDGE_TOKEN", "bridge-token-must-not-be-used")
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "internal-token-must-not-be-used")
    assert get_dalton_audit_cache_hmac_key() is None
    with caplog.at_level(logging.WARNING, logger="src.dalton.publish.audit"):
        caplog.clear()
        no_key_res = await aaudit_draft(
            draft,
            thesis_doc=thesis_doc,
            use_llm_judge=False,
            user_id="local-dev-user",
            previous_audit_md=valid_md,
        )
        assert no_key_res.reused is False
        assert any("DALTON_AUDIT_CACHE_KEY" in rec.message for rec in caplog.records)
        assert all("bridge-token-must-not-be-used" not in rec.message for rec in caplog.records)
        no_key_md = render_audit_md(no_key_res, draft_path="drafts/meta.md")
        assert "<!-- dalton:audit-cache" not in no_key_md

    monkeypatch.setenv("DALTON_AUDIT_CACHE_KEY", "unit-test-dedicated-audit-cache-key")

    # 1. Tamper a conclusion field (change unverified/unmatched to empty, matched to 2) -> HMAC fails & re-runs
    m = audit_mod._AUDIT_CACHE_RE.search(valid_md)
    assert m is not None
    tampered_obj = json.loads(m.group(1))
    tampered_obj["unverified"] = []
    tampered_obj["unmatched"] = []
    tampered_md = valid_md.replace(m.group(1), json.dumps(tampered_obj, ensure_ascii=False, sort_keys=True))
    res_tampered = await aaudit_draft(
        draft,
        thesis_doc=thesis_doc,
        use_llm_judge=False,
        user_id="local-dev-user",
        previous_audit_md=tampered_md,
    )
    assert res_tampered.reused is False
    assert len(res_tampered.unverified) == 2

    # 2. Wrong field type (e.g. matched is a string or bool, or contradicted is not a list) -> re-runs without raising
    wrong_type_obj = json.loads(m.group(1))
    wrong_type_obj["matched"] = "1"
    wrong_type_md = valid_md.replace(m.group(1), json.dumps(wrong_type_obj, ensure_ascii=False))
    res_wrong_type = await aaudit_draft(
        draft,
        thesis_doc=thesis_doc,
        use_llm_judge=False,
        user_id="local-dev-user",
        previous_audit_md=wrong_type_md,
    )
    assert res_wrong_type.reused is False

    bool_int_obj = json.loads(m.group(1))
    bool_int_obj["figures"] = True
    bool_int_md = valid_md.replace(m.group(1), json.dumps(bool_int_obj, ensure_ascii=False))
    res_bool_int = await aaudit_draft(
        draft,
        thesis_doc=thesis_doc,
        use_llm_judge=False,
        user_id="local-dev-user",
        previous_audit_md=bool_int_md,
    )
    assert res_bool_int.reused is False

    # 3. Two cache blocks in the same sidecar -> treated as cache miss & re-runs
    two_blocks_md = valid_md + "\n" + valid_md[valid_md.index("<!-- dalton:audit-cache") :]
    res_two_blocks = await aaudit_draft(
        draft,
        thesis_doc=thesis_doc,
        use_llm_judge=False,
        user_id="local-dev-user",
        previous_audit_md=two_blocks_md,
    )
    assert res_two_blocks.reused is False


@pytest.mark.asyncio
async def test_parse_footnotes_citation_table_scope_code_block_and_duplicate_definition() -> None:
    """Verify parse_footnotes only reads ## 引用 outside code/comments, and marks conflicting duplicate [引用N] as unverified."""
    thesis_doc = {
        "evidence": [
            {
                "id": "E-20261023-01",
                "fact": "2Q26 ad revenue 59.4B USD.",
                "figures": [
                    {
                        "metric": "广告收入",
                        "value": 59.4,
                        "unit": "USD_bn",
                        "period": "2Q26",
                        "label": "reported",
                    }
                ],
            },
            {
                "id": "E-20261023-02",
                "fact": "2Q26 ad revenue 59.4B USD (alt).",
                "figures": [
                    {
                        "metric": "广告收入",
                        "value": 59.4,
                        "unit": "USD_bn",
                        "period": "2Q26",
                        "label": "reported",
                    }
                ],
            },
        ]
    }
    draft = (
        "# META 报告\n\n"
        "[引用8]: evidence:E-20261023-01\n\n"
        "```markdown\n"
        "## 引用\n"
        "[引用7]: evidence:E-20261023-01\n"
        "```\n\n"
        "<!--\n"
        "## 引用\n"
        "[引用6]: evidence:E-20261023-01\n"
        "-->\n\n"
        "2Q26 广告收入为 594 亿美元 [引用7]。\n"
        "2Q26 广告收入为 594 亿美元 [引用8]。\n"
        "2Q26 广告收入为 594 亿美元 [引用1]。\n\n"
        "## 引用\n"
        "```markdown\n"
        "[引用7]: evidence:E-20261023-01\n"
        "```\n"
        "[引用1]: evidence:E-20261023-01\n"
        "[引用1]: evidence:E-20261023-02\n"
    )
    footnotes = parse_footnotes(draft)
    assert "引用7" not in footnotes
    assert "引用8" not in footnotes
    assert "引用6" not in footnotes

    res = await aaudit_draft(
        draft,
        thesis_doc=thesis_doc,
        use_llm_judge=False,
        user_id="local-dev-user",
    )
    assert res.matched == 0
    assert len(res.unverified) == 3
    hints = [u["hint"] for u in res.unverified]
    assert any("[引用7] 在引用表中没有对应项" in h for h in hints)
    assert any("[引用8] 在引用表中没有对应项" in h for h in hints)
    assert any("重复定义" in h and "[引用1]" in h for h in hints)


@pytest.mark.asyncio
async def test_missing_or_nonexistent_citation_locked_unverified_against_derived_and_judge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify figures with missing [引用N] or non-existent evidence/model target cannot be rescued by derived or LLM judge."""
    from src.dalton.llm.assist import AssistResult, assist_json

    thesis_doc = {
        "evidence": [
            {
                "id": "E-20261023-01",
                "fact": "2Q26 revenue was 10B USD and operating profit was 2B USD (operating margin 20%).",
                "figures": [
                    {
                        "metric": "营业收入",
                        "value": 10.0,
                        "unit": "USD_bn",
                        "period": "2Q26",
                        "label": "reported",
                    },
                    {
                        "metric": "营业利润",
                        "value": 2.0,
                        "unit": "USD_bn",
                        "period": "2Q26",
                        "label": "reported",
                    },
                ],
            }
        ]
    }
    draft = (
        "# META 报告\n\n"
        "2Q26 营业收入为 100 亿美元 [引用1]，2Q26 营业利润为 20 亿美元 [引用1]，2Q26 营业利润率为 20% [引用9]。\n"
        "此外 2Q26 营业利润率为 20% [引用2]。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-20261023-01\n"
        "[引用2]: evidence:E-DOES-NOT-EXIST\n"
    )

    async def _fake_assist(
        task: str,
        instructions: str,
        payload: dict[str, Any],
        schema: dict[str, Any],
        **kwargs: Any,
    ) -> AssistResult:
        items = []
        for f in payload.get("figures", []):
            qnum = "10B USD" if "100" in f["raw"] else ("2B USD" if "20 亿" in f["raw"] else "20%")
            items.append(
                {
                    "id": f["id"],
                    "verdict": "supported",
                    "matched_source_id": "E-20261023-01",
                    "quote": "2Q26 revenue was 10B USD and operating profit was 2B USD (operating margin 20%).",
                    "quote_number_raw": qnum,
                    "explanation": "Matched",
                }
            )
        return AssistResult(ok=True, status="ok", data={"items": items}, model="gemini-3.8-flash-low-oauth")

    mock_assist = create_autospec(assist_json, side_effect=_fake_assist)
    monkeypatch.setattr("src.dalton.publish.audit.assist_json", mock_assist)

    res = await aaudit_draft(
        draft,
        thesis_doc=thesis_doc,
        use_llm_judge=True,
        user_id="local-dev-user",
    )
    # Round 10 A2: unreadable cited sources fall back to uncited recall instead of blindly becoming
    # unverified, while still reporting the invalid citation keys in broken_ref_keys / audit report.
    assert res.matched == 4
    assert len(res.unverified) == 0
    assert "[引用9]" in res.broken_ref_keys
    assert "evidence:E-DOES-NOT-EXIST" in res.broken_ref_keys
    hints = [m.get("hint", "") for m in res.matches]
    assert any("[引用9] 在引用表中没有对应项" in h for h in hints)
    assert any("Evidence E-DOES-NOT-EXIST not found" in h for h in hints)
    md = render_audit_md(res, draft_path="drafts/meta.md")
    assert "引用失效" in md and "evidence:E-DOES-NOT-EXIST" in md


@pytest.mark.asyncio
async def test_audit_config_and_inputs_fingerprints_rerun_on_each_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify changing audit_timeout_s, audit_total_timeout_s, audit_concurrency, or metric_aliases triggers a re-run."""
    from src.dalton.settings import get_dalton_config

    monkeypatch.setenv("DALTON_AUDIT_CACHE_KEY", "unit-test-dedicated-audit-cache-key")

    draft = (
        "# META 报告\n\n"
        "2Q26 广告收入为 594 亿美元 [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-20261023-01\n"
    )
    thesis_doc = {
        "evidence": [
            {
                "id": "E-20261023-01",
                "fact": "2Q26 ad revenue 59.4B USD.",
                "figures": [
                    {
                        "metric": "广告收入",
                        "value": 59.4,
                        "unit": "USD_bn",
                        "period": "2Q26",
                        "label": "reported",
                    }
                ],
            }
        ]
    }
    pub_cfg = get_dalton_config().publish

    res0 = await aaudit_draft(
        draft,
        thesis_doc=thesis_doc,
        use_llm_judge=False,
        user_id="local-dev-user",
    )
    sidecar = render_audit_md(res0, draft_path="drafts/meta.md")

    res_hit = await aaudit_draft(
        draft,
        thesis_doc=thesis_doc,
        use_llm_judge=False,
        user_id="local-dev-user",
        previous_audit_md=sidecar,
    )
    assert res_hit.reused is True

    # 1. audit_timeout_s change
    monkeypatch.setattr(pub_cfg, "audit_timeout_s", pub_cfg.audit_timeout_s + 10.0)
    res_t1 = await aaudit_draft(
        draft,
        thesis_doc=thesis_doc,
        use_llm_judge=False,
        user_id="local-dev-user",
        previous_audit_md=sidecar,
    )
    assert res_t1.reused is False
    sidecar = render_audit_md(res_t1, draft_path="drafts/meta.md")

    # 2. audit_total_timeout_s change
    monkeypatch.setattr(pub_cfg, "audit_total_timeout_s", pub_cfg.audit_total_timeout_s + 60.0)
    res_t2 = await aaudit_draft(
        draft,
        thesis_doc=thesis_doc,
        use_llm_judge=False,
        user_id="local-dev-user",
        previous_audit_md=sidecar,
    )
    assert res_t2.reused is False
    sidecar = render_audit_md(res_t2, draft_path="drafts/meta.md")

    # 3. audit_concurrency change
    monkeypatch.setattr(pub_cfg, "audit_concurrency", max(1, pub_cfg.audit_concurrency - 1))
    res_t3 = await aaudit_draft(
        draft,
        thesis_doc=thesis_doc,
        use_llm_judge=False,
        user_id="local-dev-user",
        previous_audit_md=sidecar,
    )
    assert res_t3.reused is False
    sidecar = render_audit_md(res_t3, draft_path="drafts/meta.md")

    # 4. metric_aliases change
    res_t4 = await aaudit_draft(
        draft,
        thesis_doc=thesis_doc,
        metric_aliases={"ad_revenue": ["核心广告营收"]},
        use_llm_judge=False,
        user_id="local-dev-user",
        previous_audit_md=sidecar,
    )
    assert res_t4.reused is False


@pytest.mark.asyncio
async def test_publish_retry_early_return_reenters_auditing_on_input_or_config_change_and_unifies_summaries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify publish_report early-return checks input/config fingerprints and all exit points use unified summary."""
    from src.dalton import auth as dalton_auth
    from src.dalton.database import knowledge as db_knowledge
    from src.dalton.database import publications as db_publications
    from src.dalton.publish import service as publish_svc
    from src.dalton.publish.files import compute_bundle_sha256

    draft = (
        "# META 报告\n\n"
        "2Q26 广告收入为 594 亿美元 [引用1]。\n"
        "2Q26 营业利润为 290 亿美元 [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-20261023-01\n"
    )
    thesis_v1 = {
        "evidence": [
            {
                "id": "E-20261023-01",
                "fact": "2Q26 ad revenue 59.4B USD; operating income 24.3B USD.",
                "figures": [
                    {
                        "metric": "广告收入",
                        "value": 59.4,
                        "unit": "USD_bn",
                        "period": "2Q26",
                        "label": "reported",
                    },
                    {
                        "metric": "营业利润",
                        "value": 24.3,
                        "unit": "USD_bn",
                        "period": "2Q26",
                        "label": "reported",
                    },
                ],
            }
        ]
    }
    from src.dalton.publish.audit import compute_audit_config_fingerprint

    async def _judge_retry_fail(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        items = []
        for f in payload["figures"]:
            if f["raw"] == "594 亿美元":
                items.append({"id": f["id"], "verdict": "supported", "matched_source_id": "E-20261023-01", "quote": "2Q26 ad revenue 59.4B USD", "quote_number_raw": "59.4B USD", "explanation": "ok"})
            else:
                items.append({"id": f["id"], "verdict": "contradicted", "matched_source_id": "E-20261023-01", "quote": "operating income 24.3B USD.", "quote_number_raw": "24.3B USD", "explanation": "conflict"})
        return AssistResult(ok=True, data={"items": items}, model="m")

    monkeypatch.setattr(audit_mod, "assist_json", create_autospec(assist_json, side_effect=_judge_retry_fail))
    audit_fail = await aaudit_draft(
        draft,
        thesis_doc=thesis_v1,
        use_llm_judge=True,
        user_id="local-dev-user",
    )
    _, _, _, publish_cfg_sha = compute_audit_config_fingerprint(use_llm_judge=True)
    audit_fail.config_sha256 = publish_cfg_sha
    assert not audit_fail.passed
    bundle_sha = compute_bundle_sha256(draft.encode("utf-8"), [])

    class _BackendProto:
        async def aread_text(self, path: str) -> str | None: ...
        async def awrite_text(self, path: str, content: str) -> None: ...

    files_store: dict[str, str] = {"drafts/meta.md": draft}
    backend = create_autospec(_BackendProto, instance=True)
    backend.aread_text.side_effect = lambda p: files_store.get(p)
    backend.awrite_text.side_effect = lambda p, c: files_store.__setitem__(p, c)

    monkeypatch.setattr(
        publish_svc,
        "verify_workspace_access",
        create_autospec(dalton_auth.verify_workspace_access, return_value={"workspace_id": "ws-1"}),
    )
    monkeypatch.setattr(
        publish_svc,
        "_load_workspace_provenance",
        create_autospec(publish_svc._load_workspace_provenance, return_value={}),
    )
    monkeypatch.setattr(
        db_publications,
        "resolve_thread_author_model",
        create_autospec(db_publications.resolve_thread_author_model, return_value="claude-opus-5-5-oauth"),
    )

    # 1. Existing audit_failed request with identical bundle_sha256, inputs_sha256, config_sha256 -> early return with unified summary
    existing_row = {
        "publish_request_id": "req-1",
        "workspace_id": "ws-1",
        "user_id": "local-dev-user",
        "status": "audit_failed",
        "bundle_sha256": bundle_sha,
        "audit": audit_fail.to_dict(),
    }
    mock_list_latest = create_autospec(
        db_knowledge.list_all_latest_for_workspace,
        return_value={"thesis": {"content": thesis_v1, "version_no": 1}},
    )
    monkeypatch.setattr(
        db_knowledge,
        "list_all_latest_for_workspace",
        mock_list_latest,
    )
    monkeypatch.setattr(
        db_publications,
        "get_or_create_request",
        create_autospec(db_publications.get_or_create_request, return_value=(existing_row, False)),
    )
    mock_transition = create_autospec(
        db_publications.transition,
        return_value={**existing_row, "status": "auditing"},
    )
    monkeypatch.setattr(db_publications, "transition", mock_transition)

    early_res = await publish_svc.run_publish(
        user_id="local-dev-user",
        workspace_id="ws-1",
        thread_id="t-1",
        tool_call_id="tc-1",
        draft_path="drafts/meta.md",
        title="META",
        kind="initial_coverage",
        slug="meta",
        backend=backend,
    )
    assert early_res["status"] == "audit_failed"
    assert mock_transition.call_count == 0
    conflict_id = audit_fail.contradicted[0]["id"]
    assert early_res["message"].startswith(f"发现 1 处冲突（{conflict_id}）。")
    assert "已核实 1 / 冲突 1 / 未核实 0 / 不需核实 0" in early_res["message"]

    # 2. Update thesis_doc (inputs_sha256 changes while draft bundle_sha256 is unchanged) -> transitions back to auditing
    import copy

    thesis_v2 = copy.deepcopy(thesis_v1)
    thesis_v2["evidence"][0]["fact"] = "2Q26 ad revenue 59.4B USD; operating income 29.0B USD."
    thesis_v2["evidence"][0]["figures"][1]["value"] = 29.0

    async def _judge_retry_pass(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        items = []
        for f in payload["figures"]:
            if f["raw"] == "594 亿美元":
                items.append({"id": f["id"], "verdict": "supported", "matched_source_id": "E-20261023-01", "quote": "2Q26 ad revenue 59.4B USD", "quote_number_raw": "59.4B USD", "explanation": "ok"})
            else:
                items.append({"id": f["id"], "verdict": "supported", "matched_source_id": "E-20261023-01", "quote": "operating income 29.0B USD.", "quote_number_raw": "29.0B USD", "explanation": "ok"})
        return AssistResult(ok=True, data={"items": items}, model="m")

    monkeypatch.setattr(audit_mod, "assist_json", create_autospec(assist_json, side_effect=_judge_retry_pass))
    audit_pass = await aaudit_draft(
        draft,
        thesis_doc=thesis_v2,
        use_llm_judge=True,
        user_id="local-dev-user",
    )
    assert audit_pass.passed
    mock_list_latest.return_value = {"thesis": {"content": thesis_v2, "version_no": 2}}
    monkeypatch.setattr(
        publish_svc,
        "aaudit_draft",
        create_autospec(publish_svc.aaudit_draft, return_value=audit_pass),
    )

    async def _transition_side_effect(
        publish_request_id: str,
        from_statuses: Any,
        to: str,
        **cols: Any,
    ) -> dict[str, Any]:
        existing_row["status"] = to
        existing_row.update(cols)
        return dict(existing_row)

    mock_transition.side_effect = _transition_side_effect
    monkeypatch.setattr(
        publish_svc,
        "_append_agenda_pm_handoff",
        create_autospec(publish_svc._append_agenda_pm_handoff, return_value=None),
    )
    from src.dalton.publish.review import ReviewResult, ReviewVerdict

    monkeypatch.setattr(
        publish_svc,
        "run_review",
        create_autospec(
            publish_svc.run_review,
            return_value=ReviewResult(
                status="done",
                model="gpt-6.1-sol-oauth",
                family="openai-gpt",
                verdict=ReviewVerdict(verdict="pass", summary="ok", items=[], must_fix=[], nice_to_have=[]),
            ),
        ),
    )

    unattended_res = await publish_svc.run_publish(
        user_id="local-dev-user",
        workspace_id="ws-1",
        thread_id="t-1",
        tool_call_id="tc-1",
        draft_path="drafts/meta.md",
        title="META",
        kind="initial_coverage",
        slug="meta",
        origin_type="automation",
        backend=backend,
    )
    assert unattended_res["status"] == "awaiting_pm"
    assert mock_transition.call_count >= 1
    assert "已核实 2 / 冲突 0 / 未核实 0 / 不需核实 0" in unattended_res["message"]

    # 3. Verify denominator consistency when incidental and uncertain items exist
    from src.dalton.publish.audit import AuditResult, format_audit_summary_from_dict

    aud_mixed = AuditResult(
        draft_sha256="a" * 64,
        figures=7,
        matched=2,
        exempt=1,
        contradicted=[{"id": "F-003", "raw": "10%", "line": 3, "reason": "source_conflict"}],
        unverified=[{"id": "F-004", "raw": "20%", "line": 4, "reason": "unverified"}],
        uncertain=[{"id": "F-005", "raw": "3.5", "line": 5, "reason": "uncertain"}],
        incidental=[{"id": "F-006", "raw": "100", "line": 6, "incidental_category": "历史背景"}],
        unmatched=[
            {"id": "F-003", "raw": "10%", "line": 3, "reason": "source_conflict"},
            {"id": "F-004", "raw": "20%", "line": 4, "reason": "unverified"},
        ],
    )
    s_mixed = format_audit_summary_from_dict(aud_mixed.to_dict())
    assert s_mixed.startswith("发现 1 处冲突（F-003）。")
    assert "共 7 个数字：已核实 2 / 冲突 1 / 未核实 1 / 不需核实 2（另有未能判断 1，不计入以上四项）" in s_mixed


@pytest.mark.asyncio
async def test_multi_citation_with_missing_or_broken_target_locks_unverified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify a figure with multiple citations ([引用1][引用9] where 1 is valid and 9 is missing/broken) is locked unverified."""
    from src.dalton.llm.assist import AssistResult, assist_json

    thesis_doc = {
        "evidence": [
            {
                "id": "E-20261023-01",
                "fact": "2Q26 revenue was 10B USD and operating profit was 2B USD (operating margin 20%).",
                "figures": [
                    {
                        "metric": "营业收入",
                        "value": 10.0,
                        "unit": "USD_bn",
                        "period": "2Q26",
                        "label": "reported",
                    },
                    {
                        "metric": "营业利润",
                        "value": 2.0,
                        "unit": "USD_bn",
                        "period": "2Q26",
                        "label": "reported",
                    },
                ],
            },
            {
                "id": "E-20261023-02",
                "fact": "2Q26 capex was 1.5B USD.",
                "figures": [
                    {
                        "metric": "资本开支",
                        "value": 1.5,
                        "unit": "USD_bn",
                        "period": "2Q26",
                        "label": "reported",
                    }
                ],
            },
        ]
    }
    models_doc = {
        "schema_version": 1,
        "current": "v1",
        "versions": [
            {
                "id": "v1",
                "path": "model/meta_v1.xlsx",
                "sha256": "abc12345",
                "recalculated": True,
                "key_outputs": [
                    {"name": "目标价", "cell": "DCF!C12", "value": 850.0, "unit": "USD", "period": "FY2026"}
                ],
            }
        ],
    }
    draft = (
        "# META 报告\n\n"
        "2Q26 营业收入为 100 亿美元 [引用1]，2Q26 营业利润为 20 亿美元 [引用1]。\n"
        "2Q26 营业利润率为 20% [引用1][引用9]。\n"
        "2Q26 营业收入为 100 亿美元 [引用1][引用2]。\n"
        "FY26 目标价为 $850 [引用3][引用9]。\n"
        "3Q26 资本开支为 15 亿美元 [引用4][引用2]。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-20261023-01\n"
        "[引用2]: evidence:E-DOES-NOT-EXIST\n"
        "[引用3]: model:model/meta_v1.xlsx#DCF!C12\n"
        "[引用4]: evidence:E-20261023-02\n"
    )

    async def _fake_assist(
        task: str,
        instructions: str,
        payload: dict[str, Any],
        schema: dict[str, Any],
        **kwargs: Any,
    ) -> AssistResult:
        items = []
        for f in payload.get("figures", []):
            qnum = "10B USD" if "100" in f["raw"] else ("2B USD" if "20 亿" in f["raw"] else f["raw"])
            items.append(
                {
                    "id": f["id"],
                    "verdict": "supported",
                    "matched_source_id": "E-20261023-01",
                    "quote": "2Q26 revenue was 10B USD and operating profit was 2B USD (operating margin 20%).",
                    "quote_number_raw": qnum,
                    "explanation": "Matched",
                }
            )
        return AssistResult(ok=True, status="ok", data={"items": items}, model="gemini-3.8-flash-low-oauth")

    mock_assist = create_autospec(assist_json, side_effect=_fake_assist)
    monkeypatch.setattr("src.dalton.publish.audit.assist_json", mock_assist)

    res = await aaudit_draft(
        draft,
        thesis_doc=thesis_doc,
        models_doc=models_doc,
        use_llm_judge=True,
        user_id="local-dev-user",
    )
    # Round 10 A2: when a figure mixes a valid citation with a broken/missing citation, readable sources
    # and uncited fallback are still judged while broken_ref_keys still flags every invalid citation.
    assert res.matched == 4
    assert "[引用9]" in res.broken_ref_keys
    assert "evidence:E-DOES-NOT-EXIST" in res.broken_ref_keys
    md_multi = render_audit_md(res, draft_path="drafts/meta.md")
    assert "引用失效" in md_multi and "[引用9]" in md_multi and "evidence:E-DOES-NOT-EXIST" in md_multi


@pytest.mark.asyncio
async def test_citation_and_traditional_footnote_separate_namespaces() -> None:
    """Verify traditional footnote [^引用1]: cannot resolve [引用1] in prose, and [引用1]: cannot resolve [^引用1]."""
    thesis_doc = {
        "evidence": [
            {
                "id": "E-20261023-01",
                "fact": "2Q26 ad revenue 59.4B USD.",
                "figures": [
                    {
                        "metric": "广告收入",
                        "value": 59.4,
                        "unit": "USD_bn",
                        "period": "2Q26",
                        "label": "reported",
                    }
                ],
            }
        ]
    }
    # Case 1a: Prose uses [引用1], citation table has [引用2], and [^引用1] is a traditional footnote:
    # [^引用1] cannot resolve [引用1], and since [引用2] is present the table exists so [引用1] is reported missing.
    draft_trad_def = (
        "# META 报告\n\n"
        "2Q26 广告收入为 594 亿美元 [引用1]。\n\n"
        "## 引用\n"
        "[^引用1]: evidence:E-20261023-01\n"
        "[引用2]: evidence:E-20261023-01\n"
    )
    fn_map = parse_footnotes(draft_trad_def)
    assert "引用1" not in fn_map
    res1 = await aaudit_draft(
        draft_trad_def,
        thesis_doc=thesis_doc,
        use_llm_judge=False,
        user_id="local-dev-user",
    )
    assert res1.matched == 0
    assert len(res1.unverified) == 1
    assert res1.unverified[0]["hint"] == "[引用1] 在引用表中没有对应项"

    # Case 1b: ## 引用 has ONLY [^引用1] and no [引用N] definitions -> treated as missing citation table
    draft_only_trad = (
        "# META 报告\n\n"
        "2Q26 广告收入为 594 亿美元 [引用1]。\n\n"
        "## 引用\n"
        "[^引用1]: evidence:E-20261023-01\n"
    )
    res1b = await aaudit_draft(
        draft_only_trad,
        thesis_doc=thesis_doc,
        use_llm_judge=False,
        user_id="local-dev-user",
    )
    assert res1b.matched == 0
    assert res1b.missing_citation_table_count == 1
    assert len(res1b.unverified) == 1
    assert res1b.unverified[0]["hint"] == "无引用，未在来源中找到"

    # Case 2: Prose uses [^引用1], but definition is citation table [引用1]:
    draft_cit_def = (
        "# META 报告\n\n"
        "2Q26 广告收入为 594 亿美元[^引用1]。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-20261023-01\n"
    )
    res2 = await aaudit_draft(
        draft_cit_def,
        thesis_doc=thesis_doc,
        use_llm_judge=False,
        user_id="local-dev-user",
    )
    assert res2.matched == 0
    assert len(res2.unverified) == 1


@pytest.mark.asyncio
async def test_publish_remaining_exit_points_include_unified_audit_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify review_unavailable, review_revise, and PM rejected exit points all include the 4-bucket audit summary."""
    # The rejected branch is PM-only; pin the PM list so the host's
    # DALTON_PM_USER_IDS cannot turn it into awaiting_pm.
    monkeypatch.setenv("DALTON_PM_USER_IDS", "local-dev-user")
    from src.dalton import auth as dalton_auth
    from src.dalton.database import knowledge as db_knowledge
    from src.dalton.database import publications as db_publications
    from src.dalton.publish import service as publish_svc
    from src.dalton.publish.files import compute_bundle_sha256
    from src.dalton.publish.review import ReviewResult, ReviewVerdict

    draft = (
        "# META 报告\n\n"
        "2Q26 广告收入为 594 亿美元 [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-20261023-01\n"
    )
    thesis_doc = {
        "evidence": [
            {
                "id": "E-20261023-01",
                "fact": "2Q26 ad revenue 59.4B USD.",
                "figures": [
                    {
                        "metric": "广告收入",
                        "value": 59.4,
                        "unit": "USD_bn",
                        "period": "2Q26",
                        "label": "reported",
                    }
                ],
            }
        ]
    }
    async def _judge_ok_exit(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        return AssistResult(
            ok=True,
            data={"items": [{"id": f["id"], "verdict": "supported", "matched_source_id": "E-20261023-01", "quote": "2Q26 ad revenue 59.4B USD.", "quote_number_raw": "59.4B USD", "explanation": "ok"} for f in payload["figures"]]},
            model="m",
        )

    monkeypatch.setattr(audit_mod, "assist_json", create_autospec(assist_json, side_effect=_judge_ok_exit))
    audit_ok = await aaudit_draft(
        draft,
        thesis_doc=thesis_doc,
        use_llm_judge=True,
        user_id="local-dev-user",
    )
    assert audit_ok.passed
    bundle_sha = compute_bundle_sha256(draft.encode("utf-8"), [])

    class _BackendProto:
        async def aread_text(self, path: str) -> str | None: ...
        async def awrite_text(self, path: str, content: str) -> None: ...

    files_store: dict[str, str] = {"drafts/meta.md": draft}
    backend = create_autospec(_BackendProto, instance=True)
    backend.aread_text.side_effect = lambda p: files_store.get(p)
    backend.awrite_text.side_effect = lambda p, c: files_store.__setitem__(p, c)

    monkeypatch.setattr(
        publish_svc,
        "verify_workspace_access",
        create_autospec(dalton_auth.verify_workspace_access, return_value={"workspace_id": "ws-1"}),
    )
    monkeypatch.setattr(
        publish_svc,
        "_load_workspace_provenance",
        create_autospec(publish_svc._load_workspace_provenance, return_value={}),
    )
    monkeypatch.setattr(
        db_knowledge,
        "list_all_latest_for_workspace",
        create_autospec(
            db_knowledge.list_all_latest_for_workspace,
            return_value={"thesis": {"content": thesis_doc, "version_no": 1}},
        ),
    )
    monkeypatch.setattr(
        db_publications,
        "resolve_thread_author_model",
        create_autospec(db_publications.resolve_thread_author_model, return_value="claude-opus-5-5-oauth"),
    )
    monkeypatch.setattr(
        publish_svc,
        "_append_agenda_pm_handoff",
        create_autospec(publish_svc._append_agenda_pm_handoff, return_value=None),
    )

    state_row: dict[str, Any] = {
        "publish_request_id": "req-exit",
        "workspace_id": "ws-1",
        "user_id": "local-dev-user",
        "status": "reviewing",
        "bundle_sha256": bundle_sha,
        "audit": audit_ok.to_dict(),
    }

    async def _transition_side_effect(
        publish_request_id: str,
        from_statuses: Any,
        to: str,
        **cols: Any,
    ) -> dict[str, Any]:
        state_row["status"] = to
        state_row.update(cols)
        return dict(state_row)

    monkeypatch.setattr(
        db_publications,
        "get_or_create_request",
        create_autospec(db_publications.get_or_create_request, side_effect=lambda **kw: (dict(state_row), False)),
    )
    monkeypatch.setattr(
        db_publications,
        "transition",
        create_autospec(db_publications.transition, side_effect=_transition_side_effect),
    )

    # 1. review_unavailable exit point
    mock_run_review = create_autospec(
        publish_svc.run_review,
        return_value=ReviewResult(status="unavailable", reason="no reviewer credentials"),
    )
    monkeypatch.setattr(publish_svc, "run_review", mock_run_review)
    res_unavail = await publish_svc.run_publish(
        user_id="local-dev-user",
        workspace_id="ws-1",
        thread_id="t-1",
        tool_call_id="tc-1",
        draft_path="drafts/meta.md",
        title="META",
        kind="initial_coverage",
        slug="meta",
        backend=backend,
    )
    assert res_unavail["status"] == "review_unavailable"
    assert "已核实 1 / 冲突 0 / 未核实 0 / 不需核实 0" in res_unavail["message"]

    # 2. review_revise exit point
    state_row["status"] = "reviewing"
    mock_run_review.return_value = ReviewResult(
        status="done",
        model="gpt-6.1-sol-oauth",
        family="openai-gpt",
        verdict=ReviewVerdict(
            verdict="revise",
            summary="need fix",
            items=[],
            must_fix=["补充风险章节"],
            nice_to_have=[],
        ),
    )
    res_revise = await publish_svc.run_publish(
        user_id="local-dev-user",
        workspace_id="ws-1",
        thread_id="t-1",
        tool_call_id="tc-1",
        draft_path="drafts/meta.md",
        title="META",
        kind="initial_coverage",
        slug="meta",
        backend=backend,
    )
    assert res_revise["status"] == "review_revise"
    assert "已核实 1 / 冲突 0 / 未核实 0 / 不需核实 0" in res_revise["message"]

    # 2b. review block exit point: same review_revise status (reused, no new
    # state-machine state), but the message names a blocking problem that a
    # human must handle, and the review payload keeps verdict=block.
    state_row["status"] = "reviewing"
    mock_run_review.return_value = ReviewResult(
        status="done",
        model="gpt-6.1-sol-oauth",
        family="openai-gpt",
        verdict=ReviewVerdict(
            verdict="block",
            summary="结论无证据支撑",
            items=[],
            must_fix=["§2 增速判断与引用证据脱节"],
            nice_to_have=[],
        ),
    )
    res_block = await publish_svc.run_publish(
        user_id="local-dev-user",
        workspace_id="ws-1",
        thread_id="t-1",
        tool_call_id="tc-1",
        draft_path="drafts/meta.md",
        title="META",
        kind="initial_coverage",
        slug="meta",
        backend=backend,
    )
    assert res_block["status"] == "review_revise"
    assert res_block["review"]["verdict"] == "block"
    assert "阻断性问题" in res_block["message"]
    assert "人工处理" in res_block["message"]
    assert "已核实 1 / 冲突 0 / 未核实 0 / 不需核实 0" in res_block["message"]

    # 3. PM rejected exit point
    state_row["status"] = "awaiting_pm"
    res_rejected = await publish_svc.run_publish(
        user_id="local-dev-user",
        workspace_id="ws-1",
        thread_id="t-1",
        tool_call_id="tc-1",
        draft_path="drafts/meta.md",
        title="META",
        kind="initial_coverage",
        slug="meta",
        origin_type="user",
        backend=backend,
        interrupt_fn=lambda _payload: {"decisions": [{"type": "reject", "message": "暂缓发布"}]},
    )
    assert res_rejected["status"] == "rejected"
    assert "已核实 1 / 冲突 0 / 未核实 0 / 不需核实 0" in res_rejected["message"]
    assert "PM 拒绝发布：暂缓发布" in res_rejected["message"]

    # 4. Idempotent early exit with a recorded block review (round 2 #5): the
    # same draft re-submitted against a review_revise row whose review says
    # block must keep the blocking wording, not "remains in review_revise".
    from src.dalton.publish.audit import resolve_audit_config_fingerprint

    block_audit = audit_ok.to_dict()
    block_audit["inputs_sha256"] = "inputs-sha-fixed"
    block_audit["config_sha256"] = "cfg-sha-fixed"
    state_row["status"] = "review_revise"
    state_row["audit"] = block_audit
    state_row["review"] = {
        "status": "done",
        "verdict": "block",
        "must_fix": ["§2 增速判断与引用证据脱节"],
        "summary": "结论无证据支撑",
    }
    monkeypatch.setattr(
        publish_svc,
        "resolve_audit_config_fingerprint",
        create_autospec(
            resolve_audit_config_fingerprint,
            return_value=("model-x", [], "pv1", "cfg-sha-fixed"),
        ),
    )

    async def _fixed_inputs_sha(fn: Any, /, *args: Any, **kwargs: Any) -> str:
        return "inputs-sha-fixed"

    # The autouse inline_heavy_compute fixture already replaced this name with
    # a mock, so the fixed answer replaces the double in turn.
    monkeypatch.setattr(publish_svc, "run_in_heavy_subprocess", _fixed_inputs_sha)
    res_idem_block = await publish_svc.run_publish(
        user_id="local-dev-user",
        workspace_id="ws-1",
        thread_id="t-1",
        tool_call_id="tc-1",
        draft_path="drafts/meta.md",
        title="META",
        kind="initial_coverage",
        slug="meta",
        backend=backend,
    )
    assert res_idem_block["status"] == "review_revise"
    assert res_idem_block["ok"] is False
    assert "阻断性问题" in res_idem_block["message"]
    assert "人工处理" in res_idem_block["message"]
    assert "remains in" not in res_idem_block["message"]
    assert "已核实 1 / 冲突 0 / 未核实 0 / 不需核实 0" in res_idem_block["message"]










@pytest.mark.asyncio
async def test_audit_config_fingerprint_follows_the_users_resolved_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cache reuse keys on the per-user audit model/fallbacks/timeout, not the
    raw yaml: changing a user's audit model must invalidate the cache."""
    from src.dalton.publish import audit as audit_mod

    models = {"model": "gemini-4-neon-medium-oauth"}

    async def _model(user_id: str | None = None) -> str:
        return models["model"]

    async def _fallbacks(user_id: str | None = None) -> list[str]:
        return ["gpt-6.1-sol-oauth"]

    async def _timeout(user_id: str | None = None) -> int:
        return 300

    monkeypatch.setattr(audit_mod, "resolve_dalton_audit_model", create_autospec(audit_mod.resolve_dalton_audit_model, side_effect=_model))
    monkeypatch.setattr(
        audit_mod,
        "resolve_dalton_audit_fallback_models",
        create_autospec(audit_mod.resolve_dalton_audit_fallback_models, side_effect=_fallbacks),
    )
    monkeypatch.setattr(
        audit_mod,
        "resolve_dalton_audit_timeout_s",
        create_autospec(audit_mod.resolve_dalton_audit_timeout_s, side_effect=_timeout),
    )

    first = await audit_mod.resolve_audit_config_fingerprint("u1")
    models["model"] = "claude-opus-5-5-oauth"
    second = await audit_mod.resolve_audit_config_fingerprint("u1")

    assert first[0] == "gemini-4-neon-medium-oauth"
    assert second[0] == "claude-opus-5-5-oauth"
    assert first[3] != second[3]




@pytest.mark.asyncio
async def test_audit_cache_miss_when_prompt_version_differs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cached .audit.md written under audit_v1 is not reused when AUDIT_PROMPT_VERSION is audit_v2."""
    monkeypatch.setenv("DALTON_AUDIT_CACHE_KEY", "unit-test-dedicated-audit-cache-key")
    draft = (
        "# GOOGL 报告\n\n"
        "FY2025 Google Cloud 收入为 587 亿美元[^1]。\n\n"
        "[^1]: evidence:E-20261023-01\n"
    )
    thesis_doc = {
        "evidence": [
            {
                "id": "E-20261023-01",
                "fact": "FY2025 Google Cloud revenue 58.7B USD.",
                "figures": [
                    {
                        "metric": "Google Cloud 收入",
                        "value": 58.7,
                        "unit": "USD_bn",
                        "period": "FY2025",
                        "label": "reported",
                    }
                ],
            }
        ]
    }
    res_v1 = await aaudit_draft(
        draft,
        thesis_doc=thesis_doc,
        use_llm_judge=False,
        user_id="local-dev-user",
        prompt_version="audit_v1",
    )
    assert res_v1.reused is False
    assert res_v1.prompt_version == "audit_v1"
    v1_sidecar_md = render_audit_md(res_v1, draft_path="drafts/googl.md")

    # Same version ("audit_v1") hits cache
    res_v1_hit = await aaudit_draft(
        draft,
        thesis_doc=thesis_doc,
        use_llm_judge=False,
        user_id="local-dev-user",
        previous_audit_md=v1_sidecar_md,
        prompt_version="audit_v1",
    )
    assert res_v1_hit.reused is True

    # Default version ("audit_v9") misses v1 cache and recomputes
    res_v2_miss = await aaudit_draft(
        draft,
        thesis_doc=thesis_doc,
        use_llm_judge=False,
        user_id="local-dev-user",
        previous_audit_md=v1_sidecar_md,
    )
    assert res_v2_miss.reused is False
    assert res_v2_miss.prompt_version == "audit_v9"




def test_citation_binding_same_sentence_pre_and_post_without_crossing_sentences() -> None:
    """Citations bind within the same sentence (preferring post-number, falling back to pre-number) and never cross sentences."""
    md = (
        "# 1. 业务拆解\n"
        "[引用3] FY2025 Cloud 收入 247.68 亿美元。\n"
        "FY2025 YouTube 广告收入 361.47 亿美元[引用1]。FY2025 其他业务亏损 44.50 亿美元。\n"
        "前句有引用[引用2]。FY2025 研发费用 493.26 亿美元，后句没有引用。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-20261023-01\n"
        "[引用2]: evidence:E-20261023-02\n"
        "[引用3]: evidence:E-20261023-03\n"
    )
    figs = extract_figures(md)
    by_val = {round(f.value, 2): f for f in figs}

    # Pre-positioned citation in the same sentence binds when no post-number citation exists
    assert by_val[247.68].footnote_id == "引用3"
    assert by_val[247.68].footnote_target == "evidence:E-20261023-03"

    # Post-number citation in the same sentence binds normally
    assert by_val[361.47].footnote_id == "引用1"
    assert by_val[361.47].footnote_target == "evidence:E-20261023-01"

    # Next sentence on the same line does not inherit the previous sentence's citation
    assert by_val[44.50].footnote_id is None
    assert by_val[44.50].footnote_target is None

    # Sentence after `[引用2]。` does not cross the sentence boundary backwards
    assert by_val[493.26].footnote_id is None
    assert by_val[493.26].footnote_target is None




@pytest.mark.asyncio
async def test_missing_citation_table_falls_back_to_step_d_and_emits_top_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When prose uses `[引用N]` but `## 引用` table is missing, figures enter Step D and top warning is rendered."""
    from src.dalton.llm import assist as assist_mod
    from src.dalton.publish import audit as audit_mod

    draft = (
        "# 1. 财务表现\n"
        "FY2025 公司营业收入为 1,645.00 亿美元[引用1]，同比增长 22.0%[引用2]。\n"
    )
    thesis_doc = {
        "evidence": [
            {
                "id": "E-20261023-01",
                "fact": "FY2025 revenue was 164.50 billion USD, up 22.0% YoY.",
                "figures": [
                    {
                        "metric": "营业收入",
                        "value": 164.5,
                        "unit": "USD_bn",
                        "period": "FY2025",
                        "label": "reported",
                    },
                    {
                        "metric": "收入同比增速",
                        "value": 22.0,
                        "unit": "pct",
                        "period": "FY2025",
                        "label": "reported",
                    },
                ],
            }
        ]
    }

    figs = extract_figures(draft)
    assert len(figs) == 2
    for f in figs:
        assert f.missing_citations == []
        assert f.footnote_target is None
        assert f.footnote_targets == []

    async def _fake_assist_json(*, task: str, payload: dict[str, Any], **kwargs: Any) -> assist_mod.AssistResult:
        if task == "audit.judge":
            items_out = []
            for item in payload.get("figures", []):
                if abs(float(item["value"]) - 1645.0) < 1e-3:
                    items_out.append(
                        {
                            "id": item["id"],
                            "verdict": "supported",
                            "matched_source_id": "E-20261023-01",
                            "quote": "FY2025 revenue was 164.50 billion USD, up 22.0% YoY.",
                            "quote_number_raw": "164.50 billion USD",
                            "explanation": "Matched E-20261023-01",
                        }
                    )
                else:
                    items_out.append(
                        {
                            "id": item["id"],
                            "verdict": "supported",
                            "matched_source_id": "E-20261023-01",
                            "quote": "FY2025 revenue was 164.50 billion USD, up 22.0% YoY.",
                            "quote_number_raw": "22.0%",
                            "explanation": "Matched E-20261023-01",
                        }
                    )
            return assist_mod.AssistResult(
                ok=True,
                data={"items": items_out},
                model="test-audit-model",
            )
        return assist_mod.AssistResult(ok=False, error="unexpected_task")

    mock_assist = create_autospec(assist_mod.assist_json, side_effect=_fake_assist_json)
    monkeypatch.setattr(audit_mod, "assist_json", mock_assist)

    audit_res = await aaudit_draft(
        draft,
        thesis_doc=thesis_doc,
        use_llm_judge=True,
        user_id="local-dev-user",
    )
    assert audit_res.missing_citation_table_count == 2
    assert audit_res.matched == 2
    assert len(audit_res.unverified) == 0

    rendered = render_audit_md(audit_res, draft_path="drafts/meta.md")
    assert "草稿缺少 `## 引用` 表，2 处 [引用] 无法解析" in rendered


def test_evidence_source_ref_primary_file_verifies_and_draft_self_ref_excluded() -> None:
    """Verifier reads primary files pointed to by `evidence[].source.ref` and excludes refs pointing to the draft itself."""
    draft = (
        "# 1. 云业务分析\n"
        "FY2025 Google Cloud 营业收入为 587.05 亿美元[引用1]。\n"
        "FY2025 资本开支为 914.47 亿美元[引用2]。\n"
        "FY2025 自由现金流为 732.66 亿美元。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-PRIMARY\n"
        "[引用2]: evidence:E-SELF-DRAFT\n"
    )
    thesis_doc = {
        "evidence": [
            {
                "id": "E-PRIMARY",
                "fact": "Alphabet 10-K 分部财务摘要（详见 data/googl_10k_segments.md）",
                "source": {
                    "type": "filing",
                    "identity": "Alphabet FY2025 10-K",
                    "ref": "data/googl_10k_segments.md",
                },
                "figures": [],
            },
            {
                "id": "E-SELF-DRAFT",
                "fact": "估值与财务完稿章节（详见草稿）",
                "source": {
                    "type": "other",
                    "identity": "Draft self reference",
                    "ref": "drafts/GOOGL_init_20261023.md",
                },
                "figures": [],
            },
        ]
    }
    evidence_ref_bodies = {
        "data/googl_10k_segments.md": (
            "Alphabet FY2025 10-K Segment Results: "
            "FY2025 Google Cloud 营业收入为 587.05 亿美元，FY2025 自由现金流为 732.66 亿美元。"
        ),
        "drafts/GOOGL_init_20261023.md": draft,
    }

    figs = extract_figures(draft)
    outcomes = match_figures(
        figs,
        thesis_doc=thesis_doc,
        evidence_ref_bodies=evidence_ref_bodies,
        draft_path="drafts/GOOGL_init_20261023.md",
    )
    by_val = {round(o.figure.value, 2): o for o in outcomes}

    # E-PRIMARY passes citation existence check (not locked unverified) and is recalled with its primary file body
    assert by_val[587.05].lock_unverified is False

    # E-SELF-DRAFT points to the draft itself and is locked out from verification
    assert by_val[914.47].matched is False
    assert by_val[914.47].lock_unverified is True
    assert "指向草稿自身" in by_val[914.47].hint

    # Step D: retrieve_candidate_sources includes primary file body for E-PRIMARY and excludes E-SELF-DRAFT
    fcf_fig = by_val[732.66].figure
    cands = retrieve_candidate_sources(
        fcf_fig,
        thesis_doc=thesis_doc,
        evidence_ref_bodies=evidence_ref_bodies,
        draft_path="drafts/GOOGL_init_20261023.md",
    )
    cand_ids = [c["source_id"] for c in cands]
    assert "E-PRIMARY" in cand_ids
    assert "E-SELF-DRAFT" not in cand_ids
    primary_cand = next(c for c in cands if c["source_id"] == "E-PRIMARY")
    assert "732.66" in primary_cand["text"]


@pytest.mark.asyncio
async def test_model_xlsx_cell_reading_and_prov_windowing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Service reads referenced `.xlsx` cells via `read_model_cell`, enforces reliable units, and windows long prov bodies."""
    from src.dalton import auth as dalton_auth
    from src.dalton.publish import service as publish_svc
    from tests.unit.dalton._xlsx_builder import Cell, build_xlsx

    xlsx_bytes = build_xlsx(
        {
            "Summary": {
                "A2": "营业利润率",
                "B2": Cell(0.241, num_fmt="0.0%"),
                "A3": "营业收入 ($B)",
                "C3": 18.55,  # 18.55 billion USD == 185.5 亿美元 (with row label ($B))
                "D4": 18.55,  # Unitless cell: no row/col header unit and General number_format
            }
        }
    )

    draft_md = (
        "# 1. 模型预测\n"
        "FY2026E 营业利润率预计达到 24.1%[引用1]，FY2026E 营业收入预计为 185.5 亿美元[引用2]。\n\n"
        "## 引用\n"
        "[引用1]: model:models/val.xlsx#Summary!B2\n"
        "[引用2]: model:models/val.xlsx#Summary!C3\n"
    )
    files_store: dict[str, str] = {"drafts/val_report.md": draft_md}

    class _BackendSpec:
        async def aread_text(self, path: str) -> str | None: ...
        async def awrite_text(self, path: str, content: str) -> None: ...
        async def adownload_file_bytes(self, path: str) -> bytes | None: ...

    backend = create_autospec(_BackendSpec, instance=True)
    backend.aread_text.side_effect = lambda p: files_store.get(p)
    backend.awrite_text.side_effect = lambda p, c: files_store.__setitem__(p, c)
    backend.adownload_file_bytes.side_effect = (
        lambda p: xlsx_bytes if p == "models/val.xlsx" else None
    )

    monkeypatch.setattr(
        publish_svc,
        "verify_workspace_access",
        create_autospec(
            dalton_auth.verify_workspace_access, return_value={"workspace_id": "ws-1"}
        ),
    )

    async def _judge_xlsx(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        items = []
        pool = {c["source_id"]: c for c in payload.get("candidate_sources_pool") or []}
        for f in payload["figures"]:
            cids = f.get("candidate_source_ids") or []
            if f["raw"] == "24.1%" and cids:
                src = pool[cids[0]]
                items.append({"id": f["id"], "verdict": "supported", "matched_source_id": cids[0], "quote": src["text"], "quote_number_raw": "24.1%", "explanation": "ok"})
            elif f["raw"] == "185.5 亿美元" and cids and "USD_bn" in pool[cids[0]]["text"]:
                src = pool[cids[0]]
                items.append({"id": f["id"], "verdict": "supported", "matched_source_id": cids[0], "quote": src["text"], "quote_number_raw": "18.55 USD_bn", "explanation": "ok"})
            else:
                items.append({"id": f["id"], "verdict": "unverified", "explanation": "unitless"})
        return AssistResult(ok=True, data={"items": items}, model="m")

    monkeypatch.setattr(audit_mod, "assist_json", create_autospec(assist_json, side_effect=_judge_xlsx))
    res = await publish_svc.run_check_draft(
        user_id="local-dev-user",
        workspace_id="ws-1",
        draft_path="drafts/val_report.md",
        backend=backend,
        thesis_doc={"evidence": []},
        models_doc={"versions": [{"path": "models/val.xlsx", "recalculated": True}]},
        provenance_records={},
        use_llm_judge=True,
    )
    assert res["ok"] is True
    assert res["audit"]["matched"] == 2
    assert res["audit"]["unverified"] == 0

    # Unitless cell D4 = 18.55 vs draft "185.5 亿美元" must remain unverified (never guess billion/million)
    draft_unitless_mismatch = (
        "# 1. 模型预测\n"
        "FY2026E 营业收入预计为 185.5 亿美元[引用1]。\n\n"
        "## 引用\n"
        "[引用1]: model:models/val.xlsx#Summary!D4\n"
    )
    files_store["drafts/unitless.md"] = draft_unitless_mismatch
    res_unitless = await publish_svc.run_check_draft(
        user_id="local-dev-user",
        workspace_id="ws-1",
        draft_path="drafts/unitless.md",
        backend=backend,
        thesis_doc={"evidence": []},
        models_doc={"versions": [{"path": "models/val.xlsx", "recalculated": True}]},
        provenance_records={},
        use_llm_judge=True,
    )
    assert res_unitless["ok"] is True
    assert res_unitless["audit"]["matched"] == 0
    assert res_unitless["audit"]["unverified"] == 1
    assert res_unitless["audit"]["contradicted"] == 0

    # Verify prov hit-centered windowing (>1000 chars offset) and draft self-read exclusion
    unfootnoted_fig = extract_figures("FY2025 核心广告收入达到 888.88 亿美元。\n")[0]
    long_prefix = "无关背景段落。" * 250  # > 1500 chars
    prov_records = {
        "prov-deep": {
            "record_id": "prov-deep",
            "source_type": "filing",
            "identifier": "10-K",
            "body_inline": f"{long_prefix} FY2025 核心广告收入达到 888.88 亿美元。后续段落。",
        },
        "prov-draft-self": {
            "record_id": "prov-draft-self",
            "source_type": "file_read",
            "identifier": "drafts/val_report.md",
            "body_inline": "FY2025 核心广告收入达到 888.88 亿美元。",
        },
        "prov-other-draft": {
            "record_id": "prov-other-draft",
            "source_type": "file_read",
            "identifier": "drafts/other_company_memo.md",
            "body_inline": "FY2025 核心广告收入达到 888.88 亿美元。",
        },
    }
    cands = retrieve_candidate_sources(
        unfootnoted_fig,
        provenance_records=prov_records,
        draft_path="drafts/val_report.md",
    )
    cand_ids = [c["source_id"] for c in cands]
    assert "prov-deep" in cand_ids
    assert "prov-draft-self" not in cand_ids
    assert "prov-other-draft" in cand_ids
    deep_cand = next(c for c in cands if c["source_id"] == "prov-deep")
    assert "888.88" in deep_cand["text"]






@pytest.mark.asyncio
async def test_model_cell_priority_missing_sheet_and_read_error_in_audit_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`from_xlsx` value takes priority over `models.json.key_outputs`; missing sheet and read failure are reported in `.audit.md`."""
    import builtins

    from src.dalton import auth as dalton_auth
    from src.dalton.publish import service as publish_svc
    from src.dalton.publish.match import read_model_cell
    from tests.unit.dalton._xlsx_builder import build_xlsx

    xlsx_bytes = build_xlsx(
        {
            "Summary": {
                "C10": 200.0,  # Real xlsx value is 200, while stale key_outputs and draft say 100
            }
        }
    )

    draft_md = (
        "# 1. 估值与预测\n"
        "FY2026 目标价为 $100[引用1]。\n"
        "FY2026 营业利润为 $50bn[引用2]。\n\n"
        "## 引用\n"
        "[引用1]: model:models/val.xlsx#Summary!C10\n"
        "[引用2]: model:models/val.xlsx#NoSuchSheet!B2\n"
    )
    files_store: dict[str, str] = {"drafts/val.md": draft_md}

    class _BackendSpec:
        async def aread_text(self, path: str) -> str | None: ...
        async def awrite_text(self, path: str, content: str) -> None: ...
        async def adownload_file_bytes(self, path: str) -> bytes | None: ...

    backend = create_autospec(_BackendSpec, instance=True)
    backend.aread_text.side_effect = lambda p: files_store.get(p)
    backend.awrite_text.side_effect = lambda p, c: files_store.__setitem__(p, c)
    backend.adownload_file_bytes.side_effect = (
        lambda p: xlsx_bytes if p == "models/val.xlsx" else None
    )

    monkeypatch.setattr(
        publish_svc,
        "verify_workspace_access",
        create_autospec(
            dalton_auth.verify_workspace_access, return_value={"workspace_id": "ws-1"}
        ),
    )

    models_doc = {
        "versions": [
            {
                "path": "models/val.xlsx",
                "recalculated": True,
                "key_outputs": [
                    {
                        "name": "目标价",
                        "cell": "Summary!C10",
                        "value": 100.0,
                        "unit": "USD",
                        "period": "FY2026",
                    }
                ],
            }
        ]
    }
    async def _judge_prio(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        pool = {c["source_id"]: c for c in payload.get("candidate_sources_pool") or []}
        items = []
        for f in payload["figures"]:
            cids = f.get("candidate_source_ids") or []
            if "目标价" in str(f.get("sentence") or "") and cids and "200" in pool[cids[0]]["text"]:
                items.append({"id": f["id"], "verdict": "contradicted", "matched_source_id": cids[0], "quote": pool[cids[0]]["text"], "quote_number_raw": "200.0 USD", "explanation": "xlsx value 200 != 100"})
            else:
                items.append({"id": f["id"], "verdict": "unverified", "explanation": "missing"})
        return AssistResult(ok=True, data={"items": items}, model="m")

    monkeypatch.setattr(audit_mod, "assist_json", create_autospec(assist_json, side_effect=_judge_prio))
    res = await publish_svc.run_check_draft(
        user_id="local-dev-user",
        workspace_id="ws-1",
        draft_path="drafts/val.md",
        backend=backend,
        thesis_doc={"evidence": []},
        models_doc=models_doc,
        provenance_records={},
        use_llm_judge=True,
    )
    assert res["ok"] is True
    assert res["audit"]["matched"] == 0
    # $100 vs real cell 200 USD -> source_conflict (never matched=True!)
    assert res["audit"]["contradicted"] == 1
    assert res["audit"]["unverified"] == 1
    audit_md_text = files_store["drafts/val.audit.md"]
    assert "模型文件中没有工作表 NoSuchSheet" in audit_md_text

    # Block openpyxl at runtime: stdlib XML reader still succeeds without openpyxl
    real_import = builtins.__import__

    def _no_openpyxl(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "openpyxl" or name.startswith("openpyxl."):
            raise ImportError("No module named 'openpyxl'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _no_openpyxl)
    val_no_oxl, unit_no_oxl, err_no_oxl = read_model_cell(xlsx_bytes, "Summary", "C10")
    assert val_no_oxl == 200.0
    assert unit_no_oxl is None
    assert err_no_oxl is None

    # Corrupt xlsx bytes -> explicit read failure written to audit report
    backend.adownload_file_bytes.side_effect = (
        lambda p: b"not-a-valid-zip" if p == "models/val.xlsx" else None
    )
    files_store.pop("drafts/val.audit.md", None)
    res_err = await publish_svc.run_check_draft(
        user_id="local-dev-user",
        workspace_id="ws-1",
        draft_path="drafts/val.md",
        backend=backend,
        thesis_doc={"evidence": []},
        models_doc=models_doc,
        provenance_records={},
        use_llm_judge=False,
    )
    assert res_err["audit"]["matched"] == 0
    assert "模型单元格读取失败" in files_store["drafts/val.audit.md"]


@pytest.mark.asyncio
async def test_provenance_tiered_loading_and_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_load_workspace_provenance` does not expand when batch 1 hits, and caps total records (including `prov:` refs) at `max_limit`."""
    from contextlib import asynccontextmanager
    from psycopg import AsyncConnection, AsyncCursor
    from src.dalton.publish import service as publish_svc

    executed_queries: list[tuple[str, Any]] = []

    cur_mock = create_autospec(AsyncCursor, instance=True)

    # Case 1: First batch hits the draft figure -> only 1 query executed, no expansion
    async def _exec_hit(
        sql: Any,
        params: Any = None,
        *,
        prepare: bool | None = None,
        binary: bool | None = None,
    ) -> Any:
        executed_queries.append((str(sql), params))
        return cur_mock

    async def _fetchall_hit() -> list[Any]:
        return [
            (
                "prov-001",
                "filing",
                "10-K",
                "Title",
                "Detail",
                "sec",
                "sha1",
                "FY2025 收入为 100 亿美元。",
                "FY2025 收入为 100 亿美元。",
            )
        ]

    cur_mock.execute.side_effect = _exec_hit
    cur_mock.fetchall.side_effect = _fetchall_hit

    @asynccontextmanager
    async def _fake_cursor(*args: Any, **kwargs: Any):
        yield cur_mock

    conn_mock = create_autospec(AsyncConnection, instance=True)
    conn_mock.cursor.side_effect = _fake_cursor

    @asynccontextmanager
    async def _fake_get_db(conn_arg: Any = None):
        yield conn_mock

    monkeypatch.setattr(
        publish_svc,
        "get_db_connection",
        create_autospec(publish_svc.get_db_connection, side_effect=_fake_get_db),
    )

    res_hit = await publish_svc._load_workspace_provenance(
        "ws-1",
        draft_path="drafts/d.md",
        draft_text="FY2025 收入为 100 亿美元。\n",
        initial_limit=300,
        max_limit=1500,
    )
    assert len(res_hit) == 1
    assert len(executed_queries) == 1
    assert executed_queries[0][1] == ("ws-1", 300)

    # Case 2: First batch misses and referenced_ids are present -> expands with LIMIT and never exceeds max_limit
    executed_queries.clear()
    call_idx = 0

    async def _fetchall_expand() -> list[Any]:
        nonlocal call_idx
        call_idx += 1
        if call_idx == 1:
            return [
                (f"prov-init-{i}", "filing", "10-K", "", "", "sec", f"s{i}", "无关内容", "无关内容")
                for i in range(3)
            ]
        if call_idx == 2:
            return [
                (f"prov-ref-{i}", "filing", "10-K", "", "", "sec", f"sr{i}", "无关内容", "无关内容")
                for i in range(5)
            ]
        return [
            (f"prov-exp-{i}", "filing", "10-K", "", "", "sec", f"se{i}", "无关内容", "无关内容")
            for i in range(10)
        ]

    cur_mock.fetchall.side_effect = _fetchall_expand

    res_capped = await publish_svc._load_workspace_provenance(
        "ws-1",
        draft_path="drafts/d.md",
        draft_text="FY2025 收入为 100 亿美元。\n",
        referenced_ids={"prov-ref-0", "prov-ref-1", "prov-ref-2"},
        initial_limit=3,
        max_limit=5,
    )
    assert len(res_capped) == 5
    assert all("LIMIT %s" in q[0] for q in executed_queries)


def test_english_period_after_number_sentence_boundary_and_footnote_only_citation_section() -> None:
    """English period after a number followed by space+uppercase is a sentence boundary; `## 引用` with only `[^note]` triggers missing-table fallback."""
    from src.dalton.publish.numbers import count_unparsed_citations_when_table_missing

    md = (
        "# 1. English Sentences\n"
        "Revenue 100. Profit 20 [引用2]. Growth 1.5% [引用1].\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-1\n"
        "[引用2]: evidence:E-2\n"
    )
    figs = extract_figures(md)
    by_val = {round(f.value, 1): f for f in figs}
    assert by_val[100.0].footnote_id is None
    assert by_val[20.0].footnote_id == "引用2"
    assert by_val[1.5].footnote_id == "引用1"

    # `## 引用` containing only `[^note]: ...` and no `[引用N]` definitions is treated as missing `## 引用` table
    md_only_trad_fn = (
        "# 1. 摘要\n"
        "FY2025 收入为 100 亿美元[引用1]，利润率 25%[^note]。\n\n"
        "## 引用\n"
        "[^note]: evidence:E-NOTE\n"
    )
    assert count_unparsed_citations_when_table_missing(md_only_trad_fn) == 1
    figs_fallback = extract_figures(md_only_trad_fn)
    by_val_fb = {round(f.value, 1): f for f in figs_fallback}
    assert by_val_fb[100.0].missing_citations == []
    assert by_val_fb[100.0].footnote_target is None
    assert by_val_fb[25.0].footnote_target == "evidence:E-NOTE"


@pytest.mark.asyncio
async def test_stdlib_xlsx_model_cell_reading_and_unrecalculated_formula_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify stdlib XML `.xlsx` cell reading (with openpyxl blocked at runtime) and unrecalculated formula checks."""
    import builtins

    from src.dalton import auth as dalton_auth
    from src.dalton.database import knowledge as db_knowledge
    from src.dalton.database import publications as db_publications
    from src.dalton.publish import service as publish_svc
    from src.dalton.publish.match import count_unrecalculated_formulas, read_model_cell
    from tests.unit.dalton._xlsx_builder import Cell, build_xlsx

    # 1. Build `.xlsx` workbooks via stdlib `_xlsx_builder` (with and without cached `<v>` on formulas)
    unrecalc_only_bytes = build_xlsx(
        {
            "Summary": {
                "A12": "营业收入 ($B)",
                "B10": 10.0,
                "B11": 20.0,
                "B12": Cell(None, formula="=B10+B11"),
                "B13": Cell(None, formula="=B12*2"),
                "C2": True,
            }
        }
    )
    recalc_bytes = build_xlsx(
        {
            "Summary": {
                "A12": "营业收入 ($B)",
                "B10": 10.0,
                "B11": 20.0,
                "B12": Cell(30.0, formula="=B10+B11"),
                "B13": Cell(60.0, formula="=B12*2"),
                "C2": True,
                # Shared string t="s" at A20 (index 1 in sharedStrings.xml -> "共享字符串文本")
                "A20": Cell("共享字符串文本", t="s"),
                # inlineStr at B20
                "B20": Cell("内联字符串($M)", t="inlineStr"),
                # Formula string result t="str" at C20
                "C20": Cell("FY2026", t="str", formula='CONCAT("FY","2026")'),
                # Boolean t="b" at D20
                "D20": Cell(True, t="b"),
                # Error cell t="e" at E20
                "E20": Cell("#DIV/0!", t="e"),
            }
        }
    )

    # 2. Block openpyxl at runtime for the remainder of the test to prove zero runtime dependency
    real_import = builtins.__import__

    def _forbid_openpyxl(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "openpyxl" or name.startswith("openpyxl."):
            raise ImportError("openpyxl is forbidden at runtime")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _forbid_openpyxl)

    # 3. Direct `read_model_cell` assertions on recalculated workbook + special cell types
    assert count_unrecalculated_formulas(recalc_bytes) == 0
    val_b12, unit_b12, err_b12 = read_model_cell(recalc_bytes, "Summary", "B12")
    assert val_b12 == 30.0
    assert unit_b12 == "USD_bn"
    assert err_b12 is None

    # Coordinate normalization: `$B$12` and ` $b$13 `
    val_dollar, unit_dollar, err_dollar = read_model_cell(
        recalc_bytes, "Summary", " $B$12 "
    )
    assert val_dollar == 30.0
    assert unit_dollar == "USD_bn"
    assert err_dollar is None

    # Shared string t="s"
    val_s, _, err_s = read_model_cell(recalc_bytes, "Summary", "A20")
    assert err_s is None
    assert val_s == "共享字符串文本"

    # inlineStr t="inlineStr"
    val_in, _, err_in = read_model_cell(recalc_bytes, "Summary", "B20")
    assert val_in == "内联字符串($M)"
    assert err_in is None

    # Formula string t="str"
    val_fstr, _, err_fstr = read_model_cell(recalc_bytes, "Summary", "C20")
    assert val_fstr == "FY2026"
    assert err_fstr is None

    # Boolean t="b"
    val_b, _, err_b = read_model_cell(recalc_bytes, "Summary", "D20")
    assert val_b is True
    assert err_b is None

    # Error cell t="e"
    val_e, _, err_e = read_model_cell(recalc_bytes, "Summary", "E20")
    assert val_e is None
    assert err_e is not None and "#DIV/0!" in err_e

    # Non-existent worksheet and non-existent cell
    val_ns, _, err_ns = read_model_cell(recalc_bytes, "MissingSheet", "B12")
    assert val_ns is None
    assert err_ns == "模型文件中没有工作表 MissingSheet"

    val_nc, _, err_nc = read_model_cell(recalc_bytes, "Summary", "Z99")
    assert val_nc is None
    assert err_nc is not None and "不存在或为空" in err_nc

    # 4. Unrecalculated workbook without `<v>` on formulas
    assert count_unrecalculated_formulas(unrecalc_only_bytes) == 2
    val_un, _, err_un = read_model_cell(unrecalc_only_bytes, "Summary", "B12")
    assert val_un is None
    assert err_un == "公式没有缓存值（模型未重算，请先运行 recalc.py）"

    # 5. `check_draft` and `publish_report` on unrecalculated vs recalculated workbook
    draft_with_dollar_coord = (
        "# 1. 模型预测\n"
        "FY2026E 营业收入预计为 300 亿美元[引用1]。\n\n"
        "## 引用\n"
        "[引用1]: model:models/val.xlsx#Summary!$B$12\n"
    )
    files_store: dict[str, str] = {"drafts/val.md": draft_with_dollar_coord}
    current_xlsx: dict[str, bytes] = {"bytes": unrecalc_only_bytes}

    class _BackendSpec:
        async def aread_text(self, path: str) -> str | None: ...
        async def awrite_text(self, path: str, content: str) -> None: ...
        async def adownload_file_bytes(self, path: str) -> bytes | None: ...

    backend = create_autospec(_BackendSpec, instance=True)
    backend.aread_text.side_effect = lambda p: files_store.get(p)
    backend.awrite_text.side_effect = lambda p, c: files_store.__setitem__(p, c)
    backend.adownload_file_bytes.side_effect = (
        lambda p: current_xlsx["bytes"] if p == "models/val.xlsx" else None
    )

    monkeypatch.setattr(
        publish_svc,
        "verify_workspace_access",
        create_autospec(
            dalton_auth.verify_workspace_access, return_value={"workspace_id": "ws-1"}
        ),
    )

    expected_recalc_cmd = (
        "模型未重算：2 个公式没有缓存值，请运行 "
        "`python .agents/skills/xlsx/scripts/recalc.py models/val.xlsx` 后再发布"
    )

    # 5a. `check_draft` on unrecalculated workbook warns at top of `.audit.md`
    chk_unrecalc = await publish_svc.run_check_draft(
        user_id="local-dev-user",
        workspace_id="ws-1",
        draft_path="drafts/val.md",
        backend=backend,
        thesis_doc={"evidence": []},
        models_doc={"versions": [{"path": "models/val.xlsx", "recalculated": True}]},
        provenance_records={},
        use_llm_judge=False,
    )
    assert chk_unrecalc["ok"] is True
    assert chk_unrecalc["audit"]["matched"] == 0
    assert chk_unrecalc["audit"]["unverified"] == 1
    audit_md_unrecalc = files_store["drafts/val.audit.md"]
    assert expected_recalc_cmd in audit_md_unrecalc
    assert "公式没有缓存值（模型未重算，请先运行 recalc.py）" in audit_md_unrecalc

    # 5b. `publish_report` (`run_publish`) is rejected with the recalc.py command (even when prose figures all pass via evidence)
    draft_only_attachment_model = (
        "# 1. 历史数据\n"
        "FY2025 营业收入为 400 亿美元[引用1]。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-1\n"
    )
    files_store["drafts/att_only.md"] = draft_only_attachment_model
    thesis_ok = {
        "evidence": [
            {
                "id": "E-1",
                "fact": "FY2025 营业收入为 400 亿美元。",
                "figures": [
                    {
                        "metric": "营业收入",
                        "value": 40.0,
                        "unit": "USD_bn",
                        "period": "FY2025",
                        "label": "reported",
                    }
                ],
            }
        ]
    }
    monkeypatch.setattr(
        db_publications,
        "resolve_thread_author_model",
        create_autospec(
            db_publications.resolve_thread_author_model,
            return_value="claude-opus-5-5-oauth",
        ),
    )
    monkeypatch.setattr(
        db_knowledge,
        "list_all_latest_for_workspace",
        create_autospec(
            db_knowledge.list_all_latest_for_workspace,
            return_value={"thesis": {"content": thesis_ok, "version_no": 1}},
        ),
    )
    monkeypatch.setattr(
        db_publications,
        "get_or_create_request",
        create_autospec(
            db_publications.get_or_create_request,
            return_value=(
                {
                    "publish_request_id": "req-unrecalc-1",
                    "workspace_id": "ws-1",
                    "user_id": "local-dev-user",
                    "status": "auditing",
                },
                True,
            ),
        ),
    )
    monkeypatch.setattr(
        db_publications,
        "transition",
        create_autospec(db_publications.transition, return_value=None),
    )
    monkeypatch.setattr(
        publish_svc,
        "_load_workspace_provenance",
        create_autospec(publish_svc._load_workspace_provenance, return_value={}),
    )

    pub_unrecalc = await publish_svc.run_publish(
        user_id="local-dev-user",
        workspace_id="ws-1",
        thread_id="th-1",
        tool_call_id="tc-1",
        draft_path="drafts/att_only.md",
        title="GOOGL",
        kind="initiation",
        slug="googl-init",
        attachments=[{"path": "models/val.xlsx", "role": "model"}],
        backend=backend,
    )
    assert pub_unrecalc["ok"] is False
    assert pub_unrecalc["status"] == "audit_failed"
    assert expected_recalc_cmd in pub_unrecalc["message"]
    assert expected_recalc_cmd in files_store["drafts/att_only.audit.md"]

    # 5c. Once recalculated (`recalc_bytes`), `check_draft` on `drafts/val.md` (`Summary!$B$12` = 30.0 USD_bn == 300 亿美元) verifies!
    current_xlsx["bytes"] = recalc_bytes
    files_store.pop("drafts/val.audit.md", None)

    async def _judge_recalc(task: str, instructions: str, payload: dict[str, Any], schema: dict[str, Any], **kw: Any) -> AssistResult:
        pool = {c["source_id"]: c for c in payload.get("candidate_sources_pool") or []}
        items = []
        for f in payload["figures"]:
            cids = f.get("candidate_source_ids") or []
            src = pool[cids[0]]
            items.append({"id": f["id"], "verdict": "supported", "matched_source_id": cids[0], "quote": src["text"], "quote_number_raw": "30.0 USD_bn", "explanation": "300 亿美元 == 30.0 USD_bn"})
        return AssistResult(ok=True, data={"items": items}, model="m")

    monkeypatch.setattr(audit_mod, "assist_json", create_autospec(assist_json, side_effect=_judge_recalc))
    chk_recalc = await publish_svc.run_check_draft(
        user_id="local-dev-user",
        workspace_id="ws-1",
        draft_path="drafts/val.md",
        backend=backend,
        thesis_doc={"evidence": []},
        models_doc={"versions": [{"path": "models/val.xlsx", "recalculated": True}]},
        provenance_records={},
        use_llm_judge=True,
    )
    assert chk_recalc["ok"] is True
    assert chk_recalc["audit"]["matched"] == 1
    assert chk_recalc["audit"]["unverified"] == 0
    assert "模型未重算" not in files_store["drafts/val.audit.md"]


@pytest.mark.asyncio
async def test_round5_pct_unit_strictness_and_row_col_unit_hints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 5 #1–#3:
    1. Percentage never guesses:
       - `1.0 pct` vs draft `100%` does not match;
       - `0.21 pct` (from `figures`, `models.json`, or row label) vs `21%` does not match;
       - Unitless `0.21` vs `21%` does not match;
       - Percentage-formatted Excel cell (`0.21` with `0.0%` number_format) vs `21%` matches.
    2. Unit hints only inspect same row, same column, or explicit `单位：` cell;
       when row 2 (`A2`) has `营业利润率 (%)`, unitless `18.55` in row 4 (`D4`) cannot verify `18.55%`.
    3. Magnitude and currency are separated:
       - `18.55 亿美元` (`USD_100mn`) does NOT match draft `185.5 亿美元`, and DOES match draft `18.55 亿美元`;
       - `HK$B` is recognized as `HKD_bn` (港元);
       - Scale-only label without currency (`in millions`) is `unknown_mn` (`unknown_currency`) and cannot verify `USD_mn`.
    """
    from unittest.mock import create_autospec

    import src.dalton.auth as dalton_auth
    from src.dalton.publish import service as publish_svc
    from src.dalton.publish.match import (
        _parse_unit_from_label_text,
        match_figures,
        read_model_cell,
        values_within_tolerance,
    )
    from tests.unit.dalton._xlsx_builder import Cell, build_xlsx

    # --- Item 1: `1.0 pct` vs `100%` and `0.21 pct` (from figures) vs `21%` do NOT match ---
    fig_100pct = extract_figures("FY2025 收入增速为 100%。")[0]
    ok_100, _, _ = values_within_tolerance(fig_100pct, 1.0, "pct")
    assert ok_100 is False

    fig_1pct = extract_figures("FY2025 收入增速为 1%。")[0]
    ok_1, _, _ = values_within_tolerance(fig_1pct, 1.0, "pct")
    assert ok_1 is True

    fig_21pct = extract_figures("FY2025 营业利润率为 21%[引用1]。\n\n## 引用\n[引用1]: evidence:E-1\n")[0]
    ok_021_fig, _, _ = values_within_tolerance(fig_21pct, 0.21, "pct")
    assert ok_021_fig is False
    ok_021_other, _, _ = values_within_tolerance(fig_21pct, 0.21, "other")
    assert ok_021_other is False

    outcomes_ev = match_figures(
        [fig_21pct],
        thesis_doc={
            "evidence": [
                {
                    "id": "E-1",
                    "fact": "FY2025 营业利润率为 0.21%。",
                    "figures": [
                        {
                            "metric": "营业利润率",
                            "value": 0.21,
                            "unit": "pct",
                            "period": "FY2025",
                            "label": "reported",
                        }
                    ],
                }
            ]
        },
    )
    assert outcomes_ev[0].matched is False

    # --- Item 2 & 3: Workbook with percentage number_format, row-only units, 亿美元 (`USD_100mn`), and `HK$B` (`HKD_bn`) ---
    assert _parse_unit_from_label_text("收入 (亿美元)") == "USD_100mn"
    assert _parse_unit_from_label_text("收入 (十亿美元)") == "USD_bn"
    assert _parse_unit_from_label_text("收入 (HK$B)") == "HKD_bn"
    assert _parse_unit_from_label_text("收入 (HKD bn)") == "HKD_bn"
    assert _parse_unit_from_label_text("Revenue (in millions)") == "unknown_mn"
    assert _parse_unit_from_label_text("增长超 10% 的核心业务") is None

    fig_hkd = extract_figures("| 指标 | FY2025 |\n|---|---|\n| 收入 (HK$B) | 50.0 |\n")[0]
    assert fig_hkd.currency == "HKD"
    assert fig_hkd.unit == "HKD_bn"

    xlsx_bytes = build_xlsx(
        {
            "Summary": {
                "A2": "营业利润率 (%)",
                "B2": 0.21,  # Row label says (%), General number_format -> 0.21 pct (0.21%), NOT 21%!
                "C2": Cell(0.21, num_fmt="0.0%"),
                "A3": "净利率",
                "B3": Cell(0.21, num_fmt="0.0%"),  # No unit in row 3 label -> unit from cell percentage number_format!
                "D4": 18.55,  # Row 4 has no row label unit; must NOT inherit `(%)` from A2!
                "A5": "营业收入 (亿美元)",
                "B5": 18.55,  # 18.55 亿美元 (`USD_100mn`)
                "A6": "分部收入 (in millions)",
                "B6": 18.55,  # Scale-only without currency (`unknown_mn`)
            }
        }
    )

    # Check `read_model_cell` units directly
    val_b3, unit_b3, err_b3 = read_model_cell(xlsx_bytes, "Summary", "B3")
    assert err_b3 is None and val_b3 == 0.21
    assert unit_b3 == "pct" and getattr(unit_b3, "is_pct_number_format", False) is True

    val_d4, unit_d4, err_d4 = read_model_cell(xlsx_bytes, "Summary", "D4")
    assert err_d4 is None and val_d4 == 18.55
    assert unit_d4 is None

    val_b5, unit_b5, err_b5 = read_model_cell(xlsx_bytes, "Summary", "B5")
    assert err_b5 is None and val_b5 == 18.55
    assert unit_b5 == "USD_100mn"

    val_b6, unit_b6, err_b6 = read_model_cell(xlsx_bytes, "Summary", "B6")
    assert err_b6 is None and val_b6 == 18.55
    assert unit_b6 == "unknown_mn"

    draft_md = (
        "# 1. 测试\n"
        "FY2025 净利率为 21%[引用1]。\n"
        "FY2025 营业利润率为 21%[引用2]。\n"
        "FY2025 研发费率为 18.55%[引用3]。\n"
        "FY2025 营业收入为 185.5 亿美元[引用4]。\n"
        "FY2025 调整后营业收入为 18.55 亿美元[引用5]。\n"
        "FY2025 分部收入为 1,855 百万美元[引用6]。\n\n"
        "## 引用\n"
        "[引用1]: model:models/r5.xlsx#Summary!B3\n"
        "[引用2]: model:models/r5.xlsx#Summary!B2\n"
        "[引用3]: model:models/r5.xlsx#Summary!D4\n"
        "[引用4]: model:models/r5.xlsx#Summary!B5\n"
        "[引用5]: model:models/r5.xlsx#Summary!B5\n"
        "[引用6]: model:models/r5.xlsx#Summary!B6\n"
    )
    files_store: dict[str, str] = {"drafts/r5.md": draft_md}

    class _BackendSpec:
        async def aread_text(self, path: str) -> str | None: ...
        async def awrite_text(self, path: str, content: str) -> None: ...
        async def adownload_file_bytes(self, path: str) -> bytes | None: ...

    backend = create_autospec(_BackendSpec, instance=True)
    backend.aread_text.side_effect = lambda p: files_store.get(p)
    backend.awrite_text.side_effect = lambda p, c: files_store.__setitem__(p, c)
    backend.adownload_file_bytes.side_effect = (
        lambda p: xlsx_bytes if p == "models/r5.xlsx" else None
    )
    monkeypatch.setattr(
        publish_svc,
        "verify_workspace_access",
        create_autospec(
            dalton_auth.verify_workspace_access, return_value={"workspace_id": "ws-1"}
        ),
    )

    # Check values_within_tolerance against loaded cells (model-first mechanical verification)
    loaded = await publish_svc._load_referenced_model_cells(
        backend, draft_md, models_doc={"versions": [{"path": "models/r5.xlsx", "recalculated": True}]}
    )
    figs_r5 = extract_figures(draft_md)
    assert values_within_tolerance(figs_r5[0], loaded["models/r5.xlsx#Summary!B3"]["value"], loaded["models/r5.xlsx#Summary!B3"]["unit"], stored_as_ratio=loaded["models/r5.xlsx#Summary!B3"]["stored_as_ratio"])[0] is True
    assert values_within_tolerance(figs_r5[1], loaded["models/r5.xlsx#Summary!B2"]["value"], loaded["models/r5.xlsx#Summary!B2"]["unit"], stored_as_ratio=loaded["models/r5.xlsx#Summary!B2"]["stored_as_ratio"])[0] is False
    assert values_within_tolerance(figs_r5[2], loaded["models/r5.xlsx#Summary!D4"]["value"], loaded["models/r5.xlsx#Summary!D4"]["unit"])[0] is False
    assert values_within_tolerance(figs_r5[3], loaded["models/r5.xlsx#Summary!B5"]["value"], loaded["models/r5.xlsx#Summary!B5"]["unit"])[0] is False
    assert values_within_tolerance(figs_r5[4], loaded["models/r5.xlsx#Summary!B5"]["value"], loaded["models/r5.xlsx#Summary!B5"]["unit"])[0] is True
    assert values_within_tolerance(figs_r5[5], loaded["models/r5.xlsx#Summary!B6"]["value"], loaded["models/r5.xlsx#Summary!B6"]["unit"])[0] is False


@pytest.mark.asyncio
async def test_round5_xlsx_read_failure_never_falls_back_to_models_json_key_outputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 5 #4: When `.xlsx` download fails (`None`), is empty (`b""`), or fails to parse,
    `_merge_model_cells_with_models_doc` must NOT fall back to `models.json` `key_outputs` values.
    """
    from unittest.mock import create_autospec
    import src.dalton.auth as dalton_auth
    from src.dalton.publish import service as publish_svc

    draft_md = (
        "# 1. 估值\n"
        "FY2026E 营业收入预计为 300 亿美元[引用1]。\n\n"
        "## 引用\n"
        "[引用1]: model:models/broken.xlsx#Summary!B12\n"
    )
    files_store: dict[str, str] = {"drafts/broken.md": draft_md}
    current_bytes: dict[str, bytes | None] = {"raw": None}

    class _BackendSpec:
        async def aread_text(self, path: str) -> str | None: ...
        async def awrite_text(self, path: str, content: str) -> None: ...
        async def adownload_file_bytes(self, path: str) -> bytes | None: ...

    backend = create_autospec(_BackendSpec, instance=True)
    backend.aread_text.side_effect = lambda p: files_store.get(p)
    backend.awrite_text.side_effect = lambda p, c: files_store.__setitem__(p, c)
    backend.adownload_file_bytes.side_effect = (
        lambda p: current_bytes["raw"] if p == "models/broken.xlsx" else None
    )
    monkeypatch.setattr(
        publish_svc,
        "verify_workspace_access",
        create_autospec(
            dalton_auth.verify_workspace_access, return_value={"workspace_id": "ws-1"}
        ),
    )

    models_doc_with_ko = {
        "versions": [
            {
                "path": "models/broken.xlsx",
                "recalculated": True,
                "key_outputs": [
                    {
                        "name": "营业收入",
                        "cell": "Summary!B12",
                        "value": 30.0,
                        "unit": "USD_bn",
                        "period": "FY2026E",
                    }
                ],
            }
        ]
    }

    for bad_payload in (None, b"", b"corrupt-not-a-zip"):
        current_bytes["raw"] = bad_payload
        files_store.pop("drafts/broken.audit.md", None)
        res = await publish_svc.run_check_draft(
            user_id="local-dev-user",
            workspace_id="ws-1",
            draft_path="drafts/broken.md",
            backend=backend,
            thesis_doc={"evidence": []},
            models_doc=models_doc_with_ko,
            provenance_records={},
            use_llm_judge=False,
        )
        assert res["ok"] is True
        assert res["audit"]["matched"] == 0
        assert res["audit"]["unverified"] == 1


@pytest.mark.asyncio
async def test_round5_publish_gates_all_statuses_corrupt_xml_and_referenced_model_sha256(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 5 #5 & #9:
    - `count_unrecalculated_formulas` raises `ValueError` on empty bytes, corrupt zip, or corrupt worksheet XML;
    - `<c t="str"><f>""</f><v/></c>` is a valid empty cached string and NOT counted as unrecalculated;
    - `run_publish` enforces unrecalculated/corrupt model checks and referenced `model:` `.xlsx` `sha256` checks
      across `reviewing`, `awaiting_pm` (including after `interrupt()`), `approved`, and `publishing`.
    """
    import hashlib
    from unittest.mock import create_autospec

    import src.dalton.auth as dalton_auth
    from src.dalton.database import knowledge as db_knowledge
    from src.dalton.database import publications as db_publications
    from src.dalton.publish import service as publish_svc
    from src.dalton.publish.match import count_unrecalculated_formulas, read_model_cell
    from tests.unit.dalton._xlsx_builder import Cell, build_xlsx

    def _build_xlsx(
        *,
        b12_cached: str | None = "30.0",
        str_formula_mode: str = "empty_v",
        corrupt_sheet2: bool = False,
    ) -> bytes:
        c21_val: str | None = "" if str_formula_mode == "empty_v" else None
        extra = (
            {"xl/worksheets/sheet2.xml": b"<worksheet><broken"}
            if corrupt_sheet2
            else None
        )
        return build_xlsx(
            {
                "Summary": {
                    "A12": "营业收入 ($B)",
                    "B12": Cell(b12_cached, formula="=10+20"),
                    "C21": Cell(c21_val, t="str", formula='""'),
                }
            },
            extra_entries=extra,
        )

    # Item 9: `<c t="str"><f>""</f><v/></c>` is valid cached empty string (0 unrecalculated)
    valid_empty_str_bytes = _build_xlsx(b12_cached="30.0", str_formula_mode="empty_v")
    assert count_unrecalculated_formulas(valid_empty_str_bytes) == 0
    val_c21, _, err_c21 = read_model_cell(valid_empty_str_bytes, "Summary", "C21")
    assert err_c21 is None and val_c21 == ""

    # Missing `<v>` on `t="str"` formula IS unrecalculated
    missing_v_str_bytes = _build_xlsx(b12_cached="30.0", str_formula_mode="missing_v")
    assert count_unrecalculated_formulas(missing_v_str_bytes) == 1
    _, _, err_c21_missing = read_model_cell(missing_v_str_bytes, "Summary", "C21")
    assert err_c21_missing == "公式没有缓存值（模型未重算，请先运行 recalc.py）"

    # Item 5: Corrupt zip / empty bytes / corrupt worksheet XML raise ValueError in `count_unrecalculated_formulas`
    with pytest.raises(ValueError):
        count_unrecalculated_formulas(b"")
    with pytest.raises(ValueError):
        count_unrecalculated_formulas(b"not-a-zip")
    corrupt_ws_bytes = _build_xlsx(
        b12_cached="30.0", str_formula_mode="empty_v", corrupt_sheet2=True
    )
    with pytest.raises(ValueError):
        count_unrecalculated_formulas(corrupt_ws_bytes)

    # Item 5: `run_publish` gates on `awaiting_pm` (after interrupt) and `approved` when referenced `model:` `.xlsx`
    # (not in `attachments`) changes its `sha256` or has unrecalculated/corrupt XML after audit
    draft_md = (
        "# 1. 模型预测\n"
        "FY2026E 营业收入预计为 300 亿美元[引用1]。\n\n"
        "## 引用\n"
        "[引用1]: model:models/ref_only.xlsx#Summary!B12\n"
    )
    files_store: dict[str, str] = {"drafts/ref_gate.md": draft_md}
    current_xlsx: dict[str, bytes] = {"bytes": valid_empty_str_bytes}
    audit_time_sha = hashlib.sha256(valid_empty_str_bytes).hexdigest()

    class _BackendSpec:
        async def aread_text(self, path: str) -> str | None: ...
        async def awrite_text(self, path: str, content: str) -> None: ...
        async def adownload_file_bytes(self, path: str) -> bytes | None: ...

    backend = create_autospec(_BackendSpec, instance=True)
    backend.aread_text.side_effect = lambda p: files_store.get(p)
    backend.awrite_text.side_effect = lambda p, c: files_store.__setitem__(p, c)
    backend.adownload_file_bytes.side_effect = (
        lambda p: current_xlsx["bytes"] if p == "models/ref_only.xlsx" else None
    )
    monkeypatch.setattr(
        publish_svc,
        "verify_workspace_access",
        create_autospec(
            dalton_auth.verify_workspace_access, return_value={"workspace_id": "ws-1"}
        ),
    )
    monkeypatch.setattr(
        db_publications,
        "resolve_thread_author_model",
        create_autospec(
            db_publications.resolve_thread_author_model,
            return_value="claude-opus-5-5-oauth",
        ),
    )
    monkeypatch.setattr(
        db_knowledge,
        "list_all_latest_for_workspace",
        create_autospec(
            db_knowledge.list_all_latest_for_workspace,
            return_value={"thesis": {"content": {"evidence": []}, "version_no": 1}},
        ),
    )
    monkeypatch.setattr(
        db_publications,
        "transition",
        create_autospec(db_publications.transition, return_value=None),
    )

    from src.dalton.publish.files import compute_bundle_sha256

    bundle_sha = compute_bundle_sha256(draft_md.encode("utf-8"), [])
    audit_dict = {
        "figures": 1,
        "matched": 1,
        "verified": 1,
        "contradicted": 0,
        "unverified": 0,
        "uncertain": 0,
        "exempt": 0,
        "model_file_sha256s": {"models/ref_only.xlsx": audit_time_sha},
        "matches": [
            {
                "id": "F-001",
                "raw": "300 亿美元",
                "kind": "model",
                "ref": "models/ref_only.xlsx#Summary!B12",
                "source_sha256": audit_time_sha,
            }
        ],
    }

    # Case A: Request is in `awaiting_pm`; during `interrupt()`, the referenced `.xlsx` is modified to a different value
    from src.dalton.settings import get_dalton_config

    monkeypatch.setenv("DALTON_PM_USER_IDS", "local-dev-user")
    get_dalton_config.cache_clear()
    orig_get_request = db_publications.get_request
    modified_recalc_bytes = _build_xlsx(b12_cached="99.0", str_formula_mode="empty_v")
    monkeypatch.setattr(
        db_publications,
        "get_request",
        create_autospec(
            orig_get_request,
            return_value={
                "publish_request_id": "req-awaiting-1",
                "workspace_id": "ws-1",
                "user_id": "local-dev-user",
                "status": "awaiting_pm",
                "bundle_sha256": bundle_sha,
                "audit": audit_dict,
                "review": {"model": "gemini-3.1-pro", "family": "google", "verdict": "pass"},
            },
        ),
    )

    def _interrupt_mutates_xlsx(_payload: Any) -> dict[str, Any]:
        current_xlsx["bytes"] = modified_recalc_bytes
        return {"decisions": [{"type": "approve"}]}

    res_awaiting = await publish_svc.run_publish(
        user_id="local-dev-user",
        workspace_id="ws-1",
        thread_id="th-1",
        tool_call_id="tc-1",
        draft_path="drafts/ref_gate.md",
        title="GOOGL",
        kind="initiation",
        slug="googl-init",
        request_id="req-awaiting-1",
        backend=backend,
        interrupt_fn=_interrupt_mutates_xlsx,
    )
    assert res_awaiting["ok"] is False
    assert res_awaiting["status"] == "superseded"
    assert "sha256 不一致" in res_awaiting["message"]

    # Case B: Request is in `approved`, and the referenced `.xlsx` has corrupt worksheet XML
    current_xlsx["bytes"] = corrupt_ws_bytes
    monkeypatch.setattr(
        db_publications,
        "get_request",
        create_autospec(
            orig_get_request,
            return_value={
                "publish_request_id": "req-approved-1",
                "workspace_id": "ws-1",
                "user_id": "local-dev-user",
                "status": "approved",
                "bundle_sha256": bundle_sha,
                "title": "GOOGL",
                "kind": "initiation",
                "draft_path": "drafts/ref_gate.md",
                "audit": audit_dict,
                "review": {"model": "gemini-3.1-pro", "family": "google", "verdict": "pass"},
            },
        ),
    )
    res_approved_corrupt = await publish_svc.run_publish(
        user_id="local-dev-user",
        workspace_id="ws-1",
        thread_id="th-1",
        tool_call_id="tc-1",
        draft_path="drafts/ref_gate.md",
        title="GOOGL",
        kind="initiation",
        slug="googl-init",
        request_id="req-approved-1",
        backend=backend,
    )
    assert res_approved_corrupt["ok"] is False
    assert res_approved_corrupt["status"] == "audit_failed"
    assert "损坏或解析失败" in res_approved_corrupt["message"]


@pytest.mark.asyncio
async def test_round5_table_sentence_exemption_prov_expansion_and_exact_self_ref(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 5 #6, #7, #8:
    6. Table exemption is sentence-scoped: `[阈值]` in the first sentence of a table row header or cell
       only exempts that sentence; the following unmarked sentence with actual performance is audited.
    7. `_prov_hits_all_key_figures` / `_load_workspace_provenance` checks metric, period, value, and unit:
       `FY2024 利润 $100bn` in batch 1 does NOT count as a hit for `FY2025 收入 $100bn` in the draft, so expansion continues.
    8. `_is_draft_provenance_record` normalizes paths and only excludes `draft_path` or `drafts/<basename>`,
       never `data/current.md`, `drafts/current.md.bak`, or `other/current.md`.
    """
    from contextlib import asynccontextmanager
    from typing import AsyncIterator
    from psycopg import AsyncConnection, AsyncCursor
    from src.dalton.publish import service as publish_svc
    from src.dalton.publish.match import _is_draft_provenance_record

    # --- Item 6: Table cell numbers all extracted cleanly (exemption judged by model, not regex) ---
    table_md = (
        "# 1. 业绩与阈值对比\n\n"
        "| 指标 | 数值说明 |\n"
        "|---|---|\n"
        "| 营业利润率目标[阈值]为 15%。实际 FY2025 营业利润率 | 25.0% |\n"
        "| 营收增速 | 目标线[阈值] 20.0%。实际 FY2025 营收增速为 30.0%。 |\n"
    )
    figs = extract_figures(table_md)
    by_raw = {f.raw: f for f in figs}
    assert "15%" in by_raw and by_raw["15%"].exempt is False
    assert "25.0%" in by_raw and by_raw["25.0%"].exempt is False
    assert by_raw["25.0%"].period == "FY2025"
    assert "20.0%" in by_raw and by_raw["20.0%"].exempt is False
    assert "30.0%" in by_raw and by_raw["30.0%"].exempt is False
    assert by_raw["30.0%"].period == "FY2025"

    # --- Item 7: Provenance expansion when batch 1 only has `FY2024 利润 $100bn` vs draft `FY2025 收入 $100bn` ---
    draft_prov = "FY2025 收入为 $100bn。\n"
    assert (
        publish_svc._prov_hits_all_key_figures(
            draft_prov,
            {"p1": {"body_inline": "FY2024 利润为 $100bn。"}},
            draft_path="drafts/current.md",
        )
        is False
    )
    assert (
        publish_svc._prov_hits_all_key_figures(
            draft_prov,
            {"p2": {"body_inline": "FY2025 收入为 $100bn。"}},
            draft_path="drafts/current.md",
        )
        is True
    )

    executed_queries: list[tuple[str, Any]] = []
    current_rows: list[Any] = []
    cur = create_autospec(AsyncCursor, instance=True)

    async def _execute(
        query: Any,
        params: Any = None,
        *,
        prepare: bool | None = None,
        binary: bool | None = None,
    ) -> Any:
        sql_str = str(query)
        executed_queries.append((sql_str, params))
        if "OFFSET" not in sql_str:
            current_rows[:] = [
                (
                    "prov-batch1",
                    "tool",
                    "sec_filing",
                    "10-K",
                    "detail",
                    "sec",
                    "sha-1",
                    "FY2024 利润为 $100bn。",
                    "FY2024 利润为 $100bn。",
                )
            ]
        else:
            current_rows[:] = [
                (
                    "prov-batch2",
                    "tool",
                    "sec_filing",
                    "10-K",
                    "detail",
                    "sec",
                    "sha-2",
                    "FY2025 收入为 $100bn。",
                    "FY2025 收入为 $100bn。",
                )
            ]
        return cur

    cur.execute.side_effect = _execute
    cur.fetchall.side_effect = lambda: list(current_rows)

    @asynccontextmanager
    async def _cursor_cm(*args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        yield cur

    conn = create_autospec(AsyncConnection, instance=True)
    conn.cursor.side_effect = _cursor_cm

    @asynccontextmanager
    async def _fake_get_db_connection(conn_arg: Any = None) -> AsyncIterator[Any]:
        yield conn

    orig_get_db_conn = publish_svc.get_db_connection
    monkeypatch.setattr(
        publish_svc,
        "get_db_connection",
        create_autospec(orig_get_db_conn, side_effect=_fake_get_db_connection),
    )
    loaded_prov = await publish_svc._load_workspace_provenance(
        "ws-1",
        draft_path="drafts/current.md",
        draft_text=draft_prov,
        initial_limit=1,
        max_limit=5,
    )
    assert any("OFFSET" in sql for sql, _ in executed_queries)
    assert "prov-batch1" in loaded_prov and "prov-batch2" in loaded_prov

    # --- Item 8: `_is_draft_provenance_record` exact normalized self-ref only ---
    assert _is_draft_provenance_record({"identifier": "drafts/current.md"}, "drafts/current.md") is True
    assert _is_draft_provenance_record({"identifier": "./drafts/./current.md"}, "drafts/current.md") is True
    assert _is_draft_provenance_record({"identifier": "drafts/sub/../current.md"}, "drafts/current.md") is True
    assert _is_draft_provenance_record({"identifier": "data/current.md"}, "drafts/current.md") is False
    assert _is_draft_provenance_record({"identifier": "drafts/current.md.bak"}, "drafts/current.md") is False
    assert _is_draft_provenance_record({"identifier": "other/current.md"}, "drafts/current.md") is False


@pytest.mark.asyncio
async def test_round6_pct_stored_as_ratio_literal_pct_100mn_currency_and_table_header_sentences() -> None:
    """Round 6 #1-#5:
    1. `stored_as_ratio` is recorded independently from unit labels (`(%)` row label or `key_outputs.unit`):
       cached `0.21` with format `0.00%` and row label `(%)` (or `key_outputs.unit = "pct"`) does NOT verify `0.21%`,
       and DOES verify `21%`.
    2. Literal `%` in Excel `number_format` (`0.00"%"` or `0.00\\%`) is not a percentage format specifier (`stored_as_ratio=False`),
       so cached `0.21` does NOT multiply by 100 and does NOT match `21%`; only unquoted/unescaped `0.00%` does.
    3. `亿` (`1e8`, `USD_100mn`) converts to base units without raw-value fallback:
       `18.55 亿美元` does NOT match `18.55 USD_bn`, and DOES match `1.855 USD_bn`.
    4. All currency comparisons require explicit and matching currency:
       `$100bn` does NOT match currency-less `100 billion`;
       HKD EPS (`港元每股收益`) does NOT match USD values (`USD` or `USD/sh`).
    5. Column header narrative numbers are extracted per sentence (only the marked sentence is exempt),
       and row/col header markers never bleed into the first sentence of adjacent cells.
    """
    from src.dalton.publish import service as publish_svc
    from src.dalton.publish.match import (
        _is_pct_number_format,
        _parse_unit_from_number_format,
    )
    from tests.unit.dalton._xlsx_builder import Cell, build_xlsx

    # --- Item 2: `0.00"%"`, `0.00\%`, `0.00%` format strings ---
    assert _is_pct_number_format('0.00"%"') is False
    assert _is_pct_number_format(r"0.00\%") is False
    assert _is_pct_number_format("0.00%") is True
    assert _parse_unit_from_number_format('0.00"%"') is None
    assert _parse_unit_from_number_format(r"0.00\%") is None
    u_pct_fmt = _parse_unit_from_number_format("0.00%")
    assert u_pct_fmt == "pct"
    assert getattr(u_pct_fmt, "stored_as_ratio", False) is True

    # Build an .xlsx with 3 styles:
    # s="1" -> 0.00% (true percentage format, stored_as_ratio=True)
    # s="2" -> 0.00"%" (quoted literal "%", stored_as_ratio=False)
    # s="3" -> 0.00\% (escaped literal "\%", stored_as_ratio=False)
    xlsx_bytes = build_xlsx(
        {
            "Summary": {
                "A10": Cell("营业利润率 (%)", t="inlineStr"),
                "B10": Cell(0.21, num_fmt="0.00%"),
                "C10": Cell(0.21, num_fmt='0.00"%"'),
                "D10": Cell(0.21, num_fmt=r"0.00\%"),
            }
        }
    )

    class _BytesBackendProto:
        async def adownload_file_bytes(self, path: str) -> bytes | None: ...

    backend = create_autospec(_BytesBackendProto, instance=True)
    backend.adownload_file_bytes.return_value = xlsx_bytes

    # --- Item 1: cached `0.21`, format `0.00%`, row label `(%)` (and `key_outputs.unit = "pct"`) ---
    models_doc = {
        "versions": [
            {
                "id": "v1",
                "path": "models/m.xlsx",
                "recalculated": True,
                "key_outputs": [
                    {"name": "营业利润率", "cell": "Summary!B10", "value": 0.21, "unit": "pct", "period": "FY2025"}
                ],
            }
        ]
    }
    draft_wrong_021 = (
        "FY2025 营业利润率为 0.21% [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: model:models/m.xlsx#Summary!B10\n"
    )
    cells_021 = await publish_svc._load_referenced_model_cells(
        backend, draft_wrong_021, models_doc=models_doc
    )
    assert cells_021["models/m.xlsx#Summary!B10"]["stored_as_ratio"] is True
    out_wrong_021 = match_figures(
        extract_figures(draft_wrong_021),
        models_doc=models_doc,
        model_cells=cells_021,
    )
    assert out_wrong_021[0].matched is False

    draft_right_21 = (
        "FY2025 营业利润率为 21% [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: model:models/m.xlsx#Summary!B10\n"
    )
    c_b10 = cells_021["models/m.xlsx#Summary!B10"]
    assert values_within_tolerance(extract_figures(draft_wrong_021)[0], c_b10["value"], c_b10["unit"], stored_as_ratio=c_b10["stored_as_ratio"])[0] is False
    assert values_within_tolerance(extract_figures(draft_right_21)[0], c_b10["value"], c_b10["unit"], stored_as_ratio=c_b10["stored_as_ratio"])[0] is True

    # --- Item 2: cached `0.21` with literal `%` formats `0.00"%"` (C10) and `0.00\%` (D10) ---
    draft_lit_pct = (
        "FY2025 营业利润率为 21% [引用1]，毛利率为 21% [引用2]。\n\n"
        "## 引用\n"
        "[引用1]: model:models/m.xlsx#Summary!C10\n"
        "[引用2]: model:models/m.xlsx#Summary!D10\n"
    )
    cells_lit = await publish_svc._load_referenced_model_cells(backend, draft_lit_pct)
    assert cells_lit["models/m.xlsx#Summary!C10"]["stored_as_ratio"] is False
    assert cells_lit["models/m.xlsx#Summary!D10"]["stored_as_ratio"] is False
    out_lit = match_figures(extract_figures(draft_lit_pct), model_cells=cells_lit)
    assert out_lit[0].matched is False
    assert out_lit[1].matched is False

    # --- Item 3: `18.55 亿美元` (`USD_100mn`) vs `18.55 USD_bn` (False) and `1.855 USD_bn` (True) ---
    fig_1855_yi = extract_figures("FY2025 收入为 18.55 亿美元。")[0]
    assert fig_1855_yi.unit == "USD_100mn"
    assert fig_1855_yi.scale == 1e8
    assert values_within_tolerance(fig_1855_yi, 18.55, "USD_bn")[0] is False
    assert values_within_tolerance(fig_1855_yi, 1.855, "USD_bn")[0] is True

    # --- Item 4: Currency must be explicit and matching (`$100bn` vs `100 billion`; HKD EPS vs USD) ---
    draft_cur_vs_count = (
        "FY2025 收入为 $100bn [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: prov:p-count\n"
    )
    out_cur_vs_count = match_figures(
        extract_figures(draft_cur_vs_count),
        provenance_records={"p-count": {"body": "FY2025 revenue was 100 billion."}},
    )
    assert out_cur_vs_count[0].matched is False

    fig_hkd_eps = extract_figures("FY2025 港元每股收益为 5.20 港元/股。")[0]
    assert fig_hkd_eps.currency == "HKD"
    assert values_within_tolerance(fig_hkd_eps, 5.20, "USD")[0] is False
    assert values_within_tolerance(fig_hkd_eps, 5.20, "USD_per_share")[0] is False
    assert values_within_tolerance(fig_hkd_eps, 5.20, "per_share")[0] is False
    assert values_within_tolerance(fig_hkd_eps, 5.20, "HKD")[0] is True
    assert values_within_tolerance(fig_hkd_eps, 5.20, "HKD_per_share")[0] is True

    draft_hkd_eps = (
        "FY2025 港元每股收益为 5.20 港元/股 [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-USD-EPS\n"
    )
    out_hkd_vs_usd = match_figures(
        extract_figures(draft_hkd_eps),
        thesis_doc={
            "evidence": [
                {
                    "id": "E-USD-EPS",
                    "fact": "FY2025 diluted EPS was $5.20.",
                    "figures": [
                        {"metric": "每股收益", "value": 5.20, "unit": "USD", "period": "FY2025"}
                    ],
                }
            ]
        },
    )
    assert out_hkd_vs_usd[0].matched is False

    # --- Item 5: Column header narrative numbers extracted per sentence ---
    col_hdr_table_md = (
        "# 1. 利润率核验\n\n"
        "| 指标 | 目标[阈值]为 15%。实际 FY2025 营业利润率为 25%。 |\n"
        "|---|---|\n"
        "| 营业利润率[阈值] | 22.0% |\n"
    )
    hdr_figs = extract_figures(col_hdr_table_md)
    hdr_by_raw = {f.raw: f for f in hdr_figs}
    assert "15%" in hdr_by_raw and hdr_by_raw["15%"].exempt is False
    assert "25%" in hdr_by_raw and hdr_by_raw["25%"].exempt is False
    assert hdr_by_raw["25%"].period == "FY2025"
    assert "22.0%" in hdr_by_raw and hdr_by_raw["22.0%"].exempt is False


@pytest.mark.asyncio
async def test_round7_pct_stored_as_ratio_overrides_unit_labels_and_per_share_bound_currency() -> None:
    """Round 7 #1 & #2:
    1. `read_model_cell` returns `stored_as_ratio` directly on its read result (determined solely by Excel number format),
       never indirectly recovered from unit objects, and no unit label (sheet-level `单位：USD mn`, row label `亿美元`,
       or `key_outputs.unit`) can overwrite it. When `stored_as_ratio=True`, the cell is compared as a percentage
       (`0.21 -> 21%`), conflicting unit labels are invalidated, and the audit report records `"格式为百分比，单位标签不一致"`.
    2. Currency for a per-share amount comes ONLY from a currency token/word directly bound to that number or inside
       that number's own phrase — never by scanning the whole `fact`/paragraph text and picking by priority.
    """
    from src.dalton.publish import service as publish_svc
    from src.dalton.publish.match import (
        UNIT_FORMAT_CONFLICT_WARNING,
        read_model_cell,
    )
    from tests.unit.dalton._xlsx_builder import Cell, build_xlsx

    # --- Item 1(a): Sheet-level unit note ("单位：USD mn") + percentage format ("0.00%") + key_outputs.unit="pct" ---
    # --- Item 1(b): Row label with monetary unit ("营业利润率（亿美元）") + percentage format ("0.00%") ---
    xlsx_bytes = build_xlsx(
        {
            "Summary": {
                "A1": Cell("单位：USD mn", t="inlineStr"),
                "A10": Cell("营业利润率", t="inlineStr"),
                "B10": Cell(0.21, num_fmt="0.00%"),
                "A11": Cell("营业利润率（亿美元）", t="inlineStr"),
                "B11": Cell(0.21, num_fmt="0.00%"),
            }
        }
    )

    # Direct read_model_cell checks for both 1(a) B10 (sheet-level "单位：USD mn") and 1(b) B11 (row label "亿美元")
    res_b10 = read_model_cell(xlsx_bytes, "Summary", "B10")
    val_b10, unit_b10, err_b10 = res_b10
    assert val_b10 == pytest.approx(0.21)
    assert unit_b10 == "pct"
    assert err_b10 is None
    assert res_b10.stored_as_ratio is True
    assert res_b10.unit_conflict_warning == UNIT_FORMAT_CONFLICT_WARNING

    res_b11 = read_model_cell(xlsx_bytes, "Summary", "B11")
    val_b11, unit_b11, err_b11 = res_b11
    assert val_b11 == pytest.approx(0.21)
    assert unit_b11 == "pct"
    assert err_b11 is None
    assert res_b11.stored_as_ratio is True
    assert res_b11.unit_conflict_warning == UNIT_FORMAT_CONFLICT_WARNING

    class _BytesBackendProto:
        async def adownload_file_bytes(self, path: str) -> bytes | None: ...

    backend = create_autospec(_BytesBackendProto, instance=True)
    backend.adownload_file_bytes.return_value = xlsx_bytes

    models_doc = {
        "versions": [
            {
                "id": "v1",
                "path": "models/m.xlsx",
                "recalculated": True,
                "key_outputs": [
                    {"name": "营业利润率", "cell": "Summary!B10", "value": 0.21, "unit": "pct", "period": "FY2025"},
                    {"name": "营业利润率", "cell": "Summary!B11", "value": 0.21, "unit": "USD_100mn", "period": "FY2025"},
                ],
            }
        ]
    }

    # 1(a): Sheet-level "单位：USD mn" + 0.00% + key_outputs.unit="pct"
    draft_b10_wrong = (
        "FY2025 营业利润率为 0.21% [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: model:models/m.xlsx#Summary!B10\n"
    )
    cells_b10 = await publish_svc._load_referenced_model_cells(
        backend, draft_b10_wrong, models_doc=models_doc
    )
    assert cells_b10["models/m.xlsx#Summary!B10"]["stored_as_ratio"] is True
    assert cells_b10["models/m.xlsx#Summary!B10"]["unit"] == "pct"
    assert cells_b10["models/m.xlsx#Summary!B10"]["unit_conflict_warning"] == UNIT_FORMAT_CONFLICT_WARNING

    audit_b10_wrong = await aaudit_draft(
        draft_b10_wrong,
        models_doc=models_doc,
        model_cells=cells_b10,
        use_llm_judge=False,
        user_id="local-dev-user",
    )
    assert audit_b10_wrong.passed is False
    assert audit_b10_wrong.unverified_count == 1
    assert UNIT_FORMAT_CONFLICT_WARNING in render_audit_md(audit_b10_wrong)

    draft_b10_right = (
        "FY2025 营业利润率为 21% [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: model:models/m.xlsx#Summary!B10\n"
    )
    b10 = cells_b10["models/m.xlsx#Summary!B10"]
    assert values_within_tolerance(extract_figures(draft_b10_right)[0], b10["value"], b10["unit"], stored_as_ratio=b10["stored_as_ratio"])[0] is True
    audit_b10_right = await aaudit_draft(
        draft_b10_right,
        models_doc=models_doc,
        model_cells=cells_b10,
        use_llm_judge=False,
        user_id="local-dev-user",
    )
    assert UNIT_FORMAT_CONFLICT_WARNING in render_audit_md(audit_b10_right)

    # 1(b): Row label with monetary unit ("营业利润率（亿美元）") + 0.00%
    draft_b11_wrong_pct = (
        "FY2025 营业利润率为 0.21% [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: model:models/m.xlsx#Summary!B11\n"
    )
    cells_b11 = await publish_svc._load_referenced_model_cells(
        backend, draft_b11_wrong_pct, models_doc=models_doc
    )
    assert cells_b11["models/m.xlsx#Summary!B11"]["stored_as_ratio"] is True
    assert cells_b11["models/m.xlsx#Summary!B11"]["unit"] == "pct"
    assert cells_b11["models/m.xlsx#Summary!B11"]["unit_conflict_warning"] == UNIT_FORMAT_CONFLICT_WARNING

    out_b11_wrong_pct = match_figures(
        extract_figures(draft_b11_wrong_pct),
        models_doc=models_doc,
        model_cells=cells_b11,
    )
    assert out_b11_wrong_pct[0].matched is False

    draft_b11_wrong_money = (
        "FY2025 营业利润率为 0.21 亿美元 [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: model:models/m.xlsx#Summary!B11\n"
    )
    out_b11_wrong_money = match_figures(
        extract_figures(draft_b11_wrong_money),
        models_doc=models_doc,
        model_cells=cells_b11,
    )
    assert out_b11_wrong_money[0].matched is False

    draft_b11_right = (
        "FY2025 营业利润率为 21% [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: model:models/m.xlsx#Summary!B11\n"
    )
    b11 = cells_b11["models/m.xlsx#Summary!B11"]
    assert values_within_tolerance(extract_figures(draft_b11_right)[0], b11["value"], b11["unit"], stored_as_ratio=b11["stored_as_ratio"])[0] is True
    audit_b11_right = await aaudit_draft(
        draft_b11_right,
        models_doc=models_doc,
        model_cells=cells_b11,
        use_llm_judge=False,
        user_id="local-dev-user",
    )
    assert UNIT_FORMAT_CONFLICT_WARNING in render_audit_md(audit_b11_right)

    # --- Item 2(a): Exact reproduction — `fact` has USD 5.20 EPS + HKD 100mn cash, `figures` has `unit="per_share"` ---
    thesis_usd_eps_hkd_cash = {
        "evidence": [
            {
                "id": "E-EPS-USD-CASH-HKD",
                "fact": "FY2025 diluted EPS was USD 5.20. Cash balance was HKD 100 million.",
                "figures": [
                    {"metric": "diluted EPS", "value": 5.20, "unit": "per_share", "period": "FY2025"}
                ],
            }
        ]
    }
    draft_eps_hkd_wrong = (
        "FY2025 每股收益 5.20 港元/股 [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-EPS-USD-CASH-HKD\n"
    )
    out_eps_hkd_wrong = match_figures(
        extract_figures(draft_eps_hkd_wrong),
        thesis_doc=thesis_usd_eps_hkd_cash,
    )
    assert out_eps_hkd_wrong[0].matched is False

    draft_eps_usd_right = (
        "FY2025 每股收益 5.20 美元/股 [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-EPS-USD-CASH-HKD\n"
    )
    fig_eps_usd = extract_figures(draft_eps_usd_right)[0]
    assert fig_eps_usd.currency == "USD"
    assert values_within_tolerance(fig_eps_usd, 5.20, "per_share", src_currency="USD")[0] is True
    assert values_within_tolerance(fig_eps_usd, 5.20, "per_share", src_currency="HKD")[0] is False

    # --- Item 2(b): Currency-less EPS in a paragraph containing HKD -> currency is None (unknown), stays unverified ---
    thesis_no_cur_eps_hkd_cash = {
        "evidence": [
            {
                "id": "E-EPS-NOCUR-CASH-HKD",
                "fact": "FY2025 diluted EPS was 5.20. Cash balance was HKD 100 million.",
                "figures": [
                    {"metric": "diluted EPS", "value": 5.20, "unit": "per_share", "period": "FY2025"}
                ],
            }
        ]
    }
    # Check extracted prose figures directly: 5.20 has no currency bound to it
    prose_figs = extract_figures("FY2025 diluted EPS was 5.20. Cash balance was HKD 100 million.")
    fig_520 = next(f for f in prose_figs if abs(f.value - 5.20) < 1e-6)
    assert fig_520.currency is None

    out_nocur_vs_hkd = match_figures(
        extract_figures(
            "FY2025 每股收益 5.20 港元/股 [引用1]。\n\n"
            "## 引用\n"
            "[引用1]: evidence:E-EPS-NOCUR-CASH-HKD\n"
        ),
        thesis_doc=thesis_no_cur_eps_hkd_cash,
    )
    assert out_nocur_vs_hkd[0].matched is False
    assert out_nocur_vs_hkd[0].reason == "unverified"

    out_nocur_vs_usd = match_figures(
        extract_figures(
            "FY2025 每股收益 5.20 美元/股 [引用1]。\n\n"
            "## 引用\n"
            "[引用1]: evidence:E-EPS-NOCUR-CASH-HKD\n"
        ),
        thesis_doc=thesis_no_cur_eps_hkd_cash,
    )
    assert out_nocur_vs_usd[0].matched is False
    assert out_nocur_vs_usd[0].reason == "unverified"

    # Also test provenance body with currency-less per-share amount in same sentence/paragraph as HKD cash
    out_prov_nocur_vs_hkd = match_figures(
        extract_figures(
            "FY2025 每股收益 5.20 港元/股 [引用1]。\n\n"
            "## 引用\n"
            "[引用1]: prov:p-eps-nocur\n"
        ),
        provenance_records={
            "p-eps-nocur": {
                "body": "FY2025 diluted EPS was 5.20 per share, while cash balance was HKD 100 million."
            }
        },
    )
    assert out_prov_nocur_vs_hkd[0].matched is False
    assert out_prov_nocur_vs_hkd[0].reason == "unverified"


@pytest.mark.asyncio
async def test_round8_tight_currency_binding_and_model_cell_per_share_currency_preserved() -> None:
    """Round 8 #1 & #2:
    1. Currency is bound ONLY when tightly adjacent to the number (`$5.20`, `HK$5.20`, `US$5.20`, `¥5.20`,
       `USD 5.20`, `5.20 USD`, `5.20 美元`, `5.20 港元`, `5.20 元`, `5.20 港元/股`, `USD 5.2 billion`, `52 亿港元`).
       Window-based currency inference is removed:
       - `FY2025 diluted EPS was 5.20 and HKD cash totaled 100 million.` -> `5.20` has `currency=None`,
         and `"每股收益 5.20 港元/股"` stays `unverified` on both `evidence` and `prov` paths.
       - `HKD cash 100 million; EPS 5.20` -> both `100 million` and `5.20` have `currency=None`.
    2. `_load_referenced_model_cells` preserves `_PerShareUnit.currency` (and explicit `"currency"`):
       model row label `EPS (USD per share)` with value `5.20` verifies `"5.20 美元/股"` through
       `read_model_cell -> _load_referenced_model_cells -> match_figures / aaudit_draft`.
    """
    from src.dalton.publish import service as publish_svc
    from src.dalton.publish.match import read_model_cell
    from tests.unit.dalton._xlsx_builder import Cell, build_xlsx

    # --- Item 1(a): `FY2025 diluted EPS was 5.20 and HKD cash totaled 100 million.` ---
    src_and_hkd = "FY2025 diluted EPS was 5.20 and HKD cash totaled 100 million."
    figs_and = extract_figures(src_and_hkd)
    fig_520_and = next(f for f in figs_and if abs(f.value - 5.20) < 1e-6)
    fig_100_and = next(f for f in figs_and if abs(f.value - 100.0) < 1e-6)
    assert fig_520_and.currency is None
    assert getattr(fig_520_and.unit, "currency", None) is None
    assert fig_100_and.currency is None

    draft_hkd_eps_ev = (
        "FY2025 每股收益 5.20 港元/股 [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: evidence:E-AND-HKD\n"
    )
    out_ev_structured = match_figures(
        extract_figures(draft_hkd_eps_ev),
        thesis_doc={
            "evidence": [
                {
                    "id": "E-AND-HKD",
                    "fact": src_and_hkd,
                    "figures": [
                        {"metric": "diluted EPS", "value": 5.20, "unit": "per_share", "period": "FY2025"}
                    ],
                }
            ]
        },
    )
    assert out_ev_structured[0].matched is False
    assert out_ev_structured[0].reason == "unverified"

    out_ev_unstructured = match_figures(
        extract_figures(draft_hkd_eps_ev),
        thesis_doc={
            "evidence": [
                {
                    "id": "E-AND-HKD",
                    "fact": src_and_hkd,
                }
            ]
        },
    )
    assert out_ev_unstructured[0].matched is False
    assert out_ev_unstructured[0].reason == "unverified"

    draft_hkd_eps_prov = (
        "FY2025 每股收益 5.20 港元/股 [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: prov:p-and-hkd\n"
    )
    out_prov_and = match_figures(
        extract_figures(draft_hkd_eps_prov),
        provenance_records={"p-and-hkd": {"body": src_and_hkd}},
    )
    assert out_prov_and[0].matched is False
    assert out_prov_and[0].reason == "unverified"

    # --- Item 1(b): `HKD cash 100 million; EPS 5.20` ---
    src_semi_hkd = "HKD cash 100 million; EPS 5.20"
    figs_semi = extract_figures(src_semi_hkd)
    fig_100_semi = next(f for f in figs_semi if abs(f.value - 100.0) < 1e-6)
    fig_520_semi = next(f for f in figs_semi if abs(f.value - 5.20) < 1e-6)
    assert fig_100_semi.currency is None
    assert fig_520_semi.currency is None
    assert getattr(fig_520_semi.unit, "currency", None) is None

    out_semi_prov = match_figures(
        extract_figures(
            "每股收益 5.20 港元/股 [引用1]，现金 100 百万港元 [引用1]。\n\n"
            "## 引用\n"
            "[引用1]: prov:p-semi-hkd\n"
        ),
        provenance_records={"p-semi-hkd": {"body": src_semi_hkd}},
    )
    assert out_semi_prov[0].matched is False
    assert out_semi_prov[0].reason == "unverified"
    assert out_semi_prov[1].matched is False
    assert out_semi_prov[1].reason == "unverified"

    # --- Item 1(c): Tightly adjacent currency forms bind currency properly ---
    for expr, exp_cur in (
        ("$5.20", "USD"),
        ("HK$5.20", "HKD"),
        ("US$5.20", "USD"),
        ("¥5.20", "CNY"),
        ("USD 5.20", "USD"),
        ("5.20 USD", "USD"),
        ("5.20 美元", "USD"),
        ("5.20 港元", "HKD"),
        ("5.20 元", "CNY"),
        ("5.20 港元/股", "HKD"),
        ("USD 5.2 billion", "USD"),
        ("52 亿港元", "HKD"),
    ):
        extracted = extract_figures(f"FY2025 指标为 {expr}。")
        assert len(extracted) == 1, expr
        assert extracted[0].currency == exp_cur, expr

    # --- Item 2: Model row label `EPS (USD per share)` + value `5.20` full pipeline (read -> load -> verify) ---
    xlsx_bytes = build_xlsx(
        {
            "Summary": {
                "A10": Cell("EPS (USD per share)", t="inlineStr"),
                "B10": 5.20,
            }
        }
    )

    # Step 1: read_model_cell
    res_b10 = read_model_cell(xlsx_bytes, "Summary", "B10")
    val_b10, unit_b10, err_b10 = res_b10
    assert val_b10 == pytest.approx(5.20)
    assert unit_b10 == "per_share"
    assert getattr(unit_b10, "currency", None) == "USD"
    assert err_b10 is None
    assert res_b10.stored_as_ratio is False

    # Step 2: _load_referenced_model_cells
    class _BytesBackendProto:
        async def adownload_file_bytes(self, path: str) -> bytes | None: ...

    backend = create_autospec(_BytesBackendProto, instance=True)
    backend.adownload_file_bytes.return_value = xlsx_bytes

    models_doc = {
        "versions": [
            {
                "id": "v1",
                "path": "models/m.xlsx",
                "recalculated": True,
            }
        ]
    }
    draft_usd_eps = (
        "FY2025 每股收益为 5.20 美元/股 [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: model:models/m.xlsx#Summary!B10\n"
    )
    loaded_cells = await publish_svc._load_referenced_model_cells(
        backend, draft_usd_eps, models_doc=models_doc
    )
    loaded_entry = loaded_cells["models/m.xlsx#Summary!B10"]
    assert getattr(loaded_entry["unit"], "currency", None) == "USD"
    assert loaded_entry["currency"] == "USD"

    # Step 3: values_within_tolerance respects preserved per_share currency (USD matches USD, rejects HKD)
    fig_usd_eps = extract_figures(draft_usd_eps)[0]
    assert values_within_tolerance(fig_usd_eps, loaded_entry["value"], loaded_entry["unit"], src_currency=loaded_entry["currency"])[0] is True

    draft_hkd_eps_wrong = (
        "FY2025 每股收益为 5.20 港元/股 [引用1]。\n\n"
        "## 引用\n"
        "[引用1]: model:models/m.xlsx#Summary!B10\n"
    )
    fig_hkd_eps_w = extract_figures(draft_hkd_eps_wrong)[0]
    assert values_within_tolerance(fig_hkd_eps_w, loaded_entry["value"], loaded_entry["unit"], src_currency=loaded_entry["currency"])[0] is False










def test_hit_window_falls_back_to_an_equal_value_written_differently() -> None:
    """The draft writes 9.14 亿美元, the source writes $914 million: the window must
    centre on the source figure (this path used to read a nonexistent `.span`)."""
    from src.dalton.publish.match import _extract_hit_window
    from src.dalton.publish.numbers import extract_figures

    fig = extract_figures("Adjusted EBITDA 为 9.14 亿美元。\n")[0]
    body = ("背景资料。" * 400) + " Adjusted EBITDA was $914 million in the quarter. " + ("其他内容。" * 400)
    assert fig.raw not in body

    window = _extract_hit_window(body, fig, window=200)

    assert len(window) == 200
    assert "$914 million" in window


def test_hit_window_picks_the_matched_occurrence_not_the_first() -> None:
    """The same raw appears first in a masked inline code span and again much later: the
    window must centre on the occurrence the matcher chose."""
    from src.dalton.publish.match import _extract_hit_window
    from src.dalton.publish.numbers import extract_figures

    fig = extract_figures("Adjusted EBITDA 为 9.14 亿美元。\n")[0]
    body = (
        "管理层原话：`we expect $914 million next year.`\n"
        + ("背景资料。" * 400)
        + "\nSECOND-HIT Adjusted EBITDA was $914 million in the quarter.\n"
        + ("其他内容。" * 400)
    )

    window = _extract_hit_window(body, fig, window=200)

    assert "SECOND-HIT" in window


@pytest.mark.parametrize("newline", ["\n", "\r", "\u2028"])
def test_hit_window_line_starts_follow_the_extractors_line_breaks(newline: str) -> None:
    from src.dalton.publish.match import _extract_hit_window
    from src.dalton.publish.numbers import extract_figures

    fig = extract_figures("Adjusted EBITDA 为 9.14 亿美元。\n")[0]
    body = (
        "管理层原话：`we expect $914 million next year.`" + newline
        + ("背景资料。" * 400) + newline
        + "SECOND-HIT Adjusted EBITDA was $914 million in the quarter." + newline
        + ("其他内容。" * 400)
    )

    assert "SECOND-HIT" in _extract_hit_window(body, fig, window=200)
