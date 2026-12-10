"""Unit tests for Lane 245 Step 2d: 30-day expired member purge (identity & personal config).

All test doubles use ``unittest.mock.create_autospec`` and make no real DB or
network calls. Covers:

1. Boundary-time mutual exclusion between restore and expiry claim.
2. Full purge (``purge_prepare -> purge_sandboxes -> purge_checkpoints -> purge_db
   -> purge_storage -> purge_auth -> done``), here with an empty content plan:
   - Personal credentials, local sessions/refresh tokens/roles, personal
     integrations & OAuth states, secrets, OAuth tokens, MCP personal grants &
     PATs, personal channel identities & bindings, and personal settings are
     deleted; ``users`` row is anonymized in place (never deleted).
   - Conversations/threads, workspaces, attachments/uploads/transcriptions,
     channel delivery / inbound-event / automation-run ledgers, checkpoints,
     ``store``, computers, and ``workspace_file_blobs`` are all preserved
     untouched.
   - ``purge_prepare`` finishes missing ``coverage_unbound`` and
     ``runtime_stopped`` and freezes the content plan before advancing.
3. Continuous UUID rejection after purge:
   - Purged old UUID is rejected by auth gates (including stale JWT minted
     before purge), while a new UUID with the same email passes email/sync/
     bootstrap checks and can join the roster normally.
4. External Supabase 503 failure records retry backoff and converges to
   ``purged/done``; ``local`` mode skips ``delete_supabase_user``.
5. Mid-step crash resume from ``purge_auth`` & fenced rollback on ``purge_db``
   when lease/``attempt_gen`` is lost.
6. Content steps (Step 4b-1): ``purge_sandboxes`` tombstones Home (on a computer or
   none), drops the primary mark and removes the computer; a computer holding a
   published workspace is kept with its workspace memory; a retried step redoes the
   frozen plan; a worker that lost its lease is fenced before touching anything.
7. Content rows and objects (Step 4b-2): ``purge_db`` deletes the frozen plan's content
   rows; ``purge_storage`` deletes only unreferenced objects, then their rows, and a
   failed object delete backs off and retries the whole frozen candidate list.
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
from src.dalton.database import coverage_units as coverage_units_db
from src.dalton.database import member_content_sql as content_sql
from src.dalton.database import member_purge_sql as purge_sql
from src.dalton.database import member_removals as member_removals_db
from src.dalton.database import members as members_db
from src.dalton.services import member_content_purge as content_purge
from src.dalton.services import member_purge as purge_mod
from src.dalton.services import member_removal_state as removal_state
from src.dalton.services import member_removal_worker as worker_mod
from src.dalton.services.member_content_purge import Candidate, ContentPlan, LiveReferences
from src.dalton.services.member_purge import claim_next_member_purge, run_member_purge_row
from src.dalton.services.member_runtime_stop import RuntimeStopReport
from src.server.auth import jwt_bearer
from src.server.auth.jwt_bearer import AuthInfo
from src.server.contracts.computer_errors import ComputerRemovalRefused, Retirement
from src.server.database import computer as computer_db
from src.server.database import workspace as workspace_db
from src.server.database.pool import get_db_connection as _REAL_GET_DB_CONNECTION
from src.server.services.commands import control as commands_control
from src.server.services.workspace_manager import WorkspaceManager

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
        # Runs once right after the next successful lease renewal (a takeover landing there).
        self.after_renew: Any = None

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

                if (
                    sql.startswith("SET LOCAL")
                    or sql.startswith("SET TRANSACTION")
                    or "pg_advisory_xact_lock" in sql
                ):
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
                        if db.after_renew is not None:
                            hook, db.after_renew = db.after_renew, None
                            hook(r)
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

                # --- lock_live_member_purge (content write fence) ---
                if sql.startswith("SELECT removal_id FROM dalton_member_removals") and sql.endswith(
                    "FOR UPDATE"
                ):
                    r = db.removals.get(params["removal_id"])
                    if (
                        r is not None
                        and r["attempt_gen"] == params["expected_attempt_gen"]
                        and r["phase"] == "purging"
                        and r["step"] == params["expected_step"]
                        and r["lease_expires_at"] is not None
                        and r["lease_expires_at"] > db.now
                    ):
                        cur._rows = [{"removal_id": r["removal_id"]}]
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

                # --- Skill archive keys, read before their rows go ---
                if sql.startswith("SELECT DISTINCT archive_key FROM user_skills"):
                    uid = str(params[0])
                    cur._rows = [
                        {"archive_key": k}
                        for k in sorted(
                            {
                                r["archive_key"]
                                for r in db.personal_tables["user_skills"]
                                if r.get("user_id") == uid and r.get("archive_key")
                            }
                        )
                    ]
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
    monkeypatch.setattr(content_purge, "get_db_connection", fake_get_conn)


class ContentStubs:
    """Autospec doubles for what the content steps reach outside the ledger."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.plan = ContentPlan(user_id=TARGET_ID)
        self.calls: list[tuple[str, Any]] = []
        self.store_rows: list[str] = []
        self.compute = create_autospec(
            content_purge.compute_content_plan, side_effect=self._compute
        )
        self.stop = create_autospec(
            purge_mod.stop_removed_member_work,
            side_effect=lambda uid, **_: RuntimeStopReport(user_id=uid),
        )
        self.unbind = create_autospec(
            coverage_units_db.unbind_member_coverage_units_for_removal, return_value=[]
        )
        self.delete_store = create_autospec(
            content_sql.delete_store_prefixes, side_effect=self._delete_store
        )
        # purge_db's content rows and purge_storage's objects and rows (Step 4b-2).
        self.purge_content = create_autospec(
            purge_sql.execute_purge_content_in_tx,
            side_effect=lambda conn, **kw: {"workspace_files": len(kw["workspace_ids"])},
        )
        self.refs = LiveReferences()
        self.live_refs = create_autospec(
            content_purge.find_live_references, side_effect=lambda conn, plan: self.refs
        )
        self.objects: set[tuple[str, str]] = set()
        self.object_deletes: list[str] = []
        self.fail_key_once: str | None = None
        self.bucket_deleter = create_autospec(
            content_purge._bucket_deleter, side_effect=self._bucket_deleter
        )
        self.deleted_rows: dict[str, list[str]] = {}
        self.delete_rows = create_autospec(
            content_sql.delete_candidate_rows, side_effect=self._delete_rows
        )
        monkeypatch.setattr(content_purge, "compute_content_plan", self.compute)
        monkeypatch.setattr(purge_mod, "stop_removed_member_work", self.stop)
        monkeypatch.setattr(
            coverage_units_db, "unbind_member_coverage_units_for_removal", self.unbind
        )
        monkeypatch.setattr(content_sql, "delete_store_prefixes", self.delete_store)
        monkeypatch.setattr(purge_sql, "execute_purge_content_in_tx", self.purge_content)
        monkeypatch.setattr(content_purge, "find_live_references", self.live_refs)
        monkeypatch.setattr(content_purge, "_bucket_deleter", self.bucket_deleter)
        monkeypatch.setattr(content_sql, "delete_candidate_rows", self.delete_rows)
        self.drop_archives = create_autospec(content_purge.drop_skill_archives)
        monkeypatch.setattr(content_purge, "drop_skill_archives", self.drop_archives)

    async def _compute(self, conn: Any, user_id: str, *, transfer: bool = False) -> ContentPlan:
        return ContentPlan.from_dict(self.plan.to_dict())

    def _bucket_deleter(self, c: Candidate) -> Any:
        def _delete(key: str) -> bool:
            self.object_deletes.append(key)
            if self.fail_key_once == key:
                self.fail_key_once = None
                return False
            self.objects.discard((c.bucket, key))
            return True

        return _delete

    async def _delete_rows(self, conn: Any, user_id: str, rows: dict[str, list[str]]) -> int:
        for role, ids in rows.items():
            self.deleted_rows.setdefault(role, []).extend(ids)
        return sum(len(ids) for ids in rows.values())

    async def _delete_store(self, conn: Any, prefixes: Any) -> int:
        before = len(self.store_rows)
        self.store_rows = [p for p in self.store_rows if p not in set(prefixes)]
        return before - len(self.store_rows)


@pytest.fixture(autouse=True)
def content_stubs(monkeypatch: pytest.MonkeyPatch) -> ContentStubs:
    return ContentStubs(monkeypatch)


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
    content_stubs: ContentStubs,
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
    skill_key = f"user-skills/{TARGET_ID}/abc.zip"
    db.personal_tables["user_skills"].append({"user_id": TARGET_ID, "archive_key": skill_key})
    db.personal_tables["user_skills"].append({"user_id": TARGET_ID, "archive_key": None})
    db.personal_tables["user_subagents"].append({"user_id": TARGET_ID, "name": "custom-sa"})
    db.personal_tables["mcp_description_jobs"].append({"user_id": TARGET_ID, "scope_key": f"user:{TARGET_ID}:srv:h"})
    db.personal_tables["user_plugins"].append({"user_id": TARGET_ID})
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
    # purge_prepare finishes the runtime stop and the coverage unbind the worker left.
    assert final_row["coverage_unbound"] is True
    assert final_row["runtime_stopped"] is True
    assert final_row["summary_json"]["content_plan"]["user_id"] == TARGET_ID
    content_stubs.stop.assert_awaited_once()
    content_stubs.unbind.assert_awaited_once()
    del_sb_mock.assert_awaited_once_with(TARGET_ID)
    inv_mock.assert_called_once_with(TARGET_ID)
    pub_mock.assert_awaited_once_with(TARGET_ID)
    # Personal skills and plugins go with the rest; the skill's archive object after commit.
    content_stubs.drop_archives.assert_awaited_once_with(TARGET_ID, [skill_key])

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
        summary_json={"content_plan": ContentPlan(user_id=TARGET_ID).to_dict()},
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
# 6. Content steps (Step 4b-1): sandboxes, threads, store
# ---------------------------------------------------------------------------

HOME_WS = "aaaaaaaa-0000-4000-8000-000000000001"
LOOSE_HOME_WS = "aaaaaaaa-0000-4000-8000-000000000002"
PLAIN_WS = "aaaaaaaa-0000-4000-8000-000000000003"
PUBLISHED_WS = "aaaaaaaa-0000-4000-8000-000000000004"
COMPUTER = "cccccccc-0000-4000-8000-000000000001"
THREAD_A = "dddddddd-0000-4000-8000-000000000001"
THREAD_B = "dddddddd-0000-4000-8000-000000000002"
LABEL = f"u:{TARGET_ID}"


class SandboxWorld:
    """Doubles for the workspace delete, the computer row and its removal, recording their order."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        stubs: ContentStubs,
        *,
        bindings: dict[str, tuple[str | None, str | None]],
        holds_kept: bool = False,
    ) -> None:
        self.calls = stubs.calls
        self.tombstoned: set[str] = set()
        self.computer: dict[str, Any] | None = {
            "computer_id": COMPUTER,
            "user_id": TARGET_ID,
            "kind": "daytona",
            "is_primary": True,
            "status": "stopped",
        }
        self.busy_once = False
        self.manager = create_autospec(WorkspaceManager, instance=True)
        self.manager.remove_computer_for_owner.side_effect = self._remove
        self.delete_workspace = create_autospec(
            workspace_db.delete_workspace, side_effect=self._delete_ws
        )
        self.delete_thread = create_autospec(
            commands_control.delete_thread_ending_commands, side_effect=self._delete_thread
        )
        self.fail_thread_once: str | None = None
        monkeypatch.setattr(workspace_db, "delete_workspace", self.delete_workspace)
        monkeypatch.setattr(
            computer_db,
            "get_computer",
            create_autospec(computer_db.get_computer, side_effect=self._get_computer),
        )
        monkeypatch.setattr(
            WorkspaceManager,
            "get_instance",
            create_autospec(WorkspaceManager.get_instance, return_value=self.manager),
        )
        monkeypatch.setattr(commands_control, "delete_thread_ending_commands", self.delete_thread)
        monkeypatch.setattr(
            content_sql,
            "select_workspace_computers",
            create_autospec(content_sql.select_workspace_computers, return_value=bindings),
        )
        monkeypatch.setattr(
            content_sql,
            "computer_holds_workspaces",
            create_autospec(content_sql.computer_holds_workspaces, return_value=holds_kept),
        )
        monkeypatch.setattr(
            content_sql,
            "clear_primary_computer",
            create_autospec(content_sql.clear_primary_computer, side_effect=self._clear_primary),
        )
        self.deleted_threads: set[str] = set()

    async def _delete_ws(self, workspace_id: str, conn: Any = None, **kw: Any) -> bool:
        self.calls.append(("delete_workspace", (workspace_id, kw.get("bound_to"), kw.get("keep_folder"))))
        if workspace_id in self.tombstoned:
            return False
        self.tombstoned.add(workspace_id)
        return True

    async def _get_computer(self, computer_id: str, **_: Any) -> dict[str, Any] | None:
        return dict(self.computer) if self.computer is not None else None

    async def _clear_primary(self, conn: Any, computer_id: str, user_id: str) -> None:
        self.calls.append(("clear_primary", computer_id))
        if self.computer is not None:
            self.computer["is_primary"] = False

    async def _remove(self, computer: dict[str, Any], named: Any = (), **kw: Any) -> Any:
        self.calls.append(("remove_computer", (computer["computer_id"], tuple(named), kw)))
        if self.busy_once:
            self.busy_once = False
            raise ComputerRemovalRefused(Retirement.BUSY)
        if self.computer is None:
            raise ValueError("gone")
        if self.computer["is_primary"]:
            raise ComputerRemovalRefused(Retirement.ONLY_COMPUTER)
        self.computer = None
        return None

    async def _delete_thread(self, thread_id: str, *, before_delete: Any = None) -> None:
        self.calls.append(("delete_thread", thread_id))
        if self.fail_thread_once == thread_id:
            self.fail_thread_once = None
            raise RuntimeError("mutation conflict")
        self.deleted_threads.add(thread_id)


def _quiet_purge_effects(monkeypatch: pytest.MonkeyPatch) -> None:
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


@pytest.mark.asyncio
async def test_purge_sandboxes_retires_only_primary_computer_with_home_and_loose_home(
    monkeypatch: pytest.MonkeyPatch,
    content_stubs: ContentStubs,
    purge_unpaused: None,
) -> None:
    db = FakePurgeDB()
    _wire_db(monkeypatch, db)
    _quiet_purge_effects(monkeypatch)
    db.add_user(TARGET_ID, SHARED_EMAIL)
    content_stubs.plan = ContentPlan(
        user_id=TARGET_ID,
        delete_workspace_ids=[HOME_WS, LOOSE_HOME_WS],
        delete_thread_ids=[THREAD_A],
        computer_ids=[COMPUTER],
        store_prefixes=[LABEL, f"{LABEL}.memos"],
    )
    content_stubs.store_rows = [LABEL, f"{LABEL}.memos"]
    world = SandboxWorld(
        monkeypatch,
        content_stubs,
        bindings={HOME_WS: (COMPUTER, "daytona"), LOOSE_HOME_WS: (None, None)},
    )
    row = db.add_removal(target_user_id=TARGET_ID, purge_after=db.now - timedelta(minutes=1))

    claimed = await claim_next_member_purge(worker_id="w-1")
    assert claimed is not None
    assert await run_member_purge_row(claimed) == "processed"

    final = db.removals[row["removal_id"]]
    assert (final["phase"], final["step"]) == ("purged", "done")
    assert final["summary_json"]["sandbox_results"] == {COMPUTER: "retired"}
    # Home on the computer and the Home on no computer are both tombstoned.
    assert world.tombstoned == {HOME_WS, LOOSE_HOME_WS}
    assert ("delete_workspace", (HOME_WS, COMPUTER, False)) in world.calls
    assert ("delete_workspace", (LOOSE_HOME_WS, None, False)) in world.calls
    # The primary mark is dropped before the remove, which then succeeds.
    names = [c[0] for c in world.calls]
    assert names.index("clear_primary") < names.index("remove_computer")
    remove_call = next(c for c in world.calls if c[0] == "remove_computer")
    assert remove_call[1] == (
        COMPUTER,
        (),
        {"delete_files": False, "remove_key": True},
    )
    assert world.computer is None
    # Threads and the frozen store prefixes went in purge_checkpoints.
    assert world.deleted_threads == {THREAD_A}
    assert content_stubs.store_rows == []


@pytest.mark.asyncio
async def test_purge_sandboxes_keeps_computer_with_published_workspace_and_its_memory(
    monkeypatch: pytest.MonkeyPatch,
    content_stubs: ContentStubs,
    purge_unpaused: None,
) -> None:
    db = FakePurgeDB()
    _wire_db(monkeypatch, db)
    _quiet_purge_effects(monkeypatch)
    db.add_user(TARGET_ID, SHARED_EMAIL)
    kept_memory = f"{LABEL}.workspaces.ws-published.memory"
    plain_memory = f"{LABEL}.workspaces.ws-plain.memory"
    # The 4a plan already leaves the kept workspace, its memory and its automation out.
    content_stubs.plan = ContentPlan(
        user_id=TARGET_ID,
        keep_workspace_ids=[PUBLISHED_WS],
        delete_workspace_ids=[HOME_WS, PLAIN_WS],
        computer_ids=[COMPUTER],
        store_prefixes=[f"{LABEL}.memory", plain_memory],
        automation_ids=[],
    )
    content_stubs.store_rows = [f"{LABEL}.memory", plain_memory, kept_memory]
    world = SandboxWorld(
        monkeypatch,
        content_stubs,
        bindings={HOME_WS: (COMPUTER, "daytona"), PLAIN_WS: (COMPUTER, "daytona")},
        holds_kept=True,
    )
    row = db.add_removal(target_user_id=TARGET_ID, purge_after=db.now - timedelta(minutes=1))

    claimed = await claim_next_member_purge(worker_id="w-1")
    assert claimed is not None
    assert await run_member_purge_row(claimed) == "processed"

    final = db.removals[row["removal_id"]]
    assert final["phase"] == "purged"
    assert final["summary_json"]["sandbox_results"] == {COMPUTER: "kept:published_reports"}
    assert world.tombstoned == {HOME_WS, PLAIN_WS}
    assert PUBLISHED_WS not in {c[1][0] for c in world.calls if c[0] == "delete_workspace"}
    assert all(c[0] not in ("clear_primary", "remove_computer") for c in world.calls)
    assert world.computer is not None and world.computer["is_primary"] is True
    assert content_stubs.store_rows == [kept_memory]


@pytest.mark.asyncio
async def test_interrupted_content_steps_redo_the_frozen_plan_to_the_same_result(
    monkeypatch: pytest.MonkeyPatch,
    content_stubs: ContentStubs,
    purge_unpaused: None,
) -> None:
    db = FakePurgeDB()
    _wire_db(monkeypatch, db)
    _quiet_purge_effects(monkeypatch)
    db.add_user(TARGET_ID, SHARED_EMAIL)
    content_stubs.plan = ContentPlan(
        user_id=TARGET_ID,
        delete_workspace_ids=[HOME_WS],
        delete_thread_ids=[THREAD_A, THREAD_B],
        computer_ids=[COMPUTER],
        store_prefixes=[LABEL],
    )
    content_stubs.store_rows = [LABEL]
    world = SandboxWorld(monkeypatch, content_stubs, bindings={HOME_WS: (COMPUTER, "daytona")})
    world.busy_once = True
    world.fail_thread_once = THREAD_B
    row = db.add_removal(target_user_id=TARGET_ID, purge_after=db.now - timedelta(minutes=1))
    rid = row["removal_id"]

    # Pass 1: the computer is busy, so purge_sandboxes backs off and stays.
    c1 = await claim_next_member_purge(worker_id="w-1")
    assert c1 is not None
    assert await run_member_purge_row(c1) == "failed"
    assert db.removals[rid]["step"] == "purge_sandboxes"
    assert "sandbox_results" not in db.removals[rid]["summary_json"]
    frozen = copy.deepcopy(db.removals[rid]["summary_json"]["content_plan"])

    # A plan computed now would differ; the retry must not read it.
    content_stubs.plan = ContentPlan(user_id=TARGET_ID, delete_workspace_ids=[PLAIN_WS])

    # Pass 2: the computer goes; a thread delete fails, so purge_checkpoints stays.
    db.now = db.removals[rid]["next_retry_at"] + timedelta(seconds=1)
    c2 = await claim_next_member_purge(worker_id="w-2")
    assert c2 is not None and c2["step"] == "purge_sandboxes"
    assert await run_member_purge_row(c2) == "failed"
    assert db.removals[rid]["step"] == "purge_checkpoints"
    assert db.removals[rid]["summary_json"]["sandbox_results"] == {COMPUTER: "retired"}
    assert content_stubs.store_rows == [LABEL]

    # Pass 3: redoing the whole step deletes the rest and finishes.
    db.now = db.removals[rid]["next_retry_at"] + timedelta(seconds=1)
    c3 = await claim_next_member_purge(worker_id="w-3")
    assert c3 is not None and c3["step"] == "purge_checkpoints"
    assert await run_member_purge_row(c3) == "processed"

    final = db.removals[rid]
    assert (final["phase"], final["step"]) == ("purged", "done")
    assert final["summary_json"]["content_plan"] == frozen
    assert content_stubs.compute.await_count == 1
    assert world.tombstoned == {HOME_WS}
    assert PLAIN_WS not in {c[1][0] for c in world.calls if c[0] == "delete_workspace"}
    assert world.deleted_threads == {THREAD_A, THREAD_B}
    assert content_stubs.store_rows == []


@pytest.mark.asyncio
async def test_worker_that_lost_its_lease_is_fenced_before_purge_sandboxes(
    monkeypatch: pytest.MonkeyPatch,
    content_stubs: ContentStubs,
    purge_unpaused: None,
) -> None:
    db = FakePurgeDB()
    _wire_db(monkeypatch, db)
    _quiet_purge_effects(monkeypatch)
    db.add_user(TARGET_ID, SHARED_EMAIL)
    content_stubs.plan = ContentPlan(
        user_id=TARGET_ID,
        delete_workspace_ids=[HOME_WS],
        delete_thread_ids=[THREAD_A],
        computer_ids=[COMPUTER],
    )
    world = SandboxWorld(monkeypatch, content_stubs, bindings={HOME_WS: (COMPUTER, "daytona")})
    row = db.add_removal(
        target_user_id=TARGET_ID,
        phase="purging",
        step="purge_sandboxes",
        summary_json={"content_plan": content_stubs.plan.to_dict()},
        lease_owner=None,
        lease_expires_at=None,
    )
    stale = await claim_next_member_purge(worker_id="w-stale")
    assert stale is not None

    # The stale worker's lease lapses and another worker takes the row over.
    db.now = db.now + timedelta(seconds=purge_mod.DEFAULT_PURGE_LEASE_SECONDS + 1)
    fresh = await claim_next_member_purge(worker_id="w-fresh")
    assert fresh is not None and fresh["attempt_gen"] == stale["attempt_gen"] + 1

    assert await run_member_purge_row(stale) == "lease_lost"
    assert world.calls == []
    assert db.removals[row["removal_id"]]["step"] == "purge_sandboxes"

    assert await run_member_purge_row(fresh) == "processed"
    assert world.tombstoned == {HOME_WS}
    assert world.deleted_threads == {THREAD_A}


# ---------------------------------------------------------------------------
# Step 4b0: expired purge paused as a whole (lifted by 4b-2, still settable)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_paused_purge_leaves_expired_trashed_and_purging_rows_untouched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 4b-2 ships the content deletion and lifts the pause; setting it again still holds.
    assert purge_mod._PURGE_PAUSED_UNTIL_CONTENT_DELETION is False
    monkeypatch.setattr(purge_mod, "_PURGE_PAUSED_UNTIL_CONTENT_DELETION", True)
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


# ---------------------------------------------------------------------------
# 7. Content rows and objects (Step 4b-2)
# ---------------------------------------------------------------------------

ATT_KEY = "private-media/attachments/a-1/photo.png"
HELD_KEY = "private-media/attachments/a-2/shared.png"
UPLOAD_KEY = "private-media/chat-uploads/ws/u-1/deck.pdf"
ASR_SRC = "transcriptions/j-1/source.m4a"
ASR_RES = "transcriptions/j-1/result.json"
SNAP_KEY = "channel-snapshots/t-1/layer.png"
MEMO_KEY = "memo/u-1/note.bin"


def _storage_plan() -> ContentPlan:
    return ContentPlan(
        user_id=TARGET_ID,
        delete_workspace_ids=[PLAIN_WS],
        drive_space_ids=["eeeeeeee-0000-4000-8000-000000000001"],
        automation_ids=["ffffffff-0000-4000-8000-000000000001"],
        candidates=[
            Candidate("attachment", content_purge.BUCKET_MAIN, ATT_KEY, "a-1"),
            Candidate("attachment", content_purge.BUCKET_MAIN, HELD_KEY, "a-2"),
            Candidate(
                "chat_upload", content_purge.BUCKET_CHAT_UPLOAD, UPLOAD_KEY, "u-1", upload_id="u-1"
            ),
            Candidate("transcription", content_purge.BUCKET_ASR, ASR_SRC, "j-1"),
            Candidate("transcription", content_purge.BUCKET_ASR, ASR_RES, "j-1"),
            Candidate("chart_snapshot", content_purge.BUCKET_CHAT_UPLOAD, SNAP_KEY, "r-1:layer"),
            Candidate("memo", content_purge.BUCKET_MAIN, MEMO_KEY, f"{LABEL}.memos:n1"),
        ],
    )


@pytest.mark.asyncio
async def test_purge_db_deletes_the_frozen_plan_content_rows(
    monkeypatch: pytest.MonkeyPatch,
    content_stubs: ContentStubs,
    purge_unpaused: None,
) -> None:
    db = FakePurgeDB()
    _wire_db(monkeypatch, db)
    _quiet_purge_effects(monkeypatch)
    db.add_user(TARGET_ID, SHARED_EMAIL)
    content_stubs.plan = _storage_plan()
    SandboxWorld(monkeypatch, content_stubs, bindings={})
    row = db.add_removal(target_user_id=TARGET_ID, purge_after=db.now - timedelta(minutes=1))

    claimed = await claim_next_member_purge(worker_id="w-1")
    assert claimed is not None
    assert await run_member_purge_row(claimed) == "processed"

    plan = content_stubs.plan
    content_stubs.purge_content.assert_awaited_once()
    kwargs = content_stubs.purge_content.await_args.kwargs
    assert kwargs == {
        "target_user_id": TARGET_ID,
        "workspace_ids": plan.delete_workspace_ids,
        "thread_ids": plan.delete_thread_ids,
        "drive_space_ids": plan.drive_space_ids,
        "automation_ids": plan.automation_ids,
    }
    stats = db.removals[row["removal_id"]]["summary_json"]["purge_db_stats"]
    assert stats["workspace_files"] == 1 and stats["users_anonymized"] == 1


@pytest.mark.asyncio
async def test_purge_storage_deletes_only_unreferenced_objects_then_their_rows_and_retries(
    monkeypatch: pytest.MonkeyPatch,
    content_stubs: ContentStubs,
    purge_unpaused: None,
) -> None:
    db = FakePurgeDB()
    _wire_db(monkeypatch, db)
    _quiet_purge_effects(monkeypatch)
    db.add_user(TARGET_ID, SHARED_EMAIL)
    plan = _storage_plan()
    content_stubs.objects = {(c.bucket, c.key) for c in plan.candidates}
    content_stubs.refs.add(content_purge.BUCKET_MAIN, HELD_KEY)  # a colleague's thread names it
    content_stubs.fail_key_once = ASR_RES
    row = db.add_removal(
        target_user_id=TARGET_ID,
        phase="purging",
        step="purge_storage",
        purge_after=db.now - timedelta(days=1),
        summary_json={"content_plan": plan.to_dict()},
    )
    rid = row["removal_id"]

    # Pass 1: one object delete fails, so the step backs off before deleting any row.
    c1 = await claim_next_member_purge(worker_id="w-1")
    assert c1 is not None and c1["step"] == "purge_storage"
    assert await run_member_purge_row(c1) == "failed"
    assert db.removals[rid]["step"] == "purge_storage"
    assert db.removals[rid]["attempt_count"] == 1
    assert content_stubs.deleted_rows == {}
    assert (content_purge.BUCKET_ASR, ASR_RES) in content_stubs.objects

    # Pass 2: the whole frozen list is rechecked and deleted again; the step finishes.
    content_stubs.object_deletes.clear()
    db.now = db.removals[rid]["next_retry_at"] + timedelta(seconds=1)
    c2 = await claim_next_member_purge(worker_id="w-2")
    assert c2 is not None and c2["step"] == "purge_storage"
    assert await run_member_purge_row(c2) == "processed"

    assert sorted(content_stubs.object_deletes) == sorted(
        [ATT_KEY, UPLOAD_KEY, ASR_SRC, ASR_RES, SNAP_KEY, MEMO_KEY]
    )
    assert content_stubs.objects == {(content_purge.BUCKET_MAIN, HELD_KEY)}
    assert content_stubs.deleted_rows == {
        "attachment": ["a-1"],
        "chat_upload": ["u-1"],
        "transcription": ["j-1"],
    }
    final = db.removals[rid]
    assert (final["phase"], final["step"]) == ("purged", "done")
    assert final["summary_json"]["purge_storage_stats"] == {
        "candidates": 7,
        "deleted": 6,
        "kept": 1,
        "rows": 3,
    }


@pytest.mark.parametrize(
    ("phase", "serves"),
    [
        (None, True),
        ("transferring", False),
        ("sealed", False),
        ("trashed", False),
        ("purging", False),
        ("purged", False),
    ],
)
@pytest.mark.asyncio
async def test_public_links_close_for_every_removal_phase(
    monkeypatch: pytest.MonkeyPatch, phase: str | None, serves: bool
) -> None:
    from src.dalton import settings as dalton_settings
    from src.server.services import account
    from src.server.services.policy import Policy

    monkeypatch.setattr(
        dalton_settings,
        "is_dalton_enabled",
        create_autospec(dalton_settings.is_dalton_enabled, return_value=True),
    )
    monkeypatch.setattr(
        removal_state,
        "get_user_active_removal_phase",
        create_autospec(removal_state.get_user_active_removal_phase, return_value=phase),
    )
    monkeypatch.setattr(
        account,
        "policy_for",
        create_autospec(account.policy_for, return_value=Policy()),
    )
    assert await account.serves_public_links(TARGET_ID) is serves


@pytest.mark.asyncio
@pytest.mark.parametrize("write", ["tombstone", "clear_primary"])
async def test_takeover_after_renew_and_before_write_commits_nothing(
    monkeypatch: pytest.MonkeyPatch,
    content_stubs: ContentStubs,
    purge_unpaused: None,
    write: str,
) -> None:
    """The renew succeeds, another worker takes the row over, then the write's own
    transaction finds the claim gone and rolls back."""
    db = FakePurgeDB()
    _wire_db(monkeypatch, db)
    _quiet_purge_effects(monkeypatch)
    db.add_user(TARGET_ID, SHARED_EMAIL)
    plan = ContentPlan(
        user_id=TARGET_ID,
        delete_workspace_ids=[HOME_WS] if write == "tombstone" else [],
        computer_ids=[COMPUTER],
    )
    world = SandboxWorld(monkeypatch, content_stubs, bindings={HOME_WS: (COMPUTER, "daytona")})
    row = db.add_removal(
        target_user_id=TARGET_ID,
        phase="purging",
        step="purge_sandboxes",
        summary_json={"content_plan": plan.to_dict()},
        lease_owner=None,
        lease_expires_at=None,
    )
    claimed = await claim_next_member_purge(worker_id="w-old")
    assert claimed is not None

    def _take_over(r: dict[str, Any]) -> None:
        r["attempt_gen"] += 1
        r["lease_owner"] = "w-new"

    db.after_renew = _take_over

    assert await run_member_purge_row(claimed) == "lease_lost"
    assert world.calls == []
    assert world.tombstoned == set()
    assert world.computer is not None and world.computer["is_primary"] is True
    assert db.removals[row["removal_id"]]["step"] == "purge_sandboxes"


@pytest.mark.asyncio
@pytest.mark.parametrize("write", ["tombstone", "clear_primary"])
async def test_lease_running_out_while_a_write_waits_on_its_lock_rolls_it_back(
    monkeypatch: pytest.MonkeyPatch,
    content_stubs: ContentStubs,
    purge_unpaused: None,
    write: str,
) -> None:
    """The write passes its first check, waits on a row lock past the lease, and the
    check before commit rolls it back."""
    db = FakePurgeDB()
    _wire_db(monkeypatch, db)
    _quiet_purge_effects(monkeypatch)
    db.add_user(TARGET_ID, SHARED_EMAIL)
    db.preserved_tables["workspaces"] = [{"workspace_id": HOME_WS, "status": "stopped"}]
    db.preserved_tables["computers"] = [{"computer_id": COMPUTER, "is_primary": True}]
    plan = ContentPlan(
        user_id=TARGET_ID,
        delete_workspace_ids=[HOME_WS] if write == "tombstone" else [],
        computer_ids=[COMPUTER],
    )
    world = SandboxWorld(monkeypatch, content_stubs, bindings={HOME_WS: (COMPUTER, "daytona")})
    row = db.add_removal(
        target_user_id=TARGET_ID,
        phase="purging",
        step="purge_sandboxes",
        summary_json={"content_plan": plan.to_dict()},
        lease_owner=None,
        lease_expires_at=None,
    )
    rid = row["removal_id"]

    def _lease_runs_out() -> None:
        db.removals[rid]["lease_expires_at"] = db.now - timedelta(seconds=1)

    async def _slow_tombstone(workspace_id: str, conn: Any = None, **_: Any) -> bool:
        db.preserved_tables["workspaces"][0]["status"] = "deleted"
        _lease_runs_out()
        return True

    async def _slow_clear(conn: Any, computer_id: str, user_id: str) -> None:
        db.preserved_tables["computers"][0]["is_primary"] = False
        _lease_runs_out()

    # SandboxWorld already put autospec doubles in place; only their behaviour changes here.
    world.delete_workspace.side_effect = _slow_tombstone
    content_sql.clear_primary_computer.side_effect = _slow_clear
    claimed = await claim_next_member_purge(worker_id="w-slow")
    assert claimed is not None

    assert await run_member_purge_row(claimed) == "lease_lost"
    # Rolled back: the tombstone and the primary mark are as they were, nothing removed.
    assert db.preserved_tables["workspaces"][0]["status"] == "stopped"
    assert db.preserved_tables["computers"][0]["is_primary"] is True
    assert all(c[0] != "remove_computer" for c in world.calls)
    assert db.removals[rid]["step"] == "purge_sandboxes"


@pytest.mark.asyncio
async def test_execute_purge_db_covers_user_subagents_and_mcp_description_jobs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Expired-member DB purge deletes per-user rows in ``user_subagents`` and ``mcp_description_jobs``."""
    assert ("user_subagents", "user_id") in purge_sql._PERSONAL_IDENTITY_AND_CONFIG_TABLES_IN_ORDER
    assert ("mcp_description_jobs", "user_id") in purge_sql._PERSONAL_IDENTITY_AND_CONFIG_TABLES_IN_ORDER

    db = FakePurgeDB()
    _wire_db(monkeypatch, db)
    db.add_user(TARGET_ID, SHARED_EMAIL)

    other_uid = "99999999-ffff-4999-8999-999999999999"
    db.personal_tables["user_subagents"].extend(
        [
            {"user_id": TARGET_ID, "name": "target-custom"},
            {"user_id": other_uid, "name": "other-custom"},
        ]
    )
    db.personal_tables["mcp_description_jobs"].extend(
        [
            {"user_id": TARGET_ID, "scope_key": f"user:{TARGET_ID}:srv:1"},
            {"user_id": other_uid, "scope_key": f"user:{other_uid}:srv:1"},
            {"user_id": None, "scope_key": "brokerage:shared:default"},
        ]
    )

    async with purge_sql.get_db_connection() as conn:
        await purge_sql.execute_purge_db_in_tx(conn, target_user_id=TARGET_ID)

    assert "DELETE FROM user_subagents WHERE user_id = %s" in db.executed_sqls
    assert "DELETE FROM mcp_description_jobs WHERE user_id = %s" in db.executed_sqls
    assert db.personal_tables["user_subagents"] == [{"user_id": other_uid, "name": "other-custom"}]
    assert db.personal_tables["mcp_description_jobs"] == [
        {"user_id": other_uid, "scope_key": f"user:{other_uid}:srv:1"},
        {"user_id": None, "scope_key": "brokerage:shared:default"},
    ]
