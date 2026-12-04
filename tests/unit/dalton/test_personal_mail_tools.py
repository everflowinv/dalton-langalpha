"""Unit tests for personal Gmail client, ``dalton_mail`` tool, guard automation paths, and redaction.

All test doubles strictly use ``unittest.mock.create_autospec``.
"""

from __future__ import annotations

import asyncio
import base64
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from typing import Any
from unittest.mock import create_autospec, patch
from uuid import uuid4

import httpx
import psycopg
import pytest

from src.config.core import clear_config_cache
from src.dalton import access_tiers as access_tiers_mod
from src.dalton import capabilities as capabilities_mod
from src.dalton.capabilities import CapabilityId
from src.dalton.database import user_integrations as db_mod
from src.dalton.database.user_integrations import IntegrationRow, IntegrationStatus
from src.dalton.integrations import google_mail as gm_mod
from src.dalton.integrations.constants import (
    FEISHU_MAIL_READONLY_SCOPES,
    GOOGLE_GMAIL_MIN_SCOPES,
)
from src.dalton.integrations.feishu_mail import (
    FeishuMailAPIError,
    FeishuPersonalMailClientProtocol,
)
from src.dalton.integrations.google_mail import (
    GmailAPIError,
    GmailPersonalMailClient,
    GmailPersonalMailClientProtocol,
)
from src.dalton.integrations.lock_guard import (
    advisory_lock_http_guard,
    track_advisory_lock,
)
from src.dalton.services import personal_integration_guard as guard_mod
from src.dalton.services import user_integrations_oauth as oauth_mod
from src.dalton.services.personal_integration_guard import (
    NON_PRIVATE_SURFACE_GUIDE_MAIL,
    PersonalSurfaceDeniedError,
    PersonalSurfaceVerificationResult,
    verify_personal_integration_surface,
)
from src.dalton.services.personal_integration_trace import (
    REDACTED_PERSONAL_INTEGRATION_PLACEHOLDER,
    is_personal_integration_tool,
    redact_personal_tool_args,
)
from src.dalton.services.user_integrations_oauth import (
    FreshAccessToken,
    IntegrationNeedsReauthError,
    MissingRequiredScopesError,
)
from src.dalton.settings import get_dalton_config
from src.dalton.tools import build_dalton_tools
from src.dalton.tools import mail_tools as mail_tools_mod
from src.dalton.tools.mail_tools import create_mail_tools


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _json_response(status_code: int, payload: dict[str, Any]) -> httpx.Response:
    return httpx.Response(status_code=status_code, json=payload)


def _tool_payload(cmd: Any) -> dict[str, Any]:
    msg = cmd.update["messages"][0]
    assert msg.name == "dalton_mail"
    return json.loads(msg.content)


def _sample_conn(
    *,
    user_id: str = "user-1",
    provider: str = "feishu",
    service: str = "mail",
    status: IntegrationStatus = IntegrationStatus.CONNECTED,
    email: str = "alice@example.com",
    auth_epoch: int = 3,
) -> IntegrationRow:
    now = datetime.now(UTC)
    return IntegrationRow(
        user_id=user_id,
        provider=provider,
        service=service,
        oauth_client_id="client-id-1",
        provider_account_id=f"acct-{provider}-1",
        provider_union_id=None,
        provider_email=email,
        granted_scopes=(
            " ".join(GOOGLE_GMAIL_MIN_SCOPES)
            if provider == "google"
            else " ".join(FEISHU_MAIL_READONLY_SCOPES)
        ),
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
        preferences={},
        has_access_token=True,
        has_refresh_token=True,
        created_at=now,
        updated_at=now,
    )


def _sample_token(
    *,
    provider: str = "feishu",
    auth_epoch: int = 3,
    access_token: str | None = None,
) -> FreshAccessToken:
    return FreshAccessToken(
        access_token=access_token or f"secret-bearer-tok-{provider}-999",
        provider=provider,
        service="mail",
        oauth_client_id="client-id-1",
        provider_account_id=f"acct-{provider}-1",
        auth_epoch=auth_epoch,
        token_generation=1,
        granted_scopes=(
            " ".join(GOOGLE_GMAIL_MIN_SCOPES)
            if provider == "google"
            else " ".join(FEISHU_MAIL_READONLY_SCOPES)
        ),
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )


def _make_autospec_db_conn(sql_router: Any) -> Any:
    """Create a ``create_autospec(psycopg.AsyncConnection)`` double backed by ``sql_router``."""
    state: dict[str, Any] = {"last_row": None}

    async def _execute(sql: str, params: Any = None) -> None:
        state["last_row"] = sql_router(sql, params)

    async def _fetchone() -> Any:
        return state["last_row"]

    cur = create_autospec(psycopg.AsyncCursor, instance=True)
    cur.execute.side_effect = _execute
    cur.fetchone.side_effect = _fetchone
    cur.__aenter__.return_value = cur
    cur.__aexit__.return_value = None

    conn = create_autospec(psycopg.AsyncConnection, instance=True)
    conn.cursor.return_value = cur

    @asynccontextmanager
    async def _tx() -> Any:
        yield

    conn.transaction.side_effect = _tx
    return conn


def _make_raw_eml(
    *,
    sender: str,
    subject: str,
    plain_body: str = "",
    html_body: str = "",
    to: str = "alice@example.com",
    cc: str = "",
    x_original_from: str = "",
    charset: str = "utf-8",
    attachment: tuple[str, bytes, str, str] | None = None,
) -> str:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = to
    if cc:
        msg["Cc"] = cc
    if x_original_from:
        msg["X-Original-From"] = x_original_from
    msg["Subject"] = subject
    if plain_body and html_body:
        msg.set_content(plain_body, subtype="plain", charset=charset)
        msg.add_alternative(html_body, subtype="html", charset=charset)
    elif html_body:
        msg.set_content(html_body, subtype="html", charset=charset)
    else:
        msg.set_content(plain_body, subtype="plain", charset=charset)
    if attachment is not None:
        fname, content, maintype, subtype = attachment
        msg.add_attachment(content, maintype=maintype, subtype=subtype, filename=fname)
    return _b64url(msg.as_bytes())


def _enable_mail_caps(
    monkeypatch: pytest.MonkeyPatch,
    *,
    feishu: bool = True,
    google: bool = True,
) -> None:
    caps: set[CapabilityId] = set()
    if feishu:
        caps.add(CapabilityId.FEISHU_MAIL)
    if google:
        caps.add(CapabilityId.GOOGLE_GMAIL)
    monkeypatch.setattr(
        mail_tools_mod,
        "effective_capabilities",
        create_autospec(capabilities_mod.effective_capabilities, return_value=frozenset(caps)),
    )


def _wire_mail_tool_common(
    monkeypatch: pytest.MonkeyPatch,
    *,
    conns: list[IntegrationRow],
    tokens_by_provider: dict[str, FreshAccessToken] | None = None,
    internal_ok: bool = True,
    surface_ok: bool = True,
    first_touch_notice: str | None = None,
) -> dict[str, Any]:
    is_internal_spy = create_autospec(
        access_tiers_mod.is_internal_or_admin, return_value=internal_ok
    )
    list_conns_spy = create_autospec(db_mod.list_user_connections, return_value=conns)
    monkeypatch.setattr(mail_tools_mod, "is_internal_or_admin", is_internal_spy)
    monkeypatch.setattr(mail_tools_mod.db, "list_user_connections", list_conns_spy)

    async def _fake_token(
        user_id: str,
        provider: str,
        service: str,
        **kwargs: Any,
    ) -> FreshAccessToken:
        _ = user_id, service, kwargs
        assert tokens_by_provider is not None and provider in tokens_by_provider
        return tokens_by_provider[provider]

    token_spy = create_autospec(
        oauth_mod.ensure_fresh_access_token, side_effect=_fake_token
    )
    monkeypatch.setattr(mail_tools_mod, "ensure_fresh_access_token", token_spy)

    async def _fake_surface(config: Any, **kwargs: Any) -> PersonalSurfaceVerificationResult:
        _ = kwargs
        cfg = (config or {}).get("configurable") or {}
        return PersonalSurfaceVerificationResult(
            caller_user_id=str(cfg.get("user_id") or "user-1"),
            workspace_id=str(cfg.get("workspace_id") or uuid4()),
            thread_id=str(cfg.get("thread_id") or uuid4()),
            response_id=str(cfg.get("run_id") or uuid4()),
            turn_index=0,
            is_first_touch=bool(first_touch_notice),
            first_touch_notice=first_touch_notice,
        )

    surface_spy = create_autospec(
        guard_mod.verify_personal_integration_surface,
        side_effect=_fake_surface if surface_ok else PersonalSurfaceDeniedError(
            "non_private_surface", NON_PRIVATE_SURFACE_GUIDE_MAIL
        ),
    )
    monkeypatch.setattr(mail_tools_mod, "verify_personal_integration_surface", surface_spy)

    notice_spy = create_autospec(
        guard_mod.claim_first_touch_notice_if_needed,
        return_value=first_touch_notice,
    )
    monkeypatch.setattr(mail_tools_mod, "claim_first_touch_notice_if_needed", notice_spy)

    return {
        "is_internal": is_internal_spy,
        "list_conns": list_conns_spy,
        "token": token_spy,
        "surface": surface_spy,
        "notice": notice_spy,
    }


# ===========================================================================
# 1. Personal Gmail client unit tests (GmailPersonalMailClient)
# ===========================================================================


@pytest.mark.asyncio
async def test_gmail_personal_mail_client_readonly_locked_me_mime_and_error_redaction() -> None:
    for forbidden in ("send", "send_message", "create_draft", "delete_message", "modify_message"):
        assert not hasattr(GmailPersonalMailClient, forbidden)

    http_client = create_autospec(httpx.AsyncClient, instance=True)
    seen_calls: list[tuple[str, str, Any, Any]] = []

    encoded_subject = "=?UTF-8?B?" + base64.b64encode("【路演】AI 算力会议".encode()).decode("ascii") + "?="
    encoded_from = "=?UTF-8?B?" + base64.b64encode("卖方研究".encode()).decode("ascii") + "?= <sales@broker.example>"
    plain_b64 = _b64url("请准时参会，会议链接：https://zoom.example/j/123。".encode())
    html_b64 = _b64url(
        (
            '<html><head><style>.x{color:red}</style></head><body>'
            '<p>点击 <a href="https://meeting.tencent.com/dm/abc?id=1&amp;pwd=99">加入会议</a></p>'
            '<p><a href="https://broker.example/unsubscribe?u=1&amp;t=2">退订</a></p>'
            '<p><a href="mailto:sales@broker.example">联系我们</a></p>'
            "</body></html>"
        ).encode()
    )

    async def _fake_request(method: str, url: str, **kwargs: Any) -> httpx.Response:
        seen_calls.append((method, url, kwargs.get("params"), kwargs.get("headers")))
        if url == "https://gmail.googleapis.com/gmail/v1/users/me/labels":
            return _json_response(
                200,
                {
                    "labels": [
                        {"id": "INBOX", "name": "INBOX", "type": "system"},
                        {"id": "Label_42", "name": "Vendor", "type": "user"},
                    ]
                },
            )
        if url == "https://gmail.googleapis.com/gmail/v1/users/me/messages":
            return _json_response(
                200,
                {
                    "messages": [{"id": "gm-1", "threadId": "gt-1"}],
                    "nextPageToken": "p-next",
                    "resultSizeEstimate": 1,
                },
            )
        if url == "https://gmail.googleapis.com/gmail/v1/users/me/messages/gm-1":
            return _json_response(
                200,
                {
                    "id": "gm-1",
                    "threadId": "gt-1",
                    "labelIds": ["INBOX", "Label_42"],
                    "internalDate": "1733299200000",
                    "payload": {
                        "mimeType": "multipart/mixed",
                        "headers": [
                            {"name": "From", "value": encoded_from},
                            {"name": "Subject", "value": encoded_subject},
                            {"name": "To", "value": "alice@example.com"},
                            {"name": "Cc", "value": "bob@example.com"},
                        ],
                        "parts": [
                            {
                                "mimeType": "multipart/alternative",
                                "parts": [
                                    {
                                        "mimeType": "text/plain",
                                        "headers": [{"name": "Content-Type", "value": "text/plain; charset=UTF-8"}],
                                        "body": {"data": plain_b64},
                                    },
                                    {
                                        "mimeType": "text/html",
                                        "headers": [{"name": "Content-Type", "value": "text/html; charset=UTF-8"}],
                                        "body": {"data": html_b64},
                                    },
                                ],
                            },
                            {
                                "mimeType": "application/pdf",
                                "filename": "deck.pdf",
                                "body": {"attachmentId": "att-1"},
                            },
                        ],
                    },
                },
            )
        if url == "https://gmail.googleapis.com/gmail/v1/users/me/messages/gm-err":
            return _json_response(
                403,
                {
                    "error": {
                        "code": 403,
                        "message": "SECRET_BODY_DO_NOT_LEAK",
                        "errors": [{"reason": "insufficientPermissions"}],
                    }
                },
            )
        raise AssertionError(f"Unexpected URL: {url}")

    http_client.request.side_effect = _fake_request
    client = GmailPersonalMailClient(http_client=http_client)

    labels = await client.list_labels(access_token="secret-gmail-tok-abc")
    assert labels == [
        {"id": "INBOX", "name": "INBOX", "type": "system"},
        {"id": "Label_42", "name": "Vendor", "type": "user"},
    ]

    listed = await client.list_messages(
        access_token="secret-gmail-tok-abc",
        query='from:"sales@broker.example"',
        label_ids=["Label_42"],
        max_results=10,
    )
    assert listed["items"] == ["gm-1"]
    assert listed["has_more"] is True
    assert listed["next_page_token"] == "p-next"
    assert ("q", 'from:"sales@broker.example"') in seen_calls[-1][2]
    assert ("labelIds", "Label_42") in seen_calls[-1][2]

    msg = await client.get_message(
        access_token="secret-gmail-tok-abc",
        message_id="gm-1",
        format="full",
    )
    assert msg["message_id"] == "gm-1"
    assert msg["subject"] == "【路演】AI 算力会议"
    assert msg["sender"] == "卖方研究 <sales@broker.example>"
    assert msg["sender_email"] == "sales@broker.example"
    assert msg["to"] == ["alice@example.com"]
    assert msg["cc"] == ["bob@example.com"]
    assert msg["attachments"] == [{"filename": "deck.pdf", "mime_type": "application/pdf"}]
    assert "https://meeting.tencent.com/dm/abc?id=1&pwd=99" in msg["links"]
    assert "https://broker.example/unsubscribe?u=1&t=2" in msg["links"]
    assert "https://zoom.example/j/123" in msg["links"]
    assert all(u.startswith(("http://", "https://")) for u in msg["links"])

    # Error message never embeds token or raw upstream error message body
    with pytest.raises(GmailAPIError) as err_info:
        await client.get_message(access_token="secret-gmail-tok-abc", message_id="gm-err")
    assert err_info.value.is_scope_denied is True
    assert "secret-gmail-tok-abc" not in str(err_info.value)
    assert "SECRET_BODY_DO_NOT_LEAK" not in str(err_info.value)

    # Path traversal blocked
    with pytest.raises(ValueError, match="disallowed path characters"):
        await client.get_message(access_token="secret-gmail-tok-abc", message_id="../other")

    # Advisory lock guard enforced
    with (
        advisory_lock_http_guard(True),
        track_advisory_lock("refresh", 42),
        pytest.raises(RuntimeError, match="advisory lock"),
    ):
        await client.list_labels(access_token="secret-gmail-tok-abc")


@pytest.mark.asyncio
async def test_get_personal_gmail_token_delegates_to_ensure_fresh_access_token() -> None:
    fresh = _sample_token(provider="google")
    ensure_spy = create_autospec(oauth_mod.ensure_fresh_access_token, return_value=fresh)
    with patch.object(gm_mod, "ensure_fresh_access_token", ensure_spy):
        out = await gm_mod.get_personal_gmail_token("user-1", min_remaining_seconds=900)
    assert out is fresh
    ensure_spy.assert_awaited_once_with(
        "user-1",
        "google",
        "mail",
        required_scopes=GOOGLE_GMAIL_MIN_SCOPES,
        min_remaining_seconds=900,
        force_refresh=False,
        google_client=None,
    )


# ===========================================================================
# 2. dalton_mail actions: Feishu Vendor roadshow automation, 100-cap, Gmail native search, read_message, auto
# ===========================================================================


@pytest.mark.asyncio
async def test_dalton_mail_feishu_vendor_folder_automation_stops_on_3_older_and_preserves_raw_links(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_mail_caps(monkeypatch, feishu=True, google=False)
    tok = _sample_token(provider="feishu")
    _wire_mail_tool_common(
        monkeypatch,
        conns=[_sample_conn(provider="feishu")],
        tokens_by_provider={"feishu": tok},
        first_touch_notice="提示：本对话已接入个人日历/邮箱私密数据",
    )

    f_cli = create_autospec(FeishuPersonalMailClientProtocol, instance=True)
    f_cli.list_folders.return_value = [
        {"id": "INBOX", "name": "Inbox", "parent_folder_id": None},
        {"id": "fld-vendor", "name": "Vendor", "parent_folder_id": None},
    ]

    # Page 1 has 1 matched roadshow email (in window), 1 non-matching sender, and 3 older messages (< since)
    # Page 2 should NEVER be requested because 3 consecutive older messages trigger early stop!
    in_window_ts = int(datetime(2026, 12, 4, 8, 15, 30, tzinfo=UTC).timestamp() * 1000)
    older_ts = int(datetime(2026, 12, 1, 10, 0, 0, tzinfo=UTC).timestamp() * 1000)

    f_cli.list_messages.side_effect = [
        {
            "items": ["m-hit", "m-other", "m-old-1", "m-old-2", "m-old-3"],
            "has_more": True,
            "page_token": "page-2-should-not-fetch",
        }
    ]

    hit_eml = _make_raw_eml(
        sender="Meritco Forum <forum@research.meritco-group.com>",
        subject="【明日路演汇总】半导体与算力电话会",
        plain_body="1. 半导体设备交流会 时间：12月5日 10:00",
        html_body=(
            '<p>1. 半导体设备交流会 <a href="https://meeting.tencent.com/dm/xxxx?code=1&amp;ref=2">参会链接</a></p>'
            '<p><a href="https://research.meritco-group.com/unsubscribe?id=99">退订邮件</a></p>'
        ),
        charset="gb18030",
    )
    other_eml = _make_raw_eml(
        sender="Newsletter <news@other.com>",
        subject="无关周报",
        plain_body="无关内容",
    )
    old_eml = _make_raw_eml(
        sender="Meritco Forum <forum@research.meritco-group.com>",
        subject="旧会议",
        plain_body="旧内容",
    )

    msg_map = {
        "m-hit": {"message_id": "m-hit", "internal_date_ms": in_window_ts, "raw": hit_eml},
        "m-other": {"message_id": "m-other", "internal_date_ms": in_window_ts - 1000, "raw": other_eml},
        "m-old-1": {"message_id": "m-old-1", "internal_date_ms": older_ts, "raw": old_eml},
        "m-old-2": {"message_id": "m-old-2", "internal_date_ms": older_ts - 1000, "raw": old_eml},
        "m-old-3": {"message_id": "m-old-3", "internal_date_ms": older_ts - 2000, "raw": old_eml},
    }
    f_cli.get_message.side_effect = lambda *, access_token, message_id: msg_map[message_id]

    tool_obj = create_mail_tools(feishu_client=f_cli)[0]
    auto_cfg = {
        "configurable": {
            "user_id": "user-1",
            "workspace_id": str(uuid4()),
            "thread_id": str(uuid4()),
            "run_id": str(uuid4()),
            "timezone": "Asia/Shanghai",
            "turn_origin_automation_id": str(uuid4()),
            "automation_execution_id": str(uuid4()),
            "unwatched": True,
        }
    }

    cmd = await tool_obj.coroutine(
        action="search_messages",
        provider="auto",
        folder="Vendor",
        sender="forum@research.meritco-group.com",
        since="2026-12-03",
        config=auto_cfg,
        tool_call_id="tc-feishu-vendor",
    )
    payload = _tool_payload(cmd)

    assert payload["ok"] is True
    assert payload["provider"] == "feishu"
    assert payload["folder"] == {"id": "fld-vendor", "name": "Vendor"}
    assert payload["count"] == 1
    assert payload["scanned_count"] == 5
    assert payload["scan_truncated"] is False
    assert payload["first_touch_notice"] == "提示：本对话已接入个人日历/邮箱私密数据"

    item = payload["messages"][0]
    assert item["message_id"] == "m-hit"
    assert item["sender_email"] == "forum@research.meritco-group.com"
    assert item["subject"] == "【明日路演汇总】半导体与算力电话会"
    assert item["received_at"].endswith("+08:00")
    assert "半导体设备交流会" in item["body_text"]
    assert "https://meeting.tencent.com/dm/xxxx?code=1&ref=2" in item["links"]
    assert "https://research.meritco-group.com/unsubscribe?id=99" in item["links"]

    # Verified early stop: list_messages called only once, never fetched page 2
    assert f_cli.list_messages.await_count == 1
    assert f_cli.list_messages.await_args.kwargs["folder_id"] == "fld-vendor"
    # Zero token leakage in output
    assert tok.access_token not in json.dumps(payload, ensure_ascii=False)


@pytest.mark.asyncio
async def test_dalton_mail_feishu_scan_cap_100_and_skips_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_mail_caps(monkeypatch, feishu=True, google=False)
    _wire_mail_tool_common(
        monkeypatch,
        conns=[_sample_conn(provider="feishu")],
        tokens_by_provider={"feishu": _sample_token(provider="feishu")},
    )

    f_cli = create_autospec(FeishuPersonalMailClientProtocol, instance=True)
    # 6 pages x 20 = 120 messages, all within window, none matching sender filter
    pages = [
        {
            "items": [f"m-{p}-{i}" for i in range(20)],
            "has_more": p < 5,
            "page_token": f"tok-{p + 1}" if p < 5 else None,
        }
        for p in range(6)
    ]
    f_cli.list_messages.side_effect = pages

    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    base_eml = _make_raw_eml(sender="other@example.com", subject="Noise", plain_body="body")

    async def _fake_get(*, access_token: str, message_id: str) -> dict[str, Any]:
        _ = access_token
        if message_id == "m-0-3":
            raise FeishuMailAPIError("Not found", status_code=404)
        return {"message_id": message_id, "internal_date_ms": now_ms, "raw": base_eml}

    f_cli.get_message.side_effect = _fake_get

    tool_obj = create_mail_tools(feishu_client=f_cli)[0]
    cfg = {
        "configurable": {
            "user_id": "user-1",
            "workspace_id": str(uuid4()),
            "thread_id": str(uuid4()),
            "run_id": str(uuid4()),
        }
    }
    cmd = await tool_obj.coroutine(
        action="search_messages",
        provider="feishu",
        sender="rare@vendor.com",
        config=cfg,
        tool_call_id="tc-feishu-cap",
    )
    payload = _tool_payload(cmd)

    assert payload["ok"] is True
    assert payload["scanned_count"] == 100
    assert payload["scan_truncated"] is True
    assert "100" in payload["truncation_notice"]
    assert payload["count"] == 0
    # Default folder "INBOX" skips list_folders call
    assert f_cli.list_folders.await_count == 0
    # Exactly 5 pages x 20 = 100 scanned (6th page never called)
    assert f_cli.list_messages.await_count == 5


@pytest.mark.asyncio
async def test_dalton_mail_feishu_retries_rate_limited_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Feishu throttles per-user mail reads with code 99991400; a throttled read is retried, not surfaced."""
    _enable_mail_caps(monkeypatch, feishu=True, google=False)
    _wire_mail_tool_common(
        monkeypatch,
        conns=[_sample_conn(provider="feishu")],
        tokens_by_provider={"feishu": _sample_token(provider="feishu")},
    )
    f_cli = create_autospec(FeishuPersonalMailClientProtocol, instance=True)
    f_cli.list_messages.side_effect = [{"items": ["m-1", "m-2"], "has_more": False, "page_token": None}]
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    eml = _make_raw_eml(sender="forum@research.meritco-group.com", subject="Meeting", plain_body="body")
    calls: dict[str, int] = {}

    async def _fake_get(*, access_token: str, message_id: str) -> dict[str, Any]:
        _ = access_token
        calls[message_id] = calls.get(message_id, 0) + 1
        if calls[message_id] == 1:
            raise FeishuMailAPIError("rate limited", status_code=400, code=99991400)
        return {"message_id": message_id, "internal_date_ms": now_ms, "raw": eml}

    f_cli.get_message.side_effect = _fake_get
    monkeypatch.setattr("src.dalton.tools.mail_tools.asyncio.sleep", create_autospec(asyncio.sleep))
    tool_obj = create_mail_tools(feishu_client=f_cli)[0]
    cfg = {"configurable": {"user_id": "user-1", "workspace_id": str(uuid4()), "thread_id": str(uuid4()), "run_id": str(uuid4())}}
    cmd = await tool_obj.coroutine(
        action="search_messages",
        provider="feishu",
        sender="forum@research.meritco-group.com",
        config=cfg,
        tool_call_id="tc-feishu-rate",
    )
    payload = _tool_payload(cmd)
    assert payload["ok"] is True
    assert payload["count"] == 2
    assert calls == {"m-1": 2, "m-2": 2}


@pytest.mark.asyncio
async def test_dalton_mail_google_native_search_truncates_body_keeps_post_clip_links_and_read_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_mail_caps(monkeypatch, feishu=False, google=True)
    _wire_mail_tool_common(
        monkeypatch,
        conns=[_sample_conn(provider="google")],
        tokens_by_provider={"google": _sample_token(provider="google")},
    )

    g_cli = create_autospec(GmailPersonalMailClientProtocol, instance=True)
    g_cli.list_labels.return_value = [
        {"id": "INBOX", "name": "INBOX", "type": "system"},
        {"id": "Label_Vendor", "name": "Vendor", "type": "user"},
    ]
    g_cli.list_messages.return_value = {
        "items": ["gm-long"],
        "next_page_token": None,
        "has_more": False,
        "result_size_estimate": 1,
    }

    long_prefix = "A" * 2500
    long_plain = f"{long_prefix}\n会议尾注"
    long_html = (
        f"<div>{long_prefix}</div>"
        '<p><a href="https://meet.google.com/xyz-123?authuser=0&amp;hs=122">Join Google Meet</a></p>'
    )
    msg_ts = int(datetime(2026, 12, 4, 6, 0, 0, tzinfo=UTC).timestamp() * 1000)

    normalized_long = {
        "message_id": "gm-long",
        "provider": "google",
        "sender": "Analyst <analyst@vendor.com>",
        "sender_email": "analyst@vendor.com",
        "sender_candidates": ["Analyst <analyst@vendor.com>", "analyst@vendor.com"],
        "subject": "Weekly Semiconductor Call",
        "internal_date_ms": msg_ts,
        "to": ["alice@example.com"],
        "cc": ["team@example.com"],
        "attachments": [{"filename": "model.xlsx", "mime_type": "application/vnd.ms-excel"}],
        "body_plain_text": long_plain,
        "body_html": long_html,
    }
    g_cli.get_message.return_value = normalized_long

    tool_obj = create_mail_tools(google_client=g_cli)[0]
    cfg = {
        "configurable": {
            "user_id": "user-1",
            "workspace_id": str(uuid4()),
            "thread_id": str(uuid4()),
            "run_id": str(uuid4()),
            "timezone": "Asia/Shanghai",
        }
    }

    search_cmd = await tool_obj.coroutine(
        action="search_messages",
        provider="auto",
        folder="Vendor",
        sender="vendor.com",
        subject_contains="Semiconductor",
        since="2026-12-04",
        until="2026-12-04",
        limit=5,
        config=cfg,
        tool_call_id="tc-gmail-search",
    )
    search_payload = _tool_payload(search_cmd)

    assert search_payload["ok"] is True
    assert search_payload["provider"] == "google"
    assert search_payload["folder"] == {"id": "Label_Vendor", "name": "Vendor"}
    assert search_payload["count"] == 1

    # Verify native Gmail q and labelIds were passed
    list_kwargs = g_cli.list_messages.await_args.kwargs
    assert list_kwargs["label_ids"] == ["Label_Vendor"]
    assert 'from:"vendor.com"' in list_kwargs["query"]
    assert 'subject:"Semiconductor"' in list_kwargs["query"]
    assert "after:" in list_kwargs["query"]
    assert "before:" in list_kwargs["query"]

    msg_item = search_payload["messages"][0]
    assert msg_item["body_truncated"] is True
    assert len(msg_item["body_text"]) == 2000
    # Link located AFTER char 2,000 is still preserved in links!
    assert "https://meet.google.com/xyz-123?authuser=0&hs=122" in msg_item["links"]

    # Now fetch full message with read_message
    read_cmd = await tool_obj.coroutine(
        action="read_message",
        provider="google",
        message_id="gm-long",
        config=cfg,
        tool_call_id="tc-gmail-read",
    )
    read_payload = _tool_payload(read_cmd)
    assert read_payload["ok"] is True
    full_msg = read_payload["message"]
    assert full_msg["body_truncated"] is False
    assert len(full_msg["body_text"]) > 2500
    assert full_msg["to"] == ["alice@example.com"]
    assert full_msg["cc"] == ["team@example.com"]
    assert full_msg["attachments"] == [
        {"filename": "model.xlsx", "mime_type": "application/vnd.ms-excel"}
    ]
    assert "https://meet.google.com/xyz-123?authuser=0&hs=122" in full_msg["links"]


@pytest.mark.asyncio
async def test_dalton_mail_dual_provider_auto_merges_list_folders_and_prompts_choice_for_search_and_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_mail_caps(monkeypatch, feishu=True, google=True)
    _wire_mail_tool_common(
        monkeypatch,
        conns=[
            _sample_conn(provider="feishu"),
            _sample_conn(provider="google"),
        ],
        tokens_by_provider={
            "feishu": _sample_token(provider="feishu"),
            "google": _sample_token(provider="google"),
        },
    )

    f_cli = create_autospec(FeishuPersonalMailClientProtocol, instance=True)
    f_cli.list_folders.return_value = [{"id": "INBOX", "name": "Inbox", "parent_folder_id": None}]
    g_cli = create_autospec(GmailPersonalMailClientProtocol, instance=True)
    g_cli.list_labels.return_value = [{"id": "INBOX", "name": "INBOX", "type": "system"}]

    tool_obj = create_mail_tools(feishu_client=f_cli, google_client=g_cli)[0]
    cfg = {
        "configurable": {
            "user_id": "user-1",
            "workspace_id": str(uuid4()),
            "thread_id": str(uuid4()),
            "run_id": str(uuid4()),
        }
    }

    folders_cmd = await tool_obj.coroutine(
        action="list_folders",
        provider="auto",
        config=cfg,
        tool_call_id="tc-dual-folders",
    )
    folders_payload = _tool_payload(folders_cmd)
    assert folders_payload["ok"] is True
    assert folders_payload["providers"] == ["feishu", "google"]
    assert folders_payload["count"] == 2
    assert {f["provider"] for f in folders_payload["folders"]} == {"feishu", "google"}

    search_cmd = await tool_obj.coroutine(
        action="search_messages",
        provider="auto",
        config=cfg,
        tool_call_id="tc-dual-search",
    )
    search_payload = _tool_payload(search_cmd)
    assert search_payload["ok"] is False
    assert search_payload["needs_provider_choice"] is True
    assert search_payload["available_providers"] == ["feishu", "google"]

    read_cmd = await tool_obj.coroutine(
        action="read_message",
        provider="auto",
        message_id="m-1",
        config=cfg,
        tool_call_id="tc-dual-read",
    )
    read_payload = _tool_payload(read_cmd)
    assert read_payload["ok"] is False
    assert read_payload["needs_provider_choice"] is True
    assert read_payload["available_providers"] == ["feishu", "google"]


# ===========================================================================
# 3. Capability mounting, runtime access gates, automation private-surface paths & redaction
# ===========================================================================


def test_dalton_mail_mounting_gates_for_core_capabilities_roles_and_external_tier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _reset_env(**env: str) -> None:
        for var in (
            "APP_ENV",
            "DALTON_PROFILE",
            "DALTON_CAP_FEISHU_MAIL",
            "DALTON_CAP_GOOGLE_GMAIL",
            "DALTON_ENABLED",
        ):
            monkeypatch.delenv(var, raising=False)
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        clear_config_cache()
        get_dalton_config.cache_clear()

    # Core default: both mail capabilities are False -> dalton_mail NOT mounted
    _reset_env(DALTON_PROFILE="core", DALTON_ENABLED="true")
    for role in ("chief_of_staff", "analyst"):
        names = [t.name for t in build_dalton_tools(role, user_tier="internal")]
        assert "dalton_mail" not in names

    # Core + FEISHU_MAIL enabled: mounted for both roles and automation turns
    _reset_env(DALTON_PROFILE="core", DALTON_ENABLED="true", DALTON_CAP_FEISHU_MAIL="true")
    for role in ("chief_of_staff", "analyst"):
        names = [
            t.name
            for t in build_dalton_tools(role, user_tier="internal", is_automation_turn=True)
        ]
        assert "dalton_mail" in names
        # Never mounted for external users
        ext_names = [t.name for t in build_dalton_tools(role, user_tier="external")]
        assert "dalton_mail" not in ext_names

    # Core + GOOGLE_GMAIL enabled: mounted for both roles
    _reset_env(DALTON_PROFILE="core", DALTON_ENABLED="true", DALTON_CAP_GOOGLE_GMAIL="true")
    for role in ("chief_of_staff", "analyst"):
        names = [t.name for t in build_dalton_tools(role, user_tier="admin")]
        assert "dalton_mail" in names


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("caller_id", "internal_ok", "is_holder_val"),
    [
        ("ext-user-1", False, False),
        (access_tiers_mod.COMPANY_SYSTEM_USER_ID, True, False),
        ("holder-shared-1", True, True),
    ],
)
async def test_dalton_mail_runtime_denies_external_company_and_holder_before_token(
    monkeypatch: pytest.MonkeyPatch,
    caller_id: str,
    internal_ok: bool,
    is_holder_val: bool,
) -> None:
    _enable_mail_caps(monkeypatch, feishu=True, google=True)
    spies = _wire_mail_tool_common(
        monkeypatch,
        conns=[_sample_conn(user_id=caller_id, provider="feishu")],
        tokens_by_provider={"feishu": _sample_token(provider="feishu")},
        internal_ok=internal_ok,
    )
    monkeypatch.setattr(
        mail_tools_mod,
        "is_holder",
        create_autospec(mail_tools_mod.is_holder, return_value=is_holder_val),
    )

    f_cli = create_autospec(FeishuPersonalMailClientProtocol, instance=True)
    tool_obj = create_mail_tools(feishu_client=f_cli)[0]
    cfg = {
        "configurable": {
            "user_id": caller_id,
            "workspace_id": str(uuid4()),
            "thread_id": str(uuid4()),
            "run_id": str(uuid4()),
        }
    }
    cmd = await tool_obj.coroutine(
        action="search_messages",
        provider="feishu",
        config=cfg,
        tool_call_id="tc-denied",
    )
    payload = _tool_payload(cmd)
    assert payload["ok"] is False
    assert payload["error"] == "permission_denied"
    assert spies["list_conns"].await_count == 0
    assert spies["token"].await_count == 0
    assert f_cli.list_messages.await_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("surface_case", "should_allow"),
    [
        ("home_automation", True),
        ("private_workspace_automation", True),
        ("shared_workspace_automation", False),
        ("colleague_visible_workspace_automation", False),
    ],
)
async def test_dalton_mail_automation_turn_surface_guard_home_private_vs_shared(
    monkeypatch: pytest.MonkeyPatch,
    surface_case: str,
    should_allow: bool,
) -> None:
    """Exercise real ``verify_personal_integration_surface`` on automation turns."""
    _enable_mail_caps(monkeypatch, feishu=True, google=False)

    tid = str(uuid4())
    rid = str(uuid4())
    ws_id = str(uuid4())
    auto_id = str(uuid4())
    exec_id = str(uuid4())

    is_home = surface_case == "home_automation"
    in_shared_table = surface_case == "shared_workspace_automation"
    is_colleague_visible = surface_case == "colleague_visible_workspace_automation"

    thread_row = {
        "conversation_thread_id": tid,
        "workspace_id": ws_id,
        "thread_owner": "user-1",
        "thread_external_id": None,
        "is_shared": False,
        "workspace_shared_at": None,
        "has_personal_integration_data": False,
        "personal_purge_in_progress": False,
        "ws_owner": "user-1",
        "ws_config": {"home": True} if is_home else {},
        "ws_status": "running",
    }

    def _sql_router(sql: str, params: Any) -> Any:
        _ = params
        if "FROM conversation_threads t" in sql:
            return thread_row
        if "FROM shared_workspaces" in sql:
            return {"?column?": 1} if in_shared_table else None
        if "FROM dalton_workspace_sharing" in sql:
            if is_colleague_visible:
                return {"cos_access": "ro", "web_access": "hidden"}
            return {"cos_access": "hidden", "web_access": "hidden"}
        if "FROM dalton_user_sharing" in sql:
            return {"cos_rw_enabled": False}
        if "FROM conversation_responses" in sql or "FROM conversation_queries" in sql:
            return {"max_turn": 0, "turn_index": 0}
        return None

    fake_conn = _make_autospec_db_conn(_sql_router)

    @asynccontextmanager
    async def _get_db(conn: Any = None) -> Any:
        yield conn or fake_conn

    monkeypatch.setattr(guard_mod, "get_db_connection", _get_db)
    monkeypatch.setattr(
        guard_mod,
        "is_home_row",
        create_autospec(
            guard_mod.is_home_row,
            side_effect=lambda ws: bool((ws.get("config") or {}).get("home")),
        ),
    )
    monkeypatch.setattr(
        guard_mod,
        "is_home_stand_in_row",
        create_autospec(guard_mod.is_home_stand_in_row, return_value=False),
    )
    monkeypatch.setattr(
        guard_mod,
        "is_holder",
        create_autospec(guard_mod.is_holder, return_value=False),
    )
    monkeypatch.setattr(
        guard_mod,
        "is_dalton_sharing_auth_enabled",
        create_autospec(guard_mod.is_dalton_sharing_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        guard_mod,
        "is_colleague_dispatch_enabled",
        create_autospec(guard_mod.is_colleague_dispatch_enabled, return_value=False),
    )
    monkeypatch.setattr(
        guard_mod,
        "is_run_outbound_blocked",
        create_autospec(guard_mod.is_run_outbound_blocked, return_value=False),
    )
    monkeypatch.setattr(
        guard_mod.db,
        "get_connection",
        create_autospec(
            db_mod.get_connection,
            return_value=_sample_conn(provider="feishu"),
        ),
    )
    monkeypatch.setattr(
        guard_mod.db,
        "has_running_local_purge_for_service",
        create_autospec(db_mod.has_running_local_purge_for_service, return_value=False),
    )
    record_touch_spy = create_autospec(db_mod.record_touch, return_value=True)
    monkeypatch.setattr(guard_mod.db, "record_touch", record_touch_spy)

    # Wire tool's auth/connection/client helpers while keeping REAL verify_personal_integration_surface!
    monkeypatch.setattr(
        mail_tools_mod,
        "is_internal_or_admin",
        create_autospec(mail_tools_mod.is_internal_or_admin, return_value=True),
    )
    monkeypatch.setattr(
        mail_tools_mod.db,
        "list_user_connections",
        create_autospec(
            db_mod.list_user_connections,
            return_value=[_sample_conn(provider="feishu")],
        ),
    )
    token_spy = create_autospec(
        mail_tools_mod.ensure_fresh_access_token,
        return_value=_sample_token(provider="feishu"),
    )
    monkeypatch.setattr(mail_tools_mod, "ensure_fresh_access_token", token_spy)
    monkeypatch.setattr(
        mail_tools_mod,
        "claim_first_touch_notice_if_needed",
        create_autospec(mail_tools_mod.claim_first_touch_notice_if_needed, return_value=None),
    )

    f_cli = create_autospec(FeishuPersonalMailClientProtocol, instance=True)
    f_cli.list_messages.return_value = {"items": [], "has_more": False, "page_token": None}

    tool_obj = create_mail_tools(feishu_client=f_cli)[0]
    auto_cfg = {
        "configurable": {
            "user_id": "user-1",
            "workspace_id": ws_id,
            "thread_id": tid,
            "run_id": rid,
            "agent_role": "chief_of_staff" if is_home else "analyst",
            "platform": None,
            "turn_origin_automation_id": auto_id,
            "automation_execution_id": exec_id,
            "unwatched": True,
        }
    }

    cmd = await tool_obj.coroutine(
        action="search_messages",
        provider="feishu",
        config=auto_cfg,
        tool_call_id=f"tc-{surface_case}",
    )
    payload = _tool_payload(cmd)

    if should_allow:
        assert payload["ok"] is True
        assert token_spy.await_count == 1
        assert record_touch_spy.await_count == 1
        assert f_cli.list_messages.await_count == 1
    else:
        assert payload["ok"] is False
        assert payload["error"] == "non_private_surface"
        assert payload["message"] == NON_PRIVATE_SURFACE_GUIDE_MAIL
        assert token_spy.await_count == 0
        assert record_touch_spy.await_count == 0
        assert f_cli.list_messages.await_count == 0


@pytest.mark.asyncio
async def test_channel_dm_background_run_allows_mail_but_denies_calendar(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tid = str(uuid4())
    rid = str(uuid4())
    ws_id = str(uuid4())
    cfg = {
        "configurable": {
            "user_id": "user-1",
            "workspace_id": ws_id,
            "thread_id": tid,
            "run_id": rid,
            "platform": "feishu",
            "turn_origin_automation_id": str(uuid4()),
            "automation_execution_id": str(uuid4()),
            "unwatched": True,
        }
    }
    thread_row = {
        "conversation_thread_id": tid,
        "workspace_id": ws_id,
        "thread_owner": "user-1",
        "thread_external_id": "feishu:dm:ou_123",
        "is_shared": False,
        "workspace_shared_at": None,
        "has_personal_integration_data": False,
        "personal_purge_in_progress": False,
        "ws_owner": "user-1",
        "ws_config": {"home": True},
        "ws_status": "running",
    }

    def _sql_router(sql: str, params: Any) -> Any:
        _ = params
        if "FROM conversation_threads t" in sql:
            return thread_row
        if "FROM dalton_channel_inbound_events" in sql:
            return None
        if "FROM dalton_channel_background_runs" in sql:
            return {
                "dalton_user_id": "user-1",
                "platform": "feishu",
                "target_address": "feishu:dm:ou_123",
                "thread_id": tid,
                "run_id": rid,
            }
        if "FROM dalton_channel_identities" in sql:
            return {"platform_user_id": "ou_123"}
        if "FROM conversation_responses" in sql or "FROM conversation_queries" in sql:
            return {"max_turn": 0, "turn_index": 0}
        return None

    monkeypatch.setattr(
        guard_mod,
        "is_home_row",
        create_autospec(guard_mod.is_home_row, return_value=True),
    )
    monkeypatch.setattr(
        guard_mod,
        "is_home_stand_in_row",
        create_autospec(guard_mod.is_home_stand_in_row, return_value=False),
    )
    monkeypatch.setattr(
        guard_mod,
        "is_holder",
        create_autospec(guard_mod.is_holder, return_value=False),
    )
    monkeypatch.setattr(
        guard_mod.db,
        "get_connection",
        create_autospec(db_mod.get_connection, return_value=_sample_conn(provider="feishu")),
    )
    monkeypatch.setattr(
        guard_mod.db,
        "has_running_local_purge_for_service",
        create_autospec(db_mod.has_running_local_purge_for_service, return_value=False),
    )
    monkeypatch.setattr(
        guard_mod.db,
        "record_touch",
        create_autospec(db_mod.record_touch, return_value=True),
    )

    # Mail passes on a verified 1:1 DM background run
    res = await verify_personal_integration_surface(
        cfg,
        provider="feishu",
        service="mail",
        record_touch_now=False,
        conn=_make_autospec_db_conn(_sql_router),
    )
    assert res.is_dm_channel is True
    assert res.platform == "feishu"
    assert res.chat_type == "dm"

    # Calendar still rejects background runs with unattended_turn_unsupported
    with pytest.raises(PersonalSurfaceDeniedError) as cal_exc:
        await verify_personal_integration_surface(
            cfg,
            provider="feishu",
            service="calendar",
            record_touch_now=False,
            conn=_make_autospec_db_conn(_sql_router),
        )
    assert cal_exc.value.code == "unattended_turn_unsupported"


@pytest.mark.asyncio
async def test_dalton_mail_not_connected_needs_reauth_missing_scopes_and_provider_not_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_mail_caps(monkeypatch, feishu=True, google=True)
    cfg = {
        "configurable": {
            "user_id": "user-1",
            "workspace_id": str(uuid4()),
            "thread_id": str(uuid4()),
            "run_id": str(uuid4()),
        }
    }
    f_cli = create_autospec(FeishuPersonalMailClientProtocol, instance=True)
    tool_obj = create_mail_tools(feishu_client=f_cli)[0]

    # 1. provider_not_ready (admin credentials missing)
    spies = _wire_mail_tool_common(monkeypatch, conns=[])
    monkeypatch.setattr(
        mail_tools_mod,
        "get_connector_providers_summary",
        create_autospec(
            capabilities_mod.get_connector_providers_summary,
            return_value={
                "feishu": {"ready": False, "credentials_ready": False},
                "google": {"ready": False, "credentials_ready": False},
            },
        ),
    )
    cmd = await tool_obj.coroutine(
        action="search_messages", provider="auto", config=cfg, tool_call_id="tc-not-ready"
    )
    p = _tool_payload(cmd)
    assert p["ok"] is False
    assert p["error"] == "provider_not_ready"
    assert "管理员" in p["message"]

    # 2. not_connected (credentials ready, user hasn't connected)
    monkeypatch.setattr(
        mail_tools_mod,
        "get_connector_providers_summary",
        create_autospec(
            capabilities_mod.get_connector_providers_summary,
            return_value={
                "feishu": {"ready": True, "credentials_ready": True},
                "google": {"ready": True, "credentials_ready": True},
            },
        ),
    )
    cmd = await tool_obj.coroutine(
        action="search_messages", provider="auto", config=cfg, tool_call_id="tc-not-conn"
    )
    p = _tool_payload(cmd)
    assert p["ok"] is False
    assert p["error"] == "not_connected"
    assert p["settings_path"] == "/settings?tab=integrations#dalton-personal-integrations"

    # 3. needs_reauth (connection status is NEEDS_REAUTH)
    spies["list_conns"].return_value = [
        _sample_conn(provider="feishu", status=IntegrationStatus.NEEDS_REAUTH)
    ]
    cmd = await tool_obj.coroutine(
        action="search_messages", provider="feishu", config=cfg, tool_call_id="tc-reauth"
    )
    p = _tool_payload(cmd)
    assert p["ok"] is False
    assert p["error"] == "needs_reauth"
    assert p["settings_path"] == "/settings?tab=integrations#dalton-personal-integrations"

    # 4. missing_required_scopes during token acquisition
    spies["list_conns"].return_value = [
        _sample_conn(provider="feishu", status=IntegrationStatus.CONNECTED)
    ]
    spies["token"].side_effect = MissingRequiredScopesError("missing mail scopes")
    cmd = await tool_obj.coroutine(
        action="search_messages", provider="feishu", config=cfg, tool_call_id="tc-scopes"
    )
    p = _tool_payload(cmd)
    assert p["ok"] is False
    assert p["error"] == "needs_reauth"
    assert p["code"] == "missing_required_scopes"
    assert p["settings_path"] == "/settings?tab=integrations#dalton-personal-integrations"

    # 5. IntegrationNeedsReauthError during token acquisition
    spies["token"].side_effect = IntegrationNeedsReauthError("token revoked")
    cmd = await tool_obj.coroutine(
        action="read_message",
        provider="feishu",
        message_id="m-1",
        config=cfg,
        tool_call_id="tc-token-revoked",
    )
    p = _tool_payload(cmd)
    assert p["ok"] is False
    assert p["error"] == "needs_reauth"
    assert p["settings_path"] == "/settings?tab=integrations#dalton-personal-integrations"


def test_dalton_mail_trace_redaction_rules() -> None:
    assert is_personal_integration_tool("dalton_mail") is True
    redacted = redact_personal_tool_args(
        {
            "action": "search_messages",
            "provider": "feishu",
            "limit": 10,
            "folder": "Vendor",
            "sender": "forum@research.meritco-group.com",
            "subject_contains": "半导体",
            "message_id": "msg_123",
        }
    )
    assert redacted["action"] == "search_messages"
    assert redacted["provider"] == "feishu"
    assert redacted["limit"] == 10
    for sensitive_key in ("folder", "sender", "subject_contains", "message_id"):
        assert redacted[sensitive_key] == REDACTED_PERSONAL_INTEGRATION_PLACEHOLDER


# ===========================================================================
# 4. Round-2 review tightening tests
# ===========================================================================


def test_dalton_mail_not_mounted_when_langsmith_tracing_active(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in (
        "APP_ENV",
        "DALTON_PROFILE",
        "DALTON_CAP_FEISHU_MAIL",
        "DALTON_CAP_GOOGLE_GMAIL",
        "DALTON_ENABLED",
        "LANGSMITH_TRACING",
        "LANGSMITH_TRACING_V2",
        "LANGCHAIN_TRACING_V2",
        "LANGCHAIN_TRACING",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("DALTON_PROFILE", "core")
    monkeypatch.setenv("DALTON_ENABLED", "true")
    monkeypatch.setenv("DALTON_CAP_FEISHU_MAIL", "true")
    monkeypatch.setenv("DALTON_CAP_GOOGLE_GMAIL", "true")
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    clear_config_cache()
    get_dalton_config.cache_clear()

    for role in ("chief_of_staff", "analyst"):
        names = [t.name for t in build_dalton_tools(role, user_tier="internal")]
        assert "dalton_mail" not in names


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("surface_kind", "req_provider"),
    [
        ("group_chat", "auto"),
        ("group_chat", "feishu"),
        ("shared_workspace", "auto"),
        ("shared_workspace", "feishu"),
    ],
)
async def test_dalton_mail_non_private_surface_denies_before_disclosing_connections(
    monkeypatch: pytest.MonkeyPatch,
    surface_kind: str,
    req_provider: str,
) -> None:
    _enable_mail_caps(monkeypatch, feishu=True, google=True)
    tid = str(uuid4())
    rid = str(uuid4())
    ws_id = str(uuid4())

    thread_row = {
        "conversation_thread_id": tid,
        "workspace_id": ws_id,
        "thread_owner": "user-1",
        "thread_external_id": "feishu:group:oc_grp1" if surface_kind == "group_chat" else None,
        "is_shared": False,
        "workspace_shared_at": None,
        "has_personal_integration_data": False,
        "personal_purge_in_progress": False,
        "ws_owner": "user-1",
        "ws_config": {},
        "ws_status": "running",
    }

    def _sql_router(sql: str, params: Any) -> Any:
        _ = params
        if "FROM conversation_threads t" in sql:
            return thread_row
        if "FROM shared_workspaces" in sql:
            return {"?column?": 1} if surface_kind == "shared_workspace" else None
        return None

    fake_conn = _make_autospec_db_conn(_sql_router)

    @asynccontextmanager
    async def _get_db(conn: Any = None) -> Any:
        yield conn or fake_conn

    monkeypatch.setattr(guard_mod, "get_db_connection", _get_db)
    monkeypatch.setattr(
        guard_mod,
        "is_home_row",
        create_autospec(guard_mod.is_home_row, return_value=False),
    )
    monkeypatch.setattr(
        guard_mod,
        "is_home_stand_in_row",
        create_autospec(guard_mod.is_home_stand_in_row, return_value=False),
    )
    monkeypatch.setattr(
        guard_mod,
        "is_holder",
        create_autospec(guard_mod.is_holder, return_value=False),
    )
    monkeypatch.setattr(
        guard_mod.db,
        "get_connection",
        create_autospec(db_mod.get_connection, return_value=None),
    )
    monkeypatch.setattr(
        guard_mod.db,
        "has_running_local_purge_for_service",
        create_autospec(db_mod.has_running_local_purge_for_service, return_value=False),
    )

    monkeypatch.setattr(
        mail_tools_mod,
        "is_internal_or_admin",
        create_autospec(access_tiers_mod.is_internal_or_admin, return_value=True),
    )
    list_conns_spy = create_autospec(
        db_mod.list_user_connections,
        return_value=[
            _sample_conn(
                provider="feishu",
                status=IntegrationStatus.NEEDS_REAUTH
                if req_provider == "feishu"
                else IntegrationStatus.CONNECTED,
            ),
            _sample_conn(provider="google", status=IntegrationStatus.CONNECTED),
        ],
    )
    monkeypatch.setattr(mail_tools_mod.db, "list_user_connections", list_conns_spy)
    token_spy = create_autospec(oauth_mod.ensure_fresh_access_token)
    monkeypatch.setattr(mail_tools_mod, "ensure_fresh_access_token", token_spy)

    f_cli = create_autospec(FeishuPersonalMailClientProtocol, instance=True)
    g_cli = create_autospec(GmailPersonalMailClientProtocol, instance=True)
    tool_obj = create_mail_tools(feishu_client=f_cli, google_client=g_cli)[0]

    cfg = {
        "configurable": {
            "user_id": "user-1",
            "workspace_id": ws_id,
            "thread_id": tid,
            "run_id": rid,
            **(
                {"platform": "feishu", "chat_type": "group"}
                if surface_kind == "group_chat"
                else {}
            ),
        }
    }
    cmd = await tool_obj.coroutine(
        action="search_messages",
        provider=req_provider,
        config=cfg,
        tool_call_id=f"tc-leak-{surface_kind}-{req_provider}",
    )
    payload = _tool_payload(cmd)

    assert payload["ok"] is False
    assert payload["error"] == "non_private_surface"
    assert payload["message"] == NON_PRIVATE_SURFACE_GUIDE_MAIL
    # Never reads connections or reveals any provider/reauth/connection metadata
    assert list_conns_spy.await_count == 0
    assert token_spy.await_count == 0
    for forbidden_key in (
        "needs_provider_choice",
        "available_providers",
        "providers",
        "provider",
        "settings_path",
    ):
        assert forbidden_key not in payload


@pytest.mark.asyncio
async def test_dalton_mail_feishu_timeout_keeps_fast_message_on_same_page_and_bounds_list_folders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_mail_caps(monkeypatch, feishu=True, google=False)
    _wire_mail_tool_common(
        monkeypatch,
        conns=[_sample_conn(provider="feishu")],
        tokens_by_provider={"feishu": _sample_token(provider="feishu")},
    )
    monkeypatch.setattr(mail_tools_mod, "_FEISHU_SCAN_TIMEOUT_SECONDS", 0.05)

    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    fast_eml = _make_raw_eml(
        sender="Meritco <forum@research.meritco-group.com>",
        subject="Fast Roadshow",
        plain_body="Fast message body",
    )

    f_cli = create_autospec(FeishuPersonalMailClientProtocol, instance=True)
    f_cli.list_messages.return_value = {
        "items": ["m-slow", "m-fast"],
        "has_more": True,
        "page_token": "p2",
    }

    async def _fake_get(*, access_token: str, message_id: str) -> dict[str, Any]:
        _ = access_token
        if message_id == "m-slow":
            await asyncio.sleep(5.0)
        return {"message_id": message_id, "internal_date_ms": now_ms, "raw": fast_eml}

    f_cli.get_message.side_effect = _fake_get

    tool_obj = create_mail_tools(feishu_client=f_cli)[0]
    cfg = {
        "configurable": {
            "user_id": "user-1",
            "workspace_id": str(uuid4()),
            "thread_id": str(uuid4()),
            "run_id": str(uuid4()),
        }
    }
    cmd = await tool_obj.coroutine(
        action="search_messages",
        provider="feishu",
        config=cfg,
        tool_call_id="tc-feishu-partial-timeout",
    )
    payload = _tool_payload(cmd)

    assert payload["ok"] is True
    assert payload["scan_truncated"] is True
    assert payload["count"] == 1
    assert payload["scanned_count"] == 1
    assert payload["messages"][0]["message_id"] == "m-fast"

    # list_folders shares the exact same timeout budget
    f_cli2 = create_autospec(FeishuPersonalMailClientProtocol, instance=True)

    async def _slow_list_folders(*, access_token: str, folder_type: int | None = None) -> list[Any]:
        _ = access_token, folder_type
        await asyncio.sleep(5.0)
        return []

    f_cli2.list_folders.side_effect = _slow_list_folders
    tool_obj2 = create_mail_tools(feishu_client=f_cli2)[0]
    cmd2 = await tool_obj2.coroutine(
        action="search_messages",
        provider="feishu",
        folder="Vendor",
        config=cfg,
        tool_call_id="tc-feishu-folder-timeout",
    )
    payload2 = _tool_payload(cmd2)
    assert payload2["ok"] is True
    assert payload2["scan_truncated"] is True
    assert payload2["count"] == 0
    assert payload2["scanned_count"] == 0
    assert f_cli2.list_messages.await_count == 0


@pytest.mark.asyncio
async def test_dalton_mail_sender_exact_match_for_full_email_and_substring_for_non_email(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_mail_caps(monkeypatch, feishu=True, google=False)
    _wire_mail_tool_common(
        monkeypatch,
        conns=[_sample_conn(provider="feishu")],
        tokens_by_provider={"feishu": _sample_token(provider="feishu")},
    )

    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    msgs = {
        "m-exact": {
            "message_id": "m-exact",
            "internal_date_ms": now_ms,
            "raw": _make_raw_eml(
                sender="Meritco Forum <FORUM@research.meritco-group.com>",
                subject="Exact Match",
                plain_body="exact",
            ),
        },
        "m-xorig": {
            "message_id": "m-xorig",
            "internal_date_ms": now_ms - 1000,
            "raw": _make_raw_eml(
                sender="Forwarder <relay@forwarder.example>",
                x_original_from="Meritco <forum@research.meritco-group.com>",
                subject="Forwarded Match",
                plain_body="forwarded",
            ),
        },
        "m-prefix-collision": {
            "message_id": "m-prefix-collision",
            "internal_date_ms": now_ms - 2000,
            "raw": _make_raw_eml(
                sender="Meritco Other <myforum@research.meritco-group.com>",
                subject="Prefix Collision",
                plain_body="collision",
            ),
        },
        "m-spoof-display": {
            "message_id": "m-spoof-display",
            "internal_date_ms": now_ms - 3000,
            "raw": _make_raw_eml(
                sender='"forum@research.meritco-group.com" <attacker@evil.example>',
                subject="Display Spoof",
                plain_body="spoof",
            ),
        },
    }

    f_cli = create_autospec(FeishuPersonalMailClientProtocol, instance=True)
    f_cli.list_messages.return_value = {
        "items": list(msgs.keys()),
        "has_more": False,
        "page_token": None,
    }
    f_cli.get_message.side_effect = lambda *, access_token, message_id: msgs[message_id]

    tool_obj = create_mail_tools(feishu_client=f_cli)[0]
    cfg = {
        "configurable": {
            "user_id": "user-1",
            "workspace_id": str(uuid4()),
            "thread_id": str(uuid4()),
            "run_id": str(uuid4()),
        }
    }

    # 1. Full email address -> exact case-insensitive comparison against parsed addresses (incl. X-Original-From)
    exact_cmd = await tool_obj.coroutine(
        action="search_messages",
        provider="feishu",
        sender="forum@research.meritco-group.com",
        config=cfg,
        tool_call_id="tc-sender-exact",
    )
    exact_payload = _tool_payload(exact_cmd)
    assert exact_payload["ok"] is True
    assert [m["message_id"] for m in exact_payload["messages"]] == ["m-exact", "m-xorig"]

    # 2. Non-'@' substring -> keeps substring matching against name/domain
    sub_cmd = await tool_obj.coroutine(
        action="search_messages",
        provider="feishu",
        sender="meritco",
        config=cfg,
        tool_call_id="tc-sender-sub",
    )
    sub_payload = _tool_payload(sub_cmd)
    assert sub_payload["ok"] is True
    assert [m["message_id"] for m in sub_payload["messages"]] == [
        "m-exact",
        "m-xorig",
        "m-prefix-collision",
        "m-spoof-display",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("folder_arg", "expected_include_spam_trash", "expected_labels"),
    [
        ("SPAM", True, ["SPAM"]),
        ("trash", True, ["TRASH"]),
        ("INBOX", False, ["INBOX"]),
        (None, False, None),
    ],
)
async def test_dalton_mail_gmail_spam_and_trash_set_include_spam_trash(
    monkeypatch: pytest.MonkeyPatch,
    folder_arg: str | None,
    expected_include_spam_trash: bool,
    expected_labels: list[str] | None,
) -> None:
    _enable_mail_caps(monkeypatch, feishu=False, google=True)
    _wire_mail_tool_common(
        monkeypatch,
        conns=[_sample_conn(provider="google")],
        tokens_by_provider={"google": _sample_token(provider="google")},
    )

    g_cli = create_autospec(GmailPersonalMailClientProtocol, instance=True)
    g_cli.list_messages.return_value = {
        "items": [],
        "next_page_token": None,
        "has_more": False,
        "result_size_estimate": 0,
    }

    tool_obj = create_mail_tools(google_client=g_cli)[0]
    cfg = {
        "configurable": {
            "user_id": "user-1",
            "workspace_id": str(uuid4()),
            "thread_id": str(uuid4()),
            "run_id": str(uuid4()),
        }
    }
    cmd = await tool_obj.coroutine(
        action="search_messages",
        provider="google",
        folder=folder_arg,
        config=cfg,
        tool_call_id=f"tc-gmail-spam-{folder_arg}",
    )
    payload = _tool_payload(cmd)
    assert payload["ok"] is True
    list_kwargs = g_cli.list_messages.await_args.kwargs
    assert list_kwargs["label_ids"] == expected_labels
    assert list_kwargs["include_spam_trash"] is expected_include_spam_trash
