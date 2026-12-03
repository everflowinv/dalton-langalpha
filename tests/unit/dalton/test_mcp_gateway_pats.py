"""Unit & security tests for Dalton MCP gateway Personal Access Tokens (PAT)."""

from __future__ import annotations

import hashlib
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec
from uuid import UUID

import pytest
from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from src.dalton.auth.dispatch import verify_oss_local_owner
from src.dalton.capabilities import CapabilityId, has_capability
from src.dalton.mcp_gateway import oauth as mcp_oauth
from src.dalton.mcp_gateway import pats as mcp_pats
from src.dalton.mcp_gateway import server as mcp_server_mod
from src.observability.private_query import AccessLogQueryFilter, drop_span_query
from src.server.app import skills as skills_app
from src.server.auth import oauth_resource
from src.server.dependencies.principal import Principal, require_scopes
from src.server.services import membership as server_membership
from src.server.utils import api as server_api
from src.server.utils.api import get_current_user_id

REPO_ROOT = Path(__file__).resolve().parents[3]
PUBLIC_ORIGIN = "https://dalton.example.com"

# Unpatched originals so create_autospec never specs an already-patched mock.
_REAL_DB_INSERT_PAT = mcp_pats._db_insert_pat
_REAL_DB_LIST_PATS = mcp_pats._db_list_pats_for_user
_REAL_DB_GET_PAT_BY_HASH = mcp_pats._db_get_pat_by_hash
_REAL_DB_REVOKE_PAT = mcp_pats._db_revoke_pat
_REAL_DB_TOUCH_PAT = mcp_pats._db_touch_pat_last_used
_REAL_UTC_NOW = mcp_pats._utc_now
_REAL_CHECK_MEMBER_STATUS_LIVE = mcp_oauth.check_team_member_status_live
_REAL_IS_OSS_MODE = mcp_oauth.is_dalton_single_user_oss_mode
_REAL_PAT_GET_USER_TIER = mcp_pats.get_user_tier
_REAL_SERVER_GET_USER_TIER = mcp_server_mod.get_user_tier
_REAL_TEAMS_DOOR_OPEN = server_membership.teams_door_open
_REAL_READ_MEMBERSHIP = server_membership.read_membership


class _Clock:
    def __init__(self, initial: datetime | None = None) -> None:
        self.now = initial or datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc)

    def utc_now(self) -> datetime:
        return self.now

    def advance(self, **kwargs: Any) -> datetime:
        self.now = self.now + timedelta(**kwargs)
        return self.now


class _InMemoryPatDB:
    """In-memory backing store matching ``dalton_mcp_pats`` schema."""

    def __init__(self, clock: _Clock) -> None:
        self.clock = clock
        self.rows: dict[str, dict[str, Any]] = {}
        self.touch_calls: list[tuple[str, datetime]] = []

    async def insert_pat(
        self,
        *,
        pat_id: str,
        user_id: str,
        name: str,
        token_hash: str,
        token_prefix: str,
        scopes: list[str],
        expires_at: datetime | None,
    ) -> dict[str, Any]:
        row = {
            "id": pat_id,
            "user_id": user_id,
            "name": name,
            "token_hash": token_hash,
            "token_prefix": token_prefix,
            "scopes": list(scopes),
            "created_at": self.clock.utc_now(),
            "last_used_at": None,
            "expires_at": expires_at,
            "revoked_at": None,
        }
        self.rows[pat_id] = row
        return dict(row)

    async def list_pats_for_user(self, user_id: str) -> list[dict[str, Any]]:
        out = [
            dict(r)
            for r in self.rows.values()
            if r["user_id"] == user_id and r["revoked_at"] is None
        ]
        out.sort(key=lambda r: r["created_at"], reverse=True)
        return out

    async def get_pat_by_hash(self, token_hash: str) -> dict[str, Any] | None:
        for r in self.rows.values():
            if r["token_hash"] == token_hash:
                return dict(r)
        return None

    async def revoke_pat(self, pat_id: str, *, expected_user_id: str) -> bool:
        try:
            UUID(str(pat_id))
        except ValueError:
            return False
        row = self.rows.get(pat_id)
        if row is None or row["user_id"] != expected_user_id or row["revoked_at"] is not None:
            return False
        row["revoked_at"] = self.clock.utc_now()
        return True

    async def touch_pat_last_used(
        self,
        pat_id: str,
        *,
        now: datetime,
        min_interval_seconds: int = mcp_pats.MCP_PAT_LAST_USED_THROTTLE_SECONDS,
    ) -> bool:
        self.touch_calls.append((pat_id, now))
        row = self.rows.get(pat_id)
        if row is None or row["revoked_at"] is not None:
            return False
        prev = row["last_used_at"]
        if prev is not None and (now - prev).total_seconds() < min_interval_seconds:
            return False
        row["last_used_at"] = now
        return True


def _wire_pat_test_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    initial_user_id: str = "ext-user-001",
    user_tiers: dict[str, str] | None = None,
    with_rest_routes: bool = False,
) -> tuple[TestClient, _InMemoryPatDB, _Clock, dict[str, str]]:
    monkeypatch.setenv("DALTON_CAP_MCP_GATEWAY", "true")
    monkeypatch.setenv("DALTON_PUBLIC_URL", PUBLIC_ORIGIN)
    monkeypatch.setattr(oauth_resource, "PLATFORM_SERVICE_URL", "")
    monkeypatch.setattr(oauth_resource, "OAUTH_RESOURCE_ISSUER", "")
    monkeypatch.setattr(oauth_resource, "OAUTH_RESOURCE_JWKS_URL", "")
    monkeypatch.setattr(oauth_resource, "OAUTH_RESOURCE_AUDIENCES", ())

    clock = _Clock()
    db = _InMemoryPatDB(clock)
    tiers = dict(user_tiers or {initial_user_id: "external"})
    session_state = {"user_id": initial_user_id}

    monkeypatch.setattr(
        mcp_pats,
        "_utc_now",
        create_autospec(_REAL_UTC_NOW, side_effect=clock.utc_now),
    )
    monkeypatch.setattr(
        mcp_pats,
        "_db_insert_pat",
        create_autospec(_REAL_DB_INSERT_PAT, side_effect=db.insert_pat),
    )
    monkeypatch.setattr(
        mcp_pats,
        "_db_list_pats_for_user",
        create_autospec(_REAL_DB_LIST_PATS, side_effect=db.list_pats_for_user),
    )
    monkeypatch.setattr(
        mcp_pats,
        "_db_get_pat_by_hash",
        create_autospec(_REAL_DB_GET_PAT_BY_HASH, side_effect=db.get_pat_by_hash),
    )
    monkeypatch.setattr(
        mcp_pats,
        "_db_revoke_pat",
        create_autospec(_REAL_DB_REVOKE_PAT, side_effect=db.revoke_pat),
    )
    monkeypatch.setattr(
        mcp_pats,
        "_db_touch_pat_last_used",
        create_autospec(_REAL_DB_TOUCH_PAT, side_effect=db.touch_pat_last_used),
    )

    monkeypatch.setattr(
        mcp_oauth,
        "is_dalton_single_user_oss_mode",
        create_autospec(_REAL_IS_OSS_MODE, return_value=False),
    )
    monkeypatch.setattr(
        mcp_oauth,
        "check_team_member_status_live",
        create_autospec(_REAL_CHECK_MEMBER_STATUS_LIVE, return_value="active"),
    )

    async def _tier_lookup(uid: str | None, *, conn: Any = None) -> str:
        return tiers.get(str(uid or ""), "external")

    monkeypatch.setattr(
        mcp_pats,
        "get_user_tier",
        create_autospec(_REAL_PAT_GET_USER_TIER, side_effect=_tier_lookup),
    )
    monkeypatch.setattr(
        mcp_server_mod,
        "get_user_tier",
        create_autospec(_REAL_SERVER_GET_USER_TIER, side_effect=_tier_lookup),
    )

    app = FastAPI()
    mcp_server_mod.mount_mcp_gateway(app, server=mcp_server_mod.create_mcp_server())

    if with_rest_routes:
        @app.get("/api/v1/workspaces")
        async def _rest_read(p: Principal = Depends(require_scopes("agent:read"))):
            return {"user_id": p.user_id, "action": "read"}

        @app.post("/api/v1/workspaces")
        async def _rest_write(p: Principal = Depends(require_scopes("workspace:write"))):
            return {"user_id": p.user_id, "action": "write"}

        @app.delete("/api/v1/workspaces/{ws_id}")
        async def _rest_delete(ws_id: str, p: Principal = Depends(require_scopes("workspace:write"))):
            return {"user_id": p.user_id, "action": "delete", "ws_id": ws_id}

    async def _active_session_user_id(*_args: Any, **_kwargs: Any) -> str:
        return session_state["user_id"]

    app.dependency_overrides[get_current_user_id] = create_autospec(
        get_current_user_id, side_effect=_active_session_user_id
    )
    return TestClient(app), db, clock, session_state


def _mcp_post(
    client: TestClient,
    payload: dict[str, Any],
    *,
    access_token: str,
) -> Any:
    return client.post(
        "/mcp",
        json=payload,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        },
    )


def _create_pat(
    client: TestClient,
    *,
    name: str = "Claude Code",
    scopes: list[str] | None = None,
    expires_in_days: int | None = 30,
) -> dict[str, Any]:
    resp = client.post(
        "/api/v1/oauth/mcp/pats",
        json={
            "name": name,
            "scopes": scopes if scopes is not None else ["agent:read", "data:read"],
            "expires_in_days": expires_in_days,
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


class TestMigrationD071:
    def test_d071_migration_single_head_and_schema(self) -> None:
        cfg = AlembicConfig(str(REPO_ROOT / "src" / "dalton" / "alembic.ini"))
        cfg.set_main_option("script_location", str(REPO_ROOT / "src" / "dalton" / "migrations"))
        script_dir = ScriptDirectory.from_config(cfg)

        heads = script_dir.get_heads()
        assert heads == ["d071"], f"Expected single head ['d071'], got {heads}"
        rev = script_dir.get_revision("d071")
        assert rev is not None and rev.down_revision == "d070"

        mig_path = (
            REPO_ROOT
            / "src"
            / "dalton"
            / "migrations"
            / "versions"
            / "d071_add_dalton_mcp_pats.py"
        )
        src_text = mig_path.read_text(encoding="utf-8")
        assert "CREATE TABLE IF NOT EXISTS dalton_mcp_pats" in src_text
        for col in (
            "id ",
            "user_id ",
            "name ",
            "token_hash ",
            "token_prefix ",
            "scopes ",
            "created_at ",
            "last_used_at ",
            "expires_at ",
            "revoked_at ",
        ):
            assert col in src_text, f"Missing column {col.strip()} in d071 migration"
        assert "DROP TABLE IF EXISTS dalton_mcp_pats" in src_text


class TestPatLifecycleAndStorage:
    def test_create_shows_plaintext_once_and_stores_sha256_hash_only(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client, db, _, _ = _wire_pat_test_env(monkeypatch)
        created = _create_pat(
            client,
            name="Cursor Laptop",
            scopes=["agent:read", "data:read"],
            expires_in_days=90,
        )

        raw_token = created["token"]
        assert re.fullmatch(r"dmcp_[A-Za-z0-9_-]{43}", raw_token)
        assert created["token_prefix"] == raw_token[:8]
        assert created["name"] == "Cursor Laptop"
        assert created["scopes"] == ["agent:read", "data:read"]
        assert created["expires_at"] is not None
        assert "token_hash" not in created

        # Database holds ONLY the SHA-256 hash, never the plaintext token.
        stored = db.rows[created["id"]]
        expected_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        assert stored["token_hash"] == expected_hash
        assert raw_token not in str(stored.values())

        # Listing never exposes plaintext token or token_hash.
        listed = client.get("/api/v1/oauth/mcp/pats")
        assert listed.status_code == 200
        pats = listed.json()["pats"]
        assert len(pats) == 1
        assert pats[0]["id"] == created["id"]
        assert pats[0]["token_prefix"] == raw_token[:8]
        assert "token" not in pats[0]
        assert "token_hash" not in pats[0]

    def test_create_supports_30d_90d_and_no_expiry_and_validates_inputs(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client, _, clock, _ = _wire_pat_test_env(monkeypatch)
        p30 = _create_pat(client, name="30d", expires_in_days=30)
        p90 = _create_pat(client, name="90d", expires_in_days=90)
        p_never = _create_pat(client, name="never", expires_in_days=None)

        assert datetime.fromisoformat(p30["expires_at"]) == clock.utc_now() + timedelta(days=30)
        assert datetime.fromisoformat(p90["expires_at"]) == clock.utc_now() + timedelta(days=90)
        assert p_never["expires_at"] is None

        # Unsupported expiry days rejected.
        bad_exp = client.post(
            "/api/v1/oauth/mcp/pats",
            json={"name": "BadExp", "scopes": ["agent:read"], "expires_in_days": 7},
        )
        assert bad_exp.status_code == 422

        # Unknown / offline_access scope rejected.
        bad_scope = client.post(
            "/api/v1/oauth/mcp/pats",
            json={"name": "BadScope", "scopes": ["offline_access"], "expires_in_days": None},
        )
        assert bad_scope.status_code == 400

        # Blank name rejected.
        bad_name = client.post(
            "/api/v1/oauth/mcp/pats",
            json={"name": "   ", "scopes": ["agent:read"], "expires_in_days": None},
        )
        assert bad_name.status_code == 400

    def test_external_user_can_create_and_authenticate_with_pat(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client, _, _, _ = _wire_pat_test_env(
            monkeypatch,
            initial_user_id="ext-user-007",
            user_tiers={"ext-user-007": "external"},
        )
        created = _create_pat(client, name="External SDK", scopes=["agent:read"])

        resp = _mcp_post(
            client,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "get_account_context", "arguments": {}},
            },
            access_token=created["token"],
        )
        assert resp.status_code == 200
        body = resp.json()
        structured = body["result"]["structuredContent"]
        assert structured["user_id"] == "ext-user-007"
        assert structured["tier"] == "external"
        assert structured["auth"] == "pat"
        assert structured["client_id"] is None
        assert structured["scopes"] == ["agent:read"]

    def test_capability_disabled_returns_404(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client, _, _, _ = _wire_pat_test_env(monkeypatch)
        monkeypatch.setenv("DALTON_CAP_MCP_GATEWAY", "false")
        assert has_capability(CapabilityId.MCP_GATEWAY) is False

        assert client.get("/api/v1/oauth/mcp/pats").status_code == 404
        assert (
            client.post(
                "/api/v1/oauth/mcp/pats",
                json={"name": "Off", "scopes": ["agent:read"]},
            ).status_code
            == 404
        )
        assert client.delete("/api/v1/oauth/mcp/pats/00000000-0000-0000-0000-000000000001").status_code == 404


class TestPatVerificationAndSecurity:
    def test_revoked_pat_invalidates_immediately(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client, _, _, _ = _wire_pat_test_env(monkeypatch)
        created = _create_pat(client, name="Revoke Me", scopes=["agent:read"])
        token = created["token"]

        ok = _mcp_post(
            client,
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            access_token=token,
        )
        assert ok.status_code == 200

        del_resp = client.delete(f"/api/v1/oauth/mcp/pats/{created['id']}")
        assert del_resp.status_code == 200
        assert del_resp.json() == {"revoked": True, "id": created["id"]}

        # Immediate 401 on /mcp right after revocation.
        after = _mcp_post(
            client,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            access_token=token,
        )
        assert after.status_code == 401
        assert "invalid_token" in after.headers.get("www-authenticate", "")

        # No longer listed.
        assert client.get("/api/v1/oauth/mcp/pats").json()["pats"] == []

    def test_expired_pat_is_rejected_while_no_expiry_stays_valid(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client, _, clock, _ = _wire_pat_test_env(monkeypatch)
        expiring = _create_pat(client, name="30d Token", scopes=["agent:read"], expires_in_days=30)
        endless = _create_pat(client, name="No Expiry", scopes=["agent:read"], expires_in_days=None)

        # Valid before expiration.
        assert (
            _mcp_post(
                client,
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                access_token=expiring["token"],
            ).status_code
            == 200
        )

        # Advance 30 days + 1 second -> expiring PAT rejected, endless PAT still valid.
        clock.advance(days=30, seconds=1)
        assert (
            _mcp_post(
                client,
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                access_token=expiring["token"],
            ).status_code
            == 401
        )
        assert (
            _mcp_post(
                client,
                {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
                access_token=endless["token"],
            ).status_code
            == 200
        )

    def test_deactivated_member_invalidates_pat_and_lookup_error_returns_503(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client, _, _, _ = _wire_pat_test_env(monkeypatch)
        created = _create_pat(client, name="Member Token", scopes=["agent:read"])
        token = created["token"]

        assert (
            _mcp_post(
                client,
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                access_token=token,
            ).status_code
            == 200
        )

        # Member removed -> immediate 401.
        monkeypatch.setattr(
            mcp_oauth,
            "check_team_member_status_live",
            create_autospec(_REAL_CHECK_MEMBER_STATUS_LIVE, return_value="removed"),
        )
        assert (
            _mcp_post(
                client,
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                access_token=token,
            ).status_code
            == 401
        )

        # Transient lookup error -> fail closed 503 with Retry-After.
        monkeypatch.setattr(
            mcp_oauth,
            "check_team_member_status_live",
            create_autospec(_REAL_CHECK_MEMBER_STATUS_LIVE, return_value="lookup_error"),
        )
        err503 = _mcp_post(
            client,
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
            access_token=token,
        )
        assert err503.status_code == 503
        assert err503.headers.get("retry-after")

    def test_scope_subset_is_enforced_on_mcp_tools(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client, _, _, _ = _wire_pat_test_env(monkeypatch)
        data_only = _create_pat(client, name="Data Only", scopes=["data:read"])
        agent_read = _create_pat(client, name="Agent Read", scopes=["agent:read"])

        # get_account_context requires agent:read -> data:read-only PAT is denied.
        denied = _mcp_post(
            client,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "get_account_context", "arguments": {}},
            },
            access_token=data_only["token"],
        )
        assert denied.status_code == 200
        denied_result = denied.json()["result"]
        assert denied_result.get("isError") is True
        assert "agent:read" in str(denied_result)

        # PAT with agent:read succeeds and carries exact scope subset.
        allowed = _mcp_post(
            client,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "get_account_context", "arguments": {}},
            },
            access_token=agent_read["token"],
        )
        assert allowed.status_code == 200
        allowed_result = allowed.json()["result"]
        assert allowed_result.get("isError") is not True
        assert allowed_result["structuredContent"]["scopes"] == ["agent:read"]
        assert allowed_result["structuredContent"]["auth"] == "pat"

    def test_last_used_at_is_throttled_to_at_most_once_per_minute(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client, db, clock, _ = _wire_pat_test_env(monkeypatch)
        created = _create_pat(client, name="Throttle Check", scopes=["agent:read"])
        token = created["token"]
        pat_id = created["id"]

        # First call -> records last_used_at.
        assert (
            _mcp_post(
                client,
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                access_token=token,
            ).status_code
            == 200
        )
        t0 = clock.utc_now()
        assert db.rows[pat_id]["last_used_at"] == t0
        assert len(db.touch_calls) == 1

        # Second call 30 seconds later -> throttled (no DB touch).
        clock.advance(seconds=30)
        assert (
            _mcp_post(
                client,
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                access_token=token,
            ).status_code
            == 200
        )
        assert db.rows[pat_id]["last_used_at"] == t0
        assert len(db.touch_calls) == 1

        # Third call at 60 seconds -> updates last_used_at.
        clock.advance(seconds=30)
        t60 = clock.utc_now()
        assert (
            _mcp_post(
                client,
                {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
                access_token=token,
            ).status_code
            == 200
        )
        assert db.rows[pat_id]["last_used_at"] == t60
        assert len(db.touch_calls) == 2

    def test_rest_rejects_pat_even_when_gateway_disabled(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client, _, _, _ = _wire_pat_test_env(monkeypatch, with_rest_routes=True)
        created = _create_pat(
            client,
            name="MCP Only",
            scopes=["agent:read", "data:read", "agent:run", "workspace:write"],
        )
        token = created["token"]

        # Works on /mcp.
        assert (
            _mcp_post(
                client,
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                access_token=token,
            ).status_code
            == 200
        )

        # Refused (401) on REST routes (read, write, delete) via get_principal / oauth_resource.
        headers = {"Authorization": f"Bearer {token}"}
        assert client.get("/api/v1/workspaces", headers=headers).status_code == 401
        assert client.post("/api/v1/workspaces", headers=headers).status_code == 401
        assert client.delete("/api/v1/workspaces/ws-1", headers=headers).status_code == 401

        # Refused (401) on PAT management endpoints themselves.
        assert client.get("/api/v1/oauth/mcp/pats", headers=headers).status_code == 401
        assert (
            client.post(
                "/api/v1/oauth/mcp/pats",
                headers=headers,
                json={"name": "Self", "scopes": ["agent:read"]},
            ).status_code
            == 401
        )
        assert (
            client.delete(f"/api/v1/oauth/mcp/pats/{created['id']}", headers=headers).status_code
            == 401
        )

        # Refused (401) even when MCP_GATEWAY capability is disabled and DALTON_PUBLIC_URL unset.
        monkeypatch.setenv("DALTON_CAP_MCP_GATEWAY", "false")
        monkeypatch.delenv("DALTON_PUBLIC_URL", raising=False)
        assert client.get("/api/v1/workspaces", headers=headers).status_code == 401
        assert client.post("/api/v1/workspaces", headers=headers).status_code == 401

        # Refused (401) on single-user OSS local owner guard as well.
        with pytest.raises(Exception) as exc_info:
            verify_oss_local_owner(
                {
                    "client": ("127.0.0.1", 50000),
                    "headers": [(b"authorization", f"Bearer {token}".encode("latin-1"))],
                }
            )
        assert getattr(exc_info.value, "status_code", None) == 401

    def test_users_can_only_list_and_revoke_their_own_pats(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client, _, _, session_state = _wire_pat_test_env(
            monkeypatch,
            initial_user_id="user-alice",
            user_tiers={"user-alice": "internal", "user-bob": "external"},
        )

        # Alice creates a PAT.
        session_state["user_id"] = "user-alice"
        alice_pat = _create_pat(client, name="Alice CLI", scopes=["agent:read"])

        # Bob creates a PAT.
        session_state["user_id"] = "user-bob"
        bob_pat = _create_pat(client, name="Bob CLI", scopes=["agent:read"])

        # Bob sees ONLY Bob's PAT.
        bob_list = client.get("/api/v1/oauth/mcp/pats").json()["pats"]
        assert [p["id"] for p in bob_list] == [bob_pat["id"]]

        # Bob cannot revoke Alice's PAT (404), and Alice's PAT remains valid on /mcp.
        assert client.delete(f"/api/v1/oauth/mcp/pats/{alice_pat['id']}").status_code == 404
        assert (
            _mcp_post(
                client,
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                access_token=alice_pat["token"],
            ).status_code
            == 200
        )

        # Alice sees ONLY Alice's PAT and cannot revoke Bob's PAT.
        session_state["user_id"] = "user-alice"
        alice_list = client.get("/api/v1/oauth/mcp/pats").json()["pats"]
        assert [p["id"] for p in alice_list] == [alice_pat["id"]]
        assert client.delete(f"/api/v1/oauth/mcp/pats/{bob_pat['id']}").status_code == 404

        # Bob's PAT remains valid on /mcp.
        assert (
            _mcp_post(
                client,
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                access_token=bob_pat["token"],
            ).status_code
            == 200
        )

    def test_unknown_pat_returns_401_and_company_tier_returns_403(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client, _, _, _ = _wire_pat_test_env(
            monkeypatch,
            initial_user_id="user-company-check",
            user_tiers={"user-company-check": "internal"},
        )
        created = _create_pat(client, name="Tier Check", scopes=["agent:read"])

        # Unknown dmcp_ token -> 401.
        assert (
            _mcp_post(
                client,
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                access_token="dmcp_nonexistent_token_value_1234567890",
            ).status_code
            == 401
        )

        # If get_user_tier resolves to disallowed "company" tier -> 403.
        monkeypatch.setattr(
            mcp_pats,
            "get_user_tier",
            create_autospec(_REAL_PAT_GET_USER_TIER, return_value="company"),
        )
        assert (
            _mcp_post(
                client,
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                access_token=created["token"],
            ).status_code
            == 403
        )

    def test_suspended_account_still_in_member_roster_rejects_preexisting_pat(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client, db, clock, _ = _wire_pat_test_env(
            monkeypatch,
            initial_user_id="member-suspended-01",
            user_tiers={"member-suspended-01": "internal"},
        )
        created = _create_pat(client, name="Pre-Suspension PAT", scopes=["agent:read"])
        token = created["token"]
        pat_id = created["id"]

        # Valid before account suspension.
        ok = _mcp_post(
            client,
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            access_token=token,
        )
        assert ok.status_code == 200
        first_used = db.rows[pat_id]["last_used_at"]
        assert first_used == clock.utc_now()

        # Account stays in the active member roster, but org standing is now suspended.
        monkeypatch.setattr(
            mcp_oauth,
            "check_team_member_status_live",
            create_autospec(_REAL_CHECK_MEMBER_STATUS_LIVE, return_value="active"),
        )
        monkeypatch.setattr(
            server_membership,
            "teams_door_open",
            create_autospec(_REAL_TEAMS_DOOR_OPEN, return_value=True),
        )
        monkeypatch.setattr(
            server_membership,
            "read_membership",
            create_autospec(
                _REAL_READ_MEMBERSHIP,
                return_value={
                    "org": {"id": "org-1", "name": "Acme", "suspended": True},
                    "features": {"teams": True},
                },
            ),
        )

        clock.advance(minutes=5)
        denied = _mcp_post(
            client,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            access_token=token,
        )
        assert denied.status_code == 403
        assert denied.json()["error"] == "access_denied"
        # Suspended request must be refused before updating last_used_at.
        assert db.rows[pat_id]["last_used_at"] == first_used

    def test_mcp_query_strings_redacted_in_caddyfiles_access_logs_and_traces(self) -> None:
        # 1) Both Caddyfiles redact /mcp query strings in every request>uri and Referer filter block.
        for rel in ("deploy/dalton/Caddyfile", "deploy/standalone/Caddyfile"):
            text = (REPO_ROOT / rel).read_text(encoding="utf-8")
            uri_patterns = re.findall(
                r"request>uri regexp `([^`]+)` `\$\{1\}\$\{2\}REDACTED`", text
            )
            ref_patterns = re.findall(
                r"request>headers>Referer regexp `([^`]+)` `\$\{1\}\$\{2\}REDACTED`", text
            )
            expected_blocks = 2 if "standalone" in rel else 1
            assert len(uri_patterns) == expected_blocks, rel
            assert len(ref_patterns) == expected_blocks, rel

            for uri_pat, ref_pat in zip(uri_patterns, ref_patterns, strict=True):
                uri_re = re.compile(uri_pat)
                ref_re = re.compile(ref_pat)
                # Plain /mcp without query stays readable.
                assert uri_re.sub(lambda m: f"{m.group(1) or ''}{m.group(2) or ''}REDACTED", "/mcp") == "/mcp"
                for raw_uri, secret in (
                    ("/mcp?token=dmcp_secretToken001", "dmcp_secretToken001"),
                    ("/mcp?access_token=dmcp_secretToken002", "dmcp_secretToken002"),
                    ("/mcp/?api_key=dmcp_secretToken003&x=1", "dmcp_secretToken003"),
                    ("//MCP?pat=dmcp_secretToken004", "dmcp_secretToken004"),
                ):
                    red = uri_re.sub(
                        lambda m: f"{m.group(1) or ''}{m.group(2) or ''}REDACTED", raw_uri
                    )
                    assert secret not in red, f"{rel} leaked {secret} in {red}"
                    red_ref = ref_re.sub(
                        lambda m: f"{m.group(1) or ''}{m.group(2) or ''}REDACTED",
                        f"https://dalton.example.com{raw_uri}",
                    )
                    assert secret not in red_ref, f"{rel} Referer leaked {secret} in {red_ref}"

        # 2) Uvicorn AccessLogQueryFilter strips query string on /mcp and /mcp/.
        flt = AccessLogQueryFilter()
        for raw_target, expected_path, secret in (
            ("/mcp?access_token=dmcp_secretLog001", "/mcp", "dmcp_secretLog001"),
            ("/mcp/?api_key=dmcp_secretLog002&foo=bar", "/mcp/", "dmcp_secretLog002"),
            ("//MCP?pat=dmcp_secretLog003", "//MCP", "dmcp_secretLog003"),
        ):
            rec = logging.LogRecord(
                name="uvicorn.access",
                level=logging.INFO,
                pathname="",
                lineno=0,
                msg='%s - "%s %s HTTP/%s" %d',
                args=("127.0.0.1", "POST", raw_target, "1.1", 200),
                exc_info=None,
            )
            flt.filter(rec)
            assert secret not in str(rec.args)
            assert rec.args[2] == expected_path

        # 3) OpenTelemetry span hook drops /mcp query string attributes.
        class _FakeSpan:
            def __init__(self, attrs: dict[str, str]) -> None:
                self.attributes = dict(attrs)

            def is_recording(self) -> bool:
                return True

            def set_attribute(self, key: str, value: Any) -> None:
                self.attributes[key] = value

        span = _FakeSpan(
            {
                "http.url": "https://dalton.example.com/mcp?api_key=dmcp_spanSecret1",
                "url.full": "https://dalton.example.com/mcp?api_key=dmcp_spanSecret1",
                "http.target": "/mcp?api_key=dmcp_spanSecret1",
                "url.path": "/mcp",
                "url.query": "api_key=dmcp_spanSecret1",
            }
        )
        drop_span_query(span, {"path": "/mcp", "query_string": b"api_key=dmcp_spanSecret1"})
        assert "dmcp_spanSecret1" not in str(span.attributes)
        assert span.attributes["http.target"] == "/mcp"
        assert span.attributes["http.url"] == "https://dalton.example.com/mcp"
        assert span.attributes["url.full"] == "https://dalton.example.com/mcp"
        assert span.attributes["url.query"] == ""

    def test_single_user_oss_skills_list_rejects_dmcp_bearer_before_local_owner(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from src.dalton import auth as dalton_auth
        from src.dalton import settings as dalton_settings

        monkeypatch.setattr(server_api, "HOST_MODE", "oss")
        monkeypatch.setattr(dalton_auth, "is_dalton_supabase_auth_enabled", lambda: False)
        monkeypatch.setattr(dalton_settings, "get_dalton_auth_mode", lambda: "oss")
        monkeypatch.delenv("LANGALPHA_OWNER_SECRET", raising=False)
        monkeypatch.delenv("LANGALPHA_DESKTOP_APP", raising=False)

        app = FastAPI()
        app.include_router(skills_app.router)
        client = TestClient(app)

        resp = client.get(
            "/api/v1/skills",
            headers={"Authorization": "Bearer dmcp_local_owner_bypass_probe_1234567890"},
        )
        assert resp.status_code == 401
        assert "invalid_token" in resp.headers.get("www-authenticate", "")
