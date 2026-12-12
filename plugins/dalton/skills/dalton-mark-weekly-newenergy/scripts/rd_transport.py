#!/usr/bin/env python3
"""Dedicated MCP connector transport for the Mark weekly skill.

The only call path is dedicated MCP connectors through the sandbox mcp_client runtime.

Bash exports PYTHONPATH and PTC_WORKSPACE_CONFIG before it runs this skill's
script, so `import mcp_client` works the same way it does inside an
ExecuteCode cell.
"""

from __future__ import annotations

import json
import math
import os
from datetime import date, datetime
from typing import Any

# If no dedicated connector is callable, collect reports researchdata_transport_unconfigured
# once at startup.
RESEARCHDATA_TRANSPORT_UNCONFIGURED = "researchdata_transport_unconfigured"
_ITEM_KEYS = ("results", "items", "documents", "rows")


def clean_val(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): clean_val(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean_val(item) for item in value]
    if hasattr(value, "item"):
        try:
            value = value.item()
        except Exception:  # noqa: BLE001 - numpy scalars without .item() stay as-is
            pass
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return None
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def resolve_researchdata_transport() -> dict[str, Any]:
    """Verify dedicated MCP connectors are mounted in `.agents/tools/mcp_client_config.json`."""
    try:
        import mcp_client as mcp_client_module  # type: ignore
    except Exception as exc:  # noqa: BLE001 - a missing runtime cannot call MCP
        return {
            "mode": None,
            "call": None,
            "error": f"沙箱缺少 mcp_client 运行时（{str(exc)[:200]}），包装模块无法调用 MCP",
        }
    config_path = os.environ.get("PTC_WORKSPACE_CONFIG", ".agents/tools/mcp_client_config.json")
    try:
        with open(config_path, encoding="utf-8") as handle:
            cfg = json.load(handle)
    except OSError as exc:
        return {
            "mode": None,
            "call": None,
            "error": f"无法读取工作区 MCP 配置（{config_path}）：{str(exc)[:160]}",
        }
    except ValueError as exc:
        return {
            "mode": None,
            "call": None,
            "error": f"工作区 MCP 配置不可解析（{config_path}）：{str(exc)[:160]}",
        }
    if not isinstance(cfg, dict) or ("servers" in cfg and not isinstance(cfg["servers"], dict)):
        return {
            "mode": None,
            "call": None,
            "error": (
                f"工作区 MCP 配置结构不对（{config_path}）："
                "顶层须为 JSON 对象、servers 须为对象映射"
            ),
        }
    enabled = set((cfg.get("servers") or {}).keys())
    flagged = getattr(mcp_client_module, "call_mcp_tool_with_error_flag", None)
    if not callable(flagged):
        return {
            "mode": None,
            "call": None,
            "error": "沙箱 mcp_client 运行时缺少 call_mcp_tool_with_error_flag",
        }
    dedicated_servers = {
        "dalton_alphaengine",
        "dalton_company_wiki",
        "dalton_guidepoint",
        "dalton_sales_notes",
        "dalton_tmtb",
        "dalton_funda_ai",
        "dalton_research_all",
    }
    if enabled & dedicated_servers:
        return {"mode": "dedicated", "call": flagged, "error": ""}
    return {
        "mode": None,
        "call": None,
        "error": f"工作区未启用专用研究连接器 MCP 服务器（{config_path}）",
    }


def _load_connector_transport() -> Any | None:
    import importlib.util
    from pathlib import Path

    helper_path = (
        Path(__file__).resolve().parents[2]
        / "dalton-conventions"
        / "scripts"
        / "connector_transport.py"
    )
    if not helper_path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("_dalton_connector_transport", helper_path)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def call_bridge_jsonrpc(tool_name: str, arguments: dict[str, Any], timeout: int = 120) -> dict[str, Any]:
    """Invoke dedicated MCP connectors directly (`<server>.<tool>`) or via `connector_transport` mapping."""
    del timeout
    ct = _load_connector_transport()
    if "." in tool_name:
        server, mcp_tool = tool_name.split(".", 1)
        if ct is not None and hasattr(ct, "call_dedicated_connector"):
            return ct.call_dedicated_connector(server, mcp_tool, arguments)
        return {
            "ok": False,
            "status": RESEARCHDATA_TRANSPORT_UNCONFIGURED,
            "error": f"缺少 connector_transport，无法直接调用 {server}.{mcp_tool}",
        }
    if ct is not None:
        server, mapped_tool, mapped_args = ct.resolve_dedicated_for_legacy_call(tool_name, arguments)
        if server and mapped_tool:
            return ct.call_connector_tool(server, mapped_tool, mapped_args)
        route = str(arguments.get("route") or "").strip().lower()
        if route and hasattr(ct, "resolve_connector_transport"):
            tr = ct.resolve_connector_transport(route)
            if tr.get("error"):
                return {
                    "ok": False,
                    "status": RESEARCHDATA_TRANSPORT_UNCONFIGURED,
                    "error": tr["error"],
                }

    transport = resolve_researchdata_transport()
    return {
        "ok": False,
        "status": RESEARCHDATA_TRANSPORT_UNCONFIGURED,
        "error": transport["error"] or f"无可用专用连接器处理 {tool_name}",
    }


def find_result_items(data: Any, _seen: set[int] | None = None) -> list[dict[str, Any]] | None:
    """Return the result list, or None when the payload has no result container.

    An empty list is a container (the call succeeded and matched nothing).
    `_declared_sources` and `_sources` are source labels, not result rows.
    Walks `results` / `items` / `documents` / `rows`, `structuredContent`, and
    nested `data`, including JSON packed into MCP content text.
    """
    if _seen is None:
        _seen = set()
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if not isinstance(data, dict):
        return None
    marker = id(data)
    if marker in _seen:
        return None
    _seen.add(marker)
    for key in _ITEM_KEYS:
        value = data.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    structured = data.get("structuredContent")
    if isinstance(structured, dict):
        for key in ("results", "data", "items", "documents"):
            value = structured.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
        nested = find_result_items(structured, _seen)
        if nested is not None:
            return nested
    inner = data.get("data")
    if isinstance(inner, list):
        return [item for item in inner if isinstance(item, dict)]
    if isinstance(inner, dict):
        nested = find_result_items(inner, _seen)
        if nested is not None:
            return nested
        found = _items_from_content_blocks(inner.get("content"), _seen)
        if found is not None:
            return found
    return _items_from_content_blocks(data.get("content"), _seen)


def _items_from_content_blocks(content: Any, seen: set[int]) -> list[dict[str, Any]] | None:
    if not isinstance(content, list):
        return None
    for block in content:
        if not isinstance(block, dict) or not isinstance(block.get("text"), str):
            continue
        try:
            parsed = json.loads(block["text"])
        except json.JSONDecodeError:
            continue
        nested = find_result_items(parsed, seen)
        if nested is not None:
            return nested
    return None


def extract_route_items(data: Any) -> list[dict[str, Any]]:
    """List form of find_result_items. Missing containers become an empty list."""
    found = find_result_items(data)
    return found if found is not None else []
