"""Batch 2 Step 1 unit tests:
1. Feishu Mail dual-identity clients (personal 'me' w/ send_status, no send + public mailbox app-identity read-only).
2. FEISHU_MAIL capability & route registration.
3. Batch 1 leftovers:
   - Google OAuth callback rejection of unrequested write scopes (include_granted_scopes=true)
   - gws_migration_probe.py: drain pending/waiting/running, deployment .env loading, UTC 400-day DST window

All test doubles strictly use ``create_autospec``.
"""

from __future__ import annotations

import base64
from contextlib import asynccontextmanager
from dataclasses import replace as dc_replace
from datetime import UTC, datetime, timedelta
import importlib.util
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec, patch
from zoneinfo import ZoneInfo

from fastapi import FastAPI
import httpx
import pytest

from src.dalton.capabilities import (
    DALTON_ROUTE_CAPABILITY_REGISTRY,
    CapabilityId,
    effective_capabilities,
)
from src.dalton.database import user_integrations as integrations_db
from src.dalton.database.user_integrations import (
    IntegrationRow,
    IntegrationStatus,
    OAuthStateRow,
)
from src.dalton.deployment_credentials.snapshot import CredentialGroupResult
from src.dalton.integrations import feishu_mail as fm
from src.dalton.integrations import tracker_calendar as tc
from src.dalton.integrations.constants import (
    FEISHU_MAIL_READONLY_SCOPES,
    GOOGLE_SCOPE_CALENDAR_EVENTS,
    GOOGLE_SCOPE_CALENDAR_EVENTS_RO,
    GOOGLE_SCOPE_CALENDAR_LIST_RO,
    GOOGLE_SCOPE_EMAIL,
    GOOGLE_SCOPE_GMAIL_READONLY,
    GOOGLE_SCOPE_OPENID,
    is_google_mail_write_scope,
)
from src.dalton.integrations.lock_guard import advisory_lock_http_guard, track_advisory_lock
from src.dalton.integrations.oauth_clients import (
    GoogleIdTokenClaims,
    GoogleOAuthClient,
    OAuthTokenResponse,
)
from src.dalton.profile import DeploymentProfile
from src.dalton.services import user_integrations_oauth as oauth_mod

REPO_ROOT = Path(__file__).resolve().parents[3]


def _load_probe_module() -> Any:
    mod_name = "gws_migration_probe_b2s1"
    cached = sys.modules.get(mod_name)
    if cached is not None:
        return cached
    probe_path = REPO_ROOT / "scripts" / "dalton" / "ops" / "gws_migration_probe.py"
    spec = importlib.util.spec_from_file_location(mod_name, probe_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _json_response(status_code: int, payload: dict[str, Any]) -> httpx.Response:
    return httpx.Response(status_code=status_code, json=payload)


# ---------------------------------------------------------------------------
# 1. Feishu Mail Dual-Identity Clients
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_feishu_personal_mail_client_locks_me_and_exposes_send_status_without_send() -> None:
    assert not hasattr(fm.FeishuPersonalMailClient, "send_message")
    assert not hasattr(fm.FeishuPersonalMailClient, "send")

    http_client = create_autospec(httpx.AsyncClient, instance=True)
    seen_calls: list[tuple[str, str, Any]] = []

    raw_eml = b"From: analyst@broker.com\r\nMessage-ID: <m1@broker.com>\r\n\r\nHello"
    raw_b64url = base64.urlsafe_b64encode(raw_eml).decode("ascii").rstrip("=")

    async def _fake_request(method: str, url: str, **kwargs: Any) -> httpx.Response:
        seen_calls.append((method, url, kwargs.get("params")))
        if url.endswith("/user_mailboxes/me/folders"):
            return _json_response(
                200,
                {
                    "code": 0,
                    "data": {"items": [{"id": "INBOX", "name": "Inbox", "folder_type": 1}]},
                },
            )
        if url.endswith("/user_mailboxes/me/messages"):
            return _json_response(
                200,
                {"code": 0, "data": {"items": ["msg-1", "msg-2"], "has_more": True, "page_token": "p2"}},
            )
        if url.endswith("/user_mailboxes/me/messages/msg-1"):
            return _json_response(
                200,
                {
                    "code": 0,
                    "data": {
                        "message": {
                            "message_id": "msg-1",
                            "subject": "NVDA Note",
                            "internal_date": "1732752000000",
                            "raw": raw_b64url,
                            "attachments": [{"id": "att-1", "filename": "chart.png", "is_large": True}],
                        }
                    },
                },
            )
        if url.endswith("/user_mailboxes/me/messages/msg-1/attachments/download_url"):
            return _json_response(
                200,
                {
                    "code": 0,
                    "data": {
                        "download_urls": [
                            {"attachment_id": "att-1", "download_url": "https://cdn.feishu.cn/att-1"}
                        ]
                    },
                },
            )
        if url.endswith("/user_mailboxes/me/messages/msg-1/send_status"):
            return _json_response(
                200,
                {
                    "code": 0,
                    "data": {
                        "send_status_list": [
                            {"mail_address": "ok@example.com", "status": 4},
                            {"mail_address": "bad@example.com", "status": 3},
                        ]
                    },
                },
            )
        raise AssertionError(f"Unexpected URL: {url}")

    http_client.request.side_effect = _fake_request
    client = fm.FeishuPersonalMailClient(http_client=http_client)

    folders = await client.list_folders(access_token="u-tok")
    assert folders == [
        {
            "id": "INBOX",
            "name": "Inbox",
            "parent_folder_id": None,
            "folder_type": 1,
            "unread_message_count": 0,
            "unread_thread_count": 0,
        }
    ]

    listed = await client.list_messages(access_token="u-tok", folder_id="INBOX", only_unread=False, page_size=50)
    assert listed == {"items": ["msg-1", "msg-2"], "has_more": True, "page_token": "p2"}
    assert seen_calls[-1][2]["page_size"] == 20
    assert seen_calls[-1][2]["only_unread"] == "false"

    msg = await client.get_message(access_token="u-tok", message_id="msg-1")
    assert msg["message_id"] == "msg-1"
    assert msg["internal_date_ms"] == 1732752000000
    assert fm.decode_feishu_raw_eml(msg["raw"]) == raw_eml

    dl = await client.get_attachment_download_urls(
        access_token="u-tok", message_id="msg-1", attachment_ids=["att-1"]
    )
    assert dl == [{"attachment_id": "att-1", "download_url": "https://cdn.feishu.cn/att-1"}]

    status = await client.get_send_status(access_token="u-tok", message_id="msg-1")
    assert status["has_bounce_or_reject"] is True
    assert status["recipients"][0]["status"] == "delivered"
    assert status["recipients"][0]["status_label"] == "投递成功"
    assert status["recipients"][1]["status"] == "bounced"
    assert status["recipients"][1]["status_label"] == "退信"

    # Rejects path traversal in message_id
    with pytest.raises(ValueError, match="disallowed path characters"):
        await client.get_message(access_token="u-tok", message_id="../other")

    # Enforces advisory-lock guard
    with advisory_lock_http_guard(True):
        with track_advisory_lock("refresh", 123):
            with pytest.raises(RuntimeError, match="advisory lock"):
                await client.list_folders(access_token="u-tok")


@pytest.mark.asyncio
async def test_feishu_personal_mail_token_reuses_batch1_ensure_fresh_contract() -> None:
    fresh = oauth_mod.FreshAccessToken(
        access_token="u-fresh",
        provider="feishu",
        service="mail",
        oauth_client_id="cli_app",
        provider_account_id="ou_123",
        auth_epoch=7,
        token_generation=2,
        granted_scopes=" ".join(FEISHU_MAIL_READONLY_SCOPES),
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    ensure_spy = create_autospec(oauth_mod.ensure_fresh_access_token, return_value=fresh)
    with patch.object(fm, "ensure_fresh_access_token", ensure_spy):
        out = await fm.get_personal_feishu_mail_token("user-1", min_remaining_seconds=1800)
    assert out is fresh
    ensure_spy.assert_awaited_once_with(
        "user-1",
        "feishu",
        "mail",
        required_scopes=FEISHU_MAIL_READONLY_SCOPES,
        min_remaining_seconds=1800,
        force_refresh=False,
        feishu_client=None,
    )


@pytest.mark.asyncio
async def test_feishu_public_mailbox_client_locks_env_id_refreshes_tenant_token_and_readonly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert not hasattr(fm.FeishuPublicMailboxClient, "send_message")
    assert not hasattr(fm.FeishuPublicMailboxClient, "get_send_status")

    monkeypatch.delenv("DALTON_FEISHU_PUBLIC_MAILBOX_ID", raising=False)
    http_client = create_autospec(httpx.AsyncClient, instance=True)
    pub = fm.FeishuPublicMailboxClient(http_client=http_client)
    with pytest.raises(fm.FeishuPublicMailboxNotConfiguredError):
        _ = pub.mailbox_id

    # Rejects "me" or path traversal
    monkeypatch.setenv("DALTON_FEISHU_PUBLIC_MAILBOX_ID", "me")
    with pytest.raises(fm.FeishuPublicMailboxNotConfiguredError):
        _ = pub.mailbox_id

    monkeypatch.setenv("DALTON_FEISHU_PUBLIC_MAILBOX_ID", "funda@everflowinv.com")
    assert pub.mailbox_id == "funda@everflowinv.com"

    creds_snap = CredentialGroupResult(
        group="feishu_app",
        ready=True,
        source="env",
        revision=1,
        values={"DALTON_FEISHU_APP_ID": "cli_test", "DALTON_FEISHU_APP_SECRET": "sec_test"},
    )
    token_fetches = 0
    seen_urls: list[str] = []

    async def _fake_post(url: str, **kwargs: Any) -> httpx.Response:
        nonlocal token_fetches
        token_fetches += 1
        assert url == fm.FEISHU_TENANT_ACCESS_TOKEN_URL
        return _json_response(
            200,
            {"code": 0, "tenant_access_token": f"t-tok-{token_fetches}", "expire": 7200},
        )

    attempt = 0

    async def _fake_request(method: str, url: str, **kwargs: Any) -> httpx.Response:
        nonlocal attempt
        attempt += 1
        seen_urls.append(url)
        # First call returns 99991663 (expired tenant token) -> should auto-refresh once and succeed
        if attempt == 1:
            return _json_response(401, {"code": 99991663, "msg": "tenant token invalid"})
        if "folders" in url:
            return _json_response(
                200, {"code": 0, "data": {"items": [{"id": "INBOX", "name": "Inbox"}]}}
            )
        return _json_response(403, {"code": 1230002, "msg": "permission denied"})

    http_client.post.side_effect = _fake_post
    http_client.request.side_effect = _fake_request
    creds_spy = create_autospec(fm.get_credential_group, return_value=creds_snap)

    with patch.object(fm, "get_credential_group", creds_spy):
        folders = await pub.list_folders()
        assert len(folders) == 1
        assert token_fetches == 2  # initial + 1 retry after 99991663
        assert "funda%40everflowinv.com/folders" in seen_urls[0]

        # Cached token reused on next call (no 3rd token fetch)
        with pytest.raises(fm.FeishuMailAPIError) as exc_info:
            await pub.list_messages()
        assert exc_info.value.is_scope_denied is True
        assert exc_info.value.code == 1230002
        assert token_fetches == 2


# ---------------------------------------------------------------------------
# 2. Capabilities & Route Registry
# ---------------------------------------------------------------------------


def test_feishu_mail_capability_defaults_and_route_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DALTON_CAP_FEISHU_MAIL", raising=False)
    ev_caps = effective_capabilities(profile=DeploymentProfile.EVERFLOW)
    assert CapabilityId.FEISHU_MAIL in ev_caps

    core_caps = effective_capabilities(profile=DeploymentProfile.CORE)
    assert CapabilityId.FEISHU_MAIL not in core_caps

    monkeypatch.setenv("DALTON_CAP_FEISHU_MAIL", "1")
    core_enabled = effective_capabilities(profile=DeploymentProfile.CORE)
    assert CapabilityId.FEISHU_MAIL in core_enabled
    assert CapabilityId.CHANNEL_GATEWAY not in core_enabled
    assert CapabilityId.RESEARCHDATA_BRIDGE not in core_enabled

    assert (
        DALTON_ROUTE_CAPABILITY_REGISTRY[
            ("market_digest_mail_router.py", "market_digest_mail_token_endpoint")
        ]
        == CapabilityId.FUND_AUTOMATIONS
    )
    assert (
        ("tracker_calendar_router.py", "tracker_calendar_reconcile_status_endpoint")
        not in DALTON_ROUTE_CAPABILITY_REGISTRY
    )
    assert (
        ("tracker_calendar_router.py", "tracker_calendar_reconcile_ack_endpoint")
        not in DALTON_ROUTE_CAPABILITY_REGISTRY
    )


# ---------------------------------------------------------------------------
# 4. Batch 1 Leftover #2: Google OAuth callback rejects unrequested write scopes
# ---------------------------------------------------------------------------


def test_is_google_mail_write_scope_classification() -> None:
    assert is_google_mail_write_scope("https://mail.google.com/") is True
    assert is_google_mail_write_scope("https://www.googleapis.com/auth/gmail.modify") is True
    assert is_google_mail_write_scope("https://www.googleapis.com/auth/gmail.send") is True
    assert is_google_mail_write_scope("https://www.googleapis.com/auth/gmail.drafts.create") is True
    assert is_google_mail_write_scope(GOOGLE_SCOPE_GMAIL_READONLY) is False
    assert is_google_mail_write_scope("https://www.googleapis.com/auth/gmail.metadata") is False


@pytest.mark.asyncio
async def test_google_callback_rejects_unrequested_write_scopes_merged_by_include_granted_scopes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_ENABLED", "1")
    monkeypatch.setenv("DALTON_AUTH_MODE", "oss")
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "test-key-feishu-r3")

    now = datetime.now(UTC)
    state_row = OAuthStateRow(
        state_hash="h1",
        user_id="user-1",
        auth_mode="oss",
        session_id=None,
        user_email=None,
        provider="google",
        service="calendar",
        oauth_client_id="123456-client.apps.googleusercontent.com",
        intent="connect",
        code_verifier="verifier-1",
        requested_scopes=f"{GOOGLE_SCOPE_OPENID} {GOOGLE_SCOPE_EMAIL} {GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS_RO}",
        redirect_uri="https://dalton.example.com/api/v1/dalton/integrations/google/callback",
        return_to="/settings?tab=integrations",
        expires_at=now + timedelta(minutes=5),
        created_at=now,
    )

    g_client = create_autospec(GoogleOAuthClient, instance=True)
    # Google silently merged calendar.events (write scope!) via include_granted_scopes=true
    g_client.exchange_code.return_value = OAuthTokenResponse(
        access_token="ya29.extra-write",
        refresh_token="1//extra-write",
        expires_in=3600,
        expires_at=now + timedelta(hours=1),
        scope=f"{GOOGLE_SCOPE_OPENID} {GOOGLE_SCOPE_EMAIL} {GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS}",
        id_token="id.tok.jwt",
    )
    g_client.verify_id_token.return_value = GoogleIdTokenClaims(
        sub="sub-user-1",
        email="u1@example.com",
        email_verified=True,
        aud=state_row.oauth_client_id,
        iss="https://accounts.google.com",
        exp=int((now + timedelta(hours=1)).timestamp()),
    )

    finalize_spy = create_autospec(oauth_mod._finalize_connection)
    stage_spy = create_autospec(oauth_mod._stage_pending_confirmation)
    abandon_spy = create_autospec(oauth_mod._revoke_abandoned_google_token)

    with (
        patch.object(oauth_mod, "_claim_google_oauth_state_coordinated", autospec=True, return_value=(state_row, False, False)),
        patch.object(oauth_mod, "require_personal_integration_capability", autospec=True, return_value=CapabilityId.GOOGLE_CALENDAR),
        patch.object(oauth_mod, "_load_provider_oauth_credentials", autospec=True, return_value=(state_row.oauth_client_id, "secret")),
        patch.object(oauth_mod, "_verify_original_session_for_callback", autospec=True, return_value=None),
        patch.object(integrations_db, "has_running_local_purge_for_service", autospec=True, return_value=False),
        patch.object(integrations_db, "has_inflight_google_revoke_for_project_sub", autospec=True, return_value=False),
        patch.object(integrations_db, "has_other_user_google_account_claim", autospec=True, return_value=False),
        patch.object(integrations_db, "list_user_connections", autospec=True, return_value=[]),
        patch.object(integrations_db, "delete_oauth_state", autospec=True, return_value=None),
        patch.object(oauth_mod, "_finalize_connection", finalize_spy),
        patch.object(oauth_mod, "_stage_pending_confirmation", stage_spy),
        patch.object(oauth_mod, "_revoke_abandoned_google_token", abandon_spy),
    ):
        res = await oauth_mod.handle_oauth_callback(
            provider="google",
            code="auth-code-1",
            state="raw-state-1",
            google_client=g_client,
        )

    assert res.status == "error"
    assert res.error_code == "unexpected_write_scopes"
    assert "未请求的写入权限" in (res.error_message or "")
    finalize_spy.assert_not_awaited()
    stage_spy.assert_not_awaited()
    abandon_spy.assert_awaited_once()


# ---------------------------------------------------------------------------
# 5. Tracker Calendar Disconnect Cleanup, Reconcile Endpoints & Weekly Recovery
# ---------------------------------------------------------------------------


















# ---------------------------------------------------------------------------
# 5. Probe Leftovers (drain unsettled statuses, deployment .env, UTC DST window)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_probe_drain_counts_pending_waiting_and_running_and_loads_deployment_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = _load_probe_module()
    env_file = tmp_path / "deploy.env"
    env_file.write_text(
        "DALTON_TRACKER_CALENDAR_OWNER_ID=22222222-3333-4444-5555-666666666666\n"
        "DALTON_TRACKER_CALENDAR_AUTOMATION_ID=aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee\n",
        encoding="utf-8",
    )
    fake_env: dict[str, str] = {"DALTON_TRACKER_CALENDAR_OWNER_ID": "existing-wins"}
    applied = probe.load_deployment_env(env_file=env_file, environ=fake_env)
    assert fake_env["DALTON_TRACKER_CALENDAR_OWNER_ID"] == "existing-wins"
    assert fake_env["DALTON_TRACKER_CALENDAR_AUTOMATION_ID"] == "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    assert "DALTON_TRACKER_CALENDAR_AUTOMATION_ID" in applied
    assert "DALTON_TRACKER_CALENDAR_OWNER_ID" not in applied

    # Verify _count_running_executions SQL queries pending, waiting, and running statuses
    seen_sql: list[tuple[str, Any]] = []

    class _Cur:
        async def __aenter__(self) -> _Cur:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def execute(self, sql: str, params: Any = None) -> None:
            seen_sql.append((sql, params))

        async def fetchone(self) -> dict[str, Any]:
            return {"running_count": 2}

    class _Conn:
        def cursor(self, **_kwargs: Any) -> _Cur:
            return _Cur()

    count = await probe._count_running_executions(
        ["aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"], conn=_Conn()
    )
    assert count == 2
    assert seen_sql[0][1][1] == ["pending", "waiting", "running"]


def test_probe_explicit_env_file_read_or_parse_failure_aborts_before_db_or_bridge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    probe = _load_probe_module()

    # Pre-populate process env with another environment's settings to prove the probe
    # NEVER silently falls back to current process env when explicit --env-file fails.
    monkeypatch.setenv("DB_NAME", "other_env_db")
    monkeypatch.setenv("DALTON_BRIDGE_URL", "http://127.0.0.1:8960")
    monkeypatch.setenv("DALTON_TRACKER_CALENDAR_OWNER_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.delenv("DALTON_ENV_FILE", raising=False)

    drain_spy = create_autospec(probe.run_drain)
    write_spy = create_autospec(probe.run_prod_write_roundtrip)
    db_pool_spy = create_autospec(probe.open_probe_db_pool)
    bridge_spy = create_autospec(probe.fetch_bridge_tracker_runtime_info)
    monkeypatch.setattr(probe, "run_drain", drain_spy)
    monkeypatch.setattr(probe, "run_prod_write_roundtrip", write_spy)
    monkeypatch.setattr(probe, "open_probe_db_pool", db_pool_spy)
    monkeypatch.setattr(probe, "fetch_bridge_tracker_runtime_info", bridge_spy)

    missing_env = tmp_path / "does_not_exist.env"
    dir_env = tmp_path / "dir.env"
    dir_env.mkdir()
    real_env = tmp_path / "real.env"
    real_env.write_text("DB_NAME=target_db\n", encoding="utf-8")
    symlink_env = tmp_path / "sym.env"
    symlink_env.symlink_to(real_env)
    bad_utf8_env = tmp_path / "bad_utf8.env"
    bad_utf8_env.write_bytes(b"\xff\xfeDB_NAME=bad\n")
    no_eq_env = tmp_path / "no_eq.env"
    no_eq_env.write_text("DB_NAME=ok\nMALFORMED_LINE_WITHOUT_EQUALS\n", encoding="utf-8")
    unclosed_quote_env = tmp_path / "unclosed.env"
    unclosed_quote_env.write_text('DB_NAME="unterminated\n', encoding="utf-8")
    bad_key_env = tmp_path / "bad_key.env"
    bad_key_env.write_text("123BAD=value\n", encoding="utf-8")

    failing_argvs: list[list[str]] = [
        ["--env-file", str(missing_env), "drain", "--target", "calendar"],
        [f"--env-file={missing_env}", "prod-write-roundtrip"],
        ["--env-file", str(dir_env), "drain", "--target", "calendar"],
        ["--env-file", str(symlink_env), "drain", "--target", "calendar"],
        ["--env-file", str(bad_utf8_env), "drain", "--target", "calendar"],
        ["--env-file", str(no_eq_env), "drain", "--target", "calendar"],
        ["--env-file", str(unclosed_quote_env), "prod-write-roundtrip"],
        ["--env-file", str(bad_key_env), "drain", "--target", "calendar"],
        ["--env-file=", "drain", "--target", "calendar"],
    ]

    unreadable_env = tmp_path / "unreadable.env"
    unreadable_env.write_text("DB_NAME=secret_db\n", encoding="utf-8")
    chmod_tested = False
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        unreadable_env.chmod(0o000)
        chmod_tested = True
        failing_argvs.append(["--env-file", str(unreadable_env), "drain", "--target", "calendar"])

    try:
        for argv in failing_argvs:
            rc = probe.main(argv)
            captured = capsys.readouterr()
            assert rc == 1, f"expected exit 1 for {argv}, got {rc}"
            payload = json.loads(captured.out)
            assert payload["ok"] is False
            assert payload["error_code"] == "env_file_load_failed"
            assert captured.err.strip()
            drain_spy.assert_not_called()
            write_spy.assert_not_called()
            db_pool_spy.assert_not_called()
            bridge_spy.assert_not_called()
    finally:
        if chmod_tested:
            unreadable_env.chmod(0o600)

    # Explicit DALTON_ENV_FILE pointing to missing/corrupt file also raises without mutating environ
    fake_env = {"DALTON_ENV_FILE": str(missing_env), "DB_NAME": "other_env_db"}
    with pytest.raises(probe.DeploymentEnvFileError):
        probe.load_deployment_env(environ=fake_env)
    assert fake_env == {"DALTON_ENV_FILE": str(missing_env), "DB_NAME": "other_env_db"}

    # Implicit default REPO_ROOT/.env missing remains non-fatal when no explicit env file is given
    monkeypatch.setattr(probe, "REPO_ROOT", tmp_path / "empty_repo")
    default_env: dict[str, str] = {}
    assert probe.load_deployment_env(environ=default_env) == {}


def test_probe_400_day_window_uses_utc_across_dst_boundary() -> None:
    probe = _load_probe_module()
    # 2027-10-05 is EDT (-04:00); +B1_UTC_WINDOW_DAYS lands in EST (-05:00).
    dst_ref = datetime(2027, 10, 5, 10, 0, tzinfo=ZoneInfo("America/New_York"))
    list_start, list_end = probe._compute_utc_bounded_est_edt_window(dst_ref)
    validated = tc._validate_operation_arguments(
        "list_events",
        {
            "time_min": list_start.isoformat(),
            "time_max": list_end.isoformat(),
        },
    )
    assert validated["ok"] is True, validated
    t_min = list_start.astimezone(UTC)
    t_max = list_end.astimezone(UTC)
    assert timedelta(0) < (t_max - t_min) <= tc.TRACKER_GCAL_MAX_WINDOW
    spans_est_edt, _offsets = probe._window_spans_est_and_edt(list_start, list_end)
    assert spans_est_edt is True




# ---------------------------------------------------------------------------
# 7. Round 2 Review Fixes (Items #2-#8 + Low Items)
# ---------------------------------------------------------------------------










@pytest.mark.asyncio
async def test_feishu_send_status_official_details_and_sanitized_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item #6 + Low item:
    1. Official Feishu Mail v1 ``data.details`` with object ``recipient`` parses mail_address &
       flags single bounce (3) and approval rejection (6).
    2. FeishuMailAPIError strips upstream raw ``msg`` on both Mail API & tenant_access_token errors.
    """
    # Single bounce in official data.details structure
    parsed_bounce = fm.normalize_feishu_send_status(
        {
            "details": [
                {
                    "recipient": {
                        "mail_address": "bounced@everflow.cn",
                        "name": "Bounced User",
                        "user_id": "ou_bounce_1",
                    },
                    "status": 3,
                }
            ]
        },
        message_id="msg-bounce-1",
    )
    assert parsed_bounce["has_bounce_or_reject"] is True
    assert parsed_bounce["recipients"] == [
        {
            "mail_address": "bounced@everflow.cn",
            "name": "Bounced User",
            "user_id": "ou_bounce_1",
            "status_code": 3,
            "status": "bounced",
            "status_label": "退信",
        }
    ]

    # Delivered + approval rejected in official data.details structure
    parsed_mix = fm.normalize_feishu_send_status(
        {
            "details": [
                {"recipient": {"mail_address": "ok@everflow.cn"}, "status": 4},
                {"recipient": {"mail_address": "rej@everflow.cn"}, "status": 6},
            ]
        },
        message_id="msg-mix-1",
    )
    assert parsed_mix["has_bounce_or_reject"] is True
    assert [r["mail_address"] for r in parsed_mix["recipients"]] == ["ok@everflow.cn", "rej@everflow.cn"]
    assert [r["status"] for r in parsed_mix["recipients"]] == ["delivered", "approval_rejected"]

    # Error sanitization: upstream raw msg with sensitive string MUST NOT leak into exception text
    http_client = create_autospec(httpx.AsyncClient, instance=True)
    http_client.request.return_value = _json_response(
        403, {"code": 1230002, "msg": "SENSITIVE_UPSTREAM_SECRET_VALUE"}
    )
    personal = fm.FeishuPersonalMailClient(http_client=http_client)
    with pytest.raises(fm.FeishuMailAPIError) as mail_exc:
        await personal.list_folders(access_token="u-tok")
    assert "SENSITIVE_UPSTREAM_SECRET_VALUE" not in str(mail_exc.value)
    assert "list_folders" in str(mail_exc.value)
    assert "403" in str(mail_exc.value)
    assert "1230002" in str(mail_exc.value)

    http_client.post.return_value = _json_response(
        400, {"code": 10014, "msg": "SECRET_APP_SECRET_ECHO"}
    )
    monkeypatch.setenv("DALTON_FEISHU_PUBLIC_MAILBOX_ID", "pub@everflow.cn")
    public_cli = fm.FeishuPublicMailboxClient(http_client=http_client)
    with patch.object(
        fm,
        "get_credential_group",
        autospec=True,
        return_value=CredentialGroupResult(
            group="feishu_app",
            source="saved",
            ready=True,
            revision=1,
            values={"DALTON_FEISHU_APP_ID": "cli_a", "DALTON_FEISHU_APP_SECRET": "sec_a"},
        ),
    ):
        with pytest.raises(fm.FeishuMailAPIError) as tok_exc:
            await public_cli.get_tenant_access_token()
    assert "SECRET_APP_SECRET_ECHO" not in str(tok_exc.value)
    assert "tenant_access_token" in str(tok_exc.value)
    assert "400" in str(tok_exc.value)
    assert "10014" in str(tok_exc.value)


@pytest.mark.asyncio
async def test_feishu_mail_allow_send_mail_rejected_400_in_authorize_and_preferences(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item #7: In Batch 2 Step 1, allow_send_mail=true returns 400 on both authorize and PATCH."""
    from src.dalton.app import integrations_router as ir

    monkeypatch.setenv("DALTON_ENABLED", "1")
    app = FastAPI()
    app.include_router(ir.router)
    app.dependency_overrides[ir.require_integration_web_session] = lambda: ir.IntegrationSessionContext(
        user_id="user-1", auth_mode="local", session_id="s1", user_email=None
    )
    now = datetime.now(UTC)
    feishu_row = IntegrationRow(
        user_id="user-1",
        provider="feishu",
        service="mail",
        oauth_client_id="cli_feishu",
        provider_account_id="ou_1",
        provider_union_id=None,
        provider_email="u1@everflow.cn",
        granted_scopes="offline_access mail:user_mailbox.message:readonly",
        status=IntegrationStatus.CONNECTED,
        auth_epoch=1,
        authorized_at=now,
        token_generation=1,
        refresh_inflight_gen=None,
        refresh_started_at=None,
        expires_at=now + timedelta(hours=1),
        last_refresh_at=now,
        needs_reauth_at=None,
        last_error_code=None,
        reauth_notified_at=None,
        preferences={},
        created_at=now,
        updated_at=now,
        has_access_token=True,
        has_refresh_token=True,
    )
    with (
        patch.object(ir, "require_personal_integration_capability", autospec=True, return_value=CapabilityId.FEISHU_MAIL),
        patch.object(ir.db, "get_connection", autospec=True, return_value=feishu_row),
    ):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            r_auth = await client.post(
                "/api/v1/dalton/integrations/feishu/mail/authorize",
                json={"allow_send_mail": True},
            )
            assert r_auth.status_code == 400
            assert r_auth.json()["code"] == "feishu_mail_send_not_enabled"

            r_patch = await client.patch(
                "/api/v1/dalton/integrations/feishu/mail",
                json={"allow_send_mail": True},
            )
            assert r_patch.status_code == 400
            assert r_patch.json()["code"] == "feishu_mail_send_not_enabled"

    # Service layer also rejects allow_send_mail=True directly
    with pytest.raises(oauth_mod.PersonalIntegrationError) as exc_info:
        await oauth_mod.start_oauth_authorization(
            user_id="user-1",
            provider="feishu",
            service="mail",
            auth_mode="local",
            allow_send_mail=True,
        )
    assert exc_info.value.status_code == 400
    assert exc_info.value.code == "feishu_mail_send_not_enabled"


@pytest.mark.asyncio
async def test_google_callback_allows_sibling_persisted_write_scope_and_refresh_rejects_escalated_write_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item #8:
    1. Shared allowed-scope definition = requested ∪ user's other persisted connections under the
       same (google_project, account): connecting Gmail when same user+account already persisted
       google/calendar with calendar.events ALLOWS calendar.events merged via include_granted_scopes.
    2. Refresh returning an ungranted write scope (not in current row ∪ other persisted connections
       under same project+account) refuses to save tokens/scopes, marks needs_reauth, and prompts reauth.
    """
    monkeypatch.setenv("DALTON_ENABLED", "1")
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "test-enc-key")
    now = datetime.now(UTC)

    persisted_cal_with_write = IntegrationRow(
        user_id="user-1",
        provider="google",
        service="calendar",
        oauth_client_id="123456-clientA.apps.googleusercontent.com",
        provider_account_id="sub-1",
        provider_union_id=None,
        provider_email="u1@example.com",
        granted_scopes=f"{GOOGLE_SCOPE_OPENID} {GOOGLE_SCOPE_EMAIL} {GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS}",
        status=IntegrationStatus.CONNECTED,
        auth_epoch=1,
        authorized_at=now,
        token_generation=1,
        refresh_inflight_gen=None,
        refresh_started_at=None,
        expires_at=now + timedelta(hours=1),
        last_refresh_at=now,
        needs_reauth_at=None,
        last_error_code=None,
        reauth_notified_at=None,
        preferences={},
        created_at=now,
        updated_at=now,
        has_access_token=True,
        has_refresh_token=True,
    )

    # 1. Shared checker allows calendar.events when connecting google/mail on SAME (project 123456, sub-1)
    with patch.object(
        integrations_db, "list_user_connections", autospec=True, return_value=[persisted_cal_with_write]
    ):
        unexpected_same_proj = await oauth_mod._check_unexpected_google_write_scopes(
            user_id="user-1",
            service="mail",
            google_project="123456",
            provider_account_id="sub-1",
            granted_scopes=[GOOGLE_SCOPE_GMAIL_READONLY, GOOGLE_SCOPE_CALENDAR_EVENTS],
            base_scopes=[GOOGLE_SCOPE_GMAIL_READONLY],
        )
        assert unexpected_same_proj == []

        # Still rejects ungranted gmail.modify!
        unexpected_extra = await oauth_mod._check_unexpected_google_write_scopes(
            user_id="user-1",
            service="mail",
            google_project="123456",
            provider_account_id="sub-1",
            granted_scopes=[
                GOOGLE_SCOPE_GMAIL_READONLY,
                GOOGLE_SCOPE_CALENDAR_EVENTS,
                "https://www.googleapis.com/auth/gmail.modify",
            ],
            base_scopes=[GOOGLE_SCOPE_GMAIL_READONLY],
        )
        assert unexpected_extra == ["https://www.googleapis.com/auth/gmail.modify"]

    # 2. Refresh commit rejects escalated write scope WITHOUT saving tokens/scopes and prompts reauth
    readonly_cal_row = dc_replace(
        persisted_cal_with_write,
        granted_scopes=f"{GOOGLE_SCOPE_OPENID} {GOOGLE_SCOPE_EMAIL} {GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS_RO}",
    )
    executed_sql: list[str] = []

    class _TxCur:
        async def __aenter__(self) -> _TxCur:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def execute(self, sql: str, _params: Any = None) -> None:
            executed_sql.append(" ".join(sql.split()))

        async def fetchone(self) -> Any:
            return None

    class _TxConn:
        def cursor(self, **_kwargs: Any) -> _TxCur:
            return _TxCur()

        @asynccontextmanager
        async def transaction(self) -> Any:
            yield

    @asynccontextmanager
    async def _fake_db(_conn: Any = None) -> Any:
        yield _TxConn()

    with (
        patch.object(oauth_mod, "get_db_connection", _fake_db),
        patch.object(integrations_db, "list_connections_by_account", autospec=True, return_value=[readonly_cal_row]),
        patch.object(integrations_db, "list_user_connections", autospec=True, return_value=[readonly_cal_row]),
    ):
        with pytest.raises(oauth_mod.IntegrationNeedsReauthError) as reauth_exc:
            await oauth_mod._commit_refresh_success_tx(
                user_id="user-1",
                provider="google",
                service="calendar",
                start_client_id=readonly_cal_row.oauth_client_id,
                start_sub=readonly_cal_row.provider_account_id,
                start_auth_epoch=readonly_cal_row.auth_epoch,
                start_token_gen=readonly_cal_row.token_generation,
                token_resp=OAuthTokenResponse(
                    access_token="escalated-at",
                    refresh_token="escalated-rt",
                    expires_in=3600,
                    expires_at=now + timedelta(hours=1),
                    scope=f"{GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS}",
                ),
                required_scopes=None,
            )

    assert reauth_exc.value.code == "unexpected_write_scopes"
    # Verify tokens & escalated scopes were NEVER saved; only status='needs_reauth' was written!
    assert any("status = 'needs_reauth'" in s and "unexpected_write_scopes" in s for s in executed_sql)
    assert not any("pgp_sym_encrypt" in s for s in executed_sql)
    assert not any("granted_scopes =" in s for s in executed_sql)


# ---------------------------------------------------------------------------
# 8. Round 3 Review Fixes (Codex H1/H2/H3/M1/M3/M4/M5 & Carbon H1/H2/M1/L1)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r3_m5_feishu_mail_callback_and_refresh_reject_send_write_scopes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex M5: Feishu personal mail OAuth callback and single-flight refresh MUST refuse
    to save tokens containing send/write scopes (e.g. mail:user_mailbox.message:send),
    transitioning refresh rows to needs_reauth with code='unexpected_write_scopes'.
    """
    from src.dalton.integrations.constants import (
        FEISHU_MAIL_READONLY_SCOPES,
        FEISHU_MAIL_SEND_SCOPE,
        is_feishu_mail_write_scope,
    )
    from src.dalton.integrations.oauth_clients import FeishuOAuthClient

    # 1. Scope classification
    for ro in FEISHU_MAIL_READONLY_SCOPES:
        assert is_feishu_mail_write_scope(ro) is False
    assert is_feishu_mail_write_scope(FEISHU_MAIL_SEND_SCOPE) is True
    assert is_feishu_mail_write_scope("mail:user_mailbox.folder:write") is True
    assert is_feishu_mail_write_scope("mail:user_mailbox.message") is True

    # 2. Callback rejects Feishu token containing mail:user_mailbox.message:send
    monkeypatch.setenv("DALTON_ENABLED", "1")
    monkeypatch.setenv("DALTON_AUTH_MODE", "oss")
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "test-key-feishu-r3")
    now = datetime.now(UTC)
    ro_str = " ".join(FEISHU_MAIL_READONLY_SCOPES)
    state_row = OAuthStateRow(
        state_hash="hf1",
        user_id="user-f1",
        auth_mode="oss",
        session_id=None,
        user_email=None,
        provider="feishu",
        service="mail",
        oauth_client_id="cli_feishu_mail_r3",
        intent="connect",
        code_verifier="verifier-f1",
        requested_scopes=ro_str,
        redirect_uri="https://dalton.example.com/api/v1/dalton/integrations/feishu/callback",
        return_to="/settings?tab=integrations",
        expires_at=now + timedelta(minutes=5),
        created_at=now,
    )
    f_client = create_autospec(FeishuOAuthClient, instance=True)
    f_client.exchange_code.return_value = OAuthTokenResponse(
        access_token="u-feishu-send-at",
        refresh_token="ur-feishu-send-rt",
        expires_in=7200,
        expires_at=now + timedelta(hours=2),
        scope=f"{ro_str} {FEISHU_MAIL_SEND_SCOPE}",
    )
    f_client.get_user_info.return_value = SimpleNamespace(
        open_id="ou_f1",
        union_id="on_f1",
        email="f1@example.com",
    )
    finalize_spy = create_autospec(oauth_mod._finalize_connection)
    with (
        patch.object(oauth_mod, "_claim_feishu_oauth_state_coordinated", autospec=True, return_value=(state_row, False)),
        patch.object(oauth_mod, "require_personal_integration_capability", autospec=True, return_value=CapabilityId.FEISHU_MAIL),
        patch.object(oauth_mod, "_load_provider_oauth_credentials", autospec=True, return_value=(state_row.oauth_client_id, "secret")),
        patch.object(oauth_mod, "_verify_original_session_for_callback", autospec=True, return_value=None),
        patch.object(integrations_db, "has_running_local_purge_for_service", autospec=True, return_value=False),
        patch.object(integrations_db, "delete_oauth_state", autospec=True, return_value=None),
        patch.object(oauth_mod, "_finalize_connection", finalize_spy),
    ):
        res = await oauth_mod.handle_oauth_callback(
            provider="feishu",
            code="feishu-code-1",
            state="raw-state-f1",
            feishu_client=f_client,
        )
    assert res.status == "error"
    assert res.error_code == "unexpected_write_scopes"
    finalize_spy.assert_not_awaited()

    # 3. Refresh commit rejects Feishu mail token returning historical send scope -> needs_reauth, NO token saved
    feishu_row = IntegrationRow(
        user_id="user-f1",
        provider="feishu",
        service="mail",
        oauth_client_id="cli_feishu_mail_r3",
        provider_account_id="ou_f1",
        provider_union_id="on_f1",
        provider_email="f1@example.com",
        granted_scopes=ro_str,
        status=IntegrationStatus.CONNECTED,
        auth_epoch=1,
        authorized_at=now,
        token_generation=2,
        refresh_inflight_gen=None,
        refresh_started_at=None,
        expires_at=now + timedelta(minutes=5),
        last_refresh_at=now,
        needs_reauth_at=None,
        last_error_code=None,
        reauth_notified_at=None,
        preferences={},
        created_at=now,
        updated_at=now,
        has_access_token=True,
        has_refresh_token=True,
    )
    executed_sql: list[str] = []

    class _TxCur:
        async def __aenter__(self) -> _TxCur:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def execute(self, sql: str, _params: Any = None) -> None:
            executed_sql.append(" ".join(sql.split()))

    class _TxConn:
        def cursor(self, **_kwargs: Any) -> _TxCur:
            return _TxCur()

        @asynccontextmanager
        async def transaction(self) -> Any:
            yield

    @asynccontextmanager
    async def _fake_db(_conn: Any = None) -> Any:
        yield _TxConn()

    with (
        patch.object(oauth_mod, "get_db_connection", _fake_db),
        patch.object(integrations_db, "get_connection", autospec=True, return_value=feishu_row),
    ):
        with pytest.raises(oauth_mod.IntegrationNeedsReauthError) as reauth_exc:
            await oauth_mod._commit_refresh_success_tx(
                user_id="user-f1",
                provider="feishu",
                service="mail",
                start_client_id=feishu_row.oauth_client_id,
                start_sub=feishu_row.provider_account_id,
                start_auth_epoch=feishu_row.auth_epoch,
                start_token_gen=feishu_row.token_generation,
                token_resp=OAuthTokenResponse(
                    access_token="u-new-send-at",
                    refresh_token="ur-new-send-rt",
                    expires_in=7200,
                    expires_at=now + timedelta(hours=2),
                    scope=f"{ro_str} {FEISHU_MAIL_SEND_SCOPE}",
                ),
                required_scopes=None,
            )

    assert reauth_exc.value.code == "unexpected_write_scopes"
    assert any("status = 'needs_reauth'" in s and "unexpected_write_scopes" in s for s in executed_sql)
    assert not any("pgp_sym_encrypt" in s for s in executed_sql)
    assert not any("granted_scopes =" in s for s in executed_sql)



def test_probe_parser_rejects_abbreviated_env_file_option() -> None:
    """D9 merge review: `--env` / `--env-f` must not be accepted as abbreviations of
    `--env-file`, since the pre-scan that aborts on unreadable env files only knows the full name."""
    from scripts.dalton.ops import gws_migration_probe as probe

    parser = probe.build_parser()
    for abbreviated in ("--env", "--env-f"):
        with pytest.raises(SystemExit):
            parser.parse_args([abbreviated, "/nonexistent.env", "drain"])

