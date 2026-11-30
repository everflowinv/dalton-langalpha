"""Unit tests for Feishu Schema 2.0 card pre-submission validation and rejection alerts."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import pytest

from src.dalton.database import automation_reports as reports
from src.dalton.database.data_task_notifications import (
    authorize_data_task_notification_plan,
    reconcile_single_data_task_delivery_row,
)
from src.dalton.notify import card_validate as cv
from src.dalton.notify import dispatch as notify_dispatch
from src.dalton.notify.card_validate import (
    FEISHU_CARD_MAX_BYTES,
    FEISHU_CARD_MAX_ELEMENTS,
    format_feishu_rejection_reason,
    format_validation_errors_summary,
    parse_feishu_rejection_error,
    validate_feishu_card,
    validate_feishu_cards,
)
from src.dalton.notify.channel_transport import post_data_task_gateway_notify

_FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


def _spcx_bad_hr_card() -> dict[str, Any]:
    """Reproduce the 2026-11-29 spcx-tracker 200621 card where body.elements[8] is hr with content."""
    return {
        "schema": "2.0",
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {
            "title": {"tag": "plain_text", "content": "🚀 SPCX 跟踪｜11-29"},
            "template": "indigo",
        },
        "body": {
            "direction": "vertical",
            "vertical_spacing": "8px",
            "elements": [
                {"tag": "markdown", "content": "**判断**\n\n跟踪要点 1"},
                {"tag": "hr"},
                {"tag": "markdown", "content": "**新信息**\n\n要点 2"},
                {"tag": "hr"},
                {"tag": "markdown", "content": "**估值与发射节奏**\n\n要点 3"},
                {"tag": "hr"},
                {"tag": "markdown", "content": "**催化剂**\n\n要点 4"},
                {"tag": "hr"},
                {"tag": "hr", "content": "来源与备注"},
                {"tag": "markdown", "text_size": "notation", "content": "来源：公开资料"},
            ],
        },
    }


def test_catches_spcx_hr_with_content_and_returns_actionable_chinese_message() -> None:
    errors = validate_feishu_cards([_spcx_bad_hr_card()])
    assert len(errors) == 1
    err = errors[0]
    assert err.card_index == 1
    assert err.path == "body.elements[8]"
    assert err.tag == "hr"
    assert err.issue == "unknown_property"
    assert err.property == "content"
    assert "第 1 张卡 body.elements[8]（hr 分割线）不支持 content 属性" in err.message
    assert "markdown" in err.message

    summary = format_validation_errors_summary(errors)
    assert "body.elements[8]" in summary
    assert "改好后用同一个 report_run_id 再提交。" in summary


def test_valid_real_and_full_featured_report_cards_produce_zero_errors() -> None:
    msft_card = json.loads(
        (_FIXTURES_DIR / "msft_tracker_card.json").read_text(encoding="utf-8")
    )
    assert validate_feishu_cards([msft_card]) == []

    rich_card: dict[str, Any] = {
        "schema": "2.0",
        "config": {"wide_screen_mode": True, "update_multi": True, "width_mode": "fill"},
        "header": {
            "title": {"tag": "plain_text", "content": "综合跟踪报告"},
            "subtitle": {"tag": "plain_text", "content": "覆盖全部常用标签"},
            "template": "blue",
            "text_tag_list": [
                {
                    "tag": "text_tag",
                    "text": {"tag": "plain_text", "content": "周报"},
                    "color": "indigo",
                }
            ],
        },
        "body": {
            "direction": "vertical",
            "vertical_spacing": "8px",
            "elements": [
                {"tag": "markdown", "content": "**核心结论**\n正常内容", "text_size": "normal"},
                {"tag": "hr", "margin": "8px 0px"},
                {
                    "tag": "div",
                    "text": {"tag": "lark_md", "content": "文本块内容"},
                    "fields": [
                        {
                            "is_short": True,
                            "text": {"tag": "plain_text", "content": "左栏指标"},
                        }
                    ],
                },
                {
                    "tag": "column_set",
                    "flex_mode": "none",
                    "background_style": "default",
                    "columns": [
                        {
                            "tag": "column",
                            "width": "weighted",
                            "weight": 1,
                            "elements": [
                                {"tag": "markdown", "content": "列 1 内容"},
                            ],
                        },
                        {
                            "tag": "column",
                            "width": "weighted",
                            "weight": 1,
                            "elements": [
                                {"tag": "markdown", "content": "列 2 内容"},
                            ],
                        },
                    ],
                },
                {
                    "tag": "img",
                    "img_key": "img_v3_0001",
                    "alt": {"tag": "plain_text", "content": "走势图"},
                    "mode": "fit_horizontal",
                    "preview": True,
                },
                {
                    "tag": "note",
                    "elements": [
                        {"tag": "plain_text", "content": "备注说明"},
                        {"tag": "lark_md", "content": "**补充**"},
                    ],
                },
                {
                    "tag": "action",
                    "actions": [
                        {
                            "tag": "button",
                            "text": {"tag": "plain_text", "content": "查看详情"},
                            "type": "primary",
                            "behaviors": [
                                {"type": "open_url", "default_url": "https://example.com/report"}
                            ],
                        }
                    ],
                },
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": "独立按钮"},
                    "type": "default",
                    "url": "https://example.com/open",
                },
                {
                    "tag": "table",
                    "page_size": 5,
                    "columns": [
                        {"name": "ticker", "display_name": "标的", "data_type": "text"},
                        {"name": "chg", "display_name": "涨跌幅", "data_type": "text"},
                    ],
                    "rows": [{"ticker": "MSFT", "chg": "+2.1%"}],
                },
                {
                    "tag": "chart",
                    "aspect_ratio": "16:9",
                    "chart_spec": {"type": "bar", "data": {"values": []}},
                },
                {
                    "tag": "collapsible_panel",
                    "expanded": False,
                    "header": {
                        "title": {"tag": "markdown", "content": "**展开查看长尾数据**"},
                        "icon": {
                            "tag": "standard_icon",
                            "token": "down-small-ccm_outlined",
                            "size": "12px 12px",
                        },
                    },
                    "border": {"color": "grey", "corner_radius": "6px"},
                    "elements": [{"tag": "markdown", "content": "明细内容"}],
                },
            ],
        },
    }
    assert validate_feishu_cards([rich_card]) == []


def test_issues_fixed_by_normalization_are_not_reported() -> None:
    # 11-27 ant-tracker (missing tag on text_tag_list, string header title/subtitle)
    # + 11-26 x-accounts-daily (body elements with tag="text"/"plain_text"/"lark_md")
    cards = [
        {
            "schema": "2.0",
            "header": {
                "title": "ANT 多空跟踪",
                "subtitle": "字符串副标题",
                "template": "blue",
                "text_tag_list": [
                    {
                        "text": {"tag": "plain_text", "content": "ANT"},
                        "color": "purple",
                    },
                    "字符串标签",
                ],
            },
            "body": {
                "elements": [
                    {"tag": "text", "content": "今日要点"},
                    {"tag": "plain_text", "content": "纯文本段"},
                    {"tag": "lark_md", "content": "**旧版 Markdown**"},
                    {
                        "tag": "column_set",
                        "columns": [
                            {
                                "tag": "column",
                                "elements": [{"tag": "text", "content": "分栏内文本"}],
                            }
                        ],
                    },
                ]
            },
        }
    ]
    assert validate_feishu_cards(cards) == []
    # Also supports single-wrapped nested list matching card_normalize
    assert validate_feishu_cards([cards]) == []


def test_catches_missing_required_disallowed_children_and_invalid_properties() -> None:
    card = {
        "schema": "1.0",
        "header": {"template": "blue"},
        "body": {
            "elements": [
                {"tag": "markdown", "text": "写错属性名"},
                {"tag": "div", "content": "div 不能直接写 content"},
                {"tag": "img", "url": "https://example.com/a.png"},
                {"tag": "column", "elements": [{"tag": "markdown", "content": "孤立列"}]},
                {"tag": "heading", "content": "不存在的标签"},
                {
                    "tag": "column_set",
                    "columns": [{"tag": "markdown", "content": "不能直接放 markdown"}],
                },
                {"tag": "table", "columns": []},
                {"tag": "chart"},
            ]
        },
    }
    errors = validate_feishu_card(card, card_index=2)
    by_path_issue = {(e.path, e.issue, e.property) for e in errors}
    assert ("schema", "invalid_schema", "schema") in by_path_issue
    assert ("header", "missing_required", "title") in by_path_issue
    assert ("body.elements[0]", "unknown_property", "text") in by_path_issue
    assert ("body.elements[0]", "missing_required", "content") in by_path_issue
    assert ("body.elements[1]", "unknown_property", "content") in by_path_issue
    assert ("body.elements[2]", "unknown_property", "url") in by_path_issue
    assert ("body.elements[2]", "missing_required", "img_key") in by_path_issue
    assert ("body.elements[3]", "disallowed_child", "tag") in by_path_issue
    assert ("body.elements[4]", "disallowed_child", "tag") in by_path_issue
    assert ("body.elements[5].columns[0]", "disallowed_child", "tag") in by_path_issue
    assert ("body.elements[6]", "missing_required", "rows") in by_path_issue
    assert ("body.elements[7]", "missing_required", "chart_spec") in by_path_issue
    assert all(e.card_index == 2 for e in errors)


def test_enforces_card_byte_size_and_element_count_ceilings() -> None:
    oversized_card = {
        "schema": "2.0",
        "body": {
            "elements": [
                {"tag": "markdown", "content": "A" * (FEISHU_CARD_MAX_BYTES + 256)}
            ]
        },
    }
    byte_errors = validate_feishu_cards([oversized_card])
    assert len(byte_errors) == 1
    assert byte_errors[0].issue == "card_too_large"
    assert str(FEISHU_CARD_MAX_BYTES) in byte_errors[0].message

    exact_limit_elements = {
        "schema": "2.0",
        "body": {"elements": [{"tag": "hr"} for _ in range(FEISHU_CARD_MAX_ELEMENTS)]},
    }
    assert validate_feishu_cards([exact_limit_elements]) == []

    too_many_elements = {
        "schema": "2.0",
        "body": {"elements": [{"tag": "hr"} for _ in range(FEISHU_CARD_MAX_ELEMENTS + 1)]},
    }
    count_errors = validate_feishu_cards([too_many_elements])
    assert len(count_errors) == 1
    assert count_errors[0].issue == "too_many_elements"
    assert str(FEISHU_CARD_MAX_ELEMENTS) in count_errors[0].message


def test_parse_feishu_rejection_error_extracts_code_path_tag_and_property() -> None:
    raw = (
        "Feishu message send failed (code=200621): "
        "unknown property, property: content, path: ROOT -> body -> elements -> [8](tag: hr)"
    )
    detail = parse_feishu_rejection_error(raw)
    assert detail.feishu_code == "200621"
    assert detail.element_path == "body.elements[8]"
    assert detail.tag == "hr"
    assert detail.property_name == "content"
    formatted = format_feishu_rejection_reason(raw)
    assert "飞书错误码=200621" in formatted
    assert "路径=body.elements[8](tag=hr)" in formatted
    assert "属性=content" in formatted

    json_raw = json.dumps(
        {
            "feishu_code": 200621,
            "feishu_msg": "unknown property, property: content, path: ROOT -> body -> elements -> [8](tag: hr)",
        }
    )
    detail_json = parse_feishu_rejection_error(json_raw)
    assert detail_json.feishu_code == "200621"
    assert detail_json.element_path == "body.elements[8]"
    assert detail_json.tag == "hr"
    assert detail_json.property_name == "content"

    # Unparseable text falls back to attaching the raw message
    raw_unknown = "upstream card renderer returned unexpected 500 error"
    detail_unknown = parse_feishu_rejection_error(raw_unknown)
    assert detail_unknown.has_parsed_fields is False
    assert format_feishu_rejection_reason(raw_unknown) == f"飞书返回: {raw_unknown}"


def test_failure_alert_text_includes_parsed_feishu_error_and_raw_fallback() -> None:
    text = reports.failure_alert_text(
        profile="spcx-tracker",
        report_run_id="spcx-2026-11-29",
        terminal_rows=[
            {
                "target": "feishu:chat:oc_a",
                "error_code": "unavailable",
                "attempt_count": 3,
                "error_message": (
                    "Feishu message send failed: code: 200621, "
                    "unknown property, property: content, path: ROOT -> body -> elements -> [8](tag: hr)"
                ),
            },
            {
                "target": "feishu:chat:oc_b",
                "error_code": "unavailable",
                "attempt_count": 3,
                "error_message": "mystery gateway rejection without path",
            },
            {
                "target": "feishu:chat:oc_c",
                "error_code": "http_502",
                "attempt_count": 3,
            },
        ],
    )
    lines = text.splitlines()
    assert lines[0] == "profile: spcx-tracker"
    assert lines[1] == "report_run_id: spcx-2026-11-29"
    assert lines[3] == (
        "- feishu:chat:oc_a: unavailable attempt 3 "
        "(飞书错误码=200621, 路径=body.elements[8](tag=hr), 属性=content)"
    )
    assert lines[4] == (
        "- feishu:chat:oc_b: unavailable attempt 3 "
        "(飞书返回: mystery gateway rejection without path)"
    )
    assert lines[5] == "- feishu:chat:oc_c: http_502 attempt 3"


@pytest.mark.asyncio
async def test_dispatch_logs_structured_record_when_feishu_rejects_card(
    caplog: pytest.LogCaptureFixture,
) -> None:
    exec_id = "11111111-1111-4111-8111-111111111111"
    row = {
        "delivery_id": "22222222-2222-4222-8222-222222222222",
        "execution_id": exec_id,
        "automation_id": "33333333-3333-4333-8333-333333333333",
        "user_id": "user-1",
        "channel": "feishu",
        "target": "feishu:chat:oc_spcx",
        "status": "pending",
        "error_code": None,
        "attempt_count": 0,
        "payload_json": {
            "source": "automation_report",
            "profile": "spcx-tracker",
            "report_run_id": "spcx-2026-11-29",
            "content_kind": "cards",
            "target_snapshot": ["feishu:chat:oc_spcx"],
        },
    }
    load_fn = create_autospec(
        reports.load_execution_report_rows,
        return_value=[row],
    )
    auth_fn = create_autospec(
        authorize_data_task_notification_plan,
        return_value={"authorized": True, "items": []},
    )
    claim_fn = create_autospec(
        notify_dispatch.claim_saved_report_delivery,
        return_value=(True, 1),
    )
    mark_fn = create_autospec(notify_dispatch.mark_target_delivery, return_value=True)
    reconcile_fn = create_autospec(
        reconcile_single_data_task_delivery_row,
        return_value=False,
    )
    notify_fn = create_autospec(
        post_data_task_gateway_notify,
        return_value={
            "ok": False,
            "status": "failed",
            "error_code": "unavailable",
            "error_message": (
                "Feishu message send failed: code=200621, "
                "unknown property, property: content, path: ROOT -> body -> elements -> [8](tag: hr)"
            ),
            "results": [
                {
                    "target": "feishu:chat:oc_spcx",
                    "ok": False,
                    "status": "failed",
                    "error_code": "unavailable",
                    "error_message": (
                        "Feishu message send failed: code=200621, "
                        "unknown property, property: content, path: ROOT -> body -> elements -> [8](tag: hr)"
                    ),
                }
            ],
        },
    )

    with caplog.at_level(logging.WARNING, logger=cv.__name__):
        await notify_dispatch.dispatch_automation_report(
            exec_id,
            load_rows_fn=load_fn,
            authorize_fn=auth_fn,
            claim_fn=claim_fn,
            mark_fn=mark_fn,
            reconcile_row_fn=reconcile_fn,
            notify_fn=notify_fn,
            create_failure_alert=False,
        )

    rejection_records = [
        rec for rec in caplog.records if getattr(rec, "event", None) == "feishu_card_rejected"
    ]
    assert len(rejection_records) == 1
    rec = rejection_records[0]
    assert getattr(rec, "profile") == "spcx-tracker"
    assert getattr(rec, "feishu_code") == "200621"
    assert getattr(rec, "path") == "body.elements[8]"
    assert getattr(rec, "tag") == "hr"
    assert getattr(rec, "property") == "content"


@pytest.mark.asyncio
async def test_enrich_terminal_rows_reads_persisted_channel_error_message() -> None:
    exec_id = "11111111-1111-4111-8111-111111111111"
    feishu_err = (
        "Feishu message send failed: code=200621, "
        "unknown property, property: content, path: ROOT -> body -> elements -> [8](tag: hr)"
    )

    class _FakeCursor:
        def __init__(self) -> None:
            self.queries: list[tuple[str, tuple[Any, ...]]] = []

        async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
            self.queries.append((sql, params))

        async def fetchone(self) -> dict[str, Any]:
            return {"error_message": feishu_err}

    cur = _FakeCursor()
    rows = [
        {
            "execution_id": exec_id,
            "channel": "feishu",
            "target": "feishu:chat:oc_spcx",
            "error_code": "unavailable",
            "attempt_count": 3,
            "payload_json": {
                "profile": "spcx-tracker",
                "reconcile_delivery_keys": [f"data_task:{exec_id}:feishu:oc_spcx:item:0"],
            },
        }
    ]
    enriched = await reports._enrich_terminal_rows_with_channel_errors(cur, rows)
    assert len(cur.queries) == 1
    assert "dalton_channel_deliveries" in cur.queries[0][0]
    assert enriched[0]["error_message"] == feishu_err

    alert = reports.build_failure_alert_payload(
        report_payload={
            "profile": "spcx-tracker",
            "report_run_id": "spcx-2026-11-29",
            "content_sha256": "deadbeef",
            "owner_user_id": "user-1",
            "automation_id": "22222222-2222-4222-8222-222222222222",
        },
        execution_id=exec_id,
        terminal_rows=enriched,
        failure_targets=["discord:user:424242424242424242"],
    )
    assert "飞书错误码=200621" in alert["failure_text"]
    assert "路径=body.elements[8](tag=hr)" in alert["failure_text"]
    assert "属性=content" in alert["failure_text"]
