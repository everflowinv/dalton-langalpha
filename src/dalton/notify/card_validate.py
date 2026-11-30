"""Feishu Card JSON 2.0 pre-submission validator and rejection error parser.

Shared layer module (profile/capability agnostic): validates normalized Feishu
Schema 2.0 cards before ``automation_report`` saves or dispatches them, and
parses Feishu rejection messages for failure alerts and structured diagnostics.

Design principle: only block constructs known to be rejected by Feishu
(known-disallowed properties, missing required properties, documented forbidden
container nesting, and card size/element ceilings). Unlisted properties are
allowed so valid Schema 2.0 extensions are never falsely blocked.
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

# Tags allowed as top-level body elements in Feishu Card JSON 2.0.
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

# Documented Feishu Card JSON 2.0 container nesting prohibitions:
# column / collapsible_panel / interactive_container / form only forbid nesting
# table and form (all other body components are permitted).
_CONTAINER_FORBIDDEN_CHILD_TAGS = frozenset({"table", "form"})
_COLUMN_FORBIDDEN_CHILD_TAGS = _CONTAINER_FORBIDDEN_CHILD_TAGS
_COLLAPSIBLE_PANEL_FORBIDDEN_CHILD_TAGS = _CONTAINER_FORBIDDEN_CHILD_TAGS
_INTERACTIVE_CONTAINER_FORBIDDEN_CHILD_TAGS = _CONTAINER_FORBIDDEN_CHILD_TAGS
_FORM_FORBIDDEN_CHILD_TAGS = _CONTAINER_FORBIDDEN_CHILD_TAGS

COLUMN_ALLOWED_CHILD_TAGS = BODY_ALLOWED_CHILD_TAGS - _COLUMN_FORBIDDEN_CHILD_TAGS
COLLAPSIBLE_PANEL_ALLOWED_CHILD_TAGS = (
    BODY_ALLOWED_CHILD_TAGS - _COLLAPSIBLE_PANEL_FORBIDDEN_CHILD_TAGS
)
INTERACTIVE_CONTAINER_ALLOWED_CHILD_TAGS = (
    BODY_ALLOWED_CHILD_TAGS - _INTERACTIVE_CONTAINER_FORBIDDEN_CHILD_TAGS
)
FORM_ALLOWED_CHILD_TAGS = BODY_ALLOWED_CHILD_TAGS - _FORM_FORBIDDEN_CHILD_TAGS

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

    Uses a blocklist (``disallowed_properties``) rather than an allowlist so
    unlisted Feishu properties are always permitted.
    """

    label_zh: str
    disallowed_properties: frozenset[str] = frozenset()
    required_properties: frozenset[str] = frozenset()
    required_any_of: tuple[frozenset[str], ...] = ()
    allowed_child_tags: frozenset[str] | None = None
    forbidden_child_tags: frozenset[str] = frozenset()
    child_list_keys: tuple[str, ...] = ()
    property_hints: Mapping[str, str] = field(default_factory=dict)


# Central rule table keyed by tag. Add new known-invalid properties or nesting rules here.
TAG_RULES: dict[str, TagRule] = {
    "header": TagRule(
        label_zh="卡片标题栏",
        required_properties=frozenset({"title"}),
    ),
    "markdown": TagRule(
        label_zh="Markdown 文本",
        disallowed_properties=frozenset({"text"}),
        required_any_of=(frozenset({"content", "i18n_content"}),),
        property_hints={
            "text": "markdown 元素使用 content（或 i18n_content）放正文，不支持 text 属性，请把 text 改成 content。",
        },
    ),
    "div": TagRule(
        label_zh="文本块",
        disallowed_properties=frozenset({"content"}),
        property_hints={
            "content": 'div 元素不支持直接写 content，请把文字放到 text（如 {"tag": "plain_text", "content": "..."}）里，或直接改用 markdown 元素。',
        },
    ),
    "hr": TagRule(
        label_zh="分割线",
        disallowed_properties=frozenset(
            {
                "content",
                "text",
                "elements",
                "fields",
                "actions",
                "columns",
                "rows",
                "title",
                "subtitle",
                "url",
                "img_key",
            }
        ),
        allowed_child_tags=frozenset(),
        property_hints={
            "content": "分割线不能带文字，请删掉 content，或改用 markdown 元素放文字。",
            "text": "分割线不能带文字，请删掉 text，或改用 markdown 元素放文字。",
        },
    ),
    "column_set": TagRule(
        label_zh="分栏容器",
        required_properties=frozenset({"columns"}),
        allowed_child_tags=frozenset({"column"}),
        child_list_keys=("columns",),
    ),
    "column": TagRule(
        label_zh="分栏列",
        required_properties=frozenset({"elements"}),
        allowed_child_tags=COLUMN_ALLOWED_CHILD_TAGS,
        forbidden_child_tags=_COLUMN_FORBIDDEN_CHILD_TAGS,
        child_list_keys=("elements",),
    ),
    "img": TagRule(
        label_zh="图片",
        disallowed_properties=frozenset({"url", "src"}),
        required_any_of=(frozenset({"img_key", "i18n_img_key"}),),
        property_hints={
            "url": "img 元素不支持直接写外部 url，必须传已上传的 img_key（或 i18n_img_key）；如果要放网页链接，请改用 markdown 链接。",
            "src": "img 元素不支持 src，必须传已上传的 img_key（或 i18n_img_key）；如果要放网页链接，请改用 markdown 链接。",
        },
    ),
    "note": TagRule(
        label_zh="备注栏",
        required_properties=frozenset({"elements"}),
        allowed_child_tags=_NOTE_CHILD_TAGS,
        child_list_keys=("elements",),
    ),
    "action": TagRule(
        label_zh="操作栏",
        required_properties=frozenset({"actions"}),
        allowed_child_tags=_ACTION_CHILD_TAGS,
        child_list_keys=("actions",),
    ),
    "button": TagRule(
        label_zh="按钮",
        disallowed_properties=frozenset({"content"}),
        required_any_of=(frozenset({"text", "icon"}),),
        property_hints={
            "content": 'button 元素用 text（如 {"tag": "plain_text", "content": "..."}）放按钮文字，不支持 content 属性。',
        },
    ),
    "table": TagRule(
        label_zh="表格",
        required_properties=frozenset({"columns", "rows"}),
    ),
    "chart": TagRule(
        label_zh="图表",
        required_properties=frozenset({"chart_spec"}),
    ),
    "collapsible_panel": TagRule(
        label_zh="折叠面板",
        required_properties=frozenset({"elements"}),
        allowed_child_tags=COLLAPSIBLE_PANEL_ALLOWED_CHILD_TAGS,
        forbidden_child_tags=_COLLAPSIBLE_PANEL_FORBIDDEN_CHILD_TAGS,
        child_list_keys=("elements",),
    ),
    "interactive_container": TagRule(
        label_zh="交互容器",
        required_properties=frozenset({"elements"}),
        allowed_child_tags=INTERACTIVE_CONTAINER_ALLOWED_CHILD_TAGS,
        forbidden_child_tags=_INTERACTIVE_CONTAINER_FORBIDDEN_CHILD_TAGS,
        child_list_keys=("elements",),
    ),
    "form": TagRule(
        label_zh="表单容器",
        required_properties=frozenset({"name", "elements"}),
        allowed_child_tags=FORM_ALLOWED_CHILD_TAGS,
        forbidden_child_tags=_FORM_FORBIDDEN_CHILD_TAGS,
        child_list_keys=("elements",),
    ),
    "plain_text": TagRule(
        label_zh="纯文本",
        required_any_of=(frozenset({"content", "i18n_content", "i18n"}),),
    ),
    "lark_md": TagRule(
        label_zh="Markdown 文本",
        required_any_of=(frozenset({"content", "i18n_content", "i18n"}),),
    ),
    "text_tag": TagRule(
        label_zh="标题标签",
        required_properties=frozenset({"text"}),
    ),
    "standard_icon": TagRule(
        label_zh="标准图标",
        required_properties=frozenset({"token"}),
    ),
    "custom_icon": TagRule(
        label_zh="自定义图标",
        required_any_of=(frozenset({"img_key", "i18n_img_key"}),),
    ),
    # Other official Card 2.0 components: permissive on properties.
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
                    f"{_loc_prefix(card_index, path)} 必须是文本对象"
                    '（如 {"tag": "plain_text", "content": "..."}）。'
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
        _check_properties(
            node, rule=rule, card_index=card_index, path=path, tag=tag, errors=errors
        )
    if "content" in node and node.get("content") is not None and not isinstance(node.get("content"), str):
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
    if rule.disallowed_properties:
        for key in node:
            if isinstance(key, str) and key in rule.disallowed_properties:
                hint = rule.property_hints.get(key)
                if hint:
                    msg = f"{_loc_prefix(card_index, path, tag)}不支持 {key} 属性。{hint}"
                else:
                    msg = f"{_loc_prefix(card_index, path, tag)}不支持 {key} 属性，请删掉 {key}。"
                errors.append(
                    CardValidationError(
                        card_index=card_index,
                        path=path,
                        tag=tag,
                        issue="disallowed_property",
                        property=key,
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

    for group in rule.required_any_of:
        if not any(k in node and node.get(k) is not None for k in group):
            ordered = sorted(group)
            primary = ordered[0]
            choices = " 或 ".join(ordered)
            errors.append(
                CardValidationError(
                    card_index=card_index,
                    path=path,
                    tag=tag,
                    issue="missing_required",
                    property=primary,
                    message=f"{_loc_prefix(card_index, path, tag)}缺少必填属性（需提供 {choices}）。",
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
    parent_tag: str | None = None,
    forbidden_tags: frozenset[str] = frozenset(),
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
        if parent_tag and tag in forbidden_tags:
            hint = f"{parent_tag} 内不能嵌套 {tag}，请把 {tag} 移到卡片 body.elements 顶层。"
        elif tag == "column":
            hint = "column 只能放在 column_set.columns 里面，不能直接放在当前容器中。"
        elif tag == "header":
            hint = "header 只能放在卡片顶层，不能放进 body.elements 里面。"
        elif tag == "text_tag":
            hint = "text_tag 只能放在 header.text_tag_list 里面。"
        else:
            common = sorted(
                allowed_tags
                & {
                    "markdown",
                    "div",
                    "hr",
                    "column_set",
                    "collapsible_panel",
                    "img",
                    "note",
                    "action",
                    "button",
                    "table",
                    "chart",
                    "column",
                    "plain_text",
                    "lark_md",
                }
            )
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
        if (
            "content" in raw_el
            and raw_el.get("content") is not None
            and not isinstance(raw_el.get("content"), str)
        ):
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
        if (
            "img_key" in raw_el
            and raw_el.get("img_key") is not None
            and not isinstance(raw_el.get("img_key"), str)
        ):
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
            if (
                list_prop in raw_el
                and raw_el.get(list_prop) is not None
                and not isinstance(raw_el.get(list_prop), list)
            ):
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
        if (
            "chart_spec" in raw_el
            and raw_el.get("chart_spec") is not None
            and not isinstance(raw_el.get("chart_spec"), Mapping)
        ):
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
        child_allowed = (
            rule.allowed_child_tags
            if rule.allowed_child_tags is not None
            else BODY_ALLOWED_CHILD_TAGS
        )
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
                    parent_tag=tag,
                    forbidden_tags=rule.forbidden_child_tags,
                    errors=errors,
                )


def _count_card_elements(elements: Sequence[Any]) -> int:
    """Count card elements matching gateway ``countCardBodyElements`` (top-level + ``action.actions``)."""
    total = len(elements)
    for raw_el in elements:
        if not isinstance(raw_el, Mapping):
            continue
        raw_tag = raw_el.get("tag")
        tag = raw_tag.strip().lower() if isinstance(raw_tag, str) else ""
        if tag == "action" and isinstance(raw_el.get("actions"), list):
            total += len(raw_el["actions"])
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
                    f'（当前为 {schema_val!r}），请把顶层 schema 设为 "2.0"。'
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
                message=f"第 {card_index} 张卡缺少 body 对象（Schema 2.0 必须包含 body.elements 列表）。",
            )
        )
    else:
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
    except (TypeError, ValueError, UnicodeEncodeError):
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

_FEISHU_EXPLICIT_CODE_RE = re.compile(
    r"\bfeishu[_\s-]?code[\"']?\s*[:=]\s*[\"']?(\d{5,9})[\"']?",
    re.IGNORECASE,
)
_FEISHU_CODE_LABELED_RE = re.compile(
    r"(?:err[_\s-]?code|error[_\s-]?code|code)[\"']?\s*[:=]\s*[\"']?(\d{5,9})[\"']?",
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


def sanitize_rejection_error_text(
    raw: Any,
    max_chars: int = MAX_RAW_REJECTION_CHARS,
) -> str:
    """Return UTF-8/JSONB-safe, single-line, length-capped error text (strips NUL and lone surrogates)."""
    safe_utf8 = (
        str(raw or "")
        .replace("\x00", "")
        .encode("utf-8", errors="replace")
        .decode("utf-8")
    )
    compact = re.sub(r"\s+", " ", safe_utf8).strip()
    if len(compact) <= max_chars:
        return compact
    return compact[: max(0, max_chars - 1)].rstrip() + "…"


def _clean_optional_code(value: Any) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return str(value) if value > 0 else None
    cleaned = sanitize_rejection_error_text(value, max_chars=32)
    return cleaned if cleaned else None


def _normalize_feishu_error_path(raw_path: str) -> tuple[str | None, str | None]:
    cleaned = sanitize_rejection_error_text(raw_path, max_chars=256).rstrip(".,;；")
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


def parse_feishu_rejection_error(
    error_message: str | None,
    *,
    feishu_code: str | int | None = None,
) -> FeishuRejectionDetail:
    """Extract Feishu error code, element path, tag, and property from error text.

    An explicit ``feishu_code`` argument or labeled ``feishu_code=...`` tag
    always takes precedence over other numbers in the text. Never raises: any
    unexpected parse error degrades to the sanitized raw message.
    """
    explicit_code = _clean_optional_code(feishu_code)
    cleaned_raw = sanitize_rejection_error_text(error_message)
    raw_full = str(error_message or "").strip()
    if not raw_full:
        return FeishuRejectionDetail(feishu_code=explicit_code, raw_message="")

    try:
        resolved_code: str | None = explicit_code
        search_text = raw_full

        # Handle JSON-encoded error payloads from formatFeishuApiError
        if raw_full.startswith("{") and raw_full.endswith("}"):
            try:
                parsed_json = json.loads(raw_full)
            except (ValueError, RecursionError, TypeError):
                parsed_json = None
            if isinstance(parsed_json, Mapping):
                if resolved_code is None:
                    raw_code = parsed_json.get("feishu_code") or parsed_json.get("code")
                    if isinstance(raw_code, int) and not isinstance(raw_code, bool) and raw_code > 0:
                        resolved_code = str(raw_code)
                    elif isinstance(raw_code, str) and raw_code.strip().isdigit():
                        resolved_code = raw_code.strip()
                msg_parts = [
                    sanitize_rejection_error_text(parsed_json.get(k), max_chars=500)
                    for k in ("feishu_msg", "message", "msg")
                    if str(parsed_json.get(k) or "").strip()
                ]
                if msg_parts:
                    search_text = " ".join(msg_parts)

        search_text = (
            search_text.replace("\x00", "")
            .encode("utf-8", errors="replace")
            .decode("utf-8")
        )

        if resolved_code is None:
            m = (
                _FEISHU_EXPLICIT_CODE_RE.search(search_text)
                or _FEISHU_CODE_LABELED_RE.search(search_text)
                or _FEISHU_CODE_BRACKET_RE.search(search_text)
                or _FEISHU_KNOWN_NUMERIC_CODE_RE.search(search_text)
            )
            if m:
                resolved_code = m.group(1)

        prop_match = _FEISHU_PROPERTY_RE.search(search_text)
        property_name = (
            sanitize_rejection_error_text(prop_match.group(1), max_chars=128)
            if prop_match
            else None
        ) or None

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
            feishu_code=resolved_code,
            element_path=element_path,
            tag=tag,
            property_name=property_name,
            raw_message=cleaned_raw,
        )
    except Exception:
        return FeishuRejectionDetail(
            feishu_code=explicit_code,
            raw_message=cleaned_raw,
        )


def format_feishu_rejection_reason(
    error_message: str | None,
    *,
    feishu_code: str | int | None = None,
) -> str:
    """Format parsed Feishu rejection details for failure alerts; never raises."""
    try:
        detail = parse_feishu_rejection_error(error_message, feishu_code=feishu_code)
        if not detail.raw_message and not detail.feishu_code:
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
        complete_parse = bool(
            detail.feishu_code and detail.element_path and detail.property_name
        )
        if not complete_parse and detail.raw_message:
            parts.append(f"原文={detail.raw_message}")
        return ", ".join(parts)
    except Exception:
        try:
            fallback = sanitize_rejection_error_text(error_message)
        except Exception:
            # Never let error-text cleanup stop the owner alert.
            fallback = ""
        return f"飞书返回: {fallback}" if fallback else "飞书拒收（错误原文无法解析）"


def log_feishu_card_rejection(
    *,
    profile: str,
    error_message: str | None,
    feishu_code: str | int | None = None,
    error_code: str | None = None,
    execution_id: str | None = None,
    target: str | None = None,
) -> FeishuRejectionDetail:
    """Emit one structured diagnostic log entry when Feishu rejects a report card."""
    detail = parse_feishu_rejection_error(error_message, feishu_code=feishu_code)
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
    "COLLAPSIBLE_PANEL_ALLOWED_CHILD_TAGS",
    "COLUMN_ALLOWED_CHILD_TAGS",
    "CardValidationError",
    "FEISHU_CARD_MAX_BYTES",
    "FEISHU_CARD_MAX_ELEMENTS",
    "FORM_ALLOWED_CHILD_TAGS",
    "FeishuRejectionDetail",
    "INTERACTIVE_CONTAINER_ALLOWED_CHILD_TAGS",
    "TAG_RULES",
    "TagRule",
    "format_feishu_rejection_reason",
    "format_validation_errors_summary",
    "log_feishu_card_rejection",
    "parse_feishu_rejection_error",
    "sanitize_rejection_error_text",
    "validate_feishu_card",
    "validate_feishu_cards",
]
