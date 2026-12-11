"""The backend Feishu card renderer matches the data-asset script it replaced.

``batch3_messages`` (semi-rescue card) used to load ``markdown_to_card_elements``
from ``scripts/dalton/data_assets/scripts/feishu_send_card.py``. It now calls
``src.dalton.channels.feishu.cards.markdown_to_card_elements``. ``_old_markdown_to_card_elements``
below is the script function copied verbatim. Its helpers (``content_to_elements``,
``auto_infer_tag`` and the two title patterns) are code-identical in both files, so the
test binds them from ``src.dalton.channels.feishu.cards``.
"""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path
from typing import Any

import pytest

from src.dalton.channels.feishu.cards import (
    COLLAPSIBLE_SUFFIX_RE,
    NOTATION_SECTION_RE,
    auto_infer_tag,
    content_to_elements,
    markdown_to_card_elements,
)


def _old_markdown_to_card_elements(markdown: str, title: str, subtitle: str = "",
                                   header_template: str = "indigo",
                                   tag: str = "", tag_color: str = "") -> dict[str, Any]:
    sections: list[dict[str, Any]] = []
    current_section = {"title": "", "content": []}

    def flush_current_section() -> None:
        nonlocal current_section
        content = current_section["content"]
        while content and not content[0].strip():
            content.pop(0)
        while content and not content[-1].strip():
            content.pop()
        section_title = str(current_section["title"] or "").strip()
        is_duplicate_card_title = bool(
            section_title and not content and title.strip().startswith(section_title)
        )
        if content or (section_title and not is_duplicate_card_title):
            sections.append(current_section)
        current_section = {"title": "", "content": []}

    lines = markdown.strip().split('\n')
    i = 0
    extracted_subtitle = ""

    while i < len(lines):
        line = lines[i]

        if line.startswith('# ') and not line.startswith('## '):
            if not subtitle and i + 1 < len(lines) and lines[i + 1].startswith('> '):
                extracted_subtitle = lines[i + 1][2:].strip()
                i += 2
                continue
            i += 1
            continue

        heading = re.match(r'^#{2,4}\s+(.+?)\s*$', line)
        if heading:
            flush_current_section()
            current_section = {
                "title": heading.group(1),
                "content": []
            }
            i += 1
            continue

        current_section["content"].append(line)
        i += 1

    flush_current_section()

    effective_subtitle = subtitle or extracted_subtitle

    header: dict[str, Any] = {
        "title": {
            "tag": "plain_text",
            "content": title
        },
        "template": header_template or "indigo"
    }
    if effective_subtitle:
        header["subtitle"] = {
            "tag": "plain_text",
            "content": effective_subtitle
        }

    if tag:
        header["text_tag_list"] = [{
            "tag": "text_tag",
            "text": {"tag": "plain_text", "content": tag},
            "color": tag_color or "blue"
        }]
    else:
        inferred = auto_infer_tag(title)
        if inferred:
            header["text_tag_list"] = [{
                "tag": "text_tag",
                "text": {"tag": "plain_text", "content": inferred[0]},
                "color": tag_color or inferred[1]
            }]

    elements: list[dict[str, Any]] = []
    titled_sections = [s for s in sections if s["title"]]

    if not titled_sections:
        elements.extend(content_to_elements(markdown.strip()))
    else:
        for section in sections:
            sec_title = section["title"].strip()
            if not sec_title:
                continue

            section_text = '\n'.join(section["content"]).strip()

            if NOTATION_SECTION_RE.match(sec_title):
                if elements and elements[-1].get("tag") != "hr":
                    elements.append({"tag": "hr"})
                notation_lines = [
                    f"<font color='grey'>{ln}</font>" if ln.strip() else ""
                    for ln in f"**{sec_title}**\n{section_text}".splitlines()
                ]
                elements.append({
                    "tag": "markdown",
                    "text_size": "notation",
                    "content": "\n".join(notation_lines)
                })
                continue

            is_collapsible = bool(COLLAPSIBLE_SUFFIX_RE.search(sec_title)) or sec_title.startswith(("例行披露", "长尾"))
            if is_collapsible:
                if elements and elements[-1].get("tag") != "hr":
                    elements.append({"tag": "hr"})
                clean_title = COLLAPSIBLE_SUFFIX_RE.sub("", sec_title).strip()
                inner_elements = content_to_elements(section_text)
                elements.append({
                    "tag": "collapsible_panel",
                    "expanded": False,
                    "header": {
                        "title": {
                            "tag": "markdown",
                            "content": f"**{clean_title}**"
                        },
                        "vertical_align": "center",
                        "padding": "4px 8px 4px 8px",
                        "icon": {
                            "tag": "standard_icon",
                            "token": "down-small-ccm_outlined",
                            "size": "12px 12px"
                        },
                        "icon_position": "right",
                        "icon_expanded_angle": -180
                    },
                    "border": {"color": "grey", "corner_radius": "6px"},
                    "vertical_spacing": "6px",
                    "padding": "8px 8px 8px 8px",
                    "elements": inner_elements
                })
                continue

            section_content = f"**{sec_title}**\n\n{section_text}"
            elements.extend(content_to_elements(section_content))
            elements.append({"tag": "hr"})

        while elements and elements[-1].get("tag") == "hr":
            elements.pop()

    return {
        "schema": "2.0",
        "config": {
            "wide_screen_mode": True,
            "update_multi": True
        },
        "header": header,
        "body": {
            "direction": "vertical",
            "vertical_spacing": "8px",
            "elements": elements
        }
    }


_TABLE = "| 代码 | 收盘 | 涨跌 |\n|---|---:|---:|\n" + "\n".join(
    f"| T{i:03d} | {100 + i}.00 | {i % 7 - 3:+d}% |" for i in range(60)
)

_CASES: list[tuple[str, dict[str, Any]]] = [
    ("正文一行\nIMG:charts/am.png\n", {"title": "半导体环境追踪早报｜🟢 观望",
                                     "subtitle": "11/11 08:00 香港｜美股截至 11/10 收盘",
                                     "header_template": "green", "tag": "半导体", "tag_color": "indigo"}),
    ("", {"title": "空白"}),
    ("   \n\n  ", {"title": "只有空白"}),
    ("# 文档标题\n> 自动副标题\n\n## 要点\n- 一\n- 二\n", {"title": "晨报"}),
    ("# 文档标题\n> 不采用的副标题\n\n## 要点\n正文", {"title": "晨报", "subtitle": "调用方副标题"}),
    ("## 晨报\n\n## 市场\n涨了\n\n## 来源\nA\n\nB", {"title": "晨报 12/09"}),
    ("## 市场\n涨了\n## 📝 口径说明\n口径一\n## 例行披露 · 3 家\n| a | b |\n|---|---|\n| 1 | 2 |\n"
     "## 长尾公司\n内容\n## 明细（折叠）\n折叠内容\n## 其他（点击展开）\nIMG:/tmp/x.png\n尾行",
     {"title": "周度 Tracking"}),
    ("### 三级标题\n内容\n#### 四级标题\n更多\n##### 五级不算标题\n", {"title": "盘前提醒"}),
    ("没有任何标题的正文\n\n第二段\nIMG:/abs/chart.png\n第三段", {"title": "市场晨报"}),
    ("## 大表\n" + _TABLE + "\n\n## 长段\n" + ("很长的一段文字。" * 400), {"title": "数据看板", "tag": "数据"}),
    ("## 代码块\n```python\nprint('## 不是标题')\n```\n\n> 引用\n> | x | y |\n> |---|---|\n> | 1 | 2 |",
     {"title": "备忘", "header_template": "", "tag": "", "tag_color": "orange"}),
    ("## 说明\n\n\n## 免责声明\n仅供参考", {"title": "说明"}),
]


@pytest.mark.parametrize(("markdown", "kwargs"), _CASES)
def test_backend_feishu_card_renderer_matches_old_script(markdown: str, kwargs: dict[str, Any]) -> None:
    assert markdown_to_card_elements(markdown, **kwargs) == _old_markdown_to_card_elements(markdown, **kwargs)


def test_continued_notation_heading_is_the_only_known_difference() -> None:
    """The backend renders ``来源（续）`` as a notation block; the script rendered it as a normal section.

    Authored Markdown (for example the semi-rescue ``card.md``) does not write ``（续）`` headings;
    only the backend's own card splitter adds that suffix.
    """
    markdown = "## 市场\n涨了\n## 来源（续）\n某数据库"
    new = markdown_to_card_elements(markdown, "晨报")
    old = _old_markdown_to_card_elements(markdown, "晨报")
    assert new["header"] == old["header"]
    assert new["body"]["elements"][-1]["text_size"] == "notation"
    assert "text_size" not in old["body"]["elements"][-1]


_SEMI_SCRIPT = (
    Path(__file__).resolve().parents[3] / "scripts" / "dalton" / "data_assets" / "scripts" / "semi_rescue_alert.py"
)


def _semi_markdown(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, layout: str, slot: str) -> str:
    """Card Markdown from the real semi-rescue generator, fed synthetic indicator data."""
    monkeypatch.setenv("DALTON_DATA_TASK_WORKSPACE", str(tmp_path))
    spec = importlib.util.spec_from_file_location(f"semi_rescue_alert_parity_{layout}_{slot}", _SEMI_SCRIPT)
    assert spec is not None and spec.loader is not None
    semi = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(semi)
    inds = [
        semi.ind("arr_anthropic", "基本面", "Anthropic ARR", "G", "US$80B", "≥75B", "<60B",
                 raw={"short": "80B", "next": "12 月中旬"}),
        semi.ind("arr_openai", "基本面", "OpenAI ARR", "Y", "US$30B", "≥35B", "<25B",
                 raw={"short": "30B", "next": "12 月底"}),
        semi.ind("smh_ma", "价格", "SMH 50 日线", "R", "-2.0%", "站上", "跌破"),
        semi.ind("hy", "融资", "高收益利差", "G", "3.1%", "<3.2%", ">3.5%"),
        semi.ind("tnx", "宏观", "十年期收益率", "NA", "—", "<4%", ">4.5%"),
        semi.ind("pb", "仓位", "PB 杠杆", "Y", "68%", "<60%", ">75%"),
        semi.ind("hbm", "基本面", "HBM 价格", "G", "+5%", "上调", "下调", note="11/05 渠道调研", manual=True),
    ]
    vd = {"emoji": "🟡", "text": "观望", "g": 2, "y": 2, "r": 1, "na": 1, "score": 1, "met": 2,
          "n_cond": 4, "n_root": 2, "root_met": 1, "conf_met": 1, "conf_missing": 1,
          "short_term": "短线反弹", "market_moves": {"smh": 2.1, "sox": 1.5}, "state_text": "仍需确认"}
    conds = [("Anthropic ARR", True, "80B"), ("OpenAI ARR", False, "30B"),
             ("SMH 站上 50 日线", None, "缺数据"), ("信用利差收窄", True, "3.1%")]
    flips = [{"from": "R", "to": "G", "name": f"指标{i}", "better": i % 2 == 0, "pv": "1", "nv": "2"}
             for i in range(6)]
    extra = {
        "smh": {"close": 250.3, "floor": 230.0, "to_floor": 8.8},
        "key_events": [
            {"dd": 3, "tbd": False, "when": "11/19", "short": "英伟达财报", "tag": "财报",
             "head": "英伟达财报 11/19", "rescue": "指引上调", "bad": "指引下调", "result": ""},
            {"dd": -2, "tbd": False, "when": "11/05", "short": "AMD 财报", "tag": "财报",
             "head": "AMD 财报 11/05", "rescue": "数据中心超预期", "bad": "低于预期", "result": "结果：超预期"},
        ],
        "reactions": [{"ticker": "NVDA", "ex": 3.2, "day": "2026-11-01"}, {"ticker": "AMD", "ex": -1.4, "day": "2026-11-05"}],
        "last_day": "2026-11-10",
        "news": None,
    }
    builder = semi.build_markdown_compact if layout == "compact" else semi.build_markdown
    return builder(
        {"anchors": {"smh_floor_label": "4 月低点"}}, slot, inds, vd, conds, flips, "11/10 20:00",
        ["亚洲收盘：台积电 +1%｜三星 -2%（今天财报）｜日经 休市"],
        ["11/19 英伟达财报", "11/13 CPI", "11/20 美光财报"],
        [{"name": "NVDA", "form": "10-Q", "date": "2026-11-01", "meaning": "季报"}, {"name": "AMD", "meaning": "暂无新文件"}],
        extra, [f"charts/{slot}_{i}.png" for i in range(6)], ["FRED 超时"], "11/11 08:00",
    )


@pytest.mark.parametrize(("layout", "slot"), [("compact", "am"), ("compact", "pm"), ("full", "am")])
def test_semi_rescue_generator_card_matches_old_script(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, layout: str, slot: str
) -> None:
    markdown = _semi_markdown(monkeypatch, tmp_path, layout, slot)
    kwargs = {"title": "半导体环境追踪早报｜🟡 观望", "subtitle": "11/11 08:00 香港｜美股截至 11/10 收盘",
              "header_template": "yellow", "tag": "半导体", "tag_color": "indigo"}
    new = markdown_to_card_elements(markdown, **kwargs)
    assert new == _old_markdown_to_card_elements(markdown, **kwargs)
    tags = [el.get("tag") for el in new["body"]["elements"]]
    assert "markdown" in tags
    if slot == "am":  # the generator puts charts in the morning card only
        assert "__img__" in json.dumps(new)
    if layout == "compact":
        assert "collapsible_panel" in tags
