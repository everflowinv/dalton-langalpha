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
from types import SimpleNamespace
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
    assert any("dalton_tracker_calendar_delete_leases" in s for s in up_sql)
    assert any("DROP TABLE IF EXISTS dalton_conversation_digest_versions" in s for s in down_sql)
    assert any("DROP TABLE IF EXISTS dalton_tracker_calendar_delete_leases" in s for s in down_sql)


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

        async def aexecute(self, _cmd: str) -> SimpleNamespace:
            return SimpleNamespace(exit_code=0, output="DIGEST_FENCE_OK\n")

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
    tmp_path: Path,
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

    ws_root = tmp_path / "ws1"
    (ws_root / "state" / "richard-earnings" / "scans" / "2026-11-21").mkdir(parents=True)
    wl_path = ws_root / "state" / "richard-earnings" / "watchlist.json"
    apply_path = ws_root / "state" / "richard-earnings" / "scans" / "2026-11-21" / "apply.json"
    wl_path.write_text(
        json.dumps(
            {
                "confirmed": [{"ticker": "NVDA", "calendar_event_id": "ev-new-1"}],
                "pending": [],
                "reported": [{"ticker": "AAPL", "calendar_event_id": "ev-old-1"}],
                "pending_delete_event_ids": ["ev-stale"],
            }
        ),
        encoding="utf-8",
    )
    apply_path.write_text(
        json.dumps(
            {"applied": [{"ticker": "NVDA", "event_id": "ev-new-1", "old_event_id": "ev-prev"}]}
        ),
        encoding="utf-8",
    )
    backend = create_autospec(SandboxBackend, instance=True)
    backend.normalize_path.side_effect = lambda p: p if p.startswith("/") else str(ws_root / p)
    backend.als.return_value = {"entries": [{"path": "watchlist.json"}]}

    async def _aglob(pattern: str, path: str = "/") -> dict[str, Any]:
        if pattern == "apply.json":
            return {"matches": [{"path": str(apply_path)}]}
        return {"matches": []}

    async def _aread(path: str) -> str | None:
        p = Path(path) if path.startswith("/") else ws_root / path
        return p.read_text(encoding="utf-8") if p.exists() else None

    async def _awrite(path: str, content: str) -> bool:
        p = Path(path) if path.startswith("/") else ws_root / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return True

    async def _aexec(cmd: str) -> SimpleNamespace:
        proc = await asyncio.create_subprocess_shell(
            cmd,
            cwd=str(ws_root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out_b, err_b = await proc.communicate()
        return SimpleNamespace(
            exit_code=int(proc.returncode or 0),
            output=(out_b + err_b).decode("utf-8", errors="replace"),
        )

    backend.aglob.side_effect = _aglob
    backend.aread_text.side_effect = _aread
    backend.awrite_text.side_effect = _awrite
    backend.aexecute.side_effect = _aexec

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
    wl_after = json.loads(wl_path.read_text(encoding="utf-8"))
    assert wl_after["confirmed"][0]["calendar_event_id"] is None
    assert wl_after["reported"][0]["calendar_event_id"] is None
    assert wl_after["pending_delete_event_ids"] == []
    assert "tracker_reconcile_calendar_id" not in wl_after
    apply_after = json.loads(apply_path.read_text(encoding="utf-8"))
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
        patch.object(
            integrations_db,
            "count_inflight_tracker_calendar_delete_leases",
            autospec=True,
            return_value=0,
        ),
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
                    "owner_reconnected": True,
                    "can_reconcile_and_ack": True,
                },
            }
        if op == "reconcile_ack":
            ack_called = True
            assert kwargs.get("purge_ids") == ["p-reconcile-1"]
            assert "calendar_id" not in kwargs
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

    monkeypatch.setenv("DALTON_PROD_GCAL_CALENDAR_ID", prod_cal)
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
    tmp_path: Path,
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
        patch.object(
            integrations_db,
            "count_inflight_tracker_calendar_delete_leases",
            autospec=True,
            return_value=0,
        ),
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
    ws_root = tmp_path / "ws_switch"
    (ws_root / "state" / "richard-earnings").mkdir(parents=True)
    wl_path = ws_root / "state" / "richard-earnings" / "watchlist.json"
    wl_path.write_text(
        json.dumps(
            {"confirmed": [{"ticker": "NVDA", "calendar_event_id": "ev-1"}], "pending": [], "reported": []}
        ),
        encoding="utf-8",
    )
    backend = create_autospec(SandboxBackend, instance=True)
    backend.normalize_path.side_effect = lambda p: p if p.startswith("/") else str(ws_root / p)
    backend.als.return_value = {"entries": [{"path": "watchlist.json"}]}
    backend.aglob.return_value = {"matches": []}

    async def _aexec(cmd: str) -> SimpleNamespace:
        proc = await asyncio.create_subprocess_shell(
            cmd,
            cwd=str(ws_root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out_b, err_b = await proc.communicate()
        return SimpleNamespace(
            exit_code=int(proc.returncode or 0),
            output=(out_b + err_b).decode("utf-8", errors="replace"),
        )

    backend.aexecute.side_effect = _aexec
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
    wl_after = json.loads(wl_path.read_text(encoding="utf-8"))
    assert wl_after["confirmed"][0]["calendar_event_id"] is None
    assert wl_after["tracker_reconcile_needed"] is True
    assert "tracker_reconcile_calendar_id" not in wl_after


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


# ---------------------------------------------------------------------------
# 8. Round 3 Review Fixes (Codex H1/H2/H3/M1/M3/M4/M5 & Carbon H1/H2/M1/L1)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r3_h1_in_flight_stale_digest_writer_cannot_overwrite_or_resurrect_published_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex H1: Writer A passes verify_before_file_write() and stalls mid-write; Writer B
    takes over and publishes clean v2 (or deletes the file); Writer A then completes its
    delayed write and is ATOMICALLY rejected by the sandbox generation fence without touching
    the published file (even if Writer A exits immediately afterward).
    """
    from src.dalton.conversations import render as render_mod

    ws_root = tmp_path / "ws_digest"
    ws_root.mkdir(parents=True)
    stage_root = tmp_path / "backend_stage_r3"
    stage_root.mkdir(parents=True)
    monkeypatch.setattr(render_mod, "_DIGEST_STAGE_ROOT", str(stage_root))

    a_staged = asyncio.Event()
    release_a = asyncio.Event()

    backend_a = create_autospec(SandboxBackend, instance=True)
    backend_b = create_autospec(SandboxBackend, instance=True)

    def _norm(rel: str) -> str:
        return rel if rel.startswith("/") else str(ws_root / rel)

    async def _real_aexec(cmd: str) -> SimpleNamespace:
        proc = await asyncio.create_subprocess_shell(
            cmd,
            cwd=str(ws_root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out_b, err_b = await proc.communicate()
        return SimpleNamespace(
            exit_code=int(proc.returncode or 0),
            output=(out_b + err_b).decode("utf-8", errors="replace"),
        )

    async def _stalled_verify_a(*, date_et: str = "") -> None:
        _ = date_et
        a_staged.set()
        await release_a.wait()

    backend_a.normalize_path.side_effect = _norm
    backend_a.aexecute.side_effect = _real_aexec

    backend_b.normalize_path.side_effect = _norm
    backend_b.aexecute.side_effect = _real_aexec

    def _make_guard(ver: int, gen: int, *, verify_fn: Any = None) -> Any:
        guard = create_autospec(purge_mod._DigestWriteGuard, instance=True)
        guard.expected_version = ver
        guard.writer_gen = gen
        if verify_fn is not None:
            guard.verify_before_file_write.side_effect = verify_fn
        else:
            guard.verify_before_file_write.return_value = None

        @asynccontextmanager
        async def _tx(*, date_et: str = "") -> Any:
            yield object()

        guard.atomic_db_index_tx.side_effect = _tx
        return guard

    guard_a = _make_guard(1, 1, verify_fn=_stalled_verify_a)
    guard_b = _make_guard(2, 2)
    upsert_spy = create_autospec(render_mod.bulk_upsert_files, return_value=None)
    del_spy = create_autospec(render_mod.delete_file_rows, return_value=None)

    rel_path = "conversations/2026-11-28.md"
    with (
        patch.object(render_mod, "bulk_upsert_files", upsert_spy),
        patch.object(render_mod, "delete_file_rows", del_spy),
    ):
        # 1. Start Writer A; it passes verify_before_file_write() and stages temp file, then stalls.
        task_a = asyncio.create_task(
            render_mod.write_conversation_file_to_backend(
                "ws-1",
                rel_path,
                "STALE SECRET CONTENT FROM WRITER A",
                backend=backend_a,
                write_guard=guard_a,
                date_et="2026-11-28",
            )
        )
        await a_staged.wait()
        assert not (ws_root / rel_path).exists()

        # 2. Writer B takes over and publishes clean v2 while A is stalled mid-write.
        await render_mod.write_conversation_file_to_backend(
            "ws-1",
            rel_path,
            "CLEAN V2 CONTENT FROM WRITER B",
            backend=backend_b,
            write_guard=guard_b,
            date_et="2026-11-28",
        )
        assert (ws_root / rel_path).read_text(encoding="utf-8") == "CLEAN V2 CONTENT FROM WRITER B"

        # 3. Writer A wakes up and finishes -> atomically rejected WITHOUT touching clean v2!
        release_a.set()
        with pytest.raises(render_mod.StaleDigestWriteError) as exc_a:
            await task_a
        assert exc_a.value.file_dirty is False
        assert (ws_root / rel_path).read_text(encoding="utf-8") == "CLEAN V2 CONTENT FROM WRITER B"
        assert upsert_spy.await_count == 1  # only Writer B indexed

        # 4. Writer C removes the file (v3, gen=3) while stale Writer A2 tries to resurrect (v2, gen=2)
        guard_c = _make_guard(3, 3)
        await render_mod.remove_conversation_file_from_backend(
            "ws-1",
            rel_path,
            backend=backend_b,
            write_guard=guard_c,
            date_et="2026-11-28",
        )
        assert not (ws_root / rel_path).exists()

        guard_stale_resurrect = _make_guard(2, 2)
        with pytest.raises(render_mod.StaleDigestWriteError) as exc_res:
            await render_mod.write_conversation_file_to_backend(
                "ws-1",
                rel_path,
                "RESURRECTED STALE CONTENT",
                backend=backend_b,
                write_guard=guard_stale_resurrect,
                date_et="2026-11-28",
            )
        assert exc_res.value.file_dirty is False
        assert not (ws_root / rel_path).exists()


@pytest.mark.asyncio
async def test_r3_h2_drill_and_backend_disconnect_guards_fail_closed_on_empty_allowlist_or_prod_exclusion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex H2: Both backend DELETE /integrations/google/calendar?expected_calendar_id=...
    and gws_migration_probe MUST reject when DALTON_PROD_GCAL_CALENDAR_ID is empty/missing,
    when DALTON_DRILL_ALLOWED_TEST_CALENDAR_IDS is missing/comma-only, or when prod calendar
    appears in the allowlist — strictly BEFORE creating test events or disconnecting.
    """
    from fastapi import FastAPI
    from src.dalton.app import integrations_router as ir
    from scripts.dalton.ops import gws_migration_probe as probe

    monkeypatch.setenv("DALTON_ENABLED", "1")
    monkeypatch.setenv("DALTON_AUTH_MODE", "oss")
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "test-key-feishu-r3")
    test_owner = "99999999-8888-7777-6666-555555555555"
    test_cal = "test-cal-r3@group.calendar.google.com"
    prod_cal = "prod-cal-r3@group.calendar.google.com"

    app = FastAPI()
    app.include_router(ir.router)
    app.dependency_overrides[ir.require_integration_web_session] = lambda: ir.IntegrationSessionContext(
        user_id=test_owner,
        auth_mode="oss",
        session_id=None,
        user_email="tester@example.com",
    )

    begin_spy = create_autospec(ir.begin_disconnect)
    with (
        patch.object(ir, "require_personal_integration_capability", autospec=True, return_value=CapabilityId.GOOGLE_CALENDAR),
        patch.object(ir.db, "has_user_any_integration_records", autospec=True, return_value=True),
        patch.object(ir, "_query_backend_current_database", autospec=True, return_value="langalpha_test"),
        patch.object(ir, "begin_disconnect", begin_spy),
    ):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Missing DALTON_PROD_GCAL_CALENDAR_ID -> 403
            monkeypatch.delenv("DALTON_PROD_GCAL_CALENDAR_ID", raising=False)
            monkeypatch.setenv("DALTON_DRILL_ALLOWED_TEST_CALENDAR_IDS", test_cal)
            r1 = await client.delete(
                f"/api/v1/dalton/integrations/google/calendar?expected_calendar_id={test_cal}"
            )
            assert r1.status_code == 403
            assert r1.json()["detail"]["code"] == "drill_prod_calendar_exclusion_required"

            # 2. Missing or comma-only DALTON_DRILL_ALLOWED_TEST_CALENDAR_IDS -> 403
            monkeypatch.setenv("DALTON_PROD_GCAL_CALENDAR_ID", prod_cal)
            for bad_allow in ("", " , , "):
                monkeypatch.setenv("DALTON_DRILL_ALLOWED_TEST_CALENDAR_IDS", bad_allow)
                r2 = await client.delete(
                    f"/api/v1/dalton/integrations/google/calendar?expected_calendar_id={test_cal}"
                )
                assert r2.status_code == 403
                assert r2.json()["detail"]["code"] == "drill_allowlist_required"

            # 3. Production calendar accidentally listed in allowlist -> 403
            monkeypatch.setenv("DALTON_DRILL_ALLOWED_TEST_CALENDAR_IDS", f"{test_cal},{prod_cal}")
            r3 = await client.delete(
                f"/api/v1/dalton/integrations/google/calendar?expected_calendar_id={test_cal}"
            )
            assert r3.status_code == 403
            assert r3.json()["detail"]["code"] == "drill_prod_calendar_in_allowlist"

    begin_spy.assert_not_awaited()

    # 4. Probe script & _seed_and_verify_drill_fixtures enforce the exact same policy BEFORE touching Google
    g_client = create_autospec(GoogleCalendarMCPClient, instance=True)
    monkeypatch.delenv("DALTON_PROD_GCAL_CALENDAR_ID", raising=False)
    monkeypatch.setenv("DALTON_DRILL_ALLOWED_TEST_CALENDAR_IDS", test_cal)
    with patch.object(probe, "_configured_pool_database_name", return_value="langalpha_test"):
        rc_probe, out_probe = await probe.run_calendar_purge_drill(
            owner_id=test_owner,
            allowed_test_calendar_ids=[test_cal],
            dry_run=True,
        )
    assert rc_probe == 1 and out_probe["error"] == "guard_failed"

    ok_seed, seed_detail = await probe._seed_and_verify_drill_fixtures(
        owner_id=test_owner,
        conn_row=SimpleNamespace(access_token="tok", auth_epoch=1, provider_account_id="sub-1"),
        effective_calendar_id=test_cal,
        allowed_test_calendar_ids=[test_cal],
        google_client=g_client,
    )
    assert ok_seed is False
    assert seed_detail["reason"] == "drill_calendar_policy_failed"
    g_client.call_mcp_tool.assert_not_awaited()


@pytest.mark.asyncio
async def test_r3_carbon_h2_m1_drill_seed_and_verify_real_schema_order_and_cleanup_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Carbon H2 & Codex M1: _seed_and_verify_drill_fixtures resolves tracker workspace and
    seeds DB using real PostgreSQL columns (current_status, dynamic thread_index, created_at,
    conversation_responses in_progress->completed without content col, thread_search_turns
    user_text/answer_text) BEFORE creating remote events, and cleans up created remote events
    if workspace fixture write fails. _verify_drill_post_purge checks real schema columns too.
    """
    from scripts.dalton.ops import gws_migration_probe as probe
    from src.dalton.integrations import tracker_calendar as tc

    owner_id = "99999999-8888-7777-6666-555555555555"
    auto_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    test_cal = "test-cal-schema@group.calendar.google.com"
    prod_cal = "prod-cal-schema@group.calendar.google.com"
    monkeypatch.setenv("DALTON_TRACKER_CALENDAR_AUTOMATION_ID", auto_id)
    monkeypatch.setenv("DALTON_PROD_GCAL_CALENDAR_ID", prod_cal)
    monkeypatch.setenv("DALTON_DRILL_ALLOWED_TEST_CALENDAR_IDS", test_cal)

    events_order: list[str] = []
    executed_sql: list[str] = []

    class _FakeCur:
        def __init__(self) -> None:
            self._one: dict[str, Any] | None = None

        async def __aenter__(self) -> _FakeCur:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def execute(self, sql: str, _params: Any = None) -> None:
            norm = " ".join(sql.split())
            executed_sql.append(norm)
            if "FROM workspaces" in norm:
                self._one = {"wid": "11111111-1111-1111-1111-111111111111"}
            elif "MAX(thread_index)" in norm:
                self._one = {"next_idx": 7}
            elif "AS leaked_count" in norm:
                self._one = {"leaked_count": 0}
            elif "AS unpurged" in norm:
                self._one = {"unpurged": 0}
            else:
                self._one = None

        async def fetchone(self) -> dict[str, Any] | None:
            return self._one

        async def fetchall(self) -> list[dict[str, Any]]:
            return []

    class _FakeConn:
        def cursor(self, **_kwargs: Any) -> _FakeCur:
            return _FakeCur()

        @asynccontextmanager
        async def transaction(self) -> Any:
            yield

    @asynccontextmanager
    async def _fake_db(_conn: Any = None) -> Any:
        yield _FakeConn()

    # Case 1: Workspace backend unavailable -> fails BEFORE creating any remote events!
    g_client_1 = create_autospec(GoogleCalendarMCPClient, instance=True)

    async def _no_backend(_ws_id: str) -> None:
        events_order.append("resolve_ws_none")
        return None

    with (
        patch.object(integrations_db, "get_connection", autospec=True, return_value=SimpleNamespace(access_token="tok-1")),
        patch.object(tc, "_resolve_tracker_workspace_id", autospec=True, return_value="ws-1"),
    ):
        ok1, det1 = await probe._seed_and_verify_drill_fixtures(
            owner_id=owner_id,
            conn_row=SimpleNamespace(access_token="tok-1", auth_epoch=1, provider_account_id="sub-1"),
            effective_calendar_id=test_cal,
            allowed_test_calendar_ids=[test_cal],
            google_client=g_client_1,
            workspace_backend_resolver=_no_backend,
        )
    assert ok1 is False and det1["reason"] == "drill_tracker_workspace_backend_unavailable"
    g_client_1.call_mcp_tool.assert_not_awaited()

    # Case 2: Workspace write fails AFTER creating 2 remote events -> both remote events deleted!
    backend_fail = create_autospec(SandboxBackend, instance=True)
    backend_fail.aread_text.return_value = None
    backend_fail.awrite_text.return_value = False

    async def _ws_fail(_ws_id: str) -> Any:
        events_order.append("resolve_ws_ok")
        return backend_fail

    deleted_on_rollback: list[str] = []
    create_n = 0

    async def _mcp_call(*, access_token: str, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        nonlocal create_n
        events_order.append(f"mcp:{tool_name}")
        if tool_name == "create_event":
            create_n += 1
            return {"event": {"id": f"ev-drill-{create_n}", "summary": arguments["summary"], "description": arguments["description"]}}
        if tool_name == "list_events":
            return {"events": [{"id": "ev-drill-1"}, {"id": "ev-drill-2"}]}
        if tool_name == "delete_event":
            deleted_on_rollback.append(arguments["eventId"])
            return {"deleted": True}
        raise AssertionError(tool_name)

    g_client_2 = create_autospec(GoogleCalendarMCPClient, instance=True)
    g_client_2.call_mcp_tool.side_effect = _mcp_call

    with (
        patch.object(integrations_db, "get_connection", autospec=True, return_value=SimpleNamespace(access_token="tok-1")),
        patch.object(integrations_db, "record_touch", autospec=True, return_value=None),
        patch.object(tc, "_resolve_tracker_workspace_id", autospec=True, return_value="ws-1"),
        patch("src.server.database.pool.get_db_connection", _fake_db),
    ):
        ok2, det2 = await probe._seed_and_verify_drill_fixtures(
            owner_id=owner_id,
            conn_row=SimpleNamespace(access_token="tok-1", auth_epoch=1, provider_account_id="sub-1"),
            effective_calendar_id=test_cal,
            allowed_test_calendar_ids=[test_cal],
            google_client=g_client_2,
            workspace_backend_resolver=_ws_fail,
        )
    assert ok2 is False and det2["reason"] == "drill_workspace_fixture_write_failed"
    assert deleted_on_rollback == ["ev-drill-1", "ev-drill-2"]
    # Verify real PG schema SQL was used (no nonexistent columns or fixed thread_index=1)
    all_seed_sql = "\n".join(executed_sql)
    assert "current_status" in all_seed_sql
    assert "MAX(thread_index)" in all_seed_sql
    assert "in_progress" in all_seed_sql and "UPDATE conversation_responses SET status = 'completed'" in all_seed_sql
    assert "user_text, answer_text" in all_seed_sql
    assert "content_text" not in all_seed_sql

    # Case 3: _verify_drill_post_purge queries real schema columns (metadata::text, user_text, answer_text)
    executed_sql.clear()
    now = datetime.now(UTC)
    fake_ledger = PurgeLedgerRow(
        purge_id=str(uuid4()),
        user_id=owner_id,
        provider="google",
        service="calendar",
        oauth_client_id="cid",
        provider_account_id="sub-1",
        auth_epoch_upto=1,
        trigger_reason=TriggerReason.USER_DISCONNECT,
        local_purge_status=LocalPurgeStatus.COMPLETED,
        purged_max_turn_by_thread={"22222222-2222-2222-2222-222222222222": {"min_turn": 1, "max_turn": 1}},
        tracker_reconcile_needed=False,
        local_completed_at=now,
        remote_revoke_status=RemoteRevokeStatus.SUCCEEDED,
        retry_count=0,
        next_retry_at=None,
        last_remote_error=None,
        remote_completed_at=now,
        disconnected_at=now,
        completed_at=now,
        has_revoke_token=False,
    )
    backend_clean = create_autospec(SandboxBackend, instance=True)
    backend_clean.aread_text.return_value = "{}"

    async def _ws_clean(_ws_id: str) -> Any:
        return backend_clean

    async def _cal_ok(**_kwargs: Any) -> tuple[bool, bool]:
        return True, True

    async def _followup_ok(**_kwargs: Any) -> tuple[bool, dict[str, Any]]:
        return True, {"http_status": 200}

    with (
        patch.object(integrations_db, "get_purge_ledger", autospec=True, return_value=fake_ledger),
        patch.object(integrations_db, "get_connection", autospec=True, return_value=None),
        patch("src.server.database.pool.get_db_connection", _fake_db),
    ):
        v_ok, _v_det = await probe._verify_drill_post_purge(
            owner_id=owner_id,
            purge_id=fake_ledger.purge_id,
            fixtures={
                "thread_id": "22222222-2222-2222-2222-222222222222",
                "workspace_id": "ws-1",
                "canary": "DRILL_CANARY_XYZ",
                "managed_event_id": "ev-drill-1",
                "kept_event_id": "ev-drill-2",
                "apply_rel_path": "state/richard-earnings/scans/2026-11-28/apply.json",
            },
            effective_calendar_id=test_cal,
            workspace_backend_resolver=_ws_clean,
            calendar_check_fn=_cal_ok,
            followup_fn=_followup_ok,
        )
    assert v_ok is True
    verify_sql = "\n".join(executed_sql)
    assert "metadata::text" in verify_sql
    assert "user_text LIKE" in verify_sql and "answer_text LIKE" in verify_sql
    assert "content_text" not in verify_sql


@pytest.mark.asyncio
async def test_r3_h3_disconnect_registration_protects_calendar_and_legacy_gws_fails_closed_all_entrypoints(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex H3:
    1. Phase 1 disconnect registration immediately sets tracker_reconcile_needed=True.
    2. bridge._handle_gcal_call (legacy_gws delete_event) fails closed on missing token, 403, 503,
       or network error — NEVER executing gws delete.
    3. bridge.handle_tracker_calendar_legacy_gws (admin callback) AND tracker_calendar_router
       (legacy_gws branch) enforce the same fail-closed check before delete_event.
    """
    from fastapi import FastAPI
    from scripts.dalton import researchdata_bridge as rb
    from src.dalton.app import tracker_calendar_router as tc_router
    from src.dalton.integrations import tracker_calendar as tc
    from src.dalton.sandbox_caller_identity import sign_caller_token
    from src.dalton.services import user_integrations_lifecycle as lc

    owner_id = "11111111-2222-3333-4444-555555555555"
    cal_id = "cal-protect-r3@group.calendar.google.com"
    bridge_tok = "bridge-admin-r3-secret"
    monkeypatch.setenv("DALTON_ENABLED", "1")
    monkeypatch.setenv("DALTON_TRACKER_CALENDAR_OWNER_ID", owner_id)
    monkeypatch.setenv("DALTON_TRACKER_CALENDAR_AUTOMATION_ID", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
    monkeypatch.setenv("DALTON_GCAL_BACKEND", "legacy_gws")
    monkeypatch.setenv("DALTON_GCAL_CALENDAR_ID", cal_id)
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", bridge_tok)
    monkeypatch.setenv("DALTON_BACKEND_INTERNAL_URL", "http://127.0.0.1:8000")

    # 1. Phase 1 registration immediately sets tracker_reconcile_needed=True
    insert_spy = create_autospec(integrations_db.insert_purge_ledger)

    class _NoTouchCur:
        async def __aenter__(self) -> _NoTouchCur:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def execute(self, _sql: str, _params: Any = None) -> None:
            return None

        async def fetchall(self) -> list[Any]:
            return []

    class _NoTouchConn:
        def cursor(self, **_kwargs: Any) -> _NoTouchCur:
            return _NoTouchCur()

    with patch.object(lc.db, "insert_purge_ledger", insert_spy):
        await lc._lock_and_register_phase1_tx(
            _NoTouchConn(),
            user_id=owner_id,
            provider="google",
            service="calendar",
            oauth_client_id="cid",
            provider_account_id="sub-1",
            auth_epoch_upto=1,
            trigger_reason=TriggerReason.USER_DISCONNECT,
            remote_revoke_status=RemoteRevokeStatus.PENDING,
            encrypted_revoke_token=None,
            tracker_calendar_id=cal_id,
        )
    insert_spy.assert_awaited_once()
    assert insert_spy.await_args.kwargs["tracker_reconcile_needed"] is True
    assert insert_spy.await_args.kwargs["tracker_calendar_id"] == cal_id

    # 2. Bridge _handle_gcal_call & handle_tracker_calendar_legacy_gws fail closed on missing token / 403 / 503
    monkeypatch.setenv("DALTON_BRIDGE_USAGE_FILE", str(tmp_path / "usage.json"))
    empty_env = tmp_path / "bridge.env"
    empty_env.write_text("", encoding="utf-8")
    monkeypatch.setenv("DALTON_BRIDGE_ENV_FILE", str(empty_env))
    bridge = rb.ResearchDataBridge(rb.BridgeConfig())
    run_spy = create_autospec(bridge._gcal_run)
    monkeypatch.setattr(bridge, "_gcal_run", run_spy)

    # 2a. Missing caller token -> blocked!
    resp_notok = await bridge._handle_gcal_call(
        1, {"route": "gcal", "operation": "delete_event", "event_id": "evt-12345"}, 15, raw_caller_token=None
    )
    body_notok = json.loads(resp_notok["result"]["content"][0]["text"])
    assert body_notok["ok"] is False
    assert body_notok["error_code"] == "tracker_reconcile_status_unavailable"

    # 2b. Backend returns 403 or 503 -> blocked!
    for err_status in (403, 503):
        http_err = create_autospec(httpx.AsyncClient, instance=True)
        http_err.get.return_value = httpx.Response(err_status, json={"detail": {"code": f"err_{err_status}"}})
        bridge._gcal_http = http_err
        resp_err = await bridge._handle_gcal_call(
            2,
            {"route": "gcal", "operation": "delete_event", "event_id": "evt-12345"},
            15,
            raw_caller_token="signed-tok",
        )
        body_err = json.loads(resp_err["result"]["content"][0]["text"])
        assert body_err["ok"] is False
        assert body_err["error_code"] == f"err_{err_status}"

        # Same check in admin callback handle_tracker_calendar_legacy_gws!
        code_cb, payload_cb = await bridge.handle_tracker_calendar_legacy_gws(
            {"operation": "delete_event", "arguments": {"event_id": "evt-12345"}, "raw_caller_token": "signed-tok"}
        )
        assert code_cb == 200
        assert payload_cb["payload"]["ok"] is False

    run_spy.assert_not_awaited()

    # 3. Backend tracker_calendar_router legacy_gws branch blocks delete_event while disconnect is running
    app = FastAPI()
    app.include_router(tc_router.router)
    raw_tok = sign_caller_token(
        {
            "user": owner_id,
            "workspace": "ws-1",
            "thread": "t-1",
            "run_origin": "automation",
            "run_id": "r-1",
            "turn_origin_automation_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            "automation_execution_id": "exec-1",
        },
        admin_token=bridge_tok,
    )
    assert raw_tok is not None
    exec_legacy_spy = create_autospec(tc_router.execute_tracker_calendar_legacy_gws)
    with (
        patch.object(tc_router, "require_capability", autospec=True, return_value=None),
        patch.object(tc_router, "authorize_tracker_calendar_execution", autospec=True, return_value={"ok": True}),
        patch.object(
            integrations_db,
            "list_pending_tracker_reconcile_ledgers",
            autospec=True,
            return_value=[{"purge_id": "p-running", "tracker_calendar_id": cal_id, "local_purge_status": "running"}],
        ),
        patch.object(integrations_db, "get_connection", autospec=True, return_value=None),
        patch.object(tc_router, "execute_tracker_calendar_legacy_gws", exec_legacy_spy),
        patch.object(tc, "has_capability", autospec=True, return_value=True),
    ):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r_del = await client.post(
                "/api/v1/dalton/mcp/tracker-calendar",
                json={"operation": "delete_event", "arguments": {"event_id": "evt-12345"}},
                headers={
                    "X-Dalton-Bridge-Token": bridge_tok,
                    "X-Dalton-Caller-Scope": "per-request",
                    "X-Dalton-Caller-Token": raw_tok,
                },
            )
    assert r_del.status_code == 200
    assert r_del.json()["payload"]["ok"] is False
    assert r_del.json()["payload"]["error_code"] == "tracker_reconcile_owner_disconnected"
    exec_legacy_spy.assert_not_awaited()


@pytest.mark.asyncio
async def test_r3_carbon_h1_m4_reconcile_full_chain_via_handle_tools_call_and_purge_ids_required(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Carbon H1 & Codex M4:
    1. research MCP inputSchema declares purge_ids (array[string]) so PTC tool_generator binds it.
    2. Real bridge.handle_tools_call('research', ...) passes ROUTE_CONTRACT_SPECS validation for
       both reconcile_status and reconcile_ack(purge_ids=...).
    3. reconcile_status strips pending_calendar_ids & connected_calendar_id so raw calendar ID
       never leaks to sandbox and _gcal_redact never turns it into '[calendar]'.
    4. End-to-end reconcile_ack with matching DALTON_GCAL_CALENDAR_ID returns 200 cleared;
       omitting/emptying purge_ids returns 400 purge_ids_required; running purge returns 409.
    """
    from fastapi import FastAPI
    from scripts.dalton import researchdata_bridge as rb
    from src.dalton.app import tracker_calendar_router as tc_router
    from src.dalton.sandbox_caller_identity import sign_caller_token

    owner_id = "11111111-2222-3333-4444-555555555555"
    auto_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    cal_id = "cal-secret-owner@group.calendar.google.com"
    bridge_tok = "bridge-admin-h1-secret"
    purge_id_done = str(uuid4())
    purge_id_running = str(uuid4())

    monkeypatch.setenv("DALTON_ENABLED", "1")
    monkeypatch.setenv("DALTON_TRACKER_CALENDAR_OWNER_ID", owner_id)
    monkeypatch.setenv("DALTON_TRACKER_CALENDAR_AUTOMATION_ID", auto_id)
    monkeypatch.setenv("DALTON_GCAL_CALENDAR_ID", cal_id)
    monkeypatch.setenv("DALTON_GCAL_BACKEND", "legacy_gws")
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", bridge_tok)
    monkeypatch.setenv("DALTON_BACKEND_INTERNAL_URL", "http://test")
    monkeypatch.setenv("DALTON_BRIDGE_USAGE_FILE", str(tmp_path / "usage.json"))
    empty_env = tmp_path / "bridge.env"
    empty_env.write_text("", encoding="utf-8")
    monkeypatch.setenv("DALTON_BRIDGE_ENV_FILE", str(empty_env))

    bridge = rb.ResearchDataBridge(rb.BridgeConfig())

    # 1. Verify tools/list research inputSchema declares purge_ids (array[string])
    with (
        patch.object(bridge, "ensure_initialized", autospec=True, return_value={}),
        patch.object(
            bridge,
            "_run_stdio_rpc",
            autospec=True,
            return_value=[
                {
                    "result": {
                        "tools": [
                            {
                                "name": "research",
                                "description": "research",
                                "inputSchema": {"type": "object", "properties": {}},
                            }
                        ]
                    }
                }
            ],
        ),
    ):
        patched_tools = await bridge.get_filtered_tools()
    research_props = patched_tools[0]["inputSchema"]["properties"]
    assert research_props["purge_ids"]["type"] == "array"
    assert research_props["purge_ids"]["items"] == {"type": "string"}
    assert "calendar_id" not in research_props
    assert "purge_ids" in rb.ROUTE_CONTRACT_SPECS["gcal"]["accepted_params"]
    assert rb.ROUTE_CONTRACT_SPECS["gcal"]["required_params"]["reconcile_ack"] == ["purge_ids"]

    # 2. Wire real FastAPI tracker_calendar_router behind bridge._gcal_http
    app = FastAPI()
    app.include_router(tc_router.router)
    raw_tok = sign_caller_token(
        {
            "user": owner_id,
            "workspace": "ws-1",
            "thread": "t-1",
            "run_origin": "automation",
            "run_id": "r-1",
            "turn_origin_automation_id": auto_id,
            "automation_execution_id": "exec-1",
        },
        admin_token=bridge_tok,
    )
    assert raw_tok is not None

    now = datetime.now(UTC)
    reconnected_row = IntegrationRow(
        user_id=owner_id,
        provider="google",
        service="calendar",
        oauth_client_id="cid",
        provider_account_id="sub-1",
        provider_union_id=None,
        provider_email="owner@example.com",
        granted_scopes=f"{GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS}",
        status=IntegrationStatus.CONNECTED,
        auth_epoch=2,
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
    clear_spy = create_autospec(integrations_db.clear_pending_tracker_reconcile, return_value=1)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as asgi_client:
        bridge._gcal_http = asgi_client
        with (
            patch.object(tc_router, "require_capability", autospec=True, return_value=None),
            patch.object(tc_router, "authorize_tracker_calendar_execution", autospec=True, return_value={"ok": True}),
            patch.object(
                integrations_db,
                "list_pending_tracker_reconcile_ledgers",
                autospec=True,
                return_value=[
                    {"purge_id": purge_id_done, "tracker_calendar_id": cal_id, "local_purge_status": "completed"}
                ],
            ),
            patch.object(integrations_db, "get_connection", autospec=True, return_value=reconnected_row),
            patch.object(integrations_db, "clear_pending_tracker_reconcile", clear_spy),
        ):
            # 2a. End-to-end handle_tools_call for reconcile_status
            res_status = await bridge.handle_tools_call(
                10,
                {
                    "name": "research",
                    "arguments": {"route": "gcal", "operation": "reconcile_status"},
                },
                raw_caller_token=raw_tok,
            )
            status_body = json.loads(res_status["result"]["content"][0]["text"])
            assert status_body["ok"] is True
            s_data = status_body["data"]
            assert s_data["tracker_reconcile_needed"] is True
            assert s_data["pending_purge_ids"] == [purge_id_done]
            assert s_data["can_reconcile_and_ack"] is True
            # Calendar ID MUST be stripped before entering sandbox!
            assert "pending_calendar_ids" not in s_data
            assert "connected_calendar_id" not in s_data
            assert cal_id not in json.dumps(status_body)
            assert "[calendar]" not in json.dumps(status_body)

            # 2b. End-to-end handle_tools_call for reconcile_ack with purge_ids -> succeeds (no 409 '[calendar]'!)
            res_ack = await bridge.handle_tools_call(
                11,
                {
                    "name": "research",
                    "arguments": {
                        "route": "gcal",
                        "operation": "reconcile_ack",
                        "purge_ids": [purge_id_done],
                    },
                },
                raw_caller_token=raw_tok,
            )
            ack_body = json.loads(res_ack["result"]["content"][0]["text"])
            assert ack_body["ok"] is True
            assert ack_body["data"]["tracker_reconcile_cleared"] is True
            clear_spy.assert_awaited_once_with(owner_id, purge_ids=[purge_id_done])

            # 2c. Direct POST /reconcile-ack omitting purge_ids -> 400 purge_ids_required
            r_empty = await asgi_client.post(
                "/api/v1/dalton/mcp/tracker-calendar/reconcile-ack",
                json={},
                headers={
                    "X-Dalton-Bridge-Token": bridge_tok,
                    "X-Dalton-Caller-Scope": "per-request",
                    "X-Dalton-Caller-Token": raw_tok,
                },
            )
            assert r_empty.status_code == 400
            assert r_empty.json()["detail"]["code"] == "purge_ids_required"

        # 2d. Direct POST /reconcile-ack targeting still-running ledger -> 409 tracker_purge_still_running
        with (
            patch.object(tc_router, "require_capability", autospec=True, return_value=None),
            patch.object(tc_router, "authorize_tracker_calendar_execution", autospec=True, return_value={"ok": True}),
            patch.object(
                integrations_db,
                "list_pending_tracker_reconcile_ledgers",
                autospec=True,
                return_value=[
                    {"purge_id": purge_id_running, "tracker_calendar_id": cal_id, "local_purge_status": "running"}
                ],
            ),
            patch.object(integrations_db, "get_connection", autospec=True, return_value=reconnected_row),
        ):
            r_run = await asgi_client.post(
                "/api/v1/dalton/mcp/tracker-calendar/reconcile-ack",
                json={"purge_ids": [purge_id_running]},
                headers={
                    "X-Dalton-Bridge-Token": bridge_tok,
                    "X-Dalton-Caller-Scope": "per-request",
                    "X-Dalton-Caller-Token": raw_tok,
                },
            )
            assert r_run.status_code == 409
            assert r_run.json()["detail"]["code"] == "tracker_purge_still_running"


@pytest.mark.asyncio
async def test_r3_m4_watchlist_clear_shares_flock_and_never_writes_raw_calendar_id(
    tmp_path: Path,
) -> None:
    """Codex M4 & Carbon H1: clear_tracker_workspace_event_ids acquires watchlist.json.lock
    via aexecute (the same flock held by richard_earnings._save_watchlist), bumps
    watchlist_version, and strips any tracker_reconcile_calendar_id so raw calendar ID never
    enters the sandbox filesystem.
    """
    from src.dalton.integrations import tracker_calendar as tc

    ws_root = tmp_path / "ws_flock"
    (ws_root / "state" / "richard-earnings").mkdir(parents=True)
    wl_path = ws_root / "state" / "richard-earnings" / "watchlist.json"
    wl_path.write_text(
        json.dumps(
            {
                "watchlist_version": 4,
                "tracker_reconcile_calendar_id": "leaked-cal-id@group.calendar.google.com",
                "confirmed": [{"ticker": "NVDA", "calendar_event_id": "ev-nvda-1"}],
                "pending": [],
                "reported": [],
            }
        ),
        encoding="utf-8",
    )

    backend = create_autospec(SandboxBackend, instance=True)
    backend.normalize_path.side_effect = lambda p: p if p.startswith("/") else str(ws_root / p)
    backend.als.return_value = {"entries": [{"path": "watchlist.json"}]}
    backend.aglob.return_value = {"matches": []}

    executed_cmds: list[str] = []

    async def _aexec(cmd: str) -> SimpleNamespace:
        executed_cmds.append(cmd)
        proc = await asyncio.create_subprocess_shell(
            cmd,
            cwd=str(ws_root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out_b, err_b = await proc.communicate()
        return SimpleNamespace(
            exit_code=int(proc.returncode or 0),
            output=(out_b + err_b).decode("utf-8", errors="replace"),
        )

    backend.aexecute.side_effect = _aexec
    ok = await tc.clear_tracker_workspace_event_ids(
        backend=backend,
        mark_reconcile_needed=True,
        purge_id="purge-flock-1",
        calendar_id="secret-cal-999@group.calendar.google.com",
    )
    assert ok is True
    assert len(executed_cmds) == 1
    assert "watchlist.json.lock" in executed_cmds[0]
    assert (ws_root / "state" / "richard-earnings" / "watchlist.json.lock").exists()
    saved_text = wl_path.read_text(encoding="utf-8")
    assert "secret-cal-999" not in saved_text
    assert "leaked-cal-id" not in saved_text
    saved = json.loads(saved_text)
    assert saved["watchlist_version"] == 5
    assert saved["tracker_cleared_at_version"] == 5
    assert saved["confirmed"][0]["calendar_event_id"] is None
    assert saved["tracker_reconcile_needed"] is True
    assert "tracker_reconcile_calendar_id" not in saved


@pytest.mark.asyncio
async def test_r3_m3_carbon_l1_remote_delete_cutoff_and_post_commit_revoke_deferral(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex M3 & Carbon L1:
    1. delete_tracker_remote_managed_events(..., created_before=cutoff) deletes managed events
       created at/before disconnect time and preserves managed events created AFTER disconnect.
    2. run_local_purge commit SQL defers next_retry_at by 60 seconds for pending Google revokes
       when run_post_commit_tracker_remote is True so the background revoke loop cannot revoke
       the Google token mid-cleanup.
    """
    from src.dalton.integrations import tracker_calendar as tc

    cutoff = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)
    cal_id = "cal-cutoff-r3@group.calendar.google.com"
    snap = tc.TrackerPurgeSnapshot(
        user_id="u-cutoff",
        auth_epoch=1,
        calendar_id=cal_id,
        granted_scopes=f"{GOOGLE_SCOPE_CALENDAR_LIST_RO} {GOOGLE_SCOPE_CALENDAR_EVENTS}",
        has_write_scope=True,
        access_token="ya29.valid",
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        oauth_client_id="cid",
        provider_account_id="sub-1",
    )

    deleted_ids: list[str] = []
    g_client = create_autospec(GoogleCalendarMCPClient, instance=True)

    async def _mcp(*, access_token: str, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if tool_name == "list_events":
            return {
                "events": [
                    {
                        "id": "ev-before-disconnect",
                        "summary": "NVIDIA (NVDA) Earnings — Q4 [AMC]",
                        "description": f"old\n{tc.TRACKER_GCAL_MARKER}",
                        "created": "2026-11-28T11:59:59Z",
                    },
                    {
                        "id": "ev-after-disconnect",
                        "summary": "Apple (AAPL) Earnings — Q1 [AMC]",
                        "description": f"newly recreated\n{tc.TRACKER_GCAL_MARKER}",
                        "created": "2026-11-28T12:00:05Z",
                    },
                ]
            }
        if tool_name == "delete_event":
            deleted_ids.append(arguments["eventId"])
            return {"deleted": True}
        raise AssertionError(tool_name)

    g_client.call_mcp_tool.side_effect = _mcp
    ok = await tc.delete_tracker_remote_managed_events(
        snapshot=snap,
        google_client=g_client,
        created_before=cutoff,
    )
    assert ok is True
    assert deleted_ids == ["ev-before-disconnect"]

    # Part 2: Verify run_local_purge commit SQL defers pending Google revoke next_retry_at by 60s
    owner_id = "11111111-2222-3333-4444-555555555555"
    monkeypatch.setenv("DALTON_TRACKER_CALENDAR_OWNER_ID", owner_id)
    purge_id = str(uuid4())
    ledger = PurgeLedgerRow(
        purge_id=purge_id,
        user_id=owner_id,
        provider="google",
        service="calendar",
        oauth_client_id="cid",
        provider_account_id="sub-1",
        auth_epoch_upto=1,
        trigger_reason=TriggerReason.USER_DISCONNECT,
        local_purge_status=LocalPurgeStatus.RUNNING,
        purged_max_turn_by_thread={},
        tracker_reconcile_needed=True,
        tracker_calendar_id=cal_id,
        local_completed_at=None,
        remote_revoke_status=RemoteRevokeStatus.PENDING,
        retry_count=0,
        next_retry_at=cutoff,
        last_remote_error=None,
        remote_completed_at=None,
        disconnected_at=cutoff,
        completed_at=None,
        has_revoke_token=True,
    )

    executed_sql: list[tuple[str, Any]] = []

    class _Cur:
        async def __aenter__(self) -> _Cur:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def execute(self, sql: str, params: Any = None) -> None:
            executed_sql.append((" ".join(sql.split()), params))

        async def fetchone(self) -> dict[str, Any] | None:
            return {"local_purge_status": "running", "local_purge_attempt_gen": 1}

        async def fetchall(self) -> list[Any]:
            return []

    class _Conn:
        def cursor(self, **_kwargs: Any) -> _Cur:
            return _Cur()

        @asynccontextmanager
        async def transaction(self) -> Any:
            yield

    @asynccontextmanager
    async def _db(_conn: Any = None) -> Any:
        yield _Conn()

    async def _local_handler(_ledger: Any, *, snapshot: Any = None, expected_calendar_id: Any = None, include_remote: bool = True) -> bool:
        assert include_remote is False
        return True

    post_commit_spy = create_autospec(tc.run_tracker_remote_cleanup_post_commit, return_value=True)
    with (
        patch.object(purge_mod.db, "get_purge_ledger", autospec=True, return_value=ledger),
        patch.object(purge_mod.db, "delete_approvals_for_disconnect", autospec=True, return_value=0),
        patch.object(purge_mod, "_verify_purge_attempt_and_thread_blocked_tx", autospec=True, return_value=True),
        patch.object(purge_mod, "get_tracker_purge_handler", autospec=True, return_value=_local_handler),
        patch.object(purge_mod, "get_db_connection", _db),
        patch.object(tc, "run_tracker_remote_cleanup_post_commit", post_commit_spy),
    ):
        rep = await purge_mod.run_local_purge(
            purge_id,
            _lock_held=True,
            _claimed_attempt_gen=1,
            tracker_snapshot=snap,
            expected_tracker_calendar_id=cal_id,
        )
    assert rep.tracker_reconcile_needed is False
    post_commit_spy.assert_awaited_once()
    defer_updates = [
        (sql, params)
        for sql, params in executed_sql
        if "INTERVAL '60 seconds'" in sql and "UPDATE dalton_integration_purge_ledger" in sql
    ]
    # Both the ledger's own commit UPDATE and sibling Google pending-revoke deferral ran!
    assert len(defer_updates) == 2
    assert defer_updates[0][1]["defer_revoke"] is True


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


# ---------------------------------------------------------------------------
# R4 Regression Tests (Codex 3 High items)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r4_h1_digest_stage_outside_workspace_reap_and_both_crash_points(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R4 H1:
    1. Stage dir NEVER lives under sandbox-readable `/tmp` or inside `ws_root`
       (prefers `<sandbox.layout.internal>/.dalton-digest-stage/...`, else `/var/tmp/...`).
    2. For normal-size digests (inline payload), a stale Writer A arriving after purge
       writes ZERO bytes anywhere on disk before `flock` rejects it with `StaleDigestWriteError`.
    3. For huge (>64 KiB compressed) digests, staging lands strictly in the backend-only
       stage dir (outside `ws_root` and `/tmp`) and Writer B reaps stale `stage.*` files.
    4. Publish updates the formal `target` file FIRST and the version marker SECOND:
       - Crashing right AFTER the 1st `os.replace` (write) ALREADY leaves the new clean body
         in `target` (NO old dirty body readable).
       - Crashing right AFTER `os.unlink(target)` (remove) ALREADY leaves `target` deleted
         (NO old dirty body readable).
       - Once both complete, delayed stale writers are rejected with
         `StaleDigestWriteError(file_dirty=False)` without touching `target`.
    """
    import shlex
    import sys

    from ptc_agent.core.paths import SandboxLayout
    from src.dalton.conversations import render as render_mod

    ws_root = tmp_path / "ws_r4_h1"
    ws_root.mkdir(parents=True)

    # Verify default stage dir lives strictly under backend-controlled `var/dalton/digest-stage/`
    # and NEVER in `/tmp`, `_internal`, `/var/lib/dalton`, or `ws_root`.
    monkeypatch.delenv("DALTON_BACKEND_VAR_DIR", raising=False)
    default_stage_no_be = render_mod._digest_stage_dir(str(ws_root / "conversations/2026-11-28.md"))
    assert not default_stage_no_be.startswith("/tmp/")
    assert not default_stage_no_be.startswith(str(ws_root))
    assert "_internal" not in default_stage_no_be
    assert "/var/dalton/digest-stage/" in default_stage_no_be
    be_with_layout = SimpleNamespace(sandbox=SimpleNamespace(layout=SandboxLayout("/home/workspace")))
    default_stage_with_layout = render_mod._digest_stage_dir(
        "/home/workspace/ws1/conversations/2026-11-28.md", backend=be_with_layout, workspace_id="ws-1"
    )
    assert "/var/dalton/digest-stage/" in default_stage_with_layout
    assert "_internal" not in default_stage_with_layout

    stage_root = tmp_path / "backend_only_stage_root"
    stage_root.mkdir(parents=True)
    monkeypatch.setattr(render_mod, "_DIGEST_STAGE_ROOT", str(stage_root))

    def _norm(rel: str) -> str:
        return rel if rel.startswith("/") else str(ws_root / rel)

    async def _run_real_aexec(cmd: str) -> SimpleNamespace:
        proc = await asyncio.create_subprocess_shell(
            cmd,
            cwd=str(ws_root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out_b, err_b = await proc.communicate()
        return SimpleNamespace(
            exit_code=int(proc.returncode or 0),
            output=(out_b + err_b).decode("utf-8", errors="replace"),
        )

    async def _run_crashing_aexec(
        cmd: str,
        *,
        crash_after_nth_replace: int = 0,
        crash_after_target_unlink: bool = False,
    ) -> SimpleNamespace:
        """Execute the real sandbox publish/remove script in a subprocess, hard-killing via
        os._exit(99) immediately after the Nth os.replace() call or immediately after unlinking target.
        """
        argv = shlex.split(cmd)
        assert argv[0] == "python3" and argv[1] == "-c"
        orig_script = argv[2]
        wrapper_lines = ["import os"]
        if crash_after_nth_replace > 0:
            wrapper_lines.extend(
                [
                    "_orig_replace = os.replace",
                    f"_target_replace_dst = {argv[3]!r}",
                    f"_limit = {int(crash_after_nth_replace)}",
                    "_count = 0",
                    "def _faulty_replace(src, dst):",
                    "    global _count",
                    "    _orig_replace(src, dst)",
                    "    if dst == _target_replace_dst:",
                    "        _count += 1",
                    "        if _count == _limit:",
                    "            os._exit(99)",
                    "os.replace = _faulty_replace",
                ]
            )
        if crash_after_target_unlink:
            wrapper_lines.extend(
                [
                    "_orig_unlink = os.unlink",
                    f"_target_to_watch = {argv[3]!r}",
                    "def _faulty_unlink(p):",
                    "    _orig_unlink(p)",
                    "    if p == _target_to_watch:",
                    "        os._exit(99)",
                    "os.unlink = _faulty_unlink",
                ]
            )
        wrapper = "\n".join(wrapper_lines) + "\n" + orig_script
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            wrapper,
            *argv[3:],
            cwd=str(ws_root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out_b, err_b = await proc.communicate()
        return SimpleNamespace(
            exit_code=int(proc.returncode or 0),
            output=(out_b + err_b).decode("utf-8", errors="replace"),
        )

    def _make_guard(ver: int, gen: int) -> Any:
        guard = create_autospec(purge_mod._DigestWriteGuard, instance=True)
        guard.expected_version = ver
        guard.writer_gen = gen
        guard.verify_before_file_write.return_value = None

        @asynccontextmanager
        async def _tx(*, date_et: str = "") -> Any:
            yield object()

        guard.atomic_db_index_tx.side_effect = _tx
        return guard

    def _make_backend(*, aexec_fn: Any = None) -> Any:
        be = create_autospec(SandboxBackend, instance=True)
        be.normalize_path.side_effect = _norm
        be.aexecute.side_effect = aexec_fn or _run_real_aexec
        return be

    rel_path = "conversations/2026-11-28.md"
    target_path = _norm(rel_path)
    stage_dir = Path(render_mod._digest_stage_dir(target_path, workspace_id="ws-1"))
    upsert_spy = create_autospec(render_mod.bulk_upsert_files, return_value=None)
    del_spy = create_autospec(render_mod.delete_file_rows, return_value=None)

    def _all_text_under(root: Path) -> str:
        if not root.exists():
            return ""
        chunks: list[str] = []
        for f in root.rglob("*"):
            if f.is_file():
                chunks.append(f.read_text(encoding="utf-8", errors="replace"))
        return "\n".join(chunks)

    with (
        patch.object(render_mod, "bulk_upsert_files", upsert_spy),
        patch.object(render_mod, "delete_file_rows", del_spy),
    ):
        # 1. Writer B (2, 2) publishes clean v2 first; then delayed stale Writer A (1, 1)
        #    arrives AFTER purge -> backend fence rejects it BEFORE touching sandbox at all!
        await render_mod.write_conversation_file_to_backend(
            "ws-1",
            rel_path,
            "CLEAN_V2_BODY",
            backend=_make_backend(),
            write_guard=_make_guard(2, 2),
            date_et="2026-11-28",
        )
        assert (ws_root / rel_path).read_text(encoding="utf-8") == "CLEAN_V2_BODY"
        assert (stage_dir.stat().st_mode & 0o777) == 0o700
        assert (stage_dir / ".digest-gen").exists()

        stale_be = _make_backend()
        with pytest.raises(render_mod.StaleDigestWriteError) as exc_stale:
            await render_mod.write_conversation_file_to_backend(
                "ws-1",
                rel_path,
                "DIRTY_SECRET_SHOULD_NEVER_TOUCH_DISK",
                backend=stale_be,
                write_guard=_make_guard(1, 1),
                date_et="2026-11-28",
            )
        assert exc_stale.value.file_dirty is False
        assert stale_be.aexecute.call_count == 0
        assert "DIRTY_SECRET_SHOULD_NEVER_TOUCH_DISK" not in _all_text_under(ws_root)
        assert "DIRTY_SECRET_SHOULD_NEVER_TOUCH_DISK" not in _all_text_under(stage_dir)
        assert list(stage_dir.glob("stage.*")) == []

        # 2. Large-payload (> inline limit) staging lands strictly in backend-private stage_dir,
        #    and publish writes ONLY final bytes to a unique hidden temp file in parent + os.replace.
        monkeypatch.setattr(render_mod, "_INLINE_DIGEST_B64_LIMIT", 8)
        monkeypatch.setattr(render_mod, "_PUBLISH_CHUNK_RAW_LIMIT", 8)
        await render_mod.write_conversation_file_to_backend(
            "ws-1",
            rel_path,
            "LARGE_FINAL_BODY_V3_CONTENT",
            backend=_make_backend(),
            write_guard=_make_guard(3, 3),
            date_et="2026-11-28",
        )
        assert (ws_root / rel_path).read_text(encoding="utf-8") == "LARGE_FINAL_BODY_V3_CONTENT"
        assert [p.name for p in (ws_root / "conversations").iterdir()] == ["2026-11-28.md"]
        assert list(stage_dir.glob("stage.*")) == []
        monkeypatch.setattr(render_mod, "_INLINE_DIGEST_B64_LIMIT", 65536)
        monkeypatch.setattr(render_mod, "_PUBLISH_CHUNK_RAW_LIMIT", 36864)

        # 3a. Crash point A: backend killed after writing pending .digest-gen and before sandbox publish.
        #     - Stale writer (3, 3) arriving BEFORE retry is STILL rejected!
        #     - Retry of (4, 4) recovers and publishes cleanly.
        async def _fail_before_sandbox_publish(cmd: str) -> SimpleNamespace:
            raise RuntimeError("simulated backend crash before sandbox publish")

        with pytest.raises(RuntimeError, match="simulated backend crash before sandbox publish"):
            await render_mod.write_conversation_file_to_backend(
                "ws-1",
                rel_path,
                "CLEAN_V4_BODY",
                backend=_make_backend(aexec_fn=_fail_before_sandbox_publish),
                write_guard=_make_guard(4, 4),
                date_et="2026-11-28",
            )
        assert [p.name for p in (ws_root / "conversations").iterdir()] == ["2026-11-28.md"]
        assert (ws_root / rel_path).read_text(encoding="utf-8") == "LARGE_FINAL_BODY_V3_CONTENT"
        with pytest.raises(render_mod.StaleDigestWriteError) as exc_stale_a:
            await render_mod.write_conversation_file_to_backend(
                "ws-1",
                rel_path,
                "STALE_V3_DURING_PENDING_WRITE",
                backend=_make_backend(),
                write_guard=_make_guard(3, 3),
                date_et="2026-11-28",
            )
        assert exc_stale_a.value.file_dirty is False
        assert "STALE_V3_DURING_PENDING_WRITE" not in _all_text_under(ws_root)

        # 3b. Crash point B during write: killed right AFTER sandbox os.replace (formal target replaced)
        #     and BEFORE backend marks .digest-gen committed.
        #     - Target ALREADY holds CLEAN_V4_BODY -> ZERO old body readable!
        #     - Stale writer (3, 3) arriving IMMEDIATELY (before retry!) is rejected!
        async def _crash_after_target_replace(cmd: str) -> SimpleNamespace:
            return await _run_crashing_aexec(cmd, crash_after_nth_replace=1)

        with pytest.raises(RuntimeError, match="exit_code=99"):
            await render_mod.write_conversation_file_to_backend(
                "ws-1",
                rel_path,
                "CLEAN_V4_BODY",
                backend=_make_backend(aexec_fn=_crash_after_target_replace),
                write_guard=_make_guard(4, 4),
                date_et="2026-11-28",
            )
        assert (ws_root / rel_path).read_text(encoding="utf-8") == "CLEAN_V4_BODY"
        with pytest.raises(render_mod.StaleDigestWriteError) as exc_v3_pre_retry:
            await render_mod.write_conversation_file_to_backend(
                "ws-1",
                rel_path,
                "STALE_V3_OVERWRITE_BEFORE_RETRY",
                backend=_make_backend(),
                write_guard=_make_guard(3, 3),
                date_et="2026-11-28",
            )
        assert exc_v3_pre_retry.value.file_dirty is False
        assert (ws_root / rel_path).read_text(encoding="utf-8") == "CLEAN_V4_BODY"

        # Retry completes both target and committed gen_path.
        await render_mod.write_conversation_file_to_backend(
            "ws-1",
            rel_path,
            "CLEAN_V4_BODY",
            backend=_make_backend(),
            write_guard=_make_guard(4, 4),
            date_et="2026-11-28",
        )
        assert (ws_root / rel_path).read_text(encoding="utf-8") == "CLEAN_V4_BODY"

        # 4. Crash point during remove: killed right AFTER os.unlink(target) and BEFORE committed gen_path.
        #    - Target is ALREADY deleted -> ZERO old body readable!
        #    - Stale writer (4, 4) arriving IMMEDIATELY (before retry!) CANNOT resurrect target!
        async def _crash_after_unlink(cmd: str) -> SimpleNamespace:
            return await _run_crashing_aexec(cmd, crash_after_target_unlink=True)

        with pytest.raises(RuntimeError, match="exit_code=99"):
            await render_mod.remove_conversation_file_from_backend(
                "ws-1",
                rel_path,
                backend=_make_backend(aexec_fn=_crash_after_unlink),
                write_guard=_make_guard(5, 5),
                date_et="2026-11-28",
            )
        assert not (ws_root / rel_path).exists()
        with pytest.raises(render_mod.StaleDigestWriteError) as exc_v4_pre_retry:
            await render_mod.write_conversation_file_to_backend(
                "ws-1",
                rel_path,
                "STALE_RESURRECT_BEFORE_RETRY",
                backend=_make_backend(),
                write_guard=_make_guard(4, 4),
                date_et="2026-11-28",
            )
        assert exc_v4_pre_retry.value.file_dirty is False
        assert not (ws_root / rel_path).exists()

        # Retry completes remove & committed gen_path; stale writer (4, 4) still rejected!
        await render_mod.remove_conversation_file_from_backend(
            "ws-1",
            rel_path,
            backend=_make_backend(),
            write_guard=_make_guard(5, 5),
            date_et="2026-11-28",
        )
        with pytest.raises(render_mod.StaleDigestWriteError) as exc_v4:
            await render_mod.write_conversation_file_to_backend(
                "ws-1",
                rel_path,
                "STALE_RESURRECT_AFTER_REMOVE",
                backend=_make_backend(),
                write_guard=_make_guard(4, 4),
                date_et="2026-11-28",
            )
        assert exc_v4.value.file_dirty is False
        assert not (ws_root / rel_path).exists()
        assert list(stage_dir.glob("stage.*")) == []


@pytest.mark.asyncio
async def test_s2_r3_item1_digest_killed_during_copy_leaves_formal_file_intact(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S2 R3 Item 1 ('复制中被杀'): hard-killing the publish subprocess while writing final bytes
    to the hidden temp file MUST leave the existing formal digest file completely untouched
    (never empty/truncated/partial), keep stale older writers fenced, and clean up orphaned temp
    files on retry.
    """
    import shlex
    import sys

    from src.dalton.conversations import render as render_mod

    ws_root = tmp_path / "ws_kill_copy"
    ws_root.mkdir(parents=True)
    stage_root = tmp_path / "backend_stage_kill_copy"
    stage_root.mkdir(parents=True)
    monkeypatch.setattr(render_mod, "_DIGEST_STAGE_ROOT", str(stage_root))

    def _norm(rel: str) -> str:
        return rel if rel.startswith("/") else str(ws_root / rel)

    async def _run_real(cmd: str) -> SimpleNamespace:
        proc = await asyncio.create_subprocess_shell(
            cmd,
            cwd=str(ws_root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out_b, err_b = await proc.communicate()
        return SimpleNamespace(
            exit_code=int(proc.returncode or 0),
            output=(out_b + err_b).decode("utf-8", errors="replace"),
        )

    chunk_call_count = 0

    async def _kill_mid_chunk_copy(cmd: str) -> SimpleNamespace:
        nonlocal chunk_call_count
        chunk_call_count += 1
        argv = shlex.split(cmd)
        assert argv[0] == "python3" and argv[1] == "-c"
        if chunk_call_count == 2:
            # Simulate hard kill mid-copy while writing chunk 2 into the hidden temp file
            wrapper = (
                "import os\n"
                "_orig_fsync = os.fsync\n"
                "def _kill_on_fsync(fd):\n"
                "    os._exit(137)\n"
                "os.fsync = _kill_on_fsync\n"
                + argv[2]
            )
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-c",
                wrapper,
                *argv[3:],
                cwd=str(ws_root),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out_b, err_b = await proc.communicate()
            return SimpleNamespace(
                exit_code=int(proc.returncode or 0),
                output=(out_b + err_b).decode("utf-8", errors="replace"),
            )
        return await _run_real(cmd)

    def _make_guard(ver: int, gen: int) -> Any:
        guard = create_autospec(purge_mod._DigestWriteGuard, instance=True)
        guard.expected_version = ver
        guard.writer_gen = gen
        guard.verify_before_file_write.return_value = None

        @asynccontextmanager
        async def _tx(*, date_et: str = "") -> Any:
            yield object()

        guard.atomic_db_index_tx.side_effect = _tx
        return guard

    def _make_be(fn: Any = None) -> Any:
        be = create_autospec(SandboxBackend, instance=True)
        be.normalize_path.side_effect = _norm
        be.aexecute.side_effect = fn or _run_real
        return be

    rel_path = "conversations/2026-11-28.md"
    upsert_spy = create_autospec(render_mod.bulk_upsert_files, return_value=None)

    with patch.object(render_mod, "bulk_upsert_files", upsert_spy):
        await render_mod.write_conversation_file_to_backend(
            "ws-kill",
            rel_path,
            "FORMAL_V1_INTACT_CONTENT",
            backend=_make_be(),
            write_guard=_make_guard(1, 1),
            date_et="2026-11-28",
        )
        assert (ws_root / rel_path).read_text(encoding="utf-8") == "FORMAL_V1_INTACT_CONTENT"

        # Force multi-chunk publish and kill mid-copy on chunk 2
        monkeypatch.setattr(render_mod, "_INLINE_DIGEST_B64_LIMIT", 4)
        monkeypatch.setattr(render_mod, "_PUBLISH_CHUNK_RAW_LIMIT", 6)
        with pytest.raises(RuntimeError, match="exit_code=137"):
            await render_mod.write_conversation_file_to_backend(
                "ws-kill",
                rel_path,
                "NEW_V2_LONG_CONTENT_SHOULD_NOT_PARTIALLY_APPEAR",
                backend=_make_be(_kill_mid_chunk_copy),
                write_guard=_make_guard(2, 2),
                date_et="2026-11-28",
            )

        # Formal file MUST remain completely untouched (still full V1 content, never truncated/partial)
        assert (ws_root / rel_path).read_text(encoding="utf-8") == "FORMAL_V1_INTACT_CONTENT"
        # Retry of (2, 2) succeeds atomically and reaps orphaned hidden temp file
        await render_mod.write_conversation_file_to_backend(
            "ws-kill",
            rel_path,
            "NEW_V2_LONG_CONTENT_SHOULD_NOT_PARTIALLY_APPEAR",
            backend=_make_be(),
            write_guard=_make_guard(2, 2),
            date_et="2026-11-28",
        )
        assert (
            (ws_root / rel_path).read_text(encoding="utf-8")
            == "NEW_V2_LONG_CONTENT_SHOULD_NOT_PARTIALLY_APPEAR"
        )
        assert [p.name for p in (ws_root / "conversations").iterdir()] == ["2026-11-28.md"]


@pytest.mark.asyncio
async def test_s2_r3_item1_digest_exdev_aborts_without_truncating_formal_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S2 R3 Item 1 ('跨文件系统'): if os.replace raises EXDEV, publish MUST fail loudly,
    remove the hidden temp file, and leave the existing formal digest file completely untouched
    (NEVER truncate-and-copy).
    """
    import shlex
    import sys

    from src.dalton.conversations import render as render_mod

    ws_root = tmp_path / "ws_exdev"
    ws_root.mkdir(parents=True)
    stage_root = tmp_path / "backend_stage_exdev"
    stage_root.mkdir(parents=True)
    monkeypatch.setattr(render_mod, "_DIGEST_STAGE_ROOT", str(stage_root))

    def _norm(rel: str) -> str:
        return rel if rel.startswith("/") else str(ws_root / rel)

    async def _run_real(cmd: str) -> SimpleNamespace:
        proc = await asyncio.create_subprocess_shell(
            cmd,
            cwd=str(ws_root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out_b, err_b = await proc.communicate()
        return SimpleNamespace(
            exit_code=int(proc.returncode or 0),
            output=(out_b + err_b).decode("utf-8", errors="replace"),
        )

    async def _inject_exdev_on_replace(cmd: str) -> SimpleNamespace:
        argv = shlex.split(cmd)
        assert argv[0] == "python3" and argv[1] == "-c"
        wrapper = (
            "import errno, os\n"
            "def _exdev_replace(src, dst):\n"
            "    raise OSError(errno.EXDEV, 'Invalid cross-device link', src, None, dst)\n"
            "os.replace = _exdev_replace\n"
            + argv[2]
        )
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            wrapper,
            *argv[3:],
            cwd=str(ws_root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out_b, err_b = await proc.communicate()
        return SimpleNamespace(
            exit_code=int(proc.returncode or 0),
            output=(out_b + err_b).decode("utf-8", errors="replace"),
        )

    def _make_guard(ver: int, gen: int) -> Any:
        guard = create_autospec(purge_mod._DigestWriteGuard, instance=True)
        guard.expected_version = ver
        guard.writer_gen = gen
        guard.verify_before_file_write.return_value = None

        @asynccontextmanager
        async def _tx(*, date_et: str = "") -> Any:
            yield object()

        guard.atomic_db_index_tx.side_effect = _tx
        return guard

    def _make_be(fn: Any = None) -> Any:
        be = create_autospec(SandboxBackend, instance=True)
        be.normalize_path.side_effect = _norm
        be.aexecute.side_effect = fn or _run_real
        return be

    rel_path = "conversations/2026-11-28.md"
    upsert_spy = create_autospec(render_mod.bulk_upsert_files, return_value=None)

    with patch.object(render_mod, "bulk_upsert_files", upsert_spy):
        await render_mod.write_conversation_file_to_backend(
            "ws-exdev",
            rel_path,
            "EXISTING_FORMAL_V1_DO_NOT_TRUNCATE",
            backend=_make_be(),
            write_guard=_make_guard(1, 1),
            date_et="2026-11-28",
        )
        assert (ws_root / rel_path).read_text(encoding="utf-8") == "EXISTING_FORMAL_V1_DO_NOT_TRUNCATE"

        with pytest.raises(RuntimeError, match="Invalid cross-device link|Atomic digest publish failed"):
            await render_mod.write_conversation_file_to_backend(
                "ws-exdev",
                rel_path,
                "NEW_V2_MUST_FAIL_ON_EXDEV",
                backend=_make_be(_inject_exdev_on_replace),
                write_guard=_make_guard(2, 2),
                date_et="2026-11-28",
            )

        # Formal file MUST still hold exact V1 content untouched, and hidden temp file MUST be gone
        assert (ws_root / rel_path).read_text(encoding="utf-8") == "EXISTING_FORMAL_V1_DO_NOT_TRUNCATE"
        assert [p.name for p in (ws_root / "conversations").iterdir()] == ["2026-11-28.md"]


@pytest.mark.asyncio
async def test_s2_r4_item2_delayed_old_publish_and_remove_commands_cannot_overwrite_or_delete_newer_generation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S2 R4 Item 2: When an older sandbox publish or remove command stalls (e.g. Docker exec
    timeout or backend crash) and only resumes AFTER a newer generation has already finished,
    the sandbox-side version check at the actual ``os.replace`` / ``os.unlink`` step MUST
    reject the stale command (exit 42 / ``StaleDigestWriteError``) without overwriting or
    deleting the newer generation's formal file.
    """
    import shlex
    import sys

    from src.dalton.conversations import render as render_mod

    ws_root = tmp_path / "ws_late_cmd"
    ws_root.mkdir(parents=True)
    stage_root = tmp_path / "backend_stage_late_cmd"
    stage_root.mkdir(parents=True)
    monkeypatch.setattr(render_mod, "_DIGEST_STAGE_ROOT", str(stage_root))

    def _norm(rel: str) -> str:
        return rel if rel.startswith("/") else str(ws_root / rel)

    async def _run_real(cmd: str) -> SimpleNamespace:
        proc = await asyncio.create_subprocess_shell(
            cmd,
            cwd=str(ws_root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out_b, err_b = await proc.communicate()
        return SimpleNamespace(
            exit_code=int(proc.returncode or 0),
            output=(out_b + err_b).decode("utf-8", errors="replace"),
        )

    captured_cmds: list[str] = []

    async def _capture_and_timeout(cmd: str) -> SimpleNamespace:
        captured_cmds.append(cmd)
        # Simulate Docker exec timing out on backend while command is still pending in sandbox
        return SimpleNamespace(exit_code=-1, output="timeout")

    def _make_guard(ver: int, gen: int) -> Any:
        guard = create_autospec(purge_mod._DigestWriteGuard, instance=True)
        guard.expected_version = ver
        guard.writer_gen = gen
        guard.verify_before_file_write.return_value = None

        @asynccontextmanager
        async def _tx(*, date_et: str = "") -> Any:
            yield object()

        guard.atomic_db_index_tx.side_effect = _tx
        return guard

    def _make_be(fn: Any = None) -> Any:
        be = create_autospec(SandboxBackend, instance=True)
        be.normalize_path.side_effect = _norm
        be.aexecute.side_effect = fn or _run_real
        return be

    rel_path = "conversations/2026-11-28.md"
    upsert_spy = create_autospec(render_mod.bulk_upsert_files, return_value=None)
    del_spy = create_autospec(render_mod.delete_file_rows, return_value=None)

    with (
        patch.object(render_mod, "bulk_upsert_files", upsert_spy),
        patch.object(render_mod, "delete_file_rows", del_spy),
    ):
        # 1. Old write (1, 1) is dispatched to sandbox, backend times out BEFORE it completes
        with pytest.raises(RuntimeError, match="exit_code=-1"):
            await render_mod.write_conversation_file_to_backend(
                "ws-late",
                rel_path,
                "OLD_V1_STALLED_BODY",
                backend=_make_be(_capture_and_timeout),
                write_guard=_make_guard(1, 1),
                date_et="2026-11-28",
            )
        assert len(captured_cmds) == 1
        old_write_cmd = captured_cmds.pop()

        # 2. Newer write (2, 2) runs and completes FIRST
        await render_mod.write_conversation_file_to_backend(
            "ws-late",
            rel_path,
            "NEWER_V2_FORMAL_BODY",
            backend=_make_be(),
            write_guard=_make_guard(2, 2),
            date_et="2026-11-28",
        )
        assert (ws_root / rel_path).read_text(encoding="utf-8") == "NEWER_V2_FORMAL_BODY"

        # 3. Now the stalled old write (1, 1) command finally continues in the sandbox!
        #    Even with a real subprocess executing the exact old command, the target-side
        #    version fence MUST reject it (exit 42, DIGEST_STALE_VERSION) and leave V2 untouched!
        late_write_res = await _run_real(old_write_cmd)
        assert late_write_res.exit_code == render_mod._SANDBOX_FENCE_EXIT_STALE
        assert "DIGEST_STALE_VERSION" in late_write_res.output
        assert (ws_root / rel_path).read_text(encoding="utf-8") == "NEWER_V2_FORMAL_BODY"
        assert [p.name for p in (ws_root / "conversations").iterdir()] == ["2026-11-28.md"]

        # 4. Old remove (3, 3) is dispatched and stalls; newer write (4, 4) completes FIRST;
        #    when old remove (3, 3) resumes, it MUST NOT delete V4's formal file!
        with pytest.raises(RuntimeError, match="exit_code=-1"):
            await render_mod.remove_conversation_file_from_backend(
                "ws-late",
                rel_path,
                backend=_make_be(_capture_and_timeout),
                write_guard=_make_guard(3, 3),
                date_et="2026-11-28",
            )
        old_remove_cmd = captured_cmds.pop()

        await render_mod.write_conversation_file_to_backend(
            "ws-late",
            rel_path,
            "NEWER_V4_AFTER_REMOVE",
            backend=_make_be(),
            write_guard=_make_guard(4, 4),
            date_et="2026-11-28",
        )
        assert (ws_root / rel_path).read_text(encoding="utf-8") == "NEWER_V4_AFTER_REMOVE"

        late_remove_res = await _run_real(old_remove_cmd)
        assert late_remove_res.exit_code == render_mod._SANDBOX_FENCE_EXIT_STALE
        assert "DIGEST_STALE_VERSION" in late_remove_res.output
        assert (ws_root / rel_path).read_text(encoding="utf-8") == "NEWER_V4_AFTER_REMOVE"

        # 5. True concurrent stall right AFTER writing tmp file and right BEFORE flock/replace:
        #    old write (5, 5) writes its hidden tmp file and pauses; newer remove (6, 6) finishes;
        #    old write (5, 5) resumes and MUST abort without resurrecting target and unlink its own tmp!
        gate_ready = tmp_path / "old_ready"
        gate_go = tmp_path / "old_go"
        with pytest.raises(RuntimeError, match="exit_code=-1"):
            await render_mod.write_conversation_file_to_backend(
                "ws-late",
                rel_path,
                "OLD_V5_PAUSED_BEFORE_FLOCK",
                backend=_make_be(_capture_and_timeout),
                write_guard=_make_guard(5, 5),
                date_et="2026-11-28",
            )
        old_v5_cmd = captured_cmds.pop()
        argv_v5 = shlex.split(old_v5_cmd)
        assert argv_v5[0] == "python3" and argv_v5[1] == "-c"
        # Pause right before fcntl.flock inside the live sandbox subprocess
        pause_wrapper = (
            "import fcntl, pathlib, time\n"
            "_orig_flock = fcntl.flock\n"
            f"_ready = pathlib.Path({str(gate_ready)!r})\n"
            f"_go = pathlib.Path({str(gate_go)!r})\n"
            "_paused_once = False\n"
            "def _gated_flock(fd, op):\n"
            "    global _paused_once\n"
            "    if not _paused_once:\n"
            "        _paused_once = True\n"
            "        _ready.write_text('1')\n"
            "        while not _go.exists():\n"
            "            time.sleep(0.01)\n"
            "    return _orig_flock(fd, op)\n"
            "fcntl.flock = _gated_flock\n"
            + argv_v5[2]
        )
        old_proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            pause_wrapper,
            *argv_v5[3:],
            cwd=str(ws_root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        # Wait until old V5 subprocess has written its tmp file and paused before flock
        for _ in range(200):
            if gate_ready.exists():
                break
            await asyncio.sleep(0.01)
        assert gate_ready.exists()

        # Newer remove (6, 6) finishes completely while V5 is paused in sandbox
        await render_mod.remove_conversation_file_from_backend(
            "ws-late",
            rel_path,
            backend=_make_be(),
            write_guard=_make_guard(6, 6),
            date_et="2026-11-28",
        )
        assert not (ws_root / rel_path).exists()

        # Release paused V5 subprocess -> MUST exit 42, NOT resurrect file, and leave conversations/ empty!
        gate_go.write_text("1")
        out_v5, err_v5 = await old_proc.communicate()
        assert old_proc.returncode == render_mod._SANDBOX_FENCE_EXIT_STALE
        assert "DIGEST_STALE_VERSION" in (out_v5 + err_v5).decode("utf-8", errors="replace")
        assert not (ws_root / rel_path).exists()
        assert list((ws_root / "conversations").iterdir()) == []


@pytest.mark.asyncio
async def test_s2_r5_item3c_sandbox_intent_fence_survives_crash_after_file_mutation_before_ver_commit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S2 R5 Item 3c: When a newer sandbox publish or remove mutates the formal file
    (``os.replace`` / ``os.unlink``) and is killed BEFORE ``ver.json`` is written, the
    persisted ``intent.json`` written under the same flock BEFORE file mutation MUST block
    any late older sandbox command (exit 42 / ``DIGEST_STALE_VERSION``) from overwriting the
    new file or resurrecting the deleted file.
    """
    import hashlib
    import json
    import os
    import shlex
    import sys
    import tempfile

    from src.dalton.conversations import render as render_mod

    ws_root = tmp_path / "ws_intent_crash"
    ws_root.mkdir(parents=True)
    stage_root = tmp_path / "backend_stage_intent_crash"
    stage_root.mkdir(parents=True)
    monkeypatch.setattr(render_mod, "_DIGEST_STAGE_ROOT", str(stage_root))

    def _norm(rel: str) -> str:
        return rel if rel.startswith("/") else str(ws_root / rel)

    async def _run_real(cmd: str) -> SimpleNamespace:
        proc = await asyncio.create_subprocess_shell(
            cmd,
            cwd=str(ws_root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out_b, err_b = await proc.communicate()
        return SimpleNamespace(
            exit_code=int(proc.returncode or 0),
            output=(out_b + err_b).decode("utf-8", errors="replace"),
        )

    captured_cmds: list[str] = []

    async def _capture_and_timeout(cmd: str) -> SimpleNamespace:
        captured_cmds.append(cmd)
        return SimpleNamespace(exit_code=-1, output="timeout")

    async def _crash_right_after_target_replace(cmd: str) -> SimpleNamespace:
        argv = shlex.split(cmd)
        target_arg = argv[3]
        wrapper = (
            "import os\n"
            "_orig_replace = os.replace\n"
            f"_watch_dst = {target_arg!r}\n"
            "def _faulty_replace(src, dst):\n"
            "    _orig_replace(src, dst)\n"
            "    if dst == _watch_dst:\n"
            "        os._exit(99)\n"
            "os.replace = _faulty_replace\n"
            + argv[2]
        )
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            wrapper,
            *argv[3:],
            cwd=str(ws_root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out_b, err_b = await proc.communicate()
        return SimpleNamespace(
            exit_code=int(proc.returncode or 0),
            output=(out_b + err_b).decode("utf-8", errors="replace"),
        )

    async def _crash_right_after_target_unlink(cmd: str) -> SimpleNamespace:
        argv = shlex.split(cmd)
        target_arg = argv[3]
        wrapper = (
            "import os\n"
            "_orig_unlink = os.unlink\n"
            f"_watch_target = {target_arg!r}\n"
            "def _faulty_unlink(p):\n"
            "    _orig_unlink(p)\n"
            "    if p == _watch_target:\n"
            "        os._exit(99)\n"
            "os.unlink = _faulty_unlink\n"
            + argv[2]
        )
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            wrapper,
            *argv[3:],
            cwd=str(ws_root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out_b, err_b = await proc.communicate()
        return SimpleNamespace(
            exit_code=int(proc.returncode or 0),
            output=(out_b + err_b).decode("utf-8", errors="replace"),
        )

    def _make_guard(ver: int, gen: int) -> Any:
        guard = create_autospec(purge_mod._DigestWriteGuard, instance=True)
        guard.expected_version = ver
        guard.writer_gen = gen
        guard.verify_before_file_write.return_value = None

        @asynccontextmanager
        async def _tx(*, date_et: str = "") -> Any:
            yield object()

        guard.atomic_db_index_tx.side_effect = _tx
        return guard

    def _make_be(fn: Any = None) -> Any:
        be = create_autospec(SandboxBackend, instance=True)
        be.normalize_path.side_effect = _norm
        be.aexecute.side_effect = fn or _run_real
        return be

    rel_path = "conversations/2026-11-28.md"
    target_abs = _norm(rel_path)
    uid = os.getuid() if hasattr(os, "getuid") else 0
    fence_key = hashlib.sha256(os.path.abspath(target_abs).encode("utf-8")).hexdigest()[:24]
    fence_dir = Path(tempfile.gettempdir()) / f".dalton-digest-fence-{uid}" / fence_key

    upsert_spy = create_autospec(render_mod.bulk_upsert_files, return_value=None)
    del_spy = create_autospec(render_mod.delete_file_rows, return_value=None)

    with (
        patch.object(render_mod, "bulk_upsert_files", upsert_spy),
        patch.object(render_mod, "delete_file_rows", del_spy),
    ):
        # 1. Baseline v1 completes so ver.json holds (1, 1)
        await render_mod.write_conversation_file_to_backend(
            "ws-intent",
            rel_path,
            "V1_BASELINE",
            backend=_make_be(),
            write_guard=_make_guard(1, 1),
            date_et="2026-11-28",
        )
        assert (ws_root / rel_path).read_text(encoding="utf-8") == "V1_BASELINE"

        # 2. Capture a stalled v1 publish command (1, 1) and a stalled v1 remove command (1, 1)
        with pytest.raises(RuntimeError, match="exit_code=-1"):
            await render_mod.write_conversation_file_to_backend(
                "ws-intent",
                rel_path,
                "STALE_V1_OVERWRITE",
                backend=_make_be(_capture_and_timeout),
                write_guard=_make_guard(1, 1),
                date_et="2026-11-28",
            )
        stale_v1_publish_cmd = captured_cmds.pop()

        with pytest.raises(RuntimeError, match="exit_code=-1"):
            await render_mod.remove_conversation_file_from_backend(
                "ws-intent",
                rel_path,
                backend=_make_be(_capture_and_timeout),
                write_guard=_make_guard(1, 1),
                date_et="2026-11-28",
            )
        stale_v1_remove_cmd = captured_cmds.pop()

        # 3. Gen 2 publish mutates formal target to V2_NEW_BODY and crashes BEFORE ver.json updates!
        with pytest.raises(RuntimeError, match="exit_code=99"):
            await render_mod.write_conversation_file_to_backend(
                "ws-intent",
                rel_path,
                "V2_NEW_BODY",
                backend=_make_be(_crash_right_after_target_replace),
                write_guard=_make_guard(2, 2),
                date_et="2026-11-28",
            )
        assert (ws_root / rel_path).read_text(encoding="utf-8") == "V2_NEW_BODY"
        # ver.json is STILL at (1, 1), while intent.json persisted (2, 2, 'publish')!
        assert json.loads((fence_dir / "ver.json").read_text(encoding="utf-8"))["ver"] == 1
        intent_doc = json.loads((fence_dir / "intent.json").read_text(encoding="utf-8"))
        assert intent_doc["ver"] == 2 and intent_doc["gen"] == 2 and intent_doc["op"] == "publish"

        # 4. Late stalled v1 publish AND v1 remove arrive BEFORE any v2 retry -> BOTH must exit 42!
        res_pub = await _run_real(stale_v1_publish_cmd)
        assert res_pub.exit_code == render_mod._SANDBOX_FENCE_EXIT_STALE
        assert "DIGEST_STALE_VERSION" in res_pub.output
        assert (ws_root / rel_path).read_text(encoding="utf-8") == "V2_NEW_BODY"

        res_rem = await _run_real(stale_v1_remove_cmd)
        assert res_rem.exit_code == render_mod._SANDBOX_FENCE_EXIT_STALE
        assert "DIGEST_STALE_VERSION" in res_rem.output
        assert (ws_root / rel_path).read_text(encoding="utf-8") == "V2_NEW_BODY"

        # 5. Capture stalled v2 publish, then Gen 3 remove unlinks target and crashes BEFORE ver.json updates!
        with pytest.raises(RuntimeError, match="exit_code=-1"):
            await render_mod.write_conversation_file_to_backend(
                "ws-intent",
                rel_path,
                "STALE_V2_RESURRECT",
                backend=_make_be(_capture_and_timeout),
                write_guard=_make_guard(2, 2),
                date_et="2026-11-28",
            )
        stale_v2_publish_cmd = captured_cmds.pop()

        with pytest.raises(RuntimeError, match="exit_code=99"):
            await render_mod.remove_conversation_file_from_backend(
                "ws-intent",
                rel_path,
                backend=_make_be(_crash_right_after_target_unlink),
                write_guard=_make_guard(3, 3),
                date_et="2026-11-28",
            )
        assert not (ws_root / rel_path).exists()
        assert json.loads((fence_dir / "ver.json").read_text(encoding="utf-8"))["ver"] == 1
        intent_rem = json.loads((fence_dir / "intent.json").read_text(encoding="utf-8"))
        assert intent_rem["ver"] == 3 and intent_rem["gen"] == 3 and intent_rem["op"] == "remove"

        # 6. Late stalled v2 publish arrives BEFORE v3 retry -> MUST exit 42 and NOT resurrect target!
        res_resurrect = await _run_real(stale_v2_publish_cmd)
        assert res_resurrect.exit_code == render_mod._SANDBOX_FENCE_EXIT_STALE
        assert "DIGEST_STALE_VERSION" in res_resurrect.output
        assert not (ws_root / rel_path).exists()


@pytest.mark.asyncio
async def test_r4_h2_drill_seed_respects_uq_responses_in_progress_slot_and_lifecycle_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R3 H2: _seed_and_verify_drill_fixtures must insert & complete each turn's
    conversation_responses row sequentially so uq_responses_in_progress_slot (at most one
    in_progress row per thread) and trg_responses_lifecycle_guard (born in_progress, terminal
    immutable) are NEVER violated under real PostgreSQL migrations 017 + 018.
    """
    from scripts.dalton.ops import gws_migration_probe as probe
    from src.dalton.integrations import tracker_calendar as tc

    owner_id = "99999999-8888-7777-6666-555555555555"
    auto_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    test_cal = "test-cal-slot@group.calendar.google.com"
    prod_cal = "prod-cal-slot@group.calendar.google.com"
    monkeypatch.setenv("DALTON_TRACKER_CALENDAR_AUTOMATION_ID", auto_id)
    monkeypatch.setenv("DALTON_PROD_GCAL_CALENDAR_ID", prod_cal)
    monkeypatch.setenv("DALTON_DRILL_ALLOWED_TEST_CALENDAR_IDS", test_cal)

    # Strict in-memory PostgreSQL constraint verifier reproducing migrations 001/017/018/115/d020/d064
    responses_tbl: dict[str, dict[str, Any]] = {}
    search_turns_tbl: list[dict[str, Any]] = []
    max_concurrent_in_progress = 0
    response_transitions: list[tuple[str, int, str]] = []

    class _StrictPgCur:
        def __init__(self) -> None:
            self._one: dict[str, Any] | None = None

        async def __aenter__(self) -> _StrictPgCur:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def execute(self, sql: str, params: Any = None) -> None:
            nonlocal max_concurrent_in_progress
            norm = " ".join(sql.split())
            if "FROM workspaces" in norm:
                self._one = {"wid": "11111111-1111-1111-1111-111111111111"}
            elif "MAX(thread_index)" in norm:
                self._one = {"next_idx": 3}
            elif norm.startswith("INSERT INTO conversation_responses"):
                assert "VALUES (%s::uuid, %s::uuid, %s, 1, 'in_progress'" in norm, (
                    f"Expected single-row in_progress insert, got: {norm}"
                )
                resp_id, tid, turn_idx, req_key, meta = params
                # Enforce uq_responses_in_progress_slot (migration 017:85)
                in_prog_for_thread = [
                    r
                    for r in responses_tbl.values()
                    if r["thread_id"] == tid and r["status"] == "in_progress"
                ]
                if in_prog_for_thread:
                    raise AssertionError(
                        f"uq_responses_in_progress_slot violated for thread {tid}: "
                        f"existing in_progress={in_prog_for_thread}"
                    )
                # Enforce uq_responses_thread_turn_attempt & uq_responses_request_key
                for r in responses_tbl.values():
                    assert not (r["thread_id"] == tid and r["turn_index"] == turn_idx and r["attempt_no"] == 1)
                    assert r["request_key"] != req_key
                responses_tbl[resp_id] = {
                    "thread_id": tid,
                    "turn_index": int(turn_idx),
                    "attempt_no": 1,
                    "status": "in_progress",
                    "request_key": req_key,
                    "metadata": meta,
                }
                response_transitions.append(("insert", int(turn_idx), "in_progress"))
                cur_in_prog = sum(
                    1 for r in responses_tbl.values()
                    if r["thread_id"] == tid and r["status"] == "in_progress"
                )
                max_concurrent_in_progress = max(max_concurrent_in_progress, cur_in_prog)
                self._one = None
            elif norm.startswith("UPDATE conversation_responses SET status = 'completed'"):
                (resp_id,) = params
                row = responses_tbl[resp_id]
                # Enforce trg_responses_lifecycle_guard (migration 018:52)
                assert row["status"] == "in_progress", f"Terminal status immutable: {row['status']}"
                row["status"] = "completed"
                response_transitions.append(("update", row["turn_index"], "completed"))
                self._one = None
            elif norm.startswith("INSERT INTO thread_search_turns"):
                tid, resp_id, user_txt, ans_txt = params
                assert resp_id in responses_tbl, "FK conversation_response_id missing"
                assert responses_tbl[resp_id]["status"] == "completed"
                search_turns_tbl.append(
                    {"thread_id": tid, "response_id": resp_id, "user_text": user_txt, "answer_text": ans_txt}
                )
                self._one = None
            elif "AS leaked_count" in norm:
                self._one = {"leaked_count": 0}
            elif "AS unpurged" in norm:
                self._one = {"unpurged": 0}
            else:
                self._one = None

        async def fetchone(self) -> dict[str, Any] | None:
            return self._one

        async def fetchall(self) -> list[dict[str, Any]]:
            return []

    class _StrictPgConn:
        def cursor(self, **_kwargs: Any) -> _StrictPgCur:
            return _StrictPgCur()

        @asynccontextmanager
        async def transaction(self) -> Any:
            yield

    @asynccontextmanager
    async def _strict_db(_conn: Any = None) -> Any:
        yield _StrictPgConn()

    written_ws: dict[str, str] = {}
    ws_be = create_autospec(SandboxBackend, instance=True)

    async def _aread(rel: str) -> str | None:
        return written_ws.get(rel)

    async def _awrite(rel: str, txt: str) -> bool:
        written_ws[rel] = txt
        return True

    ws_be.aread_text.side_effect = _aread
    ws_be.awrite_text.side_effect = _awrite

    create_n = 0

    async def _mcp_ok(*, access_token: str, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        nonlocal create_n
        if tool_name == "create_event":
            create_n += 1
            return {
                "event": {
                    "id": f"ev-slot-{create_n}",
                    "summary": arguments["summary"],
                    "description": arguments["description"],
                }
            }
        if tool_name == "list_events":
            return {"events": [{"id": "ev-slot-1"}, {"id": "ev-slot-2"}]}
        raise AssertionError(tool_name)

    g_client = create_autospec(GoogleCalendarMCPClient, instance=True)
    g_client.call_mcp_tool.side_effect = _mcp_ok

    async def _resolve_ws(_ws_id: str) -> Any:
        return ws_be

    with (
        patch.object(integrations_db, "get_connection", autospec=True, return_value=SimpleNamespace(access_token="tok-slot")),
        patch.object(integrations_db, "record_touch", autospec=True, return_value=None),
        patch.object(tc, "_resolve_tracker_workspace_id", autospec=True, return_value="ws-slot"),
        patch("src.server.database.pool.get_db_connection", _strict_db),
    ):
        ok, fixtures = await probe._seed_and_verify_drill_fixtures(
            owner_id=owner_id,
            conn_row=SimpleNamespace(access_token="tok-slot", auth_epoch=1, provider_account_id="sub-1"),
            effective_calendar_id=test_cal,
            allowed_test_calendar_ids=[test_cal],
            google_client=g_client,
            workspace_backend_resolver=_resolve_ws,
        )

    assert ok is True, fixtures
    assert max_concurrent_in_progress == 1
    assert response_transitions == [
        ("insert", 0, "in_progress"),
        ("update", 0, "completed"),
        ("insert", 1, "in_progress"),
        ("update", 1, "completed"),
    ]
    assert len(responses_tbl) == 2
    assert all(r["status"] == "completed" for r in responses_tbl.values())
    assert len(search_turns_tbl) == 1


@pytest.mark.asyncio
async def test_r4_h3_legacy_gws_delete_race_during_events_get_and_inflight_drain_on_disconnect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R3 H3:
    Case A: Weekly scan passes pre-read check and waits on `gws calendar events get`.
            Owner registers disconnect while `events get` is in-flight.
            When `events get` returns, `_gcal_delete` requests a coordinated delete lease
            from the backend router, which atomically rejects it -> `gws events delete`
            is NEVER executed.
    Case B: Weekly scan already acquired an active delete lease and is executing
            `gws calendar events delete` when disconnect registration revokes the lease
            and calls bridge `/internal/tracker-calendar/legacy-gws-fence` -> bridge
            cancels the in-flight delete task, releases the lease, and returns
            `tracker_reconcile_owner_disconnected`; drain confirms 0 remaining leases.
    Case C: Disconnect fence arrives with `revoked_lease_ids` BEFORE `_gcal_delete`
            spawns `gws calendar events delete` -> aborts pre-spawn without invoking gws delete.
    """
    from fastapi import FastAPI
    from scripts.dalton import researchdata_bridge as rb
    from src.dalton.app import tracker_calendar_router as tc_router
    from src.dalton.sandbox_caller_identity import sign_caller_token
    from src.dalton.services import user_integrations_lifecycle as lc

    owner_id = "11111111-2222-3333-4444-555555555555"
    cal_id = "prod-cal-r4-h3@group.calendar.google.com"
    bridge_tok = "bridge-admin-r4-h3-secret"
    monkeypatch.setenv("DALTON_ENABLED", "1")
    monkeypatch.setenv("DALTON_TRACKER_CALENDAR_OWNER_ID", owner_id)
    monkeypatch.setenv("DALTON_TRACKER_CALENDAR_AUTOMATION_ID", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
    monkeypatch.setenv("DALTON_GCAL_BACKEND", "legacy_gws")
    monkeypatch.setenv("DALTON_GCAL_CALENDAR_ID", cal_id)
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", bridge_tok)
    monkeypatch.setenv("DALTON_BRIDGE_URL", "http://bridge.local")
    monkeypatch.setenv("DALTON_BACKEND_INTERNAL_URL", "http://backend.local")
    monkeypatch.setenv("DALTON_BRIDGE_USAGE_FILE", str(tmp_path / "usage.json"))
    empty_env = tmp_path / "bridge.env"
    empty_env.write_text("", encoding="utf-8")
    monkeypatch.setenv("DALTON_BRIDGE_ENV_FILE", str(empty_env))

    fake_gws = tmp_path / "gws"
    fake_gws.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_gws.chmod(0o755)

    cfg = rb.BridgeConfig()
    cfg.gws_bin = fake_gws
    cfg.admin_token = bridge_tok
    cfg.backend_internal_url = "http://backend.local"
    bridge = rb.ResearchDataBridge(cfg)

    caller_tok = sign_caller_token(
        {
            "user": owner_id,
            "workspace": "ws-1",
            "thread": "t-1",
            "run_origin": "automation",
            "run_id": "r-1",
            "turn_origin_automation_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            "automation_execution_id": "exec-1",
        },
        admin_token=bridge_tok,
    )
    assert caller_tok is not None

    # Shared coordinated state between backend router and disconnect registration
    coord_state: dict[str, Any] = {
        "disconnected": False,
        "leases": {},  # lease_id -> {calendar_id, status}
    }

    async def _sim_pending_ledgers(_uid: str, **_kw: Any) -> list[dict[str, Any]]:
        if not coord_state["disconnected"]:
            return []
        return [{"purge_id": "p-r4-1", "tracker_calendar_id": cal_id, "local_purge_status": "running"}]

    async def _sim_acquire_lease(
        *, owner_user_id: str, calendar_id: str, event_id: str, ttl_seconds: float = 35.0, conn: Any = None
    ) -> dict[str, Any]:
        if coord_state["disconnected"]:
            return {"allowed": False, "code": "tracker_reconcile_owner_disconnected", "lease_id": None}
        lid = str(uuid4())
        exp_iso = (datetime.now(UTC) + timedelta(seconds=float(ttl_seconds or 35.0))).isoformat()
        coord_state["leases"][lid] = {
            "calendar_id": calendar_id,
            "event_id": event_id,
            "status": "active",
            "expires_at": exp_iso,
        }
        return {"allowed": True, "code": "ok", "lease_id": lid, "expires_at": exp_iso}

    async def _sim_start_lease(
        *, lease_id: str, owner_user_id: str, calendar_id: str, conn: Any = None
    ) -> dict[str, Any]:
        row = coord_state["leases"].get(lease_id)
        if coord_state["disconnected"] or row is None or row["status"] != "active":
            return {"allowed": False, "code": "tracker_reconcile_owner_disconnected", "lease_id": None}
        row["status"] = "executing"
        row["started_at"] = datetime.now(UTC).isoformat()
        return {
            "allowed": True,
            "code": "ok",
            "lease_id": lease_id,
            "expires_at": row.get("expires_at"),
            "started_at": row["started_at"],
        }

    async def _sim_release_lease(*, lease_id: str, owner_user_id: str, conn: Any = None) -> bool:
        row = coord_state["leases"].get(lease_id)
        if row is not None and row["status"] in ("active", "executing", "revoked"):
            row["status"] = "released"
            return True
        return False

    async def _sim_count_inflight(
        *, owner_user_id: str, calendar_id: str | None = None, lease_ids: Any = None, conn: Any = None
    ) -> int:
        ids = set(lease_ids or [])
        return sum(
            1
            for lid, row in coord_state["leases"].items()
            if row["status"] in ("active", "executing", "revoked") and (not ids or lid in ids)
        )

    app = FastAPI()
    app.include_router(tc_router.router)

    tracker_event_bytes = json.dumps(
        {
            "id": "evt-race-1",
            "summary": "Nvidia (NVDA) Earnings — Q3 [AMC]",
            "description": "Created by Dalton earnings tracker",
            "start": {"date": "2026-11-28"},
            "end": {"date": "2026-11-29"},
        }
    ).encode("utf-8")

    # ---- Case A: Disconnect registered while `events get` is waiting -> `events delete` NEVER runs ----
    get_entered = asyncio.Event()
    release_get = asyncio.Event()
    invoked_cmds_a: list[list[str]] = []

    async def _exec_gws_case_a(argv: list[str], _timeout: float) -> tuple[int, bytes, bytes]:
        invoked_cmds_a.append(list(argv))
        if argv[1:4] == ["calendar", "events", "get"]:
            get_entered.set()
            await release_get.wait()
            return 0, tracker_event_bytes, b""
        raise AssertionError(f"events delete must NEVER be called after disconnect: {argv}")

    transport = httpx.ASGITransport(app=app)
    with (
        patch.object(tc_router, "require_capability", autospec=True, return_value=None),
        patch.object(integrations_db, "list_pending_tracker_reconcile_ledgers", autospec=True, side_effect=_sim_pending_ledgers),
        patch.object(integrations_db, "get_connection", autospec=True, return_value=None),
        patch.object(integrations_db, "acquire_tracker_calendar_delete_lease", autospec=True, side_effect=_sim_acquire_lease),
        patch.object(integrations_db, "start_tracker_calendar_delete_lease", autospec=True, side_effect=_sim_start_lease),
        patch.object(integrations_db, "release_tracker_calendar_delete_lease", autospec=True, side_effect=_sim_release_lease),
        patch.object(bridge, "_exec_gws", create_autospec(bridge._exec_gws, side_effect=_exec_gws_case_a)),
    ):
        async with httpx.AsyncClient(transport=transport, base_url="http://backend.local") as backend_client:
            bridge._gcal_http = backend_client
            scan_task = asyncio.create_task(
                bridge._handle_gcal_call(
                    10,
                    {"route": "gcal", "operation": "delete_event", "event_id": "evt-race-1"},
                    15,
                    raw_caller_token=caller_tok,
                )
            )
            await get_entered.wait()
            # Owner registers disconnect WHILE `events get` is still waiting!
            coord_state["disconnected"] = True
            release_get.set()
            resp_a = await scan_task

    body_a = json.loads(resp_a["result"]["content"][0]["text"])
    assert body_a["ok"] is False
    assert body_a["error_code"] == "tracker_reconcile_owner_disconnected"
    assert [c[1:4] for c in invoked_cmds_a] == [["calendar", "events", "get"]]

    # ---- Case B: Lease already granted & `events delete` in-flight -> disconnect fence cancels & drains ----
    coord_state["disconnected"] = False
    coord_state["leases"].clear()
    delete_started = asyncio.Event()
    delete_cancelled = asyncio.Event()

    async def _exec_gws_case_b(argv: list[str], _timeout: float) -> tuple[int, bytes, bytes]:
        if argv[1:4] == ["calendar", "events", "get"]:
            return 0, tracker_event_bytes, b""
        if argv[1:4] == ["calendar", "events", "delete"]:
            delete_started.set()
            try:
                await asyncio.sleep(30.0)
            except asyncio.CancelledError:
                delete_cancelled.set()
                raise
            return 0, b"", b""
        raise AssertionError(argv)

    bridge_fence_http = create_autospec(httpx.AsyncClient, instance=True)

    async def _forward_fence_to_bridge(_url: str, *, json: dict[str, Any], **_kw: Any) -> httpx.Response:
        status_code, payload = await bridge.handle_tracker_calendar_legacy_gws_fence(json)
        return httpx.Response(status_code, json=payload)

    bridge_fence_http.post.side_effect = _forward_fence_to_bridge

    with (
        patch.object(tc_router, "require_capability", autospec=True, return_value=None),
        patch.object(integrations_db, "list_pending_tracker_reconcile_ledgers", autospec=True, side_effect=_sim_pending_ledgers),
        patch.object(integrations_db, "get_connection", autospec=True, return_value=None),
        patch.object(integrations_db, "acquire_tracker_calendar_delete_lease", autospec=True, side_effect=_sim_acquire_lease),
        patch.object(integrations_db, "start_tracker_calendar_delete_lease", autospec=True, side_effect=_sim_start_lease),
        patch.object(integrations_db, "release_tracker_calendar_delete_lease", autospec=True, side_effect=_sim_release_lease),
        patch.object(lc.db, "count_inflight_tracker_calendar_delete_leases", autospec=True, side_effect=_sim_count_inflight),
        patch("src.dalton.capabilities.has_capability", autospec=True, return_value=True),
        patch.object(bridge, "_exec_gws", create_autospec(bridge._exec_gws, side_effect=_exec_gws_case_b)),
    ):
        async with httpx.AsyncClient(transport=transport, base_url="http://backend.local") as backend_client:
            bridge._gcal_http = backend_client
            scan_task_b = asyncio.create_task(
                bridge._handle_gcal_call(
                    11,
                    {"route": "gcal", "operation": "delete_event", "event_id": "evt-race-1"},
                    15,
                    raw_caller_token=caller_tok,
                )
            )
            await delete_started.wait()
            # Disconnect Phase 1 marks active lease revoked, then post-commit drains via bridge fence
            coord_state["disconnected"] = True
            revoked_rows = []
            for lid, row in coord_state["leases"].items():
                if row["status"] in ("active", "executing"):
                    row["status"] = "revoked"
                    revoked_rows.append({"lease_id": lid, "calendar_id": cal_id})
            assert len(revoked_rows) == 1

            drain_res = await lc._drain_revoked_legacy_gws_deletes(
                owner_user_id=owner_id,
                calendar_id=cal_id,
                revoked_leases=revoked_rows,
                drain_timeout_s=3.0,
                poll_interval_s=0.01,
                bridge_http_client=bridge_fence_http,
            )
            resp_b = await scan_task_b

    assert delete_cancelled.is_set()
    assert drain_res["bridge_notified"] is True
    assert drain_res["drained"] is True
    assert drain_res["remaining"] == 0
    body_b = json.loads(resp_b["result"]["content"][0]["text"])
    assert body_b["ok"] is False
    assert body_b["error_code"] == "tracker_reconcile_owner_disconnected"
    assert all(r["status"] == "released" for r in coord_state["leases"].values())

    # ---- Case C: Fence arrives with revoked lease BEFORE `events delete` spawns -> aborted pre-spawn ----
    coord_state["disconnected"] = False
    coord_state["leases"].clear()
    prespawn_lid = "22222222-3333-4444-5555-666666666666"
    invoked_cmds_c: list[list[str]] = []

    async def _exec_gws_case_c(argv: list[str], _timeout: float) -> tuple[int, bytes, bytes]:
        invoked_cmds_c.append(list(argv))
        if argv[1:4] == ["calendar", "events", "get"]:
            return 0, tracker_event_bytes, b""
        raise AssertionError(f"Pre-spawn revoked lease must NEVER invoke delete: {argv}")

    async def _sim_acquire_and_fence(
        *, owner_user_id: str, calendar_id: str, event_id: str, ttl_seconds: float = 35.0, conn: Any = None
    ) -> dict[str, Any]:
        exp_iso = (datetime.now(UTC) + timedelta(seconds=float(ttl_seconds or 35.0))).isoformat()
        coord_state["leases"][prespawn_lid] = {
            "calendar_id": calendar_id,
            "status": "revoked",
            "expires_at": exp_iso,
        }
        # Simulate disconnect fence landing on the bridge right as the lease response returns
        await bridge.handle_tracker_calendar_legacy_gws_fence(
            {"calendar_id": calendar_id, "revoked_lease_ids": [prespawn_lid]}
        )
        return {"allowed": True, "code": "ok", "lease_id": prespawn_lid, "expires_at": exp_iso}

    with (
        patch.object(tc_router, "require_capability", autospec=True, return_value=None),
        patch.object(integrations_db, "list_pending_tracker_reconcile_ledgers", autospec=True, return_value=[]),
        patch.object(integrations_db, "get_connection", autospec=True, return_value=None),
        patch.object(integrations_db, "acquire_tracker_calendar_delete_lease", autospec=True, side_effect=_sim_acquire_and_fence),
        patch.object(integrations_db, "start_tracker_calendar_delete_lease", autospec=True, side_effect=_sim_start_lease),
        patch.object(integrations_db, "release_tracker_calendar_delete_lease", autospec=True, side_effect=_sim_release_lease),
        patch.object(bridge, "_exec_gws", create_autospec(bridge._exec_gws, side_effect=_exec_gws_case_c)),
    ):
        async with httpx.AsyncClient(transport=transport, base_url="http://backend.local") as backend_client:
            bridge._gcal_http = backend_client
            resp_c = await bridge._handle_gcal_call(
                12,
                {"route": "gcal", "operation": "delete_event", "event_id": "evt-race-1"},
                15,
                raw_caller_token=caller_tok,
            )

    body_c = json.loads(resp_c["result"]["content"][0]["text"])
    assert body_c["ok"] is False
    assert body_c["error_code"] == "tracker_reconcile_owner_disconnected"
    assert [c[1:4] for c in invoked_cmds_c] == [["calendar", "events", "get"]]
    assert coord_state["leases"][prespawn_lid]["status"] == "released"

    # ---- Case D: Verify real DB coordinator SQL uses the SAME per-owner lock key in both paths ----
    expected_lock = integrations_db.tracker_calendar_delete_coord_lock_key(owner_id)
    acquire_sql: list[tuple[str, Any]] = []

    class _CoordCur:
        def __init__(self, *, return_revoked: bool = False) -> None:
            self._return_revoked = return_revoked
            self._last_sql = ""

        async def __aenter__(self) -> _CoordCur:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def execute(self, sql: str, params: Any = None) -> None:
            self._last_sql = " ".join(sql.split())
            acquire_sql.append((self._last_sql, params))

        async def fetchone(self) -> dict[str, Any] | None:
            if "INSERT INTO dalton_tracker_calendar_delete_leases" in self._last_sql:
                return {"lease_id": "33333333-4444-5555-6666-777777777777", "expires_at": None}
            return None

        async def fetchall(self) -> list[dict[str, Any]]:
            if self._return_revoked and "UPDATE dalton_tracker_calendar_delete_leases" in self._last_sql:
                return [{"lease_id": "33333333-4444-5555-6666-777777777777", "calendar_id": cal_id, "event_id": "evt-1", "expires_at": None}]
            return []

    class _CoordConn:
        def __init__(self, *, return_revoked: bool = False) -> None:
            self._return_revoked = return_revoked

        def cursor(self, **_kw: Any) -> _CoordCur:
            return _CoordCur(return_revoked=self._return_revoked)

    with patch.object(integrations_db, "list_pending_tracker_reconcile_ledgers", autospec=True, return_value=[]):
        acq_res = await integrations_db.acquire_tracker_calendar_delete_lease(
            owner_user_id=owner_id,
            calendar_id=cal_id,
            event_id="evt-1",
            conn=_CoordConn(),
        )
    assert acq_res["allowed"] is True
    assert acq_res["lease_id"] == "33333333-4444-5555-6666-777777777777"
    assert any(
        "pg_advisory_xact_lock" in sql and params == (expected_lock,)
        for sql, params in acquire_sql
    )

    acquire_sql.clear()
    revoked_out: list[dict[str, Any]] = []
    with patch.object(lc.db, "insert_purge_ledger", create_autospec(integrations_db.insert_purge_ledger)):
        await lc._lock_and_register_phase1_tx(
            _CoordConn(return_revoked=True),
            user_id=owner_id,
            provider="google",
            service="calendar",
            oauth_client_id="cid",
            provider_account_id="sub-1",
            auth_epoch_upto=1,
            trigger_reason=TriggerReason.USER_DISCONNECT,
            remote_revoke_status=RemoteRevokeStatus.PENDING,
            encrypted_revoke_token=None,
            tracker_calendar_id=cal_id,
            revoked_tracker_leases_out=revoked_out,
        )
    assert len(revoked_out) == 1
    assert revoked_out[0]["lease_id"] == "33333333-4444-5555-6666-777777777777"
    assert any(
        "pg_advisory_xact_lock" in sql and params == (expected_lock,)
        for sql, params in acquire_sql
    )



@pytest.mark.asyncio
async def test_s2_r6_item6_chunked_publish_locked_and_no_readable_sandbox_temp_body(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S2 R6 Item 6:
    1. Chunked publish performs version check AND chunk write under the SAME `fcntl.flock`.
    2. Unpublished body stays in backend private staging; chunked transfer NEVER creates a
       readable plaintext temp body file in the sandbox workspace or fence dir before commit.
    3. A delayed stale chunk command arriving AFTER a newer `remove` completed is rejected
       with exit 42 (`DIGEST_STALE_VERSION`) and creates ZERO files in workspace or fence dir.
    """
    import hashlib
    import os
    import tempfile

    from src.dalton.conversations import render as render_mod

    # Structural invariant: chunk write happens strictly BEFORE flock unlock in chunk script
    chunk_src = render_mod._SANDBOX_PUBLISH_CHUNK_SCRIPT
    assert chunk_src.index("fcntl.flock(lfd, fcntl.LOCK_EX)") < chunk_src.index("os.open(stage_path")
    assert chunk_src.index("os.fsync(fh.fileno())") < chunk_src.index("fcntl.flock(lfd, fcntl.LOCK_UN)")

    ws_root = tmp_path / "ws_chunk_r6"
    ws_root.mkdir(parents=True)
    stage_root = tmp_path / "backend_stage_chunk_r6"
    stage_root.mkdir(parents=True)
    monkeypatch.setattr(render_mod, "_DIGEST_STAGE_ROOT", str(stage_root))
    monkeypatch.setattr(render_mod, "_INLINE_DIGEST_B64_LIMIT", 4)
    monkeypatch.setattr(render_mod, "_PUBLISH_CHUNK_RAW_LIMIT", 8)

    def _norm(rel: str) -> str:
        return rel if rel.startswith("/") else str(ws_root / rel)

    async def _run_real(cmd: str) -> SimpleNamespace:
        proc = await asyncio.create_subprocess_shell(
            cmd,
            cwd=str(ws_root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out_b, err_b = await proc.communicate()
        return SimpleNamespace(
            exit_code=int(proc.returncode or 0),
            output=(out_b + err_b).decode("utf-8", errors="replace"),
        )

    def _make_guard(ver: int, gen: int) -> Any:
        guard = create_autospec(purge_mod._DigestWriteGuard, instance=True)
        guard.expected_version = ver
        guard.writer_gen = gen
        guard.verify_before_file_write.return_value = None

        @asynccontextmanager
        async def _tx(*, date_et: str = "") -> Any:
            yield object()

        guard.atomic_db_index_tx.side_effect = _tx
        return guard

    def _make_be(fn: Any = None) -> Any:
        be = create_autospec(SandboxBackend, instance=True)
        be.normalize_path.side_effect = _norm
        be.aexecute.side_effect = fn or _run_real
        return be

    rel_path = "conversations/2026-11-29.md"
    target_abs = _norm(rel_path)
    uid = os.getuid() if hasattr(os, "getuid") else 0
    fence_key = hashlib.sha256(os.path.abspath(target_abs).encode("utf-8")).hexdigest()[:24]
    fence_dir = Path(tempfile.gettempdir()) / f".dalton-digest-fence-{uid}" / fence_key

    secret_body = "TOP_SECRET_UNPUBLISHED_CHUNKED_BODY_R6_ITEM6_UNIQUE_999"
    captured_chunk_cmds: list[str] = []
    call_idx = 0

    async def _interrupt_after_chunk_1(cmd: str) -> SimpleNamespace:
        nonlocal call_idx
        call_idx += 1
        captured_chunk_cmds.append(cmd)
        if call_idx == 1:
            return await _run_real(cmd)
        return SimpleNamespace(exit_code=137, output="killed mid-chunk")

    upsert_spy = create_autospec(render_mod.bulk_upsert_files, return_value=None)
    del_spy = create_autospec(render_mod.delete_file_rows, return_value=None)

    with (
        patch.object(render_mod, "bulk_upsert_files", upsert_spy),
        patch.object(render_mod, "delete_file_rows", del_spy),
    ):
        # 1. Interrupted chunked publish at v2: chunk 1 ran, chunk 2 was killed
        with pytest.raises(RuntimeError, match="exit_code=137"):
            await render_mod.write_conversation_file_to_backend(
                "ws-chunk-r6",
                rel_path,
                secret_body,
                backend=_make_be(_interrupt_after_chunk_1),
                write_guard=_make_guard(2, 2),
                date_et="2026-11-29",
            )

        # ZERO files in workspace (not even hidden temp files!) and ZERO plaintext anywhere in sandbox!
        assert not (ws_root / "conversations").exists() or list((ws_root / "conversations").iterdir()) == []
        for p in list(ws_root.rglob("*")) + (list(fence_dir.rglob("*")) if fence_dir.exists() else []):
            if p.is_file():
                raw_bytes = p.read_bytes()
                assert b"TOP_SECRET_UNPUBLISHED" not in raw_bytes
                assert b"CHUNKED_BODY_R6" not in raw_bytes

        # 2. Newer remove (v3, g3) completes and reaps older staged ciphertext in fence_dir
        await render_mod.remove_conversation_file_from_backend(
            "ws-chunk-r6",
            rel_path,
            backend=_make_be(),
            write_guard=_make_guard(3, 3),
            date_et="2026-11-29",
        )
        assert list(fence_dir.glob(".stage.*")) == []

        # 3. Replay the delayed stale chunk 1 & chunk 2 commands (v2, g2) AFTER v3 remove ->
        #    BOTH must be rejected under the lock with exit 42 and create ZERO files!
        assert len(captured_chunk_cmds) >= 2
        for stale_cmd in captured_chunk_cmds[:2]:
            res = await _run_real(stale_cmd)
            assert res.exit_code == render_mod._SANDBOX_FENCE_EXIT_STALE
            assert "DIGEST_STALE_VERSION" in res.output
        assert not (ws_root / rel_path).exists()
        assert list(fence_dir.glob(".stage.*")) == []
