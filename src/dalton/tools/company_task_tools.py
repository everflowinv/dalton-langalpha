"""Direct Chief of Staff tool ``dalton_company_tasks`` for company agent automations.

Implements §3, §4, and §6 of ``docs/dalton/design/company-tasks-via-chief-of-staff.md``:
- Read actions (``list``, ``get``) are available to internal members and admins
  (including unattended automation turns and passwordless ``oss`` mode) and denied
  to external members.
- Write actions (``create``, ``update``, ``pause``, ``resume``, ``delete``) are
  restricted to admins in interactive, non-``oss`` turns, consume the structured
  preflight/confirmation snapshot prepared by ``StandingApprovalMiddleware``,
  pause on ``hitl_confirm``, re-check unattended-turn and ``confirm_token``
  invariants after approval, and execute strictly from ``frozen_plan`` via
  ``*_for_admin`` service helpers.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping, Sequence
from typing import Annotated, Any, Literal, cast

from fastapi import HTTPException
from langchain_core.messages import ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, tool
from langgraph.errors import GraphBubbleUp
from langgraph.prebuilt import InjectedState
from langgraph.types import Command
from pydantic import BaseModel, ValidationError

from src.dalton.company_identity import is_company_system_user
from src.dalton.confirm_tokens import verify_confirm_token
from src.dalton.services import company_agent_writes as writes
from src.dalton.services.company_automations import (
    ALLOWED_APPROVED_VIA,
    ApprovedVia,
    automation_history_context,
)
from src.dalton.services.company_task_approval import (
    AUTOMATION_TURN_READ_ONLY_MESSAGE,
    COMPANY_TASK_TOOL_NAME,
    COMPANY_TASK_WRITE_ACTION_TYPE,
    COMPANY_TASK_WRITE_ACTIONS,
    FORBIDDEN_MESSAGE,
    NEEDS_COMPUTER_MESSAGE,
    OSS_UNSUPPORTED_MESSAGE,
    build_company_task_confirmation_snapshot,
    compute_company_task_confirm_token,
    extract_decision_confirm_token,
    extract_http_error,
    is_unattended_automation_turn,
)
from src.dalton.services.company_task_read import scrub_company_agent_row
from src.dalton.settings import get_dalton_auth_mode
from src.dalton.tools.knowledge_tools import _extract_run_identity
from harness.agent.wire import rejection_feedback
from src.server.services.automations import lifecycle
from src.server.contracts.computer_errors import NeedsComputer
from src.tools.secretary._commands import (
    InjectedToolCallId,
    decline_command,
    hitl_confirm,
)
from src.tools.secretary.approvals import approval_snapshot

logger = logging.getLogger(__name__)

CompanyTaskActionLiteral = Literal[
    "list", "get", "create", "update", "pause", "resume", "delete"
]
CompanyTaskListStatusLiteral = Literal["active", "paused", "disabled", "attention"]
CompanyTaskTriggerLiteral = Literal["cron", "once"]

_READ_ACTIONS: frozenset[str] = frozenset({"list", "get"})
_ALLOWED_UPDATE_FIELDS: frozenset[str] = frozenset(
    {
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
    }
)

_SCOPE_CHANGED_MESSAGE = (
    "待确认的公司公共任务或上下文已变化，已取消本次写入，请重新发起确认。"
)
_CONFIRM_TOKEN_MISMATCH_MESSAGE = (
    "确认凭据与待确认的公司公共任务变更不匹配，已取消本次写入，请重新发起确认。"
)
_PRECHECK_FAILED_FALLBACK_MESSAGE = (
    "公司公共任务写入校验未通过，请核对参数与权限后重试。"
)


def _json_safe(data: Any) -> Any:
    return json.loads(json.dumps(data, ensure_ascii=False, default=str))


def _serialize_automation(obj: Any) -> dict[str, Any]:
    if isinstance(obj, BaseModel):
        return obj.model_dump(mode="json")
    if isinstance(obj, Mapping):
        try:
            return writes.company_agent_write_response(obj).model_dump(mode="json")
        except ValidationError:
            return _json_safe(dict(scrub_company_agent_row(obj)))
    return _json_safe(obj)


def _tool_command(
    payload: Mapping[str, Any],
    tool_call_id: str,
    *,
    message_status: str | None = None,
) -> Command:
    msg_kwargs: dict[str, Any] = {}
    if message_status is not None:
        msg_kwargs["status"] = message_status
    return Command(
        update={
            "messages": [
                ToolMessage(
                    content=json.dumps(dict(payload), ensure_ascii=False, default=str),
                    tool_call_id=tool_call_id,
                    name=COMPANY_TASK_TOOL_NAME,
                    **msg_kwargs,
                ),
            ],
        }
    )


def _error_command(
    error: str,
    message: str,
    tool_call_id: str,
    *,
    message_status: str | None = None,
    **extra: Any,
) -> Command:
    payload: dict[str, Any] = {
        "ok": False,
        "success": False,
        "error": error,
        "code": error,
        "message": message,
    }
    payload.update(extra)
    return _tool_command(payload, tool_call_id, message_status=message_status)


def _reconfirmation_effort_command(detail_msg: str, tool_call_id: str) -> Command:
    return _error_command(
        "scope_changed",
        f"待确认的推理强度已超出当前模型目录支持范围，已取消本次写入，请重新发起确认（{detail_msg}）。",
        tool_call_id,
        message_status="error",
        requires_reconfirmation=True,
        reason="reasoning_effort_unavailable",
    )


async def _execute_frozen_plan(
    frozen_plan: Mapping[str, Any],
    *,
    tool_call_id: str,
    approved_via: ApprovedVia = "web",
) -> Command:
    """Execute one approved write strictly from the server-frozen ``frozen_plan``."""
    plan_action = str(frozen_plan.get("action") or "").strip().lower()
    actor_uid = str(frozen_plan.get("caller_user_id") or "").strip()
    target_id = str(frozen_plan.get("automation_id") or "").strip()

    try:
        with automation_history_context(approved_via=approved_via):
            if plan_action == "create":
                row = await writes.create_company_agent_for_admin(
                    actor_uid,
                    name=str(frozen_plan["name"]),
                    instruction=str(frozen_plan["instruction"]),
                    trigger_type=str(frozen_plan.get("trigger_type") or "cron"),
                    cron_expression=frozen_plan.get("cron_expression"),
                    next_run_at=frozen_plan.get("next_run_at"),
                    timezone=frozen_plan.get("timezone"),
                    description=frozen_plan.get("description"),
                    llm_model=frozen_plan.get("llm_model"),
                    reasoning_effort=frozen_plan.get("reasoning_effort"),
                    notify_enabled=bool(frozen_plan.get("notify_enabled", True)),
                    notify_routes=frozen_plan.get("notify_routes"),
                    watchlist_owner_user_id=frozen_plan.get("watchlist_owner_user_id"),
                    workspace_id=frozen_plan.get("workspace_id"),
                    planned_automation_id=target_id,
                    planned_workspace_name=frozen_plan.get("planned_workspace_name"),
                )
                data = _serialize_automation(row)
                return _tool_command(
                    {
                        "ok": True,
                        "success": True,
                        "action": "create",
                        "automation": data,
                        "automation_id": data.get("automation_id") or target_id,
                        "config_version": data.get("config_version"),
                    },
                    tool_call_id,
                )

            expected_cv = frozen_plan.get("expected_config_version")
            if (
                not isinstance(expected_cv, int)
                or isinstance(expected_cv, bool)
                or expected_cv < 1
            ):
                return _error_command(
                    "scope_changed",
                    _SCOPE_CHANGED_MESSAGE,
                    tool_call_id,
                    message_status="error",
                )

            if plan_action == "update":
                raw_updates = frozen_plan.get("updates")
                if not isinstance(raw_updates, Mapping) or not raw_updates:
                    return _error_command(
                        "scope_changed",
                        _SCOPE_CHANGED_MESSAGE,
                        tool_call_id,
                        message_status="error",
                    )
                update_kwargs = {
                    key: value
                    for key, value in raw_updates.items()
                    if key in _ALLOWED_UPDATE_FIELDS
                }
                if not update_kwargs:
                    return _error_command(
                        "scope_changed",
                        _SCOPE_CHANGED_MESSAGE,
                        tool_call_id,
                        message_status="error",
                    )
                row = await writes.update_company_agent_for_admin(
                    actor_uid,
                    target_id,
                    expected_config_version=expected_cv,
                    **update_kwargs,
                )
                data = _serialize_automation(row)
                return _tool_command(
                    {
                        "ok": True,
                        "success": True,
                        "action": "update",
                        "automation": data,
                        "automation_id": data.get("automation_id") or target_id,
                        "config_version": data.get("config_version"),
                    },
                    tool_call_id,
                )

            if plan_action == "pause":
                row = await writes.pause_company_agent_for_admin(
                    actor_uid,
                    target_id,
                    expected_config_version=expected_cv,
                )
                data = _serialize_automation(row)
                return _tool_command(
                    {
                        "ok": True,
                        "success": True,
                        "action": "pause",
                        "automation": data,
                        "automation_id": data.get("automation_id") or target_id,
                        "config_version": data.get("config_version"),
                    },
                    tool_call_id,
                )

            if plan_action == "resume":
                row = await writes.resume_company_agent_for_admin(
                    actor_uid,
                    target_id,
                    expected_config_version=expected_cv,
                )
                data = _serialize_automation(row)
                return _tool_command(
                    {
                        "ok": True,
                        "success": True,
                        "action": "resume",
                        "automation": data,
                        "automation_id": data.get("automation_id") or target_id,
                        "config_version": data.get("config_version"),
                    },
                    tool_call_id,
                )

            if plan_action == "delete":
                deleted = await writes.delete_company_agent_for_admin(
                    actor_uid,
                    target_id,
                    expected_config_version=expected_cv,
                )
                data = _serialize_automation(deleted)
                return _tool_command(
                    {
                        "ok": True,
                        "success": True,
                        "action": "delete",
                        "automation": data,
                        "automation_id": data.get("automation_id") or target_id,
                        "config_version": data.get("config_version"),
                    },
                    tool_call_id,
                )
    except HTTPException as exc:
        code, msg = extract_http_error(exc)
        if code == "reasoning_effort_unavailable":
            return _reconfirmation_effort_command(msg, tool_call_id)
        return _error_command(code, msg, tool_call_id)
    except lifecycle.AutomationRefusal as exc:
        if exc.field == "reasoning_effort":
            return _reconfirmation_effort_command(str(exc), tool_call_id)
        return _error_command("invalid_request", str(exc), tool_call_id)

    return _error_command(
        "scope_changed",
        _SCOPE_CHANGED_MESSAGE,
        tool_call_id,
        message_status="error",
    )


def create_company_task_tools() -> list[BaseTool]:
    """Build ``[dalton_company_tasks]`` for the Chief of Staff role."""

    @tool(COMPANY_TASK_TOOL_NAME)
    async def dalton_company_tasks(
        action: CompanyTaskActionLiteral,
        automation_id: str | None = None,
        status: CompanyTaskListStatusLiteral | None = None,
        limit: int = 50,
        offset: int = 0,
        name: str | None = None,
        description: str | None = None,
        instruction: str | None = None,
        trigger_type: CompanyTaskTriggerLiteral | None = None,
        cron_expression: str | None = None,
        next_run_at: str | None = None,
        timezone: str | None = None,
        llm_model: str | None = None,
        reasoning_effort: str | None = None,
        notify_enabled: bool | None = None,
        notify_routes: list[str] | None = None,
        watchlist_owner_user_id: str | None = None,
        workspace_id: str | None = None,
        *,
        config: RunnableConfig = None,  # type: ignore[assignment]
        state: Annotated[dict[str, Any] | None, InjectedState] = None,
        tool_call_id: Annotated[str, InjectedToolCallId] = "",
    ) -> Command:
        """查看或管理公司公共任务（智能体定时任务）。
        系统数据脚本任务（`data:*`）使用 `dalton_system_jobs`；个人或单股覆盖任务使用 `dalton_schedule_automation`。

        权限与确认：内部成员与管理员可调用 `list` / `get`；写操作（`create` / `update` / `pause` / `resume` / `delete`）仅限管理员在交互对话中调用，每次均弹出确认卡片，由管理员在网页确认后生效。

        Args:
            action: 操作类型：`list`（分页列表）、`get`（详情与最近执行）、`create`（新建）、`update`（修改配置或推送目标）、`pause`（暂停）、`resume`（恢复）、`delete`（移入回收站）。
            automation_id: 目标公司公共任务 UUID（通用唯一识别码；除 `list` / `create` 外必填）。
            status: `list` 可选筛选：`active`（运行中）、`paused`（已暂停）、`disabled`（已停用）、`attention`（需关注）。
            limit: `list` 每页条数（1–100，默认 50）。
            offset: `list` 分页偏移量（默认 0）。
            name: 任务名称（`create` 必填，`update` 可选，最长 255 字符）。
            description: 任务简要说明（可选，`update` 传空字符串 `""` 清空）。
            instruction: 任务运行时执行的完整提示词指令（`create` 必填，`update` 可选）。
            trigger_type: 触发方式，仅 `create` 时设置：`cron`（默认，周期执行）或 `once`（单次执行），创建后保持不变。
            cron_expression: 标准 5 段 Cron（定时表达式），`trigger_type="cron"` 时使用。
            next_run_at: 单次运行时间，采用含具体时刻的 ISO 8601（国际标准日期时间）格式（`trigger_type="once"` 时使用，须晚于当前时间；未带时区偏移时按任务 `timezone` 解析）。
            timezone: IANA（标准区域时区）名称（`create` 省略时用部署默认时区，`update` 省略保留原值）。
            llm_model: 系统或团队目录中的可用模型名称（`create` 省略时用默认模型，`update` 传 `"clear"` 恢复默认）。
            reasoning_effort: 推理强度：`none` / `minimal` / `low` / `medium` / `high` / `xhigh` / `max`（`update` 传 `"clear"` 恢复默认）。
            notify_enabled: 是否开启任务完成推送（`create` 默认 `True`）。
            notify_routes: 推送目标列表（如 `feishu:chat:oc_*`、`feishu:user:ou_*`、`discord:channel:*`、`discord:user:*`、`weixin:user:*`，最多 20 个，传 `[]` 清空；填写非空推送目标须部署已启用渠道网关）。
            watchlist_owner_user_id: 观察名单类技能绑定的在职内部成员或管理员用户 ID（`user_id`；`update` 传空字符串 `""` 清空）。
            workspace_id: `create` 时可选，指定已有的公司专属工作区 UUID；省略时自动创建同名公司工作区。

        Returns:
            包含 `ok`、任务配置详情、`config_version`（配置版本号）或拒绝原因的 JSON 结果。

        收到 `user_declined`（管理员取消确认）或 `forbidden*`（无操作权限）时，直接向用户说明原因并结束本次写入。
        """
        caller_user_id, _, _, _ = _extract_run_identity(config)
        if not caller_user_id or is_company_system_user(caller_user_id):
            return _error_command(
                "forbidden",
                FORBIDDEN_MESSAGE,
                tool_call_id,
            )

        act = str(action or "").strip().lower()
        try:
            if act in _READ_ACTIONS:
                if act == "list":
                    res = await writes.list_company_agents_for_cos(
                        caller_user_id,
                        status=status,
                        limit=limit,
                        offset=offset,
                    )
                    items = [_serialize_automation(a) for a in res.get("automations") or []]
                    return _tool_command(
                        {
                            "ok": True,
                            "success": True,
                            "action": "list",
                            "automations": items,
                            "total": res.get("total", len(items)),
                            "limit": res.get("limit", limit),
                            "offset": res.get("offset", offset),
                            "truncated": bool(res.get("truncated")),
                        },
                        tool_call_id,
                    )
                resp = await writes.get_company_agent_for_cos(
                    caller_user_id,
                    automation_id or "",
                )
                data = _serialize_automation(resp)
                return _tool_command(
                    {
                        "ok": True,
                        "success": True,
                        "action": "get",
                        "automation": data,
                        "automation_id": data.get("automation_id"),
                        "config_version": data.get("config_version"),
                    },
                    tool_call_id,
                )

            if act not in COMPANY_TASK_WRITE_ACTIONS:
                return _error_command(
                    "invalid_action",
                    f"action={action!r} 须为 list / get / create / update / pause / resume / delete 之一。",
                    tool_call_id,
                )

            # First gate for writes: passwordless OSS mode never pops a card or writes.
            if get_dalton_auth_mode() == "oss":
                return _error_command(
                    "oss_auth_mode_unsupported",
                    OSS_UNSUPPORTED_MESSAGE,
                    tool_call_id,
                )

            snap = approval_snapshot(state, tool_call_id)
            if snap is None:
                # Middleware did not persist a snapshot (e.g. direct invocation without
                # StandingApprovalMiddleware). Run the single shared preflight so refusal
                # codes/messages stay identical, and still require a persisted snapshot
                # before popping a card or writing.
                precheck = await build_company_task_confirmation_snapshot(
                    caller_user_id,
                    {
                        "id": tool_call_id,
                        "name": COMPANY_TASK_TOOL_NAME,
                        "args": {
                            "action": act,
                            "automation_id": automation_id,
                            "name": name,
                            "description": description,
                            "instruction": instruction,
                            "trigger_type": trigger_type,
                            "cron_expression": cron_expression,
                            "next_run_at": next_run_at,
                            "timezone": timezone,
                            "llm_model": llm_model,
                            "reasoning_effort": reasoning_effort,
                            "notify_enabled": notify_enabled,
                            "notify_routes": notify_routes,
                            "watchlist_owner_user_id": watchlist_owner_user_id,
                            "workspace_id": workspace_id,
                        },
                    },
                    config=config,
                )
                if isinstance(precheck, Mapping):
                    if precheck.get("precheck_error_code") or precheck.get("precheck_error"):
                        return _error_command(
                            str(precheck.get("precheck_error_code") or "precheck_failed"),
                            str(
                                precheck.get("precheck_error")
                                or _PRECHECK_FAILED_FALLBACK_MESSAGE
                            ),
                            tool_call_id,
                        )
                    if precheck.get("no_op") is True:
                        return _tool_command(
                            {
                                "ok": True,
                                "success": True,
                                "action": precheck.get("action") or act,
                                "status": precheck.get("status") or "already_at_target_state",
                                "no_op": True,
                                "automation_id": precheck.get("automation_id"),
                                "automation_name": precheck.get("automation_name"),
                                "config_version": precheck.get("config_version"),
                                "message": precheck.get("message") or "任务已是目标状态，无需修改。",
                            },
                            tool_call_id,
                        )
                return _error_command(
                    "scope_changed",
                    _SCOPE_CHANGED_MESSAGE,
                    tool_call_id,
                    message_status="error",
                )

            # Reuse structured refusal captured during the first preflight directly
            # (zero re-reads or drift between middleware and tool execution).
            if snap.get("precheck_error_code") or snap.get("precheck_error"):
                return _error_command(
                    str(snap.get("precheck_error_code") or "precheck_failed"),
                    str(
                        snap.get("precheck_error")
                        or _PRECHECK_FAILED_FALLBACK_MESSAGE
                    ),
                    tool_call_id,
                )

            # Unattended automation turn check before confirmation card.
            if is_unattended_automation_turn(config):
                return _error_command(
                    "automation_turn_read_only",
                    AUTOMATION_TURN_READ_ONLY_MESSAGE,
                    tool_call_id,
                )

            if snap.get("no_op") is True:
                return _tool_command(
                    {
                        "ok": True,
                        "success": True,
                        "action": snap.get("action") or act,
                        "status": snap.get("status") or "already_at_target_state",
                        "no_op": True,
                        "automation_id": snap.get("automation_id"),
                        "automation_name": snap.get("automation_name"),
                        "config_version": snap.get("config_version"),
                        "message": snap.get("message") or "任务已是目标状态，无需修改。",
                    },
                    tool_call_id,
                )

            frozen_plan = snap.get("frozen_plan")
            card_payload = snap.get("card_payload")
            snap_token = snap.get("confirm_token")
            if (
                not isinstance(frozen_plan, Mapping)
                or not isinstance(card_payload, Mapping)
                or not isinstance(snap_token, str)
                or not snap_token.strip()
                or str(snap.get("tool_call_id") or "").strip() != tool_call_id
                or str(frozen_plan.get("tool_call_id") or "").strip() != tool_call_id
                or str(frozen_plan.get("caller_user_id") or "").strip() != caller_user_id
                or not verify_confirm_token(
                    snap_token, compute_company_task_confirm_token(frozen_plan)
                )
                or not verify_confirm_token(card_payload.get("confirm_token"), snap_token)
            ):
                return _error_command(
                    "scope_changed",
                    _SCOPE_CHANGED_MESSAGE,
                    tool_call_id,
                    message_status="error",
                )

            approved, hitl_response = hitl_confirm(
                COMPANY_TASK_WRITE_ACTION_TYPE,
                dict(card_payload),
            )
            if isinstance(hitl_response, Mapping) and hitl_response.get("scope_changed"):
                return _error_command(
                    "scope_changed",
                    _SCOPE_CHANGED_MESSAGE,
                    tool_call_id,
                    message_status="error",
                )

            if not approved:
                decisions = (
                    hitl_response.get("decisions")
                    if isinstance(hitl_response, Mapping)
                    else None
                )
                raw_feedback = (
                    decisions[0].get("message")
                    if isinstance(decisions, Sequence)
                    and not isinstance(decisions, (str, bytes))
                    and decisions
                    and isinstance(decisions[0], Mapping)
                    else None
                )
                feedback = rejection_feedback(raw_feedback) if raw_feedback else None
                plan_action = str(frozen_plan.get("action") or act)
                task_name = str(
                    card_payload.get("automation_name")
                    or frozen_plan.get("name")
                    or frozen_plan.get("automation_id")
                    or ""
                )
                decline_msg = (
                    f"管理员取消了公司公共任务「{task_name}」的 {plan_action} 操作（备注：{feedback}）。"
                    if feedback
                    else f"管理员取消了公司公共任务「{task_name}」的 {plan_action} 操作。"
                )
                decline_payload: dict[str, Any] = {
                    "ok": False,
                    "success": False,
                    "error": "user_declined",
                    "code": "user_declined",
                    "action": plan_action,
                    "automation_id": frozen_plan.get("automation_id"),
                    "message": decline_msg,
                }
                if feedback:
                    decline_payload["feedback"] = feedback
                return decline_command(
                    json.dumps(decline_payload, ensure_ascii=False, default=str),
                    tool_call_id,
                )

            # Post-resume invariants: re-check auth mode, unattended automation turn,
            # and confirm_token bound strictly to frozen_plan.
            if get_dalton_auth_mode() == "oss":
                return _error_command(
                    "oss_auth_mode_unsupported",
                    OSS_UNSUPPORTED_MESSAGE,
                    tool_call_id,
                )
            if is_unattended_automation_turn(config):
                return _error_command(
                    "automation_turn_read_only",
                    AUTOMATION_TURN_READ_ONLY_MESSAGE,
                    tool_call_id,
                )

            returned_token = extract_decision_confirm_token(hitl_response)
            recomputed_token = compute_company_task_confirm_token(frozen_plan)
            if (
                not returned_token
                or not verify_confirm_token(returned_token, snap_token)
                or not verify_confirm_token(returned_token, recomputed_token)
            ):
                return _error_command(
                    "confirm_token_mismatch",
                    _CONFIRM_TOKEN_MISMATCH_MESSAGE,
                    tool_call_id,
                    message_status="error",
                )

            raw_approved_via = (
                hitl_response.get("approved_via")
                if isinstance(hitl_response, Mapping)
                else None
            )
            approved_via: ApprovedVia = (
                cast(ApprovedVia, raw_approved_via)
                if raw_approved_via in ALLOWED_APPROVED_VIA
                else "web"
            )
            return await _execute_frozen_plan(
                frozen_plan,
                tool_call_id=tool_call_id,
                approved_via=approved_via,
            )
        except GraphBubbleUp:
            raise
        except NeedsComputer:
            return _error_command(
                "needs_computer",
                NEEDS_COMPUTER_MESSAGE,
                tool_call_id,
            )
        except HTTPException as exc:
            code, msg = extract_http_error(exc)
            return _error_command(code, msg, tool_call_id)
        except lifecycle.AutomationRefusal as exc:
            return _error_command("invalid_request", str(exc), tool_call_id)
        except ValueError as exc:
            return _error_command("invalid_request", str(exc), tool_call_id)
        except Exception as exc:
            logger.exception(
                "[DALTON_COMPANY_TASKS] Unexpected failure action=%s exc_type=%s",
                act,
                type(exc).__name__,
            )
            return _error_command(
                "internal_error",
                f"处理公司公共任务时发生内部错误：{type(exc).__name__}",
                tool_call_id,
            )

    return [dalton_company_tasks]


__all__ = ["create_company_task_tools"]
