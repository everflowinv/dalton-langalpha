"""HTTP JSON-RPC client for ``dalton-research-host`` and extra plugin loader.

Core-universal module (zero deployment-specific or single-vendor identifiers):
- Signs per-request caller identity headers via ``src.dalton.sandbox_caller_identity.sign_caller_token``
  with ``user`` set to the active MCP principal's ``user_id``.
- Enforces a 25-second upstream timeout budget (fitting inside the 28-second tool guard).
- Discovers and loads optional MCP gateway tool plugins declared under
  ``extensions["ai.dalton"]["mcp_gateway"]`` in ``DALTON_EXTRA_PLUGINS_DIR``.
"""

from __future__ import annotations

import base64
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
from src.dalton.mcp_gateway.guards import MAX_SLICE_CHARS, McpToolError, slice_text
from src.dalton.plugin_loader import DALTON_EXTENSION_NAMESPACE, iter_extra_plugin_dirs
from src.dalton.profile import DeploymentProfile, resolve_profile
from src.dalton.sandbox_caller_identity import resolve_caller_tier, sign_caller_token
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


def _extract_signed_caller_user(token: str) -> str:
    """Decode the payload segment of a signed caller token and return its ``user`` claim."""
    raw = str(token or "").strip()
    parts = raw.split(".")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return ""
    payload_b64 = parts[0]
    padded = payload_b64 + "=" * ((4 - len(payload_b64) % 4) % 4)
    try:
        claims = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except Exception:
        return ""
    if not isinstance(claims, dict):
        return ""
    return str(claims.get("user") or "").strip()


def build_research_host_headers(
    *,
    user_id: str,
    mcp_token: str | None = None,
    timeout_s: float = RESEARCH_HOST_TIMEOUT_SECONDS,
    tier: str = "external",
) -> dict[str, str]:
    """Build JSON-RPC request headers for ``dalton-research-host``.

    Requires a non-empty ``user_id`` and a successfully signed
    ``X-Dalton-Caller-Token`` whose embedded ``user`` claim is non-empty.
    Raises ``McpToolError("service_unavailable", ...)`` rather than issuing an
    anonymous upstream request.
    """
    cleaned_user = str(user_id or "").strip()
    if not cleaned_user:
        raise McpToolError(
            "service_unavailable",
            "研究库调用者身份缺失，服务暂不可用。",
            retryable=True,
            retry_after_s=15,
        )

    # The research host gates sources by this tier; callers resolve it from the
    # verified MCP principal (resolve_caller_tier fails closed to "external").
    signed = sign_caller_token(
        {"user": cleaned_user, "tier": tier},
        exp=int(time.time()) + CALLER_TOKEN_TTL_SECONDS,
    )
    if not signed or not _extract_signed_caller_user(signed):
        logger.warning("Refusing anonymous research-host call: caller token signing failed or user claim empty")
        raise McpToolError(
            "service_unavailable",
            "研究库调用者身份令牌签发暂不可用，请稍后重试。",
            retryable=True,
            retry_after_s=15,
        )

    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-Dalton-Request-Timeout-Ms": str(max(1_000, int(float(timeout_s) * 1000))),
        "X-Dalton-Caller-Scope": "per-request",
        "X-Dalton-Caller-Token": signed,
    }
    token = (
        str(mcp_token).strip()
        if mcp_token is not None
        else get_dalton_research_host_token()
    )
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def extract_research_document_page(
    payload: Mapping[str, Any],
    *,
    offset_chars: int,
    max_chars: int,
) -> dict[str, Any]:
    """Extract body, metadata, and pagination cursor from real ``dalton-research-host`` payloads.

    Supports both:
    - Local library / Wiki / extra-plugin connector responses where
      body and pagination fields live under ``payload["document"]``.
    - Structured connector responses where body, ``metadata``, and pagination
      fields live under ``payload["data"]["structuredContent"]``.
    - Direct ``payload["data"]`` or flat ``payload`` shapes as fallbacks.

    When the host has already paginated the document (carries an integer ``offset``
    alongside pagination fields such as ``next_offset``, ``truncated``, ``has_more``,
    ``returned_chars``, ``content_chars``, ``total_chars``, or ``complete``), this
    function uses the returned page directly without re-slicing at ``offset_chars``.
    """
    safe_offset = max(0, int(offset_chars))
    safe_max = max(1, min(int(max_chars), MAX_SLICE_CHARS))

    doc_node = payload.get("document") if isinstance(payload.get("document"), dict) else None
    data_node = payload.get("data") if isinstance(payload.get("data"), dict) else None
    sc_node = (
        data_node.get("structuredContent")
        if isinstance(data_node, dict) and isinstance(data_node.get("structuredContent"), dict)
        else None
    )

    if doc_node is not None:
        primary: dict[str, Any] = doc_node
    elif sc_node is not None:
        primary = sc_node
    elif data_node is not None:
        primary = data_node
    else:
        primary = dict(payload)

    meta_node = primary.get("metadata") if isinstance(primary.get("metadata"), dict) else {}

    search_containers: list[Mapping[str, Any]] = [primary]
    for extra in (data_node, payload):
        if isinstance(extra, Mapping) and extra is not primary:
            search_containers.append(extra)

    raw_text = ""
    for container in search_containers:
        for text_key in ("content", "text", "body"):
            candidate = container.get(text_key)
            if isinstance(candidate, str) and candidate:
                raw_text = candidate
                break
        if raw_text:
            break

    page_container: Mapping[str, Any] | None = None
    _PAGE_CURSOR_KEYS = (
        "next_offset",
        "next_offset_chars",
        "truncated",
        "has_more",
        "complete",
        "returned_chars",
        "total_chars",
        "content_chars",
    )
    for container in search_containers:
        raw_off = container.get("offset")
        if raw_off is None:
            raw_off = container.get("offset_chars")
        if (
            isinstance(raw_off, int)
            and not isinstance(raw_off, bool)
            and any(k in container for k in _PAGE_CURSOR_KEYS)
        ):
            page_container = container
            break

    if page_container is not None:
        host_offset = int(
            page_container["offset"]
            if "offset" in page_container
            else page_container["offset_chars"]
        )
        text_slice = raw_text[:safe_max]
        locally_trimmed = len(raw_text) > safe_max
        if locally_trimmed:
            truncated = True
            next_offset: int | None = host_offset + len(text_slice)
        else:
            raw_next = (
                page_container.get("next_offset_chars")
                if "next_offset_chars" in page_container
                else page_container.get("next_offset")
            )
            if isinstance(raw_next, int) and not isinstance(raw_next, bool):
                truncated = True
                next_offset = raw_next
            elif (
                page_container.get("truncated") is True
                or page_container.get("has_more") is True
            ):
                truncated = True
                next_offset = host_offset + len(text_slice)
            else:
                truncated = False
                next_offset = None
        out_offset = host_offset
    else:
        sliced = slice_text(raw_text, offset_chars=safe_offset, max_chars=safe_max)
        text_slice = sliced["slice"]
        out_offset = sliced["offset_chars"]
        next_offset = sliced["next_offset_chars"]
        truncated = sliced["truncated"]

    return {
        "primary": primary,
        "metadata": meta_node,
        "content_slice": text_slice,
        "offset_chars": out_offset,
        "next_offset_chars": next_offset,
        "truncated": truncated,
    }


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
        user_id: str,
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
            tier=await resolve_caller_tier(user_id),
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
    readable_library_prefixes: tuple[tuple[str, str | None], ...] = ()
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


def _parse_readable_prefixes(raw: Any) -> tuple[tuple[str, str | None], ...]:
    out: list[tuple[str, str | None]] = []
    seen: set[str] = set()
    if isinstance(raw, Mapping):
        for pref_raw, cap_raw in raw.items():
            if not isinstance(pref_raw, str):
                continue
            pref = pref_raw.strip().rstrip(":").lower()
            if not pref or pref == "image" or pref in seen:
                continue
            cap = str(cap_raw).strip().lower() if isinstance(cap_raw, str) and cap_raw.strip() else None
            seen.add(pref)
            out.append((pref, cap))
    elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes, bytearray)):
        for item in raw:
            if not isinstance(item, str):
                continue
            pref = item.strip().rstrip(":").lower()
            if not pref or pref == "image" or pref in seen:
                continue
            seen.add(pref)
            out.append((pref, None))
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
                readable_library_prefixes=_parse_readable_prefixes(
                    gw_ext.get("readable_library_prefixes")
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
    check_required_capabilities: bool = True,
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
    if check_required_capabilities and spec.required_capabilities:
        cap_values = {c.value for c in active_caps}
        if not any(req in cap_values for req in spec.required_capabilities):
            return False
    return True


def enabled_mcp_gateway_readable_prefixes(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
) -> frozenset[str]:
    """Return readable library document prefixes declared by enabled MCP gateway plugins."""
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
    cap_values = {c.value for c in active_caps}
    prefixes: set[str] = set()
    for spec in discover_mcp_gateway_plugins(env):
        if not spec.readable_library_prefixes:
            continue
        if not _is_gateway_plugin_enabled(
            spec,
            profile=active_profile,
            active_caps=active_caps,
            environ=env,
            check_required_capabilities=False,
        ):
            continue
        for pref, req_cap in spec.readable_library_prefixes:
            if req_cap is not None:
                if req_cap in cap_values:
                    prefixes.add(pref)
            elif not spec.required_capabilities or any(
                req in cap_values for req in spec.required_capabilities
            ):
                prefixes.add(pref)
    return frozenset(prefixes)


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
    "enabled_mcp_gateway_readable_prefixes",
    "extract_research_document_page",
    "get_research_host_client",
    "load_mcp_gateway_plugins",
    "reset_research_host_client",
]
