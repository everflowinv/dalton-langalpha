"""Unit tests for company agent task confirmation snapshots, Claude Code routing,
checkpoint_handler resume verification, and L3 channel classification (Step 2).
"""

from __future__ import annotations

import copy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, create_autospec
from uuid import UUID

import pytest
from fastapi import HTTPException
from langchain_core.messages import AIMessage
from langgraph.checkpoint.base import BaseCheckpointSaver

from src.dalton import channel_action_tokens
from src.dalton.capabilities import CapabilityId
from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID
from src.dalton.services import company_task_approval as approval
from src.dalton.services.company_task_approval import (
    COMPANY_TASK_WRITE_ACTION_TYPE,
    build_company_task_confirmation_snapshot,
    compute_company_task_confirm_token,
    is_unattended_automation_turn,
    verify_company_task_interrupt_resume,
)
from harness.agent.claude_code.agent import waits_for_user
from src.server.auth import owner_requests
from src.server.database.conversation import threads_read
from src.server.dependencies.principal import Principal
from src.server.handlers import checkpoint_handler
from src.server.handlers.checkpoint_handler import settle_resume_request
from src.server.models.chat import ChatRequest, HITLDecision, HITLResponse
from src.tools.secretary._commands import puts_card
from src.tools.secretary.approvals import StandingApprovalMiddleware

ADMIN_ID = "user-admin-1"
OTHER_ID = "user-other-2"
THREAD_ID = "11111111-1111-4111-8111-111111111111"
AUTOMATION_ID = "22222222-2222-4222-8222-222222222222"
WORKSPACE_ID = "33333333-3333-4333-8333-333333333333"
INTERRUPT_ID = "intr-company-task-1"
TOOL_CALL_ID = "call-company-task-1"

_REAL_GET_THREAD_BRANCH_READ = threads_read.get_thread_branch_read
_REAL_TURN_BASE_CHECKPOINT_ID = checkpoint_handler.turn_base_checkpoint_id


def _make_raw_request(headers: dict[str, str] | None = None) -> Any:
    hdrs = {k.lower(): v for k, v in (headers or {}).items()}
    raw_headers = [(k.encode("latin-1"), v.encode("latin-1")) for k, v in hdrs.items()]

    class _Headers(dict):
        def get(self, key: str, default: Any = None) -> Any:
            return super().get(key.lower(), default)

    return SimpleNamespace(
        headers=_Headers(hdrs),
        scope={"headers": raw_headers},
        url=SimpleNamespace(scheme="https", netloc="app.example.com"),
        client=SimpleNamespace(host="127.0.0.1"),
    )


def _company_row(**overrides: Any) -> dict[str, Any]:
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
        "next_run_at": None,
        "llm_model": None,
        "reasoning_effort": None,
        "status": "active",
        "config_version": 3,
        "active_version": 3,
        "notify_storage_mode": "task_row",
        "notify_enabled": True,
        "notify_routes": ["feishu:chat:oc_old_group"],
        "metadata": {},
        "deleted_at": None,
    }
    row.update(overrides)
    return row


def _setup_preflight_mocks(
    monkeypatch: pytest.MonkeyPatch,
    *,
    auth_mode: str = "local",
    tier: str = "admin",
    planned_ws_name: str = "每日美股早报",
    channel_gateway_cap: bool = True,
    detail_row: dict[str, Any] | None = None,
) -> None:
    monkeypatch.setattr(approval, "get_dalton_auth_mode", lambda: auth_mode)
    monkeypatch.setattr(
        "src.dalton.access_tiers.get_user_tier",
        AsyncMock(return_value=tier),
    )
    monkeypatch.setattr(
        approval.writes,
        "plan_company_workspace_name",
        AsyncMock(return_value=planned_ws_name),
    )
    monkeypatch.setattr(
        approval.writes,
        "has_capability",
        lambda cap: channel_gateway_cap if cap == CapabilityId.CHANNEL_GATEWAY else True,
    )
    monkeypatch.setattr(
        approval.lifecycle,
        "_reconcile_reasoning_effort",
        AsyncMock(
            side_effect=lambda _uid, *, effort_set, raw_effort, stored_effort, **_: (
                bool(effort_set),
                raw_effort if effort_set else stored_effort,
            )
        ),
    )
    monkeypatch.setattr(
        approval,
        "_preflight_validate_company_model",
        AsyncMock(return_value=("system", {"id": "gpt-5"})),
    )
    monkeypatch.setattr(
        approval,
        "validate_watchlist_owner_candidate",
        AsyncMock(return_value=SimpleNamespace(is_valid=True, reason=None, status="active")),
    )
    monkeypatch.setattr(
        approval.company_data_db,
        "get_company_agent_detail",
        AsyncMock(return_value=detail_row if detail_row is not None else _company_row()),
    )


def _checkpoint_tuple(
    snapshot: dict[str, Any] | None,
    *,
    action_req_override: dict[str, Any] | None = None,
    interrupt_id: str = INTERRUPT_ID,
    include_snapshot: bool = True,
) -> Any:
    if action_req_override is not None:
        action_req = dict(action_req_override)
    elif snapshot is not None:
        action_req = {"type": COMPANY_TASK_WRITE_ACTION_TYPE, **snapshot["card_payload"]}
    else:
        action_req = {
            "type": COMPANY_TASK_WRITE_ACTION_TYPE,
            "name": "新建公司公共任务",
            "tool_call_id": TOOL_CALL_ID,
            "confirm_token": "tok-missing-snap",
        }
    intr = SimpleNamespace(id=interrupt_id, value={"action_requests": [action_req]})
    channel_values: dict[str, Any] = {}
    if include_snapshot and snapshot is not None:
        channel_values["approval_snapshots"] = {snapshot["tool_call_id"]: snapshot}
    return SimpleNamespace(
        config={"configurable": {"checkpoint_id": "cp-newest"}},
        checkpoint={"channel_values": channel_values},
        pending_writes=[("task-1", "__interrupt__", [intr])],
    )


def _setup_checkpointer(monkeypatch: pytest.MonkeyPatch, cp_tuple: Any) -> Any:
    branch_read = SimpleNamespace(checkpoint_id="cp-newest", run_horizon=9)
    monkeypatch.setattr(
        threads_read,
        "get_thread_branch_read",
        create_autospec(_REAL_GET_THREAD_BRANCH_READ, return_value=branch_read),
    )
    cp = create_autospec(BaseCheckpointSaver, instance=True)
    cp.aget_tuple.return_value = cp_tuple
    monkeypatch.setattr(
        "src.server.handlers.checkpoint_handler.get_checkpointer", lambda: cp
    )
    monkeypatch.setattr(
        "src.server.handlers.checkpoint_handler.turn_base_checkpoint_id",
        create_autospec(_REAL_TURN_BASE_CHECKPOINT_ID, return_value=None),
    )
    return cp


def _configure_local_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("src.config.settings.HOST_MODE", "oss")
    monkeypatch.setattr("src.dalton.auth.is_dalton_supabase_auth_enabled", lambda: False)
    monkeypatch.setattr("src.dalton.settings.get_dalton_auth_mode", lambda: "local")
    monkeypatch.setattr(approval, "get_dalton_auth_mode", lambda: "local")


def _sample_snapshot(
    *,
    caller_user_id: str = ADMIN_ID,
    tool_call_id: str = TOOL_CALL_ID,
) -> dict[str, Any]:
    frozen_plan = {
        "tool_call_id": tool_call_id,
        "caller_user_id": caller_user_id,
        "action": "pause",
        "automation_id": AUTOMATION_ID,
        "expected_config_version": 3,
        "planned_workspace_name": None,
    }
    token = compute_company_task_confirm_token(frozen_plan)
    card_payload = {
        "name": "暂停公司公共任务",
        "action": "pause",
        "automation_id": AUTOMATION_ID,
        "automation_name": "每日美股早报",
        "expected_config_version": 3,
        "args": {
            "任务名称": "每日美股早报",
            "当前调度": "Cron: 0 8 * * 1-5（Asia/Shanghai）",
            "推送概览": "开启（feishu:chat:oc_old_group）",
            "基准版本": "v3",
        },
        "description": "确认暂停公司公共任务「每日美股早报」（基准版本 v3）。",
        "tool_call_id": tool_call_id,
        "confirm_token": token,
    }
    return {
        "tool_call_id": tool_call_id,
        "confirm_token": token,
        "frozen_plan": frozen_plan,
        "card_payload": card_payload,
    }


# ---------------------------------------------------------------------------
# 1. Claude Code _CARDS routing & puts_card
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("action", ["create", "update", "pause", "resume", "delete"])
def test_puts_card_and_claude_code_waits_for_user_match_five_writes(action: str) -> None:
    assert puts_card("dalton_company_tasks", {"action": action}) is True
    assert waits_for_user(frozenset())("dalton_company_tasks", {"action": action}) is True


@pytest.mark.parametrize("action", ["list", "get", "", None, "unknown"])
def test_puts_card_ignores_read_and_invalid_actions(action: Any) -> None:
    assert puts_card("dalton_company_tasks", {"action": action}) is False
    assert waits_for_user(frozenset())("dalton_company_tasks", {"action": action}) is False


# ---------------------------------------------------------------------------
# 2. Unattended automation turn detection
# ---------------------------------------------------------------------------


def test_is_unattended_automation_turn_covers_all_markers() -> None:
    assert is_unattended_automation_turn(None) is False
    assert is_unattended_automation_turn({}) is False
    assert is_unattended_automation_turn({"configurable": {"platform": "web"}}) is False
    assert is_unattended_automation_turn({"configurable": {"automation_execution_id": "exec-1"}}) is True
    assert is_unattended_automation_turn({"configurable": {"turn_origin_automation_id": "auto-1"}}) is True
    assert is_unattended_automation_turn({"configurable": {"platform": "automation"}}) is True
    assert is_unattended_automation_turn({"configurable": {"surface": {"platform": "automation"}}}) is True


# ---------------------------------------------------------------------------
# 3. Snapshot generation across all 5 actions & gate refusals
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_build_create_snapshot_preallocates_uuid_and_sets_action_req_confirm_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_preflight_mocks(monkeypatch, planned_ws_name="每日财报追踪-2")

    call = {
        "id": TOOL_CALL_ID,
        "name": "dalton_company_tasks",
        "args": {
            "action": "create",
            "name": "每日财报追踪",
            "description": "跟踪重点公司财报",
            "instruction": "使用 dalton-richard-earnings 技能总结财报日程",
            "trigger_type": "cron",
            "cron_expression": "0 9 * * 1-5",
            "timezone": "Asia/Shanghai",
            "llm_model": "gpt-5",
            "reasoning_effort": "high",
            "notify_enabled": True,
            "notify_routes": ["feishu:chat:oc_team_1"],
        },
    }
    snap = await build_company_task_confirmation_snapshot(
        ADMIN_ID, call, config={"configurable": {"platform": "web"}}
    )
    assert snap is not None
    assert snap["tool_call_id"] == TOOL_CALL_ID
    UUID(snap["frozen_plan"]["automation_id"])
    assert snap["frozen_plan"]["planned_workspace_name"] == "每日财报追踪-2"
    assert snap["confirm_token"] == compute_company_task_confirm_token(snap["frozen_plan"])

    card = snap["card_payload"]
    assert card["name"] == "新建公司公共任务"
    assert card["tool_call_id"] == TOOL_CALL_ID
    assert card["confirm_token"] == snap["confirm_token"]
    assert card["args"]["任务名称"] == "每日财报追踪"
    assert "每日财报追踪-2" in card["args"]["执行工作区"]
    assert card["args"]["推送目标"] == "feishu:chat:oc_team_1"
    assert card["args"]["观察名单负责人"] == "未绑定（运行时将跳过个人观察名单）"
    assert card["args"]["执行指令"] == "使用 dalton-richard-earnings 技能总结财报日程"


@pytest.mark.asyncio
async def test_build_create_once_snapshot_attaches_task_timezone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_preflight_mocks(monkeypatch, planned_ws_name="临时财报检查")
    future_naive = (datetime.now(UTC) + timedelta(days=5)).strftime("%Y-%m-%dT10:30:00")

    snap = await build_company_task_confirmation_snapshot(
        ADMIN_ID,
        {
            "id": TOOL_CALL_ID,
            "name": "dalton_company_tasks",
            "args": {
                "action": "create",
                "name": "临时财报检查",
                "instruction": "检查盘后公告",
                "trigger_type": "once",
                "next_run_at": future_naive,
                "timezone": "Asia/Shanghai",
            },
        },
        config={"configurable": {}},
    )
    assert snap is not None
    assert snap["frozen_plan"]["next_run_at"].endswith("+08:00")
    assert "+08:00" in snap["card_payload"]["args"]["调度规则"]


@pytest.mark.asyncio
async def test_build_update_snapshot_renders_old_to_new_diffs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_preflight_mocks(monkeypatch, detail_row=_company_row())

    snap = await build_company_task_confirmation_snapshot(
        ADMIN_ID,
        {
            "id": TOOL_CALL_ID,
            "name": "dalton_company_tasks",
            "args": {
                "action": "update",
                "automation_id": AUTOMATION_ID,
                "name": "每日美股盘前速递",
                "cron_expression": "30 8 * * 1-5",
                "notify_enabled": False,
                "notify_routes": ["feishu:chat:oc_new_group"],
            },
        },
        config={"configurable": {}},
    )
    assert snap is not None
    assert snap["frozen_plan"]["expected_config_version"] == 3
    card = snap["card_payload"]
    assert card["name"] == "修改公司公共任务"
    assert card["confirm_token"] == snap["confirm_token"]
    assert card["args"]["任务名称"] == "每日美股早报"
    assert card["args"]["基准版本"] == "v3"
    assert card["args"]["任务名称（变更）"] == "每日美股早报 → 每日美股盘前速递"
    assert card["args"]["Cron 表达式"] == "0 8 * * 1-5 → 30 8 * * 1-5"
    assert card["args"]["推送开关"] == "开启 → 关闭"
    assert card["args"]["推送目标"] == "feishu:chat:oc_old_group → feishu:chat:oc_new_group"


@pytest.mark.asyncio
async def test_build_update_snapshot_omits_unchanged_cron_and_timezone_from_updates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex #1: when only instruction changes and the model echoes current cron/tz,
    frozen_plan.updates must exclude unchanged schedule fields so next_run_at is not pushed forward."""
    _setup_preflight_mocks(monkeypatch, detail_row=_company_row())

    snap = await build_company_task_confirmation_snapshot(
        ADMIN_ID,
        {
            "id": TOOL_CALL_ID,
            "name": "dalton_company_tasks",
            "args": {
                "action": "update",
                "automation_id": AUTOMATION_ID,
                "instruction": "新增盘前要点汇总",
                "cron_expression": "0 8 * * 1-5",
                "timezone": "Asia/Shanghai",
                "notify_enabled": True,
                "notify_routes": ["feishu:chat:oc_old_group"],
            },
        },
        config={"configurable": {}},
    )
    assert snap is not None
    assert snap["no_op"] is False
    assert snap["requires_confirmation"] is True
    updates = snap["frozen_plan"]["updates"]
    assert updates == {"instruction": "新增盘前要点汇总"}
    assert "cron_expression" not in updates
    assert "timezone" not in updates
    assert "notify_enabled" not in updates
    assert "notify_routes" not in updates

    card_args = snap["card_payload"]["args"]
    assert card_args == {
        "任务名称": "每日美股早报",
        "基准版本": "v3",
        "执行指令": "汇总隔夜重要公告 → 新增盘前要点汇总",
    }


@pytest.mark.asyncio
async def test_build_update_snapshot_includes_legacy_antigravity_effort_clear_in_card_and_updates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex r2 #1: legacy Antigravity task with stored reasoning_effort cleared on write
    must list '推理强度: high → 清空' on the card and include reasoning_effort=None in updates."""
    legacy_row = _company_row(
        llm_model="antigravity-gemini-3-pro-high",
        reasoning_effort="high",
    )
    _setup_preflight_mocks(monkeypatch, detail_row=legacy_row)
    monkeypatch.setattr(
        approval.lifecycle,
        "_reconcile_reasoning_effort",
        AsyncMock(return_value=(True, None)),
    )

    snap = await build_company_task_confirmation_snapshot(
        ADMIN_ID,
        {
            "id": TOOL_CALL_ID,
            "name": "dalton_company_tasks",
            "args": {
                "action": "update",
                "automation_id": AUTOMATION_ID,
                "instruction": "新增盘前要点汇总",
                "llm_model": "antigravity-gemini-3-pro-high",
            },
        },
        config={"configurable": {}},
    )
    assert snap is not None
    assert snap["no_op"] is False
    updates = snap["frozen_plan"]["updates"]
    assert updates == {
        "instruction": "新增盘前要点汇总",
        "reasoning_effort": None,
    }
    assert "llm_model" not in updates
    assert snap["card_payload"]["args"] == {
        "任务名称": "每日美股早报",
        "基准版本": "v3",
        "执行指令": "汇总隔夜重要公告 → 新增盘前要点汇总",
        "推理强度": "high → 清空",
    }


@pytest.mark.asyncio
async def test_build_update_snapshot_returns_structured_already_at_target_state_for_noop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex #4: valid update whose fields already match stored values returns a structured
    already_at_target_state result (no card, not a precheck failure)."""
    _setup_preflight_mocks(monkeypatch, detail_row=_company_row())

    noop = await build_company_task_confirmation_snapshot(
        ADMIN_ID,
        {
            "id": TOOL_CALL_ID,
            "name": "dalton_company_tasks",
            "args": {
                "action": "update",
                "automation_id": AUTOMATION_ID,
                "notify_enabled": True,
            },
        },
        config={"configurable": {}},
    )
    assert noop is not None
    assert noop["no_op"] is True
    assert noop["status"] == "already_at_target_state"
    assert noop["requires_confirmation"] is False
    assert noop["card_payload"] is None
    assert noop["confirm_token"] is None
    assert noop["frozen_plan"] is None
    assert noop["automation_id"] == AUTOMATION_ID
    assert noop["config_version"] == 3
    assert "已是目标状态" in noop["message"]

    # Empty update (no mutable field supplied) returns a structured precheck refusal
    empty_res = await build_company_task_confirmation_snapshot(
        ADMIN_ID,
        {
            "id": TOOL_CALL_ID,
            "name": "dalton_company_tasks",
            "args": {
                "action": "update",
                "automation_id": AUTOMATION_ID,
            },
        },
        config={"configurable": {}},
    )
    assert empty_res is not None
    assert empty_res["requires_confirmation"] is False
    assert empty_res["precheck_error_code"] == "invalid_request"
    assert empty_res["precheck_error"]
    assert empty_res["confirm_token"] is None
    assert empty_res["frozen_plan"] is None
    assert empty_res["card_payload"] is None


@pytest.mark.asyncio
async def test_build_update_snapshot_freezes_unchanged_reasoning_effort_when_model_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex r2 #1: model-touching update must freeze final reasoning_effort in frozen_plan
    even when it equals stored_effort so catalog drift cannot silently clamp on commit."""
    row = _company_row(llm_model="team-model-a", reasoning_effort="high")
    _setup_preflight_mocks(monkeypatch, detail_row=row)
    monkeypatch.setattr(
        approval.lifecycle,
        "_reconcile_reasoning_effort",
        AsyncMock(return_value=(False, "high")),
    )

    snap = await build_company_task_confirmation_snapshot(
        ADMIN_ID,
        {
            "id": TOOL_CALL_ID,
            "name": "dalton_company_tasks",
            "args": {
                "action": "update",
                "automation_id": AUTOMATION_ID,
                "llm_model": "team-model-b",
            },
        },
        config={"configurable": {}},
    )
    assert snap is not None
    assert snap["requires_confirmation"] is True
    assert snap["frozen_plan"]["updates"] == {
        "llm_model": "team-model-b",
        "reasoning_effort": "high",
    }
    assert snap["card_payload"]["args"] == {
        "任务名称": "每日美股早报",
        "基准版本": "v3",
        "模型": "team-model-a → team-model-b",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "row_status", "expected_title"),
    [
        ("pause", "active", "暂停公司公共任务"),
        ("resume", "paused", "恢复公司公共任务"),
        ("delete", "active", "删除公司公共任务（移入回收站）"),
    ],
)
async def test_build_pause_resume_delete_snapshots(
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    row_status: str,
    expected_title: str,
) -> None:
    _setup_preflight_mocks(monkeypatch, detail_row=_company_row(status=row_status))
    snap = await build_company_task_confirmation_snapshot(
        ADMIN_ID,
        {
            "id": TOOL_CALL_ID,
            "name": "dalton_company_tasks",
            "args": {"action": action, "automation_id": AUTOMATION_ID},
        },
        config={"configurable": {}},
    )
    assert snap is not None
    card = snap["card_payload"]
    assert card["name"] == expected_title
    assert card["confirm_token"] == snap["confirm_token"]
    assert card["tool_call_id"] == TOOL_CALL_ID
    assert card["args"]["任务名称"] == "每日美股早报"
    assert card["args"]["基准版本"] == "v3"
    assert "0 8 * * 1-5" in card["args"]["当前调度"]
    assert "feishu:chat:oc_old_group" in card["args"]["推送概览"]


@pytest.mark.asyncio
async def test_build_snapshot_refuses_oss_unattended_non_admin_and_capability_gap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base_call = {
        "id": TOOL_CALL_ID,
        "name": "dalton_company_tasks",
        "args": {
            "action": "create",
            "name": "测试任务",
            "instruction": "执行研究",
            "cron_expression": "0 9 * * *",
        },
    }

    # Passwordless OSS mode -> structured refusal snapshot
    _setup_preflight_mocks(monkeypatch, auth_mode="oss", tier="admin")
    oss_res = await build_company_task_confirmation_snapshot(ADMIN_ID, base_call, config={})
    assert oss_res is not None
    assert oss_res["requires_confirmation"] is False
    assert oss_res["precheck_error_code"] == "oss_auth_mode_unsupported"
    assert oss_res["confirm_token"] is None

    # Unattended automation turns -> structured refusal snapshot (all 4 markers)
    _setup_preflight_mocks(monkeypatch, auth_mode="local", tier="admin")
    for cfg in (
        {"configurable": {"automation_execution_id": "exec-99"}},
        {"configurable": {"turn_origin_automation_id": "auto-99"}},
        {"configurable": {"platform": "automation"}},
        {"configurable": {"surface": {"platform": "automation"}}},
    ):
        auto_res = await build_company_task_confirmation_snapshot(ADMIN_ID, base_call, config=cfg)
        assert auto_res is not None
        assert auto_res["requires_confirmation"] is False
        assert auto_res["precheck_error_code"] == "automation_turn_read_only"

    # Non-admin callers -> structured refusal snapshot with tier-specific code
    for tier, expected_code in (("internal", "forbidden_admin_only"), ("external", "forbidden")):
        _setup_preflight_mocks(monkeypatch, auth_mode="local", tier=tier)
        tier_res = await build_company_task_confirmation_snapshot(ADMIN_ID, base_call, config={})
        assert tier_res is not None
        assert tier_res["requires_confirmation"] is False
        assert tier_res["precheck_error_code"] == expected_code

    # Non-empty notify_routes when CHANNEL_GATEWAY capability is disabled -> structured refusal
    _setup_preflight_mocks(monkeypatch, auth_mode="local", tier="admin", channel_gateway_cap=False)
    call_with_route = copy.deepcopy(base_call)
    call_with_route["args"]["notify_routes"] = ["feishu:chat:oc_group_1"]
    cap_res = await build_company_task_confirmation_snapshot(ADMIN_ID, call_with_route, config={})
    assert cap_res is not None
    assert cap_res["requires_confirmation"] is False
    assert cap_res["precheck_error_code"] == "channel_gateway_unavailable"


# ---------------------------------------------------------------------------
# 4. StandingApprovalMiddleware.aafter_model snapshot freezing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_standing_approval_middleware_freezes_and_reuses_company_task_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_preflight_mocks(monkeypatch, auth_mode="local", tier="admin")
    mw = StandingApprovalMiddleware(user_id=ADMIN_ID)

    write_msg = AIMessage(
        content="",
        tool_calls=[
            {
                "id": TOOL_CALL_ID,
                "name": "dalton_company_tasks",
                "args": {
                    "action": "create",
                    "name": "每日财报追踪",
                    "instruction": "整理财报",
                    "cron_expression": "0 9 * * 1-5",
                },
            }
        ],
    )
    out = await mw.aafter_model({"messages": [write_msg]}, runtime=None)
    assert out is not None
    frozen = out["approval_snapshots"][TOOL_CALL_ID]
    assert frozen["tool_call_id"] == TOOL_CALL_ID
    assert frozen["card_payload"]["confirm_token"] == frozen["confirm_token"]

    # Re-entering with existing snapshot keeps the exact same planned UUID & token
    out2 = await mw.aafter_model(
        {"messages": [write_msg], "approval_snapshots": {TOOL_CALL_ID: frozen}},
        runtime=None,
    )
    assert out2 is not None
    assert out2["approval_snapshots"][TOOL_CALL_ID] == frozen

    # Read-only list/get calls produce no snapshot update
    read_msg = AIMessage(
        content="",
        tool_calls=[
            {"id": "call-list-1", "name": "dalton_company_tasks", "args": {"action": "list"}},
            {"id": "call-get-1", "name": "dalton_company_tasks", "args": {"action": "get", "automation_id": AUTOMATION_ID}},
        ],
    )
    assert await mw.aafter_model({"messages": [read_msg]}, runtime=None) is None


# ---------------------------------------------------------------------------
# 5. Channel classification (DM L2 with matching initiator vs group/invalid L3)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_channel_classifier_routes_company_task_write_dm_l2_and_group_l3() -> None:
    snap = _sample_snapshot()
    iv = {"action_requests": [{"type": COMPANY_TASK_WRITE_ACTION_TYPE, **snap["card_payload"]}]}
    snaps = {TOOL_CALL_ID: snap}

    # DM + matching frozen_plan.caller_user_id -> L2 (10-minute TTL)
    tier, action_type, reason = await channel_action_tokens.classify_interrupt_for_channel(
        cur=None,
        dalton_user_id=ADMIN_ID,
        pending_interrupt_count=1,
        interrupt_value=iv,
        approval_snapshots=snaps,
        origin_chat_type="dm",
    )
    assert tier == "L2"
    assert action_type == COMPANY_TASK_WRITE_ACTION_TYPE
    assert reason is None

    # Group chat -> L3 web-only
    tier_grp, action_type_grp, reason_grp = await channel_action_tokens.classify_interrupt_for_channel(
        cur=None,
        dalton_user_id=ADMIN_ID,
        pending_interrupt_count=1,
        interrupt_value=iv,
        approval_snapshots=snaps,
        origin_chat_type="group",
    )
    assert tier_grp == "L3"
    assert action_type_grp == COMPANY_TASK_WRITE_ACTION_TYPE
    assert reason_grp == "dm_only"

    # DM origin but group card delivery -> L3 web-only
    tier_card_grp, _, reason_card_grp = await channel_action_tokens.classify_interrupt_for_channel(
        cur=None,
        dalton_user_id=ADMIN_ID,
        pending_interrupt_count=1,
        interrupt_value=iv,
        approval_snapshots=snaps,
        origin_chat_type="dm",
        card_chat_type="group",
    )
    assert tier_card_grp == "L3"
    assert reason_card_grp == "dm_only"

    # Missing origin_chat_type -> fail closed to L3
    tier_none, _, reason_none = await channel_action_tokens.classify_interrupt_for_channel(
        cur=None,
        dalton_user_id=ADMIN_ID,
        pending_interrupt_count=1,
        interrupt_value=iv,
        approval_snapshots=snaps,
    )
    assert tier_none == "L3"
    assert reason_none == "dm_only"

    # Initiator mismatch -> L3
    tier_other, _, reason_other = await channel_action_tokens.classify_interrupt_for_channel(
        cur=None,
        dalton_user_id=OTHER_ID,
        pending_interrupt_count=1,
        interrupt_value=iv,
        approval_snapshots=snaps,
        origin_chat_type="dm",
    )
    assert tier_other == "L3"
    assert reason_other == "initiator_mismatch"


# ---------------------------------------------------------------------------
# 6. checkpoint_handler explicit branch verification
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_checkpoint_handler_approves_valid_token_without_generic_snapshot_matcher(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_local_auth(monkeypatch)
    snap = _sample_snapshot()
    _setup_checkpointer(monkeypatch, _checkpoint_tuple(snap))

    # Prove the explicit branch returns early and never falls into _snapshot_matches_action
    generic_matcher = MagicMock(side_effect=AssertionError("must not fall through to _snapshot_matches_action"))
    monkeypatch.setattr(checkpoint_handler, "_snapshot_matches_action", generic_matcher)

    req = ChatRequest(
        messages=[],
        hitl_response={
            INTERRUPT_ID: HITLResponse(
                decisions=[HITLDecision(type="approve", confirm_token=snap["confirm_token"])]
            )
        },
    )
    settled = await settle_resume_request(
        THREAD_ID,
        req,
        principal=Principal(user_id=ADMIN_ID, auth="session"),
        raw_request=_make_raw_request(),
        thread_meta={"user_id": ADMIN_ID, "workspace_owner_id": ADMIN_ID},
    )
    assert settled.hitl_response is not None
    entry = settled.hitl_response[INTERRUPT_ID]
    assert entry.scope_changed is False
    assert entry.decisions[0].type == "approve"
    assert entry.decisions[0].confirm_token == snap["confirm_token"]
    generic_matcher.assert_not_called()


def test_verify_company_task_interrupt_resume_accepts_dict_answer_and_rejects_tampered_plan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_local_auth(monkeypatch)
    snap = _sample_snapshot()
    action_req = {"type": COMPANY_TASK_WRITE_ACTION_TYPE, **snap["card_payload"]}
    principal = Principal(user_id=ADMIN_ID, auth="session")
    raw_req = _make_raw_request()

    # Plain dict answer works identically to HITLResponse model
    assert (
        verify_company_task_interrupt_resume(
            action_req,
            {"decisions": [{"type": "approve", "confirm_token": snap["confirm_token"]}]},
            snapshot=snap,
            principal=principal,
            raw_request=raw_req,
        )
        is True
    )

    # Tampered frozen_plan (snapshot token still matches action_req & answer, but recomputation fails)
    tampered = copy.deepcopy(snap)
    tampered["frozen_plan"]["action"] = "delete"
    with pytest.raises(HTTPException) as exc_info:
        verify_company_task_interrupt_resume(
            action_req,
            {"decisions": [{"type": "approve", "confirm_token": snap["confirm_token"]}]},
            snapshot=tampered,
            principal=principal,
            raw_request=raw_req,
        )
    assert exc_info.value.status_code == 403
    assert exc_info.value.detail["code"] == "confirm_token_mismatch"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_token",
    [None, "", "wrong-token-000", "中文令牌-非法", "🚀非ASCII令牌"],
)
async def test_checkpoint_handler_rejects_missing_or_mismatched_confirm_token(
    monkeypatch: pytest.MonkeyPatch,
    bad_token: str | None,
) -> None:
    _configure_local_auth(monkeypatch)
    snap = _sample_snapshot()
    _setup_checkpointer(monkeypatch, _checkpoint_tuple(snap))

    req = ChatRequest(
        messages=[],
        hitl_response={
            INTERRUPT_ID: HITLResponse(
                decisions=[HITLDecision(type="approve", confirm_token=bad_token)]
            )
        },
    )
    with pytest.raises(HTTPException) as exc_info:
        await settle_resume_request(
            THREAD_ID,
            req,
            principal=Principal(user_id=ADMIN_ID, auth="session"),
            raw_request=_make_raw_request(),
            thread_meta={"user_id": ADMIN_ID, "workspace_owner_id": ADMIN_ID},
        )
    assert exc_info.value.status_code == 403
    assert exc_info.value.detail["code"] == "confirm_token_mismatch"


@pytest.mark.asyncio
@pytest.mark.parametrize("pad", ["\u00a0", "\u200b", "\u3000"])
async def test_checkpoint_handler_rejects_valid_token_padded_with_non_ascii_whitespace(
    monkeypatch: pytest.MonkeyPatch,
    pad: str,
) -> None:
    """Codex r2 #3: non-ASCII whitespace (e.g. U+00A0) around a valid token must NOT be stripped
    and must fail with 403 confirm_token_mismatch."""
    _configure_local_auth(monkeypatch)
    snap = _sample_snapshot()
    _setup_checkpointer(monkeypatch, _checkpoint_tuple(snap))

    for padded in (f"{pad}{snap['confirm_token']}{pad}", f"{snap['confirm_token']}{pad}"):
        req = ChatRequest(
            messages=[],
            hitl_response={
                INTERRUPT_ID: HITLResponse(
                    decisions=[HITLDecision(type="approve", confirm_token=padded)]
                )
            },
        )
        with pytest.raises(HTTPException) as exc_info:
            await settle_resume_request(
                THREAD_ID,
                req,
                principal=Principal(user_id=ADMIN_ID, auth="session"),
                raw_request=_make_raw_request(),
                thread_meta={"user_id": ADMIN_ID, "workspace_owner_id": ADMIN_ID},
            )
        assert exc_info.value.status_code == 403
        assert exc_info.value.detail["code"] == "confirm_token_mismatch"


@pytest.mark.asyncio
async def test_checkpoint_handler_rewrites_missing_or_drifted_snapshot_to_scope_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_local_auth(monkeypatch)
    snap = _sample_snapshot()

    # Case A: missing snapshot in checkpoint
    _setup_checkpointer(monkeypatch, _checkpoint_tuple(snap, include_snapshot=False))
    req = ChatRequest(
        messages=[],
        hitl_response={
            INTERRUPT_ID: HITLResponse(
                decisions=[HITLDecision(type="approve", confirm_token=snap["confirm_token"])]
            )
        },
    )
    settled = await settle_resume_request(
        THREAD_ID,
        req,
        principal=Principal(user_id=ADMIN_ID, auth="session"),
        raw_request=_make_raw_request(),
        thread_meta={"user_id": ADMIN_ID, "workspace_owner_id": ADMIN_ID},
    )
    assert settled.hitl_response is not None
    assert settled.hitl_response[INTERRUPT_ID].scope_changed is True

    # Case B: snapshot confirm_token disagrees with action_req confirm_token
    drifted = copy.deepcopy(snap)
    drifted["confirm_token"] = "different-token"
    _setup_checkpointer(
        monkeypatch,
        _checkpoint_tuple(
            drifted,
            action_req_override={"type": COMPANY_TASK_WRITE_ACTION_TYPE, **snap["card_payload"]},
        ),
    )
    settled_drifted = await settle_resume_request(
        THREAD_ID,
        req,
        principal=Principal(user_id=ADMIN_ID, auth="session"),
        raw_request=_make_raw_request(),
        thread_meta={"user_id": ADMIN_ID, "workspace_owner_id": ADMIN_ID},
    )
    assert settled_drifted.hitl_response is not None
    assert settled_drifted.hitl_response[INTERRUPT_ID].scope_changed is True


@pytest.mark.asyncio
async def test_checkpoint_handler_allows_explicit_reject_even_without_snapshot_or_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_local_auth(monkeypatch)
    snap = _sample_snapshot()
    _setup_checkpointer(monkeypatch, _checkpoint_tuple(snap, include_snapshot=False))

    req = ChatRequest(
        messages=[],
        hitl_response={
            INTERRUPT_ID: HITLResponse(
                decisions=[HITLDecision(type="reject", message="暂不暂停")]
            )
        },
    )
    settled = await settle_resume_request(
        THREAD_ID,
        req,
        principal=Principal(user_id=ADMIN_ID, auth="session"),
        raw_request=_make_raw_request(),
        thread_meta={"user_id": ADMIN_ID, "workspace_owner_id": ADMIN_ID},
    )
    assert settled.hitl_response is not None
    entry = settled.hitl_response[INTERRUPT_ID]
    assert entry.scope_changed is False
    assert entry.decisions[0].type == "reject"
    assert entry.decisions[0].message == "暂不暂停"


@pytest.mark.asyncio
async def test_checkpoint_handler_rejects_non_initiator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_local_auth(monkeypatch)
    snap = _sample_snapshot()
    _setup_checkpointer(monkeypatch, _checkpoint_tuple(snap))

    req = ChatRequest(
        messages=[],
        hitl_response={
            INTERRUPT_ID: HITLResponse(
                decisions=[HITLDecision(type="approve", confirm_token=snap["confirm_token"])]
            )
        },
    )
    with pytest.raises(HTTPException) as exc_info:
        await settle_resume_request(
            THREAD_ID,
            req,
            principal=Principal(user_id=OTHER_ID, auth="session"),
            raw_request=_make_raw_request(),
            thread_meta={"user_id": ADMIN_ID, "workspace_owner_id": ADMIN_ID},
        )
    assert exc_info.value.status_code == 403
    assert exc_info.value.detail["code"] == "confirm_initiator_mismatch"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("principal", "headers", "platform", "external_thread_id"),
    [
        (Principal(user_id=ADMIN_ID, auth="service"), {}, None, None),
        (Principal(user_id=ADMIN_ID, auth="computer", computer_id="comp-1"), {}, None, None),
        (Principal(user_id=ADMIN_ID, auth="oauth"), {}, None, None),
        (Principal(user_id=ADMIN_ID, auth="pat"), {}, None, None),
        (Principal(user_id=ADMIN_ID, auth="session"), {"X-Service-Token": "svc-secret"}, None, None),
        (Principal(user_id=ADMIN_ID, auth="session"), {}, "feishu", None),
        (Principal(user_id=ADMIN_ID, auth="session"), {}, None, "ext-thread-1"),
        (Principal(user_id=ADMIN_ID, auth="session"), {}, "automation", None),
    ],
)
async def test_checkpoint_handler_rejects_non_web_session_and_automation_platform(
    monkeypatch: pytest.MonkeyPatch,
    principal: Principal,
    headers: dict[str, str],
    platform: str | None,
    external_thread_id: str | None,
) -> None:
    _configure_local_auth(monkeypatch)
    snap = _sample_snapshot()
    _setup_checkpointer(monkeypatch, _checkpoint_tuple(snap))

    req = ChatRequest(
        messages=[],
        platform=platform,
        external_thread_id=external_thread_id,
        hitl_response={
            INTERRUPT_ID: HITLResponse(
                decisions=[HITLDecision(type="approve", confirm_token=snap["confirm_token"])]
            )
        },
    )
    with pytest.raises(HTTPException) as exc_info:
        await settle_resume_request(
            THREAD_ID,
            req,
            principal=principal,
            raw_request=_make_raw_request(headers),
            thread_meta={"user_id": ADMIN_ID, "workspace_owner_id": ADMIN_ID},
        )
    assert exc_info.value.status_code == 403
    assert exc_info.value.detail["code"] == "web_session_required"


@pytest.mark.asyncio
async def test_checkpoint_handler_rejects_oss_auth_mode_with_or_without_owner_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snap = _sample_snapshot()
    _setup_checkpointer(monkeypatch, _checkpoint_tuple(snap))
    monkeypatch.setattr("src.config.settings.HOST_MODE", "oss")
    monkeypatch.setattr("src.dalton.auth.is_dalton_supabase_auth_enabled", lambda: False)
    monkeypatch.setattr("src.dalton.settings.get_dalton_auth_mode", lambda: "oss")
    monkeypatch.setattr(approval, "get_dalton_auth_mode", lambda: "oss")

    req = ChatRequest(
        messages=[],
        hitl_response={
            INTERRUPT_ID: HITLResponse(
                decisions=[HITLDecision(type="approve", confirm_token=snap["confirm_token"])]
            )
        },
    )

    # Passwordless OSS (no LANGALPHA_OWNER_SECRET) -> web_session_required
    monkeypatch.delenv(owner_requests.OWNER_SECRET_ENV, raising=False)
    with pytest.raises(HTTPException) as exc_no_secret:
        await settle_resume_request(
            THREAD_ID,
            req,
            principal=Principal(user_id=ADMIN_ID, auth="session"),
            raw_request=_make_raw_request(),
            thread_meta={"user_id": ADMIN_ID, "workspace_owner_id": ADMIN_ID},
        )
    assert exc_no_secret.value.status_code == 403
    assert exc_no_secret.value.detail["code"] == "web_session_required"

    # OSS with valid desktop owner header -> still refused as oss_auth_mode_unsupported
    secret = "desktop-owner-secret"
    monkeypatch.setenv(owner_requests.OWNER_SECRET_ENV, secret)
    with pytest.raises(HTTPException) as exc_oss:
        await settle_resume_request(
            THREAD_ID,
            req,
            principal=Principal(user_id=ADMIN_ID, auth="session"),
            raw_request=_make_raw_request({"x-langalpha-owner": secret}),
            thread_meta={"user_id": ADMIN_ID, "workspace_owner_id": ADMIN_ID},
        )
    assert exc_oss.value.status_code == 403
    assert exc_oss.value.detail["code"] == "oss_auth_mode_unsupported"


@pytest.mark.asyncio
async def test_checkpoint_handler_rejects_unknown_pending_interrupt_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_local_auth(monkeypatch)
    snap = _sample_snapshot()
    _setup_checkpointer(monkeypatch, _checkpoint_tuple(snap))

    req = ChatRequest(
        messages=[],
        hitl_response={
            "stale-interrupt-id": HITLResponse(
                decisions=[HITLDecision(type="approve", confirm_token=snap["confirm_token"])]
            )
        },
    )
    with pytest.raises(HTTPException) as exc_info:
        await settle_resume_request(
            THREAD_ID,
            req,
            principal=Principal(user_id=ADMIN_ID, auth="session"),
            raw_request=_make_raw_request(),
            thread_meta={"user_id": ADMIN_ID, "workspace_owner_id": ADMIN_ID},
        )
    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["code"] == "scope_changed"


@pytest.mark.asyncio
async def test_tab_b_stale_approval_after_tab_a_consumed_returns_409_scope_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex #2: after Tab A approves and consumes the card, Tab B replaying the old card
    (without checkpoint_id, with a different request_key, even when guarded_by_id is empty)
    must always be refused with 409 scope_changed."""
    _configure_local_auth(monkeypatch)
    snap = _sample_snapshot()
    cp1 = _checkpoint_tuple(snap)
    cp_mock = _setup_checkpointer(monkeypatch, cp1)

    tab_a_req = ChatRequest(
        messages=[],
        request_key="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
        hitl_response={
            INTERRUPT_ID: HITLResponse(
                decisions=[HITLDecision(type="approve", confirm_token=snap["confirm_token"])],
                order_decisions={
                    COMPANY_TASK_WRITE_ACTION_TYPE: HITLDecision(
                        type="approve", confirm_token=snap["confirm_token"]
                    )
                },
            )
        },
    )
    settled_a = await settle_resume_request(
        THREAD_ID,
        tab_a_req,
        principal=Principal(user_id=ADMIN_ID, auth="session"),
        raw_request=_make_raw_request(),
        thread_meta={"user_id": ADMIN_ID, "workspace_owner_id": ADMIN_ID},
    )
    assert settled_a.hitl_response is not None
    assert settled_a.hitl_response[INTERRUPT_ID].scope_changed is False

    # First successful resume marks the snapshot consumed on the checkpoint
    consumed_snap = cp1.checkpoint["channel_values"]["approval_snapshots"][TOOL_CALL_ID]
    assert consumed_snap["consumed"] is True
    assert consumed_snap["consumed_interrupt_id"] == INTERRUPT_ID

    tab_b_web_req = ChatRequest(
        messages=[],
        request_key="bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
        hitl_response={
            INTERRUPT_ID: HITLResponse(
                decisions=[HITLDecision(type="approve", confirm_token=snap["confirm_token"])],
                order_decisions={
                    COMPANY_TASK_WRITE_ACTION_TYPE: HITLDecision(
                        type="approve", confirm_token=snap["confirm_token"]
                    )
                },
            )
        },
    )

    # Case 1: Tab B replays while cp1 is still returned (snapshot already marked consumed)
    with pytest.raises(HTTPException) as exc_same_cp:
        await settle_resume_request(
            THREAD_ID,
            tab_b_web_req,
            principal=Principal(user_id=ADMIN_ID, auth="session"),
            raw_request=_make_raw_request(),
            thread_meta={"user_id": ADMIN_ID, "workspace_owner_id": ADMIN_ID},
        )
    assert exc_same_cp.value.status_code == 409
    assert exc_same_cp.value.detail["code"] == "scope_changed"

    # Case 2: Tab A's resumed run completed -> cp2 has NO pending_writes (guarded_by_id == {})
    # and even no approval_snapshots left (e.g. overwritten by a subsequent turn)
    cp2_empty = SimpleNamespace(
        config={"configurable": {"checkpoint_id": "cp-after-consume"}},
        checkpoint={"channel_values": {}},
        pending_writes=[],
    )
    cp_mock.aget_tuple.return_value = cp2_empty
    with pytest.raises(HTTPException) as exc_after_done:
        await settle_resume_request(
            THREAD_ID,
            tab_b_web_req,
            principal=Principal(user_id=ADMIN_ID, auth="session"),
            raw_request=_make_raw_request(),
            thread_meta={"user_id": ADMIN_ID, "workspace_owner_id": ADMIN_ID},
        )
    assert exc_after_done.value.status_code == 409
    assert exc_after_done.value.detail["code"] == "scope_changed"

    # Case 3: cp2 has empty pending_writes and keeps consumed snapshot; direct caller omits order_decisions
    cp2_with_consumed = SimpleNamespace(
        config={"configurable": {"checkpoint_id": "cp-after-consume-2"}},
        checkpoint={"channel_values": {"approval_snapshots": {TOOL_CALL_ID: consumed_snap}}},
        pending_writes=[],
    )
    cp_mock.aget_tuple.return_value = cp2_with_consumed
    tab_b_no_order_req = ChatRequest(
        messages=[],
        request_key="cccccccc-cccc-4ccc-8ccc-cccccccccccc",
        hitl_response={
            INTERRUPT_ID: HITLResponse(
                decisions=[HITLDecision(type="approve", confirm_token=snap["confirm_token"])]
            )
        },
    )
    with pytest.raises(HTTPException) as exc_direct:
        await settle_resume_request(
            THREAD_ID,
            tab_b_no_order_req,
            principal=Principal(user_id=ADMIN_ID, auth="session"),
            raw_request=_make_raw_request(),
            thread_meta={"user_id": ADMIN_ID, "workspace_owner_id": ADMIN_ID},
        )
    assert exc_direct.value.status_code == 409
    assert exc_direct.value.detail["code"] == "scope_changed"

    # Case 4: newest checkpoint is None, web payload still targets dalton_company_task_write
    cp_mock.aget_tuple.return_value = None
    with pytest.raises(HTTPException) as exc_no_cp:
        await settle_resume_request(
            THREAD_ID,
            tab_b_web_req,
            principal=Principal(user_id=ADMIN_ID, auth="session"),
            raw_request=_make_raw_request(),
            thread_meta={"user_id": ADMIN_ID, "workspace_owner_id": ADMIN_ID},
        )
    assert exc_no_cp.value.status_code == 409
    assert exc_no_cp.value.detail["code"] == "scope_changed"

    # Case 5 (non-regression): later unrelated ask_user_question on cp with consumed snapshot still works
    q_intr = SimpleNamespace(
        id="intr-question-1",
        value={"action_requests": [{"type": "ask_user_question", "question": "Continue?"}]},
    )
    cp_with_question = SimpleNamespace(
        config={"configurable": {"checkpoint_id": "cp-question"}},
        checkpoint={"channel_values": {"approval_snapshots": {TOOL_CALL_ID: consumed_snap}}},
        pending_writes=[("task-2", "__interrupt__", [q_intr])],
    )
    cp_mock.aget_tuple.return_value = cp_with_question
    q_req = ChatRequest(
        messages=[],
        hitl_response={
            "intr-question-1": HITLResponse(decisions=[HITLDecision(type="approve")])
        },
    )
    settled_q = await settle_resume_request(
        THREAD_ID,
        q_req,
        principal=Principal(user_id=ADMIN_ID, auth="session"),
        raw_request=_make_raw_request(),
        thread_meta={"user_id": ADMIN_ID, "workspace_owner_id": ADMIN_ID},
    )
    assert settled_q.hitl_response is not None
    assert settled_q.hitl_response["intr-question-1"].scope_changed is False
