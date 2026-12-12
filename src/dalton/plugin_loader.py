"""Dalton plugin bundle discovery, env expansion, and partial-override helpers.

Keeps upstream ``src/harness/config/plugins.py`` and ``src/harness/config/utils.py``
limited to thin single-line ``DALTON-HOOK(standalone-core)`` delegation calls.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from functools import lru_cache
import json
import logging
import os
from pathlib import Path
import re
from typing import Any

logger = logging.getLogger(__name__)

DALTON_EXTENSION_NAMESPACE = "ai.dalton"
_BUILTIN_PLUGINS_DIR = Path(__file__).resolve().parents[2] / "plugins"


@dataclass(frozen=True)
class ExtraResearchConnectorSpec:
    """Generic research connector metadata declared under ``extensions['ai.dalton'].research_connector``."""

    route_id: str
    server_name: str = ""
    role: str = ""
    prefixes: tuple[str, ...] = ()
    probe_operation: str = "list"
    image_source: bool = False
    entrypoint: Path | None = None
    external_readable: bool | None = None
    label_zh: str = ""
    label_en: str = ""
    description_zh: str = ""
    description_en: str = ""
    supplemental: bool = False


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
    everflow_default: bool = True
    trusted_provenance_servers: tuple[str, ...] = ()
    mcp_servers: tuple[str, ...] = ()
    research_connector: ExtraResearchConnectorSpec | None = None
    data_map: ExtraDataMapSpec | None = None
    image_source: bool = False
    image_source_id: str = ""
    server_name_conflict: bool = False


@lru_cache(maxsize=1)
def builtin_bundled_mcp_server_names() -> frozenset[str]:
    """Return MCP server names declared in built-in ``plugins/*/mcp.json`` bundles."""
    names: set[str] = set()
    if not _BUILTIN_PLUGINS_DIR.is_dir():
        return frozenset()
    try:
        entries = sorted(_BUILTIN_PLUGINS_DIR.iterdir())
    except OSError:
        return frozenset()
    for sub in entries:
        if not sub.is_dir() or sub.name.startswith((".", "_")):
            continue
        mcp_doc = _read_json_object(sub / "mcp.json")
        if mcp_doc and isinstance(mcp_doc.get("mcpServers"), Mapping):
            for srv_key in mcp_doc["mcpServers"]:
                if isinstance(srv_key, str) and srv_key.strip():
                    names.add(srv_key.strip())
    return frozenset(names)


def _find_agent_config_path(environ: Mapping[str, str] | None = None) -> Path | None:
    """Locate ``agent_config.yaml`` following ``harness.config.file_utils`` search order."""
    env = os.environ if environ is None else environ
    env_path = str(env.get("LANGALPHA_CONFIG_FILE") or "").strip()
    if env_path:
        candidate = Path(env_path).expanduser()
        if candidate.is_file():
            return candidate

    cwd = Path.cwd()
    search_dirs: list[Path] = [cwd]
    for parent in (cwd, *cwd.parents):
        if (parent / ".git").exists() or (parent / "pyproject.toml").is_file():
            if parent not in search_dirs:
                search_dirs.append(parent)
            break
    repo_root = Path(__file__).resolve().parents[2]
    if repo_root not in search_dirs:
        search_dirs.append(repo_root)
    home_dir = Path.home() / ".ptc-agent"
    if home_dir not in search_dirs:
        search_dirs.append(home_dir)

    for directory in search_dirs:
        candidate = directory / "agent_config.yaml"
        if candidate.is_file():
            return candidate
    return None


def _extract_configured_mcp_server_names(doc: Any) -> set[str]:
    if not isinstance(doc, Mapping):
        return set()
    mcp_section = doc.get("mcp")
    if not isinstance(mcp_section, Mapping):
        return set()
    servers = mcp_section.get("servers")
    if not isinstance(servers, Sequence) or isinstance(servers, (str, bytes, bytearray)):
        return set()
    names: set[str] = set()
    for entry in servers:
        if not isinstance(entry, Mapping):
            continue
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        has_command = bool(str(entry.get("command") or "").strip())
        has_url = bool(str(entry.get("url") or "").strip())
        if has_command or has_url:
            names.add(name)
    return names


def agent_config_mcp_server_names(environ: Mapping[str, str] | None = None) -> frozenset[str]:
    """Return MCP server names explicitly configured (with command/url) in ``agent_config*.yaml``."""
    base_path = _find_agent_config_path(environ)
    if base_path is None:
        return frozenset()
    try:
        import yaml
    except ImportError:
        logger.debug("PyYAML unavailable while reading agent_config MCP server names; skipping YAML check.")
        return frozenset()
    env = os.environ if environ is None else environ
    paths: list[Path] = [base_path]
    try:
        from src.dalton.profile import resolve_yaml_overlay_env

        overlay_env = resolve_yaml_overlay_env(
            app_env=env.get("APP_ENV", "") if environ is not None else None,
            dalton_profile=env.get("DALTON_PROFILE", "") if environ is not None else None,
        )
    except Exception:
        overlay_env = ""
    if overlay_env:
        overlay_path = base_path.with_name(f"{base_path.stem}.{overlay_env}{base_path.suffix}")
        if overlay_path.is_file():
            paths.append(overlay_path)

    names: set[str] = set()
    for path in paths:
        try:
            loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
            logger.warning("Cannot read agent_config %s while checking MCP server names: %s", path, exc)
            continue
        names.update(_extract_configured_mcp_server_names(loaded))
    return frozenset(names)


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


def has_bundle_assets(path: Path) -> bool:
    """True when a bundle-root entry declares at least one bundle asset.

    Assets are ``plugin.json``, ``mcp.json``, ``skills/`` or ``agents/``; a
    data-only directory such as ``plugins/dalton_data`` (``data_jobs/`` only)
    is not a bundle.
    """
    return (
        (path / "plugin.json").is_file()
        or (path / "mcp.json").is_file()
        or (path / "skills").is_dir()
        or (path / "agents").is_dir()
    )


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

    everflow_default = bool(dalton_ext.get("everflow_default", True))
    raw_trusted_servers = _parse_str_tuple(dalton_ext.get("trusted_provenance_servers"))

    rc_spec: ExtraResearchConnectorSpec | None = None
    raw_rc = dalton_ext.get("research_connector")
    if isinstance(raw_rc, Mapping):
        route_id = str(raw_rc.get("route_id") or "").strip().lower()
        if route_id:
            server_name = str(raw_rc.get("server_name") or "").strip()
            role = str(raw_rc.get("role") or "").strip().lower()
            prefixes = _parse_str_tuple(raw_rc.get("prefixes"), strip_colon=True)
            probe_op = str(raw_rc.get("probe_operation") or "list").strip() or "list"
            image_source = bool(raw_rc.get("image_source", dalton_ext.get("image_source", False)))
            entrypoint_path = plugin_dir / "connector.py"
            entrypoint = entrypoint_path if entrypoint_path.is_file() else None
            raw_ext_readable = raw_rc.get("external_readable")
            declared_ext_readable = raw_ext_readable if isinstance(raw_ext_readable, bool) else None
            rc_spec = ExtraResearchConnectorSpec(
                route_id=route_id,
                server_name=server_name,
                role=role,
                prefixes=prefixes,
                probe_operation=probe_op,
                image_source=image_source,
                entrypoint=entrypoint,
                external_readable=declared_ext_readable,
                label_zh=str(raw_rc.get("label_zh") or "").strip(),
                label_en=str(raw_rc.get("label_en") or "").strip(),
                description_zh=str(raw_rc.get("description_zh") or "").strip(),
                description_en=str(raw_rc.get("description_en") or "").strip(),
                supplemental=bool(raw_rc.get("supplemental", False)),
            )

    dm_spec: ExtraDataMapSpec | None = None
    raw_dm = dalton_ext.get("data_map")
    if isinstance(raw_dm, Mapping):
        dm_id = str(raw_dm.get("id") or (rc_spec.route_id if rc_spec else "")).strip().lower()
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

    trusted_servers: list[str] = []
    for srv in raw_trusted_servers:
        if srv in seen_mcp:
            trusted_servers.append(srv)
        else:
            logger.warning(
                "Extra plugin %r declared trusted_provenance_servers entry %r not in its mcp.json; ignoring.",
                plugin_name,
                srv,
            )

    top_image_source = bool(dalton_ext.get("image_source", False))
    image_source_id = str(
        dalton_ext.get("image_source_id") or (rc_spec.route_id if rc_spec is not None else "")
    ).strip().lower()

    return ExtraPluginDaltonSpec(
        plugin_name=plugin_name,
        dir_name=plugin_dir.name,
        plugin_dir=plugin_dir,
        enabled_env=enabled_env,
        connector_tier=connector_tier,
        everflow_default=everflow_default,
        trusted_provenance_servers=tuple(trusted_servers),
        mcp_servers=tuple(mcp_names),
        research_connector=rc_spec,
        data_map=dm_spec,
        image_source=top_image_source,
        image_source_id=image_source_id,
    )


def load_extra_plugin_dalton_specs(
    environ: Mapping[str, str] | None = None,
) -> tuple[ExtraPluginDaltonSpec, ...]:
    """Load generic ``extensions['ai.dalton']`` declarations from ``DALTON_EXTRA_PLUGINS_DIR``."""
    dirs = iter_extra_plugin_dirs(environ)
    if not dirs:
        return ()
    from src.dalton.capabilities import MCP_SERVER_CAPABILITY_MAP

    claimed_servers: set[str] = (
        set(MCP_SERVER_CAPABILITY_MAP.keys())
        | set(builtin_bundled_mcp_server_names())
        | set(agent_config_mcp_server_names(environ))
    )
    specs: list[ExtraPluginDaltonSpec] = []
    for plugin_dir in dirs:
        spec = _parse_extra_plugin_spec(plugin_dir)
        if spec is None:
            mcp_doc = _read_json_object(plugin_dir / "mcp.json")
            if mcp_doc and isinstance(mcp_doc.get("mcpServers"), Mapping):
                for srv_key in mcp_doc["mcpServers"]:
                    if isinstance(srv_key, str) and srv_key.strip():
                        claimed_servers.add(srv_key.strip())
            continue
        rc = spec.research_connector
        rc_server = rc.server_name if rc is not None else ""
        if rc_server and rc_server in claimed_servers:
            logger.warning(
                "Extra plugin %r declared research_connector.server_name %r which conflicts "
                "with a built-in, agent_config, or earlier plugin MCP server; treating plugin as disabled.",
                spec.plugin_name,
                rc_server,
            )
            spec = replace(spec, server_name_conflict=True)
        else:
            claimed_servers.update(spec.mcp_servers)
            if rc_server:
                claimed_servers.add(rc_server)
        specs.append(spec)
    return tuple(specs)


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
    if cleaned in builtin_bundled_mcp_server_names() or cleaned in agent_config_mcp_server_names(environ):
        return None
    for spec in load_extra_plugin_dalton_specs(environ):
        if spec.server_name_conflict:
            continue
        if cleaned in spec.mcp_servers:
            return spec
    return None


def find_extra_plugin_by_route_id(
    route_id: str | None,
    *,
    environ: Mapping[str, str] | None = None,
) -> ExtraPluginDaltonSpec | None:
    """Find an extra plugin spec owning research-connector or data-map route ``route_id``."""
    cleaned = str(route_id or "").strip().lower()
    if not cleaned:
        return None
    for spec in load_extra_plugin_dalton_specs(environ):
        if spec.research_connector is not None and spec.research_connector.route_id == cleaned:
            return spec
        if spec.data_map is not None and spec.data_map.id == cleaned:
            return spec
    return None


def resolve_bundled_server_env_defaults() -> dict[str, str]:
    """Return profile-aware connector URL defaults unified with backend research-host resolution."""
    from src.dalton.settings import (
        get_dalton_discord_history_mcp_url,
        get_dalton_research_host_base_url,
        resolve_connector_env_defaults,
    )

    env_defaults = dict(resolve_connector_env_defaults())
    env_defaults["DALTON_DISCORD_HISTORY_MCP_URL"] = get_dalton_discord_history_mcp_url()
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
        from harness.config.file_utils import substitute_env_vars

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
