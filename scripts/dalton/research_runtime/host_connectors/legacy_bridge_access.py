"""Everflow legacy ``researchdata`` bridge external-readability mapping & tool sanitizer.

Lives under ``scripts/dalton/research_runtime/host_connectors/`` (excluded from
Standalone Core releases via ``EXPORT_FORBIDDEN_PATHS``) so core code in
``src/dalton/research_source_access.py`` remains completely free of Everflow
data source names.

Default external-readability flags are derived directly from the connector
classes' ``external_readable`` declarations to keep a single source of truth.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from src.dalton.research_host.connector_registry import extract_connector_source_meta
from src.dalton.research_host.external_access import (
    normalize_source_id,
    resolve_source_external_readable,
)
from src.dalton.research_host.wiki_store import CompanyWikiConnector

from . import CONNECTOR_CLASSES


def _build_default_external_readable_map() -> dict[str, bool]:
    defaults: dict[str, bool] = {}
    for cls in (CompanyWikiConnector, *CONNECTOR_CLASSES):
        meta = extract_connector_source_meta(cls)
        if meta is not None:
            defaults[meta.source_id] = meta.default_external_readable
    # Legacy-only non-host routes still serviced by researchdata_bridge.py
    defaults.setdefault("discord-history", False)
    defaults.setdefault("sec", True)
    defaults.setdefault("fred", True)
    defaults.setdefault("treasury", True)
    return defaults


LEGACY_BRIDGE_ROUTE_TO_SOURCE_ID: dict[str, str] = {
    "tmeet": "office",
    "gcal": "office",
    "company-wiki": "company-wiki",
    "discord-history": "discord-history",
    "alphaengine": "alphaengine",
    "transcript": "alphaengine",
    "guidepoint": "guidepoint",
    "sales-notes": "sales-notes",
    "tmtb": "tmtb",
    "funda-ai": "funda-ai",
    "estimates": "estimates",
    "cn-hk": "cnhk",
    "market-regime": "market-regime",
    "bbg": "bbg",
    "sec": "sec",
    "fred": "fred",
    "treasury": "treasury",
    "xueqiu": "community",
    "employee": "community",
    "last30days": "community",
    "x-timeline": "community",
}

LEGACY_BRIDGE_SOURCE_DEFAULT_EXTERNAL_READABLE: dict[str, bool] = _build_default_external_readable_map()

LEGACY_BRIDGE_COMPOSITE_ROUTE_SOURCES: dict[str, tuple[str, ...]] = {
    "all": ("company-wiki", "sales-notes", "tmtb", "funda-ai", "alphaengine", "guidepoint"),
    "sales-mail": ("sales-notes", "tmtb"),
}

_LEGACY_SOURCE_LEAK_TOKENS: dict[str, tuple[str, ...]] = {
    "company-wiki": ("company-wiki", "dalton_company_wiki", "公司资料库", "wiki:", "no_decay", "indexed_since"),
    "office": ("tmeet", "gcal", "dalton_office", "腾讯会议", "财报跟踪日历"),
    "discord-history": ("discord-history", "dalton_discord_history", "discord"),
    "sales-notes": ("sales-notes", "dalton_sales_notes", "销售邮件", "sales-mail", "mail:", "digest:"),
    "tmtb": ("tmtb", "dalton_tmtb", "tmtb:"),
    "funda-ai": ("funda-ai", "dalton_funda_ai", "funda ai", "funda:"),
    "guidepoint": ("guidepoint", "dalton_guidepoint", "专家纪要", "专家访谈"),
    "alphaengine": ("alphaengine", "dalton_alphaengine", "transcript"),
    "cnhk": ("cn-hk", "cnhk", "dalton_cnhk"),
    "estimates": ("estimates", "dalton_estimates"),
    "bbg": ("bbg", "dalton_bbg", "bloomberg"),
    "market-regime": ("market-regime", "dalton_market_regime"),
    "community": ("xueqiu", "employee", "last30days", "x-timeline", "dalton_community"),
    "sec": ("sec",),
    "fred": ("fred",),
    "treasury": ("treasury",),
}

_LEGACY_ROUTE_ONLY_PROPS: dict[str, frozenset[str]] = {
    "office": frozenset(
        {"record_file_id", "lang", "pid", "time_min", "time_max", "event_id", "summary", "description"}
    ),
    "discord-history": frozenset({"channel_id", "after"}),
    "market-regime": frozenset({"top", "order", "category", "query"}),
}


def get_legacy_bridge_unreadable_source_ids(
    *,
    overrides: Mapping[str, bool] | None = None,
    fail_closed_all: bool = False,
    extra_unreadable_sources: frozenset[str] | set[str] | None = None,
) -> frozenset[str]:
    """Return all legacy-bridge source IDs unreadable by external callers."""
    eff_overrides = overrides or {}
    hidden: set[str] = set()
    for sid, default_ext in LEGACY_BRIDGE_SOURCE_DEFAULT_EXTERNAL_READABLE.items():
        if fail_closed_all or not resolve_source_external_readable(
            sid,
            default=default_ext,
            overrides=eff_overrides,
        ):
            hidden.add(sid)
    if extra_unreadable_sources:
        hidden.update(
            normalize_source_id(s) for s in extra_unreadable_sources if normalize_source_id(s)
        )
    return frozenset(hidden)


def get_legacy_extra_hidden_mcp_servers(
    *,
    legacy_unreadable_sources: frozenset[str] | set[str],
) -> frozenset[str]:
    """Return extra legacy-only MCP server names hidden when their backing source is unreadable."""
    unreadable = {normalize_source_id(s) for s in legacy_unreadable_sources if normalize_source_id(s)}
    hidden: set[str] = set()
    if "discord-history" in unreadable:
        hidden.add("dalton_discord_history")
    return frozenset(hidden)


def is_legacy_bridge_route_readable(
    route_id: str,
    *,
    unreadable_sources: frozenset[str] | set[str],
) -> bool:
    """Return True iff legacy bridge ``route_id`` is readable given ``unreadable_sources``."""
    norm = normalize_source_id(route_id)
    if not norm:
        return False
    unreadable = {normalize_source_id(s) for s in unreadable_sources if normalize_source_id(s)}
    if norm in LEGACY_BRIDGE_COMPOSITE_ROUTE_SOURCES:
        return any(src not in unreadable for src in LEGACY_BRIDGE_COMPOSITE_ROUTE_SOURCES[norm])
    mapped = LEGACY_BRIDGE_ROUTE_TO_SOURCE_ID.get(norm)
    if mapped is not None:
        return mapped not in unreadable
    return False


def filter_legacy_bridge_routes(
    routes: Sequence[str],
    *,
    unreadable_sources: frozenset[str] | set[str],
) -> list[str]:
    """Filter a sequence of legacy bridge route IDs to those readable by the caller."""
    return [
        str(r)
        for r in routes
        if is_legacy_bridge_route_readable(str(r), unreadable_sources=unreadable_sources)
    ]


def _text_mentions_unreadable_legacy_source(
    text: str,
    unreadable: set[str],
) -> bool:
    low = str(text or "").lower()
    if not low:
        return False
    for sid in unreadable:
        if sid and sid in low:
            return True
        for tok in _LEGACY_SOURCE_LEAK_TOKENS.get(sid, ()):
            if tok and tok.lower() in low:
                return True
    return False


def sanitize_legacy_bridge_tools_for_external(
    tools: Sequence[Any],
    *,
    unreadable_sources: frozenset[str] | set[str],
) -> list[Any]:
    """Filter/rewrite legacy ``researchdata`` bridge tools so external callers never see unreadable sources.

    Applies the same source-ID rules across direct bridge ``tools/list``, the web UI
    builtin MCP tool list, and every agent turn's filtered MCP registry.
    """
    unreadable = {normalize_source_id(s) for s in unreadable_sources if normalize_source_id(s)}
    if not tools or not unreadable:
        return list(tools)

    def _clone_tool(tool: Any, *, description: str, input_schema: dict[str, Any]) -> Any:
        if isinstance(tool, Mapping):
            copied = dict(tool)
            copied["description"] = description
            if "input_schema" in copied:
                copied["input_schema"] = input_schema
            else:
                copied["inputSchema"] = input_schema
            return copied
        if hasattr(tool, "to_dict") and hasattr(tool, "server_name"):
            from ptc_agent.core.mcp_schema import MCPToolInfo

            return MCPToolInfo(
                name=tool.name,
                description=description,
                input_schema=input_schema,
                server_name=tool.server_name,
            )
        return tool

    sanitized_non_catalog: list[Any] = []
    catalog_tools: list[Any] = []
    all_kept_routes: list[str] = []

    for tool in tools:
        t_name = str(
            tool.get("name") if isinstance(tool, Mapping) else getattr(tool, "name", "") or ""
        ).strip()
        raw_desc = str(
            tool.get("description") if isinstance(tool, Mapping) else getattr(tool, "description", "") or ""
        )
        raw_schema = (
            tool.get("input_schema", tool.get("inputSchema", {}))
            if isinstance(tool, Mapping)
            else getattr(tool, "input_schema", {})
        )
        schema = json.loads(json.dumps(dict(raw_schema))) if isinstance(raw_schema, Mapping) else {}
        props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}

        if t_name == "catalog":
            catalog_tools.append((tool, raw_desc, schema))
            continue

        route_prop = props.get("route")
        kept_enum: list[str] | None = None
        if isinstance(route_prop, dict) and isinstance(route_prop.get("enum"), list):
            orig_enum = list(route_prop["enum"])
            kept_enum = filter_legacy_bridge_routes(orig_enum, unreadable_sources=unreadable)
            if orig_enum and not kept_enum:
                continue
            route_prop["enum"] = kept_enum
            for r_id in kept_enum:
                if r_id not in all_kept_routes:
                    all_kept_routes.append(r_id)
            if kept_enum:
                route_prop["description"] = f"Route ({', '.join(kept_enum)})."

        if t_name == "research":
            if "office" in unreadable:
                for k in _LEGACY_ROUTE_ONLY_PROPS["office"]:
                    props.pop(k, None)
                for bound_name in ("start", "end"):
                    bound = props.get(bound_name)
                    if isinstance(bound, dict):
                        b_desc = str(bound.get("description") or "")
                        if "gcal" in b_desc.lower():
                            cleaned_b = (
                                b_desc.replace(
                                    " gcal insert_event passes an object; other routes keep a date string.",
                                    "",
                                )
                                .replace(
                                    "gcal insert_event passes an object; other routes keep a date string.",
                                    "",
                                )
                                .strip()
                            )
                            bound["description"] = cleaned_b or "Window date string (YYYY-MM-DD)."
                        if (
                            isinstance(bound.get("anyOf"), list)
                            and len(bound["anyOf"]) == 2
                            and {"type": "string"} in bound["anyOf"]
                            and {"type": "object"} in bound["anyOf"]
                        ):
                            bound.pop("anyOf", None)
                            bound["type"] = "string"
            if "discord-history" in unreadable:
                for k in _LEGACY_ROUTE_ONLY_PROPS["discord-history"]:
                    props.pop(k, None)
        elif t_name == "macro":
            if "market-regime" in unreadable:
                for k in _LEGACY_ROUTE_ONLY_PROPS["market-regime"]:
                    props.pop(k, None)

        # Scrub any remaining property descriptions that mention unreadable sources/routes.
        for p_name, p_schema in list(props.items()):
            if not isinstance(p_schema, dict):
                continue
            p_desc = str(p_schema.get("description") or "")
            if not p_desc:
                continue
            if p_name == "route" and kept_enum:
                p_schema["description"] = f"Route ({', '.join(kept_enum)})."
                continue
            if _text_mentions_unreadable_legacy_source(p_desc, unreadable):
                if p_name == "params":
                    p_schema["description"] = (
                        "Optional route-specific parameters object (pagination: offset >= 0, max_chars 1–30000). "
                        "Use catalog(route=...) for route parameter contracts."
                    )
                elif p_name == "operation":
                    p_schema["description"] = (
                        "Operation name for the selected route; call catalog(route=...) for supported operations."
                    )
                elif p_name == "document":
                    p_schema["description"] = (
                        "Document identifier returned by search/list for the selected route."
                    )
                else:
                    p_schema["description"] = f"Optional parameter '{p_name}' for enabled routes."

        new_desc = raw_desc
        if _text_mentions_unreadable_legacy_source(new_desc, unreadable):
            routes_note = ", ".join(kept_enum) if kept_enum else "enabled routes"
            if t_name == "research":
                split_connectors: list[str] = []
                for sid, srv_name in (
                    ("guidepoint", "dalton_guidepoint"),
                    ("company-wiki", "dalton_company_wiki"),
                    ("sales-notes", "dalton_sales_notes"),
                    ("tmtb", "dalton_tmtb"),
                    ("funda-ai", "dalton_funda_ai"),
                ):
                    if sid not in unreadable:
                        split_connectors.append(srv_name)
                if any(
                    s not in unreadable
                    for s in ("company-wiki", "sales-notes", "tmtb", "funda-ai", "guidepoint", "alphaengine")
                ):
                    split_connectors.append("dalton_research_all")
                conn_note = (
                    f" Dedicated connectors: {', '.join(split_connectors)}."
                    if split_connectors
                    else ""
                )
                new_desc = (
                    f"Research data routes ({routes_note}). "
                    f"Use catalog(route=...) for parameter contracts (offset >= 0, max_chars 1–30000).{conn_note} "
                    "`ok: false` 不等于“没有数据”，必须按 `hint` 处理；真无匹配返回 `ok: true` + `empty_reason`。"
                )
            elif t_name == "macro":
                new_desc = f"Macro data routes ({routes_note}). Use catalog(route=...) for parameter contracts."
            elif t_name == "finance":
                new_desc = f"Finance data routes ({routes_note}). Use catalog(route=...) for parameter contracts."
            elif t_name == "community":
                new_desc = f"Community data routes ({routes_note}). Use catalog(route=...) for parameter contracts."
            elif t_name == "news":
                new_desc = "News gateway. Use WebSearch/WebFetch for web news; check catalog(route=...) for enabled routes."
            else:
                new_desc = f"Data routes ({routes_note}). Use catalog(route=...) for parameter contracts."

        sanitized_non_catalog.append(_clone_tool(tool, description=new_desc, input_schema=schema))

    if not sanitized_non_catalog:
        return []

    out: list[Any] = list(sanitized_non_catalog)
    readable_examples = filter_legacy_bridge_routes(
        ("sec", "cn-hk", "alphaengine", "transcript", "xueqiu", "x-timeline"),
        unreadable_sources=unreadable,
    )
    if not readable_examples:
        readable_examples = all_kept_routes[:6]
    examples_str = "、".join(f"'{r}'" for r in readable_examples) if readable_examples else "已启用路由"

    for tool, raw_desc, schema in catalog_tools:
        props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        if isinstance(props.get("route"), dict):
            props["route"]["description"] = (
                f"按单个 route 查询详细参数契约（必填/可选参数、日期与股票代码格式、返回结构、调用示例），如 {examples_str}。"
            )
        cat_desc = raw_desc
        if _text_mentions_unreadable_legacy_source(cat_desc, unreadable):
            cat_desc = (
                f"List available data routes and parameter contracts (e.g. {examples_str})."
            )
        out.append(_clone_tool(tool, description=cat_desc, input_schema=schema))

    return out
