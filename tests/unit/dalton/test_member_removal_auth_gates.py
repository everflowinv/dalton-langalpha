"""Unit tests for Lane 245 Step 1a: migration d075, member removal ledger, cached state
with monotonic invalidation fence, and auth / JWT / admit_caller / SSE / WS gates.

All test doubles use ``unittest.mock.create_autospec`` and make no real DB/network calls.
"""

from __future__ import annotations

import ast
import asyncio
import copy
import importlib.util
import subprocess
import sys
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec

import jwt
import pytest
from alembic import op
from fastapi import HTTPException, Request, WebSocket, status
from fastapi.security import HTTPAuthorizationCredentials
from psycopg import AsyncConnection, AsyncCursor
from starlette.datastructures import Headers, QueryParams

from src.config import settings as app_settings
from src.dalton import access_tiers as access_tiers_mod
from src.dalton import auth as dalton_auth
from src.dalton import invites as invites_mod
from src.dalton.auth import dispatch as dispatch_mod
from src.dalton.auth import roles as roles_mod
from src.dalton.auth import sessions as sessions_mod
from src.dalton.auth.passwords import hash_password
from src.dalton.database import member_removals as member_removals_db
from src.dalton.database import members as members_db
from src.dalton.services import member_removal_state as removal_state
from src.server.auth import jwt_bearer
from src.server.auth.jwt_bearer import AuthInfo
from src.server.database.pool import get_db_connection as _REAL_GET_DB_CONNECTION
from src.server.services import account as account_service
from src.server.services import membership as membership_service
from src.server.utils import api as api_utils
from src.utils.cache import redis_cache as redis_cache_mod

REPO_ROOT = Path(__file__).resolve().parents[3]
MIGRATION_FILE = (
    REPO_ROOT / "src" / "dalton" / "migrations" / "versions" / "d075_member_removals.py"
)
TEST_JWT_SECRET = "test-member-removal-jwt-secret-at-least-32-bytes!!"
TEST_SERVICE_TOKEN = "svc-member-removal-token-at-least-32-chars-long!!"

ADMIN_ID = "11111111-aaaa-4111-8111-111111111111"
MEMBER_ID = "22222222-bbbb-4222-8222-222222222222"
NO_ROLE_ID = "33333333-cccc-4333-8333-333333333333"

pytestmark = pytest.mark.real_member_removal_ledger


def _load_d075_module():
    spec = importlib.util.spec_from_file_location("d075_member_removals", MIGRATION_FILE)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_jwt(sub: str, email: str) -> str:
    return jwt.encode(
        {"sub": sub, "aud": "authenticated", "email": email, "is_anonymous": False},
        TEST_JWT_SECRET,
        algorithm="HS256",
    )


def _make_request(
    headers: dict[str, str] | None = None,
    *,
    session_id: str | None = None,
) -> Request:
    req = create_autospec(Request, instance=True)
    req.headers = Headers(headers or {})
    state: dict[str, Any] = {}
    if session_id:
        state["dalton_local_session_id"] = session_id
    req.scope = {
        "type": "http",
        "headers": [
            (k.lower().encode("latin-1"), v.encode("latin-1"))
            for k, v in (headers or {}).items()
        ],
        "state": state,
    }
    return req


def _make_websocket(
    headers: dict[str, str] | None = None,
    query: dict[str, str] | None = None,
) -> WebSocket:
    ws = create_autospec(WebSocket, instance=True)
    ws.headers = Headers(headers or {})
    ws.query_params = QueryParams(query or {})
    ws.state = SimpleNamespace()
    ws.scope = {
        "type": "websocket",
        "headers": [
            (k.lower().encode("latin-1"), v.encode("latin-1"))
            for k, v in (headers or {}).items()
        ],
    }
    return ws


class FakeMemberRemovalDB:
    """In-memory PostgreSQL fake covering local auth tables + ``dalton_member_removals``."""

    def __init__(self) -> None:
        self.users: dict[str, dict[str, Any]] = {}
        self.credentials: dict[str, dict[str, Any]] = {}
        self.roles: dict[str, str] = {}
        self.sessions: dict[str, dict[str, Any]] = {}
        self.refresh_history: dict[str, dict[str, Any]] = {}
        self.auth_attempts: dict[tuple[str, str], dict[str, Any]] = {}
        self.removals: list[dict[str, Any]] = []
        self.fail_removal_queries: bool = False
        self.removal_query_count: int = 0

    def add_local_user(
        self,
        *,
        user_id: str,
        email: str,
        password: str,
        tier: str | None = None,
        username: str | None = None,
    ) -> None:
        now = datetime.now(timezone.utc)
        norm_email = email.strip().lower()
        self.users[user_id] = {
            "user_id": user_id,
            "email": norm_email,
            "name": username or norm_email.split("@", 1)[0],
            "last_login_at": None,
            "updated_at": now,
        }
        self.credentials[user_id] = {
            "user_id": user_id,
            "email": norm_email,
            "username": username.lower() if username else None,
            "password_hash": hash_password(password),
            "password_changed_at": now,
            "failed_attempts": 0,
            "locked_until": None,
            "updated_at": now,
        }
        if tier is not None:
            self.roles[user_id] = tier

    def _snapshot(self) -> dict[str, Any]:
        return copy.deepcopy(
            {
                "users": self.users,
                "credentials": self.credentials,
                "roles": self.roles,
                "sessions": self.sessions,
                "refresh_history": self.refresh_history,
                "auth_attempts": self.auth_attempts,
                "removals": self.removals,
            }
        )

    def _restore(self, snap: dict[str, Any]) -> None:
        self.users = snap["users"]
        self.credentials = snap["credentials"]
        self.roles = snap["roles"]
        self.sessions = snap["sessions"]
        self.refresh_history = snap["refresh_history"]
        self.auth_attempts = snap["auth_attempts"]
        self.removals = snap["removals"]

    def make_get_db_connection(self) -> Any:
        db = self

        @asynccontextmanager
        async def _get_db_connection(conn: Any = None):
            if conn is not None:
                yield conn
                return

            async def _execute_query(
                cur: Any, query: Any, params: Any = None, **_: Any
            ) -> Any:
                sql = " ".join(str(query).split())
                p = tuple(params) if params is not None else ()
                cur._rows = []

                if "pg_advisory_xact_lock" in sql:
                    cur._rows = [{"pg_advisory_xact_lock": None}]
                    return cur

                if sql in ("SELECT NOW() AS db_now", "SELECT clock_timestamp() AS db_now"):
                    cur._rows = [{"db_now": datetime.now(timezone.utc)}]
                    return cur

                # --- dalton_member_removals ---
                if (
                    "FROM dalton_member_removals" in sql
                    and "FROM dalton_local_sessions" not in sql
                    and sql.startswith("SELECT")
                ):
                    db.removal_query_count += 1
                    if db.fail_removal_queries:
                        raise RuntimeError("simulated db outage on dalton_member_removals")
                    allowed = (
                        set(member_removals_db.UUID_BLOCKING_PHASES)
                        if "'purged'" in sql
                        else set(member_removals_db.ACTIVE_BLOCKING_PHASES)
                    )
                    if "WHERE email_snapshot" in sql:
                        norm_email = str(p[0]).strip().lower()
                        for row in db.removals:
                            if row["email_snapshot"] == norm_email and row["phase"] in allowed:
                                cur._rows = [copy.deepcopy(row)]
                                break
                    elif "WHERE target_user_id" in sql:
                        uid = str(p[0])
                        for row in db.removals:
                            if row["target_user_id"] == uid and row["phase"] in allowed:
                                cur._rows = [copy.deepcopy(row)]
                                break
                    else:
                        cur._rows = [
                            copy.deepcopy(row)
                            for row in db.removals
                            if row["phase"] in allowed
                        ]
                    return cur

                if "INSERT INTO dalton_member_removals" in sql:
                    now = datetime.now(timezone.utc)
                    row = {
                        "removal_id": str(p[0]),
                        "target_user_id": str(p[1]),
                        "actor_user_id": str(p[2]),
                        "mode": str(p[3]),
                        "phase": str(p[4]),
                        "step": str(p[5]),
                        "previous_tier": str(p[6]),
                        "email_snapshot": str(p[7]),
                        "name_snapshot": p[8],
                        "removed_at": now,
                        "purge_after": p[9],
                        "settled_at": None,
                        "restored_by_user_id": None,
                        "restored_at": None,
                        "runtime_stopped": bool(p[10]),
                        "supabase_synced": bool(p[11]),
                        "coverage_unbound": bool(p[12]),
                        "coverage_restored": bool(p[13]),
                        "attempt_gen": 0,
                        "lease_owner": None,
                        "lease_expires_at": None,
                        "attempt_count": 0,
                        "next_retry_at": now,
                        "last_error": None,
                        "automation_snapshot": getattr(p[14], "obj", p[14]),
                        "summary_json": getattr(p[15], "obj", p[15]),
                        "updated_at": now,
                    }
                    if row["phase"] in member_removals_db.ACTIVE_BLOCKING_PHASE_SET:
                        for existing in db.removals:
                            if (
                                existing["target_user_id"] == row["target_user_id"]
                                and existing["phase"]
                                in member_removals_db.ACTIVE_BLOCKING_PHASE_SET
                            ):
                                raise RuntimeError("duplicate active removal row")
                    db.removals.append(row)
                    cur._rows = [copy.deepcopy(row)]
                    return cur

                # --- dalton_user_roles ---
                if "SELECT tier FROM dalton_user_roles WHERE user_id = %s" in sql:
                    tier = db.roles.get(str(p[0]))
                    if tier is not None:
                        cur._rows = [{"tier": tier}]
                    return cur

                # --- dalton_local_credentials ---
                if "FROM dalton_local_credentials WHERE email = %s OR username = %s" in sql:
                    for cred in db.credentials.values():
                        if cred["email"] == p[0] or cred.get("username") == p[1]:
                            cur._rows = [dict(cred)]
                            break
                    return cur
                if "FROM dalton_local_credentials WHERE user_id = %s" in sql:
                    cred = db.credentials.get(str(p[0]))
                    if cred is not None:
                        cur._rows = [dict(cred)]
                    return cur
                if "UPDATE dalton_local_credentials SET failed_attempts = 0" in sql:
                    cred = db.credentials.get(str(p[1]))
                    if cred is not None:
                        cred["failed_attempts"] = 0
                        cred["locked_until"] = None
                        cred["updated_at"] = p[0]
                    return cur
                if "UPDATE dalton_local_credentials SET failed_attempts = %s" in sql:
                    cred = db.credentials.get(str(p[3]))
                    if cred is not None:
                        cred["failed_attempts"] = p[0]
                        cred["locked_until"] = p[1]
                        cred["updated_at"] = p[2]
                    return cur

                # --- users ---
                if "UPDATE users SET last_login_at" in sql:
                    u = db.users.get(str(p[2]))
                    if u is not None:
                        u["last_login_at"] = p[0]
                        u["updated_at"] = p[1]
                    return cur

                # --- dalton_local_sessions ---
                if "INSERT INTO dalton_local_sessions" in sql:
                    sid = str(uuid.uuid4())
                    db.sessions[sid] = {
                        "session_id": sid,
                        "user_id": str(p[0]),
                        "refresh_token_hash": str(p[1]),
                        "password_changed_at": p[2],
                        "created_at": p[3],
                        "last_used_at": p[4],
                        "expires_at": p[5],
                        "revoked_at": None,
                        "revoked_reason": None,
                        "client_ip": p[6],
                        "user_agent": p[7],
                    }
                    cur._rows = [{"session_id": sid}]
                    return cur
                if "FROM dalton_local_sessions s JOIN dalton_local_credentials c" in sql:
                    if "WHERE s.session_id = %s AND s.user_id = %s" in sql:
                        if db.fail_removal_queries and "dalton_member_removals" in sql:
                            raise RuntimeError("simulated db outage on combined session/removal query")
                        s = db.sessions.get(str(p[0]))
                        if s is not None and s["user_id"] == str(p[1]):
                            c = db.credentials.get(s["user_id"])
                            if c is not None:
                                blocking = (
                                    member_removals_db.UUID_BLOCKING_PHASE_SET
                                    if "'purged'" in sql
                                    else member_removals_db.ACTIVE_BLOCKING_PHASE_SET
                                )
                                revoked = any(
                                    r["target_user_id"] == s["user_id"]
                                    and r["phase"] in blocking
                                    for r in db.removals
                                )
                                cur._rows = [
                                    {
                                        **s,
                                        "current_password_changed_at": c["password_changed_at"],
                                        "db_now": datetime.now(timezone.utc),
                                        "member_access_revoked": revoked,
                                    }
                                ]
                        return cur
                    if "WHERE s.refresh_token_hash = %s" in sql:
                        for s in db.sessions.values():
                            if s["refresh_token_hash"] == str(p[0]):
                                c = db.credentials.get(s["user_id"])
                                if c is not None:
                                    cur._rows = [
                                        {
                                            **s,
                                            "current_password_changed_at": c["password_changed_at"],
                                        }
                                    ]
                                break
                        return cur
                if "SELECT session_id, user_id FROM dalton_local_sessions WHERE refresh_token_hash = %s" in sql:
                    for s in db.sessions.values():
                        if s["refresh_token_hash"] == str(p[0]):
                            cur._rows = [{"session_id": s["session_id"], "user_id": s["user_id"]}]
                            break
                    return cur
                if "SELECT session_id FROM dalton_local_sessions WHERE refresh_token_hash = %s" in sql:
                    for s in db.sessions.values():
                        if s["refresh_token_hash"] == str(p[0]):
                            cur._rows = [{"session_id": s["session_id"]}]
                            break
                    return cur
                if "SELECT user_id FROM dalton_local_sessions WHERE refresh_token_hash = %s" in sql:
                    for s in db.sessions.values():
                        if s["refresh_token_hash"] == str(p[0]):
                            cur._rows = [{"user_id": s["user_id"]}]
                            break
                    return cur
                if "UPDATE dalton_local_sessions SET revoked_at = %s, revoked_reason = %s WHERE session_id = %s AND user_id = %s" in sql:
                    s = db.sessions.get(str(p[2]))
                    if s is not None and s["user_id"] == str(p[3]) and s["revoked_at"] is None:
                        s["revoked_at"] = p[0]
                        s["revoked_reason"] = p[1]
                        cur._rows = [{"session_id": s["session_id"]}]
                    return cur
                if "UPDATE dalton_local_sessions SET refresh_token_hash = %s" in sql:
                    s = db.sessions[str(p[5])]
                    s["refresh_token_hash"] = str(p[0])
                    s["last_used_at"] = p[1]
                    s["expires_at"] = p[2]
                    if p[3] is not None:
                        s["client_ip"] = p[3]
                    if p[4] is not None:
                        s["user_agent"] = p[4]
                    return cur

                # --- dalton_local_refresh_tokens ---
                if "SELECT user_id FROM dalton_local_refresh_tokens WHERE token_hash = %s" in sql:
                    h = db.refresh_history.get(str(p[0]))
                    if h is not None:
                        cur._rows = [{"user_id": h["user_id"]}]
                    return cur
                if "INSERT INTO dalton_local_refresh_tokens" in sql:
                    db.refresh_history.setdefault(
                        str(p[0]),
                        {
                            "token_hash": str(p[0]),
                            "session_id": str(p[1]),
                            "user_id": str(p[2]),
                            "rotated_at": p[3],
                            "expires_at": p[4],
                            "reuse_detected_at": None,
                        },
                    )
                    return cur

                # --- dalton_auth_attempts ---
                if "INSERT INTO dalton_auth_attempts" in sql:
                    key = (str(p[0]), str(p[1]))
                    db.auth_attempts.setdefault(
                        key,
                        {
                            "dimension": key[0],
                            "key_hash": key[1],
                            "failed_attempts": 0,
                            "window_started_at": p[2],
                            "last_failed_at": None,
                            "locked_until": None,
                            "updated_at": p[3],
                        },
                    )
                    return cur
                if "FROM dalton_auth_attempts WHERE dimension = %s AND key_hash = %s" in sql:
                    entry = db.auth_attempts.get((str(p[0]), str(p[1])))
                    if entry is not None:
                        cur._rows = [dict(entry)]
                    return cur
                if "FROM dalton_auth_attempts WHERE dimension = 'ip' AND key_hash = %s" in sql:
                    entry = db.auth_attempts.get(("ip", str(p[0])))
                    if entry is not None:
                        cur._rows = [dict(entry)]
                    return cur
                if "UPDATE dalton_auth_attempts SET failed_attempts = %s, window_started_at = %s" in sql:
                    key = (str(p[5]), str(p[6]))
                    db.auth_attempts[key] = {
                        "dimension": key[0],
                        "key_hash": key[1],
                        "failed_attempts": p[0],
                        "window_started_at": p[1],
                        "last_failed_at": p[2],
                        "locked_until": p[3],
                        "updated_at": p[4],
                    }
                    return cur
                if "UPDATE dalton_auth_attempts SET failed_attempts = %s, locked_until = %s" in sql:
                    dim = "account" if "dimension = 'account'" in sql else "ip"
                    entry = db.auth_attempts.get((dim, str(p[3])))
                    if entry is not None:
                        entry["failed_attempts"] = p[0]
                        entry["locked_until"] = p[1]
                        entry["updated_at"] = p[2]
                    return cur
                if "DELETE FROM dalton_auth_attempts WHERE dimension = 'account'" in sql:
                    db.auth_attempts.pop(("account", str(p[0])), None)
                    return cur

                raise AssertionError(f"Unhandled SQL in FakeMemberRemovalDB: {sql}")

            @asynccontextmanager
            async def _cursor_cm(*_args: Any, **_kwargs: Any):
                cur = create_autospec(AsyncCursor, instance=True)
                cur._rows = []

                async def _exec(q: Any, params: Any = None, **kw: Any) -> Any:
                    return await _execute_query(cur, q, params, **kw)

                async def _fetchone() -> Any:
                    return cur._rows[0] if cur._rows else None

                async def _fetchall() -> list[Any]:
                    return list(cur._rows)

                cur.execute.side_effect = _exec
                cur.fetchone.side_effect = _fetchone
                cur.fetchall.side_effect = _fetchall
                yield cur

            @asynccontextmanager
            async def _tx_cm():
                snap = db._snapshot()
                try:
                    yield
                except BaseException:
                    db._restore(snap)
                    raise

            fake_conn = create_autospec(AsyncConnection, instance=True)
            fake_conn.cursor.side_effect = _cursor_cm
            fake_conn.transaction.side_effect = _tx_cm
            yield fake_conn

        return create_autospec(_REAL_GET_DB_CONNECTION, side_effect=_get_db_connection)


@pytest.fixture(autouse=True)
def _reset_removal_and_roster_caches() -> Any:
    removal_state.reset_member_removal_cache_for_test()
    invites_mod.reset_team_members_cache_for_test()
    yield
    removal_state.reset_member_removal_cache_for_test()
    invites_mod.reset_team_members_cache_for_test()


def _wire_fake_db(monkeypatch: pytest.MonkeyPatch, db: FakeMemberRemovalDB) -> None:
    fake_get_conn = db.make_get_db_connection()
    monkeypatch.setattr(member_removals_db, "get_db_connection", fake_get_conn)
    monkeypatch.setattr(sessions_mod, "get_db_connection", fake_get_conn)
    monkeypatch.setattr(roles_mod, "get_db_connection", fake_get_conn)


# ---------------------------------------------------------------------------
# 1. Migration d075 offline SQL, static hygiene, and downgrade safety check
# ---------------------------------------------------------------------------


def test_d075_migration_static_hygiene_and_offline_sql() -> None:
    tree = ast.parse(MIGRATION_FILE.read_text(encoding="utf-8"))
    forbidden_imports: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("src.") or alias.name == "src":
                    forbidden_imports.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod.startswith("src.") or mod == "src":
                forbidden_imports.append(mod)
    assert forbidden_imports == []

    mod = _load_d075_module()
    assert mod.revision == "d075"
    assert mod.down_revision == "d074"

    up = subprocess.run(
        [
            sys.executable,
            "-m",
            "alembic",
            "-c",
            "src/dalton/alembic.ini",
            "upgrade",
            "d074:d075",
            "--sql",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert up.returncode == 0, f"alembic upgrade --sql failed:\n{up.stderr}"
    up_sql = up.stdout
    assert "SET LOCAL lock_timeout = '5s'" in up_sql
    assert "CREATE TABLE IF NOT EXISTS dalton_member_removals" in up_sql
    assert "dalton_bootstrap_state" in up_sql
    assert "DROP CONSTRAINT IF EXISTS" in up_sql
    for idx_name in (
        "uq_dalton_member_removals_active_user",
        "idx_dalton_member_removals_email_active",
        "idx_dalton_member_removals_worker_due",
        "idx_dalton_member_removals_trash_expiry",
    ):
        assert idx_name in up_sql
    for col in (
        "removal_id UUID PRIMARY KEY",
        "target_user_id VARCHAR(255) NOT NULL",
        "actor_user_id VARCHAR(255) NOT NULL",
        "email_snapshot TEXT NOT NULL",
        "runtime_stopped BOOLEAN NOT NULL DEFAULT FALSE",
        "supabase_synced BOOLEAN NOT NULL DEFAULT FALSE",
        "coverage_unbound BOOLEAN NOT NULL DEFAULT FALSE",
        "coverage_restored BOOLEAN NOT NULL DEFAULT TRUE",
        "attempt_gen BIGINT NOT NULL DEFAULT 0",
        "automation_snapshot JSONB NOT NULL DEFAULT '[]'::jsonb",
        "summary_json JSONB NOT NULL DEFAULT '{}'::jsonb",
    ):
        assert col in up_sql
    for upstream_tbl in ("users", "workspaces", "conversation_threads", "automations"):
        assert f"ALTER TABLE {upstream_tbl}" not in up_sql

    down = subprocess.run(
        [
            sys.executable,
            "-m",
            "alembic",
            "-c",
            "src/dalton/alembic.ini",
            "downgrade",
            "d075:d074",
            "--sql",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert down.returncode == 0, f"alembic downgrade --sql failed:\n{down.stderr}"
    down_sql = down.stdout
    guard_pos = down_sql.find("Refusing to downgrade d075")
    fk_pos = down_sql.find("FOREIGN KEY (completed_by_user_id)")
    drop_pos = down_sql.find("DROP TABLE IF EXISTS dalton_member_removals")
    assert guard_pos != -1
    assert fk_pos != -1
    assert drop_pos != -1
    assert guard_pos < fk_pos < drop_pos


def test_d075_downgrade_refuses_when_bootstrap_user_was_hard_deleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _load_d075_module()
    dropped: list[str] = []
    bootstrap_user_missing = True

    def _fake_execute(sql: str, *args: Any, **kwargs: Any) -> None:
        text = str(sql)
        if "RAISE EXCEPTION" in text and "dalton_bootstrap_state" in text:
            if bootstrap_user_missing:
                raise RuntimeError(
                    "Refusing to downgrade d075: dalton_bootstrap_state.completed_by_user_id missing"
                )
            return
        if "DROP TABLE" in text:
            dropped.append(text)

    monkeypatch.setattr(mod.op, "execute", create_autospec(op.execute, side_effect=_fake_execute))

    with pytest.raises(RuntimeError, match="Refusing to downgrade d075"):
        mod.downgrade()
    assert dropped == []

    bootstrap_user_missing = False
    mod.downgrade()
    assert any("dalton_member_removals" in stmt for stmt in dropped)


# ---------------------------------------------------------------------------
# 2. Local auth gates: empty ledger preserves no-role fallback; ledger row blocks 403
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_local_login_empty_ledger_preserves_missing_role_fallback_and_blocks_on_ledger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", "local")
    monkeypatch.setenv("JWT_SIGNING_SECRET", TEST_JWT_SECRET)

    db = FakeMemberRemovalDB()
    # User intentionally has NO row in dalton_user_roles — empty ledger must keep external fallback
    db.add_local_user(
        user_id=NO_ROLE_ID,
        email="norole@example.com",
        password="StrongPassword!123",
        tier=None,
    )
    _wire_fake_db(monkeypatch, db)

    # Empty ledger: login, session verify, and refresh all succeed; tier falls back to external
    login = await sessions_mod.authenticate_local_login(
        identifier="norole@example.com",
        password="StrongPassword!123",
        client_ip="127.0.0.1",
    )
    assert login.user_id == NO_ROLE_ID
    assert login.tier == "external"
    assert await sessions_mod.verify_local_session_active(
        user_id=NO_ROLE_ID, session_id=login.session_id
    ) is True

    refreshed = await sessions_mod.refresh_local_session(
        raw_refresh_token=login.refresh_token,
        client_ip="127.0.0.1",
    )
    assert refreshed.user_id == NO_ROLE_ID
    assert refreshed.session_id == login.session_id

    # Warm positive-not-revoked cache (simulating Worker B that MISSES Redis broadcast)
    assert await removal_state.is_user_access_revoked(NO_ROLE_ID) is False

    # Insert blocking ledger row directly (NO Redis invalidation broadcast!)
    await member_removals_db.insert_member_removal(
        target_user_id=NO_ROLE_ID,
        actor_user_id=ADMIN_ID,
        mode="trash_30d",
        phase="trashed",
        previous_tier="external",
        email_snapshot="norole@example.com",
        purge_after=datetime.now(timezone.utc) + timedelta(days=30),
    )

    # Even with missed broadcast, transactional local login/refresh/verify read Postgres live -> 403
    with pytest.raises(HTTPException) as exc_login:
        await sessions_mod.authenticate_local_login(
            identifier="norole@example.com",
            password="StrongPassword!123",
            client_ip="127.0.0.1",
        )
    assert exc_login.value.status_code == 403

    with pytest.raises(HTTPException) as exc_refresh:
        await sessions_mod.refresh_local_session(
            raw_refresh_token=refreshed.refresh_token,
            client_ip="127.0.0.1",
        )
    assert exc_refresh.value.status_code == 403

    with pytest.raises(HTTPException) as exc_verify:
        await sessions_mod.verify_local_session_active(
            user_id=NO_ROLE_ID, session_id=login.session_id
        )
    assert exc_verify.value.status_code == 403


@pytest.mark.asyncio
async def test_non_blocking_ledger_phases_do_not_block_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = FakeMemberRemovalDB()
    _wire_fake_db(monkeypatch, db)

    uid = "44444444-dddd-4444-8444-444444444400"
    await member_removals_db.insert_member_removal(
        target_user_id=uid,
        actor_user_id=ADMIN_ID,
        mode="seal_external",
        phase="restored",
        previous_tier="external",
        email_snapshot="user0@example.com",
        step="done",
    )
    assert await removal_state.is_user_access_revoked(uid) is False


@pytest.mark.asyncio
async def test_transferred_uuid_stays_blocked_while_same_email_new_uuid_syncs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A finished transfer (``completed``, its ``users`` row deleted) keeps the old UUID
    out like ``purged`` does, so an ``/auth/sync`` already past its token check cannot
    recreate the row inside the account lock; the same email under a new UUID syncs."""
    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")
    db = FakeMemberRemovalDB()
    _wire_fake_db(monkeypatch, db)

    old_uid = "55555555-eeee-4555-8555-555555555511"
    new_uid = "55555555-eeee-4555-8555-555555555512"
    shared_email = "moved-on@example.com"
    await member_removals_db.insert_member_removal(
        target_user_id=old_uid,
        actor_user_id=ADMIN_ID,
        mode="transfer_to_admin",
        phase="completed",
        previous_tier="internal",
        email_snapshot=shared_email,
        step="done",
    )

    assert await member_removals_db.get_active_removal_phase(old_uid) == "completed"
    assert await removal_state.is_user_access_revoked(old_uid) is True
    # The recheck inside the sync's account lock.
    with pytest.raises(HTTPException) as exc_sync:
        await removal_state.require_member_sync_not_revoked(user_id=old_uid, email=shared_email)
    assert exc_sync.value.status_code == 403

    assert await member_removals_db.get_active_removal_phase_by_email(shared_email) is None
    blocked_uids, blocked_emails = await member_removals_db.list_active_removal_identities()
    assert old_uid in blocked_uids and new_uid not in blocked_uids
    assert shared_email not in blocked_emails
    await removal_state.require_member_sync_not_revoked(user_id=new_uid, email=shared_email)


@pytest.mark.asyncio
async def test_purged_uuid_stays_blocked_while_same_email_new_uuid_allowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")

    db = FakeMemberRemovalDB()
    _wire_fake_db(monkeypatch, db)

    old_uid = "55555555-eeee-4555-8555-555555555501"
    new_uid = "55555555-eeee-4555-8555-555555555502"
    shared_email = "rejoined@example.com"

    await member_removals_db.insert_member_removal(
        target_user_id=old_uid,
        actor_user_id=ADMIN_ID,
        mode="trash_30d",
        phase="purged",
        previous_tier="internal",
        email_snapshot=shared_email,
        step="done",
    )

    # Old purged UUID stays permanently blocked across UUID gates (even for a stale JWT).
    assert await member_removals_db.get_active_removal_phase(old_uid) == "purged"
    assert await removal_state.is_user_access_revoked(old_uid) is True
    with pytest.raises(HTTPException) as exc_old:
        await removal_state.require_member_access_not_revoked(old_uid)
    assert exc_old.value.status_code == 403

    monkeypatch.setattr(
        dalton_auth,
        "_ensure_dalton_auth_ready",
        create_autospec(dalton_auth._ensure_dalton_auth_ready, return_value=None),
    )
    monkeypatch.setattr(
        jwt_bearer,
        "_decode_token",
        create_autospec(jwt_bearer._decode_token, return_value=AuthInfo(user_id=old_uid)),
    )
    monkeypatch.setattr(
        members_db,
        "list_local_role_member_emails",
        create_autospec(members_db.list_local_role_member_emails, return_value={shared_email}),
    )
    monkeypatch.setattr(
        members_db,
        "list_roster_pending_emails",
        create_autospec(members_db.list_roster_pending_emails, return_value=set()),
    )
    monkeypatch.setattr(
        members_db,
        "list_member_emails",
        create_autospec(members_db.list_member_emails, return_value={shared_email}),
    )
    monkeypatch.setattr(
        members_db,
        "has_pending_role_by_uuid",
        create_autospec(members_db.has_pending_role_by_uuid, return_value=False),
    )
    stale_token = _make_jwt(old_uid, shared_email)
    with pytest.raises(HTTPException) as exc_jwt:
        await dalton_auth.verify_dalton_token(stale_token)
    assert exc_jwt.value.status_code == 403

    # Email-level check does NOT block purged rows, so a new UUID with the same email
    # can join the roster and pass /auth/sync & bootstrap identity checks normally.
    assert await member_removals_db.get_active_removal_phase_by_email(shared_email) is None
    blocked_uids, blocked_emails = await member_removals_db.list_active_removal_identities()
    assert old_uid in blocked_uids
    assert new_uid not in blocked_uids
    assert shared_email not in blocked_emails
    await removal_state.require_member_sync_not_revoked(
        user_id=new_uid,
        email=shared_email,
    )


# ---------------------------------------------------------------------------
# 3. Supabase JWT, admit_caller (before teams_door_open), and service-token /users/me
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_supabase_jwt_admit_caller_and_service_token_gates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")
    monkeypatch.setattr(api_utils, "HOST_MODE", "oss")
    monkeypatch.setattr(api_utils, "_SERVICE_TOKEN", TEST_SERVICE_TOKEN)

    db = FakeMemberRemovalDB()
    _wire_fake_db(monkeypatch, db)

    monkeypatch.setattr(
        dalton_auth,
        "_ensure_dalton_auth_ready",
        create_autospec(dalton_auth._ensure_dalton_auth_ready, return_value=None),
    )
    monkeypatch.setattr(
        jwt_bearer,
        "_decode_token",
        create_autospec(jwt_bearer._decode_token, return_value=AuthInfo(user_id=MEMBER_ID)),
    )
    monkeypatch.setattr(
        members_db,
        "list_local_role_member_emails",
        create_autospec(members_db.list_local_role_member_emails, return_value={"member@example.com"}),
    )
    monkeypatch.setattr(
        members_db,
        "list_roster_pending_emails",
        create_autospec(members_db.list_roster_pending_emails, return_value=set()),
    )
    monkeypatch.setattr(
        members_db,
        "list_member_emails",
        create_autospec(members_db.list_member_emails, return_value={"member@example.com"}),
    )
    monkeypatch.setattr(
        members_db,
        "has_pending_role_by_uuid",
        create_autospec(members_db.has_pending_role_by_uuid, return_value=False),
    )
    monkeypatch.setattr(
        membership_service,
        "teams_door_open",
        create_autospec(membership_service.teams_door_open, return_value=False),
    )
    admit_mock = create_autospec(account_service.admit, return_value=None)
    monkeypatch.setattr(account_service, "admit", admit_mock)

    token = _make_jwt(MEMBER_ID, "member@example.com")
    svc_req = _make_request(
        {"X-Service-Token": TEST_SERVICE_TOKEN, "X-User-Id": MEMBER_ID}
    )

    # Empty ledger: JWT, admit_caller, and service-token AnyStateUserId all pass
    info = await dalton_auth.verify_dalton_token(token)
    assert info.user_id == MEMBER_ID
    assert "member@example.com" in invites_mod._positive_member_cache
    await api_utils.admit_caller(_make_request(), MEMBER_ID)
    assert await api_utils.get_user_id_any_state(svc_req, credentials=None) == MEMBER_ID
    admit_mock.assert_not_awaited()

    # Write blocking ledger row + simulate missed Redis broadcast on Worker B:
    # advance monotonic clock past 5s REMOVAL_CACHE_TTL_S (while 60s positive roster cache is STILL hot!)
    fake_now = [1000.0]
    monkeypatch.setattr(removal_state, "_monotonic", lambda: fake_now[0])
    removal_state.reset_member_removal_cache_for_test()
    assert await removal_state.is_user_access_revoked(MEMBER_ID) is False

    await member_removals_db.insert_member_removal(
        target_user_id=MEMBER_ID,
        actor_user_id=ADMIN_ID,
        mode="seal_external",
        phase="sealed",
        previous_tier="external",
        email_snapshot="member@example.com",
    )

    # Missed broadcast: once 5s removal TTL expires, JWT / admit_caller / service token all 403
    # EVEN THOUGH 60s invites._positive_member_cache still contains member@example.com!
    fake_now[0] += removal_state.REMOVAL_CACHE_TTL_S + 0.1

    with pytest.raises(HTTPException) as exc_jwt:
        await dalton_auth.verify_dalton_token(token)
    assert exc_jwt.value.status_code == 403

    # admit_caller blocks BEFORE teams_door_open() early return
    with pytest.raises(HTTPException) as exc_admit:
        await api_utils.admit_caller(_make_request(), MEMBER_ID)
    assert exc_admit.value.status_code == 403

    # get_user_id_any_state service-token + X-User-Id branch (covers /users/me) blocks 403 on a fresh request
    svc_req_after = _make_request(
        {"X-Service-Token": TEST_SERVICE_TOKEN, "X-User-Id": MEMBER_ID}
    )
    with pytest.raises(HTTPException) as exc_svc:
        await api_utils.get_user_id_any_state(svc_req_after, credentials=None)
    assert exc_svc.value.status_code == 403


@pytest.mark.asyncio
async def test_admit_caller_single_user_oss_mode_touches_no_db_or_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", "oss")
    monkeypatch.setattr(
        membership_service,
        "teams_door_open",
        create_autospec(membership_service.teams_door_open, return_value=False),
    )

    db = FakeMemberRemovalDB()
    _wire_fake_db(monkeypatch, db)

    req = create_autospec(Request, instance=True)
    req.scope = {}
    await api_utils.admit_caller(req, MEMBER_ID)
    assert req.scope == {}
    assert db.removal_query_count == 0


@pytest.mark.asyncio
async def test_db_outage_fails_closed_503_and_does_not_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = FakeMemberRemovalDB()
    db.fail_removal_queries = True
    _wire_fake_db(monkeypatch, db)

    with pytest.raises(HTTPException) as exc_info:
        await removal_state.require_member_access_not_revoked(MEMBER_ID)
    assert exc_info.value.status_code == 503
    assert MEMBER_ID not in removal_state._removal_cache

    # Recovery: next call succeeds without stale cached error
    db.fail_removal_queries = False
    await removal_state.require_member_access_not_revoked(MEMBER_ID)


# ---------------------------------------------------------------------------
# 4. Monotonic invalidation fences (member_removal_state & invites 60s cache) + Redis
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_member_removal_cache_monotonic_fence_blocks_stale_backfill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now_box = [200.0]
    monkeypatch.setattr(removal_state, "_monotonic", lambda: now_box[0])

    db_gate = asyncio.Event()
    db_started = asyncio.Event()
    calls = 0

    async def _slow_phase(user_id: str, *, conn: Any = None) -> str | None:
        nonlocal calls
        calls += 1
        if calls == 1:
            db_started.set()
            await db_gate.wait()
            return None  # stale snapshot read before removal committed
        return "trashed"

    monkeypatch.setattr(
        member_removals_db,
        "get_active_removal_phase",
        create_autospec(member_removals_db.get_active_removal_phase, side_effect=_slow_phase),
    )

    # Start read at t=200.0
    in_flight = asyncio.create_task(removal_state.is_user_access_revoked(MEMBER_ID))
    await db_started.wait()

    # Invalidation arrives at t=201.0 while read is still in flight
    now_box[0] = 201.0
    removal_state.handle_member_removal_changed_message(MEMBER_ID.encode("utf-8"))

    # In-flight read completes with stale None -> fence MUST discard backfill
    now_box[0] = 201.5
    db_gate.set()
    assert await in_flight is False
    assert MEMBER_ID not in removal_state._removal_cache

    # Next read at t=202.0 queries DB fresh and sees "trashed" -> True
    now_box[0] = 202.0
    assert await removal_state.is_user_access_revoked(MEMBER_ID) is True
    assert calls == 2


@pytest.mark.asyncio
async def test_invites_positive_member_cache_monotonic_fence_blocks_stale_backfill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")

    now_box = [500.0]
    monkeypatch.setattr(invites_mod.time, "monotonic", lambda: now_box[0])
    invites_mod.reset_team_members_cache_for_test()

    db_gate = asyncio.Event()
    db_started = asyncio.Event()

    async def _slow_members(*, conn: Any = None) -> set[str]:
        db_started.set()
        await db_gate.wait()
        return {"removed@example.com"}

    monkeypatch.setattr(
        members_db,
        "list_local_role_member_emails",
        create_autospec(members_db.list_local_role_member_emails, return_value=set()),
    )
    monkeypatch.setattr(
        members_db,
        "list_roster_pending_emails",
        create_autospec(members_db.list_roster_pending_emails, return_value=set()),
    )
    monkeypatch.setattr(
        members_db,
        "list_member_emails",
        create_autospec(members_db.list_member_emails, side_effect=_slow_members),
    )

    in_flight = asyncio.create_task(invites_mod._fetch_db_roster_emails_live())
    await db_started.wait()

    # Invalidation arrives at t=501.0 (e.g. via access_tiers.handle_user_roles_changed_message)
    now_box[0] = 501.0
    invites_mod.invalidate_team_members_cache(now=now_box[0])

    # Stale DB read returns at t=501.5 -> monotonic fence MUST block writing into _positive_member_cache
    now_box[0] = 501.5
    db_gate.set()
    await in_flight
    assert "removed@example.com" not in invites_mod._positive_member_cache


@pytest.mark.asyncio
async def test_redis_publish_and_user_roles_channel_propagation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    published: list[tuple[str, str]] = []

    class _FakeRedisClient:
        async def publish(self, channel: str, payload: str) -> int:
            published.append((channel, payload))
            return 1

    class _FakeCache:
        enabled = True
        client = _FakeRedisClient()

    monkeypatch.setattr(
        redis_cache_mod,
        "get_cache_client",
        create_autospec(redis_cache_mod.get_cache_client, return_value=_FakeCache()),
    )

    await removal_state.publish_member_removal_changed(MEMBER_ID)
    assert published == [(removal_state.MEMBER_REMOVAL_CHANGED_CHANNEL, MEMBER_ID)]

    # Populate both caches, then fire access_tiers.handle_user_roles_changed_message
    removal_state._removal_cache[MEMBER_ID] = (None, 1e12)
    invites_mod.record_team_member_cached("member@example.com")
    wake = asyncio.Event()
    removal_state.register_revocation_wake_event(MEMBER_ID, wake)
    try:
        access_tiers_mod.handle_user_roles_changed_message(MEMBER_ID.encode("utf-8"))
        assert MEMBER_ID not in removal_state._removal_cache
        assert "member@example.com" not in invites_mod._positive_member_cache
        assert wake.is_set()
    finally:
        removal_state.unregister_revocation_wake_event(MEMBER_ID, wake)


@pytest.mark.asyncio
async def test_redis_user_roles_channel_listener_invalidates_member_removal_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Messages on ``dalton:user_roles:changed`` reach ``handle_member_removal_changed_message``
    via ``access_tiers._listen_user_roles_channel`` and evict only the targeted user's cache."""
    db = FakeMemberRemovalDB()
    _wire_fake_db(monkeypatch, db)
    monkeypatch.setattr(
        access_tiers_mod,
        "_refresh_lkg_after_broadcast",
        create_autospec(access_tiers_mod._refresh_lkg_after_broadcast, return_value=None),
    )

    # Warm removal cache on Worker B for both MEMBER_ID and unrelated NO_ROLE_ID
    assert await removal_state.is_user_access_revoked(MEMBER_ID) is False
    assert await removal_state.is_user_access_revoked(NO_ROLE_ID) is False
    assert MEMBER_ID in removal_state._removal_cache
    assert NO_ROLE_ID in removal_state._removal_cache

    # Worker A inserts a blocking removal row in Postgres for MEMBER_ID
    await member_removals_db.insert_member_removal(
        target_user_id=MEMBER_ID,
        actor_user_id=ADMIN_ID,
        mode="trash_30d",
        phase="trashed",
        previous_tier="internal",
        email_snapshot="member@example.com",
    )

    # Simulate Redis Pub/Sub delivering a message on dalton:user_roles:changed
    subscribed: list[str] = []
    messages: list[dict[str, Any] | None] = [
        {
            "type": "message",
            "channel": access_tiers_mod.USER_ROLES_CHANGED_CHANNEL.encode("utf-8"),
            "data": MEMBER_ID.encode("utf-8"),
        }
    ]

    class _PubSubProto:
        async def subscribe(self, *channels: str) -> None: ...
        async def get_message(
            self, ignore_subscribe_messages: bool = True, timeout: float = 0.0
        ) -> dict[str, Any] | None: ...
        async def aclose(self) -> None: ...

    class _ClientProto:
        def pubsub(self) -> _PubSubProto: ...

    pubsub = create_autospec(_PubSubProto, instance=True)

    async def _subscribe(*channels: str) -> None:
        subscribed.extend(channels)

    async def _get_message(
        ignore_subscribe_messages: bool = True, timeout: float = 0.0
    ) -> dict[str, Any] | None:
        if messages:
            return messages.pop(0)
        raise asyncio.CancelledError()

    pubsub.subscribe.side_effect = _subscribe
    pubsub.get_message.side_effect = _get_message
    pubsub.aclose.return_value = None

    client = create_autospec(_ClientProto, instance=True)
    client.pubsub.return_value = pubsub

    wake_target = asyncio.Event()
    wake_other = asyncio.Event()
    removal_state.register_revocation_wake_event(MEMBER_ID, wake_target)
    removal_state.register_revocation_wake_event(NO_ROLE_ID, wake_other)
    try:
        with pytest.raises(asyncio.CancelledError):
            await access_tiers_mod._listen_user_roles_channel(client)

        assert subscribed == [removal_state.MEMBER_REMOVAL_CHANGED_CHANNEL]
        assert MEMBER_ID not in removal_state._removal_cache
        assert NO_ROLE_ID in removal_state._removal_cache
        assert wake_target.is_set()
        assert not wake_other.is_set()
    finally:
        removal_state.unregister_revocation_wake_event(MEMBER_ID, wake_target)
        removal_state.unregister_revocation_wake_event(NO_ROLE_ID, wake_other)

    # Next check on Worker B hits Postgres fresh and sees the revoked state immediately
    assert await removal_state.is_user_access_revoked(MEMBER_ID) is True


# ---------------------------------------------------------------------------
# 5. Established chat SSE and market-data WebSocket revocation (supabase & local)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_supabase_established_sse_stream_closes_on_broadcast_and_periodic_poll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")

    db = FakeMemberRemovalDB()
    _wire_fake_db(monkeypatch, db)

    # A) Silent established SSE stream wakes IMMEDIATELY on Redis invalidation broadcast
    #    (even with long 30s interval!)
    first_yielded = asyncio.Event()

    async def _silent_stream():
        yield "data: first\n\n"
        first_yielded.set()
        await asyncio.sleep(60.0)
        yield "data: leaked\n\n"

    wrapped = dispatch_mod.wrap_local_sse_stream(
        _silent_stream(),
        _make_request(),
        MEMBER_ID,
        interval_seconds=30.0,
    )

    collected: list[str] = []

    async def _consume() -> None:
        async for chunk in wrapped:
            collected.append(chunk)

    consumer = asyncio.create_task(_consume())
    await asyncio.wait_for(first_yielded.wait(), timeout=2.0)

    await member_removals_db.insert_member_removal(
        target_user_id=MEMBER_ID,
        actor_user_id=ADMIN_ID,
        mode="trash_30d",
        phase="trashed",
        previous_tier="internal",
        email_snapshot="member@example.com",
    )
    # Trigger Redis broadcast handler -> should terminate silent stream promptly
    removal_state.handle_member_removal_changed_message(MEMBER_ID)
    await asyncio.wait_for(consumer, timeout=2.0)
    assert collected == ["data: first\n\n"]

    # B) Missed broadcast: periodic recheck still closes reconnect watch & stream
    db.removals.clear()
    watch = dispatch_mod.create_local_sse_session_watch(
        _make_request(), MEMBER_ID, interval_seconds=0.05
    )
    assert watch is not None
    assert await watch.ok(force=True) is True

    await member_removals_db.insert_member_removal(
        target_user_id=MEMBER_ID,
        actor_user_id=ADMIN_ID,
        mode="seal_external",
        phase="sealed",
        previous_tier="external",
        email_snapshot="member@example.com",
    )
    await asyncio.sleep(0.08)
    assert await watch.ok() is False


@pytest.mark.asyncio
async def test_supabase_established_market_data_ws_closes_1008_on_removal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")

    db = FakeMemberRemovalDB()
    _wire_fake_db(monkeypatch, db)

    monkeypatch.setattr(
        dalton_auth,
        "_ensure_dalton_auth_ready",
        create_autospec(dalton_auth._ensure_dalton_auth_ready, return_value=None),
    )
    monkeypatch.setattr(
        jwt_bearer,
        "_decode_token",
        create_autospec(jwt_bearer._decode_token, return_value=AuthInfo(user_id=MEMBER_ID)),
    )
    monkeypatch.setattr(
        members_db,
        "list_local_role_member_emails",
        create_autospec(members_db.list_local_role_member_emails, return_value={"member@example.com"}),
    )
    monkeypatch.setattr(
        members_db,
        "list_roster_pending_emails",
        create_autospec(members_db.list_roster_pending_emails, return_value=set()),
    )
    monkeypatch.setattr(
        members_db,
        "list_member_emails",
        create_autospec(members_db.list_member_emails, return_value={"member@example.com"}),
    )
    monkeypatch.setattr(
        members_db,
        "has_pending_role_by_uuid",
        create_autospec(members_db.has_pending_role_by_uuid, return_value=False),
    )

    token = _make_jwt(MEMBER_ID, "member@example.com")
    ws = _make_websocket(headers={"authorization": f"Bearer {token}"})

    uid = await dalton_auth.authenticate_dalton_websocket(ws)
    assert uid == MEMBER_ID
    assert ws.state.dalton_user_id == MEMBER_ID
    assert await dispatch_mod.check_ws_local_session_or_close(ws) is True

    # Start WS watcher with long poll interval -> broadcast wakeup must close with 1008 immediately
    disconnected = asyncio.Event()
    watch_task = dispatch_mod.start_ws_session_revocation_watch(
        ws, disconnected, interval_seconds=30.0
    )
    assert watch_task is not None

    await member_removals_db.insert_member_removal(
        target_user_id=MEMBER_ID,
        actor_user_id=ADMIN_ID,
        mode="trash_30d",
        phase="trashed",
        previous_tier="internal",
        email_snapshot="member@example.com",
    )
    removal_state.handle_member_removal_changed_message(MEMBER_ID)

    await asyncio.wait_for(disconnected.wait(), timeout=2.0)
    await asyncio.wait_for(watch_task, timeout=2.0)
    ws.close.assert_awaited_once()
    close_kwargs = ws.close.call_args.kwargs
    assert close_kwargs["code"] == status.WS_1008_POLICY_VIOLATION

    # Missed broadcast case: short poll interval still closes WS with 1008
    ws2 = _make_websocket()
    ws2.state.dalton_user_id = MEMBER_ID
    disconnected2 = asyncio.Event()
    watch_task2 = dispatch_mod.start_ws_session_revocation_watch(
        ws2, disconnected2, interval_seconds=0.05
    )
    assert watch_task2 is not None
    await asyncio.wait_for(disconnected2.wait(), timeout=2.0)
    await asyncio.wait_for(watch_task2, timeout=2.0)
    ws2.close.assert_awaited_once()
    assert ws2.close.call_args.kwargs["code"] == status.WS_1008_POLICY_VIOLATION


@pytest.mark.asyncio
async def test_local_mode_established_ws_closes_1008_when_ledger_row_inserted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", "local")
    monkeypatch.setenv("JWT_SIGNING_SECRET", TEST_JWT_SECRET)

    db = FakeMemberRemovalDB()
    db.add_local_user(
        user_id=MEMBER_ID,
        email="member@example.com",
        password="StrongPassword!123",
        tier="internal",
    )
    _wire_fake_db(monkeypatch, db)

    login = await sessions_mod.authenticate_local_login(
        identifier="member@example.com",
        password="StrongPassword!123",
        client_ip="127.0.0.1",
    )

    ws = _make_websocket()
    ws.state.local_user_id = MEMBER_ID
    ws.state.local_session_id = login.session_id
    ws.state.dalton_user_id = MEMBER_ID

    assert await dispatch_mod.check_ws_local_session_or_close(ws) is True

    # Insert ledger row without revoking the session row -> WS recheck still closes 1008
    await member_removals_db.insert_member_removal(
        target_user_id=MEMBER_ID,
        actor_user_id=ADMIN_ID,
        mode="transfer_to_admin",
        phase="transferring",
        previous_tier="internal",
        email_snapshot="member@example.com",
    )
    assert await dispatch_mod.check_ws_local_session_or_close(ws) is False
    ws.close.assert_awaited_once()
    assert ws.close.call_args.kwargs["code"] == status.WS_1008_POLICY_VIOLATION


# ---------------------------------------------------------------------------
# 6. Round 3 regressions: idle reconnect/watch broadcast close, single-SQL
#    session verify + per-request dedup, logout unblocked, DB-error keep-alive
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reconnect_and_watch_sse_routes_close_immediately_when_idle_on_broadcast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GET /threads/{id}/messages/stream and /watch close immediately on removal broadcast while idle."""
    import src.server.app.threads.messaging as messaging_mod
    import src.server.handlers.chat as chat_handlers_mod
    import src.server.handlers.chat.reconnect_admission as reconnect_adm_mod
    import src.server.services.report_back.handoff.core as handoff_core_mod

    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")

    db = FakeMemberRemovalDB()
    _wire_fake_db(monkeypatch, db)

    monkeypatch.setattr(
        messaging_mod,
        "thread_access",
        create_autospec(
            messaging_mod.thread_access,
            return_value=SimpleNamespace(kind="owner", is_shared=False),
        ),
    )
    monkeypatch.setattr(
        reconnect_adm_mod,
        "classify_reconnect",
        create_autospec(reconnect_adm_mod.classify_reconnect, return_value="run-1"),
    )

    # 1. Idle GET /threads/{id}/messages/stream closes promptly on broadcast
    reconnect_idle = asyncio.Event()

    async def _idle_reconnect(*_args: Any, **_kwargs: Any):
        yield "event: ping\ndata: first\n\n"
        reconnect_idle.set()
        await asyncio.sleep(60.0)
        yield "event: leaked\ndata: never\n\n"

    monkeypatch.setattr(
        chat_handlers_mod,
        "reconnect_to_workflow_stream",
        create_autospec(
            chat_handlers_mod.reconnect_to_workflow_stream,
            side_effect=_idle_reconnect,
        ),
    )

    resp = await messaging_mod.reconnect_to_stream(
        thread_id="thread-1",
        x_user_id=MEMBER_ID,
        last_event_id=None,
        last_event_id_header=None,
        run_id=None,
        request=_make_request(),
    )
    reconnect_chunks: list[str] = []

    async def _read_reconnect() -> None:
        async for chunk in resp.body_iterator:
            reconnect_chunks.append(
                chunk.decode("utf-8") if isinstance(chunk, bytes) else str(chunk)
            )

    reader = asyncio.create_task(_read_reconnect())
    await asyncio.wait_for(reconnect_idle.wait(), timeout=2.0)

    await member_removals_db.insert_member_removal(
        target_user_id=MEMBER_ID,
        actor_user_id=ADMIN_ID,
        mode="trash_30d",
        phase="trashed",
        previous_tier="internal",
        email_snapshot="member@example.com",
    )
    removal_state.handle_member_removal_changed_message(MEMBER_ID)
    await asyncio.wait_for(reader, timeout=2.0)
    assert any("first" in c for c in reconnect_chunks)
    assert not any("leaked" in c for c in reconnect_chunks)

    # 2. Idle GET /threads/{id}/watch closes promptly on broadcast (emitting timeout frame)
    db.removals.clear()
    removal_state.reset_member_removal_cache_for_test()
    watch_idle = asyncio.Event()

    async def _idle_watch_wakes(*_args: Any, **_kwargs: Any):
        yield ": ping\n\n"
        watch_idle.set()
        await asyncio.sleep(60.0)
        yield "event: workflow_started\ndata: leaked\n\n"

    monkeypatch.setattr(
        handoff_core_mod,
        "watch_wakes",
        create_autospec(handoff_core_mod.watch_wakes, side_effect=_idle_watch_wakes),
    )

    watch_resp = await messaging_mod.watch_thread(
        thread_id="thread-1",
        x_user_id=MEMBER_ID,
        request=_make_request(),
    )
    watch_chunks: list[str] = []

    async def _read_watch() -> None:
        async for chunk in watch_resp.body_iterator:
            watch_chunks.append(
                chunk.decode("utf-8") if isinstance(chunk, bytes) else str(chunk)
            )

    watch_reader = asyncio.create_task(_read_watch())
    await asyncio.wait_for(watch_idle.wait(), timeout=2.0)

    await member_removals_db.insert_member_removal(
        target_user_id=MEMBER_ID,
        actor_user_id=ADMIN_ID,
        mode="seal_external",
        phase="sealed",
        previous_tier="external",
        email_snapshot="member@example.com",
    )
    removal_state.handle_member_removal_changed_message(MEMBER_ID)
    await asyncio.wait_for(watch_reader, timeout=2.0)
    assert any("event: timeout" in c for c in watch_chunks)
    assert not any("leaked" in c for c in watch_chunks)


@pytest.mark.asyncio
async def test_single_sql_session_verify_and_per_request_dedup_and_no_ws_per_message_db(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify local session check uses 1 SQL, same request checks ledger once, and WS loop skips per-message DB checks."""
    import inspect
    from src.server.app import market_data_ws

    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", "local")
    monkeypatch.setenv("JWT_SIGNING_SECRET", TEST_JWT_SECRET)
    monkeypatch.setattr(api_utils, "HOST_MODE", "oss")
    monkeypatch.setattr(api_utils, "_SERVICE_TOKEN", TEST_SERVICE_TOKEN)
    monkeypatch.setattr(
        membership_service,
        "teams_door_open",
        create_autospec(membership_service.teams_door_open, return_value=False),
    )

    db = FakeMemberRemovalDB()
    db.add_local_user(
        user_id=MEMBER_ID,
        email="member@example.com",
        password="StrongPassword!123",
        tier="internal",
    )
    _wire_fake_db(monkeypatch, db)

    login = await sessions_mod.authenticate_local_login(
        identifier="member@example.com",
        password="StrongPassword!123",
        client_ip="127.0.0.1",
    )

    # 1. Local get_current_user_id -> verify_local_session_active (1 SQL) -> admit_caller (0 extra ledger queries)
    removal_state.reset_member_removal_cache_for_test()
    db.removal_query_count = 0
    local_req = _make_request()
    creds = HTTPAuthorizationCredentials(scheme="Bearer", credentials=login.access_token)
    resolved = await api_utils.get_current_user_id(request=local_req, credentials=creds)
    assert resolved == MEMBER_ID
    assert db.removal_query_count == 0
    # Calling admit_caller again on the same request still performs 0 queries
    await api_utils.admit_caller(local_req, MEMBER_ID)
    assert db.removal_query_count == 0

    # 2. Service-token get_current_user_id checks ledger once (even if cache cleared mid-request)
    removal_state.reset_member_removal_cache_for_test()
    db.removal_query_count = 0
    svc_req = _make_request(
        {"X-Service-Token": TEST_SERVICE_TOKEN, "X-User-Id": MEMBER_ID}
    )
    assert await api_utils.get_current_user_id(request=svc_req, credentials=None) == MEMBER_ID
    assert db.removal_query_count == 1
    removal_state.reset_member_removal_cache_for_test()
    await api_utils.admit_caller(svc_req, MEMBER_ID)
    assert db.removal_query_count == 1

    # 3. Market data WS inbound control loop does not call check_ws_local_session_or_close
    ws_source = inspect.getsource(market_data_ws)
    assert "check_ws_local_session_or_close" not in ws_source
    assert "start_ws_session_revocation_watch" in ws_source


@pytest.mark.asyncio
async def test_logout_remains_allowed_for_removed_member_and_db_outage_does_not_block_logout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """revoke_session_for_logout must not be gated on dalton_member_removals."""
    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", "local")
    monkeypatch.setenv("JWT_SIGNING_SECRET", TEST_JWT_SECRET)

    db = FakeMemberRemovalDB()
    db.add_local_user(
        user_id=MEMBER_ID,
        email="member@example.com",
        password="StrongPassword!123",
        tier="internal",
    )
    _wire_fake_db(monkeypatch, db)

    login = await sessions_mod.authenticate_local_login(
        identifier="member@example.com",
        password="StrongPassword!123",
        client_ip="127.0.0.1",
    )

    # Mark member as removed AND simulate removal-table errors: logout must still succeed
    await member_removals_db.insert_member_removal(
        target_user_id=MEMBER_ID,
        actor_user_id=ADMIN_ID,
        mode="trash_30d",
        phase="trashed",
        previous_tier="internal",
        email_snapshot="member@example.com",
    )
    db.fail_removal_queries = True

    outcome = await sessions_mod.revoke_session_for_logout(login.refresh_token)
    assert outcome == "revoked"
    assert db.sessions[login.session_id]["revoked_at"] is not None


@pytest.mark.asyncio
async def test_long_lived_sse_and_ws_stay_open_on_transient_db_error_and_close_only_on_confirmed_removal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Transient DB errors during periodic SSE/WS rechecks keep connections alive; confirmed removal closes them."""
    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")

    db = FakeMemberRemovalDB()
    _wire_fake_db(monkeypatch, db)

    # 1. Supabase SSE watch: DB failure keeps stream alive; confirmed removal closes it
    watch = dispatch_mod.create_local_sse_session_watch(
        _make_request(), MEMBER_ID, interval_seconds=0.05
    )
    assert watch is not None

    db.fail_removal_queries = True
    assert await watch.ok(force=True) is True

    # 2. Supabase WS check: DB failure keeps socket open (never calls ws.close)
    ws = _make_websocket()
    ws.state.dalton_user_id = MEMBER_ID
    assert await dispatch_mod.check_ws_local_session_or_close(ws) is True
    ws.close.assert_not_awaited()

    # 3. Once DB recovers with a confirmed blocking row, both SSE watch and WS close
    db.fail_removal_queries = False
    await member_removals_db.insert_member_removal(
        target_user_id=MEMBER_ID,
        actor_user_id=ADMIN_ID,
        mode="trash_30d",
        phase="trashed",
        previous_tier="internal",
        email_snapshot="member@example.com",
    )
    assert await watch.ok(force=True) is False
    assert await dispatch_mod.check_ws_local_session_or_close(ws) is False
    ws.close.assert_awaited_once()
    assert ws.close.call_args.kwargs["code"] == status.WS_1008_POLICY_VIOLATION

    # 4. Local mode: transient DB 503 also keeps established SSE watch and WS open
    monkeypatch.setenv("DALTON_AUTH_MODE", "local")
    monkeypatch.setenv("JWT_SIGNING_SECRET", TEST_JWT_SECRET)
    db.removals.clear()
    db.add_local_user(
        user_id=NO_ROLE_ID,
        email="localok@example.com",
        password="StrongPassword!123",
        tier="internal",
    )
    login = await sessions_mod.authenticate_local_login(
        identifier="localok@example.com",
        password="StrongPassword!123",
        client_ip="127.0.0.1",
    )
    local_watch = dispatch_mod.LocalSSESessionWatch(
        user_id=NO_ROLE_ID, session_id=login.session_id, auth_mode="local"
    )
    local_ws = _make_websocket()
    local_ws.state.local_user_id = NO_ROLE_ID
    local_ws.state.local_session_id = login.session_id

    db.fail_removal_queries = True
    assert await local_watch.ok(force=True) is True
    assert await dispatch_mod.check_ws_local_session_or_close(local_ws) is True
    local_ws.close.assert_not_awaited()


# ---------------------------------------------------------------------------
# 7. Round 4 regressions: initial-open broadcast race, WS immediate check,
#    initial-open fail-closed cleanup, and local logout invalidation broadcast
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_broadcast_during_initial_sse_check_rechecks_and_blocks_replay_frames(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Broadcast arriving while the initial SSE ledger query is in flight forces a re-check
    so zero replay frames leak to a removed member on /messages/stream or /watch."""
    import src.server.app.threads.messaging as messaging_mod
    import src.server.handlers.chat as chat_handlers_mod
    import src.server.handlers.chat.reconnect_admission as reconnect_adm_mod

    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")

    first_check_started = asyncio.Event()
    release_first_check = asyncio.Event()
    calls = 0

    async def _racy_is_revoked(
        user_id: str | None, *, conn: Any = None, bypass_cache: bool = False
    ) -> bool:
        nonlocal calls
        calls += 1
        if calls == 1:
            first_check_started.set()
            await release_first_check.wait()
            # Stale pre-removal snapshot returned after broadcast already landed
            return False
        # Fresh post-removal snapshot
        return True

    monkeypatch.setattr(
        dispatch_mod,
        "is_user_access_revoked",
        create_autospec(dispatch_mod.is_user_access_revoked, side_effect=_racy_is_revoked),
    )
    monkeypatch.setattr(
        messaging_mod,
        "thread_access",
        create_autospec(
            messaging_mod.thread_access,
            return_value=SimpleNamespace(kind="owner", is_shared=False),
        ),
    )
    monkeypatch.setattr(
        reconnect_adm_mod,
        "classify_reconnect",
        create_autospec(reconnect_adm_mod.classify_reconnect, return_value="run-1"),
    )

    stream_started = False

    async def _replay_stream(*_args: Any, **_kwargs: Any):
        nonlocal stream_started
        stream_started = True
        yield "event: message_chunk\ndata: secret-replay\n\n"

    monkeypatch.setattr(
        chat_handlers_mod,
        "reconnect_to_workflow_stream",
        create_autospec(
            chat_handlers_mod.reconnect_to_workflow_stream,
            side_effect=_replay_stream,
        ),
    )

    resp = await messaging_mod.reconnect_to_stream(
        thread_id="thread-racy",
        x_user_id=MEMBER_ID,
        last_event_id=None,
        last_event_id_header=None,
        run_id=None,
        request=_make_request(),
    )

    collected: list[str] = []

    async def _consume() -> None:
        async for chunk in resp.body_iterator:
            collected.append(
                chunk.decode("utf-8") if isinstance(chunk, bytes) else str(chunk)
            )

    consumer = asyncio.create_task(_consume())
    await asyncio.wait_for(first_check_started.wait(), timeout=2.0)

    # Removal broadcast arrives WHILE the initial ledger query is still in flight
    removal_state.handle_member_removal_changed_message(MEMBER_ID)
    release_first_check.set()

    await asyncio.wait_for(consumer, timeout=2.0)
    assert calls >= 2
    assert stream_started is False
    assert collected == []


@pytest.mark.asyncio
async def test_ws_watcher_verifies_immediately_after_register_before_periodic_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A removal occurring during websocket.accept() (before watcher start) is caught
    immediately on watcher startup without waiting for the 30s poll interval."""
    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")

    db = FakeMemberRemovalDB()
    _wire_fake_db(monkeypatch, db)

    # Removal already committed before watcher registers (no subsequent broadcast arrives)
    await member_removals_db.insert_member_removal(
        target_user_id=MEMBER_ID,
        actor_user_id=ADMIN_ID,
        mode="trash_30d",
        phase="trashed",
        previous_tier="internal",
        email_snapshot="member@example.com",
    )

    ws = _make_websocket()
    ws.state.dalton_user_id = MEMBER_ID
    disconnected = asyncio.Event()
    initial_checked = asyncio.Event()

    watch_task = dispatch_mod.start_ws_session_revocation_watch(
        ws,
        disconnected,
        interval_seconds=30.0,
        initial_checked=initial_checked,
    )
    assert watch_task is not None
    await asyncio.wait_for(initial_checked.wait(), timeout=2.0)
    await asyncio.wait_for(disconnected.wait(), timeout=2.0)
    await asyncio.wait_for(watch_task, timeout=2.0)
    ws.close.assert_awaited_once()
    assert ws.close.call_args.kwargs["code"] == status.WS_1008_POLICY_VIOLATION


@pytest.mark.asyncio
async def test_initial_sse_open_error_fails_closed_and_runs_on_initial_reject(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Initial pre-stream SSE check fails closed on DB error and invokes on_initial_reject;
    keep-alive on DB error applies only after the stream is established."""
    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")

    db = FakeMemberRemovalDB()
    db.fail_removal_queries = True
    _wire_fake_db(monkeypatch, db)

    rejected = False
    stream_entered = False

    async def _on_reject() -> None:
        nonlocal rejected
        rejected = True

    async def _chat_stream():
        nonlocal stream_entered
        stream_entered = True
        yield "data: should-not-start\n\n"

    wrapped = dispatch_mod.wrap_local_sse_stream(
        _chat_stream(),
        _make_request(),
        MEMBER_ID,
        interval_seconds=30.0,
        on_initial_reject=_on_reject,
    )
    chunks = [chunk async for chunk in wrapped]
    assert chunks == []
    assert rejected is True
    assert stream_entered is False


@pytest.mark.asyncio
async def test_local_logout_broadcasts_invalidation_and_wakes_idle_watch_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """revoke_session_for_logout publishes an invalidation broadcast so idle /watch closes immediately."""
    import src.server.app.threads.messaging as messaging_mod
    import src.server.services.report_back.handoff.core as handoff_core_mod

    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", "local")
    monkeypatch.setenv("JWT_SIGNING_SECRET", TEST_JWT_SECRET)

    db = FakeMemberRemovalDB()
    db.add_local_user(
        user_id=MEMBER_ID,
        email="member@example.com",
        password="StrongPassword!123",
        tier="internal",
    )
    _wire_fake_db(monkeypatch, db)

    published: list[tuple[str, str]] = []

    class _FakeRedisClient:
        async def publish(self, channel: str, payload: str) -> int:
            published.append((channel, payload))
            return 1

    class _FakeCache:
        enabled = True
        client = _FakeRedisClient()

    monkeypatch.setattr(
        redis_cache_mod,
        "get_cache_client",
        create_autospec(redis_cache_mod.get_cache_client, return_value=_FakeCache()),
    )

    login = await sessions_mod.authenticate_local_login(
        identifier="member@example.com",
        password="StrongPassword!123",
        client_ip="127.0.0.1",
    )

    monkeypatch.setattr(
        messaging_mod,
        "thread_access",
        create_autospec(
            messaging_mod.thread_access,
            return_value=SimpleNamespace(kind="owner", is_shared=False),
        ),
    )

    watch_idle = asyncio.Event()

    async def _idle_watch_wakes(*_args: Any, **_kwargs: Any):
        yield ": ping\n\n"
        watch_idle.set()
        await asyncio.sleep(60.0)
        yield "event: workflow_started\ndata: leaked-after-logout\n\n"

    monkeypatch.setattr(
        handoff_core_mod,
        "watch_wakes",
        create_autospec(handoff_core_mod.watch_wakes, side_effect=_idle_watch_wakes),
    )

    watch_resp = await messaging_mod.watch_thread(
        thread_id="thread-logout",
        x_user_id=MEMBER_ID,
        request=_make_request(session_id=login.session_id),
    )
    watch_chunks: list[str] = []

    async def _read_watch() -> None:
        async for chunk in watch_resp.body_iterator:
            watch_chunks.append(
                chunk.decode("utf-8") if isinstance(chunk, bytes) else str(chunk)
            )

    reader = asyncio.create_task(_read_watch())
    await asyncio.wait_for(watch_idle.wait(), timeout=2.0)

    # Local logout revokes session AND broadcasts invalidation -> idle /watch closes immediately
    outcome = await sessions_mod.revoke_session_for_logout(login.refresh_token)
    assert outcome == "revoked"
    assert published == [(removal_state.MEMBER_REMOVAL_CHANGED_CHANNEL, MEMBER_ID)]

    await asyncio.wait_for(reader, timeout=2.0)
    assert any("event: timeout" in c for c in watch_chunks)
    assert not any("leaked-after-logout" in c for c in watch_chunks)
