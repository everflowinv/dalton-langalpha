"""Unit tests for Lane 245 Step 2d: 30-day expired member purge (identity & personal config).

All test doubles use ``unittest.mock.create_autospec`` and make no real DB or
network calls. Covers:

1. Boundary-time mutual exclusion between restore and expiry claim.
2. Full 3-step purge (``purge_prepare -> purge_db -> purge_auth -> done``):
   - Personal credentials, local sessions/refresh tokens/roles, personal
     integrations & OAuth states, secrets, OAuth tokens, MCP personal grants &
     PATs, personal channel identities & bindings, and personal settings are
     deleted; ``users`` row is anonymized in place (never deleted).
   - Conversations/threads, workspaces, attachments/uploads/transcriptions,
     channel delivery / inbound-event / automation-run ledgers, checkpoints,
     ``store``, computers, and ``workspace_file_blobs`` are all preserved
     untouched.
   - ``purge_prepare`` finishes missing ``coverage_unbound`` and
     ``runtime_stopped`` before advancing to ``purge_db``.
3. Continuous UUID rejection after purge:
   - Purged old UUID is rejected by auth gates (including stale JWT minted
     before purge), while a new UUID with the same email passes email/sync/
     bootstrap checks and can join the roster normally.
4. External Supabase 503 failure records retry backoff and converges to
   ``purged/done``; ``local`` mode skips ``delete_supabase_user``.
5. Mid-step crash resume from ``purge_auth`` & fenced rollback on ``purge_db``
   when lease/``attempt_gen`` is lost.
"""

from __future__ import annotations

import copy
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import create_autospec

import jwt
import pytest
from fastapi import HTTPException
from psycopg import AsyncConnection, AsyncCursor

from src.config import settings as app_settings
from src.dalton import auth as dalton_auth
from src.dalton import invites as invites_mod
from src.dalton.auth import supabase_admin as supabase_admin_mod
from src.dalton.auth.supabase_admin import SupabaseAdminError, SupabaseAdminResult
from src.dalton.database import member_purge_sql as purge_sql
from src.dalton.database import member_removals as member_removals_db
from src.dalton.database import members as members_db
from src.dalton.services import member_purge as purge_mod
from src.dalton.services import member_removal_state as removal_state
from src.dalton.services import member_removal_worker as worker_mod
from src.dalton.services.member_purge import claim_next_member_purge, run_member_purge_row
from src.server.auth import jwt_bearer
from src.server.auth.jwt_bearer import AuthInfo
from src.server.database.pool import get_db_connection as _REAL_GET_DB_CONNECTION

pytestmark = pytest.mark.real_member_removal_ledger

ADMIN_ID = "11111111-aaaa-4111-8111-111111111111"
TARGET_ID = "22222222-bbbb-4222-8222-222222222222"
NEW_UUID_SAME_EMAIL = "33333333-cccc-4333-8333-333333333333"
SHARED_EMAIL = "target@example.com"
TEST_JWT_SECRET = "test-member-purge-jwt-secret-at-least-32-bytes!!"


def _make_jwt(sub: str, email: str) -> str:
    return jwt.encode(
        {"sub": sub, "aud": "authenticated", "email": email, "is_anonymous": False},
        TEST_JWT_SECRET,
        algorithm="HS256",
    )


class FakePurgeDB:
    """In-memory PostgreSQL fake modeling ledger fencing + identity/config vs content tables."""

    def __init__(self) -> None:
        self.now: datetime = datetime(2026, 12, 7, 12, 0, 0, tzinfo=timezone.utc)
        self.removals: dict[str, dict[str, Any]] = {}
        self.users: dict[str, dict[str, Any]] = {}

        # Personal identity/config tables (must be deleted)
        self.personal_tables: dict[str, list[dict[str, Any]]] = {
            "dalton_channel_weixin_context_tokens": [],
            "dalton_channel_weixin_account_tokens": [],
            **{t: [] for t, _ in purge_sql._PERSONAL_IDENTITY_AND_CONFIG_TABLES_IN_ORDER},
        }
        # Content & ledger tables (must NEVER be deleted or modified)
        self.preserved_tables: dict[str, list[dict[str, Any]]] = {
            "workspaces": [],
            "conversation_threads": [],
            "dalton_chat_file_uploads": [],
            "chat_attachments": [],
            "dalton_transcription_jobs": [],
            "dalton_channel_deliveries": [],
            "dalton_channel_inbound_events": [],
            "dalton_channel_automation_runs": [],
            "dalton_channel_weixin_accounts": [],
            "relayed_sources": [],
            "home_handbacks": [],
            "dalton_budget_reservations": [],
            "computers": [],
            "workspace_file_blobs": [],
            "checkpoints": [],
            "store": [],
            "dalton_members": [],
        }

        self.executed_sqls: list[str] = []
        self.fail_next_advance_on_step: str | None = None
        self.fail_next_done: bool = False

    def add_user(self, uid: str, email: str, name: str = "Target User") -> None:
        self.users[uid] = {
            "user_id": uid,
            "email": email,
            "name": name,
            "avatar_url": "https://cdn.example.com/a.png",
            "timezone": "UTC",
            "locale": "en-US",
            "last_login_at": self.now,
            "computer_choice": "cloud",
            "onboarding_completed": True,
            "byok_enabled": True,
            "personalization_completed": True,
            "auth_provider": "supabase",
        }

    def add_removal(
        self,
        *,
        target_user_id: str = TARGET_ID,
        actor_user_id: str = ADMIN_ID,
        mode: str = "trash_30d",
        phase: str = "trashed",
        step: str = "done",
        email_snapshot: str = SHARED_EMAIL,
        purge_after: datetime | None = None,
        runtime_stopped: bool = True,
        supabase_synced: bool = True,
        coverage_unbound: bool = True,
        coverage_restored: bool = True,
        attempt_gen: int = 1,
        lease_owner: str | None = None,
        lease_expires_at: datetime | None = None,
        attempt_count: int = 0,
        next_retry_at: datetime | None = None,
        summary_json: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        rid = str(uuid.uuid4())
        row = {
            "removal_id": rid,
            "target_user_id": target_user_id,
            "actor_user_id": actor_user_id,
            "mode": mode,
            "phase": phase,
            "step": step,
            "previous_tier": "internal",
            "email_snapshot": email_snapshot.strip().lower(),
            "name_snapshot": "Target User",
            "removed_at": self.now - timedelta(days=30),
            "purge_after": purge_after,
            "settled_at": None,
            "restored_by_user_id": None,
            "restored_at": None,
            "runtime_stopped": runtime_stopped,
            "supabase_synced": supabase_synced,
            "coverage_unbound": coverage_unbound,
            "coverage_restored": coverage_restored,
            "attempt_gen": attempt_gen,
            "lease_owner": lease_owner,
            "lease_expires_at": lease_expires_at,
            "attempt_count": attempt_count,
            "next_retry_at": next_retry_at or self.now,
            "last_error": None,
            "automation_snapshot": [],
            "summary_json": dict(summary_json or {}),
            "updated_at": self.now,
        }
        self.removals[rid] = row
        return row

    def _snapshot(self) -> dict[str, Any]:
        return copy.deepcopy(
            {
                "removals": self.removals,
                "users": self.users,
                "personal_tables": self.personal_tables,
                "preserved_tables": self.preserved_tables,
            }
        )

    def _restore(self, snap: dict[str, Any]) -> None:
        self.removals = snap["removals"]
        self.users = snap["users"]
        self.personal_tables = snap["personal_tables"]
        self.preserved_tables = snap["preserved_tables"]

    def make_get_db_connection(self) -> Any:
        db = self

        @asynccontextmanager
        async def _get_db_connection(conn: Any = None):
            if conn is not None:
                yield conn
                return

            async def _execute(cur: Any, query: Any, params: Any = None, **_: Any) -> Any:
                sql = " ".join(str(query).split())
                db.executed_sqls.append(sql)
                cur._rows = []
                cur.rowcount = 0

                if sql.startswith("SET LOCAL") or "pg_advisory_xact_lock" in sql:
                    return cur

                # --- claim expired trashed ---
                if "SET phase = 'purging'" in sql and "step = 'purge_prepare'" in sql:
                    cands = [
                        r
                        for r in db.removals.values()
                        if r["phase"] == "trashed"
                        and r["mode"] == "trash_30d"
                        and r["purge_after"] is not None
                        and r["purge_after"] <= db.now
                    ]
                    cands.sort(key=lambda r: (r["purge_after"], r["removal_id"]))
                    if cands:
                        r = cands[0]
                        r["phase"] = "purging"
                        r["step"] = "purge_prepare"
                        r["attempt_gen"] += 1
                        r["lease_owner"] = params["worker_id"]
                        r["lease_expires_at"] = db.now + timedelta(
                            seconds=int(params["lease_seconds"])
                        )
                        r["attempt_count"] = 0
                        r["last_error"] = None
                        r["next_retry_at"] = db.now
                        r["updated_at"] = db.now
                        cur._rows = [copy.deepcopy(r)]
                        cur.rowcount = 1
                    return cur

                # --- claim due purging ---
                if "WHERE phase = 'purging'" in sql and "SET attempt_gen = attempt_gen + 1" in sql:
                    cands = [
                        r
                        for r in db.removals.values()
                        if r["phase"] == "purging"
                        and r["mode"] == "trash_30d"
                        and r["next_retry_at"] <= db.now
                        and (r["lease_expires_at"] is None or r["lease_expires_at"] <= db.now)
                    ]
                    cands.sort(key=lambda r: (r["next_retry_at"], r["removal_id"]))
                    if cands:
                        r = cands[0]
                        r["attempt_gen"] += 1
                        r["lease_owner"] = params["worker_id"]
                        r["lease_expires_at"] = db.now + timedelta(
                            seconds=int(params["lease_seconds"])
                        )
                        r["updated_at"] = db.now
                        cur._rows = [copy.deepcopy(r)]
                        cur.rowcount = 1
                    return cur

                # --- advance_member_purge_step ---
                if "UPDATE dalton_member_removals SET step = %(next_step)s" in sql:
                    r = db.removals.get(params["removal_id"])
                    if (
                        db.fail_next_advance_on_step == params["expected_step"]
                        or r is None
                        or r["attempt_gen"] != params["expected_attempt_gen"]
                        or r["phase"] != "purging"
                        or r["step"] != params["expected_step"]
                        or r["lease_expires_at"] is None
                        or r["lease_expires_at"] <= db.now
                    ):
                        if db.fail_next_advance_on_step == params["expected_step"]:
                            db.fail_next_advance_on_step = None
                        return cur
                    r["step"] = params["next_step"]
                    if params["runtime_stopped"] is not None:
                        r["runtime_stopped"] = bool(params["runtime_stopped"])
                    if params["coverage_unbound"] is not None:
                        r["coverage_unbound"] = bool(params["coverage_unbound"])
                    if params["summary_patch"] is not None:
                        patch_obj = getattr(params["summary_patch"], "obj", params["summary_patch"])
                        r["summary_json"] = {**(r["summary_json"] or {}), **dict(patch_obj)}
                    r["lease_expires_at"] = db.now + timedelta(
                        seconds=int(params["lease_seconds"])
                    )
                    r["attempt_count"] = 0
                    r["last_error"] = None
                    r["updated_at"] = db.now
                    cur._rows = [copy.deepcopy(r)]
                    cur.rowcount = 1
                    return cur

                # --- commit_member_purge_done ---
                if "SET phase = 'purged', step = 'done'" in sql:
                    r = db.removals.get(params["removal_id"])
                    if (
                        db.fail_next_done
                        or r is None
                        or r["attempt_gen"] != params["expected_attempt_gen"]
                        or r["phase"] != "purging"
                        or r["step"] != "purge_auth"
                        or r["lease_expires_at"] is None
                        or r["lease_expires_at"] <= db.now
                    ):
                        db.fail_next_done = False
                        return cur
                    r["phase"] = "purged"
                    r["step"] = "done"
                    r["supabase_synced"] = True
                    r["settled_at"] = db.now
                    r["lease_owner"] = None
                    r["lease_expires_at"] = None
                    r["attempt_count"] = 0
                    r["last_error"] = None
                    r["updated_at"] = db.now
                    cur._rows = [copy.deepcopy(r)]
                    cur.rowcount = 1
                    return cur

                # --- renew lease ---
                if "SET lease_expires_at = clock_timestamp() + make_interval" in sql:
                    r = db.removals.get(params["removal_id"])
                    if (
                        r is not None
                        and r["attempt_gen"] == params["expected_attempt_gen"]
                        and r["phase"] == params["expected_phase"]
                        and r["step"] == params["expected_step"]
                        and r["lease_expires_at"] is not None
                        and r["lease_expires_at"] > db.now
                    ):
                        r["lease_expires_at"] = db.now + timedelta(
                            seconds=int(params["lease_seconds"])
                        )
                        cur._rows = [{"removal_id": r["removal_id"]}]
                        cur.rowcount = 1
                    return cur

                # --- record_member_removal_failure ---
                if "SET attempt_count =" in sql and "lease_owner = NULL" in sql:
                    r = db.removals.get(params["removal_id"])
                    if (
                        r is not None
                        and r["attempt_gen"] == params["expected_attempt_gen"]
                        and r["phase"] == params["expected_phase"]
                        and r["step"] == params["expected_step"]
                    ):
                        if params.get("increment_attempt", True):
                            r["attempt_count"] += 1
                        r["last_error"] = params["error_message"]
                        r["lease_owner"] = None
                        r["lease_expires_at"] = None
                        r["next_retry_at"] = db.now + timedelta(
                            seconds=int(params["backoff_seconds"])
                        )
                        r["updated_at"] = db.now
                        cur._rows = [copy.deepcopy(r)]
                        cur.rowcount = 1
                    return cur

                # --- purge_auth fresh read ---
                if "AS lease_live FROM dalton_member_removals WHERE removal_id" in sql:
                    r = db.removals.get(str(params[0]))
                    if r is not None:
                        cur._rows = [
                            {
                                "phase": r["phase"],
                                "step": r["step"],
                                "attempt_gen": r["attempt_gen"],
                                "lease_live": bool(
                                    r["lease_expires_at"] is not None
                                    and r["lease_expires_at"] > db.now
                                ),
                            }
                        ]
                    return cur

                # --- get_active_removal_phase / by_email / list_active_removal_identities ---
                if "FROM dalton_member_removals" in sql and sql.startswith("SELECT"):
                    allowed = (
                        member_removals_db.UUID_BLOCKING_PHASE_SET
                        if "'purged'" in sql
                        else member_removals_db.ACTIVE_BLOCKING_PHASE_SET
                    )
                    if "WHERE email_snapshot" in sql:
                        em = str(params[0]).strip().lower()
                        for r in db.removals.values():
                            if r["email_snapshot"] == em and r["phase"] in allowed:
                                cur._rows = [copy.deepcopy(r)]
                                break
                    elif "WHERE target_user_id" in sql:
                        uid = str(params[0])
                        for r in db.removals.values():
                            if r["target_user_id"] == uid and r["phase"] in allowed:
                                cur._rows = [copy.deepcopy(r)]
                                break
                    else:
                        cur._rows = [
                            copy.deepcopy(r)
                            for r in db.removals.values()
                            if r["phase"] in allowed
                        ]
                    return cur

                # --- transition_member_removal_to_restored (boundary test) ---
                if "SET phase = 'restored'" in sql:
                    uid = params["target_user_id"]
                    for r in db.removals.values():
                        if r["target_user_id"] == uid and (
                            r["phase"] == "sealed"
                            or (
                                r["phase"] == "trashed"
                                and r["purge_after"] is not None
                                and r["purge_after"] > db.now
                            )
                        ):
                            r["phase"] = "restored"
                            r["step"] = "done"
                            r["attempt_gen"] += 1
                            cur._rows = [copy.deepcopy(r)]
                            cur.rowcount = 1
                            break
                    return cur

                # --- Weixin child token deletes ---
                if sql.startswith("DELETE FROM dalton_channel_weixin_context_tokens"):
                    uid = str(params[0])
                    p_ids = {
                        row["platform_user_id"]
                        for row in db.personal_tables["dalton_channel_identities"]
                        if row.get("user_id") == uid and row.get("platform") == "weixin"
                    } | {
                        row["ilink_user_id"]
                        for row in db.preserved_tables["dalton_channel_weixin_accounts"]
                        if row.get("user_id") == uid and row.get("ilink_user_id")
                    }
                    before = len(db.personal_tables["dalton_channel_weixin_context_tokens"])
                    db.personal_tables["dalton_channel_weixin_context_tokens"] = [
                        row
                        for row in db.personal_tables["dalton_channel_weixin_context_tokens"]
                        if row.get("platform_user_id") not in p_ids
                    ]
                    cur.rowcount = before - len(
                        db.personal_tables["dalton_channel_weixin_context_tokens"]
                    )
                    return cur

                if sql.startswith("DELETE FROM dalton_channel_weixin_account_tokens"):
                    uid = str(params[0])
                    acct_ids = {
                        row["account_id"]
                        for row in db.preserved_tables["dalton_channel_weixin_accounts"]
                        if row.get("user_id") == uid
                    }
                    before = len(db.personal_tables["dalton_channel_weixin_account_tokens"])
                    db.personal_tables["dalton_channel_weixin_account_tokens"] = [
                        row
                        for row in db.personal_tables["dalton_channel_weixin_account_tokens"]
                        if row.get("account_id") not in acct_ids
                    ]
                    cur.rowcount = before - len(
                        db.personal_tables["dalton_channel_weixin_account_tokens"]
                    )
                    return cur

                # --- Personal identity & config table deletes ---
                for tbl, col in purge_sql._PERSONAL_IDENTITY_AND_CONFIG_TABLES_IN_ORDER:
                    if sql == f"DELETE FROM {tbl} WHERE {col} = %s":
                        uid = str(params[0])
                        before = len(db.personal_tables[tbl])
                        db.personal_tables[tbl] = [
                            row for row in db.personal_tables[tbl] if row.get(col) != uid
                        ]
                        cur.rowcount = before - len(db.personal_tables[tbl])
                        return cur

                # --- users anonymization ---
                if sql.startswith("UPDATE users SET email = NULL"):
                    uid = str(params[0])
                    u = db.users.get(uid)
                    if u is not None:
                        u["email"] = None
                        u["name"] = None
                        u["avatar_url"] = None
                        u["timezone"] = None
                        u["locale"] = None
                        u["last_login_at"] = None
                        u["computer_choice"] = None
                        u["onboarding_completed"] = False
                        u["byok_enabled"] = False
                        u["personalization_completed"] = False
                        u["auth_provider"] = "purged"
                        cur.rowcount = 1
                    return cur

                raise AssertionError(f"Unexpected SQL in FakePurgeDB: {sql}")

            @asynccontextmanager
            async def _cursor_cm(*_args: Any, **_kwargs: Any):
                cur = create_autospec(AsyncCursor, instance=True)
                cur._rows = []
                cur.rowcount = 0

                async def _exec(q: Any, params: Any = None, **kw: Any) -> Any:
                    return await _execute(cur, q, params, **kw)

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

            async def _conn_exec(q: Any, params: Any = None, **kw: Any) -> Any:
                async with _cursor_cm() as c:
                    return await _execute(c, q, params, **kw)

            fake_conn.execute.side_effect = _conn_exec
            yield fake_conn

        return create_autospec(_REAL_GET_DB_CONNECTION, side_effect=_get_db_connection)


@pytest.fixture(autouse=True)
def _reset_caches() -> Any:
    removal_state.reset_member_removal_cache_for_test()
    invites_mod.reset_team_members_cache_for_test()
    yield
    removal_state.reset_member_removal_cache_for_test()
    invites_mod.reset_team_members_cache_for_test()


@pytest.fixture
def purge_unpaused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Lift the Step 4b0 pause so claim-driven cases keep holding once 4b lifts it."""
    monkeypatch.setattr(purge_mod, "_PURGE_PAUSED_UNTIL_CONTENT_DELETION", False)


def _wire_db(monkeypatch: pytest.MonkeyPatch, db: FakePurgeDB) -> None:
    fake_get_conn = db.make_get_db_connection()
    monkeypatch.setattr(purge_sql, "get_db_connection", fake_get_conn)
    monkeypatch.setattr(purge_mod, "get_db_connection", fake_get_conn)
    monkeypatch.setattr(member_removals_db, "get_db_connection", fake_get_conn)


# ---------------------------------------------------------------------------
# 1. Boundary-time mutual exclusion
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_boundary_mutual_exclusion_between_restore_and_expiry_claim(
    monkeypatch: pytest.MonkeyPatch,
    purge_unpaused: None,
) -> None:
    db = FakePurgeDB()
    _wire_db(monkeypatch, db)

    expired = db.add_removal(
        target_user_id=TARGET_ID,
        purge_after=db.now,  # exact boundary -> expired
        attempt_gen=2,
        lease_owner="stale-worker",
        lease_expires_at=db.now + timedelta(seconds=60),
    )
    unexpired = db.add_removal(
        target_user_id="44444444-dddd-4444-8444-444444444444",
        email_snapshot="unexp@example.com",
        purge_after=db.now + timedelta(seconds=1),
    )

    # Restore at exact expiry boundary returns None; expiry claim takes over atomically.
    async with member_removals_db.get_db_connection() as conn:
        restored_exp = await member_removals_db.transition_member_removal_to_restored(
            target_user_id=TARGET_ID,
            actor_user_id=ADMIN_ID,
            supabase_synced=True,
            conn=conn,
        )
    assert restored_exp is None

    claimed = await claim_next_member_purge(worker_id="w-purge-1", lease_seconds=120)
    assert claimed is not None
    assert claimed["removal_id"] == expired["removal_id"]
    assert claimed["phase"] == "purging"
    assert claimed["step"] == "purge_prepare"
    assert claimed["attempt_gen"] == 3
    assert claimed["lease_owner"] == "w-purge-1"

    # Unexpired row is NOT claimed by purge and CAN be restored.
    assert await claim_next_member_purge(worker_id="w-purge-2") is None
    async with member_removals_db.get_db_connection() as conn:
        restored_unexp = await member_removals_db.transition_member_removal_to_restored(
            target_user_id=unexpired["target_user_id"],
            actor_user_id=ADMIN_ID,
            supabase_synced=True,
            conn=conn,
        )
    assert restored_unexp is not None
    assert restored_unexp["phase"] == "restored"


# ---------------------------------------------------------------------------
# 2. Full 3-step purge: personal config deleted, content preserved, users anonymized
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_full_three_step_purge_cleans_identity_and_preserves_all_content(
    monkeypatch: pytest.MonkeyPatch,
    purge_unpaused: None,
) -> None:
    db = FakePurgeDB()
    _wire_db(monkeypatch, db)
    db.add_user(TARGET_ID, SHARED_EMAIL, name="Alice Target")

    # Seed personal credentials, integrations, channel identities/bindings, settings (MUST be deleted)
    db.personal_tables["dalton_local_credentials"].append({"user_id": TARGET_ID})
    db.personal_tables["dalton_local_sessions"].append({"user_id": TARGET_ID})
    db.personal_tables["dalton_local_refresh_tokens"].append({"user_id": TARGET_ID})
    db.personal_tables["dalton_user_roles"].append({"user_id": TARGET_ID, "tier": "internal"})
    db.personal_tables["dalton_mcp_oauth_grants"].append({"user_id": TARGET_ID, "id": "g1"})
    db.personal_tables["dalton_mcp_oauth_refresh_tokens"].append({"user_id": TARGET_ID})
    db.personal_tables["dalton_mcp_pats"].append({"user_id": TARGET_ID, "id": "pat1"})
    db.personal_tables["dalton_user_integrations"].append({"user_id": TARGET_ID})
    db.personal_tables["dalton_user_integration_oauth_states"].append({"user_id": TARGET_ID})
    db.personal_tables["user_api_keys"].append({"user_id": TARGET_ID})
    db.personal_tables["user_oauth_tokens"].append({"user_id": TARGET_ID})
    db.personal_tables["user_vault_secrets"].append({"user_id": TARGET_ID})
    db.personal_tables["user_preferences"].append({"user_id": TARGET_ID})
    db.personal_tables["dalton_user_settings"].append({"user_id": TARGET_ID})
    db.personal_tables["dalton_channel_identities"].append(
        {"user_id": TARGET_ID, "platform": "weixin", "platform_user_id": "wx-u1"}
    )
    db.personal_tables["dalton_channel_weixin_context_tokens"].append(
        {"platform_user_id": "wx-u1", "token": "ctx-1"}
    )
    db.personal_tables["dalton_channel_weixin_account_tokens"].append(
        {"account_id": "acc-1", "token": "acc-tok-1"}
    )
    db.personal_tables["dalton_channel_bind_codes"].append({"user_id": TARGET_ID})

    # Seed content, ledgers & weixin account row (MUST ALL BE PRESERVED UNTOUCHED)
    db.preserved_tables["dalton_channel_weixin_accounts"].append(
        {"user_id": TARGET_ID, "account_id": "acc-1", "ilink_user_id": "ilink-u1"}
    )
    db.preserved_tables["relayed_sources"].append({"id": 1, "user_id": TARGET_ID})
    db.preserved_tables["home_handbacks"].append({"handback_id": "hb-1", "user_id": TARGET_ID})
    db.preserved_tables["dalton_budget_reservations"].append(
        {"reservation_id": "res-1", "user_id": TARGET_ID}
    )
    db.preserved_tables["workspaces"].append({"workspace_id": "ws-1", "user_id": TARGET_ID})
    db.preserved_tables["conversation_threads"].append({"thread_id": "t-1", "user_id": TARGET_ID})
    db.preserved_tables["dalton_chat_file_uploads"].append({"upload_id": "u-1", "user_id": TARGET_ID})
    db.preserved_tables["chat_attachments"].append({"attachment_id": "a-1", "user_id": TARGET_ID})
    db.preserved_tables["dalton_transcription_jobs"].append({"job_id": "j-1", "user_id": TARGET_ID})
    db.preserved_tables["dalton_channel_deliveries"].append(
        {"delivery_key": "d-1", "user_id": TARGET_ID, "weixin_account_id": "acc-1"}
    )
    db.preserved_tables["dalton_channel_inbound_events"].append(
        {"message_id": "m-1", "dalton_user_id": TARGET_ID, "weixin_account_id": "acc-1"}
    )
    db.preserved_tables["dalton_channel_automation_runs"].append({"run_id": "ar-1", "user_id": TARGET_ID})
    db.preserved_tables["computers"].append({"computer_id": "c-1", "user_id": TARGET_ID})
    db.preserved_tables["workspace_file_blobs"].append({"sha256": "abc", "user_id": TARGET_ID, "condemned_at": None})
    db.preserved_tables["checkpoints"].append({"thread_id": "t-1"})
    db.preserved_tables["store"].append({"prefix": f"u:{TARGET_ID}"})
    db.preserved_tables["dalton_members"].append({"email": SHARED_EMAIL})

    row = db.add_removal(
        target_user_id=TARGET_ID,
        purge_after=db.now - timedelta(minutes=1),
        runtime_stopped=False,
        coverage_unbound=False,
    )

    del_sb_mock = create_autospec(
        supabase_admin_mod.delete_supabase_user,
        return_value=SupabaseAdminResult(
            action="delete", status="applied", user_id=TARGET_ID, status_code=204
        ),
    )
    inv_mock = create_autospec(purge_mod.invalidate_member_removal_cache)
    pub_mock = create_autospec(purge_mod.publish_member_removal_changed)

    monkeypatch.setattr(
        purge_mod,
        "is_supabase_admin_mode",
        create_autospec(purge_mod.is_supabase_admin_mode, return_value=True),
    )
    monkeypatch.setattr(purge_mod, "delete_supabase_user", del_sb_mock)
    monkeypatch.setattr(purge_mod, "invalidate_member_removal_cache", inv_mock)
    monkeypatch.setattr(purge_mod, "publish_member_removal_changed", pub_mock)

    claimed = await claim_next_member_purge(worker_id="w-1")
    assert claimed is not None and claimed["step"] == "purge_prepare"

    outcome = await run_member_purge_row(claimed)
    assert outcome == "processed"

    final_row = db.removals[row["removal_id"]]
    assert final_row["phase"] == "purged"
    assert final_row["step"] == "done"
    assert final_row["supabase_synced"] is True
    # Identity-only purge does not trigger coverage unbind or runtime stop in purge_prepare.
    assert final_row["coverage_unbound"] is False
    assert final_row["runtime_stopped"] is False
    del_sb_mock.assert_awaited_once_with(TARGET_ID)
    inv_mock.assert_called_once_with(TARGET_ID)
    pub_mock.assert_awaited_once_with(TARGET_ID)

    # All personal credentials / integrations / channel identities & weixin tokens / settings deleted.
    for tbl_name, rows in db.personal_tables.items():
        if tbl_name == "dalton_channel_weixin_context_tokens":
            # Legacy global table keyed by WeChat identity (may belong to someone else now): kept.
            assert rows != []
            continue
        assert rows == [], f"expected {tbl_name} to be emptied for purged user"

    # users row exists and is anonymized in place.
    u = db.users[TARGET_ID]
    assert u["email"] is None
    assert u["name"] is None
    assert u["avatar_url"] is None
    assert u["auth_provider"] == "purged"
    assert u["onboarding_completed"] is False
    assert u["byok_enabled"] is False

    # NO SQL ever deleted content, workspace, attachment, ledger, checkpoint, store, computer,
    # blob, weixin account, relayed_sources, home_handbacks, or dalton_budget_reservations rows.
    forbidden_fragments = (
        "DELETE FROM users",
        "DELETE FROM dalton_channel_weixin_accounts",
        "DELETE FROM relayed_sources",
        "DELETE FROM home_handbacks",
        "DELETE FROM dalton_budget_reservations",
        "workspaces",
        "conversation_threads",
        "dalton_chat_file_uploads",
        "chat_attachments",
        "dalton_transcription_jobs",
        "dalton_channel_deliveries",
        "dalton_channel_inbound_events",
        "dalton_channel_automation_runs",
        "computers",
        "workspace_file_blobs",
        "checkpoints",
        "FROM store",
        "dalton_members",
    )
    for sql in db.executed_sqls:
        for forbidden in forbidden_fragments:
            assert forbidden not in sql, f"forbidden SQL executed: {sql}"

    for tbl_name, rows in db.preserved_tables.items():
        assert len(rows) == 1, f"expected {tbl_name} row to be preserved untouched"
    assert db.preserved_tables["dalton_channel_deliveries"][0]["weixin_account_id"] == "acc-1"
    assert db.preserved_tables["dalton_channel_inbound_events"][0]["weixin_account_id"] == "acc-1"


# ---------------------------------------------------------------------------
# 3. Post-purge auth gate: old UUID (incl. stale JWT) rejected; new UUID same email allowed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_purged_old_uuid_rejected_by_auth_gate_while_new_uuid_same_email_allowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")

    db = FakePurgeDB()
    _wire_db(monkeypatch, db)
    db.add_user(TARGET_ID, SHARED_EMAIL)
    db.add_removal(
        target_user_id=TARGET_ID,
        email_snapshot=SHARED_EMAIL,
        phase="purged",
        step="done",
        purge_after=db.now - timedelta(days=1),
    )

    # 1. Old UUID is continuously rejected (even if Phase 1 ban failed and a stale JWT exists).
    assert await member_removals_db.get_active_removal_phase(TARGET_ID) == "purged"
    assert await removal_state.is_user_access_revoked(TARGET_ID) is True
    with pytest.raises(HTTPException) as exc_revoked:
        await removal_state.require_member_access_not_revoked(TARGET_ID)
    assert exc_revoked.value.status_code == 403

    orig_decode = jwt_bearer._decode_token
    monkeypatch.setattr(
        dalton_auth,
        "_ensure_dalton_auth_ready",
        create_autospec(dalton_auth._ensure_dalton_auth_ready, return_value=None),
    )
    monkeypatch.setattr(
        jwt_bearer,
        "_decode_token",
        create_autospec(orig_decode, return_value=AuthInfo(user_id=TARGET_ID)),
    )
    monkeypatch.setattr(
        members_db,
        "list_local_role_member_emails",
        create_autospec(members_db.list_local_role_member_emails, return_value={SHARED_EMAIL}),
    )
    monkeypatch.setattr(
        members_db,
        "list_roster_pending_emails",
        create_autospec(members_db.list_roster_pending_emails, return_value=set()),
    )
    monkeypatch.setattr(
        members_db,
        "list_member_emails",
        create_autospec(members_db.list_member_emails, return_value={SHARED_EMAIL}),
    )
    monkeypatch.setattr(
        members_db,
        "has_pending_role_by_uuid",
        create_autospec(members_db.has_pending_role_by_uuid, return_value=False),
    )
    stale_jwt = _make_jwt(TARGET_ID, SHARED_EMAIL)
    with pytest.raises(HTTPException) as exc_jwt:
        await dalton_auth.verify_dalton_token(stale_jwt)
    assert exc_jwt.value.status_code == 403

    # 2. New UUID with the same email is NOT blocked by email check, sync gate, or bootstrap sync.
    assert await member_removals_db.get_active_removal_phase_by_email(SHARED_EMAIL) is None
    blocked_uids, blocked_emails = await member_removals_db.list_active_removal_identities()
    assert TARGET_ID in blocked_uids
    assert NEW_UUID_SAME_EMAIL not in blocked_uids
    assert SHARED_EMAIL not in blocked_emails

    await removal_state.require_member_sync_not_revoked(
        user_id=NEW_UUID_SAME_EMAIL,
        email=SHARED_EMAIL,
    )

    monkeypatch.setattr(
        jwt_bearer,
        "_decode_token",
        create_autospec(
            orig_decode,
            return_value=AuthInfo(user_id=NEW_UUID_SAME_EMAIL),
        ),
    )
    fresh_jwt = _make_jwt(NEW_UUID_SAME_EMAIL, SHARED_EMAIL)
    verified = await dalton_auth.verify_dalton_token(fresh_jwt)
    assert verified.user_id == NEW_UUID_SAME_EMAIL


# ---------------------------------------------------------------------------
# 4. Supabase 503 retry, local mode skip, crash resume & fenced rollback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_supabase_503_retries_and_converges_and_local_mode_skips_delete(
    monkeypatch: pytest.MonkeyPatch,
    purge_unpaused: None,
) -> None:
    db = FakePurgeDB()
    _wire_db(monkeypatch, db)
    db.add_user(TARGET_ID, SHARED_EMAIL)
    row = db.add_removal(
        target_user_id=TARGET_ID,
        phase="purging",
        step="purge_auth",
        lease_owner=None,
        lease_expires_at=None,
    )

    calls = 0

    async def _flaky_delete(uid: str) -> SupabaseAdminResult:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise SupabaseAdminError("upstream 503", status_code=503)
        return SupabaseAdminResult(action="delete", status="applied", user_id=uid, status_code=204)

    monkeypatch.setattr(
        purge_mod,
        "is_supabase_admin_mode",
        create_autospec(purge_mod.is_supabase_admin_mode, return_value=True),
    )
    monkeypatch.setattr(
        purge_mod,
        "delete_supabase_user",
        create_autospec(supabase_admin_mod.delete_supabase_user, side_effect=_flaky_delete),
    )
    monkeypatch.setattr(
        purge_mod,
        "invalidate_member_removal_cache",
        create_autospec(purge_mod.invalidate_member_removal_cache),
    )
    monkeypatch.setattr(
        purge_mod,
        "publish_member_removal_changed",
        create_autospec(purge_mod.publish_member_removal_changed),
    )

    c1 = await claim_next_member_purge(worker_id="w-1")
    assert c1 is not None and c1["step"] == "purge_auth"
    assert await run_member_purge_row(c1) == "failed"

    after_fail = db.removals[row["removal_id"]]
    assert after_fail["phase"] == "purging"
    assert after_fail["step"] == "purge_auth"
    assert after_fail["attempt_count"] == 1
    assert "503" in str(after_fail["last_error"])
    assert after_fail["next_retry_at"] > db.now

    # Advance clock past backoff and retry -> converges to purged/done.
    db.now = after_fail["next_retry_at"] + timedelta(seconds=1)
    c2 = await claim_next_member_purge(worker_id="w-2")
    assert c2 is not None and c2["attempt_gen"] == c1["attempt_gen"] + 1
    assert await run_member_purge_row(c2) == "processed"
    assert db.removals[row["removal_id"]]["phase"] == "purged"
    assert db.removals[row["removal_id"]]["step"] == "done"

    # Local mode skips delete_supabase_user completely.
    local_uid = "66666666-ffff-4666-8666-666666666666"
    db.add_user(local_uid, "local@example.com")
    local_row = db.add_removal(
        target_user_id=local_uid,
        email_snapshot="local@example.com",
        purge_after=db.now - timedelta(seconds=5),
    )
    monkeypatch.setattr(
        purge_mod,
        "is_supabase_admin_mode",
        create_autospec(supabase_admin_mod.is_supabase_admin_mode, return_value=False),
    )
    never_called = create_autospec(supabase_admin_mod.delete_supabase_user)
    monkeypatch.setattr(purge_mod, "delete_supabase_user", never_called)

    c_local = await claim_next_member_purge(worker_id="w-local")
    assert c_local is not None
    assert await run_member_purge_row(c_local) == "processed"
    never_called.assert_not_awaited()
    assert db.removals[local_row["removal_id"]]["phase"] == "purged"
    assert db.removals[local_row["removal_id"]]["step"] == "done"


@pytest.mark.asyncio
async def test_fenced_rollback_on_purge_db_preserves_state_when_lease_lost(
    monkeypatch: pytest.MonkeyPatch,
    purge_unpaused: None,
) -> None:
    db = FakePurgeDB()
    _wire_db(monkeypatch, db)
    db.add_user(TARGET_ID, SHARED_EMAIL, name="Still Named")
    db.personal_tables["dalton_local_credentials"].append({"user_id": TARGET_ID})
    row = db.add_removal(
        target_user_id=TARGET_ID,
        phase="purging",
        step="purge_db",
        lease_owner=None,
        lease_expires_at=None,
    )
    db.fail_next_advance_on_step = "purge_db"

    claimed = await claim_next_member_purge(worker_id="w-fenced")
    assert claimed is not None and claimed["step"] == "purge_db"

    outcome = await run_member_purge_row(claimed)
    assert outcome == "lease_lost"
    # Transaction rolled back completely: credentials & users row untouched.
    assert len(db.personal_tables["dalton_local_credentials"]) == 1
    assert db.users[TARGET_ID]["email"] == SHARED_EMAIL
    assert db.users[TARGET_ID]["name"] == "Still Named"
    assert db.removals[row["removal_id"]]["step"] == "purge_db"


@pytest.mark.asyncio
async def test_worker_poll_claims_and_runs_expired_trash_row(
    monkeypatch: pytest.MonkeyPatch,
    purge_unpaused: None,
) -> None:
    """MemberRemovalWorker delegates expired trash_30d rows to claim_next_member_purge + run_member_purge_row."""
    db = FakePurgeDB()
    _wire_db(monkeypatch, db)
    db.add_user(TARGET_ID, SHARED_EMAIL)
    row = db.add_removal(
        target_user_id=TARGET_ID,
        purge_after=db.now - timedelta(seconds=10),
    )
    monkeypatch.setattr(
        member_removals_db,
        "claim_next_member_removal",
        create_autospec(member_removals_db.claim_next_member_removal, return_value=None),
    )
    monkeypatch.setattr(
        purge_mod,
        "is_supabase_admin_mode",
        create_autospec(supabase_admin_mod.is_supabase_admin_mode, return_value=False),
    )
    monkeypatch.setattr(
        purge_mod,
        "invalidate_member_removal_cache",
        create_autospec(purge_mod.invalidate_member_removal_cache),
    )
    monkeypatch.setattr(
        purge_mod,
        "publish_member_removal_changed",
        create_autospec(purge_mod.publish_member_removal_changed),
    )

    worker = worker_mod.MemberRemovalWorker(worker_id="w-worker-purge")
    outcome = await worker.process_one()
    assert outcome == "processed"
    assert db.removals[row["removal_id"]]["phase"] == "purged"
    assert db.removals[row["removal_id"]]["step"] == "done"
    assert db.users[TARGET_ID]["auth_provider"] == "purged"


# ---------------------------------------------------------------------------
# Step 4b0: expired purge paused as a whole
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_paused_purge_leaves_expired_trashed_and_purging_rows_untouched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert purge_mod._PURGE_PAUSED_UNTIL_CONTENT_DELETION is True
    db = FakePurgeDB()
    _wire_db(monkeypatch, db)
    db.add_user(TARGET_ID, SHARED_EMAIL)
    expired = db.add_removal(
        target_user_id=TARGET_ID,
        purge_after=db.now - timedelta(seconds=10),
    )
    purging = db.add_removal(
        target_user_id="44444444-dddd-4444-8444-444444444444",
        email_snapshot="purging@example.com",
        phase="purging",
        step="purge_db",
        purge_after=db.now - timedelta(days=1),
    )
    before = copy.deepcopy(db.removals)
    monkeypatch.setattr(
        member_removals_db,
        "claim_next_member_removal",
        create_autospec(member_removals_db.claim_next_member_removal, return_value=None),
    )

    assert await claim_next_member_purge(worker_id="w-paused") is None
    worker = worker_mod.MemberRemovalWorker(worker_id="w-paused-worker")
    assert await worker.process_one() is None

    assert db.removals == before
    assert db.removals[expired["removal_id"]]["phase"] == "trashed"
    assert db.removals[purging["removal_id"]]["step"] == "purge_db"
