"""Unit tests for CH-1 Phase 1:
- Two backend colleague-sharing fixes (`handoff_liveness.py` & `channel_settings.py`);
- Internal persistence endpoints `I-1` ~ `I-9` (§1.4);
- Web frontend channel management endpoints (§1.5).

All test doubles are constructed with `unittest.mock.create_autospec`.
"""

from __future__ import annotations

import asyncio
import copy
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec
from uuid import UUID, uuid4, uuid5

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import psycopg
import pytest

from ptc_agent.agent.backends.db_json_route import UserDataValidationError
from ptc_agent.core.sandbox.livefs_mount import CallContext
from src.dalton import sharing as dalton_sharing
from src.dalton.app import channels_router as ch_router_mod
from src.dalton.app.router import router as dalton_router
from src.dalton.database import channel_gateway as cg_db
from src.dalton.database import weixin_multi_account as wx_db
from src.dalton.database.channel_gateway import (
    DALTON_CHANNEL_NAMESPACE,
    hash_bind_code,
)
from src.server.database import pool as db_pool
from src.server.database import workspace as workspace_db
from src.server.database.home_workspace import get_home_workspace_id
from src.server.database.runs import handoff_liveness
from src.server.services import channel_settings as cs_mod
from src.server.utils.api import get_current_user_id
from src.tools.messaging import tools as messaging_tools

SERVICE_TOKEN = "s" * 40


def _make_fake_db_from_handler(handler: Any) -> tuple[Any, Any]:
    """Build a `create_autospec`-backed `get_db_connection` context manager from an async SQL handler."""
    cursor = create_autospec(psycopg.AsyncCursor, instance=True)
    state: dict[str, Any] = {"rows": [], "idx": 0}

    async def _execute(sql: str, params: Any = None) -> None:
        res = await handler(sql, params)
        owner = getattr(handler, "__self__", None)
        if owner is not None and getattr(owner, "last_rowcount", None) is not None:
            cursor.rowcount = owner.last_rowcount
            owner.last_rowcount = None
        if res is None:
            state["rows"] = []
        elif isinstance(res, list):
            state["rows"] = list(res)
        else:
            state["rows"] = [res]
        state["idx"] = 0
        # A rejected context-token insert reports integer rowcount 0. The
        # caller then re-reads the stored seq. Other statements leave the
        # autospec rowcount unset.
        if "INSERT INTO dalton_channel_weixin_context_tokens" in " ".join(str(sql).split()):
            cursor.rowcount = len(state["rows"])

    async def _fetchone() -> Any:
        rows = state["rows"]
        idx = state["idx"]
        if idx < len(rows):
            state["idx"] = idx + 1
            return rows[idx]
        return None

    async def _fetchall() -> list[Any]:
        rows = state["rows"][state["idx"] :]
        state["idx"] = len(state["rows"])
        return list(rows)

    cursor.execute.side_effect = _execute
    cursor.fetchone.side_effect = _fetchone
    cursor.fetchall.side_effect = _fetchall

    conn = create_autospec(psycopg.AsyncConnection, instance=True)

    @asynccontextmanager
    async def _cursor_cm(*args: Any, **kwargs: Any):
        yield cursor

    @asynccontextmanager
    async def _tx_cm(*args: Any, **kwargs: Any):
        yield

    conn.cursor.side_effect = _cursor_cm
    conn.transaction.side_effect = _tx_cm

    @asynccontextmanager
    async def _get_db_conn(existing_conn: Any = None):
        yield existing_conn or conn

    mocked_get_db = create_autospec(
        db_pool.get_db_connection, side_effect=_get_db_conn
    )
    return mocked_get_db, cursor


class InMemoryChannelStore:
    """In-memory relational state backing SQL queries in unit tests via `create_autospec` cursor."""

    def __init__(self) -> None:
        self.identities: dict[tuple[str, str], dict[str, Any]] = {}
        self.bind_codes: dict[str, dict[str, Any]] = {}
        self.user_settings: dict[str, dict[str, Any]] = {}
        self.chat_bindings: dict[tuple[str, str], dict[str, Any]] = {}
        self.session_generations: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.thread_watches: dict[str, dict[str, Any]] = {}
        self.inbound_events: dict[tuple[str, str], dict[str, Any]] = {}
        self.background_runs: dict[str, dict[str, Any]] = {}
        self.deliveries: dict[str, dict[str, Any]] = {}
        self.last_rowcount: int | None = None
        self.automation_runs: dict[str, dict[str, Any]] = {}
        self.weixin_state: dict[str, Any] | None = None
        self.weixin_context_tokens: dict[tuple[str, int, str], dict[str, Any]] = {}
        self.workspaces: dict[str, dict[str, Any]] = {}
        self.automations: dict[str, dict[str, Any]] = {}
        self.conversation_threads: dict[str, dict[str, Any]] = {}
        self.hook_outbox: dict[str, dict[str, Any]] = {}
        self.conversation_responses: dict[str, dict[str, Any]] = {}
        self.conversation_queries: list[dict[str, Any]] = []
        self.advisory_locks: list[str] = []
        self.current_time: datetime | None = None
        self.gateway_lease: dict[str, Any] | None = {
            "singleton_id": 1,
            "instance_id": "test-gw-1",
            "epoch": 1,
            "expires_at": datetime.now(timezone.utc) + timedelta(hours=1),
            "updated_at": datetime.now(timezone.utc),
        }
        self.weixin_config: dict[str, Any] = {
            "singleton_id": 1,
            "enabled": True,
            "allow_external": None,
            "accounts_revision": 1,
            "updated_at": datetime.now(timezone.utc),
        }
        self.weixin_accounts: dict[str, dict[str, Any]] = {}
        self.weixin_account_tokens: dict[tuple[str, int, str], dict[str, Any]] = {}
        self.weixin_login_sessions: dict[str, dict[str, Any]] = {}
        self.weixin_audit_logs: list[dict[str, Any]] = []

    async def handle_sql(self, sql: str, params: Any) -> Any:
        norm = " ".join(sql.split())
        now = self.current_time or datetime.now(timezone.utc)

        if "SELECT clock_timestamp() AS db_now" in norm:
            return [{"db_now": now}]

        if "pg_advisory_xact_lock" in norm:
            if params:
                self.advisory_locks.append(str(params[0]))
            return [{"pg_advisory_xact_lock": None}]

        # Gateway lease
        if "FROM dalton_channel_gateway_lease" in norm and "SELECT" in norm:
            if not self.gateway_lease:
                return []
            row = dict(self.gateway_lease)
            row["db_now"] = now
            return [row]

        # Weixin config
        if "INSERT INTO dalton_channel_weixin_config" in norm:
            return []
        if "FROM dalton_channel_weixin_config" in norm and "SELECT" in norm:
            return [dict(self.weixin_config)]
        if "UPDATE dalton_channel_weixin_config" in norm:
            self.weixin_config["accounts_revision"] += 1
            self.weixin_config["updated_at"] = now
            return [{"accounts_revision": self.weixin_config["accounts_revision"]}]

        # Weixin multi-account tables (lightweight support for shared channel_gateway tests)
        if "FROM dalton_channel_weixin_accounts" in norm and "SELECT" in norm:
            if "COUNT(*)" in norm:
                exclude_uid = str(params[0]) if params else ""
                cnt = sum(
                    1
                    for a in self.weixin_accounts.values()
                    if a.get("status") in ("active", "pending_verification")
                    and a.get("user_id") != exclude_uid
                )
                return [{"cnt": cnt}]
            rows = list(self.weixin_accounts.values())
            if "WHERE user_id = %s" in norm and params:
                uid = str(params[0])
                rows = [r for r in rows if r.get("user_id") == uid]
            elif "WHERE account_id = %s" in norm and params:
                aid = str(params[0])
                rows = [r for r in rows if str(r.get("account_id")) == aid]
            elif "WHERE ilink_user_id = %s" in norm and params:
                puid = str(params[0])
                rows = [r for r in rows if r.get("ilink_user_id") == puid]
            elif "WHERE ilink_bot_id = %s" in norm and params:
                bid = str(params[0])
                rows = [r for r in rows if r.get("ilink_bot_id") == bid]
            if "status = 'active'" in norm:
                rows = [r for r in rows if r.get("status") == "active"]
            out_rows = []
            for r in rows:
                d = dict(r)
                if "ilink_user_id AS platform_user_id" in norm:
                    d["platform_user_id"] = d.get("ilink_user_id")
                out_rows.append(d)
            return out_rows

        if "FROM dalton_channel_weixin_account_tokens" in norm and "SELECT" in norm:
            return []
        if "INSERT INTO dalton_channel_weixin_account_tokens" in norm:
            return [{"token_version": 1, "seq": 1}]

        if "FROM dalton_channel_weixin_login_sessions" in norm and "SELECT" in norm:
            if "WHERE session_key = %s" in norm and params:
                s = self.weixin_login_sessions.get(str(params[0]))
                if not s:
                    return []
                d = dict(s)
                d["db_now"] = now
                return [d]
            return []
        if "UPDATE dalton_channel_weixin_login_sessions" in norm:
            if "SET status = 'superseded'" in norm and params:
                uid = str(params[0])
                for s in self.weixin_login_sessions.values():
                    if s.get("user_id") == uid and s.get("status") in (
                        "starting",
                        "wait",
                        "scaned",
                        "verify_code",
                    ):
                        s["status"] = "superseded"
            return []
        if "INSERT INTO dalton_channel_weixin_login_sessions" in norm:
            skey, uid, target_aid, exp_gen, base_u = params
            row = {
                "session_key": str(skey),
                "user_id": str(uid),
                "target_account_id": str(target_aid) if target_aid else None,
                "login_version": 1,
                "expected_bot_generation": exp_gen,
                "status": "starting",
                "redirect_base_url": str(base_u),
                "expires_at": now + timedelta(seconds=60),
                "created_at": now,
                "updated_at": now,
            }
            self.weixin_login_sessions[str(skey)] = row
            return [dict(row)]

        if "INSERT INTO dalton_channel_weixin_audit_logs" in norm:
            self.weixin_audit_logs.append({"params": params})
            return []

        # Workspaces lookup
        if "FROM workspaces WHERE workspace_id = ANY(%s::uuid[])" in norm:
            wanted = {str(w) for w in (params[0] or [])}
            rows = []
            for wid, ws in self.workspaces.items():
                if wid in wanted and ws.get("status") != "deleted":
                    rows.append({"workspace_id": wid, "name": ws.get("name")})
            return rows

        if "FROM workspaces WHERE workspace_id = %s" in norm:
            ws_id = str(params[0])
            ws = self.workspaces.get(ws_id)
            if ws and ws.get("status") != "deleted":
                return [dict(ws)]
            return []

        if "FROM automations WHERE deleted_at IS NULL AND metadata ? 'report_profile'" in norm:
            rows = []
            for aid, row in sorted(self.automations.items(), key=lambda kv: (str(kv[1].get("name") or ""), kv[0])):
                if row.get("deleted_at") is not None:
                    continue
                meta = row.get("metadata")
                if not isinstance(meta, dict) or "report_profile" not in meta:
                    continue
                rows.append(
                    {
                        "automation_id": aid,
                        "name": row.get("name"),
                        "metadata": meta,
                    }
                )
            return rows

        if "FROM automations WHERE deleted_at IS NULL AND delivery_config ? 'methods'" in norm:
            rows = []
            for aid, row in sorted(self.automations.items(), key=lambda kv: (str(kv[1].get("name") or ""), kv[0])):
                if row.get("deleted_at") is not None:
                    continue
                dc = row.get("delivery_config")
                if not isinstance(dc, dict) or "methods" not in dc:
                    continue
                rows.append(
                    {
                        "automation_id": aid,
                        "user_id": row.get("user_id"),
                        "workspace_id": row.get("workspace_id"),
                        "name": row.get("name"),
                        "delivery_config": dc,
                    }
                )
            return rows

        if "FROM conversation_threads WHERE conversation_thread_id = %s" in norm:
            tid = str(params[0])
            th = self.conversation_threads.get(tid)
            return [dict(th)] if th else []

        # Inbound events insert (I-1 message or I-3 command)
        if "INSERT INTO dalton_channel_inbound_events" in norm:
            if "event_kind, command_request, command_result" in norm:
                (
                    plat,
                    mid,
                    req_k,
                    ctype,
                    caddr,
                    scope,
                    uid,
                    ws_id,
                    ext_tid,
                    sess_gen,
                    tid,
                    rid,
                    st,
                    raw_p_arg,
                    cmd_req_arg,
                    cmd_res_arg,
                    eff_st,
                    reply_pend,
                ) = params
                plat_s = str(plat)
                mid_s = str(mid)
                key = (plat_s, mid_s)
                raw_p = raw_p_arg.obj if hasattr(raw_p_arg, "obj") else raw_p_arg
                cmd_req = cmd_req_arg.obj if hasattr(cmd_req_arg, "obj") else cmd_req_arg
                cmd_res = cmd_res_arg.obj if hasattr(cmd_res_arg, "obj") else cmd_res_arg
                existing = self.inbound_events.get(key)
                row = {
                    "platform": plat_s,
                    "message_id": mid_s,
                    "request_key": UUID(str(req_k)),
                    "retry_request_key": (existing or {}).get("retry_request_key"),
                    "resubmitted_request_key": (existing or {}).get("resubmitted_request_key"),
                    "steered_into_run_id": (existing or {}).get("steered_into_run_id"),
                    "dalton_user_id": str(uid) if uid is not None else (existing or {}).get("dalton_user_id"),
                    "chat_type": str(ctype),
                    "chat_address": str(caddr),
                    "thread_scope_key": str(scope),
                    "external_thread_id": str(ext_tid) if ext_tid is not None else (existing or {}).get("external_thread_id"),
                    "session_generation": int(sess_gen) if sess_gen is not None else (existing or {}).get("session_generation"),
                    "workspace_id": UUID(str(ws_id)) if ws_id is not None else (existing or {}).get("workspace_id"),
                    "thread_id": UUID(str(tid)) if tid is not None else (existing or {}).get("thread_id"),
                    "run_id": str(rid) if rid is not None else (existing or {}).get("run_id"),
                    "turn_index": (existing or {}).get("turn_index"),
                    "status": str(st),
                    "fallback_pending": False,
                    "sent_to_current_count": (existing or {}).get("sent_to_current_count", 0),
                    "raw_payload": dict(raw_p or {}),
                    "uploaded_attachments": (existing or {}).get("uploaded_attachments"),
                    "event_kind": "command",
                    "command_request": dict(cmd_req or {}),
                    "command_result": dict(cmd_res or {}),
                    "command_effect_status": str(eff_st),
                    "command_reply_pending": bool(reply_pend),
                    "pending_interrupt_snapshot": (existing or {}).get("pending_interrupt_snapshot"),
                    "created_at": (existing or {}).get("created_at") or now,
                    "updated_at": now,
                }
                self.inbound_events[key] = row
                return [dict(row)]

            if "VALUES ('weixin', %s" in norm:
                mid = str(params[0])
                req_k = str(params[1])
                ctype = str(params[2])
                caddr = str(params[3])
                scope = str(params[4])
                raw_p = params[5].obj if len(params) > 5 and hasattr(params[5], "obj") else (params[5] if len(params) > 5 else {})
                plat = "weixin"
            else:
                plat, mid, req_k, ctype, caddr, scope, raw_p = (
                    str(params[0]),
                    str(params[1]),
                    str(params[2]),
                    str(params[3]),
                    str(params[4]),
                    str(params[5]),
                    params[6].obj if hasattr(params[6], "obj") else params[6],
                )
            key = (plat, mid)
            if key in self.inbound_events:
                return []
            row = {
                "platform": plat,
                "message_id": mid,
                "request_key": UUID(req_k),
                "retry_request_key": None,
                "resubmitted_request_key": None,
                "steered_into_run_id": None,
                "dalton_user_id": None,
                "chat_type": ctype,
                "chat_address": caddr,
                "thread_scope_key": scope,
                "external_thread_id": None,
                "session_generation": None,
                "workspace_id": None,
                "thread_id": None,
                "run_id": None,
                "turn_index": None,
                "status": "pending",
                "fallback_pending": False,
                "sent_to_current_count": 0,
                "raw_payload": dict(raw_p),
                "uploaded_attachments": None,
                "event_kind": "message",
                "command_request": None,
                "command_result": None,
                "command_effect_status": "done",
                "command_reply_pending": False,
                "pending_interrupt_snapshot": None,
                "created_at": now,
                "updated_at": now,
            }
            self.inbound_events[key] = row
            return [dict(row)]

        if (
            "FROM dalton_channel_inbound_events WHERE platform = %s AND message_id = %s"
            in norm
            and "SELECT" in norm
        ):
            key = (str(params[0]), str(params[1]))
            row = self.inbound_events.get(key)
            return [dict(row)] if row else []

        if (
            "SELECT consumed_bind_result FROM dalton_channel_inbound_events WHERE platform = %s AND message_id = %s"
            in norm
        ):
            key = (str(params[0]), str(params[1]))
            row = self.inbound_events.get(key)
            return [{"consumed_bind_result": row.get("consumed_bind_result")}] if row else []

        if (
            "AS inbound_context_token" in norm
            and "FROM dalton_channel_inbound_events" in norm
        ):
            mid, plat = str(params[1]), str(params[2])
            row = self.inbound_events.get((plat, mid))
            if not row:
                return []
            payload = row.get("raw_payload") or {}
            return [
                {
                    "raw_payload": dict(payload) if isinstance(payload, dict) else payload,
                    "weixin_context_seq": row.get("weixin_context_seq"),
                    "weixin_context_bot_id": row.get("weixin_context_bot_id"),
                    "weixin_context_bot_generation": row.get(
                        "weixin_context_bot_generation"
                    ),
                    "inbound_context_token": row.get("encrypted_weixin_context_token"),
                }
            ]

        if (
            "FROM dalton_channel_inbound_events WHERE platform = 'weixin' AND message_id = %s"
            in norm
        ):
            if len(params) == 1:
                row = self.inbound_events.get(("weixin", str(params[0])))
                return [dict(row)] if row else []
            _enc_key, mid, bot_id, bot_gen = (
                str(params[0]),
                str(params[1]),
                str(params[2]),
                int(params[3]),
            )
            row = self.inbound_events.get(("weixin", mid))
            if (
                row
                and row.get("encrypted_weixin_context_token")
                and row.get("weixin_context_bot_id") == bot_id
                and int(row.get("weixin_context_bot_generation") or 0) == bot_gen
            ):
                payload = row.get("raw_payload") or {}
                return [
                    {
                        "context_token": row["encrypted_weixin_context_token"],
                        "seq": int(row.get("weixin_context_seq") or 0),
                        "raw_payload": dict(payload) if isinstance(payload, dict) else payload,
                    }
                ]
            return []

        if "SELECT thread_id FROM dalton_channel_inbound_events WHERE platform = %s AND dalton_user_id = %s AND external_thread_id = %s" in norm:
            plat, uid, ext_tid = str(params[0]), str(params[1]), str(params[2])
            for r in reversed(list(self.inbound_events.values())):
                if (
                    r.get("platform") == plat
                    and r.get("dalton_user_id") == uid
                    and r.get("external_thread_id") == ext_tid
                    and r.get("thread_id") is not None
                ):
                    return [{"thread_id": r["thread_id"]}]
            return []

        if (
            "SELECT" in norm
            and "FROM dalton_channel_inbound_events WHERE run_id = %s" in norm
            and "COALESCE(MAX(" not in norm
        ):
            rid = str(params[0])
            only_fb = "fallback_pending = TRUE" in norm
            return [
                dict(r)
                for _, r in sorted(self.inbound_events.items())
                if r.get("run_id") == rid and (not only_fb or r.get("fallback_pending"))
            ]

        if "SELECT run_id FROM dalton_channel_inbound_events WHERE thread_id = %s AND status IN" in norm:
            tid = str(params[0])
            for r in reversed(list(self.inbound_events.values())):
                if (
                    str(r.get("thread_id") or "") == tid
                    and r.get("status") in ("accepted", "streaming", "dispatched")
                    and r.get("run_id") is not None
                ):
                    return [{"run_id": r["run_id"]}]
            return []

        if (
            "UPDATE dalton_channel_inbound_events SET command_effect_status = 'done'" in norm
            and "WHERE event_kind = 'command' AND command_effect_status = 'pending_cancel' AND run_id IS NULL" in norm
        ):
            for r in self.inbound_events.values():
                if (
                    r.get("event_kind") == "command"
                    and r.get("command_effect_status") == "pending_cancel"
                    and r.get("run_id") is None
                ):
                    r["command_effect_status"] = "done"
                    r["updated_at"] = now
            return []

        if "UPDATE dalton_channel_inbound_events" in norm and "WHERE platform = %s AND message_id = %s" in norm:
            plat = str(params[-2])
            mid = str(params[-1])
            row = self.inbound_events.get((plat, mid))
            if not row:
                return []
            if "SET sent_to_current_count = sent_to_current_count + 1" in norm:
                row["sent_to_current_count"] = int(row.get("sent_to_current_count") or 0) + 1
                row["updated_at"] = now
                return [{"sent_to_current_count": row["sent_to_current_count"]}]
            if "SET status = 'ignored', raw_payload = %s" in norm:
                row["status"] = "ignored"
                val = params[0].obj if hasattr(params[0], "obj") else params[0]
                row["raw_payload"] = dict(val)
            elif "SET encrypted_weixin_context_token = pgp_sym_encrypt(%s, %s)" in norm:
                row["encrypted_weixin_context_token"] = str(params[0])
                row["weixin_context_bot_id"] = str(params[2])
                row["weixin_context_bot_generation"] = int(params[3])
                row["weixin_context_seq"] = int(params[4])
            elif "SET consumed_bind_result = %s" in norm:
                val = params[0].obj if hasattr(params[0], "obj") else params[0]
                row["consumed_bind_result"] = dict(val)
                if params[1] is not None:
                    row["dalton_user_id"] = str(params[1])
                request_val = params[2].obj if hasattr(params[2], "obj") else params[2]
                result_val = params[3].obj if hasattr(params[3], "obj") else params[3]
                row["command_request"] = (
                    dict(request_val) if isinstance(request_val, dict) else request_val
                )
                row["command_result"] = (
                    dict(result_val) if isinstance(result_val, dict) else result_val
                )
                row["command_effect_status"] = "done"
                row["command_reply_pending"] = True
            elif "SET status = 'ignored', command_effect_status = 'done', command_reply_pending = FALSE" in norm:
                row["status"] = "ignored"
                row["command_effect_status"] = "done"
                row["command_reply_pending"] = False
            elif "SET command_result = %s, updated_at = NOW()" in norm:
                val = params[0].obj if hasattr(params[0], "obj") else params[0]
                row["command_result"] = dict(val)
            elif "SET command_effect_status = 'done', updated_at = NOW()" in norm and len(params) == 2:
                row["command_effect_status"] = "done"
            elif "SET status = 'ignored'" in norm and len(params) == 2:
                row["status"] = "ignored"
            elif "SET dalton_user_id = %s, status = 'ignored'" in norm:
                row["dalton_user_id"] = str(params[0])
                row["status"] = "ignored"
            elif "SET dalton_user_id = %s, workspace_id = %s, external_thread_id = %s" in norm:
                row["dalton_user_id"] = str(params[0])
                row["workspace_id"] = UUID(str(params[1]))
                row["external_thread_id"] = str(params[2])
                if "session_generation = %s" in norm:
                    row["session_generation"] = (
                        int(params[3]) if params[3] is not None else None
                    )
                    p_snap = (
                        params[4].obj if hasattr(params[4], "obj") else params[4]
                    )
                    row["pending_interrupt_snapshot"] = p_snap
                    val = params[5].obj if hasattr(params[5], "obj") else params[5]
                    row["raw_payload"] = dict(val)
                elif len(params) >= 6:
                    val = params[3].obj if hasattr(params[3], "obj") else params[3]
                    row["raw_payload"] = dict(val)
            elif "SET resubmitted_request_key = %s, status = 'pending_resubmit'" in norm:
                row["resubmitted_request_key"] = UUID(str(params[0]))
                row["status"] = "pending_resubmit"
                row["fallback_pending"] = False
                row["raw_payload"] = (
                    params[1].obj if hasattr(params[1], "obj") else params[1]
                )
            elif "SET status = 'completed', fallback_pending = FALSE, raw_payload = %s" in norm:
                row["status"] = "completed"
                row["fallback_pending"] = False
                row["raw_payload"] = (
                    params[0].obj if hasattr(params[0], "obj") else params[0]
                )
            elif "SET status = %s, fallback_pending = FALSE, raw_payload = %s" in norm:
                row["status"] = str(params[0])
                row["fallback_pending"] = False
                row["raw_payload"] = (
                    params[1].obj if hasattr(params[1], "obj") else params[1]
                )
            else:
                # Generic inbound/progress update
                p_idx = 0
                if "status = %s" in norm:
                    row["status"] = str(params[p_idx])
                    p_idx += 1
                if "thread_id = %s" in norm:
                    row["thread_id"] = UUID(str(params[p_idx])) if params[p_idx] else None
                    p_idx += 1
                if "run_id = %s" in norm:
                    row["run_id"] = str(params[p_idx]) if params[p_idx] else None
                    p_idx += 1
                if "turn_index = %s" in norm:
                    row["turn_index"] = int(params[p_idx])
                    p_idx += 1
                if "request_key = %s" in norm:
                    row["request_key"] = UUID(str(params[p_idx]))
                    p_idx += 1
                if "retry_request_key = %s" in norm:
                    row["retry_request_key"] = UUID(str(params[p_idx]))
                    p_idx += 1
                if "resubmitted_request_key = %s" in norm:
                    row["resubmitted_request_key"] = UUID(str(params[p_idx]))
                    p_idx += 1
                if "steered_into_run_id = %s" in norm:
                    row["steered_into_run_id"] = str(params[p_idx])
                    p_idx += 1
                if "fallback_pending = %s" in norm:
                    row["fallback_pending"] = bool(params[p_idx])
                    p_idx += 1
                if "uploaded_attachments = %s" in norm:
                    val = params[p_idx].obj if hasattr(params[p_idx], "obj") else params[p_idx]
                    row["uploaded_attachments"] = val
                    p_idx += 1
                if "command_effect_status = %s" in norm:
                    row["command_effect_status"] = str(params[p_idx])
                    p_idx += 1
                if "command_reply_pending = %s" in norm:
                    row["command_reply_pending"] = bool(params[p_idx])
                    p_idx += 1
                if "command_result = %s" in norm:
                    val = params[p_idx].obj if hasattr(params[p_idx], "obj") else params[p_idx]
                    row["command_result"] = dict(val)
                    p_idx += 1
                if "raw_payload = %s" in norm:
                    val = params[p_idx].obj if hasattr(params[p_idx], "obj") else params[p_idx]
                    row["raw_payload"] = dict(val)
                    p_idx += 1
                elif "raw_payload = COALESCE(raw_payload, '{}'::jsonb) || %s" in norm:
                    val = params[p_idx].obj if hasattr(params[p_idx], "obj") else params[p_idx]
                    row["raw_payload"] = {**(row.get("raw_payload") or {}), **dict(val)}
                    p_idx += 1
            row["updated_at"] = now
            return [dict(row)]

        # Weixin context tokens (d032)
        if (
            "protocol_seq_high" in norm
            and "SELECT seq, seq_source" in norm
            and "FROM dalton_channel_weixin_context_tokens" in norm
        ):
            key = (str(params[0]), int(params[1]), str(params[2]))
            row = self.weixin_context_tokens.get(key)
            if not row:
                return []
            return [
                {
                    "seq": row["seq"],
                    "seq_source": row.get("seq_source") or "protocol",
                    "protocol_seq_high": int(row.get("protocol_seq_high") or 0),
                    "platform_time_high": int(row.get("platform_time_high") or 0),
                }
            ]

        if "SELECT seq, seq_source FROM dalton_channel_weixin_context_tokens" in norm:
            key = (str(params[0]), int(params[1]), str(params[2]))
            row = self.weixin_context_tokens.get(key)
            if not row:
                return []
            return [
                {
                    "seq": row["seq"],
                    "seq_source": row.get("seq_source") or "protocol",
                }
            ]

        if "INSERT INTO dalton_channel_weixin_context_tokens" in norm:
            bot_id, bot_gen, puid, ctok, _enc_key, seq_val, seq_source = (
                str(params[0]),
                int(params[1]),
                str(params[2]),
                str(params[3]),
                str(params[4]),
                int(params[5]),
                str(params[6]),
            )
            protocol_high = int(params[7]) if len(params) > 7 else 0
            platform_high = int(params[8]) if len(params) > 8 else 0
            key = (bot_id, bot_gen, puid)
            prev = self.weixin_context_tokens.get(key)
            prev_seq = int(prev.get("seq") or 0) if prev is not None else 0
            prev_source = (
                str(prev.get("seq_source") or "") if prev is not None else ""
            )
            prev_protocol_high = int(prev.get("protocol_seq_high") or 0) if prev else 0
            prev_platform_high = int(prev.get("platform_time_high") or 0) if prev else 0
            if prev_source == "protocol":
                prev_protocol_high = max(prev_protocol_high, prev_seq)
            elif prev_source == "platform_time":
                prev_platform_high = max(prev_platform_high, prev_seq)
            if prev is not None and not cg_db._context_order_supersedes(
                seq_source,
                seq_val,
                prev_source,
                prev_seq,
                protocol_high=prev_protocol_high,
                platform_time_high=prev_platform_high,
            ):
                return []
            stored_seq = seq_val
            if prev is not None and seq_source == "receive":
                stored_seq = prev_seq + 1 if prev_source == "receive" else 1
            stored_protocol = max(
                prev_protocol_high,
                protocol_high,
                stored_seq if seq_source == "protocol" else 0,
            )
            stored_platform = max(
                prev_platform_high,
                platform_high,
                stored_seq if seq_source == "platform_time" else 0,
            )
            self.weixin_context_tokens[key] = {
                "ilink_bot_id": bot_id,
                "bot_generation": bot_gen,
                "platform_user_id": puid,
                "encrypted_context_token": ctok,
                "seq": stored_seq,
                "seq_source": seq_source,
                "protocol_seq_high": stored_protocol,
                "platform_time_high": stored_platform,
                "updated_at": now,
            }
            if "RETURNING" in norm:
                return [{"seq": stored_seq, "seq_source": seq_source}]
            return []

        if "FROM dalton_channel_weixin_context_tokens WHERE ilink_bot_id = %s" in norm:
            _enc_key, bot_id, bot_gen, puid = (
                str(params[0]),
                str(params[1]),
                int(params[2]),
                str(params[3]),
            )
            row = self.weixin_context_tokens.get((bot_id, bot_gen, puid))
            if row and row.get("encrypted_context_token"):
                return [
                    {
                        "context_token": row["encrypted_context_token"],
                        "seq": int(row.get("seq") or 0),
                        "seq_source": row.get("seq_source") or "protocol",
                    }
                ]
            return []

        if "DELETE FROM dalton_channel_weixin_context_tokens" in norm:
            # Confirm / bot switch deletes only previous and current bot ids,
            # keeping the row (cleaned_bot_id, new_bot_gen). Unbind deletes
            # one platform user. Other bots stay. See channel_gateway.py.
            if "ilink_bot_id = ANY" in norm and "NOT (ilink_bot_id" in norm:
                bots_to_clear = {str(bot) for bot in (params[0] or [])}
                cleaned_bot_id = str(params[1])
                new_bot_gen = int(params[2])
                for key in list(self.weixin_context_tokens.keys()):
                    bot_id, bot_gen, _puid = key
                    if bot_id in bots_to_clear and not (
                        bot_id == cleaned_bot_id and bot_gen == new_bot_gen
                    ):
                        del self.weixin_context_tokens[key]
                return []
            if "platform_user_id = %s" in norm:
                platform_user_id = str(params[0])
                for key in list(self.weixin_context_tokens.keys()):
                    if key[2] == platform_user_id:
                        del self.weixin_context_tokens[key]
                return []
            return []

        # Identities
        if "SELECT * FROM dalton_channel_identities WHERE platform = %s AND platform_user_id = %s" in norm:
            plat, puid = str(params[0]), str(params[1])
            for row in self.identities.values():
                if row["platform"] == plat and row["platform_user_id"] == puid:
                    return [dict(row)]
            return []

        if "SELECT user_id FROM dalton_channel_identities WHERE platform = %s AND platform_user_id = %s" in norm:
            plat, puid = str(params[0]), str(params[1])
            for row in self.identities.values():
                if row["platform"] == plat and row["platform_user_id"] == puid:
                    return [{"user_id": row["user_id"]}]
            return []

        if "SELECT * FROM dalton_channel_identities WHERE user_id = %s AND platform = %s" in norm:
            uid, plat = str(params[0]), str(params[1])
            row = self.identities.get((uid, plat))
            return [dict(row)] if row else []

        if "SELECT platform_user_id FROM dalton_channel_identities WHERE user_id = %s AND platform = %s" in norm:
            uid, plat = str(params[0]), str(params[1])
            row = self.identities.get((uid, plat))
            return [{"platform_user_id": row["platform_user_id"]}] if row else []

        if "AS has_inbound" in norm and "FROM dalton_channel_inbound_events" in norm:
            plat, addr, puid = (
                str(params[0]),
                str(params[1]),
                str(params[2]),
            )
            ex = any(
                r["platform"] == plat
                and r["chat_address"] == addr
                and (r.get("raw_payload") or {}).get("platform_user_id") == puid
                for r in self.inbound_events.values()
            )
            return [{"has_inbound": ex}]

        if (
            "FROM dalton_channel_identities WHERE platform = 'weixin' AND platform_user_id = %s AND weixin_context_bot_id = %s"
            in norm
        ):
            _enc_key, puid, bot_id, bot_gen = (
                str(params[0]),
                str(params[1]),
                str(params[2]),
                int(params[3]),
            )
            for row in self.identities.values():
                if (
                    row["platform"] == "weixin"
                    and row["platform_user_id"] == puid
                    and row.get("weixin_context_bot_id") == bot_id
                    and int(row.get("weixin_context_bot_generation") or 0) == bot_gen
                    and (row.get("encrypted_weixin_context_token") or row.get("weixin_context_token"))
                ):
                    return [
                        {
                            "context_token": row.get("encrypted_weixin_context_token")
                            or row.get("weixin_context_token"),
                            "seq": int(row.get("weixin_context_seq") or 0),
                            "seq_source": row.get("weixin_context_seq_source") or "",
                        }
                    ]
            return []

        if "SELECT weixin_context_token FROM dalton_channel_identities WHERE user_id = %s AND platform = %s" in norm:
            uid, plat = str(params[0]), str(params[1])
            row = self.identities.get((uid, plat))
            return [{"weixin_context_token": row.get("weixin_context_token")}] if row else []

        if "FROM dalton_channel_identities WHERE user_id = %s" in norm and "SELECT" in norm:
            uid = str(params[-1])
            out_rows = []
            for (u, _), r in self.identities.items():
                if u == uid:
                    copy_r = dict(r)
                    if copy_r.get("encrypted_weixin_context_token") and not copy_r.get("weixin_context_token"):
                        copy_r["weixin_context_token"] = copy_r["encrypted_weixin_context_token"]
                    out_rows.append(copy_r)
            return out_rows

        if "UPDATE dalton_channel_identities SET weixin_context_token = %s" in norm:
            tok, row_id = str(params[0]), str(params[1])
            for row in self.identities.values():
                if str(row["id"]) == row_id:
                    row["weixin_context_token"] = tok
                    row["updated_at"] = now
            return []

        if (
            "UPDATE dalton_channel_identities SET weixin_context_token = NULL, encrypted_weixin_context_token = pgp_sym_encrypt"
            in norm
        ):
            tok, _enc_key, bot_id, bot_gen, seq_val, seq_source, puid = (
                str(params[0]),
                str(params[1]),
                str(params[2]),
                int(params[3]),
                int(params[4]),
                str(params[5]),
                str(params[6]),
            )
            for row in self.identities.values():
                if row["platform"] == "weixin" and row["platform_user_id"] == puid:
                    existing_seq = int(row.get("weixin_context_seq") or 0)
                    existing_source = str(row.get("weixin_context_seq_source") or "")
                    if (
                        row.get("weixin_context_bot_id") != bot_id
                        or int(row.get("weixin_context_bot_generation") or 0) != bot_gen
                        or cg_db._context_order_supersedes(
                            seq_source, seq_val, existing_source, existing_seq
                        )
                    ):
                        row["weixin_context_token"] = tok
                        row["encrypted_weixin_context_token"] = tok
                        row["weixin_context_bot_id"] = bot_id
                        row["weixin_context_bot_generation"] = bot_gen
                        row["weixin_context_seq"] = seq_val
                        row["weixin_context_seq_source"] = seq_source
                        row["updated_at"] = now
            return []

        if (
            "UPDATE dalton_channel_identities SET weixin_context_token = NULL, encrypted_weixin_context_token = NULL"
            in norm
        ):
            # params: (bots_to_clear, owner). Clear this owner's Weixin identity
            # and identities bound to the previous/current bot only.
            bots_to_clear = {str(bot) for bot in (params[0] or [])}
            owner_user_id = str(params[1])
            for row in self.identities.values():
                if row.get("platform") != "weixin":
                    continue
                context_bot_id = row.get("weixin_context_bot_id")
                matches_bot = (
                    context_bot_id is not None and str(context_bot_id) in bots_to_clear
                )
                matches_owner = str(row.get("user_id") or "") == owner_user_id
                if not matches_bot and not matches_owner:
                    continue
                row["weixin_context_token"] = None
                row["encrypted_weixin_context_token"] = None
                row["weixin_context_bot_id"] = None
                row["weixin_context_bot_generation"] = None
                row["weixin_context_seq"] = 0
                row["weixin_context_seq_source"] = ""
                row["weixin_context_updated_at"] = None
                row["updated_at"] = now
            return []

        if "DELETE FROM dalton_channel_identities WHERE platform = %s AND platform_user_id = %s AND user_id != %s" in norm:
            plat, puid, uid = str(params[0]), str(params[1]), str(params[2])
            removed = []
            for k in list(self.identities.keys()):
                r = self.identities[k]
                if r["platform"] == plat and r["platform_user_id"] == puid and r["user_id"] != uid:
                    removed.append({"user_id": r["user_id"]})
                    del self.identities[k]
            return removed

        if "DELETE FROM dalton_channel_identities WHERE user_id = %s AND platform = %s" in norm:
            uid, plat = str(params[0]), str(params[1])
            r = self.identities.pop((uid, plat), None)
            return [{"platform_user_id": r["platform_user_id"]}] if r else []

        if "INSERT INTO dalton_channel_identities" in norm:
            uid, plat, puid, uname, tkey = (
                str(params[0]),
                str(params[1]),
                str(params[2]),
                params[3],
                params[4],
            )
            existing = self.identities.get((uid, plat))
            if "pgp_sym_encrypt" in norm:
                wtok = str(params[5])
                w_bot_id = str(params[7])
                w_bot_gen = int(params[8])
                w_seq = int(params[9])
                w_source = str(params[10]) if len(params) > 10 else "protocol"
            elif len(params) >= 6:
                wtok = params[5]
                w_bot_id = (existing or {}).get("weixin_context_bot_id")
                w_bot_gen = (existing or {}).get("weixin_context_bot_generation")
                w_seq = int((existing or {}).get("weixin_context_seq") or 0)
                w_source = str((existing or {}).get("weixin_context_seq_source") or "")
            else:
                wtok = None
                w_bot_id = None
                w_bot_gen = None
                w_seq = 0
                w_source = ""
            row = {
                "id": existing["id"] if existing else uuid4(),
                "user_id": uid,
                "platform": plat,
                "platform_user_id": puid,
                "platform_username": uname or (existing or {}).get("platform_username"),
                "platform_tenant_key": tkey or (existing or {}).get("platform_tenant_key"),
                "weixin_context_token": wtok,
                "encrypted_weixin_context_token": wtok,
                "weixin_context_bot_id": w_bot_id,
                "weixin_context_bot_generation": w_bot_gen,
                "weixin_context_seq": w_seq,
                "weixin_context_seq_source": w_source,
                "created_at": existing["created_at"] if existing else now,
                "updated_at": now,
            }
            self.identities[(uid, plat)] = row
            return [dict(row)]

        # Bind codes
        if "UPDATE dalton_channel_bind_codes SET used_at = NOW(), revoked_reason = 'superseded'" in norm:
            uid, plat = str(params[0]), str(params[1])
            for r in self.bind_codes.values():
                if r["user_id"] == uid and r["platform"] == plat and r["used_at"] is None:
                    r["used_at"] = now
                    r["revoked_reason"] = "superseded"
            return []

        if "INSERT INTO dalton_channel_bind_codes" in norm:
            chash, uid, plat, exp = (
                str(params[0]),
                str(params[1]),
                str(params[2]),
                params[3],
            )
            self.bind_codes[chash] = {
                "code_hash": chash,
                "user_id": uid,
                "platform": plat,
                "expires_at": exp,
                "used_at": None,
                "revoked_reason": None,
                "created_at": now,
            }
            return []

        if "UPDATE dalton_channel_bind_codes SET used_at = NOW(), revoked_reason = 'sent_in_group'" in norm:
            chash = str(params[0])
            r = self.bind_codes.get(chash)
            if r and r["used_at"] is None:
                r["used_at"] = now
                r["revoked_reason"] = "sent_in_group"
            return []

        if "FROM dalton_channel_bind_codes WHERE code_hash = %s" in norm and "SELECT" in norm:
            chash = str(params[0])
            r = self.bind_codes.get(chash)
            return [dict(r)] if r else []

        if "UPDATE dalton_channel_bind_codes SET used_at = NOW() WHERE code_hash = %s" in norm:
            chash = str(params[0])
            r = self.bind_codes.get(chash)
            if r:
                r["used_at"] = now
            return []

        # Session generations
        if "INSERT INTO dalton_channel_session_generations" in norm:
            plat, scope, uid = str(params[0]), str(params[1]), str(params[2])
            key = (plat, scope, uid)
            if "ON CONFLICT (platform, scope_key, dalton_user_id) DO NOTHING" in norm:
                if key not in self.session_generations:
                    has_init = "selection_initialized_at" in norm
                    self.session_generations[key] = {
                        "platform": plat,
                        "scope_key": scope,
                        "dalton_user_id": uid,
                        "generation": 1,
                        "override_workspace_id": None,
                        "pending_interrupt": None,
                        "selection_initialized_at": now if has_init else None,
                        "last_conversation_activity_at": now if has_init else None,
                        "updated_at": now,
                    }
                    return [{"platform": plat}] if "RETURNING" in norm else []
                return []
            if "override_workspace_id, pending_interrupt, updated_at" in norm:
                ov_ws = params[3]
                if key not in self.session_generations:
                    self.session_generations[key] = {
                        "platform": plat,
                        "scope_key": scope,
                        "dalton_user_id": uid,
                        "generation": 2,
                        "override_workspace_id": ov_ws,
                        "pending_interrupt": None,
                        "selection_initialized_at": now,
                        "last_conversation_activity_at": now,
                        "updated_at": now,
                    }
                else:
                    self.session_generations[key]["generation"] += 1
                    self.session_generations[key]["override_workspace_id"] = ov_ws
                    self.session_generations[key]["pending_interrupt"] = None
                    self.session_generations[key]["selection_initialized_at"] = (
                        self.session_generations[key].get("selection_initialized_at") or now
                    )
                    self.session_generations[key]["last_conversation_activity_at"] = now
                    self.session_generations[key]["updated_at"] = now
                return [{"generation": self.session_generations[key]["generation"]}]
            if "pending_interrupt = EXCLUDED.pending_interrupt" in norm:
                p_int = params[3].obj if hasattr(params[3], "obj") else params[3]
                if key not in self.session_generations:
                    self.session_generations[key] = {
                        "platform": plat,
                        "scope_key": scope,
                        "dalton_user_id": uid,
                        "generation": 1,
                        "override_workspace_id": None,
                        "pending_interrupt": p_int,
                        "selection_initialized_at": None,
                        "last_conversation_activity_at": None,
                        "updated_at": now,
                    }
                else:
                    self.session_generations[key]["pending_interrupt"] = p_int
                    self.session_generations[key]["updated_at"] = now
                return []
            # cmd == 'new'
            if key not in self.session_generations:
                self.session_generations[key] = {
                    "platform": plat,
                    "scope_key": scope,
                    "dalton_user_id": uid,
                    "generation": 2,
                    "override_workspace_id": None,
                    "pending_interrupt": None,
                    "selection_initialized_at": now,
                    "last_conversation_activity_at": now,
                    "updated_at": now,
                }
            else:
                self.session_generations[key]["generation"] += 1
                self.session_generations[key]["pending_interrupt"] = None
                self.session_generations[key]["selection_initialized_at"] = (
                    self.session_generations[key].get("selection_initialized_at") or now
                )
                self.session_generations[key]["last_conversation_activity_at"] = now
                self.session_generations[key]["updated_at"] = now
            return [{"generation": self.session_generations[key]["generation"]}]

        if "UPDATE dalton_channel_session_generations SET generation = generation + 1" in norm:
            if "WHERE platform = %s AND dalton_user_id = %s" in norm:
                plat, uid = str(params[0]), str(params[1])
                updated = []
                for (p, s, u), row in self.session_generations.items():
                    if p == plat and u == uid:
                        row["generation"] += 1
                        row["override_workspace_id"] = None
                        row["pending_interrupt"] = None
                        row["selection_initialized_at"] = now
                        row["last_conversation_activity_at"] = (
                            now if "last_conversation_activity_at = NOW()" in norm else None
                        )
                        row["updated_at"] = now
                        updated.append({"scope_key": s, "generation": row["generation"]})
                return updated
            if "scope_key = 'chat:' || %s" in norm:
                plat, cid = str(params[0]), str(params[1])
                prefix = f"chat:{cid}:thread:"
                exact = f"chat:{cid}"
                updated = []
                for (p, s, u), row in self.session_generations.items():
                    if p == plat and (s == exact or s.startswith(prefix)):
                        row["generation"] += 1
                        row["pending_interrupt"] = None
                        row["updated_at"] = now
                        updated.append(
                            {
                                "scope_key": s,
                                "dalton_user_id": u,
                                "generation": row["generation"],
                            }
                        )
                return updated

        if "UPDATE dalton_channel_session_generations SET generation = %s" in norm:
            plat = str(params[-3])
            scope = str(params[-2])
            uid = str(params[-1])
            key = (plat, scope, uid)
            row = self.session_generations.get(key)
            if not row:
                return []
            row["generation"] = int(params[0])
            row["override_workspace_id"] = params[1]
            if "pending_interrupt = NULL" in norm:
                row["pending_interrupt"] = None
                init_ts = params[2]
                act_ts = params[3]
                upd_ts = params[4]
            else:
                p_int = params[2].obj if hasattr(params[2], "obj") else params[2]
                row["pending_interrupt"] = p_int
                init_ts = params[3]
                act_ts = params[4]
                upd_ts = params[5]
            if row.get("selection_initialized_at") is None:
                row["selection_initialized_at"] = init_ts
            row["last_conversation_activity_at"] = act_ts
            row["updated_at"] = upd_ts
            return []

        if "UPDATE dalton_channel_session_generations SET last_conversation_activity_at = %s" in norm:
            act_ts = params[0]
            upd_ts = params[1]
            plat = str(params[2])
            scope = str(params[3])
            uid = str(params[4])
            gen_expected = int(params[5]) if len(params) >= 6 else None
            row = self.session_generations.get((plat, scope, uid))
            if row:
                if gen_expected is None or int(row.get("generation") or 0) == gen_expected:
                    if (
                        "selection_initialized_at IS NOT NULL" not in norm
                        or row.get("selection_initialized_at") is not None
                    ):
                        row["last_conversation_activity_at"] = act_ts
                        row["updated_at"] = upd_ts
            return []

        if "UPDATE dalton_channel_session_generations SET pending_interrupt = %s" in norm:
            p_int = params[0].obj if hasattr(params[0], "obj") else params[0]
            plat = str(params[1])
            scope = str(params[2])
            uid = str(params[3])
            row = self.session_generations.get((plat, scope, uid))
            if row:
                row["pending_interrupt"] = p_int
                row["updated_at"] = now
            return []

        if "FROM dalton_channel_session_generations WHERE platform = %s AND scope_key = %s AND dalton_user_id = %s" in norm:
            key = (str(params[0]), str(params[1]), str(params[2]))
            row = self.session_generations.get(key)
            return [dict(row)] if row else []

        # User settings
        if "FROM dalton_channel_user_settings WHERE user_id = %s" in norm:
            uid = str(params[0])
            row = self.user_settings.get(uid)
            return [dict(row)] if row else []

        if "INSERT INTO dalton_channel_user_settings" in norm:
            if "'v1'" in norm:
                uid = str(params[0])
                apps = params[1].obj if hasattr(params[1], "obj") else params[1]
                ver = "v1"
            else:
                uid = str(params[0])
                ver = str(params[1])
                apps = params[2].obj if hasattr(params[2], "obj") else params[2]
            self.user_settings[uid] = {
                "user_id": uid,
                "version": ver,
                "apps": dict(apps),
                "updated_at": now,
            }
            return []

        if "UPDATE dalton_channel_user_settings SET version = %s, apps = %s" in norm:
            ver = str(params[0])
            apps = params[1].obj if hasattr(params[1], "obj") else params[1]
            uid = str(params[2])
            self.user_settings[uid] = {
                "user_id": uid,
                "version": ver,
                "apps": dict(apps),
                "updated_at": now,
            }
            return []

        # Chat bindings
        if "FROM dalton_channel_user_settings WHERE user_id <> %s" in norm:
            excl_uid = str(params[0])
            plat = str(params[1])
            target_addr = str(params[3])
            found = False
            for uid_k, row in self.user_settings.items():
                if uid_k == excl_uid:
                    continue
                apps_obj = row.get("apps") or {}
                plat_obj = apps_obj.get(plat) if isinstance(apps_obj, dict) else None
                chats_obj = plat_obj.get("chats") if isinstance(plat_obj, dict) else None
                if isinstance(chats_obj, dict) and target_addr in chats_obj:
                    found = True
                    break
            return [{"has_other_ref": found}]

        if "DELETE FROM dalton_channel_chat_bindings WHERE platform = %s AND chat_address = %s" in norm:
            self.chat_bindings.pop((str(params[0]), str(params[1])), None)
            return []

        if "FROM dalton_channel_chat_bindings WHERE platform = %s AND chat_address = %s" in norm:
            key = (str(params[0]), str(params[1]))
            row = self.chat_bindings.get(key)
            return [dict(row)] if row else []

        if "FROM dalton_channel_chat_bindings ORDER BY updated_at DESC" in norm:
            return [dict(r) for r in self.chat_bindings.values()]

        if "INSERT INTO dalton_channel_chat_bindings" in norm:
            plat, addr, cname, ws_id, bound_by = (
                str(params[0]),
                str(params[1]),
                params[2],
                params[3],
                str(params[4]),
            )
            prev = self.chat_bindings.get((plat, addr))
            self.chat_bindings[(plat, addr)] = {
                "platform": plat,
                "chat_address": addr,
                "chat_name": cname or (prev or {}).get("chat_name"),
                "workspace_id": ws_id,
                "bound_by_user_id": bound_by,
                "updated_at": now,
            }
            return []

        # Thread watches
        if "UPDATE dalton_channel_thread_watches SET watch_active = FALSE" in norm:
            uid, plat = str(params[0]), str(params[1])
            for r in self.thread_watches.values():
                if r["dalton_user_id"] == uid and r["platform"] == plat:
                    r["watch_active"] = False
                    r["updated_at"] = now
            return []

        if "INSERT INTO dalton_channel_thread_watches" in norm:
            tid, uid, plat, addr, scope, gen, last_turn, active = (
                str(params[0]),
                str(params[1]),
                str(params[2]),
                str(params[3]),
                str(params[4]),
                int(params[5]),
                int(params[6]),
                bool(params[7]),
            )
            prev = self.thread_watches.get(tid)
            if (
                prev is not None
                and "WHERE dalton_channel_thread_watches.platform = EXCLUDED.platform" in norm
                and str(prev.get("platform") or "").strip().lower() != plat.lower()
            ):
                return []
            if len(params) >= 9:
                p_int_arg = params[8]
                p_int = p_int_arg.obj if hasattr(p_int_arg, "obj") else p_int_arg
            else:
                p_int = (prev or {}).get("pending_interrupt")
            prev_scope = str((prev or {}).get("scope_key") or "")
            prev_gen = int((prev or {}).get("generation") or 0)
            eff_scope = (
                prev_scope
                if prev
                and (
                    scope == ""
                    or (
                        scope == addr
                        and prev_scope != ""
                        and prev_scope != addr
                    )
                )
                else scope
            )
            eff_gen = prev_gen if (prev and gen <= 0 and prev_gen > 0) else gen
            self.thread_watches[tid] = {
                "thread_id": UUID(tid),
                "dalton_user_id": uid,
                "platform": plat,
                "target_address": addr,
                "scope_key": eff_scope,
                "generation": eff_gen,
                "last_seen_turn_index": max(
                    last_turn, int((prev or {}).get("last_seen_turn_index") or 0)
                ),
                "watch_active": active,
                "pending_interrupt": p_int,
                "created_at": (prev or {}).get("created_at") or now,
                "updated_at": now,
            }
            return [{"platform": plat}] if "RETURNING platform" in norm else []

        if "UPDATE dalton_channel_thread_watches SET pending_interrupt = %s" in norm:
            p_int = params[0].obj if hasattr(params[0], "obj") else params[0]
            tid = str(params[1])
            if tid in self.thread_watches:
                self.thread_watches[tid]["pending_interrupt"] = p_int
                self.thread_watches[tid]["updated_at"] = now
            return []

        if "UPDATE dalton_channel_thread_watches SET last_seen_turn_index = %s" in norm:
            max_t, tid = int(params[0]), str(params[1])
            if tid in self.thread_watches:
                self.thread_watches[tid]["last_seen_turn_index"] = max_t
            return []

        if "FROM dalton_channel_thread_watches" in norm and "SELECT" in norm:
            if "WHERE watch_active = TRUE AND weixin_account_id IS NOT NULL" in norm:
                excluded = {str(x) for x in (params[0] or [])} if params else set()
                matches = [
                    {"?column?": 1}
                    for r in self.thread_watches.values()
                    if r.get("watch_active")
                    and r.get("weixin_account_id") is not None
                    and str(r.get("weixin_account_id")) not in excluded
                ]
                return matches[:1]
            if "WHERE thread_id = %s AND weixin_account_id IS NOT NULL" in norm:
                tid = str(params[0])
                excluded = {str(x) for x in (params[1] or [])} if len(params) > 1 else set()
                r = self.thread_watches.get(tid)
                if (
                    r
                    and r.get("weixin_account_id") is not None
                    and str(r.get("weixin_account_id")) not in excluded
                ):
                    return [{"?column?": 1}]
                return []
            if "WHERE thread_id = %s" in norm:
                tid = str(params[0])
                r = self.thread_watches.get(tid)
                return [{**r, "thread_scope_key": r.get("scope_key")}] if r else []
            if "WHERE (%s::uuid IS NULL AND watch_active = TRUE) OR thread_id = %s" in norm:
                tid = str(params[0]) if params[0] else None
                if tid:
                    r = self.thread_watches.get(tid)
                    return [{**r, "thread_scope_key": r.get("scope_key")}] if r else []
                return [
                    {**r, "thread_scope_key": r.get("scope_key")}
                    for r in self.thread_watches.values()
                    if r.get("watch_active")
                ]
            return [
                {**r, "thread_scope_key": r.get("scope_key")}
                for r in self.thread_watches.values()
                if r.get("watch_active")
            ]

        # Background runs
        if "INSERT INTO dalton_channel_background_runs" in norm:
            if "ON CONFLICT (run_id) DO NOTHING" in norm:
                rid, tid, uid, plat, addr, tidx = (
                    str(params[0]),
                    str(params[1]),
                    str(params[2]),
                    str(params[3]),
                    str(params[4]),
                    int(params[5]),
                )
                if rid not in self.background_runs:
                    self.background_runs[rid] = {
                        "run_id": rid,
                        "thread_id": UUID(tid),
                        "dalton_user_id": uid,
                        "platform": plat,
                        "target_address": addr,
                        "turn_index": tidx,
                        "status": "streaming",
                        "fallback_pending": True,
                        "sent_to_current_count": 0,
                        "created_at": now,
                        "updated_at": now,
                    }
                return []
            rid, tid, uid, plat, addr, tidx, st, fb = (
                str(params[0]),
                str(params[1]),
                str(params[2]),
                str(params[3]),
                str(params[4]),
                params[5],
                str(params[6]),
                bool(params[7]),
            )
            prev = self.background_runs.get(rid)
            if (
                prev is not None
                and "WHERE dalton_channel_background_runs.platform = EXCLUDED.platform" in norm
                and str(prev.get("platform") or "").strip().lower() != plat.lower()
            ):
                return []
            self.background_runs[rid] = {
                "run_id": rid,
                "thread_id": UUID(tid),
                "dalton_user_id": uid,
                "platform": plat,
                "target_address": addr,
                "turn_index": tidx if tidx is not None else (prev or {}).get("turn_index"),
                "status": st,
                "fallback_pending": fb,
                "sent_to_current_count": (prev or {}).get("sent_to_current_count", 0),
                "created_at": (prev or {}).get("created_at") or now,
                "updated_at": now,
            }
            return [{"platform": plat}] if "RETURNING platform" in norm else []

        if (
            "FROM dalton_channel_background_runs" in norm
            and "SELECT" in norm
            and "SELECT COALESCE(MAX(sent_to_current_count)" not in norm
        ):
            if "WHERE thread_id = %s AND status IN ('running', 'streaming')" in norm:
                tid = str(params[0])
                for r in reversed(list(self.background_runs.values())):
                    if (
                        str(r.get("thread_id") or "") == tid
                        and r.get("status") in ("running", "streaming")
                        and r.get("run_id") is not None
                    ):
                        return [{"run_id": r["run_id"]}]
                return []
            if "WHERE thread_id = %s AND fallback_pending = TRUE" in norm:
                tid = str(params[0])
                return [
                    dict(r)
                    for r in self.background_runs.values()
                    if str(r["thread_id"]) == tid and r.get("fallback_pending")
                ]
            if "WHERE fallback_pending = TRUE" in norm:
                return [
                    dict(r)
                    for r in self.background_runs.values()
                    if r.get("fallback_pending")
                ]
            if "WHERE thread_id = %s::uuid AND run_id = %s" in norm:
                tid_q, rid_q = str(params[0]), str(params[1])
                r = self.background_runs.get(rid_q)
                if r and str(r.get("thread_id") or "") == tid_q:
                    return [dict(r)]
                return []
            if "WHERE run_id = %s" in norm:
                rid_q = str(params[0])
                only_fb = "fallback_pending = TRUE" in norm
                r = self.background_runs.get(rid_q)
                if r and (not only_fb or r.get("fallback_pending")):
                    return [dict(r)]
                return []
            if "WHERE" in norm:
                p_idx = 0
                uid_filter = None
                rid_filter = None
                tid_filter = None
                if "dalton_user_id = %s" in norm:
                    uid_filter = str(params[p_idx]) if params[p_idx] is not None else None
                    p_idx += 1
                if "%s::text IS NULL OR run_id = %s" in norm:
                    rid_filter = str(params[p_idx]) if params[p_idx] is not None else None
                    p_idx += 2
                elif "run_id = %s" in norm:
                    rid_filter = str(params[p_idx]) if params[p_idx] is not None else None
                    p_idx += 1
                if "%s::uuid IS NULL OR thread_id = %s" in norm:
                    tid_filter = str(params[p_idx]) if params[p_idx] is not None else None
                    p_idx += 2
                elif "thread_id = %s" in norm:
                    tid_filter = str(params[p_idx]) if params[p_idx] is not None else None
                    p_idx += 1
                matched = []
                for r in reversed(list(self.background_runs.values())):
                    if uid_filter and str(r.get("dalton_user_id")) != uid_filter:
                        continue
                    if rid_filter and str(r.get("run_id")) != rid_filter:
                        continue
                    if tid_filter and str(r.get("thread_id")) != tid_filter:
                        continue
                    matched.append(dict(r))
                return matched[:1] if "LIMIT 1" in norm else matched
            return [dict(r) for r in self.background_runs.values()]

        # Deliveries
        if "FROM dalton_channel_deliveries WHERE delivery_key = %s" in norm and "SELECT" in norm:
            dkey = str(params[0])
            r = self.deliveries.get(dkey)
            return [dict(r)] if r else []

        if "INSERT INTO dalton_channel_deliveries" in norm:
            if len(params) >= 14:
                # The product conflict update may append a flag that rewrites a failed
                # conversation origin to replay. Scope and generation stay on the first row.
                replay_origin = bool(params[14]) if len(params) >= 15 else False
                (
                    dkey,
                    kind,
                    uid,
                    tid,
                    rid,
                    exec_id,
                    is_cur,
                    has_txt,
                    plat,
                    taddr,
                    tchunks,
                    src_scope,
                    src_gen,
                    act_origin,
                ) = params[:14]
            else:
                (
                    dkey,
                    kind,
                    uid,
                    tid,
                    rid,
                    exec_id,
                    is_cur,
                    has_txt,
                    plat,
                    taddr,
                    tchunks,
                ) = params
                src_scope = None
                src_gen = None
                act_origin = "none"
                replay_origin = False
            prev_dlv = self.deliveries.get(str(dkey))
            raw_attempt = None if prev_dlv is None else prev_dlv.get("delivery_attempt")
            if isinstance(raw_attempt, bool) or raw_attempt is None:
                prev_attempt = 0
            else:
                try:
                    prev_attempt = int(raw_attempt)
                except (TypeError, ValueError):
                    prev_attempt = 0
            # Insert uses SQL literal 1. Conflict increments. Neither is a bind parameter.
            next_attempt = 1 if prev_dlv is None else prev_attempt + 1
            stored_origin = str(act_origin or "none")
            if prev_dlv is not None:
                prev_origin = str(prev_dlv.get("activity_origin") or "none")
                prev_status = str(prev_dlv.get("status") or "")
                if (
                    replay_origin
                    and prev_status == "failed"
                    and prev_origin == "conversation"
                ):
                    stored_origin = "replay"
                else:
                    stored_origin = prev_origin
            self.deliveries[str(dkey)] = {
                "delivery_key": str(dkey),
                "kind": str(kind),
                "user_id": str(uid),
                "thread_id": UUID(str(tid)) if tid else None,
                "run_id": str(rid) if rid else None,
                "execution_id": UUID(str(exec_id)) if exec_id else None,
                "is_current": bool(is_cur),
                "has_non_empty_text": bool(has_txt),
                "platform": str(plat),
                "target_address": str(taddr),
                "status": "in_flight",
                "total_chunks": int(tchunks),
                "sent_chunks": int((prev_dlv or {}).get("sent_chunks") or 0),
                "platform_message_ids": list((prev_dlv or {}).get("platform_message_ids") or []),
                "files_status": list((prev_dlv or {}).get("files_status") or []),
                "first_response_json": (prev_dlv or {}).get("first_response_json"),
                "source_scope_key": (
                    prev_dlv.get("source_scope_key")
                    if prev_dlv is not None
                    else (str(src_scope) if src_scope else None)
                ),
                "source_generation": (
                    prev_dlv.get("source_generation")
                    if prev_dlv is not None
                    else (int(src_gen) if src_gen is not None else None)
                ),
                "activity_origin": stored_origin,
                "confirmed_thread_address": (prev_dlv or {}).get(
                    "confirmed_thread_address"
                ),
                "discord_body_phase": (prev_dlv or {}).get("discord_body_phase"),
                "delivery_attempt": next_attempt,
                "error_code": None,
                "error_message": None,
                "created_at": (prev_dlv or {}).get("created_at") or now,
                "updated_at": now,
            }
            return []

        if (
            "UPDATE dalton_channel_deliveries SET confirmed_thread_address = %s"
            in norm
        ):
            requested, dkey = params[0], params[1]
            row = self.deliveries.get(str(dkey))
            if (
                row is not None
                and row.get("confirmed_thread_address") is None
                and str(row.get("status") or "") == "in_flight"
            ):
                row["confirmed_thread_address"] = str(requested)
                if row.get("discord_body_phase") is None:
                    row["discord_body_phase"] = "before_body"
                row["updated_at"] = now
                self.last_rowcount = 1
            else:
                self.last_rowcount = 0
            return []

        if "UPDATE dalton_channel_deliveries SET discord_body_phase = %s" in norm:
            requested, dkey = params[0], params[1]
            row = self.deliveries.get(str(dkey))
            current = None if row is None else row.get("discord_body_phase")
            status = "" if row is None else str(row.get("status") or "")
            forward = (
                row is not None
                and status == "in_flight"
                and (
                    (current is None and requested in ("before_body", "dispatching"))
                    or (current == "before_body" and requested == "dispatching")
                )
            )
            if row is not None and forward:
                row["discord_body_phase"] = str(requested)
                row["updated_at"] = now
                self.last_rowcount = 1
            else:
                self.last_rowcount = 0
            return []

        if "UPDATE dalton_channel_deliveries SET sent_chunks = %s" in norm:
            if len(params) == 11:
                schunks, tchunks, pmids, fstat, fresp, st, _st2, is_bt2_p, ecode, emsg, dkey = params
            elif len(params) == 10:
                schunks, tchunks, pmids, fstat, fresp, st, ecode, emsg, _lease_s, dkey = params
                is_bt2_p = False
            else:
                schunks, tchunks, pmids, fstat, fresp, st, ecode, emsg, dkey = params
                is_bt2_p = False
            r = self.deliveries[str(dkey)]
            r["sent_chunks"] = int(schunks)
            r["total_chunks"] = int(tchunks)
            r["platform_message_ids"] = pmids.obj if hasattr(pmids, "obj") else pmids
            r["files_status"] = fstat.obj if hasattr(fstat, "obj") else fstat
            r["first_response_json"] = (
                fresp.obj if hasattr(fresp, "obj") else fresp
            )
            r["status"] = str(st)
            if str(st) == "sent" and is_bt2_p:
                r["error_code"] = None
            elif ecode is not None:
                r["error_code"] = str(ecode)
            if emsg is not None:
                r["error_message"] = str(emsg)
            r["updated_at"] = now
            return []

        if "SELECT delivery_key FROM dalton_channel_deliveries WHERE status = 'in_flight'" in norm:
            skip_wx = "AND platform <> 'weixin'" in norm
            return [
                {"delivery_key": r["delivery_key"]}
                for r in sorted(self.deliveries.values(), key=lambda x: str(x["delivery_key"]))
                if r["status"] == "in_flight"
                and (not skip_wx or str(r.get("platform") or "").lower() != "weixin")
            ]

        if "UPDATE dalton_channel_deliveries SET status = 'unknown', error_code = 'gateway_restarted'" in norm:
            # Startup leaves confirmed_thread_address, discord_body_phase, and delivery_attempt.
            target_keys = set(params[0]) if params and "WHERE delivery_key = ANY" in norm else None
            settled = []
            for r in self.deliveries.values():
                if r["status"] == "in_flight" and (
                    target_keys is None or r["delivery_key"] in target_keys
                ):
                    r["status"] = "unknown"
                    r["error_code"] = "gateway_restarted"
                    settled.append(dict(r))
            return settled

        if "UPDATE dalton_channel_inbound_events SET sent_to_current_count = sent_to_current_count + 1" in norm:
            rid = str(params[0])
            for r in self.inbound_events.values():
                if r.get("run_id") == rid:
                    r["sent_to_current_count"] = int(r.get("sent_to_current_count") or 0) + 1
                    return [{"sent_to_current_count": r["sent_to_current_count"]}]
            return []

        if "UPDATE dalton_channel_background_runs SET sent_to_current_count = sent_to_current_count + 1" in norm:
            if "WHERE thread_id = %s::uuid AND run_id = %s" in norm:
                tid_q, rid = str(params[0]), str(params[1])
                r = self.background_runs.get(rid)
                if r and str(r.get("thread_id") or "") == tid_q:
                    r["sent_to_current_count"] = int(r.get("sent_to_current_count") or 0) + 1
                    return [{"sent_to_current_count": r["sent_to_current_count"]}]
                return []
            rid = str(params[0])
            r = self.background_runs.get(rid)
            if r:
                r["sent_to_current_count"] = int(r.get("sent_to_current_count") or 0) + 1
                return [{"sent_to_current_count": r["sent_to_current_count"]}]
            return []

        if "SELECT EXISTS ( SELECT 1 FROM dalton_channel_deliveries WHERE run_id = %s" in norm:
            rid = str(params[0])
            if "status = 'unknown'" in norm:
                ex = any(
                    r.get("run_id") == rid
                    and r.get("is_current")
                    and r.get("has_non_empty_text")
                    and r.get("status") == "unknown"
                    for r in self.deliveries.values()
                )
                return [{"has_unknown_text": ex}]
            ex = any(
                r.get("run_id") == rid
                and r.get("is_current")
                and r.get("has_non_empty_text")
                and r.get("status") == "in_flight"
                for r in self.deliveries.values()
            )
            return [{"in_flight": ex}]

        if "SELECT COALESCE(MAX(sent_to_current_count), 0) AS cnt" in norm:
            rid = str(params[0])
            counts = [
                int(r.get("sent_to_current_count") or 0)
                for r in self.inbound_events.values()
                if r.get("run_id") == rid
            ] + [
                int(r.get("sent_to_current_count") or 0)
                for r in self.background_runs.values()
                if r.get("run_id") == rid
            ]
            return [{"cnt": max(counts) if counts else 0}]

        if "SELECT thread_scope_key FROM dalton_channel_inbound_events WHERE thread_id = %s" in norm:
            tid = str(params[0])
            for r in reversed(list(self.inbound_events.values())):
                if str(r.get("thread_id") or "") == tid:
                    return [{"thread_scope_key": r.get("thread_scope_key")}]
            return []

        if "FROM dalton_channel_inbound_events WHERE dalton_user_id = %s" in norm or (
            "SELECT dalton_user_id, platform, chat_address AS target_address" in norm
        ):
            p_idx = 0
            uid_filter = None
            rid_filter = None
            tid_filter = None
            filtered = False
            if "dalton_user_id = %s" in norm:
                uid_filter = str(params[p_idx]) if params[p_idx] is not None else None
                p_idx += 1
                filtered = True
            if "%s::text IS NULL OR run_id = %s" in norm:
                rid_filter = str(params[p_idx]) if params[p_idx] is not None else None
                p_idx += 2
                filtered = True
            elif "run_id = %s" in norm:
                rid_filter = str(params[p_idx]) if params[p_idx] is not None else None
                p_idx += 1
                filtered = True
            if "%s::uuid IS NULL OR thread_id = %s" in norm:
                tid_filter = str(params[p_idx]) if params[p_idx] is not None else None
                p_idx += 2
                filtered = True
            elif "thread_id = %s" in norm:
                tid_filter = str(params[p_idx]) if params[p_idx] is not None else None
                p_idx += 1
                filtered = True
            param_strs = {str(p) for p in params if p is not None}
            for r in reversed(list(self.inbound_events.values())):
                if uid_filter and str(r.get("dalton_user_id") or "") != uid_filter:
                    continue
                if rid_filter and str(r.get("run_id") or "") != rid_filter:
                    continue
                if tid_filter and str(r.get("thread_id") or "") != tid_filter:
                    continue
                if not filtered:
                    rid_val = str(r.get("run_id") or "")
                    tid_val = str(r.get("thread_id") or "")
                    if not (
                        (rid_val and rid_val in param_strs)
                        or (tid_val and tid_val in param_strs)
                    ):
                        continue
                return [
                    {
                        "dalton_user_id": r["dalton_user_id"],
                        "platform": r["platform"],
                        "target_address": r["chat_address"],
                        "chat_address": r["chat_address"],
                        "thread_scope_key": r.get("thread_scope_key"),
                        "workspace_id": r.get("workspace_id"),
                        "session_generation": r.get("session_generation"),
                        "raw_payload": r.get("raw_payload"),
                        "thread_id": r.get("thread_id"),
                        "run_id": r.get("run_id"),
                        "external_thread_id": r.get("external_thread_id"),
                    }
                ]
            return []

        if (
            "UPDATE dalton_channel_inbound_events" in norm
            and "invalid_inbound_event" in norm
            and "status = 'pending'" in norm
        ):
            for row in self.inbound_events.values():
                if row.get("status") != "pending":
                    continue
                payload = row.get("raw_payload") or {}
                if not cg_db._payload_marks_invalid_inbound(payload):
                    continue
                merged = dict(payload)
                merged["invalid_inbound_event"] = True
                merged["deny_reason"] = "invalid_inbound_event"
                row["status"] = "ignored"
                row["raw_payload"] = merged
                row["updated_at"] = now
            return []

        if (
            "SELECT * FROM dalton_channel_inbound_events WHERE status IN" in norm
            or "FROM dalton_channel_inbound_events ie WHERE ie.status IN" in norm
        ):
            return [
                dict(r)
                for r in self.inbound_events.values()
                if r["status"]
                in (
                    "pending",
                    "accepted",
                    "streaming",
                    "steered",
                    "pending_resubmit",
                )
                or r.get("fallback_pending")
                or r.get("command_reply_pending")
                or r.get("command_effect_status") == "pending_cancel"
            ]

        # Hook outbox & conversation_responses (steers/reconcile & watch backfill)
        if "FROM hook_outbox WHERE hook_type = 'steer' AND idempotency_key = %s" in norm:
            ikey = str(params[0])
            row = self.hook_outbox.get(ikey)
            return [dict(row)] if row else []

        if "SELECT conversation_response_id FROM conversation_responses WHERE conversation_thread_id = %s AND status = 'in_progress'" in norm:
            tid = str(params[0])
            for rid, r in reversed(list(self.conversation_responses.items())):
                if str(r.get("conversation_thread_id") or "") == tid and r.get("status") == "in_progress":
                    return [{"conversation_response_id": rid}]
            return []

        if "SELECT status FROM conversation_responses WHERE conversation_response_id = %s" in norm:
            rid = str(params[0])
            row = self.conversation_responses.get(rid)
            return [dict(row)] if row else []

        if "FROM conversation_queries q JOIN conversation_responses r" in norm:
            tid, last_t = str(params[0]), int(params[1])
            out = [
                q
                for q in self.conversation_queries
                if str(q["thread_id"]) == tid
                and q["type"] in ("system", "market_target", "wakeup")
                and int(q["turn_index"]) > last_t
            ]
            return out

        # Automation runs (I-8)
        if "SELECT user_id, workspace_id, thread_id, automation_name, entries, status, targets FROM dalton_channel_automation_runs WHERE execution_id = %s" in norm:
            r = self.automation_runs.get(str(params[0]))
            return [dict(r)] if r else []

        if "SELECT targets FROM dalton_channel_automation_runs WHERE execution_id = %s" in norm:
            r = self.automation_runs.get(str(params[0]))
            return [{"targets": r["targets"]}] if r else []

        if "DELETE FROM dalton_channel_automation_runs WHERE execution_id = %s" in norm:
            exec_id = str(params[0])
            r = self.automation_runs.get(exec_id)
            if r and r.get("status") == "registered":
                del self.automation_runs[exec_id]
                return [{"deleted": True}]
            return []

        if "SELECT * FROM dalton_channel_automation_runs WHERE execution_id = %s" in norm:
            r = self.automation_runs.get(str(params[0]))
            return [dict(r)] if r else []

        if "SELECT * FROM dalton_channel_automation_runs WHERE status = 'finishing'" in norm:
            return [
                dict(r)
                for r in self.automation_runs.values()
                if r.get("status") == "finishing"
            ]

        if "INSERT INTO dalton_channel_automation_runs" in norm:
            exec_id, uid, ws_id, tid, aname, entries, targets = (
                str(params[0]),
                str(params[1]),
                params[2],
                params[3],
                str(params[4]),
                params[5].obj if hasattr(params[5], "obj") else params[5],
                params[6].obj if hasattr(params[6], "obj") else params[6],
            )
            if exec_id not in self.automation_runs:
                self.automation_runs[exec_id] = {
                    "execution_id": UUID(exec_id),
                    "user_id": uid,
                    "workspace_id": UUID(str(ws_id)) if ws_id else None,
                    "thread_id": UUID(str(tid)) if tid else None,
                    "automation_name": aname,
                    "entries": entries,
                    "status": "registered",
                    "finish_status": None,
                    "final_text": None,
                    "targets": targets,
                    "created_at": now,
                    "updated_at": now,
                }
            return [{"targets": self.automation_runs[exec_id]["targets"]}]

        if "SELECT 1 FROM dalton_channel_deliveries WHERE execution_id = %s AND delivery_key LIKE %s AND status = 'in_flight'" in norm:
            exec_id = str(params[0])
            like_pat = str(params[1])
            prefix = like_pat.split("%", 1)[0]
            suffix = like_pat.rsplit("%", 1)[-1]
            for r in self.deliveries.values():
                dkey = str(r.get("delivery_key") or "")
                if (
                    str(r.get("execution_id") or "") == exec_id
                    and r.get("status") == "in_flight"
                    and dkey.startswith(prefix)
                    and dkey.endswith(suffix)
                ):
                    return [{"?column?": 1}]
            return []

        if "SELECT DISTINCT target_address FROM dalton_channel_deliveries WHERE execution_id = %s" in norm:
            exec_id = str(params[0])
            return [
                {"target_address": r["target_address"]}
                for r in self.deliveries.values()
                if str(r.get("execution_id") or "") == exec_id
                and r.get("kind") == "agent_send"
                and r.get("status") in ("sent", "partial")
            ]

        if "UPDATE dalton_channel_automation_runs SET thread_id = %s" in norm:
            tid, exec_id = params
            r = self.automation_runs.get(str(exec_id))
            if r and r.get("status") == "registered":
                r["thread_id"] = UUID(str(tid)) if tid else None
                r["updated_at"] = now
                return [dict(r)]
            return []

        if "UPDATE dalton_channel_automation_runs SET workspace_id = %s" in norm:
            ws_id, tid, aname, entries_json, targets_json, exec_id = params
            r = self.automation_runs.get(str(exec_id))
            if r and r.get("status") == "registered":
                r["workspace_id"] = UUID(str(ws_id)) if ws_id else None
                if tid is not None:
                    r["thread_id"] = UUID(str(tid))
                r["automation_name"] = str(aname)
                r["entries"] = (
                    entries_json.obj if hasattr(entries_json, "obj") else entries_json
                )
                r["targets"] = (
                    targets_json.obj if hasattr(targets_json, "obj") else targets_json
                )
                r["updated_at"] = now
                return [{"targets": r["targets"]}]
            return []

        if "UPDATE dalton_channel_automation_runs" in norm:
            f_status, f_text, tid, run_id, targets_json, exec_id = params
            r = self.automation_runs[str(exec_id)]
            r["status"] = "finished" if "SET status = 'finished'" in norm else "finishing"
            if f_status is not None:
                r["finish_status"] = str(f_status)
            if f_text is not None:
                r["final_text"] = str(f_text)
            if tid is not None:
                r["thread_id"] = UUID(str(tid))
            if run_id is not None:
                r["run_id"] = str(run_id)
            r["targets"] = (
                targets_json.obj
                if hasattr(targets_json, "obj")
                else targets_json
            )
            r["updated_at"] = now
            return [dict(r)]

        # Weixin state (I-9)
        if "FROM dalton_channel_weixin_state WHERE singleton_id = 1" in norm:
            if not self.weixin_state:
                return []
            row_copy = dict(self.weixin_state)
            row_copy["has_token"] = bool(row_copy.get("bot_token"))
            return [row_copy]

        if "INSERT INTO dalton_channel_weixin_state" in norm:
            if "VALUES (1, 'https://ilinkai.weixin.qq.com', '', 'unconfigured'" in norm:
                if not self.weixin_state:
                    self.weixin_state = {
                        "singleton_id": 1,
                        "ilink_bot_id": None,
                        "owner_user_id": None,
                        "bot_token": None,
                        "base_url": "https://ilinkai.weixin.qq.com",
                        "get_updates_buf": "",
                        "status": "unconfigured",
                        "bot_generation": 1,
                        "login_version": 0,
                        "updated_at": now,
                    }
                return []
            (
                bot_id,
                owner_uid,
                bot_tok,
                _key,
                b_url,
                buf,
                st,
                bot_gen,
                ilink_uid,
                ilink_uname,
                _buf2,
                _st2,
            ) = params
            prev = self.weixin_state or {}
            self.weixin_state = {
                **prev,
                "singleton_id": 1,
                "ilink_bot_id": str(bot_id),
                "owner_user_id": str(owner_uid),
                "bot_token": str(bot_tok),
                "base_url": str(b_url or "https://ilinkai.weixin.qq.com"),
                "get_updates_buf": (
                    str(buf)
                    if buf is not None
                    else str(prev.get("get_updates_buf") or "")
                ),
                "status": str(st or "active"),
                "bot_generation": int(bot_gen or 1),
                "ilink_user_id": ilink_uid or prev.get("ilink_user_id"),
                "ilink_username": ilink_uname or prev.get("ilink_username"),
                "updated_at": now,
            }
            return [dict(self.weixin_state)]

        if "UPDATE dalton_channel_weixin_state" in norm:
            if not self.weixin_state:
                return []
            if "SET login_session_key = %s" in norm:
                (
                    skey,
                    owner_uid,
                    lver,
                    exp_gen,
                    qrcode,
                    qr_img,
                    redir_url,
                    exp_at,
                ) = params
                self.weixin_state.update(
                    {
                        "login_session_key": skey,
                        "login_owner_user_id": owner_uid,
                        "login_version": int(lver),
                        "login_expected_bot_generation": int(exp_gen),
                        "login_status": "wait",
                        "login_qrcode": qrcode,
                        "login_qrcode_img_content": qr_img,
                        "login_redirect_base_url": redir_url,
                        "login_expires_at": exp_at,
                        "login_confirmed_result": None,
                        "login_updated_at": now,
                    }
                )
                return [dict(self.weixin_state)]
            if "SET login_status = 'expired'" in norm and not params:
                self.weixin_state["login_status"] = "expired"
                self.weixin_state["login_updated_at"] = now
                return [dict(self.weixin_state)]
            if "SET login_status = COALESCE(%s, login_status)" in norm:
                l_status, l_redir = params
                if l_status is not None:
                    self.weixin_state["login_status"] = l_status
                if l_redir is not None:
                    self.weixin_state["login_redirect_base_url"] = l_redir
                self.weixin_state["login_updated_at"] = now
                return [dict(self.weixin_state)]
            if "login_status = 'confirmed'" in norm:
                (
                    bot_id,
                    owner_uid,
                    bot_tok,
                    _key,
                    b_url,
                    new_gen,
                    ilink_uid,
                    ilink_uname,
                    conf_json,
                ) = params
                conf_obj = conf_json.obj if hasattr(conf_json, "obj") else conf_json
                self.weixin_state.update(
                    {
                        "ilink_bot_id": str(bot_id),
                        "owner_user_id": str(owner_uid),
                        "bot_token": str(bot_tok),
                        "base_url": str(b_url),
                        "get_updates_buf": "",
                        "status": "active",
                        "bot_generation": int(new_gen),
                        "ilink_user_id": ilink_uid,
                        "ilink_username": ilink_uname,
                        "login_status": "confirmed",
                        "login_qrcode": None,
                        "login_qrcode_img_content": None,
                        "login_confirmed_result": dict(conf_obj),
                        "login_updated_at": now,
                        "updated_at": now,
                    }
                )
                return [dict(self.weixin_state)]
            buf, st, b_url = params
            if buf is not None:
                self.weixin_state["get_updates_buf"] = str(buf)
            if st is not None:
                self.weixin_state["status"] = str(st)
            if b_url is not None:
                self.weixin_state["base_url"] = str(b_url)
            self.weixin_state["updated_at"] = now
            return [dict(self.weixin_state)]

        return []


# ---------------------------------------------------------------------------
# 1. Backend Fix 1: `handoff_liveness.py` Colleague Shared Workspace Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_handoff_liveness_colleague_own_run_and_unauthorized_and_external(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify:
    1) Colleague (`u-alice`) finds her own run & steer in `u-bob`'s shared workspace;
    2) Unauthorized user (`u-stranger` or when colleague dispatch is disabled / revoked) cannot find it;
    3) External member (`u-ext`) cannot find a run/steer in a colleague workspace.
    """
    run_id = str(uuid4())
    steer_id = str(uuid4())
    thread_id = str(uuid4())
    ws_id = str(uuid4())
    now = datetime.now(timezone.utc)

    db_run_row = {
        "conversation_response_id": UUID(run_id),
        "conversation_thread_id": UUID(thread_id),
        "status": "in_progress",
        "cancel_requested_at": None,
        "created_at": now,
        "usage_settled_at": None,
        "execution_time": None,
        "workspace_id": UUID(ws_id),
        "thread_user_id": "u-alice",
        "workspace_owner_id": "u-bob",
    }
    db_steer_row = {
        "steer_id": UUID(steer_id),
        "steer_thread_id": UUID(thread_id),
        "steer_workspace_id": UUID(ws_id),
        "steer_thread_user_id": "u-alice",
        "steer_workspace_owner_id": "u-bob",
        "steer_live": True,
        "steer_taker": run_id,
        **db_run_row,
    }

    tiers = {
        "u-alice": "internal",
        "u-bob": "internal",
        "u-stranger": "internal",
        "u-ext": "external",
    }

    async def _fake_get_tier(uid: str, *, email: str | None = None) -> str:
        return tiers.get(uid, "external")

    monkeypatch.setattr(
        dalton_sharing,
        "get_user_tier",
        create_autospec(dalton_sharing.get_user_tier, side_effect=_fake_get_tier),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "is_dalton_supabase_auth_enabled",
        create_autospec(
            dalton_sharing.is_dalton_supabase_auth_enabled, return_value=True
        ),
    )
    is_enabled_mock = create_autospec(
        handoff_liveness.is_colleague_dispatch_enabled, return_value=True
    )
    monkeypatch.setattr(
        handoff_liveness,
        "is_colleague_dispatch_enabled",
        is_enabled_mock,
    )

    async def _fake_require_thread_access(
        tid: str,
        user_id: str | None,
        channel: str = "web",
        need: str = "read",
        **kwargs: Any,
    ) -> str:
        if user_id in ("u-alice", "u-bob") and tiers.get(str(user_id)) != "external":
            return "u-alice"
        raise HTTPException(status_code=403, detail="Forbidden")

    monkeypatch.setattr(
        dalton_sharing,
        "require_thread_access",
        create_autospec(
            dalton_sharing.require_thread_access,
            side_effect=_fake_require_thread_access,
        ),
    )

    async def _sql_handler(sql: str, params: Any) -> Any:
        assert "AND (w.user_id = %s OR COALESCE(ct.user_id, w.user_id) = %s)" in sql
        assert sql.count("%s") == 3
        assert len(params) == 3
        assert params[1] == params[2]
        for line in sql.splitlines():
            if "--" in line:
                assert "%s" not in line.split("--", 1)[1]
        caller = params[1]
        if "FROM hook_outbox" in sql:
            if caller in ("u-alice", "u-bob", "u-ext", "u-stranger"):
                return [dict(db_steer_row)]
            return []
        if caller in ("u-alice", "u-bob", "u-ext", "u-stranger"):
            return [dict(db_run_row)]
        return []

    fake_get_db, _ = _make_fake_db_from_handler(_sql_handler)
    monkeypatch.setattr(handoff_liveness.pool, "get_db_connection", fake_get_db)

    # 1. Colleague u-alice finds her own run & steer in shared workspace
    alice_runs = await handoff_liveness.get_owned_runs([run_id], "u-alice")
    assert run_id in alice_runs
    assert "workspace_owner_id" not in alice_runs[run_id]
    alice_steers = await handoff_liveness.get_owned_steers([steer_id], "u-alice")
    assert steer_id in alice_steers
    assert alice_steers[steer_id]["run_id"] == run_id

    # 1b. Workspace owner u-bob can ALWAYS read a colleague's thread run/steer in his workspace
    #     even when colleague dispatch is disabled (workspace owner read access is never narrowed)
    is_enabled_mock.return_value = False
    bob_runs = await handoff_liveness.get_owned_runs([run_id], "u-bob")
    assert run_id in bob_runs
    bob_steers = await handoff_liveness.get_owned_steers([steer_id], "u-bob")
    assert steer_id in bob_steers
    is_enabled_mock.return_value = True

    # 2. Unauthorized user u-stranger cannot find it
    stranger_runs = await handoff_liveness.get_owned_runs([run_id], "u-stranger")
    assert stranger_runs == {}
    stranger_steers = await handoff_liveness.get_owned_steers([steer_id], "u-stranger")
    assert stranger_steers == {}

    # 3. External member u-ext cannot find it
    ext_runs = await handoff_liveness.get_owned_runs([run_id], "u-ext")
    assert ext_runs == {}
    ext_steers = await handoff_liveness.get_owned_steers([steer_id], "u-ext")
    assert ext_steers == {}


# ---------------------------------------------------------------------------
# 2. Backend Fix 2: `channel_settings.py` Colleague Writable Workspace Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_channel_settings_colleague_writable_vs_readonly_and_unauthorized(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify:
    - Colleague writable workspace (`web_access == 'rw'`) is listed in `available.json` and accepted in `channels.json`;
    - Read-only (`web_access == 'ro'`) or unauthorized workspace is excluded from `available.json` and rejected in `channels.json`.
    """
    own_ws = str(uuid4())
    colleague_rw_ws = str(uuid4())
    colleague_ro_ws = str(uuid4())
    unauthorized_ws = str(uuid4())

    monkeypatch.setattr(
        cs_mod,
        "is_colleague_dispatch_enabled",
        create_autospec(cs_mod.is_colleague_dispatch_enabled, return_value=True),
    )

    async def _fake_get_ws_names(
        uid: str, workspace_ids: Any = None
    ) -> dict[str, str]:
        return {own_ws: "My Own Workspace"}

    monkeypatch.setattr(
        workspace_db,
        "get_workspace_names",
        create_autospec(
            workspace_db.get_workspace_names, side_effect=_fake_get_ws_names
        ),
    )

    async def _fake_list_team_ws(uid: str) -> list[dict[str, Any]]:
        return [
            {
                "user_id": "u-bob",
                "workspaces": [
                    {
                        "workspace_id": colleague_rw_ws,
                        "user_id": "u-bob",
                        "name": "Bob RW Workspace",
                        "web_access": "rw",
                        "access": "rw",
                    },
                    {
                        "workspace_id": colleague_ro_ws,
                        "user_id": "u-bob",
                        "name": "Bob RO Workspace",
                        "web_access": "ro",
                        "access": "ro",
                    },
                ],
            }
        ]

    async def _fake_require_ws_access(
        workspace_id: Any,
        user_id: str | None,
        channel: str = "web",
        need: str = "read",
        **kwargs: Any,
    ) -> dict[str, Any]:
        wid = (
            workspace_id.get("workspace_id")
            if isinstance(workspace_id, dict)
            else str(workspace_id)
        )
        if wid == colleague_rw_ws and need == "write":
            return {"workspace_id": colleague_rw_ws, "name": "Bob RW Workspace"}
        raise HTTPException(status_code=403, detail="Forbidden")

    monkeypatch.setattr(
        dalton_sharing,
        "list_team_workspaces",
        create_autospec(
            dalton_sharing.list_team_workspaces, side_effect=_fake_list_team_ws
        ),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "require_workspace_access",
        create_autospec(
            dalton_sharing.require_workspace_access,
            side_effect=_fake_require_ws_access,
        ),
    )

    async def _fake_gw_req(
        method: str, path: str, *, user_id: str, **kwargs: Any
    ) -> messaging_tools.GatewayAnswer:
        if path == "/agent/settings/available":
            return messaging_tools.GatewayAnswer(
                status=200,
                data={
                    "apps": {
                        "feishu": {
                            "chats": [
                                {
                                    "address": "feishu:oc_1",
                                    "name": "Group 1",
                                    "kind": "channel",
                                }
                            ],
                            "complete": True,
                            "error": None,
                        }
                    }
                },
                text="",
            )
        return messaging_tools.GatewayAnswer(
            status=200,
            data={
                "version": "v1",
                "settings": {
                    "feishu": {
                        "preferred": "feishu:@me",
                        "chats": {},
                        "automation_output": {},
                        "agent_messages": {"enabled": True, "allowed": ["feishu:@me"]},
                    }
                },
            },
            text="",
        )

    monkeypatch.setattr(
        messaging_tools,
        "gateway_request",
        create_autospec(messaging_tools.gateway_request, side_effect=_fake_gw_req),
    )

    # 1. available.json includes own_ws and colleague_rw_ws, excludes colleague_ro_ws
    choices = await cs_mod.CHANNEL_FILES[cs_mod.AVAILABLE_FILE].fetch("u-alice")
    assert own_ws in choices.workspaces
    assert colleague_rw_ws in choices.workspaces
    assert choices.workspaces[colleague_rw_ws] == "Bob RW Workspace"
    assert colleague_ro_ws not in choices.workspaces

    # 2. channels.json parse + plan accepts colleague_rw_ws
    channels_file = cs_mod.CHANNEL_FILES[cs_mod.CHANNELS_FILE]
    snapshot = await channels_file.fetch("u-alice")
    call_ctx = CallContext(workspace_id=own_ws, thread_id=None, timezone="UTC")

    valid_json = cs_mod.serialize_json(
        {
            "feishu": {
                "preferred": "feishu:@me",
                "chats": {"feishu:oc_1": {"workspace_id": colleague_rw_ws}},
                "automation_output": {colleague_rw_ws: "feishu:oc_1"},
                "agent_messages": {"enabled": True, "allowed": ["feishu:@me"]},
            }
        }
    )
    parsed_ok = await channels_file.parse("u-alice", call_ctx, valid_json, "v1")
    assert parsed_ok.unknown == []
    plan_ok = channels_file.plan(call_ctx, parsed_ok, snapshot)
    assert plan_ok.changes is not None

    # 3. channels.json parse + plan rejects colleague_ro_ws and unauthorized_ws
    for bad_ws in (colleague_ro_ws, unauthorized_ws):
        bad_json = cs_mod.serialize_json(
            {
                "feishu": {
                    "preferred": "feishu:@me",
                    "chats": {"feishu:oc_1": {"workspace_id": bad_ws}},
                    "automation_output": {},
                    "agent_messages": {"enabled": True, "allowed": ["feishu:@me"]},
                }
            }
        )
        parsed_bad = await channels_file.parse("u-alice", call_ctx, bad_json, "v1")
        assert len(parsed_bad.unknown) == 1
        with pytest.raises(UserDataValidationError):
            channels_file.plan(call_ctx, parsed_bad, snapshot)


# ---------------------------------------------------------------------------
# 3. Full API Contract Tests for I-1 ~ I-9 & §1.5 via FastAPI TestClient
# ---------------------------------------------------------------------------


@pytest.fixture
def channel_test_env(monkeypatch: pytest.MonkeyPatch):
    store = InMemoryChannelStore()
    fake_get_db, _ = _make_fake_db_from_handler(store.handle_sql)
    monkeypatch.setattr(cg_db, "get_db_connection", fake_get_db)
    monkeypatch.setattr(wx_db, "get_db_connection", fake_get_db)
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", SERVICE_TOKEN)
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "test-byok-secret-key-32chars!!")
    monkeypatch.setattr(
        cg_db,
        "is_colleague_dispatch_enabled",
        create_autospec(cg_db.is_colleague_dispatch_enabled, return_value=True),
    )

    tiers: dict[str, str] = {
        "u-admin": "admin",
        "u-alice": "internal",
        "u-bob": "internal",
        "u-ext": "external",
    }

    async def _fake_tier(uid: str, *, conn: Any = None) -> str:
        return tiers.get(uid, "internal")

    async def _fake_is_admin(uid: str, *, email: str | None = None) -> bool:
        return tiers.get(uid, "internal") == "admin"

    async def _fake_roster(
        uid: str, *, email: str | None = None, conn: Any = None
    ) -> str:
        return "active"

    monkeypatch.setattr(
        cg_db,
        "get_user_tier",
        create_autospec(cg_db.get_user_tier, side_effect=_fake_tier),
    )
    monkeypatch.setattr(
        wx_db,
        "get_user_tier",
        create_autospec(wx_db.get_user_tier, side_effect=_fake_tier),
    )
    monkeypatch.setattr(
        ch_router_mod,
        "get_user_tier",
        create_autospec(ch_router_mod.get_user_tier, side_effect=_fake_tier),
    )
    monkeypatch.setattr(
        ch_router_mod,
        "is_admin_user",
        create_autospec(ch_router_mod.is_admin_user, side_effect=_fake_is_admin),
    )
    monkeypatch.setattr(
        cg_db,
        "check_team_member_status_live",
        create_autospec(cg_db.check_team_member_status_live, side_effect=_fake_roster),
    )
    monkeypatch.setattr(
        wx_db,
        "check_team_member_status_live",
        create_autospec(wx_db.check_team_member_status_live, side_effect=_fake_roster),
    )

    writable_by_user: dict[str, dict[str, str]] = {}

    async def _fake_writable_names(
        uid: str, workspace_ids: Any = None
    ) -> dict[str, str]:
        return dict(writable_by_user.get(uid, {}))

    monkeypatch.setattr(
        cg_db,
        "_get_writable_workspace_names",
        create_autospec(
            cg_db._get_writable_workspace_names, side_effect=_fake_writable_names
        ),
    )

    async def _fake_require_ws_access(
        workspace_id: Any,
        user_id: str | None,
        channel: str = "web",
        need: str = "read",
        **kwargs: Any,
    ) -> dict[str, Any]:
        wid = (
            str(workspace_id.get("workspace_id"))
            if isinstance(workspace_id, dict)
            else str(workspace_id)
        )
        allowed = writable_by_user.get(str(user_id), {})
        if wid in allowed:
            return {"workspace_id": wid, "name": allowed[wid]}
        raise HTTPException(status_code=403, detail="Forbidden")

    monkeypatch.setattr(
        dalton_sharing,
        "require_workspace_access",
        create_autospec(
            dalton_sharing.require_workspace_access,
            side_effect=_fake_require_ws_access,
        ),
    )

    monkeypatch.setattr(
        cg_db,
        "lookup_thread_by_external_id",
        create_autospec(cg_db.lookup_thread_by_external_id, return_value=None),
    )

    app = FastAPI()
    current_web_user = {"user_id": "u-alice"}
    app.dependency_overrides[get_current_user_id] = lambda: current_web_user["user_id"]
    app.include_router(dalton_router)

    client = TestClient(app)
    return {
        "client": client,
        "store": store,
        "tiers": tiers,
        "writable_by_user": writable_by_user,
        "current_web_user": current_web_user,
        "headers": {"X-Service-Token": SERVICE_TOKEN, "X-Gateway-Epoch": "1"},
    }


def test_internal_endpoints_reject_missing_or_invalid_service_token(
    channel_test_env: dict[str, Any],
) -> None:
    client: TestClient = channel_test_env["client"]
    for bad_headers in ({}, {"X-Service-Token": "short"}, {"X-Service-Token": "x" * 40}):
        r = client.get("/api/v1/dalton/channels/internal/recover", headers=bad_headers)
        assert r.status_code == 401


def test_bind_code_group_leak_revocation_dm_platform_mismatch_and_unbind_generation(
    channel_test_env: dict[str, Any],
) -> None:
    """Verify I-2 & §1.5:
    1) Bind code appearing in group chat is immediately revoked across platforms;
    2) DM cross-platform bind attempt is rejected with `platform_mismatch` WITHOUT revoking the code;
    3) Subsequent DM bind on the expected platform succeeds;
    4) Unbind increments `generation` by 1 and does not delete the session_generations row;
    5) Re-binding advances `generation` again so old `:gen:1` is never reused.
    """
    client: TestClient = channel_test_env["client"]
    headers = channel_test_env["headers"]
    store: InMemoryChannelStore = channel_test_env["store"]

    # 1. Create a Feishu bind code and leak it in a Discord group chat -> revoked!
    r1 = client.post(
        "/api/v1/dalton/channels/bind-codes", json={"platform": "feishu"}
    )
    assert r1.status_code == 200
    code1 = r1.json()["code"]
    assert code1.startswith("DLT-")

    r_leak = client.post(
        "/api/v1/dalton/channels/internal/bind-code/consume",
        headers=headers,
        json={
            "action": "bind",
            "platform": "discord",
            "platform_user_id": "d_user_1",
            "code": code1.lower(),
            "is_group": True,
        },
    )
    assert r_leak.status_code == 200
    assert r_leak.json() == {
        "ok": False,
        "reason": "revoked_in_group",
        "action": "bind",
    }
    assert code1 not in r_leak.text
    assert store.bind_codes[hash_bind_code(code1)]["revoked_reason"] == "sent_in_group"

    # Attempting to use leaked code1 in Feishu DM now fails
    r_after_leak = client.post(
        "/api/v1/dalton/channels/internal/bind-code/consume",
        headers=headers,
        json={
            "action": "bind",
            "platform": "feishu",
            "platform_user_id": "ou_alice",
            "code": code1,
            "is_group": False,
        },
    )
    assert r_after_leak.json() == {
        "ok": False,
        "reason": "invalid_or_expired",
        "action": "bind",
    }

    # 2. Create a second Feishu bind code; try consuming in Discord DM -> platform_mismatch, NOT revoked
    r2 = client.post(
        "/api/v1/dalton/channels/bind-codes", json={"platform": "feishu"}
    )
    code2 = r2.json()["code"]

    r_mismatch = client.post(
        "/api/v1/dalton/channels/internal/bind-code/consume",
        headers=headers,
        json={
            "action": "bind",
            "platform": "discord",
            "platform_user_id": "d_user_1",
            "code": code2,
            "is_group": False,
        },
    )
    assert r_mismatch.status_code == 200
    assert r_mismatch.json() == {
        "ok": False,
        "reason": "platform_mismatch",
        "expected_platform": "feishu",
        "action": "bind",
    }
    assert store.bind_codes[hash_bind_code(code2)]["used_at"] is None

    # 3. Consume code2 in Feishu DM -> succeeds at generation 1
    r_bind = client.post(
        "/api/v1/dalton/channels/internal/bind-code/consume",
        headers=headers,
        json={
            "action": "bind",
            "platform": "feishu",
            "platform_user_id": "ou_alice",
            "platform_username": "Alice",
            "code": code2,
            "is_group": False,
        },
    )
    assert r_bind.status_code == 200
    assert r_bind.json() == {
        "ok": True,
        "user_id": "u-alice",
        "platform": "feishu",
        "platform_user_id": "ou_alice",
        "generation": 1,
        "action": "bind",
    }

    # 4. Unbind via Web DELETE /bindings/feishu -> generation increments to 2
    r_unbind = client.delete("/api/v1/dalton/channels/bindings/feishu")
    assert r_unbind.status_code == 200
    assert r_unbind.json()["ok"] is True
    assert r_unbind.json()["generations"]["dm:ou_alice"] == 2
    assert ("feishu", "dm:ou_alice", "u-alice") in store.session_generations

    # 5. Re-bind Feishu -> generation advances to 3 (never falls back to 1)
    r3 = client.post(
        "/api/v1/dalton/channels/bind-codes", json={"platform": "feishu"}
    )
    code3 = r3.json()["code"]
    r_rebind = client.post(
        "/api/v1/dalton/channels/internal/bind-code/consume",
        headers=headers,
        json={
            "action": "bind",
            "platform": "feishu",
            "platform_user_id": "ou_alice",
            "code": code3,
            "is_group": False,
        },
    )
    assert r_rebind.json()["ok"] is True
    assert r_rebind.json()["generation"] == 3


def test_inbound_register_resolve_and_session_commands_and_state_and_settings(
    channel_test_env: dict[str, Any],
) -> None:
    """Verify I-1, I-3, I-4, I-5 end-to-end:
    - I-1 unlinked -> ignored / not_linked;
    - I-1 external member in group -> ignored / external_member_group_forbidden;
    - I-1 DM & Group resolution, idempotent replay;
    - I-3 `/workspace`, `/new`, `/stop` generation advancement;
    - I-4 state query;
    - I-5 settings validation (`problems[].field`), version conflict (`409`), and group workspace switch generation advancement.
    """
    client: TestClient = channel_test_env["client"]
    headers = channel_test_env["headers"]
    store: InMemoryChannelStore = channel_test_env["store"]
    writable_by_user = channel_test_env["writable_by_user"]

    ws_shared = str(uuid4())
    ws_readonly = str(uuid4())
    store.workspaces[ws_shared] = {
        "workspace_id": UUID(ws_shared),
        "user_id": "u-bob",
        "name": "Semiconductor Shared",
        "status": "running",
        "is_home": False,
    }
    writable_by_user["u-alice"] = {ws_shared: "Semiconductor Shared"}

    # 1. Unlinked user inbound -> not_linked
    r_unlinked = client.post(
        "/api/v1/dalton/channels/internal/inbound/register-and-resolve",
        headers=headers,
        json={
            "platform": "feishu",
            "platform_user_id": "ou_unknown",
            "chat_type": "dm",
            "chat_address": "feishu:@me",
            "thread_scope_key": "dm:ou_unknown",
            "message_id": "om_unlinked_1",
        },
    )
    assert r_unlinked.status_code == 200
    assert r_unlinked.json()["linked"] is False
    assert r_unlinked.json()["allowed"] is False
    assert r_unlinked.json()["deny_reason"] == "not_linked"

    # Bind u-alice and u-ext on feishu
    for uid, puid in (("u-alice", "ou_alice"), ("u-ext", "ou_ext")):
        channel_test_env["current_web_user"]["user_id"] = uid
        code = client.post(
            "/api/v1/dalton/channels/bind-codes", json={"platform": "feishu"}
        ).json()["code"]
        client.post(
            "/api/v1/dalton/channels/internal/bind-code/consume",
            headers=headers,
            json={
                "action": "bind",
                "platform": "feishu",
                "platform_user_id": puid,
                "code": code,
                "is_group": False,
            },
        )
    channel_test_env["current_web_user"]["user_id"] = "u-alice"

    # 2. External member in group chat -> external_member_group_forbidden
    r_ext_grp = client.post(
        "/api/v1/dalton/channels/internal/inbound/register-and-resolve",
        headers=headers,
        json={
            "platform": "feishu",
            "platform_user_id": "ou_ext",
            "chat_type": "group",
            "chat_address": "feishu:oc_semi",
            "thread_scope_key": "chat:oc_semi",
            "message_id": "om_ext_grp_1",
        },
    )
    assert r_ext_grp.status_code == 200
    assert r_ext_grp.json()["linked"] is True
    assert r_ext_grp.json()["allowed"] is False
    assert r_ext_grp.json()["deny_reason"] == "external_member_group_forbidden"

    # 3. u-alice DM inbound -> resolves to Home workspace, gen 1, and replays idempotently
    r_dm1 = client.post(
        "/api/v1/dalton/channels/internal/inbound/register-and-resolve",
        headers=headers,
        json={
            "platform": "feishu",
            "platform_user_id": "ou_alice",
            "chat_type": "dm",
            "chat_address": "feishu:@me",
            "thread_scope_key": "dm:ou_alice",
            "message_id": "om_alice_dm_1",
        },
    )
    assert r_dm1.status_code == 200
    dm1 = r_dm1.json()
    assert dm1["existing_status"] is None
    assert dm1["allowed"] is True
    assert dm1["workspace_id"] == get_home_workspace_id("u-alice")
    assert dm1["external_thread_id"] == "feishu:dm:ou_alice:gen:1"

    # Idempotent replay of om_alice_dm_1
    r_dm1_replay = client.post(
        "/api/v1/dalton/channels/internal/inbound/register-and-resolve",
        headers=headers,
        json={
            "platform": "feishu",
            "platform_user_id": "ou_alice",
            "chat_type": "dm",
            "chat_address": "feishu:@me",
            "thread_scope_key": "dm:ou_alice",
            "message_id": "om_alice_dm_1",
        },
    )
    assert r_dm1_replay.json()["existing_status"] == "pending"
    assert r_dm1_replay.json()["request_key"] == dm1["request_key"]

    # 3b. u-alice group inbound in feishu:oc_semi -> establishes group membership in dalton_channel_inbound_events
    r_grp1 = client.post(
        "/api/v1/dalton/channels/internal/inbound/register-and-resolve",
        headers=headers,
        json={
            "platform": "feishu",
            "platform_user_id": "ou_alice",
            "chat_type": "group",
            "chat_address": "feishu:oc_semi",
            "thread_scope_key": "chat:oc_semi",
            "message_id": "om_alice_grp_1",
        },
    )
    assert r_grp1.status_code == 200
    assert r_grp1.json()["allowed"] is True
    assert "dalton_group_chat:feishu:feishu:oc_semi" in store.advisory_locks

    # 4. I-3 session commands: workspace_list, workspace_switch (DM & Group), new, stop
    r_wlist = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_list",
            "platform": "feishu",
            "dalton_user_id": "u-alice",
            "chat_type": "dm",
            "scope_key": "dm:ou_alice",
        },
    )
    assert r_wlist.status_code == 200
    assert r_wlist.json()["ok"] is True
    assert any(
        w["workspace_id"] == ws_shared for w in r_wlist.json()["workspaces"]
    )

    r_wswitch_dm = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_switch",
            "platform": "feishu",
            "dalton_user_id": "u-alice",
            "chat_type": "dm",
            "scope_key": "dm:ou_alice",
            "workspace_id": ws_shared,
        },
    )
    assert r_wswitch_dm.json()["ok"] is True
    assert r_wswitch_dm.json()["generation"] == 2
    assert r_wswitch_dm.json()["external_thread_id"] == "feishu:dm:ou_alice:gen:2"

    # Seed group sessions for u-alice and u-bob in chat:oc_semi and chat:oc_semi:thread:t1
    store.session_generations[("feishu", "chat:oc_semi", "u-alice")] = {
        "platform": "feishu",
        "scope_key": "chat:oc_semi",
        "dalton_user_id": "u-alice",
        "generation": 1,
        "override_workspace_id": None,
        "pending_interrupt": {"interrupt_id": "int_1"},
        "updated_at": datetime.now(timezone.utc),
    }
    store.session_generations[("feishu", "chat:oc_semi:thread:t1", "u-bob")] = {
        "platform": "feishu",
        "scope_key": "chat:oc_semi:thread:t1",
        "dalton_user_id": "u-bob",
        "generation": 4,
        "override_workspace_id": None,
        "pending_interrupt": {"interrupt_id": "int_2"},
        "updated_at": datetime.now(timezone.utc),
    }

    r_wswitch_grp = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_switch",
            "platform": "feishu",
            "dalton_user_id": "u-alice",
            "chat_type": "group",
            "chat_address": "feishu:oc_semi",
            "chat_name": "半导体研究群",
            "scope_key": "chat:oc_semi",
            "workspace_id": ws_shared,
        },
    )
    assert r_wswitch_grp.json()["ok"] is True
    assert r_wswitch_grp.json()["generation"] == 2
    assert (
        store.session_generations[("feishu", "chat:oc_semi", "u-alice")][
            "pending_interrupt"
        ]
        is None
    )
    # Per-member group isolation: u-bob's session row in the same group is untouched
    assert (
        store.session_generations[("feishu", "chat:oc_semi:thread:t1", "u-bob")][
            "generation"
        ]
        == 4
    )
    assert store.session_generations[("feishu", "chat:oc_semi:thread:t1", "u-bob")][
        "pending_interrupt"
    ] == {"interrupt_id": "int_2"}

    # I-3 /new advances only operator's row
    r_new = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "new",
            "platform": "feishu",
            "dalton_user_id": "u-alice",
            "chat_type": "group",
            "scope_key": "chat:oc_semi",
        },
    )
    assert r_new.json()["ok"] is True
    assert r_new.json()["generation"] == 3
    assert (
        store.session_generations[("feishu", "chat:oc_semi:thread:t1", "u-bob")][
            "generation"
        ]
        == 4
    )

    # 5. I-5 PUT /internal/settings validation & CAS
    # External member group chat forbidden -> 400 with field
    r_ext_set = client.put(
        "/api/v1/dalton/channels/internal/settings",
        headers=headers,
        json={
            "user_id": "u-ext",
            "version": "v1",
            "settings": {
                "feishu": {
                    "preferred": "feishu:oc_semi",
                    "chats": {"feishu:oc_semi": {"workspace_id": None}},
                    "automation_output": {},
                    "agent_messages": {
                        "enabled": True,
                        "allowed": ["feishu:@me", "feishu:oc_semi"],
                    },
                }
            },
        },
    )
    assert r_ext_set.status_code == 400
    assert r_ext_set.json()["code"] == "invalid"
    assert any("field" in p for p in r_ext_set.json()["problems"])

    # Readonly/unauthorized workspace -> 400
    r_ro_set = client.put(
        "/api/v1/dalton/channels/internal/settings",
        headers=headers,
        json={
            "user_id": "u-alice",
            "version": "v1",
            "settings": {
                "feishu": {
                    "preferred": "feishu:@me",
                    "chats": {"feishu:oc_semi": {"workspace_id": ws_readonly}},
                    "automation_output": {},
                    "agent_messages": {"enabled": True, "allowed": ["feishu:@me"]},
                }
            },
        },
    )
    assert r_ro_set.status_code == 400
    assert r_ro_set.json()["problems"][0]["field"] == 'feishu.chats["feishu:oc_semi"].workspace_id'

    # Valid save with writable colleague workspace -> 200, version v2, non-empty changes
    r_ok_set = client.put(
        "/api/v1/dalton/channels/internal/settings",
        headers=headers,
        json={
            "user_id": "u-alice",
            "version": "v1",
            "settings": {
                "feishu": {
                    "preferred": "feishu:@me",
                    "chats": {
                        "feishu:oc_semi": {
                            "workspace_id": ws_shared,
                            "name": "半导体研究群",
                        }
                    },
                    "automation_output": {ws_shared: "feishu:oc_semi"},
                    "agent_messages": {
                        "enabled": True,
                        "allowed": ["feishu:@me", "feishu:oc_semi"],
                    },
                }
            },
        },
    )
    assert r_ok_set.status_code == 200
    assert r_ok_set.json()["version"] == "v2"
    assert len(r_ok_set.json()["changes"]) >= 1

    # Stale version -> 409 version_conflict
    r_conflict = client.put(
        "/api/v1/dalton/channels/internal/settings",
        headers=headers,
        json={
            "user_id": "u-alice",
            "version": "v1",
            "settings": r_ok_set.json()["settings"],
        },
    )
    assert r_conflict.status_code == 409
    assert r_conflict.json()["code"] == "version_conflict"

    # Clearing automation_output via address=null deletes the key and returns {address: null, name: null}
    r_clear_auto = client.put(
        "/api/v1/dalton/channels/internal/settings",
        headers=headers,
        json={
            "user_id": "u-alice",
            "workspace_id": ws_shared,
            "platform": "feishu",
            "address": None,
        },
    )
    assert r_clear_auto.status_code == 200
    assert r_clear_auto.json()["address"] is None
    assert r_clear_auto.json()["name"] is None
    assert (
        ws_shared
        not in r_clear_auto.json()["settings"]["feishu"]["automation_output"]
    )


def test_outbound_deliveries_progress_steers_recover_automation_and_weixin(
    channel_test_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify I-6, I-7, I-8, I-9, and §1.5 Weixin Admin QR endpoints."""
    client: TestClient = channel_test_env["client"]
    headers = channel_test_env["headers"]
    store: InMemoryChannelStore = channel_test_env["store"]
    writable_by_user = channel_test_env["writable_by_user"]

    ws_id = str(uuid4())
    thread_id = str(uuid4())
    run_id = str(uuid4())
    exec_id = str(uuid4())
    writable_by_user["u-alice"] = {ws_id: "Alice Workspace"}
    store.workspaces[ws_id] = {
        "workspace_id": UUID(ws_id),
        "user_id": "u-alice",
        "name": "Alice Workspace",
        "status": "running",
        "is_home": False,
    }

    # Bind u-alice on feishu
    code = client.post(
        "/api/v1/dalton/channels/bind-codes", json={"platform": "feishu"}
    ).json()["code"]
    client.post(
        "/api/v1/dalton/channels/internal/bind-code/consume",
        headers=headers,
        json={
            "action": "bind",
            "platform": "feishu",
            "platform_user_id": "ou_alice",
            "platform_username": "Alice",
            "code": code,
            "is_group": False,
        },
    )

    # Register inbound event & progress with thread_id, run_id, turn_index
    r_in = client.post(
        "/api/v1/dalton/channels/internal/inbound/register-and-resolve",
        headers=headers,
        json={
            "platform": "feishu",
            "platform_user_id": "ou_alice",
            "chat_type": "dm",
            "chat_address": "feishu:@me",
            "thread_scope_key": "dm:ou_alice",
            "message_id": "om_run_1",
        },
    )
    assert r_in.json()["allowed"] is True

    client.post(
        "/api/v1/dalton/channels/internal/inbound/progress",
        headers=headers,
        json={
            "platform": "feishu",
            "message_id": "om_run_1",
            "status": "streaming",
            "thread_id": thread_id,
            "run_id": run_id,
            "turn_index": 1,
            "fallback_pending": True,
            "thread_watch": {
                "thread_id": thread_id,
                "dalton_user_id": "u-alice",
                "platform": "feishu",
                "target_address": "feishu:@me",
                "scope_key": "dm:ou_alice",
                "generation": 1,
                "last_seen_turn_index": 1,
                "watch_active": True,
            },
        },
    )

    # I-6: Claim delivery for current turn (Scenario A2)
    dkey = f"tool:{run_id}:call_1"
    r_claim = client.post(
        "/api/v1/dalton/channels/internal/deliveries/authorize-and-claim",
        headers=headers,
        json={
            "delivery_key": dkey,
            "kind": "agent_send",
            "user_id": "u-alice",
            "thread_id": thread_id,
            "run_id": run_id,
            "platform": "feishu",
            "target": None,
            "has_non_empty_text": True,
            "total_chunks": 1,
        },
    )
    assert r_claim.status_code == 200
    assert r_claim.json()["claim_status"] == "claimed"
    assert r_claim.json()["is_current"] is True

    # Duplicate claim while in_flight -> in_flight_or_unknown
    r_claim_dup = client.post(
        "/api/v1/dalton/channels/internal/deliveries/authorize-and-claim",
        headers=headers,
        json={
            "delivery_key": dkey,
            "kind": "agent_send",
            "user_id": "u-alice",
            "thread_id": thread_id,
            "run_id": run_id,
        },
    )
    assert r_claim_dup.json()["claim_status"] == "in_flight_or_unknown"
    assert r_claim_dup.json()["code"] == "in_flight"

    # I-7 deliveries/progress -> marks sent and increments sent_to_current_count to 1
    first_resp = {"status": "sent", "address": "feishu:@me", "current": True}
    r_dprog = client.post(
        "/api/v1/dalton/channels/internal/deliveries/progress",
        headers=headers,
        json={
            "delivery_key": dkey,
            "sent_chunks": 1,
            "total_chunks": 1,
            "platform_message_ids": ["om_out_1"],
            "first_response_json": first_resp,
            "status": "sent",
        },
    )
    assert r_dprog.json()["ok"] is True
    assert r_dprog.json()["sent_to_current_count"] == 1

    # Duplicate claim after sent -> already_completed with first_response_json
    r_claim_done = client.post(
        "/api/v1/dalton/channels/internal/deliveries/authorize-and-claim",
        headers=headers,
        json={"delivery_key": dkey, "kind": "agent_send", "user_id": "u-alice"},
    )
    assert r_claim_done.json()["claim_status"] == "already_completed"
    assert r_claim_done.json()["first_response_json"] == first_resp

    # Scenario C: Proactive send to target not in agent_messages.allowed -> denied (not_allowed)
    r_proactive_denied = client.post(
        "/api/v1/dalton/channels/internal/deliveries/authorize-and-claim",
        headers=headers,
        json={
            "delivery_key": "tool:proactive:1",
            "kind": "agent_send",
            "user_id": "u-alice",
            "target": "feishu:oc_unlisted",
        },
    )
    assert r_proactive_denied.json()["claim_status"] == "denied"
    assert r_proactive_denied.json()["code"] == "not_allowed"

    # I-7 steers/reconcile: returned steer when run completed -> pending_resubmit with :returned: UUIDv5
    steer_msg_id = "om_steer_1"
    steer_req_key = str(
        uuid5(DALTON_CHANNEL_NAMESPACE, f"feishu:{steer_msg_id}")
    )
    store.inbound_events[("feishu", steer_msg_id)] = {
        "platform": "feishu",
        "message_id": steer_msg_id,
        "request_key": UUID(steer_req_key),
        "retry_request_key": None,
        "resubmitted_request_key": None,
        "steered_into_run_id": run_id,
        "dalton_user_id": "u-alice",
        "chat_type": "dm",
        "chat_address": "feishu:@me",
        "thread_scope_key": "dm:ou_alice",
        "external_thread_id": "feishu:dm:ou_alice:gen:1",
        "workspace_id": UUID(ws_id),
        "thread_id": UUID(thread_id),
        "run_id": None,
        "turn_index": None,
        "status": "steered",
        "fallback_pending": False,
        "sent_to_current_count": 0,
        "raw_payload": {},
        "uploaded_attachments": None,
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
    }
    store.hook_outbox[f"steer:{steer_req_key}"] = {
        "status": "done",
        "payload": {"outcome": "returned", "returned_run_id": run_id},
    }
    store.conversation_responses[run_id] = {"status": "completed"}

    r_rec = client.post(
        "/api/v1/dalton/channels/internal/steers/reconcile",
        headers=headers,
        json={"platform": "feishu", "message_id": steer_msg_id, "run_id": run_id},
    )
    assert r_rec.status_code == 200
    expected_resub = str(
        uuid5(DALTON_CHANNEL_NAMESPACE, f"feishu:{steer_msg_id}:returned:{run_id}")
    )
    assert r_rec.json()["reconcile_status"] == "pending_resubmit"
    assert r_rec.json()["resubmitted_request_key"] == expected_resub

    # I-7 recover: watch_reconnect vs startup
    bg_wakeup_run_id = str(uuid4())
    store.conversation_queries.append(
        {
            "thread_id": UUID(thread_id),
            "turn_index": 2,
            "type": "wakeup",
            "run_id": UUID(bg_wakeup_run_id),
        }
    )
    store.deliveries["in_flight_keep"] = {
        "delivery_key": "in_flight_keep",
        "status": "in_flight",
    }

    r_watch_rec = client.get(
        f"/api/v1/dalton/channels/internal/recover?mode=watch_reconnect&thread_id={thread_id}",
        headers=headers,
    )
    assert r_watch_rec.status_code == 200
    assert store.deliveries["in_flight_keep"]["status"] == "in_flight"
    assert any(
        b["run_id"] == bg_wakeup_run_id
        for b in r_watch_rec.json()["background_runs"]
    )

    r_startup_rec = client.get(
        "/api/v1/dalton/channels/internal/recover?mode=startup",
        headers=headers,
    )
    assert r_startup_rec.status_code == 200
    assert store.deliveries["in_flight_keep"]["status"] == "unknown"
    assert store.deliveries["in_flight_keep"]["error_code"] == "gateway_restarted"

    # I-8: Automation runs register & finish
    r_auto_reg = client.post(
        "/api/v1/dalton/channels/internal/automation-runs",
        headers=headers,
        json={
            "execution_id": exec_id,
            "user_id": "u-alice",
            "workspace_id": ws_id,
            "automation_name": "每日复盘",
            "entries": ["feishu"],
        },
    )
    assert r_auto_reg.status_code == 200
    assert r_auto_reg.json()["targets"] == [
        {
            "entry": "feishu",
            "address": "feishu:@me",
            "name": "Alice (feishu DM)",
            "ok": True,
            "message": None,
        }
    ]

    r_auto_404 = client.post(
        f"/api/v1/dalton/channels/internal/automation-runs/{uuid4()}/finish",
        headers=headers,
        json={"status": "completed", "final_text": "Report"},
    )
    assert r_auto_404.status_code == 404

    r_auto_fin1 = client.post(
        f"/api/v1/dalton/channels/internal/automation-runs/{exec_id}/finish",
        headers=headers,
        json={"status": "completed", "final_text": "Report"},
    )
    assert r_auto_fin1.status_code == 200
    assert r_auto_fin1.json()["status"] == "finishing"

    r_auto_fin2 = client.post(
        f"/api/v1/dalton/channels/internal/automation-runs/{exec_id}/finish",
        headers=headers,
        json={
            "status": "completed",
            "mark_finished": True,
            "targets": [
                {
                    "entry": "feishu",
                    "address": "feishu:@me",
                    "name": "Alice (feishu DM)",
                    "reached": True,
                    "via": "fallback",
                    "error": None,
                }
            ],
        },
    )
    assert r_auto_fin2.json()["status"] == "finished"

    # R12 (Codex #7): Already-finished run MUST NOT revert to 'finishing' when mark_finished=True
    # and targets is omitted, nor when mark_finished=False.
    r_auto_fin_again_no_targets = client.post(
        f"/api/v1/dalton/channels/internal/automation-runs/{exec_id}/finish",
        headers=headers,
        json={"status": "completed", "mark_finished": True},
    )
    assert r_auto_fin_again_no_targets.status_code == 200
    assert r_auto_fin_again_no_targets.json()["status"] == "finished"
    assert r_auto_fin_again_no_targets.json()["previous_status"] == "finished"
    assert len(r_auto_fin_again_no_targets.json()["targets"]) == 1

    r_auto_fin_again_false = client.post(
        f"/api/v1/dalton/channels/internal/automation-runs/{exec_id}/finish",
        headers=headers,
        json={"status": "completed", "mark_finished": False},
    )
    assert r_auto_fin_again_false.status_code == 200
    assert r_auto_fin_again_false.json()["status"] == "finished"

    # R12 (Codex #7): Omitting targets with mark_finished=True directly transitions to 'finished'
    # while preserving persisted targets.
    exec_id_2 = str(uuid4())
    r_reg_2 = client.post(
        "/api/v1/dalton/channels/internal/automation-runs",
        headers=headers,
        json={
            "execution_id": exec_id_2,
            "user_id": "u-alice",
            "automation_name": "omitted-targets-finish",
            "entries": ["feishu"],
        },
    )
    assert r_reg_2.status_code == 200
    r_fin_direct = client.post(
        f"/api/v1/dalton/channels/internal/automation-runs/{exec_id_2}/finish",
        headers=headers,
        json={"status": "completed", "mark_finished": True},
    )
    assert r_fin_direct.status_code == 200
    assert r_fin_direct.json()["status"] == "finished"
    assert r_fin_direct.json()["previous_status"] == "registered"
    assert len(r_fin_direct.json()["targets"]) == 1

    # BW2: mark_finished=True MUST keep status='finishing' while an `:charts` delivery
    # for the execution is still `in_flight`, and once settled only the first caller writes
    # `finished` without a later caller overwriting persisted targets.
    exec_id_3 = str(uuid4())
    r_reg_3 = client.post(
        "/api/v1/dalton/channels/internal/automation-runs",
        headers=headers,
        json={
            "execution_id": exec_id_3,
            "user_id": "u-alice",
            "automation_name": "concurrent-charts-guard",
            "entries": ["feishu"],
        },
    )
    assert r_reg_3.status_code == 200
    r_claim_3 = client.post(
        f"/api/v1/dalton/channels/internal/automation-runs/{exec_id_3}/finish",
        headers=headers,
        json={"status": "completed", "mark_finished": False},
    )
    assert r_claim_3.status_code == 200
    assert r_claim_3.json()["status"] == "finishing"

    charts_key_3 = f"automation:{exec_id_3}:feishu:charts"
    store.deliveries[charts_key_3] = {
        "delivery_key": charts_key_3,
        "execution_id": exec_id_3,
        "kind": "automation",
        "platform": "feishu",
        "target_address": "feishu:@me",
        "status": "in_flight",
    }
    r_blocked_finish = client.post(
        f"/api/v1/dalton/channels/internal/automation-runs/{exec_id_3}/finish",
        headers=headers,
        json={
            "status": "completed",
            "mark_finished": True,
            "targets": [
                {
                    "entry": "feishu",
                    "address": "feishu:@me",
                    "name": "Alice (feishu DM)",
                    "reached": False,
                    "via": None,
                    "error": "premature",
                }
            ],
        },
    )
    assert r_blocked_finish.status_code == 200
    assert r_blocked_finish.json()["status"] == "finishing"
    assert store.automation_runs[exec_id_3]["status"] == "finishing"

    # Once `:charts` settles to `sent`, the legitimate finisher transitions `finishing -> finished`,
    # and a subsequent concurrent `mark_finished=True` cannot overwrite the persisted targets.
    store.deliveries[charts_key_3]["status"] = "sent"
    r_settled_finish = client.post(
        f"/api/v1/dalton/channels/internal/automation-runs/{exec_id_3}/finish",
        headers=headers,
        json={
            "status": "completed",
            "mark_finished": True,
            "targets": [
                {
                    "entry": "feishu",
                    "address": "feishu:@me",
                    "name": "Alice (feishu DM)",
                    "reached": True,
                    "via": "fallback",
                    "error": None,
                }
            ],
        },
    )
    assert r_settled_finish.status_code == 200
    assert r_settled_finish.json()["status"] == "finished"
    assert r_settled_finish.json()["previous_status"] == "finishing"

    r_late_overwrite = client.post(
        f"/api/v1/dalton/channels/internal/automation-runs/{exec_id_3}/finish",
        headers=headers,
        json={
            "status": "completed",
            "mark_finished": True,
            "targets": [
                {
                    "entry": "feishu",
                    "address": "feishu:@me",
                    "name": "Alice (feishu DM)",
                    "reached": False,
                    "via": None,
                    "error": "late overwrite must be ignored",
                }
            ],
        },
    )
    assert r_late_overwrite.status_code == 200
    assert r_late_overwrite.json()["status"] == "finished"
    assert r_late_overwrite.json()["previous_status"] == "finished"
    assert r_late_overwrite.json()["targets"][0]["reached"] is True
    assert r_late_overwrite.json()["targets"][0]["error"] is None

    # §6.1: Legacy singleton /internal/weixin-state is removed (404)
    assert (
        client.get(
            "/api/v1/dalton/channels/internal/weixin-state", headers=headers
        ).status_code
        == 404
    )
    assert (
        client.put(
            "/api/v1/dalton/channels/internal/weixin-state",
            headers=headers,
            json={"ilink_bot_id": "bot_123"},
        ).status_code
        == 404
    )

    # §3.1 (2): Admin overview restricts non-admin with 403; personal QR start is open to team members
    channel_test_env["current_web_user"]["user_id"] = "u-alice"
    r_admin_denied = client.get("/api/v1/dalton/channels/weixin/admin/overview")
    assert r_admin_denied.status_code == 403
    assert r_admin_denied.json()["detail"] == {
        "code": "admin_required",
        "message": "Only admin users can manage team Weixin channel settings.",
    }

    async def _fake_proxy(
        method: str, subpath: str, *, user_id: str, **kwargs: Any
    ) -> dict[str, Any]:
        return {"proxied": subpath, "user_id": user_id}

    monkeypatch.setattr(
        ch_router_mod,
        "_proxy_to_gateway_weixin",
        create_autospec(
            ch_router_mod._proxy_to_gateway_weixin, side_effect=_fake_proxy
        ),
    )
    r_qr_member = client.post("/api/v1/dalton/channels/weixin/qrcode/start")
    assert r_qr_member.status_code == 200
    assert r_qr_member.json()["proxied"] == "/internal/weixin/qrcode/start"
    assert r_qr_member.json()["user_id"] == "u-alice"

    # Admin user can also start QR login
    channel_test_env["current_web_user"]["user_id"] = "u-admin"
    r_qr_start = client.post("/api/v1/dalton/channels/weixin/qrcode/start")
    assert r_qr_start.status_code == 200
    assert r_qr_start.json()["proxied"] == "/internal/weixin/qrcode/start"
    assert r_qr_start.json()["user_id"] == "u-admin"


def test_round2_review_fixes_group_permissions_generations_locks_unknown_and_credit_steer(
    channel_test_env: dict[str, Any],
) -> None:
    """Verify Round 2 review fixes (Decisions 2, 3, 4, 5, 6, 7, 8):
    - Decision 2: Web `PUT /settings` requires admin or group inbound membership (403 for non-member);
      `GET /bindings` filters `chat_bindings` by the same rule and omits `weixin_context_token`;
    - Decision 3: First-time group bind, workspace change, and group deletion via I-5 / Web settings
      all advance group session generations (`chat:<id>` and `chat:<id>:thread:%`), and deletion removes
      the `dalton_channel_chat_bindings` row;
    - Decision 4: I-1 group read acquires the same per-group advisory lock (`dalton_group_chat:<platform>:<address>`)
      as I-3, I-5, and Web settings;
    - Decision 5: `unknown` current-turn text delivery sets `has_in_flight_or_unknown_current_text=True` in I-7
      and blocks `fallback:<run_id>` claim (`claim_status="denied"`) in I-6;
    - Decision 6: `create_bind_code` acquires `dalton_bind_code:<user_id>:<platform>` advisory lock and keeps
      at most one active unused code;
    - Decision 7: Credit supplement steer (`credit_steer_request_key`) with no `hook_outbox` row stays
      `still_pending` (`fallback_pending=True`) while the run is `in_progress` or lacks `run_id`, and only
      settles when the run reaches a terminal status;
    - Decision 8: I-8 and I-6 Scenario B share `_verify_group_target_deliverable` (requiring both
      `dalton_channel_chat_bindings` and `user_settings.apps[platform].chats`).
    """
    client: TestClient = channel_test_env["client"]
    headers = channel_test_env["headers"]
    store: InMemoryChannelStore = channel_test_env["store"]
    writable_by_user = channel_test_env["writable_by_user"]

    ws_a = str(uuid4())
    ws_b = str(uuid4())
    for wid, wname in ((ws_a, "Workspace A"), (ws_b, "Workspace B")):
        store.workspaces[wid] = {
            "workspace_id": UUID(wid),
            "user_id": "u-alice",
            "name": wname,
            "status": "running",
            "is_home": False,
        }
    writable_by_user["u-alice"] = {ws_a: "Workspace A", ws_b: "Workspace B"}
    writable_by_user["u-bob"] = {ws_a: "Workspace A", ws_b: "Workspace B"}
    writable_by_user["u-admin"] = {ws_a: "Workspace A", ws_b: "Workspace B"}

    # Bind u-alice, u-bob, u-admin on feishu; also bind u-alice on weixin with a context token
    for uid, puid in (("u-alice", "ou_alice"), ("u-bob", "ou_bob"), ("u-admin", "ou_admin")):
        channel_test_env["current_web_user"]["user_id"] = uid
        store.advisory_locks.clear()
        code_resp = client.post(
            "/api/v1/dalton/channels/bind-codes", json={"platform": "feishu"}
        ).json()
        # Decision 6: advisory lock acquired on create_bind_code
        assert f"dalton_bind_code:{uid}:feishu" in store.advisory_locks
        client.post(
            "/api/v1/dalton/channels/internal/bind-code/consume",
            headers=headers,
            json={
                "action": "bind",
                "platform": "feishu",
                "platform_user_id": puid,
                "code": code_resp["code"],
                "is_group": False,
            },
        )

    channel_test_env["current_web_user"]["user_id"] = "u-alice"
    r_wx_bind_code = client.post(
        "/api/v1/dalton/channels/bind-codes", json={"platform": "weixin"}
    )
    assert r_wx_bind_code.status_code == 400
    assert r_wx_bind_code.json()["code"] == "weixin_uses_qr_login"

    # Seed u-alice's active personal Weixin account in multi-account table
    wx_acc_id = str(uuid4())
    store.weixin_accounts[wx_acc_id] = {
        "account_id": wx_acc_id,
        "user_id": "u-alice",
        "ilink_bot_id": "bot-alice@im.wechat",
        "ilink_user_id": "wx_alice",
        "prev_ilink_user_id": None,
        "ilink_username": "Alice WX",
        "status": "active",
        "prev_status": None,
        "disabled_reason": None,
        "bot_generation": 1,
        "last_inbound_at": datetime.now(timezone.utc),
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
    }

    # Web GET /bindings and I-4 project Weixin from dalton_channel_weixin_accounts without secrets
    r_web_bindings = client.get("/api/v1/dalton/channels/bindings")
    assert r_web_bindings.status_code == 200
    assert "weixin_context_token" not in r_web_bindings.json()["identities"]["weixin"]
    assert r_web_bindings.json()["identities"]["weixin"]["platform_user_id"] == "wx_alice"
    r_internal_state = client.get(
        "/api/v1/dalton/channels/internal/state?user_id=u-alice", headers=headers
    )
    assert r_internal_state.status_code == 200
    assert r_internal_state.json()["identities"]["weixin"]["platform_user_id"] == "wx_alice"

    # u-alice sends an inbound message in group feishu:oc_grp1 (u-bob has NEVER sent a message in feishu:oc_grp1)
    store.advisory_locks.clear()
    r_in_grp = client.post(
        "/api/v1/dalton/channels/internal/inbound/register-and-resolve",
        headers=headers,
        json={
            "platform": "feishu",
            "platform_user_id": "ou_alice",
            "chat_type": "group",
            "chat_address": "feishu:oc_grp1",
            "thread_scope_key": "chat:oc_grp1",
            "message_id": "om_grp1_msg1",
        },
    )
    assert r_in_grp.json()["allowed"] is True
    assert r_in_grp.json()["generation"] == 1
    # Decision 4: I-1 acquired the group chat advisory lock
    assert "dalton_group_chat:feishu:feishu:oc_grp1" in store.advisory_locks

    # Seed a sub-thread generation row for u-bob in chat:oc_grp1:thread:sub1 at generation 2
    store.session_generations[("feishu", "chat:oc_grp1:thread:sub1", "u-bob")] = {
        "platform": "feishu",
        "scope_key": "chat:oc_grp1:thread:sub1",
        "dalton_user_id": "u-bob",
        "generation": 2,
        "override_workspace_id": None,
        "pending_interrupt": {"interrupt_id": "i1"},
        "updated_at": datetime.now(timezone.utc),
    }

    # Decision 2 (1): Non-member u-bob tries to bind feishu:oc_grp1 via Web PUT /settings -> 403!
    channel_test_env["current_web_user"]["user_id"] = "u-bob"
    r_bob_forbidden = client.put(
        "/api/v1/dalton/channels/settings",
        json={
            "version": "v1",
            "settings": {
                "feishu": {
                    "preferred": "feishu:@me",
                    "chats": {"feishu:oc_grp1": {"workspace_id": ws_a, "name": "Grp 1"}},
                    "automation_output": {},
                    "agent_messages": {"enabled": True, "allowed": ["feishu:@me"]},
                }
            },
        },
    )
    assert r_bob_forbidden.status_code == 403

    # Decision 2 (1) & CH-1 Requirement #3: Member u-alice binds feishu:oc_grp1 for the FIRST time via Web PUT /settings -> 200,
    # updates dalton_channel_chat_bindings, and keeps personal session generations independent!
    channel_test_env["current_web_user"]["user_id"] = "u-alice"
    alice_ver = r_web_bindings.json()["settings"]["version"]
    r_alice_first_bind = client.put(
        "/api/v1/dalton/channels/settings",
        json={
            "version": alice_ver,
            "settings": {
                "feishu": {
                    "preferred": "feishu:@me",
                    "chats": {"feishu:oc_grp1": {"workspace_id": ws_a, "name": "Grp 1"}},
                    "automation_output": {},
                    "agent_messages": {"enabled": True, "allowed": ["feishu:@me"]},
                }
            },
        },
    )
    assert r_alice_first_bind.status_code == 200
    assert str(store.chat_bindings[("feishu", "feishu:oc_grp1")]["workspace_id"]) == ws_a
    assert (
        store.session_generations[("feishu", "chat:oc_grp1", "u-alice")]["generation"]
        == 1
    )
    assert (
        store.session_generations[("feishu", "chat:oc_grp1:thread:sub1", "u-bob")][
            "generation"
        ]
        == 2
    )
    assert store.session_generations[("feishu", "chat:oc_grp1:thread:sub1", "u-bob")][
        "pending_interrupt"
    ] == {"interrupt_id": "i1"}

    # Decision 2 (2): GET /bindings visibility:
    # - u-bob (non-member) does NOT see feishu:oc_grp1 in chat_bindings;
    # - u-alice (member) and u-admin (admin) DO see feishu:oc_grp1 in chat_bindings.
    channel_test_env["current_web_user"]["user_id"] = "u-bob"
    bob_bindings = client.get("/api/v1/dalton/channels/bindings").json()["chat_bindings"]
    assert all(b["chat_address"] != "feishu:oc_grp1" for b in bob_bindings)

    channel_test_env["current_web_user"]["user_id"] = "u-alice"
    alice_bindings = client.get("/api/v1/dalton/channels/bindings").json()["chat_bindings"]
    assert any(b["chat_address"] == "feishu:oc_grp1" for b in alice_bindings)

    channel_test_env["current_web_user"]["user_id"] = "u-admin"
    admin_bindings = client.get("/api/v1/dalton/channels/bindings").json()["chat_bindings"]
    assert any(b["chat_address"] == "feishu:oc_grp1" for b in admin_bindings)

    # Decision 8: Group exists in dalton_channel_chat_bindings (bound by u-alice),
    # but is NOT in u-bob's user_settings.apps.feishu.chats -> BOTH I-8 and I-6 Scenario B reject it!
    exec_bob = str(uuid4())
    r_i8_bob = client.post(
        "/api/v1/dalton/channels/internal/automation-runs",
        headers=headers,
        json={
            "execution_id": exec_bob,
            "user_id": "u-bob",
            "workspace_id": ws_a,
            "automation_name": "Bob Auto",
            "entries": ["feishu:oc_grp1"],
        },
    )
    assert r_i8_bob.status_code == 200
    assert r_i8_bob.json()["targets"][0]["ok"] is False

    # Changing group notification workspace (ws_a -> ws_b) updates chat_bindings without advancing personal generations
    channel_test_env["current_web_user"]["user_id"] = "u-alice"
    r_alice_change_ws = client.put(
        "/api/v1/dalton/channels/settings",
        json={
            "version": r_alice_first_bind.json()["version"],
            "settings": {
                "feishu": {
                    "preferred": "feishu:@me",
                    "chats": {"feishu:oc_grp1": {"workspace_id": ws_b, "name": "Grp 1"}},
                    "automation_output": {},
                    "agent_messages": {"enabled": True, "allowed": ["feishu:@me"]},
                }
            },
        },
    )
    assert r_alice_change_ws.status_code == 200
    assert str(store.chat_bindings[("feishu", "feishu:oc_grp1")]["workspace_id"]) == ws_b
    assert (
        store.session_generations[("feishu", "chat:oc_grp1", "u-alice")]["generation"]
        == 1
    )
    assert (
        store.session_generations[("feishu", "chat:oc_grp1:thread:sub1", "u-bob")][
            "generation"
        ]
        == 2
    )

    # Deleting group from settings removes dalton_channel_chat_bindings row without advancing personal generations
    r_alice_del_grp = client.put(
        "/api/v1/dalton/channels/settings",
        json={
            "version": r_alice_change_ws.json()["version"],
            "settings": {
                "feishu": {
                    "preferred": "feishu:@me",
                    "chats": {},
                    "automation_output": {},
                    "agent_messages": {"enabled": True, "allowed": ["feishu:@me"]},
                }
            },
        },
    )
    assert r_alice_del_grp.status_code == 200
    assert ("feishu", "feishu:oc_grp1") not in store.chat_bindings
    assert (
        store.session_generations[("feishu", "chat:oc_grp1", "u-alice")]["generation"]
        == 1
    )
    assert (
        store.session_generations[("feishu", "chat:oc_grp1:thread:sub1", "u-bob")][
            "generation"
        ]
        == 2
    )

    # Decision 5: `unknown` current-turn text delivery is reported by I-7 and blocks `fallback:<run_id>` in I-6
    run_unk = str(uuid4())
    thread_unk = str(uuid4())
    client.post(
        "/api/v1/dalton/channels/internal/inbound/progress",
        headers=headers,
        json={
            "platform": "feishu",
            "message_id": "om_grp1_msg1",
            "status": "streaming",
            "thread_id": thread_unk,
            "run_id": run_unk,
            "turn_index": 1,
            "fallback_pending": True,
        },
    )
    dkey_unk = f"tool:{run_unk}:call_unk"
    client.post(
        "/api/v1/dalton/channels/internal/deliveries/authorize-and-claim",
        headers=headers,
        json={
            "delivery_key": dkey_unk,
            "kind": "agent_send",
            "user_id": "u-alice",
            "thread_id": thread_unk,
            "run_id": run_unk,
            "platform": "feishu",
            "has_non_empty_text": True,
            "total_chunks": 2,
        },
    )
    client.post(
        "/api/v1/dalton/channels/internal/deliveries/progress",
        headers=headers,
        json={
            "delivery_key": dkey_unk,
            "sent_chunks": 1,
            "total_chunks": 2,
            "status": "unknown",
            "error_code": "gateway_restarted",
        },
    )
    r_prog_unk = client.post(
        "/api/v1/dalton/channels/internal/inbound/progress",
        headers=headers,
        json={
            "platform": "feishu",
            "message_id": "om_grp1_msg1",
            "run_id": run_unk,
        },
    )
    assert r_prog_unk.status_code == 200
    assert r_prog_unk.json()["has_unknown_current_text"] is True
    assert r_prog_unk.json()["has_in_flight_or_unknown_current_text"] is True

    r_fb_denied = client.post(
        "/api/v1/dalton/channels/internal/deliveries/authorize-and-claim",
        headers=headers,
        json={
            "delivery_key": f"fallback:{run_unk}",
            "kind": "fallback",
            "user_id": "u-alice",
            "thread_id": thread_unk,
            "run_id": run_unk,
            "platform": "feishu",
            "has_non_empty_text": True,
            "total_chunks": 1,
        },
    )
    assert r_fb_denied.status_code == 200
    assert r_fb_denied.json()["claim_status"] == "denied"
    assert r_fb_denied.json()["code"] == "unknown_delivery_blocks_fallback"

    # Decision 7: Credit supplement steer with no outbox row yet stays `still_pending` while run is in_progress,
    # and only settles when the run reaches a terminal status.
    credit_mid = "om_credit_steer_1"
    credit_run_id = str(uuid4())
    credit_req_key = str(uuid5(DALTON_CHANNEL_NAMESPACE, f"feishu:{credit_mid}"))
    store.inbound_events[("feishu", credit_mid)] = {
        "platform": "feishu",
        "message_id": credit_mid,
        "request_key": UUID(credit_req_key),
        "retry_request_key": None,
        "resubmitted_request_key": None,
        "steered_into_run_id": credit_run_id,
        "dalton_user_id": "u-alice",
        "chat_type": "dm",
        "chat_address": "feishu:@me",
        "thread_scope_key": "dm:ou_alice",
        "external_thread_id": "feishu:dm:ou_alice:gen:1",
        "workspace_id": UUID(ws_a),
        "thread_id": UUID(thread_unk),
        "run_id": credit_run_id,
        "turn_index": 1,
        "status": "streaming",
        "fallback_pending": True,
        "sent_to_current_count": 0,
        "raw_payload": {
            "credit_steer_request_key": str(uuid4()),
            "credit_steer_state": "pending",
        },
        "uploaded_attachments": None,
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
    }
    store.conversation_responses[credit_run_id] = {"status": "in_progress"}

    r_rec_live = client.post(
        "/api/v1/dalton/channels/internal/steers/reconcile",
        headers=headers,
        json={"platform": "feishu", "message_id": credit_mid, "run_id": credit_run_id},
    )
    assert r_rec_live.status_code == 200
    assert r_rec_live.json()["reconcile_status"] == "still_pending"
    assert store.inbound_events[("feishu", credit_mid)]["fallback_pending"] is True
    assert store.inbound_events[("feishu", credit_mid)]["status"] == "streaming"

    # Once run finishes as 'completed', reconcile_steer transitions it to pending_resubmit
    store.conversation_responses[credit_run_id] = {"status": "completed"}
    r_rec_done = client.post(
        "/api/v1/dalton/channels/internal/steers/reconcile",
        headers=headers,
        json={"platform": "feishu", "message_id": credit_mid, "run_id": credit_run_id},
    )
    assert r_rec_done.status_code == 200
    assert r_rec_done.json()["reconcile_status"] == "pending_resubmit"
    assert store.inbound_events[("feishu", credit_mid)]["fallback_pending"] is False
    assert (
        store.inbound_events[("feishu", credit_mid)]["raw_payload"]["credit_steer_state"]
        == "resubmitted"
    )


def test_round3_review_fixes_unit(channel_test_env):
    """Covers Round 3 review fixes:
    1. Group membership check strictly matches current bound `platform_user_id` against `raw_payload->>'platform_user_id'` (rebound identity cannot manage/view old group);
    2. Saving settings only processes groups changed in THIS submission relative to the user's previously saved `chats`, comparing against global binding (`dalton_channel_chat_bindings`):
       - Unchanged groups in `chats` (e.g. saving `automation_output` or re-saving unchanged settings) never touch global binding or generations;
       - Added/modified group with the SAME workspace as current global binding does NOT advance generations or clear `pending_interrupt`;
       - Deleted group only deletes global binding and advances generations if current global binding still matches the workspace in this user's old settings;
    3. Internal member who has spoken in a group sees it in `GET /bindings` (`chat_bindings`) even without write permission on the bound workspace;
    4. I-1 replay returns the creation-time `generation` recorded on the row (`raw_payload["generation"]`), consistent with `external_thread_id` and `workspace_id`.
    """
    client = channel_test_env["client"]
    store: InMemoryChannelStore = channel_test_env["store"]
    headers = channel_test_env["headers"]

    ws_1 = str(uuid4())
    ws_2 = str(uuid4())
    store.workspaces[ws_1] = {
        "workspace_id": UUID(ws_1),
        "user_id": "u-alice",
        "name": "WS 1",
        "status": "running",
    }
    store.workspaces[ws_2] = {
        "workspace_id": UUID(ws_2),
        "user_id": "u-alice",
        "name": "WS 2",
        "status": "running",
    }
    channel_test_env["writable_by_user"]["u-alice"] = {ws_1: "WS 1", ws_2: "WS 2"}
    channel_test_env["writable_by_user"]["u-bob"] = {ws_1: "WS 1", ws_2: "WS 2"}
    # u-carol is an internal member with NO write access to ws_1 or ws_2
    channel_test_env["writable_by_user"]["u-carol"] = {}
    channel_test_env["tiers"]["u-alice"] = "internal"
    channel_test_env["tiers"]["u-bob"] = "internal"
    channel_test_env["tiers"]["u-carol"] = "internal"

    for uid, puid in [
        ("u-alice", "ou_alice"),
        ("u-bob", "ou_bob"),
        ("u-carol", "ou_carol"),
    ]:
        channel_test_env["current_web_user"]["user_id"] = uid
        code = client.post(
            "/api/v1/dalton/channels/bind-codes", json={"platform": "feishu"}
        ).json()["code"]
        client.post(
            "/api/v1/dalton/channels/internal/bind-code/consume",
            headers=headers,
            json={
                "action": "bind",
                "platform": "feishu",
                "platform_user_id": puid,
                "code": code,
                "is_group": False,
            },
        )

    # All three speak in feishu:oc_r3_grp
    for idx, puid in enumerate(["ou_alice", "ou_bob", "ou_carol"], start=1):
        r_in = client.post(
            "/api/v1/dalton/channels/internal/inbound/register-and-resolve",
            headers=headers,
            json={
                "platform": "feishu",
                "platform_user_id": puid,
                "chat_type": "group",
                "chat_address": "feishu:oc_r3_grp",
                "thread_scope_key": "chat:oc_r3_grp",
                "message_id": f"om_r3_init_{idx}",
            },
        )
        assert r_in.status_code == 200
        assert r_in.json()["generation"] == 1

    # Alice binds feishu:oc_r3_grp -> ws_1 via Web PUT /settings (updates chat_bindings; personal generations stay 1)
    channel_test_env["current_web_user"]["user_id"] = "u-alice"
    v_alice_0 = client.get("/api/v1/dalton/channels/bindings").json()["settings"]["version"]
    r_alice_bind = client.put(
        "/api/v1/dalton/channels/settings",
        json={
            "version": v_alice_0,
            "settings": {
                "feishu": {
                    "preferred": "feishu:@me",
                    "chats": {"feishu:oc_r3_grp": {"workspace_id": ws_1, "name": "R3 Grp"}},
                    "automation_output": {},
                    "agent_messages": {"enabled": True, "allowed": ["feishu:@me"]},
                }
            },
        },
    )
    assert r_alice_bind.status_code == 200
    assert str(store.chat_bindings[("feishu", "feishu:oc_r3_grp")]["workspace_id"]) == ws_1
    assert (
        store.session_generations[("feishu", "chat:oc_r3_grp", "u-alice")]["generation"]
        == 1
    )
    assert (
        store.session_generations[("feishu", "chat:oc_r3_grp", "u-bob")]["generation"]
        == 1
    )

    # Alice advances her personal generation in chat:oc_r3_grp (1 -> 2) via /new
    r_alice_new = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "new",
            "platform": "feishu",
            "dalton_user_id": "u-alice",
            "chat_type": "group",
            "chat_address": "feishu:oc_r3_grp",
            "scope_key": "chat:oc_r3_grp",
        },
    )
    assert r_alice_new.status_code == 200
    assert (
        store.session_generations[("feishu", "chat:oc_r3_grp", "u-alice")]["generation"]
        == 2
    )

    # Decision 4: Replaying I-1 for om_r3_init_1 AFTER generation advanced to 2 still returns generation == 1
    # (consistent with external_thread_id and workspace_id recorded at creation time)
    r_replay = client.post(
        "/api/v1/dalton/channels/internal/inbound/register-and-resolve",
        headers=headers,
        json={
            "platform": "feishu",
            "platform_user_id": "ou_alice",
            "chat_type": "group",
            "chat_address": "feishu:oc_r3_grp",
            "thread_scope_key": "chat:oc_r3_grp",
            "message_id": "om_r3_init_1",
        },
    )
    assert r_replay.status_code == 200
    assert r_replay.json()["existing_status"] == "pending"
    assert r_replay.json()["generation"] == 1
    assert r_replay.json()["external_thread_id"].endswith(":gen:1")

    # Decision 3: u-carol (spoke in group, NO write access to ws_1) CAN see feishu:oc_r3_grp in GET /bindings chat_bindings
    channel_test_env["current_web_user"]["user_id"] = "u-carol"
    carol_bindings = client.get("/api/v1/dalton/channels/bindings").json()["chat_bindings"]
    assert any(
        b["chat_address"] == "feishu:oc_r3_grp" and b["workspace_id"] == ws_1
        for b in carol_bindings
    )

    # Decision 2 (a): Set a pending_interrupt on Bob's group session, then Bob adds feishu:oc_r3_grp -> ws_1
    # (same workspace as current global binding) in Bob's own settings.
    # Global binding is already ws_1 -> MUST NOT advance generations and MUST NOT clear pending_interrupt!
    store.session_generations[("feishu", "chat:oc_r3_grp", "u-bob")][
        "pending_interrupt"
    ] = {"interrupt_id": "int_keep"}
    channel_test_env["current_web_user"]["user_id"] = "u-bob"
    v_bob_0 = client.get("/api/v1/dalton/channels/bindings").json()["settings"]["version"]
    r_bob_same_ws = client.put(
        "/api/v1/dalton/channels/settings",
        json={
            "version": v_bob_0,
            "settings": {
                "feishu": {
                    "preferred": "feishu:@me",
                    "chats": {"feishu:oc_r3_grp": {"workspace_id": ws_1, "name": "R3 Grp"}},
                    "automation_output": {},
                    "agent_messages": {"enabled": True, "allowed": ["feishu:@me"]},
                }
            },
        },
    )
    assert r_bob_same_ws.status_code == 200
    assert (
        store.session_generations[("feishu", "chat:oc_r3_grp", "u-bob")]["generation"]
        == 1
    )
    assert store.session_generations[("feishu", "chat:oc_r3_grp", "u-bob")][
        "pending_interrupt"
    ] == {"interrupt_id": "int_keep"}

    # Decision 2 (b): Bob switches his personal session in chat:oc_r3_grp to ws_2 via I-3 `/workspace`
    # (advances ONLY Bob's personal generation 1 -> 2, leaving Alice's generation at 2 and global chat_bindings at ws_1),
    # and then Bob updates group notification binding to ws_2 via PUT /settings (updating global chat_bindings to ws_2
    # while Alice's saved settings still have feishu:oc_r3_grp -> ws_1).
    r_slash_sw = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_switch",
            "platform": "feishu",
            "dalton_user_id": "u-bob",
            "chat_type": "group",
            "chat_address": "feishu:oc_r3_grp",
            "chat_id": "oc_r3_grp",
            "scope_key": "chat:oc_r3_grp",
            "workspace_id": ws_2,
        },
    )
    assert r_slash_sw.status_code == 200
    assert r_slash_sw.json()["ok"] is True
    assert (
        store.session_generations[("feishu", "chat:oc_r3_grp", "u-bob")]["generation"]
        == 2
    )
    assert (
        store.session_generations[("feishu", "chat:oc_r3_grp", "u-alice")]["generation"]
        == 2
    )
    assert str(store.chat_bindings[("feishu", "feishu:oc_r3_grp")]["workspace_id"]) == ws_1

    r_bob_grp_ws2 = client.put(
        "/api/v1/dalton/channels/settings",
        json={
            "version": r_bob_same_ws.json()["version"],
            "settings": {
                "feishu": {
                    "preferred": "feishu:@me",
                    "chats": {"feishu:oc_r3_grp": {"workspace_id": ws_2, "name": "R3 Grp"}},
                    "automation_output": {},
                    "agent_messages": {"enabled": True, "allowed": ["feishu:@me"]},
                }
            },
        },
    )
    assert r_bob_grp_ws2.status_code == 200
    assert str(store.chat_bindings[("feishu", "feishu:oc_r3_grp")]["workspace_id"]) == ws_2

    # Alice updates automation_output only (her chats still has feishu:oc_r3_grp -> ws_1 unchanged relative to her last save).
    # Must NOT overwrite global binding back to ws_1 and must NOT advance generations!
    channel_test_env["current_web_user"]["user_id"] = "u-alice"
    r_alice_auto = client.put(
        "/api/v1/dalton/channels/settings",
        json={
            "workspace_id": ws_1,
            "platform": "feishu",
            "address": "feishu:@me",
        },
    )
    assert r_alice_auto.status_code == 200
    assert str(store.chat_bindings[("feishu", "feishu:oc_r3_grp")]["workspace_id"]) == ws_2
    assert (
        store.session_generations[("feishu", "chat:oc_r3_grp", "u-alice")]["generation"]
        == 2
    )

    # Decision 2 (c): Alice now deletes feishu:oc_r3_grp from her own settings.
    # Because global binding is ws_2 (updated by Bob), NOT ws_1 (Alice's old setting),
    # deleting from Alice's settings only removes it from Alice's settings and does NOT delete global binding ws_2 or advance generations!
    r_alice_del_stale = client.put(
        "/api/v1/dalton/channels/settings",
        json={
            "version": r_alice_auto.json()["version"],
            "settings": {
                "feishu": {
                    "preferred": "feishu:@me",
                    "chats": {},
                    "automation_output": {ws_1: "feishu:@me"},
                    "agent_messages": {"enabled": True, "allowed": ["feishu:@me"]},
                }
            },
        },
    )
    assert r_alice_del_stale.status_code == 200
    assert ("feishu", "feishu:oc_r3_grp") in store.chat_bindings
    assert str(store.chat_bindings[("feishu", "feishu:oc_r3_grp")]["workspace_id"]) == ws_2
    assert (
        store.session_generations[("feishu", "chat:oc_r3_grp", "u-alice")]["generation"]
        == 2
    )

    # Decision 1: Alice unbinds ou_alice and binds a new Feishu account ou_alice_2 that has NEVER spoken in feishu:oc_r3_grp.
    # Even though dalton_channel_inbound_events has old rows with dalton_user_id == 'u-alice',
    # Alice's current bound identity ou_alice_2 has not spoken in feishu:oc_r3_grp -> cannot see it in GET /bindings and gets 403 on PUT /settings!
    client.delete("/api/v1/dalton/channels/bindings/feishu")
    code_a2 = client.post(
        "/api/v1/dalton/channels/bind-codes", json={"platform": "feishu"}
    ).json()["code"]
    client.post(
        "/api/v1/dalton/channels/internal/bind-code/consume",
        headers=headers,
        json={
            "action": "bind",
            "platform": "feishu",
            "platform_user_id": "ou_alice_2",
            "code": code_a2,
            "is_group": False,
        },
    )
    alice_after_rebind = client.get("/api/v1/dalton/channels/bindings").json()
    assert all(
        b["chat_address"] != "feishu:oc_r3_grp"
        for b in alice_after_rebind["chat_bindings"]
    )
    r_alice_rebind_put = client.put(
        "/api/v1/dalton/channels/settings",
        json={
            "version": alice_after_rebind["settings"]["version"],
            "settings": {
                "feishu": {
                    "preferred": "feishu:@me",
                    "chats": {"feishu:oc_r3_grp": {"workspace_id": ws_1, "name": "R3 Grp"}},
                    "automation_output": {},
                    "agent_messages": {"enabled": True, "allowed": ["feishu:@me"]},
                }
            },
        },
    )
    assert r_alice_rebind_put.status_code == 403


def test_round4_lock_order_and_readonly_name_unit(channel_test_env):
    """Covers Round 4 review fixes:
    1. Unified sorted lock acquisition order across deleted and added/modified groups (preventing deadlock when A deletes G1 + modifies G2 while B deletes G2 + modifies G1);
    2. Stripping read-only display fields (`name`, `workspace` label) when `workspace_id` is unchanged is NOT treated as a group modification, does NOT touch global bindings, and does NOT advance generations.
    """
    client = channel_test_env["client"]
    store: InMemoryChannelStore = channel_test_env["store"]
    headers = channel_test_env["headers"]

    ws_1 = str(uuid4())
    ws_2 = str(uuid4())
    store.workspaces[ws_1] = {
        "workspace_id": UUID(ws_1),
        "user_id": "u-alice",
        "name": "WS 1",
        "status": "running",
    }
    store.workspaces[ws_2] = {
        "workspace_id": UUID(ws_2),
        "user_id": "u-alice",
        "name": "WS 2",
        "status": "running",
    }
    channel_test_env["writable_by_user"]["u-alice"] = {ws_1: "WS 1", ws_2: "WS 2"}
    channel_test_env["writable_by_user"]["u-bob"] = {ws_1: "WS 1", ws_2: "WS 2"}

    for uid, puid in [("u-alice", "ou_alice"), ("u-bob", "ou_bob")]:
        channel_test_env["current_web_user"]["user_id"] = uid
        code = client.post(
            "/api/v1/dalton/channels/bind-codes", json={"platform": "feishu"}
        ).json()["code"]
        client.post(
            "/api/v1/dalton/channels/internal/bind-code/consume",
            headers=headers,
            json={
                "action": "bind",
                "platform": "feishu",
                "platform_user_id": puid,
                "code": code,
                "is_group": False,
            },
        )

    for grp in ("oc_g1", "oc_g2"):
        for idx, puid in enumerate(("ou_alice", "ou_bob"), start=1):
            client.post(
                "/api/v1/dalton/channels/internal/inbound/register-and-resolve",
                headers=headers,
                json={
                    "platform": "feishu",
                    "platform_user_id": puid,
                    "chat_type": "group",
                    "chat_address": f"feishu:{grp}",
                    "thread_scope_key": f"chat:{grp}",
                    "message_id": f"om_{grp}_{idx}",
                },
            )

    # Both Alice and Bob save G1 -> ws_1 (with name) and G2 -> ws_1 (with name)
    for uid in ("u-alice", "u-bob"):
        channel_test_env["current_web_user"]["user_id"] = uid
        ver = client.get("/api/v1/dalton/channels/bindings").json()["settings"]["version"]
        r_init = client.put(
            "/api/v1/dalton/channels/settings",
            json={
                "version": ver,
                "settings": {
                    "feishu": {
                        "preferred": "feishu:@me",
                        "chats": {
                            "feishu:oc_g1": {"workspace_id": ws_1, "name": "Group 1"},
                            "feishu:oc_g2": {"workspace_id": ws_1, "name": "Group 2"},
                        },
                        "automation_output": {},
                        "agent_messages": {"enabled": True, "allowed": ["feishu:@me"]},
                    }
                },
            },
        )
        assert r_init.status_code == 200

    # Bob switches his personal session in G1 to ws_2 via `/workspace` (advancing only Bob's personal generation),
    # and global binding for G1 is ws_2 while Alice's and Bob's saved settings still have G1 -> ws_1 with name="Group 1"
    r_sw = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_switch",
            "platform": "feishu",
            "dalton_user_id": "u-bob",
            "chat_type": "group",
            "chat_address": "feishu:oc_g1",
            "chat_id": "oc_g1",
            "scope_key": "chat:oc_g1",
            "workspace_id": ws_2,
        },
    )
    assert r_sw.status_code == 200
    store.chat_bindings[("feishu", "feishu:oc_g1")]["workspace_id"] = UUID(ws_2)
    gen_g1_before = store.session_generations[("feishu", "chat:oc_g1", "u-alice")][
        "generation"
    ]

    # Item 2: Alice saves via `I-5` (simulating `channels.json` `_stored()` which strips `name` and adds `workspace` label)
    # while keeping `workspace_id: ws_1` unchanged relative to her saved settings.
    # Because `name` / `workspace` are read-only labels, neither G1 nor G2 is treated as modified:
    # no group lock is acquired, global binding for G1 stays ws_2, and generation does NOT advance!
    store.advisory_locks.clear()
    channel_test_env["current_web_user"]["user_id"] = "u-alice"
    ver_alice = client.get("/api/v1/dalton/channels/bindings").json()["settings"]["version"]
    r_strip_name = client.put(
        "/api/v1/dalton/channels/settings",
        json={
            "version": ver_alice,
            "settings": {
                "feishu": {
                    "preferred": "feishu:@me",
                    "chats": {
                        "feishu:oc_g1": {"workspace_id": ws_1, "workspace": "WS 1"},
                        "feishu:oc_g2": {"workspace_id": ws_1, "workspace": "WS 1"},
                    },
                    "automation_output": {ws_1: "feishu:@me"},
                    "agent_messages": {"enabled": True, "allowed": ["feishu:@me"]},
                }
            },
        },
    )
    assert r_strip_name.status_code == 200
    assert [lk for lk in store.advisory_locks if lk.startswith("dalton_group_chat:")] == []
    assert str(store.chat_bindings[("feishu", "feishu:oc_g1")]["workspace_id"]) == ws_2
    assert (
        store.session_generations[("feishu", "chat:oc_g1", "u-alice")]["generation"]
        == gen_g1_before
    )

    # Item 1: Alice deletes G1 and modifies G2 -> ws_2; Bob deletes G2 and modifies G1 -> ws_2.
    # Both MUST acquire per-group advisory locks in the exact same sorted order: [oc_g1, oc_g2]!
    store.advisory_locks.clear()
    channel_test_env["current_web_user"]["user_id"] = "u-alice"
    ver_alice_2 = r_strip_name.json()["version"]
    r_alice_cross = client.put(
        "/api/v1/dalton/channels/settings",
        json={
            "version": ver_alice_2,
            "settings": {
                "feishu": {
                    "preferred": "feishu:@me",
                    "chats": {
                        "feishu:oc_g2": {"workspace_id": ws_2, "name": "Group 2"},
                    },
                    "automation_output": {},
                    "agent_messages": {"enabled": True, "allowed": ["feishu:@me"]},
                }
            },
        },
    )
    assert r_alice_cross.status_code == 200
    alice_group_locks = [
        lk for lk in store.advisory_locks if lk.startswith("dalton_group_chat:")
    ]
    assert alice_group_locks == [
        "dalton_group_chat:feishu:feishu:oc_g1",
        "dalton_group_chat:feishu:feishu:oc_g2",
    ]

    store.advisory_locks.clear()
    channel_test_env["current_web_user"]["user_id"] = "u-bob"
    ver_bob_2 = client.get("/api/v1/dalton/channels/bindings").json()["settings"]["version"]
    r_bob_cross = client.put(
        "/api/v1/dalton/channels/settings",
        json={
            "version": ver_bob_2,
            "settings": {
                "feishu": {
                    "preferred": "feishu:@me",
                    "chats": {
                        "feishu:oc_g1": {"workspace_id": ws_2, "name": "Group 1"},
                    },
                    "automation_output": {},
                    "agent_messages": {"enabled": True, "allowed": ["feishu:@me"]},
                }
            },
        },
    )
    assert r_bob_cross.status_code == 200
    bob_group_locks = [
        lk for lk in store.advisory_locks if lk.startswith("dalton_group_chat:")
    ]
    assert bob_group_locks == [
        "dalton_group_chat:feishu:feishu:oc_g1",
        "dalton_group_chat:feishu:feishu:oc_g2",
    ]


@pytest.mark.asyncio
async def test_round6_tx_retry_helper_and_unbind_lock_order_unit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 6 unit tests:
    - `_run_tx_with_retry` retries `DeadlockDetected` and `UniqueViolation(dalton_channel_user_settings_pkey)` and succeeds on attempt 2;
    - does NOT retry `UniqueViolation` with a different constraint name;
    - does NOT retry when caller passes an external `conn`;
    - re-raises the original exception when all 3 attempts fail;
    - `unbind` locks `dalton_channel_user_settings` (`FOR UPDATE`) BEFORE `DELETE FROM dalton_channel_identities`.
    """

    class _TestUniqueViolation(psycopg.errors.UniqueViolation):
        def __init__(self, message: str, constraint_name: str | None) -> None:
            super().__init__(message)
            diag_mock = create_autospec(psycopg.errors.Diagnostic, instance=True)
            diag_mock.constraint_name = constraint_name
            self._diag_mock = diag_mock

        @property
        def diag(self) -> Any:
            return self._diag_mock

    async def _fast_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(
        cg_db.asyncio,
        "sleep",
        create_autospec(cg_db.asyncio.sleep, side_effect=_fast_sleep),
    )

    # 1. DeadlockDetected retries and succeeds on 2nd attempt
    deadlock_calls: list[Any] = []

    async def _deadlock_then_ok(conn_arg: Any) -> dict[str, Any]:
        deadlock_calls.append(conn_arg)
        if len(deadlock_calls) == 1:
            raise psycopg.errors.DeadlockDetected("deadlock detected")
        return {"ok": True, "attempt": len(deadlock_calls)}

    attempt_fn_1 = create_autospec(_deadlock_then_ok, side_effect=_deadlock_then_ok)
    res_1 = await cg_db._run_tx_with_retry("test_deadlock_op", None, attempt_fn_1)
    assert res_1 == {"ok": True, "attempt": 2}
    assert attempt_fn_1.call_count == 2

    # 2. UniqueViolation on dalton_channel_user_settings_pkey retries and succeeds on 2nd attempt
    pkey_calls = 0

    async def _pkey_then_ok(conn_arg: Any) -> str:
        nonlocal pkey_calls
        pkey_calls += 1
        if pkey_calls == 1:
            raise _TestUniqueViolation(
                "duplicate key value violates unique constraint",
                cg_db.USER_SETTINGS_PKEY_CONSTRAINT,
            )
        return "recovered"

    attempt_fn_2 = create_autospec(_pkey_then_ok, side_effect=_pkey_then_ok)
    res_2 = await cg_db._run_tx_with_retry("test_pkey_op", None, attempt_fn_2)
    assert res_2 == "recovered"
    assert attempt_fn_2.call_count == 2

    # 3. UniqueViolation on a different constraint does NOT retry
    async def _other_unique(conn_arg: Any) -> None:
        raise _TestUniqueViolation(
            "duplicate key on other constraint",
            "dalton_channel_identities_user_id_platform_key",
        )

    attempt_fn_3 = create_autospec(_other_unique, side_effect=_other_unique)
    with pytest.raises(psycopg.errors.UniqueViolation):
        await cg_db._run_tx_with_retry("test_other_uq_op", None, attempt_fn_3)
    assert attempt_fn_3.call_count == 1

    # 4. Passing an external `conn` does NOT retry even on DeadlockDetected
    external_conn = create_autospec(psycopg.AsyncConnection, instance=True)

    async def _always_deadlock(conn_arg: Any) -> None:
        raise psycopg.errors.DeadlockDetected("deadlock on external conn")

    attempt_fn_4 = create_autospec(_always_deadlock, side_effect=_always_deadlock)
    with pytest.raises(psycopg.errors.DeadlockDetected):
        await cg_db._run_tx_with_retry("test_ext_conn_op", external_conn, attempt_fn_4)
    assert attempt_fn_4.call_count == 1

    # 5. All 3 attempts failing raises the original exception
    orig_exc = psycopg.errors.DeadlockDetected("persistent deadlock")

    async def _fail_three_times(conn_arg: Any) -> None:
        raise orig_exc

    attempt_fn_5 = create_autospec(_fail_three_times, side_effect=_fail_three_times)
    with pytest.raises(psycopg.errors.DeadlockDetected) as exc_info:
        await cg_db._run_tx_with_retry("test_3_fails_op", None, attempt_fn_5)
    assert exc_info.value is orig_exc
    assert attempt_fn_5.call_count == 3

    # 5b. A changed Weixin settings set retries only when the caller did not pass a connection.
    settings_calls = 0

    async def _settings_set_then_ok(conn_arg: Any) -> str:
        nonlocal settings_calls
        settings_calls += 1
        if settings_calls == 1:
            raise cg_db._WeixinSettingsLockSetChanged()
        return "settings-retried"

    attempt_fn_settings = create_autospec(
        _settings_set_then_ok, side_effect=_settings_set_then_ok
    )
    assert (
        await cg_db._run_tx_with_retry("test_settings_set", None, attempt_fn_settings)
        == "settings-retried"
    )
    assert attempt_fn_settings.call_count == 2

    async def _settings_set_external(conn_arg: Any) -> None:
        raise cg_db._WeixinSettingsLockSetChanged()

    attempt_fn_settings_ext = create_autospec(
        _settings_set_external, side_effect=_settings_set_external
    )
    held_conn = create_autospec(psycopg.AsyncConnection, instance=True)
    with pytest.raises(cg_db._WeixinSettingsLockSetChanged):
        await cg_db._run_tx_with_retry(
            "test_settings_set_ext", held_conn, attempt_fn_settings_ext
        )
    assert attempt_fn_settings_ext.call_count == 1

    # 6. Unbind lock order: locks `dalton_channel_user_settings` FOR UPDATE BEFORE `DELETE FROM dalton_channel_identities`
    store = InMemoryChannelStore()
    executed_sqls: list[str] = []

    async def _tracking_handler(sql: str, params: Any) -> Any:
        executed_sqls.append(" ".join(sql.split()))
        return await store.handle_sql(sql, params)

    mocked_get_db, _ = _make_fake_db_from_handler(_tracking_handler)
    monkeypatch.setattr(cg_db, "get_db_connection", mocked_get_db)

    code_info = await cg_db.create_bind_code(user_id="u-lock-order", platform="feishu")
    await cg_db.consume_bind_code_or_unbind(
        action="bind",
        platform="feishu",
        platform_user_id="ou_lock_order",
        code=code_info["code"],
        is_group=False,
    )
    executed_sqls.clear()
    unbind_res = await cg_db.consume_bind_code_or_unbind(
        action="unbind",
        platform="feishu",
        user_id="u-lock-order",
    )
    assert unbind_res["ok"] is True
    settings_lock_idx = next(
        i
        for i, s in enumerate(executed_sqls)
        if "FROM dalton_channel_user_settings WHERE user_id = %s FOR UPDATE" in s
    )
    identity_delete_idx = next(
        i
        for i, s in enumerate(executed_sqls)
        if "DELETE FROM dalton_channel_identities" in s
    )
    assert settings_lock_idx < identity_delete_idx


def test_weixin_legacy_singleton_retired_and_qr_response_sanitized_unit(
    channel_test_env: dict[str, Any],
) -> None:
    """Verify §6.1 legacy singleton retirement, Weixin group rejection, and QR response sanitization."""
    client: TestClient = channel_test_env["client"]
    headers = channel_test_env["headers"]
    store: InMemoryChannelStore = channel_test_env["store"]

    # Legacy /internal/weixin-state is removed
    assert client.get("/api/v1/dalton/channels/internal/weixin-state", headers=headers).status_code == 404
    assert client.put("/api/v1/dalton/channels/internal/weixin-state", headers=headers, json={}).status_code == 404
    assert not hasattr(cg_db, "get_weixin_state")
    assert not hasattr(cg_db, "upsert_weixin_state")

    # Weixin bind-code creation returns 400 weixin_uses_qr_login; Feishu/Discord still work
    r_wx = client.post("/api/v1/dalton/channels/bind-codes", json={"platform": "weixin"})
    assert r_wx.status_code == 400
    assert r_wx.json()["code"] == "weixin_uses_qr_login"
    r_fs = client.post("/api/v1/dalton/channels/bind-codes", json={"platform": "feishu"})
    assert r_fs.status_code == 200
    assert r_fs.json()["code"].startswith("DLT-")

    # Weixin group inbound is rejected
    acc_id = str(uuid4())
    store.weixin_accounts[acc_id] = {
        "account_id": acc_id,
        "user_id": "u-alice",
        "ilink_bot_id": "bot-a@im.wechat",
        "ilink_user_id": "wx_alice@im.wechat",
        "prev_ilink_user_id": None,
        "ilink_username": "Alice",
        "status": "active",
        "prev_status": None,
        "disabled_reason": None,
        "bot_generation": 1,
        "last_inbound_at": datetime.now(timezone.utc),
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
    }
    r_grp = client.post(
        "/api/v1/dalton/channels/internal/inbound/register-and-resolve",
        headers=headers,
        json={
            "platform": "weixin",
            "platform_user_id": "wx_alice@im.wechat",
            "chat_type": "group",
            "chat_address": "weixin:group:room1",
            "thread_scope_key": "chat:room1",
            "message_id": "wx_grp_1",
            "weixin_account_id": acc_id,
            "weixin_bot_id": "bot-a@im.wechat",
            "weixin_bot_generation": 1,
            "raw_payload": {"group_id": "room1@chatroom"},
        },
    )
    assert r_grp.status_code == 200
    assert r_grp.json()["allowed"] is False

    # Public QR response strips credentials
    shaped = ch_router_mod._shape_public_weixin_qr_response(
        {
            "ok": True,
            "status": "wait",
            "session_key": "sk-1",
            "qrcode_url": "https://ilinkai.weixin.qq.com/qr?uuid=abc&bot_token=secret123",
            "qrcode_img_content": "data:image/png;base64,AAAA",
            "bot_token": "MUST_NEVER_LEAK",
            "context_token": "MUST_NEVER_LEAK_CTX",
        }
    )
    assert "bot_token" not in shaped
    assert "context_token" not in shaped
    assert "secret123" not in (shaped.get("qrcode_url") or "")


def test_ch1_dm_default_home_switch_new_main_and_ambiguous_or_denied_unit(
    channel_test_env: dict[str, Any],
) -> None:
    """Verify CH-1 workspace command flows:
    - DM defaults to Chief of Staff (Home);
    - exact outer-trimmed name switch (including Chinese and spaces), /new within workspace, /main back to Chief of Staff;
    - duplicate workspace names return `workspace_ambiguous` + `candidates` without changing session;
    - reserved name workspace ('home') can be selected via UUID while `/main` (`target_kind='home'`) selects Chief of Staff;
    - unauthorized/non-existent workspace keeps current selection;
    - user who lost write permission on selected workspace is denied on I-1 (not silently rerouted to Home) but can still `/main` or switch to a writable workspace.
    """
    client: TestClient = channel_test_env["client"]
    headers = channel_test_env["headers"]
    store: InMemoryChannelStore = channel_test_env["store"]
    writable_by_user = channel_test_env["writable_by_user"]

    ws_cn = str(uuid4())
    ws_dup_1 = str(uuid4())
    ws_dup_2 = str(uuid4())
    ws_reserved_home = str(uuid4())
    ws_revoked = str(uuid4())

    for wid, wname in (
        (ws_cn, "半导体 深度研究"),
        (ws_dup_1, "量化策略"),
        (ws_dup_2, "量化策略"),
        (ws_reserved_home, "home"),
        (ws_revoked, "Revoked WS"),
    ):
        store.workspaces[wid] = {
            "workspace_id": UUID(wid),
            "user_id": "u-bob",
            "name": wname,
            "status": "running",
            "is_home": False,
        }
    writable_by_user["u-alice"] = {
        ws_cn: "半导体 深度研究",
        ws_dup_1: "量化策略",
        ws_dup_2: "量化策略",
        ws_reserved_home: "home",
        ws_revoked: "Revoked WS",
    }

    channel_test_env["current_web_user"]["user_id"] = "u-alice"
    code = client.post(
        "/api/v1/dalton/channels/bind-codes", json={"platform": "feishu"}
    ).json()["code"]
    client.post(
        "/api/v1/dalton/channels/internal/bind-code/consume",
        headers=headers,
        json={
            "action": "bind",
            "platform": "feishu",
            "platform_user_id": "ou_alice_ch1",
            "code": code,
            "is_group": False,
        },
    )

    home_id = get_home_workspace_id("u-alice")
    dm_scope = "dm:ou_alice_ch1"

    # 1. Default DM inbound resolves to Chief of Staff (Home) at generation 1
    r_dm_init = client.post(
        "/api/v1/dalton/channels/internal/inbound/register-and-resolve",
        headers=headers,
        json={
            "platform": "feishu",
            "platform_user_id": "ou_alice_ch1",
            "chat_type": "dm",
            "chat_address": "feishu:@me",
            "thread_scope_key": dm_scope,
            "message_id": "om_ch1_dm_1",
        },
    ).json()
    assert r_dm_init["allowed"] is True
    assert r_dm_init["workspace_id"] == home_id
    assert r_dm_init["generation"] == 1

    # 2. Switch by Chinese name with internal spaces (`target_kind='shortcut_name'`) -> gen 2
    r_sw_cn = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_switch",
            "platform": "feishu",
            "platform_user_id": "ou_alice_ch1",
            "chat_type": "dm",
            "chat_address": "feishu:@me",
            "scope_key": dm_scope,
            "message_id": "om_ch1_cmd_cn",
            "workspace_query": "  半导体 深度研究  ",
            "target_kind": "shortcut_name",
        },
    ).json()
    assert r_sw_cn["ok"] is True
    assert r_sw_cn["workspace_id"] == ws_cn
    assert r_sw_cn["workspace_name"] == "半导体 深度研究"
    assert r_sw_cn["is_home"] is False
    assert r_sw_cn["generation"] == 2

    # 3. /new inside ws_cn advances generation once (2 -> 3) while keeping ws_cn
    store.session_generations[("feishu", dm_scope, "u-alice")]["pending_interrupt"] = {
        "interrupt_id": "int_old",
        "generation": 2,
    }
    r_new_ws = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "new",
            "platform": "feishu",
            "platform_user_id": "ou_alice_ch1",
            "chat_type": "dm",
            "chat_address": "feishu:@me",
            "scope_key": dm_scope,
            "message_id": "om_ch1_cmd_new1",
        },
    ).json()
    assert r_new_ws["ok"] is True
    assert r_new_ws["workspace_id"] == ws_cn
    assert r_new_ws["workspace_name"] == "半导体 深度研究"
    assert r_new_ws["is_home"] is False
    assert r_new_ws["generation"] == 3
    assert (
        store.session_generations[("feishu", dm_scope, "u-alice")]["pending_interrupt"]
        is None
    )

    # 4. Duplicate workspace name returns workspace_ambiguous + candidates and keeps gen 3 & ws_cn
    r_sw_dup = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_switch",
            "platform": "feishu",
            "platform_user_id": "ou_alice_ch1",
            "chat_type": "dm",
            "chat_address": "feishu:@me",
            "scope_key": dm_scope,
            "message_id": "om_ch1_cmd_dup",
            "workspace_query": "量化策略",
            "target_kind": "shortcut_name",
        },
    ).json()
    assert r_sw_dup["ok"] is False
    assert r_sw_dup["deny_reason"] == "workspace_ambiguous"
    assert {c["workspace_id"] for c in r_sw_dup["candidates"]} == {ws_dup_1, ws_dup_2}
    assert (
        store.session_generations[("feishu", dm_scope, "u-alice")]["generation"] == 3
    )
    assert (
        str(
            store.session_generations[("feishu", dm_scope, "u-alice")][
                "override_workspace_id"
            ]
        )
        == ws_cn
    )

    # Disambiguate via explicit UUID -> gen 4
    r_sw_uuid = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_switch",
            "platform": "feishu",
            "platform_user_id": "ou_alice_ch1",
            "chat_type": "dm",
            "chat_address": "feishu:@me",
            "scope_key": dm_scope,
            "message_id": "om_ch1_cmd_uuid",
            "workspace_id": ws_dup_2,
            "target_kind": "workspace_id",
        },
    ).json()
    assert r_sw_uuid["ok"] is True
    assert r_sw_uuid["workspace_id"] == ws_dup_2
    assert r_sw_uuid["generation"] == 4

    # 5. Reserved name workspace ('home') can be selected via `target_kind='exact_name'` (`/workspace home`) or `target_kind='workspace_id'` -> gen 5,
    # while `/main` (`target_kind='home'`) returns to Chief of Staff -> gen 6
    r_sw_res_home = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_switch",
            "platform": "feishu",
            "platform_user_id": "ou_alice_ch1",
            "chat_type": "dm",
            "chat_address": "feishu:@me",
            "scope_key": dm_scope,
            "message_id": "om_ch1_cmd_res_home",
            "workspace_query": "home",
            "target_kind": "exact_name",
        },
    ).json()
    assert r_sw_res_home["ok"] is True
    assert r_sw_res_home["workspace_id"] == ws_reserved_home
    assert r_sw_res_home["override_workspace_id"] == ws_reserved_home
    assert r_sw_res_home["is_home"] is False
    assert r_sw_res_home["generation"] == 5

    r_main = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_switch",
            "platform": "feishu",
            "platform_user_id": "ou_alice_ch1",
            "chat_type": "dm",
            "chat_address": "feishu:@me",
            "scope_key": dm_scope,
            "message_id": "om_ch1_cmd_main",
            "workspace_id": "home",
            "target_kind": "home",
        },
    ).json()
    assert r_main["ok"] is True
    assert r_main["workspace_id"] == home_id
    assert r_main["workspace_name"] == "Chief of Staff"
    assert r_main["is_home"] is True
    assert r_main["generation"] == 6

    # 6. Switch to ws_revoked -> gen 7, then revoke write access:
    # Normal I-1 message is denied with workspace_write_denied (not silently rerouted to Home),
    # while `/main` still succeeds and switches to Chief of Staff (gen 8)!
    r_sw_rev = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_switch",
            "platform": "feishu",
            "platform_user_id": "ou_alice_ch1",
            "chat_type": "dm",
            "chat_address": "feishu:@me",
            "scope_key": dm_scope,
            "message_id": "om_ch1_cmd_rev",
            "workspace_id": ws_revoked,
        },
    ).json()
    assert r_sw_rev["ok"] is True
    assert r_sw_rev["generation"] == 7

    writable_by_user["u-alice"].pop(ws_revoked, None)

    r_in_denied = client.post(
        "/api/v1/dalton/channels/internal/inbound/register-and-resolve",
        headers=headers,
        json={
            "platform": "feishu",
            "platform_user_id": "ou_alice_ch1",
            "chat_type": "dm",
            "chat_address": "feishu:@me",
            "thread_scope_key": dm_scope,
            "message_id": "om_ch1_dm_revoked",
        },
    ).json()
    assert r_in_denied["allowed"] is False
    assert r_in_denied["deny_reason"] == "workspace_write_denied"

    r_recover_main = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_switch",
            "platform": "feishu",
            "platform_user_id": "ou_alice_ch1",
            "chat_type": "dm",
            "chat_address": "feishu:@me",
            "scope_key": dm_scope,
            "message_id": "om_ch1_cmd_recover_main",
            "workspace_id": "home",
            "target_kind": "home",
        },
    ).json()
    assert r_recover_main["ok"] is True
    assert r_recover_main["is_home"] is True
    assert r_recover_main["generation"] == 8


def test_ch1_six_hour_inactivity_expiry_and_activity_updates_unit(
    channel_test_env: dict[str, Any],
) -> None:
    """Verify CH-1 6-hour inactivity rules & activity timestamp updates:
    - `< 6h` keeps workspace and extends `last_conversation_activity_at`;
    - `== 6h` and `> 6h` reset to Chief of Staff (Home) and advance generation once on next message;
    - already in Home at `>= 6h` does NOT advance generation;
    - historical I-1 replay after `>= 6h` returns original persisted workspace/generation/external_thread_id;
    - `/new` after `>= 6h` resets to Home and advances generation only once;
    - explicit `/workspace` switch after `>= 6h` switches directly to target and advances generation only once;
    - `/stop` after `>= 6h` targets effective Home session and does not cancel old workspace's run;
    - `I-7 deliveries/progress` extends activity only on new chunk/file with `activity_origin='conversation'` and matching non-expired generation;
    - `is_internal_query=True` on `workspace_list` does not extend activity.
    """
    client: TestClient = channel_test_env["client"]
    headers = channel_test_env["headers"]
    store: InMemoryChannelStore = channel_test_env["store"]
    writable_by_user = channel_test_env["writable_by_user"]

    ws_a = str(uuid4())
    ws_b = str(uuid4())
    for wid, wname in ((ws_a, "Alpha WS"), (ws_b, "Beta WS")):
        store.workspaces[wid] = {
            "workspace_id": UUID(wid),
            "user_id": "u-alice",
            "name": wname,
            "status": "running",
            "is_home": False,
        }
    writable_by_user["u-alice"] = {ws_a: "Alpha WS", ws_b: "Beta WS"}

    t0 = datetime(2026, 11, 9, 0, 0, 0, tzinfo=timezone.utc)
    store.current_time = t0

    channel_test_env["current_web_user"]["user_id"] = "u-alice"
    code = client.post(
        "/api/v1/dalton/channels/bind-codes", json={"platform": "feishu"}
    ).json()["code"]
    client.post(
        "/api/v1/dalton/channels/internal/bind-code/consume",
        headers=headers,
        json={
            "action": "bind",
            "platform": "feishu",
            "platform_user_id": "ou_alice_6h",
            "code": code,
            "is_group": False,
        },
    )
    home_id = get_home_workspace_id("u-alice")
    dm_scope = "dm:ou_alice_6h"

    # Switch to ws_a at t0 -> gen 2
    r_sw1 = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_switch",
            "platform": "feishu",
            "platform_user_id": "ou_alice_6h",
            "chat_type": "dm",
            "scope_key": dm_scope,
            "message_id": "om_6h_sw1",
            "workspace_id": ws_a,
        },
    ).json()
    assert r_sw1["generation"] == 2
    assert r_sw1["workspace_id"] == ws_a

    # 1. Before 6 hours (5h59m59s): stays in ws_a at gen 2 and updates activity to t1
    t1 = t0 + timedelta(hours=5, minutes=59, seconds=59)
    store.current_time = t1
    r_before = client.post(
        "/api/v1/dalton/channels/internal/inbound/register-and-resolve",
        headers=headers,
        json={
            "platform": "feishu",
            "platform_user_id": "ou_alice_6h",
            "chat_type": "dm",
            "chat_address": "feishu:@me",
            "thread_scope_key": dm_scope,
            "message_id": "om_6h_msg_before",
        },
    ).json()
    assert r_before["workspace_id"] == ws_a
    assert r_before["generation"] == 2
    assert (
        store.session_generations[("feishu", dm_scope, "u-alice")][
            "last_conversation_activity_at"
        ]
        == t1
    )

    # Internal workspace_list query at t1 + 3h does NOT extend last_conversation_activity_at
    store.current_time = t1 + timedelta(hours=3)
    r_internal_list = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_list",
            "platform": "feishu",
            "dalton_user_id": "u-alice",
            "chat_type": "dm",
            "scope_key": dm_scope,
            "is_internal_query": True,
        },
    ).json()
    assert r_internal_list["ok"] is True
    assert r_internal_list["current_workspace_id"] == ws_a
    assert (
        store.session_generations[("feishu", dm_scope, "u-alice")][
            "last_conversation_activity_at"
        ]
        == t1
    )

    # 2. Exact 6-hour boundary (`t1 + 6h`): next message resets to Home and advances gen 2 -> 3
    t2 = t1 + timedelta(hours=6)
    store.current_time = t2
    r_boundary = client.post(
        "/api/v1/dalton/channels/internal/inbound/register-and-resolve",
        headers=headers,
        json={
            "platform": "feishu",
            "platform_user_id": "ou_alice_6h",
            "chat_type": "dm",
            "chat_address": "feishu:@me",
            "thread_scope_key": dm_scope,
            "message_id": "om_6h_msg_boundary",
        },
    ).json()
    assert r_boundary["workspace_id"] == home_id
    assert r_boundary["generation"] == 3

    # Replaying `om_6h_msg_before` AFTER 6-hour expiry still returns original ws_a and generation 2!
    r_replay_old = client.post(
        "/api/v1/dalton/channels/internal/inbound/register-and-resolve",
        headers=headers,
        json={
            "platform": "feishu",
            "platform_user_id": "ou_alice_6h",
            "chat_type": "dm",
            "chat_address": "feishu:@me",
            "thread_scope_key": dm_scope,
            "message_id": "om_6h_msg_before",
        },
    ).json()
    assert r_replay_old["existing_status"] == "pending"
    assert r_replay_old["workspace_id"] == ws_a
    assert r_replay_old["generation"] == 2
    assert r_replay_old["external_thread_id"] == "feishu:dm:ou_alice_6h:gen:2"

    # 3. Already in Home: after another 6h01m, next message stays in Home at gen 3 (no extra generation bump)
    t3 = t2 + timedelta(hours=6, minutes=1)
    store.current_time = t3
    r_home_stay = client.post(
        "/api/v1/dalton/channels/internal/inbound/register-and-resolve",
        headers=headers,
        json={
            "platform": "feishu",
            "platform_user_id": "ou_alice_6h",
            "chat_type": "dm",
            "chat_address": "feishu:@me",
            "thread_scope_key": dm_scope,
            "message_id": "om_6h_msg_home_stay",
        },
    ).json()
    assert r_home_stay["workspace_id"] == home_id
    assert r_home_stay["generation"] == 3

    # 4. Switch to ws_a (gen 4), wait > 6h, then `/new` -> resets to Home and advances generation ONLY ONCE (4 -> 5)
    client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_switch",
            "platform": "feishu",
            "platform_user_id": "ou_alice_6h",
            "chat_type": "dm",
            "scope_key": dm_scope,
            "message_id": "om_6h_sw2",
            "workspace_id": ws_a,
        },
    )
    t4 = t3 + timedelta(hours=6, minutes=5)
    store.current_time = t4
    r_new_expired = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "new",
            "platform": "feishu",
            "platform_user_id": "ou_alice_6h",
            "chat_type": "dm",
            "scope_key": dm_scope,
            "message_id": "om_6h_new_exp",
        },
    ).json()
    assert r_new_expired["ok"] is True
    assert r_new_expired["is_home"] is True
    assert r_new_expired["workspace_id"] == home_id
    assert r_new_expired["generation"] == 5

    # 5. Switch to ws_a (gen 6), wait > 6h, then explicit `/workspace ws_b` -> goes directly to ws_b at gen 7
    client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_switch",
            "platform": "feishu",
            "platform_user_id": "ou_alice_6h",
            "chat_type": "dm",
            "scope_key": dm_scope,
            "message_id": "om_6h_sw3",
            "workspace_id": ws_a,
        },
    )
    t5 = t4 + timedelta(hours=6, minutes=10)
    store.current_time = t5
    r_sw_direct = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_switch",
            "platform": "feishu",
            "platform_user_id": "ou_alice_6h",
            "chat_type": "dm",
            "scope_key": dm_scope,
            "message_id": "om_6h_sw_direct",
            "workspace_id": ws_b,
        },
    ).json()
    assert r_sw_direct["ok"] is True
    assert r_sw_direct["workspace_id"] == ws_b
    assert r_sw_direct["generation"] == 7

    # 6. Active run in ws_b (gen 7): after > 6h, `/stop` resets to Home (gen 8) and does NOT target ws_b's thread/run
    old_tid = str(uuid4())
    old_rid = str(uuid4())
    client.post(
        "/api/v1/dalton/channels/internal/inbound/register-and-resolve",
        headers=headers,
        json={
            "platform": "feishu",
            "platform_user_id": "ou_alice_6h",
            "chat_type": "dm",
            "chat_address": "feishu:@me",
            "thread_scope_key": dm_scope,
            "message_id": "om_6h_wsb_turn",
        },
    )
    client.post(
        "/api/v1/dalton/channels/internal/inbound/progress",
        headers=headers,
        json={
            "platform": "feishu",
            "message_id": "om_6h_wsb_turn",
            "status": "streaming",
            "thread_id": old_tid,
            "run_id": old_rid,
            "turn_index": 1,
        },
    )
    store.conversation_responses[old_rid] = {
        "conversation_thread_id": old_tid,
        "status": "in_progress",
    }

    # Incremental delivery progress at t5 + 2h with activity_origin='conversation' extends activity to t5 + 2h
    t_dlv = t5 + timedelta(hours=2)
    store.current_time = t_dlv
    dkey_conv = f"fallback:{old_rid}"
    client.post(
        "/api/v1/dalton/channels/internal/deliveries/authorize-and-claim",
        headers=headers,
        json={
            "delivery_key": dkey_conv,
            "kind": "fallback",
            "user_id": "u-alice",
            "thread_id": old_tid,
            "run_id": old_rid,
            "platform": "feishu",
            "has_non_empty_text": True,
            "total_chunks": 2,
            "source_scope_key": dm_scope,
            "source_generation": 7,
            "activity_origin": "conversation",
        },
    )
    client.post(
        "/api/v1/dalton/channels/internal/deliveries/progress",
        headers=headers,
        json={
            "delivery_key": dkey_conv,
            "sent_chunks": 1,
            "total_chunks": 2,
            "status": "in_flight",
        },
    )
    assert (
        store.session_generations[("feishu", dm_scope, "u-alice")][
            "last_conversation_activity_at"
        ]
        == t_dlv
    )

    # Duplicate chunk progress (sent_chunks still 1) at t_dlv + 1h does NOT extend activity
    store.current_time = t_dlv + timedelta(hours=1)
    client.post(
        "/api/v1/dalton/channels/internal/deliveries/progress",
        headers=headers,
        json={
            "delivery_key": dkey_conv,
            "sent_chunks": 1,
            "total_chunks": 2,
            "status": "in_flight",
        },
    )
    assert (
        store.session_generations[("feishu", dm_scope, "u-alice")][
            "last_conversation_activity_at"
        ]
        == t_dlv
    )

    # Replay delivery (activity_origin='replay') at t_dlv + 2h does NOT extend activity
    store.current_time = t_dlv + timedelta(hours=2)
    dkey_replay = f"tool:{old_rid}:replay1"
    client.post(
        "/api/v1/dalton/channels/internal/deliveries/authorize-and-claim",
        headers=headers,
        json={
            "delivery_key": dkey_replay,
            "kind": "agent_send",
            "user_id": "u-alice",
            "thread_id": old_tid,
            "run_id": old_rid,
            "platform": "feishu",
            "has_non_empty_text": True,
            "total_chunks": 1,
            "source_scope_key": dm_scope,
            "source_generation": 7,
            "activity_origin": "replay",
        },
    )
    client.post(
        "/api/v1/dalton/channels/internal/deliveries/progress",
        headers=headers,
        json={
            "delivery_key": dkey_replay,
            "sent_chunks": 1,
            "total_chunks": 1,
            "status": "sent",
        },
    )
    assert (
        store.session_generations[("feishu", dm_scope, "u-alice")][
            "last_conversation_activity_at"
        ]
        == t_dlv
    )

    # Late chunk arriving AFTER 6 hours (`t_dlv + 6h01m`) does NOT re-activate expired session
    t_expired = t_dlv + timedelta(hours=6, minutes=1)
    store.current_time = t_expired
    client.post(
        "/api/v1/dalton/channels/internal/deliveries/progress",
        headers=headers,
        json={
            "delivery_key": dkey_conv,
            "sent_chunks": 2,
            "total_chunks": 2,
            "status": "sent",
        },
    )
    assert (
        store.session_generations[("feishu", dm_scope, "u-alice")][
            "last_conversation_activity_at"
        ]
        == t_dlv
    )

    # `/stop` at `t_expired` sees the expired session, resets to Home (gen 8), and returns thread_id=None
    r_stop_exp = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "stop",
            "platform": "feishu",
            "platform_user_id": "ou_alice_6h",
            "chat_type": "dm",
            "scope_key": dm_scope,
            "message_id": "om_6h_stop_exp",
        },
    ).json()
    assert r_stop_exp["ok"] is True
    assert r_stop_exp["is_home"] is True
    assert r_stop_exp["generation"] == 8
    assert r_stop_exp["thread_id"] is None
    assert r_stop_exp["run_id"] is None


def test_ch1_atomic_command_idempotency_recovery_and_hitl_isolation_unit(
    channel_test_env: dict[str, Any],
) -> None:
    """Verify CH-1 command idempotency, startup recovery of command rows, HITL generation isolation, and I-6 source thread workspace permission."""
    client: TestClient = channel_test_env["client"]
    headers = channel_test_env["headers"]
    store: InMemoryChannelStore = channel_test_env["store"]
    writable_by_user = channel_test_env["writable_by_user"]

    ws_1 = str(uuid4())
    ws_2 = str(uuid4())
    for wid, wname in ((ws_1, "WS One"), (ws_2, "WS Two")):
        store.workspaces[wid] = {
            "workspace_id": UUID(wid),
            "user_id": "u-bob",
            "name": wname,
            "status": "running",
            "is_home": False,
        }
    writable_by_user["u-alice"] = {ws_1: "WS One", ws_2: "WS Two"}

    channel_test_env["current_web_user"]["user_id"] = "u-alice"
    code = client.post(
        "/api/v1/dalton/channels/bind-codes", json={"platform": "feishu"}
    ).json()["code"]
    client.post(
        "/api/v1/dalton/channels/internal/bind-code/consume",
        headers=headers,
        json={
            "action": "bind",
            "platform": "feishu",
            "platform_user_id": "ou_alice_idem",
            "code": code,
            "is_group": False,
        },
    )
    dm_scope = "dm:ou_alice_idem"

    # 1. Command idempotency: repeating `/new` with the same message_id returns duplicate=True and same generation (2)
    r_new_1 = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "new",
            "platform": "feishu",
            "platform_user_id": "ou_alice_idem",
            "chat_type": "dm",
            "chat_address": "feishu:@me",
            "scope_key": dm_scope,
            "message_id": "om_idem_new_1",
        },
    ).json()
    assert r_new_1["ok"] is True
    assert r_new_1["duplicate"] is False
    assert r_new_1["generation"] == 2
    assert r_new_1["command_reply_pending"] is True

    r_new_2 = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "new",
            "platform": "feishu",
            "platform_user_id": "ou_alice_idem",
            "chat_type": "dm",
            "chat_address": "feishu:@me",
            "scope_key": dm_scope,
            "message_id": "om_idem_new_1",
        },
    ).json()
    assert r_new_2["ok"] is True
    assert r_new_2["duplicate"] is True
    assert r_new_2["generation"] == 2

    # 2. Startup recovery includes the pending-reply command row (`event_kind='command'`)
    r_rec_1 = client.get(
        "/api/v1/dalton/channels/internal/recover",
        headers=headers,
        params={"mode": "startup"},
    ).json()
    cmd_rows = [
        r for r in r_rec_1["inbound_events"] if r["message_id"] == "om_idem_new_1"
    ]
    assert len(cmd_rows) == 1
    assert cmd_rows[0]["event_kind"] == "command"
    assert cmd_rows[0]["command_reply_pending"] is True

    # Mark command reply completed via I-7 inbound/progress -> no longer in startup recovery
    client.post(
        "/api/v1/dalton/channels/internal/inbound/progress",
        headers=headers,
        json={
            "platform": "feishu",
            "message_id": "om_idem_new_1",
            "status": "completed",
            "command_effect_status": "done",
            "command_reply_pending": False,
        },
    )
    r_rec_2 = client.get(
        "/api/v1/dalton/channels/internal/recover",
        headers=headers,
        params={"mode": "startup"},
    ).json()
    assert all(
        r["message_id"] != "om_idem_new_1" for r in r_rec_2["inbound_events"]
    )

    # 3. HITL isolation across generations:
    # Switch to ws_1 (gen 3), start thread_1, record interrupt for gen 3 -> sets both session and thread_watch pending_interrupt
    client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_switch",
            "platform": "feishu",
            "platform_user_id": "ou_alice_idem",
            "chat_type": "dm",
            "scope_key": dm_scope,
            "message_id": "om_idem_sw_ws1",
            "workspace_id": ws_1,
        },
    )
    tid_1 = str(uuid4())
    rid_1 = str(uuid4())
    int_gen3 = {
        "interrupt_id": "int_g3",
        "thread_id": tid_1,
        "run_id": rid_1,
        "generation": 3,
    }
    r_int_cur = client.post(
        "/api/v1/dalton/channels/internal/inbound/progress",
        headers=headers,
        json={
            "session_interrupt_update": {
                "platform": "feishu",
                "scope_key": dm_scope,
                "dalton_user_id": "u-alice",
                "generation": 3,
                "thread_id": tid_1,
                "run_id": rid_1,
                "interrupt_id": "int_g3",
                "pending_interrupt": int_gen3,
            },
            "thread_watch": {
                "thread_id": tid_1,
                "dalton_user_id": "u-alice",
                "platform": "feishu",
                "target_address": "feishu:@me",
                "scope_key": dm_scope,
                "generation": 3,
                "last_seen_turn_index": 1,
                "watch_active": True,
                "pending_interrupt": int_gen3,
            },
        },
    ).json()
    assert r_int_cur["session_is_current_for_interrupt"] is True
    assert (
        store.session_generations[("feishu", dm_scope, "u-alice")]["pending_interrupt"]
        == int_gen3
    )
    assert store.thread_watches[tid_1]["pending_interrupt"] == int_gen3

    # Switch to ws_2 (gen 4) -> clears session pending_interrupt while preserving thread_watches[tid_1]["pending_interrupt"]!
    client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_switch",
            "platform": "feishu",
            "platform_user_id": "ou_alice_idem",
            "chat_type": "dm",
            "scope_key": dm_scope,
            "message_id": "om_idem_sw_ws2",
            "workspace_id": ws_2,
        },
    )
    assert (
        store.session_generations[("feishu", dm_scope, "u-alice")]["pending_interrupt"]
        is None
    )
    assert store.thread_watches[tid_1]["pending_interrupt"] == int_gen3

    # Late interrupt from gen 3 thread_1 updates thread_watch but MUST NOT pollute gen 4 session!
    late_int_gen3 = {
        "interrupt_id": "int_g3_late",
        "thread_id": tid_1,
        "run_id": rid_1,
        "generation": 3,
    }
    r_int_late = client.post(
        "/api/v1/dalton/channels/internal/inbound/progress",
        headers=headers,
        json={
            "session_interrupt_update": {
                "platform": "feishu",
                "scope_key": dm_scope,
                "dalton_user_id": "u-alice",
                "generation": 3,
                "thread_id": tid_1,
                "run_id": rid_1,
                "interrupt_id": "int_g3_late",
                "pending_interrupt": late_int_gen3,
            },
        },
    ).json()
    assert r_int_late["session_is_current_for_interrupt"] is False
    assert (
        store.session_generations[("feishu", dm_scope, "u-alice")]["pending_interrupt"]
        is None
    )
    assert store.thread_watches[tid_1]["pending_interrupt"] == late_int_gen3

    # 4. I-6 Scenario A2 verifies write permission on the source thread's actual workspace (ws_1),
    # even in a group chat that has NO dalton_channel_chat_bindings row!
    grp_in = client.post(
        "/api/v1/dalton/channels/internal/inbound/register-and-resolve",
        headers=headers,
        json={
            "platform": "feishu",
            "platform_user_id": "ou_alice_idem",
            "chat_type": "group",
            "chat_address": "feishu:oc_unbound_grp",
            "thread_scope_key": "chat:oc_unbound_grp",
            "message_id": "om_grp_unbound_1",
        },
    ).json()
    assert grp_in["allowed"] is True
    client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_switch",
            "platform": "feishu",
            "platform_user_id": "ou_alice_idem",
            "chat_type": "group",
            "chat_address": "feishu:oc_unbound_grp",
            "scope_key": "chat:oc_unbound_grp",
            "message_id": "om_grp_sw_ws1",
            "workspace_id": ws_1,
        },
    )
    client.post(
        "/api/v1/dalton/channels/internal/inbound/register-and-resolve",
        headers=headers,
        json={
            "platform": "feishu",
            "platform_user_id": "ou_alice_idem",
            "chat_type": "group",
            "chat_address": "feishu:oc_unbound_grp",
            "thread_scope_key": "chat:oc_unbound_grp",
            "message_id": "om_grp_turn_ws1",
        },
    )
    grp_tid = str(uuid4())
    grp_rid = str(uuid4())
    client.post(
        "/api/v1/dalton/channels/internal/inbound/progress",
        headers=headers,
        json={
            "platform": "feishu",
            "message_id": "om_grp_turn_ws1",
            "status": "streaming",
            "thread_id": grp_tid,
            "run_id": grp_rid,
            "turn_index": 1,
        },
    )

    # While u-alice has write access to ws_1, Scenario A2 claim in `feishu:oc_unbound_grp` succeeds
    r_claim_ok = client.post(
        "/api/v1/dalton/channels/internal/deliveries/authorize-and-claim",
        headers=headers,
        json={
            "delivery_key": f"fallback:{grp_rid}",
            "kind": "fallback",
            "user_id": "u-alice",
            "thread_id": grp_tid,
            "run_id": grp_rid,
            "platform": "feishu",
            "has_non_empty_text": True,
            "total_chunks": 1,
        },
    ).json()
    assert r_claim_ok["claim_status"] == "claimed"

    # Once u-alice loses write access to ws_1, Scenario A2 claim for that turn is denied!
    writable_by_user["u-alice"].pop(ws_1, None)
    r_claim_denied = client.post(
        "/api/v1/dalton/channels/internal/deliveries/authorize-and-claim",
        headers=headers,
        json={
            "delivery_key": f"tool:{grp_rid}:after_revoke",
            "kind": "agent_send",
            "user_id": "u-alice",
            "thread_id": grp_tid,
            "run_id": grp_rid,
            "platform": "feishu",
            "has_non_empty_text": True,
            "total_chunks": 1,
        },
    ).json()
    assert r_claim_denied["claim_status"] == "denied"
    assert r_claim_denied["code"] == "not_allowed"


def test_ch1_stop_pinning_reauth_hitl_source_and_delivery_immutability_unit(
    channel_test_env: dict[str, Any],
) -> None:
    """Verify CH-1 persistent recovery & security invariants:
    - `/stop` pins concrete active `run_id` at command execution time; if no active run exists on the thread, `command_effect_status='done'` and `run_id=None` immediately, and startup recovery heals any `pending_cancel` row without `run_id`;
    - same-workspace switch (`switched=False`) preserves `generation` and `pending_interrupt`, and case-sensitive workspace match takes priority before case-insensitive fallback;
    - command redelivery/recovery re-verifies identity binding and workspace write access, filters `workspace_list` against current writable workspaces, and never leaks old results or re-applies `new`/`workspace_switch` side effects;
    - `session_interrupt_update` rejects `generation=None` unless backed by a persisted source matching the current generation, and clearing `pending_interrupt` requires a matching `interrupt_id`/`run_id`/`thread_id`;
    - `I-6` derives `source_scope_key` and `source_generation` from the persisted source row, rejects spoofed mismatches, and keeps delivery source fields immutable across conflict retries;
    - `I-7` `command_effect_status='done'` extends `last_conversation_activity_at` only on the first transition from `pending_cancel` to `done`.
    """
    client: TestClient = channel_test_env["client"]
    headers = channel_test_env["headers"]
    store: InMemoryChannelStore = channel_test_env["store"]
    writable_by_user = channel_test_env["writable_by_user"]

    ws_upper = str(uuid4())
    ws_lower = str(uuid4())
    ws_extra = str(uuid4())
    for wid, wname in (
        (ws_upper, "Alpha"),
        (ws_lower, "alpha"),
        (ws_extra, "Beta"),
    ):
        store.workspaces[wid] = {
            "workspace_id": UUID(wid),
            "user_id": "u-owner",
            "name": wname,
            "status": "running",
            "is_home": False,
        }
    writable_by_user["u-alice"] = {
        ws_upper: "Alpha",
        ws_lower: "alpha",
        ws_extra: "Beta",
    }
    writable_by_user["u-bob"] = {ws_extra: "Beta"}

    t0 = datetime(2026, 11, 9, 8, 0, 0, tzinfo=timezone.utc)
    store.current_time = t0

    channel_test_env["current_web_user"]["user_id"] = "u-alice"
    code = client.post(
        "/api/v1/dalton/channels/bind-codes", json={"platform": "feishu"}
    ).json()["code"]
    client.post(
        "/api/v1/dalton/channels/internal/bind-code/consume",
        headers=headers,
        json={
            "action": "bind",
            "platform": "feishu",
            "platform_user_id": "ou_alice_sec",
            "code": code,
            "is_group": False,
        },
    )
    dm_scope = "dm:ou_alice_sec"

    # 1. Exact case-sensitive workspace match takes priority over case-insensitive match (`Alpha` vs `alpha`)
    r_sw_upper = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_switch",
            "platform": "feishu",
            "platform_user_id": "ou_alice_sec",
            "chat_type": "dm",
            "scope_key": dm_scope,
            "message_id": "om_sec_sw_upper",
            "workspace_query": "Alpha",
            "target_kind": "shortcut_name",
        },
    ).json()
    assert r_sw_upper["ok"] is True
    assert r_sw_upper["workspace_id"] == ws_upper
    assert r_sw_upper["switched"] is True
    assert r_sw_upper["generation"] == 2

    # 2. Switching to the SAME workspace (`Alpha`) while not expired preserves generation (2) and `pending_interrupt` (`switched=False`)
    store.session_generations[("feishu", dm_scope, "u-alice")]["pending_interrupt"] = {
        "interrupt_id": "int_keep",
        "generation": 2,
    }
    r_sw_same = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_switch",
            "platform": "feishu",
            "platform_user_id": "ou_alice_sec",
            "chat_type": "dm",
            "scope_key": dm_scope,
            "message_id": "om_sec_sw_same",
            "workspace_query": "Alpha",
            "target_kind": "shortcut_name",
        },
    ).json()
    assert r_sw_same["ok"] is True
    assert r_sw_same["workspace_id"] == ws_upper
    assert r_sw_same["switched"] is False
    assert r_sw_same["generation"] == 2
    assert store.session_generations[("feishu", dm_scope, "u-alice")][
        "pending_interrupt"
    ] == {"interrupt_id": "int_keep", "generation": 2}

    # 3. `/stop` when thread exists but has NO active run: `run_id=None`, `command_effect_status='done'`
    r_in_g2 = client.post(
        "/api/v1/dalton/channels/internal/inbound/register-and-resolve",
        headers=headers,
        json={
            "platform": "feishu",
            "platform_user_id": "ou_alice_sec",
            "chat_type": "dm",
            "chat_address": "feishu:@me",
            "thread_scope_key": dm_scope,
            "message_id": "om_sec_turn_1",
        },
    ).json()
    assert r_in_g2["generation"] == 2
    tid_g2 = str(uuid4())
    rid_g2_done = str(uuid4())
    client.post(
        "/api/v1/dalton/channels/internal/inbound/progress",
        headers=headers,
        json={
            "platform": "feishu",
            "message_id": "om_sec_turn_1",
            "status": "completed",
            "thread_id": tid_g2,
            "run_id": rid_g2_done,
            "turn_index": 1,
        },
    )
    store.conversation_responses[rid_g2_done] = {
        "conversation_thread_id": tid_g2,
        "status": "completed",
    }

    r_stop_idle = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "stop",
            "platform": "feishu",
            "platform_user_id": "ou_alice_sec",
            "chat_type": "dm",
            "scope_key": dm_scope,
            "message_id": "om_sec_stop_idle",
        },
    ).json()
    assert r_stop_idle["ok"] is True
    assert r_stop_idle["thread_id"] == tid_g2
    assert r_stop_idle["run_id"] is None
    assert r_stop_idle["command_effect_status"] == "done"
    assert (
        store.inbound_events[("feishu", "om_sec_stop_idle")]["command_effect_status"]
        == "done"
    )

    # 4. `/stop` when an active run IS in progress: pins `run_id = rid_g2_active` and `command_effect_status = 'pending_cancel'`
    rid_g2_active = str(uuid4())
    store.conversation_responses[rid_g2_active] = {
        "conversation_thread_id": tid_g2,
        "status": "in_progress",
    }
    r_stop_active = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "stop",
            "platform": "feishu",
            "platform_user_id": "ou_alice_sec",
            "chat_type": "dm",
            "scope_key": dm_scope,
            "message_id": "om_sec_stop_active",
        },
    ).json()
    assert r_stop_active["ok"] is True
    assert r_stop_active["thread_id"] == tid_g2
    assert r_stop_active["run_id"] == rid_g2_active
    assert r_stop_active["command_effect_status"] == "pending_cancel"

    # 5. Idempotent `command_effect_status='done'` activity timestamp update:
    # First transition from `pending_cancel` -> `done` at t0 + 10m advances `last_conversation_activity_at`,
    # but repeating `command_effect_status='done'` at t0 + 20m does NOT advance it again!
    t_done_1 = t0 + timedelta(minutes=10)
    store.current_time = t_done_1
    client.post(
        "/api/v1/dalton/channels/internal/inbound/progress",
        headers=headers,
        json={
            "platform": "feishu",
            "message_id": "om_sec_stop_active",
            "status": "completed",
            "command_effect_status": "done",
            "command_reply_pending": False,
        },
    )
    assert (
        store.session_generations[("feishu", dm_scope, "u-alice")][
            "last_conversation_activity_at"
        ]
        == t_done_1
    )

    t_done_2 = t0 + timedelta(minutes=20)
    store.current_time = t_done_2
    client.post(
        "/api/v1/dalton/channels/internal/inbound/progress",
        headers=headers,
        json={
            "platform": "feishu",
            "message_id": "om_sec_stop_active",
            "status": "completed",
            "command_effect_status": "done",
            "command_reply_pending": False,
        },
    )
    assert (
        store.session_generations[("feishu", dm_scope, "u-alice")][
            "last_conversation_activity_at"
        ]
        == t_done_1
    )

    # 6. Command redelivery & recovery authorization:
    # Execute `workspace_list` while u-alice has access to Alpha, alpha, Beta
    r_list_1 = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_list",
            "platform": "feishu",
            "platform_user_id": "ou_alice_sec",
            "chat_type": "dm",
            "scope_key": dm_scope,
            "message_id": "om_sec_list_1",
        },
    ).json()
    assert r_list_1["ok"] is True
    assert {w["workspace_id"] for w in r_list_1["workspaces"]} == {
        ws_upper,
        ws_lower,
        ws_extra,
    }

    # Revoke `ws_extra` from u-alice -> replaying `om_sec_list_1` filters out `ws_extra`!
    writable_by_user["u-alice"].pop(ws_extra, None)
    r_list_replay = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_list",
            "platform": "feishu",
            "platform_user_id": "ou_alice_sec",
            "chat_type": "dm",
            "scope_key": dm_scope,
            "message_id": "om_sec_list_1",
        },
    ).json()
    assert r_list_replay["ok"] is True
    assert r_list_replay["duplicate"] is True
    assert {w["workspace_id"] for w in r_list_replay["workspaces"]} == {
        ws_upper,
        ws_lower,
    }

    # Rebind `ou_alice_sec` to `u-bob` -> replaying `om_sec_list_1` (originally executed by `u-alice`)
    # MUST fail with `not_linked` and mark the command row ignored/done without leaking u-alice's workspaces!
    channel_test_env["current_web_user"]["user_id"] = "u-bob"
    code_bob = client.post(
        "/api/v1/dalton/channels/bind-codes", json={"platform": "feishu"}
    ).json()["code"]
    client.post(
        "/api/v1/dalton/channels/internal/bind-code/consume",
        headers=headers,
        json={
            "action": "bind",
            "platform": "feishu",
            "platform_user_id": "ou_alice_sec",
            "code": code_bob,
            "is_group": False,
        },
    )
    r_list_hijack = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_list",
            "platform": "feishu",
            "platform_user_id": "ou_alice_sec",
            "chat_type": "dm",
            "scope_key": dm_scope,
            "message_id": "om_sec_list_1",
        },
    ).json()
    assert r_list_hijack["ok"] is False
    assert r_list_hijack["linked"] is False
    assert r_list_hijack["deny_reason"] == "not_linked"
    assert "workspaces" not in r_list_hijack
    assert "command_reply_pending" not in r_list_hijack
    hijack_row = store.inbound_events[("feishu", "om_sec_list_1")]
    assert hijack_row["status"] == "ignored"
    assert hijack_row["command_effect_status"] == "done"
    assert hijack_row["command_reply_pending"] is False
    assert hijack_row["dalton_user_id"] == "u-alice"
    assert "workspaces" not in (hijack_row.get("command_result") or {})

    # Bind `ou_alice_sec_2` for u-alice to test HITL & I-6 spoofing protection
    channel_test_env["current_web_user"]["user_id"] = "u-alice"
    code_a2 = client.post(
        "/api/v1/dalton/channels/bind-codes", json={"platform": "feishu"}
    ).json()["code"]
    client.post(
        "/api/v1/dalton/channels/internal/bind-code/consume",
        headers=headers,
        json={
            "action": "bind",
            "platform": "feishu",
            "platform_user_id": "ou_alice_sec_2",
            "code": code_a2,
            "is_group": False,
        },
    )
    dm_scope_2 = "dm:ou_alice_sec_2"
    r_in_s2 = client.post(
        "/api/v1/dalton/channels/internal/inbound/register-and-resolve",
        headers=headers,
        json={
            "platform": "feishu",
            "platform_user_id": "ou_alice_sec_2",
            "chat_type": "dm",
            "chat_address": "feishu:@me",
            "thread_scope_key": dm_scope_2,
            "message_id": "om_s2_g1",
        },
    ).json()
    assert r_in_s2["generation"] == 1
    tid_s2_g1 = str(uuid4())
    rid_s2_g1 = str(uuid4())
    client.post(
        "/api/v1/dalton/channels/internal/inbound/progress",
        headers=headers,
        json={
            "platform": "feishu",
            "message_id": "om_s2_g1",
            "status": "streaming",
            "thread_id": tid_s2_g1,
            "run_id": rid_s2_g1,
            "turn_index": 1,
            "thread_watch": {
                "thread_id": tid_s2_g1,
                "dalton_user_id": "u-alice",
                "platform": "feishu",
                "target_address": "feishu:@me",
                "scope_key": dm_scope_2,
                "generation": 1,
                "last_seen_turn_index": 1,
                "watch_active": True,
            },
        },
    )
    # Advance session to gen 2 via `/new` and set an active pending_interrupt on gen 2
    client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "new",
            "platform": "feishu",
            "platform_user_id": "ou_alice_sec_2",
            "chat_type": "dm",
            "scope_key": dm_scope_2,
            "message_id": "om_s2_new_g2",
        },
    )
    tid_s2_g2 = str(uuid4())
    rid_s2_g2 = str(uuid4())
    int_g2 = {
        "interrupt_id": "int_g2_active",
        "thread_id": tid_s2_g2,
        "run_id": rid_s2_g2,
        "generation": 2,
    }
    r_set_int_g2 = client.post(
        "/api/v1/dalton/channels/internal/inbound/progress",
        headers=headers,
        json={
            "session_interrupt_update": {
                "platform": "feishu",
                "scope_key": dm_scope_2,
                "dalton_user_id": "u-alice",
                "generation": 2,
                "thread_id": tid_s2_g2,
                "run_id": rid_s2_g2,
                "interrupt_id": "int_g2_active",
                "pending_interrupt": int_g2,
            },
            "thread_watch": {
                "thread_id": tid_s2_g2,
                "dalton_user_id": "u-alice",
                "platform": "feishu",
                "target_address": "feishu:@me",
                "scope_key": dm_scope_2,
                "generation": 2,
                "last_seen_turn_index": 1,
                "watch_active": True,
                "pending_interrupt": int_g2,
            },
        },
    ).json()
    assert r_set_int_g2["session_is_current_for_interrupt"] is True
    assert (
        store.session_generations[("feishu", dm_scope_2, "u-alice")][
            "pending_interrupt"
        ]
        == int_g2
    )
    g1_source = store.inbound_events[("feishu", "om_s2_g1")]
    assert g1_source["session_generation"] == 1
    assert str(g1_source["thread_id"]) == tid_s2_g1
    assert g1_source["run_id"] == rid_s2_g1

    # 7. `generation: None` sourced from stale gen-1 `tid_s2_g1` must not clear gen 2.
    # A clear whose interrupt_id, run_id, and thread_id do not match the current
    # interrupt is refused even when generation 2 is the current session.
    r_stale_none_gen = client.post(
        "/api/v1/dalton/channels/internal/inbound/progress",
        headers=headers,
        json={
            "session_interrupt_update": {
                "platform": "feishu",
                "scope_key": dm_scope_2,
                "dalton_user_id": "u-alice",
                "generation": None,
                "thread_id": tid_s2_g1,
                "run_id": rid_s2_g1,
                "pending_interrupt": None,
            },
        },
    ).json()
    assert r_stale_none_gen["session_is_current_for_interrupt"] is False
    assert (
        store.session_generations[("feishu", dm_scope_2, "u-alice")][
            "pending_interrupt"
        ]
        == int_g2
    )

    r_wrong_clear = client.post(
        "/api/v1/dalton/channels/internal/inbound/progress",
        headers=headers,
        json={
            "session_interrupt_update": {
                "platform": "feishu",
                "scope_key": dm_scope_2,
                "dalton_user_id": "u-alice",
                "generation": 2,
                "thread_id": str(uuid4()),
                "run_id": str(uuid4()),
                "interrupt_id": "wrong_int_id",
                "pending_interrupt": None,
            },
        },
    ).json()
    assert r_wrong_clear["session_is_current_for_interrupt"] is True
    assert (
        store.session_generations[("feishu", dm_scope_2, "u-alice")][
            "pending_interrupt"
        ]
        == int_g2
    )

    # Clearing with matching generation=2 AND matching interrupt_id succeeds
    client.post(
        "/api/v1/dalton/channels/internal/inbound/progress",
        headers=headers,
        json={
            "session_interrupt_update": {
                "platform": "feishu",
                "scope_key": dm_scope_2,
                "dalton_user_id": "u-alice",
                "generation": 2,
                "thread_id": tid_s2_g2,
                "run_id": rid_s2_g2,
                "interrupt_id": "int_g2_active",
                "pending_interrupt": None,
            },
        },
    )
    assert (
        store.session_generations[("feishu", dm_scope_2, "u-alice")][
            "pending_interrupt"
        ]
        is None
    )

    # 8. `I-6` (`authorize_and_claim_delivery`) rejects spoofed `source_generation` / `source_scope_key`
    # when they disagree with the persisted `dalton_channel_inbound_events` row (`tid_s2_g1`, gen 1, `dm_scope_2`)
    r_spoof_gen = client.post(
        "/api/v1/dalton/channels/internal/deliveries/authorize-and-claim",
        headers=headers,
        json={
            "delivery_key": f"fallback:{rid_s2_g1}:spoof",
            "kind": "fallback",
            "user_id": "u-alice",
            "thread_id": tid_s2_g1,
            "run_id": rid_s2_g1,
            "platform": "feishu",
            "has_non_empty_text": True,
            "total_chunks": 1,
            "source_scope_key": dm_scope_2,
            "source_generation": 2,
            "activity_origin": "conversation",
        },
    ).json()
    assert r_spoof_gen["claim_status"] == "denied"
    assert r_spoof_gen["code"] == "not_allowed"


def test_weixin_company_user_rejected_on_multi_account_endpoints(
    channel_test_env: dict[str, Any],
) -> None:
    """Company system user is rejected (401) before any Weixin multi-account mutation."""
    client: TestClient = channel_test_env["client"]
    headers = channel_test_env["headers"]
    r_in = client.post(
        "/api/v1/dalton/channels/internal/inbound/register-and-resolve",
        headers={**headers, "X-User-Id": "system:dalton-company"},
        json={
            "platform": "weixin",
            "platform_user_id": "wx_u1@im.wechat",
            "chat_type": "dm",
            "chat_address": "weixin:@me",
            "thread_scope_key": "dm:wx_u1@im.wechat",
            "message_id": "wx_comp_1",
        },
    )
    assert r_in.status_code == 401


def test_bind_message_id_persists_command_result_and_replay_does_not_reapply(
    channel_test_env: dict[str, Any],
) -> None:
    """I-2 stores command_result in the same transaction as bind/unbind.

    A repeated message_id returns that result with duplicate=True and does not
    bind, unbind, or revoke again. Omitting message_id leaves the response
    without the atomic columns. A later reply acknowledgement is what replay
    returns for command_reply_pending.
    """
    client: TestClient = channel_test_env["client"]
    store: InMemoryChannelStore = channel_test_env["store"]
    headers = channel_test_env["headers"]

    def consume(payload: dict[str, Any]) -> dict[str, Any]:
        res = client.post(
            "/api/v1/dalton/channels/internal/bind-code/consume",
            headers=headers,
            json=payload,
        )
        assert res.status_code == 200, res.text
        return res.json()

    code = client.post(
        "/api/v1/dalton/channels/bind-codes", json={"platform": "feishu"}
    ).json()["code"]
    bind_body = {
        "action": "bind",
        "platform": "feishu",
        "platform_user_id": "ou_bind_atomic",
        "code": code,
        "is_group": False,
        "message_id": "om_bind_atomic_1",
        "chat_type": "dm",
        "chat_address": "feishu:@me",
        "scope_key": "dm:ou_bind_atomic",
        "request_key": str(uuid4()),
    }
    first = consume(bind_body)
    assert first["ok"] is True
    assert first["duplicate"] is False
    assert first["command_effect_status"] == "done"
    assert first["command_reply_pending"] is True
    assert store.identities[("u-alice", "feishu")]["platform_user_id"] == "ou_bind_atomic"
    stored = store.inbound_events[("feishu", "om_bind_atomic_1")]
    assert stored["event_kind"] == "command"
    assert stored["command_effect_status"] == "done"
    assert stored["command_reply_pending"] is True
    assert stored["command_result"]["ok"] is True
    assert stored["command_request"] == {"action": "bind", "is_group": False}
    assert "code" not in stored["command_request"]
    assert code not in stored["raw_payload"].values()

    spare = client.post(
        "/api/v1/dalton/channels/bind-codes", json={"platform": "feishu"}
    ).json()["code"]
    unused_before = sum(1 for row in store.bind_codes.values() if row["used_at"] is None)
    second = consume({**bind_body, "code": spare, "request_key": str(uuid4())})
    assert second["ok"] is True
    assert second["duplicate"] is True
    assert second["command_effect_status"] == "done"
    assert second["command_reply_pending"] is True
    assert second["user_id"] == "u-alice"
    assert (
        sum(1 for row in store.bind_codes.values() if row["used_at"] is None)
        == unused_before
    )
    assert len(store.identities) == 1

    progress = client.post(
        "/api/v1/dalton/channels/internal/inbound/progress",
        headers=headers,
        json={
            "platform": "feishu",
            "message_id": "om_bind_atomic_1",
            "status": "completed",
            "command_reply_pending": False,
        },
    )
    assert progress.status_code == 200, progress.text
    replay = consume({**bind_body, "code": spare})
    assert replay["duplicate"] is True
    assert replay["ok"] is True
    assert replay["command_reply_pending"] is False
    assert (
        store.inbound_events[("feishu", "om_bind_atomic_1")]["command_reply_pending"]
        is False
    )

    unbind_body = {
        "action": "unbind",
        "platform": "feishu",
        "platform_user_id": "ou_bind_atomic",
        "is_group": False,
        "message_id": "om_unbind_atomic_1",
        "chat_type": "dm",
        "chat_address": "feishu:@me",
        "scope_key": "dm:ou_bind_atomic",
        "request_key": str(uuid4()),
    }
    unbind_first = consume(unbind_body)
    assert unbind_first["ok"] is True
    assert unbind_first["duplicate"] is False
    assert unbind_first["command_effect_status"] == "done"
    assert unbind_first["command_reply_pending"] is True
    gen_key = ("feishu", "dm:ou_bind_atomic", "u-alice")
    assert store.session_generations[gen_key]["generation"] == 2
    assert ("u-alice", "feishu") not in store.identities
    unbind_second = consume({**unbind_body, "request_key": str(uuid4())})
    assert unbind_second["duplicate"] is True
    assert unbind_second["ok"] is True
    assert store.session_generations[gen_key]["generation"] == 2

    group_code = client.post(
        "/api/v1/dalton/channels/bind-codes", json={"platform": "feishu"}
    ).json()["code"]
    group_body = {
        "action": "bind",
        "platform": "feishu",
        "platform_user_id": "ou_bind_atomic",
        "code": group_code,
        "is_group": True,
        "message_id": "om_bind_group_atomic",
        "chat_type": "group",
        "chat_address": "feishu:oc_group_atomic",
        "scope_key": "chat:oc_group_atomic",
        "request_key": str(uuid4()),
    }
    group_first = consume(group_body)
    assert group_first["ok"] is False
    assert group_first["reason"] == "revoked_in_group"
    assert group_first["duplicate"] is False
    assert group_first["command_effect_status"] == "done"
    assert group_first["command_reply_pending"] is True
    revoked = [
        row
        for row in store.bind_codes.values()
        if row["revoked_reason"] == "sent_in_group"
    ]
    assert len(revoked) == 1
    other_code = client.post(
        "/api/v1/dalton/channels/bind-codes", json={"platform": "feishu"}
    ).json()["code"]
    unused_after_revoke = sum(
        1 for row in store.bind_codes.values() if row["used_at"] is None
    )
    group_second = consume(
        {**group_body, "code": other_code, "request_key": str(uuid4())}
    )
    assert group_second["duplicate"] is True
    assert group_second["reason"] == "revoked_in_group"
    assert (
        sum(1 for row in store.bind_codes.values() if row["used_at"] is None)
        == unused_after_revoke
    )
    assert (
        len(
            [
                row
                for row in store.bind_codes.values()
                if row["revoked_reason"] == "sent_in_group"
            ]
        )
        == 1
    )

    invalid = consume(
        {
            "action": "bind",
            "platform": "feishu",
            "platform_user_id": "ou_bind_invalid",
            "code": "ZZZZZZ",
            "is_group": False,
            "message_id": "om_bind_invalid_atomic",
            "chat_type": "dm",
            "chat_address": "feishu:@me",
            "scope_key": "dm:ou_bind_invalid",
            "request_key": str(uuid4()),
        }
    )
    assert invalid["ok"] is False
    assert invalid["reason"] == "invalid_or_expired"
    assert invalid.get("user_id") is None
    assert invalid["command_reply_pending"] is True
    assert ("u-alice", "feishu") not in store.identities

    discord_code = client.post(
        "/api/v1/dalton/channels/bind-codes", json={"platform": "discord"}
    ).json()["code"]
    mismatch = consume(
        {
            "action": "bind",
            "platform": "feishu",
            "platform_user_id": "ou_bind_mismatch",
            "code": discord_code,
            "is_group": False,
            "message_id": "om_bind_mismatch_atomic",
            "chat_type": "dm",
            "chat_address": "feishu:@me",
            "scope_key": "dm:ou_bind_mismatch",
            "request_key": str(uuid4()),
        }
    )
    assert mismatch["ok"] is False
    assert mismatch["reason"] == "platform_mismatch"
    assert mismatch["expected_platform"] == "discord"
    assert mismatch["command_reply_pending"] is True
    assert store.bind_codes[hash_bind_code(discord_code)]["used_at"] is None
    assert store.bind_codes[hash_bind_code(discord_code)]["revoked_reason"] is None

    # Startup recovery must return the unfinished confirmations, including
    # unbind after the identity is gone and failed binds with no Dalton user.
    # It must not return the bind whose confirmation was already acknowledged,
    # and the read must not restore that identity or consume the mismatched code.
    gen_before = dict(store.session_generations[gen_key])
    assert gen_before["generation"] == 2
    identity_keys = set(store.identities)
    recovered = client.get(
        "/api/v1/dalton/channels/internal/recover",
        headers=headers,
        params={"mode": "startup"},
    )
    assert recovered.status_code == 200, recovered.text
    by_id = {row["message_id"]: row for row in recovered.json()["inbound_events"]}
    assert "om_bind_atomic_1" not in by_id

    unbind_row = by_id["om_unbind_atomic_1"]
    assert unbind_row["event_kind"] == "command"
    assert unbind_row["status"] == "completed"
    assert unbind_row["dalton_user_id"] == "u-alice"
    assert unbind_row["command_reply_pending"] is True
    assert unbind_row["command_request"] == {"action": "unbind", "is_group": False}
    assert unbind_row["command_result"]["ok"] is True
    assert unbind_row["command_result"]["user_id"] == "u-alice"
    assert "code" not in unbind_row["command_request"]
    assert "code" not in unbind_row["command_result"]

    group_row = by_id["om_bind_group_atomic"]
    assert group_row["dalton_user_id"] is None
    assert group_row["status"] == "failed"
    assert group_row["command_reply_pending"] is True
    assert group_row["command_request"] == {"action": "bind", "is_group": True}
    assert group_row["command_result"]["ok"] is False
    assert group_row["command_result"]["reason"] == "revoked_in_group"
    assert group_code not in group_row["command_request"].values()
    assert group_code not in (group_row.get("raw_payload") or {}).values()

    invalid_row = by_id["om_bind_invalid_atomic"]
    assert invalid_row["dalton_user_id"] is None
    assert invalid_row["status"] == "failed"
    assert invalid_row["command_reply_pending"] is True
    assert invalid_row["command_result"]["ok"] is False
    assert invalid_row["command_result"]["reason"] == "invalid_or_expired"
    assert "ZZZZZZ" not in invalid_row["command_request"].values()
    assert "ZZZZZZ" not in (invalid_row.get("raw_payload") or {}).values()

    mismatch_row = by_id["om_bind_mismatch_atomic"]
    assert mismatch_row["dalton_user_id"] is None
    assert mismatch_row["status"] == "failed"
    assert mismatch_row["command_reply_pending"] is True
    assert mismatch_row["command_result"]["reason"] == "platform_mismatch"
    assert mismatch_row["command_result"]["expected_platform"] == "discord"
    assert "code" not in mismatch_row["command_request"]
    assert discord_code not in mismatch_row["command_request"].values()
    assert discord_code not in (mismatch_row.get("raw_payload") or {}).values()

    assert ("u-alice", "feishu") not in store.identities
    assert set(store.identities) == identity_keys
    assert store.session_generations[gen_key]["generation"] == 2
    assert (
        store.session_generations[gen_key]["last_conversation_activity_at"]
        == gen_before["last_conversation_activity_at"]
    )
    assert store.bind_codes[hash_bind_code(discord_code)]["used_at"] is None
    assert store.bind_codes[hash_bind_code(discord_code)]["revoked_reason"] is None

    plain_code = client.post(
        "/api/v1/dalton/channels/bind-codes", json={"platform": "feishu"}
    ).json()["code"]
    plain = consume(
        {
            "action": "bind",
            "platform": "feishu",
            "platform_user_id": "ou_bind_plain",
            "code": plain_code,
            "is_group": False,
        }
    )
    assert plain["ok"] is True
    assert "duplicate" not in plain
    assert "command_effect_status" not in plain
    assert "command_reply_pending" not in plain


def test_bind_replay_keeps_old_and_consumed_confirmation_shapes(
    channel_test_env: dict[str, Any],
) -> None:
    """A stored confirmation is replayed once, in the shape it was saved.

    An old command_result without delivery_key stays on that key and keeps
    pending false. A consumed result keeps its saved key even when the old
    command_result has none. An existing I-1 row keeps its raw payload and
    ciphertext. A new row strips the token and stores ciphertext.
    """
    client: TestClient = channel_test_env["client"]
    store: InMemoryChannelStore = channel_test_env["store"]
    headers = channel_test_env["headers"]

    def consume(payload: dict[str, Any]) -> dict[str, Any]:
        res = client.post(
            "/api/v1/dalton/channels/internal/bind-code/consume",
            headers=headers,
            json=payload,
        )
        assert res.status_code == 200, res.text
        return res.json()

    spare = client.post(
        "/api/v1/dalton/channels/bind-codes", json={"platform": "feishu"}
    ).json()["code"]
    old_key = ("feishu", "om_old_shape")
    store.inbound_events[old_key] = {
        "platform": "feishu",
        "message_id": "om_old_shape",
        "status": "completed",
        "event_kind": "command",
        "raw_payload": {"marker": "old-raw"},
        "command_request": {"action": "bind", "is_group": False},
        "command_result": {"ok": True, "user_id": "u-alice"},
        "command_effect_status": "done",
        "command_reply_pending": False,
        "consumed_bind_result": None,
    }
    keyed_key = ("feishu", "om_keyed_shape")
    store.inbound_events[keyed_key] = {
        "platform": "feishu",
        "message_id": "om_keyed_shape",
        "status": "completed",
        "event_kind": "command",
        "raw_payload": {"marker": "keyed-raw"},
        "command_request": {"action": "bind", "is_group": False},
        "command_result": {"ok": True, "user_id": "u-alice"},
        "command_effect_status": "done",
        "command_reply_pending": False,
        "consumed_bind_result": {
            "ok": True,
            "action": "bind",
            "user_id": "u-alice",
            "delivery_key": "notice:feishu:om_keyed_shape:bind_ok",
        },
    }
    existing_key = ("weixin", "wx_existing_shape")
    store.inbound_events[existing_key] = {
        "platform": "weixin",
        "message_id": "wx_existing_shape",
        "status": "pending",
        "raw_payload": {"marker": "keep-me", "ilink_bot_id": "bot-existing"},
        "encrypted_weixin_context_token": "already-encrypted",
        "weixin_context_seq": 25,
        "command_result": None,
        "consumed_bind_result": None,
        "command_reply_pending": False,
    }
    identities_before = set(store.identities)
    unused_before = sum(1 for row in store.bind_codes.values() if row["used_at"] is None)

    old_replay = consume(
        {
            "action": "bind",
            "platform": "feishu",
            "platform_user_id": "ou_old_shape",
            "code": spare,
            "is_group": False,
            "message_id": "om_old_shape",
        }
    )
    assert old_replay["duplicate"] is True
    assert old_replay["idempotent"] is True
    assert old_replay["ok"] is True
    assert old_replay["command_reply_pending"] is False
    assert "delivery_key" not in old_replay
    assert store.inbound_events[old_key]["command_reply_pending"] is False
    assert store.inbound_events[old_key]["raw_payload"]["marker"] == "old-raw"
    assert store.inbound_events[old_key]["status"] == "completed"
    old_again = consume(
        {
            "action": "bind",
            "platform": "feishu",
            "platform_user_id": "ou_old_shape",
            "code": spare,
            "is_group": False,
            "inbound_message_id": "om_old_shape",
        }
    )
    assert old_again["duplicate"] is True
    assert "delivery_key" not in old_again
    assert store.bind_codes[hash_bind_code(spare)]["used_at"] is None

    keyed_replay = consume(
        {
            "action": "bind",
            "platform": "feishu",
            "platform_user_id": "ou_keyed_shape",
            "code": spare,
            "is_group": False,
            "message_id": "om_keyed_shape",
        }
    )
    assert keyed_replay["delivery_key"] == "notice:feishu:om_keyed_shape:bind_ok"
    assert keyed_replay["command_reply_pending"] is False
    assert keyed_replay["duplicate"] is True
    assert store.inbound_events[keyed_key]["raw_payload"]["marker"] == "keyed-raw"
    assert store.inbound_events[keyed_key]["command_reply_pending"] is False
    assert "delivery_key" not in store.inbound_events[keyed_key]["command_result"]

    # §6.1: Weixin bind via bind-code is retired and returns `weixin_uses_qr_login` without modifying existing rows
    wx_retired = consume(
        {
            "action": "bind",
            "platform": "weixin",
            "platform_user_id": "wx_existing@im.wechat",
            "code": "ZZZZZZ",
            "is_group": False,
            "inbound_message_id": "wx_existing_shape",
            "weixin_context_token": "plain-token-must-not-replace",
            "weixin_bot_id": "bot-existing",
            "weixin_bot_generation": 4,
        }
    )
    assert wx_retired["ok"] is False
    assert wx_retired["reason"] == "weixin_uses_qr_login"
    existing_row = store.inbound_events[existing_key]
    assert existing_row["status"] == "pending"
    assert existing_row["raw_payload"]["marker"] == "keep-me"
    assert existing_row["encrypted_weixin_context_token"] == "already-encrypted"
    assert set(store.identities) == identities_before
    assert (
        sum(1 for row in store.bind_codes.values() if row["used_at"] is None)
        == unused_before
    )


def test_discord_thread_current_conversation_delivery_claim_and_recovery(
    channel_test_env: dict[str, Any],
) -> None:
    """Verify I-1 -> I-4 -> I-6 -> I-7 recovers and returns `thread_scope_key`
    across inbound events, background runs, and thread watches, retry claims after
    `failed`, duplicate claims (`already_completed` / `in_flight_or_unknown`), and
    explicit `target` rules without altering unauthorized targets or DM/Feishu behavior.
    """
    client: TestClient = channel_test_env["client"]
    store: InMemoryChannelStore = channel_test_env["store"]
    writable: dict[str, dict[str, str]] = channel_test_env["writable_by_user"]
    headers = channel_test_env["headers"]

    ws_id = str(uuid4())
    writable["u-alice"] = {ws_id: "Equities Research"}
    store.workspaces[ws_id] = {
        "workspace_id": UUID(ws_id),
        "user_id": "u-alice",
        "name": "Equities Research",
        "status": "running",
        "is_default": False,
    }

    # Link Discord identity for u-alice
    code_res = client.post(
        "/api/v1/dalton/channels/bind-codes", json={"platform": "discord"}
    )
    assert code_res.status_code == 200
    bind_res = client.post(
        "/api/v1/dalton/channels/internal/bind-code/consume",
        headers=headers,
        json={
            "action": "bind",
            "platform": "discord",
            "platform_user_id": "dc_alice_1",
            "platform_username": "alice",
            "code": code_res.json()["code"],
            "is_group": False,
        },
    )
    assert bind_res.status_code == 200
    assert bind_res.json()["ok"] is True

    parent_addr = "discord:700000001/700000002"
    other_allowed_addr = "discord:700000001/700000099"
    unauthorized_addr = "discord:700000001/700000888"
    thread_scope_key = "chat:700000001/700000002:thread:700000003"
    watch_only_scope_key = "chat:700000001/700000002:thread:700000004"

    # Bind parent_addr and other_allowed_addr to workspace and enable in agent_messages.allowed.
    # I-3 is /internal/session/command. An internal user must already have an inbound
    # membership row on each group address before settings can change that group.
    for addr, cname in ((parent_addr, "equities"), (other_allowed_addr, "alerts")):
        sw_res = client.post(
            "/api/v1/dalton/channels/internal/session/command",
            headers=headers,
            json={
                "cmd": "workspace_switch",
                "platform": "discord",
                "dalton_user_id": "u-alice",
                "chat_type": "group",
                "chat_address": addr,
                "chat_name": cname,
                "scope_key": f"chat:{addr.split(':', 1)[1]}",
                "workspace_id": ws_id,
            },
        )
        assert sw_res.status_code == 200
        assert sw_res.json()["ok"] is True

    for addr, mid in (
        (parent_addr, "msg-member-equities"),
        (other_allowed_addr, "msg-member-alerts"),
    ):
        member_res = client.post(
            "/api/v1/dalton/channels/internal/inbound/register-and-resolve",
            headers=headers,
            json={
                "platform": "discord",
                "platform_user_id": "dc_alice_1",
                "chat_type": "group",
                "chat_address": addr,
                "thread_scope_key": f"chat:{addr.split(':', 1)[1]}",
                "message_id": mid,
                "raw_payload": {"platform_user_id": "dc_alice_1"},
            },
        )
        assert member_res.status_code == 200
        assert member_res.json()["allowed"] is True

    put_settings_res = client.put(
        "/api/v1/dalton/channels/internal/settings",
        headers=headers,
        json={
            "user_id": "u-alice",
            "version": "v1",
            "settings": {
                "discord": {
                    "preferred": "discord:@me",
                    "chats": {
                        parent_addr: {"name": "equities", "workspace_id": ws_id},
                        other_allowed_addr: {"name": "alerts", "workspace_id": ws_id},
                    },
                    "automation_output": {},
                    "agent_messages": {
                        "enabled": True,
                        "allowed": [parent_addr, other_allowed_addr],
                    },
                }
            },
        },
    )
    assert put_settings_res.status_code == 200, put_settings_res.text

    # 1. Register inbound message in Discord guild thread (I-1)
    turn_tid = str(uuid4())
    turn_rid = "run-discord-thread-1"
    i1_res = client.post(
        "/api/v1/dalton/channels/internal/inbound/register-and-resolve",
        headers=headers,
        json={
            "platform": "discord",
            "platform_user_id": "dc_alice_1",
            "chat_type": "group",
            "chat_address": parent_addr,
            "thread_scope_key": thread_scope_key,
            "message_id": "msg-discord-thread-1",
            "request_key": "channel:discord:msg-discord-thread-1",
            "raw_payload": {"text": "analyze nvda"},
        },
    )
    assert i1_res.status_code == 200
    assert i1_res.json()["allowed"] is True

    # Attach thread_id, run_id, and thread_watch via I-7 inbound/progress
    prog_res = client.post(
        "/api/v1/dalton/channels/internal/inbound/progress",
        headers=headers,
        json={
            "platform": "discord",
            "message_id": "msg-discord-thread-1",
            "status": "streaming",
            "thread_id": turn_tid,
            "run_id": turn_rid,
            "turn_index": 0,
            "fallback_pending": True,
            "thread_watch": {
                "thread_id": turn_tid,
                "dalton_user_id": "u-alice",
                "platform": "discord",
                "target_address": parent_addr,
                "scope_key": thread_scope_key,
                "generation": 1,
                "last_seen_turn_index": 0,
                "watch_active": True,
            },
        },
    )
    assert prog_res.status_code == 200

    # 2. Verify I-4 state includes thread_scope_key on current_conversation
    i4_res = client.get(
        "/api/v1/dalton/channels/internal/state",
        headers=headers,
        params={
            "user_id": "u-alice",
            "platform": "discord",
            "thread_id": turn_tid,
            "run_id": turn_rid,
        },
    )
    assert i4_res.status_code == 200
    assert i4_res.json()["current_conversation"] == {
        "address": parent_addr,
        "platform": "discord",
        "thread_id": turn_tid,
        "run_id": turn_rid,
        "external_thread_id": f"discord:{thread_scope_key}:user:u-alice:gen:1",
        "thread_scope_key": thread_scope_key,
    }

    # 3. Scenario A1 (notice with inbound_message_id) returns thread_scope_key
    a1_res = client.post(
        "/api/v1/dalton/channels/internal/deliveries/authorize-and-claim",
        headers=headers,
        json={
            "delivery_key": "notice:discord:msg-discord-thread-1:busy",
            "kind": "notice",
            "user_id": "u-alice",
            "platform": "discord",
            "inbound_message_id": "msg-discord-thread-1",
            "has_non_empty_text": True,
            "total_chunks": 1,
        },
    )
    assert a1_res.status_code == 200
    assert a1_res.json()["claim_status"] == "claimed"
    assert a1_res.json()["target_address"] == parent_addr
    assert a1_res.json()["thread_scope_key"] == thread_scope_key

    # 4. Scenario A2 (current conversation, target=None) returns thread_scope_key and is_current=True
    dkey_current = f"agent:{turn_rid}:tc-current-1"
    a2_res = client.post(
        "/api/v1/dalton/channels/internal/deliveries/authorize-and-claim",
        headers=headers,
        json={
            "delivery_key": dkey_current,
            "kind": "agent_send",
            "user_id": "u-alice",
            "thread_id": turn_tid,
            "run_id": turn_rid,
            "platform": "discord",
            "target": None,
            "has_non_empty_text": True,
            "total_chunks": 1,
        },
    )
    assert a2_res.status_code == 200
    assert a2_res.json()["claim_status"] == "claimed"
    assert a2_res.json()["target_address"] == parent_addr
    assert a2_res.json()["thread_scope_key"] == thread_scope_key
    assert a2_res.json()["is_current"] is True

    # 5. Duplicate claim while in_flight returns in_flight_or_unknown with thread_scope_key
    dup_inflight = client.post(
        "/api/v1/dalton/channels/internal/deliveries/authorize-and-claim",
        headers=headers,
        json={
            "delivery_key": dkey_current,
            "kind": "agent_send",
            "user_id": "u-alice",
            "thread_id": turn_tid,
            "run_id": turn_rid,
            "platform": "discord",
            "target": None,
            "has_non_empty_text": True,
            "total_chunks": 1,
        },
    )
    assert dup_inflight.status_code == 200
    assert dup_inflight.json()["claim_status"] == "in_flight_or_unknown"
    assert dup_inflight.json()["thread_scope_key"] == thread_scope_key

    # 6. Mark delivery failed, then retry claim with same delivery_key -> re-claimed with thread_scope_key
    client.post(
        "/api/v1/dalton/channels/internal/deliveries/progress",
        headers=headers,
        json={
            "delivery_key": dkey_current,
            "status": "failed",
            "error_code": "unavailable",
        },
    )
    retry_claim = client.post(
        "/api/v1/dalton/channels/internal/deliveries/authorize-and-claim",
        headers=headers,
        json={
            "delivery_key": dkey_current,
            "kind": "agent_send",
            "user_id": "u-alice",
            "thread_id": turn_tid,
            "run_id": turn_rid,
            "platform": "discord",
            "target": None,
            "has_non_empty_text": True,
            "total_chunks": 1,
        },
    )
    assert retry_claim.status_code == 200
    assert retry_claim.json()["claim_status"] == "claimed"
    assert retry_claim.json()["thread_scope_key"] == thread_scope_key
    assert retry_claim.json()["is_current"] is True

    # Complete delivery -> increments sent_to_current_count, and duplicate claim returns already_completed with thread_scope_key
    sent_prog = client.post(
        "/api/v1/dalton/channels/internal/deliveries/progress",
        headers=headers,
        json={
            "delivery_key": dkey_current,
            "sent_chunks": 1,
            "total_chunks": 1,
            "status": "sent",
            "first_response_json": {"status": "sent"},
        },
    )
    assert sent_prog.status_code == 200
    assert sent_prog.json()["sent_to_current_count"] == 1

    dup_completed = client.post(
        "/api/v1/dalton/channels/internal/deliveries/authorize-and-claim",
        headers=headers,
        json={
            "delivery_key": dkey_current,
            "kind": "agent_send",
            "user_id": "u-alice",
            "thread_id": turn_tid,
            "run_id": turn_rid,
            "platform": "discord",
            "target": None,
            "has_non_empty_text": True,
            "total_chunks": 1,
        },
    )
    assert dup_completed.status_code == 200
    assert dup_completed.json()["claim_status"] == "already_completed"
    assert dup_completed.json()["thread_scope_key"] == thread_scope_key
    assert dup_completed.json()["is_current"] is True

    # 7. Background run source on the same thread_id (new run_id) recovers thread_scope_key
    bg_rid = "run-discord-bg-2"
    client.post(
        "/api/v1/dalton/channels/internal/inbound/progress",
        headers=headers,
        json={
            "background_run": {
                "run_id": bg_rid,
                "thread_id": turn_tid,
                "dalton_user_id": "u-alice",
                "platform": "discord",
                "target_address": parent_addr,
                "turn_index": 1,
                "status": "streaming",
                "fallback_pending": True,
            }
        },
    )
    bg_claim = client.post(
        "/api/v1/dalton/channels/internal/deliveries/authorize-and-claim",
        headers=headers,
        json={
            "delivery_key": f"agent:{bg_rid}:tc-bg-1",
            "kind": "agent_send",
            "user_id": "u-alice",
            "thread_id": turn_tid,
            "run_id": bg_rid,
            "platform": "discord",
            "target": None,
            "has_non_empty_text": True,
            "total_chunks": 1,
        },
    )
    assert bg_claim.status_code == 200
    assert bg_claim.json()["claim_status"] == "claimed"
    assert bg_claim.json()["target_address"] == parent_addr
    assert bg_claim.json()["thread_scope_key"] == thread_scope_key
    assert bg_claim.json()["is_current"] is True

    # 8. Thread-watch-only source recovers scope_key as thread_scope_key
    watch_tid = str(uuid4())
    watch_rid = "run-discord-watch-3"
    client.post(
        "/api/v1/dalton/channels/internal/inbound/progress",
        headers=headers,
        json={
            "thread_watch": {
                "thread_id": watch_tid,
                "dalton_user_id": "u-alice",
                "platform": "discord",
                "target_address": parent_addr,
                "scope_key": watch_only_scope_key,
                "generation": 1,
                "last_seen_turn_index": 0,
                "watch_active": True,
            }
        },
    )
    watch_claim = client.post(
        "/api/v1/dalton/channels/internal/deliveries/authorize-and-claim",
        headers=headers,
        json={
            "delivery_key": f"agent:{watch_rid}:tc-watch-1",
            "kind": "agent_send",
            "user_id": "u-alice",
            "thread_id": watch_tid,
            "run_id": watch_rid,
            "platform": "discord",
            "target": None,
            "has_non_empty_text": True,
            "total_chunks": 1,
        },
    )
    assert watch_claim.status_code == 200
    assert watch_claim.json()["claim_status"] == "claimed"
    assert watch_claim.json()["target_address"] == parent_addr
    assert watch_claim.json()["thread_scope_key"] == watch_only_scope_key
    assert watch_claim.json()["is_current"] is True

    # 9. Scenario C: explicit target to another allowed channel -> is_current=False, thread_scope_key=None
    other_claim = client.post(
        "/api/v1/dalton/channels/internal/deliveries/authorize-and-claim",
        headers=headers,
        json={
            "delivery_key": f"agent:{turn_rid}:tc-other-1",
            "kind": "agent_send",
            "user_id": "u-alice",
            "thread_id": turn_tid,
            "run_id": turn_rid,
            "platform": "discord",
            "target": other_allowed_addr,
            "has_non_empty_text": True,
            "total_chunks": 1,
        },
    )
    assert other_claim.status_code == 200
    assert other_claim.json()["claim_status"] == "claimed"
    assert other_claim.json()["target_address"] == other_allowed_addr
    assert other_claim.json()["thread_scope_key"] is None
    assert other_claim.json()["is_current"] is False

    # 10. Scenario C: explicit target to an unauthorized channel -> denied (not_allowed)
    unauth_claim = client.post(
        "/api/v1/dalton/channels/internal/deliveries/authorize-and-claim",
        headers=headers,
        json={
            "delivery_key": f"agent:{turn_rid}:tc-unauth-1",
            "kind": "agent_send",
            "user_id": "u-alice",
            "thread_id": turn_tid,
            "run_id": turn_rid,
            "platform": "discord",
            "target": unauthorized_addr,
            "has_non_empty_text": True,
            "total_chunks": 1,
        },
    )
    assert unauth_claim.status_code == 200
    assert unauth_claim.json()["claim_status"] == "denied"
    assert unauth_claim.json()["code"] == "not_allowed"

    # 11. Scenario C: explicit target matching current conversation's chat_address -> is_current=True and thread_scope_key=thread_scope_key
    same_chat_claim = client.post(
        "/api/v1/dalton/channels/internal/deliveries/authorize-and-claim",
        headers=headers,
        json={
            "delivery_key": f"agent:{turn_rid}:tc-same-chat-1",
            "kind": "agent_send",
            "user_id": "u-alice",
            "thread_id": turn_tid,
            "run_id": turn_rid,
            "platform": "discord",
            "target": parent_addr,
            "has_non_empty_text": True,
            "total_chunks": 1,
        },
    )
    assert same_chat_claim.status_code == 200
    assert same_chat_claim.json()["claim_status"] == "claimed"
    assert same_chat_claim.json()["target_address"] == parent_addr
    assert same_chat_claim.json()["thread_scope_key"] == thread_scope_key
    assert same_chat_claim.json()["is_current"] is True

    # 12. I-7 recover (watch_reconnect and startup) enriches background_runs and thread_watches with scope_key / thread_scope_key
    rec_watch = client.get(
        "/api/v1/dalton/channels/internal/recover",
        headers=headers,
        params={"mode": "watch_reconnect", "thread_id": turn_tid},
    )
    assert rec_watch.status_code == 200
    rec_bg_list = rec_watch.json()["background_runs"]
    assert len(rec_bg_list) == 1
    assert rec_bg_list[0]["run_id"] == bg_rid
    assert rec_bg_list[0]["scope_key"] == thread_scope_key
    assert rec_bg_list[0]["thread_scope_key"] == thread_scope_key


def test_discord_native_interactions_session_command_and_recovery_unit(channel_test_env):
    """Covers Discord native interactions (INTERACTION_CREATE) backend contract:
    1. Shared `(platform='discord', scope_key, dalton_user_id)` session state across native and text commands in DM (`dm:<user>`), guild channel (`chat:<guild>/<channel>`), and guild subthread (`chat:<guild>/<parent>:thread:<thread>`), plus two users (`u-alice`, `u-bob`) independently selecting workspaces in the same channel;
    2. Unexecuted native interactions (`native_ack_status in ('unknown', 'failed')`) record `not_executed=True`, `command_effect_status='done'`, `command_reply_pending=False` without touching session generations or activity timestamps, and remain `not_executed=True` on duplicate replay;
    3. Read-only autocomplete (`is_internal_query=True`, omitted `message_id`) returns writable Chinese/UUID workspaces with zero session creation and zero activity timestamp update;
    4. Unlinked user, external group member, and revoked workspace write permission return `allowed=False` with `command_reply_pending=True` on acknowledged native commands and scrub revoked workspace names from `workspace_list` and duplicate/recovery re-verification;
    5. 6-hour inactivity rule resets to Chief of Staff after 6h without activity, while autocomplete, denials, duplicates, and progress updates do not extend `last_conversation_activity_at`;
    6. Interaction and bot tokens are scrubbed from `raw_payload` and `raw_payload_patch`, and closing out `command_reply_pending=False` (`native_reply_status='abandoned_on_restart'`) removes the row from startup recovery.
    """
    client = channel_test_env["client"]
    store: InMemoryChannelStore = channel_test_env["store"]
    headers = channel_test_env["headers"]

    ws_cn = str(uuid4())
    ws_macro = str(uuid4())
    store.workspaces[ws_cn] = {
        "workspace_id": UUID(ws_cn),
        "user_id": "u-bob",
        "name": "A股量化研究",
        "status": "running",
    }
    store.workspaces[ws_macro] = {
        "workspace_id": UUID(ws_macro),
        "user_id": "u-bob",
        "name": "全球宏观对冲",
        "status": "running",
    }
    channel_test_env["writable_by_user"]["u-alice"] = {
        ws_cn: "A股量化研究",
        ws_macro: "全球宏观对冲",
    }
    channel_test_env["writable_by_user"]["u-bob"] = {
        ws_cn: "A股量化研究",
        ws_macro: "全球宏观对冲",
    }
    channel_test_env["tiers"]["u-alice"] = "internal"
    channel_test_env["tiers"]["u-bob"] = "internal"

    guild_id = "932170193180958741"
    channel_id = "1481256083589697566"
    subthread_id = "1481256083589699999"
    guild_chat_id = f"{guild_id}/{channel_id}"
    guild_addr = f"discord:{guild_chat_id}"
    guild_scope = f"chat:{guild_chat_id}"
    thread_scope = f"chat:{guild_chat_id}:thread:{subthread_id}"
    dm_scope_alice = "dm:dc_alice"

    # Bind dc_alice -> u-alice and dc_bob -> u-bob
    for uid, pid in [("u-alice", "dc_alice"), ("u-bob", "dc_bob")]:
        channel_test_env["current_web_user"]["user_id"] = uid
        code_res = client.post(
            "/api/v1/dalton/channels/bind-codes",
            json={"platform": "discord"},
        )
        assert code_res.status_code == 200
        consume_res = client.post(
            "/api/v1/dalton/channels/internal/bind-code/consume",
            headers=headers,
            json={
                "action": "bind",
                "platform": "discord",
                "platform_user_id": pid,
                "code": code_res.json()["code"],
                "is_group": False,
            },
        )
        assert consume_res.status_code == 200
        assert consume_res.json()["ok"] is True
    channel_test_env["current_web_user"]["user_id"] = "u-alice"

    # 1. Autocomplete (`is_internal_query=True`, omitted `message_id`) before any session exists -> zero session row created
    auto_res = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_list",
            "platform": "discord",
            "platform_user_id": "dc_alice",
            "chat_type": "group",
            "chat_address": guild_addr,
            "chat_id": guild_chat_id,
            "scope_key": guild_scope,
            "is_internal_query": True,
            "native_interaction": True,
        },
    )
    assert auto_res.status_code == 200
    auto_body = auto_res.json()
    assert auto_body["ok"] is True
    assert auto_body["allowed"] is True
    assert auto_body["command_reply_pending"] is False
    assert {w["name"] for w in auto_body["workspaces"]} == {"A股量化研究", "全球宏观对冲"}
    assert ("discord", guild_scope, "u-alice") not in store.session_generations

    # 2. Unknown initial callback (`native_ack_status="unknown"`) records `not_executed=True` and creates NO session row
    unk_mid = "inter_ack_unknown_1"
    unk_rkey = str(uuid5(DALTON_CHANNEL_NAMESPACE, f"discord:{unk_mid}"))
    unk_res = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_switch",
            "platform": "discord",
            "platform_user_id": "dc_alice",
            "chat_type": "group",
            "chat_address": guild_addr,
            "chat_id": guild_chat_id,
            "scope_key": guild_scope,
            "message_id": unk_mid,
            "request_key": unk_rkey,
            "target_kind": "workspace_id",
            "workspace_id": ws_cn,
            "workspace_query": ws_cn,
            "native_interaction": True,
            "native_ack_status": "unknown",
            "raw_payload": {
                "native_interaction": True,
                "token": "SHOULD_BE_SCRUBBED_1",
                "discord_interaction": {
                    "id": unk_mid,
                    "token": "SHOULD_BE_SCRUBBED_2",
                    "interaction_token": "SHOULD_BE_SCRUBBED_3",
                },
            },
        },
    )
    assert unk_res.status_code == 200
    unk_body = unk_res.json()
    assert unk_body["ok"] is False
    assert unk_body["not_executed"] is True
    assert unk_body["command_reply_pending"] is False
    assert ("discord", guild_scope, "u-alice") not in store.session_generations
    stored_unk_raw = store.inbound_events[("discord", unk_mid)]["raw_payload"]
    assert "SHOULD_BE_SCRUBBED" not in str(stored_unk_raw)
    assert stored_unk_raw["native_ack_status"] == "unknown"
    assert stored_unk_raw["native_reply_status"] == "not_applicable"

    # Duplicate replay of the unknown-ack interaction still returns not_executed=True without executing
    unk_dup = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_switch",
            "platform": "discord",
            "platform_user_id": "dc_alice",
            "chat_type": "group",
            "chat_address": guild_addr,
            "chat_id": guild_chat_id,
            "scope_key": guild_scope,
            "message_id": unk_mid,
            "request_key": unk_rkey,
            "target_kind": "workspace_id",
            "workspace_id": ws_cn,
            "workspace_query": ws_cn,
            "native_interaction": True,
            "native_ack_status": "acknowledged",
        },
    )
    assert unk_dup.status_code == 200
    assert unk_dup.json()["duplicate"] is True
    assert unk_dup.json()["not_executed"] is True
    assert ("discord", guild_scope, "u-alice") not in store.session_generations

    # 3. Two users (`dc_alice` and `dc_bob`) independently select workspaces in the same guild channel, sharing state with text commands
    alice_sw_mid = "inter_alice_sw_cn"
    alice_sw_res = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_switch",
            "platform": "discord",
            "platform_user_id": "dc_alice",
            "chat_type": "group",
            "chat_address": guild_addr,
            "chat_id": guild_chat_id,
            "scope_key": guild_scope,
            "message_id": alice_sw_mid,
            "request_key": str(uuid5(DALTON_CHANNEL_NAMESPACE, f"discord:{alice_sw_mid}")),
            "target_kind": "workspace_id",
            "workspace_id": ws_cn,
            "workspace_query": ws_cn,
            "native_interaction": True,
            "native_ack_status": "acknowledged",
            "raw_payload": {"native_interaction": True},
        },
    )
    assert alice_sw_res.status_code == 200
    assert alice_sw_res.json()["ok"] is True
    assert alice_sw_res.json()["workspace_id"] == ws_cn
    assert alice_sw_res.json()["workspace_name"] == "A股量化研究"
    assert alice_sw_res.json()["command_reply_pending"] is True

    bob_sw_mid = "inter_bob_sw_macro"
    bob_sw_res = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_switch",
            "platform": "discord",
            "platform_user_id": "dc_bob",
            "chat_type": "group",
            "chat_address": guild_addr,
            "chat_id": guild_chat_id,
            "scope_key": guild_scope,
            "message_id": bob_sw_mid,
            "request_key": str(uuid5(DALTON_CHANNEL_NAMESPACE, f"discord:{bob_sw_mid}")),
            "target_kind": "exact_name",
            "workspace_query": "全球宏观对冲",
            "native_interaction": True,
            "native_ack_status": "acknowledged",
            "raw_payload": {"native_interaction": True},
        },
    )
    assert bob_sw_res.status_code == 200
    assert bob_sw_res.json()["ok"] is True
    assert bob_sw_res.json()["workspace_id"] == ws_macro
    assert bob_sw_res.json()["workspace_name"] == "全球宏观对冲"

    # Text command `/new` from Alice in the same guild channel sees Alice's native workspace (`ws_cn`) and advances generation
    alice_text_new_mid = "msg_alice_text_new_1"
    alice_text_new = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "new",
            "platform": "discord",
            "platform_user_id": "dc_alice",
            "chat_type": "group",
            "chat_address": guild_addr,
            "chat_id": guild_chat_id,
            "scope_key": guild_scope,
            "message_id": alice_text_new_mid,
            "request_key": str(uuid5(DALTON_CHANNEL_NAMESPACE, f"discord:{alice_text_new_mid}")),
        },
    )
    assert alice_text_new.status_code == 200
    assert alice_text_new.json()["ok"] is True
    assert alice_text_new.json()["override_workspace_id"] == ws_cn
    assert alice_text_new.json()["workspace_name"] == "A股量化研究"
    assert alice_sw_res.json()["generation"] == 2
    assert alice_text_new.json()["generation"] == 3

    # Subthread scope (`chat:<guild>/<parent>:thread:<thread>`) and DM scope (`dm:dc_alice`) are isolated from parent guild channel scope
    alice_thread_mid = "inter_alice_subthread_list"
    alice_thread_list = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_list",
            "platform": "discord",
            "platform_user_id": "dc_alice",
            "chat_type": "group",
            "chat_address": guild_addr,
            "chat_id": guild_chat_id,
            "scope_key": thread_scope,
            "message_id": alice_thread_mid,
            "request_key": str(uuid5(DALTON_CHANNEL_NAMESPACE, f"discord:{alice_thread_mid}")),
            "native_interaction": True,
            "native_ack_status": "acknowledged",
        },
    )
    assert alice_thread_list.status_code == 200
    assert alice_thread_list.json()["is_home"] is True
    assert alice_thread_list.json()["current_workspace_name"] == "Chief of Staff"

    alice_dm_mid = "inter_alice_dm_main"
    alice_dm_main = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_switch",
            "platform": "discord",
            "platform_user_id": "dc_alice",
            "chat_type": "dm",
            "chat_address": "discord:@me",
            "chat_id": "@me",
            "scope_key": dm_scope_alice,
            "message_id": alice_dm_mid,
            "request_key": str(uuid5(DALTON_CHANNEL_NAMESPACE, f"discord:{alice_dm_mid}")),
            "target_kind": "home",
            "workspace_query": "home",
            "native_interaction": True,
            "native_ack_status": "acknowledged",
        },
    )
    assert alice_dm_main.status_code == 200
    assert alice_dm_main.json()["ok"] is True
    assert alice_dm_main.json()["is_home"] is True

    # 4. Revoking Alice's write access to `ws_cn` scrubs `ws_cn` from `workspace_list` (both internal autocomplete and normal), denies duplicate replay, and transitions stateful no-arg `/workspace` back to Home with generation + 1 and cleared pending_interrupt
    alice_sess_key = ("discord", guild_scope, "u-alice")
    bob_sess_key = ("discord", guild_scope, "u-bob")
    old_cn_ext_id = alice_text_new.json()["external_thread_id"]
    store.session_generations[alice_sess_key]["pending_interrupt"] = {
        "generation": 3,
        "thread_id": str(uuid4()),
        "run_id": "run-alice-cn-hitl",
        "action_requests": [{"name": "bash"}],
    }
    bob_gen_before_revoke = store.session_generations[bob_sess_key]["generation"]
    thread_gen_before_revoke = store.session_generations[("discord", thread_scope, "u-alice")]["generation"]

    channel_test_env["writable_by_user"]["u-alice"] = {ws_macro: "全球宏观对冲"}
    auto_after_revoke = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_list",
            "platform": "discord",
            "platform_user_id": "dc_alice",
            "chat_type": "group",
            "chat_address": guild_addr,
            "chat_id": guild_chat_id,
            "scope_key": guild_scope,
            "is_internal_query": True,
            "native_interaction": True,
        },
    )
    assert auto_after_revoke.status_code == 200
    assert [w["name"] for w in auto_after_revoke.json()["workspaces"]] == ["全球宏观对冲"]
    assert auto_after_revoke.json()["is_home"] is True
    assert auto_after_revoke.json()["current_workspace_name"] == "Chief of Staff"
    # Read-only autocomplete (`is_internal_query=True` without `message_id`) must NOT mutate the stored session row
    assert store.session_generations[alice_sess_key]["generation"] == 3
    assert store.session_generations[alice_sess_key]["override_workspace_id"] == ws_cn
    assert store.session_generations[alice_sess_key]["pending_interrupt"] is not None

    dup_after_revoke = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_switch",
            "platform": "discord",
            "platform_user_id": "dc_alice",
            "chat_type": "group",
            "chat_address": guild_addr,
            "chat_id": guild_chat_id,
            "scope_key": guild_scope,
            "message_id": alice_sw_mid,
            "request_key": str(uuid5(DALTON_CHANNEL_NAMESPACE, f"discord:{alice_sw_mid}")),
            "target_kind": "workspace_id",
            "workspace_id": ws_cn,
            "workspace_query": ws_cn,
            "native_interaction": True,
            "native_ack_status": "acknowledged",
        },
    )
    assert dup_after_revoke.status_code == 200
    assert dup_after_revoke.json()["allowed"] is False
    assert dup_after_revoke.json()["deny_reason"] == "workspace_write_denied"
    assert dup_after_revoke.json().get("workspace_name") is None
    assert store.session_generations[alice_sess_key]["generation"] == 3
    assert store.session_generations[alice_sess_key]["override_workspace_id"] == ws_cn
    assert store.session_generations[alice_sess_key]["pending_interrupt"] is not None

    # Stateful no-arg `/workspace` (`cmd="workspace_list"`) after `ws_cn` revocation returns Home, increments generation once (3 -> 4), clears override_workspace_id, and clears pending_interrupt
    list_revoke_mid = "inter_alice_list_after_revoke"
    list_revoke_rkey = str(uuid5(DALTON_CHANNEL_NAMESPACE, f"discord:{list_revoke_mid}"))
    list_after_revoke = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_list",
            "platform": "discord",
            "platform_user_id": "dc_alice",
            "chat_type": "group",
            "chat_address": guild_addr,
            "chat_id": guild_chat_id,
            "scope_key": guild_scope,
            "message_id": list_revoke_mid,
            "request_key": list_revoke_rkey,
            "native_interaction": True,
            "native_ack_status": "acknowledged",
        },
    )
    assert list_after_revoke.status_code == 200
    list_revoke_body = list_after_revoke.json()
    assert list_revoke_body["ok"] is True
    assert list_revoke_body["is_home"] is True
    assert list_revoke_body["current_workspace_id"] == str(get_home_workspace_id("u-alice"))
    assert list_revoke_body["current_workspace_name"] == "Chief of Staff"
    assert list_revoke_body["generation"] == 4
    new_home_ext_id = list_revoke_body["external_thread_id"]
    assert new_home_ext_id != old_cn_ext_id
    assert store.session_generations[alice_sess_key]["generation"] == 4
    assert store.session_generations[alice_sess_key]["override_workspace_id"] is None
    assert store.session_generations[alice_sess_key]["pending_interrupt"] is None

    # Replaying the same interaction, running another no-arg `/workspace`, or running `/main` in Home must NOT increment generation again or restore pending_interrupt
    list_revoke_dup = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_list",
            "platform": "discord",
            "platform_user_id": "dc_alice",
            "chat_type": "group",
            "chat_address": guild_addr,
            "chat_id": guild_chat_id,
            "scope_key": guild_scope,
            "message_id": list_revoke_mid,
            "request_key": list_revoke_rkey,
            "native_interaction": True,
            "native_ack_status": "acknowledged",
        },
    )
    assert list_revoke_dup.status_code == 200
    assert list_revoke_dup.json()["duplicate"] is True
    assert list_revoke_dup.json()["generation"] == 4
    assert store.session_generations[alice_sess_key]["generation"] == 4
    assert store.session_generations[alice_sess_key]["pending_interrupt"] is None

    list_again_mid = "inter_alice_list_again_in_home"
    list_again_res = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_list",
            "platform": "discord",
            "platform_user_id": "dc_alice",
            "chat_type": "group",
            "chat_address": guild_addr,
            "chat_id": guild_chat_id,
            "scope_key": guild_scope,
            "message_id": list_again_mid,
            "request_key": str(uuid5(DALTON_CHANNEL_NAMESPACE, f"discord:{list_again_mid}")),
            "native_interaction": True,
            "native_ack_status": "acknowledged",
        },
    )
    assert list_again_res.status_code == 200
    assert list_again_res.json()["is_home"] is True
    assert list_again_res.json()["generation"] == 4
    assert store.session_generations[alice_sess_key]["generation"] == 4
    assert store.session_generations[alice_sess_key]["pending_interrupt"] is None

    main_in_home_mid = "inter_alice_main_in_home"
    main_in_home_res = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_switch",
            "platform": "discord",
            "platform_user_id": "dc_alice",
            "chat_type": "group",
            "chat_address": guild_addr,
            "chat_id": guild_chat_id,
            "scope_key": guild_scope,
            "message_id": main_in_home_mid,
            "request_key": str(uuid5(DALTON_CHANNEL_NAMESPACE, f"discord:{main_in_home_mid}")),
            "target_kind": "home",
            "workspace_query": "home",
            "native_interaction": True,
            "native_ack_status": "acknowledged",
        },
    )
    assert main_in_home_res.status_code == 200
    assert main_in_home_res.json()["is_home"] is True
    assert main_in_home_res.json()["generation"] == 4
    assert store.session_generations[alice_sess_key]["generation"] == 4
    assert store.session_generations[alice_sess_key]["pending_interrupt"] is None

    # Subsequent normal inbound message resolves to Home with generation 4, new external_thread_id, and no pending_interrupt
    msg_after_revoke_mid = "msg_alice_home_after_revoke_1"
    msg_after_revoke = client.post(
        "/api/v1/dalton/channels/internal/inbound/register-and-resolve",
        headers=headers,
        json={
            "platform": "discord",
            "platform_user_id": "dc_alice",
            "chat_type": "group",
            "chat_address": guild_addr,
            "thread_scope_key": guild_scope,
            "message_id": msg_after_revoke_mid,
            "request_key": str(uuid5(DALTON_CHANNEL_NAMESPACE, f"discord:{msg_after_revoke_mid}")),
            "raw_payload": {"content": "hello home"},
        },
    )
    assert msg_after_revoke.status_code == 200
    msg_after_body = msg_after_revoke.json()
    assert msg_after_body["allowed"] is True
    assert msg_after_body["workspace_id"] == str(get_home_workspace_id("u-alice"))
    assert msg_after_body["generation"] == 4
    assert msg_after_body["external_thread_id"] == new_home_ext_id
    assert msg_after_body.get("pending_interrupt") is None

    # Other user (`dc_bob`) and other scope (`thread_scope`) remain unchanged
    assert store.session_generations[bob_sess_key]["generation"] == bob_gen_before_revoke
    assert store.session_generations[bob_sess_key]["override_workspace_id"] == ws_macro
    assert store.session_generations[("discord", thread_scope, "u-alice")]["generation"] == thread_gen_before_revoke

    # 4b. `workspace_ambiguous` candidate visibility re-filtering on replay (revoke one vs revoke all) without auto-selecting
    ws_amb_1 = str(uuid4())
    ws_amb_2 = str(uuid4())
    store.workspaces[ws_amb_1] = {
        "workspace_id": UUID(ws_amb_1),
        "user_id": "u-bob",
        "name": "量化研究",
        "status": "running",
    }
    store.workspaces[ws_amb_2] = {
        "workspace_id": UUID(ws_amb_2),
        "user_id": "u-bob",
        "name": "量化研究",
        "status": "running",
    }
    channel_test_env["writable_by_user"]["u-alice"] = {
        ws_macro: "全球宏观对冲",
        ws_amb_1: "量化研究",
        ws_amb_2: "量化研究",
    }
    alice_sess_key = ("discord", guild_scope, "u-alice")
    alice_activity_before_amb = store.session_generations[alice_sess_key]["last_conversation_activity_at"]
    amb_mid = "inter_alice_ambiguous_1"
    amb_rkey = str(uuid5(DALTON_CHANNEL_NAMESPACE, f"discord:{amb_mid}"))
    amb_res = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_switch",
            "platform": "discord",
            "platform_user_id": "dc_alice",
            "chat_type": "group",
            "chat_address": guild_addr,
            "chat_id": guild_chat_id,
            "scope_key": guild_scope,
            "message_id": amb_mid,
            "request_key": amb_rkey,
            "target_kind": "exact_name",
            "workspace_query": "量化研究",
            "native_interaction": True,
            "native_ack_status": "acknowledged",
        },
    )
    assert amb_res.status_code == 200
    assert amb_res.json()["ok"] is False
    assert amb_res.json()["deny_reason"] == "workspace_ambiguous"
    assert {c["workspace_id"] for c in amb_res.json()["candidates"]} == {ws_amb_1, ws_amb_2}
    assert store.session_generations[alice_sess_key]["last_conversation_activity_at"] == alice_activity_before_amb

    # Revoke one candidate (`ws_amb_2`) and rename `ws_amb_1`: replay removes `ws_amb_2`, updates live name of `ws_amb_1`, persists via Jsonb, and does NOT auto-select `ws_amb_1`
    store.workspaces[ws_amb_1]["name"] = "量化研究-主仓"
    channel_test_env["writable_by_user"]["u-alice"] = {
        ws_macro: "全球宏观对冲",
        ws_amb_1: "量化研究-主仓",
    }
    amb_replay_1 = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_switch",
            "platform": "discord",
            "platform_user_id": "dc_alice",
            "chat_type": "group",
            "chat_address": guild_addr,
            "chat_id": guild_chat_id,
            "scope_key": guild_scope,
            "message_id": amb_mid,
            "request_key": amb_rkey,
            "target_kind": "exact_name",
            "workspace_query": "量化研究",
            "native_interaction": True,
            "native_ack_status": "acknowledged",
        },
    )
    assert amb_replay_1.status_code == 200
    assert amb_replay_1.json()["duplicate"] is True
    assert amb_replay_1.json()["ok"] is False
    assert amb_replay_1.json()["deny_reason"] == "workspace_ambiguous"
    assert amb_replay_1.json()["candidates"] == [
        {"workspace_id": ws_amb_1, "name": "量化研究-主仓"}
    ]
    assert store.inbound_events[("discord", amb_mid)]["command_result"]["candidates"] == [
        {"workspace_id": ws_amb_1, "name": "量化研究-主仓"}
    ]
    assert store.inbound_events[("discord", amb_mid)]["command_result"]["deny_reason"] == "workspace_ambiguous"
    assert store.session_generations[alice_sess_key]["last_conversation_activity_at"] == alice_activity_before_amb

    # Revoke all candidates (`ws_amb_1` and `ws_amb_2`): replay returns `candidates=[]` and `deny_reason="workspace_write_denied"`, persisted via Jsonb
    channel_test_env["writable_by_user"]["u-alice"] = {ws_macro: "全球宏观对冲"}
    amb_replay_all_revoked = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_switch",
            "platform": "discord",
            "platform_user_id": "dc_alice",
            "chat_type": "group",
            "chat_address": guild_addr,
            "chat_id": guild_chat_id,
            "scope_key": guild_scope,
            "message_id": amb_mid,
            "request_key": amb_rkey,
            "target_kind": "exact_name",
            "workspace_query": "量化研究",
            "native_interaction": True,
            "native_ack_status": "acknowledged",
        },
    )
    assert amb_replay_all_revoked.status_code == 200
    assert amb_replay_all_revoked.json()["duplicate"] is True
    assert amb_replay_all_revoked.json()["ok"] is False
    assert amb_replay_all_revoked.json()["deny_reason"] == "workspace_write_denied"
    assert amb_replay_all_revoked.json()["candidates"] == []
    assert "量化研究-主仓" not in str(amb_replay_all_revoked.json())
    assert ws_amb_1 not in str(amb_replay_all_revoked.json())
    assert ws_amb_2 not in str(amb_replay_all_revoked.json())
    assert store.inbound_events[("discord", amb_mid)]["command_result"]["candidates"] == []
    assert store.inbound_events[("discord", amb_mid)]["command_result"]["deny_reason"] == "workspace_write_denied"
    assert store.session_generations[alice_sess_key]["last_conversation_activity_at"] == alice_activity_before_amb

    # Unlinked user native command gets `not_linked` with `command_reply_pending=True` so private ephemeral denial is delivered
    unlinked_mid = "inter_stranger_1"
    unlinked_res = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_list",
            "platform": "discord",
            "platform_user_id": "dc_stranger",
            "chat_type": "group",
            "chat_address": guild_addr,
            "chat_id": guild_chat_id,
            "scope_key": guild_scope,
            "message_id": unlinked_mid,
            "request_key": str(uuid5(DALTON_CHANNEL_NAMESPACE, f"discord:{unlinked_mid}")),
            "native_interaction": True,
            "native_ack_status": "acknowledged",
        },
    )
    assert unlinked_res.status_code == 200
    assert unlinked_res.json()["allowed"] is False
    assert unlinked_res.json()["deny_reason"] == "not_linked"
    assert unlinked_res.json()["command_reply_pending"] is True

    # 5. 6-hour inactivity rule: autocomplete, denials, and duplicates do NOT extend `last_conversation_activity_at`; after >6h, `/new` resets to Chief of Staff
    bob_sess_key = ("discord", guild_scope, "u-bob")
    expired_ts = datetime.now(timezone.utc) - timedelta(hours=6, minutes=5)
    store.session_generations[bob_sess_key]["last_conversation_activity_at"] = expired_ts

    # Autocomplete does not touch `last_conversation_activity_at`
    client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_list",
            "platform": "discord",
            "platform_user_id": "dc_bob",
            "chat_type": "group",
            "chat_address": guild_addr,
            "chat_id": guild_chat_id,
            "scope_key": guild_scope,
            "is_internal_query": True,
            "native_interaction": True,
        },
    )
    assert store.session_generations[bob_sess_key]["last_conversation_activity_at"] == expired_ts

    # Next `/new` after >6h resets Bob's session to Chief of Staff (`override_workspace_id=None`)
    bob_new_after_6h_mid = "inter_bob_new_after_6h"
    bob_new_res = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "new",
            "platform": "discord",
            "platform_user_id": "dc_bob",
            "chat_type": "group",
            "chat_address": guild_addr,
            "chat_id": guild_chat_id,
            "scope_key": guild_scope,
            "message_id": bob_new_after_6h_mid,
            "request_key": str(uuid5(DALTON_CHANNEL_NAMESPACE, f"discord:{bob_new_after_6h_mid}")),
            "native_interaction": True,
            "native_ack_status": "acknowledged",
        },
    )
    assert bob_new_res.status_code == 200
    assert bob_new_res.json()["ok"] is True
    assert bob_new_res.json()["is_home"] is True
    assert bob_new_res.json()["override_workspace_id"] is None
    assert bob_new_res.json()["workspace_name"] == "Chief of Staff"
    assert store.session_generations[bob_sess_key]["last_conversation_activity_at"] > expired_ts

    # 6. Startup recovery & `inbound/progress` token scrubbing: closing out `command_reply_pending=False` with `abandoned_on_restart` removes the row from `/recover`
    prog_res = client.post(
        "/api/v1/dalton/channels/internal/inbound/progress",
        headers=headers,
        json={
            "platform": "discord",
            "message_id": bob_new_after_6h_mid,
            "status": "completed",
            "command_effect_status": "done",
            "command_reply_pending": False,
            "raw_payload_patch": {
                "native_interaction": True,
                "native_reply_status": "abandoned_on_restart",
                "token": "PATCH_SECRET_TOKEN_999",
            },
        },
    )
    assert prog_res.status_code == 200
    patched_raw = store.inbound_events[("discord", bob_new_after_6h_mid)]["raw_payload"]
    assert "PATCH_SECRET_TOKEN_999" not in str(patched_raw)
    assert patched_raw["native_reply_status"] == "abandoned_on_restart"

    rec_startup = client.get(
        "/api/v1/dalton/channels/internal/recover",
        headers=headers,
        params={"mode": "startup"},
    )
    assert rec_startup.status_code == 200
    recovered_mids = {row["message_id"] for row in rec_startup.json()["inbound_events"]}
    assert bob_new_after_6h_mid not in recovered_mids
    assert unk_mid not in recovered_mids

    # 7. Dual-platform sensitive field scrubbing across all three real write paths:
    # (a) `execute_session_command` (`raw_payload`),
    # (b) `update_inbound_progress` (`raw_payload`),
    # (c) `update_inbound_progress` (`raw_payload_patch`),
    # while preserving command results and non-sensitive recovery fields.
    dual_mid = "inter_dual_scrub_1"
    dual_secrets = [
        "WX_CTX_TOK_S1",
        "WX_PLAIN_CTX_S1",
        "SHARED_BOT_TOK_S1",
        "WX_ENC_CTX_S1",
        "WX_ENC_BOT_S1",
        "DC_INTER_TOK_S1",
        "DC_INTER_SNAKE_S1",
        "DC_INTER_CAMEL_S1",
        "DC_BOT_CAMEL_S1",
        "NESTED_RAW_WX_TOK_S1",
        "NESTED_RAW_DC_TOK_S1",
        "NESTED_DI_DC_TOK_S1",
        "NESTED_DI_WX_TOK_S1",
    ]
    dual_cmd_res = client.post(
        "/api/v1/dalton/channels/internal/session/command",
        headers=headers,
        json={
            "cmd": "workspace_list",
            "platform": "discord",
            "platform_user_id": "dc_alice",
            "chat_type": "group",
            "chat_address": guild_addr,
            "chat_id": guild_chat_id,
            "scope_key": guild_scope,
            "message_id": dual_mid,
            "request_key": str(uuid5(DALTON_CHANNEL_NAMESPACE, f"discord:{dual_mid}")),
            "native_interaction": True,
            "native_ack_status": "acknowledged",
            "raw_payload": {
                "native_interaction": True,
                "native_ack_status": "acknowledged",
                "ilink_bot_id": "wx_bot_keep@im.wechat",
                "seq": 77,
                "weixin_context_token": "WX_CTX_TOK_S1",
                "context_token": "WX_PLAIN_CTX_S1",
                "bot_token": "SHARED_BOT_TOK_S1",
                "encrypted_weixin_context_token": "WX_ENC_CTX_S1",
                "encrypted_bot_token": "WX_ENC_BOT_S1",
                "token": "DC_INTER_TOK_S1",
                "interaction_token": "DC_INTER_SNAKE_S1",
                "interactionToken": "DC_INTER_CAMEL_S1",
                "botToken": "DC_BOT_CAMEL_S1",
                "raw": {
                    "keep_field": "raw_kept_1",
                    "weixin_context_token": "NESTED_RAW_WX_TOK_S1",
                    "token": "NESTED_RAW_DC_TOK_S1",
                },
                "discord_interaction": {
                    "id": dual_mid,
                    "command_name": "workspace",
                    "token": "NESTED_DI_DC_TOK_S1",
                    "weixin_context_token": "NESTED_DI_WX_TOK_S1",
                },
            },
        },
    )
    assert dual_cmd_res.status_code == 200
    assert dual_cmd_res.json()["ok"] is True
    stored_after_cmd = store.inbound_events[("discord", dual_mid)]["raw_payload"]
    for secret in dual_secrets:
        assert secret not in str(stored_after_cmd)
    assert stored_after_cmd["ilink_bot_id"] == "wx_bot_keep@im.wechat"
    assert stored_after_cmd["seq"] == 77
    assert stored_after_cmd["raw"] == {"keep_field": "raw_kept_1"}
    assert stored_after_cmd["discord_interaction"] == {
        "id": dual_mid,
        "command_name": "workspace",
    }

    # (b) `update_inbound_progress` with full `raw_payload` replacement containing both platforms' sensitive fields
    replace_secrets = [
        "WX_CTX_TOK_S2",
        "WX_PLAIN_CTX_S2",
        "SHARED_BOT_TOK_S2",
        "WX_ENC_CTX_S2",
        "WX_ENC_BOT_S2",
        "DC_INTER_TOK_S2",
        "DC_INTER_SNAKE_S2",
        "DC_INTER_CAMEL_S2",
        "DC_BOT_CAMEL_S2",
        "NESTED_RAW_WX_TOK_S2",
        "NESTED_RAW_DC_TOK_S2",
        "NESTED_DI_DC_TOK_S2",
        "NESTED_DI_WX_TOK_S2",
    ]
    prog_full_res = client.post(
        "/api/v1/dalton/channels/internal/inbound/progress",
        headers=headers,
        json={
            "platform": "discord",
            "message_id": dual_mid,
            "raw_payload": {
                "native_interaction": True,
                "native_ack_status": "acknowledged",
                "ilink_bot_id": "wx_bot_keep_2@im.wechat",
                "seq": 88,
                "weixin_context_token": "WX_CTX_TOK_S2",
                "context_token": "WX_PLAIN_CTX_S2",
                "bot_token": "SHARED_BOT_TOK_S2",
                "encrypted_weixin_context_token": "WX_ENC_CTX_S2",
                "encrypted_bot_token": "WX_ENC_BOT_S2",
                "token": "DC_INTER_TOK_S2",
                "interaction_token": "DC_INTER_SNAKE_S2",
                "interactionToken": "DC_INTER_CAMEL_S2",
                "botToken": "DC_BOT_CAMEL_S2",
                "raw": {
                    "keep_field": "raw_kept_2",
                    "context_token": "NESTED_RAW_WX_TOK_S2",
                    "interaction_token": "NESTED_RAW_DC_TOK_S2",
                },
                "discord_interaction": {
                    "id": dual_mid,
                    "command_name": "workspace",
                    "interactionToken": "NESTED_DI_DC_TOK_S2",
                    "encrypted_weixin_context_token": "NESTED_DI_WX_TOK_S2",
                },
            },
        },
    )
    assert prog_full_res.status_code == 200
    stored_after_replace = store.inbound_events[("discord", dual_mid)]["raw_payload"]
    for secret in replace_secrets:
        assert secret not in str(stored_after_replace)
    assert stored_after_replace["ilink_bot_id"] == "wx_bot_keep_2@im.wechat"
    assert stored_after_replace["seq"] == 88
    assert stored_after_replace["raw"] == {"keep_field": "raw_kept_2"}
    assert stored_after_replace["discord_interaction"] == {
        "id": dual_mid,
        "command_name": "workspace",
    }

    # (c) `update_inbound_progress` with `raw_payload_patch` containing both platforms' sensitive fields
    patch_secrets = [
        "WX_CTX_TOK_S3",
        "WX_PLAIN_CTX_S3",
        "SHARED_BOT_TOK_S3",
        "WX_ENC_CTX_S3",
        "WX_ENC_BOT_S3",
        "DC_INTER_TOK_S3",
        "DC_INTER_SNAKE_S3",
        "DC_INTER_CAMEL_S3",
        "DC_BOT_CAMEL_S3",
        "NESTED_RAW_WX_TOK_S3",
        "NESTED_RAW_DC_TOK_S3",
        "NESTED_DI_DC_TOK_S3",
        "NESTED_DI_WX_TOK_S3",
    ]
    prog_patch_res = client.post(
        "/api/v1/dalton/channels/internal/inbound/progress",
        headers=headers,
        json={
            "platform": "discord",
            "message_id": dual_mid,
            "status": "completed",
            "command_effect_status": "done",
            "command_reply_pending": False,
            "raw_payload_patch": {
                "native_interaction": True,
                "native_reply_status": "sent",
                "weixin_context_token": "WX_CTX_TOK_S3",
                "context_token": "WX_PLAIN_CTX_S3",
                "bot_token": "SHARED_BOT_TOK_S3",
                "encrypted_weixin_context_token": "WX_ENC_CTX_S3",
                "encrypted_bot_token": "WX_ENC_BOT_S3",
                "token": "DC_INTER_TOK_S3",
                "interaction_token": "DC_INTER_SNAKE_S3",
                "interactionToken": "DC_INTER_CAMEL_S3",
                "botToken": "DC_BOT_CAMEL_S3",
                "raw": {
                    "keep_field": "raw_kept_3",
                    "bot_token": "NESTED_RAW_WX_TOK_S3",
                    "botToken": "NESTED_RAW_DC_TOK_S3",
                },
                "discord_interaction": {
                    "id": dual_mid,
                    "command_name": "workspace",
                    "botToken": "NESTED_DI_DC_TOK_S3",
                    "context_token": "NESTED_DI_WX_TOK_S3",
                },
            },
        },
    )
    assert prog_patch_res.status_code == 200
    stored_after_patch = store.inbound_events[("discord", dual_mid)]["raw_payload"]
    for secret in patch_secrets:
        assert secret not in str(stored_after_patch)
    assert stored_after_patch["native_reply_status"] == "sent"
    assert stored_after_patch["ilink_bot_id"] == "wx_bot_keep_2@im.wechat"
    assert stored_after_patch["seq"] == 88
    assert stored_after_patch["raw"] == {"keep_field": "raw_kept_3"}
    assert stored_after_patch["discord_interaction"] == {
        "id": dual_mid,
        "command_name": "workspace",
    }
    assert store.inbound_events[("discord", dual_mid)]["command_result"]["ok"] is True


def test_suspended_user_workspace_command_returns_no_workspaces(
    channel_test_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bound Dalton user whose account is suspended is denied as unauthorized on /workspace."""
    from src.server.services import account as account_svc
    from src.server.services import membership as membership_svc
    from src.server.services.account_contract import Account, Org

    client: TestClient = channel_test_env["client"]
    headers = channel_test_env["headers"]
    store: InMemoryChannelStore = channel_test_env["store"]
    channel_test_env["writable_by_user"]["u-alice"] = {
        "ws-1": "Alpha Workspace",
        "ws-2": "Beta Workspace",
    }

    code_res = client.post(
        "/api/v1/dalton/channels/bind-codes", json={"platform": "discord"}
    )
    assert code_res.status_code == 200
    bind_res = client.post(
        "/api/v1/dalton/channels/internal/bind-code/consume",
        headers=headers,
        json={
            "action": "bind",
            "platform": "discord",
            "platform_user_id": "dc_suspended_alice",
            "code": code_res.json()["code"],
            "is_group": False,
        },
    )
    assert bind_res.status_code == 200 and bind_res.json()["ok"] is True
    generations_before = copy.deepcopy(store.session_generations)

    suspended = Account(org=Org("o-1", "Acme", suspended=True), features={"teams": True})
    monkeypatch.setattr(
        membership_svc,
        "teams_door_open",
        create_autospec(membership_svc.teams_door_open, return_value=True),
    )
    monkeypatch.setattr(
        account_svc,
        "read_standing",
        create_autospec(
            account_svc.read_standing,
            return_value=account_svc.Standing(suspended, suspended),
        ),
    )

    for payload in (
        {
            "cmd": "workspace_list",
            "platform": "discord",
            "platform_user_id": "dc_suspended_alice",
            "chat_type": "dm",
            "scope_key": "dm:dc_suspended_alice",
            "is_internal_query": True,
            "native_interaction": True,
        },
        {
            "cmd": "workspace_list",
            "platform": "discord",
            "platform_user_id": "dc_suspended_alice",
            "chat_type": "dm",
            "chat_address": "discord:dm:dc_suspended_alice",
            "scope_key": "dm:dc_suspended_alice",
            "message_id": "msg_suspended_ws_1",
            "request_key": str(uuid4()),
            "native_interaction": True,
        },
    ):
        res = client.post(
            "/api/v1/dalton/channels/internal/session/command",
            headers=headers,
            json=payload,
        )
        assert res.status_code == 200
        body = res.json()
        assert body["ok"] is False
        assert body["linked"] is False
        assert body["allowed"] is False
        assert body["deny_reason"] == "not_linked"
        assert "workspaces" not in body
        assert "suspended" not in json.dumps(body).lower()

    assert store.session_generations == generations_before


@pytest.mark.asyncio
async def test_update_user_channel_settings_discord_channel_deliverable(
    channel_test_env,
) -> None:
    """Adding `discord:<channel_id>` via `update_user_channel_settings` makes `discord:channel:<channel_id>` deliverable."""
    from src.dalton.database.data_task_notifications import _parse_requested_notify_target

    channel_id = "1481256083589697566"
    chat_addr = f"discord:{channel_id}"
    notify_target = f"discord:channel:{channel_id}"

    parsed = _parse_requested_notify_target(notify_target)
    assert parsed == ("discord", "group", channel_id)
    platform, kind, ident = parsed
    assert kind == "group"
    assert f"{platform}:{ident}" == chat_addr

    saved = await cg_db.update_user_channel_settings(
        user_id="u-admin",
        version="v1",
        settings={
            "discord": {
                "preferred": "discord:@me",
                "chats": {
                    chat_addr: {"workspace_id": None, "name": "投研报告频道"},
                },
                "automation_output": {},
                "agent_messages": {"enabled": True, "allowed": ["discord:@me"]},
            }
        },
    )
    assert saved["version"] == "v2"
    assert chat_addr in saved["settings"]["discord"]["chats"]

    async with cg_db.get_db_connection() as conn:
        async with conn.cursor() as cur:
            ok, err, chat_name = await cg_db._verify_group_target_deliverable(
                cur,
                user_id="u-admin",
                user_tier="admin",
                platform=platform,
                chat_address=f"{platform}:{ident}",
                conn=conn,
            )
    assert ok is True
    assert err is None
    assert chat_name == "投研报告频道"

    # Removing the channel via CAS update makes it undeliverable again
    removed = await cg_db.update_user_channel_settings(
        user_id="u-admin",
        version="v2",
        settings={
            "discord": {
                "preferred": "discord:@me",
                "chats": {},
                "automation_output": {},
                "agent_messages": {"enabled": True, "allowed": ["discord:@me"]},
            }
        },
    )
    assert removed["version"] == "v3"

    async with cg_db.get_db_connection() as conn:
        async with conn.cursor() as cur:
            ok_after, err_after, _ = await cg_db._verify_group_target_deliverable(
                cur,
                user_id="u-admin",
                user_tier="admin",
                platform=platform,
                chat_address=f"{platform}:{ident}",
                conn=conn,
            )
    assert ok_after is False
    assert err_after == "Group chat is not bound in channel settings."


@pytest.mark.asyncio
async def test_shared_group_binding_preserves_workspace_on_add_and_keeps_row_on_partial_remove(
    channel_test_env,
) -> None:
    """Shared `dalton_channel_chat_bindings` rows across users (Discord & Feishu):

    1. User A adding an already-bound channel with `workspace_id=None` preserves the existing `workspace_id`.
    2. Renaming syncs `dalton_channel_chat_bindings.chat_name` without clearing `workspace_id`.
    3. User A removing a shared channel keeps `dalton_channel_chat_bindings` while User B still references it
       so User B remains deliverable; once User B also removes it, the shared row is deleted.
    4. User A adding with an explicit non-null writable workspace updates `workspace_id` as allowed.
    """
    store: InMemoryChannelStore = channel_test_env["store"]
    tiers = channel_test_env["tiers"]
    writable_by_user = channel_test_env["writable_by_user"]
    tiers["u-admin-2"] = "admin"

    ws_shared = str(uuid4())
    ws_other = str(uuid4())
    for wid, wname in ((ws_shared, "Shared WS"), (ws_other, "Other WS")):
        store.workspaces[wid] = {
            "workspace_id": UUID(wid),
            "user_id": "u-admin",
            "name": wname,
            "status": "running",
            "is_home": False,
        }
    writable_by_user["u-admin"] = {ws_shared: "Shared WS", ws_other: "Other WS"}
    writable_by_user["u-admin-2"] = {ws_shared: "Shared WS", ws_other: "Other WS"}

    for platform, chat_addr in (
        ("discord", "discord:1481256083589697566"),
        ("feishu", "feishu:oc_shared_group_1"),
    ):
        # 1. u-admin registers chat with ws_shared
        s_a1 = await cg_db.get_channel_internal_state(user_id="u-admin")
        v_a1 = s_a1["settings"]["version"]
        apps_a1 = dict(s_a1["settings"]["apps"])
        apps_a1[platform] = {
            "preferred": f"{platform}:@me",
            "chats": {chat_addr: {"workspace_id": ws_shared, "name": "Original Name"}},
            "automation_output": {},
            "agent_messages": {"enabled": True, "allowed": [f"{platform}:@me"]},
        }
        upd_a1 = await cg_db.update_user_channel_settings(
            user_id="u-admin", version=v_a1, settings=apps_a1
        )
        assert str(store.chat_bindings[(platform, chat_addr)]["workspace_id"]) == ws_shared
        assert store.chat_bindings[(platform, chat_addr)]["chat_name"] == "Original Name"

        # 2. u-admin-2 adds the SAME chat with workspace_id=None -> MUST NOT clear ws_shared!
        s_b1 = await cg_db.get_channel_internal_state(user_id="u-admin-2")
        v_b1 = s_b1["settings"]["version"]
        apps_b1 = dict(s_b1["settings"]["apps"])
        apps_b1[platform] = {
            "preferred": f"{platform}:@me",
            "chats": {chat_addr: {"workspace_id": None, "name": "Original Name"}},
            "automation_output": {},
            "agent_messages": {"enabled": True, "allowed": [f"{platform}:@me"]},
        }
        upd_b1 = await cg_db.update_user_channel_settings(
            user_id="u-admin-2", version=v_b1, settings=apps_b1
        )
        assert str(store.chat_bindings[(platform, chat_addr)]["workspace_id"]) == ws_shared

        # 3. u-admin-2 renames the chat (while workspace_id stays None in u-admin-2's settings) ->
        # chat_name updates to "Renamed Desk" while shared workspace_id stays ws_shared!
        apps_b2 = dict(upd_b1["settings"])
        apps_b2[platform] = {
            "preferred": f"{platform}:@me",
            "chats": {chat_addr: {"workspace_id": None, "name": "Renamed Desk"}},
            "automation_output": {},
            "agent_messages": {"enabled": True, "allowed": [f"{platform}:@me"]},
        }
        upd_b2 = await cg_db.update_user_channel_settings(
            user_id="u-admin-2", version=upd_b1["version"], settings=apps_b2
        )
        assert store.chat_bindings[(platform, chat_addr)]["chat_name"] == "Renamed Desk"
        assert str(store.chat_bindings[(platform, chat_addr)]["workspace_id"]) == ws_shared

        # 4. u-admin removes the chat -> u-admin-2 still has it in settings, so shared row stays and u-admin-2 stays deliverable!
        apps_a2 = dict(upd_a1["settings"])
        apps_a2[platform] = {
            "preferred": f"{platform}:@me",
            "chats": {},
            "automation_output": {},
            "agent_messages": {"enabled": True, "allowed": [f"{platform}:@me"]},
        }
        upd_a2 = await cg_db.update_user_channel_settings(
            user_id="u-admin", version=upd_a1["version"], settings=apps_a2
        )
        assert (platform, chat_addr) in store.chat_bindings
        assert str(store.chat_bindings[(platform, chat_addr)]["workspace_id"]) == ws_shared

        async with cg_db.get_db_connection() as conn:
            async with conn.cursor() as cur:
                ok_b, err_b, cname_b = await cg_db._verify_group_target_deliverable(
                    cur,
                    user_id="u-admin-2",
                    user_tier="admin",
                    platform=platform,
                    chat_address=chat_addr,
                    conn=conn,
                )
        assert ok_b is True
        assert err_b is None
        assert cname_b == "Renamed Desk"

        # 5. u-admin re-adds with explicit non-null writable ws_other -> updates shared workspace_id to ws_other
        apps_a3 = dict(upd_a2["settings"])
        apps_a3[platform] = {
            "preferred": f"{platform}:@me",
            "chats": {chat_addr: {"workspace_id": ws_other, "name": "Renamed Desk"}},
            "automation_output": {},
            "agent_messages": {"enabled": True, "allowed": [f"{platform}:@me"]},
        }
        upd_a3 = await cg_db.update_user_channel_settings(
            user_id="u-admin", version=upd_a2["version"], settings=apps_a3
        )
        assert str(store.chat_bindings[(platform, chat_addr)]["workspace_id"]) == ws_other

        # 6. u-admin-2 removes, then u-admin removes (last owner) -> shared row is deleted
        apps_b3 = dict(upd_b2["settings"])
        apps_b3[platform] = {
            "preferred": f"{platform}:@me",
            "chats": {},
            "automation_output": {},
            "agent_messages": {"enabled": True, "allowed": [f"{platform}:@me"]},
        }
        upd_b3 = await cg_db.update_user_channel_settings(
            user_id="u-admin-2", version=upd_b2["version"], settings=apps_b3
        )
        assert (platform, chat_addr) in store.chat_bindings

        apps_a4 = dict(upd_a3["settings"])
        apps_a4[platform] = {
            "preferred": f"{platform}:@me",
            "chats": {},
            "automation_output": {},
            "agent_messages": {"enabled": True, "allowed": [f"{platform}:@me"]},
        }
        upd_a4 = await cg_db.update_user_channel_settings(
            user_id="u-admin", version=upd_a3["version"], settings=apps_a4
        )
        assert (platform, chat_addr) not in store.chat_bindings

        # 7. Codex #3 order: A registers with ws_shared, B registers with workspace_id=None;
        # A removes first -> shared row stays (ws_shared); B (with null workspace) removes second -> shared row IS deleted!
        apps_a5 = dict(upd_a4["settings"])
        apps_a5[platform] = {
            "preferred": f"{platform}:@me",
            "chats": {chat_addr: {"workspace_id": ws_shared, "name": "Shared Room"}},
            "automation_output": {},
            "agent_messages": {"enabled": True, "allowed": [f"{platform}:@me"]},
        }
        upd_a5 = await cg_db.update_user_channel_settings(
            user_id="u-admin", version=upd_a4["version"], settings=apps_a5
        )
        apps_b4 = dict(upd_b3["settings"])
        apps_b4[platform] = {
            "preferred": f"{platform}:@me",
            "chats": {chat_addr: {"workspace_id": None, "name": "Shared Room"}},
            "automation_output": {},
            "agent_messages": {"enabled": True, "allowed": [f"{platform}:@me"]},
        }
        upd_b4 = await cg_db.update_user_channel_settings(
            user_id="u-admin-2", version=upd_b3["version"], settings=apps_b4
        )
        assert str(store.chat_bindings[(platform, chat_addr)]["workspace_id"]) == ws_shared

        # A removes first -> B still references it, so shared row remains
        apps_a6 = dict(upd_a5["settings"])
        apps_a6[platform] = {
            "preferred": f"{platform}:@me",
            "chats": {},
            "automation_output": {},
            "agent_messages": {"enabled": True, "allowed": [f"{platform}:@me"]},
        }
        await cg_db.update_user_channel_settings(
            user_id="u-admin", version=upd_a5["version"], settings=apps_a6
        )
        assert (platform, chat_addr) in store.chat_bindings

        # B (whose entry has workspace_id=None != ws_shared) removes last -> shared row MUST be deleted!
        apps_b5 = dict(upd_b4["settings"])
        apps_b5[platform] = {
            "preferred": f"{platform}:@me",
            "chats": {},
            "automation_output": {},
            "agent_messages": {"enabled": True, "allowed": [f"{platform}:@me"]},
        }
        await cg_db.update_user_channel_settings(
            user_id="u-admin-2", version=upd_b4["version"], settings=apps_b5
        )
        assert (platform, chat_addr) not in store.chat_bindings


@pytest.mark.asyncio
async def test_discord_channel_entry_endpoint_isolation_and_reference_guard(
    channel_test_env,
) -> None:
    """Covers POST /api/v1/dalton/channels/discord-channels & PUT /settings reference guard:

    1. Non-admin (internal/external) is rejected with 403 on POST /discord-channels.
    2. Missing/null/empty `version`, invalid snowflake, and >255-char display name return 422.
    3. `action="remove"` on POST /discord-channels returns 400 (unsupported in this version).
    4. Adding/renaming succeeds even when Feishu has a deleted/unwritable workspace reference.
    5. Removing via legacy PUT /settings while referenced returns 409 `channel_in_use`:
       - admin gets detailed `references` (automation name/ID/field);
       - non-admin (internal) gets only aggregate `reference_count` with NO names/IDs/fields (Codex #1).
    """
    client: TestClient = channel_test_env["client"]
    store: InMemoryChannelStore = channel_test_env["store"]
    writable_by_user = channel_test_env["writable_by_user"]

    ws_live = str(uuid4())
    ws_stale = str(uuid4())
    store.workspaces[ws_live] = {
        "workspace_id": UUID(ws_live),
        "user_id": "u-admin",
        "name": "Semi Research WS",
        "status": "running",
        "is_home": False,
    }
    writable_by_user["u-admin"] = {ws_live: "Semi Research WS"}

    channel_id = "1481256083589697566"
    chat_addr = f"discord:{channel_id}"
    store.user_settings["u-admin"] = {
        "user_id": "u-admin",
        "version": "v5",
        "apps": {
            "feishu": {
                "preferred": "feishu:@me",
                "chats": {"feishu:oc_stale": {"workspace_id": ws_stale, "name": "Stale Feishu"}},
                "automation_output": {},
                "agent_messages": {"enabled": True, "allowed": ["feishu:@me"]},
            },
            "discord": {
                "preferred": "discord:@me",
                "chats": {},
                "automation_output": {ws_live: chat_addr},
                "agent_messages": {"enabled": True, "allowed": ["discord:@me", chat_addr]},
            },
        },
        "updated_at": datetime.now(timezone.utc),
    }

    # 1. Non-admin -> 403
    for uid in ("u-alice", "u-ext"):
        channel_test_env["current_web_user"]["user_id"] = uid
        r_403 = client.post(
            "/api/v1/dalton/channels/discord-channels",
            json={"action": "add", "channel_id": channel_id, "version": "v1"},
        )
        assert r_403.status_code == 403

    # 2a. Missing / null / empty version -> 422
    channel_test_env["current_web_user"]["user_id"] = "u-admin"
    for bad_ver_payload in (
        {"action": "add", "channel_id": channel_id},
        {"action": "add", "channel_id": channel_id, "version": None},
        {"action": "add", "channel_id": channel_id, "version": ""},
    ):
        r_ver_422 = client.post(
            "/api/v1/dalton/channels/discord-channels",
            json=bad_ver_payload,
        )
        assert r_ver_422.status_code == 422

    # 2b. action="remove" -> 400
    r_remove_400 = client.post(
        "/api/v1/dalton/channels/discord-channels",
        json={"action": "remove", "channel_id": channel_id, "version": "v5"},
    )
    assert r_remove_400.status_code == 400
    assert r_remove_400.json()["code"] == "unsupported_action"
    assert "本版不支持在此移除" in r_remove_400.json()["message"]

    # 2c. Snowflake bounds -> 422
    for bad_id in ("12345", "1234567890123456", "9" * 32, "18446744073709551616"):
        r_bad = client.post(
            "/api/v1/dalton/channels/discord-channels",
            json={"action": "add", "channel_id": bad_id, "version": "v5"},
        )
        assert r_bad.status_code == 422

    # 2d. Name > 255 chars -> 422 on add
    r_long_add = client.post(
        "/api/v1/dalton/channels/discord-channels",
        json={"action": "add", "channel_id": channel_id, "version": "v5", "name": "a" * 256},
    )
    assert r_long_add.status_code == 422

    # 3. Adding Discord channel succeeds despite Feishu pointing to deleted ws_stale (255 chars allowed)
    r_add = client.post(
        "/api/v1/dalton/channels/discord-channels",
        json={"action": "add", "channel_id": channel_id, "version": "v5", "name": "R" * 255},
    )
    assert r_add.status_code == 200
    assert r_add.json()["version"] == "v6"
    assert chat_addr in r_add.json()["settings"]["discord"]["chats"]
    assert (
        r_add.json()["settings"]["feishu"]["chats"]["feishu:oc_stale"]["workspace_id"]
        == ws_stale
    )

    # Max valid 64-bit snowflake (2^64 - 1) also succeeds
    r_max = client.post(
        "/api/v1/dalton/channels/discord-channels",
        json={"action": "add", "channel_id": "18446744073709551615", "version": "v6", "name": "Max"},
    )
    assert r_max.status_code == 200
    assert r_max.json()["version"] == "v7"

    # Name > 255 chars -> 422 on rename
    r_long_ren = client.post(
        "/api/v1/dalton/channels/discord-channels",
        json={"action": "rename", "channel_id": channel_id, "version": "v7", "name": "b" * 256},
    )
    assert r_long_ren.status_code == 422

    # Rename succeeds and syncs chat_bindings.chat_name
    r_ren = client.post(
        "/api/v1/dalton/channels/discord-channels",
        json={"action": "rename", "channel_id": channel_id, "version": "v7", "name": "Renamed Reports"},
    )
    assert r_ren.status_code == 200
    assert r_ren.json()["version"] == "v8"
    assert store.chat_bindings[("discord", chat_addr)]["chat_name"] == "Renamed Reports"

    # 4. Seed automation owned by u-admin referencing discord:channel:<id>
    auto_id = str(uuid4())
    store.automations[auto_id] = {
        "automation_id": auto_id,
        "user_id": "u-admin",
        "name": "AI Daily Digest",
        "deleted_at": None,
        "metadata": {
            "report_profile": {
                "profile": "ai-finance-daily",
                "report_targets": [f"discord:channel:{channel_id}"],
                "text_targets": [f"discord:channel:{channel_id}"],
                "failure_targets": [],
            }
        },
    }

    # 5a. Non-admin (internal u-alice) who spoke in the channel & added it to personal settings
    # removes it via PUT /settings -> 409 contains ONLY count, NEVER other user's automation name/ID/field!
    store.identities[("u-alice", "discord")] = {
        "id": str(uuid4()),
        "user_id": "u-alice",
        "platform": "discord",
        "platform_user_id": "999888777666555444",
    }
    store.inbound_events[("discord", "msg_alice_dc_1")] = {
        "platform": "discord",
        "message_id": "msg_alice_dc_1",
        "chat_address": chat_addr,
        "raw_payload": {"platform_user_id": "999888777666555444"},
    }
    store.user_settings["u-alice"] = {
        "user_id": "u-alice",
        "version": "v1",
        "apps": {
            "discord": {
                "preferred": "discord:@me",
                "chats": {chat_addr: {"workspace_id": None, "name": "Reports"}},
                "automation_output": {},
                "agent_messages": {"enabled": True, "allowed": ["discord:@me"]},
            }
        },
        "updated_at": datetime.now(timezone.utc),
    }

    channel_test_env["current_web_user"]["user_id"] = "u-alice"
    r_internal_blocked = client.put(
        "/api/v1/dalton/channels/settings",
        json={
            "version": "v1",
            "settings": {
                "discord": {
                    "preferred": "discord:@me",
                    "chats": {},
                    "automation_output": {},
                    "agent_messages": {"enabled": True, "allowed": ["discord:@me"]},
                }
            },
        },
    )
    assert r_internal_blocked.status_code == 409
    internal_body = r_internal_blocked.json()
    assert internal_body["code"] == "channel_in_use"
    assert internal_body["reference_count"] == 1
    assert "references" not in internal_body
    raw_internal_text = r_internal_blocked.text
    assert "AI Daily Digest" not in raw_internal_text
    assert auto_id not in raw_internal_text
    assert "report_profile" not in raw_internal_text

    # 5b. Admin removing via PUT /settings gets full references list (automation name/ID/field + workspace/allowlist)
    channel_test_env["current_web_user"]["user_id"] = "u-admin"
    r_admin_blocked = client.put(
        "/api/v1/dalton/channels/settings",
        json={
            "version": "v8",
            "settings": {
                "discord": {
                    "preferred": "discord:@me",
                    "chats": {"discord:18446744073709551615": {"workspace_id": None, "name": "Max"}},
                    "automation_output": {ws_live: chat_addr},
                    "agent_messages": {"enabled": True, "allowed": ["discord:@me", chat_addr]},
                }
            },
        },
    )
    assert r_admin_blocked.status_code == 409
    admin_body = r_admin_blocked.json()
    assert admin_body["code"] == "channel_in_use"
    refs = admin_body["references"]
    assert {"kind": "automation_report_profile", "name": "AI Daily Digest", "field": "report_profile.report_targets", "automation_id": auto_id} in refs
    assert {"kind": "automation_report_profile", "name": "AI Daily Digest", "field": "report_profile.text_targets", "automation_id": auto_id} in refs
    assert {"kind": "automation_output", "name": "Semi Research WS", "field": "automation_output", "workspace_id": ws_live} in refs
    assert {"kind": "agent_messages_allowed", "name": "Discord", "field": "agent_messages.allowed"} in refs
    assert ("discord", chat_addr) in store.chat_bindings

    # 5c. Clear report_profile ref, but leave delivery_config.methods ref -> still blocked
    store.automations[auto_id]["deleted_at"] = datetime.now(timezone.utc)
    dc_auto_id = str(uuid4())
    store.automations[dc_auto_id] = {
        "automation_id": dc_auto_id,
        "user_id": "u-admin",
        "workspace_id": None,
        "name": "Macro Brief Delivery",
        "deleted_at": None,
        "delivery_config": {"methods": [chat_addr]},
    }
    r_dc_direct = client.put(
        "/api/v1/dalton/channels/settings",
        json={
            "version": "v8",
            "settings": {
                "discord": {
                    "preferred": "discord:@me",
                    "chats": {"discord:18446744073709551615": {"workspace_id": None, "name": "Max"}},
                    "automation_output": {},
                    "agent_messages": {"enabled": True, "allowed": ["discord:@me"]},
                }
            },
        },
    )
    assert r_dc_direct.status_code == 409
    assert {
        "kind": "automation_delivery_config",
        "name": "Macro Brief Delivery",
        "field": "delivery_config.methods",
        "automation_id": dc_auto_id,
    } in r_dc_direct.json()["references"]

    # Switch automation to bare "discord" method while u-admin's preferred == chat_addr -> still blocked
    store.automations[dc_auto_id]["delivery_config"] = {"methods": ["discord"]}
    r_dc_pref = client.put(
        "/api/v1/dalton/channels/settings",
        json={
            "version": "v8",
            "settings": {
                "discord": {
                    "preferred": chat_addr,
                    "chats": {"discord:18446744073709551615": {"workspace_id": None, "name": "Max"}},
                    "automation_output": {},
                    "agent_messages": {"enabled": True, "allowed": ["discord:@me"]},
                }
            },
        },
    )
    assert r_dc_pref.status_code == 409
    assert {
        "kind": "automation_delivery_config",
        "name": "Macro Brief Delivery",
        "field": "delivery_config.methods",
        "automation_id": dc_auto_id,
    } in r_dc_pref.json()["references"]

    # Home automation ignores automation_output[home_ws_id] and uses preferred -> still blocked
    from src.server.database.home_workspace import get_home_workspace_id

    home_ws_id = get_home_workspace_id("u-admin")
    store.workspaces[home_ws_id] = {
        "workspace_id": UUID(home_ws_id),
        "user_id": "u-admin",
        "name": "Home",
        "status": "unbound",
        "is_home": True,
    }
    writable_by_user["u-admin"][home_ws_id] = "Home"
    store.automations[dc_auto_id]["workspace_id"] = home_ws_id
    r_dc_home_pref = client.put(
        "/api/v1/dalton/channels/settings",
        json={
            "version": "v8",
            "settings": {
                "discord": {
                    "preferred": chat_addr,
                    "chats": {"discord:18446744073709551615": {"workspace_id": None, "name": "Max"}},
                    "automation_output": {home_ws_id: "discord:18446744073709551615"},
                    "agent_messages": {"enabled": True, "allowed": ["discord:@me"]},
                }
            },
        },
    )
    assert r_dc_home_pref.status_code == 409
    assert {
        "kind": "automation_delivery_config",
        "name": "Macro Brief Delivery",
        "field": "delivery_config.methods",
        "automation_id": dc_auto_id,
    } in r_dc_home_pref.json()["references"]

    # Clearing preferred to discord:@me in the same PUT unblocks removal
    r_rem = client.put(
        "/api/v1/dalton/channels/settings",
        json={
            "version": "v8",
            "settings": {
                "discord": {
                    "preferred": "discord:@me",
                    "chats": {"discord:18446744073709551615": {"workspace_id": None, "name": "Max"}},
                    "automation_output": {},
                    "agent_messages": {"enabled": True, "allowed": ["discord:@me"]},
                }
            },
        },
    )
    assert r_rem.status_code == 200
    assert r_rem.json()["version"] == "v9"

    # 6. Shared binding missing while channel still exists in user's apps.discord.chats:
    # - re-add without name preserves existing custom display name
    # - stale/deleted workspace_id on the old entry is cleared to None instead of restoring a broken binding
    max_addr = "discord:18446744073709551615"
    dead_ws_id = str(uuid4())
    store.user_settings["u-admin"]["apps"]["discord"]["chats"][max_addr] = {
        "workspace_id": dead_ws_id,
        "name": "Custom Max Name",
    }
    store.chat_bindings.pop(("discord", max_addr), None)
    assert max_addr in store.user_settings["u-admin"]["apps"]["discord"]["chats"]
    r_readd = client.post(
        "/api/v1/dalton/channels/discord-channels",
        json={"action": "add", "channel_id": "18446744073709551615", "version": "v9"},
    )
    assert r_readd.status_code == 200
    assert r_readd.json()["version"] == "v10"
    restored_cfg = r_readd.json()["settings"]["discord"]["chats"][max_addr]
    assert restored_cfg["workspace_id"] is None
    assert restored_cfg["name"] == "Custom Max Name"
    assert ("discord", max_addr) in store.chat_bindings
    assert store.chat_bindings[("discord", max_addr)]["workspace_id"] is None
    assert store.chat_bindings[("discord", max_addr)]["chat_name"] == "Custom Max Name"

    # Once shared binding exists again, adding the same channel returns 400
    r_dup_after_restore = client.post(
        "/api/v1/dalton/channels/discord-channels",
        json={"action": "add", "channel_id": "18446744073709551615", "version": "v10", "name": "Max Dup"},
    )
    assert r_dup_after_restore.status_code == 400

    # 7. Shared binding missing and the old entry names a live workspace the caller cannot
    # write: the re-add is refused and nothing changes, rather than dropping that binding
    # (which would lift the workspace's write check on delivery).
    locked_addr = "discord:123456789012345678"
    locked_ws = str(uuid4())
    store.workspaces[locked_ws] = {
        "workspace_id": UUID(locked_ws),
        "user_id": "u-someone-else",
        "name": "Locked Desk",
        "status": "running",
        "is_home": False,
    }
    store.user_settings["u-admin"]["apps"]["discord"]["chats"][locked_addr] = {
        "workspace_id": locked_ws,
        "name": "Locked Channel",
    }
    store.chat_bindings.pop(("discord", locked_addr), None)
    r_locked = client.post(
        "/api/v1/dalton/channels/discord-channels",
        json={"action": "add", "channel_id": "123456789012345678", "version": "v10"},
    )
    assert r_locked.status_code == 403
    assert ("discord", locked_addr) not in store.chat_bindings
    assert store.user_settings["u-admin"]["apps"]["discord"]["chats"][locked_addr]["workspace_id"] == locked_ws


@asynccontextmanager
async def _isolated_empty_test_database(
    raw_dsn: str | None,
    *,
    tag: str,
):
    """Create a fresh, empty isolated ``*_test`` PostgreSQL database, apply both Alembic
    migration chains to it, yield its DSN, and drop the database on exit.

    Never mutates or requires emptiness of the shared base ``*_test`` database.
    """
    import asyncio
    from pathlib import Path
    import re
    from urllib.parse import urlsplit, urlunsplit

    if raw_dsn is None or not raw_dsn.strip():
        pytest.skip("DALTON_CHANNEL_GATEWAY_TEST_DSN is not set")
    base_uri = raw_dsn.strip()
    parsed = urlsplit(base_uri)
    base_db = parsed.path.lstrip("/")
    if (
        any(ch.isspace() for ch in base_uri)
        or parsed.scheme not in ("postgresql", "postgres")
        or parsed.hostname not in ("127.0.0.1", "localhost", "::1")
        or parsed.query != ""
        or parsed.fragment != ""
        or not base_db
        or "/" in base_db
        or not base_db.endswith("_test")
        or len(base_db) <= len("_test")
    ):
        pytest.fail(
            "Invalid DALTON_CHANNEL_GATEWAY_TEST_DSN: expected a local postgresql:// or postgres:// URL "
            "(127.0.0.1, localhost, or ::1) targeting a *_test database with no query or fragment"
        )

    from alembic import command
    from alembic.config import Config
    from psycopg import sql as pg_sql

    clean_tag = re.sub(r"[^a-z0-9]+", "_", tag.lower()).strip("_")[:20] or "cg"
    isolated_db = f"dalton_cg_{clean_tag}_{uuid4().hex[:10]}_test"
    isolated_uri = urlunsplit(
        (parsed.scheme, parsed.netloc, f"/{isolated_db}", parsed.query, parsed.fragment)
    )

    repo_root = Path(__file__).resolve().parents[3]
    if isolated_uri.startswith("postgresql://"):
        sa_url = "postgresql+psycopg://" + isolated_uri[len("postgresql://") :]
    else:
        sa_url = "postgresql+psycopg://" + isolated_uri[len("postgres://") :]
    escaped_sa_url = sa_url.replace("%", "%%")

    core_cfg = Config(str(repo_root / "alembic.ini"))
    core_cfg.set_main_option("script_location", str(repo_root / "migrations"))
    core_cfg.set_main_option("sqlalchemy.url", escaped_sa_url)

    dalton_cfg = Config(str(repo_root / "alembic.ini"))
    dalton_cfg.set_main_option(
        "script_location", str(repo_root / "src" / "dalton" / "migrations")
    )
    dalton_cfg.set_main_option("sqlalchemy.url", escaped_sa_url)
    dalton_cfg.set_main_option("version_table", "alembic_version_dalton")

    created = False
    try:
        try:
            async with await psycopg.AsyncConnection.connect(
                base_uri, autocommit=True
            ) as admin_conn:
                await admin_conn.execute(
                    pg_sql.SQL("CREATE DATABASE {}").format(
                        pg_sql.Identifier(isolated_db)
                    )
                )
            created = True
        except BaseException as exc:
            if isinstance(exc, pytest.fail.Exception):
                raise
            pytest.fail(
                f"Configured DALTON_CHANNEL_GATEWAY_TEST_DSN database is unreachable ({type(exc).__name__})"
            )

        def _upgrade_both_trees() -> None:
            command.upgrade(core_cfg, "head")
            command.upgrade(dalton_cfg, "head")

        await asyncio.to_thread(_upgrade_both_trees)
        yield isolated_uri
    finally:
        if created:
            try:
                async with await psycopg.AsyncConnection.connect(
                    base_uri, autocommit=True
                ) as admin_conn:
                    await admin_conn.execute(
                        """
                        SELECT pg_terminate_backend(pid)
                        FROM pg_stat_activity
                        WHERE datname = %s AND pid <> pg_backend_pid()
                        """,
                        (isolated_db,),
                    )
                    await admin_conn.execute(
                        pg_sql.SQL("DROP DATABASE IF EXISTS {}").format(
                            pg_sql.Identifier(isolated_db)
                        )
                    )
            except Exception:
                pass


@pytest.mark.asyncio
async def test_bi2_isolated_empty_test_database_creates_migrates_and_drops_unique_db(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BI2: `_isolated_empty_test_database` creates its own fresh `*_test` database,
    runs both Alembic migration trees on that isolated database (never depending on shared DB state),
    and drops the isolated database in teardown.
    """
    from alembic import command as alembic_command

    executed_sql: list[str] = []
    upgraded_urls: list[str] = []

    class _FakeAdminConn:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def execute(self, stmt: Any, params: Any = None) -> None:
            executed_sql.append(str(stmt))

    connect_mock = create_autospec(
        psycopg.AsyncConnection.connect,
        return_value=_FakeAdminConn(),
    )
    monkeypatch.setattr(psycopg.AsyncConnection, "connect", connect_mock)

    def _capture_upgrade(cfg: Any, rev: str) -> None:
        upgraded_urls.append(str(cfg.get_main_option("sqlalchemy.url")))
        assert rev == "head"

    upgrade_mock = create_autospec(alembic_command.upgrade, side_effect=_capture_upgrade)
    monkeypatch.setattr(alembic_command, "upgrade", upgrade_mock)

    base_dsn = "postgresql://postgres:postgres@127.0.0.1:5432/shared_dirty_test"
    async with _isolated_empty_test_database(base_dsn, tag="discord_native") as isolated_dsn:
        assert isolated_dsn != base_dsn
        assert isolated_dsn.startswith("postgresql://postgres:postgres@127.0.0.1:5432/dalton_cg_discord_native_")
        assert isolated_dsn.endswith("_test")
        assert len(upgraded_urls) == 2
        assert all(isolated_dsn.split("/")[-1] in u for u in upgraded_urls)

    assert any("CREATE DATABASE" in s for s in executed_sql)
    assert any("DROP DATABASE IF EXISTS" in s for s in executed_sql)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_bt1_feishu_pending_topics_real_postgres_seventh_topic_matches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BT1 Real PostgreSQL test: in a group with 7 pending Feishu topics (all with
    `first_reply_message_id` and no `external_topic_id`), the 7th (oldest) topic still
    matches via `lookup_bot_topic` both without and with `initiator_platform_user_id`,
    and pagination traverses all 7 without silent truncation.
    """
    import os
    from psycopg.rows import dict_row
    from psycopg_pool import AsyncConnectionPool

    raw_dsn = os.environ.get("DALTON_CHANNEL_GATEWAY_TEST_DSN")
    monkeypatch.setattr(
        cg_db,
        "require_channel_platform_capability",
        create_autospec(cg_db.require_channel_platform_capability, return_value=None),
    )

    async with _isolated_empty_test_database(raw_dsn, tag="bt1_pending_topics") as db_uri:
        pool = AsyncConnectionPool(
            conninfo=db_uri,
            min_size=1,
            max_size=4,
            open=False,
            kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        )
        await pool.open()
        await pool.wait()
        try:
            chat_addr = f"feishu:oc_bt1_pg_{uuid4().hex[:8]}"
            async with pool.connection() as conn:
                async with conn.cursor() as cur:
                    # Insert 7 pending topics ordered oldest (idx=1) to newest (idx=7)
                    for idx in range(1, 8):
                        await cur.execute(
                            """
                            INSERT INTO dalton_channel_bot_topics (
                                platform, chat_address, canonical_scope_key,
                                external_topic_id, root_message_id, first_reply_message_id,
                                initiator_dalton_user_id, initiator_platform_user_id,
                                status, created_at, last_active_at
                            )
                            VALUES (
                                'feishu', %s, %s,
                                NULL, %s, %s,
                                %s, %s,
                                'pending',
                                NOW() - (%s || ' minutes')::interval,
                                NOW() - (%s || ' minutes')::interval
                            )
                            """,
                            (
                                chat_addr,
                                f"chat:{chat_addr}:topic:om_root_{idx}",
                                f"om_root_{idx}",
                                f"om_reply_{idx}",
                                f"u-bt1-{idx}",
                                "ou_bt1_oldest" if idx == 1 else f"ou_bt1_other_{idx}",
                                str(100 - idx),
                                str(100 - idx),
                            ),
                        )

                # 1) Without initiator or root_message_id: all 7 pending topics returned, including oldest #1 (7th in recency)
                res_all = await cg_db.lookup_bot_topic(
                    platform="feishu",
                    chat_address=chat_addr,
                    match_mode="inbound_followup",
                    external_topic_id="omt_bt1_pg_7",
                    conn=conn,
                )
                assert res_all["found"] is False
                all_scopes = [c["canonical_scope_key"] for c in res_all.get("pending_candidates", [])]
                assert len(all_scopes) == 7
                assert all_scopes[-1] == f"chat:{chat_addr}:topic:om_root_1"

                # 2) With initiator_platform_user_id of oldest #1: prioritized first ahead of 6 newer topics
                res_init = await cg_db.lookup_bot_topic(
                    platform="feishu",
                    chat_address=chat_addr,
                    match_mode="inbound_followup",
                    external_topic_id="omt_bt1_pg_7",
                    initiator_platform_user_id="ou_bt1_oldest",
                    conn=conn,
                )
                init_scopes = [c["canonical_scope_key"] for c in res_init.get("pending_candidates", [])]
                assert len(init_scopes) == 7
                assert init_scopes[0] == f"chat:{chat_addr}:topic:om_root_1"

                # 3) Pagination traverses all 7 without dropping the 7th
                paged_scopes: list[str] = []
                offset = 0
                while True:
                    page = await cg_db.lookup_bot_topic(
                        platform="feishu",
                        chat_address=chat_addr,
                        match_mode="inbound_followup",
                        external_topic_id="omt_bt1_pg_7",
                        pending_limit=3,
                        pending_offset=offset,
                        conn=conn,
                    )
                    batch = page.get("pending_candidates", [])
                    paged_scopes.extend(c["canonical_scope_key"] for c in batch)
                    if not page.get("pending_candidates_has_more"):
                        break
                    offset += len(batch)
                assert paged_scopes == all_scopes
        finally:
            await pool.close()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_discord_native_interactions_real_postgres_concurrency_and_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real PostgreSQL test exercising actual Alembic migrations, two concurrent connections,
    row locking (`ON CONFLICT (platform, message_id)` / `SELECT ... FOR UPDATE`), and real SQL for:
    1) Concurrent same-interaction `/new` across two connections advancing `generation` only once;
    2) Uncertain/failed ACK (`native_ack_status in ('unknown', 'failed')`) producing zero session/activity changes and blocking later replay;
    3) Duplicate replay producing zero `last_conversation_activity_at` changes;
    4) 6-hour inactivity boundary (`> 6h` resets `/new` to Chief of Staff; `< 6h` keeps active workspace);
    5) Autocomplete (`is_internal_query=True`, omitted `message_id`) performing zero DB writes;
    6) Unlinked user, external group member denial, workspace write revocation, and `workspace_ambiguous` candidate revocation (revoke 1 vs revoke all);
    7) `/stop` durable `pending_cancel` -> `done` transition and startup recovery;
    8) Private reply failure/expiry/restart abandonment preserving command result without public fallback;
    9) Complete absence of interaction/bot tokens in PostgreSQL columns.
    """
    import asyncio
    import importlib
    import os
    import pkgutil
    import sys

    __tracebackhide__ = True
    raw_dsn = os.environ.get("DALTON_CHANNEL_GATEWAY_TEST_DSN")

    from psycopg.rows import dict_row
    from psycopg_pool import AsyncConnectionPool

    async with _isolated_empty_test_database(raw_dsn, tag="discord_native") as db_uri:
        pool = AsyncConnectionPool(
            conninfo=db_uri,
            min_size=2,
            max_size=5,
            open=False,
            kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
        )
        await pool.open()
        await pool.wait()

        prefix = uuid4().hex[:8]
        alice_uid = f"u-pg-alice-{prefix}"
        bob_uid = f"u-pg-bob-{prefix}"
        ext_uid = f"u-pg-ext-{prefix}"
        alice_email = f"{alice_uid}@dalton.test"
        bob_email = f"{bob_uid}@dalton.test"
        ext_email = f"{ext_uid}@external.test"
        alice_puid = f"dc_pg_alice_{prefix}"
        bob_puid = f"dc_pg_bob_{prefix}"
        ext_puid = f"dc_pg_ext_{prefix}"

        ws_cn = str(uuid4())
        ws_macro = str(uuid4())
        ws_amb_1 = str(uuid4())
        ws_amb_2 = str(uuid4())
        home_wid = str(get_home_workspace_id(alice_uid))
        active_tid = str(uuid4())
        active_rid = str(uuid4())
        macro_thread_id = str(uuid4())
        home_thread_id = str(uuid4())
        guild_chat_id = f"932170193180958741/14812560{prefix}"
        guild_addr = f"discord:{guild_chat_id}"
        guild_scope = f"chat:{guild_chat_id}"
        revoke_chat_id = f"932170193180958741/14812569{prefix}"
        revoke_addr = f"discord:{revoke_chat_id}"
        revoke_scope = f"chat:{revoke_chat_id}"

        try:
            await _run_discord_native_real_postgres_assertions(
                pool=pool,
                monkeypatch=monkeypatch,
                prefix=prefix,
                alice_uid=alice_uid,
                bob_uid=bob_uid,
                ext_uid=ext_uid,
                alice_email=alice_email,
                bob_email=bob_email,
                ext_email=ext_email,
                alice_puid=alice_puid,
                bob_puid=bob_puid,
                ext_puid=ext_puid,
                ws_cn=ws_cn,
                ws_macro=ws_macro,
                ws_amb_1=ws_amb_1,
                ws_amb_2=ws_amb_2,
                home_wid=home_wid,
                active_tid=active_tid,
                active_rid=active_rid,
                macro_thread_id=macro_thread_id,
                home_thread_id=home_thread_id,
                guild_chat_id=guild_chat_id,
                guild_addr=guild_addr,
                guild_scope=guild_scope,
                revoke_chat_id=revoke_chat_id,
                revoke_addr=revoke_addr,
                revoke_scope=revoke_scope,
                asyncio=asyncio,
                importlib=importlib,
                pkgutil=pkgutil,
                sys=sys,
            )
        finally:
            await pool.close()


async def _run_discord_native_real_postgres_assertions(
    *,
    pool: Any,
    monkeypatch: pytest.MonkeyPatch,
    prefix: str,
    alice_uid: str,
    bob_uid: str,
    ext_uid: str,
    alice_email: str,
    bob_email: str,
    ext_email: str,
    alice_puid: str,
    bob_puid: str,
    ext_puid: str,
    ws_cn: str,
    ws_macro: str,
    ws_amb_1: str,
    ws_amb_2: str,
    home_wid: str,
    active_tid: str,
    active_rid: str,
    macro_thread_id: str,
    home_thread_id: str,
    guild_chat_id: str,
    guild_addr: str,
    guild_scope: str,
    revoke_chat_id: str,
    revoke_addr: str,
    revoke_scope: str,
    asyncio: Any,
    importlib: Any,
    pkgutil: Any,
    sys: Any,
) -> None:
    try:
        @asynccontextmanager
        async def _real_get_db_connection(existing_conn: Any = None):
            if existing_conn is not None:
                yield existing_conn
            else:
                async with pool.connection() as c:
                    yield c

        import src.server.database as _database_pkg

        for _info in pkgutil.walk_packages(
            _database_pkg.__path__, prefix="src.server.database."
        ):
            importlib.import_module(_info.name)

        monkeypatch.setattr(db_pool, "get_db_connection", _real_get_db_connection)
        monkeypatch.setattr(cg_db, "get_db_connection", _real_get_db_connection)
        monkeypatch.setattr(
            dalton_sharing, "get_db_connection", _real_get_db_connection
        )
        for mod_name, mod_obj in list(sys.modules.items()):
            if mod_obj is not None and mod_name.startswith(
                ("src.", "ptc_agent.", "dalton.")
            ):
                if hasattr(mod_obj, "get_db_connection"):
                    monkeypatch.setattr(
                        mod_obj, "get_db_connection", _real_get_db_connection
                    )

        from src.config import settings as app_settings
        from src.dalton import invites as dalton_invites

        monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
        monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")
        monkeypatch.setenv("DALTON_COLLEAGUE_DISPATCH_ENABLED", "true")
        monkeypatch.setenv("DALTON_ALLOWED_EMAILS", f"{alice_email},{bob_email}")
        monkeypatch.setenv("DALTON_PM_USER_IDS", "")
        dalton_invites.invalidate_team_members_cache()

        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                for uid, email in [
                    (alice_uid, alice_email),
                    (bob_uid, bob_email),
                    (ext_uid, ext_email),
                ]:
                    await cur.execute(
                        """
                        INSERT INTO users (user_id, email, name)
                        VALUES (%s, %s, %s)
                        ON CONFLICT (user_id) DO NOTHING
                        """,
                        (uid, email, uid),
                    )
                for uid, email in [(alice_uid, alice_email), (bob_uid, bob_email)]:
                    await cur.execute(
                        """
                        INSERT INTO dalton_members (email, username, source)
                        VALUES (%s, %s, 'env')
                        ON CONFLICT (email) DO NOTHING
                        """,
                        (email, uid.replace("-", "_")),
                    )
                    await cur.execute(
                        """
                        INSERT INTO dalton_user_sharing (user_id, cos_rw_enabled, updated_at)
                        VALUES (%s, TRUE, NOW())
                        ON CONFLICT (user_id) DO UPDATE SET cos_rw_enabled = TRUE, updated_at = NOW()
                        """,
                        (uid,),
                    )
                for wid, owner, wname in [
                    (ws_cn, alice_uid, "A股量化研究"),
                    (ws_macro, bob_uid, "全球宏观对冲"),
                    (ws_amb_1, bob_uid, "量化研究"),
                    (ws_amb_2, bob_uid, "量化研究"),
                ]:
                    await cur.execute(
                        """
                        INSERT INTO workspaces (workspace_id, user_id, name, status)
                        VALUES (%s, %s, %s, 'running')
                        """,
                        (wid, owner, wname),
                    )
                for shared_wid in [ws_macro, ws_amb_1, ws_amb_2]:
                    await cur.execute(
                        """
                        INSERT INTO dalton_workspace_sharing (
                            workspace_id, cos_access, web_access, updated_by, updated_at
                        )
                        VALUES (%s, 'rw', 'rw', %s, NOW())
                        """,
                        (shared_wid, bob_uid),
                    )
                for uid, puid in [
                    (alice_uid, alice_puid),
                    (bob_uid, bob_puid),
                    (ext_uid, ext_puid),
                ]:
                    await cur.execute(
                        """
                        INSERT INTO dalton_channel_identities (user_id, platform, platform_user_id, platform_username)
                        VALUES (%s, 'discord', %s, %s)
                        """,
                        (uid, puid, puid),
                    )

        # 1. Autocomplete (`is_internal_query=True`, omitted `message_id`) performs zero DB writes
        auto_pg = await cg_db.execute_session_command(
            cmd="workspace_list",
            platform="discord",
            platform_user_id=alice_puid,
            chat_type="group",
            chat_address=guild_addr,
            chat_id=guild_chat_id,
            scope_key=guild_scope,
            is_internal_query=True,
            native_interaction=True,
        )
        assert auto_pg["ok"] is True
        assert auto_pg["command_reply_pending"] is False
        assert {w["workspace_id"] for w in auto_pg["workspaces"]} == {
            ws_cn,
            ws_macro,
            ws_amb_1,
            ws_amb_2,
        }
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT COUNT(*) AS cnt FROM dalton_channel_session_generations WHERE dalton_user_id = %s",
                    (alice_uid,),
                )
                assert (await cur.fetchone())["cnt"] == 0
                await cur.execute(
                    "SELECT COUNT(*) AS cnt FROM dalton_channel_inbound_events WHERE dalton_user_id = %s",
                    (alice_uid,),
                )
                assert (await cur.fetchone())["cnt"] == 0

        # 2. Uncertain (`unknown`) and `failed` initial callbacks produce zero session/activity writes and block replay
        for idx, bad_ack in enumerate(["unknown", "failed"], start=1):
            bad_mid = f"inter_pg_bad_ack_{prefix}_{idx}"
            bad_rkey = str(uuid5(DALTON_CHANNEL_NAMESPACE, f"discord:{bad_mid}"))
            bad_res = await cg_db.execute_session_command(
                cmd="new",
                platform="discord",
                platform_user_id=alice_puid,
                chat_type="group",
                chat_address=guild_addr,
                chat_id=guild_chat_id,
                scope_key=guild_scope,
                message_id=bad_mid,
                request_key=bad_rkey,
                native_interaction=True,
                native_ack_status=bad_ack,
                raw_payload={
                    "native_interaction": True,
                    "token": f"PG_SECRET_TOK_{idx}",
                    "discord_interaction": {
                        "id": bad_mid,
                        "token": f"PG_SECRET_TOK_NESTED_{idx}",
                    },
                },
            )
            assert bad_res["ok"] is False
            assert bad_res["not_executed"] is True
            assert bad_res["command_reply_pending"] is False

            # Replay even with `acknowledged` is still blocked (`not_executed=True`)
            replay_bad = await cg_db.execute_session_command(
                cmd="new",
                platform="discord",
                platform_user_id=alice_puid,
                chat_type="group",
                chat_address=guild_addr,
                chat_id=guild_chat_id,
                scope_key=guild_scope,
                message_id=bad_mid,
                request_key=bad_rkey,
                native_interaction=True,
                native_ack_status="acknowledged",
            )
            assert replay_bad["duplicate"] is True
            assert replay_bad["not_executed"] is True

        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT COUNT(*) AS cnt FROM dalton_channel_session_generations WHERE dalton_user_id = %s",
                    (alice_uid,),
                )
                assert (await cur.fetchone())["cnt"] == 0

        # 3. Concurrent same-interaction `/new` across two real PostgreSQL connections advances generation only once!
        conc_mid = f"inter_pg_conc_new_{prefix}"
        conc_rkey = str(uuid5(DALTON_CHANNEL_NAMESPACE, f"discord:{conc_mid}"))
        res_a, res_b = await asyncio.gather(
            cg_db.execute_session_command(
                cmd="new",
                platform="discord",
                platform_user_id=alice_puid,
                chat_type="group",
                chat_address=guild_addr,
                chat_id=guild_chat_id,
                scope_key=guild_scope,
                message_id=conc_mid,
                request_key=conc_rkey,
                native_interaction=True,
                native_ack_status="acknowledged",
                raw_payload={
                    "native_interaction": True,
                    "token": "CONC_SECRET_TOKEN_777",
                },
            ),
            cg_db.execute_session_command(
                cmd="new",
                platform="discord",
                platform_user_id=alice_puid,
                chat_type="group",
                chat_address=guild_addr,
                chat_id=guild_chat_id,
                scope_key=guild_scope,
                message_id=conc_mid,
                request_key=conc_rkey,
                native_interaction=True,
                native_ack_status="acknowledged",
                raw_payload={
                    "native_interaction": True,
                    "token": "CONC_SECRET_TOKEN_777",
                },
            ),
        )
        assert res_a["ok"] is True and res_b["ok"] is True
        assert res_a["generation"] == 2 and res_b["generation"] == 2
        assert sorted(
            [bool(res_a.get("duplicate")), bool(res_b.get("duplicate"))]
        ) == [False, True]

        # 4. Switch Alice to `ws_cn` and verify duplicate replay does NOT update `last_conversation_activity_at`
        sw_mid = f"inter_pg_alice_sw_cn_{prefix}"
        sw_rkey = str(uuid5(DALTON_CHANNEL_NAMESPACE, f"discord:{sw_mid}"))
        sw_res = await cg_db.execute_session_command(
            cmd="workspace_switch",
            platform="discord",
            platform_user_id=alice_puid,
            chat_type="group",
            chat_address=guild_addr,
            chat_id=guild_chat_id,
            scope_key=guild_scope,
            message_id=sw_mid,
            request_key=sw_rkey,
            target_kind="workspace_id",
            workspace_id=ws_cn,
            workspace_query=ws_cn,
            native_interaction=True,
            native_ack_status="acknowledged",
        )
        assert sw_res["ok"] is True
        assert sw_res["generation"] == 3

        backdated_ts = datetime.now(timezone.utc) - timedelta(hours=2)
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    UPDATE dalton_channel_session_generations
                    SET last_conversation_activity_at = %s
                    WHERE platform = 'discord' AND scope_key = %s AND dalton_user_id = %s
                    """,
                    (backdated_ts, guild_scope, alice_uid),
                )

        # Duplicate replay of `sw_mid` must NOT change `last_conversation_activity_at` or `generation`
        sw_dup = await cg_db.execute_session_command(
            cmd="workspace_switch",
            platform="discord",
            platform_user_id=alice_puid,
            chat_type="group",
            chat_address=guild_addr,
            chat_id=guild_chat_id,
            scope_key=guild_scope,
            message_id=sw_mid,
            request_key=sw_rkey,
            target_kind="workspace_id",
            workspace_id=ws_cn,
            workspace_query=ws_cn,
            native_interaction=True,
            native_ack_status="acknowledged",
        )
        assert sw_dup["duplicate"] is True
        assert sw_dup["generation"] == 3
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    SELECT generation, last_conversation_activity_at
                    FROM dalton_channel_session_generations
                    WHERE platform = 'discord' AND scope_key = %s AND dalton_user_id = %s
                    """,
                    (guild_scope, alice_uid),
                )
                srow = await cur.fetchone()
                assert srow["generation"] == 3
                assert srow["last_conversation_activity_at"] == backdated_ts

        # 5. 6-hour boundary in PostgreSQL: < 6h keeps active workspace; > 6h resets `/new` to Chief of Staff (`override_workspace_id=NULL`)
        under_6h_mid = f"inter_pg_new_under_6h_{prefix}"
        under_6h_res = await cg_db.execute_session_command(
            cmd="new",
            platform="discord",
            platform_user_id=alice_puid,
            chat_type="group",
            chat_address=guild_addr,
            chat_id=guild_chat_id,
            scope_key=guild_scope,
            message_id=under_6h_mid,
            request_key=str(
                uuid5(DALTON_CHANNEL_NAMESPACE, f"discord:{under_6h_mid}")
            ),
            native_interaction=True,
            native_ack_status="acknowledged",
        )
        assert under_6h_res["ok"] is True
        assert under_6h_res["is_home"] is False
        assert under_6h_res["override_workspace_id"] == ws_cn
        assert under_6h_res["generation"] == 4

        expired_6h_ts = datetime.now(timezone.utc) - timedelta(hours=6, minutes=5)
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    UPDATE dalton_channel_session_generations
                    SET last_conversation_activity_at = %s
                    WHERE platform = 'discord' AND scope_key = %s AND dalton_user_id = %s
                    """,
                    (expired_6h_ts, guild_scope, alice_uid),
                )
        new_6h_mid = f"inter_pg_new_after_6h_{prefix}"
        new_6h_res = await cg_db.execute_session_command(
            cmd="new",
            platform="discord",
            platform_user_id=alice_puid,
            chat_type="group",
            chat_address=guild_addr,
            chat_id=guild_chat_id,
            scope_key=guild_scope,
            message_id=new_6h_mid,
            request_key=str(uuid5(DALTON_CHANNEL_NAMESPACE, f"discord:{new_6h_mid}")),
            native_interaction=True,
            native_ack_status="acknowledged",
        )
        assert new_6h_res["ok"] is True
        assert new_6h_res["is_home"] is True
        assert new_6h_res["override_workspace_id"] is None
        assert new_6h_res["generation"] == 5

        # 6. Unlinked user, external group member denial, and `workspace_ambiguous` candidate revocation in PostgreSQL
        unlinked_pg_mid = f"inter_pg_unlinked_{prefix}"
        unlinked_pg_res = await cg_db.execute_session_command(
            cmd="workspace_list",
            platform="discord",
            platform_user_id=f"dc_pg_unlinked_{prefix}",
            chat_type="group",
            chat_address=guild_addr,
            chat_id=guild_chat_id,
            scope_key=guild_scope,
            message_id=unlinked_pg_mid,
            request_key=str(
                uuid5(DALTON_CHANNEL_NAMESPACE, f"discord:{unlinked_pg_mid}")
            ),
            native_interaction=True,
            native_ack_status="acknowledged",
        )
        assert unlinked_pg_res["allowed"] is False
        assert unlinked_pg_res["deny_reason"] == "not_linked"
        assert unlinked_pg_res["command_reply_pending"] is True

        ext_grp_mid = f"inter_pg_ext_grp_{prefix}"
        ext_grp_res = await cg_db.execute_session_command(
            cmd="workspace_list",
            platform="discord",
            platform_user_id=ext_puid,
            chat_type="group",
            chat_address=guild_addr,
            chat_id=guild_chat_id,
            scope_key=guild_scope,
            message_id=ext_grp_mid,
            request_key=str(uuid5(DALTON_CHANNEL_NAMESPACE, f"discord:{ext_grp_mid}")),
            native_interaction=True,
            native_ack_status="acknowledged",
        )
        assert ext_grp_res["allowed"] is False
        assert ext_grp_res["deny_reason"] == "external_member_group_forbidden"
        assert ext_grp_res["command_reply_pending"] is True

        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    SELECT last_conversation_activity_at
                    FROM dalton_channel_session_generations
                    WHERE platform = 'discord' AND scope_key = %s AND dalton_user_id = %s
                    """,
                    (guild_scope, alice_uid),
                )
                act_before_amb = (await cur.fetchone())[
                    "last_conversation_activity_at"
                ]
                await cur.execute(
                    """
                    UPDATE dalton_workspace_sharing
                    SET web_access = 'hidden', cos_access = 'hidden'
                    WHERE workspace_id = %s
                    """,
                    (ws_macro,),
                )

        revoked_sw_mid = f"inter_pg_revoked_sw_{prefix}"
        revoked_sw_res = await cg_db.execute_session_command(
            cmd="workspace_switch",
            platform="discord",
            platform_user_id=alice_puid,
            chat_type="group",
            chat_address=guild_addr,
            chat_id=guild_chat_id,
            scope_key=guild_scope,
            message_id=revoked_sw_mid,
            request_key=str(
                uuid5(DALTON_CHANNEL_NAMESPACE, f"discord:{revoked_sw_mid}")
            ),
            target_kind="workspace_id",
            workspace_id=ws_macro,
            workspace_query=ws_macro,
            native_interaction=True,
            native_ack_status="acknowledged",
        )
        assert revoked_sw_res["ok"] is False
        assert revoked_sw_res["deny_reason"] == "workspace_write_denied"
        assert revoked_sw_res["command_reply_pending"] is True

        amb_pg_mid = f"inter_pg_amb_{prefix}"
        amb_pg_rkey = str(uuid5(DALTON_CHANNEL_NAMESPACE, f"discord:{amb_pg_mid}"))
        amb_pg_res = await cg_db.execute_session_command(
            cmd="workspace_switch",
            platform="discord",
            platform_user_id=alice_puid,
            chat_type="group",
            chat_address=guild_addr,
            chat_id=guild_chat_id,
            scope_key=guild_scope,
            message_id=amb_pg_mid,
            request_key=amb_pg_rkey,
            target_kind="exact_name",
            workspace_query="量化研究",
            native_interaction=True,
            native_ack_status="acknowledged",
        )
        assert amb_pg_res["ok"] is False
        assert amb_pg_res["deny_reason"] == "workspace_ambiguous"
        assert {c["workspace_id"] for c in amb_pg_res["candidates"]} == {
            ws_amb_1,
            ws_amb_2,
        }

        # Revoke 1 candidate (`ws_amb_2`) and rename `ws_amb_1` -> replay keeps only `ws_amb_1` with live name without auto-switching, persisted via Jsonb
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    UPDATE dalton_workspace_sharing
                    SET web_access = 'hidden', cos_access = 'hidden'
                    WHERE workspace_id = %s
                    """,
                    (ws_amb_2,),
                )
                await cur.execute(
                    "UPDATE workspaces SET name = '量化研究-主仓' WHERE workspace_id = %s",
                    (ws_amb_1,),
                )

        amb_pg_replay_1 = await cg_db.execute_session_command(
            cmd="workspace_switch",
            platform="discord",
            platform_user_id=alice_puid,
            chat_type="group",
            chat_address=guild_addr,
            chat_id=guild_chat_id,
            scope_key=guild_scope,
            message_id=amb_pg_mid,
            request_key=amb_pg_rkey,
            target_kind="exact_name",
            workspace_query="量化研究",
            native_interaction=True,
            native_ack_status="acknowledged",
        )
        assert amb_pg_replay_1["duplicate"] is True
        assert amb_pg_replay_1["ok"] is False
        assert amb_pg_replay_1["deny_reason"] == "workspace_ambiguous"
        assert amb_pg_replay_1["candidates"] == [
            {"workspace_id": ws_amb_1, "name": "量化研究-主仓"}
        ]
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    SELECT command_result
                    FROM dalton_channel_inbound_events
                    WHERE platform = 'discord' AND message_id = %s
                    """,
                    (amb_pg_mid,),
                )
                persisted_1 = (await cur.fetchone())["command_result"]
                assert persisted_1["deny_reason"] == "workspace_ambiguous"
                assert persisted_1["candidates"] == [
                    {"workspace_id": ws_amb_1, "name": "量化研究-主仓"}
                ]

        # Revoke both candidates (`ws_amb_1` and `ws_amb_2`) -> replay returns `candidates=[]` and `workspace_write_denied`, persisted via Jsonb
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    UPDATE dalton_workspace_sharing
                    SET web_access = 'hidden', cos_access = 'hidden'
                    WHERE workspace_id = %s
                    """,
                    (ws_amb_1,),
                )

        amb_pg_replay_0 = await cg_db.execute_session_command(
            cmd="workspace_switch",
            platform="discord",
            platform_user_id=alice_puid,
            chat_type="group",
            chat_address=guild_addr,
            chat_id=guild_chat_id,
            scope_key=guild_scope,
            message_id=amb_pg_mid,
            request_key=amb_pg_rkey,
            target_kind="exact_name",
            workspace_query="量化研究",
            native_interaction=True,
            native_ack_status="acknowledged",
        )
        assert amb_pg_replay_0["duplicate"] is True
        assert amb_pg_replay_0["ok"] is False
        assert amb_pg_replay_0["deny_reason"] == "workspace_write_denied"
        assert amb_pg_replay_0["candidates"] == []
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    SELECT command_result
                    FROM dalton_channel_inbound_events
                    WHERE platform = 'discord' AND message_id = %s
                    """,
                    (amb_pg_mid,),
                )
                persisted_0 = (await cur.fetchone())["command_result"]
                assert persisted_0["deny_reason"] == "workspace_write_denied"
                assert persisted_0["candidates"] == []
                await cur.execute(
                    """
                    SELECT last_conversation_activity_at
                    FROM dalton_channel_session_generations
                    WHERE platform = 'discord' AND scope_key = %s AND dalton_user_id = %s
                    """,
                    (guild_scope, alice_uid),
                )
                assert (await cur.fetchone())[
                    "last_conversation_activity_at"
                ] == act_before_amb

        # 7. `/stop` durable `pending_cancel` -> `done` and startup recovery in PostgreSQL
        ext_tid = new_6h_res["external_thread_id"]
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    INSERT INTO workspaces (workspace_id, user_id, name, status)
                    VALUES (%s, %s, 'Chief of Staff', 'running')
                    ON CONFLICT (workspace_id) DO NOTHING
                    """,
                    (home_wid, alice_uid),
                )
                await cur.execute(
                    """
                    INSERT INTO conversation_threads (
                        conversation_thread_id, workspace_id, user_id, msg_type,
                        current_status, thread_index, external_id, platform
                    )
                    VALUES (%s, %s, %s, 'ptc', 'in_progress', 1, %s, 'discord')
                    """,
                    (active_tid, home_wid, alice_uid, ext_tid),
                )
                await cur.execute(
                    """
                    INSERT INTO conversation_responses (
                        conversation_response_id, conversation_thread_id,
                        turn_index, status, created_at
                    )
                    VALUES (%s, %s, 0, 'in_progress', NOW())
                    """,
                    (active_rid, active_tid),
                )
                await cur.execute(
                    """
                    INSERT INTO dalton_channel_background_runs (
                        run_id, thread_id, dalton_user_id, platform,
                        target_address, turn_index, status, fallback_pending
                    )
                    VALUES (%s, %s, %s, 'discord', %s, 0, 'streaming', TRUE)
                    """,
                    (active_rid, active_tid, alice_uid, guild_addr),
                )

        stop_mid = f"inter_pg_stop_{prefix}"
        stop_res = await cg_db.execute_session_command(
            cmd="stop",
            platform="discord",
            platform_user_id=alice_puid,
            chat_type="group",
            chat_address=guild_addr,
            chat_id=guild_chat_id,
            scope_key=guild_scope,
            message_id=stop_mid,
            request_key=str(uuid5(DALTON_CHANNEL_NAMESPACE, f"discord:{stop_mid}")),
            native_interaction=True,
            native_ack_status="acknowledged",
        )
        assert stop_res["ok"] is True
        assert stop_res["thread_id"] == active_tid
        assert stop_res["run_id"] == active_rid
        assert stop_res["command_effect_status"] == "pending_cancel"
        assert stop_res["command_reply_pending"] is True

        rec_before = await cg_db.recover_channel_state(mode="startup")
        assert stop_mid in {r["message_id"] for r in rec_before["inbound_events"]}

        await cg_db.update_inbound_progress(
            platform="discord",
            message_id=stop_mid,
            status="completed",
            command_effect_status="done",
            command_reply_pending=False,
            raw_payload_patch={
                "native_interaction": True,
                "native_reply_status": "abandoned_on_restart",
                "token": "LEAKED_PATCH_TOK_PG",
            },
        )
        rec_after = await cg_db.recover_channel_state(mode="startup")
        assert stop_mid not in {r["message_id"] for r in rec_after["inbound_events"]}

        # 7b. Deterministic 8-step colleague workspace revocation -> no-arg `/workspace` Home transition in isolated scope
        from psycopg.types.json import Jsonb as PgJsonb
        from src.server.database.conversation import lookup_thread_by_external_id

        # Restore `ws_macro` sharing to writable (`rw`) for step 1, and establish Bob's session in `revoke_scope` for operator isolation checks
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    UPDATE dalton_workspace_sharing
                    SET web_access = 'rw', cos_access = 'rw', updated_at = NOW()
                    WHERE workspace_id = %s
                    """,
                    (ws_macro,),
                )

        bob_iso_mid = f"inter_pg_bob_iso_{prefix}"
        bob_iso_res = await cg_db.execute_session_command(
            cmd="workspace_switch",
            platform="discord",
            platform_user_id=bob_puid,
            chat_type="group",
            chat_address=revoke_addr,
            chat_id=revoke_chat_id,
            scope_key=revoke_scope,
            message_id=bob_iso_mid,
            request_key=str(uuid5(DALTON_CHANNEL_NAMESPACE, f"discord:{bob_iso_mid}")),
            target_kind="workspace_id",
            workspace_id=ws_macro,
            workspace_query=ws_macro,
            native_interaction=True,
            native_ack_status="acknowledged",
        )
        assert bob_iso_res["ok"] is True

        # Step 1: Alice selects Bob's writable workspace `ws_macro` via real `execute_session_command`; save generation G and old external ID
        step1_mid = f"inter_pg_step1_sw_macro_{prefix}"
        step1_res = await cg_db.execute_session_command(
            cmd="workspace_switch",
            platform="discord",
            platform_user_id=alice_puid,
            chat_type="group",
            chat_address=revoke_addr,
            chat_id=revoke_chat_id,
            scope_key=revoke_scope,
            message_id=step1_mid,
            request_key=str(uuid5(DALTON_CHANNEL_NAMESPACE, f"discord:{step1_mid}")),
            target_kind="workspace_id",
            workspace_id=ws_macro,
            workspace_query=ws_macro,
            native_interaction=True,
            native_ack_status="acknowledged",
        )
        assert step1_res["ok"] is True
        assert step1_res["is_home"] is False
        assert step1_res["workspace_id"] == ws_macro
        gen_g = int(step1_res["generation"])
        old_macro_ext_id = str(step1_res["external_thread_id"])

        # Step 2: Create Alice-owned real `conversation_threads` row in `ws_macro` with `old_macro_ext_id`, ensure Home workspace row exists, and write synthetic `pending_interrupt` for generation G with DB-fixed recent activity (< 6h)
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    INSERT INTO workspaces (workspace_id, user_id, name, status)
                    VALUES (%s, %s, 'Chief of Staff', 'running')
                    ON CONFLICT (workspace_id) DO NOTHING
                    """,
                    (home_wid, alice_uid),
                )
                await cur.execute(
                    """
                    INSERT INTO conversation_threads (
                        conversation_thread_id, workspace_id, user_id, msg_type,
                        current_status, thread_index, external_id, platform
                    )
                    VALUES (%s, %s, %s, 'ptc', 'completed', 1, %s, 'discord')
                    """,
                    (macro_thread_id, ws_macro, alice_uid, old_macro_ext_id),
                )
                await cur.execute(
                    """
                    UPDATE dalton_channel_session_generations
                    SET pending_interrupt = %s,
                        last_conversation_activity_at = clock_timestamp() - INTERVAL '30 minutes'
                    WHERE platform = 'discord' AND scope_key = %s AND dalton_user_id = %s
                    """,
                    (
                        PgJsonb(
                            {
                                "generation": gen_g,
                                "thread_id": macro_thread_id,
                                "run_id": f"run_macro_hitl_{prefix}",
                                "action_requests": [{"name": "bash"}],
                            }
                        ),
                        revoke_scope,
                        alice_uid,
                    ),
                )
                await cur.execute(
                    """
                    SELECT generation, override_workspace_id, pending_interrupt,
                           last_conversation_activity_at, updated_at
                    FROM dalton_channel_session_generations
                    WHERE platform = 'discord' AND scope_key = %s AND dalton_user_id = %s
                    """,
                    (revoke_scope, alice_uid),
                )
                session_before_step4 = dict(await cur.fetchone())
                await cur.execute(
                    """
                    SELECT generation, override_workspace_id, pending_interrupt
                    FROM dalton_channel_session_generations
                    WHERE platform = 'discord' AND scope_key = %s AND dalton_user_id = %s
                    """,
                    (guild_scope, alice_uid),
                )
                alice_other_scope_before = dict(await cur.fetchone())
                await cur.execute(
                    """
                    SELECT generation, override_workspace_id, pending_interrupt
                    FROM dalton_channel_session_generations
                    WHERE platform = 'discord' AND scope_key = %s AND dalton_user_id = %s
                    """,
                    (revoke_scope, bob_uid),
                )
                bob_same_scope_before = dict(await cur.fetchone())

        # Step 3: Revoke write access on `ws_macro` (`web_access = 'hidden'`, `cos_access = 'hidden'`)
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    UPDATE dalton_workspace_sharing
                    SET web_access = 'hidden', cos_access = 'hidden', updated_at = NOW()
                    WHERE workspace_id = %s
                    """,
                    (ws_macro,),
                )

        # Step 4: Run read-only `workspace_list` (`is_internal_query=True`, omitted `message_id`) and verify session row is untouched
        step4_auto = await cg_db.execute_session_command(
            cmd="workspace_list",
            platform="discord",
            platform_user_id=alice_puid,
            chat_type="group",
            chat_address=revoke_addr,
            chat_id=revoke_chat_id,
            scope_key=revoke_scope,
            is_internal_query=True,
            native_interaction=True,
        )
        assert step4_auto["ok"] is True
        assert step4_auto["is_home"] is True
        assert step4_auto["current_workspace_id"] == home_wid
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    SELECT generation, override_workspace_id, pending_interrupt,
                           last_conversation_activity_at, updated_at
                    FROM dalton_channel_session_generations
                    WHERE platform = 'discord' AND scope_key = %s AND dalton_user_id = %s
                    """,
                    (revoke_scope, alice_uid),
                )
                session_after_step4 = dict(await cur.fetchone())
                assert session_after_step4["generation"] == gen_g
                assert str(session_after_step4["override_workspace_id"]) == ws_macro
                assert session_after_step4["pending_interrupt"] == session_before_step4["pending_interrupt"]
                assert session_after_step4["last_conversation_activity_at"] == session_before_step4["last_conversation_activity_at"]
                assert session_after_step4["updated_at"] == session_before_step4["updated_at"]

        # Step 5: Execute acknowledged native no-arg `/workspace` (`cmd='workspace_list'`); assert Home return, DB override=NULL, pending_interrupt=NULL, generation=G+1, and new external ID != old external ID
        step5_mid = f"inter_pg_step5_ws_list_{prefix}"
        step5_rkey = str(uuid5(DALTON_CHANNEL_NAMESPACE, f"discord:{step5_mid}"))
        step5_res = await cg_db.execute_session_command(
            cmd="workspace_list",
            platform="discord",
            platform_user_id=alice_puid,
            chat_type="group",
            chat_address=revoke_addr,
            chat_id=revoke_chat_id,
            scope_key=revoke_scope,
            message_id=step5_mid,
            request_key=step5_rkey,
            native_interaction=True,
            native_ack_status="acknowledged",
        )
        assert step5_res["ok"] is True
        assert step5_res["is_home"] is True
        assert step5_res["current_workspace_id"] == home_wid
        assert step5_res["current_workspace_name"] == "Chief of Staff"
        assert step5_res["generation"] == gen_g + 1
        new_home_ext_id = str(step5_res["external_thread_id"])
        assert new_home_ext_id != old_macro_ext_id

        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    SELECT generation, override_workspace_id, pending_interrupt
                    FROM dalton_channel_session_generations
                    WHERE platform = 'discord' AND scope_key = %s AND dalton_user_id = %s
                    """,
                    (revoke_scope, alice_uid),
                )
                session_after_step5 = dict(await cur.fetchone())
                assert session_after_step5["generation"] == gen_g + 1
                assert session_after_step5["override_workspace_id"] is None
                assert session_after_step5["pending_interrupt"] is None

        # Step 6: Call real `register_and_resolve_inbound` for a new normal message; assert allowed into Home, generation=G+1, external_thread_id=new_home_ext_id, pending_interrupt=None
        step6_msg_id = f"msg_pg_step6_normal_{prefix}"
        step6_inbound = await cg_db.register_and_resolve_inbound(
            platform="discord",
            platform_user_id=alice_puid,
            chat_type="group",
            chat_address=revoke_addr,
            thread_scope_key=revoke_scope,
            message_id=step6_msg_id,
            request_key=str(uuid5(DALTON_CHANNEL_NAMESPACE, f"discord:{step6_msg_id}")),
            raw_payload={"content": "hello after revoke"},
        )
        assert step6_inbound["allowed"] is True
        assert str(step6_inbound["workspace_id"]) == home_wid
        assert step6_inbound["generation"] == gen_g + 1
        assert step6_inbound["external_thread_id"] == new_home_ext_id
        assert step6_inbound["pending_interrupt"] is None

        # Step 7: Verify `lookup_thread_by_external_id(platform, external_id, user_id)` isolation between old colleague thread and new Home external ID
        assert (
            await lookup_thread_by_external_id("discord", old_macro_ext_id, alice_uid)
            == macro_thread_id
        )
        assert (
            await lookup_thread_by_external_id("discord", new_home_ext_id, alice_uid)
            is None
        )
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    INSERT INTO conversation_threads (
                        conversation_thread_id, workspace_id, user_id, msg_type,
                        current_status, thread_index, external_id, platform
                    )
                    VALUES (%s, %s, %s, 'ptc', 'completed', 2, %s, 'discord')
                    """,
                    (home_thread_id, home_wid, alice_uid, new_home_ext_id),
                )
        assert (
            await lookup_thread_by_external_id("discord", new_home_ext_id, alice_uid)
            == home_thread_id
        )
        assert (
            await lookup_thread_by_external_id("discord", old_macro_ext_id, alice_uid)
            == macro_thread_id
        )

        # Step 8: Replay step 5 interaction, then run a new no-arg `/workspace`, then run `/main` (`cmd='workspace_switch', target_kind='home'`); verify generation stays G+1, pending_interrupt stays NULL, and other user/scope remain unchanged
        step8_replay = await cg_db.execute_session_command(
            cmd="workspace_list",
            platform="discord",
            platform_user_id=alice_puid,
            chat_type="group",
            chat_address=revoke_addr,
            chat_id=revoke_chat_id,
            scope_key=revoke_scope,
            message_id=step5_mid,
            request_key=step5_rkey,
            native_interaction=True,
            native_ack_status="acknowledged",
        )
        assert step8_replay["duplicate"] is True
        assert step8_replay["generation"] == gen_g + 1

        step8_list_mid = f"inter_pg_step8_ws_list_{prefix}"
        step8_list = await cg_db.execute_session_command(
            cmd="workspace_list",
            platform="discord",
            platform_user_id=alice_puid,
            chat_type="group",
            chat_address=revoke_addr,
            chat_id=revoke_chat_id,
            scope_key=revoke_scope,
            message_id=step8_list_mid,
            request_key=str(
                uuid5(DALTON_CHANNEL_NAMESPACE, f"discord:{step8_list_mid}")
            ),
            native_interaction=True,
            native_ack_status="acknowledged",
        )
        assert step8_list["ok"] is True
        assert step8_list["is_home"] is True
        assert step8_list["generation"] == gen_g + 1

        step8_main_mid = f"inter_pg_step8_main_{prefix}"
        step8_main = await cg_db.execute_session_command(
            cmd="workspace_switch",
            platform="discord",
            platform_user_id=alice_puid,
            chat_type="group",
            chat_address=revoke_addr,
            chat_id=revoke_chat_id,
            scope_key=revoke_scope,
            message_id=step8_main_mid,
            request_key=str(
                uuid5(DALTON_CHANNEL_NAMESPACE, f"discord:{step8_main_mid}")
            ),
            target_kind="home",
            workspace_query="home",
            native_interaction=True,
            native_ack_status="acknowledged",
        )
        assert step8_main["ok"] is True
        assert step8_main["is_home"] is True
        assert step8_main["generation"] == gen_g + 1

        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    SELECT generation, override_workspace_id, pending_interrupt
                    FROM dalton_channel_session_generations
                    WHERE platform = 'discord' AND scope_key = %s AND dalton_user_id = %s
                    """,
                    (revoke_scope, alice_uid),
                )
                session_after_step8 = dict(await cur.fetchone())
                assert session_after_step8["generation"] == gen_g + 1
                assert session_after_step8["override_workspace_id"] is None
                assert session_after_step8["pending_interrupt"] is None

                await cur.execute(
                    """
                    SELECT generation, override_workspace_id, pending_interrupt
                    FROM dalton_channel_session_generations
                    WHERE platform = 'discord' AND scope_key = %s AND dalton_user_id = %s
                    """,
                    (guild_scope, alice_uid),
                )
                assert dict(await cur.fetchone()) == alice_other_scope_before

                await cur.execute(
                    """
                    SELECT generation, override_workspace_id, pending_interrupt
                    FROM dalton_channel_session_generations
                    WHERE platform = 'discord' AND scope_key = %s AND dalton_user_id = %s
                    """,
                    (revoke_scope, bob_uid),
                )
                assert dict(await cur.fetchone()) == bob_same_scope_before

        # 8. Verify complete absence of interaction/bot tokens across all PostgreSQL rows
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """
                    SELECT message_id,
                           raw_payload::text AS raw_txt,
                           command_request::text AS req_txt,
                           command_result::text AS res_txt
                    FROM dalton_channel_inbound_events
                    WHERE platform = 'discord'
                    """
                )
                for row in await cur.fetchall():
                    combined = f"{row['raw_txt']} {row['req_txt']} {row['res_txt']}"
                    assert "PG_SECRET_TOK" not in combined
                    assert "CONC_SECRET_TOKEN" not in combined
                    assert "LEAKED_PATCH_TOK_PG" not in combined
    finally:
        try:
            async with pool.connection() as clean_conn:
                async with clean_conn.cursor() as cur:
                    await cur.execute(
                        "DELETE FROM dalton_channel_deliveries WHERE user_id IN (%s, %s, %s)",
                        (alice_uid, bob_uid, ext_uid),
                    )
                    await cur.execute(
                        "DELETE FROM dalton_channel_background_runs WHERE dalton_user_id IN (%s, %s, %s)",
                        (alice_uid, bob_uid, ext_uid),
                    )
                    await cur.execute(
                        "DELETE FROM dalton_channel_thread_watches WHERE dalton_user_id IN (%s, %s, %s)",
                        (alice_uid, bob_uid, ext_uid),
                    )
                    await cur.execute(
                        "DELETE FROM dalton_channel_inbound_events WHERE platform = 'discord' AND (dalton_user_id IN (%s, %s, %s) OR message_id LIKE %s)",
                        (alice_uid, bob_uid, ext_uid, f"%{prefix}%"),
                    )
                    await cur.execute(
                        "DELETE FROM dalton_channel_session_generations WHERE dalton_user_id IN (%s, %s, %s)",
                        (alice_uid, bob_uid, ext_uid),
                    )
                    await cur.execute(
                        "DELETE FROM dalton_channel_chat_bindings WHERE bound_by_user_id IN (%s, %s, %s)",
                        (alice_uid, bob_uid, ext_uid),
                    )
                    await cur.execute(
                        "DELETE FROM dalton_channel_user_settings WHERE user_id IN (%s, %s, %s)",
                        (alice_uid, bob_uid, ext_uid),
                    )
                    await cur.execute(
                        "DELETE FROM dalton_channel_identities WHERE user_id IN (%s, %s, %s)",
                        (alice_uid, bob_uid, ext_uid),
                    )
                    await cur.execute(
                        "DELETE FROM conversation_responses WHERE conversation_thread_id IN (%s, %s, %s)",
                        (active_tid, macro_thread_id, home_thread_id),
                    )
                    await cur.execute(
                        "DELETE FROM conversation_threads WHERE conversation_thread_id IN (%s, %s, %s)",
                        (active_tid, macro_thread_id, home_thread_id),
                    )
                    await cur.execute(
                        "DELETE FROM dalton_workspace_sharing WHERE workspace_id IN (%s, %s, %s, %s)",
                        (ws_cn, ws_macro, ws_amb_1, ws_amb_2),
                    )
                    await cur.execute(
                        "DELETE FROM dalton_user_sharing WHERE user_id IN (%s, %s, %s)",
                        (alice_uid, bob_uid, ext_uid),
                    )
                    await cur.execute(
                        "DELETE FROM dalton_members WHERE email IN (%s, %s, %s)",
                        (alice_email, bob_email, ext_email),
                    )
                    await cur.execute(
                        "DELETE FROM workspaces WHERE workspace_id IN (%s, %s, %s, %s, %s)",
                        (ws_cn, ws_macro, ws_amb_1, ws_amb_2, home_wid),
                    )
                    await cur.execute(
                        "DELETE FROM users WHERE user_id IN (%s, %s, %s)",
                        (alice_uid, bob_uid, ext_uid),
                    )
        finally:
            pass


# ---------------------------------------------------------------------------
# Channel attachment streaming inbound (Step 1)
# ---------------------------------------------------------------------------


class _StreamingStubRequest:
    """Minimal Starlette Request-like double yielding chunks without holding full file bytes."""

    def __init__(
        self,
        chunk_iter: Any,
        *,
        headers: dict[str, str] | None = None,
    ) -> None:
        from starlette.datastructures import Headers

        self._chunk_iter = chunk_iter
        self.headers = Headers(headers or {})

    async def stream(self):
        async for chunk in self._chunk_iter():
            yield chunk


def _make_attachment_sandbox_stub(
    *,
    work_dir: str = "/home/workspace",
    use_runtime_upload: bool = True,
    real_work_dir: Path | None = None,
    exec_hook: Any | None = None,
) -> tuple[Any, dict[str, Any]]:
    """Build a ``create_autospec``-backed sandbox/runtime double.

    When ``real_work_dir`` is provided, ``runtime.upload_file``, ``aupload_file_bytes``,
    and ``runtime.exec`` execute real filesystem/shell operations against ``real_work_dir``.
    """
    import subprocess
    from types import SimpleNamespace
    from ptc_agent.core.sandbox.ptc_sandbox import PTCSandbox
    from ptc_agent.core.sandbox.runtime import ExecResult, SandboxRuntime

    effective_work_dir = str(real_work_dir) if real_work_dir is not None else work_dir
    recorded: dict[str, Any] = {
        "runtime_chunks": [],
        "aupload_calls": [],
        "exec_cmds": [],
        "exec_policies": [],
        "upload_policies": [],
        "lock_acquired": 0,
    }

    @asynccontextmanager
    async def _path_write_lock(_path: str):
        recorded["lock_acquired"] += 1
        yield

    async def _runtime_upload_file(content: bytes, dest_path: str) -> None:
        recorded["runtime_chunks"].append((dest_path, len(content)))
        if real_work_dir is not None:
            dst = Path(dest_path)
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(content)

    async def _runtime_exec(
        command: str, timeout: int = 60, *, env: dict[str, str] | None = None
    ) -> ExecResult:
        recorded["exec_cmds"].append(command)
        if callable(exec_hook):
            hook_res = exec_hook(command)
            if hook_res is not None:
                return hook_res
        if real_work_dir is not None:
            proc = subprocess.run(
                ["bash", "-c", command],
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            return ExecResult(
                stdout=proc.stdout or "",
                stderr=proc.stderr or "",
                exit_code=proc.returncode,
            )
        return ExecResult(stdout="", stderr="", exit_code=0)

    runtime = create_autospec(SandboxRuntime, instance=True)
    runtime.upload_file.side_effect = _runtime_upload_file
    runtime.exec.side_effect = _runtime_exec

    async def _runtime_call(
        func: Any,
        *args: Any,
        retry_policy: Any,
        allow_reconnect: bool = True,
        retries: int = 5,
        initial_delay_s: float = 0.25,
        total_timeout: float = 120.0,
        **kwargs: Any,
    ) -> Any:
        if func is runtime.exec:
            recorded["exec_policies"].append((args[0], retry_policy))
        elif func is runtime.upload_file:
            recorded["upload_policies"].append((args[1], retry_policy))
        return await func(*args, **kwargs)

    async def _aupload_file_bytes(
        filepath: str, content: bytes, *, verify: bool = False
    ) -> bool:
        recorded["aupload_calls"].append((filepath, len(content)))
        if real_work_dir is not None:
            dst = Path(filepath)
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(content)
        return True

    async def _execute_bash_command(
        command: str, working_dir: str | None = None, timeout: int = 60
    ) -> dict[str, Any]:
        res = await _runtime_exec(command, timeout=timeout)
        return {"success": res.exit_code == 0, "exit_code": res.exit_code, "stdout": res.stdout}

    sandbox = create_autospec(PTCSandbox, instance=True)
    sandbox.sandbox_id = "sbx-channel-attach-1"
    sandbox.config = SimpleNamespace(
        sandbox=SimpleNamespace(provider="docker"),
        filesystem=SimpleNamespace(working_directory=effective_work_dir),
    )
    sandbox.runtime = runtime if use_runtime_upload else None
    sandbox._runtime_call = (
        create_autospec(PTCSandbox._runtime_call, side_effect=_runtime_call)
        if use_runtime_upload
        else None
    )
    sandbox.aupload_file_bytes.side_effect = _aupload_file_bytes
    sandbox.execute_bash_command.side_effect = _execute_bash_command
    sandbox.path_write_lock.side_effect = _path_write_lock
    sandbox.normalize_path.side_effect = lambda p, project=None: p
    return sandbox, recorded


def _patch_storage_autospec(
    monkeypatch: pytest.MonkeyPatch,
    ca_mod: Any,
    overrides: dict[str, Any],
) -> dict[str, Any]:
    """Patch storage/blob helpers using ``create_autospec`` against the real callables."""
    mocks: dict[str, Any] = {}
    for name, fn in overrides.items():
        if hasattr(ca_mod.storage, name):
            real_fn = getattr(ca_mod.storage, name)
            m = create_autospec(real_fn, side_effect=fn)
            monkeypatch.setattr(ca_mod.storage, name, m)
            mocks[name] = m
        else:
            real_fn = getattr(ca_mod, name)
            m = create_autospec(real_fn, side_effect=fn)
            monkeypatch.setattr(ca_mod, name, m)
            mocks[name] = m
    return mocks


def _patch_attachment_workspace(
    monkeypatch: pytest.MonkeyPatch,
    ca_mod: Any,
    sandbox: Any,
    *,
    workspace_id: str = "ws-attach-1",
    owner_user_id: str = "user-attach-1",
    work_dir: str = "/home/workspace",
) -> dict[str, Any]:
    workspace = {
        "workspace_id": workspace_id,
        "user_id": owner_user_id,
        "status": "running",
    }

    async def _reached(ws_id: str, uid: str, *, need: str = "write"):
        assert ws_id == workspace_id
        assert need == "write"
        return workspace, None

    @asynccontextmanager
    async def _acquire(ws_id: str, owner_id: str, op: str):
        assert ws_id == workspace_id
        assert op == "upload"
        yield sandbox, workspace

    class _FakeRoutePaths:
        def __init__(self) -> None:
            self.work_dir = work_dir
            self.previous_dirs: tuple[str, ...] = ()

        async def requested(self, dest: str) -> str:
            return dest.lstrip("/")

        async def resolved(self, _sbx: Any, normalized: str) -> str:
            prefix = self.work_dir.rstrip("/") + "/"
            return normalized[len(prefix) :] if normalized.startswith(prefix) else normalized

    async def _contained(_sbx: Any, dest: str, wd: str, _prev: Any) -> str:
        return f"{wd.rstrip('/')}/{dest.lstrip('/')}"

    monkeypatch.setattr(
        ca_mod,
        "reached_workspace_on_computer",
        create_autospec(ca_mod.reached_workspace_on_computer, side_effect=_reached),
    )
    monkeypatch.setattr(ca_mod, "acquire_sandbox_to_change", _acquire)
    monkeypatch.setattr(ca_mod.RoutePaths, "of", staticmethod(lambda _ws, _uid: _FakeRoutePaths()))
    monkeypatch.setattr(
        ca_mod,
        "contained_target",
        create_autospec(ca_mod.contained_target, side_effect=_contained),
    )
    monkeypatch.setattr(ca_mod, "_virtual_file", lambda _p: None)
    monkeypatch.setattr(
        ca_mod,
        "record_fs_bytes",
        create_autospec(ca_mod.record_fs_bytes, return_value=None),
    )
    monkeypatch.setattr(
        ca_mod,
        "keep_updated_after_change",
        create_autospec(ca_mod.keep_updated_after_change, return_value=None),
    )
    return workspace


@pytest.mark.asyncio
async def test_channel_attachment_streaming_99mb_multipart_and_chunked_sandbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """99 MiB Feishu inbound streams in 8 MiB S3 parts, registers blob, and writes 4 MiB sandbox chunks."""
    import base64
    import hashlib
    from ptc_agent.core.sandbox.retry import RetryPolicy
    from src.dalton import channel_attachments as ca_mod
    from src.server.services.persistence.transfer import exclusion_spec

    mib = 1024 * 1024
    total_chunks = 99
    reusable_chunk = b"A" * mib

    expected_hasher = hashlib.sha256()
    for _ in range(total_chunks):
        expected_hasher.update(reusable_chunk)
    expected_sha256 = expected_hasher.hexdigest()

    sandbox, sbx_rec = _make_attachment_sandbox_stub()
    _patch_attachment_workspace(monkeypatch, ca_mod, sandbox)

    s3_state: dict[str, Any] = {
        "opened_keys": [],
        "parts": [],
        "completed": [],
        "aborted": [],
        "deleted": [],
        "registered": [],
        "copied": [],
        "range_reads": [],
    }
    reusable_4m = b"A" * (4 * mib)

    def _open_mp(key: str, *, content_type: str) -> str:
        s3_state["opened_keys"].append((key, content_type))
        return "mp-99mb-1"

    def _upload_part(
        key: str,
        upload_id: str,
        *,
        part_number: int,
        data: bytes,
        content_md5: str,
    ) -> str:
        assert len(data) <= ca_mod.PART_BYTES
        expected_md5 = base64.b64encode(hashlib.md5(data).digest()).decode("ascii")
        assert content_md5 == expected_md5
        s3_state["parts"].append((part_number, len(data)))
        return f'"etag-{part_number}"'

    def _complete_mp(key: str, upload_id: str, parts: list[tuple[int, str]]) -> bool:
        s3_state["completed"].append((key, upload_id, len(parts)))
        return True

    def _delete_obj(key: str) -> bool:
        s3_state["deleted"].append(key)
        return True

    def _get_bytes_range(key: str, start: int, length: int) -> bytes:
        assert length <= ca_mod.SANDBOX_CHUNK_BYTES
        s3_state["range_reads"].append((key, start, length))
        return reusable_4m[:length]

    async def _registered_blobs(user_id: str, sha256s: list[str]) -> set[str]:
        return set()

    async def _store_blob_by_copy(
        user_id: str, sha256: str, src_key: str, size: int
    ) -> datetime:
        s3_state["copied"].append((user_id, sha256, src_key, size))
        s3_state["registered"].append((user_id, sha256, size))
        return datetime.now(timezone.utc)

    _patch_storage_autospec(
        monkeypatch,
        ca_mod,
        {
            "is_storage_enabled": lambda: True,
            "multipart_enabled": lambda: True,
            "open_multipart_upload": _open_mp,
            "upload_part": _upload_part,
            "complete_multipart_upload": _complete_mp,
            "delete_object": _delete_obj,
            "get_bytes_range": _get_bytes_range,
            "registered_blobs": _registered_blobs,
            "store_blob_by_copy": _store_blob_by_copy,
        },
    )
    monkeypatch.setattr(ca_mod, "sandbox_pulls_from_store", lambda _s: False)

    async def _stream_99mb():
        for _ in range(total_chunks):
            yield reusable_chunk

    req = _StreamingStubRequest(
        _stream_99mb,
        headers={"content-length": str(total_chunks * mib)},
    )
    res = await ca_mod.upload_channel_attachment_stream(
        request=req,  # type: ignore[arg-type]
        x_user_id="user-attach-1",
        workspace_id="ws-attach-1",
        path="uploads/feishu/om_1/report-99mb.pdf",
        platform="feishu",
        filename="report-99mb.pdf",
    )

    assert isinstance(res, dict)
    assert res["size"] == 99 * mib
    assert res["sha256"] == expected_sha256
    assert res["stored_in_blob"] is True
    assert res["max_total_bytes"] == 200 * mib
    assert res["path"] == "uploads/feishu/om_1/report-99mb.pdf"

    # 99 MiB -> 12 full 8 MiB parts + 1 tail 3 MiB part = 13 parts; peak part buffer == 8 MiB
    assert len(s3_state["opened_keys"]) == 1
    assert s3_state["opened_keys"][0][0].startswith("uploads/user-attach-1/")
    assert len(s3_state["parts"]) == 13
    assert [sz for _, sz in s3_state["parts"]] == [8 * mib] * 12 + [3 * mib]
    assert len(s3_state["completed"]) == 1
    assert len(s3_state["copied"]) == 1
    assert s3_state["copied"][0][1] == expected_sha256
    assert s3_state["copied"][0][3] == 99 * mib
    assert len(s3_state["deleted"]) == 1

    # Sandbox chunked fallback: 99 MiB -> 24 * 4 MiB + 1 * 3 MiB = 25 chunks; peak chunk == 4 MiB
    assert len(s3_state["range_reads"]) == 25
    assert [sz for _, sz in sbx_rec["runtime_chunks"]] == [4 * mib] * 24 + [3 * mib]

    # Staging files live at workspace root under backup-excluded `.wsfiles-` prefix (never in uploads/).
    root_prefixes = tuple(exclusion_spec(None)["exclude_root_basename_prefixes"])
    for chunk_path, _ in sbx_rec["runtime_chunks"]:
        assert chunk_path.startswith("/home/workspace/.wsfiles-relay-att-part-")
        assert "/uploads/" not in chunk_path
        assert chunk_path.removeprefix("/home/workspace/").startswith(root_prefixes)

    # Append and verify-and-publish commands must be RetryPolicy.UNSAFE.
    append_policies = [p for cmd, p in sbx_rec["exec_policies"] if " >> " in cmd]
    publish_policies = [p for cmd, p in sbx_rec["exec_policies"] if expected_sha256 in cmd]
    assert len(append_policies) == 25
    assert all(p == RetryPolicy.UNSAFE for p in append_policies)
    assert publish_policies == [RetryPolicy.UNSAFE]


@pytest.mark.asyncio
async def test_channel_attachment_chunked_sandbox_real_bytes_and_retry_from_scratch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Chunked sandbox fallback writes exact verified bytes under workspace root .wsfiles-relay-* and retries from scratch on UNSAFE append failure."""
    import hashlib
    from ptc_agent.core.sandbox.retry import RetryPolicy
    from ptc_agent.core.sandbox.runtime import SandboxTransientError
    from src.dalton import channel_attachments as ca_mod

    mib = 1024 * 1024
    # Distinct content across 3 x 4 MiB fallback chunks (9 MiB total) to verify exact order & bytes.
    payload = (
        (b"CHUNK-0-" * (mib // 8)) * 4
        + (b"CHUNK-1-" * (mib // 8)) * 4
        + (b"TAIL-2--" * (mib // 8))
    )
    expected_sha = hashlib.sha256(payload).hexdigest()

    append_failures_left = {"n": 1}

    def _fail_first_append(cmd: str) -> None:
        if " >> " in cmd and append_failures_left["n"] > 0:
            append_failures_left["n"] -= 1
            raise SandboxTransientError("simulated disconnect during chunk append")
        return None

    sandbox, sbx_rec = _make_attachment_sandbox_stub(
        real_work_dir=tmp_path,
        exec_hook=_fail_first_append,
    )
    _patch_attachment_workspace(
        monkeypatch, ca_mod, sandbox, work_dir=str(tmp_path)
    )

    stored_parts: dict[int, bytes] = {}
    blob_bytes: dict[str, bytes] = {}

    def _open_mp(key: str, *, content_type: str) -> str:
        return "mp-real-9m"

    def _upload_part(
        key: str,
        upload_id: str,
        *,
        part_number: int,
        data: bytes,
        content_md5: str,
    ) -> str:
        stored_parts[part_number] = data
        return f'"e-{part_number}"'

    def _complete_mp(key: str, upload_id: str, parts: list[tuple[int, str]]) -> bool:
        return True

    def _delete_obj(key: str) -> bool:
        return True

    def _get_bytes_range(key: str, start: int, length: int) -> bytes:
        data = blob_bytes[key]
        return data[start : start + length]

    async def _registered_blobs(user_id: str, sha256s: list[str]) -> set[str]:
        return set()

    async def _store_blob_by_copy(
        user_id: str, sha256: str, src_key: str, size: int
    ) -> datetime:
        assembled = b"".join(stored_parts[i] for i in sorted(stored_parts))
        assert len(assembled) == size
        blob_bytes[f"blobs/{user_id}/{sha256}"] = assembled
        return datetime.now(timezone.utc)

    _patch_storage_autospec(
        monkeypatch,
        ca_mod,
        {
            "is_storage_enabled": lambda: True,
            "multipart_enabled": lambda: True,
            "open_multipart_upload": _open_mp,
            "upload_part": _upload_part,
            "complete_multipart_upload": _complete_mp,
            "delete_object": _delete_obj,
            "get_bytes_range": _get_bytes_range,
            "registered_blobs": _registered_blobs,
            "store_blob_by_copy": _store_blob_by_copy,
        },
    )
    monkeypatch.setattr(ca_mod, "sandbox_pulls_from_store", lambda _s: False)

    async def _stream_payload():
        for offset in range(0, len(payload), mib):
            yield payload[offset : offset + mib]

    res = await ca_mod.upload_channel_attachment_stream(
        request=_StreamingStubRequest(  # type: ignore[arg-type]
            _stream_payload,
            headers={"content-length": str(len(payload))},
        ),
        x_user_id="user-attach-1",
        workspace_id="ws-attach-1",
        path="uploads/feishu/om_real/verified.bin",
        platform="feishu",
        filename="verified.bin",
    )

    assert isinstance(res, dict)
    assert res["size"] == len(payload)
    assert res["sha256"] == expected_sha

    # Final published file holds exact bytes; no staging/part/lease files remain anywhere
    # (only the permanent `.wsfiles-sweep.lock` flock file may exist, and must be unlocked).
    final_file = tmp_path / "uploads" / "feishu" / "om_real" / "verified.bin"
    assert final_file.is_file()
    assert final_file.read_bytes() == payload
    remaining_wsfiles = [
        p.name
        for p in tmp_path.iterdir()
        if p.name.startswith(".wsfiles-") and p.name != ".wsfiles-sweep.lock"
    ]
    assert remaining_wsfiles == []
    assert list((tmp_path / "uploads").rglob(".dalton-*")) == []

    # Attempt 1 failed on UNSAFE append -> cleaned stage/part -> Attempt 2 succeeded cleanly.
    append_policies = [p for cmd, p in sbx_rec["exec_policies"] if " >> " in cmd]
    assert len(append_policies) == 4  # 1 failed on attempt 1 + 3 succeeded on attempt 2
    assert all(p == RetryPolicy.UNSAFE for p in append_policies)
    assert any(cmd.startswith("rm -f -- ") for cmd in sbx_rec["exec_cmds"])


@pytest.mark.asyncio
async def test_channel_attachment_non_owner_blocked_path_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real ``_is_non_owner_blocked_path`` rejects non-owner uploads to hidden/system paths."""
    from src.dalton import channel_attachments as ca_mod

    sandbox, sbx_rec = _make_attachment_sandbox_stub()
    _patch_attachment_workspace(
        monkeypatch,
        ca_mod,
        sandbox,
        owner_user_id="owner-user-1",
    )

    async def _tiny_stream():
        yield b"evil"

    with pytest.raises(HTTPException) as exc:
        await ca_mod.upload_channel_attachment_stream(
            request=_StreamingStubRequest(_tiny_stream),  # type: ignore[arg-type]
            x_user_id="colleague-user-2",
            workspace_id="ws-attach-1",
            path=".agents/skills/hijack.py",
            platform="feishu",
        )
    assert exc.value.status_code == 403
    assert "system or hidden" in str(exc.value.detail).lower()
    assert sbx_rec["aupload_calls"] == []
    assert sbx_rec["runtime_chunks"] == []


@pytest.mark.asyncio
async def test_channel_attachment_rejects_over_100mb_and_aborts_multipart(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Over-100 MiB or cancelled upload aborts multipart and logs warnings if storage cleanup returns False."""
    from src.dalton import channel_attachments as ca_mod

    mib = 1024 * 1024
    reusable_chunk = b"B" * mib
    sandbox, sbx_rec = _make_attachment_sandbox_stub()
    _patch_attachment_workspace(monkeypatch, ca_mod, sandbox)

    aborted: list[tuple[str, str]] = []
    opened: list[str] = []
    abort_return = {"value": True}

    def _open_mp(key: str, *, content_type: str) -> str:
        opened.append(key)
        return f"mp-abort-{len(opened)}"

    def _upload_part(
        key: str,
        upload_id: str,
        *,
        part_number: int,
        data: bytes,
        content_md5: str,
    ) -> str:
        return f'"e-{part_number}"'

    def _abort_mp(key: str, upload_id: str) -> bool:
        aborted.append((key, upload_id))
        return abort_return["value"]

    _patch_storage_autospec(
        monkeypatch,
        ca_mod,
        {
            "is_storage_enabled": lambda: True,
            "multipart_enabled": lambda: True,
            "open_multipart_upload": _open_mp,
            "upload_part": _upload_part,
            "abort_multipart_upload": _abort_mp,
        },
    )

    # 1. Fast reject via declared Content-Length > 100 MiB
    async def _never_called():
        if False:
            yield b""

    req_declared = _StreamingStubRequest(
        _never_called,
        headers={"content-length": str(101 * mib)},
    )
    with pytest.raises(HTTPException) as exc_decl:
        await ca_mod.upload_channel_attachment_stream(
            request=req_declared,  # type: ignore[arg-type]
            x_user_id="user-attach-1",
            workspace_id="ws-attach-1",
            path="uploads/feishu/om_2/big.pdf",
            platform="feishu",
        )
    assert exc_decl.value.status_code == 413
    assert exc_decl.value.detail["code"] == "attachment_too_large"
    assert exc_decl.value.detail["max_bytes"] == 100 * mib
    assert "100 MB" in exc_decl.value.detail["message"]
    assert opened == []

    # 2. Chunked transfer exceeding 100 MiB mid-stream aborts multipart and logs warning if abort returns False
    chunks_sent = 0
    abort_return["value"] = False

    async def _stream_105mb():
        nonlocal chunks_sent
        for _ in range(105):
            chunks_sent += 1
            yield reusable_chunk

    req_streamed = _StreamingStubRequest(_stream_105mb, headers={})
    with caplog.at_level("WARNING", logger=ca_mod.logger.name):
        with pytest.raises(HTTPException) as exc_stream:
            await ca_mod.upload_channel_attachment_stream(
                request=req_streamed,  # type: ignore[arg-type]
                x_user_id="user-attach-1",
                workspace_id="ws-attach-1",
                path="uploads/feishu/om_3/big.pdf",
                platform="feishu",
            )
    assert exc_stream.value.status_code == 413
    assert exc_stream.value.detail["max_bytes"] == 100 * mib
    assert chunks_sent == 101
    assert len(aborted) == 1
    assert any(
        "abort_multipart_upload returned False" in rec.message
        for rec in caplog.records
    )
    assert sbx_rec["runtime_chunks"] == []
    assert sbx_rec["aupload_calls"] == []

    # 3. Task cancellation (CancelledError) mid-stream also enters cleanup and aborts multipart
    caplog.clear()
    abort_return["value"] = False
    part_uploaded_evt = asyncio.Event()

    async def _stream_then_hang():
        # Push 9 MiB so the first 8 MiB part opens & flushes multipart, then wait to be cancelled.
        for _ in range(9):
            yield reusable_chunk
        part_uploaded_evt.set()
        await asyncio.sleep(30)

    cancel_task = asyncio.create_task(
        ca_mod.upload_channel_attachment_stream(
            request=_StreamingStubRequest(_stream_then_hang, headers={}),  # type: ignore[arg-type]
            x_user_id="user-attach-1",
            workspace_id="ws-attach-1",
            path="uploads/feishu/om_cancel/big.pdf",
            platform="feishu",
        )
    )
    await asyncio.wait_for(part_uploaded_evt.wait(), timeout=5.0)
    with caplog.at_level("WARNING", logger=ca_mod.logger.name):
        cancel_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancel_task
    assert len(aborted) == 2
    assert any(
        "abort_multipart_upload returned False" in rec.message
        for rec in caplog.records
    )


@pytest.mark.asyncio
async def test_channel_attachment_shared_worker_byte_budget_queues_concurrent_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ingest (16 MiB hold) and sandbox chunked writes (8 MiB hold) share one 32 MiB per-worker ByteBudget."""
    import hashlib
    from src.dalton import channel_attachments as ca_mod

    mib = 1024 * 1024
    # 9 MiB per file -> multipart ingest + 4 MiB sandbox chunked write
    one_mib = b"Z" * mib
    expected_sha = hashlib.sha256(one_mib * 9).hexdigest()

    sandbox, _ = _make_attachment_sandbox_stub()
    _patch_attachment_workspace(monkeypatch, ca_mod, sandbox)

    budget = ca_mod._get_attachment_byte_budget()
    observed_bytes: list[int] = []
    max_active_ingest = {"cur": 0, "peak": 0}

    def _open_mp(key: str, *, content_type: str) -> str:
        return f"mp-{key}"

    def _upload_part(
        key: str,
        upload_id: str,
        *,
        part_number: int,
        data: bytes,
        content_md5: str,
    ) -> str:
        observed_bytes.append(budget._bytes)
        return f'"e-{part_number}"'

    def _complete_mp(key: str, upload_id: str, parts: list[tuple[int, str]]) -> bool:
        return True

    def _delete_obj(key: str) -> bool:
        return True

    def _get_bytes_range(key: str, start: int, length: int) -> bytes:
        observed_bytes.append(budget._bytes)
        return b"Z" * length

    async def _registered_blobs(user_id: str, sha256s: list[str]) -> set[str]:
        return set()

    async def _store_blob_by_copy(
        user_id: str, sha256: str, src_key: str, size: int
    ) -> datetime:
        return datetime.now(timezone.utc)

    _patch_storage_autospec(
        monkeypatch,
        ca_mod,
        {
            "is_storage_enabled": lambda: True,
            "multipart_enabled": lambda: True,
            "open_multipart_upload": _open_mp,
            "upload_part": _upload_part,
            "complete_multipart_upload": _complete_mp,
            "delete_object": _delete_obj,
            "get_bytes_range": _get_bytes_range,
            "registered_blobs": _registered_blobs,
            "store_blob_by_copy": _store_blob_by_copy,
        },
    )
    monkeypatch.setattr(ca_mod, "sandbox_pulls_from_store", lambda _s: False)

    async def _slow_stream():
        max_active_ingest["cur"] += 1
        max_active_ingest["peak"] = max(max_active_ingest["peak"], max_active_ingest["cur"])
        try:
            for _ in range(9):
                await asyncio.sleep(0.002)
                yield one_mib
        finally:
            max_active_ingest["cur"] -= 1

    results = await asyncio.gather(
        *[
            ca_mod.upload_channel_attachment_stream(
                request=_StreamingStubRequest(_slow_stream, headers={"content-length": str(9 * mib)}),  # type: ignore[arg-type]
                x_user_id="user-attach-1",
                workspace_id="ws-attach-1",
                path=f"uploads/feishu/om_conc_{idx}/file.bin",
                platform="feishu",
            )
            for idx in range(4)
        ]
    )
    assert all(isinstance(r, dict) and r["sha256"] == expected_sha for r in results)
    assert observed_bytes
    assert max(observed_bytes) <= ca_mod.CHANNEL_ATTACHMENT_BUDGET_BYTES
    assert max_active_ingest["peak"] <= 2  # 2 * 16 MiB = 32 MiB ceiling
    assert budget._bytes == 0
    assert budget._files == 0


@pytest.mark.asyncio
async def test_channel_attachment_storage_disabled_uses_legacy_20mb_and_50mb_total_with_2x_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When STORAGE_PROVIDER=none, keeps 20 MiB single / 50 MiB total limits and holds 2x peak in ByteBudget."""
    from src.dalton import channel_attachments as ca_mod

    mib = 1024 * 1024
    sandbox, sbx_rec = _make_attachment_sandbox_stub()
    _patch_attachment_workspace(monkeypatch, ca_mod, sandbox)

    _patch_storage_autospec(
        monkeypatch,
        ca_mod,
        {
            "is_storage_enabled": lambda: False,
            "multipart_enabled": lambda: False,
        },
    )

    cap, use_blobs = ca_mod.resolve_inbound_attachment_cap("feishu", sandbox=sandbox)
    assert cap == 20 * mib
    assert use_blobs is False
    assert ca_mod.resolve_inbound_total_cap("feishu", use_blob_streaming=False) == 50 * mib
    # Step 1 keeps Discord at 20 MiB even when blobs are enabled
    discord_cap, _ = ca_mod.resolve_inbound_attachment_cap(
        "discord", blobs_on=True, multipart_on=True
    )
    assert discord_cap == 20 * mib

    # 21 MiB rejected under legacy 20 MiB per-file cap
    async def _stream_21mb():
        chunk = b"C" * mib
        for _ in range(21):
            yield chunk

    with pytest.raises(HTTPException) as exc_legacy:
        await ca_mod.upload_channel_attachment_stream(
            request=_StreamingStubRequest(_stream_21mb),  # type: ignore[arg-type]
            x_user_id="user-attach-1",
            workspace_id="ws-attach-1",
            path="uploads/feishu/om_4/legacy-big.pdf",
            platform="feishu",
        )
    assert exc_legacy.value.status_code == 413
    assert exc_legacy.value.detail["max_bytes"] == 20 * mib
    assert "20 MB" in exc_legacy.value.detail["message"]

    # 3rd 19 MiB file (prior_bytes=38 MiB) rejected under legacy 50 MiB per-message total cap
    async def _stream_19mb():
        chunk = b"C" * mib
        for _ in range(19):
            yield chunk

    with pytest.raises(HTTPException) as exc_total:
        await ca_mod.upload_channel_attachment_stream(
            request=_StreamingStubRequest(  # type: ignore[arg-type]
                _stream_19mb,
                headers={"content-length": str(19 * mib)},
            ),
            x_user_id="user-attach-1",
            workspace_id="ws-attach-1",
            path="uploads/feishu/om_4b/third-19mb.pdf",
            platform="feishu",
            prior_bytes=38 * mib,
        )
    assert exc_total.value.status_code == 413
    assert exc_total.value.detail["code"] == "attachment_total_too_large"
    assert exc_total.value.detail["max_bytes"] == 50 * mib
    assert "50 MB" in exc_total.value.detail["message"]

    # 2 MiB succeeds via legacy direct sandbox write with zero S3 calls and 2x peak memory hold
    def _fail_if_s3_called(*args: Any, **kwargs: Any):
        raise AssertionError("Object storage should not be called when STORAGE_PROVIDER=none")

    _patch_storage_autospec(
        monkeypatch,
        ca_mod,
        {
            "open_multipart_upload": _fail_if_s3_called,
            "store_blob": _fail_if_s3_called,
        },
    )

    held_sizes: list[int | None] = []
    real_budget = ca_mod.held_bytes_budget()
    orig_hold = real_budget.hold

    @asynccontextmanager
    async def _spy_hold(size: int | None):
        held_sizes.append(size)
        async with orig_hold(size):
            yield

    monkeypatch.setattr(real_budget, "hold", _spy_hold)

    async def _stream_2mb():
        yield b"D" * (2 * mib)

    res = await ca_mod.upload_channel_attachment_stream(
        request=_StreamingStubRequest(  # type: ignore[arg-type]
            _stream_2mb,
            headers={"content-length": str(2 * mib)},
        ),
        x_user_id="user-attach-1",
        workspace_id="ws-attach-1",
        path="uploads/feishu/om_5/legacy-small.pdf",
        platform="feishu",
    )
    assert isinstance(res, dict)
    assert res["size"] == 2 * mib
    assert res["stored_in_blob"] is False
    assert res["max_total_bytes"] == 50 * mib
    assert held_sizes == [4 * mib]  # 2x bytearray + bytes peak
    assert sbx_rec["aupload_calls"] == [
        ("/home/workspace/uploads/feishu/om_5/legacy-small.pdf", 2 * mib)
    ]

    # Chunked transfer (no Content-Length) charges 2 * 20 MiB = 40 MiB peak
    res_chunked = await ca_mod.upload_channel_attachment_stream(
        request=_StreamingStubRequest(_stream_2mb),  # type: ignore[arg-type]
        x_user_id="user-attach-1",
        workspace_id="ws-attach-1",
        path="uploads/feishu/om_5b/legacy-chunked.pdf",
        platform="feishu",
    )
    assert res_chunked["size"] == 2 * mib
    assert held_sizes == [4 * mib, 40 * mib]


@pytest.mark.asyncio
async def test_channel_attachment_small_file_direct_blob_and_weixin_double_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """<= 8 MiB file uses direct store_blob; Weixin double-lock rejects rotated uploads before publishing."""
    from fastapi.responses import JSONResponse
    from src.dalton import channel_attachments as ca_mod

    sandbox, sbx_rec = _make_attachment_sandbox_stub()
    _patch_attachment_workspace(monkeypatch, ca_mod, sandbox)

    stored_blobs: list[tuple[str, str, int]] = []

    async def _registered(_uid: str, _shas: list[str]) -> set[str]:
        return set()

    async def _store_blob(uid: str, sha: str, data: bytes) -> datetime:
        stored_blobs.append((uid, sha, len(data)))
        return datetime.now(timezone.utc)

    _patch_storage_autospec(
        monkeypatch,
        ca_mod,
        {
            "is_storage_enabled": lambda: True,
            "multipart_enabled": lambda: True,
            "registered_blobs": _registered,
            "store_blob": _store_blob,
        },
    )

    async def _small_stream():
        yield b"hello-attachment"

    res = await ca_mod.upload_channel_attachment_stream(
        request=_StreamingStubRequest(_small_stream),  # type: ignore[arg-type]
        x_user_id="user-attach-1",
        workspace_id="ws-attach-1",
        path="uploads/feishu/om_6/note.txt",
        platform="feishu",
    )
    assert isinstance(res, dict)
    assert res["size"] == len(b"hello-attachment")
    assert res["stored_in_blob"] is True
    assert len(stored_blobs) == 1
    assert sbx_rec["aupload_calls"] == [
        ("/home/workspace/uploads/feishu/om_6/note.txt", len(b"hello-attachment"))
    ]

    # Weixin double-lock: 1st & 2nd checks pass, 3rd (pre-publish inside lock) denies with 409
    wx_calls = {"n": 0}

    async def _verify_wx(*, request: Any, user_id: str) -> None:
        wx_calls["n"] += 1
        if wx_calls["n"] == 3:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "weixin_account_rotated",
                    "message": "Weixin account rotated mid-upload",
                },
            )

    monkeypatch.setattr(ca_mod, "verify_weixin_upload_headers", _verify_wx)

    wx_req = _StreamingStubRequest(
        _small_stream,
        headers={
            "x-weixin-account-id": "wx-acc-1",
            "x-weixin-bot-id": "wx-bot-1",
            "x-weixin-bot-generation": "2",
        },
    )
    wx_res = await ca_mod.upload_channel_attachment_stream(
        request=wx_req,  # type: ignore[arg-type]
        x_user_id="user-attach-1",
        workspace_id="ws-attach-1",
        path="uploads/weixin/wx_m1/note.txt",
        platform="weixin",
    )
    assert isinstance(wx_res, JSONResponse)
    assert wx_res.status_code == 409
    assert json.loads(wx_res.body.decode("utf-8"))["code"] == "weixin_account_rotated"
    assert wx_calls["n"] == 3
    # Weixin staging file was also placed at workspace root `.wsfiles-relay-wx-*` and cleaned up
    assert any(
        p.startswith("/home/workspace/.wsfiles-relay-wx-")
        for p, _ in sbx_rec["aupload_calls"]
    )
    assert any("rm -f --" in cmd for cmd in sbx_rec["exec_cmds"])


def test_channel_attachment_route_capability_and_auth_gating(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PUT /api/v1/dalton/channels/internal/attachments/upload enforces capabilities, service auth, and 413 JSON."""
    from src.dalton import channel_attachments as ca_mod
    from src.server.utils import api as api_mod

    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", SERVICE_TOKEN)
    monkeypatch.setattr(api_mod, "_SERVICE_TOKEN", SERVICE_TOKEN)
    monkeypatch.setenv("DALTON_CAP_CHANNEL_GATEWAY", "1")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_FEISHU", "1")

    async def _admit_ok(_req: Any, _uid: str) -> None:
        return None

    monkeypatch.setattr(api_mod, "admit_caller", _admit_ok)

    app = FastAPI()
    app.include_router(dalton_router)
    client = TestClient(app)

    url = (
        "/api/v1/dalton/channels/internal/attachments/upload"
        "?workspace_id=ws-1&path=uploads/feishu/m1/a.pdf&platform=feishu&filename=a.pdf"
    )

    # Missing service token -> 401
    r_unauth = client.put(url, content=b"abc")
    assert r_unauth.status_code == 401

    # Disabled Feishu platform capability -> 404
    monkeypatch.setenv("DALTON_CAP_CHANNEL_FEISHU", "0")
    r_disabled = client.put(
        url,
        content=b"abc",
        headers={"X-Service-Token": SERVICE_TOKEN, "X-User-Id": "u-1"},
    )
    assert r_disabled.status_code == 404

    # Enabled capability + structured 413 propagation
    monkeypatch.setenv("DALTON_CAP_CHANNEL_FEISHU", "1")

    async def _raise_413(**kwargs: Any) -> Any:
        raise ca_mod._too_large_error(20 * 1024 * 1024)

    monkeypatch.setattr(ca_mod, "upload_channel_attachment_stream", _raise_413)
    r_413 = client.put(
        url,
        content=b"abc",
        headers={"X-Service-Token": SERVICE_TOKEN, "X-User-Id": "u-1"},
    )
    assert r_413.status_code == 413
    assert r_413.json()["code"] == "attachment_too_large"
    assert r_413.json()["max_bytes"] == 20 * 1024 * 1024


@pytest.mark.asyncio
async def test_channel_attachment_cancel_during_upload_part_waits_for_thread_before_budget_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling during upload_part awaits the worker thread before releasing ByteBudget and aborting."""
    import threading
    from src.dalton import channel_attachments as ca_mod

    mib = 1024 * 1024
    reusable_chunk = b"K" * mib
    sandbox, _ = _make_attachment_sandbox_stub()
    _patch_attachment_workspace(monkeypatch, ca_mod, sandbox)

    budget = ca_mod._get_attachment_byte_budget()
    part_entered = threading.Event()
    allow_part_exit = threading.Event()
    part_exited = threading.Event()
    events: list[str] = []

    def _open_mp(key: str, *, content_type: str) -> str:
        return "mp-cancel-thread"

    def _upload_part(
        key: str,
        upload_id: str,
        *,
        part_number: int,
        data: bytes,
        content_md5: str,
    ) -> str:
        events.append("upload_part_enter")
        part_entered.set()
        assert allow_part_exit.wait(timeout=5.0)
        events.append("upload_part_exit")
        part_exited.set()
        return f'"e-{part_number}"'

    def _abort_mp(key: str, upload_id: str) -> bool:
        events.append("abort_multipart")
        return True

    _patch_storage_autospec(
        monkeypatch,
        ca_mod,
        {
            "is_storage_enabled": lambda: True,
            "multipart_enabled": lambda: True,
            "open_multipart_upload": _open_mp,
            "upload_part": _upload_part,
            "abort_multipart_upload": _abort_mp,
        },
    )

    async def _stream_10mb():
        for _ in range(10):
            yield reusable_chunk

    task = asyncio.create_task(
        ca_mod.upload_channel_attachment_stream(
            request=_StreamingStubRequest(_stream_10mb),  # type: ignore[arg-type]
            x_user_id="user-attach-1",
            workspace_id="ws-attach-1",
            path="uploads/feishu/om_cancel_thread/big.bin",
            platform="feishu",
        )
    )

    # Wait until the worker thread is actively inside storage.upload_part.
    deadline = asyncio.get_running_loop().time() + 5.0
    while not part_entered.is_set() and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.01)
    assert part_entered.is_set()
    assert budget._bytes == ca_mod.STREAM_INGEST_PEAK_BYTES

    # Cancel while upload_part is still blocked in its thread.
    task.cancel()
    await asyncio.sleep(0.08)

    # Budget MUST remain held and abort MUST NOT run until the worker thread exits.
    assert not task.done()
    assert not part_exited.is_set()
    assert budget._bytes == ca_mod.STREAM_INGEST_PEAK_BYTES
    assert "abort_multipart" not in events

    # Unblock the worker thread; task finishes cancellation after thread exit + abort.
    allow_part_exit.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5.0)

    assert part_exited.is_set()
    assert events == ["upload_part_enter", "upload_part_exit", "abort_multipart"]
    assert budget._bytes == 0
    assert budget._files == 0


def test_ssh_and_local_temp_siblings_preserve_wsfiles_backup_exclusion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SSH and local atomic temp siblings for .wsfiles-* staging stay under root .wsfiles- exclusion."""
    import os
    import posixpath
    from ptc_agent.core.sandbox import wsfiles_transfer_runtime as wtr
    from ptc_agent.core.sandbox.providers import _ssh_transport, local_runtime
    from src.server.services.persistence.transfer import exclusion_spec

    # SSH temp_sibling
    ssh_stage_tmp = _ssh_transport.temp_sibling("/work/.wsfiles-relay-att-part-1234")
    ssh_stage_name = posixpath.basename(ssh_stage_tmp)
    assert ssh_stage_name.startswith(".wsfiles-relay-att-part-1234.la-")
    assert not ssh_stage_name.startswith("..")

    ssh_normal_tmp = _ssh_transport.temp_sibling("/work/report.pdf")
    assert posixpath.basename(ssh_normal_tmp).startswith(".report.pdf.la-")

    # Local _write_atomic captures the exact temp filename created beside the target
    created_tmps: list[str] = []
    real_open = os.open

    def _spy_open(path: Any, flags: int, mode: int = 0o777):
        created_tmps.append(str(path))
        return real_open(path, flags, mode)

    monkeypatch.setattr(local_runtime.os, "open", _spy_open)
    target = tmp_path / ".wsfiles-relay-att-part-abcd"
    local_runtime._write_atomic(str(target), b"chunk-bytes")
    assert target.read_bytes() == b"chunk-bytes"
    assert len(created_tmps) == 1
    local_tmp_name = Path(created_tmps[0]).name
    assert local_tmp_name.startswith(".wsfiles-relay-att-part-abcd.la-")
    assert not local_tmp_name.startswith("..")

    # Verify _Exclusions skips both SSH and local temp filenames at workspace root
    filt = wtr._Exclusions(exclusion_spec(max_file_bytes=None))
    probe = tmp_path / local_tmp_name
    probe.write_bytes(b"in-flight")
    with os.scandir(tmp_path) as entries:
        by_name = {e.name: e for e in entries}
    assert filt.kind(by_name[local_tmp_name], local_tmp_name, at_root=True) is None


@pytest.mark.asyncio
async def test_sandbox_staging_sweep_lock_blocks_cross_process_orphan_sweep(
    tmp_path: Path,
) -> None:
    """sandbox_staging_sweep_lock holds .wsfiles-sweep.lock LOCK_SH so another process's orphan sweep waits."""
    import os
    import subprocess
    import sys
    from src.dalton.services.relay_staging_guard import sandbox_staging_sweep_lock

    sandbox, _ = _make_attachment_sandbox_stub(real_work_dir=tmp_path)
    stage_file = tmp_path / ".wsfiles-relay-att-live"
    part_tmp = tmp_path / ".wsfiles-relay-att-part-live.la-12345678"
    published_target = tmp_path / "uploads" / "feishu" / "m1" / "done.bin"
    published_target.parent.mkdir(parents=True, exist_ok=True)

    sweep_script = (
        "import sys\n"
        "from ptc_agent.core.sandbox import wsfiles_transfer_runtime as wtr\n"
        "wtr._sweep_orphan_staging(sys.argv[1], [], sweep_orphans=True)\n"
    )
    sweeper: subprocess.Popen[str] | None = None
    try:
        async with sandbox_staging_sweep_lock(sandbox, str(tmp_path), ttl_s=30):
            stage_file.write_bytes(b"active-stage-payload")
            part_tmp.write_bytes(b"active-part-chunk")

            sweeper = subprocess.Popen(
                [sys.executable, "-c", sweep_script, str(tmp_path)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            await asyncio.sleep(0.2)

            # Another worker's orphan sweep MUST block on .wsfiles-sweep.lock and NOT unlink staging files.
            assert sweeper.poll() is None
            assert stage_file.exists()
            assert part_tmp.exists()

            # Simulate atomic publish before releasing the sweep lock.
            os.replace(stage_file, published_target)

        # Once released, the blocked sweeper proceeds, completes, and cleans up the leftover part_tmp.
        rc = await asyncio.to_thread(sweeper.wait, 5.0)
        assert rc == 0, sweeper.stderr.read() if sweeper.stderr else ""
        assert published_target.read_bytes() == b"active-stage-payload"
        assert not part_tmp.exists()
        assert not any(
            p.name.startswith(".wsfiles-tlock-") for p in tmp_path.iterdir()
        )
    finally:
        if sweeper is not None and sweeper.poll() is None:
            sweeper.kill()
            sweeper.wait(timeout=2.0)


def test_docker_upload_tar_uses_zero_copy_reader_without_bytesio_chunk_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """docker._upload_tar builds a valid PAX tar without copying chunk data into io.BytesIO(data)."""
    import io
    import tarfile
    from ptc_agent.core.sandbox.providers import docker as docker_mod

    bytesio_args: list[tuple[Any, ...]] = []
    real_bytesio = io.BytesIO

    def _spy_bytesio(*args: Any, **kwargs: Any):
        bytesio_args.append(args)
        return real_bytesio(*args, **kwargs)

    monkeypatch.setattr(docker_mod.io, "BytesIO", _spy_bytesio)

    payload_bytes = b"A" * (128 * 1024 + 37)
    payload_ba = bytearray(b"B" * (64 * 1024 + 19))
    raw_tar = docker_mod._upload_tar(
        [
            (payload_bytes, "/workspace/a.bin"),
            (payload_ba, "/workspace/b.bin"),  # type: ignore[list-item]
        ],
        uid=1000,
        gid=1001,
    )

    # Only the output tar buffer io.BytesIO() is constructed (zero positional args); never BytesIO(data).
    assert bytesio_args == [()]

    with tarfile.open(fileobj=real_bytesio(raw_tar), mode="r") as tar:
        m_a = tar.getmember("workspace/a.bin")
        assert m_a.size == len(payload_bytes)
        assert m_a.uid == 1000
        assert m_a.gid == 1001
        assert m_a.mode == 0o644
        assert m_a.mtime > 0
        f_a = tar.extractfile(m_a)
        assert f_a is not None and f_a.read() == payload_bytes

        m_b = tar.getmember("workspace/b.bin")
        assert m_b.size == len(payload_ba)
        f_b = tar.extractfile(m_b)
        assert f_b is not None and f_b.read() == bytes(payload_ba)

