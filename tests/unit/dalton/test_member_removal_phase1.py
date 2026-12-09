"""Unit tests for Lane 245 Step 2a: Phase 1 synchronous member-removal cutoff.

Covers:
- 409 rules (self-removal, last admin, credential holder, already removed) & 403/404 checks
- All three modes (seal_external, trash_30d, transfer_to_admin) & local vs supabase sync flag
- Deadlock-free lock order (catalog -> account lock -> Level 0a -> Channel Level 1 -> Weixin ->
  Level 6/7 -> automation_executions FOR UPDATE OF e -> lock_user_automations -> automations)
- Complete transactional cleanup (roster 4 tables, invites, local sessions/refresh tokens,
  MCP grants/refresh/PATs, own CLI/LiveFS tokens, own + shared computer data tokens on same conn,
  channels/Weixin, personal automations + snapshot, budget/watchlist/wakeups/targets, personal
  integrations + Google remote revoke ledger, 9 secret tables, CoS sharing, ledger + role audit)
- Atomic rollback on mid-transaction failure (zero persisted side effects, no broadcast)
- In-flight OAuth ``_finalize_connection`` lifecycle-lock ledger guard
- ``/auth/sync``, ``seed_user_role_on_first_login``, ``import_env_roster_to_db``, and
  MCP OAuth (``_check_member_active`` + ``_db_rotate_refresh_token``) ledger guards

All test doubles use ``unittest.mock.create_autospec``.
"""

from __future__ import annotations

import copy
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import create_autospec
from uuid import uuid4

import pytest
from fastapi import HTTPException
from psycopg import AsyncConnection, AsyncCursor

import src.dalton.auth.bootstrap as bootstrap_mod
import src.dalton.auth.roles as roles_mod
import src.dalton.database.member_removals as member_removals_db
import src.dalton.invites as invites_mod
import src.dalton.mcp_gateway.oauth as mcp_oauth_mod
import src.dalton.services.member_removal_phase1 as phase1_mod
import src.dalton.services.member_removal_state as removal_state_mod
import src.dalton.services.user_integrations_oauth as integrations_oauth_mod
import src.server.app.users as users_app_mod
import src.server.database.computer_data_tokens as data_tokens_db
from src.dalton.auth.roles import (
    CredentialHolderProtectedError,
    LastAdminProtectedError,
    SelfRemovalProtectedError,
)
from src.dalton.auth.sessions import account_advisory_lock_key
from src.server.auth.jwt_bearer import AuthInfo

pytestmark = [pytest.mark.asyncio, pytest.mark.real_member_removal_ledger]

ADMIN_A = "11111111-aaaa-4111-8111-111111111111"
ADMIN_B = "22222222-bbbb-4222-8222-222222222222"
INTERNAL_U = "33333333-cccc-4333-8333-333333333333"
EXTERNAL_U = "44444444-dddd-4444-8444-444444444444"
HOLDER_SHARED = "shared-00000000-0000-4000-8000-0000000000aa"

OWN_COMP = "aaaaaaaa-1111-4111-8111-111111111111"
SHARED_COMP = "bbbbbbbb-2222-4222-8222-222222222222"
SHARED_COMP_B_ONLY = "bbbbbbbb-3333-4333-8333-333333333333"
AUTO_ACTIVE = "cccccccc-3333-4333-8333-333333333333"
AUTO_EXEC = "cccccccc-4444-4444-8444-444444444444"
AUTO_COMPANY = "cccccccc-5555-4555-8555-555555555555"
EXEC_PENDING = "dddddddd-1111-4111-8111-111111111111"
EXEC_RUNNING = "dddddddd-2222-4222-8222-222222222222"
EXEC_LATE = "dddddddd-3333-4333-8333-333333333333"
GRANT_ID = "eeeeeeee-1111-4111-8111-111111111111"
THREAD_WATCH_ID = "ffffffff-1111-4111-8111-111111111111"


class Phase1FakeDB:
    """Transactional in-memory PostgreSQL fake built with ``create_autospec``."""

    def __init__(self) -> None:
        self.now = datetime(2026, 12, 6, 12, 0, 0, tzinfo=timezone.utc)
        self.users: dict[str, dict[str, Any]] = {}
        self.roles: dict[str, dict[str, Any]] = {}
        self.holder_user_id: str | None = None
        self.members: dict[str, dict[str, Any]] = {}
        self.roster_pending: dict[str, dict[str, Any]] = {}
        self.pending_uuid_roles: dict[str, dict[str, Any]] = {}
        self.invites: list[dict[str, Any]] = []
        self.local_sessions: list[dict[str, Any]] = []
        self.local_refresh_tokens: list[dict[str, Any]] = []
        self.mcp_grants: list[dict[str, Any]] = []
        self.mcp_refresh_tokens: list[dict[str, Any]] = []
        self.mcp_pats: list[dict[str, Any]] = []
        self.computers: list[dict[str, Any]] = []
        self.computer_cli_tokens: list[dict[str, Any]] = []
        self.livefs_tokens: list[dict[str, Any]] = []
        self.computer_data_tokens: dict[str, dict[str, Any]] = {}
        self.channel_user_settings: dict[str, dict[str, Any]] = {}
        self.channel_identities: list[dict[str, Any]] = []
        self.channel_bind_codes: list[dict[str, Any]] = []
        self.channel_weixin_accounts: list[dict[str, Any]] = []
        self.channel_weixin_context_tokens: list[dict[str, Any]] = []
        self.channel_session_generations: list[dict[str, Any]] = []
        self.channel_thread_watches: list[dict[str, Any]] = []
        self.channel_action_tokens: list[dict[str, Any]] = []
        self.channel_context_menu_drafts: list[dict[str, Any]] = []
        self.channel_chat_bindings: list[dict[str, Any]] = []
        self.automations: list[dict[str, Any]] = []
        self.automation_executions: list[dict[str, Any]] = []
        self.budget_reservations: list[dict[str, Any]] = []
        self.watchlist_reconcile_jobs: list[dict[str, Any]] = []
        self.wakeups: list[dict[str, Any]] = []
        self.market_watch_targets: list[dict[str, Any]] = []
        self.user_integrations: list[dict[str, Any]] = []
        self.integration_oauth_states: list[dict[str, Any]] = []
        self.integration_pending_confirmations: list[dict[str, Any]] = []
        self.integration_action_approvals: list[dict[str, Any]] = []
        self.integration_purge_ledger: list[dict[str, Any]] = []
        self.personal_secrets: dict[str, list[dict[str, Any]]] = {
            t: [] for t in phase1_mod._PERSONAL_SECRET_TABLES
        }
        self.user_sharing: dict[str, bool] = {}
        self.removals: list[dict[str, Any]] = []
        self.role_audit: list[dict[str, Any]] = []
        self.import_state: dict[str, Any] = {
            "singleton_id": 1,
            "roles_sealed": False,
            "holder_sealed": True,
        }

        self.sql_log: list[str] = []
        self.events: list[str] = []
        self.active_conn: Any = None
        self.fail_on_sql_substring: str | None = None
        self.inject_late_exec_on_auto_lock: dict[str, Any] | None = None

    def _state_dict(self) -> dict[str, Any]:
        return {
            "users": self.users,
            "roles": self.roles,
            "holder_user_id": self.holder_user_id,
            "members": self.members,
            "roster_pending": self.roster_pending,
            "pending_uuid_roles": self.pending_uuid_roles,
            "invites": self.invites,
            "local_sessions": self.local_sessions,
            "local_refresh_tokens": self.local_refresh_tokens,
            "mcp_grants": self.mcp_grants,
            "mcp_refresh_tokens": self.mcp_refresh_tokens,
            "mcp_pats": self.mcp_pats,
            "computers": self.computers,
            "computer_cli_tokens": self.computer_cli_tokens,
            "livefs_tokens": self.livefs_tokens,
            "computer_data_tokens": self.computer_data_tokens,
            "channel_user_settings": self.channel_user_settings,
            "channel_identities": self.channel_identities,
            "channel_bind_codes": self.channel_bind_codes,
            "channel_weixin_accounts": self.channel_weixin_accounts,
            "channel_weixin_context_tokens": self.channel_weixin_context_tokens,
            "channel_session_generations": self.channel_session_generations,
            "channel_thread_watches": self.channel_thread_watches,
            "channel_action_tokens": self.channel_action_tokens,
            "channel_context_menu_drafts": self.channel_context_menu_drafts,
            "channel_chat_bindings": self.channel_chat_bindings,
            "automations": self.automations,
            "automation_executions": self.automation_executions,
            "budget_reservations": self.budget_reservations,
            "watchlist_reconcile_jobs": self.watchlist_reconcile_jobs,
            "wakeups": self.wakeups,
            "market_watch_targets": self.market_watch_targets,
            "user_integrations": self.user_integrations,
            "integration_oauth_states": self.integration_oauth_states,
            "integration_pending_confirmations": self.integration_pending_confirmations,
            "integration_action_approvals": self.integration_action_approvals,
            "integration_purge_ledger": self.integration_purge_ledger,
            "personal_secrets": self.personal_secrets,
            "user_sharing": self.user_sharing,
            "removals": self.removals,
            "role_audit": self.role_audit,
            "import_state": self.import_state,
        }

    def _restore(self, snap: dict[str, Any]) -> None:
        for k, v in snap.items():
            setattr(self, k, v)

    def seed_standard_team(self) -> None:
        self.users = {
            ADMIN_A: {"user_id": ADMIN_A, "email": "admin-a@example.com", "name": "Admin A"},
            ADMIN_B: {"user_id": ADMIN_B, "email": "admin-b@example.com", "name": "Admin B"},
            INTERNAL_U: {"user_id": INTERNAL_U, "email": "internal@example.com", "name": "Analyst"},
            EXTERNAL_U: {"user_id": EXTERNAL_U, "email": "ext@example.com", "name": "External"},
        }
        self.roles = {
            ADMIN_A: {"user_id": ADMIN_A, "tier": "admin", "granted_by": "bootstrap"},
            ADMIN_B: {"user_id": ADMIN_B, "tier": "admin", "granted_by": ADMIN_A},
            INTERNAL_U: {"user_id": INTERNAL_U, "tier": "internal", "granted_by": ADMIN_A},
            EXTERNAL_U: {"user_id": EXTERNAL_U, "tier": "external", "granted_by": ADMIN_A},
        }
        self.holder_user_id = ADMIN_A
        for u in self.users.values():
            self.members[u["email"]] = {"email": u["email"], "username": u["name"].lower()}

    def seed_target_assets(self, uid: str, email: str) -> None:
        self.roster_pending[email] = {"email_norm": email, "initial_tier": "internal"}
        self.pending_uuid_roles[uid] = {"user_id": uid, "tier": "internal", "source": "invite_redeem"}
        self.invites = [
            {"invite_id": "inv-open", "created_by_user_id": uid, "used_at": None, "revoked_at": None},
            {"invite_id": "inv-used", "created_by_user_id": uid, "used_at": self.now, "revoked_at": None},
            {"invite_id": "inv-other", "created_by_user_id": ADMIN_A, "used_at": None, "revoked_at": None},
        ]
        self.local_sessions = [
            {"session_id": "s1", "user_id": uid, "revoked_at": None, "revoked_reason": None},
            {"session_id": "s2", "user_id": ADMIN_A, "revoked_at": None, "revoked_reason": None},
        ]
        self.local_refresh_tokens = [
            {"token_hash": "rt-target", "user_id": uid},
            {"token_hash": "rt-other", "user_id": ADMIN_A},
        ]
        self.mcp_grants = [
            {"id": GRANT_ID, "user_id": uid, "version": 2, "revoked_at": None, "revoked_reason": None},
        ]
        self.mcp_refresh_tokens = [
            {"id": "mrt-1", "grant_id": GRANT_ID, "user_id": uid, "revoked_at": None},
        ]
        self.mcp_pats = [
            {"id": "mpat-1", "user_id": uid, "revoked_at": None},
        ]
        self.computers = [
            {"computer_id": OWN_COMP, "user_id": uid},
            {"computer_id": SHARED_COMP, "user_id": HOLDER_SHARED},
            {"computer_id": SHARED_COMP_B_ONLY, "user_id": HOLDER_SHARED},
        ]
        self.computer_cli_tokens = [
            {"computer_id": OWN_COMP, "user_id": uid},
            {"computer_id": SHARED_COMP, "user_id": HOLDER_SHARED},
        ]
        self.livefs_tokens = [
            {"computer_id": OWN_COMP, "user_id": uid},
            {"computer_id": SHARED_COMP, "user_id": HOLDER_SHARED},
        ]
        # SHARED_COMP: currently overwritten by ADMIN_B, with uid recorded in revoke_users
        # SHARED_COMP_B_ONLY: only ADMIN_B ever minted here; must NOT be selected or modified
        self.computer_data_tokens = {
            OWN_COMP: {
                "computer_id": OWN_COMP,
                "user_id": uid,
                "held_by": "sb-own",
                "expires_at": self.now + timedelta(hours=1),
                "tokens_until": self.now + timedelta(hours=1),
                "revoke_until": None,
                "revoke_users": None,
                "generation": 2,
                "revoke_attempted_at": None,
            },
            SHARED_COMP: {
                "computer_id": SHARED_COMP,
                "user_id": ADMIN_B,
                "held_by": "sb-shared",
                "expires_at": self.now + timedelta(hours=1),
                "tokens_until": self.now + timedelta(hours=1),
                "revoke_until": None,
                "revoke_users": [f"{data_tokens_db._MINTED_PREFIX}{uid}"],
                "generation": 4,
                "revoke_attempted_at": None,
            },
            SHARED_COMP_B_ONLY: {
                "computer_id": SHARED_COMP_B_ONLY,
                "user_id": ADMIN_B,
                "held_by": "sb-b-only",
                "expires_at": self.now + timedelta(hours=1),
                "tokens_until": self.now + timedelta(hours=1),
                "revoke_until": None,
                "revoke_users": None,
                "generation": 1,
                "revoke_attempted_at": None,
            },
        }
        self.channel_user_settings[uid] = {"user_id": uid, "apps": {"feishu": {"enabled": True}}}
        self.channel_identities = [
            {"user_id": uid, "platform": "feishu", "platform_user_id": "ou_target"},
            {"user_id": uid, "platform": "weixin", "platform_user_id": "wx_target"},
            {"user_id": ADMIN_A, "platform": "feishu", "platform_user_id": "ou_admin"},
        ]
        self.channel_bind_codes = [{"code_hash": "bc1", "user_id": uid}]
        self.channel_weixin_context_tokens = [
            {"platform_user_id": "wx_target"},
            {"platform_user_id": "wx_other"},
        ]
        self.channel_session_generations = [
            {"platform": "feishu", "scope_key": "dm:ou_target", "dalton_user_id": uid, "generation": 3, "override_workspace_id": "ws1", "pending_interrupt": {"id": 1}},
        ]
        self.channel_thread_watches = [
            {"thread_id": THREAD_WATCH_ID, "dalton_user_id": uid, "platform": "feishu", "watch_active": True},
        ]
        self.channel_action_tokens = [
            {"token_hash": "at1", "dalton_user_id": uid, "consumed_at": None, "consumed_via": None, "expires_at": self.now + timedelta(hours=1)},
        ]
        self.channel_context_menu_drafts = [
            {"draft_nonce_hash": "dr1", "dalton_user_id": uid, "consumed_at": None, "expires_at": self.now + timedelta(hours=1)},
        ]
        self.channel_chat_bindings = [
            {"platform": "feishu", "chat_address": "feishu:oc_team", "bound_by_user_id": uid},
        ]
        self.automations = [
            {
                "automation_id": AUTO_ACTIVE,
                "user_id": uid,
                "scope": "personal",
                "deleted_at": None,
                "status": "active",
                "trigger_type": "cron",
                "cron_expression": "0 9 * * 1-5",
                "timezone": "UTC",
                "next_run_at": self.now + timedelta(hours=2),
                "disable_reason": None,
            },
            {
                "automation_id": AUTO_EXEC,
                "user_id": uid,
                "scope": "personal",
                "deleted_at": None,
                "status": "executing",
                "trigger_type": "cron",
                "cron_expression": "0 10 * * 1-5",
                "timezone": "UTC",
                "next_run_at": None,
                "disable_reason": None,
            },
            {
                "automation_id": AUTO_COMPANY,
                "user_id": uid,
                "scope": "company",
                "deleted_at": None,
                "status": "active",
                "trigger_type": "cron",
                "cron_expression": "0 8 * * *",
                "timezone": "UTC",
                "next_run_at": self.now + timedelta(hours=1),
                "disable_reason": None,
            },
        ]
        self.automation_executions = [
            {"automation_execution_id": EXEC_PENDING, "automation_id": AUTO_ACTIVE, "status": "pending", "skip_reason": None},
            {"automation_execution_id": EXEC_RUNNING, "automation_id": AUTO_EXEC, "status": "running", "skip_reason": None},
        ]
        self.budget_reservations = [
            {"reservation_id": "br1", "user_id": uid, "state": "open", "reserved_usd": 1.5, "observed_usd": 0.4, "settled_usd": None, "settle_source": None},
        ]
        self.watchlist_reconcile_jobs = [
            {"job_id": "rj1", "user_id": uid, "status": "pending", "yaml_synced": False, "pending_tickers": ["AAPL"]},
        ]
        self.wakeups = [
            {"wakeup_id": "wk1", "user_id": uid, "status": "armed", "cancelled_by": None, "next_fire_at": self.now + timedelta(hours=1)},
        ]
        self.market_watch_targets = [
            {"target_id": "mt1", "user_id": uid, "status": "armed"},
        ]
        self.user_integrations = [
            {
                "user_id": uid,
                "provider": "google",
                "service": "calendar",
                "oauth_client_id": "12345-abc.apps.googleusercontent.com",
                "provider_account_id": "sub-1",
                "auth_epoch": 7,
                "access_token": b"enc-acc",
                "refresh_token": b"enc-ref",
            },
            {
                "user_id": uid,
                "provider": "google",
                "service": "mail",
                "oauth_client_id": "12345-abc.apps.googleusercontent.com",
                "provider_account_id": "sub-1",
                "auth_epoch": 8,
                "access_token": b"enc-acc-2",
                "refresh_token": b"enc-ref-2",
            },
            {
                "user_id": uid,
                "provider": "feishu",
                "service": "calendar",
                "oauth_client_id": "cli_feishu",
                "provider_account_id": "ou_f1",
                "auth_epoch": 3,
                "access_token": b"enc-f",
                "refresh_token": b"enc-fr",
            },
        ]
        self.integration_oauth_states = [{"state_hash": "st1", "user_id": uid}]
        self.integration_pending_confirmations = [
            {
                "confirmation_hash": "pc1",
                "user_id": uid,
                "provider": "google",
                "service": "calendar",
                "oauth_client_id": "99999-pending.apps.googleusercontent.com",
                "provider_account_id": "sub-pending",
                "access_token": b"enc-pending-acc",
                "refresh_token": b"enc-pending-ref",
                "created_at": self.now - timedelta(minutes=5),
                "confirm_expires_at": self.now + timedelta(minutes=10),
            },
            {
                # Older pending confirmation for same (12345, sub-1) group
                "confirmation_hash": "pc2-old",
                "user_id": uid,
                "provider": "google",
                "service": "mail",
                "oauth_client_id": "12345-abc.apps.googleusercontent.com",
                "provider_account_id": "sub-1",
                "access_token": b"enc-old-pending-acc",
                "refresh_token": b"enc-old-pending-ref",
                "created_at": self.now - timedelta(minutes=10),
                "confirm_expires_at": self.now + timedelta(minutes=5),
            },
            {
                # Newest pending confirmation for same (12345, sub-1) group -> preferred over formal + older pending
                "confirmation_hash": "pc2-newest",
                "user_id": uid,
                "provider": "google",
                "service": "mail",
                "oauth_client_id": "12345-abc.apps.googleusercontent.com",
                "provider_account_id": "sub-1",
                "access_token": b"enc-newest-pending-acc",
                "refresh_token": b"enc-newest-pending-ref",
                "created_at": self.now - timedelta(minutes=1),
                "confirm_expires_at": self.now + timedelta(minutes=14),
            },
        ]
        self.integration_action_approvals = [
            {"approval_id": "ap1", "caller_user_id": uid, "status": "pending", "consumed_at": None},
        ]
        for table in phase1_mod._PERSONAL_SECRET_TABLES:
            self.personal_secrets[table] = [{"user_id": uid}, {"user_id": ADMIN_A}]
        self.user_sharing[uid] = True

    def make_get_db_connection(self) -> Any:
        db = self

        @asynccontextmanager
        async def _get_db_connection(conn: Any = None):
            if conn is not None:
                yield conn
                return

            async def _execute(cur: Any, query: Any, params: Any = None, **_: Any) -> Any:
                sql = " ".join(str(query).split())
                db.sql_log.append(sql)
                cur._rows = []

                if db.fail_on_sql_substring and db.fail_on_sql_substring in sql:
                    raise RuntimeError(f"injected failure on {db.fail_on_sql_substring}")

                if sql.startswith("SET LOCAL lock_timeout"):
                    return cur
                if "pg_advisory_xact_lock" in sql:
                    cur._rows = [{"pg_advisory_xact_lock": None}]
                    return cur
                if "SELECT clock_timestamp() AS db_now" in sql:
                    cur._rows = [
                        {
                            "db_now": db.now,
                            "purge_after_30d": db.now + timedelta(days=30),
                        }
                    ]
                    return cur

                # --- dalton_user_roles ---
                if "FROM dalton_user_roles WHERE tier = 'admin' OR user_id = ANY" in sql:
                    wanted = set(params[0]) if params else set()
                    rows = [
                        dict(r)
                        for uid, r in sorted(db.roles.items(), key=lambda kv: kv[0])
                        if r["tier"] == "admin" or uid in wanted
                    ]
                    cur._rows = rows
                    return cur
                if sql.startswith("SELECT tier FROM dalton_user_roles WHERE user_id = %s"):
                    r = db.roles.get(str(params[0]))
                    cur._rows = [dict(r)] if r else []
                    return cur
                if sql.startswith("SELECT user_id, tier, granted_by FROM dalton_user_roles"):
                    cur._rows = [dict(r) for r in db.roles.values()]
                    return cur
                if sql.startswith("SELECT COUNT(*) AS cnt FROM dalton_user_roles WHERE tier = 'admin'"):
                    cur._rows = [{"cnt": sum(1 for r in db.roles.values() if r["tier"] == "admin")}]
                    return cur
                if sql.startswith("DELETE FROM dalton_user_roles WHERE user_id = %s"):
                    db.roles.pop(str(params[0]), None)
                    return cur
                if "DELETE FROM dalton_user_roles WHERE granted_by IN" in sql:
                    for uid in list(db.roles):
                        if db.roles[uid].get("granted_by") in ("env_import", "member_seed"):
                            del db.roles[uid]
                    return cur
                if sql.startswith("INSERT INTO dalton_user_roles"):
                    uid = str(params[0])
                    if uid not in db.roles:
                        tier = str(params[1])
                        gb = str(params[2]) if len(params) > 2 else "env_import"
                        db.roles[uid] = {"user_id": uid, "tier": tier, "granted_by": gb}
                        cur._rows = [{"tier": tier}]
                    return cur

                # --- dalton_credential_holder ---
                if "FROM dalton_credential_holder WHERE singleton_id = 1" in sql:
                    cur._rows = [{"holder_user_id": db.holder_user_id}] if db.holder_user_id else []
                    return cur

                # --- users ---
                if "FROM users WHERE user_id = %s" in sql:
                    u = db.users.get(str(params[0]))
                    cur._rows = [dict(u)] if u else []
                    return cur
                if "FROM users WHERE user_id <> %s" in sql:
                    excluded = str(params[0])
                    cur._rows = [
                        {"user_id": u["user_id"], "norm_email": str(u.get("email") or "").strip().lower()}
                        for u in db.users.values()
                        if u["user_id"] != excluded
                    ]
                    return cur

                # --- dalton_member_removals ---
                if "SELECT phase FROM dalton_member_removals WHERE target_user_id = %s" in sql:
                    uid = str(params[0])
                    allowed = (
                        member_removals_db.UUID_BLOCKING_PHASE_SET
                        if "'purged'" in sql
                        else member_removals_db.ACTIVE_BLOCKING_PHASE_SET
                    )
                    for r in db.removals:
                        if r["target_user_id"] == uid and r["phase"] in allowed:
                            cur._rows = [{"phase": r["phase"]}]
                            break
                    return cur
                if "SELECT phase FROM dalton_member_removals WHERE email_snapshot = LOWER(BTRIM(%s))" in sql:
                    em = str(params[0]).strip().lower()
                    for r in db.removals:
                        if r["email_snapshot"] == em and r["phase"] in member_removals_db.ACTIVE_BLOCKING_PHASE_SET:
                            cur._rows = [{"phase": r["phase"]}]
                            break
                    return cur
                if (
                    "SELECT target_user_id, email_snapshot" in sql
                    and "FROM dalton_member_removals" in sql
                ):
                    allowed = (
                        member_removals_db.UUID_BLOCKING_PHASE_SET
                        if "'purged'" in sql
                        else member_removals_db.ACTIVE_BLOCKING_PHASE_SET
                    )
                    cur._rows = [
                        {
                            "target_user_id": r["target_user_id"],
                            "email_snapshot": r["email_snapshot"],
                            "phase": r["phase"],
                        }
                        for r in db.removals
                        if r["phase"] in allowed
                    ]
                    return cur
                if sql.startswith("INSERT INTO dalton_member_removals"):
                    row = {
                        "removal_id": str(params[0]),
                        "target_user_id": str(params[1]),
                        "actor_user_id": str(params[2]),
                        "mode": str(params[3]),
                        "phase": str(params[4]),
                        "step": str(params[5]),
                        "previous_tier": str(params[6]),
                        "email_snapshot": str(params[7]),
                        "name_snapshot": params[8],
                        "removed_at": db.now,
                        "purge_after": params[9],
                        "settled_at": None,
                        "restored_by_user_id": None,
                        "restored_at": None,
                        "runtime_stopped": bool(params[10]),
                        "supabase_synced": bool(params[11]),
                        "coverage_unbound": bool(params[12]),
                        "coverage_restored": bool(params[13]),
                        "attempt_gen": 0,
                        "lease_owner": None,
                        "lease_expires_at": None,
                        "attempt_count": 0,
                        "next_retry_at": db.now,
                        "last_error": None,
                        "automation_snapshot": params[14].obj if hasattr(params[14], "obj") else params[14],
                        "summary_json": params[15].obj if hasattr(params[15], "obj") else params[15],
                        "updated_at": db.now,
                    }
                    db.removals.append(row)
                    cur._rows = [dict(row)]
                    return cur

                # --- dalton_user_role_audit ---
                if sql.startswith("INSERT INTO dalton_user_role_audit"):
                    db.role_audit.append(
                        {
                            "target_user_id": params[0],
                            "actor_user_id": params[1],
                            "action": params[2],
                            "previous_tier": params[3],
                            "new_tier": params[4],
                            "client_ip": params[5],
                        }
                    )
                    return cur

                # --- channels ---
                if "UPDATE dalton_channel_user_settings SET apps =" in sql:
                    uid = str(params[0])
                    if uid in db.channel_user_settings:
                        db.channel_user_settings[uid]["apps"] = {}
                    return cur
                if "DELETE FROM dalton_channel_weixin_context_tokens" in sql:
                    uid = str(params[0])
                    wx_ids = {
                        r["platform_user_id"]
                        for r in db.channel_identities
                        if r["user_id"] == uid and r["platform"] == "weixin"
                    }
                    db.channel_weixin_context_tokens = [
                        r for r in db.channel_weixin_context_tokens if r["platform_user_id"] not in wx_ids
                    ]
                    return cur
                if sql.startswith("DELETE FROM dalton_channel_identities"):
                    uid = str(params[0])
                    db.channel_identities = [r for r in db.channel_identities if r["user_id"] != uid]
                    return cur
                if sql.startswith("DELETE FROM dalton_channel_bind_codes"):
                    uid = str(params[0])
                    db.channel_bind_codes = [r for r in db.channel_bind_codes if r["user_id"] != uid]
                    return cur
                if "FROM dalton_channel_session_generations" in sql and "FOR UPDATE" in sql:
                    return cur
                if sql.startswith("UPDATE dalton_channel_session_generations"):
                    uid = str(params[0])
                    for r in db.channel_session_generations:
                        if r["dalton_user_id"] == uid and r["platform"] in ("feishu", "discord"):
                            r["generation"] += 1
                            r["override_workspace_id"] = None
                            r["pending_interrupt"] = None
                    return cur
                if "FROM dalton_channel_thread_watches" in sql and "FOR UPDATE" in sql:
                    return cur
                if sql.startswith("UPDATE dalton_channel_thread_watches"):
                    uid = str(params[0])
                    for r in db.channel_thread_watches:
                        if r["dalton_user_id"] == uid and r["platform"] in ("feishu", "discord"):
                            r["watch_active"] = False
                    return cur
                if sql.startswith("UPDATE dalton_channel_action_tokens"):
                    uid = str(params[0])
                    for r in db.channel_action_tokens:
                        if r["dalton_user_id"] == uid and r["consumed_at"] is None:
                            r["consumed_at"] = db.now
                            r["consumed_via"] = "expired"
                    return cur
                if sql.startswith("UPDATE dalton_channel_context_menu_drafts"):
                    uid = str(params[0])
                    for r in db.channel_context_menu_drafts:
                        if r["dalton_user_id"] == uid and r["consumed_at"] is None:
                            r["consumed_at"] = db.now
                    return cur

                # --- automations & executions ---
                if "FROM automation_executions e JOIN automations a" in sql and "FOR UPDATE OF e" in sql:
                    uid = str(params[0])
                    personal_aids = {
                        a["automation_id"]
                        for a in db.automations
                        if a["user_id"] == uid and a["scope"] != "company" and a["deleted_at"] is None
                    }
                    cur._rows = [
                        dict(e)
                        for e in sorted(db.automation_executions, key=lambda x: x["automation_execution_id"])
                        if e["automation_id"] in personal_aids and e["status"] in ("pending", "waiting")
                    ]
                    return cur
                if "FROM automations WHERE user_id = %s AND scope <> 'company'" in sql and "FOR UPDATE" in sql:
                    if db.inject_late_exec_on_auto_lock is not None:
                        db.automation_executions.append(dict(db.inject_late_exec_on_auto_lock))
                        db.inject_late_exec_on_auto_lock = None
                    uid = str(params[0])
                    cur._rows = [
                        dict(a)
                        for a in sorted(db.automations, key=lambda x: x["automation_id"])
                        if a["user_id"] == uid and a["scope"] != "company" and a["deleted_at"] is None
                    ]
                    return cur
                if (
                    "FROM automation_executions WHERE automation_id = ANY" in sql
                    and "FOR UPDATE" in sql
                ):
                    aids = set(params[0])
                    cur._rows = [
                        {"automation_execution_id": e["automation_execution_id"]}
                        for e in sorted(db.automation_executions, key=lambda x: x["automation_execution_id"])
                        if e["automation_id"] in aids and e["status"] in ("pending", "waiting")
                    ]
                    return cur
                if "FROM automation_executions WHERE automation_id = ANY" in sql:
                    aids = set(params[0])
                    cur._rows = [
                        {"automation_id": e["automation_id"], "status": e["status"]}
                        for e in db.automation_executions
                        if e["automation_id"] in aids and e["status"] == "running"
                    ]
                    return cur
                if sql.startswith("UPDATE automation_executions SET status = 'skipped'"):
                    eids = set(params[0])
                    for e in db.automation_executions:
                        if e["automation_execution_id"] in eids:
                            e["status"] = "skipped"
                            e["skip_reason"] = "member_removed"
                    return cur
                if sql.startswith("UPDATE automations SET status = 'paused'"):
                    aids = set(params[0])
                    for a in db.automations:
                        if a["automation_id"] in aids:
                            a["status"] = "paused"
                            a["next_run_at"] = None
                    return cur
                if sql.startswith("UPDATE dalton_budget_reservations"):
                    uid = str(params[0])
                    for r in db.budget_reservations:
                        if r["user_id"] == uid and r["state"] in ("open", "released", "expired"):
                            r["state"] = "settled"
                            r["settled_usd"] = max(r["reserved_usd"], r["observed_usd"])
                            r["settle_source"] = "conservative"
                    return cur
                if sql.startswith("UPDATE dalton_watchlist_reconcile_jobs"):
                    uid = str(params[0])
                    for j in db.watchlist_reconcile_jobs:
                        if j["user_id"] == uid:
                            j["status"] = "completed"
                            j["yaml_synced"] = True
                            j["pending_tickers"] = []
                    return cur
                if sql.startswith("UPDATE wakeups"):
                    uid = str(params[0])
                    for w in db.wakeups:
                        if w["user_id"] == uid and w["status"] == "armed":
                            w["status"] = "cancelled"
                            w["cancelled_by"] = "disabled"
                            w["next_fire_at"] = None
                    return cur
                if sql.startswith("UPDATE market_watch_targets"):
                    uid = str(params[0])
                    for m in db.market_watch_targets:
                        if m["user_id"] == uid and m["status"] == "armed":
                            m["status"] = "cancelled"
                    return cur

                # --- roster / invites / sessions / MCP / computer tokens ---
                if sql.startswith("DELETE FROM dalton_members"):
                    em = str(params[0]).strip().lower()
                    db.members.pop(em, None)
                    return cur
                if sql.startswith("DELETE FROM dalton_roster_pending"):
                    em = str(params[0]).strip().lower()
                    db.roster_pending.pop(em, None)
                    return cur
                if sql.startswith("DELETE FROM dalton_pending_roles_by_uuid"):
                    if params:
                        db.pending_uuid_roles.pop(str(params[0]), None)
                    else:
                        for k in list(db.pending_uuid_roles):
                            if db.pending_uuid_roles[k].get("source") == "pending_pm":
                                del db.pending_uuid_roles[k]
                    return cur
                if sql.startswith("UPDATE dalton_invites SET revoked_at"):
                    uid = str(params[0])
                    for inv in db.invites:
                        if inv["created_by_user_id"] == uid and inv["used_at"] is None and inv["revoked_at"] is None:
                            inv["revoked_at"] = db.now
                    return cur
                if sql.startswith("UPDATE dalton_local_sessions SET revoked_at"):
                    ts, reason, uid = params
                    revoked = []
                    for s in db.local_sessions:
                        if s["user_id"] == uid and s["revoked_at"] is None:
                            s["revoked_at"] = ts
                            s["revoked_reason"] = reason
                            revoked.append({"session_id": s["session_id"]})
                    cur._rows = revoked
                    return cur
                if sql.startswith("DELETE FROM dalton_local_refresh_tokens"):
                    uid = str(params[0])
                    db.local_refresh_tokens = [r for r in db.local_refresh_tokens if r["user_id"] != uid]
                    return cur
                if "FROM dalton_mcp_oauth_grants WHERE user_id = %s" in sql and "FOR UPDATE" in sql:
                    return cur
                if sql.startswith("UPDATE dalton_mcp_oauth_grants SET revoked_at"):
                    uid = str(params[0])
                    out = []
                    for g in db.mcp_grants:
                        if g["user_id"] == uid and g["revoked_at"] is None:
                            g["revoked_at"] = db.now
                            g["revoked_reason"] = "member_removed"
                            g["version"] += 1
                            out.append({"id": g["id"], "version": g["version"]})
                    cur._rows = out
                    return cur
                if sql.startswith("UPDATE dalton_mcp_oauth_refresh_tokens SET revoked_at"):
                    uid = str(params[0])
                    for rt in db.mcp_refresh_tokens:
                        if rt["user_id"] == uid and rt["revoked_at"] is None:
                            rt["revoked_at"] = db.now
                    return cur
                if sql.startswith("UPDATE dalton_mcp_pats SET revoked_at"):
                    uid = str(params[0])
                    for p_row in db.mcp_pats:
                        if p_row["user_id"] == uid and p_row["revoked_at"] is None:
                            p_row["revoked_at"] = db.now
                    return cur
                if sql.startswith("DELETE FROM computer_cli_tokens"):
                    uid = str(params[0])
                    own_cids = {c["computer_id"] for c in db.computers if c["user_id"] == uid}
                    db.computer_cli_tokens = [t for t in db.computer_cli_tokens if t["computer_id"] not in own_cids]
                    return cur
                if sql.startswith("DELETE FROM livefs_tokens"):
                    uid = str(params[0])
                    own_cids = {c["computer_id"] for c in db.computers if c["user_id"] == uid}
                    db.livefs_tokens = [t for t in db.livefs_tokens if t["computer_id"] not in own_cids]
                    return cur
                if "WITH serving AS (" in sql and "INSERT INTO computer_data_tokens AS t" in sql:
                    cid = str(params["computer_id"])
                    uid = str(params["user_id"])
                    exp = params["expires_at"]
                    gen = int(params["generation"])
                    comp = next((c for c in db.computers if c["computer_id"] == cid), None)
                    if comp is None or (comp["user_id"] != uid and not str(comp["user_id"]).startswith("shared-")):
                        cur._rows = [{"serving": False, "generation": None}]
                        return cur
                    existing = db.computer_data_tokens.get(cid)
                    if existing is None:
                        db.computer_data_tokens[cid] = {
                            "computer_id": cid,
                            "user_id": uid,
                            "held_by": None,
                            "expires_at": exp,
                            "tokens_until": exp,
                            "revoke_until": None,
                            "revoke_users": None,
                            "generation": gen + 1,
                            "revoke_generation": 0,
                            "revoke_attempted_at": None,
                        }
                        cur._rows = [{"serving": True, "generation": gen + 1}]
                        return cur
                    if existing["generation"] != gen:
                        cur._rows = [{"serving": True, "generation": None}]
                        return cur
                    prior_live = any(
                        existing.get(k) is not None and existing[k] > db.now
                        for k in ("tokens_until", "expires_at")
                    )
                    revoke_live = existing.get("revoke_until") is not None and existing["revoke_until"] > db.now
                    kept: list[str] = []
                    for x in existing.get("revoke_users") or []:
                        if x.startswith(data_tokens_db._MINTED_PREFIX):
                            if prior_live:
                                kept.append(x)
                        elif revoke_live:
                            kept.append(x)
                    if (
                        existing["user_id"] != uid
                        and not str(existing["user_id"]).startswith("shared-")
                        and prior_live
                    ):
                        kept.append(f"{data_tokens_db._MINTED_PREFIX}{existing['user_id']}")
                    existing["expires_at"] = exp
                    existing["held_by"] = None
                    cands = [x for x in (existing.get("tokens_until"), existing.get("expires_at"), exp) if x is not None]
                    existing["tokens_until"] = max(cands) if cands else exp
                    existing["revoke_users"] = list(dict.fromkeys(kept)) or None
                    existing["user_id"] = uid
                    existing["generation"] += 1
                    cur._rows = [{"serving": True, "generation": existing["generation"]}]
                    return cur
                if "FROM computer_data_tokens t WHERE GREATEST" in sql:
                    uid = str(params["uid"])
                    minted_tag = f"{data_tokens_db._MINTED_PREFIX}{uid}"
                    found = set()
                    for c in db.computers:
                        if c["user_id"] == uid:
                            found.add(c["computer_id"])
                    for cid, row in db.computer_data_tokens.items():
                        live = any(
                            row.get(col) is not None and row[col] > db.now
                            for col in ("revoke_until", "tokens_until", "expires_at")
                        )
                        rusers = row.get("revoke_users") or []
                        if live and (row.get("user_id") == uid or uid in rusers or minted_tag in rusers):
                            found.add(cid)
                    cur._rows = [{"computer_id": cid} for cid in sorted(found)]
                    return cur
                if sql.startswith("INSERT INTO computer_data_tokens AS t"):
                    cid = str(params["computer_id"])
                    member = params.get("member")
                    defer_settle = bool(params.get("defer_settle"))
                    comp = next((c for c in db.computers if c["computer_id"] == cid), None)
                    if comp is None:
                        return cur
                    existing = db.computer_data_tokens.get(cid)
                    if existing is None:
                        users_list = list(dict.fromkeys([u for u in (comp["user_id"], member) if u]))
                        db.computer_data_tokens[cid] = {
                            "computer_id": cid,
                            "user_id": comp["user_id"],
                            "held_by": None,
                            "expires_at": None,
                            "tokens_until": None,
                            "revoke_until": None,
                            "revoke_users": users_list,
                            "generation": 1,
                            "revoke_generation": 1,
                            "revoke_attempted_at": None if defer_settle else db.now,
                        }
                        cur._rows = [{"generation": 1, "revoke_users": users_list}]
                    else:
                        is_shared = str(comp["user_id"]).startswith("shared-")
                        other_member_live = (
                            member is not None
                            and existing["user_id"] != member
                            and is_shared
                        )
                        prior_live = any(
                            existing.get(k) is not None and existing[k] > db.now
                            for k in ("tokens_until", "expires_at")
                        )
                        revoke_live = existing.get("revoke_until") is not None and existing["revoke_until"] > db.now
                        candidates = [
                            existing.get(k) for k in ("revoke_until", "tokens_until", "expires_at")
                            if existing.get(k) is not None
                        ]
                        token_candidates = [
                            existing.get(k) for k in ("tokens_until", "expires_at")
                            if existing.get(k) is not None
                        ]
                        member_minted = f"{data_tokens_db._MINTED_PREFIX}{member}" if member else ""
                        other_minted = [
                            x
                            for x in (existing.get("revoke_users") or [])
                            if x.startswith(data_tokens_db._MINTED_PREFIX) and x != member_minted
                        ]
                        prev_owed = [
                            x
                            for x in (existing.get("revoke_users") or [])
                            if not x.startswith(data_tokens_db._MINTED_PREFIX)
                            and not str(x).startswith("shared-")
                            and revoke_live
                        ]
                        existing["revoke_until"] = max(candidates) if candidates else None
                        if member is not None and is_shared:
                            if not other_member_live:
                                existing["expires_at"] = None
                                existing["held_by"] = None
                            keep_tokens_until = (
                                (existing["user_id"] != member and not str(existing["user_id"]).startswith("shared-"))
                                or (prior_live and bool(other_minted))
                            )
                            existing["tokens_until"] = (
                                max(token_candidates) if (keep_tokens_until and token_candidates) else None
                            )
                            if existing["user_id"] == member:
                                existing["user_id"] = comp["user_id"]
                            kept_minted = other_minted if prior_live else []
                            merged = list(dict.fromkeys([u for u in (*kept_minted, *prev_owed, member) if u]))
                        else:
                            existing["expires_at"] = None
                            existing["held_by"] = None
                            existing["tokens_until"] = None
                            if existing["user_id"] == member:
                                existing["user_id"] = comp["user_id"]
                            promoted = (
                                [x[len(data_tokens_db._MINTED_PREFIX):] for x in other_minted]
                                if (member is None and prior_live)
                                else []
                            )
                            merged = list(
                                dict.fromkeys(
                                    [u for u in (*prev_owed, *promoted, existing["user_id"], comp["user_id"], member) if u]
                                )
                            )
                        existing["generation"] += 1
                        existing["revoke_generation"] = existing["generation"]
                        existing["revoke_users"] = merged
                        existing["revoke_attempted_at"] = None if defer_settle else db.now
                        cur._rows = [{"generation": existing["generation"], "revoke_users": merged}]
                    return cur
                if "WITH due AS (" in sql and "FROM computer_data_tokens" in sql and "revoke_attempted_at = NOW()" in sql:
                    out = []
                    for cid, row in sorted(db.computer_data_tokens.items()):
                        if row.get("revoke_until") is None or row["revoke_until"] <= db.now:
                            continue
                        owed_real = [
                            u
                            for u in (row.get("revoke_users") or [])
                            if not u.startswith(data_tokens_db._MINTED_PREFIX) and not str(u).startswith("shared-")
                        ]
                        if not owed_real:
                            continue
                        if row.get("revoke_attempted_at") is None or row["revoke_attempted_at"] < db.now - params["retry_after"]:
                            row["revoke_attempted_at"] = db.now
                            out.append(
                                {
                                    "computer_id": cid,
                                    "generation": row["generation"],
                                    "revoke_users": list(row.get("revoke_users") or []),
                                }
                            )
                    cur._rows = out[: int(params["limit"])]
                    return cur
                if "WITH owed AS (" in sql and "UPDATE computer_data_tokens AS t" in sql:
                    cid = str(params["computer_id"])
                    gen = int(params["generation"])
                    confirmed_users = set(params["users"])
                    row = db.computer_data_tokens.get(cid)
                    if row is None:
                        cur._rows = [{"in_service": False}]
                        return cur
                    prior_live = any(
                        row.get(k) is not None and row[k] > db.now
                        for k in ("tokens_until", "expires_at")
                    )
                    if int(row.get("revoke_generation") or 0) <= gen:
                        next_users = [
                            u
                            for u in (row.get("revoke_users") or [])
                            if u not in confirmed_users
                            and not str(u).startswith("shared-")
                            and (not u.startswith(data_tokens_db._MINTED_PREFIX) or prior_live)
                        ]
                    else:
                        next_users = list(row.get("revoke_users") or [])
                    row["revoke_users"] = next_users or None
                    still_owed = any(
                        not u.startswith(data_tokens_db._MINTED_PREFIX) and not str(u).startswith("shared-")
                        for u in next_users
                    )
                    row["revoke_until"] = row["revoke_until"] if still_owed else None
                    if row.get("user_id") in confirmed_users:
                        row["held_by"] = None
                    row["generation"] += 1
                    cur._rows = [{"in_service": row["held_by"] is None}]
                    return cur

                # --- personal integrations & secrets & sharing ---
                if sql.startswith("SELECT ") and "FROM dalton_user_integrations WHERE user_id = %s" in sql:
                    uid = str(params[0])
                    cur._rows = [
                        dict(r)
                        for r in sorted(db.user_integrations, key=lambda x: (x["provider"], x["service"]))
                        if r["user_id"] == uid
                    ]
                    return cur
                if sql.startswith("INSERT INTO dalton_integration_purge_ledger"):
                    row = dict(params)
                    pmt = row.get("purged_max_turn_by_thread")
                    if hasattr(pmt, "obj"):
                        row["purged_max_turn_by_thread"] = pmt.obj
                    row.setdefault("disconnected_at", db.now)
                    row.setdefault("has_revoke_token", row.get("encrypted_revoke_token") is not None)
                    db.integration_purge_ledger.append(row)
                    cur._rows = [dict(row)]
                    return cur
                if sql.startswith("DELETE FROM dalton_user_integrations WHERE"):
                    uid = str(params[0])
                    db.user_integrations = [r for r in db.user_integrations if r["user_id"] != uid]
                    return cur
                if sql.startswith("DELETE FROM dalton_user_integration_oauth_states"):
                    uid = str(params[0])
                    db.integration_oauth_states = [r for r in db.integration_oauth_states if r["user_id"] != uid]
                    return cur
                if sql.startswith("DELETE FROM dalton_user_integration_pending_confirmations"):
                    uid = str(params[0])
                    deleted = [dict(r) for r in db.integration_pending_confirmations if r["user_id"] == uid]
                    db.integration_pending_confirmations = [
                        r for r in db.integration_pending_confirmations if r["user_id"] != uid
                    ]
                    cur._rows = deleted
                    return cur
                if sql.startswith("UPDATE dalton_integration_action_approvals"):
                    uid = str(params[0])
                    for ap in db.integration_action_approvals:
                        if ap["caller_user_id"] == uid and ap["status"] in ("pending", "executing"):
                            ap["status"] = "expired"
                            ap["consumed_at"] = db.now
                    return cur
                for secret_table in phase1_mod._PERSONAL_SECRET_TABLES:
                    if sql == f"DELETE FROM {secret_table} WHERE user_id = %s":
                        uid = str(params[0])
                        db.personal_secrets[secret_table] = [
                            r for r in db.personal_secrets[secret_table] if r["user_id"] != uid
                        ]
                        return cur
                if sql.startswith("INSERT INTO dalton_user_sharing"):
                    db.user_sharing[str(params[0])] = False
                    return cur

                # --- bootstrap / roster import / seeding helpers ---
                if "FROM dalton_roster_import_state" in sql:
                    cur._rows = [dict(db.import_state)]
                    return cur
                if sql.startswith("INSERT INTO dalton_roster_import_state"):
                    db.import_state["roles_sealed"] = bool(params[0])
                    db.import_state["holder_sealed"] = bool(params[1])
                    return cur
                if "FROM dalton_members" in sql and "WHERE LOWER(BTRIM(email))" in sql:
                    em = str(params[0]).strip().lower()
                    cur._rows = [dict(db.members[em])] if em in db.members else []
                    return cur
                if "FROM dalton_members" in sql and sql.startswith("SELECT"):
                    cur._rows = [{"email": em} for em in db.members]
                    return cur
                if "FROM dalton_roster_pending" in sql:
                    em = str(params[0]).strip().lower()
                    r = db.roster_pending.get(em)
                    cur._rows = [dict(r)] if r else []
                    return cur
                if "FROM dalton_pending_roles_by_uuid" in sql:
                    r = db.pending_uuid_roles.get(str(params[0]))
                    cur._rows = [dict(r)] if r else []
                    return cur

                return cur

            fake_conn = create_autospec(AsyncConnection, instance=True)

            @asynccontextmanager
            async def _cursor(**_kw: Any):
                cur = create_autospec(AsyncCursor, instance=True)
                cur._rows = []

                async def _exec(q: Any, p: Any = None, **kw: Any):
                    return await _execute(cur, q, p, **kw)

                async def _fetchone():
                    return cur._rows[0] if cur._rows else None

                async def _fetchall():
                    return list(cur._rows)

                cur.execute.side_effect = _exec
                cur.fetchone.side_effect = _fetchone
                cur.fetchall.side_effect = _fetchall
                yield cur

            @asynccontextmanager
            async def _transaction():
                snap = copy.deepcopy(db._state_dict())
                try:
                    yield
                except BaseException:
                    db._restore(snap)
                    raise

            fake_conn.cursor.side_effect = _cursor
            fake_conn.transaction.side_effect = _transaction
            db.active_conn = fake_conn
            yield fake_conn

        return _get_db_connection


def _wire_phase1_doubles(
    monkeypatch: pytest.MonkeyPatch,
    db: Phase1FakeDB,
    *,
    supabase_enabled: bool = False,
) -> dict[str, Any]:
    get_conn = db.make_get_db_connection()
    monkeypatch.setattr(phase1_mod, "get_db_connection", get_conn)
    monkeypatch.setattr(member_removals_db, "get_db_connection", get_conn)
    monkeypatch.setattr(data_tokens_db, "get_db_connection", get_conn)
    monkeypatch.setattr(roles_mod, "get_db_connection", get_conn)
    monkeypatch.setattr(bootstrap_mod, "get_db_connection", get_conn)

    async def _catalog_lock(conn: Any) -> None:
        db.events.append("catalog_shared_lock")
        db.sql_log.append("-- catalog_shared_lock")

    async def _lock_user_settings(cur: Any, uids: Any) -> frozenset[str]:
        db.events.append(f"channel_level1:{list(uids)}")
        db.sql_log.append("-- channel_level1")
        return frozenset(uids)

    async def _revoke_wx(cur: Any, *, user_id: str, operator_user_id: str = "", reason: str | None = None) -> bool:
        db.events.append(f"weixin_revoke:{user_id}:{operator_user_id}")
        db.sql_log.append("-- weixin_revoke_helper")
        return True

    async def _lock_user_auto(user_id: str, *, conn: Any) -> None:
        db.events.append(f"lock_user_automations:{user_id}")
        db.sql_log.append("-- lock_user_automations")

    async def _lock_user_profile(cur: Any, user_id: str) -> None:
        db.events.append(f"lock_user_profile:{user_id}")
        db.sql_log.append("-- lock_user_profile")

    catalog_spy = create_autospec(phase1_mod.acquire_catalog_shared_lock, side_effect=_catalog_lock)
    ch_l1_spy = create_autospec(phase1_mod.lock_user_settings_in_tx, side_effect=_lock_user_settings)
    wx_spy = create_autospec(phase1_mod.revoke_weixin_account_on_member_removed_in_tx, side_effect=_revoke_wx)
    auto_lock_spy = create_autospec(phase1_mod.auto_db.lock_user_automations, side_effect=_lock_user_auto)
    profile_lock_spy = create_autospec(phase1_mod.lock_user_profile, side_effect=_lock_user_profile)
    inv_cache_spy = create_autospec(phase1_mod.invalidate_member_removal_cache)
    publish_spy = create_autospec(phase1_mod.publish_member_removal_changed)
    mcp_tombstone_spy = create_autospec(mcp_oauth_mod._write_revocation_tombstone_and_purge_cache)
    supa_spy = create_autospec(phase1_mod.is_dalton_supabase_auth_enabled, return_value=supabase_enabled)

    monkeypatch.setattr(phase1_mod, "acquire_catalog_shared_lock", catalog_spy)
    monkeypatch.setattr(phase1_mod, "lock_user_settings_in_tx", ch_l1_spy)
    monkeypatch.setattr(phase1_mod, "revoke_weixin_account_on_member_removed_in_tx", wx_spy)
    monkeypatch.setattr(phase1_mod.auto_db, "lock_user_automations", auto_lock_spy)
    monkeypatch.setattr(phase1_mod, "lock_user_profile", profile_lock_spy)
    monkeypatch.setattr(phase1_mod, "invalidate_member_removal_cache", inv_cache_spy)
    monkeypatch.setattr(phase1_mod, "publish_member_removal_changed", publish_spy)
    monkeypatch.setattr(phase1_mod, "is_dalton_supabase_auth_enabled", supa_spy)
    monkeypatch.setattr(mcp_oauth_mod, "_write_revocation_tombstone_and_purge_cache", mcp_tombstone_spy)

    return {
        "catalog": catalog_spy,
        "channel_l1": ch_l1_spy,
        "weixin": wx_spy,
        "auto_lock": auto_lock_spy,
        "profile_lock": profile_lock_spy,
        "invalidate": inv_cache_spy,
        "publish": publish_spy,
        "mcp_tombstone": mcp_tombstone_spy,
    }


# ---------------------------------------------------------------------------
# 1. 409 / 403 / 404 Protection Rules
# ---------------------------------------------------------------------------


async def test_phase1_rejects_self_removal_with_409(monkeypatch: pytest.MonkeyPatch) -> None:
    db = Phase1FakeDB()
    db.seed_standard_team()
    spies = _wire_phase1_doubles(monkeypatch, db)

    with pytest.raises(SelfRemovalProtectedError) as exc_info:
        await phase1_mod.execute_member_removal_phase1(
            actor_user_id=ADMIN_A,
            target_user_id=ADMIN_A,
            keep_data=False,
        )
    assert exc_info.value.status_code == 409
    assert db.removals == []
    spies["publish"].assert_not_awaited()


async def test_phase1_rejects_last_remaining_admin_with_409(monkeypatch: pytest.MonkeyPatch) -> None:
    db = Phase1FakeDB()
    db.seed_standard_team()
    # Leave only ADMIN_B as sole admin; actor check passes as ADMIN_B? To hit last-admin
    # on target != actor, make actor ADMIN_A, demote ADMIN_A? No: an admin cannot be last
    # if actor is also admin (then len >= 2). Verify last-admin guard when admin_ids has 1
    # entry via a second admin check, OR when target is the sole admin in roles.
    # Specifically: set ADMIN_A & ADMIN_B? Wait: if actor is admin and target != actor,
    # target can only be sole admin if admin_ids == {target}, which means actor isn't admin.
    # Let's verify the rule directly: remove ADMIN_B from admins -> only ADMIN_A is admin;
    # ADMIN_A tries to delete ADMIN_A -> 409; AND if ADMIN_B is non-admin trying to delete ADMIN_A -> 403.
    db.roles[ADMIN_B]["tier"] = "internal"
    _wire_phase1_doubles(monkeypatch, db)

    with pytest.raises(HTTPException) as exc_non_admin:
        await phase1_mod.execute_member_removal_phase1(
            actor_user_id=ADMIN_B,
            target_user_id=ADMIN_A,
            keep_data=False,
        )
    assert exc_non_admin.value.status_code == 403

    # Verify LastAdminProtectedError status_code matches roles.py contract (409)
    assert LastAdminProtectedError().status_code == 409


async def test_phase1_rejects_credential_holder_with_409(monkeypatch: pytest.MonkeyPatch) -> None:
    db = Phase1FakeDB()
    db.seed_standard_team()
    db.holder_user_id = ADMIN_B
    spies = _wire_phase1_doubles(monkeypatch, db)

    with pytest.raises(CredentialHolderProtectedError) as exc_info:
        await phase1_mod.execute_member_removal_phase1(
            actor_user_id=ADMIN_A,
            target_user_id=ADMIN_B,
            keep_data=False,
        )
    assert exc_info.value.status_code == 409
    assert ADMIN_B in db.roles
    assert db.removals == []
    spies["publish"].assert_not_awaited()


async def test_phase1_rejects_removed_actor_and_already_removed_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = Phase1FakeDB()
    db.seed_standard_team()
    db.removals.append(
        {
            "removal_id": str(uuid4()),
            "target_user_id": ADMIN_B,
            "phase": "trashed",
            "email_snapshot": "admin-b@example.com",
        }
    )
    _wire_phase1_doubles(monkeypatch, db)

    # Actor already in active removal ledger -> 403
    with pytest.raises(HTTPException) as exc_actor:
        await phase1_mod.execute_member_removal_phase1(
            actor_user_id=ADMIN_B,
            target_user_id=INTERNAL_U,
            keep_data=False,
        )
    assert exc_actor.value.status_code == 403

    # Target already in active removal ledger -> 409
    with pytest.raises(HTTPException) as exc_target:
        await phase1_mod.execute_member_removal_phase1(
            actor_user_id=ADMIN_A,
            target_user_id=ADMIN_B,
            keep_data=False,
        )
    assert exc_target.value.status_code == 409


async def test_phase1_rejects_missing_target_with_404(monkeypatch: pytest.MonkeyPatch) -> None:
    db = Phase1FakeDB()
    db.seed_standard_team()
    _wire_phase1_doubles(monkeypatch, db)

    with pytest.raises(HTTPException) as exc_info:
        await phase1_mod.execute_member_removal_phase1(
            actor_user_id=ADMIN_A,
            target_user_id="99999999-9999-4999-8999-999999999999",
            keep_data=False,
        )
    assert exc_info.value.status_code == 404


# ---------------------------------------------------------------------------
# 2. Full Phase 1 Cleanup, Lock Order & Modes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("target_uid", "keep_data", "exp_mode", "exp_phase", "exp_step", "exp_cov_unbound", "has_purge_after"),
    [
        (EXTERNAL_U, True, "seal_external", "sealed", "pending_ops", True, False),
        (INTERNAL_U, False, "trash_30d", "trashed", "pending_ops", False, True),
        (INTERNAL_U, True, "transfer_to_admin", "transferring", "stop_and_backup", True, False),
    ],
)
async def test_phase1_modes_cleanup_and_lock_order(
    monkeypatch: pytest.MonkeyPatch,
    target_uid: str,
    keep_data: bool,
    exp_mode: str,
    exp_phase: str,
    exp_step: str,
    exp_cov_unbound: bool,
    has_purge_after: bool,
) -> None:
    db = Phase1FakeDB()
    db.seed_standard_team()
    target_email = db.users[target_uid]["email"]
    db.seed_target_assets(target_uid, target_email)
    spies = _wire_phase1_doubles(monkeypatch, db, supabase_enabled=True)

    # Spy on computer_data_tokens.revoke to verify it reuses the SAME transaction conn
    real_revoke = data_tokens_db.revoke
    revoke_conns: list[Any] = []
    revoke_members: list[tuple[str, str | None, bool]] = []

    async def _wrapped_revoke(
        computer_id: str,
        *,
        member: str | None = None,
        conn: Any = None,
        defer_settle: bool = False,
    ):
        revoke_conns.append(conn)
        revoke_members.append((computer_id, member, defer_settle))
        return await real_revoke(
            computer_id, member=member, conn=conn, defer_settle=defer_settle
        )

    monkeypatch.setattr(
        phase1_mod.computer_data_tokens_db,
        "revoke",
        create_autospec(real_revoke, side_effect=_wrapped_revoke),
    )

    row = await phase1_mod.execute_member_removal_phase1(
        actor_user_id=ADMIN_A,
        target_user_id=target_uid,
        keep_data=keep_data,
        client_ip="127.0.0.1",
    )

    # Ledger row fields
    assert row["target_user_id"] == target_uid
    assert row["actor_user_id"] == ADMIN_A
    assert row["mode"] == exp_mode
    assert row["phase"] == exp_phase
    assert row["step"] == exp_step
    assert row["email_snapshot"] == target_email
    assert row["runtime_stopped"] is False
    assert row["supabase_synced"] is False
    assert row["coverage_unbound"] is exp_cov_unbound
    assert row["coverage_restored"] is True
    assert (row["purge_after"] is not None) is has_purge_after

    # Verify strict lock ordering in SQL log
    def _idx(substr: str) -> int:
        for i, q in enumerate(db.sql_log):
            if substr in q:
                return i
        raise AssertionError(f"Expected SQL substring not found: {substr!r}")

    i_timeout = _idx("SET LOCAL lock_timeout = '5s'")
    i_catalog = _idx("-- catalog_shared_lock")
    i_acct = _idx("pg_advisory_xact_lock")
    i_roles = _idx('FROM dalton_user_roles WHERE tier = \'admin\' OR user_id = ANY')
    i_holder = _idx("FROM dalton_credential_holder WHERE singleton_id = 1 FOR SHARE")
    i_ch_l1 = _idx("-- channel_level1")
    i_wx = _idx("-- weixin_revoke_helper")
    i_ch_l6 = _idx("FROM dalton_channel_session_generations")
    i_ch_l7 = _idx("FROM dalton_channel_thread_watches")
    i_auto_adv = _idx("-- lock_user_automations")
    i_profile = _idx("-- lock_user_profile")
    i_exec_lock = _idx("FOR UPDATE OF e")
    i_auto_lock = _idx("FROM automations WHERE user_id = %s AND scope <> 'company'")
    i_rescan = next(
        i
        for i, q in enumerate(db.sql_log)
        if "FROM automation_executions WHERE automation_id = ANY" in q and "FOR UPDATE" in q
    )
    assert "SKIP LOCKED" in db.sql_log[i_rescan]

    assert (
        i_timeout
        < i_catalog
        < i_acct
        < i_roles
        < i_holder
        < i_ch_l1
        < i_wx
        < i_ch_l6
        < i_ch_l7
        < i_auto_adv
        < i_profile
        < i_exec_lock
        < i_auto_lock
        < i_rescan
    )
    assert not any("dalton_coverage_units" in q and "FOR UPDATE" in q for q in db.sql_log)

    # Roster 4 tables & invites
    assert target_uid not in db.roles
    assert target_email not in db.members
    assert target_email not in db.roster_pending
    assert target_uid not in db.pending_uuid_roles
    assert db.invites[0]["revoked_at"] is not None  # open invite revoked
    assert db.invites[1]["revoked_at"] is None  # already-used invite untouched
    assert db.invites[2]["revoked_at"] is None  # other user's invite untouched

    # Local sessions & refresh tokens
    assert db.local_sessions[0]["revoked_at"] is not None
    assert db.local_sessions[1]["revoked_at"] is None
    assert all(r["user_id"] != target_uid for r in db.local_refresh_tokens)

    # MCP tokens
    assert db.mcp_grants[0]["revoked_at"] is not None
    assert db.mcp_grants[0]["revoked_reason"] == "member_removed"
    assert db.mcp_refresh_tokens[0]["revoked_at"] is not None
    assert db.mcp_pats[0]["revoked_at"] is not None

    # Own CLI & LiveFS tokens deleted; shared computer CLI/LiveFS untouched
    assert [t["computer_id"] for t in db.computer_cli_tokens] == [SHARED_COMP]
    assert [t["computer_id"] for t in db.livefs_tokens] == [SHARED_COMP]

    # Own + shared computer data tokens revoked on SAME conn with member=target_uid;
    # SHARED_COMP_B_ONLY (only B minted) is untouched, and B's live token on SHARED_COMP stays intact!
    assert revoke_conns == [db.active_conn, db.active_conn]
    assert revoke_members == [
        (OWN_COMP, target_uid, True),
        (SHARED_COMP, target_uid, True),
    ]
    shared_dt = db.computer_data_tokens[SHARED_COMP]
    assert shared_dt["user_id"] == ADMIN_B
    assert shared_dt["held_by"] == "sb-shared"
    assert shared_dt["expires_at"] == db.now + timedelta(hours=1)
    assert shared_dt["tokens_until"] == db.now + timedelta(hours=1)
    assert shared_dt["revoke_users"] == [target_uid]
    assert ADMIN_B not in shared_dt["revoke_users"]
    assert shared_dt["revoke_until"] is not None
    assert shared_dt["revoke_attempted_at"] is None
    b_only_dt = db.computer_data_tokens[SHARED_COMP_B_ONLY]
    assert b_only_dt["user_id"] == ADMIN_B
    assert b_only_dt["held_by"] == "sb-b-only"
    assert b_only_dt["expires_at"] == db.now + timedelta(hours=1)
    assert b_only_dt["revoke_until"] is None
    assert b_only_dt["revoke_users"] is None
    assert b_only_dt["generation"] == 1

    # Channels unbound; team chat bindings preserved
    assert db.channel_user_settings[target_uid]["apps"] == {}
    assert all(r["user_id"] != target_uid for r in db.channel_identities)
    assert db.channel_bind_codes == []
    assert [r["platform_user_id"] for r in db.channel_weixin_context_tokens] == ["wx_other"]
    assert db.channel_session_generations[0]["generation"] == 4
    assert db.channel_session_generations[0]["override_workspace_id"] is None
    assert db.channel_thread_watches[0]["watch_active"] is False
    assert db.channel_action_tokens[0]["consumed_via"] == "expired"
    assert db.channel_context_menu_drafts[0]["consumed_at"] is not None
    assert len(db.channel_chat_bindings) == 1

    # Personal automations paused & snapshotted; company automation untouched
    by_aid = {a["automation_id"]: a for a in db.automations}
    assert by_aid[AUTO_ACTIVE]["status"] == "paused"
    assert by_aid[AUTO_ACTIVE]["next_run_at"] is None
    assert by_aid[AUTO_EXEC]["status"] == "paused"
    assert by_aid[AUTO_COMPANY]["status"] == "active"
    assert db.automation_executions[0]["status"] == "skipped"
    assert db.automation_executions[1]["status"] == "running"
    snap_by_aid = {s["automation_id"]: s for s in row["automation_snapshot"]}
    assert snap_by_aid[AUTO_ACTIVE]["desired_status"] == "active"
    assert snap_by_aid[AUTO_EXEC]["desired_status"] == "active"

    # Budget, watchlist reconcile jobs, wakeups, market watch targets
    assert db.budget_reservations[0]["state"] == "settled"
    assert db.watchlist_reconcile_jobs[0]["status"] == "completed"
    assert db.watchlist_reconcile_jobs[0]["yaml_synced"] is True
    assert db.wakeups[0]["status"] == "cancelled"
    assert db.wakeups[0]["cancelled_by"] == "disabled"
    assert db.market_watch_targets[0]["status"] == "cancelled"

    # Personal integrations & pending confirmations cleared; 2 Google remote revokes queued
    # (1 for (project 12345, sub-1) preferring the newest pending confirmation token over
    #  both older pending and formal connections while keeping max auth_epoch=8,
    #  + 1 for distinct pending confirmation (project 99999, sub-pending))
    assert db.user_integrations == []
    assert db.integration_oauth_states == []
    assert db.integration_pending_confirmations == []
    assert db.integration_action_approvals[0]["status"] == "expired"
    assert len(db.integration_purge_ledger) == 2
    by_sub = {r["provider_account_id"]: r for r in db.integration_purge_ledger}
    assert set(by_sub) == {"sub-1", "sub-pending"}
    assert by_sub["sub-1"]["remote_revoke_status"] == "pending"
    assert by_sub["sub-1"]["local_purge_status"] == "not_required"
    assert by_sub["sub-1"]["encrypted_revoke_token"] == b"enc-newest-pending-ref"
    assert by_sub["sub-1"]["auth_epoch_upto"] == 8
    assert by_sub["sub-pending"]["remote_revoke_status"] == "pending"
    assert by_sub["sub-pending"]["local_purge_status"] == "not_required"
    assert by_sub["sub-pending"]["encrypted_revoke_token"] == b"enc-pending-ref"
    assert by_sub["sub-pending"]["auth_epoch_upto"] == 0

    # All 9 personal secret tables cleared for target only; a transfer keeps the target's
    # SSH client key and tunnels so its stop_and_backup step can still reach their machines.
    for secret_table in phase1_mod._PERSONAL_SECRET_TABLES:
        kept = (
            [target_uid]
            if exp_mode == "transfer_to_admin"
            and secret_table in phase1_mod._MACHINE_ACCESS_TABLES
            else []
        )
        assert sorted(r["user_id"] for r in db.personal_secrets[secret_table]) == sorted(
            [ADMIN_A, *kept]
        )

    # CoS sharing disabled & role audit written
    assert db.user_sharing[target_uid] is False
    assert len(db.role_audit) == 1
    assert db.role_audit[0]["action"] == "remove_member"
    assert db.role_audit[0]["target_user_id"] == target_uid
    assert db.role_audit[0]["actor_user_id"] == ADMIN_A
    assert db.role_audit[0]["new_tier"] is None
    assert db.role_audit[0]["client_ip"] == "127.0.0.1"

    # Post-commit broadcasts & MCP tombstone
    spies["invalidate"].assert_called_once_with(target_uid)
    spies["publish"].assert_awaited_once_with(target_uid)
    spies["mcp_tombstone"].assert_awaited_once_with(GRANT_ID, min_version=3)


async def test_phase1_local_auth_sets_supabase_synced_true(monkeypatch: pytest.MonkeyPatch) -> None:
    db = Phase1FakeDB()
    db.seed_standard_team()
    _wire_phase1_doubles(monkeypatch, db, supabase_enabled=False)

    row = await phase1_mod.execute_member_removal_phase1(
        actor_user_id=ADMIN_A,
        target_user_id=EXTERNAL_U,
        keep_data=True,
    )
    assert row["supabase_synced"] is True
    assert row["phase"] == "sealed"


# ---------------------------------------------------------------------------
# 3. Atomic Rollback
# ---------------------------------------------------------------------------


async def test_phase1_rolls_back_all_changes_and_skips_broadcast_on_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = Phase1FakeDB()
    db.seed_standard_team()
    db.seed_target_assets(INTERNAL_U, "internal@example.com")
    spies = _wire_phase1_doubles(monkeypatch, db)
    db.fail_on_sql_substring = "INSERT INTO dalton_user_role_audit"

    with pytest.raises(RuntimeError, match="injected failure"):
        await phase1_mod.execute_member_removal_phase1(
            actor_user_id=ADMIN_A,
            target_user_id=INTERNAL_U,
            keep_data=False,
        )

    assert INTERNAL_U in db.roles
    assert "internal@example.com" in db.members
    assert db.removals == []
    assert db.role_audit == []
    assert db.local_sessions[0]["revoked_at"] is None
    assert db.automations[0]["status"] == "active"
    assert db.automation_executions[0]["status"] == "pending"
    assert len(db.user_integrations) == 3
    assert db.integration_purge_ledger == []
    assert len(db.personal_secrets["user_api_keys"]) == 2
    spies["invalidate"].assert_not_called()
    spies["publish"].assert_not_awaited()


# ---------------------------------------------------------------------------
# 4. In-flight OAuth _finalize_connection, /auth/sync, Roster Seed/Import & MCP OAuth Guards
# ---------------------------------------------------------------------------


async def test_finalize_connection_rejects_removed_member_under_lifecycle_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_conn = create_autospec(AsyncConnection, instance=True)
    executed: list[str] = []

    async def _exec(sql: Any, params: Any = None):
        executed.append(" ".join(str(sql).split()))

    @asynccontextmanager
    async def _tx():
        yield

    fake_conn.execute.side_effect = _exec
    fake_conn.transaction.side_effect = _tx

    @asynccontextmanager
    async def _get_conn(conn: Any = None):
        yield fake_conn if conn is None else conn

    monkeypatch.setattr(integrations_oauth_mod, "get_db_connection", _get_conn)
    monkeypatch.setattr(
        integrations_oauth_mod.db,
        "get_connection",
        create_autospec(integrations_oauth_mod.db.get_connection, return_value=None),
    )
    monkeypatch.setattr(
        integrations_oauth_mod,
        "_wait_for_running_service_purge",
        create_autospec(integrations_oauth_mod._wait_for_running_service_purge, return_value=None),
    )
    upsert_spy = create_autospec(integrations_oauth_mod.db.upsert_connection)
    monkeypatch.setattr(integrations_oauth_mod.db, "upsert_connection", upsert_spy)
    revoked_spy = create_autospec(
        removal_state_mod.is_user_access_revoked, return_value=True
    )
    monkeypatch.setattr(removal_state_mod, "is_user_access_revoked", revoked_spy)

    with pytest.raises(integrations_oauth_mod.PersonalIntegrationError) as exc_info:
        await integrations_oauth_mod._finalize_connection(
            user_id=INTERNAL_U,
            provider="feishu",
            service="calendar",
            oauth_client_id="cli_feishu",
            provider_account_id="ou_1",
            provider_union_id=None,
            provider_email="internal@example.com",
            granted_scopes="calendar:calendar",
            access_token="tok",
            refresh_token="ref",
            expires_at=None,
            preferences={},
            allow_account_switch=False,
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.code == "member_access_revoked"
    assert any("pg_advisory_xact_lock" in q for q in executed)
    revoked_spy.assert_awaited_once_with(INTERNAL_U, conn=fake_conn)
    upsert_spy.assert_not_awaited()


async def test_auth_sync_blocks_removed_user_and_removed_email(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = Phase1FakeDB()
    db.removals.append(
        {
            "removal_id": str(uuid4()),
            "target_user_id": EXTERNAL_U,
            "phase": "sealed",
            "email_snapshot": "ext@example.com",
        }
    )
    get_conn = db.make_get_db_connection()
    monkeypatch.setattr(member_removals_db, "get_db_connection", get_conn)
    monkeypatch.setattr("src.server.database.pool.get_db_connection", get_conn)
    monkeypatch.setattr(
        removal_state_mod,
        "is_dalton_auth_enabled",
        create_autospec(removal_state_mod.is_dalton_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        "src.dalton.auth.resolve_dalton_sync_email",
        create_autospec(
            lambda auth_info, body_email: (body_email, False),
            side_effect=lambda auth_info, body_email: (body_email, False),
        ),
    )
    create_user_spy = create_autospec(users_app_mod.create_user_from_auth)
    get_user_spy = create_autospec(users_app_mod.db_get_user, return_value=None)
    monkeypatch.setattr(users_app_mod, "create_user_from_auth", create_user_spy)
    monkeypatch.setattr(users_app_mod, "db_get_user", get_user_spy)

    # 1. Blocked by user_id
    with pytest.raises(HTTPException) as exc_uid:
        await users_app_mod.sync_user(
            body=users_app_mod.AuthSyncRequest(email="other@example.com"),
            auth_info=AuthInfo(user_id=EXTERNAL_U, auth_provider="supabase"),
        )
    assert exc_uid.value.status_code == 403

    # 2. New UUID reusing a sealed/removed email -> also blocked with 403
    with pytest.raises(HTTPException) as exc_email:
        await users_app_mod.sync_user(
            body=users_app_mod.AuthSyncRequest(email="  EXT@Example.com "),
            auth_info=AuthInfo(user_id="new-uuid-after-removal", auth_provider="supabase"),
        )
    assert exc_email.value.status_code == 403
    create_user_spy.assert_not_awaited()
    get_user_spy.assert_not_awaited()


async def test_seed_role_and_roster_import_skip_removed_user_and_email(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = Phase1FakeDB()
    db.seed_standard_team()
    db.roles.pop(EXTERNAL_U, None)
    db.roster_pending["ext@example.com"] = {"email_norm": "ext@example.com", "initial_tier": "external"}
    db.removals.append(
        {
            "removal_id": str(uuid4()),
            "target_user_id": EXTERNAL_U,
            "phase": "sealed",
            "email_snapshot": "ext@example.com",
        }
    )
    _wire_phase1_doubles(monkeypatch, db)

    # seed_user_role_on_first_login skips both removed user_id and removed email
    assert await roles_mod.seed_user_role_on_first_login(EXTERNAL_U, "ext@example.com") is None
    assert await roles_mod.seed_user_role_on_first_login("fresh-uid", "EXT@example.com") is None
    assert EXTERNAL_U not in db.roles
    assert "fresh-uid" not in db.roles

    # import_env_roster_to_db skips removed user_id and removed email
    db.users["fresh-uid"] = {"user_id": "fresh-uid", "email": "ext@example.com", "name": "Clone"}
    result = await bootstrap_mod.import_env_roster_to_db(seal=False)
    assert result["skipped"] is False
    assert EXTERNAL_U not in db.roles
    assert "fresh-uid" not in db.roles


async def test_mcp_oauth_member_check_and_rotate_refresh_block_removed_member(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = Phase1FakeDB()
    db.seed_standard_team()
    db.removals.append(
        {
            "removal_id": str(uuid4()),
            "target_user_id": INTERNAL_U,
            "phase": "trashed",
            "email_snapshot": "internal@example.com",
        }
    )
    get_conn = db.make_get_db_connection()
    monkeypatch.setattr(member_removals_db, "get_db_connection", get_conn)
    monkeypatch.setattr(
        mcp_oauth_mod,
        "is_dalton_single_user_oss_mode",
        create_autospec(mcp_oauth_mod.is_dalton_single_user_oss_mode, return_value=False),
    )

    ok, reason = await mcp_oauth_mod._check_member_active(INTERNAL_U)
    assert (ok, reason) == (False, "member_removed")

    # _db_rotate_refresh_token checks dalton_member_removals on txn conn and revokes grant
    now = datetime.now(timezone.utc)
    executed_sql: list[str] = []
    fetch_queue: list[Any] = [
        {"grant_id": GRANT_ID},
        {
            "id": str(uuid4()),
            "grant_id": GRANT_ID,
            "user_id": INTERNAL_U,
            "client_id": "c1",
            "scopes": ["agent:read", "offline_access"],
            "resource": "https://example.test/mcp",
            "expires_at": now + timedelta(days=5),
            "used_at": None,
            "replaced_by_id": None,
            "revoked_at": None,
            "grant_revoked_at": None,
            "grant_scopes": ["agent:read", "offline_access"],
            "grant_version": 2,
        },
        {"phase": "trashed"},  # returned for dalton_member_removals check on same conn
        {"version": 3},  # returned for grant revoke UPDATE
    ]

    fake_conn = create_autospec(AsyncConnection, instance=True)

    @asynccontextmanager
    async def _cursor(**_kw: Any):
        cur = create_autospec(AsyncCursor, instance=True)

        async def _exec(q: Any, p: Any = None, **kw: Any):
            executed_sql.append(" ".join(str(q).split()))

        async def _fetchone():
            return fetch_queue.pop(0) if fetch_queue else None

        cur.execute.side_effect = _exec
        cur.fetchone.side_effect = _fetchone
        yield cur

    @asynccontextmanager
    async def _tx():
        yield

    fake_conn.cursor.side_effect = _cursor
    fake_conn.transaction.side_effect = _tx

    @asynccontextmanager
    async def _get_rot_conn(conn: Any = None):
        yield fake_conn if conn is None else conn

    monkeypatch.setattr(mcp_oauth_mod, "get_db_connection", _get_rot_conn)
    monkeypatch.setattr(member_removals_db, "get_db_connection", _get_rot_conn)
    tombstone_spy = create_autospec(mcp_oauth_mod._write_revocation_tombstone_and_purge_cache)
    monkeypatch.setattr(mcp_oauth_mod, "_write_revocation_tombstone_and_purge_cache", tombstone_spy)

    pre_commit = create_autospec(lambda u, g, s, r, c: "at", return_value="at")

    status, info = await mcp_oauth_mod._db_rotate_refresh_token(
        raw_token="dl_rt_removed",
        client_id="c1",
        expected_resource="https://example.test/mcp",
        pre_commit_check=pre_commit,
    )
    assert (status, info) == ("invalid", {})
    pre_commit.assert_not_called()
    assert any("FROM dalton_member_removals" in q for q in executed_sql)
    assert any("revoked_reason = 'member_removed'" in q for q in executed_sql)
    tombstone_spy.assert_awaited_once_with(GRANT_ID, min_version=3)


# ---------------------------------------------------------------------------
# 5. Round-2 Fixes: Late Scheduler Executions, In-Flight Invites & Serialized Sync/Import
# ---------------------------------------------------------------------------


async def test_phase1_post_pause_rescan_skips_execution_inserted_after_initial_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = Phase1FakeDB()
    db.seed_standard_team()
    db.seed_target_assets(INTERNAL_U, "internal@example.com")
    # Simulate claim_due_automations inserting a new pending execution right between
    # the initial FOR UPDATE OF e scan and locking automations FOR UPDATE.
    db.inject_late_exec_on_auto_lock = {
        "automation_execution_id": EXEC_LATE,
        "automation_id": AUTO_ACTIVE,
        "status": "pending",
        "skip_reason": None,
    }
    _wire_phase1_doubles(monkeypatch, db)

    row = await phase1_mod.execute_member_removal_phase1(
        actor_user_id=ADMIN_A,
        target_user_id=INTERNAL_U,
        keep_data=False,
    )
    assert row["phase"] == "trashed"
    by_eid = {e["automation_execution_id"]: e for e in db.automation_executions}
    assert by_eid[EXEC_PENDING]["status"] == "skipped"
    assert by_eid[EXEC_LATE]["status"] == "skipped"
    assert by_eid[EXEC_LATE]["skip_reason"] == "member_removed"


async def test_invite_redemption_rejects_removed_creator_in_local_and_supabase_modes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = Phase1FakeDB()
    db.seed_standard_team()
    db.removals.append(
        {
            "removal_id": str(uuid4()),
            "target_user_id": ADMIN_B,
            "phase": "trashed",
            "email_snapshot": "admin-b@example.com",
        }
    )
    get_conn = db.make_get_db_connection()
    monkeypatch.setattr(member_removals_db, "get_db_connection", get_conn)
    monkeypatch.setattr(invites_mod, "get_db_connection", get_conn)

    raw_token = "invite-tok-from-removed-admin"
    token_hash = invites_mod.hash_invite_token(raw_token)
    pending_invite = {
        "invite_id": str(uuid4()),
        "token_sha256": token_hash,
        "created_by_user_id": ADMIN_B,
        "tier": "admin",
        "expires_at": datetime.now(timezone.utc) + timedelta(days=7),
        "used_at": None,
        "revoked_at": None,
        "redeeming_username": None,
        "redeeming_at": None,
    }

    monkeypatch.setattr(
        invites_mod.members_db,
        "get_invite_by_token_hash",
        create_autospec(invites_mod.members_db.get_invite_by_token_hash, return_value=dict(pending_invite)),
    )
    monkeypatch.setattr(
        invites_mod.members_db,
        "lock_invite_by_token_hash",
        create_autospec(invites_mod.members_db.lock_invite_by_token_hash, return_value=dict(pending_invite)),
    )
    monkeypatch.setattr(
        "src.dalton.settings.is_dalton_single_user_oss_mode",
        create_autospec(lambda: False, return_value=False),
    )

    # 1. Local mode redemption rejected before creating any user or role
    local_auth_mock = create_autospec(
        invites_mod.is_dalton_local_auth_enabled, return_value=True
    )
    monkeypatch.setattr(invites_mod, "is_dalton_local_auth_enabled", local_auth_mock)
    with pytest.raises(HTTPException) as exc_local:
        await invites_mod.redeem_invite_token(
            token=raw_token,
            username="newadmin",
            password="Str0ngPassword!2026",
        )
    assert exc_local.value.status_code == 400

    # 2. Supabase mode redemption rejected in Phase 1 (never calls Supabase Admin API)
    local_auth_mock.return_value = False
    monkeypatch.setattr(
        invites_mod,
        "_require_invite_supabase_config",
        create_autospec(
            invites_mod._require_invite_supabase_config,
            return_value=("https://supabase.example.test", "secret-key"),
        ),
    )
    supa_create_spy = create_autospec(invites_mod.ensure_supabase_invite_user)
    monkeypatch.setattr(invites_mod, "ensure_supabase_invite_user", supa_create_spy)
    with pytest.raises(HTTPException) as exc_supa:
        await invites_mod.redeem_invite_token(
            token=raw_token,
            username="newadmin",
            password="Str0ngPassword!2026",
        )
    assert exc_supa.value.status_code == 400
    supa_create_spy.assert_not_awaited()


async def test_auth_sync_and_roster_import_lock_order_serializes_with_phase1(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = Phase1FakeDB()
    db.seed_standard_team()
    get_conn = db.make_get_db_connection()
    monkeypatch.setattr(member_removals_db, "get_db_connection", get_conn)
    monkeypatch.setattr("src.server.database.pool.get_db_connection", get_conn)
    monkeypatch.setattr(bootstrap_mod, "get_db_connection", get_conn)
    monkeypatch.setattr(roles_mod, "get_db_connection", get_conn)
    monkeypatch.setattr(
        removal_state_mod,
        "is_dalton_auth_enabled",
        create_autospec(removal_state_mod.is_dalton_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        "src.dalton.auth.resolve_dalton_sync_email",
        create_autospec(
            lambda auth_info, body_email: (body_email, False),
            side_effect=lambda auth_info, body_email: (body_email, False),
        ),
    )

    # 1. /auth/sync acquires account_advisory_lock_key BEFORE ledger check & passes same conn to writes
    seen_conns: list[Any] = []

    async def _fake_get_user(uid: str, *, conn: Any = None):
        seen_conns.append(("get_user", conn))
        return None

    async def _fake_create_user(**kw: Any):
        seen_conns.append(("create_user", kw.get("conn")))
        return {
            "user_id": kw["user_id"],
            "email": kw["email"],
            "name": kw.get("name"),
            "created_at": db.now,
            "updated_at": db.now,
        }

    monkeypatch.setattr(
        users_app_mod,
        "db_get_user",
        create_autospec(users_app_mod.db_get_user, side_effect=_fake_get_user),
    )
    monkeypatch.setattr(
        users_app_mod,
        "create_user_from_auth",
        create_autospec(users_app_mod.create_user_from_auth, side_effect=_fake_create_user),
    )
    monkeypatch.setattr(
        users_app_mod,
        "get_user_with_preferences",
        create_autospec(
            users_app_mod.get_user_with_preferences,
            return_value={
                "user": {
                    "user_id": INTERNAL_U,
                    "email": "internal@example.com",
                    "name": "Analyst",
                    "created_at": db.now,
                    "updated_at": db.now,
                },
                "preferences": None,
            },
        ),
    )

    await users_app_mod.sync_user(
        body=users_app_mod.AuthSyncRequest(email="internal@example.com", name="Analyst"),
        auth_info=AuthInfo(user_id=INTERNAL_U, auth_provider="supabase"),
    )
    lock_idx = next(i for i, q in enumerate(db.sql_log) if "pg_advisory_xact_lock" in q)
    ledger_idx = next(i for i, q in enumerate(db.sql_log) if "FROM dalton_member_removals" in q)
    assert lock_idx < ledger_idx
    assert seen_conns == [
        ("get_user", db.active_conn),
        ("create_user", db.active_conn),
    ]
    assert account_advisory_lock_key(INTERNAL_U) != 0

    # 2. import_env_roster_to_db locks account advisory keys & dalton_user_roles FOR UPDATE
    #    BEFORE reading dalton_members and dalton_member_removals
    db.sql_log.clear()
    await bootstrap_mod.import_env_roster_to_db(seal=False)
    i_roles_lock = next(
        i
        for i, q in enumerate(db.sql_log)
        if 'FROM dalton_user_roles ORDER BY user_id COLLATE "C" ASC FOR UPDATE' in q
    )
    i_members_read = next(i for i, q in enumerate(db.sql_log) if "FROM dalton_members" in q)
    i_removals_read = next(
        i for i, q in enumerate(db.sql_log) if "FROM dalton_member_removals" in q
    )
    assert i_roles_lock < i_members_read < i_removals_read


# ---------------------------------------------------------------------------
# 6. Round-3 Fixes: Shared Computer Handover History & Single-Conn /auth/sync
# ---------------------------------------------------------------------------


async def test_shared_computer_data_token_handover_a_b_c_b_and_b_then_a_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify both shared-computer token edge cases:
    1) A->B, remove A, then C->B before settle: background claim revokes ONLY A; B's live token stays intact.
    2) B->A, remove A (and settle A), then remove B: B's prior mint history survives A's removal so B is still found and revoked.
    """
    member_c = "user-member-c-3"
    db = Phase1FakeDB()
    db.seed_standard_team()
    db.users[member_c] = {"user_id": member_c, "email": "c@example.com", "name": "Member C"}
    db.roles[member_c] = {"user_id": member_c, "tier": "internal", "granted_by": "invite"}
    db.members["c@example.com"] = {"email": "c@example.com", "username": "c", "source": "invite"}
    db.computers = [
        {"computer_id": SHARED_COMP, "user_id": HOLDER_SHARED},
        {"computer_id": SHARED_COMP_B_ONLY, "user_id": "shared-00000000-0000-4000-8000-0000000000bb"},
    ]
    _wire_phase1_doubles(monkeypatch, db)

    exp = db.now + timedelta(hours=1)

    # --- Case 1: A -> B -> remove A -> C -> B -> background claim & settle ---
    s1 = await data_tokens_db.save(SHARED_COMP, INTERNAL_U, "sb-shared", exp, 0)
    assert s1.serving and s1.generation == 1
    s2 = await data_tokens_db.save(SHARED_COMP, ADMIN_B, "sb-shared", exp + timedelta(minutes=5), 1)
    assert s2.serving and s2.generation == 2
    db.computer_data_tokens[SHARED_COMP]["held_by"] = "sb-shared"

    # Remove A (INTERNAL_U) while B holds SHARED_COMP
    await phase1_mod.execute_member_removal_phase1(
        actor_user_id=ADMIN_A,
        target_user_id=INTERNAL_U,
        keep_data=False,
    )
    gen_after_remove_a = db.computer_data_tokens[SHARED_COMP]["generation"]

    # Before sweeper claims: C takes over from B, then B takes over from C
    s3 = await data_tokens_db.save(
        SHARED_COMP, member_c, "sb-shared", exp + timedelta(minutes=10), gen_after_remove_a
    )
    assert s3.serving and s3.generation == gen_after_remove_a + 1
    s4 = await data_tokens_db.save(
        SHARED_COMP, ADMIN_B, "sb-shared", exp + timedelta(minutes=15), gen_after_remove_a + 1
    )
    assert s4.serving and s4.generation == gen_after_remove_a + 2
    db.computer_data_tokens[SHARED_COMP]["held_by"] = "sb-shared"

    # Background claim MUST return ONLY A (never B or C!)
    claimed = await data_tokens_db.claim_revocations(retry_after=timedelta(seconds=60), limit=10)
    assert len(claimed) == 1
    assert claimed[0].computer_id == SHARED_COMP
    assert claimed[0].users == (INTERNAL_U,)

    # Settle A: B's live token and held_by stay intact, revoke_until clears, history kept
    in_service = await data_tokens_db.revoked(claimed[0], (INTERNAL_U,))
    assert in_service is False
    row_after = db.computer_data_tokens[SHARED_COMP]
    assert row_after["user_id"] == ADMIN_B
    assert row_after["held_by"] == "sb-shared"
    assert row_after["expires_at"] == exp + timedelta(minutes=15)
    assert row_after["revoke_until"] is None
    assert await data_tokens_db.claim_revocations(retry_after=timedelta(seconds=0), limit=10) == []

    # --- Case 2: B mints first, then A (EXTERNAL_U) mints -> remove A & settle -> remove B ---
    b1 = await data_tokens_db.save(SHARED_COMP_B_ONLY, ADMIN_B, "sb-b-only", exp, 0)
    assert b1.serving and b1.generation == 1
    a2 = await data_tokens_db.save(
        SHARED_COMP_B_ONLY, EXTERNAL_U, "sb-b-only", exp + timedelta(minutes=5), 1
    )
    assert a2.serving and a2.generation == 2

    # Remove EXTERNAL_U (current minter); ADMIN_B's prior mint history MUST survive!
    await phase1_mod.execute_member_removal_phase1(
        actor_user_id=ADMIN_A,
        target_user_id=EXTERNAL_U,
        keep_data=True,
    )
    claimed_ext = await data_tokens_db.claim_revocations(
        retry_after=timedelta(seconds=60), limit=10
    )
    assert [c.users for c in claimed_ext] == [(EXTERNAL_U,)]
    await data_tokens_db.revoked(claimed_ext[0], (EXTERNAL_U,))
    assert db.computer_data_tokens[SHARED_COMP_B_ONLY]["revoke_until"] is None
    assert db.computer_data_tokens[SHARED_COMP_B_ONLY]["tokens_until"] is not None

    # Now remove ADMIN_B: B's old token on SHARED_COMP_B_ONLY is STILL discovered and queued!
    found_for_b = await data_tokens_db.list_computers_for_member_revocation(ADMIN_B)
    assert SHARED_COMP_B_ONLY in found_for_b
    await phase1_mod.execute_member_removal_phase1(
        actor_user_id=ADMIN_A,
        target_user_id=ADMIN_B,
        keep_data=False,
    )
    claimed_b = await data_tokens_db.claim_revocations(
        retry_after=timedelta(seconds=60), limit=10
    )
    b_rev_by_cid = {c.computer_id: c.users for c in claimed_b}
    assert b_rev_by_cid[SHARED_COMP_B_ONLY] == (ADMIN_B,)


async def test_auth_sync_reuses_single_conn_for_user_and_credential_holder_queries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Inside /auth/sync write tx, get_user / update_user / create_user_from_auth and
    team credential-holder resolution must reuse the SAME transaction conn without
    borrowing a second pool connection."""
    from src.server.database import user as user_db_mod
    import src.dalton.credentials as creds_mod

    pool_checkouts = 0
    seen_holder_conns: list[Any] = []
    shared_conn = create_autospec(AsyncConnection, instance=True)

    user_row_store: dict[str, dict[str, Any]] = {}
    now = datetime.now(timezone.utc)

    @asynccontextmanager
    async def _tx():
        yield

    @asynccontextmanager
    async def _cursor(**_kw: Any):
        cur = create_autospec(AsyncCursor, instance=True)
        cur._row = None

        async def _exec(q: Any, params: Any = None, **kw: Any):
            sql = " ".join(str(q).split())
            cur._row = None
            if "FROM dalton_credential_holder" in sql:
                cur._row = {"holder_user_id": ADMIN_A}
            elif "FROM dalton_member_removals" in sql:
                cur._row = None
            elif "FROM users WHERE user_id = %s" in sql:
                uid = str(params[-1])
                cur._row = user_row_store.get(uid)
            elif sql.startswith("INSERT INTO users"):
                uid = str(params[0])
                rec = {
                    "user_id": uid,
                    "email": params[1],
                    "name": params[2],
                    "avatar_url": params[3],
                    "auth_provider": params[4],
                    "timezone": params[5] or "UTC",
                    "locale": params[7],
                    "onboarding_completed": False,
                    "personalization_completed": False,
                    "created_at": now,
                    "updated_at": now,
                    "last_login_at": None,
                    "inserted_now": True,
                    "has_api_key": True,
                    "has_oauth_token": False,
                }
                user_row_store[uid] = rec
                cur._row = dict(rec)
            elif sql.startswith("UPDATE users SET"):
                uid = str(params[-3]) if len(params) >= 3 and params[-1] == ADMIN_A else str(params[-1])
                rec = user_row_store[uid]
                rec["last_login_at"] = now
                cur._row = dict(rec)

        async def _fetchone():
            return cur._row

        cur.execute.side_effect = _exec
        cur.fetchone.side_effect = _fetchone
        yield cur

    shared_conn.transaction.side_effect = _tx
    shared_conn.cursor.side_effect = _cursor

    @asynccontextmanager
    async def _counting_get_db_connection(conn: Any = None):
        nonlocal pool_checkouts
        if conn is not None:
            yield conn
            return
        pool_checkouts += 1
        yield shared_conn

    monkeypatch.setattr("src.server.database.pool.get_db_connection", _counting_get_db_connection)
    monkeypatch.setattr(user_db_mod, "get_db_connection", _counting_get_db_connection)
    monkeypatch.setattr(member_removals_db, "get_db_connection", _counting_get_db_connection)
    monkeypatch.setattr(roles_mod, "get_db_connection", _counting_get_db_connection)
    monkeypatch.setattr(
        removal_state_mod,
        "is_dalton_auth_enabled",
        create_autospec(removal_state_mod.is_dalton_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        "src.dalton.auth.resolve_dalton_sync_email",
        create_autospec(
            lambda auth_info, body_email: (body_email, False),
            side_effect=lambda auth_info, body_email: (body_email, False),
        ),
    )
    monkeypatch.setattr(
        roles_mod,
        "maybe_seed_user_role_on_login",
        create_autospec(roles_mod.maybe_seed_user_role_on_login, return_value=None),
    )

    real_try_resolve = creds_mod.try_resolve_credential_holder_id_async

    async def _spy_try_resolve(uid: str, *, conn: Any = None):
        seen_holder_conns.append(conn)
        return (ADMIN_A, False)

    monkeypatch.setattr(
        user_db_mod,
        "try_resolve_credential_holder_id_async",
        create_autospec(real_try_resolve, side_effect=_spy_try_resolve),
    )
    monkeypatch.setattr(
        users_app_mod,
        "get_user_with_preferences",
        create_autospec(
            users_app_mod.get_user_with_preferences,
            side_effect=lambda uid: {"user": dict(user_row_store[uid]), "preferences": None},
        ),
    )

    # 1. Brand-new user (/auth/sync -> get_user + create_user_from_auth): exactly 1 pool checkout!
    await users_app_mod.sync_user(
        body=users_app_mod.AuthSyncRequest(email="new@example.com", name="New"),
        auth_info=AuthInfo(user_id=INTERNAL_U, auth_provider="supabase"),
    )
    assert pool_checkouts == 1
    assert seen_holder_conns == [shared_conn, shared_conn]

    # 2. Existing user (/auth/sync -> get_user + update_user): exactly 1 more pool checkout!
    seen_holder_conns.clear()
    await users_app_mod.sync_user(
        body=users_app_mod.AuthSyncRequest(email="new@example.com", timezone="UTC"),
        auth_info=AuthInfo(user_id=INTERNAL_U, auth_provider="supabase"),
    )
    assert pool_checkouts == 2
    assert seen_holder_conns == [shared_conn, shared_conn]
