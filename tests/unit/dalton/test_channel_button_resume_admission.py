"""Unit tests for channel button resume admission, real checkpoint parsing,
fork/blank-header guards, START rollback, and zero-overhead normal finalize.

All test doubles strictly use ``create_autospec`` against real types/functions.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import create_autospec
from uuid import uuid4

import psycopg
import pytest
from fastapi import HTTPException
from langgraph.checkpoint.base import BaseCheckpointSaver, CheckpointTuple
from langgraph.types import Interrupt
from starlette.datastructures import Headers, State
from starlette.requests import Request

from src.dalton import channel_action_tokens as cat
from src.server.database.runs import lifecycle as tl_db
from src.server.handlers.chat import admission_gate
from src.server.handlers.checkpoint_handler import _verify_web_confirm_resume
from src.server.models.chat import ChatRequest, HITLDecision, HITLResponse
from src.server.utils import checkpoint_helpers


def _make_autospec_request(
    headers: dict[str, str] | None = None,
    *,
    claim_state: dict[str, Any] | None = None,
) -> Request:
    req = create_autospec(Request, instance=True)
    req.headers = Headers(headers or {})
    state = State()
    if claim_state is not None:
        state.dalton_channel_resume_claim = claim_state
    req.state = state
    return req


def _make_autospec_conn(
    *,
    execute_handler: Any,
    tx_events: list[str] | None = None,
) -> tuple[psycopg.AsyncConnection, psycopg.AsyncCursor]:
    """Build ``create_autospec`` psycopg AsyncConnection + AsyncCursor doubles."""
    conn = create_autospec(psycopg.AsyncConnection, instance=True)
    cur = create_autospec(psycopg.AsyncCursor, instance=True)
    cur.rowcount = 0
    last_row: dict[str, Any] | None = None

    async def _execute(sql: str, params: Any = None, **kwargs: Any) -> Any:
        nonlocal last_row
        res_row, res_rowcount = execute_handler(sql, params, cur)
        last_row = res_row
        cur.rowcount = res_rowcount
        return cur

    async def _fetchone() -> Any:
        return last_row

    async def _fetchall() -> list[Any]:
        return [] if last_row is None else [last_row]

    cur.execute.side_effect = _execute
    cur.fetchone.side_effect = _fetchone
    cur.fetchall.side_effect = _fetchall

    @asynccontextmanager
    async def _cursor_cm(*args: Any, **kwargs: Any):
        yield cur

    @asynccontextmanager
    async def _tx_cm(*args: Any, **kwargs: Any):
        if tx_events is not None:
            tx_events.append("begin")
        try:
            yield None
        except BaseException:
            if tx_events is not None:
                tx_events.append("rollback")
            raise
        if tx_events is not None:
            tx_events.append("commit")

    conn.cursor.side_effect = _cursor_cm
    conn.transaction.side_effect = _tx_cm
    return conn, cur


def _patch_get_db_connection(monkeypatch: pytest.MonkeyPatch, conn: psycopg.AsyncConnection) -> None:
    @asynccontextmanager
    async def _gdc(existing_conn: Any = None):
        yield existing_conn if existing_conn is not None else conn

    gdc_mock = create_autospec(cat.get_db_connection, side_effect=_gdc)
    monkeypatch.setattr(cat, "get_db_connection", gdc_mock)


def _patch_has_capability(monkeypatch: pytest.MonkeyPatch, enabled: bool = True) -> None:
    def _cap(_cap_id: Any) -> bool:
        return enabled

    monkeypatch.setattr(cat, "has_capability", create_autospec(cat.has_capability, side_effect=_cap))


def _make_checkpointer_autospec(
    *,
    cp_tuple: CheckpointTuple | None = None,
    error: BaseException | None = None,
) -> BaseCheckpointSaver:
    saver = create_autospec(BaseCheckpointSaver, instance=True)

    async def _aget_tuple(config: Any) -> CheckpointTuple | None:
        if error is not None:
            raise error
        return cp_tuple

    saver.aget_tuple.side_effect = _aget_tuple
    return saver


# ---------------------------------------------------------------------------
# 1. Real checkpoint tuple parsing via `load_live_pending_interrupts` + `mint` + `consume`
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_load_live_pending_interrupts_parses_real_checkpoint_tuple_pending_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real `load_live_pending_interrupts` passes `cp_tuple.pending_writes` to real `interrupt_records()`."""
    tid = str(uuid4())
    tc_id = "tc-cloud-1"
    snap = {"action": "create_workspace", "computer_is_own_machine": False}
    intr = Interrupt(
        value={
            "kind": "hitl_confirm",
            "action_requests": [{"type": "create_workspace", "tool_call_id": tc_id}],
        },
        id="int-live-1",
    )
    cp_tuple = CheckpointTuple(
        config={"configurable": {"thread_id": tid, "checkpoint_id": "cp-1"}},
        checkpoint={"v": 1, "id": "cp-1", "channel_values": {"approval_snapshots": {tc_id: snap}}},
        metadata={"source": "loop"},
        parent_config=None,
        pending_writes=[("task-1", "__interrupt__", [intr])],
    )
    saver = _make_checkpointer_autospec(cp_tuple=cp_tuple)
    monkeypatch.setattr(
        checkpoint_helpers,
        "get_checkpointer",
        create_autospec(checkpoint_helpers.get_checkpointer, return_value=saver),
    )

    pending_by_id, snapshots = await cat.load_live_pending_interrupts(tid)

    assert set(pending_by_id.keys()) == {"int-live-1"}
    assert pending_by_id["int-live-1"]["value"]["kind"] == "hitl_confirm"
    assert snapshots == {tc_id: snap}
    saver.aget_tuple.assert_awaited_once()


@pytest.mark.asyncio
async def test_mint_uses_real_checkpoint_parser_for_multi_empty_and_failed_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`mint_channel_action_token` runs real `load_live_pending_interrupts` + `interrupt_records()`.

    - 2 live interrupts -> L3 (web-only, token=None)
    - 0 live interrupts (empty checkpoint) -> L3 (never defaults to 1!)
    - checkpointer error -> L3 (never defaults to 1!)
    """
    tid = str(uuid4())
    uid = "user-alice"

    def _exec(sql: str, params: Any, _cur: Any) -> tuple[Any, int]:
        if "dalton_channel_identities" in sql:
            return {"platform_user_id": "ou_alice"}, 1
        return None, 1

    conn, _ = _make_autospec_conn(execute_handler=_exec)
    _patch_get_db_connection(monkeypatch, conn)
    _patch_has_capability(monkeypatch, True)
    monkeypatch.setattr(
        cat,
        "is_channel_interactive_actions_enabled",
        create_autospec(cat.is_channel_interactive_actions_enabled, return_value=True),
    )
    monkeypatch.setattr(
        cat,
        "get_user_tier",
        create_autospec(cat.get_user_tier, return_value="internal"),
    )
    monkeypatch.setattr(
        cat,
        "check_team_member_status_live",
        create_autospec(cat.check_team_member_status_live, return_value="active"),
    )
    monkeypatch.setattr(
        cat.wx_db,
        "verify_gateway_epoch_in_tx",
        create_autospec(cat.wx_db.verify_gateway_epoch_in_tx, return_value=None),
    )

    # Case A: 2 live interrupts in real CheckpointTuple -> L3
    two_intrs = [
        Interrupt(value={"kind": "hitl_confirm", "action_requests": [{"type": "delete_thread"}]}, id="int-1"),
        Interrupt(value={"kind": "hitl_confirm", "action_requests": [{"type": "delete_thread"}]}, id="int-2"),
    ]
    cp_two = CheckpointTuple(
        config={"configurable": {"thread_id": tid, "checkpoint_id": "cp-2"}},
        checkpoint={"v": 1, "id": "cp-2", "channel_values": {}},
        metadata={"source": "loop"},
        parent_config=None,
        pending_writes=[("task-1", "__interrupt__", two_intrs)],
    )
    get_cp_mock = create_autospec(
        checkpoint_helpers.get_checkpointer,
        return_value=_make_checkpointer_autospec(cp_tuple=cp_two),
    )
    monkeypatch.setattr(checkpoint_helpers, "get_checkpointer", get_cp_mock)

    res_two = await cat.mint_channel_action_token(
        platform="feishu",
        dalton_user_id=uid,
        initiator_platform_user_id="ou_alice",
        origin_chat_type="dm",
        origin_chat_address="feishu:@me",
        origin_scope_key="dm:ou_alice",
        session_generation=1,
        thread_id=tid,
        run_id="run-1",
        interrupt_id="int-1",
        interrupt_value={"kind": "hitl_confirm", "action_requests": [{"type": "delete_thread"}]},
        gateway_epoch=1,
    )
    assert res_two["risk_tier"] == "L3"
    assert res_two["token"] is None

    # Case B: empty checkpoint (None) -> L3 (NEVER falls back to 1!)
    get_cp_mock.return_value = _make_checkpointer_autospec(cp_tuple=None)
    res_empty = await cat.mint_channel_action_token(
        platform="feishu",
        dalton_user_id=uid,
        initiator_platform_user_id="ou_alice",
        origin_chat_type="dm",
        origin_chat_address="feishu:@me",
        origin_scope_key="dm:ou_alice",
        session_generation=1,
        thread_id=tid,
        run_id="run-1",
        interrupt_id="int-1",
        interrupt_value={"kind": "hitl_confirm", "action_requests": [{"type": "delete_thread"}]},
        gateway_epoch=1,
    )
    assert res_empty["risk_tier"] == "L3"
    assert res_empty["token"] is None

    # Case C: checkpointer raises RuntimeError -> L3 (NEVER falls back to 1!)
    get_cp_mock.return_value = _make_checkpointer_autospec(
        error=RuntimeError("checkpoint DB down")
    )
    res_err = await cat.mint_channel_action_token(
        platform="feishu",
        dalton_user_id=uid,
        initiator_platform_user_id="ou_alice",
        origin_chat_type="dm",
        origin_chat_address="feishu:@me",
        origin_scope_key="dm:ou_alice",
        session_generation=1,
        thread_id=tid,
        run_id="run-1",
        interrupt_id="int-1",
        interrupt_value={"kind": "hitl_confirm", "action_requests": [{"type": "delete_thread"}]},
        gateway_epoch=1,
    )
    assert res_err["risk_tier"] == "L3"
    assert res_err["token"] is None


@pytest.mark.asyncio
async def test_mint_rejects_stale_interrupt_id_and_uses_live_checkpoint_record_and_labels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fix 2 & Fix 4: `mint` looks up requested `interrupt_id` in the live checkpoint tuple:
    - Stale `interrupt_id` not present in live checkpoint -> L3 (`interrupt_no_longer_pending`, token=None)
    - Live checkpoint record is authoritative (forged caller `interrupt_value` cannot downgrade L3 to L2)
    - Eligible L2 live interrupt returns backend-declared `action_labels` (`zh` & `en`)."""
    tid = str(uuid4())
    uid = "user-alice"

    def _exec(sql: str, params: Any, _cur: Any) -> tuple[Any, int]:
        if "dalton_channel_identities" in sql:
            return {"platform_user_id": "ou_alice"}, 1
        if "INSERT INTO dalton_channel_action_tokens" in sql:
            return {"expires_at": "2026-12-11T00:00:00Z"}, 1
        return None, 1

    conn, _ = _make_autospec_conn(execute_handler=_exec)
    _patch_get_db_connection(monkeypatch, conn)
    _patch_has_capability(monkeypatch, True)
    monkeypatch.setattr(
        cat,
        "is_channel_interactive_actions_enabled",
        create_autospec(cat.is_channel_interactive_actions_enabled, return_value=True),
    )
    monkeypatch.setattr(
        cat,
        "get_user_tier",
        create_autospec(cat.get_user_tier, return_value="internal"),
    )
    monkeypatch.setattr(
        cat,
        "check_team_member_status_live",
        create_autospec(cat.check_team_member_status_live, return_value="active"),
    )
    monkeypatch.setattr(
        cat.wx_db,
        "verify_gateway_epoch_in_tx",
        create_autospec(cat.wx_db.verify_gateway_epoch_in_tx, return_value=None),
    )
    monkeypatch.setattr(
        cat,
        "_acquire_hitl_resume_lock_in_tx",
        create_autospec(cat._acquire_hitl_resume_lock_in_tx, return_value=None),
    )

    # Checkpoint currently holds ONLY `int-B` (delete_thread)
    cp_live_b = CheckpointTuple(
        config={"configurable": {"thread_id": tid, "checkpoint_id": "cp-b"}},
        checkpoint={"v": 1, "id": "cp-b", "channel_values": {}},
        metadata={"source": "loop"},
        parent_config=None,
        pending_writes=[
            (
                "task-1",
                "__interrupt__",
                [
                    Interrupt(
                        value={
                            "kind": "hitl_confirm",
                            "action_requests": [{"type": "delete_thread", "thread_id": tid}],
                        },
                        id="int-B",
                    )
                ],
            )
        ],
    )
    get_cp_mock = create_autospec(
        checkpoint_helpers.get_checkpointer,
        return_value=_make_checkpointer_autospec(cp_tuple=cp_live_b),
    )
    monkeypatch.setattr(checkpoint_helpers, "get_checkpointer", get_cp_mock)

    # (a) Stale `int-A` requested while live checkpoint only has `int-B` -> L3, no token!
    res_stale = await cat.mint_channel_action_token(
        platform="feishu",
        dalton_user_id=uid,
        initiator_platform_user_id="ou_alice",
        origin_chat_type="dm",
        origin_chat_address="feishu:@me",
        origin_scope_key="dm:ou_alice",
        session_generation=1,
        thread_id=tid,
        run_id="run-old",
        interrupt_id="int-A",
        interrupt_value={"kind": "hitl_confirm", "action_requests": [{"type": "delete_thread"}]},
        gateway_epoch=1,
    )
    assert res_stale["risk_tier"] == "L3"
    assert res_stale["reason"] == "interrupt_no_longer_pending"
    assert res_stale["token"] is None

    # (b) Matching `int-B` mints L2 token and returns backend-declared bilingual `action_labels`
    res_live = await cat.mint_channel_action_token(
        platform="feishu",
        dalton_user_id=uid,
        initiator_platform_user_id="ou_alice",
        origin_chat_type="dm",
        origin_chat_address="feishu:@me",
        origin_scope_key="dm:ou_alice",
        session_generation=1,
        thread_id=tid,
        run_id="run-b",
        interrupt_id="int-B",
        interrupt_value={"kind": "hitl_confirm", "action_requests": [{"type": "order_approval"}]},
        gateway_epoch=1,
    )
    assert res_live["risk_tier"] == "L2"
    assert res_live["token"] is not None
    assert res_live["action_labels"] == {"zh": "删除对话", "en": "Delete Thread"}

    # (c) Live checkpoint has `order_approval` (L3) on `int-C`; caller passes forged `delete_thread` -> still L3!
    cp_live_c = CheckpointTuple(
        config={"configurable": {"thread_id": tid, "checkpoint_id": "cp-c"}},
        checkpoint={"v": 1, "id": "cp-c", "channel_values": {}},
        metadata={"source": "loop"},
        parent_config=None,
        pending_writes=[
            (
                "task-1",
                "__interrupt__",
                [
                    Interrupt(
                        value={"kind": "order_approval", "action_requests": [{"type": "place_order"}]},
                        id="int-C",
                    )
                ],
            )
        ],
    )
    get_cp_mock.return_value = _make_checkpointer_autospec(cp_tuple=cp_live_c)
    res_forged = await cat.mint_channel_action_token(
        platform="feishu",
        dalton_user_id=uid,
        initiator_platform_user_id="ou_alice",
        origin_chat_type="dm",
        origin_chat_address="feishu:@me",
        origin_scope_key="dm:ou_alice",
        session_generation=1,
        thread_id=tid,
        run_id="run-c",
        interrupt_id="int-C",
        interrupt_value={"kind": "hitl_confirm", "action_requests": [{"type": "delete_thread"}]},
        gateway_epoch=1,
    )
    assert res_forged["risk_tier"] == "L3"
    assert res_forged["token"] is None
    assert res_forged.get("action_labels") is None  # no declared label: gateway shows generic copy

    # (d) Single backend label table: company task write declared; order / unknown -> None (generic copy)
    assert cat.resolve_channel_action_display_labels("dalton_company_task_write") == {
        "zh": "管理公司公共任务",
        "en": "Manage Company Shared Task",
    }
    assert cat.resolve_channel_action_display_labels(
        "order_approval",
        {"kind": "order_approval", "action_requests": [{"name": "broker_unknown_tool"}]},
    ) is None
    assert cat.resolve_channel_action_display_labels("unknown_custom_action") is None


@pytest.mark.asyncio
async def test_consume_guides_to_web_when_checkpoint_read_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When real checkpointer fails during `consume`, backend returns structured 409 directing user to Web."""
    tid = str(uuid4())
    uid = "user-alice"
    nonce = "nonce_cp_err_123456"
    th = cat.hash_approval_nonce(nonce)
    tok_row = {
        "token_hash": th,
        "platform": "feishu",
        "token_role": "direct",
        "dalton_user_id": uid,
        "initiator_platform_user_id": "ou_alice",
        "origin_chat_type": "dm",
        "origin_chat_address": "feishu:@me",
        "origin_scope_key": "dm:ou_alice",
        "session_generation": 1,
        "thread_id": tid,
        "thread_id_text": tid,
        "run_id": "run-1",
        "interrupt_id": "int-1",
        "risk_tier": "L1",
        "action_type": "delete_thread",
        "args_sha256": "abc",
        "bind_status": "bound",
        "card_chat_type": "dm",
        "card_channel_id": "oc_dm_1",
        "card_message_id": "om_card_1",
        "consumed_at": None,
        "consumed_via": None,
        "late_patch_status": None,
        "expires_at": None,
        "is_expired": False,
        "prompt_summary": {},
        "server_confirm_token": None,
        "options_snapshot": None,
    }

    def _exec(sql: str, params: Any, _cur: Any) -> tuple[Any, int]:
        if "FROM dalton_channel_action_tokens" in sql:
            return dict(tok_row), 1
        if "FROM dalton_channel_interrupt_resumes" in sql:
            return None, 0
        if "FROM dalton_channel_identities" in sql:
            return {"platform_user_id": "ou_alice"}, 1
        if "FROM dalton_channel_session_generations" in sql:
            return {"generation": 1}, 1
        return None, 1

    conn, _ = _make_autospec_conn(execute_handler=_exec)
    _patch_get_db_connection(monkeypatch, conn)
    _patch_has_capability(monkeypatch, True)
    monkeypatch.setattr(
        cat,
        "is_channel_interactive_actions_enabled",
        create_autospec(cat.is_channel_interactive_actions_enabled, return_value=True),
    )
    monkeypatch.setattr(
        cat,
        "get_user_tier",
        create_autospec(cat.get_user_tier, return_value="internal"),
    )
    monkeypatch.setattr(
        cat,
        "check_team_member_status_live",
        create_autospec(cat.check_team_member_status_live, return_value="active"),
    )
    monkeypatch.setattr(
        cat,
        "get_enabled_channel_platforms",
        create_autospec(cat.get_enabled_channel_platforms, return_value=("feishu",)),
    )
    monkeypatch.setattr(
        cat.wx_db,
        "verify_gateway_epoch_in_tx",
        create_autospec(cat.wx_db.verify_gateway_epoch_in_tx, return_value=None),
    )
    monkeypatch.setattr(
        cat,
        "_preview_interrupt_context",
        create_autospec(
            cat._preview_interrupt_context,
            return_value={
                "preview_claim_id": None,
                "inbound_keys": [],
                "weixin_account_ids": [],
            },
        ),
    )
    monkeypatch.setattr(
        checkpoint_helpers,
        "get_checkpointer",
        create_autospec(
            checkpoint_helpers.get_checkpointer,
            return_value=_make_checkpointer_autospec(error=RuntimeError("checkpoint unavailable")),
        ),
    )

    with pytest.raises(HTTPException) as exc:
        await cat.consume_channel_action_token(
            approval_nonce=nonce,
            decision="approve",
            clicker_platform_user_id="ou_alice",
            platform="feishu",
            channel_id="oc_dm_1",
            message_id="om_card_1",
            gateway_epoch=1,
        )
    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "checkpoint_unavailable"
    assert exc.value.detail["can_patch_terminal"] is False


# ---------------------------------------------------------------------------
# 2. Resume claim resolution: overwrite forged hitl_response, blank header 409, fork 409
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_claim_overwrites_forged_hitl_and_stashes_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tid = str(uuid4())
    claim_id = str(uuid4())
    req_key = str(uuid4())
    uid = "user-alice"
    row = {
        "thread_id": tid,
        "run_id": "run-orig-1",
        "interrupt_id": "int-1",
        "claim_id": claim_id,
        "request_key": req_key,
        "settled_via": "channel_button",
        "settled_by_user_id": uid,
        "platform": "feishu",
        "resume_status": "pending_dispatch",
        "resume_payload": {"hitl_response": {"int-1": {"decisions": [{"type": "reject"}]}}},
    }

    def _exec(sql: str, params: Any, _cur: Any) -> tuple[Any, int]:
        if "SELECT thread_id::text" in sql:
            return row, 1
        if "UPDATE dalton_channel_interrupt_resumes" in sql:
            return None, 1
        return None, 0

    conn, _ = _make_autospec_conn(execute_handler=_exec)
    _patch_get_db_connection(monkeypatch, conn)
    _patch_has_capability(monkeypatch, True)

    forged_req = ChatRequest(
        messages=[],
        platform="feishu",
        request_key=req_key,
        hitl_response={"int-1": HITLResponse(decisions=[HITLDecision(type="approve")])},
    )
    raw_req = _make_autospec_request({"X-Channel-Resume-Claim-Id": claim_id})

    updated_req = await cat.resolve_channel_button_resume_claim(
        thread_id=tid,
        request=forged_req,
        user_id=uid,
        raw_request=raw_req,
        service_token_verified=True,
    )

    claim_ctx = getattr(updated_req, cat._REQUEST_CHANNEL_RESUME_CLAIM_ATTR, None)
    assert claim_ctx is not None
    assert claim_ctx["claim_id"] == claim_id
    assert raw_req.state.dalton_channel_resume_claim == claim_ctx
    assert updated_req.hitl_response is not None
    assert updated_req.hitl_response["int-1"].decisions[0].type == "reject"


@pytest.mark.asyncio
async def test_resolve_claim_rejects_blank_header_fork_combo_and_mismatches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tid = str(uuid4())
    claim_id = str(uuid4())
    req_key = str(uuid4())
    _patch_has_capability(monkeypatch, True)

    # 1) Explicit blank header -> 409 interrupt_claim_mismatch (NOT treated as absent!)
    req_plain = ChatRequest(messages=[], platform="feishu", request_key=req_key)
    with pytest.raises(HTTPException) as exc_blank:
        await cat.resolve_channel_button_resume_claim(
            thread_id=tid,
            request=req_plain,
            user_id="user-alice",
            raw_request=_make_autospec_request({"X-Channel-Resume-Claim-Id": "   "}),
            service_token_verified=True,
        )
    assert exc_blank.value.status_code == 409
    assert exc_blank.value.detail["code"] == "interrupt_claim_mismatch"

    # 2) Claim header + fork_from_turn (even when body omits hitl_response) -> 409 interrupt_claim_mismatch
    req_fork = ChatRequest(
        messages=[],
        platform="feishu",
        request_key=req_key,
        fork_from_turn=0,
    )
    with pytest.raises(HTTPException) as exc_fork:
        await cat.resolve_channel_button_resume_claim(
            thread_id=tid,
            request=req_fork,
            user_id="user-alice",
            raw_request=_make_autospec_request({"X-Channel-Resume-Claim-Id": claim_id}),
            service_token_verified=True,
        )
    assert exc_fork.value.status_code == 409
    assert exc_fork.value.detail["code"] == "interrupt_claim_mismatch"

    # 3) Absent header -> passthrough unchanged
    same_req = await cat.resolve_channel_button_resume_claim(
        thread_id=tid,
        request=req_plain,
        user_id="user-alice",
        raw_request=_make_autospec_request({}),
        service_token_verified=True,
    )
    assert same_req is req_plain
    assert getattr(same_req, cat._REQUEST_CHANNEL_RESUME_CLAIM_ATTR, None) is None

    # 4) Service token not verified -> 409 interrupt_claim_mismatch
    with pytest.raises(HTTPException) as exc_unauth:
        await cat.resolve_channel_button_resume_claim(
            thread_id=tid,
            request=req_plain,
            user_id="user-alice",
            raw_request=_make_autospec_request({"X-Channel-Resume-Claim-Id": claim_id}),
            service_token_verified=False,
        )
    assert exc_unauth.value.status_code == 409
    assert exc_unauth.value.detail["code"] == "interrupt_claim_mismatch"


# ---------------------------------------------------------------------------
# 3. Guarded confirmation bypass reuses pre-verified claim (no env/DB re-check)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_verify_web_confirm_resume_uses_preverified_claim_and_keeps_403_without_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tid = str(uuid4())
    claim_id = str(uuid4())
    req_key = str(uuid4())
    uid = "user-alice"
    tc_id = "tc-cw-1"

    action_req = {
        "type": "create_workspace",
        "tool_call_id": tc_id,
        "computer_is_own_machine": False,
        "bootstrap_cloud_primary": True,
    }
    snap = {
        "action": "create_workspace",
        "computer_is_own_machine": False,
        "bootstrap_cloud_primary": True,
    }
    guarded_rec = {"id": "int-1", "value": {"kind": "hitl_confirm", "action_requests": [action_req]}}
    newest = CheckpointTuple(
        config={"configurable": {"thread_id": tid, "checkpoint_id": "cp-1"}},
        checkpoint={"v": 1, "id": "cp-1", "channel_values": {"approval_snapshots": {tc_id: snap}}},
        metadata={"source": "loop"},
        parent_config=None,
        pending_writes=[],
    )
    req = ChatRequest(
        messages=[],
        platform="feishu",
        request_key=req_key,
        hitl_response={"int-1": HITLResponse(decisions=[HITLDecision(type="approve")])},
    )
    claim_ctx = {
        "thread_id": tid,
        "run_id": "run-orig-1",
        "interrupt_id": "int-1",
        "claim_id": claim_id,
        "request_key": req_key,
        "platform": "feishu",
        "settled_via": "channel_button",
        "settled_by_user_id": uid,
    }

    # Ensure verify_channel_button_confirm_resume does NOT query dalton_channel_interrupt_resumes again!
    get_db_spy = create_autospec(cat.get_db_connection)
    monkeypatch.setattr(cat, "get_db_connection", get_db_spy)
    monkeypatch.setattr(
        cat,
        "is_verified_managed_cloud_create_workspace",
        create_autospec(cat.is_verified_managed_cloud_create_workspace, return_value=True),
    )

    # (a) Pre-verified claim on raw_request.state -> passes cleanly without DB re-query
    res = await _verify_web_confirm_resume(
        thread_id=tid,
        request=req,
        newest=newest,
        pending_by_id={"int-1": guarded_rec},
        guarded_by_id={"int-1": guarded_rec},
        principal=None,
        raw_request=_make_autospec_request(
            {"X-Channel-Resume-Claim-Id": claim_id},
            claim_state=claim_ctx,
        ),
        thread_meta={"user_id": uid, "workspace_owner_id": uid},
    )
    assert res is None
    get_db_spy.assert_not_called()

    # (b) Header present WITHOUT pre-verified state -> fails closed with 409 interrupt_claim_mismatch
    with pytest.raises(HTTPException) as exc_no_state:
        await _verify_web_confirm_resume(
            thread_id=tid,
            request=req,
            newest=newest,
            pending_by_id={"int-1": guarded_rec},
            guarded_by_id={"int-1": guarded_rec},
            principal=None,
            raw_request=_make_autospec_request({"X-Channel-Resume-Claim-Id": claim_id}),
            thread_meta={"user_id": uid, "workspace_owner_id": uid},
        )
    assert exc_no_state.value.status_code == 409
    assert exc_no_state.value.detail["code"] == "interrupt_claim_mismatch"

    # (c) No claim header -> preserves original 403 web_session_required
    with pytest.raises(HTTPException) as exc_web:
        await _verify_web_confirm_resume(
            thread_id=tid,
            request=req,
            newest=newest,
            pending_by_id={"int-1": guarded_rec},
            guarded_by_id={"int-1": guarded_rec},
            principal=None,
            raw_request=_make_autospec_request({"X-Service-Token": "some-token"}),
            thread_meta={"user_id": uid, "workspace_owner_id": uid},
        )
    assert exc_web.value.status_code == 403
    assert exc_web.value.detail["code"] == "web_session_required"


# ---------------------------------------------------------------------------
# 4. Real START transaction (`tl_db.start_run`) rolls back on claim mismatch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_start_run_rolls_back_when_channel_resume_claim_lost_in_start_tx(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fix 6: Drives `bind_channel_resume_start` + real `tl_db.start_run`:
    - Normal request without claim returns `(run_metadata, home)` unchanged
    - Claimed request stamps metadata and composes `home.in_start`; when the claim row
      is lost/mismatched inside START, 409 `interrupt_claim_lost` is raised and START rolls back."""
    from src.server.services.home_placement import HomeTurnStart

    tid = str(uuid4())
    run_id = str(uuid4())
    claim_id = str(uuid4())
    req_key = str(uuid4())

    assert "interrupt_claim_lost" in admission_gate.ADMISSION_CONFLICT_CODES

    claim_ctx = {
        "thread_id": tid,
        "run_id": "run-orig-1",
        "interrupt_id": "int-1",
        "claim_id": claim_id,
        "request_key": req_key,
    }
    home_stub = create_autospec(HomeTurnStart, instance=True)
    home_stub.in_start.return_value = None

    # (a) Normal request without claim -> passthrough unchanged
    plain_req = ChatRequest(messages=[], request_key=req_key)
    plain_meta, plain_home = cat.bind_channel_resume_start(plain_req, None, home_stub)
    assert plain_meta is None
    assert plain_home is home_stub

    # (b) Claimed request -> stamps metadata & wraps home.in_start, rolling back on claim loss
    claimed_req = ChatRequest(messages=[], request_key=req_key)
    object.__setattr__(claimed_req, cat._REQUEST_CHANNEL_RESUME_CLAIM_ATTR, claim_ctx)
    run_meta, wrapped_home = cat.bind_channel_resume_start(claimed_req, {"origin": "test"}, home_stub)
    assert run_meta is not None
    assert run_meta[cat.CHANNEL_RESUME_CLAIM_META_KEY] == claim_ctx

    tx_events: list[str] = []

    def _exec(sql: str, params: Any, _cur: Any) -> tuple[Any, int]:
        if "INSERT INTO conversation_responses" in sql:
            return {"conversation_response_id": run_id, "turn_index": 1, "metadata": run_meta}, 1
        if "UPDATE conversation_threads" in sql:
            return {"title": "Test Thread"}, 1
        if "UPDATE dalton_channel_interrupt_resumes" in sql:
            # Simulate claim lost/superseded before START -> rowcount == 0
            return None, 0
        return None, 1

    conn, _ = _make_autospec_conn(execute_handler=_exec, tx_events=tx_events)
    monkeypatch.setattr(
        tl_db,
        "allocate_turn_index",
        create_autospec(tl_db.allocate_turn_index, return_value=1),
    )
    monkeypatch.setattr(
        tl_db,
        "land_fork_steers",
        create_autospec(tl_db.land_fork_steers, return_value=None),
    )

    before_commit = wrapped_home.in_start("user-alice", run_id, None)
    assert before_commit is not None

    with pytest.raises(HTTPException) as exc_lost:
        await tl_db.start_run(
            run_id=run_id,
            thread_id=tid,
            user_id="user-alice",
            request_key=req_key,
            metadata=run_meta,
            before_commit=before_commit,
            conn=conn,
        )
    assert exc_lost.value.status_code == 409
    assert exc_lost.value.detail["code"] == "interrupt_claim_lost"
    assert tx_events == ["begin", "rollback"]


# ---------------------------------------------------------------------------
# 5. Finalize hook does ZERO DB work for normal turns, stamps only claimed turns
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mark_channel_resume_consumed_skips_normal_turns_and_stamps_claimed_turns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_has_capability(monkeypatch, True)
    mark_spy = create_autospec(cat.mark_interrupt_resume_consumed_by_run, return_value=1)
    monkeypatch.setattr(cat, "mark_interrupt_resume_consumed_by_run", mark_spy)

    # Normal browser/service run (no channel_resume_claim in metadata) -> zero DB calls!
    res_normal = await cat.mark_channel_resume_consumed_if_needed(
        run_id="run-normal-1",
        run_row={"status": "completed", "metadata": {"agent_role": "analyst"}},
    )
    assert res_normal == 0
    mark_spy.assert_not_awaited()

    # Claimed run with error status -> skipped
    res_err = await cat.mark_channel_resume_consumed_if_needed(
        run_id="run-claimed-err",
        run_row={"status": "error", "metadata": {cat.CHANNEL_RESUME_CLAIM_META_KEY: {"claim_id": "c1"}}},
    )
    assert res_err == 0
    mark_spy.assert_not_awaited()

    # Claimed run with completed status -> stamps run_consumed_at!
    res_ok = await cat.mark_channel_resume_consumed_if_needed(
        run_id="run-claimed-ok",
        run_row={"status": "completed", "metadata": {cat.CHANNEL_RESUME_CLAIM_META_KEY: {"claim_id": "c1"}}},
    )
    assert res_ok == 1
    mark_spy.assert_awaited_once_with(admitted_run_id="run-claimed-ok")
