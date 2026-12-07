"""Unit tests for Lane 245 Step 2c: member restore, external unseal, durable coverage restore, and invite collision.

Covers all Step 2c acceptance criteria:
1. Immediate restore during slow/timing-out remote Supabase ban: ``restore_member``
   commits immediately with ``attempt_gen + 1``, cleared lease, ``runtime_stopped=TRUE``,
   and ``supabase_synced=FALSE`` (in ``supabase`` mode); stale worker lease renewal,
   todo commit, and failure writeback at the old ``attempt_gen`` are all fenced out,
   and a new worker pass converges ``unban_supabase_user`` -> ``supabase_synced=TRUE``.
2. Lock order (``acquire_catalog_shared_lock`` -> ``account_advisory_lock_key`` ->
   Level 0a ``dalton_user_roles FOR UPDATE`` -> ``lock_user_automations`` ->
   ``lock_user_profile``), in-lock actor admin re-verification (403), role/roster
   writeback (``dalton_user_roles``, ``dalton_members``, ``dalton_user_role_audit``
   with ``action='set_tier', previous_tier=None, new_tier=<previous_tier>``),
   post-commit cache invalidation + Redis broadcast, and personal secrets remaining cleared.
3. Simulated crash after restore commit leaving ``coverage_restored=FALSE``:
   ``MemberRemovalWorker`` scans ``phase='restored' AND NOT coverage_restored``,
   restores active unbound company & sector coverage units (rebuilding sector
   projections via ``sync_projection_to_latest_doc``), skips units already rebound
   by another user (with warning log), and fences commit on ``attempt_gen``
   (rolling back cleanly on stale ``attempt_gen``).
4. Automation restoration via ``decide_effective_state`` +
   ``AutomationScheduler.calculate_first_run``: active cron tasks get future
   ``next_run_at`` (skipping missed runs during sealed/trashed window), paused
   and disabled tasks keep their state, expired one-shots land on ``paused``,
   future one-shots land on ``active``, and completed one-shots stay ``completed``.
5. Expired ``trashed`` (``purge_after <= now``), ``purging``/``purged``,
   already-``restored``, ``transferring``, and missing ledger rows all raise
   :class:`MemberRestoreConflictError` (HTTP 409) with zero writes.
6. ``src/dalton/invites.py`` collision checks using ``get_active_removal_phase_by_email``:
   ``sealed`` returns HTTP 409 ``该邮箱的成员已封存，请在成员页恢复`` and ``trashed``
   returns HTTP 409 ``该邮箱的成员在回收站中，请在成员页撤回删除``, without creating
   an invite or redeeming a member.

All test doubles use ``unittest.mock.create_autospec``.
"""

from __future__ import annotations

import asyncio
import copy
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import create_autospec
from uuid import uuid4

import pytest
from fastapi import HTTPException
from psycopg import AsyncConnection, AsyncCursor

import src.dalton.access_tiers as access_tiers_mod
import src.dalton.auth.roles as roles_mod
import src.dalton.auth.supabase_admin as supabase_admin_mod
import src.dalton.credentials as credentials_mod
import src.dalton.database.automation_recycle as recycle_db
import src.dalton.database.coverage_units as coverage_units_db
import src.dalton.database.member_removals as member_removals_db
import src.dalton.database.members as members_db
import src.dalton.database.sector_members as sector_members_db
import src.dalton.database.team_model_catalog as catalog_db
import src.dalton.invites as invites_mod
import src.dalton.services.member_removal_state as removal_state_mod
import src.dalton.services.member_removal_worker as worker_mod
import src.dalton.services.member_restore as restore_mod
import src.server.database.automation as auto_db
import src.server.database.user_lock as user_lock_mod
from src.dalton.auth.sessions import account_advisory_lock_key
from src.dalton.services.member_removal_worker import MemberRemovalWorker
from src.dalton.services.member_restore import (
    MemberRestoreConflictError,
    restore_member,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.real_member_removal_ledger]

ADMIN_UID = "11111111-aaaa-4111-8111-111111111111"
NON_ADMIN_UID = "11111111-bbbb-4111-8111-111111111111"
TARGET_UID = "22222222-bbbb-4222-8222-222222222222"
OTHER_UID = "33333333-cccc-4333-8333-333333333333"

WS_COMP = "aaaaaaaa-1111-4111-8111-111111111111"
WS_SECTOR = "aaaaaaaa-2222-4222-8222-222222222222"
WS_OTHER = "aaaaaaaa-3333-4333-8333-333333333333"

UNIT_COMP = "bbbbbbbb-1111-4111-8111-111111111111"
UNIT_SECTOR = "bbbbbbbb-2222-4222-8222-222222222222"
UNIT_REBOUND = "bbbbbbbb-3333-4333-8333-333333333333"

AUTO_CRON_ACTIVE = "cccccccc-1111-4111-8111-111111111111"
AUTO_CRON_EXECUTING = "cccccccc-9999-4999-8999-999999999999"
AUTO_CRON_PAUSED = "cccccccc-2222-4222-8222-222222222222"
AUTO_DISABLED = "cccccccc-3333-4333-8333-333333333333"
AUTO_DISABLED_LEGACY = "cccccccc-8888-4888-8888-888888888888"
AUTO_ONCE_EXPIRED = "cccccccc-4444-4444-8444-444444444444"
AUTO_ONCE_FUTURE = "cccccccc-5555-4555-8555-555555555555"
AUTO_ONCE_COMPLETED = "cccccccc-6666-4666-8666-666666666666"
AUTO_PRICE_ACTIVE = "cccccccc-7777-4777-8777-777777777777"


# ---------------------------------------------------------------------------
# In-memory transactional fake DB built strictly with create_autospec
# ---------------------------------------------------------------------------


class RestoreFakeDB:
    """In-memory PostgreSQL fake supporting restore, worker claims, coverage units, and rollback."""

    def __init__(self) -> None:
        self.now = datetime(2026, 12, 6, 16, 0, 0, tzinfo=timezone.utc)
        self.roles: dict[str, dict[str, Any]] = {
            ADMIN_UID: {"user_id": ADMIN_UID, "tier": "admin", "granted_by": "bootstrap"},
            NON_ADMIN_UID: {"user_id": NON_ADMIN_UID, "tier": "internal", "granted_by": ADMIN_UID},
        }
        self.members: dict[str, dict[str, Any]] = {}
        self.local_credentials: dict[str, dict[str, Any]] = {}
        self.role_audit: list[dict[str, Any]] = []
        self.removals: dict[str, dict[str, Any]] = {}
        self.automations: dict[str, dict[str, Any]] = {}
        self.workspaces: dict[str, dict[str, Any]] = {}
        self.coverage_units: dict[str, dict[str, Any]] = {}
        self.knowledge_versions: list[dict[str, Any]] = []
        self.sector_members: list[dict[str, Any]] = []
        self.completed_once_schedules: set[tuple[str, datetime]] = set()
        self.active_price_claims: set[str] = set()

        self.events: list[str] = []
        self.advisory_locks: list[Any] = []
        self.sql_log: list[str] = []
        self.fail_on_sql_substring: str | None = None

    def _state(self) -> dict[str, Any]:
        return {
            "roles": self.roles,
            "members": self.members,
            "local_credentials": self.local_credentials,
            "role_audit": self.role_audit,
            "removals": self.removals,
            "automations": self.automations,
            "workspaces": self.workspaces,
            "coverage_units": self.coverage_units,
            "knowledge_versions": self.knowledge_versions,
            "sector_members": self.sector_members,
        }

    def _restore(self, snap: dict[str, Any]) -> None:
        for k, v in snap.items():
            setattr(self, k, v)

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
        name_snapshot: str | None = "Target Member",
        removed_at: datetime | None = None,
        purge_after: datetime | None = None,
        runtime_stopped: bool = False,
        supabase_synced: bool = False,
        coverage_unbound: bool = True,
        coverage_restored: bool = True,
        attempt_gen: int = 0,
        lease_owner: str | None = None,
        lease_expires_at: datetime | None = None,
        attempt_count: int = 0,
        next_retry_at: datetime | None = None,
        last_error: str | None = None,
        automation_snapshot: list[dict[str, Any]] | None = None,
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
            "email_snapshot": email_snapshot.strip().lower(),
            "name_snapshot": name_snapshot,
            "removed_at": removed_at or (self.now - timedelta(hours=2)),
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
            "last_error": last_error,
            "automation_snapshot": copy.deepcopy(automation_snapshot or []),
            "summary_json": copy.deepcopy(summary_json or {}),
            "updated_at": self.now,
        }
        self.removals[rid] = row
        return row

    def make_conn(self) -> Any:
        db = self
        conn = create_autospec(AsyncConnection, instance=True)
        tx_state: dict[str, bool] = {"mutated": False}

        async def _dispatch(sql: str, params: Any = None) -> list[dict[str, Any]]:
            compact = " ".join(sql.split())
            low = compact.lower()
            db.sql_log.append(compact)

            if db.fail_on_sql_substring and db.fail_on_sql_substring.lower() in low:
                raise RuntimeError(f"Injected failure on SQL matching {db.fail_on_sql_substring!r}")

            if low.startswith("set local lock_timeout"):
                return []

            if "select clock_timestamp() as db_now" in low:
                return [{"db_now": db.now}]

            if "pg_advisory_xact_lock" in low:
                if params is not None:
                    val = params[0] if isinstance(params, (tuple, list)) else params
                    if "dalton_supabase_sync:" in low:
                        db.advisory_locks.append(f"dalton_supabase_sync:{val}")
                        db.events.append(f"lock:supabase:{val}")
                    else:
                        db.advisory_locks.append(val)
                        db.events.append(f"lock:advisory:{val}")
                return [{"pg_advisory_xact_lock": None}]

            # Level 0a: dalton_user_roles FOR UPDATE
            if "from dalton_user_roles" in low and "for update" in low:
                db.events.append("lock:level0a_roles")
                ids = set(params[0]) if params else set()
                rows = [
                    copy.deepcopy(r)
                    for uid, r in sorted(db.roles.items(), key=lambda kv: kv[0])
                    if r["tier"] == "admin" or uid in ids
                ]
                return rows

            # Active removal phase lookup by target_user_id
            if "select phase from dalton_member_removals where target_user_id = %s" in low:
                db.events.append("sql:check_active_removal")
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

            # Active removal phase lookup by email_snapshot
            if "select phase from dalton_member_removals where email_snapshot" in low:
                norm_email = str(params[0]).strip().lower()
                for r in db.removals.values():
                    if r["email_snapshot"] == norm_email and r["phase"] in (
                        "transferring",
                        "sealed",
                        "trashed",
                        "purging",
                    ):
                        return [{"phase": r["phase"]}]
                return []

            # Atomic transition sealed / unexpired trashed -> restored
            if (
                low.startswith("update dalton_member_removals")
                and "set phase = 'restored'" in low
            ):
                assert isinstance(params, dict)
                uid = str(params["target_user_id"])
                actor = str(params["actor_user_id"])
                sb_synced = bool(params["supabase_synced"])
                for r in db.removals.values():
                    if r["target_user_id"] != uid:
                        continue
                    is_sealed = r["phase"] == "sealed"
                    is_valid_trashed = (
                        r["phase"] == "trashed"
                        and r["purge_after"] is not None
                        and r["purge_after"] > db.now
                    )
                    if not (is_sealed or is_valid_trashed):
                        continue
                    r["phase"] = "restored"
                    r["step"] = "done"
                    r["attempt_gen"] = int(r["attempt_gen"]) + 1
                    r["lease_owner"] = None
                    r["lease_expires_at"] = None
                    r["runtime_stopped"] = True
                    r["coverage_unbound"] = True
                    unbound_units = (r.get("summary_json") or {}).get("unbound_coverage_units")
                    r["coverage_restored"] = not (
                        isinstance(unbound_units, list) and len(unbound_units) > 0
                    )
                    r["supabase_synced"] = sb_synced
                    r["restored_by_user_id"] = actor
                    r["restored_at"] = db.now
                    r["settled_at"] = db.now
                    r["attempt_count"] = 0
                    r["last_error"] = None
                    summary = dict(r.get("summary_json") or {})
                    summary.pop("todo_state", None)
                    r["summary_json"] = summary
                    r["next_retry_at"] = db.now
                    r["updated_at"] = db.now
                    tx_state["mutated"] = True
                    db.events.append("sql:transition_restored")
                    return [copy.deepcopy(r)]
                return []

            # Latest ledger row for target_user_id
            if (
                "from dalton_member_removals" in low
                and "where target_user_id = %s" in low
                and "order by removed_at desc" in low
            ):
                uid = str(params[0])
                matching = [r for r in db.removals.values() if r["target_user_id"] == uid]
                if not matching:
                    return []
                matching.sort(key=lambda r: (r["removed_at"], r["removal_id"]), reverse=True)
                return [copy.deepcopy(matching[0])]

            # Immediate post-restore coverage_restored commit without lease
            if (
                low.startswith("update dalton_member_removals")
                and "set coverage_restored = true" in low
                and "and not coverage_restored" in low
            ):
                assert isinstance(params, dict)
                r = db.removals.get(str(params["removal_id"]))
                if (
                    r is None
                    or int(r["attempt_gen"]) != int(params["expected_attempt_gen"])
                    or r["phase"] != "restored"
                    or bool(r["coverage_restored"])
                    or (r["lease_expires_at"] is not None and r["lease_expires_at"] > db.now)
                ):
                    return []
                r["coverage_restored"] = True
                r["updated_at"] = db.now
                return [copy.deepcopy(r)]

            # Worker claim next member removal
            if (
                low.startswith("update dalton_member_removals")
                and "attempt_gen = attempt_gen + 1" in low
                and "lease_owner = %(worker_id)s" in low
            ):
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

            # Worker renew lease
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

            # Worker commit todo
            if (
                low.startswith("update dalton_member_removals")
                and "set runtime_stopped = coalesce" in low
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

            # Worker record failure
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

            # Plain SELECT from dalton_member_removals by removal_id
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

            # INSERT INTO dalton_user_roles
            if low.startswith("insert into dalton_user_roles"):
                uid, tier, granted_by = params
                db.roles[uid] = {
                    "user_id": uid,
                    "tier": tier,
                    "granted_by": granted_by,
                }
                return []

            # SELECT username FROM dalton_local_credentials
            if "from dalton_local_credentials" in low and "where user_id = %s" in low:
                cred = db.local_credentials.get(str(params[0]))
                return [copy.deepcopy(cred)] if cred else []

            # INSERT INTO dalton_members
            if low.startswith("insert into dalton_members"):
                email, username, source_or_actor = params[0], params[1], params[2]
                if email not in db.members:
                    db.members[email] = {
                        "email": email,
                        "username": username,
                        "source": "invite",
                        "invited_by_user_id": source_or_actor,
                    }
                return []

            # INSERT INTO dalton_user_role_audit
            if low.startswith("insert into dalton_user_role_audit"):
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
                return []

            # SELECT personal automations FOR UPDATE
            if "from automations" in low and "for update" in low:
                uid, auto_ids = params
                id_set = set(auto_ids)
                matched = [
                    copy.deepcopy(a)
                    for aid, a in sorted(db.automations.items())
                    if a["user_id"] == uid
                    and a.get("scope", "personal") != "company"
                    and a.get("deleted_at") is None
                    and aid in id_set
                ]
                return matched

            # UPDATE automations
            if low.startswith("update automations"):
                status, next_run_at, aid = params
                if aid in db.automations:
                    db.automations[aid]["status"] = status
                    db.automations[aid]["next_run_at"] = next_run_at
                return []

            # Coverage units SELECT FOR UPDATE (restore_member_coverage_units_from_snapshot)
            if "from dalton_coverage_units u" in low and "for update of u" in low:
                assert isinstance(params, dict)
                unit_ids = set(params.get("unit_ids") or ())
                db.events.append("sql:lock_coverage_units")
                rows = []
                for u in sorted(db.coverage_units.values(), key=lambda x: x["unit_id"]):
                    if u["unit_id"] in unit_ids:
                        rows.append(copy.deepcopy(u))
                return rows

            # Workspaces SELECT FOR UPDATE
            if "from workspaces w" in low and "for update" in low:
                ws_ids = set(params[0])
                db.events.append("sql:lock_workspaces")
                matched = [
                    copy.deepcopy(w)
                    for wid, w in db.workspaces.items()
                    if wid in ws_ids
                ]
                matched.sort(key=lambda w: (w.get("created_at", db.now), w["workspace_id"]))
                return matched

            # Post-workspace-lock occupancy check on dalton_coverage_units
            if (
                "select workspace_id::text as workspace_id, unit_id::text as unit_id" in low
                and "from dalton_coverage_units" in low
            ):
                ws_ids = set(params[0])
                db.events.append("sql:check_workspace_occupancy")
                return [
                    {
                        "workspace_id": u["workspace_id"],
                        "unit_id": u["unit_id"],
                    }
                    for u in db.coverage_units.values()
                    if u.get("status") == "active" and u.get("workspace_id") in ws_ids
                ]

            # UPDATE dalton_coverage_units (restore)
            if low.startswith("update dalton_coverage_units") and "workspace_id is null" in low:
                new_ws, new_owner, new_lead, uid = params
                u = db.coverage_units.get(str(uid))
                if u is not None and u["status"] == "active" and u["workspace_id"] is None:
                    u["workspace_id"] = new_ws
                    u["owner_user_id"] = new_owner
                    u["lead_analyst_user_id"] = new_lead
                    tx_state["mutated"] = True
                return []

            # Sector projection queries (sync_projection_to_latest_doc -> sync_members_projection)
            if "from dalton_knowledge_versions" in low and "doc_key = 'sector'" in low:
                ws_id = str(params[0])
                docs = [
                    d
                    for d in db.knowledge_versions
                    if d["workspace_id"] == ws_id
                    and d.get("doc_key") == "sector"
                    and d.get("schema_valid", True)
                ]
                docs.sort(key=lambda d: int(d["version_no"]), reverse=True)
                return [copy.deepcopy(docs[0])] if docs else []

            if "from dalton_coverage_units" in low and "kind = 'sector'" in low:
                ws_id = str(params[0])
                for u in db.coverage_units.values():
                    if (
                        u.get("workspace_id") == ws_id
                        and u.get("status") == "active"
                        and u.get("kind") == "sector"
                    ):
                        return [copy.deepcopy(u)]
                return []

            if low.startswith("delete from dalton_sector_members"):
                sid = str(params[0])
                db.sector_members = [m for m in db.sector_members if m["sector_unit_id"] != sid]
                tx_state["mutated"] = True
                return []

            if low.startswith("insert into dalton_sector_members"):
                tx_state["mutated"] = True
                db.sector_members.append(
                    {
                        "sector_unit_id": str(params[0]),
                        "member_id": str(params[1]),
                        "member_name": str(params[2]),
                        "ticker": params[3],
                        "company_unit_id": params[4],
                        "workspace_created": bool(params[5]),
                        "scope": params[6],
                        "reason": params[7],
                        "valid_until": params[8],
                        "position": int(params[9]),
                        "synced_version_no": int(params[10]),
                    }
                )
                return []

            raise AssertionError(f"Unhandled SQL in RestoreFakeDB: {compact}")

        async def _conn_execute(sql: str, params: Any = None) -> None:
            await _dispatch(sql, params)

        conn.execute.side_effect = _conn_execute

        @asynccontextmanager
        async def _cursor(*args: Any, **kwargs: Any):
            cur = create_autospec(AsyncCursor, instance=True)
            state: dict[str, Any] = {"rows": []}

            async def _cur_execute(sql: str, params: Any = None) -> None:
                state["rows"] = await _dispatch(sql, params)

            async def _fetchone() -> Any:
                return state["rows"][0] if state["rows"] else None

            async def _fetchall() -> list[Any]:
                return list(state["rows"])

            cur.execute.side_effect = _cur_execute
            cur.fetchone.side_effect = _fetchone
            cur.fetchall.side_effect = _fetchall
            yield cur

        conn.cursor.side_effect = _cursor

        @asynccontextmanager
        async def _tx():
            snap = copy.deepcopy(db._state())
            tx_state["mutated"] = False
            try:
                yield
            except BaseException:
                if tx_state["mutated"]:
                    db._restore(snap)
                raise

        conn.transaction.side_effect = _tx
        return conn

    def patch_all(self, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
        db = self

        @asynccontextmanager
        async def _get_db(conn: Any = None):
            if conn is not None:
                yield conn
                return
            yield db.make_conn()

        for mod in (
            restore_mod,
            worker_mod,
            member_removals_db,
            coverage_units_db,
            roles_mod,
            sector_members_db,
        ):
            monkeypatch.setattr(mod, "get_db_connection", _get_db)

        async def _acq_catalog(conn: Any) -> None:
            db.events.append("lock:catalog_shared")

        async def _lock_user_autos(user_id: str, *, conn: Any = None) -> None:
            db.events.append(f"lock:user_automations:{user_id}")

        async def _lock_user_prof(cur: Any, user_id: str) -> None:
            db.events.append(f"lock:user_profile:{user_id}")

        async def _once_completed(aid: str, when: Any, *, conn: Any) -> bool:
            return (str(aid), when) in db.completed_once_schedules

        async def _price_claim(aid: str, *, conn: Any) -> bool:
            return str(aid) in db.active_price_claims

        monkeypatch.setattr(
            restore_mod,
            "acquire_catalog_shared_lock",
            create_autospec(catalog_db.acquire_catalog_shared_lock, side_effect=_acq_catalog),
        )
        monkeypatch.setattr(
            worker_mod,
            "acquire_catalog_shared_lock",
            create_autospec(catalog_db.acquire_catalog_shared_lock, side_effect=_acq_catalog),
        )
        monkeypatch.setattr(
            auto_db,
            "lock_user_automations",
            create_autospec(auto_db.lock_user_automations, side_effect=_lock_user_autos),
        )
        monkeypatch.setattr(
            restore_mod,
            "lock_user_profile",
            create_autospec(user_lock_mod.lock_user_profile, side_effect=_lock_user_prof),
        )
        monkeypatch.setattr(
            recycle_db,
            "once_schedule_completed",
            create_autospec(recycle_db.once_schedule_completed, side_effect=_once_completed),
        )
        monkeypatch.setattr(
            recycle_db,
            "has_active_price_claim",
            create_autospec(recycle_db.has_active_price_claim, side_effect=_price_claim),
        )

        inv_removal = create_autospec(removal_state_mod.invalidate_member_removal_cache)
        inv_role = create_autospec(access_tiers_mod.invalidate_role_cache)
        inv_members = create_autospec(invites_mod.invalidate_team_members_cache)
        inv_creds = create_autospec(credentials_mod.invalidate_local_credential_cache)
        pub_changed = create_autospec(removal_state_mod.publish_member_removal_changed)
        wake_mock = create_autospec(restore_mod._wake_removal_worker)

        monkeypatch.setattr(restore_mod, "invalidate_member_removal_cache", inv_removal)
        monkeypatch.setattr(access_tiers_mod, "invalidate_role_cache", inv_role)
        monkeypatch.setattr(invites_mod, "invalidate_team_members_cache", inv_members)
        monkeypatch.setattr(credentials_mod, "invalidate_local_credential_cache", inv_creds)
        monkeypatch.setattr(restore_mod, "publish_member_removal_changed", pub_changed)
        monkeypatch.setattr(restore_mod, "_wake_removal_worker", wake_mock)

        return {
            "invalidate_removal": inv_removal,
            "invalidate_role": inv_role,
            "invalidate_members": inv_members,
            "invalidate_creds": inv_creds,
            "publish_changed": pub_changed,
            "wake_worker": wake_mock,
        }


# ---------------------------------------------------------------------------
# 1. Core restore_member behavior: lock order, auth checks, role/roster writeback
# ---------------------------------------------------------------------------


async def test_restore_sealed_external_member_local_mode_and_lock_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Restoring a ``sealed`` external member in ``local`` mode writes back role, roster, audit, and invalidates caches."""
    db = RestoreFakeDB()
    mocks = db.patch_all(monkeypatch)
    monkeypatch.setattr(
        restore_mod,
        "get_dalton_auth_mode",
        create_autospec(restore_mod.get_dalton_auth_mode, return_value="local"),
    )
    db.local_credentials[TARGET_UID] = {"user_id": TARGET_UID, "username": "ext_alice"}
    row = db.add_removal(
        mode="seal_external",
        phase="sealed",
        step="pending_ops",
        previous_tier="external",
        email_snapshot="ext@example.com",
        runtime_stopped=False,
        supabase_synced=True,
        coverage_unbound=True,
        coverage_restored=True,
        attempt_gen=2,
        lease_owner="old-worker",
        lease_expires_at=db.now + timedelta(seconds=60),
    )

    result = await restore_member(TARGET_UID, ADMIN_UID, client_ip="10.0.0.5")

    assert result["removal_id"] == row["removal_id"]
    assert result["phase"] == "restored"
    assert result["step"] == "done"
    assert result["attempt_gen"] == 3
    assert result["lease_owner"] is None
    assert result["lease_expires_at"] is None
    assert result["runtime_stopped"] is True
    assert result["coverage_unbound"] is True
    assert result["coverage_restored"] is True
    assert result["supabase_synced"] is True
    assert result["restored_by_user_id"] == ADMIN_UID
    assert result["restored_at"] == db.now

    # Lock order: catalog_shared -> account_advisory_lock -> Level 0a roles -> actor check -> ledger update
    expected_lock = f"lock:advisory:{account_advisory_lock_key(TARGET_UID)}"
    assert db.events[:5] == [
        "lock:catalog_shared",
        expected_lock,
        "lock:level0a_roles",
        "sql:check_active_removal",
        "sql:transition_restored",
    ]

    # Role, roster, and append-only audit written back in same tx
    assert db.roles[TARGET_UID]["tier"] == "external"
    assert db.roles[TARGET_UID]["granted_by"] == ADMIN_UID
    assert db.members["ext@example.com"]["username"] == "ext_alice"
    assert db.role_audit == [
        {
            "target_user_id": TARGET_UID,
            "actor_user_id": ADMIN_UID,
            "action": "set_tier",
            "previous_tier": None,
            "new_tier": "external",
            "client_ip": "10.0.0.5",
        }
    ]

    # Post-commit cache invalidations + Redis publish; local mode with coverage_restored=True needs no worker wake
    mocks["invalidate_removal"].assert_called_once_with(TARGET_UID)
    mocks["invalidate_role"].assert_called_once_with(TARGET_UID)
    mocks["invalidate_members"].assert_called_once_with()
    mocks["invalidate_creds"].assert_called_once_with()
    mocks["publish_changed"].assert_awaited_once_with(TARGET_UID)
    mocks["wake_worker"].assert_not_called()


async def test_restore_rejects_non_admin_or_removed_actor_with_403(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In-lock actor admin re-verification rejects non-admin and actively-removed admins with HTTP 403."""
    db = RestoreFakeDB()
    db.patch_all(monkeypatch)
    monkeypatch.setattr(
        restore_mod,
        "get_dalton_auth_mode",
        create_autospec(restore_mod.get_dalton_auth_mode, return_value="local"),
    )
    row = db.add_removal(mode="seal_external", phase="sealed", previous_tier="external")

    with pytest.raises(HTTPException) as exc_non_admin:
        await restore_member(TARGET_UID, NON_ADMIN_UID)
    assert exc_non_admin.value.status_code == 403
    assert db.removals[row["removal_id"]]["phase"] == "sealed"

    # Admin currently in an active removal phase is also rejected inside lock
    db.add_removal(
        target_user_id=ADMIN_UID,
        actor_user_id=OTHER_UID,
        mode="trash_30d",
        phase="trashed",
        previous_tier="admin",
        email_snapshot="admin@example.com",
        purge_after=db.now + timedelta(days=30),
    )
    with pytest.raises(HTTPException) as exc_removed_admin:
        await restore_member(TARGET_UID, ADMIN_UID)
    assert exc_removed_admin.value.status_code == 403
    assert db.removals[row["removal_id"]]["phase"] == "sealed"


# ---------------------------------------------------------------------------
# 2. Expired / non-restorable / missing ledger rows -> HTTP 409
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("phase", "purge_delta_s", "expected_reason"),
    [
        ("trashed", -1, "expired"),
        ("trashed", 0, "expired"),
        ("purging", -60, "expired"),
        ("purged", -3600, "expired"),
        ("restored", None, "not_restorable"),
        ("transferring", None, "not_restorable"),
        ("completed", None, "not_restorable"),
    ],
)
async def test_restore_expired_or_unrestorable_phase_raises_409(
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
    purge_delta_s: int | None,
    expected_reason: str,
) -> None:
    """Expired ``trashed`` (``purge_after <= now``) and non-restorable phases raise 409 without mutations."""
    db = RestoreFakeDB()
    mocks = db.patch_all(monkeypatch)
    monkeypatch.setattr(
        restore_mod,
        "get_dalton_auth_mode",
        create_autospec(restore_mod.get_dalton_auth_mode, return_value="local"),
    )
    purge_after = (
        db.now + timedelta(seconds=purge_delta_s) if purge_delta_s is not None else None
    )
    row = db.add_removal(
        mode="trash_30d",
        phase=phase,
        previous_tier="internal",
        purge_after=purge_after,
    )

    with pytest.raises(MemberRestoreConflictError) as exc_info:
        await restore_member(TARGET_UID, ADMIN_UID)
    assert exc_info.value.status_code == 409
    assert exc_info.value.reason == expected_reason
    assert db.removals[row["removal_id"]]["phase"] == phase
    assert TARGET_UID not in db.roles
    assert db.role_audit == []
    mocks["publish_changed"].assert_not_awaited()


async def test_restore_missing_ledger_row_raises_409(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Restoring a user with no ledger row raises 409 with reason ``not_found``."""
    db = RestoreFakeDB()
    db.patch_all(monkeypatch)
    monkeypatch.setattr(
        restore_mod,
        "get_dalton_auth_mode",
        create_autospec(restore_mod.get_dalton_auth_mode, return_value="local"),
    )

    with pytest.raises(MemberRestoreConflictError) as exc_info:
        await restore_member(TARGET_UID, ADMIN_UID)
    assert exc_info.value.status_code == 409
    assert exc_info.value.reason == "not_found"


# ---------------------------------------------------------------------------
# 3. Remote Supabase ban timeout race + attempt_gen fencing + unban convergence
# ---------------------------------------------------------------------------


async def test_restore_succeeds_during_slow_supabase_ban_and_fences_stale_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Restore commits immediately while a worker's Supabase ban is slow/timing out; stale worker is fenced out and next pass unbans."""
    db = RestoreFakeDB()
    mocks = db.patch_all(monkeypatch)
    monkeypatch.setattr(
        restore_mod,
        "get_dalton_auth_mode",
        create_autospec(restore_mod.get_dalton_auth_mode, return_value="supabase"),
    )
    monkeypatch.setattr(
        worker_mod,
        "is_supabase_admin_mode",
        create_autospec(worker_mod.is_supabase_admin_mode, return_value=True),
    )

    row = db.add_removal(
        mode="seal_external",
        phase="sealed",
        step="pending_ops",
        previous_tier="external",
        email_snapshot="ext@example.com",
        runtime_stopped=True,
        coverage_unbound=True,
        supabase_synced=False,
        summary_json={
            "todo_state": {
                "supabase_sync": {
                    "status": "retry_pending",
                    "attempts": 2,
                    "next_retry_at": (db.now + timedelta(seconds=60)).isoformat(),
                    "last_error": "ReadTimeout",
                }
            }
        },
    )

    # Worker A claims the sealed row at attempt_gen = 1 and starts a slow ban HTTP call.
    claimed_a = await member_removals_db.claim_next_member_removal(
        worker_id="worker-a", lease_seconds=120
    )
    assert claimed_a is not None
    assert int(claimed_a["attempt_gen"]) == 1

    ban_started = asyncio.Event()
    release_ban = asyncio.Event()

    async def _slow_ban(uid: str) -> supabase_admin_mod.SupabaseAdminResult:
        ban_started.set()
        await release_ban.wait()
        return supabase_admin_mod.SupabaseAdminResult(
            action="ban", status="applied", user_id=uid, status_code=200
        )

    ban_mock = create_autospec(worker_mod.ban_supabase_user, side_effect=_slow_ban)
    unban_mock = create_autospec(
        worker_mod.unban_supabase_user,
        return_value=supabase_admin_mod.SupabaseAdminResult(
            action="unban", status="applied", user_id=TARGET_UID, status_code=200
        ),
    )
    monkeypatch.setattr(worker_mod, "ban_supabase_user", ban_mock)
    monkeypatch.setattr(worker_mod, "unban_supabase_user", unban_mock)

    worker_a = MemberRemovalWorker(worker_id="worker-a", stop_retry_s=0.0)
    worker_a_task = asyncio.create_task(
        worker_a._run_supabase_sync_todo(claimed_a, todo_state={})
    )
    await ban_started.wait()

    # While ban HTTP is stalled, admin restores the member IMMEDIATELY!
    restored = await restore_member(TARGET_UID, ADMIN_UID)
    assert restored["phase"] == "restored"
    assert restored["step"] == "done"
    assert restored["attempt_gen"] == 2
    assert restored["lease_owner"] is None
    assert restored["runtime_stopped"] is True
    assert restored["supabase_synced"] is False
    # Old ban backoff todo_state was cleared so unban is immediately due!
    assert "todo_state" not in (restored.get("summary_json") or {})
    mocks["wake_worker"].assert_called_once_with()

    # Release the slow ban -> Worker A's commit is fenced out (LeaseLostError)!
    release_ban.set()
    with pytest.raises(worker_mod.LeaseLostError):
        await worker_a_task

    # Stale Worker A's lease renewal and failure writeback at attempt_gen=1 also fail!
    assert (
        await member_removals_db.renew_member_removal_lease(
            removal_id=row["removal_id"],
            expected_attempt_gen=1,
            expected_phase="sealed",
            expected_step="pending_ops",
        )
        is False
    )
    assert (
        await member_removals_db.record_member_removal_failure(
            removal_id=row["removal_id"],
            expected_attempt_gen=1,
            expected_phase="sealed",
            expected_step="pending_ops",
            error_message="ban timeout",
            backoff_seconds=30,
        )
        is None
    )

    # Worker B claims the restored row at attempt_gen=3 and converges Supabase unban immediately!
    worker_b = MemberRemovalWorker(worker_id="worker-b", stop_retry_s=0.0)
    outcome = await worker_b.process_one()
    assert outcome == "processed"
    unban_mock.assert_awaited_once_with(TARGET_UID)

    final_row = db.removals[row["removal_id"]]
    assert final_row["phase"] == "restored"
    assert final_row["attempt_gen"] == 3
    assert final_row["supabase_synced"] is True
    assert final_row["lease_owner"] is None


# ---------------------------------------------------------------------------
# 4. Automation restoration: original active/paused intent & skip missed runs
# ---------------------------------------------------------------------------


async def test_restore_automations_preserves_intent_and_skips_sealed_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Restoring personal automations uses ``decide_effective_state`` + ``calculate_first_run`` and skips missed runs."""
    db = RestoreFakeDB()
    db.patch_all(monkeypatch)
    monkeypatch.setattr(
        restore_mod,
        "get_dalton_auth_mode",
        create_autospec(restore_mod.get_dalton_auth_mode, return_value="local"),
    )

    future_cron_run = db.now + timedelta(hours=3)
    calc_mock = create_autospec(
        restore_mod.AutomationScheduler.calculate_first_run,
        return_value=future_cron_run,
    )
    monkeypatch.setattr(
        restore_mod.AutomationScheduler,
        "calculate_first_run",
        calc_mock,
    )

    past_once = db.now - timedelta(days=2)
    future_once = db.now + timedelta(days=3)
    completed_once = db.now - timedelta(days=5)
    paused_kept_next = db.now + timedelta(hours=6)

    # Seed paused automations (as left by Phase 1)
    db.automations = {
        AUTO_CRON_ACTIVE: {
            "automation_id": AUTO_CRON_ACTIVE,
            "user_id": TARGET_UID,
            "scope": "personal",
            "deleted_at": None,
            "status": "paused",
            "trigger_type": "cron",
            "cron_expression": "0 9 * * *",
            "timezone": "Asia/Shanghai",
            "next_run_at": None,
            "disable_reason": None,
        },
        AUTO_CRON_EXECUTING: {
            "automation_id": AUTO_CRON_EXECUTING,
            "user_id": TARGET_UID,
            "scope": "personal",
            "deleted_at": None,
            "status": "paused",
            "trigger_type": "cron",
            "cron_expression": "30 9 * * *",
            "timezone": "UTC",
            "next_run_at": None,
            "disable_reason": None,
        },
        AUTO_CRON_PAUSED: {
            "automation_id": AUTO_CRON_PAUSED,
            "user_id": TARGET_UID,
            "scope": "personal",
            "deleted_at": None,
            "status": "paused",
            "trigger_type": "cron",
            "cron_expression": "0 10 * * *",
            "timezone": "UTC",
            "next_run_at": None,
            "disable_reason": "stale_reason_ignored_for_paused",
        },
        AUTO_DISABLED: {
            "automation_id": AUTO_DISABLED,
            "user_id": TARGET_UID,
            "scope": "personal",
            "deleted_at": None,
            "status": "paused",
            "trigger_type": "cron",
            "cron_expression": "0 11 * * *",
            "timezone": "UTC",
            "next_run_at": None,
            "disable_reason": "model_retired",
        },
        AUTO_DISABLED_LEGACY: {
            "automation_id": AUTO_DISABLED_LEGACY,
            "user_id": TARGET_UID,
            "scope": "personal",
            "deleted_at": None,
            "status": "paused",
            "trigger_type": "cron",
            "cron_expression": "0 12 * * *",
            "timezone": "UTC",
            "next_run_at": None,
            "disable_reason": None,
        },
        AUTO_ONCE_EXPIRED: {
            "automation_id": AUTO_ONCE_EXPIRED,
            "user_id": TARGET_UID,
            "scope": "personal",
            "deleted_at": None,
            "status": "paused",
            "trigger_type": "once",
            "cron_expression": None,
            "timezone": "UTC",
            "next_run_at": None,
            "disable_reason": None,
        },
        AUTO_ONCE_FUTURE: {
            "automation_id": AUTO_ONCE_FUTURE,
            "user_id": TARGET_UID,
            "scope": "personal",
            "deleted_at": None,
            "status": "paused",
            "trigger_type": "once",
            "cron_expression": None,
            "timezone": "UTC",
            "next_run_at": None,
            "disable_reason": None,
        },
        AUTO_ONCE_COMPLETED: {
            "automation_id": AUTO_ONCE_COMPLETED,
            "user_id": TARGET_UID,
            "scope": "personal",
            "deleted_at": None,
            "status": "paused",
            "trigger_type": "once",
            "cron_expression": None,
            "timezone": "UTC",
            "next_run_at": None,
            "disable_reason": None,
        },
        AUTO_PRICE_ACTIVE: {
            "automation_id": AUTO_PRICE_ACTIVE,
            "user_id": TARGET_UID,
            "scope": "personal",
            "deleted_at": None,
            "status": "paused",
            "trigger_type": "price",
            "cron_expression": None,
            "timezone": "UTC",
            "next_run_at": None,
            "disable_reason": None,
        },
    }

    snapshot = [
        {
            "automation_id": AUTO_CRON_ACTIVE,
            "previous_status": "active",
            "desired_status": "active",
            "trigger_type": "cron",
            "cron_expression": "0 9 * * *",
            "timezone": "Asia/Shanghai",
            "next_run_at": (db.now - timedelta(days=5)).isoformat(),
            "disable_reason": None,
        },
        {
            "automation_id": AUTO_CRON_EXECUTING,
            "previous_status": "executing",
            "desired_status": "paused",
            "trigger_type": "cron",
            "cron_expression": "30 9 * * *",
            "timezone": "UTC",
            "next_run_at": (db.now - timedelta(days=1)).isoformat(),
            "disable_reason": None,
        },
        {
            "automation_id": AUTO_CRON_PAUSED,
            "previous_status": "paused",
            "desired_status": "paused",
            "trigger_type": "cron",
            "cron_expression": "0 10 * * *",
            "timezone": "UTC",
            "next_run_at": paused_kept_next.isoformat(),
            "disable_reason": "stale_reason_ignored_for_paused",
        },
        {
            "automation_id": AUTO_DISABLED,
            "previous_status": "disabled",
            "desired_status": "paused",
            "trigger_type": "cron",
            "cron_expression": "0 11 * * *",
            "timezone": "UTC",
            "next_run_at": None,
            "disable_reason": "model_retired",
        },
        {
            "automation_id": AUTO_DISABLED_LEGACY,
            "previous_status": "disabled",
            "desired_status": "paused",
            "trigger_type": "cron",
            "cron_expression": "0 12 * * *",
            "timezone": "UTC",
            "next_run_at": None,
            "disable_reason": None,
        },
        {
            "automation_id": AUTO_ONCE_EXPIRED,
            "previous_status": "active",
            "desired_status": "active",
            "trigger_type": "once",
            "cron_expression": None,
            "timezone": "UTC",
            "next_run_at": past_once.isoformat(),
            "disable_reason": None,
        },
        {
            "automation_id": AUTO_ONCE_FUTURE,
            "previous_status": "active",
            "desired_status": "active",
            "trigger_type": "once",
            "cron_expression": None,
            "timezone": "UTC",
            "next_run_at": future_once.isoformat(),
            "disable_reason": None,
        },
        {
            "automation_id": AUTO_ONCE_COMPLETED,
            "previous_status": "completed",
            "desired_status": "paused",
            "trigger_type": "once",
            "cron_expression": None,
            "timezone": "UTC",
            "next_run_at": completed_once.isoformat(),
            "disable_reason": None,
        },
        {
            "automation_id": AUTO_PRICE_ACTIVE,
            "previous_status": "active",
            "desired_status": "active",
            "trigger_type": "price",
            "cron_expression": None,
            "timezone": "UTC",
            "next_run_at": None,
            "disable_reason": None,
        },
    ]

    db.add_removal(
        mode="trash_30d",
        phase="trashed",
        step="done",
        previous_tier="internal",
        purge_after=db.now + timedelta(days=20),
        runtime_stopped=True,
        supabase_synced=True,
        coverage_unbound=True,
        automation_snapshot=snapshot,
    )

    await restore_member(TARGET_UID, ADMIN_UID)

    # Active and executing crons recalculated strictly in the future (skipping missed runs)
    assert calc_mock.call_count == 2
    calc_mock.assert_any_call("0 9 * * *", "Asia/Shanghai")
    calc_mock.assert_any_call("30 9 * * *", "UTC")
    assert db.automations[AUTO_CRON_ACTIVE]["status"] == "active"
    assert db.automations[AUTO_CRON_ACTIVE]["next_run_at"] == future_cron_run
    assert db.automations[AUTO_CRON_EXECUTING]["status"] == "active"
    assert db.automations[AUTO_CRON_EXECUTING]["next_run_at"] == future_cron_run

    # Originally paused stays paused regardless of disable_reason and preserves original next_run_at
    assert db.automations[AUTO_CRON_PAUSED]["status"] == "paused"
    assert db.automations[AUTO_CRON_PAUSED]["next_run_at"] == paused_kept_next

    # Disabled stays disabled (both with disable_reason and legacy disable_reason IS NULL)
    assert db.automations[AUTO_DISABLED]["status"] == "disabled"
    assert db.automations[AUTO_DISABLED]["next_run_at"] is None
    assert db.automations[AUTO_DISABLED_LEGACY]["status"] == "disabled"
    assert db.automations[AUTO_DISABLED_LEGACY]["next_run_at"] is None

    # Expired once-shot lands on paused with next_run_at cleared (skips missed schedule)
    assert db.automations[AUTO_ONCE_EXPIRED]["status"] == "paused"
    assert db.automations[AUTO_ONCE_EXPIRED]["next_run_at"] is None

    # Future once-shot lands on active with original future time
    assert db.automations[AUTO_ONCE_FUTURE]["status"] == "active"
    assert db.automations[AUTO_ONCE_FUTURE]["next_run_at"] == future_once

    # Completed once-shot stays completed
    assert db.automations[AUTO_ONCE_COMPLETED]["status"] == "completed"
    assert db.automations[AUTO_ONCE_COMPLETED]["next_run_at"] is None

    # Active price trigger lands on active
    assert db.automations[AUTO_PRICE_ACTIVE]["status"] == "active"
    assert db.automations[AUTO_PRICE_ACTIVE]["next_run_at"] is None

    # Lock order included lock_user_automations -> lock_user_profile
    idx_auto = db.events.index(f"lock:user_automations:{TARGET_UID}")
    idx_prof = db.events.index(f"lock:user_profile:{TARGET_UID}")
    assert idx_auto < idx_prof


# ---------------------------------------------------------------------------
# 5. Coverage restoration: immediate post-commit + crash fallback by Worker
# ---------------------------------------------------------------------------


def _seed_unbound_coverage_scenario(db: RestoreFakeDB) -> dict[str, Any]:
    db.workspaces[WS_COMP] = {
        "workspace_id": WS_COMP,
        "user_id": TARGET_UID,
        "status": "stopped",
        "created_at": db.now - timedelta(days=10),
    }
    db.workspaces[WS_SECTOR] = {
        "workspace_id": WS_SECTOR,
        "user_id": TARGET_UID,
        "status": "stopped",
        "created_at": db.now - timedelta(days=9),
    }
    db.workspaces[WS_OTHER] = {
        "workspace_id": WS_OTHER,
        "user_id": OTHER_UID,
        "status": "stopped",
        "created_at": db.now - timedelta(days=8),
    }
    db.coverage_units = {
        UNIT_COMP: {
            "unit_id": UNIT_COMP,
            "kind": "company",
            "status": "active",
            "owner_user_id": ADMIN_UID,
            "lead_analyst_user_id": ADMIN_UID,
            "workspace_id": None,
        },
        UNIT_SECTOR: {
            "unit_id": UNIT_SECTOR,
            "kind": "sector",
            "status": "active",
            "owner_user_id": ADMIN_UID,
            "lead_analyst_user_id": ADMIN_UID,
            "workspace_id": None,
        },
        # Rebound by someone else while target was in trash -> must be skipped!
        UNIT_REBOUND: {
            "unit_id": UNIT_REBOUND,
            "kind": "company",
            "status": "active",
            "owner_user_id": OTHER_UID,
            "lead_analyst_user_id": OTHER_UID,
            "workspace_id": WS_OTHER,
        },
    }
    db.knowledge_versions.append(
        {
            "workspace_id": WS_SECTOR,
            "doc_key": "sector",
            "schema_valid": True,
            "version_no": 4,
            "content": {
                "members": [
                    {"id": "nvda-1", "name": "NVIDIA", "ticker": "NVDA"},
                    {"id": "amd-2", "name": "AMD", "ticker": "AMD"},
                ]
            },
        }
    )
    return db.add_removal(
        mode="trash_30d",
        phase="trashed",
        step="done",
        previous_tier="internal",
        purge_after=db.now + timedelta(days=25),
        runtime_stopped=True,
        supabase_synced=True,
        coverage_unbound=True,
        coverage_restored=True,
        summary_json={
            "unbound_coverage_units": [
                {
                    "unit_id": UNIT_COMP,
                    "kind": "company",
                    "workspace_id": WS_COMP,
                    "owner_user_id": TARGET_UID,
                    "lead_analyst_user_id": TARGET_UID,
                },
                {
                    "unit_id": UNIT_SECTOR,
                    "kind": "sector",
                    "workspace_id": WS_SECTOR,
                    "owner_user_id": TARGET_UID,
                    "lead_analyst_user_id": TARGET_UID,
                },
                {
                    "unit_id": UNIT_REBOUND,
                    "kind": "company",
                    "workspace_id": WS_COMP,
                    "owner_user_id": TARGET_UID,
                    "lead_analyst_user_id": TARGET_UID,
                },
            ]
        },
    )


async def test_restore_immediately_restores_coverage_units_and_rebuilds_sector_projection(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Immediate post-commit transaction restores unbound units, rebuilds sector projection, skips rebound units."""
    db = RestoreFakeDB()
    db.patch_all(monkeypatch)
    monkeypatch.setattr(
        restore_mod,
        "get_dalton_auth_mode",
        create_autospec(restore_mod.get_dalton_auth_mode, return_value="local"),
    )
    row = _seed_unbound_coverage_scenario(db)

    with caplog.at_level(logging.WARNING, logger="src.dalton.database.coverage_units"):
        result = await restore_member(TARGET_UID, ADMIN_UID)

    assert result["phase"] == "restored"
    assert result["coverage_restored"] is True
    assert db.removals[row["removal_id"]]["coverage_restored"] is True

    # Company & sector units restored to original workspace/owner/lead
    assert db.coverage_units[UNIT_COMP]["workspace_id"] == WS_COMP
    assert db.coverage_units[UNIT_COMP]["owner_user_id"] == TARGET_UID
    assert db.coverage_units[UNIT_COMP]["lead_analyst_user_id"] == TARGET_UID

    assert db.coverage_units[UNIT_SECTOR]["workspace_id"] == WS_SECTOR
    assert db.coverage_units[UNIT_SECTOR]["owner_user_id"] == TARGET_UID
    assert db.coverage_units[UNIT_SECTOR]["lead_analyst_user_id"] == TARGET_UID

    # Sector projection rebuilt from latest valid sector document
    assert [(m["member_id"], m["ticker"]) for m in db.sector_members] == [
        ("nvda-1", "NVDA"),
        ("amd-2", "AMD"),
    ]
    assert f"dalton:kv:{WS_SECTOR}:sector" in db.advisory_locks

    # Already-rebound unit untouched + warning logged
    assert db.coverage_units[UNIT_REBOUND]["workspace_id"] == WS_OTHER
    assert db.coverage_units[UNIT_REBOUND]["owner_user_id"] == OTHER_UID
    assert UNIT_REBOUND in caplog.text


async def test_crash_after_restore_commit_recovered_durably_by_worker(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Simulated crash right after restore commit leaves ``coverage_restored=False``; Worker restores bindings durably."""
    db = RestoreFakeDB()
    mocks = db.patch_all(monkeypatch)
    monkeypatch.setattr(
        restore_mod,
        "get_dalton_auth_mode",
        create_autospec(restore_mod.get_dalton_auth_mode, return_value="local"),
    )
    row = _seed_unbound_coverage_scenario(db)

    # Simulate crash/failure during the immediate post-commit coverage restore tx
    async def _crash_immediate(restored_row: dict[str, Any]) -> dict[str, Any]:
        # Simulate the process dying before tx 2 commits (returns row with coverage_restored=False)
        return restored_row

    monkeypatch.setattr(
        restore_mod,
        "_restore_coverage_units_post_commit",
        create_autospec(restore_mod._restore_coverage_units_post_commit, side_effect=_crash_immediate),
    )

    after_crash = await restore_member(TARGET_UID, ADMIN_UID)
    assert after_crash["phase"] == "restored"
    assert after_crash["coverage_restored"] is False
    assert db.coverage_units[UNIT_COMP]["workspace_id"] is None
    assert db.coverage_units[UNIT_SECTOR]["workspace_id"] is None
    assert db.sector_members == []
    mocks["wake_worker"].assert_called_once_with()

    # Worker restarts, scans `phase='restored' AND NOT coverage_restored`, and completes recovery!
    worker = MemberRemovalWorker(worker_id="w-recover", stop_retry_s=0.0)
    with caplog.at_level(logging.WARNING, logger="src.dalton.database.coverage_units"):
        outcome = await worker.process_one()
    assert outcome == "processed"

    settled = db.removals[row["removal_id"]]
    assert settled["coverage_restored"] is True
    assert settled["lease_owner"] is None
    assert settled["lease_expires_at"] is None
    assert db.coverage_units[UNIT_COMP]["workspace_id"] == WS_COMP
    assert db.coverage_units[UNIT_COMP]["owner_user_id"] == TARGET_UID
    assert db.coverage_units[UNIT_SECTOR]["workspace_id"] == WS_SECTOR
    assert len(db.sector_members) == 2
    assert db.coverage_units[UNIT_REBOUND]["workspace_id"] == WS_OTHER
    assert UNIT_REBOUND in caplog.text


async def test_worker_stale_attempt_gen_rolls_back_coverage_restore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Worker coverage_restore fenced on ``attempt_gen`` rolls back all coverage-unit writes on stale generation."""
    db = RestoreFakeDB()
    db.patch_all(monkeypatch)
    row = _seed_unbound_coverage_scenario(db)
    # Mark directly as restored with coverage_restored=False
    db.removals[row["removal_id"]].update(
        phase="restored",
        step="done",
        coverage_restored=False,
        supabase_synced=True,
        attempt_gen=1,
    )

    claimed_a = await member_removals_db.claim_next_member_removal(
        worker_id="w-a", lease_seconds=120
    )
    assert claimed_a is not None
    assert int(claimed_a["attempt_gen"]) == 2

    # Lease expires and Worker B reclaims at attempt_gen = 3
    db.removals[row["removal_id"]]["lease_expires_at"] = db.now - timedelta(seconds=10)
    claimed_b = await member_removals_db.claim_next_member_removal(
        worker_id="w-b", lease_seconds=120
    )
    assert claimed_b is not None
    assert int(claimed_b["attempt_gen"]) == 3

    # Stale Worker A attempts to process attempt_gen = 2 -> LeaseLostError & atomic rollback!
    worker_a = MemberRemovalWorker(worker_id="w-a", stop_retry_s=0.0)
    assert await worker_a.process_claimed_row(claimed_a) == "lease_lost"
    assert db.coverage_units[UNIT_COMP]["workspace_id"] is None
    assert db.coverage_units[UNIT_SECTOR]["workspace_id"] is None
    assert db.sector_members == []
    assert db.removals[row["removal_id"]]["coverage_restored"] is False
    assert db.removals[row["removal_id"]]["lease_owner"] == "w-b"


async def test_coverage_restore_checks_workspace_occupancy_after_workspace_lock_and_skips_occupied(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Occupancy check runs AFTER ``workspaces FOR UPDATE``; occupied workspace unit is skipped without rolling back others."""
    db = RestoreFakeDB()
    db.patch_all(monkeypatch)
    monkeypatch.setattr(
        restore_mod,
        "get_dalton_auth_mode",
        create_autospec(restore_mod.get_dalton_auth_mode, return_value="local"),
    )
    row = _seed_unbound_coverage_scenario(db)

    # Another active unit now occupies WS_COMP, while WS_SECTOR remains free
    occupant_id = "bbbbbbbb-9999-4999-8999-999999999999"
    db.coverage_units[occupant_id] = {
        "unit_id": occupant_id,
        "kind": "company",
        "status": "active",
        "owner_user_id": OTHER_UID,
        "lead_analyst_user_id": OTHER_UID,
        "workspace_id": WS_COMP,
    }

    with caplog.at_level(logging.WARNING, logger="src.dalton.database.coverage_units"):
        result = await restore_member(TARGET_UID, ADMIN_UID)

    assert result["coverage_restored"] is True
    assert db.removals[row["removal_id"]]["coverage_restored"] is True

    # Lock order: units FOR UPDATE -> workspaces FOR UPDATE -> occupancy check
    idx_units = db.events.index("sql:lock_coverage_units")
    idx_ws = db.events.index("sql:lock_workspaces")
    idx_occ = db.events.index("sql:check_workspace_occupancy")
    assert idx_units < idx_ws < idx_occ

    # UNIT_COMP skipped (WS_COMP occupied by occupant_id), UNIT_SECTOR still restored!
    assert db.coverage_units[UNIT_COMP]["workspace_id"] is None
    assert db.coverage_units[UNIT_COMP]["owner_user_id"] == ADMIN_UID
    assert db.coverage_units[occupant_id]["workspace_id"] == WS_COMP
    assert db.coverage_units[UNIT_SECTOR]["workspace_id"] == WS_SECTOR
    assert db.coverage_units[UNIT_SECTOR]["owner_user_id"] == TARGET_UID
    assert len(db.sector_members) == 2
    assert UNIT_COMP in caplog.text


async def test_worker_skips_stale_restored_todos_when_newer_active_removal_exists(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Stale ``restored`` row superseded by a newer active removal marks todos done without rebinding or unbanning."""
    db = RestoreFakeDB()
    db.patch_all(monkeypatch)
    monkeypatch.setattr(
        worker_mod,
        "is_supabase_admin_mode",
        create_autospec(worker_mod.is_supabase_admin_mode, return_value=True),
    )
    unban_mock = create_autospec(worker_mod.unban_supabase_user)
    monkeypatch.setattr(worker_mod, "unban_supabase_user", unban_mock)

    old_row = _seed_unbound_coverage_scenario(db)
    # Old restored row with both coverage_restored and supabase_synced pending retry
    db.removals[old_row["removal_id"]].update(
        phase="restored",
        step="done",
        coverage_restored=False,
        supabase_synced=False,
        attempt_gen=2,
        next_retry_at=db.now - timedelta(seconds=5),
    )
    # Newer active removal for the same target_user_id (all todos already done so worker claims old_row)
    newer_row = db.add_removal(
        target_user_id=TARGET_UID,
        actor_user_id=ADMIN_UID,
        mode="trash_30d",
        phase="trashed",
        step="done",
        previous_tier="internal",
        purge_after=db.now + timedelta(days=30),
        runtime_stopped=True,
        supabase_synced=True,
        coverage_unbound=True,
        coverage_restored=True,
        removed_at=db.now,
    )

    worker = MemberRemovalWorker(worker_id="w-superseded", stop_retry_s=0.0)
    with caplog.at_level(logging.INFO, logger="src.dalton.services.member_removal_worker"):
        outcome = await worker.process_one()

    assert outcome == "processed"
    # Old row's todos are marked done and lease released without rebinding or unbanning
    old_after = db.removals[old_row["removal_id"]]
    assert old_after["coverage_restored"] is True
    assert old_after["supabase_synced"] is True
    assert old_after["lease_owner"] is None
    assert db.coverage_units[UNIT_COMP]["workspace_id"] is None
    assert db.coverage_units[UNIT_SECTOR]["workspace_id"] is None
    assert db.sector_members == []
    unban_mock.assert_not_awaited()
    assert "skipping stale coverage_restore" in caplog.text
    assert "skipping stale supabase unban" in caplog.text
    assert db.removals[newer_row["removal_id"]]["phase"] == "trashed"


async def test_immediate_post_commit_coverage_restore_skips_when_newer_active_removal_exists(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Immediate post-commit coverage restore skips rebinding if a newer active removal exists for the member."""
    db = RestoreFakeDB()
    db.patch_all(monkeypatch)
    old_row = _seed_unbound_coverage_scenario(db)
    db.removals[old_row["removal_id"]].update(
        phase="restored",
        step="done",
        coverage_restored=False,
        supabase_synced=True,
        attempt_gen=2,
    )
    db.add_removal(
        target_user_id=TARGET_UID,
        actor_user_id=ADMIN_UID,
        mode="trash_30d",
        phase="trashed",
        step="pending_ops",
        previous_tier="internal",
        purge_after=db.now + timedelta(days=30),
        removed_at=db.now,
    )

    with caplog.at_level(logging.INFO, logger="src.dalton.services.member_restore"):
        updated = await restore_mod._restore_coverage_units_post_commit(
            copy.deepcopy(db.removals[old_row["removal_id"]])
        )

    assert updated["coverage_restored"] is True
    assert db.removals[old_row["removal_id"]]["coverage_restored"] is True
    assert db.coverage_units[UNIT_COMP]["workspace_id"] is None
    assert db.coverage_units[UNIT_SECTOR]["workspace_id"] is None
    assert db.sector_members == []
    assert "skipping immediate coverage_restore" in caplog.text


async def test_coverage_restore_lock_order_matches_phase1_for_immediate_and_worker_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both immediate post-commit and worker coverage restore acquire catalog_shared -> account_advisory_lock_key BEFORE checking active removal and touching coverage units."""
    expected_acct_lock = f"lock:advisory:{account_advisory_lock_key(TARGET_UID)}"
    expected_order = [
        "lock:catalog_shared",
        expected_acct_lock,
        "sql:check_active_removal",
        "sql:lock_coverage_units",
        "sql:lock_workspaces",
        "sql:check_workspace_occupancy",
    ]

    # 1. Immediate post-commit path
    with monkeypatch.context() as mp:
        db_imm = RestoreFakeDB()
        db_imm.patch_all(mp)
        row_imm = _seed_unbound_coverage_scenario(db_imm)
        db_imm.removals[row_imm["removal_id"]].update(
            phase="restored",
            step="done",
            coverage_restored=False,
            supabase_synced=True,
            attempt_gen=2,
        )
        db_imm.events.clear()

        updated = await restore_mod._restore_coverage_units_post_commit(
            copy.deepcopy(db_imm.removals[row_imm["removal_id"]])
        )
        assert updated["coverage_restored"] is True
        assert db_imm.events[:6] == expected_order

    # 2. Worker durable fallback path
    with monkeypatch.context() as mp:
        db_w = RestoreFakeDB()
        db_w.patch_all(mp)
        row_w = _seed_unbound_coverage_scenario(db_w)
        db_w.removals[row_w["removal_id"]].update(
            phase="restored",
            step="done",
            coverage_restored=False,
            supabase_synced=True,
            attempt_gen=2,
        )
        worker = MemberRemovalWorker(worker_id="w-lock-order", stop_retry_s=0.0)
        db_w.events.clear()

        assert await worker.process_one() == "processed"
        assert db_w.events[:6] == expected_order


# ---------------------------------------------------------------------------
# 6. invites.py: sealed / trashed email collision checks (redemption paths)
# ---------------------------------------------------------------------------


async def test_redeem_invite_local_rejects_sealed_and_trashed_email_with_clear_409(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Local invite redemption hitting a ``sealed`` or ``trashed`` email returns explicit 409 before creating user/member."""
    import src.dalton.settings as settings_mod

    monkeypatch.setattr(
        settings_mod,
        "is_dalton_single_user_oss_mode",
        create_autospec(settings_mod.is_dalton_single_user_oss_mode, return_value=False),
    )
    monkeypatch.setattr(
        invites_mod,
        "is_dalton_local_auth_enabled",
        create_autospec(invites_mod.is_dalton_local_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        invites_mod,
        "get_dalton_invite_email_domain",
        create_autospec(invites_mod.get_dalton_invite_email_domain, return_value="team.dalton.local"),
    )
    raw_token = "tok-sealed-check"
    token_hash = invites_mod.hash_invite_token(raw_token)
    invite_row = {
        "invite_id": str(uuid4()),
        "token_sha256": token_hash,
        "created_by_user_id": ADMIN_UID,
        "expires_at": datetime.now(timezone.utc) + timedelta(days=5),
        "used_at": None,
        "revoked_at": None,
        "tier": "external",
    }
    monkeypatch.setattr(
        members_db,
        "get_invite_by_token_hash",
        create_autospec(members_db.get_invite_by_token_hash, return_value=invite_row),
    )
    monkeypatch.setattr(
        removal_state_mod,
        "is_user_access_revoked",
        create_autospec(removal_state_mod.is_user_access_revoked, return_value=False),
    )
    get_db_mock = create_autospec(invites_mod.get_db_connection)
    monkeypatch.setattr(invites_mod, "get_db_connection", get_db_mock)
    orig_phase_by_email = member_removals_db.get_active_removal_phase_by_email

    monkeypatch.setattr(
        member_removals_db,
        "get_active_removal_phase_by_email",
        create_autospec(orig_phase_by_email, return_value="sealed"),
    )
    with pytest.raises(HTTPException) as exc_sealed:
        await invites_mod.redeem_invite_token(
            token=raw_token,
            username="alice",
            password="Str0ngPassword!123",
        )
    assert exc_sealed.value.status_code == 409
    assert exc_sealed.value.detail == "该邮箱的成员已封存，请在成员页恢复"
    get_db_mock.assert_not_called()

    monkeypatch.setattr(
        member_removals_db,
        "get_active_removal_phase_by_email",
        create_autospec(orig_phase_by_email, return_value="trashed"),
    )
    with pytest.raises(HTTPException) as exc_trashed:
        await invites_mod.redeem_invite_token(
            token=raw_token,
            username="alice",
            password="Str0ngPassword!123",
        )
    assert exc_trashed.value.status_code == 409
    assert exc_trashed.value.detail == "该邮箱的成员在回收站中，请在成员页撤回删除"
    get_db_mock.assert_not_called()


async def test_redeem_invite_supabase_rejects_sealed_and_trashed_email_before_supabase_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Supabase invite redemption hitting a ``sealed`` or ``trashed`` email returns explicit 409 before Supabase Admin API."""
    import src.dalton.settings as settings_mod

    monkeypatch.setattr(
        settings_mod,
        "is_dalton_single_user_oss_mode",
        create_autospec(settings_mod.is_dalton_single_user_oss_mode, return_value=False),
    )
    monkeypatch.setattr(
        invites_mod,
        "is_dalton_local_auth_enabled",
        create_autospec(invites_mod.is_dalton_local_auth_enabled, return_value=False),
    )
    monkeypatch.setattr(
        invites_mod,
        "get_dalton_invite_email_domain",
        create_autospec(invites_mod.get_dalton_invite_email_domain, return_value="team.dalton.local"),
    )
    monkeypatch.setattr(
        invites_mod,
        "_require_invite_supabase_config",
        create_autospec(
            invites_mod._require_invite_supabase_config,
            return_value=("https://example.supabase.co", "sb_secret"),
        ),
    )
    raw_token = "tok-sb-sealed"
    token_hash = invites_mod.hash_invite_token(raw_token)
    invite_row = {
        "invite_id": str(uuid4()),
        "token_sha256": token_hash,
        "created_by_user_id": ADMIN_UID,
        "expires_at": datetime.now(timezone.utc) + timedelta(days=5),
        "used_at": None,
        "revoked_at": None,
        "redeeming_username": None,
        "tier": "external",
    }
    monkeypatch.setattr(
        members_db,
        "lock_invite_by_token_hash",
        create_autospec(members_db.lock_invite_by_token_hash, return_value=invite_row),
    )
    monkeypatch.setattr(
        removal_state_mod,
        "is_user_access_revoked",
        create_autospec(removal_state_mod.is_user_access_revoked, return_value=False),
    )
    sb_create_mock = create_autospec(invites_mod.ensure_supabase_invite_user)
    monkeypatch.setattr(invites_mod, "ensure_supabase_invite_user", sb_create_mock)
    mark_redeem_mock = create_autospec(members_db.mark_invite_redeeming)
    monkeypatch.setattr(members_db, "mark_invite_redeeming", mark_redeem_mock)

    fake_conn = create_autospec(AsyncConnection, instance=True)

    @asynccontextmanager
    async def _tx():
        yield

    fake_conn.transaction.side_effect = _tx

    @asynccontextmanager
    async def _get_db(conn: Any = None):
        yield fake_conn

    monkeypatch.setattr(invites_mod, "get_db_connection", _get_db)
    orig_phase_by_email = member_removals_db.get_active_removal_phase_by_email

    monkeypatch.setattr(
        member_removals_db,
        "get_active_removal_phase_by_email",
        create_autospec(orig_phase_by_email, return_value="sealed"),
    )
    with pytest.raises(HTTPException) as exc_sealed:
        await invites_mod.redeem_invite_token(
            token=raw_token,
            username="alice",
            password="Str0ngPassword!123",
        )
    assert exc_sealed.value.status_code == 409
    assert exc_sealed.value.detail == "该邮箱的成员已封存，请在成员页恢复"
    mark_redeem_mock.assert_not_awaited()
    sb_create_mock.assert_not_awaited()

    monkeypatch.setattr(
        member_removals_db,
        "get_active_removal_phase_by_email",
        create_autospec(orig_phase_by_email, return_value="trashed"),
    )
    with pytest.raises(HTTPException) as exc_trashed:
        await invites_mod.redeem_invite_token(
            token=raw_token,
            username="alice",
            password="Str0ngPassword!123",
        )
    assert exc_trashed.value.status_code == 409
    assert exc_trashed.value.detail == "该邮箱的成员在回收站中，请在成员页撤回删除"
    mark_redeem_mock.assert_not_awaited()
    sb_create_mock.assert_not_awaited()
