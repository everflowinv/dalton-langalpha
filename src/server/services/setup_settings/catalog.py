"""Which names the setup step may hold, and how the app labels them."""

from __future__ import annotations

from collections.abc import Mapping  # DALTON-HOOK(deployment-credentials)
from dataclasses import dataclass
from functools import lru_cache
from typing import Any  # DALTON-HOOK(deployment-credentials)

from ptc_agent.config.core import KEYED_KINDS, DaytonaConfig, E2BConfig
from src.tools.web.manifest import CAPABILITY_SEARCH, get_web_providers

#: The saved sandbox choice, exported under the name config already reads.
PROVIDER_SETTING = "SANDBOX_PROVIDER"
#: Comma-joined install groups, which the local provider reads from the environment.
INSTALL_GROUPS_SETTING = "LOCAL_INSTALL_GROUPS"
#: Set once the user finishes the step. Never exported.
COMPLETED_SETTING = "SETUP_COMPLETED"

#: Key of each kind reached with an API key.
SANDBOX_KEYS = KEYED_KINDS
SANDBOX_NAMESPACES = {
    "daytona": DaytonaConfig.ENV_FIELDS["secret_namespace"],
    "e2b": E2BConfig.ENV_FIELDS["secret_namespace"],
}

FMP_KEY = "FMP_API_KEY"


@dataclass(frozen=True)
class KeySpec:
    name: str
    group: str
    provider: str


# DALTON-HOOK(deployment-credentials): cache only successful manifest loads so corrupt manifests never poison lru_cache
def _build_key_specs(web_providers: Mapping[str, Any]) -> tuple[KeySpec, ...]:
    web = tuple(
        KeySpec(
            name=spec.env_key,
            group="search" if spec.capability(CAPABILITY_SEARCH) else "fetch",
            provider=name,
        )
        for name, spec in web_providers.items()
        if spec.env_key
    )
    sandbox = tuple(
        KeySpec(name=key, group="sandbox", provider=kind)
        for kind, key in SANDBOX_KEYS.items()
    )
    base = (KeySpec(name=FMP_KEY, group="data", provider="fmp"), *web, *sandbox)
    # DALTON-HOOK(deployment-credentials): merge Dalton deployment credential KeySpecs before first snapshot
    from src.dalton.deployment_credentials.catalog import merge_dalton_key_specs

    return merge_dalton_key_specs(base)


@lru_cache(maxsize=1)
def _cached_key_specs() -> tuple[KeySpec, ...]:
    return _build_key_specs(get_web_providers())


def key_specs() -> tuple[KeySpec, ...]:
    """The keys the app may hold, in the order it lists them.

    Web providers come from their manifest, so a new one needs no change here.
    A key that only fetches is its own group, since the agent's search does not
    run on it.
    """
    try:
        return _cached_key_specs()
    except Exception:
        return _build_key_specs({})


key_specs.cache_clear = _cached_key_specs.cache_clear  # type: ignore[attr-defined]  # DALTON-HOOK(deployment-credentials)
key_specs.cache_info = _cached_key_specs.cache_info  # type: ignore[attr-defined]  # DALTON-HOOK(deployment-credentials)


def key_names() -> frozenset[str]:
    return frozenset(spec.name for spec in key_specs())
