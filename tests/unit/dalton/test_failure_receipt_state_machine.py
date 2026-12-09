"""Unit tests for Batch 4 (§3): Durable failure-notice receipt ledger, claim_token lease fence,
reconciliation state machine, automation_finish dedup, sync_terminal_undelivered_execution guard,
execution summary enrichment, and migration d062.

All test doubles use ``create_autospec`` (no signature-swallowing mocks).
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import subprocess
import sys
from typing import Any
from unittest.mock import create_autospec
from uuid import uuid4

from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
import httpx
import psycopg
import pytest

from src.dalton.database import failure_notice_claims as claims_mod
from src.dalton.migrations.versions import d062_failure_notice_receipts as d062_mig
from src.dalton.notify import channel_transport as transport_mod
from src.dalton.notify import dispatch as dispatch_mod
from src.dalton.notify import failure_receipts as fr_mod
from src.dalton.services import execution_delivery_status as eds_mod
from src.dalton import settings as dalton_settings
from src.server.database import automation_executions as exec_db
from src.server.models.automation import AutomationExecutionResponse, FailureNoticeSummary
from src.server.services import automation_delivery

REPO_ROOT = Path(__file__).resolve().parents[3]
NOW = datetime(2026, 11, 27, 12, 0, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# In-memory PostgreSQL model simulating d062 tables + dalton_channel_deliveries
# ---------------------------------------------------------------------------


class _InMemoryFailureNoticeDB:
    """Deterministic in-memory PostgreSQL model for d062 unit tests."""

    def __init__(self, *, now: datetime = NOW) -> None:
        self.now = now
        self.notices: dict[str, dict[str, Any]] = {}
        self.streaks: dict[tuple[str, str], int] = {}
        self.targets: dict[str, dict[str, Any]] = {}
        self.channel_deliveries: dict[str, dict[str, Any]] = {}
        self.identities: set[tuple[str, str, str]] = set()
        self.weixin_accounts: dict[str, dict[str, Any]] = {}
        self.user_prefs: dict[str, dict[str, Any]] = {}
        self.soft_deleted_automations: set[str] = set()
        self.automation_executions: dict[str, dict[str, Any]] = {}
        self.data_task_defs: dict[str, dict[str, Any]] = {}
        self.data_task_runs: dict[str, dict[str, Any]] = {}
        self.notify_deliveries: list[dict[str, Any]] = []
        self.ops_notify_targets: list[str] | None = None
        self.ops_notify_revision: int = 0
        self.ops_notify_fail_decrypt: bool = False
        self.sql_log: list[str] = []
        self.on_sql: Any = None

    def add_identity(self, user_id: str, platform: str, platform_user_id: str) -> None:
        if platform == "weixin":
            self.weixin_accounts[user_id] = {
                "account_id": str(uuid4()),
                "user_id": user_id,
                "ilink_bot_id": "wx_bot_1",
                "bot_generation": 1,
                "ilink_user_id": platform_user_id,
                "status": "active",
            }
        else:
            self.identities.add((user_id, platform, platform_user_id))

    def _find_dedup_conflict(
        self, subject_kind: str, source_key: str, dedup_window_key: str | None
    ) -> dict[str, Any] | None:
        if dedup_window_key is None:
            return None
        for n in self.notices.values():
            if (
                n["subject_kind"] == subject_kind
                and n["source_key"] == source_key
                and n["dedup_window_key"] == dedup_window_key
                and n["aggregate_status"] not in ("failed", "partial_failed")
            ):
                return n
        return None

    def _find_subject(self, subject_kind: str, subject_id: str) -> dict[str, Any] | None:
        for n in self.notices.values():
            if n["subject_kind"] == subject_kind and n["subject_id"] == subject_id:
                return n
        return None

    def make_conn(self) -> Any:
        db = self
        conn = create_autospec(psycopg.AsyncConnection, instance=True)

        @asynccontextmanager
        async def _tx():
            snap_targets = {k: dict(v) for k, v in db.targets.items()}
            snap_deliveries = {k: dict(v) for k, v in db.channel_deliveries.items()}
            try:
                yield
            except BaseException:
                db.targets.clear()
                db.targets.update(snap_targets)
                db.channel_deliveries.clear()
                db.channel_deliveries.update(snap_deliveries)
                raise

        @asynccontextmanager
        async def _cursor(*_args: Any, **_kwargs: Any):
            cur = create_autospec(psycopg.AsyncCursor, instance=True)
            last_rows: list[dict[str, Any]] = []

            async def _execute(sql: Any, params: Any = None) -> None:
                nonlocal last_rows
                s = " ".join(str(sql).split())
                db.sql_log.append(s)
                if db.on_sql is not None:
                    db.on_sql(s, params)
                p = params or ()
                last_rows = []
                cur.rowcount = 0

                if s.startswith("SET TRANSACTION"):
                    return

                if "SELECT revision FROM dalton_deployment_settings_meta" in s:
                    last_rows = [{"revision": db.ops_notify_revision}]
                    return

                if "pg_advisory_xact_lock" in s or "INSERT INTO dalton_deployment_settings_meta" in s:
                    return

                if "UPDATE dalton_deployment_settings_meta" in s:
                    db.ops_notify_revision = int(p[0])
                    return

                if "INSERT INTO dalton_deployment_settings_audit" in s:
                    return

                if "SELECT pgp_sym_decrypt(value, %s) AS plaintext FROM deployment_settings" in s:
                    if db.ops_notify_fail_decrypt:
                        from psycopg.errors import ExternalRoutineInvocationException

                        raise ExternalRoutineInvocationException("Wrong decryption key")
                    if db.ops_notify_targets is not None and p[1] == "DALTON_OPS_NOTIFY_TARGETS":
                        last_rows = [
                            {"plaintext": json.dumps(db.ops_notify_targets, separators=(",", ":"))}
                        ]
                    return

                if "INSERT INTO deployment_settings (name, value, updated_at)" in s:
                    name, plaintext, _enc_key = p
                    if name == "DALTON_OPS_NOTIFY_TARGETS":
                        db.ops_notify_targets = json.loads(plaintext)
                    return

                if "SELECT 1 FROM deployment_settings WHERE name = %s" in s:
                    if db.ops_notify_targets is not None and p[0] == "DALTON_OPS_NOTIFY_TARGETS":
                        last_rows = [{"?column?": 1}]
                    return

                if "SELECT pgp_sym_decrypt(value, %s) AS plaintext, updated_at FROM deployment_settings" in s:
                    if db.ops_notify_fail_decrypt:
                        from psycopg.errors import ExternalRoutineInvocationException

                        raise ExternalRoutineInvocationException("Wrong decryption key")
                    if db.ops_notify_targets is not None and p[1] == "DALTON_OPS_NOTIFY_TARGETS":
                        last_rows = [
                            {
                                "plaintext": json.dumps(db.ops_notify_targets, separators=(",", ":")),
                                "updated_at": db.now,
                            }
                        ]
                    return

                if "FROM dalton_notify_deliveries" in s and "WHERE lower(execution_id) = lower(%s)" in s:
                    eid = str(p[0]).lower()
                    if "AND target = %s" in s:
                        tgt = str(p[1])
                        last_rows = [
                            dict(d)
                            for d in db.notify_deliveries
                            if str(d.get("execution_id") or "").lower() == eid
                            and str(d.get("target") or "") == tgt
                        ]
                    else:
                        last_rows = [
                            dict(d)
                            for d in db.notify_deliveries
                            if str(d.get("execution_id") or "").lower() == eid
                        ]
                    return

                if "UPDATE automation_executions SET delivery = jsonb_set" in s and "pending_settlement" in s:
                    pjson, eid = p[0], str(p[1])
                    rec = db.automation_executions.get(eid)
                    if rec and rec.get("status") in ("pending", "waiting", "running"):
                        existing_del = dict(rec.get("delivery") or {}) if isinstance(rec.get("delivery"), dict) else {}
                        existing_del["pending_settlement"] = json.loads(pjson) if isinstance(pjson, str) else dict(pjson)
                        rec["delivery"] = existing_del
                        cur.rowcount = 1
                    return

                if "UPDATE automation_executions SET delivery = delivery - 'pending_settlement'" in s:
                    eid = str(p[0])
                    rec = db.automation_executions.get(eid)
                    if rec and isinstance(rec.get("delivery"), dict) and "pending_settlement" in rec["delivery"]:
                        updated_del = dict(rec["delivery"])
                        updated_del.pop("pending_settlement", None)
                        rec["delivery"] = updated_del
                        cur.rowcount = 1
                    return

                if "SELECT status FROM automation_executions WHERE automation_execution_id =" in s:
                    eid = str(p[0])
                    rec = db.automation_executions.get(eid)
                    if rec is not None:
                        last_rows = [{"status": rec.get("status")}]
                    return

                if "FROM dalton_data_task_defs" in s:
                    jk = str(p[0])
                    if jk in db.data_task_defs:
                        last_rows = [dict(db.data_task_defs[jk])]
                    return

                if "SELECT notify_status FROM dalton_data_task_runs" in s:
                    rid = str(p[0])
                    if rid in db.data_task_runs:
                        last_rows = [dict(db.data_task_runs[rid])]
                    return

                if "INSERT INTO dalton_failure_notice_streaks" in s and "DO UPDATE" in s:
                    kind, src_key = p[0], p[1]
                    db.streaks[(kind, src_key)] = db.streaks.get((kind, src_key), 0) + 1
                    last_rows = [{"recovery_epoch": db.streaks[(kind, src_key)]}]
                    cur.rowcount = 1
                    return

                if "INSERT INTO dalton_failure_notice_streaks" in s and "DO NOTHING" in s:
                    kind, src_key = p[0], p[1]
                    db.streaks.setdefault((kind, src_key), 0)
                    cur.rowcount = 1
                    return

                if "SELECT recovery_epoch FROM dalton_failure_notice_streaks" in s:
                    kind, src_key = p[0], p[1]
                    if (kind, src_key) in db.streaks:
                        last_rows = [{"recovery_epoch": db.streaks[(kind, src_key)]}]
                    return

                if "FROM user_preferences" in s:
                    uid = p[0]
                    if uid in db.user_prefs:
                        last_rows = [db.user_prefs[uid]]
                    return

                if "FROM dalton_channel_identities" in s and "SELECT 1" in s:
                    uid, plat, pid = p[0], p[1], p[2]
                    if (uid, plat, pid) in db.identities:
                        last_rows = [{"?column?": 1}]
                    return

                if "FROM dalton_channel_identities" in s:
                    uid = p[0]
                    last_rows = [
                        {"platform": plat, "platform_user_id": pid}
                        for (u, plat, pid) in sorted(db.identities)
                        if u == uid
                    ]
                    return

                if "FROM dalton_channel_weixin_accounts" in s and "SELECT 1" in s:
                    if "WHERE status = 'active' AND ilink_user_id = %s" in s:
                        pid = p[0]
                        if any(
                            acc["status"] == "active" and acc["ilink_user_id"] == pid
                            for acc in db.weixin_accounts.values()
                        ):
                            last_rows = [{"?column?": 1}]
                        return
                    uid, pid = p[0], p[1]
                    acc = db.weixin_accounts.get(uid)
                    if acc and acc["status"] == "active" and acc["ilink_user_id"] == pid:
                        last_rows = [{"?column?": 1}]
                    return

                if "FROM dalton_channel_weixin_accounts" in s and "FOR KEY SHARE" in s:
                    matched: list[dict[str, Any]] = []
                    for acc in db.weixin_accounts.values():
                        if "(status = 'active' AND ilink_user_id = %s)" in s:
                            ilink_uid = p[0]
                            hit = (
                                acc.get("status") == "active"
                                and acc.get("ilink_user_id") == ilink_uid
                            )
                            idx = 1
                            if "user_id = %s" in s:
                                hit = hit or acc.get("user_id") == p[idx]
                                idx += 1
                            if "account_id = %s::uuid" in s:
                                hit = hit or acc.get("account_id") == str(p[idx])
                            if hit:
                                matched.append(dict(acc))
                        elif "user_id = %s OR account_id = %s::uuid" in s:
                            if acc.get("user_id") == p[0] or acc.get("account_id") == str(p[1]):
                                matched.append(dict(acc))
                        elif "WHERE account_id = %s::uuid" in s:
                            if acc.get("account_id") == str(p[0]):
                                matched.append(dict(acc))
                        else:
                            if acc.get("user_id") == p[0]:
                                matched.append(dict(acc))
                    matched.sort(key=lambda r: str(r.get("account_id") or ""))
                    last_rows = matched
                    return

                if "FROM dalton_channel_weixin_accounts" in s:
                    uid = p[0]
                    acc = db.weixin_accounts.get(uid)
                    if acc and acc["status"] == "active":
                        last_rows = [{"platform": "weixin", "platform_user_id": acc["ilink_user_id"]}]
                    return

                if "SELECT deleted_at IS NOT NULL FROM automations" in s:
                    aid = str(p[0])
                    last_rows = [{"deleted": aid in db.soft_deleted_automations}]
                    return

                if "INSERT INTO dalton_failure_notices" in s:
                    if "'retrying'" in s:
                        nid, kind, subj_id, src_key, r_uid, reason, dkey, sjson = p
                        agg = "retrying"
                    elif "'suppressed'" in s:
                        nid, kind, subj_id, src_key, r_uid, reason, sjson = p
                        dkey = None
                        agg = "suppressed"
                    else:
                        nid, kind, subj_id, src_key, r_uid, reason, agg, sjson = p
                        dkey = None

                    if db._find_subject(kind, subj_id) is not None:
                        return
                    if db._find_dedup_conflict(kind, src_key, dkey) is not None:
                        return
                    rec = {
                        "notice_id": str(nid),
                        "subject_kind": kind,
                        "subject_id": subj_id,
                        "source_key": src_key,
                        "recipient_user_id": r_uid,
                        "failure_reason": reason,
                        "dedup_window_key": dkey,
                        "aggregate_status": agg,
                        "summary_json": json.loads(sjson) if isinstance(sjson, str) else dict(sjson),
                        "created_at": db.now,
                        "updated_at": db.now,
                    }
                    db.notices[str(nid)] = rec
                    last_rows = [{"notice_id": str(nid), "aggregate_status": agg}]
                    cur.rowcount = 1
                    return

                if "SELECT notice_id::text AS notice_id, aggregate_status" in s and "WHERE subject_kind" in s:
                    kind, subj_id = p[0], p[1]
                    found = db._find_subject(kind, subj_id)
                    if found:
                        last_rows = [dict(found)]
                    return

                if "INSERT INTO dalton_failure_notice_targets" in s:
                    tr_id, nid, ch, tgt, max_att, pjson = p
                    for existing in db.targets.values():
                        if existing["notice_id"] == nid and existing["channel"] == ch and existing["target"] == tgt:
                            return
                    db.targets[str(tr_id)] = {
                        "target_receipt_id": str(tr_id),
                        "notice_id": str(nid),
                        "channel": ch,
                        "target": tgt,
                        "status": "pending",
                        "attempt_count": 0,
                        "max_attempts": int(max_att),
                        "claim_token": None,
                        "claim_expires_at": None,
                        "next_retry_at": db.now,
                        "uncertain_since": None,
                        "error_code": None,
                        "error_message": None,
                        "platform_message_ids": [],
                        "payload_json": json.loads(pjson) if isinstance(pjson, str) else dict(pjson),
                        "created_at": db.now,
                        "updated_at": db.now,
                    }
                    cur.rowcount = 1
                    return

                if "WITH due AS (" in s and "UPDATE dalton_failure_notice_targets" in s:
                    lim, ttl_s = int(p[0]), int(p[1])
                    claimed: list[dict[str, Any]] = []
                    for t in sorted(db.targets.values(), key=lambda r: (r["next_retry_at"] or r["created_at"], r["created_at"])):
                        if len(claimed) >= lim:
                            break
                        if (
                            t["status"] in ("pending", "retryable_failed")
                            and (t["next_retry_at"] is None or t["next_retry_at"] <= db.now)
                            and t["attempt_count"] < t["max_attempts"]
                        ):
                            prior_status = t["status"]
                            prior_next_retry_at = t["next_retry_at"]
                            prior_error_code = t["error_code"]
                            prior_error_message = t["error_message"]
                            t["status"] = "sending"
                            t["attempt_count"] += 1
                            t["claim_token"] = str(uuid4())
                            t["claim_expires_at"] = db.now + timedelta(seconds=ttl_s)
                            t["next_retry_at"] = None
                            t["error_code"] = None
                            t["error_message"] = None
                            t["updated_at"] = db.now
                            claimed.append(
                                {
                                    **dict(t),
                                    "prior_status": prior_status,
                                    "prior_next_retry_at": prior_next_retry_at,
                                    "prior_error_code": prior_error_code,
                                    "prior_error_message": prior_error_message,
                                }
                            )
                    last_rows = claimed
                    cur.rowcount = len(claimed)
                    return

                if "UPDATE dalton_failure_notice_targets SET status = COALESCE( %s::text," in s:
                    restored_st, prior_nra, prior_ec, prior_em, tr_id, tok = p
                    t = db.targets.get(str(tr_id))
                    if t and t["status"] == "sending" and t["claim_token"] == str(tok):
                        t["status"] = restored_st if restored_st is not None else ("pending" if t["attempt_count"] <= 1 else "retryable_failed")
                        t["attempt_count"] = max(int(t["attempt_count"]) - 1, 0)
                        t["claim_token"] = None
                        t["claim_expires_at"] = None
                        t["next_retry_at"] = prior_nra if prior_nra is not None else db.now
                        t["error_code"] = prior_ec
                        t["error_message"] = prior_em
                        t["updated_at"] = db.now
                        cur.rowcount = 1
                    return

                if "FROM dalton_failure_notice_targets t JOIN dalton_failure_notices n" in s:
                    tr_id = str(p[0])
                    t = db.targets.get(tr_id)
                    if t:
                        n = db.notices[t["notice_id"]]
                        exp = t["claim_expires_at"]
                        lease_valid = bool(exp is not None and exp > db.now)
                        last_rows = [
                            {
                                **t,
                                "lease_valid": lease_valid,
                                "subject_kind": n["subject_kind"],
                                "subject_id": n["subject_id"],
                                "source_key": n["source_key"],
                                "recipient_user_id": n["recipient_user_id"],
                                "failure_reason": n["failure_reason"],
                            }
                        ]
                    return

                if "clock_timestamp()) AS lease_valid FROM dalton_failure_notice_targets WHERE target_receipt_id = %s::uuid" in s:
                    tr_id = str(p[0])
                    t = db.targets.get(tr_id)
                    if t:
                        exp = t["claim_expires_at"]
                        last_rows = [
                            {
                                "status": t["status"],
                                "claim_token": t["claim_token"],
                                "claim_expires_at": exp,
                                "lease_valid": bool(exp is not None and exp > db.now),
                            }
                        ]
                    return

                if "SELECT target_receipt_id::text AS target_receipt_id FROM dalton_failure_notice_targets WHERE (status = 'sending'" in s:
                    ref_now, _ref_now2, ref_now3, lim = p[0], p[1], p[2], int(p[3])
                    matched_targets = []
                    for t in db.targets.values():
                        if (t["status"] == "sending" and t["claim_expires_at"] is not None and t["claim_expires_at"] <= ref_now) or (
                            t["status"] == "uncertain"
                            and (t["claim_expires_at"] is None or t["claim_expires_at"] <= ref_now)
                            and (t["next_retry_at"] is None or t["next_retry_at"] <= ref_now3)
                        ):
                            matched_targets.append(t)
                    matched_targets.sort(
                        key=lambda r: (
                            r["next_retry_at"] or r["claim_expires_at"] or r["uncertain_since"] or r["updated_at"],
                            r["created_at"],
                        )
                    )
                    last_rows = [{"target_receipt_id": t["target_receipt_id"]} for t in matched_targets[:lim]]
                    return

                if "FROM dalton_failure_notice_targets WHERE target_receipt_id = %s::uuid FOR UPDATE" in s:
                    tr_id = str(p[0])
                    t = db.targets.get(tr_id)
                    if t:
                        last_rows = [dict(t)]
                    return

                if "UPDATE dalton_failure_notice_targets SET claim_token = NULL, claim_expires_at = NULL, uncertain_since = COALESCE" in s:
                    us, tr_id = p[0], str(p[1])
                    t = db.targets[tr_id]
                    t["claim_token"] = None
                    t["claim_expires_at"] = None
                    t["uncertain_since"] = t["uncertain_since"] or us
                    t["updated_at"] = db.now
                    cur.rowcount = 1
                    return

                if "UPDATE dalton_failure_notice_targets SET status = 'sent'" in s:
                    if "AND claim_token = %s::uuid" in s:
                        mids, pjson, tr_id, tok = p
                        t = db.targets.get(str(tr_id))
                        if t and t["status"] == "sending" and t["claim_token"] == str(tok):
                            t["status"] = "sent"
                            t["claim_token"] = None
                            t["claim_expires_at"] = None
                            t["next_retry_at"] = None
                            t["error_code"] = None
                            t["error_message"] = None
                            t["platform_message_ids"] = json.loads(mids)
                            t["payload_json"] = json.loads(pjson)
                            t["updated_at"] = db.now
                            cur.rowcount = 1
                    else:
                        mids, pjson, tr_id = p
                        t = db.targets[str(tr_id)]
                        t["status"] = "sent"
                        t["claim_token"] = None
                        t["claim_expires_at"] = None
                        t["next_retry_at"] = None
                        t["error_code"] = None
                        t["error_message"] = None
                        t["platform_message_ids"] = json.loads(mids)
                        t["payload_json"] = json.loads(pjson)
                        t["updated_at"] = db.now
                        cur.rowcount = 1
                    return

                if "UPDATE dalton_failure_notice_targets SET status = 'uncertain', uncertain_since = COALESCE" in s:
                    ec, em, tr_id, tok = p
                    t = db.targets.get(str(tr_id))
                    if t and t["status"] == "sending" and t["claim_token"] == str(tok):
                        t["status"] = "uncertain"
                        t["uncertain_since"] = t["uncertain_since"] or db.now
                        t["error_code"] = ec
                        t["error_message"] = em
                        t["updated_at"] = db.now
                        cur.rowcount = 1
                    return

                if "UPDATE dalton_failure_notice_targets SET status = 'uncertain', claim_token = NULL" in s:
                    nra, us, ec, tr_id = p
                    t = db.targets[str(tr_id)]
                    t["status"] = "uncertain"
                    t["claim_token"] = None
                    t["claim_expires_at"] = None
                    t["next_retry_at"] = nra
                    t["uncertain_since"] = us
                    t["error_code"] = ec
                    t["updated_at"] = db.now
                    cur.rowcount = 1
                    return

                if "UPDATE dalton_failure_notice_targets SET status = 'terminal_failed'" in s:
                    em, tr_id = p
                    t = db.targets[str(tr_id)]
                    t["status"] = "terminal_failed"
                    t["claim_token"] = None
                    t["claim_expires_at"] = None
                    t["next_retry_at"] = None
                    t["error_code"] = "delivery_outcome_unknown_timeout"
                    t["error_message"] = em
                    t["updated_at"] = db.now
                    cur.rowcount = 1
                    return

                if "UPDATE dalton_failure_notice_targets SET status = %s" in s:
                    if "AND claim_token = %s::uuid" in s:
                        new_st, nrs, _nrs2, ec, em, pjson, tr_id, tok = p
                        t = db.targets.get(str(tr_id))
                        if t and t["status"] == "sending" and t["claim_token"] == str(tok):
                            t["status"] = new_st
                            t["claim_token"] = None
                            t["claim_expires_at"] = None
                            t["next_retry_at"] = db.now + timedelta(seconds=nrs) if nrs is not None else None
                            t["error_code"] = ec
                            t["error_message"] = em
                            t["payload_json"] = json.loads(pjson)
                            t["updated_at"] = db.now
                            cur.rowcount = 1
                    elif "payload_json = %s::jsonb" in s:
                        new_st, nrs, ref_now, _nrs2, ec, em, pjson, tr_id = p
                        t = db.targets[str(tr_id)]
                        t["status"] = new_st
                        t["claim_token"] = None
                        t["claim_expires_at"] = None
                        t["next_retry_at"] = ref_now + timedelta(seconds=nrs) if nrs is not None else None
                        t["error_code"] = ec
                        t["error_message"] = em
                        t["payload_json"] = json.loads(pjson)
                        t["updated_at"] = db.now
                        cur.rowcount = 1
                    else:
                        new_st, nrs, ref_now, _nrs2, ec, tr_id = p
                        t = db.targets[str(tr_id)]
                        t["status"] = new_st
                        t["claim_token"] = None
                        t["claim_expires_at"] = None
                        t["next_retry_at"] = ref_now + timedelta(seconds=nrs) if nrs is not None else None
                        t["error_code"] = ec
                        t["updated_at"] = db.now
                        cur.rowcount = 1
                    return

                if "SELECT notice_id::text AS notice_id, aggregate_status, summary_json FROM dalton_failure_notices" in s:
                    nid = str(p[0])
                    if nid in db.notices:
                        last_rows = [dict(db.notices[nid])]
                    return

                if "SELECT status, error_code FROM dalton_failure_notice_targets WHERE notice_id" in s:
                    nid = str(p[0])
                    last_rows = [
                        {"status": t["status"], "error_code": t["error_code"]}
                        for t in db.targets.values()
                        if t["notice_id"] == nid
                    ]
                    return

                if "UPDATE dalton_failure_notices SET aggregate_status" in s:
                    agg, sjson, nid = p
                    n = db.notices[str(nid)]
                    n["aggregate_status"] = agg
                    n["summary_json"] = json.loads(sjson)
                    n["updated_at"] = db.now
                    cur.rowcount = 1
                    return

                if "FROM dalton_channel_deliveries WHERE delivery_key = %s" in s:
                    dkey = str(p[0])
                    ch = db.channel_deliveries.get(dkey)
                    if ch:
                        last_rows = [dict(ch)]
                    return

                if "INSERT INTO dalton_channel_deliveries" in s:
                    dkey = str(p[0])
                    db.channel_deliveries[dkey] = {
                        "delivery_key": dkey,
                        "kind": "failure_notice",
                        "user_id": p[1],
                        "run_id": p[2],
                        "execution_id": p[3],
                        "platform": p[5],
                        "target_address": p[6],
                        "status": "in_flight",
                        "total_chunks": p[7],
                        "sent_chunks": 0,
                        "platform_message_ids": [],
                        "error_code": None,
                        "error_message": None,
                        "first_response_json": None,
                    }
                    cur.rowcount = 1
                    return

                if "FROM dalton_failure_notices n LEFT JOIN LATERAL" in s:
                    wanted = set(p[0])
                    out = []
                    for n in db.notices.values():
                        if n["subject_id"].lower() in wanted and n["subject_kind"] in (
                            "personal_automation",
                            "company_automation",
                            "data_task",
                        ):
                            t_rows = [t for t in db.targets.values() if t["notice_id"] == n["notice_id"]]
                            err_codes = [t["error_code"] for t in t_rows if t["error_code"]]
                            out.append(
                                {
                                    "notice_id": n["notice_id"],
                                    "subject_kind": n["subject_kind"],
                                    "subject_id": n["subject_id"],
                                    "failure_reason": n["failure_reason"],
                                    "aggregate_status": n["aggregate_status"],
                                    "summary_json": n["summary_json"],
                                    "updated_at": n["updated_at"],
                                    "total_targets": len(t_rows),
                                    "sent_count": sum(1 for t in t_rows if t["status"] == "sent"),
                                    "failed_count": sum(1 for t in t_rows if t["status"] == "terminal_failed"),
                                    "retrying_count": sum(
                                        1
                                        for t in t_rows
                                        if t["status"] in ("pending", "sending", "uncertain", "retryable_failed")
                                    ),
                                    "last_error_code": max(err_codes) if err_codes else None,
                                }
                            )
                    last_rows = out
                    return

                raise AssertionError(f"Unhandled SQL in in-memory DB: {s}")

            async def _fetchone() -> dict[str, Any] | None:
                return last_rows[0] if last_rows else None

            async def _fetchall() -> list[dict[str, Any]]:
                return list(last_rows)

            cur.execute.side_effect = _execute
            cur.fetchone.side_effect = _fetchone
            cur.fetchall.side_effect = _fetchall
            yield cur

        conn.transaction.side_effect = _tx
        conn.cursor.side_effect = _cursor
        return conn


# ---------------------------------------------------------------------------
# 1. Migration d062 & Feature Flag Default Tests
# ---------------------------------------------------------------------------


def test_d062_migration_single_head_and_offline_sql_dalton_only() -> None:
    """d062 anchors cleanly on d061, forms a single Alembic head, and touches only dalton_* tables."""
    assert d062_mig.revision == "d062"
    assert d062_mig.down_revision == "d061"

    alembic_ini = REPO_ROOT / "src" / "dalton" / "alembic.ini"
    cfg = AlembicConfig(str(alembic_ini))
    cfg.set_main_option("script_location", str(REPO_ROOT / "src" / "dalton" / "migrations"))
    script_dir = ScriptDirectory.from_config(cfg)
    heads = script_dir.get_heads()
    assert len(heads) == 1, f"Expected single Dalton migration head, got {heads}"
    rev = script_dir.get_revision("d062")
    assert rev is not None and rev.down_revision == "d061"

    up_proc = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(alembic_ini), "upgrade", "d061:d062", "--sql"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    up_sql = up_proc.stdout
    assert "CREATE TABLE IF NOT EXISTS dalton_failure_notices" in up_sql
    assert "CREATE UNIQUE INDEX IF NOT EXISTS uq_dalton_failure_notices_dedup_key" in up_sql
    assert "CREATE TABLE IF NOT EXISTS dalton_failure_notice_streaks" in up_sql
    assert "CREATE TABLE IF NOT EXISTS dalton_failure_notice_targets" in up_sql
    assert "CREATE INDEX IF NOT EXISTS idx_dalton_failure_notice_targets_work" in up_sql
    assert "ALTER TABLE automation_executions" not in up_sql
    assert "ALTER TABLE dalton_notify_deliveries" not in up_sql

    down_proc = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(alembic_ini), "downgrade", "d062:d061", "--sql"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    down_sql = down_proc.stdout
    assert "DROP TABLE IF EXISTS dalton_failure_notice_targets" in down_sql
    assert "DROP TABLE IF EXISTS dalton_failure_notice_streaks" in down_sql
    assert "DROP TABLE IF EXISTS dalton_failure_notices" in down_sql


@pytest.mark.asyncio
async def test_failure_notice_switch_defaults_false_and_is_noop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DALTON_FAILURE_NOTICE_ENABLED", raising=False)
    assert dalton_settings.is_failure_notice_enabled() is False

    db = _InMemoryFailureNoticeDB()
    conn = db.make_conn()
    res = await fr_mod.enqueue_failure_notice_in_tx(
        conn,
        subject_kind="personal_automation",
        subject_id=str(uuid4()),
        source_key=str(uuid4()),
        recipient_user_id="user-1",
        failure_reason="plan_limit",
        targets=["feishu:user:ou_alice"],
    )
    assert res is None
    assert db.notices == {}
    assert db.targets == {}

    epoch = await fr_mod.bump_failure_notice_recovery_epoch_in_tx(
        conn, subject_kind="personal_automation", source_key="auto-1"
    )
    assert epoch is None
    assert db.streaks == {}


# ---------------------------------------------------------------------------
# 2. Terminal Rejection Codes & sync_terminal_undelivered_execution Guard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "terminal_code",
    [
        "weixin_context_token_stale",
        "not_allowed",
        "http_403",
        "dm_binding_missing",
        "weixin_session_expired",
        "card_limit_exceeded",
    ],
)
async def test_terminal_rejection_code_transitions_directly_to_terminal_failed(
    monkeypatch: pytest.MonkeyPatch,
    terminal_code: str,
) -> None:
    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "1")
    db = _InMemoryFailureNoticeDB()
    conn = db.make_conn()
    exec_id = str(uuid4())
    auto_id = str(uuid4())

    enq = await fr_mod.enqueue_failure_notice_in_tx(
        conn,
        subject_kind="personal_automation",
        subject_id=exec_id,
        source_key=auto_id,
        recipient_user_id="user-1",
        failure_reason="plan_limit",
        targets=["feishu:user:ou_alice"],
    )
    assert enq is not None and enq["aggregate_status"] == "retrying"

    claimed = await fr_mod.claim_due_failure_notice_targets(limit=5, conn=conn)
    assert len(claimed) == 1
    tr = claimed[0]
    assert tr["attempt_count"] == 1

    final_st = await fr_mod.settle_failure_notice_target_attempt(
        target_receipt_id=tr["target_receipt_id"],
        claim_token=tr["claim_token"],
        transport_res={
            "status": "failed",
            "error_code": terminal_code,
            "error_message": f"Rejected: {terminal_code}",
            "sent_chunks": 0,
        },
        conn=conn,
    )
    assert final_st == "terminal_failed"
    assert db.targets[tr["target_receipt_id"]]["status"] == "terminal_failed"
    assert db.targets[tr["target_receipt_id"]]["claim_token"] is None
    assert db.notices[enq["notice_id"]]["aggregate_status"] == "failed"


@pytest.mark.asyncio
async def test_sync_terminal_undelivered_execution_blocks_non_completed_executions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Failed executions must never have delivery_result or result_excerpt overwritten."""
    exec_uuid = str(uuid4())
    executed_sqls: list[str] = []

    cursor_double = create_autospec(psycopg.AsyncCursor, instance=True)

    async def _exec(sql: Any, _params: Any = None) -> None:
        executed_sqls.append(" ".join(str(sql).split()))

    cursor_double.execute.side_effect = _exec
    cursor_double.fetchone.return_value = {"status": "failed"}

    conn_double = create_autospec(psycopg.AsyncConnection, instance=True)

    @asynccontextmanager
    async def _cur_cm(*_a: Any, **_kw: Any):
        yield cursor_double

    conn_double.cursor.side_effect = _cur_cm

    @asynccontextmanager
    async def _fake_conn(_conn: Any = None):
        yield conn_double

    monkeypatch.setattr(dispatch_mod, "get_db_connection", _fake_conn)
    record_spy = create_autospec(exec_db.record_delivery, return_value=None)
    monkeypatch.setattr(exec_db, "record_delivery", record_spy)

    updated = await dispatch_mod.sync_terminal_undelivered_execution(
        exec_uuid,
        rows=[
            {
                "channel": "feishu",
                "target": "feishu:user:ou_alice",
                "status": "failed",
                "error_code": "not_allowed",
                "attempt_count": 3,
                "payload_json": {},
            }
        ],
    )
    assert updated is False
    assert record_spy.call_count == 0
    assert not any("UPDATE automation_executions" in sql for sql in executed_sqls)


# ---------------------------------------------------------------------------
# 3. Late Claim Rejection (claim_token + claim_expires_at Lease Fence)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_late_claim_after_60s_reconcile_and_retry_is_denied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Attempt 1 stalls >60s -> reconciler clears claim_token & schedules attempt 2 ->
    late attempt 1 arrives with old claim_token and is denied with claim_expired_or_superseded."""
    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "1")
    db = _InMemoryFailureNoticeDB(now=NOW)
    db.add_identity("user-1", "feishu", "ou_alice")
    conn = db.make_conn()

    enq = await fr_mod.enqueue_failure_notice_in_tx(
        conn,
        subject_kind="personal_automation",
        subject_id=str(uuid4()),
        source_key=str(uuid4()),
        recipient_user_id="user-1",
        failure_reason="usage_limit",
        targets=["feishu:user:ou_alice"],
    )
    assert enq is not None
    tr_id = enq["target_receipt_ids"][0]

    # Attempt 1 claimed with token_1 (TTL 60s)
    claimed_1 = await fr_mod.claim_due_failure_notice_targets(limit=5, claim_ttl_seconds=60, conn=conn)
    assert len(claimed_1) == 1
    token_1 = claimed_1[0]["claim_token"]

    # Advance past 60s lease expiry (attempt 1 never reached gateway -> no channel delivery row)
    db.now = NOW + timedelta(seconds=65)
    stats = await fr_mod.reconcile_uncertain_failure_notice_targets(now=db.now, conn=conn)
    assert stats["retryable_failed"] == 1
    assert db.targets[tr_id]["status"] == "retryable_failed"
    assert db.targets[tr_id]["claim_token"] is None

    # Advance past backoff so attempt 2 can be claimed with a fresh token_2
    db.now = db.now + timedelta(seconds=65)
    claimed_2 = await fr_mod.claim_due_failure_notice_targets(limit=5, claim_ttl_seconds=60, conn=conn)
    assert len(claimed_2) == 1
    token_2 = claimed_2[0]["claim_token"]
    assert token_2 != token_1
    assert claimed_2[0]["attempt_count"] == 2

    # Late attempt 1 finally arrives at gateway -> DENIED with claim_expired_or_superseded
    late_res = await claims_mod.authorize_and_claim_failure_notice(
        target_receipt_id=tr_id,
        claim_token=token_1,
        conn=conn,
        now=db.now,
    )
    assert late_res["claim_status"] == "denied"
    assert late_res["code"] == "claim_expired_or_superseded"
    assert fr_mod.failure_notice_delivery_key(tr_id) not in db.channel_deliveries

    # Active attempt 2 with valid token_2 -> CLAIMED!
    ok_res = await claims_mod.authorize_and_claim_failure_notice(
        target_receipt_id=tr_id,
        claim_token=token_2,
        conn=conn,
        now=db.now,
    )
    assert ok_res["claim_status"] == "claimed"
    assert ok_res["recipient_id"] == "ou_alice"
    assert ok_res["platform"] == "feishu"
    assert fr_mod.failure_notice_delivery_key(tr_id) in db.channel_deliveries


# ---------------------------------------------------------------------------
# 4. Partial Delivery, Unknown 15-min Seal, and Zero-Sent vs Partial-Sent Failed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reconcile_partial_converges_to_sent_without_resend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "1")
    db = _InMemoryFailureNoticeDB(now=NOW)
    conn = db.make_conn()

    enq = await fr_mod.enqueue_failure_notice_in_tx(
        conn,
        subject_kind="personal_automation",
        subject_id=str(uuid4()),
        source_key=str(uuid4()),
        recipient_user_id="user-1",
        failure_reason="claude_plan",
        targets=["discord:user:123456789012345678"],
    )
    assert enq is not None
    tr_id = enq["target_receipt_ids"][0]
    claimed = await fr_mod.claim_due_failure_notice_targets(limit=5, conn=conn)
    assert len(claimed) == 1

    # Simulate HTTP timeout leaving target uncertain, while gateway delivered partial chunks
    await fr_mod.settle_failure_notice_target_attempt(
        target_receipt_id=tr_id,
        claim_token=claimed[0]["claim_token"],
        transport_res={"status": "unknown", "uncertain": True, "error_code": "delivery_uncertain"},
        conn=conn,
    )
    assert db.targets[tr_id]["status"] == "uncertain"

    db.channel_deliveries[fr_mod.failure_notice_delivery_key(tr_id)] = {
        "delivery_key": fr_mod.failure_notice_delivery_key(tr_id),
        "status": "partial",
        "sent_chunks": 1,
        "platform_message_ids": ["msg_part_1"],
        "error_code": None,
        "error_message": None,
    }

    db.now = NOW + timedelta(seconds=65)
    stats = await fr_mod.reconcile_uncertain_failure_notice_targets(now=db.now, conn=conn)
    assert stats["sent"] == 1
    assert db.targets[tr_id]["status"] == "sent"
    assert db.targets[tr_id]["payload_json"]["partial_delivery"] is True
    assert db.notices[enq["notice_id"]]["aggregate_status"] == "delivered"

    # Must never be re-claimed for resend
    reclaimed = await fr_mod.claim_due_failure_notice_targets(limit=5, conn=conn)
    assert reclaimed == []


@pytest.mark.asyncio
async def test_reconcile_unknown_stays_uncertain_then_seals_at_15m(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "1")
    db = _InMemoryFailureNoticeDB(now=NOW)
    conn = db.make_conn()

    enq = await fr_mod.enqueue_failure_notice_in_tx(
        conn,
        subject_kind="data_task",
        subject_id=str(uuid4()),
        source_key="pm-market-state",
        recipient_user_id="admin-1",
        failure_reason="subscription_quota_exhausted",
        targets=["feishu:user:ou_admin"],
    )
    assert enq is not None
    tr_id = enq["target_receipt_ids"][0]
    claimed = await fr_mod.claim_due_failure_notice_targets(limit=5, conn=conn)
    await fr_mod.settle_failure_notice_target_attempt(
        target_receipt_id=tr_id,
        claim_token=claimed[0]["claim_token"],
        transport_res={"status": "unknown", "uncertain": True, "error_code": "unknown"},
        conn=conn,
    )
    db.channel_deliveries[fr_mod.failure_notice_delivery_key(tr_id)] = {
        "delivery_key": fr_mod.failure_notice_delivery_key(tr_id),
        "status": "unknown",
        "sent_chunks": 0,
        "platform_message_ids": [],
        "error_code": "unknown",
        "error_message": None,
    }

    # At +5 minutes -> still uncertain
    db.now = NOW + timedelta(minutes=5)
    st_5m = await fr_mod.reconcile_uncertain_failure_notice_targets(now=db.now, conn=conn)
    assert st_5m["still_uncertain"] == 1
    assert db.targets[tr_id]["status"] == "uncertain"

    # At +15 minutes -> sealed to terminal_failed with delivery_outcome_unknown_timeout
    db.now = NOW + timedelta(minutes=15)
    st_15m = await fr_mod.reconcile_uncertain_failure_notice_targets(now=db.now, conn=conn)
    assert st_15m["terminal_failed"] == 1
    assert db.targets[tr_id]["status"] == "terminal_failed"
    assert db.targets[tr_id]["error_code"] == "delivery_outcome_unknown_timeout"
    assert db.notices[enq["notice_id"]]["aggregate_status"] == "failed"


@pytest.mark.asyncio
async def test_reconcile_failed_only_retries_when_sent_chunks_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "1")
    db = _InMemoryFailureNoticeDB(now=NOW)
    conn = db.make_conn()

    enq = await fr_mod.enqueue_failure_notice_in_tx(
        conn,
        subject_kind="personal_automation",
        subject_id=str(uuid4()),
        source_key=str(uuid4()),
        recipient_user_id="user-1",
        failure_reason="plan_limit",
        targets=["feishu:user:ou_alice", "discord:user:123456789012345678"],
    )
    assert enq is not None
    tr_fs, tr_dc = enq["target_receipt_ids"]
    await fr_mod.claim_due_failure_notice_targets(limit=5, conn=conn)

    # Feishu: failed with sent_chunks=0 (transient unavailable) -> retryable_failed
    db.channel_deliveries[fr_mod.failure_notice_delivery_key(tr_fs)] = {
        "delivery_key": fr_mod.failure_notice_delivery_key(tr_fs),
        "status": "failed",
        "sent_chunks": 0,
        "platform_message_ids": [],
        "error_code": "unavailable",
        "error_message": "temporary 503",
    }
    # Discord: failed with sent_chunks=1 (partial already delivered) -> terminal_failed (no resend)
    db.channel_deliveries[fr_mod.failure_notice_delivery_key(tr_dc)] = {
        "delivery_key": fr_mod.failure_notice_delivery_key(tr_dc),
        "status": "failed",
        "sent_chunks": 1,
        "platform_message_ids": ["dc_msg_1"],
        "error_code": "unavailable",
        "error_message": "chunk 2 failed",
    }

    db.now = NOW + timedelta(seconds=65)
    stats = await fr_mod.reconcile_uncertain_failure_notice_targets(now=db.now, conn=conn)
    assert stats["retryable_failed"] == 1
    assert stats["terminal_failed"] == 1
    assert db.targets[tr_fs]["status"] == "retryable_failed"
    assert db.targets[tr_dc]["status"] == "terminal_failed"
    assert db.targets[tr_dc]["payload_json"]["partial_delivery"] is True


# ---------------------------------------------------------------------------
# 5. Dedup against delivery.held (automation_finish) & Anti-Spam Unique Key
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dedup_against_held_automation_finish_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "1")
    db = _InMemoryFailureNoticeDB(now=NOW)
    conn = db.make_conn()

    held_delivery = automation_delivery.Delivery(
        id=str(uuid4()),
        targets=[
            automation_delivery.Target(
                entry="feishu:@me",
                address="feishu:@me",
                name="Alice DM",
                ok=True,
            ),
        ],
    )

    # Owner has both Feishu DM (covered by feishu:@me) and Discord DM (not covered)
    res_partial = await fr_mod.enqueue_failure_notice_in_tx(
        conn,
        subject_kind="personal_automation",
        subject_id=str(uuid4()),
        source_key=str(uuid4()),
        recipient_user_id="user-1",
        failure_reason="usage_limit",
        delivery=held_delivery,
        targets=["feishu:user:ou_alice", "discord:user:123456789012345678"],
    )
    assert res_partial is not None
    assert res_partial["aggregate_status"] == "retrying"
    assert len(res_partial["target_receipt_ids"]) == 1
    only_target = db.targets[res_partial["target_receipt_ids"][0]]
    assert only_target["channel"] == "discord"

    # When ALL owner targets are covered by automation_finish -> not_applicable, 0 target rows
    res_all_covered = await fr_mod.enqueue_failure_notice_in_tx(
        conn,
        subject_kind="personal_automation",
        subject_id=str(uuid4()),
        source_key=str(uuid4()),
        recipient_user_id="user-1",
        failure_reason="usage_limit",
        delivery=held_delivery,
        targets=["feishu:user:ou_alice"],
    )
    assert res_all_covered is not None
    assert res_all_covered["aggregate_status"] == "not_applicable"
    assert res_all_covered["target_receipt_ids"] == []


@pytest.mark.asyncio
async def test_anti_spam_dedup_suppresses_consecutive_failures_and_resets_after_recovery_or_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "1")
    db = _InMemoryFailureNoticeDB(now=NOW)
    conn = db.make_conn()
    source_id = str(uuid4())

    # 1st failure wins slot for plan_limit:epoch:0
    r1 = await fr_mod.enqueue_failure_notice_in_tx(
        conn,
        subject_kind="personal_automation",
        subject_id=str(uuid4()),
        source_key=source_id,
        recipient_user_id="user-1",
        failure_reason="plan_limit",
        targets=["feishu:user:ou_alice"],
    )
    assert r1 is not None and r1["aggregate_status"] == "retrying" and not r1["suppressed"]

    # 2nd consecutive failure hits partial unique index -> suppressed with dedup_window_key=NULL
    r2 = await fr_mod.enqueue_failure_notice_in_tx(
        conn,
        subject_kind="personal_automation",
        subject_id=str(uuid4()),
        source_key=source_id,
        recipient_user_id="user-1",
        failure_reason="plan_limit",
        targets=["feishu:user:ou_alice"],
    )
    assert r2 is not None and r2["aggregate_status"] == "suppressed" and r2["suppressed"] is True
    assert r2["target_receipt_ids"] == []

    # After 1st notice fails terminally, partial unique index frees slot -> 3rd failure can alert!
    claimed = await fr_mod.claim_due_failure_notice_targets(limit=5, conn=conn)
    await fr_mod.settle_failure_notice_target_attempt(
        target_receipt_id=claimed[0]["target_receipt_id"],
        claim_token=claimed[0]["claim_token"],
        transport_res={"status": "failed", "error_code": "not_allowed", "sent_chunks": 0},
        conn=conn,
    )
    assert db.notices[r1["notice_id"]]["aggregate_status"] == "failed"

    r3 = await fr_mod.enqueue_failure_notice_in_tx(
        conn,
        subject_kind="personal_automation",
        subject_id=str(uuid4()),
        source_key=source_id,
        recipient_user_id="user-1",
        failure_reason="plan_limit",
        targets=["feishu:user:ou_alice"],
    )
    assert r3 is not None and r3["aggregate_status"] == "retrying" and not r3["suppressed"]

    # Bump recovery epoch on success -> 4th failure gets epoch:1 and alerts even if r3 succeeded!
    epoch = await fr_mod.bump_failure_notice_recovery_epoch_in_tx(
        conn, subject_kind="personal_automation", source_key=source_id
    )
    assert epoch == 1
    r4 = await fr_mod.enqueue_failure_notice_in_tx(
        conn,
        subject_kind="personal_automation",
        subject_id=str(uuid4()),
        source_key=source_id,
        recipient_user_id="user-1",
        failure_reason="plan_limit",
        targets=["feishu:user:ou_alice"],
    )
    assert r4 is not None and r4["aggregate_status"] == "retrying"
    assert r4["dedup_window_key"] == "plan_limit:epoch:1"


# ---------------------------------------------------------------------------
# 6. All Four subject_kinds Authorize & Claim Cleanly
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "subject_kind",
    ["personal_automation", "company_automation", "data_task", "wakeup"],
)
async def test_all_four_subject_kinds_plan_and_claim_authorize(
    monkeypatch: pytest.MonkeyPatch,
    subject_kind: str,
) -> None:
    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "1")
    db = _InMemoryFailureNoticeDB(now=NOW)
    recipient = f"user-{subject_kind}"
    open_id = f"ou_{subject_kind}"
    db.add_identity(recipient, "feishu", open_id)
    src_key = f"src-{subject_kind}"
    if subject_kind == "data_task":
        db.data_task_defs[src_key] = {"enabled": True, "notify_enabled": True}
        monkeypatch.setattr(
            dispatch_mod,
            "evaluate_user_notify_eligibility",
            create_autospec(
                dispatch_mod.evaluate_user_notify_eligibility,
                return_value=(True, None, [f"feishu:user:{open_id}"]),
            ),
        )
    conn = db.make_conn()

    enq = await fr_mod.enqueue_failure_notice_in_tx(
        conn,
        subject_kind=subject_kind,
        subject_id=str(uuid4()),
        source_key=src_key,
        recipient_user_id=recipient,
        failure_reason="subscription_quota_exhausted",
        targets=[f"feishu:user:{open_id}"],
    )
    assert enq is not None
    tr_id = enq["target_receipt_ids"][0]
    claimed_rows = await fr_mod.claim_due_failure_notice_targets(limit=5, conn=conn)
    assert len(claimed_rows) == 1
    tok = claimed_rows[0]["claim_token"]

    plan = await claims_mod.authorize_failure_notice_plan(
        target_receipt_id=tr_id,
        claim_token=tok,
        conn=conn,
        now=db.now,
    )
    assert plan["authorized"] is True
    assert plan["subject_kind"] == subject_kind
    assert plan["items"][0]["delivery_key"] == fr_mod.failure_notice_delivery_key(tr_id)

    claim = await claims_mod.authorize_and_claim_failure_notice(
        target_receipt_id=tr_id,
        claim_token=tok,
        conn=conn,
        now=db.now,
    )
    assert claim["claim_status"] == "claimed"
    assert claim["subject_kind"] == subject_kind
    assert claim["recipient_id"] == open_id


# ---------------------------------------------------------------------------
# 7. Execution List failure_notice Enrichment & No-Token Logging Guard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_execution_delivery_status_attaches_failure_notice_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _InMemoryFailureNoticeDB(now=NOW)
    conn = db.make_conn()
    exec_uuid = uuid4()
    auto_uuid = uuid4()

    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "1")
    enq = await fr_mod.enqueue_failure_notice_in_tx(
        conn,
        subject_kind="personal_automation",
        subject_id=str(exec_uuid),
        source_key=str(auto_uuid),
        recipient_user_id="user-1",
        failure_reason="plan_limit",
        targets=["feishu:user:ou_alice"],
    )
    assert enq is not None

    monkeypatch.setattr(
        eds_mod,
        "load_execution_notify_rows",
        create_autospec(eds_mod.load_execution_notify_rows, return_value={}),
    )

    resp = AutomationExecutionResponse(
        automation_execution_id=exec_uuid,
        automation_id=auto_uuid,
        status="failed",
        scheduled_at=NOW,
        created_at=NOW,
        failure_reason="plan_limit",
    )
    await eds_mod.enrich_executions_with_delivery_summary([resp], conn=conn)
    assert isinstance(resp.failure_notice, FailureNoticeSummary)
    assert resp.failure_notice.notice_id == enq["notice_id"]
    assert resp.failure_notice.status == "retrying"
    assert resp.failure_notice.total_targets == 1
    assert resp.failure_notice.retrying_count == 1

    # When flag is OFF, failure_notice stays None and load_failure_notice_summaries is not called
    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "0")
    load_spy = create_autospec(fr_mod.load_failure_notice_summaries, return_value={})
    monkeypatch.setattr(fr_mod, "load_failure_notice_summaries", load_spy)
    resp_off = AutomationExecutionResponse(
        automation_execution_id=exec_uuid,
        automation_id=auto_uuid,
        status="failed",
        scheduled_at=NOW,
        created_at=NOW,
    )
    await eds_mod.enrich_executions_with_delivery_summary([resp_off], conn=conn)
    assert resp_off.failure_notice is None
    assert load_spy.call_count == 0


@pytest.mark.asyncio
async def test_gateway_transport_never_logs_claim_token_or_service_token(
    caplog: pytest.LogCaptureFixture,
) -> None:
    tr_id = str(uuid4())
    secret_claim_tok = "11111111-2222-4333-8444-555555555555"
    secret_svc_tok = "svc-super-secret-token-xyz"

    http_client = create_autospec(httpx.AsyncClient, instance=True)
    http_client.post.side_effect = httpx.ConnectError("refused")

    with caplog.at_level(logging.DEBUG, logger=transport_mod.logger.name):
        res = await transport_mod.post_failure_notice_gateway_notify(
            tr_id,
            secret_claim_tok,
            target="feishu:user:ou_alice",
            gateway_url="http://127.0.0.1:8962",
            service_token=secret_svc_tok,
            http_client=http_client,
        )
    assert res["status"] == "failed"
    assert res["error_code"] == "ConnectError"
    all_logs = "\n".join(r.getMessage() for r in caplog.records)
    assert secret_claim_tok not in all_logs
    assert secret_svc_tok not in all_logs


@pytest.mark.asyncio
async def test_automation_settlement_invokes_in_tx_failure_notice_hook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``automation_settlement.settle`` invokes ``on_automation_settle_in_tx`` inside
    ``leave_finish`` (same transaction as ``settle_execution``) and wakes dispatcher after commit."""
    from src.dalton.database import automation_recycle as recycle_mod
    from src.server.services import automation_outcomes as outcomes_mod
    from src.server.services import automation_settlement as settle_mod
    from src.server.services import webhook_client as wh_mod

    exec_id = str(uuid4())
    auto_id = str(uuid4())
    automation = {
        "automation_id": auto_id,
        "user_id": "user-settle-1",
        "name": "Morning Quota Task",
        "trigger_type": "cron",
    }
    in_tx_calls: list[dict[str, Any]] = []
    wake_calls: list[int] = []

    async def _fake_on_settle(conn: Any, **kwargs: Any) -> dict[str, Any] | None:
        in_tx_calls.append({"conn": conn, **kwargs})
        return {"notice_id": str(uuid4()), "aggregate_status": "retrying"}

    def _fake_wake() -> None:
        wake_calls.append(1)

    monkeypatch.setattr(
        fr_mod,
        "on_automation_settle_in_tx",
        create_autospec(fr_mod.on_automation_settle_in_tx, side_effect=_fake_on_settle),
    )
    monkeypatch.setattr(
        fr_mod,
        "wake_failure_notice_dispatcher",
        create_autospec(fr_mod.wake_failure_notice_dispatcher, side_effect=_fake_wake),
    )
    monkeypatch.setattr(
        recycle_mod,
        "automation_is_soft_deleted",
        create_autospec(recycle_mod.automation_is_soft_deleted, return_value=False),
    )
    wh_double = create_autospec(wh_mod.WebhookClient, instance=True)
    wh_double.fire_event.return_value = None
    monkeypatch.setattr(settle_mod, "WebhookClient", lambda: wh_double)

    tx_conn = create_autospec(psycopg.AsyncConnection, instance=True)

    async def _fake_settle_execution(
        eid: str,
        *,
        in_transaction: Any = None,
        **_kw: Any,
    ) -> dict[str, Any]:
        settled_row = {
            "automation_execution_id": eid,
            "conversation_thread_id": None,
            "conversation_response_id": None,
            "delivery": None,
            "settled_from": "running",
        }
        if in_transaction is not None:
            await in_transaction(tx_conn, settled_row)
        return settled_row

    monkeypatch.setattr(
        exec_db,
        "settle_execution",
        create_autospec(exec_db.settle_execution, side_effect=_fake_settle_execution),
    )

    ok = await settle_mod.settle(
        automation,
        exec_id,
        outcomes_mod.Outcome.SUBSCRIPTION_LIMITED,
        error="Subscription quota exhausted",
    )
    assert ok is True
    assert len(in_tx_calls) == 1
    assert in_tx_calls[0]["conn"] is tx_conn
    assert in_tx_calls[0]["outcome_status"] == "failed"
    assert in_tx_calls[0]["failure_reason"] == "plan_limit"
    assert len(wake_calls) == 1


@pytest.mark.asyncio
async def test_channels_router_internal_failure_notice_plan_and_claim_routes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Internal failure-notice plan & I-6 claim routes enforce service token and forward claim_token."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from src.dalton.app.channels_router import channels_router
    from src.dalton.database import channel_gateway as cg_db

    svc_tok = "s" * 40
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", svc_tok)
    tr_id = str(uuid4())
    tok = str(uuid4())

    plan_spy = create_autospec(
        claims_mod.authorize_failure_notice_plan,
        return_value={"authorized": True, "status": "authorized", "target_receipt_id": tr_id},
    )
    claim_spy = create_autospec(
        claims_mod.authorize_and_claim_failure_notice,
        return_value={"claim_status": "claimed", "platform": "feishu", "recipient_id": "ou_alice"},
    )
    monkeypatch.setattr(claims_mod, "authorize_failure_notice_plan", plan_spy)
    monkeypatch.setattr(claims_mod, "authorize_and_claim_failure_notice", claim_spy)
    monkeypatch.setattr(cg_db, "reject_company_system_auth", lambda _u: None)

    app = FastAPI()
    app.include_router(channels_router, prefix="/api/v1/dalton")
    client = TestClient(app)

    r_plan = client.post(
        "/api/v1/dalton/channels/internal/failure-notices/plan",
        headers={"X-Service-Token": svc_tok},
        json={"target_receipt_id": tr_id, "claim_token": tok},
    )
    assert r_plan.status_code == 200
    assert r_plan.json()["authorized"] is True
    plan_spy.assert_awaited_once_with(target_receipt_id=tr_id, claim_token=tok)

    r_claim = client.post(
        "/api/v1/dalton/channels/internal/deliveries/authorize-and-claim",
        headers={"X-Service-Token": svc_tok},
        json={
            "delivery_key": fr_mod.failure_notice_delivery_key(tr_id),
            "kind": "failure_notice",
            "claim_token": tok,
            "run_id": tr_id,
            "target": "feishu:user:ou_alice",
            "has_non_empty_text": True,
            "total_chunks": 1,
        },
    )
    assert r_claim.status_code == 200
    assert r_claim.json()["claim_status"] == "claimed"
    assert claim_spy.await_count == 1
    assert claim_spy.await_args.kwargs["claim_token"] == tok


@pytest.mark.asyncio
async def test_data_job_finalize_task_run_enqueues_failure_notice_and_bumps_epoch_in_tx(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """``data_jobs/scheduler.py:finalize_task_run`` calls ``enqueue_failure_notice_in_tx`` on
    non-trial failure and ``bump_failure_notice_recovery_epoch_in_tx`` on non-trial success,
    strictly inside the terminal ``conn.transaction()`` block."""
    from src.dalton.data_jobs import container_runner as cr_mod
    from src.dalton.data_jobs import evaluators as eval_mod
    from src.dalton.data_jobs import scheduler as sched_mod

    in_tx_active = {"flag": False}
    enq_events: list[tuple[bool, dict[str, Any]]] = []
    bump_events: list[tuple[bool, dict[str, Any]]] = []
    wake_calls: list[int] = []

    async def _fake_enq(conn: Any, **kwargs: Any) -> dict[str, Any]:
        enq_events.append((in_tx_active["flag"], {"conn": conn, **kwargs}))
        return {"notice_id": str(uuid4()), "aggregate_status": "retrying"}

    async def _fake_bump(conn: Any, **kwargs: Any) -> int:
        bump_events.append((in_tx_active["flag"], {"conn": conn, **kwargs}))
        return 1

    monkeypatch.setattr(
        fr_mod,
        "enqueue_failure_notice_in_tx",
        create_autospec(fr_mod.enqueue_failure_notice_in_tx, side_effect=_fake_enq),
    )
    monkeypatch.setattr(
        fr_mod,
        "bump_failure_notice_recovery_epoch_in_tx",
        create_autospec(fr_mod.bump_failure_notice_recovery_epoch_in_tx, side_effect=_fake_bump),
    )
    monkeypatch.setattr(
        fr_mod,
        "wake_failure_notice_dispatcher",
        create_autospec(fr_mod.wake_failure_notice_dispatcher, side_effect=lambda: wake_calls.append(1)),
    )
    monkeypatch.setattr(
        sched_mod,
        "check_scheduler_lock",
        create_autospec(sched_mod.check_scheduler_lock, return_value=None),
    )
    monkeypatch.setattr(
        sched_mod,
        "freeze_task_run_artifacts",
        create_autospec(sched_mod.freeze_task_run_artifacts, return_value=None),
    )

    conn = create_autospec(psycopg.AsyncConnection, instance=True)

    @asynccontextmanager
    async def _tx():
        in_tx_active["flag"] = True
        try:
            yield
        finally:
            in_tx_active["flag"] = False

    @asynccontextmanager
    async def _cur(*_a: Any, **_kw: Any):
        cur = create_autospec(psycopg.AsyncCursor, instance=True)
        cur.rowcount = 1
        cur.fetchone.return_value = {"consecutive_failures": 1}
        yield cur

    conn.transaction.side_effect = _tx
    conn.cursor.side_effect = _cur
    lock_conn = create_autospec(psycopg.AsyncConnection, instance=True)

    paths = cr_mod.DataTaskPathMap(
        host_var_dir=tmp_path,
        backend_var_dir=tmp_path,
    )
    claimed = sched_mod.ClaimedTaskRun(
        run_id=str(uuid4()),
        job_key="daily-macro-fetch",
        generation=1,
        runner="container",
        command_argv=["python", "-c", "pass"],
        workdir="/tmp",
        timeout_seconds=300,
        no_output_timeout_seconds=120,
        required_secrets=[],
        notify_enabled=True,
        scheduled_slot_utc=NOW,
        deadline_utc=NOW + timedelta(minutes=10),
        is_trial=False,
        trigger_source="cron",
    )
    outcome = cr_mod.ContainerInspectionOutcome(
        container_id=None,
        running=False,
        exit_code=1,
        oom_killed=False,
        log_tail="quota error",
    )

    # 1. Non-trial failure -> enqueues inside tx and wakes dispatcher after commit
    committed, _cf = await sched_mod.finalize_task_run(
        conn,
        lock_conn=lock_conn,
        docker_client=None,
        claimed=claimed,
        container_id=None,
        outcome=outcome,
        evaluation=eval_mod.TaskEvaluationResult(
            ok=False,
            status="failed",
            failure_reason="subscription_quota_exhausted",
        ),
        path_map=paths,
    )
    assert committed is True
    assert len(enq_events) == 1
    assert enq_events[0][0] is True  # strictly inside conn.transaction()
    assert enq_events[0][1]["subject_kind"] == "data_task"
    assert enq_events[0][1]["source_key"] == "daily-macro-fetch"
    assert enq_events[0][1]["failure_reason"] == "subscription_quota_exhausted"
    assert len(wake_calls) == 1

    # 2. Non-trial success -> bumps recovery_epoch inside tx
    committed_ok, _cf2 = await sched_mod.finalize_task_run(
        conn,
        lock_conn=lock_conn,
        docker_client=None,
        claimed=claimed,
        container_id=None,
        outcome=cr_mod.ContainerInspectionOutcome(
            container_id=None,
            running=False,
            exit_code=0,
            oom_killed=False,
            log_tail="",
        ),
        evaluation=eval_mod.TaskEvaluationResult(ok=True, status="succeeded"),
        path_map=paths,
    )
    assert committed_ok is True
    assert len(bump_events) == 1
    assert bump_events[0][0] is True  # strictly inside conn.transaction()
    assert bump_events[0][1]["subject_kind"] == "data_task"
    assert bump_events[0][1]["source_key"] == "daily-macro-fetch"


# ---------------------------------------------------------------------------
# 8. Round 2 Review Fixes (Sweeper, Rollback, Per-Target Claim, Data-Task Push
#    Permissions, Weixin Lock Order, Stable Dedup Key, Script List APIs, Seal)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_failure_notice_sweeper_periodic_scan_and_switch_off_noop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Periodic sweeper runs independently without preflight traffic and is a strict no-op when OFF."""
    import asyncio

    calls: list[dict[str, Any]] = []

    async def _fake_process(**kwargs: Any) -> dict[str, int]:
        calls.append(kwargs)
        return {"reconciled": 1, "claimed": 1, "sent": 1, "failed": 0, "uncertain": 0}

    proc_spy = create_autospec(fr_mod.process_due_failure_notices, side_effect=_fake_process)
    sweeper = fr_mod.FailureNoticeSweeper(interval_s=0.05, limit=7, max_duration_s=10.0, process_fn=proc_spy)

    # Switch OFF -> zero calls
    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "0")
    off_res = await sweeper.run_once()
    assert off_res["claimed"] == 0
    assert proc_spy.await_count == 0

    # Switch ON -> periodic background loop ticks without any preflight activity
    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "1")
    sweeper.start()
    try:
        for _ in range(20):
            if len(calls) >= 2:
                break
            await asyncio.sleep(0.03)
    finally:
        await sweeper.stop()
    assert len(calls) >= 2
    assert calls[0]["limit"] == 7


@pytest.mark.asyncio
async def test_on_automation_settle_in_tx_propagates_sql_error_for_rollback_and_is_noop_when_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When enabled, enqueue SQL failures propagate so outer settlement rolls back; when OFF, enqueue never runs."""
    from src.dalton.database import automation_recycle as recycle_mod

    monkeypatch.setattr(
        recycle_mod,
        "automation_is_soft_deleted",
        create_autospec(recycle_mod.automation_is_soft_deleted, return_value=False),
    )
    enq_boom = create_autospec(
        fr_mod.enqueue_failure_notice_in_tx,
        side_effect=psycopg.OperationalError("lock timeout"),
    )
    monkeypatch.setattr(fr_mod, "enqueue_failure_notice_in_tx", enq_boom)

    conn = create_autospec(psycopg.AsyncConnection, instance=True)
    automation = {
        "automation_id": str(uuid4()),
        "user_id": "user-rollback-1",
        "name": "Rollback Test Task",
    }

    # Switch OFF -> strict no-op, enqueue never invoked
    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "0")
    res_off = await fr_mod.on_automation_settle_in_tx(
        conn,
        automation=automation,
        execution_id=str(uuid4()),
        outcome_status="failed",
        failure_reason="plan_limit",
    )
    assert res_off is None
    assert enq_boom.await_count == 0

    # Switch ON -> OperationalError MUST propagate (never swallowed)
    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "1")
    with pytest.raises(psycopg.OperationalError, match="lock timeout"):
        await fr_mod.on_automation_settle_in_tx(
            conn,
            automation=automation,
            execution_id=str(uuid4()),
            outcome_status="failed",
            failure_reason="plan_limit",
        )
    assert enq_boom.await_count == 1


@pytest.mark.asyncio
async def test_process_due_failure_notices_claims_per_target_respecting_time_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Targets are claimed one-by-one right before dispatch; targets remaining after budget expiry stay pending with attempt_count=0."""
    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "1")
    db = _InMemoryFailureNoticeDB(now=NOW)
    conn = db.make_conn()

    enq = await fr_mod.enqueue_failure_notice_in_tx(
        conn,
        subject_kind="personal_automation",
        subject_id=str(uuid4()),
        source_key=str(uuid4()),
        recipient_user_id="user-budget",
        failure_reason="plan_limit",
        targets=["feishu:user:ou_t01", "discord:user:123456789012345678", "weixin:user:wx_t3"],
    )
    assert enq is not None and len(enq["target_receipt_ids"]) == 3
    tr_ids = list(enq["target_receipt_ids"])

    # Advance monotonic clock during first post so budget expires right after target #1
    clock = {"now": 100.0}
    monkeypatch.setattr(fr_mod.time, "monotonic", lambda: clock["now"])

    dispatched: list[str] = []

    async def _slow_post(
        target_receipt_id: str,
        claim_token: str,
        *,
        target: str,
        **_kw: Any,
    ) -> dict[str, Any]:
        _ = claim_token, target
        dispatched.append(target_receipt_id)
        # First target consumes the full 5s cycle budget
        clock["now"] += 6.0
        return {"ok": True, "status": "sent", "items_sent": 1, "items_total": 1}

    post_spy = create_autospec(fr_mod.post_failure_notice_gateway_notify, side_effect=_slow_post)
    stats = await fr_mod.process_due_failure_notices(
        limit=10,
        max_duration_s=5.0,
        post_fn=post_spy,
        conn=conn,
    )
    assert stats["claimed"] == 1
    assert stats["sent"] == 1
    assert len(dispatched) == 1

    # Remaining two targets MUST still be untouched: pending, attempt_count=0, claim_token=None
    untouched = [db.targets[tid] for tid in tr_ids if tid != dispatched[0]]
    assert len(untouched) == 2
    for t in untouched:
        assert t["status"] == "pending"
        assert t["attempt_count"] == 0
        assert t["claim_token"] is None
        assert t["claim_expires_at"] is None


@pytest.mark.asyncio
async def test_data_task_enqueue_and_claim_respect_push_settings_and_exclude_notify_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Data-task failure notices enforce push permissions at enqueue & claim, never fall back to bound DM,
    and exclude targets already covered by ``notify_on_failure``."""
    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "1")
    db = _InMemoryFailureNoticeDB(now=NOW)
    admin_uid = "admin-user-1"
    admin_open_id = "ou_admin_1"
    db.add_identity(admin_uid, "feishu", admin_open_id)
    conn = db.make_conn()

    # 1. Data task has notify_enabled=False -> not_applicable, 0 targets (even though admin has bound DM)
    db.data_task_defs["job-disabled-notify"] = {"enabled": True, "notify_enabled": False}
    enq_disabled = await fr_mod.enqueue_failure_notice_in_tx(
        conn,
        subject_kind="data_task",
        subject_id=str(uuid4()),
        source_key="job-disabled-notify",
        recipient_user_id=admin_uid,
        failure_reason="exit_code_1",
        data_task_notify_enabled=False,
    )
    assert enq_disabled is not None
    assert enq_disabled["aggregate_status"] == "not_applicable"
    assert enq_disabled["target_receipt_ids"] == []

    # 2. Primary admin explicitly cleared personal DM targets -> unconfigured (never falls back to bound DM)
    real_eval_elig = dispatch_mod.evaluate_user_notify_eligibility
    db.data_task_defs["job-empty-targets"] = {"enabled": True, "notify_enabled": True}
    db.user_prefs[admin_uid] = {
        "user_id": admin_uid,
        "model_preference": {"dalton_notify_enabled": True, "dalton_notify_targets": []},
        "other_preference": None,
    }
    enq_empty = await fr_mod.enqueue_failure_notice_in_tx(
        conn,
        subject_kind="data_task",
        subject_id=str(uuid4()),
        source_key="job-empty-targets",
        recipient_user_id=admin_uid,
        failure_reason="exit_code_1",
        data_task_notify_enabled=True,
    )
    assert enq_empty is not None
    assert enq_empty["aggregate_status"] == "unconfigured"
    assert enq_empty["target_receipt_ids"] == []
    db.user_prefs.pop(admin_uid, None)

    # 3. notify_on_failure already dispatched to the same DM -> excluded (no double notify)
    db.data_task_defs["job-nof"] = {"enabled": True, "notify_enabled": True}
    monkeypatch.setattr(
        dispatch_mod,
        "evaluate_user_notify_eligibility",
        create_autospec(
            real_eval_elig,
            return_value=(True, None, [f"feishu:user:{admin_open_id}"]),
        ),
    )
    enq_nof = await fr_mod.enqueue_failure_notice_in_tx(
        conn,
        subject_kind="data_task",
        subject_id=str(uuid4()),
        source_key="job-nof",
        recipient_user_id=admin_uid,
        failure_reason="exit_code_1",
        data_task_notify_enabled=True,
        data_task_notify_status="dispatched",
    )
    assert enq_nof is not None
    assert enq_nof["aggregate_status"] == "not_applicable"
    assert enq_nof["target_receipt_ids"] == []

    # 4. Eligible data task enqueues DM target, then task push is disabled before claim -> claim denies terminally
    db.data_task_defs["job-claim-recheck"] = {"enabled": True, "notify_enabled": True}
    enq_ok = await fr_mod.enqueue_failure_notice_in_tx(
        conn,
        subject_kind="data_task",
        subject_id=str(uuid4()),
        source_key="job-claim-recheck",
        recipient_user_id=admin_uid,
        failure_reason="exit_code_1",
        data_task_notify_enabled=True,
        data_task_notify_status="skipped",
    )
    assert enq_ok is not None and len(enq_ok["target_receipt_ids"]) == 1
    tr_id = enq_ok["target_receipt_ids"][0]
    claimed = await fr_mod.claim_due_failure_notice_targets(limit=5, conn=conn)
    tok = next(r["claim_token"] for r in claimed if r["target_receipt_id"] == tr_id)

    # Admin turns off per-task push between enqueue and claim
    db.data_task_defs["job-claim-recheck"]["notify_enabled"] = False
    plan_denied = await claims_mod.authorize_failure_notice_plan(
        target_receipt_id=tr_id,
        claim_token=tok,
        conn=conn,
        now=db.now,
    )
    assert plan_denied["authorized"] is False
    assert plan_denied["code"] == "task_notify_disabled"

    claim_denied = await claims_mod.authorize_and_claim_failure_notice(
        target_receipt_id=tr_id,
        claim_token=tok,
        conn=conn,
        now=db.now,
    )
    assert claim_denied["claim_status"] == "denied"
    assert claim_denied["code"] == "task_notify_disabled"
    assert fr_mod.is_failure_notice_terminal_error_code(claim_denied["code"]) is True


@pytest.mark.asyncio
async def test_weixin_claim_locks_account_for_key_share_before_delivery_for_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Weixin failure-notice retry locks ``dalton_channel_weixin_accounts FOR KEY SHARE``
    strictly BEFORE ``dalton_channel_deliveries FOR UPDATE`` (preventing AB-BA deadlock with unbind)."""
    from src.dalton.database import weixin_multi_account as wx_db
    from src.config import encryption as enc_mod

    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "1")
    db = _InMemoryFailureNoticeDB(now=NOW)
    uid = "wx-lock-user"
    wx_uid = "wx_user_lock_1@im.wechat"
    db.add_identity(uid, "weixin", wx_uid)
    wx_acc_id = db.weixin_accounts[uid]["account_id"]
    conn = db.make_conn()

    enq = await fr_mod.enqueue_failure_notice_in_tx(
        conn,
        subject_kind="personal_automation",
        subject_id=str(uuid4()),
        source_key=str(uuid4()),
        recipient_user_id=uid,
        failure_reason="plan_limit",
        targets=[f"weixin:user:{wx_uid}"],
    )
    assert enq is not None
    tr_id = enq["target_receipt_ids"][0]
    claimed = await fr_mod.claim_due_failure_notice_targets(limit=5, conn=conn)
    tok = claimed[0]["claim_token"]

    # Pre-seed an existing failed delivery row pointing to wx_acc_id (simulating a retry)
    d_key = fr_mod.failure_notice_delivery_key(tr_id)
    db.channel_deliveries[d_key] = {
        "delivery_key": d_key,
        "user_id": uid,
        "platform": "weixin",
        "target_address": "weixin:@me",
        "status": "failed",
        "sent_chunks": 0,
        "weixin_account_id": wx_acc_id,
    }

    monkeypatch.setattr(enc_mod, "get_encryption_key", lambda: "test-key")
    monkeypatch.setattr(
        wx_db,
        "resolve_weixin_account_context_token_in_tx",
        create_autospec(
            wx_db.resolve_weixin_account_context_token_in_tx,
            return_value=("ctx-token-ok", 1, False),
        ),
    )

    db.sql_log.clear()
    claim = await claims_mod.authorize_and_claim_failure_notice(
        target_receipt_id=tr_id,
        claim_token=tok,
        conn=conn,
        now=db.now,
    )
    assert claim["claim_status"] == "claimed"
    assert claim["weixin_account_id"] == wx_acc_id

    wx_lock_indices = [
        idx
        for idx, sql in enumerate(db.sql_log)
        if "FROM dalton_channel_weixin_accounts" in sql and "FOR KEY SHARE" in sql
    ]
    del_lock_indices = [
        idx
        for idx, sql in enumerate(db.sql_log)
        if "FROM dalton_channel_deliveries" in sql and "FOR UPDATE" in sql
    ]
    assert len(wx_lock_indices) == 1
    assert len(del_lock_indices) == 1
    assert wx_lock_indices[0] < del_lock_indices[0]


@pytest.mark.asyncio
async def test_data_task_dedup_key_uses_stable_failure_code_ignoring_dates_and_prose(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Consecutive data-task failures of the same type with different dates/details share one dedup_window_key."""
    from src.dalton.data_jobs import evaluators as eval_mod

    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "1")
    db = _InMemoryFailureNoticeDB(now=NOW)
    conn = db.make_conn()

    # Evaluator outputs with different dates on day 1 vs day 2
    ev1 = eval_mod.evaluate_task_run(
        eval_mod.TaskEvaluationContext(
            job_key="daily-macro",
            exit_code=1,
            stdout='{"stale_reason": "stale_data", "index_dates": {"csi300": "2026-11-26"}}',
        )
    )
    ev2 = eval_mod.evaluate_task_run(
        eval_mod.TaskEvaluationContext(
            job_key="daily-macro",
            exit_code=1,
            stdout='{"stale_reason": "stale_data", "index_dates": {"csi300": "2026-11-27"}}',
        )
    )
    assert ev1.failure_reason != ev2.failure_reason
    assert ev1.details["index_dates"] == {"csi300": "2026-11-26"}
    assert ev2.details["index_dates"] == {"csi300": "2026-11-27"}

    code1 = fr_mod.normalize_data_task_failure_code(
        ev1.failure_reason, explicit_code=ev1.failure_code, details=ev1.details
    )
    code2 = fr_mod.normalize_data_task_failure_code(
        ev2.failure_reason, explicit_code=ev2.failure_code, details=ev2.details
    )
    assert code1 == code2 == "stale_data"

    # Also verify evaluator colon-delimited date reasons normalize cleanly
    assert (
        fr_mod.normalize_data_task_failure_code(
            "t5_stale_unwind_date:2026-11-25:ref=2026-11-27:min=2026-11-26"
        )
        == "t5_stale_unwind_date"
    )
    assert (
        fr_mod.normalize_data_task_failure_code(
            "sentiment_signals_stale:2026-11-20:ref=2026-11-27:age_days=7"
        )
        == "sentiment_signals_stale"
    )
    assert (
        fr_mod.normalize_data_task_failure_code("2026-11-27 抓取失败：上游超时")
        == "failed"
    )

    r1 = await fr_mod.enqueue_failure_notice_in_tx(
        conn,
        subject_kind="data_task",
        subject_id=str(uuid4()),
        source_key="daily-macro",
        recipient_user_id="admin-1",
        failure_reason=ev1.failure_reason or "failed",
        detail=ev1.failure_reason,
        metadata={"job_key": "daily-macro", "index_dates": ev1.details.get("index_dates")},
        targets=["feishu:user:ou_admin"],
    )
    r2 = await fr_mod.enqueue_failure_notice_in_tx(
        conn,
        subject_kind="data_task",
        subject_id=str(uuid4()),
        source_key="daily-macro",
        recipient_user_id="admin-1",
        failure_reason=ev2.failure_reason or "failed",
        detail=ev2.failure_reason,
        metadata={"job_key": "daily-macro", "index_dates": ev2.details.get("index_dates")},
        targets=["feishu:user:ou_admin"],
    )
    assert r1 is not None and r1["aggregate_status"] == "retrying"
    assert r1["dedup_window_key"] == "stale_data:epoch:0"
    assert db.notices[r1["notice_id"]]["summary_json"]["index_dates"] == {"csi300": "2026-11-26"}
    assert "2026-11-26" in db.notices[r1["notice_id"]]["summary_json"]["detail"]
    assert r2 is not None and r2["aggregate_status"] == "suppressed"
    assert r2["suppressed"] is True


def test_execution_list_api_omits_failure_notice_when_off_and_returns_on_script_endpoints_when_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real FastAPI execution-list endpoints (company feed + data-task history) omit ``failure_notice``
    when the flag is OFF and return populated ``failure_notice`` on ``ScriptRunResponse`` when ON."""
    from typing import get_args

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from src.dalton.database import company_data_tasks as company_data_db
    from src.dalton.services import company_automations as company_auto_svc
    from src.dalton.services import company_task_read as ctr_mod
    from src.server.app import automations as auto_router_mod
    from src.server.dependencies.principal import Principal, ReadPrincipal
    from src.server.models.automation import (
        AutomationRunResponse,
        ScriptExecutionResponse,
        ScriptRunResponse,
    )

    script_run_id = uuid4()
    agent_exec_id = uuid4()
    agent_auto_id = uuid4()
    job_key = "daily-macro-fetch"

    script_row = {
        "engine_kind": "script",
        "automation_execution_id": script_run_id,
        "automation_id": f"data:{job_key}",
        "automation_name": "Daily Macro Fetch",
        "status": "failed",
        "scheduled_at": NOW,
        "started_at": NOW,
        "completed_at": NOW,
        "created_at": NOW,
        "exit_code": 1,
        "failure_reason": "exit_code_1",
        "notify_status": "skipped",
        "triggered_by_user_id": None,
        "log_tail": None,
        "trigger_source": "cron",
    }
    agent_row = {
        "engine_kind": "agent",
        "automation_execution_id": agent_exec_id,
        "automation_id": agent_auto_id,
        "automation_name": "Company Brief",
        "trigger_type": "cron",
        "status": "failed",
        "scheduled_at": NOW,
        "started_at": NOW,
        "completed_at": NOW,
        "created_at": NOW,
        "failure_reason": "plan_limit",
    }

    notice_summaries = {
        str(script_run_id).lower(): {
            "notice_id": str(uuid4()),
            "subject_kind": "data_task",
            "status": "delivered",
            "failure_reason": "exit_code_1",
            "total_targets": 1,
            "sent_count": 1,
            "failed_count": 0,
            "retrying_count": 0,
            "last_error_code": None,
            "updated_at": NOW,
        },
        str(agent_exec_id).lower(): {
            "notice_id": str(uuid4()),
            "subject_kind": "company_automation",
            "status": "retrying",
            "failure_reason": "plan_limit",
            "total_targets": 1,
            "sent_count": 0,
            "failed_count": 0,
            "retrying_count": 1,
            "last_error_code": None,
            "updated_at": NOW,
        },
    }

    monkeypatch.setattr(
        company_auto_svc,
        "require_company_scope_read_access",
        create_autospec(company_auto_svc.require_company_scope_read_access, return_value=None),
    )
    monkeypatch.setattr(
        ctr_mod,
        "require_company_scope_read_access",
        create_autospec(ctr_mod.require_company_scope_read_access, return_value=None),
    )
    monkeypatch.setattr(
        ctr_mod,
        "_require_complete_manifest",
        create_autospec(ctr_mod._require_complete_manifest, return_value=[job_key]),
    )
    monkeypatch.setattr(
        ctr_mod,
        "_require_known_manifest_key",
        create_autospec(ctr_mod._require_known_manifest_key, return_value=None),
    )
    monkeypatch.setattr(
        company_data_db,
        "get_script_def_row",
        create_autospec(
            company_data_db.get_script_def_row,
            return_value={"job_key": job_key, "deleted_at": None},
        ),
    )
    monkeypatch.setattr(
        company_data_db,
        "list_company_agent_execution_window",
        create_autospec(
            company_data_db.list_company_agent_execution_window,
            return_value=[agent_row],
        ),
    )
    monkeypatch.setattr(
        company_data_db,
        "list_script_execution_window",
        create_autospec(
            company_data_db.list_script_execution_window,
            return_value=[script_row],
        ),
    )
    monkeypatch.setattr(
        eds_mod,
        "load_execution_notify_rows",
        create_autospec(eds_mod.load_execution_notify_rows, return_value={}),
    )
    monkeypatch.setattr(
        fr_mod,
        "load_failure_notice_summaries",
        create_autospec(fr_mod.load_failure_notice_summaries, return_value=notice_summaries),
    )

    app = FastAPI()
    app.include_router(auto_router_mod.router)
    read_principal_dep = get_args(ReadPrincipal)[1].dependency
    app.dependency_overrides[read_principal_dep] = lambda: Principal(user_id="admin-1", auth="session")
    client = TestClient(app)

    # 1. Switch OFF -> both endpoints omit ``failure_notice`` key completely (preserving pre-change shape)
    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "0")
    r_feed_off = client.get("/api/v1/automations/executions?scope=company")
    assert r_feed_off.status_code == 200
    for item in r_feed_off.json()["executions"]:
        assert "failure_notice" not in item

    r_hist_off = client.get(f"/api/v1/automations/data:{job_key}/executions")
    assert r_hist_off.status_code == 200
    for item in r_hist_off.json()["executions"]:
        assert "failure_notice" not in item

    # Direct model check for ScriptExecutionResponse / AutomationRunResponse / ScriptRunResponse when OFF
    assert "failure_notice" not in ScriptExecutionResponse(
        automation_execution_id=script_run_id,
        automation_id=f"data:{job_key}",
        status="failed",
        scheduled_at=NOW,
        created_at=NOW,
    ).model_dump()
    assert "failure_notice" not in AutomationRunResponse.model_validate(agent_row).model_dump()
    assert "failure_notice" not in ScriptRunResponse.model_validate(script_row).model_dump()

    # 2. Switch ON -> BOTH company execution feed and data-task history return ``failure_notice`` on script runs
    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "1")
    r_feed_on = client.get("/api/v1/automations/executions?scope=company")
    assert r_feed_on.status_code == 200
    feed_by_id = {e["automation_execution_id"]: e for e in r_feed_on.json()["executions"]}
    assert feed_by_id[str(script_run_id)]["failure_notice"]["status"] == "delivered"
    assert feed_by_id[str(script_run_id)]["failure_notice"]["subject_kind"] == "data_task"
    assert feed_by_id[str(agent_exec_id)]["failure_notice"]["status"] == "retrying"

    r_hist_on = client.get(f"/api/v1/automations/data:{job_key}/executions")
    assert r_hist_on.status_code == 200
    hist_items = r_hist_on.json()["executions"]
    assert len(hist_items) == 1
    assert hist_items[0]["automation_execution_id"] == str(script_run_id)
    assert hist_items[0]["failure_notice"]["status"] == "delivered"


@pytest.mark.asyncio
async def test_finish_held_run_passes_final_attempt_on_last_outbox_try_only_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``_finish_held_run`` sends ``final_attempt=True`` on the last outbox attempt when the switch is ON,
    and keeps the original call shape when the switch is OFF."""
    from src.server.database import automation as auto_db
    from src.server.services import automation_settlement as settle_mod
    from src.server.services.hook_outbox import MAX_ATTEMPTS

    exec_id = str(uuid4())
    auto_id = str(uuid4())
    job_base = {
        "hook_outbox_id": str(uuid4()),
        "conversation_thread_id": str(uuid4()),
        "run_id": str(uuid4()),
        "attempts": MAX_ATTEMPTS,
        "payload": {
            "execution_id": exec_id,
            "automation_id": auto_id,
            "user_id": "user-1",
            "status": "failed",
            "delivery": {
                "id": exec_id,
                "targets": [
                    {"entry": "feishu:@me", "address": "feishu:@me", "name": "DM", "ok": True}
                ],
            },
            "recorded": False,
            "answered": False,
        },
    }
    monkeypatch.setattr(
        auto_db,
        "get_automation",
        create_autospec(
            auto_db.get_automation,
            return_value={"automation_id": auto_id, "user_id": "user-1", "name": "Task"},
        ),
    )
    monkeypatch.setattr(
        settle_mod,
        "_keep_record",
        create_autospec(settle_mod._keep_record, return_value=True),
    )

    captured_kwargs: list[dict[str, Any]] = []

    async def _fake_finish_run(*_args: Any, **kwargs: Any) -> automation_delivery.Finish:
        captured_kwargs.append(dict(kwargs))
        return automation_delivery.Finish(
            [{"method": "feishu:@me", "address": "feishu:@me", "name": "DM", "success": False, "via": None, "error": "failed"}],
            retry=False,
            answered=True,
        )

    finish_spy = create_autospec(automation_delivery.finish_run, side_effect=_fake_finish_run)
    monkeypatch.setattr(automation_delivery, "finish_run", finish_spy)

    # Switch OFF -> final_attempt NOT passed
    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "0")
    await settle_mod._finish_held_run(dict(job_base))
    assert "final_attempt" not in captured_kwargs[-1]

    # Switch ON + attempts == MAX_ATTEMPTS -> final_attempt=True passed so gateway seals finishing run
    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "1")
    await settle_mod._finish_held_run(dict(job_base))
    assert captured_kwargs[-1].get("final_attempt") is True

    # Switch ON + attempts < MAX_ATTEMPTS -> final_attempt NOT passed yet (503 retry stays active)
    early_job = {**job_base, "attempts": 1}
    await settle_mod._finish_held_run(early_job)
    assert "final_attempt" not in captured_kwargs[-1]


# ---------------------------------------------------------------------------
# Round 3 audit fixes (Items 1, 2, 4, 5, 7)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pre_run_quota_settle_rollback_persists_params_and_recovery_keeps_reason_single_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 1: When pre-run quota-limit settlement rolls back due to transient enqueue SQL error,
    original failure_reason, quota flag, and one-shot price alert policy are persisted so
    abandoned-firing recovery retries with the exact same parameters and creates strictly 1 receipt."""
    from fastapi import HTTPException
    from src.dalton.database import automation_recycle as recycle_mod
    from src.server.services import account as account_mod
    from src.server.services import automation_executor as executor_mod
    from src.server.services import automation_outcomes as outcomes_mod
    from src.server.services import automation_settlement as settle_mod
    from src.server.services import webhook_client as wh_mod
    from src.server.services.turn_runtime import TurnRoute

    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "1")
    db = _InMemoryFailureNoticeDB(now=NOW)
    conn = db.make_conn()

    user_id = "user-r3-item1"
    auto_id = str(uuid4())
    exec_id = str(uuid4())
    db.add_identity(user_id, "feishu", "ou_r3_item1")
    db.automation_executions[exec_id] = {
        "automation_execution_id": exec_id,
        "automation_id": auto_id,
        "status": "pending",
        "conversation_thread_id": None,
        "conversation_response_id": None,
        "started_at": NOW,
        "created_at": NOW,
        "delivery": None,
        "user_id": user_id,
        "workspace_id": None,
    }
    one_shot_price_automation = {
        "automation_id": auto_id,
        "user_id": user_id,
        "name": "NVDA Price Alert",
        "trigger_type": "price",
        "trigger_config": {
            "symbol": "NVDA",
            "market": "stock",
            "conditions": [{"type": "price_above", "value": 150.0}],
            "retrigger": {"mode": "one_shot"},
        },
        "instruction": "Alert me",
        "thread_strategy": "new",
        "workspace_id": None,
        "delivery_config": None,
        "metadata": None,
    }

    @asynccontextmanager
    async def _conn_ctx(existing: Any = None):
        yield existing if existing is not None else conn

    monkeypatch.setattr(fr_mod, "get_db_connection", _conn_ctx)
    monkeypatch.setattr(recycle_mod, "get_db_connection", _conn_ctx)
    monkeypatch.setattr(
        fr_mod,
        "wake_failure_notice_dispatcher",
        create_autospec(fr_mod.wake_failure_notice_dispatcher, return_value=None),
    )

    settle_calls: list[dict[str, Any]] = []
    real_enqueue = fr_mod.enqueue_failure_notice_in_tx
    fail_once = {"done": False}

    async def _flaky_enqueue(*args: Any, **kwargs: Any) -> dict[str, Any] | None:
        if not fail_once["done"]:
            fail_once["done"] = True
            raise psycopg.OperationalError("simulated transient lock timeout on enqueue")
        return await real_enqueue(*args, **kwargs)

    monkeypatch.setattr(
        fr_mod,
        "enqueue_failure_notice_in_tx",
        create_autospec(real_enqueue, side_effect=_flaky_enqueue),
    )

    async def _fake_begin(eid: str, *, started_at: Any) -> dict[str, Any]:
        rec = db.automation_executions[eid]
        rec["status"] = "running"
        rec["started_at"] = started_at
        return {
            "conversation_thread_id": None,
            "conversation_response_id": None,
            "scheduled_at": NOW,
            "wait_reason": None,
            "awaits_computer": False,
            "checked_computer_id": None,
            "llm_model": None,
            "reasoning_effort": None,
            "llm_model_system_only": False,
            "snapshot_taken": True,
        }

    async def _fake_settle_execution(
        eid: str,
        *,
        automation_id: str,
        from_statuses: Any,
        to: str,
        strike: Any = None,
        schedule: Any = None,
        in_transaction: Any = None,
        **fields: Any,
    ) -> dict[str, Any] | None:
        rec = db.automation_executions[eid]
        if rec["status"] not in from_statuses:
            return None
        snap_rec = dict(rec)
        snap_notices = dict(db.notices)
        snap_targets = dict(db.targets)
        try:
            rec["status"] = to
            rec["failure_reason"] = fields.get("failure_reason")
            rec["error_message"] = fields.get("error_message")
            settled_row = {
                **rec,
                "settled_from": snap_rec["status"],
                "previous_failure_reason": None,
                "previous_delivery_result": None,
            }
            if in_transaction is not None:
                await in_transaction(conn, settled_row)
            settle_calls.append(
                {
                    "to": to,
                    "strike": strike,
                    "schedule": schedule,
                    "failure_reason": fields.get("failure_reason"),
                    "error_message": fields.get("error_message"),
                }
            )
            return settled_row
        except BaseException:
            db.automation_executions[eid] = snap_rec
            db.notices.clear()
            db.notices.update(snap_notices)
            db.targets.clear()
            db.targets.update(snap_targets)
            raise

    monkeypatch.setattr(
        exec_db,
        "begin_execution_if_not_deleted",
        create_autospec(exec_db.begin_execution_if_not_deleted, side_effect=_fake_begin),
    )
    monkeypatch.setattr(
        exec_db,
        "touch_execution",
        create_autospec(exec_db.touch_execution, return_value=None),
    )
    monkeypatch.setattr(
        exec_db,
        "settle_execution",
        create_autospec(exec_db.settle_execution, side_effect=_fake_settle_execution),
    )
    monkeypatch.setattr(
        exec_db,
        "get_execution_for_settlement",
        create_autospec(
            exec_db.get_execution_for_settlement,
            side_effect=lambda eid: db.automation_executions.get(eid),
        ),
    )
    wh_double = create_autospec(wh_mod.WebhookClient, instance=True)
    wh_double.fire_event.return_value = None
    monkeypatch.setattr(settle_mod, "WebhookClient", lambda: wh_double)
    standing = create_autospec(account_mod.Standing, instance=True)
    standing.suspended = False
    standing.refuse_if_suspended.return_value = None
    monkeypatch.setattr(
        account_mod,
        "read_standing",
        create_autospec(account_mod.read_standing, return_value=standing),
    )
    monkeypatch.setattr(
        settle_mod,
        "read_standing",
        create_autospec(settle_mod.read_standing, return_value=standing),
    )
    monkeypatch.setattr(
        executor_mod,
        "_turn_place",
        create_autospec(
            executor_mod._turn_place,
            return_value=executor_mod._Place(workspace=None, thread_id=None),
        ),
    )
    route_double = create_autospec(TurnRoute, instance=True)
    route_double.workspace_id = None
    monkeypatch.setattr(
        executor_mod,
        "turn_route",
        create_autospec(executor_mod.turn_route, return_value=route_double),
    )
    monkeypatch.setattr(
        executor_mod,
        "park_for_computer",
        create_autospec(executor_mod.park_for_computer, return_value=False),
    )
    monkeypatch.setattr(
        executor_mod,
        "_credentials",
        create_autospec(executor_mod._credentials, return_value=(False, False)),
    )
    quota_exc = HTTPException(
        status_code=429,
        detail={"type": "credit_limit_exceeded", "message": "Monthly usage limit reached"},
    )
    monkeypatch.setattr(
        executor_mod,
        "enforce_credit_limit",
        create_autospec(executor_mod.enforce_credit_limit, side_effect=quota_exc),
    )

    # Exercise real AutomationExecutor.execute: credit gate raises 429 before run creation,
    # settle rolls back on enqueue SQL error, and automation_executor persists pending_settlement.
    executor = executor_mod.AutomationExecutor()
    with pytest.raises(psycopg.OperationalError, match="simulated transient lock timeout"):
        await executor.execute(one_shot_price_automation, exec_id)

    # Rollback left execution running, zero notices, and persisted pending_settlement parameters
    assert db.automation_executions[exec_id]["status"] == "running"
    assert len(db.notices) == 0
    saved = fr_mod.read_pending_settlement(db.automation_executions[exec_id])
    assert saved is not None
    assert saved["failure_reason"] == "usage_limit"
    assert saved["is_quota_limit"] is True
    assert saved["schedule_action"] == "close_price"

    # Recovery scan (settle_abandoned) runs with conversation_response_id=None
    recovered_outcome = await settle_mod.settle_abandoned(
        one_shot_price_automation,
        db.automation_executions[exec_id],
        quiet_for=300,
    )
    assert recovered_outcome is outcomes_mod.Outcome.LIMITED
    assert len(settle_calls) == 1
    assert settle_calls[0]["to"] == "failed"
    assert settle_calls[0]["failure_reason"] == "usage_limit"
    assert settle_calls[0]["strike"] is None
    assert settle_calls[0]["schedule"] == "close_price"
    assert settle_calls[0]["error_message"] == "Monthly usage limit reached"
    assert len(db.notices) == 1
    only_notice = next(iter(db.notices.values()))
    assert only_notice["failure_reason"] == "usage_limit"
    assert only_notice["subject_id"] == exec_id

    # Second recovery scan is a no-op -> strictly 1 receipt
    second_outcome = await settle_mod.settle_abandoned(
        one_shot_price_automation,
        db.automation_executions[exec_id],
        quiet_for=300,
    )
    assert second_outcome is None
    assert len(db.notices) == 1


@pytest.mark.asyncio
async def test_pool_limit_one_enqueue_and_claim_no_deadlock_and_claim_reads_fresh_db(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 2: With DB pool max_size=1, data-task enqueue and gateway claim never request a
    second connection, and claim reads current DB preferences bypassing stale Redis cache."""
    import asyncio
    from src.dalton import access_tiers as tiers_mod
    from src.server.database import pool as pool_mod
    from src.server.database import user as user_db
    from src.utils.cache import redis_cache as redis_mod

    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "1")
    db = _InMemoryFailureNoticeDB(now=NOW)
    single_conn = db.make_conn()

    user_id = "admin-pool1"
    open_id = "ou_pool1"
    job_key = "pm-market-state"
    run_id = str(uuid4())
    db.add_identity(user_id, "feishu", open_id)
    db.data_task_defs[job_key] = {"enabled": True, "notify_enabled": True}
    db.data_task_runs[run_id] = {"notify_status": "skipped"}
    db.user_prefs[user_id] = {
        "user_preference_id": str(uuid4()),
        "user_id": user_id,
        "risk_preference": None,
        "investment_preference": None,
        "agent_preference": None,
        "other_preference": None,
        "model_preference": {
            "dalton_notify_enabled": True,
            "dalton_notify_targets": [f"feishu:user:{open_id}"],
            "dalton_notify_overrides": {},
            "dalton_notify_routes": {},
        },
        "created_at": NOW,
        "updated_at": NOW,
    }

    # Strict max_size=1 pool simulator: fails immediately if a nested checkout is attempted!
    pool_sem = asyncio.Semaphore(1)

    @asynccontextmanager
    async def _strict_pool_one(existing: Any = None):
        if existing is not None:
            yield existing
            return
        if pool_sem.locked():
            raise AssertionError("Nested DB connection requested while pool max_size=1 is exhausted")
        async with pool_sem:
            yield single_conn

    for mod in (pool_mod, user_db, fr_mod, claims_mod, dispatch_mod):
        monkeypatch.setattr(mod, "get_db_connection", _strict_pool_one)
    monkeypatch.setattr(
        tiers_mod,
        "is_internal_or_admin",
        create_autospec(tiers_mod.is_internal_or_admin, return_value=True),
    )

    # Stale Redis cache always reports dalton_notify_enabled=True
    stale_payload = json.dumps(db.user_prefs[user_id], default=str).encode()
    redis_client = create_autospec(redis_mod.RedisCacheClient, instance=True)
    redis_client.enabled = True

    class _FakeAsyncRedis:
        async def get(self, _key: str) -> bytes:
            return stale_payload

        async def set(self, *_a: Any, **_kw: Any) -> None:
            return None

    redis_client.client = _FakeAsyncRedis()
    monkeypatch.setattr(redis_mod, "get_cache_client", lambda: redis_client)

    # 1. Enqueue while holding the single pool connection -> must NOT deadlock or open conn #2
    async with _strict_pool_one() as held_conn:
        enq = await fr_mod.enqueue_failure_notice_in_tx(
            held_conn,
            subject_kind="data_task",
            subject_id=run_id,
            source_key=job_key,
            recipient_user_id=user_id,
            failure_reason="subscription_quota_exhausted",
        )
    assert enq is not None and enq["aggregate_status"] == "retrying"
    tr_id = enq["target_receipt_ids"][0]

    claimed = await fr_mod.claim_due_failure_notice_targets(limit=5)
    tok = claimed[0]["claim_token"]

    # 2. User disables notifications in DB while stale Redis cache still says enabled=True
    db.user_prefs[user_id]["model_preference"]["dalton_notify_enabled"] = False

    # Plan & I-6 claim under pool max_size=1 must NOT deadlock AND must see DB toggle_off
    plan = await claims_mod.authorize_failure_notice_plan(
        target_receipt_id=tr_id,
        claim_token=tok,
    )
    assert plan["authorized"] is False
    assert plan["code"] == "toggle_off"

    claim_res = await claims_mod.authorize_and_claim_failure_notice(
        target_receipt_id=tr_id,
        claim_token=tok,
    )
    assert claim_res["claim_status"] == "denied"
    assert claim_res["code"] == "toggle_off"


@pytest.mark.asyncio
async def test_authorize_and_claim_rechecks_lease_after_locks_before_writing_in_flight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 4: If lease was valid when FOR UPDATE OF t began, but expired while waiting on
    subsequent locks before inserting in_flight, PG clock_timestamp() re-check denies the claim."""
    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "1")
    db = _InMemoryFailureNoticeDB(now=NOW)
    conn = db.make_conn()

    user_id = "user-r3-item4"
    open_id = "ou_r3_item4"
    db.add_identity(user_id, "feishu", open_id)
    enq = await fr_mod.enqueue_failure_notice_in_tx(
        conn,
        subject_kind="personal_automation",
        subject_id=str(uuid4()),
        source_key=str(uuid4()),
        recipient_user_id=user_id,
        failure_reason="plan_limit",
        targets=[f"feishu:user:{open_id}"],
    )
    assert enq is not None
    tr_id = enq["target_receipt_ids"][0]
    claimed = await fr_mod.claim_due_failure_notice_targets(limit=5, conn=conn)
    tok = claimed[0]["claim_token"]

    # Advance DB clock past the 60s lease WHILE locking dalton_channel_deliveries FOR UPDATE
    def _advance_clock_on_delivery_lock(sql: str, _params: Any) -> None:
        if "FROM dalton_channel_deliveries WHERE delivery_key = %s FOR UPDATE" in sql:
            db.now = NOW + timedelta(seconds=65)

    db.on_sql = _advance_clock_on_delivery_lock

    res = await claims_mod.authorize_and_claim_failure_notice(
        target_receipt_id=tr_id,
        claim_token=tok,
        conn=conn,
    )
    assert res["claim_status"] == "denied"
    assert res["code"] == claims_mod.CLAIM_EXPIRED_OR_SUPERSEDED
    assert fr_mod.failure_notice_delivery_key(tr_id) not in db.channel_deliveries


@pytest.mark.asyncio
async def test_reconcile_backs_off_still_uncertain_targets_so_newer_targets_are_not_starved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 5: 10 older still-uncertain targets get a future next_retry_at so the next
    reconcile batch immediately progresses newer already-sent and expired retryable targets."""
    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "1")
    db = _InMemoryFailureNoticeDB(now=NOW)
    conn = db.make_conn()

    user_id = "user-r3-item5"
    open_id = "ou_r3_item5"
    db.add_identity(user_id, "feishu", open_id)

    older_ids: list[str] = []
    for idx in range(10):
        db.now = NOW + timedelta(seconds=idx)
        enq = await fr_mod.enqueue_failure_notice_in_tx(
            conn,
            subject_kind="personal_automation",
            subject_id=str(uuid4()),
            source_key=str(uuid4()),
            recipient_user_id=user_id,
            failure_reason="usage_limit",
            targets=[f"feishu:user:{open_id}"],
        )
        assert enq is not None
        tr_id = enq["target_receipt_ids"][0]
        older_ids.append(tr_id)
        cl = await fr_mod.claim_due_failure_notice_targets(limit=1, conn=conn)
        await fr_mod.settle_failure_notice_target_attempt(
            target_receipt_id=tr_id,
            claim_token=cl[0]["claim_token"],
            transport_res={"status": "unknown", "uncertain": True, "error_code": "unknown"},
            conn=conn,
        )
        db.channel_deliveries[fr_mod.failure_notice_delivery_key(tr_id)] = {
            "delivery_key": fr_mod.failure_notice_delivery_key(tr_id),
            "status": "unknown",
            "sent_chunks": 0,
            "platform_message_ids": [],
            "error_code": "unknown",
            "error_message": None,
        }

    # Target 11: newer uncertain target whose channel delivery actually succeeded ('sent')
    db.now = NOW + timedelta(seconds=20)
    enq_sent = await fr_mod.enqueue_failure_notice_in_tx(
        conn,
        subject_kind="personal_automation",
        subject_id=str(uuid4()),
        source_key=str(uuid4()),
        recipient_user_id=user_id,
        failure_reason="usage_limit",
        targets=[f"feishu:user:{open_id}"],
    )
    assert enq_sent is not None
    tr_sent = enq_sent["target_receipt_ids"][0]
    cl_sent = await fr_mod.claim_due_failure_notice_targets(limit=1, conn=conn)
    await fr_mod.settle_failure_notice_target_attempt(
        target_receipt_id=tr_sent,
        claim_token=cl_sent[0]["claim_token"],
        transport_res={"status": "unknown", "uncertain": True, "error_code": "unknown"},
        conn=conn,
    )
    db.channel_deliveries[fr_mod.failure_notice_delivery_key(tr_sent)] = {
        "delivery_key": fr_mod.failure_notice_delivery_key(tr_sent),
        "status": "sent",
        "sent_chunks": 1,
        "platform_message_ids": ["msg_newer_11"],
        "error_code": None,
        "error_message": None,
    }

    # Target 12: newer expired 'sending' target with no channel delivery row -> retryable_failed
    db.now = NOW + timedelta(seconds=25)
    enq_exp = await fr_mod.enqueue_failure_notice_in_tx(
        conn,
        subject_kind="personal_automation",
        subject_id=str(uuid4()),
        source_key=str(uuid4()),
        recipient_user_id=user_id,
        failure_reason="usage_limit",
        targets=[f"feishu:user:{open_id}"],
    )
    assert enq_exp is not None
    tr_exp = enq_exp["target_receipt_ids"][0]
    await fr_mod.claim_due_failure_notice_targets(limit=1, conn=conn)

    # Round 1 at +120s with limit=10: reconciles the 10 older still-unknown targets and backs them off
    db.now = NOW + timedelta(seconds=120)
    st1 = await fr_mod.reconcile_uncertain_failure_notice_targets(limit=10, now=db.now, conn=conn)
    assert st1["still_uncertain"] == 10
    for oid in older_ids:
        assert db.targets[oid]["status"] == "uncertain"
        assert db.targets[oid]["next_retry_at"] is not None
        assert db.targets[oid]["next_retry_at"] > db.now

    # Round 2 at +130s with limit=10: older 10 are backed off, so target 11 & 12 reconcile immediately!
    db.now = NOW + timedelta(seconds=130)
    st2 = await fr_mod.reconcile_uncertain_failure_notice_targets(limit=10, now=db.now, conn=conn)
    assert st2["sent"] == 1
    assert st2["retryable_failed"] == 1
    assert st2["still_uncertain"] == 0
    assert db.targets[tr_sent]["status"] == "sent"
    assert db.targets[tr_exp]["status"] == "retryable_failed"


@pytest.mark.asyncio
async def test_process_due_failure_notices_rechecks_deadline_after_claim_and_releases_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 7: When claiming crosses the cycle deadline, do not start sending, release the lease,
    and preserve original status and attempt_count."""
    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "1")
    db = _InMemoryFailureNoticeDB(now=NOW)
    conn = db.make_conn()

    user_id = "user-r3-item7"
    open_id = "ou_r3_item7"
    db.add_identity(user_id, "feishu", open_id)
    enq = await fr_mod.enqueue_failure_notice_in_tx(
        conn,
        subject_kind="personal_automation",
        subject_id=str(uuid4()),
        source_key=str(uuid4()),
        recipient_user_id=user_id,
        failure_reason="usage_limit",
        targets=[f"feishu:user:{open_id}"],
    )
    assert enq is not None
    tr_id = enq["target_receipt_ids"][0]

    # Case A: Clock crosses deadline during claim SQL -> transaction rolls back inside claim_due
    clock = {"now": 100.0}
    monkeypatch.setattr(fr_mod.time, "monotonic", lambda: clock["now"])

    def _stall_during_claim(sql: str, _params: Any) -> None:
        if "WITH due AS (" in sql:
            clock["now"] += 10.0  # exceeds max_duration_s=5.0

    db.on_sql = _stall_during_claim
    post_spy = create_autospec(fr_mod.post_failure_notice_gateway_notify)
    stats_a = await fr_mod.process_due_failure_notices(
        limit=5, max_duration_s=5.0, post_fn=post_spy, conn=conn
    )
    assert stats_a["claimed"] == 0
    post_spy.assert_not_awaited()
    assert db.targets[tr_id]["status"] == "pending"
    assert db.targets[tr_id]["attempt_count"] == 0
    assert db.targets[tr_id]["claim_token"] is None

    # Case B: Clock crosses deadline right after claim_due returns -> release_unstarted restores row
    db.on_sql = None
    db.targets[tr_id]["status"] = "retryable_failed"
    db.targets[tr_id]["attempt_count"] = 1
    db.targets[tr_id]["next_retry_at"] = NOW

    clock["now"] = 200.0
    real_claim = fr_mod.claim_due_failure_notice_targets

    async def _claim_then_expire(**kwargs: Any) -> list[dict[str, Any]]:
        rows = await real_claim(limit=kwargs.get("limit", 1), conn=kwargs.get("conn"))
        clock["now"] += 10.0  # cross deadline AFTER claim committed
        return rows

    monkeypatch.setattr(
        fr_mod,
        "claim_due_failure_notice_targets",
        create_autospec(real_claim, side_effect=_claim_then_expire),
    )
    stats_b = await fr_mod.process_due_failure_notices(
        limit=5, max_duration_s=5.0, post_fn=post_spy, conn=conn
    )
    assert stats_b["claimed"] == 0
    post_spy.assert_not_awaited()
    assert db.targets[tr_id]["status"] == "retryable_failed"
    assert db.targets[tr_id]["attempt_count"] == 1
    assert db.targets[tr_id]["claim_token"] is None
    assert db.targets[tr_id]["claim_expires_at"] is None


@pytest.mark.asyncio
async def test_pending_settlement_persisted_before_settle_with_retry_and_switch_off_contrast(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Any,
) -> None:
    """Item 3: With switch ON, pending_settlement is persisted BEFORE settle() with finite retries;
    exhausted persist retries write atomically (mode 0600) to the local disk spool under var/dalton/,
    replay on startup/sweeper, retain the file until the execution row is confirmed terminal, and
    warn+retain if flush updates 0 rows on an unsettled row. With switch OFF, no pre-settle write
    or spool file is created."""
    import logging
    import stat

    from fastapi import HTTPException
    from src.dalton.database import automation_recycle as recycle_mod
    from src.server.database import automation_executions as exec_db
    from src.server.services import account as account_mod
    from src.server.services import automation_executor as executor_mod
    from src.server.services import automation_outcomes as outcomes_mod
    from src.server.services import automation_settlement as settle_mod
    from src.server.services import webhook_client as wh_mod
    from src.server.services.turn_runtime import TurnRoute

    caplog.set_level(logging.WARNING, logger=fr_mod.logger.name)
    monkeypatch.setenv("DALTON_BACKEND_VAR_DIR", str(tmp_path))
    spool_dir = fr_mod.get_pending_settlement_spool_dir()
    assert spool_dir == tmp_path / "pending_settlements"

    orig_wake = fr_mod.wake_failure_notice_dispatcher
    orig_begin = exec_db.begin_execution_if_not_deleted
    orig_touch = exec_db.touch_execution
    orig_settle_exec = exec_db.settle_execution
    orig_get_exec = exec_db.get_execution_for_settlement
    orig_acc_standing = account_mod.read_standing
    orig_settle_standing = settle_mod.read_standing
    orig_turn_place = executor_mod._turn_place
    orig_turn_route = executor_mod.turn_route
    orig_park = executor_mod.park_for_computer
    orig_creds = executor_mod._credentials
    orig_credit_limit = executor_mod.enforce_credit_limit

    def _setup_executor_env(
        db: _InMemoryFailureNoticeDB,
        exec_id: str,
        auto_id: str,
        user_id: str,
        *,
        db_conn_factory: Any,
        settle_impl: Any,
    ) -> dict[str, Any]:
        one_shot_auto = {
            "automation_id": auto_id,
            "user_id": user_id,
            "name": "AAPL Price Alert",
            "trigger_type": "price",
            "trigger_config": {
                "symbol": "AAPL",
                "conditions": [{"type": "price_above", "value": 200}],
                "retrigger": {"mode": "one_shot"},
            },
            "instruction": "Alert me",
            "thread_strategy": "new",
            "workspace_id": None,
            "delivery_config": None,
            "metadata": None,
        }
        monkeypatch.setattr(fr_mod, "get_db_connection", db_conn_factory)
        monkeypatch.setattr(recycle_mod, "get_db_connection", db_conn_factory)
        monkeypatch.setattr(
            fr_mod,
            "wake_failure_notice_dispatcher",
            create_autospec(orig_wake, return_value=None),
        )
        monkeypatch.setattr(
            exec_db,
            "begin_execution_if_not_deleted",
            create_autospec(
                orig_begin,
                side_effect=lambda eid, *, started_at: {
                    "conversation_thread_id": None,
                    "conversation_response_id": None,
                    "scheduled_at": NOW,
                    "wait_reason": None,
                    "awaits_computer": False,
                    "checked_computer_id": None,
                    "llm_model": None,
                    "reasoning_effort": None,
                    "llm_model_system_only": False,
                    "snapshot_taken": True,
                },
            ),
        )
        monkeypatch.setattr(
            exec_db,
            "touch_execution",
            create_autospec(orig_touch, return_value=None),
        )
        monkeypatch.setattr(
            exec_db,
            "settle_execution",
            create_autospec(orig_settle_exec, side_effect=settle_impl),
        )
        monkeypatch.setattr(
            exec_db,
            "get_execution_for_settlement",
            create_autospec(
                orig_get_exec,
                side_effect=lambda eid: db.automation_executions.get(eid),
            ),
        )
        wh_double = create_autospec(wh_mod.WebhookClient, instance=True)
        wh_double.fire_event.return_value = None
        monkeypatch.setattr(settle_mod, "WebhookClient", lambda: wh_double)
        standing = create_autospec(account_mod.Standing, instance=True)
        standing.suspended = False
        standing.refuse_if_suspended.return_value = None
        monkeypatch.setattr(
            account_mod,
            "read_standing",
            create_autospec(orig_acc_standing, return_value=standing),
        )
        monkeypatch.setattr(
            settle_mod,
            "read_standing",
            create_autospec(orig_settle_standing, return_value=standing),
        )
        monkeypatch.setattr(
            executor_mod,
            "_turn_place",
            create_autospec(
                orig_turn_place,
                return_value=executor_mod._Place(workspace=None, thread_id=None),
            ),
        )
        route_double = create_autospec(TurnRoute, instance=True)
        route_double.workspace_id = None
        monkeypatch.setattr(
            executor_mod,
            "turn_route",
            create_autospec(orig_turn_route, return_value=route_double),
        )
        monkeypatch.setattr(
            executor_mod,
            "park_for_computer",
            create_autospec(orig_park, return_value=False),
        )
        monkeypatch.setattr(
            executor_mod,
            "_credentials",
            create_autospec(orig_creds, return_value=(False, False)),
        )
        quota_exc = HTTPException(
            status_code=429,
            detail={"type": "credit_limit_exceeded", "message": "Monthly usage limit reached"},
        )
        monkeypatch.setattr(
            executor_mod,
            "enforce_credit_limit",
            create_autospec(orig_credit_limit, side_effect=quota_exc),
        )
        return one_shot_auto

    # --- Case A (Switch ON): pending_settlement persisted BEFORE settle(); survives settle + DB outage ---
    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "1")
    monkeypatch.setattr(fr_mod, "PENDING_SETTLEMENT_PERSIST_BACKOFF_SECONDS", (0.0, 0.0))
    db = _InMemoryFailureNoticeDB(now=NOW)
    conn = db.make_conn()
    user_id = "user-item3-a"
    open_id = "ou_item3_a"
    auto_id = str(uuid4())
    exec_id = str(uuid4())
    db.add_identity(user_id, "feishu", open_id)
    db.user_prefs[user_id] = {
        "model_preference": {
            "dalton_notify_enabled": True,
            "dalton_notify_targets": [f"feishu:user:{open_id}"],
        }
    }
    db.automation_executions[exec_id] = {
        "automation_execution_id": exec_id,
        "automation_id": auto_id,
        "user_id": user_id,
        "status": "running",
        "conversation_thread_id": None,
        "conversation_response_id": None,
        "delivery": None,
    }
    db_outage = {"down": False}
    events: list[str] = []

    @asynccontextmanager
    async def _conn_with_outage(existing: Any = None):
        if existing is not None:
            yield existing
            return
        if db_outage["down"]:
            raise psycopg.OperationalError("db outage during settle")
        yield conn

    def _on_sql(sql: str, _params: Any) -> None:
        if "pending_settlement" in sql and "jsonb_set" in sql:
            events.append("persist_pending_settlement")

    db.on_sql = _on_sql

    async def _settle_with_outage(
        eid: str,
        *,
        automation_id: str,
        from_statuses: Any,
        to: str,
        strike: Any = None,
        schedule: Any = None,
        in_transaction: Any = None,
        **fields: Any,
    ) -> dict[str, Any] | None:
        events.append("enter_settle")
        rec = db.automation_executions[eid]
        if rec["status"] not in from_statuses:
            return None
        if not db_outage["down"] and events.count("enter_settle") == 1:
            # DB goes down right inside the first settle -> rollback AND post-rollback DB writes would fail!
            db_outage["down"] = True
            raise psycopg.OperationalError("simulated tx failure + immediate DB outage")
        snap_rec = dict(rec)
        rec["status"] = to
        rec["failure_reason"] = fields.get("failure_reason")
        rec["error_message"] = fields.get("error_message")
        settled_row = {
            **rec,
            "settled_from": snap_rec["status"],
            "previous_failure_reason": None,
            "previous_delivery_result": None,
        }
        if in_transaction is not None:
            await in_transaction(conn, settled_row)
        return settled_row

    auto_a = _setup_executor_env(
        db, exec_id, auto_id, user_id, db_conn_factory=_conn_with_outage, settle_impl=_settle_with_outage
    )
    with pytest.raises(psycopg.OperationalError, match="simulated tx failure"):
        await executor_mod.AutomationExecutor().execute(auto_a, exec_id)

    # Persisted strictly BEFORE settle was entered, so even with immediate DB outage it survived!
    assert events[:2] == ["persist_pending_settlement", "enter_settle"]
    saved_a = fr_mod.read_pending_settlement(db.automation_executions[exec_id])
    assert saved_a is not None
    assert saved_a["failure_reason"] == "usage_limit"
    assert saved_a["schedule_action"] == "close_price"

    # DB recovers -> settle_abandoned recovers exact outcome & strips pending_settlement on commit
    db_outage["down"] = False
    recovered_a = await settle_mod.settle_abandoned(
        auto_a, db.automation_executions[exec_id], quiet_for=300
    )
    assert recovered_a is outcomes_mod.Outcome.LIMITED
    assert db.automation_executions[exec_id]["status"] == "failed"
    assert db.automation_executions[exec_id]["failure_reason"] == "usage_limit"
    assert "pending_settlement" not in (db.automation_executions[exec_id].get("delivery") or {})
    assert len(db.notices) == 1

    # --- Case B (Switch ON): transient persist failures retry finitely and succeed on 3rd try ---
    exec_b = str(uuid4())
    db.automation_executions[exec_b] = {
        "automation_execution_id": exec_b,
        "automation_id": auto_id,
        "user_id": user_id,
        "status": "running",
        "delivery": None,
    }
    flaky_attempts = {"n": 0}

    @asynccontextmanager
    async def _flaky_persist_conn(existing: Any = None):
        if existing is not None:
            yield existing
            return
        flaky_attempts["n"] += 1
        if flaky_attempts["n"] <= 2:
            raise psycopg.OperationalError("transient db blip")
        yield conn

    monkeypatch.setattr(fr_mod, "get_db_connection", _flaky_persist_conn)
    rec_b = fr_mod.build_pending_settlement_record(
        outcome="limited",
        failure_reason="usage_limit",
        is_quota_limit=True,
        schedule_policy="close_alert",
        schedule_action="close_price",
        error="Monthly usage limit reached",
    )
    ok_b = await fr_mod.persist_pending_settlement(
        exec_b, rec_b, max_attempts=3, backoff_seconds=(0.0, 0.0)
    )
    assert ok_b is True
    assert flaky_attempts["n"] == 3
    assert fr_mod.read_pending_settlement(db.automation_executions[exec_b]) is not None

    # --- Case C (Switch ON): all persist attempts exhausted -> ERROR log + 0600 atomic disk spool ---
    caplog.clear()
    exec_c = str(uuid4())
    db.automation_executions[exec_c] = {
        "automation_execution_id": exec_c,
        "automation_id": auto_id,
        "user_id": user_id,
        "status": "running",
        "delivery": None,
    }
    always_fail_calls = {"n": 0}

    @asynccontextmanager
    async def _always_down_conn(existing: Any = None):
        if existing is not None:
            yield existing
            return
        always_fail_calls["n"] += 1
        raise psycopg.OperationalError("db completely unreachable")
        yield  # pragma: no cover

    monkeypatch.setattr(fr_mod, "get_db_connection", _always_down_conn)
    ok_c = await fr_mod.persist_pending_settlement(
        exec_c, rec_b, max_attempts=3, backoff_seconds=(0.0, 0.0)
    )
    assert ok_c is False
    assert always_fail_calls["n"] == 3
    assert any(
        r.levelno == logging.ERROR and "Exhausted 3 attempt(s)" in r.message
        for r in caplog.records
    )
    spool_file_c = spool_dir / f"{exec_c}.json"
    assert spool_file_c.is_file()
    assert stat.S_IMODE(spool_file_c.stat().st_mode) == 0o600
    assert fr_mod.has_spooled_pending_settlements() is True
    # Any process on the same host (including after restart) reads the spooled record
    assert fr_mod.read_pending_settlement(db.automation_executions[exec_c]) is not None

    # Once DB recovers, flush writes pending_settlement durably into PostgreSQL AND keeps the
    # spool file on disk until the execution row is confirmed in a terminal state.
    @asynccontextmanager
    async def _recovered_conn(existing: Any = None):
        yield existing if existing is not None else conn

    monkeypatch.setattr(fr_mod, "get_db_connection", _recovered_conn)
    flushed = await fr_mod.flush_unpersisted_pending_settlements()
    assert flushed == 1
    assert "pending_settlement" in (db.automation_executions[exec_c].get("delivery") or {})
    assert spool_file_c.is_file()  # Still running -> kept until terminal!

    # Once another process settles exec_c to terminal status, next flush verifies terminal status
    # and removes the spool file.
    db.automation_executions[exec_c]["status"] = "failed"
    flushed_after_terminal = await fr_mod.flush_unpersisted_pending_settlements()
    assert flushed_after_terminal == 0
    assert not spool_file_c.exists()

    # --- Case C2: flush UPDATE affects 0 rows while row is STILL unsettled -> retain file + WARNING ---
    caplog.clear()
    exec_c2 = str(uuid4())
    db.automation_executions[exec_c2] = {
        "automation_execution_id": exec_c2,
        "automation_id": auto_id,
        "user_id": user_id,
        "status": "running",
        "delivery": None,
    }
    monkeypatch.setattr(fr_mod, "get_db_connection", _always_down_conn)
    assert await fr_mod.persist_pending_settlement(
        exec_c2, rec_b, max_attempts=1, backoff_seconds=(0.0,)
    ) is False
    spool_file_c2 = spool_dir / f"{exec_c2}.json"
    assert spool_file_c2.is_file()

    # Simulate UPDATE returning rowcount=0 while SELECT status reports 'running'
    class _ZeroRowUpdateCursor:
        rowcount = 0

        def __init__(self) -> None:
            self._rows: list[dict[str, Any]] = []

        async def __aenter__(self) -> "_ZeroRowUpdateCursor":
            return self

        async def __aexit__(self, *_a: Any) -> bool:
            return False

        async def execute(self, sql: str, params: Any = None) -> None:
            s = " ".join(str(sql).split())
            self._rows = []
            self.rowcount = 0
            if "SELECT status FROM automation_executions" in s:
                self._rows = [{"status": "running"}]

        async def fetchone(self) -> dict[str, Any] | None:
            return self._rows[0] if self._rows else None

    class _ZeroRowUpdateConn:
        def cursor(self, **_kw: Any) -> _ZeroRowUpdateCursor:
            return _ZeroRowUpdateCursor()

    @asynccontextmanager
    async def _zero_row_conn(existing: Any = None):
        yield existing if existing is not None else _ZeroRowUpdateConn()

    monkeypatch.setattr(fr_mod, "get_db_connection", _zero_row_conn)
    assert await fr_mod.flush_unpersisted_pending_settlements() == 0
    assert spool_file_c2.is_file()  # MUST be retained!
    assert any(
        r.levelno == logging.WARNING and "still unsettled" in r.message
        for r in caplog.records
    )
    fr_mod.clear_unpersisted_pending_settlement(exec_c2)
    assert not spool_file_c2.exists()

    # --- Case D (Switch OFF): no pre-settle persist on normal settle; no spool file on error ---
    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "0")
    exec_d = str(uuid4())
    db.automation_executions[exec_d] = {
        "automation_execution_id": exec_d,
        "automation_id": auto_id,
        "user_id": user_id,
        "status": "running",
        "conversation_thread_id": None,
        "conversation_response_id": None,
        "delivery": None,
    }
    monkeypatch.setattr(fr_mod, "get_db_connection", _always_down_conn)
    assert await fr_mod.persist_pending_settlement(
        exec_d, rec_b, max_attempts=1, backoff_seconds=(0.0,)
    ) is False
    assert not (spool_dir / f"{exec_d}.json").exists()
    off_events: list[str] = []
    db.on_sql = lambda sql, _p: (
        off_events.append("persist_pending_settlement")
        if ("pending_settlement" in sql and "jsonb_set" in sql)
        else None
    )

    async def _settle_off_ok(
        eid: str,
        *,
        automation_id: str,
        from_statuses: Any,
        to: str,
        in_transaction: Any = None,
        **fields: Any,
    ) -> dict[str, Any] | None:
        off_events.append("enter_settle")
        rec = db.automation_executions[eid]
        rec["status"] = to
        return {
            **rec,
            "settled_from": "running",
            "previous_failure_reason": None,
            "previous_delivery_result": None,
        }

    auto_d = _setup_executor_env(
        db, exec_d, auto_id, user_id, db_conn_factory=_recovered_conn, settle_impl=_settle_off_ok
    )
    await executor_mod.AutomationExecutor().execute(auto_d, exec_d)
    assert off_events == ["enter_settle"]
    assert db.automation_executions[exec_d]["delivery"] is None


@pytest.mark.asyncio
async def test_recovery_settlement_deduplicates_subscription_fallback_notice_in_excerpt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item 5: Recovery settlement via pending_settlement must not duplicate a subscription
    fallback notice that the executor already prepended to excerpt before rollback."""
    from src.dalton.database import automation_recycle as recycle_mod
    from src.dalton.services import automation_subscription_fallback as auto_fb_mod
    from src.server.database import automation_executions as exec_db
    from src.server.services import account as account_mod
    from src.server.services import automation_outcomes as outcomes_mod
    from src.server.services import automation_settlement as settle_mod
    from src.server.services import webhook_client as wh_mod

    notice = (
        "gemini-4-hydrogen-high-oauth 的登录已失效，本次改用 gpt-6.2-sol-oauth；"
        "请到设置里重新连接"
    )
    # Direct idempotency checks (single-line, with body, multi-line full-prefix-only, and delivery text)
    assert auto_fb_mod.prepend_fallback_notice_to_excerpt(notice, notice) == notice
    with_body = f"{notice}\nSummary body line"
    assert auto_fb_mod.prepend_fallback_notice_to_excerpt(notice, with_body) == with_body
    assert auto_fb_mod.prepend_fallback_notice_to_text(notice, notice) == notice
    assert auto_fb_mod.prepend_fallback_notice_to_text(notice, f"{notice}\n\nBody") == f"{notice}\n\nBody"
    # Multi-line notice: full-prefix match deduplicates, partial line overlap does NOT drop/reorder lines
    multiline_notice = "Line A fallback notice\nLine B fallback notice"
    assert auto_fb_mod.prepend_fallback_notice_to_excerpt(multiline_notice, multiline_notice) == multiline_notice
    assert (
        auto_fb_mod.prepend_fallback_notice_to_excerpt(multiline_notice, f"{multiline_notice}\nBody")
        == f"{multiline_notice}\nBody"
    )
    partial_overlap = "Line B fallback notice\nUser body"
    assert (
        auto_fb_mod.prepend_fallback_notice_to_excerpt(multiline_notice, partial_overlap)
        == f"{multiline_notice}\n{partial_overlap}"
    )
    assert (
        auto_fb_mod.prepend_fallback_notice_to_text(multiline_notice, partial_overlap)
        == f"{multiline_notice}\n\n{partial_overlap}"
    )
    # Non-matching excerpt still prepends normally (switch OFF/normal contrast)
    assert auto_fb_mod.prepend_fallback_notice_to_excerpt(notice, "Plain body") == f"{notice}\nPlain body"

    # End-to-end recovery via settle_abandoned with pending_settlement carrying the notice
    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "1")
    exec_id = str(uuid4())
    auto_id = str(uuid4())
    user_id = "user-item5"
    automation = {
        "automation_id": auto_id,
        "user_id": user_id,
        "name": "Daily Watch",
        "trigger_type": "cron",
        "instruction": "Check market",
        "thread_strategy": "new",
        "workspace_id": None,
        "delivery_config": None,
        "metadata": None,
    }
    pending_rec = fr_mod.build_pending_settlement_record(
        outcome="limited",
        failure_reason="usage_limit",
        is_quota_limit=True,
        schedule_policy="rearm",
        schedule_action=None,
        error="Monthly usage limit reached",
        excerpt=notice,
    )
    exec_row = {
        "automation_execution_id": exec_id,
        "automation_id": auto_id,
        "user_id": user_id,
        "status": "running",
        "conversation_thread_id": None,
        "conversation_response_id": None,
        "delivery": {
            "subscription_fallback": True,
            "pending_settlement": pending_rec,
        },
    }

    monkeypatch.setattr(
        auto_fb_mod,
        "get_execution_fallback_notice",
        create_autospec(auto_fb_mod.get_execution_fallback_notice, return_value=notice),
    )
    standing = create_autospec(account_mod.Standing, instance=True)
    standing.suspended = False
    monkeypatch.setattr(
        settle_mod,
        "read_standing",
        create_autospec(settle_mod.read_standing, return_value=standing),
    )
    wh_double = create_autospec(wh_mod.WebhookClient, instance=True)
    wh_double.fire_event.return_value = None
    monkeypatch.setattr(settle_mod, "WebhookClient", lambda: wh_double)
    monkeypatch.setattr(
        recycle_mod,
        "automation_is_soft_deleted",
        create_autospec(recycle_mod.automation_is_soft_deleted, return_value=False),
    )

    captured_excerpts: list[str | None] = []

    async def _capture_settle(
        eid: str,
        *,
        automation_id: str,
        from_statuses: Any,
        to: str,
        in_transaction: Any = None,
        **fields: Any,
    ) -> dict[str, Any]:
        captured_excerpts.append(fields.get("result_excerpt"))
        return {
            **exec_row,
            "status": to,
            "result_excerpt": fields.get("result_excerpt"),
            "settled_from": "running",
            "previous_failure_reason": None,
            "previous_delivery_result": None,
        }

    monkeypatch.setattr(
        exec_db,
        "settle_execution",
        create_autospec(exec_db.settle_execution, side_effect=_capture_settle),
    )
    recovered = await settle_mod.settle_abandoned(automation, exec_row, quiet_for=300)
    assert recovered is outcomes_mod.Outcome.LIMITED
    assert captured_excerpts == [notice]
    assert captured_excerpts[0].count(notice) == 1


@pytest.mark.asyncio
async def test_in_lock_pending_settlement_overrides_abandoned_and_timeout_settlement(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    """R2 Item 3: Abandoned sweep (interrupted / timeout / waiting) re-reads pending_settlement
    inside the FOR UPDATE execution row lock; even if pending_settlement landed after the pre-lock
    SELECT, settlement applies the quota failure reason, one-shot schedule_action, and failure notice
    and strips pending_settlement in the same transaction. With switch OFF, no in-lock override runs."""
    from src.dalton.database import automation_recycle as recycle_mod
    from src.server.database import automation_executions as exec_db
    from src.server.services import account as account_mod
    from src.server.services import automation_outcomes as outcomes_mod
    from src.server.services import automation_settlement as settle_mod
    from src.server.services import webhook_client as wh_mod

    monkeypatch.setenv("DALTON_BACKEND_VAR_DIR", str(tmp_path))
    db = _InMemoryFailureNoticeDB(now=NOW)
    conn = db.make_conn()
    user_id = "user-inlock-3"
    open_id = "ou_inlock_3"
    auto_id = str(uuid4())
    db.add_identity(user_id, "feishu", open_id)
    db.user_prefs[user_id] = {
        "model_preference": {
            "dalton_notify_enabled": True,
            "dalton_notify_targets": [f"feishu:user:{open_id}"],
        }
    }

    @asynccontextmanager
    async def _db_conn(existing: Any = None):
        yield existing if existing is not None else conn

    monkeypatch.setattr(fr_mod, "get_db_connection", _db_conn)
    monkeypatch.setattr(recycle_mod, "get_db_connection", _db_conn)
    monkeypatch.setattr(
        fr_mod,
        "wake_failure_notice_dispatcher",
        create_autospec(fr_mod.wake_failure_notice_dispatcher, return_value=None),
    )
    standing = create_autospec(account_mod.Standing, instance=True)
    standing.suspended = False
    monkeypatch.setattr(
        settle_mod,
        "read_standing",
        create_autospec(settle_mod.read_standing, return_value=standing),
    )
    wh_double = create_autospec(wh_mod.WebhookClient, instance=True)
    wh_double.fire_event.return_value = None
    monkeypatch.setattr(settle_mod, "WebhookClient", lambda: wh_double)
    monkeypatch.setattr(
        settle_mod,
        "is_execution_timed_out",
        create_autospec(settle_mod.is_execution_timed_out, return_value=True),
    )

    one_shot_auto = {
        "automation_id": auto_id,
        "user_id": user_id,
        "name": "OneShot Quota Task",
        "trigger_type": "price",
        "trigger_config": {"retrigger": {"mode": "one_shot"}},
        "instruction": "Check AAPL",
        "thread_strategy": "new",
        "workspace_id": None,
        "delivery_config": None,
        "metadata": None,
    }

    pending_rec = fr_mod.build_pending_settlement_record(
        outcome="limited",
        failure_reason="usage_limit",
        is_quota_limit=True,
        schedule_policy="close_alert",
        schedule_action="close_price",
        error="Monthly quota reached",
    )

    recorded_calls: list[dict[str, Any]] = []

    async def _in_lock_settle_exec(
        eid: str,
        *,
        automation_id: str,
        from_statuses: Any,
        to: str,
        strike: Any = None,
        schedule: Any = None,
        resolve_pending_in_lock: Any = None,
        in_transaction: Any = None,
        **fields: Any,
    ) -> dict[str, Any] | None:
        prior = dict(db.automation_executions[eid])
        eff_to = to
        eff_strike = strike
        eff_schedule = schedule
        eff_fields = dict(fields)
        if resolve_pending_in_lock is not None and prior.get("conversation_response_id") is None:
            override = await resolve_pending_in_lock(prior)
            if isinstance(override, dict):
                eff_to = override.get("to", eff_to)
                eff_strike = override.get("strike", eff_strike)
                eff_schedule = override.get("schedule", eff_schedule)
                if isinstance(override.get("fields"), dict):
                    eff_fields.update(override["fields"])
        recorded_calls.append(
            {
                "eid": eid,
                "to": eff_to,
                "strike": eff_strike,
                "schedule": eff_schedule,
                "failure_reason": eff_fields.get("failure_reason"),
                "error_message": eff_fields.get("error_message"),
                "had_in_lock_hook": resolve_pending_in_lock is not None,
            }
        )
        db.automation_executions[eid]["status"] = eff_to
        db.automation_executions[eid]["failure_reason"] = eff_fields.get("failure_reason")
        settled = {
            **db.automation_executions[eid],
            "settled_from": prior["status"],
            "delivery": prior.get("delivery"),
            "previous_failure_reason": None,
            "previous_delivery_result": None,
        }
        if in_transaction is not None:
            await in_transaction(conn, settled)
        return settled

    monkeypatch.setattr(
        exec_db,
        "settle_execution",
        create_autospec(exec_db.settle_execution, side_effect=_in_lock_settle_exec),
    )

    # Case A (Switch ON, timed-out abandoned sweep): stale pre-lock row has NO pending_settlement,
    # but locked DB row HAS pending_settlement -> settles as LIMITED with close_price and clears it.
    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "1")
    exec_timeout = str(uuid4())
    stale_row_before_flush = {
        "automation_execution_id": exec_timeout,
        "automation_id": auto_id,
        "user_id": user_id,
        "status": "running",
        "conversation_thread_id": None,
        "conversation_response_id": None,
        "delivery": None,
    }
    # Concurrent flush landed in DB before FOR UPDATE acquired the lock
    db.automation_executions[exec_timeout] = {
        **stale_row_before_flush,
        "delivery": {"pending_settlement": pending_rec},
    }
    res_timeout = await settle_mod.settle_abandoned(
        one_shot_auto, stale_row_before_flush, quiet_for=300
    )
    assert res_timeout is outcomes_mod.Outcome.LIMITED
    assert recorded_calls[-1]["to"] == "failed"
    assert recorded_calls[-1]["failure_reason"] == "usage_limit"
    assert recorded_calls[-1]["schedule"] == "close_price"
    assert recorded_calls[-1]["had_in_lock_hook"] is True
    assert "pending_settlement" not in (db.automation_executions[exec_timeout].get("delivery") or {})
    assert len(db.notices) == 1

    # Case B (Switch OFF, timed-out abandoned sweep): no in-lock hook, settles as TIMEOUT unchanged.
    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "0")
    exec_off = str(uuid4())
    stale_off = {
        "automation_execution_id": exec_off,
        "automation_id": auto_id,
        "user_id": user_id,
        "status": "running",
        "conversation_thread_id": None,
        "conversation_response_id": None,
        "delivery": None,
    }
    db.automation_executions[exec_off] = {
        **stale_off,
        "delivery": {"pending_settlement": pending_rec},
    }
    res_off = await settle_mod.settle_abandoned(one_shot_auto, stale_off, quiet_for=300)
    assert res_off is outcomes_mod.Outcome.TIMEOUT
    assert recorded_calls[-1]["to"] == "timeout"
    assert recorded_calls[-1]["had_in_lock_hook"] is False


@pytest.mark.asyncio
async def test_finish_and_list_finishing_automation_runs_enforce_gateway_epoch_and_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 Items 4 & 5 (backend): list_finishing_automation_runs respects switch OFF (0 DB queries)
    and switch ON (returns finishing runs); both list_finishing_automation_runs and finish_automation_run
    enforce X-Gateway-Epoch inside the DB transaction and reject stale epochs with 409."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from src.dalton.app import channels_router as cr_mod
    from src.dalton.database import channel_gateway as cg_mod
    from src.dalton.database import weixin_multi_account as wx_db

    exec_id = str(uuid4())
    lease_state: dict[str, Any] = {
        "epoch": 5,
        "expires_at": NOW + timedelta(seconds=30),
        "db_now": NOW,
        "advance_on_row_lock": timedelta(0),
        "epoch_after_row_lock": None,
    }
    rows_state: dict[str, dict[str, Any]] = {
        exec_id: {
            "execution_id": exec_id,
            "user_id": "user-ep-1",
            "workspace_id": None,
            "thread_id": None,
            "run_id": None,
            "automation_name": "Epoch Brief",
            "status": "finishing",
            "finish_status": "failed",
            "final_text": None,
            "targets": [],
        }
    }
    db_queries: list[str] = []
    tx_rollbacks = 0

    class _FakeEpochCursor:
        def __init__(self) -> None:
            self._rows: list[dict[str, Any]] = []

        async def __aenter__(self) -> "_FakeEpochCursor":
            return self

        async def __aexit__(self, *_a: Any) -> bool:
            return False

        async def execute(self, sql: str, params: Any = None) -> None:
            s = " ".join(str(sql).split())
            db_queries.append(s)
            self._rows = []
            if "FROM dalton_channel_gateway_lease" in s:
                self._rows = [
                    {
                        "epoch": lease_state["epoch"],
                        "expires_at": lease_state["expires_at"],
                        "db_now": lease_state["db_now"],
                    }
                ]
            elif "FROM dalton_channel_automation_runs WHERE status = 'finishing'" in s:
                self._rows = [
                    dict(r) for r in rows_state.values() if r.get("status") == "finishing"
                ]
            elif "FROM dalton_channel_automation_runs WHERE execution_id = %s FOR UPDATE" in s:
                eid = str(params[0])
                if eid in rows_state:
                    self._rows = [dict(rows_state[eid])]
                if lease_state["advance_on_row_lock"]:
                    lease_state["db_now"] = lease_state["db_now"] + lease_state["advance_on_row_lock"]
                if lease_state["epoch_after_row_lock"] is not None:
                    lease_state["epoch"] = lease_state["epoch_after_row_lock"]
            elif "UPDATE dalton_channel_automation_runs SET status = 'finished'" in s:
                eid = str(params[-1])
                rows_state[eid]["status"] = "finished"
                self._rows = [dict(rows_state[eid])]
            elif "FROM dalton_channel_deliveries" in s:
                self._rows = []
            elif "FROM conversation_threads" in s:
                self._rows = []

        async def fetchone(self) -> dict[str, Any] | None:
            return self._rows[0] if self._rows else None

        async def fetchall(self) -> list[dict[str, Any]]:
            return list(self._rows)

    class _FakeEpochConn:
        @asynccontextmanager
        async def transaction(self):
            nonlocal tx_rollbacks
            snapshot = {k: dict(v) for k, v in rows_state.items()}
            try:
                yield
            except Exception:
                tx_rollbacks += 1
                rows_state.clear()
                rows_state.update(snapshot)
                raise

        def cursor(self, **_kw: Any) -> _FakeEpochCursor:
            return _FakeEpochCursor()

    @asynccontextmanager
    async def _fake_get_db(existing: Any = None):
        yield existing if existing is not None else _FakeEpochConn()

    monkeypatch.setattr(cg_mod, "get_db_connection", _fake_get_db)

    # 1. Switch OFF: list_finishing_automation_runs returns empty with zero DB queries
    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "0")
    off_res = await cg_mod.list_finishing_automation_runs(gateway_epoch=5)
    assert off_res["failure_notice_enabled"] is False
    assert off_res["automation_runs"] == []
    assert db_queries == []

    # 2. Switch ON: valid epoch lists finishing run; stale epoch rejected with 409
    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "1")
    on_res = await cg_mod.list_finishing_automation_runs(gateway_epoch=5)
    assert on_res["failure_notice_enabled"] is True
    assert len(on_res["automation_runs"]) == 1
    assert on_res["automation_runs"][0]["execution_id"] == exec_id

    with pytest.raises(wx_db.StaleGatewayEpochError):
        await cg_mod.list_finishing_automation_runs(gateway_epoch=4)

    # 3. finish_automation_run rejects stale epoch BEFORE updating DB row
    with pytest.raises(wx_db.StaleGatewayEpochError):
        await cg_mod.finish_automation_run(
            execution_id=exec_id,
            status="failed",
            mark_finished=True,
            gateway_epoch=4,
        )
    assert rows_state[exec_id]["status"] == "finishing"

    # 4. R3 Decision #3: Lease valid at Level 0b FOR SHARE check, but expires while waiting on
    #    execution FOR UPDATE row lock -> post-lock recheck rejects, rolls back, and returns 409.
    svc_tok = "t" * 40
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", svc_tok)
    app = FastAPI()
    app.include_router(cr_mod.channels_router)
    client = TestClient(app)

    db_queries.clear()
    rollbacks_before = tx_rollbacks
    lease_state["db_now"] = NOW
    lease_state["expires_at"] = NOW + timedelta(seconds=10)
    lease_state["advance_on_row_lock"] = timedelta(seconds=15)
    expired_after_lock_http = client.post(
        f"/channels/internal/automation-runs/{exec_id}/finish",
        json={"status": "failed", "mark_finished": True},
        headers={"X-Service-Token": svc_tok, "X-Gateway-Epoch": "5"},
    )
    assert expired_after_lock_http.status_code == 409
    assert expired_after_lock_http.json().get("code") == "stale_gateway_epoch"
    assert rows_state[exec_id]["status"] == "finishing"
    assert tx_rollbacks == rollbacks_before + 1
    # Verify lock order: initial FOR SHARE precedes FOR UPDATE, post-lock recheck has no FOR SHARE,
    # and UPDATE SET status = 'finished' was never executed.
    lease_idxs = [i for i, q in enumerate(db_queries) if "FROM dalton_channel_gateway_lease" in q]
    row_lock_idx = next(
        i for i, q in enumerate(db_queries)
        if "FROM dalton_channel_automation_runs WHERE execution_id = %s FOR UPDATE" in q
    )
    assert len(lease_idxs) == 2
    assert lease_idxs[0] < row_lock_idx < lease_idxs[1]
    assert "FOR SHARE" in db_queries[lease_idxs[0]]
    assert "FOR SHARE" not in db_queries[lease_idxs[1]]
    assert not any("UPDATE dalton_channel_automation_runs SET status = 'finished'" in q for q in db_queries)

    # Also verify epoch mismatch detected after row lock rolls back with 409
    lease_state["db_now"] = NOW
    lease_state["expires_at"] = NOW + timedelta(seconds=30)
    lease_state["advance_on_row_lock"] = timedelta(0)
    lease_state["epoch_after_row_lock"] = 6
    epoch_changed_http = client.post(
        f"/channels/internal/automation-runs/{exec_id}/finish",
        json={"status": "failed", "mark_finished": True},
        headers={"X-Service-Token": svc_tok, "X-Gateway-Epoch": "5"},
    )
    assert epoch_changed_http.status_code == 409
    assert epoch_changed_http.json().get("code") == "stale_gateway_epoch"
    assert rows_state[exec_id]["status"] == "finishing"

    # Reset lease to valid epoch 5 for remaining assertions
    lease_state["epoch"] = 5
    lease_state["epoch_after_row_lock"] = None
    lease_state["db_now"] = NOW
    lease_state["expires_at"] = NOW + timedelta(seconds=30)

    # 5. Route-level HTTP 409 stale_gateway_epoch check & valid epoch commit
    stale_http = client.post(
        f"/channels/internal/automation-runs/{exec_id}/finish",
        json={"status": "failed", "mark_finished": True},
        headers={"X-Service-Token": svc_tok, "X-Gateway-Epoch": "4"},
    )
    assert stale_http.status_code == 409
    assert stale_http.json().get("code") == "stale_gateway_epoch"
    assert rows_state[exec_id]["status"] == "finishing"

    ok_list_http = client.get(
        "/channels/internal/automation-runs/finishing",
        headers={"X-Service-Token": svc_tok, "X-Gateway-Epoch": "5"},
    )
    assert ok_list_http.status_code == 200
    assert len(ok_list_http.json()["automation_runs"]) == 1

    db_queries.clear()
    ok_finish_http = client.post(
        f"/channels/internal/automation-runs/{exec_id}/finish",
        json={"status": "failed", "mark_finished": True},
        headers={"X-Service-Token": svc_tok, "X-Gateway-Epoch": "5"},
    )
    assert ok_finish_http.status_code == 200
    assert ok_finish_http.json()["status"] == "finished"
    assert rows_state[exec_id]["status"] == "finished"
    lease_idxs_ok = [i for i, q in enumerate(db_queries) if "FROM dalton_channel_gateway_lease" in q]
    update_idx_ok = next(
        i for i, q in enumerate(db_queries)
        if "UPDATE dalton_channel_automation_runs SET status = 'finished'" in q
    )
    assert len(lease_idxs_ok) == 2 and lease_idxs_ok[1] < update_idx_ok


@pytest.mark.asyncio
async def test_persist_pending_settlement_spools_before_retry_and_dual_worker_recovery_orders(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    """R3 Decision #1: On first DB failure, persist_pending_settlement atomically spools
    (0600) to disk BEFORE retrying DB writes, and deletes the spool file once DB write
    succeeds. Covers both dual-worker recovery orders:
    - Order A: Sweeper regains DB during original worker's retry backoff -> reads spool
      inside FOR UPDATE row lock and settles as LIMITED; original worker's retry sees
      terminal status and does not overwrite or leave stale spool files.
    - Order B: Original worker's retry succeeds before sweeper runs -> writes DB and
      deletes spool file; sweeper reads pending_settlement from DB under FOR UPDATE."""
    import asyncio
    import stat

    from src.dalton.database import automation_recycle as recycle_mod
    from src.server.database import automation_executions as exec_db
    from src.server.services import account as account_mod
    from src.server.services import automation_outcomes as outcomes_mod
    from src.server.services import automation_settlement as settle_mod
    from src.server.services import webhook_client as wh_mod

    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "1")
    monkeypatch.setenv("DALTON_BACKEND_VAR_DIR", str(tmp_path))
    spool_dir = fr_mod.get_pending_settlement_spool_dir()

    db = _InMemoryFailureNoticeDB(now=NOW)
    conn = db.make_conn()
    user_id = "user-dual-worker"
    open_id = "ou_dual_worker"
    auto_id = str(uuid4())
    db.add_identity(user_id, "feishu", open_id)
    db.user_prefs[user_id] = {
        "model_preference": {
            "dalton_notify_enabled": True,
            "dalton_notify_targets": [f"feishu:user:{open_id}"],
        }
    }
    one_shot_auto = {
        "automation_id": auto_id,
        "user_id": user_id,
        "name": "Dual Worker Quota Task",
        "trigger_type": "price",
        "trigger_config": {"retrigger": {"mode": "one_shot"}},
        "instruction": "Check NVDA",
        "thread_strategy": "new",
        "workspace_id": None,
        "delivery_config": None,
        "metadata": None,
    }
    pending_rec = fr_mod.build_pending_settlement_record(
        outcome="limited",
        failure_reason="usage_limit",
        is_quota_limit=True,
        schedule_policy="close_alert",
        schedule_action="close_price",
        error="Monthly quota reached",
    )

    standing = create_autospec(account_mod.Standing, instance=True)
    standing.suspended = False
    monkeypatch.setattr(
        settle_mod,
        "read_standing",
        create_autospec(settle_mod.read_standing, return_value=standing),
    )
    wh_double = create_autospec(wh_mod.WebhookClient, instance=True)
    wh_double.fire_event.return_value = None
    monkeypatch.setattr(settle_mod, "WebhookClient", lambda: wh_double)
    monkeypatch.setattr(
        fr_mod,
        "wake_failure_notice_dispatcher",
        create_autospec(fr_mod.wake_failure_notice_dispatcher, return_value=None),
    )

    settled_log: list[dict[str, Any]] = []

    async def _in_lock_settle_exec(
        eid: str,
        *,
        automation_id: str,
        from_statuses: Any,
        to: str,
        strike: Any = None,
        schedule: Any = None,
        resolve_pending_in_lock: Any = None,
        in_transaction: Any = None,
        **fields: Any,
    ) -> dict[str, Any] | None:
        prior = dict(db.automation_executions[eid])
        if prior["status"] not in from_statuses:
            return None
        eff_to = to
        eff_strike = strike
        eff_schedule = schedule
        eff_fields = dict(fields)
        if resolve_pending_in_lock is not None and prior.get("conversation_response_id") is None:
            override = await resolve_pending_in_lock(prior)
            if isinstance(override, dict):
                eff_to = override.get("to", eff_to)
                eff_strike = override.get("strike", eff_strike)
                eff_schedule = override.get("schedule", eff_schedule)
                if isinstance(override.get("fields"), dict):
                    eff_fields.update(override["fields"])
        settled_log.append(
            {
                "eid": eid,
                "to": eff_to,
                "schedule": eff_schedule,
                "failure_reason": eff_fields.get("failure_reason"),
                "error_message": eff_fields.get("error_message"),
            }
        )
        db.automation_executions[eid]["status"] = eff_to
        db.automation_executions[eid]["failure_reason"] = eff_fields.get("failure_reason")
        row = {
            "automation_execution_id": eid,
            "automation_id": automation_id,
            "status": eff_to,
            "settled_from": prior["status"],
            "delivery": prior.get("delivery"),
            "conversation_thread_id": None,
            "conversation_response_id": None,
            "previous_failure_reason": None,
            "previous_delivery_result": None,
        }
        if in_transaction is not None:
            await in_transaction(conn, row)
        return row

    monkeypatch.setattr(
        exec_db,
        "settle_execution",
        create_autospec(exec_db.settle_execution, side_effect=_in_lock_settle_exec),
    )

    # --- Order A: Sweeper regains DB during Worker A's retry backoff ---
    exec_a = str(uuid4())
    db.automation_executions[exec_a] = {
        "automation_execution_id": exec_a,
        "automation_id": auto_id,
        "user_id": user_id,
        "status": "running",
        "conversation_thread_id": None,
        "conversation_response_id": None,
        "delivery": None,
    }
    worker_a_failed_first = asyncio.Event()
    allow_worker_a_retry = asyncio.Event()
    worker_a_attempts = 0

    @asynccontextmanager
    async def _db_conn_order_a(existing: Any = None):
        nonlocal worker_a_attempts
        if existing is not None:
            yield existing
            return
        if not allow_worker_a_retry.is_set() and worker_a_attempts == 0:
            worker_a_attempts += 1
            raise psycopg.OperationalError("worker A initial DB outage")
        yield conn

    monkeypatch.setattr(fr_mod, "get_db_connection", _db_conn_order_a)
    monkeypatch.setattr(recycle_mod, "get_db_connection", _db_conn_order_a)

    orig_sleep = asyncio.sleep

    async def _controlled_sleep(delay: float) -> None:
        worker_a_failed_first.set()
        await allow_worker_a_retry.wait()
        await orig_sleep(0)

    monkeypatch.setattr(fr_mod.asyncio, "sleep", _controlled_sleep)

    worker_a_task = asyncio.create_task(
        fr_mod.persist_pending_settlement(
            exec_a,
            pending_rec,
            max_attempts=3,
            backoff_seconds=(0.1, 0.2),
        )
    )
    await worker_a_failed_first.wait()

    # Spool file MUST already exist with 0600 permissions BEFORE Worker A retries DB!
    spool_a = spool_dir / f"{exec_a}.json"
    assert spool_a.exists()
    assert stat.S_IMODE(spool_a.stat().st_mode) == 0o600
    assert db.automation_executions[exec_a]["delivery"] is None

    # Worker B (sweeper) regains DB first and settles timeout -> reads spool inside FOR UPDATE!
    sweeper_outcomes: list[outcomes_mod.Outcome] = []
    sweeper_ok = await settle_mod._settle_timeout_for_run(
        one_shot_auto,
        exec_a,
        None,
        thread_id=None,
        workspace_id=None,
        exec_row=db.automation_executions[exec_a],
        settled_outcome_out=sweeper_outcomes,
    )
    assert sweeper_ok is True
    assert sweeper_outcomes == [outcomes_mod.Outcome.LIMITED]
    assert settled_log[-1]["failure_reason"] == "usage_limit"
    assert settled_log[-1]["schedule"] == "close_price"
    assert not spool_a.exists()
    assert any(n.get("subject_id") == exec_a for n in db.notices.values())

    # Now unblock Worker A's retry -> sees row is terminal, returns False, leaves no spool file
    allow_worker_a_retry.set()
    worker_a_res = await worker_a_task
    assert worker_a_res is False
    assert not spool_a.exists()
    assert db.automation_executions[exec_a]["status"] == "failed"
    assert db.automation_executions[exec_a]["failure_reason"] == "usage_limit"

    # --- Order B: Worker A's retry succeeds BEFORE Sweeper runs ---
    monkeypatch.setattr(fr_mod.asyncio, "sleep", orig_sleep)
    exec_b = str(uuid4())
    db.automation_executions[exec_b] = {
        "automation_execution_id": exec_b,
        "automation_id": auto_id,
        "user_id": user_id,
        "status": "running",
        "conversation_thread_id": None,
        "conversation_response_id": None,
        "delivery": None,
    }
    order_b_attempts = 0
    saw_spool_before_retry_b = False

    @asynccontextmanager
    async def _db_conn_order_b(existing: Any = None):
        nonlocal order_b_attempts, saw_spool_before_retry_b
        if existing is not None:
            yield existing
            return
        order_b_attempts += 1
        if order_b_attempts == 1:
            raise psycopg.OperationalError("transient attempt 1 failure")
        if order_b_attempts == 2:
            saw_spool_before_retry_b = (spool_dir / f"{exec_b}.json").exists()
        yield conn

    monkeypatch.setattr(fr_mod, "get_db_connection", _db_conn_order_b)
    monkeypatch.setattr(recycle_mod, "get_db_connection", _db_conn_order_b)

    persisted_b = await fr_mod.persist_pending_settlement(
        exec_b,
        pending_rec,
        max_attempts=3,
        backoff_seconds=(0.0, 0.0),
    )
    assert persisted_b is True
    assert saw_spool_before_retry_b is True
    # Spool file removed immediately once DB write succeeded; DB holds pending_settlement
    assert not (spool_dir / f"{exec_b}.json").exists()
    assert isinstance(db.automation_executions[exec_b]["delivery"], dict)
    assert "pending_settlement" in db.automation_executions[exec_b]["delivery"]

    # Sweeper subsequently runs and consumes pending_settlement from DB under FOR UPDATE
    sweeper_outcomes_b: list[outcomes_mod.Outcome] = []
    sweeper_ok_b = await settle_mod._settle_timeout_for_run(
        one_shot_auto,
        exec_b,
        None,
        thread_id=None,
        workspace_id=None,
        exec_row=db.automation_executions[exec_b],
        settled_outcome_out=sweeper_outcomes_b,
    )
    assert sweeper_ok_b is True
    assert sweeper_outcomes_b == [outcomes_mod.Outcome.LIMITED]
    assert settled_log[-1]["failure_reason"] == "usage_limit"
    assert settled_log[-1]["schedule"] == "close_price"
    assert "pending_settlement" not in (db.automation_executions[exec_b].get("delivery") or {})
    assert any(n.get("subject_id") == exec_b for n in db.notices.values())


@pytest.mark.asyncio
async def test_persist_pending_settlement_spools_before_first_db_wait_and_sweeper_preempts_hung_write(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    """R4 Item #2: persist_pending_settlement atomically writes the 0600 local spool
    BEFORE its very first DB wait/attempt (not only after first DB error), deletes it
    once DB write succeeds, and read_pending_settlement inside the sweeper's FOR UPDATE
    row lock checks the local spool first. Covers the exact race where Worker A is still
    hanging on its first DB wait while Worker B regains DB first and sweeps."""
    import asyncio
    import stat

    from src.dalton.database import automation_recycle as recycle_mod
    from src.server.database import automation_executions as exec_db
    from src.server.services import account as account_mod
    from src.server.services import automation_outcomes as outcomes_mod
    from src.server.services import automation_settlement as settle_mod
    from src.server.services import webhook_client as wh_mod

    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "1")
    monkeypatch.setenv("DALTON_BACKEND_VAR_DIR", str(tmp_path))
    spool_dir = fr_mod.get_pending_settlement_spool_dir()

    db = _InMemoryFailureNoticeDB(now=NOW)
    conn = db.make_conn()
    user_id = "user-hung-first-write"
    open_id = "ou_hung_first_write"
    auto_id = str(uuid4())
    db.add_identity(user_id, "feishu", open_id)
    db.user_prefs[user_id] = {
        "model_preference": {
            "dalton_notify_enabled": True,
            "dalton_notify_targets": [f"feishu:user:{open_id}"],
        }
    }
    one_shot_auto = {
        "automation_id": auto_id,
        "user_id": user_id,
        "name": "Hung First Write Quota Task",
        "trigger_type": "price",
        "trigger_config": {"retrigger": {"mode": "one_shot"}},
        "instruction": "Check AAPL",
        "thread_strategy": "new",
        "workspace_id": None,
        "delivery_config": None,
        "metadata": None,
    }
    pending_rec = fr_mod.build_pending_settlement_record(
        outcome="limited",
        failure_reason="usage_limit",
        is_quota_limit=True,
        schedule_policy="close_alert",
        schedule_action="close_price",
        error="Quota reached during hung write",
    )

    standing = create_autospec(account_mod.Standing, instance=True)
    standing.suspended = False
    monkeypatch.setattr(
        settle_mod,
        "read_standing",
        create_autospec(settle_mod.read_standing, return_value=standing),
    )
    wh_double = create_autospec(wh_mod.WebhookClient, instance=True)
    wh_double.fire_event.return_value = None
    monkeypatch.setattr(
        settle_mod,
        "WebhookClient",
        create_autospec(wh_mod.WebhookClient, instance=False, return_value=wh_double),
    )
    monkeypatch.setattr(
        fr_mod,
        "wake_failure_notice_dispatcher",
        create_autospec(fr_mod.wake_failure_notice_dispatcher, return_value=None),
    )

    settled_log: list[dict[str, Any]] = []

    async def _in_lock_settle_exec(
        eid: str,
        *,
        automation_id: str,
        from_statuses: Any,
        to: str,
        strike: Any = None,
        schedule: Any = None,
        resolve_pending_in_lock: Any = None,
        in_transaction: Any = None,
        **fields: Any,
    ) -> dict[str, Any] | None:
        prior = dict(db.automation_executions[eid])
        if prior["status"] not in from_statuses:
            return None
        eff_to = to
        eff_strike = strike
        eff_schedule = schedule
        eff_fields = dict(fields)
        if resolve_pending_in_lock is not None and prior.get("conversation_response_id") is None:
            override = await resolve_pending_in_lock(prior)
            if isinstance(override, dict):
                eff_to = override.get("to", eff_to)
                eff_strike = override.get("strike", eff_strike)
                eff_schedule = override.get("schedule", eff_schedule)
                if isinstance(override.get("fields"), dict):
                    eff_fields.update(override["fields"])
        settled_log.append(
            {
                "eid": eid,
                "to": eff_to,
                "schedule": eff_schedule,
                "failure_reason": eff_fields.get("failure_reason"),
                "error_message": eff_fields.get("error_message"),
            }
        )
        db.automation_executions[eid]["status"] = eff_to
        db.automation_executions[eid]["failure_reason"] = eff_fields.get("failure_reason")
        row = {
            "automation_execution_id": eid,
            "automation_id": automation_id,
            "status": eff_to,
            "settled_from": prior["status"],
            "delivery": prior.get("delivery"),
            "conversation_thread_id": None,
            "conversation_response_id": None,
            "previous_failure_reason": None,
            "previous_delivery_result": None,
        }
        if in_transaction is not None:
            await in_transaction(conn, row)
        return row

    monkeypatch.setattr(
        exec_db,
        "settle_execution",
        create_autospec(exec_db.settle_execution, side_effect=_in_lock_settle_exec),
    )

    # --- Case 1: Worker A hangs on its VERY FIRST DB wait; Worker B regains DB first and sweeps ---
    exec_hung = str(uuid4())
    db.automation_executions[exec_hung] = {
        "automation_execution_id": exec_hung,
        "automation_id": auto_id,
        "user_id": user_id,
        "status": "running",
        "conversation_thread_id": None,
        "conversation_response_id": None,
        "delivery": None,
    }
    first_db_wait_entered = asyncio.Event()
    unblock_first_db_wait = asyncio.Event()
    worker_a_entered_count = 0

    @asynccontextmanager
    async def _db_conn_worker_a_hangs_first(existing: Any = None):
        nonlocal worker_a_entered_count
        if existing is not None:
            yield existing
            return
        if worker_a_entered_count == 0:
            worker_a_entered_count += 1
            first_db_wait_entered.set()
            await unblock_first_db_wait.wait()
        yield conn

    monkeypatch.setattr(fr_mod, "get_db_connection", _db_conn_worker_a_hangs_first)
    monkeypatch.setattr(recycle_mod, "get_db_connection", _db_conn_worker_a_hangs_first)

    worker_a_task = asyncio.create_task(
        fr_mod.persist_pending_settlement(
            exec_hung,
            pending_rec,
            max_attempts=3,
            backoff_seconds=(0.0, 0.0),
        )
    )
    await first_db_wait_entered.wait()

    # Spool file MUST already exist with 0600 permissions WHILE Worker A is still hanging on attempt 1!
    spool_hung = spool_dir / f"{exec_hung}.json"
    assert spool_hung.exists()
    assert stat.S_IMODE(spool_hung.stat().st_mode) == 0o600
    assert db.automation_executions[exec_hung]["delivery"] is None

    # Worker B (abandoned/timeout sweeper) regains DB connection first and sweeps under FOR UPDATE
    sweeper_outcomes: list[outcomes_mod.Outcome] = []
    sweeper_ok = await settle_mod._settle_timeout_for_run(
        one_shot_auto,
        exec_hung,
        None,
        thread_id=None,
        workspace_id=None,
        exec_row=db.automation_executions[exec_hung],
        settled_outcome_out=sweeper_outcomes,
    )
    assert sweeper_ok is True
    assert sweeper_outcomes == [outcomes_mod.Outcome.LIMITED]
    assert settled_log[-1]["failure_reason"] == "usage_limit"
    assert settled_log[-1]["schedule"] == "close_price"
    assert settled_log[-1]["error_message"] == "Quota reached during hung write"
    assert not spool_hung.exists()
    assert any(n.get("subject_id") == exec_hung for n in db.notices.values())

    # Now unblock Worker A's hanging first DB write -> sees 0 rows updated & terminal status, returns False
    unblock_first_db_wait.set()
    worker_a_res = await worker_a_task
    assert worker_a_res is False
    assert not spool_hung.exists()
    assert db.automation_executions[exec_hung]["status"] == "failed"
    assert db.automation_executions[exec_hung]["failure_reason"] == "usage_limit"

    # --- Case 2: Worker A's hanging first DB wait fails AFTER Worker B already settled & deleted spool ---
    exec_hung_err = str(uuid4())
    db.automation_executions[exec_hung_err] = {
        "automation_execution_id": exec_hung_err,
        "automation_id": auto_id,
        "user_id": user_id,
        "status": "running",
        "conversation_thread_id": None,
        "conversation_response_id": None,
        "delivery": None,
    }
    err_wait_entered = asyncio.Event()
    unblock_err_wait = asyncio.Event()
    err_attempts = 0

    @asynccontextmanager
    async def _db_conn_hang_then_fail(existing: Any = None):
        nonlocal err_attempts
        if existing is not None:
            yield existing
            return
        err_attempts += 1
        if err_attempts == 1:
            err_wait_entered.set()
            await unblock_err_wait.wait()
            raise psycopg.OperationalError("worker A first DB wait timed out")
        yield conn

    monkeypatch.setattr(fr_mod, "get_db_connection", _db_conn_hang_then_fail)
    monkeypatch.setattr(recycle_mod, "get_db_connection", _db_conn_hang_then_fail)

    worker_a2 = asyncio.create_task(
        fr_mod.persist_pending_settlement(
            exec_hung_err,
            pending_rec,
            max_attempts=1,
            backoff_seconds=(0.0,),
        )
    )
    await err_wait_entered.wait()
    spool_hung_err = spool_dir / f"{exec_hung_err}.json"
    assert spool_hung_err.exists()

    sweeper_outcomes_2: list[outcomes_mod.Outcome] = []
    sweeper_ok_2 = await settle_mod._settle_timeout_for_run(
        one_shot_auto,
        exec_hung_err,
        None,
        thread_id=None,
        workspace_id=None,
        exec_row=db.automation_executions[exec_hung_err],
        settled_outcome_out=sweeper_outcomes_2,
    )
    assert sweeper_ok_2 is True
    assert sweeper_outcomes_2 == [outcomes_mod.Outcome.LIMITED]
    assert not spool_hung_err.exists()

    unblock_err_wait.set()
    worker_a2_res = await worker_a2
    assert worker_a2_res is False
    # Must NOT recreate a zombie spool file after Worker B already settled and deleted it
    assert not spool_hung_err.exists()

    # --- Case 3: read_pending_settlement checks local spool FIRST over stale DB delivery, and DB success removes spool ---
    exec_prec = str(uuid4())
    stale_db_rec = fr_mod.build_pending_settlement_record(
        outcome="failed",
        failure_reason="model_error",
        is_quota_limit=False,
        schedule_policy="keep",
        schedule_action=None,
        error="stale db error",
    )
    fresh_spool_rec = fr_mod.build_pending_settlement_record(
        outcome="limited",
        failure_reason="usage_limit",
        is_quota_limit=True,
        schedule_policy="close_alert",
        schedule_action="close_price",
        error="fresh spool quota error",
    )
    fr_mod._write_spooled_pending_settlement(exec_prec, fresh_spool_rec, spool_dir=spool_dir)
    read_val = fr_mod.read_pending_settlement(
        {
            "automation_execution_id": exec_prec,
            "status": "running",
            "delivery": {"pending_settlement": stale_db_rec},
        },
        spool_dir=spool_dir,
    )
    assert read_val is not None
    assert read_val["failure_reason"] == "usage_limit"
    assert read_val["error"] == "fresh spool quota error"
    fr_mod.clear_unpersisted_pending_settlement(exec_prec, spool_dir=spool_dir)

    # First DB write succeeds -> spool written before DB wait is removed immediately after commit
    exec_ok = str(uuid4())
    db.automation_executions[exec_ok] = {
        "automation_execution_id": exec_ok,
        "automation_id": auto_id,
        "user_id": user_id,
        "status": "running",
        "conversation_thread_id": None,
        "conversation_response_id": None,
        "delivery": None,
    }
    saw_spool_during_first_db_call = False

    @asynccontextmanager
    async def _db_conn_check_spool_on_first_call(existing: Any = None):
        nonlocal saw_spool_during_first_db_call
        if existing is not None:
            yield existing
            return
        saw_spool_during_first_db_call = (spool_dir / f"{exec_ok}.json").exists()
        yield conn

    monkeypatch.setattr(fr_mod, "get_db_connection", _db_conn_check_spool_on_first_call)
    persisted_ok = await fr_mod.persist_pending_settlement(exec_ok, pending_rec)
    assert persisted_ok is True
    assert saw_spool_during_first_db_call is True
    assert not (spool_dir / f"{exec_ok}.json").exists()

    # --- Case 4: Switch OFF does not create any local spool file before DB wait ---
    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "0")
    exec_off = str(uuid4())
    db.automation_executions[exec_off] = {
        "automation_execution_id": exec_off,
        "automation_id": auto_id,
        "user_id": user_id,
        "status": "running",
        "conversation_thread_id": None,
        "conversation_response_id": None,
        "delivery": None,
    }
    saw_spool_when_off = False

    @asynccontextmanager
    async def _db_conn_check_off(existing: Any = None):
        nonlocal saw_spool_when_off
        if existing is not None:
            yield existing
            return
        saw_spool_when_off = (spool_dir / f"{exec_off}.json").exists()
        yield conn

    monkeypatch.setattr(fr_mod, "get_db_connection", _db_conn_check_off)
    assert await fr_mod.persist_pending_settlement(exec_off, pending_rec) is True
    assert saw_spool_when_off is False
    assert not (spool_dir / f"{exec_off}.json").exists()


@pytest.mark.asyncio
async def test_finish_automation_run_claim_finishing_rechecks_gateway_epoch_in_row_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4 Item #3: mark_finished=False (claiming as 'finishing') must also call
    recheck_gateway_epoch_in_tx AFTER SELECT ... FOR UPDATE and BEFORE UPDATE.
    If the gateway lease expires or its epoch changes while waiting for the row lock,
    the transaction rolls back and returns HTTP 409 without updating the row."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from src.dalton.app import channels_router as cr_mod
    from src.dalton.database import channel_gateway as cg_mod

    exec_id = str(uuid4())
    lease_state: dict[str, Any] = {
        "epoch": 5,
        "expires_at": NOW + timedelta(seconds=10),
        "db_now": NOW,
        "advance_on_row_lock": timedelta(0),
        "epoch_after_row_lock": None,
    }
    rows_state: dict[str, dict[str, Any]] = {
        exec_id: {
            "execution_id": exec_id,
            "user_id": "user-claim-ep-1",
            "workspace_id": None,
            "thread_id": None,
            "run_id": None,
            "automation_name": "Claim Epoch Brief",
            "status": "running",
            "finish_status": None,
            "final_text": None,
            "targets": [],
        }
    }
    db_queries: list[str] = []
    tx_rollbacks = 0

    class _FakeClaimCursor:
        def __init__(self) -> None:
            self._rows: list[dict[str, Any]] = []

        async def __aenter__(self) -> "_FakeClaimCursor":
            return self

        async def __aexit__(self, *_a: Any) -> bool:
            return False

        async def execute(self, sql: str, params: Any = None) -> None:
            s = " ".join(str(sql).split())
            db_queries.append(s)
            self._rows = []
            if "FROM dalton_channel_gateway_lease" in s:
                self._rows = [
                    {
                        "epoch": lease_state["epoch"],
                        "expires_at": lease_state["expires_at"],
                        "db_now": lease_state["db_now"],
                    }
                ]
            elif "FROM dalton_channel_automation_runs WHERE execution_id = %s FOR UPDATE" in s:
                eid = str(params[0])
                if eid in rows_state:
                    self._rows = [dict(rows_state[eid])]
                if lease_state["advance_on_row_lock"]:
                    lease_state["db_now"] = lease_state["db_now"] + lease_state["advance_on_row_lock"]
                if lease_state["epoch_after_row_lock"] is not None:
                    lease_state["epoch"] = lease_state["epoch_after_row_lock"]
            elif "UPDATE dalton_channel_automation_runs SET status = 'finishing'" in s:
                eid = str(params[-1])
                rows_state[eid]["status"] = "finishing"
                rows_state[eid]["finish_status"] = params[0]
                rows_state[eid]["final_text"] = params[1]
                self._rows = [dict(rows_state[eid])]
            elif "FROM dalton_channel_deliveries" in s:
                self._rows = []
            elif "FROM automation_executions" in s:
                self._rows = []
            elif "FROM conversation_threads" in s:
                self._rows = []

        async def fetchone(self) -> dict[str, Any] | None:
            return self._rows[0] if self._rows else None

        async def fetchall(self) -> list[dict[str, Any]]:
            return list(self._rows)

    class _FakeClaimConn:
        @asynccontextmanager
        async def transaction(self):
            nonlocal tx_rollbacks
            snapshot = {k: dict(v) for k, v in rows_state.items()}
            try:
                yield
            except Exception:
                tx_rollbacks += 1
                rows_state.clear()
                rows_state.update(snapshot)
                raise

        def cursor(self, **_kw: Any) -> _FakeClaimCursor:
            return _FakeClaimCursor()

    @asynccontextmanager
    async def _fake_get_db(existing: Any = None):
        yield existing if existing is not None else _FakeClaimConn()

    monkeypatch.setattr(cg_mod, "get_db_connection", _fake_get_db)

    svc_tok = "c" * 40
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", svc_tok)
    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "1")
    app = FastAPI()
    app.include_router(cr_mod.channels_router)
    client = TestClient(app)

    # 1. Lease expires while waiting on FOR UPDATE -> mark_finished=False rolls back with 409
    db_queries.clear()
    rollbacks_before = tx_rollbacks
    lease_state["db_now"] = NOW
    lease_state["expires_at"] = NOW + timedelta(seconds=10)
    lease_state["advance_on_row_lock"] = timedelta(seconds=15)
    lease_state["epoch_after_row_lock"] = None
    expired_claim_http = client.post(
        f"/channels/internal/automation-runs/{exec_id}/finish",
        json={"status": "failed", "final_text": "quota err", "mark_finished": False},
        headers={"X-Service-Token": svc_tok, "X-Gateway-Epoch": "5"},
    )
    assert expired_claim_http.status_code == 409
    assert expired_claim_http.json().get("code") == "stale_gateway_epoch"
    assert tx_rollbacks == rollbacks_before + 1
    assert rows_state[exec_id]["status"] == "running"
    assert rows_state[exec_id]["finish_status"] is None
    assert rows_state[exec_id]["final_text"] is None
    lease_idxs = [i for i, q in enumerate(db_queries) if "FROM dalton_channel_gateway_lease" in q]
    row_lock_idx = next(
        i
        for i, q in enumerate(db_queries)
        if "FROM dalton_channel_automation_runs WHERE execution_id = %s FOR UPDATE" in q
    )
    assert len(lease_idxs) == 2
    assert lease_idxs[0] < row_lock_idx < lease_idxs[1]
    assert "FOR SHARE" in db_queries[lease_idxs[0]]
    assert "FOR SHARE" not in db_queries[lease_idxs[1]]
    assert not any(
        "UPDATE dalton_channel_automation_runs SET status = 'finishing'" in q
        for q in db_queries
    )

    # 2. Epoch changes while waiting on FOR UPDATE -> mark_finished=False rolls back with 409
    db_queries.clear()
    rollbacks_before = tx_rollbacks
    lease_state["db_now"] = NOW
    lease_state["expires_at"] = NOW + timedelta(seconds=30)
    lease_state["advance_on_row_lock"] = timedelta(0)
    lease_state["epoch_after_row_lock"] = 6
    epoch_changed_claim_http = client.post(
        f"/channels/internal/automation-runs/{exec_id}/finish",
        json={"status": "failed", "final_text": "quota err", "mark_finished": False},
        headers={"X-Service-Token": svc_tok, "X-Gateway-Epoch": "5"},
    )
    assert epoch_changed_claim_http.status_code == 409
    assert epoch_changed_claim_http.json().get("code") == "stale_gateway_epoch"
    assert tx_rollbacks == rollbacks_before + 1
    assert rows_state[exec_id]["status"] == "running"
    assert not any(
        "UPDATE dalton_channel_automation_runs SET status = 'finishing'" in q
        for q in db_queries
    )

    # 3. Valid lease & epoch through row lock -> mark_finished=False commits 'finishing' after recheck
    db_queries.clear()
    lease_state["epoch"] = 5
    lease_state["epoch_after_row_lock"] = None
    lease_state["db_now"] = NOW
    lease_state["expires_at"] = NOW + timedelta(seconds=30)
    ok_claim_http = client.post(
        f"/channels/internal/automation-runs/{exec_id}/finish",
        json={"status": "failed", "final_text": "quota err", "mark_finished": False},
        headers={"X-Service-Token": svc_tok, "X-Gateway-Epoch": "5"},
    )
    assert ok_claim_http.status_code == 200
    assert ok_claim_http.json()["status"] == "finishing"
    assert rows_state[exec_id]["status"] == "finishing"
    assert rows_state[exec_id]["finish_status"] == "failed"
    assert rows_state[exec_id]["final_text"] == "quota err"
    lease_idxs_ok = [i for i, q in enumerate(db_queries) if "FROM dalton_channel_gateway_lease" in q]
    update_idx_ok = next(
        i
        for i, q in enumerate(db_queries)
        if "UPDATE dalton_channel_automation_runs SET status = 'finishing'" in q
    )
    assert len(lease_idxs_ok) == 2 and lease_idxs_ok[1] < update_idx_ok


@pytest.mark.asyncio
async def test_data_task_failure_receipt_uses_global_ops_targets_with_group_claim_and_covered_dedup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Data-task failure receipts read global DALTON_OPS_NOTIFY_TARGETS (groups + DMs),
    keep notify_on_failure covered dedup, and claim group targets without owner DM binding checks."""
    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "1")
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "test-enc-key-ops-data-task-001")
    db = _InMemoryFailureNoticeDB(now=NOW)
    admin_uid = "admin-primary-1"
    ops_feishu_group = "feishu:chat:oc_example_ops_group"
    ops_discord_chan = "discord:channel:123456789012345678"
    ops_other_dm = "feishu:user:ou_oncall_not_primary_admin"
    db.ops_notify_targets = [ops_feishu_group, ops_discord_chan, ops_other_dm]
    db.ops_notify_revision = 3
    db.data_task_defs["job-ops-sync"] = {"enabled": True, "notify_enabled": True}
    # Primary admin has NO personal bindings at all — ops targets must still authorize & claim.
    conn = db.make_conn()

    # 1. Enqueue with no active notify_on_failure -> all 3 global ops targets are enqueued
    enq = await fr_mod.enqueue_failure_notice_in_tx(
        conn,
        subject_kind="data_task",
        subject_id=str(uuid4()),
        source_key="job-ops-sync",
        recipient_user_id=admin_uid,
        failure_reason="exit_code_1",
        data_task_notify_enabled=True,
        data_task_notify_status="skipped",
    )
    assert enq is not None
    assert enq["aggregate_status"] == "retrying"
    assert len(enq["target_receipt_ids"]) == 3
    enqueued_targets = {db.targets[tid]["target"] for tid in enq["target_receipt_ids"]}
    assert enqueued_targets == {ops_feishu_group, ops_discord_chan, ops_other_dm}

    claimed_rows = await fr_mod.claim_due_failure_notice_targets(limit=10, conn=conn)
    by_target = {r["target"]: r for r in claimed_rows}

    # 2. Feishu group target: plan + claim succeed with target_kind="group" and canonical feishu:oc_*
    fs_row = by_target[ops_feishu_group]
    fs_plan = await claims_mod.authorize_failure_notice_plan(
        target_receipt_id=fs_row["target_receipt_id"],
        claim_token=fs_row["claim_token"],
        conn=conn,
        now=db.now,
    )
    assert fs_plan["authorized"] is True
    assert fs_plan["target_kind"] == "group"
    assert fs_plan["platform"] == "feishu"
    assert fs_plan["canonical_target_address"] == "feishu:oc_example_ops_group"
    assert fs_plan["recipient_id"] == "oc_example_ops_group"

    fs_claim = await claims_mod.authorize_and_claim_failure_notice(
        target_receipt_id=fs_row["target_receipt_id"],
        claim_token=fs_row["claim_token"],
        conn=conn,
        now=db.now,
    )
    assert fs_claim["claim_status"] == "claimed"
    assert fs_claim["target_kind"] == "group"
    assert fs_claim["target_address"] == "feishu:oc_example_ops_group"
    assert fs_claim["recipient_id"] == "oc_example_ops_group"

    # 3. Discord channel target: plan + claim succeed with target_kind="group" and canonical discord:<id>
    dc_row = by_target[ops_discord_chan]
    dc_plan = await claims_mod.authorize_failure_notice_plan(
        target_receipt_id=dc_row["target_receipt_id"],
        claim_token=dc_row["claim_token"],
        conn=conn,
        now=db.now,
    )
    assert dc_plan["authorized"] is True
    assert dc_plan["target_kind"] == "group"
    assert dc_plan["canonical_target_address"] == "discord:123456789012345678"

    dc_claim = await claims_mod.authorize_and_claim_failure_notice(
        target_receipt_id=dc_row["target_receipt_id"],
        claim_token=dc_row["claim_token"],
        conn=conn,
        now=db.now,
    )
    assert dc_claim["claim_status"] == "claimed"
    assert dc_claim["target_kind"] == "group"
    assert dc_claim["target_address"] == "discord:123456789012345678"

    # 4. Ops DM target not bound to primary admin: plan + claim succeed under global ops auth
    dm_row = by_target[ops_other_dm]
    dm_plan = await claims_mod.authorize_failure_notice_plan(
        target_receipt_id=dm_row["target_receipt_id"],
        claim_token=dm_row["claim_token"],
        conn=conn,
        now=db.now,
    )
    assert dm_plan["authorized"] is True
    assert dm_plan["target_kind"] == "dm"

    dm_claim = await claims_mod.authorize_and_claim_failure_notice(
        target_receipt_id=dm_row["target_receipt_id"],
        claim_token=dm_row["claim_token"],
        conn=conn,
        now=db.now,
    )
    assert dm_claim["claim_status"] == "claimed"

    # 5. Covered dedup preserved: notify_on_failure already covers ops_feishu_group -> only remaining targets enqueue
    db.data_task_defs["job-ops-covered"] = {"enabled": True, "notify_enabled": True}
    monkeypatch.setattr(
        dispatch_mod,
        "evaluate_user_notify_eligibility",
        create_autospec(
            dispatch_mod.evaluate_user_notify_eligibility,
            return_value=(True, None, [ops_feishu_group]),
        ),
    )
    enq_cov = await fr_mod.enqueue_failure_notice_in_tx(
        conn,
        subject_kind="data_task",
        subject_id=str(uuid4()),
        source_key="job-ops-covered",
        recipient_user_id=admin_uid,
        failure_reason="exit_code_1",
        data_task_notify_enabled=True,
        data_task_notify_status="dispatched",
    )
    assert enq_cov is not None
    assert {db.targets[tid]["target"] for tid in enq_cov["target_receipt_ids"]} == {
        ops_discord_chan,
        ops_other_dm,
    }

    # 6. R3 #3: Claim delivers strictly by enqueue snapshot — changing global ops targets or
    #    failing to decrypt them after enqueue does NOT drop an already-enqueued group receipt.
    db.data_task_defs["job-ops-snapshot"] = {"enabled": True, "notify_enabled": True}
    enq_snap = await fr_mod.enqueue_failure_notice_in_tx(
        conn,
        subject_kind="data_task",
        subject_id=str(uuid4()),
        source_key="job-ops-snapshot",
        recipient_user_id=admin_uid,
        failure_reason="exit_code_1",
        data_task_notify_enabled=True,
        data_task_notify_status="skipped",
    )
    assert enq_snap is not None
    snap_claimed = await fr_mod.claim_due_failure_notice_targets(limit=10, conn=conn)
    snap_group = next(
        r
        for r in snap_claimed
        if r["target_receipt_id"] in enq_snap["target_receipt_ids"]
        and r["target"] == ops_feishu_group
    )
    db.ops_notify_targets = [ops_discord_chan]
    snap_plan = await claims_mod.authorize_failure_notice_plan(
        target_receipt_id=snap_group["target_receipt_id"],
        claim_token=snap_group["claim_token"],
        conn=conn,
        now=db.now,
    )
    assert snap_plan["authorized"] is True
    assert snap_plan["target_kind"] == "group"

    db.ops_notify_fail_decrypt = True
    snap_claim = await claims_mod.authorize_and_claim_failure_notice(
        target_receipt_id=snap_group["target_receipt_id"],
        claim_token=snap_group["claim_token"],
        conn=conn,
        now=db.now,
    )
    assert snap_claim["claim_status"] == "claimed"
    assert snap_claim["target_address"] == "feishu:oc_example_ops_group"


@pytest.mark.asyncio
async def test_data_task_failure_receipt_empty_ops_targets_falls_back_to_primary_admin_dm_and_personal_unchanged(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Unconfigured or unreadable DALTON_OPS_NOTIFY_TARGETS falls back to primary admin DM;
    explicitly saved empty list (configured=True, targets=[]) silences with INFO log;
    personal_automation and wakeup remain DM-only and unaffected."""
    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "1")
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "test-enc-key-ops-fallback-002")
    db = _InMemoryFailureNoticeDB(now=NOW)
    admin_uid = "admin-primary-fallback"
    admin_open_id = "ou_admin_fallback_1"
    db.add_identity(admin_uid, "feishu", admin_open_id)
    db.data_task_defs["job-fallback-unconf"] = {"enabled": True, "notify_enabled": True}
    db.ops_notify_targets = None  # unconfigured (configured=False)
    conn = db.make_conn()

    monkeypatch.setattr(
        dispatch_mod,
        "evaluate_user_notify_eligibility",
        create_autospec(
            dispatch_mod.evaluate_user_notify_eligibility,
            return_value=(True, None, [f"feishu:user:{admin_open_id}"]),
        ),
    )

    # 1. Unconfigured -> falls back to primary admin DM
    enq = await fr_mod.enqueue_failure_notice_in_tx(
        conn,
        subject_kind="data_task",
        subject_id=str(uuid4()),
        source_key="job-fallback-unconf",
        recipient_user_id=admin_uid,
        failure_reason="exit_code_2",
        data_task_notify_enabled=True,
        data_task_notify_status="skipped",
    )
    assert enq is not None
    assert enq["aggregate_status"] == "retrying"
    assert len(enq["target_receipt_ids"]) == 1
    tr_id = enq["target_receipt_ids"][0]
    assert db.targets[tr_id]["target"] == f"feishu:user:{admin_open_id}"

    claimed = await fr_mod.claim_due_failure_notice_targets(limit=5, conn=conn)
    tok = next(r["claim_token"] for r in claimed if r["target_receipt_id"] == tr_id)
    plan = await claims_mod.authorize_failure_notice_plan(
        target_receipt_id=tr_id,
        claim_token=tok,
        conn=conn,
        now=db.now,
    )
    assert plan["authorized"] is True
    assert plan["target_kind"] == "dm"
    claim = await claims_mod.authorize_and_claim_failure_notice(
        target_receipt_id=tr_id,
        claim_token=tok,
        conn=conn,
        now=db.now,
    )
    assert claim["claim_status"] == "claimed"

    # 2. Decrypt failure reading global ops targets -> logs WARNING and falls back to primary admin DM
    db.data_task_defs["job-fallback-decrypt"] = {"enabled": True, "notify_enabled": True}
    db.ops_notify_targets = ["feishu:chat:oc_example_ops_group"]
    db.ops_notify_fail_decrypt = True
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=fr_mod.__name__):
        enq_dec = await fr_mod.enqueue_failure_notice_in_tx(
            conn,
            subject_kind="data_task",
            subject_id=str(uuid4()),
            source_key="job-fallback-decrypt",
            recipient_user_id=admin_uid,
            failure_reason="exit_code_2",
            data_task_notify_enabled=True,
            data_task_notify_status="skipped",
        )
    assert enq_dec is not None
    assert enq_dec["aggregate_status"] == "retrying"
    assert len(enq_dec["target_receipt_ids"]) == 1
    assert db.targets[enq_dec["target_receipt_ids"][0]]["target"] == f"feishu:user:{admin_open_id}"
    assert any(
        r.levelno >= logging.WARNING and "Failed to read global ops notify targets" in r.message
        for r in caplog.records
    )

    # 3. Explicitly saved empty list (configured=True, targets=[]) -> silences with INFO log
    db.ops_notify_fail_decrypt = False
    db.ops_notify_targets = []
    db.data_task_defs["job-ops-silenced"] = {"enabled": True, "notify_enabled": True}
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=fr_mod.__name__):
        enq_silenced = await fr_mod.enqueue_failure_notice_in_tx(
            conn,
            subject_kind="data_task",
            subject_id=str(uuid4()),
            source_key="job-ops-silenced",
            recipient_user_id=admin_uid,
            failure_reason="exit_code_2",
            data_task_notify_enabled=True,
            data_task_notify_status="skipped",
        )
    assert enq_silenced is not None
    assert enq_silenced["aggregate_status"] == "not_applicable"
    assert enq_silenced["target_receipt_ids"] == []
    assert any("data_task_failure_notice_silenced_ops_targets_empty" in r.message for r in caplog.records)

    # 4. Even when global ops targets contain a group, personal_automation & wakeup stay DM-only.
    db.ops_notify_targets = ["feishu:chat:oc_example_ops_group"]
    personal_uid = "user-personal-1"
    personal_open_id = "ou_personal_1"
    db.add_identity(personal_uid, "feishu", personal_open_id)
    for kind in ("personal_automation", "wakeup"):
        enq_p = await fr_mod.enqueue_failure_notice_in_tx(
            conn,
            subject_kind=kind,
            subject_id=str(uuid4()),
            source_key=f"src-{kind}-keep",
            recipient_user_id=personal_uid,
            failure_reason="timeout",
            targets=["feishu:chat:oc_example_ops_group", f"feishu:user:{personal_open_id}"],
        )
        assert enq_p is not None
        assert len(enq_p["target_receipt_ids"]) == 1
        assert db.targets[enq_p["target_receipt_ids"][0]]["target"] == f"feishu:user:{personal_open_id}"


@pytest.mark.asyncio
async def test_data_task_covered_dedup_exact_recipient_task_row_routes_and_failed_delivery_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Decision #4:
    1. Another on-call DM on the same platform is NOT falsely covered by @me wildcard.
    2. task_row notify_storage_mode + notify_routes are forwarded at enqueue & claim so
       an already-dispatched ops group is not duplicated.
    3. pending_dispatch is NOT covered, and when normal notify_on_failure fails, the
       failure receipt claims and delivers.
    """
    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "1")
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "test-enc-key-ops-covered-004")
    db = _InMemoryFailureNoticeDB(now=NOW)
    admin_uid = "admin-primary-cov"
    admin_dm = "feishu:user:ou_admin_primary_1"
    oncall_dm = "feishu:user:ou_oncall_other_2"
    ops_group = "feishu:chat:oc_example_ops_group"
    conn = db.make_conn()

    # --- Case 1: Primary admin's Feishu DM succeeded, global ops target is ANOTHER on-call person's Feishu DM ---
    run_id_1 = str(uuid4())
    db.data_task_defs["job-other-oncall"] = {"enabled": True, "notify_enabled": True}
    db.data_task_runs[run_id_1] = {"notify_status": "dispatched"}
    db.notify_deliveries.append(
        {
            "execution_id": run_id_1,
            "channel": "feishu",
            "target": admin_dm,
            "status": "sent",
        }
    )
    db.ops_notify_targets = [oncall_dm]
    real_eval_elig = dispatch_mod.evaluate_user_notify_eligibility
    monkeypatch.setattr(
        dispatch_mod,
        "evaluate_user_notify_eligibility",
        create_autospec(real_eval_elig, return_value=(True, None, [admin_dm])),
    )

    enq_1 = await fr_mod.enqueue_failure_notice_in_tx(
        conn,
        subject_kind="data_task",
        subject_id=run_id_1,
        source_key="job-other-oncall",
        recipient_user_id=admin_uid,
        failure_reason="exit_code_1",
        data_task_notify_enabled=True,
        data_task_notify_status="dispatched",
    )
    assert enq_1 is not None
    assert enq_1["aggregate_status"] == "retrying"
    assert len(enq_1["target_receipt_ids"]) == 1
    tr_1 = enq_1["target_receipt_ids"][0]
    assert db.targets[tr_1]["target"] == oncall_dm

    claimed_1 = await fr_mod.claim_due_failure_notice_targets(limit=5, conn=conn)
    tok_1 = next(r["claim_token"] for r in claimed_1 if r["target_receipt_id"] == tr_1)
    plan_1 = await claims_mod.authorize_failure_notice_plan(
        target_receipt_id=tr_1,
        claim_token=tok_1,
        conn=conn,
        now=db.now,
    )
    assert plan_1["authorized"] is True
    assert plan_1["requested_target"] == oncall_dm
    claim_1 = await claims_mod.authorize_and_claim_failure_notice(
        target_receipt_id=tr_1,
        claim_token=tok_1,
        conn=conn,
        now=db.now,
    )
    assert claim_1["claim_status"] == "claimed"

    # --- Case 2: task_row with notify_routes=[ops_group] and pending_dispatch/dispatched ->
    #     excludes ops_group at enqueue (no double-send with notify_on_failure), while non-routed
    #     global targets still enqueue ---
    run_id_2 = str(uuid4())
    db.data_task_defs["job-group-routed"] = {
        "enabled": True,
        "notify_enabled": True,
        "notify_storage_mode": "task_row",
        "notify_routes": [ops_group],
    }
    db.data_task_runs[run_id_2] = {"notify_status": "pending_dispatch"}
    db.ops_notify_targets = [ops_group, oncall_dm]

    enq_2 = await fr_mod.enqueue_failure_notice_in_tx(
        conn,
        subject_kind="data_task",
        subject_id=run_id_2,
        source_key="job-group-routed",
        recipient_user_id=admin_uid,
        failure_reason="exit_code_1",
        data_task_notify_enabled=True,
        data_task_notify_status="pending_dispatch",
    )
    assert enq_2 is not None
    assert enq_2["aggregate_status"] == "retrying"
    assert [db.targets[tid]["target"] for tid in enq_2["target_receipt_ids"]] == [oncall_dm]

    # When ops_group is the ONLY global target and is already in task_row notify_routes -> not_applicable
    run_id_2b = str(uuid4())
    db.data_task_runs[run_id_2b] = {"notify_status": "pending_dispatch"}
    db.ops_notify_targets = [ops_group]
    enq_2b = await fr_mod.enqueue_failure_notice_in_tx(
        conn,
        subject_kind="data_task",
        subject_id=run_id_2b,
        source_key="job-group-routed",
        recipient_user_id=admin_uid,
        failure_reason="exit_code_1",
        data_task_notify_enabled=True,
        data_task_notify_status="pending_dispatch",
    )
    assert enq_2b is not None
    assert enq_2b["aggregate_status"] == "not_applicable"
    assert enq_2b["target_receipt_ids"] == []

    # --- Case 3: Target NOT in task_row notify_routes enqueues; failed normal delivery does NOT
    #     cover it, while exact same-run status='sent' DOES cover it at claim time ---
    run_id_3 = str(uuid4())
    db.data_task_defs["job-normal-fails"] = {
        "enabled": True,
        "notify_enabled": True,
        "notify_storage_mode": "task_row",
        "notify_routes": ["feishu:chat:oc_example_other_group"],
    }
    db.data_task_runs[run_id_3] = {"notify_status": "pending_dispatch"}
    db.ops_notify_targets = [ops_group]

    enq_3 = await fr_mod.enqueue_failure_notice_in_tx(
        conn,
        subject_kind="data_task",
        subject_id=run_id_3,
        source_key="job-normal-fails",
        recipient_user_id=admin_uid,
        failure_reason="exit_code_1",
        data_task_notify_enabled=True,
        data_task_notify_status="pending_dispatch",
    )
    assert enq_3 is not None
    assert enq_3["aggregate_status"] == "retrying"
    assert len(enq_3["target_receipt_ids"]) == 1
    tr_3 = enq_3["target_receipt_ids"][0]
    assert db.targets[tr_3]["target"] == ops_group

    # Normal notify_on_failure delivery fails for ops_group
    db.notify_deliveries.append(
        {
            "execution_id": run_id_3,
            "channel": "feishu",
            "target": ops_group,
            "status": "failed",
        }
    )
    db.data_task_runs[run_id_3] = {"notify_status": "failed"}

    claimed_3 = await fr_mod.claim_due_failure_notice_targets(limit=5, conn=conn)
    tok_3 = next(r["claim_token"] for r in claimed_3 if r["target_receipt_id"] == tr_3)
    plan_3 = await claims_mod.authorize_failure_notice_plan(
        target_receipt_id=tr_3,
        claim_token=tok_3,
        conn=conn,
        now=db.now,
    )
    assert plan_3["authorized"] is True
    assert plan_3["target_kind"] == "group"
    claim_3 = await claims_mod.authorize_and_claim_failure_notice(
        target_receipt_id=tr_3,
        claim_token=tok_3,
        conn=conn,
        now=db.now,
    )
    assert claim_3["claim_status"] == "claimed"
    assert claim_3["target_address"] == "feishu:oc_example_ops_group"

    # Conversely, if normal delivery succeeded for ops_group (status='sent'), claim denies with covered_by_existing_delivery
    run_id_4 = str(uuid4())
    db.data_task_defs["job-normal-sent-later"] = {
        "enabled": True,
        "notify_enabled": True,
        "notify_storage_mode": "task_row",
        "notify_routes": ["feishu:chat:oc_example_other_group"],
    }
    db.data_task_runs[run_id_4] = {"notify_status": "pending_dispatch"}
    enq_4 = await fr_mod.enqueue_failure_notice_in_tx(
        conn,
        subject_kind="data_task",
        subject_id=run_id_4,
        source_key="job-normal-sent-later",
        recipient_user_id=admin_uid,
        failure_reason="exit_code_1",
        data_task_notify_enabled=True,
        data_task_notify_status="pending_dispatch",
    )
    assert enq_4 is not None and len(enq_4["target_receipt_ids"]) == 1
    tr_4 = enq_4["target_receipt_ids"][0]
    db.notify_deliveries.append(
        {
            "execution_id": run_id_4,
            "channel": "feishu",
            "target": ops_group,
            "status": "sent",
        }
    )
    db.data_task_runs[run_id_4] = {"notify_status": "dispatched"}
    claimed_4 = await fr_mod.claim_due_failure_notice_targets(limit=5, conn=conn)
    tok_4 = next(r["claim_token"] for r in claimed_4 if r["target_receipt_id"] == tr_4)
    plan_4 = await claims_mod.authorize_failure_notice_plan(
        target_receipt_id=tr_4,
        claim_token=tok_4,
        conn=conn,
        now=db.now,
    )
    assert plan_4["authorized"] is False
    assert plan_4["code"] == "covered_by_existing_delivery"


@pytest.mark.asyncio
async def test_data_task_weixin_ops_target_matches_active_account_by_ilink_user_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Global ops Weixin target claims via active ilink_user_id even when owned by another admin."""
    from src.dalton.database import weixin_multi_account as wx_db

    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "1")
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "test-enc-key-ops-wx-003")
    db = _InMemoryFailureNoticeDB(now=NOW)
    primary_admin = "admin-primary-wx"
    oncall_admin = "admin-oncall-wx"
    ilink_uid = "ilink_ops_oncall_99"
    db.add_identity(oncall_admin, "weixin", ilink_uid)
    db.ops_notify_targets = [f"weixin:user:{ilink_uid}"]
    db.data_task_defs["job-ops-wx"] = {"enabled": True, "notify_enabled": True}
    conn = db.make_conn()

    monkeypatch.setattr(
        wx_db,
        "resolve_weixin_account_context_token_in_tx",
        create_autospec(
            wx_db.resolve_weixin_account_context_token_in_tx,
            return_value=("ctx-tok-ops-1", 1, False),
        ),
    )

    enq = await fr_mod.enqueue_failure_notice_in_tx(
        conn,
        subject_kind="data_task",
        subject_id=str(uuid4()),
        source_key="job-ops-wx",
        recipient_user_id=primary_admin,
        failure_reason="exit_code_1",
        data_task_notify_enabled=True,
        data_task_notify_status="skipped",
    )
    assert enq is not None and len(enq["target_receipt_ids"]) == 1
    tr_id = enq["target_receipt_ids"][0]
    claimed = await fr_mod.claim_due_failure_notice_targets(limit=5, conn=conn)
    tok = next(r["claim_token"] for r in claimed if r["target_receipt_id"] == tr_id)

    plan = await claims_mod.authorize_failure_notice_plan(
        target_receipt_id=tr_id,
        claim_token=tok,
        conn=conn,
        now=db.now,
    )
    assert plan["authorized"] is True
    assert plan["platform"] == "weixin"
    assert plan["recipient_id"] == ilink_uid

    claim = await claims_mod.authorize_and_claim_failure_notice(
        target_receipt_id=tr_id,
        claim_token=tok,
        conn=conn,
        now=db.now,
    )
    assert claim["claim_status"] == "claimed"
    assert claim["weixin_context_token"] == "ctx-tok-ops-1"
    assert claim["recipient_id"] == ilink_uid


@pytest.mark.asyncio
async def test_data_task_r3_real_write_empty_filtered_empty_legacy_dm_claim_route_change_and_task_row_fallback(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Round 3 regressions for data tasks:
    1. Real write_ops_notify_targets([]) persists configured=True, targets=() -> silence + INFO.
    2. Global targets filtered empty by disabled channel capability -> WARNING + primary admin DM fallback.
    3. Pre-migration queued admin DM receipt (no targets_source) still claims to original admin DM after
       global ops settings switch to a group or fail to decrypt.
    4. Codex reproduction: normal notify sends only to A (dispatched), then task route is edited to B ->
       claim for B still succeeds (no false covered_by_existing_delivery).
    5. task_row group-only data task falling back to primary admin DM ignores task routes and resolves DM.
    """
    from src.dalton import ops_notify_targets as ops_mod

    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "1")
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "test-enc-key-r3-dt-all")
    db = _InMemoryFailureNoticeDB(now=NOW)
    admin_uid = "admin-r3-dt"
    admin_feishu_id = "ou_admin_r3_dt"
    admin_feishu_dm = f"feishu:user:{admin_feishu_id}"
    admin_discord_id = "888777666555444333"
    admin_discord_dm = f"discord:user:{admin_discord_id}"
    ops_group = "feishu:chat:oc_example_ops_group"
    recipient_a = "feishu:chat:oc_example_group_a"
    recipient_b = "feishu:chat:oc_example_group_b"

    db.add_identity(admin_uid, "feishu", admin_feishu_id)
    db.add_identity(admin_uid, "discord", admin_discord_id)
    conn = db.make_conn()

    # --- R3 #6: task_row group-only task with unconfigured global ops -> falls back to primary admin DM ---
    db.ops_notify_targets = None
    db.data_task_defs["job-task-row-group-only"] = {
        "enabled": True,
        "notify_enabled": True,
        "notify_storage_mode": "task_row",
        "notify_routes": [ops_group],
    }
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=fr_mod.__name__):
        enq_fb = await fr_mod.enqueue_failure_notice_in_tx(
            conn,
            subject_kind="data_task",
            subject_id=str(uuid4()),
            source_key="job-task-row-group-only",
            recipient_user_id=admin_uid,
            failure_reason="exit_code_1",
            data_task_notify_enabled=True,
            data_task_notify_status="skipped",
        )
    assert enq_fb is not None
    assert enq_fb["aggregate_status"] == "retrying"
    fb_targets = {db.targets[tid]["target"] for tid in enq_fb["target_receipt_ids"]}
    assert admin_feishu_dm in fb_targets
    assert admin_discord_dm in fb_targets
    assert ops_group not in fb_targets
    assert any(r.levelno >= logging.WARNING and "not configured" in r.message for r in caplog.records)

    # --- R3 #1: Real write_ops_notify_targets([]) -> read_ops_notify_targets configured=True -> silenced ---
    wres = await ops_mod.write_ops_notify_targets(
        [],
        expected_revision=0,
        actor_user_id=admin_uid,
        conn=conn,
        publish_change=False,
    )
    assert wres.changed is True and wres.configured is True and wres.targets == ()
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=fr_mod.__name__):
        enq_sil = await fr_mod.enqueue_failure_notice_in_tx(
            conn,
            subject_kind="data_task",
            subject_id=str(uuid4()),
            source_key="job-task-row-group-only",
            recipient_user_id=admin_uid,
            failure_reason="exit_code_2",
            data_task_notify_enabled=True,
            data_task_notify_status="skipped",
        )
    assert enq_sil is not None
    assert enq_sil["aggregate_status"] == "not_applicable"
    assert enq_sil["target_receipt_ids"] == []
    assert any("data_task_failure_notice_silenced_ops_targets_empty" in r.message for r in caplog.records)

    # --- R3 #2: Non-empty Feishu global ops target filtered empty by disabled Feishu capability ->
    #     WARNING + primary admin's Discord DM fallback ---
    db.ops_notify_targets = [ops_group]
    real_cap_enabled = fr_mod.is_channel_target_enabled
    monkeypatch.setattr(
        fr_mod,
        "is_channel_target_enabled",
        create_autospec(
            real_cap_enabled,
            side_effect=lambda tgt, **_kw: str(tgt).startswith("discord:"),
        ),
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=fr_mod.__name__):
        enq_cap = await fr_mod.enqueue_failure_notice_in_tx(
            conn,
            subject_kind="data_task",
            subject_id=str(uuid4()),
            source_key="job-task-row-group-only",
            recipient_user_id=admin_uid,
            failure_reason="exit_code_3",
            data_task_notify_enabled=True,
            data_task_notify_status="skipped",
        )
    assert enq_cap is not None
    assert enq_cap["aggregate_status"] == "retrying"
    assert [db.targets[tid]["target"] for tid in enq_cap["target_receipt_ids"]] == [admin_discord_dm]
    assert any(
        r.levelno >= logging.WARNING and "filtered out by disabled channel capabilities" in r.message
        for r in caplog.records
    )
    monkeypatch.setattr(fr_mod, "is_channel_target_enabled", real_cap_enabled)

    # --- R3 #3: Pre-migration queued DM receipt (no targets_source) delivers to original admin DM
    #     even after global ops settings point only to a group and even if global decrypt fails ---
    db.ops_notify_targets = [ops_group]
    db.data_task_defs["job-legacy-dm"] = {"enabled": True, "notify_enabled": True}
    enq_leg = await fr_mod.enqueue_failure_notice_in_tx(
        conn,
        subject_kind="data_task",
        subject_id=str(uuid4()),
        source_key="job-legacy-dm",
        recipient_user_id=admin_uid,
        failure_reason="exit_code_1",
        targets=[admin_feishu_dm],
        data_task_notify_enabled=True,
        data_task_notify_status="skipped",
    )
    assert enq_leg is not None and len(enq_leg["target_receipt_ids"]) == 1
    leg_tr_id = enq_leg["target_receipt_ids"][0]
    # Simulate pre-migration payload with no targets_source key
    db.targets[leg_tr_id]["payload_json"].pop("targets_source", None)
    leg_claimed = await fr_mod.claim_due_failure_notice_targets(limit=10, conn=conn)
    leg_tok = next(r["claim_token"] for r in leg_claimed if r["target_receipt_id"] == leg_tr_id)

    db.ops_notify_fail_decrypt = True
    leg_plan = await claims_mod.authorize_failure_notice_plan(
        target_receipt_id=leg_tr_id,
        claim_token=leg_tok,
        conn=conn,
        now=db.now,
    )
    assert leg_plan["authorized"] is True
    assert leg_plan["requested_target"] == admin_feishu_dm
    leg_claim = await claims_mod.authorize_and_claim_failure_notice(
        target_receipt_id=leg_tr_id,
        claim_token=leg_tok,
        conn=conn,
        now=db.now,
    )
    assert leg_claim["claim_status"] == "claimed"
    db.ops_notify_fail_decrypt = False

    # --- R3 #5 (Codex reproduction): B enqueued, normal notify sends only to A (dispatched),
    #     then task route is edited to B -> claim for B must STILL succeed! ---
    run_id_codex = str(uuid4())
    db.data_task_defs["job-codex-repro"] = {
        "enabled": True,
        "notify_enabled": True,
        "notify_storage_mode": "task_row",
        "notify_routes": [recipient_a],
    }
    db.data_task_runs[run_id_codex] = {"notify_status": "pending_dispatch"}
    db.ops_notify_targets = [recipient_b]
    enq_b = await fr_mod.enqueue_failure_notice_in_tx(
        conn,
        subject_kind="data_task",
        subject_id=run_id_codex,
        source_key="job-codex-repro",
        recipient_user_id=admin_uid,
        failure_reason="exit_code_1",
        data_task_notify_enabled=True,
        data_task_notify_status="pending_dispatch",
    )
    assert enq_b is not None and len(enq_b["target_receipt_ids"]) == 1
    b_tr_id = enq_b["target_receipt_ids"][0]
    assert db.targets[b_tr_id]["target"] == recipient_b

    # Normal notification delivers ONLY to A -> run becomes dispatched
    db.notify_deliveries.append(
        {
            "execution_id": run_id_codex,
            "channel": "feishu",
            "target": recipient_a,
            "status": "sent",
        }
    )
    db.data_task_runs[run_id_codex] = {"notify_status": "dispatched"}
    # Now operator edits task route to B before B's failure receipt is claimed
    db.data_task_defs["job-codex-repro"]["notify_routes"] = [recipient_b]

    b_claimed = await fr_mod.claim_due_failure_notice_targets(limit=10, conn=conn)
    b_tok = next(r["claim_token"] for r in b_claimed if r["target_receipt_id"] == b_tr_id)
    b_plan = await claims_mod.authorize_failure_notice_plan(
        target_receipt_id=b_tr_id,
        claim_token=b_tok,
        conn=conn,
        now=db.now,
    )
    assert b_plan["authorized"] is True
    assert b_plan["requested_target"] == recipient_b
    b_claim = await claims_mod.authorize_and_claim_failure_notice(
        target_receipt_id=b_tr_id,
        claim_token=b_tok,
        conn=conn,
        now=db.now,
    )
    assert b_claim["claim_status"] == "claimed"



# ---------------------------------------------------------------------------
# final_failure_alert (manifest, on by default): ops alert, at most once per task per day
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_declared_final_failure_alert_goes_to_ops_targets_once_per_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A task with its own push off and ``final_failure_alert`` on alerts the ops targets once
    per day; the claim authorizes it; without ops targets nothing is sent."""
    monkeypatch.setenv("DALTON_FAILURE_NOTICE_ENABLED", "1")
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "test-enc-key-final-failure-001")
    monkeypatch.setattr(
        claims_mod,
        "final_failure_alert_enabled",
        create_autospec(
            claims_mod.final_failure_alert_enabled,
            side_effect=lambda job_key: job_key == "job-declared",
        ),
    )
    db = _InMemoryFailureNoticeDB(now=NOW)
    admin_uid = "admin-primary-1"
    db.add_identity(admin_uid, "feishu", "ou_admin_final")
    ops_group = "feishu:chat:oc_example_ops_group"
    db.ops_notify_targets = [ops_group]
    db.ops_notify_revision = 1
    db.data_task_defs["job-declared"] = {"enabled": True, "notify_enabled": False}
    conn = db.make_conn()

    async def _enqueue(job_key: str, day: str) -> dict[str, Any] | None:
        return await fr_mod.enqueue_failure_notice_in_tx(
            conn,
            subject_kind="data_task",
            subject_id=str(uuid4()),
            source_key=job_key,
            recipient_user_id=admin_uid,
            failure_reason="exit_code_1",
            dedup_window_key=f"final_failure_day:{day}",
            metadata={"job_key": job_key, "run_date": day, "view_hint": "运行记录"},
            data_task_notify_enabled=False,
            data_task_notify_status="skipped",
            data_task_ops_only=True,
        )

    # 1. Final failure -> one notice to the ops group only.
    first = await _enqueue("job-declared", "2026-11-27")
    assert first is not None and first["aggregate_status"] == "retrying"
    assert [db.targets[t]["target"] for t in first["target_receipt_ids"]] == [ops_group]
    text = db.targets[first["target_receipt_ids"][0]]["payload_json"]
    text = (json.loads(text) if isinstance(text, str) else text)["text"]
    assert "日期：2026-11-27" in text and "查看：运行记录" in text

    claimed_rows = await fr_mod.claim_due_failure_notice_targets(limit=5, conn=conn)
    row = next(r for r in claimed_rows if r["target"] == ops_group)
    plan = await claims_mod.authorize_failure_notice_plan(
        target_receipt_id=row["target_receipt_id"],
        claim_token=row["claim_token"],
        conn=conn,
        now=db.now,
    )
    assert plan["authorized"] is True

    # 2. Another failed run the same day -> suppressed, no new targets.
    again = await _enqueue("job-declared", "2026-11-27")
    assert again is not None and again["suppressed"] is True
    assert again["target_receipt_ids"] == []

    # 3. The next day alerts again.
    next_day = await _enqueue("job-declared", "2026-11-28")
    assert next_day is not None and len(next_day["target_receipt_ids"]) == 1

    # 3b. A group receipt without the persisted ops source falls back to the task's push
    # switch (off here), so the claim is denied.
    nd_tr_id = next_day["target_receipt_ids"][0]
    db.targets[nd_tr_id]["payload_json"].pop("targets_source", None)
    nd_rows = await fr_mod.claim_due_failure_notice_targets(limit=5, conn=conn)
    nd_row = next(r for r in nd_rows if r["target_receipt_id"] == nd_tr_id)
    nd_plan = await claims_mod.authorize_failure_notice_plan(
        target_receipt_id=nd_tr_id,
        claim_token=nd_row["claim_token"],
        conn=conn,
        now=db.now,
    )
    assert nd_plan["authorized"] is False
    assert nd_plan["code"] == "task_notify_disabled"

    # 4. No ops targets configured -> not sent, no fallback to the admin's DM.
    db.ops_notify_targets = None
    db.data_task_defs["job-declared-2"] = {"enabled": True, "notify_enabled": False}
    no_targets = await _enqueue("job-declared-2", "2026-11-27")
    assert no_targets is not None
    assert no_targets["aggregate_status"] == "not_applicable"
    assert no_targets["target_receipt_ids"] == []


def _final_failure_finalize_fixture(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    retry_crons: list[str],
    final_failure_alert: bool | None = None,
) -> tuple[Any, list[dict[str, Any]], Any]:
    from src.dalton.data_jobs import container_runner as cr_mod
    from src.dalton.data_jobs import manifest as manifest_mod
    from src.dalton.data_jobs import scheduler as sched_mod

    enq_calls: list[dict[str, Any]] = []

    async def _fake_enq(conn: Any, **kwargs: Any) -> dict[str, Any]:
        enq_calls.append(kwargs)
        return {"notice_id": str(uuid4()), "aggregate_status": "retrying"}

    monkeypatch.setattr(
        fr_mod,
        "enqueue_failure_notice_in_tx",
        create_autospec(fr_mod.enqueue_failure_notice_in_tx, side_effect=_fake_enq),
    )
    monkeypatch.setattr(
        fr_mod,
        "bump_failure_notice_recovery_epoch_in_tx",
        create_autospec(fr_mod.bump_failure_notice_recovery_epoch_in_tx, return_value=1),
    )
    monkeypatch.setattr(
        fr_mod,
        "wake_failure_notice_dispatcher",
        create_autospec(fr_mod.wake_failure_notice_dispatcher, return_value=None),
    )
    monkeypatch.setattr(
        sched_mod,
        "check_scheduler_lock",
        create_autospec(sched_mod.check_scheduler_lock, return_value=None),
    )
    monkeypatch.setattr(
        sched_mod,
        "freeze_task_run_artifacts",
        create_autospec(sched_mod.freeze_task_run_artifacts, return_value=None),
    )
    # ``None`` leaves the field out, so the entry takes the manifest default.
    extra = {} if final_failure_alert is None else {"final_failure_alert": final_failure_alert}
    entry = manifest_mod.DataTaskManifestEntry(
        task_code="TX1",
        job_key="job-declared",
        title="declared",
        batch_no=1,
        cron="0 6 * * *",
        timezone="Asia/Shanghai",
        source_lag_retry_crons=retry_crons,
        command="true",
        command_argv=["true"],
        **extra,
    )
    fake_manifest = manifest_mod.DataTaskManifest(tasks=[entry])
    monkeypatch.setattr(
        sched_mod,
        "load_data_task_manifest",
        create_autospec(manifest_mod.load_data_task_manifest, return_value=fake_manifest),
    )

    conn = create_autospec(psycopg.AsyncConnection, instance=True)

    @asynccontextmanager
    async def _tx():
        yield

    @asynccontextmanager
    async def _cur(*_a: Any, **_kw: Any):
        cur = create_autospec(psycopg.AsyncCursor, instance=True)
        cur.rowcount = 1
        cur.fetchone.return_value = {"consecutive_failures": 1}
        yield cur

    conn.transaction.side_effect = _tx
    conn.cursor.side_effect = _cur
    paths = cr_mod.DataTaskPathMap(host_var_dir=tmp_path, backend_var_dir=tmp_path)

    async def _finalize(*, ok: bool, details: dict[str, Any] | None = None) -> None:
        from src.dalton.data_jobs import evaluators as eval_mod

        slot = datetime.now(timezone.utc)
        claimed = sched_mod.ClaimedTaskRun(
            run_id=str(uuid4()),
            job_key="job-declared",
            generation=1,
            runner="container",
            command_argv=["true"],
            workdir="/tmp",
            timeout_seconds=300,
            no_output_timeout_seconds=120,
            required_secrets=[],
            notify_enabled=False,
            scheduled_slot_utc=slot,
            deadline_utc=slot + timedelta(minutes=10),
            timezone="Asia/Shanghai",
            is_trial=False,
            trigger_source="cron",
        )
        await sched_mod.finalize_task_run(
            conn,
            lock_conn=create_autospec(psycopg.AsyncConnection, instance=True),
            docker_client=None,
            claimed=claimed,
            container_id=None,
            outcome=cr_mod.ContainerInspectionOutcome(
                container_id=None,
                running=False,
                exit_code=0 if ok else 1,
                oom_killed=False,
                log_tail="",
            ),
            evaluation=eval_mod.TaskEvaluationResult(
                ok=ok,
                status="succeeded" if ok else "failed",
                failure_reason=None if ok else "exit_code_1",
                details=details or {},
            ),
            path_map=paths,
        )

    return _finalize, enq_calls, sched_mod


@pytest.mark.asyncio
async def test_finalize_default_task_failure_enqueues_ops_only_daily_alert(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A task that does not mention ``final_failure_alert`` alerts by default."""
    finalize, enq_calls, _ = _final_failure_finalize_fixture(monkeypatch, tmp_path, retry_crons=[])

    await finalize(ok=True)
    assert enq_calls == []

    await finalize(ok=False)
    assert len(enq_calls) == 1
    call = enq_calls[0]
    assert call["data_task_ops_only"] is True
    assert call["dedup_window_key"].startswith("final_failure_day:")
    assert call["metadata"]["run_date"] == call["dedup_window_key"].split(":", 1)[1]
    assert call["metadata"]["view_hint"]


@pytest.mark.asyncio
async def test_finalize_waits_for_same_day_source_lag_retry_before_alerting(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    finalize, enq_calls, sched_mod = _final_failure_finalize_fixture(
        monkeypatch, tmp_path, retry_crons=["30 18 * * *"]
    )
    monkeypatch.setattr(
        sched_mod,
        "compute_remaining_source_lag_retry_slots_utc",
        create_autospec(
            sched_mod.compute_remaining_source_lag_retry_slots_utc,
            return_value=[datetime.now(timezone.utc) + timedelta(hours=1)],
        ),
    )
    await finalize(ok=False, details={"source_lag_only": True})
    assert enq_calls == []

    await finalize(ok=False, details={"source_lag_only": False})
    assert len(enq_calls) == 1


@pytest.mark.asyncio
async def test_finalize_task_declaring_final_failure_alert_off_sends_no_ops_alert(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """``final_failure_alert: false`` keeps the old path: with the task's own push off the
    notice is recorded as not applicable and nothing is sent."""
    finalize, enq_calls, _ = _final_failure_finalize_fixture(
        monkeypatch, tmp_path, retry_crons=[], final_failure_alert=False
    )
    await finalize(ok=False)
    assert len(enq_calls) == 1
    call = enq_calls[0]
    assert call["data_task_ops_only"] is False
    assert call["dedup_window_key"] is None
    assert call["data_task_notify_enabled"] is False
    # With these arguments enqueue records "not_applicable" and sends nothing
    # (step 1 of test_data_task_enqueue_and_claim_respect_push_settings_and_exclude_notify_on_failure).
