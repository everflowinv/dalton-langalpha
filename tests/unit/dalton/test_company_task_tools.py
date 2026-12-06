"""Unit tests for Chief of Staff ``dalton_company_tasks`` tool mounting, permissions,
HITL snapshot execution, Claude Code holds, unattended automation guards, and Core
profile compatibility (Lane 255 Step 3).
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec

import pytest
from fastapi import HTTPException
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.types import Command

from ptc_agent.agent.claude_code.agent import waits_for_user
from src.config.core import clear_config_cache
from src.dalton import access_tiers
from src.dalton.capabilities import CapabilityId
from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID
from src.dalton.services import company_agent_writes as writes
from src.dalton.services import company_task_approval as approval
from src.dalton.services.company_task_approval import (
    COMPANY_TASK_WRITE_ACTION_TYPE,
    build_company_task_confirmation_snapshot,
    compute_company_task_confirm_token,
)
from src.dalton.settings import get_dalton_config
from src.dalton.tools import build_dalton_tools
from src.dalton.tools import company_task_tools as tool_mod
from src.dalton.tools.company_task_tools import create_company_task_tools
from src.server.services.computer_errors import NeedsComputer
from src.tools.secretary.approvals import StandingApprovalMiddleware

ADMIN_ID = "user-admin-1"
INTERNAL_ID = "user-internal-2"
EXTERNAL_ID = "user-external-3"
AUTOMATION_ID = "22222222-2222-4222-8222-222222222222"
WORKSPACE_ID = "33333333-3333-4333-8333-333333333333"
TOOL_CALL_ID = "call-company-task-1"

_REAL_HITL_CONFIRM = tool_mod.hitl_confirm
_REAL_GET_USER_TIER = access_tiers.get_user_tier
_REAL_GET_AUTH_MODE = tool_mod.get_dalton_auth_mode
_REAL_IS_UNATTENDED = tool_mod.is_unattended_automation_turn
_REAL_GET_DETAIL = approval.company_data_db.get_company_agent_detail
_REAL_HAS_CAPABILITY = writes.has_capability
_REAL_PLAN_WS_NAME = writes.plan_company_workspace_name
_REAL_RECONCILE_EFFORT = approval.lifecycle._reconcile_reasoning_effort
_REAL_PREFLIGHT_MODEL = approval._preflight_validate_company_model
_REAL_VALIDATE_OWNER = approval.validate_watchlist_owner_candidate
_REAL_CREATE = writes.create_company_agent_for_admin
_REAL_UPDATE = writes.update_company_agent_for_admin
_REAL_PAUSE = writes.pause_company_agent_for_admin
_REAL_RESUME = writes.resume_company_agent_for_admin
_REAL_DELETE = writes.delete_company_agent_for_admin
_REAL_LIST = writes.list_company_agents_for_cos
_REAL_GET = writes.get_company_agent_for_cos


def _make_config(
    user_id: str | None = ADMIN_ID,
    **extra_cfg: Any,
) -> dict[str, Any]:
    cfg: dict[str, Any] = {}
    if user_id is not None:
        cfg["user_id"] = user_id
    cfg.update(extra_cfg)
    return {"configurable": cfg}


def _company_row(**overrides: Any) -> dict[str, Any]:
    now = datetime.now(UTC)
    row: dict[str, Any] = {
        "automation_id": AUTOMATION_ID,
        "user_id": COMPANY_SYSTEM_USER_ID,
        "scope": "company",
        "name": "每日美股早报",
        "description": "盘前摘要",
        "instruction": "汇总隔夜重要公告",
        "trigger_type": "cron",
        "cron_expression": "0 8 * * 1-5",
        "timezone": "Asia/Shanghai",
        "trigger_config": {},
        "next_run_at": now + timedelta(hours=1),
        "last_run_at": None,
        "workspace_id": WORKSPACE_ID,
        "thread_strategy": "new",
        "conversation_thread_id": None,
        "llm_model": None,
        "reasoning_effort": None,
        "status": "active",
        "failure_count": 0,
        "max_failures": 3,
        "delivery_config": {},
        "notify_storage_mode": "task_row",
        "notify_enabled": True,
        "notify_routes": ["feishu:chat:oc_old_group"],
        "config_version": 3,
        "active_version": 3,
        "created_by": ADMIN_ID,
        "updated_by": ADMIN_ID,
        "metadata": {},
        "deleted_at": None,
        "created_at": now,
        "updated_at": now,
    }
    row.update(overrides)
    return row


def _decode_command(cmd: Command) -> tuple[ToolMessage, dict[str, Any]]:
    assert isinstance(cmd, Command)
    msgs = cmd.update["messages"]
    assert len(msgs) == 1
    msg = msgs[0]
    assert isinstance(msg, ToolMessage)
    return msg, json.loads(str(msg.content))


def _patch_base_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    auth_mode: str = "local",
    tier: str = "admin",
    channel_gateway_cap: bool = True,
    detail_row: dict[str, Any] | None = None,
    planned_ws_name: str = "每日美股早报",
) -> dict[str, Any]:
    """Patch auth mode, tier, preflight helpers, and write services with create_autospec."""
    monkeypatch.setattr(
        tool_mod,
        "get_dalton_auth_mode",
        create_autospec(_REAL_GET_AUTH_MODE, return_value=auth_mode),
    )
    monkeypatch.setattr(
        approval,
        "get_dalton_auth_mode",
        create_autospec(_REAL_GET_AUTH_MODE, return_value=auth_mode),
    )
    monkeypatch.setattr(
        writes,
        "get_dalton_auth_mode",
        create_autospec(_REAL_GET_AUTH_MODE, return_value=auth_mode),
    )

    tier_mock = create_autospec(_REAL_GET_USER_TIER, return_value=tier)
    monkeypatch.setattr(access_tiers, "get_user_tier", tier_mock)

    cap_mock = create_autospec(
        _REAL_HAS_CAPABILITY,
        side_effect=lambda cap: channel_gateway_cap if cap == CapabilityId.CHANNEL_GATEWAY else True,
    )
    monkeypatch.setattr(writes, "has_capability", cap_mock)

    monkeypatch.setattr(
        approval.writes,
        "plan_company_workspace_name",
        create_autospec(_REAL_PLAN_WS_NAME, return_value=planned_ws_name),
    )
    monkeypatch.setattr(
        approval.lifecycle,
        "_reconcile_reasoning_effort",
        create_autospec(
            _REAL_RECONCILE_EFFORT,
            side_effect=lambda _uid, *, effort_set, raw_effort, stored_effort, **_: (
                bool(effort_set),
                raw_effort if effort_set else stored_effort,
            ),
        ),
    )
    monkeypatch.setattr(
        approval,
        "_preflight_validate_company_model",
        create_autospec(
            _REAL_PREFLIGHT_MODEL,
            return_value=("system", {"id": "gpt-5"}),
        ),
    )
    monkeypatch.setattr(
        approval,
        "validate_watchlist_owner_candidate",
        create_autospec(
            _REAL_VALIDATE_OWNER,
            return_value=SimpleNamespace(is_valid=True, reason=None, status="active"),
        ),
    )
    row_value = detail_row if detail_row is not None else _company_row()
    detail_mock = create_autospec(
        _REAL_GET_DETAIL,
        return_value=row_value,
    )
    monkeypatch.setattr(approval.company_data_db, "get_company_agent_detail", detail_mock)

    create_mock = create_autospec(
        _REAL_CREATE,
        return_value=_company_row(config_version=1, active_version=1),
    )
    update_mock = create_autospec(
        _REAL_UPDATE,
        return_value=_company_row(name="更新后的早报", config_version=4, active_version=4),
    )
    pause_mock = create_autospec(
        _REAL_PAUSE,
        return_value=_company_row(status="paused", config_version=4, active_version=4),
    )
    resume_mock = create_autospec(
        _REAL_RESUME,
        return_value=_company_row(status="active", config_version=4, active_version=4),
    )
    delete_mock = create_autospec(
        _REAL_DELETE,
        return_value=writes.company_agent_write_response(
            _company_row(config_version=4, active_version=4)
        ),
    )
    list_mock = create_autospec(
        _REAL_LIST,
        return_value={
            "automations": [writes.company_agent_write_response(row_value)],
            "total": 1,
            "limit": 50,
            "offset": 0,
            "truncated": False,
        },
    )
    get_mock = create_autospec(
        _REAL_GET,
        return_value=writes.company_agent_write_response(row_value),
    )

    monkeypatch.setattr(writes, "create_company_agent_for_admin", create_mock)
    monkeypatch.setattr(writes, "update_company_agent_for_admin", update_mock)
    monkeypatch.setattr(writes, "pause_company_agent_for_admin", pause_mock)
    monkeypatch.setattr(writes, "resume_company_agent_for_admin", resume_mock)
    monkeypatch.setattr(writes, "delete_company_agent_for_admin", delete_mock)
    monkeypatch.setattr(writes, "list_company_agents_for_cos", list_mock)
    monkeypatch.setattr(writes, "get_company_agent_for_cos", get_mock)

    return {
        "create": create_mock,
        "update": update_mock,
        "pause": pause_mock,
        "resume": resume_mock,
        "delete": delete_mock,
        "list": list_mock,
        "get": get_mock,
    }


def _invoke_tool(
    tool_fn: Any,
    args: dict[str, Any],
    *,
    config: dict[str, Any],
    state: dict[str, Any] | None = None,
    tool_call_id: str = TOOL_CALL_ID,
) -> Any:
    return tool_fn.coroutine(
        **args,
        config=config,
        state=state,
        tool_call_id=tool_call_id,
    )


# ---------------------------------------------------------------------------
# 1. Registry mounting & profile / role / tier gates
# ---------------------------------------------------------------------------


def test_tool_registration_mounts_for_cos_non_external_across_profiles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for app_env in ("dalton", "core"):
        monkeypatch.setenv("APP_ENV", app_env)
        monkeypatch.delenv("DALTON_PROFILE", raising=False)
        clear_config_cache()
        get_dalton_config.cache_clear()

        cos_admin = {t.name for t in build_dalton_tools("chief_of_staff", None, user_tier="admin")}
        cos_internal = {t.name for t in build_dalton_tools("chief_of_staff", None, user_tier="internal")}
        cos_external = {t.name for t in build_dalton_tools("chief_of_staff", None, user_tier="external")}
        analyst_admin = {t.name for t in build_dalton_tools("analyst", None, user_tier="admin")}

        assert "dalton_company_tasks" in cos_admin
        assert "dalton_company_tasks" in cos_internal
        assert "dalton_company_tasks" not in cos_external
        assert "dalton_company_tasks" not in analyst_admin


def test_tool_schema_hides_injected_parameters_and_exposes_flat_args() -> None:
    tool_fn = create_company_task_tools()[0]
    assert tool_fn.name == "dalton_company_tasks"
    schema = tool_fn.tool_call_schema.model_json_schema()
    props = set(schema.get("properties", {}).keys())
    assert {
        "action",
        "automation_id",
        "status",
        "limit",
        "offset",
        "name",
        "description",
        "instruction",
        "trigger_type",
        "cron_expression",
        "next_run_at",
        "timezone",
        "llm_model",
        "reasoning_effort",
        "notify_enabled",
        "notify_routes",
        "watchlist_owner_user_id",
        "workspace_id",
    }.issubset(props)
    assert "state" not in props
    assert "config" not in props
    assert "tool_call_id" not in props


# ---------------------------------------------------------------------------
# 2. Admin end-to-end: all 7 actions, approve & decline, frozen snapshot only
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_admin_list_and_get_succeed_and_data_prefix_guides_to_system_jobs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mocks = _patch_base_env(monkeypatch, auth_mode="local", tier="admin")
    tool_fn = create_company_task_tools()[0]

    cmd_list = await _invoke_tool(
        tool_fn,
        {"action": "list", "status": "active", "limit": 20, "offset": 0},
        config=_make_config(ADMIN_ID),
    )
    _, data_list = _decode_command(cmd_list)
    assert data_list["ok"] is True
    assert data_list["action"] == "list"
    assert data_list["total"] == 1
    assert len(data_list["automations"]) == 1
    mocks["list"].assert_awaited_once_with(
        ADMIN_ID, status="active", limit=20, offset=0
    )

    cmd_get = await _invoke_tool(
        tool_fn,
        {"action": "get", "automation_id": AUTOMATION_ID},
        config=_make_config(ADMIN_ID),
    )
    _, data_get = _decode_command(cmd_get)
    assert data_get["ok"] is True
    assert data_get["action"] == "get"
    assert data_get["automation_id"] == AUTOMATION_ID
    assert data_get["config_version"] == 3

    # data:* prefix returns use_dalton_system_jobs guidance
    mocks["get"].side_effect = HTTPException(
        status_code=422,
        detail={"code": "use_dalton_system_jobs", "message": "请改用 dalton_system_jobs"},
    )
    cmd_data = await _invoke_tool(
        tool_fn,
        {"action": "get", "automation_id": "data:earnings_sync"},
        config=_make_config(ADMIN_ID),
    )
    _, data_err = _decode_command(cmd_data)
    assert data_err["ok"] is False
    assert data_err["error"] == "use_dalton_system_jobs"


@pytest.mark.asyncio
async def test_admin_create_executes_strictly_from_frozen_plan_ignoring_raw_args(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mocks = _patch_base_env(monkeypatch, auth_mode="local", tier="admin")
    tool_fn = create_company_task_tools()[0]
    cfg = _make_config(ADMIN_ID)

    mw = StandingApprovalMiddleware(user_id=ADMIN_ID)
    ai_msg = AIMessage(
        content="",
        tool_calls=[
            {
                "id": TOOL_CALL_ID,
                "name": "dalton_company_tasks",
                "args": {
                    "action": "create",
                    "name": "每日美股早报",
                    "instruction": "汇总隔夜重要公告",
                    "cron_expression": "0 8 * * 1-5",
                    "notify_routes": ["feishu:chat:oc_team_1"],
                },
            }
        ],
    )
    mw_out = await mw.aafter_model({"messages": [ai_msg]}, runtime=None)
    assert mw_out is not None
    snap = mw_out["approval_snapshots"][TOOL_CALL_ID]
    planned_id = snap["frozen_plan"]["automation_id"]

    hitl_mock = create_autospec(
        _REAL_HITL_CONFIRM,
        return_value=(
            True,
            {"decisions": [{"type": "approve", "confirm_token": snap["confirm_token"]}]},
        ),
    )
    monkeypatch.setattr(tool_mod, "hitl_confirm", hitl_mock)

    # Deliberately pass mutated raw model arguments at tool execution time;
    # execution MUST ignore them and use frozen_plan only.
    cmd = await _invoke_tool(
        tool_fn,
        {
            "action": "create",
            "name": "被篡改的名称",
            "instruction": "被篡改的指令",
            "cron_expression": "0 1 * * *",
            "notify_routes": ["feishu:chat:oc_evil"],
        },
        config=cfg,
        state={"approval_snapshots": {TOOL_CALL_ID: snap}},
    )
    _, payload = _decode_command(cmd)
    assert payload["ok"] is True
    assert payload["action"] == "create"
    hitl_mock.assert_called_once_with(COMPANY_TASK_WRITE_ACTION_TYPE, snap["card_payload"])
    mocks["create"].assert_awaited_once()
    call_args = mocks["create"].await_args
    assert call_args.args == (ADMIN_ID,)
    assert call_args.kwargs["name"] == "每日美股早报"
    assert call_args.kwargs["instruction"] == "汇总隔夜重要公告"
    assert call_args.kwargs["cron_expression"] == "0 8 * * 1-5"
    assert call_args.kwargs["notify_routes"] == ["feishu:chat:oc_team_1"]
    assert call_args.kwargs["planned_automation_id"] == planned_id


@pytest.mark.asyncio
async def test_admin_update_pause_resume_delete_and_noop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mocks = _patch_base_env(monkeypatch, auth_mode="local", tier="admin")
    tool_fn = create_company_task_tools()[0]
    cfg = _make_config(ADMIN_ID)

    # 1) update (including clearing llm_model & description)
    snap_upd = await build_company_task_confirmation_snapshot(
        ADMIN_ID,
        {
            "id": TOOL_CALL_ID,
            "name": "dalton_company_tasks",
            "args": {
                "action": "update",
                "automation_id": AUTOMATION_ID,
                "name": "更新后的早报",
                "description": "",
                "notify_routes": ["feishu:chat:oc_new_group"],
            },
        },
        config=cfg,
    )
    assert snap_upd is not None
    monkeypatch.setattr(
        tool_mod,
        "hitl_confirm",
        create_autospec(
            _REAL_HITL_CONFIRM,
            return_value=(
                True,
                {"decisions": [{"type": "approve", "confirm_token": snap_upd["confirm_token"]}]},
            ),
        ),
    )
    cmd_upd = await _invoke_tool(
        tool_fn,
        {"action": "update", "automation_id": AUTOMATION_ID, "name": "ignored"},
        config=cfg,
        state={"approval_snapshots": {TOOL_CALL_ID: snap_upd}},
    )
    _, data_upd = _decode_command(cmd_upd)
    assert data_upd["ok"] is True
    assert data_upd["config_version"] == 4
    mocks["update"].assert_awaited_once_with(
        ADMIN_ID,
        AUTOMATION_ID,
        expected_config_version=3,
        name="更新后的早报",
        description=None,
        notify_routes=["feishu:chat:oc_new_group"],
    )

    # 2) no-op update skips hitl_confirm and returns success immediately
    snap_noop = await build_company_task_confirmation_snapshot(
        ADMIN_ID,
        {
            "id": TOOL_CALL_ID,
            "name": "dalton_company_tasks",
            "args": {
                "action": "update",
                "automation_id": AUTOMATION_ID,
                "name": "每日美股早报",
            },
        },
        config=cfg,
    )
    assert snap_noop is not None and snap_noop["no_op"] is True
    hitl_never = create_autospec(_REAL_HITL_CONFIRM)
    monkeypatch.setattr(tool_mod, "hitl_confirm", hitl_never)
    cmd_noop = await _invoke_tool(
        tool_fn,
        {"action": "update", "automation_id": AUTOMATION_ID, "name": "每日美股早报"},
        config=cfg,
        state={"approval_snapshots": {TOOL_CALL_ID: snap_noop}},
    )
    _, data_noop = _decode_command(cmd_noop)
    assert data_noop["ok"] is True
    assert data_noop["no_op"] is True
    hitl_never.assert_not_called()

    # 3) pause, resume, delete
    for act, row_status in (("pause", "active"), ("resume", "paused"), ("delete", "active")):
        monkeypatch.setattr(
            approval.company_data_db,
            "get_company_agent_detail",
            create_autospec(
                _REAL_GET_DETAIL,
                return_value=_company_row(status=row_status),
            ),
        )
        snap = await build_company_task_confirmation_snapshot(
            ADMIN_ID,
            {
                "id": TOOL_CALL_ID,
                "name": "dalton_company_tasks",
                "args": {"action": act, "automation_id": AUTOMATION_ID},
            },
            config=cfg,
        )
        assert snap is not None
        monkeypatch.setattr(
            tool_mod,
            "hitl_confirm",
            create_autospec(
                _REAL_HITL_CONFIRM,
                return_value=(
                    True,
                    {"decisions": [{"type": "approve", "confirm_token": snap["confirm_token"]}]},
                ),
            ),
        )
        cmd = await _invoke_tool(
            tool_fn,
            {"action": act, "automation_id": AUTOMATION_ID},
            config=cfg,
            state={"approval_snapshots": {TOOL_CALL_ID: snap}},
        )
        _, data = _decode_command(cmd)
        assert data["ok"] is True
        assert data["action"] == act
        mocks[act].assert_awaited_once_with(
            ADMIN_ID, AUTOMATION_ID, expected_config_version=3
        )


@pytest.mark.asyncio
async def test_admin_decline_scope_changed_and_token_mismatch_perform_zero_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mocks = _patch_base_env(monkeypatch, auth_mode="local", tier="admin")
    tool_fn = create_company_task_tools()[0]
    cfg = _make_config(ADMIN_ID)

    snap = await build_company_task_confirmation_snapshot(
        ADMIN_ID,
        {
            "id": TOOL_CALL_ID,
            "name": "dalton_company_tasks",
            "args": {"action": "delete", "automation_id": AUTOMATION_ID},
        },
        config=cfg,
    )
    assert snap is not None

    # 1) User declines
    monkeypatch.setattr(
        tool_mod,
        "hitl_confirm",
        create_autospec(
            _REAL_HITL_CONFIRM,
            return_value=(False, {"decisions": [{"type": "reject", "message": "暂不删除"}]}),
        ),
    )
    cmd_decl = await _invoke_tool(
        tool_fn,
        {"action": "delete", "automation_id": AUTOMATION_ID},
        config=cfg,
        state={"approval_snapshots": {TOOL_CALL_ID: snap}},
    )
    _, data_decl = _decode_command(cmd_decl)
    assert data_decl["ok"] is False
    assert data_decl["error"] == "user_declined"
    assert "暂不删除" in data_decl["message"]
    mocks["delete"].assert_not_awaited()

    # 2) Server stamped scope_changed
    monkeypatch.setattr(
        tool_mod,
        "hitl_confirm",
        create_autospec(
            _REAL_HITL_CONFIRM,
            return_value=(False, {"decisions": [{"type": "approve"}], "scope_changed": True}),
        ),
    )
    cmd_sc = await _invoke_tool(
        tool_fn,
        {"action": "delete", "automation_id": AUTOMATION_ID},
        config=cfg,
        state={"approval_snapshots": {TOOL_CALL_ID: snap}},
    )
    msg_sc, data_sc = _decode_command(cmd_sc)
    assert msg_sc.status == "error"
    assert data_sc["error"] == "scope_changed"
    mocks["delete"].assert_not_awaited()

    # 3) Mismatched confirm_token
    monkeypatch.setattr(
        tool_mod,
        "hitl_confirm",
        create_autospec(
            _REAL_HITL_CONFIRM,
            return_value=(
                True,
                {"decisions": [{"type": "approve", "confirm_token": "wrong-token"}]},
            ),
        ),
    )
    cmd_bad = await _invoke_tool(
        tool_fn,
        {"action": "delete", "automation_id": AUTOMATION_ID},
        config=cfg,
        state={"approval_snapshots": {TOOL_CALL_ID: snap}},
    )
    msg_bad, data_bad = _decode_command(cmd_bad)
    assert msg_bad.status == "error"
    assert data_bad["error"] == "confirm_token_mismatch"
    mocks["delete"].assert_not_awaited()


@pytest.mark.asyncio
async def test_demoted_admin_on_resume_surfaces_forbidden_admin_revoked_and_needs_computer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mocks = _patch_base_env(monkeypatch, auth_mode="local", tier="admin")
    tool_fn = create_company_task_tools()[0]
    cfg = _make_config(ADMIN_ID)

    snap_pause = await build_company_task_confirmation_snapshot(
        ADMIN_ID,
        {
            "id": TOOL_CALL_ID,
            "name": "dalton_company_tasks",
            "args": {"action": "pause", "automation_id": AUTOMATION_ID},
        },
        config=cfg,
    )
    assert snap_pause is not None

    # Simulate admin demoted on another worker while card was pending:
    # snapshot exists so hitl_confirm completes, then pause_company_agent_for_admin
    # raises FOR SHARE forbidden_admin_revoked.
    tier_demoted = create_autospec(_REAL_GET_USER_TIER, return_value="internal")
    monkeypatch.setattr(access_tiers, "get_user_tier", tier_demoted)
    mocks["pause"].side_effect = HTTPException(
        status_code=403,
        detail={"code": "forbidden_admin_revoked", "message": "当前操作者已不再具备管理员权限"},
    )
    monkeypatch.setattr(
        tool_mod,
        "hitl_confirm",
        create_autospec(
            _REAL_HITL_CONFIRM,
            return_value=(
                True,
                {"decisions": [{"type": "approve", "confirm_token": snap_pause["confirm_token"]}]},
            ),
        ),
    )
    cmd_revoked = await _invoke_tool(
        tool_fn,
        {"action": "pause", "automation_id": AUTOMATION_ID},
        config=cfg,
        state={"approval_snapshots": {TOOL_CALL_ID: snap_pause}},
    )
    _, data_revoked = _decode_command(cmd_revoked)
    assert data_revoked["ok"] is False
    assert data_revoked["error"] == "forbidden_admin_revoked"

    # NeedsComputer during create surfaces needs_computer
    monkeypatch.setattr(access_tiers, "get_user_tier", create_autospec(_REAL_GET_USER_TIER, return_value="admin"))
    snap_create = await build_company_task_confirmation_snapshot(
        ADMIN_ID,
        {
            "id": TOOL_CALL_ID,
            "name": "dalton_company_tasks",
            "args": {
                "action": "create",
                "name": "手工部署任务",
                "instruction": "执行检查",
                "cron_expression": "0 9 * * 1-5",
            },
        },
        config=cfg,
    )
    assert snap_create is not None
    mocks["create"].side_effect = NeedsComputer("no_computer", "no sandbox provider")
    monkeypatch.setattr(
        tool_mod,
        "hitl_confirm",
        create_autospec(
            _REAL_HITL_CONFIRM,
            return_value=(
                True,
                {"decisions": [{"type": "approve", "confirm_token": snap_create["confirm_token"]}]},
            ),
        ),
    )
    cmd_nc = await _invoke_tool(
        tool_fn,
        {"action": "create", "name": "手工部署任务", "instruction": "执行检查", "cron_expression": "0 9 * * 1-5"},
        config=cfg,
        state={"approval_snapshots": {TOOL_CALL_ID: snap_create}},
    )
    _, data_nc = _decode_command(cmd_nc)
    assert data_nc["ok"] is False
    assert data_nc["error"] == "needs_computer"


# ---------------------------------------------------------------------------
# 3. Claude Code mode: waits_for_user routing + _HOLDS snapshot + approve/decline
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_claude_code_mode_holds_writes_and_runs_approve_and_decline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mocks = _patch_base_env(monkeypatch, auth_mode="local", tier="admin")
    waits = waits_for_user(frozenset())

    assert waits("dalton_company_tasks", {"action": "list"}) is False
    assert waits("dalton_company_tasks", {"action": "get"}) is False
    for write_act in ("create", "update", "pause", "resume", "delete"):
        assert waits("dalton_company_tasks", {"action": write_act}) is True

    mw = StandingApprovalMiddleware(user_id=ADMIN_ID)
    tool_fn = create_company_task_tools()[0]
    cfg = _make_config(ADMIN_ID)
    call_msg = AIMessage(
        content="",
        tool_calls=[
            {
                "id": TOOL_CALL_ID,
                "name": "dalton_company_tasks",
                "args": {"action": "pause", "automation_id": AUTOMATION_ID},
            }
        ],
    )
    held_update = await mw.aafter_model({"messages": [call_msg]}, runtime=None)
    assert held_update is not None
    snap = held_update["approval_snapshots"][TOOL_CALL_ID]

    # Approve path in Claude Code held node
    monkeypatch.setattr(
        tool_mod,
        "hitl_confirm",
        create_autospec(
            _REAL_HITL_CONFIRM,
            return_value=(
                True,
                {"decisions": [{"type": "approve", "confirm_token": snap["confirm_token"]}]},
            ),
        ),
    )
    cmd_ok = await _invoke_tool(
        tool_fn,
        {"action": "pause", "automation_id": AUTOMATION_ID},
        config=cfg,
        state={"approval_snapshots": {TOOL_CALL_ID: snap}},
    )
    _, data_ok = _decode_command(cmd_ok)
    assert data_ok["ok"] is True
    mocks["pause"].assert_awaited_once()

    # Decline path in Claude Code held node
    mocks["pause"].reset_mock()
    monkeypatch.setattr(
        tool_mod,
        "hitl_confirm",
        create_autospec(
            _REAL_HITL_CONFIRM,
            return_value=(False, {"decisions": [{"type": "reject"}]}),
        ),
    )
    cmd_decl = await _invoke_tool(
        tool_fn,
        {"action": "pause", "automation_id": AUTOMATION_ID},
        config=cfg,
        state={"approval_snapshots": {TOOL_CALL_ID: snap}},
    )
    _, data_decl = _decode_command(cmd_decl)
    assert data_decl["error"] == "user_declined"
    mocks["pause"].assert_not_awaited()


# ---------------------------------------------------------------------------
# 4. Passwordless OSS mode: read allowed, writes refused immediately
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("write_action", ["create", "update", "pause", "resume", "delete"])
async def test_oss_mode_allows_reads_and_blocks_all_writes(
    monkeypatch: pytest.MonkeyPatch,
    write_action: str,
) -> None:
    mocks = _patch_base_env(monkeypatch, auth_mode="oss", tier="admin")
    tool_fn = create_company_task_tools()[0]
    hitl_never = create_autospec(_REAL_HITL_CONFIRM)
    monkeypatch.setattr(tool_mod, "hitl_confirm", hitl_never)

    cmd_list = await _invoke_tool(
        tool_fn,
        {"action": "list"},
        config=_make_config(ADMIN_ID),
    )
    _, data_list = _decode_command(cmd_list)
    assert data_list["ok"] is True

    cmd_write = await _invoke_tool(
        tool_fn,
        {"action": write_action, "automation_id": AUTOMATION_ID},
        config=_make_config(ADMIN_ID),
    )
    _, data_write = _decode_command(cmd_write)
    assert data_write["ok"] is False
    assert data_write["error"] == "oss_auth_mode_unsupported"
    hitl_never.assert_not_called()
    mocks[write_action].assert_not_awaited()


# ---------------------------------------------------------------------------
# 5. Internal non-admin member (web & channel): read allowed, writes blocked
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "surface_cfg",
    [
        {},
        {"platform": "feishu", "surface": {"platform": "feishu"}},
        {"platform": "discord", "surface": {"platform": "discord"}},
    ],
)
async def test_internal_member_web_and_channel_read_only(
    monkeypatch: pytest.MonkeyPatch,
    surface_cfg: dict[str, Any],
) -> None:
    mocks = _patch_base_env(monkeypatch, auth_mode="supabase", tier="internal")
    tool_fn = create_company_task_tools()[0]
    hitl_never = create_autospec(_REAL_HITL_CONFIRM)
    monkeypatch.setattr(tool_mod, "hitl_confirm", hitl_never)
    cfg = _make_config(INTERNAL_ID, **surface_cfg)

    cmd_list = await _invoke_tool(tool_fn, {"action": "list"}, config=cfg)
    _, data_list = _decode_command(cmd_list)
    assert data_list["ok"] is True

    cmd_get = await _invoke_tool(
        tool_fn, {"action": "get", "automation_id": AUTOMATION_ID}, config=cfg
    )
    _, data_get = _decode_command(cmd_get)
    assert data_get["ok"] is True

    cmd_write = await _invoke_tool(
        tool_fn,
        {
            "action": "create",
            "name": "内部成员尝试新建",
            "instruction": "测试",
            "cron_expression": "0 9 * * 1-5",
        },
        config=cfg,
    )
    _, data_write = _decode_command(cmd_write)
    assert data_write["ok"] is False
    assert data_write["error"] == "forbidden_admin_only"
    hitl_never.assert_not_called()
    mocks["create"].assert_not_awaited()


# ---------------------------------------------------------------------------
# 6. External member: neither read nor write allowed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_external_member_denied_for_reads_and_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mocks = _patch_base_env(monkeypatch, auth_mode="supabase", tier="external")
    mocks["list"].side_effect = HTTPException(
        status_code=403, detail={"code": "forbidden", "message": "无权查看"}
    )
    mocks["get"].side_effect = HTTPException(
        status_code=403, detail={"code": "forbidden", "message": "无权查看"}
    )
    tool_fn = create_company_task_tools()[0]
    hitl_never = create_autospec(_REAL_HITL_CONFIRM)
    monkeypatch.setattr(tool_mod, "hitl_confirm", hitl_never)
    cfg = _make_config(EXTERNAL_ID)

    for read_args in ({"action": "list"}, {"action": "get", "automation_id": AUTOMATION_ID}):
        cmd = await _invoke_tool(tool_fn, read_args, config=cfg)
        _, data = _decode_command(cmd)
        assert data["ok"] is False
        assert data["error"] == "forbidden"

    cmd_w = await _invoke_tool(
        tool_fn,
        {"action": "pause", "automation_id": AUTOMATION_ID},
        config=cfg,
    )
    _, data_w = _decode_command(cmd_w)
    assert data_w["ok"] is False
    assert data_w["error"] == "forbidden"
    hitl_never.assert_not_called()
    mocks["pause"].assert_not_awaited()


# ---------------------------------------------------------------------------
# 7. Unattended automation turn & continuation/retry: read-only & post-resume guard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "auto_cfg",
    [
        {"automation_execution_id": "exec-1"},
        {"turn_origin_automation_id": AUTOMATION_ID},
        {"platform": "automation"},
        {"surface": {"platform": "automation"}},
    ],
)
async def test_unattended_automation_turn_allows_reads_and_blocks_writes_before_and_after_resume(
    monkeypatch: pytest.MonkeyPatch,
    auto_cfg: dict[str, Any],
) -> None:
    mocks = _patch_base_env(monkeypatch, auth_mode="local", tier="admin")
    tool_fn = create_company_task_tools()[0]
    hitl_never = create_autospec(_REAL_HITL_CONFIRM)
    monkeypatch.setattr(tool_mod, "hitl_confirm", hitl_never)
    cfg = _make_config(ADMIN_ID, **auto_cfg)

    # Read allowed in unattended automation turn
    cmd_list = await _invoke_tool(tool_fn, {"action": "list"}, config=cfg)
    _, data_list = _decode_command(cmd_list)
    assert data_list["ok"] is True

    # Write blocked before card when snapshot is absent
    cmd_no_snap = await _invoke_tool(
        tool_fn,
        {"action": "pause", "automation_id": AUTOMATION_ID},
        config=cfg,
    )
    _, data_no_snap = _decode_command(cmd_no_snap)
    assert data_no_snap["ok"] is False
    assert data_no_snap["error"] == "automation_turn_read_only"
    hitl_never.assert_not_called()
    mocks["pause"].assert_not_awaited()

    # Even if a valid snapshot was already frozen in state, an unattended turn is still blocked
    interactive_snap = await build_company_task_confirmation_snapshot(
        ADMIN_ID,
        {
            "id": TOOL_CALL_ID,
            "name": "dalton_company_tasks",
            "args": {"action": "pause", "automation_id": AUTOMATION_ID},
        },
        config=_make_config(ADMIN_ID),
    )
    assert interactive_snap is not None
    cmd_with_snap = await _invoke_tool(
        tool_fn,
        {"action": "pause", "automation_id": AUTOMATION_ID},
        config=cfg,
        state={"approval_snapshots": {TOOL_CALL_ID: interactive_snap}},
    )
    _, data_with_snap = _decode_command(cmd_with_snap)
    assert data_with_snap["ok"] is False
    assert data_with_snap["error"] == "automation_turn_read_only"
    hitl_never.assert_not_called()
    mocks["pause"].assert_not_awaited()

    # Double check: if config flips to unattended on resume right after hitl_confirm returns,
    # post-resume guard still intercepts with automation_turn_read_only and zero writes.
    call_count = {"n": 0}

    def _flip_on_second_call(_cfg: Any) -> bool:
        call_count["n"] += 1
        return call_count["n"] >= 2

    monkeypatch.setattr(
        tool_mod,
        "is_unattended_automation_turn",
        create_autospec(_REAL_IS_UNATTENDED, side_effect=_flip_on_second_call),
    )
    monkeypatch.setattr(
        tool_mod,
        "hitl_confirm",
        create_autospec(
            _REAL_HITL_CONFIRM,
            return_value=(
                True,
                {"decisions": [{"type": "approve", "confirm_token": interactive_snap["confirm_token"]}]},
            ),
        ),
    )
    cmd_post = await _invoke_tool(
        tool_fn,
        {"action": "pause", "automation_id": AUTOMATION_ID},
        config=_make_config(ADMIN_ID),
        state={"approval_snapshots": {TOOL_CALL_ID: interactive_snap}},
    )
    _, data_post = _decode_command(cmd_post)
    assert data_post["ok"] is False
    assert data_post["error"] == "automation_turn_read_only"
    mocks["pause"].assert_not_awaited()


# ---------------------------------------------------------------------------
# 8. Core profile without CHANNEL_GATEWAY capability
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_core_profile_without_channel_gateway_allows_empty_routes_and_rejects_nonempty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mocks = _patch_base_env(
        monkeypatch,
        auth_mode="local",
        tier="admin",
        channel_gateway_cap=False,
    )
    tool_fn = create_company_task_tools()[0]
    cfg = _make_config(ADMIN_ID)

    # Empty routes succeed in Core without channel_gateway
    snap_ok = await build_company_task_confirmation_snapshot(
        ADMIN_ID,
        {
            "id": TOOL_CALL_ID,
            "name": "dalton_company_tasks",
            "args": {
                "action": "create",
                "name": "核心版早报",
                "instruction": "整理公开财报",
                "cron_expression": "0 8 * * 1-5",
                "notify_routes": [],
            },
        },
        config=cfg,
    )
    assert snap_ok is not None
    assert snap_ok["frozen_plan"]["notify_routes"] == []
    monkeypatch.setattr(
        tool_mod,
        "hitl_confirm",
        create_autospec(
            _REAL_HITL_CONFIRM,
            return_value=(
                True,
                {"decisions": [{"type": "approve", "confirm_token": snap_ok["confirm_token"]}]},
            ),
        ),
    )
    cmd_ok = await _invoke_tool(
        tool_fn,
        {
            "action": "create",
            "name": "核心版早报",
            "instruction": "整理公开财报",
            "cron_expression": "0 8 * * 1-5",
            "notify_routes": [],
        },
        config=cfg,
        state={"approval_snapshots": {TOOL_CALL_ID: snap_ok}},
    )
    _, data_ok = _decode_command(cmd_ok)
    assert data_ok["ok"] is True
    mocks["create"].assert_awaited_once()

    # Non-empty notify_routes returns structured channel_gateway_unavailable refusal without card
    snap_blocked = await build_company_task_confirmation_snapshot(
        ADMIN_ID,
        {
            "id": TOOL_CALL_ID,
            "name": "dalton_company_tasks",
            "args": {
                "action": "create",
                "name": "核心版带群推送",
                "instruction": "整理公开财报",
                "cron_expression": "0 8 * * 1-5",
                "notify_routes": ["feishu:chat:oc_team_1"],
            },
        },
        config=cfg,
    )
    assert snap_blocked is not None
    assert snap_blocked["requires_confirmation"] is False
    assert snap_blocked["precheck_error_code"] == "channel_gateway_unavailable"
    assert snap_blocked["confirm_token"] is None

    hitl_never = create_autospec(_REAL_HITL_CONFIRM)
    monkeypatch.setattr(tool_mod, "hitl_confirm", hitl_never)
    cmd_blocked = await _invoke_tool(
        tool_fn,
        {
            "action": "create",
            "name": "核心版带群推送",
            "instruction": "整理公开财报",
            "cron_expression": "0 8 * * 1-5",
            "notify_routes": ["feishu:chat:oc_team_1"],
        },
        config=cfg,
        state={"approval_snapshots": {TOOL_CALL_ID: snap_blocked}},
    )
    _, data_blocked = _decode_command(cmd_blocked)
    assert data_blocked["ok"] is False
    assert data_blocked["error"] == "channel_gateway_unavailable"
    assert data_blocked["message"] == snap_blocked["precheck_error"]
    hitl_never.assert_not_called()


@pytest.mark.asyncio
async def test_model_update_freezes_unchanged_effort_and_requires_reconfirmation_when_catalog_drops_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex r2 #1: switching A -> B when both support 'high' freezes reasoning_effort='high';
    if B's catalog efforts narrow to ['medium'] before approval, commit refuses with
    structured scope_changed / requires_reconfirmation and writes nothing to DB."""
    from src.dalton.database import team_model_catalog as catalog_db

    stored_row = _company_row(
        llm_model="team-model-a",
        reasoning_effort="high",
        config_version=3,
        active_version=3,
    )
    _patch_base_env(monkeypatch, auth_mode="local", tier="admin", detail_row=stored_row)
    # Restore real _reconcile_reasoning_effort and real update_company_agent_for_admin
    monkeypatch.setattr(approval.lifecycle, "_reconcile_reasoning_effort", _REAL_RECONCILE_EFFORT)
    monkeypatch.setattr(writes, "update_company_agent_for_admin", _REAL_UPDATE)
    monkeypatch.setattr(
        approval,
        "_preflight_validate_company_model",
        create_autospec(
            _REAL_PREFLIGHT_MODEL,
            return_value=(
                "system",
                {
                    "id": "team-model-b",
                    "provider": "openai",
                    "reasoning": {"efforts": ["low", "medium", "high"], "default": "medium"},
                },
            ),
        ),
    )

    cfg = _make_config(ADMIN_ID)
    mw = StandingApprovalMiddleware(user_id=ADMIN_ID)
    ai_msg = AIMessage(
        content="",
        tool_calls=[
            {
                "id": TOOL_CALL_ID,
                "name": "dalton_company_tasks",
                "args": {
                    "action": "update",
                    "automation_id": AUTOMATION_ID,
                    "llm_model": "team-model-b",
                },
            }
        ],
    )
    mw_out = await mw.aafter_model({"messages": [ai_msg]}, runtime=None)
    assert mw_out is not None
    snap = mw_out["approval_snapshots"][TOOL_CALL_ID]
    assert snap["requires_confirmation"] is True
    # Final reasoning_effort is frozen even though it matches stored_effort
    assert snap["frozen_plan"]["updates"] == {
        "llm_model": "team-model-b",
        "reasoning_effort": "high",
    }

    # Before approval, another admin edits team-model-b in the catalog to support only ['medium'].
    executed_sql: list[str] = []

    class _FakeCursor:
        def __init__(self) -> None:
            self._last_sql = ""

        async def __aenter__(self) -> _FakeCursor:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def execute(self, sql: str, params: Any = None) -> None:
            self._last_sql = sql
            executed_sql.append(sql)

        async def fetchone(self) -> dict[str, Any] | None:
            if "FROM dalton_user_roles" in self._last_sql:
                return {"tier": "admin"}
            if "FROM automations" in self._last_sql:
                return {**stored_row, "audit_history": []}
            return None

    class _FakeConn:
        @asynccontextmanager
        async def transaction(self) -> Any:
            yield self

        def cursor(self, **_kwargs: Any) -> _FakeCursor:
            return _FakeCursor()

    @asynccontextmanager
    async def _fake_get_db_connection(_conn: Any = None) -> Any:
        yield _FakeConn()

    monkeypatch.setattr(writes, "get_db_connection", _fake_get_db_connection)
    monkeypatch.setattr(
        writes,
        "verify_admin_account_standing",
        create_autospec(writes.verify_admin_account_standing, return_value=None),
    )
    monkeypatch.setattr(
        catalog_db,
        "acquire_catalog_shared_lock",
        create_autospec(catalog_db.acquire_catalog_shared_lock, return_value=None),
    )
    monkeypatch.setattr(
        writes,
        "_validate_company_model_under_lock",
        create_autospec(
            writes._validate_company_model_under_lock,
            return_value=(
                "system",
                {
                    "id": "team-model-b",
                    "provider": "openai",
                    "reasoning": {"efforts": ["medium"], "default": "medium"},
                },
            ),
        ),
    )
    monkeypatch.setattr(
        tool_mod,
        "hitl_confirm",
        create_autospec(
            _REAL_HITL_CONFIRM,
            return_value=(
                True,
                {"decisions": [{"type": "approve", "confirm_token": snap["confirm_token"]}]},
            ),
        ),
    )

    tool_fn = create_company_task_tools()[0]
    cmd = await _invoke_tool(
        tool_fn,
        {"action": "update", "automation_id": AUTOMATION_ID, "llm_model": "team-model-b"},
        config=cfg,
        state={"approval_snapshots": {TOOL_CALL_ID: snap}},
    )
    msg, data = _decode_command(cmd)
    assert msg.status == "error"
    assert data["ok"] is False
    assert data["error"] == "scope_changed"
    assert data["requires_reconfirmation"] is True
    assert data["reason"] == "reasoning_effort_unavailable"
    # No UPDATE statement was ever issued (no silent clamp to 'medium')
    assert not any("UPDATE automations" in sql for sql in executed_sql)


@pytest.mark.asyncio
async def test_middleware_structured_preflight_refusal_reused_without_second_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex r2 #2: first preflight records structured refusal in approval_snapshots and the
    tool replies directly with the exact same code/message without re-querying DB."""
    _patch_base_env(monkeypatch, auth_mode="local", tier="admin")
    detail_not_found = create_autospec(_REAL_GET_DETAIL, return_value=None)
    monkeypatch.setattr(approval.company_data_db, "get_company_agent_detail", detail_not_found)

    mw = StandingApprovalMiddleware(user_id=ADMIN_ID)
    ai_msg = AIMessage(
        content="",
        tool_calls=[
            {
                "id": TOOL_CALL_ID,
                "name": "dalton_company_tasks",
                "args": {"action": "pause", "automation_id": AUTOMATION_ID},
            }
        ],
    )
    mw_out = await mw.aafter_model({"messages": [ai_msg]}, runtime=None)
    assert mw_out is not None
    refusal_snap = mw_out["approval_snapshots"][TOOL_CALL_ID]
    assert refusal_snap["requires_confirmation"] is False
    assert refusal_snap["precheck_error_code"] == "not_found"
    detail_not_found.assert_awaited_once()

    # Any second DB lookup during tool execution must fail the test
    detail_forbid = create_autospec(
        _REAL_GET_DETAIL,
        side_effect=AssertionError("tool must not re-run preflight DB read"),
    )
    monkeypatch.setattr(approval.company_data_db, "get_company_agent_detail", detail_forbid)
    hitl_never = create_autospec(_REAL_HITL_CONFIRM)
    monkeypatch.setattr(tool_mod, "hitl_confirm", hitl_never)

    tool_fn = create_company_task_tools()[0]
    cmd = await _invoke_tool(
        tool_fn,
        {"action": "pause", "automation_id": AUTOMATION_ID},
        config=_make_config(ADMIN_ID),
        state={"approval_snapshots": mw_out["approval_snapshots"]},
    )
    _, data = _decode_command(cmd)
    assert data["ok"] is False
    assert data["error"] == refusal_snap["precheck_error_code"]
    assert data["message"] == refusal_snap["precheck_error"]
    detail_forbid.assert_not_called()
    hitl_never.assert_not_called()


def test_tool_docstring_avoids_hardcoded_timezone_and_documents_gateway_constraint() -> None:
    tool_fn = create_company_task_tools()[0]
    doc = tool_fn.description
    assert "省略时用部署默认时区" in doc
    assert "Asia/Shanghai" not in doc
    assert "渠道网关" in doc
    assert "discord:user:*" in doc
    assert "weixin:user:*" in doc
    assert "system:dalton-company" not in doc
    assert 'scope="company"' not in doc


@pytest.mark.asyncio
async def test_antigravity_provider_switch_without_effort_ladder_blocks_create_and_update(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex r3 #1: when a model's provider switches to antigravity-oauth with no effort
    ladder before approval (normalizing frozen 'high' to None), BOTH create and update
    refuse with structured scope_changed / requires_reconfirmation and write nothing."""
    from src.dalton.database import company_automations as company_auto_db
    from src.dalton.database import team_model_catalog as catalog_db
    from src.server.database import automation as auto_db

    stored_row = _company_row(
        llm_model="team-model-a",
        reasoning_effort="high",
        config_version=3,
        active_version=3,
    )
    _patch_base_env(monkeypatch, auth_mode="local", tier="admin", detail_row=stored_row)
    monkeypatch.setattr(approval.lifecycle, "_reconcile_reasoning_effort", _REAL_RECONCILE_EFFORT)
    monkeypatch.setattr(writes, "create_company_agent_for_admin", _REAL_CREATE)
    monkeypatch.setattr(writes, "update_company_agent_for_admin", _REAL_UPDATE)
    monkeypatch.setattr(
        approval,
        "_preflight_validate_company_model",
        create_autospec(
            _REAL_PREFLIGHT_MODEL,
            return_value=(
                "system",
                {
                    "id": "team-model-b",
                    "provider": "openai",
                    "reasoning": {"efforts": ["low", "medium", "high"], "default": "medium"},
                },
            ),
        ),
    )

    cfg = _make_config(ADMIN_ID)
    mw = StandingApprovalMiddleware(user_id=ADMIN_ID)
    tool_fn = create_company_task_tools()[0]

    # Freeze snapshots for both create and update while team-model-b supports 'high'
    create_msg = AIMessage(
        content="",
        tool_calls=[
            {
                "id": "call-create-ag",
                "name": "dalton_company_tasks",
                "args": {
                    "action": "create",
                    "name": "新建任务",
                    "instruction": "执行跟踪",
                    "cron_expression": "0 8 * * 1-5",
                    "llm_model": "team-model-b",
                    "reasoning_effort": "high",
                },
            }
        ],
    )
    create_mw_out = await mw.aafter_model({"messages": [create_msg]}, runtime=None)
    assert create_mw_out is not None
    create_snap = create_mw_out["approval_snapshots"]["call-create-ag"]
    assert create_snap["frozen_plan"]["reasoning_effort"] == "high"

    update_msg = AIMessage(
        content="",
        tool_calls=[
            {
                "id": "call-update-ag",
                "name": "dalton_company_tasks",
                "args": {
                    "action": "update",
                    "automation_id": AUTOMATION_ID,
                    "llm_model": "team-model-b",
                },
            }
        ],
    )
    update_mw_out = await mw.aafter_model({"messages": [update_msg]}, runtime=None)
    assert update_mw_out is not None
    update_snap = update_mw_out["approval_snapshots"]["call-update-ag"]
    assert update_snap["frozen_plan"]["updates"] == {
        "llm_model": "team-model-b",
        "reasoning_effort": "high",
    }

    # Before approval, another admin switches team-model-b to antigravity-oauth with no reasoning block
    executed_sql: list[str] = []

    class _FakeCursor:
        def __init__(self, *, is_create: bool) -> None:
            self._last_sql = ""
            self._is_create = is_create

        async def __aenter__(self) -> _FakeCursor:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def execute(self, sql: str, params: Any = None) -> None:
            self._last_sql = sql
            executed_sql.append(sql)

        async def fetchone(self) -> dict[str, Any] | None:
            if "FROM dalton_user_roles" in self._last_sql:
                return {"tier": "admin"}
            if "FROM automations" in self._last_sql:
                return None if self._is_create else {**stored_row, "audit_history": []}
            return None

    def _make_fake_conn(*, is_create: bool) -> Any:
        class _FakeConn:
            @asynccontextmanager
            async def transaction(self) -> Any:
                yield self

            def cursor(self, **_kwargs: Any) -> _FakeCursor:
                return _FakeCursor(is_create=is_create)

        @asynccontextmanager
        async def _ctx(_conn: Any = None) -> Any:
            yield _FakeConn()

        return _ctx

    monkeypatch.setattr(
        writes,
        "verify_admin_account_standing",
        create_autospec(writes.verify_admin_account_standing, return_value=None),
    )
    monkeypatch.setattr(
        catalog_db,
        "acquire_catalog_shared_lock",
        create_autospec(catalog_db.acquire_catalog_shared_lock, return_value=None),
    )
    monkeypatch.setattr(
        writes,
        "_validate_company_model_under_lock",
        create_autospec(
            writes._validate_company_model_under_lock,
            return_value=(
                "system",
                {"id": "team-model-b", "provider": "antigravity-oauth"},
            ),
        ),
    )

    # 1) Create path must refuse without inserting automation or creating workspace
    monkeypatch.setattr(writes, "get_db_connection", _make_fake_conn(is_create=True))
    monkeypatch.setattr(
        writes,
        "_assert_admin_tier_preflight",
        create_autospec(writes._assert_admin_tier_preflight, return_value=None),
    )
    monkeypatch.setattr(
        writes,
        "ensure_company_system_identity",
        create_autospec(writes.ensure_company_system_identity, return_value=None),
    )
    fake_ws_mgr = create_autospec(writes.WorkspaceManager, instance=True)
    fake_ws_mgr.ensure_primary_computer.return_value = {"computer_id": "comp-1"}
    monkeypatch.setattr(
        writes.WorkspaceManager,
        "get_instance",
        create_autospec(writes.WorkspaceManager.get_instance, return_value=fake_ws_mgr),
    )
    monkeypatch.setattr(
        auto_db,
        "lock_user_automations",
        create_autospec(auto_db.lock_user_automations, return_value=None),
    )
    insert_forbid = create_autospec(
        company_auto_db.insert_company_agent_automation_in_tx,
        side_effect=AssertionError("create must not persist when normalized effort drifts"),
    )
    monkeypatch.setattr(company_auto_db, "insert_company_agent_automation_in_tx", insert_forbid)
    monkeypatch.setattr(
        tool_mod,
        "hitl_confirm",
        create_autospec(
            _REAL_HITL_CONFIRM,
            return_value=(
                True,
                {"decisions": [{"type": "approve", "confirm_token": create_snap["confirm_token"]}]},
            ),
        ),
    )
    cmd_create = await _invoke_tool(
        tool_fn,
        {
            "action": "create",
            "name": "新建任务",
            "instruction": "执行跟踪",
            "cron_expression": "0 8 * * 1-5",
            "llm_model": "team-model-b",
            "reasoning_effort": "high",
        },
        config=cfg,
        state={"approval_snapshots": {"call-create-ag": create_snap}},
        tool_call_id="call-create-ag",
    )
    msg_create, data_create = _decode_command(cmd_create)
    assert msg_create.status == "error"
    assert data_create["ok"] is False
    assert data_create["error"] == "scope_changed"
    assert data_create["requires_reconfirmation"] is True
    assert data_create["reason"] == "reasoning_effort_unavailable"
    insert_forbid.assert_not_called()

    # 2) Update path must refuse without executing UPDATE automations
    executed_sql.clear()
    monkeypatch.setattr(writes, "get_db_connection", _make_fake_conn(is_create=False))
    monkeypatch.setattr(
        tool_mod,
        "hitl_confirm",
        create_autospec(
            _REAL_HITL_CONFIRM,
            return_value=(
                True,
                {"decisions": [{"type": "approve", "confirm_token": update_snap["confirm_token"]}]},
            ),
        ),
    )
    cmd_update = await _invoke_tool(
        tool_fn,
        {"action": "update", "automation_id": AUTOMATION_ID, "llm_model": "team-model-b"},
        config=cfg,
        state={"approval_snapshots": {"call-update-ag": update_snap}},
        tool_call_id="call-update-ag",
    )
    msg_update, data_update = _decode_command(cmd_update)
    assert msg_update.status == "error"
    assert data_update["ok"] is False
    assert data_update["error"] == "scope_changed"
    assert data_update["requires_reconfirmation"] is True
    assert data_update["reason"] == "reasoning_effort_unavailable"
    assert not any("UPDATE automations" in sql for sql in executed_sql)


@pytest.mark.asyncio
async def test_echoed_unchanged_model_with_dropped_effort_commits_instruction_in_one_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex r3 #2: when catalog already dropped stored effort 'high' from model A,
    echoing unchanged llm_model='team-model-a' while editing only instruction must not
    freeze reasoning_effort and must commit cleanly on the first confirmation."""
    from src.dalton.database import company_automations as company_auto_db
    from src.server.services.llm import user_models

    stored_row = _company_row(
        llm_model="team-model-a",
        reasoning_effort="high",
        instruction="旧指令",
        config_version=3,
        active_version=3,
    )
    _patch_base_env(monkeypatch, auth_mode="local", tier="admin", detail_row=stored_row)
    monkeypatch.setattr(approval.lifecycle, "_reconcile_reasoning_effort", _REAL_RECONCILE_EFFORT)
    monkeypatch.setattr(writes, "update_company_agent_for_admin", _REAL_UPDATE)
    # Catalog for team-model-a now supports only 'medium' ('high' already removed)
    monkeypatch.setattr(
        user_models,
        "classify_model",
        create_autospec(
            user_models.classify_model,
            return_value=(
                user_models.ModelSource.SYSTEM,
                {
                    "id": "team-model-a",
                    "provider": "openai",
                    "reasoning": {"efforts": ["medium"], "default": "medium"},
                },
            ),
        ),
    )

    cfg = _make_config(ADMIN_ID)
    mw = StandingApprovalMiddleware(user_id=ADMIN_ID)
    ai_msg = AIMessage(
        content="",
        tool_calls=[
            {
                "id": TOOL_CALL_ID,
                "name": "dalton_company_tasks",
                "args": {
                    "action": "update",
                    "automation_id": AUTOMATION_ID,
                    "llm_model": "team-model-a",
                    "instruction": "更新后的指令",
                },
            }
        ],
    )
    mw_out = await mw.aafter_model({"messages": [ai_msg]}, runtime=None)
    assert mw_out is not None
    snap = mw_out["approval_snapshots"][TOOL_CALL_ID]
    assert snap["requires_confirmation"] is True
    # Echoed model name is unchanged -> neither llm_model nor reasoning_effort is frozen
    assert snap["frozen_plan"]["updates"] == {"instruction": "更新后的指令"}

    updated_row = _company_row(
        llm_model="team-model-a",
        reasoning_effort="high",
        instruction="更新后的指令",
        config_version=4,
        active_version=4,
    )
    executed_sql: list[str] = []

    class _FakeCursor:
        def __init__(self) -> None:
            self._last_sql = ""

        async def __aenter__(self) -> _FakeCursor:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def execute(self, sql: str, params: Any = None) -> None:
            self._last_sql = sql
            executed_sql.append(sql)

        async def fetchone(self) -> dict[str, Any] | None:
            if "FROM dalton_user_roles" in self._last_sql:
                return {"tier": "admin"}
            if "WITH updated AS" in self._last_sql:
                return updated_row
            if "FROM automations" in self._last_sql:
                return {**stored_row, "audit_history": []}
            return None

    class _FakeConn:
        @asynccontextmanager
        async def transaction(self) -> Any:
            yield self

        def cursor(self, **_kwargs: Any) -> _FakeCursor:
            return _FakeCursor()

    @asynccontextmanager
    async def _fake_get_db_connection(_conn: Any = None) -> Any:
        yield _FakeConn()

    monkeypatch.setattr(writes, "get_db_connection", _fake_get_db_connection)
    monkeypatch.setattr(
        writes,
        "verify_admin_account_standing",
        create_autospec(writes.verify_admin_account_standing, return_value=None),
    )
    monkeypatch.setattr(
        company_auto_db,
        "prepare_update_history_columns",
        create_autospec(
            company_auto_db.prepare_update_history_columns,
            return_value=(
                {
                    "config_version": 4,
                    "active_version": 4,
                    "updated_by": ADMIN_ID,
                    "audit_history": [],
                },
                False,
            ),
        ),
    )
    monkeypatch.setattr(
        tool_mod,
        "hitl_confirm",
        create_autospec(
            _REAL_HITL_CONFIRM,
            return_value=(
                True,
                {"decisions": [{"type": "approve", "confirm_token": snap["confirm_token"]}]},
            ),
        ),
    )

    tool_fn = create_company_task_tools()[0]
    cmd = await _invoke_tool(
        tool_fn,
        {
            "action": "update",
            "automation_id": AUTOMATION_ID,
            "llm_model": "team-model-a",
            "instruction": "更新后的指令",
        },
        config=cfg,
        state={"approval_snapshots": {TOOL_CALL_ID: snap}},
    )
    _, data = _decode_command(cmd)
    assert data["ok"] is True
    assert data["action"] == "update"
    assert data["config_version"] == 4
    assert data["automation"]["instruction"] == "更新后的指令"
    assert any("UPDATE automations" in sql for sql in executed_sql)


def test_tampered_snapshot_in_state_is_rejected_without_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If approval_snapshots[tool_call_id] is tampered before hitl_confirm, refuse with scope_changed."""
    import asyncio

    _patch_base_env(monkeypatch, auth_mode="local", tier="admin")
    tool_fn = create_company_task_tools()[0]
    hitl_never = create_autospec(_REAL_HITL_CONFIRM)
    monkeypatch.setattr(tool_mod, "hitl_confirm", hitl_never)

    bad_plan = {
        "tool_call_id": TOOL_CALL_ID,
        "caller_user_id": ADMIN_ID,
        "action": "delete",
        "automation_id": AUTOMATION_ID,
        "expected_config_version": 3,
        "planned_workspace_name": None,
    }
    good_token = compute_company_task_confirm_token(bad_plan)
    tampered_snap = {
        "action_type": COMPANY_TASK_WRITE_ACTION_TYPE,
        "tool_call_id": TOOL_CALL_ID,
        "confirm_token": good_token,
        "frozen_plan": {**bad_plan, "action": "pause"},  # tampered after token computation
        "card_payload": {"tool_call_id": TOOL_CALL_ID, "confirm_token": good_token},
    }
    cmd = asyncio.run(
        _invoke_tool(
            tool_fn,
            {"action": "delete", "automation_id": AUTOMATION_ID},
            config=_make_config(ADMIN_ID),
            state={"approval_snapshots": {TOOL_CALL_ID: tampered_snap}},
        )
    )
    msg, data = _decode_command(cmd)
    assert msg.status == "error"
    assert data["error"] == "scope_changed"
    hitl_never.assert_not_called()
