"""Unit tests for the three-tier user identity (`src/dalton/access_tiers.py`).

All test doubles use `unittest.mock.create_autospec` and make no real network calls.
"""

from __future__ import annotations

from unittest.mock import create_autospec

import pytest

import src.dalton.settings as settings_mod
from src.config import settings as app_settings
from src.dalton.access_tiers import get_user_tier

PM_USER_ID = "11111111-1111-4111-8111-111111111111"
INTERNAL_USER_ID = "22222222-2222-4222-8222-222222222222"
EXTERNAL_USER_ID = "33333333-3333-4333-8333-333333333333"


@pytest.fixture(autouse=True)
def _roster(monkeypatch: pytest.MonkeyPatch):
    settings_mod.get_dalton_config.cache_clear()
    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")
    monkeypatch.setenv("DALTON_PM_USER_IDS", PM_USER_ID)
    monkeypatch.setenv(
        "DALTON_ALLOWED_EMAILS", "internal@example.com,pm@example.com"
    )
    yield
    settings_mod.get_dalton_config.cache_clear()


@pytest.mark.asyncio
async def test_admin_tier_from_pm_list_without_user_row(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.unit.dalton.conftest import wire_db_roster_doubles

    wire_db_roster_doubles(monkeypatch, roles_by_id={PM_USER_ID: "admin"})
    assert await get_user_tier(PM_USER_ID) == "admin"


@pytest.mark.asyncio
async def test_internal_tier_for_allowed_email(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.unit.dalton.conftest import wire_db_roster_doubles

    wire_db_roster_doubles(
        monkeypatch,
        users_by_id={INTERNAL_USER_ID: {"user_id": INTERNAL_USER_ID, "email": "Internal@Example.com"}},
        roles_by_id={INTERNAL_USER_ID: "internal"},
    )
    assert await get_user_tier(INTERNAL_USER_ID) == "internal"


@pytest.mark.asyncio
async def test_external_tier_for_everyone_else(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.unit.dalton.conftest import wire_db_roster_doubles

    wire_db_roster_doubles(
        monkeypatch,
        users_by_id={EXTERNAL_USER_ID: {"user_id": EXTERNAL_USER_ID, "email": "alice01@team.dalton.local"}},
        roles_by_id={},
    )
    assert await get_user_tier(EXTERNAL_USER_ID) == "external"
    assert await get_user_tier("") == "external"
    assert await get_user_tier(None) == "external"


@pytest.mark.asyncio
async def test_lookup_failure_fails_closed_to_external(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.dalton.auth import roles as roles_mod
    from tests.unit.dalton.conftest import _ROSTER_ORIGINALS

    monkeypatch.setattr(
        roles_mod,
        "get_user_role",
        create_autospec(_ROSTER_ORIGINALS["get_user_role"], side_effect=RuntimeError("db down")),
    )
    assert await get_user_tier(EXTERNAL_USER_ID) == "external"


@pytest.mark.asyncio
async def test_admin_roster_failure_falls_through_not_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    """A raising DB role lookup must fail closed to external (never grant admin)."""
    from src.dalton.auth import roles as roles_mod
    from tests.unit.dalton.conftest import _ROSTER_ORIGINALS

    monkeypatch.setattr(
        roles_mod,
        "get_user_role",
        create_autospec(_ROSTER_ORIGINALS["get_user_role"], side_effect=RuntimeError("roster read failed")),
    )
    assert await get_user_tier(PM_USER_ID) == "external"


@pytest.mark.asyncio
async def test_allowed_emails_failure_fails_closed_to_external(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.dalton.auth import roles as roles_mod
    from tests.unit.dalton.conftest import _ROSTER_ORIGINALS

    monkeypatch.setattr(
        roles_mod,
        "get_user_role",
        create_autospec(_ROSTER_ORIGINALS["get_user_role"], side_effect=RuntimeError("db read failed")),
    )
    assert await get_user_tier(INTERNAL_USER_ID) == "external"
