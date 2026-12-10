"""Unit tests for member removal & restore admin APIs (Lane 245 Step 3).

Covers:
- Route capability registration (CORE_CAPABILITY)
- Auth enforcement: non-admin, PAT, CLI token, service token, OSS mode -> 403
- GET /api/v1/dalton/members -> removed_members (active phases only, days_remaining) + internal_transfer_enabled=True
- 409 Chinese conflict responses: self-removal, sole/last admin, credential holder, internal keep_data=True
- External seal -> GET /members -> restore closed loop
- 30-day trash -> GET /members -> undo restore closed loop
- Expired trash restore -> 409

All test doubles use ``unittest.mock.create_autospec``.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import create_autospec

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.config import settings as app_settings
from src.dalton import settings as settings_mod
from src.dalton.app import router as dalton_router_mod
from src.dalton.auth import roles as auth_roles
from src.dalton.capabilities import CORE_CAPABILITY, DALTON_ROUTE_CAPABILITY_REGISTRY
from src.dalton.database import member_removals as member_removals_db
from src.dalton.database import members as members_db
from src.dalton.database import team_model_catalog as catalog_db
from src.dalton.deployment_credentials import auth as dc_auth
from src.dalton.services import member_removal_phase1 as phase1_mod
from src.dalton.services import member_removal_worker as worker_mod
from src.dalton.services import member_restore as restore_mod
from src.server.auth.jwt_bearer import AuthInfo
from src.server.database import pool as db_pool_mod

ADMIN_UID = "11111111-1111-4111-8111-111111111111"
ADMIN2_UID = "11111111-1111-4111-8111-222222222222"
INTERNAL_UID = "22222222-2222-4222-8222-222222222222"
EXTERNAL_UID = "33333333-3333-4333-8333-333333333333"
REMOVAL_ID_1 = "aaaaaaaa-aaaa-4aaa-8aaa-111111111111"
REMOVAL_ID_2 = "bbbbbbbb-bbbb-4bbb-8bbb-222222222222"
SVC_TOKEN = "test-service-token-member-removal-api"

pytestmark = pytest.mark.real_member_removal_ledger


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

    monkeypatch.setattr(
        dc_auth,
        "verify_dalton_bearer",
        create_autospec(dc_auth.verify_dalton_bearer, side_effect=_fake_verify),
    )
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


def _patch_worker_wake(monkeypatch: pytest.MonkeyPatch) -> Any:
    worker_instance = create_autospec(worker_mod.MemberRemovalWorker, instance=True)
    monkeypatch.setattr(
        worker_mod.MemberRemovalWorker,
        "get_instance",
        create_autospec(
            worker_mod.MemberRemovalWorker.get_instance,
            return_value=worker_instance,
        ),
    )
    return worker_instance


def _make_phase1_guard_db(
    *,
    role_rows: list[dict[str, Any]],
    user_row: dict[str, Any] | None,
    holder_user_id: str | None = None,
    handback_pending: bool = False,
) -> tuple[Any, dict[str, int]]:
    """Autospecced async DB connection serving Lock Layer 0a queries for phase1 guard tests."""
    tx_state = {"entered": 0, "committed": 0, "rolled_back": 0}
    conn = create_autospec(psycopg.AsyncConnection, instance=True)
    cur = create_autospec(psycopg.AsyncCursor, instance=True)
    cur.__aenter__.return_value = cur
    cur.__aexit__.return_value = False
    conn.cursor.return_value = cur

    last_sql: list[str] = []

    async def _execute(sql: str, params: Any = None) -> None:
        _ = params
        last_sql.append(" ".join(sql.split()).lower())

    async def _fetchall() -> list[dict[str, Any]]:
        if last_sql and "from dalton_user_roles" in last_sql[-1]:
            return list(role_rows)
        return []

    async def _fetchone() -> dict[str, Any] | None:
        if not last_sql:
            return None
        q = last_sql[-1]
        if "from users where user_id" in q:
            return user_row
        if "from dalton_credential_holder" in q:
            return {"holder_user_id": holder_user_id} if holder_user_id else None
        if "from home_away" in q:
            return {"pending": handback_pending}
        if "clock_timestamp()" in q:
            now = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
            return {"db_now": now, "purge_after_30d": now + timedelta(days=30)}
        return None

    cur.execute.side_effect = _execute
    cur.fetchall.side_effect = _fetchall
    cur.fetchone.side_effect = _fetchone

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

    return create_autospec(db_pool_mod.get_db_connection, side_effect=_get_conn), tx_state


def test_member_removal_routes_registered_as_core_capability() -> None:
    assert (
        DALTON_ROUTE_CAPABILITY_REGISTRY[("router.py", "remove_member_endpoint")]
        is CORE_CAPABILITY
    )
    assert (
        DALTON_ROUTE_CAPABILITY_REGISTRY[("router.py", "restore_member_endpoint")]
        is CORE_CAPABILITY
    )


def test_remove_and_restore_reject_non_admin_pat_cli_service_token_and_oss_403(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_supabase_session(monkeypatch, caller_uid=INTERNAL_UID, is_admin=False)
    client = TestClient(_make_test_app())

    endpoints = [
        ("POST", f"/api/v1/dalton/members/{EXTERNAL_UID}/remove", {"keep_data": False}),
        ("POST", f"/api/v1/dalton/members/{EXTERNAL_UID}/restore", {"removal_id": REMOVAL_ID_1}),
    ]

    for method, path, payload in endpoints:
        # Non-admin interactive session -> 403 admin_required
        non_admin_resp = client.request(
            method,
            path,
            headers={"Authorization": "Bearer member-jwt"},
            json=payload,
        )
        assert non_admin_resp.status_code == 403
        assert non_admin_resp.json()["detail"]["code"] == "admin_required"

        # Platform PAT -> 403 session_auth_required
        pat_resp = client.request(
            method,
            path,
            headers={"Authorization": "Bearer la_pat_test_secret_token"},
            json=payload,
        )
        assert pat_resp.status_code == 403
        assert pat_resp.json()["detail"]["code"] == "session_auth_required"

        # Computer CLI token -> 403 session_auth_required
        cli_resp = client.request(
            method,
            path,
            headers={"Authorization": "Bearer lac1_computer_cli_token"},
            json=payload,
        )
        assert cli_resp.status_code == 403
        assert cli_resp.json()["detail"]["code"] == "session_auth_required"

        # Service token -> 403 session_auth_required
        svc_resp = client.request(
            method,
            path,
            headers={"X-Service-Token": SVC_TOKEN, "X-User-Id": ADMIN_UID},
            json=payload,
        )
        assert svc_resp.status_code == 403
        assert svc_resp.json()["detail"]["code"] == "session_auth_required"

    # OSS passwordless mode -> 403 login_mode_required
    monkeypatch.setenv("DALTON_AUTH_MODE", "oss")
    settings_mod.get_dalton_config.cache_clear()
    for method, path, payload in endpoints:
        oss_resp = client.request(method, path, json=payload)
        assert oss_resp.status_code == 403
        assert oss_resp.json()["detail"]["code"] == "login_mode_required"


def test_list_members_includes_removed_members_and_internal_transfer_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_supabase_session(monkeypatch, caller_uid=ADMIN_UID, is_admin=True)
    now = datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc)

    monkeypatch.setattr(
        members_db,
        "list_members_with_roles",
        create_autospec(
            members_db.list_members_with_roles,
            return_value=[
                {
                    "user_id": ADMIN_UID,
                    "name": "Alice Admin",
                    "email": "alice@example.test",
                    "display_name": "Alice Admin",
                    "tier": "admin",
                    "granted_by": "bootstrap",
                    "updated_at": now.isoformat(),
                    "is_credential_holder": True,
                }
            ],
        ),
    )
    monkeypatch.setattr(
        member_removals_db,
        "list_active_member_removals",
        create_autospec(
            member_removals_db.list_active_member_removals,
            return_value=[
                {
                    "removal_id": "rem-trashed-1",
                    "target_user_id": INTERNAL_UID,
                    "mode": "trash_30d",
                    "phase": "trashed",
                    "previous_tier": "internal",
                    "email_snapshot": "bob@example.test",
                    "name_snapshot": "Bob Analyst",
                    "removed_at": now - timedelta(days=5),
                    "purge_after": now + timedelta(days=24, hours=6),
                    "db_now": now,
                },
                {
                    "removal_id": "rem-sealed-1",
                    "target_user_id": EXTERNAL_UID,
                    "mode": "seal_external",
                    "phase": "sealed",
                    "previous_tier": "external",
                    "email_snapshot": "guest@example.test",
                    "name_snapshot": None,
                    "removed_at": now - timedelta(days=2),
                    "purge_after": None,
                    "db_now": now,
                },
                # Non-active row must be filtered out defensively
                {
                    "removal_id": "rem-restored-1",
                    "target_user_id": "99999999-9999-4999-8999-999999999999",
                    "mode": "trash_30d",
                    "phase": "restored",
                    "previous_tier": "internal",
                    "email_snapshot": "old@example.test",
                    "name_snapshot": "Old",
                    "removed_at": now - timedelta(days=10),
                    "purge_after": None,
                    "db_now": now,
                },
            ],
        ),
    )

    client = TestClient(_make_test_app())
    resp = client.get(
        "/api/v1/dalton/members",
        headers={"Authorization": "Bearer admin-jwt"},
    )
    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "no-store"
    body = resp.json()
    assert body["internal_transfer_enabled"] is True
    assert len(body["members"]) == 1
    assert len(body["removed_members"]) == 2

    trashed = body["removed_members"][0]
    assert trashed == {
        "removal_id": "rem-trashed-1",
        "user_id": INTERNAL_UID,
        "name": "Bob Analyst",
        "email": "bob@example.test",
        "display_name": "Bob Analyst",
        "previous_tier": "internal",
        "mode": "trash_30d",
        "phase": "trashed",
        "removed_at": (now - timedelta(days=5)).isoformat(),
        "purge_after": (now + timedelta(days=24, hours=6)).isoformat(),
        "days_remaining": 25,
    }

    sealed = body["removed_members"][1]
    assert sealed == {
        "removal_id": "rem-sealed-1",
        "user_id": EXTERNAL_UID,
        "name": None,
        "email": "guest@example.test",
        "display_name": "guest@example.test",
        "previous_tier": "external",
        "mode": "seal_external",
        "phase": "sealed",
        "removed_at": (now - timedelta(days=2)).isoformat(),
        "purge_after": None,
        "days_remaining": None,
    }


@pytest.mark.parametrize(
    ("exc_factory", "expected_code", "expected_snippet"),
    [
        (auth_roles.SelfRemovalProtectedError, "self", "其他管理员"),
        (auth_roles.LastAdminProtectedError, "last_admin", "管理员"),
        (auth_roles.CredentialHolderProtectedError, "credential_holder", "凭据持有人"),
    ],
)
def test_remove_member_protected_conflicts_return_409_chinese(
    monkeypatch: pytest.MonkeyPatch,
    exc_factory: type[Exception],
    expected_code: str,
    expected_snippet: str,
) -> None:
    _setup_supabase_session(monkeypatch, caller_uid=ADMIN_UID, is_admin=True)
    worker_spy = _patch_worker_wake(monkeypatch)
    monkeypatch.setattr(
        phase1_mod,
        "execute_member_removal_phase1",
        create_autospec(
            phase1_mod.execute_member_removal_phase1,
            side_effect=exc_factory(),
        ),
    )

    client = TestClient(_make_test_app())
    resp = client.post(
        f"/api/v1/dalton/members/{ADMIN2_UID}/remove",
        headers={"Authorization": "Bearer admin-jwt"},
        json={"keep_data": False},
    )
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["code"] == expected_code
    assert expected_snippet in detail["message"]
    worker_spy.wake.assert_not_called()


def test_remove_internal_member_keep_data_returns_409_when_transfer_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise the real Lock Layer 0a guard in phase1 with allow_internal_transfer=False."""
    _setup_supabase_session(monkeypatch, caller_uid=ADMIN_UID, is_admin=True)
    monkeypatch.setattr(dalton_router_mod, "INTERNAL_MEMBER_TRANSFER_ENABLED", False)
    worker_spy = _patch_worker_wake(monkeypatch)

    get_conn_mock, tx_state = _make_phase1_guard_db(
        role_rows=[
            {"user_id": ADMIN_UID, "tier": "admin"},
            {"user_id": INTERNAL_UID, "tier": "internal"},
        ],
        user_row={
            "user_id": INTERNAL_UID,
            "email": "bob@example.test",
            "name": "Bob Analyst",
        },
        holder_user_id=ADMIN_UID,
    )
    monkeypatch.setattr(phase1_mod, "get_db_connection", get_conn_mock)
    monkeypatch.setattr(
        phase1_mod,
        "acquire_catalog_shared_lock",
        create_autospec(catalog_db.acquire_catalog_shared_lock, return_value=None),
    )
    monkeypatch.setattr(
        member_removals_db,
        "has_active_member_removal",
        create_autospec(member_removals_db.has_active_member_removal, return_value=False),
    )

    client = TestClient(_make_test_app())
    resp = client.post(
        f"/api/v1/dalton/members/{INTERNAL_UID}/remove",
        headers={"Authorization": "Bearer admin-jwt"},
        json={"keep_data": True},
    )
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "internal_keep_unavailable"
    assert "内部成员" in resp.json()["detail"]["message"]
    assert tx_state["rolled_back"] == 1
    assert tx_state["committed"] == 0
    worker_spy.wake.assert_not_called()


def _setup_internal_keep_guard(
    monkeypatch: pytest.MonkeyPatch, *, handback_pending: bool = False
) -> dict[str, int]:
    get_conn_mock, tx_state = _make_phase1_guard_db(
        role_rows=[
            {"user_id": ADMIN_UID, "tier": "admin"},
            {"user_id": INTERNAL_UID, "tier": "internal"},
        ],
        user_row={
            "user_id": INTERNAL_UID,
            "email": "bob@example.test",
            "name": "Bob Analyst",
        },
        holder_user_id=ADMIN_UID,
        handback_pending=handback_pending,
    )
    monkeypatch.setattr(phase1_mod, "get_db_connection", get_conn_mock)
    monkeypatch.setattr(
        phase1_mod,
        "acquire_catalog_shared_lock",
        create_autospec(catalog_db.acquire_catalog_shared_lock, return_value=None),
    )
    monkeypatch.setattr(
        member_removals_db,
        "has_active_member_removal",
        create_autospec(member_removals_db.has_active_member_removal, return_value=False),
    )
    return tx_state


def test_remove_member_expected_mode_mismatch_returns_409_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The dialog showed "seal" (member was external) but the member is internal now."""
    _setup_supabase_session(monkeypatch, caller_uid=ADMIN_UID, is_admin=True)
    worker_spy = _patch_worker_wake(monkeypatch)
    tx_state = _setup_internal_keep_guard(monkeypatch)

    client = TestClient(_make_test_app())
    resp = client.post(
        f"/api/v1/dalton/members/{INTERNAL_UID}/remove",
        headers={"Authorization": "Bearer admin-jwt"},
        json={"keep_data": True, "expected_mode": "seal_external"},
    )
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "removal_mode_changed"
    assert tx_state["rolled_back"] == 1
    assert tx_state["committed"] == 0
    worker_spy.wake.assert_not_called()


def test_remove_internal_member_keep_data_refused_while_home_handback_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_supabase_session(monkeypatch, caller_uid=ADMIN_UID, is_admin=True)
    worker_spy = _patch_worker_wake(monkeypatch)
    tx_state = _setup_internal_keep_guard(monkeypatch, handback_pending=True)

    client = TestClient(_make_test_app())
    resp = client.post(
        f"/api/v1/dalton/members/{INTERNAL_UID}/remove",
        headers={"Authorization": "Bearer admin-jwt"},
        json={"keep_data": True, "expected_mode": "transfer_to_admin"},
    )
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["code"] == "home_handback_pending"
    assert "30 天回收站" in detail["message"]
    assert tx_state["rolled_back"] == 1
    assert tx_state["committed"] == 0
    worker_spy.wake.assert_not_called()


def test_remove_internal_member_keep_data_enters_transferring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Step 4g: an internal member with keep_data=True goes to transfer_to_admin / transferring."""
    _setup_supabase_session(monkeypatch, caller_uid=ADMIN_UID, is_admin=True)
    worker_spy = _patch_worker_wake(monkeypatch)
    now = datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)

    async def _fake_phase1(
        *,
        actor_user_id: str,
        target_user_id: str,
        keep_data: bool,
        client_ip: str | None = None,
        allow_internal_transfer: bool = True,
        expected_mode: str | None = None,
    ) -> dict[str, Any]:
        _ = client_ip
        assert actor_user_id == ADMIN_UID
        assert target_user_id == INTERNAL_UID
        assert keep_data is True
        assert allow_internal_transfer is True
        assert expected_mode == "transfer_to_admin"
        return {
            "removal_id": REMOVAL_ID_1,
            "target_user_id": target_user_id,
            "actor_user_id": actor_user_id,
            "mode": "transfer_to_admin",
            "phase": "transferring",
            "previous_tier": "internal",
            "email_snapshot": "bob@example.test",
            "name_snapshot": "Bob Analyst",
            "removed_at": now,
            "purge_after": None,
            "db_now": now,
        }

    monkeypatch.setattr(
        phase1_mod,
        "execute_member_removal_phase1",
        create_autospec(phase1_mod.execute_member_removal_phase1, side_effect=_fake_phase1),
    )

    client = TestClient(_make_test_app())
    resp = client.post(
        f"/api/v1/dalton/members/{INTERNAL_UID}/remove",
        headers={"Authorization": "Bearer admin-jwt"},
        json={"keep_data": True, "expected_mode": "transfer_to_admin"},
    )
    assert resp.status_code == 200
    removed = resp.json()["removed_member"]
    assert removed["user_id"] == INTERNAL_UID
    assert removed["mode"] == "transfer_to_admin"
    assert removed["phase"] == "transferring"
    assert removed["days_remaining"] is None
    worker_spy.wake.assert_called_once()


def test_external_seal_and_restore_closed_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_supabase_session(monkeypatch, caller_uid=ADMIN_UID, is_admin=True)
    worker_spy = _patch_worker_wake(monkeypatch)
    now = datetime(2026, 12, 7, 14, 0, tzinfo=timezone.utc)

    active_members: dict[str, dict[str, Any]] = {
        ADMIN_UID: {
            "user_id": ADMIN_UID,
            "name": "Alice Admin",
            "email": "alice@example.test",
            "display_name": "Alice Admin",
            "tier": "admin",
            "granted_by": "bootstrap",
            "updated_at": now.isoformat(),
            "is_credential_holder": True,
        },
        EXTERNAL_UID: {
            "user_id": EXTERNAL_UID,
            "name": "Guest One",
            "email": "guest@example.test",
            "display_name": "Guest One",
            "tier": "external",
            "granted_by": ADMIN_UID,
            "updated_at": now.isoformat(),
            "is_credential_holder": False,
        },
    }
    active_removals: dict[str, dict[str, Any]] = {}

    async def _list_members(*, conn: Any = None) -> list[dict[str, Any]]:
        _ = conn
        return list(active_members.values())

    async def _get_member(uid: str, *, conn: Any = None) -> dict[str, Any] | None:
        _ = conn
        return active_members.get(uid)

    async def _list_removals(*, conn: Any = None) -> list[dict[str, Any]]:
        _ = conn
        return list(active_removals.values())

    async def _fake_phase1(
        *,
        actor_user_id: str,
        target_user_id: str,
        keep_data: bool,
        client_ip: str | None = None,
        allow_internal_transfer: bool = True,
        expected_mode: str | None = None,
    ) -> dict[str, Any]:
        _ = client_ip
        assert actor_user_id == ADMIN_UID
        assert target_user_id == EXTERNAL_UID
        assert keep_data is True
        assert allow_internal_transfer is True
        member = active_members.pop(target_user_id)
        row = {
            "removal_id": REMOVAL_ID_1,
            "target_user_id": target_user_id,
            "actor_user_id": actor_user_id,
            "mode": "seal_external",
            "phase": "sealed",
            "previous_tier": member["tier"],
            "email_snapshot": member["email"],
            "name_snapshot": member["name"],
            "removed_at": now,
            "purge_after": None,
            "db_now": now,
        }
        active_removals[target_user_id] = row
        return row

    async def _fake_restore(
        target_user_id: str,
        actor_user_id: str,
        *,
        expected_removal_id: str | None = None,
        client_ip: str | None = None,
    ) -> dict[str, Any]:
        _ = client_ip
        assert actor_user_id == ADMIN_UID
        assert expected_removal_id == REMOVAL_ID_1
        row = active_removals.pop(target_user_id)
        restored_member = {
            "user_id": target_user_id,
            "name": row["name_snapshot"],
            "email": row["email_snapshot"],
            "display_name": row["name_snapshot"] or row["email_snapshot"] or target_user_id,
            "tier": row["previous_tier"],
            "granted_by": actor_user_id,
            "updated_at": now.isoformat(),
            "is_credential_holder": False,
        }
        active_members[target_user_id] = restored_member
        return {**row, "phase": "restored", "restored_at": now}

    monkeypatch.setattr(
        members_db,
        "list_members_with_roles",
        create_autospec(members_db.list_members_with_roles, side_effect=_list_members),
    )
    monkeypatch.setattr(
        members_db,
        "get_member_with_role",
        create_autospec(members_db.get_member_with_role, side_effect=_get_member),
    )
    monkeypatch.setattr(
        member_removals_db,
        "list_active_member_removals",
        create_autospec(member_removals_db.list_active_member_removals, side_effect=_list_removals),
    )
    monkeypatch.setattr(
        phase1_mod,
        "execute_member_removal_phase1",
        create_autospec(phase1_mod.execute_member_removal_phase1, side_effect=_fake_phase1),
    )
    monkeypatch.setattr(
        restore_mod,
        "restore_member",
        create_autospec(restore_mod.restore_member, side_effect=_fake_restore),
    )

    client = TestClient(_make_test_app())
    headers = {"Authorization": "Bearer admin-jwt"}

    # 1. Seal external member
    rm_resp = client.post(
        f"/api/v1/dalton/members/{EXTERNAL_UID}/remove",
        headers=headers,
        json={"keep_data": True},
    )
    assert rm_resp.status_code == 200
    assert rm_resp.json()["removed_member"]["mode"] == "seal_external"
    assert rm_resp.json()["removed_member"]["phase"] == "sealed"
    assert rm_resp.json()["removed_member"]["days_remaining"] is None
    worker_spy.wake.assert_called_once()

    # 2. Verify GET /members reflects sealed member in removed_members
    list_after_remove = client.get("/api/v1/dalton/members", headers=headers)
    assert list_after_remove.status_code == 200
    body_mid = list_after_remove.json()
    assert [m["user_id"] for m in body_mid["members"]] == [ADMIN_UID]
    assert len(body_mid["removed_members"]) == 1
    assert body_mid["removed_members"][0]["user_id"] == EXTERNAL_UID
    assert body_mid["removed_members"][0]["phase"] == "sealed"

    # 3. Restore sealed member with matching removal_id
    restore_resp = client.post(
        f"/api/v1/dalton/members/{EXTERNAL_UID}/restore",
        headers=headers,
        json={"removal_id": REMOVAL_ID_1},
    )
    assert restore_resp.status_code == 200
    assert restore_resp.json()["member"]["user_id"] == EXTERNAL_UID
    assert restore_resp.json()["member"]["tier"] == "external"

    # 4. Verify GET /members reflects member restored and removed_members empty
    list_after_restore = client.get("/api/v1/dalton/members", headers=headers)
    assert list_after_restore.status_code == 200
    body_end = list_after_restore.json()
    assert {m["user_id"] for m in body_end["members"]} == {ADMIN_UID, EXTERNAL_UID}
    assert body_end["removed_members"] == []


def test_trash_30d_and_undo_restore_closed_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_supabase_session(monkeypatch, caller_uid=ADMIN_UID, is_admin=True)
    worker_spy = _patch_worker_wake(monkeypatch)
    now = datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc)
    purge_after = now + timedelta(days=30)

    active_members: dict[str, dict[str, Any]] = {
        ADMIN_UID: {
            "user_id": ADMIN_UID,
            "name": "Alice Admin",
            "email": "alice@example.test",
            "display_name": "Alice Admin",
            "tier": "admin",
            "granted_by": "bootstrap",
            "updated_at": now.isoformat(),
            "is_credential_holder": True,
        },
        INTERNAL_UID: {
            "user_id": INTERNAL_UID,
            "name": "Bob Analyst",
            "email": "bob@example.test",
            "display_name": "Bob Analyst",
            "tier": "internal",
            "granted_by": ADMIN_UID,
            "updated_at": now.isoformat(),
            "is_credential_holder": False,
        },
    }
    active_removals: dict[str, dict[str, Any]] = {}

    async def _list_members(*, conn: Any = None) -> list[dict[str, Any]]:
        _ = conn
        return list(active_members.values())

    async def _get_member(uid: str, *, conn: Any = None) -> dict[str, Any] | None:
        _ = conn
        return active_members.get(uid)

    async def _list_removals(*, conn: Any = None) -> list[dict[str, Any]]:
        _ = conn
        return list(active_removals.values())

    async def _fake_phase1(
        *,
        actor_user_id: str,
        target_user_id: str,
        keep_data: bool,
        client_ip: str | None = None,
        allow_internal_transfer: bool = True,
        expected_mode: str | None = None,
    ) -> dict[str, Any]:
        _ = client_ip
        assert keep_data is False
        assert allow_internal_transfer is True
        member = active_members.pop(target_user_id)
        row = {
            "removal_id": REMOVAL_ID_2,
            "target_user_id": target_user_id,
            "actor_user_id": actor_user_id,
            "mode": "trash_30d",
            "phase": "trashed",
            "previous_tier": member["tier"],
            "email_snapshot": member["email"],
            "name_snapshot": member["name"],
            "removed_at": now,
            "purge_after": purge_after,
            "db_now": now,
        }
        active_removals[target_user_id] = row
        return row

    async def _fake_restore(
        target_user_id: str,
        actor_user_id: str,
        *,
        expected_removal_id: str | None = None,
        client_ip: str | None = None,
    ) -> dict[str, Any]:
        _ = client_ip
        assert expected_removal_id == REMOVAL_ID_2
        row = active_removals.pop(target_user_id)
        active_members[target_user_id] = {
            "user_id": target_user_id,
            "name": row["name_snapshot"],
            "email": row["email_snapshot"],
            "display_name": row["name_snapshot"] or row["email_snapshot"] or target_user_id,
            "tier": row["previous_tier"],
            "granted_by": actor_user_id,
            "updated_at": now.isoformat(),
            "is_credential_holder": False,
        }
        return {**row, "phase": "restored", "restored_at": now}

    monkeypatch.setattr(
        members_db,
        "list_members_with_roles",
        create_autospec(members_db.list_members_with_roles, side_effect=_list_members),
    )
    monkeypatch.setattr(
        members_db,
        "get_member_with_role",
        create_autospec(members_db.get_member_with_role, side_effect=_get_member),
    )
    monkeypatch.setattr(
        member_removals_db,
        "list_active_member_removals",
        create_autospec(member_removals_db.list_active_member_removals, side_effect=_list_removals),
    )
    monkeypatch.setattr(
        phase1_mod,
        "execute_member_removal_phase1",
        create_autospec(phase1_mod.execute_member_removal_phase1, side_effect=_fake_phase1),
    )
    monkeypatch.setattr(
        restore_mod,
        "restore_member",
        create_autospec(restore_mod.restore_member, side_effect=_fake_restore),
    )

    client = TestClient(_make_test_app())
    headers = {"Authorization": "Bearer admin-jwt"}

    # 1. Move internal member to 30-day trash
    rm_resp = client.post(
        f"/api/v1/dalton/members/{INTERNAL_UID}/remove",
        headers=headers,
        json={"keep_data": False},
    )
    assert rm_resp.status_code == 200
    rm_item = rm_resp.json()["removed_member"]
    assert rm_item["mode"] == "trash_30d"
    assert rm_item["phase"] == "trashed"
    assert rm_item["days_remaining"] == 30
    worker_spy.wake.assert_called_once()

    # 2. Verify GET /members lists trashed member with remaining days
    list_mid = client.get("/api/v1/dalton/members", headers=headers)
    assert list_mid.status_code == 200
    assert list_mid.json()["removed_members"][0]["days_remaining"] == 30

    # 3. Undo removal with matching removal_id
    undo_resp = client.post(
        f"/api/v1/dalton/members/{INTERNAL_UID}/restore",
        headers=headers,
        json={"removal_id": REMOVAL_ID_2},
    )
    assert undo_resp.status_code == 200
    assert undo_resp.json()["member"]["user_id"] == INTERNAL_UID
    assert undo_resp.json()["member"]["tier"] == "internal"

    # 4. Verify removed_members is empty again
    list_end = client.get("/api/v1/dalton/members", headers=headers)
    assert list_end.status_code == 200
    assert list_end.json()["removed_members"] == []


def test_restore_expired_trash_returns_409_chinese(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_supabase_session(monkeypatch, caller_uid=ADMIN_UID, is_admin=True)
    monkeypatch.setattr(
        restore_mod,
        "restore_member",
        create_autospec(
            restore_mod.restore_member,
            side_effect=restore_mod.MemberRestoreConflictError(
                "Member retention window has expired",
                reason="expired",
            ),
        ),
    )

    client = TestClient(_make_test_app())
    resp = client.post(
        f"/api/v1/dalton/members/{INTERNAL_UID}/restore",
        headers={"Authorization": "Bearer admin-jwt"},
        json={"removal_id": REMOVAL_ID_1},
    )
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "expired"
    assert "30 天" in resp.json()["detail"]["message"]


def test_restore_requires_non_empty_valid_removal_id_400_and_leaves_second_removal_untouched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing, blank, or invalid removal_id returns 400 removal_id_required and never restores the latest record."""
    _setup_supabase_session(monkeypatch, caller_uid=ADMIN_UID, is_admin=True)
    now = datetime(2026, 12, 7, 16, 0, tzinfo=timezone.utc)
    second_removal = {
        "removal_id": REMOVAL_ID_2,
        "target_user_id": INTERNAL_UID,
        "actor_user_id": ADMIN_UID,
        "mode": "trash_30d",
        "phase": "trashed",
        "previous_tier": "internal",
        "email_snapshot": "bob@example.test",
        "name_snapshot": "Bob Analyst",
        "removed_at": now,
        "purge_after": now + timedelta(days=30),
        "db_now": now,
    }
    active_removals: list[dict[str, Any]] = [second_removal]

    restore_spy = create_autospec(restore_mod.restore_member)
    monkeypatch.setattr(restore_mod, "restore_member", restore_spy)
    monkeypatch.setattr(
        members_db,
        "list_members_with_roles",
        create_autospec(members_db.list_members_with_roles, return_value=[]),
    )
    monkeypatch.setattr(
        member_removals_db,
        "list_active_member_removals",
        create_autospec(
            member_removals_db.list_active_member_removals,
            side_effect=lambda *, conn=None: list(active_removals),
        ),
    )

    client = TestClient(_make_test_app())
    headers = {"Authorization": "Bearer admin-jwt"}
    url = f"/api/v1/dalton/members/{INTERNAL_UID}/restore"

    # Missing body, empty object, null, empty string, whitespace-only, and malformed UUID -> all 400
    for payload in (
        None,
        {},
        {"removal_id": None},
        {"removal_id": ""},
        {"removal_id": "   "},
        {"removal_id": "not-a-uuid"},
    ):
        resp = client.post(url, headers=headers, json=payload)
        assert resp.status_code == 400
        assert resp.json()["detail"]["code"] == "removal_id_required"

    restore_spy.assert_not_awaited()

    # The second removal record remains completely untouched in GET /members
    list_resp = client.get("/api/v1/dalton/members", headers=headers)
    assert list_resp.status_code == 200
    removed = list_resp.json()["removed_members"]
    assert len(removed) == 1
    assert removed[0]["removal_id"] == REMOVAL_ID_2
    assert removed[0]["phase"] == "trashed"


def test_restore_matches_removal_id_in_update_and_rejects_stale_record_409(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise real restore_member + transition_member_removal_to_restored SQL predicate."""
    _setup_supabase_session(monkeypatch, caller_uid=ADMIN_UID, is_admin=True)
    tx_state = {"entered": 0, "committed": 0, "rolled_back": 0}
    conn = create_autospec(psycopg.AsyncConnection, instance=True)
    cur = create_autospec(psycopg.AsyncCursor, instance=True)
    cur.__aenter__.return_value = cur
    cur.__aexit__.return_value = False
    conn.cursor.return_value = cur

    executed: list[tuple[str, Any]] = []

    async def _execute(sql: str, params: Any = None) -> None:
        executed.append((" ".join(sql.split()), params))

    async def _fetchall() -> list[dict[str, Any]]:
        if executed and "FROM dalton_user_roles" in executed[-1][0]:
            return [{"user_id": ADMIN_UID, "tier": "admin"}]
        return []

    async def _fetchone() -> dict[str, Any] | None:
        if not executed:
            return None
        last_sql, _ = executed[-1]
        if last_sql.startswith("UPDATE dalton_member_removals"):
            # Simulate stale removal_id not matching the newer removal record in DB
            return None
        if "FROM dalton_member_removals" in last_sql and "ORDER BY removed_at DESC" in last_sql:
            return {
                "removal_id": REMOVAL_ID_2,
                "target_user_id": INTERNAL_UID,
                "phase": "trashed",
            }
        return None

    cur.execute.side_effect = _execute
    cur.fetchall.side_effect = _fetchall
    cur.fetchone.side_effect = _fetchone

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

    monkeypatch.setattr(
        restore_mod,
        "get_db_connection",
        create_autospec(db_pool_mod.get_db_connection, side_effect=_get_conn),
    )
    monkeypatch.setattr(
        restore_mod,
        "acquire_catalog_shared_lock",
        create_autospec(catalog_db.acquire_catalog_shared_lock, return_value=None),
    )
    monkeypatch.setattr(
        member_removals_db,
        "has_active_member_removal",
        create_autospec(member_removals_db.has_active_member_removal, return_value=False),
    )
    monkeypatch.setattr(
        restore_mod,
        "get_dalton_auth_mode",
        create_autospec(restore_mod.get_dalton_auth_mode, return_value="local"),
    )

    client = TestClient(_make_test_app())
    resp = client.post(
        f"/api/v1/dalton/members/{INTERNAL_UID}/restore",
        headers={"Authorization": "Bearer admin-jwt"},
        json={"removal_id": REMOVAL_ID_1},
    )
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "record_changed"
    assert tx_state["rolled_back"] == 1
    assert tx_state["committed"] == 0

    update_calls = [
        (sql, params)
        for sql, params in executed
        if sql.startswith("UPDATE dalton_member_removals")
    ]
    assert len(update_calls) == 1
    update_sql, update_params = update_calls[0]
    assert "AND removal_id = %(expected_removal_id)s::uuid" in update_sql
    assert update_params["expected_removal_id"] == REMOVAL_ID_1
    assert not any("INSERT INTO dalton_user_roles" in sql for sql, _ in executed)


def test_patch_member_tier_locks_in_order_and_blocks_removed_member_409(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PATCH /members/{id} follows catalog_shared -> account_advisory_lock -> active removal check."""
    _setup_supabase_session(monkeypatch, caller_uid=ADMIN_UID, is_admin=True)
    from src.dalton.auth.sessions import account_advisory_lock_key

    events: list[str] = []
    tx_state = {"entered": 0, "committed": 0, "rolled_back": 0}
    conn = create_autospec(psycopg.AsyncConnection, instance=True)

    async def _conn_execute(sql: str, params: Any = None) -> None:
        compact = " ".join(sql.split())
        if "pg_advisory_xact_lock" in compact:
            assert params == (account_advisory_lock_key(INTERNAL_UID),)
            events.append("account_advisory_lock")
        elif "lock_timeout" in compact:
            events.append("lock_timeout")

    conn.execute.side_effect = _conn_execute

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

    async def _fake_catalog_lock(c: Any) -> None:
        assert c is conn
        events.append("catalog_shared_lock")

    async def _fake_has_active(uid: str, *, conn: Any = None) -> bool:
        assert uid == INTERNAL_UID
        assert conn is not None
        events.append("has_active_member_removal")
        return True

    set_role_spy = create_autospec(auth_roles.set_user_role)
    audit_spy = create_autospec(auth_roles.record_role_audit)
    get_member_spy = create_autospec(members_db.get_member_with_role)

    monkeypatch.setattr(
        db_pool_mod,
        "get_db_connection",
        create_autospec(db_pool_mod.get_db_connection, side_effect=_get_conn),
    )
    monkeypatch.setattr(
        catalog_db,
        "acquire_catalog_shared_lock",
        create_autospec(catalog_db.acquire_catalog_shared_lock, side_effect=_fake_catalog_lock),
    )
    monkeypatch.setattr(
        member_removals_db,
        "has_active_member_removal",
        create_autospec(member_removals_db.has_active_member_removal, side_effect=_fake_has_active),
    )
    monkeypatch.setattr(auth_roles, "set_user_role", set_role_spy)
    monkeypatch.setattr(auth_roles, "record_role_audit", audit_spy)
    monkeypatch.setattr(members_db, "get_member_with_role", get_member_spy)

    client = TestClient(_make_test_app())
    resp = client.patch(
        f"/api/v1/dalton/members/{INTERNAL_UID}",
        headers={"Authorization": "Bearer admin-jwt"},
        json={"tier": "external"},
    )
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "member_removed"
    assert events == [
        "lock_timeout",
        "catalog_shared_lock",
        "account_advisory_lock",
        "has_active_member_removal",
    ]
    assert tx_state["rolled_back"] == 1
    assert tx_state["committed"] == 0
    get_member_spy.assert_not_awaited()
    set_role_spy.assert_not_awaited()
    audit_spy.assert_not_awaited()
