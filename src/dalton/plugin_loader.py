"""Dalton plugin bundle discovery, env expansion, and partial-override helpers.

Keeps upstream ``src/ptc_agent/config/plugins.py`` and ``src/ptc_agent/config/utils.py``
limited to thin single-line ``DALTON-HOOK(standalone-core)`` delegation calls.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import re
from typing import Any

from ptc_agent.config.file_utils import substitute_env_vars

logger = logging.getLogger(__name__)

DALTON_EXTENSION_NAMESPACE = "ai.dalton"

_TRUTHY_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSY_VALUES = frozenset({"0", "false", "no", "off"})


@dataclass(frozen=True)
class ExtraResearchConnectorSpec:
    """Generic research connector metadata declared under ``extensions['ai.dalton'].research_connector``."""

    route_id: str
    server_name: str = ""
    role: str = ""
    prefixes: tuple[str, ...] = ()
    probe_operation: str = "list"
    image_source: bool = False


@dataclass(frozen=True)
class ExtraDataMapSpec:
    """Generic data map entry metadata declared under ``extensions['ai.dalton'].data_map``."""

    id: str
    category: str = "research"
    title: str = ""
    rules: str = ""
    description: str = ""
    include_in_all: bool = False


@dataclass(frozen=True)
class ExtraPluginDaltonSpec:
    """Parsed ``extensions['ai.dalton']`` contract for one extra plugin bundle."""

    plugin_name: str
    dir_name: str
    plugin_dir: Path
    enabled_env: str | None = None
    connector_tier: str = ""
    core_default: bool = False
    everflow_default: bool = True
    trusted_provenance_servers: tuple[str, ...] = ()
    mcp_servers: tuple[str, ...] = ()
    research_connector: ExtraResearchConnectorSpec | None = None
    data_map: ExtraDataMapSpec | None = None


def iter_extra_plugin_dirs(environ: Mapping[str, str] | None = None) -> list[Path]:
    """Return sorted extra plugin bundle directories from ``DALTON_EXTRA_PLUGINS_DIR``."""
    env = os.environ if environ is None else environ
    raw_extra = str(env.get("DALTON_EXTRA_PLUGINS_DIR") or "").strip()
    if not raw_extra:
        return []
    seen_names: set[str] = set()
    extra_dirs: list[Path] = []
    for raw_root in raw_extra.split(os.pathsep):
        cleaned = raw_root.strip()
        if not cleaned:
            continue
        root_path = Path(cleaned).expanduser()
        if not root_path.is_dir():
            logger.warning("DALTON_EXTRA_PLUGINS_DIR entry is not a directory: %s", root_path)
            continue
        try:
            sub_entries = sorted(root_path.iterdir())
        except OSError as exc:
            logger.warning("DALTON_EXTRA_PLUGINS_DIR cannot be read (%s): %s", root_path, exc)
            continue
        for sub in sub_entries:
            if sub.is_dir() and not sub.name.startswith((".", "_")) and sub.name not in seen_names:
                seen_names.add(sub.name)
                extra_dirs.append(sub)
    return extra_dirs


def append_extra_bundle_dirs(base_dirs: list[Path]) -> list[Path]:
    """Append optional commercial connector bundles from ``DALTON_EXTRA_PLUGINS_DIR``."""
    extra_dirs = iter_extra_plugin_dirs()
    if not extra_dirs:
        return base_dirs
    seen_names = {p.name for p in base_dirs}
    appended: list[Path] = []
    for sub in extra_dirs:
        if sub.name not in seen_names:
            seen_names.add(sub.name)
            appended.append(sub)
    return base_dirs + appended


def _read_json_object(path: Path) -> dict[str, Any] | None:
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        logger.warning("Extra plugin unreadable JSON %s: %s", path, exc)
        return None
    return loaded if isinstance(loaded, dict) else None


def _normalize_rules_field(raw: Any) -> str:
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        return "；".join(str(item).strip() for item in raw if str(item).strip())
    return ""


def _parse_str_tuple(raw: Any, *, strip_colon: bool = False) -> tuple[str, ...]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes, bytearray)):
        return ()
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        val = item.strip().rstrip(":") if strip_colon else item.strip()
        if val and val not in seen:
            seen.add(val)
            out.append(val)
    return tuple(out)


def _parse_extra_plugin_spec(plugin_dir: Path) -> ExtraPluginDaltonSpec | None:
    manifest = _read_json_object(plugin_dir / "plugin.json")
    if not manifest:
        return None
    extensions = manifest.get("extensions")
    if not isinstance(extensions, Mapping):
        return None
    dalton_ext = extensions.get(DALTON_EXTENSION_NAMESPACE)
    if not isinstance(dalton_ext, Mapping) or not dalton_ext:
        return None

    raw_name = manifest.get("name")
    plugin_name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else plugin_dir.name

    raw_env = dalton_ext.get("enabled_env")
    enabled_env = raw_env.strip() if isinstance(raw_env, str) and raw_env.strip() else None

    raw_tier = dalton_ext.get("connector_tier")
    connector_tier = raw_tier.strip().lower() if isinstance(raw_tier, str) else ""

    core_default = bool(dalton_ext.get("core_default", False))
    everflow_default = bool(dalton_ext.get("everflow_default", True))
    trusted_servers = _parse_str_tuple(dalton_ext.get("trusted_provenance_servers"))

    rc_spec: ExtraResearchConnectorSpec | None = None
    raw_rc = dalton_ext.get("research_connector")
    if isinstance(raw_rc, Mapping):
        route_id = str(raw_rc.get("route_id") or "").strip()
        if route_id:
            server_name = str(raw_rc.get("server_name") or "").strip()
            role = str(raw_rc.get("role") or "").strip().lower()
            prefixes = _parse_str_tuple(raw_rc.get("prefixes"), strip_colon=True)
            probe_op = str(raw_rc.get("probe_operation") or "list").strip() or "list"
            image_source = bool(raw_rc.get("image_source", dalton_ext.get("image_source", False)))
            rc_spec = ExtraResearchConnectorSpec(
                route_id=route_id,
                server_name=server_name,
                role=role,
                prefixes=prefixes,
                probe_operation=probe_op,
                image_source=image_source,
            )

    dm_spec: ExtraDataMapSpec | None = None
    raw_dm = dalton_ext.get("data_map")
    if isinstance(raw_dm, Mapping):
        dm_id = str(raw_dm.get("id") or (rc_spec.route_id if rc_spec else "")).strip()
        if dm_id:
            category = str(raw_dm.get("category") or "research").strip() or "research"
            title = str(raw_dm.get("title") or dm_id).strip() or dm_id
            rules = _normalize_rules_field(raw_dm.get("rules"))
            description = str(raw_dm.get("description") or "").strip() or "未写说明"
            include_in_all = bool(raw_dm.get("include_in_all", False))
            dm_spec = ExtraDataMapSpec(
                id=dm_id,
                category=category,
                title=title,
                rules=rules,
                description=description,
                include_in_all=include_in_all,
            )

    mcp_names: list[str] = []
    seen_mcp: set[str] = set()

    def _add_server(name: Any) -> None:
        if isinstance(name, str):
            cleaned = name.strip()
            if cleaned and cleaned not in seen_mcp:
                seen_mcp.add(cleaned)
                mcp_names.append(cleaned)

    mcp_doc = _read_json_object(plugin_dir / "mcp.json")
    if mcp_doc and isinstance(mcp_doc.get("mcpServers"), Mapping):
        for srv_key in mcp_doc["mcpServers"]:
            _add_server(srv_key)
    langalpha_ext = extensions.get("ai.langalpha")
    if isinstance(langalpha_ext, Mapping) and isinstance(langalpha_ext.get("servers"), Mapping):
        for srv_key in langalpha_ext["servers"]:
            _add_server(srv_key)
    if rc_spec is not None and rc_spec.server_name:
        _add_server(rc_spec.server_name)

    return ExtraPluginDaltonSpec(
        plugin_name=plugin_name,
        dir_name=plugin_dir.name,
        plugin_dir=plugin_dir,
        enabled_env=enabled_env,
        connector_tier=connector_tier,
        core_default=core_default,
        everflow_default=everflow_default,
        trusted_provenance_servers=trusted_servers,
        mcp_servers=tuple(mcp_names),
        research_connector=rc_spec,
        data_map=dm_spec,
    )


def load_extra_plugin_dalton_specs(
    environ: Mapping[str, str] | None = None,
) -> tuple[ExtraPluginDaltonSpec, ...]:
    """Load generic ``extensions['ai.dalton']`` declarations from ``DALTON_EXTRA_PLUGINS_DIR``."""
    dirs = iter_extra_plugin_dirs(environ)
    if not dirs:
        return ()
    specs: list[ExtraPluginDaltonSpec] = []
    for plugin_dir in dirs:
        spec = _parse_extra_plugin_spec(plugin_dir)
        if spec is not None:
            specs.append(spec)
    return tuple(specs)


def is_extra_plugin_enabled(
    spec: ExtraPluginDaltonSpec,
    *,
    profile: Any = None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Evaluate whether an extra plugin declaring ``extensions['ai.dalton']`` is enabled."""
    from src.dalton.capabilities import (
        ConnectorCutoverState,
        is_batch3_connectors_enabled,
        resolve_connector_cutover_state,
    )
    from src.dalton.profile import DeploymentProfile, resolve_profile
    from src.dalton.settings import is_dalton_enabled

    env = os.environ if environ is None else environ
    if environ is not None and "DALTON_ENABLED" in env:
        dalton_on = str(env["DALTON_ENABLED"]).strip().lower() in ("1", "true", "yes")
    else:
        dalton_on = is_dalton_enabled()
    if not dalton_on:
        return False

    if spec.connector_tier == "research_host":
        cutover_state = resolve_connector_cutover_state(profile=profile, environ=environ)
        if cutover_state is ConnectorCutoverState.CUTOVER_MODE_CONFLICT:
            return False
        if not is_batch3_connectors_enabled(profile=profile, environ=environ):
            return False

    if spec.enabled_env:
        raw_override = env.get(spec.enabled_env)
        if raw_override is not None and raw_override.strip():
            cleaned = raw_override.strip().lower()
            if cleaned in _TRUTHY_VALUES:
                return True
            if cleaned in _FALSY_VALUES:
                return False
            logger.warning(
                "Unrecognized boolean value for %s=%r; treating plugin %r as disabled (fail-closed).",
                spec.enabled_env,
                raw_override,
                spec.plugin_name,
            )
            return False

    active_profile = (
        resolve_profile(
            app_env=env.get("APP_ENV", "") if environ is not None else None,
            dalton_profile=env.get("DALTON_PROFILE", "") if environ is not None else None,
        )
        if profile is None
        else profile
    )
    return spec.core_default if active_profile is DeploymentProfile.CORE else spec.everflow_default


def enabled_extra_plugin_dalton_specs(
    *,
    profile: Any = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[ExtraPluginDaltonSpec, ...]:
    """Return all currently enabled extra plugins declaring ``extensions['ai.dalton']``."""
    specs = load_extra_plugin_dalton_specs(environ)
    if not specs:
        return ()
    return tuple(
        spec
        for spec in specs
        if is_extra_plugin_enabled(spec, profile=profile, environ=environ)
    )


def find_extra_plugin_by_bundle_name(
    bundle_name: str | None,
    *,
    environ: Mapping[str, str] | None = None,
) -> ExtraPluginDaltonSpec | None:
    """Find an extra plugin spec matching manifest name or directory name (accepting ``_``/``-``)."""
    cleaned = str(bundle_name or "").strip()
    if not cleaned:
        return None
    normalized = cleaned.replace("_", "-") if "_" in cleaned else cleaned
    for spec in load_extra_plugin_dalton_specs(environ):
        candidates = {
            spec.plugin_name,
            spec.plugin_name.replace("_", "-"),
            spec.dir_name,
            spec.dir_name.replace("_", "-"),
        }
        if cleaned in candidates or normalized in candidates:
            return spec
    return None


def find_extra_plugin_by_mcp_server(
    server_name: str | None,
    *,
    environ: Mapping[str, str] | None = None,
) -> ExtraPluginDaltonSpec | None:
    """Find an extra plugin spec owning ``server_name``."""
    cleaned = str(server_name or "").strip()
    if not cleaned:
        return None
    for spec in load_extra_plugin_dalton_specs(environ):
        if cleaned in spec.mcp_servers:
            return spec
        if spec.research_connector is not None and spec.research_connector.server_name == cleaned:
            return spec
    return None


def find_extra_plugin_by_route_id(
    route_id: str | None,
    *,
    environ: Mapping[str, str] | None = None,
) -> ExtraPluginDaltonSpec | None:
    """Find an extra plugin spec owning research-connector or data-map route ``route_id``."""
    cleaned = str(route_id or "").strip()
    if not cleaned:
        return None
    for spec in load_extra_plugin_dalton_specs(environ):
        if spec.research_connector is not None and spec.research_connector.route_id == cleaned:
            return spec
        if spec.data_map is not None and spec.data_map.id == cleaned:
            return spec
    return None


def extra_trusted_provenance_servers(
    *,
    profile: Any = None,
    environ: Mapping[str, str] | None = None,
) -> frozenset[str]:
    """Return trusted provenance MCP server names declared by enabled extra plugins."""
    servers: set[str] = set()
    for spec in enabled_extra_plugin_dalton_specs(profile=profile, environ=environ):
        servers.update(spec.trusted_provenance_servers)
    return frozenset(servers)


def extra_internal_library_servers(
    *,
    profile: Any = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
    """Return MCP server names for enabled extra plugins with ``research_connector.role == 'internal_library'``."""
    out: list[str] = []
    seen: set[str] = set()
    for spec in enabled_extra_plugin_dalton_specs(profile=profile, environ=environ):
        rc = spec.research_connector
        if rc is not None and rc.role == "internal_library" and rc.server_name:
            if rc.server_name not in seen:
                seen.add(rc.server_name)
                out.append(rc.server_name)
    return tuple(out)


def extra_research_connector_specs(
    *,
    profile: Any = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[ExtraPluginDaltonSpec, ...]:
    """Return enabled extra plugin specs that declare a ``research_connector`` block."""
    return tuple(
        spec
        for spec in enabled_extra_plugin_dalton_specs(profile=profile, environ=environ)
        if spec.research_connector is not None
    )


def extra_data_map_specs(
    *,
    profile: Any = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[ExtraPluginDaltonSpec, ...]:
    """Return enabled extra plugin specs that declare a ``data_map`` block."""
    return tuple(
        spec
        for spec in enabled_extra_plugin_dalton_specs(profile=profile, environ=environ)
        if spec.data_map is not None
    )


def extra_image_source_ids(
    *,
    profile: Any = None,
    environ: Mapping[str, str] | None = None,
) -> frozenset[str]:
    """Return image source IDs declared by enabled extra plugins with ``image_source: true``."""
    ids: set[str] = set()
    for spec in enabled_extra_plugin_dalton_specs(profile=profile, environ=environ):
        rc = spec.research_connector
        if rc is not None and rc.image_source and rc.route_id:
            ids.add(rc.route_id)
    return frozenset(ids)


def resolve_bundled_server_env_defaults() -> dict[str, str]:
    """Return profile-aware connector URL defaults unified with backend research-host resolution."""
    from src.dalton.settings import (
        get_dalton_research_host_base_url,
        resolve_connector_env_defaults,
    )

    env_defaults = dict(resolve_connector_env_defaults())
    resolved_rh = get_dalton_research_host_base_url()
    if resolved_rh:
        normalized = resolved_rh.rstrip("/")
        env_defaults["DALTON_RESEARCH_HOST_URL"] = normalized
        env_defaults["DALTON_RESEARCH_HOST_BASE_URL"] = normalized
    return env_defaults


def expand_bundled_server_value(
    value: Any,
    defaults: Mapping[str, str] | None = None,
    *,
    overrides: Mapping[str, str] | None = None,
) -> Any:
    """Recursively expand ``${VAR}`` placeholders with profile-aware defaults and resolved overrides."""
    if isinstance(value, str):
        if (defaults or overrides) and "${" in value:

            def _sub(match: re.Match[str]) -> str:
                var = match.group(1)
                if overrides and var in overrides and overrides[var]:
                    return overrides[var]
                env_val = os.getenv(var)
                if env_val is not None and env_val != "":
                    return env_val
                if defaults and var in defaults:
                    return defaults[var]
                return match.group(0)

            value = re.sub(r"\$\{([^}]+)\}", _sub, value)
        return substitute_env_vars(value)
    if isinstance(value, list):
        return [expand_bundled_server_value(v, defaults, overrides=overrides) for v in value]
    if isinstance(value, dict):
        return {k: expand_bundled_server_value(v, defaults, overrides=overrides) for k, v in value.items()}
    return value


def build_bundled_server_transport_kwargs(
    server_key: str,
    transport: str,
    entry: Mapping[str, Any],
) -> dict[str, Any]:
    """Expand transport fields and inject capability-gated env switches (e.g. ``DALTON_SEC_EXTENDED_TOOLS``)."""
    from src.dalton.capabilities import is_batch3_connectors_enabled
    from src.dalton.settings import get_dalton_research_host_base_url

    env_defaults = resolve_bundled_server_env_defaults()
    resolved_rh = get_dalton_research_host_base_url()
    url_overrides: dict[str, str] = {}
    if resolved_rh:
        normalized_rh = resolved_rh.rstrip("/")
        url_overrides["DALTON_RESEARCH_HOST_URL"] = normalized_rh
        url_overrides["DALTON_RESEARCH_HOST_BASE_URL"] = normalized_rh
    if transport == "stdio":
        env_map = expand_bundled_server_value(dict(entry.get("env") or {}), env_defaults, overrides=url_overrides)
        if server_key == "dalton_sec" and is_batch3_connectors_enabled():
            env_map.setdefault("DALTON_SEC_EXTENDED_TOOLS", "1")
        return {
            "command": expand_bundled_server_value(entry.get("command"), env_defaults, overrides=url_overrides),
            "args": expand_bundled_server_value(list(entry.get("args") or []), env_defaults, overrides=url_overrides),
            "env": env_map,
        }
    return {
        "url": expand_bundled_server_value(entry.get("url"), env_defaults, overrides=url_overrides),
        "headers": expand_bundled_server_value(dict(entry.get("headers") or {}), env_defaults, overrides=url_overrides),
    }


def should_skip_unmounted_partial_override(fields: Mapping[str, Any]) -> bool:
    """Return True when a YAML MCP override lacks command/url because its extra plugin is not mounted."""
    if "command" not in fields and "url" not in fields:
        logger.debug("Skipping partial MCP override for unmounted server %r", fields.get("name"))
        return True
    return False
