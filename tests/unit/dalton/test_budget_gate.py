"""Unit tests for DALTON_BUDGET_GATE and DALTON_TIMEZONE dual-profile runtime behavior (§2.4)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, create_autospec

import pytest
from psycopg import AsyncConnection, AsyncCursor

from src.dalton import settings as dalton_settings
from src.dalton.budget import service as budget_service
from src.dalton.deployment_credentials import hooks as dc_hooks
from src.server.services.setup_settings import environment as setup_env


@pytest.fixture(autouse=True)
def _clean_budget_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "DALTON_BUDGET_GATE",
        "DALTON_TIMEZONE",
        "DALTON_PROFILE",
        "APP_ENV",
        "BYOK_ENCRYPTION_KEY",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(setup_env, "_at_start", None)
    dalton_settings.get_dalton_config.cache_clear()
    yield
    dalton_settings.get_dalton_config.cache_clear()


def test_budget_gate_boolean_one_toggle_and_export(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dalton_settings, "HOST_MODE", "oss")
    assert dalton_settings.is_budget_gate_enabled() is False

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
async def test_budget_day_follows_deployment_timezone_not_saved_row_timezone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_PROFILE", "core")
    monkeypatch.setenv("DALTON_TIMEZONE", "Europe/London")
    dalton_settings.get_dalton_config.cache_clear()

    fake_conn = object()
    orig_fetch = budget_service.fetch_budget_config
    monkeypatch.setattr(
        budget_service,
        "read_team_new_member_daily_cap",
        create_autospec(
            budget_service.read_team_new_member_daily_cap,
            side_effect=AsyncMock(return_value=None),
        ),
    )

    # 1. User without a personal budget row inherits deployment default DALTON_TIMEZONE
    monkeypatch.setattr(
        budget_service,
        "fetch_budget_config",
        create_autospec(orig_fetch, side_effect=AsyncMock(return_value=None)),
    )
    resolved_default = await budget_service.resolve_user_budget_config(fake_conn, "user-default")
    assert resolved_default["timezone"] == "Europe/London"

    # 2. A saved row's timezone column is ignored; the deployment timezone still applies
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
    assert resolved_personal["timezone"] == "Europe/London"


@pytest.mark.asyncio
async def test_member_without_row_uses_team_new_member_default_then_yaml(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton.budget import team_defaults

    fake_conn = object()
    monkeypatch.setattr(
        budget_service,
        "fetch_budget_config",
        create_autospec(
            budget_service.fetch_budget_config, side_effect=AsyncMock(return_value=None)
        ),
    )
    read_team = create_autospec(
        team_defaults.read_team_new_member_daily_cap,
        side_effect=AsyncMock(return_value=Decimal("40")),
    )
    monkeypatch.setattr(budget_service, "read_team_new_member_daily_cap", read_team)

    resolved = await budget_service.resolve_user_budget_config(fake_conn, "new-member")
    assert resolved["daily_cap_usd"] == Decimal("40")
    assert resolved["configured"] is True

    # Nothing saved for the team: the dalton.yaml default applies.
    read_team.side_effect = AsyncMock(return_value=None)
    resolved = await budget_service.resolve_user_budget_config(fake_conn, "new-member")
    yaml_default = dalton_settings.get_dalton_settings().budget.default_daily_cap_usd
    assert resolved["daily_cap_usd"] == Decimal(str(yaml_default))


def _fake_settings_conn(*, row_exists: bool, decrypt: Any = None) -> Any:
    """Connection whose existence check finds (or not) the saved row and whose decrypt
    query returns ``decrypt`` (or raises it when it is an exception)."""
    conn = create_autospec(AsyncConnection, instance=True)
    cur = create_autospec(AsyncCursor, instance=True)
    rows: list[Any] = []

    async def _execute(sql: str, params: Any = None, *args: Any, **kwargs: Any) -> None:
        if sql.startswith("SELECT 1"):
            rows.append((1,) if row_exists else None)
        elif isinstance(decrypt, Exception):
            raise decrypt
        else:
            rows.append((decrypt,))

    async def _fetchone() -> Any:
        return rows.pop(0)

    cur.execute.side_effect = _execute
    cur.fetchone.side_effect = _fetchone

    @asynccontextmanager
    async def _cm(*args: Any, **kwargs: Any):
        yield cur

    @asynccontextmanager
    async def _tx(*args: Any, **kwargs: Any):
        yield conn

    conn.cursor.side_effect = _cm
    conn.transaction.side_effect = _tx
    return conn


@pytest.mark.asyncio
async def test_team_new_member_default_no_row_unreadable_row_and_missing_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from psycopg.errors import ExternalRoutineInvocationException

    from src.dalton.budget import team_defaults

    read = team_defaults.read_team_new_member_daily_cap

    # No saved row: the dalton.yaml default applies (even without a key).
    assert await read(_fake_settings_conn(row_exists=False)) is None

    # A saved row but no encryption key: fail closed at $0.
    assert await read(_fake_settings_conn(row_exists=True, decrypt="40")) == Decimal("0")

    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "k" * 32)
    # Readable row.
    assert await read(_fake_settings_conn(row_exists=True, decrypt="40")) == Decimal("40")
    # Decryption failure or unparsable value: fail closed at $0.
    assert await read(
        _fake_settings_conn(
            row_exists=True, decrypt=ExternalRoutineInvocationException("bad key")
        )
    ) == Decimal("0")
    assert await read(_fake_settings_conn(row_exists=True, decrypt="abc")) == Decimal("0")
