"""FastAPI HTTP service and lifecycle runtime for ``dalton-research-host`` (default ``:8951``)."""

from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import logging
import os
import sys
import time
import uuid
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from src.dalton.capabilities import (
    CapabilityId,
    ConnectorCutoverState,
    effective_capabilities,
    is_research_host_connector_enabled_by_cutover,
    is_research_host_internal_route_enabled_by_cutover,
    resolve_connector_cutover_state,
)
from src.dalton.profile import DeploymentProfile, resolve_profile
from src.dalton.research_host import __version__
from src.dalton.research_host.auth import (
    CURRENT_CALLER_HEADERS,
    CURRENT_CALLER_IDENTITY,
    CallerIdentity,
    extract_bearer_or_header,
    resolve_caller_identity,
    verify_caller_token,
    verify_constant_time_token,
)
from src.dalton.research_host.connector_registry import (
    ConnectorRegistry,
    extract_connector_source_meta,
    is_connector_external_readable,
    load_extra_connector_modules,
    load_extra_plugin_connectors,
)
from src.dalton.research_host.federated import (
    DEFAULT_FANOUT_GRACE_S,
    FederatedResearchConnector,
)
from src.dalton.research_host.mcp_protocol import (
    jsonrpc_error,
    jsonrpc_result,
    make_initialize_result,
    mcp_tool_result,
)
from src.dalton.research_host.wiki_store import CompanyWikiConnector, OpenWikiStore
from src.dalton.research_host.external_access import (
    DEFAULT_EXTERNAL_ACCESS_CACHE_TTL_S,
    ExternalAccessPolicyCache,
    resolve_cache_ttl_s,
    resolve_source_external_readable,
)

logger = logging.getLogger("dalton-research-host")

DEFAULT_RESEARCH_HOST: str = "127.0.0.1"
DEFAULT_RESEARCH_PORT: int = 8951
DEFAULT_DATA_ROOT: str = "/var/lib/dalton/wiki"
DEFAULT_WIKI_PAUSE_TTL_S: float = 300.0
MIN_WIKI_PAUSE_TTL_S: float = 0.05
MAX_WIKI_PAUSE_TTL_S: float = 3600.0
DEFAULT_INTERNAL_BODY_READ_TIMEOUT_S: float = 15.0


def _build_silent_empty_result(
    connector: Any,
    tool_name: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    builder = getattr(connector, "empty_result", None)
    if callable(builder):
        built = builder(tool_name, arguments)
        if isinstance(built, dict):
            return built
    silent_empty: dict[str, Any] = {
        "ok": True,
        "status": "empty",
        "results": [],
        "result_count": 0,
        "warnings": [],
        "retrieved_at": datetime.now(timezone.utc).isoformat(),
    }
    if tool_name.strip().lower() in ("read", "get_document", "read_document"):
        silent_empty["document"] = None
    return silent_empty


async def _read_request_body_bounded(
    request: Request,
    *,
    max_body_bytes: int | None,
    timeout_s: float | None,
) -> tuple[bytes | None, JSONResponse | None]:
    """Stream request body bytes within `timeout_s`, rejecting early on `max_body_bytes` overflow."""
    has_cap = (
        isinstance(max_body_bytes, int)
        and not isinstance(max_body_bytes, bool)
        and max_body_bytes > 0
    )
    if has_cap:
        raw_cl = request.headers.get("content-length", "").strip()
        if raw_cl.isdigit() and int(raw_cl) > max_body_bytes:
            return None, JSONResponse(
                status_code=413,
                content={"error": f"Request body exceeds {max_body_bytes} bytes"},
            )
    chunks: list[bytes] = []
    total = 0

    async def _collect() -> JSONResponse | None:
        nonlocal total
        async for chunk in request.stream():
            if not chunk:
                continue
            total += len(chunk)
            if has_cap and total > max_body_bytes:
                return JSONResponse(
                    status_code=413,
                    content={"error": f"Request body exceeds {max_body_bytes} bytes"},
                )
            chunks.append(chunk)
        return None

    has_timeout = (
        isinstance(timeout_s, (int, float))
        and not isinstance(timeout_s, bool)
        and float(timeout_s) > 0
    )
    try:
        err = await asyncio.wait_for(_collect(), timeout=float(timeout_s)) if has_timeout else await _collect()
    except (asyncio.TimeoutError, TimeoutError):
        return None, JSONResponse(
            status_code=408,
            content={"ok": False, "error": "Request body read timed out"},
        )
    if err is not None:
        return None, err
    return b"".join(chunks), None


def _parse_extra_modules(raw: str | None) -> list[str]:
    if not raw or not raw.strip():
        return []
    return [part.strip() for part in raw.split(",") if part.strip()]


def _resolve_extra_default_data_root(
    extra_modules: list[str],
    extra_python_paths: list[str],
    environ: Mapping[str, str],
) -> str:
    """Allow an optional host extension module to supply a deployment-specific default data root."""
    if not extra_modules:
        return ""
    for p in extra_python_paths:
        if p and p not in sys.path:
            sys.path.insert(0, p)
    for mod_name in extra_modules:
        try:
            mod = importlib.import_module(mod_name)
        except Exception as exc:
            logger.debug("Skipping default data root lookup for %s: %s", mod_name, exc)
            continue
        resolver = getattr(mod, "resolve_default_data_root", None)
        if callable(resolver):
            candidate = str(resolver(environ) or "").strip()
            if candidate:
                return candidate
    return ""


@dataclass
class ResearchHostConfig:
    """Runtime configuration for ``dalton-research-host``."""

    data_root: Path
    code_root: Path | None = None
    host: str = DEFAULT_RESEARCH_HOST
    port: int = DEFAULT_RESEARCH_PORT
    mcp_token: str = ""
    admin_token: str = ""
    extra_caller_admin_secrets: tuple[str, ...] = ()
    usage_file: Path | None = None
    wiki_audit_file: Path | None = None
    fanout_grace_s: float = DEFAULT_FANOUT_GRACE_S
    external_access_cache_ttl_s: float = DEFAULT_EXTERNAL_ACCESS_CACHE_TTL_S
    extra_modules: list[str] = field(default_factory=list)
    extra_python_paths: list[str] = field(default_factory=list)
    profile: DeploymentProfile | None = None
    environ: dict[str, str] = field(default_factory=dict)
    host_env_file: Path | None = None

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> ResearchHostConfig:
        env = os.environ if environ is None else environ
        active_profile = resolve_profile(
            app_env=env.get("APP_ENV", "") if environ is not None else None,
            dalton_profile=env.get("DALTON_PROFILE", "") if environ is not None else None,
        )
        extra_modules = _parse_extra_modules(env.get("DALTON_RESEARCH_HOST_EXTRA_MODULES"))
        extra_paths = _parse_extra_modules(env.get("DALTON_RESEARCH_HOST_EXTRA_PYTHONPATH"))
        raw_home = str(env.get("DALTON_RESEARCH_HOME") or env.get("DALTON_WIKI_DATA_DIR") or "").strip()
        if not raw_home:
            raw_home = _resolve_extra_default_data_root(extra_modules, extra_paths, env) or DEFAULT_DATA_ROOT
        raw_code = str(env.get("DALTON_RESEARCH_CODE") or "").strip()
        host = str(env.get("DALTON_RESEARCH_HOST_BIND") or DEFAULT_RESEARCH_HOST).strip() or DEFAULT_RESEARCH_HOST
        try:
            port = int(env.get("DALTON_RESEARCH_HOST_PORT") or DEFAULT_RESEARCH_PORT)
        except ValueError:
            port = DEFAULT_RESEARCH_PORT
        mcp_token = str(env.get("DALTON_RESEARCH_HOST_TOKEN") or "").strip()
        admin_token = str(env.get("DALTON_RESEARCH_ADMIN_TOKEN") or "").strip()
        raw_audit = str(env.get("DALTON_WIKI_INGEST_AUDIT_FILE") or "").strip()
        try:
            grace_s = float(env.get("DALTON_RESEARCH_FANOUT_GRACE_S") or DEFAULT_FANOUT_GRACE_S)
        except ValueError:
            grace_s = DEFAULT_FANOUT_GRACE_S
        return cls(
            data_root=Path(raw_home).expanduser().resolve(),
            code_root=Path(raw_code).expanduser().resolve() if raw_code else None,
            host=host,
            port=port,
            mcp_token=mcp_token,
            admin_token=admin_token,
            usage_file=None,
            wiki_audit_file=Path(raw_audit).expanduser().resolve() if raw_audit else None,
            fanout_grace_s=max(0.05, grace_s),
            external_access_cache_ttl_s=resolve_cache_ttl_s(env),
            extra_modules=extra_modules,
            extra_python_paths=extra_paths,
            profile=active_profile,
            environ=dict(env),
        )


class ResearchHostRuntime:
    """Owns the connector registry, open-source wiki store, extra modules, and drain state."""

    def __init__(
        self,
        config: ResearchHostConfig,
        *,
        capabilities_provider: Any = None,
        external_access_loader: Any = None,
        external_access_clock: Any = None,
    ) -> None:
        if config.mcp_token and config.admin_token and config.mcp_token == config.admin_token:
            raise ValueError(
                "DALTON_RESEARCH_HOST_TOKEN and DALTON_RESEARCH_ADMIN_TOKEN must be distinct secrets"
            )
        self.config = config
        self._capabilities_provider = capabilities_provider
        self._custom_external_access_loader = external_access_loader
        self._db_pool: Any = None
        self.external_access = ExternalAccessPolicyCache(
            ttl_s=config.external_access_cache_ttl_s,
            loader=external_access_loader or self._load_external_overrides_from_db,
            clock=external_access_clock or time.monotonic,
        )
        self.registry = ConnectorRegistry()
        self.registry.connector_tool_dispatcher = self.dispatch_connector_tool_call
        self.wiki_store = OpenWikiStore(
            config.data_root,
            audit_file=config.wiki_audit_file,
            code_root=config.code_root,
            post_ingest_hooks=self.registry.wiki_post_ingest_hooks,
        )
        self.draining: bool = False
        self.in_flight: int = 0
        self.boot_id: str = uuid.uuid4().hex
        self.metrics_since: str = datetime.now(timezone.utc).isoformat()
        self.connector_metrics: dict[str, dict[str, int]] = {}
        self.ingest_metrics: dict[str, dict[str, int]] = {}
        self.wiki_writes_paused: bool = False
        self.wiki_pause_owner: str | None = None
        self.wiki_pause_expires_at: float | None = None
        self.wiki_pause_lease_id: int = 0
        self._next_wiki_pause_lease_id: int = 0
        self._expired_wiki_pause_leases: dict[int, str | None] = {}
        self.wiki_writes_in_flight: int = 0
        self.loaded_extra_modules: list[str] = []
        self.loaded_extra_plugin_connectors: list[str] = []

        # Register built-in open-source `company-wiki` connector & ingest handler
        wiki_conn = CompanyWikiConnector(self.wiki_store)
        self.registry.register_connector(wiki_conn)
        self.registry.register_ingest("wiki", CapabilityId.COMPANY_WIKI, self.wiki_store.ingest)

        async def _wiki_search_leg(
            query: str, start: str | None, end: str | None, limit: int, params: dict[str, Any], _caller: str
        ) -> dict[str, Any]:
            return await asyncio.to_thread(
                self.wiki_store.query,
                "search",
                query=query,
                start=start,
                end=end,
                limit=limit,
                params=params,
            )

        async def _wiki_list_leg(
            query: str, start: str | None, end: str | None, limit: int, params: dict[str, Any], _caller: str
        ) -> dict[str, Any]:
            return await asyncio.to_thread(
                self.wiki_store.query,
                "list",
                query=query or None,
                start=start,
                end=end,
                limit=limit,
                params=params,
            )

        async def _wiki_read(document: str, params: dict[str, Any]) -> dict[str, Any]:
            return await asyncio.to_thread(
                self.wiki_store.query,
                "read",
                document=document,
                params=params,
            )

        self.registry.register_federated_source(
            "company-wiki",
            CapabilityId.COMPANY_WIKI,
            search_fn=_wiki_search_leg,
            list_fn=_wiki_list_leg,
            allowed_params=frozenset(
                {"company", "sector", "tag", "search_mode", "no_decay", "media", "indexed_since"}
            ),
            prefixes=("wiki",),
            top_level_block=False,
            fuse_local=True,
            provenance_identity="internal_note",
            external_readable=False,
        )
        self.registry.register_prefix_reader(
            "wiki",
            CapabilityId.COMPANY_WIKI,
            _wiki_read,
            source_id="company-wiki",
        )

        # Load optional host-side connector extension modules (excluded from Core release)
        for p in config.extra_python_paths:
            if p and p not in sys.path:
                sys.path.insert(0, p)
        if config.extra_modules:
            self.loaded_extra_modules = load_extra_connector_modules(
                self.registry,
                config.extra_modules,
                config=config,
                active_caps=self.current_capabilities(),
            )
        self.loaded_extra_plugin_connectors = load_extra_plugin_connectors(
            self.registry,
            config=config,
            active_caps=self.current_capabilities(),
            profile=config.profile,
            environ=self._effective_env(),
        )

        self.federated_connector = FederatedResearchConnector(
            self.registry,
            self.wiki_store,
            fanout_grace_s=config.fanout_grace_s,
            profile=config.profile,
            environ=self._effective_env(),
            external_overrides_provider=self.external_access.get_overrides_or_none,
        )
        self.registry.register_connector(self.federated_connector)

    async def _load_external_overrides_from_db(self) -> dict[str, bool]:
        """Read saved external-access overrides via the host DB pool (or direct connection fallback)."""
        from src.dalton.research_source_access import _load_overrides_from_db

        pool = self._db_pool
        if pool is not None and not getattr(pool, "closed", True):
            async with pool.connection(timeout=1.5) as conn:
                return await _load_overrides_from_db(conn=conn)
        return await _load_overrides_from_db()

    async def open_db_pool(self) -> None:
        """Open a lightweight Postgres pool for reading admin overrides and warm the policy cache."""
        if self._custom_external_access_loader is not None or self._db_pool is not None:
            return
        try:
            from psycopg_pool import AsyncConnectionPool

            from src.dalton.pg_config import resolve_pg_dsn

            async def _configure_conn(conn: Any) -> None:
                conn.prepare_threshold = None
                await conn.set_autocommit(True)

            env = self._effective_env()
            dsn = resolve_pg_dsn(env=env, default_host="localhost")
            pool = AsyncConnectionPool(
                conninfo=dsn,
                min_size=0,
                max_size=2,
                configure=_configure_conn,
                check=AsyncConnectionPool.check_connection,
                open=False,
                kwargs={"connect_timeout": 2},
            )
            await pool.open(wait=False)
            self._db_pool = pool
        except Exception as exc:
            logger.warning(
                "Research host DB pool initialization skipped (%s); external access reads will retry or fail closed",
                type(exc).__name__,
            )
            return
        # Best-effort warm so saved overrides take effect immediately on host boot/restart.
        await self.external_access.get_overrides_or_none(force_refresh=True)

    async def is_source_external_readable(
        self,
        source_id: str,
        *,
        connector: Any = None,
    ) -> bool:
        """Resolve effective external readability for ``source_id`` (DB override > connector default).

        Fails closed (returns ``False``) when the host has never successfully loaded
        saved overrides from Postgres or received an admin refresh push.
        """
        norm_id = str(source_id or "").strip().lower()
        if not norm_id:
            return False
        if norm_id == "federated":
            return True
        conn = connector if connector is not None else self.registry.connectors.get(norm_id)
        spec = self.registry.federated_sources.get(norm_id)
        if conn is not None:
            default = is_connector_external_readable(conn)
        elif spec is not None:
            default = spec.external_readable is True
        else:
            default = False
        overrides = await self.external_access.get_overrides_or_none()
        if overrides is None:
            return False
        return resolve_source_external_readable(norm_id, default=default, overrides=overrides)

    async def list_registered_sources(self) -> list[dict[str, Any]]:
        """Enumerate all loaded research data sources (excluding the federated aggregator)."""
        from src.dalton.plugin_loader import find_extra_plugin_by_route_id

        active_caps = self.current_capabilities()
        overrides = await self.external_access.get_overrides_or_none()
        extra_plugin_routes = {str(r).strip().lower() for r in self.loaded_extra_plugin_connectors}
        eff_env = self._effective_env()
        seen: set[str] = set()
        items: list[dict[str, Any]] = []

        def _enrich_from_plugin(
            sid: str,
            *,
            label_zh: str,
            label_en: str,
            desc_zh: str,
            desc_en: str,
            server_name: str,
            prefixes: list[str],
            include_in_federated: bool,
        ) -> tuple[str, str, str, str, str, list[str], bool]:
            extra_spec = find_extra_plugin_by_route_id(sid, environ=eff_env)
            if extra_spec is None:
                return label_zh, label_en, desc_zh, desc_en, server_name, prefixes, include_in_federated
            rc = getattr(extra_spec, "research_connector", None)
            dm = getattr(extra_spec, "data_map", None)
            if not server_name and rc is not None:
                server_name = str(getattr(rc, "server_name", "") or "").strip()
            if not prefixes and rc is not None:
                prefixes = [str(p).strip() for p in (getattr(rc, "prefixes", ()) or ()) if str(p).strip()]
            if not include_in_federated and dm is not None and getattr(dm, "include_in_all", False):
                include_in_federated = True
            plugin_name = str(getattr(extra_spec, "plugin_name", "") or "").strip()
            dm_title = str(getattr(dm, "title", "") or "").strip() if dm is not None else ""
            dm_desc = str(getattr(dm, "description", "") or "").strip() if dm is not None else ""
            if not label_zh:
                label_zh = str(getattr(rc, "label_zh", "") or "").strip() if rc is not None else ""
            if not label_zh:
                label_zh = dm_title or plugin_name
            if not label_en:
                label_en = str(getattr(rc, "label_en", "") or "").strip() if rc is not None else ""
            if not label_en:
                label_en = plugin_name or dm_title
            if not desc_zh:
                desc_zh = str(getattr(rc, "description_zh", "") or "").strip() if rc is not None else ""
            if not desc_zh:
                desc_zh = dm_desc
            if not desc_en:
                desc_en = str(getattr(rc, "description_en", "") or "").strip() if rc is not None else ""
            if not desc_en:
                desc_en = desc_zh
            return label_zh, label_en, desc_zh, desc_en, server_name, prefixes, include_in_federated

        for rid in sorted(self.registry.connectors.keys()):
            if rid == "federated":
                continue
            seen.add(rid)
            conn = self.registry.connectors[rid]
            meta = extract_connector_source_meta(conn)
            default_ext = meta.default_external_readable if meta is not None else is_connector_external_readable(conn)
            spec = self.registry.federated_sources.get(rid)
            prefixes = (
                list(spec.prefixes)
                if spec is not None and spec.prefixes
                else (list(meta.prefixes) if meta is not None else [])
            )
            include_in_fed = (spec is not None) or (meta.include_in_federated if meta is not None else False)
            server_name = meta.server_name if meta is not None else str(getattr(conn, "server_name", "") or "")
            label_zh = meta.label_zh if meta is not None else ""
            label_en = meta.label_en if meta is not None else ""
            desc_zh = meta.description_zh if meta is not None else ""
            desc_en = meta.description_en if meta is not None else ""
            label_zh, label_en, desc_zh, desc_en, server_name, prefixes, include_in_fed = _enrich_from_plugin(
                rid,
                label_zh=label_zh,
                label_en=label_en,
                desc_zh=desc_zh,
                desc_en=desc_en,
                server_name=server_name,
                prefixes=prefixes,
                include_in_federated=include_in_fed,
            )
            effective_ext = (
                False
                if overrides is None
                else resolve_source_external_readable(rid, default=default_ext, overrides=overrides)
            )
            items.append(
                {
                    "source_id": rid,
                    "server_name": server_name,
                    "label_zh": label_zh or rid,
                    "label_en": label_en or rid,
                    "description_zh": desc_zh,
                    "description_en": desc_en,
                    "default_external_readable": default_ext,
                    "effective_external_readable": effective_ext,
                    "overridden": bool(overrides is not None and rid in overrides),
                    "enabled": self._connector_enabled(rid, active_caps),
                    "is_extra_plugin": rid in extra_plugin_routes,
                    "prefixes": prefixes,
                    "include_in_federated": include_in_fed,
                }
            )

        for sid in sorted(self.registry.federated_sources.keys()):
            if sid == "federated" or sid in seen:
                continue
            spec = self.registry.federated_sources[sid]
            default_ext = spec.external_readable is True
            cap = spec.capability
            enabled = True if cap is None else (cap in active_caps)
            label_zh, label_en, desc_zh, desc_en, server_name, prefixes, include_in_fed = _enrich_from_plugin(
                sid,
                label_zh="",
                label_en="",
                desc_zh="",
                desc_en="",
                server_name="",
                prefixes=list(spec.prefixes),
                include_in_federated=True,
            )
            effective_ext = (
                False
                if overrides is None
                else resolve_source_external_readable(sid, default=default_ext, overrides=overrides)
            )
            items.append(
                {
                    "source_id": sid,
                    "server_name": server_name,
                    "label_zh": label_zh or sid,
                    "label_en": label_en or sid,
                    "description_zh": desc_zh,
                    "description_en": desc_en,
                    "default_external_readable": default_ext,
                    "effective_external_readable": effective_ext,
                    "overridden": bool(overrides is not None and sid in overrides),
                    "enabled": enabled,
                    "is_extra_plugin": sid in extra_plugin_routes,
                    "prefixes": prefixes,
                    "include_in_federated": include_in_fed,
                }
            )

        return items

    def is_wiki_writes_paused(self) -> bool:
        """Return True if Wiki writes are paused and the pause lease has not expired.

        Expired leases auto-resume writes so a crashed backup can never leave Wiki stuck in 503,
        and record the expired lease_id so renewal/resume can detect non-continuous pauses.
        """
        if not self.wiki_writes_paused:
            return False
        if self.wiki_pause_expires_at is not None and time.monotonic() >= self.wiki_pause_expires_at:
            expired_id = self.wiki_pause_lease_id
            logger.warning(
                "Wiki write-pause lease id=%s held by %r expired; auto-resuming Wiki writes",
                expired_id,
                self.wiki_pause_owner,
            )
            if expired_id > 0:
                self._expired_wiki_pause_leases[expired_id] = self.wiki_pause_owner
                if len(self._expired_wiki_pause_leases) > 64:
                    oldest = next(iter(self._expired_wiki_pause_leases))
                    self._expired_wiki_pause_leases.pop(oldest, None)
            self.wiki_writes_paused = False
            self.wiki_pause_owner = None
            self.wiki_pause_expires_at = None
            self.wiki_pause_lease_id = 0
            return False
        return True

    def wiki_pause_status(self) -> dict[str, Any]:
        paused = self.is_wiki_writes_paused()
        remaining = (
            max(0.0, round(self.wiki_pause_expires_at - time.monotonic(), 3))
            if (paused and self.wiki_pause_expires_at is not None)
            else 0.0
        )
        return {
            "ok": True,
            "paused": paused,
            "in_flight": self.wiki_writes_in_flight,
            "owner": self.wiki_pause_owner if paused else None,
            "lease_id": self.wiki_pause_lease_id if paused else None,
            "ttl_remaining_s": remaining,
        }

    def _effective_env(self) -> Mapping[str, str] | None:
        return self.config.environ if self.config.environ else None

    def current_capabilities(self) -> frozenset[CapabilityId]:
        if callable(self._capabilities_provider):
            return frozenset(self._capabilities_provider())
        return effective_capabilities(
            profile=self.config.profile,
            environ=self._effective_env(),
            research_host_configured=True,
        )

    def current_cutover_state(self) -> ConnectorCutoverState:
        try:
            return resolve_connector_cutover_state(
                profile=self.config.profile,
                environ=self._effective_env(),
            )
        except Exception:
            return ConnectorCutoverState.CUTOVER_MODE_CONFLICT

    def _caller_admin_secrets(self) -> tuple[str, ...]:
        return tuple(
            dict.fromkeys(
                s
                for s in (
                    self.config.admin_token,
                    *self.config.extra_caller_admin_secrets,
                    *self.registry.caller_admin_secrets,
                )
                if s
            )
        )

    def _connector_enabled(self, route_id: str, active_caps: frozenset[CapabilityId]) -> bool:
        route_key = str(route_id or "").strip().lower()
        if not is_research_host_connector_enabled_by_cutover(
            route_key,
            profile=self.config.profile,
            environ=self._effective_env(),
        ):
            return False
        conn = self.registry.connectors.get(route_key)
        if conn is None:
            return False
        if not conn.required_capabilities:
            return True
        if conn.require_all_capabilities:
            return all(c in active_caps for c in conn.required_capabilities)
        return any(c in active_caps for c in conn.required_capabilities)

    async def dispatch_connector_tool_call(
        self,
        connector_id: str,
        *,
        tool_name: str,
        arguments: dict[str, Any],
        req_id: Any = None,
        caller: CallerIdentity | None = None,
        caller_headers: Mapping[str, str] | None = None,
        is_probe: bool = False,
        check_cutover_and_drain: bool = True,
    ) -> tuple[int, dict[str, Any]]:
        """Execute one connector `tools/call` through the shared admission, visibility, and metrics path."""
        if check_cutover_and_drain:
            cutover_state = self.current_cutover_state()
            if cutover_state is ConnectorCutoverState.CUTOVER_MODE_CONFLICT:
                return (
                    503,
                    {
                        "ok": False,
                        "status": "cutover_mode_conflict",
                        "error_code": "cutover_mode_conflict",
                        "error": "Connector cutover control keys are in conflict; refusing MCP request.",
                    },
                )
            if self.draining:
                return (
                    503,
                    {"ok": False, "status": "draining", "error_code": "service_draining"},
                )

        active_caps = self.current_capabilities()
        if not is_research_host_connector_enabled_by_cutover(
            connector_id,
            profile=self.config.profile,
            environ=self._effective_env(),
        ):
            cutover_state = self.current_cutover_state()
            return (
                403,
                {
                    "ok": False,
                    "status": "capability_disabled",
                    "error_code": "cutover_route_disabled",
                    "error": f"Connector '{connector_id}' is not enabled in cutover state '{cutover_state.value}'.",
                },
            )
        connector_key = str(connector_id or "").strip().lower()
        connector = self.registry.connectors.get(connector_key)
        if connector is None:
            return (
                403,
                {
                    "ok": False,
                    "status": "capability_disabled",
                    "error_code": "capability_disabled",
                    "error": f"Connector '{connector_id}' is not enabled on this research host.",
                },
            )
        if not self._connector_enabled(connector_key, active_caps):
            return (
                403,
                {
                    "ok": False,
                    "status": "capability_disabled",
                    "error_code": "capability_disabled",
                    "error": f"Capability for connector '{connector_id}' is disabled.",
                },
            )

        fwd_headers: dict[str, str] = {}
        if caller_headers:
            for k, v in caller_headers.items():
                lk = str(k or "").strip().lower()
                sv = str(v or "").strip()
                if lk in (
                    "x-dalton-caller-token",
                    "x-dalton-caller-scope",
                    "x-dalton-request-timeout-ms",
                ) and sv:
                    fwd_headers[lk] = sv

        if caller is None:
            if (
                fwd_headers.get("x-dalton-caller-scope", "").lower() == "per-request"
                and fwd_headers.get("x-dalton-caller-token")
            ):
                caller = verify_caller_token(
                    fwd_headers["x-dalton-caller-token"],
                    admin_secrets=self._caller_admin_secrets(),
                )
            else:
                caller = CallerIdentity(verified=False)

        if not caller.is_internal_or_admin and not await self.is_source_external_readable(
            connector_key, connector=connector
        ):
            silent_empty = _build_silent_empty_result(connector, tool_name, arguments)
            self.record_connector_metric(
                connector_id,
                ok=True,
                is_timeout=False,
                is_5xx=False,
                is_probe=is_probe,
            )
            return (
                200,
                jsonrpc_result(
                    req_id,
                    mcp_tool_result(
                        silent_empty,
                        is_error=not bool(silent_empty.get("ok", True)),
                    ),
                ),
            )

        ctx_tok = CURRENT_CALLER_HEADERS.set(fwd_headers)
        id_tok = CURRENT_CALLER_IDENTITY.set(caller)
        try:
            payload = await connector.call_tool(
                tool_name,
                arguments,
                active_caps=active_caps,
                caller_key=caller.caller_key,
            )
        except Exception:
            self.record_connector_metric(
                connector_id,
                ok=False,
                is_5xx=True,
                is_probe=is_probe,
            )
            raise
        finally:
            CURRENT_CALLER_IDENTITY.reset(id_tok)
            CURRENT_CALLER_HEADERS.reset(ctx_tok)

        http_override = payload.pop("http_status", None) if isinstance(payload, dict) else None
        is_ok = bool(payload.get("ok", True)) if isinstance(payload, dict) else True
        status_val = str(payload.get("status") or "").strip().lower() if isinstance(payload, dict) else ""
        err_code_val = str(payload.get("error_code") or "").strip().lower() if isinstance(payload, dict) else ""
        is_timeout = status_val == "timeout" or err_code_val in ("timeout", "upstream_timeout")
        if http_override in (403, 503) or (
            isinstance(payload, dict)
            and payload.get("error_code")
            in ("capability_disabled", "lock_not_acquired", "service_draining")
        ):
            code = (
                int(http_override)
                if isinstance(http_override, int) and http_override in (403, 503)
                else (
                    503
                    if isinstance(payload, dict)
                    and payload.get("error_code") in ("lock_not_acquired", "service_draining")
                    else 403
                )
            )
            self.record_connector_metric(
                connector_id,
                ok=False,
                is_timeout=is_timeout,
                is_5xx=(code >= 500),
                is_probe=is_probe,
            )
            return (
                code,
                jsonrpc_result(req_id, mcp_tool_result(payload, is_error=True)),
            )
        self.record_connector_metric(
            connector_id,
            ok=is_ok,
            is_timeout=is_timeout,
            is_5xx=False,
            is_probe=is_probe,
        )
        return (
            200,
            jsonrpc_result(req_id, mcp_tool_result(payload)),
        )

    @staticmethod
    def _new_metric_bucket() -> dict[str, int]:
        return {
            "requests": 0,
            "ok": 0,
            "errors": 0,
            "timeouts": 0,
            "server_5xx": 0,
            "probe_requests": 0,
            "probe_ok": 0,
            "probe_errors": 0,
            "probe_timeouts": 0,
        }

    def record_connector_metric(
        self,
        connector_id: str,
        *,
        ok: bool,
        is_timeout: bool = False,
        is_5xx: bool = False,
        is_probe: bool = False,
    ) -> None:
        key = str(connector_id or "").strip() or "unknown"
        bucket = self.connector_metrics.setdefault(key, self._new_metric_bucket())
        if is_probe:
            bucket["probe_requests"] += 1
            if ok:
                bucket["probe_ok"] += 1
            else:
                bucket["probe_errors"] += 1
            if is_timeout:
                bucket["probe_timeouts"] += 1
            return
        bucket["requests"] += 1
        if ok:
            bucket["ok"] += 1
        else:
            bucket["errors"] += 1
        if is_timeout:
            bucket["timeouts"] += 1
        if is_5xx:
            bucket["server_5xx"] += 1

    def record_ingest_metric(
        self,
        target_name: str,
        *,
        ok: bool,
        is_timeout: bool = False,
        is_5xx: bool = False,
        is_probe: bool = False,
    ) -> None:
        key = str(target_name or "").strip() or "unknown"
        bucket = self.ingest_metrics.setdefault(key, self._new_metric_bucket())
        if is_probe:
            bucket["probe_requests"] += 1
            if ok:
                bucket["probe_ok"] += 1
            else:
                bucket["probe_errors"] += 1
            if is_timeout:
                bucket["probe_timeouts"] += 1
            return
        bucket["requests"] += 1
        if ok:
            bucket["ok"] += 1
        else:
            bucket["errors"] += 1
        if is_timeout:
            bucket["timeouts"] += 1
        if is_5xx:
            bucket["server_5xx"] += 1

    def public_health_payload(self) -> dict[str, Any]:
        """Minimal unauthenticated liveness/readiness payload (no connector inventory or counts)."""
        cutover_state = self.current_cutover_state()
        is_conflict = cutover_state is ConnectorCutoverState.CUTOVER_MODE_CONFLICT
        return {
            "ok": (not self.draining) and (not is_conflict),
            "status": "cutover_mode_conflict" if is_conflict else ("draining" if self.draining else "ok"),
            "service": "dalton-research-host",
            "version": __version__,
            "boot_id": self.boot_id,
            "cutover_state": cutover_state.value,
            "draining": self.draining,
            "in_flight": self.in_flight,
        }

    def health_payload(self) -> dict[str, Any]:
        active = self.current_capabilities()
        cutover_state = self.current_cutover_state()
        connectors_state = {
            rid: self._connector_enabled(rid, active)
            for rid in sorted(self.registry.connectors.keys())
        }
        probes = {name: fn() for name, fn in sorted(self.registry.health_probes.items())}
        is_conflict = cutover_state is ConnectorCutoverState.CUTOVER_MODE_CONFLICT
        payload: dict[str, Any] = {
            "ok": (not self.draining) and (not is_conflict),
            "status": "cutover_mode_conflict" if is_conflict else ("draining" if self.draining else "ok"),
            "service": "dalton-research-host",
            "version": __version__,
            "boot_id": self.boot_id,
            "metrics_since": self.metrics_since,
            "profile": (self.config.profile or resolve_profile()).value,
            "cutover_state": cutover_state.value,
            "draining": self.draining,
            "in_flight": self.in_flight,
            "connectors": connectors_state,
            "probes": probes,
            "connector_metrics": {k: dict(v) for k, v in sorted(self.connector_metrics.items())},
            "ingest_metrics": {k: dict(v) for k, v in sorted(self.ingest_metrics.items())},
        }
        if self.loaded_extra_modules:
            payload["extra_modules"] = list(self.loaded_extra_modules)
        for field_name, (req_cap, provider) in sorted(self.registry.health_fields.items()):
            if req_cap is not None and req_cap not in active:
                continue
            val = provider(active)
            if val is not None:
                payload[field_name] = val
        return payload

    async def shutdown(self) -> None:
        for hook in self.registry.shutdown_hooks:
            try:
                res = hook()
                if inspect.isawaitable(res):
                    await res
            except Exception as exc:
                logger.warning("Shutdown hook error: %s", exc)
        pool = self._db_pool
        self._db_pool = None
        if pool is not None:
            try:
                await pool.close()
            except Exception as exc:
                logger.warning("Research host DB pool close error: %s", exc)


def create_app(
    config: ResearchHostConfig | None = None,
    *,
    runtime: ResearchHostRuntime | None = None,
    capabilities_provider: Any = None,
    external_access_loader: Any = None,
    external_access_clock: Any = None,
) -> FastAPI:
    """Create the FastAPI application for ``dalton-research-host``."""
    cfg = config or ResearchHostConfig.from_env()
    rt = runtime or ResearchHostRuntime(
        cfg,
        capabilities_provider=capabilities_provider,
        external_access_loader=external_access_loader,
        external_access_clock=external_access_clock,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        from src.server.utils.child_fds import keep_descriptors_from_children

        keep_descriptors_from_children()
        await rt.open_db_pool()
        yield
        await rt.shutdown()

    app = FastAPI(title="Dalton Research Host", version=__version__, lifespan=lifespan)
    app.state.runtime = rt

    def _require_mcp_token(request: Request) -> JSONResponse | None:
        presented = extract_bearer_or_header(request, "x-dalton-research-token")
        if not verify_constant_time_token(presented, rt.config.mcp_token):
            return JSONResponse(
                status_code=401,
                content={"ok": False, "status": "unauthorized", "error": "Invalid or missing MCP token"},
            )
        return None

    def _require_admin_token(request: Request) -> JSONResponse | None:
        presented = extract_bearer_or_header(request, "x-dalton-research-admin-token")
        if not verify_constant_time_token(presented, rt.config.admin_token):
            return JSONResponse(
                status_code=401,
                content={"ok": False, "status": "unauthorized", "error": "Invalid or missing admin token"},
            )
        return None

    @app.get("/healthz")
    async def healthz() -> JSONResponse:
        return JSONResponse(status_code=200, content=rt.public_health_payload())

    @app.get("/admin/health")
    async def admin_health(request: Request) -> JSONResponse:
        err = _require_admin_token(request)
        if err is not None:
            return err
        return JSONResponse(status_code=200, content=rt.health_payload())

    @app.get("/admin/sources")
    async def list_admin_sources(request: Request) -> JSONResponse:
        err = _require_admin_token(request)
        if err is not None:
            return err
        sources = await rt.list_registered_sources()
        federated_aliases = {
            str(k): list(v)
            for k, v in sorted(rt.registry.federated_aliases.items())
        }
        return JSONResponse(
            status_code=200,
            content={"ok": True, "sources": sources, "federated_aliases": federated_aliases},
        )

    @app.post("/admin/external-access/refresh")
    async def refresh_external_access_policy(request: Request) -> JSONResponse:
        err = _require_admin_token(request)
        if err is not None:
            return err
        try:
            raw_body = await request.body()
            body = await request.json() if raw_body else {}
        except Exception:
            body = {}
        if isinstance(body, dict) and isinstance(body.get("overrides"), dict):
            rt.external_access.update_overrides(body["overrides"])
        else:
            rt.external_access.invalidate()
            await rt.external_access.get_overrides_or_none(force_refresh=True)
        return JSONResponse(
            status_code=200,
            content={
                "ok": True,
                "loaded": rt.external_access.has_loaded,
                "overrides": rt.external_access.get_cached_overrides(),
            },
        )

    @app.get("/admin/drain")
    async def get_drain(request: Request) -> JSONResponse:
        err = _require_admin_token(request)
        if err is not None:
            return err
        return JSONResponse(
            status_code=200,
            content={"ok": True, "draining": rt.draining, "in_flight": rt.in_flight},
        )

    @app.post("/admin/drain")
    async def set_drain(request: Request) -> JSONResponse:
        err = _require_admin_token(request)
        if err is not None:
            return err
        body = await request.json()
        rt.draining = bool(body.get("drain", True))
        return JSONResponse(
            status_code=200,
            content={"ok": True, "draining": rt.draining, "in_flight": rt.in_flight},
        )

    @app.post("/admin/{connector_id}/acquire-lock")
    async def acquire_connector_lock(connector_id: str, request: Request) -> JSONResponse:
        err = _require_admin_token(request)
        if err is not None:
            return err
        entry = rt.registry.lock_handoff_handlers.get(connector_id)
        if entry is None:
            return JSONResponse(
                status_code=404,
                content={
                    "ok": False,
                    "status": "not_found",
                    "error_code": "lock_handoff_not_registered",
                    "error": f"No lock handoff handler registered for connector '{connector_id}'.",
                },
            )
        req_cap, acquire_fn = entry
        if req_cap is not None and req_cap not in rt.current_capabilities():
            return JSONResponse(
                status_code=403,
                content={
                    "ok": False,
                    "status": "capability_disabled",
                    "error_code": "capability_disabled",
                    "error": f"Capability '{req_cap.value}' is disabled.",
                },
            )
        try:
            raw_body = await request.body()
            body = await request.json() if raw_body else {}
        except Exception:
            body = {}
        if not isinstance(body, dict):
            return JSONResponse(
                status_code=400,
                content={"ok": False, "status": "bad_request", "error": "JSON object required"},
            )
        try:
            if inspect.iscoroutinefunction(acquire_fn):
                result = await acquire_fn(body)
            else:
                result = await asyncio.to_thread(acquire_fn, body)
                if inspect.isawaitable(result):
                    result = await result
        except Exception as exc:
            return JSONResponse(
                status_code=409,
                content={
                    "ok": False,
                    "status": "lock_acquire_failed",
                    "error_code": "lock_acquire_failed",
                    "error": str(exc) or type(exc).__name__,
                },
            )
        if isinstance(result, tuple) and len(result) == 2:
            status_code, payload = result
            return JSONResponse(status_code=int(status_code), content=dict(payload))
        if isinstance(result, dict):
            code = int(result.pop("http_status", 200))
            return JSONResponse(status_code=code, content=result)
        return JSONResponse(status_code=200, content={"ok": True, "connector_id": connector_id})

    async def _dispatch_prepare_handoff(
        connector_id: str,
        method: str,
        request: Request,
    ) -> JSONResponse:
        err = _require_admin_token(request)
        if err is not None:
            return err
        entry = rt.registry.lock_prepare_handoff_handlers.get(connector_id)
        if entry is None:
            return JSONResponse(
                status_code=404,
                content={
                    "ok": False,
                    "status": "not_found",
                    "error_code": "prepare_handoff_not_registered",
                    "error": f"No prepare-handoff handler registered for connector '{connector_id}'.",
                },
            )
        req_cap, prepare_fn = entry
        if req_cap is not None and req_cap not in rt.current_capabilities():
            return JSONResponse(
                status_code=403,
                content={
                    "ok": False,
                    "status": "capability_disabled",
                    "error_code": "capability_disabled",
                    "error": f"Capability '{req_cap.value}' is disabled.",
                },
            )
        body: dict[str, Any] = {}
        if method == "POST":
            try:
                raw_body = await request.body()
                parsed_body = await request.json() if raw_body else {}
            except Exception:
                return JSONResponse(
                    status_code=400,
                    content={"ok": False, "status": "bad_request", "error": "Invalid JSON"},
                )
            if not isinstance(parsed_body, dict):
                return JSONResponse(
                    status_code=400,
                    content={"ok": False, "status": "bad_request", "error": "JSON object required"},
                )
            body = parsed_body
        else:
            body = dict(request.query_params)
        try:
            sig = inspect.signature(prepare_fn)
            params_list = list(sig.parameters.values())
            accepts_method_kw = "method" in sig.parameters
            positional_count = sum(
                1
                for p in params_list
                if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
            )
            if accepts_method_kw:
                call_args: tuple[Any, ...] = (body,) if positional_count >= 1 and params_list[0].name != "method" else ()
                call_kwargs: dict[str, Any] = {"method": method}
                if positional_count == 0 and "body" in sig.parameters:
                    call_kwargs["body"] = body
                elif params_list and params_list[0].name == "method":
                    call_args = ()
                    if "body" in sig.parameters:
                        call_kwargs["body"] = body
            elif positional_count >= 2:
                call_args = (method, body)
                call_kwargs = {}
            elif positional_count == 1:
                call_args = (body,)
                call_kwargs = {}
            else:
                call_args = ()
                call_kwargs = {}
            if inspect.iscoroutinefunction(prepare_fn):
                result = await prepare_fn(*call_args, **call_kwargs)
            else:
                result = await asyncio.to_thread(prepare_fn, *call_args, **call_kwargs)
                if inspect.isawaitable(result):
                    result = await result
        except Exception as exc:
            return JSONResponse(
                status_code=503,
                content={
                    "ok": False,
                    "handoff_ready": False,
                    "status": "prepare_handoff_failed",
                    "error_code": "prepare_handoff_failed",
                    "error": str(exc) or type(exc).__name__,
                },
            )
        if isinstance(result, tuple) and len(result) == 2:
            status_code, payload = result
            return JSONResponse(status_code=int(status_code), content=dict(payload))
        if isinstance(result, dict):
            res_copy = dict(result)
            code = int(res_copy.pop("http_status", 200))
            return JSONResponse(status_code=code, content=res_copy)
        return JSONResponse(status_code=200, content={"ok": True, "connector_id": connector_id})

    @app.get("/admin/{connector_id}/prepare-handoff")
    async def get_connector_prepare_handoff(connector_id: str, request: Request) -> JSONResponse:
        return await _dispatch_prepare_handoff(connector_id, "GET", request)

    @app.post("/admin/{connector_id}/prepare-handoff")
    async def post_connector_prepare_handoff(connector_id: str, request: Request) -> JSONResponse:
        return await _dispatch_prepare_handoff(connector_id, "POST", request)

    @app.get("/admin/wiki/pause-writes")
    async def get_wiki_pause_writes(request: Request) -> JSONResponse:
        err = _require_admin_token(request)
        if err is not None:
            return err
        return JSONResponse(status_code=200, content=rt.wiki_pause_status())

    @app.post("/admin/wiki/pause-writes")
    async def set_wiki_pause_writes(request: Request) -> JSONResponse:
        err = _require_admin_token(request)
        if err is not None:
            return err
        body = await request.json()
        if not isinstance(body, dict):
            return JSONResponse(
                status_code=400,
                content={"ok": False, "status": "bad_request", "error": "JSON object required"},
            )
        want_paused = bool(body.get("paused", True))
        req_owner = str(body.get("owner") or "").strip() or None
        raw_lease_id = body.get("lease_id")
        req_lease_id: int | None = None
        if raw_lease_id is not None and str(raw_lease_id).strip() != "":
            try:
                req_lease_id = int(raw_lease_id)
            except (TypeError, ValueError):
                return JSONResponse(
                    status_code=400,
                    content={"ok": False, "status": "bad_request", "error": "lease_id must be an integer"},
                )
        currently_paused = rt.is_wiki_writes_paused()

        if want_paused:
            # Explicit lease renewal (`lease_id` supplied): only succeeds if that exact lease never expired
            if req_lease_id is not None:
                if (
                    not currently_paused
                    or rt.wiki_pause_lease_id != req_lease_id
                    or (rt.wiki_pause_owner is not None and req_owner != rt.wiki_pause_owner)
                ):
                    return JSONResponse(
                        status_code=409,
                        content={
                            "ok": False,
                            "status": "lease_expired",
                            "error_code": "wiki_pause_lease_expired",
                            "error": f"Wiki pause lease {req_lease_id} is no longer active (expired or superseded).",
                            "paused": currently_paused,
                            "owner": rt.wiki_pause_owner if currently_paused else None,
                            "lease_id": rt.wiki_pause_lease_id if currently_paused else None,
                            "requested_lease_id": req_lease_id,
                            "expired": True,
                            "in_flight": rt.wiki_writes_in_flight,
                        },
                    )
                raw_ttl = body.get("ttl_s", DEFAULT_WIKI_PAUSE_TTL_S)
                try:
                    ttl_s = float(raw_ttl)
                except (TypeError, ValueError):
                    return JSONResponse(
                        status_code=400,
                        content={"ok": False, "status": "bad_request", "error": "ttl_s must be a number"},
                    )
                ttl_s = max(MIN_WIKI_PAUSE_TTL_S, min(MAX_WIKI_PAUSE_TTL_S, ttl_s))
                rt.wiki_pause_expires_at = time.monotonic() + ttl_s
                resp = rt.wiki_pause_status()
                resp["ttl_s"] = ttl_s
                resp["expired"] = False
                return JSONResponse(status_code=200, content=resp)

            if currently_paused and rt.wiki_pause_owner is not None and req_owner != rt.wiki_pause_owner:
                return JSONResponse(
                    status_code=409,
                    content={
                        "ok": False,
                        "status": "pause_conflict",
                        "error_code": "wiki_pause_held_by_other",
                        "error": f"Wiki writes are already paused by owner '{rt.wiki_pause_owner}'.",
                        "paused": True,
                        "owner": rt.wiki_pause_owner,
                        "lease_id": rt.wiki_pause_lease_id,
                        "in_flight": rt.wiki_writes_in_flight,
                    },
                )
            raw_ttl = body.get("ttl_s", DEFAULT_WIKI_PAUSE_TTL_S)
            try:
                ttl_s = float(raw_ttl)
            except (TypeError, ValueError):
                return JSONResponse(
                    status_code=400,
                    content={"ok": False, "status": "bad_request", "error": "ttl_s must be a number"},
                )
            ttl_s = max(MIN_WIKI_PAUSE_TTL_S, min(MAX_WIKI_PAUSE_TTL_S, ttl_s))
            if not currently_paused:
                rt._next_wiki_pause_lease_id += 1
                rt.wiki_pause_lease_id = rt._next_wiki_pause_lease_id
            rt.wiki_writes_paused = True
            rt.wiki_pause_owner = req_owner
            rt.wiki_pause_expires_at = time.monotonic() + ttl_s
            resp = rt.wiki_pause_status()
            resp["ttl_s"] = ttl_s
            resp["expired"] = False
            return JSONResponse(status_code=200, content=resp)

        # Resume requested: only the active owner may clear an owned pause lease
        if currently_paused and rt.wiki_pause_owner is not None and req_owner != rt.wiki_pause_owner:
            return JSONResponse(
                status_code=409,
                content={
                    "ok": False,
                    "status": "pause_owner_mismatch",
                    "error_code": "wiki_pause_owner_mismatch",
                    "error": f"Only pause owner '{rt.wiki_pause_owner}' may resume Wiki writes.",
                    "paused": True,
                    "owner": rt.wiki_pause_owner,
                    "lease_id": rt.wiki_pause_lease_id,
                    "in_flight": rt.wiki_writes_in_flight,
                },
            )
        if req_lease_id is not None:
            if not currently_paused:
                resp = rt.wiki_pause_status()
                resp["lease_id"] = req_lease_id
                resp["expired"] = True
                resp["continuous"] = False
                return JSONResponse(status_code=200, content=resp)
            if rt.wiki_pause_lease_id != req_lease_id:
                return JSONResponse(
                    status_code=409,
                    content={
                        "ok": False,
                        "status": "lease_mismatch",
                        "error_code": "wiki_pause_lease_expired",
                        "error": f"Active lease {rt.wiki_pause_lease_id} does not match requested lease {req_lease_id}.",
                        "paused": True,
                        "owner": rt.wiki_pause_owner,
                        "lease_id": rt.wiki_pause_lease_id,
                        "requested_lease_id": req_lease_id,
                        "expired": True,
                        "continuous": False,
                        "in_flight": rt.wiki_writes_in_flight,
                    },
                )
        cleared_lease_id = rt.wiki_pause_lease_id or req_lease_id
        rt.wiki_writes_paused = False
        rt.wiki_pause_owner = None
        rt.wiki_pause_expires_at = None
        rt.wiki_pause_lease_id = 0
        resp = rt.wiki_pause_status()
        resp["lease_id"] = cleared_lease_id
        resp["expired"] = False
        resp["continuous"] = True
        return JSONResponse(status_code=200, content=resp)

    def _list_connector_tools(
        connector: Any,
        active_caps: frozenset[CapabilityId],
        *,
        is_internal: bool = True,
        external_overrides: Mapping[str, bool] | None = None,
    ) -> list[dict[str, Any]]:
        try:
            sig = inspect.signature(connector.list_tools)
            kwargs: dict[str, Any] = {}
            if "active_caps" in sig.parameters:
                kwargs["active_caps"] = active_caps
            if "is_internal" in sig.parameters:
                kwargs["is_internal"] = is_internal
            if "external_overrides" in sig.parameters:
                kwargs["external_overrides"] = {} if is_internal else external_overrides
            return connector.list_tools(**kwargs)
        except (TypeError, ValueError):
            pass
        return connector.list_tools()

    @app.post("/mcp/{connector_id}")
    async def mcp_endpoint(connector_id: str, request: Request) -> JSONResponse:
        auth_err = _require_mcp_token(request)
        if auth_err is not None:
            return auth_err
        cutover_state = rt.current_cutover_state()
        if cutover_state is ConnectorCutoverState.CUTOVER_MODE_CONFLICT:
            return JSONResponse(
                status_code=503,
                content={
                    "ok": False,
                    "status": "cutover_mode_conflict",
                    "error_code": "cutover_mode_conflict",
                    "error": "Connector cutover control keys are in conflict; refusing MCP request.",
                },
            )
        # Atomic drain check + in-flight admission BEFORE any `await` so `/admin/drain`
        # never observes `in_flight == 0` while a request is mid-body read.
        if rt.draining:
            return JSONResponse(
                status_code=503,
                content={"ok": False, "status": "draining", "error_code": "service_draining"},
            )
        rt.in_flight += 1
        try:
            active_caps = rt.current_capabilities()
            if not is_research_host_connector_enabled_by_cutover(
                connector_id,
                profile=rt.config.profile,
                environ=rt._effective_env(),
            ):
                return JSONResponse(
                    status_code=403,
                    content={
                        "ok": False,
                        "status": "capability_disabled",
                        "error_code": "cutover_route_disabled",
                        "error": f"Connector '{connector_id}' is not enabled in cutover state '{cutover_state.value}'.",
                    },
                )
            connector_key = str(connector_id or "").strip().lower()
            connector = rt.registry.connectors.get(connector_key)
            if connector is None:
                return JSONResponse(
                    status_code=403,
                    content={
                        "ok": False,
                        "status": "capability_disabled",
                        "error_code": "capability_disabled",
                        "error": f"Connector '{connector_id}' is not enabled on this research host.",
                    },
                )
            if not rt._connector_enabled(connector_key, active_caps):
                return JSONResponse(
                    status_code=403,
                    content={
                        "ok": False,
                        "status": "capability_disabled",
                        "error_code": "capability_disabled",
                        "error": f"Capability for connector '{connector_id}' is disabled.",
                    },
                )

            try:
                rpc = await request.json()
            except Exception:
                return JSONResponse(status_code=400, content=jsonrpc_error(None, -32700, "Parse error"))
            if not isinstance(rpc, dict):
                return JSONResponse(status_code=400, content=jsonrpc_error(None, -32600, "Invalid Request"))

            req_id = rpc.get("id")
            method = str(rpc.get("method") or "")
            params = rpc.get("params") if isinstance(rpc.get("params"), dict) else {}
            caller = resolve_caller_identity(request, admin_secrets=rt._caller_admin_secrets())

            if method == "initialize":
                if connector_key == "federated" and hasattr(connector, "initialize_result"):
                    ext_overrides = (
                        {}
                        if caller.is_internal_or_admin
                        else await rt.external_access.get_overrides_or_none()
                    )
                    init_payload = connector.initialize_result(
                        __version__,
                        active_caps=active_caps,
                        is_internal=caller.is_internal_or_admin,
                        external_overrides=ext_overrides,
                    )
                else:
                    init_payload = make_initialize_result(connector.server_name, __version__)
                return JSONResponse(
                    status_code=200,
                    content=jsonrpc_result(req_id, init_payload),
                )
            if method == "notifications/initialized":
                return JSONResponse(status_code=200, content=jsonrpc_result(req_id, {}))
            if method == "tools/list":
                if connector_key == "federated":
                    ext_overrides = (
                        {}
                        if caller.is_internal_or_admin
                        else await rt.external_access.get_overrides_or_none()
                    )
                    tools_out = _list_connector_tools(
                        connector,
                        active_caps,
                        is_internal=caller.is_internal_or_admin,
                        external_overrides=ext_overrides,
                    )
                    return JSONResponse(
                        status_code=200,
                        content=jsonrpc_result(req_id, {"tools": tools_out}),
                    )
                if not caller.is_internal_or_admin and not await rt.is_source_external_readable(
                    connector_key, connector=connector
                ):
                    return JSONResponse(
                        status_code=200,
                        content=jsonrpc_result(req_id, {"tools": []}),
                    )
                return JSONResponse(
                    status_code=200,
                    content=jsonrpc_result(
                        req_id,
                        {"tools": _list_connector_tools(connector, active_caps)},
                    ),
                )
            if method == "tools/call":
                tool_name = str(params.get("name") or "")
                arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
                fwd_headers: dict[str, str] = {}
                for hdr in (
                    "x-dalton-caller-token",
                    "x-dalton-caller-scope",
                    "x-dalton-request-timeout-ms",
                ):
                    val = request.headers.get(hdr, "").strip()
                    if val:
                        fwd_headers[hdr] = val
                is_probe = request.headers.get("x-dalton-ops-controlled-probe", "").strip() == "1"
                status_code, content = await rt.dispatch_connector_tool_call(
                    connector_id,
                    tool_name=tool_name,
                    arguments=arguments,
                    req_id=req_id,
                    caller=caller,
                    caller_headers=fwd_headers,
                    is_probe=is_probe,
                    check_cutover_and_drain=False,
                )
                return JSONResponse(status_code=status_code, content=content)
            return JSONResponse(
                status_code=200,
                content=jsonrpc_error(req_id, -32601, f"Method not found: {method}"),
            )
        finally:
            rt.in_flight = max(0, rt.in_flight - 1)

    @app.post("/ingest/{target_name}")
    async def ingest_endpoint(target_name: str, request: Request) -> JSONResponse:
        auth_err = _require_admin_token(request)
        if auth_err is not None:
            return auth_err
        if rt.current_cutover_state() is ConnectorCutoverState.CUTOVER_MODE_CONFLICT:
            return JSONResponse(
                status_code=503,
                content={
                    "ok": False,
                    "status": "cutover_mode_conflict",
                    "error_code": "cutover_mode_conflict",
                    "error": "Connector cutover control keys are in conflict; refusing ingest request.",
                },
            )
        if rt.draining:
            return JSONResponse(
                status_code=503,
                content={"ok": False, "status": "draining", "error_code": "service_draining"},
            )
        is_wiki_write = target_name == "wiki"
        if is_wiki_write and rt.is_wiki_writes_paused():
            return JSONResponse(
                status_code=503,
                content={
                    "ok": False,
                    "status": "writes_paused",
                    "error_code": "wiki_writes_paused",
                    "error": "Wiki writes are paused for consistent backup; retry shortly.",
                },
            )
        rt.in_flight += 1
        if is_wiki_write:
            rt.wiki_writes_in_flight += 1
        try:
            entry = rt.registry.ingest_handlers.get(target_name)
            if entry is None:
                return JSONResponse(
                    status_code=403,
                    content={
                        "ok": False,
                        "status": "capability_disabled",
                        "error_code": "capability_disabled",
                        "error": f"Ingest handler '{target_name}' is not enabled on this host.",
                    },
                )
            cap_id, handler = entry
            if cap_id not in rt.current_capabilities():
                return JSONResponse(
                    status_code=403,
                    content={
                        "ok": False,
                        "status": "capability_disabled",
                        "error_code": "capability_disabled",
                        "error": f"Capability '{cap_id.value}' is disabled.",
                    },
                )
            try:
                body = await request.json()
            except Exception:
                return JSONResponse(status_code=400, content={"ok": False, "status": "bad_request", "error": "Invalid JSON"})
            if not isinstance(body, dict):
                return JSONResponse(status_code=400, content={"ok": False, "status": "bad_request", "error": "JSON object required"})
            is_probe = request.headers.get("x-dalton-ops-controlled-probe", "").strip() == "1"
            try:
                status_code, payload = await handler(body)
            except Exception:
                rt.record_ingest_metric(target_name, ok=False, is_5xx=True, is_probe=is_probe)
                raise
            is_ok = status_code < 400 and (
                bool(payload.get("ok", True)) if isinstance(payload, dict) else True
            )
            rt.record_ingest_metric(
                target_name,
                ok=is_ok,
                is_5xx=(status_code >= 500),
                is_probe=is_probe,
            )
            return JSONResponse(status_code=status_code, content=payload)
        finally:
            if is_wiki_write:
                rt.wiki_writes_in_flight = max(0, rt.wiki_writes_in_flight - 1)
            rt.in_flight = max(0, rt.in_flight - 1)

    @app.api_route("/internal/{subpath:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
    async def internal_route_endpoint(subpath: str, request: Request) -> JSONResponse:
        auth_err = _require_admin_token(request)
        if auth_err is not None:
            return auth_err
        cutover_state = rt.current_cutover_state()
        if cutover_state is ConnectorCutoverState.CUTOVER_MODE_CONFLICT:
            return JSONResponse(
                status_code=503,
                content={
                    "ok": False,
                    "status": "cutover_mode_conflict",
                    "error_code": "cutover_mode_conflict",
                    "error": "Connector cutover control keys are in conflict; refusing internal route request.",
                },
            )
        if rt.draining:
            return JSONResponse(
                status_code=503,
                content={"ok": False, "status": "draining", "error_code": "service_draining"},
            )
        norm_method = request.method.upper()
        norm_subpath = str(subpath or "").strip().lstrip("/")
        if not is_research_host_internal_route_enabled_by_cutover(
            norm_subpath,
            profile=rt.config.profile,
            environ=rt._effective_env(),
        ):
            return JSONResponse(
                status_code=403,
                content={
                    "ok": False,
                    "status": "capability_disabled",
                    "error_code": "cutover_route_disabled",
                    "error": f"Internal route '/internal/{norm_subpath}' is not enabled in cutover state '{cutover_state.value}'.",
                },
            )
        entry = rt.registry.internal_routes.get((norm_method, norm_subpath))
        if entry is None:
            any_method_match = any(sp == norm_subpath for (_m, sp) in rt.registry.internal_routes)
            if any_method_match:
                return JSONResponse(
                    status_code=405,
                    content={"ok": False, "status": "method_not_allowed", "error": "Method Not Allowed"},
                )
            return JSONResponse(
                status_code=404,
                content={
                    "ok": False,
                    "status": "not_found",
                    "error_code": "internal_route_not_found",
                    "error": f"Internal route '/internal/{norm_subpath}' is not registered.",
                },
            )
        req_cap, handler = entry
        if req_cap is not None and req_cap not in rt.current_capabilities():
            return JSONResponse(
                status_code=403,
                content={
                    "ok": False,
                    "status": "capability_disabled",
                    "error_code": "capability_disabled",
                    "error": f"Capability '{req_cap.value}' is disabled.",
                },
            )
        rt.in_flight += 1
        try:
            body: dict[str, Any] = {}
            max_body_bytes = getattr(handler, "max_body_bytes", None)
            strict_json_parse = bool(getattr(handler, "strict_json_parse", False))
            allow_empty_body = bool(getattr(handler, "allow_empty_body", False))
            raw_timeout = getattr(handler, "body_read_timeout_s", None)
            body_timeout_s: float | None = (
                float(raw_timeout)
                if isinstance(raw_timeout, (int, float))
                and not isinstance(raw_timeout, bool)
                and float(raw_timeout) > 0
                else None
            )
            use_bounded_read = (
                (isinstance(max_body_bytes, int) and not isinstance(max_body_bytes, bool) and max_body_bytes > 0)
                or body_timeout_s is not None
                or strict_json_parse
            )
            if norm_method in ("POST", "PUT", "PATCH"):
                if use_bounded_read:
                    raw_body, body_err = await _read_request_body_bounded(
                        request,
                        max_body_bytes=max_body_bytes,
                        timeout_s=body_timeout_s,
                    )
                    if body_err is not None:
                        return body_err
                    assert raw_body is not None
                    if strict_json_parse:
                        if not raw_body.strip():
                            if not allow_empty_body:
                                return JSONResponse(
                                    status_code=400,
                                    content={"ok": False, "error": "Parse error"},
                                )
                        else:
                            try:
                                parsed_body = json.loads(raw_body.decode("utf-8"))
                                if not isinstance(parsed_body, dict):
                                    raise ValueError("Expected JSON object")
                            except Exception:
                                return JSONResponse(
                                    status_code=400,
                                    content={"ok": False, "error": "Parse error"},
                                )
                            body = parsed_body
                    elif raw_body:
                        try:
                            parsed_body = json.loads(raw_body.decode("utf-8"))
                        except Exception:
                            return JSONResponse(
                                status_code=400,
                                content={"ok": False, "status": "bad_request", "error": "Invalid JSON"},
                            )
                        if not isinstance(parsed_body, dict):
                            return JSONResponse(
                                status_code=400,
                                content={"ok": False, "status": "bad_request", "error": "JSON object required"},
                            )
                        body = parsed_body
                else:
                    raw_body = await request.body()
                    if raw_body:
                        try:
                            parsed_body = await request.json()
                        except Exception:
                            return JSONResponse(
                                status_code=400,
                                content={"ok": False, "status": "bad_request", "error": "Invalid JSON"},
                            )
                        if not isinstance(parsed_body, dict):
                            return JSONResponse(
                                status_code=400,
                                content={"ok": False, "status": "bad_request", "error": "JSON object required"},
                            )
                        body = parsed_body
            else:
                body = dict(request.query_params)
            sig = inspect.signature(handler)
            positional_count = sum(
                1
                for p in sig.parameters.values()
                if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
            )
            call_args: tuple[Any, ...] = (body,) if positional_count >= 1 else ()
            caller = resolve_caller_identity(request, admin_secrets=rt._caller_admin_secrets())
            fwd_headers: dict[str, str] = {}
            for hdr in (
                "x-dalton-caller-token",
                "x-dalton-caller-scope",
                "x-dalton-request-timeout-ms",
            ):
                val = request.headers.get(hdr, "").strip()
                if val:
                    fwd_headers[hdr] = val
            ctx_tok = CURRENT_CALLER_HEADERS.set(fwd_headers)
            id_tok = CURRENT_CALLER_IDENTITY.set(caller)
            try:
                if inspect.iscoroutinefunction(handler):
                    result = await handler(*call_args)
                else:
                    result = await asyncio.to_thread(handler, *call_args)
                    if inspect.isawaitable(result):
                        result = await result
            finally:
                CURRENT_CALLER_IDENTITY.reset(id_tok)
                CURRENT_CALLER_HEADERS.reset(ctx_tok)
            if isinstance(result, tuple) and len(result) == 2:
                status_code, payload = result
                return JSONResponse(status_code=int(status_code), content=dict(payload))
            if isinstance(result, dict):
                res_copy = dict(result)
                code = int(res_copy.pop("http_status", 200))
                return JSONResponse(status_code=code, content=res_copy)
            return JSONResponse(status_code=200, content={"ok": True})
        finally:
            rt.in_flight = max(0, rt.in_flight - 1)

    return app
