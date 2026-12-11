"""Personal calendar write — step 1: authorization.

Covers:
- ``allow_calendar_write`` requests Google ``calendar.events`` / Feishu event create/update/delete.
- An existing read-only connection upgrades in place (incremental grant) and keeps
  write access on later re-authorization; connections without the explicit bit still
  have historical write scopes stripped.
- The explicit bit ``calendar_write_authorized`` clears when write scopes disappear
  or a fresh read-only connection replaces a disconnected one.
- Core profile with the calendar capability enabled follows the same path.
"""

from __future__ import annotations

from dataclasses import replace as dc_replace
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import create_autospec
from urllib.parse import parse_qs, urlsplit

import pytest

from src.dalton import capabilities as cap_mod
from src.dalton.capabilities import CapabilityId
from src.dalton.database import user_integrations as db_mod
from src.dalton.database.user_integrations import (
    IntegrationRow,
    IntegrationStatus,
    OAuthStateRow,
)
from src.dalton.deployment_credentials.catalog import (
    FEISHU_APP_ID_KEY,
    FEISHU_APP_SECRET_KEY,
    GOOGLE_OAUTH_CLIENT_ID_KEY,
    GOOGLE_OAUTH_CLIENT_SECRET_KEY,
)
from src.dalton.deployment_credentials.snapshot import (
    CredentialGroupResult,
    build_snapshot,
    set_active_snapshot,
)
from src.dalton.integrations.constants import (
    FEISHU_CALENDAR_SCOPES,
    FEISHU_CALENDAR_WRITE_SCOPES,
    GOOGLE_CALENDAR_MIN_SCOPES,
    GOOGLE_IDENTITY_SCOPES,
    GOOGLE_SCOPE_CALENDAR_EVENTS,
)
from src.dalton.integrations.oauth_clients import (
    FeishuOAuthClientProtocol,
    GoogleIdTokenClaims,
    GoogleOAuthClient,
    OAuthTokenResponse,
    OAuthUpstreamError,
)
from src.dalton.services import user_integrations_oauth as oauth_mod
from src.dalton.services.integration_revoke import RemoteRevoker

GOOGLE_CLIENT_ID = "123456-abc.apps.googleusercontent.com"
FEISHU_APP_ID = "cli_test"
GOOGLE_RO = " ".join([*GOOGLE_IDENTITY_SCOPES, *GOOGLE_CALENDAR_MIN_SCOPES])
GOOGLE_RW = f"{GOOGLE_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS}"
FEISHU_RO = " ".join(FEISHU_CALENDAR_SCOPES)
FEISHU_RW = " ".join([*FEISHU_CALENDAR_SCOPES, *FEISHU_CALENDAR_WRITE_SCOPES])
# Real functions captured once so repeated patching inside one test specs the originals.
_LIST_CONNECTIONS = db_mod.list_user_connections
_LIST_PURGES = db_mod.list_user_purge_ledgers
_INSERT_STATE = db_mod.insert_oauth_state


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DALTON_ENABLED", "1")
    monkeypatch.setenv("DALTON_PROFILE", "everflow")
    monkeypatch.setenv("PUBLIC_APP_URL", "https://dalton.example.com")
    for var in (
        "LANGSMITH_TRACING",
        "LANGSMITH_TRACING_V2",
        "LANGCHAIN_TRACING_V2",
        "LANGCHAIN_TRACING",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(oauth_mod, "encryption_configured", lambda: True)
    monkeypatch.setattr(
        oauth_mod,
        "get_credential_group",
        lambda group: CredentialGroupResult(
            group=group,
            ready=True,
            source="env",
            revision=1,
            values={
                "DALTON_GOOGLE_OAUTH_CLIENT_ID": GOOGLE_CLIENT_ID,
                "DALTON_GOOGLE_OAUTH_CLIENT_SECRET": "g-secret",
                "DALTON_FEISHU_APP_ID": FEISHU_APP_ID,
                "DALTON_FEISHU_APP_SECRET": "f-secret",
            },
        ),
    )


def _row(
    provider: str,
    granted_scopes: str,
    *,
    preferences: dict[str, Any] | None = None,
    service: str = "calendar",
    account: str = "acct-1",
) -> IntegrationRow:
    now = datetime.now(UTC)
    return IntegrationRow(
        user_id="user-1",
        provider=provider,
        service=service,
        oauth_client_id=GOOGLE_CLIENT_ID if provider == "google" else FEISHU_APP_ID,
        provider_account_id=account,
        provider_union_id=None,
        provider_email="alice@example.com",
        granted_scopes=granted_scopes,
        auth_epoch=1,
        authorized_at=now,
        token_generation=1,
        status=IntegrationStatus.CONNECTED,
        refresh_inflight_gen=None,
        refresh_started_at=None,
        expires_at=now + timedelta(hours=1),
        last_refresh_at=now,
        needs_reauth_at=None,
        last_error_code=None,
        reauth_notified_at=None,
        preferences=dict(preferences or {}),
        has_access_token=True,
        has_refresh_token=True,
        created_at=now,
        updated_at=now,
    )


def _patch_db(monkeypatch: pytest.MonkeyPatch, rows: list[IntegrationRow]) -> Any:
    monkeypatch.setattr(
        oauth_mod.db,
        "list_user_connections",
        create_autospec(_LIST_CONNECTIONS, return_value=rows),
    )
    monkeypatch.setattr(
        oauth_mod.db,
        "list_user_purge_ledgers",
        create_autospec(_LIST_PURGES, return_value=[]),
    )
    insert = create_autospec(_INSERT_STATE, return_value=None)
    monkeypatch.setattr(oauth_mod.db, "insert_oauth_state", insert)
    return insert


async def _start(provider: str, **kwargs: Any) -> tuple[set[str], dict[str, list[str]]]:
    started = await oauth_mod.start_oauth_authorization(
        user_id="user-1",
        provider=provider,
        service="calendar",
        auth_mode="local",
        revoker=create_autospec(RemoteRevoker, instance=True),
        **kwargs,
    )
    query = parse_qs(urlsplit(started.authorize_url).query)
    return set(query["scope"][0].split()), query


def _callback_prefs(
    provider: str, requested: str, granted: str
) -> tuple[dict[str, Any], bool]:
    """Mirror how ``handle_oauth_callback`` converges preferences."""
    requested_list = requested.split()
    explicit = (
        oauth_mod.has_google_calendar_event_write_scope(requested_list)
        if provider == "google"
        else None
    )
    return oauth_mod._converge_preferences_for_scopes(
        provider,
        "calendar",
        granted.split(),
        {},
        requested_scopes=requested_list,
        user_id="user-1",
        explicit_write_requested=explicit,
    )


@pytest.mark.asyncio
async def test_allow_calendar_write_requests_write_scopes_and_sets_bit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    insert = _patch_db(monkeypatch, [])

    g_scopes, _ = await _start("google", allow_calendar_write=True)
    assert GOOGLE_SCOPE_CALENDAR_EVENTS in g_scopes
    # The explicit tick is recorded on the OAuth state for the callback to read.
    assert insert.call_args.kwargs["calendar_write_requested"] is True
    await _start("google")
    assert insert.call_args.kwargs["calendar_write_requested"] is False
    f_scopes, _ = await _start("feishu", allow_calendar_write=True)
    assert set(FEISHU_CALENDAR_WRITE_SCOPES) <= f_scopes

    g_prefs, g_partial = _callback_prefs("google", " ".join(g_scopes), GOOGLE_RW)
    assert g_prefs["calendar_write_authorized"] is True
    assert g_partial is False
    assert oauth_mod.is_calendar_write_authorized(_row("google", GOOGLE_RW, preferences=g_prefs))

    f_prefs, f_partial = _callback_prefs("feishu", " ".join(f_scopes), FEISHU_RW)
    assert f_prefs["calendar_write_authorized"] is True
    assert f_partial is False
    assert oauth_mod.is_calendar_write_authorized(_row("feishu", FEISHU_RW, preferences=f_prefs))

    # Declined write on the consent page: stays read-only and reports a partial grant.
    declined, partial = _callback_prefs("google", " ".join(g_scopes), GOOGLE_RO)
    assert declined["calendar_write_authorized"] is False
    assert partial is True


@pytest.mark.asyncio
async def test_default_authorize_stays_read_only(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_db(monkeypatch, [])
    g_scopes, _ = await _start("google")
    assert GOOGLE_SCOPE_CALENDAR_EVENTS not in g_scopes
    f_scopes, _ = await _start("feishu")
    assert not set(FEISHU_CALENDAR_WRITE_SCOPES) & f_scopes

    prefs, _ = _callback_prefs("google", " ".join(g_scopes), GOOGLE_RO)
    assert prefs["calendar_write_authorized"] is False


@pytest.mark.asyncio
async def test_allow_calendar_write_rejected_for_mail(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_db(monkeypatch, [])
    with pytest.raises(oauth_mod.PersonalIntegrationError) as exc:
        await oauth_mod.start_oauth_authorization(
            user_id="user-1",
            provider="google",
            service="mail",
            auth_mode="local",
            allow_calendar_write=True,
        )
    assert exc.value.code == "invalid_scope_request"


@pytest.mark.asyncio
async def test_read_only_connection_upgrades_in_place_and_keeps_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Read-only Google connection asks for write: incremental grant on the same connection.
    insert = _patch_db(monkeypatch, [_row("google", GOOGLE_RO)])
    scopes, query = await _start("google", allow_calendar_write=True)
    assert GOOGLE_SCOPE_CALENDAR_EVENTS in scopes
    assert query["include_granted_scopes"] == ["true"]
    assert insert.call_args.kwargs["intent"] == "connect"
    prefs, _ = _callback_prefs("google", " ".join(scopes), GOOGLE_RW)
    assert prefs["calendar_write_authorized"] is True

    # 2. Later re-authorization without the button keeps write for the authorized connection.
    _patch_db(monkeypatch, [_row("google", GOOGLE_RW, preferences=prefs)])
    scopes, _ = await _start("google")
    assert GOOGLE_SCOPE_CALENDAR_EVENTS in scopes
    kept, _ = _callback_prefs("google", " ".join(scopes), GOOGLE_RW)
    assert kept["calendar_write_authorized"] is True

    # 3. Historical write scope without the explicit bit is still stripped.
    _patch_db(monkeypatch, [_row("google", GOOGLE_RW)])
    scopes, _ = await _start("google")
    assert GOOGLE_SCOPE_CALENDAR_EVENTS not in scopes
    assert set(GOOGLE_CALENDAR_MIN_SCOPES) <= scopes

    # 4. Feishu calendar keeps write on re-authorization when authorized, drops it when
    #    the explicit bit is absent (historical write scopes alone never keep write).
    feishu_prefs = {"calendar_write_authorized": True}
    for changed in (
        {},
        {"status": IntegrationStatus.NEEDS_REAUTH},
        {"oauth_client_id": "cli_rotated_feishu"},
    ):
        f_row = dc_replace(_row("feishu", FEISHU_RW, preferences=feishu_prefs), **changed)
        insert = _patch_db(monkeypatch, [f_row])
        f_scopes, _ = await _start("feishu")
        assert set(FEISHU_CALENDAR_WRITE_SCOPES) <= f_scopes
        assert insert.call_args.kwargs["calendar_write_requested"] is False
        f_kept, _ = _callback_prefs("feishu", " ".join(f_scopes), FEISHU_RW)
        assert f_kept["calendar_write_authorized"] is True

    _patch_db(monkeypatch, [_row("feishu", FEISHU_RW)])
    f_scopes_no_bit, _ = await _start("feishu")
    assert not set(FEISHU_CALENDAR_WRITE_SCOPES) & f_scopes_no_bit

    # 5. A writable Google connection that needs re-authorization (or whose OAuth client rotated)
    #    keeps write on the same account, without counting as an explicit opt-in.
    for changed in (
        {"status": IntegrationStatus.NEEDS_REAUTH},
        {"oauth_client_id": "rotated-client.apps.googleusercontent.com"},
    ):
        stale = dc_replace(_row("google", GOOGLE_RW, preferences=prefs), **changed)
        insert = _patch_db(monkeypatch, [stale])
        scopes, _ = await _start("google")
        assert GOOGLE_SCOPE_CALENDAR_EVENTS in scopes
        assert insert.call_args.kwargs["calendar_write_requested"] is False
        kept, _ = _callback_prefs("google", " ".join(scopes), GOOGLE_RW)
        assert kept["calendar_write_authorized"] is True


def test_bit_clears_when_write_scope_disappears_or_after_reconnect() -> None:
    # Refresh path: write scope gone -> bit cleared.
    refreshed, _ = oauth_mod._converge_preferences_for_scopes(
        "google",
        "calendar",
        GOOGLE_RO.split(),
        {"calendar_write_authorized": True},
        user_id="user-1",
    )
    assert refreshed["calendar_write_authorized"] is False
    f_refreshed, _ = oauth_mod._converge_preferences_for_scopes(
        "feishu",
        "calendar",
        FEISHU_RO.split(),
        {"calendar_write_authorized": True},
        user_id="user-1",
    )
    assert f_refreshed["calendar_write_authorized"] is False

    # Disconnect deletes the row; a fresh read-only connection that Google still answers
    # with the old write scope does not regain write access.
    fresh, _ = _callback_prefs("google", GOOGLE_RO, GOOGLE_RW)
    assert fresh["calendar_write_authorized"] is False
    assert not oauth_mod.is_calendar_write_authorized(
        _row("google", GOOGLE_RW, preferences=fresh)
    )

    # Bit alone without an actual write scope is never enough.
    assert not oauth_mod.is_calendar_write_authorized(
        _row("google", GOOGLE_RO, preferences={"calendar_write_authorized": True})
    )


@pytest.mark.asyncio
async def test_core_profile_with_calendar_capability(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DALTON_PROFILE", "core")
    monkeypatch.setenv("DALTON_CAP_GOOGLE_CALENDAR", "true")
    monkeypatch.setenv("DALTON_CAP_FEISHU_CALENDAR", "true")
    active = cap_mod.effective_capabilities()
    assert CapabilityId.GOOGLE_CALENDAR in active
    assert CapabilityId.FEISHU_CALENDAR in active
    assert oauth_mod.is_tracker_calendar_owner("user-1") is False

    _patch_db(monkeypatch, [])
    g_scopes, _ = await _start("google", allow_calendar_write=True)
    assert GOOGLE_SCOPE_CALENDAR_EVENTS in g_scopes
    f_scopes, _ = await _start("feishu", allow_calendar_write=True)
    assert set(FEISHU_CALENDAR_WRITE_SCOPES) <= f_scopes

    g_prefs, _ = _callback_prefs("google", " ".join(g_scopes), GOOGLE_RW)
    assert g_prefs["calendar_write_authorized"] is True
    assert g_prefs["tracker_calendar_write_authorized"] is False
    f_prefs, _ = _callback_prefs("feishu", " ".join(f_scopes), FEISHU_RW)
    assert f_prefs["calendar_write_authorized"] is True


@pytest.mark.asyncio
async def test_calendar_capability_off_drops_kept_write_on_gmail_reauth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    authorized_cal = _row("google", GOOGLE_RW, preferences={"calendar_write_authorized": True})
    gmail = _row(
        "google",
        "openid email https://www.googleapis.com/auth/gmail.readonly",
        service="mail",
    )
    _patch_db(monkeypatch, [authorized_cal, gmail])

    monkeypatch.setenv("DALTON_CAP_GOOGLE_CALENDAR", "true")
    started = await oauth_mod.start_oauth_authorization(
        user_id="user-1", provider="google", service="mail", auth_mode="local",
        revoker=create_autospec(RemoteRevoker, instance=True),
    )
    on_scopes = set(parse_qs(urlsplit(started.authorize_url).query)["scope"][0].split())
    assert GOOGLE_SCOPE_CALENDAR_EVENTS in on_scopes

    monkeypatch.setenv("DALTON_CAP_GOOGLE_CALENDAR", "false")
    started = await oauth_mod.start_oauth_authorization(
        user_id="user-1", provider="google", service="mail", auth_mode="local",
        revoker=create_autospec(RemoteRevoker, instance=True),
    )
    off_scopes = set(parse_qs(urlsplit(started.authorize_url).query)["scope"][0].split())
    assert GOOGLE_SCOPE_CALENDAR_EVENTS not in off_scopes

    # Feishu: kept write follows the feishu_calendar capability as well.
    _patch_db(
        monkeypatch,
        [_row("feishu", FEISHU_RW, preferences={"calendar_write_authorized": True})],
    )
    monkeypatch.setenv("DALTON_CAP_FEISHU_CALENDAR", "false")
    f_scopes, _ = await _start("feishu")
    assert not set(FEISHU_CALENDAR_WRITE_SCOPES) & f_scopes


def test_feishu_partial_write_grant_stays_read_only() -> None:
    requested = FEISHU_RW
    granted = f"{FEISHU_RO} calendar:calendar.event:create"
    prefs, partial = _callback_prefs("feishu", requested, granted)
    assert prefs["calendar_write_authorized"] is False
    assert partial is True
    assert not oauth_mod.is_calendar_write_authorized(
        _row("feishu", granted, preferences={"calendar_write_authorized": True})
    )


def test_bit_false_with_write_scope_in_token_is_not_authorized() -> None:
    for provider, scopes in (("google", GOOGLE_RW), ("feishu", FEISHU_RW)):
        assert not oauth_mod.is_calendar_write_authorized(
            _row(provider, scopes, preferences={"calendar_write_authorized": False})
        )
        assert not oauth_mod.is_calendar_write_authorized(_row(provider, scopes))


@pytest.mark.parametrize(
    ("old_account_authorized", "ticked", "b_scopes", "expect_write", "expect_partial"),
    [
        # A holds write; default re-authorization keeps write in the request; user picks B.
        (True, False, GOOGLE_RW, False, False),
        # Same, and B declines write on the consent page: the partial grant is still reported.
        (True, False, GOOGLE_RO, False, True),
        # A is read-only; the member explicitly asks for write and picks B.
        (False, True, GOOGLE_RW, True, False),
        # The member ticks write while A already holds it: B keeps write.
        (True, True, GOOGLE_RW, True, False),
        # Race: A's row turned read-only after the request started without a tick; the
        # callback reads only the OAuth state, so B still starts read-only.
        (False, False, GOOGLE_RW, False, False),
    ],
)
@pytest.mark.asyncio
async def test_account_change_on_reauth_does_not_carry_write(
    monkeypatch: pytest.MonkeyPatch,
    old_account_authorized: bool,
    ticked: bool,
    b_scopes: str,
    expect_write: bool,
    expect_partial: bool,
) -> None:
    set_active_snapshot(
        build_snapshot(
            revision=1,
            rows={
                GOOGLE_OAUTH_CLIENT_ID_KEY: GOOGLE_CLIENT_ID,
                GOOGLE_OAUTH_CLIENT_SECRET_KEY: "g-secret",
            },
        )
    )
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "unit-test-encryption-key-0123456789")
    now = datetime.now(UTC)
    old_row = _row(
        "google",
        GOOGLE_RW if old_account_authorized else GOOGLE_RO,
        preferences={"calendar_write_authorized": old_account_authorized},
        account="sub-a",
    )
    state = OAuthStateRow(
        state_hash="a" * 64,
        user_id="user-1",
        auth_mode="oss",
        session_id=None,
        user_email="alice@example.com",
        provider="google",
        service="calendar",
        oauth_client_id=GOOGLE_CLIENT_ID,
        intent="connect",
        requested_scopes=GOOGLE_RW,
        redirect_uri="https://dalton.example.com/api/v1/dalton/integrations/google/callback",
        return_to="/settings?tab=integrations",
        expires_at=now + timedelta(minutes=5),
        created_at=now,
        code_verifier="verifier",
        expected_provider_account_id="sub-a",
        baseline_existed=True,
        baseline_oauth_client_id=GOOGLE_CLIENT_ID,
        baseline_provider_account_id="sub-a",
        baseline_auth_epoch=1,
        calendar_write_requested=ticked,
    )
    monkeypatch.setattr(
        oauth_mod,
        "_claim_google_oauth_state_coordinated",
        create_autospec(
            oauth_mod._claim_google_oauth_state_coordinated, return_value=(state, False, False)
        ),
    )
    monkeypatch.setattr(
        oauth_mod,
        "_verify_original_session_for_callback",
        create_autospec(oauth_mod._verify_original_session_for_callback, return_value=None),
    )
    for name, value in (
        ("has_running_local_purge_for_service", False),
        ("has_inflight_google_revoke_for_project_sub", False),
        ("has_other_user_google_account_claim", False),
        ("get_connection", old_row),
        ("list_user_connections", [old_row]),
        ("delete_oauth_state", None),
    ):
        monkeypatch.setattr(
            oauth_mod.db, name, create_autospec(getattr(db_mod, name), return_value=value)
        )
    finalize_spy = create_autospec(oauth_mod._finalize_connection)
    stage_spy = create_autospec(oauth_mod._stage_pending_confirmation)
    monkeypatch.setattr(oauth_mod, "_finalize_connection", finalize_spy)
    monkeypatch.setattr(oauth_mod, "_stage_pending_confirmation", stage_spy)
    monkeypatch.setattr(
        oauth_mod,
        "_revoke_abandoned_google_token",
        create_autospec(oauth_mod._revoke_abandoned_google_token),
    )

    g_client = create_autospec(GoogleOAuthClient, instance=True)
    g_client.exchange_code.return_value = OAuthTokenResponse(
        access_token="at-b",
        refresh_token="rt-b",
        expires_at=now + timedelta(hours=1),
        scope=b_scopes,
        id_token="id.token.b",
    )
    g_client.verify_id_token.return_value = GoogleIdTokenClaims(
        sub="sub-b",
        email="bob@example.com",
        email_verified=True,
        aud=GOOGLE_CLIENT_ID,
        iss="https://accounts.google.com",
        exp=int((now + timedelta(hours=1)).timestamp()),
    )

    res = await oauth_mod.handle_oauth_callback(
        provider="google",
        code="code-b",
        state="raw-state",
        google_client=g_client,
        revoker=create_autospec(RemoteRevoker, instance=True),
    )
    assert res.status == "account_switch_confirmation_required"
    assert res.partial_grant is expect_partial
    finalize_spy.assert_not_awaited()
    staged = stage_spy.call_args.kwargs["preferences"]
    assert staged["calendar_write_authorized"] is expect_write
    assert staged["_tracker_write_requested"] is expect_write

    # Confirmation re-converges from the staged request flag.
    confirmed, _ = oauth_mod._converge_preferences_for_scopes(
        "google",
        "calendar",
        b_scopes.split(),
        {k: v for k, v in staged.items() if not k.startswith("_")},
        user_id="user-1",
        explicit_write_requested=staged["_tracker_write_requested"],
    )
    assert confirmed["calendar_write_authorized"] is expect_write


@pytest.mark.asyncio
async def test_same_account_reauth_keeps_personal_write_without_enabling_tracker_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Tracker owner, personal write on, tracker write off; the OAuth client rotated and the
    # member re-authorizes the same account without ticking anything.
    set_active_snapshot(
        build_snapshot(
            revision=1,
            rows={
                GOOGLE_OAUTH_CLIENT_ID_KEY: GOOGLE_CLIENT_ID,
                GOOGLE_OAUTH_CLIENT_SECRET_KEY: "g-secret",
            },
        )
    )
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "unit-test-encryption-key-0123456789")
    monkeypatch.setattr(
        oauth_mod,
        "is_tracker_calendar_owner",
        create_autospec(oauth_mod.is_tracker_calendar_owner, return_value=True),
    )
    now = datetime.now(UTC)
    old_row = dc_replace(
        _row(
            "google",
            GOOGLE_RW,
            preferences={
                "calendar_write_authorized": True,
                "tracker_calendar_write_authorized": False,
            },
            account="sub-a",
        ),
        oauth_client_id="old-client.apps.googleusercontent.com",
    )
    state = OAuthStateRow(
        state_hash="b" * 64,
        user_id="user-1",
        auth_mode="supabase",
        session_id="sess-1",
        user_email="alice@example.com",
        provider="google",
        service="calendar",
        oauth_client_id=GOOGLE_CLIENT_ID,
        intent="reauth",
        requested_scopes=GOOGLE_RW,
        redirect_uri="https://dalton.example.com/api/v1/dalton/integrations/google/callback",
        return_to="/settings?tab=integrations",
        expires_at=now + timedelta(minutes=5),
        created_at=now,
        code_verifier="verifier",
        expected_provider_account_id="sub-a",
        baseline_existed=True,
        baseline_oauth_client_id="old-client.apps.googleusercontent.com",
        baseline_provider_account_id="sub-a",
        baseline_auth_epoch=1,
        calendar_write_requested=False,
    )
    monkeypatch.setattr(
        oauth_mod,
        "_claim_google_oauth_state_coordinated",
        create_autospec(
            oauth_mod._claim_google_oauth_state_coordinated, return_value=(state, False, False)
        ),
    )
    monkeypatch.setattr(
        oauth_mod,
        "_verify_original_session_for_callback",
        create_autospec(oauth_mod._verify_original_session_for_callback, return_value=None),
    )
    for name, value in (
        ("has_running_local_purge_for_service", False),
        ("has_inflight_google_revoke_for_project_sub", False),
        ("has_other_user_google_account_claim", False),
        ("get_connection", old_row),
        ("list_user_connections", [old_row]),
        ("delete_oauth_state", None),
    ):
        monkeypatch.setattr(
            oauth_mod.db, name, create_autospec(getattr(db_mod, name), return_value=value)
        )
    finalize_spy = create_autospec(oauth_mod._finalize_connection)
    stage_spy = create_autospec(oauth_mod._stage_pending_confirmation)
    monkeypatch.setattr(oauth_mod, "_finalize_connection", finalize_spy)
    monkeypatch.setattr(oauth_mod, "_stage_pending_confirmation", stage_spy)
    monkeypatch.setattr(
        oauth_mod,
        "_revoke_abandoned_google_token",
        create_autospec(oauth_mod._revoke_abandoned_google_token),
    )

    g_client = create_autospec(GoogleOAuthClient, instance=True)
    g_client.exchange_code.return_value = OAuthTokenResponse(
        access_token="at-a",
        refresh_token="rt-a",
        expires_at=now + timedelta(hours=1),
        scope=GOOGLE_RW,
        id_token="id.token.a",
    )
    g_client.verify_id_token.return_value = GoogleIdTokenClaims(
        sub="sub-a",
        email="alice@example.com",
        email_verified=True,
        aud=GOOGLE_CLIENT_ID,
        iss="https://accounts.google.com",
        exp=int((now + timedelta(hours=1)).timestamp()),
    )

    res = await oauth_mod.handle_oauth_callback(
        provider="google",
        code="code-a",
        state="raw-state",
        google_client=g_client,
        revoker=create_autospec(RemoteRevoker, instance=True),
    )
    assert res.status == "confirmation_required"
    finalize_spy.assert_not_awaited()
    staged = stage_spy.call_args.kwargs["preferences"]
    assert staged["calendar_write_authorized"] is True
    assert staged["tracker_calendar_write_authorized"] is False

    # Confirmation re-converges exactly as confirm_pending_integration does.
    confirmed, _ = oauth_mod._converge_preferences_for_scopes(
        "google",
        "calendar",
        GOOGLE_RW.split(),
        {k: v for k, v in staged.items() if not k.startswith("_")},
        user_id="user-1",
        explicit_write_requested=staged["_tracker_write_requested"],
        tracker_write_requested=staged.get("_tracker_only_requested"),
    )
    assert confirmed["calendar_write_authorized"] is True
    assert confirmed["tracker_calendar_write_authorized"] is False


def _setup_feishu_callback_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    calendar_write_requested: bool = True,
) -> tuple[OAuthStateRow, Any]:
    set_active_snapshot(
        build_snapshot(
            revision=1,
            rows={
                FEISHU_APP_ID_KEY: FEISHU_APP_ID,
                FEISHU_APP_SECRET_KEY: "f-secret",
            },
        )
    )
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "unit-test-encryption-key-0123456789")
    now = datetime.now(UTC)
    state = OAuthStateRow(
        state_hash="f" * 64,
        user_id="user-1",
        auth_mode="local",
        session_id="sess-1",
        user_email="alice@example.com",
        provider="feishu",
        service="calendar",
        oauth_client_id=FEISHU_APP_ID,
        intent="reauth",
        requested_scopes=FEISHU_RW if calendar_write_requested else FEISHU_RO,
        redirect_uri="https://dalton.example.com/api/v1/dalton/integrations/feishu/callback",
        return_to="/settings?tab=integrations",
        expires_at=now + timedelta(minutes=5),
        created_at=now,
        code_verifier="verifier",
        browser_binding_hash=oauth_mod._sha256_hex("cookie-tok"),
        calendar_write_requested=calendar_write_requested,
    )
    monkeypatch.setattr(
        oauth_mod,
        "_claim_feishu_oauth_state_coordinated",
        create_autospec(
            oauth_mod._claim_feishu_oauth_state_coordinated, return_value=(state, False)
        ),
    )
    monkeypatch.setattr(
        oauth_mod,
        "_verify_original_session_for_callback",
        create_autospec(oauth_mod._verify_original_session_for_callback, return_value=None),
    )
    monkeypatch.setattr(
        oauth_mod.db,
        "has_running_local_purge_for_service",
        create_autospec(db_mod.has_running_local_purge_for_service, return_value=False),
    )
    monkeypatch.setattr(
        oauth_mod.db,
        "delete_oauth_state",
        create_autospec(db_mod.delete_oauth_state, return_value=None),
    )
    f_client = create_autospec(FeishuOAuthClientProtocol, instance=True)
    return state, f_client


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cb_error", "exchange_exc"),
    [
        ("invalid_scope", None),
        ("99991672", None),
        ("feishu_99991672", None),
        (
            None,
            OAuthUpstreamError(
                provider="feishu",
                kind="client_error",
                error_code="feishu_99991672",
                status_code=403,
                feishu_code=99991672,
            ),
        ),
    ],
)
async def test_feishu_oauth_callback_maps_missing_app_write_permission(
    monkeypatch: pytest.MonkeyPatch,
    cb_error: str | None,
    exchange_exc: OAuthUpstreamError | None,
) -> None:
    _, f_client = _setup_feishu_callback_env(monkeypatch, calendar_write_requested=True)
    if exchange_exc is not None:
        f_client.exchange_code.side_effect = exchange_exc

    res = await oauth_mod.handle_oauth_callback(
        provider="feishu",
        code=None if cb_error else "code-f",
        state="raw-state",
        error=cb_error,
        browser_binding_token="cookie-tok",
        feishu_client=f_client,
    )

    assert res.status == "error"
    assert res.error_code == "calendar_write_app_permission_missing"
    assert "飞书应用尚未开通或发布日历写入权限" in (res.error_message or "")


@pytest.mark.asyncio
@pytest.mark.parametrize("cb_error", ["no_permission", "scope_not_authorized", "99991679", "99991671"])
async def test_feishu_oauth_callback_keeps_user_denial_and_other_codes_generic(
    monkeypatch: pytest.MonkeyPatch,
    cb_error: str,
) -> None:
    _, f_client = _setup_feishu_callback_env(monkeypatch, calendar_write_requested=True)

    res = await oauth_mod.handle_oauth_callback(
        provider="feishu",
        code=None,
        state="raw-state",
        error=cb_error,
        browser_binding_token="cookie-tok",
        feishu_client=f_client,
    )

    assert res.status == "error"
    assert res.error_code == cb_error


@pytest.mark.asyncio
async def test_feishu_oauth_get_user_info_99991672_is_not_blamed_on_calendar_write_permissions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, f_client = _setup_feishu_callback_env(monkeypatch, calendar_write_requested=True)
    f_client.exchange_code.return_value = OAuthTokenResponse(
        access_token="at-feishu",
        refresh_token="rt-feishu",
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        scope=FEISHU_RW,
    )
    f_client.get_user_info.side_effect = OAuthUpstreamError(
        provider="feishu",
        kind="client_error",
        error_code="feishu_99991672",
        status_code=403,
        feishu_code=99991672,
    )

    res = await oauth_mod.handle_oauth_callback(
        provider="feishu",
        code="code-f",
        state="raw-state",
        browser_binding_token="cookie-tok",
        feishu_client=f_client,
    )

    assert res.status == "error"
    assert res.error_code == "feishu_99991672"
