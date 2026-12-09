"""Unit tests for Step 2: global ops notify targets for report failure alerts,
fallback/silence semantics, global Weixin claim by ilink_user_id, and explicit [] silence.

All test doubles use ``create_autospec``.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
import copy
from datetime import datetime, timezone
import json
import logging
from typing import Any
from unittest.mock import create_autospec
from uuid import uuid4

import psycopg
from psycopg.errors import ExternalRoutineInvocationException
import pytest

from src.dalton import access_tiers as access_tiers_mod
from src.dalton import capabilities as cap_mod
from src.dalton import ops_notify_targets as ops_mod
from src.dalton.database import automation_reports as reports_db
from src.dalton.database import channel_gateway as channel_gateway_db
from src.dalton.database import data_task_notifications as dtn_db
from src.dalton.database import weixin_multi_account as wx_db
from src.dalton.notify import dispatch as dispatch_mod
from src.dalton.services import report_delivery as rd_svc
from src.dalton.channels.feishu import membership as feishu_membership

_OPS_FEISHU_GROUP = "feishu:chat:oc_example_ops_group"
_OPS_DISCORD_CHAN = "discord:channel:123456789012345678"
_OPS_DISCORD_DM = "discord:user:987654321098765432"
_OPS_FEISHU_DM = "feishu:user:ou_example_ops_user"
_OPS_WEIXIN_DM = "weixin:user:wx_example_ops_user"
_REPORT_GROUP = "feishu:chat:oc_example_report_group"


def _card(content: str = "Daily summary") -> dict[str, Any]:
    return {
        "schema": "2.0",
        "header": {"title": {"tag": "plain_text", "content": "Digest"}},
        "body": {"elements": [{"tag": "markdown", "content": content}]},
    }


class _InMemoryReportOpsDB:
    """In-memory PostgreSQL model exercising automation_reports + ops_notify_targets + Weixin claim SQL."""

    def __init__(
        self,
        *,
        automation: dict[str, Any],
        execution: dict[str, Any],
        ops_targets: list[str] | None = None,
        fail_ops_decrypt: bool = False,
    ) -> None:
        self.automation = copy.deepcopy(automation)
        self.execution = copy.deepcopy(execution)
        self.deliveries: list[dict[str, Any]] = []
        self.channel_deliveries: dict[str, dict[str, Any]] = {}
        self.bound_dms: dict[tuple[str, str], str] = {}
        self.user_prefs: dict[str, dict[str, Any]] = {}
        self.weixin_accounts: list[dict[str, Any]] = []
        self.weixin_config: dict[str, Any] = {"enabled": True, "allow_external": False}
        self.ops_targets = list(ops_targets) if ops_targets is not None else None
        self.ops_revision = 1 if ops_targets is not None else 0
        self.fail_ops_decrypt = fail_ops_decrypt
        self.now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)

    def make_conn(self) -> psycopg.AsyncConnection[Any]:
        db = self
        conn = create_autospec(psycopg.AsyncConnection, instance=True)

        @asynccontextmanager
        async def _tx():
            yield

        @asynccontextmanager
        async def _cursor(*_args: Any, **_kwargs: Any):
            cur = create_autospec(psycopg.AsyncCursor, instance=True)
            rows: list[Any] = []

            async def _execute(sql: Any, params: Any = None) -> None:
                nonlocal rows
                s = " ".join(str(sql).split())
                p = params or ()
                rows = []

                if (
                    s.startswith("SET TRANSACTION")
                    or s.startswith("SAVEPOINT ")
                    or s.startswith("RELEASE SAVEPOINT ")
                    or s.startswith("ROLLBACK TO SAVEPOINT ")
                    or "pg_advisory_xact_lock" in s
                ):
                    return

                if "SELECT revision FROM dalton_deployment_settings_meta" in s:
                    rows = [(db.ops_revision,)]
                    return

                if "INSERT INTO dalton_deployment_settings_meta" in s:
                    return

                if "UPDATE dalton_deployment_settings_meta" in s:
                    db.ops_revision = int(p[0])
                    return

                if "INSERT INTO dalton_deployment_settings_audit" in s:
                    return

                if "SELECT pgp_sym_decrypt(value, %s) AS plaintext FROM deployment_settings" in s:
                    if db.fail_ops_decrypt:
                        raise ExternalRoutineInvocationException("Wrong decryption key")
                    if db.ops_targets is not None and p[1] == ops_mod.OPS_NOTIFY_TARGETS_SETTING_KEY:
                        rows = [(json.dumps(db.ops_targets, separators=(",", ":")),)]
                    return

                if "INSERT INTO deployment_settings (name, value, updated_at)" in s:
                    name, plaintext, _enc_key = p
                    if name == ops_mod.OPS_NOTIFY_TARGETS_SETTING_KEY:
                        db.ops_targets = json.loads(plaintext)
                    return

                if "SELECT 1 FROM deployment_settings WHERE name = %s" in s:
                    if db.ops_targets is not None and p[0] == ops_mod.OPS_NOTIFY_TARGETS_SETTING_KEY:
                        rows = [(1,)]
                    return

                if (
                    "SELECT pgp_sym_decrypt(value, %s) AS plaintext, updated_at FROM deployment_settings"
                    in s
                ):
                    if db.fail_ops_decrypt:
                        raise ExternalRoutineInvocationException("Wrong decryption key")
                    if db.ops_targets is not None and p[1] == ops_mod.OPS_NOTIFY_TARGETS_SETTING_KEY:
                        rows = [(json.dumps(db.ops_targets, separators=(",", ":")), db.now)]
                    return

                if "FROM user_preferences WHERE user_id = %s" in s:
                    pref = db.user_prefs.get(str(p[0]))
                    rows = [copy.deepcopy(pref)] if pref is not None else []
                    return

                if "SELECT automation_id::text AS automation_id FROM automation_executions" in s:
                    if str(p[0]).lower() == str(db.execution["automation_execution_id"]).lower():
                        rows = [{"automation_id": db.automation["automation_id"]}]
                    return

                if "FROM automations WHERE automation_id = %s::uuid" in s:
                    if str(p[0]).lower() == str(db.automation["automation_id"]).lower():
                        rows = [copy.deepcopy(db.automation)]
                    return

                if "FROM automation_executions WHERE automation_execution_id = %s::uuid" in s:
                    if str(p[0]).lower() == str(db.execution["automation_execution_id"]).lower():
                        rows = [copy.deepcopy(db.execution)]
                    return

                if (
                    "SELECT 1 FROM dalton_notify_deliveries WHERE execution_id = %s" in s
                    and "report_run_id" in s
                ):
                    eid, run_id = str(p[0]), str(p[1])
                    hit = any(
                        str(r["execution_id"]) == eid
                        and r["payload_json"].get("source") == "automation_report"
                        and r["payload_json"].get("report_run_id") != run_id
                        for r in db.deliveries
                    )
                    rows = [{"?column?": 1}] if hit else []
                    return

                if "INSERT INTO dalton_notify_deliveries" in s:
                    did, eid, aid, uid, ch, tgt, pjson = p
                    for existing in db.deliveries:
                        if (
                            existing["execution_id"] == eid
                            and existing["channel"] == ch
                            and existing["target"] == tgt
                        ):
                            return
                    rec = {
                        "delivery_id": str(did),
                        "execution_id": str(eid),
                        "automation_id": str(aid),
                        "user_id": str(uid),
                        "channel": str(ch),
                        "target": str(tgt),
                        "status": "pending",
                        "error_code": None,
                        "attempt_count": 0,
                        "payload_json": json.loads(pjson) if isinstance(pjson, str) else dict(pjson),
                    }
                    db.deliveries.append(rec)
                    rows = [{"delivery_id": str(did)}]
                    return

                if "UPDATE dalton_notify_deliveries SET payload_json = COALESCE(payload_json" in s:
                    patch_obj = json.loads(p[0]) if isinstance(p[0], str) else dict(p[0])
                    wanted_ids = {str(x) for x in p[1]}
                    updated_rows = []
                    for rec in db.deliveries:
                        if rec["delivery_id"] in wanted_ids:
                            rec["payload_json"].update(patch_obj)
                            updated_rows.append(
                                {
                                    "delivery_id": rec["delivery_id"],
                                    "payload_json": copy.deepcopy(rec["payload_json"]),
                                }
                            )
                    rows = updated_rows
                    return

                if "UPDATE dalton_notify_deliveries SET payload_json = %s::jsonb" in s:
                    pjson, did = p[0], str(p[1])
                    for rec in db.deliveries:
                        if rec["delivery_id"] == did:
                            rec["payload_json"] = json.loads(pjson)
                            break
                    return

                if "FROM dalton_notify_deliveries" in s and "'origin_report_run_id'" in s:
                    aid, rrid = str(p[0]).lower(), str(p[1])
                    rows = [
                        copy.deepcopy(r)
                        for r in db.deliveries
                        if r["payload_json"].get("source") == "card_push"
                        and str(r["payload_json"].get("origin_automation_id") or "").lower() == aid
                        and r["payload_json"].get("origin_report_run_id") == rrid
                    ]
                    return

                if "FROM dalton_notify_deliveries" in s and "WHERE automation_id = %s" in s:
                    aid, uid, run_id = str(p[0]), str(p[1]), str(p[2])
                    rows = [
                        copy.deepcopy(r)
                        for r in sorted(db.deliveries, key=lambda x: (x["target"], x["delivery_id"]))
                        if r["automation_id"] == aid
                        and r["user_id"] == uid
                        and r["payload_json"].get("source") == "automation_report"
                        and r["payload_json"].get("report_run_id") == run_id
                    ]
                    return

                if "FROM dalton_notify_deliveries" in s and "WHERE execution_id = %s AND channel = %s" in s:
                    eid, ch = str(p[0]).lower(), str(p[1]).lower()
                    rows = [
                        copy.deepcopy(r)
                        for r in sorted(db.deliveries, key=lambda x: (x["target"], x["delivery_id"]))
                        if r["execution_id"].lower() == eid and r["channel"].lower() == ch
                    ]
                    return

                if "FROM dalton_notify_deliveries" in s and "WHERE lower(execution_id) = lower(%s)" in s:
                    eid = str(p[0]).lower()
                    if "AND channel = %s AND target = %s" in s:
                        ch, tgt = str(p[1]).lower(), str(p[2])
                        rows = [
                            copy.deepcopy(r)
                            for r in db.deliveries
                            if r["execution_id"].lower() == eid
                            and r["channel"].lower() == ch
                            and r["target"] == tgt
                        ]
                        return
                    sources = (
                        ("card_push",)
                        if "'card_push'" in s
                        else ("automation_report", "automation_report_failure_alert")
                    )
                    rows = [
                        copy.deepcopy(r)
                        for r in sorted(db.deliveries, key=lambda x: (x["target"], x["delivery_id"]))
                        if r["execution_id"].lower() == eid
                        and r["payload_json"].get("source") in sources
                    ]
                    return

                if "FROM dalton_channel_identities" in s:
                    if "AND platform = %s" in s:
                        uid, plat = str(p[0]), str(p[1])
                        puid = db.bound_dms.get((uid, plat))
                        rows = [{"platform_user_id": puid}] if puid else []
                    else:
                        uid = str(p[0])
                        rows = [
                            {"platform": plat, "platform_user_id": puid}
                            for (u, plat), puid in sorted(db.bound_dms.items())
                            if u == uid and plat != "weixin"
                        ]
                    return

                if "FROM dalton_channel_weixin_config" in s:
                    rows = [dict(db.weixin_config)]
                    return

                if "FROM dalton_channel_weixin_accounts" in s:
                    if "WHERE status = 'active' AND ilink_user_id = %s" in s:
                        ilink_uid = str(p[0])
                        rows = [
                            dict(acc)
                            for acc in db.weixin_accounts
                            if acc.get("status") == "active" and acc.get("ilink_user_id") == ilink_uid
                        ]
                        return
                    if "WHERE user_id = %s AND status = 'active'" in s:
                        uid = str(p[0])
                        rows = [
                            dict(acc)
                            for acc in db.weixin_accounts
                            if acc.get("user_id") == uid and acc.get("status") == "active"
                        ]
                        return
                    rows = []
                    return

                if "INSERT INTO dalton_channel_deliveries" in s:
                    d_key = str(p[0])
                    db.channel_deliveries[d_key] = {
                        "delivery_key": d_key,
                        "user_id": str(p[1]),
                        "run_id": str(p[2]),
                        "status": "in_flight",
                        "platform": str(p[5]),
                        "target_address": str(p[6]),
                    }
                    return

                if "UPDATE dalton_notify_deliveries SET status = 'sent'" in s:
                    eid, ch, tgt = str(p[0]).lower(), str(p[1]).lower(), str(p[2])
                    updated = 0
                    for rec in db.deliveries:
                        if (
                            rec["execution_id"].lower() == eid
                            and rec["channel"].lower() == ch
                            and rec["target"] == tgt
                            and rec["status"] in ("pending", "failed")
                        ):
                            rec["status"] = "sent"
                            rec["error_code"] = None
                            updated += 1
                    cur.rowcount = updated
                    return

                if "FROM dalton_channel_deliveries" in s:
                    if "WHERE delivery_key = %s" in s:
                        existing = db.channel_deliveries.get(str(p[0]))
                        rows = [dict(existing)] if existing else []
                    elif "WHERE delivery_key = ANY(%s)" in s:
                        wanted = {str(k) for k in p[0]}
                        rows = [
                            dict(rec)
                            for k, rec in db.channel_deliveries.items()
                            if k in wanted
                        ]
                    elif "WHERE kind = 'data_task' AND run_id = %s AND platform = %s AND target_address = %s" in s:
                        rid, plat, taddr = str(p[0]).lower(), str(p[1]).lower(), str(p[2])
                        rows = [
                            dict(rec)
                            for rec in db.channel_deliveries.values()
                            if str(rec.get("run_id") or "").lower() == rid
                            and str(rec.get("platform") or "").lower() == plat
                            and str(rec.get("target_address") or "") == taddr
                        ]
                    else:
                        rows = []
                    return

                raise AssertionError(f"Unhandled SQL in test DB: {s}")

            async def _fetchone() -> Any:
                return rows[0] if rows else None

            async def _fetchall() -> list[Any]:
                return list(rows)

            cur.execute.side_effect = _execute
            cur.fetchone.side_effect = _fetchone
            cur.fetchall.side_effect = _fetchall
            yield cur

        conn.transaction.side_effect = _tx
        conn.cursor.side_effect = _cursor
        return conn


# ---------------------------------------------------------------------------
# 1. parse_report_profile: optional failure_targets + 5 allowed target types
# ---------------------------------------------------------------------------


def test_parse_report_profile_optional_and_five_target_types() -> None:
    parsed_omitted, err = reports_db.parse_report_profile(
        {
            "report_profile": {
                "profile": "daily-filing-alert",
                "report_targets": [_REPORT_GROUP],
            }
        }
    )
    assert err is None and parsed_omitted is not None
    assert parsed_omitted["failure_targets"] is None

    parsed_empty, err_empty = reports_db.parse_report_profile(
        {
            "report_profile": {
                "profile": "daily-filing-alert",
                "report_targets": [_REPORT_GROUP],
                "failure_targets": [],
            }
        }
    )
    assert err_empty is None and parsed_empty is not None
    assert parsed_empty["failure_targets"] == []

    all_five = [
        _OPS_FEISHU_GROUP,
        _OPS_FEISHU_DM,
        _OPS_DISCORD_CHAN,
        _OPS_DISCORD_DM,
        _OPS_WEIXIN_DM,
    ]
    parsed_five, err_five = reports_db.parse_report_profile(
        {
            "report_profile": {
                "profile": "daily-filing-alert",
                "report_targets": [_REPORT_GROUP],
                "failure_targets": all_five,
            }
        }
    )
    assert err_five is None and parsed_five is not None
    assert parsed_five["failure_targets"] == all_five

    bad_none, err_none = reports_db.parse_report_profile(
        {
            "report_profile": {
                "profile": "daily-filing-alert",
                "report_targets": [_REPORT_GROUP],
                "failure_targets": None,
            }
        }
    )
    assert bad_none is None and err_none == "profile_invalid"


# ---------------------------------------------------------------------------
# 2. Omitted failure_targets -> global ops targets (direct failure_text + card alert)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_omitted_failure_targets_routes_direct_failure_text_to_global_ops_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "test-enc-key-report-ops-001")
    owner = "user-analyst-1"
    auto_id = str(uuid4())
    exec_id = str(uuid4())
    ws_id = str(uuid4())
    thread_id = str(uuid4())
    run_id = str(uuid4())

    automation = {
        "automation_id": auto_id,
        "user_id": owner,
        "workspace_id": ws_id,
        "name": "Daily Filing",
        "metadata": {
            "report_profile": {
                "profile": "daily-filing-alert",
                "report_targets": [_REPORT_GROUP],
            }
        },
        "delivery_config": None,
        "scope": "personal",
        "notify_storage_mode": "user_prefs",
        "notify_enabled": False,
        "notify_routes": [],
    }
    execution = {
        "automation_execution_id": exec_id,
        "automation_id": auto_id,
        "status": "running",
        "conversation_thread_id": thread_id,
        "conversation_response_id": run_id,
        "coverage_unit_id": None,
        "coverage_unit_version": None,
        "execution_delivery": None,
        "execution_delivery_result": None,
    }
    db = _InMemoryReportOpsDB(
        automation=automation,
        execution=execution,
        ops_targets=[_OPS_FEISHU_GROUP, _OPS_DISCORD_CHAN],
    )
    conn = db.make_conn()

    monkeypatch.setattr(
        cap_mod,
        "is_channel_target_enabled",
        create_autospec(
            cap_mod.is_channel_target_enabled,
            side_effect=lambda tgt, **_kw: str(tgt).startswith("feishu:"),
        ),
    )
    monkeypatch.setattr(
        ops_mod,
        "is_channel_target_enabled",
        create_autospec(
            ops_mod.is_channel_target_enabled,
            side_effect=lambda tgt, **_kw: str(tgt).startswith("feishu:"),
        ),
    )
    monkeypatch.setattr(
        reports_db,
        "is_channel_target_enabled",
        create_autospec(
            reports_db.is_channel_target_enabled,
            side_effect=lambda tgt, **_kw: str(tgt).startswith("feishu:"),
        ),
    )

    deny_elig = create_autospec(
        dispatch_mod.evaluate_user_notify_eligibility,
        return_value=(False, "toggle_off", []),
    )
    monkeypatch.setattr(dispatch_mod, "evaluate_user_notify_eligibility", deny_elig)

    res = await reports_db.submit_automation_report(
        user_id=owner,
        workspace_id=ws_id,
        thread_id=thread_id,
        run_id=run_id,
        automation_id=auto_id,
        execution_id=exec_id,
        report_run_id="daily-2026-12-04",
        material="yes",
        failure_text="SEC feed timed out.",
        conn=conn,
    )
    assert res["ok"] is True
    assert res["targets"] == [_OPS_FEISHU_GROUP]
    assert res["payload"]["failure_targets_source"] == "ops_settings"
    deny_elig.assert_not_awaited()

    async with conn.cursor() as cur:
        auth = await reports_db.authorize_saved_report_target(
            cur,
            conn,
            execution_id=exec_id,
            target=_OPS_FEISHU_GROUP,
        )
    assert auth["scope"] == "report"
    assert auth["allowed"] is True
    assert auth["ops_notify_source"] is True
    assert auth["target_kind"] == "group"
    assert auth["canonical_target_address"] == "feishu:oc_example_ops_group"
    deny_elig.assert_not_awaited()

    # Round 3 #3: Claim delivers strictly by the enqueued target_snapshot —
    # clearing global ops settings or failing to decrypt them after enqueue does NOT drop it.
    db.ops_targets = []
    async with conn.cursor() as cur:
        still_allowed = await reports_db.authorize_saved_report_target(
            cur,
            conn,
            execution_id=exec_id,
            target=_OPS_FEISHU_GROUP,
        )
    assert still_allowed["allowed"] is True
    assert still_allowed["ops_notify_source"] is True

    db.fail_ops_decrypt = True
    async with conn.cursor() as cur:
        allowed_under_err = await reports_db.authorize_saved_report_target(
            cur,
            conn,
            execution_id=exec_id,
            target=_OPS_FEISHU_GROUP,
        )
    assert allowed_under_err["allowed"] is True
    assert allowed_under_err["ops_notify_source"] is True


# ---------------------------------------------------------------------------
# 3. Fallback on unconfigured/read-error vs silence on explicit empty list & []
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_report_failure_fallback_on_unconfigured_or_decrypt_error_and_silence_on_explicit_empty(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "test-enc-key-report-ops-002")
    owner = "user-analyst-2"
    admin_uid = "user-primary-admin"
    admin_feishu_id = "ou_primary_admin_1"
    admin_feishu_dm = f"feishu:user:{admin_feishu_id}"
    auto_id = str(uuid4())
    ws_id = str(uuid4())
    thread_id = str(uuid4())
    run_id = str(uuid4())

    automation_follow_global = {
        "automation_id": auto_id,
        "user_id": owner,
        "workspace_id": ws_id,
        "name": "Market Digest",
        "metadata": {
            "report_profile": {
                "profile": "market-digest-am",
                "report_targets": [_REPORT_GROUP],
            }
        },
        "delivery_config": None,
        "scope": "personal",
        "notify_storage_mode": "user_prefs",
        "notify_enabled": True,
        "notify_routes": [_REPORT_GROUP],
    }

    monkeypatch.setattr(
        access_tiers_mod,
        "get_primary_admin_user_id",
        create_autospec(access_tiers_mod.get_primary_admin_user_id, return_value=admin_uid),
    )

    # Case A: Global setting unconfigured (configured=False) -> falls back to primary admin DM
    exec_unconf = str(uuid4())
    db_unconf = _InMemoryReportOpsDB(
        automation=automation_follow_global,
        execution={
            "automation_execution_id": exec_unconf,
            "automation_id": auto_id,
            "status": "running",
            "conversation_thread_id": thread_id,
            "conversation_response_id": run_id,
            "coverage_unit_id": None,
            "coverage_unit_version": None,
            "execution_delivery": None,
            "execution_delivery_result": None,
        },
        ops_targets=None,
    )
    db_unconf.bound_dms[(admin_uid, "feishu")] = admin_feishu_id
    conn_unconf = db_unconf.make_conn()
    res_unconf = await reports_db.submit_automation_report(
        user_id=owner,
        workspace_id=ws_id,
        thread_id=thread_id,
        run_id=run_id,
        automation_id=auto_id,
        execution_id=exec_unconf,
        report_run_id="unconf-fallback",
        material="yes",
        failure_text="Feed failed.",
        conn=conn_unconf,
    )
    assert res_unconf["ok"] is True
    assert res_unconf["targets"] == [admin_feishu_dm]
    assert res_unconf["payload"]["failure_targets_source"] == "ops_settings"

    # Case B: Decrypt failure reading global ops targets -> logs WARNING and falls back to primary admin DM
    exec_dec = str(uuid4())
    db_dec = _InMemoryReportOpsDB(
        automation=automation_follow_global,
        execution={
            "automation_execution_id": exec_dec,
            "automation_id": auto_id,
            "status": "running",
            "conversation_thread_id": thread_id,
            "conversation_response_id": run_id,
            "coverage_unit_id": None,
            "coverage_unit_version": None,
            "execution_delivery": None,
            "execution_delivery_result": None,
        },
        ops_targets=[_OPS_FEISHU_GROUP],
        fail_ops_decrypt=True,
    )
    db_dec.bound_dms[(admin_uid, "feishu")] = admin_feishu_id
    conn_dec = db_dec.make_conn()
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=reports_db.__name__):
        res_dec = await reports_db.submit_automation_report(
            user_id=owner,
            workspace_id=ws_id,
            thread_id=thread_id,
            run_id=run_id,
            automation_id=auto_id,
            execution_id=exec_dec,
            report_run_id="decrypt-fallback",
            material="yes",
            failure_text="Feed failed under bad key.",
            conn=conn_dec,
        )
    assert res_dec["ok"] is True
    assert res_dec["targets"] == [admin_feishu_dm]
    assert any(
        r.levelno >= logging.WARNING and "Failed to read global ops notify targets" in r.message
        for r in caplog.records
    )

    # Case C: Admin explicitly saved empty list (configured=True, targets=[]) -> silence + INFO log
    exec_cleared = str(uuid4())
    db_cleared = _InMemoryReportOpsDB(
        automation=automation_follow_global,
        execution={
            "automation_execution_id": exec_cleared,
            "automation_id": auto_id,
            "status": "running",
            "conversation_thread_id": thread_id,
            "conversation_response_id": run_id,
            "coverage_unit_id": None,
            "coverage_unit_version": None,
            "execution_delivery": None,
            "execution_delivery_result": None,
        },
        ops_targets=[],
    )
    db_cleared.bound_dms[(admin_uid, "feishu")] = admin_feishu_id
    conn_cleared = db_cleared.make_conn()
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=reports_db.__name__):
        res_cleared = await reports_db.submit_automation_report(
            user_id=owner,
            workspace_id=ws_id,
            thread_id=thread_id,
            run_id=run_id,
            automation_id=auto_id,
            execution_id=exec_cleared,
            report_run_id="explicit-clear-silent",
            material="yes",
            failure_text="Silenced by admin.",
            conn=conn_cleared,
        )
    assert res_cleared["ok"] is True
    assert res_cleared["quiet"] is True
    assert res_cleared["code"] == "no_failure_targets"
    assert db_cleared.deliveries == []
    assert any("report_failure_text_silenced" in r.message for r in caplog.records)

    # Case D (Decision #6): Explicit per-task failure_targets=[] on direct failure_text -> silent ok (NOT no_authorized_target!)
    exec_task_disabled = str(uuid4())
    automation_disabled = copy.deepcopy(automation_follow_global)
    automation_disabled["metadata"]["report_profile"]["failure_targets"] = []
    db_task_disabled = _InMemoryReportOpsDB(
        automation=automation_disabled,
        execution={
            "automation_execution_id": exec_task_disabled,
            "automation_id": auto_id,
            "status": "running",
            "conversation_thread_id": thread_id,
            "conversation_response_id": run_id,
            "coverage_unit_id": None,
            "coverage_unit_version": None,
            "execution_delivery": None,
            "execution_delivery_result": None,
        },
        ops_targets=[_OPS_FEISHU_GROUP],
    )
    conn_task_disabled = db_task_disabled.make_conn()
    res_task_disabled = await reports_db.submit_automation_report(
        user_id=owner,
        workspace_id=ws_id,
        thread_id=thread_id,
        run_id=run_id,
        automation_id=auto_id,
        execution_id=exec_task_disabled,
        report_run_id="task-empty-silent",
        material="yes",
        failure_text="Per-task failure alerts disabled.",
        conn=conn_task_disabled,
    )
    assert res_task_disabled["ok"] is True
    assert res_task_disabled["quiet"] is True
    assert res_task_disabled["code"] == "no_failure_targets"
    assert db_task_disabled.deliveries == []


# ---------------------------------------------------------------------------
# 4. Global Weixin target claims by ilink_user_id; per-task override enforces owner
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_global_ops_weixin_report_failure_claims_by_ilink_user_id_while_override_checks_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "test-enc-key-report-wx-003")
    analyst_owner = "user-analyst-wx"
    oncall_admin = "user-oncall-admin-wx"
    ilink_uid = "wx_oncall_ilink_42"
    wx_target = f"weixin:user:{ilink_uid}"
    wx_account_id = str(uuid4())

    auto_id = str(uuid4())
    exec_global = str(uuid4())
    ws_id = str(uuid4())
    thread_id = str(uuid4())
    run_id = str(uuid4())

    automation_global = {
        "automation_id": auto_id,
        "user_id": analyst_owner,
        "workspace_id": ws_id,
        "name": "Analyst Filing",
        "metadata": {
            "report_profile": {
                "profile": "daily-filing-alert",
                "report_targets": [_REPORT_GROUP],
            }
        },
        "delivery_config": None,
        "scope": "personal",
        "notify_storage_mode": "user_prefs",
        "notify_enabled": False,
        "notify_routes": [],
    }
    execution_global = {
        "automation_execution_id": exec_global,
        "automation_id": auto_id,
        "status": "running",
        "conversation_thread_id": thread_id,
        "conversation_response_id": run_id,
        "coverage_unit_id": None,
        "coverage_unit_version": None,
        "execution_delivery": None,
        "execution_delivery_result": None,
    }
    db = _InMemoryReportOpsDB(
        automation=automation_global,
        execution=execution_global,
        ops_targets=[wx_target],
    )
    # Only the on-call admin holds this active Weixin account — analyst_owner does NOT!
    db.weixin_accounts.append(
        {
            "account_id": wx_account_id,
            "user_id": oncall_admin,
            "ilink_bot_id": "wx_bot_ops",
            "bot_generation": 2,
            "ilink_user_id": ilink_uid,
            "status": "active",
        }
    )
    conn = db.make_conn()

    monkeypatch.setattr(
        access_tiers_mod,
        "check_team_member_status_live",
        create_autospec(access_tiers_mod.check_team_member_status_live, return_value="active"),
    )
    monkeypatch.setattr(
        access_tiers_mod,
        "get_user_tier",
        create_autospec(access_tiers_mod.get_user_tier, return_value="admin"),
    )
    monkeypatch.setattr(
        wx_db,
        "resolve_weixin_account_context_token_in_tx",
        create_autospec(
            wx_db.resolve_weixin_account_context_token_in_tx,
            return_value=("ctx-tok-report-ops-1", 3, False),
        ),
    )

    submit_res = await reports_db.submit_automation_report(
        user_id=analyst_owner,
        workspace_id=ws_id,
        thread_id=thread_id,
        run_id=run_id,
        automation_id=auto_id,
        execution_id=exec_global,
        report_run_id="wx-ops-global-1",
        material="yes",
        failure_text="Upstream feed unavailable.",
        conn=conn,
    )
    assert submit_res["ok"] is True
    assert submit_res["targets"] == [wx_target]

    dkey = dtn_db.build_data_task_item_delivery_key(
        run_id=exec_global,
        platform="weixin",
        recipient_id=ilink_uid,
        item_index=0,
    )
    claim_res = await dtn_db.authorize_and_claim_data_task_delivery(
        delivery_key=dkey,
        run_id=exec_global,
        target=wx_target,
        conn=conn,
    )
    assert claim_res["claim_status"] == "claimed"
    assert claim_res["weixin_account_id"] == wx_account_id
    assert claim_res["weixin_context_token"] == "ctx-tok-report-ops-1"

    # Per-task override with non-owner Weixin target STILL rejects (owner binding enforced)
    exec_override = str(uuid4())
    automation_override = copy.deepcopy(automation_global)
    automation_override["metadata"]["report_profile"]["failure_targets"] = [wx_target]
    db_ov = _InMemoryReportOpsDB(
        automation=automation_override,
        execution={**execution_global, "automation_execution_id": exec_override},
        ops_targets=[wx_target],
    )
    db_ov.weixin_accounts.append(
        {
            "account_id": wx_account_id,
            "user_id": oncall_admin,
            "ilink_bot_id": "wx_bot_ops",
            "bot_generation": 2,
            "ilink_user_id": ilink_uid,
            "status": "active",
        }
    )
    # Manually seed a saved override delivery row and try to claim without ops_notify_source
    db_ov.deliveries.append(
        {
            "delivery_id": str(uuid4()),
            "execution_id": exec_override,
            "automation_id": auto_id,
            "user_id": analyst_owner,
            "channel": "weixin",
            "target": wx_target,
            "status": "pending",
            "error_code": None,
            "attempt_count": 0,
            "payload_json": {
                "source": "automation_report",
                "version": 1,
                "profile": "daily-filing-alert",
                "report_run_id": "wx-override-1",
                "content_kind": "failure_text",
                "content_sha256": "deadbeef",
                "first_execution_id": exec_override,
                "owner_user_id": analyst_owner,
                "automation_id": auto_id,
                "target_snapshot": [wx_target],
                "expected_item_count": 1,
                "failure_text": "Override failure.",
            },
        }
    )
    conn_ov = db_ov.make_conn()
    monkeypatch.setattr(
        channel_gateway_db,
        "get_user_tier",
        create_autospec(channel_gateway_db.get_user_tier, return_value="internal"),
    )
    monkeypatch.setattr(
        dispatch_mod,
        "evaluate_user_notify_eligibility",
        create_autospec(
            dispatch_mod.evaluate_user_notify_eligibility,
            return_value=(True, None, [wx_target]),
        ),
    )
    dkey_ov = dtn_db.build_data_task_item_delivery_key(
        run_id=exec_override,
        platform="weixin",
        recipient_id=ilink_uid,
        item_index=0,
    )
    denied_ov = await dtn_db.authorize_and_claim_data_task_delivery(
        delivery_key=dkey_ov,
        run_id=exec_override,
        target=wx_target,
        conn=conn_ov,
    )
    assert denied_ov["claim_status"] == "denied"
    assert denied_ov["code"] == "target_revoked"


# ---------------------------------------------------------------------------
# 5. Explicit per-task override retains owner permission & group verification
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_per_task_failure_targets_override_retains_owner_authorization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = "user-analyst-3"
    auto_id = str(uuid4())
    exec_id = str(uuid4())
    ws_id = str(uuid4())
    thread_id = str(uuid4())
    run_id = str(uuid4())
    override_group = "feishu:chat:oc_example_team_alert"

    automation = {
        "automation_id": auto_id,
        "user_id": owner,
        "workspace_id": ws_id,
        "name": "Team Digest",
        "metadata": {
            "report_profile": {
                "profile": "market-digest-am",
                "report_targets": [_REPORT_GROUP],
                "failure_targets": [override_group],
            }
        },
        "delivery_config": None,
        "scope": "personal",
        "notify_storage_mode": "user_prefs",
        "notify_enabled": True,
        "notify_routes": [_REPORT_GROUP, override_group],
    }
    execution = {
        "automation_execution_id": exec_id,
        "automation_id": auto_id,
        "status": "running",
        "conversation_thread_id": thread_id,
        "conversation_response_id": run_id,
        "coverage_unit_id": None,
        "coverage_unit_version": None,
        "execution_delivery": None,
        "execution_delivery_result": None,
    }
    db = _InMemoryReportOpsDB(
        automation=automation,
        execution=execution,
        ops_targets=[_OPS_FEISHU_GROUP],
    )
    conn = db.make_conn()

    real_verify_group = channel_gateway_db._verify_group_target_deliverable
    monkeypatch.setattr(
        channel_gateway_db,
        "get_user_tier",
        create_autospec(channel_gateway_db.get_user_tier, return_value="internal"),
    )
    monkeypatch.setattr(
        channel_gateway_db,
        "_verify_group_target_deliverable",
        create_autospec(real_verify_group, return_value=(True, None, "Team Alert")),
    )
    monkeypatch.setattr(
        dispatch_mod,
        "evaluate_user_notify_eligibility",
        create_autospec(
            dispatch_mod.evaluate_user_notify_eligibility,
            return_value=(True, None, [_REPORT_GROUP, override_group]),
        ),
    )

    submit_res = await reports_db.submit_automation_report(
        user_id=owner,
        workspace_id=ws_id,
        thread_id=thread_id,
        run_id=run_id,
        automation_id=auto_id,
        execution_id=exec_id,
        report_run_id="override-2026-12-04",
        material="yes",
        cards=[_card()],
        conn=conn,
    )
    assert submit_res["ok"] is True
    assert submit_res["payload"]["failure_target_snapshot"] == [override_group]
    assert "failure_targets_source" not in submit_res["payload"]

    db.deliveries[0]["status"] = "failed"
    db.deliveries[0]["error_code"] = "attempts_exhausted"
    db.deliveries[0]["attempt_count"] = 3

    async def _noop_reconcile(*_args: Any, **_kwargs: Any) -> None:
        return None

    alert_res = await reports_db.ensure_report_failure_alert(
        exec_id,
        conn=conn,
        reconcile_row_fn=_noop_reconcile,
    )
    assert alert_res["ok"] is True
    assert alert_res["targets"] == [override_group]

    monkeypatch.setattr(
        channel_gateway_db,
        "_verify_group_target_deliverable",
        create_autospec(real_verify_group, return_value=(False, "not_authorized", None)),
    )
    async with conn.cursor() as cur:
        denied = await reports_db.authorize_saved_report_target(
            cur,
            conn,
            execution_id=exec_id,
            target=override_group,
        )
    assert denied["allowed"] is False
    assert denied["deny_code"] == "target_revoked"

    monkeypatch.setattr(
        channel_gateway_db,
        "_verify_group_target_deliverable",
        create_autospec(real_verify_group, return_value=(True, None, "Team Alert")),
    )
    async with conn.cursor() as cur:
        allowed = await reports_db.authorize_saved_report_target(
            cur,
            conn,
            execution_id=exec_id,
            target=override_group,
        )
    assert allowed["allowed"] is True
    assert allowed["ops_notify_source"] is False
    assert allowed["target_kind"] == "group"
    assert allowed["canonical_target_address"] == "feishu:oc_example_team_alert"


@pytest.mark.asyncio
async def test_precheck_report_profile_change_optional_vs_override_authorization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Omitting failure_targets omits the key from stored_profile; explicit group override requires HITL & auth."""
    actor = "user-internal-1"
    auto = {
        "automation_id": str(uuid4()),
        "user_id": actor,
        "name": "Filing Watch",
        "instruction": "按 skills/dalton-daily-filing-alert/SKILL.md 运行。",
        "metadata": {},
        "config_version": 1,
    }
    get_tier_fn = create_autospec(rd_svc.get_user_tier, return_value="internal")
    list_dm_fn = create_autospec(
        rd_svc.list_caller_dm_identities,
        return_value=[
            {
                "platform": "feishu",
                "platform_user_id": "ou_example_ops_user",
                "target": _OPS_FEISHU_DM,
                "supports_report_cards": True,
                "supports_text_targets": True,
                "supports_failure_targets": True,
            }
        ],
    )
    list_groups_fn = create_autospec(
        rd_svc.list_authorized_group_bindings,
        return_value=[
            {
                "platform": "feishu",
                "chat_address": "feishu:oc_example_ops_group",
                "target": _OPS_FEISHU_GROUP,
                "chat_name": "Ops Group",
                "workspace_id": None,
            }
        ],
    )
    verify_member_fn = create_autospec(feishu_membership.verify_feishu_chat_member, return_value=(True, None))
    get_open_id_fn = create_autospec(
        feishu_membership.get_feishu_open_id_for_user, return_value="ou_example_ops_user"
    )
    monkeypatch.setattr(feishu_membership, "verify_feishu_chat_member", verify_member_fn)
    monkeypatch.setattr(feishu_membership, "get_feishu_open_id_for_user", get_open_id_fn)

    res_omitted = await rd_svc.precheck_report_profile_change(
        actor,
        auto,
        {"profile": "daily-filing-alert", "report_targets": [_OPS_FEISHU_DM]},
        get_tier_fn=get_tier_fn,
        list_dm_identities_fn=list_dm_fn,
        list_group_bindings_fn=list_groups_fn,
    )
    assert res_omitted.failure_targets is None
    assert res_omitted.stored_profile == {
        "profile": "daily-filing-alert",
        "report_targets": [_OPS_FEISHU_DM],
    }
    assert res_omitted.needs_confirmation is False

    res_group = await rd_svc.precheck_report_profile_change(
        actor,
        auto,
        {
            "profile": "daily-filing-alert",
            "report_targets": [_OPS_FEISHU_DM],
            "failure_targets": [_OPS_FEISHU_GROUP],
        },
        get_tier_fn=get_tier_fn,
        list_dm_identities_fn=list_dm_fn,
        list_group_bindings_fn=list_groups_fn,
    )
    assert res_group.failure_targets == [_OPS_FEISHU_GROUP]
    assert res_group.stored_profile is not None
    assert res_group.stored_profile["failure_targets"] == [_OPS_FEISHU_GROUP]
    assert res_group.needs_confirmation is True
    assert res_group.group_targets == [_OPS_FEISHU_GROUP]
    verify_member_fn.assert_awaited_once_with("oc_example_ops_group", "ou_example_ops_user")


# ---------------------------------------------------------------------------
# 6. Round 3: real write([]) silence, capability-filtered fallback + warning,
#    overlapping report/alert target, and company automation Weixin holder uid
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_real_write_empty_ops_targets_silences_while_unconfigured_and_filtered_empty_fall_back_with_warning(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """R3 #1 & #2:
    - Real write_ops_notify_targets([]) persists [] -> read_ops_notify_targets returns configured=True, targets=() -> silence + INFO.
    - Never-configured -> WARNING + fallback to primary admin DM.
    - Non-empty global targets filtered empty by disabled channel capability -> WARNING + fallback to primary admin DM.
    """
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "test-enc-key-r3-12")
    owner = "user-analyst-r3"
    admin_uid = "user-admin-r3"
    admin_discord_id = "999888777666555444"
    admin_discord_dm = f"discord:user:{admin_discord_id}"
    auto_id = str(uuid4())
    ws_id = str(uuid4())
    thread_id = str(uuid4())
    run_id = str(uuid4())

    automation = {
        "automation_id": auto_id,
        "user_id": owner,
        "workspace_id": ws_id,
        "name": "R3 Digest",
        "metadata": {
            "report_profile": {
                "profile": "daily-filing-alert",
                "report_targets": [_REPORT_GROUP],
            }
        },
        "delivery_config": None,
        "scope": "personal",
        "notify_storage_mode": "user_prefs",
        "notify_enabled": False,
        "notify_routes": [],
    }
    monkeypatch.setattr(
        access_tiers_mod,
        "get_primary_admin_user_id",
        create_autospec(access_tiers_mod.get_primary_admin_user_id, return_value=admin_uid),
    )

    # 1. Never configured -> logs WARNING and falls back to primary admin DM
    exec_unconf = str(uuid4())
    db = _InMemoryReportOpsDB(
        automation=automation,
        execution={
            "automation_execution_id": exec_unconf,
            "automation_id": auto_id,
            "status": "running",
            "conversation_thread_id": thread_id,
            "conversation_response_id": run_id,
            "coverage_unit_id": None,
            "coverage_unit_version": None,
            "execution_delivery": None,
            "execution_delivery_result": None,
        },
        ops_targets=None,
    )
    db.bound_dms[(admin_uid, "discord")] = admin_discord_id
    conn = db.make_conn()

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=reports_db.__name__):
        res_unconf = await reports_db.submit_automation_report(
            user_id=owner,
            workspace_id=ws_id,
            thread_id=thread_id,
            run_id=run_id,
            automation_id=auto_id,
            execution_id=exec_unconf,
            report_run_id="r3-unconf",
            material="yes",
            failure_text="Feed timeout.",
            conn=conn,
        )
    assert res_unconf["ok"] is True
    assert res_unconf["targets"] == [admin_discord_dm]
    assert any(
        r.levelno >= logging.WARNING and "not configured" in r.message
        for r in caplog.records
    )

    # 2. Real write_ops_notify_targets([]) -> persists configured=True, targets=() -> silences with INFO
    write_res = await ops_mod.write_ops_notify_targets(
        [],
        expected_revision=0,
        actor_user_id=admin_uid,
        conn=conn,
        publish_change=False,
    )
    assert write_res.changed is True
    assert write_res.configured is True
    assert write_res.targets == ()
    snap_after_write = await ops_mod.read_ops_notify_targets(conn=conn)
    assert snap_after_write.configured is True
    assert snap_after_write.targets == ()

    exec_cleared = str(uuid4())
    db.execution["automation_execution_id"] = exec_cleared
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=reports_db.__name__):
        res_cleared = await reports_db.submit_automation_report(
            user_id=owner,
            workspace_id=ws_id,
            thread_id=thread_id,
            run_id=run_id,
            automation_id=auto_id,
            execution_id=exec_cleared,
            report_run_id="r3-real-write-empty",
            material="yes",
            failure_text="Silenced after real write [].",
            conn=conn,
        )
    assert res_cleared["ok"] is True
    assert res_cleared["quiet"] is True
    assert res_cleared["code"] == "no_failure_targets"
    assert any("report_failure_targets_silenced_ops_targets_empty" in r.message for r in caplog.records)

    # 3. Saved non-empty Feishu ops target, then Feishu capability disabled (Discord enabled) ->
    #    NOT silenced: logs WARNING and falls back to primary admin's Discord DM!
    db.ops_targets = [_OPS_FEISHU_GROUP]
    monkeypatch.setattr(
        reports_db,
        "is_channel_target_enabled",
        create_autospec(
            reports_db.is_channel_target_enabled,
            side_effect=lambda tgt, **_kw: str(tgt).startswith("discord:"),
        ),
    )
    from src.dalton.notify import failure_receipts as fr_mod

    monkeypatch.setattr(
        fr_mod,
        "is_channel_target_enabled",
        create_autospec(
            fr_mod.is_channel_target_enabled,
            side_effect=lambda tgt, **_kw: str(tgt).startswith("discord:"),
        ),
    )
    exec_filtered = str(uuid4())
    db.execution["automation_execution_id"] = exec_filtered
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=reports_db.__name__):
        res_filtered = await reports_db.submit_automation_report(
            user_id=owner,
            workspace_id=ws_id,
            thread_id=thread_id,
            run_id=run_id,
            automation_id=auto_id,
            execution_id=exec_filtered,
            report_run_id="r3-cap-filtered-empty",
            material="yes",
            failure_text="Feishu disabled fallback.",
            conn=conn,
        )
    assert res_filtered["ok"] is True
    assert res_filtered["targets"] == [admin_discord_dm]
    assert any(
        r.levelno >= logging.WARNING and "filtered out by disabled channel capabilities" in r.message
        for r in caplog.records
    )


@pytest.mark.asyncio
async def test_overlapping_report_and_failure_alert_target_still_creates_and_claims_failure_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3 #4: When the failure alert target equals a report delivery target, _ensure_report_failure_alert_locked
    still inserts a separate failure-alert row with a distinct key, and plan/claim/reconcile all succeed."""
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "test-enc-key-r3-overlap")
    owner = "user-analyst-overlap"
    auto_id = str(uuid4())
    exec_id = str(uuid4())
    ws_id = str(uuid4())
    thread_id = str(uuid4())
    run_id = str(uuid4())

    automation = {
        "automation_id": auto_id,
        "user_id": owner,
        "workspace_id": ws_id,
        "name": "Board Report",
        "metadata": {
            "report_profile": {
                "profile": "daily-filing-alert",
                "report_targets": [_OPS_FEISHU_GROUP],
            }
        },
        "delivery_config": None,
        "scope": "personal",
        "notify_storage_mode": "user_prefs",
        "notify_enabled": True,
        "notify_routes": [_OPS_FEISHU_GROUP],
    }
    execution = {
        "automation_execution_id": exec_id,
        "automation_id": auto_id,
        "status": "running",
        "conversation_thread_id": thread_id,
        "conversation_response_id": run_id,
        "coverage_unit_id": None,
        "coverage_unit_version": None,
        "execution_delivery": None,
        "execution_delivery_result": None,
    }
    # Global ops target is the SAME group as report_targets!
    db = _InMemoryReportOpsDB(
        automation=automation,
        execution=execution,
        ops_targets=[_OPS_FEISHU_GROUP],
    )
    conn = db.make_conn()

    monkeypatch.setattr(
        channel_gateway_db,
        "get_user_tier",
        create_autospec(channel_gateway_db.get_user_tier, return_value="internal"),
    )
    monkeypatch.setattr(
        channel_gateway_db,
        "_verify_group_target_deliverable",
        create_autospec(
            channel_gateway_db._verify_group_target_deliverable,
            return_value=(True, None, "Board Group"),
        ),
    )
    monkeypatch.setattr(
        dispatch_mod,
        "evaluate_user_notify_eligibility",
        create_autospec(
            dispatch_mod.evaluate_user_notify_eligibility,
            return_value=(True, None, [_OPS_FEISHU_GROUP]),
        ),
    )

    submit_res = await reports_db.submit_automation_report(
        user_id=owner,
        workspace_id=ws_id,
        thread_id=thread_id,
        run_id=run_id,
        automation_id=auto_id,
        execution_id=exec_id,
        report_run_id="overlap-2026-12-04",
        material="yes",
        cards=[_card()],
        conn=conn,
    )
    assert submit_res["ok"] is True
    assert len(db.deliveries) == 1
    assert db.deliveries[0]["channel"] == "feishu"
    assert db.deliveries[0]["target"] == _OPS_FEISHU_GROUP

    # Mark the report body row terminally failed AND seed a failed channel_deliveries item for the report body
    db.deliveries[0]["status"] = "failed"
    db.deliveries[0]["error_code"] = "attempts_exhausted"
    db.deliveries[0]["attempt_count"] = 3
    report_item_key = dtn_db.build_data_task_item_delivery_key(
        run_id=exec_id,
        platform="feishu",
        recipient_id="oc_example_ops_group",
        item_index=0,
    )
    db.channel_deliveries[report_item_key] = {
        "delivery_key": report_item_key,
        "user_id": owner,
        "run_id": exec_id,
        "status": "failed",
        "platform": "feishu",
        "target_address": "feishu:oc_example_ops_group",
    }

    async def _noop_reconcile(*_args: Any, **_kwargs: Any) -> None:
        return None

    alert_res = await reports_db.ensure_report_failure_alert(
        exec_id,
        conn=conn,
        reconcile_row_fn=_noop_reconcile,
    )
    assert alert_res["ok"] is True
    assert alert_res["code"] == "created"
    assert alert_res["created"] is True
    assert alert_res["targets"] == [_OPS_FEISHU_GROUP]
    assert len(db.deliveries) == 2

    alert_row = next(
        r for r in db.deliveries if r["payload_json"].get("source") == "automation_report_failure_alert"
    )
    assert alert_row["channel"] == "feishu:failure_alert"
    assert alert_row["target"] == _OPS_FEISHU_GROUP

    # Even if global ops settings later fail to read, snapshot-based plan + claim succeed!
    db.fail_ops_decrypt = True

    plan = await dtn_db.authorize_data_task_notification_plan(
        run_id=exec_id,
        target=_OPS_FEISHU_GROUP,
        conn=conn,
    )
    assert plan["authorized"] is True
    assert len(plan["items"]) == 1
    alert_dkey = plan["items"][0]["delivery_key"]
    assert ":failure_alert:item:0" in alert_dkey
    assert alert_dkey != report_item_key

    claim = await dtn_db.authorize_and_claim_data_task_delivery(
        delivery_key=alert_dkey,
        run_id=exec_id,
        target=_OPS_FEISHU_GROUP,
        conn=conn,
    )
    assert claim["claim_status"] == "claimed"

    # Reconciling the sent failure alert marks ONLY the alert outer row sent, keeping report body failed
    db.channel_deliveries[alert_dkey]["status"] = "sent"
    reconciled = await dtn_db.reconcile_single_data_task_delivery_row(
        alert_row,
        conn=conn,
        allow_retry_candidate_statuses=True,
    )
    assert reconciled is True
    assert db.deliveries[0]["status"] == "failed"
    assert alert_row["status"] == "sent"


@pytest.mark.asyncio
async def test_company_automation_global_weixin_claim_writes_holder_user_id_for_preflight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3 #7: For a company automation following global ops settings with a Weixin target,
    dalton_channel_deliveries.user_id must store the Weixin account owner's user_id (not
    the company system user) so gateway preflight team-roster checks pass."""
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "test-enc-key-r3-company-wx")
    company_sys_user = "dalton-company-system"
    oncall_member = "user-oncall-member-7"
    ilink_uid = "wx_oncall_company_7"
    wx_target = f"weixin:user:{ilink_uid}"
    wx_account_id = str(uuid4())

    auto_id = str(uuid4())
    exec_id = str(uuid4())
    ws_id = str(uuid4())
    thread_id = str(uuid4())
    run_id = str(uuid4())

    automation = {
        "automation_id": auto_id,
        "user_id": company_sys_user,
        "workspace_id": ws_id,
        "name": "Company Morning Digest",
        "metadata": {
            "report_profile": {
                "profile": "daily-filing-alert",
                "report_targets": [_REPORT_GROUP],
            }
        },
        "delivery_config": None,
        "scope": "company",
        "notify_storage_mode": "task_row",
        "notify_enabled": True,
        "notify_routes": [_REPORT_GROUP],
    }
    execution = {
        "automation_execution_id": exec_id,
        "automation_id": auto_id,
        "status": "running",
        "conversation_thread_id": thread_id,
        "conversation_response_id": run_id,
        "coverage_unit_id": None,
        "coverage_unit_version": None,
        "execution_delivery": None,
        "execution_delivery_result": None,
    }
    db = _InMemoryReportOpsDB(
        automation=automation,
        execution=execution,
        ops_targets=[wx_target],
    )
    db.weixin_accounts.append(
        {
            "account_id": wx_account_id,
            "user_id": oncall_member,
            "ilink_bot_id": "wx_bot_company",
            "bot_generation": 4,
            "ilink_user_id": ilink_uid,
            "status": "active",
        }
    )
    conn = db.make_conn()

    # Roster check returns 'removed' for company system user, 'active' for real on-call member
    async def _roster_check(uid: str, **_kw: Any) -> str:
        return "active" if uid == oncall_member else "removed"

    monkeypatch.setattr(
        access_tiers_mod,
        "check_team_member_status_live",
        create_autospec(access_tiers_mod.check_team_member_status_live, side_effect=_roster_check),
    )
    monkeypatch.setattr(
        access_tiers_mod,
        "get_user_tier",
        create_autospec(access_tiers_mod.get_user_tier, return_value="internal"),
    )
    monkeypatch.setattr(
        wx_db,
        "resolve_weixin_account_context_token_in_tx",
        create_autospec(
            wx_db.resolve_weixin_account_context_token_in_tx,
            return_value=("ctx-tok-company-wx-7", 2, False),
        ),
    )

    submit_res = await reports_db.submit_automation_report(
        user_id=company_sys_user,
        workspace_id=ws_id,
        thread_id=thread_id,
        run_id=run_id,
        automation_id=auto_id,
        execution_id=exec_id,
        report_run_id="company-wx-2026-12-04",
        material="yes",
        failure_text="Company feed failed.",
        conn=conn,
    )
    assert submit_res["ok"] is True
    assert submit_res["targets"] == [wx_target]

    dkey = dtn_db.build_data_task_item_delivery_key(
        run_id=exec_id,
        platform="weixin",
        recipient_id=ilink_uid,
        item_index=0,
    )
    claim = await dtn_db.authorize_and_claim_data_task_delivery(
        delivery_key=dkey,
        run_id=exec_id,
        target=wx_target,
        conn=conn,
    )
    assert claim["claim_status"] == "claimed"
    assert claim["weixin_account_id"] == wx_account_id
    # Critical R3 #7 assertion: dalton_channel_deliveries.user_id is oncall_member, NOT company_sys_user!
    assert db.channel_deliveries[dkey]["user_id"] == oncall_member

    # Re-authorizing plan and reconciling after sent both succeed without user_id conflict
    plan_again = await dtn_db.authorize_data_task_notification_plan(
        run_id=exec_id,
        target=wx_target,
        conn=conn,
    )
    assert plan_again["authorized"] is True
    db.channel_deliveries[dkey]["status"] = "sent"
    reconciled = await dtn_db.reconcile_single_data_task_delivery_row(
        db.deliveries[0],
        conn=conn,
        allow_retry_candidate_statuses=True,
    )
    assert reconciled is True
    assert db.deliveries[0]["status"] == "sent"

