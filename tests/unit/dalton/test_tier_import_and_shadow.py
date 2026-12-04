"""Unit tests for Lane 198 Step 1 (Round 2 structural adjustments):
- d073 migration (dedicated dalton_roster_pending + dalton_pending_roles_by_uuid, untouched dalton_members)
- Unsealed startup roster import (recomputes env_import + member_seed, preserves local/manual roles, never writes dalton_members)
- Email key normalization (update-then-insert on LOWER(BTRIM), never leaves duplicate rows)
- Invite redemption does NOT pre-create users row; first /auth/sync creates user, timezone, auth_provider, default preferences & seeds role
- First-login seeding acquires NO global advisory lock and NO FOR UPDATE on dalton_roster_import_state, and NEVER grants admin by email
- Online decision functions do NOT touch any new tables in Step 1
- Background batch shadow audit uses independent read-only connection + statement_timeout, checks all 4 dimensions, aligns allowlist-outside PM to 'removed' and skips holder/primary_admin when PM[0] is absent.

All test doubles use ``unittest.mock.create_autospec`` and make no real network calls.
No real Everflow member emails or UUIDs appear anywhere in this file.
"""

from __future__ import annotations

import copy
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import pytest
from psycopg import AsyncConnection, AsyncCursor

import src.dalton.access_tiers as access_tiers_mod
import src.dalton.auth as dalton_auth_mod
import src.dalton.auth.bootstrap as bootstrap_mod
import src.dalton.auth.roles as roles_mod
import src.dalton.auth.tier_shadow as tier_shadow_mod
import src.dalton.credentials as cred_mod
import src.dalton.database.members as members_db
import src.dalton.invites as invites_mod
import src.dalton.settings as settings_mod
from src.config import settings as app_settings
from src.dalton.company_identity import COMPANY_SYSTEM_EMAIL, COMPANY_SYSTEM_USER_ID
from src.server.app import users as users_app
from src.server.auth.jwt_bearer import AuthInfo
from src.server.database import user as user_db

PM0_ID = "11111111-aaaa-4111-8111-111111111111"
PM1_ID = "22222222-bbbb-4222-8222-222222222222"
PM_PENDING_ID = "33333333-cccc-4333-8333-333333333333"
INTERNAL_ID = "44444444-dddd-4444-8444-444444444444"
INVITED_EXT_ID = "55555555-eeee-4555-8555-555555555555"
INVITED_UPGRADED_ID = "66666666-ffff-4666-8666-666666666666"
OUTSIDER_ID = "77777777-1111-4777-8777-777777777777"
EMPTY_EMAIL_ID = "88888888-2222-4888-8888-888888888888"
NEW_INVITEE_ID = "99999999-3333-4999-8999-999999999999"
SPOOF_UUID = "aaaaaaaa-4444-4aaa-8aaa-aaaaaaaaaaaa"
LOCAL_ADMIN_ID = "bbbbbbbb-5555-4bbb-8bbb-bbbbbbbbbbbb"
_ORIG_GET_DB_CONNECTION = roles_mod.get_db_connection


class FakeRosterDB:
    """In-memory transactional fake of users + d016/d047/d073 tables using create_autospec."""

    def __init__(self) -> None:
        self.users: dict[str, dict[str, Any]] = {}
        self.preferences: dict[str, dict[str, Any]] = {}
        self.members: dict[str, dict[str, Any]] = {}  # raw email key (may be untrimmed)
        self.roster_pending: dict[str, dict[str, Any]] = {}  # key: email_norm (may be unnormalized for tests)
        self.pending_uuid_roles: dict[str, dict[str, Any]] = {}  # key: user_id
        self.roles: dict[str, dict[str, Any]] = {}  # key: user_id
        self.holder: dict[str, Any] | None = None
        self.import_state: dict[str, Any] | None = None
        self.audit: list[dict[str, Any]] = []
        self.invites_queried: int = 0
        self.advisory_locks: list[int] = []
        self.state_for_update_locks: int = 0
        self.lock_timeouts: list[str] = []
        self.sql_log: list[str] = []

    def _snapshot(self) -> dict[str, Any]:
        return copy.deepcopy(
            {
                "users": self.users,
                "preferences": self.preferences,
                "members": self.members,
                "roster_pending": self.roster_pending,
                "pending_uuid_roles": self.pending_uuid_roles,
                "roles": self.roles,
                "holder": self.holder,
                "import_state": self.import_state,
                "audit": self.audit,
            }
        )

    def _restore(self, snap: dict[str, Any]) -> None:
        self.users = snap["users"]
        self.preferences = snap["preferences"]
        self.members = snap["members"]
        self.roster_pending = snap["roster_pending"]
        self.pending_uuid_roles = snap["pending_uuid_roles"]
        self.roles = snap["roles"]
        self.holder = snap["holder"]
        self.import_state = snap["import_state"]
        self.audit = snap["audit"]

    def make_get_db_connection(self) -> Any:
        db = self

        @asynccontextmanager
        async def _get_db_connection(conn: Any = None):
            if conn is not None:
                yield conn
                return

            async def _execute(cur: Any, query: Any, params: Any = None, **_: Any) -> Any:
                sql = " ".join(str(query).split())
                p = tuple(params) if params is not None else ()
                cur._rows = []
                db.sql_log.append(sql)

                if "dalton_invites" in sql:
                    db.invites_queried += 1

                # Faithfully enforce PostgreSQL's empty-array typing error on untyped ANY(%s)
                if "ANY(%s)" in sql and any(isinstance(arg, (list, tuple)) and len(arg) == 0 for arg in p):
                    raise RuntimeError("could not determine data type of parameter $1")

                if sql.startswith("SET LOCAL lock_timeout"):
                    db.lock_timeouts.append(sql)
                    return cur
                if sql.startswith("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY"):
                    return cur
                if sql.startswith("SET statement_timeout"):
                    return cur

                if "pg_advisory_xact_lock" in sql:
                    db.advisory_locks.append(int(p[0]))
                    cur._rows = [{"pg_advisory_xact_lock": None}]
                    return cur

                # --- dalton_roster_import_state ---
                if "FROM dalton_roster_import_state" in sql and sql.startswith("SELECT"):
                    if "FOR UPDATE" in sql:
                        db.state_for_update_locks += 1
                    if db.import_state is not None:
                        cur._rows = [copy.deepcopy(db.import_state)]
                    return cur
                if "INSERT INTO dalton_roster_import_state" in sql:
                    db.import_state = {
                        "singleton_id": 1,
                        "roles_sealed": bool(p[0]),
                        "holder_sealed": bool(p[1]),
                        "imported_at": datetime.now(timezone.utc),
                    }
                    return cur
                if "UPDATE dalton_roster_import_state" in sql:
                    if db.import_state is not None and "holder_sealed = TRUE" in sql:
                        db.import_state["holder_sealed"] = True
                    return cur

                # --- dalton_roster_pending ---
                if sql == "DELETE FROM dalton_roster_pending":
                    db.roster_pending.clear()
                    return cur
                if "DELETE FROM dalton_roster_pending" in sql and "NOT (LOWER(BTRIM(email_norm)) = ANY" in sql:
                    keep = {str(e).strip().lower() for e in p[0]}
                    for k in list(db.roster_pending.keys()):
                        if k.strip().lower() not in keep:
                            del db.roster_pending[k]
                    return cur
                if "DELETE FROM dalton_roster_pending" in sql and "email_norm <> %s" in sql:
                    norm = str(p[0]).strip().lower()
                    canonical = str(p[1])
                    if canonical in db.roster_pending:
                        for k in list(db.roster_pending.keys()):
                            if k.strip().lower() == norm and k != canonical:
                                del db.roster_pending[k]
                    return cur
                if "UPDATE dalton_roster_pending" in sql:
                    canonical = str(p[0])
                    norm = str(p[1]).strip().lower()
                    matched_keys = [k for k in list(db.roster_pending.keys()) if k.strip().lower() == norm]
                    if matched_keys:
                        for k in matched_keys:
                            del db.roster_pending[k]
                        db.roster_pending[canonical] = {
                            "email_norm": canonical,
                            "initial_tier": "internal",
                        }
                        cur._rows = [{"email_norm": canonical}]
                    return cur
                if "INSERT INTO dalton_roster_pending" in sql:
                    em = str(p[0])
                    db.roster_pending[em] = {
                        "email_norm": em,
                        "initial_tier": "internal",
                    }
                    return cur
                if "SELECT initial_tier FROM dalton_roster_pending" in sql:
                    needle = str(p[0] or "").strip().lower()
                    for k, row in db.roster_pending.items():
                        if k.strip().lower() == needle:
                            cur._rows = [{"initial_tier": row.get("initial_tier")}]
                            break
                    return cur
                if "FROM dalton_roster_pending" in sql and sql.startswith("SELECT"):
                    cur._rows = [
                        {"email": k.strip().lower(), "email_norm": k.strip().lower()}
                        for k in db.roster_pending.keys()
                        if k.strip()
                    ]
                    return cur

                # --- dalton_pending_roles_by_uuid ---
                if "SELECT tier, source, granted_by FROM dalton_pending_roles_by_uuid" in sql:
                    prow = db.pending_uuid_roles.get(str(p[0]))
                    if prow is not None:
                        cur._rows = [dict(prow)]
                    return cur
                if sql == "DELETE FROM dalton_pending_roles_by_uuid WHERE source = 'pending_pm'":
                    for uid in list(db.pending_uuid_roles.keys()):
                        if db.pending_uuid_roles[uid].get("source") == "pending_pm":
                            del db.pending_uuid_roles[uid]
                    return cur
                if "DELETE FROM dalton_pending_roles_by_uuid" in sql and "source = 'pending_pm'" in sql:
                    keep = {str(u) for u in p[0]}
                    for uid in list(db.pending_uuid_roles.keys()):
                        if db.pending_uuid_roles[uid].get("source") == "pending_pm" and uid not in keep:
                            del db.pending_uuid_roles[uid]
                    return cur
                if "DELETE FROM dalton_pending_roles_by_uuid WHERE user_id = %s" in sql:
                    db.pending_uuid_roles.pop(str(p[0]), None)
                    return cur
                if "INSERT INTO dalton_pending_roles_by_uuid" in sql:
                    uid = str(p[0])
                    if "'invite_redeem'" in sql:
                        tier = str(p[1])
                        granted_by = str(p[2])
                        existing = db.pending_uuid_roles.get(uid)
                        if existing is None or existing.get("source") != "pending_pm":
                            db.pending_uuid_roles[uid] = {
                                "user_id": uid,
                                "tier": tier,
                                "source": "invite_redeem",
                                "granted_by": granted_by,
                            }
                    else:
                        db.pending_uuid_roles[uid] = {
                            "user_id": uid,
                            "tier": "admin",
                            "source": "pending_pm",
                            "granted_by": "env_import",
                        }
                    return cur

                # --- users LEFT JOIN dalton_user_roles ---
                if "FROM users u LEFT JOIN dalton_user_roles r" in sql:
                    uid = str(p[0])
                    urow = db.users.get(uid)
                    if urow is not None:
                        rrow = db.roles.get(uid)
                        cur._rows = [
                            {
                                "user_id": uid,
                                "email": str(urow.get("email") or "").strip().lower(),
                                "tier": rrow["tier"] if rrow else None,
                            }
                        ]
                    return cur

                # --- dalton_user_roles JOIN users ---
                if "FROM dalton_user_roles r JOIN users u" in sql:
                    rows = []
                    for uid in db.roles:
                        urow = db.users.get(uid)
                        if urow and str(urow.get("email") or "").strip():
                            rows.append({"email": str(urow["email"]).strip().lower()})
                    cur._rows = rows
                    return cur

                # --- dalton_members ---
                if "INSERT INTO dalton_members" in sql:
                    em = str(p[0]).strip().lower()
                    row = {
                        "email": em,
                        "username": p[1],
                        "source": p[2],
                        "invited_by_user_id": p[3],
                        "created_at": datetime.now(timezone.utc),
                    }
                    db.members[em] = row
                    cur._rows = [dict(row)]
                    return cur
                if "FROM dalton_members" in sql and "WHERE email = %s" in sql:
                    # Main-branch exact match (no BTRIM) on online path
                    needle = str(p[0] or "")
                    mrow = db.members.get(needle)
                    if mrow is not None:
                        cur._rows = [dict(mrow)]
                    return cur
                if "FROM dalton_members" in sql and "WHERE LOWER(BTRIM(email))" in sql:
                    needle = str(p[0] or "").strip().lower()
                    for k, mrow in db.members.items():
                        if k.strip().lower() == needle:
                            cur._rows = [dict(mrow)]
                            break
                    return cur
                if "FROM dalton_members" in sql and sql.startswith("SELECT"):
                    cur._rows = [
                        {"email": k.strip().lower()}
                        for k in db.members.keys()
                        if k.strip()
                    ]
                    return cur

                # --- dalton_user_roles ---
                if "SELECT COUNT(*) AS cnt FROM dalton_user_roles WHERE tier = 'admin'" in sql:
                    cnt = sum(1 for r in db.roles.values() if r.get("tier") == "admin")
                    cur._rows = [{"cnt": cnt}]
                    return cur
                if "SELECT user_id FROM dalton_user_roles WHERE tier = 'admin'" in sql:
                    cur._rows = [
                        {"user_id": uid}
                        for uid, r in sorted(db.roles.items())
                        if r.get("tier") == "admin"
                    ]
                    return cur
                if "SELECT user_id, tier, granted_by FROM dalton_user_roles" in sql:
                    cur._rows = [dict(r) for r in db.roles.values()]
                    return cur
                if "SELECT user_id, tier FROM dalton_user_roles" in sql:
                    cur._rows = [
                        {"user_id": uid, "tier": r["tier"]}
                        for uid, r in sorted(db.roles.items())
                    ]
                    return cur
                if "SELECT tier FROM dalton_user_roles WHERE user_id = %s" in sql:
                    rrow = db.roles.get(str(p[0]))
                    if rrow is not None:
                        cur._rows = [{"tier": rrow["tier"]}]
                    return cur
                if "DELETE FROM dalton_user_roles WHERE granted_by IN ('env_import', 'member_seed')" in sql:
                    for uid in list(db.roles.keys()):
                        if db.roles[uid].get("granted_by") in ("env_import", "member_seed"):
                            del db.roles[uid]
                    return cur
                if "INSERT INTO dalton_user_roles" in sql:
                    uid = str(p[0])
                    if "'env_import'" in sql:
                        tier = str(p[1])
                        granted_by = "env_import"
                    elif "'member_seed'" in sql:
                        tier = str(p[1])
                        granted_by = "member_seed"
                    else:
                        tier = str(p[1])
                        granted_by = str(p[2])
                    if "DO NOTHING" in sql:
                        if uid not in db.roles:
                            db.roles[uid] = {
                                "user_id": uid,
                                "tier": tier,
                                "granted_by": granted_by,
                            }
                            cur._rows = [{"tier": tier}]
                    else:
                        db.roles[uid] = {
                            "user_id": uid,
                            "tier": tier,
                            "granted_by": granted_by,
                        }
                        cur._rows = [dict(db.roles[uid])]
                    return cur

                # --- dalton_credential_holder ---
                if "SELECT holder_user_id FROM dalton_credential_holder" in sql:
                    if db.holder is not None:
                        cur._rows = [dict(db.holder)]
                    return cur
                if "DELETE FROM dalton_credential_holder" in sql:
                    if db.holder is not None and db.holder.get("updated_by") in (
                        "env_import",
                        "member_seed",
                    ):
                        db.holder = None
                    return cur
                if "INSERT INTO dalton_credential_holder" in sql:
                    uid = str(p[0])
                    updated_by = (
                        "env_import"
                        if "'env_import'" in sql
                        else ("member_seed" if "'member_seed'" in sql else str(p[1]))
                    )
                    db.holder = {
                        "singleton_id": 1,
                        "holder_user_id": uid,
                        "updated_by": updated_by,
                    }
                    cur._rows = [dict(db.holder)]
                    return cur

                # --- dalton_user_role_audit ---
                if "INSERT INTO dalton_user_role_audit" in sql:
                    db.audit.append(
                        {
                            "audit_id": len(db.audit) + 1,
                            "target_user_id": p[0],
                            "actor_user_id": p[1],
                            "action": p[2],
                            "previous_tier": p[3],
                            "new_tier": p[4],
                            "client_ip": p[5],
                        }
                    )
                    return cur

                # --- users & user_preferences ---
                if "SELECT user_id, LOWER(BTRIM(COALESCE(email, ''))) AS norm_email FROM users" in sql:
                    exclude = str(p[0])
                    cur._rows = [
                        {
                            "user_id": uid,
                            "norm_email": str(u.get("email") or "").strip().lower(),
                        }
                        for uid, u in sorted(db.users.items())
                        if uid != exclude
                    ]
                    return cur
                if "INSERT INTO users" in sql:
                    uid = str(p[0])
                    email = p[1]
                    name = p[2]
                    auth_provider = p[4] if len(p) > 4 else "email"
                    raw_tz = p[5] if len(p) > 5 else None
                    default_tz = p[6] if len(p) > 6 else "Asia/Hong_Kong"
                    eff_tz = raw_tz if raw_tz else default_tz
                    now = datetime.now(timezone.utc)
                    inserted_now = uid not in db.users
                    prev = db.users.get(uid) or {}
                    db.users[uid] = {
                        "user_id": uid,
                        "email": email if email is not None else prev.get("email"),
                        "name": name if name is not None else prev.get("name"),
                        "avatar_url": prev.get("avatar_url"),
                        "timezone": eff_tz if inserted_now else (raw_tz or prev.get("timezone")),
                        "locale": prev.get("locale"),
                        "onboarding_completed": prev.get("onboarding_completed", False),
                        "personalization_completed": prev.get("personalization_completed", False),
                        "auth_provider": prev.get("auth_provider") or auth_provider,
                        "created_at": prev.get("created_at", now),
                        "updated_at": now,
                        "last_login_at": prev.get("last_login_at"),
                        "has_api_key": False,
                        "has_oauth_token": False,
                        "inserted_now": inserted_now,
                    }
                    cur._rows = [dict(db.users[uid])]
                    return cur
                if "INSERT INTO user_preferences" in sql:
                    uid = str(p[0])
                    initial_pref = dict(p[1].obj) if hasattr(p[1], "obj") else dict(p[1] or {})
                    merge_pref = dict(p[2].obj) if len(p) > 2 and hasattr(p[2], "obj") else {}
                    do_merge = bool(p[3]) if len(p) > 3 else True
                    if uid not in db.preferences:
                        db.preferences[uid] = initial_pref
                    elif do_merge:
                        db.preferences[uid] = {**db.preferences[uid], **merge_pref}
                    return cur
                if "FROM users" in sql and "WHERE user_id = %s" in sql:
                    uid = str(p[-1])
                    urow = db.users.get(uid)
                    if urow is not None:
                        cur._rows = [dict(urow)]
                    return cur

                raise AssertionError(f"Unhandled SQL in FakeRosterDB: {sql} params={p!r}")

            def _make_cursor(*args: Any, **kwargs: Any) -> Any:
                cur = create_autospec(AsyncCursor, instance=True)
                cur._rows = []

                async def _exec(q: Any, params: Any = None, **kw: Any) -> Any:
                    return await _execute(cur, q, params, **kw)

                async def _fetchone() -> Any:
                    return cur._rows[0] if cur._rows else None

                async def _fetchall() -> list[Any]:
                    return list(cur._rows)

                cur.execute.side_effect = _exec
                cur.fetchone.side_effect = _fetchone
                cur.fetchall.side_effect = _fetchall

                @asynccontextmanager
                async def _cm():
                    yield cur

                return _cm()

            conn_obj = create_autospec(AsyncConnection, instance=True)
            conn_obj.cursor.side_effect = _make_cursor

            @asynccontextmanager
            async def _tx_cm(*args: Any, **kwargs: Any):
                snap = db._snapshot()
                try:
                    yield None
                except Exception:
                    db._restore(snap)
                    raise

            conn_obj.transaction.side_effect = _tx_cm
            yield conn_obj

        return create_autospec(_ORIG_GET_DB_CONNECTION, side_effect=_get_db_connection)


def _wire_fake_db(monkeypatch: pytest.MonkeyPatch, db: FakeRosterDB) -> None:
    get_db = db.make_get_db_connection()
    monkeypatch.setattr(roles_mod, "get_db_connection", get_db)
    monkeypatch.setattr(bootstrap_mod, "get_db_connection", get_db)
    monkeypatch.setattr(members_db, "get_db_connection", get_db)
    monkeypatch.setattr(invites_mod, "get_db_connection", get_db)
    monkeypatch.setattr(user_db, "get_db_connection", get_db)


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch: pytest.MonkeyPatch):
    settings_mod.get_dalton_config.cache_clear()
    invites_mod.invalidate_team_members_cache()
    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")
    monkeypatch.delenv("DALTON_PROFILE", raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)
    yield
    settings_mod.get_dalton_config.cache_clear()
    invites_mod.invalidate_team_members_cache()


# ---------------------------------------------------------------------------
# 1. Migration d073 contract check
# ---------------------------------------------------------------------------


def test_d073_migration_schema_and_revision() -> None:
    mig_path = (
        Path(__file__).resolve().parents[3]
        / "src"
        / "dalton"
        / "migrations"
        / "versions"
        / "d073_member_tier_import_and_audit.py"
    )
    assert mig_path.exists()
    src = mig_path.read_text(encoding="utf-8")
    assert 'revision: str = "d073"' in src
    assert 'down_revision: str | None = "d072"' in src
    assert "dalton_roster_import_state" in src
    assert "dalton_roster_pending" in src
    assert "dalton_pending_roles_by_uuid" in src
    assert "dalton_user_role_audit" in src
    assert "BEFORE UPDATE OR DELETE OR TRUNCATE" in src
    assert "initial_tier IN ('internal', 'external')" in src
    assert "ALTER TABLE users" not in src
    assert "ALTER TABLE dalton_members" not in src


# ---------------------------------------------------------------------------
# 2. Online decision functions MUST NOT access any new d073/d047 tables in Step 1
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_online_functions_read_unified_db_tables_in_step2(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_PM_USER_IDS", f"{PM0_ID},{PM1_ID}")
    monkeypatch.setenv("DALTON_ALLOWED_EMAILS", "pm0@example.com,internal@example.com")
    settings_mod.get_dalton_config.cache_clear()

    db = FakeRosterDB()
    db.users = {
        PM0_ID: {"user_id": PM0_ID, "email": "pm0@example.com"},
        INTERNAL_ID: {"user_id": INTERNAL_ID, "email": "internal@example.com"},
        OUTSIDER_ID: {"user_id": OUTSIDER_ID, "email": "outsider@other.example.com"},
    }
    _wire_fake_db(monkeypatch, db)
    await bootstrap_mod.import_env_roster_to_db(seal=True)
    monkeypatch.setattr(
        cred_mod,
        "_fetch_local_holder_id_sync",
        create_autospec(cred_mod._fetch_local_holder_id_sync, return_value=PM0_ID),
    )
    monkeypatch.setattr(
        access_tiers_mod,
        "_fetch_local_primary_admin_sync",
        create_autospec(access_tiers_mod._fetch_local_primary_admin_sync, return_value=PM0_ID),
    )

    assert await access_tiers_mod.get_user_tier(PM0_ID) == "admin"
    assert await access_tiers_mod.get_user_tier(INTERNAL_ID) == "internal"
    assert await access_tiers_mod.get_user_tier(OUTSIDER_ID) == "external"
    assert await access_tiers_mod.classify_owner_tier(PM0_ID) == "admin"
    assert await access_tiers_mod.classify_owner_tier(INTERNAL_ID) == "internal"
    assert await access_tiers_mod.classify_owner_tier(OUTSIDER_ID) == "external"
    assert await access_tiers_mod.check_team_member_status_live(INTERNAL_ID) == "active"
    assert await access_tiers_mod.check_team_member_status_live(OUTSIDER_ID) == "removed"
    assert await invites_mod.is_team_member("internal@example.com") is True
    assert await cred_mod.get_team_credential_holder_id_async() == PM0_ID
    assert cred_mod.get_team_credential_holder_id() == PM0_ID
    assert await access_tiers_mod.get_primary_admin_user_id() == PM0_ID
    assert await access_tiers_mod.get_primary_admin_user_id_strict() == PM0_ID
    assert access_tiers_mod.get_primary_admin_user_id_sync() == PM0_ID
    assert any("dalton_user_roles" in sql for sql in db.sql_log)


# ---------------------------------------------------------------------------
# 3. Roster import parity, isolation from dalton_members, unsealed recomputation,
#    normalization dedup, and local/manual role preservation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_import_matches_today_never_writes_dalton_members_and_normalizes_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_PM_USER_IDS", f"{PM0_ID},{PM1_ID},{PM_PENDING_ID}")
    monkeypatch.setenv(
        "DALTON_ALLOWED_EMAILS",
        "pm0@example.com, Internal@Example.com , unseen-internal@example.com, "
        "upgraded-logged@example.com, upgraded-unseen@example.com",
    )
    settings_mod.get_dalton_config.cache_clear()

    db = FakeRosterDB()
    db.users = {
        PM0_ID: {"user_id": PM0_ID, "email": " PM0@EXAMPLE.COM "},
        PM1_ID: {"user_id": PM1_ID, "email": "pm1-outside-allowlist@example.com"},
        INTERNAL_ID: {"user_id": INTERNAL_ID, "email": "  INTERNAL@example.com  "},
        INVITED_EXT_ID: {"user_id": INVITED_EXT_ID, "email": "ext01@invite.example.local"},
        INVITED_UPGRADED_ID: {
            "user_id": INVITED_UPGRADED_ID,
            "email": "UPGRADED-LOGGED@example.com ",
        },
        OUTSIDER_ID: {"user_id": OUTSIDER_ID, "email": "outsider@other.example.com"},
        EMPTY_EMAIL_ID: {"user_id": EMPTY_EMAIL_ID, "email": "   "},
        COMPANY_SYSTEM_USER_ID: {
            "user_id": COMPANY_SYSTEM_USER_ID,
            "email": COMPANY_SYSTEM_EMAIL,
        },
    }
    db.members = {
        "ext01@invite.example.local": {
            "email": "ext01@invite.example.local",
            "username": "ext01",
            "source": "invite",
            "invited_by_user_id": PM0_ID,
        },
        "upgraded-logged@example.com": {
            "email": "upgraded-logged@example.com",
            "username": "upg1",
            "source": "invite",
            "invited_by_user_id": PM0_ID,
        },
        "upgraded-unseen@example.com": {
            "email": "upgraded-unseen@example.com",
            "username": "upg2",
            "source": "invite",
            "invited_by_user_id": PM0_ID,
        },
    }
    members_before = copy.deepcopy(db.members)
    # Pre-seed a non-canonical padded/mixed-case pending email row to test key normalization dedup
    db.roster_pending["  Internal@Example.com  "] = {
        "email_norm": "  Internal@Example.com  ",
        "initial_tier": "external",
    }
    _wire_fake_db(monkeypatch, db)

    summary = await bootstrap_mod.import_env_roster_to_db(seal=False)

    assert summary["skipped"] is False
    assert summary["roles_sealed"] is False
    assert summary["holder_sealed"] is False
    assert db.lock_timeouts  # bounded SET LOCAL lock_timeout executed

    # CRITICAL: dalton_members MUST NOT be modified by import (rollback safety)
    assert db.members == members_before

    # Normalized email key leaves ONLY ONE canonical row per email in dalton_roster_pending
    internal_keys = [k for k in db.roster_pending if k.strip().lower() == "internal@example.com"]
    assert internal_keys == ["internal@example.com"]
    assert db.roster_pending["internal@example.com"]["initial_tier"] == "internal"
    assert db.roster_pending["unseen-internal@example.com"]["initial_tier"] == "internal"
    assert db.roster_pending["upgraded-unseen@example.com"]["initial_tier"] == "internal"
    assert "pm1-outside-allowlist@example.com" not in db.roster_pending

    # Per-category roles match today's rules
    assert db.roles[PM0_ID]["tier"] == "admin"
    assert db.roles[PM1_ID]["tier"] == "admin"
    assert db.roles[INTERNAL_ID]["tier"] == "internal"
    assert db.roles[INVITED_UPGRADED_ID]["tier"] == "internal"
    assert db.roles[INVITED_EXT_ID]["tier"] == "external"
    assert OUTSIDER_ID not in db.roles
    assert EMPTY_EMAIL_ID not in db.roles
    assert COMPANY_SYSTEM_USER_ID not in db.roles
    assert PM_PENDING_ID not in db.roles

    # Unseen PM stored in dalton_pending_roles_by_uuid(source='pending_pm')
    assert db.pending_uuid_roles[PM_PENDING_ID]["tier"] == "admin"
    assert db.pending_uuid_roles[PM_PENDING_ID]["source"] == "pending_pm"

    # Holder strictly equals PM[0]
    assert db.holder is not None
    assert db.holder["holder_user_id"] == PM0_ID

    # Idempotent second run writes/removes 0 and emits 0 new audit entries
    audit_count = len(db.audit)
    second = await bootstrap_mod.import_env_roster_to_db(seal=False)
    assert second["roles_written"] == 0
    assert second["roles_removed"] == 0
    assert len(db.audit) == audit_count


@pytest.mark.asyncio
async def test_unsealed_restart_clears_member_seed_and_env_import_preserves_local_roles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_PM_USER_IDS", f"{PM0_ID},{PM_PENDING_ID}")
    monkeypatch.setenv("DALTON_ALLOWED_EMAILS", "pm0@example.com,unseen-internal@example.com")
    settings_mod.get_dalton_config.cache_clear()

    db = FakeRosterDB()
    db.users = {
        PM0_ID: {"user_id": PM0_ID, "email": "pm0@example.com"},
        LOCAL_ADMIN_ID: {"user_id": LOCAL_ADMIN_ID, "email": "local-admin@example.com"},
    }
    # Pre-existing local/manual role (granted_by='bootstrap') must survive env recomputation
    db.roles[LOCAL_ADMIN_ID] = {
        "user_id": LOCAL_ADMIN_ID,
        "tier": "admin",
        "granted_by": "bootstrap",
    }
    _wire_fake_db(monkeypatch, db)

    await bootstrap_mod.import_env_roster_to_db(seal=False)

    # First login for PM_PENDING_ID and unseen-internal -> both written with granted_by='member_seed'
    await user_db.create_user_from_auth(user_id=PM_PENDING_ID, email="pm-pending@example.com")
    await user_db.create_user_from_auth(user_id=INTERNAL_ID, email="unseen-internal@example.com")
    assert db.roles[PM_PENDING_ID]["tier"] == "admin"
    assert db.roles[PM_PENDING_ID]["granted_by"] == "member_seed"
    assert db.roles[INTERNAL_ID]["tier"] == "internal"
    assert db.roles[INTERNAL_ID]["granted_by"] == "member_seed"

    # Remove BOTH from env lists and reorder PM[0] to a brand-new unseen UUID -> restart import
    new_unseen_pm0 = "cccccccc-6666-4ccc-8ccc-cccccccccccc"
    monkeypatch.setenv("DALTON_PM_USER_IDS", f"{new_unseen_pm0},{PM0_ID}")
    monkeypatch.setenv("DALTON_ALLOWED_EMAILS", "pm0@example.com")
    settings_mod.get_dalton_config.cache_clear()

    summary = await bootstrap_mod.import_env_roster_to_db(seal=False)

    # Both member_seed rows removed because neither is in any roster now
    assert PM_PENDING_ID not in db.roles
    assert INTERNAL_ID not in db.roles
    assert "unseen-internal@example.com" not in db.roster_pending
    assert summary["roles_removed"] == 2
    # Local/manual bootstrap role is completely untouched
    assert db.roles[LOCAL_ADMIN_ID] == {
        "user_id": LOCAL_ADMIN_ID,
        "tier": "admin",
        "granted_by": "bootstrap",
    }
    # PM0_ID still admin, but stale env holder cleared because new PM[0] is not yet in users
    assert db.roles[PM0_ID]["tier"] == "admin"
    assert db.holder is None
    assert summary["holder_user_id"] is None


@pytest.mark.asyncio
async def test_startup_zero_active_admins_warns_only_never_blocks(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("DALTON_PM_USER_IDS", PM_PENDING_ID)
    monkeypatch.setenv("DALTON_ALLOWED_EMAILS", "unseen@example.com")
    settings_mod.get_dalton_config.cache_clear()

    db = FakeRosterDB()
    _wire_fake_db(monkeypatch, db)

    import src.dalton.storage_config as storage_cfg_mod
    import src.dalton.storage_refs as storage_refs_mod

    monkeypatch.setattr(
        storage_cfg_mod,
        "validate_core_storage_provider",
        create_autospec(storage_cfg_mod.validate_core_storage_provider, return_value=None),
    )
    monkeypatch.setattr(
        storage_refs_mod,
        "warn_main_bucket_references_on_startup",
        create_autospec(storage_refs_mod.warn_main_bucket_references_on_startup, return_value=[]),
    )

    with caplog.at_level(logging.WARNING):
        res = await bootstrap_mod.run_auth_db_startup_hook("oss")

    assert res is True
    assert "Active administrator count in dalton_user_roles is 0" in caplog.text


# ---------------------------------------------------------------------------
# 4. Invite redemption does NOT pre-create users row; first /auth/sync creates
#    user, timezone, auth_provider, default preferences & seeds role lock-free
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_invite_redemption_does_not_create_user_and_first_sync_writes_prefs_and_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_PM_USER_IDS", PM0_ID)
    monkeypatch.setenv("DALTON_ALLOWED_EMAILS", "pm0@example.com")
    settings_mod.get_dalton_config.cache_clear()

    db = FakeRosterDB()
    _wire_fake_db(monkeypatch, db)

    # Simulate Phase 3 of Supabase invite redemption: records UUID -> tier ONLY (no users row!)
    async with roles_mod.get_db_connection() as conn:
        await roles_mod.record_pending_invite_role(
            user_id=NEW_INVITEE_ID,
            tier="admin",
            granted_by=PM0_ID,
            conn=conn,
        )

    assert NEW_INVITEE_ID not in db.users
    assert NEW_INVITEE_ID not in db.roles
    assert db.pending_uuid_roles[NEW_INVITEE_ID]["tier"] == "admin"
    assert db.pending_uuid_roles[NEW_INVITEE_ID]["source"] == "invite_redeem"

    # First /auth/sync enters new-user branch -> create_user_from_auth
    monkeypatch.setattr(
        dalton_auth_mod,
        "resolve_dalton_sync_email",
        create_autospec(
            dalton_auth_mod.resolve_dalton_sync_email,
            return_value=("newinvitee@invite.example.local", False),
        ),
    )
    monkeypatch.setattr(
        users_app,
        "get_user_with_preferences",
        create_autospec(
            users_app.get_user_with_preferences,
            side_effect=lambda uid: {
                "user": db.users[uid],
                "preferences": None,
            },
        ),
    )

    advisory_before = len(db.advisory_locks)
    state_locks_before = db.state_for_update_locks

    auth_info = AuthInfo(user_id=NEW_INVITEE_ID, auth_provider="google")
    resp = await users_app.sync_user(
        body=users_app.AuthSyncRequest(
            email="newinvitee@invite.example.local",
            name="New Invitee",
            timezone="America/New_York",
        ),
        auth_info=auth_info,
    )

    # First login preserved real browser timezone, auth_provider, and default preferences
    assert resp.user.user_id == NEW_INVITEE_ID
    assert db.users[NEW_INVITEE_ID]["timezone"] == "America/New_York"
    assert db.users[NEW_INVITEE_ID]["auth_provider"] == "google"
    assert db.preferences[NEW_INVITEE_ID] == {"auto_approve_handoffs": True}

    # Role seeded by exact UUID match (granted_by='member_seed' while unsealed) and pending entry consumed
    assert db.roles[NEW_INVITEE_ID]["tier"] == "admin"
    assert db.roles[NEW_INVITEE_ID]["granted_by"] == "member_seed"
    assert NEW_INVITEE_ID not in db.pending_uuid_roles

    # First login did NOT acquire global advisory lock or FOR UPDATE on dalton_roster_import_state
    assert len(db.advisory_locks) == advisory_before
    assert db.state_for_update_locks == state_locks_before


@pytest.mark.asyncio
async def test_first_login_seeding_never_grants_admin_by_email_and_handles_existing_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_PM_USER_IDS", f"{PM0_ID},{PM_PENDING_ID}")
    monkeypatch.setenv(
        "DALTON_ALLOWED_EMAILS",
        "pm0@example.com,invite-upgraded@example.com",
    )
    settings_mod.get_dalton_config.cache_clear()

    db = FakeRosterDB()
    db.members = {
        "invite-upgraded@example.com": {
            "email": "invite-upgraded@example.com",
            "username": "upgu",
            "source": "invite",
            "invited_by_user_id": PM0_ID,
        },
        "invite-ext@example.local": {
            "email": "invite-ext@example.local",
            "username": "extu",
            "source": "invite",
            "invited_by_user_id": PM0_ID,
        },
    }
    _wire_fake_db(monkeypatch, db)
    await bootstrap_mod.import_env_roster_to_db(seal=False)

    advisory_after_import = len(db.advisory_locks)
    state_locks_after_import = db.state_for_update_locks

    # 1. Different UUID with PM0's email MUST NOT get 'admin' (at most 'internal' via dalton_roster_pending)
    spoof_tier = await roles_mod.seed_user_role_on_first_login(SPOOF_UUID, "  PM0@Example.com  ")
    assert spoof_tier == "internal"
    assert db.roles[SPOOF_UUID]["tier"] == "internal"
    assert db.holder is None
    assert db.invites_queried == 0

    # 2. Corrupted pending row with initial_tier='admin' is rejected by Python guard
    db.roster_pending["corrupt@example.com"] = {
        "email_norm": "corrupt@example.com",
        "initial_tier": "admin",
    }
    assert await roles_mod.seed_user_role_on_first_login(
        "dddddddd-1111-4ddd-8ddd-dddddddddddd", "corrupt@example.com"
    ) is None

    # 3. Invited member (not in allowlist) gets 'external' via read-only dalton_members lookup
    assert await roles_mod.seed_user_role_on_first_login(
        INVITED_EXT_ID, "invite-ext@example.local"
    ) == "external"
    assert db.roles[INVITED_EXT_ID]["tier"] == "external"

    # 4. Existing-user /auth/sync branch seeds 'internal' for invite-upgraded email, idempotently
    now = datetime.now(timezone.utc)
    existing_row = {
        "user_id": INVITED_UPGRADED_ID,
        "email": "INVITE-UPGRADED@example.com",
        "name": "Upgraded",
        "avatar_url": None,
        "timezone": "Asia/Hong_Kong",
        "locale": None,
        "onboarding_completed": False,
        "personalization_completed": False,
        "auth_provider": "email",
        "created_at": now,
        "updated_at": now,
        "last_login_at": now,
        "has_api_key": False,
        "has_oauth_token": False,
    }
    db.users[INVITED_UPGRADED_ID] = dict(existing_row)
    monkeypatch.setattr(
        dalton_auth_mod,
        "resolve_dalton_sync_email",
        create_autospec(
            dalton_auth_mod.resolve_dalton_sync_email,
            return_value=("invite-upgraded@example.com", False),
        ),
    )
    monkeypatch.setattr(
        users_app,
        "get_user_with_preferences",
        create_autospec(
            users_app.get_user_with_preferences,
            return_value={"user": existing_row, "preferences": None},
        ),
    )
    auth_info = AuthInfo(user_id=INVITED_UPGRADED_ID, auth_provider="email")
    await users_app.sync_user(body=users_app.AuthSyncRequest(), auth_info=auth_info)
    assert db.roles[INVITED_UPGRADED_ID]["tier"] == "internal"

    # No global lock or state FOR UPDATE taken by ANY first-login / sync seeding call
    assert len(db.advisory_locks) == advisory_after_import
    assert db.state_for_update_locks == state_locks_after_import


# ---------------------------------------------------------------------------
# 5. Background batch shadow audit (all 4 rules, allowlist-outside PM, PM[0] absent,
#    independent read-only connection + statement_timeout, summary log)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_batch_shadow_audit_clean_for_all_categories_including_outside_pm_and_missing_pm0(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # PM0 is NOT in users yet; PM1 is in users with email OUTSIDE allowlist & dalton_members
    monkeypatch.setenv("DALTON_PM_USER_IDS", f"{PM0_ID},{PM1_ID}")
    monkeypatch.setenv("DALTON_ALLOWED_EMAILS", "internal@example.com")
    settings_mod.get_dalton_config.cache_clear()

    db = FakeRosterDB()
    db.users = {
        PM1_ID: {"user_id": PM1_ID, "email": "pm1-outside-allowlist@example.com"},
        INTERNAL_ID: {"user_id": INTERNAL_ID, "email": "internal@example.com"},
        INVITED_EXT_ID: {"user_id": INVITED_EXT_ID, "email": "ext01@invite.example.local"},
        OUTSIDER_ID: {"user_id": OUTSIDER_ID, "email": "outsider@other.example.com"},
        EMPTY_EMAIL_ID: {"user_id": EMPTY_EMAIL_ID, "email": ""},
        COMPANY_SYSTEM_USER_ID: {
            "user_id": COMPANY_SYSTEM_USER_ID,
            "email": COMPANY_SYSTEM_EMAIL,
        },
    }
    db.members = {
        "ext01@invite.example.local": {
            "email": "ext01@invite.example.local",
            "username": "ext01",
            "source": "invite",
            "invited_by_user_id": PM0_ID,
        },
    }
    _wire_fake_db(monkeypatch, db)
    await bootstrap_mod.import_env_roster_to_db(seal=False)

    # Confirm PM[0] is absent -> holder not written, PM1 is admin
    assert db.holder is None
    assert db.roles[PM1_ID]["tier"] == "admin"

    get_shadow_conn = db.make_get_db_connection()
    with caplog.at_level(logging.INFO):
        result = await tier_shadow_mod.run_tier_shadow_audit_once(
            conn_factory=get_shadow_conn,
        )

    assert result["users_checked"] == 5  # excludes system:dalton-company
    assert result["mismatches"] == 0
    assert result["holder_skipped"] is True  # PM[0] not yet logged in -> skipped!
    assert "[TIER_SHADOW_MISMATCH]" not in caplog.text
    assert "[TIER_SHADOW_SUMMARY]" in caplog.text


@pytest.mark.asyncio
async def test_batch_shadow_audit_reports_all_four_mismatch_types_and_readonly_session(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("DALTON_PM_USER_IDS", PM0_ID)
    monkeypatch.setenv("DALTON_ALLOWED_EMAILS", "pm0@example.com,internal@example.com")
    settings_mod.get_dalton_config.cache_clear()

    db = FakeRosterDB()
    db.users = {
        PM0_ID: {"user_id": PM0_ID, "email": "pm0@example.com"},
        INTERNAL_ID: {"user_id": INTERNAL_ID, "email": "internal@example.com"},
        OUTSIDER_ID: {"user_id": OUTSIDER_ID, "email": "outsider@other.example.com"},
    }
    # Deliberately introduce mismatches across all 4 checks:
    # - INTERNAL_ID has 'external' in DB instead of 'internal' -> user_tier + owner_tier mismatch
    # - OUTSIDER_ID has stale 'external' role in DB -> member_status mismatch (env='removed' vs db='active')
    # - holder points to PM1_ID instead of PM0_ID -> credential_holder + primary_admin mismatch
    db.roles = {
        PM1_ID: {"user_id": PM1_ID, "tier": "admin", "granted_by": "env_import"},
        INTERNAL_ID: {"user_id": INTERNAL_ID, "tier": "external", "granted_by": "env_import"},
        OUTSIDER_ID: {"user_id": OUTSIDER_ID, "tier": "external", "granted_by": "env_import"},
    }
    db.roster_pending = {
        "pm0@example.com": {"email_norm": "pm0@example.com", "initial_tier": "internal"},
        "internal@example.com": {"email_norm": "internal@example.com", "initial_tier": "internal"},
    }
    db.holder = {"singleton_id": 1, "holder_user_id": PM1_ID, "updated_by": "env_import"}

    # Verify _open_readonly_shadow_connection sets READ ONLY + statement_timeout + closes conn
    conn_cm = db.make_get_db_connection()
    recorded_session_sql: list[str] = []
    closed_flag = [False]

    async def _fake_connect(*args: Any, **kwargs: Any) -> Any:
        raw_conn = create_autospec(AsyncConnection, instance=True)

        async def _close() -> None:
            closed_flag[0] = True

        raw_conn.close.side_effect = _close

        # Proxy cursor calls into FakeRosterDB while recording session SET statements
        @asynccontextmanager
        async def _proxy_cursor(*c_args: Any, **c_kwargs: Any):
            async with conn_cm() as fake_conn:
                async with fake_conn.cursor(*c_args, **c_kwargs) as real_cur:
                    orig_exec = real_cur.execute.side_effect

                    async def _wrap_exec(q: Any, params: Any = None, **kw: Any) -> Any:
                        s = " ".join(str(q).split())
                        if s.startswith("SET "):
                            recorded_session_sql.append(s)
                        return await orig_exec(q, params, **kw)

                    real_cur.execute.side_effect = _wrap_exec
                    yield real_cur

        raw_conn.cursor.side_effect = _proxy_cursor
        return raw_conn

    monkeypatch.setattr(
        tier_shadow_mod.psycopg.AsyncConnection,
        "connect",
        create_autospec(tier_shadow_mod.psycopg.AsyncConnection.connect, side_effect=_fake_connect),
    )

    with caplog.at_level(logging.INFO):
        result = await tier_shadow_mod.run_tier_shadow_audit_once(statement_timeout_ms=7500)

    assert closed_flag[0] is True
    assert any("TRANSACTION READ ONLY" in s for s in recorded_session_sql)
    assert any("statement_timeout = 7500" in s for s in recorded_session_sql)

    assert result["holder_skipped"] is False
    assert result["user_tier_mismatches"] == 2  # PM0 (admin vs external) + INTERNAL (internal vs external)
    assert result["owner_tier_mismatches"] == 2  # PM0 + INTERNAL
    assert result["member_status_mismatches"] == 1  # OUTSIDER (removed vs active)
    assert result["credential_holder_mismatches"] == 1  # PM0 vs PM1
    assert result["primary_admin_mismatches"] == 1  # PM0 vs PM1
    assert result["mismatches"] == 7

    mismatch_msgs = [r.message for r in caplog.records if "[TIER_SHADOW_MISMATCH]" in r.message]
    summary_msgs = [r.message for r in caplog.records if "[TIER_SHADOW_SUMMARY]" in r.message]
    assert len(mismatch_msgs) == 7
    assert len(summary_msgs) == 1
    assert any(INTERNAL_ID[:8] in m and INTERNAL_ID not in m for m in mismatch_msgs)
    assert any(OUTSIDER_ID[:8] in m and "'removed'" in m and "'active'" in m for m in mismatch_msgs)
    assert any("check=credential_holder" in m and PM0_ID[:8] in m for m in mismatch_msgs)
    assert any("check=primary_admin" in m and PM0_ID[:8] in m for m in mismatch_msgs)


# ---------------------------------------------------------------------------
# 6. Round 3 regressions: invite -> allowlist -> restart becomes internal;
#    empty pending_pm / empty allowlist completes & cleans departed roles
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_invite_redeem_then_allowlist_and_restart_becomes_internal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Allowlist overrides redeemed external invite both before and after first login."""
    uid_before_login = "eeeeeeee-1111-4eee-8eee-eeeeeeeeeeee"
    uid_after_login = "ffffffff-2222-4fff-8fff-ffffffffffff"
    email_before = "inv-before@example.local"
    email_after = "inv-after@example.local"

    monkeypatch.setenv("DALTON_PM_USER_IDS", PM0_ID)
    monkeypatch.setenv("DALTON_ALLOWED_EMAILS", "pm0@example.com")
    settings_mod.get_dalton_config.cache_clear()

    db = FakeRosterDB()
    db.users = {PM0_ID: {"user_id": PM0_ID, "email": "pm0@example.com"}}
    db.members = {
        email_before: {
            "email": email_before,
            "username": "invbefore",
            "source": "invite",
            "invited_by_user_id": PM0_ID,
        },
        email_after: {
            "email": email_after,
            "username": "invafter",
            "source": "invite",
            "invited_by_user_id": PM0_ID,
        },
    }
    _wire_fake_db(monkeypatch, db)
    await bootstrap_mod.import_env_roster_to_db(seal=False)

    # Both users redeem external Supabase invites (only pending UUID rows, no users/roles yet)
    async with roles_mod.get_db_connection() as conn:
        await roles_mod.record_pending_invite_role(
            user_id=uid_before_login, tier="external", granted_by=PM0_ID, conn=conn
        )
        await roles_mod.record_pending_invite_role(
            user_id=uid_after_login, tier="external", granted_by=PM0_ID, conn=conn
        )
    assert uid_before_login not in db.roles
    assert uid_after_login not in db.roles

    # Path B: uid_after_login completes first login BEFORE allowlist update -> external (member_seed)
    await user_db.create_user_from_auth(user_id=uid_after_login, email=email_after)
    assert db.roles[uid_after_login]["tier"] == "external"
    assert db.roles[uid_after_login]["granted_by"] == "member_seed"

    # Now add BOTH emails to DALTON_ALLOWED_EMAILS and restart (re-run unsealed import)
    monkeypatch.setenv(
        "DALTON_ALLOWED_EMAILS",
        f"pm0@example.com,{email_before},{email_after}",
    )
    settings_mod.get_dalton_config.cache_clear()
    await bootstrap_mod.import_env_roster_to_db(seal=False)

    # Path B user is recomputed immediately to 'internal' on restart!
    assert db.roles[uid_after_login]["tier"] == "internal"
    assert db.roles[uid_after_login]["granted_by"] == "env_import"

    # Path A user logs in AFTER allowlist update & restart -> allowlist ('internal') wins over external invite
    await user_db.create_user_from_auth(user_id=uid_before_login, email=email_before)
    assert db.roles[uid_before_login]["tier"] == "internal"
    assert db.roles[uid_before_login]["granted_by"] == "member_seed"
    assert uid_before_login not in db.pending_uuid_roles

    # Next restart preserves 'internal' for both
    await bootstrap_mod.import_env_roster_to_db(seal=False)
    assert db.roles[uid_before_login]["tier"] == "internal"
    assert db.roles[uid_after_login]["tier"] == "internal"


@pytest.mark.asyncio
async def test_import_succeeds_with_empty_pending_pm_and_empty_allowlist_and_deletes_departed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When all PMs already exist in users (empty pending_pm) or allowlist is empty,
    import must NOT fail on empty PG array parameters and must delete departed users' roles."""
    monkeypatch.setenv("DALTON_PM_USER_IDS", f"{PM0_ID},{PM1_ID}")
    monkeypatch.setenv("DALTON_ALLOWED_EMAILS", "pm0@example.com")
    settings_mod.get_dalton_config.cache_clear()

    db = FakeRosterDB()
    # ALL configured PMs already have users rows -> pending_pm_user_ids == []
    db.users = {
        PM0_ID: {"user_id": PM0_ID, "email": "pm0@example.com"},
        PM1_ID: {"user_id": PM1_ID, "email": "pm1@example.com"},
        OUTSIDER_ID: {"user_id": OUTSIDER_ID, "email": "departed@example.com"},
    }
    # Stale pending_pm row + departed user's env_import & member_seed roles
    db.pending_uuid_roles[PM_PENDING_ID] = {
        "user_id": PM_PENDING_ID,
        "tier": "admin",
        "source": "pending_pm",
        "granted_by": "env_import",
    }
    db.roles[OUTSIDER_ID] = {
        "user_id": OUTSIDER_ID,
        "tier": "internal",
        "granted_by": "member_seed",
    }
    _wire_fake_db(monkeypatch, db)

    # 1. Empty pending_pm_user_ids -> completes without error, clears stale pending_pm and departed role
    summary = await bootstrap_mod.import_env_roster_to_db(seal=False)
    assert summary["skipped"] is False
    assert summary["pending_pm_user_ids"] == []
    assert summary["roles_removed"] == 1
    assert PM_PENDING_ID not in db.pending_uuid_roles
    assert OUTSIDER_ID not in db.roles
    assert db.roles[PM0_ID]["tier"] == "admin"
    assert db.roles[PM1_ID]["tier"] == "admin"

    # 2. Empty DALTON_ALLOWED_EMAILS too -> completes without error and clears dalton_roster_pending
    monkeypatch.setenv("DALTON_ALLOWED_EMAILS", "")
    settings_mod.get_dalton_config.cache_clear()
    summary2 = await bootstrap_mod.import_env_roster_to_db(seal=False)
    assert summary2["skipped"] is False
    assert db.roster_pending == {}
    assert db.roles[PM0_ID]["tier"] == "admin"
    assert db.roles[PM1_ID]["tier"] == "admin"
