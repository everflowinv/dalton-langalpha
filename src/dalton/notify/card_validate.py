"""Feishu Card JSON 2.0 pre-submission validator and rejection error parser.

Shared layer module (profile/capability agnostic): validates normalized Feishu
Schema 2.0 cards before ``automation_report`` saves or dispatches them, and
parses Feishu rejection messages for failure alerts and structured diagnostics.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import json
import logging
import re
from typing import Any

from src.dalton.notify.card_normalize import (
    normalize_feishu_card,
    normalize_feishu_cards,
)

logger = logging.getLogger(__name__)

# Feishu Card JSON 2.0 public ceilings (kept aligned with gateway format.ts)
FEISHU_CARD_MAX_BYTES = 30_720
FEISHU_CARD_MAX_ELEMENTS = 200
MAX_RAW_REJECTION_CHARS = 300

_COMMON_ELEMENT_PROPS = frozenset({"tag", "element_id", "margin"})

CARD_ROOT_ALLOWED_PROPERTIES = frozenset(
    {
        "schema",
        "config",
        "header",
        "body",
        "card_link",
        "i18n_header",
        "i18n_elements",
        "elements",
    }
)

BODY_ALLOWED_PROPERTIES = frozenset(
    {
        "direction",
        "padding",
        "horizontal_spacing",
        "vertical_spacing",
        "horizontal_align",
        "vertical_align",
        "elements",
    }
)

COLLAPSIBLE_HEADER_ALLOWED_PROPERTIES = frozenset(
    {
        "title",
        "background_color",
        "vertical_align",
        "padding",
        "position",
        "width",
        "icon",
        "icon_position",
        "icon_expanded_angle",
    }
)

# Tags allowed as body/container child elements in Feishu Card JSON 2.0.
BODY_ALLOWED_CHILD_TAGS = frozenset(
    {
        # Display components
        "markdown",
        "div",
        "hr",
        "img",
        "img_combination",
        "person",
        "person_list",
        "table",
        "chart",
        "note",
        "audio",
        "video",
        # Container components
        "column_set",
        "collapsible_panel",
        "interactive_container",
        "form",
        "repeat",
        # Interactive components
        "action",
        "button",
        "input",
        "select_static",
        "multi_select_static",
        "select_person",
        "multi_select_person",
        "date_picker",
        "picker_time",
        "picker_datetime",
        "overflow",
        "checker",
        "select_img",
    }
)

_NOTE_CHILD_TAGS = frozenset(
    {"plain_text", "lark_md", "markdown", "img", "standard_icon", "custom_icon"}
)

_ACTION_CHILD_TAGS = frozenset(
    {
        "button",
        "select_static",
        "multi_select_static",
        "select_person",
        "multi_select_person",
        "overflow",
        "date_picker",
        "picker_time",
        "picker_datetime",
        "checker",
    }
)

_INLINE_TEXT_TAGS = frozenset({"plain_text", "lark_md"})
_PANEL_TITLE_TAGS = frozenset({"plain_text", "lark_md", "markdown"})
_ICON_TAGS = frozenset({"standard_icon", "custom_icon"})


@dataclass(frozen=True)
class TagRule:
    """Declarative Feishu Card JSON 2.0 validation rule for a single tag.

    ``allowed_properties=None`` means permissive (skip unknown-property checks
    for tags whose full Schema 2.0 property set is intentionally left open).
    """

    label_zh: str
    allowed_properties: frozenset[str] | None = None
    required_properties: frozenset[str] = frozenset()
    allowed_child_tags: frozenset[str] | None = None
    child_list_keys: tuple[str, ...] = ()
    property_hints: Mapping[str, str] = field(default_factory=dict)


# Central rule table keyed by tag. Add new tags or refine properties here.
TAG_RULES: dict[str, TagRule] = {
    "header": TagRule(
        label_zh="卡片标题栏",
        allowed_properties=frozenset(
            {
                "title",
                "subtitle",
                "text_tag_list",
                "i18n_text_tag_list",
                "template",
                "icon",
                "ud_icon",
                "padding",
                "element_id",
            }
        ),
        required_properties=frozenset({"title"}),
    ),
    "markdown": TagRule(
        label_zh="Markdown 文本",
        allowed_properties=_COMMON_ELEMENT_PROPS
        | frozenset(
            {
                "content",
                "text_align",
                "text_size",
                "text_color",
                "icon",
                "href",
            }
        ),
        required_properties=frozenset({"content"}),
        property_hints={
            "text": "markdown 元素使用 content 放正文，不支持 text 属性，请把 text 改成 content。",
        },
    ),
    "div": TagRule(
        label_zh="文本块",
        allowed_properties=_COMMON_ELEMENT_PROPS
        | frozenset({"text", "fields", "icon", "extra"}),
        property_hints={
            "content": 'div 元素不支持直接写 content，请把文字放到 text（如 {"tag": "plain_text", "content": "..."}）里，或直接改用 markdown 元素。',
        },
    ),
    "hr": TagRule(
        label_zh="分割线",
        allowed_properties=_COMMON_ELEMENT_PROPS,
        allowed_child_tags=frozenset(),
        property_hints={
            "content": "分割线不能带文字，请删掉 content，或改用 markdown 元素放文字。",
            "text": "分割线不能带文字，请删掉 text，或改用 markdown 元素放文字。",
        },
    ),
    "column_set": TagRule(
        label_zh="分栏容器",
        allowed_properties=_COMMON_ELEMENT_PROPS
        | frozenset(
            {
                "flex_mode",
                "background_style",
                "horizontal_spacing",
                "horizontal_align",
                "action",
                "behaviors",
                "columns",
            }
        ),
        required_properties=frozenset({"columns"}),
        allowed_child_tags=frozenset({"column"}),
        child_list_keys=("columns",),
    ),
    "column": TagRule(
        label_zh="分栏列",
        allowed_properties=_COMMON_ELEMENT_PROPS
        | frozenset(
            {
                "width",
                "weight",
                "vertical_align",
                "vertical_spacing",
                "background_style",
                "padding",
                "horizontal_align",
                "horizontal_spacing",
                "direction",
                "action",
                "behaviors",
                "elements",
            }
        ),
        required_properties=frozenset({"elements"}),
        allowed_child_tags=BODY_ALLOWED_CHILD_TAGS,
        child_list_keys=("elements",),
    ),
    "img": TagRule(
        label_zh="图片",
        allowed_properties=_COMMON_ELEMENT_PROPS
        | frozenset(
            {
                "img_key",
                "alt",
                "title",
                "corner_radius",
                "scale_type",
                "size",
                "transparent",
                "preview",
                "mode",
                "compact_width",
                "custom_width",
            }
        ),
        required_properties=frozenset({"img_key"}),
        property_hints={
            "url": "img 元素不支持直接写外部 url，必须传已上传的 img_key；如果要放网页链接，请改用 markdown 链接。",
            "src": "img 元素不支持 src，必须传已上传的 img_key；如果要放网页链接，请改用 markdown 链接。",
        },
    ),
    "note": TagRule(
        label_zh="备注栏",
        allowed_properties=_COMMON_ELEMENT_PROPS | frozenset({"elements"}),
        required_properties=frozenset({"elements"}),
        allowed_child_tags=_NOTE_CHILD_TAGS,
        child_list_keys=("elements",),
    ),
    "action": TagRule(
        label_zh="操作栏",
        allowed_properties=_COMMON_ELEMENT_PROPS | frozenset({"layout", "actions"}),
        required_properties=frozenset({"actions"}),
        allowed_child_tags=_ACTION_CHILD_TAGS,
        child_list_keys=("actions",),
    ),
    "button": TagRule(
        label_zh="按钮",
        allowed_properties=_COMMON_ELEMENT_PROPS
        | frozenset(
            {
                "text",
                "type",
                "size",
                "width",
                "icon",
                "hover_tips",
                "disabled",
                "disabled_tips",
                "confirm",
                "behaviors",
                "url",
                "multi_url",
                "value",
                "complex_interaction",
                "name",
                "form_action_type",
            }
        ),
        required_properties=frozenset({"text"}),
        property_hints={
            "content": 'button 元素用 text（如 {"tag": "plain_text", "content": "..."}）放按钮文字，不支持 content 属性。',
        },
    ),
    "table": TagRule(
        label_zh="表格",
        allowed_properties=_COMMON_ELEMENT_PROPS
        | frozenset(
            {
                "page_size",
                "row_height",
                "freeze_first_column",
                "header_style",
                "columns",
                "rows",
            }
        ),
        required_properties=frozenset({"columns", "rows"}),
    ),
    "chart": TagRule(
        label_zh="图表",
        allowed_properties=_COMMON_ELEMENT_PROPS
        | frozenset(
            {
                "aspect_ratio",
                "color_theme",
                "chart_spec",
                "preview",
                "height",
            }
        ),
        required_properties=frozenset({"chart_spec"}),
    ),
    "collapsible_panel": TagRule(
        label_zh="折叠面板",
        allowed_properties=_COMMON_ELEMENT_PROPS
        | frozenset(
            {
                "expanded",
                "background_color",
                "header",
                "border",
                "vertical_spacing",
                "horizontal_spacing",
                "horizontal_align",
                "vertical_align",
                "padding",
                "direction",
                "elements",
            }
        ),
        required_properties=frozenset({"elements"}),
        allowed_child_tags=BODY_ALLOWED_CHILD_TAGS,
        child_list_keys=("elements",),
    ),
    "interactive_container": TagRule(
        label_zh="交互容器",
        allowed_properties=_COMMON_ELEMENT_PROPS
        | frozenset(
            {
                "width",
                "height",
                "background_style",
                "has_border",
                "border_color",
                "corner_radius",
                "padding",
                "direction",
                "horizontal_spacing",
                "vertical_spacing",
                "horizontal_align",
                "vertical_align",
                "behaviors",
                "hover_tips",
                "disabled",
                "disabled_tips",
                "confirm",
                "elements",
            }
        ),
        required_properties=frozenset({"elements"}),
        allowed_child_tags=BODY_ALLOWED_CHILD_TAGS,
        child_list_keys=("elements",),
    ),
    "form": TagRule(
        label_zh="表单容器",
        allowed_properties=_COMMON_ELEMENT_PROPS
        | frozenset(
            {
                "name",
                "direction",
                "padding",
                "horizontal_spacing",
                "vertical_spacing",
                "horizontal_align",
                "vertical_align",
                "elements",
            }
        ),
        required_properties=frozenset({"name", "elements"}),
        allowed_child_tags=BODY_ALLOWED_CHILD_TAGS,
        child_list_keys=("elements",),
    ),
    "plain_text": TagRule(
        label_zh="纯文本",
        allowed_properties=frozenset(
            {"tag", "content", "lines", "text_size", "text_color", "text_align", "i18n"}
        ),
        required_properties=frozenset({"content"}),
    ),
    "lark_md": TagRule(
        label_zh="Markdown 文本",
        allowed_properties=frozenset(
            {"tag", "content", "lines", "text_size", "text_color", "text_align"}
        ),
        required_properties=frozenset({"content"}),
    ),
    "text_tag": TagRule(
        label_zh="标题标签",
        allowed_properties=frozenset({"tag", "element_id", "text", "color"}),
        required_properties=frozenset({"text"}),
    ),
    "standard_icon": TagRule(
        label_zh="标准图标",
        allowed_properties=frozenset({"tag", "token", "color", "size"}),
        required_properties=frozenset({"token"}),
    ),
    "custom_icon": TagRule(
        label_zh="自定义图标",
        allowed_properties=frozenset({"tag", "img_key", "size"}),
        required_properties=frozenset({"img_key"}),
    ),
    # Less common official Card 2.0 components: keep property sets permissive.
    "img_combination": TagRule(label_zh="多图混排"),
    "person": TagRule(label_zh="人员组件"),
    "person_list": TagRule(label_zh="人员列表"),
    "input": TagRule(label_zh="输入框"),
    "select_static": TagRule(label_zh="下拉单选"),
    "multi_select_static": TagRule(label_zh="下拉多选"),
    "select_person": TagRule(label_zh="人员单选"),
    "multi_select_person": TagRule(label_zh="人员多选"),
    "date_picker": TagRule(label_zh="日期选择器"),
    "picker_time": TagRule(label_zh="时间选择器"),
    "picker_datetime": TagRule(label_zh="日期时间选择器"),
    "overflow": TagRule(label_zh="折叠按钮组"),
    "checker": TagRule(label_zh="勾选器"),
    "select_img": TagRule(label_zh="图片选择"),
    "audio": TagRule(label_zh="音频"),
    "video": TagRule(label_zh="视频"),
    "repeat": TagRule(
        label_zh="循环容器",
        allowed_child_tags=BODY_ALLOWED_CHILD_TAGS,
        child_list_keys=("elements",),
    ),
}


@dataclass(frozen=True)
class CardValidationError:
    """Single actionable validation error for a Feishu Schema 2.0 card."""

    card_index: int
    path: str
    tag: str
    issue: str
    property: str | None
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "card_index": self.card_index,
            "path": self.path,
            "tag": self.tag,
            "issue": self.issue,
            "property": self.property,
            "message": self.message,
        }


def _loc_prefix(card_index: int, path: str, tag: str | None = None) -> str:
    label = ""
    if tag:
        rule = TAG_RULES.get(tag)
        label = f"（{tag} {rule.label_zh}）" if rule else f"（{tag}）"
    if path:
        return f"第 {card_index} 张卡 {path}{label}"
    return f"第 {card_index} 张卡{label}"


def _validate_inline_text_obj(
    node: Any,
    *,
    card_index: int,
    path: str,
    allowed_tags: frozenset[str],
    errors: list[CardValidationError],
) -> None:
    if not isinstance(node, Mapping):
        errors.append(
            CardValidationError(
                card_index=card_index,
                path=path,
                tag="plain_text",
                issue="invalid_type",
                property=None,
                message=(
                    f'{_loc_prefix(card_index, path)} 必须是文本对象'
                    f'（如 {{"tag": "plain_text", "content": "..."}}）。'
                ),
            )
        )
        return
    raw_tag = node.get("tag")
    tag = raw_tag.strip().lower() if isinstance(raw_tag, str) else ""
    if not tag or tag not in allowed_tags:
        allowed_str = "、".join(sorted(allowed_tags))
        errors.append(
            CardValidationError(
                card_index=card_index,
                path=path,
                tag=tag or "unknown",
                issue="invalid_tag",
                property="tag",
                message=(
                    f"{_loc_prefix(card_index, path)} 的 tag 不合法"
                    f"（当前为 {raw_tag!r}），此处只支持 {allowed_str}。"
                ),
            )
        )
        return
    rule = TAG_RULES.get(tag)
    if rule is not None:
        _check_properties(node, rule=rule, card_index=card_index, path=path, tag=tag, errors=errors)
    if "content" in node and not isinstance(node.get("content"), str):
        errors.append(
            CardValidationError(
                card_index=card_index,
                path=path,
                tag=tag,
                issue="invalid_type",
                property="content",
                message=f"{_loc_prefix(card_index, path, tag)} 的 content 必须是字符串。",
            )
        )


def _check_properties(
    node: Mapping[str, Any],
    *,
    rule: TagRule,
    card_index: int,
    path: str,
    tag: str,
    errors: list[CardValidationError],
) -> None:
    if rule.allowed_properties is not None:
        for key in node:
            if not isinstance(key, str) or key not in rule.allowed_properties:
                hint = rule.property_hints.get(str(key))
                if hint:
                    msg = f"{_loc_prefix(card_index, path, tag)}不支持 {key} 属性。{hint}"
                else:
                    allowed_sample = ", ".join(sorted(rule.allowed_properties - {"tag"}))
                    msg = (
                        f"{_loc_prefix(card_index, path, tag)}不支持 {key} 属性。"
                        f"请删掉 {key}（该标签可用属性：{allowed_sample or '仅 tag'}）。"
                    )
                errors.append(
                    CardValidationError(
                        card_index=card_index,
                        path=path,
                        tag=tag,
                        issue="unknown_property",
                        property=str(key),
                        message=msg,
                    )
                )

    for req in sorted(rule.required_properties):
        if req not in node or node.get(req) is None:
            errors.append(
                CardValidationError(
                    card_index=card_index,
                    path=path,
                    tag=tag,
                    issue="missing_required",
                    property=req,
                    message=f"{_loc_prefix(card_index, path, tag)}缺少必填属性 {req}，请补充 {req}。",
                )
            )


def _validate_header(
    header: Any,
    *,
    card_index: int,
    errors: list[CardValidationError],
) -> None:
    if not isinstance(header, Mapping):
        errors.append(
            CardValidationError(
                card_index=card_index,
                path="header",
                tag="header",
                issue="invalid_type",
                property=None,
                message=f"{_loc_prefix(card_index, 'header', 'header')}必须是对象，请改为包含 title 的字典。",
            )
        )
        return
    rule = TAG_RULES["header"]
    _check_properties(
        header,
        rule=rule,
        card_index=card_index,
        path="header",
        tag="header",
        errors=errors,
    )
    if "title" in header and header.get("title") is not None:
        _validate_inline_text_obj(
            header["title"],
            card_index=card_index,
            path="header.title",
            allowed_tags=_INLINE_TEXT_TAGS,
            errors=errors,
        )
    if "subtitle" in header and header.get("subtitle") is not None:
        _validate_inline_text_obj(
            header["subtitle"],
            card_index=card_index,
            path="header.subtitle",
            allowed_tags=_INLINE_TEXT_TAGS,
            errors=errors,
        )
    if "text_tag_list" in header and header.get("text_tag_list") is not None:
        tag_list = header["text_tag_list"]
        if not isinstance(tag_list, list):
            errors.append(
                CardValidationError(
                    card_index=card_index,
                    path="header.text_tag_list",
                    tag="header",
                    issue="invalid_type",
                    property="text_tag_list",
                    message=f"{_loc_prefix(card_index, 'header.text_tag_list')} 必须是列表。",
                )
            )
        else:
            tag_rule = TAG_RULES["text_tag"]
            for idx, entry in enumerate(tag_list):
                entry_path = f"header.text_tag_list[{idx}]"
                if not isinstance(entry, Mapping):
                    errors.append(
                        CardValidationError(
                            card_index=card_index,
                            path=entry_path,
                            tag="text_tag",
                            issue="invalid_type",
                            property=None,
                            message=(
                                f'{_loc_prefix(card_index, entry_path, "text_tag")}必须是对象'
                                '（包含 tag: "text_tag" 和 text）。'
                            ),
                        )
                    )
                    continue
                entry_tag = (
                    entry.get("tag").strip().lower()
                    if isinstance(entry.get("tag"), str)
                    else ""
                )
                if entry_tag != "text_tag":
                    errors.append(
                        CardValidationError(
                            card_index=card_index,
                            path=entry_path,
                            tag=entry_tag or "unknown",
                            issue="disallowed_child",
                            property="tag",
                            message=(
                                f"{_loc_prefix(card_index, entry_path)} 的 tag 必须为 text_tag"
                                f"（当前为 {entry.get('tag')!r}）。"
                            ),
                        )
                    )
                    continue
                _check_properties(
                    entry,
                    rule=tag_rule,
                    card_index=card_index,
                    path=entry_path,
                    tag="text_tag",
                    errors=errors,
                )
                if "text" in entry and entry.get("text") is not None:
                    _validate_inline_text_obj(
                        entry["text"],
                        card_index=card_index,
                        path=f"{entry_path}.text",
                        allowed_tags=_INLINE_TEXT_TAGS,
                        errors=errors,
                    )


def _validate_element(
    raw_el: Any,
    *,
    card_index: int,
    path: str,
    allowed_tags: frozenset[str],
    errors: list[CardValidationError],
) -> None:
    if not isinstance(raw_el, Mapping):
        errors.append(
            CardValidationError(
                card_index=card_index,
                path=path,
                tag="unknown",
                issue="invalid_type",
                property=None,
                message=f"{_loc_prefix(card_index, path)} 必须是包含 tag 字段的对象。",
            )
        )
        return

    raw_tag = raw_el.get("tag")
    tag = raw_tag.strip().lower() if isinstance(raw_tag, str) else ""
    if not tag:
        errors.append(
            CardValidationError(
                card_index=card_index,
                path=path,
                tag="unknown",
                issue="missing_required",
                property="tag",
                message=f"{_loc_prefix(card_index, path)} 缺少 tag 属性，请指定合法的飞书组件 tag（如 markdown、div、hr、column_set）。",
            )
        )
        return

    if tag not in allowed_tags:
        if tag == "column":
            hint = "column 只能放在 column_set.columns 里面，不能直接放在当前容器中。"
        elif tag == "header":
            hint = "header 只能放在卡片顶层，不能放进 body.elements 里面。"
        elif tag == "text_tag":
            hint = "text_tag 只能放在 header.text_tag_list 里面。"
        else:
            common = sorted(allowed_tags & {"markdown", "div", "hr", "column_set", "collapsible_panel", "img", "note", "action", "button", "table", "chart", "column", "plain_text", "lark_md"})
            hint = f"请改用当前位置支持的标签（如 {', '.join(common)}）。"
        errors.append(
            CardValidationError(
                card_index=card_index,
                path=path,
                tag=tag,
                issue="disallowed_child",
                property="tag",
                message=f"{_loc_prefix(card_index, path, tag)}不允许出现在此位置。{hint}",
            )
        )
        return

    rule = TAG_RULES.get(tag)
    if rule is None:
        return

    _check_properties(
        raw_el,
        rule=rule,
        card_index=card_index,
        path=path,
        tag=tag,
        errors=errors,
    )

    # Tag-specific value type checks for key properties
    if tag in ("markdown", "plain_text", "lark_md"):
        if "content" in raw_el and raw_el.get("content") is not None and not isinstance(raw_el.get("content"), str):
            errors.append(
                CardValidationError(
                    card_index=card_index,
                    path=path,
                    tag=tag,
                    issue="invalid_type",
                    property="content",
                    message=f"{_loc_prefix(card_index, path, tag)}的 content 必须是字符串。",
                )
            )
    elif tag == "div":
        if "text" in raw_el and raw_el.get("text") is not None:
            _validate_inline_text_obj(
                raw_el["text"],
                card_index=card_index,
                path=f"{path}.text",
                allowed_tags=_INLINE_TEXT_TAGS,
                errors=errors,
            )
        if "fields" in raw_el and raw_el.get("fields") is not None:
            fields_val = raw_el["fields"]
            if not isinstance(fields_val, list):
                errors.append(
                    CardValidationError(
                        card_index=card_index,
                        path=f"{path}.fields",
                        tag="div",
                        issue="invalid_type",
                        property="fields",
                        message=f"{_loc_prefix(card_index, path, 'div')}的 fields 必须是列表。",
                    )
                )
            else:
                for f_idx, fld in enumerate(fields_val):
                    f_path = f"{path}.fields[{f_idx}]"
                    if not isinstance(fld, Mapping):
                        errors.append(
                            CardValidationError(
                                card_index=card_index,
                                path=f_path,
                                tag="div",
                                issue="invalid_type",
                                property="fields",
                                message=f"{_loc_prefix(card_index, f_path)} 必须是对象（包含 is_short 和 text）。",
                            )
                        )
                        continue
                    if "text" in fld and fld.get("text") is not None:
                        _validate_inline_text_obj(
                            fld["text"],
                            card_index=card_index,
                            path=f"{f_path}.text",
                            allowed_tags=_INLINE_TEXT_TAGS,
                            errors=errors,
                        )
    elif tag == "button":
        if "text" in raw_el and raw_el.get("text") is not None:
            _validate_inline_text_obj(
                raw_el["text"],
                card_index=card_index,
                path=f"{path}.text",
                allowed_tags=_INLINE_TEXT_TAGS,
                errors=errors,
            )
    elif tag == "img":
        if "img_key" in raw_el and raw_el.get("img_key") is not None and not isinstance(raw_el.get("img_key"), str):
            errors.append(
                CardValidationError(
                    card_index=card_index,
                    path=path,
                    tag="img",
                    issue="invalid_type",
                    property="img_key",
                    message=f"{_loc_prefix(card_index, path, 'img')}的 img_key 必须是字符串。",
                )
            )
    elif tag == "table":
        for list_prop in ("columns", "rows"):
            if list_prop in raw_el and raw_el.get(list_prop) is not None and not isinstance(raw_el.get(list_prop), list):
                errors.append(
                    CardValidationError(
                        card_index=card_index,
                        path=path,
                        tag="table",
                        issue="invalid_type",
                        property=list_prop,
                        message=f"{_loc_prefix(card_index, path, 'table')}的 {list_prop} 必须是列表。",
                    )
                )
    elif tag == "chart":
        if "chart_spec" in raw_el and raw_el.get("chart_spec") is not None and not isinstance(raw_el.get("chart_spec"), Mapping):
            errors.append(
                CardValidationError(
                    card_index=card_index,
                    path=path,
                    tag="chart",
                    issue="invalid_type",
                    property="chart_spec",
                    message=f"{_loc_prefix(card_index, path, 'chart')}的 chart_spec 必须是图表配置对象。",
                )
            )
    elif tag == "collapsible_panel":
        panel_header = raw_el.get("header")
        if panel_header is not None:
            if not isinstance(panel_header, Mapping):
                errors.append(
                    CardValidationError(
                        card_index=card_index,
                        path=f"{path}.header",
                        tag="collapsible_panel",
                        issue="invalid_type",
                        property="header",
                        message=f"{_loc_prefix(card_index, path, 'collapsible_panel')}的 header 必须是对象。",
                    )
                )
            else:
                for key in panel_header:
                    if not isinstance(key, str) or key not in COLLAPSIBLE_HEADER_ALLOWED_PROPERTIES:
                        errors.append(
                            CardValidationError(
                                card_index=card_index,
                                path=f"{path}.header",
                                tag="collapsible_panel",
                                issue="unknown_property",
                                property=str(key),
                                message=f"{_loc_prefix(card_index, f'{path}.header')}（折叠面板标题栏）不支持 {key} 属性，请删掉 {key}。",
                            )
                        )
                if "title" in panel_header and panel_header.get("title") is not None:
                    _validate_inline_text_obj(
                        panel_header["title"],
                        card_index=card_index,
                        path=f"{path}.header.title",
                        allowed_tags=_PANEL_TITLE_TAGS,
                        errors=errors,
                    )
                if "icon" in panel_header and panel_header.get("icon") is not None:
                    icon_val = panel_header["icon"]
                    if isinstance(icon_val, Mapping):
                        icon_tag = (
                            icon_val.get("tag").strip().lower()
                            if isinstance(icon_val.get("tag"), str)
                            else ""
                        )
                        if icon_tag and icon_tag in _ICON_TAGS:
                            icon_rule = TAG_RULES[icon_tag]
                            _check_properties(
                                icon_val,
                                rule=icon_rule,
                                card_index=card_index,
                                path=f"{path}.header.icon",
                                tag=icon_tag,
                                errors=errors,
                            )

    # Validate nested child lists according to the rule table
    if rule.child_list_keys:
        child_allowed = rule.allowed_child_tags if rule.allowed_child_tags is not None else BODY_ALLOWED_CHILD_TAGS
        for list_key in rule.child_list_keys:
            if list_key not in raw_el or raw_el.get(list_key) is None:
                continue
            children = raw_el.get(list_key)
            if not isinstance(children, list):
                errors.append(
                    CardValidationError(
                        card_index=card_index,
                        path=f"{path}.{list_key}",
                        tag=tag,
                        issue="invalid_type",
                        property=list_key,
                        message=f"{_loc_prefix(card_index, path, tag)}的 {list_key} 必须是列表。",
                    )
                )
                continue
            for idx, child in enumerate(children):
                _validate_element(
                    child,
                    card_index=card_index,
                    path=f"{path}.{list_key}[{idx}]",
                    allowed_tags=child_allowed,
                    errors=errors,
                )


def _count_card_elements(elements: Sequence[Any]) -> int:
    """Recursively count Feishu component elements inside a card body."""
    total = 0
    for raw_el in elements:
        total += 1
        if not isinstance(raw_el, Mapping):
            continue
        raw_tag = raw_el.get("tag")
        tag = raw_tag.strip().lower() if isinstance(raw_tag, str) else ""
        rule = TAG_RULES.get(tag)
        if rule is None or not rule.child_list_keys:
            continue
        for list_key in rule.child_list_keys:
            children = raw_el.get(list_key)
            if isinstance(children, list):
                total += _count_card_elements(children)
    return total


def validate_feishu_card(
    card: Any,
    *,
    card_index: int = 1,
    normalize: bool = True,
    max_bytes: int = FEISHU_CARD_MAX_BYTES,
    max_elements: int = FEISHU_CARD_MAX_ELEMENTS,
) -> list[CardValidationError]:
    """Validate one Feishu Schema 2.0 card and return actionable errors.

    When ``normalize=True`` (default), runs ``normalize_feishu_card`` first so
    issues already fixed by normalization are never reported.
    """
    errors: list[CardValidationError] = []
    if not isinstance(card, Mapping):
        errors.append(
            CardValidationError(
                card_index=card_index,
                path="",
                tag="card",
                issue="invalid_type",
                property=None,
                message=f"第 {card_index} 张卡必须是 JSON 对象（字典）。",
            )
        )
        return errors

    target_card: dict[str, Any] = (
        normalize_feishu_card(card)[0] if normalize else dict(card)
    )

    # Top-level property checks
    for key in target_card:
        if not isinstance(key, str) or key not in CARD_ROOT_ALLOWED_PROPERTIES:
            errors.append(
                CardValidationError(
                    card_index=card_index,
                    path=str(key),
                    tag="card",
                    issue="unknown_property",
                    property=str(key),
                    message=f"第 {card_index} 张卡顶层不支持 {key} 属性，请删掉 {key}。",
                )
            )

    schema_val = target_card.get("schema")
    if schema_val != "2.0":
        errors.append(
            CardValidationError(
                card_index=card_index,
                path="schema",
                tag="card",
                issue="invalid_schema",
                property="schema",
                message=(
                    f'第 {card_index} 张卡的 schema 必须为 "2.0"'
                    f"（当前为 {schema_val!r}），请把顶层 schema 设为 \"2.0\"。"
                ),
            )
        )

    if "header" in target_card and target_card.get("header") is not None:
        _validate_header(target_card["header"], card_index=card_index, errors=errors)

    body = target_card.get("body")
    body_elements: list[Any] | None = None
    if not isinstance(body, Mapping):
        errors.append(
            CardValidationError(
                card_index=card_index,
                path="body",
                tag="card",
                issue="missing_required",
                property="body",
                message=f'第 {card_index} 张卡缺少 body 对象（Schema 2.0 必须包含 body.elements 列表）。',
            )
        )
    else:
        for key in body:
            if not isinstance(key, str) or key not in BODY_ALLOWED_PROPERTIES:
                errors.append(
                    CardValidationError(
                        card_index=card_index,
                        path=f"body.{key}",
                        tag="body",
                        issue="unknown_property",
                        property=str(key),
                        message=f"第 {card_index} 张卡 body 不支持 {key} 属性，请删掉 {key}。",
                    )
                )
        raw_elements = body.get("elements")
        if not isinstance(raw_elements, list) or not raw_elements:
            errors.append(
                CardValidationError(
                    card_index=card_index,
                    path="body.elements",
                    tag="body",
                    issue="missing_required",
                    property="elements",
                    message=f"第 {card_index} 张卡 body.elements 必须是非空列表，请至少放入一个正文元素。",
                )
            )
        else:
            body_elements = raw_elements
            for idx, el in enumerate(raw_elements):
                _validate_element(
                    el,
                    card_index=card_index,
                    path=f"body.elements[{idx}]",
                    allowed_tags=BODY_ALLOWED_CHILD_TAGS,
                    errors=errors,
                )

    # Size & element count ceilings
    try:
        serialized_bytes = len(
            json.dumps(
                target_card, ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")
        )
    except (TypeError, ValueError):
        errors.append(
            CardValidationError(
                card_index=card_index,
                path="",
                tag="card",
                issue="not_json_serializable",
                property=None,
                message=f"第 {card_index} 张卡包含无法序列化为 JSON 的内容，请检查字段值类型。",
            )
        )
    else:
        if serialized_bytes > max_bytes:
            errors.append(
                CardValidationError(
                    card_index=card_index,
                    path="",
                    tag="card",
                    issue="card_too_large",
                    property=None,
                    message=(
                        f"第 {card_index} 张卡序列化后为 {serialized_bytes} 字节，"
                        f"超过飞书单卡上限 {max_bytes} 字节。"
                        f"请把内容拆成多张卡片放进 cards 列表后再提交。"
                    ),
                )
            )

    if body_elements is not None:
        element_count = _count_card_elements(body_elements)
        if element_count > max_elements:
            errors.append(
                CardValidationError(
                    card_index=card_index,
                    path="body.elements",
                    tag="card",
                    issue="too_many_elements",
                    property="elements",
                    message=(
                        f"第 {card_index} 张卡共有 {element_count} 个元素，"
                        f"超过飞书单卡上限 {max_elements} 个元素。"
                        f"请精简元素数量或拆成多张卡片后再提交。"
                    ),
                )
            )

    return errors


def validate_feishu_cards(
    cards: Sequence[Any],
    *,
    normalize: bool = True,
    max_bytes: int = FEISHU_CARD_MAX_BYTES,
    max_elements: int = FEISHU_CARD_MAX_ELEMENTS,
) -> list[CardValidationError]:
    """Validate a list of Feishu Schema 2.0 cards (normalizing first by default)."""
    if normalize:
        working, _ = normalize_feishu_cards(cards)
    else:
        working = list(cards)
    if len(working) == 1 and isinstance(working[0], list):
        working = working[0]

    all_errors: list[CardValidationError] = []
    for idx, card in enumerate(working, start=1):
        all_errors.extend(
            validate_feishu_card(
                card,
                card_index=idx,
                normalize=False,
                max_bytes=max_bytes,
                max_elements=max_elements,
            )
        )
    return all_errors


def format_validation_errors_summary(errors: Sequence[CardValidationError]) -> str:
    """Format validation errors as plain Chinese instructions for the agent."""
    if not errors:
        return ""
    lines = [err.message for err in errors]
    lines.append("改好后用同一个 report_run_id 再提交。")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Feishu rejection error parser & structured diagnostic logger
# ---------------------------------------------------------------------------

_FEISHU_CODE_LABELED_RE = re.compile(
    r"(?:feishu[_\s-]?code|err[_\s-]?code|error[_\s-]?code|code)[\"']?\s*[:=]\s*[\"']?(\d{5,9})[\"']?",
    re.IGNORECASE,
)
_FEISHU_CODE_BRACKET_RE = re.compile(r"\[(\d{6,9})\]")
_FEISHU_KNOWN_NUMERIC_CODE_RE = re.compile(r"\b(200\d{3}|230\d{3}|231\d{3}|9999\d{4})\b")
_FEISHU_PROPERTY_RE = re.compile(
    r"(?:unknown\s+property,\s*property|missing\s+(?:required\s+)?(?:property|field)|property|field)\s*[:=]\s*([A-Za-z0-9_.-]+)",
    re.IGNORECASE,
)
_FEISHU_PATH_RE = re.compile(
    r"\bpath\s*[:=]\s*([^\n\r;；\"'}]+)",
    re.IGNORECASE,
)
_FEISHU_PATH_TAG_RE = re.compile(r"\(\s*tag\s*:\s*([A-Za-z0-9_-]+)\s*\)", re.IGNORECASE)
_FEISHU_ROOT_ARROW_RE = re.compile(r"\s*->\s*")


@dataclass(frozen=True)
class FeishuRejectionDetail:
    """Parsed diagnostics from a Feishu card/message rejection error message."""

    feishu_code: str | None = None
    element_path: str | None = None
    tag: str | None = None
    property_name: str | None = None
    raw_message: str = ""

    @property
    def has_parsed_fields(self) -> bool:
        return bool(self.feishu_code or self.element_path or self.property_name)


def _normalize_feishu_error_path(raw_path: str) -> tuple[str | None, str | None]:
    cleaned = raw_path.strip().rstrip(".,;；")
    if not cleaned:
        return None, None
    tag_match = _FEISHU_PATH_TAG_RE.search(cleaned)
    tag = tag_match.group(1).strip() if tag_match else None
    without_tag = _FEISHU_PATH_TAG_RE.sub("", cleaned).strip()
    if "->" not in without_tag:
        return without_tag or None, tag

    parts = [p.strip() for p in _FEISHU_ROOT_ARROW_RE.split(without_tag) if p.strip()]
    if parts and parts[0].upper() == "ROOT":
        parts = parts[1:]
    if not parts:
        return without_tag or None, tag

    out = ""
    for part in parts:
        if part.startswith("["):
            out += part
        elif out:
            out += f".{part}"
        else:
            out = part
    return out or None, tag


def _clean_raw_error_text(raw: str, max_chars: int = MAX_RAW_REJECTION_CHARS) -> str:
    compact = re.sub(r"\s+", " ", str(raw or "")).strip()
    if len(compact) <= max_chars:
        return compact
    return compact[: max(0, max_chars - 1)].rstrip() + "…"


def parse_feishu_rejection_error(error_message: str | None) -> FeishuRejectionDetail:
    """Extract Feishu error code, element path, tag, and property from error text."""
    raw_full = str(error_message or "").strip()
    cleaned_raw = _clean_raw_error_text(raw_full)
    if not raw_full:
        return FeishuRejectionDetail(raw_message="")

    feishu_code: str | None = None
    search_text = raw_full

    # Handle JSON-encoded error payloads from formatFeishuApiError
    if raw_full.startswith("{") and raw_full.endswith("}"):
        try:
            parsed_json = json.loads(raw_full)
        except ValueError:
            parsed_json = None
        if isinstance(parsed_json, Mapping):
            raw_code = parsed_json.get("feishu_code") or parsed_json.get("code")
            if isinstance(raw_code, int) and raw_code > 0:
                feishu_code = str(raw_code)
            elif isinstance(raw_code, str) and raw_code.strip().isdigit():
                feishu_code = raw_code.strip()
            msg_parts = [
                str(parsed_json.get(k) or "").strip()
                for k in ("feishu_msg", "message", "msg")
                if str(parsed_json.get(k) or "").strip()
            ]
            if msg_parts:
                search_text = " ".join(msg_parts)

    if feishu_code is None:
        m = (
            _FEISHU_CODE_LABELED_RE.search(search_text)
            or _FEISHU_CODE_BRACKET_RE.search(search_text)
            or _FEISHU_KNOWN_NUMERIC_CODE_RE.search(search_text)
        )
        if m:
            feishu_code = m.group(1)

    prop_match = _FEISHU_PROPERTY_RE.search(search_text)
    property_name = prop_match.group(1).strip() if prop_match else None

    element_path: str | None = None
    tag: str | None = None
    path_match = _FEISHU_PATH_RE.search(search_text)
    if path_match:
        raw_path_segment = path_match.group(1)
        # Trim trailing sibling fields if any follow on the same line
        raw_path_segment = re.split(
            r",\s*(?:property|field|code|feishu_code|msg|error)\s*[:=]",
            raw_path_segment,
            maxsplit=1,
            flags=re.IGNORECASE,
        )[0]
        element_path, tag = _normalize_feishu_error_path(raw_path_segment)

    return FeishuRejectionDetail(
        feishu_code=feishu_code,
        element_path=element_path,
        tag=tag,
        property_name=property_name,
        raw_message=cleaned_raw,
    )


def format_feishu_rejection_reason(error_message: str | None) -> str:
    """Format parsed Feishu rejection details for failure alerts; fall back to raw text."""
    detail = parse_feishu_rejection_error(error_message)
    if not detail.raw_message:
        return ""

    parts: list[str] = []
    if detail.feishu_code:
        parts.append(f"飞书错误码={detail.feishu_code}")
    if detail.element_path:
        path_part = f"路径={detail.element_path}"
        if detail.tag:
            path_part += f"(tag={detail.tag})"
        parts.append(path_part)
    if detail.property_name:
        parts.append(f"属性={detail.property_name}")

    if not parts:
        return f"飞书返回: {detail.raw_message}"
    if not detail.element_path and not detail.property_name:
        parts.append(f"原文={detail.raw_message}")
    return ", ".join(parts)


def log_feishu_card_rejection(
    *,
    profile: str,
    error_message: str | None,
    error_code: str | None = None,
    execution_id: str | None = None,
    target: str | None = None,
) -> FeishuRejectionDetail:
    """Emit one structured diagnostic log entry when Feishu rejects a report card."""
    detail = parse_feishu_rejection_error(error_message)
    effective_code = detail.feishu_code or (str(error_code or "").strip() or None)
    record: dict[str, Any] = {
        "event": "feishu_card_rejected",
        "profile": str(profile or "").strip(),
        "feishu_code": effective_code,
        "path": detail.element_path,
        "tag": detail.tag,
        "property": detail.property_name,
        "error_code": str(error_code or "").strip() or None,
        "execution_id": str(execution_id or "").strip() or None,
        "target": str(target or "").strip() or None,
        "raw_error": detail.raw_message,
    }
    logger.warning(
        "feishu_card_rejected %s",
        json.dumps(record, ensure_ascii=False),
        extra=record,
    )
    return detail


__all__ = [
    "BODY_ALLOWED_CHILD_TAGS",
    "BODY_ALLOWED_PROPERTIES",
    "CARD_ROOT_ALLOWED_PROPERTIES",
    "CardValidationError",
    "FEISHU_CARD_MAX_BYTES",
    "FEISHU_CARD_MAX_ELEMENTS",
    "FeishuRejectionDetail",
    "TAG_RULES",
    "TagRule",
    "format_feishu_rejection_reason",
    "format_validation_errors_summary",
    "log_feishu_card_rejection",
    "parse_feishu_rejection_error",
    "validate_feishu_card",
    "validate_feishu_cards",
]
