"""Unit tests for Feishu Schema 2.0 card pre-submission validation and rejection alerts."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import httpx
import psycopg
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
from src.dalton.notify.channel_transport import (
    dispatch_data_task_target_via_gateway,
    post_data_task_gateway_notify,
)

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


def _rich_valid_report_card() -> dict[str, Any]:
    """Full-featured valid Schema 2.0 report card covering commonly used tags."""
    return {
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


def _real_valid_card_samples() -> list[dict[str, Any]]:
    msft_card = json.loads(
        (_FIXTURES_DIR / "msft_tracker_card.json").read_text(encoding="utf-8")
    )
    feishu_i18n_and_v2_card: dict[str, Any] = {
        "schema": "2.0",
        "header": {
            "title": {
                "tag": "plain_text",
                "element_id": "hdr_title_1",
                "i18n_content": {"zh_cn": "多语言报告", "en_us": "Multilingual Report"},
            },
            "template": "blue",
        },
        "body": {
            "elements": [
                {
                    "tag": "div",
                    "width": "fill",
                    "text": {
                        "tag": "plain_text",
                        "element_id": "div_txt_1",
                        "content": "带 width 与 element_id 的文本块",
                    },
                },
                {
                    "tag": "markdown",
                    "i18n_content": {"zh_cn": "**中文正文**", "en_us": "**English body**"},
                },
                {
                    "tag": "img",
                    "i18n_img_key": {"zh_cn": "img_v3_zh", "en_us": "img_v3_en"},
                    "alt": {"tag": "plain_text", "content": "图表"},
                },
                {
                    "tag": "div",
                    "text": {
                        "tag": "lark_md",
                        "element_id": "div_md_1",
                        "i18n_content": {"zh_cn": "旧版多语言文本", "en_us": "Legacy i18n"},
                    },
                },
            ]
        },
    }
    return [msft_card, _rich_valid_report_card(), feishu_i18n_and_v2_card]


def test_catches_spcx_hr_with_content_and_returns_actionable_chinese_message() -> None:
    errors = validate_feishu_cards([_spcx_bad_hr_card()])
    assert len(errors) == 1
    err = errors[0]
    assert err.card_index == 1
    assert err.path == "body.elements[8]"
    assert err.tag == "hr"
    assert err.issue == "disallowed_property"
    assert err.property == "content"
    assert "第 1 张卡片 body.elements[8]（hr 分割线）不支持 content 属性" in err.message
    assert "markdown" in err.message

    summary = format_validation_errors_summary(errors)
    assert "body.elements[8]" in summary
    assert "改好后用同一个 report_run_id 再提交。" in summary


def test_valid_real_and_full_featured_report_cards_produce_zero_errors() -> None:
    for sample in _real_valid_card_samples():
        assert validate_feishu_cards([sample]) == []


def test_valid_feishu_schema2_unlisted_and_i18n_properties_are_not_blocked() -> None:
    """Regressions from Codex/Grok review: valid Schema 2.0 & i18n properties pass."""
    card = {
        "schema": "2.0",
        "custom_future_root_flag": True,
        "header": {
            "title": {
                "tag": "plain_text",
                "element_id": "title_el_1",
                "content": "标题",
            },
            "future_header_opt": "ok",
        },
        "body": {
            "future_body_opt": "ok",
            "elements": [
                {
                    "tag": "div",
                    "width": "fill",
                    "text": {
                        "tag": "plain_text",
                        "element_id": "txt_1",
                        "content": "div 带 width 与 plain_text.element_id",
                    },
                },
                {
                    "tag": "markdown",
                    "i18n_content": {"zh_cn": "多语言 Markdown", "en_us": "i18n md"},
                    "future_md_opt": 1,
                },
                {
                    "tag": "img",
                    "i18n_img_key": {"zh_cn": "img_v3_cn", "en_us": "img_v3_en"},
                },
                {
                    "tag": "note",
                    "elements": [
                        {"tag": "lark_md", "i18n_content": {"zh_cn": "备注"}},
                    ],
                },
                {
                    "tag": "collapsible_panel",
                    "header": {
                        "title": {"tag": "markdown", "content": "折叠标题"},
                        "future_panel_header_opt": True,
                    },
                    "elements": [{"tag": "markdown", "content": "正文"}],
                },
            ],
        },
    }
    assert validate_feishu_cards([card]) == []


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


def test_catches_missing_required_disallowed_properties_and_disallowed_children() -> None:
    card = {
        "schema": "1.0",
        "header": {
            "template": "blue",
            "text_tag_list": [{"tag": "badge", "text": {"tag": "plain_text", "content": "x"}}],
        },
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
    assert ("header.text_tag_list[0]", "disallowed_child", "tag") in by_path_issue
    assert ("body.elements[0]", "disallowed_property", "text") in by_path_issue
    assert ("body.elements[0]", "missing_required", "content") in by_path_issue
    assert ("body.elements[1]", "disallowed_property", "content") in by_path_issue
    assert ("body.elements[2]", "disallowed_property", "url") in by_path_issue
    assert ("body.elements[2]", "missing_required", "i18n_img_key") in by_path_issue
    assert ("body.elements[3]", "disallowed_child", "tag") in by_path_issue
    assert ("body.elements[4]", "disallowed_child", "tag") in by_path_issue
    assert ("body.elements[5].columns[0]", "disallowed_child", "tag") in by_path_issue
    assert ("body.elements[6]", "missing_required", "rows") in by_path_issue
    assert ("body.elements[7]", "missing_required", "chart_spec") in by_path_issue
    assert all(e.card_index == 2 for e in errors)


def test_blocks_documented_forbidden_container_nesting() -> None:
    table_el = {"tag": "table", "columns": [], "rows": []}
    form_el = {"tag": "form", "name": "f1", "elements": [{"tag": "markdown", "content": "a"}]}
    panel_el = {"tag": "collapsible_panel", "elements": [{"tag": "markdown", "content": "b"}]}
    ic_el = {"tag": "interactive_container", "elements": [{"tag": "markdown", "content": "c"}]}

    card = {
        "schema": "2.0",
        "body": {
            "elements": [
                {
                    "tag": "column_set",
                    "columns": [
                        {"tag": "column", "elements": [table_el, form_el]},
                    ],
                },
                {
                    "tag": "collapsible_panel",
                    "elements": [table_el, form_el, panel_el],
                },
                {
                    "tag": "interactive_container",
                    "elements": [table_el, form_el, panel_el, ic_el],
                },
                {
                    "tag": "form",
                    "name": "outer_form",
                    "elements": [table_el, form_el, panel_el, ic_el],
                },
            ]
        },
    }
    errors = validate_feishu_cards([card])
    paths = {(e.path, e.tag, e.issue) for e in errors}
    assert paths == {
        ("body.elements[0].columns[0].elements[0]", "table", "disallowed_child"),
        ("body.elements[0].columns[0].elements[1]", "form", "disallowed_child"),
        ("body.elements[1].elements[0]", "table", "disallowed_child"),
        ("body.elements[1].elements[1]", "form", "disallowed_child"),
        ("body.elements[2].elements[0]", "table", "disallowed_child"),
        ("body.elements[2].elements[1]", "form", "disallowed_child"),
        ("body.elements[3].elements[0]", "table", "disallowed_child"),
        ("body.elements[3].elements[1]", "form", "disallowed_child"),
    }


def test_allows_interactive_container_and_panel_nesting_outside_table_and_form() -> None:
    card = {
        "schema": "2.0",
        "body": {
            "elements": [
                {
                    "tag": "interactive_container",
                    "elements": [
                        {
                            "tag": "interactive_container",
                            "elements": [{"tag": "markdown", "content": "nested ic"}],
                        },
                        {
                            "tag": "collapsible_panel",
                            "elements": [
                                {
                                    "tag": "collapsible_panel",
                                    "elements": [{"tag": "markdown", "content": "nested panel"}],
                                }
                            ],
                        },
                    ],
                },
                {
                    "tag": "form",
                    "name": "outer_form",
                    "elements": [
                        {
                            "tag": "interactive_container",
                            "elements": [{"tag": "markdown", "content": "ic in form"}],
                        },
                        {
                            "tag": "collapsible_panel",
                            "elements": [{"tag": "markdown", "content": "panel in form"}],
                        },
                    ],
                },
            ]
        },
    }
    assert validate_feishu_cards([card]) == []


def test_enforces_card_byte_size_and_gateway_aligned_element_count_ceilings() -> None:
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

    # Collapsible panel with >200 child elements passes when top-level <= 200 and bytes <= 30720
    # (matches gateway format.ts countCardBodyElements: top-level + action.actions).
    deep_panel_card = {
        "schema": "2.0",
        "body": {
            "elements": [
                {
                    "tag": "collapsible_panel",
                    "elements": [{"tag": "hr"} for _ in range(FEISHU_CARD_MAX_ELEMENTS + 25)],
                }
            ]
        },
    }
    assert validate_feishu_cards([deep_panel_card]) == []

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

    # Top-level + action.actions count matches gateway format.ts
    action_over_limit = {
        "schema": "2.0",
        "body": {
            "elements": [
                *[{"tag": "hr"} for _ in range(FEISHU_CARD_MAX_ELEMENTS - 1)],
                {
                    "tag": "action",
                    "actions": [
                        {"tag": "button", "text": {"tag": "plain_text", "content": "1"}},
                        {"tag": "button", "text": {"tag": "plain_text", "content": "2"}},
                    ],
                },
            ]
        },
    }
    action_errors = validate_feishu_cards([action_over_limit])
    assert len(action_errors) == 1
    assert action_errors[0].issue == "too_many_elements"


def test_parse_feishu_rejection_error_handles_gateway_receipt_partial_and_surrogates() -> None:
    # Real gateway classifyFeishuDeliveryError output format with (feishu_code=200621)
    gateway_msg = (
        "Feishu send failed (feishu_code=200621): "
        "unknown property, property: content, path: ROOT -> body -> elements -> [8](tag: hr)"
    )
    detail = parse_feishu_rejection_error(gateway_msg)
    assert detail.feishu_code == "200621"
    assert detail.element_path == "body.elements[8]"
    assert detail.tag == "hr"
    assert detail.property_name == "content"
    formatted = format_feishu_rejection_reason(gateway_msg)
    assert formatted == "飞书错误码=200621, 元素路径=body.elements[8](tag=hr), 属性=content"

    # Explicit feishu_code takes precedence even when raw message omits numeric code
    msg_without_code = (
        "Feishu send failed: unknown property, property: content, "
        "path: ROOT -> body -> elements -> [8](tag: hr)"
    )
    formatted_explicit = format_feishu_rejection_reason(
        msg_without_code, feishu_code="200621"
    )
    assert formatted_explicit == "飞书错误码=200621, 元素路径=body.elements[8](tag=hr), 属性=content"

    # Partial parse (only property, missing code & path) preserves raw text
    partial_msg = "invalid value, property: color must be valid enum"
    formatted_partial = format_feishu_rejection_reason(partial_msg)
    assert "属性=color" in formatted_partial
    assert f"原文={partial_msg}" in formatted_partial

    # Unparseable text falls back to raw message
    raw_unknown = "upstream card renderer returned unexpected 500 error"
    assert format_feishu_rejection_reason(raw_unknown) == f"飞书返回: {raw_unknown}"

    # Explicit feishu_code tag in text wins even when another code appears earlier in the body
    body_with_other_digits = (
        "Feishu send failed (feishu_code=200621): "
        "upstream code=230099 while parsing 200621, "
        "property: content, path: ROOT -> body -> elements -> [8](tag: hr)"
    )
    assert parse_feishu_rejection_error(body_with_other_digits).feishu_code == "200621"
    assert (
        format_feishu_rejection_reason(body_with_other_digits)
        == "飞书错误码=200621, 元素路径=body.elements[8](tag=hr), 属性=content"
    )

    digits_before_tag = "upstream code=230099 failed (feishu_code=200621)"
    assert parse_feishu_rejection_error(digits_before_tag).feishu_code == "200621"

    # Lone Unicode surrogate, escaped NUL (\u0000), and deeply nested JSON (RecursionError)
    # never crash alert creation or emit NUL bytes into jsonb payloads.
    surrogate_json = '{"feishu_code": 200621, "feishu_msg": "bad\\u0000path: ROOT -> \\ud800"}'
    deep_json = ("{" * 2000) + ("}" * 2000)
    alert = reports.build_failure_alert_payload(
        report_payload={
            "profile": "spcx-tracker",
            "report_run_id": "spcx-malformed",
            "content_sha256": "deadbeef",
            "owner_user_id": "user-1",
            "automation_id": "22222222-2222-4222-8222-222222222222",
        },
        execution_id="11111111-1111-4111-8111-111111111111",
        terminal_rows=[
            {
                "channel": "feishu",
                "target": "feishu:chat:oc_a",
                "error_code": "unavailable",
                "attempt_count": 3,
                "error_message": surrogate_json,
            },
            {
                "channel": "feishu",
                "target": "feishu:chat:oc_b",
                "error_code": "unavailable",
                "attempt_count": 3,
                "error_message": deep_json,
            },
        ],
        failure_targets=["discord:user:424242424242424242"],
    )
    assert "飞书错误码=200621" in alert["failure_text"]
    assert "飞书返回:" in alert["failure_text"]
    assert "\x00" not in alert["failure_text"]
    assert alert["failure_text"].encode("utf-8")


def test_parse_error_exception_degrades_to_raw_text_without_blocking_alert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("unexpected parser crash")

    monkeypatch.setattr(cv, "parse_feishu_rejection_error", _boom)
    assert (
        format_feishu_rejection_reason("raw feishu\x00error")
        == "飞书返回: raw feishuerror"
    )
    text = reports.failure_alert_text(
        profile="spcx-tracker",
        report_run_id="spcx-crash",
        terminal_rows=[
            {
                "channel": "feishu",
                "target": "feishu:chat:oc_spcx",
                "error_code": "unavailable",
                "attempt_count": 3,
                "error_message": "raw feishu error",
            }
        ],
    )
    assert "(飞书返回: raw feishu error)" in text


def test_failure_alert_text_scopes_feishu_parsing_to_feishu_channel_only() -> None:
    text = reports.failure_alert_text(
        profile="spcx-tracker",
        report_run_id="spcx-2026-11-29",
        terminal_rows=[
            {
                "channel": "feishu",
                "target": "feishu:chat:oc_a",
                "error_code": "unavailable",
                "attempt_count": 3,
                "error_message": (
                    "Feishu send failed (feishu_code=200621): "
                    "unknown property, property: content, path: ROOT -> body -> elements -> [8](tag: hr)"
                ),
            },
            {
                "channel": "feishu",
                "target": "feishu:chat:oc_b",
                "error_code": "unavailable",
                "attempt_count": 3,
                "error_message": "mystery gateway rejection without path",
            },
            {
                "channel": "discord",
                "target": "discord:channel:1234567890",
                "error_code": "not_allowed",
                "attempt_count": 3,
                "error_message": "Discord API 50001 Missing Access",
            },
            {
                "channel": "feishu",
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
        "- discord:channel:1234567890: not_allowed attempt 3 "
        "(Discord API 50001 Missing Access)"
    )
    assert "飞书" not in lines[3]
    assert lines[4] == (
        "- feishu:chat:oc_a: unavailable attempt 3 "
        "(飞书错误码=200621, 元素路径=body.elements[8](tag=hr), 属性=content)"
    )
    assert lines[5] == (
        "- feishu:chat:oc_b: unavailable attempt 3 "
        "(飞书返回: mystery gateway rejection without path)"
    )
    assert lines[6] == "- feishu:chat:oc_c: http_502 attempt 3"


def test_pre_upgrade_failure_alert_matches_without_conflict_after_enrichment() -> None:
    report_payload = {
        "profile": "spcx-tracker",
        "report_run_id": "spcx-2026-11-29",
        "content_sha256": "deadbeef",
        "owner_user_id": "user-1",
        "automation_id": "22222222-2222-4222-8222-222222222222",
    }
    exec_id = "11111111-1111-4111-8111-111111111111"
    failure_targets = ["discord:user:424242424242424242"]
    base_row = {
        "channel": "feishu",
        "target": "feishu:chat:oc_spcx",
        "error_code": "unavailable",
        "attempt_count": 3,
    }
    enriched_row = {
        **base_row,
        "error_message": (
            "Feishu send failed (feishu_code=200621): "
            "unknown property, property: content, path: ROOT -> body -> elements -> [8](tag: hr)"
        ),
    }

    legacy_alert = reports.build_failure_alert_payload(
        report_payload=report_payload,
        execution_id=exec_id,
        terminal_rows=[base_row],
        failure_targets=failure_targets,
    )
    enriched_alert = reports.build_failure_alert_payload(
        report_payload=report_payload,
        execution_id=exec_id,
        terminal_rows=[enriched_row],
        failure_targets=failure_targets,
    )
    assert legacy_alert["failure_text"] != enriched_alert["failure_text"]
    assert reports._failure_alert_payload_matches(
        legacy_alert,
        enriched_alert,
        legacy_expected=legacy_alert,
    ) is True

    # Tampered alert body still fails conflict check
    tampered = dict(legacy_alert)
    tampered["failure_text"] = "forged alert text"
    assert reports._failure_alert_payload_matches(
        tampered,
        enriched_alert,
        legacy_expected=legacy_alert,
    ) is False


@pytest.mark.asyncio
async def test_gateway_transport_preserves_platform_error_code_and_dispatch_logs_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    exec_id = "11111111-1111-4111-8111-111111111111"
    gw_body = {
        "ok": False,
        "status": "failed",
        "code": "unavailable",
        "platform_error_code": "200621",
        "message": (
            "Feishu send failed: unknown property, property: content, "
            "path: ROOT -> body -> elements -> [8](tag: hr)"
        ),
        "items": [
            {
                "item_index": 0,
                "delivery_key": f"data_task:{exec_id}:feishu:oc_spcx:item:0",
                "status": "failed",
                "duplicate": False,
                "platform_message_ids": [],
                "code": "unavailable",
                "platform_error_code": "200621",
                "message": (
                    "Feishu send failed: unknown property, property: content, "
                    "path: ROOT -> body -> elements -> [8](tag: hr)"
                ),
            }
        ],
    }

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=gw_body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        transport_res = await dispatch_data_task_target_via_gateway(
            run_id=exec_id,
            target="feishu:chat:oc_spcx",
            gateway_url="http://127.0.0.1:8962",
            service_token="tok-test",
            http_client=client,
        )

    assert transport_res["platform_error_code"] == "200621"
    assert transport_res["results"][0]["platform_error_code"] == "200621"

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
        return_value=transport_res,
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
        "Feishu send failed (feishu_code=200621): "
        "unknown property, property: content, path: ROOT -> body -> elements -> [8](tag: hr)"
    )

    cur = create_autospec(psycopg.AsyncCursor, instance=True)
    cur.fetchone.return_value = {"error_message": feishu_err}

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
    cur.execute.assert_awaited_once()
    assert "dalton_channel_deliveries" in cur.execute.await_args.args[0]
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
    assert "元素路径=body.elements[8](tag=hr)" in alert["failure_text"]
    assert "属性=content" in alert["failure_text"]


def test_card_limits_share_single_definition_with_notification_payloads() -> None:
    from src.dalton.channels.feishu import cards as feishu_cards
    from src.dalton.data_jobs import notification_payloads as payloads

    assert cv.FEISHU_CARD_MAX_BYTES is feishu_cards.FEISHU_CARD_MAX_BYTES
    assert cv.FEISHU_CARD_MAX_BYTES is payloads.FEISHU_CARD_MAX_BYTES
    assert cv.FEISHU_CARD_MAX_ELEMENTS is feishu_cards.FEISHU_CARD_MAX_ELEMENTS
    assert cv.FEISHU_CARD_MAX_ELEMENTS is payloads.FEISHU_CARD_MAX_ELEMENTS
    assert payloads.FEISHU_CARD_TABLE_LIMIT is feishu_cards.FEISHU_CARD_TABLE_LIMIT
    assert payloads._GATEWAY_IMG_KEY_PROBE is feishu_cards._GATEWAY_IMG_KEY_PROBE
