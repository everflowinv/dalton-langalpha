"""Number-check follow-ups (lane 415): one regression per reproduced review item."""

from __future__ import annotations

import asyncio
import io
import threading
import time
from typing import Any
from unittest.mock import create_autospec

import pytest

from src.dalton.llm.assist import AssistResult, assist_json
from src.dalton.publish import audit as audit_mod
from src.dalton.publish import service as publish_svc
from src.dalton.publish.audit import (
    _BARE_BASIS_LABEL_RE,
    _is_qoq_period_pair,
    _resolve_draft_period_and_date,
    _VerifiedDerivedOperand,
    verify_llm_judge_verdict,
)
from src.dalton.publish.match import (
    _resolve_sheet_match,
    read_model_cell,
    retrieve_candidate_sources,
    values_within_tolerance,
)
from src.dalton.publish.numbers import ExtractedFigure, extract_figures, parse_footnotes


def _fig(text: str, value: float) -> ExtractedFigure:
    return next(f for f in extract_figures(text) if abs(f.value - value) < 1e-9)


class _BackendSpec:
    async def adownload_file_bytes(self, path: str) -> bytes | None: ...


@pytest.mark.asyncio
async def test_item1_no_workbook_download_starts_after_deadline() -> None:
    backend = create_autospec(_BackendSpec, instance=True)
    backend.adownload_file_bytes.return_value = b"never-read"
    draft = "## 财务\n\nFY24 收入 100 亿元 [引用1]。\n\n## 引用\n[引用1]: model:model/a.xlsx#IS!C3\n"
    cells = await publish_svc._load_referenced_model_cells(
        backend, draft, deadline=time.monotonic() - 1.0
    )
    backend.adownload_file_bytes.assert_not_called()
    assert cells["model/a.xlsx"]["error"]


@pytest.mark.asyncio
async def test_item1_cancelled_batch_verify_thread_never_writes_shared_verdicts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started, release, finished = threading.Event(), threading.Event(), threading.Event()

    def _slow_verify(batch_items: Any, data: Any, local_map: Any, raw_out: Any) -> Any:
        started.set()
        release.wait(5)
        if raw_out is not None:
            raw_out.setdefault(0, []).append({"id": "late"})
        finished.set()
        return {}

    async def _judge(**_kw: Any) -> AssistResult:
        return AssistResult(ok=True, data={"items": []}, model="m")

    monkeypatch.setattr(audit_mod, "_verify_judge_items", _slow_verify)
    monkeypatch.setattr(audit_mod, "assist_json", create_autospec(assist_json, side_effect=_judge))
    shared: dict[int, list[dict[str, Any]]] = {}
    fig = _fig("FY25 收入 100 亿元。\n", 100)
    task = asyncio.create_task(
        audit_mod._judge_single_batch_call(
            [(0, fig, [])], user_id="u1", audit_model="m", audit_fallbacks=[],
            batch_timeout_s=30.0, _raw_verdicts_out=shared,
        )
    )
    while not started.is_set():
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    release.set()
    await asyncio.to_thread(finished.wait, 5)
    assert shared == {}


@pytest.mark.asyncio
async def test_item1_registered_unreferenced_workbook_not_downloaded_after_deadline() -> None:
    backend = create_autospec(_BackendSpec, instance=True)
    backend.adownload_file_bytes.return_value = b"never-read"
    await publish_svc._load_referenced_model_cells(
        backend, "## 财务\n\nFY24 收入 100 亿元。\n",
        models_doc={"versions": [{"path": "model/peers.xlsx", "recalculated": True}]},
        deadline=time.monotonic() - 1.0,
    )
    backend.adownload_file_bytes.assert_not_called()


def test_round2_audit_algo_version_bumped_so_old_cached_audits_rerun() -> None:
    assert audit_mod.AUDIT_ALGO_VERSION == "audit_v21"


def test_item2_model_period_never_overrides_draft_stated_as_of_date() -> None:
    fig = _fig("截至 2025-12-31，公司存货为 100 亿元。\n", 100)
    assert _resolve_draft_period_and_date(fig, {"period": "2025-09-30"})[1] == "2025-12-31"


def test_item2_announcement_date_without_as_of_cue_keeps_model_period() -> None:
    fig = _fig("公司于 2024-11-02 公告，FY24 收入 1.0 亿元。\n", 1.0)
    assert _resolve_draft_period_and_date(fig, {"period": "2024-12-31"})[1] == "2024-12-31"


def test_item4_explanatory_bracket_after_source_number_does_not_bind_basis() -> None:
    fig = _fig("FY25 Non-GAAP 毛利率 77.8%。\n", 77.8)
    bucket, _ = verify_llm_judge_verdict(
        fig,
        {
            "verdict": "supported", "matched_source_id": "E-1", "quote": "Non-GAAP 毛利率为 77.8%",
            "quote_number_raw": "77.8%", "period": "FY2025",
        },
        [{"source_id": "E-1", "kind": "evidence", "text": "FY25 Non-GAAP 毛利率为 77.8%（GAAP 调节见附注）。"}],
    )
    assert bucket == "verified"


def test_item3_contradicted_estimate_mislabelled_numeric_never_flips_to_verified() -> None:
    fig = _fig("3Q26 收入 8.45 亿元。\n", 8.45)
    bucket, _ = verify_llm_judge_verdict(
        fig,
        {
            "verdict": "contradicted", "conflict_type": "numeric_mismatch", "matched_source_id": "E-1",
            "quote": "3Q26 收入 845.0 百万元。", "quote_number_raw": "845.0 百万元",
            "explanation": "The source figure is an analyst estimate, not reported revenue",
        },
        [{"source_id": "E-1", "kind": "evidence", "text": "3Q26 收入 845.0 百万元。"}],
    )
    assert bucket != "verified"


def test_item4_parenthetical_basis_right_after_source_number_beats_model_field() -> None:
    fig = _fig("FY25 Non-GAAP 毛利率 77.8%。\n", 77.8)
    bucket, _ = verify_llm_judge_verdict(
        fig,
        {
            "verdict": "supported", "matched_source_id": "E-1", "quote": "毛利率为 77.8%",
            "quote_number_raw": "77.8%", "quote_metric_raw": "Non-GAAP 毛利率", "period": "FY2025",
        },
        [{"source_id": "E-1", "kind": "evidence", "text": "FY25 毛利率为 77.8%（GAAP），Non-GAAP 毛利率为 79.1%。"}],
    )
    assert bucket != "verified"


def test_item5_pipeless_markdown_table_is_not_read_as_body_text() -> None:
    fig = _fig("业务 A FY25 营收 100 亿元。\n", 100)
    src = "业务 | FY24 | FY25\n--- | --- | ---\n业务 A | 100 亿元 | 200 亿元\n"
    bucket, _ = verify_llm_judge_verdict(
        fig,
        {
            "verdict": "supported", "matched_source_id": "E-1", "quote": "业务 A | 100 亿元 | 200 亿元",
            "quote_number_raw": "100 亿元", "period": "FY2025",
        },
        [{"source_id": "E-1", "kind": "evidence", "text": src}],
    )
    assert bucket != "verified"


def test_item6_qoq_growth_requires_adjacent_quarter() -> None:
    fig = _fig("3Q26 营收环比增长 10.0%。\n", 10.0)
    src = "3Q26 营收 110 亿元，2Q26 营收 105 亿元，1Q26 营收 100 亿元。"
    bucket, detail = verify_llm_judge_verdict(
        fig,
        {
            "verdict": "supported", "formula": "growth", "quote_number_raw": None,
            "operands": [
                {"source_id": "E-1", "quote": "3Q26 营收 110 亿元", "quote_number_raw": "110 亿元", "period": "3Q26"},
                {"source_id": "E-1", "quote": "1Q26 营收 100 亿元", "quote_number_raw": "100 亿元", "period": "1Q26"},
            ],
        },
        [{"source_id": "E-1", "kind": "evidence", "text": src}],
    )
    assert bucket != "verified"
    assert "相邻季度" in str(detail.get("hint"))


def _qoq_date_verdict(draft: str, base_date: str, base_val: int) -> tuple[str, dict[str, Any]]:
    fig = next(f for f in extract_figures(draft) if f.unit == "pct")
    src = "截至 2026-09-30 存货为 110 亿元。截至 2026-06-30 存货为 105 亿元。截至 2026-03-31 存货为 100 亿元。"
    return verify_llm_judge_verdict(
        fig,
        {
            "verdict": "supported", "formula": "growth", "quote_number_raw": None,
            "operands": [
                {"source_id": "E-1", "quote": "截至 2026-09-30 存货为 110 亿元", "quote_number_raw": "110 亿元"},
                {"source_id": "E-1", "quote": f"截至 {base_date} 存货为 {base_val} 亿元", "quote_number_raw": f"{base_val} 亿元"},
            ],
        },
        [{"source_id": "E-1", "kind": "evidence", "text": src}],
    )


def test_item6_qoq_with_quarter_end_dates_requires_adjacent_quarter() -> None:
    bucket, detail = _qoq_date_verdict("2026-09-30 存货环比增长 10.0%。\n", "2026-03-31", 100)
    assert bucket != "verified"
    assert "相邻季度" in str(detail.get("hint"))
    _bucket_ok, detail_ok = _qoq_date_verdict("2026-09-30 存货环比增长 4.8%。\n", "2026-06-30", 105)
    assert "相邻季度" not in str(detail_ok.get("hint"))


def test_item7_heading_not_used_when_sentence_names_its_subject() -> None:
    filler = "行业宏观背景与附注说明文字。" * 120
    body = (
        "乙公司 FY25 营收为 100 亿元。\n\n" + filler + "\n\n甲公司 FY25 营收为 120 亿元。\n\n" + filler
        + "\n\n## 财务表现与增长趋势\n\n丙公司 FY25 营收为 130 亿元，增长趋势良好。\n"
    )
    fig = extract_figures("## 财务表现与增长趋势\n\n甲公司 FY25 营收 100 亿元 [引用1]。\n\n## 引用\n[引用1]: prov:peer\n")[0]
    cands = retrieve_candidate_sources(fig, provenance_records={"peer": {"body": body, "result_sha256": "s"}}, limit=8)
    combined = "\n".join(c["text"] for c in cands)
    assert "100 亿元" in combined and "120 亿元" in combined
    assert "130 亿元" not in combined


def test_item7_heading_only_subject_sends_that_subjects_paragraph() -> None:
    filler = "行业宏观背景与附注说明文字。" * 120
    body = (
        "## Alphabet\n\nFY25 营收为 100 亿元。\n\n" + filler
        + "\n\n## Beta\n\nFY25 营收为 150 亿元。\n\n" + filler
        + "\n\n## Meta\n\nFY25 营收为 200 亿元。\n"
    )
    fig = extract_figures("## Meta\n\nFY25 营收 100 亿元 [引用1]。\n\n## 引用\n[引用1]: prov:peer\n")[0]
    cands = retrieve_candidate_sources(fig, provenance_records={"peer": {"body": body, "result_sha256": "s"}}, limit=8)
    combined = "\n".join(c["text"] for c in cands)
    assert "200 亿元" in combined and "## Meta" in combined


def test_item8_sheet_name_with_spaced_hyphen_is_kept_whole() -> None:
    draft = "## 财务\n\nFY24 收入 100 亿元 [引用1]。\n\n## 引用\n[引用1]: model:model/r.xlsx#2024 年报 - 调整版\n"
    assert parse_footnotes(draft)["引用1"] == "model:model/r.xlsx#2024 年报 - 调整版"
    sheets = [("2024 年报", "s1"), ("2024 年报 - 调整版", "s2")]
    assert _resolve_sheet_match("2024 年报 - 调整版", sheets, drop_commentary=True) == ("2024 年报 - 调整版", "s2")
    # Sheet-only fallback keeps the longest sheet name that exists
    assert _resolve_sheet_match("2024 年报 - 调整版 - 摘录", sheets, drop_commentary=True) == ("2024 年报 - 调整版", "s2")


def test_item8_cell_reference_needs_the_full_sheet_name() -> None:
    xlsx = _xlsx_with_sheet("2024 年报")
    val, _unit, err = read_model_cell(xlsx, "2024 年报 - 调整版", "B2")
    assert val is None and err and "没有工作表" in err
    assert read_model_cell(xlsx, "2024 年报", "B2")[0] == 100


def test_item9_percentage_tolerance_rejects_value_that_rounds_differently() -> None:
    fig = _fig("费率 0.01%。\n", 0.01)
    assert values_within_tolerance(fig, 0.0150004, "pct")[0] is False
    assert values_within_tolerance(fig, 0.0149, "pct")[0] is True


def test_item9_half_up_boundary_with_float_error_still_passes() -> None:
    fig = _fig("现金 12,345,678.0 元。\n", 12345678.0)
    assert values_within_tolerance(fig, 12345677.95, "CNY", src_currency="CNY")[0] is True
    assert values_within_tolerance(fig, 12345677.94999, "CNY", src_currency="CNY")[0] is False
    assert values_within_tolerance(_fig("费率 0.01%。\n", 0.01), 0.0150004, "pct")[0] is False


def test_item5_pipeless_table_with_two_dash_separator() -> None:
    fig = _fig("业务 A FY25 营收 100 亿元。\n", 100)
    src = "业务 | FY24 | FY25\n-- | -- | --\n业务 A | 100 亿元 | 200 亿元\n"
    bucket, _ = verify_llm_judge_verdict(
        fig,
        {
            "verdict": "supported", "matched_source_id": "E-1", "quote": "业务 A | 100 亿元 | 200 亿元",
            "quote_number_raw": "100 亿元", "period": "FY2025",
        },
        [{"source_id": "E-1", "kind": "evidence", "text": src}],
    )
    assert bucket != "verified"


def _xlsx_with_sheet(sheet: str) -> bytes:
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = sheet
    ws["A2"], ws["B1"], ws["B2"] = "收入", "FY24", 100
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _op(period: str, as_of: str) -> _VerifiedDerivedOperand:
    return _VerifiedDerivedOperand(
        figure=_fig("100 亿元。\n", 100), source_id="E-1", period=period, as_of_date=as_of, basis="", table_unaligned=False
    )


def test_round3_qoq_labels_decide_and_label_against_date_skips() -> None:
    # Both labelled: labels decide even when the model's labels contradict the dates (accepted)
    assert _is_qoq_period_pair(_op("3Q26", "2026-09-30"), _op("2Q26", "2026-03-31")) is True
    # September fiscal year: 1Q26 as of 2025-12-31 against a prior period known only as of 2025-09-30
    assert _is_qoq_period_pair(_op("1Q26", "2025-12-31"), _op("", "2025-09-30")) is None
    assert _is_qoq_period_pair(_op("3Q26", ""), _op("1Q26", "")) is False
    assert _is_qoq_period_pair(_op("", "2026-09-30"), _op("", "2026-06-30")) is True


def test_round3_as_of_date_is_the_cued_date_not_the_nearest() -> None:
    fig = _fig("截至 2024-12-31 的存货在 2025-02-20 公告中披露为 100 亿元。\n", 100)
    assert _resolve_draft_period_and_date(fig, {"period": "2024-06-30"})[1] == "2024-12-31"
    fig_par = _fig("存货 100 亿元（2025-02-20 公告）。\n", 100)
    assert _resolve_draft_period_and_date(fig_par, {"period": "2024-12-31"})[1] == "2024-12-31"


def test_round3_basis_word_is_not_a_subject_heading_still_recalls() -> None:
    filler = "行业宏观背景与附注说明文字。" * 120
    body = (
        "## 乙公司\n\nFY25 GAAP 毛利率为 77.8%。\n\n" + filler
        + "\n\n## 丙公司\n\nFY25 GAAP 毛利率为 80.0%。\n\n" + filler
        + "\n\n## 甲公司\n\nFY25 GAAP 毛利率为 70.1%。\n"
    )
    fig = extract_figures("## 甲公司\n\nFY25 GAAP 毛利率 77.8% [引用1]。\n\n## 引用\n[引用1]: prov:peer\n")[0]
    cands = retrieve_candidate_sources(fig, provenance_records={"peer": {"body": body, "result_sha256": "s"}}, limit=8)
    assert "70.1%" in "\n".join(c["text"] for c in cands)


def test_round3_adjusted_is_not_a_bare_basis_label() -> None:
    assert _BARE_BASIS_LABEL_RE.match("经调整") is None
    assert _BARE_BASIS_LABEL_RE.match("Non-GAAP") is not None


def test_round3_empty_pipe_row_is_not_a_table_separator() -> None:
    fig = _fig("FY25 营收 100 亿元。\n", 100)
    src = "财务说明 | FY25 营收为 100 亿元。\n||\n"
    bucket, _ = verify_llm_judge_verdict(
        fig,
        {
            "verdict": "supported", "matched_source_id": "E-1", "quote": "FY25 营收为 100 亿元",
            "quote_number_raw": "100 亿元", "period": "FY2025",
        },
        [{"source_id": "E-1", "kind": "evidence", "text": src}],
    )
    assert bucket == "verified"


def test_round4_cued_date_only_binds_within_the_numbers_sentence() -> None:
    two = "截至 2025-03-31，应收账款 90 亿元。2024-12-31 期末存货 100 亿元。\n"
    assert _resolve_draft_period_and_date(_fig(two, 100), {})[1] == "2024-12-31"
    assert _resolve_draft_period_and_date(_fig(two, 90), {})[1] == "2025-03-31"
    en = "As of 2025-03-31, receivables were USD 90 million. On 2024-12-31, inventory was USD 100 million.\n"
    assert _resolve_draft_period_and_date(_fig(en, 100), {})[1] == "2024-12-31"
    one = "2024-12-31 存货为 100 亿元，截至 2025-06-30 现金为 50 亿元。\n"
    assert _resolve_draft_period_and_date(_fig(one, 100), {})[1] == "2024-12-31"
    assert _resolve_draft_period_and_date(_fig(one, 50), {})[1] == "2025-06-30"


def test_round4_qoq_labels_win_over_announcement_date() -> None:
    # `3Q26 营收 110 亿元（2026-12-31 公告）` vs `1Q26`: labels decide, non-adjacent
    assert _is_qoq_period_pair(_op("3Q26", "2026-12-31"), _op("1Q26", "")) is False


def test_round5_trailing_as_of_after_comma_binds_to_the_number() -> None:
    fig = _fig("Inventory was USD 100 million, as of 2025-12-31.\n", 100)
    bucket, _ = verify_llm_judge_verdict(
        fig,
        {
            "verdict": "supported", "matched_source_id": "E-1", "quote": "As of 2025-09-30, inventory was USD 100 million.",
            "quote_number_raw": "USD 100 million", "period": "2025-09-30",
        },
        [{"source_id": "E-1", "kind": "evidence", "text": "As of 2025-09-30, inventory was USD 100 million."}],
    )
    assert bucket != "verified"


def test_round5_table_cell_date_scan_uses_the_numbers_own_cell() -> None:
    draft = (
        "| 项目 | 统计范围 | 金额 |\n|---|---|---|\n"
        "| 存货 | 数据覆盖境内外全部门店，并已抵销集团内部交易。金额按人民币列示。 | 截至 2025-12-31 存货为 100 亿元。 |\n"
    )
    fig = _fig(draft, 100)
    bucket, _ = verify_llm_judge_verdict(
        fig,
        {
            "verdict": "supported", "matched_source_id": "E-1", "quote": "截至 2025-09-30 存货为 100 亿元",
            "quote_number_raw": "100 亿元", "period": "2025-09-30",
        },
        [{"source_id": "E-1", "kind": "evidence", "text": "截至 2025-09-30 存货为 100 亿元。"}],
    )
    assert bucket != "verified"


@pytest.mark.parametrize("marker", ["[引用1]", "[^1]"])
def test_round6_citation_marker_does_not_block_trailing_as_of_date(marker: str) -> None:
    en = f"Inventory was USD 100 million, as of 2025-12-31 {marker}.\n"
    zh = f"存货为 100 亿元 {marker}，截至 2025-12-31。\n"
    for draft in (en, zh):
        assert _resolve_draft_period_and_date(_fig(draft, 100), {"period": "2025-09-30"})[1] == "2025-12-31", draft


def test_round6_table_date_scan_uses_the_figures_recorded_cell() -> None:
    draft = (
        "| 项目 | 9月 | 12月 |\n|---|---|---|\n"
        "| 存货 | 截至 2025-09-30 为 100 亿元 | 截至 2025-12-31 为 100 亿元 |\n"
    )
    second = next(f for f in extract_figures(draft) if f.location.get("col") == "12月")
    assert _resolve_draft_period_and_date(second, {"period": "2025-09-30"})[1] == "2025-12-31"
    bucket, _ = verify_llm_judge_verdict(
        second,
        {
            "verdict": "supported", "matched_source_id": "E-1", "quote": "截至 2025-09-30 存货为 100 亿元",
            "quote_number_raw": "100 亿元", "period": "2025-09-30",
        },
        [{"source_id": "E-1", "kind": "evidence", "text": "截至 2025-09-30 存货为 100 亿元。"}],
    )
    assert bucket != "verified"


def test_round6_fallback_date_stays_in_the_numbers_sentence() -> None:
    draft = (
        "As of 2025-09-30, receivables were USD 90 million. "
        "Inventory was USD 100 million on 2025-12-31 [引用1].\n"
    )
    assert _resolve_draft_period_and_date(_fig(draft, 100), {"period": None})[1] == "2025-12-31"
    for variant in (
        "As of 2025-09-30, receivables were USD 90 million. $100 million in inventory was reported on 2025-12-31.\n",
        "As of 2025-09-30, receivables were USD 90 million. **Inventory** was USD 100 million on 2025-12-31.\n",
    ):
        assert _resolve_draft_period_and_date(_fig(variant, 100), {"period": None})[1] == "2025-12-31", variant


@pytest.mark.parametrize(
    "draft",
    [
        "On 2025-12-31, U.S. inventory was USD 100 million.\n",
        "On 2025-12-31, Apple Inc. reported inventory of USD 100 million.\n",
    ],
)
def test_round7_abbreviation_dot_does_not_end_the_sentence(draft: str) -> None:
    fig = _fig(draft, 100)
    assert _resolve_draft_period_and_date(fig, {"period": None})[1] == "2025-12-31"
    bucket, _ = verify_llm_judge_verdict(
        fig,
        {
            "verdict": "supported", "matched_source_id": "E-1", "quote": "As of 2025-09-30, inventory was USD 100 million.",
            "quote_number_raw": "USD 100 million", "period": None,
        },
        [{"source_id": "E-1", "kind": "evidence", "text": "As of 2025-09-30, inventory was USD 100 million."}],
    )
    assert bucket != "verified"
