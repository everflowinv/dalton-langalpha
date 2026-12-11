"""Unit tests for Personal Mail Batch 2 Step 2 (market-digest / funda-ai / image ingest Feishu mail)
plus regression tests for Step 1 r4 Codex prerequisite fixes (disconnect drain timeout & bridge fence).

All external services use ``create_autospec`` test doubles. Zero tokens or mail bodies are logged.
"""

from __future__ import annotations

import base64
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec, patch
import uuid

from fastapi import FastAPI
import httpx
from PIL import Image
import pytest

from src.dalton.app import market_digest_mail_router as md_mail_router
from src.dalton.database import user_integrations as integrations_db
from src.dalton.database.user_integrations import (
    IntegrationRow,
    IntegrationStatus,
)
from src.dalton.integrations import market_digest_mail as md_mail
from src.dalton.integrations.constants import FEISHU_MAIL_READONLY_SCOPES
from src.dalton.integrations.feishu_mail import (
    FeishuPublicMailboxClientProtocol,
    TenantAccessToken,
)
from src.dalton.services.user_integrations_oauth import FreshAccessToken
from src.dalton.settings import get_dalton_mail_ingest_backend
from src.dalton.tools import market_digest_tools as md_tools

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DIR = REPO_ROOT / "scripts" / "dalton"
RUNTIME_SCRIPTS_DIR = SCRIPTS_DIR / "research_runtime" / "scripts"
MD_CLI_PATH = (
    SCRIPTS_DIR / "research_runtime" / "skills" / "market-digest" / "scripts" / "market_digest_cli.py"
)


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _make_eml_bytes(
    *,
    sender: str,
    subject: str,
    body_text: str,
    message_id: str | None = "<msg-1@gs.com>",
    date_hdr: str = "Thu, 26 Nov 2026 08:00:00 +0000",
    x_original_from: str | None = None,
    x_mailgun_vars: str | None = None,
    html_body: str | None = None,
    inline_png_cid: str | None = None,
    inline_png_bytes: bytes | None = None,
) -> bytes:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = "research@everflowinv.com"
    msg["Subject"] = subject
    msg["Date"] = date_hdr
    if message_id is not None:
        msg["Message-ID"] = message_id
    if x_original_from:
        msg["X-Original-From"] = x_original_from
    if x_mailgun_vars:
        msg["X-Mailgun-Variables"] = x_mailgun_vars
    msg.set_content(body_text)
    if html_body:
        msg.add_alternative(html_body, subtype="html")
    if inline_png_cid and inline_png_bytes is not None:
        msg.add_attachment(
            inline_png_bytes,
            maintype="image",
            subtype="png",
            cid=f"<{inline_png_cid}>",
            filename="chart.png",
        )
    return msg.as_bytes()


def _make_png_bytes(width: int = 200, height: int = 160) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color=(40, 120, 200)).save(buf, format="PNG")
    return buf.getvalue()


def _make_b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _sample_owner_identity(owner_id: str, exec_id: str) -> dict[str, str]:
    return {
        "user_id": owner_id,
        "workspace_id": str(uuid.uuid4()),
        "thread_id": str(uuid.uuid4()),
        "run_id": str(uuid.uuid4()),
        "turn_origin_automation_id": str(uuid.uuid4()),
        "automation_execution_id": exec_id,
    }


def _sample_feishu_conn_row(
    owner_id: str,
    *,
    account_id: str = "ou_owner_feishu_1",
    auth_epoch: int = 7,
    token_generation: int = 3,
    status: IntegrationStatus = IntegrationStatus.CONNECTED,
) -> IntegrationRow:
    now = datetime.now(UTC)
    return IntegrationRow(
        user_id=owner_id,
        provider="feishu",
        service="mail",
        oauth_client_id="cli_feishu_app",
        provider_account_id=account_id,
        provider_union_id=None,
        provider_email="owner@everflowinv.com",
        granted_scopes=" ".join(sorted(FEISHU_MAIL_READONLY_SCOPES)),
        auth_epoch=auth_epoch,
        authorized_at=now - timedelta(days=1),
        token_generation=token_generation,
        status=status,
        refresh_inflight_gen=None,
        refresh_started_at=None,
        expires_at=now + timedelta(hours=2),
        last_refresh_at=now,
        needs_reauth_at=None,
        last_error_code=None,
        reauth_notified_at=None,
        preferences={},
        has_access_token=True,
        has_refresh_token=True,
        created_at=now - timedelta(days=1),
        updated_at=now,
        access_token="u-at-init",
        refresh_token="u-rt-init",
    )


# ---------------------------------------------------------------------------
# 1. Settings & Backend Mail-Bundle Modes + Mail-Token Independent Refresh
# ---------------------------------------------------------------------------


def test_mail_ingest_backend_defaults_to_legacy_gws_and_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DALTON_MAIL_INGEST_BACKEND", raising=False)
    assert get_dalton_mail_ingest_backend() == "legacy_gws"

    for valid in (
        "legacy_gws",
        "shadow_compare",
        "shadow_compare_user_only",
        "feishu_user_only",
        "feishu_user_prod_plus_public_shadow",
        "feishu_mail",
        "legacy_gws_plus_feishu_public",
    ):
        monkeypatch.setenv("DALTON_MAIL_INGEST_BACKEND", valid)
        assert get_dalton_mail_ingest_backend() == valid

    monkeypatch.setenv("DALTON_MAIL_INGEST_BACKEND", "unknown_mode")
    with pytest.raises(ValueError, match="Unsupported DALTON_MAIL_INGEST_BACKEND"):
        get_dalton_mail_ingest_backend()


@pytest.mark.asyncio
async def test_build_mail_bundle_all_seven_modes_and_prepare_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_id = str(uuid.uuid4())
    exec_id = str(uuid.uuid4())
    monkeypatch.setenv("DALTON_MARKET_DIGEST_OWNER_ID", owner_id)
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", "bridge-admin-secret-xyz")
    monkeypatch.setenv("DALTON_FEISHU_PUBLIC_MAILBOX_ID", "funda@everflowinv.com")

    now = datetime.now(UTC)
    fresh_user = FreshAccessToken(
        access_token="user-at-1",
        provider="feishu",
        service="mail",
        oauth_client_id="cli_app",
        provider_account_id="ou_owner_1",
        auth_epoch=11,
        token_generation=2,
        granted_scopes=" ".join(sorted(FEISHU_MAIL_READONLY_SCOPES)),
        expires_at=now + timedelta(seconds=7200),
    )
    pub_client = create_autospec(FeishuPublicMailboxClientProtocol, instance=True)
    pub_client.mailbox_id = "funda@everflowinv.com"
    pub_client.get_tenant_access_token.return_value = TenantAccessToken(
        access_token="tenant-at-1",
        expires_at=now + timedelta(seconds=2000),
        expire_seconds=2000,
        app_id="cli_app",
    )

    ident = _sample_owner_identity(owner_id, exec_id)

    # Default legacy_gws -> returns None (legacy 2-key prepare request)
    monkeypatch.setenv("DALTON_MAIL_INGEST_BACKEND", "legacy_gws")
    assert await md_mail.build_market_digest_mail_bundle(identity=ident, period="AM") is None

    expected_matrix = {
        "shadow_compare": ("dual_feishu", "shadow", "legacy_gws", "dual_feishu", True, True),
        "shadow_compare_user_only": ("user_only", "shadow", "legacy_gws", "user_only", True, False),
        "feishu_user_only": ("user_only", "production", "feishu_user_only", None, True, False),
        "feishu_user_prod_plus_public_shadow": (
            "dual_feishu",
            "shadow",
            "feishu_user_only",
            "public_only",
            True,
            True,
        ),
        "feishu_mail": ("dual_feishu", "production", "feishu_mail", None, True, True),
        "legacy_gws_plus_feishu_public": (
            "public_only",
            "production",
            "legacy_gws_plus_feishu_public",
            None,
            False,
            True,
        ),
    }

    with (
        patch.object(
            md_mail,
            "ensure_fresh_access_token",
            create_autospec(md_mail.ensure_fresh_access_token, return_value=fresh_user),
        ) as mock_fresh,
        patch.object(
            integrations_db,
            "is_integration_epoch_revoked",
            create_autospec(integrations_db.is_integration_epoch_revoked, return_value=False),
        ),
        patch.object(
            md_mail,
            "verify_bound_feishu_mail_epoch",
            create_autospec(md_mail.verify_bound_feishu_mail_epoch, return_value=None),
        ),
    ):
        for backend_name, (
            exp_mode,
            exp_run_mode,
            exp_prod,
            exp_shadow,
            has_user,
            has_pub,
        ) in expected_matrix.items():
            mock_fresh.reset_mock()
            per_mode_exec_id = str(uuid.uuid4())
            per_mode_ident = _sample_owner_identity(owner_id, per_mode_exec_id)
            monkeypatch.setenv("DALTON_MAIL_INGEST_BACKEND", backend_name)
            bundle = await md_mail.build_market_digest_mail_bundle(
                identity=per_mode_ident,
                period="AM",
                public_client=pub_client,
            )
            assert bundle is not None
            assert bundle["mode"] == exp_mode
            assert bundle["run_mode"] == exp_run_mode
            assert bundle["production_source"] == exp_prod
            assert bundle["shadow_source"] == exp_shadow
            assert bundle["ingest_backend"] == backend_name
            assert (bundle["user_mailbox"] is not None) is has_user
            assert (bundle["public_mailbox"] is not None) is has_pub
            if has_user:
                assert mock_fresh.call_count == 1
                assert bundle["user_mailbox"]["mailbox_id"] == "me"
            else:
                # public_only never touches user personal Feishu connection!
                assert mock_fresh.call_count == 0

            claims = md_mail.verify_mail_exchange_handle(bundle["mail_exchange_handle"])
            assert claims["mode"] == exp_mode
            assert claims["execution_id"] == per_mode_exec_id
            if has_user:
                assert claims["bound_auth_epoch"] == 11
                assert claims["bound_provider_account_id"] == "ou_owner_1"
            else:
                assert claims["bound_auth_epoch"] == 0
                assert claims["bound_provider_account_id"] == ""


@pytest.mark.asyncio
async def test_mail_token_endpoint_independent_refresh_epoch_check_and_public_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_id = str(uuid.uuid4())
    exec_id = str(uuid.uuid4())
    admin_tok = "bridge-admin-tok-999"
    monkeypatch.setenv("DALTON_MARKET_DIGEST_OWNER_ID", owner_id)
    monkeypatch.delenv("DALTON_RESEARCH_ADMIN_TOKEN", raising=False)
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", admin_tok)
    monkeypatch.setenv("DALTON_FEISHU_PUBLIC_MAILBOX_ID", "funda@everflowinv.com")

    app = FastAPI()
    app.include_router(md_mail_router.router)
    app.dependency_overrides = {}

    now = datetime.now(UTC)
    ident = _sample_owner_identity(owner_id, exec_id)
    conn_row = _sample_feishu_conn_row(owner_id, account_id="ou_owner_1", auth_epoch=5, token_generation=3)

    dual_handle = md_mail.sign_mail_exchange_handle(
        {
            "mode": "dual_feishu",
            "run_mode": "production",
            "ingest_backend": "feishu_mail",
            "user_id": owner_id,
            "workspace_id": ident["workspace_id"],
            "thread_id": ident["thread_id"],
            "run_id": ident["run_id"],
            "automation_id": ident["turn_origin_automation_id"],
            "execution_id": exec_id,
            "period": "AM",
            "bound_provider_account_id": "ou_owner_1",
            "bound_auth_epoch": 5,
            "iat": int(now.timestamp()),
            "exp": int(now.timestamp()) + 7500,
        },
        admin_token=admin_tok,
    )
    pub_only_handle = md_mail.sign_mail_exchange_handle(
        {
            "mode": "public_only",
            "run_mode": "production",
            "ingest_backend": "legacy_gws_plus_feishu_public",
            "user_id": owner_id,
            "workspace_id": ident["workspace_id"],
            "thread_id": ident["thread_id"],
            "run_id": ident["run_id"],
            "automation_id": ident["turn_origin_automation_id"],
            "execution_id": exec_id,
            "period": "AM",
            "bound_provider_account_id": "",
            "bound_auth_epoch": 0,
            "iat": int(now.timestamp()),
            "exp": int(now.timestamp()) + 7500,
        },
        admin_token=admin_tok,
    )

    pub_client = create_autospec(FeishuPublicMailboxClientProtocol, instance=True)
    pub_client.mailbox_id = "funda@everflowinv.com"
    pub_client.get_tenant_access_token.return_value = TenantAccessToken(
        access_token="tenant-at-refreshed",
        expires_at=now + timedelta(seconds=7200),
        expire_seconds=7200,
        app_id="cli_app",
    )
    refreshed_user = FreshAccessToken(
        access_token="user-at-refreshed",
        provider="feishu",
        service="mail",
        oauth_client_id="cli_app",
        provider_account_id="ou_owner_1",
        auth_epoch=5,
        token_generation=4,
        granted_scopes=" ".join(sorted(FEISHU_MAIL_READONLY_SCOPES)),
        expires_at=now + timedelta(seconds=7200),
    )

    transport = httpx.ASGITransport(app=app)
    with (
        patch("src.dalton.capabilities.has_capability", autospec=True, return_value=True),
        patch.object(
            md_mail,
            "authorize_market_digest_execution",
            create_autospec(md_mail.authorize_market_digest_execution, return_value={"ok": True}),
        ),
        patch.object(
            integrations_db,
            "is_integration_epoch_revoked",
            create_autospec(integrations_db.is_integration_epoch_revoked, return_value=False),
        ),
        patch.object(
            integrations_db,
            "get_connection",
            create_autospec(integrations_db.get_connection, return_value=conn_row),
        ) as mock_get_conn,
        patch.object(
            md_mail,
            "ensure_fresh_access_token",
            create_autospec(md_mail.ensure_fresh_access_token, return_value=refreshed_user),
        ) as mock_fresh,
        patch.object(
            md_mail_router,
            "get_router_public_mailbox_client",
            create_autospec(md_mail_router.get_router_public_mailbox_client, return_value=pub_client),
        ),
    ):
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Refresh ONLY tenant token (independent of user token)
            r1 = await client.post(
                "/api/v1/dalton/internal/market-digest/mail-token",
                headers={"X-Dalton-Bridge-Token": admin_tok},
                json={
                    "mail_exchange_handle": dual_handle,
                    "refresh_user": False,
                    "refresh_tenant": True,
                    "check_only": False,
                    "seen_auth_epoch": 5,
                },
            )
            assert r1.status_code == 200
            assert r1.headers.get("cache-control") == "no-store"
            d1 = r1.json()
            assert d1["ok"] is True
            assert "user_mailbox" not in d1
            assert d1["public_mailbox"]["tenant_access_token"] == "tenant-at-refreshed"
            assert mock_fresh.call_count == 0

            # 2. Refresh ONLY user token
            r2 = await client.post(
                "/api/v1/dalton/internal/market-digest/mail-token",
                headers={"X-Dalton-Bridge-Token": admin_tok},
                json={
                    "mail_exchange_handle": dual_handle,
                    "refresh_user": True,
                    "refresh_tenant": False,
                    "check_only": False,
                    "seen_auth_epoch": 5,
                    "seen_token_generation": 3,
                },
            )
            assert r2.status_code == 200
            d2 = r2.json()
            assert d2["user_mailbox"]["access_token"] == "user-at-refreshed"
            assert "public_mailbox" not in d2
            assert mock_fresh.call_count == 1

            # 3. Epoch rotated/disconnected -> 403 integration_epoch_revoked
            mock_get_conn.return_value = _sample_feishu_conn_row(
                owner_id, account_id="ou_owner_1", auth_epoch=6, status=IntegrationStatus.CONNECTED
            )
            r3 = await client.post(
                "/api/v1/dalton/internal/market-digest/mail-token",
                headers={"X-Dalton-Bridge-Token": admin_tok},
                json={
                    "mail_exchange_handle": dual_handle,
                    "check_only": True,
                    "seen_auth_epoch": 5,
                },
            )
            assert r3.status_code == 403
            assert r3.json()["code"] == "integration_epoch_revoked"

            # 4. public_only works EVEN WHEN personal Feishu connection is disconnected!
            mock_get_conn.return_value = None
            r4 = await client.post(
                "/api/v1/dalton/internal/market-digest/mail-token",
                headers={"X-Dalton-Bridge-Token": admin_tok},
                json={
                    "mail_exchange_handle": pub_only_handle,
                    "refresh_tenant": True,
                    "check_only": False,
                },
            )
            assert r4.status_code == 200
            assert r4.json()["public_mailbox"]["tenant_access_token"] == "tenant-at-refreshed"

            # 5. public_only refuses requesting user token
            r5 = await client.post(
                "/api/v1/dalton/internal/market-digest/mail-token",
                headers={"X-Dalton-Bridge-Token": admin_tok},
                json={
                    "mail_exchange_handle": pub_only_handle,
                    "refresh_user": True,
                    "check_only": False,
                },
            )
            assert r5.status_code == 403
            assert r5.json()["code"] == "mode_forbids_user_token"


# ---------------------------------------------------------------------------
# 2. Parent UDS Read-Only Proxy: 403 write block, 7250s independent renewal,
#    periodic epoch check, 1 req/s attachment rate limit, and _RUNTIME_KEYS strip
# ---------------------------------------------------------------------------


def test_uds_readonly_proxy_7250s_independent_refresh_write_block_and_epoch_wipe() -> None:
    proxy_mod = _load_module(
        "test_feishu_mail_uds_proxy_mod",
        SCRIPTS_DIR / "feishu_mail_uds_proxy.py",
    )
    fake_now = [1_700_000_000.0]
    slept: list[float] = []
    backend_calls: list[dict[str, Any]] = []
    feishu_calls: list[tuple[str, str, str]] = []

    def _fake_http_json(
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        body: dict[str, Any] | None = None,
        timeout: float = 25.0,
    ) -> tuple[int, dict[str, Any]]:
        if url.endswith("/mail-token"):
            assert body is not None
            backend_calls.append(dict(body))
            if body.get("check_only") and fake_now[0] >= 1_700_008_000.0:
                return 403, {"ok": False, "code": "integration_epoch_revoked"}
            resp: dict[str, Any] = {"ok": True, "epoch_valid": True}
            if body.get("refresh_tenant"):
                resp["public_mailbox"] = {
                    "tenant_access_token": f"tenant-new-{int(fake_now[0])}",
                    "expires_at": fake_now[0] + 7200.0,
                    "mailbox_id": "funda@everflowinv.com",
                }
            if body.get("refresh_user"):
                resp["user_mailbox"] = {
                    "access_token": f"user-new-{int(fake_now[0])}",
                    "expires_at": fake_now[0] + 7200.0,
                    "mailbox_id": "me",
                    "auth_epoch": 5,
                    "token_generation": 9,
                }
            return 200, resp
        feishu_calls.append((method, url, headers.get("Authorization", "")))
        return 200, {"code": 0, "data": {"items": [], "has_more": False}}

    bundle = {
        "mode": "dual_feishu",
        "run_mode": "production",
        "ingest_backend": "feishu_mail",
        "production_source": "feishu_mail",
        "shadow_source": None,
        "mail_exchange_handle": "signed-handle-abc",
        "user_mailbox": {
            "access_token": "user-init-at",
            "expires_at": fake_now[0] + 7200.0,
            "mailbox_id": "me",
            "auth_epoch": 5,
            "token_generation": 1,
        },
        "public_mailbox": {
            "tenant_access_token": "tenant-init-at",
            "expires_at": fake_now[0] + 2000.0,  # 33 min initial remaining lifetime (§7.1(2) item 5)
            "mailbox_id": "funda@everflowinv.com",
        },
    }

    with proxy_mod.FeishuMailReadOnlyUdsProxy(
        bundle,
        backend_base_url="http://backend.local",
        admin_token="adm-tok",
        http_json_fn=_fake_http_json,
        clock_fn=lambda: fake_now[0],
        sleep_fn=lambda s: slept.append(s),
    ) as proxy:
        desc = proxy.child_descriptor()
        # Verify 0600 UDS socket was created
        sock_p = Path(desc["uds_socket_path"])
        assert sock_p.exists()
        assert (sock_p.stat().st_mode & 0o777) == 0o600
        # Child descriptor contains ZERO tokens or admin secrets
        dumped = json.dumps(desc)
        assert "user-init-at" not in dumped
        assert "tenant-init-at" not in dumped
        assert "adm-tok" not in dumped
        assert "signed-handle-abc" not in dumped

        def _req(action: str, mailbox: str = "", params: dict[str, Any] | None = None) -> dict[str, Any]:
            return proxy.handle_request(
                {
                    "session_secret": desc["session_secret"],
                    "action": action,
                    "mailbox": mailbox,
                    "params": params or {},
                }
            )

        # 1. Write / unknown action blocked with 403
        for forbidden_action in ("send_message", "delete_message", "create_draft", "raw_post"):
            r_write = _req(forbidden_action, mailbox="user")
            assert r_write["ok"] is False and r_write["status"] == 403

        # Mailbox override attempt blocked with 403
        r_override = _req(
            "list_messages",
            mailbox="user",
            params={"mailbox_id": "other@everflowinv.com"},
        )
        assert r_override["ok"] is False and r_override["status"] == 403

        # 2. At t=+1750s (tenant remaining = 250s < 300s, user remaining = 5450s):
        #    ONLY tenant refreshes!
        fake_now[0] += 1750.0
        r_pub = _req("list_messages", mailbox="public", params={"folder_id": "INBOX"})
        assert r_pub["ok"] is True
        assert any(c.get("refresh_tenant") is True and c.get("refresh_user") is False for c in backend_calls)
        assert not any(c.get("refresh_user") is True for c in backend_calls)
        assert "Bearer tenant-new-" in feishu_calls[-1][2]

        # 3. At t=+7000s (user remaining = 200s < 300s, tenant remaining = 1950s):
        #    ONLY user refreshes! (Covers > 7,200s shift seamlessly)
        backend_calls.clear()
        fake_now[0] += 5250.0
        r_usr = _req("list_messages", mailbox="user", params={"folder_id": "INBOX"})
        assert r_usr["ok"] is True
        assert any(c.get("refresh_user") is True and c.get("refresh_tenant") is False for c in backend_calls)
        assert "Bearer user-new-" in feishu_calls[-1][2]

        # 4. At t=+7250s: still works with renewed tokens!
        fake_now[0] += 250.0
        r_still_ok = _req("list_folders", mailbox="user")
        assert r_still_ok["ok"] is True

        # 5. Attachment download URL enforces 1 req/s rate limit
        _req("get_attachment_download_url", mailbox="user", params={"message_id": "m1", "attachment_ids": ["a1"]})
        _req("get_attachment_download_url", mailbox="user", params={"message_id": "m1", "attachment_ids": ["a2"]})
        assert any(s >= 0.9 for s in slept)

        # 6. Epoch revocation wipes tokens and rejects all subsequent calls
        fake_now[0] = 1_700_008_500.0
        r_rev = _req("check_epoch")
        assert r_rev["ok"] is False and r_rev["code"] == "integration_epoch_revoked"
        assert proxy.is_revoked is True
        assert proxy._user_token == "" and proxy._tenant_token == ""
    assert not sock_p.exists()


def test_market_digest_inputs_strips_mail_bundle_from_attempt_json(tmp_path: Path) -> None:
    mdi = _load_module("test_market_digest_inputs_s2", SCRIPTS_DIR / "market_digest_inputs.py")
    assert "mail_bundle" in mdi._RUNTIME_KEYS
    attempt = {
        "schema": mdi.SCHEMA,
        "execution_id": uuid.uuid4().hex,
        "period": "AM",
        "started_hkt_date": "2026-11-28",
        "mail_bundle": {
            "user_mailbox": {"access_token": "SECRET_USER_TOK"},
            "public_mailbox": {"tenant_access_token": "SECRET_TENANT_TOK"},
        },
    }
    mdi._persist(tmp_path, attempt)
    saved_file = tmp_path / "attempts" / "AM" / "2026-11-28.json"
    raw_text = saved_file.read_text(encoding="utf-8")
    assert "SECRET_USER_TOK" not in raw_text
    assert "SECRET_TENANT_TOK" not in raw_text
    assert "mail_bundle" not in raw_text
    # Still restored in memory after persist
    assert "mail_bundle" in attempt


@pytest.mark.asyncio
async def test_bridge_prepare_accepts_legacy_2key_and_v2_mail_bundle(tmp_path: Path) -> None:
    bridge_mod = _load_module("test_bridge_s2_prepare", SCRIPTS_DIR / "researchdata_bridge.py")
    cfg = SimpleNamespace(
        admin_token="adm-tok-123",
        backend_internal_url="http://backend.local",
        market_digest_state_root=tmp_path,
        market_digest_prepare_config=tmp_path / "prepare.json",
    )
    bridge = object.__new__(bridge_mod.ResearchDataBridge)
    bridge.cfg = cfg

    exec_id = str(uuid.uuid4())
    loaded_cfg = SimpleNamespace(state_root=tmp_path)
    captured_calls: list[dict[str, Any]] = []

    def _fake_prepare(config: Any, period: str, execution_id: str, **kwargs: Any) -> dict[str, Any]:
        captured_calls.append({"period": period, "execution_id": execution_id, **kwargs})
        return {
            "schema": 1,
            "ok": True,
            "usable": True,
            "preparation_status": "ready",
            "period": period,
            "started_hkt_date": "2026-11-28",
            "authoritative_date": "2026-11-28",
            "execution_id": uuid.uuid4().hex,
            "automation_execution_id": execution_id,
        }

    with (
        patch.object(
            bridge_mod,
            "_load_market_digest_prepare_config",
            create_autospec(bridge_mod._load_market_digest_prepare_config, return_value=loaded_cfg),
        ),
        patch.object(
            bridge_mod,
            "_call_prepare_execution_inputs",
            create_autospec(bridge_mod._call_prepare_execution_inputs, side_effect=_fake_prepare),
        ),
    ):
        # 1. Legacy 2-key request still accepted
        st1, p1 = await bridge.handle_market_digest_prepare(
            {"period": "AM", "automation_execution_id": exec_id}
        )
        assert st1 == 200 and p1["ok"] is True
        assert "mail_bundle" not in captured_calls[-1]

        # 2. v2 schema_version=2 request accepted & mail_bundle forwarded
        v2_body = {
            "schema_version": 2,
            "period": "PM",
            "automation_execution_id": exec_id,
            "mail_bundle": {
                "mode": "public_only",
                "run_mode": "production",
                "production_source": "legacy_gws_plus_feishu_public",
                "shadow_source": None,
                "ingest_backend": "legacy_gws_plus_feishu_public",
                "mail_exchange_handle": "h.sig",
                "user_mailbox": None,
                "public_mailbox": {
                    "tenant_access_token": "t-at",
                    "expires_at": 1_800_000_000,
                    "mailbox_id": "funda@everflowinv.com",
                },
            },
        }
        st2, p2 = await bridge.handle_market_digest_prepare(v2_body)
        assert st2 == 200 and p2["ok"] is True
        assert captured_calls[-1]["mail_bundle"]["mode"] == "public_only"
        assert captured_calls[-1]["backend_base_url"] == "http://backend.local"

        # 3. Unknown key rejected with 400
        st3, p3 = await bridge.handle_market_digest_prepare({**v2_body, "extra": 1})
        assert st3 == 400 and p3["code"] == "unknown_field"

        # 4. Mismatched user_mailbox in public_only rejected with 400
        bad_v2 = {
            **v2_body,
            "mail_bundle": {**v2_body["mail_bundle"], "user_mailbox": {"access_token": "x"}},
        }
        st4, p4 = await bridge.handle_market_digest_prepare(bad_v2)
        assert st4 == 400 and p4["code"] == "invalid_mail_bundle"


# ---------------------------------------------------------------------------
# 3. Backfill Dedupe Keys, Min-of-3 Initial Watermark, Independent Page Budgets
# ---------------------------------------------------------------------------


def test_backfill_dedupe_keys_two_levels_and_idempotency(tmp_path: Path) -> None:
    fmi = _load_module("test_fmi_backfill", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    db_path = tmp_path / "vectors.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE email_chunks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            date TEXT NOT NULL,
            email_id TEXT,
            message_id TEXT,
            sender TEXT,
            subject TEXT,
            chunk_index INTEGER,
            content TEXT NOT NULL,
            embedding BLOB
        )
        """
    )
    conn.execute(
        "INSERT INTO email_chunks (date, email_id, message_id, sender, subject, chunk_index, content) VALUES (?,?,?,?,?,?,?)",
        ("2026-11-25", "gmail-1", None, "gs@gs.com", "Note 1", 0, "From: gs@gs.com\nSubject: Note 1\n\nFirst para."),
    )
    conn.execute(
        "INSERT INTO email_chunks (date, email_id, message_id, sender, subject, chunk_index, content) VALUES (?,?,?,?,?,?,?)",
        ("2026-11-25", "gmail-2", None, "ms@ms.com", "Note 2", 0, "From: ms@ms.com\nSubject: Note 2\n\nBody without Message-ID."),
    )
    conn.commit()

    def _fake_gws_meta(eid: str) -> dict[str, Any]:
        if eid == "gmail-1":
            return {"payload": {"headers": [{"name": "Message-ID", "value": " <ABC-123@GS.COM> "}]}}
        raise RuntimeError(
            'gws error: {"error": {"code": 404, "message": "Requested entity was not found.", '
            '"errors": [{"domain": "global", "reason": "notFound"}], "status": "NOT_FOUND"}}'
        )

    r1 = fmi.backfill_dedupe_keys(conn, gws_get_metadata_fn=_fake_gws_meta)
    assert r1["ok"] is True
    assert r1["backfilled_rfc"] == 1
    assert r1["backfilled_sha256"] == 1

    # Verify email_chunks.message_id was backfilled for gmail-1
    mid1 = conn.execute("SELECT message_id FROM email_chunks WHERE email_id='gmail-1'").fetchone()[0]
    assert mid1 == "abc-123@gs.com"

    # Verify lookup matches RFC for gmail-1 and canonical body SHA-256 for gmail-2
    assert fmi.lookup_ingested_dedupe(conn, rfc_message_id="<ABC-123@gs.com>", body_sha256="irrelevant") is not None
    expected_sha2 = fmi.canonical_body_sha256("Body without Message-ID.")
    assert fmi.lookup_ingested_dedupe(conn, rfc_message_id="", body_sha256=expected_sha2) is not None

    # Idempotent second run
    r2 = fmi.backfill_dedupe_keys(conn, gws_get_metadata_fn=_fake_gws_meta)
    assert r2["already_present"] == 2
    assert r2["backfilled_rfc"] == 0
    assert r2["backfilled_sha256"] == 0
    conn.close()


def test_initial_watermark_min_of_three_and_two_segment_independent_page_budgets(
    tmp_path: Path,
) -> None:
    fmi = _load_module("test_fmi_scan", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    vec_conn = sqlite3.connect(str(tmp_path / "vectors.db"))
    vec_conn.execute(
        "CREATE TABLE email_chunks (id INTEGER PRIMARY KEY, date TEXT, created_at TEXT)"
    )
    fmi.ensure_dedupe_table(vec_conn)

    now_ms = int(datetime(2026, 11, 28, 12, 0, tzinfo=UTC).timestamp() * 1000)
    # Prod last batch was 5 days ago (e.g. market holiday / downtime), shadow had an unmerged Feishu-only mail 6 days ago!
    prod_ts = datetime(2026, 11, 23, 12, 0, tzinfo=UTC)
    shadow_only_ms = int(datetime(2026, 11, 22, 10, 0, tzinfo=UTC).timestamp() * 1000)
    vec_conn.execute(
        "INSERT INTO email_chunks (date, created_at) VALUES (?, ?)",
        ("2026-11-23", prod_ts.isoformat()),
    )
    vec_conn.commit()

    shadow_ledger = fmi.FeishuLedger(fmi.shadow_ledger_path(tmp_path))
    shadow_ledger.upsert_message(
        mailbox_key="user",
        feishu_message_id="f-only-1",
        source_type="sales-notes",
        dedupe_key="rfc:feishu-only@gs.com",
        rfc_message_id="feishu-only@gs.com",
        internal_date_ms=shadow_only_ms,
        status="shadow_recorded",
    )

    wm = fmi.compute_initial_production_watermark_ms(tmp_path, vec_conn, "user", now_ms=now_ms)
    # Candidate 1: now - 48h (Nov 26 12:00)
    # Candidate 2: prod_ts - 48h (Nov 21 12:00) -> EARLIEST!
    # Candidate 3: shadow_only_ms - 1h (Nov 22 09:00)
    assert wm == int(prod_ts.timestamp() * 1000) - fmi.OVERLAP_48H_MS

    # If shadow_only is even earlier (Nov 20 10:00), shadow_only - 1h wins!
    earlier_shadow_ms = int(datetime(2026, 11, 20, 10, 0, tzinfo=UTC).timestamp() * 1000)
    shadow_ledger.upsert_message(
        mailbox_key="user",
        feishu_message_id="f-only-0",
        source_type="sales-notes",
        dedupe_key="rfc:feishu-earlier@gs.com",
        rfc_message_id="feishu-earlier@gs.com",
        internal_date_ms=earlier_shadow_ms,
        status="shadow_recorded",
    )
    wm2 = fmi.compute_initial_production_watermark_ms(tmp_path, vec_conn, "user", now_ms=now_ms)
    assert wm2 == earlier_shadow_ms - fmi.SHADOW_ONLY_LOOKBACK_1H_MS
    vec_conn.close()

    # ---- Two-segment independent page budgets (max_top_pages=2, max_backfill_pages=2) ----
    prod_ledger = fmi.FeishuLedger(fmi.prod_ledger_path(tmp_path))
    base_ms = 1_700_000_000_000
    initial_wm = base_ms - 10 * 3600 * 1000  # floor = initial_wm - 48h = base_ms - 58h

    # Construct 6 pages of backlog + newly arriving top mail on shift 2
    pages_shift1 = {
        None: (["m1", "m2"], "p2", True),
        "p2": (["m3", "m4"], "p3", True),
        "p3": (["m5", "m6"], "p4", True),
        "p4": (["m7", "m8"], "p5", True),
        "p5": (["m9", "m10"], "p6", True),
        "p6": (["m11"], None, False),
    }
    ts_map = {
        "m_new1": base_ms + 3600 * 1000,
        "m1": base_ms,
        "m2": base_ms - 1 * 3600 * 1000,
        "m3": base_ms - 5 * 3600 * 1000,
        "m4": base_ms - 10 * 3600 * 1000,
        "m5": base_ms - 20 * 3600 * 1000,
        "m6": base_ms - 30 * 3600 * 1000,
        "m7": base_ms - 40 * 3600 * 1000,
        "m8": base_ms - 50 * 3600 * 1000,
        "m9": base_ms - 55 * 3600 * 1000,
        "m10": base_ms - 60 * 3600 * 1000,  # crosses floor (base_ms - 58h)!
        "m11": base_ms - 70 * 3600 * 1000,
    }

    fake_proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    current_pages = [pages_shift1]

    def _list_msgs(_mb: str, *, folder_id: str = "INBOX", page_size: int = 20, page_token: str | None = None) -> dict[str, Any]:
        items, nxt, has_more = current_pages[0][page_token]
        return {"items": items, "page_token": nxt or "", "has_more": has_more}

    fake_proxy.list_messages.side_effect = _list_msgs

    seen_shift1: list[str] = []
    res1 = fmi.scan_mailbox_folder(
        proxy=fake_proxy,
        ledger=prod_ledger,
        mailbox_key="user",
        folder_id="INBOX",
        initial_watermark_ms=initial_wm,
        max_top_pages=2,
        max_backfill_pages=2,
        on_message_id=lambda mid: (seen_shift1.append(mid) or ts_map[mid]),
    )
    # Shift 1: Segment 1 consumed 2 top pages (p1, p2) -> initialized backfill at p3;
    # Segment 2 consumed 2 backfill pages (p3, p4) -> saved backfill cursor at p5!
    assert res1["top_pages"] == 2
    assert res1["backfill_pages"] == 2
    assert res1["more_unfetched"] is True
    cur1 = prod_ledger.get_cursor("user", "INBOX")
    assert cur1 is not None
    assert cur1["backfill_page_token"] == "p5"
    assert cur1["candidate_new_watermark_ms"] == base_ms
    assert cur1["watermark_internal_date_ms"] == initial_wm  # NOT advanced yet!

    # Shift 2: New top mail arrived ("m_new1"), followed by m1 (reaches candidate - 10min junction!)
    pages_shift2 = {
        None: (["m_new1", "m2"], "p_top2", True),  # m2 is 1h before base_ms -> crosses junction!
        "p5": (["m9", "m10"], "p6", True),  # m10 crosses backfill floor!
        "p6": (["m11"], None, False),
    }
    current_pages[0] = pages_shift2
    seen_shift2: list[str] = []
    res2 = fmi.scan_mailbox_folder(
        proxy=fake_proxy,
        ledger=prod_ledger,
        mailbox_key="user",
        folder_id="INBOX",
        initial_watermark_ms=initial_wm,
        max_top_pages=2,
        max_backfill_pages=2,
        on_message_id=lambda mid: (seen_shift2.append(mid) or ts_map[mid]),
    )
    assert "m_new1" in seen_shift2
    assert "m10" in seen_shift2
    assert res2["more_unfetched"] is False
    cur2 = prod_ledger.get_cursor("user", "INBOX")
    assert cur2 is not None
    # Both top junction & backfill floor reached -> watermark advances to m_new1 & cursors cleared!
    assert cur2["watermark_internal_date_ms"] == ts_map["m_new1"]
    assert cur2["top_resume_page_token"] is None
    assert cur2["backfill_page_token"] is None
    assert cur2["candidate_new_watermark_ms"] is None


# ---------------------------------------------------------------------------
# 4. 3-Stage Idempotent Commit (including STAGE_IMAGE_QUEUE crash replay),
#    funda_ai.Store.index_pending backlog retry, shadow compare & rollback relabel
# ---------------------------------------------------------------------------


def test_3stage_commit_crash_replay_before_and_after_image_queue_and_index_pending(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    cli = _load_module("test_md_cli_s2_3stage", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    fmi = cli.feishu_ingest_helpers()
    import funda_ai

    png = _make_png_bytes()
    sales_eml = _make_eml_bytes(
        sender="analyst@gs.com",
        subject="GS Semi Update",
        body_text="AI server demand remains strong.",
        message_id="<gs-semi-1@gs.com>",
        html_body='<html><body><p>Chart:</p><img src="cid:chart1" width="400" height="300"/></body></html>',
        inline_png_cid="chart1",
        inline_png_bytes=png,
    )
    funda_eml = _make_eml_bytes(
        sender="fundaai@substack.com",
        subject="FUNDA AI Weekly Deep Dive",
        body_text="Detailed analysis https://fundaai.substack.com/p/weekly-deep-dive",
        message_id="<funda-1@substack.com>",
        x_mailgun_vars='{"category":"post"}',
        html_body='<html><body><a href="https://fundaai.substack.com/p/weekly-deep-dive">Read</a><img src="cid:fchart1" width="400" height="300"/></body></html>',
        inline_png_cid="fchart1",
        inline_png_bytes=png,
    )

    now_ms = int(datetime(2026, 11, 28, 10, 0, tzinfo=UTC).timestamp() * 1000)
    details = {
        ("user", "u-msg-1"): {
            "message_id": "u-msg-1",
            "internal_date": str(now_ms),
            "raw": _make_b64url(sales_eml),
            "attachments": [],
        },
        ("public", "p-msg-1"): {
            "message_id": "p-msg-1",
            "internal_date": str(now_ms + 1000),
            "raw": _make_b64url(funda_eml),
            "attachments": [],
        },
    }

    fake_proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    fake_proxy.bound_provider_account_id = "ou_test_stage"
    fake_proxy.bound_auth_epoch = 3
    fake_proxy.ingest_backend = "feishu_mail"
    fake_proxy.mode = "dual_feishu"
    fake_proxy.run_mode = "production"
    fake_proxy.list_messages.side_effect = lambda mb, **_kw: {
        "items": ["u-msg-1"] if mb == "user" else ["p-msg-1"],
        "has_more": False,
        "page_token": "",
    }
    fake_proxy.get_message.side_effect = lambda mb, mid: details[(mb, mid)]
    fake_proxy.check_epoch.return_value = None

    cfg = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": ["gs"]},
        "embedding": {"model": "gemini-embedding-2-preview"},
        "gmail": {"label_name": "MARKET-DIGEST", "label_id": "Label_1", "max_results": 50},
    }
    vec_conn = cli.init_db()
    out_file = cli.DIGEST_OUTPUT_DIR / "digest_2026-11-28_AM.json"

    def _fake_embed(texts: list[str], _cfg: Any) -> list[list[float]]:
        return [[0.1] * funda_ai.DIMS for _ in texts]

    # Inject crash BEFORE STAGE_IMAGE_QUEUE -> neither dedupe nor committed nor live chunks/queue written!
    def _fault_before_img(point: str) -> None:
        if point == "before_stage_image_queue":
            raise RuntimeError("injected crash before STAGE_IMAGE_QUEUE")

    with patch.object(cli, "embed_texts", create_autospec(cli.embed_texts, side_effect=_fake_embed)):
        with pytest.raises(RuntimeError, match="injected crash before STAGE_IMAGE_QUEUE"):
            cli._run_feishu_production_mailboxes(
                proxy=fake_proxy,
                mailboxes=["user"],
                config=cfg,
                date_str="2026-11-28",
                period="AM",
                out_file=out_file,
                prior_emails=[],
                prior_chunks=0,
                vec_conn=vec_conn,
                inject_fault_fn=_fault_before_img,
            )

    prod_ledger = fmi.FeishuLedger(fmi.prod_ledger_path(tmp_path))
    rec_mid = prod_ledger.get_message("user", "u-msg-1")
    assert rec_mid is not None
    assert rec_mid["status"] == "in_progress"
    assert rec_mid["stage_mask"] == fmi.STAGE_EMAIL_CHUNKS
    assert fmi.lookup_ingested_dedupe(vec_conn, rfc_message_id="<gs-semi-1@gs.com>", body_sha256="") is None
    assert vec_conn.execute("SELECT COUNT(*) FROM email_chunks").fetchone()[0] == 0
    assert list((tmp_path / "state" / "research-images" / "queue").glob("*.json")) == []
    assert not out_file.exists()

    # Inject crash AFTER STAGE_IMAGE_QUEUE (before STAGE_DIGEST_SNAPSHOT) -> Step 0 replays stage 2, stops before 3
    # Live image queue MUST still be empty (staged artifact only, reader-invisible until commit!).
    def _fault_after_img(point: str) -> None:
        if point == "after_stage_image_queue":
            raise RuntimeError("injected crash after STAGE_IMAGE_QUEUE")

    with patch.object(cli, "embed_texts", create_autospec(cli.embed_texts, side_effect=_fake_embed)):
        with pytest.raises(RuntimeError, match="injected crash after STAGE_IMAGE_QUEUE"):
            cli._run_feishu_production_mailboxes(
                proxy=fake_proxy,
                mailboxes=["user"],
                config=cfg,
                date_str="2026-11-28",
                period="AM",
                out_file=out_file,
                prior_emails=[],
                prior_chunks=0,
                vec_conn=vec_conn,
                inject_fault_fn=_fault_after_img,
            )
    # Staged image artifact persisted in reader-invisible staged_artifacts; live queue still empty!
    assert fmi.load_staged_artifact(tmp_path, "user", "u-msg-1", "image_job") is not None
    assert list((tmp_path / "state" / "research-images" / "queue").glob("*.json")) == []
    assert vec_conn.execute("SELECT COUNT(*) FROM email_chunks").fetchone()[0] == 0
    assert not out_file.exists()
    assert prod_ledger.get_message("user", "u-msg-1")["status"] == "in_progress"

    # Next run with no fault: Step 0 completes u-msg-1 AND processes public p-msg-1 (funda-ai)!
    with patch.object(cli, "embed_texts", create_autospec(cli.embed_texts, side_effect=_fake_embed)):
        res = cli._run_feishu_production_mailboxes(
            proxy=fake_proxy,
            mailboxes=["user", "public"],
            config=cfg,
            date_str="2026-11-28",
            period="AM",
            out_file=out_file,
            prior_emails=[],
            prior_chunks=0,
            vec_conn=vec_conn,
        )
    assert len(res["emails"]) == 2
    assert prod_ledger.get_message("user", "u-msg-1")["status"] == "committed"
    assert prod_ledger.get_message("public", "p-msg-1")["status"] == "committed"
    assert fmi.lookup_ingested_dedupe(vec_conn, rfc_message_id="<gs-semi-1@gs.com>", body_sha256="") is not None
    assert fmi.lookup_ingested_dedupe(vec_conn, rfc_message_id="<funda-1@substack.com>", body_sha256="") is not None
    assert vec_conn.execute("SELECT COUNT(*) FROM email_chunks").fetchone()[0] >= 1
    # Both sales-notes and funda-ai image jobs published to live queue ONLY after commit
    assert len(list((tmp_path / "state" / "research-images" / "queue").glob("*.json"))) == 2

    # funda_ai.Store.index_pending: simulate transient embedding failure -> returns partial;
    # next shift with 0 new emails still retries and completes indexing!
    with patch.object(
        cli, "embed_texts", create_autospec(cli.embed_texts, side_effect=RuntimeError("gemini 503"))
    ):
        funda_fail = cli.run_funda_index_pending(cfg, received_count=1)
    assert funda_fail["ok"] is False and funda_fail["status"] == "partial"

    with patch.object(cli, "embed_texts", create_autospec(cli.embed_texts, side_effect=_fake_embed)):
        funda_retry = cli.run_funda_index_pending(cfg, received_count=0)
    assert funda_retry["ok"] is True
    assert funda_retry["status"] == "ok"
    assert funda_retry["indexed_this_run"] == 1
    vec_conn.close()


def test_shadow_ledger_isolation_user_prod_plus_public_shadow_and_rollback_relabel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    cli = _load_module("test_md_cli_s2_shadow", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    fmi = cli.feishu_ingest_helpers()
    funda_eml = _make_eml_bytes(
        sender="fundaai@substack.com",
        subject="FUNDA Note",
        body_text="Research insight.",
        message_id="<funda-shadow-1@substack.com>",
    )
    now_ms = int(datetime(2026, 11, 28, 10, 0, tzinfo=UTC).timestamp() * 1000)
    fake_proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    fake_proxy.list_messages.return_value = {"items": ["pub-1"], "has_more": False, "page_token": ""}
    fake_proxy.get_message.return_value = {
        "message_id": "pub-1",
        "internal_date": str(now_ms),
        "raw": _make_b64url(funda_eml),
        "attachments": [],
    }
    cfg = {"email_sources": {"domains": ["gs.com"], "priority_senders": ["gs"]}}

    # Shadow run writes ONLY to feishu_shadow_ledger.sqlite, NOT feishu_ledger.sqlite!
    shadow_sum = cli._run_feishu_shadow_mailboxes(
        proxy=fake_proxy,
        shadow_mailboxes=["public"],
        config=cfg,
        date_str="2026-11-28",
        period="AM",
        prod_compare_items=[
            {
                "id": "feishu:user:u1",
                "source_type": "funda-ai",
                "rfc_message_id": "funda-shadow-1@substack.com",
                "body_sha256": fmi.canonical_body_sha256("Research insight."),
                "image_count": 0,
            },
            {
                "id": "feishu:user:u2",
                "source_type": "sales-notes",
                "rfc_message_id": "sales-only@gs.com",
                "body_sha256": "abc",
                "image_count": 0,
            },
        ],
        ingest_backend="feishu_user_prod_plus_public_shadow",
        prod_coverage={"pages": 1, "listed": 2, "more_unfetched": False, "failed_reads": 0},
    )
    assert shadow_sum["all_green"] is True
    assert shadow_sum["matched_by_rfc"] == 1
    assert shadow_sum["prod_only_count"] == 0  # sales-notes ignored when comparing public_only shadow
    assert fmi.shadow_ledger_path(tmp_path).is_file()
    assert not fmi.prod_ledger_path(tmp_path).exists()

    # Rollback dedupe + relabel test: Gmail returns an email already in ingested_mail_dedupe
    vec_conn = cli.init_db()
    fmi.record_ingested_dedupe(
        vec_conn,
        dedupe_key="rfc:already-feishu@gs.com",
        gmail_email_id=None,
        rfc_message_id="already-feishu@gs.com",
        body_sha256="deadbeef",
        source_channel="feishu_user",
        source_msg_id="user:u99",
    )
    gmail_batch = [
        {
            "id": "gm-dup-1",
            "from": "a@gs.com",
            "subject": "Dup",
            "body": "Body",
            "_mime_payload": {"payload": {"headers": [{"name": "Message-ID", "value": "<already-feishu@gs.com>"}]}},
        },
        {
            "id": "gm-new-2",
            "from": "a@gs.com",
            "subject": "New",
            "body": "Fresh body",
            "_mime_payload": {"payload": {"headers": [{"name": "Message-ID", "value": "<brand-new@gs.com>"}]}},
        },
    ]
    kept, relabel_ids = cli._filter_gmail_dedupe(gmail_batch, vec_conn)
    assert [e["id"] for e in kept] == ["gm-new-2"]
    assert relabel_ids == ["gm-dup-1"]
    vec_conn.close()


# ---------------------------------------------------------------------------
# 5. research_image_ingest: kind=='feishu' via UDS proxy & channel_paused
# ---------------------------------------------------------------------------


def test_research_image_ingest_feishu_proxy_and_channel_paused_preserves_attempts(
    tmp_path: Path,
) -> None:
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))
    import research_images
    import research_image_ingest

    proxy_mod = _load_module("test_uds_proxy_img", SCRIPTS_DIR / "feishu_mail_uds_proxy.py")
    png_bytes = _make_png_bytes()

    store = research_images.ImageStore(tmp_path)
    # Stub embedding so zero external network calls happen
    import numpy as np

    def _fake_store_embed(*_args: Any, **_kw: Any) -> Any:
        return np.ones(research_images.DIMS, dtype=np.float32)

    store.embed = create_autospec(store.embed, side_effect=_fake_store_embed)

    feishu_job_payload = {
        "mime_payload": {"payload": {"mimeType": "text/plain", "headers": [], "body": {}}},
        "mailbox_key": "public",
        "feishu_message_id": "fm-img-1",
        "attachments": [
            {"id": "att-1", "filename": "revenue_chart.png", "mime_type": "image/png", "cid": ""}
        ],
    }
    enq = research_images.enqueue(
        "sales-notes",
        "feishu:public:fm-img-1",
        "feishu",
        feishu_job_payload,
        {
            "title": "Chart Note",
            "date": "2026-11-28",
            "original_source": "gs@gs.com",
            "mailbox_key": "public",
            "feishu_message_id": "fm-img-1",
        },
        root=tmp_path,
    )
    job_file = tmp_path / "state" / "research-images" / "queue" / f"{enq['job']}.json"

    # 1. During rollback (proxy_ctx=None), public mailbox kind=='feishu' marks channel_paused and preserves attempts == 0!
    res_paused = research_image_ingest.process(store, source="sales-notes", proxy_ctx=None)
    assert res_paused["ok"] is True
    assert res_paused["paused"] == 1
    assert res_paused["errors"] == 0
    saved_job = json.loads(job_file.read_text(encoding="utf-8"))
    assert saved_job["attempts"] == 0
    assert saved_job["results"]["feishu_att:att-1"]["status"] == "channel_paused"

    # 2. When Feishu proxy is active, downloads via parent UDS proxy in memory & indexes!
    def _fake_http_json(method: str, url: str, **_kw: Any) -> tuple[int, dict[str, Any]]:
        assert "attachments/download_url" in url
        return 200, {"code": 0, "data": {"download_urls": [{"download_url": "https://feishu.cdn/signed"}]}}

    def _fake_http_bytes(url: str, **_kw: Any) -> tuple[int, bytes]:
        assert url == "https://feishu.cdn/signed"
        return 200, png_bytes

    bundle = {
        "mode": "public_only",
        "run_mode": "production",
        "ingest_backend": "legacy_gws_plus_feishu_public",
        "production_source": "legacy_gws_plus_feishu_public",
        "shadow_source": None,
        "mail_exchange_handle": "h",
        "user_mailbox": None,
        "public_mailbox": {
            "tenant_access_token": "t-at",
            "expires_at": 9_999_999_999,
            "mailbox_id": "research@company.com",
        },
    }
    proxy = proxy_mod.FeishuMailReadOnlyUdsProxy(
        bundle,
        http_json_fn=_fake_http_json,
        http_bytes_fn=_fake_http_bytes,
    )
    desc = {
        **proxy.child_descriptor(),
        "uds_socket_path": "/tmp/inproc-test.sock",
    }

    def _inproc_proxy_fetch(
        proxy_ctx: dict[str, Any], mailbox_key: str, feishu_message_id: str, attachment_id: str
    ) -> bytes:
        resp = proxy.handle_request(
            {
                "session_secret": proxy_ctx["session_secret"],
                "action": "get_attachment_download_url",
                "mailbox": mailbox_key,
                "params": {
                    "message_id": feishu_message_id,
                    "attachment_ids": [attachment_id],
                    "download_bytes": True,
                },
            }
        )
        assert resp["ok"] is True
        return base64.b64decode(resp["data"]["content_b64"].encode("ascii"))

    with patch.object(
        research_image_ingest,
        "_call_feishu_attachment_proxy",
        create_autospec(
            research_image_ingest._call_feishu_attachment_proxy,
            side_effect=_inproc_proxy_fetch,
        ),
    ):
        res_ok = research_image_ingest.process(
            store,
            source="sales-notes",
            proxy_ctx=desc,
        )
    assert res_ok["ok"] is True
    assert res_ok["indexed"] == 1
    assert res_ok["pending_jobs"] == 0


# ---------------------------------------------------------------------------
# 6. Market Digest Tools: Legacy vs v2 Prepare & Read Epoch Check
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_market_digest_tools_prepare_legacy_vs_v2_and_read_epoch_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_id = str(uuid.uuid4())
    exec_id = str(uuid.uuid4())
    monkeypatch.setenv("DALTON_MARKET_DIGEST_OWNER_ID", owner_id)
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", "adm-secret-1")
    monkeypatch.setenv("DALTON_MAIL_INGEST_BACKEND", "legacy_gws")

    posted: list[tuple[str, dict[str, Any]]] = []

    async def _fake_post_json(path: str, body: dict[str, Any], timeout: float) -> tuple[int, dict[str, Any]]:
        posted.append((path, dict(body)))
        if path == md_tools._PREPARE_PATH:
            if body.get("reuse_only") is True:
                return 200, {
                    "ok": False,
                    "usable": False,
                    "preparation_status": "mail_fetch_required",
                    "reason": "mail_fetch_required",
                    "period": "AM",
                    "automation_execution_id": exec_id,
                }
            return 200, {
                "ok": True,
                "usable": True,
                "preparation_status": "ready",
                "period": "AM",
                "started_hkt_date": "2026-11-28",
                "authoritative_date": "2026-11-28",
                "execution_id": uuid.uuid4().hex,
                "automation_execution_id": exec_id,
                "batch_id": "AM/2026-11-28",
                "hashes": {"input_sha256": "a" * 64},
            }
        if path == md_tools._READ_PATH:
            return 200, {
                "ok": True,
                "usable": True,
                "truncated": False,
                "period": "AM",
                "date": "2026-11-28",
                "authoritative_date": "2026-11-28",
                "batch_id": "AM/2026-11-28",
                "preparation_status": "ready",
                "degraded": False,
                "content_sha256": "b" * 64,
                "hashes": {"input_sha256": "a" * 64},
                "offset": 0,
                "max_chars": 16000,
                "total_chars": 12,
                "next_offset": None,
                "text": "stored-batch",
            }
        return 200, {"ok": True}

    tools = md_tools.create_market_digest_tools()
    md_tool = tools[0]
    ident = _sample_owner_identity(owner_id, exec_id)

    with (
        patch.object(md_tools, "extract_automation_turn_identity", create_autospec(md_tools.extract_automation_turn_identity, return_value=ident)),
        patch.object(md_tools, "is_internal_or_admin", create_autospec(md_tools.is_internal_or_admin, return_value=True)),
        patch.object(
            md_tools,
            "authorize_market_digest_execution",
            create_autospec(md_tools.authorize_market_digest_execution, return_value={"ok": True}),
        ),
        patch.object(
            md_tools,
            "_post_json",
            create_autospec(md_tools._post_json, side_effect=_fake_post_json),
        ),
    ):
        # 1. Default legacy_gws sends exact 2-key body
        out_raw = await md_tool.ainvoke(
            {"period": "AM", "action": "prepare"},
            config={"configurable": {}},
        )
        out = json.loads(out_raw)
        assert out["ok"] is True
        assert set(posted[-1][1]) == {"period", "automation_execution_id"}

        # 2. Under Feishu backend, if live auth fails during prepare, tool refuses with error code
        monkeypatch.setenv("DALTON_MAIL_INGEST_BACKEND", "feishu_user_only")
        with patch.object(
            md_tools,
            "build_market_digest_mail_bundle",
            create_autospec(
                md_tools.build_market_digest_mail_bundle,
                side_effect=md_mail.MailExchangeError("integration_epoch_revoked", "Revoked."),
            ),
        ):
            prep_fail_raw = await md_tool.ainvoke(
                {"period": "AM", "action": "prepare"},
                config={"configurable": {}},
            )
            prep_fail_out = json.loads(prep_fail_raw)
            assert prep_fail_out["ok"] is False
            assert prep_fail_out["code"] == "integration_epoch_revoked"

        # 3. Reading already-stored research batches succeeds normally without auth-epoch gating
        read_raw = await md_tool.ainvoke(
            {"period": "AM", "action": "read"},
            config={"configurable": {}},
        )
        read_out = json.loads(read_raw)
        assert read_out["ok"] is True



# ---------------------------------------------------------------------------
# 7. Step 2 Round 2 Regression Tests (Items 2-8)
# ---------------------------------------------------------------------------




@pytest.mark.asyncio
async def test_s2_r2_item3_live_fetch_auth_validation_and_alarm_on_disconnect_or_switch(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Item 3 (updated for 2026-11-28 decision):
    Live fetching always uses the current valid authorization; mid-shift disconnect, revocation,
    or account/epoch switch immediately stops the shift's token exchange and logs ALARM."""
    import logging

    owner_id = str(uuid.uuid4())
    exec_id = str(uuid.uuid4())
    monkeypatch.setenv("DALTON_MARKET_DIGEST_OWNER_ID", owner_id)
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", "adm-secret-item3")
    monkeypatch.setenv("DALTON_FEISHU_PUBLIC_MAILBOX_ID", "funda@everflowinv.com")
    monkeypatch.setenv("DALTON_MAIL_INGEST_BACKEND", "feishu_user_only")

    now = datetime.now(UTC)
    fresh_ep1 = FreshAccessToken(
        access_token="u-at-ep1",
        provider="feishu",
        service="mail",
        oauth_client_id="cli_app",
        provider_account_id="ou_acct_1",
        auth_epoch=1,
        token_generation=1,
        granted_scopes=" ".join(sorted(FEISHU_MAIL_READONLY_SCOPES)),
        expires_at=now + timedelta(seconds=3600),
    )
    fresh_ep2 = FreshAccessToken(
        access_token="u-at-ep2",
        provider="feishu",
        service="mail",
        oauth_client_id="cli_app",
        provider_account_id="ou_acct_2",
        auth_epoch=2,
        token_generation=1,
        granted_scopes=" ".join(sorted(FEISHU_MAIL_READONLY_SCOPES)),
        expires_at=now + timedelta(seconds=3600),
    )
    conn_ep1 = _sample_feishu_conn_row(owner_id, account_id="ou_acct_1", auth_epoch=1)
    conn_ep2 = _sample_feishu_conn_row(owner_id, account_id="ou_acct_2", auth_epoch=2)
    ident = _sample_owner_identity(owner_id, exec_id)

    # 1. Active shift starts with current valid auth (ou_acct_1, epoch 1)
    with (
        patch.object(
            md_mail,
            "ensure_fresh_access_token",
            create_autospec(md_mail.ensure_fresh_access_token, return_value=fresh_ep1),
        ),
        patch.object(
            integrations_db,
            "is_integration_epoch_revoked",
            create_autospec(integrations_db.is_integration_epoch_revoked, return_value=False),
        ),
        patch.object(
            integrations_db,
            "get_connection",
            create_autospec(integrations_db.get_connection, return_value=conn_ep1),
        ),
    ):
        b1 = await md_mail.build_market_digest_mail_bundle(identity=ident, period="AM")
    assert b1 is not None
    assert b1["user_mailbox"]["provider_account_id"] == "ou_acct_1"
    assert b1["user_mailbox"]["auth_epoch"] == 1
    handle_ep1 = b1["mail_exchange_handle"]

    # 2. Mid-shift account switch / disconnect: exchanging old handle MUST fail & emit ALARM
    caplog.clear()
    with caplog.at_level(logging.ERROR):
        with (
            patch.object(
                md_mail,
                "authorize_market_digest_execution",
                create_autospec(md_mail.authorize_market_digest_execution, return_value={"ok": True}),
            ),
            patch.object(
                integrations_db,
                "is_integration_epoch_revoked",
                create_autospec(integrations_db.is_integration_epoch_revoked, return_value=False),
            ),
            patch.object(
                integrations_db,
                "get_connection",
                create_autospec(integrations_db.get_connection, return_value=conn_ep2),
            ),
        ):
            with pytest.raises(md_mail.MailExchangeError) as exc_switch:
                await md_mail.exchange_market_digest_mail_token(
                    mail_exchange_handle=handle_ep1,
                    check_only=True,
                )
    assert exc_switch.value.code == "integration_epoch_revoked"
    assert any("ALARM:" in rec.message for rec in caplog.records)

    # 3. Next shift can start cleanly using the newly active account/epoch (ou_acct_2, epoch 2)
    ident_next = _sample_owner_identity(owner_id, str(uuid.uuid4()))
    with (
        patch.object(
            md_mail,
            "ensure_fresh_access_token",
            create_autospec(md_mail.ensure_fresh_access_token, return_value=fresh_ep2),
        ),
        patch.object(
            integrations_db,
            "is_integration_epoch_revoked",
            create_autospec(integrations_db.is_integration_epoch_revoked, return_value=False),
        ),
        patch.object(
            integrations_db,
            "get_connection",
            create_autospec(integrations_db.get_connection, return_value=conn_ep2),
        ),
    ):
        b2 = await md_mail.build_market_digest_mail_bundle(identity=ident_next, period="PM")
    assert b2 is not None
    assert b2["user_mailbox"]["provider_account_id"] == "ou_acct_2"
    assert b2["user_mailbox"]["auth_epoch"] == 2


def test_s2_r2_item4_staged_invisible_on_epoch_fail_and_parent_rejects_uncommitted_batch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 4: Before epoch check passes, vector DB/image queue/formal snapshot are untouched;
    parent `_select_digest` rejects uncommitted snapshot without valid epoch-bound `mail_commit`,
    and `_resume` completes staged batch under original epoch."""
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    cli = _load_module("test_md_cli_s2_r2_item4", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    fmi = cli.feishu_ingest_helpers()
    import funda_ai

    sales_eml = _make_eml_bytes(
        sender="analyst@gs.com",
        subject="GS Semi Note",
        body_text="HBM demand remains strong across hyperscalers.",
        message_id="<gs-item4@gs.com>",
        html_body='<html><body><img src="cid:img4" width="300" height="200"/></body></html>',
        inline_png_cid="img4",
        inline_png_bytes=_make_png_bytes(),
    )
    now_ms = int(datetime(2026, 11, 28, 10, 0, tzinfo=UTC).timestamp() * 1000)

    fake_proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    fake_proxy.bound_provider_account_id = "ou_item4"
    fake_proxy.bound_auth_epoch = 7
    fake_proxy.ingest_backend = "feishu_user_only"
    fake_proxy.mode = "user_only"
    fake_proxy.run_mode = "production"
    fake_proxy.list_messages.return_value = {"items": ["u-item4-1"], "has_more": False, "page_token": ""}
    fake_proxy.get_message.return_value = {
        "message_id": "u-item4-1",
        "internal_date": str(now_ms),
        "raw": _make_b64url(sales_eml),
        "attachments": [],
    }
    # Simulate epoch revoked right at final pre-commit epoch check!
    fake_proxy.check_epoch.side_effect = fmi.EpochRevokedError("integration_epoch_revoked")

    cfg = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": ["gs"]},
        "embedding": {"model": "gemini-embedding-2-preview"},
    }
    vec_conn = cli.init_db()
    out_file = cli.DIGEST_OUTPUT_DIR / "digest_2026-11-28_AM.json"

    def _fake_embed(texts: list[str], _cfg: Any) -> list[list[float]]:
        return [[0.1] * funda_ai.DIMS for _ in texts]

    with patch.object(cli, "embed_texts", create_autospec(cli.embed_texts, side_effect=_fake_embed)):
        with pytest.raises(fmi.EpochRevokedError):
            cli._run_feishu_production_mailboxes(
                proxy=fake_proxy,
                mailboxes=["user"],
                config=cfg,
                date_str="2026-11-28",
                period="AM",
                out_file=out_file,
                prior_emails=[],
                prior_chunks=0,
                vec_conn=vec_conn,
            )

    # All 3 live reader-visible outputs MUST remain empty!
    assert vec_conn.execute("SELECT COUNT(*) FROM email_chunks").fetchone()[0] == 0
    assert vec_conn.execute("SELECT COUNT(*) FROM ingested_mail_dedupe").fetchone()[0] == 0
    assert list((tmp_path / "state" / "research-images" / "queue").glob("*.json")) == []
    assert not out_file.exists()
    vec_conn.close()

    # Part B: Parent `_select_digest` rejects uncommitted snapshot without valid epoch-bound `mail_commit`
    mdi = _load_module("test_mdi_s2_r2_item4", SCRIPTS_DIR / "market_digest_inputs.py")
    digest_dir = tmp_path / "parent_digest_out"
    digest_dir.mkdir(parents=True)
    snap_path = digest_dir / "digest_2026-11-28_AM.json"
    snap_path.write_text(
        json.dumps(
            {
                "ok": True,
                "status": "emails_fetched",
                "date": "2026-11-28",
                "period": "AM",
                "emails": [{"id": "e1", "from": "a@gs.com", "subject": "S", "body": "B"}],
            }
        ),
        encoding="utf-8",
    )
    prepare_cfg = SimpleNamespace(digest_output_dir=digest_dir)
    attempt = {
        "period": "AM",
        "started_hkt_date": "2026-11-28",
        "started_unix": 0.0,
        "may_cross_midnight": False,
        "mail_production_source": "feishu_user_only",
    }
    doc, _raw, kind, err = mdi._select_digest(prepare_cfg, attempt, None)
    assert doc is None and kind == "error" and err == "uncommitted_mail_batch"

    # Snapshot with missing batch_id in mail_commit is also rejected
    snap_path.write_text(
        json.dumps(
            {
                "ok": True,
                "status": "emails_fetched",
                "date": "2026-11-28",
                "period": "AM",
                "emails": [{"id": "e1", "from": "a@gs.com", "subject": "S", "body": "B"}],
                "mail_commit": {
                    "committed": True,
                    "ingest_backend": "feishu_user_only",
                },
            }
        ),
        encoding="utf-8",
    )
    doc2, _raw2, kind2, err2 = mdi._select_digest(prepare_cfg, attempt, None)
    assert doc2 is None and kind2 == "error" and err2 == "uncommitted_mail_batch"

    # Even with JSON `committed: True`, missing SQLite email_batch_commits row MUST be rejected!
    snap_path.write_text(
        json.dumps(
            {
                "ok": True,
                "status": "emails_fetched",
                "date": "2026-11-28",
                "period": "AM",
                "emails": [{"id": "e1", "from": "a@gs.com", "subject": "S", "body": "B"}],
                "mail_commit": {
                    "committed": True,
                    "batch_id": "batch-ok-r2-item4",
                    "ingest_backend": "feishu_user_only",
                },
            }
        ),
        encoding="utf-8",
    )
    doc_uncommitted, _raw_u, kind_u, err_u = mdi._select_digest(prepare_cfg, attempt, None)
    assert doc_uncommitted is None and kind_u == "error" and err_u == "uncommitted_mail_batch"

    # Once the single persisted SQLite email_batch_commits record is written, recovery accepts it!
    vdb_path = prepare_cfg.digest_output_dir.parent / "vectors.db"
    vconn = sqlite3.connect(str(vdb_path))
    fmi.ensure_batch_commit_table(vconn)
    fmi.record_batch_commit(
        vconn,
        batch_id="batch-ok-r2-item4",
        ingest_backend="feishu_user_only",
        bound_provider_account_id="ou_1",
        bound_auth_epoch=7,
        date_str="2026-11-28",
        period="AM",
        commit=True,
    )
    vconn.close()
    doc3, _raw3, kind3, err3 = mdi._select_digest(prepare_cfg, attempt, None)
    assert doc3 is not None and kind3 == "file" and err3 is None


def test_s2_r2_item5_shadow_all_green_completeness_routing_and_six_shift_streak(
    tmp_path: Path,
) -> None:
    """Item 5: all_green requires complete scan coverage on both paths, zero failed reads,
    and identical source_type routing; incomplete shifts break and never count toward 6 consecutive shifts."""
    fmi = _load_module("test_fmi_s2_r2_item5", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")

    base_shadow = [
        {
            "mailbox_key": "user",
            "feishu_message_id": "fm-1",
            "source_type": "sales-notes",
            "rfc_message_id": "m1@gs.com",
            "body_sha256": "aaa",
            "image_count": 0,
        }
    ]
    base_prod = [
        {
            "id": "gm-1",
            "source_type": "sales-notes",
            "rfc_message_id": "m1@gs.com",
            "body_sha256": "aaa",
            "image_count": 0,
        }
    ]

    # 1. Truncated shadow coverage -> NOT all_green
    rep_trunc = fmi.build_shadow_compare_report(
        shadow_items=base_shadow,
        prod_items=base_prod,
        date_str="2026-11-25",
        period="AM",
        ingest_backend="shadow_compare",
        shadow_coverage={"pages": 25, "listed": 500, "more_unfetched": True, "failed_reads": 0},
        prod_coverage={"more_unfetched": False, "failed_reads": 0},
    )
    assert rep_trunc["all_green"] is False
    assert "shadow_coverage_incomplete" in rep_trunc["all_green_reasons"]

    # 2. Detail read failure -> NOT all_green
    rep_fail_read = fmi.build_shadow_compare_report(
        shadow_items=base_shadow,
        prod_items=base_prod,
        date_str="2026-11-25",
        period="PM",
        ingest_backend="shadow_compare",
        shadow_coverage={"pages": 1, "listed": 1, "more_unfetched": False, "failed_reads": 1},
        prod_coverage={"more_unfetched": False, "failed_reads": 0},
        shadow_failed_reads=1,
    )
    assert rep_fail_read["all_green"] is False
    assert "shadow_read_failed" in rep_fail_read["all_green_reasons"]

    # 3. Source-type routing mismatch -> NOT all_green and auditable diff retained
    rep_route_diff = fmi.build_shadow_compare_report(
        shadow_items=base_shadow,
        prod_items=[{**base_prod[0], "source_type": "funda-ai"}],
        date_str="2026-11-26",
        period="AM",
        ingest_backend="shadow_compare",
    )
    assert rep_route_diff["all_green"] is False
    assert "source_type_mismatch" in rep_route_diff["all_green_reasons"]
    assert len(rep_route_diff["source_type_diffs"]) == 1
    assert rep_route_diff["source_type_diffs"][0]["feishu_source_type"] == "sales-notes"
    assert rep_route_diff["source_type_diffs"][0]["prod_source_type"] == "funda-ai"

    # 4. Consecutive 6-shift counter: 5 green + 1 incomplete + 5 green -> streak is 5 (NOT 6)!
    shifts = [
        ("2026-11-20", "AM", True),
        ("2026-11-20", "PM", True),
        ("2026-11-21", "AM", True),
        ("2026-11-21", "PM", True),
        ("2026-11-22", "AM", True),
        ("2026-11-22", "PM", False),  # incomplete shift breaks streak!
        ("2026-11-23", "AM", True),
        ("2026-11-23", "PM", True),
        ("2026-11-24", "AM", True),
        ("2026-11-24", "PM", True),
        ("2026-11-25", "AM", True),
    ]
    for d_str, per, is_complete in shifts:
        rep = fmi.build_shadow_compare_report(
            shadow_items=base_shadow,
            prod_items=base_prod,
            date_str=d_str,
            period=per,
            ingest_backend="shadow_compare",
            shadow_coverage={"more_unfetched": not is_complete, "failed_reads": 0},
            prod_coverage={"more_unfetched": False, "failed_reads": 0},
        )
        fmi.write_shadow_compare_report(tmp_path, rep, shift_succeeded=True)
    streak5 = fmi.count_consecutive_green_shadow_shifts(tmp_path, required=6)
    assert streak5["consecutive_green"] == 5
    assert streak5["ready_for_cutover"] is False

    # Adding 6th consecutive complete green shift reaches ready_for_cutover=True
    rep6 = fmi.build_shadow_compare_report(
        shadow_items=base_shadow,
        prod_items=base_prod,
        date_str="2026-11-25",
        period="PM",
        ingest_backend="shadow_compare",
        shadow_coverage={"more_unfetched": False, "failed_reads": 0},
        prod_coverage={"more_unfetched": False, "failed_reads": 0},
    )
    fmi.write_shadow_compare_report(tmp_path, rep6, shift_succeeded=True)
    streak6 = fmi.count_consecutive_green_shadow_shifts(tmp_path, required=6)
    assert streak6["consecutive_green"] == 6
    assert streak6["ready_for_cutover"] is True


def test_s2_r2_item6_fixed_top_junction_floor_and_continuous_incoming_mail_during_resume(
    tmp_path: Path,
) -> None:
    """Item 6: Persist fixed top_target_floor_ms across multi-shift top resumes; preserve uncovered
    top gap when deep backfill finishes first, and catch continuous incoming mail without skipping."""
    fmi = _load_module("test_fmi_s2_r2_item6", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    ledger = fmi.FeishuLedger(fmi.prod_ledger_path(tmp_path))

    t0 = 2_000_000_000_000
    hour = 3_600_000
    initial_wm = t0 - 10 * hour

    # Live mailbox list (newest first) that grows with continuous incoming mail between shifts!
    mailbox_msgs: list[tuple[str, int]] = [
        ("m1", t0 - 1 * hour),
        ("m2", t0 - 2 * hour),
        ("m3", t0 - 3 * hour),
        ("m4", t0 - 70 * hour),  # below initial_wm - 48h -> finishes deep backfill
    ]
    ts_map = dict(mailbox_msgs)
    all_seen: set[str] = set()

    def _list_from_mailbox(
        _mb: str,
        *,
        folder_id: str = "INBOX",
        page_size: int = 20,
        page_token: str | None = None,
    ) -> dict[str, Any]:
        _ = folder_id, page_size
        # Page tokens point to a specific message ID (cursor after previous item) so prepending
        # newer messages does not lose the resume position.
        if page_token is None:
            idx = 0
        else:
            ids_now = [m[0] for m in mailbox_msgs]
            idx = ids_now.index(page_token)
        item = mailbox_msgs[idx][0]
        next_tok = mailbox_msgs[idx + 1][0] if idx + 1 < len(mailbox_msgs) else ""
        return {"items": [item], "has_more": bool(next_tok), "page_token": next_tok}

    fake_proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    fake_proxy.list_messages.side_effect = _list_from_mailbox

    # Shift 1 (budget: top=1, backfill=1): scans m1 -> sets backfill_tok="m2", candidate_wm=t(m1);
    # backfill scans m2 -> sets backfill_tok="m3".
    fmi.scan_mailbox_folder(
        proxy=fake_proxy,
        ledger=ledger,
        mailbox_key="user",
        folder_id="INBOX",
        initial_watermark_ms=initial_wm,
        max_top_pages=1,
        max_backfill_pages=1,
        on_message_id=lambda mid: (all_seen.add(mid) or ts_map[mid]),
    )
    c1 = ledger.get_cursor("user", "INBOX")
    assert c1 is not None and c1["backfill_page_token"] == "m3"
    assert c1["candidate_new_watermark_ms"] == ts_map["m1"]

    # Between Shift 1 and Shift 2: 2 new messages (new2, new1) arrive at the top!
    mailbox_msgs = [("new2", t0 + 2 * hour), ("new1", t0 + 1 * hour)] + mailbox_msgs
    ts_map.update({"new2": t0 + 2 * hour, "new1": t0 + 1 * hour})

    # Shift 2 (budget: top=1, backfill=2):
    # - Top scans new2 (stops before fixed junction floor t(m1)-10m!) -> persists top_resume_tok="new1"
    #   AND fixed top_target_floor_ms = t(m1) - 10m!
    # - Backfill scans m3, m4 -> FINISHES deep backfill while top_resume_tok is STILL pending!
    fmi.scan_mailbox_folder(
        proxy=fake_proxy,
        ledger=ledger,
        mailbox_key="user",
        folder_id="INBOX",
        initial_watermark_ms=initial_wm,
        max_top_pages=1,
        max_backfill_pages=2,
        on_message_id=lambda mid: (all_seen.add(mid) or ts_map[mid]),
    )
    c2 = ledger.get_cursor("user", "INBOX")
    assert c2 is not None
    assert c2["backfill_page_token"] is None  # deep backfill finished first!
    assert c2["top_resume_page_token"] == "new1"  # uncovered top gap preserved!
    assert c2["top_target_floor_ms"] == ts_map["m1"] - fmi.TOP_JUNCTION_OVERLAP_10M_MS
    assert c2["watermark_internal_date_ms"] == initial_wm  # watermark held until top debt closed!

    # Between Shift 2 and Shift 3: ANOTHER continuous incoming message (new3) arrives at the top!
    mailbox_msgs = [("new3", t0 + 3 * hour)] + mailbox_msgs
    ts_map["new3"] = t0 + 3 * hour

    # Shift 3 (budget: top=6, backfill=2):
    # Resumes top_resume_tok="new1" down to FIXED top_target_floor_ms (catching new1, m1, m2),
    # then sweeps page 1 with remaining budget to catch continuous incoming mail new3 down to new1!
    r3 = fmi.scan_mailbox_folder(
        proxy=fake_proxy,
        ledger=ledger,
        mailbox_key="user",
        folder_id="INBOX",
        initial_watermark_ms=initial_wm,
        max_top_pages=6,
        max_backfill_pages=2,
        on_message_id=lambda mid: (all_seen.add(mid) or ts_map[mid]),
    )
    # EVERY single message (including new1 in the resumed gap AND new3 arrived during resume) was seen!
    assert {"new3", "new2", "new1", "m1", "m2", "m3", "m4"}.issubset(all_seen)
    c3 = r3["cursor"]
    assert c3["top_resume_page_token"] is None
    assert c3["top_target_floor_ms"] is None
    assert c3["watermark_internal_date_ms"] == ts_map["new3"]


def test_s2_r2_item7_backfill_keeps_transient_failures_retryable_and_upgrades_sha256_to_rfc(
    tmp_path: Path,
) -> None:
    """Item 7: Transient gws errors (429/timeout/401) stay retryable without sha256 fallback;
    confirmed 404/no-header uses sha256 fallback; existing sha256 row upgrades to standard RFC key."""
    fmi = _load_module("test_fmi_s2_r2_item7", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    conn = sqlite3.connect(str(tmp_path / "vectors.db"))
    conn.execute(
        """
        CREATE TABLE email_chunks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            date TEXT NOT NULL,
            email_id TEXT,
            message_id TEXT,
            sender TEXT,
            subject TEXT,
            chunk_index INTEGER,
            content TEXT NOT NULL
        )
        """
    )
    for eid, body in [
        ("gm-rate-limit", "From: a@gs.com\nSubject: S1\n\nBody rate limited."),
        ("gm-timeout", "From: a@gs.com\nSubject: S2\n\nBody timed out."),
        ("gm-auth", "From: a@gs.com\nSubject: S3\n\nBody auth err."),
        ("gm-no-hdr", "From: a@gs.com\nSubject: S4\n\nBody no header."),
        ("gm-upgrade", "From: a@gs.com\nSubject: S5\n\nBody previously sha256."),
    ]:
        conn.execute(
            "INSERT INTO email_chunks (date, email_id, message_id, sender, subject, chunk_index, content) VALUES (?,?,?,?,?,?,?)",
            ("2026-11-28", eid, None, "a@gs.com", "S", 0, body),
        )
    conn.commit()
    fmi.ensure_dedupe_table(conn)
    # Pre-seed gm-upgrade with an existing sha256 fallback key
    old_sha = fmi.canonical_body_sha256("Body previously sha256.")
    fmi.record_ingested_dedupe(
        conn,
        dedupe_key=f"sha256:{old_sha}",
        gmail_email_id="gm-upgrade",
        rfc_message_id="",
        body_sha256=old_sha,
        source_channel="legacy_gws_backfill",
        source_msg_id="gm-upgrade",
    )

    def _run1_meta(eid: str) -> dict[str, Any]:
        if eid == "gm-rate-limit":
            raise RuntimeError("HTTP 429 Too Many Requests: rate limit exceeded")
        if eid == "gm-timeout":
            raise TimeoutError("request timed out")
        if eid == "gm-auth":
            raise RuntimeError("HTTP 401 Unauthorized: token expired")
        if eid == "gm-no-hdr":
            return {"id": eid, "payload": {"headers": [{"name": "Subject", "value": "S4"}]}}
        if eid == "gm-upgrade":
            return {"id": eid, "payload": {"headers": [{"name": "Message-ID", "value": "<UPGRADED@GS.COM>"}]}}
        raise AssertionError(eid)

    r1 = fmi.backfill_dedupe_keys(conn, gws_get_metadata_fn=_run1_meta)
    assert r1["ok"] is False
    assert r1["retryable_errors"] == 3
    assert r1["backfilled_sha256"] == 1  # ONLY gm-no-hdr got sha256 fallback!
    assert r1["upgraded_rfc"] == 1  # gm-upgrade upgraded to standard RFC key!
    # Transient failures MUST NOT have written sha256 fallback keys
    for eid in ("gm-rate-limit", "gm-timeout", "gm-auth"):
        row = conn.execute("SELECT 1 FROM ingested_mail_dedupe WHERE gmail_email_id = ?", (eid,)).fetchone()
        assert row is None
    # gm-upgrade now has standard rfc:upgraded@gs.com key
    assert fmi.lookup_ingested_dedupe(conn, rfc_message_id="<upgraded@gs.com>", body_sha256="") is not None

    # Second run after transient errors clear: all 3 retry and succeed with RFC keys!
    def _run2_meta(eid: str) -> dict[str, Any]:
        if eid in ("gm-rate-limit", "gm-timeout", "gm-auth"):
            return {"id": eid, "payload": {"headers": [{"name": "Message-ID", "value": f"<{eid}@gs.com>"}]}}
        if eid == "gm-no-hdr":
            return {"id": eid, "payload": {"headers": [{"name": "Subject", "value": "S4"}]}}
        raise AssertionError(f"should already have RFC key: {eid}")

    r2 = fmi.backfill_dedupe_keys(conn, gws_get_metadata_fn=_run2_meta)
    assert r2["ok"] is True
    assert r2["retryable_errors"] == 0
    assert r2["backfilled_rfc"] == 3
    conn.close()


def test_s2_r2_item8_self_test_requires_mailboxes_and_redacts_diagnostics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Item 8: self-test checks each required mailbox per mode, fails when proxy descriptor missing,
    and emits only status & stable error codes (no Gemini key prefix, no raw SDK exception text)."""
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    monkeypatch.setenv("DALTON_MAIL_INGEST_BACKEND", "feishu_mail")
    secret_key = "AIzaSySUPERSECRETKEY1234567890"
    monkeypatch.setenv("GEMINI_API_KEY", secret_key)
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    cli = _load_module("test_md_cli_s2_r2_item8", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.JSON_MODE = True

    cfg = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": ["gs"]},
        "embedding": {"model": "gemini-embedding-2-preview"},
        "sections": [],
    }
    args = SimpleNamespace(mail_proxy_stdin=False)

    # Use create_autospec on real google.genai.Client & google.genai.models.Models
    # (no handwritten **kwargs stubs) while preserving sensitive SDK exception redaction test.
    import google.genai as real_genai
    from google.genai.models import Models as RealGenaiModels

    fake_models = create_autospec(RealGenaiModels, instance=True)
    fake_models.embed_content.side_effect = RuntimeError("RAW_SDK_ERROR_LEAK api_key=AIzaSySUPERSECRET")
    fake_client_inst = create_autospec(real_genai.Client, instance=True)
    fake_client_inst.models = fake_models
    fake_client_cls = create_autospec(real_genai.Client, return_value=fake_client_inst)

    # 1. JSON mode: exits non-zero (1) on failure and emits fixed error codes without secrets
    with patch.object(real_genai, "Client", fake_client_cls):
        with pytest.raises(SystemExit) as exc_json:
            cli.cmd_self_test(args, cfg)
    assert exc_json.value.code == 1

    out_text = capsys.readouterr().out
    payload = json.loads(out_text)
    assert payload["ok"] is False
    assert payload["backend"] == "feishu_mail"
    checks = payload["checks"]
    # Both required mailboxes for feishu_mail failed explicitly when proxy descriptor is missing!
    assert checks["feishu_user_mailbox"] == {"ok": False, "error_code": "missing_mail_proxy_descriptor"}
    assert checks["feishu_public_mailbox"] == {"ok": False, "error_code": "missing_mail_proxy_descriptor"}
    # No key prefix and no raw SDK exception text anywhere in output!
    assert "key_prefix" not in checks["gemini_api_key"]
    assert checks["gemini_api_key"] == {"ok": True, "configured": True}
    assert checks["gemini_embedding"] == {"ok": False, "error_code": "gemini_embedding_failed"}
    assert "AIzaSy" not in out_text
    assert "RAW_SDK_ERROR_LEAK" not in out_text

    # 2. Default text mode: ALSO exits non-zero (1) and displays the same fixed error codes (no leaks)
    cli.JSON_MODE = False
    with patch.object(real_genai, "Client", fake_client_cls):
        with pytest.raises(SystemExit) as exc_txt:
            cli.cmd_self_test(args, cfg)
    assert exc_txt.value.code == 1

    txt_out = capsys.readouterr().out
    assert "missing_mail_proxy_descriptor" in txt_out
    assert "gemini_embedding_failed" in txt_out
    assert "AIzaSy" not in txt_out
    assert "RAW_SDK_ERROR_LEAK" not in txt_out




@pytest.mark.asyncio
async def test_s2_r3_item3_legacy_gws_fallback_reuses_and_reads_stored_feishu_personal_research(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S2 R3 Item 3 (updated for 2026-11-28 decision):
    Sell-side research mail already stored from the owner's Feishu personal mailbox is company
    research data, identical to Gmail: after disconnecting / falling back to `legacy_gws`,
    1. Host `prepare_execution_inputs` reuses the completed same-shift batch cleanly;
    2. Host `handle_market_digest_read` serves pages both by execution_id and by date/period."""
    _ = monkeypatch
    mdi = _load_module("test_mdi_s2_r3_item3", SCRIPTS_DIR / "market_digest_inputs.py")
    bridge_mod = _load_module("test_bridge_s2_r3_item3", SCRIPTS_DIR / "researchdata_bridge.py")

    state_root = tmp_path / "md_state"
    (state_root / "attempts" / "AM").mkdir(parents=True)
    (state_root / "executions").mkdir(parents=True)
    batch_dir = state_root / "batches" / "AM" / "2026-11-28"
    batch_dir.mkdir(parents=True)

    emails_bytes = json.dumps(
        [
            {
                "id": "feishu:user:u-1",
                "from": "analyst@gs.com",
                "subject": "Sell-Side Research Note",
                "body": "Stored company research body",
                "mailbox_key": "user",
                "source_channel": "feishu_user",
                "source_account_id": "ou_orig_acct",
            }
        ],
        ensure_ascii=False,
    ).encode("utf-8")
    tmtb_bytes = json.dumps({"docs": [], "pending_snippets": []}, ensure_ascii=False).encode("utf-8")
    (batch_dir / "emails.json").write_bytes(emails_bytes)
    (batch_dir / "tmtb.json").write_bytes(tmtb_bytes)

    emails_sha = mdi._sha256_bytes(emails_bytes)
    tmtb_sha = mdi._sha256_bytes(tmtb_bytes)
    input_sha = mdi._combined_hash([("emails", emails_bytes), ("tmtb", tmtb_bytes)])
    prep_id = uuid.uuid4().hex
    attempt_doc = {
        "schema": mdi.SCHEMA,
        "execution_id": prep_id,
        "period": "AM",
        "started_hkt_date": "2026-11-28",
        "started_unix": 1732752000.0,
        "may_cross_midnight": False,
        "authoritative_date": "2026-11-28",
        "phase": "complete",
        "mail_production_source": "feishu_mail",
        "digest": {"claimed": True, "spawned": True, "still_running": False, "pid": None, "outcome": "emails_fetched"},
        "tmtb": {"claimed": True, "spawned": True, "still_running": False, "pid": None, "outcome": "ok"},
        "mail": {"emails_count": 1, "priority_senders": []},
        "result": {
            "ok": True,
            "usable": True,
            "preparation_status": "ready",
            "reason": None,
            "authoritative_date": "2026-11-28",
            "digest_outcome": "emails_fetched",
            "emails_count": 1,
            "priority_senders": [],
            "funda": {"status": "ok", "received": 0, "pending_documents": 0, "index_pending": False},
            "image_backlog": {"pending": 0, "historical_backlog": 0, "status": "ok"},
            "tmtb": {"status": "ok", "count": 0, "new_count": 0, "pending_snippets_count": 0, "degraded": False},
            "hashes": {
                "input_sha256": input_sha,
                "emails_sha256": emails_sha,
                "tmtb_sha256": tmtb_sha,
                "digest_source_sha256": None,
                "tmtb_source_sha256": None,
            },
            "batch_id": "AM/2026-11-28",
        },
    }
    (state_root / "attempts" / "AM" / "2026-11-28.json").write_text(
        json.dumps(attempt_doc), encoding="utf-8"
    )

    from datetime import timezone as _tz

    new_exec_id = str(uuid.uuid4())
    skill_dir = tmp_path / "skill"
    (skill_dir / "scripts").mkdir(parents=True)
    (skill_dir / "scripts" / "market_digest_cli.py").write_text("# stub\n", encoding="utf-8")
    tmtb_script = tmp_path / "tmtb_fetch.py"
    tmtb_script.write_text("# stub\n", encoding="utf-8")
    cfg = mdi.PrepareConfig(
        state_root=state_root,
        skill_dir=skill_dir,
        tmtb_script=tmtb_script,
        python_executable=Path(sys.executable),
        repo_root=REPO_ROOT,
    )
    now_hkt = datetime(2026, 11, 28, 9, 0, tzinfo=_tz(timedelta(hours=8)))
    invoked_argvs: list[list[str]] = []

    def _stub_runner(
        argv: list[str],
        *,
        env: Mapping[str, str],
        timeout_seconds: float,
        stdout_limit_bytes: int,
        stderr_limit_bytes: int,
        on_spawn: Any = None,
        input_bytes: bytes | None = None,
    ) -> Any:
        _ = (env, timeout_seconds, stdout_limit_bytes, stderr_limit_bytes, on_spawn, input_bytes)
        invoked_argvs.append(list(argv))
        return mdi.ChildResult(
            returncode=0,
            stdout=json.dumps({"ok": True, "status": "no_new_emails", "date": "2026-11-28", "period": "AM"}),
            stdout_truncated=False,
            stderr_byte_count=0,
            stderr_truncated=False,
            timed_out=False,
            pid=None,
            still_running=False,
        )

    # 1. Host prepare under legacy_gws (`mail_bundle=None`) with a new execution_id REUSES the stored batch!
    res = mdi.prepare_execution_inputs(
        cfg,
        "AM",
        new_exec_id,
        now=now_hkt,
        runner=_stub_runner,
        mail_bundle=None,
    )
    assert res["reused"] is True
    assert res["digest_invoked"] is False
    assert res["execution_id"] == prep_id
    assert invoked_argvs == []

    # 2. Host read by new execution_id AND by date-only (no execution_id) BOTH succeed!
    bridge = object.__new__(bridge_mod.ResearchDataBridge)
    bridge.cfg = SimpleNamespace(market_digest_state_root=state_root)
    read_status, read_payload = await bridge.handle_market_digest_read(
        {
            "automation_execution_id": new_exec_id,
            "period": "AM",
            "date": "2026-11-28",
            "offset": 0,
            "max_chars": 4000,
        }
    )
    assert read_status == 200 and read_payload["ok"] is True
    assert "Stored company research body" in read_payload["text"]

    date_status, date_payload = await bridge.handle_market_digest_read(
        {
            "period": "AM",
            "date": "2026-11-28",
            "offset": 0,
            "max_chars": 4000,
        }
    )
    assert date_status == 200 and date_payload["ok"] is True
    assert "Stored company research body" in date_payload["text"]


def test_s2_r3_item4_snapshot_merge_requires_batch_commit_and_pending_replay_recovers_uniformly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S2 R3 Item 4 (updated for 2026-11-28 decision + R5 Item 3d):
    1. `_load_committed_prior_snapshot` accepts committed Feishu batches (regardless of execution/epoch)
       and pure Gmail snapshots, and rejects uncommitted Feishu JSON lacking an `email_batch_commits` row.
    2. Step 0 pending `in_progress` replay resumes unfinished staged research mail uniformly across
       executions without rejecting by prior execution/epoch."""
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    cli = _load_module("test_md_cli_s2_r3_item4", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    fmi = cli.feishu_ingest_helpers()
    import funda_ai

    vec_conn = cli.init_feishu_db()
    snap_path = cli.DIGEST_OUTPUT_DIR / "digest_2026-11-28_AM.json"

    # Part A: `_load_committed_prior_snapshot`
    # A1. Uncommitted Feishu snapshot (missing email_batch_commits row) -> rejected (returns empty)
    uncommitted_snap = {
        "ok": True,
        "status": "emails_fetched",
        "date": "2026-11-28",
        "period": "AM",
        "raw_chunks_indexed": 3,
        "emails": [
            {
                "id": "feishu:user:uncommitted-1",
                "from": "analyst@gs.com",
                "subject": "Uncommitted Note",
                "body": "UNCOMMITTED_BODY",
                "mailbox_key": "user",
                "source_channel": "feishu_user",
            }
        ],
        "mail_commit": {
            "ingest_backend": "feishu_mail",
            "batch_id": "batch_missing_in_db",
        },
    }
    snap_path.write_text(json.dumps(uncommitted_snap), encoding="utf-8")
    p_emails, p_chunks, p_reason = cli._load_committed_prior_snapshot(snap_path, vec_conn)
    assert p_emails == []
    assert p_chunks == 0
    assert p_reason == "uncommitted_mail_batch"

    # A2. Once batch_id is committed in SQLite, personal Feishu + Gmail entries are BOTH merged!
    fmi.record_batch_commit(
        vec_conn,
        batch_id="batch_committed_ok",
        ingest_backend="feishu_mail",
        bound_provider_account_id="ou_acct_1",
        bound_auth_epoch=1,
        date_str="2026-11-28",
        period="AM",
        commit=True,
    )
    committed_snap = {
        **uncommitted_snap,
        "emails": [
            {
                "id": "feishu:user:committed-1",
                "from": "analyst@gs.com",
                "subject": "Committed Personal Research",
                "body": "COMMITTED_PERSONAL_BODY",
                "mailbox_key": "user",
                "source_channel": "feishu_user",
                "source_account_id": "ou_acct_1",
            },
            {"id": "gmail-1", "from": "analyst@gs.com", "subject": "Gmail Note", "body": "GMAIL_OK"},
        ],
        "mail_commit": {"ingest_backend": "feishu_mail", "batch_id": "batch_committed_ok"},
    }
    snap_path.write_text(json.dumps(committed_snap), encoding="utf-8")
    p_emails2, p_chunks2, p_reason2 = cli._load_committed_prior_snapshot(snap_path, vec_conn)
    assert [e["id"] for e in p_emails2] == ["feishu:user:committed-1", "gmail-1"]
    assert p_chunks2 == 3
    assert p_reason2 is None

    # Part B: Step 0 pending `in_progress` replay resumes prior staged research mail uniformly!
    ledger = fmi.FeishuLedger(fmi.prod_ledger_path(tmp_path))
    now_ms = int(datetime(2026, 11, 28, 10, 0, tzinfo=UTC).timestamp() * 1000)
    pending_mail = {
        "id": "feishu:user:pending-msg-1",
        "from": "analyst@gs.com",
        "subject": "Pending Staged Research",
        "date": "2026-11-28",
        "body": "PENDING_RESEARCH_BODY_REPLAYED",
        "rfc_message_id": "<pending-1@gs.com>",
        "dedupe_key": "rfc:<pending-1@gs.com>",
        "body_sha256": fmi.canonical_body_sha256("PENDING_RESEARCH_BODY_REPLAYED"),
        "internal_date_ms": now_ms - 5000,
        "_mime_payload": {},
        "_feishu_attachments": [],
    }
    staged_path = fmi.write_staged_payload(
        tmp_path,
        "user",
        "pending-msg-1",
        pending_mail,
    )
    ledger.upsert_message(
        mailbox_key="user",
        feishu_message_id="pending-msg-1",
        source_type="sales-notes",
        dedupe_key=pending_mail["dedupe_key"],
        rfc_message_id=pending_mail["rfc_message_id"],
        internal_date_ms=pending_mail["internal_date_ms"],
        body_sha256=pending_mail["body_sha256"],
        stage_mask=0,
        staged_payload_path=staged_path,
        status="in_progress",
        batch_id="2026-11-28_AM",
        bound_provider_account_id="ou_acct_1",
        bound_auth_epoch=1,
    )

    new_eml = _make_eml_bytes(
        sender="analyst@gs.com",
        subject="Fresh Note",
        body_text="FRESH_RESEARCH_BODY",
        message_id="<fresh-2@gs.com>",
    )
    proxy_next = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy_next.execution_id = "exec-run-2"
    proxy_next.bound_provider_account_id = "ou_acct_1"
    proxy_next.bound_auth_epoch = 2
    proxy_next.ingest_backend = "feishu_mail"
    proxy_next.mode = "dual_feishu"
    proxy_next.run_mode = "production"
    proxy_next.check_epoch.return_value = None
    proxy_next.list_messages.return_value = {"items": ["fresh-msg-2"], "has_more": False, "page_token": ""}
    proxy_next.get_message.return_value = {
        "message_id": "fresh-msg-2",
        "internal_date": str(now_ms),
        "raw": _make_b64url(new_eml),
        "attachments": [],
    }
    out_file = cli.DIGEST_OUTPUT_DIR / "digest_2026-11-28_PM.json"
    cfg = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": ["gs"]},
        "embedding": {"model": "gemini-embedding-2-preview"},
    }

    def _fake_embed(texts: list[str], _cfg: Any) -> list[list[float]]:
        return [[0.1] * funda_ai.DIMS for _ in texts]

    with patch.object(cli, "embed_texts", create_autospec(cli.embed_texts, side_effect=_fake_embed)):
        res = cli._run_feishu_production_mailboxes(
            proxy=proxy_next,
            mailboxes=["user"],
            config=cfg,
            date_str="2026-11-28",
            period="PM",
            out_file=out_file,
            prior_emails=[],
            prior_chunks=0,
            vec_conn=vec_conn,
        )

    assert sorted(e["id"] for e in res["emails"]) == ["feishu:user:fresh-msg-2", "feishu:user:pending-msg-1"]
    pending_rec = ledger.get_message("user", "pending-msg-1")
    assert pending_rec is not None and pending_rec["status"] == "committed"
    assert not Path(staged_path).exists()
    vec_conn.close()


def test_s2_r3_item5_per_message_invisible_until_batch_commit_and_recovery_rebuilds_full_batch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S2 R3 Item 5:
    1. When msg-1 finishes all 3 staging stages and the process crashes BEFORE batch commit
       (e.g. during msg-2 or at batch-level epoch check), msg-1 MUST remain invisible to readers
       (email_chunks/email_batch_commits/image_queue/formal snapshot all empty), MUST NOT be
       marked `committed`, and MUST keep its staged payload & snapshot_entry artifact on disk.
    2. On recovery with the same original epoch, msg-1 is NOT skipped: its summary is rebuilt
       from the persisted `snapshot_entry` artifact (without re-embedding), msg-2 completes, and
       ONLY AFTER batch commit succeeds are both marked `committed`, staging deleted, and rows
       opened to `research_library` readers via `email_batch_commits`.
    """
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    cli = _load_module("test_md_cli_s2_r3_item5", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    fmi = cli.feishu_ingest_helpers()
    import funda_ai
    import research_library as rl

    now_ms = int(datetime(2026, 11, 28, 10, 0, tzinfo=UTC).timestamp() * 1000)
    png = _make_png_bytes()
    eml1 = _make_eml_bytes(
        sender="analyst@gs.com",
        subject="Batch Msg One",
        body_text="UNIQUE_MSG_ONE_ALPHA semiconductor supply chain check",
        message_id="<batch-1@gs.com>",
        html_body='<html><body><img src="cid:c1" width="300" height="200"/></body></html>',
        inline_png_cid="c1",
        inline_png_bytes=png,
    )
    eml2 = _make_eml_bytes(
        sender="analyst@gs.com",
        subject="Batch Msg Two",
        body_text="UNIQUE_MSG_TWO_BETA cloud capex acceleration",
        message_id="<batch-2@gs.com>",
    )
    details = {
        ("user", "u-b1"): {"message_id": "u-b1", "internal_date": str(now_ms), "raw": _make_b64url(eml1), "attachments": []},
        ("user", "u-b2"): {"message_id": "u-b2", "internal_date": str(now_ms + 1000), "raw": _make_b64url(eml2), "attachments": []},
    }

    fake_proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    fake_proxy.execution_id = "exec-same-r3-item5"
    fake_proxy.bound_provider_account_id = "ou_batch_u"
    fake_proxy.bound_auth_epoch = 4
    fake_proxy.ingest_backend = "feishu_user_only"
    fake_proxy.mode = "user_only"
    fake_proxy.run_mode = "production"
    fake_proxy.list_messages.return_value = {"items": ["u-b1", "u-b2"], "has_more": False, "page_token": ""}
    fake_proxy.get_message.side_effect = lambda mb, mid: details[(mb, mid)]
    fake_proxy.check_epoch.return_value = None

    vec_conn = cli.init_db()
    out_file = cli.DIGEST_OUTPUT_DIR / "digest_2026-11-28_AM.json"
    cfg = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": ["gs"]},
        "embedding": {"model": "gemini-embedding-2-preview"},
    }
    embed_calls: list[list[str]] = []

    def _fake_embed(texts: list[str], _cfg: Any) -> list[list[float]]:
        embed_calls.append(list(texts))
        return [[0.1] * funda_ai.DIMS for _ in texts]

    # Crash right AFTER u-b1 AND u-b2 finished all 3 staging stages, BEFORE batch commit!
    def _crash_before_batch_commit(point: str) -> None:
        if point == "before_batch_commit":
            raise RuntimeError("simulated crash before batch commit")

    with patch.object(cli, "embed_texts", create_autospec(cli.embed_texts, side_effect=_fake_embed)):
        with pytest.raises(RuntimeError, match="simulated crash before batch commit"):
            cli._run_feishu_production_mailboxes(
                proxy=fake_proxy,
                mailboxes=["user"],
                config=cfg,
                date_str="2026-11-28",
                period="AM",
                out_file=out_file,
                prior_emails=[],
                prior_chunks=0,
                vec_conn=vec_conn,
                inject_fault_fn=_crash_before_batch_commit,
            )

    # Before batch commit: ZERO visible rows/queues/snapshots; BOTH messages still `in_progress` with staging intact!
    assert vec_conn.execute("SELECT COUNT(*) FROM email_chunks").fetchone()[0] == 0
    assert vec_conn.execute("SELECT COUNT(*) FROM email_batch_commits").fetchone()[0] == 0
    assert list((tmp_path / "state" / "research-images" / "queue").glob("*.json")) == []
    assert not out_file.exists()
    ledger = fmi.FeishuLedger(fmi.prod_ledger_path(tmp_path))
    rec1 = ledger.get_message("user", "u-b1")
    rec2 = ledger.get_message("user", "u-b2")
    assert rec1 is not None and rec1["status"] == "in_progress" and rec1["stage_mask"] == fmi.STAGE_ALL
    assert rec2 is not None and rec2["status"] == "in_progress" and rec2["stage_mask"] == fmi.STAGE_ALL
    assert fmi.load_staged_artifact(tmp_path, "user", "u-b1", "snapshot_entry") is not None
    assert fmi.load_staged_artifact(tmp_path, "user", "u-b2", "snapshot_entry") is not None
    assert len(embed_calls) == 2

    # Also verify reader visibility gate directly: uncommitted `email_chunks` row with unknown batch_id is INVISIBLE!
    cli.store_email_chunks(
        vec_conn,
        [
            {
                "date": "2026-11-28",
                "email_id": "uncommitted-ghost",
                "message_id": "<ghost@gs.com>",
                "sender": "ghost@gs.com",
                "subject": "Ghost",
                "chunk_index": 0,
                "content": "GHOST_UNCOMMITTED_TOKEN_XYZ",
            }
        ],
        [[0.1] * funda_ai.DIMS],
        batch_id="uncommitted_batch_999",
        commit=True,
    )
    lib = rl.Library(tmp_path)
    ghost_search = lib.mail("sales-notes", "search", "GHOST_UNCOMMITTED_TOKEN_XYZ", None, None, None, 10, {"search_mode": "keyword"})
    assert ghost_search["results"] == []

    # Recovery run with same original epoch: rebuilds FULL batch from persisted snapshot_entry (0 new embed calls!)
    with patch.object(cli, "embed_texts", create_autospec(cli.embed_texts, side_effect=_fake_embed)):
        res_rec = cli._run_feishu_production_mailboxes(
            proxy=fake_proxy,
            mailboxes=["user"],
            config=cfg,
            date_str="2026-11-28",
            period="AM",
            out_file=out_file,
            prior_emails=[],
            prior_chunks=0,
            vec_conn=vec_conn,
        )

    assert len(embed_calls) == 2  # NO re-embedding on recovery!
    assert len(res_rec["emails"]) == 2
    assert out_file.exists()
    snap = json.loads(out_file.read_text(encoding="utf-8"))
    assert sorted(e["id"] for e in snap["emails"]) == ["feishu:user:u-b1", "feishu:user:u-b2"]
    assert "committed" not in snap["mail_commit"]
    assert fmi.get_batch_commit(vec_conn, snap["mail_commit"]["batch_id"]) is not None
    # Committed batch is NOW visible to research_library reader!
    vis_search = lib.mail("sales-notes", "search", "UNIQUE_MSG_ONE_ALPHA", None, None, None, 10, {"search_mode": "keyword"})
    assert len(vis_search["results"]) == 1
    # Messages marked committed and staging removed ONLY after batch commit!
    assert ledger.get_message("user", "u-b1")["status"] == "committed"
    assert ledger.get_message("user", "u-b2")["status"] == "committed"
    assert fmi.load_staged_artifact(tmp_path, "user", "u-b1", "snapshot_entry") is None
    assert fmi.load_staged_artifact(tmp_path, "user", "u-b2", "snapshot_entry") is None
    assert len(list((tmp_path / "state" / "research-images" / "queue").glob("*.json"))) == 1
    vec_conn.close()


def test_s2_r3_item6_shadow_explicit_coverage_and_schedule_gap_breaks_streak(
    tmp_path: Path,
) -> None:
    """S2 R3 Item 6:
    1. Missing shadow_coverage or prod_coverage (None or dict without explicit `more_unfetched: False`)
       MUST be treated as incomplete (`all_green=False`, NOT eligible green).
    2. Consecutive 6-shift count checks the actual AM/PM schedule for a single shadow mode:
       a missing report file (e.g. shift crashed before writing report) or mode switch breaks the streak.
    """
    fmi = _load_module("test_fmi_s2_r3_item6", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    base_shadow = [
        {
            "mailbox_key": "user",
            "feishu_message_id": "fm-1",
            "source_type": "sales-notes",
            "rfc_message_id": "m1@gs.com",
            "body_sha256": "aaa",
            "image_count": 0,
        }
    ]
    base_prod = [
        {
            "id": "gm-1",
            "source_type": "sales-notes",
            "rfc_message_id": "m1@gs.com",
            "body_sha256": "aaa",
            "image_count": 0,
        }
    ]

    # 1. Missing prod_coverage -> NOT all_green
    rep_no_prod_cov = fmi.build_shadow_compare_report(
        shadow_items=base_shadow,
        prod_items=base_prod,
        date_str="2026-11-25",
        period="AM",
        ingest_backend="shadow_compare",
        shadow_coverage={"more_unfetched": False, "failed_reads": 0},
        prod_coverage=None,
    )
    assert rep_no_prod_cov["all_green"] is False
    assert rep_no_prod_cov["prod_scan_complete"] is False
    assert "prod_coverage_missing" in rep_no_prod_cov["all_green_reasons"]
    assert fmi.is_shadow_report_eligible_green(rep_no_prod_cov) is False

    # Missing shadow_coverage -> NOT all_green
    rep_no_shadow_cov = fmi.build_shadow_compare_report(
        shadow_items=base_shadow,
        prod_items=base_prod,
        date_str="2026-11-25",
        period="AM",
        ingest_backend="shadow_compare",
        shadow_coverage={},
        prod_coverage={"more_unfetched": False, "failed_reads": 0},
    )
    assert rep_no_shadow_cov["all_green"] is False
    assert rep_no_shadow_cov["shadow_scan_complete"] is False
    assert "shadow_coverage_missing" in rep_no_shadow_cov["all_green_reasons"]
    assert fmi.is_shadow_report_eligible_green(rep_no_shadow_cov) is False

    # 2. 3 green shifts + 1 MISSING shift (2026-11-21 PM has NO report file) + 3 green shifts -> streak = 3 (NOT 6)!
    written_shifts = [
        ("2026-11-20", "AM"),
        ("2026-11-20", "PM"),
        ("2026-11-21", "AM"),
        # 2026-11-21 PM intentionally missing (crashed before writing report)
        ("2026-11-22", "AM"),
        ("2026-11-22", "PM"),
        ("2026-11-23", "AM"),
    ]
    for d_str, per in written_shifts:
        rep = fmi.build_shadow_compare_report(
            shadow_items=base_shadow,
            prod_items=base_prod,
            date_str=d_str,
            period=per,
            ingest_backend="shadow_compare",
            shadow_coverage={"more_unfetched": False, "failed_reads": 0},
            prod_coverage={"more_unfetched": False, "failed_reads": 0},
        )
        fmi.write_shadow_compare_report(tmp_path, rep, shift_succeeded=True)
    res_gap = fmi.count_consecutive_green_shadow_shifts(tmp_path, required=6)
    assert res_gap["consecutive_green"] == 3
    assert res_gap["ready_for_cutover"] is False
    missing_entries = [s for s in res_gap["shifts"] if s["date"] == "2026-11-21" and s["period"] == "PM"]
    assert len(missing_entries) == 1
    assert missing_entries[0]["eligible_green"] is False
    assert "missing_shadow_report" in missing_entries[0]["reasons"]

    # 3. Switching shadow mode breaks streak even if all reports exist
    rep_other_mode = fmi.build_shadow_compare_report(
        shadow_items=base_shadow,
        prod_items=base_prod,
        date_str="2026-11-21",
        period="PM",
        ingest_backend="shadow_compare_user_only",
        shadow_coverage={"more_unfetched": False, "failed_reads": 0},
        prod_coverage={"more_unfetched": False, "failed_reads": 0},
    )
    fmi.write_shadow_compare_report(tmp_path, rep_other_mode, shift_succeeded=True)
    res_mode = fmi.count_consecutive_green_shadow_shifts(tmp_path, required=6)
    assert res_mode["consecutive_green"] == 3
    assert res_mode["ready_for_cutover"] is False


def test_s2_r3_item7_dual_cursor_same_shift_completion_retains_uncovered_until_page1_sweep(
    tmp_path: Path,
) -> None:
    """S2 R3 Item 7 ('两个游标同班收尾'):
    When a shift starts with BOTH `top_resume_page_token` and `backfill_page_token` active,
    new mail arrives at page 1, and BOTH old top resume and deep backfill finish in the same
    shift without remaining top budget to sweep from page 1:
    - This shift MUST return `more_unfetched=True` and persist uncovered `top_target_floor_ms`;
    - The next shift sweeps from page 1 down to that persisted floor, catches the new top mail,
      clears the cursor, and returns `more_unfetched=False`.
    """
    fmi = _load_module("test_fmi_s2_r3_item7", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    ledger = fmi.FeishuLedger(fmi.prod_ledger_path(tmp_path))

    t0 = 2_000_000_000_000
    minute = 60_000
    hour = 3_600_000
    old_wm = t0 - 10 * hour
    cand_wm = t0 - 1 * hour
    top_floor = t0 - 2 * hour
    bf_floor = old_wm - fmi.OVERLAP_48H_MS

    # Pre-seed BOTH active cursors at start of shift
    ledger.upsert_cursor(
        "user",
        "INBOX",
        watermark_internal_date_ms=old_wm,
        top_resume_page_token="top_p2",
        top_target_floor_ms=top_floor,
        backfill_page_token="bf_p2",
        backfill_target_floor_ms=bf_floor,
        candidate_new_watermark_ms=cand_wm,
    )

    ts_map = {
        "brand_new_top": t0 + 5 * minute,  # arrived on page 1 while resuming!
        "top_old_tail": top_floor - minute,  # ends old top resume on top_p2
        "bf_old_tail": bf_floor - minute,  # ends deep backfill on bf_p2
    }
    pages = {
        None: {"items": ["brand_new_top", "top_old_tail"], "has_more": False, "page_token": ""},
        "top_p2": {"items": ["top_old_tail"], "has_more": False, "page_token": ""},
        "bf_p2": {"items": ["bf_old_tail"], "has_more": False, "page_token": ""},
    }
    fake_proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    fake_proxy.list_messages.side_effect = lambda _mb, **kw: pages[kw.get("page_token")]

    seen_s1: list[str] = []
    res1 = fmi.scan_mailbox_folder(
        proxy=fake_proxy,
        ledger=ledger,
        mailbox_key="user",
        folder_id="INBOX",
        initial_watermark_ms=old_wm,
        max_top_pages=1,
        max_backfill_pages=1,
        on_message_id=lambda mid: (seen_s1.append(mid), ts_map[mid])[1],
    )
    # Both cursors finished in the same shift, NEVER touching page 1 -> MUST remain uncovered!
    assert seen_s1 == ["top_old_tail", "bf_old_tail"]
    assert "brand_new_top" not in seen_s1
    assert res1["more_unfetched"] is True
    c1 = res1["cursor"]
    assert c1["backfill_page_token"] is None
    assert c1["top_resume_page_token"] is None
    assert c1["top_target_floor_ms"] is not None  # persisted uncovered state!
    assert c1["watermark_internal_date_ms"] == cand_wm

    # Next shift sweeps from page 1 down to persisted top_target_floor_ms -> catches brand_new_top!
    seen_s2: list[str] = []
    res2 = fmi.scan_mailbox_folder(
        proxy=fake_proxy,
        ledger=ledger,
        mailbox_key="user",
        folder_id="INBOX",
        initial_watermark_ms=old_wm,
        max_top_pages=2,
        max_backfill_pages=1,
        on_message_id=lambda mid: (seen_s2.append(mid), ts_map[mid])[1],
    )
    assert "brand_new_top" in seen_s2
    assert res2["more_unfetched"] is False
    c2 = res2["cursor"]
    assert c2["top_target_floor_ms"] is None
    assert c2["watermark_internal_date_ms"] == ts_map["brand_new_top"]


def test_s2_r3_item8_gmail_backfill_only_structured_404_or_valid_headers_triggers_hash(
    tmp_path: Path,
) -> None:
    """S2 R3 Item 8:
    - Unstructured errors containing 'not found' / '404' (e.g. local dep missing) stay RETRYABLE.
    - Incomplete responses (only `id`, missing/empty `payload.headers`) stay RETRYABLE.
    - ONLY structured Gmail message 404 or valid non-empty header list without Message-ID
      triggers `sha256:` fallback.
    """
    fmi = _load_module("test_fmi_s2_r3_item8", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    conn = sqlite3.connect(str(tmp_path / "vectors.db"))
    conn.execute(
        """
        CREATE TABLE email_chunks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            date TEXT NOT NULL,
            email_id TEXT,
            message_id TEXT,
            sender TEXT,
            subject TEXT,
            chunk_index INTEGER,
            content TEXT NOT NULL
        )
        """
    )
    for eid, body in [
        ("gm-local-notfound", "From: a@gs.com\nSubject: S1\n\nBody local dep missing."),
        ("gm-os-notfound", "From: a@gs.com\nSubject: S2\n\nBody gws binary missing."),
        ("gm-id-only", "From: a@gs.com\nSubject: S3\n\nBody incomplete id only."),
        ("gm-empty-hdrs", "From: a@gs.com\nSubject: S4\n\nBody empty headers."),
        ("gm-struct-404", "From: a@gs.com\nSubject: S5\n\nBody genuinely deleted 404."),
        ("gm-valid-no-mid", "From: a@gs.com\nSubject: S6\n\nBody valid headers no Message-ID."),
    ]:
        conn.execute(
            "INSERT INTO email_chunks (date, email_id, message_id, sender, subject, chunk_index, content) VALUES (?,?,?,?,?,?,?)",
            ("2026-11-28", eid, None, "a@gs.com", "S", 0, body),
        )
    conn.commit()

    def _meta_fn(eid: str) -> dict[str, Any]:
        if eid == "gm-local-notfound":
            raise RuntimeError("gws error: dyld: Library not loaded: libfoo.dylib not found (404)")
        if eid == "gm-os-notfound":
            raise FileNotFoundError("gws executable not found")
        if eid == "gm-id-only":
            return {"id": eid}
        if eid == "gm-empty-hdrs":
            return {"id": eid, "payload": {"headers": []}}
        if eid == "gm-struct-404":
            raise RuntimeError(
                'gws error: {"error": {"code": 404, "message": "Requested entity was not found.", '
                '"errors": [{"domain": "global", "reason": "notFound"}], "status": "NOT_FOUND"}}'
            )
        if eid == "gm-valid-no-mid":
            return {"id": eid, "payload": {"headers": [{"name": "Subject", "value": "S6"}]}}
        raise AssertionError(eid)

    res = fmi.backfill_dedupe_keys(conn, gws_get_metadata_fn=_meta_fn)
    assert res["ok"] is False
    assert res["retryable_errors"] == 4
    assert res["backfilled_sha256"] == 2
    # The 4 ambiguous/incomplete cases MUST NOT have sha256 fallback rows!
    for eid in ("gm-local-notfound", "gm-os-notfound", "gm-id-only", "gm-empty-hdrs"):
        row = conn.execute("SELECT 1 FROM ingested_mail_dedupe WHERE gmail_email_id = ?", (eid,)).fetchone()
        assert row is None
    # The 2 confirmed cases (structured 404 + valid headers without Message-ID) got sha256 fallback!
    for eid in ("gm-struct-404", "gm-valid-no-mid"):
        row = conn.execute("SELECT dedupe_key FROM ingested_mail_dedupe WHERE gmail_email_id = ?", (eid,)).fetchone()
        assert row is not None and str(row[0]).startswith("sha256:")
    conn.close()


# ===========================================================================
# S2 Round 4 Tests (Items 1, 3, 4, 5, 6, 7)
# ===========================================================================


@pytest.mark.asyncio
async def test_s2_r5_item1_four_paths_reuse_personal_mail_identically_to_gmail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """S2 R5 Item 1 (2026-11-28 decision: personal sell-side mail = company research data):
    All 4 paths treat stored Feishu personal-mailbox research identically to Gmail/public:
    1. New execution reusing same-shift batch reuses personal Feishu batch cleanly;
    2. Reading by date/shift (no automation_execution_id) succeeds for personal Feishu batch;
    3. `catchup-feishu` merges committed prior personal Feishu + Gmail snapshots;
    4. Cross-shift image queue processes personal Feishu mail jobs (including inline images)
       without execution-ID restriction."""
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    from datetime import timezone as _tz
    import io
    import numpy as np
    import research_image_ingest
    import research_images

    mdi = _load_module("test_mdi_s2_r5_item1", SCRIPTS_DIR / "market_digest_inputs.py")
    bridge_mod = _load_module("test_bridge_s2_r5_item1", SCRIPTS_DIR / "researchdata_bridge.py")
    cli = _load_module("test_cli_s2_r5_item1", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fmi = cli.feishu_ingest_helpers()

    def _seed_batch(
        state_root: Path,
        *,
        period: str,
        date_str: str,
        owner_exec_id: str,
        emails: list[dict[str, Any]],
        mail_production_source: str,
    ) -> tuple[str, str]:
        (state_root / "attempts" / period).mkdir(parents=True, exist_ok=True)
        (state_root / "executions").mkdir(parents=True, exist_ok=True)
        bdir = state_root / "batches" / period / date_str
        bdir.mkdir(parents=True, exist_ok=True)
        e_bytes = json.dumps(emails, ensure_ascii=False).encode("utf-8")
        t_bytes = json.dumps({"docs": [], "pending_snippets": []}, ensure_ascii=False).encode("utf-8")
        (bdir / "emails.json").write_bytes(e_bytes)
        (bdir / "tmtb.json").write_bytes(t_bytes)
        e_sha = mdi._sha256_bytes(e_bytes)
        t_sha = mdi._sha256_bytes(t_bytes)
        in_sha = mdi._combined_hash([("emails", e_bytes), ("tmtb", t_bytes)])
        prep_id = uuid.uuid4().hex
        att = {
            "schema": mdi.SCHEMA,
            "execution_id": prep_id,
            "period": period,
            "started_hkt_date": date_str,
            "started_unix": 1732752000.0,
            "may_cross_midnight": False,
            "authoritative_date": date_str,
            "phase": "complete",
            "mail_production_source": mail_production_source,
            "digest": {"claimed": True, "spawned": True, "still_running": False, "pid": None, "outcome": "emails_fetched"},
            "tmtb": {"claimed": True, "spawned": True, "still_running": False, "pid": None, "outcome": "ok"},
            "mail": {"emails_count": len(emails), "priority_senders": []},
            "result": {
                "ok": True,
                "usable": True,
                "preparation_status": "ready",
                "reason": None,
                "authoritative_date": date_str,
                "digest_outcome": "emails_fetched",
                "emails_count": len(emails),
                "priority_senders": [],
                "funda": {"status": "ok", "received": 0, "pending_documents": 0, "index_pending": False},
                "image_backlog": {"pending": 0, "historical_backlog": 0, "status": "ok"},
                "tmtb": {"status": "ok", "count": 0, "new_count": 0, "pending_snippets_count": 0, "degraded": False},
                "hashes": {
                    "input_sha256": in_sha,
                    "emails_sha256": e_sha,
                    "tmtb_sha256": t_sha,
                    "digest_source_sha256": None,
                    "tmtb_source_sha256": None,
                },
                "batch_id": f"{period}/{date_str}",
            },
        }
        (state_root / "attempts" / period / f"{date_str}.json").write_text(json.dumps(att), encoding="utf-8")
        (state_root / "executions" / f"{owner_exec_id}.json").write_text(
            json.dumps(
                {
                    "schema": mdi.SCHEMA,
                    "automation_execution_id": owner_exec_id,
                    "period": period,
                    "prepared_execution_id": prep_id,
                    "started_hkt_date": date_str,
                    "authoritative_date": date_str,
                    "batch_id": f"{period}/{date_str}",
                    "hashes": att["result"]["hashes"],
                }
            ),
            encoding="utf-8",
        )
        return prep_id, in_sha

    state_root = tmp_path / "md_state"
    exec_personal_1 = str(uuid.uuid4())
    exec_personal_2 = str(uuid.uuid4())
    exec_gmail_1 = str(uuid.uuid4())
    exec_gmail_2 = str(uuid.uuid4())
    prep_p1, _ = _seed_batch(
        state_root,
        period="AM",
        date_str="2026-11-28",
        owner_exec_id=exec_personal_1,
        emails=[
            {
                "id": "feishu:user:p1",
                "from": "analyst@gs.com",
                "subject": "Personal Research Note",
                "body": "PERSONAL_RESEARCH_BODY_1",
                "mailbox_key": "user",
                "source_channel": "feishu_user",
                "source_account_id": "ou_personal_r5",
            }
        ],
        mail_production_source="feishu_mail",
    )
    prep_g1, _ = _seed_batch(
        state_root,
        period="PM",
        date_str="2026-11-28",
        owner_exec_id=exec_gmail_1,
        emails=[
            {
                "id": "gmail-pm-1",
                "from": "analyst@gs.com",
                "subject": "Pure Gmail Note",
                "body": "GMAIL_PM_BODY",
            }
        ],
        mail_production_source="legacy_gws",
    )

    bridge = object.__new__(bridge_mod.ResearchDataBridge)
    bridge.cfg = SimpleNamespace(market_digest_state_root=state_root)

    # Path 2: Date/shift read (no automation_execution_id) SUCCEEDS for BOTH personal Feishu and Gmail!
    st_date_p, body_date_p = await bridge.handle_market_digest_read(
        {"period": "AM", "date": "2026-11-28", "offset": 0, "max_chars": 4000}
    )
    assert st_date_p == 200 and body_date_p["ok"] is True
    assert "PERSONAL_RESEARCH_BODY_1" in body_date_p["text"]

    st_date_g, body_date_g = await bridge.handle_market_digest_read(
        {"period": "PM", "date": "2026-11-28", "offset": 0, "max_chars": 4000}
    )
    assert st_date_g == 200 and body_date_g["ok"] is True
    assert "GMAIL_PM_BODY" in body_date_g["text"]

    # Path 1: New execution reusing same-shift batch reuses BOTH personal Feishu and Gmail identically!
    skill_dir = tmp_path / "skill"
    (skill_dir / "scripts").mkdir(parents=True)
    (skill_dir / "scripts" / "market_digest_cli.py").write_text("# stub\n", encoding="utf-8")
    tmtb_script = tmp_path / "tmtb_fetch.py"
    tmtb_script.write_text("# stub\n", encoding="utf-8")
    cfg = mdi.PrepareConfig(
        state_root=state_root,
        skill_dir=skill_dir,
        tmtb_script=tmtb_script,
        python_executable=Path(sys.executable),
        repo_root=REPO_ROOT,
    )
    now_hkt = datetime(2026, 11, 28, 9, 0, tzinfo=_tz(timedelta(hours=8)))

    def _fresh_empty_runner(
        argv: list[str],
        *,
        env: Mapping[str, str],
        timeout_seconds: float,
        stdout_limit_bytes: int,
        stderr_limit_bytes: int,
        on_spawn: Any = None,
        input_bytes: bytes | None = None,
    ) -> Any:
        _ = (env, timeout_seconds, stdout_limit_bytes, stderr_limit_bytes, on_spawn, input_bytes)
        raise AssertionError(f"Should have reused existing batch, not invoked {argv}")

    res_new_p = mdi.prepare_execution_inputs(
        cfg, "AM", exec_personal_2, now=now_hkt, runner=_fresh_empty_runner, mail_bundle=None
    )
    assert res_new_p["reused"] is True
    assert res_new_p["digest_invoked"] is False
    assert res_new_p["execution_id"] == prep_p1

    res_new_g = mdi.prepare_execution_inputs(
        cfg, "PM", exec_gmail_2, now=now_hkt, runner=_fresh_empty_runner, mail_bundle=None
    )
    assert res_new_g["reused"] is True
    assert res_new_g["digest_invoked"] is False
    assert res_new_g["execution_id"] == prep_g1

    # Path 3: `catchup-feishu` merges committed prior personal Feishu + Gmail snapshots!
    today_hkt = datetime.now(_tz(timedelta(hours=8))).strftime("%Y-%m-%d")
    prior_file = cli.DIGEST_OUTPUT_DIR / f"digest_{today_hkt}_AM.json"
    vconn = cli.init_feishu_db()
    fmi.record_batch_commit(
        vconn,
        batch_id="committed_prior_r5",
        ingest_backend="feishu_mail",
        bound_provider_account_id="ou_personal_r5",
        bound_auth_epoch=3,
        date_str=today_hkt,
        period="AM",
        commit=True,
    )
    vconn.close()
    prior_file.write_text(
        json.dumps(
            {
                "ok": True,
                "status": "emails_fetched",
                "date": today_hkt,
                "period": "AM",
                "raw_chunks_indexed": 2,
                "mail_commit": {"ingest_backend": "feishu_mail", "batch_id": "committed_prior_r5"},
                "emails": [
                    {
                        "id": "feishu:user:prior-personal",
                        "from": "a@gs.com",
                        "subject": "Prior Personal",
                        "body": "KEEP_PRIOR_PERSONAL_BODY",
                        "mailbox_key": "user",
                        "source_channel": "feishu_user",
                        "source_account_id": "ou_personal_r5",
                    },
                    {
                        "id": "gmail-prior-keep",
                        "from": "a@gs.com",
                        "subject": "Prior Gmail",
                        "body": "KEEP_PRIOR_GMAIL_BODY",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    catchup_desc = {
        "schema_version": 2,
        "execution_id": str(uuid.uuid4()),
        "ingest_backend": "feishu_mail",
        "mode": "dual_feishu",
        "run_mode": "production",
        "production_source": "feishu_mail",
        "shadow_source": None,
        "uds_socket_path": "/tmp/fake-catchup.sock",
        "session_secret": "s",
        "has_user_mailbox": True,
        "has_public_mailbox": False,
        "bound_provider_account_id": "ou_personal_r5",
        "bound_auth_epoch": 3,
    }
    catchup_proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    catchup_proxy.execution_id = catchup_desc["execution_id"]
    catchup_proxy.has_user_mailbox = True
    catchup_proxy.has_public_mailbox = False
    catchup_proxy.bound_provider_account_id = "ou_personal_r5"
    catchup_proxy.bound_auth_epoch = 3
    catchup_proxy.ingest_backend = "feishu_mail"
    catchup_proxy.mode = "dual_feishu"
    catchup_proxy.run_mode = "production"
    catchup_proxy.check_epoch.return_value = None
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    catchup_eml = _make_eml_bytes(
        sender="analyst@gs.com",
        subject="Caught Up Fresh",
        body_text="FRESH_CATCHUP_BODY",
        message_id="<fresh-catchup@gs.com>",
    )
    catchup_proxy.list_messages.return_value = {"items": ["cu-1"], "has_more": False, "page_token": ""}
    catchup_proxy.get_message.return_value = {
        "message_id": "cu-1",
        "internal_date": str(now_ms),
        "raw": _make_b64url(catchup_eml),
        "attachments": [],
    }
    import funda_ai

    cli.JSON_MODE = True
    cli_cfg = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": ["gs"]},
        "embedding": {"model": "gemini-embedding-2-preview"},
    }
    with (
        patch.object(sys, "stdin", io.StringIO(json.dumps(catchup_desc) + "\n")),
        patch.object(fmi, "FeishuMailProxyClient", create_autospec(fmi.FeishuMailProxyClient, return_value=catchup_proxy)),
        patch.object(cli, "embed_texts", create_autospec(cli.embed_texts, side_effect=lambda texts, _c: [[0.1] * funda_ai.DIMS for _ in texts])),
        patch.object(cli, "process_image_queue", create_autospec(cli.process_image_queue, return_value={"ok": True, "status": "ok"})),
        patch.object(cli, "run_funda_index_pending", create_autospec(cli.run_funda_index_pending, return_value={"ok": True, "status": "ok"})),
    ):
        cli.cmd_catchup_feishu(SimpleNamespace(period="AM", mail_proxy_stdin=True), cli_cfg)
    cu_out = json.loads(capsys.readouterr().out)
    assert cu_out["ok"] is True
    cu_snap = json.loads(prior_file.read_text(encoding="utf-8"))
    cu_ids = [e["id"] for e in cu_snap["emails"]]
    assert "feishu:user:prior-personal" in cu_ids
    assert "gmail-prior-keep" in cu_ids
    assert "feishu:user:cu-1" in cu_ids

    # Path 4: Cross-shift image queue processes personal Feishu mail inline images identically to Gmail!
    img_root = tmp_path / "img_r5"
    store = research_images.ImageStore(img_root)

    def _fake_store_embed(*, data: Any = None, mime: Any = None, query: Any = None) -> Any:
        _ = (data, mime, query)
        return np.ones(research_images.DIMS, dtype=np.float32)

    store.embed = create_autospec(store.embed, side_effect=_fake_store_embed)
    png = _make_png_bytes()
    b64_png = _make_b64url(png)

    personal_inline_mime = {
        "payload": {
            "mimeType": "multipart/related",
            "headers": [],
            "parts": [
                {"mimeType": "text/html", "headers": [], "body": {"data": _make_b64url(b'<img src="cid:p1" width="300" height="200"/>')}},
                {"mimeType": "image/png", "filename": "p1.png", "headers": [{"name": "Content-ID", "value": "<p1>"}], "body": {"data": b64_png}},
            ],
        }
    }
    research_images.enqueue(
        "sales-notes",
        "feishu:user:img-p1",
        "feishu",
        {
            "mime_payload": personal_inline_mime,
            "mailbox_key": "user",
            "source_channel": "feishu_user",
            "feishu_message_id": "img-p1",
            "source_account_id": "ou_personal_r5",
            "attachments": [],
        },
        {
            "title": "Personal Inline Chart",
            "date": "2026-11-28",
            "original_source": "a@gs.com",
            "mailbox_key": "user",
            "source_channel": "feishu_user",
            "feishu_message_id": "img-p1",
            "source_account_id": "ou_personal_r5",
        },
        root=img_root,
    )
    research_images.enqueue(
        "sales-notes",
        "gmail-img-1",
        "gmail",
        personal_inline_mime,
        {"title": "Gmail Inline Chart", "date": "2026-11-28", "original_source": "a@gs.com", "gmail_message_id": "gmail-img-1"},
        root=img_root,
    )
    res_cross_shift = research_image_ingest.process(store, source="sales-notes", proxy_ctx=None)
    assert res_cross_shift["indexed"] == 2
    assert res_cross_shift["errors"] == 0




def test_s2_r4_item4_crash_windows_json_before_db_commit_and_public_commit_before_mixed_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """S2 R4 Item 4:
    Scenario A ('正式 JSON 改名后、事务提交前中断'):
      Formal JSON is renamed on disk, then crash occurs BEFORE SQLite commits and BEFORE
      `email_batch_commits` is written. Even if formal JSON carried `committed: true`,
      BOTH `market_digest_inputs._select_digest` (recovery) AND `research_library` readers
      MUST reject/hide it (`uncommitted_mail_batch`, 0 hits); recovery with same execution
      commits SQLite + writes single `email_batch_commits` record and opens both simultaneously!
    Scenario B ('公共邮箱提交后、混合快照落盘前中断'):
      In `legacy_gws_plus_feishu_public`, crash occurs AFTER public mailbox committed
      (`funda_ai` + `ingested_mail_dedupe`) and BEFORE mixed formal snapshot is written.
      Public mailbox messages MUST remain `in_progress` with `snapshot_entry` staging intact;
      rerunning `cmd_digest` rebuilds them into the mixed snapshot alongside Gmail emails
      (ZERO lost emails) and only marks `committed` + deletes staging AFTER mixed snapshot
      and single `email_batch_commits` record succeed!
    """
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    from datetime import timezone as _tz
    import io
    import funda_ai
    import research_library as rl

    mdi = _load_module("test_mdi_s2_r4_item4", SCRIPTS_DIR / "market_digest_inputs.py")
    cli = _load_module("test_cli_s2_r4_item4", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fmi = cli.feishu_ingest_helpers()

    # ---- Scenario A: Crash AFTER formal JSON rename, BEFORE SQLite commit ----
    exec_a = str(uuid.uuid4())
    now_ms = int(datetime(2026, 11, 28, 9, 0, tzinfo=UTC).timestamp() * 1000)
    eml_a = _make_eml_bytes(
        sender="analyst@gs.com",
        subject="Crash Window A Note",
        body_text="WINDOW_A_UNIQUE_TOKEN_777 semiconductor demand update",
        message_id="<win-a@gs.com>",
    )
    proxy_a = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy_a.execution_id = exec_a
    proxy_a.bound_provider_account_id = "ou_win_a"
    proxy_a.bound_auth_epoch = 9
    proxy_a.ingest_backend = "feishu_user_only"
    proxy_a.mode = "user_only"
    proxy_a.run_mode = "production"
    proxy_a.check_epoch.return_value = None
    proxy_a.list_messages.return_value = {"items": ["wa-1"], "has_more": False, "page_token": ""}
    proxy_a.get_message.return_value = {
        "message_id": "wa-1",
        "internal_date": str(now_ms),
        "raw": _make_b64url(eml_a),
        "attachments": [],
    }
    vec_conn = cli.init_db()
    out_a = cli.DIGEST_OUTPUT_DIR / "digest_2026-11-28_AM.json"
    cfg = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": ["gs"]},
        "embedding": {"model": "gemini-embedding-2-preview"},
        "gmail": {"label_id": "Label_1"},
    }

    def _crash_after_json_before_db(point: str) -> None:
        if point == "after_snapshot_rename_before_db_commit":
            raise RuntimeError("crash after formal JSON rename before SQLite commit")

    with patch.object(
        cli, "embed_texts", create_autospec(cli.embed_texts, side_effect=lambda texts, _c: [[0.1] * funda_ai.DIMS for _ in texts])
    ):
        with pytest.raises(RuntimeError, match="crash after formal JSON rename before SQLite commit"):
            cli._run_feishu_production_mailboxes(
                proxy=proxy_a,
                mailboxes=["user"],
                config=cfg,
                date_str="2026-11-28",
                period="AM",
                out_file=out_a,
                prior_emails=[],
                prior_chunks=0,
                vec_conn=vec_conn,
                inject_fault_fn=_crash_after_json_before_db,
            )

    # Formal JSON was NOT promoted before email_batch_commits (stays in candidate temp & cleaned up)!
    assert not out_a.is_file()
    # Even if an uncommitted formal JSON with forged `committed: true` exists on disk,
    # recovery MUST NOT trust it!
    forged_doc = {
        "ok": True,
        "status": "emails_fetched",
        "date": "2026-11-28",
        "period": "AM",
        "mail_commit": {"ingest_backend": "feishu_user_only", "batch_id": "forged_uncommitted", "committed": True},
        "emails": [],
    }
    out_a.write_text(json.dumps(forged_doc), encoding="utf-8")

    skill_dir = tmp_path / "skills" / "market-digest"
    (skill_dir / "scripts").mkdir(parents=True, exist_ok=True)
    (skill_dir / "scripts" / "market_digest_cli.py").write_text("# stub\n", encoding="utf-8")
    tmtb_stub = tmp_path / "tmtb.py"
    tmtb_stub.write_text("# stub\n", encoding="utf-8")
    prep_cfg = mdi.PrepareConfig(
        state_root=tmp_path / "md_state_a",
        skill_dir=skill_dir,
        tmtb_script=tmtb_stub,
        python_executable=Path(sys.executable),
        repo_root=REPO_ROOT,
        digest_output_dir=cli.DIGEST_OUTPUT_DIR,
    )
    att_a = {
        "period": "AM",
        "started_hkt_date": "2026-11-28",
        "started_unix": 0.0,
        "may_cross_midnight": False,
        "execution_id": exec_a,
        "mail_production_source": "feishu_user_only",
    }
    doc_pre, _r, kind_pre, err_pre = mdi._select_digest(prep_cfg, att_a, None)
    assert doc_pre is None and kind_pre == "error" and err_pre == "uncommitted_mail_batch"
    lib = rl.Library(tmp_path)
    assert lib.mail("sales-notes", "search", "WINDOW_A_UNIQUE_TOKEN_777", None, None, None, 10, {"search_mode": "keyword"})["results"] == []

    # Recovery with same execution commits SQLite + writes single `email_batch_commits` record -> BOTH open!
    with patch.object(
        cli, "embed_texts", create_autospec(cli.embed_texts, side_effect=lambda texts, _c: [[0.1] * funda_ai.DIMS for _ in texts])
    ):
        cli._run_feishu_production_mailboxes(
            proxy=proxy_a,
            mailboxes=["user"],
            config=cfg,
            date_str="2026-11-28",
            period="AM",
            out_file=out_a,
            prior_emails=[],
            prior_chunks=0,
            vec_conn=vec_conn,
        )
    doc_post, _r2, kind_post, err_post = mdi._select_digest(prep_cfg, att_a, None)
    assert doc_post is not None and kind_post == "file" and err_post is None
    assert len(lib.mail("sales-notes", "search", "WINDOW_A_UNIQUE_TOKEN_777", None, None, None, 10, {"search_mode": "keyword"})["results"]) == 1
    vec_conn.close()

    # ---- Scenario B: `legacy_gws_plus_feishu_public` crash AFTER public commit, BEFORE mixed snapshot ----
    data_b = tmp_path / "data_b"
    cli.DATA_ROOT = data_b
    cli.WORKSPACE = data_b
    cli.DB_PATH = data_b / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = data_b / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    today_hkt = datetime.now(_tz(timedelta(hours=8))).strftime("%Y-%m-%d")
    out_b = cli.DIGEST_OUTPUT_DIR / f"digest_{today_hkt}_PM.json"
    funda_eml = _make_eml_bytes(
        sender="fundaai@substack.com",
        subject="Funda Public Deep Dive",
        body_text="FUNDA_PUBLIC_BODY_WIN_B macro liquidity analysis",
        message_id="<funda-win-b@substack.com>",
    )
    pub_desc = {
        "schema_version": 2,
        "execution_id": str(uuid.uuid4()),
        "ingest_backend": "legacy_gws_plus_feishu_public",
        "mode": "public_only",
        "run_mode": "production",
        "production_source": "legacy_gws_plus_feishu_public",
        "shadow_source": None,
        "uds_socket_path": "/tmp/fake-pub.sock",
        "session_secret": "s",
        "has_user_mailbox": False,
        "has_public_mailbox": True,
        "bound_provider_account_id": "",
        "bound_auth_epoch": 0,
    }
    proxy_b = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy_b.execution_id = pub_desc["execution_id"]
    proxy_b.production_source = "legacy_gws_plus_feishu_public"
    proxy_b.shadow_source = None
    proxy_b.ingest_backend = "legacy_gws_plus_feishu_public"
    proxy_b.mode = "public_only"
    proxy_b.run_mode = "production"
    proxy_b.has_user_mailbox = False
    proxy_b.has_public_mailbox = True
    proxy_b.bound_provider_account_id = ""
    proxy_b.bound_auth_epoch = 0
    proxy_b.check_epoch.return_value = None
    proxy_b.list_messages.return_value = {"items": ["pub-b1"], "has_more": False, "page_token": ""}
    proxy_b.get_message.return_value = {
        "message_id": "pub-b1",
        "internal_date": str(int(datetime.now(UTC).timestamp() * 1000)),
        "raw": _make_b64url(funda_eml),
        "attachments": [],
    }
    gmail_email = {
        "id": "gm-b1",
        "from": "analyst@gs.com",
        "subject": "Gmail Sales Note",
        "date": today_hkt,
        "body": "GMAIL_SALES_BODY_WIN_B",
        "_mime_payload": {"payload": {"headers": [{"name": "Message-ID", "value": "<gm-win-b@gs.com>"}]}},
    }

    def _crash_after_pub_commit(point: str) -> None:
        if point == "after_public_commit_before_mixed_snapshot":
            raise RuntimeError("crash after public mailbox commit before mixed snapshot")

    cli.JSON_MODE = True
    with (
        patch.object(sys, "stdin", io.StringIO(json.dumps(pub_desc) + "\n")),
        patch.object(fmi, "FeishuMailProxyClient", create_autospec(fmi.FeishuMailProxyClient, return_value=proxy_b)),
        patch.object(cli, "fetch_new_emails", create_autospec(cli.fetch_new_emails, side_effect=lambda _c: [dict(gmail_email)])),
        patch.object(cli, "index_raw_emails", create_autospec(cli.index_raw_emails, return_value=1)),
        patch.object(cli, "label_emails", create_autospec(cli.label_emails, return_value=None)),
        patch.object(cli, "process_image_queue", create_autospec(cli.process_image_queue, return_value={"ok": True, "status": "ok"})),
        patch.object(cli, "run_funda_index_pending", create_autospec(cli.run_funda_index_pending, return_value={"ok": True, "status": "ok", "received": 1})),
    ):
        with pytest.raises(RuntimeError, match="crash after public mailbox commit before mixed snapshot"):
            cli.cmd_digest(SimpleNamespace(period="PM", mail_proxy_stdin=True), cfg, inject_fault_fn=_crash_after_pub_commit)

    # After crash BEFORE mixed snapshot:
    # - Mixed snapshot does NOT exist yet!
    # - Public mailbox message is STILL `in_progress` with `snapshot_entry` intact (NOT marked committed yet)!
    assert not out_b.exists()
    pub_ledger = fmi.FeishuLedger(fmi.prod_ledger_path(data_b))
    pub_rec = pub_ledger.get_message("public", "pub-b1")
    assert pub_rec is not None and pub_rec["status"] == "in_progress"
    assert fmi.load_staged_artifact(data_b, "public", "pub-b1", "snapshot_entry") is not None

    # Rerun `cmd_digest` -> MUST rebuild `pub-b1` from persisted `snapshot_entry`, merge with `gm-b1`,
    # write mixed snapshot + single `email_batch_commits` record, and ONLY THEN mark `committed` & clear staging!
    with (
        patch.object(sys, "stdin", io.StringIO(json.dumps(pub_desc) + "\n")),
        patch.object(fmi, "FeishuMailProxyClient", create_autospec(fmi.FeishuMailProxyClient, return_value=proxy_b)),
        patch.object(cli, "fetch_new_emails", create_autospec(cli.fetch_new_emails, side_effect=lambda _c: [dict(gmail_email)])),
        patch.object(cli, "index_raw_emails", create_autospec(cli.index_raw_emails, return_value=1)),
        patch.object(cli, "label_emails", create_autospec(cli.label_emails, return_value=None)),
        patch.object(cli, "process_image_queue", create_autospec(cli.process_image_queue, return_value={"ok": True, "status": "ok"})),
        patch.object(cli, "run_funda_index_pending", create_autospec(cli.run_funda_index_pending, return_value={"ok": True, "status": "ok", "received": 1})),
    ):
        cli.cmd_digest(SimpleNamespace(period="PM", mail_proxy_stdin=True), cfg)

    _ = capsys.readouterr()
    assert out_b.is_file()
    mixed_snap = json.loads(out_b.read_text(encoding="utf-8"))
    mixed_ids = {e["id"] for e in mixed_snap["emails"]}
    assert "feishu:public:pub-b1" in mixed_ids
    assert "gm-b1" in mixed_ids
    # Single persisted batch commit record exists in SQLite
    vconn_b = sqlite3.connect(str(cli.DB_PATH))
    assert fmi.get_batch_commit(vconn_b, mixed_snap["mail_commit"]["batch_id"]) is not None
    vconn_b.close()
    # ONLY AFTER mixed snapshot & commit succeeded is public message marked committed and staging removed!
    assert pub_ledger.get_message("public", "pub-b1")["status"] == "committed"
    assert fmi.load_staged_artifact(data_b, "public", "pub-b1", "snapshot_entry") is None


@pytest.mark.asyncio
async def test_s2_r4_item5_shadow_streak_cron_schedule_offdays_latest_missing_terminal_state_and_explicit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S2 R4 Item 5:
    1. Actual cron schedule (Mon-Fri 09:00 / 21:00 Asia/Hong_Kong): weekend off-days (Sat/Sun)
       do NOT count as missing reports -> 6 weekday green shifts across weekend yield streak=6!
    2. Latest expected-to-be-completed shift (Monday AM) has NO report -> breaks streak (0)!
    3. Failed execution terminal state breaks streak even if a green report file exists on disk!
    4. Premature green report: if shift fails after shadow compare in `cmd_digest`, NO green report
       is written; reports without `shift_succeeded is True` do NOT count!
    5. Old reports missing `explicit` in `shadow_coverage` or `prod_coverage` do NOT count (`explicit is True` required)!
    6. `load_market_digest_shift_schedules_and_outcomes` reads `automations` cron+timezone and `automation_executions`.
    """
    from zoneinfo import ZoneInfo
    from src.dalton.database import market_digest as md_db

    fmi = _load_module("test_fmi_s2_r4_item5", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    hkt = ZoneInfo("Asia/Hong_Kong")
    schedules = [
        {"period": "AM", "cron_expression": "0 9 * * 1-5", "timezone": "Asia/Hong_Kong"},
        {"period": "PM", "cron_expression": "0 21 * * 1-5", "timezone": "Asia/Hong_Kong"},
    ]
    base_shadow = [{"mailbox_key": "user", "feishu_message_id": "fm-1", "source_type": "sales-notes", "rfc_message_id": "m1@gs.com", "body_sha256": "aaa", "image_count": 0}]
    base_prod = [{"id": "gm-1", "source_type": "sales-notes", "rfc_message_id": "m1@gs.com", "body_sha256": "aaa", "image_count": 0}]

    # 6 weekday shifts across a weekend:
    # 2026-11-25 (Wed) AM/PM, 2026-11-26 (Thu) AM/PM, 2026-11-27 (Fri) AM/PM;
    # 2026-11-28 (Sat) & 2026-11-29 (Sun) are off-days!
    weekday_shifts = [
        ("2026-11-25", "AM"),
        ("2026-11-25", "PM"),
        ("2026-11-26", "AM"),
        ("2026-11-26", "PM"),
        ("2026-11-27", "AM"),
        ("2026-11-27", "PM"),
    ]
    outcomes_ok = {shift: "completed" for shift in weekday_shifts}
    for d_str, per in weekday_shifts:
        rep = fmi.build_shadow_compare_report(
            shadow_items=base_shadow,
            prod_items=base_prod,
            date_str=d_str,
            period=per,
            ingest_backend="shadow_compare",
            shadow_coverage={"more_unfetched": False, "failed_reads": 0},
            prod_coverage={"more_unfetched": False, "failed_reads": 0},
        )
        fmi.write_shadow_compare_report(tmp_path, rep, shift_succeeded=True)

    # 1. Evaluated on Sunday 2026-11-29 12:00 HKT -> Sat/Sun are off-days, latest expected is Fri PM -> streak == 6!
    res_weekend = fmi.count_consecutive_green_shadow_shifts(
        tmp_path,
        required=6,
        schedules=schedules,
        as_of=datetime(2026, 11, 29, 12, 0, tzinfo=hkt),
        execution_outcomes=outcomes_ok,
    )
    assert res_weekend["consecutive_green"] == 6
    assert res_weekend["ready_for_cutover"] is True

    # 2. Evaluated on Monday 2026-11-30 10:00 HKT -> Monday AM (09:00) should have completed, NO report -> streak == 0!
    res_mon_missing = fmi.count_consecutive_green_shadow_shifts(
        tmp_path,
        required=6,
        schedules=schedules,
        as_of=datetime(2026, 11, 30, 10, 0, tzinfo=hkt),
        execution_outcomes={**outcomes_ok, ("2026-11-30", "AM"): "completed"},
    )
    assert res_mon_missing["consecutive_green"] == 0
    assert res_mon_missing["ready_for_cutover"] is False
    assert res_mon_missing["shifts"][-1]["date"] == "2026-11-30"
    assert "missing_shadow_report" in res_mon_missing["shifts"][-1]["reasons"]

    # 3. Failed execution terminal state breaks streak even when Fri PM report file exists!
    res_exec_failed = fmi.count_consecutive_green_shadow_shifts(
        tmp_path,
        required=6,
        schedules=schedules,
        as_of=datetime(2026, 11, 29, 12, 0, tzinfo=hkt),
        execution_outcomes={**outcomes_ok, ("2026-11-27", "PM"): "failed"},
    )
    assert res_exec_failed["consecutive_green"] == 0
    assert "execution_failed" in res_exec_failed["shifts"][-1]["reasons"]

    # 4. Old report missing `explicit` in shadow_coverage or prod_coverage MUST NOT count!
    legacy_report = fmi.build_shadow_compare_report(
        shadow_items=base_shadow,
        prod_items=base_prod,
        date_str="2026-11-27",
        period="PM",
        ingest_backend="shadow_compare",
        shadow_coverage={"more_unfetched": False, "failed_reads": 0},
        prod_coverage={"more_unfetched": False, "failed_reads": 0},
        shift_succeeded=True,
    )
    del legacy_report["shadow_coverage"]["explicit"]
    assert fmi.is_shadow_report_eligible_green(legacy_report) is False
    legacy_report2 = fmi.build_shadow_compare_report(
        shadow_items=base_shadow,
        prod_items=base_prod,
        date_str="2026-11-27",
        period="PM",
        ingest_backend="shadow_compare",
        shadow_coverage={"more_unfetched": False, "failed_reads": 0},
        prod_coverage={"more_unfetched": False, "failed_reads": 0},
        shift_succeeded=True,
    )
    del legacy_report2["prod_coverage"]["explicit"]
    assert fmi.is_shadow_report_eligible_green(legacy_report2) is False
    # Unfinalized report (`shift_succeeded=False`) MUST NOT count!
    unfinalized = fmi.build_shadow_compare_report(
        shadow_items=base_shadow,
        prod_items=base_prod,
        date_str="2026-11-27",
        period="PM",
        ingest_backend="shadow_compare",
        shadow_coverage={"more_unfetched": False, "failed_reads": 0},
        prod_coverage={"more_unfetched": False, "failed_reads": 0},
        shift_succeeded=False,
    )
    assert fmi.is_shadow_report_eligible_green(unfinalized) is False

    # 5. Premature green report prevention in `cmd_digest`: if shift fails AFTER shadow compare
    #    (e.g. `label_emails` raises), NO green shadow report is written to disk!
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path / "premature"))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))
    import io

    cli = _load_module("test_cli_s2_r4_item5", MD_CLI_PATH)
    prem_root = tmp_path / "premature"
    cli.DATA_ROOT = prem_root
    cli.WORKSPACE = prem_root
    cli.DB_PATH = prem_root / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = prem_root / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fmi_cli = cli.feishu_ingest_helpers()

    sh_desc = {
        "schema_version": 2,
        "execution_id": str(uuid.uuid4()),
        "ingest_backend": "shadow_compare_user_only",
        "mode": "user_only",
        "run_mode": "shadow",
        "production_source": "legacy_gws",
        "shadow_source": "user_only",
        "uds_socket_path": "/tmp/fake-sh.sock",
        "session_secret": "s",
        "has_user_mailbox": True,
        "has_public_mailbox": False,
        "bound_provider_account_id": "ou_sh",
        "bound_auth_epoch": 1,
    }
    sh_proxy = create_autospec(fmi_cli.FeishuMailProxyClient, instance=True)
    sh_proxy.execution_id = sh_desc["execution_id"]
    sh_proxy.production_source = "legacy_gws"
    sh_proxy.shadow_source = "user_only"
    sh_proxy.ingest_backend = "shadow_compare_user_only"
    sh_proxy.mode = "user_only"
    sh_proxy.run_mode = "shadow"
    sh_proxy.bound_provider_account_id = "ou_sh"
    sh_proxy.bound_auth_epoch = 1
    sh_proxy.check_epoch.return_value = None
    sh_proxy.list_messages.return_value = {"items": [], "has_more": False, "page_token": ""}

    def _fetch_one(c: dict[str, Any]) -> list[dict[str, Any]]:
        c["_fetch_coverage"] = {"pages": 1, "listed": 1, "more_unfetched": False, "failed_reads": 0}
        return [
            {
                "id": "gm-fail-1",
                "from": "analyst@gs.com",
                "subject": "Note",
                "date": "2026-11-28",
                "body": "Body",
                "_mime_payload": {"payload": {"headers": [{"name": "Message-ID", "value": "<m@gs.com>"}]}},
            }
        ]

    cfg_sh = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": ["gs"]},
        "embedding": {"model": "gemini-embedding-2-preview"},
        "gmail": {"label_id": "Label_1"},
    }
    with (
        patch.object(sys, "stdin", io.StringIO(json.dumps(sh_desc) + "\n")),
        patch.object(fmi_cli, "FeishuMailProxyClient", create_autospec(fmi_cli.FeishuMailProxyClient, return_value=sh_proxy)),
        patch.object(cli, "fetch_new_emails", create_autospec(cli.fetch_new_emails, side_effect=_fetch_one)),
        patch.object(cli, "index_raw_emails", create_autospec(cli.index_raw_emails, return_value=1)),
        patch.object(cli, "label_emails", create_autospec(cli.label_emails, side_effect=RuntimeError("gmail label failed after shadow"))),
    ):
        with pytest.raises(RuntimeError, match="gmail label failed after shadow"):
            cli.cmd_digest(SimpleNamespace(period="AM", mail_proxy_stdin=True), cfg_sh)
    rep_dir = fmi_cli.mail_ingest_state_dir(prem_root) / "shadow_reports"
    assert not rep_dir.exists() or list(rep_dir.glob("shadow_*.json")) == []

    # 6. Verify `load_market_digest_shift_schedules_and_outcomes` queries `automations` & `automation_executions`
    from psycopg import AsyncConnection, AsyncCursor

    fake_cur = create_autospec(AsyncCursor, instance=True)
    fake_cur.__aenter__.return_value = fake_cur
    fake_cur.__aexit__.return_value = False
    fake_cur.fetchall.side_effect = [
        [
            {
                "automation_id": "11111111-1111-1111-1111-111111111111",
                "cron_expression": "0 9 * * 1-5",
                "timezone": "Asia/Hong_Kong",
                "status": "active",
                "metadata": {
                    "report_profile": {
                        "profile": "market-digest-am",
                        "report_targets": ["feishu:chat:oc_test123"],
                        "failure_targets": [],
                    }
                },
            }
        ],
        [
            {
                "execution_id": "22222222-2222-2222-2222-222222222222",
                "automation_id": "11111111-1111-1111-1111-111111111111",
                "status": "completed",
                "scheduled_at": datetime(2026, 11, 27, 9, 0, tzinfo=hkt),
                "completed_at": datetime(2026, 11, 27, 9, 5, tzinfo=hkt),
            }
        ],
    ]
    fake_conn = create_autospec(AsyncConnection, instance=True)
    fake_conn.cursor.return_value = fake_cur
    loaded_scheds, loaded_outcomes = await md_db.load_market_digest_shift_schedules_and_outcomes(conn=fake_conn)
    assert len(loaded_scheds) == 1
    assert loaded_scheds[0]["period"] == "AM"
    assert loaded_scheds[0]["cron_expression"] == "0 9 * * 1-5"
    assert loaded_scheds[0]["timezone"] == "Asia/Hong_Kong"
    assert len(loaded_outcomes) == 1
    assert loaded_outcomes[0]["status"] == "completed"


def test_s2_r4_item6_gmail_headers_missing_or_nonstring_value_stays_retryable(
    tmp_path: Path,
) -> None:
    """S2 R4 Item 6: Every header in Gmail's `payload.headers` MUST have a non-empty `name`
    AND a string `value`. Incomplete headers like `{"name": "Message-ID"}` or non-string `value`
    MUST be rejected by `_extract_valid_gmail_headers` and remain retryable (never trigger hash fallback).
    """
    fmi = _load_module("test_fmi_s2_r4_item6", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    assert fmi._extract_valid_gmail_headers({"payload": {"headers": [{"name": "Message-ID"}]}}) is None
    assert fmi._extract_valid_gmail_headers({"payload": {"headers": [{"name": "Message-ID", "value": None}]}}) is None
    assert fmi._extract_valid_gmail_headers({"payload": {"headers": [{"name": "Message-ID", "value": 123}]}}) is None
    assert fmi._extract_valid_gmail_headers({"payload": {"headers": [{"name": "Subject", "value": ""}]}}) is not None

    conn = sqlite3.connect(str(tmp_path / "vectors_item6.db"))
    conn.execute(
        """
        CREATE TABLE email_chunks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            date TEXT NOT NULL,
            email_id TEXT,
            message_id TEXT,
            sender TEXT,
            subject TEXT,
            chunk_index INTEGER,
            content TEXT NOT NULL
        )
        """
    )
    for eid in ("gm-missing-val", "gm-none-val", "gm-int-val"):
        conn.execute(
            "INSERT INTO email_chunks (date, email_id, message_id, sender, subject, chunk_index, content) VALUES (?,?,?,?,?,?,?)",
            ("2026-11-28", eid, None, "a@gs.com", "S", 0, "From: a@gs.com\nSubject: S\n\nBody text."),
        )
    conn.commit()

    def _meta_fn(eid: str) -> dict[str, Any]:
        if eid == "gm-missing-val":
            return {"id": eid, "payload": {"headers": [{"name": "Message-ID"}]}}
        if eid == "gm-none-val":
            return {"id": eid, "payload": {"headers": [{"name": "Message-ID", "value": None}]}}
        if eid == "gm-int-val":
            return {"id": eid, "payload": {"headers": [{"name": "Message-ID", "value": 42}]}}
        raise AssertionError(eid)

    res = fmi.backfill_dedupe_keys(conn, gws_get_metadata_fn=_meta_fn)
    assert res["ok"] is False
    assert res["retryable_errors"] == 3
    assert res["backfilled_sha256"] == 0
    assert conn.execute("SELECT COUNT(*) FROM ingested_mail_dedupe").fetchone()[0] == 0
    conn.close()


def test_s2_r4_item7_self_test_unsupported_backend_exits_nonzero_json_and_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """S2 R4 Item 7: All self-test failures (including `unsupported_backend` from env var or
    proxy descriptor) go through the SAME unified output & non-zero exit path in both JSON
    and text modes, displaying the fixed error code `unsupported_backend` in text mode.
    """
    import io

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    monkeypatch.setenv("DALTON_MAIL_INGEST_BACKEND", "feishu_typo_mode")
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    cli = _load_module("test_cli_s2_r4_item7", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cfg = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": ["gs"]},
        "embedding": {"model": "gemini-embedding-2-preview"},
    }
    args_env = SimpleNamespace(mail_proxy_stdin=False)

    # 1. JSON mode via env var -> exit 1 & structured error_code
    cli.JSON_MODE = True
    with pytest.raises(SystemExit) as exc_json:
        cli.cmd_self_test(args_env, cfg)
    assert exc_json.value.code == 1
    out_json = json.loads(capsys.readouterr().out)
    assert out_json["ok"] is False
    assert out_json["backend"] == "feishu_typo_mode"
    assert out_json["checks"]["backend"]["error_code"] == "unsupported_backend"

    # 2. Text mode via env var -> exit 1 & fixed error code (never `ERROR: unknown`)
    cli.JSON_MODE = False
    with pytest.raises(SystemExit) as exc_txt:
        cli.cmd_self_test(args_env, cfg)
    assert exc_txt.value.code == 1
    out_txt = capsys.readouterr().out
    assert "[FAIL] backend: unsupported_backend" in out_txt
    assert "ERROR: unknown" not in out_txt

    # 3. Unknown mode from proxy descriptor stdin (text mode) -> exit 1 & fixed error code
    args_stdin = SimpleNamespace(mail_proxy_stdin=True)
    bad_desc = {"uds_socket_path": "/tmp/fake.sock", "ingest_backend": "bogus_proxy_mode"}
    with patch.object(sys, "stdin", io.StringIO(json.dumps(bad_desc) + "\n")):
        with pytest.raises(SystemExit) as exc_proxy:
            cli.cmd_self_test(args_stdin, cfg)
    assert exc_proxy.value.code == 1
    out_proxy = capsys.readouterr().out
    assert "backend: bogus_proxy_mode" in out_proxy
    assert "[FAIL] backend: unsupported_backend" in out_proxy


# ---------------------------------------------------------------------------
# 10. Step 2 Round 5 Regression Tests (2026-11-28 decision + Items 3a/3b/3d/3e/3f)
# ---------------------------------------------------------------------------


def test_s2_r5_item3a_prepare_to_save_get_finalize_end_to_end_personal_mail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S2 R5 Item 3a: Full flow prepare -> output/save -> output/get -> output/finalize
    succeeds cleanly for a Feishu personal-mailbox batch because `_bound_inputs` reads by date
    without execution-ID restrictions."""
    from datetime import timezone as _tz

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))

    mdi = _load_module("test_mdi_s2_r5_item3a", SCRIPTS_DIR / "market_digest_inputs.py")
    mdo = _load_module("test_mdo_s2_r5_item3a", SCRIPTS_DIR / "market_digest_outputs.py")
    cli = _load_module("test_cli_s2_r5_item3a", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fmi = cli.feishu_ingest_helpers()

    # Initialize vectors.db (provides `chunks` + `email_batch_commits`)
    vconn = cli.init_feishu_db()
    batch_id = "batch_r5_3a_ok"
    fmi.record_batch_commit(
        vconn,
        batch_id=batch_id,
        ingest_backend="feishu_user_only",
        bound_provider_account_id="ou_r5_3a",
        bound_auth_epoch=2,
        date_str="2026-11-28",
        period="AM",
        commit=True,
    )
    vconn.close()

    state_root = tmp_path / "input_state"
    body_root = tmp_path / "body_state"
    memory_dir = tmp_path / "market_memory"
    skill_dir = tmp_path / "skills" / "market-digest"
    (skill_dir / "scripts").mkdir(parents=True, exist_ok=True)
    (skill_dir / "scripts" / "market_digest_cli.py").write_text("# stub\n", encoding="utf-8")
    tmtb_script = tmp_path / "tmtb_fetch.py"
    tmtb_script.write_text("# stub\n", encoding="utf-8")

    # Write committed formal digest JSON produced by a Feishu personal-mailbox shift
    digest_json = cli.DIGEST_OUTPUT_DIR / "digest_2026-11-28_AM.json"
    digest_json.write_text(
        json.dumps(
            {
                "ok": True,
                "status": "emails_fetched",
                "date": "2026-11-28",
                "period": "AM",
                "mail_commit": {"ingest_backend": "feishu_user_only", "batch_id": batch_id},
                "emails": [
                    {
                        "id": "feishu:user:r5-3a-1",
                        "from": "analyst@gs.com",
                        "subject": "GS Semi Morning Note",
                        "body": "HBM4 ramp on schedule for 2H26.",
                        "mailbox_key": "user",
                        "source_channel": "feishu_user",
                        "source_account_id": "ou_r5_3a",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    prep_cfg = mdi.PrepareConfig(
        state_root=state_root,
        skill_dir=skill_dir,
        tmtb_script=tmtb_script,
        python_executable=Path(sys.executable),
        repo_root=REPO_ROOT,
        digest_output_dir=cli.DIGEST_OUTPUT_DIR,
    )
    now_hkt = datetime(2026, 11, 28, 9, 0, tzinfo=_tz(timedelta(hours=8)))
    exec_id = str(uuid.uuid4())

    def _stub_runner(
        argv: list[str],
        *,
        env: Mapping[str, str],
        timeout_seconds: float,
        stdout_limit_bytes: int,
        stderr_limit_bytes: int,
        on_spawn: Any = None,
        input_bytes: bytes | None = None,
    ) -> Any:
        _ = (env, timeout_seconds, stdout_limit_bytes, stderr_limit_bytes, on_spawn, input_bytes)
        if any("tmtb" in str(a) for a in argv):
            return mdi.ChildResult(
                returncode=0,
                stdout=json.dumps({"ok": True, "count": 0, "new_count": 0, "docs": [], "pending_snippets": []}),
                stdout_truncated=False,
                stderr_byte_count=0,
                stderr_truncated=False,
                timed_out=False,
                pid=None,
                still_running=False,
            )
        return mdi.ChildResult(
            returncode=0,
            stdout=digest_json.read_text(encoding="utf-8"),
            stdout_truncated=False,
            stderr_byte_count=0,
            stderr_truncated=False,
            timed_out=False,
            pid=None,
            still_running=False,
        )

    # 1. Prepare binds execution_id to the Feishu personal-mail batch
    prep_res = mdi.prepare_execution_inputs(
        prep_cfg,
        "AM",
        exec_id,
        now=now_hkt,
        runner=_stub_runner,
        mail_bundle=None,
    )
    assert prep_res["ok"] is True
    assert prep_res["preparation_status"] in ("ready", "ready_degraded")
    assert prep_res["authoritative_date"] == "2026-11-28"

    # 2. output/save -> output/get -> output/finalize all succeed through `_bound_inputs`!
    out_cfg = mdo.OutputConfig(
        input_state_root=state_root,
        body_state_root=body_root,
        market_memory_dir=memory_dir,
        index_db_path=cli.DB_PATH,
        embedding_model="gemini-embedding-2-preview",
    )
    md_body = (
        "# \U0001f4ca \u5e02\u573a\u6668\u62a5 \u2014 2026-11-28\n\n"
        "## \U0001f525 \u6838\u5fc3\u89c2\u70b9\n"
        "- GS: HBM4 ramp on schedule for 2H26.\n\n"
        "## \U0001f4dd \u6765\u6e90\n"
        "- GS Semi Morning Note (analyst@gs.com)\n"
    )
    saved = mdo.save_output(out_cfg, exec_id, "AM", md_body)
    assert saved["ok"] is True, saved
    body_sha = saved["body_sha256"]

    fetched = mdo.get_output(out_cfg, exec_id, "AM", include_body=True)
    assert fetched["ok"] is True, fetched
    assert fetched["body_sha256"] == body_sha
    assert "HBM4 ramp" in fetched["markdown"]

    def _embedder(texts: list[str], _model: str) -> list[list[float]]:
        return [[0.25, 0.5, 0.75] for _ in texts]

    finalized = mdo.finalize_output(out_cfg, exec_id, "AM", body_sha, embedder=_embedder)
    assert finalized["ok"] is True, finalized
    assert finalized["code"] == "finalized"
    assert (memory_dir / "2026-11-28.md").is_file()


def test_s2_r5_item3b_shadow_compare_formal_gmail_output_has_no_feishu_commit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """S2 R5 Item 3b: Under `shadow_compare` / `shadow_compare_user_only`, formal digest output
    comes purely from Gmail (`production_source='legacy_gws'`), so the formal snapshot carries NO
    Feishu `mail_commit` and `_select_digest` treats it as a pure Gmail artifact."""
    from datetime import timezone as _tz
    import io

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    mdi = _load_module("test_mdi_s2_r5_item3b", SCRIPTS_DIR / "market_digest_inputs.py")
    cli = _load_module("test_cli_s2_r5_item3b", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fmi = cli.feishu_ingest_helpers()
    import funda_ai

    today_hkt = datetime.now(_tz(timedelta(hours=8))).strftime("%Y-%m-%d")
    shadow_desc = {
        "schema_version": 2,
        "execution_id": str(uuid.uuid4()),
        "ingest_backend": "shadow_compare_user_only",
        "mode": "user_only",
        "run_mode": "shadow",
        "production_source": "legacy_gws",
        "shadow_source": "feishu_user_only",
        "uds_socket_path": "/tmp/fake-shadow-3b.sock",
        "session_secret": "s",
        "has_user_mailbox": True,
        "has_public_mailbox": False,
        "bound_provider_account_id": "ou_shadow_3b",
        "bound_auth_epoch": 1,
    }
    fake_proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    fake_proxy.execution_id = shadow_desc["execution_id"]
    fake_proxy.ingest_backend = "shadow_compare_user_only"
    fake_proxy.mode = "user_only"
    fake_proxy.run_mode = "shadow"
    fake_proxy.production_source = "legacy_gws"
    fake_proxy.shadow_source = "feishu_user_only"
    fake_proxy.has_user_mailbox = True
    fake_proxy.has_public_mailbox = False
    fake_proxy.bound_provider_account_id = "ou_shadow_3b"
    fake_proxy.bound_auth_epoch = 1
    fake_proxy.check_epoch.return_value = None
    fake_proxy.list_messages.return_value = {"items": [], "has_more": False, "page_token": ""}

    gmail_email = {
        "id": "gm-shadow-3b",
        "from": "analyst@gs.com",
        "subject": "Pure Gmail Formal Note",
        "date": today_hkt,
        "body": "GMAIL_FORMAL_BODY_3B",
        "_mime_payload": {"payload": {"headers": [{"name": "Message-ID", "value": "<gm-3b@gs.com>"}]}},
    }
    cli.JSON_MODE = True
    cfg = {
        "gmail": {"label_id": "Label_MarketDigest"},
        "email_sources": {"domains": ["gs.com"], "priority_senders": ["gs"]},
        "embedding": {"model": "gemini-embedding-2-preview"},
    }
    with (
        patch.object(sys, "stdin", io.StringIO(json.dumps(shadow_desc) + "\n")),
        patch.object(fmi, "FeishuMailProxyClient", create_autospec(fmi.FeishuMailProxyClient, return_value=fake_proxy)),
        patch.object(cli, "fetch_new_emails", create_autospec(cli.fetch_new_emails, return_value=[gmail_email])),
        patch.object(cli, "label_emails", create_autospec(cli.label_emails, return_value=None)),
        patch.object(cli, "embed_texts", create_autospec(cli.embed_texts, side_effect=lambda texts, _c: [[0.1] * funda_ai.DIMS for _ in texts])),
        patch.object(cli, "process_image_queue", create_autospec(cli.process_image_queue, return_value={"ok": True, "status": "ok"})),
        patch.object(cli, "run_funda_index_pending", create_autospec(cli.run_funda_index_pending, return_value={"ok": True, "status": "ok"})),
    ):
        cli.cmd_digest(SimpleNamespace(period="AM", hours=12, no_index=False, mail_proxy_stdin=True), cfg)

    out_payload = json.loads(capsys.readouterr().out)
    assert out_payload["ok"] is True
    assert "mail_commit" not in out_payload
    snap_path = cli.DIGEST_OUTPUT_DIR / f"digest_{today_hkt}_AM.json"
    snap = json.loads(snap_path.read_text(encoding="utf-8"))
    assert "mail_commit" not in snap
    assert [e["id"] for e in snap["emails"]] == ["gm-shadow-3b"]

    # Host `_select_digest` classifies `shadow_compare_user_only` formal output as `legacy_gws`
    # and accepts it WITHOUT requiring a Feishu `email_batch_commits` row!
    prep_cfg = SimpleNamespace(digest_output_dir=cli.DIGEST_OUTPUT_DIR)
    att = {
        "period": "AM",
        "started_hkt_date": today_hkt,
        "started_unix": 0.0,
        "may_cross_midnight": False,
        "mail_production_source": mdi._mail_production_source(shadow_desc),
    }
    assert att["mail_production_source"] == "legacy_gws"
    doc, _raw, kind, err = mdi._select_digest(prep_cfg, att, None)
    assert doc is not None and kind == "file" and err is None


def test_s2_r5_item3d_commit_after_funda_and_image_queue_and_uncommitted_json_not_merged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """S2 R5 Item 3d:
    1. `email_batch_commits` is written strictly AFTER `funda-ai` archiving and live image queue
       publishing (if crash happens right before `record_batch_commit`, `email_batch_commits` is
       empty while `funda-ai`/queue/JSON may exist, and readers see 0 committed rows).
    2. Both `cmd_digest` and `cmd_catchup_feishu` refuse to merge an uncommitted prior JSON whose
       `mail_commit.batch_id` is absent from `email_batch_commits`."""
    from datetime import timezone as _tz
    import io

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    cli = _load_module("test_cli_s2_r5_item3d", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fmi = cli.feishu_ingest_helpers()
    import funda_ai

    today_hkt = datetime.now(_tz(timedelta(hours=8))).strftime("%Y-%m-%d")
    now_ms = int(datetime.now(UTC).timestamp() * 1000)

    # Part 1: Verify exact ordering via event trace inside `_commit_feishu_production_batch`
    events: list[str] = []
    orig_capture = funda_ai.Store.capture
    orig_queue = cli.queue_feishu_sales_images
    orig_record_commit = fmi.record_batch_commit

    def _traced_capture(
        self_store: Any,
        mail: Any,
        raw: Any = None,
        received_at: Any = None,
        *,
        enqueue_images: bool = True,
    ) -> Any:
        events.append("funda_archive")
        return orig_capture(self_store, mail, raw=raw, received_at=received_at, enqueue_images=enqueue_images)

    def _traced_queue(email: Any, date_str: str) -> Any:
        events.append("image_queue_publish")
        return orig_queue(email, date_str)

    def _traced_commit(
        conn: sqlite3.Connection,
        *,
        batch_id: str,
        ingest_backend: str,
        bound_provider_account_id: str = "",
        bound_auth_epoch: int = 0,
        execution_id: str = "",
        date_str: str = "",
        period: str = "",
        snapshot_published: bool | int = True,
        commit: bool = True,
    ) -> None:
        events.append("batch_commit_record")
        return orig_record_commit(
            conn,
            batch_id=batch_id,
            ingest_backend=ingest_backend,
            bound_provider_account_id=bound_provider_account_id,
            bound_auth_epoch=bound_auth_epoch,
            execution_id=execution_id,
            date_str=date_str,
            period=period,
            snapshot_published=snapshot_published,
            commit=commit,
        )

    funda_eml = _make_eml_bytes(
        sender="fundaai@substack.com",
        subject="Funda Order Test",
        body_text="FUNDA_ORDER_BODY_3D macro view",
        message_id="<funda-order-3d@substack.com>",
    )
    sales_eml = _make_eml_bytes(
        sender="analyst@gs.com",
        subject="Sales Order Test",
        body_text="SALES_ORDER_BODY_3D semi check",
        message_id="<sales-order-3d@gs.com>",
        html_body='<html><body><img src="cid:ord1" width="300" height="200"/></body></html>',
        inline_png_cid="ord1",
        inline_png_bytes=_make_png_bytes(),
    )
    proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy.execution_id = str(uuid.uuid4())
    proxy.ingest_backend = "feishu_user_only"
    proxy.mode = "user_only"
    proxy.run_mode = "production"
    proxy.bound_provider_account_id = "ou_3d"
    proxy.bound_auth_epoch = 1
    proxy.check_epoch.return_value = None
    proxy.list_messages.return_value = {"items": ["m-funda", "m-sales"], "has_more": False, "page_token": ""}
    proxy.get_message.side_effect = lambda _mb, mid: {
        "message_id": mid,
        "internal_date": str(now_ms),
        "raw": _make_b64url(funda_eml if mid == "m-funda" else sales_eml),
        "attachments": [],
    }

    vec_conn = cli.init_db()
    out_file = cli.DIGEST_OUTPUT_DIR / f"digest_{today_hkt}_AM.json"
    cfg = {
        "email_sources": {"domains": ["gs.com", "substack.com"], "priority_senders": ["gs"]},
        "embedding": {"model": "gemini-embedding-2-preview"},
    }
    with (
        patch.object(cli, "embed_texts", create_autospec(cli.embed_texts, side_effect=lambda texts, _c: [[0.1] * funda_ai.DIMS for _ in texts])),
        patch.object(funda_ai.Store, "capture", create_autospec(funda_ai.Store.capture, side_effect=_traced_capture)),
        patch.object(cli, "queue_feishu_sales_images", create_autospec(cli.queue_feishu_sales_images, side_effect=_traced_queue)),
        patch.object(fmi, "record_batch_commit", create_autospec(fmi.record_batch_commit, side_effect=_traced_commit)),
    ):
        cli._run_feishu_production_mailboxes(
            proxy=proxy,
            mailboxes=["user"],
            config=cfg,
            date_str=today_hkt,
            period="AM",
            out_file=out_file,
            prior_emails=[],
            prior_chunks=0,
            vec_conn=vec_conn,
        )
    assert "funda_archive" in events
    assert "image_queue_publish" in events
    assert "batch_commit_record" in events
    assert events.index("funda_archive") < events.index("batch_commit_record")
    assert events.index("image_queue_publish") < events.index("batch_commit_record")
    vec_conn.close()

    # Part 2: Uncommitted prior JSON is ignored by BOTH `cmd_digest` AND `cmd_catchup_feishu`!
    pm_file = cli.DIGEST_OUTPUT_DIR / f"digest_{today_hkt}_PM.json"
    uncommitted_pm = {
        "ok": True,
        "status": "emails_fetched",
        "date": today_hkt,
        "period": "PM",
        "raw_chunks_indexed": 5,
        "mail_commit": {"ingest_backend": "feishu_user_only", "batch_id": "never_committed_batch_3d"},
        "emails": [
            {"id": "feishu:user:ghost-uncommitted", "from": "a@gs.com", "subject": "Ghost", "body": "DO_NOT_MERGE_GHOST"}
        ],
    }
    pm_file.write_text(json.dumps(uncommitted_pm), encoding="utf-8")
    desc = {
        "schema_version": 2,
        "execution_id": str(uuid.uuid4()),
        "ingest_backend": "feishu_user_only",
        "mode": "user_only",
        "run_mode": "production",
        "production_source": "feishu_user_only",
        "shadow_source": None,
        "uds_socket_path": "/tmp/fake-3d.sock",
        "session_secret": "s",
        "has_user_mailbox": True,
        "has_public_mailbox": False,
        "bound_provider_account_id": "ou_3d",
        "bound_auth_epoch": 1,
    }
    fresh_proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    fresh_proxy.execution_id = desc["execution_id"]
    fresh_proxy.ingest_backend = "feishu_user_only"
    fresh_proxy.mode = "user_only"
    fresh_proxy.run_mode = "production"
    fresh_proxy.production_source = "feishu_user_only"
    fresh_proxy.shadow_source = None
    fresh_proxy.has_user_mailbox = True
    fresh_proxy.has_public_mailbox = False
    fresh_proxy.bound_provider_account_id = "ou_3d"
    fresh_proxy.bound_auth_epoch = 1
    fresh_proxy.check_epoch.return_value = None
    fresh_proxy.list_messages.return_value = {"items": [], "has_more": False, "page_token": ""}

    cli.JSON_MODE = True
    with (
        patch.object(sys, "stdin", io.StringIO(json.dumps(desc) + "\n")),
        patch.object(fmi, "FeishuMailProxyClient", create_autospec(fmi.FeishuMailProxyClient, return_value=fresh_proxy)),
        patch.object(cli, "process_image_queue", create_autospec(cli.process_image_queue, return_value={"ok": True, "status": "ok"})),
        patch.object(cli, "run_funda_index_pending", create_autospec(cli.run_funda_index_pending, return_value={"ok": True, "status": "ok"})),
    ):
        cli.cmd_catchup_feishu(SimpleNamespace(period="PM", mail_proxy_stdin=True), cfg)
    cu_res = json.loads(capsys.readouterr().out)
    assert cu_res.get("skipped_prior_reason") == "uncommitted_mail_batch"
    assert cu_res["caught_up_count"] == 0

    # Also verify `cmd_digest` with a fresh email does NOT merge the uncommitted ghost entry!
    fresh_pm_eml = _make_eml_bytes(
        sender="analyst@gs.com",
        subject="Fresh PM Note",
        body_text="FRESH_PM_ONLY_3D",
        message_id="<fresh-pm-3d@gs.com>",
    )
    fresh_proxy.list_messages.return_value = {"items": ["pm-fresh-1"], "has_more": False, "page_token": ""}
    fresh_proxy.get_message.return_value = {
        "message_id": "pm-fresh-1",
        "internal_date": str(now_ms + 5000),
        "raw": _make_b64url(fresh_pm_eml),
        "attachments": [],
    }
    with (
        patch.object(sys, "stdin", io.StringIO(json.dumps(desc) + "\n")),
        patch.object(fmi, "FeishuMailProxyClient", create_autospec(fmi.FeishuMailProxyClient, return_value=fresh_proxy)),
        patch.object(cli, "embed_texts", create_autospec(cli.embed_texts, side_effect=lambda texts, _c: [[0.1] * funda_ai.DIMS for _ in texts])),
        patch.object(cli, "process_image_queue", create_autospec(cli.process_image_queue, return_value={"ok": True, "status": "ok"})),
        patch.object(cli, "run_funda_index_pending", create_autospec(cli.run_funda_index_pending, return_value={"ok": True, "status": "ok"})),
    ):
        cli.cmd_digest(SimpleNamespace(period="PM", hours=12, no_index=False, mail_proxy_stdin=True), cfg)
    dig_res = json.loads(capsys.readouterr().out)
    assert dig_res["ok"] is True
    pm_after = json.loads(pm_file.read_text(encoding="utf-8"))
    assert [e["id"] for e in pm_after["emails"]] == ["feishu:user:pm-fresh-1"]
    assert "DO_NOT_MERGE_GHOST" not in pm_file.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_s2_r5_item3e_ops_mail_shadow_streak_wires_cron_and_execution_id_outcomes(
    tmp_path: Path,
) -> None:
    """S2 R5 Item 3e: `gws_migration_probe.run_mail_shadow_streak_check` calls
    `load_market_digest_shift_schedules_and_outcomes` to wire real cron, timezone, and execution
    terminal states, verifying each shadow report's `execution_id` against DB terminal status."""
    from contextlib import asynccontextmanager

    probe = _load_module("test_probe_s2_r5_3e", REPO_ROOT / "scripts" / "dalton" / "ops" / "gws_migration_probe.py")
    fmi = _load_module("test_fmi_s2_r5_3e", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    from src.dalton.database import market_digest as md_db

    # Mon–Fri AM/PM cron schedule in Asia/Shanghai (no Sat/Sun shifts)
    am_auto_id = str(uuid.uuid4())
    pm_auto_id = str(uuid.uuid4())
    schedules = [
        {"automation_id": am_auto_id, "period": "AM", "cron_expression": "30 8 * * 1-5", "timezone": "Asia/Shanghai"},
        {"automation_id": pm_auto_id, "period": "PM", "cron_expression": "0 17 * * 1-5", "timezone": "Asia/Shanghai"},
    ]
    # Mon 2026-11-30 18:00 HKT -> expected recent shifts (newest first):
    # (2026-11-30 PM, AM), (2026-11-27 PM, AM), (2026-11-26 PM, AM) -> skips Sat/Sun 11-28/11-29!
    as_of_utc = datetime(2026, 11, 30, 10, 0, tzinfo=UTC)  # 18:00 HKT
    expected_shifts = [
        ("2026-11-26", "AM", "exec-1", am_auto_id, "2026-11-26T00:30:00+00:00"),
        ("2026-11-26", "PM", "exec-2", pm_auto_id, "2026-11-26T09:00:00+00:00"),
        ("2026-11-27", "AM", "exec-3", am_auto_id, "2026-11-27T00:30:00+00:00"),
        ("2026-11-27", "PM", "exec-4", pm_auto_id, "2026-11-27T09:00:00+00:00"),
        ("2026-11-30", "AM", "exec-5", am_auto_id, "2026-11-30T00:30:00+00:00"),
        ("2026-11-30", "PM", "exec-6", pm_auto_id, "2026-11-30T09:00:00+00:00"),
    ]
    rep_dir = fmi.mail_ingest_state_dir(tmp_path) / "shadow_reports"
    rep_dir.mkdir(parents=True, exist_ok=True)
    for d, p, eid, _aid, _sched_at in expected_shifts:
        rep_file = rep_dir / f"shadow_{d}_{p}.json"
        rep_file.write_text(
            json.dumps(
                {
                    "schema": 2,
                    "rules_version": fmi.SHADOW_COMPARE_RULES_VERSION,
                    "date": d,
                    "period": p,
                    "ingest_backend": "shadow_compare",
                    "execution_id": eid,
                    "all_green": True,
                    "shift_succeeded": True,
                    "shadow_scan_complete": True,
                    "prod_scan_complete": True,
                    "failed_reads": 0,
                    "prod_failed_reads": 0,
                    "prod_coverage": {"explicit": True, "more_unfetched": False},
                    "shadow_coverage": {"explicit": True, "more_unfetched": False},
                }
            ),
            encoding="utf-8",
        )
        fmi.write_shadow_execution_verdict(
            tmp_path,
            execution_id=eid,
            verdict="green",
            ok=True,
            all_green=True,
            report_written=True,
            period=p,
            date_str=d,
            ingest_backend="shadow_compare",
            report_sha256=hashlib.sha256(rep_file.read_bytes()).hexdigest(),
        )

    outcomes_all_ok = [
        {
            "date": d,
            "period": p,
            "execution_id": eid,
            "automation_id": aid,
            "scheduled_at": sched_at,
            "timezone": "Asia/Shanghai",
            "status": "completed",
        }
        for d, p, eid, aid, sched_at in expected_shifts
    ]

    @asynccontextmanager
    async def _noop_pool():
        yield

    # 1. All 6 cron shifts have matching completed execution_id -> ready_for_cutover=True, exit 0!
    with (
        patch.object(probe, "open_probe_db_pool", _noop_pool),
        patch.object(
            md_db,
            "load_market_digest_shift_schedules_and_outcomes",
            create_autospec(
                md_db.load_market_digest_shift_schedules_and_outcomes,
                return_value=(schedules, outcomes_all_ok),
            ),
        ) as mock_loader,
    ):
        code_ok, payload_ok = await probe.run_mail_shadow_streak_check(
            required=6,
            ingest_backend="shadow_compare",
            as_of=as_of_utc,
            research_home=tmp_path,
        )
    assert mock_loader.call_count == 1
    assert code_ok == 0, payload_ok
    assert payload_ok["ready_for_cutover"] is True
    assert payload_ok["consecutive_green"] == 6

    # 2. If latest shift's execution_id actually FAILED after digest finished, streak MUST break (0, exit 2)!
    outcomes_latest_failed = [
        *outcomes_all_ok[:-1],
        {**outcomes_all_ok[-1], "status": "failed"},
    ]
    with (
        patch.object(probe, "open_probe_db_pool", _noop_pool),
        patch.object(
            md_db,
            "load_market_digest_shift_schedules_and_outcomes",
            create_autospec(
                md_db.load_market_digest_shift_schedules_and_outcomes,
                return_value=(schedules, outcomes_latest_failed),
            ),
        ),
    ):
        code_fail, payload_fail = await probe.run_mail_shadow_streak_check(
            required=6,
            ingest_backend="shadow_compare",
            as_of=as_of_utc,
            research_home=tmp_path,
        )
    assert code_fail == 2
    assert payload_fail["ready_for_cutover"] is False
    assert payload_fail["consecutive_green"] == 0
    assert payload_fail["shifts"][-1]["reasons"] == ["execution_failed"]

    # 3. If report's execution_id mismatches the completed DB execution_id -> rejected!
    outcomes_mismatch = [
        *outcomes_all_ok[:-1],
        {**outcomes_all_ok[-1], "execution_id": "exec-other-999"},
    ]
    with (
        patch.object(probe, "open_probe_db_pool", _noop_pool),
        patch.object(
            md_db,
            "load_market_digest_shift_schedules_and_outcomes",
            create_autospec(
                md_db.load_market_digest_shift_schedules_and_outcomes,
                return_value=(schedules, outcomes_mismatch),
            ),
        ),
    ):
        code_mis, payload_mis = await probe.run_mail_shadow_streak_check(
            required=6,
            ingest_backend="shadow_compare",
            as_of=as_of_utc,
            research_home=tmp_path,
        )
    assert code_mis == 2
    assert payload_mis["consecutive_green"] == 0
    assert payload_mis["shifts"][-1]["reasons"] == ["execution_id_mismatch"]


def test_s2_r5_item3f_self_test_empty_bad_proxy_and_corrupt_config_unified_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """S2 R5 Item 3f: `self-test` routes empty proxy descriptor stdin, invalid proxy descriptor
    JSON, AND corrupt `config.json` through the unified JSON/text output path with non-zero exit."""
    import io

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    monkeypatch.delenv("DALTON_MAIL_INGEST_BACKEND", raising=False)
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    cli = _load_module("test_cli_s2_r5_item3f", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.CONFIG_PATH = tmp_path / "config.json"

    # Case 1: Corrupt config.json via `main()` in JSON and text modes
    cli.CONFIG_PATH.write_text("{corrupt json!!!", encoding="utf-8")
    with patch.object(sys, "argv", ["market_digest_cli.py", "--json", "self-test"]):
        with pytest.raises(SystemExit) as exc_cfg_json:
            cli.main()
    assert exc_cfg_json.value.code == 1
    out_cfg_json = json.loads(capsys.readouterr().out)
    assert out_cfg_json["ok"] is False
    assert out_cfg_json["checks"]["config"]["error_code"] == "config_invalid_json"

    with patch.object(sys, "argv", ["market_digest_cli.py", "self-test"]):
        with pytest.raises(SystemExit) as exc_cfg_txt:
            cli.main()
    assert exc_cfg_txt.value.code == 1
    out_cfg_txt = capsys.readouterr().out
    assert "[FAIL] config: config_invalid_json" in out_cfg_txt

    # Write valid config.json for proxy descriptor tests
    cli.CONFIG_PATH.write_text(
        json.dumps(
            {
                "email_sources": {"domains": ["gs.com"], "priority_senders": ["gs"]},
                "embedding": {"model": "gemini-embedding-2-preview"},
            }
        ),
        encoding="utf-8",
    )

    # Case 2: Empty `--mail-proxy-stdin` (JSON & text)
    with (
        patch.object(sys, "argv", ["market_digest_cli.py", "--json", "self-test", "--mail-proxy-stdin"]),
        patch.object(sys, "stdin", io.StringIO("")),
    ):
        with pytest.raises(SystemExit) as exc_empty_json:
            cli.main()
    assert exc_empty_json.value.code == 1
    out_empty_json = json.loads(capsys.readouterr().out)
    assert out_empty_json["ok"] is False
    assert out_empty_json["checks"]["mail_proxy_descriptor"]["error_code"] == "missing_mail_proxy_descriptor"

    with (
        patch.object(sys, "argv", ["market_digest_cli.py", "self-test", "--mail-proxy-stdin"]),
        patch.object(sys, "stdin", io.StringIO("   \n")),
    ):
        with pytest.raises(SystemExit) as exc_empty_txt:
            cli.main()
    assert exc_empty_txt.value.code == 1
    assert "[FAIL] mail_proxy_descriptor: missing_mail_proxy_descriptor" in capsys.readouterr().out

    # Case 3: Malformed JSON in `--mail-proxy-stdin` (JSON & text)
    with (
        patch.object(sys, "argv", ["market_digest_cli.py", "--json", "self-test", "--mail-proxy-stdin"]),
        patch.object(sys, "stdin", io.StringIO("{bad-proxy-json\n")),
    ):
        with pytest.raises(SystemExit) as exc_bad_json:
            cli.main()
    assert exc_bad_json.value.code == 1
    out_bad_json = json.loads(capsys.readouterr().out)
    assert out_bad_json["ok"] is False
    assert out_bad_json["checks"]["mail_proxy_descriptor"]["error_code"] == "malformed_mail_proxy_descriptor"

    with (
        patch.object(sys, "argv", ["market_digest_cli.py", "self-test", "--mail-proxy-stdin"]),
        patch.object(sys, "stdin", io.StringIO("[1, 2, 3]\n")),
    ):
        with pytest.raises(SystemExit) as exc_bad_txt:
            cli.main()
    assert exc_bad_txt.value.code == 1
    assert "[FAIL] mail_proxy_descriptor: malformed_mail_proxy_descriptor" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# 11. Step 2 Round 6 Regression Tests (Items 2, 3, 4, 5, 7)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_s2_r6_item2_tool_prepare_reuses_batch_after_disconnect_and_saves_finalizes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S2 R6 Item 2:
    1. `market_digest_inputs` tool (`action='prepare'`) checks & binds any reusable same-day
       same-period batch BEFORE requesting a Feishu mail token.
    2. After the owner disconnects Feishu mail, a new automation execution calling `prepare`
       via the tool still binds the reusable batch, reads stored research data, saves draft
       output, reads it back, and finalizes output without calling `build_market_digest_mail_bundle`.
    3. For a period with NO reusable batch yet, `prepare` discovers `mail_fetch_required`,
       requests the Feishu token, and refuses when disconnected.
    """
    from datetime import timezone as _tz

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    owner_id = str(uuid.uuid4())
    exec_1 = str(uuid.uuid4())
    exec_2 = str(uuid.uuid4())
    exec_3_pm = str(uuid.uuid4())
    monkeypatch.setenv("DALTON_MARKET_DIGEST_OWNER_ID", owner_id)
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", "adm-secret-r6")
    monkeypatch.setenv("DALTON_MAIL_INGEST_BACKEND", "feishu_user_only")

    mdi = _load_module("test_mdi_s2_r6_item2", SCRIPTS_DIR / "market_digest_inputs.py")
    mdo = _load_module("test_mdo_s2_r6_item2", SCRIPTS_DIR / "market_digest_outputs.py")
    bridge_mod = _load_module("test_bridge_s2_r6_item2", SCRIPTS_DIR / "researchdata_bridge.py")
    cli = _load_module("test_cli_s2_r6_item2", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fmi = cli.feishu_ingest_helpers()

    hkt = _tz(timedelta(hours=8))
    now_hkt = datetime.now(hkt)
    today_hkt = now_hkt.strftime("%Y-%m-%d")

    vconn = cli.init_feishu_db()
    batch_id = f"{today_hkt}_AM_r6_item2"
    fmi.record_batch_commit(
        vconn,
        batch_id=batch_id,
        ingest_backend="feishu_user_only",
        date_str=today_hkt,
        period="AM",
        commit=True,
    )
    vconn.close()

    state_root = tmp_path / "input_state"
    body_root = tmp_path / "body_state"
    memory_dir = tmp_path / "market_memory"
    skill_dir = tmp_path / "skills" / "market-digest"
    (skill_dir / "scripts").mkdir(parents=True, exist_ok=True)
    (skill_dir / "scripts" / "market_digest_cli.py").write_text("# stub\n", encoding="utf-8")
    tmtb_script = tmp_path / "tmtb_fetch.py"
    tmtb_script.write_text("# stub\n", encoding="utf-8")

    digest_json = cli.DIGEST_OUTPUT_DIR / f"digest_{today_hkt}_AM.json"
    digest_json.write_text(
        json.dumps(
            {
                "ok": True,
                "status": "emails_fetched",
                "date": today_hkt,
                "period": "AM",
                "mail_commit": {"ingest_backend": "feishu_user_only", "batch_id": batch_id},
                "emails": [
                    {
                        "id": "feishu:user:r6-i2-1",
                        "from": "analyst@gs.com",
                        "subject": "GS Reusable Research Note",
                        "body": "REUSABLE_RESEARCH_BODY_R6_ITEM2",
                        "mailbox_key": "user",
                        "source_channel": "feishu_user",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    prep_cfg = mdi.PrepareConfig(
        state_root=state_root,
        skill_dir=skill_dir,
        tmtb_script=tmtb_script,
        python_executable=Path(sys.executable),
        repo_root=REPO_ROOT,
        digest_output_dir=cli.DIGEST_OUTPUT_DIR,
    )
    prep_cfg_path = tmp_path / "prepare_config.json"
    prep_cfg_path.write_text("{}", encoding="utf-8")

    def _seed_runner(
        argv: list[str],
        *,
        env: Mapping[str, str],
        timeout_seconds: float,
        stdout_limit_bytes: int,
        stderr_limit_bytes: int,
        on_spawn: Any = None,
        input_bytes: bytes | None = None,
    ) -> Any:
        _ = (env, timeout_seconds, stdout_limit_bytes, stderr_limit_bytes, on_spawn, input_bytes)
        if any("tmtb" in str(a) for a in argv):
            return mdi.ChildResult(
                returncode=0,
                stdout=json.dumps({"ok": True, "count": 0, "new_count": 0, "docs": [], "pending_snippets": []}),
                stdout_truncated=False,
                stderr_byte_count=0,
                stderr_truncated=False,
                timed_out=False,
                pid=None,
                still_running=False,
            )
        return mdi.ChildResult(
            returncode=0,
            stdout=digest_json.read_text(encoding="utf-8"),
            stdout_truncated=False,
            stderr_byte_count=0,
            stderr_truncated=False,
            timed_out=False,
            pid=None,
            still_running=False,
        )

    # Step A: Exec 1 prepares the AM batch cleanly
    res1 = mdi.prepare_execution_inputs(
        prep_cfg,
        "AM",
        exec_1,
        now=now_hkt,
        runner=_seed_runner,
    )
    assert res1["ok"] is True and res1["usable"] is True

    # Wire real ResearchDataBridge handlers to the tool's `_post_json`
    bridge = object.__new__(bridge_mod.ResearchDataBridge)
    bridge.cfg = SimpleNamespace(
        market_digest_state_root=state_root,
        market_digest_prepare_config=prep_cfg_path,
        backend_internal_url="http://backend.local",
        admin_token="adm-secret-r6",
    )

    def _bridge_call_prepare(
        config: Any,
        period: str,
        execution_id: str,
        *,
        mail_bundle: dict[str, Any] | None = None,
        backend_base_url: str = "",
        admin_token: str = "",
        reuse_only: bool = False,
    ) -> dict[str, Any]:
        return mdi.prepare_execution_inputs(
            config,
            period,
            execution_id,
            now=now_hkt,
            runner=_seed_runner,
            mail_bundle=mail_bundle,
            backend_base_url=backend_base_url,
            admin_token=admin_token,
            reuse_only=reuse_only,
        )

    async def _route_to_bridge(path: str, body: Mapping[str, Any], timeout: float) -> tuple[int, dict[str, Any]]:
        _ = timeout
        with (
            patch.object(
                bridge_mod,
                "_load_market_digest_prepare_config",
                create_autospec(bridge_mod._load_market_digest_prepare_config, return_value=prep_cfg),
            ),
            patch.object(
                bridge_mod,
                "_call_prepare_execution_inputs",
                create_autospec(bridge_mod._call_prepare_execution_inputs, side_effect=_bridge_call_prepare),
            ),
        ):
            if path == md_tools._PREPARE_PATH:
                return await bridge.handle_market_digest_prepare(dict(body))
            if path == md_tools._READ_PATH:
                return await bridge.handle_market_digest_read(dict(body))
        return 404, {"ok": False, "code": "not_found"}

    tools = md_tools.create_market_digest_tools()
    md_tool = tools[0]
    ident_2 = _sample_owner_identity(owner_id, exec_2)
    ident_3 = _sample_owner_identity(owner_id, exec_3_pm)

    # Step B & C: Owner is DISCONNECTED (build_market_digest_mail_bundle raises MailExchangeError).
    # New execution `exec_2` calls tool prepare(AM) -> reuses existing batch WITHOUT calling bundle builder!
    disconnected_bundle_mock = create_autospec(
        md_tools.build_market_digest_mail_bundle,
        side_effect=md_mail.MailExchangeError("feishu_mail_auth_unavailable", "Owner disconnected."),
    )
    with (
        patch.object(md_tools, "extract_automation_turn_identity", create_autospec(md_tools.extract_automation_turn_identity, return_value=ident_2)),
        patch.object(md_tools, "is_internal_or_admin", create_autospec(md_tools.is_internal_or_admin, return_value=True)),
        patch.object(
            md_tools,
            "authorize_market_digest_execution",
            create_autospec(md_tools.authorize_market_digest_execution, return_value={"ok": True}),
        ),
        patch.object(md_tools, "build_market_digest_mail_bundle", disconnected_bundle_mock),
        patch.object(md_tools, "_post_json", create_autospec(md_tools._post_json, side_effect=_route_to_bridge)),
    ):
        prep2_out = json.loads(
            await md_tool.ainvoke({"period": "AM", "action": "prepare"}, config={"configurable": {}})
        )
        assert prep2_out["ok"] is True, prep2_out
        assert prep2_out["usable"] is True
        assert prep2_out["reused"] is True
        assert prep2_out["batch_id"] == f"AM/{today_hkt}"
        assert disconnected_bundle_mock.call_count == 0

        read2_out = json.loads(
            await md_tool.ainvoke({"period": "AM", "action": "read"}, config={"configurable": {}})
        )
        assert read2_out["ok"] is True, read2_out
        assert "REUSABLE_RESEARCH_BODY_R6_ITEM2" in read2_out["text"]

    # Save -> Get -> Finalize using `exec_2` binding succeeds end-to-end!
    out_cfg = mdo.OutputConfig(
        input_state_root=state_root,
        body_state_root=body_root,
        market_memory_dir=memory_dir,
        index_db_path=cli.DB_PATH,
        embedding_model="gemini-embedding-2-preview",
    )
    body_text = (
        f"# \U0001f4ca \u5e02\u573a\u6668\u62a5 \u2014 {today_hkt}\n\n"
        "## \U0001f525 \u6838\u5fc3\u89c2\u70b9\n"
        "- GS Reusable Research Note: HBM4 ramp on schedule.\n\n"
        "## \U0001f4dd \u6765\u6e90\n"
        "- GS Reusable Research Note (analyst@gs.com)\n"
    )
    save_res = mdo.save_output(out_cfg, exec_2, "AM", body_text)
    assert save_res["ok"] is True, save_res
    body_sha = save_res["body_sha256"]
    get_res = mdo.get_output(out_cfg, exec_2, "AM", include_body=True)
    assert get_res["ok"] is True and "HBM4" in get_res["markdown"], get_res

    def _embedder(texts: list[str], _model: str) -> list[list[float]]:
        return [[0.25, 0.5, 0.75] for _ in texts]

    fin_res = mdo.finalize_output(out_cfg, exec_2, "AM", body_sha, embedder=_embedder)
    assert fin_res["ok"] is True and fin_res["code"] == "finalized", fin_res
    assert (memory_dir / f"{today_hkt}.md").is_file()

    # Step D: PM shift has NO reusable batch -> reuse check returns mail_fetch_required ->
    # tool calls build_market_digest_mail_bundle -> disconnected error refuses fetch!
    with (
        patch.object(md_tools, "extract_automation_turn_identity", create_autospec(md_tools.extract_automation_turn_identity, return_value=ident_3)),
        patch.object(md_tools, "is_internal_or_admin", create_autospec(md_tools.is_internal_or_admin, return_value=True)),
        patch.object(
            md_tools,
            "authorize_market_digest_execution",
            create_autospec(md_tools.authorize_market_digest_execution, return_value={"ok": True}),
        ),
        patch.object(md_tools, "build_market_digest_mail_bundle", disconnected_bundle_mock),
        patch.object(md_tools, "_post_json", create_autospec(md_tools._post_json, side_effect=_route_to_bridge)),
    ):
        prep3_out = json.loads(
            await md_tool.ainvoke({"period": "PM", "action": "prepare"}, config={"configurable": {}})
        )
        assert prep3_out["ok"] is False
        assert prep3_out["code"] == "feishu_mail_auth_unavailable"
        assert disconnected_bundle_mock.call_count == 1


def test_s2_r6_item3_committed_prior_snapshot_preserved_across_interrupted_incremental_batch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """S2 R6 Item 3:
    1. New snapshot does NOT overwrite the prior committed snapshot before `email_batch_commits`
       is persisted; interrupting after writing candidate snapshot and before `record_batch_commit`
       leaves the prior committed snapshot intact, and restart rebuilds a snapshot containing
       BOTH prior committed and new emails.
    2. Even if formal JSON WAS replaced on disk before `email_batch_commits` was written
       (simulated crash after JSON replace, before commit record), `_load_committed_prior_snapshot`
       rejects the uncommitted JSON and recovers the prior committed emails from the committed
       backup so restart rebuilds a snapshot containing ALL previously committed + new emails.
    """
    from datetime import timezone as _tz
    import io

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    cli = _load_module("test_cli_s2_r6_item3", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fmi = cli.feishu_ingest_helpers()
    import funda_ai

    today_hkt = datetime.now(_tz(timedelta(hours=8))).strftime("%Y-%m-%d")
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    out_file = cli.DIGEST_OUTPUT_DIR / f"digest_{today_hkt}_AM.json"
    cfg = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": ["gs"]},
        "embedding": {"model": "gemini-embedding-2-preview"},
    }

    eml_1 = _make_eml_bytes(
        sender="analyst@gs.com",
        subject="Batch 1 Committed Note",
        body_text="BATCH_1_COMMITTED_BODY_ALPHA",
        message_id="<r6-i3-1@gs.com>",
    )
    eml_2 = _make_eml_bytes(
        sender="analyst@gs.com",
        subject="Batch 2 Incremental Note",
        body_text="BATCH_2_INCREMENTAL_BODY_BETA",
        message_id="<r6-i3-2@gs.com>",
    )
    eml_3 = _make_eml_bytes(
        sender="analyst@gs.com",
        subject="Batch 3 Incremental Note",
        body_text="BATCH_3_INCREMENTAL_BODY_GAMMA",
        message_id="<r6-i3-3@gs.com>",
    )

    def _make_proxy(items: list[str], raw_map: dict[str, bytes]) -> Any:
        p = create_autospec(fmi.FeishuMailProxyClient, instance=True)
        p.execution_id = str(uuid.uuid4())
        p.ingest_backend = "feishu_user_only"
        p.mode = "user_only"
        p.run_mode = "production"
        p.has_user_mailbox = True
        p.has_public_mailbox = False
        p.check_epoch.return_value = None
        p.list_messages.return_value = {"items": items, "has_more": False, "page_token": ""}
        p.get_message.side_effect = lambda _mb, mid: {
            "message_id": mid,
            "internal_date": str(now_ms),
            "raw": _make_b64url(raw_map[mid]),
            "attachments": [],
        }
        return p

    vec_conn = cli.init_db()
    # Batch 1 commits E1 normally
    with patch.object(
        cli, "embed_texts", create_autospec(cli.embed_texts, side_effect=lambda texts, _c: [[0.1] * funda_ai.DIMS for _ in texts])
    ):
        cli._run_feishu_production_mailboxes(
            proxy=_make_proxy(["m1"], {"m1": eml_1}),
            mailboxes=["user"],
            config=cfg,
            date_str=today_hkt,
            period="AM",
            out_file=out_file,
            prior_emails=[],
            prior_chunks=0,
            vec_conn=vec_conn,
        )
    snap_after_b1 = json.loads(out_file.read_text(encoding="utf-8"))
    assert [e["id"] for e in snap_after_b1["emails"]] == ["feishu:user:m1"]
    b1_id = snap_after_b1["mail_commit"]["batch_id"]
    assert fmi.get_batch_commit(vec_conn, b1_id) is not None

    # Batch 2 (incremental) interrupts AFTER candidate snapshot is written, BEFORE record_batch_commit
    def _crash_before_commit(point: str) -> None:
        if point == "after_candidate_snapshot_before_batch_commit":
            raise RuntimeError("crash after candidate snapshot before commit record")

    prior_e, prior_c, _ = cli._load_committed_prior_snapshot(out_file, vec_conn)
    assert [e["id"] for e in prior_e] == ["feishu:user:m1"]
    with patch.object(
        cli, "embed_texts", create_autospec(cli.embed_texts, side_effect=lambda texts, _c: [[0.1] * funda_ai.DIMS for _ in texts])
    ):
        with pytest.raises(RuntimeError, match="crash after candidate snapshot before commit record"):
            cli._run_feishu_production_mailboxes(
                proxy=_make_proxy(["m2"], {"m2": eml_2}),
                mailboxes=["user"],
                config=cfg,
                date_str=today_hkt,
                period="AM",
                out_file=out_file,
                prior_emails=prior_e,
                prior_chunks=prior_c,
                vec_conn=vec_conn,
                inject_fault_fn=_crash_before_commit,
            )

    # Prior committed formal JSON was NOT overwritten!
    snap_after_crash = json.loads(out_file.read_text(encoding="utf-8"))
    assert snap_after_crash["mail_commit"]["batch_id"] == b1_id
    assert [e["id"] for e in snap_after_crash["emails"]] == ["feishu:user:m1"]

    # Restart via cmd_catchup_feishu -> replays staged m2 AND retains committed m1!
    vec_conn.close()
    proxy_restart_2 = _make_proxy([], {"m2": eml_2})
    proxy_desc_json = json.dumps({
        "uds_socket_path": "/tmp/fake-r6-i3.sock",
        "ingest_backend": "feishu_user_only",
        "mode": "user_only",
        "run_mode": "production",
        "production_source": "feishu_user_only",
        "shadow_source": None,
        "has_user_mailbox": True,
        "has_public_mailbox": False,
    })
    with (
        patch.object(sys, "stdin", io.StringIO(proxy_desc_json + "\n")),
        patch.object(fmi, "FeishuMailProxyClient", create_autospec(fmi.FeishuMailProxyClient, return_value=proxy_restart_2)),
        patch.object(cli, "embed_texts", create_autospec(cli.embed_texts, side_effect=lambda texts, _c: [[0.1] * funda_ai.DIMS for _ in texts])),
        patch.object(cli, "process_image_queue", create_autospec(cli.process_image_queue, return_value={"status": "ok", "indexed": 0})),
    ):
        cli.cmd_catchup_feishu(SimpleNamespace(period="AM", mail_proxy_stdin=True), cfg)
    _ = capsys.readouterr()

    snap_after_b2 = json.loads(out_file.read_text(encoding="utf-8"))
    assert sorted(e["id"] for e in snap_after_b2["emails"]) == ["feishu:user:m1", "feishu:user:m2"]
    b2_id = snap_after_b2["mail_commit"]["batch_id"]
    vec_conn = cli.init_db()
    assert fmi.get_batch_commit(vec_conn, b2_id) is not None

    # Part 2: Simulate "替换 JSON 后、写提交记录前中断":
    # Stage m3 (in_progress) and overwrite formal out_file with uncommitted Batch 3 JSON before commit record!
    with patch.object(
        cli, "embed_texts", create_autospec(cli.embed_texts, side_effect=lambda texts, _c: [[0.1] * funda_ai.DIMS for _ in texts])
    ):
        with pytest.raises(RuntimeError, match="crash after candidate snapshot before commit record"):
            cli._run_feishu_production_mailboxes(
                proxy=_make_proxy(["m3"], {"m3": eml_3}),
                mailboxes=["user"],
                config=cfg,
                date_str=today_hkt,
                period="AM",
                out_file=out_file,
                prior_emails=snap_after_b2["emails"],
                prior_chunks=snap_after_b2["raw_chunks_indexed"],
                vec_conn=vec_conn,
                inject_fault_fn=_crash_before_commit,
            )
    # Force-overwrite formal out_file with an uncommitted JSON (simulating crash after JSON replace, before commit)
    out_file.write_text(
        json.dumps(
            {
                "ok": True,
                "status": "emails_fetched",
                "date": today_hkt,
                "period": "AM",
                "raw_chunks_indexed": 99,
                "mail_commit": {"ingest_backend": "feishu_user_only", "batch_id": "uncommitted_replaced_b3"},
                "emails": [{"id": "feishu:user:ghost-uncommitted", "from": "a@gs.com", "subject": "Ghost", "body": "GHOST"}],
            }
        ),
        encoding="utf-8",
    )
    # `_load_committed_prior_snapshot` MUST reject the uncommitted out_file AND recover committed [m1, m2]!
    rec_emails, _rec_chunks, rec_err = cli._load_committed_prior_snapshot(out_file, vec_conn)
    assert rec_err is None
    assert sorted(e["id"] for e in rec_emails) == ["feishu:user:m1", "feishu:user:m2"]
    vec_conn.close()

    # Restart via cmd_catchup_feishu -> rebuilt snapshot contains ALL THREE (m1, m2, m3) and NO ghost!
    proxy_restart_3 = _make_proxy([], {"m3": eml_3})
    with (
        patch.object(sys, "stdin", io.StringIO(proxy_desc_json + "\n")),
        patch.object(fmi, "FeishuMailProxyClient", create_autospec(fmi.FeishuMailProxyClient, return_value=proxy_restart_3)),
        patch.object(cli, "embed_texts", create_autospec(cli.embed_texts, side_effect=lambda texts, _c: [[0.1] * funda_ai.DIMS for _ in texts])),
        patch.object(cli, "process_image_queue", create_autospec(cli.process_image_queue, return_value={"status": "ok", "indexed": 0})),
    ):
        cli.cmd_catchup_feishu(SimpleNamespace(period="AM", mail_proxy_stdin=True), cfg)
    _ = capsys.readouterr()

    snap_after_b3 = json.loads(out_file.read_text(encoding="utf-8"))
    assert sorted(e["id"] for e in snap_after_b3["emails"]) == [
        "feishu:user:m1",
        "feishu:user:m2",
        "feishu:user:m3",
    ]


def test_s2_r6_item4_sales_domain_whitelist_boundary_matching_and_empty_rejects() -> None:
    """S2 R6 Item 4:
    1. Parses email addresses from `From`, `X-Original-From`, and `Reply-To` and enforces
       exact domain-boundary matching (`@example.com` or subdomain `@sub.example.com`).
    2. Rejects substring matches in domains or display names (`evilgs.com`, `gs.com.evil.org`,
       `"gs.com Desk" <attacker@evil.com>`, `"analyst@gs.com" <attacker@evil.com>`).
    3. Empty whitelist rejects normal sell-side mail while preserving `funda-ai` routing.
    """
    fmi = _load_module("test_fmi_s2_r6_item4", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    domains = ["gs.com", "@morganstanley.com"]

    # Positive matches across all three headers (exact + subdomain + case-insensitive)
    assert fmi.matches_sales_domains({"from": "Analyst <analyst@gs.com>"}, domains) is True
    assert fmi.matches_sales_domains({"from": "DESK@RESEARCH.GS.COM"}, domains) is True
    assert (
        fmi.matches_sales_domains(
            {"from": "fwd@internal.local", "_x_original_from": '"MS Asia" <note@equity.morganstanley.com>'},
            domains,
        )
        is True
    )
    assert (
        fmi.matches_sales_domains(
            {"from": "fwd@internal.local", "_reply_to": "other@noise.org, Sales <sales@gs.com>"},
            domains,
        )
        is True
    )

    # Substring / display-name spoofing MUST be rejected
    assert fmi.matches_sales_domains({"from": "attacker@evilgs.com"}, domains) is False
    assert fmi.matches_sales_domains({"from": "attacker@gs.com.evil.org"}, domains) is False
    assert fmi.matches_sales_domains({"from": '"gs.com Research" <attacker@evil.com>'}, domains) is False
    assert fmi.matches_sales_domains({"from": '"analyst@gs.com" <attacker@evil.com>'}, domains) is False
    assert fmi.matches_sales_domains({"from": "gs.com@evil.com"}, domains) is False
    assert (
        fmi.matches_sales_domains(
            {
                "from": "spam@evil.com",
                "_x_original_from": '"morganstanley.com" <x@notms.com>',
                "_reply_to": "fake@mygs.com",
            },
            domains,
        )
        is False
    )

    # Empty whitelist rejects normal sell-side mail, but preserves `funda-ai` classification
    normal_mail = {"from": "analyst@gs.com", "subject": "GS Semi Note"}
    funda_mail = {"from": "fundaai@substack.com", "subject": "Funda AI Daily"}
    assert fmi.matches_sales_domains(normal_mail, []) is False
    assert fmi.matches_sales_domains(normal_mail, ["", "   "]) is False
    assert (
        fmi.classify_feishu_mail(
            normal_mail,
            mailbox_key="user",
            domains=[],
            is_funda_fn=lambda _m: False,
        )
        is None
    )
    assert (
        fmi.classify_feishu_mail(
            normal_mail,
            mailbox_key="public",
            domains=[],
            is_funda_fn=lambda _m: False,
        )
        is None
    )
    assert (
        fmi.classify_feishu_mail(
            funda_mail,
            mailbox_key="user",
            domains=[],
            is_funda_fn=lambda _m: True,
        )
        == "funda-ai"
    )
    assert (
        fmi.classify_feishu_mail(
            funda_mail,
            mailbox_key="public",
            domains=[],
            is_funda_fn=lambda _m: True,
        )
        == "funda-ai"
    )


def test_s2_r6_item5_cron_occurrence_matching_rejects_manual_backfill_and_resume_uses_server_exec_id(
    tmp_path: Path,
) -> None:
    """S2 R6 Item 5:
    1. Consecutive shadow shift accounting checks each exact cron occurrence timestamp and
       `automation_id`; a manual completed execution on the same day CANNOT backfill a missed
       scheduled cron shift.
    2. Multiple cron fires on the same `(date, period)` are evaluated individually without
       collapsing, and `write_shadow_compare_report` keeps per-execution reports distinct.
    3. Host `_resume` passes the server `automation_execution_id` (NOT the local attempt id)
       to `_start_mail_uds_proxy`.
    """
    from datetime import timezone as _tz

    fmi = _load_module("test_fmi_s2_r6_item5", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    mdi = _load_module("test_mdi_s2_r6_item5", SCRIPTS_DIR / "market_digest_inputs.py")

    am_auto_id = str(uuid.uuid4())
    schedules = [
        {"automation_id": am_auto_id, "period": "AM", "cron_expression": "30 8 * * 1-5", "timezone": "Asia/Shanghai"},
    ]
    as_of_utc = datetime(2026, 11, 27, 4, 0, tzinfo=UTC)  # Fri 12:00 CST

    # Wed (11-25) & Thu (11-26) scheduled runs succeeded; Fri (11-27 08:30) was MISSED,
    # and a MANUAL run succeeded on Fri at 10:15 CST with an all-green shadow report!
    exec_wed = str(uuid.uuid4())
    exec_thu = str(uuid.uuid4())
    exec_fri_manual = str(uuid.uuid4())

    def _green_rep(d: str, p: str, eid: str) -> dict[str, Any]:
        return {
            "schema": 2,
            "rules_version": fmi.SHADOW_COMPARE_RULES_VERSION,
            "date": d,
            "period": p,
            "ingest_backend": "shadow_compare",
            "execution_id": eid,
            "all_green": True,
            "shift_succeeded": True,
            "shadow_scan_complete": True,
            "prod_scan_complete": True,
            "failed_reads": 0,
            "prod_failed_reads": 0,
            "prod_coverage": {"explicit": True, "more_unfetched": False},
            "shadow_coverage": {"explicit": True, "more_unfetched": False},
        }

    def _write_green_with_verdict(root_dir: Path, d: str, p: str, eid: str) -> None:
        rp = fmi.write_shadow_compare_report(root_dir, _green_rep(d, p, eid), shift_succeeded=True)
        fmi.write_shadow_execution_verdict(
            root_dir,
            execution_id=eid,
            verdict="green",
            ok=True,
            all_green=True,
            report_written=True,
            period=p,
            date_str=d,
            ingest_backend="shadow_compare",
            report_sha256=hashlib.sha256(rp.read_bytes()).hexdigest(),
        )

    root_a = tmp_path / "manual_backfill"
    _write_green_with_verdict(root_a, "2026-11-25", "AM", exec_wed)
    _write_green_with_verdict(root_a, "2026-11-26", "AM", exec_thu)
    _write_green_with_verdict(root_a, "2026-11-27", "AM", exec_fri_manual)

    outcomes_with_manual = [
        {
            "execution_id": exec_wed,
            "automation_id": am_auto_id,
            "period": "AM",
            "timezone": "Asia/Shanghai",
            "scheduled_at": datetime(2026, 11, 25, 0, 30, tzinfo=UTC),
            "status": "completed",
        },
        {
            "execution_id": exec_thu,
            "automation_id": am_auto_id,
            "period": "AM",
            "timezone": "Asia/Shanghai",
            "scheduled_at": datetime(2026, 11, 26, 0, 30, tzinfo=UTC),
            "status": "completed",
        },
        # Manual run on Friday at 10:15 CST (02:15 UTC) — NOT the 08:30 CST (00:30 UTC) cron time!
        {
            "execution_id": exec_fri_manual,
            "automation_id": am_auto_id,
            "period": "AM",
            "timezone": "Asia/Shanghai",
            "scheduled_at": datetime(2026, 11, 27, 2, 15, tzinfo=UTC),
            "status": "completed",
        },
    ]

    res_manual = fmi.count_consecutive_green_shadow_shifts(
        root_a,
        required=3,
        schedules=schedules,
        as_of=as_of_utc,
        execution_outcomes=outcomes_with_manual,
        ingest_backend="shadow_compare",
    )
    assert res_manual["consecutive_green"] == 0
    assert res_manual["ready_for_cutover"] is False
    assert res_manual["shifts"][-1]["date"] == "2026-11-27"
    assert res_manual["shifts"][-1]["reasons"] == ["execution_schedule_mismatch"]

    # Part B: Two cron fires on the SAME day (08:00 and 10:00) are NOT collapsed!
    multi_schedules = [
        {"automation_id": am_auto_id, "period": "AM", "cron_expression": "0 8,10 * * 1-5", "timezone": "Asia/Shanghai"},
    ]
    exec_08 = str(uuid.uuid4())
    exec_10 = str(uuid.uuid4())
    root_b = tmp_path / "multi_fire"
    _write_green_with_verdict(root_b, "2026-11-27", "AM", exec_08)
    # Only 08:00 ran; 10:00 was missed -> streak MUST be 0!
    outcomes_only_08 = [
        {
            "execution_id": exec_08,
            "automation_id": am_auto_id,
            "period": "AM",
            "timezone": "Asia/Shanghai",
            "scheduled_at": datetime(2026, 11, 27, 0, 0, tzinfo=UTC),
            "status": "completed",
        }
    ]
    res_missed_10 = fmi.count_consecutive_green_shadow_shifts(
        root_b,
        required=2,
        schedules=multi_schedules,
        as_of=datetime(2026, 11, 27, 3, 0, tzinfo=UTC),  # 11:00 CST
        execution_outcomes=outcomes_only_08,
        ingest_backend="shadow_compare",
    )
    assert res_missed_10["consecutive_green"] == 0
    assert len([s for s in res_missed_10["shifts"] if s["date"] == "2026-11-27"]) == 2

    # When 10:00 also completes with its own execution_id, BOTH distinct reports exist and count -> streak == 2!
    _write_green_with_verdict(root_b, "2026-11-27", "AM", exec_10)
    outcomes_both = [
        *outcomes_only_08,
        {
            "execution_id": exec_10,
            "automation_id": am_auto_id,
            "period": "AM",
            "timezone": "Asia/Shanghai",
            "scheduled_at": datetime(2026, 11, 27, 2, 0, tzinfo=UTC),
            "status": "completed",
        },
    ]
    res_both = fmi.count_consecutive_green_shadow_shifts(
        root_b,
        required=2,
        schedules=multi_schedules,
        as_of=datetime(2026, 11, 27, 3, 0, tzinfo=UTC),
        execution_outcomes=outcomes_both,
        ingest_backend="shadow_compare",
    )
    assert res_both["consecutive_green"] == 2
    assert res_both["ready_for_cutover"] is True

    # Part C: Host `_resume` passes server `automation_execution_id` (not local attempt id) to UDS proxy!
    hkt = _tz(timedelta(hours=8))
    now_hkt = datetime(2026, 11, 27, 9, 0, tzinfo=hkt)
    state_root = tmp_path / "resume_state"
    skill_dir = tmp_path / "skills" / "market-digest"
    (skill_dir / "scripts").mkdir(parents=True, exist_ok=True)
    (skill_dir / "scripts" / "market_digest_cli.py").write_text("# stub\n", encoding="utf-8")
    tmtb_stub = tmp_path / "tmtb_resume.py"
    tmtb_stub.write_text("# stub\n", encoding="utf-8")
    out_dir = tmp_path / "digest_out"
    out_dir.mkdir(parents=True, exist_ok=True)
    prep_cfg = mdi.PrepareConfig(
        state_root=state_root,
        skill_dir=skill_dir,
        tmtb_script=tmtb_stub,
        python_executable=Path(sys.executable),
        repo_root=REPO_ROOT,
        digest_output_dir=out_dir,
    )
    server_exec_id = str(uuid.uuid4())
    captured_proxy_exec_ids: list[str] = []

    def _fake_start_proxy(
        mail_bundle: Mapping[str, Any],
        *,
        execution_id: str = "",
        backend_base_url: str = "",
        admin_token: str = "",
    ) -> tuple[Any, bytes]:
        _ = (mail_bundle, backend_base_url, admin_token)
        captured_proxy_exec_ids.append(execution_id)
        fake_p = SimpleNamespace(is_revoked=False, stop=lambda: None)
        return fake_p, b'{"uds_socket_path":"/tmp/fake.sock"}\n'

    def _interrupted_runner(
        argv: list[str],
        *,
        env: Mapping[str, str],
        timeout_seconds: float,
        stdout_limit_bytes: int,
        stderr_limit_bytes: int,
        on_spawn: Any = None,
        input_bytes: bytes | None = None,
    ) -> Any:
        _ = (argv, env, timeout_seconds, stdout_limit_bytes, stderr_limit_bytes, on_spawn, input_bytes)
        return mdi.ChildResult(
            returncode=1,
            stdout="",
            stdout_truncated=False,
            stderr_byte_count=0,
            stderr_truncated=False,
            timed_out=False,
            pid=None,
            still_running=False,
        )

    bundle = {
        "mode": "user_only",
        "run_mode": "production",
        "production_source": "feishu_user_only",
        "shadow_source": None,
        "ingest_backend": "feishu_user_only",
        "mail_exchange_handle": "h",
        "user_mailbox": {"access_token": "tok", "expires_at": 9999999999, "mailbox_id": "me", "auth_epoch": 1, "token_generation": 1, "provider_account_id": "ou_1"},
        "public_mailbox": None,
    }
    with patch.object(mdi, "_start_mail_uds_proxy", create_autospec(mdi._start_mail_uds_proxy, side_effect=_fake_start_proxy)):
        # Call 1 (_begin) fails mid-digest -> leaves incomplete Feishu attempt bound to server_exec_id
        mdi.prepare_execution_inputs(prep_cfg, "AM", server_exec_id, now=now_hkt, runner=_interrupted_runner, mail_bundle=bundle)
        # Call 2 (_resume) re-invokes child -> MUST pass `server_exec_id` (UUID), NOT local 32-hex attempt id!
        mdi.prepare_execution_inputs(prep_cfg, "AM", server_exec_id, now=now_hkt, runner=_interrupted_runner, mail_bundle=bundle)
    assert captured_proxy_exec_ids == [server_exec_id, server_exec_id]


def test_s2_r6_item7_self_test_invalid_utf8_and_null_sections_unified_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """S2 R6 Item 7: `self-test` with invalid UTF-8 bytes in `config.json` OR valid JSON with
    `sections: null` both go through the unified fixed error output and exit code 1 (both JSON
    and text modes; zero uncaught `UnicodeDecodeError` or `TypeError`)."""
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    monkeypatch.setenv("DALTON_MAIL_INGEST_BACKEND", "legacy_gws")
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    cli = _load_module("test_cli_s2_r6_item7", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.CONFIG_PATH = tmp_path / "config.json"
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)

    # Case 1: Invalid UTF-8 bytes in config.json (JSON & text)
    cli.CONFIG_PATH.write_bytes(b"\xff\xfe\x80\x81not-valid-utf8")
    with patch.object(sys, "argv", ["market_digest_cli.py", "--json", "self-test"]):
        with pytest.raises(SystemExit) as exc_utf8_json:
            cli.main()
    assert exc_utf8_json.value.code == 1
    out_utf8_json = json.loads(capsys.readouterr().out)
    assert out_utf8_json["ok"] is False
    assert out_utf8_json["checks"]["config"]["ok"] is False
    assert out_utf8_json["checks"]["config"]["error_code"] == "config_invalid_utf8"

    with patch.object(sys, "argv", ["market_digest_cli.py", "self-test"]):
        with pytest.raises(SystemExit) as exc_utf8_txt:
            cli.main()
    assert exc_utf8_txt.value.code == 1
    assert "[FAIL] config: config_invalid_utf8" in capsys.readouterr().out

    # Case 2: Valid JSON with `"sections": null` (JSON & text)
    cli.CONFIG_PATH.write_text(
        json.dumps(
            {
                "email_sources": {"domains": ["gs.com"], "priority_senders": ["gs"]},
                "embedding": {"model": "gemini-embedding-2-preview"},
                "sections": None,
            }
        ),
        encoding="utf-8",
    )
    with patch.object(sys, "argv", ["market_digest_cli.py", "--json", "self-test"]):
        with pytest.raises(SystemExit) as exc_null_json:
            cli.main()
    assert exc_null_json.value.code == 1
    out_null_json = json.loads(capsys.readouterr().out)
    assert out_null_json["ok"] is False
    assert out_null_json["checks"]["config"]["ok"] is False
    assert out_null_json["checks"]["config"]["error_code"] == "config_invalid_schema"

    with patch.object(sys, "argv", ["market_digest_cli.py", "self-test"]):
        with pytest.raises(SystemExit) as exc_null_txt:
            cli.main()
    assert exc_null_txt.value.code == 1
    assert "[FAIL] config: config_invalid_schema" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_cutover_item1_reuse_only_reuses_persisted_mail_missing_tmtb_after_owner_disconnect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cutover Item 1 (`market_digest_inputs.py:3338`):
    1. A persisted mail batch that only lacks TMTB (`phase == 'digest_finished'` or
       `phase == 'tmtb_claimed'`) is NOT misclassified as `mail_fetch_required` under `reuse_only=True`.
    2. After the owner disconnects Feishu mail, `prepare` (both bound retry and new execution via
       `market_digest_inputs` tool) is NOT blocked by token acquisition failure: it reuses the
       persisted mail batch, marks missing TMTB as degraded/missing, and serves stored mail on read.
    3. A genuinely unpersisted Feishu `digest_claimed` batch still returns `mail_fetch_required`.
    """
    from datetime import timezone as _tz

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    owner_id = str(uuid.uuid4())
    exec_bound_am = str(uuid.uuid4())
    exec_new_am = str(uuid.uuid4())
    exec_bound_pm = str(uuid.uuid4())
    exec_unpersisted = str(uuid.uuid4())
    monkeypatch.setenv("DALTON_MARKET_DIGEST_OWNER_ID", owner_id)
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", "adm-secret-cutover-i1")
    monkeypatch.setenv("DALTON_MAIL_INGEST_BACKEND", "feishu_user_only")

    mdi = _load_module("test_mdi_cutover_i1", SCRIPTS_DIR / "market_digest_inputs.py")
    bridge_mod = _load_module("test_bridge_cutover_i1", SCRIPTS_DIR / "researchdata_bridge.py")
    cli = _load_module("test_cli_cutover_i1", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fmi = cli.feishu_ingest_helpers()

    hkt = _tz(timedelta(hours=8))
    now_hkt = datetime.now(hkt)
    today_hkt = now_hkt.strftime("%Y-%m-%d")

    vconn = cli.init_feishu_db()
    am_batch_id = f"{today_hkt}_AM_cutover_i1"
    pm_batch_id = f"{today_hkt}_PM_cutover_i1"
    fmi.record_batch_commit(
        vconn,
        batch_id=am_batch_id,
        ingest_backend="feishu_user_only",
        date_str=today_hkt,
        period="AM",
        commit=True,
    )
    fmi.record_batch_commit(
        vconn,
        batch_id=pm_batch_id,
        ingest_backend="feishu_user_only",
        date_str=today_hkt,
        period="PM",
        commit=True,
    )
    vconn.close()

    state_root = tmp_path / "input_state"
    skill_dir = tmp_path / "skills" / "market-digest"
    (skill_dir / "scripts").mkdir(parents=True, exist_ok=True)
    (skill_dir / "scripts" / "market_digest_cli.py").write_text("# stub\n", encoding="utf-8")
    tmtb_script = tmp_path / "tmtb_fetch.py"
    tmtb_script.write_text("# stub\n", encoding="utf-8")

    am_digest_json = cli.DIGEST_OUTPUT_DIR / f"digest_{today_hkt}_AM.json"
    am_digest_json.write_text(
        json.dumps(
            {
                "ok": True,
                "status": "emails_fetched",
                "date": today_hkt,
                "period": "AM",
                "mail_commit": {"ingest_backend": "feishu_user_only", "batch_id": am_batch_id},
                "emails": [
                    {
                        "id": "feishu:user:cutover-i1-am",
                        "from": "analyst@gs.com",
                        "subject": "AM Persisted Mail Waiting Only On TMTB",
                        "body": "PERSISTED_AM_MAIL_BODY_NO_TMTB",
                        "mailbox_key": "user",
                        "source_channel": "feishu_user",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    pm_digest_json = cli.DIGEST_OUTPUT_DIR / f"digest_{today_hkt}_PM.json"
    pm_digest_json.write_text(
        json.dumps(
            {
                "ok": True,
                "status": "emails_fetched",
                "date": today_hkt,
                "period": "PM",
                "mail_commit": {"ingest_backend": "feishu_user_only", "batch_id": pm_batch_id},
                "emails": [
                    {
                        "id": "feishu:user:cutover-i1-pm",
                        "from": "analyst@ms.com",
                        "subject": "PM Persisted Mail After TMTB Claim Crash",
                        "body": "PERSISTED_PM_MAIL_BODY_TMTB_CLAIMED",
                        "mailbox_key": "user",
                        "source_channel": "feishu_user",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    prep_cfg = mdi.PrepareConfig(
        state_root=state_root,
        skill_dir=skill_dir,
        tmtb_script=tmtb_script,
        python_executable=Path(sys.executable),
        repo_root=REPO_ROOT,
        digest_output_dir=cli.DIGEST_OUTPUT_DIR,
    )
    prep_cfg_path = tmp_path / "prepare_config.json"
    prep_cfg_path.write_text("{}", encoding="utf-8")

    # Seed Case A (AM): persisted mail in `phase="digest_finished"` (TMTB not claimed yet)
    am_attempt = mdi._new_attempt(prep_cfg, "AM", today_hkt, now_hkt)
    am_attempt["mail_production_source"] = "feishu_user_only"
    mdi._attach_state(am_attempt, state_root)
    am_doc = json.loads(am_digest_json.read_text(encoding="utf-8"))
    mdi._accept_mail_metadata(
        am_attempt,
        outcome="emails_fetched",
        authoritative_date=today_hkt,
        emails=am_doc["emails"],
        funda_ingestion=None,
        image_ingestion=None,
    )
    assert am_attempt["phase"] == "digest_finished"
    mdi._persist(state_root, am_attempt)
    mdi._bind_attempt(state_root, exec_bound_am, "AM", am_attempt)

    # Seed Case B (PM): persisted mail in `phase="tmtb_claimed"` (TMTB claimed & exited with no output)
    pm_attempt = mdi._new_attempt(prep_cfg, "PM", today_hkt, now_hkt)
    pm_attempt["mail_production_source"] = "feishu_user_only"
    mdi._attach_state(pm_attempt, state_root)
    pm_doc = json.loads(pm_digest_json.read_text(encoding="utf-8"))
    mdi._accept_mail_metadata(
        pm_attempt,
        outcome="emails_fetched",
        authoritative_date=today_hkt,
        emails=pm_doc["emails"],
        funda_ingestion=None,
        image_ingestion=None,
    )
    pm_attempt["phase"] = "tmtb_claimed"
    pm_attempt["tmtb"]["claimed"] = True
    pm_attempt["tmtb"]["still_running"] = False
    mdi._persist(state_root, pm_attempt)
    mdi._bind_attempt(state_root, exec_bound_pm, "PM", pm_attempt)

    tmtb_calls: list[list[str]] = []

    def _tmtb_unavailable_runner(
        argv: list[str],
        *,
        env: Mapping[str, str],
        timeout_seconds: float,
        stdout_limit_bytes: int,
        stderr_limit_bytes: int,
        on_spawn: Any = None,
        input_bytes: bytes | None = None,
    ) -> Any:
        _ = (env, timeout_seconds, stdout_limit_bytes, stderr_limit_bytes, on_spawn, input_bytes)
        if any("tmtb" in str(a) for a in argv):
            tmtb_calls.append(list(argv))
            return mdi.ChildResult(
                returncode=1,
                stdout=json.dumps({"ok": False, "status": "alphaengine_unavailable"}),
                stdout_truncated=False,
                stderr_byte_count=0,
                stderr_truncated=False,
                timed_out=False,
                pid=None,
                still_running=False,
            )
        raise AssertionError(f"Digest CLI must NOT be re-invoked for persisted mail: {argv}")

    # Wire real ResearchDataBridge handlers to the tool's `_post_json`
    bridge = object.__new__(bridge_mod.ResearchDataBridge)
    bridge.cfg = SimpleNamespace(
        market_digest_state_root=state_root,
        market_digest_prepare_config=prep_cfg_path,
        backend_internal_url="http://backend.local",
        admin_token="adm-secret-cutover-i1",
    )

    def _bridge_call_prepare(
        config: Any,
        period: str,
        execution_id: str,
        *,
        mail_bundle: dict[str, Any] | None = None,
        backend_base_url: str = "",
        admin_token: str = "",
        reuse_only: bool = False,
    ) -> dict[str, Any]:
        return mdi.prepare_execution_inputs(
            config,
            period,
            execution_id,
            now=now_hkt,
            runner=_tmtb_unavailable_runner,
            mail_bundle=mail_bundle,
            backend_base_url=backend_base_url,
            admin_token=admin_token,
            reuse_only=reuse_only,
        )

    async def _route_to_bridge(path: str, body: Mapping[str, Any], timeout: float) -> tuple[int, dict[str, Any]]:
        _ = timeout
        with (
            patch.object(
                bridge_mod,
                "_load_market_digest_prepare_config",
                create_autospec(bridge_mod._load_market_digest_prepare_config, return_value=prep_cfg),
            ),
            patch.object(
                bridge_mod,
                "_call_prepare_execution_inputs",
                create_autospec(bridge_mod._call_prepare_execution_inputs, side_effect=_bridge_call_prepare),
            ),
        ):
            if path == md_tools._PREPARE_PATH:
                return await bridge.handle_market_digest_prepare(dict(body))
            if path == md_tools._READ_PATH:
                return await bridge.handle_market_digest_read(dict(body))
        return 404, {"ok": False, "code": "not_found"}

    tools = md_tools.create_market_digest_tools()
    md_tool = tools[0]

    # Owner is DISCONNECTED: any call to build_market_digest_mail_bundle raises MailExchangeError!
    disconnected_bundle_mock = create_autospec(
        md_tools.build_market_digest_mail_bundle,
        side_effect=md_mail.MailExchangeError("feishu_mail_auth_unavailable", "Owner disconnected."),
    )

    # Case A1: Bound execution (`exec_bound_am`) with `phase='digest_finished'` calls tool prepare(AM)
    # -> MUST NOT request token, finishes with missing TMTB marked degraded, and serves persisted mail!
    with (
        patch.object(
            md_tools,
            "extract_automation_turn_identity",
            create_autospec(md_tools.extract_automation_turn_identity, return_value=_sample_owner_identity(owner_id, exec_bound_am)),
        ),
        patch.object(md_tools, "is_internal_or_admin", create_autospec(md_tools.is_internal_or_admin, return_value=True)),
        patch.object(
            md_tools,
            "authorize_market_digest_execution",
            create_autospec(md_tools.authorize_market_digest_execution, return_value={"ok": True}),
        ),
        patch.object(md_tools, "build_market_digest_mail_bundle", disconnected_bundle_mock),
        patch.object(md_tools, "_post_json", create_autospec(md_tools._post_json, side_effect=_route_to_bridge)),
    ):
        prep_am = json.loads(
            await md_tool.ainvoke({"period": "AM", "action": "prepare"}, config={"configurable": {}})
        )
        assert prep_am["ok"] is True, prep_am
        assert prep_am["usable"] is True
        assert prep_am["preparation_status"] == "ready_degraded"
        assert prep_am["digest_invoked"] is False
        assert prep_am["emails_count"] == 1
        assert prep_am["tmtb"]["degraded"] is True
        assert prep_am["tmtb"]["status"] == "alphaengine_unavailable"
        assert disconnected_bundle_mock.call_count == 0
        assert len(tmtb_calls) == 1

        read_am = json.loads(
            await md_tool.ainvoke({"period": "AM", "action": "read"}, config={"configurable": {}})
        )
        assert read_am["ok"] is True, read_am
        assert "PERSISTED_AM_MAIL_BODY_NO_TMTB" in read_am["text"]

    # Case B: Unbound NEW execution (`exec_new_am`) hitting `existing` in `phase='tmtb_claimed'` (PM)
    # -> MUST bind & reuse persisted PM mail, mark TMTB missing (`unresolved_no_output`), zero token calls!
    with (
        patch.object(
            md_tools,
            "extract_automation_turn_identity",
            create_autospec(md_tools.extract_automation_turn_identity, return_value=_sample_owner_identity(owner_id, exec_new_am)),
        ),
        patch.object(md_tools, "is_internal_or_admin", create_autospec(md_tools.is_internal_or_admin, return_value=True)),
        patch.object(
            md_tools,
            "authorize_market_digest_execution",
            create_autospec(md_tools.authorize_market_digest_execution, return_value={"ok": True}),
        ),
        patch.object(md_tools, "build_market_digest_mail_bundle", disconnected_bundle_mock),
        patch.object(md_tools, "_post_json", create_autospec(md_tools._post_json, side_effect=_route_to_bridge)),
    ):
        prep_pm = json.loads(
            await md_tool.ainvoke({"period": "PM", "action": "prepare"}, config={"configurable": {}})
        )
        assert prep_pm["ok"] is True, prep_pm
        assert prep_pm["usable"] is True
        assert prep_pm["preparation_status"] == "ready_degraded"
        assert prep_pm["digest_invoked"] is False
        assert prep_pm["tmtb_invoked"] is False
        assert prep_pm["emails_count"] == 1
        assert prep_pm["tmtb"]["degraded"] is True
        assert prep_pm["tmtb"]["status"] == "unresolved_no_output"
        assert disconnected_bundle_mock.call_count == 0

        read_pm = json.loads(
            await md_tool.ainvoke({"period": "PM", "action": "read"}, config={"configurable": {}})
        )
        assert read_pm["ok"] is True, read_pm
        assert "PERSISTED_PM_MAIL_BODY_TMTB_CLAIMED" in read_pm["text"]

    # Case C: Genuinely unpersisted Feishu `digest_claimed` batch STILL returns `mail_fetch_required`
    state_root_c = tmp_path / "input_state_unpersisted"
    out_dir_c = tmp_path / "digest_out_empty"
    out_dir_c.mkdir(parents=True, exist_ok=True)
    cfg_c = mdi.PrepareConfig(
        state_root=state_root_c,
        skill_dir=skill_dir,
        tmtb_script=tmtb_script,
        python_executable=Path(sys.executable),
        repo_root=REPO_ROOT,
        digest_output_dir=out_dir_c,
    )
    unp_attempt = mdi._new_attempt(cfg_c, "AM", today_hkt, now_hkt)
    unp_attempt["mail_production_source"] = "feishu_user_only"
    mdi._attach_state(unp_attempt, state_root_c)
    mdi._persist(state_root_c, unp_attempt)
    mdi._bind_attempt(state_root_c, exec_unpersisted, "AM", unp_attempt)

    res_unp = mdi.prepare_execution_inputs(
        cfg_c,
        "AM",
        exec_unpersisted,
        now=now_hkt,
        runner=_tmtb_unavailable_runner,
        reuse_only=True,
    )
    assert res_unp["ok"] is False
    assert res_unp["preparation_status"] == "mail_fetch_required"


def test_cutover_item2_legacy_gws_plus_feishu_public_atomic_tx_and_recover_before_replace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Cutover Item 2 (`market_digest_cli.py:2213`):
    In `legacy_gws_plus_feishu_public` mode:
    1. Interrupting BEFORE the single transaction commits rolls back both Gmail dedupe rows and
       the batch commit record and removes the uncommitted candidate snapshot.
    2. Interrupting AFTER the single transaction commits (Gmail dedupe + `email_batch_commits`)
       and BEFORE replacing the formal snapshot preserves the committed candidate snapshot on disk.
    3. Rerunning recovers and promotes the committed candidate snapshot BEFORE loading prior state,
       so ZERO Gmail or Feishu public emails are lost even when `_filter_gmail_dedupe` filters the
       already-deduped Gmail emails on rerun.
    """
    from datetime import timezone as _tz
    import hashlib
    import io

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    monkeypatch.setenv("DALTON_MAIL_INGEST_BACKEND", "legacy_gws_plus_feishu_public")
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    cli = _load_module("test_cli_cutover_i2", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.CONFIG_PATH = tmp_path / "config.json"
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fmi = cli.feishu_ingest_helpers()
    import funda_ai

    today_hkt = datetime.now(_tz(timedelta(hours=8))).strftime("%Y-%m-%d")
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    out_file = cli.DIGEST_OUTPUT_DIR / f"digest_{today_hkt}_AM.json"
    cfg = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": ["gs"]},
        "gmail": {"label_id": "Label_Read"},
        "embedding": {"model": "gemini-embedding-2-preview"},
    }
    cli.CONFIG_PATH.write_text(json.dumps(cfg), encoding="utf-8")

    # Seed a committed prior snapshot containing g0
    vec_conn = cli.init_db()
    fmi.ensure_batch_commit_table(vec_conn)
    fmi.ensure_dedupe_table(vec_conn)
    fmi.record_batch_commit(
        vec_conn,
        batch_id=f"{today_hkt}_AM_prior_g0",
        ingest_backend="legacy_gws_plus_feishu_public",
        date_str=today_hkt,
        period="AM",
        commit=True,
    )
    prior_doc = {
        "ok": True,
        "status": "emails_fetched",
        "date": today_hkt,
        "period": "AM",
        "count": 1,
        "raw_chunks_indexed": 1,
        "mail_commit": {
            "ingest_backend": "legacy_gws_plus_feishu_public",
            "mode": "public_only",
            "run_mode": "production",
            "batch_id": f"{today_hkt}_AM_prior_g0",
        },
        "emails": [
            {
                "id": "gmail-g0",
                "from": "analyst@gs.com",
                "subject": "Prior Gmail G0",
                "date": today_hkt,
                "is_priority": True,
                "body_length": 16,
                "source": "sales-notes",
                "body": "PRIOR_G0_CONTENT",
            }
        ],
    }
    out_file.write_text(json.dumps(prior_doc), encoding="utf-8")
    vec_conn.close()

    gmail_g1 = {
        "id": "gmail-g1",
        "from": "analyst@gs.com",
        "subject": "New Gmail G1 Note",
        "date": today_hkt,
        "body": "GMAIL_G1_BODY_MUST_NOT_BE_LOST",
        "rfc_message_id": "<gmail-g1@gs.com>",
        "body_sha256": hashlib.sha256(b"GMAIL_G1_BODY_MUST_NOT_BE_LOST").hexdigest(),
        "dedupe_key": "rfc:gmail-g1@gs.com",
        "source": "sales-notes",
    }
    pub_eml = _make_eml_bytes(
        sender="analyst@gs.com",
        subject="Feishu Public Note P1",
        body_text="FEISHU_PUBLIC_P1_BODY",
        message_id="<pub-p1@gs.com>",
    )

    def _make_proxy(pub_items: list[str]) -> Any:
        p = create_autospec(fmi.FeishuMailProxyClient, instance=True)
        p.execution_id = str(uuid.uuid4())
        p.ingest_backend = "legacy_gws_plus_feishu_public"
        p.production_source = "legacy_gws_plus_feishu_public"
        p.shadow_source = None
        p.mode = "public_only"
        p.run_mode = "production"
        p.has_user_mailbox = False
        p.has_public_mailbox = True
        p.check_epoch.return_value = None
        p.list_messages.return_value = {"items": pub_items, "has_more": False, "page_token": ""}
        p.get_message.side_effect = lambda _mb, mid: {
            "message_id": mid,
            "internal_date": str(now_ms),
            "raw": _make_b64url(pub_eml),
            "attachments": [],
        }
        return p

    labelled_ids: list[str] = []
    descriptor = json.dumps({"uds_socket_path": "/tmp/fake.sock", "ingest_backend": "legacy_gws_plus_feishu_public"}) + "\n"

    def _run_cmd_digest(fault_point: str | None, pub_items: list[str]) -> None:
        def _fault(pt: str) -> None:
            if fault_point and pt == fault_point:
                raise RuntimeError(f"injected fault: {pt}")

        args = SimpleNamespace(
            period="AM",
            mail_proxy_stdin=True,
        )
        with (
            patch.object(sys, "stdin", io.StringIO(descriptor)),
            patch.object(
                fmi,
                "FeishuMailProxyClient",
                create_autospec(fmi.FeishuMailProxyClient, return_value=_make_proxy(pub_items)),
            ),
            patch.object(cli, "fetch_new_emails", create_autospec(cli.fetch_new_emails, return_value=[dict(gmail_g1)])),
            patch.object(
                cli,
                "label_emails",
                create_autospec(cli.label_emails, side_effect=lambda ids, _lbl: labelled_ids.extend(ids)),
            ),
            patch.object(cli, "ingest_funda_emails", create_autospec(cli.ingest_funda_emails, return_value={"received": 0, "status": "ok"})),
            patch.object(cli, "process_image_queue", create_autospec(cli.process_image_queue, return_value={"status": "ok"})),
            patch.object(cli, "queue_email_images", create_autospec(cli.queue_email_images, return_value=None)),
            patch.object(cli, "queue_feishu_sales_images", create_autospec(cli.queue_feishu_sales_images, return_value=None)),
            patch.object(
                cli,
                "embed_texts",
                create_autospec(cli.embed_texts, side_effect=lambda texts, _c: [[0.1] * funda_ai.DIMS for _ in texts]),
            ),
        ):
            cli.cmd_digest(args, dict(cfg), inject_fault_fn=_fault)

    # Phase 1: Interrupt BEFORE the atomic DB commit -> dedupe & batch commit BOTH rolled back!
    with pytest.raises(RuntimeError, match="after_candidate_snapshot_before_batch_commit"):
        _run_cmd_digest("after_candidate_snapshot_before_batch_commit", [])
    vcheck = cli.init_db()
    assert fmi.lookup_ingested_dedupe(vcheck, rfc_message_id=gmail_g1["rfc_message_id"], body_sha256=gmail_g1["body_sha256"]) is None
    assert len(vcheck.execute("SELECT batch_id FROM email_batch_commits").fetchall()) == 1
    vcheck.close()
    assert list(out_file.parent.glob(f".{out_file.name}.candidate.*.tmp")) == []

    # Phase 2: Interrupt AFTER single DB tx commit (Gmail dedupe + batch commit) and BEFORE formal snapshot replace!
    with pytest.raises(RuntimeError, match="after_batch_commit_before_snapshot_replace"):
        _run_cmd_digest("after_batch_commit_before_snapshot_replace", ["pub-m1"])

    # Verify post-crash state:
    # - Gmail dedupe AND batch commit are BOTH committed together in SQLite
    # - Formal out_file is still prior [gmail-g0]
    # - Committed candidate snapshot is PRESERVED on disk (NOT deleted!)
    vcheck2 = cli.init_db()
    assert fmi.lookup_ingested_dedupe(vcheck2, rfc_message_id=gmail_g1["rfc_message_id"], body_sha256=gmail_g1["body_sha256"]) is not None
    assert len(vcheck2.execute("SELECT batch_id FROM email_batch_commits").fetchall()) == 2
    vcheck2.close()
    assert [e["id"] for e in json.loads(out_file.read_text(encoding="utf-8"))["emails"]] == ["gmail-g0"]
    preserved_cands = list(out_file.parent.glob(f".{out_file.name}.candidate.*.tmp"))
    assert len(preserved_cands) == 1
    assert labelled_ids == []

    # Phase 3: Rerun `cmd_digest` with NO fault!
    # Gmail still returns gmail_g1 (filtered out by dedupe -> relabelled), yet rerun MUST recover
    # the preserved committed candidate snapshot FIRST so formal out_file has ALL [gmail-g0, feishu:public:pub-m1, gmail-g1]!
    capsys.readouterr()
    _run_cmd_digest(None, ["pub-m1"])
    final_snap = json.loads(out_file.read_text(encoding="utf-8"))
    final_ids = {e["id"] for e in final_snap["emails"]}
    assert final_ids == {"gmail-g0", "gmail-g1", "feishu:public:pub-m1"}
    assert "gmail-g1" in labelled_ids
    assert list(out_file.parent.glob(f".{out_file.name}.candidate.*.tmp")) == []


def test_cutover_item3_in_progress_replay_reclassifies_sales_notes_with_current_whitelist(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cutover Item 3 (`market_digest_cli.py:1470`):
    When replaying `in_progress` rows from `feishu_prod_ledger.sqlite`, ALWAYS re-evaluate
    classification against the CURRENT whitelist (never reuse stale `rec['source_type']` or
    fallback to `'sales-notes'`). Removed/spoofed domains are dropped, staged files cleaned, and
    ledger rows marked ignored; empty whitelist rejects sales-notes while preserving `funda-ai`.
    """
    from datetime import timezone as _tz

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    cli = _load_module("test_cli_cutover_i3", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fmi = cli.feishu_ingest_helpers()
    import funda_ai

    today_hkt = datetime.now(_tz(timedelta(hours=8))).strftime("%Y-%m-%d")
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    out_file = cli.DIGEST_OUTPUT_DIR / f"digest_{today_hkt}_AM.json"

    # Build 3 raw messages previously staged under an older/looser whitelist with source_type='sales-notes'
    raw_removed = _make_eml_bytes(
        sender="analyst@old-broker.com",
        subject="Old Broker Note",
        body_text="OLD_BROKER_BODY_MUST_BE_REJECTED",
        message_id="<c3-removed@old-broker.com>",
    )
    raw_spoofed = _make_eml_bytes(
        sender='"GS Research gs.com" <spam@evil.net>',
        subject="Spoofed Display Name Note",
        body_text="SPOOFED_BODY_MUST_BE_REJECTED",
        message_id="<c3-spoofed@evil.net>",
    )
    raw_allowed = _make_eml_bytes(
        sender="analyst@gs.com",
        subject="Allowed GS Note",
        body_text="ALLOWED_GS_BODY_MUST_PASS",
        message_id="<c3-allowed@gs.com>",
    )

    ledger = fmi.FeishuLedger(fmi.prod_ledger_path(tmp_path))
    staged_paths: dict[str, str] = {}
    for mid, raw_eml in (
        ("m-removed", raw_removed),
        ("m-spoofed", raw_spoofed),
        ("m-allowed", raw_allowed),
    ):
        parsed = fmi.parse_feishu_raw_message(
            {"message_id": mid, "internal_date": str(now_ms), "raw": _make_b64url(raw_eml), "attachments": []},
            mailbox_key="user",
            feishu_message_id=mid,
            mime_payload_fn=funda_ai.mime_payload,
        )
        sp = fmi.write_staged_payload(tmp_path, "user", mid, parsed)
        staged_paths[mid] = sp
        # Seed pre-existing staged artifact to ensure rejected rows also clean staged artifacts
        fmi.write_staged_artifact(tmp_path, "user", mid, "snapshot_entry", {"summary": {"id": parsed["id"]}})
        ledger.upsert_message(
            mailbox_key="user",
            feishu_message_id=mid,
            source_type="sales-notes",  # stale ledger classification!
            dedupe_key=parsed["dedupe_key"],
            rfc_message_id=parsed["rfc_message_id"],
            internal_date_ms=parsed["internal_date_ms"],
            body_sha256=parsed["body_sha256"],
            stage_mask=fmi.STAGE_DIGEST_SNAPSHOT,
            staged_payload_path=sp,
            status="in_progress",
            batch_id="old-batch",
        )

    proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy.execution_id = str(uuid.uuid4())
    proxy.ingest_backend = "feishu_user_only"
    proxy.mode = "user_only"
    proxy.run_mode = "production"
    proxy.has_user_mailbox = True
    proxy.has_public_mailbox = False
    proxy.check_epoch.return_value = None
    proxy.list_messages.return_value = {"items": [], "has_more": False, "page_token": ""}

    # Current whitelist ONLY allows gs.com (old-broker.com removed; evil.net spoofed)
    cfg = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": ["gs"]},
        "embedding": {"model": "gemini-embedding-2-preview"},
    }
    vec_conn = cli.init_db()
    with (
        patch.object(cli, "queue_feishu_sales_images", create_autospec(cli.queue_feishu_sales_images, return_value=None)),
        patch.object(
            cli,
            "embed_texts",
            create_autospec(cli.embed_texts, side_effect=lambda texts, _c: [[0.1] * funda_ai.DIMS for _ in texts]),
        ),
    ):
        cli._run_feishu_production_mailboxes(
            proxy=proxy,
            mailboxes=["user"],
            config=cfg,
            date_str=today_hkt,
            period="AM",
            out_file=out_file,
            prior_emails=[],
            prior_chunks=0,
            vec_conn=vec_conn,
        )

    snap = json.loads(out_file.read_text(encoding="utf-8"))
    assert [e["id"] for e in snap["emails"]] == ["feishu:user:m-allowed"]
    chunk_eids = {r[0] for r in vec_conn.execute("SELECT DISTINCT email_id FROM email_chunks").fetchall()}
    assert chunk_eids == {"feishu:user:m-allowed"}

    for rejected_id in ("m-removed", "m-spoofed"):
        rec = ledger.get_message("user", rejected_id)
        assert rec is not None
        assert rec["status"] == "committed"
        assert rec["source_type"] == "ignored"
        assert not Path(staged_paths[rejected_id]).exists()
        assert fmi.load_staged_artifact(tmp_path, "user", rejected_id, "snapshot_entry") is None

    # Part B: Empty current whitelist MUST reject an `in_progress` sales-notes row while keeping funda-ai!
    raw_empty_wl_sales = _make_eml_bytes(
        sender="analyst@gs.com",
        subject="GS Note Under Empty Whitelist",
        body_text="EMPTY_WL_SALES_MUST_BE_REJECTED",
        message_id="<c3-empty-wl@gs.com>",
    )
    parsed_ew = fmi.parse_feishu_raw_message(
        {"message_id": "m-empty-wl", "internal_date": str(now_ms), "raw": _make_b64url(raw_empty_wl_sales), "attachments": []},
        mailbox_key="user",
        feishu_message_id="m-empty-wl",
        mime_payload_fn=funda_ai.mime_payload,
    )
    sp_ew = fmi.write_staged_payload(tmp_path, "user", "m-empty-wl", parsed_ew)
    ledger.upsert_message(
        mailbox_key="user",
        feishu_message_id="m-empty-wl",
        source_type="sales-notes",
        dedupe_key=parsed_ew["dedupe_key"],
        rfc_message_id=parsed_ew["rfc_message_id"],
        internal_date_ms=parsed_ew["internal_date_ms"],
        body_sha256=parsed_ew["body_sha256"],
        stage_mask=0,
        staged_payload_path=sp_ew,
        status="in_progress",
        batch_id="old-batch-2",
    )
    cfg_empty = {
        "email_sources": {"domains": [], "priority_senders": []},
        "embedding": {"model": "gemini-embedding-2-preview"},
    }
    out_file_b = cli.DIGEST_OUTPUT_DIR / f"digest_{today_hkt}_PM.json"
    with (
        patch.object(cli, "queue_feishu_sales_images", create_autospec(cli.queue_feishu_sales_images, return_value=None)),
        patch.object(
            cli,
            "embed_texts",
            create_autospec(cli.embed_texts, side_effect=lambda texts, _c: [[0.1] * funda_ai.DIMS for _ in texts]),
        ),
    ):
        res_empty = cli._run_feishu_production_mailboxes(
            proxy=proxy,
            mailboxes=["user"],
            config=cfg_empty,
            date_str=today_hkt,
            period="PM",
            out_file=out_file_b,
            prior_emails=[],
            prior_chunks=0,
            vec_conn=vec_conn,
        )
    assert res_empty["emails"] == []
    rec_ew = ledger.get_message("user", "m-empty-wl")
    assert rec_ew is not None and rec_ew["source_type"] == "ignored" and rec_ew["status"] == "committed"
    assert not Path(sp_ew).exists()
    vec_conn.close()


@pytest.mark.asyncio
async def test_r2_shadow_modes_owner_disconnect_and_scan_failures_never_block_production_digest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 (Codex line 11, highest priority):
    In BOTH Gmail-production shadow modes (`shadow_compare` and `shadow_compare_user_only`):
    1. Owner disconnect / Feishu token acquisition failure NEVER aborts `prepare`: Gmail production
       morning/evening digest runs and succeeds normally, and the shift's shadow compare report is
       recorded as failed with the reason.
    2. Shadow scan failure, candidate recovery failure, or Feishu UDS proxy revocation during a
       shadow-mode shift NEVER aborts Gmail production: Gmail emails are still persisted/labeled
       and the shift's shadow report records the failure reason (`all_green=False`, streak broken).
    """
    from datetime import timezone as _tz
    from io import StringIO

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    owner_id = str(uuid.uuid4())
    monkeypatch.setenv("DALTON_MARKET_DIGEST_OWNER_ID", owner_id)
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", "adm-secret-r2-shadow")

    mdi = _load_module("test_mdi_r2_shadow", SCRIPTS_DIR / "market_digest_inputs.py")
    bridge_mod = _load_module("test_bridge_r2_shadow", SCRIPTS_DIR / "researchdata_bridge.py")
    cli = _load_module("test_cli_r2_shadow", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fmi = cli.feishu_ingest_helpers()

    hkt = _tz(timedelta(hours=8))
    now_hkt = datetime.now(hkt)
    today_hkt = now_hkt.strftime("%Y-%m-%d")

    cfg_dict = {
        "gmail": {"label_id": "LBL_PROCESSED"},
        "email_sources": {"domains": ["gs.com"], "priority_senders": ["Jeffrey Favuzza"]},
        "embedding": {"model": "gemini-embedding-2-preview"},
    }

    # --- Part A: Full tool -> bridge -> market_digest_inputs -> real cli.cmd_digest
    #     under BOTH `shadow_compare` and `shadow_compare_user_only` when owner is disconnected ---
    for idx, (shadow_backend, period_name) in enumerate(
        [("shadow_compare", "AM"), ("shadow_compare_user_only", "PM")]
    ):
        monkeypatch.setenv("DALTON_MAIL_INGEST_BACKEND", shadow_backend)
        state_root = tmp_path / f"input_state_{shadow_backend}"
        skill_dir = tmp_path / "skills" / "market-digest"
        (skill_dir / "scripts").mkdir(parents=True, exist_ok=True)
        (skill_dir / "scripts" / "market_digest_cli.py").write_text("# stub\n", encoding="utf-8")
        tmtb_script = tmp_path / "tmtb_fetch.py"
        tmtb_script.write_text("# stub\n", encoding="utf-8")

        prep_cfg = mdi.PrepareConfig(
            state_root=state_root,
            skill_dir=skill_dir,
            tmtb_script=tmtb_script,
            digest_output_dir=cli.DIGEST_OUTPUT_DIR,
            tmtb_output_dir=tmp_path / f"tmtb_{shadow_backend}",
            python_executable=Path(sys.executable),
            repo_root=REPO_ROOT,
        )
        prep_cfg.tmtb_output_dir.mkdir(parents=True, exist_ok=True)
        exec_id = str(uuid.uuid4())
        labeled_ids: list[str] = []

        def _make_gmail_email(eid: str) -> dict[str, Any]:
            return {
                "id": eid,
                "from": "Jeffrey Favuzza <jeff@gs.com>",
                "subject": f"Morning Note {eid}",
                "date": "2026-11-29",
                "body": f"GMAIL_PRODUCTION_BODY_{eid}",
                "_mime_payload": {
                    "payload": {
                        "headers": [{"name": "Message-ID", "value": f"<{eid}@gs.com>"}],
                    }
                },
            }

        def _real_cli_runner(
            argv: list[str],
            *,
            input_bytes: bytes | None = None,
            **kwargs: Any,
        ) -> Any:
            _ = kwargs
            if "market_digest_cli.py" in " ".join(argv) and "shadow-compare" in argv:
                assert input_bytes is not None
                stdin_text = input_bytes.decode("utf-8")
                buf = StringIO()
                fd_path = argv[argv.index("--formal-digest-file") + 1] if "--formal-digest-file" in argv else None
                fcov = argv[argv.index("--formal-coverage-json") + 1] if "--formal-coverage-json" in argv else None
                d_arg = argv[argv.index("--date") + 1] if "--date" in argv else today_hkt
                args_ns = SimpleNamespace(
                    period=period_name,
                    date=d_arg,
                    mail_proxy_stdin="--mail-proxy-stdin" in argv,
                    formal_digest_file=fd_path,
                    formal_empty_shift="--formal-empty-shift" in argv,
                    formal_coverage_json=fcov,
                )
                with (
                    patch.object(sys, "stdin", StringIO(stdin_text)),
                    patch.object(cli, "JSON_MODE", True),
                    patch.object(cli, "output", side_effect=lambda d: buf.write(json.dumps(d))),
                ):
                    cli.cmd_shadow_compare(args_ns, dict(cfg_dict))
                return mdi.ChildResult(
                    returncode=0,
                    stdout=buf.getvalue(),
                    stdout_truncated=False,
                    stderr_byte_count=0,
                    stderr_truncated=False,
                    timed_out=False,
                    pid=40050 + idx,
                    still_running=False,
                )
            if "market_digest_cli.py" in " ".join(argv):
                # Formal Gmail subprocess NEVER receives --mail-proxy-stdin, Feishu stdin, or shadow flags!
                assert "--mail-proxy-stdin" not in argv
                assert "--shadow-compare-out" not in argv
                assert input_bytes is None
                buf = StringIO()
                args_ns = SimpleNamespace(
                    period=period_name,
                    mail_proxy_stdin=False,
                )
                gmail_item = _make_gmail_email(f"gmail-prod-{shadow_backend}-{idx}")
                cfg_copy = dict(cfg_dict)
                cfg_copy["_fetch_coverage"] = {"more_unfetched": False, "pages": 1, "listed": 1, "failed_reads": 0}
                with (
                    patch.object(cli, "JSON_MODE", True),
                    patch.object(cli, "fetch_new_emails", create_autospec(cli.fetch_new_emails, return_value=[gmail_item])),
                    patch.object(cli, "label_emails", create_autospec(cli.label_emails, side_effect=lambda ids, _l: labeled_ids.extend(ids))),
                    patch.object(cli, "index_raw_emails", create_autospec(cli.index_raw_emails, return_value=1)),
                    patch.object(cli, "queue_email_images", create_autospec(cli.queue_email_images, return_value=None)),
                    patch.object(cli, "process_image_queue", create_autospec(cli.process_image_queue, return_value={"status": "done"})),
                    patch.object(cli, "ingest_funda_emails", create_autospec(cli.ingest_funda_emails, return_value={"received": 0, "status": "ok"})),
                    patch.object(cli, "output", side_effect=lambda d: buf.write(json.dumps(d))),
                ):
                    cli.cmd_digest(args_ns, cfg_copy)
                return mdi.ChildResult(
                    returncode=0,
                    stdout=buf.getvalue(),
                    stdout_truncated=False,
                    stderr_byte_count=0,
                    stderr_truncated=False,
                    timed_out=False,
                    pid=40001 + idx,
                    still_running=False,
                )
            tmtb_path = prep_cfg.tmtb_output_dir / f"tmtb_{today_hkt}_{period_name}.json"
            tmtb_path.write_text(
                json.dumps({"ok": True, "status": "no_new_docs", "date": today_hkt, "period": period_name, "docs": [], "pending_snippets": []}),
                encoding="utf-8",
            )
            return mdi.ChildResult(
                returncode=0,
                stdout=json.dumps({"ok": True, "status": "no_new_docs", "date": today_hkt, "period": period_name, "output_file": str(tmtb_path)}),
                stdout_truncated=False,
                stderr_byte_count=0,
                stderr_truncated=False,
                timed_out=False,
                pid=40100 + idx,
                still_running=False,
            )

        cfg_stub = SimpleNamespace(
            market_digest_state_root=state_root,
            market_digest_prepare_config=tmp_path / f"prep_{shadow_backend}.json",
            backend_internal_url="http://127.0.0.1:8000",
            admin_token="adm-secret-r2-shadow",
        )
        server_obj = object.__new__(bridge_mod.ResearchDataBridge)
        server_obj.cfg = cfg_stub

        def _bridge_call_prepare(
            loaded_cfg: Any,
            per: str,
            eid: str,
            *,
            mail_bundle: dict[str, Any] | None = None,
            backend_base_url: str = "",
            admin_token: str = "",
            reuse_only: bool = False,
        ) -> dict[str, Any]:
            return mdi.prepare_execution_inputs(
                loaded_cfg,
                per,
                eid,
                now=now_hkt,
                runner=_real_cli_runner,
                mail_bundle=mail_bundle,
                backend_base_url=backend_base_url,
                admin_token=admin_token,
                reuse_only=reuse_only,
            )

        def _bridge_call_shadow(
            loaded_cfg: Any,
            per: str,
            eid: str,
            *,
            mail_bundle: dict[str, Any] | None = None,
            backend_base_url: str = "",
            admin_token: str = "",
            shadow_failure: dict[str, Any] | None = None,
        ) -> dict[str, Any]:
            return mdi.run_shadow_compare_inputs(
                loaded_cfg,
                per,
                eid,
                now=now_hkt,
                runner=_real_cli_runner,
                mail_bundle=mail_bundle,
                backend_base_url=backend_base_url,
                admin_token=admin_token,
                shadow_failure=shadow_failure,
            )

        async def _post_via_bridge(path: str, body: Mapping[str, Any], timeout: float) -> tuple[int, dict[str, Any] | None]:
            _ = timeout
            with (
                patch.object(bridge_mod, "_load_market_digest_prepare_config", create_autospec(bridge_mod._load_market_digest_prepare_config, return_value=prep_cfg)),
                patch.object(bridge_mod, "_call_prepare_execution_inputs", create_autospec(bridge_mod._call_prepare_execution_inputs, side_effect=_bridge_call_prepare)),
                patch.object(bridge_mod, "_call_run_shadow_compare_inputs", create_autospec(bridge_mod._call_run_shadow_compare_inputs, side_effect=_bridge_call_shadow)),
            ):
                if path == "/internal/market-digest/prepare":
                    return await server_obj.handle_market_digest_prepare(dict(body))
                if path == "/internal/market-digest/shadow-compare":
                    return await server_obj.handle_market_digest_shadow_compare(dict(body))
                return await server_obj.handle_market_digest_read(dict(body))

        from src.dalton.tools import market_digest_tools as md_tools

        tool_obj = md_tools.create_market_digest_tools()[0]
        disconnected_mock = create_autospec(
            md_tools.build_market_digest_mail_bundle,
            side_effect=md_mail.MailExchangeError("feishu_mail_auth_unavailable", "Owner disconnected."),
        )
        run_cfg = {
            "configurable": {
                "user_id": owner_id,
                "workspace_id": str(uuid.uuid4()),
                "thread_id": str(uuid.uuid4()),
                "run_id": str(uuid.uuid4()),
                "turn_origin_automation_id": str(uuid.uuid4()),
                "automation_execution_id": exec_id,
                "trigger_source": "automation",
            }
        }
        with (
            patch.object(md_tools, "is_internal_or_admin", create_autospec(md_tools.is_internal_or_admin, return_value=True)),
            patch.object(md_tools, "authorize_market_digest_execution", create_autospec(md_tools.authorize_market_digest_execution, return_value={"ok": True})),
            patch.object(md_tools, "build_market_digest_mail_bundle", disconnected_mock),
            patch.object(md_tools, "_post_json", create_autospec(md_tools._post_json, side_effect=_post_via_bridge)),
        ):
            prep_out = json.loads(
                await tool_obj.ainvoke({"period": period_name, "action": "prepare"}, config=run_cfg)
            )
            assert prep_out["ok"] is True, json.dumps(prep_out)
            assert prep_out["usable"] is True
            assert prep_out["preparation_status"] == "ready"
            assert prep_out["emails_count"] == 1
            assert disconnected_mock.call_count == 1

            read_out = json.loads(
                await tool_obj.ainvoke({"period": period_name, "action": "read", "offset": 0, "max_chars": 16000}, config=run_cfg)
            )
            assert read_out["ok"] is True
            assert f"GMAIL_PRODUCTION_BODY_gmail-prod-{shadow_backend}-{idx}" in read_out["text"]

        # Verify Gmail message was labeled and shadow report recorded the failure reason
        assert labeled_ids == [f"gmail-prod-{shadow_backend}-{idx}"]
        rep_path = (
            fmi.mail_ingest_state_dir(tmp_path)
            / "shadow_reports"
            / f"shadow_{today_hkt}_{period_name}_{exec_id}.json"
        )
        assert rep_path.is_file()
        rep_doc = json.loads(rep_path.read_text(encoding="utf-8"))
        assert rep_doc["all_green"] is False
        assert rep_doc["shadow_scan_complete"] is False
        assert rep_doc["shadow_failed"] is True
        assert rep_doc["ingest_backend"] == shadow_backend
        assert rep_doc["shadow_error"] == "shadow_token_failed:feishu_mail_auth_unavailable"
        assert "shadow_token_failed:feishu_mail_auth_unavailable" in rep_doc["all_green_reasons"]
        assert fmi.is_shadow_report_eligible_green(rep_doc) is False

    # --- Part B: Separate formal `cmd_digest` + isolated `cmd_shadow_compare`:
    #     NEVER invokes candidate recovery AND shadow scan / epoch failures NEVER abort Gmail production ---
    buf_b = StringIO()
    buf_b_shadow = StringIO()
    gmail_b = {
        "id": "gmail-prod-scan-fail-1",
        "from": "analyst@gs.com",
        "subject": "PM Gmail Note Despite Shadow Failure",
        "date": today_hkt,
        "body": "GMAIL_BODY_SURVIVES_SHADOW_FAILURE",
        "_mime_payload": {"payload": {"headers": [{"name": "Message-ID", "value": "<scan-fail@gs.com>"}]}},
    }
    exec_b = str(uuid.uuid4())
    formal_b_file = cli.DIGEST_OUTPUT_DIR / f"digest_{today_hkt}_AM.json"
    fake_proxy_desc = {
        "uds_socket_path": "/tmp/unused.sock",
        "shared_secret": "sec",
        "mode": "dual_feishu",
        "run_mode": "shadow",
        "production_source": "legacy_gws",
        "shadow_source": "dual_feishu",
        "ingest_backend": "shadow_compare",
        "execution_id": exec_b,
    }
    fake_proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    fake_proxy.production_source = "legacy_gws"
    fake_proxy.shadow_source = "dual_feishu"
    fake_proxy.ingest_backend = "shadow_compare"
    fake_proxy.execution_id = exec_b
    fake_proxy.check_epoch.side_effect = fmi.EpochRevokedError("revoked")
    labeled_b: list[str] = []
    cand_recover_spy = create_autospec(
        cli._recover_committed_candidate_snapshots,
        side_effect=AssertionError("shadow mode must not touch candidate recovery"),
    )
    cfg_b = {**cfg_dict, "_fetch_coverage": {"more_unfetched": False, "pages": 1, "listed": 1, "failed_reads": 0}}
    with (
        patch.object(cli, "JSON_MODE", True),
        patch.object(cli, "_recover_committed_candidate_snapshots", cand_recover_spy),
        patch.object(cli, "fetch_new_emails", create_autospec(cli.fetch_new_emails, return_value=[gmail_b])),
        patch.object(cli, "label_emails", create_autospec(cli.label_emails, side_effect=lambda ids, _l: labeled_b.extend(ids))),
        patch.object(cli, "index_raw_emails", create_autospec(cli.index_raw_emails, return_value=1)),
        patch.object(cli, "queue_email_images", create_autospec(cli.queue_email_images, return_value=None)),
        patch.object(cli, "process_image_queue", create_autospec(cli.process_image_queue, return_value={"status": "done"})),
        patch.object(cli, "ingest_funda_emails", create_autospec(cli.ingest_funda_emails, return_value={"received": 0, "status": "ok"})),
        patch.object(cli, "output", side_effect=lambda d: buf_b.write(json.dumps(d))),
    ):
        cli.cmd_digest(SimpleNamespace(period="AM", mail_proxy_stdin=False), cfg_b)

    out_b = json.loads(buf_b.getvalue())
    assert cand_recover_spy.call_count == 0
    assert out_b["ok"] is True
    assert out_b["status"] == "emails_fetched"
    assert "shadow_compare" not in out_b
    assert labeled_b == ["gmail-prod-scan-fail-1"]

    import base64 as _b64_r2

    gmail_b_msgs_by_id = {
        "gmail-prod-shadow_compare-0": {
            "id": "gmail-prod-shadow_compare-0",
            "payload": {
                "mimeType": "text/plain",
                "headers": [{"name": "Message-ID", "value": "<prod-shadow-0@gs.com>"}],
                "body": {
                    "data": _b64_r2.urlsafe_b64encode(
                        b"GMAIL_PRODUCTION_BODY_gmail-prod-shadow_compare-0"
                    ).decode("ascii")
                },
            },
        },
        "gmail-prod-scan-fail-1": {
            "id": "gmail-prod-scan-fail-1",
            "payload": {
                "mimeType": "text/plain",
                "headers": [{"name": "Message-ID", "value": "<scan-fail@gs.com>"}],
                "body": {"data": _b64_r2.urlsafe_b64encode(b"GMAIL_BODY_SURVIVES_SHADOW_FAILURE").decode("ascii")},
            },
        },
    }

    def _gws_b_lookup(*args: Any) -> dict[str, Any]:
        params = json.loads(args[5])
        return gmail_b_msgs_by_id[params["id"]]

    with (
        patch.object(sys, "stdin", StringIO(json.dumps(fake_proxy_desc) + "\n")),
        patch.object(cli, "JSON_MODE", True),
        patch.object(cli, "gws_run", create_autospec(cli.gws_run, side_effect=_gws_b_lookup)),
        patch.object(fmi, "FeishuMailProxyClient", return_value=fake_proxy),
        patch.object(cli, "_run_feishu_shadow_mailboxes", side_effect=RuntimeError("shadow scan boom")),
        patch.object(cli, "output", side_effect=lambda d: buf_b_shadow.write(json.dumps(d))),
    ):
        cli.cmd_shadow_compare(
            SimpleNamespace(period="AM", date=today_hkt, mail_proxy_stdin=True, formal_digest_file=str(formal_b_file)),
            cfg_b,
        )
    out_b_shadow = json.loads(buf_b_shadow.getvalue())
    assert out_b_shadow["shadow_compare"]["ok"] is False
    assert out_b_shadow["shadow_compare"]["all_green"] is False
    assert "shadow_scan_failed:RuntimeError" in out_b_shadow["shadow_compare"]["all_green_reasons"]

    # Also test EpochRevokedError inside isolated cmd_shadow_compare
    buf_c = StringIO()
    exec_c = str(uuid.uuid4())
    fake_proxy_c = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    fake_proxy_c.production_source = "legacy_gws"
    fake_proxy_c.shadow_source = "dual_feishu"
    fake_proxy_c.ingest_backend = "shadow_compare"
    fake_proxy_c.execution_id = exec_c
    fake_proxy_c.check_epoch.side_effect = fmi.EpochRevokedError("revoked")
    with (
        patch.object(sys, "stdin", StringIO(json.dumps({**fake_proxy_desc, "execution_id": exec_c}) + "\n")),
        patch.object(cli, "JSON_MODE", True),
        patch.object(cli, "gws_run", create_autospec(cli.gws_run, side_effect=_gws_b_lookup)),
        patch.object(fmi, "FeishuMailProxyClient", return_value=fake_proxy_c),
        patch.object(cli, "_run_feishu_shadow_mailboxes", side_effect=fmi.EpochRevokedError("mid-scan revoked")),
        patch.object(cli, "output", side_effect=lambda d: buf_c.write(json.dumps(d))),
    ):
        cli.cmd_shadow_compare(
            SimpleNamespace(period="PM", date=today_hkt, mail_proxy_stdin=True, formal_digest_file=str(formal_b_file)),
            cfg_b,
        )

    out_c = json.loads(buf_c.getvalue())
    assert out_c["ok"] is True
    assert out_c["shadow_compare"]["ok"] is False
    assert "integration_epoch_revoked" in out_c["shadow_compare"]["all_green_reasons"]


@pytest.mark.asyncio
async def test_r2_reuse_only_recovers_committed_candidate_after_owner_disconnect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 (Codex line 7):
    When a personal Feishu batch commits SQLite `email_batch_commits` and writes a candidate
    snapshot but crashes BEFORE replacing the formal `digest_<date>_<period>.json`, and the
    owner subsequently disconnects:
    `prepare` (`reuse_only=True`) MUST verify and recover the committed candidate BEFORE
    requesting Feishu tokens, continue TMTB, and succeed with zero calls to
    `build_market_digest_mail_bundle`.
    """
    from datetime import timezone as _tz

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    owner_id = str(uuid.uuid4())
    exec_id = str(uuid.uuid4())
    monkeypatch.setenv("DALTON_MARKET_DIGEST_OWNER_ID", owner_id)
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", "adm-secret-r2-cand")
    monkeypatch.setenv("DALTON_MAIL_INGEST_BACKEND", "feishu_user_only")

    mdi = _load_module("test_mdi_r2_cand", SCRIPTS_DIR / "market_digest_inputs.py")
    bridge_mod = _load_module("test_bridge_r2_cand", SCRIPTS_DIR / "researchdata_bridge.py")
    cli = _load_module("test_cli_r2_cand", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fmi = cli.feishu_ingest_helpers()

    hkt = _tz(timedelta(hours=8))
    now_hkt = datetime.now(hkt)
    today_hkt = now_hkt.strftime("%Y-%m-%d")

    batch_id = f"{today_hkt}_AM_cand_committed"
    vconn = cli.init_feishu_db()
    fmi.record_batch_commit(
        vconn,
        batch_id=batch_id,
        ingest_backend="feishu_user_only",
        date_str=today_hkt,
        period="AM",
        commit=True,
    )
    vconn.close()

    # Formal file is MISSING; ONLY the SQLite-committed candidate snapshot sits on disk!
    formal_file = cli.DIGEST_OUTPUT_DIR / f"digest_{today_hkt}_AM.json"
    cand_file = cli.DIGEST_OUTPUT_DIR / f".digest_{today_hkt}_AM.json.candidate.{batch_id}.9999.tmp"
    cand_file.write_text(
        json.dumps(
            {
                "ok": True,
                "status": "emails_fetched",
                "date": today_hkt,
                "period": "AM",
                "mail_commit": {"ingest_backend": "feishu_user_only", "batch_id": batch_id},
                "emails": [
                    {
                        "id": "feishu:user:cand-only-1",
                        "from": "analyst@gs.com",
                        "subject": "Committed Candidate Before Replace",
                        "body": "COMMITTED_CANDIDATE_MAIL_RECOVERED_AFTER_DISCONNECT",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    assert not formal_file.exists()

    state_root = tmp_path / "input_state"
    skill_dir = tmp_path / "skills" / "market-digest"
    (skill_dir / "scripts").mkdir(parents=True, exist_ok=True)
    (skill_dir / "scripts" / "market_digest_cli.py").write_text("# stub\n", encoding="utf-8")
    tmtb_script = tmp_path / "tmtb_fetch.py"
    tmtb_script.write_text("# stub\n", encoding="utf-8")
    prep_cfg = mdi.PrepareConfig(
        state_root=state_root,
        skill_dir=skill_dir,
        tmtb_script=tmtb_script,
        digest_output_dir=cli.DIGEST_OUTPUT_DIR,
        tmtb_output_dir=tmp_path / "tmtb_out",
        python_executable=Path(sys.executable),
        repo_root=REPO_ROOT,
    )
    prep_cfg.tmtb_output_dir.mkdir(parents=True, exist_ok=True)

    # Prior attempt was interrupted in `digest_claimed` right after SQLite commit and before os.replace
    attempt = mdi._new_attempt(prep_cfg, "AM", today_hkt, now_hkt)
    attempt["started_unix"] = cand_file.stat().st_mtime - 2.0
    attempt["mail_production_source"] = "feishu_user_only"
    attempt["phase"] = "digest_claimed"
    attempt["digest"]["claimed"] = True
    attempt["digest"]["spawned"] = True
    attempt["digest"]["still_running"] = False
    mdi._mkdir(state_root)
    mdi._persist(state_root, attempt)
    mdi._bind_attempt(state_root, exec_id, "AM", attempt)

    def _tmtb_only_runner(argv: list[str], **kwargs: Any) -> Any:
        _ = kwargs
        assert "tmtb_fetch.py" in " ".join(argv), f"digest must not re-run: {argv}"
        tmtb_path = prep_cfg.tmtb_output_dir / f"tmtb_{today_hkt}_AM.json"
        tmtb_path.write_text(
            json.dumps({"ok": True, "status": "no_new_docs", "date": today_hkt, "period": "AM", "docs": [], "pending_snippets": []}),
            encoding="utf-8",
        )
        return mdi.ChildResult(
            returncode=0,
            stdout=json.dumps({"ok": True, "status": "no_new_docs", "date": today_hkt, "period": "AM", "output_file": str(tmtb_path)}),
            stdout_truncated=False,
            stderr_byte_count=0,
            stderr_truncated=False,
            timed_out=False,
            pid=45001,
            still_running=False,
        )

    cfg_stub = SimpleNamespace(
        market_digest_state_root=state_root,
        market_digest_prepare_config=tmp_path / "prep_cand.json",
        backend_internal_url="http://127.0.0.1:8000",
        admin_token="adm-secret-r2-cand",
    )
    server_obj = object.__new__(bridge_mod.ResearchDataBridge)
    server_obj.cfg = cfg_stub

    def _bridge_call(
        loaded_cfg: Any,
        per: str,
        eid: str,
        *,
        mail_bundle: dict[str, Any] | None = None,
        backend_base_url: str = "",
        admin_token: str = "",
        reuse_only: bool = False,
    ) -> dict[str, Any]:
        return mdi.prepare_execution_inputs(
            loaded_cfg,
            per,
            eid,
            now=now_hkt,
            runner=_tmtb_only_runner,
            mail_bundle=mail_bundle,
            backend_base_url=backend_base_url,
            admin_token=admin_token,
            reuse_only=reuse_only,
        )

    async def _post_via_bridge(path: str, body: Mapping[str, Any], timeout: float) -> tuple[int, dict[str, Any] | None]:
        _ = timeout
        with (
            patch.object(bridge_mod, "_load_market_digest_prepare_config", create_autospec(bridge_mod._load_market_digest_prepare_config, return_value=prep_cfg)),
            patch.object(bridge_mod, "_call_prepare_execution_inputs", create_autospec(bridge_mod._call_prepare_execution_inputs, side_effect=_bridge_call)),
        ):
            if path == "/internal/market-digest/prepare":
                return await server_obj.handle_market_digest_prepare(dict(body))
            return await server_obj.handle_market_digest_read(dict(body))

    from src.dalton.tools import market_digest_tools as md_tools

    tool_obj = md_tools.create_market_digest_tools()[0]
    disconnected_mock = create_autospec(
        md_tools.build_market_digest_mail_bundle,
        side_effect=md_mail.MailExchangeError("feishu_mail_auth_unavailable", "Owner disconnected."),
    )
    run_cfg = {
        "configurable": {
            "user_id": owner_id,
            "workspace_id": str(uuid.uuid4()),
            "thread_id": str(uuid.uuid4()),
            "run_id": str(uuid.uuid4()),
            "turn_origin_automation_id": str(uuid.uuid4()),
            "automation_execution_id": exec_id,
            "trigger_source": "automation",
        }
    }

    with (
        patch.object(md_tools, "is_internal_or_admin", create_autospec(md_tools.is_internal_or_admin, return_value=True)),
        patch.object(md_tools, "authorize_market_digest_execution", create_autospec(md_tools.authorize_market_digest_execution, return_value={"ok": True})),
        patch.object(md_tools, "build_market_digest_mail_bundle", disconnected_mock),
        patch.object(md_tools, "_post_json", create_autospec(md_tools._post_json, side_effect=_post_via_bridge)),
    ):
        prep_out = json.loads(
            await tool_obj.ainvoke({"period": "AM", "action": "prepare"}, config=run_cfg)
        )
        assert prep_out["ok"] is True, json.dumps(prep_out)
        assert prep_out["usable"] is True
        assert prep_out["emails_count"] == 1
        assert disconnected_mock.call_count == 0
        assert formal_file.is_file()
        assert not cand_file.exists()

        read_out = json.loads(
            await tool_obj.ainvoke({"period": "AM", "action": "read", "offset": 0, "max_chars": 16000}, config=run_cfg)
        )
        assert read_out["ok"] is True
        assert "COMMITTED_CANDIDATE_MAIL_RECOVERED_AFTER_DISCONNECT" in read_out["text"]


@pytest.mark.asyncio
async def test_r2_revoked_without_reusable_mail_requires_fetch_and_resumes_after_reconnect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 (Grok line 23):
    When a Feishu batch failed with `digest.outcome == 'revoked'` BEFORE committing any digest:
    1. `reuse_only=True` MUST still return `mail_fetch_required` (not swallow as no-fetch-needed).
    2. After the owner reconnects, `prepare` calls `build_market_digest_mail_bundle`, passes fresh
       `mail_bundle` to `_resume`, and successfully completes the batch.
    """
    from datetime import timezone as _tz
    import time as _time

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    owner_id = str(uuid.uuid4())
    exec_id = str(uuid.uuid4())
    monkeypatch.setenv("DALTON_MARKET_DIGEST_OWNER_ID", owner_id)
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", "adm-secret-r2-revoked")
    monkeypatch.setenv("DALTON_MAIL_INGEST_BACKEND", "feishu_user_only")

    mdi = _load_module("test_mdi_r2_revoked", SCRIPTS_DIR / "market_digest_inputs.py")
    bridge_mod = _load_module("test_bridge_r2_revoked", SCRIPTS_DIR / "researchdata_bridge.py")
    cli = _load_module("test_cli_r2_revoked", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fmi = cli.feishu_ingest_helpers()

    hkt = _tz(timedelta(hours=8))
    now_hkt = datetime.now(hkt)
    today_hkt = now_hkt.strftime("%Y-%m-%d")

    state_root = tmp_path / "input_state"
    skill_dir = tmp_path / "skills" / "market-digest"
    (skill_dir / "scripts").mkdir(parents=True, exist_ok=True)
    (skill_dir / "scripts" / "market_digest_cli.py").write_text("# stub\n", encoding="utf-8")
    tmtb_script = tmp_path / "tmtb_fetch.py"
    tmtb_script.write_text("# stub\n", encoding="utf-8")
    prep_cfg = mdi.PrepareConfig(
        state_root=state_root,
        skill_dir=skill_dir,
        tmtb_script=tmtb_script,
        digest_output_dir=cli.DIGEST_OUTPUT_DIR,
        tmtb_output_dir=tmp_path / "tmtb_out",
        python_executable=Path(sys.executable),
        repo_root=REPO_ROOT,
    )
    prep_cfg.tmtb_output_dir.mkdir(parents=True, exist_ok=True)

    # Prior attempt was revoked mid-fetch with NO committed digest on disk
    attempt = mdi._new_attempt(prep_cfg, "AM", today_hkt, now_hkt)
    attempt["mail_production_source"] = "feishu_user_only"
    mdi._mark_unresolved(attempt, "integration_epoch_revoked", outcome="revoked")
    mdi._mkdir(state_root)
    mdi._persist(state_root, attempt)
    mdi._bind_attempt(state_root, exec_id, "AM", attempt)

    # 1. reuse_only MUST return mail_fetch_required!
    reuse_res = mdi.prepare_execution_inputs(prep_cfg, "AM", exec_id, now=now_hkt, reuse_only=True)
    assert reuse_res["ok"] is False
    assert reuse_res["preparation_status"] == "mail_fetch_required"

    # 2. Owner reconnects -> fresh mail_bundle -> prepare resumes & completes!
    reconnected_batch_id = f"{today_hkt}_AM_reconnected"

    def _reconnected_runner(argv: list[str], **kwargs: Any) -> Any:
        _ = kwargs
        if "market_digest_cli.py" in " ".join(argv):
            vconn = cli.init_feishu_db()
            fmi.record_batch_commit(
                vconn,
                batch_id=reconnected_batch_id,
                ingest_backend="feishu_user_only",
                date_str=today_hkt,
                period="AM",
                commit=True,
            )
            vconn.close()
            out_f = cli.DIGEST_OUTPUT_DIR / f"digest_{today_hkt}_AM.json"
            out_f.write_text(
                json.dumps(
                    {
                        "ok": True,
                        "status": "emails_fetched",
                        "date": today_hkt,
                        "period": "AM",
                        "mail_commit": {"ingest_backend": "feishu_user_only", "batch_id": reconnected_batch_id},
                        "emails": [
                            {
                                "id": "feishu:user:reconnected-1",
                                "from": "analyst@gs.com",
                                "subject": "Fetched After Reconnect",
                                "body": "FETCHED_AFTER_RECONNECT_OK",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            return mdi.ChildResult(
                returncode=0,
                stdout=json.dumps({"ok": True, "status": "emails_fetched", "date": today_hkt, "period": "AM", "output_file": str(out_f)}),
                stdout_truncated=False,
                stderr_byte_count=0,
                stderr_truncated=False,
                timed_out=False,
                pid=46001,
                still_running=False,
            )
        tmtb_path = prep_cfg.tmtb_output_dir / f"tmtb_{today_hkt}_AM.json"
        tmtb_path.write_text(
            json.dumps({"ok": True, "status": "no_new_docs", "date": today_hkt, "period": "AM", "docs": [], "pending_snippets": []}),
            encoding="utf-8",
        )
        return mdi.ChildResult(
            returncode=0,
            stdout=json.dumps({"ok": True, "status": "no_new_docs", "date": today_hkt, "period": "AM", "output_file": str(tmtb_path)}),
            stdout_truncated=False,
            stderr_byte_count=0,
            stderr_truncated=False,
            timed_out=False,
            pid=46002,
            still_running=False,
        )

    fresh_bundle = {
        "mode": "user_only",
        "run_mode": "production",
        "production_source": "feishu_user_only",
        "shadow_source": None,
        "ingest_backend": "feishu_user_only",
        "mail_exchange_handle": "fresh.handle",
        "user_mailbox": {
            "access_token": "tok-fresh",
            "expires_at": int(_time.time()) + 3600,
            "mailbox_id": "me",
            "auth_epoch": 2,
            "token_generation": 1,
            "provider_account_id": "ou_owner_2",
        },
        "public_mailbox": None,
    }
    fake_uds = SimpleNamespace(is_revoked=False, stop=lambda: None)

    cfg_stub = SimpleNamespace(
        market_digest_state_root=state_root,
        market_digest_prepare_config=tmp_path / "prep_rev.json",
        backend_internal_url="http://127.0.0.1:8000",
        admin_token="adm-secret-r2-revoked",
    )
    server_obj = object.__new__(bridge_mod.ResearchDataBridge)
    server_obj.cfg = cfg_stub

    def _bridge_call(
        loaded_cfg: Any,
        per: str,
        eid: str,
        *,
        mail_bundle: dict[str, Any] | None = None,
        backend_base_url: str = "",
        admin_token: str = "",
        reuse_only: bool = False,
    ) -> dict[str, Any]:
        with patch.object(
            mdi,
            "_start_mail_uds_proxy",
            create_autospec(mdi._start_mail_uds_proxy, return_value=(fake_uds, b'{"uds_socket_path":"/tmp/x"}\n')),
        ):
            return mdi.prepare_execution_inputs(
                loaded_cfg,
                per,
                eid,
                now=now_hkt,
                runner=_reconnected_runner,
                mail_bundle=mail_bundle,
                backend_base_url=backend_base_url,
                admin_token=admin_token,
                reuse_only=reuse_only,
            )

    async def _post_via_bridge(path: str, body: Mapping[str, Any], timeout: float) -> tuple[int, dict[str, Any] | None]:
        _ = timeout
        with (
            patch.object(bridge_mod, "_load_market_digest_prepare_config", create_autospec(bridge_mod._load_market_digest_prepare_config, return_value=prep_cfg)),
            patch.object(bridge_mod, "_call_prepare_execution_inputs", create_autospec(bridge_mod._call_prepare_execution_inputs, side_effect=_bridge_call)),
        ):
            if path == "/internal/market-digest/prepare":
                return await server_obj.handle_market_digest_prepare(dict(body))
            return await server_obj.handle_market_digest_read(dict(body))

    from src.dalton.tools import market_digest_tools as md_tools

    tool_obj = md_tools.create_market_digest_tools()[0]
    reconnected_bundle_mock = create_autospec(
        md_tools.build_market_digest_mail_bundle,
        return_value=fresh_bundle,
    )
    run_cfg = {
        "configurable": {
            "user_id": owner_id,
            "workspace_id": str(uuid.uuid4()),
            "thread_id": str(uuid.uuid4()),
            "run_id": str(uuid.uuid4()),
            "turn_origin_automation_id": str(uuid.uuid4()),
            "automation_execution_id": exec_id,
            "trigger_source": "automation",
        }
    }
    with (
        patch.object(md_tools, "is_internal_or_admin", create_autospec(md_tools.is_internal_or_admin, return_value=True)),
        patch.object(md_tools, "authorize_market_digest_execution", create_autospec(md_tools.authorize_market_digest_execution, return_value={"ok": True})),
        patch.object(md_tools, "build_market_digest_mail_bundle", reconnected_bundle_mock),
        patch.object(md_tools, "_post_json", create_autospec(md_tools._post_json, side_effect=_post_via_bridge)),
    ):
        prep_out = json.loads(
            await tool_obj.ainvoke({"period": "AM", "action": "prepare"}, config=run_cfg)
        )
        assert prep_out["ok"] is True, json.dumps(prep_out)
        assert prep_out["usable"] is True
        assert prep_out["emails_count"] == 1
        assert reconnected_bundle_mock.call_count == 1


def test_r2_cross_date_and_cross_slot_candidate_recovery_prevents_dedupe_loss(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 (Codex line 8):
    When a mixed `legacy_gws_plus_feishu_public` batch commits SQLite (Gmail dedupe + batch commit)
    and crashes BEFORE `os.replace`, and the next run crosses AM->PM OR crosses the HK date:
    BEFORE Gmail dedupe skips and relabels the previously-committed Gmail email, the leftover
    candidate snapshot MUST be promoted to its OWN date/slot formal file and deleted, so no
    dedupe-skipped email is ever absent from formal snapshots.
    """
    from datetime import timezone as _tz
    from io import StringIO

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    cli = _load_module("test_cli_r2_cross_slot", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fmi = cli.feishu_ingest_helpers()

    vec_conn = cli.init_db()
    fmi.ensure_dedupe_table(vec_conn)
    fmi.ensure_batch_commit_table(vec_conn)

    # Simulate two interrupted committed candidates from earlier date & earlier slot:
    # 1. Previous HK date (2026-11-28 AM)
    # 2. Earlier slot today (2026-11-29 AM) -> next run is 2026-11-29 PM
    today_str = datetime.now(_tz(timedelta(hours=8))).strftime("%Y-%m-%d")
    prev_day_str = (datetime.now(_tz(timedelta(hours=8))) - timedelta(days=1)).strftime("%Y-%m-%d")

    e_prev_day = {
        "id": "gmail-prev-day-1",
        "from": "analyst@gs.com",
        "subject": "Yesterday Note",
        "date": prev_day_str,
        "body": "PREV_DAY_COMMITTED_CANDIDATE_EMAIL",
        "_mime_payload": {"payload": {"headers": [{"name": "Message-ID", "value": "<prev-day-1@gs.com>"}]}},
    }
    e_earlier_slot = {
        "id": "gmail-earlier-am-1",
        "from": "analyst@gs.com",
        "subject": "Earlier AM Note",
        "date": today_str,
        "body": "EARLIER_AM_COMMITTED_CANDIDATE_EMAIL",
        "_mime_payload": {"payload": {"headers": [{"name": "Message-ID", "value": "<earlier-am-1@gs.com>"}]}},
    }
    e_new_pm = {
        "id": "gmail-new-pm-1",
        "from": "analyst@gs.com",
        "subject": "Fresh PM Note",
        "date": today_str,
        "body": "FRESH_PM_EMAIL",
        "_mime_payload": {"payload": {"headers": [{"name": "Message-ID", "value": "<new-pm-1@gs.com>"}]}},
    }

    for mail_obj, d_str, per, bid in [
        (e_prev_day, prev_day_str, "AM", f"{prev_day_str}_AM_crossday"),
        (e_earlier_slot, today_str, "AM", f"{today_str}_AM_crossslot"),
    ]:
        dkey, norm_rfc, sha = fmi.compute_mail_dedupe_key(
            cli._extract_gmail_rfc_message_id(mail_obj), mail_obj["body"]
        )
        fmi.record_ingested_dedupe(
            vec_conn,
            dedupe_key=dkey,
            gmail_email_id=mail_obj["id"],
            rfc_message_id=norm_rfc,
            body_sha256=sha,
            source_channel="legacy_gws",
            source_msg_id=mail_obj["id"],
            commit=False,
        )
        fmi.record_batch_commit(
            vec_conn,
            batch_id=bid,
            ingest_backend="legacy_gws_plus_feishu_public",
            date_str=d_str,
            period=per,
            commit=False,
        )
        cand_p = cli.DIGEST_OUTPUT_DIR / f".digest_{d_str}_{per}.json.candidate.{bid}.1234.tmp"
        cand_p.write_text(
            json.dumps(
                {
                    "ok": True,
                    "status": "emails_fetched",
                    "date": d_str,
                    "period": per,
                    "mail_commit": {"ingest_backend": "legacy_gws_plus_feishu_public", "batch_id": bid},
                    "emails": [cli._build_email_summary_entry(mail_obj)],
                }
            ),
            encoding="utf-8",
        )
    vec_conn.commit()
    vec_conn.close()

    prev_day_formal = cli.DIGEST_OUTPUT_DIR / f"digest_{prev_day_str}_AM.json"
    earlier_am_formal = cli.DIGEST_OUTPUT_DIR / f"digest_{today_str}_AM.json"
    today_pm_formal = cli.DIGEST_OUTPUT_DIR / f"digest_{today_str}_PM.json"
    assert not prev_day_formal.exists()
    assert not earlier_am_formal.exists()

    # Now run `cmd_digest` for TODAY PM in Mode 3 (`legacy_gws_plus_feishu_public`, crossing both date AND slot!)
    labeled: list[str] = []
    out_buf = StringIO()
    cfg = {
        "gmail": {"label_id": "LBL_PROCESSED"},
        "email_sources": {"domains": ["gs.com"], "priority_senders": []},
        "embedding": {"model": "gemini-embedding-2-preview"},
        "_fetch_coverage": {"more_unfetched": False, "pages": 1, "listed": 3},
    }
    pub_proxy_desc = {
        "uds_socket_path": "/tmp/unused_pub.sock",
        "shared_secret": "sec",
        "mode": "public_only",
        "run_mode": "production",
        "production_source": "legacy_gws_plus_feishu_public",
        "shadow_source": None,
        "ingest_backend": "legacy_gws_plus_feishu_public",
        "execution_id": "exec-r2-cross-slot",
    }
    fake_pub_proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    fake_pub_proxy.production_source = "legacy_gws_plus_feishu_public"
    fake_pub_proxy.shadow_source = None
    fake_pub_proxy.ingest_backend = "legacy_gws_plus_feishu_public"
    fake_pub_proxy.mode = "public_only"
    fake_pub_proxy.run_mode = "production"
    fake_pub_proxy.execution_id = "exec-r2-cross-slot"
    fake_pub_proxy.list_messages.return_value = {"items": [], "has_more": False}
    fake_pub_proxy.check_epoch.return_value = None
    with (
        patch.object(sys, "stdin", StringIO(json.dumps(pub_proxy_desc) + "\n")),
        patch.object(fmi, "FeishuMailProxyClient", return_value=fake_pub_proxy),
        patch.object(cli, "JSON_MODE", True),
        patch.object(cli, "fetch_new_emails", create_autospec(cli.fetch_new_emails, return_value=[e_prev_day, e_earlier_slot, e_new_pm])),
        patch.object(cli, "label_emails", create_autospec(cli.label_emails, side_effect=lambda ids, _l: labeled.extend(ids))),
        patch.object(cli, "index_raw_emails", create_autospec(cli.index_raw_emails, return_value=1)),
        patch.object(cli, "queue_email_images", create_autospec(cli.queue_email_images, return_value=None)),
        patch.object(cli, "process_image_queue", create_autospec(cli.process_image_queue, return_value={"status": "done"})),
        patch.object(cli, "ingest_funda_emails", create_autospec(cli.ingest_funda_emails, return_value={"received": 0, "status": "ok"})),
        patch.object(cli, "output", side_effect=lambda d: out_buf.write(json.dumps(d))),
    ):
        cli.cmd_digest(SimpleNamespace(period="PM", mail_proxy_stdin=True), cfg)

    # Both leftover candidates MUST have been promoted to their own formal files & deleted!
    assert prev_day_formal.is_file()
    assert earlier_am_formal.is_file()
    assert today_pm_formal.is_file()
    assert list(cli.DIGEST_OUTPUT_DIR.glob(".digest_*.candidate.*.tmp")) == []

    prev_doc = json.loads(prev_day_formal.read_text(encoding="utf-8"))
    am_doc = json.loads(earlier_am_formal.read_text(encoding="utf-8"))
    pm_doc = json.loads(today_pm_formal.read_text(encoding="utf-8"))
    assert [e["id"] for e in prev_doc["emails"]] == ["gmail-prev-day-1"]
    assert [e["id"] for e in am_doc["emails"]] == ["gmail-earlier-am-1"]
    assert [e["id"] for e in pm_doc["emails"]] == ["gmail-new-pm-1"]
    # Dedupe-skipped emails were relabeled AFTER their formal snapshots were safely recovered!
    assert set(labeled) == {"gmail-prev-day-1", "gmail-earlier-am-1", "gmail-new-pm-1"}


def test_r2_candidate_promotion_never_overwrites_pure_gmail_and_cleans_used_candidates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 (Grok line 24):
    1. Pure Gmail formal snapshot (valid JSON dict without `mail_commit`) is NEVER overwritten
       by a leftover committed candidate snapshot (in both CLI and host `market_digest_inputs`).
    2. Candidate IS promoted when formal file is missing, unreadable/corrupt, or holds a strictly
       older committed `mail_commit.batch_id`, and all used/older candidate files are deleted.
    """
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    cli = _load_module("test_cli_r2_pure_gmail", MD_CLI_PATH)
    mdi = _load_module("test_mdi_r2_pure_gmail", SCRIPTS_DIR / "market_digest_inputs.py")
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fmi = cli.feishu_ingest_helpers()

    vec_conn = cli.init_db()
    fmi.ensure_batch_commit_table(vec_conn)
    for bid, d_str, per in [
        ("2026-11-29_AM_cand_old", "2026-11-29", "AM"),
        ("2026-11-29_PM_batch_v1", "2026-11-29", "PM"),
        ("2026-11-29_PM_batch_v2", "2026-11-29", "PM"),
        ("2026-11-28_AM_corrupt_recover", "2026-11-28", "AM"),
    ]:
        fmi.record_batch_commit(
            vec_conn,
            batch_id=bid,
            ingest_backend="legacy_gws_plus_feishu_public",
            date_str=d_str,
            period=per,
            commit=True,
        )

    # Case 1: Pure Gmail formal snapshot (no mail_commit) beside committed candidate -> DO NOT overwrite!
    pure_gmail_formal = cli.DIGEST_OUTPUT_DIR / "digest_2026-11-29_AM.json"
    pure_gmail_formal.write_text(
        json.dumps(
            {
                "ok": True,
                "status": "emails_fetched",
                "date": "2026-11-29",
                "period": "AM",
                "emails": [{"id": "pure-gmail-keep-me", "from": "a@gs.com", "body": "PURE_GMAIL"}],
            }
        ),
        encoding="utf-8",
    )
    leftover_cand = cli.DIGEST_OUTPUT_DIR / ".digest_2026-11-29_AM.json.candidate.2026-11-29_AM_cand_old.111.tmp"
    leftover_cand.write_text(
        json.dumps(
            {
                "ok": True,
                "status": "emails_fetched",
                "date": "2026-11-29",
                "period": "AM",
                "mail_commit": {"ingest_backend": "legacy_gws_plus_feishu_public", "batch_id": "2026-11-29_AM_cand_old"},
                "emails": [{"id": "cand-must-not-overwrite", "from": "b@gs.com", "body": "CAND"}],
            }
        ),
        encoding="utf-8",
    )

    # Case 2: Formal file holds older committed v1, disk has BOTH v1 and v2 candidates -> promote v2 & clean BOTH!
    pm_formal = cli.DIGEST_OUTPUT_DIR / "digest_2026-11-29_PM.json"
    pm_formal.write_text(
        json.dumps(
            {
                "ok": True,
                "status": "emails_fetched",
                "date": "2026-11-29",
                "period": "PM",
                "mail_commit": {"ingest_backend": "legacy_gws_plus_feishu_public", "batch_id": "2026-11-29_PM_batch_v1"},
                "emails": [{"id": "pm-v1", "from": "a@gs.com", "body": "V1"}],
            }
        ),
        encoding="utf-8",
    )
    pm_cand_v1 = cli.DIGEST_OUTPUT_DIR / ".digest_2026-11-29_PM.json.candidate.2026-11-29_PM_batch_v1.100.tmp"
    pm_cand_v1.write_text(pm_formal.read_text(encoding="utf-8"), encoding="utf-8")
    pm_cand_v2 = cli.DIGEST_OUTPUT_DIR / ".digest_2026-11-29_PM.json.candidate.2026-11-29_PM_batch_v2.101.tmp"
    pm_cand_v2.write_text(
        json.dumps(
            {
                "ok": True,
                "status": "emails_fetched",
                "date": "2026-11-29",
                "period": "PM",
                "mail_commit": {"ingest_backend": "legacy_gws_plus_feishu_public", "batch_id": "2026-11-29_PM_batch_v2"},
                "emails": [{"id": "pm-v1", "from": "a@gs.com", "body": "V1"}, {"id": "pm-v2", "from": "b@gs.com", "body": "V2"}],
            }
        ),
        encoding="utf-8",
    )

    # Case 3: Undecodable formal file without a committed backup -> never overwritten; candidate kept.
    corrupt_formal = cli.DIGEST_OUTPUT_DIR / "digest_2026-11-28_AM.json"
    corrupt_formal.write_text("{not-valid-json", encoding="utf-8")
    corrupt_cand = cli.DIGEST_OUTPUT_DIR / ".digest_2026-11-28_AM.json.candidate.2026-11-28_AM_corrupt_recover.102.tmp"
    corrupt_cand.write_text(
        json.dumps(
            {
                "ok": True,
                "status": "emails_fetched",
                "date": "2026-11-28",
                "period": "AM",
                "mail_commit": {"ingest_backend": "legacy_gws_plus_feishu_public", "batch_id": "2026-11-28_AM_corrupt_recover"},
                "emails": [{"id": "recovered-from-corrupt", "from": "c@gs.com", "body": "RECOVERED"}],
            }
        ),
        encoding="utf-8",
    )

    # Run host-side recovery first on pure Gmail -> MUST NOT overwrite
    prep_cfg = mdi.PrepareConfig(
        state_root=tmp_path / "st",
        skill_dir=tmp_path / "skills" / "market-digest",
        tmtb_script=tmp_path / "tmtb.py",
        digest_output_dir=cli.DIGEST_OUTPUT_DIR,
        tmtb_output_dir=tmp_path / "tmtb_out",
        python_executable=Path(sys.executable),
        repo_root=REPO_ROOT,
    )
    assert mdi._recover_committed_candidate_for_date(prep_cfg, "2026-11-29", "AM") is False
    assert [e["id"] for e in json.loads(pure_gmail_formal.read_text(encoding="utf-8"))["emails"]] == ["pure-gmail-keep-me"]

    # Run CLI-side recovery across the whole output dir
    cli._recover_committed_candidate_snapshots(pure_gmail_formal, vec_conn)

    # Pure Gmail formal snapshot MUST stay untouched!
    assert [e["id"] for e in json.loads(pure_gmail_formal.read_text(encoding="utf-8"))["emails"]] == ["pure-gmail-keep-me"]
    # Older formal PM snapshot MUST be upgraded to v2 and BOTH used/older candidates deleted!
    assert [e["id"] for e in json.loads(pm_formal.read_text(encoding="utf-8"))["emails"]] == ["pm-v1", "pm-v2"]
    assert not pm_cand_v1.exists() and not pm_cand_v2.exists()
    # Undecodable formal file MUST stay as it is, and its candidate stays for a later recovery.
    assert corrupt_formal.read_text(encoding="utf-8") == "{not-valid-json"
    assert corrupt_cand.exists()
    vec_conn.close()


# ---------------------------------------------------------------------------
# 10. Pre-Cutover Fixes Round 3 Regression & Main-Branch Parity Tests
# ---------------------------------------------------------------------------


# Exact SHA-256 digests of the production main-branch (`6febbb81f`) source files used for
# byte-for-byte parity tests. The loader extracts directly via `git show 6febbb81f:<path>`
# (and only when `6febbb81f` has not yet been fetched into a pre-merge lane clone, its
# immutable D9 integration ancestor SHA `36d00bd4461bdb6df86fd26fea8890064b17617d`, NEVER
# any movable branch/remote ref), then strictly verifies the exact SHA-256 digest and FAILS
# (never skips) if unavailable or mismatched.
# The byte-for-byte parity tests against main (`6febbb81f`) are a pre-merge cutover check for this
# lane: they need full git history (CI checks out a single commit) and they intentionally compare
# against a fixed historical commit, so later legitimate edits on main would trip them. Run them
# explicitly with DALTON_MAIL_PARITY_CHECK=1 in a full clone before merging this lane.
_requires_mail_parity_opt_in = pytest.mark.skipif(
    os.environ.get("DALTON_MAIL_PARITY_CHECK") != "1",
    reason="pre-merge parity check; set DALTON_MAIL_PARITY_CHECK=1 in a full clone to run",
)
_PINNED_MAIN_COMMIT = "6febbb81f"
_PINNED_MAIN_IMMUTABLE_COMMITS = (
    _PINNED_MAIN_COMMIT,
    "36d00bd4461bdb6df86fd26fea8890064b17617d",
)
_PINNED_MAIN_FILE_SHA256: dict[str, str] = {
    "src/dalton/tools/market_digest_tools.py": "19801b7bb07adbff0830c12fc0e08859cf6502edd8204e371e9f8395aaaa8599",
    "scripts/dalton/market_digest_inputs.py": "db12182e9e0544b1195a8057f444f68744fbda55bf663f0f68b64323a3e77ab5",
    "scripts/dalton/research_runtime/skills/market-digest/scripts/market_digest_cli.py": "50d5bfaa498ac4e08af67d4b890a81a6f4ec44fe27a6c55a0419e09bddf6cdd3",
    "scripts/dalton/research_runtime/scripts/funda_ai.py": "f761cef3c61506e6ab4a9319dcf420949b5562202de8e0493aaaa8cef23dbd63",
    "scripts/dalton/research_runtime/scripts/research_images.py": "e7c0079aaa60d31af53e54d05c4771e8a15201f7fe85bf6cbe160823ff5ba429",
    "scripts/dalton/research_runtime/scripts/research_image_ingest.py": "cda13c084840c40fdb7676e574f3582e848424b44c5ecf76128e603fc5f08d3f",
    "scripts/dalton/research_runtime/scripts/tmtb_alphaengine_sync.py": "a98cc710409f35a26cf1a18025cd59457bbffde4dc58d577c3be5b5fac1d3ca0",
}


def _resolve_pinned_main_commit(
    commits: tuple[str, ...] = _PINNED_MAIN_IMMUTABLE_COMMITS,
) -> str:
    """Resolve an immutable pinned commit SHA for main-branch parity tests; FAIL if unavailable."""
    import subprocess

    for sha in commits:
        chk = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
        )
        if chk.returncode == 0:
            return sha
    raise AssertionError(
        f"Pinned main-branch commit(s) {commits} not available in git object store; "
        "parity test MUST fail rather than skip or fall back to movable git refs."
    )


def _load_git_ref_module(
    ref: str,
    rel_path: str,
    tmp_dir: Path,
    mod_name: str,
    *,
    expected_sha256: str | None = None,
) -> Any:
    """Load a Python module from a pinned git commit into a temporary file and verify its SHA-256."""
    import hashlib
    import subprocess

    exp_hash = expected_sha256 if expected_sha256 is not None else _PINNED_MAIN_FILE_SHA256.get(rel_path)
    assert exp_hash, f"Missing pinned SHA-256 expectation for parity target {rel_path}"

    proc = subprocess.run(
        ["git", "show", f"{ref}:{rel_path}"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"git show {ref}:{rel_path} failed (rc={proc.returncode}); "
            "parity test MUST fail rather than skip or fall back to movable git refs."
        )
    raw_bytes = proc.stdout
    actual_sha = hashlib.sha256(raw_bytes).hexdigest()
    assert actual_sha == exp_hash, (
        f"Pinned source SHA-256 mismatch for {ref}:{rel_path}: "
        f"expected {exp_hash}, got {actual_sha}"
    )
    dst = tmp_dir / f"{mod_name}.py"
    dst.write_bytes(raw_bytes)
    return _load_module(mod_name, dst)


@_requires_mail_parity_opt_in
@pytest.mark.asyncio
async def test_r3_legacy_gws_matches_main_branch_call_sequence_and_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3 Mode 1 (legacy_gws) main-branch parity test:
    Directly compares current HEAD against pinned main-branch (`6febbb81f`) source verified by SHA-256 for:
    1. `src/dalton/tools/market_digest_tools.py`
    2. `scripts/dalton/market_digest_inputs.py`
    3. `scripts/dalton/research_runtime/skills/market-digest/scripts/market_digest_cli.py`
    Verifies identical call sequence and identical outputs, with ZERO Feishu token calls,
    ZERO candidate recovery/promotion (even when corrupt UTF-8 candidate files exist on disk),
    and ZERO reads/writes of Feishu state or `ingested_mail_dedupe`.
    """
    from datetime import timezone as _tz
    from io import StringIO

    from src.dalton.tools import market_digest_tools as md_tools_head

    base_ref = _resolve_pinned_main_commit()

    base_dir = tmp_path / "base_mods"
    base_dir.mkdir(parents=True)
    md_tools_base = _load_git_ref_module(
        base_ref, "src/dalton/tools/market_digest_tools.py", base_dir, "md_tools_base_r3"
    )
    mdi_base = _load_git_ref_module(
        base_ref, "scripts/dalton/market_digest_inputs.py", base_dir, "mdi_base_r3"
    )
    cli_base = _load_git_ref_module(
        base_ref,
        "scripts/dalton/research_runtime/skills/market-digest/scripts/market_digest_cli.py",
        base_dir,
        "cli_base_r3",
    )
    mdi_head = _load_module("mdi_head_r3", SCRIPTS_DIR / "market_digest_inputs.py")
    cli_head = _load_module("cli_head_r3", MD_CLI_PATH)

    monkeypatch.setenv("DALTON_MAIL_INGEST_BACKEND", "legacy_gws")
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    # --- 1. market_digest_tools.py parity ---
    owner_id = str(uuid.uuid4())
    exec_id = str(uuid.uuid4())
    ident = _sample_owner_identity(owner_id, exec_id)
    monkeypatch.setenv("DALTON_MARKET_DIGEST_OWNER_ID", owner_id)
    fixed_attempt_hex = "a" * 32

    async def _run_tools_variant(mod: Any) -> tuple[list[tuple[str, dict[str, Any]]], dict[str, Any]]:
        calls: list[tuple[str, dict[str, Any]]] = []

        async def _fake_post(path: str, body: Mapping[str, Any], timeout: float) -> tuple[int, dict[str, Any]]:
            _ = timeout
            calls.append((path, dict(body)))
            return 200, {
                "ok": True,
                "usable": True,
                "preparation_status": "ready",
                "period": "AM",
                "started_hkt_date": "2026-11-29",
                "authoritative_date": "2026-11-29",
                "execution_id": fixed_attempt_hex,
                "automation_execution_id": exec_id,
                "batch_id": "AM/2026-11-29",
                "hashes": {"input_sha256": "b" * 64},
            }

        tool_fn = mod.create_market_digest_tools()[0]
        ctx_patches = [
            patch.object(mod, "extract_automation_turn_identity", create_autospec(mod.extract_automation_turn_identity, return_value=ident)),
            patch.object(mod, "is_internal_or_admin", create_autospec(mod.is_internal_or_admin, return_value=True)),
            patch.object(
                mod,
                "authorize_market_digest_execution",
                create_autospec(mod.authorize_market_digest_execution, return_value={"ok": True}),
            ),
            patch.object(mod, "_post_json", create_autospec(mod._post_json, side_effect=_fake_post)),
        ]
        if hasattr(mod, "build_market_digest_mail_bundle"):
            ctx_patches.append(
                patch.object(
                    mod,
                    "build_market_digest_mail_bundle",
                    create_autospec(
                        mod.build_market_digest_mail_bundle,
                        side_effect=AssertionError("legacy_gws must never request Feishu mail bundle"),
                    ),
                )
            )
        from contextlib import ExitStack

        with ExitStack() as stack:
            for p in ctx_patches:
                stack.enter_context(p)
            raw_out = await tool_fn.ainvoke({"period": "AM", "action": "prepare"}, config={"configurable": {}})
        return calls, json.loads(raw_out)

    base_tool_calls, base_tool_out = await _run_tools_variant(md_tools_base)
    head_tool_calls, head_tool_out = await _run_tools_variant(md_tools_head)
    assert head_tool_calls == base_tool_calls == [
        ("/internal/market-digest/prepare", {"period": "AM", "automation_execution_id": exec_id})
    ]
    assert head_tool_out == base_tool_out

    # --- 2. market_digest_inputs.py parity ---
    now_hkt = datetime(2026, 11, 29, 9, 0, tzinfo=_tz(timedelta(hours=8)))

    def _run_mdi_variant(mod: Any, label: str) -> tuple[list[tuple[list[str], bytes | None]], dict[str, Any]]:
        root = tmp_path / f"mdi_{label}"
        skill_dir = root / "skills" / "market-digest"
        (skill_dir / "scripts").mkdir(parents=True)
        (skill_dir / "scripts" / "market_digest_cli.py").write_text("# stub\n", encoding="utf-8")
        out_dir = skill_dir / "output"
        out_dir.mkdir(parents=True)
        tmtb_out = root / "tmtb_out"
        tmtb_out.mkdir(parents=True)
        tmtb_script = root / "tmtb.py"
        tmtb_script.write_text("# stub\n", encoding="utf-8")
        # Plant a corrupt invalid-UTF-8 candidate file; legacy_gws MUST NOT touch or fail on it!
        (out_dir / ".digest_2026-11-29_AM.json.candidate.bad.999.tmp").write_bytes(b"\xff\xfe{broken")

        cfg = mod.PrepareConfig(
            state_root=root / "state",
            skill_dir=skill_dir,
            tmtb_script=tmtb_script,
            python_executable=Path(sys.executable),
            repo_root=REPO_ROOT,
            digest_output_dir=out_dir,
            tmtb_output_dir=tmtb_out,
        )
        invoked: list[tuple[list[str], bytes | None]] = []

        def _fake_runner(
            argv: list[str],
            env: Mapping[str, str],
            *,
            timeout_seconds: float,
            stdout_limit_bytes: int,
            stderr_limit_bytes: int,
            on_spawn: Any = None,
            input_bytes: bytes | None = None,
        ) -> Any:
            _ = (env, timeout_seconds, stdout_limit_bytes, stderr_limit_bytes)
            if on_spawn:
                on_spawn(999991)
            rel_argv = [Path(a).name if i < 2 else a for i, a in enumerate(argv)]
            invoked.append((rel_argv, input_bytes))
            if "market_digest_cli.py" in argv[1]:
                snap = out_dir / "digest_2026-11-29_AM.json"
                snap.write_text(
                    json.dumps(
                        {
                            "ok": True,
                            "status": "emails_fetched",
                            "date": "2026-11-29",
                            "period": "AM",
                            "emails": [{"id": "g-parity-1", "from": "analyst@gs.com", "subject": "Parity", "date": "2026-11-29", "body": "BODY"}],
                        }
                    ),
                    encoding="utf-8",
                )
                return mod.ChildResult(
                    returncode=0,
                    stdout=json.dumps(
                        {
                            "ok": True,
                            "status": "emails_fetched",
                            "date": "2026-11-29",
                            "period": "AM",
                            "count": 1,
                            "output_file": str(snap),
                        }
                    ),
                    stdout_truncated=False,
                    stderr_byte_count=0,
                    stderr_truncated=False,
                    timed_out=False,
                    pid=999991,
                    still_running=False,
                )
            tmtb_snap = tmtb_out / "tmtb_2026-11-29_AM.json"
            tmtb_snap.write_text(json.dumps({"ok": True, "docs": [], "date": "2026-11-29", "period": "AM"}), encoding="utf-8")
            return mod.ChildResult(
                returncode=0,
                stdout=json.dumps({"ok": True, "status": "no_new_docs", "date": "2026-11-29", "period": "AM"}),
                stdout_truncated=False,
                stderr_byte_count=0,
                stderr_truncated=False,
                timed_out=False,
                pid=999992,
                still_running=False,
            )

        res = mod.prepare_execution_inputs(
            cfg,
            "AM",
            exec_id,
            now=now_hkt,
            runner=_fake_runner,
            env_builder=lambda *a, **kw: {},
        )
        norm_res = dict(res)
        norm_res.pop("execution_id", None)
        return invoked, norm_res

    base_mdi_calls, base_mdi_out = _run_mdi_variant(mdi_base, "base")
    head_mdi_calls, head_mdi_out = _run_mdi_variant(mdi_head, "head")
    assert head_mdi_calls == base_mdi_calls
    assert head_mdi_out == base_mdi_out
    assert "--mail-proxy-stdin" not in head_mdi_calls[0][0]
    assert head_mdi_calls[0][1] is None

    # --- 3. market_digest_cli.py parity ---
    today_hkt = datetime.now(_tz(timedelta(hours=8))).strftime("%Y-%m-%d")

    def _run_cli_variant(mod: Any, label: str) -> tuple[list[str], dict[str, Any], dict[str, Any]]:
        home = tmp_path / f"cli_{label}"
        out_dir = home / "skills" / "market-digest" / "output"
        out_dir.mkdir(parents=True)
        mod.DATA_ROOT = home
        mod.WORKSPACE = home
        mod.DB_PATH = home / "skills" / "market-digest" / "vectors.db"
        mod.DIGEST_OUTPUT_DIR = out_dir
        # Plant a corrupt UTF-8 candidate file — legacy_gws MUST ignore it completely!
        bad_cand = out_dir / f".digest_{today_hkt}_AM.json.candidate.corrupt.123.tmp"
        bad_cand.write_bytes(b"\xff\xfe{invalid")

        seq: list[str] = []
        sample_mail = {
            "id": "gmail-parity-99",
            "from": "analyst@gs.com",
            "subject": "Parity Research Note",
            "date": today_hkt,
            "body": "PARITY_BODY_EXACT_MATCH",
            "_mime_payload": {"payload": {"headers": [{"name": "Message-ID", "value": "<parity-99@gs.com>"}]}},
        }
        cfg = {
            "gmail": {"label_id": "LBL_PROCESSED"},
            "email_sources": {"domains": ["gs.com"], "priority_senders": ["analyst"]},
            "embedding": {"model": "gemini-embedding-2-preview"},
            "_fetch_coverage": {"more_unfetched": False, "pages": 1, "listed": 1},
        }
        buf = StringIO()

        def _fetch(c: Any) -> list[dict[str, Any]]:
            seq.append("fetch_new_emails")
            return [dict(sample_mail)]

        def _funda(es: Any, c: Any) -> dict[str, Any]:
            seq.append("ingest_funda_emails")
            return {"received": 0, "status": "ok"}

        def _qimg(e: Any, d: str) -> dict[str, str]:
            seq.append("queue_email_images")
            return {"status": "no_images"}

        def _idx(es: Any, d: str, c: Any) -> int:
            seq.append("index_raw_emails")
            return 2

        def _lbl(ids: list[str], lid: str) -> None:
            seq.append(f"label_emails:{','.join(ids)}:{lid}")

        def _pimg(*a: Any, **kw: Any) -> dict[str, Any]:
            seq.append(f"process_image_queue:args={len(a)},kw={sorted(kw)}")
            return {"ok": True, "status": "ok", "indexed": 0}

        from contextlib import ExitStack

        with ExitStack() as stack:
            stack.enter_context(patch.object(mod, "JSON_MODE", True))
            stack.enter_context(patch.object(mod, "fetch_new_emails", create_autospec(mod.fetch_new_emails, side_effect=_fetch)))
            stack.enter_context(patch.object(mod, "ingest_funda_emails", create_autospec(mod.ingest_funda_emails, side_effect=_funda)))
            stack.enter_context(patch.object(mod, "queue_email_images", create_autospec(mod.queue_email_images, side_effect=_qimg)))
            stack.enter_context(patch.object(mod, "index_raw_emails", create_autospec(mod.index_raw_emails, side_effect=_idx)))
            stack.enter_context(patch.object(mod, "label_emails", create_autospec(mod.label_emails, side_effect=_lbl)))
            stack.enter_context(patch.object(mod, "process_image_queue", create_autospec(mod.process_image_queue, side_effect=_pimg)))
            stack.enter_context(patch.object(mod, "output", side_effect=lambda d: buf.write(json.dumps(d))))
            if hasattr(mod, "feishu_ingest_helpers"):
                stack.enter_context(
                    patch.object(
                        mod,
                        "feishu_ingest_helpers",
                        side_effect=AssertionError("legacy_gws must never load feishu_mail_ingest"),
                    )
                )
            if hasattr(mod, "init_db"):
                stack.enter_context(
                    patch.object(
                        mod,
                        "init_db",
                        side_effect=AssertionError("legacy_gws must not open vectors.db outside index_raw_emails"),
                    )
                )
            mod.cmd_digest(SimpleNamespace(period="AM", mail_proxy_stdin=False), cfg)

        out_doc = json.loads(buf.getvalue())
        snap_doc = json.loads((out_dir / f"digest_{today_hkt}_AM.json").read_text(encoding="utf-8"))
        # Normalize output_file path for cross-dir equality
        out_doc["output_file"] = Path(out_doc["output_file"]).name
        # Corrupt candidate file was never touched or promoted; no .last_committed.json created
        assert bad_cand.exists()
        assert not (out_dir / f".digest_{today_hkt}_AM.json.last_committed.json").exists()
        return seq, out_doc, snap_doc

    base_seq, base_out, base_snap = _run_cli_variant(cli_base, "base")
    head_seq, head_out, head_snap = _run_cli_variant(cli_head, "head")
    assert head_seq == base_seq
    assert head_out == base_out
    assert head_snap == base_snap

    # --- 4. Real image queue processing parity (Codex line 12): NO `paused` field in legacy_gws
    #     and leftover Feishu image queue jobs are NEVER read or modified in legacy_gws! ---
    img_base_mod = _load_git_ref_module(
        base_ref, "scripts/dalton/research_runtime/scripts/research_image_ingest.py", base_dir, "img_ingest_base_r3"
    )
    img_head_mod = _load_module("test_img_ingest_head", RUNTIME_SCRIPTS_DIR / "research_image_ingest.py")
    import research_images as _rimg
    import numpy as _np

    def _run_real_image_parity(cli_mod: Any, img_mod: Any, label: str, *, plant_feishu_job: bool = False) -> tuple[dict[str, Any], Path | None]:
        home = tmp_path / f"cli_img_{label}"
        out_dir = home / "skills" / "market-digest" / "output"
        out_dir.mkdir(parents=True)
        cli_mod.DATA_ROOT = home
        cli_mod.WORKSPACE = home
        cli_mod.DB_PATH = home / "skills" / "market-digest" / "vectors.db"
        cli_mod.DIGEST_OUTPUT_DIR = out_dir
        store = _rimg.ImageStore(home)
        store.embed = create_autospec(store.embed, side_effect=lambda *_a, **_kw: _np.ones(_rimg.DIMS, dtype=_np.float32))
        feishu_job_path: Path | None = None
        if plant_feishu_job:
            enq_f = _rimg.enqueue(
                "sales-notes",
                "feishu:user:leftover-1",
                "feishu",
                {
                    "mime_payload": {"payload": {"mimeType": "text/plain", "headers": [], "body": {}}},
                    "mailbox_key": "user",
                    "feishu_message_id": "leftover-1",
                    "attachments": [{"id": "att-leftover", "filename": "x.png", "mime_type": "image/png", "cid": ""}],
                },
                {"title": "Leftover Feishu", "date": today_hkt, "original_source": "gs@gs.com"},
                root=home,
            )
            feishu_job_path = home / "state" / "research-images" / "queue" / f"{enq_f['job']}.json"

        def _inproc_drain(source: str | None = None, **kw: Any) -> dict[str, Any]:
            if kw.get("legacy_gmail_only"):
                return img_mod.process(store, source=source, legacy_gmail_only=True)
            return img_mod.process(store, source=source)

        helper_stub = SimpleNamespace(
            drain=_inproc_drain,
            atomic_json=_rimg.atomic_json,
            enqueue=_rimg.enqueue,
        )
        cfg_img = {
            "gmail": {"label_id": "LBL_PROCESSED"},
            "email_sources": {"domains": ["gs.com"], "priority_senders": []},
            "embedding": {"model": "gemini-embedding-2-preview"},
            "_fetch_coverage": {"more_unfetched": False, "pages": 1, "listed": 0},
        }
        buf_img = StringIO()
        with (
            patch.object(cli_mod, "JSON_MODE", True),
            patch.object(cli_mod, "image_helpers", return_value=helper_stub),
            patch.object(cli_mod, "fetch_new_emails", create_autospec(cli_mod.fetch_new_emails, return_value=[])),
            patch.object(cli_mod, "ingest_funda_emails", create_autospec(cli_mod.ingest_funda_emails, return_value={"received": 0, "status": "ok"})),
            patch.object(cli_mod, "output", side_effect=lambda d: buf_img.write(json.dumps(d))),
        ):
            cli_mod.cmd_digest(SimpleNamespace(period="AM", mail_proxy_stdin=False), cfg_img)
        return json.loads(buf_img.getvalue()), feishu_job_path

    base_img_out, _ = _run_real_image_parity(cli_base, img_base_mod, "base_empty")
    head_img_out, _ = _run_real_image_parity(cli_head, img_head_mod, "head_empty")
    assert head_img_out == base_img_out
    assert "paused" not in head_img_out["image_ingestion"]["sources"]["sales-notes"]
    assert "paused" not in head_img_out["image_ingestion"]["sources"]["funda-ai"]

    # With a leftover Feishu job in queue/, legacy_gws MUST NOT read/modify it and output stays identical to main!
    head_leftover_out, leftover_path = _run_real_image_parity(
        cli_head, img_head_mod, "head_with_leftover_feishu", plant_feishu_job=True
    )
    assert leftover_path is not None and leftover_path.is_file()
    leftover_doc = json.loads(leftover_path.read_text(encoding="utf-8"))
    assert leftover_doc["attempts"] == 0
    assert leftover_doc["results"] == {}
    assert leftover_doc["status"] == "queued"
    assert head_leftover_out == base_img_out
    assert "paused" not in head_leftover_out["image_ingestion"]["sources"]["sales-notes"]


@pytest.mark.asyncio
async def test_r3_shadow_modes_gmail_first_deadline_and_persisted_failure_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3 Mode 2 (`shadow_compare` / `shadow_compare_user_only`):
    1. `market_digest_tools.py` in shadow modes does NOT call `reuse_only=True`.
    2. `market_digest_cli.py` writes and finalizes the formal Gmail snapshot FIRST, BEFORE
       running the Feishu shadow scan, and NEVER touches formal snapshots or `ingested_mail_dedupe`.
    3. Shadow scan enforces a configurable overall deadline (default 120s), counting expired
       page-token retries and slow message fetches, turning timeout into `shadow_scan_timeout`
       while formal Gmail digest succeeds untouched.
    4. When shadow scan fails AND shadow report write ALSO fails (read-only report dir), the host
       persists BOTH failure reasons in the shift state (`attempt["shadow_compare"]` + `status_inputs`),
       while formal Gmail digest & TMTB still succeed (`ok=True, usable=True`).
    """
    from datetime import timezone as _tz
    from io import StringIO
    import time as _time

    from src.dalton.tools import market_digest_tools as md_tools

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    cli = _load_module("test_cli_r3_shadow", MD_CLI_PATH)
    mdi = _load_module("test_mdi_r3_shadow", SCRIPTS_DIR / "market_digest_inputs.py")
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fmi = cli.feishu_ingest_helpers()
    today_hkt = datetime.now(_tz(timedelta(hours=8))).strftime("%Y-%m-%d")

    # 1. Verify default shadow deadline is 120s and configurable
    assert cli._feishu_shadow_scan_timeout_seconds({}) == 120.0
    assert cli._feishu_shadow_scan_timeout_seconds({"feishu_mail": {"shadow_scan_timeout_seconds": 45}}) == 45.0

    # 2. Verify market_digest_tools.py skips reuse_only AND calls Gmail prepare BEFORE Feishu token
    #    acquisition in both shadow_compare & shadow_compare_user_only!
    owner_id = str(uuid.uuid4())
    monkeypatch.setenv("DALTON_MARKET_DIGEST_OWNER_ID", owner_id)
    for backend_name in ("shadow_compare", "shadow_compare_user_only"):
        monkeypatch.setenv("DALTON_MAIL_INGEST_BACKEND", backend_name)
        exec_id = str(uuid.uuid4())
        ident = _sample_owner_identity(owner_id, exec_id)
        posted_calls: list[tuple[str, dict[str, Any]]] = []
        call_order: list[str] = []

        async def _fake_post(path: str, body: Mapping[str, Any], timeout: float) -> tuple[int, dict[str, Any]]:
            _ = timeout
            call_order.append(f"post:{path}")
            posted_calls.append((path, dict(body)))
            if path == "/internal/market-digest/shadow-compare":
                return 200, {"ok": True, "shadow_compare": {"ok": False, "failed": True}}
            return 200, {
                "ok": True,
                "usable": True,
                "preparation_status": "ready",
                "period": "AM",
                "started_hkt_date": today_hkt,
                "authoritative_date": today_hkt,
                "execution_id": "c" * 32,
                "automation_execution_id": exec_id,
                "batch_id": f"AM/{today_hkt}",
                "hashes": {"input_sha256": "d" * 64},
            }

        async def _fail_bundle(*a: Any, **kw: Any) -> Any:
            _ = (a, kw)
            call_order.append("build_mail_bundle")
            raise md_mail.MailExchangeError("owner_disconnected", "Disconnected")

        tool_fn = md_tools.create_market_digest_tools()[0]
        with (
            patch.object(md_tools, "extract_automation_turn_identity", create_autospec(md_tools.extract_automation_turn_identity, return_value=ident)),
            patch.object(md_tools, "is_internal_or_admin", create_autospec(md_tools.is_internal_or_admin, return_value=True)),
            patch.object(
                md_tools,
                "authorize_market_digest_execution",
                create_autospec(md_tools.authorize_market_digest_execution, return_value={"ok": True}),
            ),
            patch.object(
                md_tools,
                "build_market_digest_mail_bundle",
                create_autospec(md_tools.build_market_digest_mail_bundle, side_effect=_fail_bundle),
            ),
            patch.object(md_tools, "_post_json", create_autospec(md_tools._post_json, side_effect=_fake_post)),
        ):
            res_raw = await tool_fn.ainvoke({"period": "AM", "action": "prepare"}, config={"configurable": {}})
        assert json.loads(res_raw)["ok"] is True
        # Strict order: Gmail prepare FIRST -> Feishu token acquisition SECOND -> isolated shadow-compare THIRD!
        assert call_order == [
            "post:/internal/market-digest/prepare",
            "build_mail_bundle",
            "post:/internal/market-digest/shadow-compare",
        ]
        assert len(posted_calls) == 2
        assert posted_calls[0][1] == {"period": "AM", "automation_execution_id": exec_id}
        assert "shadow_backend" not in posted_calls[0][1]
        assert "shadow_failure" not in posted_calls[0][1]
        assert "mail_bundle" not in posted_calls[0][1]
        assert posted_calls[1][1]["shadow_failure"]["ingest_backend"] == backend_name

    # 3. Verify Gmail formal `cmd_digest` outputs & finishes BEFORE isolated `cmd_shadow_compare` runs,
    #    AND expired page-token retries count toward the configurable shadow scan deadline -> `shadow_scan_timeout`!
    formal_snap = cli.DIGEST_OUTPUT_DIR / f"digest_{today_hkt}_AM.json"
    gmail_item = {
        "id": "gmail-before-shadow-1",
        "from": "analyst@gs.com",
        "subject": "Gmail Formal First",
        "date": today_hkt,
        "body": "FORMAL_GMAIL_WRITTEN_BEFORE_SHADOW",
        "_mime_payload": {"payload": {"headers": [{"name": "Message-ID", "value": "<before-shadow@gs.com>"}]}},
    }
    formal_snapshot_existed_before_shadow = False

    fake_proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    fake_proxy.production_source = "legacy_gws"
    fake_proxy.shadow_source = "user_only"
    fake_proxy.ingest_backend = "shadow_compare_user_only"
    fake_proxy.execution_id = "exec-shadow-timeout"
    fake_proxy._deadline_monotonic = None

    def _expired_token_slow(*a: Any, **kw: Any) -> dict[str, Any]:
        nonlocal formal_snapshot_existed_before_shadow
        if formal_snap.is_file():
            doc_now = json.loads(formal_snap.read_text(encoding="utf-8"))
            if [e["id"] for e in doc_now.get("emails", [])] == ["gmail-before-shadow-1"] and "image_ingestion" in doc_now:
                formal_snapshot_existed_before_shadow = True
        _time.sleep(0.03)
        return {"_expired_page_token": True, "items": [], "has_more": False}

    fake_proxy.list_messages.side_effect = _expired_token_slow
    desc = {
        "uds_socket_path": "/tmp/unused_shadow.sock",
        "shared_secret": "sec",
        "mode": "user_only",
        "run_mode": "shadow",
        "production_source": "legacy_gws",
        "shadow_source": "user_only",
        "ingest_backend": "shadow_compare_user_only",
        "execution_id": "exec-shadow-timeout",
    }
    cfg_timeout = {
        "gmail": {"label_id": "LBL_PROCESSED"},
        "email_sources": {"domains": ["gs.com"], "priority_senders": []},
        "embedding": {"model": "gemini-embedding-2-preview"},
        "feishu_mail": {"shadow_scan_timeout_seconds": 0.05},
        "_fetch_coverage": {"more_unfetched": False, "pages": 1, "listed": 1, "failed_reads": 0},
    }
    buf_t = StringIO()
    labeled_t: list[str] = []
    with (
        patch.object(cli, "JSON_MODE", True),
        patch.object(cli, "fetch_new_emails", create_autospec(cli.fetch_new_emails, return_value=[gmail_item])),
        patch.object(cli, "label_emails", create_autospec(cli.label_emails, side_effect=lambda ids, _l: labeled_t.extend(ids))),
        patch.object(cli, "index_raw_emails", create_autospec(cli.index_raw_emails, return_value=1)),
        patch.object(cli, "queue_email_images", create_autospec(cli.queue_email_images, return_value=None)),
        patch.object(cli, "process_image_queue", create_autospec(cli.process_image_queue, return_value={"status": "done"})),
        patch.object(cli, "ingest_funda_emails", create_autospec(cli.ingest_funda_emails, return_value={"received": 0, "status": "ok"})),
        patch.object(cli, "output", side_effect=lambda d: buf_t.write(json.dumps(d))),
    ):
        cli.cmd_digest(
            SimpleNamespace(period="AM", mail_proxy_stdin=False),
            cfg_timeout,
        )

    out_t = json.loads(buf_t.getvalue())
    assert out_t["ok"] is True
    assert out_t["status"] == "emails_fetched"
    assert labeled_t == ["gmail-before-shadow-1"]
    assert "shadow_compare" not in out_t

    import base64 as _b64_r3

    gmail_item_full_msg = {
        "id": "gmail-before-shadow-1",
        "payload": {
            "mimeType": "text/plain",
            "headers": [{"name": "Message-ID", "value": "<before-shadow@gs.com>"}],
            "body": {"data": _b64_r3.urlsafe_b64encode(b"FORMAL_GMAIL_WRITTEN_BEFORE_SHADOW").decode("ascii")},
        },
    }
    buf_t_shadow = StringIO()
    with (
        patch.object(sys, "stdin", StringIO(json.dumps(desc) + "\n")),
        patch.object(cli, "JSON_MODE", True),
        patch.object(cli, "gws_run", create_autospec(cli.gws_run, return_value=gmail_item_full_msg)),
        patch.object(fmi, "FeishuMailProxyClient", return_value=fake_proxy),
        patch.object(cli, "output", side_effect=lambda d: buf_t_shadow.write(json.dumps(d))),
    ):
        cli.cmd_shadow_compare(
            SimpleNamespace(period="AM", date=today_hkt, mail_proxy_stdin=True, formal_digest_file=str(formal_snap)),
            cfg_timeout,
        )

    out_t_shadow = json.loads(buf_t_shadow.getvalue())
    assert formal_snapshot_existed_before_shadow is True
    assert out_t_shadow["shadow_compare"]["ok"] is False
    assert out_t_shadow["shadow_compare"]["all_green"] is False
    assert out_t_shadow["shadow_compare"]["shadow_error"] == "shadow_scan_timeout"
    assert "shadow_scan_timeout" in out_t_shadow["shadow_compare"]["all_green_reasons"]
    # Shadow mode NEVER creates or writes ingested_mail_dedupe or mail_commit or shadow sqlite!
    assert not cli.DB_PATH.exists()
    assert not fmi.shadow_ledger_path(tmp_path).exists()
    assert "mail_commit" not in json.loads(formal_snap.read_text(encoding="utf-8"))

    # 3b. Slow per-message `get_message` also respects the overall shadow scan deadline -> `shadow_scan_timeout`!
    slow_msg_proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    slow_msg_proxy.production_source = "legacy_gws"
    slow_msg_proxy.shadow_source = "user_only"
    slow_msg_proxy.ingest_backend = "shadow_compare_user_only"
    slow_msg_proxy.execution_id = "exec-shadow-slow-get"
    slow_msg_proxy._deadline_monotonic = None
    slow_msg_proxy.list_messages.return_value = {"items": ["m1", "m2", "m3"], "has_more": False}

    def _slow_get(*a: Any, **kw: Any) -> dict[str, Any]:
        _time.sleep(0.06)
        return {"message_id": "m1", "internal_date": str(int(_time.time() * 1000)), "raw": ""}

    slow_msg_proxy.get_message.side_effect = _slow_get
    slow_summary, _slow_rep = cli._run_shadow_branch_safely(
        fmi=fmi,
        proxy=slow_msg_proxy,
        shadow_source="user_only",
        ingest_backend="shadow_compare_user_only",
        is_gmail_prod_shadow=True,
        shadow_failure_reason=None,
        config=cfg_timeout,
        date_str=today_hkt,
        period="AM",
        prod_compare_items=[],
        prod_coverage={"more_unfetched": False, "pages": 1, "listed": 0},
        execution_id="exec-shadow-slow-get",
    )
    assert slow_summary["ok"] is False
    assert slow_summary["all_green"] is False
    assert slow_summary["shadow_error"] == "shadow_scan_timeout"

    # 4. Shadow scan fails AND shadow report write ALSO fails -> host persists BOTH reasons in
    #    shift attempt state (`attempt["shadow_compare"]` + `status_inputs`), Gmail + TMTB still succeed!
    host_home = tmp_path / "host_shadow_fail_persist"
    skill_dir = host_home / "skills" / "market-digest"
    (skill_dir / "scripts").mkdir(parents=True)
    (skill_dir / "scripts" / "market_digest_cli.py").write_text("# stub\n", encoding="utf-8")
    digest_out = skill_dir / "output"
    digest_out.mkdir(parents=True)
    tmtb_out = host_home / "tmtb_out"
    tmtb_out.mkdir(parents=True)
    tmtb_script = host_home / "tmtb.py"
    tmtb_script.write_text("# stub\n", encoding="utf-8")
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(host_home))

    prep_cfg = mdi.PrepareConfig(
        state_root=host_home / "md_state",
        skill_dir=skill_dir,
        tmtb_script=tmtb_script,
        python_executable=Path(sys.executable),
        repo_root=REPO_ROOT,
        digest_output_dir=digest_out,
        tmtb_output_dir=tmtb_out,
    )
    now_hkt = datetime(2026, 11, 29, 9, 30, tzinfo=_tz(timedelta(hours=8)))
    exec_rw = str(uuid.uuid4())
    shadow_bundle = {
        "mode": "dual_feishu",
        "run_mode": "shadow",
        "production_source": "legacy_gws",
        "shadow_source": "dual_feishu",
        "ingest_backend": "shadow_compare",
        "mail_exchange_handle": "h.s",
        "user_mailbox": {"access_token": "u", "expires_at": int(now_hkt.timestamp()) + 3600, "mailbox_id": "me", "auth_epoch": 1, "token_generation": 1, "provider_account_id": "ou_1"},
        "public_mailbox": {"tenant_access_token": "t", "expires_at": int(now_hkt.timestamp()) + 3600, "mailbox_id": "pub@x.com"},
    }

    fake_uds_proxy = SimpleNamespace(is_revoked=False, stop=lambda: None)

    def _runner_scan_and_write_fail(
        argv: list[str],
        env: Mapping[str, str],
        *,
        timeout_seconds: float,
        stdout_limit_bytes: int,
        stderr_limit_bytes: int,
        on_spawn: Any = None,
        input_bytes: bytes | None = None,
    ) -> Any:
        _ = (env, timeout_seconds, stdout_limit_bytes, stderr_limit_bytes, input_bytes)
        if on_spawn:
            on_spawn(999993)
        if "market_digest_cli.py" in argv[1] and "shadow-compare" in argv:
            return mdi.ChildResult(
                returncode=0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "date": "2026-11-29",
                        "period": "AM",
                        "shadow_compare": {
                            "ok": False,
                            "all_green": False,
                            "shadow_error": "shadow_scan_failed:RuntimeError",
                            "all_green_reasons": [
                                "shadow_scan_failed:RuntimeError",
                                "shadow_report_write_failed:PermissionError",
                            ],
                            "report_written": False,
                            "report_write_error": "shadow_report_write_failed:PermissionError",
                        },
                    }
                ),
                stdout_truncated=False,
                stderr_byte_count=0,
                stderr_truncated=False,
                timed_out=False,
                pid=999995,
                still_running=False,
            )
        if "market_digest_cli.py" in argv[1]:
            snap = digest_out / "digest_2026-11-29_AM.json"
            snap.write_text(
                json.dumps(
                    {
                        "ok": True,
                        "status": "emails_fetched",
                        "date": "2026-11-29",
                        "period": "AM",
                        "emails": [{"id": "g-rw-1", "from": "a@gs.com", "subject": "S", "date": "2026-11-29", "body": "B"}],
                    }
                ),
                encoding="utf-8",
            )
            return mdi.ChildResult(
                returncode=0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "status": "emails_fetched",
                        "date": "2026-11-29",
                        "period": "AM",
                        "count": 1,
                        "output_file": str(snap),
                    }
                ),
                stdout_truncated=False,
                stderr_byte_count=0,
                stderr_truncated=False,
                timed_out=False,
                pid=999993,
                still_running=False,
            )
        t_snap = tmtb_out / "tmtb_2026-11-29_AM.json"
        t_snap.write_text(json.dumps({"ok": True, "docs": [], "date": "2026-11-29", "period": "AM"}), encoding="utf-8")
        return mdi.ChildResult(
            returncode=0,
            stdout=json.dumps({"ok": True, "status": "no_new_docs", "date": "2026-11-29", "period": "AM"}),
            stdout_truncated=False,
            stderr_byte_count=0,
            stderr_truncated=False,
            timed_out=False,
            pid=999994,
            still_running=False,
        )

    prep_res = mdi.prepare_execution_inputs(
        prep_cfg,
        "AM",
        exec_rw,
        now=now_hkt,
        runner=_runner_scan_and_write_fail,
        env_builder=lambda *a, **kw: {},
    )
    # Formal Gmail digest & TMTB succeeded cleanly with zero shadow work!
    assert prep_res["ok"] is True
    assert prep_res["usable"] is True
    attempt_path_rw = prep_cfg.state_root / "attempts" / "AM" / "2026-11-29.json"
    attempt_before_shadow = attempt_path_rw.read_bytes()

    with (
        patch.object(
            mdi,
            "_start_mail_uds_proxy",
            create_autospec(
                mdi._start_mail_uds_proxy,
                return_value=(fake_uds_proxy, b'{"uds_socket_path":"/tmp/x.sock"}\n'),
            ),
        ),
        patch.object(
            fmi,
            "write_shadow_compare_report",
            create_autospec(fmi.write_shadow_compare_report, side_effect=PermissionError("disk readonly")),
        ),
    ):
        sh_res = mdi.run_shadow_compare_inputs(
            prep_cfg,
            "AM",
            exec_rw,
            now=now_hkt,
            runner=_runner_scan_and_write_fail,
            env_builder=lambda *a, **kw: {},
            mail_bundle=shadow_bundle,
        )

    assert sh_res["ok"] is True
    # Formal attempt file was NEVER mutated; isolated shadow_state AND status_inputs durably persisted BOTH failure reasons!
    assert attempt_path_rw.read_bytes() == attempt_before_shadow
    shadow_state_disk = json.loads((prep_cfg.state_root / "shadow_state" / "AM" / "2026-11-29.json").read_text(encoding="utf-8"))
    sc_state = shadow_state_disk
    assert sc_state["failed"] is True
    assert sc_state["ok"] is False
    assert sc_state["all_green"] is False
    assert sc_state["reason"] == "shadow_scan_failed:RuntimeError"
    assert sc_state["report_written"] is False
    assert sc_state["report_write_error"] == "shadow_report_write_failed:PermissionError"
    assert "shadow_scan_failed:RuntimeError" in sc_state["all_green_reasons"]
    assert "shadow_report_write_failed:PermissionError" in sc_state["all_green_reasons"]
    st = mdi.status_inputs(prep_cfg.state_root, "AM", date="2026-11-29")
    assert st["shadow_compare"] == sc_state


def test_r3_rollback_from_revoked_feishu_attempt_to_legacy_gws_and_shadow_modes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3 (Codex line 11):
    When an earlier same-date/same-period Feishu production attempt ended `revoked` with no
    reusable snapshot, rolling back to:
    - `legacy_gws`
    - `shadow_compare` with failed token (`shadow_failure`)
    - `shadow_compare` with valid shadow `mail_bundle`
    MUST NOT be blocked by the old Feishu attempt and MUST NOT demand `mail_commit` on the
    fresh Gmail formal snapshot. Meanwhile, an ALREADY COMPLETED Feishu attempt is still reused.
    """
    from datetime import timezone as _tz

    mdi = _load_module("test_mdi_r3_rollback", SCRIPTS_DIR / "market_digest_inputs.py")
    now_hkt = datetime(2026, 11, 29, 9, 0, tzinfo=_tz(timedelta(hours=8)))

    def _make_cfg(sub: str) -> Any:
        root = tmp_path / sub
        skill_dir = root / "skills" / "market-digest"
        (skill_dir / "scripts").mkdir(parents=True)
        (skill_dir / "scripts" / "market_digest_cli.py").write_text("# stub\n", encoding="utf-8")
        digest_out = skill_dir / "output"
        digest_out.mkdir(parents=True)
        tmtb_out = root / "tmtb_out"
        tmtb_out.mkdir(parents=True)
        tmtb_script = root / "tmtb.py"
        tmtb_script.write_text("# stub\n", encoding="utf-8")
        return mdi.PrepareConfig(
            state_root=root / "state",
            skill_dir=skill_dir,
            tmtb_script=tmtb_script,
            python_executable=Path(sys.executable),
            repo_root=REPO_ROOT,
            digest_output_dir=digest_out,
            tmtb_output_dir=tmtb_out,
        )

    def _seed_revoked_feishu_attempt(cfg: Any) -> None:
        mdi._mkdir(cfg.state_root)
        att = mdi._new_attempt(cfg, "AM", "2026-11-29", now_hkt)
        att["mail_production_source"] = "feishu_user_only"
        mdi._mark_unresolved(att, "integration_epoch_revoked", outcome="revoked")
        mdi._persist(cfg.state_root, att)

    def _gmail_ok_runner(cfg: Any, seen_argvs: list[list[str]]) -> Any:
        def _run(
            argv: list[str],
            env: Mapping[str, str],
            *,
            timeout_seconds: float,
            stdout_limit_bytes: int,
            stderr_limit_bytes: int,
            on_spawn: Any = None,
            input_bytes: bytes | None = None,
        ) -> Any:
            _ = (env, timeout_seconds, stdout_limit_bytes, stderr_limit_bytes, input_bytes)
            if on_spawn:
                on_spawn(999995)
            seen_argvs.append(list(argv))
            if "market_digest_cli.py" in argv[1]:
                snap = cfg.digest_output_dir / "digest_2026-11-29_AM.json"
                # Pure Gmail snapshot (NO mail_commit!)
                snap.write_text(
                    json.dumps(
                        {
                            "ok": True,
                            "status": "emails_fetched",
                            "date": "2026-11-29",
                            "period": "AM",
                            "emails": [{"id": "g-rb-1", "from": "a@gs.com", "subject": "RB", "date": "2026-11-29", "body": "OK"}],
                        }
                    ),
                    encoding="utf-8",
                )
                return mdi.ChildResult(
                    returncode=0,
                    stdout=json.dumps(
                        {
                            "ok": True,
                            "status": "emails_fetched",
                            "date": "2026-11-29",
                            "period": "AM",
                            "count": 1,
                            "output_file": str(snap),
                            "shadow_compare": {"ok": True, "all_green": True, "report_written": True, "all_green_reasons": []},
                        }
                    ),
                    stdout_truncated=False,
                    stderr_byte_count=0,
                    stderr_truncated=False,
                    timed_out=False,
                    pid=999995,
                    still_running=False,
                )
            t_snap = cfg.tmtb_output_dir / "tmtb_2026-11-29_AM.json"
            t_snap.write_text(json.dumps({"ok": True, "docs": [], "date": "2026-11-29", "period": "AM"}), encoding="utf-8")
            return mdi.ChildResult(
                returncode=0,
                stdout=json.dumps({"ok": True, "status": "no_new_docs", "date": "2026-11-29", "period": "AM"}),
                stdout_truncated=False,
                stderr_byte_count=0,
                stderr_truncated=False,
                timed_out=False,
                pid=999996,
                still_running=False,
            )

        return _run

    # Case A: Rollback to legacy_gws
    cfg_a = _make_cfg("rb_legacy")
    _seed_revoked_feishu_attempt(cfg_a)
    argvs_a: list[list[str]] = []
    res_a = mdi.prepare_execution_inputs(
        cfg_a,
        "AM",
        str(uuid.uuid4()),
        now=now_hkt,
        runner=_gmail_ok_runner(cfg_a, argvs_a),
        env_builder=lambda *a, **kw: {},
    )
    assert res_a["ok"] is True and res_a["usable"] is True
    assert "--mail-proxy-stdin" not in argvs_a[0]

    # Case B: Rollback to shadow_compare with failed token — formal prepare runs cleanly first,
    # then isolated run_shadow_compare_inputs records shadow_failure!
    cfg_b = _make_cfg("rb_shadow_fail")
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path / "rb_shadow_fail"))
    _seed_revoked_feishu_attempt(cfg_b)
    argvs_b: list[list[str]] = []
    exec_b = str(uuid.uuid4())
    res_b = mdi.prepare_execution_inputs(
        cfg_b,
        "AM",
        exec_b,
        now=now_hkt,
        runner=_gmail_ok_runner(cfg_b, argvs_b),
        env_builder=lambda *a, **kw: {},
    )
    assert res_b["ok"] is True and res_b["usable"] is True
    sh_b = mdi.run_shadow_compare_inputs(
        cfg_b,
        "AM",
        exec_b,
        now=now_hkt,
        runner=_gmail_ok_runner(cfg_b, argvs_b),
        env_builder=lambda *a, **kw: {},
        shadow_failure={"ingest_backend": "shadow_compare", "reason": "shadow_token_failed:disconnected"},
    )
    assert sh_b["ok"] is True

    # Case C: Rollback to shadow_compare with valid shadow mail_bundle — formal prepare rejects
    # shadow mail_bundle directly, runs cleanly without it, and isolated run_shadow_compare_inputs runs!
    cfg_c = _make_cfg("rb_shadow_ok")
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path / "rb_shadow_ok"))
    _seed_revoked_feishu_attempt(cfg_c)
    argvs_c: list[list[str]] = []
    exec_c = str(uuid.uuid4())
    shadow_bundle = {
        "mode": "dual_feishu",
        "run_mode": "shadow",
        "production_source": "legacy_gws",
        "shadow_source": "dual_feishu",
        "ingest_backend": "shadow_compare",
        "mail_exchange_handle": "h.s",
        "user_mailbox": {"access_token": "u", "expires_at": int(now_hkt.timestamp()) + 3600, "mailbox_id": "me", "auth_epoch": 1, "token_generation": 1, "provider_account_id": "ou_1"},
        "public_mailbox": {"tenant_access_token": "t", "expires_at": int(now_hkt.timestamp()) + 3600, "mailbox_id": "pub@x.com"},
    }
    rejected_c = mdi.prepare_execution_inputs(
        cfg_c,
        "AM",
        exec_c,
        now=now_hkt,
        runner=_gmail_ok_runner(cfg_c, argvs_c),
        env_builder=lambda *a, **kw: {},
        mail_bundle=shadow_bundle,
    )
    assert rejected_c["ok"] is False and rejected_c["reason"] == "invalid_mail_bundle"
    assert argvs_c == []
    res_c = mdi.prepare_execution_inputs(
        cfg_c,
        "AM",
        exec_c,
        now=now_hkt,
        runner=_gmail_ok_runner(cfg_c, argvs_c),
        env_builder=lambda *a, **kw: {},
    )
    assert res_c["ok"] is True and res_c["usable"] is True
    fake_uds = SimpleNamespace(is_revoked=False, stop=lambda: None)
    with patch.object(
        mdi,
        "_start_mail_uds_proxy",
        create_autospec(mdi._start_mail_uds_proxy, return_value=(fake_uds, b'{"uds_socket_path":"/tmp/x.sock"}\n')),
    ):
        sh_c = mdi.run_shadow_compare_inputs(
            cfg_c,
            "AM",
            exec_c,
            now=now_hkt,
            runner=_gmail_ok_runner(cfg_c, argvs_c),
            env_builder=lambda *a, **kw: {},
            mail_bundle=shadow_bundle,
        )
    assert sh_c["ok"] is True


def test_r3_feishu_mode_rejected_candidate_rolls_back_dedupe_and_mismatched_candidate_never_promoted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3 Mode 3 (Codex lines 10, 12, 15):
    1. When a pure-Gmail formal snapshot exists (`g1`), and an interrupted mixed candidate
       (`g1` + new `g2`) is rejected from overwriting it, `g2`'s Gmail `ingested_mail_dedupe` row
       MUST be rolled back (keeping `g1` intact) and the rejected candidate deleted, so the next
       run re-ingests `g2` into the formal snapshot rather than skipping & relabeling it.
    2. When the current formal snapshot is missing, a candidate whose filename matches the
       current shift (`digest_<date>_PM.json`) but whose JSON or SQLite `email_batch_commits`
       row belongs to another shift MUST be rejected by BOTH passes of
       `_recover_committed_candidate_snapshots` (never promoted!).
    3. Invalid UTF-8 bytes in a partial candidate file are skipped safely without raising.
    """
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    cli = _load_module("test_cli_r3_mode3_cand", MD_CLI_PATH)
    mdi = _load_module("test_mdi_r3_mode3_cand", SCRIPTS_DIR / "market_digest_inputs.py")
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fmi = cli.feishu_ingest_helpers()

    vec_conn = cli.init_db()
    fmi.ensure_dedupe_table(vec_conn)
    fmi.ensure_batch_commit_table(vec_conn)

    # --- 1. Rejected candidate rolls back its unpublished Gmail dedupe row (Codex line 12) ---
    g1 = {
        "id": "gmail-pure-existing-1",
        "from": "a@gs.com",
        "subject": "Pure Existing",
        "date": "2026-11-29",
        "body": "PURE_EXISTING_BODY",
        "_mime_payload": {"payload": {"headers": [{"name": "Message-ID", "value": "<pure-1@gs.com>"}]}},
    }
    g2 = {
        "id": "gmail-mixed-new-2",
        "from": "b@gs.com",
        "subject": "New In Rejected Candidate",
        "date": "2026-11-29",
        "body": "NEW_IN_REJECTED_CANDIDATE_BODY",
        "_mime_payload": {"payload": {"headers": [{"name": "Message-ID", "value": "<mixed-2@gs.com>"}]}},
    }
    am_formal = cli.DIGEST_OUTPUT_DIR / "digest_2026-11-29_AM.json"
    am_formal.write_text(
        json.dumps(
            {
                "ok": True,
                "status": "emails_fetched",
                "date": "2026-11-29",
                "period": "AM",
                "emails": [cli._build_email_summary_entry(g1)],
            }
        ),
        encoding="utf-8",
    )
    # Record both g1 (already published) and g2 (from interrupted mixed batch) in ingested_mail_dedupe
    d1, r1, s1 = fmi.compute_mail_dedupe_key("<pure-1@gs.com>", g1["body"])
    d2, r2, s2 = fmi.compute_mail_dedupe_key("<mixed-2@gs.com>", g2["body"])
    fmi.record_ingested_dedupe(
        vec_conn,
        dedupe_key=d1,
        gmail_email_id=g1["id"],
        rfc_message_id=r1,
        body_sha256=s1,
        source_channel="legacy_gws",
        source_msg_id=g1["id"],
        batch_id="",
        commit=False,
    )
    fmi.record_ingested_dedupe(
        vec_conn,
        dedupe_key=d2,
        gmail_email_id=g2["id"],
        rfc_message_id=r2,
        body_sha256=s2,
        source_channel="legacy_gws",
        source_msg_id=g2["id"],
        batch_id="2026-11-29_AM_mixed_rejected",
        commit=False,
    )
    fmi.record_batch_commit(
        vec_conn,
        batch_id="2026-11-29_AM_mixed_rejected",
        ingest_backend="legacy_gws_plus_feishu_public",
        date_str="2026-11-29",
        period="AM",
        commit=False,
    )
    vec_conn.commit()

    rejected_cand = cli.DIGEST_OUTPUT_DIR / ".digest_2026-11-29_AM.json.candidate.2026-11-29_AM_mixed_rejected.555.tmp"
    rejected_cand.write_text(
        json.dumps(
            {
                "ok": True,
                "status": "emails_fetched",
                "date": "2026-11-29",
                "period": "AM",
                "mail_commit": {
                    "ingest_backend": "legacy_gws_plus_feishu_public",
                    "batch_id": "2026-11-29_AM_mixed_rejected",
                },
                "emails": [cli._build_email_summary_entry(g1), cli._build_email_summary_entry(g2)],
            }
        ),
        encoding="utf-8",
    )

    # --- 2. Mismatched candidate filename vs JSON/DB period MUST NOT be promoted (Codex line 15) ---
    fmi.record_batch_commit(
        vec_conn,
        batch_id="2026-11-29_AM_wrong_slot_for_pm",
        ingest_backend="feishu_user_only",
        date_str="2026-11-29",
        period="AM",
        commit=True,
    )
    pm_formal = cli.DIGEST_OUTPUT_DIR / "digest_2026-11-29_PM.json"
    assert not pm_formal.exists()
    mismatched_pm_cand = cli.DIGEST_OUTPUT_DIR / ".digest_2026-11-29_PM.json.candidate.2026-11-29_AM_wrong_slot_for_pm.777.tmp"
    mismatched_pm_cand.write_text(
        json.dumps(
            {
                "ok": True,
                "status": "emails_fetched",
                "date": "2026-11-29",
                "period": "AM",  # Mismatches PM filename!
                "mail_commit": {
                    "ingest_backend": "feishu_user_only",
                    "batch_id": "2026-11-29_AM_wrong_slot_for_pm",
                },
                "emails": [{"id": "wrong-slot-mail", "from": "a@gs.com", "body": "WRONG_SLOT"}],
            }
        ),
        encoding="utf-8",
    )

    # --- 3. Partial invalid UTF-8 candidate file MUST be skipped safely without raising ---
    bad_utf8_cand = cli.DIGEST_OUTPUT_DIR / ".digest_2026-11-29_PM.json.candidate.bad_utf8.888.tmp"
    bad_utf8_cand.write_bytes(b"\xff\xfe\x80partial-utf8")

    # Run CLI candidate recovery targeting PM (which scans whole dir AND runs second pass on PM)
    cli._recover_committed_candidate_snapshots(pm_formal, vec_conn)

    # Pure Gmail AM formal snapshot stayed untouched, rejected candidate deleted,
    # g1 remains deduped, and g2's Gmail dedupe row was rolled back so g2 is NOT skipped!
    assert [e["id"] for e in json.loads(am_formal.read_text(encoding="utf-8"))["emails"]] == [g1["id"]]
    assert not rejected_cand.exists()
    kept_emails, relabel_ids = cli._filter_gmail_dedupe([g1, g2], vec_conn)
    assert [e["id"] for e in kept_emails] == [g2["id"]]
    assert relabel_ids == [g1["id"]]

    # Mismatched PM candidate was NEVER promoted in either pass!
    assert not pm_formal.exists()

    # Host-side candidate recovery also tolerates invalid UTF-8 candidate without raising!
    prep_cfg = mdi.PrepareConfig(
        state_root=tmp_path / "host_st",
        skill_dir=tmp_path / "skills" / "market-digest",
        tmtb_script=tmp_path / "tmtb.py",
        digest_output_dir=cli.DIGEST_OUTPUT_DIR,
        tmtb_output_dir=tmp_path / "tmtb_out",
        python_executable=Path(sys.executable),
        repo_root=REPO_ROOT,
    )
    assert mdi._recover_committed_candidate_for_date(prep_cfg, "2026-11-29", "PM") is False
    assert not pm_formal.exists()
    vec_conn.close()


@pytest.mark.asyncio
async def test_r4_shadow_separate_process_no_new_emails_tmtb_unaffected_and_token_after_gmail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4 (Codex line 7, highest priority):
    1. In both `shadow_compare` and `shadow_compare_user_only`, formal Gmail digest + TMTB run
       FIRST in their own subprocess (NO `--mail-proxy-stdin`, NO Feishu token beforehand).
    2. Even when Gmail returns `no_new_emails` (no formal snapshot file on disk) and the
       independent shadow subprocess times out (`timed_out=True`), formal Gmail (`no_new_emails`)
       and TMTB STILL complete and return `ok=True, usable=True, preparation_status='ready'`,
       while shadow timeout is recorded in `attempt['shadow_compare']` and disk report.
    3. Feishu token acquisition (`build_market_digest_mail_bundle`) happens strictly AFTER the
       formal Gmail prepare request has completed.
    """
    from datetime import timezone as _tz
    from src.dalton.tools import market_digest_tools as md_tools

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    owner_id = str(uuid.uuid4())
    monkeypatch.setenv("DALTON_MARKET_DIGEST_OWNER_ID", owner_id)
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", "adm-secret-r4")

    mdi = _load_module("test_mdi_r4_sep", SCRIPTS_DIR / "market_digest_inputs.py")
    bridge_mod = _load_module("test_bridge_r4_sep", SCRIPTS_DIR / "researchdata_bridge.py")
    fmi = _load_module("test_fmi_r4_sep", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")

    hkt = _tz(timedelta(hours=8))
    now_hkt = datetime(2026, 11, 29, 9, 15, tzinfo=hkt)
    today_hkt = now_hkt.strftime("%Y-%m-%d")

    for shadow_backend in ("shadow_compare", "shadow_compare_user_only"):
        monkeypatch.setenv("DALTON_MAIL_INGEST_BACKEND", shadow_backend)
        root = tmp_path / f"sep_{shadow_backend}"
        skill_dir = root / "skills" / "market-digest"
        (skill_dir / "scripts").mkdir(parents=True)
        (skill_dir / "scripts" / "market_digest_cli.py").write_text("# stub\n", encoding="utf-8")
        digest_out = skill_dir / "output"
        digest_out.mkdir(parents=True)
        tmtb_out = root / "tmtb_out"
        tmtb_out.mkdir(parents=True)
        tmtb_script = root / "tmtb.py"
        tmtb_script.write_text("# stub\n", encoding="utf-8")
        monkeypatch.setenv("DALTON_RESEARCH_HOME", str(root))

        prep_cfg = mdi.PrepareConfig(
            state_root=root / "state",
            skill_dir=skill_dir,
            tmtb_script=tmtb_script,
            digest_output_dir=digest_out,
            tmtb_output_dir=tmtb_out,
            python_executable=Path(sys.executable),
            repo_root=REPO_ROOT,
        )
        exec_id = str(uuid.uuid4())
        timeline: list[str] = []
        shadow_timeouts_seen: list[float] = []

        def _sep_runner(
            argv: list[str],
            *,
            env: Mapping[str, str],
            timeout_seconds: float,
            stdout_limit_bytes: int,
            stderr_limit_bytes: int,
            on_spawn: Any = None,
            input_bytes: bytes | None = None,
        ) -> Any:
            _ = (env, stdout_limit_bytes, stderr_limit_bytes)
            if "market_digest_cli.py" in argv[1] and "shadow-compare" in argv:
                timeline.append("shadow_subprocess")
                shadow_timeouts_seen.append(timeout_seconds)
                assert "--mail-proxy-stdin" in argv
                assert input_bytes is not None
                # Simulate shadow scan/epoch check exhausting its independent deadline!
                return mdi.ChildResult(
                    returncode=None,
                    stdout="",
                    stdout_truncated=False,
                    stderr_byte_count=0,
                    stderr_truncated=False,
                    timed_out=True,
                    pid=70003,
                    still_running=False,
                )
            if "market_digest_cli.py" in argv[1]:
                timeline.append("gmail_formal_subprocess")
                assert "--mail-proxy-stdin" not in argv
                assert input_bytes is None
                if on_spawn:
                    on_spawn(70001)
                # Empty batch (`no_new_emails`) — NO formal digest JSON file written!
                return mdi.ChildResult(
                    returncode=0,
                    stdout=json.dumps(
                        {
                            "ok": True,
                            "status": "no_new_emails",
                            "date": today_hkt,
                            "period": "AM",
                            "count": 0,
                            "mail_fetch": {"more_unfetched": False, "pages": 1, "listed": 0, "failed_reads": 0},
                        }
                    ),
                    stdout_truncated=False,
                    stderr_byte_count=0,
                    stderr_truncated=False,
                    timed_out=False,
                    pid=70001,
                    still_running=False,
                )
            timeline.append("tmtb_subprocess")
            if on_spawn:
                on_spawn(70002)
            t_snap = tmtb_out / f"tmtb_{today_hkt}_AM.json"
            t_snap.write_text(
                json.dumps({"ok": True, "status": "no_new_docs", "date": today_hkt, "period": "AM", "docs": [], "pending_snippets": []}),
                encoding="utf-8",
            )
            return mdi.ChildResult(
                returncode=0,
                stdout=json.dumps({"ok": True, "status": "no_new_docs", "date": today_hkt, "period": "AM", "output_file": str(t_snap)}),
                stdout_truncated=False,
                stderr_byte_count=0,
                stderr_truncated=False,
                timed_out=False,
                pid=70002,
                still_running=False,
            )

        cfg_stub = SimpleNamespace(
            market_digest_state_root=prep_cfg.state_root,
            market_digest_prepare_config=root / "prep.json",
            backend_internal_url="http://127.0.0.1:8000",
            admin_token="adm-secret-r4",
        )
        server_obj = object.__new__(bridge_mod.ResearchDataBridge)
        server_obj.cfg = cfg_stub
        fake_uds = SimpleNamespace(is_revoked=False, stop=lambda: None)

        def _bridge_prep(loaded_cfg: Any, per: str, eid: str, **kw: Any) -> dict[str, Any]:
            return mdi.prepare_execution_inputs(loaded_cfg, per, eid, now=now_hkt, runner=_sep_runner, env_builder=lambda *a, **k: {}, **kw)

        def _bridge_shadow(loaded_cfg: Any, per: str, eid: str, **kw: Any) -> dict[str, Any]:
            with patch.object(
                mdi,
                "_start_mail_uds_proxy",
                create_autospec(mdi._start_mail_uds_proxy, return_value=(fake_uds, b'{"uds_socket_path":"/tmp/sh.sock"}\n')),
            ):
                return mdi.run_shadow_compare_inputs(loaded_cfg, per, eid, now=now_hkt, runner=_sep_runner, env_builder=lambda *a, **k: {}, **kw)

        async def _post_bridge(path: str, body: Mapping[str, Any], timeout: float) -> tuple[int, dict[str, Any] | None]:
            _ = timeout
            with (
                patch.object(bridge_mod, "_load_market_digest_prepare_config", create_autospec(bridge_mod._load_market_digest_prepare_config, return_value=prep_cfg)),
                patch.object(bridge_mod, "_call_prepare_execution_inputs", create_autospec(bridge_mod._call_prepare_execution_inputs, side_effect=_bridge_prep)),
                patch.object(bridge_mod, "_call_run_shadow_compare_inputs", create_autospec(bridge_mod._call_run_shadow_compare_inputs, side_effect=_bridge_shadow)),
            ):
                if path == "/internal/market-digest/prepare":
                    return await server_obj.handle_market_digest_prepare(dict(body))
                return await server_obj.handle_market_digest_shadow_compare(dict(body))

        async def _build_shadow_bundle(*a: Any, **kw: Any) -> dict[str, Any]:
            _ = (a, kw)
            timeline.append("acquire_feishu_token")
            return {
                "mode": "user_only" if shadow_backend == "shadow_compare_user_only" else "dual_feishu",
                "run_mode": "shadow",
                "production_source": "legacy_gws",
                "shadow_source": "user_only" if shadow_backend == "shadow_compare_user_only" else "dual_feishu",
                "ingest_backend": shadow_backend,
                "mail_exchange_handle": "h.s",
                "user_mailbox": {"access_token": "u", "expires_at": int(now_hkt.timestamp()) + 3600, "mailbox_id": "me", "auth_epoch": 1, "token_generation": 1, "provider_account_id": "ou_1"},
                "public_mailbox": (
                    None
                    if shadow_backend == "shadow_compare_user_only"
                    else {"tenant_access_token": "t", "expires_at": int(now_hkt.timestamp()) + 3600, "mailbox_id": "pub@x.com"}
                ),
            }

        tool_obj = md_tools.create_market_digest_tools()[0]
        ident = _sample_owner_identity(owner_id, exec_id)
        with (
            patch.object(md_tools, "extract_automation_turn_identity", create_autospec(md_tools.extract_automation_turn_identity, return_value=ident)),
            patch.object(md_tools, "is_internal_or_admin", create_autospec(md_tools.is_internal_or_admin, return_value=True)),
            patch.object(md_tools, "authorize_market_digest_execution", create_autospec(md_tools.authorize_market_digest_execution, return_value={"ok": True})),
            patch.object(md_tools, "build_market_digest_mail_bundle", create_autospec(md_tools.build_market_digest_mail_bundle, side_effect=_build_shadow_bundle)),
            patch.object(md_tools, "_post_json", create_autospec(md_tools._post_json, side_effect=_post_bridge)),
        ):
            res = json.loads(await tool_obj.ainvoke({"period": "AM", "action": "prepare"}, config={"configurable": {}}))

        # Formal Gmail (`no_new_emails`) + TMTB SUCCEEDED completely despite shadow subprocess timeout!
        assert res["ok"] is True
        assert res["usable"] is True
        assert res["preparation_status"] == "ready"
        assert res["digest_outcome"] == "no_new_emails"
        assert res["tmtb_invoked"] is True
        # Strict execution order: Gmail formal -> TMTB -> Feishu token -> isolated shadow subprocess!
        assert timeline == [
            "gmail_formal_subprocess",
            "tmtb_subprocess",
            "acquire_feishu_token",
            "shadow_subprocess",
        ]
        # Independent shadow subprocess timeout (150s default, NOT 900s formal timeout)
        assert shadow_timeouts_seen == [mdi.DEFAULT_SHADOW_SUBPROCESS_TIMEOUT_SECONDS]
        # Shadow timeout persisted on attempt + disk report
        st = mdi.status_inputs(prep_cfg.state_root, "AM", date=today_hkt)
        assert st["shadow_compare"]["failed"] is True
        assert st["shadow_compare"]["reason"] == "shadow_scan_timeout"
        assert st["shadow_compare"]["report_written"] is True
        rep_p = fmi.mail_ingest_state_dir(root) / "shadow_reports" / f"shadow_{today_hkt}_AM_{exec_id}.json"
        assert rep_p.is_file()
        assert json.loads(rep_p.read_text(encoding="utf-8"))["shadow_error"] == "shadow_scan_timeout"


def test_r4_gmail_modes_ignore_incomplete_feishu_attempt_without_touching_candidates_or_vectors_db(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """R4 (Codex line 8):
    When an incomplete Feishu production attempt exists for the current shift alongside a
    committed Feishu candidate snapshot and `vectors.db`, switching to `legacy_gws` or either
    shadow mode MUST log and ignore the incomplete Feishu attempt: NEVER scanning, promoting,
    or deleting the Feishu candidate, and NEVER opening `vectors.db`.
    """
    from datetime import timezone as _tz
    import logging as _logging
    import sqlite3 as _sqlite3

    mdi = _load_module("test_mdi_r4_ignore_feishu", SCRIPTS_DIR / "market_digest_inputs.py")
    fmi = _load_module("test_fmi_r4_ignore_feishu", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")
    now_hkt = datetime(2026, 11, 29, 9, 30, tzinfo=_tz(timedelta(hours=8)))

    for label, call_kw in [
        ("legacy_gws", {}),
    ]:
        root = tmp_path / label
        monkeypatch.setenv("DALTON_RESEARCH_HOME", str(root))
        skill_dir = root / "skills" / "market-digest"
        (skill_dir / "scripts").mkdir(parents=True)
        (skill_dir / "scripts" / "market_digest_cli.py").write_text("# stub\n", encoding="utf-8")
        digest_out = skill_dir / "output"
        digest_out.mkdir(parents=True)
        tmtb_out = root / "tmtb_out"
        tmtb_out.mkdir(parents=True)
        tmtb_script = root / "tmtb.py"
        tmtb_script.write_text("# stub\n", encoding="utf-8")

        # Plant a real vectors.db with a committed Feishu batch + matching candidate snapshot
        vec_path = skill_dir / "vectors.db"
        conn = _sqlite3.connect(str(vec_path))
        fmi.ensure_batch_commit_table(conn)
        fmi.record_batch_commit(
            conn,
            batch_id="feishu-cand-batch-1",
            ingest_backend="feishu_user_only",
            date_str="2026-11-29",
            period="AM",
            commit=True,
        )
        conn.close()
        cand_file = digest_out / ".digest_2026-11-29_AM.json.candidate.feishu-cand-batch-1.999.tmp"
        cand_content = json.dumps(
            {
                "ok": True,
                "status": "emails_fetched",
                "date": "2026-11-29",
                "period": "AM",
                "mail_commit": {"ingest_backend": "feishu_user_only", "batch_id": "feishu-cand-batch-1"},
                "emails": [{"id": "feishu:user:cand-1", "from": "a@gs.com", "body": "CAND"}],
            }
        )
        cand_file.write_text(cand_content, encoding="utf-8")

        cfg = mdi.PrepareConfig(
            state_root=root / "state",
            skill_dir=skill_dir,
            tmtb_script=tmtb_script,
            digest_output_dir=digest_out,
            tmtb_output_dir=tmtb_out,
            python_executable=Path(sys.executable),
            repo_root=REPO_ROOT,
        )
        mdi._mkdir(cfg.state_root)
        # Seed an incomplete Feishu production attempt (digest_claimed)
        att = mdi._new_attempt(cfg, "AM", "2026-11-29", now_hkt)
        att["mail_production_source"] = "feishu_user_only"
        att["phase"] = "digest_claimed"
        mdi._persist(cfg.state_root, att)

        def _gmail_runner(argv: list[str], **kw: Any) -> Any:
            _ = kw
            if "market_digest_cli.py" in argv[1] and "shadow-compare" in argv:
                return mdi.ChildResult(
                    returncode=0,
                    stdout=json.dumps({"ok": True, "date": "2026-11-29", "period": "AM", "shadow_compare": {"ok": False, "all_green": False, "report_written": True, "shadow_error": "shadow_token_failed:disconnected", "all_green_reasons": ["shadow_token_failed:disconnected"]}}),
                    stdout_truncated=False,
                    stderr_byte_count=0,
                    stderr_truncated=False,
                    timed_out=False,
                    pid=71003,
                    still_running=False,
                )
            if "market_digest_cli.py" in argv[1]:
                snap = digest_out / "digest_2026-11-29_AM.json"
                snap.write_text(
                    json.dumps(
                        {
                            "ok": True,
                            "status": "emails_fetched",
                            "date": "2026-11-29",
                            "period": "AM",
                            "emails": [{"id": "gmail-fresh-1", "from": "a@gs.com", "body": "GMAIL_FRESH"}],
                        }
                    ),
                    encoding="utf-8",
                )
                return mdi.ChildResult(
                    returncode=0,
                    stdout=json.dumps({"ok": True, "status": "emails_fetched", "date": "2026-11-29", "period": "AM", "count": 1, "output_file": str(snap)}),
                    stdout_truncated=False,
                    stderr_byte_count=0,
                    stderr_truncated=False,
                    timed_out=False,
                    pid=71001,
                    still_running=False,
                )
            t_snap = tmtb_out / "tmtb_2026-11-29_AM.json"
            t_snap.write_text(json.dumps({"ok": True, "docs": [], "date": "2026-11-29", "period": "AM"}), encoding="utf-8")
            return mdi.ChildResult(
                returncode=0,
                stdout=json.dumps({"ok": True, "status": "no_new_docs", "date": "2026-11-29", "period": "AM"}),
                stdout_truncated=False,
                stderr_byte_count=0,
                stderr_truncated=False,
                timed_out=False,
                pid=71002,
                still_running=False,
            )

        caplog.clear()
        with (
            caplog.at_level(_logging.INFO),
            patch.object(
                mdi,
                "_recover_committed_candidates_for_attempt",
                create_autospec(
                    mdi._recover_committed_candidates_for_attempt,
                    side_effect=AssertionError("Gmail mode must never touch Feishu candidate recovery"),
                ),
            ),
            patch.object(
                mdi,
                "_batch_commit_info_ro",
                create_autospec(
                    mdi._batch_commit_info_ro,
                    side_effect=AssertionError("Gmail mode must never open vectors.db"),
                ),
            ),
        ):
            res = mdi.prepare_execution_inputs(
                cfg,
                "AM",
                str(uuid.uuid4()),
                now=now_hkt,
                runner=_gmail_runner,
                env_builder=lambda *a, **k: {},
                **call_kw,
            )

        assert res["ok"] is True and res["usable"] is True
        # Feishu candidate file was NEVER promoted and NEVER deleted!
        assert cand_file.is_file()
        assert cand_file.read_text(encoding="utf-8") == cand_content
        # Logged ignoring the incomplete Feishu attempt!
        assert any("Ignoring incomplete Feishu-production attempt" in rec.message for rec in caplog.records)


def test_r4_batch_exact_rollback_preserves_other_batches_and_failed_cleanup_preserves_candidate_without_relabel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4 (Codex lines 9 & 10):
    1. Batch-exact rollback (Codex line 10): when batch-A (published) owns `gmail-shared-1`
       and rejected candidate batch-B also listed `gmail-shared-1` + `gmail-b-only`, rolling back
       batch-B deletes ONLY batch-B's dedupe row and NEVER deletes batch-A's row!
    2. Rollback failure preserves candidate & blocks relabeling (Codex line 9): when
       `rollback_candidate_gmail_dedupe` fails with SQLite error, CLI does NOT delete the
       candidate file, and `_filter_gmail_dedupe` ignores that unpublished batch's dedupe row!
    3. Atomic replace failure preserves candidate & blocks relabeling (Codex line 9): when
       `os.replace` raises `OSError` in BOTH CLI and host candidate recovery, the candidate is
       preserved on disk for next recovery (NOT deleted!), and `_filter_gmail_dedupe` does not
       relabel its unpublished emails.
    """
    import sqlite3 as _sqlite3

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    cli = _load_module("test_cli_r4_rollback", MD_CLI_PATH)
    mdi = _load_module("test_mdi_r4_rollback", SCRIPTS_DIR / "market_digest_inputs.py")
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fmi = cli.feishu_ingest_helpers()

    vec_conn = cli.init_feishu_db()
    # --- 1. Cross-batch isolation (Codex line 10) ---
    dkey_shared, rfc_shared, sha_shared = fmi.compute_mail_dedupe_key("<shared@gs.com>", "SHARED_BODY")
    dkey_b, rfc_b, sha_b = fmi.compute_mail_dedupe_key("<b-only@gs.com>", "B_ONLY_BODY")
    # Batch A (published AM shift) inserted gmail-shared-1
    fmi.record_ingested_dedupe(
        vec_conn,
        dedupe_key=dkey_shared,
        gmail_email_id="gmail-shared-1",
        rfc_message_id=rfc_shared,
        body_sha256=sha_shared,
        source_channel="legacy_gws",
        source_msg_id="gmail-shared-1",
        batch_id="batch-A-published",
        commit=True,
    )
    # Batch B (rejected PM candidate) inserted gmail-b-only
    fmi.record_ingested_dedupe(
        vec_conn,
        dedupe_key=dkey_b,
        gmail_email_id="gmail-b-only",
        rfc_message_id=rfc_b,
        body_sha256=sha_b,
        source_channel="legacy_gws",
        source_msg_id="gmail-b-only",
        batch_id="batch-B-rejected",
        commit=True,
    )
    # Rolling back batch-B even if gmail_email_ids lists gmail-shared-1 MUST NOT delete batch-A's row!
    deleted = fmi.rollback_candidate_gmail_dedupe(
        vec_conn,
        batch_id="batch-B-rejected",
        gmail_email_ids=["gmail-shared-1", "gmail-b-only"],
        keep_email_ids=(),
        commit=True,
    )
    assert deleted == 1
    assert fmi.lookup_ingested_dedupe(vec_conn, rfc_message_id=rfc_shared, body_sha256=sha_shared) is not None
    assert fmi.lookup_ingested_dedupe(vec_conn, rfc_message_id=rfc_b, body_sha256=sha_b) is None

    # --- 2. CLI rollback failure preserves candidate & blocks premature Gmail relabeling (Codex line 9) ---
    am_formal = cli.DIGEST_OUTPUT_DIR / "digest_2026-11-29_AM.json"
    am_formal.write_text(
        json.dumps({"ok": True, "status": "emails_fetched", "date": "2026-11-29", "period": "AM", "emails": []}),
        encoding="utf-8",
    )
    dkey_fail_rb, rfc_fail_rb, sha_fail_rb = fmi.compute_mail_dedupe_key("<fail-rb@gs.com>", "FAIL_RB_BODY")
    fmi.record_batch_commit(
        vec_conn,
        batch_id="batch-fail-rb",
        ingest_backend="legacy_gws_plus_feishu_public",
        date_str="2026-11-29",
        period="AM",
        commit=True,
    )
    fmi.record_ingested_dedupe(
        vec_conn,
        dedupe_key=dkey_fail_rb,
        gmail_email_id="gmail-fail-rb",
        rfc_message_id=rfc_fail_rb,
        body_sha256=sha_fail_rb,
        source_channel="legacy_gws",
        source_msg_id="gmail-fail-rb",
        batch_id="batch-fail-rb",
        commit=True,
    )
    cand_fail_rb = cli.DIGEST_OUTPUT_DIR / ".digest_2026-11-29_AM.json.candidate.batch-fail-rb.101.tmp"
    cand_fail_rb.write_text(
        json.dumps(
            {
                "ok": True,
                "status": "emails_fetched",
                "date": "2026-11-29",
                "period": "AM",
                "mail_commit": {"ingest_backend": "legacy_gws_plus_feishu_public", "batch_id": "batch-fail-rb"},
                "emails": [{"id": "gmail-fail-rb", "from": "a@gs.com", "body": "FAIL_RB_BODY"}],
            }
        ),
        encoding="utf-8",
    )
    with patch.object(
        fmi,
        "rollback_candidate_gmail_dedupe",
        create_autospec(fmi.rollback_candidate_gmail_dedupe, side_effect=_sqlite3.OperationalError("database is locked")),
    ):
        cli._promote_committed_candidates_for_file(am_formal, [cand_fail_rb], vec_conn, expected_date="2026-11-29", expected_period="AM")
    # Candidate MUST be preserved after rollback failure!
    assert cand_fail_rb.is_file()
    unpub_ids = cli._collect_unpublished_candidate_batch_ids(cli.DIGEST_OUTPUT_DIR)
    assert "batch-fail-rb" in unpub_ids
    # Unpublished dedupe row MUST NOT skip or trigger Gmail relabeling!
    mail_fail_rb = {
        "id": "gmail-fail-rb",
        "body": "FAIL_RB_BODY",
        "_mime_payload": {"payload": {"headers": [{"name": "Message-ID", "value": "<fail-rb@gs.com>"}]}},
    }
    kept_rb, relabel_rb = cli._filter_gmail_dedupe([mail_fail_rb], vec_conn, unpublished_batch_ids=unpub_ids)
    assert [e["id"] for e in kept_rb] == ["gmail-fail-rb"]
    assert relabel_rb == []

    # --- 3. Atomic replace failure preserves candidate in BOTH CLI and host (Codex line 9) ---
    pm_formal = cli.DIGEST_OUTPUT_DIR / "digest_2026-11-29_PM.json"
    assert not pm_formal.exists()
    dkey_io, rfc_io, sha_io = fmi.compute_mail_dedupe_key("<io-fail@gs.com>", "IO_FAIL_BODY")
    fmi.record_batch_commit(
        vec_conn,
        batch_id="batch-io-fail",
        ingest_backend="legacy_gws_plus_feishu_public",
        date_str="2026-11-29",
        period="PM",
        commit=True,
    )
    fmi.record_ingested_dedupe(
        vec_conn,
        dedupe_key=dkey_io,
        gmail_email_id="gmail-io-fail",
        rfc_message_id=rfc_io,
        body_sha256=sha_io,
        source_channel="legacy_gws",
        source_msg_id="gmail-io-fail",
        batch_id="batch-io-fail",
        commit=True,
    )
    cand_io = cli.DIGEST_OUTPUT_DIR / ".digest_2026-11-29_PM.json.candidate.batch-io-fail.202.tmp"
    cand_io.write_text(
        json.dumps(
            {
                "ok": True,
                "status": "emails_fetched",
                "date": "2026-11-29",
                "period": "PM",
                "mail_commit": {"ingest_backend": "legacy_gws_plus_feishu_public", "batch_id": "batch-io-fail"},
                "emails": [{"id": "gmail-io-fail", "from": "a@gs.com", "body": "IO_FAIL_BODY"}],
            }
        ),
        encoding="utf-8",
    )
    with patch.object(
        cli,
        "_promote_candidate_snapshot",
        create_autospec(cli._promote_candidate_snapshot, side_effect=OSError("EIO")),
    ):
        promoted_cli = cli._promote_committed_candidates_for_file(
            pm_formal, [cand_io], vec_conn, expected_date="2026-11-29", expected_period="PM"
        )
    assert promoted_cli is False
    assert cand_io.is_file()

    # Host-side recovery ALSO preserves candidate when os.replace raises OSError!
    prep_cfg = mdi.PrepareConfig(
        state_root=tmp_path / "host_st_io",
        skill_dir=tmp_path / "skills" / "market-digest",
        tmtb_script=tmp_path / "tmtb.py",
        digest_output_dir=cli.DIGEST_OUTPUT_DIR,
        tmtb_output_dir=tmp_path / "tmtb_out",
        python_executable=Path(sys.executable),
        repo_root=REPO_ROOT,
    )
    with patch.object(mdi.os, "replace", side_effect=OSError("EIO")):
        promoted_host = mdi._recover_committed_candidate_for_date(prep_cfg, "2026-11-29", "PM")
    assert promoted_host is False
    assert cand_io.is_file()

    # Unpublished candidate blocks premature Gmail relabeling until next recovery succeeds!
    unpub_io = cli._collect_unpublished_candidate_batch_ids(cli.DIGEST_OUTPUT_DIR)
    assert "batch-io-fail" in unpub_io
    mail_io = {
        "id": "gmail-io-fail",
        "body": "IO_FAIL_BODY",
        "_mime_payload": {"payload": {"headers": [{"name": "Message-ID", "value": "<io-fail@gs.com>"}]}},
    }
    kept_io, relabel_io = cli._filter_gmail_dedupe([mail_io], vec_conn, unpublished_batch_ids=unpub_io)
    assert [e["id"] for e in kept_io] == ["gmail-io-fail"]
    assert relabel_io == []

    # Subsequent recovery succeeds using the preserved candidate!
    assert mdi._recover_committed_candidate_for_date(prep_cfg, "2026-11-29", "PM") is True
    assert pm_formal.is_file()
    assert not cand_io.exists()
    vec_conn.close()


def test_r4_shadow_in_memory_pagination_resumes_only_from_written_report_and_failed_reads_marks_shift_failed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4 (Codex lines 13 & 14):
    1. In Gmail-production shadow modes, shadow scan keeps messages & pagination cursors strictly
       in memory (NEVER creates/writes `feishu_shadow_ledger.sqlite`). If folder 2 fails or report
       write fails, zero progress is persisted and the next shift resumes from the previous
       successfully written report's cursor!
    2. When a single Feishu message raises `RetryableMessageError` (`failed_reads > 0`) while
       other messages succeed and the report is written, BOTH `shadow_summary` and persisted
       `attempt['shadow_compare']` record `ok=False, failed=True, reason='shadow_read_failed'`
       while preserving all collected comparison data in the written report on disk!
    """
    from datetime import timezone as _tz

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    cli = _load_module("test_cli_r4_shadow_mem", MD_CLI_PATH)
    mdi = _load_module("test_mdi_r4_shadow_mem", SCRIPTS_DIR / "market_digest_inputs.py")
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fmi = cli.feishu_ingest_helpers()

    t1_ms = int(datetime(2026, 11, 29, 8, 0, tzinfo=UTC).timestamp() * 1000)
    t2_ms = int(datetime(2026, 11, 29, 9, 0, tzinfo=UTC).timestamp() * 1000)
    eml_1 = _make_eml_bytes(sender="a@gs.com", subject="Note 1", body_text="BODY_1", message_id="<m1@gs.com>")
    eml_2 = _make_eml_bytes(sender="a@gs.com", subject="Note 2", body_text="BODY_2", message_id="<m2@gs.com>")

    cfg_2folders = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": []},
        "feishu_mail": {"user_folders": ["INBOX", "RESEARCH"], "max_top_pages": 1, "max_backfill_pages": 1},
    }

    # --- 1a. Folder 1 succeeds with a page token, Folder 2 raises -> ZERO sqlite created & ZERO cursor saved ---
    proxy_fail_f2 = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy_fail_f2.execution_id = "exec-f2-fail"
    proxy_fail_f2._deadline_monotonic = None

    def _list_f2_fail(mb: str, *, folder_id: str, page_size: int = 20, page_token: str | None = None) -> dict[str, Any]:
        _ = (mb, page_size, page_token)
        if folder_id == "RESEARCH":
            raise RuntimeError("folder2_boom")
        return {"items": ["fm-1"], "has_more": True, "page_token": "tok_after_p1"}

    proxy_fail_f2.list_messages.side_effect = _list_f2_fail
    proxy_fail_f2.get_message.return_value = {"message_id": "fm-1", "internal_date": str(t1_ms), "raw": _make_b64url(eml_1), "attachments": []}

    sum_f2 = cli._finalize_shadow_compare_after_gmail(
        fmi=fmi,
        proxy=proxy_fail_f2,
        shadow_source="user_only",
        ingest_backend="shadow_compare_user_only",
        shadow_failure_reason=None,
        config=cfg_2folders,
        date_str="2026-11-29",
        period="AM",
        prod_compare_items=[],
        prod_coverage={"more_unfetched": False, "pages": 1, "listed": 0},
        execution_id="exec-f2-fail",
    )
    assert sum_f2["ok"] is False
    assert sum_f2["shadow_error"] == "shadow_scan_failed:RuntimeError"
    assert not fmi.shadow_ledger_path(tmp_path).exists()
    # Loaded cursor state is still empty (failed report did NOT advance starting point)!
    cursors_after_fail, _ = fmi.load_latest_shadow_scan_state(tmp_path, ingest_backend="shadow_compare_user_only")
    assert cursors_after_fail == {}

    # --- 1b. Report write failure ALSO leaves zero cursor progress on disk ---
    proxy_ok_1 = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy_ok_1.execution_id = "exec-write-fail"
    proxy_ok_1._deadline_monotonic = None
    proxy_ok_1.list_messages.return_value = {"items": ["fm-1"], "has_more": False, "page_token": ""}
    proxy_ok_1.get_message.return_value = {"message_id": "fm-1", "internal_date": str(t1_ms), "raw": _make_b64url(eml_1), "attachments": []}
    cfg_1folder = {
        "email_sources": {"domains": ["gs.com"], "priority_senders": []},
        "feishu_mail": {"user_folders": ["INBOX"]},
    }
    with patch.object(
        fmi,
        "write_shadow_compare_report",
        create_autospec(fmi.write_shadow_compare_report, side_effect=PermissionError("ro")),
    ):
        sum_wf = cli._finalize_shadow_compare_after_gmail(
            fmi=fmi,
            proxy=proxy_ok_1,
            shadow_source="user_only",
            ingest_backend="shadow_compare_user_only",
            shadow_failure_reason=None,
            config=cfg_1folder,
            date_str="2026-11-29",
            period="AM",
            prod_compare_items=[],
            prod_coverage={"more_unfetched": False, "pages": 1, "listed": 0},
            execution_id="exec-write-fail",
        )
    assert sum_wf["ok"] is False
    assert sum_wf["report_written"] is False
    assert not fmi.shadow_ledger_path(tmp_path).exists()
    cursors_after_wf, _ = fmi.load_latest_shadow_scan_state(tmp_path, ingest_backend="shadow_compare_user_only")
    assert cursors_after_wf == {}

    # --- 1c. Successful report write persists shadow report without saving pagination cursors ---
    proxy_ok_1.execution_id = "exec-shift-1-ok"
    sum_ok1 = cli._finalize_shadow_compare_after_gmail(
        fmi=fmi,
        proxy=proxy_ok_1,
        shadow_source="user_only",
        ingest_backend="shadow_compare_user_only",
        shadow_failure_reason=None,
        config=cfg_1folder,
        date_str="2026-11-29",
        period="AM",
        prod_compare_items=[
            {
                "id": "g-1",
                "source_type": "sales-notes",
                "rfc_message_id": "m1@gs.com",
                "body_sha256": fmi.canonical_body_sha256("BODY_1"),
                "image_count": 0,
            }
        ],
        prod_coverage={"more_unfetched": False, "pages": 1, "listed": 1, "failed_reads": 0},
        execution_id="exec-shift-1-ok",
    )
    assert sum_ok1["ok"] is True and sum_ok1["all_green"] is True
    assert not fmi.shadow_ledger_path(tmp_path).exists()
    cursors_after_ok, committed_after_ok = fmi.load_latest_shadow_scan_state(
        tmp_path, ingest_backend="shadow_compare_user_only"
    )
    assert cursors_after_ok == {}
    assert "fm-1" in committed_after_ok.get("user", set())

    # --- 2. Per-message RetryableMessageError (`failed_reads > 0`) marks shift FAILED while preserving data (Codex line 14) ---
    proxy_partial = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    proxy_partial.execution_id = "exec-partial-read"
    proxy_partial._deadline_monotonic = None
    proxy_partial.list_messages.return_value = {"items": ["fm-2", "fm-bad"], "has_more": False, "page_token": ""}

    def _get_partial(mb: str, mid: str) -> dict[str, Any]:
        _ = mb
        if mid == "fm-bad":
            raise fmi.RetryableMessageError("transient_500")
        return {"message_id": "fm-2", "internal_date": str(t2_ms), "raw": _make_b64url(eml_2), "attachments": []}

    proxy_partial.get_message.side_effect = _get_partial
    sum_partial = cli._finalize_shadow_compare_after_gmail(
        fmi=fmi,
        proxy=proxy_partial,
        shadow_source="user_only",
        ingest_backend="shadow_compare_user_only",
        shadow_failure_reason=None,
        config=cfg_1folder,
        date_str="2026-11-29",
        period="PM",
        prod_compare_items=[
            {
                "id": "g-2",
                "source_type": "sales-notes",
                "rfc_message_id": "m2@gs.com",
                "body_sha256": fmi.canonical_body_sha256("BODY_2"),
                "image_count": 0,
            }
        ],
        prod_coverage={"more_unfetched": False, "pages": 1, "listed": 1, "failed_reads": 0},
        execution_id="exec-partial-read",
    )
    assert sum_partial["ok"] is False
    assert sum_partial["all_green"] is False
    assert sum_partial["failed_reads"] == 1
    assert sum_partial["shadow_error"] == "shadow_read_failed"
    assert "shadow_read_failed" in sum_partial["all_green_reasons"]
    assert sum_partial["matched_by_rfc"] == 1
    assert sum_partial["report_written"] is True

    # Host `_record_shadow_shift_outcome` persists failed=True, ok=False, reason='shadow_read_failed'
    # AND keeps the collected report intact on disk!
    state_root = tmp_path / "host_partial_state"
    mdi._mkdir(state_root)
    prep_cfg = mdi.PrepareConfig(
        state_root=state_root,
        skill_dir=tmp_path / "skills" / "market-digest",
        tmtb_script=tmp_path / "tmtb.py",
        digest_output_dir=cli.DIGEST_OUTPUT_DIR,
        tmtb_output_dir=tmp_path / "tmtb_out",
        python_executable=Path(sys.executable),
        repo_root=REPO_ROOT,
    )
    att = mdi._new_attempt(prep_cfg, "PM", "2026-11-29", datetime(2026, 11, 29, 17, 0, tzinfo=_tz(timedelta(hours=8))))
    mdi._record_shadow_shift_outcome(
        prep_cfg,
        state_root,
        att,
        period="PM",
        exec_ident="exec-partial-read",
        mail_bundle={"ingest_backend": "shadow_compare_user_only"},
        eff_shadow_failure=None,
        parsed_stdout={"ok": True, "shadow_compare": sum_partial},
        child_timed_out=False,
    )
    sc = att["shadow_compare"]
    assert sc["ok"] is False
    assert sc["failed"] is True
    assert sc["all_green"] is False
    assert sc["reason"] == "shadow_read_failed"
    assert sc["failed_reads"] == 1
    assert sc["report_written"] is True
    # Written report on disk preserves collected match data (NOT overwritten with empty report)!
    rep_partial = json.loads(
        (fmi.mail_ingest_state_dir(tmp_path) / "shadow_reports" / "shadow_2026-11-29_PM_exec-partial-read.json").read_text(encoding="utf-8")
    )
    assert rep_partial["matched_by_rfc"] == 1
    assert rep_partial["shadow_total"] == 1
    assert rep_partial["failed_reads"] == 1
    assert rep_partial["shadow_failed"] is True
    assert rep_partial["shadow_error"] == "shadow_read_failed"


def _make_non_decoration_png_bytes(seed_rgb: tuple[int, int, int]) -> bytes:
    """Create a deterministic 240x180 PNG image that passes research_images size/format checks."""
    from io import BytesIO
    from PIL import Image

    img = Image.new("RGB", (240, 180), seed_rgb)
    # Draw deterministic non-uniform pattern so preview compression is deterministic and realistic.
    for x in range(0, 240, 4):
        for y in range(0, 180, 4):
            img.putpixel((x, y), ((seed_rgb[0] + x) % 256, (seed_rgb[1] + y) % 256, seed_rgb[2]))
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


@_requires_mail_parity_opt_in
def test_r5_legacy_gws_byte_for_byte_parity_across_digest_funda_and_images(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R5 Item 1 (Codex line 8 + line 15):
    End-to-end byte-for-byte parity test between pre-mail2 main branch and current HEAD
    for ``legacy_gws`` across ALL THREE paths with identical real inputs:
      1. Market digest (`cmd_digest` + real `index_raw_emails` -> `vectors.db` + `digest_*.json`)
      2. FUNDA AI (`ingest_funda_emails` + real `funda_ai.Store.capture` & `index_pending` -> `funda.sqlite` + `originals/`)
      3. Image ingestion (`queue_email_images` + `funda_ai` image enqueue + real `research_image_ingest.process` -> `images.sqlite` + `assets/` + `queue/`)
    Asserts:
      - `vectors.db` schema (tables, indexes, columns) and rows/BLOBs are identical; HEAD creates
        ZERO Feishu tables (`email_batch_commits`, `ingested_mail_dedupe`) and ZERO `email_chunks.batch_id`.
      - `funda.sqlite` schema/rows and `originals/` files are byte-for-byte identical.
      - `images.sqlite` schema/rows, `assets/` files, and `queue/*.json` files are byte-for-byte identical.
      - Formal `digest_<date>_AM.json` output file is byte-for-byte identical, and stdout JSON matches.
      - Planting leftover Feishu image queue jobs — including Feishu FUNDA AI inline `kind='file'` jobs
        (both legacy metadata without `source_channel` and new jobs with `source_channel`) plus `kind='feishu'` —
        leaves those Feishu queue files byte-for-byte untouched and keeps HEAD output byte-for-byte identical to main.
    """
    import base64
    from contextlib import ExitStack
    from datetime import timezone as _tz
    from io import StringIO
    import sqlite3
    import numpy as _np

    base_ref = _resolve_pinned_main_commit()

    # Verify pinned loader fails (never skips or falls back) when commit is missing or hash mismatches.
    with pytest.raises(AssertionError):
        _resolve_pinned_main_commit(("0" * 40,))
    with pytest.raises(AssertionError):
        _load_git_ref_module(
            base_ref,
            "scripts/dalton/research_runtime/scripts/research_image_ingest.py",
            tmp_path / "bad_hash_check",
            "r6_bad_hash_mod",
            expected_sha256="f" * 64,
        )

    base_dir = tmp_path / "git_base_modules"
    base_dir.mkdir(parents=True)
    base_cli = _load_git_ref_module(
        base_ref,
        "scripts/dalton/research_runtime/skills/market-digest/scripts/market_digest_cli.py",
        base_dir,
        "r5_parity_cli_base",
    )
    base_funda = _load_git_ref_module(
        base_ref,
        "scripts/dalton/research_runtime/scripts/funda_ai.py",
        base_dir,
        "r5_parity_funda_base",
    )
    base_rimg = _load_git_ref_module(
        base_ref,
        "scripts/dalton/research_runtime/scripts/research_images.py",
        base_dir,
        "r5_parity_rimg_base",
    )
    with patch.dict(sys.modules, {"research_images": base_rimg}):
        base_ingest = _load_git_ref_module(
            base_ref,
            "scripts/dalton/research_runtime/scripts/research_image_ingest.py",
            base_dir,
            "r5_parity_ingest_base",
        )
    base_tmtb = _load_git_ref_module(
        base_ref,
        "scripts/dalton/research_runtime/scripts/tmtb_alphaengine_sync.py",
        base_dir,
        "r6_parity_tmtb_base",
    )
    head_tmtb = _load_module(
        "r6_parity_tmtb_head",
        RUNTIME_SCRIPTS_DIR / "tmtb_alphaengine_sync.py",
    )

    head_cli = _load_module("r5_parity_cli_head", MD_CLI_PATH)
    head_funda = _load_module("r5_parity_funda_head", RUNTIME_SCRIPTS_DIR / "funda_ai.py")
    head_rimg = _load_module("r5_parity_rimg_head", RUNTIME_SCRIPTS_DIR / "research_images.py")
    with patch.dict(sys.modules, {"research_images": head_rimg}):
        head_ingest = _load_module("r5_parity_ingest_head", RUNTIME_SCRIPTS_DIR / "research_image_ingest.py")

    today_hkt = datetime.now(_tz(timedelta(hours=8))).strftime("%Y-%m-%d")
    fixed_iso = "2026-11-29T01:23:45+00:00"
    sales_png = _make_non_decoration_png_bytes((20, 80, 160))
    funda_png = _make_non_decoration_png_bytes((180, 60, 40))
    sales_png_b64 = base64.urlsafe_b64encode(sales_png).decode("ascii")
    funda_png_b64 = base64.urlsafe_b64encode(funda_png).decode("ascii")
    funda_html_b64 = base64.urlsafe_b64encode(
        b"<html><body><p>Read at https://fundaai.substack.com/p/parity-note</p></body></html>"
    ).decode("ascii")

    def _build_identical_inputs() -> tuple[list[dict[str, Any]], dict[str, Any]]:
        sales_mail = {
            "id": "gmail-sales-r5-1",
            "from": "Goldman Analyst <analyst@gs.com>",
            "subject": "China Macro & Semis Morning Note",
            "date": today_hkt,
            "body": (
                "Paragraph one covers AI server capex acceleration across hyperscalers.\n\n"
                "Paragraph two covers memory pricing trends and HBM supply discipline."
            ),
            "_mime_payload": {
                "id": "gmail-sales-r5-1",
                "internalDate": "1795915000000",
                "payload": {
                    "mimeType": "multipart/mixed",
                    "headers": [
                        {"name": "Message-ID", "value": "<sales-r5-1@gs.com>"},
                        {"name": "Date", "value": "Sun, 29 Nov 2026 01:10:00 +0000"},
                    ],
                    "parts": [
                        {
                            "partId": "0",
                            "mimeType": "text/plain",
                            "filename": "",
                            "headers": [],
                            "body": {"data": base64.urlsafe_b64encode(b"Sales body text").decode("ascii")},
                        },
                        {
                            "partId": "1",
                            "mimeType": "image/png",
                            "filename": "capex_chart.png",
                            "headers": [],
                            "body": {"data": sales_png_b64},
                        },
                    ],
                },
            },
        }
        funda_mail = {
            "id": "gmail-funda-r5-1",
            "from": "FUNDA AI <fundaai@substack.com>",
            "subject": "Weekly AI Compute Deep Dive",
            "date": "Sun, 29 Nov 2026 01:15:00 +0000",
            "body": (
                "FUNDA AI deep dive on inference efficiency and datacenter power bottlenecks.\n\n"
                "Full post: https://fundaai.substack.com/p/parity-note"
            ),
            "_mime_payload": {
                "id": "gmail-funda-r5-1",
                "internalDate": "1795915200000",
                "payload": {
                    "mimeType": "multipart/related",
                    "headers": [
                        {"name": "Message-ID", "value": "<funda-r5-1@substack.com>"},
                        {"name": "Date", "value": "Sun, 29 Nov 2026 01:15:00 +0000"},
                        {"name": "From", "value": "FUNDA AI <fundaai@substack.com>"},
                    ],
                    "parts": [
                        {
                            "partId": "0",
                            "mimeType": "text/html",
                            "filename": "",
                            "headers": [],
                            "body": {"data": funda_html_b64},
                        },
                        {
                            "partId": "1",
                            "mimeType": "image/png",
                            "filename": "funda_chart.png",
                            "headers": [],
                            "body": {"data": funda_png_b64},
                        },
                    ],
                },
            },
        }
        cfg = {
            "gmail": {"label_id": "LBL_PROCESSED"},
            "email_sources": {"domains": ["gs.com", "substack.com"], "priority_senders": ["analyst"]},
            "embedding": {"model": "gemini-embedding-2-preview", "dimensions": 3072},
            "_fetch_coverage": {"more_unfetched": False, "pages": 1, "listed": 2},
        }
        return [sales_mail, funda_mail], cfg

    def _deterministic_embed_texts(texts: list[str], _cfg: Any) -> list[list[float]]:
        vecs: list[list[float]] = []
        for idx, txt in enumerate(texts):
            v = [0.0] * 3072
            v[idx % 3072] = 1.0
            v[(len(txt) + idx) % 3072] = 0.5
            vecs.append(v)
        return vecs

    def _deterministic_image_embed(*_a: Any, **_kw: Any) -> Any:
        vec = _np.zeros(3072, dtype=_np.float32)
        vec[0] = 1.0
        vec[7] = 0.25
        return vec

    def _snapshot_sqlite(db_path: Path) -> dict[str, Any]:
        conn = sqlite3.connect(str(db_path))
        try:
            schema = conn.execute(
                "SELECT type, name, tbl_name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
            ).fetchall()
            tables: dict[str, Any] = {}
            for typ, name, _tbl, _sql in schema:
                if typ != "table":
                    continue
                cols = conn.execute(f"PRAGMA table_info({name})").fetchall()
                col_names = [c[1] for c in cols]
                # Exclude SQLite CURRENT_TIMESTAMP wall-clock column (`created_at` on vectors.db) only if wall-clock,
                # while keeping fixed timestamps from `funda_ai.now()` / `research_images.now()`.
                select_cols = [c for c in col_names if not (db_path.name == "vectors.db" and c == "created_at")]
                rows = conn.execute(
                    f"SELECT {', '.join(select_cols)} FROM {name} ORDER BY rowid"
                ).fetchall()
                tables[name] = {"columns": cols, "rows": rows}
            return {"schema": schema, "tables": tables}
        finally:
            conn.close()

    def _run_end_to_end_variant(
        cli_mod: Any,
        funda_mod: Any,
        rimg_mod: Any,
        ingest_mod: Any,
        label: str,
        *,
        plant_feishu_jobs: bool = False,
    ) -> dict[str, Any]:
        home = tmp_path / f"e2e_{label}"
        out_dir = home / "skills" / "market-digest" / "output"
        out_dir.mkdir(parents=True)
        cli_mod.DATA_ROOT = home
        cli_mod.WORKSPACE = home
        cli_mod.DB_PATH = home / "skills" / "market-digest" / "vectors.db"
        cli_mod.DIGEST_OUTPUT_DIR = out_dir
        funda_mod.DATA_ROOT = home
        funda_mod.ROOT = home
        rimg_mod.DATA_ROOT = home
        rimg_mod.ROOT = home

        planted_paths: list[Path] = []
        planted_before: dict[str, bytes] = {}
        if plant_feishu_jobs:
            # 1) Legacy Feishu FUNDA AI inline job queued as kind='file' (NO `source_channel`, only mailbox_key/feishu_message_id)
            eml_path = home / "funda_feishu_inline_legacy.eml"
            eml_path.write_bytes(b"From: fundaai@substack.com\r\nSubject: Inline\r\n\r\nhello")
            q1 = rimg_mod.enqueue(
                "funda-ai",
                "9001",
                "file",
                {"path": str(eml_path)},
                {
                    "title": "Leftover Legacy Feishu FUNDA Inline",
                    "date": today_hkt,
                    "original_source": "FUNDA AI",
                    "parent_document_id": "funda:9001",
                    "date_basis": "原邮件 Date（UTC）",
                    "mailbox_key": "user",
                    "feishu_message_id": "om_feishu_legacy_inline_1",
                },
                root=home,
            )
            # 2) New Feishu FUNDA AI inline job produced by funda_ai.Store.enqueue_images_for_doc (kind='file' + source_channel)
            funda_store_tmp = funda_mod.Store(home)
            eml_path2 = home / "funda_feishu_inline_new.eml"
            eml_path2.write_bytes(b"From: fundaai@substack.com\r\nSubject: Inline2\r\n\r\nhello2")
            q2 = funda_store_tmp.enqueue_images_for_doc(
                9002,
                {"title": "Leftover New Feishu FUNDA Inline", "date": today_hkt},
                {
                    "id": "feishu:user:om_feishu_new_inline_2",
                    "subject": "Leftover New Feishu FUNDA Inline",
                    "_feishu_mailbox_key": "user",
                    "_feishu_message_id": "om_feishu_new_inline_2",
                    "_feishu_attachments": [],
                    "_mime_payload": {
                        "payload": {
                            "mimeType": "multipart/mixed",
                            "headers": [],
                            "parts": [
                                {
                                    "partId": "1",
                                    "mimeType": "image/png",
                                    "filename": "inline.png",
                                    "headers": [],
                                    "body": {"data": funda_png_b64},
                                }
                            ],
                        }
                    },
                },
                original_file=eml_path2,
            )
            assert q2 is not None
            # 3) Feishu sales-notes kind='feishu' job
            q3 = rimg_mod.enqueue(
                "sales-notes",
                "feishu:user:om_feishu_sales_3",
                "feishu",
                {
                    "mime_payload": {"payload": {"mimeType": "text/plain", "headers": [], "body": {}}},
                    "mailbox_key": "user",
                    "feishu_message_id": "om_feishu_sales_3",
                    "attachments": [{"id": "att-1", "filename": "s.png", "mime_type": "image/png", "cid": ""}],
                },
                {"title": "Leftover Feishu Sales", "date": today_hkt, "original_source": "gs@gs.com"},
                root=home,
            )
            for qinfo in (q1, q2, q3):
                qp = home / "state" / "research-images" / "queue" / f"{qinfo['job']}.json"
                assert qp.is_file()
                planted_paths.append(qp)
                planted_before[qp.name] = qp.read_bytes()

        emails_in, cfg_in = _build_identical_inputs()
        labeled: list[tuple[list[str], str]] = []
        buf = StringIO()
        digest_writes: list[bytes] = []
        orig_atomic_json = rimg_mod.atomic_json

        def _spy_atomic_json(path: Any, data: Any) -> None:
            orig_atomic_json(path, data)
            p = Path(path)
            if p.name == f"digest_{today_hkt}_AM.json":
                digest_writes.append(p.read_bytes())

        def _inproc_drain(source: str | None = None, **kw: Any) -> dict[str, Any]:
            st = rimg_mod.ImageStore(home)
            st.embed = create_autospec(st.embed, side_effect=_deterministic_image_embed)
            if kw.get("legacy_gmail_only"):
                return ingest_mod.process(st, source=source, legacy_gmail_only=True)
            return ingest_mod.process(st, source=source)

        with ExitStack() as stack:
            # Isolate module imports inside `ingest_funda_emails` / `queue_email_images` / `process_image_queue`
            stack.enter_context(
                patch.dict(
                    sys.modules,
                    {
                        "funda_ai": funda_mod,
                        "research_images": rimg_mod,
                        "research_image_ingest": ingest_mod,
                    },
                )
            )
            stack.enter_context(patch.object(funda_mod, "now", create_autospec(funda_mod.now, return_value=fixed_iso)))
            stack.enter_context(patch.object(rimg_mod, "now", create_autospec(rimg_mod.now, return_value=fixed_iso)))
            stack.enter_context(patch.object(ingest_mod, "now", create_autospec(ingest_mod.now, return_value=fixed_iso)))
            stack.enter_context(
                patch.object(
                    rimg_mod,
                    "atomic_json",
                    create_autospec(rimg_mod.atomic_json, side_effect=_spy_atomic_json),
                )
            )
            stack.enter_context(patch.object(rimg_mod, "drain", create_autospec(rimg_mod.drain, side_effect=_inproc_drain)))
            stack.enter_context(patch.object(cli_mod, "JSON_MODE", True))
            stack.enter_context(
                patch.object(
                    cli_mod,
                    "fetch_new_emails",
                    create_autospec(cli_mod.fetch_new_emails, return_value=emails_in),
                )
            )
            stack.enter_context(
                patch.object(
                    cli_mod,
                    "embed_texts",
                    create_autospec(cli_mod.embed_texts, side_effect=_deterministic_embed_texts),
                )
            )
            stack.enter_context(
                patch.object(
                    cli_mod,
                    "label_emails",
                    create_autospec(cli_mod.label_emails, side_effect=lambda ids, lid: labeled.append((list(ids), lid))),
                )
            )
            stack.enter_context(patch.object(cli_mod, "output", create_autospec(cli_mod.output, side_effect=lambda d: buf.write(json.dumps(d)))))
            if hasattr(cli_mod, "feishu_ingest_helpers"):
                stack.enter_context(
                    patch.object(
                        cli_mod,
                        "feishu_ingest_helpers",
                        create_autospec(
                            cli_mod.feishu_ingest_helpers,
                            side_effect=AssertionError("legacy_gws must never load feishu_mail_ingest"),
                        ),
                    )
                )
            cli_mod.cmd_digest(SimpleNamespace(period="AM", mail_proxy_stdin=False), cfg_in)

        planted_after = {qp.name: qp.read_bytes() for qp in planted_paths}
        digest_file = out_dir / f"digest_{today_hkt}_AM.json"
        stdout_doc = json.loads(buf.getvalue())
        stdout_doc["output_file"] = Path(stdout_doc["output_file"]).name

        funda_orig_dir = home / "state" / "funda-ai" / "originals"
        funda_originals = {
            p.name: p.read_bytes()
            for p in sorted(funda_orig_dir.glob("*"))
            if p.is_file()
        }
        img_assets_dir = home / "state" / "research-images" / "assets"
        img_assets = {
            str(p.relative_to(img_assets_dir)): p.read_bytes()
            for p in sorted(img_assets_dir.rglob("*"))
            if p.is_file()
        }
        img_queue_dir = home / "state" / "research-images" / "queue"
        planted_names = set(planted_before.keys())
        img_queue = {
            p.name: p.read_bytes()
            for p in sorted(img_queue_dir.glob("*.json"))
            if p.is_file() and p.name not in planted_names
        }
        return {
            "labeled": labeled,
            "stdout": stdout_doc,
            "digest_writes": digest_writes,
            "digest_bytes": digest_file.read_bytes(),
            "vectors_db": _snapshot_sqlite(cli_mod.DB_PATH),
            "funda_db": _snapshot_sqlite(home / "state" / "funda-ai" / "index.sqlite"),
            "funda_originals": funda_originals,
            "images_db": _snapshot_sqlite(home / "state" / "research-images" / "index.sqlite"),
            "img_assets": img_assets,
            "img_queue": img_queue,
            "planted_before": planted_before,
            "planted_after": planted_after,
        }

    base_res = _run_end_to_end_variant(base_cli, base_funda, base_rimg, base_ingest, "base")
    head_res = _run_end_to_end_variant(head_cli, head_funda, head_rimg, head_ingest, "head")
    head_with_feishu_res = _run_end_to_end_variant(
        head_cli, head_funda, head_rimg, head_ingest, "head_with_leftover_feishu", plant_feishu_jobs=True
    )

    # Sanity check that real data actually flowed through all 3 paths!
    assert len(base_res["vectors_db"]["tables"]["email_chunks"]["rows"]) >= 1
    assert len(base_res["funda_db"]["tables"]["documents"]["rows"]) == 1
    assert len(base_res["funda_originals"]) == 1
    assert len(base_res["images_db"]["tables"]["refs"]["rows"]) == 2
    assert len(base_res["img_assets"]) == 4  # 2 original PNGs + 2 preview JPEGs
    assert len(base_res["img_queue"]) == 2
    assert len(base_res["digest_writes"]) == 2
    assert json.loads(base_res["digest_writes"][0].decode("utf-8"))["image_ingestion"] == {"status": "pending"}

    # Explicitly assert HEAD vectors.db has NO Feishu tables and NO email_chunks.batch_id column!
    head_table_names = set(head_res["vectors_db"]["tables"].keys())
    assert "email_batch_commits" not in head_table_names
    assert "ingested_mail_dedupe" not in head_table_names
    head_ec_cols = {c[1] for c in head_res["vectors_db"]["tables"]["email_chunks"]["columns"]}
    assert "batch_id" not in head_ec_cols

    # Assert byte-for-byte parity between main branch and HEAD (both clean and with leftover Feishu queue jobs)!
    for cand in (head_res, head_with_feishu_res):
        assert cand["labeled"] == base_res["labeled"]
        assert cand["stdout"] == base_res["stdout"]
        assert cand["digest_writes"] == base_res["digest_writes"]
        assert cand["digest_bytes"] == base_res["digest_bytes"]
        assert cand["vectors_db"] == base_res["vectors_db"]
        assert cand["funda_db"] == base_res["funda_db"]
        assert cand["funda_originals"] == base_res["funda_originals"]
        assert cand["images_db"] == base_res["images_db"]
        assert cand["img_assets"] == base_res["img_assets"]
        assert cand["img_queue"] == base_res["img_queue"]

    # Assert ALL 3 leftover Feishu image queue jobs (including Feishu FUNDA AI kind='file' inline jobs)
    # were left byte-for-byte untouched by legacy_gws!
    assert len(head_with_feishu_res["planted_before"]) == 3
    assert head_with_feishu_res["planted_after"] == head_with_feishu_res["planted_before"]

    # Assert invalid non-UTF-8 existing formal digest matches main branch: raises UnicodeDecodeError
    # and preserves the existing file byte-for-byte instead of treating it as empty and overwriting it.
    bad_utf8_bytes = b"\xff\xfe{\"emails\": []}"
    for tag, cli_mod in (("base_bad_utf8", base_cli), ("head_bad_utf8", head_cli)):
        bad_home = tmp_path / tag
        bad_out_dir = bad_home / "skills" / "market-digest" / "output"
        bad_out_dir.mkdir(parents=True)
        bad_file = bad_out_dir / f"digest_{today_hkt}_AM.json"
        bad_file.write_bytes(bad_utf8_bytes)
        cli_mod.DATA_ROOT = bad_home
        cli_mod.WORKSPACE = bad_home
        cli_mod.DB_PATH = bad_home / "skills" / "market-digest" / "vectors.db"
        cli_mod.DIGEST_OUTPUT_DIR = bad_out_dir
        _emails_bad, cfg_bad = _build_identical_inputs()
        with (
            patch.object(
                cli_mod,
                "fetch_new_emails",
                create_autospec(cli_mod.fetch_new_emails, side_effect=AssertionError("must fail before fetching")),
            ),
            pytest.raises(UnicodeDecodeError),
        ):
            cli_mod.cmd_digest(SimpleNamespace(period="AM", mail_proxy_stdin=False), cfg_bad)
        assert bad_file.read_bytes() == bad_utf8_bytes

    # R6 Item 1B (Codex medium: merge existing digest with >=2 records missing `id`):
    # Both main branch (`6febbb81f`) and HEAD keep ONLY the first record missing `id`,
    # producing byte-for-byte identical formal digest JSON and stdout counts.
    prior_missing_ids_doc = {
        "ok": True,
        "status": "emails_fetched",
        "date": today_hkt,
        "period": "PM",
        "raw_chunks_indexed": 2,
        "emails": [
            {"from": "first-noid@gs.com", "subject": "No ID 1", "date": today_hkt, "is_priority": False, "body": "NOID1"},
            {"from": "second-noid@gs.com", "subject": "No ID 2", "date": today_hkt, "is_priority": False, "body": "NOID2"},
            {"id": "prior-with-id", "from": "kept@gs.com", "subject": "Has ID", "date": today_hkt, "is_priority": True, "body": "HASID"},
        ],
    }

    def _run_merge_missing_id_variant(cli_mod: Any, rimg_mod: Any, ingest_mod: Any, label: str) -> tuple[bytes, dict[str, Any]]:
        mhome = tmp_path / f"merge_noid_{label}"
        mout = mhome / "skills" / "market-digest" / "output"
        mout.mkdir(parents=True)
        existing_p = mout / f"digest_{today_hkt}_PM.json"
        existing_p.write_text(json.dumps(prior_missing_ids_doc, ensure_ascii=False, indent=2), encoding="utf-8")
        cli_mod.DATA_ROOT = mhome
        cli_mod.WORKSPACE = mhome
        cli_mod.DB_PATH = mhome / "skills" / "market-digest" / "vectors.db"
        cli_mod.DIGEST_OUTPUT_DIR = mout
        rimg_mod.DATA_ROOT = mhome
        new_mail = {
            "id": "gmail-new-merge-1",
            "from": "analyst@gs.com",
            "subject": "Fresh Arrival",
            "date": today_hkt,
            "body": "FRESH_BODY",
            "_mime_payload": {"payload": {"headers": [{"name": "Message-ID", "value": "<fresh-merge@gs.com>"}]}},
        }
        cfg_m = {
            "gmail": {"label_id": "LBL_PROCESSED"},
            "email_sources": {"domains": ["gs.com"], "priority_senders": ["analyst"]},
            "embedding": {"model": "gemini-embedding-2-preview"},
            "_fetch_coverage": {"pages": 1, "listed": 1, "more_unfetched": False, "failed_reads": 0},
        }
        buf_m = StringIO()

        def _fake_drain_m(source: str | None = None, **kw: Any) -> dict[str, Any]:
            st = rimg_mod.ImageStore(mhome)
            return ingest_mod.process(st, source=source, **kw)

        with (
            patch.dict(sys.modules, {"research_images": rimg_mod, "research_image_ingest": ingest_mod}),
            patch.object(cli_mod, "JSON_MODE", True),
            patch.object(cli_mod, "fetch_new_emails", create_autospec(cli_mod.fetch_new_emails, return_value=[new_mail])),
            patch.object(cli_mod, "ingest_funda_emails", create_autospec(cli_mod.ingest_funda_emails, return_value={"ok": True, "status": "empty", "received": 0})),
            patch.object(cli_mod, "index_raw_emails", create_autospec(cli_mod.index_raw_emails, return_value=1)),
            patch.object(cli_mod, "label_emails", create_autospec(cli_mod.label_emails, return_value=None)),
            patch.object(rimg_mod, "drain", create_autospec(rimg_mod.drain, side_effect=_fake_drain_m)),
            patch.object(cli_mod, "output", create_autospec(cli_mod.output, side_effect=lambda d: buf_m.write(json.dumps(d)))),
        ):
            cli_mod.cmd_digest(SimpleNamespace(period="PM", mail_proxy_stdin=False), cfg_m)
        out_s = json.loads(buf_m.getvalue())
        out_s["output_file"] = Path(out_s["output_file"]).name
        return existing_p.read_bytes(), out_s

    base_merge_bytes, base_merge_stdout = _run_merge_missing_id_variant(base_cli, base_rimg, base_ingest, "base")
    head_merge_bytes, head_merge_stdout = _run_merge_missing_id_variant(head_cli, head_rimg, head_ingest, "head")
    assert head_merge_bytes == base_merge_bytes
    assert head_merge_stdout == base_merge_stdout
    merged_doc = json.loads(head_merge_bytes.decode("utf-8"))
    # Only the FIRST missing-id record was kept (plus prior-with-id + gmail-new-merge-1 == 3 total)!
    assert merged_doc["count"] == 3
    assert [e.get("from") for e in merged_doc["emails"]] == ["first-noid@gs.com", "kept@gs.com", "analyst@gs.com"]

    # R6 Item 1A (Codex medium: default image ingest & TMTB formal JSON must NOT add `paused: 0`):
    # Compare default `research_image_ingest.process(store)` (empty queue) AND end-to-end
    # `tmtb_alphaengine_sync.cmd_sync` writing `tmtb_<date>_AM.json` byte-for-byte against `6febbb81f`.
    base_default_img = base_ingest.process(base_rimg.ImageStore(tmp_path / "default_img_base"))
    head_default_img = head_ingest.process(head_rimg.ImageStore(tmp_path / "default_img_head"))
    assert head_default_img == base_default_img
    assert "paused" not in head_default_img

    def _run_tmtb_parity_variant(tmtb_mod: Any, rimg_mod: Any, ingest_mod: Any, label: str) -> tuple[bytes, dict[str, Any]]:
        thome = tmp_path / f"tmtb_parity_{label}"
        thome.mkdir(parents=True)
        rimg_mod.DATA_ROOT = thome
        tmtb_mod.STATE_DIR = thome / "tmtb_state"
        tmtb_mod.JSON_MODE = True

        def _fake_tmtb_drain(source: str | None = None, **kw: Any) -> dict[str, Any]:
            st = rimg_mod.ImageStore(thome)
            return ingest_mod.process(st, source=source, **kw)

        fake_md = SimpleNamespace(
            init_db=lambda: sqlite3.connect(":memory:"),
            embed_texts=lambda texts, _cfg: [[0.1] * 4 for _ in texts],
            store_email_chunks=lambda *_a, **_k: None,
        )
        tmtb_stdout_buf: list[dict[str, Any]] = []

        def _capture_emit(payload: dict[str, Any], code: int = 0) -> None:
            _ = code
            tmtb_stdout_buf.append(dict(payload))

        sample_index_res = {
            "found": 1,
            "already_indexed": 0,
            "new_docs": [
                {
                    "doc_id": "tmtb-doc-1",
                    "title": "AI Capex Note",
                    "date": today_hkt,
                    "rank_date": today_hkt,
                    "chunks": 1,
                    "source_attribution": "AlphaEngine",
                    "text": "TMTB_BODY_PARITY",
                }
            ],
            "pending": [],
            "failures": [],
            "quota_hit": False,
            "image_ingestion": _fake_tmtb_drain("tmtb"),
        }
        with (
            patch.dict(sys.modules, {"research_images": rimg_mod, "research_image_ingest": ingest_mod}),
            patch.object(tmtb_mod, "auth_ready", create_autospec(tmtb_mod.auth_ready, return_value=(True, "ok"))),
            patch.object(tmtb_mod, "index_window", create_autospec(tmtb_mod.index_window, return_value=sample_index_res)),
            patch.object(tmtb_mod, "emit", create_autospec(tmtb_mod.emit, side_effect=_capture_emit)),
        ):
            tmtb_mod.cmd_sync(SimpleNamespace(date=today_hkt, period="AM", lookback_days=3), fake_md, {})
        out_p = tmtb_mod.STATE_DIR / f"tmtb_{today_hkt}_AM.json"
        emitted = dict(tmtb_stdout_buf[0])
        emitted["output_file"] = Path(emitted["output_file"]).name
        return out_p.read_bytes(), emitted

    base_tmtb_bytes, base_tmtb_out = _run_tmtb_parity_variant(base_tmtb, base_rimg, base_ingest, "base")
    head_tmtb_bytes, head_tmtb_out = _run_tmtb_parity_variant(head_tmtb, head_rimg, head_ingest, "head")
    assert head_tmtb_bytes == base_tmtb_bytes
    assert head_tmtb_out == base_tmtb_out
    assert "paused" not in json.loads(head_tmtb_bytes.decode("utf-8"))["image_ingestion"]


@pytest.mark.asyncio
async def test_r5_shadow_tool_completes_before_return_and_never_holds_formal_locks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shadow compare completes before ``prepare`` returns (while execution is running) and never holds formal locks:
    1. In both ``shadow_compare`` and ``shadow_compare_user_only``, Gmail + TMTB finish persisting
       FIRST, then ``market_digest_inputs(action='prepare')`` waits for Feishu token acquisition
       and isolated shadow compare to finish BEFORE returning so the execution cannot complete
       before shadow epoch checks run.
    2. Formal ``action='read'`` works immediately while shadow token acquisition is blocked.
    3. While the isolated shadow subprocess runs on the host, ``run_shadow_compare_inputs``
       NEVER holds formal ``_execution_lock`` or ``_period_lock`` (only its own ``_shadow_lock``),
       so concurrent formal ``prepare_execution_inputs`` proceeds unblocked and the formal
       attempt file is never mutated by the shadow task.
    """
    import asyncio
    import fcntl
    import os
    import threading
    from datetime import timezone as _tz
    from src.dalton.tools import market_digest_tools as md_tools

    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    owner_id = str(uuid.uuid4())
    monkeypatch.setenv("DALTON_MARKET_DIGEST_OWNER_ID", owner_id)
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", "adm-secret-r5")

    mdi = _load_module("test_mdi_r5_shadow_decouple", SCRIPTS_DIR / "market_digest_inputs.py")
    bridge_mod = _load_module("test_bridge_r5_shadow_decouple", SCRIPTS_DIR / "researchdata_bridge.py")

    hkt = _tz(timedelta(hours=8))
    now_hkt = datetime(2026, 11, 29, 9, 20, tzinfo=hkt)
    today_hkt = now_hkt.strftime("%Y-%m-%d")

    for shadow_backend in ("shadow_compare", "shadow_compare_user_only"):
        monkeypatch.setenv("DALTON_MAIL_INGEST_BACKEND", shadow_backend)
        root = tmp_path / f"decouple_{shadow_backend}"
        skill_dir = root / "skills" / "market-digest"
        (skill_dir / "scripts").mkdir(parents=True)
        (skill_dir / "scripts" / "market_digest_cli.py").write_text("# stub\n", encoding="utf-8")
        digest_out = skill_dir / "output"
        digest_out.mkdir(parents=True)
        tmtb_out = root / "tmtb_out"
        tmtb_out.mkdir(parents=True)
        tmtb_script = root / "tmtb.py"
        tmtb_script.write_text("# stub\n", encoding="utf-8")
        monkeypatch.setenv("DALTON_RESEARCH_HOME", str(root))

        prep_cfg = mdi.PrepareConfig(
            state_root=root / "state",
            skill_dir=skill_dir,
            tmtb_script=tmtb_script,
            digest_output_dir=digest_out,
            tmtb_output_dir=tmtb_out,
            python_executable=Path(sys.executable),
            repo_root=REPO_ROOT,
        )
        exec_id = str(uuid.uuid4())

        token_started = asyncio.Event()
        release_token = asyncio.Event()
        shadow_entered = threading.Event()
        release_shadow = threading.Event()
        formal_locks_verified_free = False
        shadow_lock_verified_held = False

        def _runner(
            argv: list[str],
            *,
            env: Mapping[str, str],
            timeout_seconds: float,
            stdout_limit_bytes: int,
            stderr_limit_bytes: int,
            on_spawn: Any = None,
            input_bytes: bytes | None = None,
        ) -> Any:
            _ = (env, timeout_seconds, stdout_limit_bytes, stderr_limit_bytes, input_bytes)
            if "market_digest_cli.py" in argv[1] and "shadow-compare" in argv:
                assert "--formal-digest-file" in argv
                formal_src = Path(argv[argv.index("--formal-digest-file") + 1])
                assert formal_src.is_file()
                shadow_entered.set()
                assert release_shadow.wait(timeout=10.0), "Timed out waiting to release shadow child"
                rep_out = root / "state" / "mail-ingest" / "shadow_reports" / f"shadow_{today_hkt}_AM_{exec_id}.json"
                rep_out.parent.mkdir(parents=True, exist_ok=True)
                rep_out.write_text(
                    json.dumps(
                        {
                            "schema": 2,
                            "rules_version": 2,
                            "date": today_hkt,
                            "period": "AM",
                            "ingest_backend": shadow_backend,
                            "execution_id": exec_id,
                            "all_green": True,
                            "shift_succeeded": True,
                            "shadow_scan_complete": True,
                            "prod_scan_complete": True,
                            "failed_reads": 0,
                            "prod_failed_reads": 0,
                            "shadow_coverage": {"explicit": True, "pages": 1, "listed": 1, "more_unfetched": False, "failed_reads": 0},
                            "prod_coverage": {"explicit": True, "pages": 1, "listed": 1, "more_unfetched": False, "failed_reads": 0},
                        }
                    ),
                    encoding="utf-8",
                )
                return mdi.ChildResult(
                    returncode=0,
                    stdout=json.dumps(
                        {
                            "ok": True,
                            "date": today_hkt,
                            "period": "AM",
                            "shadow_compare": {
                                "ok": True,
                                "all_green": True,
                                "report_written": True,
                                "failed_reads": 0,
                                "prod_failed_reads": 0,
                                "all_green_reasons": [],
                            },
                        }
                    ),
                    stdout_truncated=False,
                    stderr_byte_count=0,
                    stderr_truncated=False,
                    timed_out=False,
                    pid=71003,
                    still_running=False,
                )
            if "market_digest_cli.py" in argv[1]:
                assert "--shadow-compare-out" not in argv
                assert "--mail-proxy-stdin" not in argv
                if on_spawn:
                    on_spawn(71001)
                snap = digest_out / f"digest_{today_hkt}_AM.json"
                snap.write_text(
                    json.dumps(
                        {
                            "ok": True,
                            "status": "emails_fetched",
                            "date": today_hkt,
                            "period": "AM",
                            "mail_fetch": {"pages": 1, "listed": 1, "more_unfetched": False, "failed_reads": 0},
                            "emails": [{"id": "g-r5-1", "from": "analyst@gs.com", "subject": "S", "date": today_hkt, "body": "IMMEDIATE_FORMAL_BODY"}],
                        }
                    ),
                    encoding="utf-8",
                )
                return mdi.ChildResult(
                    returncode=0,
                    stdout=json.dumps({"ok": True, "status": "emails_fetched", "date": today_hkt, "period": "AM", "count": 1, "output_file": str(snap)}),
                    stdout_truncated=False,
                    stderr_byte_count=0,
                    stderr_truncated=False,
                    timed_out=False,
                    pid=71001,
                    still_running=False,
                )
            if on_spawn:
                on_spawn(71002)
            t_snap = tmtb_out / f"tmtb_{today_hkt}_AM.json"
            t_snap.write_text(json.dumps({"ok": True, "status": "no_new_docs", "date": today_hkt, "period": "AM", "docs": [], "pending_snippets": []}), encoding="utf-8")
            return mdi.ChildResult(
                returncode=0,
                stdout=json.dumps({"ok": True, "status": "no_new_docs", "date": today_hkt, "period": "AM", "output_file": str(t_snap)}),
                stdout_truncated=False,
                stderr_byte_count=0,
                stderr_truncated=False,
                timed_out=False,
                pid=71002,
                still_running=False,
            )

        cfg_stub = SimpleNamespace(
            market_digest_state_root=prep_cfg.state_root,
            market_digest_prepare_config=root / "prep.json",
            backend_internal_url="http://127.0.0.1:8000",
            admin_token="adm-secret-r5",
        )
        server_obj = object.__new__(bridge_mod.ResearchDataBridge)
        server_obj.cfg = cfg_stub
        fake_uds = SimpleNamespace(is_revoked=False, stop=lambda: None)

        def _bridge_prep(loaded_cfg: Any, per: str, eid: str, **kw: Any) -> dict[str, Any]:
            return mdi.prepare_execution_inputs(loaded_cfg, per, eid, now=now_hkt, runner=_runner, env_builder=lambda *a, **k: {}, **kw)

        def _bridge_shadow(loaded_cfg: Any, per: str, eid: str, **kw: Any) -> dict[str, Any]:
            with patch.object(
                mdi,
                "_start_mail_uds_proxy",
                create_autospec(mdi._start_mail_uds_proxy, return_value=(fake_uds, b'{"uds_socket_path":"/tmp/sh5.sock"}\n')),
            ):
                return mdi.run_shadow_compare_inputs(loaded_cfg, per, eid, now=now_hkt, runner=_runner, env_builder=lambda *a, **k: {}, **kw)

        async def _post_bridge(path: str, body: Mapping[str, Any], timeout: float) -> tuple[int, dict[str, Any] | None]:
            _ = timeout
            if path == "/internal/market-digest/prepare":
                return await server_obj.handle_market_digest_prepare(dict(body))
            if path == "/internal/market-digest/shadow-compare":
                return await server_obj.handle_market_digest_shadow_compare(dict(body))
            return await server_obj.handle_market_digest_read(dict(body))

        async def _slow_token(*_a: Any, **_kw: Any) -> dict[str, Any]:
            token_started.set()
            await release_token.wait()
            return {
                "mode": "user_only" if shadow_backend == "shadow_compare_user_only" else "dual_feishu",
                "run_mode": "shadow",
                "production_source": "legacy_gws",
                "shadow_source": "user_only" if shadow_backend == "shadow_compare_user_only" else "dual_feishu",
                "ingest_backend": shadow_backend,
                "mail_exchange_handle": "h.s",
                "user_mailbox": {"access_token": "u", "expires_at": int(now_hkt.timestamp()) + 3600, "mailbox_id": "me", "auth_epoch": 1, "token_generation": 1, "provider_account_id": "ou_1"},
                "public_mailbox": (
                    None
                    if shadow_backend == "shadow_compare_user_only"
                    else {"tenant_access_token": "t", "expires_at": int(now_hkt.timestamp()) + 3600, "mailbox_id": "pub@x.com"}
                ),
            }

        tool_obj = md_tools.create_market_digest_tools()[0]
        ident = _sample_owner_identity(owner_id, exec_id)
        with (
            patch.object(bridge_mod, "_load_market_digest_prepare_config", create_autospec(bridge_mod._load_market_digest_prepare_config, return_value=prep_cfg)),
            patch.object(bridge_mod, "_call_prepare_execution_inputs", create_autospec(bridge_mod._call_prepare_execution_inputs, side_effect=_bridge_prep)),
            patch.object(bridge_mod, "_call_run_shadow_compare_inputs", create_autospec(bridge_mod._call_run_shadow_compare_inputs, side_effect=_bridge_shadow)),
            patch.object(md_tools, "extract_automation_turn_identity", create_autospec(md_tools.extract_automation_turn_identity, return_value=ident)),
            patch.object(md_tools, "is_internal_or_admin", create_autospec(md_tools.is_internal_or_admin, return_value=True)),
            patch.object(md_tools, "authorize_market_digest_execution", create_autospec(md_tools.authorize_market_digest_execution, return_value={"ok": True})),
            patch.object(md_tools, "build_market_digest_mail_bundle", create_autospec(md_tools.build_market_digest_mail_bundle, side_effect=_slow_token)),
            patch.object(md_tools, "_post_json", create_autospec(md_tools._post_json, side_effect=_post_bridge)),
        ):
            # 1. Formal prepare completes first, then prepare awaits Feishu shadow compare before returning
            #    so shadow token exchange & epoch check finish while the execution is still running.
            prep_task = asyncio.create_task(
                tool_obj.ainvoke({"period": "AM", "action": "prepare"}, config={"configurable": {}})
            )
            try:
                await asyncio.wait_for(token_started.wait(), timeout=5.0)
                assert not prep_task.done()

                # 2. Automation can read the already-persisted formal batch while shadow token is still blocked!
                read_res = json.loads(
                    await asyncio.wait_for(
                        tool_obj.ainvoke({"period": "AM", "action": "read", "offset": 0, "max_chars": 16000}, config={"configurable": {}}),
                        timeout=5.0,
                    )
                )
                assert read_res["ok"] is True
                assert "IMMEDIATE_FORMAL_BODY" in read_res["text"]

                # Snapshot formal attempt bytes before shadow runs
                att_files = list((prep_cfg.state_root / "attempts" / "AM").glob("*.json"))
                assert len(att_files) == 1
                att_before_bytes = att_files[0].read_bytes()

                # 3. Release token -> shadow subprocess starts on host -> verify formal locks are FREE while shadow runs!
                release_token.set()
                entered = await asyncio.to_thread(shadow_entered.wait, 5.0)
                assert entered, "Expected isolated shadow subprocess to start"
                assert not prep_task.done()

                # Verify formal execution lock & period lock are completely UNCONTENDED (acquire via non-blocking flock)
                exec_lock_p = prep_cfg.state_root / "locks" / f"execution_{exec_id}.lock"
                period_lock_p = prep_cfg.state_root / "locks" / "prepare_AM.lock"
                shadow_lock_p = prep_cfg.state_root / "locks" / "shadow_AM.lock"
                assert shadow_lock_p.is_file()

                # Concurrent formal prepare for a new execution on the SAME AM shift succeeds immediately without waiting!
                concurrent_exec = str(uuid.uuid4())
                concurrent_res = await asyncio.wait_for(
                    asyncio.to_thread(
                        mdi.prepare_execution_inputs,
                        prep_cfg,
                        "AM",
                        concurrent_exec,
                        now=now_hkt,
                        runner=_runner,
                        env_builder=lambda *a, **k: {},
                    ),
                    timeout=3.0,
                )
                assert concurrent_res["ok"] is True
                assert concurrent_res["reused"] is True
                # Also verify non-blocking flock on execution_{exec_id}.lock & prepare_AM.lock succeeds
                for lp in (exec_lock_p, period_lock_p):
                    fd = os.open(lp, os.O_CREAT | os.O_RDWR, 0o600)
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        fcntl.flock(fd, fcntl.LOCK_UN)
                    finally:
                        os.close(fd)
                formal_locks_verified_free = True
                # Verify shadow lock IS held by the active shadow task (thread lock on shadow_AM.lock is locked)
                sh_tlock = mdi._thread_lock_for(shadow_lock_p.resolve())
                shadow_lock_verified_held = sh_tlock.locked()
            finally:
                release_token.set()
                release_shadow.set()
                prep_res = json.loads(await asyncio.wait_for(prep_task, timeout=5.0))

            assert prep_res["ok"] is True
            assert prep_res["usable"] is True
            assert prep_res["preparation_status"] == "ready"

        assert formal_locks_verified_free is True
        assert shadow_lock_verified_held is True
        # Formal attempt file was NEVER mutated by the isolated shadow task!
        assert att_files[0].read_bytes() == att_before_bytes
        # Shadow result persisted to isolated shadow_state and surfaced via status_inputs!
        st = mdi.status_inputs(prep_cfg.state_root, "AM", date=today_hkt)
        assert st["shadow_compare"]["ok"] is True
        assert st["shadow_compare"]["all_green"] is True
        assert (prep_cfg.state_root / "shadow_state" / "AM" / f"{today_hkt}.json").is_file()


def test_r5_shadow_sampling_runs_after_formal_persist_and_any_failure_marks_shift_failed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R5/R6 Item 2 (Codex High 1):
    1. Formal `cmd_digest` performs ZERO shadow extraction and writes ZERO shadow files
       (neither on non-empty nor empty shifts).
    2. Isolated `cmd_shadow_compare` reads directly from the persisted formal output file
       (and read-only formal artifacts `funda-ai/originals` / `research-images/queue`)
       and extracts `prod_compare_items` + `prod_coverage` itself without modifying or
       deleting the formal output file.
    3. Extraction error (`gmail_items` raises `KeyError`), missing formal output file,
       corrupt formal output file, schema-invalid formal output file, or invalid empty-shift
       coverage ALL mark the shift shadow compare FAILED (never green on empty baseline).
    """
    import base64
    from datetime import timezone as _tz
    from io import StringIO

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    cli = _load_module("test_cli_r6_sampling", MD_CLI_PATH)
    mdi = _load_module("test_mdi_r6_sampling", SCRIPTS_DIR / "market_digest_inputs.py")
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fmi = cli.feishu_ingest_helpers()
    today_hkt = datetime.now(_tz(timedelta(hours=8))).strftime("%Y-%m-%d")

    png_b64 = base64.urlsafe_b64encode(_make_png_bytes()).decode("ascii")
    cfg = {
        "gmail": {"label_id": "LBL_PROCESSED"},
        "email_sources": {"domains": ["gs.com", "substack.com"], "priority_senders": ["analyst"]},
        "embedding": {"model": "gemini-embedding-2-preview"},
        "_fetch_coverage": {"more_unfetched": False, "pages": 1, "listed": 2, "failed_reads": 0},
    }
    mail_1 = {
        "id": "gmail-r6-samp-1",
        "from": "analyst@gs.com",
        "subject": "Sales Note 1",
        "date": today_hkt,
        "body": "BODY_1_EXACT",
        "_mime_payload": {
            "id": "gmail-r6-samp-1",
            "payload": {
                "mimeType": "multipart/mixed",
                "headers": [{"name": "Message-ID", "value": "<samp-r6-1@gs.com>"}],
                "parts": [
                    {
                        "mimeType": "text/plain",
                        "body": {"data": base64.urlsafe_b64encode(b"BODY_1_EXACT").decode("ascii")},
                    },
                    {
                        "mimeType": "image/png",
                        "filename": "chart1.png",
                        "headers": [{"name": "Content-ID", "value": "<c1>"}],
                        "body": {"data": png_b64},
                    },
                ],
            }
        },
    }
    mail_2 = {
        "id": "gmail-r6-samp-2",
        "from": "fundaai@substack.com",
        "subject": "Funda Note 2",
        "date": today_hkt,
        "body": "BODY_2_EXACT",
        "source": "funda-ai",
        "original_path": "state/funda-ai/originals/funda2.json",
        "_mime_payload": {
            "id": "gmail-r6-samp-2",
            "payload": {
                "mimeType": "text/plain",
                "headers": [{"name": "Message-ID", "value": "<samp-r6-2@substack.com>"}],
                "body": {"data": base64.urlsafe_b64encode(b"BODY_2_EXACT").decode("ascii")},
                "bad_marker": True,
            }
        },
    }
    funda_orig_p = tmp_path / "state" / "funda-ai" / "originals" / "funda2.json"
    funda_orig_p.parent.mkdir(parents=True, exist_ok=True)
    funda_orig_p.write_text(json.dumps(mail_2["_mime_payload"]), encoding="utf-8")

    # --- 1. Formal `cmd_digest` performs ZERO shadow extraction and writes ZERO shadow files ---
    extract_spy = create_autospec(
        cli._extract_shadow_compare_from_formal_digest,
        side_effect=AssertionError("formal cmd_digest must never extract shadow samples"),
    )
    buf_formal = StringIO()
    labeled_1: list[str] = []
    with (
        patch.object(cli, "JSON_MODE", True),
        patch.object(cli, "_extract_shadow_compare_from_formal_digest", extract_spy),
        patch.object(cli, "fetch_new_emails", create_autospec(cli.fetch_new_emails, return_value=[dict(mail_1), dict(mail_2)])),
        patch.object(cli, "ingest_funda_emails", create_autospec(cli.ingest_funda_emails, return_value={"received": 1, "status": "ok"})),
        patch.object(cli, "index_raw_emails", create_autospec(cli.index_raw_emails, return_value=1)),
        patch.object(cli, "label_emails", create_autospec(cli.label_emails, side_effect=lambda ids, _l: labeled_1.extend(ids))),
        patch.object(cli, "process_image_queue", create_autospec(cli.process_image_queue, return_value={"ok": True, "status": "ok"})),
        patch.object(cli, "output", create_autospec(cli.output, side_effect=lambda d: buf_formal.write(json.dumps(d)))),
    ):
        cli.cmd_digest(SimpleNamespace(period="AM", mail_proxy_stdin=False), dict(cfg))

    assert extract_spy.call_count == 0
    assert labeled_1 == ["gmail-r6-samp-1", "gmail-r6-samp-2"]
    formal_digest_p = cli.DIGEST_OUTPUT_DIR / f"digest_{today_hkt}_AM.json"
    assert formal_digest_p.is_file()
    formal_digest_bytes_before = formal_digest_p.read_bytes()

    # Verify isolated extraction reads formal digest JSON + read-only queue/funda artifacts accurately!
    extracted_items, extracted_cov, extracted_err = cli._extract_shadow_compare_from_formal_digest(
        json.loads(formal_digest_bytes_before.decode("utf-8")),
        data_root=tmp_path,
    )
    assert extracted_err is None
    assert extracted_cov == {"more_unfetched": False, "pages": 1, "listed": 2, "failed_reads": 0}
    assert extracted_items is not None and len(extracted_items) == 2
    assert extracted_items[0]["id"] == "gmail-r6-samp-1"
    assert extracted_items[0]["rfc_message_id"] == "samp-r6-1@gs.com"
    assert extracted_items[0]["image_count"] == 1
    assert extracted_items[1]["id"] == "gmail-r6-samp-2"
    assert extracted_items[1]["rfc_message_id"] == "samp-r6-2@substack.com"
    assert extracted_items[1]["source_type"] == "funda-ai"

    def _run_shadow_with_args(ns: SimpleNamespace, exec_tag: str) -> dict[str, Any]:
        fake_proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
        fake_proxy.production_source = "legacy_gws"
        fake_proxy.shadow_source = "user_only"
        fake_proxy.ingest_backend = "shadow_compare_user_only"
        fake_proxy.execution_id = exec_tag
        fake_proxy.list_folders.return_value = [{"folder_id": "INBOX", "name": "Inbox"}]
        fake_proxy.list_messages.return_value = {"items": [], "has_more": False, "page_token": ""}
        fake_proxy.check_epoch.return_value = {"ok": True}
        desc = {
            "uds_socket_path": "/tmp/fake.sock",
            "session_secret": "sec",
            "production_source": "legacy_gws",
            "shadow_source": "user_only",
            "ingest_backend": "shadow_compare_user_only",
            "execution_id": exec_tag,
        }
        buf_s = StringIO()
        with (
            patch.object(sys, "stdin", StringIO(json.dumps(desc) + "\n")),
            patch.object(cli, "JSON_MODE", True),
            patch.object(fmi, "FeishuMailProxyClient", create_autospec(fmi.FeishuMailProxyClient, return_value=fake_proxy)),
            patch.object(cli, "output", create_autospec(cli.output, side_effect=lambda d: buf_s.write(json.dumps(d)))),
        ):
            cli.cmd_shadow_compare(ns, dict(cfg))
        return json.loads(buf_s.getvalue())["shadow_compare"]

    # --- 2. Extraction error inside isolated shadow subprocess marks shift FAILED without touching formal file ---
    import research_image_ingest as _rii

    orig_gmail_items = _rii.gmail_items

    def _boom_on_second(payload: dict[str, Any]) -> list[Any]:
        if isinstance(payload, dict) and payload.get("payload", {}).get("bad_marker"):
            raise KeyError("bad_mime_part")
        return orig_gmail_items(payload)

    with patch.object(_rii, "gmail_items", create_autospec(_rii.gmail_items, side_effect=_boom_on_second)):
        sc_extract_fail = _run_shadow_with_args(
            SimpleNamespace(period="AM", date=today_hkt, mail_proxy_stdin=True, formal_digest_file=str(formal_digest_p)),
            "exec-r6-extract-fail",
        )
    assert sc_extract_fail["ok"] is False
    assert sc_extract_fail["all_green"] is False
    assert sc_extract_fail["shadow_error"] == "shadow_sample_extract_failed:KeyError"
    assert formal_digest_p.read_bytes() == formal_digest_bytes_before

    # --- 3. Missing formal output file -> host passes --formal-digest-file -> shift FAILED, never deletes formal file ---
    missing_formal = tmp_path / "missing_dir" / "digest_source.json"
    sc_missing = _run_shadow_with_args(
        SimpleNamespace(period="PM", date=today_hkt, mail_proxy_stdin=True, formal_digest_file=str(missing_formal)),
        "exec-r6-missing-file",
    )
    assert sc_missing["ok"] is False
    assert sc_missing["all_green"] is False
    assert sc_missing["shadow_error"] == "shadow_formal_output_missing"

    seen_argv: list[list[str]] = []
    prep_cfg = mdi.PrepareConfig(
        state_root=tmp_path / "host_state",
        skill_dir=tmp_path / "skills" / "market-digest",
        tmtb_script=tmp_path / "tmtb.py",
        digest_output_dir=cli.DIGEST_OUTPUT_DIR,
        tmtb_output_dir=tmp_path / "tmtb_out",
        python_executable=Path(sys.executable),
        repo_root=REPO_ROOT,
    )
    (prep_cfg.skill_dir / "scripts").mkdir(parents=True, exist_ok=True)
    (prep_cfg.skill_dir / "scripts" / "market_digest_cli.py").write_text("# stub\n", encoding="utf-8")
    prep_cfg.tmtb_script.write_text("# stub\n", encoding="utf-8")
    prep_cfg.tmtb_output_dir.mkdir(parents=True, exist_ok=True)

    def _capture_shadow_argv(argv: list[str], **_kw: Any) -> Any:
        seen_argv.append(list(argv))
        return mdi.ChildResult(
            returncode=0,
            stdout=json.dumps({"ok": True, "date": today_hkt, "period": "PM", "shadow_compare": sc_missing}),
            stdout_truncated=False,
            stderr_byte_count=0,
            stderr_truncated=False,
            timed_out=False,
            pid=72001,
            still_running=False,
        )

    fake_uds_m = SimpleNamespace(is_revoked=False, stop=lambda: None)
    with patch.object(
        mdi,
        "_start_mail_uds_proxy",
        create_autospec(mdi._start_mail_uds_proxy, return_value=(fake_uds_m, b'{"uds_socket_path":"/tmp/x.sock"}\n')),
    ):
        host_missing_state = mdi._run_isolated_shadow_subprocess(
            prep_cfg,
            prep_cfg.state_root,
            None,
            period="PM",
            date_str=today_hkt,
            exec_ident="exec-r6-missing-host",
            runner=_capture_shadow_argv,
            env_builder=lambda *a, **k: {},
            mail_bundle={"ingest_backend": "shadow_compare_user_only"},
            formal_digest_path=formal_digest_p,
            persist_attempt=False,
        )
    assert len(seen_argv) == 1
    assert "--formal-digest-file" in seen_argv[0]
    assert seen_argv[0][seen_argv[0].index("--formal-digest-file") + 1] == str(formal_digest_p)
    # Isolated shadow subprocess MUST NEVER delete the formal digest file!
    assert formal_digest_p.is_file()
    assert formal_digest_p.read_bytes() == formal_digest_bytes_before
    assert host_missing_state["ok"] is False
    assert host_missing_state["failed"] is True
    assert host_missing_state["reason"] == "shadow_formal_output_missing"

    # --- 4. Corrupt / unreadable and schema-invalid formal output files -> shift FAILED ---
    corrupt_formal = tmp_path / "formal_corrupt.json"
    corrupt_formal.write_bytes(b"\xff\xfe{not valid json")
    sc_corrupt = _run_shadow_with_args(
        SimpleNamespace(period="PM", date=today_hkt, mail_proxy_stdin=True, formal_digest_file=str(corrupt_formal)),
        "exec-r6-corrupt-file",
    )
    assert sc_corrupt["ok"] is False
    assert sc_corrupt["all_green"] is False
    assert str(sc_corrupt["shadow_error"]).startswith("shadow_formal_output_read_failed:")

    invalid_formal = tmp_path / "formal_invalid.json"
    invalid_formal.write_text(json.dumps({"ok": True, "date": today_hkt}), encoding="utf-8")
    sc_invalid = _run_shadow_with_args(
        SimpleNamespace(period="PM", date=today_hkt, mail_proxy_stdin=True, formal_digest_file=str(invalid_formal)),
        "exec-r6-invalid-file",
    )
    assert sc_invalid["ok"] is False
    assert sc_invalid["all_green"] is False
    assert sc_invalid["shadow_error"] == "shadow_formal_output_invalid"


@pytest.mark.asyncio
async def test_r6_formal_prepare_rejects_shadow_fields_and_releases_formal_locks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R6 Item 2 (Codex High 2):
    1. Host formal `POST /internal/market-digest/prepare` rejects ALL shadow fields
       (`shadow_failure`, `shadow_backend`, and Gmail-production shadow `mail_bundle`)
       with HTTP 400 and never invokes `prepare_execution_inputs`.
    2. `prepare_execution_inputs` itself rejects Gmail-production shadow `mail_bundle`
       before acquiring any lock.
    3. Both shadow requests (`mail_bundle` and `shadow_failure`) are handled exclusively by
       `POST /internal/market-digest/shadow-compare`, and when formal `/prepare` returns
       (including on an empty `no_new_emails` shift), BOTH formal `execution_<id>.lock` and
       `prepare_AM.lock` are already released.
    """
    import fcntl
    import os
    from datetime import timezone as _tz

    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    mdi = _load_module("test_mdi_r6_reject_shadow", SCRIPTS_DIR / "market_digest_inputs.py")
    bridge_mod = _load_module("test_bridge_r6_reject_shadow", SCRIPTS_DIR / "researchdata_bridge.py")

    hkt = _tz(timedelta(hours=8))
    now_hkt = datetime(2026, 11, 29, 9, 10, tzinfo=hkt)
    today_hkt = now_hkt.strftime("%Y-%m-%d")
    exec_id = str(uuid.uuid4())

    skill_dir = tmp_path / "skills" / "market-digest"
    (skill_dir / "scripts").mkdir(parents=True)
    (skill_dir / "scripts" / "market_digest_cli.py").write_text("# stub\n", encoding="utf-8")
    digest_out = skill_dir / "output"
    digest_out.mkdir(parents=True)
    tmtb_out = tmp_path / "tmtb_out"
    tmtb_out.mkdir(parents=True)
    tmtb_script = tmp_path / "tmtb.py"
    tmtb_script.write_text("# stub\n", encoding="utf-8")

    prep_cfg = mdi.PrepareConfig(
        state_root=tmp_path / "state",
        skill_dir=skill_dir,
        tmtb_script=tmtb_script,
        digest_output_dir=digest_out,
        tmtb_output_dir=tmtb_out,
        python_executable=Path(sys.executable),
        repo_root=REPO_ROOT,
    )
    bridge = object.__new__(bridge_mod.ResearchDataBridge)
    bridge.cfg = SimpleNamespace(
        market_digest_state_root=prep_cfg.state_root,
        market_digest_prepare_config=tmp_path / "prep.json",
        backend_internal_url="http://127.0.0.1:8000",
        admin_token="adm-r6",
    )

    shadow_bundle = {
        "mode": "dual_feishu",
        "run_mode": "shadow",
        "production_source": "legacy_gws",
        "shadow_source": "dual_feishu",
        "ingest_backend": "shadow_compare",
        "mail_exchange_handle": "h.s",
        "user_mailbox": {"access_token": "u", "expires_at": int(now_hkt.timestamp()) + 3600, "mailbox_id": "me", "auth_epoch": 1, "token_generation": 1, "provider_account_id": "ou_1"},
        "public_mailbox": {"tenant_access_token": "t", "expires_at": int(now_hkt.timestamp()) + 3600, "mailbox_id": "pub@x.com"},
    }
    shadow_failure_payload = {"ingest_backend": "shadow_compare", "reason": "shadow_token_failed:disconnected"}

    never_call = create_autospec(
        bridge_mod._call_prepare_execution_inputs,
        side_effect=AssertionError("formal /prepare must reject shadow fields before invoking prepare"),
    )
    with patch.object(bridge_mod, "_call_prepare_execution_inputs", never_call):
        # 1a. shadow_failure rejected on /prepare
        st_sf, body_sf = await bridge.handle_market_digest_prepare(
            {
                "schema_version": 2,
                "period": "AM",
                "automation_execution_id": exec_id,
                "shadow_failure": shadow_failure_payload,
            }
        )
        assert st_sf == 400 and body_sf["code"] == "unknown_field"

        # 1b. shadow_backend rejected on /prepare
        st_sb, body_sb = await bridge.handle_market_digest_prepare(
            {
                "schema_version": 2,
                "period": "AM",
                "automation_execution_id": exec_id,
                "shadow_backend": "shadow_compare",
            }
        )
        assert st_sb == 400 and body_sb["code"] == "unknown_field"

        # 1c. Gmail-production shadow mail_bundle rejected on /prepare
        st_mb, body_mb = await bridge.handle_market_digest_prepare(
            {
                "schema_version": 2,
                "period": "AM",
                "automation_execution_id": exec_id,
                "mail_bundle": shadow_bundle,
            }
        )
        assert st_mb == 400 and body_mb["code"] == "invalid_mail_bundle"
    assert never_call.call_count == 0

    # 2. Direct Python call to prepare_execution_inputs also rejects shadow mail_bundle before touching locks
    direct_rej = mdi.prepare_execution_inputs(
        prep_cfg,
        "AM",
        exec_id,
        now=now_hkt,
        mail_bundle=shadow_bundle,
    )
    assert direct_rej["ok"] is False and direct_rej["reason"] == "invalid_mail_bundle"
    assert not (prep_cfg.state_root / "locks").exists()

    # 3. Formal 2-key /prepare completes empty shift with ZERO shadow work and releases BOTH formal locks;
    #    then /shadow-compare handles BOTH shadow_failure and shadow mail_bundle using --formal-empty-shift!
    seen_shadow_argvs: list[list[str]] = []

    def _empty_formal_runner(argv: list[str], **kw: Any) -> Any:
        _ = kw
        if "market_digest_cli.py" in argv[1] and "shadow-compare" in argv:
            seen_shadow_argvs.append(list(argv))
            return mdi.ChildResult(
                returncode=0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "date": today_hkt,
                        "period": "AM",
                        "shadow_compare": {
                            "ok": True,
                            "all_green": True,
                            "report_written": True,
                            "failed_reads": 0,
                            "prod_failed_reads": 0,
                            "all_green_reasons": [],
                        },
                    }
                ),
                stdout_truncated=False,
                stderr_byte_count=0,
                stderr_truncated=False,
                timed_out=False,
                pid=80003,
                still_running=False,
            )
        if "market_digest_cli.py" in argv[1]:
            assert "--shadow-compare-out" not in argv
            assert "--mail-proxy-stdin" not in argv
            return mdi.ChildResult(
                returncode=0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "status": "no_new_emails",
                        "date": today_hkt,
                        "period": "AM",
                        "count": 0,
                        "mail_fetch": {"pages": 1, "listed": 0, "more_unfetched": False, "failed_reads": 0},
                    }
                ),
                stdout_truncated=False,
                stderr_byte_count=0,
                stderr_truncated=False,
                timed_out=False,
                pid=80001,
                still_running=False,
            )
        return mdi.ChildResult(
            returncode=0,
            stdout=json.dumps({"ok": True, "status": "no_new_docs", "date": today_hkt, "period": "AM"}),
            stdout_truncated=False,
            stderr_byte_count=0,
            stderr_truncated=False,
            timed_out=False,
            pid=80002,
            still_running=False,
        )

    fake_uds = SimpleNamespace(is_revoked=False, stop=lambda: None)
    with (
        patch.object(bridge_mod, "_load_market_digest_prepare_config", create_autospec(bridge_mod._load_market_digest_prepare_config, return_value=prep_cfg)),
        patch.object(
            bridge_mod,
            "_call_prepare_execution_inputs",
            create_autospec(
                bridge_mod._call_prepare_execution_inputs,
                side_effect=lambda cfg, per, eid, **kw: mdi.prepare_execution_inputs(cfg, per, eid, now=now_hkt, runner=_empty_formal_runner, env_builder=lambda *a, **k: {}, **kw),
            ),
        ),
        patch.object(
            bridge_mod,
            "_call_run_shadow_compare_inputs",
            create_autospec(
                bridge_mod._call_run_shadow_compare_inputs,
                side_effect=lambda cfg, per, eid, **kw: mdi.run_shadow_compare_inputs(cfg, per, eid, now=now_hkt, runner=_empty_formal_runner, env_builder=lambda *a, **k: {}, **kw),
            ),
        ),
        patch.object(
            mdi,
            "_start_mail_uds_proxy",
            create_autospec(mdi._start_mail_uds_proxy, return_value=(fake_uds, b'{"uds_socket_path":"/tmp/r6.sock"}\n')),
        ),
    ):
        st_ok, body_ok = await bridge.handle_market_digest_prepare(
            {"period": "AM", "automation_execution_id": exec_id}
        )
        assert st_ok == 200 and body_ok["ok"] is True
        assert body_ok["digest_outcome"] == "no_new_emails"

        # Immediately upon formal /prepare returning, BOTH formal locks MUST be released!
        for lp in (
            prep_cfg.state_root / "locks" / f"execution_{exec_id}.lock",
            prep_cfg.state_root / "locks" / "prepare_AM.lock",
        ):
            assert lp.is_file()
            assert not mdi._thread_lock_for(lp.resolve()).locked()
            fd = os.open(lp, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

        # Both shadow requests work via /internal/market-digest/shadow-compare
        st_sh1, body_sh1 = await bridge.handle_market_digest_shadow_compare(
            {
                "schema_version": 2,
                "period": "AM",
                "automation_execution_id": exec_id,
                "mail_bundle": shadow_bundle,
            }
        )
        assert st_sh1 == 200 and body_sh1["ok"] is True
        assert "--formal-empty-shift" in seen_shadow_argvs[-1]
        assert "--formal-coverage-json" in seen_shadow_argvs[-1]

        st_sh2, body_sh2 = await bridge.handle_market_digest_shadow_compare(
            {
                "schema_version": 2,
                "period": "AM",
                "automation_execution_id": exec_id,
                "shadow_failure": shadow_failure_payload,
            }
        )
        assert st_sh2 == 200 and body_sh2["ok"] is True
        assert body_sh2["shadow_compare"]["failed"] is True
        assert body_sh2["shadow_compare"]["reason"] == "shadow_token_failed:disconnected"


def test_r6_prod_failed_reads_marks_reconciliation_failed_preserving_formal_gmail_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R6 Item 3 (Codex Medium: Gmail detail read failures `prod_failed_reads`):
    When Gmail has at least one failed detail read (`prod_failed_reads > 0`) while Feishu
    shadow scan & report write succeed:
    1. Formal Gmail digest preserves its exact original output (`ok: True`);
    2. Isolated `cmd_shadow_compare` AND host `run_shadow_compare_inputs` / `status_inputs`
       mark the shift reconciliation FAILED (`ok: False`, `failed: True`, `all_green: False`,
       `reason: "prod_read_failed"`, `"prod_read_failed" in all_green_reasons`,
       `prod_failed_reads: 1`), for BOTH non-empty and empty shifts!
    """
    from datetime import timezone as _tz
    from io import StringIO

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    cli = _load_module("test_cli_r6_prod_failed_reads", MD_CLI_PATH)
    mdi = _load_module("test_mdi_r6_prod_failed_reads", SCRIPTS_DIR / "market_digest_inputs.py")
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fmi = cli.feishu_ingest_helpers()

    hkt = _tz(timedelta(hours=8))
    now_hkt = datetime.now(hkt)
    today_hkt = now_hkt.strftime("%Y-%m-%d")

    cfg = {
        "gmail": {"label_id": "LBL_PROCESSED"},
        "email_sources": {"domains": ["gs.com"], "priority_senders": ["analyst"]},
        "embedding": {"model": "gemini-embedding-2-preview"},
    }

    # --- Case 1: Non-empty shift where 1 Gmail detail read succeeded and 1 failed (`failed_reads: 1`) ---
    gmail_ok_item = {
        "id": "gmail-pfr-1",
        "from": "analyst@gs.com",
        "subject": "Good Note",
        "date": today_hkt,
        "body": "GOOD_BODY_PFR",
        "_mime_payload": {"payload": {"headers": [{"name": "Message-ID", "value": "<pfr-1@gs.com>"}]}},
    }

    def _fetch_with_one_failure(c: dict[str, Any]) -> list[dict[str, Any]]:
        c["_fetch_coverage"] = {"pages": 1, "listed": 2, "more_unfetched": False, "failed_reads": 1}
        return [dict(gmail_ok_item)]

    buf_formal = StringIO()
    with (
        patch.object(cli, "JSON_MODE", True),
        patch.object(cli, "fetch_new_emails", create_autospec(cli.fetch_new_emails, side_effect=_fetch_with_one_failure)),
        patch.object(cli, "ingest_funda_emails", create_autospec(cli.ingest_funda_emails, return_value={"ok": True, "status": "empty", "received": 0})),
        patch.object(cli, "queue_email_images", create_autospec(cli.queue_email_images, return_value={"status": "no_images"})),
        patch.object(cli, "index_raw_emails", create_autospec(cli.index_raw_emails, return_value=1)),
        patch.object(cli, "label_emails", create_autospec(cli.label_emails, return_value=None)),
        patch.object(cli, "process_image_queue", create_autospec(cli.process_image_queue, return_value={"ok": True, "status": "ok"})),
        patch.object(cli, "output", create_autospec(cli.output, side_effect=lambda d: buf_formal.write(json.dumps(d)))),
    ):
        cli.cmd_digest(SimpleNamespace(period="AM", mail_proxy_stdin=False), dict(cfg))

    formal_out = json.loads(buf_formal.getvalue())
    assert formal_out["ok"] is True
    assert formal_out["status"] == "emails_fetched"
    assert formal_out["mail_fetch"]["failed_reads"] == 1
    formal_file = cli.DIGEST_OUTPUT_DIR / f"digest_{today_hkt}_AM.json"
    assert formal_file.is_file()

    # Feishu shadow scan succeeds cleanly (0 failed reads on Feishu side)
    exec_pfr = str(uuid.uuid4())
    fake_proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    fake_proxy.production_source = "legacy_gws"
    fake_proxy.shadow_source = "user_only"
    fake_proxy.ingest_backend = "shadow_compare_user_only"
    fake_proxy.execution_id = exec_pfr
    fake_proxy.list_folders.return_value = [{"folder_id": "INBOX", "name": "Inbox"}]
    fake_proxy.list_messages.return_value = {"items": ["fm-pfr-1"], "has_more": False, "page_token": ""}
    fake_proxy.check_epoch.return_value = {"ok": True}
    raw_eml = (
        b"From: analyst@gs.com\r\n"
        b"Subject: Good Note\r\n"
        b"Date: Sun, 29 Nov 2026 01:00:00 +0000\r\n"
        b"Message-ID: <pfr-1@gs.com>\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        b"GOOD_BODY_PFR"
    )
    import base64 as _b64

    fake_proxy.get_message.return_value = {
        "message_id": "fm-pfr-1",
        "internal_date": str(int(now_hkt.timestamp() * 1000)),
        "raw": _b64.urlsafe_b64encode(raw_eml).decode("ascii"),
    }
    desc = {
        "uds_socket_path": "/tmp/fake_pfr.sock",
        "session_secret": "sec",
        "production_source": "legacy_gws",
        "shadow_source": "user_only",
        "ingest_backend": "shadow_compare_user_only",
        "execution_id": exec_pfr,
    }
    gmail_pfr_full_msg = {
        "id": "gmail-pfr-1",
        "payload": {
            "mimeType": "text/plain",
            "headers": [{"name": "Message-ID", "value": "<pfr-1@gs.com>"}],
            "body": {"data": _b64.urlsafe_b64encode(b"GOOD_BODY_PFR").decode("ascii")},
        },
    }
    buf_sh = StringIO()
    with (
        patch.object(sys, "stdin", StringIO(json.dumps(desc) + "\n")),
        patch.object(cli, "JSON_MODE", True),
        patch.object(cli, "gws_run", create_autospec(cli.gws_run, return_value=gmail_pfr_full_msg)),
        patch.object(fmi, "FeishuMailProxyClient", create_autospec(fmi.FeishuMailProxyClient, return_value=fake_proxy)),
        patch.object(cli, "output", create_autospec(cli.output, side_effect=lambda d: buf_sh.write(json.dumps(d)))),
    ):
        cli.cmd_shadow_compare(
            SimpleNamespace(period="AM", date=today_hkt, mail_proxy_stdin=True, formal_digest_file=str(formal_file)),
            dict(cfg),
        )
    child_stdout_doc = json.loads(buf_sh.getvalue())
    sc = child_stdout_doc["shadow_compare"]
    assert sc["ok"] is False
    assert sc["all_green"] is False
    assert sc["failed_reads"] == 0
    assert sc["prod_failed_reads"] == 1
    assert sc["shadow_error"] == "prod_read_failed"
    assert "prod_read_failed" in sc["all_green_reasons"]

    rep_path = fmi.mail_ingest_state_dir(tmp_path) / "shadow_reports" / f"shadow_{today_hkt}_AM_{exec_pfr}.json"
    assert rep_path.is_file()
    rep_doc = json.loads(rep_path.read_text(encoding="utf-8"))
    assert rep_doc["shadow_failed"] is True
    assert rep_doc["shadow_error"] == "prod_read_failed"
    assert rep_doc["prod_failed_reads"] == 1
    assert fmi.is_shadow_report_eligible_green(rep_doc) is False

    # Host `_record_shadow_shift_outcome` MUST also mark the shift FAILED (`ok: False, failed: True`)!
    skill_dir = tmp_path / "skills" / "market-digest"
    (skill_dir / "scripts").mkdir(parents=True, exist_ok=True)
    (skill_dir / "scripts" / "market_digest_cli.py").write_text("# stub\n", encoding="utf-8")
    tmtb_script = tmp_path / "tmtb.py"
    tmtb_script.write_text("# stub\n", encoding="utf-8")
    tmtb_out = tmp_path / "tmtb_out"
    tmtb_out.mkdir(parents=True, exist_ok=True)
    prep_cfg = mdi.PrepareConfig(
        state_root=tmp_path / "state",
        skill_dir=skill_dir,
        tmtb_script=tmtb_script,
        digest_output_dir=cli.DIGEST_OUTPUT_DIR,
        tmtb_output_dir=tmtb_out,
        python_executable=Path(sys.executable),
        repo_root=REPO_ROOT,
    )
    mdi._mkdir(prep_cfg.state_root)
    host_state = mdi._record_shadow_shift_outcome(
        prep_cfg,
        prep_cfg.state_root,
        None,
        period="AM",
        exec_ident=exec_pfr,
        mail_bundle={"ingest_backend": "shadow_compare_user_only"},
        eff_shadow_failure=None,
        parsed_stdout=child_stdout_doc,
        child_timed_out=False,
        date_str=today_hkt,
        persist_attempt=False,
    )
    assert host_state["ok"] is False
    assert host_state["failed"] is True
    assert host_state["all_green"] is False
    assert host_state["prod_failed_reads"] == 1
    assert host_state["reason"] == "prod_read_failed"
    assert "prod_read_failed" in host_state["all_green_reasons"]

    # --- Case 2: Empty shift (`no_new_emails`) where Gmail detail read failed (`failed_reads: 1`) ---
    exec_empty_pfr = str(uuid.uuid4())
    buf_empty_sh = StringIO()
    fake_proxy_empty = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    fake_proxy_empty.production_source = "legacy_gws"
    fake_proxy_empty.shadow_source = "user_only"
    fake_proxy_empty.ingest_backend = "shadow_compare_user_only"
    fake_proxy_empty.execution_id = exec_empty_pfr
    fake_proxy_empty.list_folders.return_value = [{"folder_id": "INBOX", "name": "Inbox"}]
    fake_proxy_empty.list_messages.return_value = {"items": [], "has_more": False, "page_token": ""}
    fake_proxy_empty.check_epoch.return_value = {"ok": True}
    with (
        patch.object(sys, "stdin", StringIO(json.dumps({**desc, "execution_id": exec_empty_pfr}) + "\n")),
        patch.object(cli, "JSON_MODE", True),
        patch.object(fmi, "FeishuMailProxyClient", create_autospec(fmi.FeishuMailProxyClient, return_value=fake_proxy_empty)),
        patch.object(cli, "output", create_autospec(cli.output, side_effect=lambda d: buf_empty_sh.write(json.dumps(d)))),
    ):
        cli.cmd_shadow_compare(
            SimpleNamespace(
                period="PM",
                date=today_hkt,
                mail_proxy_stdin=True,
                formal_empty_shift=True,
                formal_coverage_json=json.dumps({"pages": 1, "listed": 1, "more_unfetched": False, "failed_reads": 1}),
            ),
            dict(cfg),
        )
    sc_empty = json.loads(buf_empty_sh.getvalue())["shadow_compare"]
    assert sc_empty["ok"] is False
    assert sc_empty["all_green"] is False
    assert sc_empty["prod_failed_reads"] == 1
    assert sc_empty["shadow_error"] == "prod_read_failed"
    assert "prod_read_failed" in sc_empty["all_green_reasons"]

    # --- Case 3: Both shadow & prod read failures preserve both reasons ---
    both_state = mdi._record_shadow_shift_outcome(
        prep_cfg,
        prep_cfg.state_root,
        None,
        period="PM",
        exec_ident=str(uuid.uuid4()),
        mail_bundle={"ingest_backend": "shadow_compare"},
        eff_shadow_failure=None,
        parsed_stdout={
            "ok": True,
            "shadow_compare": {
                "ok": False,
                "all_green": False,
                "failed_reads": 2,
                "prod_failed_reads": 1,
                "report_written": True,
                "all_green_reasons": ["shadow_read_failed", "prod_read_failed"],
            },
        },
        child_timed_out=False,
        date_str=today_hkt,
        persist_attempt=False,
    )
    assert both_state["ok"] is False
    assert both_state["failed"] is True
    assert both_state["reason"] == "shadow_and_prod_read_failed"
    assert "shadow_read_failed" in both_state["all_green_reasons"]
    assert "prod_read_failed" in both_state["all_green_reasons"]


def test_shadow_accuracy_item1_no_image_gmail_refetch_duplicate_body_long_body_and_refetch_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shadow accuracy item 1:
    1. E2E 'no-image emails + two identical-body emails with different IDs':
       - Formal Gmail digest keeps its exact original schema (no `rfc_message_id`, body truncated at 50k).
       - Isolated `cmd_shadow_compare` refetches full Gmail headers + full body read-only via
         `gws gmail users messages get (format=full)` by Gmail message ID (never hashing the formal
         digest's truncated/stripped body).
       - When Feishu receives only 1 of 2 identical-body emails (different RFC Message-IDs), shadow
         reconciliation MUST fail (`all_green: False`, `prod_only_messages`, `prod_only_count == 1`).
       - When Feishu receives both, both match by RFC Message-ID (`all_green: True`, `matched_by_rfc == 2`).
    2. Long no-image sales email (>50,000 chars) + excluded FUNDA AI non-research email (formal body `""`):
       - Both refetch full headers + full body read-only and reconcile `all_green: True` with zero
         `body_hash_diff_samples` while formal digest bytes stay untouched.
    3. Any read-only Gmail refetch failure (gws error, invalid payload, empty body when `body_length > 0`)
       marks the shift FAILED (`shadow_gmail_refetch_failed:*`).
    """
    import base64 as _b64
    from datetime import timezone as _tz
    from io import StringIO

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    cli = _load_module("test_cli_shadow_acc_item1", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fmi = cli.feishu_ingest_helpers()

    hkt = _tz(timedelta(hours=8))
    now_hkt = datetime.now(hkt)
    today_hkt = now_hkt.strftime("%Y-%m-%d")
    now_ms = int(now_hkt.timestamp() * 1000)

    cfg = {
        "gmail": {"label_id": "LBL_PROCESSED"},
        "email_sources": {"domains": ["gs.com", "substack.com"], "priority_senders": ["analyst"]},
        "embedding": {"model": "gemini-embedding-2-preview"},
    }

    def _gmail_full_payload(msg_id: str, rfc_id: str, body: str, *, from_addr: str = "analyst@gs.com", subject: str = "Note") -> dict[str, Any]:
        return {
            "id": msg_id,
            "payload": {
                "mimeType": "text/plain",
                "headers": [
                    {"name": "From", "value": from_addr},
                    {"name": "Subject", "value": subject},
                    {"name": "Date", "value": "Sun, 29 Nov 2026 01:00:00 +0000"},
                    {"name": "Message-ID", "value": rfc_id},
                ],
                "body": {"data": _b64.urlsafe_b64encode(body.encode("utf-8")).decode("ascii")},
            },
        }

    def _feishu_raw_detail(fmsg_id: str, rfc_id: str, body: str, *, from_addr: str = "analyst@gs.com", subject: str = "Note") -> dict[str, Any]:
        eml = (
            f"From: {from_addr}\r\n"
            f"Subject: {subject}\r\n"
            f"Date: Sun, 29 Nov 2026 01:00:00 +0000\r\n"
            f"Message-ID: {rfc_id}\r\n"
            f"Content-Type: text/plain; charset=utf-8\r\n\r\n"
            f"{body}"
        ).encode("utf-8")
        return {
            "message_id": fmsg_id,
            "internal_date": str(now_ms),
            "raw": _b64.urlsafe_b64encode(eml).decode("ascii"),
        }

    # --- 1. E2E: No-image emails + two identical-body emails with different IDs ---
    dup_body = "IDENTICAL_SELLSIDE_FLASH_NOTE_NO_IMAGES"
    dup_gmail_msgs = {
        "gmail-dup-1": _gmail_full_payload("gmail-dup-1", "<dup-id-1@gs.com>", dup_body, subject="Flash 1"),
        "gmail-dup-2": _gmail_full_payload("gmail-dup-2", "<dup-id-2@gs.com>", dup_body, subject="Flash 2"),
    }

    def _fetch_dup(c: dict[str, Any]) -> list[dict[str, Any]]:
        c["_fetch_coverage"] = {"pages": 1, "listed": 2, "more_unfetched": False, "failed_reads": 0}
        return [
            {
                "id": "gmail-dup-1",
                "from": "analyst@gs.com",
                "subject": "Flash 1",
                "date": "Sun, 29 Nov 2026 01:00:00 +0000",
                "body": dup_body,
                "_mime_payload": dup_gmail_msgs["gmail-dup-1"],
            },
            {
                "id": "gmail-dup-2",
                "from": "analyst@gs.com",
                "subject": "Flash 2",
                "date": "Sun, 29 Nov 2026 01:00:00 +0000",
                "body": dup_body,
                "_mime_payload": dup_gmail_msgs["gmail-dup-2"],
            },
        ]

    buf_formal_dup = StringIO()
    with (
        patch.object(cli, "JSON_MODE", True),
        patch.object(cli, "fetch_new_emails", create_autospec(cli.fetch_new_emails, side_effect=_fetch_dup)),
        patch.object(cli, "ingest_funda_emails", create_autospec(cli.ingest_funda_emails, return_value={"ok": True, "status": "empty", "received": 0})),
        patch.object(cli, "index_raw_emails", create_autospec(cli.index_raw_emails, return_value=2)),
        patch.object(cli, "label_emails", create_autospec(cli.label_emails, return_value=None)),
        patch.object(cli, "process_image_queue", create_autospec(cli.process_image_queue, return_value={"ok": True, "status": "ok"})),
        patch.object(cli, "output", create_autospec(cli.output, side_effect=lambda d: buf_formal_dup.write(json.dumps(d)))),
    ):
        cli.cmd_digest(SimpleNamespace(period="AM", mail_proxy_stdin=False), dict(cfg))

    formal_am = cli.DIGEST_OUTPUT_DIR / f"digest_{today_hkt}_AM.json"
    formal_am_bytes = formal_am.read_bytes()
    formal_am_doc = json.loads(formal_am_bytes.decode("utf-8"))
    assert len(formal_am_doc["emails"]) == 2
    # Formal digest format stays unchanged: no rfc_message_id field, image_job is no_images
    for entry in formal_am_doc["emails"]:
        assert "rfc_message_id" not in entry
        assert entry["image_job"] == {"status": "no_images"}

    gws_calls: list[tuple[Any, ...]] = []

    def _readonly_gws_lookup(*args: Any) -> dict[str, Any]:
        gws_calls.append(args)
        assert args[:4] == ("gmail", "users", "messages", "get")
        assert args[4] == "--params"
        params = json.loads(args[5])
        assert params["userId"] == "me"
        assert params["format"] == "full"
        return dup_gmail_msgs[params["id"]]

    def _run_shadow(
        *,
        period_name: str,
        formal_file: Path,
        exec_id: str,
        feishu_msgs: dict[str, dict[str, Any]],
        gws_side_effect: Any,
        shadow_source: str = "user_only",
        ingest_backend: str = "shadow_compare_user_only",
        public_msgs: dict[str, dict[str, Any]] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        fake_proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
        fake_proxy.production_source = "legacy_gws"
        fake_proxy.shadow_source = shadow_source
        fake_proxy.ingest_backend = ingest_backend
        fake_proxy.execution_id = exec_id
        fake_proxy.list_folders.return_value = [{"folder_id": "INBOX", "name": "Inbox"}]

        def _list_msgs(mb: str, *_a: Any, **_kw: Any) -> dict[str, Any]:
            if mb == "public":
                return {"items": list((public_msgs or {}).keys()), "has_more": False, "page_token": ""}
            return {"items": list(feishu_msgs.keys()), "has_more": False, "page_token": ""}

        def _get_msg(mb: str, mid: str) -> dict[str, Any]:
            if mb == "public":
                return (public_msgs or {})[mid]
            return feishu_msgs[mid]

        fake_proxy.list_messages.side_effect = _list_msgs
        fake_proxy.get_message.side_effect = _get_msg
        fake_proxy.check_epoch.return_value = {"ok": True}
        desc = {
            "uds_socket_path": "/tmp/fake_acc1.sock",
            "session_secret": "sec",
            "production_source": "legacy_gws",
            "shadow_source": shadow_source,
            "ingest_backend": ingest_backend,
            "execution_id": exec_id,
        }
        buf_s = StringIO()
        with (
            patch.object(sys, "stdin", StringIO(json.dumps(desc) + "\n")),
            patch.object(cli, "JSON_MODE", True),
            patch.object(cli, "gws_run", create_autospec(cli.gws_run, side_effect=gws_side_effect)),
            patch.object(fmi, "FeishuMailProxyClient", create_autospec(fmi.FeishuMailProxyClient, return_value=fake_proxy)),
            patch.object(cli, "output", create_autospec(cli.output, side_effect=lambda d: buf_s.write(json.dumps(d)))),
        ):
            cli.cmd_shadow_compare(
                SimpleNamespace(period=period_name, date=today_hkt, mail_proxy_stdin=True, formal_digest_file=str(formal_file)),
                dict(cfg),
            )
        sc_out = json.loads(buf_s.getvalue())["shadow_compare"]
        rep_p = fmi.mail_ingest_state_dir(tmp_path) / "shadow_reports" / f"shadow_{today_hkt}_{period_name}_{exec_id}.json"
        assert rep_p.is_file()
        return sc_out, json.loads(rep_p.read_text(encoding="utf-8"))

    # 1a. Feishu only received 1 of the 2 identical-body emails -> MUST NOT be all_green!
    sc_missing_one, rep_missing_one = _run_shadow(
        period_name="AM",
        formal_file=formal_am,
        exec_id="exec-acc1-dup-miss-one",
        feishu_msgs={"fm-dup-1": _feishu_raw_detail("fm-dup-1", "<dup-id-1@gs.com>", dup_body, subject="Flash 1")},
        gws_side_effect=_readonly_gws_lookup,
    )
    assert len(gws_calls) == 2
    assert sc_missing_one["all_green"] is False
    assert sc_missing_one["matched_by_rfc"] == 1
    assert sc_missing_one["matched_by_sha256"] == 0
    assert sc_missing_one["prod_only_count"] == 1
    assert "prod_only_messages" in sc_missing_one["all_green_reasons"]
    assert [m["id"] for m in rep_missing_one["prod_only_messages"]] == ["gmail-dup-2"]
    assert rep_missing_one["prod_only_messages"][0]["rfc_message_id"] == "dup-id-2@gs.com"
    assert fmi.is_shadow_report_eligible_green(rep_missing_one) is False

    # 1b. Feishu received BOTH identical-body emails -> matches both by RFC Message-ID -> all_green!
    sc_both_ok, rep_both_ok = _run_shadow(
        period_name="AM",
        formal_file=formal_am,
        exec_id="exec-acc1-dup-both-ok",
        feishu_msgs={
            "fm-dup-1": _feishu_raw_detail("fm-dup-1", "<dup-id-1@gs.com>", dup_body, subject="Flash 1"),
            "fm-dup-2": _feishu_raw_detail("fm-dup-2", "<dup-id-2@gs.com>", dup_body, subject="Flash 2"),
        },
        gws_side_effect=_readonly_gws_lookup,
    )
    assert sc_both_ok["ok"] is True
    assert sc_both_ok["all_green"] is True
    assert sc_both_ok["matched_by_rfc"] == 2
    assert sc_both_ok["matched_by_sha256"] == 0
    assert sc_both_ok["prod_only_count"] == 0
    assert sc_both_ok["body_hash_diff_count"] == 0
    assert fmi.is_shadow_report_eligible_green(rep_both_ok) is True
    assert formal_am.read_bytes() == formal_am_bytes

    # --- 2. Long no-image body (>50,000 chars) + excluded FUNDA AI non-research email ---
    long_body = ("A" * 50000) + "TAIL_AFTER_50K_" + ("B" * 10485)
    assert len(long_body) == 60500
    funda_admin_body = "Your Substack verification code is 948271."
    long_and_funda_msgs = {
        "gmail-long-1": _gmail_full_payload("gmail-long-1", "<long-50k@gs.com>", long_body, subject="Long Macro Note"),
        "gmail-funda-admin": _gmail_full_payload(
            "gmail-funda-admin",
            "<funda-admin@substack.com>",
            funda_admin_body,
            from_addr="fundaai@substack.com",
            subject="Your verification code",
        ),
    }

    def _fetch_long_and_funda(c: dict[str, Any]) -> list[dict[str, Any]]:
        c["_fetch_coverage"] = {"pages": 1, "listed": 2, "more_unfetched": False, "failed_reads": 0}
        return [
            {
                "id": "gmail-long-1",
                "from": "analyst@gs.com",
                "subject": "Long Macro Note",
                "date": "Sun, 29 Nov 2026 02:00:00 +0000",
                "body": long_body,
                "_mime_payload": long_and_funda_msgs["gmail-long-1"],
            },
            {
                "id": "gmail-funda-admin",
                "from": "fundaai@substack.com",
                "subject": "Your verification code",
                "date": "Sun, 29 Nov 2026 02:01:00 +0000",
                "body": funda_admin_body,
                "_mime_payload": long_and_funda_msgs["gmail-funda-admin"],
            },
        ]

    buf_formal_pm = StringIO()
    with (
        patch.object(cli, "JSON_MODE", True),
        patch.object(cli, "fetch_new_emails", create_autospec(cli.fetch_new_emails, side_effect=_fetch_long_and_funda)),
        patch.object(cli, "index_raw_emails", create_autospec(cli.index_raw_emails, return_value=2)),
        patch.object(cli, "label_emails", create_autospec(cli.label_emails, return_value=None)),
        patch.object(cli, "process_image_queue", create_autospec(cli.process_image_queue, return_value={"ok": True, "status": "ok"})),
        patch.object(cli, "output", create_autospec(cli.output, side_effect=lambda d: buf_formal_pm.write(json.dumps(d)))),
    ):
        cli.cmd_digest(SimpleNamespace(period="PM", mail_proxy_stdin=False), dict(cfg))

    formal_pm = cli.DIGEST_OUTPUT_DIR / f"digest_{today_hkt}_PM.json"
    formal_pm_bytes = formal_pm.read_bytes()
    formal_pm_doc = json.loads(formal_pm_bytes.decode("utf-8"))
    by_id = {entry["id"]: entry for entry in formal_pm_doc["emails"]}
    # Verify formal digest still truncates at 50k and strips excluded FUNDA body
    assert len(by_id["gmail-long-1"]["body"]) == 50000
    assert by_id["gmail-long-1"]["body_length"] == 60500
    assert by_id["gmail-funda-admin"]["research_eligible"] is False
    assert by_id["gmail-funda-admin"]["original_path"] is None
    assert by_id["gmail-funda-admin"]["body"] == ""

    def _readonly_gws_long(*args: Any) -> dict[str, Any]:
        params = json.loads(args[5])
        return long_and_funda_msgs[params["id"]]

    sc_long_ok, rep_long_ok = _run_shadow(
        period_name="PM",
        formal_file=formal_pm,
        exec_id="exec-acc1-long-funda-ok",
        shadow_source="dual_feishu",
        ingest_backend="shadow_compare",
        feishu_msgs={
            "fm-long-1": _feishu_raw_detail("fm-long-1", "<long-50k@gs.com>", long_body, subject="Long Macro Note"),
        },
        public_msgs={
            "fm-funda-admin": _feishu_raw_detail(
                "fm-funda-admin",
                "<funda-admin@substack.com>",
                funda_admin_body,
                from_addr="fundaai@substack.com",
                subject="Your verification code",
            ),
        },
        gws_side_effect=_readonly_gws_long,
    )
    assert sc_long_ok["ok"] is True
    assert sc_long_ok["all_green"] is True
    assert sc_long_ok["matched_by_rfc"] == 2
    assert sc_long_ok["body_hash_diff_count"] == 0
    assert sc_long_ok["prod_only_count"] == 0
    assert fmi.is_shadow_report_eligible_green(rep_long_ok) is True
    assert formal_pm.read_bytes() == formal_pm_bytes

    # --- 3. Refetch failures mark shift FAILED ---
    sc_gws_err, rep_gws_err = _run_shadow(
        period_name="AM",
        formal_file=formal_am,
        exec_id="exec-acc1-refetch-err",
        feishu_msgs={"fm-dup-1": _feishu_raw_detail("fm-dup-1", "<dup-id-1@gs.com>", dup_body)},
        gws_side_effect=RuntimeError("gws 503 unavailable"),
    )
    assert sc_gws_err["ok"] is False
    assert sc_gws_err["all_green"] is False
    assert sc_gws_err["shadow_error"] == "shadow_gmail_refetch_failed:RuntimeError"
    assert "shadow_gmail_refetch_failed:RuntimeError" in sc_gws_err["all_green_reasons"]
    assert fmi.is_shadow_report_eligible_green(rep_gws_err) is False

    # Also verify empty refetched body when body_length > 0 marks shift FAILED
    empty_body_msg = {
        "id": "gmail-dup-1",
        "payload": {"mimeType": "text/plain", "headers": [{"name": "Message-ID", "value": "<dup-id-1@gs.com>"}], "body": {}},
    }
    sc_empty_body, rep_empty_body = _run_shadow(
        period_name="AM",
        formal_file=formal_am,
        exec_id="exec-acc1-refetch-empty-body",
        feishu_msgs={"fm-dup-1": _feishu_raw_detail("fm-dup-1", "<dup-id-1@gs.com>", dup_body)},
        gws_side_effect=lambda *_a: empty_body_msg,
    )
    assert sc_empty_body["ok"] is False
    assert sc_empty_body["all_green"] is False
    assert sc_empty_body["shadow_error"] == "shadow_gmail_refetch_failed:EmptyBody"
    assert fmi.is_shadow_report_eligible_green(rep_empty_body) is False


def test_shadow_accuracy_item2_reused_existing_uses_current_run_mail_fetch_preserving_hashes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shadow accuracy item 2:
    When formal digest returns `status: "reused_existing"` (existing digest file on disk has old
    `mail_fetch.failed_reads == 0`, while current run's stdout reports `mail_fetch.failed_reads == 1`):
    1. Host persists current run's `mail_fetch` on `attempt["digest"]["mail_fetch"]` WITHOUT altering
       formal JSON or archive hashes (`digest_source.json`, `digest_source_sha256`, `input_sha256`).
    2. Host passes BOTH `--formal-digest-file <archived_digest>` AND `--formal-coverage-json` to
       `cmd_shadow_compare`, which prioritizes current run's coverage over the archived digest's old
       `mail_fetch`.
    3. Current run `failed_reads > 0` marks the shift shadow compare FAILED (`prod_read_failed`),
       while current run `failed_reads == 0` reconciles `all_green: True`.
    """
    import base64 as _b64
    import hashlib
    from datetime import timezone as _tz
    from io import StringIO

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    cli = _load_module("test_cli_shadow_acc_item2", MD_CLI_PATH)
    mdi = _load_module("test_mdi_shadow_acc_item2", SCRIPTS_DIR / "market_digest_inputs.py")
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fmi = cli.feishu_ingest_helpers()

    hkt = _tz(timedelta(hours=8))
    now_hkt = datetime(2026, 11, 29, 9, 15, tzinfo=hkt)
    today_hkt = now_hkt.strftime("%Y-%m-%d")
    now_ms = int(now_hkt.timestamp() * 1000)

    cfg = {
        "gmail": {"label_id": "LBL_PROCESSED"},
        "email_sources": {"domains": ["gs.com"], "priority_senders": ["analyst"]},
        "embedding": {"model": "gemini-embedding-2-preview"},
    }
    body_text = "REUSED_EXISTING_PRIOR_EMAIL_BODY"
    prior_gmail_full = {
        "id": "gmail-reused-1",
        "payload": {
            "mimeType": "text/plain",
            "headers": [
                {"name": "From", "value": "analyst@gs.com"},
                {"name": "Subject", "value": "Prior Note"},
                {"name": "Date", "value": "Sun, 29 Nov 2026 01:00:00 +0000"},
                {"name": "Message-ID", "value": "<reused-1@gs.com>"},
            ],
            "body": {"data": _b64.urlsafe_b64encode(body_text.encode("utf-8")).decode("ascii")},
        },
    }
    raw_eml = (
        b"From: analyst@gs.com\r\n"
        b"Subject: Prior Note\r\n"
        b"Date: Sun, 29 Nov 2026 01:00:00 +0000\r\n"
        b"Message-ID: <reused-1@gs.com>\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        + body_text.encode("utf-8")
    )

    def _run_reused_case(period_name: str, current_failed_reads: int) -> tuple[dict[str, Any], list[str], Path, bytes, dict[str, Any]]:
        state_root = tmp_path / f"state_{period_name}"
        skill_dir = tmp_path / "skills" / "market-digest"
        (skill_dir / "scripts").mkdir(parents=True, exist_ok=True)
        (skill_dir / "scripts" / "market_digest_cli.py").write_text("# stub\n", encoding="utf-8")
        tmtb_script = tmp_path / "tmtb.py"
        tmtb_script.write_text("# stub\n", encoding="utf-8")
        tmtb_out = tmp_path / f"tmtb_out_{period_name}"
        tmtb_out.mkdir(parents=True, exist_ok=True)

        # Pre-existing manual formal digest on disk with OLD mail_fetch (failed_reads=0)
        preexisting_doc = {
            "ok": True,
            "status": "emails_fetched",
            "date": today_hkt,
            "period": period_name,
            "count": 1,
            "priority_count": 1,
            "raw_chunks_indexed": 1,
            "image_ingestion": {"ok": True, "status": "ok"},
            "funda_ingestion": {"ok": True, "status": "empty", "received": 0},
            "mail_fetch": {"pages": 1, "listed": 1, "more_unfetched": False, "failed_reads": 0},
            "emails": [
                {
                    "id": "gmail-reused-1",
                    "from": "analyst@gs.com",
                    "subject": "Prior Note",
                    "date": "Sun, 29 Nov 2026 01:00:00 +0000",
                    "is_priority": True,
                    "body_length": len(body_text),
                    "image_job": {"status": "no_images"},
                    "source": "sales-notes",
                    "document_id": None,
                    "original_path": None,
                    "research_eligible": True,
                    "body": body_text,
                }
            ],
        }
        preexisting_file = cli.DIGEST_OUTPUT_DIR / f"digest_{today_hkt}_{period_name}.json"
        preexisting_bytes = (json.dumps(preexisting_doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        preexisting_file.write_bytes(preexisting_bytes)

        prep_cfg = mdi.PrepareConfig(
            state_root=state_root,
            skill_dir=skill_dir,
            tmtb_script=tmtb_script,
            digest_output_dir=cli.DIGEST_OUTPUT_DIR,
            tmtb_output_dir=tmtb_out,
            python_executable=Path(sys.executable),
            repo_root=REPO_ROOT,
        )
        exec_id = str(uuid.uuid4())
        shadow_argv_seen: list[str] = []

        def _runner(argv: list[str], *, input_bytes: bytes | None = None, **_kw: Any) -> Any:
            if "market_digest_cli.py" in argv[1] and "shadow-compare" in argv:
                shadow_argv_seen.extend(argv)
                assert input_bytes is not None
                fd_path = argv[argv.index("--formal-digest-file") + 1] if "--formal-digest-file" in argv else None
                fcov = argv[argv.index("--formal-coverage-json") + 1] if "--formal-coverage-json" in argv else None
                fake_proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
                fake_proxy.production_source = "legacy_gws"
                fake_proxy.shadow_source = "user_only"
                fake_proxy.ingest_backend = "shadow_compare_user_only"
                fake_proxy.execution_id = exec_id
                fake_proxy.list_folders.return_value = [{"folder_id": "INBOX", "name": "Inbox"}]
                fake_proxy.list_messages.return_value = {"items": ["fm-reused-1"], "has_more": False, "page_token": ""}
                fake_proxy.get_message.return_value = {
                    "message_id": "fm-reused-1",
                    "internal_date": str(now_ms),
                    "raw": _b64.urlsafe_b64encode(raw_eml).decode("ascii"),
                }
                fake_proxy.check_epoch.return_value = {"ok": True}
                buf_s = StringIO()
                with (
                    patch.object(sys, "stdin", StringIO(input_bytes.decode("utf-8"))),
                    patch.object(cli, "JSON_MODE", True),
                    patch.object(cli, "gws_run", create_autospec(cli.gws_run, return_value=prior_gmail_full)),
                    patch.object(fmi, "FeishuMailProxyClient", create_autospec(fmi.FeishuMailProxyClient, return_value=fake_proxy)),
                    patch.object(cli, "output", create_autospec(cli.output, side_effect=lambda d: buf_s.write(json.dumps(d)))),
                ):
                    cli.cmd_shadow_compare(
                        SimpleNamespace(
                            period=period_name,
                            date=today_hkt,
                            mail_proxy_stdin=True,
                            formal_digest_file=fd_path,
                            formal_empty_shift="--formal-empty-shift" in argv,
                            formal_coverage_json=fcov,
                        ),
                        dict(cfg),
                    )
                return mdi.ChildResult(
                    returncode=0,
                    stdout=buf_s.getvalue(),
                    stdout_truncated=False,
                    stderr_byte_count=0,
                    stderr_truncated=False,
                    timed_out=False,
                    pid=91003,
                    still_running=False,
                )
            if "market_digest_cli.py" in argv[1]:
                return mdi.ChildResult(
                    returncode=0,
                    stdout=json.dumps(
                        {
                            "ok": True,
                            "status": "reused_existing",
                            "date": today_hkt,
                            "period": period_name,
                            "count": 1,
                            "output_file": str(preexisting_file),
                            "mail_fetch": {
                                "pages": 1,
                                "listed": 1 if current_failed_reads else 0,
                                "more_unfetched": False,
                                "failed_reads": current_failed_reads,
                            },
                        }
                    ),
                    stdout_truncated=False,
                    stderr_byte_count=0,
                    stderr_truncated=False,
                    timed_out=False,
                    pid=91001,
                    still_running=False,
                )
            t_snap = tmtb_out / f"tmtb_{today_hkt}_{period_name}.json"
            t_snap.write_text(
                json.dumps({"ok": True, "status": "no_new_docs", "date": today_hkt, "period": period_name, "docs": [], "pending_snippets": []}),
                encoding="utf-8",
            )
            return mdi.ChildResult(
                returncode=0,
                stdout=json.dumps({"ok": True, "status": "no_new_docs", "date": today_hkt, "period": period_name, "output_file": str(t_snap)}),
                stdout_truncated=False,
                stderr_byte_count=0,
                stderr_truncated=False,
                timed_out=False,
                pid=91002,
                still_running=False,
            )

        prep_res = mdi.prepare_execution_inputs(
            prep_cfg,
            period_name,
            exec_id,
            now=now_hkt,
            runner=_runner,
            env_builder=lambda *a, **k: {},
        )
        assert prep_res["ok"] is True
        assert prep_res["digest_outcome"] == "reused_existing"

        archived_digest = state_root / "batches" / period_name / today_hkt / "digest_source.json"
        assert archived_digest.read_bytes() == preexisting_bytes
        assert prep_res["hashes"]["digest_source_sha256"] == hashlib.sha256(preexisting_bytes).hexdigest()

        shadow_desc = json.dumps(
            {
                "uds_socket_path": "/tmp/fake_item2.sock",
                "session_secret": "sec",
                "production_source": "legacy_gws",
                "shadow_source": "user_only",
                "ingest_backend": "shadow_compare_user_only",
                "execution_id": exec_id,
            }
        ).encode("utf-8") + b"\n"
        fake_uds = SimpleNamespace(is_revoked=False, stop=lambda: None)
        with patch.object(
            mdi,
            "_start_mail_uds_proxy",
            create_autospec(mdi._start_mail_uds_proxy, return_value=(fake_uds, shadow_desc)),
        ):
            sh_res = mdi.run_shadow_compare_inputs(
                prep_cfg,
                period_name,
                exec_id,
                now=now_hkt,
                runner=_runner,
                env_builder=lambda *a, **k: {},
                mail_bundle={"ingest_backend": "shadow_compare_user_only"},
            )
        rep_p = fmi.mail_ingest_state_dir(tmp_path) / "shadow_reports" / f"shadow_{today_hkt}_{period_name}_{exec_id}.json"
        assert rep_p.is_file()
        rep_doc = json.loads(rep_p.read_text(encoding="utf-8"))
        return sh_res, shadow_argv_seen, archived_digest, preexisting_bytes, rep_doc

    # Case A: reused_existing with current-run failed_reads == 1 -> MUST FAIL shadow reconciliation!
    sh_fail, argv_fail, arch_fail, orig_bytes_fail, rep_fail = _run_reused_case("AM", current_failed_reads=1)
    assert "--formal-digest-file" in argv_fail
    assert argv_fail[argv_fail.index("--formal-digest-file") + 1] == str(arch_fail)
    assert "--formal-coverage-json" in argv_fail
    cov_passed = json.loads(argv_fail[argv_fail.index("--formal-coverage-json") + 1])
    assert cov_passed["failed_reads"] == 1
    assert sh_fail["ok"] is True
    sc_fail = sh_fail["shadow_compare"]
    assert sc_fail["ok"] is False
    assert sc_fail["failed"] is True
    assert sc_fail["all_green"] is False
    assert sc_fail["prod_failed_reads"] == 1
    assert sc_fail["reason"] == "prod_read_failed"
    assert "prod_read_failed" in sc_fail["all_green_reasons"]
    assert fmi.is_shadow_report_eligible_green(rep_fail) is False
    assert arch_fail.read_bytes() == orig_bytes_fail

    # Case B: reused_existing with current-run failed_reads == 0 -> all_green!
    sh_ok, argv_ok, arch_ok, orig_bytes_ok, rep_ok = _run_reused_case("PM", current_failed_reads=0)
    assert "--formal-coverage-json" in argv_ok
    assert json.loads(argv_ok[argv_ok.index("--formal-coverage-json") + 1])["failed_reads"] == 0
    assert sh_ok["ok"] is True
    sc_ok = sh_ok["shadow_compare"]
    assert sc_ok["ok"] is True
    assert sc_ok["failed"] is False
    assert sc_ok["all_green"] is True
    assert sc_ok["prod_failed_reads"] == 0
    assert fmi.is_shadow_report_eligible_green(rep_ok) is True
    assert arch_ok.read_bytes() == orig_bytes_ok


@pytest.mark.asyncio
async def test_shadow_accuracy_item3_rejects_incomplete_or_unbound_formal_batch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shadow accuracy item 3:
    Before starting shadow reconciliation, `run_shadow_compare_inputs` (and HTTP
    `POST /internal/market-digest/shadow-compare`) MUST verify the bound formal batch has completed
    (archived `digest_source.json` verified by hashes, or completed empty shift with persisted
    `mail_fetch` coverage). Rejects with explicit reason and HTTP 409 without spawning shadow
    subprocess or reading unarchived `digest_<date>_<period>.json`:
      1. Unbound execution ID (even when another completed batch covers the same shift).
      2. Bound formal batch still running (`phase == "tmtb_claimed"`, live digest file on disk).
      3. Bound execution period mismatch.
      4. Completed empty shift missing persisted `mail_fetch`.
      5. Completed non-empty shift whose archived `digest_source.json` was removed (even though live
         digest file still exists in `digest_output_dir`).
    """
    from datetime import timezone as _tz

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    mdi = _load_module("test_mdi_shadow_acc_item3", SCRIPTS_DIR / "market_digest_inputs.py")
    bridge_mod = _load_module("test_bridge_shadow_acc_item3", SCRIPTS_DIR / "researchdata_bridge.py")

    hkt = _tz(timedelta(hours=8))
    now_hkt = datetime(2026, 11, 29, 9, 20, tzinfo=hkt)
    today_hkt = now_hkt.strftime("%Y-%m-%d")

    skill_dir = tmp_path / "skills" / "market-digest"
    (skill_dir / "scripts").mkdir(parents=True)
    (skill_dir / "scripts" / "market_digest_cli.py").write_text("# stub\n", encoding="utf-8")
    digest_out = skill_dir / "output"
    digest_out.mkdir(parents=True)
    tmtb_out = tmp_path / "tmtb_out"
    tmtb_out.mkdir(parents=True)
    tmtb_script = tmp_path / "tmtb.py"
    tmtb_script.write_text("# stub\n", encoding="utf-8")

    prep_cfg = mdi.PrepareConfig(
        state_root=tmp_path / "state",
        skill_dir=skill_dir,
        tmtb_script=tmtb_script,
        digest_output_dir=digest_out,
        tmtb_output_dir=tmtb_out,
        python_executable=Path(sys.executable),
        repo_root=REPO_ROOT,
    )
    shadow_bundle = {
        "mode": "user_only",
        "run_mode": "shadow",
        "production_source": "legacy_gws",
        "shadow_source": "user_only",
        "ingest_backend": "shadow_compare_user_only",
        "mail_exchange_handle": "h.s",
        "user_mailbox": {"access_token": "u", "expires_at": int(now_hkt.timestamp()) + 3600, "mailbox_id": "me", "auth_epoch": 1, "token_generation": 1, "provider_account_id": "ou_1"},
        "public_mailbox": None,
    }

    never_spawn_shadow = create_autospec(
        mdi.run_json_command,
        side_effect=AssertionError("shadow subprocess must not run when formal batch is incomplete/unbound"),
    )
    bridge = object.__new__(bridge_mod.ResearchDataBridge)
    bridge.cfg = SimpleNamespace(
        market_digest_state_root=prep_cfg.state_root,
        market_digest_prepare_config=tmp_path / "prep.json",
        backend_internal_url="http://127.0.0.1:8000",
        admin_token="adm-item3",
    )

    def _call_shadow(cfg: Any, per: str, eid: str, **kw: Any) -> dict[str, Any]:
        return mdi.run_shadow_compare_inputs(
            cfg,
            per,
            eid,
            now=now_hkt,
            runner=never_spawn_shadow,
            env_builder=lambda *a, **k: {},
            **kw,
        )

    # First complete one AM non-empty shift for exec_done
    live_am = digest_out / f"digest_{today_hkt}_AM.json"
    exec_done = str(uuid.uuid4())

    def _complete_am_runner(argv: list[str], **_kw: Any) -> Any:
        if "market_digest_cli.py" in argv[1]:
            doc = {
                "ok": True,
                "status": "emails_fetched",
                "date": today_hkt,
                "period": "AM",
                "count": 1,
                "mail_fetch": {"pages": 1, "listed": 1, "more_unfetched": False, "failed_reads": 0},
                "emails": [{"id": "g-1", "from": "analyst@gs.com", "subject": "S", "date": today_hkt, "body": "B", "body_length": 1, "source": "sales-notes"}],
            }
            live_am.write_text(json.dumps(doc), encoding="utf-8")
            return mdi.ChildResult(
                returncode=0,
                stdout=json.dumps({"ok": True, "status": "emails_fetched", "date": today_hkt, "period": "AM", "count": 1, "output_file": str(live_am), "mail_fetch": doc["mail_fetch"]}),
                stdout_truncated=False,
                stderr_byte_count=0,
                stderr_truncated=False,
                timed_out=False,
                pid=92001,
                still_running=False,
            )
        t_snap = tmtb_out / f"tmtb_{today_hkt}_AM.json"
        t_snap.write_text(json.dumps({"ok": True, "status": "no_new_docs", "date": today_hkt, "period": "AM", "docs": [], "pending_snippets": []}), encoding="utf-8")
        return mdi.ChildResult(
            returncode=0,
            stdout=json.dumps({"ok": True, "status": "no_new_docs", "date": today_hkt, "period": "AM", "output_file": str(t_snap)}),
            stdout_truncated=False,
            stderr_byte_count=0,
            stderr_truncated=False,
            timed_out=False,
            pid=92002,
            still_running=False,
        )

    done_res = mdi.prepare_execution_inputs(prep_cfg, "AM", exec_done, now=now_hkt, runner=_complete_am_runner, env_builder=lambda *a, **k: {})
    assert done_res["ok"] is True

    with (
        patch.object(bridge_mod, "_load_market_digest_prepare_config", create_autospec(bridge_mod._load_market_digest_prepare_config, return_value=prep_cfg)),
        patch.object(bridge_mod, "_call_run_shadow_compare_inputs", create_autospec(bridge_mod._call_run_shadow_compare_inputs, side_effect=_call_shadow)),
    ):
        # 1. Unbound execution ID MUST be rejected (no fallback to covering attempt!)
        exec_unbound = str(uuid.uuid4())
        st1, body1 = await bridge.handle_market_digest_shadow_compare(
            {"schema_version": 2, "period": "AM", "automation_execution_id": exec_unbound, "mail_bundle": shadow_bundle}
        )
        assert st1 == 409
        assert body1["ok"] is False
        assert body1["code"] == "binding_missing"
        assert body1["reason"] == "binding_missing"

        # 2. Period mismatch on bound execution MUST be rejected
        st2, body2 = await bridge.handle_market_digest_shadow_compare(
            {"schema_version": 2, "period": "PM", "automation_execution_id": exec_done, "mail_bundle": shadow_bundle}
        )
        assert st2 == 409
        assert body2["ok"] is False
        assert body2["code"] == "binding_period_mismatch"

        # 3. Bound formal batch still running TMTB (`phase == "tmtb_claimed"`), live digest on disk -> REJECTED!
        exec_running = str(uuid.uuid4())
        live_pm = digest_out / f"digest_{today_hkt}_PM.json"
        live_pm.write_text(
            json.dumps({"ok": True, "status": "emails_fetched", "date": today_hkt, "period": "PM", "count": 1, "emails": [{"id": "g-pm"}]}),
            encoding="utf-8",
        )
        running_attempt = mdi._new_attempt(prep_cfg, "PM", today_hkt, now_hkt)
        running_attempt["authoritative_date"] = today_hkt
        running_attempt["phase"] = "tmtb_claimed"
        running_attempt["digest"]["outcome"] = "emails_fetched"
        mdi._save_attempt(prep_cfg.state_root, running_attempt)
        mdi._bind_attempt(prep_cfg.state_root, exec_running, "PM", running_attempt)

        st3, body3 = await bridge.handle_market_digest_shadow_compare(
            {"schema_version": 2, "period": "PM", "automation_execution_id": exec_running, "mail_bundle": shadow_bundle}
        )
        assert st3 == 409
        assert body3["ok"] is False
        assert body3["code"] == "formal_batch_incomplete"
        assert body3["reason"] == "formal_batch_incomplete:tmtb_claimed"
        assert body3["phase"] == "tmtb_claimed"
        assert not (prep_cfg.state_root / "shadow_state" / "PM" / f"{today_hkt}.json").exists()

        # 4. Completed non-empty batch with archived `digest_source.json` missing (live file still exists) -> REJECTED!
        archived_am = prep_cfg.state_root / "batches" / "AM" / today_hkt / "digest_source.json"
        assert archived_am.is_file() and live_am.is_file()
        archived_am.unlink()
        st4, body4 = await bridge.handle_market_digest_shadow_compare(
            {"schema_version": 2, "period": "AM", "automation_execution_id": exec_done, "mail_bundle": shadow_bundle}
        )
        assert st4 == 409
        assert body4["ok"] is False
        assert body4["code"] == "snapshot_hash_mismatch"

        # 5. Completed empty shift missing persisted `mail_fetch` -> REJECTED!
        digest_out_empty = tmp_path / "digest_out_empty"
        digest_out_empty.mkdir(parents=True)
        tmtb_out_empty = tmp_path / "tmtb_out_empty"
        tmtb_out_empty.mkdir(parents=True)
        empty_cfg = mdi.PrepareConfig(
            state_root=tmp_path / "state_empty",
            skill_dir=skill_dir,
            tmtb_script=tmtb_script,
            digest_output_dir=digest_out_empty,
            tmtb_output_dir=tmtb_out_empty,
            python_executable=Path(sys.executable),
            repo_root=REPO_ROOT,
        )
        exec_empty = str(uuid.uuid4())

        def _empty_runner(argv: list[str], **_kw: Any) -> Any:
            if "market_digest_cli.py" in argv[1]:
                return mdi.ChildResult(
                    returncode=0,
                    stdout=json.dumps({"ok": True, "status": "no_new_emails", "date": today_hkt, "period": "PM", "count": 0}),
                    stdout_truncated=False,
                    stderr_byte_count=0,
                    stderr_truncated=False,
                    timed_out=False,
                    pid=92011,
                    still_running=False,
                )
            return mdi.ChildResult(
                returncode=0,
                stdout=json.dumps({"ok": True, "status": "no_new_docs", "date": today_hkt, "period": "PM"}),
                stdout_truncated=False,
                stderr_byte_count=0,
                stderr_truncated=False,
                timed_out=False,
                pid=92012,
                still_running=False,
            )

        empty_res = mdi.prepare_execution_inputs(empty_cfg, "PM", exec_empty, now=now_hkt, runner=_empty_runner, env_builder=lambda *a, **k: {})
        assert empty_res["ok"] is True
        assert empty_res["digest_outcome"] == "no_new_emails"
        sh_empty = mdi.run_shadow_compare_inputs(
            empty_cfg,
            "PM",
            exec_empty,
            now=now_hkt,
            runner=never_spawn_shadow,
            env_builder=lambda *a, **k: {},
            mail_bundle=shadow_bundle,
        )
        assert sh_empty["ok"] is False
        assert sh_empty["code"] == "empty_shift_coverage_missing"
        assert sh_empty["reason"] == "empty_shift_coverage_missing"

    assert never_spawn_shadow.call_count == 0


def test_shadow_accuracy_r2_empty_or_malformed_headers_and_no_rfc_one_to_one(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shadow accuracy R2 Item 1:
    1. Empty `headers: []` and malformed header entries in Gmail refetch MUST fail the shift
       (never fall back to body-hash reconciliation). Specifically: two identical-body Gmail
       emails where refetch returns `headers: []` and Feishu only received one -> shift FAILS.
    2. When two identical-body Gmail emails genuinely have valid headers WITHOUT an RFC
       `Message-ID`, shadow reconciliation pairs them 1-to-1 per Gmail email ID:
       - Feishu received only 1 -> 2nd Gmail email remains in `prod_only_messages`, shift FAILS.
       - Feishu received both -> 1-to-1 match succeeds (`matched_by_sha256 == 2`, `all_green=True`).
    """
    import base64 as _b64
    from datetime import timezone as _tz
    from io import StringIO

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    cli = _load_module("test_cli_shadow_r2_item1", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fmi = cli.feishu_ingest_helpers()

    hkt = _tz(timedelta(hours=8))
    now_hkt = datetime(2026, 11, 30, 9, 0, tzinfo=hkt)
    today_hkt = now_hkt.strftime("%Y-%m-%d")
    now_ms = int(now_hkt.timestamp() * 1000)

    dup_body = "Identical sales desk market flash body for R2 header validation."
    cfg = {
        "gmail": {"label_id": "LBL_PROCESSED"},
        "email_sources": {"domains": ["gs.com"], "priority_senders": ["analyst"]},
        "embedding": {"model": "gemini-embedding-2-preview"},
    }
    formal_file = cli.DIGEST_OUTPUT_DIR / f"digest_{today_hkt}_AM.json"
    formal_doc = {
        "ok": True,
        "status": "emails_fetched",
        "date": today_hkt,
        "period": "AM",
        "count": 2,
        "priority_count": 2,
        "raw_chunks_indexed": 2,
        "image_ingestion": {"ok": True, "status": "ok"},
        "funda_ingestion": {"ok": True, "status": "empty", "received": 0},
        "mail_fetch": {"pages": 1, "listed": 2, "more_unfetched": False, "failed_reads": 0},
        "emails": [
            {
                "id": "gmail-r2-dup-1",
                "from": "analyst@gs.com",
                "subject": "Flash 1",
                "date": "Mon, 30 Nov 2026 00:10:00 +0000",
                "is_priority": True,
                "body_length": len(dup_body),
                "image_job": {"status": "no_images"},
                "source": "sales-notes",
                "document_id": None,
                "original_path": None,
                "research_eligible": True,
                "body": dup_body,
            },
            {
                "id": "gmail-r2-dup-2",
                "from": "analyst@gs.com",
                "subject": "Flash 2",
                "date": "Mon, 30 Nov 2026 00:11:00 +0000",
                "is_priority": True,
                "body_length": len(dup_body),
                "image_job": {"status": "no_images"},
                "source": "sales-notes",
                "document_id": None,
                "original_path": None,
                "research_eligible": True,
                "body": dup_body,
            },
        ],
    }
    formal_file.write_text(json.dumps(formal_doc, ensure_ascii=False, indent=2), encoding="utf-8")

    def _feishu_raw_no_rfc(mid: str, body: str, subject: str = "Flash") -> dict[str, Any]:
        raw_eml = (
            f"From: analyst@gs.com\r\n"
            f"Subject: {subject}\r\n"
            f"Date: Mon, 30 Nov 2026 00:10:00 +0000\r\n"
            f"Content-Type: text/plain; charset=utf-8\r\n\r\n"
            f"{body}"
        ).encode("utf-8")
        return {
            "message_id": mid,
            "internal_date": str(now_ms),
            "raw": _b64.urlsafe_b64encode(raw_eml).decode("ascii"),
        }

    def _run_shadow(
        exec_id: str,
        *,
        feishu_msgs: dict[str, dict[str, Any]],
        gws_side_effect: Any,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        fake_proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
        fake_proxy.production_source = "legacy_gws"
        fake_proxy.shadow_source = "user_only"
        fake_proxy.ingest_backend = "shadow_compare_user_only"
        fake_proxy.execution_id = exec_id
        fake_proxy.list_folders.return_value = [{"folder_id": "INBOX", "name": "Inbox"}]
        fake_proxy.list_messages.return_value = {"items": list(feishu_msgs.keys()), "has_more": False, "page_token": ""}
        fake_proxy.get_message.side_effect = lambda _mb, mid: feishu_msgs[mid]
        fake_proxy.check_epoch.return_value = {"ok": True}
        desc = {
            "uds_socket_path": f"/tmp/fake_{exec_id}.sock",
            "session_secret": "sec",
            "production_source": "legacy_gws",
            "shadow_source": "user_only",
            "ingest_backend": "shadow_compare_user_only",
            "execution_id": exec_id,
        }
        buf_s = StringIO()
        with (
            patch.object(sys, "stdin", StringIO(json.dumps(desc) + "\n")),
            patch.object(cli, "JSON_MODE", True),
            patch.object(cli, "gws_run", create_autospec(cli.gws_run, side_effect=gws_side_effect)),
            patch.object(fmi, "FeishuMailProxyClient", create_autospec(fmi.FeishuMailProxyClient, return_value=fake_proxy)),
            patch.object(cli, "output", create_autospec(cli.output, side_effect=lambda d: buf_s.write(json.dumps(d)))),
        ):
            cli.cmd_shadow_compare(
                SimpleNamespace(period="AM", date=today_hkt, mail_proxy_stdin=True, formal_digest_file=str(formal_file)),
                dict(cfg),
            )
        sc = json.loads(buf_s.getvalue())["shadow_compare"]
        rep_p = fmi.mail_ingest_state_dir(tmp_path) / "shadow_reports" / f"shadow_{today_hkt}_AM_{exec_id}.json"
        assert rep_p.is_file()
        return sc, json.loads(rep_p.read_text(encoding="utf-8"))

    # 1a. Two identical-body Gmail emails, refetch returns empty `headers: []`, Feishu only got 1 -> FAIL!
    empty_headers_payload = {
        "id": "gmail-r2-dup-1",
        "payload": {
            "mimeType": "text/plain",
            "headers": [],
            "body": {"data": _b64.urlsafe_b64encode(dup_body.encode("utf-8")).decode("ascii")},
        },
    }
    sc_empty_hdr, rep_empty_hdr = _run_shadow(
        "exec-r2-empty-headers",
        feishu_msgs={"fm-dup-only-1": _feishu_raw_no_rfc("fm-dup-only-1", dup_body, subject="Flash 1")},
        gws_side_effect=lambda *_a: empty_headers_payload,
    )
    assert sc_empty_hdr["ok"] is False
    assert sc_empty_hdr["all_green"] is False
    assert sc_empty_hdr["shadow_error"] == "shadow_gmail_refetch_failed:ValueError"
    assert fmi.is_shadow_report_eligible_green(rep_empty_hdr) is False

    # 1b. Malformed header entry in refetch -> FAIL!
    malformed_headers_payload = {
        "id": "gmail-r2-dup-1",
        "payload": {
            "mimeType": "text/plain",
            "headers": [{"name": "   ", "value": "bad"}],
            "body": {"data": _b64.urlsafe_b64encode(dup_body.encode("utf-8")).decode("ascii")},
        },
    }
    sc_bad_hdr, rep_bad_hdr = _run_shadow(
        "exec-r2-malformed-headers",
        feishu_msgs={"fm-dup-only-1": _feishu_raw_no_rfc("fm-dup-only-1", dup_body, subject="Flash 1")},
        gws_side_effect=lambda *_a: malformed_headers_payload,
    )
    assert sc_bad_hdr["ok"] is False
    assert sc_bad_hdr["all_green"] is False
    assert sc_bad_hdr["shadow_error"] == "shadow_gmail_refetch_failed:ValueError"
    assert fmi.is_shadow_report_eligible_green(rep_bad_hdr) is False

    # Also verify direct `_extract_shadow_compare_from_formal_digest` rejects empty headers from custom fetcher
    items_bad, _cov_bad, err_bad = cli._extract_shadow_compare_from_formal_digest(
        formal_doc,
        data_root=tmp_path,
        fetch_gmail_message_fn=lambda _eid: empty_headers_payload,
    )
    assert items_bad is None
    assert err_bad == "shadow_gmail_refetch_failed:InvalidHeaders"

    # 2a. Valid headers genuinely WITHOUT RFC Message-ID, two identical-body Gmail emails, Feishu got ONLY 1 -> FAIL!
    valid_no_rfc_msgs = {
        "gmail-r2-dup-1": {
            "id": "gmail-r2-dup-1",
            "payload": {
                "mimeType": "text/plain",
                "headers": [
                    {"name": "From", "value": "analyst@gs.com"},
                    {"name": "Subject", "value": "Flash 1"},
                    {"name": "Date", "value": "Mon, 30 Nov 2026 00:10:00 +0000"},
                ],
                "body": {"data": _b64.urlsafe_b64encode(dup_body.encode("utf-8")).decode("ascii")},
            },
        },
        "gmail-r2-dup-2": {
            "id": "gmail-r2-dup-2",
            "payload": {
                "mimeType": "text/plain",
                "headers": [
                    {"name": "From", "value": "analyst@gs.com"},
                    {"name": "Subject", "value": "Flash 2"},
                    {"name": "Date", "value": "Mon, 30 Nov 2026 00:11:00 +0000"},
                ],
                "body": {"data": _b64.urlsafe_b64encode(dup_body.encode("utf-8")).decode("ascii")},
            },
        },
    }

    def _valid_no_rfc_gws(*args: Any) -> dict[str, Any]:
        params = json.loads(args[5])
        return valid_no_rfc_msgs[params["id"]]

    sc_one_of_two, rep_one_of_two = _run_shadow(
        "exec-r2-no-rfc-miss-one",
        feishu_msgs={"fm-dup-1": _feishu_raw_no_rfc("fm-dup-1", dup_body, subject="Flash 1")},
        gws_side_effect=_valid_no_rfc_gws,
    )
    assert sc_one_of_two["all_green"] is False
    assert sc_one_of_two["matched_by_sha256"] == 1
    assert sc_one_of_two["prod_only_count"] == 1
    assert "prod_only_messages" in sc_one_of_two["all_green_reasons"]
    assert [m["id"] for m in rep_one_of_two["prod_only_messages"]] == ["gmail-r2-dup-2"]
    assert fmi.is_shadow_report_eligible_green(rep_one_of_two) is False

    # 2b. When Feishu received BOTH no-RFC identical-body emails -> 1-to-1 match -> all_green!
    sc_two_of_two, rep_two_of_two = _run_shadow(
        "exec-r2-no-rfc-both-ok",
        feishu_msgs={
            "fm-dup-1": _feishu_raw_no_rfc("fm-dup-1", dup_body, subject="Flash 1"),
            "fm-dup-2": _feishu_raw_no_rfc("fm-dup-2", dup_body, subject="Flash 2"),
        },
        gws_side_effect=_valid_no_rfc_gws,
    )
    assert sc_two_of_two["ok"] is True
    assert sc_two_of_two["all_green"] is True
    assert sc_two_of_two["matched_by_sha256"] == 2
    assert sc_two_of_two["prod_only_count"] == 0
    assert fmi.is_shadow_report_eligible_green(rep_two_of_two) is True


def test_shadow_accuracy_r2_body_length_validation_and_missing_image_queue_refetch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shadow accuracy R2 Item 2 & Low Item (missing image queue file):
    1. When local MIME has a non-empty body shorter than formal `body_length`, shadow triggers
       read-only Gmail refetch:
       - If refetch returns full body (>= `body_length`) -> succeeds (`all_green=True`).
       - If refetch still returns a non-empty body shorter than `body_length` -> fails shift
         (`shadow_gmail_refetch_failed:TruncatedBody`, `all_green=False`).
    2. When formal digest carries `image_job` whose queue JSON is missing on disk, shadow falls
       back to the same read-only Gmail refetch path instead of immediately returning
       `ImageJobUnavailable`; succeeds when Gmail returns complete payload, fails shift if refetch
       raises.
    """
    import base64 as _b64
    from datetime import timezone as _tz
    from io import StringIO

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    cli = _load_module("test_cli_shadow_r2_item2", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fmi = cli.feishu_ingest_helpers()

    hkt = _tz(timedelta(hours=8))
    now_hkt = datetime(2026, 11, 30, 9, 15, tzinfo=hkt)
    today_hkt = now_hkt.strftime("%Y-%m-%d")
    now_ms = int(now_hkt.timestamp() * 1000)

    cfg = {
        "gmail": {"label_id": "LBL_PROCESSED"},
        "email_sources": {"domains": ["gs.com"], "priority_senders": ["analyst"]},
        "embedding": {"model": "gemini-embedding-2-preview"},
    }
    full_body = "FULL_RESEARCH_BODY_" + ("X" * 300)
    short_body = "FULL_RESEARCH_BODY_SHORT"
    assert 0 < len(short_body) < len(full_body)

    # Write a local archived original JSON whose body is non-empty but shorter than `body_length`
    orig_dir = tmp_path / "funda_originals"
    orig_dir.mkdir(parents=True, exist_ok=True)
    trunc_orig = orig_dir / "orig_trunc.json"
    trunc_orig.write_text(
        json.dumps(
            {
                "id": "gmail-r2-len-1",
                "payload": {
                    "mimeType": "text/plain",
                    "headers": [
                        {"name": "From", "value": "analyst@gs.com"},
                        {"name": "Subject", "value": "Length Check"},
                        {"name": "Message-ID", "value": "<len-check-1@gs.com>"},
                    ],
                    "body": {"data": _b64.urlsafe_b64encode(short_body.encode("utf-8")).decode("ascii")},
                },
            }
        ),
        encoding="utf-8",
    )

    formal_len = cli.DIGEST_OUTPUT_DIR / f"digest_{today_hkt}_AM.json"
    formal_len.write_text(
        json.dumps(
            {
                "ok": True,
                "status": "emails_fetched",
                "date": today_hkt,
                "period": "AM",
                "count": 1,
                "mail_fetch": {"pages": 1, "listed": 1, "more_unfetched": False, "failed_reads": 0},
                "emails": [
                    {
                        "id": "gmail-r2-len-1",
                        "from": "analyst@gs.com",
                        "subject": "Length Check",
                        "date": "Mon, 30 Nov 2026 00:20:00 +0000",
                        "is_priority": True,
                        "body_length": len(full_body),
                        "image_job": {"status": "no_images"},
                        "source": "sales-notes",
                        "document_id": None,
                        "original_path": "funda_originals/orig_trunc.json",
                        "research_eligible": True,
                        "body": full_body,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    def _make_gmail_msg(eid: str, rfc: str, body: str) -> dict[str, Any]:
        return {
            "id": eid,
            "payload": {
                "mimeType": "text/plain",
                "headers": [
                    {"name": "From", "value": "analyst@gs.com"},
                    {"name": "Subject", "value": "Length Check"},
                    {"name": "Message-ID", "value": rfc},
                ],
                "body": {"data": _b64.urlsafe_b64encode(body.encode("utf-8")).decode("ascii")},
            },
        }

    def _feishu_raw(mid: str, rfc: str, body: str) -> dict[str, Any]:
        raw_eml = (
            f"From: analyst@gs.com\r\n"
            f"Subject: Length Check\r\n"
            f"Date: Mon, 30 Nov 2026 00:20:00 +0000\r\n"
            f"Message-ID: {rfc}\r\n"
            f"Content-Type: text/plain; charset=utf-8\r\n\r\n"
            f"{body}"
        ).encode("utf-8")
        return {
            "message_id": mid,
            "internal_date": str(now_ms),
            "raw": _b64.urlsafe_b64encode(raw_eml).decode("ascii"),
        }

    def _run_case(
        period_name: str,
        formal_path: Path,
        exec_id: str,
        feishu_msgs: dict[str, dict[str, Any]],
        gws_side_effect: Any,
    ) -> tuple[dict[str, Any], dict[str, Any], int]:
        fake_proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
        fake_proxy.production_source = "legacy_gws"
        fake_proxy.shadow_source = "user_only"
        fake_proxy.ingest_backend = "shadow_compare_user_only"
        fake_proxy.execution_id = exec_id
        fake_proxy.list_folders.return_value = [{"folder_id": "INBOX", "name": "Inbox"}]
        fake_proxy.list_messages.return_value = {"items": list(feishu_msgs.keys()), "has_more": False, "page_token": ""}
        fake_proxy.get_message.side_effect = lambda _mb, mid: feishu_msgs[mid]
        fake_proxy.check_epoch.return_value = {"ok": True}
        desc = {
            "uds_socket_path": f"/tmp/fake_{exec_id}.sock",
            "session_secret": "sec",
            "production_source": "legacy_gws",
            "shadow_source": "user_only",
            "ingest_backend": "shadow_compare_user_only",
            "execution_id": exec_id,
        }
        buf_s = StringIO()
        gws_mock = create_autospec(cli.gws_run, side_effect=gws_side_effect)
        with (
            patch.object(sys, "stdin", StringIO(json.dumps(desc) + "\n")),
            patch.object(cli, "JSON_MODE", True),
            patch.object(cli, "gws_run", gws_mock),
            patch.object(fmi, "FeishuMailProxyClient", create_autospec(fmi.FeishuMailProxyClient, return_value=fake_proxy)),
            patch.object(cli, "output", create_autospec(cli.output, side_effect=lambda d: buf_s.write(json.dumps(d)))),
        ):
            cli.cmd_shadow_compare(
                SimpleNamespace(period=period_name, date=today_hkt, mail_proxy_stdin=True, formal_digest_file=str(formal_path)),
                dict(cfg),
            )
        sc = json.loads(buf_s.getvalue())["shadow_compare"]
        rep_p = fmi.mail_ingest_state_dir(tmp_path) / "shadow_reports" / f"shadow_{today_hkt}_{period_name}_{exec_id}.json"
        assert rep_p.is_file()
        return sc, json.loads(rep_p.read_text(encoding="utf-8")), gws_mock.call_count

    # 1a. Local MIME truncated -> triggers Gmail refetch; refetch returns full body -> all_green!
    sc_recovered, rep_recovered, calls_rec = _run_case(
        "AM",
        formal_len,
        "exec-r2-local-short-refetch-ok",
        {"fm-len-1": _feishu_raw("fm-len-1", "<len-check-1@gs.com>", full_body)},
        lambda *_a: _make_gmail_msg("gmail-r2-len-1", "<len-check-1@gs.com>", full_body),
    )
    assert calls_rec == 1
    assert sc_recovered["ok"] is True
    assert sc_recovered["all_green"] is True
    assert fmi.is_shadow_report_eligible_green(rep_recovered) is True

    # 1b. Refetched body STILL shorter than `body_length` (even if Feishu matched the short body) -> FAIL!
    sc_still_short, rep_still_short, calls_short = _run_case(
        "AM",
        formal_len,
        "exec-r2-refetch-still-short",
        {"fm-len-1": _feishu_raw("fm-len-1", "<len-check-1@gs.com>", short_body)},
        lambda *_a: _make_gmail_msg("gmail-r2-len-1", "<len-check-1@gs.com>", short_body),
    )
    assert calls_short == 1
    assert sc_still_short["ok"] is False
    assert sc_still_short["all_green"] is False
    assert sc_still_short["shadow_error"] == "shadow_gmail_refetch_failed:TruncatedBody"
    assert fmi.is_shadow_report_eligible_green(rep_still_short) is False

    # 2. Missing image queue JSON falls back to unified read-only Gmail refetch path
    img_body = "Sales note whose image queue JSON was cleaned up."
    formal_missing_q = cli.DIGEST_OUTPUT_DIR / f"digest_{today_hkt}_PM.json"
    formal_missing_q.write_text(
        json.dumps(
            {
                "ok": True,
                "status": "emails_fetched",
                "date": today_hkt,
                "period": "PM",
                "count": 1,
                "mail_fetch": {"pages": 1, "listed": 1, "more_unfetched": False, "failed_reads": 0},
                "emails": [
                    {
                        "id": "gmail-r2-img-missing-q",
                        "from": "analyst@gs.com",
                        "subject": "Chart Note",
                        "date": "Mon, 30 Nov 2026 01:00:00 +0000",
                        "is_priority": True,
                        "body_length": len(img_body),
                        "image_job": {"status": "queued", "job": "cleaned-up-job-id"},
                        "source": "sales-notes",
                        "document_id": None,
                        "original_path": None,
                        "research_eligible": True,
                        "body": img_body,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    sc_q_ok, rep_q_ok, calls_q_ok = _run_case(
        "PM",
        formal_missing_q,
        "exec-r2-missing-q-refetch-ok",
        {"fm-img-1": _feishu_raw("fm-img-1", "<img-q-1@gs.com>", img_body)},
        lambda *_a: _make_gmail_msg("gmail-r2-img-missing-q", "<img-q-1@gs.com>", img_body),
    )
    assert calls_q_ok == 1
    assert sc_q_ok["ok"] is True
    assert sc_q_ok["all_green"] is True
    assert fmi.is_shadow_report_eligible_green(rep_q_ok) is True

    sc_q_fail, rep_q_fail, calls_q_fail = _run_case(
        "PM",
        formal_missing_q,
        "exec-r2-missing-q-refetch-fail",
        {"fm-img-1": _feishu_raw("fm-img-1", "<img-q-1@gs.com>", img_body)},
        RuntimeError("gmail 503"),
    )
    assert calls_q_fail == 1
    assert sc_q_fail["ok"] is False
    assert sc_q_fail["all_green"] is False
    assert sc_q_fail["shadow_error"] == "shadow_gmail_refetch_failed:RuntimeError"
    assert fmi.is_shadow_report_eligible_green(rep_q_fail) is False


def test_shadow_accuracy_r2_empty_shift_ignores_unhashed_archive_and_reused_existing_missing_cov(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shadow accuracy R2 Low Items (Codex #2 & Grok #2):
    1. Completed empty shift (`digest_source_sha256` is None) with a stale `digest_source.json`
       left in `batch_dir`:
       - Without persisted `mail_fetch`: rejected with `empty_shift_coverage_missing` (does NOT
         adopt the unhashed `digest_source.json`).
       - With persisted `mail_fetch`: invokes shadow subprocess with `--formal-empty-shift` and
         `--formal-coverage-json` (WITHOUT `--formal-digest-file`).
    2. Completed non-empty shift whose `hashes.digest_source_sha256` is None despite a leftover
       `digest_source.json` in `batch_dir`: rejected with `formal_archive_missing`.
    3. `reused_existing` whose current-run stdout lacked a valid `mail_fetch` (e.g. missing
       `more_unfetched`): does NOT fall back to the archived digest's old `mail_fetch`, instead
       passes `--formal-coverage-json "{}"` and marks the shift failed (`prod_coverage_missing`).
    """
    import base64 as _b64
    from datetime import timezone as _tz
    from io import StringIO

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    mdi = _load_module("test_mdi_shadow_r2_lows", SCRIPTS_DIR / "market_digest_inputs.py")
    cli = _load_module("test_cli_shadow_r2_lows", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fmi = cli.feishu_ingest_helpers()

    hkt = _tz(timedelta(hours=8))
    now_hkt = datetime(2026, 11, 30, 9, 30, tzinfo=hkt)
    today_hkt = now_hkt.strftime("%Y-%m-%d")
    now_ms = int(now_hkt.timestamp() * 1000)

    skill_dir = tmp_path / "skills" / "market-digest"
    (skill_dir / "scripts").mkdir(parents=True, exist_ok=True)
    (skill_dir / "scripts" / "market_digest_cli.py").write_text("# stub\n", encoding="utf-8")
    tmtb_script = tmp_path / "tmtb.py"
    tmtb_script.write_text("# stub\n", encoding="utf-8")

    def _make_cfg(tag: str) -> Any:
        d_out = tmp_path / f"digest_out_{tag}"
        t_out = tmp_path / f"tmtb_out_{tag}"
        d_out.mkdir(parents=True, exist_ok=True)
        t_out.mkdir(parents=True, exist_ok=True)
        return mdi.PrepareConfig(
            state_root=tmp_path / f"state_{tag}",
            skill_dir=skill_dir,
            tmtb_script=tmtb_script,
            digest_output_dir=d_out,
            tmtb_output_dir=t_out,
            python_executable=Path(sys.executable),
            repo_root=REPO_ROOT,
        )

    never_spawn = create_autospec(
        mdi.run_json_command,
        side_effect=AssertionError("shadow subprocess must not run for rejected batch"),
    )

    # 1a. Completed empty shift WITHOUT persisted mail_fetch + stale leftover digest_source.json -> REJECTED!
    cfg_empty_no_cov = _make_cfg("empty_no_cov")
    exec_empty_no_cov = str(uuid.uuid4())

    def _empty_no_cov_runner(argv: list[str], **_kw: Any) -> Any:
        if "market_digest_cli.py" in argv[1]:
            return mdi.ChildResult(
                returncode=0,
                stdout=json.dumps({"ok": True, "status": "no_new_emails", "date": today_hkt, "period": "AM", "count": 0}),
                stdout_truncated=False,
                stderr_byte_count=0,
                stderr_truncated=False,
                timed_out=False,
                pid=93001,
                still_running=False,
            )
        return mdi.ChildResult(
            returncode=0,
            stdout=json.dumps({"ok": True, "status": "no_new_docs", "date": today_hkt, "period": "AM"}),
            stdout_truncated=False,
            stderr_byte_count=0,
            stderr_truncated=False,
            timed_out=False,
            pid=93002,
            still_running=False,
        )

    res_e1 = mdi.prepare_execution_inputs(
        cfg_empty_no_cov, "AM", exec_empty_no_cov, now=now_hkt, runner=_empty_no_cov_runner, env_builder=lambda *a, **k: {}
    )
    assert res_e1["ok"] is True
    assert res_e1["hashes"]["digest_source_sha256"] is None
    stale_digest_1 = cfg_empty_no_cov.state_root / "batches" / "AM" / today_hkt / "digest_source.json"
    stale_digest_1.write_text(json.dumps({"ok": True, "emails": [{"id": "stale"}]}), encoding="utf-8")

    sh_e1 = mdi.run_shadow_compare_inputs(
        cfg_empty_no_cov,
        "AM",
        exec_empty_no_cov,
        now=now_hkt,
        runner=never_spawn,
        env_builder=lambda *a, **k: {},
        mail_bundle={"ingest_backend": "shadow_compare_user_only"},
    )
    assert sh_e1["ok"] is False
    assert sh_e1["code"] == "empty_shift_coverage_missing"

    # 1b. Completed empty shift WITH persisted mail_fetch + stale leftover digest_source.json -> uses --formal-empty-shift!
    cfg_empty_with_cov = _make_cfg("empty_with_cov")
    exec_empty_with_cov = str(uuid.uuid4())
    captured_argv_empty: list[str] = []

    def _empty_with_cov_runner(argv: list[str], **_kw: Any) -> Any:
        if "market_digest_cli.py" in argv[1] and "shadow-compare" in argv:
            captured_argv_empty.extend(argv)
            return mdi.ChildResult(
                returncode=0,
                stdout=json.dumps({"ok": True, "date": today_hkt, "period": "AM", "shadow_compare": {"ok": True, "all_green": True}}),
                stdout_truncated=False,
                stderr_byte_count=0,
                stderr_truncated=False,
                timed_out=False,
                pid=93013,
                still_running=False,
            )
        if "market_digest_cli.py" in argv[1]:
            return mdi.ChildResult(
                returncode=0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "status": "no_new_emails",
                        "date": today_hkt,
                        "period": "AM",
                        "count": 0,
                        "mail_fetch": {"pages": 1, "listed": 0, "more_unfetched": False, "failed_reads": 0},
                    }
                ),
                stdout_truncated=False,
                stderr_byte_count=0,
                stderr_truncated=False,
                timed_out=False,
                pid=93011,
                still_running=False,
            )
        return mdi.ChildResult(
            returncode=0,
            stdout=json.dumps({"ok": True, "status": "no_new_docs", "date": today_hkt, "period": "AM"}),
            stdout_truncated=False,
            stderr_byte_count=0,
            stderr_truncated=False,
            timed_out=False,
            pid=93012,
            still_running=False,
        )

    res_e2 = mdi.prepare_execution_inputs(
        cfg_empty_with_cov, "AM", exec_empty_with_cov, now=now_hkt, runner=_empty_with_cov_runner, env_builder=lambda *a, **k: {}
    )
    assert res_e2["ok"] is True
    assert res_e2["hashes"]["digest_source_sha256"] is None
    stale_digest_2 = cfg_empty_with_cov.state_root / "batches" / "AM" / today_hkt / "digest_source.json"
    stale_digest_2.write_text(json.dumps({"ok": True, "emails": [{"id": "stale"}]}), encoding="utf-8")

    fake_uds = SimpleNamespace(is_revoked=False, stop=lambda: None)
    shadow_desc_empty = json.dumps({"execution_id": exec_empty_with_cov, "ingest_backend": "shadow_compare_user_only"}).encode("utf-8") + b"\n"
    with patch.object(
        mdi,
        "_start_mail_uds_proxy",
        create_autospec(mdi._start_mail_uds_proxy, return_value=(fake_uds, shadow_desc_empty)),
    ):
        sh_e2 = mdi.run_shadow_compare_inputs(
            cfg_empty_with_cov,
            "AM",
            exec_empty_with_cov,
            now=now_hkt,
            runner=_empty_with_cov_runner,
            env_builder=lambda *a, **k: {},
            mail_bundle={"ingest_backend": "shadow_compare_user_only"},
        )
    assert sh_e2["ok"] is True
    assert "--formal-empty-shift" in captured_argv_empty
    assert "--formal-digest-file" not in captured_argv_empty
    assert "--formal-coverage-json" in captured_argv_empty

    # 2. Non-empty outcome with `digest_source_sha256` missing + leftover unverified `digest_source.json` -> REJECTED!
    binding_e1, _ = mdi._load_binding(cfg_empty_no_cov.state_root, exec_empty_no_cov)
    assert binding_e1 is not None
    att_e1, _ = mdi._load_bound_attempt(cfg_empty_no_cov.state_root, binding_e1)
    assert att_e1 is not None
    att_e1["digest"]["outcome"] = "emails_fetched"
    mdi._save_attempt(cfg_empty_no_cov.state_root, att_e1)
    sh_unhashed_nonempty = mdi.run_shadow_compare_inputs(
        cfg_empty_no_cov,
        "AM",
        exec_empty_no_cov,
        now=now_hkt,
        runner=never_spawn,
        env_builder=lambda *a, **k: {},
        mail_bundle={"ingest_backend": "shadow_compare_user_only"},
    )
    assert sh_unhashed_nonempty["ok"] is False
    assert sh_unhashed_nonempty["code"] == "formal_archive_missing"

    # 3. `reused_existing` with invalid current-run `mail_fetch` (missing `more_unfetched`) -> MUST NOT fall back to old archive coverage!
    cfg_reused = _make_cfg("reused_bad_cov")
    exec_reused = str(uuid.uuid4())
    body_text = "REUSED_BODY_INVALID_CURRENT_COVERAGE"
    preexisting_file = cfg_reused.digest_output_dir / f"digest_{today_hkt}_PM.json"
    preexisting_file.write_text(
        json.dumps(
            {
                "ok": True,
                "status": "emails_fetched",
                "date": today_hkt,
                "period": "PM",
                "count": 1,
                "mail_fetch": {"pages": 1, "listed": 1, "more_unfetched": False, "failed_reads": 0},
                "emails": [
                    {
                        "id": "gmail-reused-badcov-1",
                        "from": "analyst@gs.com",
                        "subject": "Prior Note",
                        "date": "Mon, 30 Nov 2026 01:00:00 +0000",
                        "is_priority": True,
                        "body_length": len(body_text),
                        "image_job": {"status": "no_images"},
                        "source": "sales-notes",
                        "document_id": None,
                        "original_path": None,
                        "research_eligible": True,
                        "body": body_text,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    gmail_full_reused = {
        "id": "gmail-reused-badcov-1",
        "payload": {
            "mimeType": "text/plain",
            "headers": [
                {"name": "From", "value": "analyst@gs.com"},
                {"name": "Subject", "value": "Prior Note"},
                {"name": "Message-ID", "value": "<reused-badcov@gs.com>"},
            ],
            "body": {"data": _b64.urlsafe_b64encode(body_text.encode("utf-8")).decode("ascii")},
        },
    }
    raw_eml_reused = (
        b"From: analyst@gs.com\r\n"
        b"Subject: Prior Note\r\n"
        b"Date: Mon, 30 Nov 2026 01:00:00 +0000\r\n"
        b"Message-ID: <reused-badcov@gs.com>\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        + body_text.encode("utf-8")
    )
    reused_shadow_argv: list[str] = []

    def _reused_bad_cov_runner(argv: list[str], *, input_bytes: bytes | None = None, **_kw: Any) -> Any:
        if "market_digest_cli.py" in argv[1] and "shadow-compare" in argv:
            reused_shadow_argv.extend(argv)
            assert input_bytes is not None
            fd_path = argv[argv.index("--formal-digest-file") + 1]
            fcov = argv[argv.index("--formal-coverage-json") + 1] if "--formal-coverage-json" in argv else None
            fake_proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
            fake_proxy.production_source = "legacy_gws"
            fake_proxy.shadow_source = "user_only"
            fake_proxy.ingest_backend = "shadow_compare_user_only"
            fake_proxy.execution_id = exec_reused
            fake_proxy.list_folders.return_value = [{"folder_id": "INBOX", "name": "Inbox"}]
            fake_proxy.list_messages.return_value = {"items": ["fm-reused-badcov"], "has_more": False, "page_token": ""}
            fake_proxy.get_message.return_value = {
                "message_id": "fm-reused-badcov",
                "internal_date": str(now_ms),
                "raw": _b64.urlsafe_b64encode(raw_eml_reused).decode("ascii"),
            }
            fake_proxy.check_epoch.return_value = {"ok": True}
            buf_s = StringIO()
            with (
                patch.object(sys, "stdin", StringIO(input_bytes.decode("utf-8"))),
                patch.object(cli, "JSON_MODE", True),
                patch.object(cli, "gws_run", create_autospec(cli.gws_run, return_value=gmail_full_reused)),
                patch.object(fmi, "FeishuMailProxyClient", create_autospec(fmi.FeishuMailProxyClient, return_value=fake_proxy)),
                patch.object(cli, "output", create_autospec(cli.output, side_effect=lambda d: buf_s.write(json.dumps(d)))),
            ):
                cli.cmd_shadow_compare(
                    SimpleNamespace(
                        period="PM",
                        date=today_hkt,
                        mail_proxy_stdin=True,
                        formal_digest_file=fd_path,
                        formal_empty_shift=False,
                        formal_coverage_json=fcov,
                    ),
                    {
                        "gmail": {"label_id": "LBL_PROCESSED"},
                        "email_sources": {"domains": ["gs.com"], "priority_senders": ["analyst"]},
                        "embedding": {"model": "gemini-embedding-2-preview"},
                    },
                )
            return mdi.ChildResult(
                returncode=0,
                stdout=buf_s.getvalue(),
                stdout_truncated=False,
                stderr_byte_count=0,
                stderr_truncated=False,
                timed_out=False,
                pid=93023,
                still_running=False,
            )
        if "market_digest_cli.py" in argv[1]:
            return mdi.ChildResult(
                returncode=0,
                stdout=json.dumps(
                    {
                        "ok": True,
                        "status": "reused_existing",
                        "date": today_hkt,
                        "period": "PM",
                        "count": 1,
                        "output_file": str(preexisting_file),
                        # Missing `more_unfetched` -> fails `_sanitize_mail_fetch`
                        "mail_fetch": {"pages": 1, "listed": 0, "failed_reads": 0},
                    }
                ),
                stdout_truncated=False,
                stderr_byte_count=0,
                stderr_truncated=False,
                timed_out=False,
                pid=93021,
                still_running=False,
            )
        return mdi.ChildResult(
            returncode=0,
            stdout=json.dumps({"ok": True, "status": "no_new_docs", "date": today_hkt, "period": "PM"}),
            stdout_truncated=False,
            stderr_byte_count=0,
            stderr_truncated=False,
            timed_out=False,
            pid=93022,
            still_running=False,
        )

    prep_reused = mdi.prepare_execution_inputs(
        cfg_reused, "PM", exec_reused, now=now_hkt, runner=_reused_bad_cov_runner, env_builder=lambda *a, **k: {}
    )
    assert prep_reused["ok"] is True
    assert prep_reused["digest_outcome"] == "reused_existing"

    shadow_desc_reused = json.dumps(
        {
            "uds_socket_path": "/tmp/fake_reused_badcov.sock",
            "session_secret": "sec",
            "production_source": "legacy_gws",
            "shadow_source": "user_only",
            "ingest_backend": "shadow_compare_user_only",
            "execution_id": exec_reused,
        }
    ).encode("utf-8") + b"\n"
    with patch.object(
        mdi,
        "_start_mail_uds_proxy",
        create_autospec(mdi._start_mail_uds_proxy, return_value=(fake_uds, shadow_desc_reused)),
    ):
        sh_reused = mdi.run_shadow_compare_inputs(
            cfg_reused,
            "PM",
            exec_reused,
            now=now_hkt,
            runner=_reused_bad_cov_runner,
            env_builder=lambda *a, **k: {},
            mail_bundle={"ingest_backend": "shadow_compare_user_only"},
        )
    assert "--formal-coverage-json" in reused_shadow_argv
    assert json.loads(reused_shadow_argv[reused_shadow_argv.index("--formal-coverage-json") + 1]) == {}
    assert sh_reused["shadow_compare"]["all_green"] is False
    assert "prod_coverage_missing" in sh_reused["shadow_compare"]["all_green_reasons"]
    rep_reused_p = fmi.mail_ingest_state_dir(tmp_path) / "shadow_reports" / f"shadow_{today_hkt}_PM_{exec_reused}.json"
    assert rep_reused_p.is_file()
    assert fmi.is_shadow_report_eligible_green(json.loads(rep_reused_p.read_text(encoding="utf-8"))) is False
    assert never_spawn.call_count == 0


def test_shadow_accuracy_r3_dedupe_cross_folder_feishu_and_order_independent_pairing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shadow accuracy R3 Item 1 (Codex Medium #1 & Low #1):
    1. Cross-folder duplicate Feishu message ID: two no-RFC identical-body Gmail emails while
       Feishu received only ONE message returned by BOTH INBOX and ARCHIVE folders MUST dedupe by
       `(mailbox_key, feishu_message_id)` and leave 1 Gmail email in `prod_only_messages` -> FAIL.
    2. Direct `build_shadow_compare_report` also dedupes `(mailbox_key, feishu_message_id)` and
       marks missing `feishu_message_id` as failed (`shadow_item_missing_message_id`).
    3. Order-independent no-RFC pairing prioritizes `(body_sha256, source_type, image_count)`:
       two identical-body, same-source messages with `image_count` 0 and 1 listed in opposite
       orders match cleanly with zero `image_count_diffs` (`all_green=True`); mixed exact + diff
       candidates also yield identical diff counts regardless of scan order.
    """
    import base64 as _b64
    from datetime import timezone as _tz
    from io import StringIO

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    cli = _load_module("test_cli_shadow_r3_item1", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fmi = cli.feishu_ingest_helpers()

    hkt = _tz(timedelta(hours=8))
    now_hkt = datetime(2026, 11, 30, 9, 40, tzinfo=hkt)
    today_hkt = now_hkt.strftime("%Y-%m-%d")
    now_ms = int(now_hkt.timestamp() * 1000)

    dup_body = "Identical no-RFC flash note body for cross-folder dedupe test."
    body_sha = fmi.canonical_body_sha256(dup_body)

    # --- 1. End-to-end multi-folder CLI shadow scan returning same `feishu_message_id` twice ---
    formal_doc = {
        "ok": True,
        "status": "emails_fetched",
        "date": today_hkt,
        "period": "AM",
        "count": 2,
        "mail_fetch": {"pages": 1, "listed": 2, "more_unfetched": False, "failed_reads": 0},
        "emails": [
            {
                "id": "gmail-r3-cf-1",
                "from": "analyst@gs.com",
                "subject": "Flash 1",
                "date": "Mon, 30 Nov 2026 00:10:00 +0000",
                "is_priority": True,
                "body_length": len(dup_body),
                "image_job": {"status": "no_images"},
                "source": "sales-notes",
                "document_id": None,
                "original_path": None,
                "research_eligible": True,
                "body": dup_body,
            },
            {
                "id": "gmail-r3-cf-2",
                "from": "analyst@gs.com",
                "subject": "Flash 2",
                "date": "Mon, 30 Nov 2026 00:11:00 +0000",
                "is_priority": True,
                "body_length": len(dup_body),
                "image_job": {"status": "no_images"},
                "source": "sales-notes",
                "document_id": None,
                "original_path": None,
                "research_eligible": True,
                "body": dup_body,
            },
        ],
    }
    formal_path = cli.DIGEST_OUTPUT_DIR / f"digest_{today_hkt}_AM.json"
    formal_path.write_text(json.dumps(formal_doc), encoding="utf-8")

    gmail_no_rfc = {
        eid: {
            "id": eid,
            "payload": {
                "mimeType": "text/plain",
                "headers": [
                    {"name": "From", "value": "analyst@gs.com"},
                    {"name": "Subject", "value": f"Flash {i}"},
                    {"name": "Date", "value": "Mon, 30 Nov 2026 00:10:00 +0000"},
                ],
                "body": {"data": _b64.urlsafe_b64encode(dup_body.encode("utf-8")).decode("ascii")},
            },
        }
        for i, eid in enumerate(("gmail-r3-cf-1", "gmail-r3-cf-2"), start=1)
    }
    raw_feishu_eml = (
        "From: analyst@gs.com\r\n"
        "Subject: Flash 1\r\n"
        "Date: Mon, 30 Nov 2026 00:10:00 +0000\r\n"
        "Content-Type: text/plain; charset=utf-8\r\n\r\n"
        f"{dup_body}"
    ).encode("utf-8")
    feishu_single = {
        "message_id": "fm-cf-only-1",
        "internal_date": str(now_ms),
        "raw": _b64.urlsafe_b64encode(raw_feishu_eml).decode("ascii"),
    }

    fake_proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
    fake_proxy.production_source = "legacy_gws"
    fake_proxy.shadow_source = "user_only"
    fake_proxy.ingest_backend = "shadow_compare_user_only"
    fake_proxy.execution_id = "exec-r3-cross-folder-dup"
    # BOTH INBOX and ARCHIVE return the EXACT SAME `fm-cf-only-1`!
    fake_proxy.list_messages.side_effect = lambda _mb, folder_id, **_kw: {
        "items": ["fm-cf-only-1"],
        "has_more": False,
        "page_token": "",
    }
    fake_proxy.get_message.side_effect = lambda _mb, mid: feishu_single
    fake_proxy.check_epoch.return_value = {"ok": True}

    cfg = {
        "gmail": {"label_id": "LBL_PROCESSED"},
        "email_sources": {"domains": ["gs.com"], "priority_senders": ["analyst"]},
        "embedding": {"model": "gemini-embedding-2-preview"},
        "feishu_mail": {"user_folders": ["INBOX", "ARCHIVE"]},
    }
    desc = {
        "uds_socket_path": "/tmp/fake_r3_cf.sock",
        "session_secret": "sec",
        "production_source": "legacy_gws",
        "shadow_source": "user_only",
        "ingest_backend": "shadow_compare_user_only",
        "execution_id": "exec-r3-cross-folder-dup",
    }
    buf = StringIO()
    with (
        patch.object(sys, "stdin", StringIO(json.dumps(desc) + "\n")),
        patch.object(cli, "JSON_MODE", True),
        patch.object(
            cli,
            "gws_run",
            create_autospec(cli.gws_run, side_effect=lambda *args: gmail_no_rfc[json.loads(args[5])["id"]]),
        ),
        patch.object(fmi, "FeishuMailProxyClient", create_autospec(fmi.FeishuMailProxyClient, return_value=fake_proxy)),
        patch.object(cli, "output", create_autospec(cli.output, side_effect=lambda d: buf.write(json.dumps(d)))),
    ):
        cli.cmd_shadow_compare(
            SimpleNamespace(period="AM", date=today_hkt, mail_proxy_stdin=True, formal_digest_file=str(formal_path)),
            dict(cfg),
        )
    sc_cf = json.loads(buf.getvalue())["shadow_compare"]
    assert sc_cf["all_green"] is False
    assert sc_cf["shadow_total"] == 1
    assert sc_cf["prod_total"] == 2
    assert sc_cf["matched_by_sha256"] == 1
    assert sc_cf["prod_only_count"] == 1
    assert "prod_only_messages" in sc_cf["all_green_reasons"]
    rep_cf_p = fmi.mail_ingest_state_dir(tmp_path) / "shadow_reports" / f"shadow_{today_hkt}_AM_exec-r3-cross-folder-dup.json"
    assert fmi.is_shadow_report_eligible_green(json.loads(rep_cf_p.read_text(encoding="utf-8"))) is False

    # --- 2. Direct `build_shadow_compare_report` dedupe + missing feishu_message_id ---
    cov_ok = {"pages": 1, "listed": 2, "more_unfetched": False, "failed_reads": 0}
    prod_two = [
        {"id": "g-1", "source_type": "sales-notes", "rfc_message_id": "", "body_sha256": body_sha, "image_count": 0},
        {"id": "g-2", "source_type": "sales-notes", "rfc_message_id": "", "body_sha256": body_sha, "image_count": 0},
    ]
    dup_feishu_item = {
        "mailbox_key": "user",
        "feishu_message_id": "fm-same-1",
        "source_type": "sales-notes",
        "rfc_message_id": "",
        "body_sha256": body_sha,
        "image_count": 0,
    }
    rep_dup = fmi.build_shadow_compare_report(
        shadow_items=[dup_feishu_item, dict(dup_feishu_item)],
        prod_items=prod_two,
        date_str=today_hkt,
        period="AM",
        ingest_backend="shadow_compare_user_only",
        shadow_coverage=cov_ok,
        prod_coverage=cov_ok,
        shift_succeeded=True,
    )
    assert rep_dup["all_green"] is False
    assert rep_dup["shadow_total"] == 1
    assert rep_dup["matched_by_sha256"] == 1
    assert len(rep_dup["prod_only_messages"]) == 1
    assert "prod_only_messages" in rep_dup["all_green_reasons"]

    rep_missing_id = fmi.build_shadow_compare_report(
        shadow_items=[{**dup_feishu_item, "feishu_message_id": ""}],
        prod_items=[prod_two[0]],
        date_str=today_hkt,
        period="AM",
        ingest_backend="shadow_compare_user_only",
        shadow_coverage=cov_ok,
        prod_coverage=cov_ok,
        shift_succeeded=True,
    )
    assert rep_missing_id["all_green"] is False
    assert "shadow_item_missing_message_id" in rep_missing_id["all_green_reasons"]

    # --- 3. Order-independent pairing by `(body_sha256, source_type, image_count)` ---
    prod_img_pair = [
        {"id": "g-img-0", "source_type": "sales-notes", "rfc_message_id": "", "body_sha256": body_sha, "image_count": 0},
        {"id": "g-img-1", "source_type": "sales-notes", "rfc_message_id": "", "body_sha256": body_sha, "image_count": 1},
    ]
    shadow_img_rev = [
        {"mailbox_key": "user", "feishu_message_id": "fm-img-1", "source_type": "sales-notes", "rfc_message_id": "", "body_sha256": body_sha, "image_count": 1},
        {"mailbox_key": "user", "feishu_message_id": "fm-img-0", "source_type": "sales-notes", "rfc_message_id": "", "body_sha256": body_sha, "image_count": 0},
    ]
    for p_ord in (prod_img_pair, list(reversed(prod_img_pair))):
        for s_ord in (shadow_img_rev, list(reversed(shadow_img_rev))):
            rep_ord = fmi.build_shadow_compare_report(
                shadow_items=s_ord,
                prod_items=p_ord,
                date_str=today_hkt,
                period="PM",
                ingest_backend="shadow_compare_user_only",
                shadow_coverage=cov_ok,
                prod_coverage=cov_ok,
                shift_succeeded=True,
            )
            assert rep_ord["all_green"] is True
            assert rep_ord["matched_by_sha256"] == 2
            assert rep_ord["image_count_diffs"] == []
            assert rep_ord["source_type_diffs"] == []
            assert fmi.is_shadow_report_eligible_green(rep_ord) is True

    # Mixed exact match (img=0) + mismatched item (img=2 vs 1): scan order must NOT steal exact match
    shadow_mixed = [
        {"mailbox_key": "user", "feishu_message_id": "fm-mix-2", "source_type": "sales-notes", "rfc_message_id": "", "body_sha256": body_sha, "image_count": 2},
        {"mailbox_key": "user", "feishu_message_id": "fm-mix-0", "source_type": "sales-notes", "rfc_message_id": "", "body_sha256": body_sha, "image_count": 0},
    ]
    rep_mix_a = fmi.build_shadow_compare_report(
        shadow_items=shadow_mixed,
        prod_items=prod_img_pair,
        date_str=today_hkt,
        period="PM",
        ingest_backend="shadow_compare_user_only",
        shadow_coverage=cov_ok,
        prod_coverage=cov_ok,
        shift_succeeded=True,
    )
    rep_mix_b = fmi.build_shadow_compare_report(
        shadow_items=list(reversed(shadow_mixed)),
        prod_items=list(reversed(prod_img_pair)),
        date_str=today_hkt,
        period="PM",
        ingest_backend="shadow_compare_user_only",
        shadow_coverage=cov_ok,
        prod_coverage=cov_ok,
        shift_succeeded=True,
    )
    assert rep_mix_a["all_green"] is False and rep_mix_b["all_green"] is False
    assert len(rep_mix_a["image_count_diffs"]) == 1
    assert len(rep_mix_b["image_count_diffs"]) == 1
    assert rep_mix_a["image_count_diffs"] == rep_mix_b["image_count_diffs"]


def test_shadow_accuracy_r3_mime_payload_id_validation_local_and_refetch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shadow accuracy R3 Item 2 (Codex Medium #2):
    1. When FUNDA original is missing and shadow falls back to a reused `image_job` queue JSON
       whose Gmail payload `id` belongs to a DIFFERENT email, shadow MUST NOT accept the wrong
       local payload; it MUST refetch by the formal Gmail `id`.
    2. Same when local `original_path` JSON has a mismatched or missing `id`.
    3. If Gmail refetch returns a payload with missing `id` or another email's `id`, shadow MUST
       fail the shift (both via `_fetch_gmail_message_full_readonly` / `gws_run` and via custom
       `fetch_gmail_message_fn`).
    """
    import base64 as _b64
    from datetime import timezone as _tz
    from io import StringIO

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    cli = _load_module("test_cli_shadow_r3_item2", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fmi = cli.feishu_ingest_helpers()

    hkt = _tz(timedelta(hours=8))
    now_hkt = datetime(2026, 11, 30, 9, 45, tzinfo=hkt)
    today_hkt = now_hkt.strftime("%Y-%m-%d")
    now_ms = int(now_hkt.timestamp() * 1000)

    body_new = "FUNDA_AI_NEW_DELIVERY_BODY_CONTENT"
    body_old = "FUNDA_AI_OLD_REUSED_JOB_BODY_CONTENT"

    # Reused image job belongs to OLD Gmail message `gmail-funda-old-1`, while formal digest is `gmail-funda-new-2`
    q_dir = tmp_path / "state" / "research-images" / "queue"
    q_dir.mkdir(parents=True, exist_ok=True)
    (q_dir / "funda-reused-job.json").write_text(
        json.dumps(
            {
                "kind": "gmail",
                "payload": {
                    "id": "gmail-funda-old-1",
                    "payload": {
                        "mimeType": "text/plain",
                        "headers": [
                            {"name": "From", "value": "fundaai@substack.com"},
                            {"name": "Subject", "value": "Funda Reused"},
                            {"name": "Message-ID", "value": "<funda-old-1@substack.com>"},
                        ],
                        "body": {"data": _b64.urlsafe_b64encode(body_old.encode("utf-8")).decode("ascii")},
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    formal_funda = cli.DIGEST_OUTPUT_DIR / f"digest_{today_hkt}_AM.json"
    formal_funda_doc = {
        "ok": True,
        "status": "emails_fetched",
        "date": today_hkt,
        "period": "AM",
        "count": 1,
        "mail_fetch": {"pages": 1, "listed": 1, "more_unfetched": False, "failed_reads": 0},
        "emails": [
            {
                "id": "gmail-funda-new-2",
                "from": "fundaai@substack.com",
                "subject": "Funda Reused",
                "date": "Mon, 30 Nov 2026 00:30:00 +0000",
                "is_priority": False,
                "body_length": len(body_new),
                "image_job": {"status": "queued", "job": "funda-reused-job"},
                "source": "funda-ai",
                "document_id": "funda:42",
                "original_path": "state/funda-ai/originals/missing_original.json",
                "research_eligible": True,
                "body": body_new,
            }
        ],
    }
    formal_funda.write_text(json.dumps(formal_funda_doc), encoding="utf-8")

    def _gmail_msg(msg_id: Any, rfc: str, body: str, *, omit_id: bool = False) -> dict[str, Any]:
        doc: dict[str, Any] = {
            "payload": {
                "mimeType": "text/plain",
                "headers": [
                    {"name": "From", "value": "fundaai@substack.com"},
                    {"name": "Subject", "value": "Funda Reused"},
                    {"name": "Message-ID", "value": rfc},
                ],
                "body": {"data": _b64.urlsafe_b64encode(body.encode("utf-8")).decode("ascii")},
            }
        }
        if not omit_id:
            doc["id"] = msg_id
        return doc

    def _feishu_funda(rfc: str, body: str) -> dict[str, Any]:
        raw_eml = (
            f"From: fundaai@substack.com\r\n"
            f"Subject: Funda Reused\r\n"
            f"Date: Mon, 30 Nov 2026 00:30:00 +0000\r\n"
            f"Message-ID: {rfc}\r\n"
            f"Content-Type: text/plain; charset=utf-8\r\n\r\n"
            f"{body}"
        ).encode("utf-8")
        return {
            "message_id": "fm-funda-new-2",
            "internal_date": str(now_ms),
            "raw": _b64.urlsafe_b64encode(raw_eml).decode("ascii"),
        }

    def _run_shadow(exec_id: str, gws_return: dict[str, Any], feishu_rfc: str, feishu_body: str) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
        fake_proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
        fake_proxy.production_source = "legacy_gws"
        fake_proxy.shadow_source = "user_only"
        fake_proxy.ingest_backend = "shadow_compare_user_only"
        fake_proxy.execution_id = exec_id
        fake_proxy.list_messages.return_value = {"items": ["fm-funda-new-2"], "has_more": False, "page_token": ""}
        fake_proxy.get_message.return_value = _feishu_funda(feishu_rfc, feishu_body)
        fake_proxy.check_epoch.return_value = {"ok": True}
        desc = {
            "uds_socket_path": f"/tmp/fake_{exec_id}.sock",
            "session_secret": "sec",
            "production_source": "legacy_gws",
            "shadow_source": "user_only",
            "ingest_backend": "shadow_compare_user_only",
            "execution_id": exec_id,
        }
        cfg = {
            "gmail": {"label_id": "LBL_PROCESSED"},
            "email_sources": {"domains": ["gs.com", "substack.com"], "priority_senders": []},
            "embedding": {"model": "gemini-embedding-2-preview"},
        }
        requested_ids: list[str] = []

        def _gws_side(*args: Any) -> dict[str, Any]:
            requested_ids.append(json.loads(args[5])["id"])
            return gws_return

        buf = StringIO()
        with (
            patch.object(sys, "stdin", StringIO(json.dumps(desc) + "\n")),
            patch.object(cli, "JSON_MODE", True),
            patch.object(cli, "gws_run", create_autospec(cli.gws_run, side_effect=_gws_side)),
            patch.object(fmi, "FeishuMailProxyClient", create_autospec(fmi.FeishuMailProxyClient, return_value=fake_proxy)),
            patch.object(cli, "output", create_autospec(cli.output, side_effect=lambda d: buf.write(json.dumps(d)))),
        ):
            cli.cmd_shadow_compare(
                SimpleNamespace(period="AM", date=today_hkt, mail_proxy_stdin=True, formal_digest_file=str(formal_funda)),
                dict(cfg),
            )
        sc = json.loads(buf.getvalue())["shadow_compare"]
        rep_p = fmi.mail_ingest_state_dir(tmp_path) / "shadow_reports" / f"shadow_{today_hkt}_AM_{exec_id}.json"
        return sc, json.loads(rep_p.read_text(encoding="utf-8")), requested_ids

    # 1a. Mismatched local `image_job` payload triggers refetch by formal ID `gmail-funda-new-2` -> all_green!
    sc_ok, rep_ok, req_ok = _run_shadow(
        "exec-r3-id-refetch-ok",
        _gmail_msg("gmail-funda-new-2", "<funda-new-2@substack.com>", body_new),
        "<funda-new-2@substack.com>",
        body_new,
    )
    assert req_ok == ["gmail-funda-new-2"]
    assert sc_ok["ok"] is True and sc_ok["all_green"] is True
    assert fmi.is_shadow_report_eligible_green(rep_ok) is True

    # 1b. Refetch returns payload with DIFFERENT `id` (even if Feishu matched that wrong payload) -> FAIL!
    sc_wrong, rep_wrong, req_wrong = _run_shadow(
        "exec-r3-refetch-wrong-id",
        _gmail_msg("gmail-funda-old-1", "<funda-old-1@substack.com>", body_old),
        "<funda-old-1@substack.com>",
        body_old,
    )
    assert req_wrong == ["gmail-funda-new-2"]
    assert sc_wrong["ok"] is False and sc_wrong["all_green"] is False
    assert sc_wrong["shadow_error"] == "shadow_gmail_refetch_failed:ValueError"
    assert fmi.is_shadow_report_eligible_green(rep_wrong) is False

    # 1c. Refetch returns payload with MISSING `id` -> FAIL!
    sc_noid, rep_noid, req_noid = _run_shadow(
        "exec-r3-refetch-missing-id",
        _gmail_msg(None, "<funda-new-2@substack.com>", body_new, omit_id=True),
        "<funda-new-2@substack.com>",
        body_new,
    )
    assert req_noid == ["gmail-funda-new-2"]
    assert sc_noid["ok"] is False and sc_noid["all_green"] is False
    assert sc_noid["shadow_error"] == "shadow_gmail_refetch_failed:ValueError"
    assert fmi.is_shadow_report_eligible_green(rep_noid) is False

    # 2. Local `original_path` with mismatched `id` also triggers refetch; custom fetcher returning wrong/missing `id` -> `IdMismatch`!
    bad_orig = tmp_path / "state" / "funda-ai" / "originals" / "wrong_orig.json"
    bad_orig.parent.mkdir(parents=True, exist_ok=True)
    bad_orig.write_text(json.dumps(_gmail_msg("gmail-other-id", "<other@substack.com>", body_new)), encoding="utf-8")
    doc_bad_orig = json.loads(json.dumps(formal_funda_doc))
    doc_bad_orig["emails"][0]["original_path"] = "state/funda-ai/originals/wrong_orig.json"

    refetch_calls: list[str] = []

    def _custom_wrong_id(eid: str) -> dict[str, Any]:
        refetch_calls.append(eid)
        return _gmail_msg("gmail-still-wrong", "<funda-new-2@substack.com>", body_new)

    items_w, _cov_w, err_w = cli._extract_shadow_compare_from_formal_digest(
        doc_bad_orig,
        data_root=tmp_path,
        fetch_gmail_message_fn=_custom_wrong_id,
    )
    assert refetch_calls == ["gmail-funda-new-2"]
    assert items_w is None
    assert err_w == "shadow_gmail_refetch_failed:IdMismatch"

    items_m, _cov_m, err_m = cli._extract_shadow_compare_from_formal_digest(
        doc_bad_orig,
        data_root=tmp_path,
        fetch_gmail_message_fn=lambda _eid: _gmail_msg(None, "<funda-new-2@substack.com>", body_new, omit_id=True),
    )
    assert items_m is None
    assert err_m == "shadow_gmail_refetch_failed:IdMismatch"


def test_shadow_accuracy_r3_failed_reads_missing_or_wrong_type_fails_shift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shadow accuracy R3 Item 3 (Codex Medium #3):
    `failed_reads` MUST be an explicit non-negative int. Missing `failed_reads` or wrong types
    (e.g. `"1"`, `"0"`, `True`, `False`, `-1`, `None`) MUST NOT be coerced to 0:
    1. `_sanitize_mail_fetch` rejects them (`None`).
    2. `reused_existing` with missing `failed_reads` or `failed_reads="1"` passes `{}` and fails
       the shift (`prod_coverage_missing`, `all_green=False`).
    3. `build_shadow_compare_report` rejects missing or wrong-type `failed_reads` on both
       `prod_coverage` and `shadow_coverage`.
    """
    import base64 as _b64
    from datetime import timezone as _tz
    from io import StringIO

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    mdi = _load_module("test_mdi_shadow_r3_item3", SCRIPTS_DIR / "market_digest_inputs.py")
    cli = _load_module("test_cli_shadow_r3_item3", MD_CLI_PATH)
    cli.DATA_ROOT = tmp_path
    cli.WORKSPACE = tmp_path
    cli.DB_PATH = tmp_path / "skills" / "market-digest" / "vectors.db"
    cli.DIGEST_OUTPUT_DIR = tmp_path / "skills" / "market-digest" / "output"
    cli.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    cli.DIGEST_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fmi = cli.feishu_ingest_helpers()

    # 1. Unit checks on `_sanitize_mail_fetch`
    assert mdi._sanitize_mail_fetch({"pages": 1, "listed": 0, "more_unfetched": False, "failed_reads": 0}) == {
        "pages": 1,
        "listed": 0,
        "more_unfetched": False,
        "failed_reads": 0,
    }
    assert mdi._sanitize_mail_fetch({"pages": 1, "listed": 2, "more_unfetched": False, "failed_reads": 2}) == {
        "pages": 1,
        "listed": 2,
        "more_unfetched": False,
        "failed_reads": 2,
    }
    for bad_cov in (
        {"pages": 1, "listed": 0, "more_unfetched": False},  # missing failed_reads
        {"pages": 1, "listed": 1, "more_unfetched": False, "failed_reads": "1"},  # string "1"
        {"pages": 1, "listed": 1, "more_unfetched": False, "failed_reads": "0"},  # string "0"
        {"pages": 1, "listed": 1, "more_unfetched": False, "failed_reads": None},  # None
        {"pages": 1, "listed": 1, "more_unfetched": False, "failed_reads": True},  # bool True
        {"pages": 1, "listed": 1, "more_unfetched": False, "failed_reads": False},  # bool False
        {"pages": 1, "listed": 1, "more_unfetched": False, "failed_reads": -1},  # negative
    ):
        assert mdi._sanitize_mail_fetch(bad_cov) is None

    # 2. Direct `build_shadow_compare_report` rejects missing/wrong-type `failed_reads`
    good_cov = {"pages": 1, "listed": 0, "more_unfetched": False, "failed_reads": 0}
    for bad_cov in (
        {"pages": 1, "listed": 0, "more_unfetched": False},
        {"pages": 1, "listed": 0, "more_unfetched": False, "failed_reads": "1"},
        {"pages": 1, "listed": 0, "more_unfetched": False, "failed_reads": "0"},
        {"pages": 1, "listed": 0, "more_unfetched": False, "failed_reads": False},
        {"pages": 1, "listed": 0, "more_unfetched": False, "failed_reads": -1},
    ):
        rep_p = fmi.build_shadow_compare_report(
            shadow_items=[],
            prod_items=[],
            date_str="2026-11-30",
            period="AM",
            ingest_backend="shadow_compare_user_only",
            shadow_coverage=good_cov,
            prod_coverage=bad_cov,
            shift_succeeded=True,
        )
        assert rep_p["all_green"] is False
        assert "prod_coverage_missing" in rep_p["all_green_reasons"]
        assert fmi.is_shadow_report_eligible_green(rep_p) is False

        rep_s = fmi.build_shadow_compare_report(
            shadow_items=[],
            prod_items=[],
            date_str="2026-11-30",
            period="AM",
            ingest_backend="shadow_compare_user_only",
            shadow_coverage=bad_cov,
            prod_coverage=good_cov,
            shift_succeeded=True,
        )
        assert rep_s["all_green"] is False
        assert "shadow_coverage_missing" in rep_s["all_green_reasons"]
        assert fmi.is_shadow_report_eligible_green(rep_s) is False

    # 3. End-to-end `reused_existing` with missing `failed_reads` and with `failed_reads: "1"` -> FAIL!
    hkt = _tz(timedelta(hours=8))
    now_hkt = datetime(2026, 11, 30, 10, 0, tzinfo=hkt)
    today_hkt = now_hkt.strftime("%Y-%m-%d")
    now_ms = int(now_hkt.timestamp() * 1000)

    skill_dir = tmp_path / "skills" / "market-digest"
    (skill_dir / "scripts").mkdir(parents=True, exist_ok=True)
    (skill_dir / "scripts" / "market_digest_cli.py").write_text("# stub\n", encoding="utf-8")
    tmtb_script = tmp_path / "tmtb.py"
    tmtb_script.write_text("# stub\n", encoding="utf-8")

    body_txt = "REUSED_BODY_FOR_BAD_FAILED_READS_TEST"
    gmail_full = {
        "id": "gmail-r3-fr-1",
        "payload": {
            "mimeType": "text/plain",
            "headers": [
                {"name": "From", "value": "analyst@gs.com"},
                {"name": "Subject", "value": "Prior"},
                {"name": "Message-ID", "value": "<r3-fr-1@gs.com>"},
            ],
            "body": {"data": _b64.urlsafe_b64encode(body_txt.encode("utf-8")).decode("ascii")},
        },
    }
    raw_eml = (
        b"From: analyst@gs.com\r\n"
        b"Subject: Prior\r\n"
        b"Date: Mon, 30 Nov 2026 01:00:00 +0000\r\n"
        b"Message-ID: <r3-fr-1@gs.com>\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        + body_txt.encode("utf-8")
    )

    for tag, bad_mail_fetch in (
        ("missing_fr", {"pages": 1, "listed": 0, "more_unfetched": False}),
        ("str_fr", {"pages": 1, "listed": 1, "more_unfetched": False, "failed_reads": "1"}),
    ):
        d_out = tmp_path / f"digest_out_{tag}"
        t_out = tmp_path / f"tmtb_out_{tag}"
        d_out.mkdir(parents=True, exist_ok=True)
        t_out.mkdir(parents=True, exist_ok=True)
        cfg_case = mdi.PrepareConfig(
            state_root=tmp_path / f"state_{tag}",
            skill_dir=skill_dir,
            tmtb_script=tmtb_script,
            digest_output_dir=d_out,
            tmtb_output_dir=t_out,
            python_executable=Path(sys.executable),
            repo_root=REPO_ROOT,
        )
        prior_file = d_out / f"digest_{today_hkt}_AM.json"
        prior_file.write_text(
            json.dumps(
                {
                    "ok": True,
                    "status": "emails_fetched",
                    "date": today_hkt,
                    "period": "AM",
                    "count": 1,
                    "mail_fetch": {"pages": 1, "listed": 1, "more_unfetched": False, "failed_reads": 0},
                    "emails": [
                        {
                            "id": "gmail-r3-fr-1",
                            "from": "analyst@gs.com",
                            "subject": "Prior",
                            "date": "Mon, 30 Nov 2026 01:00:00 +0000",
                            "is_priority": True,
                            "body_length": len(body_txt),
                            "image_job": {"status": "no_images"},
                            "source": "sales-notes",
                            "document_id": None,
                            "original_path": None,
                            "research_eligible": True,
                            "body": body_txt,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        exec_id = str(uuid.uuid4())
        captured_argv: list[str] = []

        def _runner(
            argv: list[str],
            *,
            input_bytes: bytes | None = None,
            _prior: Path = prior_file,
            _bad_mf: dict[str, Any] = bad_mail_fetch,
            _exec: str = exec_id,
            _cap: list[str] = captured_argv,
            **_kw: Any,
        ) -> Any:
            if "market_digest_cli.py" in argv[1] and "shadow-compare" in argv:
                _cap.extend(argv)
                assert input_bytes is not None
                fd_path = argv[argv.index("--formal-digest-file") + 1]
                fcov = argv[argv.index("--formal-coverage-json") + 1] if "--formal-coverage-json" in argv else None
                fake_proxy = create_autospec(fmi.FeishuMailProxyClient, instance=True)
                fake_proxy.production_source = "legacy_gws"
                fake_proxy.shadow_source = "user_only"
                fake_proxy.ingest_backend = "shadow_compare_user_only"
                fake_proxy.execution_id = _exec
                fake_proxy.list_messages.return_value = {"items": ["fm-r3-fr-1"], "has_more": False, "page_token": ""}
                fake_proxy.get_message.return_value = {
                    "message_id": "fm-r3-fr-1",
                    "internal_date": str(now_ms),
                    "raw": _b64.urlsafe_b64encode(raw_eml).decode("ascii"),
                }
                fake_proxy.check_epoch.return_value = {"ok": True}
                buf_s = StringIO()
                with (
                    patch.object(sys, "stdin", StringIO(input_bytes.decode("utf-8"))),
                    patch.object(cli, "JSON_MODE", True),
                    patch.object(cli, "gws_run", create_autospec(cli.gws_run, return_value=gmail_full)),
                    patch.object(fmi, "FeishuMailProxyClient", create_autospec(fmi.FeishuMailProxyClient, return_value=fake_proxy)),
                    patch.object(cli, "output", create_autospec(cli.output, side_effect=lambda d: buf_s.write(json.dumps(d)))),
                ):
                    cli.cmd_shadow_compare(
                        SimpleNamespace(
                            period="AM",
                            date=today_hkt,
                            mail_proxy_stdin=True,
                            formal_digest_file=fd_path,
                            formal_empty_shift=False,
                            formal_coverage_json=fcov,
                        ),
                        {
                            "gmail": {"label_id": "LBL_PROCESSED"},
                            "email_sources": {"domains": ["gs.com"], "priority_senders": ["analyst"]},
                            "embedding": {"model": "gemini-embedding-2-preview"},
                        },
                    )
                return mdi.ChildResult(
                    returncode=0,
                    stdout=buf_s.getvalue(),
                    stdout_truncated=False,
                    stderr_byte_count=0,
                    stderr_truncated=False,
                    timed_out=False,
                    pid=94003,
                    still_running=False,
                )
            if "market_digest_cli.py" in argv[1]:
                return mdi.ChildResult(
                    returncode=0,
                    stdout=json.dumps(
                        {
                            "ok": True,
                            "status": "reused_existing",
                            "date": today_hkt,
                            "period": "AM",
                            "count": 1,
                            "output_file": str(_prior),
                            "mail_fetch": _bad_mf,
                        }
                    ),
                    stdout_truncated=False,
                    stderr_byte_count=0,
                    stderr_truncated=False,
                    timed_out=False,
                    pid=94001,
                    still_running=False,
                )
            return mdi.ChildResult(
                returncode=0,
                stdout=json.dumps({"ok": True, "status": "no_new_docs", "date": today_hkt, "period": "AM"}),
                stdout_truncated=False,
                stderr_byte_count=0,
                stderr_truncated=False,
                timed_out=False,
                pid=94002,
                still_running=False,
            )

        prep = mdi.prepare_execution_inputs(
            cfg_case, "AM", exec_id, now=now_hkt, runner=_runner, env_builder=lambda *a, **k: {}
        )
        assert prep["ok"] is True
        assert prep["digest_outcome"] == "reused_existing"

        fake_uds = SimpleNamespace(is_revoked=False, stop=lambda: None)
        s_desc = json.dumps(
            {
                "uds_socket_path": f"/tmp/fake_{tag}.sock",
                "session_secret": "sec",
                "production_source": "legacy_gws",
                "shadow_source": "user_only",
                "ingest_backend": "shadow_compare_user_only",
                "execution_id": exec_id,
            }
        ).encode("utf-8") + b"\n"
        with patch.object(
            mdi,
            "_start_mail_uds_proxy",
            create_autospec(mdi._start_mail_uds_proxy, return_value=(fake_uds, s_desc)),
        ):
            sh = mdi.run_shadow_compare_inputs(
                cfg_case,
                "AM",
                exec_id,
                now=now_hkt,
                runner=_runner,
                env_builder=lambda *a, **k: {},
                mail_bundle={"ingest_backend": "shadow_compare_user_only"},
            )
        assert "--formal-coverage-json" in captured_argv
        assert json.loads(captured_argv[captured_argv.index("--formal-coverage-json") + 1]) == {}
        assert sh["shadow_compare"]["all_green"] is False
        assert "prod_coverage_missing" in sh["shadow_compare"]["all_green_reasons"]
        rep_p = fmi.mail_ingest_state_dir(tmp_path) / "shadow_reports" / f"shadow_{today_hkt}_AM_{exec_id}.json"
        assert fmi.is_shadow_report_eligible_green(json.loads(rep_p.read_text(encoding="utf-8"))) is False


def test_shadow_accuracy_r3_timeout_rerun_overwrites_stale_green_report_and_date_conflict_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shadow accuracy R3 Item 4 & Low #2 (Codex Medium #4 & Low #2):
    1. Same-execution rerun timeout: first shadow run writes an eligible green report on disk;
       second shadow run for the SAME `execution_id` times out before writing a report -> host
       MUST atomically overwrite the stale green report on disk with a failed `shadow_scan_timeout`
       report so the cutover probe no longer counts the shift as green.
    2. Conflicting authoritative dates between `attempt['authoritative_date']` and
       `attempt['result']['authoritative_date']` when BOTH date archives exist and binding matches
       `attempt['authoritative_date']` -> `_hashes_match` returns False AND `run_shadow_compare_inputs`
       rejects (`formal_batch_incomplete` / `authoritative_date_mismatch`) without spawning shadow.
    """
    from datetime import timezone as _tz

    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(tmp_path))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(REPO_ROOT / "scripts" / "dalton" / "research_runtime"))
    if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

    mdi = _load_module("test_mdi_shadow_r3_item4", SCRIPTS_DIR / "market_digest_inputs.py")
    fmi = _load_module("test_fmi_shadow_r3_item4", RUNTIME_SCRIPTS_DIR / "feishu_mail_ingest.py")

    hkt = _tz(timedelta(hours=8))
    now_day1 = datetime(2026, 11, 29, 9, 30, tzinfo=hkt)
    now_day2 = datetime(2026, 11, 30, 9, 30, tzinfo=hkt)
    date_1 = "2026-11-29"
    date_2 = "2026-11-30"

    skill_dir = tmp_path / "skills" / "market-digest"
    (skill_dir / "scripts").mkdir(parents=True, exist_ok=True)
    (skill_dir / "scripts" / "market_digest_cli.py").write_text("# stub\n", encoding="utf-8")
    tmtb_script = tmp_path / "tmtb.py"
    tmtb_script.write_text("# stub\n", encoding="utf-8")

    d_out = tmp_path / "digest_out"
    t_out = tmp_path / "tmtb_out"
    d_out.mkdir(parents=True, exist_ok=True)
    t_out.mkdir(parents=True, exist_ok=True)
    cfg = mdi.PrepareConfig(
        state_root=tmp_path / "state_r3_item4",
        skill_dir=skill_dir,
        tmtb_script=tmtb_script,
        digest_output_dir=d_out,
        tmtb_output_dir=t_out,
        python_executable=Path(sys.executable),
        repo_root=REPO_ROOT,
    )

    def _make_formal_runner(d_str: str) -> Any:
        def _run(argv: list[str], **_kw: Any) -> Any:
            if "market_digest_cli.py" in argv[1]:
                snap = d_out / f"digest_{d_str}_AM.json"
                snap.write_text(
                    json.dumps(
                        {
                            "ok": True,
                            "status": "emails_fetched",
                            "date": d_str,
                            "period": "AM",
                            "count": 1,
                            "mail_fetch": {"pages": 1, "listed": 1, "more_unfetched": False, "failed_reads": 0},
                            "emails": [{"id": f"g-{d_str}", "from": "a@gs.com", "body": f"BODY_{d_str}", "body_length": len(f"BODY_{d_str}")}],
                        }
                    ),
                    encoding="utf-8",
                )
                return mdi.ChildResult(
                    returncode=0,
                    stdout=json.dumps(
                        {
                            "ok": True,
                            "status": "emails_fetched",
                            "date": d_str,
                            "period": "AM",
                            "count": 1,
                            "output_file": str(snap),
                            "mail_fetch": {"pages": 1, "listed": 1, "more_unfetched": False, "failed_reads": 0},
                        }
                    ),
                    stdout_truncated=False,
                    stderr_byte_count=0,
                    stderr_truncated=False,
                    timed_out=False,
                    pid=95001,
                    still_running=False,
                )
            return mdi.ChildResult(
                returncode=0,
                stdout=json.dumps({"ok": True, "status": "no_new_docs", "date": d_str, "period": "AM"}),
                stdout_truncated=False,
                stderr_byte_count=0,
                stderr_truncated=False,
                timed_out=False,
                pid=95002,
                still_running=False,
            )

        return _run

    # Prepare formal batch for date_2
    exec_timeout = str(uuid.uuid4())
    prep_2 = mdi.prepare_execution_inputs(
        cfg, "AM", exec_timeout, now=now_day2, runner=_make_formal_runner(date_2), env_builder=lambda *a, **k: {}
    )
    assert prep_2["ok"] is True

    # --- 1. First shadow run writes green report; second rerun on SAME execution_id times out ---
    fake_uds = SimpleNamespace(is_revoked=False, stop=lambda: None)
    s_desc = json.dumps({"execution_id": exec_timeout, "ingest_backend": "shadow_compare_user_only"}).encode("utf-8") + b"\n"

    def _green_shadow_runner(argv: list[str], **_kw: Any) -> Any:
        assert "shadow-compare" in argv
        green_rep = fmi.build_shadow_compare_report(
            shadow_items=[],
            prod_items=[],
            date_str=date_2,
            period="AM",
            ingest_backend="shadow_compare_user_only",
            shadow_coverage={"pages": 1, "listed": 0, "more_unfetched": False, "failed_reads": 0},
            prod_coverage={"pages": 1, "listed": 0, "more_unfetched": False, "failed_reads": 0},
            shift_succeeded=True,
            execution_id=exec_timeout,
        )
        fmi.write_shadow_compare_report(tmp_path, green_rep, shift_succeeded=True)
        return mdi.ChildResult(
            returncode=0,
            stdout=json.dumps(
                {
                    "ok": True,
                    "date": date_2,
                    "period": "AM",
                    "shadow_compare": {
                        "ok": True,
                        "all_green": True,
                        "all_green_reasons": [],
                        "report_written": True,
                        "failed_reads": 0,
                        "prod_failed_reads": 0,
                    },
                }
            ),
            stdout_truncated=False,
            stderr_byte_count=0,
            stderr_truncated=False,
            timed_out=False,
            pid=95010,
            still_running=False,
        )

    def _timeout_shadow_runner(argv: list[str], **_kw: Any) -> Any:
        assert "shadow-compare" in argv
        return mdi.ChildResult(
            returncode=None,
            stdout="",
            stdout_truncated=False,
            stderr_byte_count=0,
            stderr_truncated=False,
            timed_out=True,
            pid=95011,
            still_running=False,
        )

    with patch.object(
        mdi,
        "_start_mail_uds_proxy",
        create_autospec(mdi._start_mail_uds_proxy, return_value=(fake_uds, s_desc)),
    ):
        sh_green = mdi.run_shadow_compare_inputs(
            cfg,
            "AM",
            exec_timeout,
            now=now_day2,
            runner=_green_shadow_runner,
            env_builder=lambda *a, **k: {},
            mail_bundle={"ingest_backend": "shadow_compare_user_only"},
        )
    assert sh_green["ok"] is True
    assert sh_green["shadow_compare"]["all_green"] is True
    rep_path = fmi.mail_ingest_state_dir(tmp_path) / "shadow_reports" / f"shadow_{date_2}_AM_{exec_timeout}.json"
    assert rep_path.is_file()
    assert fmi.is_shadow_report_eligible_green(json.loads(rep_path.read_text(encoding="utf-8"))) is True
    assert fmi.count_consecutive_green_shadow_shifts(tmp_path, required=1)["ready_for_cutover"] is True

    # Rerun same execution_id and time out -> MUST atomically overwrite stale green report on disk!
    with patch.object(
        mdi,
        "_start_mail_uds_proxy",
        create_autospec(mdi._start_mail_uds_proxy, return_value=(fake_uds, s_desc)),
    ):
        sh_timeout = mdi.run_shadow_compare_inputs(
            cfg,
            "AM",
            exec_timeout,
            now=now_day2,
            runner=_timeout_shadow_runner,
            env_builder=lambda *a, **k: {},
            mail_bundle={"ingest_backend": "shadow_compare_user_only"},
        )
    assert sh_timeout["ok"] is True
    assert sh_timeout["shadow_compare"]["failed"] is True
    assert sh_timeout["shadow_compare"]["all_green"] is False
    assert sh_timeout["shadow_compare"]["reason"] == "shadow_scan_timeout"
    assert sh_timeout["shadow_compare"]["report_written"] is True
    overwritten = json.loads(rep_path.read_text(encoding="utf-8"))
    assert overwritten["all_green"] is False
    assert overwritten["shadow_failed"] is True
    assert overwritten["shadow_error"] == "shadow_scan_timeout"
    assert "shadow_scan_timeout" in overwritten["all_green_reasons"]
    assert fmi.is_shadow_report_eligible_green(overwritten) is False
    assert fmi.count_consecutive_green_shadow_shifts(tmp_path, required=1)["ready_for_cutover"] is False

    # --- 2. Conflicting authoritative dates between `attempt` and `result` (both archives exist) ---
    exec_day1 = str(uuid.uuid4())
    prep_1 = mdi.prepare_execution_inputs(
        cfg, "AM", exec_day1, now=now_day1, runner=_make_formal_runner(date_1), env_builder=lambda *a, **k: {}
    )
    assert prep_1["ok"] is True
    # Both `batches/AM/2026-11-29/digest_source.json` and `batches/AM/2026-11-30/digest_source.json` exist!
    assert (cfg.state_root / "batches" / "AM" / date_1 / "digest_source.json").is_file()
    assert (cfg.state_root / "batches" / "AM" / date_2 / "digest_source.json").is_file()

    # Corrupt persisted day-2 attempt so `attempt.authoritative_date == date_1` (matching mutated binding)
    # while `result.authoritative_date == date_2` (whose hashes match day-2 archive).
    binding_2, _ = mdi._load_binding(cfg.state_root, exec_timeout)
    assert binding_2 is not None
    att_2, _ = mdi._load_bound_attempt(cfg.state_root, binding_2)
    assert att_2 is not None
    binding_2["authoritative_date"] = date_1
    binding_2["batch_id"] = f"AM/{date_1}"
    mdi._write_binding(cfg.state_root, binding_2)
    att_2["authoritative_date"] = date_1
    assert att_2["result"]["authoritative_date"] == date_2
    mdi._save_attempt(cfg.state_root, att_2)

    assert mdi._hashes_match(cfg.state_root, att_2) is False
    never_spawn = create_autospec(
        mdi.run_json_command,
        side_effect=AssertionError("shadow subprocess must not run on authoritative_date conflict"),
    )
    sh_conflict = mdi.run_shadow_compare_inputs(
        cfg,
        "AM",
        exec_timeout,
        now=now_day2,
        runner=never_spawn,
        env_builder=lambda *a, **k: {},
        mail_bundle={"ingest_backend": "shadow_compare_user_only"},
    )
    assert sh_conflict["ok"] is False
    assert sh_conflict["code"] == "formal_batch_incomplete"
    assert sh_conflict["reason"] == "authoritative_date_mismatch"
    assert never_spawn.call_count == 0
