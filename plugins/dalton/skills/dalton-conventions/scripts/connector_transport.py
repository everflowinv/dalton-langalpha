#!/usr/bin/env python3
"""Unified sandbox connector transport helper for Dalton skills.

Resolves dedicated Batch 3b + Batch 4 MCP connectors (`dalton_sec`, `dalton_macro`,
`dalton_company_wiki`, `dalton_research_all`, `dalton_guidepoint`,
`dalton_sales_notes`, `dalton_tmtb`, `dalton_funda_ai`, `dalton_alphaengine`,
`dalton_office`, `dalton_estimates`, `dalton_cnhk`, `dalton_market_regime`,
`dalton_community`, `dalton_discord_history`) at highest priority whenever mounted
in the workspace MCP config **and** exposing the requested tool and parameters,
falling back to the legacy `researchdata` wrapper or explicit `DALTON_RESEARCHDATA_URL`
HTTP bridge only when the dedicated connector is absent (e.g. `b3b_steady` or rollback).
"""

from __future__ import annotations

import inspect
import json
import os
import urllib.request
from typing import Any

ROUTE_TO_DEDICATED_SERVER: dict[str, str] = {
    # Batch 3b public + host research connectors
    "sec": "dalton_sec",
    "macro": "dalton_macro",
    "fred": "dalton_macro",
    "treasury": "dalton_macro",
    "company-wiki": "dalton_company_wiki",
    "guidepoint": "dalton_guidepoint",
    "sales-notes": "dalton_sales_notes",
    "tmtb": "dalton_tmtb",
    "funda-ai": "dalton_funda_ai",
    "wechat-mp": "dalton_wechat_mp",
    "all": "dalton_research_all",
    "sales-mail": "dalton_research_all",
    # Batch 4 dedicated connectors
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

SEC_OPERATION_TO_TOOL: dict[str, str] = {
    "list-filings": "list_filings",
    "list_filings": "list_filings",
    "facts": "get_concept_facts",
    "get_concept_facts": "get_concept_facts",
    "company-facts": "get_company_facts",
    "get_company_facts": "get_company_facts",
    "search-concepts": "search_concepts",
    "search_concepts": "search_concepts",
    "smart-facts": "search_smart_facts",
    "search_smart_facts": "search_smart_facts",
    "financials": "get_financials",
    "get_financials": "get_financials",
    "ratios": "get_ratios",
    "get_ratios": "get_ratios",
    "search-filing": "search_filing_text",
    "search-text": "search_filing_text",
    "search_filing_text": "search_filing_text",
    "read-item": "read_filing_item",
    "read_filing_item": "read_filing_item",
    "attachments": "get_filing_attachments",
    "get_filing_attachments": "get_filing_attachments",
    "8k-events": "list_eight_k_events",
    "eight-k": "list_eight_k_events",
    "list_eight_k_events": "list_eight_k_events",
    "insiders": "list_insider_transactions",
    "insider": "list_insider_transactions",
    "list_insider_transactions": "list_insider_transactions",
}

# Pre-cutover Everflow mounts baseline `dalton_sec` (only `get_company_facts`
# and `list_filings` without `form`). Do not route extended SEC ops or
# single-form `list_filings(form=...)` to `dalton_sec` unless the mounted
# server's tool list / wrapper confirms the tool and parameter exist.
_BASELINE_DALTON_SEC_TOOLS: dict[str, frozenset[str]] = {
    "get_company_facts": frozenset(
        {"ticker", "concepts", "period", "restatement", "as_of", "fiscal_year_end_month"}
    ),
    "list_filings": frozenset({"ticker", "forms", "limit", "as_of"}),
}

MACRO_OPERATION_TO_TOOL: dict[str, str] = {
    "fred": "get_fred_series",
    "get_fred_series": "get_fred_series",
    "tga": "get_treasury_data",
    "debt": "get_treasury_data",
    "treasury": "get_treasury_data",
    "get_treasury_data": "get_treasury_data",
    "catalog": "list_macro_catalog",
    "list_macro_catalog": "list_macro_catalog",
}

# Research connectors whose MCP tools take top-level `(query, ticker, document, doc_id, start, end, limit, timeout, params)`
# rather than flattened filter kwargs.
_NESTED_PARAMS_SERVERS: frozenset[str] = frozenset(
    {
        "dalton_company_wiki",
        "dalton_guidepoint",
        "dalton_sales_notes",
        "dalton_tmtb",
        "dalton_funda_ai",
        "dalton_wechat_mp",
        "dalton_research_all",
        "dalton_alphaengine",
    }
)

_RESEARCH_TOP_LEVEL_KEYS: frozenset[str] = frozenset(
    {"query", "ticker", "document", "doc_id", "start", "end", "limit", "timeout", "filter_type", "roadshow_id"}
)

MIGRATED_RESEARCH_CONNECTORS: dict[str, str] = {
    "company-wiki": "dalton_company_wiki",
    "guidepoint": "dalton_guidepoint",
    "sales-notes": "dalton_sales_notes",
    "tmtb": "dalton_tmtb",
    "funda-ai": "dalton_funda_ai",
    "wechat-mp": "dalton_wechat_mp",
    "all": "dalton_research_all",
    "alphaengine": "dalton_alphaengine",
    "transcript": "dalton_alphaengine",
    "tmeet": "dalton_office",
    "gcal": "dalton_office",
    "discord-history": "dalton_discord_history",
}

COMMUNITY_ROUTE_TO_TOOL: dict[str, str] = {
    "xueqiu": "xueqiu",
    "employee": "employee",
    "last30days": "last30days",
    "x-timeline": "x_timeline",
}

LEGACY_SERVER = "researchdata"

BATCH4_COMMERCIAL_SERVERS: tuple[str, ...] = (
    "dalton_alphaengine",
    "dalton_office",
    "dalton_estimates",
    "dalton_cnhk",
    "dalton_market_regime",
    "dalton_community",
)

BATCH4_SERVERS: tuple[str, ...] = (
    *BATCH4_COMMERCIAL_SERVERS,
    "dalton_discord_history",
)


_VALID_CUTOVER_STATES: frozenset[str] = frozenset(
    {
        "core_split_public",
        "b3b_steady",
        "b4_forwarding",
        "b4_discord_only",
        "cutover_mode_conflict",
    }
)


def _load_mcp_config_dict(config_path: str | None = None) -> tuple[dict[str, Any] | None, str]:
    """Read top-level JSON object from workspace `.agents/tools/mcp_client_config.json`."""
    path = config_path or os.environ.get(
        "PTC_WORKSPACE_CONFIG", ".agents/tools/mcp_client_config.json"
    )
    try:
        with open(path, encoding="utf-8") as fh:
            cfg = json.load(fh)
    except OSError as exc:
        return None, f"无法读取工作区 MCP 配置（{path}）：{str(exc)[:160]}"
    except ValueError as exc:
        return None, f"工作区 MCP 配置不可解析（{path}）：{str(exc)[:160]}"
    if not isinstance(cfg, dict) or ("servers" in cfg and not isinstance(cfg["servers"], dict)):
        return (
            None,
            f"工作区 MCP 配置结构不对（{path}）：顶层须为 JSON 对象、servers 须为对象映射",
        )
    return cfg, ""


def resolve_cutover_state_name(*, config_path: str | None = None) -> str:
    """Resolve the unified connector cutover state name without failing if ``src`` is unavailable.

    Precedence:
    1. Server-resolved ``dalton_cutover_state`` / ``dalton_profile`` stamped into workspace
       ``mcp_client_config.json`` (authoritative in standard sandboxes that carry neither host
       env vars nor ``src.dalton``).
    2. Explicit deployment/cutover environment variables (``DALTON_PROFILE``, ``APP_ENV``,
       ``DALTON_BATCH4_CONNECTORS_ENABLED``, ``DALTON_BRIDGE_MCP_MODE``). Core mode is entered
       ONLY when an explicit core profile marker is present.
    3. Default when unreadable / unset: Everflow steady state (``b3b_steady``) — never Core and
       never Batch 4 unless ``b4_forwarding`` / ``b4_discord_only`` is explicitly read.
    """
    cfg, _err = _load_mcp_config_dict(config_path=config_path)
    if isinstance(cfg, dict):
        cfg_state = str(cfg.get("dalton_cutover_state") or "").strip().lower()
        if cfg_state in _VALID_CUTOVER_STATES:
            return cfg_state
        cfg_profile = str(cfg.get("dalton_profile") or "").strip().lower()
        if cfg_profile == "core":
            return "core_split_public"

    profile = os.environ.get("DALTON_PROFILE", "").strip().lower()
    app_env = os.environ.get("APP_ENV", "").strip().lower()
    raw_b4 = os.environ.get("DALTON_BATCH4_CONNECTORS_ENABLED", "").strip().lower()
    raw_mode = os.environ.get("DALTON_BRIDGE_MCP_MODE", "").strip().lower()

    if not any((profile, app_env, raw_b4, raw_mode)):
        return "b3b_steady"

    try:
        from src.dalton.capabilities import resolve_connector_cutover_state

        return str(resolve_connector_cutover_state().value)
    except ValueError:
        return "cutover_mode_conflict"
    except Exception:
        pass

    if profile not in {"", "everflow", "core"}:
        return "cutover_mode_conflict"
    if profile == "core" and app_env not in {"", "core"}:
        return "cutover_mode_conflict"
    if profile == "everflow" and app_env == "core":
        return "cutover_mode_conflict"
    if profile == "core" or app_env == "core":
        return "core_split_public"

    if raw_b4 in {"", "0", "false", "no", "off"}:
        b4_enabled = False
    elif raw_b4 in {"1", "true", "yes", "on"}:
        b4_enabled = True
    else:
        return "cutover_mode_conflict"

    mcp_mode = raw_mode or "full"
    if not b4_enabled and mcp_mode == "full":
        return "b3b_steady"
    if b4_enabled and mcp_mode == "forward_migrated":
        return "b4_forwarding"
    if b4_enabled and mcp_mode == "discord_only":
        return "b4_discord_only"
    return "cutover_mode_conflict"


def _is_server_enabled_in_config(servers: dict[str, Any] | None, name: str) -> bool:
    if servers is None:
        return False
    entry = servers.get(name)
    if entry is None:
        return False
    if isinstance(entry, dict) and entry.get("enabled") is False:
        return False
    return True


def resolve_batch4_plan_entry(
    server_name: str,
    *,
    config_path: str | None = None,
) -> str:
    """Resolve which entry shape a weekly plan script should emit for ``server_name``.

    Returns one of ``"dedicated"``, ``"legacy"``, or ``"unavailable"``:
    - Cutover state restricts which entry shapes are allowed (e.g. ``b3b_steady`` /
      rollback never allows Batch 4 dedicated calls even if a stale workspace MCP config
      still lists them; ``b4_discord_only`` never allows legacy bridge calls for migrated
      routes; ``dalton_sec`` legacy calls are retired in both ``b4_forwarding`` and
      ``b4_discord_only``).
    - When workspace MCP config is readable, it confirms whether the allowed target server
      is actually mounted and enabled — a missing server in a read config is NEVER promoted
      to mounted by cutover state alone.
    """
    state = resolve_cutover_state_name(config_path=config_path)
    servers, _err = load_mcp_servers_config(config_path=config_path)

    if server_name == "dalton_sec":
        if state == "core_split_public":
            if servers is None or _is_server_enabled_in_config(servers, "dalton_sec"):
                return "dedicated"
            return "unavailable"
        if state in ("b4_forwarding", "b4_discord_only"):
            if servers is None or _is_server_enabled_in_config(servers, "dalton_sec"):
                return "dedicated"
            return "unavailable"
        if state == "b3b_steady":
            if servers is None or _is_server_enabled_in_config(servers, LEGACY_SERVER):
                return "legacy"
            return "unavailable"
        return "unavailable"

    if state == "b3b_steady":
        if servers is None or _is_server_enabled_in_config(servers, LEGACY_SERVER):
            return "legacy"
        return "unavailable"

    if state == "b4_forwarding":
        if servers is None:
            return "dedicated"
        if _is_server_enabled_in_config(servers, server_name):
            return "dedicated"
        if _is_server_enabled_in_config(servers, LEGACY_SERVER):
            return "legacy"
        return "unavailable"

    if state == "b4_discord_only":
        if servers is None:
            return "dedicated"
        if _is_server_enabled_in_config(servers, server_name):
            return "dedicated"
        return "unavailable"

    return "unavailable"


def is_batch4_server_active(
    server_name: str | None = None,
    *,
    config_path: str | None = None,
) -> bool:
    """Return True only when cutover state allows Batch 4 AND the target server is mounted (or no config exists)."""
    if server_name:
        return resolve_batch4_plan_entry(server_name, config_path=config_path) == "dedicated"

    state = resolve_cutover_state_name(config_path=config_path)
    if state not in ("b4_forwarding", "b4_discord_only"):
        return False
    servers, _err = load_mcp_servers_config(config_path=config_path)
    if servers is not None:
        return any(_is_server_enabled_in_config(servers, srv) for srv in BATCH4_COMMERCIAL_SERVERS)
    return True


def load_mcp_servers_config(config_path: str | None = None) -> tuple[dict[str, Any] | None, str]:
    """Read `servers` mapping from workspace `.agents/tools/mcp_client_config.json`."""
    cfg, err = _load_mcp_config_dict(config_path=config_path)
    if cfg is None:
        return None, err
    return dict(cfg.get("servers") or {}), ""


def load_enabled_mcp_servers(config_path: str | None = None) -> tuple[set[str] | None, str]:
    """Read enabled MCP server names from workspace `.agents/tools/mcp_client_config.json`."""
    servers, err = load_mcp_servers_config(config_path=config_path)
    if servers is None:
        return None, err
    return set(servers.keys()), ""


def _tool_spec_supports_params(tool_spec: Any, required_params: set[str]) -> bool:
    if not required_params:
        return True
    if not isinstance(tool_spec, dict):
        return True
    schema = tool_spec.get("inputSchema") or tool_spec.get("input_schema") or tool_spec.get("parameters")
    if isinstance(schema, dict) and isinstance(schema.get("properties"), dict):
        props = set(schema["properties"].keys())
        return required_params.issubset(props)
    return True


def _check_config_tools_metadata(
    server_entry: Any,
    tool_name: str,
    required_params: set[str],
) -> bool | None:
    """Inspect explicit `tools` metadata inside `mcp_client_config.json` when present.

    Returns True/False if `tools` metadata is present and decisive, or None when absent.
    """
    if not isinstance(server_entry, dict):
        return None
    tools_meta = server_entry.get("tools")
    if tools_meta is None:
        return None
    if isinstance(tools_meta, dict):
        if tool_name not in tools_meta:
            return False
        return _tool_spec_supports_params(tools_meta[tool_name], required_params)
    if isinstance(tools_meta, list):
        for item in tools_meta:
            if isinstance(item, str) and item == tool_name:
                return True
            if isinstance(item, dict) and item.get("name") == tool_name:
                return _tool_spec_supports_params(item, required_params)
        return False
    return None


def _inspect_wrapper_tool_signature(
    server_name: str,
    tool_name: str,
    required_params: set[str],
) -> tuple[bool | None, str]:
    """Inspect generated sandbox wrapper `tools.<server_name>` for `tool_name` and parameters.

    Returns `(True, "")` when confirmed, `(False, reason)` when wrapper imports but does not
    expose the tool/params, or `(None, import_error_reason)` when the wrapper cannot be imported.
    """
    try:
        wrapper = __import__(f"tools.{server_name}", fromlist=[tool_name])
    except Exception as exc:  # noqa: BLE001
        return None, f"无法导入沙箱包装模块 tools.{server_name}（{str(exc)[:160]}）"
    fn = getattr(wrapper, tool_name, None)
    if not callable(fn):
        return False, f"tools.{server_name} 未暴露工具 {tool_name}"
    if not required_params:
        return True, ""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return True, ""
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
        return True, ""
    accepted = set(sig.parameters.keys())
    missing = sorted(required_params - accepted)
    if missing:
        return False, f"tools.{server_name}.{tool_name} 缺少参数 {', '.join(missing)}"
    return True, ""


def _check_wrapper_tool_signature(
    server_name: str,
    tool_name: str,
    required_params: set[str],
) -> bool | None:
    """Inspect generated sandbox wrapper `tools.<server_name>` for `tool_name` and parameters.

    Returns True/False when the wrapper module can be imported, or None when unavailable.
    """
    verdict, _ = _inspect_wrapper_tool_signature(server_name, tool_name, required_params)
    return verdict


def _diagnose_server_tool_support(
    server_name: str,
    tool_name: str | None,
    *,
    required_params: set[str] | list[str] | tuple[str, ...] | None = None,
    servers_cfg: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    """Return `(supported, reason)` strictly from discovered `tools` metadata or wrapper signature."""
    if not servers_cfg or server_name not in servers_cfg:
        return False, f"工作区未启用 {server_name} MCP 服务器"
    server_entry = servers_cfg.get(server_name)
    if isinstance(server_entry, dict) and server_entry.get("enabled") is False:
        return False, f"{server_name} MCP 服务器已禁用"
    if not tool_name:
        return True, ""

    req_set = {str(k) for k in (required_params or ()) if k}

    # 1. Explicit tool manifest in config (if present)
    cfg_verdict = _check_config_tools_metadata(server_entry, tool_name, req_set)
    if cfg_verdict is not None:
        if cfg_verdict:
            return True, ""
        return (
            False,
            f"{server_name} 配置的 tools 清单未包含 {tool_name}"
            + (f"（需要参数 {', '.join(sorted(req_set))}）" if req_set else ""),
        )

    # 2. Generated sandbox wrapper module `tools.<server_name>` (ground truth in live sandboxes)
    wrapper_verdict, wrapper_reason = _inspect_wrapper_tool_signature(server_name, tool_name, req_set)
    if wrapper_verdict is not None:
        return wrapper_verdict, wrapper_reason

    # 3. Fail-closed whenever neither explicit `tools` metadata nor an importable
    #    `tools.<server_name>` wrapper confirms the requested tool and parameters exist.
    return (
        False,
        f"{wrapper_reason}，且 {server_name} 配置缺少 tools 清单，无法确认工具 {tool_name}",
    )


def server_supports_tool(
    server_name: str,
    tool_name: str | None,
    *,
    required_params: set[str] | list[str] | tuple[str, ...] | None = None,
    servers_cfg: dict[str, Any] | None = None,
) -> bool:
    """Return True only when `server_name` is mounted AND exposes `tool_name` + `required_params`."""
    supported, _ = _diagnose_server_tool_support(
        server_name,
        tool_name,
        required_params=required_params,
        servers_cfg=servers_cfg,
    )
    return supported


def _resolve_mcp_callable(server_name: str) -> tuple[Any, str]:
    try:
        import mcp_client as mcp_client_module  # type: ignore
    except Exception as exc:  # noqa: BLE001
        return None, f"沙箱缺少 mcp_client 运行时（{str(exc)[:200]}）"
    flagged = getattr(mcp_client_module, "call_mcp_tool_with_error_flag", None)
    if callable(flagged):
        return flagged, ""
    try:
        wrapper = __import__(f"tools.{server_name}", fromlist=["_call_mcp_tool"])
    except Exception as exc:  # noqa: BLE001
        return None, f"无法导入沙箱包装模块 tools.{server_name}（{str(exc)[:200]}）"
    call_fn = getattr(wrapper, "_call_mcp_tool", None)
    if not callable(call_fn):
        return None, f"tools.{server_name} 模块缺少 _call_mcp_tool"
    return call_fn, ""


def resolve_connector_transport(
    route: str,
    *,
    prefer_dedicated: bool = True,
    config_path: str | None = None,
    tool_name: str | None = None,
    required_params: set[str] | list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Resolve the active transport for a logical research/finance/macro/community route.

    Priority (§3.1 #1 — dedicated connectors always win over env bridge overrides):
      1. When `prefer_dedicated=True` and the route's dedicated MCP server is mounted in
         `.agents/tools/mcp_client_config.json` AND exposes `tool_name` + `required_params`
         -> `mode="dedicated"`.
      2. Explicit `DALTON_RESEARCHDATA_URL` HTTP fallback (only when dedicated connector is
         absent/unsupported, e.g. `b3b_steady` or rollback) -> `mode="bridge"`.
      3. Legacy `researchdata` MCP server when mounted -> `mode="legacy"`, `server="researchdata"`.
      4. Dedicated server fallback if `prefer_dedicated=False` and `researchdata` is absent.
    """
    servers_cfg, err = load_mcp_servers_config(config_path=config_path)
    dedicated_server = ROUTE_TO_DEDICATED_SERVER.get(route)
    reasons: list[str] = []

    def _try_dedicated() -> dict[str, Any] | None:
        if not dedicated_server or not servers_cfg or dedicated_server not in servers_cfg:
            return None
        supported, support_err = _diagnose_server_tool_support(
            dedicated_server,
            tool_name,
            required_params=required_params,
            servers_cfg=servers_cfg,
        )
        if not supported:
            if support_err:
                reasons.append(support_err)
            return None
        call_fn, call_err = _resolve_mcp_callable(dedicated_server)
        if callable(call_fn):
            return {
                "mode": "dedicated",
                "server": dedicated_server,
                "call": call_fn,
                "error": "",
            }
        if call_err:
            reasons.append(call_err)
        return None

    # 1. Dedicated connector has highest priority (cannot be hijacked by DALTON_RESEARCHDATA_URL).
    if prefer_dedicated:
        ded_hit = _try_dedicated()
        if ded_hit is not None:
            return ded_hit

    # 2. Explicit DALTON_RESEARCHDATA_URL HTTP bridge fallback (pre-cutover / rollback / tests).
    bridge_url = os.environ.get("DALTON_RESEARCHDATA_URL", "").strip()
    if bridge_url:
        return {
            "mode": "bridge",
            "server": LEGACY_SERVER,
            "call": bridge_url,
            "error": "",
        }

    if servers_cfg is None:
        return {"mode": None, "server": None, "call": None, "error": err}

    # 3. Legacy `researchdata` MCP wrapper fallback when mounted (`b3b_steady` / rollback).
    if LEGACY_SERVER in servers_cfg:
        call_fn, call_err = _resolve_mcp_callable(LEGACY_SERVER)
        if callable(call_fn):
            return {
                "mode": "legacy",
                "server": LEGACY_SERVER,
                "call": call_fn,
                "error": "",
            }
        if call_err:
            reasons.append(call_err)

    # 4. Dedicated server fallback when `prefer_dedicated=False` and `researchdata` is absent.
    if not prefer_dedicated:
        ded_hit = _try_dedicated()
        if ded_hit is not None:
            return ded_hit

    wanted = dedicated_server or LEGACY_SERVER
    if reasons:
        detail = "；".join(dict.fromkeys(reasons))
        err_msg = f"无法为路由 {route} 选择可用入口（已检查 {wanted} / {LEGACY_SERVER}）：{detail}"
    else:
        err_msg = f"工作区未启用 {wanted} 或 {LEGACY_SERVER} MCP 服务器"
    return {
        "mode": None,
        "server": None,
        "call": None,
        "error": err_msg,
    }


def _normalize_wrapper_output(result: Any) -> dict[str, Any]:
    is_error = False
    value = result
    if isinstance(result, tuple) and len(result) == 2 and isinstance(result[0], bool):
        is_error, value = result
    if isinstance(value, str):
        raw = value.strip()
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            return {
                "ok": False,
                "status": "invalid_format",
                "error": raw[:300] if raw else "empty_response",
            }
    if not isinstance(value, dict):
        return {
            "ok": False,
            "status": "invalid_format",
            "error": f"non-dict response ({type(value).__name__})",
            "data": value,
        }
    ok_val = value.get("ok")
    status_val = str(value.get("status") or "").strip()
    err_val = value.get("error")
    is_ok = (
        not is_error
        and not bool(value.get("isError"))
        and ok_val is not False
        and not (isinstance(err_val, str) and err_val.strip())
        and status_val not in ("error", "failed")
    )
    return {
        "ok": is_ok,
        "status": (status_val or "ok") if is_ok else (status_val or "error"),
        "error": None if is_ok else str(err_val or value.get("message") or "connector_call_failed"),
        "data": value,
    }


def _call_bridge_http(
    bridge_url: str,
    tool_name: str,
    arguments: dict[str, Any],
    timeout: int = 120,
) -> dict[str, Any]:
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool_name, "arguments": arguments},
    }
    req = urllib.request.Request(
        bridge_url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "status": "exception", "error": str(exc)[:300]}
    if isinstance(raw, dict) and raw.get("error"):
        return {"ok": False, "status": "rpc_error", "error": str(raw.get("error"))}
    res = raw.get("result") or {}
    content = res.get("content") or []
    if content and isinstance(content[0], dict) and content[0].get("text"):
        return _normalize_wrapper_output((bool(res.get("isError", False)), content[0]["text"]))
    return _normalize_wrapper_output((bool(res.get("isError", False)), res))


def call_connector_tool(
    server_name: str,
    tool_name: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    """Call a specific MCP server tool via sandbox mcp_client wrapper."""
    call_fn, err = _resolve_mcp_callable(server_name)
    if not callable(call_fn):
        return {"ok": False, "status": "unconfigured", "error": err}
    try:
        raw = call_fn(server_name, tool_name, arguments)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "status": "exception", "error": str(exc)[:300]}
    return _normalize_wrapper_output(raw)


def call_dedicated_connector(
    server_name: str,
    tool_name: str,
    arguments: dict[str, Any],
    *,
    config_path: str | None = None,
) -> dict[str, Any]:
    """Call a dedicated Batch 3b MCP connector directly without falling back to `researchdata`."""
    servers_cfg, cfg_err = load_mcp_servers_config(config_path=config_path)
    if servers_cfg is None:
        return {"ok": False, "status": "unconfigured", "error": cfg_err}
    supported, support_err = _diagnose_server_tool_support(
        server_name,
        tool_name,
        required_params=set(arguments.keys()),
        servers_cfg=servers_cfg,
    )
    if not supported:
        return {"ok": False, "status": "unconfigured", "error": support_err}
    return call_connector_tool(server_name, tool_name, arguments)


def _prepare_sec_dedicated_args(operation: str, arguments: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    tool_name = SEC_OPERATION_TO_TOOL.get(operation, operation)
    args: dict[str, Any] = {}
    nested = arguments.get("params")
    if isinstance(nested, dict):
        for nk, nv in nested.items():
            if nv is not None:
                args[nk] = nv
    for k, v in arguments.items():
        if k in ("route", "operation", "params") or v is None:
            continue
        args[k] = v
    # Legacy `sec` `list-filings` defaulted omitted `form` to "10-Q" (data_gateway.py:173).
    if tool_name == "list_filings" and "form" not in args and "forms" not in args:
        args["form"] = "10-Q"
    return tool_name, args


def _prepare_research_dedicated_args(
    route: str,
    operation: str,
    arguments: dict[str, Any],
) -> tuple[str, str, dict[str, Any]]:
    """Build `(server_name, tool_name, call_args)` matching each dedicated server's real schema."""
    server_name = ROUTE_TO_DEDICATED_SERVER.get(route, "")
    if route == "sales-mail":
        tool_name = "sales_mail"
    elif route == "transcript":
        tool_name = "transcript"
    elif route in ("tmeet", "gcal"):
        tool_name = route
    elif route == "discord-history":
        tool_name = "research"
    else:
        tool_name = operation

    if route == "discord-history":
        call_args: dict[str, Any] = {"route": "discord-history"}
        if operation:
            call_args["operation"] = operation
        else:
            call_args["operation"] = "list_messages"
        for key, value in arguments.items():
            if key in ("route", "operation") or value is None:
                continue
            call_args[key] = value
        return server_name, tool_name, call_args

    if route in ("tmeet", "gcal"):
        call_args = {"operation": operation} if operation else {}
        for key, value in arguments.items():
            if key in ("route", "operation") or value is None:
                continue
            call_args[key] = value
        return server_name, tool_name, call_args

    if server_name in _NESTED_PARAMS_SERVERS:
        nested: dict[str, Any] = {}
        raw_nested = arguments.get("params")
        if isinstance(raw_nested, dict):
            for nk, nv in raw_nested.items():
                if nv is not None:
                    nested[nk] = nv
        call_args = {}
        if route == "sales-mail" and operation:
            call_args["operation"] = operation
        for key, value in arguments.items():
            if key in ("route", "operation", "params") or value is None:
                continue
            if key in _RESEARCH_TOP_LEVEL_KEYS:
                call_args[key] = value
            else:
                nested.setdefault(key, value)
        if nested:
            call_args["params"] = nested
        return server_name, tool_name, call_args

    flat_args: dict[str, Any] = {}
    raw_nested = arguments.get("params")
    if isinstance(raw_nested, dict):
        for nk, nv in raw_nested.items():
            if nv is not None:
                flat_args[nk] = nv
    for key, value in arguments.items():
        if key in ("route", "operation", "params") or value is None:
            continue
        flat_args[key] = value
    return server_name, tool_name, flat_args


def _prepare_finance_dedicated_args(
    route: str,
    operation: str,
    arguments: dict[str, Any],
) -> tuple[str, str, dict[str, Any]]:
    if route == "sec":
        tool_name, args = _prepare_sec_dedicated_args(operation, arguments)
        return "dalton_sec", tool_name, args
    if route == "estimates":
        tool_name = operation or "consensus"
        args = {k: v for k, v in arguments.items() if k not in ("route", "operation") and v is not None}
        return "dalton_estimates", tool_name, args
    if route == "cn-hk":
        tool_name = operation or "filings"
        args = {k: v for k, v in arguments.items() if k not in ("route", "operation") and v is not None}
        return "dalton_cnhk", tool_name, args
    return "", "", {}


def _prepare_community_dedicated_args(
    route: str,
    operation: str,
    arguments: dict[str, Any],
) -> tuple[str, str, dict[str, Any]]:
    tool_name = COMMUNITY_ROUTE_TO_TOOL.get(route, "")
    if not tool_name:
        return "", "", {}
    args = {k: v for k, v in arguments.items() if k != "route" and v is not None}
    if route == "last30days":
        args.pop("operation", None)
    elif operation and "operation" not in args:
        args["operation"] = operation
    return "dalton_community", tool_name, args


def resolve_dedicated_for_legacy_call(
    tool_name: str,
    arguments: dict[str, Any],
    *,
    config_path: str | None = None,
) -> tuple[str | None, str | None, dict[str, Any]]:
    """Map a legacy `(tool_name, arguments)` call to a dedicated Batch 3b/4 MCP tool when supported.

    Checks that the target server is mounted in workspace MCP config AND exposes
    the mapped tool and required parameters. Returns `(None, None, {})` when the
    call should continue to the legacy `researchdata` wrapper.
    """
    route = str(arguments.get("route") or "").strip().lower()
    operation = str(arguments.get("operation") or "").strip()

    if tool_name == "finance":
        if route == "sec":
            if operation not in SEC_OPERATION_TO_TOOL:
                return None, None, {}
            server, mapped_tool, mapped_args = _prepare_finance_dedicated_args(
                route, operation, arguments
            )
        elif route in ("estimates", "cn-hk"):
            server, mapped_tool, mapped_args = _prepare_finance_dedicated_args(
                route, operation, arguments
            )
        else:
            return None, None, {}
        if not server or not mapped_tool:
            return None, None, {}
        servers_cfg, _ = load_mcp_servers_config(config_path=config_path)
        if not server_supports_tool(
            server,
            mapped_tool,
            required_params=set(mapped_args.keys()),
            servers_cfg=servers_cfg,
        ):
            return None, None, {}
        return server, mapped_tool, mapped_args

    if tool_name == "macro":
        if route in ("fred", "treasury", "macro"):
            op_clean = (operation or route).strip().lower()
            mapped_tool = MACRO_OPERATION_TO_TOOL.get(op_clean)
            if not mapped_tool:
                return None, None, {}
            mapped_args = {
                k: v for k, v in arguments.items() if k not in ("route", "operation") and v is not None
            }
            if op_clean in ("tga", "debt") and "dataset" not in mapped_args:
                mapped_args["dataset"] = op_clean
            server = "dalton_macro"
        elif route == "market-regime":
            mapped_tool = operation or "snapshot"
            mapped_args = {
                k: v for k, v in arguments.items() if k not in ("route", "operation") and v is not None
            }
            server = "dalton_market_regime"
        else:
            return None, None, {}
        servers_cfg, _ = load_mcp_servers_config(config_path=config_path)
        if not server_supports_tool(
            server,
            mapped_tool,
            required_params=set(mapped_args.keys()),
            servers_cfg=servers_cfg,
        ):
            return None, None, {}
        return server, mapped_tool, mapped_args

    if tool_name == "community" and route in COMMUNITY_ROUTE_TO_TOOL:
        server, mapped_tool, mapped_args = _prepare_community_dedicated_args(
            route, operation, arguments
        )
        if not server or not mapped_tool:
            return None, None, {}
        servers_cfg, _ = load_mcp_servers_config(config_path=config_path)
        if not server_supports_tool(
            server,
            mapped_tool,
            required_params=set(mapped_args.keys()),
            servers_cfg=servers_cfg,
        ):
            return None, None, {}
        return server, mapped_tool, mapped_args

    if tool_name == "research" and route in ROUTE_TO_DEDICATED_SERVER and (
        operation or route in ("transcript", "discord-history")
    ):
        server, mapped_tool, mapped_args = _prepare_research_dedicated_args(
            route, operation, arguments
        )
        if not server or not mapped_tool:
            return None, None, {}
        servers_cfg, _ = load_mcp_servers_config(config_path=config_path)
        if not server_supports_tool(
            server,
            mapped_tool,
            required_params=set(mapped_args.keys()),
            servers_cfg=servers_cfg,
        ):
            return None, None, {}
        return server, mapped_tool, mapped_args

    return None, None, {}


def call_sec_operation(
    operation: str,
    arguments: dict[str, Any],
    *,
    prefer_dedicated: bool = True,
    timeout: int = 120,
    config_path: str | None = None,
) -> dict[str, Any]:
    """Invoke an SEC operation on `dalton_sec` (when tool & params are supported) or legacy `researchdata.finance`."""
    tool_name, args = _prepare_sec_dedicated_args(operation, arguments)
    transport = resolve_connector_transport(
        "sec",
        prefer_dedicated=prefer_dedicated,
        config_path=config_path,
        tool_name=tool_name,
        required_params=set(args.keys()),
    )
    if transport["mode"] == "dedicated":
        try:
            raw = transport["call"](transport["server"], tool_name, args)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "status": "exception", "error": str(exc)[:300]}
        return _normalize_wrapper_output(raw)
    legacy_args = {"route": "sec", "operation": operation, **arguments}
    if transport["mode"] == "bridge":
        return _call_bridge_http(transport["call"], "finance", legacy_args, timeout=timeout)
    if transport["mode"] == "legacy":
        try:
            raw = transport["call"](LEGACY_SERVER, "finance", legacy_args)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "status": "exception", "error": str(exc)[:300]}
        return _normalize_wrapper_output(raw)
    return {"ok": False, "status": "unconfigured", "error": transport["error"]}


def call_macro_operation(
    operation: str,
    arguments: dict[str, Any],
    *,
    prefer_dedicated: bool = True,
    timeout: int = 120,
    config_path: str | None = None,
) -> dict[str, Any]:
    """Invoke a macro operation on `dalton_macro` (when supported) or legacy `researchdata.macro`."""
    op_clean = str(operation or "").strip().lower()
    route_key = "treasury" if op_clean in ("tga", "debt", "treasury", "get_treasury_data") else "fred"
    tool_name = MACRO_OPERATION_TO_TOOL.get(operation, operation)
    ded_args = {k: v for k, v in arguments.items() if k not in ("route", "operation") and v is not None}
    if op_clean in ("tga", "debt") and "dataset" not in ded_args:
        ded_args["dataset"] = op_clean
    transport = resolve_connector_transport(
        route_key,
        prefer_dedicated=prefer_dedicated,
        config_path=config_path,
        tool_name=tool_name,
        required_params=set(ded_args.keys()),
    )
    if transport["mode"] == "dedicated":
        try:
            raw = transport["call"](transport["server"], tool_name, ded_args)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "status": "exception", "error": str(exc)[:300]}
        return _normalize_wrapper_output(raw)
    legacy_args: dict[str, Any] = {
        k: v for k, v in arguments.items() if k not in ("route", "operation") and v is not None
    }
    legacy_args["route"] = route_key
    if route_key == "treasury":
        legacy_args["operation"] = "treasury"
        if op_clean in ("tga", "debt") and "dataset" not in legacy_args:
            legacy_args["dataset"] = op_clean
    if transport["mode"] == "bridge":
        return _call_bridge_http(transport["call"], "macro", legacy_args, timeout=timeout)
    if transport["mode"] == "legacy":
        try:
            raw = transport["call"](LEGACY_SERVER, "macro", legacy_args)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "status": "exception", "error": str(exc)[:300]}
        return _normalize_wrapper_output(raw)
    return {"ok": False, "status": "unconfigured", "error": transport["error"]}


def call_research_route(
    route: str,
    operation: str,
    arguments: dict[str, Any] | None = None,
    *,
    prefer_dedicated: bool = True,
    timeout: int = 120,
    config_path: str | None = None,
) -> dict[str, Any]:
    """Invoke a research connector operation on its dedicated MCP server or legacy `researchdata`."""
    args_in = dict(arguments or {})
    _srv, tool_name, ded_args = _prepare_research_dedicated_args(route, operation, args_in)
    transport = resolve_connector_transport(
        route,
        prefer_dedicated=prefer_dedicated,
        config_path=config_path,
        tool_name=tool_name,
        required_params=set(ded_args.keys()),
    )
    if transport["mode"] == "dedicated":
        try:
            raw = transport["call"](transport["server"], tool_name, ded_args)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "status": "exception", "error": str(exc)[:300]}
        return _normalize_wrapper_output(raw)
    legacy_args = {"route": route, "operation": operation, **args_in}
    if transport["mode"] == "bridge":
        return _call_bridge_http(transport["call"], "research", legacy_args, timeout=timeout)
    if transport["mode"] == "legacy":
        try:
            raw = transport["call"](LEGACY_SERVER, "research", legacy_args)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "status": "exception", "error": str(exc)[:300]}
        return _normalize_wrapper_output(raw)
    return {"ok": False, "status": "unconfigured", "error": transport["error"]}


def call_finance_route(
    route: str,
    operation: str,
    arguments: dict[str, Any] | None = None,
    *,
    prefer_dedicated: bool = True,
    timeout: int = 120,
    config_path: str | None = None,
) -> dict[str, Any]:
    """Invoke a finance connector (`sec`, `estimates`, `cn-hk`) on its dedicated MCP server or legacy `researchdata`."""
    if route == "sec":
        return call_sec_operation(
            operation,
            dict(arguments or {}),
            prefer_dedicated=prefer_dedicated,
            timeout=timeout,
            config_path=config_path,
        )
    args_in = dict(arguments or {})
    _srv, tool_name, ded_args = _prepare_finance_dedicated_args(route, operation, args_in)
    transport = resolve_connector_transport(
        route,
        prefer_dedicated=prefer_dedicated,
        config_path=config_path,
        tool_name=tool_name,
        required_params=set(ded_args.keys()),
    )
    if transport["mode"] == "dedicated":
        try:
            raw = transport["call"](transport["server"], tool_name, ded_args)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "status": "exception", "error": str(exc)[:300]}
        return _normalize_wrapper_output(raw)
    legacy_args = {"route": route, "operation": operation, **args_in}
    if transport["mode"] == "bridge":
        return _call_bridge_http(transport["call"], "finance", legacy_args, timeout=timeout)
    if transport["mode"] == "legacy":
        try:
            raw = transport["call"](LEGACY_SERVER, "finance", legacy_args)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "status": "exception", "error": str(exc)[:300]}
        return _normalize_wrapper_output(raw)
    return {"ok": False, "status": "unconfigured", "error": transport["error"]}


def call_community_route(
    route: str,
    operation: str = "",
    arguments: dict[str, Any] | None = None,
    *,
    prefer_dedicated: bool = True,
    timeout: int = 120,
    config_path: str | None = None,
) -> dict[str, Any]:
    """Invoke a community connector (`xueqiu`, `employee`, `last30days`, `x-timeline`) on `dalton_community` or legacy fallback."""
    args_in = dict(arguments or {})
    _srv, tool_name, ded_args = _prepare_community_dedicated_args(route, operation, args_in)
    transport = resolve_connector_transport(
        route,
        prefer_dedicated=prefer_dedicated,
        config_path=config_path,
        tool_name=tool_name,
        required_params=set(ded_args.keys()),
    )
    if transport["mode"] == "dedicated":
        try:
            raw = transport["call"](transport["server"], tool_name, ded_args)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "status": "exception", "error": str(exc)[:300]}
        return _normalize_wrapper_output(raw)
    legacy_args: dict[str, Any] = {"route": route, **args_in}
    if operation:
        legacy_args.setdefault("operation", operation)
    if transport["mode"] == "bridge":
        return _call_bridge_http(transport["call"], "community", legacy_args, timeout=timeout)
    if transport["mode"] == "legacy":
        try:
            raw = transport["call"](LEGACY_SERVER, "community", legacy_args)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "status": "exception", "error": str(exc)[:300]}
        return _normalize_wrapper_output(raw)
    return {"ok": False, "status": "unconfigured", "error": transport["error"]}


def call_office_route(
    route: str,
    operation: str,
    arguments: dict[str, Any] | None = None,
    *,
    prefer_dedicated: bool = True,
    timeout: int = 120,
    config_path: str | None = None,
) -> dict[str, Any]:
    """Invoke `tmeet` or `gcal` on `dalton_office` (dedicated highest priority) or legacy fallback."""
    return call_research_route(
        route,
        operation,
        arguments,
        prefer_dedicated=prefer_dedicated,
        timeout=timeout,
        config_path=config_path,
    )


def call_market_regime_route(
    operation: str = "snapshot",
    arguments: dict[str, Any] | None = None,
    *,
    prefer_dedicated: bool = True,
    timeout: int = 65,
    config_path: str | None = None,
) -> dict[str, Any]:
    """Invoke `market-regime` on `dalton_market_regime` (dedicated highest priority) or legacy fallback."""
    args_in = dict(arguments or {})
    tool_name = str(operation or "snapshot").strip() or "snapshot"
    ded_args = {k: v for k, v in args_in.items() if k not in ("route", "operation") and v is not None}
    transport = resolve_connector_transport(
        "market-regime",
        prefer_dedicated=prefer_dedicated,
        config_path=config_path,
        tool_name=tool_name,
        required_params=set(ded_args.keys()),
    )
    if transport["mode"] == "dedicated":
        try:
            raw = transport["call"](transport["server"], tool_name, ded_args)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "status": "exception", "error": str(exc)[:300]}
        return _normalize_wrapper_output(raw)
    legacy_args = {"route": "market-regime", "operation": tool_name, **ded_args}
    if transport["mode"] == "bridge":
        return _call_bridge_http(transport["call"], "macro", legacy_args, timeout=timeout)
    if transport["mode"] == "legacy":
        try:
            raw = transport["call"](LEGACY_SERVER, "macro", legacy_args)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "status": "exception", "error": str(exc)[:300]}
        return _normalize_wrapper_output(raw)
    return {"ok": False, "status": "unconfigured", "error": transport["error"]}


def call_discord_history(
    arguments: dict[str, Any] | None = None,
    *,
    operation: str = "list_messages",
    prefer_dedicated: bool = True,
    timeout: int = 90,
    config_path: str | None = None,
) -> dict[str, Any]:
    """Invoke `discord-history` on `dalton_discord_history.research` or fallback to legacy `researchdata`."""
    return call_research_route(
        "discord-history",
        operation,
        arguments,
        prefer_dedicated=prefer_dedicated,
        timeout=timeout,
        config_path=config_path,
    )
