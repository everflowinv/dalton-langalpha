"""Pluggable connector registry for ``dalton-research-host``.

The open-source package registers only public connectors (``company-wiki`` and
``federated``). Optional host-side connector extensions are registered externally
via ``DALTON_RESEARCH_HOST_EXTRA_MODULES`` so the Core release package stays
self-contained and free of external host-only modules.
"""

from __future__ import annotations

from collections.abc import Mapping
import hashlib
import importlib
import importlib.util
import inspect
import logging
import re
import sys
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
WikiPostIngestHook = Callable[[dict[str, Any]], Any]


def is_connector_external_readable(connector: Any) -> bool:
    """Return True only when ``connector`` explicitly declares ``external_readable = True``.

    Undeclared connectors fail closed (False) so newly added sources are never
    inadvertently exposed to external accounts.
    """
    return getattr(connector, "external_readable", False) is True


@dataclass(frozen=True)
class ConnectorSourceMeta:
    """Declarative source metadata extracted from a connector class or instance."""

    source_id: str
    server_name: str = ""
    required_capabilities: tuple[CapabilityId, ...] = ()
    require_all_capabilities: bool = True
    default_external_readable: bool = False
    label_zh: str = ""
    label_en: str = ""
    description_zh: str = ""
    description_en: str = ""
    prefixes: tuple[str, ...] = ()
    include_in_federated: bool = False


def extract_connector_source_meta(connector: Any) -> ConnectorSourceMeta | None:
    """Extract normalized source metadata from a connector class or instance.

    Returns ``None`` for unnamed objects or the ``federated`` meta-aggregator.
    Undeclared ``external_readable`` fails closed to ``False``.
    """
    if connector is None:
        return None
    raw_route = str(getattr(connector, "route_id", "") or "").strip().lower()
    if not raw_route or raw_route == "federated":
        return None
    raw_caps = getattr(connector, "required_capabilities", ()) or ()
    caps = tuple(c for c in raw_caps if isinstance(c, CapabilityId))
    raw_prefixes = getattr(connector, "document_prefixes", ()) or ()
    prefixes = tuple(
        str(p).strip().rstrip(":")
        for p in raw_prefixes
        if isinstance(p, str) and str(p).strip().rstrip(":")
    )
    return ConnectorSourceMeta(
        source_id=raw_route,
        server_name=str(getattr(connector, "server_name", "") or "").strip(),
        required_capabilities=caps,
        require_all_capabilities=bool(getattr(connector, "require_all_capabilities", True)),
        default_external_readable=is_connector_external_readable(connector),
        label_zh=str(getattr(connector, "label_zh", "") or "").strip(),
        label_en=str(getattr(connector, "label_en", "") or "").strip(),
        description_zh=str(getattr(connector, "description_zh", "") or "").strip(),
        description_en=str(getattr(connector, "description_en", "") or "").strip(),
        prefixes=prefixes,
        include_in_federated=getattr(connector, "include_in_federated", False) is True,
    )


def get_module_declared_connector_classes(mod: Any) -> tuple[type[Any], ...]:
    """Return connector classes declared by an extra research-host module.

    Checks ``mod.declare_connector_classes()`` or ``mod.CONNECTOR_CLASSES`` first,
    then falls back to top-level classes in ``mod`` declaring ``route_id``.
    """
    declare_fn = getattr(mod, "declare_connector_classes", None)
    if callable(declare_fn):
        raw = declare_fn()
        return tuple(cls for cls in raw if isinstance(cls, type))
    explicit = getattr(mod, "CONNECTOR_CLASSES", None)
    if explicit is not None:
        return tuple(cls for cls in explicit if isinstance(cls, type))
    found: list[type[Any]] = []
    seen: set[type[Any]] = set()
    for _name, obj in vars(mod).items():
        if not isinstance(obj, type) or obj in seen:
            continue
        route_id = str(getattr(obj, "route_id", "") or "").strip().lower()
        if route_id and route_id != "federated":
            seen.add(obj)
            found.append(obj)
    return tuple(found)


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
    external_readable: bool = False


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
    # Optional runtime-bound generic dispatcher for in-process connector `tools/call`
    connector_tool_dispatcher: Callable[..., Awaitable[tuple[int, dict[str, Any]]]] | None = None
    # Optional shutdown hooks (e.g., releasing exclusive file locks)
    shutdown_hooks: list[Callable[[], Awaitable[None] | None]] = field(default_factory=list)
    # Optional callbacks invoked after a wiki document with an original file is committed
    wiki_post_ingest_hooks: list[WikiPostIngestHook] = field(default_factory=list)

    def register_connector(self, connector: ResearchConnector) -> None:
        norm_route = str(connector.route_id or "").strip().lower()
        if not norm_route:
            raise ValueError("Connector route_id must be non-empty")
        if norm_route in self.connectors:
            raise ValueError(f"Connector route {norm_route!r} is already registered")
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
        external_readable: bool | None = None,
    ) -> None:
        norm_source_id = str(source_id or "").strip().lower()
        if not norm_source_id:
            raise ValueError("Federated source_id must be non-empty")
        if (
            norm_source_id in self.federated_sources
            or norm_source_id in self.federated_search_legs
            or (list_fn is not None and norm_source_id in self.federated_list_legs)
        ):
            raise ValueError(f"Federated source {norm_source_id!r} is already registered")
        cleaned_prefixes = tuple(prefixes)
        for pref in cleaned_prefixes:
            existing_owner = self.prefix_to_source.get(pref)
            if existing_owner is not None and existing_owner != norm_source_id:
                raise ValueError(
                    f"Document prefix {pref!r} is already registered to source {existing_owner!r}"
                )
            if pref in self.prefix_read_handlers and existing_owner != norm_source_id:
                raise ValueError(f"Document prefix {pref!r} already has a registered read handler")
        eff_fuse_local = (not top_level_block) if fuse_local is None else bool(fuse_local)
        if external_readable is None:
            eff_external_readable = is_connector_external_readable(self.connectors.get(norm_source_id))
        else:
            eff_external_readable = external_readable is True
        spec = FederatedSourceSpec(
            source_id=norm_source_id,
            capability=capability,
            search_fn=search_fn,
            list_fn=list_fn,
            allowed_params=frozenset(allowed_params),
            prefixes=cleaned_prefixes,
            top_level_block=bool(top_level_block),
            fuse_local=eff_fuse_local,
            provenance_identity=str(provenance_identity or "internal_note"),
            external_readable=eff_external_readable,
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
        norm_sid = str(source_id).strip().lower() if source_id else None
        if prefix in self.prefix_read_handlers:
            raise ValueError(f"Prefix read handler for {prefix!r} is already registered")
        existing_owner = self.prefix_to_source.get(prefix)
        if existing_owner is not None and norm_sid is not None and existing_owner != norm_sid:
            raise ValueError(
                f"Document prefix {prefix!r} is already registered to source {existing_owner!r}"
            )
        self.prefix_read_handlers[prefix] = (capability, handler)
        if norm_sid:
            self.prefix_to_source[prefix] = norm_sid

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

    def register_wiki_post_ingest(self, callback: WikiPostIngestHook) -> None:
        self.wiki_post_ingest_hooks.append(callback)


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


def _find_registry_conflicts(
    target: ConnectorRegistry,
    staged: ConnectorRegistry,
    *,
    reserved_routes: frozenset[str],
) -> list[str]:
    """Return conflict descriptions if ``staged`` would overwrite built-in or existing keys in ``target``."""
    conflicts: list[str] = []

    for raw_route in staged.connectors:
        norm_route = str(raw_route or "").strip().lower()
        if not norm_route or norm_route in reserved_routes or norm_route in target.connectors:
            conflicts.append(f"route:{norm_route or raw_route}")

    existing_sources = (
        set(target.federated_sources.keys())
        | set(target.federated_search_legs.keys())
        | set(target.federated_list_legs.keys())
    )
    staged_sources = (
        set(staged.federated_sources.keys())
        | set(staged.federated_search_legs.keys())
        | set(staged.federated_list_legs.keys())
    )
    for raw_src in sorted(staged_sources):
        norm_src = str(raw_src or "").strip().lower()
        if not norm_src or norm_src in reserved_routes or norm_src in existing_sources:
            conflicts.append(f"federated_source:{norm_src or raw_src}")

    existing_prefixes: set[str] = (
        set(target.prefix_read_handlers.keys())
        | set(target.prefix_to_source.keys())
        | {"image"}
    )
    for spec in target.federated_sources.values():
        existing_prefixes.update(spec.prefixes)
    existing_prefixes_lower = {str(p).strip().rstrip(":").lower() for p in existing_prefixes}

    staged_prefixes: set[str] = set(staged.prefix_read_handlers.keys()) | set(staged.prefix_to_source.keys())
    for spec in staged.federated_sources.values():
        staged_prefixes.update(spec.prefixes)
    for raw_pref in sorted(staged_prefixes):
        norm_pref = str(raw_pref or "").strip().rstrip(":").lower()
        if not norm_pref or raw_pref in existing_prefixes or norm_pref in existing_prefixes_lower:
            conflicts.append(f"prefix:{raw_pref}")

    for attr, label in (
        ("ingest_handlers", "ingest"),
        ("federated_aliases", "federated_alias"),
        ("health_probes", "health_probe"),
        ("health_fields", "health_field"),
        ("lock_handoff_handlers", "lock_handoff"),
        ("lock_prepare_handoff_handlers", "lock_prepare_handoff"),
        ("internal_routes", "internal_route"),
    ):
        target_map = getattr(target, attr)
        staged_map = getattr(staged, attr)
        for key in staged_map:
            if key in target_map:
                conflicts.append(f"{label}:{key}")

    return conflicts


def _commit_staged_registry(target: ConnectorRegistry, staged: ConnectorRegistry) -> None:
    """Atomically apply a validated staging registry into ``target``."""
    for raw_route, conn in staged.connectors.items():
        target.connectors[str(raw_route).strip().lower()] = conn
    target.ingest_handlers.update(staged.ingest_handlers)
    for raw_src, spec in staged.federated_sources.items():
        target.federated_sources[str(raw_src).strip().lower()] = spec
    for raw_src, leg in staged.federated_search_legs.items():
        target.federated_search_legs[str(raw_src).strip().lower()] = leg
    for raw_src, leg in staged.federated_list_legs.items():
        target.federated_list_legs[str(raw_src).strip().lower()] = leg
    target.federated_aliases.update(staged.federated_aliases)
    target.prefix_read_handlers.update(staged.prefix_read_handlers)
    for pref, src_id in staged.prefix_to_source.items():
        target.prefix_to_source[pref] = str(src_id).strip().lower()
    for secret in staged.caller_admin_secrets:
        target.register_caller_admin_secret(secret)
    target.health_probes.update(staged.health_probes)
    target.health_fields.update(staged.health_fields)
    target.lock_handoff_handlers.update(staged.lock_handoff_handlers)
    target.lock_prepare_handoff_handlers.update(staged.lock_prepare_handoff_handlers)
    target.internal_routes.update(staged.internal_routes)
    target.shutdown_hooks.extend(staged.shutdown_hooks)
    target.wiki_post_ingest_hooks.extend(staged.wiki_post_ingest_hooks)


def _restore_sys_module(mod_name: str, *, had_prev_mod: bool, prev_mod: Any) -> None:
    if had_prev_mod:
        sys.modules[mod_name] = prev_mod
    else:
        sys.modules.pop(mod_name, None)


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
        clear_extra_plugin_registration_conflicts,
        extra_research_connector_specs,
        mark_extra_plugin_registration_conflict,
    )
    from src.dalton.plugin_loader import iter_extra_plugin_dirs

    clear_extra_plugin_registration_conflicts(iter_extra_plugin_dirs(environ))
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
        mod_digest = hashlib.sha256(str(entry_path.resolve()).encode("utf-8")).hexdigest()[:10]
        mod_name = f"dalton_extra_plugin_connector_{mod_slug}_{mod_digest}"
        had_prev_mod = mod_name in sys.modules
        prev_mod = sys.modules.get(mod_name)
        try:
            mod_spec = importlib.util.spec_from_file_location(mod_name, entry_path)
            if mod_spec is None or mod_spec.loader is None:
                mark_extra_plugin_registration_conflict(spec.plugin_dir, ("load_error",))
                logger.warning("Cannot load extra plugin connector module from %s", entry_path)
                continue
            mod = importlib.util.module_from_spec(mod_spec)
            sys.modules[mod_name] = mod
            mod_spec.loader.exec_module(mod)
            register_fn = getattr(mod, "register", None)
            if not callable(register_fn):
                _restore_sys_module(mod_name, had_prev_mod=had_prev_mod, prev_mod=prev_mod)
                mark_extra_plugin_registration_conflict(spec.plugin_dir, ("missing_register",))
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
            staging = ConnectorRegistry()
            if accepts_caps:
                register_fn(staging, config, active_caps=active_caps)
            else:
                register_fn(staging, config)
            conflicts = _find_registry_conflicts(
                registry,
                staging,
                reserved_routes=reserved_routes,
            )
            if conflicts:
                _restore_sys_module(mod_name, had_prev_mod=had_prev_mod, prev_mod=prev_mod)
                mark_extra_plugin_registration_conflict(spec.plugin_dir, conflicts)
                logger.warning(
                    "Extra plugin connector %r (%s) attempted to overwrite existing/reserved registry keys (%s); "
                    "rejecting registration and treating plugin as disabled.",
                    rc.route_id,
                    entry_path,
                    ", ".join(conflicts),
                )
                continue
            _commit_staged_registry(registry, staging)
            loaded.append(rc.route_id)
            logger.info("Loaded extra plugin research-host connector: %s (%s)", rc.route_id, entry_path)
        except Exception as exc:
            _restore_sys_module(mod_name, had_prev_mod=had_prev_mod, prev_mod=prev_mod)
            mark_extra_plugin_registration_conflict(spec.plugin_dir, (f"exception:{type(exc).__name__}",))
            logger.exception(
                "Failed to load extra plugin connector %r from %s; rolled back staged entries and left route unregistered.",
                rc.route_id,
                entry_path,
            )
    return loaded
