import logging
from importlib import import_module
from typing import Optional

from src.config.tool_settings import get_search_api
from src.dalton.web_search_spec import (  # DALTON-HOOK(web-search-gemini)
    has_available_search_provider as _dalton_has_available_search_provider,  # DALTON-HOOK(standalone-core)
    normalize_search_provider_name as _dalton_normalize_search_provider_name,  # DALTON-HOOK(web-search-gemini)
    register_gemini_grounding_search_builder,
    resolve_available_search_provider as _dalton_resolve_available_search_provider,  # DALTON-HOOK(standalone-core)
    resolve_registered_search_provider as _dalton_resolve_registered_search_provider,  # DALTON-HOOK(web-search-gemini)
)
from src.observability import TOOL_PROVIDER
from src.utils.tracking.tool_usage import create_logged_tool
from src.tools.web.manifest import (
    CAPABILITY_SEARCH,
    providers_with_capability,
)

logger = logging.getLogger(__name__)


def _lazy_builder(provider: str):
    """Deferred import so provider modules load only when selected."""

    def build(**kwargs):
        module = import_module(f"src.tools.web.providers.{provider}")
        return module.build_web_search_tool(**kwargs)

    return build


# Provider name -> tool builder. Adding a provider = one entry here, one
# provider module with build_web_search_tool, one manifest entry.
_PROVIDER_BUILDERS = register_gemini_grounding_search_builder(  # DALTON-HOOK(web-search-gemini)
    {
        name: _lazy_builder(name)
        for name in ("tavily", "serper", "bocha", "exa", "parallel", "deepseek")
    },
)


# DALTON-HOOK(standalone-core): query whether the active config has a usable search provider
def resolve_available_search_provider(
    provider: Optional[str] = None,
    *,
    fallback_any: bool = True,
) -> Optional[str]:
    """Return an available search provider name for the current config, or ``None``."""
    return _dalton_resolve_available_search_provider(
        provider=provider,
        builders=_PROVIDER_BUILDERS,
        fallback_any=fallback_any,
    )


def has_available_search_provider(
    provider: Optional[str] = None,
    *,
    fallback_any: bool = True,
) -> bool:
    """Return ``True`` when the current config has at least one usable search provider."""
    return _dalton_has_available_search_provider(
        provider=provider,
        builders=_PROVIDER_BUILDERS,
        fallback_any=fallback_any,
    )


def get_web_search_tool(
    max_search_results: int,
    time_range: Optional[str] = None,
    verbose: bool = True,
    provider: Optional[str] = None,
    depth: Optional[str] = None,
):
    """Get web search tool with verbosity and time range control.

    Args:
        max_search_results: Maximum number of results to return.
        time_range: Default time range filter (d/w/m/y or day/week/month/year).
            Used as fallback if LLM doesn't specify time_range in query.
            LLM can still override by specifying a different time_range.
        verbose: Control verbosity of search results.
            True (default): Include images in results.
            False: Exclude images (lightweight for planning).
        provider: Search engine override (per-user preference). Falls back to
            the deployment default (``search_api`` in agent_config.yaml) when
            unset or invalid.
        depth: Depth level name from the provider's manifest entry. Falls back
            to the provider's default_depth when unset or not offered.
    """
    default = _dalton_normalize_search_provider_name(get_search_api())  # DALTON-HOOK(web-search-gemini)
    engine = _dalton_normalize_search_provider_name(provider) or default  # DALTON-HOOK(web-search-gemini)
    # User overrides degrade gracefully — including a manifest entry with no
    # builder yet (e.g. a deployment-edited manifest ahead of the module).
    # A bad deployment default still fails fast below.
    if (  # DALTON-HOOK(web-search-gemini): share provider normalization and runtime registry check with admin GET
        engine != default
        and _dalton_resolve_registered_search_provider(
            engine, builders=_PROVIDER_BUILDERS
        )[1]
        is None
    ):
        logger.warning(
            "Unknown search provider %r; falling back to default %r", engine, default
        )
        engine = default

    engine, cap = _dalton_resolve_registered_search_provider(  # DALTON-HOOK(web-search-gemini)
        engine, builders=_PROVIDER_BUILDERS
    )
    if cap is None:
        raise ValueError(
            f"Unsupported search engine: {engine}. "
            f"Supported engines: "
            f"{sorted(set(providers_with_capability(CAPABILITY_SEARCH)) & set(_PROVIDER_BUILDERS))}"
        )

    depth_spec = cap.level(depth) or cap.default_level_spec
    if depth and depth_spec.name != depth:
        logger.debug(
            "Search depth %r not offered by provider %r; using default %r",
            depth, engine, depth_spec.name,
        )

    tool_fn = _PROVIDER_BUILDERS[engine](
        max_results=max_search_results,
        default_time_range=time_range,
        verbose=verbose,
        **depth_spec.native_params,
    )

    return create_logged_tool(
        tool_fn,
        name="WebSearch",
        tracking_name=cap.tracking_key(depth_spec),
        run_metadata={
            "search_engine": engine,
            "search_depth": depth_spec.name,
            TOOL_PROVIDER: engine,
        },
    )
