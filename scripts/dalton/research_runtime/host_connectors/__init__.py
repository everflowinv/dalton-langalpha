"""Everflow host-side commercial connector bundle (excluded from Standalone Core release).

Loaded by `dalton-research-host` when `DALTON_RESEARCH_HOST_EXTRA_MODULES=host_connectors`
with `DALTON_RESEARCH_HOST_EXTRA_PYTHONPATH=<repo>/scripts/dalton/research_runtime`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, MutableMapping
import os
from pathlib import Path
from typing import Any

from src.dalton.capabilities import (
    CapabilityId,
    ConnectorCutoverState,
    effective_capabilities,
    is_research_host_connector_enabled_by_cutover,
    is_research_host_internal_route_enabled_by_cutover,
    resolve_connector_cutover_state,
)
from src.dalton.config_env import parse_and_resolve_dotenv
from src.dalton.research_host.connector_registry import ConnectorRegistry

from .ai_finance_internal import AiFinanceInternalRoutes
from .alphaengine import AlphaEngineConnector, DEFAULT_ALPHAENGINE_UPSTREAM_URL
from .bbg import BbgConnector
from .bridge_alphaengine_proxy import (
    ALPHAENGINE_ALLOWED_PARAMS,
    LegacyBridgeAlphaEngineProxy,
    read_alphaengine_usage_today,
)
from .cnhk import CnHkConnector
from .community import CommunityConnector
from .estimates import EstimatesConnector
from .guidepoint import (
    GuidepointConnector,
    GuidepointTokenManager,
    resolve_guidepoint_tokens_file,
)
from .library_connectors import (
    FundaAiConnector,
    MarketDigestPartitionStore,
    SalesNotesConnector,
    TmtbConnector,
)
from .market_digest_internal import MarketDigestInternalRoutes
from .market_regime import MarketRegimeConnector
from .office import OfficeConnector
from .wiki_images import make_wiki_image_post_ingest_hook

# Declared connector classes for source-access discovery (single source of truth).
CONNECTOR_CLASSES: tuple[type[Any], ...] = (
    OfficeConnector,
    AlphaEngineConnector,
    GuidepointConnector,
    SalesNotesConnector,
    TmtbConnector,
    FundaAiConnector,
    CnHkConnector,
    EstimatesConnector,
    BbgConnector,
    MarketRegimeConnector,
    CommunityConnector,
)

FEDERATED_ALIASES: dict[str, tuple[str, ...]] = {
    "sales_mail": ("sales-notes", "tmtb"),
}


def get_legacy_bridge_access_module() -> Any:
    """Return the Everflow legacy-bridge external-access policy & sanitizer module."""
    from . import legacy_bridge_access

    return legacy_bridge_access

# Credential/runtime keys that `research-host.env` is allowed to populate when this
# Everflow commercial connector bundle is configured.
EXTRA_HOST_ENV_KEYS: frozenset[str] = frozenset(
    {
        "DALTON_BRIDGE_ADMIN_TOKEN",
        "DALTON_BRIDGE_ENV_FILE",
        "DALTON_LEGACY_BRIDGE_MCP_URL",
        "DALTON_BRIDGE_TOKEN",
        "FIRECRAWL_API_KEY",
        "DALTON_BRIDGE_USAGE_FILE",
        "DALTON_BRIDGE_CACHE_DIR",
        "DALTON_ALPHAENGINE_CACHE_DB",
        "DALTON_ALPHAENGINE_USAGE_FILE",
        "DALTON_ALPHAENGINE_QUERY_LOG_DIR",
        "DALTON_ALPHAENGINE_MCP_URL",
        "DALTON_ALPHAENGINE_OWNERSHIP_FILE",
        "GUIDEPOINT_CLIENT_ID",
        "GUIDEPOINT_CLIENT_SECRET",
        "GUIDEPOINT_TOKENS_FILE",
        "DALTON_GUIDEPOINT_TOKENS_FILE",
        "DALTON_GUIDEPOINT_OWNERSHIP_FILE",
        "DALTON_TMEET_BIN",
        "DALTON_GWS_BIN",
        "DALTON_GCAL_CALENDAR_ID",
        "DALTON_GCAL_BACKEND",
        "DALTON_BACKEND_INTERNAL_URL",
        "DALTON_XREACH_BIN",
        "DALTON_XUEQIU_SCRIPT",
        "DALTON_EMPLOYEE_PYTHON",
        "DALTON_EMPLOYEE_CLI_SCRIPT",
        "DALTON_LAST30DAYS_ENGINE_DIR",
        "DALTON_LAST30DAYS_PYTHON",
        "DALTON_LAST30DAYS_CLI_SCRIPT",
        "DALTON_SENTIMENT_SIGNALS_JSON",
        "DALTON_INDEX_CROWDING_JSON",
        "DALTON_CN_LEVERAGE_STATUS_JSON",
        "DALTON_CN_LEVERAGE_UNWIND_CSV",
        "DALTON_BBG_CSV_PATH",
        "DALTON_MARKET_DIGEST_STATE_ROOT",
        "DALTON_MARKET_DIGEST_PREPARE_CONFIG",
        "DALTON_MARKET_DIGEST_OUTPUT_CONFIG",
        "DALTON_AI_FINANCE_CONFIG",
        "DALTON_AI_FINANCE_OWNER_USER_ID",
        "DALTON_AI_FINANCE_FIRST_REPORT_DATE",
        "DALTON_BRIDGE_SUBPROCESS_PROXY",
        "MARKET_DIGEST_SHADOW_SCAN_TIMEOUT_SECONDS",
    }
)

AUTOMATION_HOST_ENV_KEYS: frozenset[str] = frozenset(
    {
        "DALTON_MARKET_DIGEST_STATE_ROOT",
        "DALTON_MARKET_DIGEST_PREPARE_CONFIG",
        "DALTON_MARKET_DIGEST_OUTPUT_CONFIG",
        "DALTON_AI_FINANCE_CONFIG",
        "DALTON_AI_FINANCE_OWNER_USER_ID",
        "DALTON_AI_FINANCE_FIRST_REPORT_DATE",
        "DALTON_BRIDGE_SUBPROCESS_PROXY",
        "DALTON_BACKEND_INTERNAL_URL",
        "DALTON_BRIDGE_ADMIN_TOKEN",
        "MARKET_DIGEST_SHADOW_SCAN_TIMEOUT_SECONDS",
    }
)

_HOST_ENV_DIR_KEYS: frozenset[str] = frozenset(
    {
        "DALTON_RESEARCH_HOME",
        "DALTON_RESEARCH_CODE",
    }
)


def apply_host_env_overrides(
    target_env: MutableMapping[str, str],
    host_env_file: Path | str,
) -> None:
    """Write automation runtime keys from ``research-host.env`` into ``target_env`` (process env).

    Host-file values take precedence over empty or inherited values in shared ``.env`` / process env;
    keys absent from the host file are left untouched; ``DALTON_RESEARCH_HOME`` and
    ``DALTON_RESEARCH_CODE`` are normalized to absolute paths before writing.
    """
    host_path = Path(host_env_file).expanduser()
    if not host_path.is_file():
        return
    parsed = parse_and_resolve_dotenv(
        host_path.resolve(),
        base_env=target_env,
        override=True,
    )
    for key in AUTOMATION_HOST_ENV_KEYS:
        if key in parsed:
            target_env[key] = parsed[key]
    for dir_key in _HOST_ENV_DIR_KEYS:
        if dir_key in parsed:
            raw_dir = str(parsed[dir_key] or "").strip()
            if raw_dir:
                target_env[dir_key] = str(Path(raw_dir).expanduser().resolve())


def resolve_default_data_root(_environ: Mapping[str, str] | None = None) -> str:
    """Default Everflow research data root when DALTON_RESEARCH_HOME is not explicitly set."""
    return str(Path.home() / "Library" / "Application Support" / "Everflow" / "research")


def _resolve_bridge_usage_file(cfg_env: Mapping[str, str], config: Any) -> Path | None:
    """Resolve `bridge-usage.json` (5-field daily usage JSON) aligned with `researchdata_bridge.py`."""
    raw_bridge_usage = str(cfg_env.get("DALTON_BRIDGE_USAGE_FILE") or "").strip()
    if raw_bridge_usage:
        return Path(raw_bridge_usage).expanduser().resolve()
    # Backwards compat for Batch 3b tests passing a .json path in DALTON_ALPHAENGINE_USAGE_FILE
    raw_ae_usage = str(cfg_env.get("DALTON_ALPHAENGINE_USAGE_FILE") or "").strip()
    if raw_ae_usage and raw_ae_usage.lower().endswith(".json"):
        return Path(raw_ae_usage).expanduser().resolve()
    cfg_usage = getattr(config, "usage_file", None)
    if cfg_usage is not None:
        return Path(cfg_usage).expanduser().resolve()
    return None


def register(
    registry: ConnectorRegistry,
    config: Any,
    *,
    active_caps: frozenset[CapabilityId] | None = None,
) -> None:
    """Register enabled Everflow commercial connectors (Batch 3b + Batch 4).

    Checks each connector's capability BEFORE initializing managers or acquiring exclusive locks
    so disabled connectors never register routes, never probe health, and never acquire locks.
    """
    data_root = Path(config.data_root)
    code_root = getattr(config, "code_root", None)
    cfg_env = getattr(config, "environ", None) or os.environ
    bridge_admin_token = str(cfg_env.get("DALTON_BRIDGE_ADMIN_TOKEN") or "").strip()
    if bridge_admin_token:
        registry.register_caller_admin_secret(bridge_admin_token)
    cfg_profile = getattr(config, "profile", None)
    try:
        cutover_state = resolve_connector_cutover_state(profile=cfg_profile, environ=cfg_env)
    except Exception:
        cutover_state = ConnectorCutoverState.CUTOVER_MODE_CONFLICT
    if cutover_state is ConnectorCutoverState.CUTOVER_MODE_CONFLICT:
        # Fail-closed: refuse to register any old or new commercial connectors under conflicting cutover keys.
        return

    caps = (
        effective_capabilities(
            profile=cfg_profile,
            environ=cfg_env,
            research_host_configured=True,
        )
        if active_caps is None
        else frozenset(active_caps)
    )

    # 1. Guidepoint (ownership-aware startup: acquires lock ONLY when target_owner == research_host_8951)
    if CapabilityId.GUIDEPOINT in caps:
        gp_token_file = resolve_guidepoint_tokens_file(data_root=data_root, environ=cfg_env)
        gp_ownership_raw = str(cfg_env.get("DALTON_GUIDEPOINT_OWNERSHIP_FILE") or "").strip() or None
        gp_manager = GuidepointTokenManager(
            gp_token_file,
            client_id=str(cfg_env.get("GUIDEPOINT_CLIENT_ID") or os.environ.get("GUIDEPOINT_CLIENT_ID", "")),
            client_secret=str(cfg_env.get("GUIDEPOINT_CLIENT_SECRET") or os.environ.get("GUIDEPOINT_CLIENT_SECRET", "")),
            ownership_file=gp_ownership_raw,
        )
        gp_manager.initialize_from_ownership(timeout_s=2.0)
        gp_conn = GuidepointConnector(gp_manager)
        registry.register_connector(gp_conn)
        registry.register_health_probe("guidepoint", gp_manager.health)
        registry.register_lock_handoff(
            "guidepoint",
            gp_manager.acquire_lock_for_handoff,
            capability=CapabilityId.GUIDEPOINT,
        )
        registry.register_shutdown_hook(gp_manager.release_owner_lock)

        async def _gp_search_leg(
            query: str, start: str | None, end: str | None, limit: int, params: dict[str, Any], caller_key: str
        ) -> dict[str, Any]:
            return await gp_conn.call_tool(
                "search_library",
                {"query": query, "start": start, "end": end, "limit": min(limit, 30), "params": params},
                active_caps=frozenset({CapabilityId.GUIDEPOINT}),
                caller_key=caller_key,
            )

        registry.register_federated_source(
            "guidepoint",
            CapabilityId.GUIDEPOINT,
            search_fn=_gp_search_leg,
            allowed_params=frozenset({"size", "keywords", "recency_bias", "start_date", "end_date"}),
            top_level_block=True,
            fuse_local=False,
            provenance_identity="expert",
            external_readable=True,
        )

    # 2. AlphaEngine (Batch 4 ownership-aware `/mcp/alphaengine` + adaptive `/mcp/federated` leg)
    # In `b3b_steady`, keep ONLY the standby health probe + original legacy federated proxy;
    # mount `/mcp/alphaengine` and lock handoff routes ONLY when Batch 4 cutover is active.
    if CapabilityId.ALPHAENGINE in caps:
        usage_file = _resolve_bridge_usage_file(cfg_env, config)
        legacy_bridge_mcp_url = str(cfg_env.get("DALTON_LEGACY_BRIDGE_MCP_URL") or "").strip()
        legacy_bridge_token = str(cfg_env.get("DALTON_BRIDGE_TOKEN") or "").strip()
        ae_upstream_url = str(
            cfg_env.get("DALTON_ALPHAENGINE_MCP_URL") or DEFAULT_ALPHAENGINE_UPSTREAM_URL
        ).strip()
        ae_ownership_raw = (
            str(cfg_env.get("DALTON_ALPHAENGINE_OWNERSHIP_FILE") or "").strip()
            or str(cfg_env.get("DALTON_HOST_OWNERSHIP_FILE") or "").strip()
            or None
        )
        ae_conn = AlphaEngineConnector(
            usage_file=usage_file,
            ownership_file=ae_ownership_raw,
            upstream_url=ae_upstream_url,
            code_root=code_root,
            environ=cfg_env,
        )
        b4_ae_enabled = is_research_host_connector_enabled_by_cutover(
            "alphaengine", profile=cfg_profile, environ=cfg_env
        )
        legacy_proxy = (
            LegacyBridgeAlphaEngineProxy(
                bridge_mcp_url=legacy_bridge_mcp_url,
                bridge_token=legacy_bridge_token,
            )
            if legacy_bridge_mcp_url
            else None
        )
        if b4_ae_enabled:
            ae_conn.initialize_from_ownership(timeout_s=2.0)
            registry.register_connector(ae_conn)
            registry.register_health_probe("alphaengine", ae_conn.health)
            registry.register_lock_handoff(
                "alphaengine",
                ae_conn.handle_acquire_lock,
                capability=CapabilityId.ALPHAENGINE,
            )
            registry.register_lock_prepare_handoff(
                "alphaengine",
                CapabilityId.ALPHAENGINE,
                ae_conn.handle_prepare_handoff,
            )
            registry.register_shutdown_hook(ae_conn.shutdown)

            async def _ae_federated_leg(
                query: str,
                start: str | None,
                end: str | None,
                limit: int,
                params: dict[str, Any],
                caller_key: str,
            ) -> dict[str, Any]:
                if ae_conn.lock_held and not ae_conn.standby:
                    return await ae_conn.call_tool(
                        "search_library",
                        {"query": query, "start": start, "end": end, "limit": min(max(1, int(limit)), 50), "params": params},
                        active_caps=frozenset({CapabilityId.ALPHAENGINE}),
                        caller_key=caller_key,
                    )
                if legacy_proxy is not None:
                    return await legacy_proxy.search(query, start, end, limit, params, caller_key)
                return {
                    "ok": False,
                    "status": "standby",
                    "error_code": "lock_not_acquired",
                    "reason": "AlphaEngine connector is in standby and no legacy bridge proxy URL is configured",
                    "results": [],
                    "count": 0,
                }

            if ae_conn.lock_held or legacy_proxy is not None:
                registry.register_federated_source(
                    "alphaengine",
                    CapabilityId.ALPHAENGINE,
                    search_fn=_ae_federated_leg,
                    allowed_params=ALPHAENGINE_ALLOWED_PARAMS,
                    top_level_block=True,
                    fuse_local=False,
                    provenance_identity="internal_note",
                    external_readable=True,
                )
        else:
            # b3b_steady: keep AlphaEngine strictly in standby (never acquire lock or open SQLite),
            # expose standby probe + JSON-only usage + legacy bridge federated proxy only.
            registry.register_health_probe("alphaengine", ae_conn.health)
            if legacy_proxy is not None:
                registry.register_federated_source(
                    "alphaengine",
                    CapabilityId.ALPHAENGINE,
                    search_fn=legacy_proxy.search,
                    allowed_params=ALPHAENGINE_ALLOWED_PARAMS,
                    top_level_block=True,
                    fuse_local=False,
                    provenance_identity="internal_note",
                    external_readable=True,
                )

        effective_usage_file = usage_file or ae_conn.usage_file
        registry.register_health_field(
            "alphaengine_usage",
            lambda _caps, uf=effective_usage_file: read_alphaengine_usage_today(uf),
            capability=CapabilityId.ALPHAENGINE,
        )
        registry.register_health_probe(
            "alphaengine_usage",
            lambda uf=effective_usage_file: read_alphaengine_usage_today(uf),
        )

    # 3. Sales Notes & TMTB (SQL-partitioned shared market-digest DB)
    if CapabilityId.SALES_NOTES in caps or CapabilityId.TMTB in caps:
        md_store = MarketDigestPartitionStore(data_root, code_root=code_root)
        registry.register_federated_alias("sales_mail", ("sales-notes", "tmtb"))
        if CapabilityId.SALES_NOTES in caps:
            sn_conn = SalesNotesConnector(md_store)
            registry.register_connector(sn_conn)
            registry.register_ingest("sales-notes", CapabilityId.SALES_NOTES, md_store.ingest_sales_note)

            async def _sn_search(query: str, start: str | None, end: str | None, limit: int, params: dict[str, Any], _c: str) -> dict[str, Any]:
                return await asyncio.to_thread(
                    md_store.query, "sales-notes", "search", query=query, start=start, end=end, limit=limit, params=params
                )

            async def _sn_list(query: str, start: str | None, end: str | None, limit: int, params: dict[str, Any], _c: str) -> dict[str, Any]:
                return await asyncio.to_thread(
                    md_store.query, "sales-notes", "list", query=query or None, start=start, end=end, limit=limit, params=params
                )

            async def _sn_read(document: str, params: dict[str, Any]) -> dict[str, Any]:
                return await asyncio.to_thread(md_store.read, "sales-notes", document, params)

            registry.register_federated_source(
                "sales-notes",
                CapabilityId.SALES_NOTES,
                search_fn=_sn_search,
                list_fn=_sn_list,
                allowed_params=frozenset({"sender", "layer", "search_mode", "media"}),
                prefixes=("mail", "digest"),
                top_level_block=False,
                fuse_local=True,
                provenance_identity="internal_note",
                external_readable=True,
            )
            registry.register_prefix_reader("mail", CapabilityId.SALES_NOTES, _sn_read, source_id="sales-notes")
            registry.register_prefix_reader("digest", CapabilityId.SALES_NOTES, _sn_read, source_id="sales-notes")

        if CapabilityId.TMTB in caps:
            tmtb_conn = TmtbConnector(md_store)
            registry.register_connector(tmtb_conn)

            async def _tmtb_search(query: str, start: str | None, end: str | None, limit: int, params: dict[str, Any], _c: str) -> dict[str, Any]:
                return await asyncio.to_thread(
                    md_store.query, "tmtb", "search", query=query, start=start, end=end, limit=limit, params=params
                )

            async def _tmtb_list(query: str, start: str | None, end: str | None, limit: int, params: dict[str, Any], _c: str) -> dict[str, Any]:
                return await asyncio.to_thread(
                    md_store.query, "tmtb", "list", query=query or None, start=start, end=end, limit=limit, params=params
                )

            async def _tmtb_read(document: str, params: dict[str, Any]) -> dict[str, Any]:
                return await asyncio.to_thread(md_store.read, "tmtb", document, params)

            registry.register_federated_source(
                "tmtb",
                CapabilityId.TMTB,
                search_fn=_tmtb_search,
                list_fn=_tmtb_list,
                allowed_params=frozenset({"sender", "search_mode", "media"}),
                prefixes=("tmtb",),
                top_level_block=False,
                fuse_local=True,
                provenance_identity="internal_note",
                external_readable=True,
            )
            registry.register_prefix_reader("tmtb", CapabilityId.TMTB, _tmtb_read, source_id="tmtb")

    # 4. FUNDA AI
    if CapabilityId.FUNDA_AI in caps:
        funda_conn = FundaAiConnector(data_root)
        registry.register_connector(funda_conn)

        async def _funda_search(query: str, start: str | None, end: str | None, limit: int, params: dict[str, Any], _c: str) -> dict[str, Any]:
            return await asyncio.to_thread(
                funda_conn.query, "search", query=query, start=start, end=end, limit=limit, params=params
            )

        async def _funda_list(query: str, start: str | None, end: str | None, limit: int, params: dict[str, Any], _c: str) -> dict[str, Any]:
            return await asyncio.to_thread(
                funda_conn.query, "list", query=query or None, start=start, end=end, limit=limit, params=params
            )

        async def _funda_read(document: str, params: dict[str, Any]) -> dict[str, Any]:
            return await asyncio.to_thread(funda_conn.query, "read", document=document, params=params)

        registry.register_federated_source(
            "funda-ai",
            CapabilityId.FUNDA_AI,
            search_fn=_funda_search,
            list_fn=_funda_list,
            allowed_params=frozenset({"sender", "search_mode", "media"}),
            prefixes=("funda",),
            top_level_block=False,
            fuse_local=True,
            provenance_identity="internal_note",
            external_readable=True,
        )
        registry.register_prefix_reader("funda", CapabilityId.FUNDA_AI, _funda_read, source_id="funda-ai")

    # 5. Office (`tmeet` + `gcal` + `/internal/tracker-calendar/{runtime-info,legacy-gws}`)
    if CapabilityId.FUND_AUTOMATIONS in caps and is_research_host_connector_enabled_by_cutover(
        "office", profile=cfg_profile, environ=cfg_env
    ):
        office_conn = OfficeConnector(
            data_root=data_root,
            admin_token=str(getattr(config, "admin_token", "") or ""),
            environ=cfg_env,
        )
        registry.register_connector(office_conn)
        if is_research_host_internal_route_enabled_by_cutover(
            "tracker-calendar/runtime-info", profile=cfg_profile, environ=cfg_env
        ) and is_research_host_internal_route_enabled_by_cutover(
            "tracker-calendar/legacy-gws", profile=cfg_profile, environ=cfg_env
        ):
            office_conn.register_internal_routes(registry)

    # 5b. Market Digest (6 routes) & AI + Finance Daily (5 routes) internal admin endpoints.
    # Registered unconditionally so `internal_route_endpoint` enforces `CapabilityId.FUND_AUTOMATIONS`
    # at dispatch time (returning 403 when disabled).
    host_env_file = getattr(config, "host_env_file", None)
    MarketDigestInternalRoutes(
        host_env_file=host_env_file,
    ).register_internal_routes(registry)
    AiFinanceInternalRoutes(
        registry=registry,
        profile=cfg_profile,
        cutover_environ=cfg_env,
        admin_token=str(getattr(config, "admin_token", "") or ""),
        host_env_file=host_env_file,
    ).register_internal_routes(registry)

    # 6. Estimates (`/mcp/estimates`)
    if CapabilityId.ESTIMATES in caps and is_research_host_connector_enabled_by_cutover(
        "estimates", profile=cfg_profile, environ=cfg_env
    ):
        registry.register_connector(EstimatesConnector(code_root=code_root))

    # 7. CN/HK FinData (`/mcp/cnhk`)
    if CapabilityId.CN_HK in caps and is_research_host_connector_enabled_by_cutover(
        "cnhk", profile=cfg_profile, environ=cfg_env
    ):
        registry.register_connector(CnHkConnector(code_root=code_root))

    # 8. Market Regime (`/mcp/market-regime`)
    if CapabilityId.DATA_JOBS in caps and is_research_host_connector_enabled_by_cutover(
        "market-regime", profile=cfg_profile, environ=cfg_env
    ):
        registry.register_connector(MarketRegimeConnector(data_root=data_root, environ=cfg_env))

    # 9. Community (`/mcp/community`)
    if CapabilityId.COMMUNITY_SOURCES in caps and is_research_host_connector_enabled_by_cutover(
        "community", profile=cfg_profile, environ=cfg_env
    ):
        registry.register_connector(
            CommunityConnector(data_root=data_root, code_root=code_root, environ=cfg_env)
        )

    # 10. Bloomberg read-only terminal export CSV (`/mcp/bbg`)
    if CapabilityId.BBG in caps:
        registry.register_connector(BbgConnector(data_root=data_root))

    # 11. Wiki PDF/DOCX post-ingest image queue hook
    if CapabilityId.COMPANY_WIKI in caps:
        registry.register_wiki_post_ingest(
            make_wiki_image_post_ingest_hook(
                data_root=data_root,
                code_root=code_root,
                host_env_file=host_env_file,
            )
        )
