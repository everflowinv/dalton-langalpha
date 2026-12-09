"""Unit tests for Lane 245 Step 2b: runtime stop, Supabase admin client, coverage unbind, START fence, and MemberRemovalWorker.

Covers all Step 2b & Round 3 review requirements:
1. Decoupled independent todos (coverage_unbind, supabase_sync, runtime_stop,
   data_tokens, and non-blocking integration inspection): any single todo failure
   records independent per-todo backoff in ``summary_json['todo_state']`` and
   never blocks other todos (especially Supabase ban and coverage unbind);
   third-party OAuth remote revocations stay owned by ``run_integration_revoke_retry_loop``.
2. Common START boundary recheck (in-tx ``tl_db.start_run`` + post-commit fence
   in ``RunCoordinator.start_run`` + ``AutomationExecutor`` preserving
   ``AccountSuspended`` as ``Outcome.SUSPENDED``).
3. Durable quiescence verification in ``stop_removed_member_work``: running
   commands awaiting ``CommandWatcher`` and computers in ``stopping`` (reconciled
   via ``reconcile_stopping_computer``) keep ``runtime_stopped`` incomplete until
   durable PostgreSQL state confirms zero active work.
4. ``preview_capabilities.revoke()`` returns ``bool``; Redis failure keeps
   ``runtime_stopped`` incomplete for retry.
5. Failure writeback ``record_member_removal_failure`` requires an active
   unexpired lease (``lease_expires_at > clock_timestamp()``) even before a new
   worker reclaims.
6. Routine-path overhead removed: ``post_notification_turn`` checks the ledger
   exactly once on first POST; ``claim_next_member_removal`` drops the
   ``OR step = 'pending_ops'`` fallback branch.

All test doubles use ``unittest.mock.create_autospec``.
"""

from __future__ import annotations

import asyncio
import copy
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec
from uuid import uuid4

import aiohttp
import httpx
import pytest
from psycopg import AsyncConnection, AsyncCursor

import src.dalton.auth.supabase_admin as supabase_admin_mod
import src.dalton.database.coverage_units as coverage_units_db
import src.dalton.database.member_purge_sql as purge_sql_db
import src.dalton.database.member_removals as member_removals_db
import src.dalton.database.user_integrations as user_integrations_db
import src.dalton.services.integration_revoke as integration_revoke_mod
import src.dalton.services.member_removal_worker as worker_mod
import src.dalton.services.member_runtime_stop as runtime_stop_mod
import src.dalton.services.member_transfer as member_transfer
import src.server.database.automation_executions as exec_db
import src.server.database.computer as computer_db
import src.server.database.runs.command_runs as command_runs_db
import src.server.database.runs.lifecycle as runs_lifecycle_db
import src.server.database.runs.subagent_runs as subagent_runs_db
import src.server.services.account as account_mod
import src.server.services.automation_executor as auto_exec_mod
import src.server.services.cancel_dispatch as cancel_dispatch_mod
import src.server.services.computer_manager as computer_manager_mod
import src.server.services.data_tokens as data_tokens_mod
import src.server.services.preview_capabilities as preview_caps_mod
import src.server.services.report_back.notify_turn as notify_turn_mod
from src.dalton.auth.supabase_admin import (
    SUPABASE_BAN_DURATION,
    SUPABASE_UNBAN_DURATION,
    SupabaseAdminConfigError,
    SupabaseAdminError,
    ban_supabase_user,
    delete_supabase_user,
    unban_supabase_user,
)
from src.dalton.database.user_integrations import (
    LocalPurgeStatus,
    PurgeLedgerRow,
    RemoteRevokeStatus,
)
from src.dalton.services.member_removal_worker import (
    MemberRemovalWorker,
    compute_removal_backoff_seconds,
)
from src.dalton.services.member_runtime_stop import (
    RuntimeStopReport,
    is_notification_turn_blocked_by_member_removal,
    refuse_automation_if_member_removed,
    refuse_run_start_if_member_removed_tx,
    stop_removed_member_work,
)
from src.server.models.computer import ComputerStatus
from src.server.services.account import AccountSuspended, Standing
from src.server.services.automation_outcomes import Outcome

pytestmark = [pytest.mark.asyncio, pytest.mark.real_member_removal_ledger]

ADMIN_UID = "11111111-aaaa-4111-8111-111111111111"
TARGET_UID = "22222222-bbbb-4222-8222-222222222222"
OTHER_UID = "33333333-cccc-4333-8333-333333333333"
WS_COMP = "aaaaaaaa-1111-4111-8111-111111111111"
WS_SECTOR = "aaaaaaaa-2222-4222-8222-222222222222"
WS_OTHER = "aaaaaaaa-3333-4333-8333-333333333333"
UNIT_COMP = "bbbbbbbb-1111-4111-8111-111111111111"
UNIT_SECTOR = "bbbbbbbb-2222-4222-8222-222222222222"
UNIT_UNBOUND = "bbbbbbbb-3333-4333-8333-333333333333"
UNIT_OTHER = "bbbbbbbb-4444-4444-8444-444444444444"
COMP_1 = "cccccccc-1111-4111-8111-111111111111"
COMP_2 = "cccccccc-2222-4222-8222-222222222222"
THREAD_1 = "dddddddd-1111-4111-8111-111111111111"
RUN_1 = "eeeeeeee-1111-4111-8111-111111111111"
TASK_1 = "ffffffff-1111-4111-8111-111111111111"
TASK_RUN_1 = "ffffffff-2222-4222-8222-222222222222"


# ---------------------------------------------------------------------------
# In-memory transactional fake DB built with create_autospec
# ---------------------------------------------------------------------------


class WorkerFakeDB:
    """In-memory PostgreSQL fake supporting rollback, coverage units, and live-lease fencing."""

    def __init__(self) -> None:
        self.now = datetime(2026, 12, 6, 15, 0, 0, tzinfo=timezone.utc)
        self.removals: dict[str, dict[str, Any]] = {}
        self.workspaces: dict[str, dict[str, Any]] = {}
        self.coverage_units: dict[str, dict[str, Any]] = {}
        self.sector_members: list[dict[str, Any]] = []
        self.data_tokens: list[dict[str, Any]] = []
        self.advisory_locks: list[str] = []
        self.sql_log: list[str] = []
        self.on_before_commit_todo: Any = None

    def add_removal(
        self,
        *,
        removal_id: str | None = None,
        target_user_id: str = TARGET_UID,
        actor_user_id: str = ADMIN_UID,
        mode: str = "trash_30d",
        phase: str = "trashed",
        step: str = "pending_ops",
        previous_tier: str = "internal",
        email_snapshot: str = "target@example.com",
        runtime_stopped: bool = False,
        supabase_synced: bool = False,
        coverage_unbound: bool = False,
        coverage_restored: bool = True,
        attempt_gen: int = 0,
        lease_owner: str | None = None,
        lease_expires_at: datetime | None = None,
        attempt_count: int = 0,
        next_retry_at: datetime | None = None,
        last_error: str | None = None,
        summary_json: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        rid = removal_id or str(uuid4())
        row: dict[str, Any] = {
            "removal_id": rid,
            "target_user_id": target_user_id,
            "actor_user_id": actor_user_id,
            "mode": mode,
            "phase": phase,
            "step": step,
            "previous_tier": previous_tier,
            "email_snapshot": email_snapshot,
            "name_snapshot": "Target User",
            "removed_at": self.now,
            "purge_after": self.now + timedelta(days=30) if mode == "trash_30d" else None,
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
            "last_error": last_error,
            "automation_snapshot": [],
            "summary_json": dict(summary_json or {}),
            "updated_at": self.now,
        }
        self.removals[rid] = row
        return copy.deepcopy(row)

    def _snapshot(self) -> dict[str, Any]:
        return {
            "removals": copy.deepcopy(self.removals),
            "workspaces": copy.deepcopy(self.workspaces),
            "coverage_units": copy.deepcopy(self.coverage_units),
            "sector_members": copy.deepcopy(self.sector_members),
            "data_tokens": copy.deepcopy(self.data_tokens),
        }

    def _restore(self, snap: dict[str, Any]) -> None:
        self.removals = snap["removals"]
        self.workspaces = snap["workspaces"]
        self.coverage_units = snap["coverage_units"]
        self.sector_members = snap["sector_members"]
        self.data_tokens = snap["data_tokens"]

    def make_connection(self) -> Any:
        db = self
        conn = create_autospec(AsyncConnection, instance=True)

        @asynccontextmanager
        async def _tx():
            snap = db._snapshot()
            try:
                yield
            except BaseException:
                db._restore(snap)
                raise

        async def _execute_sql(sql: str, params: Any = None) -> list[dict[str, Any]]:
            norm = " ".join(str(sql).split())
            db.sql_log.append(norm)
            low = norm.lower()

            if low.startswith("set local lock_timeout"):
                return []

            if "pg_advisory_xact_lock" in low:
                arg = params[0] if isinstance(params, (tuple, list)) and params else ""
                if "dalton_supabase_sync:" in low:
                    db.advisory_locks.append(f"dalton_supabase_sync:{arg}")
                else:
                    db.advisory_locks.append(str(arg))
                return [{"pg_advisory_xact_lock": None}]

            # Claim expired trashed row for 30d purge (Step 2d)
            if (
                low.startswith("update dalton_member_removals")
                and "set phase = 'purging'" in low
                and "step = 'purge_prepare'" in low
            ):
                assert isinstance(params, dict)
                cands = [
                    r
                    for r in db.removals.values()
                    if r["phase"] == "trashed"
                    and r["mode"] == "trash_30d"
                    and r["purge_after"] is not None
                    and r["purge_after"] <= db.now
                ]
                cands.sort(key=lambda r: (r["purge_after"], r["removal_id"]))
                if not cands:
                    return []
                target = cands[0]
                target["phase"] = "purging"
                target["step"] = "purge_prepare"
                target["attempt_gen"] += 1
                target["lease_owner"] = str(params["worker_id"])
                target["lease_expires_at"] = db.now + timedelta(
                    seconds=int(params["lease_seconds"])
                )
                target["updated_at"] = db.now
                return [copy.deepcopy(target)]

            # Claim due purging row (Step 2d)
            if (
                low.startswith("update dalton_member_removals")
                and "where phase = 'purging'" in low
                and "mode = 'trash_30d'" in low
            ):
                assert isinstance(params, dict)
                cands = [
                    r
                    for r in db.removals.values()
                    if r["phase"] == "purging"
                    and r["mode"] == "trash_30d"
                    and r["next_retry_at"] <= db.now
                    and (
                        r["lease_expires_at"] is None
                        or r["lease_expires_at"] <= db.now
                    )
                ]
                cands.sort(key=lambda r: (r["next_retry_at"], r["removal_id"]))
                if not cands:
                    return []
                target = cands[0]
                target["attempt_gen"] += 1
                target["lease_owner"] = str(params["worker_id"])
                target["lease_expires_at"] = db.now + timedelta(
                    seconds=int(params["lease_seconds"])
                )
                target["updated_at"] = db.now
                return [copy.deepcopy(target)]

            # Claim next member removal (strictly index-aligned; NO step='pending_ops' fallback)
            if low.startswith("update dalton_member_removals") and "attempt_gen = attempt_gen + 1" in low:
                assert isinstance(params, dict)
                supported_modes = set(params["supported_modes"])
                supported_phases = set(params["supported_phases"])
                lease_s = int(params["lease_seconds"])
                worker_id = str(params["worker_id"])
                candidates = []
                for r in db.removals.values():
                    if not (
                        not r["runtime_stopped"]
                        or not r["supabase_synced"]
                        or not r["coverage_unbound"]
                        or not r["coverage_restored"]
                    ):
                        continue
                    if r["mode"] not in supported_modes or r["phase"] not in supported_phases:
                        continue
                    if not (
                        r["phase"] in ("sealed", "trashed")
                        or (
                            r["phase"] == "restored"
                            and (not r["supabase_synced"] or not r["coverage_restored"])
                        )
                    ):
                        continue
                    if r["next_retry_at"] > db.now:
                        continue
                    if r["lease_expires_at"] is not None and r["lease_expires_at"] > db.now:
                        continue
                    candidates.append(r)
                candidates.sort(key=lambda r: (r["next_retry_at"], r["removal_id"]))
                if not candidates:
                    return []
                target = candidates[0]
                target["attempt_gen"] += 1
                target["lease_owner"] = worker_id
                target["lease_expires_at"] = db.now + timedelta(seconds=lease_s)
                target["updated_at"] = db.now
                return [copy.deepcopy(target)]

            # Renew lease
            if (
                low.startswith("update dalton_member_removals")
                and "set lease_expires_at =" in low
                and "attempt_count" not in low
            ):
                assert isinstance(params, dict)
                r = db.removals.get(str(params["removal_id"]))
                if (
                    r is None
                    or int(r["attempt_gen"]) != int(params["expected_attempt_gen"])
                    or r["phase"] != params["expected_phase"]
                    or r["step"] != params["expected_step"]
                    or r["lease_expires_at"] is None
                    or r["lease_expires_at"] <= db.now
                ):
                    return []
                r["lease_expires_at"] = db.now + timedelta(seconds=int(params["lease_seconds"]))
                r["updated_at"] = db.now
                return [{"removal_id": r["removal_id"]}]

            # Commit todo progress
            if (
                low.startswith("update dalton_member_removals")
                and "set runtime_stopped = coalesce" in low
            ):
                assert isinstance(params, dict)
                if db.on_before_commit_todo is not None:
                    db.on_before_commit_todo(params)
                r = db.removals.get(str(params["removal_id"]))
                if (
                    r is None
                    or int(r["attempt_gen"]) != int(params["expected_attempt_gen"])
                    or r["phase"] != params["expected_phase"]
                    or r["step"] != params["expected_step"]
                    or r["lease_expires_at"] is None
                    or r["lease_expires_at"] <= db.now
                ):
                    return []
                if params["runtime_stopped"] is not None:
                    r["runtime_stopped"] = bool(params["runtime_stopped"])
                if params["coverage_unbound"] is not None:
                    r["coverage_unbound"] = bool(params["coverage_unbound"])
                if params.get("coverage_restored") is not None:
                    r["coverage_restored"] = bool(params["coverage_restored"])
                if params["supabase_synced"] is not None:
                    r["supabase_synced"] = bool(params["supabase_synced"])
                if params["summary_patch"] is not None:
                    patch_obj = getattr(params["summary_patch"], "obj", params["summary_patch"])
                    r["summary_json"] = {**dict(r.get("summary_json") or {}), **dict(patch_obj)}

                all_sealed_or_trashed_done = (
                    r["phase"] in ("sealed", "trashed")
                    and r["runtime_stopped"]
                    and r["coverage_unbound"]
                    and r["supabase_synced"]
                    and r["coverage_restored"]
                )
                restored_done = (
                    r["phase"] == "restored"
                    and r["supabase_synced"]
                    and r["coverage_restored"]
                )
                if all_sealed_or_trashed_done:
                    r["step"] = "done"
                    if r["settled_at"] is None:
                        r["settled_at"] = db.now
                if all_sealed_or_trashed_done or restored_done:
                    r["lease_owner"] = None
                    r["lease_expires_at"] = None
                    r["attempt_count"] = 0
                else:
                    r["lease_expires_at"] = db.now + timedelta(seconds=int(params["lease_seconds"]))
                r["last_error"] = None
                r["updated_at"] = db.now
                return [copy.deepcopy(r)]

            # Record failure/deferral (STRICT live-lease fence: lease_expires_at > clock_timestamp())
            if (
                low.startswith("update dalton_member_removals")
                and "set attempt_count = attempt_count +" in low
            ):
                assert isinstance(params, dict)
                r = db.removals.get(str(params["removal_id"]))
                if (
                    r is None
                    or int(r["attempt_gen"]) != int(params["expected_attempt_gen"])
                    or r["phase"] != params["expected_phase"]
                    or r["step"] != params["expected_step"]
                    or r["lease_expires_at"] is None
                    or r["lease_expires_at"] <= db.now
                ):
                    return []
                if params.get("increment_attempt", True):
                    r["attempt_count"] += 1
                if params.get("next_retry_at") is not None:
                    r["next_retry_at"] = params["next_retry_at"]
                else:
                    r["next_retry_at"] = db.now + timedelta(seconds=int(params["backoff_seconds"]))
                if params.get("error_message") is not None:
                    r["last_error"] = str(params["error_message"])
                if params.get("summary_patch") is not None:
                    patch_obj = getattr(params["summary_patch"], "obj", params["summary_patch"])
                    r["summary_json"] = {**dict(r.get("summary_json") or {}), **dict(patch_obj)}
                r["lease_owner"] = None
                r["lease_expires_at"] = None
                r["updated_at"] = db.now
                return [copy.deepcopy(r)]

            # Plain SELECT from dalton_member_removals (freshness check under advisory lock)
            if "from dalton_member_removals" in low and "where removal_id = %s::uuid" in low:
                rid = str(params[0])
                r = db.removals.get(rid)
                if r is None:
                    return []
                out = copy.deepcopy(r)
                out["lease_live"] = bool(
                    r["lease_expires_at"] is not None and r["lease_expires_at"] > db.now
                )
                return [out]

            # Active phase lookup by target_user_id
            if "select phase from dalton_member_removals where target_user_id = %s" in low:
                uid = str(params[0])
                for r in db.removals.values():
                    if r["target_user_id"] == uid and r["phase"] in (
                        "transferring",
                        "sealed",
                        "trashed",
                        "purging",
                    ):
                        return [{"phase": r["phase"]}]
                return []

            # Coverage units SELECT FOR UPDATE
            if "from dalton_coverage_units u" in low and "for update of u" in low:
                tuid = str(params["target_uid"])
                rows = []
                for u in sorted(db.coverage_units.values(), key=lambda x: x["unit_id"]):
                    if u["status"] != "active":
                        continue
                    ws = db.workspaces.get(u["workspace_id"]) if u.get("workspace_id") else None
                    ws_owner = ws["user_id"] if ws else None
                    if (
                        u["owner_user_id"] == tuid
                        or u["lead_analyst_user_id"] == tuid
                        or ws_owner == tuid
                    ):
                        rows.append({**copy.deepcopy(u), "workspace_owner_id": ws_owner})
                return rows

            # Workspaces SELECT FOR UPDATE
            if "from workspaces w" in low and "for update" in low:
                ws_ids = set(params[0])
                matched = [
                    copy.deepcopy(w)
                    for wid, w in db.workspaces.items()
                    if wid in ws_ids
                ]
                matched.sort(key=lambda w: (w.get("created_at", db.now), w["workspace_id"]))
                return matched

            # Delete sector members
            if low.startswith("delete from dalton_sector_members"):
                unit_ids = set(params[0])
                db.sector_members = [
                    m for m in db.sector_members if m["sector_unit_id"] not in unit_ids
                ]
                return []

            # Update coverage unit
            if low.startswith("update dalton_coverage_units"):
                new_ws, new_owner, new_lead, unit_id = params
                assert new_owner is not None and str(new_owner).strip() != "", "owner_user_id NOT NULL violated"
                assert new_lead is not None and str(new_lead).strip() != "", "lead_analyst_user_id NOT NULL violated"
                u = db.coverage_units[str(unit_id)]
                if u["status"] == "active":
                    u["workspace_id"] = new_ws
                    u["owner_user_id"] = new_owner
                    u["lead_analyst_user_id"] = new_lead
                    u["updated_at"] = db.now
                return []

            # List owed data token revocations
            if "from computer_data_tokens" in low and "revoke_until > now()" in low:
                uid = str(params["uid"])
                out = [
                    copy.deepcopy(t)
                    for t in db.data_tokens
                    if t["revoke_until"] > db.now and uid in (t.get("revoke_users") or [])
                ]
                out.sort(key=lambda t: t["computer_id"])
                return out

            raise AssertionError(f"Unhandled SQL in WorkerFakeDB: {norm}")

        @asynccontextmanager
        async def _cursor(*, row_factory: Any = None):
            cur = create_autospec(AsyncCursor, instance=True)
            state: dict[str, Any] = {"rows": [], "idx": 0}

            async def _cur_execute(sql: str, params: Any = None):
                rows = await _execute_sql(sql, params)
                state["rows"] = rows
                state["idx"] = 0
                cur.rowcount = len(rows)

            async def _fetchone():
                if state["idx"] < len(state["rows"]):
                    row = state["rows"][state["idx"]]
                    state["idx"] += 1
                    return row
                return None

            async def _fetchall():
                rest = state["rows"][state["idx"] :]
                state["idx"] = len(state["rows"])
                return rest

            cur.execute.side_effect = _cur_execute
            cur.fetchone.side_effect = _fetchone
            cur.fetchall.side_effect = _fetchall
            yield cur

        async def _conn_execute(sql: str, params: Any = None):
            await _execute_sql(sql, params)

        conn.transaction.side_effect = _tx
        conn.cursor.side_effect = _cursor
        conn.execute.side_effect = _conn_execute
        return conn

    def patch_pools(self, monkeypatch: pytest.MonkeyPatch) -> None:
        @asynccontextmanager
        async def _get_conn(conn: Any = None):
            if conn is not None:
                yield conn
                return
            yield self.make_connection()

        monkeypatch.setattr(member_removals_db, "get_db_connection", _get_conn)
        monkeypatch.setattr(purge_sql_db, "get_db_connection", _get_conn)
        monkeypatch.setattr(coverage_units_db, "get_db_connection", _get_conn)
        monkeypatch.setattr(worker_mod, "get_db_connection", _get_conn)


# ---------------------------------------------------------------------------
# 1. Supabase Admin API client tests
# ---------------------------------------------------------------------------


async def test_supabase_admin_skips_in_local_and_oss_modes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In ``local`` and ``oss`` auth modes, ban/unban/delete must be no-ops with zero HTTP calls."""
    http_client = create_autospec(httpx.AsyncClient, instance=True)
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("SUPABASE_SECRET_KEY", raising=False)

    orig_get_auth_mode = supabase_admin_mod.get_dalton_auth_mode
    for mode in ("local", "oss"):
        monkeypatch.setattr(
            supabase_admin_mod,
            "get_dalton_auth_mode",
            create_autospec(orig_get_auth_mode, return_value=mode),
        )
        res_ban = await ban_supabase_user(TARGET_UID, client=http_client)
        res_unban = await unban_supabase_user(TARGET_UID, client=http_client)
        res_del = await delete_supabase_user(TARGET_UID, client=http_client)
        assert res_ban.status == "skipped" and res_ban.converged
        assert res_unban.status == "skipped" and res_unban.converged
        assert res_del.status == "skipped" and res_del.converged

    http_client.request.assert_not_called()


async def test_supabase_admin_ban_unban_delete_and_error_handling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In ``supabase`` mode, ban/unban/delete hit GoTrue Admin API and propagate retryable errors cleanly."""
    secret = "super-secret-service-role-key-do-not-leak"
    monkeypatch.setattr(
        supabase_admin_mod,
        "get_dalton_auth_mode",
        create_autospec(supabase_admin_mod.get_dalton_auth_mode, return_value="supabase"),
    )
    monkeypatch.setattr(
        supabase_admin_mod,
        "get_supabase_url",
        create_autospec(supabase_admin_mod.get_supabase_url, return_value="https://proj.supabase.co/"),
    )
    orig_get_secret_key = supabase_admin_mod.get_supabase_secret_key
    monkeypatch.setattr(
        supabase_admin_mod,
        "get_supabase_secret_key",
        create_autospec(orig_get_secret_key, return_value=secret),
    )

    calls: list[dict[str, Any]] = []
    http_client = create_autospec(httpx.AsyncClient, instance=True)

    async def _fake_request(method: str, url: str, **kwargs: Any) -> httpx.Response:
        calls.append({"method": method, "url": url, **kwargs})
        return httpx.Response(200, json={"id": TARGET_UID})

    http_client.request.side_effect = _fake_request

    r_ban = await ban_supabase_user(TARGET_UID, client=http_client)
    assert r_ban.status == "applied"
    assert calls[-1]["method"] == "PUT"
    assert calls[-1]["url"] == f"https://proj.supabase.co/auth/v1/admin/users/{TARGET_UID}"
    assert calls[-1]["json"] == {"ban_duration": SUPABASE_BAN_DURATION}
    assert calls[-1]["headers"]["apikey"] == secret
    assert calls[-1]["headers"]["Authorization"] == f"Bearer {secret}"

    r_unban = await unban_supabase_user(TARGET_UID, client=http_client)
    assert r_unban.status == "applied"
    assert calls[-1]["method"] == "PUT"
    assert calls[-1]["json"] == {"ban_duration": SUPABASE_UNBAN_DURATION}

    for code, expected_status in ((200, "applied"), (204, "applied"), (404, "not_found")):
        http_client.request.side_effect = None
        http_client.request.return_value = httpx.Response(code)
        r_del = await delete_supabase_user(TARGET_UID, client=http_client)
        assert r_del.status == expected_status and r_del.converged

    http_client.request.side_effect = httpx.ReadTimeout("timed out")
    with pytest.raises(SupabaseAdminError) as exc_info:
        await ban_supabase_user(TARGET_UID, client=http_client)
    assert exc_info.value.retryable is True
    assert secret not in str(exc_info.value)

    monkeypatch.setattr(
        supabase_admin_mod,
        "get_supabase_secret_key",
        create_autospec(orig_get_secret_key, return_value=""),
    )
    with pytest.raises(SupabaseAdminConfigError):
        await ban_supabase_user(TARGET_UID, client=http_client)


# ---------------------------------------------------------------------------
# 2. Runtime stop, durable quiescence, preview revoke bool, & START boundary
# ---------------------------------------------------------------------------


async def test_stop_removed_member_work_cancels_all_without_started_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancels all open turns/tasks/commands with ``started_before=None``, revokes previews, stops computers, and verifies durable quiescence."""
    monkeypatch.setattr(
        runtime_stop_mod,
        "_skip_lingering_personal_executions",
        create_autospec(runtime_stop_mod._skip_lingering_personal_executions, return_value=1),
    )
    monkeypatch.setattr(
        runtime_stop_mod,
        "_abort_unfinished_uploads",
        create_autospec(runtime_stop_mod._abort_unfinished_uploads, return_value=2),
    )
    monkeypatch.setattr(
        runtime_stop_mod,
        "_read_durable_active_work",
        create_autospec(runtime_stop_mod._read_durable_active_work, return_value=(0, 0, 0, 0)),
    )

    open_runs_mock = create_autospec(
        runs_lifecycle_db.open_runs_of_user,
        return_value=[
            {"conversation_thread_id": THREAD_1, "conversation_response_id": RUN_1}
        ],
    )
    cancel_wf_mock = create_autospec(cancel_dispatch_mod.cancel_workflow, return_value={})
    open_tasks_mock = create_autospec(
        subagent_runs_db.open_task_runs_of_user,
        return_value=[
            {"thread_id": THREAD_1, "task_id": TASK_1, "task_run_id": TASK_RUN_1}
        ],
    )
    cancel_task_mock = create_autospec(cancel_dispatch_mod.cancel_subagent_task, return_value={})
    req_stops_mock = create_autospec(
        command_runs_db.request_stops,
        return_value=["cmd-1", "cmd-2"],
    )
    get_comps_mock = create_autospec(
        computer_db.get_computers_for_user,
        return_value=[
            {"computer_id": COMP_1, "status": ComputerStatus.RUNNING, "provider_ref": "sbx-1"},
            {"computer_id": COMP_2, "status": ComputerStatus.STOPPED, "provider_ref": "sbx-2"},
        ],
    )
    revoke_preview_mock = create_autospec(preview_caps_mod.revoke, return_value=True)

    manager = create_autospec(computer_manager_mod.ComputerManager, instance=True)
    stop_calls = 0

    async def _stop_comp(cid: str) -> dict[str, Any]:
        nonlocal stop_calls
        stop_calls += 1
        if stop_calls == 1:
            raise RuntimeError("Cannot stop a computer that still has work running")
        return {"computer_id": cid, "status": ComputerStatus.STOPPED}

    manager.stop_computer.side_effect = _stop_comp

    monkeypatch.setattr(runs_lifecycle_db, "open_runs_of_user", open_runs_mock)
    monkeypatch.setattr(cancel_dispatch_mod, "cancel_workflow", cancel_wf_mock)
    monkeypatch.setattr(subagent_runs_db, "open_task_runs_of_user", open_tasks_mock)
    monkeypatch.setattr(cancel_dispatch_mod, "cancel_subagent_task", cancel_task_mock)
    monkeypatch.setattr(command_runs_db, "request_stops", req_stops_mock)
    monkeypatch.setattr(computer_db, "get_computers_for_user", get_comps_mock)
    monkeypatch.setattr(preview_caps_mod, "revoke", revoke_preview_mock)
    monkeypatch.setattr(
        computer_manager_mod.ComputerManager,
        "get_instance",
        create_autospec(computer_manager_mod.ComputerManager.get_instance, return_value=manager),
    )

    async def _always_active() -> bool:
        return True

    report = await stop_removed_member_work(
        TARGET_UID,
        still_active=_always_active,
        stop_attempts=3,
        stop_retry_s=0.0,
    )

    assert report.settled is True
    assert report.skipped_executions == 1
    assert report.aborted_uploads == 2
    assert report.cancelled_turns == 1
    assert report.cancelled_tasks == 1
    assert report.stopped_commands == 2
    assert report.revoked_previews == 2
    assert report.failed_previews == []
    assert report.stopped_computers == 1
    assert report.failed_computers == []

    open_runs_mock.assert_awaited_once_with(TARGET_UID, started_before=None)
    open_tasks_mock.assert_awaited_once_with(TARGET_UID, started_before=None)
    req_stops_mock.assert_awaited_once_with(
        user_id=TARGET_UID, by="suspended", started_before=None
    )
    cancel_wf_mock.assert_awaited_once_with(THREAD_1, RUN_1, by="suspension")
    cancel_task_mock.assert_awaited_once_with(THREAD_1, TASK_1, task_run_id=TASK_RUN_1)
    assert stop_calls == 2


async def test_stop_stays_unsettled_for_running_command_stopping_computer_and_preview_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fix 3 & Fix 4: running command awaiting watcher, computer in ``stopping``, and failed preview revoke keep ``settled=False``."""
    monkeypatch.setattr(
        runtime_stop_mod,
        "_skip_lingering_personal_executions",
        create_autospec(runtime_stop_mod._skip_lingering_personal_executions, return_value=0),
    )
    monkeypatch.setattr(
        runtime_stop_mod,
        "_abort_unfinished_uploads",
        create_autospec(runtime_stop_mod._abort_unfinished_uploads, return_value=0),
    )
    monkeypatch.setattr(
        runs_lifecycle_db,
        "open_runs_of_user",
        create_autospec(runs_lifecycle_db.open_runs_of_user, return_value=[]),
    )
    monkeypatch.setattr(
        subagent_runs_db,
        "open_task_runs_of_user",
        create_autospec(subagent_runs_db.open_task_runs_of_user, return_value=[]),
    )
    monkeypatch.setattr(
        command_runs_db,
        "request_stops",
        create_autospec(command_runs_db.request_stops, return_value=["cmd-shared-1"]),
    )

    # Case A: command marked stopped but durable command_runs.status is still 'running'
    orig_get_computers = computer_db.get_computers_for_user
    orig_preview_revoke = preview_caps_mod.revoke
    monkeypatch.setattr(
        computer_db,
        "get_computers_for_user",
        create_autospec(orig_get_computers, return_value=[]),
    )
    orig_read_durable = runtime_stop_mod._read_durable_active_work
    monkeypatch.setattr(
        runtime_stop_mod,
        "_read_durable_active_work",
        create_autospec(orig_read_durable, return_value=(0, 0, 1, 0)),
    )

    async def _always_active() -> bool:
        return True

    report_cmd = await stop_removed_member_work(
        TARGET_UID, still_active=_always_active, stop_attempts=1, stop_retry_s=0.0
    )
    assert report_cmd.settled is False
    assert report_cmd.remaining_commands == 1
    assert "remaining_commands=1" in report_cmd.pending_summary()

    # Case B: computer in 'stopping' reconciles back to 'stopping' (active stop in flight) -> unsettled;
    # and preview_capabilities.revoke() returns False -> failed_previews keeps settled=False!
    monkeypatch.setattr(
        computer_db,
        "get_computers_for_user",
        create_autospec(
            orig_get_computers,
            return_value=[
                {"computer_id": COMP_1, "status": ComputerStatus.STOPPING, "provider_ref": "sbx-fail"}
            ],
        ),
    )
    monkeypatch.setattr(
        preview_caps_mod,
        "revoke",
        create_autospec(orig_preview_revoke, return_value=False),
    )
    manager = create_autospec(computer_manager_mod.ComputerManager, instance=True)
    manager.reconcile_stopping_computer.return_value = {
        "computer_id": COMP_1,
        "status": ComputerStatus.STOPPING,
    }
    monkeypatch.setattr(
        computer_manager_mod.ComputerManager,
        "get_instance",
        create_autospec(computer_manager_mod.ComputerManager.get_instance, return_value=manager),
    )
    monkeypatch.setattr(
        runtime_stop_mod,
        "_read_durable_active_work",
        create_autospec(orig_read_durable, return_value=(0, 0, 0, 1)),
    )

    report_stop = await stop_removed_member_work(
        TARGET_UID, still_active=_always_active, stop_attempts=1, stop_retry_s=0.0
    )
    assert report_stop.settled is False
    assert report_stop.revoked_previews == 0
    assert report_stop.failed_previews == ["sbx-fail"]
    assert report_stop.failed_computers == [COMP_1]
    assert report_stop.remaining_computers == 1
    manager.reconcile_stopping_computer.assert_awaited_once_with(COMP_1)

    # Case C: computer in 'stopping' reconciles back to 'running' -> stop_computer is called!
    manager.reconcile_stopping_computer.reset_mock()
    manager.reconcile_stopping_computer.return_value = {
        "computer_id": COMP_1,
        "status": ComputerStatus.RUNNING,
    }
    manager.stop_computer.return_value = {
        "computer_id": COMP_1,
        "status": ComputerStatus.STOPPED,
    }
    monkeypatch.setattr(
        preview_caps_mod,
        "revoke",
        create_autospec(orig_preview_revoke, return_value=True),
    )
    monkeypatch.setattr(
        runtime_stop_mod,
        "_read_durable_active_work",
        create_autospec(orig_read_durable, return_value=(0, 0, 0, 0)),
    )

    report_recovered = await stop_removed_member_work(
        TARGET_UID, still_active=_always_active, stop_attempts=1, stop_retry_s=0.0
    )
    assert report_recovered.settled is True
    assert report_recovered.stopped_computers == 1
    manager.reconcile_stopping_computer.assert_awaited_once_with(COMP_1)
    manager.stop_computer.assert_awaited_once_with(COMP_1)


async def test_preview_capabilities_revoke_returns_bool_on_redis_success_and_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fix 4: ``preview_capabilities.revoke()`` returns True on success and False on Redis failure without raising."""
    class _FakePipe:
        def __init__(self, fail: bool) -> None:
            self._fail = fail

        async def __aenter__(self) -> "_FakePipe":
            return self

        async def __aexit__(self, *_a: Any) -> bool:
            return False

        def incr(self, _k: str) -> None:
            return None

        def expire(self, _k: str, _ttl: int) -> None:
            return None

        async def execute(self) -> list[Any]:
            if self._fail:
                raise ConnectionError("redis down")
            return [1, True]

    class _FakeRedis:
        def __init__(self, fail: bool) -> None:
            self._fail = fail

        def pipeline(self, *, transaction: bool = True) -> _FakePipe:
            return _FakePipe(self._fail)

    class _FakeCache:
        def __init__(self, *, enabled: bool, fail: bool) -> None:
            self.enabled = enabled
            self.client = _FakeRedis(fail) if enabled else None

    orig_get_cache = preview_caps_mod.get_cache_client
    monkeypatch.setattr(
        preview_caps_mod,
        "get_cache_client",
        create_autospec(orig_get_cache, return_value=_FakeCache(enabled=True, fail=False)),
    )
    assert await preview_caps_mod.revoke("sbx-ok") is True

    monkeypatch.setattr(
        preview_caps_mod,
        "get_cache_client",
        create_autospec(orig_get_cache, return_value=_FakeCache(enabled=True, fail=True)),
    )
    assert await preview_caps_mod.revoke("sbx-down") is False

    monkeypatch.setattr(
        preview_caps_mod,
        "get_cache_client",
        create_autospec(orig_get_cache, return_value=_FakeCache(enabled=False, fail=True)),
    )
    assert await preview_caps_mod.revoke("sbx-no-redis") is False
    assert await preview_caps_mod.revoke(None) is True


async def test_stop_removed_member_work_aborts_immediately_when_restored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When ``still_active`` flips to False (member restored), stop aborts before stopping work."""
    open_runs_mock = create_autospec(runs_lifecycle_db.open_runs_of_user, return_value=[])
    monkeypatch.setattr(runs_lifecycle_db, "open_runs_of_user", open_runs_mock)

    async def _not_active() -> bool:
        return False

    report = await stop_removed_member_work(TARGET_UID, still_active=_not_active)
    assert report.aborted is True
    assert report.settled is False
    open_runs_mock.assert_not_awaited()


async def test_start_boundary_serializes_with_phase1_and_refuses_before_fork_truncation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fix 2: ``tl_db.start_run`` acquires ``account_advisory_lock_key(user_id)`` first,
    checks ``dalton_member_removals`` before ``lock_run_workspace`` / fork truncation, and
    returns HTTP 403 without truncating thread history."""
    from src.dalton.auth.sessions import account_advisory_lock_key
    import src.server.database.conversation as conv_db
    import src.server.database.workspace as ws_db

    fake_db = WorkerFakeDB()
    fake_db.patch_pools(monkeypatch)
    fake_db.add_removal(mode="trash_30d", phase="trashed", target_user_id=TARGET_UID)

    monkeypatch.setattr(
        runtime_stop_mod,
        "is_dalton_enabled",
        create_autospec(runtime_stop_mod.is_dalton_enabled, return_value=True),
    )

    lock_ws_spy = create_autospec(ws_db.lock_run_workspace, return_value=False)
    truncate_spy = create_autospec(conv_db.truncate_thread_from_turn, return_value=0)
    monkeypatch.setattr(ws_db, "lock_run_workspace", lock_ws_spy)
    monkeypatch.setattr(conv_db, "truncate_thread_from_turn", truncate_spy)

    # 1. Real tl_db.start_run with ForkSpec MUST acquire account_advisory_lock_key(TARGET_UID)
    #    and raise AccountSuspended(403) BEFORE lock_run_workspace or truncate_thread_from_turn.
    with pytest.raises(AccountSuspended) as exc_info:
        await runs_lifecycle_db.start_run(
            run_id=RUN_1,
            thread_id=THREAD_1,
            request_key=str(uuid4()),
            fork=runs_lifecycle_db.ForkSpec(
                from_turn=1,
                checkpoint_id="cp-edit",
                branch_tip="cp-1",
            ),
            user_id=TARGET_UID,
            conn=fake_db.make_connection(),
        )
    assert exc_info.value.status_code == 403
    assert str(account_advisory_lock_key(TARGET_UID)) in fake_db.advisory_locks
    lock_ws_spy.assert_not_awaited()
    truncate_spy.assert_not_awaited()

    # 2. Direct helper still passes cleanly for a non-removed user while taking the same lock key.
    fake_db.advisory_locks.clear()
    await refuse_run_start_if_member_removed_tx(fake_db.make_connection(), OTHER_UID)
    assert fake_db.advisory_locks == [str(account_advisory_lock_key(OTHER_UID))]


async def test_automation_executor_refuses_removed_member_as_suspended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``AutomationExecutor.execute()`` checks the removal ledger before starting delivery/turns and settles as ``Outcome.SUSPENDED``."""
    monkeypatch.setattr(
        runtime_stop_mod,
        "is_dalton_enabled",
        create_autospec(runtime_stop_mod.is_dalton_enabled, return_value=True),
    )
    monkeypatch.setattr(
        runtime_stop_mod,
        "is_user_access_revoked",
        create_autospec(runtime_stop_mod.is_user_access_revoked, return_value=True),
    )

    with pytest.raises(AccountSuspended) as exc_info:
        await refuse_automation_if_member_removed(TARGET_UID)
    assert exc_info.value.status_code == 403

    await refuse_automation_if_member_removed("system:dalton-company")

    monkeypatch.setattr(
        exec_db,
        "begin_execution_if_not_deleted",
        create_autospec(
            exec_db.begin_execution_if_not_deleted,
            return_value={"conversation_thread_id": None, "checked_computer_id": None},
        ),
    )
    monkeypatch.setattr(
        auto_exec_mod,
        "late_note",
        create_autospec(auto_exec_mod.late_note, return_value=None),
    )
    monkeypatch.setattr(
        account_mod,
        "read_standing",
        create_autospec(account_mod.read_standing, return_value=Standing(account=None, sent=None)),
    )
    settle_mock = create_autospec(auto_exec_mod.settle, return_value=True)
    monkeypatch.setattr(auto_exec_mod, "settle", settle_mock)
    monkeypatch.setattr(
        auto_exec_mod,
        "_keep_alive",
        create_autospec(auto_exec_mod._keep_alive, side_effect=lambda _eid: asyncio.sleep(3600)),
    )
    import src.dalton.services.automation_subscription_fallback as fb_mod
    import src.dalton.settings as dalton_settings_mod

    monkeypatch.setattr(
        exec_db,
        "get_execution_for_settlement",
        create_autospec(exec_db.get_execution_for_settlement, return_value=None),
    )
    monkeypatch.setattr(
        fb_mod,
        "apply_execution_fallback_notice",
        create_autospec(fb_mod.apply_execution_fallback_notice, return_value=(None, None)),
    )
    monkeypatch.setattr(
        dalton_settings_mod,
        "is_failure_notice_enabled",
        create_autospec(dalton_settings_mod.is_failure_notice_enabled, return_value=False),
    )

    executor = auto_exec_mod.AutomationExecutor()
    start_delivery_mock = create_autospec(executor._start_delivery_unstarted, return_value=None)
    monkeypatch.setattr(executor, "_start_delivery_unstarted", start_delivery_mock)

    await executor.execute(
        {
            "automation_id": str(uuid4()),
            "user_id": TARGET_UID,
            "workspace_id": WS_COMP,
            "trigger_type": "cron",
        },
        str(uuid4()),
    )

    start_delivery_mock.assert_not_awaited()
    settle_mock.assert_awaited_once()
    assert settle_mock.await_args.args[2] is Outcome.SUSPENDED


async def test_post_notification_turn_drops_removed_and_checks_once_on_first_post(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fix 6: ``post_notification_turn`` drops removed members with zero POSTs, and checks the ledger ONCE on a normal first POST."""
    monkeypatch.setattr(
        runtime_stop_mod,
        "is_dalton_enabled",
        create_autospec(runtime_stop_mod.is_dalton_enabled, return_value=True),
    )
    import src.config.settings as app_settings_mod

    monkeypatch.setattr(
        app_settings_mod,
        "background_dispatch_requires_token",
        create_autospec(app_settings_mod.background_dispatch_requires_token, return_value=False),
    )

    # Part A: removed member -> dropped before ClientSession created
    orig_revoked = runtime_stop_mod.is_user_access_revoked
    monkeypatch.setattr(
        runtime_stop_mod,
        "is_user_access_revoked",
        create_autospec(orig_revoked, return_value=True),
    )
    assert await is_notification_turn_blocked_by_member_removal(TARGET_UID) is True
    assert await is_notification_turn_blocked_by_member_removal("system:dalton-company") is False

    session_ctor = create_autospec(aiohttp.ClientSession)
    monkeypatch.setattr(aiohttp, "ClientSession", session_ctor)

    outcome, run_id = await notify_turn_mod.post_notification_turn(
        thread_id=THREAD_1,
        body={"messages": [{"role": "user", "content": "wake"}]},
        user_id=TARGET_UID,
        wait_cap=5.0,
        log_prefix="[TEST]",
        subject="wakeup-1",
    )
    assert outcome == "drop"
    assert run_id is None
    session_ctor.assert_not_called()

    # Part B: healthy member -> first POST succeeds with EXACTLY ONE ledger check (not two!)
    revoked_check = create_autospec(orig_revoked, return_value=False)
    monkeypatch.setattr(runtime_stop_mod, "is_user_access_revoked", revoked_check)

    class _OkResp:
        status = 200

        async def __aenter__(self) -> "_OkResp":
            return self

        async def __aexit__(self, *_a: Any) -> bool:
            return False

        async def json(self) -> dict[str, Any]:
            return {"run_id": RUN_1}

    class _OkSession:
        async def __aenter__(self) -> "_OkSession":
            return self

        async def __aexit__(self, *_a: Any) -> bool:
            return False

        def post(self, *_a: Any, **_kw: Any) -> _OkResp:
            return _OkResp()

    monkeypatch.setattr(aiohttp, "ClientSession", _OkSession)
    outcome_ok, run_id_ok = await notify_turn_mod.post_notification_turn(
        thread_id=THREAD_1,
        body={"messages": [{"role": "user", "content": "wake"}]},
        user_id=OTHER_UID,
        wait_cap=5.0,
        log_prefix="[TEST]",
        subject="wakeup-2",
    )
    assert outcome_ok == "dispatched"
    assert run_id_ok == RUN_1
    assert revoked_check.await_count == 1


# ---------------------------------------------------------------------------
# 3. Independent coverage unit unbinding tests
# ---------------------------------------------------------------------------


async def test_unbind_member_coverage_units_independent_tx_and_not_null(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unbinds bound units, clears sector projections, reassigns owner/lead to admin, touches no automations."""
    fake_db = WorkerFakeDB()
    fake_db.patch_pools(monkeypatch)
    fake_db.workspaces = {
        WS_COMP: {"workspace_id": WS_COMP, "user_id": TARGET_UID, "created_at": fake_db.now},
        WS_SECTOR: {"workspace_id": WS_SECTOR, "user_id": TARGET_UID, "created_at": fake_db.now},
        WS_OTHER: {"workspace_id": WS_OTHER, "user_id": OTHER_UID, "created_at": fake_db.now},
    }
    fake_db.coverage_units = {
        UNIT_COMP: {
            "unit_id": UNIT_COMP,
            "kind": "company",
            "owner_user_id": TARGET_UID,
            "created_by_user_id": TARGET_UID,
            "lead_analyst_user_id": TARGET_UID,
            "workspace_id": WS_COMP,
            "status": "active",
        },
        UNIT_SECTOR: {
            "unit_id": UNIT_SECTOR,
            "kind": "sector",
            "owner_user_id": TARGET_UID,
            "created_by_user_id": TARGET_UID,
            "lead_analyst_user_id": TARGET_UID,
            "workspace_id": WS_SECTOR,
            "status": "active",
        },
        UNIT_UNBOUND: {
            "unit_id": UNIT_UNBOUND,
            "kind": "company",
            "owner_user_id": TARGET_UID,
            "created_by_user_id": TARGET_UID,
            "lead_analyst_user_id": TARGET_UID,
            "workspace_id": None,
            "status": "active",
        },
        UNIT_OTHER: {
            "unit_id": UNIT_OTHER,
            "kind": "company",
            "owner_user_id": OTHER_UID,
            "created_by_user_id": OTHER_UID,
            "lead_analyst_user_id": OTHER_UID,
            "workspace_id": WS_OTHER,
            "status": "active",
        },
    }
    fake_db.sector_members = [
        {"sector_unit_id": UNIT_SECTOR, "member_id": "aapl-1", "member_name": "Apple", "ticker": "AAPL", "synced_version_no": 1},
        {"sector_unit_id": UNIT_OTHER, "member_id": "msft-1", "member_name": "Microsoft", "ticker": "MSFT", "synced_version_no": 1},
    ]

    snapshots = await coverage_units_db.unbind_member_coverage_units_for_removal(
        target_user_id=TARGET_UID,
        actor_user_id=ADMIN_UID,
    )

    assert len(snapshots) == 3
    by_id = {s["unit_id"]: s for s in snapshots}
    assert by_id[UNIT_COMP]["workspace_id"] == WS_COMP
    assert by_id[UNIT_SECTOR]["workspace_id"] == WS_SECTOR
    assert by_id[UNIT_UNBOUND]["workspace_id"] is None

    for uid in (UNIT_COMP, UNIT_SECTOR, UNIT_UNBOUND):
        u = fake_db.coverage_units[uid]
        assert u["workspace_id"] is None
        assert u["owner_user_id"] == ADMIN_UID
        assert u["lead_analyst_user_id"] == ADMIN_UID
        assert u["created_by_user_id"] == TARGET_UID

    assert fake_db.coverage_units[UNIT_OTHER]["workspace_id"] == WS_OTHER
    assert fake_db.coverage_units[UNIT_OTHER]["lead_analyst_user_id"] == OTHER_UID
    assert len(fake_db.sector_members) == 1 and fake_db.sector_members[0]["sector_unit_id"] == UNIT_OTHER
    assert f"dalton:kv:{WS_SECTOR}:sector" in fake_db.advisory_locks
    assert not any("automations" in sql.lower() for sql in fake_db.sql_log)
    assert not any("automation_executions" in sql.lower() for sql in fake_db.sql_log)


# ---------------------------------------------------------------------------
# 4. MemberRemovalWorker tests (decoupled todos, live-lease fence, clean claim)
# ---------------------------------------------------------------------------


@pytest.mark.real_member_transfer
async def test_worker_empty_ledger_supported_modes_and_no_pending_ops_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fix 6: Empty ledger idles; the normal claim ignores unsupported modes/phases and all-True
    ``step='pending_ops'`` rows.

    Covers the normal claim path only: the ``transferring`` row belongs to the transfer claim
    (``test_member_transfer.py``), which is stubbed to "none" here so the row stays untouched.
    """
    fake_db = WorkerFakeDB()
    fake_db.patch_pools(monkeypatch)
    transfer_claim = create_autospec(
        member_transfer.claim_next_member_transfer, return_value=None
    )
    monkeypatch.setattr(member_transfer, "claim_next_member_transfer", transfer_claim)
    worker = MemberRemovalWorker(worker_id="w-1", stop_retry_s=0.0)

    assert await worker.process_one() is None

    r_transfer = fake_db.add_removal(
        mode="transfer_to_admin",
        phase="transferring",
        step="stop_and_backup",
        runtime_stopped=False,
        coverage_unbound=True,
        supabase_synced=False,
    )
    r_purged = fake_db.add_removal(
        mode="trash_30d",
        phase="purged",
        step="done",
        runtime_stopped=True,
        coverage_unbound=True,
        supabase_synced=True,
    )
    r_restored_done = fake_db.add_removal(
        mode="trash_30d",
        phase="restored",
        step="done",
        runtime_stopped=True,
        coverage_unbound=True,
        supabase_synced=True,
        coverage_restored=True,
    )
    # All three flags True even if step='pending_ops' -> NOT claimed (no fallback branch)
    r_all_true = fake_db.add_removal(
        mode="seal_external",
        phase="sealed",
        step="pending_ops",
        runtime_stopped=True,
        coverage_unbound=True,
        supabase_synced=True,
    )

    assert await worker.process_one() is None
    for r in (r_transfer, r_purged, r_restored_done, r_all_true):
        assert fake_db.removals[r["removal_id"]]["attempt_gen"] == 0
    # The worker fell through to the transfer claim after the normal claim came up empty.
    assert transfer_claim.await_count == 2


async def test_worker_full_trash_30d_flow_delegates_google_revoke_and_settles_data_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Full ``trash_30d`` pass completes all todos without synchronously invoking Google ``process_revoke``."""
    fake_db = WorkerFakeDB()
    fake_db.patch_pools(monkeypatch)
    fake_db.workspaces[WS_COMP] = {
        "workspace_id": WS_COMP,
        "user_id": TARGET_UID,
        "created_at": fake_db.now,
    }
    fake_db.coverage_units[UNIT_COMP] = {
        "unit_id": UNIT_COMP,
        "kind": "company",
        "owner_user_id": TARGET_UID,
        "created_by_user_id": TARGET_UID,
        "lead_analyst_user_id": TARGET_UID,
        "workspace_id": WS_COMP,
        "status": "active",
    }
    fake_db.data_tokens.append(
        {
            "computer_id": COMP_1,
            "generation": 4,
            "revoke_until": fake_db.now + timedelta(hours=1),
            "revoke_users": [TARGET_UID],
        }
    )
    row = fake_db.add_removal(
        mode="trash_30d",
        phase="trashed",
        step="pending_ops",
        runtime_stopped=False,
        coverage_unbound=False,
        supabase_synced=False,
    )

    stop_mock = create_autospec(
        worker_mod.stop_removed_member_work,
        return_value=RuntimeStopReport(user_id=TARGET_UID, cancelled_turns=1, stopped_computers=1),
    )
    monkeypatch.setattr(worker_mod, "stop_removed_member_work", stop_mock)

    monkeypatch.setattr(
        data_tokens_mod,
        "configured",
        create_autospec(data_tokens_mod.configured, return_value=True),
    )
    settle_dt_mock = create_autospec(data_tokens_mod.settle, return_value="revoked")
    monkeypatch.setattr(data_tokens_mod, "settle", settle_dt_mock)

    purge_entry = PurgeLedgerRow(
        purge_id=str(uuid4()),
        user_id=TARGET_UID,
        provider="google",
        service="gmail",
        oauth_client_id="client-123.apps.googleusercontent.com",
        provider_account_id="sub-1",
        auth_epoch_upto=1,
        trigger_reason="member_removed",
        local_purge_status=LocalPurgeStatus.NOT_REQUIRED,
        purged_max_turn_by_thread={},
        tracker_reconcile_needed=False,
        local_completed_at=None,
        remote_revoke_status=RemoteRevokeStatus.FAILED_RETRYABLE,
        has_revoke_token=True,
        retry_count=2,
        next_retry_at=fake_db.now + timedelta(minutes=5),
        last_remote_error="google_timeout",
        remote_completed_at=None,
        disconnected_at=fake_db.now,
        completed_at=None,
    )
    monkeypatch.setattr(
        user_integrations_db,
        "list_user_purge_ledgers",
        create_autospec(user_integrations_db.list_user_purge_ledgers, return_value=[purge_entry]),
    )
    process_revoke_spy = create_autospec(integration_revoke_mod.process_revoke)
    monkeypatch.setattr(integration_revoke_mod, "process_revoke", process_revoke_spy)

    monkeypatch.setattr(
        worker_mod,
        "is_supabase_admin_mode",
        create_autospec(worker_mod.is_supabase_admin_mode, return_value=True),
    )
    ban_mock = create_autospec(
        worker_mod.ban_supabase_user,
        return_value=supabase_admin_mod.SupabaseAdminResult(
            action="ban", status="applied", user_id=TARGET_UID, status_code=200
        ),
    )
    monkeypatch.setattr(worker_mod, "ban_supabase_user", ban_mock)

    worker = MemberRemovalWorker(worker_id="w-main", stop_retry_s=0.0)
    outcome = await worker.process_one()
    assert outcome == "processed"

    final_row = fake_db.removals[row["removal_id"]]
    assert final_row["attempt_gen"] == 1
    assert final_row["runtime_stopped"] is True
    assert final_row["coverage_unbound"] is True
    assert final_row["supabase_synced"] is True
    assert final_row["step"] == "done"
    assert final_row["settled_at"] is not None
    assert final_row["lease_owner"] is None
    assert final_row["summary_json"]["unbound_coverage_units"][0]["unit_id"] == UNIT_COMP
    assert final_row["summary_json"]["todo_state"]["integrations"] == {
        "status": "delegated_to_revoke_loop",
        "pending_count": 1,
    }

    # Worker NEVER calls process_revoke synchronously — Google retry loop owns it
    process_revoke_spy.assert_not_awaited()
    stop_mock.assert_awaited_once()
    settle_dt_mock.assert_awaited_once()
    ban_mock.assert_awaited_once_with(TARGET_UID)


async def test_worker_decoupled_todos_runtime_or_data_token_failure_never_blocks_ban_or_coverage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fix 1: When ``runtime_stop`` is still waiting on a command and ``data_tokens`` is unreachable,
    ``coverage_unbind`` and ``supabase_sync`` (ban) STILL complete in the same pass!"""
    fake_db = WorkerFakeDB()
    fake_db.patch_pools(monkeypatch)
    fake_db.workspaces[WS_COMP] = {
        "workspace_id": WS_COMP,
        "user_id": TARGET_UID,
        "created_at": fake_db.now,
    }
    fake_db.coverage_units[UNIT_COMP] = {
        "unit_id": UNIT_COMP,
        "kind": "company",
        "owner_user_id": TARGET_UID,
        "created_by_user_id": TARGET_UID,
        "lead_analyst_user_id": TARGET_UID,
        "workspace_id": WS_COMP,
        "status": "active",
    }
    fake_db.data_tokens.append(
        {
            "computer_id": COMP_1,
            "generation": 2,
            "revoke_until": fake_db.now + timedelta(hours=1),
            "revoke_users": [TARGET_UID],
        }
    )
    row = fake_db.add_removal(
        mode="trash_30d",
        phase="trashed",
        step="pending_ops",
        runtime_stopped=False,
        coverage_unbound=False,
        supabase_synced=False,
    )

    monkeypatch.setattr(
        user_integrations_db,
        "list_user_purge_ledgers",
        create_autospec(user_integrations_db.list_user_purge_ledgers, return_value=[]),
    )
    monkeypatch.setattr(
        data_tokens_mod,
        "configured",
        create_autospec(data_tokens_mod.configured, return_value=True),
    )
    monkeypatch.setattr(
        data_tokens_mod,
        "settle",
        create_autospec(data_tokens_mod.settle, return_value="unreachable"),
    )
    monkeypatch.setattr(
        worker_mod,
        "is_supabase_admin_mode",
        create_autospec(worker_mod.is_supabase_admin_mode, return_value=True),
    )
    ban_mock = create_autospec(
        worker_mod.ban_supabase_user,
        return_value=supabase_admin_mod.SupabaseAdminResult(
            action="ban", status="applied", user_id=TARGET_UID, status_code=200
        ),
    )
    monkeypatch.setattr(worker_mod, "ban_supabase_user", ban_mock)

    # Pass 1: runtime_stop sees remaining_commands=1 (CommandWatcher hasn't reaped yet)
    stop_calls = 0

    async def _stop_work(*_a: Any, **_kw: Any) -> RuntimeStopReport:
        nonlocal stop_calls
        stop_calls += 1
        if stop_calls == 1:
            return RuntimeStopReport(user_id=TARGET_UID, stopped_commands=1, remaining_commands=1)
        return RuntimeStopReport(user_id=TARGET_UID, remaining_commands=0)

    monkeypatch.setattr(
        worker_mod,
        "stop_removed_member_work",
        create_autospec(worker_mod.stop_removed_member_work, side_effect=_stop_work),
    )

    worker = MemberRemovalWorker(worker_id="w-decoupled", stop_retry_s=0.0)
    assert await worker.process_one() == "failed"

    mid = fake_db.removals[row["removal_id"]]
    # Coverage unbind AND Supabase ban BOTH succeeded on Pass 1 despite runtime_stop & data_tokens!
    assert mid["coverage_unbound"] is True
    assert mid["supabase_synced"] is True
    assert mid["runtime_stopped"] is False
    assert mid["step"] == "pending_ops"
    assert mid["lease_owner"] is None
    assert mid["summary_json"]["todo_state"]["runtime_stop"]["attempts"] == 1
    assert mid["summary_json"]["todo_state"]["data_tokens"]["attempts"] == 1
    ban_mock.assert_awaited_once_with(TARGET_UID)

    # Pass 2 (after runtime_stop backoff): ONLY runtime_stop retries and converges to step='done'
    fake_db.now = mid["next_retry_at"] + timedelta(seconds=1)
    assert await worker.process_one() == "processed"

    done = fake_db.removals[row["removal_id"]]
    assert done["runtime_stopped"] is True
    assert done["step"] == "done"
    assert done["settled_at"] is not None
    assert ban_mock.await_count == 1  # Not called again


async def test_worker_independent_per_todo_backoff_respects_individual_deadlines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fix 1: Two incomplete todos with different retry deadlines only run whichever todo is due."""
    fake_db = WorkerFakeDB()
    fake_db.patch_pools(monkeypatch)
    row = fake_db.add_removal(
        mode="seal_external",
        phase="sealed",
        step="pending_ops",
        runtime_stopped=False,
        coverage_unbound=True,
        supabase_synced=False,
        summary_json={
            "todo_state": {
                "runtime_stop": {
                    "status": "retry_pending",
                    "attempts": 2,
                    "next_retry_at": (fake_db.now + timedelta(seconds=60)).isoformat(),
                    "last_error": "computer stopping",
                },
                "supabase_sync": {
                    "status": "retry_pending",
                    "attempts": 1,
                    "next_retry_at": fake_db.now.isoformat(),
                    "last_error": "timeout",
                },
            }
        },
    )

    monkeypatch.setattr(
        user_integrations_db,
        "list_user_purge_ledgers",
        create_autospec(user_integrations_db.list_user_purge_ledgers, return_value=[]),
    )
    monkeypatch.setattr(
        data_tokens_mod,
        "configured",
        create_autospec(data_tokens_mod.configured, return_value=False),
    )
    stop_mock = create_autospec(
        worker_mod.stop_removed_member_work,
        return_value=RuntimeStopReport(user_id=TARGET_UID),
    )
    monkeypatch.setattr(worker_mod, "stop_removed_member_work", stop_mock)
    monkeypatch.setattr(
        worker_mod,
        "is_supabase_admin_mode",
        create_autospec(worker_mod.is_supabase_admin_mode, return_value=True),
    )
    ban_mock = create_autospec(
        worker_mod.ban_supabase_user,
        return_value=supabase_admin_mod.SupabaseAdminResult(
            action="ban", status="applied", user_id=TARGET_UID, status_code=200
        ),
    )
    monkeypatch.setattr(worker_mod, "ban_supabase_user", ban_mock)

    worker = MemberRemovalWorker(worker_id="w-per-todo", stop_retry_s=0.0)
    # At t=0: supabase_sync is due (runs and succeeds!), runtime_stop is NOT due until t+60s (skipped!)
    assert await worker.process_one() == "processed"

    mid = fake_db.removals[row["removal_id"]]
    assert mid["supabase_synced"] is True
    assert mid["runtime_stopped"] is False
    assert mid["attempt_count"] == 0  # Deferred without error, so attempt_count not incremented
    assert mid["next_retry_at"] == fake_db.now + timedelta(seconds=60)
    ban_mock.assert_awaited_once_with(TARGET_UID)
    stop_mock.assert_not_awaited()

    # At t+61s: runtime_stop becomes due and finishes the row
    fake_db.now = mid["next_retry_at"] + timedelta(seconds=1)
    assert await worker.process_one() == "processed"
    assert fake_db.removals[row["removal_id"]]["runtime_stopped"] is True
    assert fake_db.removals[row["removal_id"]]["step"] == "done"
    stop_mock.assert_awaited_once()


async def test_worker_restored_row_converges_supabase_unban(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``restored`` row with ``supabase_synced=False`` calls ``unban_supabase_user`` under advisory lock."""
    fake_db = WorkerFakeDB()
    fake_db.patch_pools(monkeypatch)
    row = fake_db.add_removal(
        mode="seal_external",
        phase="restored",
        step="done",
        runtime_stopped=True,
        coverage_unbound=True,
        supabase_synced=False,
    )

    monkeypatch.setattr(
        worker_mod,
        "is_supabase_admin_mode",
        create_autospec(worker_mod.is_supabase_admin_mode, return_value=True),
    )
    unban_mock = create_autospec(
        worker_mod.unban_supabase_user,
        return_value=supabase_admin_mod.SupabaseAdminResult(
            action="unban", status="applied", user_id=TARGET_UID, status_code=200
        ),
    )
    ban_mock = create_autospec(worker_mod.ban_supabase_user)
    monkeypatch.setattr(worker_mod, "unban_supabase_user", unban_mock)
    monkeypatch.setattr(worker_mod, "ban_supabase_user", ban_mock)

    worker = MemberRemovalWorker(worker_id="w-restore", stop_retry_s=0.0)
    assert await worker.process_one() == "processed"

    unban_mock.assert_awaited_once_with(TARGET_UID)
    ban_mock.assert_not_awaited()
    assert f"dalton_supabase_sync:{TARGET_UID}" in fake_db.advisory_locks
    assert fake_db.removals[row["removal_id"]]["supabase_synced"] is True
    assert fake_db.removals[row["removal_id"]]["lease_owner"] is None


async def test_worker_stale_attempt_gen_rolls_back_coverage_unbind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If ``attempt_gen`` is bumped before the fenced ledger commit, coverage unbind rolls back atomically."""
    fake_db = WorkerFakeDB()
    fake_db.patch_pools(monkeypatch)
    fake_db.workspaces[WS_COMP] = {
        "workspace_id": WS_COMP,
        "user_id": TARGET_UID,
        "created_at": fake_db.now,
    }
    fake_db.coverage_units[UNIT_COMP] = {
        "unit_id": UNIT_COMP,
        "kind": "company",
        "owner_user_id": TARGET_UID,
        "created_by_user_id": TARGET_UID,
        "lead_analyst_user_id": TARGET_UID,
        "workspace_id": WS_COMP,
        "status": "active",
    }
    row = fake_db.add_removal(
        mode="trash_30d",
        phase="trashed",
        step="pending_ops",
        runtime_stopped=True,
        coverage_unbound=False,
        supabase_synced=True,
    )

    monkeypatch.setattr(
        user_integrations_db,
        "list_user_purge_ledgers",
        create_autospec(user_integrations_db.list_user_purge_ledgers, return_value=[]),
    )
    monkeypatch.setattr(
        data_tokens_mod,
        "configured",
        create_autospec(data_tokens_mod.configured, return_value=False),
    )

    claimed_a = await member_removals_db.claim_next_member_removal(
        worker_id="w-stale", lease_seconds=120
    )
    assert claimed_a is not None
    assert int(claimed_a["attempt_gen"]) == 1

    fake_db.removals[row["removal_id"]]["lease_expires_at"] = fake_db.now - timedelta(seconds=5)
    claimed_b = await member_removals_db.claim_next_member_removal(
        worker_id="w-new", lease_seconds=120
    )
    assert claimed_b is not None
    assert int(claimed_b["attempt_gen"]) == 2

    worker_a = MemberRemovalWorker(worker_id="w-stale", stop_retry_s=0.0)
    outcome = await worker_a.process_claimed_row(claimed_a)
    assert outcome == "lease_lost"

    assert fake_db.coverage_units[UNIT_COMP]["workspace_id"] == WS_COMP
    assert fake_db.coverage_units[UNIT_COMP]["lead_analyst_user_id"] == TARGET_UID
    assert fake_db.removals[row["removal_id"]]["lease_owner"] == "w-new"
    assert fake_db.removals[row["removal_id"]]["attempt_gen"] == 2
    assert fake_db.removals[row["removal_id"]]["last_error"] is None
    assert fake_db.removals[row["removal_id"]]["coverage_unbound"] is False


async def test_expired_lease_blocks_failure_writeback_even_before_reclaim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fix 5: An expired lease cannot write failure/backoff even when no new worker has reclaimed yet."""
    fake_db = WorkerFakeDB()
    fake_db.patch_pools(monkeypatch)
    row = fake_db.add_removal(
        mode="seal_external",
        phase="sealed",
        step="pending_ops",
        runtime_stopped=True,
        coverage_unbound=True,
        supabase_synced=False,
    )

    claimed = await member_removals_db.claim_next_member_removal(
        worker_id="w-expired", lease_seconds=120
    )
    assert claimed is not None
    assert int(claimed["attempt_gen"]) == 1

    # Advance clock past lease expiry (no Worker B has reclaimed yet; attempt_gen is still 1!)
    fake_db.now = fake_db.now + timedelta(seconds=125)

    res = await member_removals_db.record_member_removal_failure(
        removal_id=row["removal_id"],
        expected_attempt_gen=1,
        expected_phase="sealed",
        expected_step="pending_ops",
        error_message="late timeout after lease expired",
        backoff_seconds=30,
    )
    assert res is None
    stored = fake_db.removals[row["removal_id"]]
    assert stored["attempt_count"] == 0
    assert stored["last_error"] is None


async def test_worker_supabase_timeout_backs_off_and_retries_to_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Supabase timeout records exponential backoff while ``runtime_stopped`` still commits; retry converges to ``done``."""
    fake_db = WorkerFakeDB()
    fake_db.patch_pools(monkeypatch)
    row = fake_db.add_removal(
        mode="seal_external",
        phase="sealed",
        step="pending_ops",
        runtime_stopped=False,
        coverage_unbound=True,
        supabase_synced=False,
    )

    stop_mock = create_autospec(
        worker_mod.stop_removed_member_work,
        return_value=RuntimeStopReport(user_id=TARGET_UID),
    )
    monkeypatch.setattr(worker_mod, "stop_removed_member_work", stop_mock)
    monkeypatch.setattr(
        data_tokens_mod,
        "configured",
        create_autospec(data_tokens_mod.configured, return_value=False),
    )
    monkeypatch.setattr(
        user_integrations_db,
        "list_user_purge_ledgers",
        create_autospec(user_integrations_db.list_user_purge_ledgers, return_value=[]),
    )
    monkeypatch.setattr(
        worker_mod,
        "is_supabase_admin_mode",
        create_autospec(worker_mod.is_supabase_admin_mode, return_value=True),
    )

    ban_calls = 0

    async def _flaky_ban(uid: str) -> supabase_admin_mod.SupabaseAdminResult:
        nonlocal ban_calls
        ban_calls += 1
        if ban_calls == 1:
            raise SupabaseAdminError("Supabase Admin API ban timed out", retryable=True)
        return supabase_admin_mod.SupabaseAdminResult(
            action="ban", status="applied", user_id=uid, status_code=200
        )

    monkeypatch.setattr(
        worker_mod,
        "ban_supabase_user",
        create_autospec(worker_mod.ban_supabase_user, side_effect=_flaky_ban),
    )

    worker = MemberRemovalWorker(worker_id="w-retry", stop_retry_s=0.0)
    assert await worker.process_one() == "failed"

    mid = fake_db.removals[row["removal_id"]]
    assert mid["runtime_stopped"] is True
    assert mid["supabase_synced"] is False
    assert mid["attempt_count"] == 1
    assert mid["lease_owner"] is None
    assert "SupabaseAdminError" in str(mid["last_error"])
    assert mid["next_retry_at"] == fake_db.now + timedelta(
        seconds=compute_removal_backoff_seconds(0)
    )

    assert await worker.process_one() is None

    fake_db.now = mid["next_retry_at"] + timedelta(seconds=1)
    assert await worker.process_one() == "processed"

    done = fake_db.removals[row["removal_id"]]
    assert done["supabase_synced"] is True
    assert done["step"] == "done"
    assert done["attempt_count"] == 0
    assert done["last_error"] is None
    assert stop_mock.await_count == 1
    assert ban_calls == 2


async def test_worker_local_mode_skips_supabase_http_and_lifecycle_start_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In ``local`` mode worker marks ``supabase_synced=True`` with zero HTTP calls; loop starts/wakes/stops cleanly."""
    fake_db = WorkerFakeDB()
    fake_db.patch_pools(monkeypatch)
    row = fake_db.add_removal(
        mode="seal_external",
        phase="sealed",
        step="pending_ops",
        runtime_stopped=True,
        coverage_unbound=True,
        supabase_synced=False,
    )

    monkeypatch.setattr(
        user_integrations_db,
        "list_user_purge_ledgers",
        create_autospec(user_integrations_db.list_user_purge_ledgers, return_value=[]),
    )
    monkeypatch.setattr(
        data_tokens_mod,
        "configured",
        create_autospec(data_tokens_mod.configured, return_value=False),
    )
    monkeypatch.setattr(
        worker_mod,
        "is_dalton_enabled",
        create_autospec(worker_mod.is_dalton_enabled, return_value=True),
    )
    monkeypatch.setattr(
        worker_mod,
        "is_supabase_admin_mode",
        create_autospec(worker_mod.is_supabase_admin_mode, return_value=False),
    )
    ban_mock = create_autospec(worker_mod.ban_supabase_user)
    monkeypatch.setattr(worker_mod, "ban_supabase_user", ban_mock)

    worker = MemberRemovalWorker(worker_id="w-local", poll_interval_s=30.0)
    task = worker.start()
    assert task is not None
    worker.wake()
    for _ in range(50):
        if fake_db.removals[row["removal_id"]]["step"] == "done":
            break
        await asyncio.sleep(0.01)
    await worker.stop()

    assert fake_db.removals[row["removal_id"]]["supabase_synced"] is True
    assert fake_db.removals[row["removal_id"]]["step"] == "done"
    ban_mock.assert_not_awaited()


async def test_setup_lifespan_mounts_member_removal_worker() -> None:
    """Verify ``src/server/app/setup.py`` mounts ``MemberRemovalWorker`` start and stop with DALTON-HOOK."""
    setup_path = (
        Path(__file__).resolve().parents[3] / "src" / "server" / "app" / "lifespan.py"
    )
    text = setup_path.read_text(encoding="utf-8")
    assert "DALTON-HOOK(member-removal)" in text
    assert "MemberRemovalWorker.get_instance().start()" in text
    assert "await MemberRemovalWorker.get_instance().stop()" in text


async def test_worker_slow_data_tokens_never_blocks_required_todos_and_renews_lease_between_items(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4 Fix 1:
    - Required todos (coverage_unbind, supabase_sync, runtime_stop) run BEFORE optional
      data_tokens revocation so 11 slow/refused computers (>120s lease) never starve them.
    - Lease is renewed after every processed todo and between each computer during
      data_tokens settlement; losing the lease ends the pass immediately while preserving
      already-committed todos.
    """
    # --- Part A: 11 slow/refused computers (>120s total) STILL let all 3 required todos finish ---
    fake_db = WorkerFakeDB()
    fake_db.patch_pools(monkeypatch)
    fake_db.workspaces[WS_COMP] = {
        "workspace_id": WS_COMP,
        "user_id": TARGET_UID,
        "created_at": fake_db.now,
    }
    fake_db.coverage_units[UNIT_COMP] = {
        "unit_id": UNIT_COMP,
        "kind": "company",
        "owner_user_id": TARGET_UID,
        "created_by_user_id": TARGET_UID,
        "lead_analyst_user_id": TARGET_UID,
        "workspace_id": WS_COMP,
        "status": "active",
    }
    for i in range(11):
        fake_db.data_tokens.append(
            {
                "computer_id": f"comp-slow-{i:02d}",
                "generation": 1,
                "revoke_until": fake_db.now + timedelta(hours=2),
                "revoke_users": [TARGET_UID],
            }
        )
    row_a = fake_db.add_removal(
        mode="trash_30d",
        phase="trashed",
        step="pending_ops",
        runtime_stopped=False,
        coverage_unbound=False,
        supabase_synced=False,
    )

    order: list[str] = []
    orig_unbind = coverage_units_db.unbind_member_coverage_units_for_removal
    orig_ban = worker_mod.ban_supabase_user
    orig_stop = worker_mod.stop_removed_member_work
    orig_settle = data_tokens_mod.settle

    async def _tracked_unbind(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        order.append("coverage_unbind")
        return await orig_unbind(*args, **kwargs)

    monkeypatch.setattr(
        coverage_units_db,
        "unbind_member_coverage_units_for_removal",
        create_autospec(orig_unbind, side_effect=_tracked_unbind),
    )
    monkeypatch.setattr(
        worker_mod,
        "is_supabase_admin_mode",
        create_autospec(worker_mod.is_supabase_admin_mode, return_value=True),
    )

    async def _tracked_ban(uid: str) -> supabase_admin_mod.SupabaseAdminResult:
        order.append("supabase_sync")
        return supabase_admin_mod.SupabaseAdminResult(
            action="ban", status="applied", user_id=uid, status_code=200
        )

    monkeypatch.setattr(
        worker_mod,
        "ban_supabase_user",
        create_autospec(orig_ban, side_effect=_tracked_ban),
    )

    async def _tracked_stop(*_a: Any, **_kw: Any) -> RuntimeStopReport:
        order.append("runtime_stop")
        return RuntimeStopReport(user_id=TARGET_UID, stopped_computers=1)

    monkeypatch.setattr(
        worker_mod,
        "stop_removed_member_work",
        create_autospec(orig_stop, side_effect=_tracked_stop),
    )
    monkeypatch.setattr(
        user_integrations_db,
        "list_user_purge_ledgers",
        create_autospec(user_integrations_db.list_user_purge_ledgers, return_value=[]),
    )
    monkeypatch.setattr(
        data_tokens_mod,
        "configured",
        create_autospec(data_tokens_mod.configured, return_value=True),
    )

    async def _slow_refused_settle(rev: Any) -> str:
        order.append(f"data_tokens:{rev.computer_id}")
        # Each computer takes 15s (11 * 15s = 165s > 120s lease!)
        fake_db.now += timedelta(seconds=15)
        return "refused"

    monkeypatch.setattr(
        data_tokens_mod,
        "settle",
        create_autospec(orig_settle, side_effect=_slow_refused_settle),
    )

    worker = MemberRemovalWorker(worker_id="w-order", lease_seconds=120, stop_retry_s=0.0)
    assert await worker.process_one() == "processed"

    done_a = fake_db.removals[row_a["removal_id"]]
    assert done_a["coverage_unbound"] is True
    assert done_a["supabase_synced"] is True
    assert done_a["runtime_stopped"] is True
    assert done_a["step"] == "done"
    # All three required todos completed BEFORE the first slow data_tokens call!
    assert order[:3] == ["coverage_unbind", "supabase_sync", "runtime_stop"]
    assert len(order) == 3 + 11

    # --- Part B: Per-computer lease renewal keeps lease alive past 120s when a required todo is pending ---
    fake_db_b = WorkerFakeDB()
    fake_db_b.patch_pools(monkeypatch)
    for i in range(3):
        fake_db_b.data_tokens.append(
            {
                "computer_id": f"comp-b-{i}",
                "generation": 1,
                "revoke_until": fake_db_b.now + timedelta(hours=2),
                "revoke_users": [TARGET_UID],
            }
        )
    row_b = fake_db_b.add_removal(
        mode="seal_external",
        phase="sealed",
        step="pending_ops",
        runtime_stopped=False,
        coverage_unbound=True,
        supabase_synced=False,
    )

    orig_renew = member_removals_db.renew_member_removal_lease
    renew_calls = 0

    async def _counting_renew(*args: Any, **kwargs: Any) -> bool:
        nonlocal renew_calls
        renew_calls += 1
        return await orig_renew(*args, **kwargs)

    monkeypatch.setattr(
        member_removals_db,
        "renew_member_removal_lease",
        create_autospec(orig_renew, side_effect=_counting_renew),
    )

    async def _unsettled_stop(*_a: Any, **_kw: Any) -> RuntimeStopReport:
        return RuntimeStopReport(user_id=TARGET_UID, remaining_commands=1)

    monkeypatch.setattr(
        worker_mod,
        "stop_removed_member_work",
        create_autospec(orig_stop, side_effect=_unsettled_stop),
    )

    async def _80s_settle(_rev: Any) -> str:
        # 3 computers * 80s = 240s > 120s lease; only succeeds because lease renews between computers!
        fake_db_b.now += timedelta(seconds=80)
        return "revoked"

    monkeypatch.setattr(
        data_tokens_mod,
        "settle",
        create_autospec(orig_settle, side_effect=_80s_settle),
    )

    worker_b = MemberRemovalWorker(worker_id="w-renew", lease_seconds=120, stop_retry_s=0.0)
    assert await worker_b.process_one() == "failed"

    mid_b = fake_db_b.removals[row_b["removal_id"]]
    assert mid_b["supabase_synced"] is True
    assert mid_b["runtime_stopped"] is False
    assert mid_b["summary_json"]["todo_state"]["data_tokens"]["status"] == "done"
    # Renewed after supabase_sync, before & after runtime_stop, and after each of the 3 computers!
    assert renew_calls >= 5

    # --- Part C: Failed lease renewal stops the pass immediately while preserving completed todos ---
    fake_db_c = WorkerFakeDB()
    fake_db_c.patch_pools(monkeypatch)
    fake_db_c.workspaces[WS_COMP] = {
        "workspace_id": WS_COMP,
        "user_id": TARGET_UID,
        "created_at": fake_db_c.now,
    }
    fake_db_c.coverage_units[UNIT_COMP] = {
        "unit_id": UNIT_COMP,
        "kind": "company",
        "owner_user_id": TARGET_UID,
        "created_by_user_id": TARGET_UID,
        "lead_analyst_user_id": TARGET_UID,
        "workspace_id": WS_COMP,
        "status": "active",
    }
    row_c = fake_db_c.add_removal(
        mode="trash_30d",
        phase="trashed",
        step="pending_ops",
        runtime_stopped=False,
        coverage_unbound=False,
        supabase_synced=False,
    )
    monkeypatch.setattr(
        member_removals_db,
        "renew_member_removal_lease",
        create_autospec(orig_renew, return_value=False),
    )
    ban_not_called = create_autospec(orig_ban)
    monkeypatch.setattr(worker_mod, "ban_supabase_user", ban_not_called)
    stop_not_called = create_autospec(orig_stop)
    monkeypatch.setattr(worker_mod, "stop_removed_member_work", stop_not_called)

    worker_c = MemberRemovalWorker(worker_id="w-lost", lease_seconds=120, stop_retry_s=0.0)
    assert await worker_c.process_one() == "lease_lost"

    # coverage_unbind committed BEFORE lease renewal failed -> remains durably saved;
    # subsequent todos did not run because the pass ended on failed renewal!
    assert fake_db_c.removals[row_c["removal_id"]]["coverage_unbound"] is True
    assert fake_db_c.removals[row_c["removal_id"]]["supabase_synced"] is False
    assert fake_db_c.removals[row_c["removal_id"]]["runtime_stopped"] is False
    ban_not_called.assert_not_awaited()
    stop_not_called.assert_not_awaited()


async def test_worker_row_next_retry_at_uses_earliest_absolute_deadline_not_relative_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4 Fix 4: Row-level ``next_retry_at`` is persisted as the earliest incomplete todo's
    exact absolute deadline, never shifted by time spent on subsequent todos before writeback."""
    fake_db = WorkerFakeDB()
    fake_db.patch_pools(monkeypatch)
    t0 = fake_db.now
    row = fake_db.add_removal(
        mode="trash_30d",
        phase="trashed",
        step="pending_ops",
        runtime_stopped=False,
        coverage_unbound=False,
        supabase_synced=False,
    )

    monkeypatch.setattr(
        user_integrations_db,
        "list_user_purge_ledgers",
        create_autospec(user_integrations_db.list_user_purge_ledgers, return_value=[]),
    )
    monkeypatch.setattr(
        data_tokens_mod,
        "configured",
        create_autospec(data_tokens_mod.configured, return_value=False),
    )
    # Todo 1 (coverage_unbind) fails at t0 -> its deadline is t0 + 15s
    monkeypatch.setattr(
        coverage_units_db,
        "unbind_member_coverage_units_for_removal",
        create_autospec(
            coverage_units_db.unbind_member_coverage_units_for_removal,
            side_effect=RuntimeError("transient lock timeout"),
        ),
    )
    # Todo 2 (supabase_sync) takes 45 seconds before succeeding -> DB clock reaches t0 + 45s
    monkeypatch.setattr(
        worker_mod,
        "is_supabase_admin_mode",
        create_autospec(worker_mod.is_supabase_admin_mode, return_value=True),
    )

    async def _slow_ban(uid: str) -> supabase_admin_mod.SupabaseAdminResult:
        fake_db.now += timedelta(seconds=45)
        return supabase_admin_mod.SupabaseAdminResult(
            action="ban", status="applied", user_id=uid, status_code=200
        )

    monkeypatch.setattr(
        worker_mod,
        "ban_supabase_user",
        create_autospec(worker_mod.ban_supabase_user, side_effect=_slow_ban),
    )
    # Todo 3 (runtime_stop) succeeds at t0 + 45s
    monkeypatch.setattr(
        worker_mod,
        "stop_removed_member_work",
        create_autospec(
            worker_mod.stop_removed_member_work,
            return_value=RuntimeStopReport(user_id=TARGET_UID),
        ),
    )

    worker = MemberRemovalWorker(worker_id="w-abs-retry", lease_seconds=120, stop_retry_s=0.0)
    assert await worker.process_one() == "failed"

    updated = fake_db.removals[row["removal_id"]]
    assert updated["supabase_synced"] is True
    assert updated["runtime_stopped"] is True
    assert updated["coverage_unbound"] is False
    # Written at t0 + 45s, yet next_retry_at MUST be the absolute deadline (~t0 + 15s),
    # NOT t0 + 45s + 15s = t0 + 60s!
    cov_deadline = datetime.fromisoformat(
        updated["summary_json"]["todo_state"]["coverage_unbind"]["next_retry_at"]
    )
    assert updated["next_retry_at"] == cov_deadline
    assert updated["next_retry_at"] <= t0 + timedelta(seconds=16)
    assert updated["next_retry_at"] < fake_db.now
