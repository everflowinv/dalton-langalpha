"""Pluggable connector registry for ``dalton-research-host``.

The open-source package registers only public connectors (``company-wiki`` and
``federated``). Optional host-side connector extensions are registered externally
via ``DALTON_RESEARCH_HOST_EXTRA_MODULES`` so the Core release package stays
self-contained and free of external host-only modules.
"""

from __future__ import annotations

from collections.abc import Mapping
import importlib
import importlib.util
import inspect
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Protocol, runtime_checkable

from src.dalton.capabilities import CapabilityId

logger = logging.getLogger("dalton-research-host")


@runtime_checkable
class ResearchConnector(Protocol):
    """Contract implemented by every connector mounted on ``/mcp/<route_id>``."""

    route_id: str
    server_name: str
    required_capabilities: tuple[CapabilityId, ...]
    require_all_capabilities: bool

    def list_tools(self) -> list[dict[str, Any]]: ...

    async def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        active_caps: frozenset[CapabilityId],
        caller_key: str = "anonymous",
    ) -> dict[str, Any]: ...


IngestHandler = Callable[[dict[str, Any]], Awaitable[tuple[int, dict[str, Any]]]]
FanoutProvider = Callable[
    [str, str | None, str | None, int, dict[str, Any], str],
    Awaitable[dict[str, Any]],
]
ReadHandler = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]
LockHandoffHandler = Callable[[dict[str, Any]], Awaitable[tuple[int, dict[str, Any]] | dict[str, Any]] | tuple[int, dict[str, Any]] | dict[str, Any]]
LockPrepareHandoffHandler = Callable[..., Awaitable[tuple[int, dict[str, Any]] | dict[str, Any]] | tuple[int, dict[str, Any]] | dict[str, Any]]
InternalRouteHandler = Callable[..., Awaitable[tuple[int, dict[str, Any]] | dict[str, Any]] | tuple[int, dict[str, Any]] | dict[str, Any]]
HealthFieldProvider = Callable[[frozenset[CapabilityId]], Any]


@dataclass(frozen=True)
class FederatedSourceSpec:
    """Metadata and handlers for a federated source registered on ``/mcp/federated``."""

    source_id: str
    capability: CapabilityId | None
    search_fn: FanoutProvider
    list_fn: FanoutProvider | None = None
    allowed_params: frozenset[str] = frozenset()
    prefixes: tuple[str, ...] = ()
    top_level_block: bool = False
    fuse_local: bool = True
    provenance_identity: str = "internal_note"


@dataclass
class ConnectorRegistry:
    """In-memory registry of MCP connectors, ingest handlers, lock handoffs, and federated legs."""

    connectors: dict[str, ResearchConnector] = field(default_factory=dict)
    ingest_handlers: dict[str, tuple[CapabilityId, IngestHandler]] = field(default_factory=dict)
    # Federated local/remote source specs and search/list legs keyed by source id
    federated_sources: dict[str, FederatedSourceSpec] = field(default_factory=dict)
    federated_search_legs: dict[str, tuple[CapabilityId | None, FanoutProvider]] = field(default_factory=dict)
    federated_list_legs: dict[str, tuple[CapabilityId | None, FanoutProvider]] = field(default_factory=dict)
    # Named alias groups for optional federated tool bundles registered by extensions
    federated_aliases: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # Prefix-dispatched read handlers keyed by document ID prefix (e.g. 'wiki')
    prefix_read_handlers: dict[str, tuple[CapabilityId | None, ReadHandler]] = field(default_factory=dict)
    prefix_to_source: dict[str, str] = field(default_factory=dict)
    # Additional caller-identity verification secrets registered by host extensions
    caller_admin_secrets: list[str] = field(default_factory=list)
    # Optional health probes and extra top-level health fields contributed by extra modules
    health_probes: dict[str, Callable[[], dict[str, Any]]] = field(default_factory=dict)
    health_fields: dict[str, tuple[CapabilityId | None, HealthFieldProvider]] = field(default_factory=dict)
    # Generic admin lock-handoff handlers for `POST /admin/{connector_id}/acquire-lock`
    lock_handoff_handlers: dict[str, tuple[CapabilityId | None, LockHandoffHandler]] = field(default_factory=dict)
    # Generic admin lock prepare-handoff handlers for `GET/POST /admin/{connector_id}/prepare-handoff`
    lock_prepare_handoff_handlers: dict[str, tuple[CapabilityId | None, LockPrepareHandoffHandler]] = field(
        default_factory=dict
    )
    # Generic admin-authenticated internal HTTP routes mounted at `/internal/{subpath}`
    internal_routes: dict[tuple[str, str], tuple[CapabilityId | None, InternalRouteHandler]] = field(
        default_factory=dict
    )
    # Optional shutdown hooks (e.g., releasing exclusive file locks)
    shutdown_hooks: list[Callable[[], Awaitable[None] | None]] = field(default_factory=list)

    def register_connector(self, connector: ResearchConnector) -> None:
        norm_route = str(connector.route_id or "").strip().lower()
        self.connectors[norm_route] = connector

    def register_ingest(self, name: str, capability: CapabilityId, handler: IngestHandler) -> None:
        self.ingest_handlers[name] = (capability, handler)

    def register_federated_source(
        self,
        source_id: str,
        capability: CapabilityId | None = None,
        *,
        search_fn: FanoutProvider,
        list_fn: FanoutProvider | None = None,
        allowed_params: frozenset[str] | set[str] | tuple[str, ...] = (),
        prefixes: tuple[str, ...] = (),
        top_level_block: bool = False,
        fuse_local: bool | None = None,
        provenance_identity: str = "internal_note",
    ) -> None:
        norm_source_id = str(source_id or "").strip().lower()
        eff_fuse_local = (not top_level_block) if fuse_local is None else bool(fuse_local)
        spec = FederatedSourceSpec(
            source_id=norm_source_id,
            capability=capability,
            search_fn=search_fn,
            list_fn=list_fn,
            allowed_params=frozenset(allowed_params),
            prefixes=tuple(prefixes),
            top_level_block=bool(top_level_block),
            fuse_local=eff_fuse_local,
            provenance_identity=str(provenance_identity or "internal_note"),
        )
        self.federated_sources[norm_source_id] = spec
        self.federated_search_legs[norm_source_id] = (capability, search_fn)
        if list_fn is not None:
            self.federated_list_legs[norm_source_id] = (capability, list_fn)
        for pref in spec.prefixes:
            self.prefix_to_source[pref] = norm_source_id

    def register_federated_alias(self, alias_name: str, source_ids: tuple[str, ...]) -> None:
        self.federated_aliases[alias_name] = tuple(source_ids)

    def register_prefix_reader(
        self,
        prefix: str,
        capability: CapabilityId | None,
        handler: ReadHandler,
        *,
        source_id: str | None = None,
    ) -> None:
        self.prefix_read_handlers[prefix] = (capability, handler)
        if source_id:
            self.prefix_to_source[prefix] = str(source_id).strip().lower()

    def register_health_probe(self, name: str, probe: Callable[[], dict[str, Any]]) -> None:
        self.health_probes[name] = probe

    def register_health_field(
        self,
        field_name: str,
        provider: HealthFieldProvider,
        *,
        capability: CapabilityId | None = None,
    ) -> None:
        self.health_fields[field_name] = (capability, provider)

    def register_lock_handoff(
        self,
        connector_id: str,
        acquire_fn: LockHandoffHandler,
        *,
        capability: CapabilityId | None = None,
    ) -> None:
        """Register an admin lock-acquisition callback for ``POST /admin/{connector_id}/acquire-lock``."""
        self.lock_handoff_handlers[str(connector_id).strip()] = (capability, acquire_fn)

    def register_lock_prepare_handoff(
        self,
        connector_id: str,
        capability: CapabilityId | None,
        prepare_fn: LockPrepareHandoffHandler,
    ) -> None:
        """Register an admin prepare-handoff callback for ``GET/POST /admin/{connector_id}/prepare-handoff``."""
        self.lock_prepare_handoff_handlers[str(connector_id).strip()] = (capability, prepare_fn)

    def register_internal_route(
        self,
        method: str,
        subpath: str,
        capability: CapabilityId | None,
        handler: InternalRouteHandler,
    ) -> None:
        """Register an admin-authenticated internal HTTP route mounted under ``/internal/{subpath}``."""
        norm_method = str(method or "POST").strip().upper()
        norm_subpath = str(subpath or "").strip().lstrip("/")
        if not norm_subpath:
            raise ValueError("internal route subpath must be non-empty")
        self.internal_routes[(norm_method, norm_subpath)] = (capability, handler)

    def register_caller_admin_secret(self, secret: str) -> None:
        cleaned = str(secret or "").strip()
        if cleaned and cleaned not in self.caller_admin_secrets:
            self.caller_admin_secrets.append(cleaned)

    def register_shutdown_hook(self, hook: Callable[[], Awaitable[None] | None]) -> None:
        self.shutdown_hooks.append(hook)


def load_extra_connector_modules(
    registry: ConnectorRegistry,
    module_names: list[str],
    *,
    config: Any,
    active_caps: frozenset[CapabilityId] | None = None,
) -> list[str]:
    """Import each module in `module_names` and invoke its `register(registry, config)` hook."""
    loaded: list[str] = []
    for raw_name in module_names:
        mod_name = raw_name.strip()
        if not mod_name:
            continue
        mod = importlib.import_module(mod_name)
        register_fn = getattr(mod, "register", None)
        if not callable(register_fn):
            raise RuntimeError(
                f"Extra research-host connector module {mod_name!r} does not define callable register(registry, config)"
            )
        try:
            sig = inspect.signature(register_fn)
            accepts_caps = "active_caps" in sig.parameters
        except (TypeError, ValueError):
            accepts_caps = False
        if accepts_caps:
            register_fn(registry, config, active_caps=active_caps)
        else:
            register_fn(registry, config)
        loaded.append(mod_name)
        logger.info("Loaded research-host connector module: %s", mod_name)
    return loaded


def load_extra_plugin_connectors(
    registry: ConnectorRegistry,
    *,
    config: Any,
    active_caps: frozenset[CapabilityId] | None = None,
    profile: Any = None,
    environ: Mapping[str, str] | None = None,
) -> list[str]:
    """Bind ``connector.py`` -> ``register(registry, config)`` for enabled extra research plugins."""
    from src.dalton.capabilities import (
        BATCH4_HOST_CONNECTOR_ROUTES,
        BUILTIN_RESEARCH_HOST_CONNECTOR_ROUTES,
        extra_research_connector_specs,
    )

    reserved_routes = BUILTIN_RESEARCH_HOST_CONNECTOR_ROUTES | BATCH4_HOST_CONNECTOR_ROUTES
    loaded: list[str] = []
    for spec in extra_research_connector_specs(profile=profile, environ=environ):
        rc = spec.research_connector
        if rc is None or not rc.route_id or rc.route_id in reserved_routes:
            continue
        entry_path = rc.entrypoint
        if entry_path is None or not entry_path.is_file():
            continue
        mod_slug = re.sub(r"[^A-Za-z0-9_]", "_", f"{spec.dir_name}_{rc.route_id}")
        mod_name = f"dalton_extra_plugin_connector_{mod_slug}"
        try:
            mod_spec = importlib.util.spec_from_file_location(mod_name, entry_path)
            if mod_spec is None or mod_spec.loader is None:
                logger.warning("Cannot load extra plugin connector module from %s", entry_path)
                continue
            mod = importlib.util.module_from_spec(mod_spec)
            mod_spec.loader.exec_module(mod)
            register_fn = getattr(mod, "register", None)
            if not callable(register_fn):
                logger.warning(
                    "Extra plugin connector %s does not define callable register(registry, config); skipping.",
                    entry_path,
                )
                continue
            try:
                sig = inspect.signature(register_fn)
                accepts_caps = "active_caps" in sig.parameters
            except (TypeError, ValueError):
                accepts_caps = False
            if accepts_caps:
                register_fn(registry, config, active_caps=active_caps)
            else:
                register_fn(registry, config)
            loaded.append(rc.route_id)
            logger.info("Loaded extra plugin research-host connector: %s (%s)", rc.route_id, entry_path)
        except Exception:
            logger.exception(
                "Failed to load extra plugin connector %r from %s; leaving route unregistered.",
                rc.route_id,
                entry_path,
            )
    return loaded
