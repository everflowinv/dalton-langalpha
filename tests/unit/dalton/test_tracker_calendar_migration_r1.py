"""Unit tests for Earnings Tracker Calendar Migration (Rounds 1-4).

Covers:
1. Core profile explicit refusal even when ``FUND_AUTOMATIONS`` is forced on.
2. Explicit write-request & owner-eligibility gating across OAuth callback, pending
   confirmation, sibling sync, refresh, and execution gate — historical write scopes
   returned via ``include_granted_scopes=true`` or kept siblings never grant tracker
   write permission.
3. Narrowed disconnect behavior (Round 4 Item 1): owner disconnect records ONLY a pending
   manual-cleanup ledger flag (``tracker_reconcile_needed = True``), deletes ZERO remote
   calendar events and modifies ZERO workspace files; no auto-purge handler or
   ``reconcile_purged`` operation is registered or referenced by read-only paths, weekly
   scan, or dry-run.
4. Stage B1 ``prod-readonly-check``: strictly read-only, UTC-bounded EST/EDT window across
   DST, real MCP ``timeZone`` & key-field schema validation, direct page-2 ``pageToken``
   pagination, failing for manual verification when a full first batch lacks a cursor
   (no ``limit=11`` pass), ``--require-write`` sign-off, and standalone ``--legacy-only``
   rollback self-check independent of official MCP availability.
5. Stage B2 ``prod-write-roundtrip``: explicitly pins precheck connection identity,
   ``auth_epoch``, and target sub-calendar into ``execute_tracker_calendar_official_mcp``
   for ALL three samples (canonical + legacy ``"Scanned "`` + legacy ``"扫描日期："``),
   full paginated recovery + per-hit verification for all three samples, bounded create
   timeout retries, running-bridge restricted ``gws`` cross-channel readback, explicit
   404/410-only post-delete confirmation (rejecting ``cancelled`` or mismatched returned
   IDs), and non-zero exit with sanitized ``recovery_info``.
6. Skill ``richard_earnings.py`` ``self-test --expect-backend`` channel verification,
   ``dry-run``, and ``apply --dry-run`` (no write, no reconcile).
7. Owner-only atomic ``PATCH /api/v1/dalton/integrations/google/calendar`` preference
   update and executor concurrency / pinned-target guards.
8. ``docs/dalton/OPERATIONS.md`` manual Stage A drill, manual post-disconnect cleanup,
   independent ``legacy_gws`` rollback smoke, and safe token input.

All external/service test doubles use ``create_autospec``; tokens and secrets never appear
in output payloads.
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
import importlib.util
import json
from pathlib import Path
import sys
from typing import Any
from unittest.mock import create_autospec
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from src.dalton.app import integrations_router as ir
from src.dalton.app import tracker_calendar_router as tc_router
from src.dalton.database import user_integrations as integrations_db
from src.dalton.database.user_integrations import (
    IntegrationRow,
    IntegrationStatus,
    LocalPurgeStatus,
    OAuthStateRow,
    PendingConfirmationRow,
    PurgeLedgerRow,
    RemoteRevokeStatus,
    TriggerReason,
)
from src.dalton.deployment_credentials.catalog import (
    GOOGLE_OAUTH_CLIENT_ID_KEY,
    GOOGLE_OAUTH_CLIENT_SECRET_KEY,
)
from src.dalton.deployment_credentials.snapshot import (
    build_snapshot,
    reset_active_snapshot_for_test,
    set_active_snapshot,
)
from src.dalton.integrations import tracker_calendar as tc
from src.dalton.integrations.constants import (
    GOOGLE_CALENDAR_MIN_SCOPES,
    GOOGLE_SCOPE_CALENDAR_EVENTS,
    GOOGLE_SCOPE_CALENDAR_EVENTS_OWNED,
    GOOGLE_SCOPE_CALENDAR_EVENTS_RO,
    GOOGLE_SCOPE_CALENDAR_FULL,
    GOOGLE_SCOPE_CALENDAR_LIST_RO,
    GOOGLE_SCOPE_CALENDAR_READONLY,
)
from src.dalton.integrations.google_calendar import (
    GoogleCalendarAPIError,
    GoogleCalendarMCPClient,
)
from src.dalton.integrations.oauth_clients import (
    GoogleIdTokenClaims,
    GoogleOAuthClient,
    OAuthTokenResponse,
)
from src.dalton.services import integration_background as bg_svc
from src.dalton.services import integration_data_purge as data_purge_svc
from src.dalton.services import user_integrations_oauth as oauth_svc
from src.dalton.services.integration_revoke import RemoteRevoker
from src.dalton.services.user_integrations_oauth import FreshAccessToken, PersonalIntegrationError

REPO_ROOT = Path(__file__).resolve().parents[3]
OWNER_ID = "991a99ad-8ff2-4bd8-bf08-e5963a248798"
OTHER_USER_ID = "11111111-2222-3333-4444-555555555555"
TEST_OWNER_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
PROD_CALENDAR_ID = "prod-earnings-cal@group.calendar.google.com"
TEST_CALENDAR_ID = "test-earnings-cal@group.calendar.google.com"
CLIENT_ID = "123456-test.apps.googleusercontent.com"
CLIENT_SECRET = "g-secret-do-not-leak-999"
ACCESS_TOKEN = "ya29.secret-token-do-not-leak-888"
REFRESH_TOKEN = "1//secret-refresh-do-not-leak-777"
PROD_SYS_ID = "7777777777777777777"
TEST_SYS_ID = "8888888888888888888"
PROD_GOOGLE_SUB = "sub-prod-owner-1"
TEST_GOOGLE_SUB = "sub-test-owner-2"
AUTOMATION_ID = "aaaaaaaa-1111-2222-3333-444444444444"


def _load_probe_module() -> Any:
    path = REPO_ROOT / "scripts" / "dalton" / "ops" / "gws_migration_probe.py"
    name = "gws_migration_probe_r2_unit"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_earnings_skill_module() -> Any:
    path = (
        REPO_ROOT
        / "plugins"
        / "dalton"
        / "skills"
        / "dalton-richard-earnings"
        / "scripts"
        / "richard_earnings.py"
    )
    name = "richard_earnings_r2_unit"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _make_integration_row(
    *,
    user_id: str = OWNER_ID,
    provider: str = "google",
    service: str = "calendar",
    scopes: str = f"{GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS_RO}",
    calendar_id: str = PROD_CALENDAR_ID,
    provider_email: str = "owner@example.test",
    provider_account_id: str = PROD_GOOGLE_SUB,
    sub: str | None = None,
    auth_epoch: int = 1,
    status: IntegrationStatus = IntegrationStatus.CONNECTED,
    write_authorized: bool | None = None,
) -> IntegrationRow:
    now = datetime.now(UTC)
    eff_sub = sub if sub is not None else provider_account_id
    prefs: dict[str, Any] = {}
    if calendar_id:
        prefs["tracker_calendar_id"] = calendar_id
    if write_authorized is not None:
        prefs["tracker_calendar_write_authorized"] = write_authorized
    elif provider == "google" and service == "calendar" and tc.has_tracker_write_scope(scopes):
        prefs["tracker_calendar_write_authorized"] = True
    return IntegrationRow(
        user_id=user_id,
        provider=provider,
        service=service,
        oauth_client_id=CLIENT_ID,
        provider_account_id=eff_sub,
        provider_union_id=None,
        provider_email=provider_email,
        granted_scopes=scopes,
        auth_epoch=auth_epoch,
        authorized_at=now,
        token_generation=1,
        status=status,
        refresh_inflight_gen=None,
        refresh_started_at=None,
        expires_at=now + timedelta(hours=1),
        last_refresh_at=now,
        needs_reauth_at=None,
        last_error_code=None,
        reauth_notified_at=None,
        preferences=prefs,
        has_access_token=True,
        has_refresh_token=True,
        created_at=now,
        updated_at=now,
        access_token=ACCESS_TOKEN,
        refresh_token=REFRESH_TOKEN,
    )


def _install_google_creds(monkeypatch: pytest.MonkeyPatch) -> None:
    set_active_snapshot(
        build_snapshot(
            revision=1,
            rows={
                GOOGLE_OAUTH_CLIENT_ID_KEY: CLIENT_ID,
                GOOGLE_OAUTH_CLIENT_SECRET_KEY: CLIENT_SECRET,
            },
        )
    )
    monkeypatch.setenv("DALTON_ENABLED", "1")
    monkeypatch.setenv("PUBLIC_APP_URL", "https://dalton.everflowinv.com")
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "unit-test-encryption-key-0123456789")
    monkeypatch.setenv("DALTON_AUTH_MODE", "oss")
    monkeypatch.setenv("DALTON_CAP_GOOGLE_CALENDAR", "1")
    monkeypatch.setenv("DALTON_CAP_FUND_AUTOMATIONS", "1")
    monkeypatch.setenv("DALTON_TRACKER_CALENDAR_OWNER_ID", OWNER_ID)
    monkeypatch.setenv("DALTON_GCAL_CALENDAR_ID", PROD_CALENDAR_ID)
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.delenv("DALTON_PROFILE", raising=False)


def _make_integrations_app(user_id: str) -> FastAPI:
    app = FastAPI()
    app.include_router(ir.router)

    async def _fake_session() -> ir.IntegrationSessionContext:
        return ir.IntegrationSessionContext(
            user_id=user_id,
            auth_mode="oss",
            session_id=None,
            user_email=f"{user_id}@example.test",
        )

    app.dependency_overrides[ir.require_integration_web_session] = _fake_session
    return app


@pytest.fixture(autouse=True)
def _reset_creds_and_snapshots():
    reset_active_snapshot_for_test()
    yield
    reset_active_snapshot_for_test()


# ---------------------------------------------------------------------------
# 1. Item 7: the tracker calendar follows FUND_AUTOMATIONS only (no profile check)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_core_profile_refuses_tracker_write_without_fund_automations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_google_creds(monkeypatch)
    # Core profile: GOOGLE_CALENDAR on, FUND_AUTOMATIONS left at its core default (off).
    monkeypatch.setenv("DALTON_PROFILE", "core")
    monkeypatch.setenv("APP_ENV", "core")
    monkeypatch.setenv("DALTON_CAP_GOOGLE_CALENDAR", "1")
    monkeypatch.delenv("DALTON_CAP_FUND_AUTOMATIONS", raising=False)
    monkeypatch.setenv("DALTON_TRACKER_CALENDAR_OWNER_ID", OWNER_ID)

    # A core install that turns the capability on gets the tracker calendar too.
    monkeypatch.setenv("DALTON_CAP_FUND_AUTOMATIONS", "1")
    assert oauth_svc.is_tracker_calendar_owner(OWNER_ID) is True
    monkeypatch.delenv("DALTON_CAP_FUND_AUTOMATIONS", raising=False)

    # 1) Ownership helper refuses while the capability is off
    assert oauth_svc.is_tracker_calendar_owner(OWNER_ID) is False

    # 2) start_oauth_authorization refuses with 403 tracker_calendar_write_not_allowed
    with pytest.raises(PersonalIntegrationError) as exc_info:
        await oauth_svc.start_oauth_authorization(
            user_id=OWNER_ID,
            provider="google",
            service="calendar",
            auth_mode="local",
            allow_tracker_calendar_write=True,
            revoker=create_autospec(RemoteRevoker, instance=True),
        )
    assert exc_info.value.status_code == 403
    assert exc_info.value.code == "tracker_calendar_write_not_allowed"

    # 3) GET /integrations hides tracker_calendar_write_eligible and reports has_tracker_write_scope=False
    owner_write_row = _make_integration_row(
        user_id=OWNER_ID,
        scopes=f"{GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS}",
        write_authorized=True,
    )
    monkeypatch.setattr(
        integrations_db,
        "list_user_connections",
        create_autospec(integrations_db.list_user_connections, return_value=[owner_write_row]),
    )
    monkeypatch.setattr(
        integrations_db,
        "list_user_purge_ledgers",
        create_autospec(integrations_db.list_user_purge_ledgers, return_value=[]),
    )
    client = TestClient(_make_integrations_app(OWNER_ID))
    resp = client.get("/api/v1/dalton/integrations")
    assert resp.status_code == 200
    body = resp.json()
    assert all(c["tracker_calendar_write_eligible"] is False for c in body["connectors"])
    assert body["connections"][0]["has_tracker_write_scope"] is False

    # 4) Execution gate refuses write under core profile
    monkeypatch.setattr(
        integrations_db,
        "get_connection",
        create_autospec(integrations_db.get_connection, return_value=owner_write_row),
    )
    payload, _ = await tc.execute_tracker_calendar_official_mcp(
        owner_id=OWNER_ID,
        operation="insert_event",
        arguments={
            "summary": "Apple (AAPL) Earnings — Q1 2027 [BMO]",
            "description": "test",
            "start": {"date": "2027-01-20"},
            "end": {"date": "2027-01-21"},
        },
        google_client=create_autospec(GoogleCalendarMCPClient, instance=True),
    )
    assert payload["ok"] is False
    assert payload["error_code"] == tc.TRACKER_WRITE_SCOPE_MISSING_CODE


# ---------------------------------------------------------------------------
# 2. Item 8: Explicit write decision across callback, confirm, siblings & owner change
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_historical_write_scope_without_explicit_request_or_after_owner_change_is_denied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_google_creds(monkeypatch)
    now = datetime.now(UTC)

    # Scenario A: Owner (or non-owner) re-connects Google Calendar as READ-ONLY while keeping
    # a Gmail sibling on the same OAuth client -> Google returns historical calendar.events via
    # include_granted_scopes=true. Callback MUST set tracker_calendar_write_authorized=False!
    ro_state = OAuthStateRow(
        state_hash="h" * 64,
        user_id=OWNER_ID,
        auth_mode="oss",
        session_id=None,
        user_email="owner@example.test",
        provider="google",
        service="calendar",
        oauth_client_id=CLIENT_ID,
        intent="connect",
        requested_scopes=f"openid email {GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS_RO}",
        redirect_uri="https://dalton.everflowinv.com/api/v1/dalton/integrations/google/callback",
        return_to="/settings?tab=integrations",
        expires_at=now + timedelta(minutes=5),
        created_at=now,
        code_verifier="verifier-1",
    )
    monkeypatch.setattr(
        oauth_svc,
        "_claim_google_oauth_state_coordinated",
        create_autospec(
            oauth_svc._claim_google_oauth_state_coordinated,
            return_value=(ro_state, False, False),
        ),
    )
    monkeypatch.setattr(
        integrations_db,
        "has_running_local_purge_for_service",
        create_autospec(integrations_db.has_running_local_purge_for_service, return_value=False),
    )
    monkeypatch.setattr(
        integrations_db,
        "has_other_user_google_account_claim",
        create_autospec(integrations_db.has_other_user_google_account_claim, return_value=False),
    )
    monkeypatch.setattr(
        integrations_db,
        "get_connection",
        create_autospec(integrations_db.get_connection, return_value=None),
    )
    gmail_sibling_row = _make_integration_row(
        service="mail",
        scopes=f"openid email https://www.googleapis.com/auth/gmail.readonly {GOOGLE_SCOPE_CALENDAR_EVENTS}",
        calendar_id="",
        write_authorized=None,
    )
    monkeypatch.setattr(
        integrations_db,
        "list_user_connections",
        create_autospec(integrations_db.list_user_connections, return_value=[gmail_sibling_row]),
    )
    monkeypatch.setattr(
        integrations_db,
        "delete_oauth_state",
        create_autospec(integrations_db.delete_oauth_state, return_value=None),
    )

    g_client = create_autospec(GoogleOAuthClient, instance=True)
    # Google returns historical write scope despite only readonly being requested!
    g_client.exchange_code.return_value = OAuthTokenResponse(
        access_token=ACCESS_TOKEN,
        refresh_token=REFRESH_TOKEN,
        expires_at=now + timedelta(hours=1),
        scope=f"openid email {GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS}",
        id_token="fake.id.token",
    )
    g_client.verify_id_token.return_value = GoogleIdTokenClaims(
        sub=PROD_GOOGLE_SUB,
        email="owner@example.test",
        email_verified=True,
        aud=CLIENT_ID,
        iss="https://accounts.google.com",
        exp=int((now + timedelta(hours=1)).timestamp()),
    )

    captured_finalize: dict[str, Any] = {}

    async def _fake_finalize(**kwargs: Any) -> tuple[IntegrationRow, None]:
        captured_finalize.update(kwargs)
        return (
            _make_integration_row(
                user_id=kwargs["user_id"],
                scopes=kwargs["granted_scopes"],
                write_authorized=bool(kwargs["preferences"].get("tracker_calendar_write_authorized")),
            ),
            None,
        )

    monkeypatch.setattr(
        oauth_svc,
        "_verify_original_session_for_callback",
        create_autospec(oauth_svc._verify_original_session_for_callback, return_value=None),
    )
    monkeypatch.setattr(
        oauth_svc,
        "_finalize_connection",
        create_autospec(oauth_svc._finalize_connection, side_effect=_fake_finalize),
    )

    cb_res = await oauth_svc.handle_oauth_callback(
        provider="google",
        code="auth-code-1",
        state="raw-state-1",
        google_client=g_client,
        revoker=create_autospec(RemoteRevoker, instance=True),
    )
    assert cb_res.status == "connected"
    assert captured_finalize["preferences"]["tracker_calendar_write_authorized"] is False
    assert cb_res.connection is not None
    assert oauth_svc.is_tracker_calendar_write_authorized(cb_res.connection) is False
    # Serialized connection reports has_tracker_write_scope=False despite historical scope!
    assert ir._serialize_connection(cb_res.connection)["has_tracker_write_scope"] is False

    # Execution gate MUST refuse insert_event on this historical-scope-only connection
    integrations_db.get_connection.return_value = cb_res.connection  # type: ignore[attr-defined]
    exec_payload, _ = await tc.execute_tracker_calendar_official_mcp(
        owner_id=OWNER_ID,
        operation="insert_event",
        arguments={
            "summary": "Apple (AAPL) Earnings — Q1 2027 [BMO]",
            "description": "test",
            "start": {"date": "2027-01-20"},
            "end": {"date": "2027-01-21"},
        },
        google_client=create_autospec(GoogleCalendarMCPClient, instance=True),
    )
    assert exec_payload["ok"] is False
    assert exec_payload["error_code"] == tc.TRACKER_WRITE_SCOPE_MISSING_CODE

    # Scenario B: Owner changed between callback staging and POST /integrations/confirm
    staged_pending = PendingConfirmationRow(
        confirmation_hash="c" * 64,
        user_id=OWNER_ID,
        provider="google",
        service="calendar",
        oauth_client_id=CLIENT_ID,
        provider_account_id=PROD_GOOGLE_SUB,
        provider_union_id=None,
        provider_email="owner@example.test",
        granted_scopes=f"openid email {GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS}",
        intent="connect",
        preferences={
            "tracker_calendar_write_authorized": True,
            "_tracker_write_requested": True,
        },
        confirm_expires_at=now + timedelta(minutes=5),
        created_at=now,
        access_token=ACCESS_TOKEN,
        refresh_token=REFRESH_TOKEN,
        expires_at=now + timedelta(hours=1),
    )
    # Change configured owner to OTHER_USER_ID before confirm!
    monkeypatch.setenv("DALTON_TRACKER_CALENDAR_OWNER_ID", OTHER_USER_ID)
    monkeypatch.setattr(
        integrations_db,
        "peek_pending_confirmation",
        create_autospec(integrations_db.peek_pending_confirmation, return_value=staged_pending),
    )
    integrations_db.get_connection.return_value = None  # type: ignore[attr-defined]
    monkeypatch.setattr(
        oauth_svc,
        "_wait_for_inflight_google_revokes",
        create_autospec(oauth_svc._wait_for_inflight_google_revokes, return_value=True),
    )
    captured_confirm: dict[str, Any] = {}

    async def _fake_confirm_finalize(**kwargs: Any) -> tuple[IntegrationRow, None]:
        captured_confirm.update(kwargs)
        return (
            _make_integration_row(
                user_id=kwargs["user_id"],
                scopes=kwargs["granted_scopes"],
                write_authorized=bool(kwargs["preferences"].get("tracker_calendar_write_authorized")),
            ),
            None,
        )

    oauth_svc._finalize_connection.side_effect = _fake_confirm_finalize  # type: ignore[attr-defined]
    conf_res = await oauth_svc.confirm_pending_integration(
        user_id=OWNER_ID,
        confirmation_token="confirm-tok-1",
        revoker=create_autospec(RemoteRevoker, instance=True),
    )
    assert conf_res.status == "connected"
    assert captured_confirm["preferences"]["tracker_calendar_write_authorized"] is False

    # Scenario C: Refresh / sibling convergence never upgrades read-only row to write-authorized
    monkeypatch.setenv("DALTON_TRACKER_CALENDAR_OWNER_ID", OWNER_ID)
    conv_prefs, _ = oauth_svc._converge_preferences_for_scopes(
        "google",
        "calendar",
        [GOOGLE_SCOPE_CALENDAR_LIST_RO, GOOGLE_SCOPE_CALENDAR_EVENTS],
        {"tracker_calendar_write_authorized": False},
        user_id=OWNER_ID,
    )
    assert conv_prefs["tracker_calendar_write_authorized"] is False

    # And downgrades True -> False if owner changes on refresh
    monkeypatch.setenv("DALTON_TRACKER_CALENDAR_OWNER_ID", OTHER_USER_ID)
    conv_downgrade, _ = oauth_svc._converge_preferences_for_scopes(
        "google",
        "calendar",
        [GOOGLE_SCOPE_CALENDAR_LIST_RO, GOOGLE_SCOPE_CALENDAR_EVENTS],
        {"tracker_calendar_write_authorized": True},
        user_id=OWNER_ID,
    )
    assert conv_downgrade["tracker_calendar_write_authorized"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "unexpected_write_scope",
    [GOOGLE_SCOPE_CALENDAR_EVENTS, GOOGLE_SCOPE_CALENDAR_EVENTS_OWNED],
)
async def test_tracker_owner_first_readonly_connect_rejects_unrequested_calendar_write_scopes(
    monkeypatch: pytest.MonkeyPatch,
    unexpected_write_scope: str,
) -> None:
    """Owner connecting google/calendar for the FIRST time as read-only has no persisted
    historical grant under (google_project, sub), so any unrequested calendar.events /
    calendar.events.owned returned by Google MUST be rejected without saving tokens.
    """
    _install_google_creds(monkeypatch)
    now = datetime.now(UTC)

    ro_state = OAuthStateRow(
        state_hash="f" * 64,
        user_id=OWNER_ID,
        auth_mode="oss",
        session_id=None,
        user_email="owner@example.test",
        provider="google",
        service="calendar",
        oauth_client_id=CLIENT_ID,
        intent="connect",
        requested_scopes=f"openid email {GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS_RO}",
        redirect_uri="https://dalton.everflowinv.com/api/v1/dalton/integrations/google/callback",
        return_to="/settings?tab=integrations",
        expires_at=now + timedelta(minutes=5),
        created_at=now,
        code_verifier="verifier-first-ro",
    )
    monkeypatch.setattr(
        oauth_svc,
        "_claim_google_oauth_state_coordinated",
        create_autospec(
            oauth_svc._claim_google_oauth_state_coordinated,
            return_value=(ro_state, False, False),
        ),
    )
    monkeypatch.setattr(
        oauth_svc,
        "_verify_original_session_for_callback",
        create_autospec(oauth_svc._verify_original_session_for_callback, return_value=None),
    )
    monkeypatch.setattr(
        integrations_db,
        "has_running_local_purge_for_service",
        create_autospec(integrations_db.has_running_local_purge_for_service, return_value=False),
    )
    monkeypatch.setattr(
        integrations_db,
        "has_other_user_google_account_claim",
        create_autospec(integrations_db.has_other_user_google_account_claim, return_value=False),
    )
    monkeypatch.setattr(
        integrations_db,
        "list_user_connections",
        create_autospec(integrations_db.list_user_connections, return_value=[]),
    )
    monkeypatch.setattr(
        integrations_db,
        "delete_oauth_state",
        create_autospec(integrations_db.delete_oauth_state, return_value=None),
    )

    finalize_spy = create_autospec(oauth_svc._finalize_connection)
    stage_spy = create_autospec(oauth_svc._stage_pending_confirmation)
    abandon_spy = create_autospec(oauth_svc._revoke_abandoned_google_token)
    monkeypatch.setattr(oauth_svc, "_finalize_connection", finalize_spy)
    monkeypatch.setattr(oauth_svc, "_stage_pending_confirmation", stage_spy)
    monkeypatch.setattr(oauth_svc, "_revoke_abandoned_google_token", abandon_spy)

    g_client = create_autospec(GoogleOAuthClient, instance=True)
    g_client.exchange_code.return_value = OAuthTokenResponse(
        access_token=ACCESS_TOKEN,
        refresh_token=REFRESH_TOKEN,
        expires_at=now + timedelta(hours=1),
        scope=f"openid email {GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS_RO} {unexpected_write_scope}",
        id_token="fake.id.token",
    )
    g_client.verify_id_token.return_value = GoogleIdTokenClaims(
        sub=PROD_GOOGLE_SUB,
        email="owner@example.test",
        email_verified=True,
        aud=CLIENT_ID,
        iss="https://accounts.google.com",
        exp=int((now + timedelta(hours=1)).timestamp()),
    )

    cb_res = await oauth_svc.handle_oauth_callback(
        provider="google",
        code="auth-code-first-ro",
        state="raw-state-first-ro",
        google_client=g_client,
        revoker=create_autospec(RemoteRevoker, instance=True),
    )
    assert cb_res.status == "error"
    assert cb_res.error_code == "unexpected_write_scopes"
    finalize_spy.assert_not_awaited()
    stage_spy.assert_not_awaited()
    abandon_spy.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "unexpected_write_scope",
    [GOOGLE_SCOPE_CALENDAR_EVENTS, GOOGLE_SCOPE_CALENDAR_EVENTS_OWNED],
)
async def test_tracker_owner_account_switch_readonly_rejects_unrequested_calendar_write_scopes(
    monkeypatch: pytest.MonkeyPatch,
    unexpected_write_scope: str,
) -> None:
    """When tracker owner switches Google account as read-only, historical write grants
    persisted under the OLD Google account (PROD_GOOGLE_SUB) MUST NOT authorize unrequested
    calendar.events / calendar.events.owned returned for the NEW Google account.
    """
    _install_google_creds(monkeypatch)
    now = datetime.now(UTC)

    old_cal_row = _make_integration_row(
        service="calendar",
        provider_account_id=PROD_GOOGLE_SUB,
        scopes=f"openid email {GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS} {GOOGLE_SCOPE_CALENDAR_EVENTS_OWNED}",
        write_authorized=True,
    )
    old_mail_row = _make_integration_row(
        service="mail",
        provider_account_id=PROD_GOOGLE_SUB,
        scopes=f"openid email https://www.googleapis.com/auth/gmail.readonly {GOOGLE_SCOPE_CALENDAR_EVENTS} {GOOGLE_SCOPE_CALENDAR_EVENTS_OWNED}",
        calendar_id="",
        write_authorized=None,
    )

    switch_state = OAuthStateRow(
        state_hash="s" * 64,
        user_id=OWNER_ID,
        auth_mode="oss",
        session_id=None,
        user_email="owner@example.test",
        provider="google",
        service="calendar",
        oauth_client_id=CLIENT_ID,
        intent="switch_account",
        requested_scopes=f"openid email {GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS_RO}",
        redirect_uri="https://dalton.everflowinv.com/api/v1/dalton/integrations/google/callback",
        return_to="/settings?tab=integrations",
        expires_at=now + timedelta(minutes=5),
        created_at=now,
        code_verifier="verifier-switch-ro",
        baseline_existed=True,
        baseline_oauth_client_id=CLIENT_ID,
        baseline_provider_account_id=PROD_GOOGLE_SUB,
        baseline_auth_epoch=1,
    )
    monkeypatch.setattr(
        oauth_svc,
        "_claim_google_oauth_state_coordinated",
        create_autospec(
            oauth_svc._claim_google_oauth_state_coordinated,
            return_value=(switch_state, False, False),
        ),
    )
    monkeypatch.setattr(
        oauth_svc,
        "_verify_original_session_for_callback",
        create_autospec(oauth_svc._verify_original_session_for_callback, return_value=None),
    )
    monkeypatch.setattr(
        integrations_db,
        "has_running_local_purge_for_service",
        create_autospec(integrations_db.has_running_local_purge_for_service, return_value=False),
    )
    monkeypatch.setattr(
        integrations_db,
        "has_other_user_google_account_claim",
        create_autospec(integrations_db.has_other_user_google_account_claim, return_value=False),
    )
    monkeypatch.setattr(
        integrations_db,
        "list_user_connections",
        create_autospec(
            integrations_db.list_user_connections,
            return_value=[old_cal_row, old_mail_row],
        ),
    )
    monkeypatch.setattr(
        integrations_db,
        "delete_oauth_state",
        create_autospec(integrations_db.delete_oauth_state, return_value=None),
    )

    finalize_spy = create_autospec(oauth_svc._finalize_connection)
    stage_spy = create_autospec(oauth_svc._stage_pending_confirmation)
    abandon_spy = create_autospec(oauth_svc._revoke_abandoned_google_token)
    monkeypatch.setattr(oauth_svc, "_finalize_connection", finalize_spy)
    monkeypatch.setattr(oauth_svc, "_stage_pending_confirmation", stage_spy)
    monkeypatch.setattr(oauth_svc, "_revoke_abandoned_google_token", abandon_spy)

    g_client = create_autospec(GoogleOAuthClient, instance=True)
    g_client.exchange_code.return_value = OAuthTokenResponse(
        access_token=ACCESS_TOKEN,
        refresh_token=REFRESH_TOKEN,
        expires_at=now + timedelta(hours=1),
        scope=f"openid email {GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS_RO} {unexpected_write_scope}",
        id_token="fake.id.token.switched",
    )
    g_client.verify_id_token.return_value = GoogleIdTokenClaims(
        sub="google-sub-switched-new-account",
        email="owner-new@example.test",
        email_verified=True,
        aud=CLIENT_ID,
        iss="https://accounts.google.com",
        exp=int((now + timedelta(hours=1)).timestamp()),
    )

    cb_res = await oauth_svc.handle_oauth_callback(
        provider="google",
        code="auth-code-switch-ro",
        state="raw-state-switch-ro",
        google_client=g_client,
        revoker=create_autospec(RemoteRevoker, instance=True),
    )
    assert cb_res.status == "error"
    assert cb_res.error_code == "unexpected_write_scopes"
    finalize_spy.assert_not_awaited()
    stage_spy.assert_not_awaited()
    abandon_spy.assert_awaited_once()


@pytest.mark.asyncio
async def test_tracker_owner_same_account_historical_calendar_write_and_explicit_write_request_allowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Positive controls:
    1. Owner re-connecting google/calendar as read-only on the SAME (google_project, sub)
       where a persisted google/calendar row holds calendar.events (without a Gmail sibling)
       is allowed and converges tracker_calendar_write_authorized=False.
    2. Owner explicitly requesting calendar.events on first connect is allowed and sets
       tracker_calendar_write_authorized=True.
    """
    _install_google_creds(monkeypatch)
    now = datetime.now(UTC)

    existing_cal_row = _make_integration_row(
        service="calendar",
        provider_account_id=PROD_GOOGLE_SUB,
        scopes=f"openid email {GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS}",
        write_authorized=True,
    )
    ro_state = OAuthStateRow(
        state_hash="r" * 64,
        user_id=OWNER_ID,
        auth_mode="oss",
        session_id=None,
        user_email="owner@example.test",
        provider="google",
        service="calendar",
        oauth_client_id=CLIENT_ID,
        intent="connect",
        requested_scopes=f"openid email {GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS_RO}",
        redirect_uri="https://dalton.everflowinv.com/api/v1/dalton/integrations/google/callback",
        return_to="/settings?tab=integrations",
        expires_at=now + timedelta(minutes=5),
        created_at=now,
        code_verifier="verifier-reauth-ro",
    )
    monkeypatch.setattr(
        oauth_svc,
        "_claim_google_oauth_state_coordinated",
        create_autospec(
            oauth_svc._claim_google_oauth_state_coordinated,
            return_value=(ro_state, False, False),
        ),
    )
    monkeypatch.setattr(
        oauth_svc,
        "_verify_original_session_for_callback",
        create_autospec(oauth_svc._verify_original_session_for_callback, return_value=None),
    )
    monkeypatch.setattr(
        integrations_db,
        "has_running_local_purge_for_service",
        create_autospec(integrations_db.has_running_local_purge_for_service, return_value=False),
    )
    monkeypatch.setattr(
        integrations_db,
        "has_other_user_google_account_claim",
        create_autospec(integrations_db.has_other_user_google_account_claim, return_value=False),
    )
    monkeypatch.setattr(
        integrations_db,
        "get_connection",
        create_autospec(integrations_db.get_connection, return_value=existing_cal_row),
    )
    monkeypatch.setattr(
        integrations_db,
        "list_user_connections",
        create_autospec(integrations_db.list_user_connections, return_value=[existing_cal_row]),
    )
    monkeypatch.setattr(
        integrations_db,
        "delete_oauth_state",
        create_autospec(integrations_db.delete_oauth_state, return_value=None),
    )

    captured: dict[str, Any] = {}

    async def _fake_finalize(**kwargs: Any) -> tuple[IntegrationRow, None]:
        captured.clear()
        captured.update(kwargs)
        return (
            _make_integration_row(
                user_id=kwargs["user_id"],
                scopes=kwargs["granted_scopes"],
                write_authorized=bool(kwargs["preferences"].get("tracker_calendar_write_authorized")),
            ),
            None,
        )

    monkeypatch.setattr(
        oauth_svc,
        "_finalize_connection",
        create_autospec(oauth_svc._finalize_connection, side_effect=_fake_finalize),
    )

    g_client = create_autospec(GoogleOAuthClient, instance=True)
    g_client.exchange_code.return_value = OAuthTokenResponse(
        access_token=ACCESS_TOKEN,
        refresh_token=REFRESH_TOKEN,
        expires_at=now + timedelta(hours=1),
        scope=f"openid email {GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS}",
        id_token="fake.id.token",
    )
    g_client.verify_id_token.return_value = GoogleIdTokenClaims(
        sub=PROD_GOOGLE_SUB,
        email="owner@example.test",
        email_verified=True,
        aud=CLIENT_ID,
        iss="https://accounts.google.com",
        exp=int((now + timedelta(hours=1)).timestamp()),
    )

    # 1. Same-account historical calendar.events allowed, downgraded to write_authorized=False
    cb_same = await oauth_svc.handle_oauth_callback(
        provider="google",
        code="auth-code-same-ro",
        state="raw-state-same-ro",
        google_client=g_client,
        revoker=create_autospec(RemoteRevoker, instance=True),
    )
    assert cb_same.status == "connected"
    assert captured["preferences"]["tracker_calendar_write_authorized"] is False

    # 2. First connect with explicit calendar.events request is allowed and write_authorized=True
    write_state = OAuthStateRow(
        state_hash="w" * 64,
        user_id=OWNER_ID,
        auth_mode="oss",
        session_id=None,
        user_email="owner@example.test",
        provider="google",
        service="calendar",
        oauth_client_id=CLIENT_ID,
        intent="connect",
        requested_scopes=f"openid email {GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS}",
        redirect_uri="https://dalton.everflowinv.com/api/v1/dalton/integrations/google/callback",
        return_to="/settings?tab=integrations",
        expires_at=now + timedelta(minutes=5),
        created_at=now,
        code_verifier="verifier-first-write",
        calendar_write_requested=True,
    )
    oauth_svc._claim_google_oauth_state_coordinated.return_value = (write_state, False, False)  # type: ignore[attr-defined]
    integrations_db.get_connection.return_value = None  # type: ignore[attr-defined]
    integrations_db.list_user_connections.return_value = []  # type: ignore[attr-defined]

    cb_write = await oauth_svc.handle_oauth_callback(
        provider="google",
        code="auth-code-first-write",
        state="raw-state-first-write",
        google_client=g_client,
        revoker=create_autospec(RemoteRevoker, instance=True),
    )
    assert cb_write.status == "connected"
    assert captured["preferences"]["tracker_calendar_write_authorized"] is True


# ---------------------------------------------------------------------------
# 3. Round 4 Item 1: Disconnect ONLY records pending manual-cleanup ledger flag,
#    NEVER deletes remote calendar events or modifies workspace files; read-only
#    paths, weekly scan, and dry-run carry zero references to auto-purge/reconcile
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_owner_disconnect_only_marks_pending_cleanup_and_deletes_no_events(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Round 4 Item 1:
    1) Neither tracker_calendar_router nor integration_background registers an auto-purge handler;
    2) run_local_purge for the tracker owner sets tracker_reconcile_needed=True ONLY,
       makes ZERO Google Calendar MCP calls / deletions, and leaves workspace files untouched;
    3) Read-only paths, weekly scan skill, bridge, and executor do not expose or call reconcile_purged.
    """
    _install_google_creds(monkeypatch)
    # Touch imported modules to confirm neither registers a tracker purge handler
    assert tc_router is not None and bg_svc is not None
    assert data_purge_svc.get_tracker_purge_handler() is None

    # Verify auto-purge/reconcile operation is completely absent from runtime surfaces
    assert "reconcile_purged" not in tc.TRACKER_ALLOWED_OPERATIONS
    assert "reconcile_purged" not in tc.TRACKER_WRITE_OPERATIONS
    skill = _load_earnings_skill_module()
    assert not hasattr(skill, "cmd_reconcile")
    skill_md = (
        REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-richard-earnings" / "SKILL.md"
    ).read_text(encoding="utf-8")
    assert "reconcile" not in skill_md
    assert not (REPO_ROOT / "src" / "dalton" / "services" / "tracker_calendar_purge.py").exists()
    assert not (
        REPO_ROOT / "src" / "dalton" / "migrations" / "versions" / "d065_tracker_reconcile_scope.py"
    ).exists()

    # Prepare workspace watchlist.json & apply.json that MUST stay untouched on disconnect
    wl_dir = tmp_path / "state" / "richard-earnings"
    scan_dir = wl_dir / "scans" / "2026-11-28"
    scan_dir.mkdir(parents=True)
    wl_path = wl_dir / "watchlist.json"
    apply_path = scan_dir / "apply.json"
    orig_wl = json.dumps(
        {
            "confirmed": [{"ticker": "NVDA", "calendar_event_id": "ev-keep-1"}],
            "pending": [],
            "reported": [],
            "pending_delete_event_ids": ["ev-keep-del"],
        }
    )
    orig_apply = json.dumps(
        {
            "planned": [{"ticker": "NVDA", "old_event_id": "ev-keep-old"}],
            "applied": [{"ticker": "NVDA", "event_id": "ev-keep-1"}],
        }
    )
    wl_path.write_text(orig_wl, encoding="utf-8")
    apply_path.write_text(orig_apply, encoding="utf-8")

    # Run real run_local_purge for owner google/calendar disconnect with zero affected threads
    now = datetime.now(UTC)
    pid = str(uuid4())
    ledger = PurgeLedgerRow(
        purge_id=pid,
        user_id=OWNER_ID,
        provider="google",
        service="calendar",
        oauth_client_id=CLIENT_ID,
        provider_account_id=PROD_GOOGLE_SUB,
        auth_epoch_upto=1,
        trigger_reason=TriggerReason.USER_DISCONNECT,
        local_purge_status=LocalPurgeStatus.RUNNING,
        purged_max_turn_by_thread={},
        tracker_reconcile_needed=False,
        local_completed_at=None,
        remote_revoke_status=RemoteRevokeStatus.PENDING,
        has_revoke_token=True,
        retry_count=0,
        next_retry_at=None,
        last_remote_error=None,
        remote_completed_at=None,
        disconnected_at=now,
        completed_at=None,
    )

    executed_sql: list[tuple[str, Any]] = []

    class _FakeCursor:
        async def __aenter__(self) -> _FakeCursor:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def execute(self, sql: str, params: Any = None) -> None:
            executed_sql.append((sql, params))

        async def fetchone(self) -> dict[str, Any] | None:
            return {"local_purge_status": "running", "local_purge_attempt_gen": 1}

        async def fetchall(self) -> list[dict[str, Any]]:
            return []

    class _FakeConn:
        def cursor(self, **_kw: Any) -> _FakeCursor:
            return _FakeCursor()

        @asynccontextmanager
        async def transaction(self) -> Any:
            yield None

    @asynccontextmanager
    async def _fake_db_conn(conn: Any = None) -> Any:
        _ = conn
        yield _FakeConn()

    @asynccontextmanager
    async def _lock_ok(_purge_id: Any) -> Any:
        yield True

    mcp_spy = create_autospec(GoogleCalendarMCPClient, instance=True)
    monkeypatch.setattr(
        "src.dalton.integrations.google_calendar.get_google_calendar_client",
        create_autospec(
            lambda: mcp_spy,
            return_value=mcp_spy,
        ),
    )
    monkeypatch.setattr(data_purge_svc, "try_purge_ledger_lock", _lock_ok)
    monkeypatch.setattr(
        data_purge_svc.db,
        "claim_local_purge_attempt",
        create_autospec(integrations_db.claim_local_purge_attempt, return_value=1),
    )
    monkeypatch.setattr(
        data_purge_svc.db,
        "renew_local_purge_attempt",
        create_autospec(integrations_db.renew_local_purge_attempt, return_value=True),
    )
    monkeypatch.setattr(
        data_purge_svc.db,
        "release_local_purge_attempt",
        create_autospec(integrations_db.release_local_purge_attempt, return_value=None),
    )
    monkeypatch.setattr(
        data_purge_svc.db,
        "get_purge_ledger",
        create_autospec(integrations_db.get_purge_ledger, return_value=ledger),
    )
    monkeypatch.setattr(
        data_purge_svc.db,
        "delete_approvals_for_disconnect",
        create_autospec(integrations_db.delete_approvals_for_disconnect, return_value=0),
    )
    monkeypatch.setattr(data_purge_svc, "get_db_connection", _fake_db_conn)
    monkeypatch.setattr(
        data_purge_svc,
        "get_checkpointer",
        create_autospec(data_purge_svc.get_checkpointer, return_value=None),
    )

    report = await data_purge_svc.run_local_purge(pid)
    assert report.tracker_reconcile_needed is True
    assert mcp_spy.call_mcp_tool.await_count == 0
    assert wl_path.read_text(encoding="utf-8") == orig_wl
    assert apply_path.read_text(encoding="utf-8") == orig_apply
    # Confirm final ledger UPDATE persists tracker_reconcile=True
    ledger_updates = [
        params
        for sql, params in executed_sql
        if "UPDATE dalton_integration_purge_ledger" in sql and isinstance(params, dict)
    ]
    assert ledger_updates and ledger_updates[-1]["tracker_reconcile"] is True

    # Non-owner google/calendar disconnect does NOT set tracker_reconcile_needed
    from dataclasses import replace

    non_owner_ledger = replace(ledger, purge_id=str(uuid4()), user_id=OTHER_USER_ID)
    data_purge_svc.db.get_purge_ledger.return_value = non_owner_ledger  # type: ignore[attr-defined]
    report_other = await data_purge_svc.run_local_purge(non_owner_ledger.purge_id)
    assert report_other.tracker_reconcile_needed is False
    assert mcp_spy.call_mcp_tool.await_count == 0

    # Rejected if someone tries calling removed reconcile_purged operation on executor
    bad_op_payload, _ = await tc.execute_tracker_calendar_official_mcp(
        owner_id=OWNER_ID,
        operation="reconcile_purged",
        arguments={},
        google_client=mcp_spy,
    )
    assert bad_op_payload["ok"] is False
    assert bad_op_payload["status"] == "invalid_arguments"
    assert bad_op_payload["error_code"] == "invalid_operation"
    assert mcp_spy.call_mcp_tool.await_count == 0


# ---------------------------------------------------------------------------
# 5. Round 4 Items 4 & 5: prod-readonly-check UTC-bounded EST/EDT window across DST,
#    strict key-field schema, direct page-2 pagination, full-batch-no-cursor failure,
#    and standalone --legacy-only rollback self-check
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_prod_readonly_check_is_always_readonly_and_verifies_schema_and_pagination(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_google_creds(monkeypatch)
    probe = _load_probe_module()
    write_row = _make_integration_row(
        scopes=f"{GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS}",
        write_authorized=True,
    )

    @asynccontextmanager
    async def _noop_pool() -> Any:
        yield None

    monkeypatch.setattr(probe, "open_probe_db_pool", _noop_pool)
    monkeypatch.setattr(
        integrations_db,
        "get_connection",
        create_autospec(integrations_db.get_connection, return_value=write_row),
    )
    monkeypatch.setattr(
        tc,
        "ensure_fresh_access_token",
        create_autospec(
            tc.ensure_fresh_access_token,
            return_value=FreshAccessToken(
                access_token=ACCESS_TOKEN,
                provider="google",
                service="calendar",
                oauth_client_id=CLIENT_ID,
                provider_account_id=PROD_GOOGLE_SUB,
                auth_epoch=1,
                token_generation=1,
                granted_scopes=write_row.granted_scopes,
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                preferences=dict(write_row.preferences),
            ),
        ),
    )

    async def _bridge_info() -> dict[str, Any]:
        return {
            "ok": True,
            "gcal_backend": "legacy_gws",
            "calendar_id": PROD_CALENDAR_ID,
            "host_gws_account": "owner@example.test",
        }

    # Case A: EDT -> EST DST boundary (July -> August next year) stays <= 400d UTC,
    # validates full event key fields, and requests page 2 DIRECTLY with page 1's nextPageToken!
    mcp_calls: list[tuple[str, dict[str, Any]]] = []

    def _valid_ev(eid: str, title: str) -> dict[str, Any]:
        return {
            "id": eid,
            "summary": title,
            "start": {"dateTime": "2026-08-01T08:00:00", "timeZone": "America/New_York"},
            "end": {"dateTime": "2026-08-01T08:30:00", "timeZone": "America/New_York"},
        }

    async def _paged_mcp(
        *, access_token: str, tool_name: str, arguments: Mapping[str, Any], **_kw: Any
    ) -> dict[str, Any]:
        _ = access_token
        mcp_calls.append((tool_name, dict(arguments)))
        assert tool_name == "list_events", "prod-readonly-check must NEVER call write tools!"
        if arguments.get("pageSize") == 1:
            return {"events": []}
        if arguments.get("pageToken") == "tok-page-2":
            assert arguments.get("pageSize") == 10, "Page 2 must reuse page 1's pageSize with page 1's cursor!"
            return {"events": [_valid_ev("ev-p2-1", "Page 2 Event")]}
        return {
            "events": [_valid_ev(f"ev-p1-{i}", f"Ev {i}") for i in range(10)],
            "nextPageToken": "tok-page-2",
        }

    mcp = create_autospec(GoogleCalendarMCPClient, instance=True)
    mcp.call_mcp_tool.side_effect = _paged_mcp

    # Start in EDT (-04:00) where +400 wall-clock days would land in EST (-05:00) > 400d UTC
    code, payload = await probe.run_prod_readonly_check(
        owner_id=OWNER_ID,
        bridge_runtime_resolver=create_autospec(_bridge_info, side_effect=_bridge_info),
        google_client=mcp,
        require_write=True,
        now_et=datetime(2026, 7, 15, 9, 0, tzinfo=ZoneInfo("America/New_York")),
    )
    assert code == 0
    assert payload["ok"] is True
    assert payload["readonly"] is True
    assert payload["list_events_400d"]["window_within_cap"] is True
    assert payload["list_events_400d"]["utc_window_hours"] <= 400 * 24
    assert payload["list_events_400d"]["spans_est_and_edt"] is True
    assert payload["list_events_400d"]["mcp_timezone_verified"] is True
    assert payload["list_events_400d"]["response_schema_ok"] is True
    assert payload["list_events_400d"]["pagination_checked"] is True
    assert payload["list_events_400d"]["pagination_ok"] is True
    assert any(args.get("pageToken") == "tok-page-2" and args.get("pageSize") == 10 for _t, args in mcp_calls)
    assert all(tool == "list_events" for tool, _args in mcp_calls)

    # Case B: Event missing start/end (id-only dict) MUST FAIL strict schema check!
    mcp_id_only = create_autospec(GoogleCalendarMCPClient, instance=True)
    mcp_id_only.call_mcp_tool.return_value = {"events": [{"id": "ev-only-id"}]}
    code_id_only, payload_id_only = await probe.run_prod_readonly_check(
        owner_id=OWNER_ID,
        bridge_runtime_resolver=create_autospec(_bridge_info, side_effect=_bridge_info),
        google_client=mcp_id_only,
        now_et=datetime(2026, 11, 14, 9, 0, tzinfo=ZoneInfo("America/New_York")),
    )
    assert code_id_only == 1
    assert payload_id_only["ok"] is False
    assert payload_id_only["list_events_400d"]["response_schema_ok"] is False

    # Case C: Malformed raw MCP response (missing events/items list) MUST FAIL!
    mcp_bad = create_autospec(GoogleCalendarMCPClient, instance=True)
    mcp_bad.call_mcp_tool.return_value = {"unexpected_key": "garbage"}
    code_bad, payload_bad = await probe.run_prod_readonly_check(
        owner_id=OWNER_ID,
        bridge_runtime_resolver=create_autospec(_bridge_info, side_effect=_bridge_info),
        google_client=mcp_bad,
        now_et=datetime(2026, 11, 14, 9, 0, tzinfo=ZoneInfo("America/New_York")),
    )
    assert code_bad == 1
    assert payload_bad["ok"] is False
    assert payload_bad["list_events_400d"]["response_schema_ok"] is False

    # Case D: --require-write fails non-zero when write auth is missing
    ro_row = _make_integration_row(
        scopes=f"{GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS_RO}",
        write_authorized=False,
    )
    integrations_db.get_connection.return_value = ro_row  # type: ignore[attr-defined]
    mcp_ok = create_autospec(GoogleCalendarMCPClient, instance=True)
    mcp_ok.call_mcp_tool.return_value = {"events": []}
    code_ro, payload_ro = await probe.run_prod_readonly_check(
        owner_id=OWNER_ID,
        bridge_runtime_resolver=create_autospec(_bridge_info, side_effect=_bridge_info),
        google_client=mcp_ok,
        require_write=True,
        now_et=datetime(2026, 11, 14, 9, 0, tzinfo=ZoneInfo("America/New_York")),
    )
    assert code_ro == 1
    assert payload_ro["ok"] is False

    # Case E (Round 4 Item 4): Full first batch (10 items) WITHOUT nextPageToken MUST FAIL
    # verification (prompting manual verification) and NEVER re-query with pageSize=11!
    integrations_db.get_connection.return_value = write_row  # type: ignore[attr-defined]
    full_no_cursor_calls: list[dict[str, Any]] = []

    async def _full_no_cursor_mcp(
        *, access_token: str, tool_name: str, arguments: Mapping[str, Any], **_kw: Any
    ) -> dict[str, Any]:
        _ = (access_token, tool_name)
        full_no_cursor_calls.append(dict(arguments))
        if arguments.get("pageSize") == 1:
            return {"events": []}
        return {"events": [_valid_ev(f"ev-full-{i}", f"Ev {i}") for i in range(10)]}

    mcp_full = create_autospec(GoogleCalendarMCPClient, instance=True)
    mcp_full.call_mcp_tool.side_effect = _full_no_cursor_mcp
    code_full, payload_full = await probe.run_prod_readonly_check(
        owner_id=OWNER_ID,
        bridge_runtime_resolver=create_autospec(_bridge_info, side_effect=_bridge_info),
        google_client=mcp_full,
        now_et=datetime(2026, 7, 15, 9, 0, tzinfo=ZoneInfo("America/New_York")),
    )
    assert code_full == 1
    assert payload_full["ok"] is False
    assert payload_full["list_events_400d"]["pagination_checked"] is True
    assert payload_full["list_events_400d"]["pagination_ok"] is False
    assert all(c.get("pageSize") != 11 for c in full_no_cursor_calls)
    list_check = next(c for c in payload_full["checks"] if c["name"] == "list_events_400d_est_edt")
    assert "人工核对" in list_check["reason"]


@pytest.mark.asyncio
async def test_prod_readonly_check_legacy_only_rollback_smoke_independent_of_official_mcp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 4 Item 5: ``--legacy-only`` validates ``legacy_gws`` independently of official MCP."""
    _install_google_creds(monkeypatch)
    probe = _load_probe_module()

    # Official MCP / DB is completely unavailable or broken — legacy-only MUST NOT touch them!
    def _boom_conn(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("legacy-only check must not depend on official OAuth connection")

    monkeypatch.setattr(integrations_db, "get_connection", create_autospec(integrations_db.get_connection, side_effect=_boom_conn))
    broken_mcp = create_autospec(GoogleCalendarMCPClient, instance=True)
    broken_mcp.call_mcp_tool.side_effect = RuntimeError("official MCP down")

    async def _legacy_bridge_info() -> dict[str, Any]:
        return {
            "ok": True,
            "gcal_backend": "legacy_gws",
            "calendar_id": PROD_CALENDAR_ID,
            "host_gws_account": "owner@example.test",
        }

    async def _legacy_health_ok(**_kwargs: Any) -> dict[str, Any]:
        return {"ok": True, "status": "ok", "data": {"calendar_ok": True, "backend": "legacy_gws"}}

    monkeypatch.setattr(
        probe,
        "fetch_bridge_legacy_gws_health",
        create_autospec(probe.fetch_bridge_legacy_gws_health, side_effect=_legacy_health_ok),
    )

    code_ok, payload_ok = await probe.run_prod_readonly_check(
        owner_id="",
        bridge_runtime_resolver=create_autospec(_legacy_bridge_info, side_effect=_legacy_bridge_info),
        google_client=broken_mcp,
        legacy_only=True,
    )
    assert code_ok == 0
    assert payload_ok["ok"] is True
    assert payload_ok["mode"] == "legacy_only"
    assert payload_ok["bridge_gcal_backend"] == "legacy_gws"
    assert payload_ok["legacy_gws_health_check"]["ok"] is True
    assert payload_ok["legacy_gws_health_check"]["backend"] == "legacy_gws"
    assert broken_mcp.call_mcp_tool.await_count == 0
    assert PROD_CALENDAR_ID not in json.dumps(payload_ok, ensure_ascii=False)

    # Fails if bridge is still configured to official_mcp instead of legacy_gws
    async def _official_bridge_info() -> dict[str, Any]:
        return {
            "ok": True,
            "gcal_backend": "official_mcp",
            "calendar_id": PROD_CALENDAR_ID,
            "host_gws_account": "owner@example.test",
        }

    code_wrong_backend, payload_wrong = await probe.run_prod_readonly_check(
        owner_id="",
        bridge_runtime_resolver=create_autospec(_official_bridge_info, side_effect=_official_bridge_info),
        legacy_only=True,
    )
    assert code_wrong_backend == 1
    assert payload_wrong["ok"] is False

    # Conflicting --legacy-only + --require-write fails cleanly
    code_conflict, payload_conflict = await probe.run_prod_readonly_check(
        owner_id=OWNER_ID,
        legacy_only=True,
        require_write=True,
    )
    assert code_conflict == 1
    assert payload_conflict["ok"] is False
    assert payload_conflict["error"] == "conflicting_flags"


# ---------------------------------------------------------------------------
# 6. Item 5: prod-write-roundtrip (readback-verified delete only, paginated multi-hit
#    recovery + truncation handling, bounded retries on create timeout, bridge readback)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_prod_write_roundtrip_two_separate_legacy_markers_bridge_readback_and_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_google_creds(monkeypatch)
    probe = _load_probe_module()
    write_row = _make_integration_row(
        scopes=f"{GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS}",
        write_authorized=True,
    )

    @asynccontextmanager
    async def _noop_pool() -> Any:
        yield None

    monkeypatch.setattr(probe, "open_probe_db_pool", _noop_pool)
    monkeypatch.setattr(
        integrations_db,
        "get_connection",
        create_autospec(integrations_db.get_connection, return_value=write_row),
    )
    monkeypatch.setattr(
        tc,
        "ensure_fresh_access_token",
        create_autospec(
            tc.ensure_fresh_access_token,
            return_value=FreshAccessToken(
                access_token=ACCESS_TOKEN,
                provider="google",
                service="calendar",
                oauth_client_id=CLIENT_ID,
                provider_account_id=PROD_GOOGLE_SUB,
                auth_epoch=1,
                token_generation=1,
                granted_scopes=write_row.granted_scopes,
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                preferences=dict(write_row.preferences),
            ),
        ),
    )

    created_store: dict[str, dict[str, Any]] = {}
    created_descriptions: list[str] = []

    async def _mcp_call(
        *, access_token: str, tool_name: str, arguments: Mapping[str, Any], **_kw: Any
    ) -> dict[str, Any]:
        _ = access_token
        if tool_name == "create_event":
            eid = f"ev-{len(created_descriptions) + 1:03d}"
            ev = {
                "id": eid,
                "summary": arguments["summary"],
                "description": arguments["description"],
                "start": {"dateTime": arguments["startTime"], "timeZone": "America/New_York"},
                "end": {"dateTime": arguments["endTime"], "timeZone": "America/New_York"},
            }
            created_store[eid] = ev
            created_descriptions.append(str(arguments["description"]))
            return {"event": ev}
        if tool_name == "list_events":
            q = str(arguments.get("fullText") or "")
            matches = [
                ev
                for ev in created_store.values()
                if not q or q in ev["summary"] or q in ev["description"]
            ]
            return {"events": matches}
        if tool_name == "get_event":
            eid = str(arguments["eventId"])
            if eid not in created_store:
                raise GoogleCalendarAPIError("not found", status_code=404, error_code="404")
            return {"event": created_store[eid]}
        if tool_name == "delete_event":
            created_store.pop(str(arguments["eventId"]), None)
            return {"deleted": True}
        return {}

    mcp = create_autospec(GoogleCalendarMCPClient, instance=True)
    mcp.call_mcp_tool.side_effect = _mcp_call

    async def _bridge_info() -> dict[str, Any]:
        return {
            "ok": True,
            "gcal_backend": "legacy_gws",
            "calendar_id": PROD_CALENDAR_ID,
            "host_gws_account": "owner@example.test",
        }

    async def _bridge_get(*, event_id: str) -> dict[str, Any] | None:
        return created_store.get(event_id)

    code, payload = await probe.run_prod_write_roundtrip(
        owner_id=OWNER_ID,
        bridge_runtime_resolver=create_autospec(_bridge_info, side_effect=_bridge_info),
        google_client=mcp,
        bridge_get_event_fn=create_autospec(_bridge_get, side_effect=_bridge_get),
        now_et=datetime(2026, 11, 14, 9, 0, tzinfo=ZoneInfo("America/New_York")),
        uncertain_create_retry_delay_s=0.0,
    )
    assert code == 0
    assert payload["ok"] is True
    assert created_store == {}
    assert len(created_descriptions) == 3
    assert tc.TRACKER_GCAL_MARKER in created_descriptions[0]
    assert "Scanned " in created_descriptions[1] and "扫描日期：" not in created_descriptions[1] and tc.TRACKER_GCAL_MARKER not in created_descriptions[1]
    assert "扫描日期：" in created_descriptions[2] and "Scanned " not in created_descriptions[2] and tc.TRACKER_GCAL_MARKER not in created_descriptions[2]

    serialized = json.dumps(payload, ensure_ascii=False)
    for secret in (ACCESS_TOKEN, REFRESH_TOKEN, CLIENT_SECRET, PROD_CALENDAR_ID):
        assert secret not in serialized


@pytest.mark.asyncio
async def test_prod_write_roundtrip_recovers_multi_hit_and_refuses_unverified_id_and_retries_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 5:
    1) Create timeout -> runs bounded multiple readbacks (3 attempts) before concluding not created
       (and still exits non-zero);
    2) Unexpected ID returned by create_event whose get_event readback is a foreign event is NEVER deleted;
    3) Multi-hit paginated recovery finds and deletes ALL matching hits across pages;
    4) Delete failure emits sanitized recovery_info and exits non-zero.
    """
    _install_google_creds(monkeypatch)
    probe = _load_probe_module()
    write_row = _make_integration_row(
        scopes=f"{GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS}",
        write_authorized=True,
    )

    @asynccontextmanager
    async def _noop_pool() -> Any:
        yield None

    monkeypatch.setattr(probe, "open_probe_db_pool", _noop_pool)
    monkeypatch.setattr(
        integrations_db,
        "get_connection",
        create_autospec(integrations_db.get_connection, return_value=write_row),
    )
    monkeypatch.setattr(
        tc,
        "ensure_fresh_access_token",
        create_autospec(
            tc.ensure_fresh_access_token,
            return_value=FreshAccessToken(
                access_token=ACCESS_TOKEN,
                provider="google",
                service="calendar",
                oauth_client_id=CLIENT_ID,
                provider_account_id=PROD_GOOGLE_SUB,
                auth_epoch=1,
                token_generation=1,
                granted_scopes=write_row.granted_scopes,
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                preferences=dict(write_row.preferences),
            ),
        ),
    )

    async def _bridge_info() -> dict[str, Any]:
        return {
            "ok": True,
            "gcal_backend": "legacy_gws",
            "calendar_id": PROD_CALENDAR_ID,
            "host_gws_account": "owner@example.test",
        }

    # Subtest A: Unexpected ID returned on legacy_en create (foreign event on get_event) MUST NOT be deleted,
    # AND create timeout on canonical event triggers 3 bounded readback attempts!
    deleted_ids: list[str] = []
    list_queries_by_token: dict[str, int] = {}
    foreign_event = {
        "id": "ev-foreign-999",
        "summary": "Personal Dentist Appointment",
        "description": "Not a tracker event",
        "start": {"dateTime": "2026-11-16T08:30:00", "timeZone": "America/New_York"},
        "end": {"dateTime": "2026-11-16T09:00:00", "timeZone": "America/New_York"},
    }
    zh_store: dict[str, dict[str, Any]] = {}
    create_count = 0

    async def _guard_mcp(*, access_token: str, tool_name: str, arguments: Mapping[str, Any], **_kw: Any) -> dict[str, Any]:
        nonlocal create_count
        _ = access_token
        if tool_name == "create_event":
            create_count += 1
            if create_count == 1:
                # Canonical create times out and nothing was created
                raise GoogleCalendarAPIError("gateway timeout", status_code=504, error_code="timeout")
            if create_count == 2:
                # Legacy EN returns an UNEXPECTED foreign event ID!
                return {"event": {"id": "ev-foreign-999"}}
            # Legacy ZH creates TWO duplicate hits for the same marker across 2 pages!
            for idx in (1, 2):
                eid = f"ev-zh-dup-{idx}"
                zh_store[eid] = {
                    "id": eid,
                    "summary": arguments["summary"],
                    "description": arguments["description"],
                    "start": {"dateTime": arguments["startTime"], "timeZone": "America/New_York"},
                    "end": {"dateTime": arguments["endTime"], "timeZone": "America/New_York"},
                }
            # Simulate uncertain create response (missing ID) so paginated multi-hit recovery runs!
            return {"event": {}}
        if tool_name == "list_events":
            q = str(arguments.get("fullText") or "")
            list_queries_by_token[q] = list_queries_by_token.get(q, 0) + 1
            if q.endswith("-LZH"):
                # Return across 2 pages to verify paginated multi-hit recovery!
                tok = arguments.get("pageToken")
                vals = list(zh_store.values())
                if not tok and len(vals) >= 2:
                    return {"events": [vals[0]], "nextPageToken": "p2-zh"}
                if tok == "p2-zh" and len(vals) >= 2:
                    return {"events": [vals[1]]}
                return {"events": vals}
            return {"events": []}
        if tool_name == "get_event":
            eid = str(arguments["eventId"])
            if eid == "ev-foreign-999":
                return {"event": foreign_event}
            if eid in zh_store:
                return {"event": zh_store[eid]}
            raise GoogleCalendarAPIError("not found", status_code=404, error_code="404")
        if tool_name == "delete_event":
            eid = str(arguments["eventId"])
            deleted_ids.append(eid)
            zh_store.pop(eid, None)
            return {"deleted": True}
        return {}

    mcp_guard = create_autospec(GoogleCalendarMCPClient, instance=True)
    mcp_guard.call_mcp_tool.side_effect = _guard_mcp

    code, payload = await probe.run_prod_write_roundtrip(
        owner_id=OWNER_ID,
        bridge_runtime_resolver=create_autospec(_bridge_info, side_effect=_bridge_info),
        google_client=mcp_guard,
        now_et=datetime(2026, 11, 14, 9, 0, tzinfo=ZoneInfo("America/New_York")),
        uncertain_create_readback_attempts=3,
        uncertain_create_retry_delay_s=0.0,
    )
    assert code == 1
    assert payload["ok"] is False
    # Foreign event ID was NEVER passed to delete_event!
    assert "ev-foreign-999" not in deleted_ids
    # Both multi-hit duplicates across 2 pages WERE recovered and deleted!
    assert "ev-zh-dup-1" in deleted_ids and "ev-zh-dup-2" in deleted_ids
    assert zh_store == {}
    # Create timeout triggered 3 bounded readback searches for the NEW marker!
    new_queries = [cnt for tok, cnt in list_queries_by_token.items() if tok.endswith("-NEW")]
    assert new_queries and new_queries[0] >= 3

    # Subtest B: Uncertain recovery (truncated list_events) MUST fail non-zero with sanitized recovery_info!
    async def _trunc_mcp(*, access_token: str, tool_name: str, arguments: Mapping[str, Any], **_kw: Any) -> dict[str, Any]:
        _ = (access_token, arguments)
        if tool_name == "create_event":
            raise GoogleCalendarAPIError("timeout", status_code=504, error_code="timeout")
        if tool_name == "list_events":
            return {"events": [], "nextPageToken": "always-more"}
        return {}

    mcp_trunc = create_autospec(GoogleCalendarMCPClient, instance=True)
    mcp_trunc.call_mcp_tool.side_effect = _trunc_mcp
    code_t, payload_t = await probe.run_prod_write_roundtrip(
        owner_id=OWNER_ID,
        bridge_runtime_resolver=create_autospec(_bridge_info, side_effect=_bridge_info),
        google_client=mcp_trunc,
        now_et=datetime(2026, 11, 14, 9, 0, tzinfo=ZoneInfo("America/New_York")),
        uncertain_create_readback_attempts=2,
        uncertain_create_retry_delay_s=0.0,
    )
    assert code_t == 1
    assert payload_t["ok"] is False
    assert payload_t["write_roundtrip"]["cleanup_verified"] is False
    assert "recovery_info" in payload_t and len(payload_t["recovery_info"]) >= 1
    serialized_t = json.dumps(payload_t, ensure_ascii=False)
    for secret in (ACCESS_TOKEN, REFRESH_TOKEN, CLIENT_SECRET, PROD_CALENDAR_ID):
        assert secret not in serialized_t


@pytest.mark.asyncio
async def test_prod_write_roundtrip_pins_target_through_executor_and_handles_all_legacy_and_404_410_rules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 4 Items 2 & 3:
    1) Probe pins (oauth_client_id, provider_account_id, auth_epoch, calendar_id) and passes
       pinned_target explicitly to execute_tracker_calendar_official_mcp for ALL 3 samples
       (including both legacy markers — never creating via direct token+MCP call);
    2) If connection/sub-calendar changes mid-roundtrip (e.g. before legacy create or delete),
       executor refuses BEFORE any MCP write call;
    3) All 3 samples run full paginated recovery even when create_event returned a verified ID
       (catching and deleting page-2 duplicate hits on legacy samples too);
    4) Post-delete get_event accepts ONLY explicit 404/410; cancelled or mismatched returned ID
       fails verification with sanitized recovery_info and exit code 1.
    """
    _install_google_creds(monkeypatch)
    probe = _load_probe_module()
    write_row = _make_integration_row(
        scopes=f"{GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS}",
        write_authorized=True,
        auth_epoch=7,
    )

    @asynccontextmanager
    async def _noop_pool() -> Any:
        yield None

    monkeypatch.setattr(probe, "open_probe_db_pool", _noop_pool)

    async def _bridge_info() -> dict[str, Any]:
        return {
            "ok": True,
            "gcal_backend": "legacy_gws",
            "calendar_id": PROD_CALENDAR_ID,
            "host_gws_account": "owner@example.test",
        }

    # Subtest 1: Verify legacy EN & legacy ZH BOTH pass through execute_tracker_calendar_official_mcp
    # with explicit pinned_target, AND a page-2 duplicate created alongside a verified ID is found
    # & deleted, AND explicit HTTP 410 is accepted as deleted!
    pinned_seen: list[tuple[str, Any, bool]] = []
    real_exec = tc.execute_tracker_calendar_official_mcp
    real_get_conn = integrations_db.get_connection

    async def _spy_exec(**kwargs: Any) -> tuple[dict[str, Any], str]:
        pinned_seen.append(
            (
                str(kwargs.get("operation")),
                kwargs.get("pinned_target"),
                bool(kwargs.get("preserve_legacy_description", False)),
            )
        )
        return await real_exec(**kwargs)

    monkeypatch.setattr(tc, "execute_tracker_calendar_official_mcp", _spy_exec)
    monkeypatch.setattr(
        integrations_db,
        "get_connection",
        create_autospec(real_get_conn, return_value=write_row),
    )
    monkeypatch.setattr(
        tc,
        "ensure_fresh_access_token",
        create_autospec(
            tc.ensure_fresh_access_token,
            return_value=FreshAccessToken(
                access_token=ACCESS_TOKEN,
                provider="google",
                service="calendar",
                oauth_client_id=CLIENT_ID,
                provider_account_id=PROD_GOOGLE_SUB,
                auth_epoch=7,
                token_generation=1,
                granted_scopes=write_row.granted_scopes,
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                preferences=dict(write_row.preferences),
            ),
        ),
    )

    store: dict[str, dict[str, Any]] = {}
    deleted_ids: list[str] = []
    create_seq = 0

    async def _dup_legacy_mcp(
        *, access_token: str, tool_name: str, arguments: Mapping[str, Any], **_kw: Any
    ) -> dict[str, Any]:
        nonlocal create_seq
        _ = access_token
        if tool_name == "create_event":
            create_seq += 1
            eid = f"ev-main-{create_seq}"
            ev = {
                "id": eid,
                "summary": arguments["summary"],
                "description": arguments["description"],
                "start": {"dateTime": arguments["startTime"], "timeZone": "America/New_York"},
                "end": {"dateTime": arguments["endTime"], "timeZone": "America/New_York"},
            }
            store[eid] = ev
            # On legacy EN (2nd create), ALSO plant a duplicate hit on page 2 even though
            # create_event returned a valid verifiable ID!
            if create_seq == 2:
                dup_id = "ev-len-dup-p2"
                store[dup_id] = {**ev, "id": dup_id}
            return {"event": ev}
        if tool_name == "list_events":
            q = str(arguments.get("fullText") or "")
            matches = [
                ev
                for ev in store.values()
                if not q or q in ev["summary"] or q in ev["description"]
            ]
            tok = arguments.get("pageToken")
            if not tok and len(matches) >= 2:
                return {"events": [matches[0]], "nextPageToken": "dup-page-2"}
            if tok == "dup-page-2" and len(matches) >= 2:
                return {"events": matches[1:]}
            return {"events": matches}
        if tool_name == "get_event":
            eid = str(arguments["eventId"])
            if eid not in store:
                # Use explicit 410 on duplicate ID and 404 on main IDs
                code_num = 410 if eid == "ev-len-dup-p2" else 404
                raise GoogleCalendarAPIError("gone", status_code=code_num, error_code=str(code_num))
            return {"event": store[eid]}
        if tool_name == "delete_event":
            eid = str(arguments["eventId"])
            deleted_ids.append(eid)
            store.pop(eid, None)
            return {"deleted": True}
        return {}

    mcp_dup = create_autospec(GoogleCalendarMCPClient, instance=True)
    mcp_dup.call_mcp_tool.side_effect = _dup_legacy_mcp

    async def _bridge_get(*, event_id: str) -> dict[str, Any] | None:
        return store.get(event_id)

    code_ok, payload_ok = await probe.run_prod_write_roundtrip(
        owner_id=OWNER_ID,
        bridge_runtime_resolver=create_autospec(_bridge_info, side_effect=_bridge_info),
        google_client=mcp_dup,
        bridge_get_event_fn=create_autospec(_bridge_get, side_effect=_bridge_get),
        now_et=datetime(2026, 11, 14, 9, 0, tzinfo=ZoneInfo("America/New_York")),
        uncertain_create_retry_delay_s=0.0,
    )
    assert code_ok == 0
    assert payload_ok["ok"] is True
    assert store == {}
    # Duplicate on page 2 for legacy EN was discovered and deleted!
    assert "ev-len-dup-p2" in deleted_ids
    # ALL 3 creates went through execute_tracker_calendar_official_mcp with the SAME pinned_target!
    expected_pinned = tc.PinnedTrackerTarget(
        oauth_client_id=CLIENT_ID,
        provider_account_id=PROD_GOOGLE_SUB,
        auth_epoch=7,
        calendar_id=PROD_CALENDAR_ID,
    )
    insert_calls = [entry for entry in pinned_seen if entry[0] == "insert_event"]
    assert len(insert_calls) == 3
    assert all(p == expected_pinned for _op, p, _leg in insert_calls)
    assert [leg for _op, _p, leg in insert_calls] == [False, True, True]
    delete_calls = [entry for entry in pinned_seen if entry[0] == "delete_event"]
    assert len(delete_calls) == 4
    assert all(p == expected_pinned for _op, p, _leg in delete_calls)

    # Subtest 2: Mid-roundtrip sub-calendar rebind (to cal-B) blocks delete BEFORE calling MCP delete!
    monkeypatch.setattr(tc, "execute_tracker_calendar_official_mcp", real_exec)
    rebound_row = _make_integration_row(
        calendar_id="other-cal-b@group.calendar.google.com",
        scopes=f"{GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS}",
        write_authorized=True,
        auth_epoch=7,
    )
    rebound_active = False

    async def _switching_get_conn(*_args: Any, **_kwargs: Any) -> IntegrationRow:
        return rebound_row if rebound_active else write_row

    monkeypatch.setattr(
        integrations_db,
        "get_connection",
        create_autospec(real_get_conn, side_effect=_switching_get_conn),
    )
    cal_b_writes: list[tuple[str, str]] = []
    store2: dict[str, dict[str, Any]] = {}

    async def _rebind_mcp(
        *, access_token: str, tool_name: str, arguments: Mapping[str, Any], **_kw: Any
    ) -> dict[str, Any]:
        nonlocal rebound_active
        _ = access_token
        cal = str(arguments.get("calendarId") or "")
        if tool_name in ("create_event", "delete_event") and cal != PROD_CALENDAR_ID:
            cal_b_writes.append((tool_name, cal))
        if tool_name == "create_event":
            eid = "ev-rebind-1"
            ev = {
                "id": eid,
                "summary": arguments["summary"],
                "description": arguments["description"],
                "start": {"dateTime": arguments["startTime"], "timeZone": "America/New_York"},
                "end": {"dateTime": arguments["endTime"], "timeZone": "America/New_York"},
            }
            store2[eid] = ev
            return {"event": ev}
        if tool_name == "get_event":
            eid = str(arguments["eventId"])
            if eid in store2:
                return {"event": store2[eid]}
            raise GoogleCalendarAPIError("404", status_code=404, error_code="404")
        if tool_name == "list_events":
            # Flip to calendar B right after B2.2 list query, before delete & legacy creates!
            rebound_active = True
            return {"events": list(store2.values())}
        if tool_name == "delete_event":
            cal_b_writes.append((tool_name, cal))
            return {"deleted": True}
        return {}

    mcp_rebind = create_autospec(GoogleCalendarMCPClient, instance=True)
    mcp_rebind.call_mcp_tool.side_effect = _rebind_mcp

    async def _bridge_get2(*, event_id: str) -> dict[str, Any] | None:
        return store2.get(event_id)

    code_rb, payload_rb = await probe.run_prod_write_roundtrip(
        owner_id=OWNER_ID,
        bridge_runtime_resolver=create_autospec(_bridge_info, side_effect=_bridge_info),
        google_client=mcp_rebind,
        bridge_get_event_fn=create_autospec(_bridge_get2, side_effect=_bridge_get2),
        now_et=datetime(2026, 11, 14, 9, 0, tzinfo=ZoneInfo("America/New_York")),
        uncertain_create_retry_delay_s=0.0,
    )
    assert code_rb == 1
    assert payload_rb["ok"] is False
    assert cal_b_writes == [], "Executor must refuse all writes/deletes when pinned calendar changes!"
    assert "recovery_info" in payload_rb

    # Subtest 3: Post-delete get_event returning status='cancelled' OR a different event ID
    # MUST BOTH fail confirmation (only explicit 404/410 counts as deleted)!
    monkeypatch.setattr(
        integrations_db,
        "get_connection",
        create_autospec(real_get_conn, return_value=write_row),
    )

    for anomaly_mode, expected_reason in (
        ("cancelled", "cancelled_not_404_410"),
        ("wrong_id", "get_event_id_mismatch"),
    ):
        anom_store: dict[str, dict[str, Any]] = {}
        deleted_set: set[str] = set()

        async def _anom_mcp(
            *,
            access_token: str,
            tool_name: str,
            arguments: Mapping[str, Any],
            _mode: str = anomaly_mode,
            _store: dict[str, dict[str, Any]] = anom_store,
            _deleted: set[str] = deleted_set,
            **_kw: Any,
        ) -> dict[str, Any]:
            _ = access_token
            if tool_name == "create_event":
                eid = f"ev-anom-{len(_store) + len(_deleted) + 1}"
                ev = {
                    "id": eid,
                    "summary": arguments["summary"],
                    "description": arguments["description"],
                    "start": {"dateTime": arguments["startTime"], "timeZone": "America/New_York"},
                    "end": {"dateTime": arguments["endTime"], "timeZone": "America/New_York"},
                }
                _store[eid] = ev
                return {"event": ev}
            if tool_name == "list_events":
                q = str(arguments.get("fullText") or "")
                return {
                    "events": [
                        ev
                        for ev in _store.values()
                        if not q or q in ev["summary"] or q in ev["description"]
                    ]
                }
            if tool_name == "get_event":
                eid = str(arguments["eventId"])
                if eid in _store:
                    return {"event": _store[eid]}
                if eid in _deleted:
                    if _mode == "cancelled":
                        return {"event": {"id": eid, "status": "cancelled", "summary": "Deleted"}}
                    return {"event": {"id": "ev-completely-different-999", "summary": "Other"}}
                raise GoogleCalendarAPIError("404", status_code=404, error_code="404")
            if tool_name == "delete_event":
                eid = str(arguments["eventId"])
                _store.pop(eid, None)
                _deleted.add(eid)
                return {"deleted": True}
            return {}

        mcp_anom = create_autospec(GoogleCalendarMCPClient, instance=True)
        mcp_anom.call_mcp_tool.side_effect = _anom_mcp

        async def _bridge_get_anom(
            *, event_id: str, _store: dict[str, dict[str, Any]] = anom_store
        ) -> dict[str, Any] | None:
            return _store.get(event_id)

        code_a, payload_a = await probe.run_prod_write_roundtrip(
            owner_id=OWNER_ID,
            bridge_runtime_resolver=create_autospec(_bridge_info, side_effect=_bridge_info),
            google_client=mcp_anom,
            bridge_get_event_fn=create_autospec(_bridge_get_anom, side_effect=_bridge_get_anom),
            now_et=datetime(2026, 11, 14, 9, 0, tzinfo=ZoneInfo("America/New_York")),
            uncertain_create_retry_delay_s=0.0,
        )
        assert code_a == 1
        assert payload_a["ok"] is False
        assert payload_a["write_roundtrip"]["cleanup_verified"] is False
        assert "recovery_info" in payload_a and len(payload_a["recovery_info"]) >= 1
        assert any(expected_reason in str(c.get("reason") or "") for c in payload_a["checks"])
        ser_a = json.dumps(payload_a, ensure_ascii=False)
        for secret in (ACCESS_TOKEN, REFRESH_TOKEN, CLIENT_SECRET, PROD_CALENDAR_ID):
            assert secret not in ser_a


# ---------------------------------------------------------------------------
# 7. Item 1 & Item 6: richard_earnings.py dry-run & apply --dry-run (no write, no reconcile)
# ---------------------------------------------------------------------------


def test_richard_earnings_dry_run_and_apply_dry_run_do_not_write(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    skill = _load_earnings_skill_module()
    calls: list[dict[str, Any]] = []

    def _fake_call_research(**kwargs: Any) -> dict[str, Any]:
        calls.append(dict(kwargs))
        if kwargs.get("operation") == "health_check":
            return {
                "ok": True,
                "status": "ok",
                "data": {"calendar_ok": True, "backend": "official_mcp"},
                "_declared_sources": [],
            }
        return {
            "ok": True,
            "status": "ok",
            "data": {"events": [], "event_count": 0},
            "_declared_sources": [{"route": "gcal"}],
        }

    monkeypatch.setattr(
        skill,
        "call_research",
        create_autospec(skill.call_research, side_effect=_fake_call_research),
    )

    cov_file = tmp_path / "state" / "watchlist_input" / "owner_coverage.yaml"
    cov_file.parent.mkdir(parents=True, exist_ok=True)
    cov_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "companies": [
                    {"ticker": "AFRM", "name": "Affirm", "tier": "core", "earnings": {"group": "A"}},
                ],
            }
        ),
        encoding="utf-8",
    )

    args = skill._build_parser().parse_args(["--workspace-dir", str(tmp_path), "--coverage-file", str(cov_file), "--json", "dry-run"])
    out = skill.cmd_dry_run(args)
    assert out["ok"] is True
    assert out["mode"] == "dry_run"
    assert out["calendar_ok"] is True
    assert out["list_events_ok"] is True
    assert out["declared_sources_present"] is True
    assert out["backend"] == "official_mcp"
    assert [c["operation"] for c in calls] == ["health_check", "list_events"]

    wl_dir = tmp_path / "state" / "richard-earnings"
    wl_dir.mkdir(parents=True)
    wl_file = wl_dir / "watchlist.json"
    orig_bytes = json.dumps({"confirmed": [], "pending": [], "reported": []}).encode("utf-8")
    wl_file.write_bytes(orig_bytes)
    args_apply = skill._build_parser().parse_args(
        ["--workspace-dir", str(tmp_path), "--coverage-file", str(cov_file), "--json", "apply", "--dry-run"]
    )
    assert args_apply.dry_run is True
    res_apply = skill.cmd_apply(args_apply)
    assert res_apply["mode"] == "dry_run"
    assert wl_file.read_bytes() == orig_bytes

    # Round 4 Item 5: self-test --expect-backend verifies actual channel returned by health_check
    args_ok = skill._build_parser().parse_args(
        ["--workspace-dir", str(tmp_path), "--coverage-file", str(cov_file), "--json", "self-test", "--expect-backend", "official_mcp"]
    )
    st_ok = skill.cmd_self_test(args_ok)
    assert st_ok["ok"] is True
    assert st_ok["backend"] == "official_mcp"
    assert st_ok["expected_backend"] == "official_mcp"
    assert st_ok["backend_matched"] is True

    args_mismatch = skill._build_parser().parse_args(
        ["--workspace-dir", str(tmp_path), "--coverage-file", str(cov_file), "--json", "self-test", "--expect-backend", "legacy_gws"]
    )
    st_bad = skill.cmd_self_test(args_mismatch)
    assert st_bad["ok"] is False
    assert st_bad["backend"] == "official_mcp"
    assert st_bad["expected_backend"] == "legacy_gws"
    assert st_bad["backend_matched"] is False


# ---------------------------------------------------------------------------
# 8. Item 7: Atomic preference patch + executor identity/epoch binding under concurrent downgrade
# ---------------------------------------------------------------------------


def test_patch_tracker_calendar_id_atomic_and_rejects_epoch_race_and_non_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_google_creds(monkeypatch)
    owner_row = _make_integration_row(user_id=OWNER_ID, calendar_id="", write_authorized=True, auth_epoch=5)
    # Simulate DB returning a row where concurrent downgrade set tracker_calendar_write_authorized=False!
    updated_row = _make_integration_row(
        user_id=OWNER_ID,
        calendar_id=PROD_CALENDAR_ID,
        write_authorized=False,
        auth_epoch=5,
    )

    monkeypatch.setattr(
        integrations_db,
        "get_connection",
        create_autospec(integrations_db.get_connection, return_value=owner_row),
    )
    patch_spy = create_autospec(integrations_db.patch_connection_preferences, return_value=updated_row)
    monkeypatch.setattr(integrations_db, "patch_connection_preferences", patch_spy)

    # 1. Owner succeeds via atomic patch_connection_preferences passing ONLY tracker_calendar_id
    #    (never rewriting tracker_calendar_write_authorized!) and fenced on auth_epoch=5.
    owner_client = TestClient(_make_integrations_app(OWNER_ID))
    resp_ok = owner_client.patch(
        "/api/v1/dalton/integrations/google/calendar",
        json={"tracker_calendar_id": f"  {PROD_CALENDAR_ID}  "},
    )
    assert resp_ok.status_code == 200
    assert resp_ok.json()["connection"]["preferences"]["tracker_calendar_id"] == PROD_CALENDAR_ID
    assert resp_ok.json()["connection"]["preferences"]["tracker_calendar_write_authorized"] is False
    assert patch_spy.await_count == 1
    call_kw = patch_spy.call_args.kwargs
    assert call_kw["patch"] == {"tracker_calendar_id": PROD_CALENDAR_ID}
    assert "tracker_calendar_write_authorized" not in call_kw["patch"]
    assert call_kw["expected_auth_epoch"] == 5
    assert call_kw["expected_oauth_client_id"] == owner_row.oauth_client_id
    assert call_kw["expected_provider_account_id"] == owner_row.provider_account_id

    # 2. Concurrent auth_epoch bump causes patch_connection_preferences to return None -> 409!
    patch_spy.return_value = None
    resp_conflict = owner_client.patch(
        "/api/v1/dalton/integrations/google/calendar",
        json={"tracker_calendar_id": PROD_CALENDAR_ID},
    )
    assert resp_conflict.status_code == 409
    assert resp_conflict.json()["code"] == "integration_epoch_revoked"

    # 3. Non-owner gets 403
    other_row = _make_integration_row(user_id=OTHER_USER_ID, calendar_id="")
    integrations_db.get_connection.return_value = other_row  # type: ignore[attr-defined]
    other_client = TestClient(_make_integrations_app(OTHER_USER_ID))
    resp_denied = other_client.patch(
        "/api/v1/dalton/integrations/google/calendar",
        json={"tracker_calendar_id": PROD_CALENDAR_ID},
    )
    assert resp_denied.status_code == 403
    assert resp_denied.json()["code"] == "tracker_calendar_write_owner_only"


@pytest.mark.asyncio
async def test_executor_blocks_write_on_concurrent_downgrade_or_epoch_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 7: Executor binds token, write bit, and sub-calendar to the SAME (client, sub, auth_epoch)."""
    _install_google_creds(monkeypatch)
    pre_row = _make_integration_row(
        scopes=f"{GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS}",
        write_authorized=True,
        auth_epoch=5,
    )
    # Concurrent downgrade flipped tracker_calendar_write_authorized to False on same epoch
    downgraded_row = _make_integration_row(
        scopes=f"{GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS}",
        write_authorized=False,
        auth_epoch=5,
    )
    get_conn_mock = create_autospec(
        integrations_db.get_connection,
        side_effect=[pre_row, downgraded_row],
    )
    monkeypatch.setattr(integrations_db, "get_connection", get_conn_mock)
    monkeypatch.setattr(
        tc,
        "ensure_fresh_access_token",
        create_autospec(
            tc.ensure_fresh_access_token,
            return_value=FreshAccessToken(
                access_token=ACCESS_TOKEN,
                provider="google",
                service="calendar",
                oauth_client_id=CLIENT_ID,
                provider_account_id=PROD_GOOGLE_SUB,
                auth_epoch=5,
                token_generation=2,
                granted_scopes=pre_row.granted_scopes,
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                preferences=dict(downgraded_row.preferences),
            ),
        ),
    )
    mcp = create_autospec(GoogleCalendarMCPClient, instance=True)

    payload_down, _ = await tc.execute_tracker_calendar_official_mcp(
        owner_id=OWNER_ID,
        operation="delete_event",
        arguments={"event_id": "evt12345"},
        google_client=mcp,
    )
    assert payload_down["ok"] is False
    assert payload_down["status"] == tc.TRACKER_WRITE_SCOPE_MISSING_CODE
    assert mcp.call_mcp_tool.await_count == 0

    # Concurrent epoch bump (token is epoch 5, post-refresh bound row is epoch 6) -> integration_epoch_revoked!
    bumped_row = _make_integration_row(
        scopes=f"{GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS}",
        write_authorized=True,
        auth_epoch=6,
    )
    get_conn_mock.side_effect = [pre_row, bumped_row]
    payload_epoch, _ = await tc.execute_tracker_calendar_official_mcp(
        owner_id=OWNER_ID,
        operation="delete_event",
        arguments={"event_id": "evt12345"},
        google_client=mcp,
    )
    assert payload_epoch["ok"] is False
    assert payload_epoch["status"] == "integration_epoch_revoked"
    assert mcp.call_mcp_tool.await_count == 0

    # Round 4 Item 2: Explicit pinned_target mismatch (calendar or account or epoch) rejects
    # BEFORE any token refresh or MCP call!
    get_conn_mock.side_effect = None
    get_conn_mock.return_value = pre_row
    tc.ensure_fresh_access_token.reset_mock()  # type: ignore[attr-defined]
    wrong_cal_pin = tc.PinnedTrackerTarget(
        oauth_client_id=CLIENT_ID,
        provider_account_id=PROD_GOOGLE_SUB,
        auth_epoch=5,
        calendar_id="different-calendar@group.calendar.google.com",
    )
    payload_pin_cal, _ = await tc.execute_tracker_calendar_official_mcp(
        owner_id=OWNER_ID,
        operation="delete_event",
        arguments={"event_id": "evt12345"},
        google_client=mcp,
        pinned_target=wrong_cal_pin,
    )
    assert payload_pin_cal["ok"] is False
    assert payload_pin_cal["status"] == "pinned_target_mismatch"
    assert tc.ensure_fresh_access_token.await_count == 0  # type: ignore[attr-defined]
    assert mcp.call_mcp_tool.await_count == 0

    wrong_sub_pin = tc.PinnedTrackerTarget(
        oauth_client_id=CLIENT_ID,
        provider_account_id="sub-other-account",
        auth_epoch=5,
        calendar_id=PROD_CALENDAR_ID,
    )
    payload_pin_sub, _ = await tc.execute_tracker_calendar_official_mcp(
        owner_id=OWNER_ID,
        operation="insert_event",
        arguments={
            "summary": "NVIDIA (NVDA) Earnings — Q4 [AMC]",
            "description": "Scanned 2026-11-28",
            "start": {"dateTime": "2026-12-01T08:00:00", "timeZone": "America/New_York"},
            "end": {"dateTime": "2026-12-01T08:30:00", "timeZone": "America/New_York"},
        },
        google_client=mcp,
        pinned_target=wrong_sub_pin,
        preserve_legacy_description=True,
    )
    assert payload_pin_sub["ok"] is False
    assert payload_pin_sub["status"] == "pinned_target_mismatch"
    assert tc.ensure_fresh_access_token.await_count == 0  # type: ignore[attr-defined]
    assert mcp.call_mcp_tool.await_count == 0


# ---------------------------------------------------------------------------
# 8b. Round 4 Items 1 & 5: OPERATIONS.md manual Stage A drill, manual post-disconnect
#     cleanup, standalone legacy_gws rollback smoke, and safe token input
# ---------------------------------------------------------------------------


def test_operations_runbook_manual_stage_a_smoke_and_safe_token_input() -> None:
    ops_text = (REPO_ROOT / "docs" / "dalton" / "OPERATIONS.md").read_text(encoding="utf-8")
    sec8 = ops_text[ops_text.index("## 8. 财报日历切换到 Google 官方接口") :]
    assert "calendar-purge-drill" not in sec8
    assert "channel-drill" not in sec8
    assert "reconcile_purged" not in sec8
    assert "--json reconcile" not in sec8
    assert "/tmp/owner_auth.curl" not in sec8
    assert "/tmp/admin_auth.curl" not in sec8
    assert "read -r -s" in sec8
    assert "curl -fsS -K -" in sec8
    assert "umask 077 && mktemp" in sec8
    assert "trap 'rm -f" in sec8
    assert "人工清理演练" in sec8
    assert "财报属主断开后的人工清理" in sec8
    assert "--legacy-only" in sec8
    assert "self-test --expect-backend legacy_gws" in sec8
    # Round 5 Items 2, 3, 4:
    assert "needs_reauth" in sec8
    assert "invalid_grant" in sec8
    assert "_tracker_context" in sec8
    assert "仅移除该笔已核对的工作区事件引用" in sec8
    assert "阶段 B3（切流前隔离测试栈官方通道技能自检与受控干跑）" in sec8
    assert "第 4 步——暂停窗口内执行生产 B3 通道冒烟核验" in sec8

    # Round 5 Item 5: design doc aligned to pending ledger + manual drill referencing OPERATIONS.md §8.6
    design_text = (
        REPO_ROOT / "docs" / "dalton" / "features" / "google-workspace-official.md"
    ).read_text(encoding="utf-8")
    assert "calendar-purge-drill" not in design_text
    assert "OPERATIONS.md" in design_text
    assert "§8.6" in design_text


# ---------------------------------------------------------------------------
# 8c. Round 5 Item 1: Re-read connection right before delete_event (disconnect /
#     rebind / write-permission revocation during get_event -> ZERO deletes)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mutation_kind",
    [
        "disconnect_deleted",
        "disconnect_pending_status",
        "rebind_calendar",
        "rebind_account_and_epoch",
        "revoke_write_flag",
        "revoke_write_scope",
    ],
)
async def test_delete_event_rereads_connection_after_get_event_and_aborts_on_change(
    monkeypatch: pytest.MonkeyPatch,
    mutation_kind: str,
) -> None:
    """Round 5 Item 1: Changing connection state (disconnect, rebind, or write revocation)
    WHILE ``get_event`` is in flight MUST abort before ``delete_event`` with ZERO deletes
    and report ``连接已变化``.
    """
    _install_google_creds(monkeypatch)
    write_scopes = f"{GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS}"
    ro_scopes = f"{GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS_RO}"
    initial_row = _make_integration_row(
        scopes=write_scopes,
        write_authorized=True,
        auth_epoch=7,
    )
    pinned = tc.PinnedTrackerTarget(
        oauth_client_id=CLIENT_ID,
        provider_account_id=PROD_GOOGLE_SUB,
        auth_epoch=7,
        calendar_id=PROD_CALENDAR_ID,
    )

    state: dict[str, Any] = {"row": initial_row, "get_conn_calls": 0}

    async def _live_get_connection(*_args: Any, **_kwargs: Any) -> IntegrationRow | None:
        state["get_conn_calls"] += 1
        return state["row"]

    monkeypatch.setattr(
        integrations_db,
        "get_connection",
        create_autospec(integrations_db.get_connection, side_effect=_live_get_connection),
    )
    monkeypatch.setattr(
        tc,
        "ensure_fresh_access_token",
        create_autospec(
            tc.ensure_fresh_access_token,
            return_value=FreshAccessToken(
                access_token=ACCESS_TOKEN,
                provider="google",
                service="calendar",
                oauth_client_id=CLIENT_ID,
                provider_account_id=PROD_GOOGLE_SUB,
                auth_epoch=7,
                token_generation=2,
                granted_scopes=write_scopes,
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                preferences=dict(initial_row.preferences),
            ),
        ),
    )

    mcp_calls: list[str] = []

    async def _call_mcp_tool(
        *,
        access_token: str,
        tool_name: str,
        arguments: dict[str, Any],
        **_kw: Any,
    ) -> dict[str, Any]:
        mcp_calls.append(tool_name)
        if tool_name == "get_event":
            # Mutate the live connection DURING get_event!
            if mutation_kind == "disconnect_deleted":
                state["row"] = None
            elif mutation_kind == "disconnect_pending_status":
                state["row"] = _make_integration_row(
                    scopes=write_scopes,
                    write_authorized=True,
                    auth_epoch=7,
                    status=IntegrationStatus.DISCONNECT_PENDING,
                )
            elif mutation_kind == "rebind_calendar":
                state["row"] = _make_integration_row(
                    scopes=write_scopes,
                    write_authorized=True,
                    auth_epoch=7,
                    calendar_id="rebound-other@group.calendar.google.com",
                )
            elif mutation_kind == "rebind_account_and_epoch":
                state["row"] = _make_integration_row(
                    scopes=write_scopes,
                    write_authorized=True,
                    auth_epoch=8,
                    sub="sub-switched-account",
                )
            elif mutation_kind == "revoke_write_flag":
                state["row"] = _make_integration_row(
                    scopes=write_scopes,
                    write_authorized=False,
                    auth_epoch=7,
                )
            elif mutation_kind == "revoke_write_scope":
                state["row"] = _make_integration_row(
                    scopes=ro_scopes,
                    write_authorized=True,
                    auth_epoch=7,
                )
            return {
                "id": arguments["eventId"],
                "summary": "Dalton Probe (PROBE) Earnings — [PROBE-abc12345] [BMO]",
                "description": f"body\n{tc.TRACKER_GCAL_MARKER}",
                "start": {"dateTime": "2026-12-01T08:00:00-05:00"},
                "end": {"dateTime": "2026-12-01T08:30:00-05:00"},
            }
        raise AssertionError(f"Unexpected MCP call after connection change: {tool_name}")

    mcp = create_autospec(GoogleCalendarMCPClient, instance=True)
    mcp.call_mcp_tool.side_effect = _call_mcp_tool

    payload, cal_out = await tc.execute_tracker_calendar_official_mcp(
        owner_id=OWNER_ID,
        operation="delete_event",
        arguments={"event_id": "evtprobe12345"},
        google_client=mcp,
        pinned_target=pinned,
        expected_summary_marker="[PROBE-abc12345]",
        expected_description_marker=tc.TRACKER_GCAL_MARKER,
    )
    assert payload["ok"] is False
    assert payload["status"] == "connection_changed"
    assert "连接已变化" in payload["hint"]
    assert cal_out == ""
    assert mcp_calls == ["get_event"]
    assert "delete_event" not in mcp_calls
    assert state["get_conn_calls"] == 3  # pre-refresh, post-refresh, pre-delete
    assert ACCESS_TOKEN not in json.dumps(payload, ensure_ascii=False)


# ---------------------------------------------------------------------------
# 8d. Round 5 Item 2: Disconnect ledger records historical tracker_calendar_id
#     from connection preferences (independent of current .env)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_disconnect_ledger_records_historical_tracker_calendar_id_without_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 5 Item 2:
    1) ``_lock_and_register_phase1_tx`` / ``begin_disconnect`` /
       ``begin_disconnect_all_services`` / ``replace_connection_for_account_switch`` record
       the disconnected row's ``preferences['tracker_calendar_id']`` into
       ``purged_max_turn_by_thread['_tracker_context']`` without consulting ``.env``;
    2) Returned ``affected`` thread map and ``_resolve_thread_ranges`` ignore
       ``_tracker_context`` cleanly;
    3) Missing ``preferences['tracker_calendar_id']`` leaves ``ledger.tracker_calendar_id``
       as ``None`` even when ``DALTON_GCAL_CALENDAR_ID`` is set in ``.env``.
    """
    from src.dalton.services import user_integrations_lifecycle as lc_svc

    monkeypatch.setenv("DALTON_GCAL_CALENDAR_ID", "env-current-cal@group.calendar.google.com")
    hist_cal = "historical-rebound-cal@group.calendar.google.com"
    tid = str(uuid4())

    # 1) Direct extraction never consults .env
    assert (
        lc_svc._extract_disconnected_tracker_calendar_id(
            provider="google",
            service="calendar",
            preferences={"tracker_calendar_id": hist_cal},
        )
        == hist_cal
    )
    assert (
        lc_svc._extract_disconnected_tracker_calendar_id(
            provider="google",
            service="calendar",
            preferences={},
        )
        is None
    )
    assert (
        lc_svc._extract_disconnected_tracker_calendar_id(
            provider="google",
            service="mail",
            preferences={"tracker_calendar_id": hist_cal},
        )
        is None
    )

    # 2) _lock_and_register_phase1_tx persists _tracker_context to insert_purge_ledger
    #    while keeping returned affected thread map pure
    captured_ledgers: list[dict[str, Any]] = []

    def _build_ledger_row(kwargs: dict[str, Any]) -> PurgeLedgerRow:
        now = datetime.now(UTC)
        return PurgeLedgerRow(
            purge_id=str(kwargs["purge_id"]),
            user_id=str(kwargs["user_id"]),
            provider=str(kwargs["provider"]),
            service=kwargs["service"],
            oauth_client_id=str(kwargs["oauth_client_id"]),
            provider_account_id=str(kwargs["provider_account_id"]),
            auth_epoch_upto=int(kwargs["auth_epoch_upto"]),
            trigger_reason=str(kwargs["trigger_reason"]),
            local_purge_status=LocalPurgeStatus(kwargs["local_purge_status"]),
            purged_max_turn_by_thread=dict(kwargs["purged_max_turn_by_thread"]),
            tracker_reconcile_needed=bool(kwargs.get("tracker_reconcile_needed", False)),
            local_completed_at=None,
            remote_revoke_status=RemoteRevokeStatus(kwargs["remote_revoke_status"]),
            has_revoke_token=False,
            retry_count=0,
            next_retry_at=None,
            last_remote_error=None,
            remote_completed_at=None,
            disconnected_at=now,
            completed_at=None,
        )

    async def _fake_insert_ledger(**kwargs: Any) -> PurgeLedgerRow:
        captured_ledgers.append(kwargs)
        return _build_ledger_row(kwargs)

    monkeypatch.setattr(
        integrations_db,
        "insert_purge_ledger",
        create_autospec(integrations_db.insert_purge_ledger, side_effect=_fake_insert_ledger),
    )

    class _FakePhase1Cursor:
        def __init__(self) -> None:
            self._sql = ""

        async def __aenter__(self) -> _FakePhase1Cursor:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def execute(self, sql: str, _params: Any = None) -> None:
            self._sql = sql

        async def fetchall(self) -> list[dict[str, Any]]:
            if "FROM dalton_thread_integration_touches" in self._sql:
                return [{"thread_id": tid, "first_touched_turn_index": 2, "max_touched_turn_index": 4}]
            return []

        async def fetchone(self) -> dict[str, Any] | None:
            if "FROM conversation_threads" in self._sql:
                return {"personal_purged_turn_ranges": [], "metadata": {}}
            if "AS max_turn" in self._sql:
                return {"max_turn": 5}
            return None

    class _FakePhase1Conn:
        def cursor(self, **_kw: Any) -> _FakePhase1Cursor:
            return _FakePhase1Cursor()

    _, affected = await lc_svc._lock_and_register_phase1_tx(
        _FakePhase1Conn(),
        user_id=OWNER_ID,
        provider="google",
        service="calendar",
        oauth_client_id=CLIENT_ID,
        provider_account_id=PROD_GOOGLE_SUB,
        auth_epoch_upto=9,
        trigger_reason=TriggerReason.USER_DISCONNECT,
        remote_revoke_status=RemoteRevokeStatus.NOT_APPLICABLE,
        encrypted_revoke_token=None,
        tracker_calendar_id=hist_cal,
    )
    assert affected == {tid: {"min_turn": 2, "max_turn": 5}}
    assert integrations_db.TRACKER_CONTEXT_LEDGER_KEY not in affected
    assert len(captured_ledgers) == 1
    stored_map = captured_ledgers[0]["purged_max_turn_by_thread"]
    assert stored_map[integrations_db.TRACKER_CONTEXT_LEDGER_KEY] == {
        "tracker_calendar_id": hist_cal
    }

    # 3) PurgeLedgerRow.tracker_calendar_id reads historical binding; _resolve_thread_ranges
    #    ignores _tracker_context completely
    ledger_with_cal = _build_ledger_row(captured_ledgers[0])
    assert ledger_with_cal.tracker_calendar_id == hist_cal

    class _EmptyTouchesCursor:
        async def __aenter__(self) -> _EmptyTouchesCursor:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def execute(self, _sql: str, _params: Any = None) -> None:
            return None

        async def fetchall(self) -> list[dict[str, Any]]:
            return []

    class _EmptyTouchesConn:
        def cursor(self, **_kw: Any) -> _EmptyTouchesCursor:
            return _EmptyTouchesCursor()

    @asynccontextmanager
    async def _fake_get_db() -> Any:
        yield _EmptyTouchesConn()

    monkeypatch.setattr(data_purge_svc, "get_db_connection", _fake_get_db)
    resolved = await data_purge_svc._resolve_thread_ranges(ledger_with_cal)
    assert resolved == {tid: (2, 5)}
    assert integrations_db.TRACKER_CONTEXT_LEDGER_KEY not in resolved

    # 4) Without tracker_calendar_id on preferences, ledger omits _tracker_context (never reads .env)
    _, affected_no_cal = await lc_svc._lock_and_register_phase1_tx(
        _FakePhase1Conn(),
        user_id=OWNER_ID,
        provider="google",
        service="calendar",
        oauth_client_id=CLIENT_ID,
        provider_account_id=PROD_GOOGLE_SUB,
        auth_epoch_upto=10,
        trigger_reason=TriggerReason.USER_DISCONNECT,
        remote_revoke_status=RemoteRevokeStatus.NOT_APPLICABLE,
        encrypted_revoke_token=None,
        tracker_calendar_id=None,
    )
    assert affected_no_cal == {tid: {"min_turn": 2, "max_turn": 5}}
    ledger_without_cal = _build_ledger_row(captured_ledgers[1])
    assert integrations_db.TRACKER_CONTEXT_LEDGER_KEY not in ledger_without_cal.purged_max_turn_by_thread
    assert ledger_without_cal.tracker_calendar_id is None

    # 5) End-to-end begin_disconnect selects preferences and writes historical tracker_calendar_id
    disconnect_select_sqls: list[str] = []

    class _FakeDisconnectCursor:
        def __init__(self) -> None:
            self._sql = ""

        async def __aenter__(self) -> _FakeDisconnectCursor:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def execute(self, sql: str, _params: Any = None) -> None:
            self._sql = sql
            if "FROM dalton_user_integrations" in sql and "FOR UPDATE" in sql:
                disconnect_select_sqls.append(sql)

        async def fetchone(self) -> dict[str, Any] | None:
            if "FROM dalton_user_integrations" in self._sql:
                return {
                    "user_id": OWNER_ID,
                    "provider": "google",
                    "service": "calendar",
                    "oauth_client_id": CLIENT_ID,
                    "provider_account_id": PROD_GOOGLE_SUB,
                    "auth_epoch": 11,
                    "token_generation": 1,
                    "access_token": None,
                    "refresh_token": None,
                    "status": "connected",
                    "preferences": {"tracker_calendar_id": hist_cal},
                }
            return None

        async def fetchall(self) -> list[dict[str, Any]]:
            return []

    class _FakeDisconnectConn:
        def cursor(self, **_kw: Any) -> _FakeDisconnectCursor:
            return _FakeDisconnectCursor()

        async def execute(self, _sql: str, _params: Any = None) -> None:
            return None

        @asynccontextmanager
        async def transaction(self) -> Any:
            yield None

    @asynccontextmanager
    async def _fake_lc_db() -> Any:
        yield _FakeDisconnectConn()

    monkeypatch.setattr(lc_svc, "get_db_connection", _fake_lc_db)
    monkeypatch.setattr(
        integrations_db,
        "get_connection",
        create_autospec(
            integrations_db.get_connection,
            return_value=_make_integration_row(calendar_id=hist_cal, auth_epoch=11),
        ),
    )
    monkeypatch.setattr(
        integrations_db,
        "list_pending_confirmations_for_user_provider",
        create_autospec(integrations_db.list_pending_confirmations_for_user_provider, return_value=[]),
    )
    monkeypatch.setattr(
        integrations_db,
        "void_oauth_states_for_user_provider",
        create_autospec(integrations_db.void_oauth_states_for_user_provider, return_value=0),
    )
    monkeypatch.setattr(
        integrations_db,
        "consume_pending_confirmations_for_user_provider",
        create_autospec(integrations_db.consume_pending_confirmations_for_user_provider, return_value=[]),
    )
    monkeypatch.setattr(
        integrations_db,
        "get_sibling_connections",
        create_autospec(integrations_db.get_sibling_connections, return_value=[]),
    )
    monkeypatch.setattr(
        integrations_db,
        "has_active_or_pending_google_grant",
        create_autospec(integrations_db.has_active_or_pending_google_grant, return_value=False),
    )

    await lc_svc.begin_disconnect(
        OWNER_ID,
        "google",
        "calendar",
        trigger_reason=TriggerReason.USER_DISCONNECT,
        remote_mode="local_only",
    )
    assert any("preferences" in sql for sql in disconnect_select_sqls)
    ledger_from_disconnect = _build_ledger_row(captured_ledgers[-1])
    assert ledger_from_disconnect.tracker_calendar_id == hist_cal


# ---------------------------------------------------------------------------
# 9. Scope recognition & owner incremental authorize flow sanity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scope_recognition_and_owner_authorize_params(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert tc.has_tracker_write_scope(GOOGLE_SCOPE_CALENDAR_EVENTS) is True
    assert tc.has_tracker_write_scope(GOOGLE_SCOPE_CALENDAR_EVENTS_OWNED) is True
    assert tc.has_tracker_write_scope(GOOGLE_SCOPE_CALENDAR_FULL) is True
    assert tc.has_tracker_write_scope(GOOGLE_SCOPE_CALENDAR_EVENTS_RO) is False
    assert tc.has_tracker_write_scope(GOOGLE_SCOPE_CALENDAR_READONLY) is False
    assert tc.has_tracker_read_scope(f"{GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS_RO}") is True
    assert tc.has_tracker_read_scope(GOOGLE_SCOPE_CALENDAR_LIST_RO) is False

    _install_google_creds(monkeypatch)
    monkeypatch.setattr(
        integrations_db,
        "list_user_connections",
        create_autospec(integrations_db.list_user_connections, return_value=[]),
    )
    monkeypatch.setattr(
        integrations_db,
        "list_user_purge_ledgers",
        create_autospec(integrations_db.list_user_purge_ledgers, return_value=[]),
    )
    monkeypatch.setattr(
        integrations_db,
        "insert_oauth_state",
        create_autospec(integrations_db.insert_oauth_state, return_value=None),
    )
    started = await oauth_svc.start_oauth_authorization(
        user_id=OWNER_ID,
        provider="google",
        service="calendar",
        auth_mode="oss",
        allow_tracker_calendar_write=True,
        revoker=create_autospec(RemoteRevoker, instance=True),
    )
    qs = parse_qs(urlsplit(started.authorize_url).query)
    scopes = set(qs["scope"][0].split())
    assert GOOGLE_SCOPE_CALENDAR_EVENTS in scopes
    assert set(GOOGLE_CALENDAR_MIN_SCOPES).issubset(scopes)
