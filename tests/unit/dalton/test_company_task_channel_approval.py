"""Unit tests for DM channel-button approval of company task writes (lane 518):
- DM L2 (10-min TTL) classification + server confirm_token passthrough vs group L3 web-only;
- Split verification: channel path uses common verification + live identity binding + admin
  role + verify_admin_account_standing without requiring a web login session;
- Rejection with clear error codes/messages on duplicate click, web vs button race, mutated
  args / tampered frozen_plan, non-initiator / unbound identity, non-admin / suspended account,
  and group chat;
- audit_history carries approved_via ("web" | "channel_button") across create/update/pause/resume/delete
  and exposes it via _parse_history_entry.

All test doubles use ``create_autospec``.
"""

from __future__ import annotations

import asyncio
import copy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec
from uuid import uuid4

from fastapi import HTTPException, Request
from harness.config.agent import CredentialSource
from langgraph.checkpoint.base import BaseCheckpointSaver, CheckpointTuple
import psycopg
import pytest

from src.dalton import channel_action_tokens as cat
from src.dalton import sharing as dalton_sharing
from src.dalton.auth import dispatch as dalton_dispatch
from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID
from src.dalton.database import company_automations as company_auto_db
from src.dalton.services import automation_recycle as recycle_svc
from src.dalton.services import automation_thread_model as auto_thread_model
from src.dalton.services import company_agent_writes as company_writes
from src.dalton.services import company_automations as company_auto_svc
from src.dalton.services import company_task_approval as approval
from src.dalton.services.company_task_approval import (
    COMPANY_TASK_WRITE_ACTION_TYPE,
    compute_company_task_confirm_token,
    verify_company_task_interrupt_resume_common,
    verify_company_task_web_session,
)
from src.dalton.tools import company_task_tools as tool_mod
from src.dalton.tools.company_task_tools import create_company_task_tools
from src.server.app.threads import messaging as messaging_mod
from src.server.database.conversation import threads_read
from src.server.dependencies import usage_limits as usage_limits_mod
from src.server.dependencies.principal import Principal
from src.server.dependencies.usage_limits import ChatAuthResult
from src.server.handlers import chat as chat_handlers
from src.server.handlers import checkpoint_handler
from src.server.handlers.checkpoint_handler import settle_resume_request
from src.server.models.chat import ChatRequest, HITLDecision, HITLResponse
from src.server.services import turn_runtime as turn_runtime_mod
from src.server.services.shared_workspaces.turn import TurnIdentity
from src.server.services.turn_runtime import TurnRoute
from tests.unit.dalton.test_channel_action_tokens import (
    _FakeCursorState,
    _InMemoryBatch3DB,
    _install_db,
)

ADMIN_ID = "user-admin-1"
OTHER_ID = "user-other-2"
ADMIN_OPEN_ID = "ou_admin_1"
OTHER_OPEN_ID = "ou_other_2"
AUTOMATION_ID = "22222222-2222-4222-8222-222222222222"
WORKSPACE_ID = "33333333-3333-4333-8333-333333333333"
TOOL_CALL_ID = "call-company-task-ch-1"
INTERRUPT_ID = "intr-company-task-ch-1"

# Capture unpatched callables once at import time so create_autospec never specs a mock.
_REAL_LOAD_LIVE = cat.load_live_pending_interrupts
_REAL_GET_USER_TIER = cat.get_user_tier
_REAL_GET_AUTH_MODE = approval.get_dalton_auth_mode
_REAL_VERIFY_STANDING = company_writes.verify_admin_account_standing
_REAL_VERIFY_WEB_SESSION = verify_company_task_web_session
_REAL_CHECK_WEB_SESSION = approval.check_verifiable_web_login_session
_REAL_HITL_CONFIRM = tool_mod.hitl_confirm
_REAL_UPDATE_COMPANY_AGENT = company_writes.update_company_agent_for_admin
_REAL_GET_THREAD_BRANCH = threads_read.get_thread_branch_read
_REAL_TURN_BASE_CP = checkpoint_handler.turn_base_checkpoint_id
_REAL_GET_CHECKPOINTER = checkpoint_handler.get_checkpointer
_REAL_RESOLVE_CP_RUN_ID = checkpoint_handler.resolve_checkpoint_resume_run_id
_REAL_GET_THREAD_AUTH_META = messaging_mod.get_thread_auth_meta
_REAL_IS_SERVICE_REQUEST = messaging_mod._is_service_request
_REAL_GET_SERVICE_TOKEN = messaging_mod._get_service_token
_REAL_REJECT_DUPLICATE = messaging_mod._reject_duplicate_request
_REAL_ASSERT_TRANSPORT = messaging_mod._assert_stream_transport_ready
_REAL_COMMAND_WS = messaging_mod._command_workspace
_REAL_RESOLVE_COLLEAGUE = dalton_sharing.resolve_colleague_turn_admission
_REAL_RESOLVE_TURN_CFG = auto_thread_model.resolve_turn_config_with_automation_inheritance
_REAL_ENFORCE_CREDIT = usage_limits_mod.enforce_credit_limit
_REAL_ASTREAM_WORKFLOW = chat_handlers.astream_agent_workflow
_REAL_TURN_ROUTE = turn_runtime_mod.turn_route
_REAL_TURN_IDENTITY_OF = TurnIdentity.of
_REAL_WRAP_LOCAL_SSE = dalton_dispatch.wrap_local_sse_stream


class _ClaimCursorState(_FakeCursorState):
    """Extends ``_FakeCursorState`` with ``resolve_channel_button_resume_claim`` SQL."""

    async def execute(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> None:
        norm = " ".join(sql.split()).upper()
        p = tuple(params) if params else ()
        if (
            "FROM DALTON_CHANNEL_INTERRUPT_RESUMES" in norm
            and "WHERE THREAD_ID = %S::UUID AND CLAIM_ID = %S::UUID" in norm
        ):
            self.db.sql_log.append(norm)
            self._one = None
            self._all = []
            self.rowcount = 0
            tid, cid = str(p[0]), str(p[1])
            for row in self.db.resumes.values():
                if str(row.get("thread_id")) == tid and str(row.get("claim_id")) == cid:
                    self._one = dict(row)
                    break
            return
        if (
            "UPDATE DALTON_CHANNEL_INTERRUPT_RESUMES" in norm
            and "SET LEASE_EXPIRES_AT = NOW() + (%S || ' SECONDS')::INTERVAL" in norm
            and "AND RESUME_STATUS = 'PENDING_DISPATCH'" in norm
        ):
            self.db.sql_log.append(norm)
            self._one = None
            self._all = []
            self.rowcount = 0
            secs, tid, rid, iid, cid = int(p[0]), str(p[1]), str(p[2]), str(p[3]), str(p[4])
            row = self.db.resumes.get((tid, rid, iid))
            if (
                row
                and str(row.get("claim_id")) == cid
                and str(row.get("resume_status")) == "pending_dispatch"
            ):
                row["lease_expires_at"] = self.db.now + timedelta(seconds=secs)
                self.rowcount = 1
            return
        await super().execute(sql, params)


class _CompanyTaskBatch3DB(_InMemoryBatch3DB):
    def cursor(self) -> Any:
        state = _ClaimCursorState(self)
        cur = create_autospec(psycopg.AsyncCursor, instance=True)

        async def _exec(sql: str, params: Any = ()) -> Any:
            await state.execute(sql, params)
            cur.rowcount = state.rowcount
            return cur

        async def _fetchone() -> Any:
            return await state.fetchone()

        async def _fetchall() -> Any:
            return await state.fetchall()

        cur.execute.side_effect = _exec
        cur.fetchone.side_effect = _fetchone
        cur.fetchall.side_effect = _fetchall
        cur.rowcount = 0
        return cur


def _make_request(
    headers: dict[str, str] | None = None,
    *,
    claim_state: dict[str, Any] | None = None,
) -> Request:
    raw = create_autospec(Request, instance=True)
    hdrs = dict(headers or {})
    raw.headers = hdrs
    raw.scope = {
        "headers": [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in hdrs.items()]
    }
    state = type("_State", (), {})()
    if claim_state is not None:
        state.dalton_channel_resume_claim = claim_state
    raw.state = state
    return raw


def _sample_snapshot(
    *,
    caller_user_id: str = ADMIN_ID,
    action: str = "update",
    consumed: bool = False,
) -> dict[str, Any]:
    frozen_plan: dict[str, Any] = {
        "tool_call_id": TOOL_CALL_ID,
        "caller_user_id": caller_user_id,
        "action": action,
        "automation_id": AUTOMATION_ID,
        "expected_config_version": 3,
        "updates": {"cron_expression": "0 9 * * 1-5"},
        "planned_workspace_name": None,
    }
    token = compute_company_task_confirm_token(frozen_plan)
    card_payload = {
        "name": "修改公司公共任务",
        "action": action,
        "automation_id": AUTOMATION_ID,
        "automation_name": "每日美股早报",
        "expected_config_version": 3,
        "args": {
            "任务名称": "每日美股早报",
            "基准版本": "v3",
            "Cron 表达式": "0 8 * * 1-5 -> 0 9 * * 1-5",
        },
        "description": "确认修改公司公共任务「每日美股早报」（基准版本 v3）。",
        "tool_call_id": TOOL_CALL_ID,
        "confirm_token": token,
    }
    return {
        "action_type": COMPANY_TASK_WRITE_ACTION_TYPE,
        "tool_call_id": TOOL_CALL_ID,
        "requires_confirmation": True,
        "no_op": False,
        "consumed": consumed,
        "confirm_token": token,
        "frozen_plan": frozen_plan,
        "card_payload": card_payload,
    }


def _pending_interrupt_and_cp(
    thread_id: str,
    snap: dict[str, Any],
    *,
    action_overrides: dict[str, Any] | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], CheckpointTuple]:
    action_req: dict[str, Any] = {
        "type": COMPANY_TASK_WRITE_ACTION_TYPE,
        **snap["card_payload"],
    }
    if action_overrides:
        action_req.update(action_overrides)
    rec = {
        "id": INTERRUPT_ID,
        "value": {"kind": "hitl_confirm", "action_requests": [action_req]},
    }
    intr = SimpleNamespace(id=INTERRUPT_ID, value=rec["value"])
    cp = CheckpointTuple(
        config={"configurable": {"thread_id": thread_id, "checkpoint_id": "cp-1"}},
        checkpoint={
            "v": 1,
            "id": "cp-1",
            "channel_values": {"approval_snapshots": {TOOL_CALL_ID: snap}},
        },
        metadata={"source": "loop", "run_id": "run-1"},
        parent_config=None,
        pending_writes=[("task-1", "__interrupt__", [intr])],
    )
    return {INTERRUPT_ID: rec}, {TOOL_CALL_ID: snap}, cp


def _setup_checkpoint_harness(monkeypatch: pytest.MonkeyPatch, cp: CheckpointTuple) -> None:
    branch = type("_Branch", (), {"run_horizon": 7})()
    monkeypatch.setattr(
        threads_read,
        "get_thread_branch_read",
        create_autospec(_REAL_GET_THREAD_BRANCH, return_value=branch),
    )
    monkeypatch.setattr(
        checkpoint_handler,
        "turn_base_checkpoint_id",
        create_autospec(_REAL_TURN_BASE_CP, return_value=None),
    )

    fake_cp = create_autospec(BaseCheckpointSaver, instance=True)
    fake_cp.aget_tuple.return_value = cp
    monkeypatch.setattr(
        checkpoint_handler,
        "get_checkpointer",
        create_autospec(_REAL_GET_CHECKPOINTER, return_value=fake_cp),
    )
    monkeypatch.setattr(
        checkpoint_handler,
        "resolve_checkpoint_resume_run_id",
        create_autospec(_REAL_RESOLVE_CP_RUN_ID, return_value="run-1"),
    )


def _setup_dm_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    snap: dict[str, Any] | None = None,
    user_tier: str = "admin",
    standing_side_effect: Any = None,
    bind_identity: bool = True,
    action_overrides: dict[str, Any] | None = None,
) -> tuple[_CompanyTaskBatch3DB, str, dict[str, Any], CheckpointTuple, Any]:
    db = _CompanyTaskBatch3DB()
    tid = str(uuid4())
    eff_snap = snap if snap is not None else _sample_snapshot()
    pending_by_id, snapshots, cp = _pending_interrupt_and_cp(
        tid, eff_snap, action_overrides=action_overrides
    )
    if bind_identity:
        db.identities[(ADMIN_ID, "feishu")] = {
            "user_id": ADMIN_ID,
            "platform": "feishu",
            "platform_user_id": ADMIN_OPEN_ID,
        }
    _install_db(
        monkeypatch,
        db,
        pending_interrupts=pending_by_id,
        approval_snapshots=snapshots,
        user_tier=user_tier,
    )
    monkeypatch.setattr(
        approval,
        "get_dalton_auth_mode",
        create_autospec(_REAL_GET_AUTH_MODE, return_value="local"),
    )
    monkeypatch.setattr(
        tool_mod,
        "get_dalton_auth_mode",
        create_autospec(_REAL_GET_AUTH_MODE, return_value="local"),
    )
    standing_spy = create_autospec(
        _REAL_VERIFY_STANDING,
        side_effect=standing_side_effect,
        return_value=None,
    )
    monkeypatch.setattr(company_writes, "verify_admin_account_standing", standing_spy)
    return db, tid, eff_snap, cp, standing_spy


async def _mint_and_bind(
    *,
    tid: str,
    run_id: str = "run-1",
    origin_chat_type: str = "dm",
    card_chat_type: str | None = None,
    card_delivery_address: str | None = None,
    origin_chat_address: str = f"feishu:user:{ADMIN_OPEN_ID}",
) -> dict[str, Any]:
    minted = await cat.mint_channel_action_token(
        platform="feishu",
        dalton_user_id=ADMIN_ID,
        initiator_platform_user_id=ADMIN_OPEN_ID,
        origin_chat_type=origin_chat_type,
        origin_chat_address=origin_chat_address,
        origin_scope_key=f"{origin_chat_type}:{ADMIN_OPEN_ID}",
        session_generation=1,
        thread_id=tid,
        run_id=run_id,
        interrupt_id=INTERRUPT_ID,
        interrupt_value={},
        card_chat_type=card_chat_type,
        card_delivery_address=card_delivery_address,
        gateway_epoch=1,
    )
    if minted.get("token"):
        await cat.bind_channel_action_card(
            approval_nonce=minted["token"],
            phase="confirm_bound",
            card_channel_id="oc_dm_1",
            card_message_id="om_card_1",
            gateway_epoch=1,
        )
    return minted


# ---------------------------------------------------------------------------
# 1. DM button approval end-to-end + audit_history approved_via
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dm_button_approval_succeeds_end_to_end_and_writes_approved_via_channel_button(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert COMPANY_TASK_WRITE_ACTION_TYPE in cat.NOTIFY_CONFIRM_TOKEN_ACTIONS
    db, tid, snap, cp, standing_spy = _setup_dm_env(monkeypatch)
    _setup_checkpoint_harness(monkeypatch, cp)

    minted = await _mint_and_bind(tid=tid)
    assert minted["risk_tier"] == "L2"
    assert minted["effective_tier"] == "L2"
    assert minted["action_type"] == COMPANY_TASK_WRITE_ACTION_TYPE
    assert minted["token"] is not None
    tok_row = db.tokens[cat.hash_approval_nonce(minted["token"])]
    assert tok_row["server_confirm_token"] == snap["confirm_token"]
    assert tok_row["expires_at"] == db.now + timedelta(minutes=10)

    consumed = await cat.consume_channel_action_token(
        approval_nonce=minted["token"],
        decision="approve",
        clicker_platform_user_id=ADMIN_OPEN_ID,
        platform="feishu",
        channel_id="oc_dm_1",
        message_id="om_card_1",
        gateway_epoch=1,
    )
    assert consumed["ok"] is True
    assert consumed["outcome"] == "claimed"
    assert standing_spy.await_count == 1
    assert (
        consumed["resume_payload"]["hitl_response"][INTERRUPT_ID]["decisions"][0]["confirm_token"]
        == snap["confirm_token"]
    )

    # Simulate gateway POST /messages with X-Channel-Resume-Claim-Id (NO web session!)
    raw_req = _make_request({"X-Channel-Resume-Claim-Id": consumed["claim_id"]})
    base_req = ChatRequest(
        messages=[],
        platform="feishu",
        request_key=consumed["request_key"],
    )
    resolved_req = await cat.resolve_channel_button_resume_claim(
        thread_id=tid,
        request=base_req,
        user_id=ADMIN_ID,
        raw_request=raw_req,
        service_token_verified=True,
    )
    # Verify web-session helper is NOT invoked on the channel button path
    web_sess_spy = create_autospec(_REAL_VERIFY_WEB_SESSION)
    monkeypatch.setattr(approval, "verify_company_task_web_session", web_sess_spy)

    settled = await settle_resume_request(
        tid,
        resolved_req,
        principal=Principal(user_id=ADMIN_ID, auth="service"),
        raw_request=raw_req,
        thread_meta={"user_id": ADMIN_ID, "workspace_owner_id": ADMIN_ID},
    )
    web_sess_spy.assert_not_called()
    assert standing_spy.await_count == 2
    assert settled.hitl_response is not None
    settled_entry = settled.hitl_response[INTERRUPT_ID]
    assert settled_entry.scope_changed is False
    assert settled_entry.approved_via == "channel_button"
    assert cp.checkpoint["channel_values"]["approval_snapshots"][TOOL_CALL_ID]["consumed"] is True

    # Tool execution reads approved_via="channel_button" and writes it into audit_history
    captured_history_ctx: list[str | None] = []
    captured_entries: list[dict[str, Any]] = []
    fake_updated_row = {
        "automation_id": AUTOMATION_ID,
        "user_id": COMPANY_SYSTEM_USER_ID,
        "scope": "company",
        "name": "每日美股早报",
        "trigger_type": "cron",
        "cron_expression": "0 9 * * 1-5",
        "timezone": "Asia/Shanghai",
        "instruction": "汇总隔夜重要公告",
        "workspace_id": WORKSPACE_ID,
        "status": "active",
        "config_version": 4,
        "active_version": 4,
        "notify_storage_mode": "task_row",
        "notify_enabled": True,
        "notify_routes": ["feishu:chat:oc_old_group"],
        "metadata": {},
        "audit_history": [],
    }

    async def _fake_update_company_agent(
        actor_user_id: str,
        automation_id: str,
        *,
        expected_config_version: int,
        **kwargs: Any,
    ) -> dict[str, Any]:
        ctx = company_auto_svc.get_current_history_context()
        captured_history_ctx.append(ctx.approved_via if ctx is not None else None)
        locked = {
            **fake_updated_row,
            "cron_expression": "0 8 * * 1-5",
            "config_version": 3,
            "active_version": 3,
            "audit_history": [
                {
                    "version": 3,
                    "prev_version": 2,
                    "restored_from_version": None,
                    "actor_user_id": ADMIN_ID,
                    "changed_at": "2026-11-20T00:00:00+00:00",
                    "action": "create",
                    "changes": {},
                    "snapshot": {
                        "name": "每日美股早报",
                        "trigger_type": "cron",
                        "cron_expression": "0 8 * * 1-5",
                        "desired_status": "active",
                    },
                }
            ],
        }
        hist_cols, is_noop = await company_auto_db.prepare_update_history_columns(
            locked,
            {"cron_expression": kwargs["cron_expression"]},
            actor_user_id=actor_user_id,
            action="update",
            expected_config_version=expected_config_version,
            pref_row={},
            changed_at_iso=datetime.now(UTC).isoformat(),
        )
        assert not is_noop
        captured_entries.append(hist_cols["audit_history"][-1])
        return {**fake_updated_row, **hist_cols}

    monkeypatch.setattr(
        tool_mod.writes,
        "update_company_agent_for_admin",
        create_autospec(
            _REAL_UPDATE_COMPANY_AGENT,
            side_effect=_fake_update_company_agent,
        ),
    )
    monkeypatch.setattr(
        tool_mod,
        "hitl_confirm",
        create_autospec(
            _REAL_HITL_CONFIRM,
            return_value=(True, settled_entry.model_dump()),
        ),
    )
    tool_fn = create_company_task_tools()[0]
    cmd = await tool_fn.coroutine(
        action="update",
        automation_id=AUTOMATION_ID,
        cron_expression="0 9 * * 1-5",
        tool_call_id=TOOL_CALL_ID,
        state={"approval_snapshots": {TOOL_CALL_ID: snap}},
        config={"configurable": {"user_id": ADMIN_ID}},
    )
    assert captured_history_ctx == ["channel_button"]
    assert captured_entries[-1]["approved_via"] == "channel_button"
    assert cmd.update["messages"][0].status != "error"


# ---------------------------------------------------------------------------
# 2. Duplicate click & consumed snapshot replay
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_duplicate_click_is_idempotent_and_consumed_snapshot_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _db, tid, snap, cp, _standing_spy = _setup_dm_env(monkeypatch)
    _setup_checkpoint_harness(monkeypatch, cp)
    minted = await _mint_and_bind(tid=tid)

    first = await cat.consume_channel_action_token(
        approval_nonce=minted["token"],
        decision="approve",
        clicker_platform_user_id=ADMIN_OPEN_ID,
        platform="feishu",
        channel_id="oc_dm_1",
        message_id="om_card_1",
        gateway_epoch=1,
    )
    assert first["outcome"] == "claimed"

    # Second click on the same button while resume is in progress -> idempotent replay, same claim_id
    second = await cat.consume_channel_action_token(
        approval_nonce=minted["token"],
        decision="approve",
        clicker_platform_user_id=ADMIN_OPEN_ID,
        platform="feishu",
        channel_id="oc_dm_1",
        message_id="om_card_1",
        gateway_epoch=1,
    )
    assert second["idempotent_replay"] is True
    assert second["outcome"] == "in_progress"
    assert second["claim_id"] == first["claim_id"]

    # Once snapshot is consumed, verify_company_task_interrupt_resume_common rejects with 409 scope_changed
    consumed_snap = {**snap, "consumed": True}
    with pytest.raises(HTTPException) as exc_consumed:
        verify_company_task_interrupt_resume_common(
            {"type": COMPANY_TASK_WRITE_ACTION_TYPE, **snap["card_payload"]},
            {"decisions": [{"type": "approve", "confirm_token": snap["confirm_token"]}]},
            snapshot=consumed_snap,
            caller_user_id=ADMIN_ID,
        )
    assert exc_consumed.value.status_code == 409
    assert exc_consumed.value.detail["code"] == "scope_changed"


# ---------------------------------------------------------------------------
# 3. Production web entry (_handle_send_message) vs channel button contention
# ---------------------------------------------------------------------------


def _setup_web_messaging_harness(
    monkeypatch: pytest.MonkeyPatch,
    *,
    tid: str,
    cp: CheckpointTuple,
    credit_side_effect: Any = None,
) -> dict[str, Any]:
    """Wire all pre-stream gates of ``messaging._handle_send_message`` with ``create_autospec``
    so the real ``claim_web_interrupt_resume_for_request`` runs after every pre-stream gate."""
    _setup_checkpoint_harness(monkeypatch, cp)
    monkeypatch.setattr(
        approval,
        "check_verifiable_web_login_session",
        create_autospec(_REAL_CHECK_WEB_SESSION, return_value=(True, None)),
    )
    monkeypatch.setattr(
        messaging_mod,
        "get_thread_auth_meta",
        create_autospec(
            _REAL_GET_THREAD_AUTH_META,
            return_value={
                "user_id": ADMIN_ID,
                "workspace_owner_id": ADMIN_ID,
                "workspace_id": WORKSPACE_ID,
            },
        ),
    )
    monkeypatch.setattr(
        messaging_mod,
        "_is_service_request",
        create_autospec(_REAL_IS_SERVICE_REQUEST, return_value=False),
    )
    monkeypatch.setattr(
        messaging_mod,
        "_get_service_token",
        create_autospec(_REAL_GET_SERVICE_TOKEN, return_value=None),
    )
    monkeypatch.setattr(
        messaging_mod,
        "_reject_duplicate_request",
        create_autospec(_REAL_REJECT_DUPLICATE, return_value=None),
    )
    monkeypatch.setattr(
        messaging_mod,
        "_assert_stream_transport_ready",
        create_autospec(_REAL_ASSERT_TRANSPORT, return_value=None),
    )
    monkeypatch.setattr(
        messaging_mod,
        "_command_workspace",
        create_autospec(_REAL_COMMAND_WS, return_value=None),
    )
    monkeypatch.setattr(messaging_mod.runtime, "agent_config", object(), raising=False)

    fake_ws = {"workspace_id": WORKSPACE_ID, "user_id": ADMIN_ID, "name": "Home"}
    monkeypatch.setattr(
        dalton_sharing,
        "resolve_colleague_turn_admission",
        create_autospec(_REAL_RESOLVE_COLLEAGUE, return_value=(fake_ws, "web", False)),
    )
    bound_route = create_autospec(TurnRoute, instance=True)
    bound_route.workspace_id = WORKSPACE_ID
    bound_route.owner_id = ADMIN_ID
    bound_route.role = "chief_of_staff"
    bound_route.bind.return_value = bound_route
    monkeypatch.setattr(
        turn_runtime_mod,
        "turn_route",
        create_autospec(_REAL_TURN_ROUTE, return_value=bound_route),
    )
    fake_identity = TurnIdentity(
        sender=ADMIN_ID,
        owner=ADMIN_ID,
        recorded_as=ADMIN_ID,
    )
    monkeypatch.setattr(
        TurnIdentity,
        "of",
        create_autospec(_REAL_TURN_IDENTITY_OF, return_value=fake_identity),
    )
    fake_cfg = SimpleNamespace(
        credential_source=CredentialSource.BYOK,
        llm=SimpleNamespace(name="test-model"),
        llm_client=None,
        runs_on=None,
    )
    monkeypatch.setattr(
        auto_thread_model,
        "resolve_turn_config_with_automation_inheritance",
        create_autospec(_REAL_RESOLVE_TURN_CFG, return_value=fake_cfg),
    )
    monkeypatch.setattr(
        usage_limits_mod,
        "enforce_credit_limit",
        create_autospec(
            _REAL_ENFORCE_CREDIT,
            side_effect=credit_side_effect,
            return_value=None,
        ),
    )

    state: dict[str, Any] = {"workflow_calls": []}

    def _capture_workflow(
        request: ChatRequest,
        thread_id: str,
        run_id: str,
        user_input: Any,
        user_id: str,
        route: Any,
        identity: Any,
        is_byok: bool,
        config: Any,
        dispatched: bool = False,
        from_server: bool = False,
        service_token_verified: bool = False,
        named_model: Any = None,
        run_metadata: Any = None,
        extra_configurable: Any = None,
        setup_over: Any = None,
        upload_preclaimed: bool = False,
    ) -> Any:
        state["workflow_calls"].append(
            {
                "request": request,
                "thread_id": thread_id,
                "run_id": run_id,
                "user_id": user_id,
            }
        )

        async def _empty_gen() -> Any:
            if False:
                yield ""

        return _empty_gen()

    workflow_spy = create_autospec(_REAL_ASTREAM_WORKFLOW, side_effect=_capture_workflow)
    monkeypatch.setattr(chat_handlers, "astream_agent_workflow", workflow_spy)
    state["workflow_spy"] = workflow_spy
    return state


@pytest.mark.asyncio
async def test_production_web_entry_wins_first_then_button_click_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, tid, snap, cp, _ = _setup_dm_env(monkeypatch)
    minted = await _mint_and_bind(tid=tid)
    state = _setup_web_messaging_harness(monkeypatch, tid=tid, cp=cp)

    web_req = ChatRequest(
        messages=[],
        hitl_response={
            INTERRUPT_ID: HITLResponse(
                decisions=[HITLDecision(type="approve", confirm_token=snap["confirm_token"])]
            )
        },
    )
    auth = ChatAuthResult(user_id=ADMIN_ID, is_byok=True, burst_slot_id=None)
    resp = await messaging_mod._handle_send_message(
        web_req,
        auth,
        tid,
        raw_request=_make_request(),
        principal=Principal(user_id=ADMIN_ID, auth="session"),
    )
    assert resp is not None
    assert len(state["workflow_calls"]) == 1
    claimed_req = state["workflow_calls"][0]["request"]
    assert claimed_req.hitl_response[INTERRUPT_ID].approved_via == "web"
    assert getattr(claimed_req, cat._REQUEST_CHANNEL_RESUME_CLAIM_ATTR)["settled_via"] == "web"
    assert db.resumes[(tid, "run-1", INTERRUPT_ID)]["settled_via"] == "web"

    # Late channel button click is rejected with 409 already_settled ("已在另一端处理")
    with pytest.raises(HTTPException) as exc_btn_loses:
        await cat.consume_channel_action_token(
            approval_nonce=minted["token"],
            decision="approve",
            clicker_platform_user_id=ADMIN_OPEN_ID,
            platform="feishu",
            channel_id="oc_dm_1",
            message_id="om_card_1",
            gateway_epoch=1,
        )
    assert exc_btn_loses.value.status_code == 409
    assert exc_btn_loses.value.detail["code"] == "already_settled"
    assert exc_btn_loses.value.detail["settled_via"] == "web"
    assert "已在另一端处理" in exc_btn_loses.value.detail["message"]


@pytest.mark.asyncio
async def test_button_rejects_first_then_production_web_approve_rejected_with_no_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _db, tid, snap, cp, _ = _setup_dm_env(monkeypatch)
    minted = await _mint_and_bind(tid=tid)
    state = _setup_web_messaging_harness(monkeypatch, tid=tid, cp=cp)

    # 1. Channel button rejects first (even before gateway dispatches /messages)
    btn_reject = await cat.consume_channel_action_token(
        approval_nonce=minted["token"],
        decision="reject",
        clicker_platform_user_id=ADMIN_OPEN_ID,
        platform="feishu",
        channel_id="oc_dm_1",
        message_id="om_card_1",
        gateway_epoch=1,
    )
    assert btn_reject["outcome"] == "claimed"

    # 2. Web attempts to approve via production _handle_send_message -> rejected 409, zero writes
    write_spy = create_autospec(_REAL_UPDATE_COMPANY_AGENT)
    monkeypatch.setattr(company_writes, "update_company_agent_for_admin", write_spy)
    web_req = ChatRequest(
        messages=[],
        hitl_response={
            INTERRUPT_ID: HITLResponse(
                decisions=[HITLDecision(type="approve", confirm_token=snap["confirm_token"])]
            )
        },
    )
    auth = ChatAuthResult(user_id=ADMIN_ID, is_byok=True, burst_slot_id=None)
    with pytest.raises(HTTPException) as exc_web_loses:
        await messaging_mod._handle_send_message(
            web_req,
            auth,
            tid,
            raw_request=_make_request(),
            principal=Principal(user_id=ADMIN_ID, auth="session"),
        )
    assert exc_web_loses.value.status_code == 409
    assert exc_web_loses.value.detail["code"] == "already_settled_in_channel"
    assert exc_web_loses.value.detail["settled_via"] == "channel_button"
    assert "已在另一端处理" in exc_web_loses.value.detail["message"]
    assert len(state["workflow_calls"]) == 0
    write_spy.assert_not_called()


@pytest.mark.asyncio
async def test_true_concurrent_web_and_button_gather_only_one_wins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Drive production web _handle_send_message and button consume concurrently via asyncio.gather
    synchronized at _after_preview_hook: exactly one wins START and the other gets 409."""
    db, tid, snap, cp, _ = _setup_dm_env(monkeypatch)
    minted = await _mint_and_bind(tid=tid)
    state = _setup_web_messaging_harness(monkeypatch, tid=tid, cp=cp)

    seen_ops: set[str] = set()
    both_entered = asyncio.Event()

    async def _barrier_after_preview(op: str) -> None:
        seen_ops.add(op)
        if {"claim_web", "consume"}.issubset(seen_ops):
            both_entered.set()
        await asyncio.wait_for(both_entered.wait(), timeout=2.0)

    monkeypatch.setattr(cat, "_after_preview_hook", _barrier_after_preview)

    web_req = ChatRequest(
        messages=[],
        hitl_response={
            INTERRUPT_ID: HITLResponse(
                decisions=[HITLDecision(type="approve", confirm_token=snap["confirm_token"])]
            )
        },
    )
    auth = ChatAuthResult(user_id=ADMIN_ID, is_byok=True, burst_slot_id=None)

    web_res, btn_res = await asyncio.gather(
        messaging_mod._handle_send_message(
            web_req,
            auth,
            tid,
            raw_request=_make_request(),
            principal=Principal(user_id=ADMIN_ID, auth="session"),
        ),
        cat.consume_channel_action_token(
            approval_nonce=minted["token"],
            decision="approve",
            clicker_platform_user_id=ADMIN_OPEN_ID,
            platform="feishu",
            channel_id="oc_dm_1",
            message_id="om_card_1",
            gateway_epoch=1,
        ),
        return_exceptions=True,
    )

    assert {"claim_web", "consume"}.issubset(seen_ops)
    web_won = not isinstance(web_res, BaseException)
    btn_won = not isinstance(btn_res, BaseException)
    assert web_won != btn_won, f"Expected exactly one winner, got web={web_res!r} btn={btn_res!r}"

    if web_won:
        assert len(state["workflow_calls"]) == 1
        assert isinstance(btn_res, HTTPException)
        assert btn_res.status_code == 409
        assert btn_res.detail["code"] == "already_settled"
        assert "已在另一端处理" in btn_res.detail["message"]
        assert db.resumes[(tid, "run-1", INTERRUPT_ID)]["settled_via"] == "web"
    else:
        assert len(state["workflow_calls"]) == 0
        assert isinstance(web_res, HTTPException)
        assert web_res.status_code == 409
        assert web_res.detail["code"] == "already_settled_in_channel"
        assert "已在另一端处理" in web_res.detail["message"]
        assert db.resumes[(tid, "run-1", INTERRUPT_ID)]["settled_via"] == "channel_button"


@pytest.mark.asyncio
async def test_pre_stream_gate_failure_never_claims_and_post_claim_abort_releases_for_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """(a) Credit-limit / workspace failure before claim never consumes the button token.
    (b) Failure after claim but before START releases the unadmitted claim & restores the button."""
    # (a) Credit check fails -> zero claim written, channel button remains clickable
    db, tid, snap, cp, _ = _setup_dm_env(monkeypatch)
    minted = await _mint_and_bind(tid=tid)
    _setup_web_messaging_harness(
        monkeypatch,
        tid=tid,
        cp=cp,
        credit_side_effect=HTTPException(status_code=402, detail="credit exhausted"),
    )
    web_req = ChatRequest(
        messages=[],
        hitl_response={
            INTERRUPT_ID: HITLResponse(
                decisions=[HITLDecision(type="approve", confirm_token=snap["confirm_token"])]
            )
        },
    )
    auth = ChatAuthResult(user_id=ADMIN_ID, is_byok=True, burst_slot_id=None)
    with pytest.raises(HTTPException) as exc_credit:
        await messaging_mod._handle_send_message(
            web_req,
            auth,
            tid,
            raw_request=_make_request(),
            principal=Principal(user_id=ADMIN_ID, auth="session"),
        )
    assert exc_credit.value.status_code == 402
    assert (tid, "run-1", INTERRUPT_ID) not in db.resumes
    tok_hash = cat.hash_approval_nonce(minted["token"])
    assert db.tokens[tok_hash]["consumed_at"] is None

    # (b) Web passes all gates & acquires claim, then aborts before START -> claim released & button restored
    monkeypatch.setattr(
        usage_limits_mod,
        "enforce_credit_limit",
        create_autospec(_REAL_ENFORCE_CREDIT, return_value=None),
    )
    # Reset snapshot consumed flag on in-memory test checkpoint (Postgres deserializes a fresh copy per request)
    cp.checkpoint["channel_values"]["approval_snapshots"][TOOL_CALL_ID] = copy.deepcopy(snap)

    claimed_holder: list[ChatRequest] = []
    orig_make_cleanup = dalton_dispatch.make_prestart_chat_cleanup
    cleanup_callbacks: list[Any] = []

    def _spy_make_cleanup(
        *,
        user_id: str,
        upload_claim_key: str | None,
        request_key: str | None,
        additional_context: Any,
        release_slot: Any = None,
        request: Any = None,
    ) -> Any:
        if request is not None:
            claimed_holder.append(request)
        cb = orig_make_cleanup(
            user_id=user_id,
            upload_claim_key=upload_claim_key,
            request_key=request_key,
            additional_context=additional_context,
            release_slot=release_slot,
            request=request,
        )
        cleanup_callbacks.append(cb)
        return cb

    monkeypatch.setattr(
        dalton_dispatch,
        "make_prestart_chat_cleanup",
        create_autospec(orig_make_cleanup, side_effect=_spy_make_cleanup),
    )
    await messaging_mod._handle_send_message(
        web_req,
        auth,
        tid,
        raw_request=_make_request(),
        principal=Principal(user_id=ADMIN_ID, auth="session"),
    )
    assert (tid, "run-1", INTERRUPT_ID) in db.resumes
    assert db.tokens[tok_hash]["consumed_via"] == "web"
    assert len(cleanup_callbacks) == 1 and cleanup_callbacks[0] is not None

    # Simulate pre-START abort triggering the cleanup callback (which calls release_unadmitted_interrupt_claim)
    await cleanup_callbacks[0]()
    assert (tid, "run-1", INTERRUPT_ID) not in db.resumes
    assert db.tokens[tok_hash]["consumed_at"] is None
    assert db.tokens[tok_hash]["consumed_via"] is None

    # Channel button can now succeed cleanly after web pre-START failure!
    consumed_after_release = await cat.consume_channel_action_token(
        approval_nonce=minted["token"],
        decision="approve",
        clicker_platform_user_id=ADMIN_OPEN_ID,
        platform="feishu",
        channel_id="oc_dm_1",
        message_id="om_card_1",
        gateway_epoch=1,
    )
    assert consumed_after_release["ok"] is True
    assert consumed_after_release["outcome"] == "claimed"


# ---------------------------------------------------------------------------
# 4. Mutated args / tampered frozen_plan rejected
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mutated_args_and_tampered_frozen_plan_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _db, tid, snap, _cp, standing_spy = _setup_dm_env(monkeypatch)
    minted = await _mint_and_bind(tid=tid)

    # (a) Live action args changed after mint -> 409 scope_changed
    mutated_pending, mutated_snaps, _ = _pending_interrupt_and_cp(
        tid, snap, action_overrides={"description": "已被篡改的描述"}
    )
    monkeypatch.setattr(
        cat,
        "load_live_pending_interrupts",
        create_autospec(_REAL_LOAD_LIVE, return_value=(mutated_pending, mutated_snaps)),
    )
    with pytest.raises(HTTPException) as exc_args:
        await cat.consume_channel_action_token(
            approval_nonce=minted["token"],
            decision="approve",
            clicker_platform_user_id=ADMIN_OPEN_ID,
            platform="feishu",
            channel_id="oc_dm_1",
            message_id="om_card_1",
            gateway_epoch=1,
        )
    assert exc_args.value.status_code == 409
    assert exc_args.value.detail["code"] == "scope_changed"
    assert standing_spy.await_count == 0

    # (b) Snapshot frozen_plan tampered -> 403 confirm_token_mismatch
    tampered_snap = copy.deepcopy(snap)
    tampered_snap["frozen_plan"]["action"] = "delete"
    orig_pending, _, _ = _pending_interrupt_and_cp(tid, snap)
    monkeypatch.setattr(
        cat,
        "load_live_pending_interrupts",
        create_autospec(
            _REAL_LOAD_LIVE,
            return_value=(orig_pending, {TOOL_CALL_ID: tampered_snap}),
        ),
    )
    with pytest.raises(HTTPException) as exc_tamper:
        await cat.consume_channel_action_token(
            approval_nonce=minted["token"],
            decision="approve",
            clicker_platform_user_id=ADMIN_OPEN_ID,
            platform="feishu",
            channel_id="oc_dm_1",
            message_id="om_card_1",
            gateway_epoch=1,
        )
    assert exc_tamper.value.status_code == 403
    assert exc_tamper.value.detail["code"] == "confirm_token_mismatch"


# ---------------------------------------------------------------------------
# 5. Non-initiator & unbound Feishu identity rejected
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_non_initiator_and_unbound_identity_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, tid, _snap, _cp, standing_spy = _setup_dm_env(monkeypatch)
    minted = await _mint_and_bind(tid=tid)

    # Another user clicks the button -> 403 clicker_mismatch with Chinese prompt
    with pytest.raises(HTTPException) as exc_other:
        await cat.consume_channel_action_token(
            approval_nonce=minted["token"],
            decision="approve",
            clicker_platform_user_id=OTHER_OPEN_ID,
            platform="feishu",
            channel_id="oc_dm_1",
            message_id="om_card_1",
            gateway_epoch=1,
        )
    assert exc_other.value.status_code == 403
    assert exc_other.value.detail["code"] == "clicker_mismatch"
    assert "发起人本人" in exc_other.value.detail["message"]
    assert standing_spy.await_count == 0

    # Live binding in dalton_channel_identities revoked/changed -> 403 clicker_mismatch
    db.identities[(ADMIN_ID, "feishu")] = {
        "user_id": ADMIN_ID,
        "platform": "feishu",
        "platform_user_id": "ou_rebound_different",
    }
    with pytest.raises(HTTPException) as exc_unbound:
        await cat.consume_channel_action_token(
            approval_nonce=minted["token"],
            decision="approve",
            clicker_platform_user_id=ADMIN_OPEN_ID,
            platform="feishu",
            channel_id="oc_dm_1",
            message_id="om_card_1",
            gateway_epoch=1,
        )
    assert exc_unbound.value.status_code == 403
    assert exc_unbound.value.detail["code"] == "clicker_mismatch"
    assert standing_spy.await_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["approve", "reject"])
async def test_clicker_rebound_between_consume_and_resume_rejected(
    monkeypatch: pytest.MonkeyPatch,
    decision: str,
) -> None:
    db, tid, _snap, cp, _ = _setup_dm_env(monkeypatch, user_tier="admin")
    _setup_checkpoint_harness(monkeypatch, cp)
    minted = await _mint_and_bind(tid=tid)

    consumed = await cat.consume_channel_action_token(
        approval_nonce=minted["token"],
        decision=decision,
        clicker_platform_user_id=ADMIN_OPEN_ID,
        platform="feishu",
        channel_id="oc_dm_1",
        message_id="om_card_1",
        gateway_epoch=1,
    )
    raw_req = _make_request({"X-Channel-Resume-Claim-Id": consumed["claim_id"]})
    resolved = await cat.resolve_channel_button_resume_claim(
        thread_id=tid,
        request=ChatRequest(messages=[], platform="feishu", request_key=consumed["request_key"]),
        user_id=ADMIN_ID,
        raw_request=raw_req,
        service_token_verified=True,
    )
    assert (
        raw_req.state.dalton_channel_resume_claim["clicker_platform_user_id"]
        == ADMIN_OPEN_ID
    )

    # Initiator rebinds Feishu to a different open_id before /messages resume runs
    db.identities[(ADMIN_ID, "feishu")] = {
        "user_id": ADMIN_ID,
        "platform": "feishu",
        "platform_user_id": "ou_rebound_after_consume",
    }
    with pytest.raises(HTTPException) as exc_rebound:
        await settle_resume_request(
            tid,
            resolved,
            principal=Principal(user_id=ADMIN_ID, auth="service"),
            raw_request=raw_req,
            thread_meta={"user_id": ADMIN_ID, "workspace_owner_id": ADMIN_ID},
        )
    assert exc_rebound.value.status_code == 403
    assert exc_rebound.value.detail["code"] == "clicker_mismatch"
    assert "发起人本人" in exc_rebound.value.detail["message"]
    assert cp.checkpoint["channel_values"]["approval_snapshots"][TOOL_CALL_ID]["consumed"] is False


# ---------------------------------------------------------------------------
# 6. Non-admin & suspended account standing rejected
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_non_admin_rejected_at_consume(monkeypatch: pytest.MonkeyPatch) -> None:
    _db, tid, _snap, _cp, standing_spy = _setup_dm_env(monkeypatch, user_tier="internal")
    minted = await _mint_and_bind(tid=tid)
    with pytest.raises(HTTPException) as exc_demoted:
        await cat.consume_channel_action_token(
            approval_nonce=minted["token"],
            decision="approve",
            clicker_platform_user_id=ADMIN_OPEN_ID,
            platform="feishu",
            channel_id="oc_dm_1",
            message_id="om_card_1",
            gateway_epoch=1,
        )
    assert exc_demoted.value.status_code == 403
    assert exc_demoted.value.detail["code"] == "forbidden_admin_only"
    assert "仅管理员" in exc_demoted.value.detail["message"]
    assert standing_spy.await_count == 0


@pytest.mark.asyncio
async def test_suspended_account_standing_rejected_at_consume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    suspended_err = HTTPException(
        status_code=403,
        detail={
            "code": "forbidden_account_suspended",
            "message": "当前账号已被组织停用，无法修改公司公共任务",
        },
    )
    _db, tid, _snap, _cp, standing_spy = _setup_dm_env(
        monkeypatch, standing_side_effect=suspended_err
    )
    minted = await _mint_and_bind(tid=tid)
    with pytest.raises(HTTPException) as exc_susp:
        await cat.consume_channel_action_token(
            approval_nonce=minted["token"],
            decision="approve",
            clicker_platform_user_id=ADMIN_OPEN_ID,
            platform="feishu",
            channel_id="oc_dm_1",
            message_id="om_card_1",
            gateway_epoch=1,
        )
    assert exc_susp.value.status_code == 403
    assert exc_susp.value.detail["code"] == "forbidden_account_suspended"
    assert standing_spy.await_count == 1


@pytest.mark.asyncio
async def test_admin_demoted_between_consume_and_resume_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _db, tid, _snap, cp, _ = _setup_dm_env(monkeypatch, user_tier="admin")
    _setup_checkpoint_harness(monkeypatch, cp)
    minted = await _mint_and_bind(tid=tid)
    consumed = await cat.consume_channel_action_token(
        approval_nonce=minted["token"],
        decision="approve",
        clicker_platform_user_id=ADMIN_OPEN_ID,
        platform="feishu",
        channel_id="oc_dm_1",
        message_id="om_card_1",
        gateway_epoch=1,
    )
    raw_req = _make_request({"X-Channel-Resume-Claim-Id": consumed["claim_id"]})
    resolved = await cat.resolve_channel_button_resume_claim(
        thread_id=tid,
        request=ChatRequest(messages=[], platform="feishu", request_key=consumed["request_key"]),
        user_id=ADMIN_ID,
        raw_request=raw_req,
        service_token_verified=True,
    )
    # Admin demoted after consume, before /messages resume
    monkeypatch.setattr(
        cat,
        "get_user_tier",
        create_autospec(_REAL_GET_USER_TIER, return_value="internal"),
    )
    with pytest.raises(HTTPException) as exc_late_demote:
        await settle_resume_request(
            tid,
            resolved,
            principal=Principal(user_id=ADMIN_ID, auth="service"),
            raw_request=raw_req,
            thread_meta={"user_id": ADMIN_ID, "workspace_owner_id": ADMIN_ID},
        )
    assert exc_late_demote.value.status_code == 403
    assert exc_late_demote.value.detail["code"] == "forbidden_admin_only"


# ---------------------------------------------------------------------------
# 7. Group chat rejected (mint -> L3 web-only, consume -> 403 dm_only)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_group_chat_mint_returns_l3_web_only_and_consume_rejects_group_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, tid, _snap, _cp, standing_spy = _setup_dm_env(monkeypatch)
    minted_grp = await _mint_and_bind(
        tid=tid,
        origin_chat_type="group",
        origin_chat_address="feishu:chat:oc_grp_1",
    )
    assert minted_grp["risk_tier"] == "L3"
    assert minted_grp["effective_tier"] == "L3"
    assert minted_grp["reason"] == "dm_only"
    assert minted_grp["token"] is None

    # DM origin but group card delivery -> L3 web-only (button never delivered to group)
    minted_card_grp = await _mint_and_bind(
        tid=tid,
        origin_chat_type="dm",
        card_chat_type="group",
    )
    assert minted_card_grp["risk_tier"] == "L3"
    assert minted_card_grp["effective_tier"] == "L3"
    assert minted_card_grp["reason"] == "dm_only"
    assert minted_card_grp["token"] is None

    # DM origin, omitted card_chat_type, but actual card_delivery_address points to a group -> L3 web-only
    minted_addr_grp = await _mint_and_bind(
        tid=tid,
        origin_chat_type="dm",
        card_chat_type=None,
        card_delivery_address="feishu:chat:oc_grp_1",
    )
    assert minted_addr_grp["risk_tier"] == "L3"
    assert minted_addr_grp["effective_tier"] == "L3"
    assert minted_addr_grp["reason"] == "dm_only"
    assert minted_addr_grp["token"] is None

    # Unrecognized/unparseable delivery address -> fail closed to L3 web-only
    minted_addr_unknown = await _mint_and_bind(
        tid=tid,
        origin_chat_type="dm",
        card_chat_type=None,
        card_delivery_address="feishu:unknown_target",
    )
    assert minted_addr_unknown["risk_tier"] == "L3"
    assert minted_addr_unknown["reason"] == "dm_only"
    assert minted_addr_unknown["token"] is None

    # Defense-in-depth: even if a group token row existed, consume rejects with 403 dm_only
    minted_dm = await _mint_and_bind(tid=tid)
    tok_row = db.tokens[cat.hash_approval_nonce(minted_dm["token"])]
    tok_row["origin_chat_type"] = "dm"
    tok_row["card_chat_type"] = "group"

    with pytest.raises(HTTPException) as exc_card_grp:
        await cat.consume_channel_action_token(
            approval_nonce=minted_dm["token"],
            decision="approve",
            clicker_platform_user_id=ADMIN_OPEN_ID,
            platform="feishu",
            channel_id="oc_dm_1",
            message_id="om_card_1",
            gateway_epoch=1,
        )
    assert exc_card_grp.value.status_code == 403
    assert exc_card_grp.value.detail["code"] == "dm_only"

    tok_row["origin_chat_type"] = "group"
    tok_row["origin_chat_address"] = "feishu:chat:oc_grp_1"

    with pytest.raises(HTTPException) as exc_grp:
        await cat.consume_channel_action_token(
            approval_nonce=minted_dm["token"],
            decision="approve",
            clicker_platform_user_id=ADMIN_OPEN_ID,
            platform="feishu",
            channel_id="oc_dm_1",
            message_id="om_card_1",
            gateway_epoch=1,
        )
    assert exc_grp.value.status_code == 403
    assert exc_grp.value.detail["code"] == "dm_only"
    assert "私聊" in exc_grp.value.detail["message"]
    assert standing_spy.await_count == 0


# ---------------------------------------------------------------------------
# 8. audit_history approved_via across create, update, delete, and read API
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_audit_history_records_and_exposes_approved_via() -> None:
    base_row = {
        "automation_id": AUTOMATION_ID,
        "user_id": COMPANY_SYSTEM_USER_ID,
        "scope": "company",
        "name": "每日美股早报",
        "trigger_type": "cron",
        "cron_expression": "0 8 * * 1-5",
        "timezone": "Asia/Shanghai",
        "instruction": "汇总隔夜重要公告",
        "workspace_id": WORKSPACE_ID,
        "status": "active",
        "config_version": 1,
        "active_version": 1,
        "notify_storage_mode": "task_row",
        "notify_enabled": True,
        "notify_routes": [],
        "metadata": {},
    }
    now_iso = datetime.now(UTC).isoformat()

    # 1. Create with approved_via="channel_button"
    with company_auto_svc.automation_history_context(approved_via="channel_button"):
        create_cols = await company_auto_db.build_create_history_columns(
            base_row,
            actor_user_id=ADMIN_ID,
            pref_row={},
            changed_at_iso=now_iso,
        )
    v1_entry = create_cols["audit_history"][0]
    assert v1_entry["approved_via"] == "channel_button"

    # 2. Update with approved_via="web" (and nested context inheritance)
    locked_row = {**base_row, **create_cols}
    with company_auto_svc.automation_history_context(approved_via="web"):
        with company_auto_svc.automation_history_context(actor_user_id=ADMIN_ID, action="update"):
            update_cols, is_noop = await company_auto_db.prepare_update_history_columns(
                locked_row,
                {"cron_expression": "0 9 * * 1-5"},
                actor_user_id=ADMIN_ID,
                action="update",
                expected_config_version=1,
                pref_row={},
                changed_at_iso=now_iso,
            )
    assert not is_noop
    assert update_cols["audit_history"][-1]["approved_via"] == "web"

    # 3. Delete (_append_agent_history) with approved_via="channel_button"
    row_v2 = {**locked_row, **update_cols, "cron_expression": "0 9 * * 1-5"}
    with company_auto_svc.automation_history_context(approved_via="channel_button"):
        del_history, del_ver = await recycle_svc._append_agent_history(
            row_v2,
            action="delete",
            actor_user_id=ADMIN_ID,
            post_row={**row_v2, "status": "paused"},
            post_desired="active",
            post_once=None,
            post_notify=(True, []),
            pref_row={},
            restored_from_version=None,
            conn=None,
        )
    assert del_ver == 3
    assert del_history[-1]["approved_via"] == "channel_button"

    # 4. _parse_history_entry exposes valid approved_via and drops unknown values
    parsed_btn = company_auto_svc._parse_history_entry(del_history[-1])
    assert parsed_btn is not None
    assert parsed_btn.approved_via == "channel_button"

    parsed_web = company_auto_svc._parse_history_entry(update_cols["audit_history"][-1])
    assert parsed_web is not None
    assert parsed_web.approved_via == "web"

    parsed_bad = company_auto_svc._parse_history_entry(
        {**del_history[-1], "approved_via": "feishu_custom"}
    )
    assert parsed_bad is not None
    assert parsed_bad.approved_via is None
