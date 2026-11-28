"""Batch 2 Step 1 unit tests:
1. Feishu Mail dual-identity clients (personal 'me' w/ send_status, no send + public mailbox app-identity read-only).
2. FEISHU_MAIL capability & route registration.
3. Tracker calendar disconnect cleanup (workspace-first, bound calendar_id, snapshot before delete),
   reconcile endpoints, bridge forwarding, weekly scan recovery, and calendar-purge-drill guards.
4. Batch 1 leftovers:
   - d065 conversation digest version coordination (concurrent same-member purges + lease-expiry recovery)
   - Google OAuth callback rejection of unrequested write scopes (include_granted_scopes=true)
   - gws_migration_probe.py: drain pending/waiting/running, deployment .env loading, UTC 400-day DST window

All test doubles strictly use ``create_autospec``.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
from contextlib import asynccontextmanager
from dataclasses import replace as dc_replace
from datetime import UTC, datetime, timedelta
import importlib.util
import json
from pathlib import Path
import sys
from typing import Any
from unittest.mock import create_autospec, patch
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import FastAPI
import httpx
import pytest

from ptc_agent.agent.backends.sandbox import SandboxBackend
from src.dalton.app import tracker_calendar_router as tc_router
from src.dalton.capabilities import (
    DALTON_ROUTE_CAPABILITY_REGISTRY,
    CapabilityId,
    effective_capabilities,
)
from src.dalton.database import user_integrations as integrations_db
from src.dalton.database.user_integrations import (
    IntegrationRow,
    IntegrationStatus,
    LocalPurgeStatus,
    OAuthStateRow,
    PurgeLedgerRow,
    RemoteRevokeStatus,
    TriggerReason,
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
from src.dalton.integrations.google_calendar import GoogleCalendarMCPClient
from src.dalton.integrations.lock_guard import advisory_lock_http_guard, track_advisory_lock
from src.dalton.integrations.oauth_clients import (
    GoogleIdTokenClaims,
    GoogleOAuthClient,
    OAuthTokenResponse,
)
from src.dalton.migrations.versions import d065_conversation_digest_versions as d065_mod
from src.dalton.profile import DeploymentProfile
from src.dalton.sandbox_caller_identity import sign_caller_token
from src.dalton.services import integration_data_purge as purge_mod
from src.dalton.services import user_integrations_lifecycle as lifecycle_mod
from src.dalton.services import user_integrations_oauth as oauth_mod

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DALTON = REPO_ROOT / "scripts" / "dalton"
if str(SCRIPTS_DALTON) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DALTON))

import researchdata_bridge as rb  # noqa: E402
import source_identity  # noqa: E402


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


def _load_richard_earnings_module() -> Any:
    mod_name = "richard_earnings_b2s1"
    cached = sys.modules.get(mod_name)
    if cached is not None:
        return cached
    path = (
        REPO_ROOT
        / "plugins"
        / "dalton"
        / "skills"
        / "dalton-richard-earnings"
        / "scripts"
        / "richard_earnings.py"
    )
    spec = importlib.util.spec_from_file_location(mod_name, path)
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


def test_feishu_mail_capability_defaults_and_reconcile_route_registry(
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
            ("tracker_calendar_router.py", "tracker_calendar_reconcile_status_endpoint")
        ]
        == CapabilityId.FUND_AUTOMATIONS
    )
    assert (
        DALTON_ROUTE_CAPABILITY_REGISTRY[
            ("tracker_calendar_router.py", "tracker_calendar_reconcile_ack_endpoint")
        ]
        == CapabilityId.FUND_AUTOMATIONS
    )


# ---------------------------------------------------------------------------
# 3. Batch 1 Leftover #1: d065 Conversation Digest Version Coordination
# ---------------------------------------------------------------------------


def test_d065_migration_revisions_and_sql() -> None:
    assert d065_mod.revision == "d065"
    assert d065_mod.down_revision == "d064"
    up_sql: list[str] = []
    down_sql: list[str] = []
    with patch.object(d065_mod.op, "execute", side_effect=up_sql.append):
        d065_mod.upgrade()
    with patch.object(d065_mod.op, "execute", side_effect=down_sql.append):
        d065_mod.downgrade()
    assert any("dalton_conversation_digest_versions" in s for s in up_sql)
    assert any("DROP TABLE IF EXISTS dalton_conversation_digest_versions" in s for s in down_sql)


@pytest.mark.asyncio
async def test_concurrent_same_member_digest_redraw_re_renders_when_version_bumps_mid_io() -> None:
    """Two purges for the same member hit the same date_et:
    Purge A claims v1 while card_B is still active; during Purge A's sandbox I/O,
    Purge B retracts card_B (bumping version 1 -> 2). Purge A detects version mismatch
    in Phase C, releases, re-reads v2 (without card_B), and writes the clean v2 digest.
    """
    state: dict[str, Any] = {
        "version": 1,
        "rendered_version": 0,
        "writer_gen": 0,
        "inflight_until": None,
        "cards": [
            {
                "card_id": "card_B",
                "date_et": "2026-11-27",
                "status": "active",
                "tickers": ["NVDA"],
                "rendered_locations": [{"target": "company", "ticker": "NVDA", "workspace_id": "w1", "path": "conversations/2026-11-27.md"}],
            },
            {
                "card_id": "card_keep",
                "date_et": "2026-11-27",
                "status": "active",
                "tickers": ["NVDA"],
                "rendered_locations": [],
            },
        ],
    }

    class _SimCursor:
        def __init__(self) -> None:
            self._one: dict[str, Any] | None = None
            self._many: list[dict[str, Any]] = []

        async def __aenter__(self) -> _SimCursor:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def execute(self, sql: str, params: Any = None) -> None:
            s = " ".join(sql.split())
            if "to_regclass('public.dalton_conversation_digest_versions')" in s:
                self._one = {"tbl": "dalton_conversation_digest_versions"}
                return
            if s.startswith("INSERT INTO dalton_conversation_digest_versions"):
                min_v = int(params[2]) if params and len(params) >= 3 else 1
                state["version"] = max(state["version"], min_v)
                self._one = {"version": state["version"]}
                return
            if "AS is_busy FROM dalton_conversation_digest_versions" in s:
                self._one = {
                    "version": state["version"],
                    "rendered_version": state["rendered_version"],
                    "writer_gen": state["writer_gen"],
                    "is_busy": state["inflight_until"] is not None,
                }
                return
            if "SET writer_gen = writer_gen + 1" in s:
                state["writer_gen"] += 1
                state["inflight_until"] = "active"
                self._one = {"version": state["version"], "writer_gen": state["writer_gen"]}
                return
            if "FROM dalton_conversation_cards" in s:
                excl = set(params[1]) if params and len(params) >= 2 else set()
                self._many = [dict(c) for c in state["cards"] if c["card_id"] not in excl]
                return
            if "SELECT version, writer_gen FROM dalton_conversation_digest_versions" in s:
                self._one = {"version": state["version"], "writer_gen": state["writer_gen"]}
                return
            if "SET rendered_version = GREATEST" in s:
                state["rendered_version"] = max(state["rendered_version"], int(params[0]))
                state["inflight_until"] = None
                return
            if "SET inflight_until = NULL" in s:
                state["inflight_until"] = None
                return
            if "SET version = version + 1" in s:
                state["version"] += 1
                return

        async def fetchone(self) -> dict[str, Any] | None:
            return self._one

        async def fetchall(self) -> list[dict[str, Any]]:
            return list(self._many)

    class _SimConn:
        def cursor(self, **_kwargs: Any) -> _SimCursor:
            return _SimCursor()

        @asynccontextmanager
        async def transaction(self) -> Any:
            yield

    @asynccontextmanager
    async def _sim_db(_conn: Any = None) -> Any:
        yield _SimConn()

    written_snapshots: list[list[str]] = []

    async def _fake_render(cards: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
        active_ids = [c["card_id"] for c in cards if c.get("status", "active") == "active"]
        written_snapshots.append(active_ids)
        if len(written_snapshots) == 1:
            # Simulate Purge B retracting card_B and bumping version 1 -> 2 mid-I/O!
            state["cards"][0]["status"] = "retracted"
            state["version"] = 2
        return {"rendered_dates": kwargs.get("target_dates") or []}

    from src.dalton.conversations import render as render_mod

    render_spy = create_autospec(
        render_mod.render_and_write_conversation_digests, side_effect=_fake_render
    )
    plan = purge_mod._ConversationCardDigestPlan(
        thread_id="t-a",
        card_ids=["card_A"],
        affected_dates=["2026-11-27"],
        retracted_stubs=[
            {
                "card_id": "card_A",
                "date_et": "2026-11-27",
                "status": "retracted",
                "tickers": ["NVDA"],
                "rendered_locations": [],
            }
        ],
        min_versions={"2026-11-27": 1},
    )

    with (
        patch.object(purge_mod, "get_db_connection", _sim_db),
        patch.object(render_mod, "render_and_write_conversation_digests", render_spy),
    ):
        await purge_mod._execute_conversation_card_digest_redraw(plan, user_id="u-1")

    # First render wrote stale v1 (with card_B); Purge A caught version=2 in Phase C
    # and immediately re-rendered clean v2 (ONLY card_keep active).
    assert written_snapshots == [["card_B", "card_keep"], ["card_keep"]]
    assert state["rendered_version"] == 2
    assert state["inflight_until"] is None


@pytest.mark.asyncio
async def test_stale_digest_writer_rejected_before_file_and_db_index_write_and_heartbeat_renews() -> None:
    """1. Stale writer whose lease was taken over by Writer B (who already published clean v2)
    is atomically rejected by ``write_guard.verify_before_file_write`` BEFORE writing the sandbox
    file or updating ``workspace_files``, and does NOT bump version or overwrite Writer B's output.
    2. During a slow healthy render, the ``writer_gen`` heartbeat periodically renews
    ``inflight_until`` so the lease stays alive without being stolen.
    """
    from src.dalton.conversations import render as render_mod

    state: dict[str, Any] = {
        "version": 1,
        "rendered_version": 0,
        "writer_gen": 0,
        "lease_active": False,
        "renew_calls": 0,
        "version_bumps": 0,
    }

    class _SimCursor:
        def __init__(self) -> None:
            self._one: dict[str, Any] | None = None
            self._many: list[dict[str, Any]] = []

        async def __aenter__(self) -> _SimCursor:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def execute(self, sql: str, params: Any = None) -> None:
            s = " ".join(sql.split())
            self._one = None
            self._many = []
            if s.startswith("INSERT INTO dalton_conversation_digest_versions"):
                min_v = int(params[2]) if params and len(params) >= 3 else 1
                state["version"] = max(state["version"], min_v)
                self._one = {"version": state["version"]}
                return
            if "AS is_busy FROM dalton_conversation_digest_versions" in s:
                self._one = {
                    "version": state["version"],
                    "rendered_version": state["rendered_version"],
                    "writer_gen": state["writer_gen"],
                    "is_busy": state["lease_active"],
                }
                return
            if "SET writer_gen = writer_gen + 1" in s:
                state["writer_gen"] += 1
                state["lease_active"] = True
                self._one = {"version": state["version"], "writer_gen": state["writer_gen"]}
                return
            if "FROM dalton_conversation_cards" in s:
                self._many = [
                    {
                        "card_id": "card_stale",
                        "date_et": "2026-11-27",
                        "status": "active",
                        "tickers": ["NVDA"],
                        "claim": "stale secret",
                        "quote": "stale secret",
                        "rendered_locations": [],
                    }
                ]
                return
            if "AND writer_gen = %s AND version = %s AND inflight_until IS NOT NULL" in s:
                wg = int(params[3])
                ver = int(params[4])
                if (
                    state["lease_active"]
                    and state["writer_gen"] == wg
                    and state["version"] == ver
                ):
                    self._one = {"version": ver, "writer_gen": wg}
                else:
                    self._one = None
                return
            if "SET inflight_until = NOW() + make_interval(secs => %s)" in s and "AND writer_gen = %s" in s:
                wg = int(params[3])
                if state["lease_active"] and state["writer_gen"] == wg:
                    state["renew_calls"] += 1
                    self._one = {"writer_gen": wg}
                else:
                    self._one = None
                return
            if "AS lease_active FROM dalton_conversation_digest_versions" in s:
                self._one = {
                    "version": state["version"],
                    "writer_gen": state["writer_gen"],
                    "lease_active": state["lease_active"],
                }
                return
            if "SELECT version, writer_gen FROM dalton_conversation_digest_versions" in s:
                self._one = {"version": state["version"], "writer_gen": state["writer_gen"]}
                return
            if "SET rendered_version = GREATEST" in s:
                wg = int(params[3])
                if state["writer_gen"] == wg:
                    state["rendered_version"] = max(state["rendered_version"], int(params[0]))
                    state["lease_active"] = False
                return
            if "SET inflight_until = NULL" in s:
                wg = int(params[2])
                if state["writer_gen"] == wg:
                    state["lease_active"] = False
                return
            if "SET version = version + 1" in s:
                state["version"] += 1
                state["version_bumps"] += 1
                return

        async def fetchone(self) -> dict[str, Any] | None:
            return self._one

        async def fetchall(self) -> list[dict[str, Any]]:
            return list(self._many)

    class _SimConn:
        def cursor(self, **_kwargs: Any) -> _SimCursor:
            return _SimCursor()

        @asynccontextmanager
        async def transaction(self) -> Any:
            yield

    @asynccontextmanager
    async def _sim_db(_conn: Any = None) -> Any:
        yield _SimConn()

    class _FakeBackend:
        def __init__(self) -> None:
            self.writes: list[tuple[str, str]] = []

        async def awrite_text(self, rel_path: str, text: str) -> bool:
            self.writes.append((rel_path, text))
            return True

    backend = _FakeBackend()
    upsert_spy = create_autospec(render_mod.bulk_upsert_files, return_value=None)

    async def _slow_render_taken_over(cards: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
        # Let heartbeat tick at least twice while Writer A is healthy and slow
        await asyncio.sleep(0.06)
        assert state["renew_calls"] >= 1
        # Simulate Writer A freezing -> Writer B takes over, publishes clean v2, releases lease
        state["writer_gen"] = 2
        state["version"] = 2
        state["rendered_version"] = 2
        state["lease_active"] = False
        # Now Writer A attempts to write through real write_conversation_file_to_backend
        await render_mod.write_conversation_file_to_backend(
            "ws-nvda",
            "conversations/2026-11-27.md",
            "STALE V1 CONTENT",
            backend=backend,
            write_guard=kwargs["write_guard"],
            date_et="2026-11-27",
        )
        return {"rendered_dates": ["2026-11-27"]}

    plan = purge_mod._ConversationCardDigestPlan(
        thread_id="t-stale",
        card_ids=["card_A"],
        affected_dates=["2026-11-27"],
        retracted_stubs=[],
        min_versions={"2026-11-27": 1},
    )

    with (
        patch.object(purge_mod, "get_db_connection", _sim_db),
        patch.object(render_mod, "bulk_upsert_files", upsert_spy),
    ):
        await purge_mod._redraw_single_digest_date_coordinated(
            plan=plan,
            user_id="u-1",
            date_et="2026-11-27",
            render_fn=_slow_render_taken_over,
            lease_seconds=2,
            heartbeat_interval_s=0.02,
        )

    # Writer A's stale write was blocked BEFORE touching file OR workspace_files!
    assert backend.writes == []
    upsert_spy.assert_not_awaited()
    # Version was NOT bumped (no ping-pong) and clean v2 remains published!
    assert state["version"] == 2
    assert state["rendered_version"] == 2
    assert state["version_bumps"] == 0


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


def _make_ledger(user_id: str) -> PurgeLedgerRow:
    now = datetime.now(UTC)
    return PurgeLedgerRow(
        purge_id=str(uuid4()),
        user_id=user_id,
        provider="google",
        service="calendar",
        oauth_client_id="123-c.apps.googleusercontent.com",
        provider_account_id="sub-1",
        auth_epoch_upto=3,
        trigger_reason=TriggerReason.USER_DISCONNECT,
        local_purge_status=LocalPurgeStatus.RUNNING,
        purged_max_turn_by_thread={},
        tracker_reconcile_needed=False,
        local_completed_at=None,
        remote_revoke_status=RemoteRevokeStatus.NOT_APPLICABLE,
        has_revoke_token=False,
        retry_count=0,
        next_retry_at=None,
        last_remote_error=None,
        remote_completed_at=None,
        disconnected_at=now,
        completed_at=None,
    )


@pytest.mark.asyncio
async def test_tracker_purge_skips_remote_delete_when_workspace_unavailable_or_corrupt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_id = "11111111-2222-3333-4444-555555555555"
    auto_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    monkeypatch.setenv("DALTON_TRACKER_CALENDAR_OWNER_ID", owner_id)
    monkeypatch.setenv("DALTON_TRACKER_CALENDAR_AUTOMATION_ID", auto_id)

    ledger = _make_ledger(owner_id)
    snap = tc.TrackerPurgeSnapshot(
        user_id=owner_id,
        auth_epoch=3,
        calendar_id="test-cal@group.calendar.google.com",
        granted_scopes=f"{GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS}",
        has_write_scope=True,
        access_token="ya29.tok",
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    g_client = create_autospec(GoogleCalendarMCPClient, instance=True)

    # Case A: workspace backend unavailable -> MUST NOT call remote Google MCP!
    async def _no_backend(_ws_id: str) -> None:
        return None

    with patch.object(tc, "_resolve_tracker_workspace_id", autospec=True, return_value="ws-1"):
        handled = await tc.purge_tracker_calendar_on_disconnect(
            ledger,
            snapshot=snap,
            workspace_backend_resolver=_no_backend,
            google_client=g_client,
        )
    assert handled is False
    g_client.call_mcp_tool.assert_not_awaited()

    # Case B: scans/*/apply.json corrupt JSON -> workspace cleanup fails -> MUST NOT call remote!
    bad_backend = create_autospec(SandboxBackend, instance=True)
    bad_backend.normalize_path.side_effect = lambda p: f"/workspace/ws1/{p.lstrip('/')}"
    bad_backend.als.return_value = {"entries": [{"path": "watchlist.json"}]}
    bad_backend.aglob.return_value = {
        "matches": [{"path": "/workspace/ws1/state/richard-earnings/scans/2026-11-21/apply.json"}]
    }
    bad_backend.aread_text.side_effect = [
        json.dumps({"confirmed": [], "pending": [], "reported": []}),
        "{not valid json",
    ]
    bad_backend.awrite_text.return_value = True

    async def _bad_backend(_ws_id: str) -> Any:
        return bad_backend

    with patch.object(tc, "_resolve_tracker_workspace_id", autospec=True, return_value="ws-1"):
        handled_b = await tc.purge_tracker_calendar_on_disconnect(
            ledger,
            snapshot=snap,
            workspace_backend_resolver=_bad_backend,
            google_client=g_client,
        )
    assert handled_b is False
    g_client.call_mcp_tool.assert_not_awaited()


@pytest.mark.asyncio
async def test_tracker_purge_happy_path_clears_workspace_then_deletes_only_managed_remote_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_id = "11111111-2222-3333-4444-555555555555"
    auto_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    cal_id = "test-cal@group.calendar.google.com"
    monkeypatch.setenv("DALTON_TRACKER_CALENDAR_OWNER_ID", owner_id)
    monkeypatch.setenv("DALTON_TRACKER_CALENDAR_AUTOMATION_ID", auto_id)

    ledger = _make_ledger(owner_id)
    snap = tc.TrackerPurgeSnapshot(
        user_id=owner_id,
        auth_epoch=3,
        calendar_id=cal_id,
        granted_scopes=f"{GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS}",
        has_write_scope=True,
        access_token="ya29.tok",
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        oauth_client_id=ledger.oauth_client_id,
        provider_account_id=ledger.provider_account_id,
        expected_calendar_id=cal_id,
    )

    files: dict[str, str] = {
        "state/richard-earnings/watchlist.json": json.dumps(
            {
                "confirmed": [{"ticker": "NVDA", "calendar_event_id": "ev-new-1"}],
                "pending": [],
                "reported": [{"ticker": "AAPL", "calendar_event_id": "ev-old-1"}],
                "pending_delete_event_ids": ["ev-stale"],
            }
        ),
        "/workspace/ws1/state/richard-earnings/scans/2026-11-21/apply.json": json.dumps(
            {"applied": [{"ticker": "NVDA", "event_id": "ev-new-1", "old_event_id": "ev-prev"}]}
        ),
    }
    backend = create_autospec(SandboxBackend, instance=True)
    backend.normalize_path.side_effect = lambda p: p if p.startswith("/") else f"/workspace/ws1/{p}"
    backend.als.return_value = {"entries": [{"path": "watchlist.json"}]}

    async def _aglob(pattern: str, path: str = "/") -> dict[str, Any]:
        if pattern == "apply.json":
            return {"matches": [{"path": "/workspace/ws1/state/richard-earnings/scans/2026-11-21/apply.json"}]}
        return {"matches": []}

    async def _aread(path: str) -> str | None:
        return files.get(path)

    async def _awrite(path: str, content: str) -> bool:
        files[path] = content
        return True

    backend.aglob.side_effect = _aglob
    backend.aread_text.side_effect = _aread
    backend.awrite_text.side_effect = _awrite

    g_client = create_autospec(GoogleCalendarMCPClient, instance=True)
    deleted_ids: list[str] = []

    async def _call_mcp(*, access_token: str, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        assert arguments["calendarId"] == cal_id
        if tool_name == "list_events":
            return {
                "events": [
                    {
                        "id": "ev-new-1",
                        "summary": "NVIDIA (NVDA) Earnings — Q4 [AMC]",
                        "description": f"note\n{tc.TRACKER_GCAL_MARKER}",
                    },
                    {
                        "id": "ev-legacy-1",
                        "summary": "Apple (AAPL) Earnings — Q1 [AMC]",
                        "description": "Scanned 2026-11-01",
                    },
                    {
                        "id": "ev-personal-keep",
                        "summary": "Dentist Appointment",
                        "description": "Personal event",
                    },
                ]
            }
        if tool_name == "delete_event":
            deleted_ids.append(arguments["eventId"])
            return {"deleted": True}
        raise AssertionError(tool_name)

    g_client.call_mcp_tool.side_effect = _call_mcp

    async def _resolve_be(_ws_id: str) -> Any:
        return backend

    with patch.object(tc, "_resolve_tracker_workspace_id", autospec=True, return_value="ws-1"):
        handled = await tc.purge_tracker_calendar_on_disconnect(
            ledger,
            snapshot=snap,
            workspace_backend_resolver=_resolve_be,
            google_client=g_client,
        )

    assert handled is True
    assert deleted_ids == ["ev-new-1", "ev-legacy-1"]
    wl_after = json.loads(files["state/richard-earnings/watchlist.json"])
    assert wl_after["confirmed"][0]["calendar_event_id"] is None
    assert wl_after["reported"][0]["calendar_event_id"] is None
    assert wl_after["pending_delete_event_ids"] == []
    apply_after = json.loads(files["/workspace/ws1/state/richard-earnings/scans/2026-11-21/apply.json"])
    assert apply_after["applied"][0]["event_id"] is None
    assert apply_after["applied"][0]["old_event_id"] is None


@pytest.mark.asyncio
async def test_finish_disconnect_captures_tracker_snapshot_before_deleting_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_id = "11111111-2222-3333-4444-555555555555"
    monkeypatch.setenv("DALTON_TRACKER_CALENDAR_OWNER_ID", owner_id)
    ledger = _make_ledger(owner_id)
    completed = dc_replace(ledger, local_purge_status=LocalPurgeStatus.COMPLETED)
    snap = tc.TrackerPurgeSnapshot(
        user_id=owner_id,
        auth_epoch=3,
        calendar_id="test-cal@group.calendar.google.com",
        granted_scopes=f"{GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS}",
        has_write_scope=True,
        access_token="ya29.pre-delete",
    )
    order: list[str] = []

    async def _capture(
        uid: str,
        *,
        expected_calendar_id: str | None = None,
        expected_oauth_client_id: str | None = None,
        expected_provider_account_id: str | None = None,
        auth_epoch_upto: int | None = None,
        conn: Any = None,
    ) -> Any:
        assert expected_oauth_client_id == ledger.oauth_client_id
        assert expected_provider_account_id == ledger.provider_account_id
        assert auth_epoch_upto == ledger.auth_epoch_upto
        order.append(f"capture:{expected_calendar_id}")
        return snap

    async def _delete(*_args: Any, **_kwargs: Any) -> int:
        order.append("delete")
        return 1

    captured_run_kwargs: dict[str, Any] = {}

    async def _run_purge(purge_id: str, **kwargs: Any) -> Any:
        order.append("run_local_purge")
        captured_run_kwargs.update(kwargs)
        return purge_mod.LocalPurgeReport(purge_id=purge_id)

    @asynccontextmanager
    async def _lock_ok(_pid: str) -> Any:
        yield True

    with (
        patch.object(purge_mod, "try_purge_ledger_lock", _lock_ok),
        patch.object(integrations_db, "get_purge_ledger", autospec=True, side_effect=[ledger, completed]),
        patch.object(integrations_db, "claim_local_purge_attempt", autospec=True, return_value=1),
        patch.object(lifecycle_mod, "_drain_refresh_locks", autospec=True, return_value=None),
        patch.object(tc, "capture_tracker_purge_snapshot", autospec=True, side_effect=_capture),
        patch.object(integrations_db, "delete_connection_upto_epoch", autospec=True, side_effect=_delete),
        patch.object(purge_mod, "run_local_purge", autospec=True, side_effect=_run_purge),
    ):
        res = await lifecycle_mod.finish_disconnect_locked(
            ledger.purge_id,
            expected_tracker_calendar_id="test-cal@group.calendar.google.com",
        )

    assert res is not None
    assert order == [
        "capture:test-cal@group.calendar.google.com",
        "delete",
        "run_local_purge",
    ]
    assert captured_run_kwargs["tracker_snapshot"] is snap
    assert captured_run_kwargs["expected_tracker_calendar_id"] == "test-cal@group.calendar.google.com"


@pytest.mark.asyncio
async def test_reconcile_status_and_ack_endpoints_and_source_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_id = "11111111-2222-3333-4444-555555555555"
    auto_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    exec_id = "12345678-1234-1234-1234-1234567890ab"
    run_id = "87654321-4321-4321-4321-ba0987654321"
    bridge_tok = "bridge-tok-test"

    monkeypatch.setenv("DALTON_ENABLED", "1")
    monkeypatch.setenv("DALTON_CAP_FUND_AUTOMATIONS", "1")
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", bridge_tok)
    monkeypatch.setenv("DALTON_TRACKER_CALENDAR_OWNER_ID", owner_id)
    monkeypatch.setenv("DALTON_TRACKER_CALENDAR_AUTOMATION_ID", auto_id)

    caller_tok = sign_caller_token(
        {
            "user": owner_id,
            "workspace": "ws-1",
            "thread": "th-1",
            "run_origin": "automation",
            "run_id": run_id,
            "turn_origin_automation_id": auto_id,
            "automation_execution_id": exec_id,
        }
    )
    assert caller_tok
    headers = {
        "X-Dalton-Bridge-Token": bridge_tok,
        "X-Dalton-Caller-Scope": "per-request",
        "X-Dalton-Caller-Token": caller_tok,
    }

    app = FastAPI()
    app.include_router(tc_router.router)
    transport = httpx.ASGITransport(app=app)

    now = datetime.now(UTC)
    reconnected_conn = IntegrationRow(
        user_id=owner_id,
        provider="google",
        service="calendar",
        oauth_client_id="123-c.apps.googleusercontent.com",
        provider_account_id="sub-1",
        provider_union_id=None,
        provider_email="owner@example.test",
        granted_scopes=f"{GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS}",
        status=IntegrationStatus.CONNECTED,
        auth_epoch=4,
        authorized_at=now,
        token_generation=1,
        refresh_inflight_gen=None,
        refresh_started_at=None,
        expires_at=now + timedelta(hours=1),
        last_refresh_at=now,
        needs_reauth_at=None,
        last_error_code=None,
        reauth_notified_at=None,
        preferences={"tracker_calendar_id": "cal-owner@group.calendar.google.com"},
        created_at=now,
        updated_at=now,
        has_access_token=True,
        has_refresh_token=True,
    )
    pending_pid = str(uuid4())
    clear_spy = create_autospec(integrations_db.clear_pending_tracker_reconcile, return_value=1)

    with (
        patch.object(
            integrations_db,
            "list_pending_tracker_reconcile_ledgers",
            autospec=True,
            return_value=[
                {
                    "purge_id": pending_pid,
                    "tracker_calendar_id": "cal-owner@group.calendar.google.com",
                }
            ],
        ),
        patch.object(
            integrations_db,
            "get_connection",
            autospec=True,
            return_value=reconnected_conn,
        ),
        patch.object(integrations_db, "clear_pending_tracker_reconcile", clear_spy),
        patch.object(tc_router, "authorize_tracker_calendar_execution", autospec=True, return_value={"ok": True, "code": "ok"}),
    ):
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r_status = await client.get(
                "/api/v1/dalton/mcp/tracker-calendar/reconcile-status", headers=headers
            )
            assert r_status.status_code == 200
            st_data = r_status.json()["data"]
            assert st_data["tracker_reconcile_needed"] is True
            assert st_data["pending_purge_ids"] == [pending_pid]
            assert st_data["can_reconcile_and_ack"] is True

            r_ack = await client.post(
                "/api/v1/dalton/mcp/tracker-calendar/reconcile-ack",
                headers=headers,
                json={"purge_ids": [pending_pid], "calendar_id": "cal-owner@group.calendar.google.com"},
            )
            assert r_ack.status_code == 200
            assert r_ack.json()["data"]["tracker_reconcile_cleared"] is True
            clear_spy.assert_awaited_once_with(owner_id, purge_ids=[pending_pid])

    # source_identity returns empty sources for reconcile_status / reconcile_ack
    assert source_identity._declare_gcal({"operation": "reconcile_status"}, {}, {}, "2026-11-28") == []
    assert source_identity._declare_gcal({"operation": "reconcile_ack"}, {}, {}, "2026-11-28") == []
    assert "reconcile_status" in rb.ROUTE_CONTRACT_SPECS["gcal"]["operations"]
    assert "reconcile_ack" in rb.ROUTE_CONTRACT_SPECS["gcal"]["operations"]
    assert "reconcile_status" in rb.GCAL_CATALOG_ENTRY["operations"]
    assert "reconcile_ack" in rb.GCAL_CATALOG_ENTRY["operations"]
    assert rb._gcal_missing("reconcile_status", {}) is None
    assert rb._gcal_missing("reconcile_ack", {}) is None


def test_richard_earnings_weekly_recovery_resurrected_slot_pre_delete_and_ack(
    tmp_path: Path,
) -> None:
    mod = _load_richard_earnings_module()
    ws = tmp_path / "ws"
    (ws / "state" / "richard-earnings" / "scans" / "2026-11-28").mkdir(parents=True)
    (ws / "state" / "richard-earnings" / "scans" / "2026-11-21").mkdir(parents=True)

    # Historical scan with stale event_id to be scrubbed
    old_apply = ws / "state" / "richard-earnings" / "scans" / "2026-11-21" / "apply.json"
    old_apply.write_text(
        json.dumps({"applied": [{"ticker": "GOOGL", "event_id": "stale-hist-id"}]}),
        encoding="utf-8",
    )

    # Scenario: GOOGL moved A -> B (failed cleanup, A in pending_reconcile_slots),
    # then rescheduled BACK to A! Slot A MUST be revoked instead of deleting the confirmed A event.
    # Also MSFT is confirmed with cleared calendar_event_id and unchanged date -> must reconcile & reuse!
    watchlist = {
        "confirmed": [
            {
                "ticker": "GOOGL",
                "name": "Alphabet (Google)",
                "date": "2026-12-10",
                "timing": "AMC",
                "quarter": "Q3",
                "calendar_event_id": None,
                "confidence": "high",
            },
            {
                "ticker": "MSFT",
                "name": "Microsoft",
                "date": "2026-12-15",
                "timing": "AMC",
                "quarter": "Q2",
                "calendar_event_id": None,
                "confidence": "high",
            },
        ],
        "pending": [],
        "reported": [],
        "pending_reconcile_slots": [
            {"ticker": "GOOGL", "date": "2026-12-05", "timing": "AMC"},
        ],
        "tracker_reconcile_needed": True,
        "tracker_reconcile_source": "backend",
        "tracker_reconcile_scans_scrubbed": False,
    }
    (ws / "state" / "richard-earnings" / "watchlist.json").write_text(
        json.dumps(watchlist), encoding="utf-8"
    )
    # Scan says GOOGL moved back to 2026-12-05 AMC, MSFT stayed 2026-12-15 AMC
    scan_file = ws / "state" / "richard-earnings" / "scans" / "2026-11-28" / "A.jsonl"
    scan_file.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "ticker": "GOOGL",
                        "name": "Alphabet (Google)",
                        "group": "A",
                        "status": "announced",
                        "earnings_date": "2026-12-05",
                        "timing": "AMC",
                        "confidence": "high",
                        "quarter_label": "Q3",
                        "source_url": "https://abc.xyz/investor",
                        "evidence": "IR press release",
                        "notes": None,
                    }
                ),
                json.dumps(
                    {
                        "ticker": "MSFT",
                        "name": "Microsoft",
                        "group": "A",
                        "status": "announced",
                        "earnings_date": "2026-12-15",
                        "timing": "AMC",
                        "confidence": "high",
                        "quarter_label": "Q2",
                        "source_url": "https://microsoft.com/ir",
                        "evidence": "IR press release",
                        "notes": None,
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    deleted_ids: list[str] = []
    ack_called = False

    def _fake_call_research(**kwargs: Any) -> dict[str, Any]:
        nonlocal ack_called
        op = kwargs.get("operation")
        if op == "reconcile_status":
            return {
                "ok": True,
                "data": {
                    "tracker_reconcile_needed": True,
                    "pending_purge_ids": ["p-reconcile-1"],
                    "pending_calendar_ids": ["cal-1"],
                    "owner_reconnected": True,
                    "connected_calendar_id": "cal-1",
                    "can_reconcile_and_ack": True,
                },
            }
        if op == "reconcile_ack":
            ack_called = True
            assert kwargs.get("purge_ids") == ["p-reconcile-1"]
            assert kwargs.get("calendar_id") == "cal-1"
            return {"ok": True, "data": {"tracker_reconcile_cleared": True}}
        if op == "list_events":
            q = kwargs.get("query")
            tmin = str(kwargs.get("time_min") or "")
            if q == "GOOGL" and "2026-12-05" in tmin:
                return {
                    "ok": True,
                    "data": {
                        "events": [
                            {
                                "id": "ev-googl-1205",
                                "summary": "Alphabet (Google) (GOOGL) Earnings — Q3 [AMC]",
                                "start": {"dateTime": "2026-12-05T16:00:00-05:00", "timeZone": "America/New_York"},
                                "end": {"dateTime": "2026-12-05T16:30:00-05:00", "timeZone": "America/New_York"},
                            }
                        ]
                    },
                }
            if q == "GOOGL" and "2026-12-10" in tmin:
                return {
                    "ok": True,
                    "data": {
                        "events": [
                            {
                                "id": "ev-googl-old-1210",
                                "summary": "Alphabet (Google) (GOOGL) Earnings — Q3 [AMC]",
                                "start": {"dateTime": "2026-12-10T16:00:00-05:00", "timeZone": "America/New_York"},
                                "end": {"dateTime": "2026-12-10T16:30:00-05:00", "timeZone": "America/New_York"},
                            }
                        ]
                    },
                }
            if q == "MSFT":
                return {
                    "ok": True,
                    "data": {
                        "events": [
                            {
                                "id": "ev-msft-1215",
                                "summary": "Microsoft (MSFT) Earnings — Q2 [AMC]",
                                "start": {"dateTime": "2026-12-15T16:00:00-05:00", "timeZone": "America/New_York"},
                                "end": {"dateTime": "2026-12-15T16:30:00-05:00", "timeZone": "America/New_York"},
                            }
                        ]
                    },
                }
            return {"ok": True, "data": {"events": []}}
        if op == "delete_event":
            deleted_ids.append(str(kwargs.get("event_id")))
            return {"ok": True, "data": {"deleted": True}}
        raise AssertionError(f"Unexpected call_research: {kwargs}")

    orig_call = mod.call_research
    orig_today = mod.today_et
    mod.call_research = _fake_call_research
    mod.today_et = lambda: datetime(2026, 11, 28, tzinfo=ZoneInfo("America/New_York")).date()
    try:
        out = mod.cmd_apply(argparse.Namespace(workspace_dir=str(ws)))
    finally:
        mod.call_research = orig_call
        mod.today_et = orig_today

    assert out["ok"] is True, f"cmd_apply failed: {out}"
    # Valid resurrected slot ev-googl-1205 MUST NOT be deleted; orphaned 12-10 slot MUST be deleted!
    assert deleted_ids == ["ev-googl-old-1210"]
    assert ack_called is True
    wl_after = json.loads((ws / "state" / "richard-earnings" / "watchlist.json").read_text(encoding="utf-8"))
    assert wl_after["tracker_reconcile_needed"] is False
    assert wl_after["pending_reconcile_slots"] == []
    by_t = {r["ticker"]: r for r in wl_after["confirmed"]}
    assert by_t["GOOGL"]["calendar_event_id"] == "ev-googl-1205"
    assert by_t["MSFT"]["calendar_event_id"] == "ev-msft-1215"
    assert json.loads(old_apply.read_text(encoding="utf-8"))["applied"][0]["event_id"] is None


def test_richard_earnings_partial_scan_preserves_new_ids_and_defers_ack(tmp_path: Path) -> None:
    """When backend reconcile is pending and a scan only covers 1 of 2 future confirmed tickers:
    - First run transitions False->True, clears stale IDs, links GOOGL, does NOT ack (MSFT still unlinked).
    - Second run sees tracker_reconcile_needed already True -> MUST NOT wipe GOOGL's new ID.
    """
    mod = _load_richard_earnings_module()
    ws = tmp_path / "ws_partial"
    (ws / "state" / "richard-earnings" / "scans" / "2026-11-28").mkdir(parents=True)

    watchlist = {
        "confirmed": [
            {
                "ticker": "GOOGL",
                "name": "Alphabet (Google)",
                "date": "2026-12-10",
                "timing": "AMC",
                "quarter": "Q3",
                "calendar_event_id": "stale-googl-id",
                "confidence": "high",
            },
            {
                "ticker": "MSFT",
                "name": "Microsoft",
                "date": "2026-12-15",
                "timing": "AMC",
                "quarter": "Q2",
                "calendar_event_id": "stale-msft-id",
                "confidence": "high",
            },
        ],
        "pending": [],
        "reported": [],
    }
    (ws / "state" / "richard-earnings" / "watchlist.json").write_text(
        json.dumps(watchlist), encoding="utf-8"
    )
    (ws / "state" / "richard-earnings" / "scans" / "2026-11-28" / "A.jsonl").write_text(
        json.dumps(
            {
                "ticker": "GOOGL",
                "name": "Alphabet (Google)",
                "group": "A",
                "status": "announced",
                "earnings_date": "2026-12-10",
                "timing": "AMC",
                "confidence": "high",
                "quarter_label": "Q3",
                "source_url": "https://abc.xyz/investor",
                "evidence": "IR",
                "notes": None,
            }
        )
        + "\n",
        encoding="utf-8",
    )

    ack_calls = 0

    def _fake_call_research(**kwargs: Any) -> dict[str, Any]:
        nonlocal ack_calls
        op = kwargs.get("operation")
        if op == "reconcile_status":
            return {"ok": True, "data": {"tracker_reconcile_needed": True}}
        if op == "reconcile_ack":
            ack_calls += 1
            return {"ok": True, "data": {"tracker_reconcile_cleared": True}}
        if op == "list_events":
            return {
                "ok": True,
                "data": {
                    "events": [
                        {
                            "id": "ev-googl-new",
                            "summary": "Alphabet (Google) (GOOGL) Earnings — Q3 [AMC]",
                            "start": {"dateTime": "2026-12-10T16:00:00-05:00", "timeZone": "America/New_York"},
                            "end": {"dateTime": "2026-12-10T16:30:00-05:00", "timeZone": "America/New_York"},
                        }
                    ]
                },
            }
        raise AssertionError(f"Unexpected call_research: {kwargs}")

    orig_call = mod.call_research
    orig_today = mod.today_et
    mod.call_research = _fake_call_research
    mod.today_et = lambda: datetime(2026, 11, 28, tzinfo=ZoneInfo("America/New_York")).date()
    try:
        out1 = mod.cmd_apply(argparse.Namespace(workspace_dir=str(ws)))
        assert out1["ok"] is True
        assert ack_calls == 0
        wl1 = json.loads((ws / "state" / "richard-earnings" / "watchlist.json").read_text(encoding="utf-8"))
        by_t1 = {r["ticker"]: r for r in wl1["confirmed"]}
        assert by_t1["GOOGL"]["calendar_event_id"] == "ev-googl-new"
        assert by_t1["MSFT"]["calendar_event_id"] is None
        assert wl1["tracker_reconcile_needed"] is True

        # Second partial run with empty/same scan must NOT wipe GOOGL's new ID!
        out2 = mod.cmd_apply(argparse.Namespace(workspace_dir=str(ws)))
        assert out2["ok"] is True
        assert ack_calls == 0
        wl2 = json.loads((ws / "state" / "richard-earnings" / "watchlist.json").read_text(encoding="utf-8"))
        by_t2 = {r["ticker"]: r for r in wl2["confirmed"]}
        assert by_t2["GOOGL"]["calendar_event_id"] == "ev-googl-new"
    finally:
        mod.call_research = orig_call
        mod.today_et = orig_today


def test_richard_earnings_persists_old_event_id_before_delete_exception(tmp_path: Path) -> None:
    mod = _load_richard_earnings_module()
    ws = tmp_path / "ws2"
    (ws / "state" / "richard-earnings").mkdir(parents=True)
    watchlist: dict[str, Any] = {
        "confirmed": [
            {
                "ticker": "NVDA",
                "name": "NVIDIA",
                "date": "2026-12-01",
                "timing": "AMC",
                "calendar_event_id": "ev-old-1",
                "confidence": "high",
            }
        ],
        "pending": [],
        "reported": [],
    }
    plan = {
        "action": "replace",
        "ticker": "NVDA",
        "name": "NVIDIA",
        "date": "2026-12-10",
        "timing": "AMC",
        "confidence": "high",
        "old_date": "2026-12-01",
        "old_timing": "AMC",
        "old_event_id": "ev-old-1",
    }

    def _boom_on_delete(**kwargs: Any) -> dict[str, Any]:
        op = kwargs.get("operation")
        if op == "list_events":
            return {"ok": True, "data": {"events": []}}
        if op == "insert_event":
            return {"ok": True, "data": {"id": "ev-new-2"}}
        if op == "delete_event":
            raise ConnectionError("network reset during delete")
        raise AssertionError(op)

    orig_call = mod.call_research
    mod.call_research = _boom_on_delete
    errors: list[Any] = []
    try:
        res = mod._apply_one(ws, watchlist, plan, "2026-11-28", errors)
    finally:
        mod.call_research = orig_call

    assert res is None
    assert errors
    saved = json.loads((ws / "state" / "richard-earnings" / "watchlist.json").read_text(encoding="utf-8"))
    assert "ev-old-1" in saved["pending_delete_event_ids"]
    assert saved["confirmed"][0]["calendar_event_id"] == "ev-new-2"


# ---------------------------------------------------------------------------
# 6. Probe Leftovers + calendar-purge-drill Guards & Live Verification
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


@pytest.mark.asyncio
async def test_probe_400_day_window_uses_utc_across_dst_boundary() -> None:
    probe = _load_probe_module()
    owner_id = "11111111-2222-3333-4444-555555555555"
    cal_id = "cal-dst@group.calendar.google.com"
    now = datetime.now(UTC)
    conn_row = IntegrationRow(
        user_id=owner_id,
        provider="google",
        service="calendar",
        oauth_client_id="123-c.apps.googleusercontent.com",
        provider_account_id="sub-1",
        provider_union_id=None,
        provider_email="owner@example.test",
        granted_scopes=f"{GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS_RO}",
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
        preferences={"tracker_calendar_id": cal_id},
        created_at=now,
        updated_at=now,
        has_access_token=True,
        has_refresh_token=True,
    )
    seen_list_args: dict[str, Any] = {}

    async def _fake_exec(**kwargs: Any) -> tuple[dict[str, Any], str]:
        op = kwargs["operation"]
        if op == "health_check":
            return {"ok": True, "status": "ok", "data": {"calendar_ok": True, "backend": "official_mcp"}}, cal_id
        if op == "list_events":
            seen_list_args.update(kwargs["arguments"])
            # Validate with real tracker_calendar validator (strict 400-day limit!)
            validated = tc._validate_operation_arguments("list_events", kwargs["arguments"])
            assert validated["ok"] is True, validated
            return {"ok": True, "status": "ok", "data": {"events": [], "event_count": 0}}, cal_id
        raise AssertionError(op)

    @asynccontextmanager
    async def _noop_pool() -> Any:
        yield None

    async def _bridge_info() -> dict[str, Any]:
        return {
            "ok": True,
            "host_gws_account": "owner@example.test",
            "calendar_id": cal_id,
            "gcal_backend": "legacy_gws",
        }

    # 2027-10-05 is EDT (-04:00); +400 days lands in EST (-05:00) on 2028-11-08.
    dst_ref = datetime(2027, 10, 5, 10, 0, tzinfo=ZoneInfo("America/New_York"))
    with (
        patch.object(probe, "open_probe_db_pool", _noop_pool),
        patch.object(integrations_db, "get_connection", autospec=True, return_value=conn_row),
        patch.object(tc, "execute_tracker_calendar_official_mcp", autospec=True, side_effect=_fake_exec),
    ):
        rc, payload = await probe.run_prod_readonly_check(
            owner_id=owner_id,
            bridge_runtime_resolver=_bridge_info,
            now_et=dst_ref,
        )

    assert rc == 0
    assert payload["ok"] is True
    t_min = datetime.fromisoformat(seen_list_args["time_min"]).astimezone(UTC)
    t_max = datetime.fromisoformat(seen_list_args["time_max"]).astimezone(UTC)
    assert (t_max - t_min) == timedelta(days=400)


@pytest.mark.asyncio
async def test_calendar_purge_drill_guards_and_live_verification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = _load_probe_module()
    test_owner = "99999999-8888-7777-6666-555555555555"
    test_cal = "test-drill-cal@group.calendar.google.com"
    prod_cal = "prod-real-cal@group.calendar.google.com"
    monkeypatch.setenv("DALTON_TRACKER_CALENDAR_OWNER_ID", test_owner)
    monkeypatch.setenv("DALTON_GCAL_CALENDAR_ID", prod_cal)

    disconnect_called = False

    async def _fake_disconnect(**kwargs: Any) -> tuple[int, dict[str, Any]]:
        nonlocal disconnect_called
        disconnect_called = True
        return 200, {"purge_id": "purge-drill-1", "bound": kwargs["expected_calendar_id"]}

    # Guard 1: reject non-_test DB (even with ?dbname= override) -> zero disconnect calls
    with patch.object(probe, "_configured_pool_database_name", return_value="langalpha"):
        rc, out = await probe.run_calendar_purge_drill(
            owner_id=test_owner,
            allowed_test_calendar_ids=[test_cal],
            database_url="postgresql://u:p@localhost/langalpha_test?dbname=langalpha",
            disconnect_fn=_fake_disconnect,
        )
    assert rc == 1 and out["error"] == "guard_failed" and not disconnect_called

    # Guard 2: reject immutable production owner
    with patch.object(probe, "_configured_pool_database_name", return_value="langalpha_test"):
        rc, out = await probe.run_calendar_purge_drill(
            owner_id=probe.PROD_TRACKER_CALENDAR_OWNER_ID,
            allowed_test_calendar_ids=[test_cal],
            disconnect_fn=_fake_disconnect,
        )
    assert rc == 1 and out["error"] == "guard_failed" and not disconnect_called

    # Guard 3: connection lacks tracker_calendar_id -> cleaner falls back to DALTON_GCAL_CALENDAR_ID (prod_cal!)
    # Even when CLI --calendar-id passes registered test_cal, guard MUST reject!
    now = datetime.now(UTC)
    row_no_pref = IntegrationRow(
        user_id=test_owner,
        provider="google",
        service="calendar",
        oauth_client_id="123-c.apps.googleusercontent.com",
        provider_account_id="sub-t",
        provider_union_id=None,
        provider_email="test@example.com",
        granted_scopes=f"{GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS}",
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

    async def _cur_db() -> str:
        return "langalpha_test"

    async def _get_conn_no_pref(*_args: Any) -> IntegrationRow:
        return row_no_pref

    with patch.object(probe, "_configured_pool_database_name", return_value="langalpha_test"):
        rc, out = await probe.run_calendar_purge_drill(
            owner_id=test_owner,
            allowed_test_calendar_ids=[test_cal],
            expected_calendar_id=test_cal,
            current_db_fn=_cur_db,
            get_connection_fn=_get_conn_no_pref,
            disconnect_fn=_fake_disconnect,
        )
    assert rc == 1 and out["error"] == "guard_failed" and not disconnect_called

    # Happy path: preference matches registered test_cal -> dry-run passes without disconnect;
    # live run calls running isolated backend and verifies post-purge completion.
    row_with_pref = dc_replace(
        row_no_pref, preferences={"tracker_calendar_id": test_cal}
    )

    async def _get_conn_ok(*_args: Any) -> IntegrationRow:
        return row_with_pref

    async def _verify_ok(*, owner_id: str, purge_id: str) -> tuple[bool, dict[str, Any]]:
        assert owner_id == test_owner and purge_id == "purge-drill-1"
        return True, {"local_purge_status": "completed", "tracker_reconcile_needed": False}

    async def _setup_ok(**_kwargs: Any) -> tuple[bool, dict[str, Any]]:
        return True, {
            "thread_id": str(uuid4()),
            "workspace_id": "ws-drill",
            "canary": "DRILL_CANARY_1",
            "managed_event_id": "ev-m-1",
            "kept_event_id": "ev-k-1",
            "apply_rel_path": "state/richard-earnings/scans/2026-11-28/apply.json",
        }

    with patch.object(probe, "_configured_pool_database_name", return_value="langalpha_test"):
        rc_dry, out_dry = await probe.run_calendar_purge_drill(
            owner_id=test_owner,
            allowed_test_calendar_ids=[test_cal],
            expected_calendar_id=test_cal,
            dry_run=True,
            current_db_fn=_cur_db,
            get_connection_fn=_get_conn_ok,
            disconnect_fn=_fake_disconnect,
        )
        assert rc_dry == 0 and out_dry["guards_passed"] is True and not disconnect_called

        rc_live, out_live = await probe.run_calendar_purge_drill(
            owner_id=test_owner,
            allowed_test_calendar_ids=[test_cal],
            expected_calendar_id=test_cal,
            dry_run=False,
            current_db_fn=_cur_db,
            get_connection_fn=_get_conn_ok,
            setup_fixtures_fn=_setup_ok,
            disconnect_fn=_fake_disconnect,
            verify_fn=_verify_ok,
        )
    assert rc_live == 0 and out_live["ok"] is True and disconnect_called is True


# ---------------------------------------------------------------------------
# 7. Round 2 Review Fixes (Items #2-#8 + Low Items)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_account_switch_never_captures_snapshot_or_deletes_remote_calendar_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item #2: Account switch MUST NOT capture tracker snapshot or delete remote calendar events.
    Also snapshots with mismatched oauth_client_id, provider_account_id, or auth_epoch > auth_epoch_upto
    MUST be rejected (only clearing workspace and leaving tracker_reconcile_needed=True).
    """
    owner_id = "11111111-2222-3333-4444-555555555555"
    auto_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    cal_id = "cal-acct-switch@group.calendar.google.com"
    monkeypatch.setenv("DALTON_TRACKER_CALENDAR_OWNER_ID", owner_id)
    monkeypatch.setenv("DALTON_TRACKER_CALENDAR_AUTOMATION_ID", auto_id)

    switch_ledger = dc_replace(
        _make_ledger(owner_id),
        trigger_reason=TriggerReason.ACCOUNT_SWITCH,
        auth_epoch_upto=3,
        tracker_calendar_id=cal_id,
    )
    completed = dc_replace(switch_ledger, local_purge_status=LocalPurgeStatus.COMPLETED)

    capture_spy = create_autospec(tc.capture_tracker_purge_snapshot)
    run_purge_kwargs: dict[str, Any] = {}

    async def _fake_run_purge(purge_id: str, **kwargs: Any) -> Any:
        run_purge_kwargs.update(kwargs)
        return purge_mod.LocalPurgeReport(purge_id=purge_id)

    @asynccontextmanager
    async def _lock_ok(_pid: str) -> Any:
        yield True

    with (
        patch.object(purge_mod, "try_purge_ledger_lock", _lock_ok),
        patch.object(integrations_db, "get_purge_ledger", autospec=True, side_effect=[switch_ledger, completed]),
        patch.object(integrations_db, "claim_local_purge_attempt", autospec=True, return_value=1),
        patch.object(lifecycle_mod, "_drain_refresh_locks", autospec=True, return_value=None),
        patch.object(tc, "capture_tracker_purge_snapshot", capture_spy),
        patch.object(purge_mod, "run_local_purge", autospec=True, side_effect=_fake_run_purge),
    ):
        res = await lifecycle_mod.finish_disconnect_locked(switch_ledger.purge_id)

    assert res is not None
    capture_spy.assert_not_awaited()
    assert run_purge_kwargs["tracker_snapshot"] is None

    # Direct capture_tracker_purge_snapshot rejects mismatched client/account/epoch
    now = datetime.now(UTC)
    new_acct_row = IntegrationRow(
        user_id=owner_id,
        provider="google",
        service="calendar",
        oauth_client_id="123-c.apps.googleusercontent.com",
        provider_account_id="sub-NEW-ACCOUNT",
        provider_union_id=None,
        provider_email="new@example.com",
        granted_scopes=f"{GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS}",
        status=IntegrationStatus.CONNECTED,
        auth_epoch=4,
        authorized_at=now,
        token_generation=1,
        refresh_inflight_gen=None,
        refresh_started_at=None,
        expires_at=now + timedelta(hours=1),
        last_refresh_at=now,
        needs_reauth_at=None,
        last_error_code=None,
        reauth_notified_at=None,
        preferences={"tracker_calendar_id": cal_id},
        created_at=now,
        updated_at=now,
        has_access_token=True,
        has_refresh_token=True,
        access_token="ya29.new-acct",
    )
    with patch.object(integrations_db, "get_connection", autospec=True, return_value=new_acct_row):
        assert (
            await tc.capture_tracker_purge_snapshot(
                owner_id,
                expected_oauth_client_id="123-c.apps.googleusercontent.com",
                expected_provider_account_id="sub-1",
                auth_epoch_upto=3,
            )
            is None
        )
        assert (
            await tc.capture_tracker_purge_snapshot(
                owner_id,
                expected_oauth_client_id="123-c.apps.googleusercontent.com",
                expected_provider_account_id="sub-NEW-ACCOUNT",
                auth_epoch_upto=3,  # auth_epoch=4 > 3 -> rejected!
            )
            is None
        )

    # Even if a snapshot is manually passed to purge_tracker_calendar_on_disconnect for
    # ACCOUNT_SWITCH or mismatched epoch/account, it ONLY clears workspace and NEVER calls Google!
    files: dict[str, str] = {
        "state/richard-earnings/watchlist.json": json.dumps(
            {"confirmed": [{"ticker": "NVDA", "calendar_event_id": "ev-1"}], "pending": [], "reported": []}
        )
    }
    backend = create_autospec(SandboxBackend, instance=True)
    backend.als.return_value = {"entries": [{"path": "watchlist.json"}]}
    backend.aglob.return_value = {"matches": []}
    backend.aread_text.side_effect = lambda p: files.get(p)

    async def _awrite(p: str, txt: str) -> bool:
        files[p] = txt
        return True

    backend.awrite_text.side_effect = _awrite
    g_client = create_autospec(GoogleCalendarMCPClient, instance=True)
    wrong_snap = tc.TrackerPurgeSnapshot(
        user_id=owner_id,
        auth_epoch=4,
        calendar_id=cal_id,
        granted_scopes=f"{GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS}",
        has_write_scope=True,
        access_token="ya29.new",
        expires_at=now + timedelta(hours=1),
        oauth_client_id="123-c.apps.googleusercontent.com",
        provider_account_id="sub-NEW-ACCOUNT",
    )

    async def _resolve_be(_ws_id: str) -> Any:
        return backend

    with patch.object(tc, "_resolve_tracker_workspace_id", autospec=True, return_value="ws-1"):
        handled = await tc.purge_tracker_calendar_on_disconnect(
            switch_ledger,
            snapshot=wrong_snap,
            workspace_backend_resolver=_resolve_be,
            google_client=g_client,
        )

    assert handled is False
    g_client.call_mcp_tool.assert_not_awaited()
    wl_after = json.loads(files["state/richard-earnings/watchlist.json"])
    assert wl_after["confirmed"][0]["calendar_event_id"] is None
    assert wl_after["tracker_reconcile_needed"] is True


@pytest.mark.asyncio
async def test_tracker_remote_cleanup_retries_transient_and_enforces_total_timeout() -> None:
    """Item #3: Remote Google Calendar cleanup retries transient 503 errors and aborts cleanly
    within ``total_timeout_s`` when Google hangs.
    """
    now = datetime.now(UTC)
    snap = tc.TrackerPurgeSnapshot(
        user_id="u-1",
        auth_epoch=2,
        calendar_id="cal-1@group.calendar.google.com",
        granted_scopes=f"{GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS}",
        has_write_scope=True,
        access_token="ya29.tok",
        expires_at=now + timedelta(hours=1),
        oauth_client_id="123-c.apps.googleusercontent.com",
        provider_account_id="sub-1",
    )

    # 1. Transient 503 on first list_events -> retries and succeeds!
    g_retry = create_autospec(GoogleCalendarMCPClient, instance=True)
    calls = {"list": 0, "delete": 0}

    async def _flaky_mcp(*, access_token: str, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if tool_name == "list_events":
            calls["list"] += 1
            if calls["list"] == 1:
                raise tc.GoogleCalendarAPIError("503", status_code=503, error_code="503")
            return {
                "events": [
                    {
                        "id": "ev-managed-1",
                        "summary": "NVIDIA (NVDA) Earnings — Q4 [AMC]",
                        "description": f"note\n{tc.TRACKER_GCAL_MARKER}",
                    }
                ]
            }
        if tool_name == "delete_event":
            calls["delete"] += 1
            return {"deleted": True}
        raise AssertionError(tool_name)

    g_retry.call_mcp_tool.side_effect = _flaky_mcp
    ok = await tc.delete_tracker_remote_managed_events(
        snapshot=snap,
        google_client=g_retry,
        total_timeout_s=5.0,
        max_attempts=3,
        retry_backoff_s=0.01,
    )
    assert ok is True
    assert calls == {"list": 2, "delete": 1}

    # 2. Hanging Google call -> aborted promptly by total_timeout_s and returns False
    g_hang = create_autospec(GoogleCalendarMCPClient, instance=True)

    async def _hang(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        await asyncio.sleep(5.0)
        return {}

    g_hang.call_mcp_tool.side_effect = _hang
    ok_hang = await tc.delete_tracker_remote_managed_events(
        snapshot=snap,
        google_client=g_hang,
        total_timeout_s=0.08,
        max_attempts=2,
        retry_backoff_s=0.01,
    )
    assert ok_hang is False


@pytest.mark.asyncio
async def test_weekly_scan_and_legacy_gws_block_deletes_and_ack_before_owner_reconnect_and_merge_watchlist(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item #4 + Low items:
    1. While owner is disconnected (not reconnected to original calendar):
       - POST /reconcile-ack returns 409 tracker_owner_not_reconnected
       - richard_earnings.cmd_apply does NOT call delete_event or reconcile_ack
       - researchdata_bridge legacy_gws refuses delete_event
    2. Reconcile-ack clears ONLY purge_ids seen at query time (not a newer disconnect).
    3. Concurrent backend watchlist.json clear is preserved (merged) by _save_watchlist.
    """
    owner_id = "11111111-2222-3333-4444-555555555555"
    auto_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    exec_id = "12345678-1234-1234-1234-1234567890ab"
    run_id = "87654321-4321-4321-4321-ba0987654321"
    bridge_tok = "bridge-tok-test"
    orig_cal = "orig-cal@group.calendar.google.com"
    pid_old = str(uuid4())
    pid_new = str(uuid4())

    monkeypatch.setenv("DALTON_ENABLED", "1")
    monkeypatch.setenv("DALTON_CAP_FUND_AUTOMATIONS", "1")
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", bridge_tok)
    monkeypatch.setenv("DALTON_TRACKER_CALENDAR_OWNER_ID", owner_id)
    monkeypatch.setenv("DALTON_TRACKER_CALENDAR_AUTOMATION_ID", auto_id)
    monkeypatch.setenv("DALTON_GCAL_BACKEND", "legacy_gws")
    monkeypatch.setenv("DALTON_GCAL_CALENDAR_ID", orig_cal)

    caller_tok = sign_caller_token(
        {
            "user": owner_id,
            "workspace": "ws-1",
            "thread": "th-1",
            "run_origin": "automation",
            "run_id": run_id,
            "turn_origin_automation_id": auto_id,
            "automation_execution_id": exec_id,
        }
    )
    assert caller_tok
    headers = {
        "X-Dalton-Bridge-Token": bridge_tok,
        "X-Dalton-Caller-Scope": "per-request",
        "X-Dalton-Caller-Token": caller_tok,
    }
    app = FastAPI()
    app.include_router(tc_router.router)
    transport = httpx.ASGITransport(app=app)

    # (a) Disconnected owner -> reconcile-status reports can_reconcile_and_ack=False,
    #     reconcile-ack returns 409 tracker_owner_not_reconnected!
    with (
        patch.object(
            integrations_db,
            "list_pending_tracker_reconcile_ledgers",
            autospec=True,
            return_value=[{"purge_id": pid_old, "tracker_calendar_id": orig_cal}],
        ),
        patch.object(integrations_db, "get_connection", autospec=True, return_value=None),
        patch.object(tc_router, "authorize_tracker_calendar_execution", autospec=True, return_value={"ok": True, "code": "ok"}),
    ):
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r_st = await client.get(
                "/api/v1/dalton/mcp/tracker-calendar/reconcile-status", headers=headers
            )
            assert r_st.status_code == 200
            assert r_st.json()["data"]["can_reconcile_and_ack"] is False
            assert r_st.json()["data"]["pending_calendar_ids"] == [orig_cal]

            r_ack = await client.post(
                "/api/v1/dalton/mcp/tracker-calendar/reconcile-ack",
                headers=headers,
                json={"purge_ids": [pid_old]},
            )
            assert r_ack.status_code == 409
            assert r_ack.json()["detail"]["code"] == "tracker_owner_not_reconnected"

    # (b) Reconnected to same calendar -> ack with purge_ids=[pid_old] clears ONLY pid_old (NOT pid_new!)
    now = datetime.now(UTC)
    reconn = IntegrationRow(
        user_id=owner_id,
        provider="google",
        service="calendar",
        oauth_client_id="123-c.apps.googleusercontent.com",
        provider_account_id="sub-1",
        provider_union_id=None,
        provider_email="owner@example.test",
        granted_scopes=GOOGLE_SCOPE_CALENDAR_LIST_RO,
        status=IntegrationStatus.CONNECTED,
        auth_epoch=5,
        authorized_at=now,
        token_generation=1,
        refresh_inflight_gen=None,
        refresh_started_at=None,
        expires_at=now + timedelta(hours=1),
        last_refresh_at=now,
        needs_reauth_at=None,
        last_error_code=None,
        reauth_notified_at=None,
        preferences={"tracker_calendar_id": orig_cal},
        created_at=now,
        updated_at=now,
        has_access_token=True,
        has_refresh_token=True,
    )
    clear_spy = create_autospec(integrations_db.clear_pending_tracker_reconcile, return_value=1)
    with (
        patch.object(
            integrations_db,
            "list_pending_tracker_reconcile_ledgers",
            autospec=True,
            return_value=[
                {"purge_id": pid_old, "tracker_calendar_id": orig_cal},
                {"purge_id": pid_new, "tracker_calendar_id": orig_cal},
            ],
        ),
        patch.object(integrations_db, "get_connection", autospec=True, return_value=reconn),
        patch.object(integrations_db, "clear_pending_tracker_reconcile", clear_spy),
        patch.object(tc_router, "authorize_tracker_calendar_execution", autospec=True, return_value={"ok": True, "code": "ok"}),
    ):
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r_ack_ok = await client.post(
                "/api/v1/dalton/mcp/tracker-calendar/reconcile-ack",
                headers=headers,
                json={"purge_ids": [pid_old], "calendar_id": orig_cal},
            )
            assert r_ack_ok.status_code == 200
            assert r_ack_ok.json()["data"]["cleared_purge_ids"] == [pid_old]
            clear_spy.assert_awaited_once_with(owner_id, purge_ids=[pid_old])

    # (c) Bridge under legacy_gws blocks delete_event while owner is disconnected & reconcile pending!
    monkeypatch.setenv("DALTON_BACKEND_INTERNAL_URL", "http://127.0.0.1:8000")
    bridge = rb.ResearchDataBridge(rb.BridgeConfig())
    fake_gcal_http = create_autospec(httpx.AsyncClient, instance=True)
    fake_gcal_http.get.return_value = _json_response(
        200,
        {
            "ok": True,
            "data": {
                "tracker_reconcile_needed": True,
                "pending_purge_ids": [pid_old],
                "pending_calendar_ids": [orig_cal],
                "owner_reconnected": False,
                "can_reconcile_and_ack": False,
            },
        },
    )
    bridge._gcal_http = fake_gcal_http
    gcal_run_spy = create_autospec(bridge._gcal_run)
    bridge._gcal_run = gcal_run_spy
    resp_del = await bridge._handle_gcal_call(
        1,
        {"route": "gcal", "operation": "delete_event", "event_id": "evt-12345"},
        15,
        raw_caller_token=caller_tok,
    )
    assert resp_del["result"]["isError"] is True
    assert "tracker_reconcile_owner_disconnected" in resp_del["result"]["content"][0]["text"]
    gcal_run_spy.assert_not_awaited()

    # (d) richard_earnings.cmd_apply skips deletions & ack while owner is disconnected,
    #     AND _save_watchlist merges concurrent backend clear instead of clobbering it!
    mod = _load_richard_earnings_module()
    ws = tmp_path / "ws_disc"
    (ws / "state" / "richard-earnings" / "scans" / "2026-11-28").mkdir(parents=True)
    wl_path = ws / "state" / "richard-earnings" / "watchlist.json"
    wl_path.write_text(
        json.dumps(
            {
                "watchlist_version": 1,
                "confirmed": [
                    {
                        "ticker": "GOOGL",
                        "name": "Alphabet (Google)",
                        "date": "2026-12-01",
                        "timing": "AMC",
                        "calendar_event_id": "ev-old-1",
                        "confidence": "high",
                    }
                ],
                "pending": [],
                "reported": [],
                "pending_delete_event_ids": ["ev-orphan-1"],
                "pending_reconcile_slots": [{"ticker": "MSFT", "date": "2026-12-02", "timing": "AMC"}],
            }
        ),
        encoding="utf-8",
    )
    (ws / "state" / "richard-earnings" / "scans" / "2026-11-28" / "A.jsonl").write_text(
        json.dumps(
            {
                "ticker": "GOOGL",
                "name": "Alphabet (Google)",
                "group": "A",
                "status": "announced",
                "earnings_date": "2026-12-10",
                "timing": "AMC",
                "confidence": "high",
                "quarter_label": "Q4",
                "source_url": "https://abc.xyz/investor",
                "evidence": "IR",
                "notes": None,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    seen_ops: list[str] = []

    def _disc_call_research(**kwargs: Any) -> dict[str, Any]:
        op = str(kwargs.get("operation") or "")
        seen_ops.append(op)
        if op == "reconcile_status":
            return {
                "ok": True,
                "data": {
                    "tracker_reconcile_needed": True,
                    "pending_purge_ids": [pid_old],
                    "pending_calendar_ids": [orig_cal],
                    "owner_reconnected": False,
                    "can_reconcile_and_ack": False,
                },
            }
        if op == "list_events":
            return {"ok": True, "data": {"events": []}}
        if op == "insert_event":
            return {"ok": True, "data": {"id": "ev-new-nvda"}}
        raise AssertionError(f"Unexpected op while owner disconnected: {op}")

    orig_call, orig_today = mod.call_research, mod.today_et
    mod.call_research = _disc_call_research
    mod.today_et = lambda: datetime(2026, 11, 28, tzinfo=ZoneInfo("America/New_York")).date()
    try:
        out = mod.cmd_apply(argparse.Namespace(workspace_dir=str(ws)))
    finally:
        mod.call_research = orig_call
        mod.today_et = orig_today
    assert out["ok"] is True
    assert "delete_event" not in seen_ops
    assert "reconcile_ack" not in seen_ops
    saved_wl = json.loads(wl_path.read_text(encoding="utf-8"))
    assert saved_wl["tracker_reconcile_needed"] is True

    # (e) Concurrent backend clear on disk (higher watchlist_version) is merged by _save_watchlist
    loaded = mod._load_watchlist(ws)
    assert loaded is not None
    # Simulate backend wiping event IDs & bumping watchlist_version while scan held `loaded`
    disk_now = json.loads(wl_path.read_text(encoding="utf-8"))
    disk_now["watchlist_version"] = int(disk_now.get("watchlist_version") or 1) + 5
    disk_now["tracker_cleared_at_version"] = disk_now["watchlist_version"]
    disk_now["tracker_reconcile_needed"] = True
    disk_now["tracker_reconcile_source"] = "backend"
    disk_now["tracker_reconcile_purge_id"] = pid_new
    disk_now["confirmed"][0]["calendar_event_id"] = None
    wl_path.write_text(json.dumps(disk_now), encoding="utf-8")

    # Scan tries to clear flag and save its stale in-memory copy -> merge MUST preserve backend clear!
    loaded["tracker_reconcile_needed"] = False
    mod._save_watchlist(ws, loaded)
    merged = json.loads(wl_path.read_text(encoding="utf-8"))
    assert merged["tracker_reconcile_needed"] is True
    assert merged["tracker_reconcile_purge_id"] == pid_new
    assert merged["confirmed"][0]["calendar_event_id"] is None


@pytest.mark.asyncio
async def test_drill_rejects_empty_run_mismatched_session_and_non_test_backend_db(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item #5:
    1. _verify_drill_post_purge fails on empty affected_threads_count == 0 (never passes on empty run).
    2. run_calendar_purge_drill rejects BEFORE disconnect when GET /integrations returns wrong user/calendar.
    3. Backend DELETE /integrations/google/calendar?expected_calendar_id=... returns 403 when backend DB
       does not end with '_test', without calling begin_disconnect.
    """
    probe = _load_probe_module()
    test_owner = "99999999-8888-7777-6666-555555555555"
    test_cal = "test-drill-cal@group.calendar.google.com"
    monkeypatch.setenv("DALTON_ENABLED", "1")
    monkeypatch.setenv("DALTON_TRACKER_CALENDAR_OWNER_ID", test_owner)

    # 1. Empty run fails _verify_drill_post_purge
    empty_ledger = dc_replace(
        _make_ledger(test_owner),
        local_purge_status=LocalPurgeStatus.COMPLETED,
        tracker_reconcile_needed=False,
        purged_max_turn_by_thread={},  # NO affected thread!
    )

    class _ZeroCur:
        async def __aenter__(self) -> _ZeroCur:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def execute(self, _sql: str, _params: Any = None) -> None:
            return None

        async def fetchone(self) -> dict[str, Any]:
            return {"leaked_count": 0, "unpurged": 0}

        async def fetchall(self) -> list[dict[str, Any]]:
            return []

    class _ZeroConn:
        def cursor(self, **_kwargs: Any) -> _ZeroCur:
            return _ZeroCur()

    async def _cal_ok(**_kwargs: Any) -> tuple[bool, bool]:
        return True, True

    async def _followup_ok(**_kwargs: Any) -> tuple[bool, dict[str, Any]]:
        return True, {"http_status": 200}

    be = create_autospec(SandboxBackend, instance=True)
    be.aread_text.return_value = "{}"

    async def _be_resolver(_ws_id: str) -> Any:
        return be

    with (
        patch.object(integrations_db, "get_purge_ledger", autospec=True, return_value=empty_ledger),
        patch.object(integrations_db, "get_connection", autospec=True, return_value=None),
    ):
        ok_empty, detail_empty = await probe._verify_drill_post_purge(
            owner_id=test_owner,
            purge_id=empty_ledger.purge_id,
            fixtures={
                "thread_id": str(uuid4()),
                "workspace_id": "ws-1",
                "canary": "CANARY_1",
                "managed_event_id": "ev-m",
                "kept_event_id": "ev-k",
                "apply_rel_path": "state/richard-earnings/scans/2026-11-28/apply.json",
            },
            effective_calendar_id=test_cal,
            workspace_backend_resolver=_be_resolver,
            calendar_check_fn=_cal_ok,
            followup_fn=_followup_ok,
            conn=_ZeroConn(),
        )
    assert ok_empty is False
    assert detail_empty["affected_thread_present"] is False

    # 2. Backend GET /integrations session user mismatch aborts drill BEFORE disconnect
    http_mock = create_autospec(httpx.AsyncClient, instance=True)
    http_mock.get.return_value = _json_response(
        200,
        {
            "user_id": probe.PROD_TRACKER_CALENDAR_OWNER_ID,
            "connections": [
                {"provider": "google", "service": "calendar", "preferences": {"tracker_calendar_id": test_cal}}
            ],
        },
    )
    ok_sess, detail_sess = await probe._verify_backend_session_and_calendar(
        backend_url="http://127.0.0.1:8000",
        owner_id=test_owner,
        expected_calendar_id=test_cal,
        http_client=http_mock,
    )
    assert ok_sess is False
    assert detail_sess["reason"] == "backend_session_belongs_to_prod_owner"

    # 3. Backend DELETE /integrations/google/calendar?expected_calendar_id=... rejects non-_test DB!
    from src.dalton.app import integrations_router as ir

    app = FastAPI()
    app.include_router(ir.router)
    app.dependency_overrides[ir.require_integration_web_session] = lambda: ir.IntegrationSessionContext(
        user_id=test_owner, auth_mode="local", session_id="s1", user_email=None
    )
    begin_spy = create_autospec(ir.begin_disconnect)
    with (
        patch.object(ir, "require_personal_integration_capability", autospec=True, return_value=CapabilityId.GOOGLE_CALENDAR),
        patch.object(ir.db, "has_user_any_integration_records", autospec=True, return_value=True),
        patch.object(ir, "_query_backend_current_database", autospec=True, return_value="langalpha"),
        patch.object(ir, "begin_disconnect", begin_spy),
    ):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            r_del = await client.delete(
                f"/api/v1/dalton/integrations/google/calendar?expected_calendar_id={test_cal}"
            )
    assert r_del.status_code == 403
    assert r_del.json()["detail"]["code"] == "drill_requires_test_database"
    begin_spy.assert_not_awaited()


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
