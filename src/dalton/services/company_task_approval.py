"""Confirmation snapshot builder and resume verification for Chief of Staff company agent task writes.

Implements §6 of ``docs/dalton/design/company-tasks-via-chief-of-staff.md``:
- ``is_unattended_automation_turn``: shared detector across middleware and tool execution.
- ``compute_company_task_confirm_token``: canonical SHA-256 over the normalized ``frozen_plan``.
- ``build_company_task_confirmation_snapshot``: read-only preflight that blocks passwordless
  ``oss`` mode, unattended automation turns, and non-admins, pre-allocates a stable UUID for
  ``create``, computes ``planned_workspace_name``, builds ``card_payload`` carrying
  ``tool_call_id`` and ``confirm_token``, and returns the snapshot persisted under
  ``approval_snapshots[tool_call_id]``.
- ``verify_company_task_interrupt_resume``: explicit ``checkpoint_handler`` verification branch
  for ``dalton_company_task_write`` approvals (web login session, snapshot consistency, and
  ``decisions[0].confirm_token`` recomputation).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from fastapi import HTTPException

from src.dalton.company_identity import COMPANY_SYSTEM_USER_ID, is_company_system_user
from src.dalton.confirm_tokens import (
    _strip_ascii_whitespace,
    compute_confirm_token,
    extract_decision_confirm_token,
    verify_confirm_token,
)
from src.dalton.database import company_data_tasks as company_data_db
from src.dalton.services import company_agent_writes as writes
from src.dalton.services.report_delivery import check_verifiable_web_login_session
from src.dalton.settings import (
    get_dalton_auth_mode,
    get_dalton_settings,
    get_deployment_timezone,
)
from src.dalton.watchlist.task_owner import (
    automation_uses_owner_watchlist,
    extract_watchlist_owner_user_id,
    validate_watchlist_owner_candidate,
)
from src.server.database.home_workspace import get_home_workspace_id, is_reserved_row
from src.server.services.automation_scheduler import AutomationScheduler
from src.server.services.automations import lifecycle
from src.server.contracts.computer_errors import NeedsComputer

logger = logging.getLogger(__name__)

COMPANY_TASK_TOOL_NAME = "dalton_company_tasks"
COMPANY_TASK_WRITE_ACTION_TYPE = "dalton_company_task_write"
COMPANY_TASK_WRITE_ACTIONS: frozenset[str] = frozenset(
    {"create", "update", "pause", "resume", "delete"}
)

OSS_UNSUPPORTED_MESSAGE = "无密码 OSS 模式不支持通过研究总监创建或修改公司公共任务。"
AUTOMATION_TURN_READ_ONLY_MESSAGE = (
    "无人值守自动任务回合仅支持只读查看公司公共任务，如需修改请由管理员在交互对话中发起。"
)
ADMIN_ONLY_MESSAGE = "仅管理员可创建或修改公司公共任务。"
FORBIDDEN_MESSAGE = "仅内部成员与管理员可访问公司公共任务。"
NEEDS_COMPUTER_MESSAGE = (
    "当前部署未配置可自动创建容器的沙箱提供方，无法自动新建公司专属工作区；"
    "请显式传入已有的公司属主工作区 workspace_id，或在部署中启用容器沙箱提供方。"
)

_ACTION_TITLES: dict[str, str] = {
    "create": "新建公司公共任务",
    "update": "修改公司公共任务",
    "pause": "暂停公司公共任务",
    "resume": "恢复公司公共任务",
    "delete": "删除公司公共任务（移入回收站）",
}

_ACTION_VERBS: dict[str, str] = {
    "pause": "暂停",
    "resume": "恢复",
    "delete": "删除",
}

_UPDATE_FIELD_LABELS: dict[str, str] = {
    "name": "任务名称（变更）",
    "description": "任务说明",
    "instruction": "执行指令",
    "cron_expression": "Cron 表达式",
    "next_run_at": "单次运行时间",
    "timezone": "时区",
    "llm_model": "模型",
    "reasoning_effort": "推理强度",
    "notify_enabled": "推送开关",
    "notify_routes": "推送目标",
    "watchlist_owner_user_id": "观察名单负责人",
}


def is_unattended_automation_turn(config: Mapping[str, Any] | None) -> bool:
    """True when invoked inside an unattended automation turn (including continuations/retries)."""
    if not isinstance(config, Mapping):
        return False
    cfg = config.get("configurable")
    if not isinstance(cfg, Mapping):
        return False
    if str(cfg.get("automation_execution_id") or "").strip():
        return True
    if str(cfg.get("turn_origin_automation_id") or "").strip():
        return True
    if str(cfg.get("platform") or "").strip().lower() == "automation":
        return True
    surface = cfg.get("surface")
    if (
        isinstance(surface, Mapping)
        and str(surface.get("platform") or "").strip().lower() == "automation"
    ):
        return True
    return False


def _current_langgraph_config(
    config: Mapping[str, Any] | None = None,
) -> Mapping[str, Any] | None:
    if config is not None:
        return config
    try:
        from langgraph.config import get_config

        cfg = get_config()
        return cfg if isinstance(cfg, Mapping) else None
    except Exception:
        return None


def compute_company_task_confirm_token(frozen_plan: Mapping[str, Any]) -> str:
    """Compute a deterministic SHA-256 hex digest bound to ``frozen_plan``."""
    return compute_confirm_token(
        COMPANY_TASK_WRITE_ACTION_TYPE,
        {"frozen_plan": dict(frozen_plan)},
        scope_key="type",
        default=str,
    )


def _format_routes_display(routes: Sequence[str] | None) -> str:
    cleaned = [str(r).strip() for r in (routes or []) if str(r).strip()]
    return "、".join(cleaned) if cleaned else "无"


def _format_notify_overview(row: Mapping[str, Any]) -> str:
    enabled = bool(row.get("notify_enabled"))
    routes = row.get("notify_routes")
    route_list = list(routes) if isinstance(routes, list) else []
    if not enabled:
        return "关闭"
    if not route_list:
        return "开启（无推送目标）"
    return f"开启（{'、'.join(str(r) for r in route_list)}）"


def _is_company_task_snapshot(snap: Any) -> bool:
    if not isinstance(snap, Mapping):
        return False
    if snap.get("action_type") == COMPANY_TASK_WRITE_ACTION_TYPE:
        return True
    return isinstance(snap.get("frozen_plan"), Mapping) and isinstance(
        snap.get("card_payload"), Mapping
    )


def _has_company_task_order_decision(answer: Any) -> bool:
    order_decisions = (
        answer.get("order_decisions")
        if isinstance(answer, Mapping)
        else getattr(answer, "order_decisions", None)
    )
    return (
        isinstance(order_decisions, Mapping)
        and COMPANY_TASK_WRITE_ACTION_TYPE in order_decisions
    )


def mark_company_task_snapshot_consumed(
    snapshot: Mapping[str, Any],
    *,
    interrupt_id: str | None = None,
) -> dict[str, Any]:
    """Return a copy of ``snapshot`` stamped as consumed after its first verified resume."""
    updated = dict(snapshot)
    updated["consumed"] = True
    updated["consumed_at"] = datetime.now(UTC).isoformat()
    if interrupt_id is not None and str(interrupt_id).strip():
        updated["consumed_interrupt_id"] = str(interrupt_id).strip()
    return updated


def is_company_task_resume_request(
    answers: Mapping[str, Any] | None,
    newest: Any,
) -> bool:
    """True when ``answers`` targets a ``dalton_company_task_write`` card (including already-consumed cards)."""
    if not isinstance(answers, Mapping) or not answers:
        return False
    for answer in answers.values():
        if _has_company_task_order_decision(answer):
            return True

    checkpoint_data = (newest.checkpoint or {}) if newest is not None else {}
    channel_values = (
        checkpoint_data.get("channel_values")
        if isinstance(checkpoint_data, Mapping)
        else None
    )
    snapshots = (
        channel_values.get("approval_snapshots")
        if isinstance(channel_values, Mapping)
        else None
    )
    if not isinstance(snapshots, Mapping):
        return False

    answer_ids = {str(iid) for iid in answers}
    answer_tokens = [
        tok
        for ans in answers.values()
        if (tok := extract_decision_confirm_token(ans)) is not None
    ]
    for snap in snapshots.values():
        if not _is_company_task_snapshot(snap):
            continue
        consumed_iid = snap.get("consumed_interrupt_id")
        if isinstance(consumed_iid, str) and consumed_iid in answer_ids:
            return True
        raw_snap_token = snap.get("confirm_token")
        snap_token = (
            _strip_ascii_whitespace(raw_snap_token)
            if isinstance(raw_snap_token, str)
            else ""
        )
        if snap_token and any(
            verify_confirm_token(tok, snap_token) for tok in answer_tokens
        ):
            return True
    return False


def _format_once_iso(value: Any, tz_name: str) -> str:
    if value is None:
        return "未设置"
    if isinstance(value, datetime):
        dt = value
        try:
            dt = dt.astimezone(ZoneInfo(tz_name)) if dt.tzinfo else dt.replace(tzinfo=ZoneInfo(tz_name))
        except Exception:
            pass
        return dt.isoformat()
    text = str(value).strip()
    return text or "未设置"


def _parse_stored_once_utc(value: Any, tz_name: str) -> datetime | None:
    if value is None:
        return None
    try:
        return writes._parse_once_run_at(value, tz_name, require_future=False)
    except Exception:
        return None


def _format_current_schedule(row: Mapping[str, Any]) -> str:
    trigger_type = str(row.get("trigger_type") or "cron").strip().lower()
    tz = str(row.get("timezone") or "").strip() or get_deployment_timezone()
    if trigger_type == "cron":
        cron_expr = str(row.get("cron_expression") or "").strip() or "未设置"
        return f"Cron: {cron_expr}（{tz}）"
    if trigger_type == "once":
        meta = row.get("metadata") if isinstance(row.get("metadata"), Mapping) else {}
        raw_once = row.get("next_run_at") or meta.get("once_schedule_at")
        return f"单次运行: {_format_once_iso(raw_once, tz)}（{tz}）"
    return f"{trigger_type}（{tz}）"


async def _preflight_validate_company_model(
    model_name: str,
) -> tuple[str, dict[str, Any]]:
    """Read-only preflight check that ``model_name`` is active in the system/team catalog."""
    from src.dalton.database.team_model_catalog import is_conversation_db_pool_open
    from src.server.database.pool import get_db_connection

    if is_conversation_db_pool_open():
        async with get_db_connection() as db_conn:
            return await writes._validate_company_model_under_lock(db_conn, model_name)
    return await writes._validate_company_model_under_lock(None, model_name)


async def _load_explicit_company_workspace(workspace_id: str) -> dict[str, Any] | None:
    """Validate that an explicit ``workspace_id`` exists, belongs to company identity, and is not Home."""
    from src.server.database.workspace import get_workspace

    try:
        clean_ws_id = str(UUID(str(workspace_id).strip()))
    except (ValueError, TypeError, AttributeError):
        return None
    if clean_ws_id == get_home_workspace_id(COMPANY_SYSTEM_USER_ID):
        return None
    ws_row = await get_workspace(clean_ws_id)
    if not isinstance(ws_row, Mapping):
        return None
    if str(ws_row.get("status") or "") == "deleted":
        return None
    if str(ws_row.get("user_id") or "") != COMPANY_SYSTEM_USER_ID:
        return None
    if is_reserved_row(ws_row):
        return None
    return dict(ws_row)


def _status_code_to_error(status_code: int) -> str:
    if status_code == 404:
        return "not_found"
    if status_code == 403:
        return "forbidden"
    if status_code == 409:
        return "conflict"
    if status_code in (400, 422):
        return "invalid_request"
    if status_code == 503:
        return "service_unavailable"
    return "request_failed"


def extract_http_error(exc: HTTPException) -> tuple[str, str]:
    """Extract ``(error_code, message)`` from a FastAPI ``HTTPException``."""
    detail = exc.detail
    if isinstance(detail, Mapping):
        code = str(detail.get("code") or "").strip() or _status_code_to_error(
            exc.status_code
        )
        msg = (
            str(detail.get("message") or detail.get("detail") or "").strip()
            or f"HTTP {exc.status_code}"
        )
        return code, msg
    code = _status_code_to_error(exc.status_code)
    msg = str(detail or "").strip() or f"HTTP {exc.status_code}"
    return code, msg


def _refusal_snapshot(
    tool_call_id: str,
    code: str,
    message: str,
    *,
    action: str | None = None,
) -> dict[str, Any]:
    return {
        "action_type": COMPANY_TASK_WRITE_ACTION_TYPE,
        "tool_call_id": tool_call_id,
        "action": action,
        "requires_confirmation": False,
        "no_op": False,
        "precheck_error_code": code,
        "precheck_error": message,
        "confirm_token": None,
        "frozen_plan": None,
        "card_payload": None,
    }


async def _build_create_snapshot(
    caller_user_id: str,
    tool_call_id: str,
    args: Mapping[str, Any],
) -> dict[str, Any]:
    clean_name = str(args.get("name") or "").strip()
    if not clean_name or len(clean_name) > 255:
        return _refusal_snapshot(
            tool_call_id,
            "invalid_request",
            "create 需要提供 1–255 字符的任务名称 name。",
            action="create",
        )
    clean_instruction = str(args.get("instruction") or "").strip()
    if not clean_instruction:
        return _refusal_snapshot(
            tool_call_id,
            "invalid_request",
            "create 需要提供非空执行指令 instruction。",
            action="create",
        )
    raw_desc = args.get("description")
    clean_description = (
        str(raw_desc).strip() if isinstance(raw_desc, str) else None
    ) or None

    clean_trigger = str(args.get("trigger_type") or "cron").strip().lower()
    if clean_trigger not in writes._VALID_CREATE_TRIGGER_TYPES:
        return _refusal_snapshot(
            tool_call_id,
            "invalid_request",
            f"不支持的 trigger_type={args.get('trigger_type')!r}，请使用 'cron' 或 'once'。",
            action="create",
        )

    default_tz = str(get_dalton_settings().timezone)
    tz = writes._parse_and_validate_timezone(args.get("timezone"), default_tz=default_tz)

    clean_cron: str | None = None
    frozen_once_iso: str | None = None
    raw_cron = args.get("cron_expression")
    raw_next_run = args.get("next_run_at")
    if clean_trigger == "cron":
        if raw_next_run is not None:
            return _refusal_snapshot(
                tool_call_id,
                "invalid_request",
                "cron 触发类型不使用 next_run_at。",
                action="create",
            )
        clean_cron = writes._validate_cron_expression(raw_cron)
        AutomationScheduler.calculate_first_run(clean_cron, tz)
    else:
        if raw_cron is not None:
            return _refusal_snapshot(
                tool_call_id,
                "invalid_request",
                "once 触发类型不使用 cron_expression。",
                action="create",
            )
        if raw_next_run is None:
            return _refusal_snapshot(
                tool_call_id,
                "invalid_request",
                "once 触发类型需要提供 next_run_at。",
                action="create",
            )
        resolved_utc = writes._parse_once_run_at(raw_next_run, tz, require_future=True)
        frozen_once_iso = resolved_utc.astimezone(ZoneInfo(tz)).isoformat()

    raw_model = args.get("llm_model")
    clean_model = writes._normalize_optional_model(raw_model)
    raw_effort = args.get("reasoning_effort")
    effort_set = raw_effort is not None
    clean_effort = writes._normalize_optional_effort(raw_effort)

    classified: tuple[str, dict[str, Any]] | None = None
    if clean_model is not None:
        classified = await _preflight_validate_company_model(clean_model)
    _, final_effort = await lifecycle._reconcile_reasoning_effort(
        COMPANY_SYSTEM_USER_ID,
        target_model=clean_model,
        effort_set=effort_set,
        raw_effort=clean_effort,
        stored_effort=None,
        is_create=True,
        model_pref={},
        classified=classified,
        model_changed=bool(clean_model),
    )

    raw_notify_enabled = args.get("notify_enabled")
    if raw_notify_enabled is None:
        clean_notify_enabled = True
    elif isinstance(raw_notify_enabled, bool):
        clean_notify_enabled = raw_notify_enabled
    else:
        return _refusal_snapshot(
            tool_call_id,
            "invalid_request",
            "notify_enabled 须为布尔值。",
            action="create",
        )

    clean_routes = writes.normalize_company_notify_routes(args.get("notify_routes"))

    raw_wl_owner = args.get("watchlist_owner_user_id")
    clean_watchlist_owner = (
        str(raw_wl_owner).strip() if raw_wl_owner is not None else ""
    ) or None
    if clean_watchlist_owner is not None:
        resolution = await validate_watchlist_owner_candidate(clean_watchlist_owner)
        if not resolution.is_valid:
            return _refusal_snapshot(
                tool_call_id,
                "invalid_request",
                f"watchlist_owner_user_id 须为在职内部成员或管理员（{resolution.reason or resolution.status}）。",
                action="create",
            )

    raw_workspace_id = args.get("workspace_id")
    explicit_ws_id: str | None = None
    explicit_ws_name: str | None = None
    planned_workspace_name: str | None = None
    if raw_workspace_id is not None and str(raw_workspace_id).strip():
        ws_row = await _load_explicit_company_workspace(str(raw_workspace_id))
        if ws_row is None:
            return _refusal_snapshot(
                tool_call_id,
                "invalid_request",
                "workspace_id 须为已存在的公司属主独立工作区 UUID（不可为共享 Home）。",
                action="create",
            )
        explicit_ws_id = str(ws_row["workspace_id"])
        explicit_ws_name = str(ws_row.get("name") or explicit_ws_id)
    else:
        planned_workspace_name = await writes.plan_company_workspace_name(clean_name)

    planned_automation_id = str(uuid4())
    frozen_plan: dict[str, Any] = {
        "tool_call_id": tool_call_id,
        "caller_user_id": caller_user_id,
        "action": "create",
        "automation_id": planned_automation_id,
        "expected_config_version": None,
        "name": clean_name,
        "description": clean_description,
        "instruction": clean_instruction,
        "trigger_type": clean_trigger,
        "cron_expression": clean_cron,
        "next_run_at": frozen_once_iso,
        "timezone": tz,
        "llm_model": clean_model,
        "reasoning_effort": final_effort,
        "notify_enabled": clean_notify_enabled,
        "notify_routes": clean_routes,
        "watchlist_owner_user_id": clean_watchlist_owner,
        "workspace_id": explicit_ws_id,
        "planned_workspace_name": planned_workspace_name,
    }
    confirm_token = compute_company_task_confirm_token(frozen_plan)

    uses_owner_watchlist = automation_uses_owner_watchlist(
        {
            "scope": "company",
            "user_id": COMPANY_SYSTEM_USER_ID,
            "instruction": clean_instruction,
            "metadata": {},
        }
    )
    schedule_display = (
        f"Cron: {clean_cron}（{tz}）"
        if clean_trigger == "cron"
        else f"单次运行: {frozen_once_iso}（{tz}）"
    )
    workspace_display = (
        explicit_ws_name
        if explicit_ws_name is not None
        else f"{planned_workspace_name}（新建公司专属工作区）"
    )

    card_args: dict[str, Any] = {
        "任务名称": clean_name,
    }
    if clean_description is not None:
        card_args["任务说明"] = clean_description
    card_args["执行工作区"] = workspace_display
    card_args["调度规则"] = schedule_display
    card_args["模型"] = clean_model or "系统默认"
    card_args["推理强度"] = final_effort or "默认"
    card_args["推送开关"] = "开启" if clean_notify_enabled else "关闭"
    card_args["推送目标"] = _format_routes_display(clean_routes)
    if clean_watchlist_owner is not None:
        card_args["观察名单负责人"] = clean_watchlist_owner
    elif uses_owner_watchlist:
        card_args["观察名单负责人"] = "未绑定（运行时将跳过个人观察名单）"
    card_args["执行指令"] = clean_instruction

    card_payload: dict[str, Any] = {
        "name": _ACTION_TITLES["create"],
        "action": "create",
        "automation_id": planned_automation_id,
        "automation_name": clean_name,
        "planned_workspace_name": planned_workspace_name,
        "args": card_args,
        "description": f"确认新建公司公共任务「{clean_name}」。",
        "tool_call_id": tool_call_id,
        "confirm_token": confirm_token,
    }
    return {
        "action_type": COMPANY_TASK_WRITE_ACTION_TYPE,
        "tool_call_id": tool_call_id,
        "requires_confirmation": True,
        "no_op": False,
        "consumed": False,
        "confirm_token": confirm_token,
        "frozen_plan": frozen_plan,
        "card_payload": card_payload,
    }


async def _build_update_snapshot(
    caller_user_id: str,
    tool_call_id: str,
    args: Mapping[str, Any],
) -> dict[str, Any]:
    clean_id = writes._parse_company_agent_uuid(args.get("automation_id"))
    current = await company_data_db.get_company_agent_detail(clean_id)
    if current is None:
        return _refusal_snapshot(
            tool_call_id,
            "not_found",
            f"未找到公司公共任务 {clean_id}。",
            action="update",
        )
    writes.assert_locked_company_agent(current)

    stored_name = str(current.get("name") or clean_id)
    expected_cv = int(current.get("config_version") or 1)
    stored_trigger = str(current.get("trigger_type") or "cron").strip().lower()
    stored_tz = str(current.get("timezone") or "").strip() or get_deployment_timezone()
    stored_cron = str(current.get("cron_expression") or "").strip() or None
    stored_meta = (
        current.get("metadata") if isinstance(current.get("metadata"), Mapping) else {}
    )
    stored_once_raw = current.get("next_run_at") or stored_meta.get("once_schedule_at")
    stored_model = current.get("llm_model")
    stored_effort = current.get("reasoning_effort")
    stored_notify_enabled = bool(current.get("notify_enabled"))
    stored_notify_routes = (
        [str(r) for r in current.get("notify_routes") or []]
        if isinstance(current.get("notify_routes"), list)
        else []
    )
    stored_watchlist_owner = extract_watchlist_owner_user_id(stored_meta)

    if args.get("trigger_type") is not None:
        req_trigger = str(args.get("trigger_type")).strip().lower()
        if req_trigger != stored_trigger:
            return _refusal_snapshot(
                tool_call_id,
                "invalid_request",
                f"已有任务的 trigger_type（{stored_trigger}）创建后保持不变，如需更换触发方式请新建任务。",
                action="update",
            )

    provided_any_field = False
    frozen_updates: dict[str, Any] = {}
    diff_rows: dict[str, str] = {}

    if args.get("name") is not None:
        provided_any_field = True
        new_name = str(args.get("name") or "").strip()
        if not new_name or len(new_name) > 255:
            return _refusal_snapshot(
                tool_call_id,
                "invalid_request",
                "name 须为 1–255 字符。",
                action="update",
            )
        if new_name != stored_name:
            frozen_updates["name"] = new_name
            diff_rows[_UPDATE_FIELD_LABELS["name"]] = f"{stored_name} → {new_name}"

    if args.get("description") is not None:
        provided_any_field = True
        raw_desc = args.get("description")
        if not isinstance(raw_desc, str):
            return _refusal_snapshot(
                tool_call_id,
                "invalid_request",
                "description 须为字符串。",
                action="update",
            )
        new_desc = raw_desc.strip() or None
        old_desc = (
            str(current.get("description")).strip()
            if isinstance(current.get("description"), str)
            else None
        ) or None
        if new_desc != old_desc:
            frozen_updates["description"] = new_desc
            diff_rows[_UPDATE_FIELD_LABELS["description"]] = (
                f"{old_desc or '无'} → {new_desc or '无'}"
            )

    if args.get("instruction") is not None:
        provided_any_field = True
        new_inst = str(args.get("instruction") or "").strip()
        if not new_inst:
            return _refusal_snapshot(
                tool_call_id,
                "invalid_request",
                "instruction 须为非空字符串。",
                action="update",
            )
        old_inst = str(current.get("instruction") or "").strip()
        if new_inst != old_inst:
            frozen_updates["instruction"] = new_inst
            diff_rows[_UPDATE_FIELD_LABELS["instruction"]] = f"{old_inst} → {new_inst}"

    eff_tz = stored_tz
    if args.get("timezone") is not None:
        provided_any_field = True
        raw_tz = str(args.get("timezone") or "").strip()
        if not raw_tz:
            return _refusal_snapshot(
                tool_call_id,
                "invalid_request",
                "timezone 须为非空 IANA 时区名。",
                action="update",
            )
        new_tz = writes._parse_and_validate_timezone(raw_tz, default_tz=raw_tz)
        eff_tz = new_tz
        if new_tz != stored_tz:
            frozen_updates["timezone"] = new_tz
            diff_rows[_UPDATE_FIELD_LABELS["timezone"]] = f"{stored_tz} → {new_tz}"

    cron_provided = args.get("cron_expression") is not None
    once_provided = args.get("next_run_at") is not None
    if cron_provided or once_provided:
        provided_any_field = True
    if stored_trigger == "cron":
        if once_provided:
            return _refusal_snapshot(
                tool_call_id,
                "invalid_request",
                "cron 触发类型不使用 next_run_at。",
                action="update",
            )
        if cron_provided:
            new_cron = writes._validate_cron_expression(args.get("cron_expression"))
            AutomationScheduler.calculate_first_run(new_cron, eff_tz)
            if new_cron != stored_cron:
                frozen_updates["cron_expression"] = new_cron
                diff_rows[_UPDATE_FIELD_LABELS["cron_expression"]] = (
                    f"{stored_cron or '无'} → {new_cron}"
                )
        elif "timezone" in frozen_updates and stored_cron:
            AutomationScheduler.calculate_first_run(stored_cron, eff_tz)
    elif stored_trigger == "once":
        if cron_provided:
            return _refusal_snapshot(
                tool_call_id,
                "invalid_request",
                "once 触发类型不使用 cron_expression。",
                action="update",
            )
        if once_provided:
            resolved_once_utc = writes._parse_once_run_at(
                args.get("next_run_at"), eff_tz, require_future=True
            )
            new_once_iso = resolved_once_utc.astimezone(ZoneInfo(eff_tz)).isoformat()
            old_once_display = _format_once_iso(stored_once_raw, stored_tz)
            old_once_utc = _parse_stored_once_utc(stored_once_raw, stored_tz)
            once_changed = (
                old_once_utc != resolved_once_utc
                if old_once_utc is not None
                else new_once_iso != old_once_display
            )
            if once_changed:
                frozen_updates["next_run_at"] = new_once_iso
                diff_rows[_UPDATE_FIELD_LABELS["next_run_at"]] = (
                    f"{old_once_display} → {new_once_iso}"
                )
    else:
        if cron_provided or once_provided:
            return _refusal_snapshot(
                tool_call_id,
                "invalid_request",
                f"当前触发类型 '{stored_trigger}' 不支持修改调度时间字段。",
                action="update",
            )

    model_provided = args.get("llm_model") is not None
    effort_provided = args.get("reasoning_effort") is not None
    if model_provided or effort_provided:
        provided_any_field = True
    new_model = (
        writes._normalize_optional_model(args.get("llm_model"))
        if model_provided
        else stored_model
    )
    new_effort_input = (
        writes._normalize_optional_effort(args.get("reasoning_effort"))
        if effort_provided
        else None
    )
    model_changed = model_provided and (new_model != stored_model)
    classified: tuple[str, dict[str, Any]] | None = None
    if model_changed and new_model is not None:
        classified = await _preflight_validate_company_model(new_model)
    if model_changed:
        frozen_updates["llm_model"] = new_model
        diff_rows[_UPDATE_FIELD_LABELS["llm_model"]] = (
            f"{stored_model or '系统默认'} → {new_model or '系统默认'}"
        )
    if model_changed or effort_provided or stored_effort is not None:
        should_write_effort, normalized_effort = (
            await lifecycle._reconcile_reasoning_effort(
                COMPANY_SYSTEM_USER_ID,
                target_model=new_model,
                effort_set=effort_provided,
                raw_effort=new_effort_input if effort_provided else None,
                stored_effort=stored_effort,
                is_create=False,
                model_pref={},
                classified=classified,
                model_changed=model_changed,
            )
        )
        # Always freeze the effective reasoning_effort when the model actually changes
        # (even if unchanged) so a concurrent catalog edit cannot silently alter effort
        # after approval without re-confirmation.
        if model_changed or (should_write_effort and normalized_effort != stored_effort):
            frozen_updates["reasoning_effort"] = normalized_effort
        if should_write_effort and normalized_effort != stored_effort:
            old_effort_label = stored_effort or "默认"
            new_effort_label = (
                normalized_effort if normalized_effort is not None else "清空"
            )
            diff_rows[_UPDATE_FIELD_LABELS["reasoning_effort"]] = (
                f"{old_effort_label} → {new_effort_label}"
            )

    if args.get("notify_enabled") is not None:
        provided_any_field = True
        raw_ne = args.get("notify_enabled")
        if not isinstance(raw_ne, bool):
            return _refusal_snapshot(
                tool_call_id,
                "invalid_request",
                "notify_enabled 须为布尔值。",
                action="update",
            )
        if raw_ne != stored_notify_enabled:
            frozen_updates["notify_enabled"] = raw_ne
            diff_rows[_UPDATE_FIELD_LABELS["notify_enabled"]] = (
                f"{'开启' if stored_notify_enabled else '关闭'} → {'开启' if raw_ne else '关闭'}"
            )

    if args.get("notify_routes") is not None:
        provided_any_field = True
        new_routes = writes.normalize_company_notify_routes(args.get("notify_routes"))
        if new_routes != stored_notify_routes:
            frozen_updates["notify_routes"] = new_routes
            diff_rows[_UPDATE_FIELD_LABELS["notify_routes"]] = (
                f"{_format_routes_display(stored_notify_routes)} → {_format_routes_display(new_routes)}"
            )

    if args.get("watchlist_owner_user_id") is not None:
        provided_any_field = True
        new_owner = str(args.get("watchlist_owner_user_id") or "").strip() or None
        if new_owner is not None:
            resolution = await validate_watchlist_owner_candidate(new_owner)
            if not resolution.is_valid:
                return _refusal_snapshot(
                    tool_call_id,
                    "invalid_request",
                    f"watchlist_owner_user_id 须为在职内部成员或管理员（{resolution.reason or resolution.status}）。",
                    action="update",
                )
        if new_owner != stored_watchlist_owner:
            frozen_updates["watchlist_owner_user_id"] = new_owner
            diff_rows[_UPDATE_FIELD_LABELS["watchlist_owner_user_id"]] = (
                f"{stored_watchlist_owner or '未绑定'} → {new_owner or '未绑定'}"
            )

    if not provided_any_field:
        return _refusal_snapshot(
            tool_call_id,
            "invalid_request",
            "update 至少需要提供一个待修改字段。",
            action="update",
        )

    if not frozen_updates or not diff_rows:
        return {
            "action_type": COMPANY_TASK_WRITE_ACTION_TYPE,
            "tool_call_id": tool_call_id,
            "action": "update",
            "automation_id": clean_id,
            "automation_name": stored_name,
            "config_version": expected_cv,
            "no_op": True,
            "status": "already_at_target_state",
            "requires_confirmation": False,
            "message": f"公司公共任务「{stored_name}」已是目标状态，无需修改（当前版本 v{expected_cv}）。",
            "confirm_token": None,
            "frozen_plan": None,
            "card_payload": None,
        }

    frozen_plan: dict[str, Any] = {
        "tool_call_id": tool_call_id,
        "caller_user_id": caller_user_id,
        "action": "update",
        "automation_id": clean_id,
        "expected_config_version": expected_cv,
        "updates": frozen_updates,
        "planned_workspace_name": None,
    }
    confirm_token = compute_company_task_confirm_token(frozen_plan)

    card_args: dict[str, Any] = {
        "任务名称": stored_name,
        "基准版本": f"v{expected_cv}",
        **diff_rows,
    }
    card_payload: dict[str, Any] = {
        "name": _ACTION_TITLES["update"],
        "action": "update",
        "automation_id": clean_id,
        "automation_name": stored_name,
        "expected_config_version": expected_cv,
        "args": card_args,
        "description": f"确认修改公司公共任务「{stored_name}」（基准版本 v{expected_cv}）。",
        "tool_call_id": tool_call_id,
        "confirm_token": confirm_token,
    }
    return {
        "action_type": COMPANY_TASK_WRITE_ACTION_TYPE,
        "tool_call_id": tool_call_id,
        "requires_confirmation": True,
        "no_op": False,
        "consumed": False,
        "confirm_token": confirm_token,
        "frozen_plan": frozen_plan,
        "card_payload": card_payload,
    }


async def _build_state_change_snapshot(
    action: str,
    caller_user_id: str,
    tool_call_id: str,
    args: Mapping[str, Any],
) -> dict[str, Any]:
    clean_id = writes._parse_company_agent_uuid(args.get("automation_id"))
    current = await company_data_db.get_company_agent_detail(clean_id)
    if current is None:
        return _refusal_snapshot(
            tool_call_id,
            "not_found",
            f"未找到公司公共任务 {clean_id}。",
            action=action,
        )
    writes.assert_locked_company_agent(current)

    if action == "pause":
        lifecycle.pause_update_fields(current)
    elif action == "resume":
        lifecycle.resume_update_fields(current)

    stored_name = str(current.get("name") or clean_id)
    expected_cv = int(current.get("config_version") or 1)
    frozen_plan: dict[str, Any] = {
        "tool_call_id": tool_call_id,
        "caller_user_id": caller_user_id,
        "action": action,
        "automation_id": clean_id,
        "expected_config_version": expected_cv,
        "planned_workspace_name": None,
    }
    confirm_token = compute_company_task_confirm_token(frozen_plan)

    card_args: dict[str, Any] = {
        "任务名称": stored_name,
        "当前调度": _format_current_schedule(current),
        "推送概览": _format_notify_overview(current),
        "基准版本": f"v{expected_cv}",
    }
    verb = _ACTION_VERBS[action]
    card_payload: dict[str, Any] = {
        "name": _ACTION_TITLES[action],
        "action": action,
        "automation_id": clean_id,
        "automation_name": stored_name,
        "expected_config_version": expected_cv,
        "args": card_args,
        "description": f"确认{verb}公司公共任务「{stored_name}」（基准版本 v{expected_cv}）。",
        "tool_call_id": tool_call_id,
        "confirm_token": confirm_token,
    }
    return {
        "action_type": COMPANY_TASK_WRITE_ACTION_TYPE,
        "tool_call_id": tool_call_id,
        "requires_confirmation": True,
        "no_op": False,
        "consumed": False,
        "confirm_token": confirm_token,
        "frozen_plan": frozen_plan,
        "card_payload": card_payload,
    }


async def build_company_task_confirmation_snapshot(
    user_id: str,
    call: Mapping[str, Any],
    *,
    config: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Preflight and freeze a confirmation snapshot for ``dalton_company_tasks`` writes.

    Returns ``None`` only for malformed/non-write calls without a valid ``tool_call_id``.
    For all recognized write calls that fail preflight (passwordless ``oss`` mode,
    unattended automation turn, non-admin caller, or invalid parameters/state), returns
    a structured refusal snapshot (``requires_confirmation=False``,
    ``precheck_error_code``, ``precheck_error``) so the tool replies directly without
    running a second preflight pass.
    """
    from src.dalton.access_tiers import get_user_tier

    args = call.get("args")
    if not isinstance(args, Mapping):
        return None
    action = str(args.get("action") or "").strip().lower()
    if action not in COMPANY_TASK_WRITE_ACTIONS:
        return None
    tool_call_id = str(call.get("id") or "").strip()
    if not tool_call_id:
        return None

    if get_dalton_auth_mode() == "oss":
        return _refusal_snapshot(
            tool_call_id,
            "oss_auth_mode_unsupported",
            OSS_UNSUPPORTED_MESSAGE,
            action=action,
        )

    caller_uid = str(user_id or "").strip()
    if not caller_uid or is_company_system_user(caller_uid):
        return _refusal_snapshot(
            tool_call_id,
            "forbidden",
            FORBIDDEN_MESSAGE,
            action=action,
        )

    try:
        tier = await get_user_tier(caller_uid)
    except Exception as exc:
        logger.warning(
            "company_task_snapshot_tier_lookup_failed exc_type=%s",
            type(exc).__name__,
        )
        return _refusal_snapshot(
            tool_call_id,
            "forbidden",
            FORBIDDEN_MESSAGE,
            action=action,
        )
    if tier not in ("admin", "internal"):
        return _refusal_snapshot(
            tool_call_id,
            "forbidden",
            FORBIDDEN_MESSAGE,
            action=action,
        )

    run_cfg = _current_langgraph_config(config)
    if is_unattended_automation_turn(run_cfg):
        return _refusal_snapshot(
            tool_call_id,
            "automation_turn_read_only",
            AUTOMATION_TURN_READ_ONLY_MESSAGE,
            action=action,
        )

    if tier != "admin":
        return _refusal_snapshot(
            tool_call_id,
            "forbidden_admin_only",
            ADMIN_ONLY_MESSAGE,
            action=action,
        )

    try:
        if action == "create":
            return await _build_create_snapshot(caller_uid, tool_call_id, args)
        if action == "update":
            return await _build_update_snapshot(caller_uid, tool_call_id, args)
        return await _build_state_change_snapshot(action, caller_uid, tool_call_id, args)
    except NeedsComputer:
        return _refusal_snapshot(
            tool_call_id,
            "needs_computer",
            NEEDS_COMPUTER_MESSAGE,
            action=action,
        )
    except HTTPException as exc:
        code, msg = extract_http_error(exc)
        return _refusal_snapshot(tool_call_id, code, msg, action=action)
    except (lifecycle.AutomationRefusal, ValueError) as exc:
        return _refusal_snapshot(
            tool_call_id,
            "invalid_request",
            str(exc),
            action=action,
        )
    except Exception as exc:
        logger.warning(
            "company_task_snapshot_precheck_failed action=%s exc_type=%s",
            action,
            type(exc).__name__,
        )
        return _refusal_snapshot(
            tool_call_id,
            "precheck_failed",
            f"公司公共任务预检失败：{type(exc).__name__}",
            action=action,
        )


def verify_company_task_web_session(principal: Any, raw_request: Any) -> None:
    """Require a verifiable first-party web login session for web company task approvals."""
    ok_session, reason = check_verifiable_web_login_session(principal, raw_request)
    if not ok_session:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "web_session_required",
                "message": reason or "仅允许可验证的网页登录会话批准公司公共任务写操作。",
            },
        )


def validate_company_task_frozen_plan(
    action_req: Mapping[str, Any],
    *,
    snapshot: Mapping[str, Any] | None,
    caller_user_id: str,
    answer: Any = None,
    require_answer_token: bool = False,
) -> tuple[bool, str | None]:
    """Single source of truth validating a ``dalton_company_task_write`` snapshot,
    ``frozen_plan``, initiator ``caller_user_id``, and ``confirm_token``.

    Used at both mint classification time (``require_answer_token=False``) and
    consume / resume verification time (``require_answer_token=True``).
    """
    if isinstance(snapshot, Mapping) and snapshot.get("consumed") is True:
        return False, "consumed"

    req_call_id = str(action_req.get("tool_call_id") or "").strip()
    raw_req_token = action_req.get("confirm_token")
    req_token = (
        _strip_ascii_whitespace(raw_req_token)
        if isinstance(raw_req_token, str)
        else ""
    )
    if not isinstance(snapshot, Mapping) or not req_call_id or not req_token:
        return False, "snapshot_mismatch"
    snap_call_id = str(snapshot.get("tool_call_id") or "").strip()
    raw_snap_token = snapshot.get("confirm_token")
    snap_token = (
        _strip_ascii_whitespace(raw_snap_token)
        if isinstance(raw_snap_token, str)
        else ""
    )
    frozen_plan = snapshot.get("frozen_plan")
    if (
        not snap_call_id
        or not snap_token
        or not isinstance(frozen_plan, Mapping)
        or snap_call_id != req_call_id
        or not verify_confirm_token(snap_token, req_token)
    ):
        return False, "snapshot_mismatch"

    clean_caller_uid = str(caller_user_id or "").strip()
    plan_caller = str(frozen_plan.get("caller_user_id") or "").strip()
    if not clean_caller_uid or plan_caller != clean_caller_uid:
        return False, "initiator_mismatch"

    plan_call_id = str(frozen_plan.get("tool_call_id") or "").strip()
    recomputed = compute_company_task_confirm_token(frozen_plan)
    if plan_call_id != snap_call_id or not verify_confirm_token(snap_token, recomputed):
        return False, "confirm_token_mismatch"

    if require_answer_token:
        returned_token = extract_decision_confirm_token(answer)
        if not returned_token or not verify_confirm_token(returned_token, snap_token):
            return False, "confirm_token_mismatch"

    return True, None


def stamp_company_task_approved_via(
    answers: Mapping[str, Any],
    interrupt_id: str,
    *,
    approved_via: str,
    rewritten: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return an updated ``hitl_response`` mapping with server-stamped ``approved_via``."""
    out = dict(answers) if rewritten is None else rewritten
    cur_ans = out[interrupt_id]
    out[interrupt_id] = (
        cur_ans.model_copy(update={"approved_via": approved_via})
        if hasattr(cur_ans, "model_copy")
        else {**cur_ans, "approved_via": approved_via}
    )
    return out


def verify_company_task_interrupt_resume_common(
    action_req: Mapping[str, Any],
    answer: Any,
    *,
    snapshot: Mapping[str, Any] | None,
    caller_user_id: str,
) -> bool:
    """Shared (channel-agnostic) verification for a ``dalton_company_task_write`` approval.

    Verifies auth mode and delegates frozen plan / initiator / confirm_token checks to
    ``validate_company_task_frozen_plan``.

    Returns:
        ``True`` when all shared invariants hold.
        ``False`` when the checkpoint snapshot is missing or disagrees with
        ``action_req`` (caller treats this as ``scope_changed``).

    Raises:
        HTTPException(403, oss_auth_mode_unsupported): ``DALTON_AUTH_MODE == "oss"``.
        HTTPException(409, scope_changed): snapshot already consumed.
        HTTPException(403, confirm_token_mismatch): missing/mismatched/tampered ``confirm_token``.
    """
    if get_dalton_auth_mode() == "oss":
        raise HTTPException(
            status_code=403,
            detail={
                "code": "oss_auth_mode_unsupported",
                "message": "无密码 OSS 模式不支持通过研究总监创建或修改公司公共任务",
            },
        )

    ok, reason = validate_company_task_frozen_plan(
        action_req,
        snapshot=snapshot,
        caller_user_id=caller_user_id,
        answer=answer,
        require_answer_token=True,
    )
    if ok:
        return True
    if reason == "consumed":
        raise HTTPException(
            status_code=409,
            detail={"code": "scope_changed", "message": "情况已变化，请重新发起"},
        )
    if reason == "snapshot_mismatch":
        return False
    raise HTTPException(
        status_code=403,
        detail={
            "code": "confirm_token_mismatch",
            "message": "确认凭据无效或与待确认的公司公共任务变更不一致，请重新确认。",
        },
    )


def verify_company_task_interrupt_resume(
    action_req: Mapping[str, Any],
    answer: Any,
    *,
    snapshot: Mapping[str, Any] | None,
    principal: Any,
    raw_request: Any,
) -> bool:
    """Verify a ``dalton_company_task_write`` approval resume in ``checkpoint_handler``.

    Runs the web login session check followed by ``verify_company_task_interrupt_resume_common``.
    """
    verify_company_task_web_session(principal, raw_request)
    caller_user_id = str(getattr(principal, "user_id", "") or "").strip()
    return verify_company_task_interrupt_resume_common(
        action_req,
        answer,
        snapshot=snapshot,
        caller_user_id=caller_user_id,
    )
