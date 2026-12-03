"""System-generated Dalton Data Map builder and daily PostgreSQL cache coordinator.

Multi-worker rule:
- Never store health or rendered data map state in module-level variables across turns.
- Durable truth lives in PostgreSQL (`dalton_data_source_health` and `dalton_data_map_scoped_cache`).
- A `ContextVar` carries the turn's pre-fetched markdown from async graph construction into
  synchronous Jinja2 rendering within the same turn; when absent, on cache miss, or when
  PostgreSQL is unreachable/slow, rendering falls back to the static `"未体检"` data map
  from `sources.yaml` without rebuilding or writing to PostgreSQL on the turn path.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
import contextvars
from datetime import date, datetime
import logging
from pathlib import Path
import re
from typing import Any
from zoneinfo import ZoneInfo

import yaml

from src.dalton.capabilities import (
    RESEARCH_HOST_ONLY_ROUTE_CAPABILITY_MAP,
    CapabilityId,
    effective_capabilities,
    has_any_research_connector_capability,
    has_capability,
    is_bridge_route_enabled,
    is_research_source_enabled,
)
from src.dalton.database import data_map as db_data_map

logger = logging.getLogger(__name__)

SOURCES_YAML_PATH: Path = Path(__file__).resolve().parent / "sources.yaml"
SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
MAX_DATA_MAP_TOKENS = 1500
CACHE_READ_TIMEOUT_S = 2.0

_PAREN_NOTE_RE = re.compile(r"(\([^()\n]*\)|（[^（）\n]*）)")

# Per-turn execution context only (never cross-request module cache).
_TURN_DATA_MAP_VAR: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "dalton_turn_data_map", default=None
)


def today_cache_date() -> date:
    """Return today's calendar date in `Asia/Shanghai` for daily data map caching."""
    return datetime.now(SHANGHAI_TZ).date()


def load_sources_spec(path: Path | None = None) -> dict[str, Any]:
    """Load `sources.yaml` from disk."""
    target = path or SOURCES_YAML_PATH
    raw = yaml.safe_load(target.read_text(encoding="utf-8"))
    return dict(raw) if isinstance(raw, Mapping) else {}


def estimate_data_map_tokens(markdown: str) -> int:
    """Estimate token count of `markdown` using `tiktoken` (`o200k_base`)."""
    try:
        import tiktoken

        return len(tiktoken.get_encoding("o200k_base").encode(markdown))
    except Exception:
        return max(1, len(markdown) // 2)


def _is_x_search_enabled(
    search_api: str | None = None,
    x_search_enabled: bool | None = None,
) -> bool:
    """Whether this turn mounts ``x_search``."""
    _ = search_api
    if x_search_enabled is not None:
        return bool(x_search_enabled)
    return False


def _apply_search_api_filter(
    markdown: str,
    search_api: str | None,
    x_search_enabled: bool | None = None,
) -> str:
    """Drop the ``x_search`` line when that tool is not mounted for the turn."""
    if _is_x_search_enabled(search_api, x_search_enabled):
        return markdown
    return "\n".join(
        line
        for line in markdown.splitlines()
        if not line.lstrip().startswith("- `x_search`")
    )


_TEAM_MEMORY_PRINCIPLE_CLAUSE = (
    "；`conversation_search` 仅在团队记忆开启时可用；当前是否开启以对话中的运行时说明为准"
    "——开启时问到公司或主题，先用 `conversation_search` 查团队以前的观点、假设和决定，"
    "并在答案里说明与之前看法相比有什么变化"
)


def _apply_team_memory_filter(markdown: str, team_memory_enabled: bool) -> str:
    """Filter `conversation_search` and its archive stats line when Team Memory is disabled for the turn."""
    if team_memory_enabled:
        return markdown
    filtered_lines: list[str] = []
    for line in markdown.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("- `conversation_search`") or stripped.startswith("- 归档统计："):
            continue
        if _TEAM_MEMORY_PRINCIPLE_CLAUSE in line:
            line = line.replace(_TEAM_MEMORY_PRINCIPLE_CLAUSE, "")
        filtered_lines.append(line)
    return "\n".join(filtered_lines)


def format_health_status(record: Mapping[str, Any] | None) -> str:
    """Format a source's health record into `可用` / `不可用（原因）` / `未体检`."""
    if not isinstance(record, Mapping):
        return "未体检"
    status = str(record.get("status") or "unprobed").strip().lower()
    if status == "available":
        return "可用"
    if status == "unavailable":
        reason = str(
            record.get("error_type")
            or (record.get("detail") or {}).get("reason")
            if isinstance(record.get("detail"), Mapping)
            else record.get("error_type") or ""
        ).strip()
        if not reason:
            reason = "调用失败"
        return f"不可用({reason[:32]})"
    unprobed_reason = str(
        (record.get("detail") or {}).get("reason")
        if isinstance(record.get("detail"), Mapping)
        else ""
    ).strip() or str(record.get("error_type") or "").strip()
    if unprobed_reason:
        return f"未体检({unprobed_reason[:32]})"
    return "未体检"


def _normalize_rules_text(rules: Any) -> str:
    if isinstance(rules, str):
        return "；".join(part.strip() for part in rules.splitlines() if part.strip())
    if isinstance(rules, Sequence) and not isinstance(rules, (bytes, bytearray)):
        parts = [str(item).strip() for item in rules if str(item).strip()]
        return "；".join(parts)
    return ""


def _parse_capability_requirement(raw: Any) -> tuple[CapabilityId, ...]:
    """Normalize a YAML ``capability`` / ``note_capability`` field to a tuple of ``CapabilityId``."""
    if raw is None:
        return ()
    if isinstance(raw, CapabilityId):
        return (raw,)
    if isinstance(raw, str):
        cleaned = raw.strip()
        return (CapabilityId(cleaned),) if cleaned else ()
    if isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        out: list[CapabilityId] = []
        for item in raw:
            if isinstance(item, CapabilityId):
                out.append(item)
            elif isinstance(item, str) and item.strip():
                out.append(CapabilityId(item.strip()))
        return tuple(out)
    return ()


def _capabilities_satisfied(
    raw_requirement: Any,
    active_caps: frozenset[CapabilityId],
    *,
    any_requirement: Any = None,
) -> bool:
    req = _parse_capability_requirement(raw_requirement)
    if not all(cap in active_caps for cap in req):
        return False
    any_req = _parse_capability_requirement(any_requirement)
    if any_req and not any(cap in active_caps for cap in any_req):
        return False
    return True


_ROUTE_ID_TO_SOURCE_ID: dict[str, str] = {
    "tmeet": "office",
    "gcal": "office",
    "transcript": "alphaengine",
    "cn-hk": "cnhk",
    "xueqiu": "community",
    "employee": "community",
    "last30days": "community",
    "x-timeline": "community",
}


def _normalize_excluded_sources(
    excluded_sources: frozenset[str] | set[str] | Sequence[str] | None,
) -> frozenset[str]:
    if not excluded_sources:
        return frozenset()
    return frozenset(str(s).strip().lower() for s in excluded_sources if str(s).strip())


def _is_route_excluded(route_id: str, excluded: frozenset[str]) -> bool:
    if not excluded:
        return False
    norm = str(route_id or "").strip().lower()
    if not norm:
        return False
    if norm in excluded:
        return True
    mapped = _ROUTE_ID_TO_SOURCE_ID.get(norm)
    return bool(mapped and mapped in excluded)


def _resolve_unavailable_source_note(
    item: Mapping[str, Any],
    active_caps: frozenset[CapabilityId],
    *,
    excluded_sources: frozenset[str] = frozenset(),
) -> str:
    """Resolve an ``unavailable_sources`` note according to enabled capabilities and access filters."""
    note_sources = item.get("note_sources")
    if isinstance(note_sources, Sequence) and not isinstance(note_sources, (str, bytes)):
        enabled_source_ids: list[str] = []
        for src in note_sources:
            if not isinstance(src, Mapping):
                continue
            sid = str(src.get("id") or "").strip()
            if not sid or _is_route_excluded(sid, excluded_sources):
                continue
            if _capabilities_satisfied(src.get("capability"), active_caps):
                enabled_source_ids.append(sid)
        if enabled_source_ids:
            template = str(item.get("note_template") or "").strip()
            if template:
                return template.format(sources="/".join(enabled_source_ids))
            return str(item.get("note") or "").strip()
        return str(item.get("fallback_note") or "").strip()

    if "note_capability" in item:
        if _capabilities_satisfied(item.get("note_capability"), active_caps):
            return str(item.get("note") or "").strip()
        return str(item.get("fallback_note") or "").strip()

    return str(item.get("note") or "").strip()


def _format_all_route_copy(
    yaml_entry: Mapping[str, Any],
    active_caps: frozenset[CapabilityId],
    *,
    excluded_sources: frozenset[str] = frozenset(),
) -> tuple[str, str]:
    """Return ``(rules, description)`` for the aggregate ``all`` route.

    Preserves the exact Everflow copy when every sub-source behind ``all`` is
    enabled and visible, and narrows the wording to visible enabled sub-sources
    when only a subset is active or readable by the caller.
    """
    from src.dalton.capabilities import extra_data_map_specs

    extra_all_dms = [
        spec.data_map
        for spec in extra_data_map_specs()
        if spec.data_map is not None
        and spec.data_map.include_in_all
        and not _is_route_excluded(spec.data_map.id, excluded_sources)
    ]
    full_all_pairs = (
        (CapabilityId.COMPANY_WIKI, "company-wiki"),
        (CapabilityId.SALES_NOTES, "sales-notes"),
        (CapabilityId.TMTB, "tmtb"),
        (CapabilityId.FUNDA_AI, "funda-ai"),
        (CapabilityId.ALPHAENGINE, "alphaengine"),
        (CapabilityId.GUIDEPOINT, "guidepoint"),
    )
    if all(
        cap in active_caps and not _is_route_excluded(sid, excluded_sources)
        for cap, sid in full_all_pairs
    ):
        rules = _normalize_rules_text(yaml_entry.get("rules"))
        desc = str(yaml_entry.get("description") or "").strip() or "未写说明"
        if not extra_all_dms:
            return rules, desc
        extra_ids = "+".join(dm.id for dm in extra_all_dms)
        extra_titles = "/".join(dm.title or dm.id for dm in extra_all_dms)
        if ",不含transcript" in rules:
            rules = rules.replace(",不含transcript", f"+{extra_ids},不含transcript", 1)
        elif rules:
            rules = f"{rules}+{extra_ids}"
        else:
            rules = extra_ids
        if "联搜" in desc:
            desc = desc.replace("联搜", f"/{extra_titles}联搜", 1)
        else:
            desc = f"{desc}（含{extra_titles}）"
        return rules, desc

    rule_parts: list[str] = []
    desc_parts: list[str] = []
    four_libs = (
        (CapabilityId.COMPANY_WIKI, "company-wiki", "公司资料库"),
        (CapabilityId.SALES_NOTES, "sales-notes", "销售邮件"),
        (CapabilityId.TMTB, "tmtb", "TMT总结"),
        (CapabilityId.FUNDA_AI, "funda-ai", "FUNDA AI"),
    )
    enabled_four = [
        item
        for item in four_libs
        if item[0] in active_caps and not _is_route_excluded(item[1], excluded_sources)
    ]
    if len(enabled_four) == 4:
        rule_parts.append("四库")
        desc_parts.append("四库")
    else:
        for _cap, short_id, label in enabled_four:
            rule_parts.append(short_id)
            desc_parts.append(label)
    ae_visible = CapabilityId.ALPHAENGINE in active_caps and not _is_route_excluded(
        "alphaengine", excluded_sources
    )
    if ae_visible:
        rule_parts.append("AE")
        desc_parts.append("卖方研报")
    if CapabilityId.GUIDEPOINT in active_caps and not _is_route_excluded(
        "guidepoint", excluded_sources
    ):
        rule_parts.append("GP")
        desc_parts.append("专家访谈")
    for dm in extra_all_dms:
        rule_parts.append(dm.id)
        desc_parts.append(dm.title or dm.id)

    if not rule_parts:
        return "仅覆盖当前已启用的桥接子源", "跨已启用研究子源联搜，不确定资料在哪时初筛。"

    rules_prefix = "+".join(rule_parts)
    if ae_visible:
        rules_text = f"{rules_prefix},不含transcript"
    else:
        rules_text = rules_prefix
    desc_text = f"{'/'.join(desc_parts)}联搜，不确定资料在哪时初筛。"
    return rules_text, desc_text


def merge_catalog_routes(
    *,
    catalog_routes: Sequence[Mapping[str, Any]] | None = None,
    handoff_routes: set[str] | frozenset[str] | None = None,
    spec: Mapping[str, Any] | None = None,
    capabilities: frozenset[CapabilityId] | None = None,
    excluded_sources: frozenset[str] | set[str] | None = None,
) -> list[dict[str, Any]]:
    """Merge live `catalog()` routes with `sources.yaml` descriptions.

    - Routes in `handoff_routes` (or with `kind` in `('agent_tool', 'skill')`) are excluded.
    - Routes whose required capability (or ``researchdata_bridge``) is disabled are excluded.
    - Routes whose canonical source ID is in `excluded_sources` are omitted before rendering.
    - Routes present in `catalog_routes` but absent from `sources.yaml` are still included
      (when ``researchdata_bridge`` is enabled) and marked with `description = "未写说明"`.
    """
    active_caps = effective_capabilities() if capabilities is None else capabilities
    excluded = _normalize_excluded_sources(excluded_sources)
    from src.dalton.capabilities import is_batch4_connectors_enabled
    from src.dalton.capabilities import extra_data_map_specs

    bridge_on = CapabilityId.RESEARCHDATA_BRIDGE in active_caps
    b4_active = is_batch4_connectors_enabled()
    extra_dm_specs = [
        s
        for s in extra_data_map_specs()
        if s.data_map is not None and not _is_route_excluded(s.data_map.id, excluded)
    ]
    extra_by_id = {
        spec.data_map.id: spec
        for spec in extra_dm_specs
        if spec.data_map is not None
    }
    extra_all_ids = frozenset(
        spec.data_map.id
        for spec in extra_dm_specs
        if spec.data_map is not None and spec.data_map.include_in_all
    )
    if not bridge_on and not has_any_research_connector_capability(active_caps) and not extra_dm_specs:
        return []

    def _route_enabled(rid: str) -> bool:
        if rid in RESEARCH_HOST_ONLY_ROUTE_CAPABILITY_MAP:
            return is_research_source_enabled(rid, capabilities=active_caps)
        if bridge_on and not b4_active:
            return is_bridge_route_enabled(rid, capabilities=active_caps)
        return is_research_source_enabled(rid, capabilities=active_caps)

    loaded_spec = dict(spec) if isinstance(spec, Mapping) else load_sources_spec()
    yaml_routes = (
        dict(loaded_spec.get("catalog_routes") or {})
        if isinstance(loaded_spec.get("catalog_routes"), Mapping)
        else {}
    )
    default_handoff = {
        str(r).strip()
        for r in (loaded_spec.get("handoff_filtered_routes") or [])
        if str(r).strip()
    }
    effective_handoff = (
        {str(r).strip() for r in handoff_routes if str(r).strip()}
        if handoff_routes is not None
        else default_handoff
    )

    merged: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    if catalog_routes is not None:
        for raw_route in catalog_routes:
            if not isinstance(raw_route, Mapping):
                continue
            route_id = str(raw_route.get("id") or "").strip()
            if not route_id or route_id in effective_handoff or _is_route_excluded(route_id, excluded):
                continue
            kind = str(raw_route.get("kind") or "").strip().lower()
            if kind in ("agent_tool", "skill") and route_id not in (
                "xueqiu",
                "employee",
                "last30days",
            ):
                continue
            if not _route_enabled(route_id):
                continue
            yaml_entry = yaml_routes.get(route_id)
            if isinstance(yaml_entry, Mapping) and not (
                _capabilities_satisfied(
                    yaml_entry.get("capability"),
                    active_caps,
                    any_requirement=yaml_entry.get("any_capability"),
                )
                or (route_id == "all" and bool(extra_all_ids))
            ):
                continue
            seen_ids.add(route_id)
            extra_spec = extra_by_id.get(route_id)
            if isinstance(yaml_entry, Mapping):
                category = str(
                    raw_route.get("category") or yaml_entry.get("category") or "research"
                ).strip()
                title = str(
                    yaml_entry.get("title") or raw_route.get("title") or route_id
                ).strip()
                call_hint = str(yaml_entry.get("call") or "").strip()
                cat_rules = _normalize_rules_text(raw_route.get("rules"))[:60]
                if route_id == "all":
                    yaml_rules, desc = _format_all_route_copy(
                        yaml_entry, active_caps, excluded_sources=excluded
                    )
                else:
                    yaml_rules = _normalize_rules_text(yaml_entry.get("rules"))
                    desc = str(yaml_entry.get("description") or "").strip() or "未写说明"
                rules_text = yaml_rules or cat_rules
                server_name = ""
            elif extra_spec is not None and extra_spec.data_map is not None:
                dm = extra_spec.data_map
                category = str(raw_route.get("category") or dm.category or "research").strip()
                title = str(dm.title or raw_route.get("title") or route_id).strip()
                call_hint = ""
                rules_text = _normalize_rules_text(dm.rules) or _normalize_rules_text(raw_route.get("rules"))[:60]
                desc = dm.description or "未写说明"
                server_name = (
                    extra_spec.research_connector.server_name
                    if extra_spec.research_connector is not None
                    else ""
                )
            else:
                category = str(raw_route.get("category") or "research").strip()
                title = str(raw_route.get("title") or route_id).strip()
                call_hint = f'{category}(route="{route_id}", ...)'
                rules_text = _normalize_rules_text(raw_route.get("rules"))[:60]
                desc = "未写说明"
                server_name = ""
            item_row: dict[str, Any] = {
                "id": route_id,
                "category": category,
                "title": title,
                "call": call_hint,
                "rules": rules_text,
                "description": desc,
            }
            if server_name:
                item_row["server_name"] = server_name
            merged.append(item_row)
        for spec in extra_dm_specs:
            dm = spec.data_map
            if dm is None or dm.id in seen_ids or dm.id in effective_handoff:
                continue
            seen_ids.add(dm.id)
            row: dict[str, Any] = {
                "id": dm.id,
                "category": dm.category,
                "title": dm.title or dm.id,
                "call": "",
                "rules": _normalize_rules_text(dm.rules),
                "description": dm.description or "未写说明",
            }
            if spec.research_connector is not None and spec.research_connector.server_name:
                row["server_name"] = spec.research_connector.server_name
            merged.append(row)
    else:
        for route_id, raw_entry in yaml_routes.items():
            rid = str(route_id).strip()
            if (
                not rid
                or rid in effective_handoff
                or _is_route_excluded(rid, excluded)
                or not isinstance(raw_entry, Mapping)
            ):
                continue
            if not _route_enabled(rid):
                continue
            if not (
                _capabilities_satisfied(
                    raw_entry.get("capability"),
                    active_caps,
                    any_requirement=raw_entry.get("any_capability"),
                )
                or (rid == "all" and bool(extra_all_ids))
            ):
                continue
            seen_ids.add(rid)
            if rid == "all":
                rules_text, desc_text = _format_all_route_copy(
                    raw_entry, active_caps, excluded_sources=excluded
                )
            else:
                rules_text = _normalize_rules_text(raw_entry.get("rules"))
                desc_text = str(raw_entry.get("description") or "").strip() or "未写说明"
            merged.append(
                {
                    "id": rid,
                    "category": str(raw_entry.get("category") or "research").strip(),
                    "title": str(raw_entry.get("title") or rid).strip(),
                    "call": str(raw_entry.get("call") or "").strip(),
                    "rules": rules_text,
                    "description": desc_text,
                }
            )
        for spec in extra_dm_specs:
            dm = spec.data_map
            if dm is None or dm.id in seen_ids or dm.id in effective_handoff:
                continue
            seen_ids.add(dm.id)
            row = {
                "id": dm.id,
                "category": dm.category,
                "title": dm.title or dm.id,
                "call": "",
                "rules": _normalize_rules_text(dm.rules),
                "description": dm.description or "未写说明",
            }
            if spec.research_connector is not None and spec.research_connector.server_name:
                row["server_name"] = spec.research_connector.server_name
            merged.append(row)

    if not bridge_on or excluded:
        _all_subsource_ids = (
            frozenset(
                {
                    "company-wiki",
                    "sales-notes",
                    "tmtb",
                    "funda-ai",
                    "guidepoint",
                    "alphaengine",
                }
            )
            | extra_all_ids
        )
        if not any(item["id"] in _all_subsource_ids for item in merged):
            merged = [item for item in merged if item["id"] != "all"]

    return merged


def _format_conversation_stats_line(
    conversation_stats: Mapping[str, Any] | None,
    *,
    include_top_subjects: bool = True,
) -> str:
    """Format `dalton_conversation_cards` statistics into a compact summary line."""
    if not isinstance(conversation_stats, Mapping):
        return "归档统计：未统计（仅在团队记忆开启时可用 `conversation_search` 查 fact/estimate/model_assumption/opinion/question/decision/todo 卡片）。"

    total = int(conversation_stats.get("total_cards") or 0)
    min_date = str(conversation_stats.get("min_date") or "").strip()
    max_date = str(conversation_stats.get("max_date") or "").strip()
    date_span = f"{min_date}~{max_date}" if (min_date and max_date) else "暂无"

    by_type_raw = conversation_stats.get("by_type")
    by_type = dict(by_type_raw) if isinstance(by_type_raw, Mapping) else {}
    type_parts = [
        f"{t}:{int(by_type.get(t) or 0)}"
        for t in db_data_map.CARD_TYPES_ORDER
    ]
    type_str = " ".join(type_parts)

    if not include_top_subjects:
        return f"归档统计：覆盖 `{date_span}` | 共 **{total}** 张（{type_str}）。"

    top_raw = conversation_stats.get("top_subjects")
    top_items: list[str] = []
    if isinstance(top_raw, Sequence) and not isinstance(top_raw, (str, bytes)):
        for item in list(top_raw)[:10]:
            if isinstance(item, Mapping):
                lbl = str(item.get("label") or "").strip()
                cnt = int(item.get("count") or 0)
                if lbl:
                    top_items.append(f"{lbl}({cnt})")
            elif isinstance(item, (tuple, list)) and len(item) >= 2:
                top_items.append(f"{item[0]}({item[1]})")
    top_str = "、".join(top_items) if top_items else "暂无"

    return (
        f"归档统计：覆盖 `{date_span}` | 共 **{total}** 张"
        f"（{type_str}）| Top10：{top_str}。"
    )


def _strip_line_parenthetical_remarks(line: str) -> str:
    """Strip parenthetical remarks `(…)` / `（…）` from the description/remark part of a bullet line."""
    if not line.lstrip().startswith("- "):
        return line
    if ":" in line:
        head, tail = line.split(":", 1)
        cleaned_tail = _PAREN_NOTE_RE.sub("", tail).strip()
        return f"{head}:{cleaned_tail}"
    return _PAREN_NOTE_RE.sub("", line).strip()


def _build_data_map_lines(
    *,
    routes: list[dict[str, Any]],
    direct_tools: Mapping[str, Any],
    unavailable_list: Sequence[Any],
    health_lookup: Mapping[str, Mapping[str, Any]],
    conversation_stats: Mapping[str, Any] | None,
    include_x_search: bool,
    include_top_subjects: bool,
    active_caps: frozenset[CapabilityId],
    excluded_sources: frozenset[str] = frozenset(),
) -> list[str]:
    has_conv_cap = CapabilityId.CONVERSATION_ARCHIVE in active_caps
    section1_heading = (
        "### 1. 直接工具与对话归档" if has_conv_cap else "### 1. 直接工具"
    )
    lines: list[str] = [
        "## Dalton 数据地图",
        section1_heading,
    ]

    for tool_id, raw_tool in direct_tools.items():
        tid = str(tool_id).strip()
        if not tid or not isinstance(raw_tool, Mapping):
            continue
        if tid == "x_search" and not include_x_search:
            continue
        if not _capabilities_satisfied(raw_tool.get("capability"), active_caps):
            continue
        display_id = str(raw_tool.get("display_id") or tid).strip()
        title = str(raw_tool.get("title") or tid).strip()
        call_hint = str(raw_tool.get("call") or display_id).strip()
        desc = str(raw_tool.get("description") or "未写说明").strip()
        st_label = format_health_status(health_lookup.get(tid))
        call_part = f"|`{call_hint}`" if (call_hint and call_hint != display_id) else ""
        lines.append(f"- `{display_id}`({title}|{st_label}{call_part}):{desc}")
        if tid == "conversation_search":
            lines.append(
                f"  - {_format_conversation_stats_line(conversation_stats, include_top_subjects=include_top_subjects)}"
            )

    if routes:
        from src.dalton.capabilities import (
            is_batch3_connectors_enabled,
            is_batch4_connectors_enabled,
        )

        b3_active = is_batch3_connectors_enabled()
        b4_active = is_batch4_connectors_enabled()
        b3_route_entry_map: dict[str, str] = {
            "sec": "dalton_sec",
            "fred": "dalton_macro",
            "treasury": "dalton_macro",
            "company-wiki": "dalton_company_wiki",
            "guidepoint": "dalton_guidepoint",
            "sales-notes": "dalton_sales_notes",
            "tmtb": "dalton_tmtb",
            "funda-ai": "dalton_funda_ai",
            "bbg": "dalton_bbg",
            "all": "dalton_research_all",
        }
        b4_route_entry_map: dict[str, str] = {
            **b3_route_entry_map,
            "alphaengine": "dalton_alphaengine",
            "transcript": "dalton_alphaengine",
            "tmeet": "dalton_office",
            "gcal": "dalton_office",
            "estimates": "dalton_estimates",
            "cn-hk": "dalton_cnhk",
            "market-regime": "dalton_market_regime",
            "xueqiu": "dalton_community",
            "employee": "dalton_community",
            "last30days": "dalton_community",
            "x-timeline": "dalton_community",
            "discord-history": "dalton_discord_history",
        }
        lines.append("")
        if b4_active:
            lines.append(
                "### 2. 已启用的研究连接器与金融/宏观/社区连接器（经 `ExecuteCode` 调用对应专用连接器）"
            )
        elif CapabilityId.RESEARCHDATA_BRIDGE in active_caps:
            if b3_active:
                lines.append(
                    "### 2. 研究连接器与金融/宏观/社区路由（经 `ExecuteCode` 调用对应专用连接器或 `researchdata`）"
                )
            else:
                lines.append(
                    "### 2. 研究库与金融/宏观/社区路由（经 `ExecuteCode` 调用 `researchdata` 的 `research`、`finance`、`macro` 或 `community`）"
                )
        else:
            lines.append(
                "### 2. 已启用的研究连接器（经 `ExecuteCode` 调用对应连接器）"
            )

        for r in routes:
            rid = r["id"]
            cat = r["category"]
            title = r["title"]
            rules_text = r["rules"]
            desc = r["description"]
            declared_server = str(r.get("server_name") or "").strip()
            st_label = format_health_status(health_lookup.get(rid) or health_lookup.get(f"researchdata:{rid}"))
            rules_part = f"({rules_text})" if rules_text else ""
            if b4_active:
                entry_name = declared_server or b4_route_entry_map.get(rid, rid)
                lines.append(f"- `{rid}`[{cat}/{title}|{st_label}|`{entry_name}`]:{desc}{rules_part}")
            elif b3_active:
                entry_name = declared_server or b3_route_entry_map.get(rid, "researchdata")
                lines.append(f"- `{rid}`[{cat}/{title}|{st_label}|`{entry_name}`]:{desc}{rules_part}")
            else:
                lines.append(f"- `{rid}`[{cat}/{title}|{st_label}]:{desc}{rules_part}")

    unavail_idx = 3 if routes else 2
    lines.append("")
    lines.append(f"### {unavail_idx}. 明确没有的数据（切勿以为查过）")
    for item in unavailable_list:
        if not isinstance(item, Mapping):
            continue
        if not _capabilities_satisfied(item.get("capability"), active_caps):
            continue
        uid = str(item.get("id") or "").strip()
        utitle = str(item.get("title") or uid).strip()
        unote = _resolve_unavailable_source_note(
            item, active_caps, excluded_sources=excluded_sources
        )
        if utitle:
            lines.append(f"- {utitle}:{unote}")

    return lines


def render_data_map_markdown(
    *,
    catalog_routes: Sequence[Mapping[str, Any]] | None = None,
    handoff_routes: set[str] | frozenset[str] | None = None,
    health_map: Mapping[str, Mapping[str, Any]] | None = None,
    conversation_stats: Mapping[str, Any] | None = None,
    spec: Mapping[str, Any] | None = None,
    as_of_date: date | str | None = None,
    search_api: str | None = None,
    x_search_enabled: bool | None = None,
    max_tokens: int = MAX_DATA_MAP_TOKENS,
    capabilities: frozenset[CapabilityId] | None = None,
    excluded_sources: frozenset[str] | set[str] | None = None,
) -> str:
    """Render the compact Dalton Data Map Markdown block (<= `max_tokens`).

    When the rendered output exceeds `max_tokens`, progressively drops:
    1) Top 10 subjects in the conversation archive stats line;
    2) Parenthetical remarks/rules on each bullet line until `<= max_tokens`.
    """
    _ = as_of_date  # Title is date-free to keep the static prompt prefix stable.
    active_caps = effective_capabilities() if capabilities is None else capabilities
    excluded = _normalize_excluded_sources(excluded_sources)
    loaded_spec = dict(spec) if isinstance(spec, Mapping) else load_sources_spec()
    health_lookup = dict(health_map) if isinstance(health_map, Mapping) else {}
    include_x = _is_x_search_enabled(search_api, x_search_enabled)

    routes = merge_catalog_routes(
        catalog_routes=catalog_routes,
        handoff_routes=handoff_routes,
        spec=loaded_spec,
        capabilities=active_caps,
        excluded_sources=excluded,
    )
    direct_tools = (
        dict(loaded_spec.get("direct_tools") or {})
        if isinstance(loaded_spec.get("direct_tools"), Mapping)
        else {}
    )
    unavailable_list = (
        list(loaded_spec.get("unavailable_sources") or [])
        if isinstance(loaded_spec.get("unavailable_sources"), Sequence)
        else []
    )

    lines = _build_data_map_lines(
        routes=routes,
        direct_tools=direct_tools,
        unavailable_list=unavailable_list,
        health_lookup=health_lookup,
        conversation_stats=conversation_stats,
        include_x_search=include_x,
        include_top_subjects=True,
        active_caps=active_caps,
        excluded_sources=excluded,
    )
    md = "\n".join(lines).strip()
    if estimate_data_map_tokens(md) <= max_tokens:
        return md

    # Step 1: drop Top 10 subjects from conversation stats
    lines = _build_data_map_lines(
        routes=routes,
        direct_tools=direct_tools,
        unavailable_list=unavailable_list,
        health_lookup=health_lookup,
        conversation_stats=conversation_stats,
        include_x_search=include_x,
        include_top_subjects=False,
        active_caps=active_caps,
        excluded_sources=excluded,
    )
    md = "\n".join(lines).strip()
    if estimate_data_map_tokens(md) <= max_tokens:
        return md

    # Step 2: progressively drop parenthetical remarks on each line until within budget
    mutable_lines = list(lines)
    for idx in range(len(mutable_lines)):
        updated = _strip_line_parenthetical_remarks(mutable_lines[idx])
        if updated != mutable_lines[idx]:
            mutable_lines[idx] = updated
            md = "\n".join(mutable_lines).strip()
            if estimate_data_map_tokens(md) <= max_tokens:
                return md

    # Step 3: truncate Section 2 (researchdata routes) lines from the end and append overflow notice
    overflow_line = "…其余路由见 `catalog()`"
    sec2_header_idx = next(
        (i for i, ln in enumerate(mutable_lines) if ln.startswith("### 2. ")),
        None,
    )
    sec3_header_idx = next(
        (i for i, ln in enumerate(mutable_lines) if ln.startswith("### 3. ")),
        None,
    )
    if sec2_header_idx is not None and sec3_header_idx is not None and sec3_header_idx > sec2_header_idx:
        sec2_end_idx = (
            sec3_header_idx - 1
            if mutable_lines[sec3_header_idx - 1] == ""
            else sec3_header_idx
        )
        prefix_lines = mutable_lines[: sec2_header_idx + 1]
        sec2_route_lines = list(mutable_lines[sec2_header_idx + 1 : sec2_end_idx])
        suffix_lines = mutable_lines[sec2_end_idx:]
        while sec2_route_lines:
            sec2_route_lines.pop()
            candidate_lines = [
                *prefix_lines,
                *sec2_route_lines,
                overflow_line,
                *suffix_lines,
            ]
            md = "\n".join(candidate_lines).strip()
            if estimate_data_map_tokens(md) <= max_tokens:
                return md

    return md


def render_static_data_map_markdown(
    *,
    spec: Mapping[str, Any] | None = None,
    search_api: str | None = None,
    x_search_enabled: bool | None = None,
    team_memory_enabled: bool = False,
    capabilities: frozenset[CapabilityId] | None = None,
    excluded_sources: frozenset[str] | set[str] | None = None,
) -> str:
    """Render the static fallback data map with all sources marked `未体检` (never touches DB or network)."""
    md = render_data_map_markdown(
        catalog_routes=None,
        handoff_routes=None,
        health_map={},
        conversation_stats=None,
        spec=spec,
        search_api=search_api,
        x_search_enabled=x_search_enabled,
        capabilities=capabilities,
        excluded_sources=excluded_sources,
    )
    return _apply_team_memory_filter(md, team_memory_enabled)


async def refresh_daily_data_map(
    *,
    cache_date: date | None = None,
    catalog_routes: Sequence[Mapping[str, Any]] | None = None,
    handoff_routes: set[str] | frozenset[str] | None = None,
    capabilities_fingerprint: str | None = None,
    conn: Any = None,
) -> dict[str, Any]:
    """Build today's data map from Postgres health + conversation stats and save it to `dalton_data_map_scoped_cache`.

    Called only by the health check task (startup or daily CLI), never on a user turn path.
    """
    target_date = cache_date or today_cache_date()
    active_caps = effective_capabilities()
    fp = (
        capabilities_fingerprint.strip()
        if isinstance(capabilities_fingerprint, str) and capabilities_fingerprint.strip()
        else db_data_map.data_map_cache_fingerprint(active_caps)
    )
    health_map = await db_data_map.fetch_all_source_health(conn=conn)
    conv_stats: dict[str, Any] | None = None
    if CapabilityId.CONVERSATION_ARCHIVE in active_caps:
        try:
            conv_stats = await db_data_map.fetch_conversation_archive_stats(conn=conn)
        except Exception as exc:
            logger.warning("Failed to fetch conversation archive stats for data map: %s", type(exc).__name__)
            conv_stats = None

    rendered = render_data_map_markdown(
        catalog_routes=catalog_routes,
        handoff_routes=handoff_routes,
        health_map=health_map,
        conversation_stats=conv_stats,
        x_search_enabled=True,
        capabilities=active_caps,
    )
    token_est = estimate_data_map_tokens(rendered)
    payload: dict[str, Any] = {
        "cache_date": target_date.isoformat(),
        "capabilities_fingerprint": fp,
        "token_estimate": token_est,
        "health_count": len(health_map),
        "health_map": health_map,
        "conversation_stats": conv_stats,
    }
    if catalog_routes is not None:
        payload["catalog_routes"] = [dict(r) for r in catalog_routes if isinstance(r, Mapping)]
    if handoff_routes is not None:
        payload["handoff_routes"] = sorted(str(r) for r in handoff_routes)

    if capabilities_fingerprint is not None:
        await db_data_map.upsert_cached_data_map(
            target_date,
            rendered,
            payload,
            capabilities_fingerprint=fp,
            conn=conn,
        )
    else:
        await db_data_map.upsert_cached_data_map(
            target_date,
            rendered,
            payload,
            conn=conn,
        )
    return {
        "cache_date": target_date.isoformat(),
        "capabilities_fingerprint": fp,
        "rendered_markdown": rendered,
        "token_estimate": token_est,
        "payload": payload,
    }


async def get_or_build_data_map_markdown(
    *,
    cache_date: date | None = None,
    conn: Any = None,
    search_api: str | None = None,
    x_search_enabled: bool | None = None,
    timeout_s: float = CACHE_READ_TIMEOUT_S,
    team_memory_enabled: bool = False,
    capabilities_fingerprint: str | None = None,
    excluded_sources: frozenset[str] | set[str] | None = None,
) -> str:
    """Read today's cached data map from Postgres within `timeout_s` (2.0s).

    When ``excluded_sources`` is non-empty (e.g. external caller), renders structurally
    from the cached payload (or static fallback) after filtering out excluded source
    entries, rather than post-filtering rendered markdown text.

    On cache miss, timeout, or any DB error, returns the static `未体检` map without
    rebuilding, querying archive statistics, or writing to `dalton_data_map_scoped_cache`.
    `asyncio.CancelledError` always propagates.
    """
    target_date = cache_date or today_cache_date()
    excluded = _normalize_excluded_sources(excluded_sources)
    try:
        read_coro = (
            db_data_map.get_cached_data_map(
                target_date,
                capabilities_fingerprint=capabilities_fingerprint,
                conn=conn,
            )
            if capabilities_fingerprint is not None
            else db_data_map.get_cached_data_map(target_date, conn=conn)
        )
        cached = await asyncio.wait_for(read_coro, timeout=timeout_s)
        if cached and cached.get("rendered_markdown"):
            if excluded:
                raw_payload = cached.get("payload")
                payload = raw_payload if isinstance(raw_payload, Mapping) else {}
                raw_cat = payload.get("catalog_routes")
                raw_ho = payload.get("handoff_routes")
                raw_health = payload.get("health_map")
                raw_conv = payload.get("conversation_stats")
                md = render_data_map_markdown(
                    catalog_routes=raw_cat if isinstance(raw_cat, Sequence) else None,
                    handoff_routes=frozenset(str(r) for r in raw_ho) if isinstance(raw_ho, Sequence) else None,
                    health_map=raw_health if isinstance(raw_health, Mapping) else {},
                    conversation_stats=raw_conv if isinstance(raw_conv, Mapping) else None,
                    search_api=search_api,
                    x_search_enabled=x_search_enabled,
                    excluded_sources=excluded,
                )
                return _apply_team_memory_filter(md, team_memory_enabled)
            md = _apply_search_api_filter(
                str(cached["rendered_markdown"]), search_api, x_search_enabled
            )
            return _apply_team_memory_filter(md, team_memory_enabled)
        return render_static_data_map_markdown(
            search_api=search_api,
            x_search_enabled=x_search_enabled,
            team_memory_enabled=team_memory_enabled,
            excluded_sources=excluded,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning(
            "Data map Postgres cache read failed or timed out (%s); falling back to static unprobed data map",
            type(exc).__name__,
        )
        return render_static_data_map_markdown(
            search_api=search_api,
            x_search_enabled=x_search_enabled,
            team_memory_enabled=team_memory_enabled,
            excluded_sources=excluded,
        )


def set_turn_data_map(markdown: str | None) -> None:
    """Bind the pre-fetched data map markdown for the current async turn task."""
    _TURN_DATA_MAP_VAR.set(markdown)


async def warm_turn_data_map(
    *,
    search_api: str | None = None,
    x_search_enabled: bool | None = None,
    cache_date: date | None = None,
    conn: Any = None,
    team_memory_enabled: bool = False,
    caller_tier: str | None = None,
) -> str:
    """Read today's cached data map (or static fallback) and bind it to the current turn context."""
    excluded: frozenset[str] = frozenset()
    if caller_tier is not None:
        from src.dalton.sandbox_caller_identity import normalize_caller_tier

        if normalize_caller_tier(caller_tier) == "external":
            from src.dalton.research_source_access import (
                get_backend_external_access_cache,
                get_external_unreadable_source_ids,
            )

            loaded = await get_backend_external_access_cache().get_overrides_or_none()
            excluded = get_external_unreadable_source_ids(
                overrides={} if loaded is None else loaded,
                fail_closed_all=(loaded is None),
            )
    md = await get_or_build_data_map_markdown(
        cache_date=cache_date,
        conn=conn,
        search_api=search_api,
        x_search_enabled=x_search_enabled,
        team_memory_enabled=team_memory_enabled,
        excluded_sources=excluded,
    )
    set_turn_data_map(md)
    return md


def _configured_x_search_enabled() -> bool:
    """Deployment ``x_search.enabled``. Only a real boolean turns the line on."""
    from src.config.tool_settings import _get_tool_config

    value = _get_tool_config("x_search.enabled", False)
    return value if isinstance(value, bool) else False


def resolve_prompt_data_map(*, team_memory_enabled: bool | None = None) -> str:
    """Return the current turn's pre-warmed data map, or the static `未体检` fallback if unset.

    The static fallback's ``x_search`` line follows ``x_search.enabled``.
    It does not follow ``search_api``.
    """
    current = _TURN_DATA_MAP_VAR.get()
    if current and current.strip():
        if team_memory_enabled is not None:
            return _apply_team_memory_filter(current, team_memory_enabled)
        return current
    if team_memory_enabled is None:
        effective = has_capability(CapabilityId.CONVERSATION_ARCHIVE)
    else:
        effective = bool(team_memory_enabled)
    return render_static_data_map_markdown(
        search_api=None,
        x_search_enabled=_configured_x_search_enabled(),
        team_memory_enabled=effective,
    )
