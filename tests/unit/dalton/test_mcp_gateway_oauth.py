"""Unit & security regression tests for Dalton MCP gateway Step 1 (Round 1 + Round 2)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import jwt
import psycopg
import pytest
import redis.asyncio as aioredis
from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from src.dalton import settings as dalton_settings
from src.dalton.capabilities import CapabilityId, effective_capabilities, has_capability
from src.dalton.mcp_gateway import oauth as mcp_oauth
from src.dalton.mcp_gateway import server as mcp_server_mod
from src.dalton.profile import DeploymentProfile
from src.observability.private_query import AccessLogQueryFilter, drop_span_query
from src.server.auth import oauth_resource
from src.server.dependencies.principal import Principal, require_scopes
from src.utils import egress_guard
from src.server.utils.api import get_current_user_id
from src.utils.cache.redis_cache import RedisCacheClient

REPO_ROOT = Path(__file__).resolve().parents[3]
PUBLIC_ORIGIN = "https://dalton.example.com"
MCP_RESOURCE_URL = f"{PUBLIC_ORIGIN}/mcp"
CLAUDE_REDIRECT = "https://claude.ai/api/mcp/auth_callback"
GENERIC_CLIENT_REDIRECT = "https://client.example.org/oauth/callback"

# Unpatched originals so create_autospec never specs an already-patched mock.
_REAL_CONSENT_DECISION = oauth_resource._consent_decision
_REAL_CHECK_MEMBER_STATUS_LIVE = mcp_oauth.check_team_member_status_live
_REAL_DB_GET_GRANT = mcp_oauth._db_get_grant
_REAL_DB_UPSERT_ACTIVE_GRANT = mcp_oauth._db_upsert_active_grant
_REAL_REVOKE_MCP_GRANT = mcp_oauth.revoke_mcp_grant
_REAL_DB_REVOKE_AUTHORIZATION_REFRESH_TOKENS = (
    mcp_oauth._db_revoke_authorization_refresh_tokens
)
_REAL_DB_CREATE_REFRESH_TOKEN = mcp_oauth._db_create_refresh_token
_REAL_DB_ROTATE_REFRESH_TOKEN = mcp_oauth._db_rotate_refresh_token
_REAL_GET_DB_CONNECTION = mcp_oauth.get_db_connection
_REAL_REDIS_GET_JSON = mcp_oauth._redis_get_json
_REAL_FETCH_CIMD_METADATA = mcp_oauth.fetch_cimd_metadata
_REAL_EXTRACT_CLIENT_IP = mcp_oauth.extract_client_ip
_REAL_HTTPX_ASYNC_CLIENT = httpx.AsyncClient


# ---------------------------------------------------------------------------
# Ephemeral test keys & in-memory Redis / DB state harness (with create_autospec)
# ---------------------------------------------------------------------------


def _generate_rsa_keypair_pems() -> tuple[str, str]:
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    pub_pem = priv.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("utf-8")
    return priv_pem, pub_pem


class _FakeRedisStore:
    """Deterministic in-memory Redis backing store attached to create_autospec(RedisCacheClient)."""

    def __init__(self) -> None:
        self.data: dict[str, tuple[bytes, float | None]] = {}
        self.fail_writes: bool = False
        self.fail_deletes: bool = False
        self.fail_eval: bool = False

    def _purge_if_expired(self, key: str) -> None:
        entry = self.data.get(key)
        if entry is not None and entry[1] is not None and time.monotonic() >= entry[1]:
            self.data.pop(key, None)

    async def get(self, key: str) -> bytes | None:
        self._purge_if_expired(key)
        entry = self.data.get(key)
        return entry[0] if entry is not None else None

    async def setex(self, key: str, ttl: int, value: str | bytes) -> bool:
        if self.fail_writes:
            raise RuntimeError("redis write failure")
        raw = value.encode("utf-8") if isinstance(value, str) else value
        self.data[key] = (raw, time.monotonic() + ttl)
        return True

    async def getdel(self, key: str) -> bytes | None:
        self._purge_if_expired(key)
        entry = self.data.pop(key, None)
        return entry[0] if entry is not None else None

    async def delete(self, *keys: str) -> int:
        if self.fail_deletes:
            raise RuntimeError("redis delete failure")
        removed = 0
        for key in keys:
            if key in self.data:
                del self.data[key]
                removed += 1
        return removed

    async def incr(self, key: str) -> int:
        self._purge_if_expired(key)
        entry = self.data.get(key)
        current = int(entry[0].decode("utf-8")) if entry is not None else 0
        nxt = current + 1
        exp = entry[1] if entry is not None else None
        self.data[key] = (str(nxt).encode("utf-8"), exp)
        return nxt

    async def expire(self, key: str, ttl: int) -> bool:
        self._purge_if_expired(key)
        entry = self.data.get(key)
        if entry is None:
            return False
        self.data[key] = (entry[0], time.monotonic() + ttl)
        return True

    async def eval(self, script: str, numkeys: int, *args: Any) -> Any:
        if self.fail_eval:
            raise RuntimeError("redis lua eval failure")
        # 1. _CONSUME_CODE_AND_MARK_LUA (tri-state: consumed | already_used | missing)
        if numkeys == 2 and "already_used" in script:
            code_key, used_key, ttl_raw, marker = args[0], args[1], args[2], args[3]
            val = await self.getdel(code_key)
            if val is not None:
                await self.setex(used_key, int(ttl_raw), marker)
                return [b"consumed", val]
            used = await self.get(used_key)
            if used is not None:
                return [b"already_used", used]
            return [b"missing", b""]
        # 2. _INVALIDATE_GRANT_CACHE_LUA (atomic version watermark + optional tombstone + delete cache)
        if numkeys == 3 and "write_tomb" in script:
            if self.fail_deletes or self.fail_writes:
                raise RuntimeError("redis invalidation failure")
            cache_key, ver_key, tomb_key = args[0], args[1], args[2]
            new_ver = int(args[3])
            ver_ttl = int(args[4])
            write_tomb = str(args[5]) == "1"
            tomb_ttl = int(args[6])
            cur_raw = await self.get(ver_key)
            cur_ver = int(cur_raw.decode("utf-8")) if cur_raw is not None else 0
            if new_ver > cur_ver:
                await self.setex(ver_key, ver_ttl, str(new_ver))
            elif cur_ver > 0:
                await self.expire(ver_key, ver_ttl)
            if write_tomb:
                await self.setex(tomb_key, tomb_ttl, "1")
            await self.delete(cache_key)
            return 1
        # 3. _BACKFILL_GRANT_CACHE_LUA (atomic check tombstone + version watermark before writing cache)
        if numkeys == 3 and "obs_ver" in script:
            cache_key, ver_key, tomb_key = args[0], args[1], args[2]
            obs_ver = int(args[3])
            cache_ttl = int(args[4])
            payload = args[5]
            if (await self.get(tomb_key)) is not None:
                return b"revoked"
            min_raw = await self.get(ver_key)
            min_ver = int(min_raw.decode("utf-8")) if min_raw is not None else 0
            if obs_ver < min_ver:
                return b"stale"
            await self.setex(cache_key, cache_ttl, payload)
            return b"ok"
        if numkeys == 1 and "DEL" in script:
            return await self.getdel(args[0])
        raise NotImplementedError("Unsupported eval script in fake Redis")


def _make_fake_cache_client() -> tuple[Any, _FakeRedisStore]:
    store = _FakeRedisStore()
    raw_client = create_autospec(aioredis.Redis, instance=True)
    raw_client.get.side_effect = store.get
    raw_client.setex.side_effect = store.setex
    raw_client.getdel.side_effect = store.getdel
    raw_client.delete.side_effect = store.delete
    raw_client.incr.side_effect = store.incr
    raw_client.expire.side_effect = store.expire
    raw_client.eval.side_effect = store.eval

    cache = create_autospec(RedisCacheClient, instance=True)
    cache.enabled = True
    cache.client = raw_client
    return cache, store


class _InMemoryOAuthDB:
    """In-memory relational state backing MCP OAuth DB helpers for unit tests."""

    def __init__(self) -> None:
        self.clients: dict[str, dict[str, Any]] = {}
        self.grants: dict[str, dict[str, Any]] = {}
        self.refresh_tokens: dict[str, dict[str, Any]] = {}

    async def get_client(self, client_id: str) -> dict[str, Any] | None:
        row = self.clients.get(client_id)
        return dict(row) if row is not None else None

    async def insert_client(
        self,
        *,
        client_id: str,
        client_name: str,
        client_secret_hash: str | None,
        token_endpoint_auth_method: str,
        redirect_uris: list[str],
        grant_types: list[str],
        response_types: list[str],
        scope: str | None,
        metadata: dict[str, Any],
    ) -> None:
        self.clients[client_id] = {
            "client_id": client_id,
            "client_name": client_name,
            "client_secret_hash": client_secret_hash,
            "token_endpoint_auth_method": token_endpoint_auth_method,
            "redirect_uris": list(redirect_uris),
            "grant_types": list(grant_types),
            "response_types": list(response_types),
            "scope": scope,
            "client_uri": metadata.get("client_uri"),
            "logo_uri": metadata.get("logo_uri"),
            "registration_source": "dcr",
        }

    async def upsert_active_grant(
        self,
        *,
        user_id: str,
        client_id: str,
        client_name: str,
        scopes: list[str],
        resource: str,
    ) -> tuple[str, bool, int]:
        now = datetime.now(timezone.utc)
        for gid, row in self.grants.items():
            if (
                row["user_id"] == user_id
                and row["client_id"] == client_id
                and row["revoked_at"] is None
            ):
                changed = set(row["scopes"]) != set(scopes)
                if changed:
                    for rt in self.refresh_tokens.values():
                        if rt["grant_id"] == gid:
                            rt["revoked_at"] = rt["revoked_at"] or now
                if changed or row["resource"] != resource:
                    row["version"] = int(row.get("version") or 1) + 1
                row["client_name"] = client_name
                row["scopes"] = list(scopes)
                row["resource"] = resource
                row["updated_at"] = now
                return gid, changed, int(row["version"])
        gid = str(uuid4())
        self.grants[gid] = {
            "id": gid,
            "user_id": user_id,
            "client_id": client_id,
            "client_name": client_name,
            "scopes": list(scopes),
            "resource": resource,
            "version": 1,
            "created_at": now,
            "updated_at": now,
            "last_used_at": None,
            "revoked_at": None,
            "revoked_reason": None,
        }
        return gid, False, 1

    async def get_grant(self, grant_id: str) -> dict[str, Any] | None:
        row = self.grants.get(str(grant_id))
        return dict(row) if row is not None else None

    async def list_active_grants_for_user(self, user_id: str) -> list[dict[str, Any]]:
        rows = [
            dict(r)
            for r in self.grants.values()
            if r["user_id"] == user_id and r["revoked_at"] is None
        ]
        rows.sort(key=lambda r: r["created_at"], reverse=True)
        return rows

    async def touch_grant_last_used(
        self,
        grant_id: str,
        *,
        expected_version: int | None = None,
    ) -> bool:
        row = self.grants.get(str(grant_id))
        if row is None or row["revoked_at"] is not None:
            return False
        if expected_version is not None and int(row.get("version") or 1) != expected_version:
            return False
        now = datetime.now(timezone.utc)
        row["last_used_at"] = now
        row["updated_at"] = now
        return True

    async def revoke_grant(
        self,
        grant_id: str,
        *,
        reason: str = "user_revoked",
        expected_user_id: str | None = None,
    ) -> bool:
        row = self.grants.get(str(grant_id))
        if row is None:
            return False
        if expected_user_id is not None and row["user_id"] != expected_user_id:
            return False
        now = datetime.now(timezone.utc)
        row["revoked_at"] = row["revoked_at"] or now
        row["revoked_reason"] = row["revoked_reason"] or reason
        row["version"] = int(row.get("version") or 1) + 1
        row["updated_at"] = now
        for rt in self.refresh_tokens.values():
            if rt["grant_id"] == str(grant_id):
                rt["revoked_at"] = rt["revoked_at"] or now
        await mcp_oauth._write_revocation_tombstone_and_purge_cache(
            str(grant_id), min_version=int(row["version"])
        )
        return True

    async def revoke_authorization_refresh_tokens(
        self,
        grant_id: str,
        authorization_id: str,
    ) -> bool:
        row = self.grants.get(str(grant_id))
        if row is None:
            return False
        now = datetime.now(timezone.utc)
        for rt in self.refresh_tokens.values():
            if (
                rt["grant_id"] == str(grant_id)
                and rt.get("authorization_id") == str(authorization_id)
            ):
                rt["revoked_at"] = rt["revoked_at"] or now
        return True

    async def create_refresh_token(
        self,
        *,
        grant_id: str,
        user_id: str,
        client_id: str,
        scopes: list[str],
        resource: str,
        expected_grant_version: int | None = None,
        authorization_id: str | None = None,
    ) -> tuple[str, str]:
        grant = self.grants.get(str(grant_id))
        if grant is None or grant["revoked_at"] is not None:
            raise mcp_oauth.GrantVersionMismatchError("Grant revoked")
        if expected_grant_version is not None and int(grant.get("version") or 1) != expected_grant_version:
            raise mcp_oauth.GrantVersionMismatchError("Grant version changed")
        if not set(scopes).issubset(set(grant["scopes"])):
            raise mcp_oauth.GrantVersionMismatchError("Grant scopes narrowed")
        rt_id = str(uuid4())
        raw_token = f"dl_rt_{secrets.token_urlsafe(32)}"
        token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        now = datetime.now(timezone.utc)
        self.refresh_tokens[token_hash] = {
            "id": rt_id,
            "grant_id": grant_id,
            "user_id": user_id,
            "client_id": client_id,
            "token_hash": token_hash,
            "scopes": list(scopes),
            "resource": resource,
            "expires_at": now + timedelta(days=mcp_oauth.REFRESH_TOKEN_TTL_DAYS),
            "used_at": None,
            "replaced_by_id": None,
            "revoked_at": None,
            "created_at": now,
            "authorization_id": authorization_id or None,
        }
        grant["last_used_at"] = now
        return rt_id, raw_token

    async def rotate_refresh_token(
        self,
        *,
        raw_token: str,
        client_id: str,
        expected_resource: str,
        pre_commit_check: Any,
    ) -> tuple[str, dict[str, Any]]:
        token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        row = self.refresh_tokens.get(token_hash)
        if row is None or row["client_id"] != client_id:
            return "invalid", {}
        grant_id = row["grant_id"]
        grant = self.grants.get(grant_id)
        if grant is None:
            return "invalid", {}

        if row["used_at"] is not None or row["replaced_by_id"] is not None:
            await self.revoke_grant(grant_id, reason="refresh_token_reuse")
            return "reused", {"grant_id": grant_id}

        now = datetime.now(timezone.utc)
        if (
            row["revoked_at"] is not None
            or grant["revoked_at"] is not None
            or row["expires_at"] <= now
        ):
            return "invalid", {}
        if expected_resource and row["resource"] != expected_resource:
            return "invalid", {}
        if not set(row["scopes"]).issubset(set(grant["scopes"])):
            return "invalid", {}

        authorization_id = row.get("authorization_id")

        # Run pre_commit_check BEFORE marking old refresh token used (Item 5).
        try:
            access_token = await pre_commit_check(
                row["user_id"],
                grant_id,
                list(row["scopes"]),
                row["resource"],
                None,
                authorization_id,
            )
        except PermissionError:
            await self.revoke_grant(grant_id, reason="member_removed")
            return "invalid", {}

        new_rt_id, new_raw_token = await self.create_refresh_token(
            grant_id=grant_id,
            user_id=row["user_id"],
            client_id=client_id,
            scopes=row["scopes"],
            resource=row["resource"],
            authorization_id=authorization_id,
        )
        row["used_at"] = now
        row["replaced_by_id"] = new_rt_id
        await self.touch_grant_last_used(grant_id)
        return "ok", {
            "grant_id": grant_id,
            "user_id": row["user_id"],
            "scopes": list(row["scopes"]),
            "resource": row["resource"],
            "access_token": access_token,
            "new_refresh_token": new_raw_token,
        }

    async def find_refresh_token_owner(self, raw_token: str) -> tuple[str, str] | None:
        token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        row = self.refresh_tokens.get(token_hash)
        return (str(row["grant_id"]), str(row["client_id"])) if row is not None else None


def _wire_gateway_test_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    user_id: str = "ext-user-001",
    user_email: str = "client@partner.example",
    user_tier: str = "external",
    with_rest_routes: bool = False,
) -> tuple[TestClient, _InMemoryOAuthDB, _FakeRedisStore, str, str]:
    priv_pem, pub_pem = _generate_rsa_keypair_pems()
    monkeypatch.setenv("DALTON_CAP_MCP_GATEWAY", "true")
    monkeypatch.setenv("DALTON_PUBLIC_URL", PUBLIC_ORIGIN)
    monkeypatch.setenv("DALTON_MCP_OAUTH_PRIVATE_KEY_PEM", priv_pem)
    monkeypatch.delenv("DALTON_MCP_OAUTH_PREV_PUBLIC_KEY_PEM", raising=False)
    monkeypatch.delenv("DALTON_MCP_ALLOWED_REDIRECT_URIS", raising=False)
    monkeypatch.setattr(oauth_resource, "PLATFORM_SERVICE_URL", "")
    monkeypatch.setattr(oauth_resource, "OAUTH_RESOURCE_ISSUER", "")
    monkeypatch.setattr(oauth_resource, "OAUTH_RESOURCE_JWKS_URL", "")
    monkeypatch.setattr(oauth_resource, "OAUTH_RESOURCE_AUDIENCES", ())

    cache, store = _make_fake_cache_client()
    monkeypatch.setattr(
        mcp_oauth,
        "get_cache_client",
        create_autospec(mcp_oauth.get_cache_client, return_value=cache),
    )

    db = _InMemoryOAuthDB()
    monkeypatch.setattr(mcp_oauth, "_db_get_client", create_autospec(mcp_oauth._db_get_client, side_effect=db.get_client))
    monkeypatch.setattr(mcp_oauth, "_db_insert_client", create_autospec(mcp_oauth._db_insert_client, side_effect=db.insert_client))
    monkeypatch.setattr(mcp_oauth, "_db_upsert_active_grant", create_autospec(mcp_oauth._db_upsert_active_grant, side_effect=db.upsert_active_grant))
    monkeypatch.setattr(mcp_oauth, "_db_get_grant", create_autospec(mcp_oauth._db_get_grant, side_effect=db.get_grant))
    monkeypatch.setattr(mcp_oauth, "_db_list_active_grants_for_user", create_autospec(mcp_oauth._db_list_active_grants_for_user, side_effect=db.list_active_grants_for_user))
    monkeypatch.setattr(mcp_oauth, "_db_touch_grant_last_used", create_autospec(mcp_oauth._db_touch_grant_last_used, side_effect=db.touch_grant_last_used))
    monkeypatch.setattr(mcp_oauth, "revoke_mcp_grant", create_autospec(mcp_oauth.revoke_mcp_grant, side_effect=db.revoke_grant))
    monkeypatch.setattr(
        mcp_oauth,
        "_db_revoke_authorization_refresh_tokens",
        create_autospec(
            mcp_oauth._db_revoke_authorization_refresh_tokens,
            side_effect=db.revoke_authorization_refresh_tokens,
        ),
    )
    monkeypatch.setattr(mcp_oauth, "_db_create_refresh_token", create_autospec(mcp_oauth._db_create_refresh_token, side_effect=db.create_refresh_token))
    monkeypatch.setattr(mcp_oauth, "_db_rotate_refresh_token", create_autospec(mcp_oauth._db_rotate_refresh_token, side_effect=db.rotate_refresh_token))
    monkeypatch.setattr(mcp_oauth, "_db_find_refresh_token_owner", create_autospec(mcp_oauth._db_find_refresh_token_owner, side_effect=db.find_refresh_token_owner))

    monkeypatch.setattr(mcp_oauth, "is_dalton_single_user_oss_mode", create_autospec(mcp_oauth.is_dalton_single_user_oss_mode, return_value=False))
    monkeypatch.setattr(mcp_oauth, "check_team_member_status_live", create_autospec(mcp_oauth.check_team_member_status_live, return_value="active"))
    monkeypatch.setattr(mcp_oauth, "get_user_tier", create_autospec(mcp_oauth.get_user_tier, return_value=user_tier))
    monkeypatch.setattr(mcp_server_mod, "get_user_tier", create_autospec(mcp_server_mod.get_user_tier, return_value=user_tier))

    import src.server.database.user as user_db_mod

    monkeypatch.setattr(
        user_db_mod,
        "get_user",
        create_autospec(user_db_mod.get_user, return_value={"user_id": user_id, "email": user_email}),
    )

    app = FastAPI()
    mcp_server_mod.mount_mcp_gateway(app, server=mcp_server_mod.create_mcp_server())

    # Simulate SPA consent HTML page (canonical + trailing slash) for CSP middleware testing.
    @app.get("/oauth/mcp/consent")
    @app.get("/oauth/mcp/consent/")
    async def _consent_spa_shell() -> str:
        return "<html>consent</html>"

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

    app.dependency_overrides[get_current_user_id] = create_autospec(
        get_current_user_id, return_value=user_id
    )
    client = TestClient(app)
    return client, db, store, priv_pem, pub_pem


def _register_dcr_client(
    client: TestClient,
    *,
    client_name: str = "Claude",
    redirect_uris: list[str] | None = None,
    auth_method: str = "none",
) -> dict[str, Any]:
    resp = client.post(
        "/api/v1/oauth/mcp/register",
        json={
            "client_name": client_name,
            "redirect_uris": redirect_uris or [CLAUDE_REDIRECT],
            "token_endpoint_auth_method": auth_method,
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _run_pkce_flow(
    client: TestClient,
    *,
    registered_client: dict[str, Any] | None = None,
    redirect_uri: str = CLAUDE_REDIRECT,
    scope: str = "agent:read data:read offline_access",
    approved_scopes: list[str] | None = None,
    state: str = "state-xyz-123",
) -> dict[str, Any]:
    """Execute DCR (if needed) -> /authorize -> /consent (approve) -> /token."""
    reg = registered_client or _register_dcr_client(client, redirect_uris=[redirect_uri])
    client_id = reg["client_id"]
    client_secret = reg.get("client_secret")

    code_verifier = secrets.token_urlsafe(48)
    code_challenge = mcp_oauth.compute_pkce_s256_challenge(code_verifier)

    auth_resp = client.get(
        "/api/v1/oauth/mcp/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": scope,
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "resource": MCP_RESOURCE_URL,
        },
        follow_redirects=False,
    )
    assert auth_resp.status_code == 302, auth_resp.text
    consent_location = auth_resp.headers["location"]
    parsed_consent = urlsplit(consent_location)
    assert parsed_consent.path == "/oauth/mcp/consent"
    req_id = parse_qs(parsed_consent.query)["req_id"][0]

    details_resp = client.get(f"/api/v1/oauth/mcp/consent/{req_id}")
    assert details_resp.status_code == 200, details_resp.text
    details = details_resp.json()

    approve_body: dict[str, Any] = {"decision": "approve"}
    if approved_scopes is not None:
        approve_body["approved_scopes"] = approved_scopes
    approve_resp = client.post(
        f"/api/v1/oauth/mcp/consent/{req_id}",
        json=approve_body,
    )
    assert approve_resp.status_code == 200, approve_resp.text
    redirect_url = approve_resp.json()["redirect_url"]
    parsed_cb = urlsplit(redirect_url)
    cb_params = parse_qs(parsed_cb.query)
    assert cb_params["state"] == [state]
    assert cb_params["iss"] == [PUBLIC_ORIGIN]
    code = cb_params["code"][0]

    token_form: dict[str, str] = {
        "grant_type": "authorization_code",
        "code": code,
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "code_verifier": code_verifier,
        "resource": MCP_RESOURCE_URL,
    }
    if client_secret:
        token_form["client_secret"] = client_secret
    token_resp = client.post("/api/v1/oauth/mcp/token", data=token_form)
    assert token_resp.status_code == 200, token_resp.text
    return {
        "client": reg,
        "client_id": client_id,
        "client_secret": client_secret,
        "code_verifier": code_verifier,
        "code": code,
        "req_id": req_id,
        "consent_details": details,
        "consent_headers": dict(details_resp.headers),
        "redirect_url": redirect_url,
        "token_data": token_resp.json(),
    }


def _mcp_post(
    client: TestClient,
    payload: dict[str, Any],
    *,
    access_token: str | None = None,
    origin: str | None = None,
) -> httpx.Response:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if access_token is not None:
        headers["Authorization"] = f"Bearer {access_token}"
    if origin is not None:
        headers["Origin"] = origin
    return client.post("/mcp", json=payload, headers=headers)


# ---------------------------------------------------------------------------
# 1. Default-off capability, migration d070, instructions
# ---------------------------------------------------------------------------


class TestMcpGatewayCapabilityAndMigration:
    def test_mcp_gateway_disabled_by_default_in_both_profiles(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv("DALTON_CAP_MCP_GATEWAY", raising=False)
        for profile in (DeploymentProfile.EVERFLOW, DeploymentProfile.CORE):
            caps = effective_capabilities(
                profile=profile,
                environ={},
                yaml_capabilities={},
                dalton_enabled=True,
                transcription_storage_configured=False,
            )
            assert CapabilityId.MCP_GATEWAY not in caps

        monkeypatch.setenv("DALTON_CAP_MCP_GATEWAY", "true")
        assert has_capability(CapabilityId.MCP_GATEWAY) is True

    def test_routes_not_mounted_on_main_app_when_disabled_by_default(self) -> None:
        from src.server.app import setup as server_setup

        paths = {getattr(r, "path", None) for r in server_setup.app.routes}
        assert "/mcp" not in paths
        assert "/.well-known/oauth-protected-resource" not in paths
        assert "/.well-known/oauth-protected-resource/mcp" not in paths
        assert "/.well-known/oauth-authorization-server" not in paths
        assert "/api/v1/oauth/mcp/authorize" not in paths
        assert "/api/v1/oauth/mcp/token" not in paths
        assert "/api/v1/dalton/integrations/mcp-grants" not in paths

    def test_d070_migration_chain_single_head_and_tables(self) -> None:
        cfg = AlembicConfig()
        cfg.set_main_option(
            "script_location",
            str(REPO_ROOT / "src" / "dalton" / "migrations"),
        )
        script_dir = ScriptDirectory.from_config(cfg)
        heads = script_dir.get_heads()
        assert len(heads) == 1, f"Expected single Dalton migration head, got {heads}"
        rev = script_dir.get_revision("d070")
        assert rev is not None
        assert rev.down_revision == "d069"

        src_text = (
            REPO_ROOT
            / "src"
            / "dalton"
            / "migrations"
            / "versions"
            / "d070_add_dalton_mcp_gateway_tables.py"
        ).read_text(encoding="utf-8")
        for tbl in (
            "dalton_mcp_oauth_clients",
            "dalton_mcp_oauth_grants",
            "dalton_mcp_oauth_refresh_tokens",
            "dalton_mcp_audit_logs",
        ):
            assert tbl in src_text

    def test_service_instructions_within_512_chars_and_vendor_neutral(self) -> None:
        assert len(mcp_server_mod.MCP_SERVER_INSTRUCTIONS) <= 512
        assert "idempotency_key" in mcp_server_mod.MCP_SERVER_INSTRUCTIONS
        assert "get_task_status" in mcp_server_mod.MCP_SERVER_INSTRUCTIONS
        assert "chatgpt" not in mcp_server_mod.MCP_SERVER_INSTRUCTIONS.lower()


# ---------------------------------------------------------------------------
# 2. Item 1: Token strictly isolated to /mcp (rejected on REST read/write/delete)
# ---------------------------------------------------------------------------


class TestMcpTokenStrictIsolationFromRest:
    def test_same_mcp_token_succeeds_on_mcp_and_is_rejected_on_rest_read_write_delete(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client, _, _, _, _ = _wire_gateway_test_env(monkeypatch, with_rest_routes=True)
        flow = _run_pkce_flow(
            client,
            scope="agent:read data:read agent:run workspace:write offline_access",
        )
        token = flow["token_data"]["access_token"]

        # Works on /mcp.
        mcp_ok = _mcp_post(
            client,
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            access_token=token,
        )
        assert mcp_ok.status_code == 200

        # Rejected (401) on REST read, write, AND delete via get_principal / oauth_resource!
        auth_headers = {"Authorization": f"Bearer {token}"}
        assert client.get("/api/v1/workspaces", headers=auth_headers).status_code == 401
        assert client.post("/api/v1/workspaces", headers=auth_headers).status_code == 401
        assert client.delete("/api/v1/workspaces/ws-123", headers=auth_headers).status_code == 401

        # Even if global OAUTH_RESOURCE_* was mistakenly configured with MCP audience, REST STILL refuses!
        monkeypatch.setattr(oauth_resource, "OAUTH_RESOURCE_ISSUER", PUBLIC_ORIGIN)
        monkeypatch.setattr(
            oauth_resource,
            "OAUTH_RESOURCE_JWKS_URL",
            f"{PUBLIC_ORIGIN}/api/v1/oauth/mcp/jwks.json",
        )
        monkeypatch.setattr(oauth_resource, "OAUTH_RESOURCE_AUDIENCES", (MCP_RESOURCE_URL,))
        assert client.get("/api/v1/workspaces", headers=auth_headers).status_code == 401
        assert client.delete("/api/v1/workspaces/ws-123", headers=auth_headers).status_code == 401

    def test_warm_oauth_resource_keys_never_writes_local_mcp_keys_into_upstream_cache(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _wire_gateway_test_env(monkeypatch)
        monkeypatch.setattr(oauth_resource._signing_keys, "_keys", {})
        asyncio.run(oauth_resource.warm_oauth_resource_keys())
        assert oauth_resource._signing_keys._keys == {}

    def test_platform_consent_check_only_tightens_never_replaces_local_sid_check(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client, db, _, _, _ = _wire_gateway_test_env(monkeypatch)
        flow = _run_pkce_flow(client, scope="agent:read data:read")
        token = flow["token_data"]["access_token"]
        grant_id = jwt.decode(token, options={"verify_signature": False})["sid"]

        monkeypatch.setattr(oauth_resource, "PLATFORM_SERVICE_URL", "https://platform.test")

        # 1) Platform says active with narrower scopes ["agent:read"] -> succeeds with narrowed scopes.
        monkeypatch.setattr(
            oauth_resource,
            "_consent_decision",
            create_autospec(
                _REAL_CONSENT_DECISION,
                return_value={"active": True, "reason": None, "scopes": ["agent:read"]},
            ),
        )
        principal = asyncio.run(mcp_oauth.verify_mcp_access_token(token))
        assert principal.scopes == ("agent:read",)

        # 2) Platform says inactive -> rejected even though local grant is active.
        monkeypatch.setattr(
            oauth_resource,
            "_consent_decision",
            create_autospec(
                _REAL_CONSENT_DECISION,
                return_value={"active": False, "reason": "plan_revoked", "scopes": []},
            ),
        )
        with pytest.raises(Exception) as exc_info:
            asyncio.run(mcp_oauth.verify_mcp_access_token(token))
        assert getattr(exc_info.value, "status_code", None) == 401

        # 3) Local grant revoked while platform still says active -> MUST STILL BE REJECTED!
        monkeypatch.setattr(
            oauth_resource,
            "_consent_decision",
            create_autospec(
                _REAL_CONSENT_DECISION,
                return_value={"active": True, "reason": None, "scopes": ["agent:read", "data:read"]},
            ),
        )
        asyncio.run(db.revoke_grant(grant_id, reason="user_revoked"))
        with pytest.raises(Exception) as exc_info2:
            asyncio.run(mcp_oauth.verify_mcp_access_token(token))
        assert getattr(exc_info2.value, "status_code", None) == 401


# ---------------------------------------------------------------------------
# 3. Discovery & JWKS + Item 11 HTTPS Transport Security & Origin Policy
# ---------------------------------------------------------------------------


class TestDiscoveryAndTransportSecurity:
    def test_discovery_endpoints_and_jwks_fields(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client, _, _, _, _ = _wire_gateway_test_env(monkeypatch)
        _, prev_pub_pem = _generate_rsa_keypair_pems()
        monkeypatch.setenv("DALTON_MCP_OAUTH_PREV_PUBLIC_KEY_PEM", prev_pub_pem)

        for path in (
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-protected-resource/mcp",
        ):
            resp = client.get(path)
            assert resp.status_code == 200
            body = resp.json()
            assert body["resource"] == MCP_RESOURCE_URL
            assert body["authorization_servers"] == [PUBLIC_ORIGIN]
            assert body["bearer_methods_supported"] == ["header"]

        as_resp = client.get("/.well-known/oauth-authorization-server")
        assert as_resp.status_code == 200
        as_meta = as_resp.json()
        assert as_meta["issuer"] == PUBLIC_ORIGIN
        assert as_meta["jwks_uri"] == f"{PUBLIC_ORIGIN}/api/v1/oauth/mcp/jwks.json"
        assert as_meta["code_challenge_methods_supported"] == ["S256"]
        assert "none" in as_meta["token_endpoint_auth_methods_supported"]
        assert as_meta["client_id_metadata_document_supported"] is True
        assert as_meta["authorization_response_iss_parameter_supported"] is True

        jwks_resp = client.get("/api/v1/oauth/mcp/jwks.json")
        assert jwks_resp.status_code == 200
        assert len(jwks_resp.json()["keys"]) == 2

    def test_http_public_url_fails_startup_and_refuses_discovery(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client, _, _, _, _ = _wire_gateway_test_env(monkeypatch)
        monkeypatch.setenv("DALTON_PUBLIC_URL", "http://dalton.example.com")

        # Startup lifespan must raise ValueError when configured with http://.
        async def _enter_lifespan() -> None:
            async with mcp_server_mod.mcp_gateway_lifespan():
                pass

        with pytest.raises(ValueError, match="https://"):
            asyncio.run(_enter_lifespan())

        # Discovery endpoints refuse with 503 rather than publishing http:// URLs.
        assert client.get("/.well-known/oauth-protected-resource/mcp").status_code == 503
        assert client.get("/.well-known/oauth-authorization-server").status_code == 503

    def test_mcp_origin_header_enforcement(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client, _, _, _, _ = _wire_gateway_test_env(monkeypatch)
        flow = _run_pkce_flow(client)
        token = flow["token_data"]["access_token"]
        payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}

        # Disallowed Origin & Origin: null -> 403 Forbidden.
        assert _mcp_post(client, payload, access_token=token, origin="https://evil.example").status_code == 403
        assert _mcp_post(client, payload, access_token=token, origin="null").status_code == 403

        # Allowed Origin (same as PUBLIC_ORIGIN) -> 200 OK.
        assert _mcp_post(client, payload, access_token=token, origin=PUBLIC_ORIGIN).status_code == 200

        # No Origin header (native CLI / server-to-server) -> 200 OK.
        assert _mcp_post(client, payload, access_token=token, origin=None).status_code == 200


# ---------------------------------------------------------------------------
# 4. Item 3: Generic Redirect URI Rules (Claude DCR, RFC 8252 Loopback, Negatives)
# ---------------------------------------------------------------------------


class TestGenericRedirectUriRules:
    def test_claude_https_dcr_and_cli_loopback_dynamic_port_succeed(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client, _, _, _, _ = _wire_gateway_test_env(monkeypatch)

        # 1) Claude callback via DCR works with zero hardcoded allowlist.
        claude_flow = _run_pkce_flow(client, redirect_uri=CLAUDE_REDIRECT)
        assert claude_flow["token_data"]["access_token"]

        # 2) Native public CLI loopback (127.0.0.1 & [::1]) accepts any ephemeral port while binding actual port in code.
        cli_reg = _register_dcr_client(
            client,
            client_name="Dalton CLI",
            redirect_uris=["http://127.0.0.1/cb", "http://[::1]/cb"],
            auth_method="none",
        )
        v4_flow = _run_pkce_flow(
            client,
            registered_client=cli_reg,
            redirect_uri="http://127.0.0.1:54321/cb",
        )
        assert v4_flow["consent_details"]["redirect_uri_origin"] == "http://127.0.0.1:54321"

        v6_flow = _run_pkce_flow(
            client,
            registered_client=cli_reg,
            redirect_uri="http://[::1]:43210/cb",
        )
        assert v6_flow["consent_details"]["redirect_uri_origin"] == "http://[::1]:43210"

    def test_rejects_localhost_unregistered_https_wildcards_userinfo_fragment_and_wrong_code_port(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client, _, _, _, _ = _wire_gateway_test_env(monkeypatch)

        # DCR rejects https localhost, *.localhost, non-loopback http, port 0, wildcard, fragment, userinfo.
        for bad_uri in (
            "https://localhost/cb",
            "http://app.localhost:8080/cb",
            "http://example.com/cb",
            "http://127.0.0.1:0/cb",
            "https://client.example.org/*/cb",
            "https://client.example.org/cb#frag",
            "https://user:pass@client.example.org/cb",
        ):
            r = client.post(
                "/api/v1/oauth/mcp/register",
                json={
                    "client_name": "Bad",
                    "redirect_uris": [bad_uri],
                    "token_endpoint_auth_method": "none",
                },
            )
            assert r.status_code == 400, f"Expected 400 for {bad_uri}, got {r.status_code}"

        # Unregistered https redirect_uri rejected at /authorize.
        reg = _register_dcr_client(client, redirect_uris=[CLAUDE_REDIRECT])
        verifier = secrets.token_urlsafe(48)
        challenge = mcp_oauth.compute_pkce_s256_challenge(verifier)
        unreg = client.get(
            "/api/v1/oauth/mcp/authorize",
            params={
                "response_type": "code",
                "client_id": reg["client_id"],
                "redirect_uri": "https://attacker.example/cb",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
            follow_redirects=False,
        )
        assert unreg.status_code == 400
        assert unreg.json()["error"] == "invalid_redirect_uri"

        # Loopback code exchange MUST match the exact port actually used during /authorize.
        cli_reg = _register_dcr_client(
            client, client_name="CLI", redirect_uris=["http://127.0.0.1/cb"]
        )
        auth_resp = client.get(
            "/api/v1/oauth/mcp/authorize",
            params={
                "response_type": "code",
                "client_id": cli_reg["client_id"],
                "redirect_uri": "http://127.0.0.1:51111/cb",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
            follow_redirects=False,
        )
        req_id = parse_qs(urlsplit(auth_resp.headers["location"]).query)["req_id"][0]
        approve = client.post(
            f"/api/v1/oauth/mcp/consent/{req_id}",
            json={"decision": "approve"},
        )
        code = parse_qs(urlsplit(approve.json()["redirect_url"]).query)["code"][0]

        wrong_port_exchange = client.post(
            "/api/v1/oauth/mcp/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": cli_reg["client_id"],
                "redirect_uri": "http://127.0.0.1:52222/cb",
                "code_verifier": verifier,
            },
        )
        assert wrong_port_exchange.status_code == 400
        assert wrong_port_exchange.json()["error"] == "invalid_grant"

        # Optional DALTON_MCP_ALLOWED_REDIRECT_URIS acts as stricter restriction when set.
        monkeypatch.setenv("DALTON_MCP_ALLOWED_REDIRECT_URIS", CLAUDE_REDIRECT)
        blocked_by_env = client.post(
            "/api/v1/oauth/mcp/register",
            json={
                "client_name": "Other",
                "redirect_uris": [GENERIC_CLIENT_REDIRECT],
                "token_endpoint_auth_method": "none",
            },
        )
        assert blocked_by_env.status_code == 400


# ---------------------------------------------------------------------------
# 5. Item 4: Scope Narrowing Invalidation & Item 9 Consent Page Details / CSP
# ---------------------------------------------------------------------------


class TestScopeNarrowingAndConsentDetails:
    def test_reauth_scope_narrowing_invalidates_old_token_and_refresh_tokens(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client, _, store, _, _ = _wire_gateway_test_env(monkeypatch)
        reg = _register_dcr_client(client, client_name="Cursor", redirect_uris=[CLAUDE_REDIRECT])

        # Initial authorization grants agent:read + data:read + agent:run + offline_access.
        flow1 = _run_pkce_flow(
            client,
            registered_client=reg,
            redirect_uri=CLAUDE_REDIRECT,
            scope="agent:read data:read agent:run offline_access",
        )
        at1 = flow1["token_data"]["access_token"]
        rt1 = flow1["token_data"]["refresh_token"]
        grant_id = jwt.decode(at1, options={"verify_signature": False})["sid"]

        # Warm positive liveness cache by calling /mcp once, and verify cache includes scopes.
        assert (
            _mcp_post(
                client,
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                access_token=at1,
            ).status_code
            == 200
        )
        cached_raw = store.data.get(mcp_oauth._grant_cache_key(grant_id))
        assert cached_raw is not None
        cached_obj = json.loads(cached_raw[0].decode("utf-8"))
        assert "scopes" in cached_obj
        assert "agent:run" in cached_obj["scopes"]

        # Re-authorize the SAME client, unchecking agent:run and data:read (only agent:read approved!).
        flow2 = _run_pkce_flow(
            client,
            registered_client=reg,
            redirect_uri=CLAUDE_REDIRECT,
            scope="agent:read data:read agent:run offline_access",
            approved_scopes=["agent:read"],
        )
        at2 = flow2["token_data"]["access_token"]
        assert jwt.decode(at2, options={"verify_signature": False})["scope"] == "agent:read"

        # Old wider Access Token (at1) MUST immediately fail with 401!
        assert (
            _mcp_post(
                client,
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                access_token=at1,
            ).status_code
            == 401
        )
        # Old Refresh Token (rt1) MUST be revoked!
        rt1_resp = client.post(
            "/api/v1/oauth/mcp/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": rt1,
                "client_id": reg["client_id"],
            },
        )
        assert rt1_resp.status_code == 400
        assert rt1_resp.json()["error"] == "invalid_grant"

        # New narrowed Access Token (at2) works!
        assert (
            _mcp_post(
                client,
                {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
                access_token=at2,
            ).status_code
            == 200
        )

    def test_consent_details_csp_headers_self_asserted_flag_and_renewal_copy(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client, _, _, _, _ = _wire_gateway_test_env(monkeypatch)
        flow = _run_pkce_flow(client, scope="agent:read offline_access")

        details = flow["consent_details"]
        assert details["client_name_self_asserted"] is True
        assert details["redirect_uri_origin"] == "https://claude.ai"
        offline_item = next(s for s in details["scopes"] if s["scope"] == "offline_access")
        assert "连续使用会自动续期，可随时在设置里断开" in offline_item["description"]

        # Consent API and consent HTML page both carry CSP frame-ancestors 'none'.
        assert flow["consent_headers"].get("content-security-policy") == "frame-ancestors 'none'"
        assert flow["consent_headers"].get("x-frame-options") == "DENY"

        html_resp = client.get("/oauth/mcp/consent?req_id=abc")
        assert html_resp.headers.get("content-security-policy") == "frame-ancestors 'none'"
        assert html_resp.headers.get("x-frame-options") == "DENY"


# ---------------------------------------------------------------------------
# 6. Items 5, 6, 7, 8: Refresh Order, Auth Code Replay, Tombstone & RFC 7009 Revoke
# ---------------------------------------------------------------------------


class TestRefreshOrderCodeReplayTombstoneAndRevoke:
    def test_refresh_member_503_or_signing_failure_does_not_consume_old_rt(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client, _, _, _, _ = _wire_gateway_test_env(monkeypatch)
        flow = _run_pkce_flow(client, scope="agent:read offline_access")
        client_id = flow["client_id"]
        rt1 = flow["token_data"]["refresh_token"]

        # 1) Member check returns lookup_error -> 503; rt1 MUST stay unconsumed!
        monkeypatch.setattr(
            mcp_oauth,
            "check_team_member_status_live",
            create_autospec(_REAL_CHECK_MEMBER_STATUS_LIVE, return_value="lookup_error"),
        )
        r503 = client.post(
            "/api/v1/oauth/mcp/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": rt1,
                "client_id": client_id,
            },
        )
        assert r503.status_code == 503

        # 2) Member check recovers, but signing fails -> 503; rt1 STILL unconsumed!
        monkeypatch.setattr(
            mcp_oauth,
            "check_team_member_status_live",
            create_autospec(_REAL_CHECK_MEMBER_STATUS_LIVE, return_value="active"),
        )
        orig_mint = mcp_oauth.mint_access_token
        monkeypatch.setattr(
            mcp_oauth,
            "mint_access_token",
            create_autospec(mcp_oauth.mint_access_token, side_effect=RuntimeError("kms blip")),
        )
        r_mint_fail = client.post(
            "/api/v1/oauth/mcp/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": rt1,
                "client_id": client_id,
            },
        )
        assert r_mint_fail.status_code == 503

        # 3) Retry with the SAME rt1 succeeds cleanly (NOT treated as replay!).
        monkeypatch.setattr(mcp_oauth, "mint_access_token", orig_mint)
        r_ok = client.post(
            "/api/v1/oauth/mcp/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": rt1,
                "client_id": client_id,
            },
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["refresh_token"] != rt1

    def test_refresh_rotation_and_replay_revokes_entire_grant(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.DEBUG)
        client, db, _, _, _ = _wire_gateway_test_env(monkeypatch)
        flow = _run_pkce_flow(client, scope="agent:read data:read offline_access")
        client_id = flow["client_id"]
        rt1 = flow["token_data"]["refresh_token"]

        rot = client.post(
            "/api/v1/oauth/mcp/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": rt1,
                "client_id": client_id,
                "resource": MCP_RESOURCE_URL,
            },
        )
        assert rot.status_code == 200
        at2 = rot.json()["access_token"]
        rt2 = rot.json()["refresh_token"]
        assert rt2 != rt1

        # Replay rt1 -> revokes entire grant (both rt2 and at2 stop working).
        replay = client.post(
            "/api/v1/oauth/mcp/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": rt1,
                "client_id": client_id,
            },
        )
        assert replay.status_code == 400
        assert replay.json()["error"] == "invalid_grant"

        grant_id = jwt.decode(at2, options={"verify_signature": False})["sid"]
        assert db.grants[grant_id]["revoked_reason"] == "refresh_token_reuse"
        assert (
            _mcp_post(
                client,
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                access_token=at2,
            ).status_code
            == 401
        )
        assert (
            client.post(
                "/api/v1/oauth/mcp/token",
                data={"grant_type": "refresh_token", "refresh_token": rt2, "client_id": client_id},
            ).status_code
            == 400
        )

        # Logs never leak raw tokens.
        logs = "\n".join(r.getMessage() for r in caplog.records)
        assert rt1 not in logs and rt2 not in logs and at2 not in logs

    def test_auth_code_not_consumed_on_wrong_pkce_and_replay_revokes_authorization(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client, db, store, _, _ = _wire_gateway_test_env(monkeypatch)
        reg = _register_dcr_client(client)
        verifier = secrets.token_urlsafe(48)
        challenge = mcp_oauth.compute_pkce_s256_challenge(verifier)

        auth_resp = client.get(
            "/api/v1/oauth/mcp/authorize",
            params={
                "response_type": "code",
                "client_id": reg["client_id"],
                "redirect_uri": CLAUDE_REDIRECT,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
            follow_redirects=False,
        )
        req_id = parse_qs(urlsplit(auth_resp.headers["location"]).query)["req_id"][0]
        approve = client.post(
            f"/api/v1/oauth/mcp/consent/{req_id}", json={"decision": "approve"}
        )
        code = parse_qs(urlsplit(approve.json()["redirect_url"]).query)["code"][0]

        # 1) Wrong PKCE verifier fails WITHOUT consuming the code.
        bad_pkce = client.post(
            "/api/v1/oauth/mcp/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": reg["client_id"],
                "redirect_uri": CLAUDE_REDIRECT,
                "code_verifier": "wrong-" + "x" * 44,
            },
        )
        assert bad_pkce.status_code == 400

        # 2) Valid PKCE exchange succeeds once!
        good_exch = client.post(
            "/api/v1/oauth/mcp/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": reg["client_id"],
                "redirect_uri": CLAUDE_REDIRECT,
                "code_verifier": verifier,
            },
        )
        assert good_exch.status_code == 200
        at = good_exch.json()["access_token"]
        rt = good_exch.json().get("refresh_token")
        claims = jwt.decode(at, options={"verify_signature": False})
        grant_id = claims["sid"]
        aid = claims["aid"]
        assert (
            _mcp_post(
                client,
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                access_token=at,
            ).status_code
            == 200
        )

        # 3) Replaying the already-redeemed code hits replay marker -> revokes ONLY this authorization!
        replay = client.post(
            "/api/v1/oauth/mcp/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": reg["client_id"],
                "redirect_uri": CLAUDE_REDIRECT,
                "code_verifier": verifier,
            },
        )
        assert replay.status_code == 400
        assert db.grants[grant_id]["revoked_at"] is None
        assert mcp_oauth._authz_revoked_cache_key(aid) in store.data
        assert (
            _mcp_post(
                client,
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                access_token=at,
            ).status_code
            == 401
        )
        if rt:
            assert (
                client.post(
                    "/api/v1/oauth/mcp/token",
                    data={
                        "grant_type": "refresh_token",
                        "refresh_token": rt,
                        "client_id": reg["client_id"],
                    },
                ).status_code
                == 400
            )

    def test_concurrent_redemption_window_still_takes_replay_revoke_path(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """First read sees no replay marker, then the code is gone: the re-read marker revokes this authorization."""
        client, db, store, _, _ = _wire_gateway_test_env(monkeypatch)
        reg = _register_dcr_client(client)
        verifier = secrets.token_urlsafe(48)
        challenge = mcp_oauth.compute_pkce_s256_challenge(verifier)
        auth_resp = client.get(
            "/api/v1/oauth/mcp/authorize",
            params={
                "response_type": "code",
                "client_id": reg["client_id"],
                "redirect_uri": CLAUDE_REDIRECT,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
            follow_redirects=False,
        )
        req_id = parse_qs(urlsplit(auth_resp.headers["location"]).query)["req_id"][0]
        approve = client.post(f"/api/v1/oauth/mcp/consent/{req_id}", json={"decision": "approve"})
        code = parse_qs(urlsplit(approve.json()["redirect_url"]).query)["code"][0]
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "client_id": reg["client_id"],
            "redirect_uri": CLAUDE_REDIRECT,
            "code_verifier": verifier,
        }
        first = client.post("/api/v1/oauth/mcp/token", data=form)
        assert first.status_code == 200
        first_at = first.json()["access_token"]
        first_rt = first.json().get("refresh_token")
        claims = jwt.decode(first_at, options={"verify_signature": False})
        grant_id = claims["sid"]
        aid = claims["aid"]

        # Interleave: the legitimate request's first marker read happened before the
        # attacker's redemption, so it saw nothing; by the code read the code is gone.
        real_get = mcp_oauth._redis_get_json
        used_key = mcp_oauth._code_used_cache_key(code)
        hidden = {"done": False}

        async def _racy_get(key: str) -> Any:
            if key == used_key and not hidden["done"]:
                hidden["done"] = True
                return None
            return await real_get(key)

        monkeypatch.setattr(mcp_oauth, "_redis_get_json", _racy_get)
        second = client.post("/api/v1/oauth/mcp/token", data=form)
        assert second.status_code == 400
        assert hidden["done"] is True
        assert db.grants[grant_id]["revoked_at"] is None
        assert mcp_oauth._authz_revoked_cache_key(aid) in store.data
        assert (
            _mcp_post(
                client,
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                access_token=first_at,
            ).status_code
            == 401
        )
        if first_rt:
            assert (
                client.post(
                    "/api/v1/oauth/mcp/token",
                    data={
                        "grant_type": "refresh_token",
                        "refresh_token": first_rt,
                        "client_id": reg["client_id"],
                    },
                ).status_code
                == 400
            )

    def test_non_ascii_redirect_uri_compares_without_error(self) -> None:
        verifier = secrets.token_urlsafe(48)
        marker = {
            "grant_id": "g1",
            "client_id": "c1",
            "redirect_uri": "https://例子.example/回调",
            "code_challenge": mcp_oauth.compute_pkce_s256_challenge(verifier),
            "code_challenge_method": "S256",
        }
        assert mcp_oauth._replay_marker_matches_request(
            marker, client_id="c1", redirect_uri="https://例子.example/回调", code_verifier=verifier
        )
        assert not mcp_oauth._replay_marker_matches_request(
            marker, client_id="c1", redirect_uri="https://例子.example/回调 ", code_verifier=verifier
        )

    def test_disconnect_tombstone_double_read_guard_and_fail_loud_cache_error(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client, db, store, _, _ = _wire_gateway_test_env(monkeypatch)
        flow = _run_pkce_flow(client)
        at = flow["token_data"]["access_token"]
        grant_id = jwt.decode(at, options={"verify_signature": False})["sid"]

        # Simulate concurrent revoke between DB read #1 and double-read #2 inside verify_mcp_grant_active.
        calls = 0
        orig_get = db.get_grant

        async def _racing_get_grant(gid: str) -> dict[str, Any] | None:
            nonlocal calls
            calls += 1
            if calls == 2:
                # Grant was revoked concurrently before cache write!
                db.grants[gid]["revoked_at"] = datetime.now(timezone.utc)
            return await orig_get(gid)

        monkeypatch.setattr(
            mcp_oauth,
            "_db_get_grant",
            create_autospec(_REAL_DB_GET_GRANT, side_effect=_racing_get_grant),
        )
        active, reason, _ = asyncio.run(
            mcp_oauth.verify_mcp_grant_active("ext-user-001", grant_id)
        )
        assert active is False
        assert reason == "grant_revoked"
        assert mcp_oauth._grant_cache_key(grant_id) not in store.data

        # Restore normal _db_get_grant for the rest of the test.
        monkeypatch.setattr(
            mcp_oauth,
            "_db_get_grant",
            create_autospec(_REAL_DB_GET_GRANT, side_effect=orig_get),
        )

        # Reset grant active and test Redis failure during DELETE returns 503 (never swallowed!).
        db.grants[grant_id]["revoked_at"] = None
        store.fail_deletes = True
        fail_del = client.delete(f"/api/v1/dalton/integrations/mcp-grants/{grant_id}")
        assert fail_del.status_code == 503

        # Once Redis recovers, retry DELETE succeeds, writes tombstone, and token returns 401!
        store.fail_deletes = False
        ok_del = client.delete(f"/api/v1/dalton/integrations/mcp-grants/{grant_id}")
        assert ok_del.status_code == 200
        assert mcp_oauth._grant_revoked_cache_key(grant_id) in store.data
        assert (
            _mcp_post(
                client,
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                access_token=at,
            ).status_code
            == 401
        )

    def test_revoke_endpoint_verifies_client_auth_ownership_and_storage_errors(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client, _, store, _, _ = _wire_gateway_test_env(monkeypatch)
        client_a = _register_dcr_client(
            client,
            client_name="ClientA",
            redirect_uris=[CLAUDE_REDIRECT],
            auth_method="client_secret_post",
        )
        client_b = _register_dcr_client(
            client,
            client_name="ClientB",
            redirect_uris=[GENERIC_CLIENT_REDIRECT],
            auth_method="none",
        )
        flow_a = _run_pkce_flow(client, registered_client=client_a, redirect_uri=CLAUDE_REDIRECT)
        at_a = flow_a["token_data"]["access_token"]
        rt_a = flow_a["token_data"]["refresh_token"]

        # 1) Confidential client without secret -> 401.
        no_secret = client.post(
            "/api/v1/oauth/mcp/revoke",
            data={"token": rt_a, "client_id": client_a["client_id"]},
        )
        assert no_secret.status_code == 401

        # 2) Client B tries to revoke Client A's token -> 403, Client A stays active!
        cross_client = client.post(
            "/api/v1/oauth/mcp/revoke",
            data={"token": rt_a, "client_id": client_b["client_id"]},
        )
        assert cross_client.status_code == 403
        assert (
            _mcp_post(
                client,
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                access_token=at_a,
            ).status_code
            == 200
        )

        # 3) Storage failure during revoke returns 503 (never pretends 200!).
        store.fail_writes = True
        fail_rev = client.post(
            "/api/v1/oauth/mcp/revoke",
            data={
                "token": rt_a,
                "client_id": client_a["client_id"],
                "client_secret": client_a["client_secret"],
            },
        )
        assert fail_rev.status_code == 503

        # 4) Once storage recovers, Client A's revoke succeeds and invalidates at_a.
        store.fail_writes = False
        ok_rev = client.post(
            "/api/v1/oauth/mcp/revoke",
            data={
                "token": rt_a,
                "client_id": client_a["client_id"],
                "client_secret": client_a["client_secret"],
            },
        )
        assert ok_rev.status_code == 200
        assert (
            _mcp_post(
                client,
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                access_token=at_a,
            ).status_code
            == 401
        )


# ---------------------------------------------------------------------------
# 7. Item 2: CIMD SSRF via egress_guard, 6to4/NAT64, identity, rate/concurrency, cheap-first
# ---------------------------------------------------------------------------


class TestCimdAntiSsrfHardening:
    @pytest.mark.parametrize(
        "bad_url",
        [
            "http://client.example/oauth/client.json",
            "https://localhost/oauth/client.json",
            "https://foo.localhost/oauth/client.json",
            "https://service.internal/oauth/client.json",
            "https://printer.local/oauth/client.json",
            "https://127.0.0.1/oauth/client.json",
            "https://10.0.0.1/oauth/client.json",
            "https://169.254.169.254/latest/meta-data",
            "https://172.16.5.4/oauth/client.json",
            "https://192.168.1.1/oauth/client.json",
            "https://[::1]/oauth/client.json",
            "https://[::ffff:127.0.0.1]/oauth/client.json",
            "https://[2002:0a00:0001::1]/oauth/client.json",  # 6to4 embedding 10.0.0.1
            "https://[2002:7f00:0001::1]/oauth/client.json",  # 6to4 embedding 127.0.0.1
            "https://[64:ff9b::10.0.0.1]/oauth/client.json",  # NAT64 embedding 10.0.0.1
            "https://[64:ff9b::127.0.0.1]/oauth/client.json",  # NAT64 embedding 127.0.0.1
            "https://client.example:8443/oauth/client.json",
            "https://user:pass@client.example/oauth/client.json",
        ],
    )
    def test_cimd_rejects_internal_6to4_nat64_and_http_before_network(
        self,
        bad_url: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        http_guard = create_autospec(
            httpx.AsyncClient,
            side_effect=AssertionError("Must not perform HTTP fetch for blocked CIMD URL"),
        )
        monkeypatch.setattr(httpx, "AsyncClient", http_guard)
        with pytest.raises(ValueError):
            asyncio.run(mcp_oauth.fetch_cimd_metadata(bad_url))
        http_guard.assert_not_called()

    def test_cimd_uses_pinned_ip_sni_host_trust_env_false_identity_and_hides_status_code(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        cache, store = _make_fake_cache_client()
        monkeypatch.setattr(
            mcp_oauth,
            "get_cache_client",
            create_autospec(mcp_oauth.get_cache_client, return_value=cache),
        )
        pinned = egress_guard.PinnedTarget(
            url="https://93.184.216.34/oauth/client.json",
            host="client.example.org",
            ip="93.184.216.34",
            authority="client.example.org",
        )
        monkeypatch.setattr(
            mcp_oauth,
            "pin_public_url",
            create_autospec(egress_guard.pin_public_url, return_value=pinned),
        )

        captured_client_kwargs: dict[str, Any] = {}
        captured_stream_args: dict[str, Any] = {}

        class _FakeStreamResp:
            def __init__(self, status: int, headers: dict[str, str], body: bytes) -> None:
                self.status_code = status
                self.headers = headers
                self._body = body

            async def __aenter__(self) -> _FakeStreamResp:
                return self

            async def __aexit__(self, *args: Any) -> None:
                return None

            async def aiter_raw(self):
                yield self._body

        valid_doc = json.dumps(
            {
                "client_id": "https://client.example.org/oauth/client.json",
                "client_name": "Example Client",
                "redirect_uris": ["https://client.example.org/cb"],
                "token_endpoint_auth_method": "none",
            }
        ).encode("utf-8")

        def _make_client_factory(resp: _FakeStreamResp):
            def _factory(*args: Any, **kwargs: Any):
                captured_client_kwargs.clear()
                captured_client_kwargs.update(kwargs)
                fake = create_autospec(_REAL_HTTPX_ASYNC_CLIENT, instance=True)
                fake.__aenter__.return_value = fake
                fake.__aexit__.return_value = None

                def _stream(method: str, url: str, **skw: Any):
                    captured_stream_args.clear()
                    captured_stream_args.update({"method": method, "url": url, **skw})
                    return resp

                fake.stream.side_effect = _stream
                return fake

            return create_autospec(_REAL_HTTPX_ASYNC_CLIENT, side_effect=_factory)

        # 1) Valid fetch verifies pinned IP URL, Host, SNI, Accept-Encoding: identity, trust_env=False, no redirects.
        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            _make_client_factory(_FakeStreamResp(200, {"content-type": "application/json"}, valid_doc)),
        )
        meta = asyncio.run(
            mcp_oauth.fetch_cimd_metadata("https://client.example.org/oauth/client.json")
        )
        assert meta["client_name"] == "Example Client"
        assert captured_client_kwargs["trust_env"] is False
        assert captured_client_kwargs["follow_redirects"] is False
        assert captured_stream_args["url"] == "https://93.184.216.34/oauth/client.json"
        assert captured_stream_args["headers"]["Host"] == "client.example.org"
        assert captured_stream_args["headers"]["Accept-Encoding"] == "identity"
        assert captured_stream_args["extensions"] == {"sni_hostname": "client.example.org"}

        # 2) Compressed response refused BEFORE decompression!
        store.data.clear()
        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            _make_client_factory(
                _FakeStreamResp(200, {"content-encoding": "gzip"}, b"\x1f\x8bcompressed")
            ),
        )
        with pytest.raises(ValueError, match="compressed"):
            asyncio.run(
                mcp_oauth.fetch_cimd_metadata("https://client.example.org/oauth/client.json")
            )

        # 3) Oversized raw body (> 64 KiB) rejected before JSON parsing!
        store.data.clear()
        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            _make_client_factory(
                _FakeStreamResp(200, {}, b"x" * (mcp_oauth.CIMD_MAX_RESPONSE_BYTES + 16))
            ),
        )
        with pytest.raises(ValueError, match="maximum size"):
            asyncio.run(
                mcp_oauth.fetch_cimd_metadata("https://client.example.org/oauth/client.json")
            )

        # 4) Non-200 upstream error NEVER leaks internal HTTP status code in error message.
        store.data.clear()
        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            _make_client_factory(_FakeStreamResp(502, {}, b"bad gateway")),
        )
        with pytest.raises(ValueError) as exc_info:
            asyncio.run(
                mcp_oauth.fetch_cimd_metadata("https://client.example.org/oauth/client.json")
            )
        assert "502" not in str(exc_info.value)

        # 5) DNS-resolved NAT64 / 6to4 embedding private IPv4 is rejected before HTTP fetch.
        store.data.clear()
        http_guard = create_autospec(
            _REAL_HTTPX_ASYNC_CLIENT,
            side_effect=AssertionError("Must not call HTTP when DNS resolves to NAT64/6to4 private"),
        )
        monkeypatch.setattr(httpx, "AsyncClient", http_guard)
        for bad_ip in ("64:ff9b::10.0.0.1", "2002:0a00:0001::1"):
            monkeypatch.setattr(
                mcp_oauth,
                "pin_public_url",
                create_autospec(
                    egress_guard.pin_public_url,
                    return_value=egress_guard.PinnedTarget(
                        url=f"https://[{bad_ip}]/oauth/client.json",
                        host="client.example.org",
                        ip=bad_ip,
                        authority="client.example.org",
                    ),
                ),
            )
            with pytest.raises(ValueError, match="non-public"):
                asyncio.run(
                    mcp_oauth.fetch_cimd_metadata("https://client.example.org/oauth/client.json")
                )
        http_guard.assert_not_called()

        # 6) Single overall deadline covers slow DNS resolution as well as HTTP fetch.
        store.data.clear()
        monkeypatch.setattr(mcp_oauth, "CIMD_FETCH_TIMEOUT_SECONDS", 0.05)

        async def _slow_dns(*args: Any, **kwargs: Any):
            await asyncio.sleep(0.3)
            return pinned

        monkeypatch.setattr(
            mcp_oauth,
            "pin_public_url",
            create_autospec(egress_guard.pin_public_url, side_effect=_slow_dns),
        )
        with pytest.raises(ValueError, match="timed out"):
            asyncio.run(
                mcp_oauth.fetch_cimd_metadata("https://client.example.org/oauth/client.json")
            )

    def test_cimd_per_ip_rate_limit_concurrency_cap_and_cheap_validation_before_network(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client, _, _, _, _ = _wire_gateway_test_env(monkeypatch)
        cimd_spy = create_autospec(
            mcp_oauth.fetch_cimd_metadata,
            side_effect=AssertionError("Must not call CIMD network before cheap validation passes"),
        )
        monkeypatch.setattr(mcp_oauth, "fetch_cimd_metadata", cimd_spy)

        # Bad PKCE method (plain) must fail cheaply BEFORE calling fetch_cimd_metadata.
        bad_pkce = client.get(
            "/api/v1/oauth/mcp/authorize",
            params={
                "response_type": "code",
                "client_id": "https://client.example.org/oauth/client.json",
                "redirect_uri": "https://client.example.org/cb",
                "code_challenge": "a" * 48,
                "code_challenge_method": "plain",
            },
            follow_redirects=False,
        )
        assert bad_pkce.status_code == 400
        cimd_spy.assert_not_called()

        # Restore real fetch_cimd_metadata to test concurrency cap and per-IP rate limit.
        monkeypatch.setattr(mcp_oauth, "fetch_cimd_metadata", _REAL_FETCH_CIMD_METADATA)

        # Global concurrency cap rejects when saturated.
        monkeypatch.setattr(mcp_oauth, "_cimd_inflight_count", mcp_oauth.CIMD_MAX_CONCURRENCY)
        with pytest.raises(mcp_oauth.CimdRateLimitError) as exc_conc:
            asyncio.run(
                mcp_oauth.fetch_cimd_metadata(
                    "https://client.example.org/oauth/client.json",
                    caller_ip="203.0.113.10",
                )
            )
        assert exc_conc.value.status_code == 503
        monkeypatch.setattr(mcp_oauth, "_cimd_inflight_count", 0)

        # Per-IP rate limit triggers 429 after CIMD_RATE_LIMIT_PER_MINUTE calls.
        monkeypatch.setattr(mcp_oauth, "CIMD_RATE_LIMIT_PER_MINUTE", 1)
        monkeypatch.setattr(
            mcp_oauth,
            "pin_public_url",
            create_autospec(
                egress_guard.pin_public_url,
                side_effect=egress_guard.EgressBlockedError("blocked"),
            ),
        )
        with pytest.raises(ValueError):
            asyncio.run(
                mcp_oauth.fetch_cimd_metadata(
                    "https://client.example.org/oauth/client.json",
                    caller_ip="203.0.113.99",
                )
            )
        with pytest.raises(mcp_oauth.CimdRateLimitError) as exc_rl:
            asyncio.run(
                mcp_oauth.fetch_cimd_metadata(
                    "https://client.example.org/oauth/client.json",
                    caller_ip="203.0.113.99",
                )
            )
        assert exc_rl.value.status_code == 429


# ---------------------------------------------------------------------------
# 8. Item 12: DCR Abuse Protection (Body Size Cap, Metadata Limits, Global Budget)
# ---------------------------------------------------------------------------


class TestDcrAbuseProtection:
    def test_dcr_rejects_oversized_body_too_many_redirects_and_global_budget(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client, _, store, _, _ = _wire_gateway_test_env(monkeypatch)

        # Oversized body (> 16 KiB) rejected with 413 before JSON parse.
        oversized = client.post(
            "/api/v1/oauth/mcp/register",
            content=b"{" + b" " * (mcp_oauth.DCR_MAX_BODY_BYTES + 128) + b"}",
            headers={"Content-Type": "application/json"},
        )
        assert oversized.status_code == 413

        # Too many redirect URIs rejected.
        many_uris = [f"https://c{i}.example.org/cb" for i in range(mcp_oauth.DCR_MAX_REDIRECT_URIS + 1)]
        too_many = client.post(
            "/api/v1/oauth/mcp/register",
            json={"client_name": "Many", "redirect_uris": many_uris},
        )
        assert too_many.status_code == 400

        # Global registration budget enforced across distinct IPs (only AFTER metadata validation passes).
        store.data.clear()
        monkeypatch.setattr(mcp_oauth, "DCR_GLOBAL_RATE_LIMIT_PER_HOUR", 2)
        ips = iter(["198.51.100.1", "198.51.100.2", "198.51.100.3", "198.51.100.4"])
        monkeypatch.setattr(
            mcp_oauth,
            "extract_client_ip",
            create_autospec(_REAL_EXTRACT_CLIENT_IP, side_effect=lambda _req: next(ips)),
        )
        # Malformed request from IP #1 MUST NOT consume global budget!
        bad_meta = client.post(
            "/api/v1/oauth/mcp/register",
            json={"client_name": "Bad", "redirect_uris": ["http://example.com/cb"]},
        )
        assert bad_meta.status_code == 400
        assert _register_dcr_client(client, client_name="C1")["client_id"]
        assert _register_dcr_client(client, client_name="C2")["client_id"]
        third = client.post(
            "/api/v1/oauth/mcp/register",
            json={"client_name": "C3", "redirect_uris": [CLAUDE_REDIRECT]},
        )
        assert third.status_code == 429


# ---------------------------------------------------------------------------
# 9. Items 10, 11, 12, 13, 14: Caddyfiles, private_query req_id redaction, sandbox env blocklist
# ---------------------------------------------------------------------------


class TestCaddyPrivateQueryAndSandboxEnv:
    def test_both_caddyfiles_proxy_mcp_and_well_known_strip_headers_and_set_consent_csp(
        self,
    ) -> None:
        for rel in ("deploy/dalton/Caddyfile", "deploy/standalone/Caddyfile"):
            text = (REPO_ROOT / rel).read_text(encoding="utf-8")
            assert "@backend_routes path /api/* /ws/* /mcp /mcp/ /.well-known/oauth-*" in text, rel
            assert 'Content-Security-Policy "frame-ancestors \'none\'"' in text, rel
            # Item 12: both Caddyfiles strip Authorization and Cookie headers from access logs.
            assert "request>headers>Authorization delete" in text, rel
            assert "request>headers>Cookie delete" in text, rel
            # Item 10: consent page CSP covers trailing slash and subpaths.
            csp_match = re.search(r"@mcp_consent_page path_regexp mcp_consent_page (\S+)", text)
            assert csp_match is not None, rel
            csp_re = re.compile(csp_match.group(1))
            for consent_path in (
                "/oauth/mcp/consent",
                "/oauth/mcp/consent/",
                "//oauth/mcp/consent/",
                "/oauth/mcp/consent/sub",
                "/OAUTH/MCP/CONSENT/",
            ):
                assert csp_re.search(consent_path), f"{rel} CSP must cover {consent_path}"
            assert not csp_re.search("/oauth/mcp/other")

            # Item 11: path-based req_id redaction in Caddy single-layer regexp (incl. percent-encoded params).
            uri_match = re.search(
                r"request>uri regexp `([^`]+)` `\$\{1\}\$\{2\}REDACTED`", text
            )
            ref_match = re.search(
                r"request>headers>Referer regexp `([^`]+)` `\$\{1\}\$\{2\}REDACTED`", text
            )
            assert uri_match is not None and ref_match is not None, rel
            uri_re = re.compile(uri_match.group(1))
            ref_re = re.compile(ref_match.group(1))
            for raw_uri, secret in (
                ("/oauth/mcp/consent?req_id=secretReqId123", "secretReqId123"),
                ("/oauth/mcp/consent?%72eq_id=secretPct456", "secretPct456"),
                ("/oauth/mcp/consent/?req%5Fid=secretPct789&foo=1", "secretPct789"),
                ("/api/v1/oauth/mcp/consent/secretApi001", "secretApi001"),
                ("/api/v1/oauth/mcp/authorize?client_id=x&code_challenge=secretCh002", "secretCh002"),
            ):
                red = uri_re.sub(lambda m: f"{m.group(1) or ''}{m.group(2) or ''}REDACTED", raw_uri)
                assert secret not in red, f"{rel} leaked {secret} in {red}"
                red_ref = ref_re.sub(
                    lambda m: f"{m.group(1) or ''}{m.group(2) or ''}REDACTED",
                    f"https://dalton.example.com{raw_uri}",
                )
                assert secret not in red_ref, f"{rel} Referer leaked {secret} in {red_ref}"

        # Item 3: Dalton compose + Caddyfile wire trusted proxies end-to-end.
        dalton_caddy = (REPO_ROOT / "deploy/dalton/Caddyfile").read_text(encoding="utf-8")
        assert "trusted_proxies static private_ranges" in dalton_caddy
        dalton_compose = (REPO_ROOT / "docker-compose.dalton.yml").read_text(encoding="utf-8")
        assert "DALTON_TRUSTED_PROXIES" in dalton_compose
        assert "DALTON_TRUSTED_PROXY_HOPS" in dalton_compose

    def test_private_query_redacts_req_id_in_access_logs_and_otel_spans(self) -> None:
        flt = AccessLogQueryFilter()

        # 1) Consent HTML query (?req_id=...) stripped in access logs.
        rec1 = logging.LogRecord(
            name="uvicorn.access",
            level=logging.INFO,
            pathname="",
            lineno=0,
            msg='%s - "%s %s HTTP/%s" %d',
            args=("127.0.0.1", "GET", "/oauth/mcp/consent?req_id=secretReq999", "1.1", 200),
            exc_info=None,
        )
        flt.filter(rec1)
        assert "secretReq999" not in str(rec1.args)
        assert rec1.args[2] == "/oauth/mcp/consent"

        # 2) Consent API path (/api/v1/oauth/mcp/consent/<req_id>) folded in access logs.
        rec2 = logging.LogRecord(
            name="uvicorn.access",
            level=logging.INFO,
            pathname="",
            lineno=0,
            msg='%s - "%s %s HTTP/%s" %d',
            args=("127.0.0.1", "POST", "/api/v1/oauth/mcp/consent/secretReq888", "1.1", 200),
            exc_info=None,
        )
        flt.filter(rec2)
        assert "secretReq888" not in str(rec2.args)
        assert rec2.args[2] == "/api/v1/oauth/mcp/consent/{req_id}"

        # 3) OpenTelemetry span attributes redacted via drop_span_query.
        class _FakeSpan:
            def __init__(self, attrs: dict[str, str]) -> None:
                self.attributes = dict(attrs)

            def is_recording(self) -> bool:
                return True

            def set_attribute(self, key: str, value: Any) -> None:
                self.attributes[key] = value

        span_q = _FakeSpan(
            {
                "http.target": "/oauth/mcp/consent?req_id=spanSecret1",
                "url.query": "req_id=spanSecret1",
            }
        )
        drop_span_query(
            span_q,
            {"path": "/oauth/mcp/consent", "query_string": b"req_id=spanSecret1"},
        )
        assert "spanSecret1" not in span_q.attributes["http.target"]
        assert span_q.attributes["url.query"] == ""

        span_p = _FakeSpan({"url.path": "/api/v1/oauth/mcp/consent/spanSecret2"})
        drop_span_query(
            span_p,
            {"path": "/api/v1/oauth/mcp/consent/spanSecret2", "query_string": b""},
        )
        assert "spanSecret2" not in span_p.attributes["url.path"]
        assert span_p.attributes["url.path"] == "/api/v1/oauth/mcp/consent/{req_id}"

    def test_signing_private_key_blocked_from_sandbox_env(self) -> None:
        assert dalton_settings.is_server_only_credential_env_name(
            "DALTON_MCP_OAUTH_PRIVATE_KEY_PEM"
        )
        sanitized = dalton_settings.sanitize_sandbox_env_vars(
            {
                "DALTON_MCP_OAUTH_PRIVATE_KEY_PEM": "-----BEGIN PRIVATE KEY-----\nsecret",
                "SAFE_PUBLIC_VAR": "ok",
            }
        )
        assert "DALTON_MCP_OAUTH_PRIVATE_KEY_PEM" not in sanitized
        assert sanitized["SAFE_PUBLIC_VAR"] == "ok"


# ---------------------------------------------------------------------------
# 10. Round 3 Security Hardening Tests (Items 1-14)
# ---------------------------------------------------------------------------


def _extract_pg_dbname_for_test(dsn: str) -> str:
    raw = str(dsn or "").strip()
    if not raw:
        return ""
    try:
        from psycopg.conninfo import conninfo_to_dict

        return str(conninfo_to_dict(raw).get("dbname") or "").strip()
    except Exception:
        return ""


def _resolve_safe_test_pg_dsn() -> str | None:
    """Return explicit DALTON_TEST_PG_DSN ONLY when psycopg-resolved dbname ends with '_test'."""
    dsn = os.environ.get("DALTON_TEST_PG_DSN", "").strip()
    if not dsn:
        return None
    dbname = _extract_pg_dbname_for_test(dsn)
    if not dbname or not dbname.endswith("_test"):
        return None
    return dsn


class TestRound3SecurityHardening:
    def test_item1_db_flows_use_explicit_transaction_and_pass_conn_to_member_check(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """All lock-holding DB flows enter conn.transaction() and pass the same conn to member check."""
        txn_entries: list[str] = []
        executed_sql: list[str] = []
        fetch_queue: list[dict[str, Any] | None] = []

        def _make_conn(label: str) -> Any:
            conn = create_autospec(psycopg.AsyncConnection, instance=True)
            cur = create_autospec(psycopg.AsyncCursor, instance=True)

            async def _exec(sql: str, params: Any = None) -> None:
                executed_sql.append(sql)

            async def _fetchone() -> dict[str, Any] | None:
                return fetch_queue.pop(0) if fetch_queue else None

            cur.execute.side_effect = _exec
            cur.fetchone.side_effect = _fetchone

            @asynccontextmanager
            async def _cursor_cm(**kwargs: Any):
                yield cur

            @asynccontextmanager
            async def _txn_cm():
                txn_entries.append(label)
                yield

            conn.cursor.side_effect = _cursor_cm
            conn.transaction.side_effect = _txn_cm
            return conn

        cache, _ = _make_fake_cache_client()
        monkeypatch.setattr(
            mcp_oauth,
            "get_cache_client",
            create_autospec(mcp_oauth.get_cache_client, return_value=cache),
        )

        # 1) _db_upsert_active_grant uses conn.transaction().
        grant_id = str(uuid4())
        fetch_queue[:] = [
            {"id": grant_id, "scopes": ["agent:read", "agent:run"], "resource": MCP_RESOURCE_URL, "version": 1},
            {"version": 2},
        ]
        conn_upsert = _make_conn("upsert")

        @asynccontextmanager
        async def _get_upsert():
            yield conn_upsert

        monkeypatch.setattr(mcp_oauth, "get_db_connection", _get_upsert)
        gid, changed, ver = asyncio.run(
            _REAL_DB_UPSERT_ACTIVE_GRANT(
                user_id="u1",
                client_id="c1",
                client_name="Client",
                scopes=["agent:read"],
                resource=MCP_RESOURCE_URL,
            )
        )
        assert gid == grant_id and changed is True and ver == 2
        assert "upsert" in txn_entries

        # 2) revoke_mcp_grant uses conn.transaction() and bumps version.
        fetch_queue[:] = [{"id": grant_id, "version": 3}]
        conn_revoke = _make_conn("revoke")

        @asynccontextmanager
        async def _get_revoke():
            yield conn_revoke

        monkeypatch.setattr(mcp_oauth, "get_db_connection", _get_revoke)
        assert asyncio.run(_REAL_REVOKE_MCP_GRANT(grant_id, reason="user_revoked")) is True
        assert "revoke" in txn_entries

        # 2b) _db_revoke_authorization_refresh_tokens uses conn.transaction() and locks grant BEFORE updating RTs.
        authz_id = str(uuid4())
        executed_sql.clear()
        fetch_queue[:] = [{"id": grant_id}]
        conn_revoke_authz = _make_conn("revoke_authz")

        @asynccontextmanager
        async def _get_revoke_authz(conn: Any = None):
            yield conn_revoke_authz

        monkeypatch.setattr(
            mcp_oauth,
            "get_db_connection",
            create_autospec(_REAL_GET_DB_CONNECTION, side_effect=_get_revoke_authz),
        )
        assert asyncio.run(
            _REAL_DB_REVOKE_AUTHORIZATION_REFRESH_TOKENS(grant_id, authz_id)
        ) is True
        assert "revoke_authz" in txn_entries
        authz_grant_lock = next(
            i for i, q in enumerate(executed_sql)
            if "FROM dalton_mcp_oauth_grants" in q and "FOR UPDATE" in q
        )
        authz_rt_update = next(
            i for i, q in enumerate(executed_sql)
            if "UPDATE dalton_mcp_oauth_refresh_tokens" in q
            and "authorization_id = %s" in q
        )
        assert authz_grant_lock < authz_rt_update

        # 3) _db_create_refresh_token locks grant inside conn.transaction() and refuses version mismatch.
        fetch_queue[:] = [
            {"id": grant_id, "scopes": ["agent:read", "offline_access"], "resource": MCP_RESOURCE_URL, "version": 5, "revoked_at": None},
        ]
        conn_rt = _make_conn("create_rt")

        @asynccontextmanager
        async def _get_rt():
            yield conn_rt

        monkeypatch.setattr(mcp_oauth, "get_db_connection", _get_rt)
        with pytest.raises(mcp_oauth.GrantVersionMismatchError):
            asyncio.run(
                _REAL_DB_CREATE_REFRESH_TOKEN(
                    grant_id=grant_id,
                    user_id="u1",
                    client_id="c1",
                    scopes=["agent:read", "offline_access"],
                    resource=MCP_RESOURCE_URL,
                    expected_grant_version=2,
                )
            )
        assert "create_rt" in txn_entries

        # 4) _db_rotate_refresh_token runs inside conn.transaction() and passes txn_conn + authorization_id to pre_commit_check.
        now = datetime.now(timezone.utc)
        executed_sql.clear()
        rot_authz_id = str(uuid4())
        fetch_queue[:] = [
            {"grant_id": grant_id},
            {
                "id": str(uuid4()),
                "grant_id": grant_id,
                "user_id": "u1",
                "client_id": "c1",
                "scopes": ["agent:read", "offline_access"],
                "resource": MCP_RESOURCE_URL,
                "expires_at": now + timedelta(days=10),
                "used_at": None,
                "replaced_by_id": None,
                "revoked_at": None,
                "authorization_id": rot_authz_id,
                "grant_revoked_at": None,
                "grant_scopes": ["agent:read", "offline_access"],
                "grant_version": 5,
            }
        ]
        conn_rot = _make_conn("rotate")

        @asynccontextmanager
        async def _get_rot():
            yield conn_rot

        monkeypatch.setattr(mcp_oauth, "get_db_connection", _get_rot)
        seen_conn: list[Any] = []
        seen_aid: list[str | None] = []

        async def _pre(
            uid: str, gid: str, scopes: list[str], res: str, c: Any, aid: str | None
        ) -> str:
            seen_conn.append(c)
            seen_aid.append(aid)
            return "at-jwt"

        status, info = asyncio.run(
            _REAL_DB_ROTATE_REFRESH_TOKEN(
                raw_token="dl_rt_test",
                client_id="c1",
                expected_resource=MCP_RESOURCE_URL,
                pre_commit_check=_pre,
            )
        )
        assert status == "ok" and info["access_token"] == "at-jwt"
        assert "rotate" in txn_entries
        assert seen_conn == [conn_rot]
        assert seen_aid == [rot_authz_id]
        # Lock order matches revoke / scope narrowing: grant row first, then the refresh token row.
        grant_lock = next(
            i for i, q in enumerate(executed_sql)
            if "FROM dalton_mcp_oauth_grants" in q and "FOR UPDATE" in q
        )
        rt_lock = next(i for i, q in enumerate(executed_sql) if "FOR UPDATE OF rt" in q)
        assert grant_lock < rt_lock
        assert not any("FOR UPDATE OF rt, g" in q for q in executed_sql)
        assert any(
            "INSERT INTO dalton_mcp_oauth_refresh_tokens" in q and "authorization_id" in q
            for q in executed_sql
        )

    @pytest.mark.skipif(
        _resolve_safe_test_pg_dsn() is None,
        reason="Requires explicit DALTON_TEST_PG_DSN whose dbname ends with '_test'",
    )
    def test_item1_concurrent_refresh_rotation_real_postgres(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Real PostgreSQL concurrency test on autocommit=True connections: only 1 of 2 racers wins; 2nd triggers replay revocation."""
        from psycopg.conninfo import conninfo_to_dict, make_conninfo

        dsn = _resolve_safe_test_pg_dsn()
        assert dsn is not None
        schema = f"dalton_mcp_r3_{uuid4().hex[:10]}"

        async def _run() -> None:
            setup_conn = await psycopg.AsyncConnection.connect(dsn, autocommit=True)
            schema_created = False
            try:
                async with setup_conn.cursor() as cur:
                    await cur.execute("SELECT current_database()")
                    row = await cur.fetchone()
                    actual_db = str(row[0] if row else "").strip()
                    if not actual_db.endswith("_test"):
                        raise RuntimeError(f"Refusing DDL against non-*_test DB: {actual_db!r}")
                    await cur.execute(f"CREATE SCHEMA {schema}")
                    schema_created = True
                    await cur.execute(f"SET search_path TO {schema}")
                    await cur.execute(
                        """
                        CREATE TABLE dalton_mcp_oauth_grants (
                            id UUID PRIMARY KEY,
                            user_id VARCHAR(255) NOT NULL,
                            client_id TEXT NOT NULL,
                            client_name TEXT NOT NULL,
                            scopes TEXT[] NOT NULL DEFAULT ARRAY[]::TEXT[],
                            resource TEXT NOT NULL,
                            version BIGINT NOT NULL DEFAULT 1,
                            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                            last_used_at TIMESTAMPTZ NULL,
                            revoked_at TIMESTAMPTZ NULL,
                            revoked_reason VARCHAR(64) NULL
                        );
                        CREATE TABLE dalton_mcp_oauth_refresh_tokens (
                            id UUID PRIMARY KEY,
                            grant_id UUID NOT NULL REFERENCES dalton_mcp_oauth_grants(id) ON DELETE CASCADE,
                            user_id VARCHAR(255) NOT NULL,
                            client_id TEXT NOT NULL,
                            token_hash VARCHAR(64) NOT NULL UNIQUE,
                            scopes TEXT[] NOT NULL DEFAULT ARRAY[]::TEXT[],
                            resource TEXT NOT NULL,
                            expires_at TIMESTAMPTZ NOT NULL,
                            used_at TIMESTAMPTZ NULL,
                            replaced_by_id UUID NULL,
                            revoked_at TIMESTAMPTZ NULL,
                            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                            authorization_id UUID NULL
                        );
                        """
                    )

                info = conninfo_to_dict(dsn)
                existing_opts = str(info.get("options") or "").strip()
                scoped_dsn = make_conninfo(
                    dsn, options=f"{existing_opts} -csearch_path={schema}".strip()
                )
                cache, _ = _make_fake_cache_client()
                monkeypatch.setattr(
                    mcp_oauth,
                    "get_cache_client",
                    create_autospec(mcp_oauth.get_cache_client, return_value=cache),
                )

                @asynccontextmanager
                async def _pg_conn():
                    # Match production pool.py:100 autocommit=True!
                    c = await psycopg.AsyncConnection.connect(scoped_dsn, autocommit=True)
                    try:
                        yield c
                    finally:
                        await c.close()

                monkeypatch.setattr(mcp_oauth, "get_db_connection", _pg_conn)

                gid, _, ver = await _REAL_DB_UPSERT_ACTIVE_GRANT(
                    user_id="pg-user-1",
                    client_id="pg-cli-1",
                    client_name="PG Client",
                    scopes=["agent:read", "offline_access"],
                    resource=MCP_RESOURCE_URL,
                )
                _, raw_rt = await _REAL_DB_CREATE_REFRESH_TOKEN(
                    grant_id=gid,
                    user_id="pg-user-1",
                    client_id="pg-cli-1",
                    scopes=["agent:read", "offline_access"],
                    resource=MCP_RESOURCE_URL,
                    expected_grant_version=ver,
                )

                async def _pre(
                    uid: str, g: str, s: list[str], r: str, c: Any, aid: str | None
                ) -> str:
                    await asyncio.sleep(0.05)
                    return "at-jwt"

                res1, res2 = await asyncio.gather(
                    _REAL_DB_ROTATE_REFRESH_TOKEN(
                        raw_token=raw_rt,
                        client_id="pg-cli-1",
                        expected_resource=MCP_RESOURCE_URL,
                        pre_commit_check=_pre,
                    ),
                    _REAL_DB_ROTATE_REFRESH_TOKEN(
                        raw_token=raw_rt,
                        client_id="pg-cli-1",
                        expected_resource=MCP_RESOURCE_URL,
                        pre_commit_check=_pre,
                    ),
                )
                statuses = sorted([res1[0], res2[0]])
                assert statuses == ["ok", "reused"]

                grant = await _REAL_DB_GET_GRANT(gid)
                assert grant is not None and grant["revoked_at"] is not None
                assert grant["revoked_reason"] == "refresh_token_reuse"
            finally:
                if schema_created:
                    async with setup_conn.cursor() as cur:
                        await cur.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
                await setup_conn.close()

        asyncio.run(_run())

    def test_item2_token_and_revoke_stream_cap_bodies_and_support_standard_form(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Oversized form and JSON bodies on /token & /revoke return 413; standard form succeeds."""
        client, _, _, _, _ = _wire_gateway_test_env(monkeypatch)
        huge_val = "x" * (mcp_oauth.TOKEN_MAX_BODY_BYTES + 256)

        for path in ("/api/v1/oauth/mcp/token", "/api/v1/oauth/mcp/revoke"):
            over_form = client.post(
                path,
                content=f"grant_type=refresh_token&client_id=c1&token={huge_val}".encode("utf-8"),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            assert over_form.status_code == 413, path

            over_json = client.post(
                path,
                content=json.dumps({"client_id": "c1", "token": huge_val}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            assert over_json.status_code == 413, path

        # Standard application/x-www-form-urlencoded works for both /token and /revoke.
        flow = _run_pkce_flow(client, scope="agent:read offline_access")
        rt = flow["token_data"]["refresh_token"]
        rev = client.post(
            "/api/v1/oauth/mcp/revoke",
            data={"client_id": flow["client_id"], "token": rt},
        )
        assert rev.status_code == 200
        assert rev.json()["revoked"] is True

    def test_item3_real_client_ip_buckets_distinct_visitors_behind_trusted_caddy(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Two distinct external clients behind a trusted Caddy proxy land in separate per-IP DCR buckets."""
        client, _, store, _, _ = _wire_gateway_test_env(monkeypatch)
        monkeypatch.setenv("DALTON_TRUSTED_PROXIES", "127.0.0.1,::1,172.16.0.0/12,testclient")
        monkeypatch.setenv("DALTON_TRUSTED_PROXY_HOPS", "1")
        monkeypatch.setattr(mcp_oauth, "DCR_RATE_LIMIT_PER_HOUR", 1)

        # Simulate requests arriving from Caddy container IP 172.18.0.5 with X-Forwarded-For.
        from fastapi import Request as FastAPIRequest
        from src.dalton.auth import sessions as dalton_sessions

        def _extract_as_caddy(req: Any) -> str:
            proxied_req = FastAPIRequest(
                {
                    "type": "http",
                    "method": "POST",
                    "path": "/api/v1/oauth/mcp/register",
                    "headers": list(req.scope.get("headers") or ()),
                    "client": ("172.18.0.5", 12345),
                }
            )
            return dalton_sessions.extract_client_ip(proxied_req)

        monkeypatch.setattr(
            mcp_oauth,
            "extract_client_ip",
            create_autospec(_REAL_EXTRACT_CLIENT_IP, side_effect=_extract_as_caddy),
        )

        # Visitor A (198.51.100.10) sends 1 bad request -> hits its own 1/hr IP limit on 2nd request.
        bad_a = client.post(
            "/api/v1/oauth/mcp/register",
            json={"client_name": "BadA", "redirect_uris": ["http://example.com/cb"]},
            headers={"X-Forwarded-For": "198.51.100.10"},
        )
        assert bad_a.status_code == 400
        blocked_a = client.post(
            "/api/v1/oauth/mcp/register",
            json={"client_name": "A2", "redirect_uris": [CLAUDE_REDIRECT]},
            headers={"X-Forwarded-For": "198.51.100.10"},
        )
        assert blocked_a.status_code == 429

        # Visitor B (203.0.113.20) through the SAME Caddy IP lands in a different bucket and succeeds!
        ok_b = client.post(
            "/api/v1/oauth/mcp/register",
            json={"client_name": "GoodB", "redirect_uris": [CLAUDE_REDIRECT]},
            headers={"X-Forwarded-For": "203.0.113.20"},
        )
        assert ok_b.status_code == 201

        # Negative: untrusted peer attempting to spoof X-Forwarded-For is ignored by extract_client_ip.
        class _UntrustedReq:
            headers = {"x-forwarded-for": "1.2.3.4"}
            client = type("_C", (), {"host": "198.51.100.99"})()

        assert dalton_sessions.extract_client_ip(_UntrustedReq()) == "198.51.100.99"  # type: ignore[arg-type]

    def test_item4_atomic_cache_backfill_blocks_stale_version_and_tombstone(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Atomic Lua backfill refuses to write version 1 when version watermark is 2 or tombstone exists."""
        client, db, store, _, _ = _wire_gateway_test_env(monkeypatch)
        flow = _run_pkce_flow(client, scope="agent:read data:read")
        at = flow["token_data"]["access_token"]
        grant_id = jwt.decode(at, options={"verify_signature": False})["sid"]

        # Simulate version watermark advanced to 2 in Redis while an older reader holds version 1.
        orig_get = db.get_grant
        calls = 0

        async def _stale_then_fresh(gid: str) -> dict[str, Any] | None:
            nonlocal calls
            calls += 1
            row = await orig_get(gid)
            if row is None:
                return None
            if calls <= 2:
                # Concurrent narrow happened right before backfill!
                if calls == 2:
                    db.grants[gid]["version"] = 2
                    db.grants[gid]["scopes"] = ["agent:read"]
                    await mcp_oauth._purge_grant_positive_cache_strict(gid, min_version=2)
                return {**row, "version": 1, "scopes": ["agent:read", "data:read"]}
            return row

        monkeypatch.setattr(
            mcp_oauth,
            "_db_get_grant",
            create_autospec(_REAL_DB_GET_GRANT, side_effect=_stale_then_fresh),
        )
        active, reason, _ = asyncio.run(
            mcp_oauth.verify_mcp_grant_active(
                "ext-user-001", grant_id, token_scopes=("agent:read", "data:read")
            )
        )
        assert active is False
        assert reason == "scope_narrowed"
        assert mcp_oauth._grant_cache_key(grant_id) not in store.data

    def test_item5_stale_auth_code_rejected_after_grant_scope_narrowing(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """An auth code minted under grant version 1 is rejected if grant is narrowed to version 2 before exchange."""
        client, _, _, _, _ = _wire_gateway_test_env(monkeypatch)
        reg = _register_dcr_client(client, client_name="ClientV", redirect_uris=[CLAUDE_REDIRECT])
        verifier1 = secrets.token_urlsafe(48)
        challenge1 = mcp_oauth.compute_pkce_s256_challenge(verifier1)

        # 1) Mint auth code #1 with wide scopes (version 1) without exchanging it yet.
        auth1 = client.get(
            "/api/v1/oauth/mcp/authorize",
            params={
                "response_type": "code",
                "client_id": reg["client_id"],
                "redirect_uri": CLAUDE_REDIRECT,
                "scope": "agent:read data:read agent:run offline_access",
                "code_challenge": challenge1,
                "code_challenge_method": "S256",
            },
            follow_redirects=False,
        )
        req1 = parse_qs(urlsplit(auth1.headers["location"]).query)["req_id"][0]
        app1 = client.post(f"/api/v1/oauth/mcp/consent/{req1}", json={"decision": "approve"})
        code1 = parse_qs(urlsplit(app1.json()["redirect_url"]).query)["code"][0]

        # 2) User re-authorizes with narrowed scope ["agent:read"] -> bumps grant version to 2.
        _run_pkce_flow(
            client,
            registered_client=reg,
            redirect_uri=CLAUDE_REDIRECT,
            scope="agent:read data:read agent:run offline_access",
            approved_scopes=["agent:read"],
        )

        # 3) Attempting to redeem stale code1 MUST fail with invalid_grant!
        stale_exch = client.post(
            "/api/v1/oauth/mcp/token",
            data={
                "grant_type": "authorization_code",
                "code": code1,
                "client_id": reg["client_id"],
                "redirect_uri": CLAUDE_REDIRECT,
                "code_verifier": verifier1,
            },
        )
        assert stale_exch.status_code == 400
        assert stale_exch.json()["error"] == "invalid_grant"

    def test_item6_lua_failure_503_no_fallback_and_unbound_replay_does_not_revoke(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Lua errors return 503 without falling back to getdel; unbound replay does NOT revoke grant; bound replay DOES."""
        client, db, store, _, _ = _wire_gateway_test_env(monkeypatch)
        reg = _register_dcr_client(client)
        verifier = secrets.token_urlsafe(48)
        challenge = mcp_oauth.compute_pkce_s256_challenge(verifier)

        auth_resp = client.get(
            "/api/v1/oauth/mcp/authorize",
            params={
                "response_type": "code",
                "client_id": reg["client_id"],
                "redirect_uri": CLAUDE_REDIRECT,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
            follow_redirects=False,
        )
        req_id = parse_qs(urlsplit(auth_resp.headers["location"]).query)["req_id"][0]
        app_resp = client.post(f"/api/v1/oauth/mcp/consent/{req_id}", json={"decision": "approve"})
        code = parse_qs(urlsplit(app_resp.json()["redirect_url"]).query)["code"][0]

        # 1) Lua eval fails -> 503 retryable, code is NOT consumed via fallback!
        store.fail_eval = True
        r503 = client.post(
            "/api/v1/oauth/mcp/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": reg["client_id"],
                "redirect_uri": CLAUDE_REDIRECT,
                "code_verifier": verifier,
            },
        )
        assert r503.status_code == 503
        assert r503.json()["error"] == "temporarily_unavailable"
        assert mcp_oauth._code_cache_key(code) in store.data

        # 2) Lua recovers -> legitimate exchange succeeds.
        store.fail_eval = False
        r200 = client.post(
            "/api/v1/oauth/mcp/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": reg["client_id"],
                "redirect_uri": CLAUDE_REDIRECT,
                "code_verifier": verifier,
            },
        )
        assert r200.status_code == 200
        at = r200.json()["access_token"]
        rt = r200.json().get("refresh_token")
        claims = jwt.decode(at, options={"verify_signature": False})
        grant_id = claims["sid"]
        aid = claims["aid"]

        # 3) Replay with WRONG code_verifier (unbound attacker) -> 400 invalid_grant, grant and authz stay ACTIVE!
        bad_replay = client.post(
            "/api/v1/oauth/mcp/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": reg["client_id"],
                "redirect_uri": CLAUDE_REDIRECT,
                "code_verifier": "wrong-" + "z" * 44,
            },
        )
        assert bad_replay.status_code == 400
        assert db.grants[grant_id]["revoked_at"] is None
        assert mcp_oauth._authz_revoked_cache_key(aid) not in store.data

        # 4) Replay with MATCHING client_id + redirect_uri + code_verifier -> revokes ONLY this authorization!
        bound_replay = client.post(
            "/api/v1/oauth/mcp/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": reg["client_id"],
                "redirect_uri": CLAUDE_REDIRECT,
                "code_verifier": verifier,
            },
        )
        assert bound_replay.status_code == 400
        assert db.grants[grant_id]["revoked_at"] is None
        assert mcp_oauth._authz_revoked_cache_key(aid) in store.data
        assert (
            _mcp_post(
                client,
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                access_token=at,
            ).status_code
            == 401
        )
        if rt:
            assert (
                client.post(
                    "/api/v1/oauth/mcp/token",
                    data={
                        "grant_type": "refresh_token",
                        "refresh_token": rt,
                        "client_id": reg["client_id"],
                    },
                ).status_code
                == 400
            )

        # 5) Missing/expired code returns 400 without touching any grant.
        expired = client.post(
            "/api/v1/oauth/mcp/token",
            data={
                "grant_type": "authorization_code",
                "code": "dl_ac_nonexistent_code",
                "client_id": reg["client_id"],
                "redirect_uri": CLAUDE_REDIRECT,
                "code_verifier": verifier,
            },
        )
        assert expired.status_code == 400

    def test_item7_rest_rejects_mcp_token_even_when_gateway_capability_disabled(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Disabling DALTON_CAP_MCP_GATEWAY must NOT allow previously minted MCP tokens onto REST."""
        client, _, _, _, _ = _wire_gateway_test_env(monkeypatch, with_rest_routes=True)
        flow = _run_pkce_flow(client, scope="agent:read data:read agent:run workspace:write")
        token = flow["token_data"]["access_token"]

        # Disable the MCP gateway capability!
        monkeypatch.setenv("DALTON_CAP_MCP_GATEWAY", "false")
        assert has_capability(CapabilityId.MCP_GATEWAY) is False

        headers = {"Authorization": f"Bearer {token}"}
        assert client.get("/api/v1/workspaces", headers=headers).status_code == 401
        assert client.post("/api/v1/workspaces", headers=headers).status_code == 401
        assert client.delete("/api/v1/workspaces/ws-1", headers=headers).status_code == 401

    def test_item8_unconditional_6to4_nat64_rejection_and_revoke_validates_fields_before_cimd(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """6to4 & NAT64 are rejected even when embedding PUBLIC IPv4 (literal & DNS); /revoke checks fields before CIMD."""
        client, _, _, _, _ = _wire_gateway_test_env(monkeypatch)
        http_guard = create_autospec(
            _REAL_HTTPX_ASYNC_CLIENT,
            side_effect=AssertionError("Must never issue HTTP request for 6to4/NAT64"),
        )
        monkeypatch.setattr(httpx, "AsyncClient", http_guard)

        # Literal 6to4 / NAT64 embedding PUBLIC IPv4 (93.184.216.34) MUST be rejected!
        for lit_url in (
            "https://[2002:5db8:d822::1]/oauth/client.json",
            "https://[64:ff9b::93.184.216.34]/oauth/client.json",
            "https://[64:ff9b:1::93.184.216.34]/oauth/client.json",
        ):
            with pytest.raises(ValueError):
                asyncio.run(_REAL_FETCH_CIMD_METADATA(lit_url))

        # DNS-resolved 6to4 / NAT64 embedding PUBLIC IPv4 MUST also be rejected!
        for bad_ip in ("2002:5db8:d822::1", "64:ff9b::93.184.216.34", "64:ff9b:1::93.184.216.34"):
            monkeypatch.setattr(
                mcp_oauth,
                "pin_public_url",
                create_autospec(
                    egress_guard.pin_public_url,
                    return_value=egress_guard.PinnedTarget(
                        url=f"https://[{bad_ip}]/oauth/client.json",
                        host="client.example.org",
                        ip=bad_ip,
                        authority="client.example.org",
                    ),
                ),
            )
            with pytest.raises(ValueError, match="non-public"):
                asyncio.run(_REAL_FETCH_CIMD_METADATA("https://client.example.org/oauth/client.json"))
        http_guard.assert_not_called()

        # /revoke MUST reject missing token or missing client_id BEFORE calling fetch_cimd_metadata!
        cimd_spy = create_autospec(
            _REAL_FETCH_CIMD_METADATA,
            side_effect=AssertionError("Must not call CIMD before required fields are validated"),
        )
        monkeypatch.setattr(mcp_oauth, "fetch_cimd_metadata", cimd_spy)

        missing_tok = client.post(
            "/api/v1/oauth/mcp/revoke",
            data={"client_id": "https://client.example.org/oauth/client.json"},
        )
        assert missing_tok.status_code == 400
        assert missing_tok.json()["error"] == "invalid_request"

        missing_cid = client.post(
            "/api/v1/oauth/mcp/revoke",
            data={"token": "dl_rt_something"},
        )
        assert missing_cid.status_code == 400
        assert missing_cid.json()["error"] == "invalid_request"
        cimd_spy.assert_not_called()

    def test_item9_raw_redirect_uri_preserved_without_pydantic_normalization(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """DCR and CIMD preserve raw validated redirect_uri strings (e.g. no added trailing slash) for exact matching."""
        client, _, _, _, _ = _wire_gateway_test_env(monkeypatch)
        raw_uri = "https://client.example.org"

        reg = _register_dcr_client(client, client_name="RawClient", redirect_uris=[raw_uri])
        assert reg["redirect_uris"] == [raw_uri]

        verifier = secrets.token_urlsafe(48)
        challenge = mcp_oauth.compute_pkce_s256_challenge(verifier)

        # Exact raw URI succeeds at /authorize.
        ok_auth = client.get(
            "/api/v1/oauth/mcp/authorize",
            params={
                "response_type": "code",
                "client_id": reg["client_id"],
                "redirect_uri": raw_uri,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
            follow_redirects=False,
        )
        assert ok_auth.status_code == 302

        # Normalized variant with trailing slash MUST be rejected!
        slash_auth = client.get(
            "/api/v1/oauth/mcp/authorize",
            params={
                "response_type": "code",
                "client_id": reg["client_id"],
                "redirect_uri": f"{raw_uri}/",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
            follow_redirects=False,
        )
        assert slash_auth.status_code == 400
        assert slash_auth.json()["error"] == "invalid_redirect_uri"

    def test_item10_consent_csp_middleware_covers_trailing_slash(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """McpConsentCspMiddleware sets frame-ancestors 'none' on both /oauth/mcp/consent and /oauth/mcp/consent/."""
        client, _, _, _, _ = _wire_gateway_test_env(monkeypatch)
        for path in ("/oauth/mcp/consent?req_id=a", "/oauth/mcp/consent/?req_id=a"):
            resp = client.get(path)
            assert resp.status_code == 200
            assert resp.headers.get("content-security-policy") == "frame-ancestors 'none'"
            assert resp.headers.get("x-frame-options") == "DENY"


def test_claude_code_localhost_callback_matches_cimd_registration() -> None:
    """Claude Code's metadata registers http://localhost/callback and sends a dynamic port."""
    registered = ["http://localhost/callback", "http://127.0.0.1/callback"]
    assert mcp_oauth.redirect_uri_matches_registered(
        "http://localhost:50438/callback", registered, allow_loopback_dynamic_port=True
    )
    assert not mcp_oauth.redirect_uri_matches_registered(
        "http://localhost:50438/other", registered, allow_loopback_dynamic_port=True
    )
    assert not mcp_oauth.redirect_uri_matches_registered(
        "http://localhost:50438/callback", registered, allow_loopback_dynamic_port=False
    )
    for bad in ("https://localhost/callback", "http://evil.localhost/callback"):
        with pytest.raises(ValueError):
            mcp_oauth.validate_redirect_uri_syntax(bad)


class TestLane266Hardening:
    """Targeted regression tests for retained lane 266 Caddy log redaction."""

    def test_item2_caddy_log_redaction_matches_percent_encoded_mcp_paths_and_queries(
        self,
    ) -> None:
        """Both production and standalone Caddyfiles redact percent-encoded /mcp and OAuth paths."""
        for rel in ("deploy/dalton/Caddyfile", "deploy/standalone/Caddyfile"):
            text = (REPO_ROOT / rel).read_text(encoding="utf-8")
            uri_patterns = re.findall(
                r"request>uri regexp `([^`]+)` `\$\{1\}\$\{2\}REDACTED`", text
            )
            ref_patterns = re.findall(
                r"request>headers>Referer regexp `([^`]+)` `\$\{1\}\$\{2\}REDACTED`",
                text,
            )
            assert uri_patterns and ref_patterns, rel
            for idx, (u_pat, r_pat) in enumerate(zip(uri_patterns, ref_patterns, strict=True)):
                uri_re = re.compile(u_pat)
                ref_re = re.compile(r_pat)
                for raw_uri, secret in (
                    ("/%6Dcp?token=secretMcp1", "secretMcp1"),
                    ("/%6d%63%70/?session=secretMcp2", "secretMcp2"),
                    ("/./%6Dcp?foo=secretDot3", "secretDot3"),
                    ("/%6fauth/%6dcp/%63onsent?%72eq_id=secretCon4", "secretCon4"),
                    ("/api/v1/oauth/%6dcp/consent/secretPath5", "secretPath5"),
                    ("/api/v1/oauth/mcp/%61uthorize?code_challenge=secretAuth6", "secretAuth6"),
                ):
                    red_u = uri_re.sub(
                        lambda m: f"{m.group(1) or ''}{m.group(2) or ''}REDACTED", raw_uri
                    )
                    assert secret not in red_u, f"{rel}[{idx}] uri leaked {secret} in {red_u}"
                    red_r = ref_re.sub(
                        lambda m: f"{m.group(1) or ''}{m.group(2) or ''}REDACTED",
                        f"https://dalton.example.com{raw_uri}",
                    )
                    assert secret not in red_r, f"{rel}[{idx}] referer leaked {secret} in {red_r}"

                # Non-MCP path without sensitive params must not be over-redacted.
                benign = "/api/v1/mcp-servers?limit=10"
                assert (
                    uri_re.sub(lambda m: f"{m.group(1) or ''}{m.group(2) or ''}REDACTED", benign)
                    == benign
                )


class TestAuthorizationScopedCodeReplayRevocation:
    """Design 1.4 tests: auth-code replay revokes only tokens from that authorization."""

    def test_replay_a_revokes_only_a_leaves_b_and_grant_active(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client, db, store, _, _ = _wire_gateway_test_env(monkeypatch)
        reg = _register_dcr_client(client)
        scope = "agent:read data:read offline_access"

        flow_a = _run_pkce_flow(client, registered_client=reg, scope=scope, state="state-a")
        flow_b = _run_pkce_flow(client, registered_client=reg, scope=scope, state="state-b")

        at_a = flow_a["token_data"]["access_token"]
        rt_a = flow_a["token_data"]["refresh_token"]
        at_b = flow_b["token_data"]["access_token"]
        rt_b = flow_b["token_data"]["refresh_token"]

        claims_a = jwt.decode(at_a, options={"verify_signature": False})
        claims_b = jwt.decode(at_b, options={"verify_signature": False})
        grant_id = claims_a["sid"]
        assert claims_b["sid"] == grant_id
        aid_a = claims_a["aid"]
        aid_b = claims_b["aid"]
        assert aid_a != aid_b

        # Replay A's authorization code.
        replay = client.post(
            "/api/v1/oauth/mcp/token",
            data={
                "grant_type": "authorization_code",
                "code": flow_a["code"],
                "client_id": reg["client_id"],
                "redirect_uri": CLAUDE_REDIRECT,
                "code_verifier": flow_a["code_verifier"],
                "resource": MCP_RESOURCE_URL,
            },
        )
        assert replay.status_code == 400
        assert replay.json()["error"] == "invalid_grant"

        # Grant stays active; A's revocation marker exists with TTL = ACCESS_TOKEN_TTL + leeway.
        assert db.grants[grant_id]["revoked_at"] is None
        rev_key_a = mcp_oauth._authz_revoked_cache_key(aid_a)
        assert rev_key_a in store.data
        _, expires_mono = store.data[rev_key_a]
        assert expires_mono is not None
        remaining = expires_mono - time.monotonic()
        assert mcp_oauth.AUTHZ_REVOKED_TTL_SECONDS - 10 <= remaining <= mcp_oauth.AUTHZ_REVOKED_TTL_SECONDS + 1
        assert mcp_oauth._authz_revoked_cache_key(aid_b) not in store.data

        # A's access token and refresh token are both rejected.
        assert (
            _mcp_post(
                client,
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                access_token=at_a,
            ).status_code
            == 401
        )
        assert (
            client.post(
                "/api/v1/oauth/mcp/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": rt_a,
                    "client_id": reg["client_id"],
                    "resource": MCP_RESOURCE_URL,
                },
            ).status_code
            == 400
        )

        # B's access token still works and B's refresh token rotates cleanly.
        assert (
            _mcp_post(
                client,
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                access_token=at_b,
            ).status_code
            == 200
        )
        rot_b = client.post(
            "/api/v1/oauth/mcp/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": rt_b,
                "client_id": reg["client_id"],
                "resource": MCP_RESOURCE_URL,
            },
        )
        assert rot_b.status_code == 200
        at_b2 = rot_b.json()["access_token"]
        assert jwt.decode(at_b2, options={"verify_signature": False})["aid"] == aid_b
        assert (
            _mcp_post(
                client,
                {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
                access_token=at_b2,
            ).status_code
            == 200
        )

    def test_immediate_replay_revokes_tokens_and_refresh_created_before_consume(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client, db, store, _, _ = _wire_gateway_test_env(monkeypatch)
        order: list[str] = []
        orig_create_rt = db.create_refresh_token
        orig_consume = mcp_oauth._redis_consume_code_and_mark_used

        async def _tracked_create_rt(**kwargs: Any) -> tuple[str, str]:
            order.append("create_refresh_token")
            return await orig_create_rt(**kwargs)

        async def _tracked_consume(*args: Any, **kwargs: Any) -> Any:
            order.append("consume_code_and_mark_used")
            return await orig_consume(*args, **kwargs)

        monkeypatch.setattr(
            mcp_oauth,
            "_db_create_refresh_token",
            create_autospec(_REAL_DB_CREATE_REFRESH_TOKEN, side_effect=_tracked_create_rt),
        )
        monkeypatch.setattr(
            mcp_oauth,
            "_redis_consume_code_and_mark_used",
            create_autospec(orig_consume, side_effect=_tracked_consume),
        )

        flow = _run_pkce_flow(client, scope="agent:read data:read offline_access")
        assert order == ["create_refresh_token", "consume_code_and_mark_used"]

        at = flow["token_data"]["access_token"]
        rt = flow["token_data"]["refresh_token"]
        grant_id = jwt.decode(at, options={"verify_signature": False})["sid"]

        # Immediate replay right after exchange succeeds revokes both AT and RT.
        replay = client.post(
            "/api/v1/oauth/mcp/token",
            data={
                "grant_type": "authorization_code",
                "code": flow["code"],
                "client_id": flow["client_id"],
                "redirect_uri": CLAUDE_REDIRECT,
                "code_verifier": flow["code_verifier"],
                "resource": MCP_RESOURCE_URL,
            },
        )
        assert replay.status_code == 400
        assert db.grants[grant_id]["revoked_at"] is None
        assert (
            _mcp_post(
                client,
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                access_token=at,
            ).status_code
            == 401
        )
        assert (
            client.post(
                "/api/v1/oauth/mcp/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": rt,
                    "client_id": flow["client_id"],
                    "resource": MCP_RESOURCE_URL,
                },
            ).status_code
            == 400
        )

        # If consume returns "missing" (expired between peek and consume), reject cleanly without revoking.
        reg = flow["client"]
        verifier = secrets.token_urlsafe(48)
        challenge = mcp_oauth.compute_pkce_s256_challenge(verifier)
        auth_resp = client.get(
            "/api/v1/oauth/mcp/authorize",
            params={
                "response_type": "code",
                "client_id": reg["client_id"],
                "redirect_uri": CLAUDE_REDIRECT,
                "scope": "agent:read offline_access",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "resource": MCP_RESOURCE_URL,
            },
            follow_redirects=False,
        )
        req_id = parse_qs(urlsplit(auth_resp.headers["location"]).query)["req_id"][0]
        app_resp = client.post(f"/api/v1/oauth/mcp/consent/{req_id}", json={"decision": "approve"})
        exp_code = parse_qs(urlsplit(app_resp.json()["redirect_url"]).query)["code"][0]

        async def _consume_missing(*args: Any, **kwargs: Any) -> Any:
            return ("missing", None)

        monkeypatch.setattr(
            mcp_oauth,
            "_redis_consume_code_and_mark_used",
            create_autospec(orig_consume, side_effect=_consume_missing),
        )
        missing_resp = client.post(
            "/api/v1/oauth/mcp/token",
            data={
                "grant_type": "authorization_code",
                "code": exp_code,
                "client_id": reg["client_id"],
                "redirect_uri": CLAUDE_REDIRECT,
                "code_verifier": verifier,
                "resource": MCP_RESOURCE_URL,
            },
        )
        assert missing_resp.status_code == 400
        assert missing_resp.json()["error"] == "invalid_grant"
        assert db.grants[grant_id]["revoked_at"] is None

    def test_refresh_rotation_propagates_aid_and_replay_revokes_rotated_tokens(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client, db, _, _, _ = _wire_gateway_test_env(monkeypatch)
        reg = _register_dcr_client(client)
        scope = "agent:read data:read offline_access"

        flow_a = _run_pkce_flow(client, registered_client=reg, scope=scope, state="rot-a")
        flow_b = _run_pkce_flow(client, registered_client=reg, scope=scope, state="rot-b")

        at_a1 = flow_a["token_data"]["access_token"]
        rt_a1 = flow_a["token_data"]["refresh_token"]
        aid_a = jwt.decode(at_a1, options={"verify_signature": False})["aid"]
        grant_id = jwt.decode(at_a1, options={"verify_signature": False})["sid"]

        # Rotate A's refresh token before replay happens.
        rot_a = client.post(
            "/api/v1/oauth/mcp/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": rt_a1,
                "client_id": reg["client_id"],
                "resource": MCP_RESOURCE_URL,
            },
        )
        assert rot_a.status_code == 200
        at_a2 = rot_a.json()["access_token"]
        rt_a2 = rot_a.json()["refresh_token"]
        assert jwt.decode(at_a2, options={"verify_signature": False})["aid"] == aid_a
        rt_a2_hash = hashlib.sha256(rt_a2.encode("utf-8")).hexdigest()
        assert db.refresh_tokens[rt_a2_hash]["authorization_id"] == aid_a

        # Replay A's authorization code -> rotated AT and RT both become invalid!
        replay = client.post(
            "/api/v1/oauth/mcp/token",
            data={
                "grant_type": "authorization_code",
                "code": flow_a["code"],
                "client_id": reg["client_id"],
                "redirect_uri": CLAUDE_REDIRECT,
                "code_verifier": flow_a["code_verifier"],
                "resource": MCP_RESOURCE_URL,
            },
        )
        assert replay.status_code == 400
        assert db.grants[grant_id]["revoked_at"] is None
        assert (
            _mcp_post(
                client,
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                access_token=at_a2,
            ).status_code
            == 401
        )
        assert (
            client.post(
                "/api/v1/oauth/mcp/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": rt_a2,
                    "client_id": reg["client_id"],
                    "resource": MCP_RESOURCE_URL,
                },
            ).status_code
            == 400
        )

        # B's tokens remain valid.
        assert (
            _mcp_post(
                client,
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                access_token=flow_b["token_data"]["access_token"],
            ).status_code
            == 200
        )

    def test_legacy_replay_marker_without_authorization_id_falls_back_to_revoke_grant(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client, db, store, _, _ = _wire_gateway_test_env(monkeypatch)
        reg = _register_dcr_client(client)
        scope = "agent:read data:read offline_access"

        flow_a = _run_pkce_flow(client, registered_client=reg, scope=scope, state="leg-a")
        flow_b = _run_pkce_flow(client, registered_client=reg, scope=scope, state="leg-b")
        grant_id = jwt.decode(
            flow_a["token_data"]["access_token"], options={"verify_signature": False}
        )["sid"]

        # Simulate a pre-deploy replay marker that has no authorization_id field.
        used_key = mcp_oauth._code_used_cache_key(flow_a["code"])
        raw_marker, exp = store.data[used_key]
        marker = json.loads(raw_marker.decode("utf-8"))
        marker.pop("authorization_id", None)
        store.data[used_key] = (json.dumps(marker).encode("utf-8"), exp)

        replay = client.post(
            "/api/v1/oauth/mcp/token",
            data={
                "grant_type": "authorization_code",
                "code": flow_a["code"],
                "client_id": reg["client_id"],
                "redirect_uri": CLAUDE_REDIRECT,
                "code_verifier": flow_a["code_verifier"],
                "resource": MCP_RESOURCE_URL,
            },
        )
        assert replay.status_code == 400
        assert db.grants[grant_id]["revoked_at"] is not None
        assert db.grants[grant_id]["revoked_reason"] == "auth_code_reuse"
        assert (
            _mcp_post(
                client,
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                access_token=flow_b["token_data"]["access_token"],
            ).status_code
            == 401
        )

    def test_revoke_authorization_writes_the_key_again_after_the_refresh_tokens_are_revoked(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client, db, store, _, _ = _wire_gateway_test_env(monkeypatch)
        reg = _register_dcr_client(client)
        flow_a = _run_pkce_flow(
            client, registered_client=reg, scope="agent:read data:read offline_access", state="rewrite-a"
        )
        events: list[str] = []
        orig_setex = store.setex

        async def _record_setex(key: str, ttl: int, value: str | bytes) -> bool:
            if key.startswith("dalton:mcp:authz_revoked:"):
                events.append("setex")
            return await orig_setex(key, ttl, value)

        cache = mcp_oauth.get_cache_client()
        assert cache is not None and cache.client is not None
        cache.client.setex.side_effect = _record_setex
        async def _record_db(grant_id: str, authorization_id: str) -> bool:
            events.append("db")
            return await db.revoke_authorization_refresh_tokens(grant_id, authorization_id)

        monkeypatch.setattr(
            mcp_oauth,
            "_db_revoke_authorization_refresh_tokens",
            create_autospec(_record_db, side_effect=_record_db),
        )

        replay = client.post(
            "/api/v1/oauth/mcp/token",
            data={
                "grant_type": "authorization_code",
                "code": flow_a["code"],
                "client_id": reg["client_id"],
                "redirect_uri": CLAUDE_REDIRECT,
                "code_verifier": flow_a["code_verifier"],
                "resource": MCP_RESOURCE_URL,
            },
        )
        assert replay.status_code == 400
        assert events == ["setex", "db", "setex"]

    def test_revoke_authorization_redis_write_failure_falls_back_to_revoke_grant(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client, db, store, _, _ = _wire_gateway_test_env(monkeypatch)
        reg = _register_dcr_client(client)
        scope = "agent:read data:read offline_access"

        flow_a = _run_pkce_flow(client, registered_client=reg, scope=scope, state="rfail-a")
        flow_b = _run_pkce_flow(client, registered_client=reg, scope=scope, state="rfail-b")
        grant_id = jwt.decode(
            flow_a["token_data"]["access_token"], options={"verify_signature": False}
        )["sid"]

        # Fail only the authz_revoked Redis write so fallback revoke_mcp_grant runs end-to-end.
        orig_setex = store.setex

        async def _fail_authz_setex(key: str, ttl: int, value: str | bytes) -> bool:
            if key.startswith("dalton:mcp:authz_revoked:"):
                raise RuntimeError("redis authz_revoked write failed")
            return await orig_setex(key, ttl, value)

        cache = mcp_oauth.get_cache_client()
        assert cache is not None and cache.client is not None
        cache.client.setex.side_effect = _fail_authz_setex

        replay = client.post(
            "/api/v1/oauth/mcp/token",
            data={
                "grant_type": "authorization_code",
                "code": flow_a["code"],
                "client_id": reg["client_id"],
                "redirect_uri": CLAUDE_REDIRECT,
                "code_verifier": flow_a["code_verifier"],
                "resource": MCP_RESOURCE_URL,
            },
        )
        assert replay.status_code == 400
        assert db.grants[grant_id]["revoked_at"] is not None
        assert db.grants[grant_id]["revoked_reason"] == "auth_code_reuse"
        assert (
            _mcp_post(
                client,
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                access_token=flow_b["token_data"]["access_token"],
            ).status_code
            == 401
        )
        assert (
            client.post(
                "/api/v1/oauth/mcp/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": flow_b["token_data"]["refresh_token"],
                    "client_id": reg["client_id"],
                    "resource": MCP_RESOURCE_URL,
                },
            ).status_code
            == 400
        )

    def test_revoke_authorization_db_failure_falls_back_to_revoke_grant(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client, db, _, _, _ = _wire_gateway_test_env(monkeypatch)
        reg = _register_dcr_client(client)
        scope = "agent:read data:read offline_access"
        flow_a = _run_pkce_flow(client, registered_client=reg, scope=scope, state="dbfail-a")
        flow_b = _run_pkce_flow(client, registered_client=reg, scope=scope, state="dbfail-b")
        grant_id = jwt.decode(
            flow_a["token_data"]["access_token"], options={"verify_signature": False}
        )["sid"]
        monkeypatch.setattr(
            mcp_oauth,
            "_db_revoke_authorization_refresh_tokens",
            create_autospec(
                _REAL_DB_REVOKE_AUTHORIZATION_REFRESH_TOKENS,
                side_effect=RuntimeError("db failure"),
            ),
        )
        replay = client.post(
            "/api/v1/oauth/mcp/token",
            data={
                "grant_type": "authorization_code",
                "code": flow_a["code"],
                "client_id": reg["client_id"],
                "redirect_uri": CLAUDE_REDIRECT,
                "code_verifier": flow_a["code_verifier"],
                "resource": MCP_RESOURCE_URL,
            },
        )
        assert replay.status_code == 400
        assert db.grants[grant_id]["revoked_at"] is not None
        assert db.grants[grant_id]["revoked_reason"] == "auth_code_reuse"
        assert (
            _mcp_post(
                client,
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                access_token=flow_b["token_data"]["access_token"],
            ).status_code
            == 401
        )

    def test_revoke_authorization_invalid_aid_falls_back_to_revoke_grant(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client, db, store, _, _ = _wire_gateway_test_env(monkeypatch)
        reg = _register_dcr_client(client)
        scope = "agent:read data:read offline_access"
        flow_c = _run_pkce_flow(client, registered_client=reg, scope=scope, state="badaid-c")
        grant_id = jwt.decode(
            flow_c["token_data"]["access_token"], options={"verify_signature": False}
        )["sid"]
        used_key = mcp_oauth._code_used_cache_key(flow_c["code"])
        raw_marker, exp = store.data[used_key]
        marker = json.loads(raw_marker.decode("utf-8"))
        marker["authorization_id"] = "not-a-valid-uuid"
        store.data[used_key] = (json.dumps(marker).encode("utf-8"), exp)

        replay = client.post(
            "/api/v1/oauth/mcp/token",
            data={
                "grant_type": "authorization_code",
                "code": flow_c["code"],
                "client_id": reg["client_id"],
                "redirect_uri": CLAUDE_REDIRECT,
                "code_verifier": flow_c["code_verifier"],
                "resource": MCP_RESOURCE_URL,
            },
        )
        assert replay.status_code == 400
        assert db.grants[grant_id]["revoked_at"] is not None
        assert db.grants[grant_id]["revoked_reason"] == "auth_code_reuse"

    def test_legacy_access_token_without_aid_passes_and_redis_read_failure_logs_and_passes(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.WARNING)
        client, _, store, _, _ = _wire_gateway_test_env(monkeypatch)
        flow = _run_pkce_flow(client, scope="agent:read data:read offline_access")
        at_with_aid = flow["token_data"]["access_token"]
        claims = jwt.decode(at_with_aid, options={"verify_signature": False})
        grant_id = claims["sid"]

        # 1) Legacy access token minted without authorization_id has no "aid" claim and verifies cleanly.
        legacy_at = mcp_oauth.mint_access_token(
            user_id="ext-user-001",
            client_id=flow["client_id"],
            grant_id=grant_id,
            scopes=["agent:read", "data:read"],
            resource=MCP_RESOURCE_URL,
            issuer=PUBLIC_ORIGIN,
        )
        assert "aid" not in jwt.decode(legacy_at, options={"verify_signature": False})
        assert (
            _mcp_post(
                client,
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                access_token=legacy_at,
            ).status_code
            == 200
        )

        # 2) Token WITH aid when Redis read fails -> treated as not revoked, logs warning, passes via live DB check.
        orig_get = store.get

        async def _fail_authz_get(key: str) -> bytes | None:
            if key.startswith("dalton:mcp:authz_revoked:"):
                raise RuntimeError("redis read timeout")
            return await orig_get(key)

        cache = mcp_oauth.get_cache_client()
        assert cache is not None and cache.client is not None
        cache.client.get.side_effect = _fail_authz_get

        assert (
            _mcp_post(
                client,
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                access_token=at_with_aid,
            ).status_code
            == 200
        )
        assert any(
            "MCP authz revocation check failed" in r.getMessage() for r in caplog.records
        )

    def test_authz_revoked_ttl_exceeds_access_token_lifetime_plus_leeway(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        min_ttl = mcp_oauth.ACCESS_TOKEN_TTL_SECONDS + mcp_oauth._LEEWAY_SECONDS
        assert mcp_oauth.AUTHZ_REVOKED_TTL_SECONDS > min_ttl

        client, _, store, _, _ = _wire_gateway_test_env(monkeypatch)
        flow = _run_pkce_flow(client, scope="agent:read offline_access")
        aid = jwt.decode(
            flow["token_data"]["access_token"], options={"verify_signature": False}
        )["aid"]

        seen_ttls: list[int] = []
        orig_setex = store.setex

        async def _record_setex(key: str, ttl: int, value: str | bytes) -> bool:
            if key == mcp_oauth._authz_revoked_cache_key(aid):
                seen_ttls.append(ttl)
            return await orig_setex(key, ttl, value)

        cache = mcp_oauth.get_cache_client()
        assert cache is not None and cache.client is not None
        cache.client.setex.side_effect = _record_setex

        replay = client.post(
            "/api/v1/oauth/mcp/token",
            data={
                "grant_type": "authorization_code",
                "code": flow["code"],
                "client_id": flow["client_id"],
                "redirect_uri": CLAUDE_REDIRECT,
                "code_verifier": flow["code_verifier"],
                "resource": MCP_RESOURCE_URL,
            },
        )
        assert replay.status_code == 400
        assert seen_ttls == [mcp_oauth.AUTHZ_REVOKED_TTL_SECONDS] * 2
        assert seen_ttls[0] > min_ttl

    def test_grant_version_mismatch_rechecks_used_marker_and_revokes_replay(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client, db, store, _, _ = _wire_gateway_test_env(monkeypatch)
        reg = _register_dcr_client(client)

        # Issue code for flow A (grant version 1, scope agent:read + offline_access).
        verifier = secrets.token_urlsafe(48)
        challenge = mcp_oauth.compute_pkce_s256_challenge(verifier)
        auth_resp = client.get(
            "/api/v1/oauth/mcp/authorize",
            params={
                "response_type": "code",
                "client_id": reg["client_id"],
                "redirect_uri": CLAUDE_REDIRECT,
                "scope": "agent:read offline_access",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "resource": MCP_RESOURCE_URL,
            },
            follow_redirects=False,
        )
        req_id = parse_qs(urlsplit(auth_resp.headers["location"]).query)["req_id"][0]
        approve = client.post(f"/api/v1/oauth/mcp/consent/{req_id}", json={"decision": "approve"})
        code = parse_qs(urlsplit(approve.json()["redirect_url"]).query)["code"][0]

        # Snapshot code_record and v1 grant as seen by concurrent racer B before A redeems.
        code_key = mcp_oauth._code_cache_key(code)
        used_key = mcp_oauth._code_used_cache_key(code)
        code_record_snapshot = json.loads(store.data[code_key][0].decode("utf-8"))
        grant_id = code_record_snapshot["grant_id"]
        grant_v1_snapshot = dict(db.grants[grant_id])
        assert grant_v1_snapshot["version"] == 1

        # 1) Request A exchanges the code successfully.
        exch_a = client.post(
            "/api/v1/oauth/mcp/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": reg["client_id"],
                "redirect_uri": CLAUDE_REDIRECT,
                "code_verifier": verifier,
                "resource": MCP_RESOURCE_URL,
            },
        )
        assert exch_a.status_code == 200
        at_a = exch_a.json()["access_token"]
        aid_a = jwt.decode(at_a, options={"verify_signature": False})["aid"]

        # 2) Grant version advances to 2 (widened scopes so at_a remains valid under the grant).
        flow_c = _run_pkce_flow(
            client,
            registered_client=reg,
            scope="agent:read data:read offline_access",
            state="widen-v2",
        )
        assert db.grants[grant_id]["version"] == 2
        assert (
            _mcp_post(
                client,
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                access_token=at_a,
            ).status_code
            == 200
        )

        # 3) Concurrent request B peeks before A's consume and reads v1 grant, then hits
        # GrantVersionMismatchError in _db_create_refresh_token -> re-reads used_marker -> revokes A!
        used_reads = 0
        grant_reads = 0

        async def _racing_redis_get_json(key: str) -> dict[str, Any] | None:
            nonlocal used_reads
            if key == used_key:
                used_reads += 1
                if used_reads == 1:
                    return None
            if key == code_key:
                return dict(code_record_snapshot)
            return await _REAL_REDIS_GET_JSON(key)

        async def _racing_db_get_grant(gid: str) -> dict[str, Any] | None:
            nonlocal grant_reads
            if gid == grant_id:
                grant_reads += 1
                if grant_reads == 1:
                    return dict(grant_v1_snapshot)
            return await db.get_grant(gid)

        monkeypatch.setattr(
            mcp_oauth,
            "_redis_get_json",
            create_autospec(_REAL_REDIS_GET_JSON, side_effect=_racing_redis_get_json),
        )
        monkeypatch.setattr(
            mcp_oauth,
            "_db_get_grant",
            create_autospec(_REAL_DB_GET_GRANT, side_effect=_racing_db_get_grant),
        )

        exch_b = client.post(
            "/api/v1/oauth/mcp/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": reg["client_id"],
                "redirect_uri": CLAUDE_REDIRECT,
                "code_verifier": verifier,
                "resource": MCP_RESOURCE_URL,
            },
        )
        assert exch_b.status_code == 400
        assert exch_b.json()["error"] == "invalid_grant"
        assert used_reads == 2
        assert mcp_oauth._authz_revoked_cache_key(aid_a) in store.data
        assert db.grants[grant_id]["revoked_at"] is None
        assert (
            _mcp_post(
                client,
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                access_token=at_a,
            ).status_code
            == 401
        )
        # Newer authorization on the same grant stays valid.
        assert (
            _mcp_post(
                client,
                {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
                access_token=flow_c["token_data"]["access_token"],
            ).status_code
            == 200
        )

    def test_touch_grant_version_mismatch_rechecks_used_marker_and_revokes_replay(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        client, db, store, _, _ = _wire_gateway_test_env(monkeypatch)
        reg = _register_dcr_client(client)

        verifier = secrets.token_urlsafe(48)
        challenge = mcp_oauth.compute_pkce_s256_challenge(verifier)
        auth_resp = client.get(
            "/api/v1/oauth/mcp/authorize",
            params={
                "response_type": "code",
                "client_id": reg["client_id"],
                "redirect_uri": CLAUDE_REDIRECT,
                "scope": "agent:read",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "resource": MCP_RESOURCE_URL,
            },
            follow_redirects=False,
        )
        req_id = parse_qs(urlsplit(auth_resp.headers["location"]).query)["req_id"][0]
        approve = client.post(f"/api/v1/oauth/mcp/consent/{req_id}", json={"decision": "approve"})
        code = parse_qs(urlsplit(approve.json()["redirect_url"]).query)["code"][0]

        code_key = mcp_oauth._code_cache_key(code)
        used_key = mcp_oauth._code_used_cache_key(code)
        code_record_snapshot = json.loads(store.data[code_key][0].decode("utf-8"))
        grant_id = code_record_snapshot["grant_id"]
        grant_v1_snapshot = dict(db.grants[grant_id])

        # 1) Request A (without offline_access) exchanges the code successfully.
        exch_a = client.post(
            "/api/v1/oauth/mcp/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": reg["client_id"],
                "redirect_uri": CLAUDE_REDIRECT,
                "code_verifier": verifier,
                "resource": MCP_RESOURCE_URL,
            },
        )
        assert exch_a.status_code == 200
        at_a = exch_a.json()["access_token"]
        aid_a = jwt.decode(at_a, options={"verify_signature": False})["aid"]

        # 2) Grant version advances to 2 (widened scopes).
        _run_pkce_flow(
            client,
            registered_client=reg,
            scope="agent:read data:read",
            state="widen-no-offline-v2",
        )
        assert db.grants[grant_id]["version"] == 2

        # 3) Concurrent request B hits _db_touch_grant_last_used -> False -> re-reads used_marker -> revokes A.
        used_reads = 0
        grant_reads = 0

        async def _racing_redis_get_json(key: str) -> dict[str, Any] | None:
            nonlocal used_reads
            if key == used_key:
                used_reads += 1
                if used_reads == 1:
                    return None
            if key == code_key:
                return dict(code_record_snapshot)
            return await _REAL_REDIS_GET_JSON(key)

        async def _racing_db_get_grant(gid: str) -> dict[str, Any] | None:
            nonlocal grant_reads
            if gid == grant_id:
                grant_reads += 1
                if grant_reads == 1:
                    return dict(grant_v1_snapshot)
            return await db.get_grant(gid)

        monkeypatch.setattr(
            mcp_oauth,
            "_redis_get_json",
            create_autospec(_REAL_REDIS_GET_JSON, side_effect=_racing_redis_get_json),
        )
        monkeypatch.setattr(
            mcp_oauth,
            "_db_get_grant",
            create_autospec(_REAL_DB_GET_GRANT, side_effect=_racing_db_get_grant),
        )

        exch_b = client.post(
            "/api/v1/oauth/mcp/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": reg["client_id"],
                "redirect_uri": CLAUDE_REDIRECT,
                "code_verifier": verifier,
                "resource": MCP_RESOURCE_URL,
            },
        )
        assert exch_b.status_code == 400
        assert exch_b.json()["error"] == "invalid_grant"
        assert used_reads == 2
        assert mcp_oauth._authz_revoked_cache_key(aid_a) in store.data
        assert (
            _mcp_post(
                client,
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                access_token=at_a,
            ).status_code
            == 401
        )
