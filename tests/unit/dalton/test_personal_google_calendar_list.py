"""GET /api/v1/dalton/integrations/google/calendar/calendars: read-only list of the
caller's own connected Google calendars, used by the settings card's sub-calendar picker."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import create_autospec

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from src.dalton.app import integrations_router as ir
from src.dalton.deployment_credentials.catalog import (
    GOOGLE_OAUTH_CLIENT_ID_KEY,
    GOOGLE_OAUTH_CLIENT_SECRET_KEY,
)
from src.dalton.deployment_credentials.snapshot import (
    build_snapshot,
    reset_active_snapshot_for_test,
    set_active_snapshot,
)
from src.dalton.integrations.constants import GOOGLE_SCOPE_CALENDAR_LIST_RO
from src.dalton.integrations.google_calendar import (
    GoogleCalendarAPIError,
    GoogleCalendarMCPClient,
)
from src.dalton.services.user_integrations_oauth import (
    FreshAccessToken,
    IntegrationNotConnectedError,
    ensure_fresh_access_token,
)

USER_ID = "user-cal-list"
URL = "/api/v1/dalton/integrations/google/calendar/calendars"


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch):
    set_active_snapshot(
        build_snapshot(
            revision=1,
            rows={
                GOOGLE_OAUTH_CLIENT_ID_KEY: "cid.apps.googleusercontent.com",
                GOOGLE_OAUTH_CLIENT_SECRET_KEY: "secret",
            },
        )
    )
    monkeypatch.setenv("DALTON_ENABLED", "1")
    monkeypatch.setenv("PUBLIC_APP_URL", "https://dalton.example.com")
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "unit-test-encryption-key-0123456789")
    monkeypatch.setenv("DALTON_AUTH_MODE", "oss")
    monkeypatch.setenv("DALTON_CAP_GOOGLE_CALENDAR", "1")
    yield
    reset_active_snapshot_for_test()


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(ir.router)

    async def _fake_session() -> ir.IntegrationSessionContext:
        return ir.IntegrationSessionContext(
            user_id=USER_ID, auth_mode="oss", session_id=None, user_email=None
        )

    app.dependency_overrides[ir.require_integration_web_session] = _fake_session
    return TestClient(app)


def _token() -> FreshAccessToken:
    return FreshAccessToken(
        access_token="tok",
        provider="google",
        service="calendar",
        oauth_client_id="cid.apps.googleusercontent.com",
        provider_account_id="sub-1",
        auth_epoch=1,
        token_generation=1,
        granted_scopes=GOOGLE_SCOPE_CALENDAR_LIST_RO,
        expires_at=datetime.now(UTC),
    )


def _patch(monkeypatch: pytest.MonkeyPatch, *, calendars=None, list_error=None, token_error=None):
    ensure = create_autospec(
        ensure_fresh_access_token,
        return_value=_token(),
        side_effect=token_error,
    )
    cli = create_autospec(GoogleCalendarMCPClient, instance=True)
    if list_error is not None:
        cli.list_calendars.side_effect = list_error
    else:
        cli.list_calendars.return_value = calendars or []
    monkeypatch.setattr(ir, "ensure_fresh_access_token", ensure)
    monkeypatch.setattr(ir, "get_google_calendar_client", lambda: cli)
    return ensure, cli


def test_lists_own_calendars_read_only(monkeypatch: pytest.MonkeyPatch) -> None:
    ensure, cli = _patch(
        monkeypatch,
        calendars=[
            {
                "provider": "google",
                "calendar_id": "me@example.test",
                "summary": "Me",
                "primary": True,
                "access_role": "owner",
            },
            {
                "provider": "google",
                "calendar_id": "abc@group.calendar.google.com",
                "summary": "Earnings",
                "primary": False,
            },
            {"provider": "google", "calendar_id": "", "summary": "broken", "primary": False},
        ],
    )
    resp = _client().get(URL)
    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "calendars": [
            {"calendar_id": "me@example.test", "summary": "Me", "primary": True},
            {
                "calendar_id": "abc@group.calendar.google.com",
                "summary": "Earnings",
                "primary": False,
            },
        ]
    }
    ensure.assert_awaited_once()
    args, kwargs = ensure.await_args
    assert args == (USER_ID, "google", "calendar")
    assert tuple(kwargs["required_scopes"]) == (GOOGLE_SCOPE_CALENDAR_LIST_RO,)
    cli.list_calendars.assert_awaited_once_with(access_token="tok")


def test_not_connected_returns_404(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch(monkeypatch, token_error=IntegrationNotConnectedError("No google/calendar connection found."))
    resp = _client().get(URL)
    assert resp.status_code == 404
    assert resp.json()["code"] == "integration_not_connected"


def test_google_api_error_returns_502(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch(monkeypatch, list_error=GoogleCalendarAPIError("boom", error_code="http_error"))
    resp = _client().get(URL)
    assert resp.status_code == 502
    assert resp.json()["code"] == "calendar_list_failed"


def test_capability_off_returns_404(monkeypatch: pytest.MonkeyPatch) -> None:
    ensure, _ = _patch(monkeypatch)
    monkeypatch.setenv("DALTON_CAP_GOOGLE_CALENDAR", "0")
    resp = _client().get(URL)
    assert resp.status_code == 404
    ensure.assert_not_awaited()
