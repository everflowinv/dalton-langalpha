"""HTTP JSON-RPC client for ``dalton-research-host`` and extra plugin loader.

Core-universal module (zero deployment-specific or single-vendor identifiers):
- Signs per-request caller identity headers via ``src.dalton.sandbox_caller_identity.sign_caller_token``
  with ``user`` set to the active MCP principal's ``user_id``.
- Enforces a 25-second upstream timeout budget (fitting inside the 28-second tool guard).
- Discovers and loads optional MCP gateway tool plugins declared under
  ``extensions["ai.dalton"]["mcp_gateway"]`` in ``DALTON_EXTRA_PLUGINS_DIR``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import hashlib
import importlib.util
import inspect
import json
import logging
import os
from pathlib import Path
import re
import sys
import time
from typing import Any
from uuid import uuid4

import httpx

from src.dalton.capabilities import CapabilityId, effective_capabilities
from src.dalton.mcp_gateway.guards import McpToolError
from src.dalton.plugin_loader import DALTON_EXTENSION_NAMESPACE, iter_extra_plugin_dirs
from src.dalton.profile import DeploymentProfile, resolve_profile
from src.dalton.sandbox_caller_identity import sign_caller_token
from src.dalton.settings import (
    get_dalton_research_host_base_url,
    get_dalton_research_host_token,
)

logger = logging.getLogger(__name__)

RESEARCH_HOST_TIMEOUT_SECONDS: float = 25.0
CALLER_TOKEN_TTL_SECONDS: int = 300

_TRUTHY_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_FALSY_VALUES: frozenset[str] = frozenset({"0", "false", "no", "off"})
_CONNECTOR_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

_research_host_client_singleton: ResearchHostClient | None = None


def build_research_host_headers(
    *,
    user_id: str | None = None,
    mcp_token: str | None = None,
    timeout_s: float = RESEARCH_HOST_TIMEOUT_SECONDS,
) -> dict[str, str]:
    """Build JSON-RPC request headers for ``dalton-research-host``.

    Signs ``X-Dalton-Caller-Token`` via ``sign_caller_token({"user": user_id})``
    whenever ``user_id`` is provided so the research host attributes rate limits,
    access policy, and audit logs to the authenticated MCP user.
    """
    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-Dalton-Request-Timeout-Ms": str(max(1_000, int(float(timeout_s) * 1000))),
    }
    token = (
        str(mcp_token).strip()
        if mcp_token is not None
        else get_dalton_research_host_token()
    )
    if token:
        headers["Authorization"] = f"Bearer {token}"

    cleaned_user = str(user_id or "").strip()
    if cleaned_user:
        signed = sign_caller_token(
            {"user": cleaned_user},
            exp=int(time.time()) + CALLER_TOKEN_TTL_SECONDS,
        )
        if signed:
            headers["X-Dalton-Caller-Scope"] = "per-request"
            headers["X-Dalton-Caller-Token"] = signed
    return headers


def _extract_mcp_payload(body: Any) -> dict[str, Any]:
    """Extract tool payload dict from a JSON-RPC 2.0 MCP ``tools/call`` response."""
    if not isinstance(body, dict):
        return {}
    if isinstance(body.get("error"), dict):
        err = body["error"]
        msg = str(err.get("message") or "研究宿主调用失败。")
        raise McpToolError("upstream_error", msg, retryable=False)

    result = body.get("result")
    if isinstance(result, dict):
        structured = result.get("structuredContent")
        if isinstance(structured, dict):
            return structured
        content = result.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    raw_text = str(block.get("text") or "").strip()
                    if not raw_text:
                        continue
                    try:
                        parsed = json.loads(raw_text)
                        if isinstance(parsed, dict):
                            return parsed
                    except json.JSONDecodeError:
                        return {"ok": not bool(result.get("isError")), "text": raw_text}
        return result
    return body


class ResearchHostClient:
    """Async JSON-RPC 2.0 client targeting ``dalton-research-host`` (``:8951``)."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        mcp_token: str | None = None,
        timeout_s: float = RESEARCH_HOST_TIMEOUT_SECONDS,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/") if isinstance(base_url, str) and base_url.strip() else None
        self._mcp_token = mcp_token
        self._timeout_s = max(1.0, float(timeout_s))
        self._http_client = http_client
        self._owns_client = http_client is None

    @property
    def timeout_s(self) -> float:
        return self._timeout_s

    def _resolve_base_url(self) -> str:
        if self._base_url:
            return self._base_url
        resolved = get_dalton_research_host_base_url().strip().rstrip("/")
        if not resolved:
            raise McpToolError(
                "service_unavailable",
                "研究库服务未配置或暂不可用。",
                retryable=True,
                retry_after_s=15,
            )
        return resolved

    def _get_http_client(self) -> httpx.AsyncClient:
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(
                timeout=httpx.Timeout(self._timeout_s),
            )
            self._owns_client = True
        return self._http_client

    async def aclose(self) -> None:
        if self._owns_client and self._http_client is not None:
            await self._http_client.aclose()
            self._http_client = None

    async def call_tool(
        self,
        connector_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        user_id: str | None = None,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        """Invoke ``POST /mcp/{connector_id}`` ``tools/call`` with caller identity headers."""
        clean_connector = str(connector_id or "").strip().lower()
        if not _CONNECTOR_ID_RE.fullmatch(clean_connector):
            raise McpToolError("invalid_argument", "无效的数据源路由标识。")
        clean_tool = str(tool_name or "").strip()
        if not clean_tool:
            raise McpToolError("invalid_argument", "工具名称不能为空。")

        eff_timeout = self._timeout_s if timeout_s is None else max(1.0, min(float(timeout_s), self._timeout_s))
        base_url = self._resolve_base_url()
        url = f"{base_url}/mcp/{clean_connector}"
        headers = build_research_host_headers(
            user_id=user_id,
            mcp_token=self._mcp_token,
            timeout_s=eff_timeout,
        )
        rpc_body: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": uuid4().hex[:12],
            "method": "tools/call",
            "params": {
                "name": clean_tool,
                "arguments": dict(arguments or {}),
            },
        }

        client = self._get_http_client()
        try:
            resp = await client.post(
                url,
                json=rpc_body,
                headers=headers,
                timeout=eff_timeout,
            )
        except httpx.TimeoutException as exc:
            raise McpToolError(
                "timeout",
                "研究库查询超时（25秒），请缩小查询范围或稍后重试。",
                retryable=True,
                retry_after_s=5,
                audit_status="timeout",
            ) from exc
        except httpx.HTTPError as exc:
            logger.warning(
                "Research host request failed connector=%s tool=%s: %s",
                clean_connector,
                clean_tool,
                type(exc).__name__,
            )
            raise McpToolError(
                "upstream_error",
                "研究库服务暂时不可达，请稍后重试。",
                retryable=True,
                retry_after_s=10,
            ) from exc

        try:
            body = resp.json()
        except Exception as exc:
            if resp.status_code >= 500:
                raise McpToolError(
                    "upstream_error",
                    "研究库服务返回异常，请稍后重试。",
                    retryable=True,
                    retry_after_s=10,
                ) from exc
            raise McpToolError(
                "upstream_error",
                "研究库服务返回了无法解析的响应。",
                retryable=False,
            ) from exc

        payload = _extract_mcp_payload(body)

        if resp.status_code == 401:
            raise McpToolError(
                "upstream_error",
                "研究库服务内部凭证校验失败。",
                retryable=False,
            )
        if resp.status_code == 403:
            err_code = str(payload.get("error_code") or "").strip().lower()
            if err_code in ("capability_disabled", "cutover_route_disabled"):
                raise McpToolError(
                    "capability_disabled",
                    "请求的数据源当前未启用或不可用。",
                    retryable=False,
                )
            raise McpToolError(
                "forbidden",
                "当前账号无权访问该数据源。",
                retryable=False,
                audit_status="forbidden",
            )
        if resp.status_code == 503:
            raise McpToolError(
                "service_unavailable",
                "研究库服务暂时繁忙或维护中，请稍后重试。",
                retryable=True,
                retry_after_s=10,
            )
        if resp.status_code >= 500:
            raise McpToolError(
                "upstream_error",
                "研究库服务处理请求失败，请稍后重试。",
                retryable=True,
                retry_after_s=5,
            )
        if resp.status_code >= 400:
            raise McpToolError(
                "invalid_argument",
                str(payload.get("error") or "研究库请求参数无效。"),
                retryable=False,
            )

        return payload


def get_research_host_client() -> ResearchHostClient:
    """Return the process-wide ``ResearchHostClient`` singleton."""
    global _research_host_client_singleton
    if _research_host_client_singleton is None:
        _research_host_client_singleton = ResearchHostClient()
    return _research_host_client_singleton


def reset_research_host_client() -> None:
    """Reset the singleton client (intended for unit tests)."""
    global _research_host_client_singleton
    _research_host_client_singleton = None


# ---------------------------------------------------------------------------
# Extra Plugin Discovery & Registration (`extensions["ai.dalton"]["mcp_gateway"]`)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class McpGatewayPluginSpec:
    """Parsed ``extensions["ai.dalton"]["mcp_gateway"]`` manifest contract."""

    plugin_name: str
    dir_name: str
    plugin_dir: Path
    entrypoint: Path
    register_fn_name: str = "register_mcp_gateway_tools"
    extra_sources: tuple[str, ...] = ()
    required_capabilities: tuple[str, ...] = ()
    enabled_env: str | None = None
    profile_default_enabled: bool = True


def _read_json_mapping(path: Path) -> dict[str, Any] | None:
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        logger.warning("Skipping unreadable MCP gateway plugin manifest %s: %s", path, exc)
        return None
    return loaded if isinstance(loaded, dict) else None


def _parse_str_list(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes, bytearray)):
        return ()
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if isinstance(item, str):
            val = item.strip()
            if val and val not in seen:
                seen.add(val)
                out.append(val)
    return tuple(out)


def _resolve_entrypoint(plugin_dir: Path, rel_entry: str) -> Path | None:
    cleaned = str(rel_entry or "connector_tools.py").strip()
    if not cleaned:
        return None
    root = plugin_dir.resolve()
    candidate = (root / cleaned).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        logger.warning(
            "MCP gateway plugin %s declared entrypoint outside plugin dir: %s",
            plugin_dir.name,
            rel_entry,
        )
        return None
    return candidate if candidate.is_file() else None


def discover_mcp_gateway_plugins(
    environ: Mapping[str, str] | None = None,
) -> tuple[McpGatewayPluginSpec, ...]:
    """Scan ``DALTON_EXTRA_PLUGINS_DIR`` for ``extensions['ai.dalton']['mcp_gateway']`` plugins."""
    specs: list[McpGatewayPluginSpec] = []
    for plugin_dir in iter_extra_plugin_dirs(environ):
        manifest = _read_json_mapping(plugin_dir / "plugin.json")
        if not manifest:
            continue
        extensions = manifest.get("extensions")
        if not isinstance(extensions, Mapping):
            continue
        dalton_ext = extensions.get(DALTON_EXTENSION_NAMESPACE)
        if not isinstance(dalton_ext, Mapping):
            continue
        gw_ext = dalton_ext.get("mcp_gateway")
        if not isinstance(gw_ext, Mapping) or not gw_ext:
            continue

        entry_path = _resolve_entrypoint(
            plugin_dir,
            str(gw_ext.get("entrypoint") or "connector_tools.py"),
        )
        if entry_path is None:
            logger.warning(
                "MCP gateway plugin %s missing entrypoint file; skipping.",
                plugin_dir.name,
            )
            continue

        raw_name = manifest.get("name")
        plugin_name = (
            raw_name.strip()
            if isinstance(raw_name, str) and raw_name.strip()
            else plugin_dir.name
        )
        register_fn = str(
            gw_ext.get("register_function") or "register_mcp_gateway_tools"
        ).strip() or "register_mcp_gateway_tools"
        raw_env = gw_ext.get("enabled_env") or dalton_ext.get("enabled_env")
        enabled_env = raw_env.strip() if isinstance(raw_env, str) and raw_env.strip() else None
        profile_default = bool(
            gw_ext.get(
                "everflow_default",
                dalton_ext.get("everflow_default", True),
            )
        )
        specs.append(
            McpGatewayPluginSpec(
                plugin_name=plugin_name,
                dir_name=plugin_dir.name,
                plugin_dir=plugin_dir,
                entrypoint=entry_path,
                register_fn_name=register_fn,
                extra_sources=_parse_str_list(
                    gw_ext.get("extra_sources") or gw_ext.get("sources")
                ),
                required_capabilities=_parse_str_list(
                    gw_ext.get("required_capabilities")
                ),
                enabled_env=enabled_env,
                profile_default_enabled=profile_default,
            )
        )
    return tuple(specs)


def _is_gateway_plugin_enabled(
    spec: McpGatewayPluginSpec,
    *,
    profile: DeploymentProfile,
    active_caps: frozenset[CapabilityId],
    environ: Mapping[str, str],
) -> bool:
    if spec.enabled_env:
        raw_override = environ.get(spec.enabled_env)
        if raw_override is not None and raw_override.strip():
            lowered = raw_override.strip().lower()
            if lowered in _FALSY_VALUES:
                return False
            if lowered in _TRUTHY_VALUES:
                return True
    if profile is DeploymentProfile.CORE:
        return False
    if not spec.profile_default_enabled:
        return False
    if spec.required_capabilities:
        cap_values = {c.value for c in active_caps}
        if not any(req in cap_values for req in spec.required_capabilities):
            return False
    return True


def load_mcp_gateway_plugins(
    server: Any,
    *,
    client: ResearchHostClient | None = None,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
) -> list[str]:
    """Load and register optional MCP gateway plugins from ``DALTON_EXTRA_PLUGINS_DIR``.

    Returns the list of loaded plugin names. Core functionality continues
    normally when no extra plugins are configured or present.
    """
    env = os.environ if environ is None else environ
    active_profile = (
        resolve_profile(
            app_env=env.get("APP_ENV", "") if environ is not None else None,
            dalton_profile=env.get("DALTON_PROFILE", "") if environ is not None else None,
        )
        if profile is None
        else profile
    )
    active_caps = effective_capabilities(profile=active_profile, environ=env)
    loaded: list[str] = []

    for spec in discover_mcp_gateway_plugins(env):
        if not _is_gateway_plugin_enabled(
            spec,
            profile=active_profile,
            active_caps=active_caps,
            environ=env,
        ):
            logger.debug("Skipping disabled MCP gateway plugin: %s", spec.plugin_name)
            continue

        mod_slug = re.sub(r"[^A-Za-z0-9_]", "_", spec.dir_name)
        mod_digest = hashlib.sha256(
            str(spec.entrypoint.resolve()).encode("utf-8")
        ).hexdigest()[:10]
        mod_name = f"dalton_extra_mcp_gateway_{mod_slug}_{mod_digest}"
        had_prev = mod_name in sys.modules
        prev_mod = sys.modules.get(mod_name)
        try:
            mod_spec = importlib.util.spec_from_file_location(mod_name, spec.entrypoint)
            if mod_spec is None or mod_spec.loader is None:
                logger.warning("Unable to load MCP gateway plugin from %s", spec.entrypoint)
                continue
            mod = importlib.util.module_from_spec(mod_spec)
            sys.modules[mod_name] = mod
            mod_spec.loader.exec_module(mod)

            register_fn = getattr(mod, spec.register_fn_name, None)
            if not callable(register_fn):
                if had_prev:
                    sys.modules[mod_name] = prev_mod  # type: ignore[assignment]
                else:
                    sys.modules.pop(mod_name, None)
                logger.warning(
                    "MCP gateway plugin %s missing callable %s; skipping.",
                    spec.plugin_name,
                    spec.register_fn_name,
                )
                continue

            kwargs: dict[str, Any] = {}
            try:
                sig = inspect.signature(register_fn)
                if "client" in sig.parameters:
                    kwargs["client"] = client
                if "active_caps" in sig.parameters:
                    kwargs["active_caps"] = active_caps
            except (TypeError, ValueError):
                pass
            register_fn(server, **kwargs)
            loaded.append(spec.plugin_name)
            logger.info(
                "Loaded MCP gateway plugin: %s (%s)",
                spec.plugin_name,
                spec.entrypoint,
            )
        except Exception:
            if had_prev:
                sys.modules[mod_name] = prev_mod  # type: ignore[assignment]
            else:
                sys.modules.pop(mod_name, None)
            logger.exception(
                "Failed to load MCP gateway plugin %s from %s",
                spec.plugin_name,
                spec.entrypoint,
            )
    return loaded


__all__ = [
    "CALLER_TOKEN_TTL_SECONDS",
    "McpGatewayPluginSpec",
    "RESEARCH_HOST_TIMEOUT_SECONDS",
    "ResearchHostClient",
    "build_research_host_headers",
    "discover_mcp_gateway_plugins",
    "get_research_host_client",
    "load_mcp_gateway_plugins",
    "reset_research_host_client",
]
