"""Chief of Staff tool ``dalton_mandate``: view the odds hurdles in force, change them on a card.

- ``get``: the hurdles in force for the current workspace (by its owner, as thesis
  snapshots take them), the ``dalton.yaml`` defaults, the team set and, for an
  external member, their own set.
- ``set`` / ``reset``: an administrator changes the team set; an external member
  changes their own set; other internal members and the company account read only.
  The change pauses on a ``hitl_confirm`` card showing before / after, answered only
  by the initiator in a web session (``checkpoint_handler``), and is written with the
  settings revision read when the card was built, so a change in between ends as
  ``scope_changed`` with nothing written. The caller's tier is read strictly: a failed
  role lookup is refused, never taken as an external member.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from typing import Annotated, Any

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, tool
from langgraph.errors import GraphBubbleUp
from langgraph.types import Command

from src.dalton.access_tiers import classify_owner_tier
from src.dalton.company_identity import is_company_system_user
from src.dalton.confirm_tokens import extract_decision_confirm_token
from src.dalton.deployment_credentials.store import (
    DeploymentSettingConflictError,
    DeploymentSettingEncryptionUnavailableError,
    DeploymentSettingValidationError,
)
from src.dalton.knowledge.scenario_math import format_hurdle_pct
from src.dalton.mandate import (
    UNDERWRITING_MANDATE_SETTING_KEY,
    MandateReadError,
    get_effective_mandate,
    mandate_with_overrides,
    normalize_mandate_overrides,
    read_mandate_overrides,
    user_mandate_setting_key,
    write_team_mandate,
    write_user_mandate,
)
from src.dalton.settings import get_dalton_mandate_settings
from src.tools.secretary._commands import (
    InjectedToolCallId,
    decline_command,
    error_command,
    hitl_confirm,
    success_command,
)

logger = logging.getLogger(__name__)

MANDATE_TOOL_NAME = "dalton_mandate"
MANDATE_ACTION_TYPE = "dalton_mandate_set"

#: Plain-language names shown on the confirmation card.
MANDATE_FIELD_LABELS: dict[str, str] = {
    "long_hurdle_annual": "多头年化要求回报",
    "short_hurdle_annual": "空头年化要求跌幅",
    "min_total_return": "短期限最低总回报",
    "max_adverse_move_act_now": "立即行动时不利波动上限",
    "max_entry_distance": "等待买点时买点偏离上限",
    "call_hurdle_annual": "做多高确信推荐年化门槛",
    "anchor_stale_days": "锚价过期天数",
    "anchor_stale_move": "锚价偏离过期幅度",
}

_SCOPE_CHANGED_MESSAGE = "门槛在确认前已被修改，本次没有写入，请重新发起。"


def _fmt(field: str, value: Any) -> str:
    if field == "anchor_stale_days":
        return f"{int(value)} 天"
    return format_hurdle_pct(value)


def _confirm_token(scope_key: str, revision: int, stored: dict[str, Any], shown: dict[str, Any]) -> str:
    """Bind the answer to what the card showed: the scope, the revision read, the stored
    override change and the effective values before and after."""
    encoded = json.dumps(
        {"scope": scope_key, "revision": revision, "stored": stored, "shown": shown},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def build_mandate_tools(*, role: str = "chief_of_staff") -> list[BaseTool]:
    """Return ``[dalton_mandate]`` for ``chief_of_staff`` only."""
    if role != "chief_of_staff":
        return []

    @tool(MANDATE_TOOL_NAME)
    async def dalton_mandate(
        action: str,
        values: dict[str, Any] | None = None,
        *,
        config: RunnableConfig = None,
        tool_call_id: Annotated[str, InjectedToolCallId] = "",
    ) -> Command:
        """查看或修改赔率门槛（判断论点赔率是否达标的一组参数）。

        - `get`：查看当前生效的门槛（按当前工作区的属主取值：内部成员与公司工作区用团队一套，外部成员的工作区用其自己的一套，未设项沿用团队值），并返回默认值、团队一套及外部成员自己的一套（仅外部成员返回）。
        - `set`：只改 `values` 里给出的项，某项传 `null` 表示该项恢复默认（外部成员恢复为沿用团队值）。
        - `reset`：整套恢复默认（外部成员恢复为整套沿用团队值）。
        - 修改范围：管理员改团队一套，外部成员改自己的一套；其他内部成员只能查看。修改会弹出确认卡片，展示改前 / 改后，用户确认后才写入。已保存的论点版本保留保存时的门槛快照；论点下次更新时改用当前生效的门槛。

        Args:
            action: `"get"`、`"set"` 或 `"reset"`。
            values: `set` 时要改的项（比例用小数，如 0.18 表示 18%）：`long_hurdle_annual`（多头年化要求回报）、`short_hurdle_annual`（空头年化要求跌幅）、`min_total_return`（短期限最低总回报）、`max_adverse_move_act_now`（立即行动时不利波动上限）、`max_entry_distance`（等待买点时买点偏离上限）、`call_hurdle_annual`（做多高确信推荐年化门槛）、`anchor_stale_days`（锚价过期天数，整数 1–365）、`anchor_stale_move`（锚价偏离过期幅度）。

        Returns:
            `get` 返回门槛数值；`set` / `reset` 返回改前、改后与写入结果。
        """
        cfg = (config or {}).get("configurable") or {}
        user_id = str(cfg.get("user_id") or "").strip()
        workspace_id = str(cfg.get("workspace_id") or "").strip() or None
        if not user_id:
            return error_command("user_id is required", tool_call_id, ok=False, code="missing_user_id")
        if is_company_system_user(user_id):
            return error_command(
                "公司账号不能查看或修改赔率门槛。", tool_call_id, ok=False, code="forbidden"
            )
        act = str(action or "").strip().lower()
        if act not in ("get", "set", "reset"):
            return error_command(
                f"不支持的 action `{action}`，可选值：get, set, reset。",
                tool_call_id,
                ok=False,
                code="invalid_action",
            )

        try:
            tier = await classify_owner_tier(user_id)
            if act != "get" and tier not in ("admin", "external"):
                return error_command(
                    "只有管理员能修改团队赔率门槛，请联系管理员在设置页或对话中修改。",
                    tool_call_id,
                    ok=False,
                    code="forbidden",
                )
            team = await read_mandate_overrides(UNDERWRITING_MANDATE_SETTING_KEY)
            own_key = user_mandate_setting_key(user_id)

            if act == "get":
                effective = await get_effective_mandate(workspace_id)
                payload: dict[str, Any] = {
                    "ok": True,
                    "success": True,
                    "effective": effective.model_dump(),
                    "defaults": get_dalton_mandate_settings().model_dump(),
                    "team_overrides": team.overrides,
                    "edit_scope": {"admin": "team", "external": "own"}.get(tier),
                }
                if tier == "external":
                    payload["own_overrides"] = (await read_mandate_overrides(own_key)).overrides
                return success_command(payload, tool_call_id)

            if tier == "admin":
                scope_key, scope_label, base = UNDERWRITING_MANDATE_SETTING_KEY, "团队一套", {}
                fallback_label = "默认值"
                saved = team
            else:
                scope_key, scope_label, base = own_key, "我自己的一套", team.overrides
                fallback_label = "团队值"
                saved = await read_mandate_overrides(own_key)
                if saved.revision != team.revision:
                    # The team and own sets were read at different revisions; the card must show one state.
                    raise DeploymentSettingConflictError(
                        "revision_conflict", setting_name=own_key, current_revision=saved.revision
                    )

            if act == "set":
                if not isinstance(values, dict) or not values:
                    return error_command(
                        "执行 set 时必须提供 values。", tool_call_id, ok=False, code="missing_values"
                    )
                after = normalize_mandate_overrides({**saved.overrides, **values})
            else:
                after = {}
            if after == saved.overrides:
                return success_command(
                    {"ok": True, "success": True, "changed": False, "scope": scope_label},
                    tool_call_id,
                )

            before_eff = mandate_with_overrides({**base, **saved.overrides}).model_dump()
            after_eff = mandate_with_overrides({**base, **after}).model_dump()
            card_args: dict[str, Any] = {"范围": scope_label}
            for k in before_eff:
                pinned, released = k in after and k not in saved.overrides, k in saved.overrides and k not in after
                if before_eff[k] == after_eff[k] and not (pinned or released):
                    continue
                text = (
                    f"{_fmt(k, before_eff[k])} → {_fmt(k, after_eff[k])}"
                    if before_eff[k] != after_eff[k]
                    else f"{_fmt(k, after_eff[k])}（数值不变）"
                )
                if pinned:
                    text += f"；将固定为单独设置，之后不再跟随{fallback_label}"
                elif released:
                    text += "；将恢复沿用团队值" if tier == "external" else "；将恢复使用默认值"
                card_args[MANDATE_FIELD_LABELS[k]] = text
            token = _confirm_token(
                scope_key,
                saved.revision,
                {"before": saved.overrides, "after": after},
                {"before": before_eff, "after": after_eff},
            )
            approved, response = hitl_confirm(
                MANDATE_ACTION_TYPE,
                {
                    "name": "修改赔率门槛",
                    "args": card_args,
                    "description": f"确认修改赔率门槛（{scope_label}，改前 → 改后）",
                    "tool_call_id": tool_call_id,
                    "confirm_token": token,
                },
            )
            if not approved:
                return decline_command("用户取消了赔率门槛修改，没有写入。", tool_call_id)
            returned = extract_decision_confirm_token(response)
            if returned is None or not hmac.compare_digest(
                returned.encode("utf-8"), token.encode("utf-8")
            ):
                return error_command(
                    _SCOPE_CHANGED_MESSAGE, tool_call_id, ok=False, code="scope_changed"
                )
            if await classify_owner_tier(user_id) != tier:
                return error_command(
                    "你的成员身份在确认期间有变化，本次没有写入。",
                    tool_call_id,
                    ok=False,
                    code="forbidden",
                )

            if tier == "admin":
                result = await write_team_mandate(
                    after, expected_revision=saved.revision, actor_user_id=user_id
                )
            else:
                result = await write_user_mandate(
                    user_id, after, expected_revision=saved.revision, actor_user_id=user_id
                )
            return success_command(
                {
                    "ok": True,
                    "success": True,
                    "changed": result.changed,
                    "scope": scope_label,
                    "revision": result.revision,
                    "before": before_eff,
                    "after": after_eff,
                },
                tool_call_id,
            )
        except GraphBubbleUp:
            raise
        except DeploymentSettingConflictError:
            return error_command(_SCOPE_CHANGED_MESSAGE, tool_call_id, ok=False, code="scope_changed")
        except DeploymentSettingValidationError as exc:
            return error_command(
                "门槛数值不合法，请检查后重试。",
                tool_call_id,
                ok=False,
                code="invalid_values",
                errors=exc.errors,
            )
        except (DeploymentSettingEncryptionUnavailableError, MandateReadError) as exc:
            logger.warning("[DALTON_MANDATE_TOOL] action=%s failed: %s", act, type(exc).__name__)
            return error_command(
                "暂时读写不了赔率门槛，请稍后再试或联系管理员。",
                tool_call_id,
                ok=False,
                code="mandate_unavailable",
            )

    return [dalton_mandate]
