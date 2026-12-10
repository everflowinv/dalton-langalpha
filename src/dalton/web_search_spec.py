"""Dalton web provider spec (`gemini_grounding`), kept free of runtime imports.

`src/tools/web/manifest.py` must stay pure data (no httpx/langchain/provider code),
so its hook imports this module rather than `src.dalton.web_search.gemini_grounding`.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator, Mapping
from types import MappingProxyType
from typing import Any

from src.dalton.profile import DeploymentProfile, is_core_profile, resolve_profile
from src.tools.web.manifest import (
    CAPABILITY_SEARCH,
    CapabilitySpec,
    LevelSpec,
    WebProviderSpec,
    get_capability,
    providers_with_capability,
)


def normalize_search_provider_name(provider: str | None) -> str:
    """Normalize a configured or requested search provider name by trimming whitespace."""
    if provider is None:
        return ""
    return str(provider).strip()


def _current_search_api() -> str:
    """Resolve the normalized active search_api from ``src.config.tool_settings``."""
    from src.config.tool_settings import get_search_api

    return normalize_search_provider_name(get_search_api())


def _build_gemini_grounding_spec() -> WebProviderSpec:
    return WebProviderSpec(
        name="gemini_grounding",
        display_name="Gemini Grounding",
        env_key="GEMINI_API_KEY",
        capabilities=MappingProxyType(
            {
                CAPABILITY_SEARCH: CapabilitySpec(
                    verb=CAPABILITY_SEARCH,
                    tracking_name="GeminiGroundingSearchTool",
                    min_tier=None,
                    default_level="standard",
                    levels=(
                        LevelSpec(
                            name="standard",
                            display_name="Standard",
                            native_params={},
                            min_tier=None,
                            credits=0.0,
                        ),
                    ),
                    max_batch_size=1,
                )
            }
        ),
    )


def _gemini_grounding_offered() -> bool:
    """Gemini Grounding is offered when ``search_api`` selects it; outside the core profile
    also when ``GEMINI_API_KEY`` is set, so members can still pick it when another engine
    is the deployment default."""
    if _current_search_api() == "gemini_grounding":
        return True
    return not is_core_profile() and bool(os.environ.get("GEMINI_API_KEY", "").strip())


def register_gemini_grounding_web_provider(
    providers: Mapping[str, WebProviderSpec],
) -> Mapping[str, WebProviderSpec]:
    """Return ``providers`` with ``gemini_grounding`` when it is offered."""
    if not _gemini_grounding_offered() or "gemini_grounding" in providers:
        return providers
    extended = dict(providers)
    extended["gemini_grounding"] = _build_gemini_grounding_spec()
    return MappingProxyType(extended)


def _gemini_grounding_builder(**kwargs: Any) -> Any:
    from src.dalton.web_search.gemini_grounding import build_web_search_tool

    return build_web_search_tool(**kwargs)


def _serper_builder(**kwargs: Any) -> Any:
    from src.dalton.web_search.serper_dated import build_web_search_tool

    return build_web_search_tool(**kwargs)


class _GeminiGroundingBuilderRegistry(Mapping[str, Callable[..., Any]]):
    """Expose ``gemini_grounding`` while it is offered (see ``_gemini_grounding_offered``)
    and route ``serper`` to the Dalton tool that accepts ``start_date``/``end_date``/``topic``."""

    def __init__(self, base: Mapping[str, Callable[..., Any]]) -> None:
        self._base = base

    def _active(self) -> dict[str, Callable[..., Any]]:
        active = dict(self._base)
        if "serper" in active:
            active["serper"] = _serper_builder
        if _gemini_grounding_offered():
            active["gemini_grounding"] = _gemini_grounding_builder
        return active

    def __getitem__(self, key: str) -> Callable[..., Any]:
        return self._active()[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._active())

    def __len__(self) -> int:
        return len(self._active())

    def __contains__(self, key: object) -> bool:
        return key in self._active()


def register_gemini_grounding_search_builder(
    builders: Mapping[str, Callable[..., Any]],
) -> Mapping[str, Callable[..., Any]]:
    """Wrap builders so ``gemini_grounding`` is registered while it is offered and
    ``serper`` builds the Dalton date-window tool."""
    return _GeminiGroundingBuilderRegistry(builders)


def _provider_has_credentials(
    spec: WebProviderSpec,
    *,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Return ``True`` when a provider needs no key or its configured ``env_key`` is set."""
    if not spec.env_key:
        return True
    env = os.environ if environ is None else environ
    return bool(env.get(spec.env_key, "").strip())


def resolve_registered_search_provider(
    provider: str | None,
    *,
    builders: Mapping[str, Callable[..., Any]] | None = None,
) -> tuple[str, CapabilitySpec | None]:
    """Normalize ``provider`` and check both runtime search registries.

    Shared by ``get_web_search_tool`` and admin status ``GET`` so provider name
    normalization and runtime registry availability always reach the same result.
    """
    name = normalize_search_provider_name(provider)
    if not name:
        return "", None
    if builders is None:
        from src.tools.web.search import _PROVIDER_BUILDERS

        builders = _PROVIDER_BUILDERS
    cap = get_capability(name, CAPABILITY_SEARCH)
    if cap is None or name not in builders:
        return name, None
    return name, cap


def resolve_available_search_provider(
    provider: str | None = None,
    *,
    builders: Mapping[str, Callable[..., Any]] | None = None,
    fallback_any: bool = True,
    environ: Mapping[str, str] | None = None,
) -> str | None:
    """Return the first search provider with a registered builder and available credentials.

    Checks ``provider`` (or the deployment default ``search_api``) first. When
    ``fallback_any`` is True and that provider has no credentials, scans the
    remaining manifest search providers in manifest order. Returns ``None`` if
    no search provider can currently run.
    """
    if builders is None:
        from src.tools.web.search import _PROVIDER_BUILDERS

        builders = _PROVIDER_BUILDERS

    search_providers = providers_with_capability(CAPABILITY_SEARCH)
    preferred = normalize_search_provider_name(
        provider if provider is not None else _current_search_api()
    )

    candidates: list[str] = []
    if preferred:
        candidates.append(preferred)
    if fallback_any:
        for name in search_providers:
            if name not in candidates:
                candidates.append(name)

    for name in candidates:
        resolved_name, cap = resolve_registered_search_provider(name, builders=builders)
        spec = search_providers.get(resolved_name) if cap is not None else None
        if spec is None:
            continue
        if _provider_has_credentials(spec, environ=environ):
            return resolved_name
    return None


def has_available_search_provider(
    provider: str | None = None,
    *,
    builders: Mapping[str, Callable[..., Any]] | None = None,
    fallback_any: bool = True,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Return ``True`` when a usable search provider is available for the current config."""
    return (
        resolve_available_search_provider(
            provider=provider,
            builders=builders,
            fallback_any=fallback_any,
            environ=environ,
        )
        is not None
    )


def resolve_web_search_provider_for_agent(
    provider: str | None = None,
    *,
    fallback_any: bool = True,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
) -> str | None:
    """Return the search provider an agent/subagent should register ``WebSearch`` with, or ``None``.

    - In ``everflow`` profile: preserves existing behavior verbatim (always
      registers ``WebSearch`` with normalized ``provider``).
    - In ``core`` profile: registers ``WebSearch`` only when a search provider
      actually has credentials available; returns ``None`` otherwise so
      ``WebSearch`` is omitted while ``WebFetch`` remains registered.
    """
    is_core = is_core_profile() if profile is None else (profile is DeploymentProfile.CORE)
    if not is_core:
        return normalize_search_provider_name(provider)
    return resolve_available_search_provider(
        provider=provider,
        fallback_any=fallback_any,
        environ=environ,
    )


def _runtime_search_api() -> str:
    """Return the active runtime ``search_api`` from ``setup.agent_config`` (or tool settings)."""
    from src.server.app import setup as server_setup

    cfg = getattr(server_setup, "agent_config", None)
    cfg_search_api = getattr(cfg, "search_api", None) if cfg is not None else None
    normalized_cfg = normalize_search_provider_name(cfg_search_api)
    if normalized_cfg:
        return normalized_cfg
    return _current_search_api() or "tavily"


def resolve_deployment_search_routing(
    *,
    profile: DeploymentProfile | None = None,
    environ: Mapping[str, str] | None = None,
    configured_search_api: str | None = None,
    runtime_search_api: str | None = None,
) -> dict[str, Any]:
    """Resolve the active runtime primary search provider and per-provider member selectability.

    Reads the worker's currently applied runtime configuration (``setup.agent_config.search_api``
    and ``os.environ`` unless explicitly overridden) and delegates directly to
    ``resolve_web_search_provider_for_agent`` and ``resolve_registered_search_provider``
    so admin UI status matches actual runtime tool construction and never synthesizes
    unregistered providers or anticipates unapplied DB drafts.
    """
    from src.tools.web.search import _PROVIDER_BUILDERS

    active_profile = resolve_profile() if profile is None else profile
    env = os.environ if environ is None else environ
    configured = (
        normalize_search_provider_name(
            configured_search_api if configured_search_api is not None else _current_search_api()
        )
        or "tavily"
    )
    active_search_api = (
        normalize_search_provider_name(
            runtime_search_api
            if runtime_search_api is not None
            else (
                configured_search_api
                if configured_search_api is not None
                else _runtime_search_api()
            )
        )
        or configured
    )

    search_providers = providers_with_capability(CAPABILITY_SEARCH)

    candidate_primary = (
        resolve_web_search_provider_for_agent(
            active_search_api,
            profile=active_profile,
            environ=env,
        )
        or None
    )
    resolved_primary, primary_cap = resolve_registered_search_provider(
        candidate_primary,
        builders=_PROVIDER_BUILDERS,
    )
    primary_spec = search_providers.get(resolved_primary) if primary_cap is not None else None
    primary_available = bool(
        primary_cap is not None
        and primary_spec is not None
        and _provider_has_credentials(primary_spec, environ=env)
    )
    primary = resolved_primary if primary_available else None
    primary_display_name = (
        primary_spec.display_name
        if (primary_available and primary_spec is not None)
        else None
    )

    providers_view: dict[str, dict[str, Any]] = {}
    for name, spec in search_providers.items():
        _, cap = resolve_registered_search_provider(name, builders=_PROVIDER_BUILDERS)
        has_creds = _provider_has_credentials(spec, environ=env)
        selectable = bool(cap is not None and has_creds)
        is_primary = bool(primary == name and selectable)
        status = "primary" if is_primary else ("selectable" if selectable else "standby")
        providers_view[name] = {
            "display_name": spec.display_name,
            "primary": is_primary,
            "selectable": selectable,
            "status": status,
        }

    return {
        "configured_search_api": configured,
        "primary_provider": primary,
        "primary_display_name": primary_display_name,
        "providers": providers_view,
    }


def resolve_subagent_search_pair(
    *,
    config_provider: str | None,
    config_depth: str,
    subagent_provider: str | None,
    subagent_depth: str | None,
) -> tuple[str, str] | None:
    """Return ``(provider, depth)`` when a subagent needs its own ``WebSearch`` tool, else ``None``.

    Compares the subagent's resolved provider/depth against the parent agent's
    already-resolved ``(main_provider, config_depth)`` so a core fallback to a
    secondary provider does not construct a duplicate ``WebSearch`` instance.
    Returns ``None`` when no search provider is available.
    """
    main_provider = resolve_web_search_provider_for_agent(config_provider)
    effective_provider = resolve_web_search_provider_for_agent(
        subagent_provider if subagent_provider is not None else config_provider,
        fallback_any=subagent_provider is None,
    )
    if effective_provider is None:
        return None
    effective_depth = subagent_depth or config_depth
    if main_provider is not None and (effective_provider, effective_depth) == (
        main_provider,
        config_depth,
    ):
        return None
    return (effective_provider, effective_depth)


INSIGHT_RESEARCH_PROMPT_NO_WEB_SEARCH = (
    "You research financial markets for a market brief. Use WebFetch to read a "
    "page in full, and the market-data and SEC tools for prices, company data "
    "and filings. Report only what your sources support."
)


def insight_research_prompt(
    search_api: str | None,
    *,
    default_prompt: str,
) -> str:
    """Return ``default_prompt`` when ``WebSearch`` is bound, else the WebSearch-free prompt."""
    if resolve_web_search_provider_for_agent(search_api) is not None:
        return default_prompt
    return INSIGHT_RESEARCH_PROMPT_NO_WEB_SEARCH


def adapt_insight_user_prompt(
    prompt: str,
    *,
    search_api: str | None,
) -> str:
    """Adjust the market-insight user instruction when ``WebSearch`` is unavailable in core mode.

    In Everflow mode (or core mode with a search key), returns ``prompt`` verbatim.
    """
    if resolve_web_search_provider_for_agent(search_api) is not None:
        return prompt
    return (
        prompt
        + "\n\nNote: WebSearch is not configured in this deployment. Rely on the "
        "market-data, SEC filings, and WebFetch tools to report supported price "
        "movements, filings, and developments without assuming web search results."
    )
