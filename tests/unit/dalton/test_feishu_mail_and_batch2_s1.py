"""Batch 2 Step 1 unit tests:
1. Feishu Mail dual-identity clients (personal 'me' w/ send_status, no send + public mailbox app-identity read-only).
2. FEISHU_MAIL capability & route registration.
3. Batch 1 leftovers:
   - d065 conversation digest version coordination (concurrent same-member purges + lease-expiry recovery)
   - Google OAuth callback rejection of unrequested write scopes (include_granted_scopes=true)
   - gws_migration_probe.py: drain pending/waiting/running, deployment .env loading, UTC 400-day DST window

All test doubles strictly use ``create_autospec``.
"""

from __future__ import annotations

import asyncio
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

from ptc_agent.agent.backends.sandbox import SandboxBackend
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
from src.dalton.migrations.versions import d065_conversation_digest_versions as d065_mod
from src.dalton.profile import DeploymentProfile
from src.dalton.services import integration_data_purge as purge_mod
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
    assert not any("dalton_tracker_calendar_delete_leases" in s for s in up_sql)
    assert any("DROP TABLE IF EXISTS dalton_conversation_digest_versions" in s for s in down_sql)
    assert not any("dalton_tracker_calendar_delete_leases" in s for s in down_sql)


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

    async def _upload_real(files: list[tuple[str, bytes]]) -> list[SimpleNamespace]:
        out: list[SimpleNamespace] = []
        for p, data in files:
            dst = Path(_norm(p))
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(data)
            out.append(SimpleNamespace(path=p, error=None))
        return out

    def _make_backend(*, aexec_fn: Any = None, upload_fn: Any = None) -> Any:
        be = create_autospec(SandboxBackend, instance=True)
        be.normalize_path.side_effect = _norm
        be.aexecute.side_effect = aexec_fn or _run_real_aexec
        be.aupload_files.side_effect = upload_fn or _upload_real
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
        fence_dir = Path(render_mod._local_fence_paths(os.path.realpath(os.path.abspath(target_path)))[0])
        assert (fence_dir.stat().st_mode & 0o777) == 0o700
        assert (fence_dir / "ver.json").exists()
        assert not (stage_dir / ".digest-gen").exists()
        assert not (stage_dir / ".digest-lock").exists()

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
        #    and publish delegates final bytes to isolated aupload_files with zero workspace temp files.
        monkeypatch.setattr(render_mod, "_INLINE_DIGEST_B64_LIMIT", 8)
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

    async def _upload_real(files: list[tuple[str, bytes]]) -> list[SimpleNamespace]:
        out: list[SimpleNamespace] = []
        for p, data in files:
            dst = Path(_norm(p))
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(data)
            out.append(SimpleNamespace(path=p, error=None))
        return out

    async def _fail_isolated_upload(files: list[tuple[str, bytes]]) -> list[SimpleNamespace]:
        return [SimpleNamespace(path=p, error="write_failed: killed mid-upload") for p, _ in files]

    def _make_be(fn: Any = None, upload_fn: Any = None) -> Any:
        be = create_autospec(SandboxBackend, instance=True)
        be.normalize_path.side_effect = _norm
        be.aexecute.side_effect = fn or _run_real
        be.aupload_files.side_effect = upload_fn or _upload_real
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

        # Force large-payload isolated publish and kill mid-chunk BEFORE commit replace
        monkeypatch.setattr(render_mod, "_INLINE_DIGEST_B64_LIMIT", 4)
        monkeypatch.setattr(render_mod, "_PUBLISH_CHUNK_RAW_LIMIT", 16)
        chunk_calls = 0

        async def _kill_mid_chunk(cmd: str) -> SimpleNamespace:
            nonlocal chunk_calls
            chunk_calls += 1
            if chunk_calls == 2:
                return SimpleNamespace(exit_code=137, output="killed mid-chunk")
            return await _run_real(cmd)

        with pytest.raises(RuntimeError, match="exit_code=137"):
            await render_mod.write_conversation_file_to_backend(
                "ws-kill",
                rel_path,
                "NEW_V2_LONG_CONTENT_SHOULD_NOT_PARTIALLY_APPEAR",
                backend=_make_be(fn=_kill_mid_chunk),
                write_guard=_make_guard(2, 2),
                date_et="2026-11-28",
            )

        # Formal file MUST remain completely untouched (still full V1 content, never truncated/partial)
        assert (ws_root / rel_path).read_text(encoding="utf-8") == "FORMAL_V1_INTACT_CONTENT"
        assert [p.name for p in (ws_root / "conversations").iterdir()] == ["2026-11-28.md"]
        # Retry of (2, 2) succeeds cleanly via isolated publish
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
    fence_key = hashlib.sha256(os.path.realpath(os.path.abspath(target_abs)).encode("utf-8")).hexdigest()[:24]
    fence_dir = Path(render_mod._digest_fence_root()) / fence_key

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
async def test_s2_r6_item6_chunked_publish_locked_and_no_readable_sandbox_temp_body(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S2 R6 Item 6 + Cutover Item 4:
    1. Large-payload publish performs target fence checks under `fcntl.flock` and never writes
       workspace plaintext temp files or sandbox-side chunk files.
    2. Unpublished body stays in backend private staging; interrupted publish leaves zero
       plaintext temp body files in the workspace or sandbox fence dir.
    3. Delayed stale begin/commit fence commands arriving AFTER a newer `remove` completed are
       rejected with exit 42 (`DIGEST_STALE_VERSION`) and create ZERO files.
    """
    import hashlib
    import os

    from src.dalton.conversations import render as render_mod

    # Structural invariants: inline, chunk, commit, and host-stage scripts ALL check version
    # under flock, stage strictly outside the workspace (never os.path.join(parent, tmp_name)),
    # and never call aupload_files onto the formal target.
    for script in (
        render_mod._SANDBOX_PUBLISH_INLINE_SCRIPT,
        render_mod._SANDBOX_PUBLISH_CHUNK_SCRIPT,
        render_mod._SANDBOX_PUBLISH_COMMIT_SCRIPT,
        render_mod._HOST_PUBLISH_FROM_STAGE_SCRIPT,
    ):
        assert script.index("fcntl.flock(lfd, fcntl.LOCK_EX)") < script.index("cur_ver, cur_gen = _read_fence_watermark")
        assert script.index("cur_ver, cur_gen = _read_fence_watermark") < script.index("fcntl.flock(lfd, fcntl.LOCK_UN)")
        assert "os.path.join(parent, tmp_name)" not in script
        assert ".la-" not in script

    ws_root = tmp_path / "ws_chunk_r6"
    ws_root.mkdir(parents=True)
    stage_root = tmp_path / "backend_stage_chunk_r6"
    stage_root.mkdir(parents=True)
    monkeypatch.setattr(render_mod, "_DIGEST_STAGE_ROOT", str(stage_root))
    monkeypatch.setattr(render_mod, "_INLINE_DIGEST_B64_LIMIT", 4)
    monkeypatch.setattr(render_mod, "_PUBLISH_CHUNK_RAW_LIMIT", 20)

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
    fence_key = hashlib.sha256(os.path.realpath(os.path.abspath(target_abs)).encode("utf-8")).hexdigest()[:24]
    fence_dir = Path(render_mod._digest_fence_root()) / fence_key

    secret_body = "TOP_SECRET_UNPUBLISHED_CHUNKED_BODY_R6_ITEM6_UNIQUE_999"
    captured_cmds: list[str] = []

    async def _abort_before_commit(cmd: str) -> SimpleNamespace:
        captured_cmds.append(cmd)
        if "_publish_bytes_locked" in cmd and "DIGEST_CHUNK_OK" not in cmd:
            return SimpleNamespace(exit_code=137, output="aborted_before_commit")
        return await _run_real(cmd)

    upsert_spy = create_autospec(render_mod.bulk_upsert_files, return_value=None)
    del_spy = create_autospec(render_mod.delete_file_rows, return_value=None)

    with (
        patch.object(render_mod, "bulk_upsert_files", upsert_spy),
        patch.object(render_mod, "delete_file_rows", del_spy),
    ):
        # 1. Interrupted large publish at v2: masked chunks landed in private fence_dir, commit aborted
        with pytest.raises(RuntimeError, match="aborted_before_commit"):
            await render_mod.write_conversation_file_to_backend(
                "ws-chunk-r6",
                rel_path,
                secret_body,
                backend=_make_be(_abort_before_commit),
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
        for cmd in captured_cmds:
            assert "TOP_SECRET_UNPUBLISHED" not in cmd

        # 2. Newer remove (v3, g3) completes and reaps older masked stage files
        await render_mod.remove_conversation_file_from_backend(
            "ws-chunk-r6",
            rel_path,
            backend=_make_be(),
            write_guard=_make_guard(3, 3),
            date_et="2026-11-29",
        )
        assert list(fence_dir.glob(".stage.*")) == []

        # 3. Replay delayed stale v2 chunk/commit commands AFTER v3 remove ->
        #    MUST be rejected under the lock with exit 42 and create ZERO files!
        assert len(captured_cmds) >= 2
        for stale_cmd in captured_cmds:
            res = await _run_real(stale_cmd)
            assert res.exit_code == render_mod._SANDBOX_FENCE_EXIT_STALE
            assert "DIGEST_STALE_VERSION" in res.output
        assert not (ws_root / rel_path).exists()
        assert list(fence_dir.glob(".stage.*")) == []


@pytest.mark.asyncio
async def test_cutover_item4_large_publish_isolated_no_workspace_temp_plaintext(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cutover Item 4 + R2 (Codex lines 9-10, Grok lines 21-22):
    Large-payload publish stages outside the workspace and performs version check + atomic
    os.replace inside ONE target-side lock. Never calls aupload_files onto the formal target
    (no `.<name>.la-*` or `.digest-publish.*` workspace temp files, no formal-file truncation).
    """
    import hashlib
    import os

    from src.dalton.conversations import render as render_mod

    ws_root = tmp_path / "ws_isolated_publish"
    ws_root.mkdir(parents=True)
    stage_root = tmp_path / "backend_stage_isolated_publish"
    stage_root.mkdir(parents=True)
    monkeypatch.setattr(render_mod, "_DIGEST_STAGE_ROOT", str(stage_root))
    monkeypatch.setattr(render_mod, "_INLINE_DIGEST_B64_LIMIT", 4)
    monkeypatch.setattr(render_mod, "_PUBLISH_CHUNK_RAW_LIMIT", 32)

    rel_path = "conversations/2026-11-29.md"
    target_abs = str(ws_root / rel_path)
    fence_key = hashlib.sha256(os.path.realpath(os.path.abspath(target_abs)).encode("utf-8")).hexdigest()[:24]
    fence_dir = Path(render_mod._digest_fence_root()) / fence_key

    def _norm(rel: str) -> str:
        return rel if rel.startswith("/") else str(ws_root / rel)

    observed_ws_entries: list[list[str]] = []
    executed_cmds: list[str] = []

    def _snapshot_ws() -> list[str]:
        if not ws_root.exists():
            return []
        return sorted(str(p.relative_to(ws_root)) for p in ws_root.rglob("*") if p.is_file())

    async def _run_real_monitored(cmd: str) -> SimpleNamespace:
        executed_cmds.append(cmd)
        observed_ws_entries.append(_snapshot_ws())
        proc = await asyncio.create_subprocess_shell(
            cmd,
            cwd=str(ws_root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out_b, err_b = await proc.communicate()
        observed_ws_entries.append(_snapshot_ws())
        return SimpleNamespace(
            exit_code=int(proc.returncode or 0),
            output=(out_b + err_b).decode("utf-8", errors="replace"),
        )

    guard = create_autospec(purge_mod._DigestWriteGuard, instance=True)
    guard.expected_version = 1
    guard.writer_gen = 1
    guard.verify_before_file_write.return_value = None

    @asynccontextmanager
    async def _tx(*, date_et: str = "") -> Any:
        yield object()

    guard.atomic_db_index_tx.side_effect = _tx

    be = create_autospec(SandboxBackend, instance=True)
    be.normalize_path.side_effect = _norm
    be.aexecute.side_effect = _run_real_monitored

    body = "# 对话历史纪要\n\nUNIQUE_ISOLATED_PUBLISH_PLAINTEXT_MARKER_42\n" * 4
    upsert_spy = create_autospec(render_mod.bulk_upsert_files, return_value=None)

    with patch.object(render_mod, "bulk_upsert_files", upsert_spy):
        await render_mod.write_conversation_file_to_backend(
            "ws-isolated",
            rel_path,
            body,
            backend=be,
            write_guard=guard,
            date_et="2026-11-29",
        )

    # 1. aupload_files is NEVER called (never uses target-sibling .la-* or truncating upload)
    assert be.aupload_files.call_count == 0

    # 2. At NO point during publish did ANY temp file appear inside the workspace!
    for snap in observed_ws_entries:
        for entry in snap:
            assert entry == rel_path, f"Unexpected temporary workspace file appeared: {entry}"
            assert ".digest-publish." not in entry
            assert ".la-" not in entry
            assert ".stage." not in entry

    # 3. Sandbox shell commands and fence dir NEVER carried or left plaintext body bytes
    for cmd in executed_cmds:
        assert "UNIQUE_ISOLATED_PUBLISH_PLAINTEXT_MARKER_42" not in cmd
    if fence_dir.exists():
        for p in fence_dir.rglob("*"):
            if p.is_file():
                assert b"UNIQUE_ISOLATED_PUBLISH_PLAINTEXT_MARKER_42" not in p.read_bytes()

    # 4. Only the final file exists in workspace with exact content
    assert _snapshot_ws() == [rel_path]
    assert (ws_root / rel_path).read_text(encoding="utf-8") == body


@pytest.mark.asyncio
async def test_r2_render_real_providers_local_ssh_docker_bind_mount(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 (Codex lines 9-10, Grok lines 21-22):
    Verify REAL LocalRuntime, SSHRuntime, and DockerRuntime (bind-mount) behavior:
    - None of them invokes upload_file / _write_atomic / _ssh_transport.write_atomic / _host_write.
    - ZERO `.<name>.la-*` or workspace temp files ever appear mid-write.
    - Docker bind-mount uses the isolated host publisher subprocess under the target lock,
      serializing across two separate backend instances (`stage_root_a` vs `stage_root_b`)
      for both newer publish and revocation remove.
    """
    from ptc_agent.core.sandbox.providers import (
        _ssh_transport as ssh_transport_mod,
        local_runtime as local_rt_mod,
    )
    from ptc_agent.core.sandbox.providers._ssh_shell import (
        FramedResult,
        layout_script,
        mark_running_script,
    )
    from ptc_agent.core.sandbox.providers._ssh_transport import SSHTarget
    from ptc_agent.core.sandbox.providers.docker import DockerRuntime
    from ptc_agent.core.sandbox.providers.local_runtime import LocalRuntime
    from ptc_agent.core.sandbox.providers.ssh_runtime import SSHRuntime
    from ptc_agent.core.sandbox.ptc_sandbox import PTCSandbox
    from src.dalton.conversations import render as render_mod

    monkeypatch.setattr(render_mod, "_INLINE_DIGEST_B64_LIMIT", 4)
    monkeypatch.setattr(render_mod, "_PUBLISH_CHUNK_RAW_LIMIT", 32)
    upsert_spy = create_autospec(render_mod.bulk_upsert_files, return_value=None)
    del_spy = create_autospec(render_mod.delete_file_rows, return_value=None)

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

    def _wrap_runtime_as_backend(runtime: Any, ws_dir: str) -> SandboxBackend:
        sb = create_autospec(PTCSandbox, instance=True)
        sb.runtime = runtime
        sb.working_dir = ws_dir
        sb._work_dir = ws_dir
        sb.config = SimpleNamespace(
            filesystem=SimpleNamespace(allowed_directories=[ws_dir, "/tmp"])
        )

        def _sb_norm(p: str) -> str:
            if not p or p == ".":
                return ws_dir
            if p.startswith("/"):
                return p
            return f"{ws_dir.rstrip('/')}/{p.lstrip('/')}"

        sb.normalize_path.side_effect = _sb_norm

        async def _exec_bash(*, command: str, working_dir: str | None = None, timeout: int | None = None) -> dict[str, Any]:
            res = await runtime.exec(command, timeout=timeout or 60)
            return {
                "stdout": res.stdout,
                "stderr": res.stderr,
                "exit_code": res.exit_code,
            }

        async def _upload_bytes(path: str, content: bytes) -> bool:
            await runtime.upload_file(content, path)
            return True

        sb.execute_bash_command.side_effect = _exec_bash
        sb.aupload_file_bytes.side_effect = _upload_bytes
        return SandboxBackend(sb, ws_dir)

    rel_path = "conversations/2026-11-29.md"
    large_body = "# 对话历史纪要\n\nREAL_PROVIDER_LARGE_DIGEST_BODY_R2\n" * 6

    with (
        patch.object(render_mod, "bulk_upsert_files", upsert_spy),
        patch.object(render_mod, "delete_file_rows", del_spy),
    ):
        # --- 1. REAL LocalRuntime ---
        local_home = tmp_path / "local_home"
        local_ws = local_home / "ws_local"
        local_ws.mkdir(parents=True)
        monkeypatch.setenv("HOME", str(local_home))
        monkeypatch.setattr(render_mod, "_DIGEST_STAGE_ROOT", str(tmp_path / "stage_local"))

        local_rt = LocalRuntime(
            sandbox_id="a" * 32,
            working_dir=str(local_ws),
            bootstrap_timeout=30,
        )
        # Mark computer folder started so LocalRuntime's real framed bash execution runs natively
        await local_rt._run(None, layout_script(local_rt._dir(None)))
        await local_rt._run(None, mark_running_script(local_rt._dir(None)))

        local_ws_snaps: list[list[str]] = []
        orig_local_send = local_rt._send_framed

        async def _monitored_local_send(link: Any, script: str, *, computer_dir: str, timeout: float, root: bool) -> Any:
            local_ws_snaps.append(sorted(str(p.relative_to(local_ws)) for p in local_ws.rglob("*") if p.is_file()))
            res = await orig_local_send(link, script, computer_dir=computer_dir, timeout=timeout, root=root)
            local_ws_snaps.append(sorted(str(p.relative_to(local_ws)) for p in local_ws.rglob("*") if p.is_file()))
            return res

        local_rt._send_framed = _monitored_local_send  # type: ignore[method-assign]
        local_upload_spy = create_autospec(local_rt.upload_file, side_effect=AssertionError("LocalRuntime.upload_file must not be called"))
        local_write_atomic_spy = create_autospec(local_rt_mod._write_atomic, side_effect=AssertionError("local_runtime._write_atomic must not be called"))

        with (
            patch.object(local_rt, "upload_file", local_upload_spy),
            patch.object(local_rt_mod, "_write_atomic", local_write_atomic_spy),
        ):
            local_be = _wrap_runtime_as_backend(local_rt, str(local_ws))
            await render_mod.write_conversation_file_to_backend(
                "ws-local-real",
                rel_path,
                large_body,
                backend=local_be,
                write_guard=_make_guard(1, 1),
                date_et="2026-11-29",
            )

        assert local_upload_spy.call_count == 0
        assert local_write_atomic_spy.call_count == 0
        for snap in local_ws_snaps:
            for entry in snap:
                assert entry == rel_path, f"LocalRuntime created workspace temp file: {entry}"
                assert ".la-" not in entry
        assert (local_ws / rel_path).read_text(encoding="utf-8") == large_body

        # --- 2. REAL SSHRuntime ---
        ssh_home = tmp_path / "ssh_home"
        ssh_ws = ssh_home / "ws_ssh"
        ssh_ws.mkdir(parents=True)
        monkeypatch.setenv("HOME", str(ssh_home))
        monkeypatch.setattr(render_mod, "_DIGEST_STAGE_ROOT", str(tmp_path / "stage_ssh"))

        async def _dummy_key() -> str:
            return ""

        ssh_rt = SSHRuntime(
            target=SSHTarget(
                host="127.0.0.1",
                port=22,
                username="tester",
                host_key="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAA",
                key_owner="tester-owner",
            ),
            sandbox_id="b" * 32,
            working_dir=str(ssh_ws),
            load_key=_dummy_key,
            bootstrap_timeout=30,
        )
        fake_link = SimpleNamespace(facts=SimpleNamespace(home=str(ssh_home), config_home=""))
        ssh_ws_snaps: list[list[str]] = []

        async def _fake_ssh_link() -> Any:
            return fake_link

        async def _ssh_script_local(
            link: Any,
            script: str,
            *,
            timeout: float = 30.0,
            root: bool = False,
        ) -> Any:
            _ = (link, root)
            return await local_rt_mod._to_end(script, timeout=timeout)

        async def _ssh_send_framed_local(
            link: Any,
            script: str,
            *,
            computer_dir: str,
            timeout: float,
            root: bool,
        ) -> FramedResult:
            _ = (link, root)
            ssh_ws_snaps.append(sorted(str(p.relative_to(ssh_ws)) for p in ssh_ws.rglob("*") if p.is_file()))
            run = await local_rt_mod._Run.start(script)
            res = await local_rt_mod.finish_framed(run, computer_dir=computer_dir, timeout=timeout)
            ssh_ws_snaps.append(sorted(str(p.relative_to(ssh_ws)) for p in ssh_ws.rglob("*") if p.is_file()))
            return res

        ssh_rt._link = _fake_ssh_link  # type: ignore[method-assign]
        ssh_rt._script = _ssh_script_local  # type: ignore[method-assign]
        ssh_rt._send_framed = _ssh_send_framed_local  # type: ignore[method-assign]
        await ssh_rt._run(fake_link, layout_script(ssh_rt._dir(fake_link)))
        await ssh_rt._run(fake_link, mark_running_script(ssh_rt._dir(fake_link)))
        ssh_upload_spy = create_autospec(ssh_rt.upload_file, side_effect=AssertionError("SSHRuntime.upload_file must not be called"))
        ssh_write_atomic_spy = create_autospec(ssh_transport_mod.write_atomic, side_effect=AssertionError("_ssh_transport.write_atomic must not be called"))

        with (
            patch.object(ssh_rt, "upload_file", ssh_upload_spy),
            patch.object(ssh_transport_mod, "write_atomic", ssh_write_atomic_spy),
        ):
            ssh_be = _wrap_runtime_as_backend(ssh_rt, str(ssh_ws))
            await render_mod.write_conversation_file_to_backend(
                "ws-ssh-real",
                rel_path,
                large_body,
                backend=ssh_be,
                write_guard=_make_guard(1, 1),
                date_et="2026-11-29",
            )

        assert ssh_upload_spy.call_count == 0
        assert ssh_write_atomic_spy.call_count == 0
        for snap in ssh_ws_snaps:
            for entry in snap:
                assert entry == rel_path, f"SSHRuntime created workspace temp file: {entry}"
                assert ".la-" not in entry
        assert (ssh_ws / rel_path).read_text(encoding="utf-8") == large_body

        # --- 3. REAL DockerRuntime (bind-mount mode: _dev_mode=True, _host_work_dir=...) ---
        docker_host_ws = tmp_path / "docker_host_ws"
        docker_host_ws.mkdir(parents=True)
        stage_root_a = tmp_path / "stage_docker_instance_a"
        stage_root_b = tmp_path / "stage_docker_instance_b"
        stage_root_a.mkdir(parents=True)
        stage_root_b.mkdir(parents=True)

        docker_rt = DockerRuntime(
            container=object(),
            runtime_id="docker-bind-test",
            working_dir="/home/workspace",
            dev_mode=True,
            host_work_dir=str(docker_host_ws),
        )
        docker_upload_spy = create_autospec(docker_rt.upload_file, side_effect=AssertionError("DockerRuntime.upload_file must not be called"))
        docker_host_write_spy = create_autospec(docker_rt._host_write, side_effect=AssertionError("DockerRuntime._host_write truncating write must not be called"))

        with (
            patch.object(docker_rt, "upload_file", docker_upload_spy),
            patch.object(docker_rt, "_host_write", docker_host_write_spy),
        ):
            docker_be = _wrap_runtime_as_backend(docker_rt, "/home/workspace")
            # Instance B publishes v2 first
            monkeypatch.setattr(render_mod, "_DIGEST_STAGE_ROOT", str(stage_root_b))
            await render_mod.write_conversation_file_to_backend(
                "ws-docker-bind",
                rel_path,
                large_body + "\nDOCKER_V2_CLEAN\n",
                backend=docker_be,
                write_guard=_make_guard(2, 2),
                date_et="2026-11-29",
            )
            assert (docker_host_ws / rel_path).read_text(encoding="utf-8") == large_body + "\nDOCKER_V2_CLEAN\n"
            assert [p.name for p in (docker_host_ws / "conversations").iterdir()] == ["2026-11-29.md"]

            # Separate Instance A (DIFFERENT var/dalton/digest-stage!) attempts delayed stale v1 ->
            # target-side lock rejects it BEFORE touching host formal file!
            monkeypatch.setattr(render_mod, "_DIGEST_STAGE_ROOT", str(stage_root_a))
            with pytest.raises(render_mod.StaleDigestWriteError) as exc_stale_docker:
                await render_mod.write_conversation_file_to_backend(
                    "ws-docker-bind",
                    rel_path,
                    "STALE_V1_FROM_INSTANCE_A",
                    backend=docker_be,
                    write_guard=_make_guard(1, 1),
                    date_et="2026-11-29",
                )
            assert exc_stale_docker.value.file_dirty is False
            assert (docker_host_ws / rel_path).read_text(encoding="utf-8") == large_body + "\nDOCKER_V2_CLEAN\n"

            # Instance B revokes & removes at v3 -> Instance A stale v2 cannot resurrect it!
            monkeypatch.setattr(render_mod, "_DIGEST_STAGE_ROOT", str(stage_root_b))
            await render_mod.remove_conversation_file_from_backend(
                "ws-docker-bind",
                rel_path,
                backend=docker_be,
                write_guard=_make_guard(3, 3),
                date_et="2026-11-29",
            )
            assert not (docker_host_ws / rel_path).exists()

            monkeypatch.setattr(render_mod, "_DIGEST_STAGE_ROOT", str(stage_root_a))
            with pytest.raises(render_mod.StaleDigestWriteError) as exc_stale_after_rm:
                await render_mod.write_conversation_file_to_backend(
                    "ws-docker-bind",
                    rel_path,
                    "STALE_V2_RESURRECT_ATTEMPT",
                    backend=docker_be,
                    write_guard=_make_guard(2, 2),
                    date_et="2026-11-29",
                )
            assert exc_stale_after_rm.value.file_dirty is False
            assert not (docker_host_ws / rel_path).exists()

        assert docker_upload_spy.call_count == 0
        assert docker_host_write_spy.call_count == 0


@pytest.mark.asyncio
async def test_r2_render_delayed_stale_interleave_and_verify_failure_restores_old_with_file_dirty(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 (Codex line 9, Grok line 21):
    1. Delayed stale large-file commit interleaved after a newer publish OR after revocation remove
       across two backend instances with separate stage_roots is rejected inside the single target
       lock without touching the formal file.
    2. Post-replace checksum verification failure OR post-replace stale watermark restores the
       previous formal file from out-of-workspace backup and raises `StaleDigestWriteError(file_dirty=True)`.
    """
    import shlex
    import sys

    from src.dalton.conversations import render as render_mod

    ws_root = tmp_path / "ws_interleave"
    ws_root.mkdir(parents=True)
    stage_a = tmp_path / "stage_instance_a"
    stage_b = tmp_path / "stage_instance_b"
    stage_a.mkdir(parents=True)
    stage_b.mkdir(parents=True)

    monkeypatch.setattr(render_mod, "_INLINE_DIGEST_B64_LIMIT", 4)
    monkeypatch.setattr(render_mod, "_PUBLISH_CHUNK_RAW_LIMIT", 24)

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
    upsert_spy = create_autospec(render_mod.bulk_upsert_files, return_value=None)
    del_spy = create_autospec(render_mod.delete_file_rows, return_value=None)

    with (
        patch.object(render_mod, "bulk_upsert_files", upsert_spy),
        patch.object(render_mod, "delete_file_rows", del_spy),
    ):
        # 1. Interleave: Instance A pauses right before commit of v1 while Instance B publishes v2!
        a_ready_to_commit = asyncio.Event()
        release_a_commit = asyncio.Event()

        async def _paused_a_exec(cmd: str) -> SimpleNamespace:
            if "_publish_bytes_locked" in cmd and "DIGEST_CHUNK_OK" not in cmd:
                a_ready_to_commit.set()
                await release_a_commit.wait()
            return await _run_real(cmd)

        monkeypatch.setattr(render_mod, "_DIGEST_STAGE_ROOT", str(stage_a))
        task_a = asyncio.create_task(
            render_mod.write_conversation_file_to_backend(
                "ws-interleave",
                rel_path,
                "STALE_V1_DELAYED_LARGE_BODY_" * 4,
                backend=_make_be(_paused_a_exec),
                write_guard=_make_guard(1, 1),
                date_et="2026-11-29",
            )
        )
        await asyncio.wait_for(a_ready_to_commit.wait(), timeout=5.0)

        # Instance B (separate stage_root!) publishes clean v2 while Instance A is delayed
        monkeypatch.setattr(render_mod, "_DIGEST_STAGE_ROOT", str(stage_b))
        v2_body = "CLEAN_V2_PUBLISHED_BY_INSTANCE_B_" * 4
        await render_mod.write_conversation_file_to_backend(
            "ws-interleave",
            rel_path,
            v2_body,
            backend=_make_be(),
            write_guard=_make_guard(2, 2),
            date_et="2026-11-29",
        )
        assert (ws_root / rel_path).read_text(encoding="utf-8") == v2_body

        # Now release delayed Instance A -> rejected under target lock, v2 stays intact!
        release_a_commit.set()
        with pytest.raises(render_mod.StaleDigestWriteError):
            await task_a
        assert (ws_root / rel_path).read_text(encoding="utf-8") == v2_body

        # 2. Post-replace checksum failure restores prior formal v2 file AND raises file_dirty=True!
        async def _tamper_after_replace_verify(cmd: str) -> SimpleNamespace:
            if "_publish_bytes_locked" not in cmd or "DIGEST_CHUNK_OK" in cmd:
                return await _run_real(cmd)
            argv = shlex.split(cmd)
            assert argv[0] == "python3" and argv[1] == "-c"
            wrapper = (
                "import os\n"
                "_orig_replace = os.replace\n"
                f"_watch_dst = {argv[3]!r}\n"
                "_tampered = False\n"
                "def _corrupting_replace(src, dst):\n"
                "    global _tampered\n"
                "    _orig_replace(src, dst)\n"
                "    if dst == _watch_dst and not _tampered:\n"
                "        _tampered = True\n"
                "        with open(dst, 'wb') as tf:\n"
                "            tf.write(b'CORRUPTED_AFTER_REPLACE')\n"
                "os.replace = _corrupting_replace\n"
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

        monkeypatch.setattr(render_mod, "_DIGEST_STAGE_ROOT", str(stage_b))
        with pytest.raises(render_mod.StaleDigestWriteError) as exc_verify:
            await render_mod.write_conversation_file_to_backend(
                "ws-interleave",
                rel_path,
                "NEW_V3_CONTENT_WITH_VERIFY_FAIL_" * 4,
                backend=_make_be(_tamper_after_replace_verify),
                write_guard=_make_guard(3, 3),
                date_et="2026-11-29",
            )
        assert exc_verify.value.file_dirty is True
        # Old v2 formal file MUST be restored cleanly!
        assert (ws_root / rel_path).read_text(encoding="utf-8") == v2_body
        assert [p.name for p in (ws_root / "conversations").iterdir()] == ["2026-11-29.md"]

        # 3. Post-replace stale watermark restores prior formal v2 file AND raises file_dirty=True!
        fence_root_real = render_mod._digest_fence_root()

        async def _advance_watermark_after_replace(cmd: str) -> SimpleNamespace:
            if "_publish_bytes_locked" not in cmd or "DIGEST_CHUNK_OK" in cmd:
                return await _run_real(cmd)
            argv = shlex.split(cmd)
            wrapper = (
                "import hashlib, json, os\n"
                "_orig_replace = os.replace\n"
                f"_watch_dst = {argv[3]!r}\n"
                f"_fence_root = {fence_root_real!r}\n"
                "_bumped = False\n"
                "def _stale_after_replace(src, dst):\n"
                "    global _bumped\n"
                "    _orig_replace(src, dst)\n"
                "    if dst == _watch_dst and not _bumped:\n"
                "        _bumped = True\n"
                "        key = hashlib.sha256(os.path.realpath(os.path.abspath(dst)).encode('utf-8')).hexdigest()[:24]\n"
                "        vp = os.path.join(_fence_root, key, 'ver.json')\n"
                "        with open(vp, 'w', encoding='utf-8') as vf:\n"
                "            vf.write(json.dumps({'ver': 99, 'gen': 99, 'op': 'publish', 'state': 'committed'}) + '\\n')\n"
                "os.replace = _stale_after_replace\n"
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

        with pytest.raises(render_mod.StaleDigestWriteError) as exc_stale_dirty:
            await render_mod.write_conversation_file_to_backend(
                "ws-interleave",
                rel_path,
                "NEW_V4_SUPERSEDED_AFTER_REPLACE_" * 4,
                backend=_make_be(_advance_watermark_after_replace),
                write_guard=_make_guard(4, 4),
                date_et="2026-11-29",
            )
        assert exc_stale_dirty.value.file_dirty is True
        assert (ws_root / rel_path).read_text(encoding="utf-8") == v2_body
        assert [p.name for p in (ws_root / "conversations").iterdir()] == ["2026-11-29.md"]


def test_probe_parser_rejects_abbreviated_env_file_option() -> None:
    """D9 merge review: `--env` / `--env-f` must not be accepted as abbreviations of
    `--env-file`, since the pre-scan that aborts on unreadable env files only knows the full name."""
    from scripts.dalton.ops import gws_migration_probe as probe

    parser = probe.build_parser()
    for abbreviated in ("--env", "--env-f"):
        with pytest.raises(SystemExit):
            parser.parse_args([abbreviated, "/nonexistent.env", "drain"])


@pytest.mark.asyncio
async def test_r3_render_canonical_lock_across_tmpdir_symlinks_and_cross_volume_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3 (Codex lines 13-14):
    1. Two backend processes with DIFFERENT `TMPDIR`, DIFFERENT `_DIGEST_STAGE_ROOT`, and
       addressing the SAME target via a real path vs a symlink alias MUST share ONE canonical
       lock & watermark in the fixed backend private fence directory (`_digest_fence_root`),
       preventing stale overwrites and stale resurrections after revocation remove.
    2. When NO out-of-workspace staging directory shares the target's filesystem (`st_dev`),
       publishing (both small inline AND large chunked) MUST fail immediately with
       `DIGEST_STAGE_DIR_UNAVAILABLE` without falling back to `fdir` (EXDEV) or the workspace;
       once a volume-local out-of-workspace private staging dir is configured, publishing succeeds.
    """
    import shlex
    import sys

    from ptc_agent.core.sandbox.providers.docker import DockerRuntime
    from ptc_agent.core.sandbox.ptc_sandbox import PTCSandbox
    from src.dalton.conversations import render as render_mod

    real_ws = tmp_path / "real_ws_bind"
    real_ws.mkdir(parents=True)
    alias_ws = tmp_path / "alias_ws_symlink"
    alias_ws.symlink_to(real_ws)

    fixed_fence_root = tmp_path / "fixed_backend_fence"
    stage_a = tmp_path / "stage_proc_a"
    stage_b = tmp_path / "stage_proc_b"
    tmp_a = tmp_path / "tmpdir_a"
    tmp_b = tmp_path / "tmpdir_b"
    for d in (fixed_fence_root, stage_a, stage_b, tmp_a, tmp_b):
        d.mkdir(parents=True)

    monkeypatch.setattr(render_mod, "_DIGEST_FENCE_ROOT", str(fixed_fence_root))

    upsert_spy = create_autospec(render_mod.bulk_upsert_files, return_value=None)
    del_spy = create_autospec(render_mod.delete_file_rows, return_value=None)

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

    def _docker_be(host_ws_dir: Path) -> SandboxBackend:
        rt = DockerRuntime(
            container=object(),
            runtime_id="docker-r3-alias",
            working_dir="/home/workspace",
            dev_mode=True,
            host_work_dir=str(host_ws_dir),
        )
        sb = create_autospec(PTCSandbox, instance=True)
        sb.runtime = rt
        sb.working_dir = "/home/workspace"
        sb._work_dir = "/home/workspace"
        sb.config = SimpleNamespace(
            filesystem=SimpleNamespace(allowed_directories=["/home/workspace", "/tmp"])
        )
        sb.normalize_path.side_effect = lambda p: p if p.startswith("/") else f"/home/workspace/{p.lstrip('/')}"
        return SandboxBackend(sb, "/home/workspace")

    rel_path = "conversations/2026-11-29.md"

    with (
        patch.object(render_mod, "bulk_upsert_files", upsert_spy),
        patch.object(render_mod, "delete_file_rows", del_spy),
    ):
        # --- Part 1: Different TMPDIR + symlink alias share ONE canonical lock & watermark ---
        be_real = _docker_be(real_ws)
        be_alias = _docker_be(alias_ws)

        monkeypatch.setenv("TMPDIR", str(tmp_b))
        monkeypatch.setattr(render_mod, "_DIGEST_STAGE_ROOT", str(stage_b))
        await render_mod.write_conversation_file_to_backend(
            "ws-alias-r3",
            rel_path,
            "# V2_FROM_REAL_PATH\n",
            backend=be_real,
            write_guard=_make_guard(2, 2),
            date_et="2026-11-29",
        )
        assert (real_ws / rel_path).read_text(encoding="utf-8") == "# V2_FROM_REAL_PATH\n"

        # Process A uses DIFFERENT TMPDIR, DIFFERENT stage root, AND symlink alias path ->
        # MUST hit the EXACT SAME canonical lock/watermark and reject stale v1!
        monkeypatch.setenv("TMPDIR", str(tmp_a))
        monkeypatch.setattr(render_mod, "_DIGEST_STAGE_ROOT", str(stage_a))
        with pytest.raises(render_mod.StaleDigestWriteError) as exc_stale_alias:
            await render_mod.write_conversation_file_to_backend(
                "ws-alias-r3",
                rel_path,
                "# STALE_V1_VIA_SYMLINK_AND_OTHER_TMPDIR\n",
                backend=be_alias,
                write_guard=_make_guard(1, 1),
                date_et="2026-11-29",
            )
        assert exc_stale_alias.value.file_dirty is False
        assert (real_ws / rel_path).read_text(encoding="utf-8") == "# V2_FROM_REAL_PATH\n"

        # Process B revokes & removes via symlink alias at v3 under tmp_b ->
        # Process A cannot resurrect via real path at v2 under tmp_a!
        monkeypatch.setenv("TMPDIR", str(tmp_b))
        monkeypatch.setattr(render_mod, "_DIGEST_STAGE_ROOT", str(stage_b))
        await render_mod.remove_conversation_file_from_backend(
            "ws-alias-r3",
            rel_path,
            backend=be_alias,
            write_guard=_make_guard(3, 3),
            date_et="2026-11-29",
        )
        assert not (real_ws / rel_path).exists()

        monkeypatch.setenv("TMPDIR", str(tmp_a))
        monkeypatch.setattr(render_mod, "_DIGEST_STAGE_ROOT", str(stage_a))
        with pytest.raises(render_mod.StaleDigestWriteError) as exc_resurrect:
            await render_mod.write_conversation_file_to_backend(
                "ws-alias-r3",
                rel_path,
                "# STALE_V2_RESURRECT_VIA_REAL_PATH\n",
                backend=be_real,
                write_guard=_make_guard(2, 2),
                date_et="2026-11-29",
            )
        assert exc_resurrect.value.file_dirty is False
        assert not (real_ws / rel_path).exists()
        # Only ONE lock directory was created under fixed_fence_root (zero in tmp_a/tmp_b)!
        assert len(list(fixed_fence_root.iterdir())) == 1
        assert list(tmp_a.iterdir()) == []
        assert list(tmp_b.iterdir()) == []

        # --- Part 2: Cross-filesystem workspace fails closed with DIGEST_STAGE_DIR_UNAVAILABLE ---
        xdev_ws = tmp_path / "xdev_mount_ws"
        xdev_ws.mkdir(parents=True)
        xdev_vol_stage = tmp_path / "xdev_vol_private_stage"
        xdev_vol_stage.mkdir(parents=True)
        xdev_ws_real = os.path.realpath(str(xdev_ws))
        xdev_stage_real = os.path.realpath(str(xdev_vol_stage))

        def _make_xdev_runner(allow_vol_stage: bool) -> Any:
            async def _run_xdev(cmd: str) -> SimpleNamespace:
                argv = shlex.split(cmd)
                wrapper = (
                    "import os\n"
                    "_orig_stat = os.stat\n"
                    "_orig_lstat = os.lstat\n"
                    f"_ws_r = {xdev_ws_real!r}\n"
                    f"_vol_stage_r = {xdev_stage_real!r}\n"
                    f"_allow_vol = {allow_vol_stage!r}\n"
                    "class _FakeStat:\n"
                    "    def __init__(self, st, dev):\n"
                    "        self._st = st\n"
                    "        self.st_dev = dev\n"
                    "    def __getattr__(self, name):\n"
                    "        return getattr(self._st, name)\n"
                    "def _wrap_dev(fn):\n"
                    "    def _wrapped(p, *a, **kw):\n"
                    "        st = fn(p, *a, **kw)\n"
                    "        ap = os.path.normpath(os.path.abspath(str(p)))\n"
                    "        if ap.startswith('/var/'):\n"
                    "            ap = '/private' + ap\n"
                    "        if ap == _ws_r or ap.startswith(_ws_r + os.sep):\n"
                    "            return _FakeStat(st, 999901)\n"
                    "        if _allow_vol and (ap == _vol_stage_r or ap.startswith(_vol_stage_r + os.sep)):\n"
                    "            return _FakeStat(st, 999901)\n"
                    "        return _FakeStat(st, 111101)\n"
                    "    return _wrapped\n"
                    "os.stat = _wrap_dev(_orig_stat)\n"
                    "os.lstat = _wrap_dev(_orig_lstat)\n"
                    + argv[2]
                )
                proc = await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-c",
                    wrapper,
                    *argv[3:],
                    cwd=str(xdev_ws),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                out_b, err_b = await proc.communicate()
                return SimpleNamespace(
                    exit_code=int(proc.returncode or 0),
                    output=(out_b + err_b).decode("utf-8", errors="replace"),
                )

            return _run_xdev

        def _xdev_be(allow_vol_stage: bool) -> Any:
            be = create_autospec(SandboxBackend, instance=True)
            be.normalize_path.side_effect = lambda rel: rel if rel.startswith("/") else str(xdev_ws / rel)
            be.aexecute.side_effect = _make_xdev_runner(allow_vol_stage)
            return be

        # 2a. Small inline payload on cross-volume mount WITHOUT same-fs stage dir -> fails closed!
        monkeypatch.setattr(render_mod, "_INLINE_DIGEST_B64_LIMIT", 65536)
        monkeypatch.setattr(render_mod, "_DIGEST_TARGET_STAGE_DIR", None)
        with pytest.raises(RuntimeError, match="DIGEST_STAGE_DIR_UNAVAILABLE"):
            await render_mod.write_conversation_file_to_backend(
                "ws-xdev",
                rel_path,
                "# SMALL_INLINE_XDEV\n",
                backend=_xdev_be(allow_vol_stage=False),
                write_guard=_make_guard(1, 1),
                date_et="2026-11-29",
            )
        # ZERO temp files in workspace and formal file untouched!
        assert not (xdev_ws / rel_path).exists()
        assert list((xdev_ws / "conversations").iterdir()) == []

        # 2b. Once a same-filesystem out-of-workspace staging dir is configured -> succeeds!
        monkeypatch.setattr(render_mod, "_DIGEST_TARGET_STAGE_DIR", str(xdev_vol_stage))
        await render_mod.write_conversation_file_to_backend(
            "ws-xdev",
            rel_path,
            "# SMALL_INLINE_XDEV_OK\n",
            backend=_xdev_be(allow_vol_stage=True),
            write_guard=_make_guard(1, 1),
            date_et="2026-11-29",
        )
        assert (xdev_ws / rel_path).read_text(encoding="utf-8") == "# SMALL_INLINE_XDEV_OK\n"
        assert [p.name for p in (xdev_ws / "conversations").iterdir()] == ["2026-11-29.md"]


@pytest.mark.asyncio
async def test_r4_render_fixed_fence_ignores_backend_var_dir_symlink_target_and_private_stage_subdir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4 (Codex lines 11 & 15):
    1. `_digest_fence_root()` is fixed to the backend private directory and does NOT vary
       with `DALTON_BACKEND_VAR_DIR` (or `TMPDIR`).
    2. When the target path's final component is a file symlink (`link.md -> real.md`),
       the lock key, publish, and remove ALL act on the canonical realpath (`real.md`):
       publish updates `real.md`, and remove deletes `real.md` (never leaving `real.md` behind).
    3. When `DALTON_DIGEST_TARGET_STAGE_DIR` points to a world-accessible (`0o777`) shared
       directory, publish creates and verifies a publisher-owned `0700` private subdirectory
       inside it before staging plaintext and backup; a pre-planted symlink subdir is rejected.
    """
    import shlex
    import stat as _stat
    from src.dalton.conversations import render as render_mod
    from src.ptc_agent.agent.backends.sandbox import SandboxBackend

    # --- 1. _digest_fence_root() ignores DALTON_BACKEND_VAR_DIR and TMPDIR ---
    monkeypatch.setattr(render_mod, "_DIGEST_FENCE_ROOT", None)
    monkeypatch.setenv("DALTON_BACKEND_VAR_DIR", str(tmp_path / "var_backend_a"))
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmp_a"))
    fence_a = render_mod._digest_fence_root()

    monkeypatch.setenv("DALTON_BACKEND_VAR_DIR", str(tmp_path / "var_backend_b"))
    monkeypatch.setenv("TMPDIR", str(tmp_path / "tmp_b"))
    fence_b = render_mod._digest_fence_root()

    assert fence_a == fence_b
    assert "var_backend_a" not in fence_a
    assert "var_backend_b" not in fence_a

    # --- 2. Final-component file symlink: publish & remove act on canonical realpath ---
    fixed_fence_root = tmp_path / "r4_fixed_fence"
    stage_root = tmp_path / "r4_stage_root"
    monkeypatch.setattr(render_mod, "_DIGEST_FENCE_ROOT", str(fixed_fence_root))
    monkeypatch.setattr(render_mod, "_DIGEST_STAGE_ROOT", str(stage_root))
    monkeypatch.setattr(render_mod, "_DIGEST_TARGET_STAGE_DIR", None)

    ws_dir = tmp_path / "ws_sym_file"
    (ws_dir / "conversations").mkdir(parents=True)
    real_backing = tmp_path / "real_backing_dir"
    real_backing.mkdir(parents=True)
    real_file = real_backing / "2026-11-29.real.md"
    real_file.write_text("# INITIAL_REAL\n", encoding="utf-8")
    link_file = ws_dir / "conversations" / "2026-11-29.md"
    link_file.symlink_to(real_file)

    async def _local_exec(cmd: str) -> SimpleNamespace:
        argv = shlex.split(cmd)
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            *argv[1:],
            cwd=str(ws_dir),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out_b, err_b = await proc.communicate()
        return SimpleNamespace(
            exit_code=int(proc.returncode or 0),
            output=(out_b + err_b).decode("utf-8", errors="replace"),
        )

    be = create_autospec(SandboxBackend, instance=True)
    be.normalize_path.side_effect = lambda rel: rel if rel.startswith("/") else str(ws_dir / rel)
    be.aexecute.side_effect = _local_exec

    def _guard(ver: int, gen: int) -> Any:
        g = create_autospec(render_mod.DigestWriteGuard, instance=True)
        g.expected_version = ver
        g.writer_gen = gen
        g.verify_before_file_write.return_value = None
        return g

    rel_path = "conversations/2026-11-29.md"
    with (
        patch.object(render_mod, "bulk_upsert_files", create_autospec(render_mod.bulk_upsert_files, return_value=1)),
        patch.object(render_mod, "delete_file_rows", create_autospec(render_mod.delete_file_rows, return_value=1)),
    ):
        await render_mod.write_conversation_file_to_backend(
            "ws-sym",
            rel_path,
            "# UPDATED_VIA_SYMLINK\n",
            backend=be,
            write_guard=_guard(1, 1),
            date_et="2026-11-29",
        )
        # Publish updated the canonical real file while preserving the symlink!
        assert link_file.is_symlink()
        assert real_file.read_text(encoding="utf-8") == "# UPDATED_VIA_SYMLINK\n"
        assert link_file.read_text(encoding="utf-8") == "# UPDATED_VIA_SYMLINK\n"

        # Remove via symlink MUST unlink the canonical real file (never leaving real_file behind)!
        await render_mod.remove_conversation_file_from_backend(
            "ws-sym",
            rel_path,
            backend=be,
            write_guard=_guard(2, 2),
            date_et="2026-11-29",
        )
        assert not real_file.exists()
        assert not link_file.exists()
        assert len(list(fixed_fence_root.iterdir())) == 1

        # --- 3. Shared 0777 staging dir uses a verified 0700 private subdirectory ---
        shared_dir = tmp_path / "shared_tmp_like"
        shared_dir.mkdir(mode=0o777)
        os.chmod(shared_dir, 0o777)
        assert (_stat.S_IMODE(os.lstat(shared_dir).st_mode) & 0o077) != 0

        ws_priv = tmp_path / "ws_priv_stage"
        (ws_priv / "conversations").mkdir(parents=True)
        be_priv = create_autospec(SandboxBackend, instance=True)
        be_priv.normalize_path.side_effect = lambda rel: rel if rel.startswith("/") else str(ws_priv / rel)

        observed_stage_parents: list[str] = []

        async def _observe_stage_exec(cmd: str) -> SimpleNamespace:
            argv = shlex.split(cmd)
            spy_prefix = (
                "import os\n"
                "_orig_replace = os.replace\n"
                "def _spy_replace(src, dst):\n"
                "    if '.pub.' in os.path.basename(str(src)):\n"
                "        sys.stderr.write('STAGE_PARENT=' + os.path.dirname(str(src)) + '\\n')\n"
                "    return _orig_replace(src, dst)\n"
                "os.replace = _spy_replace\n"
            )
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-c",
                "import sys\n" + spy_prefix + argv[2],
                *argv[3:],
                cwd=str(ws_priv),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out_b, err_b = await proc.communicate()
            text = (out_b + err_b).decode("utf-8", errors="replace")
            for line in text.splitlines():
                if line.startswith("STAGE_PARENT="):
                    observed_stage_parents.append(line.split("=", 1)[1].strip())
            return SimpleNamespace(exit_code=int(proc.returncode or 0), output=text)

        be_priv.aexecute.side_effect = _observe_stage_exec
        monkeypatch.setattr(render_mod, "_DIGEST_TARGET_STAGE_DIR", str(shared_dir))

        await render_mod.write_conversation_file_to_backend(
            "ws-priv",
            rel_path,
            "# PRIVATE_STAGED_DIGEST\n",
            backend=be_priv,
            write_guard=_guard(1, 1),
            date_et="2026-11-29",
        )
        assert len(observed_stage_parents) == 1
        used_stage_dir = Path(observed_stage_parents[0])
        uid = os.getuid()
        assert used_stage_dir.resolve() == (shared_dir / f".dalton-digest-stage-{uid}").resolve()
        assert used_stage_dir.resolve() != shared_dir.resolve()
        lst = os.lstat(used_stage_dir)
        assert _stat.S_ISDIR(lst.st_mode) and not _stat.S_ISLNK(lst.st_mode)
        assert _stat.S_IMODE(lst.st_mode) == 0o700
        assert (ws_priv / rel_path).read_text(encoding="utf-8") == "# PRIVATE_STAGED_DIGEST\n"

        # Pre-planted symlink at `.dalton-digest-stage-<uid>` MUST be rejected!
        evil_shared = tmp_path / "evil_shared_dir"
        evil_shared.mkdir(mode=0o777)
        attacker_dir = tmp_path / "attacker_target"
        attacker_dir.mkdir(mode=0o777)
        (evil_shared / f".dalton-digest-stage-{uid}").symlink_to(attacker_dir)

        observed_stage_parents.clear()
        monkeypatch.setattr(render_mod, "_DIGEST_TARGET_STAGE_DIR", str(evil_shared))
        await render_mod.write_conversation_file_to_backend(
            "ws-priv",
            rel_path,
            "# REJECT_SYMLINK_STAGE\n",
            backend=be_priv,
            write_guard=_guard(2, 2),
            date_et="2026-11-29",
        )
        assert len(observed_stage_parents) == 1
        assert Path(observed_stage_parents[0]).resolve() != attacker_dir.resolve()
        assert list(attacker_dir.iterdir()) == []
