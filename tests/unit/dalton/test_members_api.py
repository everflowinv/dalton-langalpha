"""Unit tests for admin member management API (GET/PATCH /api/v1/dalton/members)
and all-mode three-tier invite creation/redemption (Lane 198 Step 3).

All test doubles use ``unittest.mock.create_autospec``.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any
from unittest.mock import create_autospec

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.config import settings as app_settings
from src.dalton import (
    access_tiers,
    auth as dalton_auth,
    invites as invites_mod,
    settings as settings_mod,
)
from src.dalton.app import router as dalton_router_mod
from src.dalton.auth import roles as auth_roles
from src.dalton.capabilities import CORE_CAPABILITY, DALTON_ROUTE_CAPABILITY_REGISTRY
from src.dalton.database import members as members_db
from src.dalton.deployment_credentials import auth as dc_auth
from src.server.auth.jwt_bearer import AuthInfo
from src.server.database import pool as db_pool_mod
from src.server.utils import api as api_utils
from tests.unit.dalton.conftest import wire_db_roster_doubles

ADMIN_UID = "11111111-1111-4111-8111-111111111111"
ADMIN2_UID = "11111111-1111-4111-8111-222222222222"
INTERNAL_UID = "22222222-2222-4222-8222-222222222222"
EXTERNAL_UID = "33333333-3333-4333-8333-333333333333"
INVITE_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
SVC_TOKEN = "test-service-token-members-api"


def _make_test_app() -> FastAPI:
    app = FastAPI()
    app.include_router(dalton_router_mod.router)
    return app


def _setup_supabase_session(
    monkeypatch: pytest.MonkeyPatch,
    *,
    caller_uid: str,
    is_admin: bool,
) -> None:
    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_ENABLED", "true")
    monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", SVC_TOKEN)
    settings_mod.get_dalton_config.cache_clear()

    async def _fake_verify(_credentials: Any, **_kwargs: Any) -> AuthInfo:
        info = create_autospec(AuthInfo, instance=True)
        info.user_id = caller_uid
        return info

    verify_mock = create_autospec(
        dc_auth.verify_dalton_bearer,
        side_effect=_fake_verify,
    )
    monkeypatch.setattr(dc_auth, "verify_dalton_bearer", verify_mock)
    monkeypatch.setattr(
        dc_auth,
        "is_catalog_admin_async",
        create_autospec(dc_auth.is_catalog_admin_async, return_value=is_admin),
    )
    monkeypatch.setattr(
        dc_auth,
        "admit_caller",
        create_autospec(dc_auth.admit_caller, return_value=None),
    )


def _make_autospec_tx_db() -> tuple[Any, Any, dict[str, int]]:
    """Build an autospecced psycopg AsyncConnection + AsyncCursor with transaction tracking."""
    tx_state = {"entered": 0, "committed": 0, "rolled_back": 0}
    conn = create_autospec(psycopg.AsyncConnection, instance=True)
    cur = create_autospec(psycopg.AsyncCursor, instance=True)
    cur.__aenter__.return_value = cur
    cur.__aexit__.return_value = False
    conn.cursor.return_value = cur

    @asynccontextmanager
    async def _tx_cm(*_args: Any, **_kwargs: Any):
        tx_state["entered"] += 1
        try:
            yield None
        except Exception:
            tx_state["rolled_back"] += 1
            raise
        else:
            tx_state["committed"] += 1

    conn.transaction.side_effect = _tx_cm

    @asynccontextmanager
    async def _get_conn(_existing: Any = None):
        yield conn

    get_conn_mock = create_autospec(db_pool_mod.get_db_connection, side_effect=_get_conn)
    return get_conn_mock, conn, tx_state


def test_members_routes_registered_as_core_capability() -> None:
    assert DALTON_ROUTE_CAPABILITY_REGISTRY[("router.py", "list_members_endpoint")] is CORE_CAPABILITY
    assert (
        DALTON_ROUTE_CAPABILITY_REGISTRY[("router.py", "update_member_tier_endpoint")]
        is CORE_CAPABILITY
    )


def test_list_members_returns_formatted_roster_for_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_supabase_session(monkeypatch, caller_uid=ADMIN_UID, is_admin=True)
    now = datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc)
    get_conn_mock, conn, _ = _make_autospec_tx_db()
    cur = conn.cursor.return_value
    cur.fetchall.return_value = [
        {
            "user_id": ADMIN_UID,
            "name": "Alice Admin",
            "email": "alice@example.test",
            "tier": "admin",
            "granted_by": "env_import",
            "updated_at": now,
            "is_credential_holder": True,
        },
        {
            "user_id": EXTERNAL_UID,
            "name": "",
            "email": "guest@example.test",
            "tier": "external",
            "granted_by": ADMIN_UID,
            "updated_at": now,
            "is_credential_holder": False,
        },
    ]
    monkeypatch.setattr(members_db, "get_db_connection", get_conn_mock)

    client = TestClient(_make_test_app())
    resp = client.get(
        "/api/v1/dalton/members",
        headers={"Authorization": "Bearer admin-jwt"},
    )
    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "no-store"
    body = resp.json()
    assert len(body["members"]) == 2
    assert body["members"][0] == {
        "user_id": ADMIN_UID,
        "name": "Alice Admin",
        "email": "alice@example.test",
        "display_name": "Alice Admin",
        "tier": "admin",
        "granted_by": "env_import",
        "updated_at": now.isoformat(),
        "is_credential_holder": True,
    }
    assert body["members"][1] == {
        "user_id": EXTERNAL_UID,
        "name": None,
        "email": "guest@example.test",
        "display_name": "guest@example.test",
        "tier": "external",
        "granted_by": ADMIN_UID,
        "updated_at": now.isoformat(),
        "is_credential_holder": False,
    }


def test_patch_member_tier_updates_role_writes_audit_and_invalidates_after_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_supabase_session(monkeypatch, caller_uid=ADMIN_UID, is_admin=True)
    now = datetime(2026, 12, 5, 11, 0, tzinfo=timezone.utc)
    get_conn_mock, conn, tx_state = _make_autospec_tx_db()
    monkeypatch.setattr(db_pool_mod, "get_db_connection", get_conn_mock)

    existing = {
        "user_id": EXTERNAL_UID,
        "name": "Bob",
        "email": "bob@example.test",
        "display_name": "Bob",
        "tier": "external",
        "granted_by": "invite_redeem",
        "updated_at": None,
        "is_credential_holder": False,
    }
    monkeypatch.setattr(
        members_db,
        "get_member_with_role",
        create_autospec(members_db.get_member_with_role, return_value=existing),
    )

    events: list[str] = []

    async def _fake_set_user_role(
        user_id: str,
        tier: str,
        *,
        granted_by: str | None = None,
        conn: Any = None,
    ) -> dict[str, Any]:
        events.append("set_user_role")
        assert user_id == EXTERNAL_UID
        assert tier == "internal"
        assert granted_by == ADMIN_UID
        assert conn is not None
        assert tx_state["committed"] == 0
        return {
            "user_id": user_id,
            "tier": tier,
            "previous_tier": "external",
            "granted_by": granted_by,
            "updated_at": now,
        }

    async def _fake_audit(**kwargs: Any) -> None:
        events.append("record_role_audit")
        assert kwargs["target_user_id"] == EXTERNAL_UID
        assert kwargs["actor_user_id"] == ADMIN_UID
        assert kwargs["action"] == "set_tier"
        assert kwargs["previous_tier"] == "external"
        assert kwargs["new_tier"] == "internal"
        assert kwargs["conn"] is conn
        assert tx_state["committed"] == 0

    disable_cos_spy = create_autospec(members_db.disable_user_cos_sharing)
    invalidate_spy = create_autospec(access_tiers.invalidate_role_cache)

    async def _fake_publish(user_id: str | None = None) -> None:
        events.append("publish")
        assert user_id == EXTERNAL_UID
        assert tx_state["committed"] == 1

    publish_spy = create_autospec(
        access_tiers.publish_user_roles_changed,
        side_effect=_fake_publish,
    )

    monkeypatch.setattr(
        auth_roles,
        "set_user_role",
        create_autospec(auth_roles.set_user_role, side_effect=_fake_set_user_role),
    )
    monkeypatch.setattr(
        auth_roles,
        "record_role_audit",
        create_autospec(auth_roles.record_role_audit, side_effect=_fake_audit),
    )
    monkeypatch.setattr(members_db, "disable_user_cos_sharing", disable_cos_spy)
    monkeypatch.setattr(access_tiers, "invalidate_role_cache", invalidate_spy)
    monkeypatch.setattr(access_tiers, "publish_user_roles_changed", publish_spy)

    client = TestClient(_make_test_app())
    resp = client.patch(
        f"/api/v1/dalton/members/{EXTERNAL_UID}",
        headers={"Authorization": "Bearer admin-jwt"},
        json={"tier": "internal"},
    )
    assert resp.status_code == 200
    assert resp.json()["member"]["tier"] == "internal"
    assert resp.json()["member"]["granted_by"] == ADMIN_UID
    assert resp.json()["member"]["updated_at"] == now.isoformat()
    assert events == ["set_user_role", "record_role_audit", "publish"]
    assert tx_state == {"entered": 1, "committed": 1, "rolled_back": 0}
    disable_cos_spy.assert_not_awaited()
    invalidate_spy.assert_called_once_with(EXTERNAL_UID)
    publish_spy.assert_awaited_once_with(EXTERNAL_UID)


def test_patch_member_demote_to_external_disables_cos_rw_in_same_tx(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_supabase_session(monkeypatch, caller_uid=ADMIN_UID, is_admin=True)
    now = datetime(2026, 12, 5, 11, 30, tzinfo=timezone.utc)
    get_conn_mock, conn, tx_state = _make_autospec_tx_db()
    monkeypatch.setattr(db_pool_mod, "get_db_connection", get_conn_mock)

    existing = {
        "user_id": INTERNAL_UID,
        "name": "Carol",
        "email": "carol@example.test",
        "display_name": "Carol",
        "tier": "internal",
        "granted_by": "env_import",
        "updated_at": None,
        "is_credential_holder": False,
    }
    monkeypatch.setattr(
        members_db,
        "get_member_with_role",
        create_autospec(members_db.get_member_with_role, return_value=existing),
    )
    monkeypatch.setattr(
        auth_roles,
        "set_user_role",
        create_autospec(
            auth_roles.set_user_role,
            return_value={
                "user_id": INTERNAL_UID,
                "tier": "external",
                "previous_tier": "internal",
                "granted_by": ADMIN_UID,
                "updated_at": now,
            },
        ),
    )
    audit_spy = create_autospec(auth_roles.record_role_audit)
    monkeypatch.setattr(auth_roles, "record_role_audit", audit_spy)
    publish_spy = create_autospec(access_tiers.publish_user_roles_changed)
    monkeypatch.setattr(access_tiers, "publish_user_roles_changed", publish_spy)

    # Let the real disable_user_cos_sharing execute SQL on the autospecced cursor
    # so we verify the exact upsert SQL runs inside the same transaction.
    cur = conn.cursor.return_value
    executed_sqls: list[tuple[str, Any]] = []

    async def _capture_exec(sql: str, params: Any = None) -> None:
        assert tx_state["committed"] == 0
        executed_sqls.append((" ".join(sql.split()), params))

    cur.execute.side_effect = _capture_exec

    client = TestClient(_make_test_app())
    resp = client.patch(
        f"/api/v1/dalton/members/{INTERNAL_UID}",
        headers={"Authorization": "Bearer admin-jwt"},
        json={"tier": "external"},
    )
    assert resp.status_code == 200
    assert resp.json()["member"]["tier"] == "external"
    assert tx_state == {"entered": 1, "committed": 1, "rolled_back": 0}
    audit_spy.assert_awaited_once()
    assert audit_spy.await_args.kwargs["previous_tier"] == "internal"
    assert audit_spy.await_args.kwargs["new_tier"] == "external"
    assert audit_spy.await_args.kwargs["action"] == "set_tier"
    cos_sqls = [
        (sql_text, params)
        for sql_text, params in executed_sqls
        if "dalton_user_sharing" in sql_text
    ]
    assert len(cos_sqls) == 1
    sql_text, params = cos_sqls[0]
    assert "INSERT INTO dalton_user_sharing" in sql_text
    assert "cos_rw_enabled = FALSE" in sql_text
    assert params == (INTERNAL_UID,)
    publish_spy.assert_awaited_once_with(INTERNAL_UID)


def test_patch_member_last_admin_returns_409_chinese_detail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_supabase_session(monkeypatch, caller_uid=ADMIN_UID, is_admin=True)
    get_conn_mock, _conn, tx_state = _make_autospec_tx_db()
    monkeypatch.setattr(db_pool_mod, "get_db_connection", get_conn_mock)

    monkeypatch.setattr(
        members_db,
        "get_member_with_role",
        create_autospec(
            members_db.get_member_with_role,
            return_value={
                "user_id": ADMIN_UID,
                "name": "Sole Admin",
                "email": "sole@example.test",
                "display_name": "Sole Admin",
                "tier": "admin",
                "granted_by": "bootstrap",
                "updated_at": None,
                "is_credential_holder": False,
            },
        ),
    )
    monkeypatch.setattr(
        auth_roles,
        "set_user_role",
        create_autospec(
            auth_roles.set_user_role,
            side_effect=auth_roles.LastAdminProtectedError(),
        ),
    )
    audit_spy = create_autospec(auth_roles.record_role_audit)
    monkeypatch.setattr(auth_roles, "record_role_audit", audit_spy)
    publish_spy = create_autospec(access_tiers.publish_user_roles_changed)
    monkeypatch.setattr(access_tiers, "publish_user_roles_changed", publish_spy)

    client = TestClient(_make_test_app())
    resp = client.patch(
        f"/api/v1/dalton/members/{ADMIN_UID}",
        headers={"Authorization": "Bearer admin-jwt"},
        json={"tier": "internal"},
    )
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "last_admin"
    assert "管理员" in resp.json()["detail"]["message"]
    assert tx_state["rolled_back"] == 1
    assert tx_state["committed"] == 0
    audit_spy.assert_not_awaited()
    publish_spy.assert_not_awaited()


def test_patch_member_credential_holder_returns_409_chinese_detail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_supabase_session(monkeypatch, caller_uid=ADMIN2_UID, is_admin=True)
    get_conn_mock, _conn, tx_state = _make_autospec_tx_db()
    monkeypatch.setattr(db_pool_mod, "get_db_connection", get_conn_mock)

    monkeypatch.setattr(
        members_db,
        "get_member_with_role",
        create_autospec(
            members_db.get_member_with_role,
            return_value={
                "user_id": ADMIN_UID,
                "name": "Holder Admin",
                "email": "holder@example.test",
                "display_name": "Holder Admin",
                "tier": "admin",
                "granted_by": "env_import",
                "updated_at": None,
                "is_credential_holder": True,
            },
        ),
    )
    monkeypatch.setattr(
        auth_roles,
        "set_user_role",
        create_autospec(
            auth_roles.set_user_role,
            side_effect=auth_roles.CredentialHolderProtectedError(),
        ),
    )
    audit_spy = create_autospec(auth_roles.record_role_audit)
    monkeypatch.setattr(auth_roles, "record_role_audit", audit_spy)
    publish_spy = create_autospec(access_tiers.publish_user_roles_changed)
    monkeypatch.setattr(access_tiers, "publish_user_roles_changed", publish_spy)

    client = TestClient(_make_test_app())
    resp = client.patch(
        f"/api/v1/dalton/members/{ADMIN_UID}",
        headers={"Authorization": "Bearer admin-jwt"},
        json={"tier": "external"},
    )
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "credential_holder"
    assert "凭据持有人" in resp.json()["detail"]["message"]
    assert tx_state["rolled_back"] == 1
    assert tx_state["committed"] == 0
    audit_spy.assert_not_awaited()
    publish_spy.assert_not_awaited()


def test_members_endpoints_reject_non_admin_service_token_and_non_session_tokens_403(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_supabase_session(monkeypatch, caller_uid=INTERNAL_UID, is_admin=False)
    client = TestClient(_make_test_app())

    for method, path, payload in [
        ("GET", "/api/v1/dalton/members", None),
        ("PATCH", f"/api/v1/dalton/members/{EXTERNAL_UID}", {"tier": "internal"}),
    ]:
        non_admin_resp = client.request(
            method,
            path,
            headers={"Authorization": "Bearer member-jwt"},
            json=payload,
        )
        assert non_admin_resp.status_code == 403

        svc_resp = client.request(
            method,
            path,
            headers={"X-Service-Token": SVC_TOKEN},
            json=payload,
        )
        assert svc_resp.status_code == 403

        cli_resp = client.request(
            method,
            path,
            headers={"Authorization": "Bearer lac1_computer_cli_token"},
            json=payload,
        )
        assert cli_resp.status_code == 403

    # OSS passwordless mode also returns 403 login_mode_required
    monkeypatch.setenv("DALTON_AUTH_MODE", "oss")
    settings_mod.get_dalton_config.cache_clear()
    oss_resp = client.get("/api/v1/dalton/members")
    assert oss_resp.status_code == 403


@pytest.mark.asyncio
async def test_supabase_mode_admin_tiered_invites_and_redemption_lands_correct_tier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")
    monkeypatch.setenv("SUPABASE_URL", "https://example.supabase.co")
    monkeypatch.setenv("SUPABASE_SECRET_KEY", "sb_secret_test_key")
    monkeypatch.setenv("DALTON_FRONTEND_URL", "https://dalton.example.test")
    monkeypatch.setenv("DALTON_INVITE_EMAIL_DOMAIN", "team.dalton.local")
    settings_mod.get_dalton_config.cache_clear()
    invites_mod.invalidate_team_members_cache()

    wire_db_roster_doubles(
        monkeypatch,
        roles_by_id={ADMIN_UID: "admin", INTERNAL_UID: "internal"},
        holder_user_id=ADMIN_UID,
        patch_members_db=False,
    )

    stored_invites: list[dict[str, Any]] = []
    now = datetime.now(timezone.utc)

    async def _fake_insert_invite(
        *,
        invite_id: str | None = None,
        token_sha256: str,
        created_by_user_id: str,
        expires_at: datetime,
        tier: str | None = None,
        conn: Any = None,
    ) -> dict[str, Any]:
        row = {
            "invite_id": invite_id or INVITE_ID,
            "token_sha256": token_sha256,
            "created_by_user_id": created_by_user_id,
            "created_at": now,
            "expires_at": expires_at,
            "tier": tier or "external",
            "redeeming_username": None,
            "redeeming_at": None,
            "used_at": None,
            "used_by_email": None,
            "supabase_user_id": None,
            "revoked_at": None,
        }
        stored_invites.append(row)
        return row

    monkeypatch.setattr(
        members_db,
        "insert_invite",
        create_autospec(members_db.insert_invite, side_effect=_fake_insert_invite),
    )

    # Admin can create internal, admin, and external invites in supabase mode
    created_internal = await invites_mod.create_invite_for_pm(ADMIN_UID, tier="internal")
    assert created_internal["tier"] == "internal"
    created_admin = await invites_mod.create_invite_for_pm(ADMIN_UID, tier="admin")
    assert created_admin["tier"] == "admin"
    assert [r["tier"] for r in stored_invites] == ["internal", "admin"]

    # Internal member is still restricted to external invites in supabase mode
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc_internal_forbidden:
        await invites_mod.create_invite_for_pm(INTERNAL_UID, tier="internal")
    assert exc_internal_forbidden.value.status_code == 403

    with pytest.raises(HTTPException) as exc_admin_forbidden:
        await invites_mod.create_invite_for_pm(INTERNAL_UID, tier="admin")
    assert exc_admin_forbidden.value.status_code == 403

    # Redeem the internal invite in supabase mode -> records pending UUID role 'internal' in Phase 3 tx
    invite_row = stored_invites[0]
    raw_token = created_internal["token"]
    invitee_uid = "99999999-9999-4999-8999-999999999999"

    get_conn_mock, conn, tx_state = _make_autospec_tx_db()
    monkeypatch.setattr(invites_mod, "get_db_connection", get_conn_mock)

    def _lock_invite(token_hash: str, *, conn: Any) -> dict[str, Any] | None:
        if token_hash == invite_row["token_sha256"]:
            return dict(invite_row)
        return None

    async def _mark_redeeming(
        *, invite_id: str, redeeming_username: str, conn: Any
    ) -> dict[str, Any]:
        invite_row["redeeming_username"] = redeeming_username
        return dict(invite_row)

    async def _mark_used(
        *,
        invite_id: str,
        used_by_email: str,
        supabase_user_id: str | None = None,
        conn: Any,
    ) -> dict[str, Any]:
        invite_row["used_at"] = now
        invite_row["used_by_email"] = used_by_email
        invite_row["supabase_user_id"] = supabase_user_id
        return dict(invite_row)

    monkeypatch.setattr(
        members_db,
        "lock_invite_by_token_hash",
        create_autospec(members_db.lock_invite_by_token_hash, side_effect=_lock_invite),
    )
    monkeypatch.setattr(
        members_db,
        "get_member_by_username",
        create_autospec(members_db.get_member_by_username, return_value=None),
    )
    monkeypatch.setattr(
        members_db,
        "get_member_by_email",
        create_autospec(members_db.get_member_by_email, return_value=None),
    )
    monkeypatch.setattr(
        members_db,
        "list_roster_pending_emails",
        create_autospec(members_db.list_roster_pending_emails, return_value=set()),
    )
    monkeypatch.setattr(
        members_db,
        "list_local_role_member_emails",
        create_autospec(members_db.list_local_role_member_emails, return_value=set()),
    )
    monkeypatch.setattr(
        members_db,
        "mark_invite_redeeming",
        create_autospec(members_db.mark_invite_redeeming, side_effect=_mark_redeeming),
    )
    monkeypatch.setattr(
        members_db,
        "insert_member",
        create_autospec(members_db.insert_member, return_value={"email": "newcolleague@team.dalton.local"}),
    )
    monkeypatch.setattr(
        members_db,
        "mark_invite_used",
        create_autospec(members_db.mark_invite_used, side_effect=_mark_used),
    )
    monkeypatch.setattr(
        invites_mod,
        "ensure_supabase_invite_user",
        create_autospec(
            invites_mod.ensure_supabase_invite_user,
            return_value={"id": invitee_uid, "email": "newcolleague@team.dalton.local"},
        ),
    )

    pending_role_spy = create_autospec(
        auth_roles.record_pending_invite_role,
        return_value="internal",
    )
    monkeypatch.setattr(auth_roles, "record_pending_invite_role", pending_role_spy)

    redeemed = await invites_mod.redeem_invite_token(
        token=raw_token,
        username="newcolleague",
        password="StrongPassword123!",
    )
    assert redeemed["ok"] is True
    assert redeemed["supabase_user_id"] == invitee_uid
    assert tx_state["committed"] == 2
    pending_role_spy.assert_awaited_once_with(
        user_id=invitee_uid,
        tier="internal",
        granted_by=ADMIN_UID,
        conn=conn,
    )


def test_create_invite_endpoint_requires_interactive_admin_session_for_internal_and_admin_tiers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    svc_token = "svc-token-for-invite-tier-auth-check-32chars"
    _setup_supabase_session(monkeypatch, caller_uid=ADMIN_UID, is_admin=True)
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", svc_token)
    monkeypatch.setenv("SUPABASE_URL", "https://example.supabase.co")
    monkeypatch.setenv("SUPABASE_SECRET_KEY", "sb_secret_test_key")
    monkeypatch.setenv("DALTON_FRONTEND_URL", "https://dalton.example.test")
    monkeypatch.setattr(api_utils, "_SERVICE_TOKEN", svc_token)
    settings_mod.get_dalton_config.cache_clear()
    invites_mod.invalidate_team_members_cache()

    async def _fake_verify_bearer(_credentials: Any, **_kwargs: Any) -> AuthInfo:
        info = create_autospec(AuthInfo, instance=True)
        info.user_id = ADMIN_UID
        return info

    monkeypatch.setattr(
        dalton_auth,
        "verify_dalton_bearer",
        create_autospec(dalton_auth.verify_dalton_bearer, side_effect=_fake_verify_bearer),
    )
    monkeypatch.setattr(
        api_utils,
        "admit_caller",
        create_autospec(api_utils.admit_caller, return_value=None),
    )

    wire_db_roster_doubles(
        monkeypatch,
        roles_by_id={ADMIN_UID: "admin", INTERNAL_UID: "internal"},
        holder_user_id=ADMIN_UID,
        patch_members_db=False,
    )

    now = datetime.now(timezone.utc)
    inserted_tiers: list[str] = []

    async def _fake_insert_invite(
        *,
        invite_id: str | None = None,
        token_sha256: str,
        created_by_user_id: str,
        expires_at: datetime,
        tier: str | None = None,
        conn: Any = None,
    ) -> dict[str, Any]:
        resolved_tier = tier or "external"
        inserted_tiers.append(resolved_tier)
        return {
            "invite_id": invite_id or INVITE_ID,
            "token_sha256": token_sha256,
            "created_by_user_id": created_by_user_id,
            "created_at": now,
            "expires_at": expires_at,
            "tier": resolved_tier,
            "redeeming_username": None,
            "redeeming_at": None,
            "used_at": None,
            "used_by_email": None,
            "supabase_user_id": None,
            "revoked_at": None,
        }

    monkeypatch.setattr(
        members_db,
        "insert_invite",
        create_autospec(members_db.insert_invite, side_effect=_fake_insert_invite),
    )

    client = TestClient(_make_test_app())
    svc_headers = {"X-Service-Token": svc_token, "X-User-Id": ADMIN_UID}

    # Service token requesting admin / internal invite -> 403 session_auth_required
    for blocked_tier in ("admin", "internal"):
        resp = client.post(
            "/api/v1/dalton/invites",
            headers=svc_headers,
            json={"tier": blocked_tier},
        )
        assert resp.status_code == 403
        assert resp.json()["detail"]["code"] == "session_auth_required"

    assert inserted_tiers == []

    # Service token requesting external invite (explicit or omitted) keeps existing behavior
    svc_ext_explicit = client.post(
        "/api/v1/dalton/invites",
        headers=svc_headers,
        json={"tier": "external"},
    )
    assert svc_ext_explicit.status_code == 200
    assert svc_ext_explicit.json()["tier"] == "external"

    svc_ext_default = client.post(
        "/api/v1/dalton/invites",
        headers=svc_headers,
    )
    assert svc_ext_default.status_code == 200
    assert svc_ext_default.json()["tier"] == "external"

    # Interactive web admin session can issue all three tiers
    web_headers = {"Authorization": "Bearer admin-jwt"}
    for allowed_tier in ("external", "internal", "admin"):
        resp = client.post(
            "/api/v1/dalton/invites",
            headers=web_headers,
            json={"tier": allowed_tier},
        )
        assert resp.status_code == 200
        assert resp.json()["tier"] == allowed_tier

    assert inserted_tiers == ["external", "external", "external", "internal", "admin"]


def test_patch_member_audit_uses_locked_previous_tier_from_set_user_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_supabase_session(monkeypatch, caller_uid=ADMIN_UID, is_admin=True)
    now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
    get_conn_mock, conn, tx_state = _make_autospec_tx_db()
    monkeypatch.setattr(db_pool_mod, "get_db_connection", get_conn_mock)

    # Pre-lock read saw stale tier "external", while concurrent admin moved it to
    # "internal" before set_user_role acquired its row lock.
    existing = {
        "user_id": EXTERNAL_UID,
        "name": "Bob",
        "email": "bob@example.test",
        "display_name": "Bob",
        "tier": "external",
        "granted_by": "invite_redeem",
        "updated_at": None,
        "is_credential_holder": False,
    }
    monkeypatch.setattr(
        members_db,
        "get_member_with_role",
        create_autospec(members_db.get_member_with_role, return_value=existing),
    )
    monkeypatch.setattr(
        auth_roles,
        "set_user_role",
        create_autospec(
            auth_roles.set_user_role,
            return_value={
                "user_id": EXTERNAL_UID,
                "tier": "admin",
                "previous_tier": "internal",
                "granted_by": ADMIN_UID,
                "updated_at": now,
            },
        ),
    )
    audit_spy = create_autospec(auth_roles.record_role_audit)
    monkeypatch.setattr(auth_roles, "record_role_audit", audit_spy)
    monkeypatch.setattr(
        access_tiers,
        "publish_user_roles_changed",
        create_autospec(access_tiers.publish_user_roles_changed),
    )

    client = TestClient(_make_test_app())
    resp = client.patch(
        f"/api/v1/dalton/members/{EXTERNAL_UID}",
        headers={"Authorization": "Bearer admin-jwt"},
        json={"tier": "admin"},
    )
    assert resp.status_code == 200
    assert tx_state == {"entered": 1, "committed": 1, "rolled_back": 0}
    audit_spy.assert_awaited_once()
    assert audit_spy.await_args.kwargs["previous_tier"] == "internal"
    assert audit_spy.await_args.kwargs["new_tier"] == "admin"
    assert audit_spy.await_args.kwargs["conn"] is conn


@pytest.mark.asyncio
async def test_set_user_role_returns_locked_previous_tier_for_admin_and_non_admin_updates() -> None:
    now = datetime(2026, 12, 5, 12, 15, tzinfo=timezone.utc)

    # 1) Non-admin target tier: reads previous_tier from the already-locked FOR UPDATE rows.
    _, conn_demote, _ = _make_autospec_tx_db()
    cur_demote = conn_demote.cursor.return_value
    demote_sqls: list[str] = []

    async def _exec_demote(sql: str, params: Any = None) -> None:
        norm = " ".join(sql.split())
        demote_sqls.append(norm)
        if "WHERE tier = 'admin' OR user_id = %s" in norm:
            cur_demote.fetchall.return_value = [
                {"user_id": ADMIN_UID, "tier": "admin"},
                {"user_id": ADMIN2_UID, "tier": "admin"},
            ]
        elif "FROM dalton_credential_holder" in norm:
            cur_demote.fetchone.return_value = {"holder_user_id": ADMIN_UID}
        elif "INSERT INTO dalton_user_roles" in norm:
            cur_demote.fetchone.return_value = {
                "user_id": ADMIN2_UID,
                "tier": "internal",
                "granted_by": ADMIN_UID,
                "created_at": now,
                "updated_at": now,
            }

    cur_demote.execute.side_effect = _exec_demote
    demote_res = await auth_roles.set_user_role(
        ADMIN2_UID,
        "internal",
        granted_by=ADMIN_UID,
        conn=conn_demote,
    )
    assert demote_res["previous_tier"] == "admin"
    assert demote_res["tier"] == "internal"
    assert any("FOR UPDATE" in s for s in demote_sqls)

    # 2) Admin target tier: acquires FOR UPDATE on target row before upsert and returns previous_tier.
    _, conn_promote, _ = _make_autospec_tx_db()
    cur_promote = conn_promote.cursor.return_value
    promote_sqls: list[str] = []

    async def _exec_promote(sql: str, params: Any = None) -> None:
        norm = " ".join(sql.split())
        promote_sqls.append(norm)
        if "SELECT tier FROM dalton_user_roles WHERE user_id = %s FOR UPDATE" in norm:
            cur_promote.fetchone.return_value = {"tier": "internal"}
        elif "INSERT INTO dalton_user_roles" in norm:
            cur_promote.fetchone.return_value = {
                "user_id": INTERNAL_UID,
                "tier": "admin",
                "granted_by": ADMIN_UID,
                "created_at": now,
                "updated_at": now,
            }

    cur_promote.execute.side_effect = _exec_promote
    promote_res = await auth_roles.set_user_role(
        INTERNAL_UID,
        "admin",
        granted_by=ADMIN_UID,
        conn=conn_promote,
    )
    assert promote_res["previous_tier"] == "internal"
    assert promote_res["tier"] == "admin"
    assert any(
        "SELECT tier FROM dalton_user_roles WHERE user_id = %s FOR UPDATE" in s
        for s in promote_sqls
    )
