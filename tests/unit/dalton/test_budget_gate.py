"""Unit tests for DALTON_BUDGET_GATE and DALTON_TIMEZONE dual-profile runtime behavior (§2.4)."""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import AsyncMock, create_autospec

import pytest

from src.dalton import settings as dalton_settings
from src.dalton.budget import service as budget_service
from src.dalton.deployment_credentials import catalog as dc_catalog
from src.dalton.deployment_credentials import hooks as dc_hooks
from src.server.services.setup_settings import environment as setup_env


@pytest.fixture(autouse=True)
def _clean_budget_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("DALTON_BUDGET_GATE", "DALTON_TIMEZONE", "DALTON_PROFILE", "APP_ENV"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(setup_env, "_at_start", None)
    dalton_settings.get_dalton_config.cache_clear()
    yield
    dalton_settings.get_dalton_config.cache_clear()


def test_budget_gate_boolean_one_toggle_and_export(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dalton_settings, "HOST_MODE", "oss")
    assert dalton_settings.is_budget_gate_enabled() is False

    monkeypatch.setattr(dc_catalog, "DEFAULT_MAX_BATCH", 2)
    monkeypatch.setattr(setup_env, "_at_start", {})
    setup_env.export({"DALTON_BUDGET_GATE": "1"})
    assert dalton_settings.is_budget_gate_enabled() is True

    # Clearing DB value removes the gate immediately
    setup_env.export({})
    assert dalton_settings.is_budget_gate_enabled() is False


@pytest.mark.parametrize("profile", ["core", "everflow"])
def test_dalton_timezone_override_applies_to_both_profiles_and_clears_cache(
    monkeypatch: pytest.MonkeyPatch, profile: str
) -> None:
    monkeypatch.setenv("DALTON_PROFILE", profile)
    dalton_settings.get_dalton_config.cache_clear()

    base_cfg = dalton_settings.get_dalton_config()
    assert base_cfg.timezone

    monkeypatch.setenv("DALTON_TIMEZONE", "Europe/London")
    overridden = dalton_settings.get_dalton_config()
    assert overridden.timezone == "Europe/London"
    assert overridden.budget.timezone == "Europe/London"
    assert overridden.autonomy.timezone == "Europe/London"

    # Refresh hook clears Dalton config cache when DALTON_TIMEZONE changes
    cleared: list[bool] = []
    orig_clear = dalton_settings.get_dalton_config.cache_clear

    def _spy_clear() -> None:
        cleared.append(True)
        orig_clear()

    monkeypatch.setattr(
        dalton_settings.get_dalton_config,
        "cache_clear",
        create_autospec(orig_clear, side_effect=_spy_clear),
    )
    import asyncio

    asyncio.run(dc_hooks.on_deployment_settings_refreshed({"DALTON_TIMEZONE"}, {"DALTON_TIMEZONE": "Asia/Tokyo"}, 2))
    assert cleared == [True]


@pytest.mark.asyncio
async def test_personal_budget_timezone_takes_precedence_over_deployment_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_PROFILE", "core")
    monkeypatch.setenv("DALTON_TIMEZONE", "Europe/London")
    dalton_settings.get_dalton_config.cache_clear()

    fake_conn = object()
    orig_fetch = budget_service.fetch_budget_config

    # 1. User without a personal budget row inherits deployment default DALTON_TIMEZONE
    monkeypatch.setattr(
        budget_service,
        "fetch_budget_config",
        create_autospec(orig_fetch, side_effect=AsyncMock(return_value=None)),
    )
    resolved_default = await budget_service.resolve_user_budget_config(fake_conn, "user-default")
    assert resolved_default["timezone"] == "Europe/London"

    # 2. User with a saved personal budget row keeps their own timezone over DALTON_TIMEZONE
    personal_row = {
        "user_id": "user-personal",
        "daily_cap_usd": Decimal("25.00"),
        "default_task_cap_usd": None,
        "timezone": "America/New_York",
    }
    monkeypatch.setattr(
        budget_service,
        "fetch_budget_config",
        create_autospec(
            orig_fetch,
            side_effect=AsyncMock(return_value=personal_row),
        ),
    )
    resolved_personal = await budget_service.resolve_user_budget_config(fake_conn, "user-personal")
    assert resolved_personal["timezone"] == "America/New_York"
