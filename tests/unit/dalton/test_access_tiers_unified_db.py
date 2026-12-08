"""Unit tests for Lane 198 Step 2: unified DB-backed member tiers, fenced cache, LKG,
cold-start degradation, pre-claim scheduler secret verification, and live tool-call tiers.

All test doubles use ``unittest.mock.create_autospec`` and make no real network calls.
No real member emails or UUIDs appear anywhere in this file.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import pytest
from fastapi import HTTPException
from psycopg import AsyncConnection, AsyncCursor

import src.dalton.access_tiers as access_tiers_mod
import src.dalton.auth as dalton_auth_mod
import src.dalton.auth.bootstrap as bootstrap_mod
import src.dalton.auth.roles as roles_mod
import src.dalton.credentials as cred_mod
import src.dalton.data_jobs.scheduler as scheduler_mod
import src.dalton.database.company_automations as company_auto_mod
import src.dalton.database.members as members_db
import src.dalton.invites as invites_mod
import src.dalton.mcp_gateway.oauth as mcp_oauth_mod
import src.dalton.sandbox_caller_identity as caller_id_mod
import src.dalton.settings as settings_mod
from src.config import settings as app_settings
from src.dalton.company_identity import COMPANY_SYSTEM_EMAIL, COMPANY_SYSTEM_USER_ID
from src.dalton.deployment_credentials.feishu_migration import (
    migrate_feishu_vault_credentials,
)
from src.server.database import user as user_db
from src.server.models.user import UserResponse
from src.utils.cache import redis_cache as redis_cache_mod

PM0_ID = "11111111-aaaa-4111-8111-111111111111"
PM1_ID = "22222222-bbbb-4222-8222-222222222222"
INTERNAL_ID = "33333333-cccc-4333-8333-333333333333"
INVITED_EXT_ID = "44444444-dddd-4444-8444-444444444444"
OUTSIDER_ID = "55555555-eeee-4555-8555-555555555555"
EMPTY_EMAIL_ID = "66666666-ffff-4666-8666-666666666666"
GHOST_ID = "77777777-1111-4777-8777-777777777777"
UNSEEN_PM0_ID = "88888888-2222-4888-8888-888888888888"

_ORIG_GET_DB_CONNECTION = roles_mod.get_db_connection
_ORIG_GET_PRIMARY_ADMIN_STRICT = access_tiers_mod.get_primary_admin_user_id_strict
_ORIG_GET_USER_SECRETS = scheduler_mod.get_user_secrets_decrypted


class UnifiedFakeDB:
    """In-memory PostgreSQL fake for Step 2 unified DB reads using ``create_autospec``."""

    def __init__(self) -> None:
        self.users: dict[str, dict[str, Any]] = {}
        self.roles: dict[str, dict[str, Any]] = {}
        self.members: dict[str, dict[str, Any]] = {}
        self.roster_pending: dict[str, dict[str, Any]] = {}
        self.pending_uuid_roles: dict[str, dict[str, Any]] = {}
        self.holder: dict[str, Any] | None = None
        self.import_state: dict[str, Any] | None = None
        self.audit: list[dict[str, Any]] = []
        self.fail_queries: bool = False
        self.sql_log: list[str] = []

    def _snapshot(self) -> dict[str, Any]:
        return copy.deepcopy(
            {
                "users": self.users,
                "roles": self.roles,
                "members": self.members,
                "roster_pending": self.roster_pending,
                "pending_uuid_roles": self.pending_uuid_roles,
                "holder": self.holder,
                "import_state": self.import_state,
                "audit": self.audit,
            }
        )

    def _restore(self, snap: dict[str, Any]) -> None:
        self.users = snap["users"]
        self.roles = snap["roles"]
        self.members = snap["members"]
        self.roster_pending = snap["roster_pending"]
        self.pending_uuid_roles = snap["pending_uuid_roles"]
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

                if db.fail_queries:
                    raise RuntimeError("simulated db outage")

                if sql.startswith("SET LOCAL lock_timeout"):
                    return cur
                if "pg_advisory_xact_lock" in sql:
                    cur._rows = [{"pg_advisory_xact_lock": None}]
                    return cur

                # --- dalton_roster_import_state ---
                if "FROM dalton_roster_import_state" in sql and sql.startswith("SELECT"):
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
                    for k in list(db.roster_pending):
                        if k.strip().lower() not in keep:
                            del db.roster_pending[k]
                    return cur
                if "DELETE FROM dalton_roster_pending" in sql and "email_norm <> %s" in sql:
                    return cur
                if "UPDATE dalton_roster_pending" in sql:
                    canonical = str(p[0])
                    norm = str(p[1]).strip().lower()
                    matched = [k for k in list(db.roster_pending) if k.strip().lower() == norm]
                    if matched:
                        for k in matched:
                            del db.roster_pending[k]
                        db.roster_pending[canonical] = {"email_norm": canonical, "initial_tier": "internal"}
                        cur._rows = [{"email_norm": canonical}]
                    return cur
                if "INSERT INTO dalton_roster_pending" in sql:
                    em = str(p[0])
                    db.roster_pending[em] = {"email_norm": em, "initial_tier": "internal"}
                    return cur
                if "FROM dalton_roster_pending" in sql and sql.startswith("SELECT"):
                    cur._rows = [
                        {"email": k.strip().lower(), "email_norm": k.strip().lower()}
                        for k in db.roster_pending
                        if k.strip()
                    ]
                    return cur

                # --- dalton_pending_roles_by_uuid ---
                if (
                    "DELETE FROM dalton_pending_roles_by_uuid" in sql
                    and "source = 'pending_pm'" in sql
                    and "granted_by = 'env_import'" in sql
                ):
                    for uid in list(db.pending_uuid_roles):
                        row = db.pending_uuid_roles[uid]
                        if (
                            row.get("source") == "pending_pm"
                            and row.get("granted_by") == "env_import"
                        ):
                            del db.pending_uuid_roles[uid]
                    return cur
                if sql == "DELETE FROM dalton_pending_roles_by_uuid WHERE source = 'pending_pm'":
                    for uid in list(db.pending_uuid_roles):
                        if db.pending_uuid_roles[uid].get("source") == "pending_pm":
                            del db.pending_uuid_roles[uid]
                    return cur
                if "DELETE FROM dalton_pending_roles_by_uuid" in sql and "source = 'pending_pm'" in sql:
                    keep = {str(u) for u in p[0]}
                    for uid in list(db.pending_uuid_roles):
                        if db.pending_uuid_roles[uid].get("source") == "pending_pm" and uid not in keep:
                            del db.pending_uuid_roles[uid]
                    return cur
                if "INSERT INTO dalton_pending_roles_by_uuid" in sql:
                    uid = str(p[0])
                    db.pending_uuid_roles[uid] = {
                        "user_id": uid,
                        "tier": "admin",
                        "source": "pending_pm",
                        "granted_by": "env_import",
                    }
                    return cur

                # --- users LEFT JOIN dalton_user_roles ---
                if "FROM users u LEFT JOIN dalton_user_roles r" in sql:
                    if "WHERE u.user_id = ANY" in sql:
                        wanted = [str(u) for u in p[0]]
                        rows = []
                        for uid in wanted:
                            urow = db.users.get(uid)
                            if urow is None:
                                continue
                            rrow = db.roles.get(uid)
                            rows.append(
                                {
                                    "user_id": uid,
                                    "email": str(urow.get("email") or "").strip().lower(),
                                    "tier": rrow["tier"] if rrow else None,
                                }
                            )
                        cur._rows = rows
                        return cur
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
                        for k in db.members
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
                if "SELECT tier FROM dalton_user_roles WHERE user_id = %s" in sql:
                    rrow = db.roles.get(str(p[0]))
                    if rrow is not None:
                        cur._rows = [{"tier": rrow["tier"]}]
                    return cur
                if "DELETE FROM dalton_user_roles WHERE granted_by IN ('env_import', 'member_seed')" in sql:
                    for uid in list(db.roles):
                        if db.roles[uid].get("granted_by") in ("env_import", "member_seed"):
                            del db.roles[uid]
                    return cur
                if "INSERT INTO dalton_user_roles" in sql:
                    uid = str(p[0])
                    tier = str(p[1])
                    granted_by = "env_import" if "'env_import'" in sql else str(p[2])
                    if "DO NOTHING" in sql:
                        if uid not in db.roles:
                            db.roles[uid] = {"user_id": uid, "tier": tier, "granted_by": granted_by}
                            cur._rows = [{"tier": tier}]
                    else:
                        db.roles[uid] = {"user_id": uid, "tier": tier, "granted_by": granted_by}
                        cur._rows = [dict(db.roles[uid])]
                    return cur

                # --- dalton_credential_holder ---
                if "SELECT holder_user_id FROM dalton_credential_holder" in sql:
                    if db.holder is not None:
                        cur._rows = [dict(db.holder)]
                    return cur
                if "DELETE FROM dalton_credential_holder" in sql:
                    if db.holder is not None and db.holder.get("updated_by") in ("env_import", "member_seed"):
                        db.holder = None
                    return cur
                if "INSERT INTO dalton_credential_holder" in sql:
                    uid = str(p[0])
                    updated_by = "env_import" if "'env_import'" in sql else str(p[1])
                    db.holder = {"singleton_id": 1, "holder_user_id": uid, "updated_by": updated_by}
                    cur._rows = [dict(db.holder)]
                    return cur

                # --- dalton_user_role_audit ---
                if "INSERT INTO dalton_user_role_audit" in sql:
                    db.audit.append(
                        {
                            "target_user_id": p[0],
                            "actor_user_id": p[1],
                            "action": p[2],
                            "previous_tier": p[3],
                            "new_tier": p[4],
                        }
                    )
                    return cur

                # --- users ---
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
                if "FROM users u LEFT JOIN user_preferences p" in sql:
                    uid = str(p[-1])
                    urow = db.users.get(uid)
                    if urow is not None:
                        now = datetime.now(timezone.utc)
                        cur._rows = [
                            {
                                "user_id": uid,
                                "email": urow.get("email"),
                                "name": urow.get("name", "Test User"),
                                "avatar_url": None,
                                "timezone": "UTC",
                                "locale": None,
                                "onboarding_completed": False,
                                "personalization_completed": False,
                                "auth_provider": "email",
                                "computer_choice": None,
                                "created_at": now,
                                "updated_at": now,
                                "last_login_at": now,
                                "has_api_key": bool(urow.get("has_api_key", False)),
                                "has_oauth_token": bool(urow.get("has_oauth_token", False)),
                                "user_preference_id": None,
                                "risk_preference": None,
                                "investment_preference": None,
                                "agent_preference": None,
                                "other_preference": None,
                                "model_preference": None,
                                "pref_created_at": None,
                                "pref_updated_at": None,
                            }
                        ]
                    return cur
                if "FROM users" in sql and "WHERE user_id = %s" in sql:
                    uid = str(p[-1])
                    urow = db.users.get(uid)
                    if urow is not None:
                        cur._rows = [dict(urow)]
                    return cur

                raise AssertionError(f"Unhandled SQL in UnifiedFakeDB: {sql} params={p!r}")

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


def _wire_fake_db(monkeypatch: pytest.MonkeyPatch, db: UnifiedFakeDB) -> None:
    get_db = db.make_get_db_connection()
    monkeypatch.setattr(roles_mod, "get_db_connection", get_db)
    monkeypatch.setattr(bootstrap_mod, "get_db_connection", get_db)
    monkeypatch.setattr(members_db, "get_db_connection", get_db)
    monkeypatch.setattr(invites_mod, "get_db_connection", get_db)
    monkeypatch.setattr(user_db, "get_db_connection", get_db)
    monkeypatch.setattr(company_auto_mod, "get_db_connection", get_db)


@pytest.fixture(autouse=True)
def _reset_caches(monkeypatch: pytest.MonkeyPatch):
    settings_mod.get_dalton_config.cache_clear()
    access_tiers_mod.reset_access_tier_caches_for_test()
    cred_mod.reset_credential_caches_for_test()
    invites_mod.invalidate_team_members_cache()
    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")
    monkeypatch.delenv("DALTON_PROFILE", raising=False)
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.delenv("DALTON_PM_USER_IDS", raising=False)
    monkeypatch.delenv("DALTON_ALLOWED_EMAILS", raising=False)
    yield
    settings_mod.get_dalton_config.cache_clear()
    access_tiers_mod.reset_access_tier_caches_for_test()
    cred_mod.reset_credential_caches_for_test()
    invites_mod.invalidate_team_members_cache()


# ---------------------------------------------------------------------------
# 1. Empty DB migration d068 ahead of d073 (to_regclass table probe)
# ---------------------------------------------------------------------------


def test_d068_probes_to_regclass_before_reading_d073_table_on_empty_db(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Running d068 on an empty DB (before d073 creates dalton_roster_import_state)
    must probe ``to_regclass('public.dalton_roster_import_state')`` and never fail."""
    monkeypatch.delenv("DALTON_PM_USER_IDS", raising=False)
    executed_sql: list[str] = []

    class _EmptySAConn:
        def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> Any:
            sql = " ".join(str(stmt).split())
            p = params or {}
            executed_sql.append(sql)

            class _Res:
                def __init__(self, rows: list[tuple[Any, ...]]) -> None:
                    self._rows = rows

                def fetchone(self) -> tuple[Any, ...] | None:
                    return self._rows[0] if self._rows else None

                def fetchall(self) -> list[tuple[Any, ...]]:
                    return list(self._rows)

            if sql.startswith("SELECT to_regclass("):
                tbl = str(p["name"]).removeprefix("public.")
                # d073 table does NOT exist when d068 runs
                if tbl == "dalton_roster_import_state":
                    return _Res([(None,)])
                return _Res([(tbl,)])
            if "FROM dalton_roster_import_state" in sql:
                raise AssertionError("d068 queried dalton_roster_import_state even though to_regclass was NULL")
            if "pg_advisory_xact_lock" in sql:
                return _Res([(None,)])
            if "INSERT INTO dalton_deployment_settings_meta" in sql:
                return _Res([])
            if "FROM dalton_deployment_settings_meta" in sql:
                return _Res([(0,)])
            return _Res([])

    conn = _EmptySAConn()
    assert access_tiers_mod.get_primary_admin_user_id_sync(sa_conn=conn) is None
    res = migrate_feishu_vault_credentials(conn)
    assert res.migrated is False
    assert res.reason == "owner_unconfigured"
    assert any("to_regclass" in s for s in executed_sql)


def test_d068_respects_holder_sealed_true_and_never_reads_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_PM_USER_IDS", PM0_ID)
    settings_mod.get_dalton_config.cache_clear()

    class _SealedEmptySAConn:
        def execute(self, stmt: Any, params: dict[str, Any] | None = None) -> Any:
            sql = " ".join(str(stmt).split())
            p = params or {}

            class _Res:
                def __init__(self, rows: list[tuple[Any, ...]]) -> None:
                    self._rows = rows

                def fetchone(self) -> tuple[Any, ...] | None:
                    return self._rows[0] if self._rows else None

            if sql.startswith("SELECT to_regclass("):
                return _Res([(str(p["name"]).removeprefix("public."),)])
            if "FROM dalton_roster_import_state" in sql:
                return _Res([(True,)])
            return _Res([])

    assert access_tiers_mod.get_primary_admin_user_id_sync(sa_conn=_SealedEmptySAConn()) is None


# ---------------------------------------------------------------------------
# 2. Startup final import sealing & zero env reads after cutover
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_startup_seals_import_and_subsequent_reads_ignore_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings_mod.get_dalton_config.cache_clear()

    db = UnifiedFakeDB()
    db.users = {
        PM0_ID: {"user_id": PM0_ID, "email": "pm0@example.com"},
        INTERNAL_ID: {"user_id": INTERNAL_ID, "email": "internal@example.com"},
        OUTSIDER_ID: {"user_id": OUTSIDER_ID, "email": "outsider@other.example.com"},
    }
    db.roles = {
        PM0_ID: {"user_id": PM0_ID, "tier": "admin", "granted_by": "cli"},
        INTERNAL_ID: {"user_id": INTERNAL_ID, "tier": "internal", "granted_by": "cli"},
    }
    db.holder = {"singleton_id": 1, "holder_user_id": PM0_ID, "updated_by": "cli"}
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

    await bootstrap_mod.run_auth_db_startup_hook("oss")
    assert db.import_state is not None
    assert db.import_state["roles_sealed"] is True
    assert db.import_state["holder_sealed"] is True

    # Mutate env to arbitrary values: online reads and re-runs MUST ignore env!
    monkeypatch.setenv("DALTON_PM_USER_IDS", OUTSIDER_ID)
    monkeypatch.setenv("DALTON_ALLOWED_EMAILS", "outsider@other.example.com")
    settings_mod.get_dalton_config.cache_clear()
    access_tiers_mod.reset_access_tier_caches_for_test()

    summary2 = await bootstrap_mod.import_env_roster_to_db(seal=True)
    assert summary2["skipped"] is True

    assert await access_tiers_mod.get_user_tier(PM0_ID) == "admin"
    assert await access_tiers_mod.get_user_tier(INTERNAL_ID) == "internal"
    assert await access_tiers_mod.get_user_tier(OUTSIDER_ID) == "external"
    assert await access_tiers_mod.get_primary_admin_user_id() == PM0_ID
    assert await cred_mod.get_team_credential_holder_id_async() == PM0_ID


@pytest.mark.asyncio
async def test_log_dalton_auth_startup_does_not_require_env_rosters(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(app_settings, "SUPABASE_URL", "https://example.supabase.co")
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "s" * 40)
    monkeypatch.delenv("DALTON_ALLOWED_EMAILS", raising=False)
    monkeypatch.delenv("DALTON_PM_USER_IDS", raising=False)
    monkeypatch.setattr(
        dalton_auth_mod,
        "_check_supabase_signup_disabled",
        create_autospec(dalton_auth_mod._check_supabase_signup_disabled, return_value=True),
    )
    with caplog.at_level(logging.ERROR):
        assert await dalton_auth_mod.log_dalton_auth_startup_if_enabled() is True
    assert "DALTON_ALLOWED_EMAILS" not in caplog.text
    assert "DALTON_PM_USER_IDS" not in caplog.text


# ---------------------------------------------------------------------------
# 3. Missing-row parity: caller tier, owner tier, channel & MCP OAuth liveness
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_missing_role_row_parity_across_owner_channel_and_mcp_oauth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = UnifiedFakeDB()
    db.users = {
        PM0_ID: {"user_id": PM0_ID, "email": "pm0@example.com"},
        INTERNAL_ID: {"user_id": INTERNAL_ID, "email": "internal@example.com"},
        INVITED_EXT_ID: {"user_id": INVITED_EXT_ID, "email": "  EXT01@invite.example.local  "},
        OUTSIDER_ID: {"user_id": OUTSIDER_ID, "email": "outsider@other.example.com"},
        EMPTY_EMAIL_ID: {"user_id": EMPTY_EMAIL_ID, "email": "   "},
        COMPANY_SYSTEM_USER_ID: {
            "user_id": COMPANY_SYSTEM_USER_ID,
            "email": COMPANY_SYSTEM_EMAIL,
        },
    }
    db.roles = {
        PM0_ID: {"user_id": PM0_ID, "tier": "admin", "granted_by": "env_import"},
        INTERNAL_ID: {"user_id": INTERNAL_ID, "tier": "internal", "granted_by": "env_import"},
    }
    # INVITED_EXT_ID has NO role row yet, only a pre-existing dalton_members entry (padded)
    db.members = {
        " ext01@invite.example.local ": {
            "email": " ext01@invite.example.local ",
            "username": "ext01",
            "source": "invite",
            "invited_by_user_id": PM0_ID,
        }
    }
    _wire_fake_db(monkeypatch, db)

    # 1. Caller tier
    assert await access_tiers_mod.get_user_tier(PM0_ID) == "admin"
    assert await access_tiers_mod.get_user_tier(INTERNAL_ID) == "internal"
    assert await access_tiers_mod.get_user_tier(OUTSIDER_ID) == "external"
    assert await access_tiers_mod.get_user_tier(EMPTY_EMAIL_ID) == "external"
    assert await access_tiers_mod.get_user_tier(GHOST_ID) == "external"
    assert await access_tiers_mod.get_user_tier(COMPANY_SYSTEM_USER_ID) == "company"

    # 2. Owner classification (single + batch)
    assert await access_tiers_mod.classify_owner_tier(PM0_ID) == "admin"
    assert await access_tiers_mod.classify_owner_tier(INTERNAL_ID) == "internal"
    assert await access_tiers_mod.classify_owner_tier(OUTSIDER_ID) == "external"
    assert await access_tiers_mod.classify_owner_tier(EMPTY_EMAIL_ID) == "unknown"
    assert await access_tiers_mod.classify_owner_tier(GHOST_ID) == "unknown"
    assert await access_tiers_mod.classify_owner_tier(COMPANY_SYSTEM_USER_ID) == "company"

    access_tiers_mod.reset_access_tier_caches_for_test()
    batch = await access_tiers_mod.classify_owner_tiers_batch(
        [PM0_ID, INTERNAL_ID, OUTSIDER_ID, EMPTY_EMAIL_ID, GHOST_ID, COMPANY_SYSTEM_USER_ID]
    )
    assert batch == {
        PM0_ID: "admin",
        INTERNAL_ID: "internal",
        OUTSIDER_ID: "external",
        EMPTY_EMAIL_ID: "unknown",
        GHOST_ID: "unknown",
        COMPANY_SYSTEM_USER_ID: "company",
    }

    # 3. Channel & MCP OAuth member liveness
    assert await access_tiers_mod.check_team_member_status_live(PM0_ID) == "active"
    assert await access_tiers_mod.check_team_member_status_live(INVITED_EXT_ID) == "active"
    assert await access_tiers_mod.check_team_member_status_live(OUTSIDER_ID) == "removed"
    assert await access_tiers_mod.check_team_member_status_live(EMPTY_EMAIL_ID) == "removed"
    assert await access_tiers_mod.check_team_member_status_live(GHOST_ID) == "removed"

    ok_active, reason_active = await mcp_oauth_mod._check_member_active(INVITED_EXT_ID)
    assert (ok_active, reason_active) == (True, None)
    ok_outsider, reason_outsider = await mcp_oauth_mod._check_member_active(OUTSIDER_ID)
    assert (ok_outsider, reason_outsider) == (False, "member_removed")

    # 4. DB failure -> lookup_error (and GrantCheckUnavailableError -> 503 in MCP OAuth)
    db.fail_queries = True
    assert await access_tiers_mod.check_team_member_status_live(PM0_ID) == "lookup_error"
    with pytest.raises(mcp_oauth_mod.GrantCheckUnavailableError):
        await mcp_oauth_mod._check_member_active(PM0_ID)
    assert await access_tiers_mod.classify_owner_tier(OUTSIDER_ID) == "unknown"


# ---------------------------------------------------------------------------
# 4. 5s fenced cache: prevents concurrent in-flight stale backfill + Redis broadcast
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_monotonic_fence_prevents_inflight_stale_read_backfill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An in-flight DB read started before an invalidation must NOT backfill stale tier."""
    read_started = asyncio.Event()
    release_read = asyncio.Event()
    call_count = 0

    async def _slow_get_user_role(user_id: str, *, conn: Any = None) -> Any:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            read_started.set()
            await release_read.wait()
            return "internal"  # stale value read before demotion
        return "external"  # new value after demotion

    monkeypatch.setattr(
        roles_mod,
        "get_user_role",
        create_autospec(roles_mod.get_user_role, side_effect=_slow_get_user_role),
    )

    task_t1 = asyncio.create_task(access_tiers_mod.get_user_tier(INTERNAL_ID))
    await read_started.wait()

    # Invalidation broadcast arrives while T1 is in flight!
    access_tiers_mod.handle_user_roles_changed_message(INTERNAL_ID.encode("utf-8"))

    # Release stale T1: it returns what it read, but MUST NOT populate _role_cache
    release_read.set()
    assert await task_t1 == "internal"
    assert INTERNAL_ID not in access_tiers_mod._role_cache

    # Next call T2 misses cache and sees the fresh demoted tier ('external')
    assert await access_tiers_mod.get_user_tier(INTERNAL_ID) == "external"
    assert call_count == 2
    # Subsequent call within 5s hits cache (no 3rd DB call)
    assert await access_tiers_mod.get_user_tier(INTERNAL_ID) == "external"
    assert call_count == 2


@pytest.mark.asyncio
async def test_missing_row_and_conn_bypass_cache_and_redis_publish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = UnifiedFakeDB()
    db.roles = {
        INTERNAL_ID: {"user_id": INTERNAL_ID, "tier": "internal", "granted_by": "env_import"},
    }
    _wire_fake_db(monkeypatch, db)

    # 1. Missing row is NEVER cached
    assert await access_tiers_mod.get_user_tier(OUTSIDER_ID) == "external"
    assert OUTSIDER_ID not in access_tiers_mod._role_cache
    # Promote outsider -> immediately visible without waiting 5s!
    db.roles[OUTSIDER_ID] = {"user_id": OUTSIDER_ID, "tier": "internal", "granted_by": "set_tier"}
    assert await access_tiers_mod.get_user_tier(OUTSIDER_ID) == "internal"

    # 2. conn is not None ALWAYS bypasses cache
    assert await access_tiers_mod.get_user_tier(INTERNAL_ID) == "internal"
    db.roles[INTERNAL_ID]["tier"] = "external"
    # Without conn -> still cached 'internal' within 5s
    assert await access_tiers_mod.get_user_tier(INTERNAL_ID) == "internal"
    # With conn -> bypasses cache and reads live 'external'
    async with roles_mod.get_db_connection() as conn:
        assert await access_tiers_mod.get_user_tier(INTERNAL_ID, conn=conn) == "external"

    # 3. publish_user_roles_changed publishes to dalton:user_roles:changed
    published: list[tuple[str, str]] = []

    class _FakeRedisClient:
        async def publish(self, channel: str, payload: str) -> int:
            published.append((channel, payload))
            return 1

    fake_cache = create_autospec(redis_cache_mod.RedisCacheClient, instance=True)
    fake_cache.enabled = True
    fake_cache.client = _FakeRedisClient()
    monkeypatch.setattr(
        redis_cache_mod,
        "get_cache_client",
        create_autospec(redis_cache_mod.get_cache_client, return_value=fake_cache),
    )
    await access_tiers_mod.publish_user_roles_changed(INTERNAL_ID)
    assert published == [(access_tiers_mod.USER_ROLES_CHANGED_CHANNEL, INTERNAL_ID)]


# ---------------------------------------------------------------------------
# 5. LKG + Cold-Start Degradation (503 vs /users/me 200) + Unsealed Holder Fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_lkg_survives_db_outage_and_broadcast_never_clears_lkg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = UnifiedFakeDB()
    db.users = {PM0_ID: {"user_id": PM0_ID, "email": "pm0@example.com"}}
    db.roles = {PM0_ID: {"user_id": PM0_ID, "tier": "admin", "granted_by": "env_import"}}
    db.holder = {"singleton_id": 1, "holder_user_id": PM0_ID, "updated_by": "env_import"}
    db.import_state = {"singleton_id": 1, "roles_sealed": True, "holder_sealed": True}
    _wire_fake_db(monkeypatch, db)

    # Warm up LKG
    assert await cred_mod.get_team_credential_holder_id_async() == PM0_ID
    assert await access_tiers_mod.get_primary_admin_user_id() == PM0_ID

    # Broadcast invalidation MUST NOT clear LKG
    access_tiers_mod.handle_user_roles_changed_message("*")

    # Simulate DB outage: reads fall back to LKG instead of failing
    db.fail_queries = True
    assert await cred_mod.get_team_credential_holder_id_async() == PM0_ID
    assert await access_tiers_mod.get_primary_admin_user_id() == PM0_ID
    assert await access_tiers_mod.get_primary_admin_user_id_strict() == PM0_ID

    # Write guard STILL fails closed with 503 even when LKG is warm!
    with pytest.raises(HTTPException) as exc_503:
        await cred_mod.is_catalog_admin_async(PM0_ID)
    assert exc_503.value.status_code == 503


@pytest.mark.asyncio
async def test_cold_start_outage_returns_503_for_credentials_and_200_for_users_me(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = UnifiedFakeDB()
    db.users = {INTERNAL_ID: {"user_id": INTERNAL_ID, "email": "internal@example.com"}}
    _wire_fake_db(monkeypatch, db)

    # Cold start: sync holder read fails with 503 and no LKG exists
    sync_holder_spy = create_autospec(
        cred_mod._fetch_local_holder_id_sync,
        side_effect=HTTPException(status_code=503, detail="db down"),
    )
    monkeypatch.setattr(cred_mod, "_fetch_local_holder_id_sync", sync_holder_spy)

    # 1. Credential-dependent callers receive HTTP 503
    with pytest.raises(HTTPException) as exc_503:
        cred_mod.get_team_credential_holder_id()
    assert exc_503.value.status_code == 503
    with pytest.raises(HTTPException) as exc_cred_503:
        cred_mod.credential_user_id(INTERNAL_ID)
    assert exc_cred_503.value.status_code == 503

    # 2. Primary admin cold start: non-strict returns None, strict propagates
    db.fail_queries = True
    assert await access_tiers_mod.get_primary_admin_user_id() is None
    with pytest.raises(RuntimeError, match="simulated db outage"):
        await access_tiers_mod.get_primary_admin_user_id_strict()
    db.fail_queries = False

    # 3. /users/me profile read uses async try_resolve_credential_holder_id_async (never sync connect on event loop)
    sync_holder_spy.reset_mock()
    orig_get_holder = roles_mod.get_credential_holder_id
    monkeypatch.setattr(
        roles_mod,
        "get_credential_holder_id",
        create_autospec(
            orig_get_holder,
            side_effect=RuntimeError("async holder lookup failed"),
        ),
    )
    resolved_uid, unavailable = await cred_mod.try_resolve_credential_holder_id_async(INTERNAL_ID)
    assert resolved_uid == INTERNAL_ID
    assert unavailable is True
    sync_holder_spy.assert_not_called()

    res = await user_db.get_user_with_preferences(INTERNAL_ID)
    assert res is not None
    assert res["user"]["user_id"] == INTERNAL_ID
    assert res["user"]["credential_status_unavailable"] is True
    user_model = UserResponse.model_validate(res["user"])
    assert user_model.credential_status_unavailable is True
    sync_holder_spy.assert_not_called()

    # 4. Once LKG is warmed via async lookup, transient async failure falls back to LKG cleanly
    monkeypatch.setattr(roles_mod, "get_credential_holder_id", orig_get_holder)
    _wire_fake_db(monkeypatch, db)
    db.holder = {"singleton_id": 1, "holder_user_id": PM0_ID, "updated_by": "env_import"}
    sync_holder_spy.reset_mock()
    monkeypatch.setattr(cred_mod, "_fetch_local_holder_id_sync", sync_holder_spy)
    assert await cred_mod.try_resolve_credential_holder_id_async(INTERNAL_ID) == (PM0_ID, False)
    db.fail_queries = True
    assert await cred_mod.try_resolve_credential_holder_id_async(INTERNAL_ID) == (PM0_ID, False)
    sync_holder_spy.assert_not_called()


@pytest.mark.asyncio
async def test_unsealed_holder_ignores_env_and_reads_db_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_PM_USER_IDS", f"{UNSEEN_PM0_ID},{PM1_ID}")
    monkeypatch.setenv("DALTON_ALLOWED_EMAILS", "outsider@other.example.com")
    settings_mod.get_dalton_config.cache_clear()

    db = UnifiedFakeDB()
    db.import_state = {"singleton_id": 1, "roles_sealed": True, "holder_sealed": False}
    _wire_fake_db(monkeypatch, db)

    # Even if holder_sealed=FALSE and dalton_credential_holder is empty, env is never consulted
    assert await cred_mod.get_team_credential_holder_id_async() is None
    assert await access_tiers_mod.get_primary_admin_user_id() is None

    db.import_state["holder_sealed"] = True
    assert await cred_mod.get_team_credential_holder_id_async() is None
    assert await access_tiers_mod.get_primary_admin_user_id() is None


# ---------------------------------------------------------------------------
# 6. Scheduler pre-claim required_secrets validation (BOTH container and host)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("runner", ["container", "host"])
async def test_scheduler_pre_claim_defers_when_primary_admin_or_secrets_missing(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    runner: str,
) -> None:
    now = datetime(2026, 12, 4, 15, 0, tzinfo=timezone.utc)
    run_id = "aaaaaaaa-1111-4aaa-8aaa-aaaaaaaaaaaa"
    slot_updates: list[str] = []
    run_starting_updates: list[str] = []

    cand_row = {
        "run_id": run_id,
        "job_key": "test-job",
        "trigger_source": "cron",
        "triggered_by_user_id": None,
        "scheduled_slot_utc": now,
        "deadline_utc": now + timedelta(hours=1),
        "low_mem_since_utc": None,
        "enabled": True,
        "paused_by_user": False,
        "runner": runner,
        "command_argv": ["echo", "ok"],
        "workdir": "/tmp",
        "timeout_seconds": 300,
        "no_output_timeout_seconds": 120,
        "required_secrets": json.dumps(["SECRET_A", "SECRET_B"]),
        "notify_enabled": False,
        "timezone": "UTC",
        "deleted_at": None,
    }

    def _make_sched_conn() -> Any:
        conn = create_autospec(AsyncConnection, instance=True)

        @asynccontextmanager
        async def _tx_cm(*args: Any, **kwargs: Any):
            yield None

        conn.transaction.side_effect = _tx_cm

        def _make_cursor(*args: Any, **kwargs: Any) -> Any:
            cur = create_autospec(AsyncCursor, instance=True)
            cur._rows = []
            cur.rowcount = 1

            async def _exec(q: Any, params: Any = None, **kw: Any) -> Any:
                sql = " ".join(str(q).split())
                cur._rows = []
                if "FROM dalton_data_task_slot" in sql:
                    cur._rows = [
                        {
                            "slot_id": 1,
                            "generation": 1,
                            "slot_state": "idle",
                            "active_run_id": None,
                            "active_job_key": None,
                        }
                    ]
                elif "FROM dalton_data_task_runs r LEFT JOIN dalton_data_task_defs" in sql:
                    cur._rows = [dict(cand_row)]
                elif "UPDATE dalton_data_task_slot" in sql:
                    slot_updates.append(sql)
                    cur._rows = [{"generation": 2}]
                elif "SELECT enabled, paused_by_user, deleted_at FROM dalton_data_task_defs" in sql:
                    cur._rows = [{"enabled": True, "paused_by_user": False, "deleted_at": None}]
                elif "UPDATE dalton_data_task_runs r SET status = 'starting'" in sql:
                    run_starting_updates.append(sql)
                return cur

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

        conn.cursor.side_effect = _make_cursor
        return conn

    monkeypatch.setattr(
        scheduler_mod,
        "expire_low_memory_runs",
        create_autospec(scheduler_mod.expire_low_memory_runs, return_value=[]),
    )

    # Case A: primary admin unavailable (strict lookup raises) -> stays queued, slot untouched
    monkeypatch.setattr(
        access_tiers_mod,
        "get_primary_admin_user_id_strict",
        create_autospec(
            _ORIG_GET_PRIMARY_ADMIN_STRICT,
            side_effect=RuntimeError("db down"),
        ),
    )
    with caplog.at_level(logging.WARNING):
        res_a = await scheduler_mod.claim_next_queued_run(
            _make_sched_conn(), now_utc=now, available_memory_mb=4096
        )
    assert res_a is None
    assert slot_updates == []
    assert run_starting_updates == []
    assert "primary_admin_unavailable" in caplog.text

    # Case B: Vault query fails -> vault_query_failed, stays queued
    caplog.clear()
    monkeypatch.setattr(
        access_tiers_mod,
        "get_primary_admin_user_id_strict",
        create_autospec(_ORIG_GET_PRIMARY_ADMIN_STRICT, return_value=PM0_ID),
    )
    monkeypatch.setattr(
        scheduler_mod,
        "get_user_secrets_decrypted",
        create_autospec(
            _ORIG_GET_USER_SECRETS,
            side_effect=RuntimeError("decrypt timeout"),
        ),
    )
    with caplog.at_level(logging.WARNING):
        res_b = await scheduler_mod.claim_next_queued_run(
            _make_sched_conn(), now_utc=now, available_memory_mb=4096
        )
    assert res_b is None
    assert slot_updates == []
    assert run_starting_updates == []
    assert "vault_query_failed" in caplog.text

    # Case C: Vault query succeeds with one declared secret missing -> logs warning and STILL claims with available subset
    caplog.clear()
    import src.dalton.maintenance_gate as maint_mod

    monkeypatch.setattr(
        maint_mod,
        "enforce_maintenance_admission_in_txn",
        create_autospec(maint_mod.enforce_maintenance_admission_in_txn, return_value=None),
    )
    monkeypatch.setattr(
        scheduler_mod,
        "get_user_secrets_decrypted",
        create_autospec(
            _ORIG_GET_USER_SECRETS,
            return_value={"SECRET_A": "val-a"},
        ),
    )
    with caplog.at_level(logging.WARNING):
        res_c = await scheduler_mod.claim_next_queued_run(
            _make_sched_conn(), now_utc=now, available_memory_mb=4096
        )
    assert res_c is not None
    assert res_c.resolved_secrets == {"SECRET_A": "val-a"}
    assert "SECRET_B" in caplog.text
    assert len(slot_updates) == 1
    assert len(run_starting_updates) == 1

    # Case D: All declared secrets present -> claims slot & transitions to starting
    slot_updates.clear()
    run_starting_updates.clear()
    monkeypatch.setattr(
        scheduler_mod,
        "get_user_secrets_decrypted",
        create_autospec(
            _ORIG_GET_USER_SECRETS,
            return_value={"SECRET_A": "val-a", "SECRET_B": "val-b"},
        ),
    )
    res_d = await scheduler_mod.claim_next_queued_run(
        _make_sched_conn(), now_utc=now, available_memory_mb=4096
    )
    assert res_d is not None
    assert res_d.resolved_secrets == {"SECRET_A": "val-a", "SECRET_B": "val-b"}
    assert len(slot_updates) == 1
    assert len(run_starting_updates) == 1


# ---------------------------------------------------------------------------
# 7. Running conversation picks up new tier on NEXT tool call (§3.3)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_running_conversation_reads_new_tier_on_next_tool_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", "test-bridge-admin-token-0123456789abcdef")
    db = UnifiedFakeDB()
    db.roles = {
        INTERNAL_ID: {"user_id": INTERNAL_ID, "tier": "internal", "granted_by": "env_import"},
    }
    _wire_fake_db(monkeypatch, db)

    # Even if a legacy config carries stale caller_tier="internal", live user_id wins
    cfg = {
        "configurable": {
            "user_id": INTERNAL_ID,
            "workspace_id": "ws-1",
            "thread_id": "th-1",
            "caller_tier": "internal",
        }
    }

    async with caller_id_mod.abound_caller_from_config(cfg, "th-1"):
        env1 = caller_id_mod.caller_env()
    claims1 = caller_id_mod.verify_caller_token(env1["DALTON_CALLER_TOKEN"])
    assert claims1 is not None and claims1["tier"] == "internal"

    # Demote member mid-conversation and broadcast invalidation
    db.roles[INTERNAL_ID]["tier"] = "external"
    access_tiers_mod.handle_user_roles_changed_message(INTERNAL_ID)

    # Next tool call in the SAME running conversation signs tier="external"
    async with caller_id_mod.abound_caller_from_config(cfg, "th-1"):
        env2 = caller_id_mod.caller_env()
    claims2 = caller_id_mod.verify_caller_token(env2["DALTON_CALLER_TOKEN"])
    assert claims2 is not None and claims2["tier"] == "external"

    # Verify ptc_run.py no longer freezes _turn_caller_tier into extra_configurable
    ptc_run_src = (
        Path(__file__).resolve().parents[3]
        / "src"
        / "server"
        / "handlers"
        / "chat"
        / "agent_run.py"
    ).read_text(encoding="utf-8")
    assert "_turn_caller_tier" not in ptc_run_src


# ---------------------------------------------------------------------------
# 8. Company automation snapshot error propagation + neutral error copy
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_company_automation_snapshot_propagates_db_errors_and_neutral_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = UnifiedFakeDB()
    db.users = {
        INTERNAL_ID: {"user_id": INTERNAL_ID, "email": "internal@example.com"},
        OUTSIDER_ID: {"user_id": OUTSIDER_ID, "email": "outsider@other.example.com"},
    }
    db.roles = {
        INTERNAL_ID: {"user_id": INTERNAL_ID, "tier": "internal", "granted_by": "env_import"},
    }

    # Wrap FakeDB cursor in a plain non-Mock connection object because
    # resolve_owner_tier_for_snapshot treats raw NonCallableMock conn as stubbed unit-test conn.
    fake_get_db = db.make_get_db_connection()

    class _PlainConnProxy:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def cursor(self, *args: Any, **kwargs: Any) -> Any:
            return self._inner.cursor(*args, **kwargs)

    @asynccontextmanager
    async def _plain_get_db(conn: Any = None):
        if conn is not None:
            yield conn
            return
        async with fake_get_db() as inner:
            yield _PlainConnProxy(inner)

    monkeypatch.setattr(
        company_auto_mod,
        "get_db_connection",
        create_autospec(_ORIG_GET_DB_CONNECTION, side_effect=_plain_get_db),
    )

    assert await company_auto_mod.resolve_owner_tier_for_snapshot(INTERNAL_ID) == "internal"
    assert await company_auto_mod.resolve_owner_tier_for_snapshot(OUTSIDER_ID) == "external"
    assert await company_auto_mod.resolve_owner_tier_for_snapshot(COMPANY_SYSTEM_USER_ID) == "company"

    # DB failure MUST propagate (never silently become 'external')
    db.fail_queries = True
    with pytest.raises(RuntimeError, match="simulated db outage"):
        await company_auto_mod.resolve_owner_tier_for_snapshot(INTERNAL_ID)

    # Neutral error copy: no DALTON_PM_USER_IDS in router, internal_llm_router, system_jobs
    repo_root = Path(__file__).resolve().parents[3]
    for rel in (
        "src/dalton/app/router.py",
        "src/dalton/app/internal_llm_router.py",
        "src/dalton/autonomy/system_jobs.py",
    ):
        txt = (repo_root / rel).read_text(encoding="utf-8")
        assert "未配置首位管理员 DALTON_PM_USER_IDS" not in txt
        assert "DALTON_PM_USER_IDS is not configured" not in txt


# ---------------------------------------------------------------------------
# 9. Roster DB failure -> HTTP 503 (never 403 / empty cache) on /auth/sync & /users/me
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failing_fn",
    [
        "list_local_role_member_emails",
        "list_roster_pending_emails",
        "list_member_emails",
    ],
)
async def test_roster_db_failure_returns_503_not_403_on_auth_sync_and_users_me(
    monkeypatch: pytest.MonkeyPatch,
    failing_fn: str,
) -> None:
    """When any DB roster lookup fails, is_team_member raises HTTP 503 (never caches empty set or 403s) and both /auth/sync and /users/me return 503."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import src.dalton.auth as dalton_auth
    import src.server.app.users as users_app
    import src.server.auth.jwt_bearer as jwt_bearer
    from src.server.auth.jwt_bearer import AuthInfo

    db = UnifiedFakeDB()
    db.users = {INTERNAL_ID: {"user_id": INTERNAL_ID, "email": "internal@example.com"}}
    db.roles = {INTERNAL_ID: {"user_id": INTERNAL_ID, "tier": "internal", "granted_by": "env_import"}}
    _wire_fake_db(monkeypatch, db)
    invites_mod.invalidate_team_members_cache()

    orig_target = getattr(members_db, failing_fn)
    monkeypatch.setattr(
        members_db,
        failing_fn,
        create_autospec(orig_target, side_effect=RuntimeError("db connection lost")),
    )

    # 1. Direct invites.is_team_member / get_team_member_emails raise 503 and do NOT write cache
    with pytest.raises(HTTPException) as exc_member:
        await invites_mod.is_team_member("internal@example.com")
    assert exc_member.value.status_code == 503
    assert invites_mod._positive_member_cache == {}

    with pytest.raises(HTTPException) as exc_emails:
        await invites_mod.get_team_member_emails()
    assert exc_emails.value.status_code == 503

    # 2. HTTP /api/v1/auth/sync and /api/v1/users/me both return 503 (NOT 403!)
    monkeypatch.setattr(
        dalton_auth,
        "_ensure_dalton_auth_ready",
        create_autospec(dalton_auth._ensure_dalton_auth_ready, return_value=None),
    )
    monkeypatch.setattr(
        jwt_bearer,
        "_decode_token",
        create_autospec(
            jwt_bearer._decode_token,
            return_value=AuthInfo(user_id=INTERNAL_ID),
        ),
    )
    monkeypatch.setattr(
        dalton_auth,
        "_extract_token_claims",
        create_autospec(
            dalton_auth._extract_token_claims,
            return_value={
                "sub": INTERNAL_ID,
                "email": "internal@example.com",
                "is_anonymous": False,
            },
        ),
    )

    app = FastAPI()
    app.include_router(users_app.router)
    with TestClient(app) as client:
        r_sync = client.post(
            "/api/v1/auth/sync",
            headers={"Authorization": "Bearer fake-jwt"},
            json={"email": "internal@example.com"},
        )
        assert r_sync.status_code == 503

        r_me = client.get(
            "/api/v1/users/me",
            headers={"Authorization": "Bearer fake-jwt"},
        )
        assert r_me.status_code == 503


# ---------------------------------------------------------------------------
# 10. First-login role seeding skips DALTON_PM_USER_IDS when holder_sealed=TRUE
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_first_login_seed_never_reads_env_pm_for_holder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """maybe_seed_user_role_on_login never consults DALTON_PM_USER_IDS to populate holder."""
    from tests.unit.dalton.test_tier_import_and_shadow import FakeRosterDB

    monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")
    monkeypatch.setenv("DALTON_PM_USER_IDS", UNSEEN_PM0_ID)
    settings_mod.get_dalton_config.cache_clear()

    db = FakeRosterDB()
    db.users = {UNSEEN_PM0_ID: {"user_id": UNSEEN_PM0_ID, "email": "pm0@example.com"}}
    db.pending_uuid_roles = {
        UNSEEN_PM0_ID: {
            "user_id": UNSEEN_PM0_ID,
            "tier": "admin",
            "source": "pending_pm",
            "granted_by": "env_import",
        }
    }
    db.import_state = {"singleton_id": 1, "roles_sealed": True, "holder_sealed": False}
    monkeypatch.setattr(
        roles_mod,
        "get_db_connection",
        create_autospec(_ORIG_GET_DB_CONNECTION, side_effect=db.make_get_db_connection()),
    )

    seeded = await roles_mod.maybe_seed_user_role_on_login(
        user_id=UNSEEN_PM0_ID,
        email="pm0@example.com",
    )
    assert seeded == "admin"
    assert db.holder is None


@pytest.mark.asyncio
async def test_arbitrary_env_vars_do_not_affect_tiers_or_credential_holder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Step 4: setting DALTON_PM_USER_IDS / DALTON_ALLOWED_EMAILS to arbitrary values has zero effect."""
    db = UnifiedFakeDB()
    db.users = {
        PM0_ID: {"user_id": PM0_ID, "email": "pm0@example.com"},
        INTERNAL_ID: {"user_id": INTERNAL_ID, "email": "internal@example.com"},
        OUTSIDER_ID: {"user_id": OUTSIDER_ID, "email": "outsider@other.example.com"},
    }
    db.roles = {
        PM0_ID: {"user_id": PM0_ID, "tier": "admin", "granted_by": "cli"},
        INTERNAL_ID: {"user_id": INTERNAL_ID, "tier": "internal", "granted_by": "cli"},
    }
    db.holder = {"singleton_id": 1, "holder_user_id": PM0_ID, "updated_by": "cli"}
    db.import_state = {"singleton_id": 1, "roles_sealed": True, "holder_sealed": True}
    _wire_fake_db(monkeypatch, db)

    monkeypatch.delenv("DALTON_PM_USER_IDS", raising=False)
    monkeypatch.delenv("DALTON_ALLOWED_EMAILS", raising=False)
    settings_mod.get_dalton_config.cache_clear()
    access_tiers_mod.reset_access_tier_caches_for_test()
    cred_mod.reset_credential_caches_for_test()

    baseline = (
        await access_tiers_mod.get_user_tier(PM0_ID),
        await access_tiers_mod.get_user_tier(INTERNAL_ID),
        await access_tiers_mod.get_user_tier(OUTSIDER_ID),
        await access_tiers_mod.classify_owner_tier(OUTSIDER_ID),
        await access_tiers_mod.get_primary_admin_user_id(),
        await cred_mod.get_team_credential_holder_id_async(),
    )
    assert baseline == ("admin", "internal", "external", "external", PM0_ID, PM0_ID)

    # Set both removed env vars to arbitrary values -> results stay identical
    monkeypatch.setenv("DALTON_PM_USER_IDS", f"{OUTSIDER_ID},{UNSEEN_PM0_ID}")
    monkeypatch.setenv("DALTON_ALLOWED_EMAILS", "outsider@other.example.com,anyone@evil.test")
    settings_mod.get_dalton_config.cache_clear()
    access_tiers_mod.reset_access_tier_caches_for_test()
    cred_mod.reset_credential_caches_for_test()

    after_env = (
        await access_tiers_mod.get_user_tier(PM0_ID),
        await access_tiers_mod.get_user_tier(INTERNAL_ID),
        await access_tiers_mod.get_user_tier(OUTSIDER_ID),
        await access_tiers_mod.classify_owner_tier(OUTSIDER_ID),
        await access_tiers_mod.get_primary_admin_user_id(),
        await cred_mod.get_team_credential_holder_id_async(),
    )
    assert after_env == baseline
