"""Unit tests for ``has_available_search_provider`` and ``resolve_available_search_provider``."""

from __future__ import annotations

import pytest

from src.config.core import clear_config_cache
from src.tools.web.manifest import get_web_providers
from src.tools.web.search import (
    has_available_search_provider,
    resolve_available_search_provider,
)

_SEARCH_ENV_KEYS = (
    "TAVILY_API_KEY",
    "SERPER_API_KEY",
    "BOCHA_API_KEY",
    "EXA_API_KEY",
    "PARALLEL_API_KEY",
    "DEEPSEEK_API_KEY",
    "GEMINI_API_KEY",
)


def _clear_search_env(monkeypatch: pytest.MonkeyPatch, *, app_env: str = "core") -> None:
    for key in _SEARCH_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("APP_ENV", app_env)
    monkeypatch.delenv("DALTON_PROFILE", raising=False)
    clear_config_cache()
    get_web_providers.cache_clear()


def test_no_search_keys_reports_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_search_env(monkeypatch, app_env="core")
    assert resolve_available_search_provider() is None
    assert has_available_search_provider() is False


def test_configured_provider_key_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_search_env(monkeypatch, app_env="core")
    monkeypatch.setenv("TAVILY_API_KEY", "tvly-key")
    monkeypatch.setenv("SERPER_API_KEY", "serper-key")

    assert resolve_available_search_provider("tavily") == "tavily"
    assert has_available_search_provider("tavily") is True
    assert resolve_available_search_provider("serper") == "serper"


def test_fallback_to_any_available_search_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_search_env(monkeypatch, app_env="core")
    monkeypatch.setenv("SERPER_API_KEY", "serper-key")

    assert resolve_available_search_provider("tavily", fallback_any=True) == "serper"
    assert has_available_search_provider("tavily", fallback_any=True) is True
    assert resolve_available_search_provider("tavily", fallback_any=False) is None
    assert has_available_search_provider("tavily", fallback_any=False) is False


def test_gemini_grounding_availability_tracks_gemini_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_search_env(monkeypatch, app_env="dalton")
    assert resolve_available_search_provider("gemini_grounding", fallback_any=False) is None
    assert has_available_search_provider("gemini_grounding", fallback_any=False) is False

    monkeypatch.setenv("GEMINI_API_KEY", "gem-key")
    get_web_providers.cache_clear()
    assert (
        resolve_available_search_provider("gemini_grounding", fallback_any=False)
        == "gemini_grounding"
    )
    assert has_available_search_provider("gemini_grounding", fallback_any=False) is True


def test_gemini_grounding_is_a_member_choice_when_another_engine_is_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With Serper as the deployment default, a set GEMINI_API_KEY still offers
    Gemini Grounding; without the key it is not offered."""
    _clear_search_env(monkeypatch, app_env="dalton")
    monkeypatch.setenv("SERPER_API_KEY", "serper-key")
    get_web_providers.cache_clear()
    assert "gemini_grounding" not in get_web_providers()
    assert resolve_available_search_provider() == "serper"

    monkeypatch.setenv("GEMINI_API_KEY", "gem-key")
    get_web_providers.cache_clear()
    assert "gemini_grounding" in get_web_providers()
    assert resolve_available_search_provider() == "serper"
    assert (
        resolve_available_search_provider("gemini_grounding", fallback_any=False)
        == "gemini_grounding"
    )


def test_core_profile_offers_gemini_grounding_only_when_selected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In the core profile a set GEMINI_API_KEY alone does not register Gemini Grounding;
    it is registered when ``search_api`` selects it."""
    from src.tools.web.search import _PROVIDER_BUILDERS

    _clear_search_env(monkeypatch, app_env="core")
    monkeypatch.setenv("GEMINI_API_KEY", "gem-key")
    get_web_providers.cache_clear()
    assert "gemini_grounding" not in get_web_providers()
    assert "gemini_grounding" not in _PROVIDER_BUILDERS

    monkeypatch.setattr("src.config.tool_settings.get_search_api", lambda: "gemini_grounding")
    get_web_providers.cache_clear()
    assert "gemini_grounding" in get_web_providers()
    assert "gemini_grounding" in _PROVIDER_BUILDERS


@pytest.fixture(autouse=True)
def _drop_profile_config_caches_after_test():
    """These tests switch APP_ENV / DALTON_PROFILE and reload config; monkeypatch
    restores the env afterwards but not the config caches, so a later test in the
    same worker would read the Dalton or core overlay. Clear them on the way out."""
    yield
    from src.config.core import clear_config_cache as _clear_config_cache
    from src.dalton.settings import get_dalton_config as _get_dalton_config

    _clear_config_cache()
    _get_dalton_config.cache_clear()
