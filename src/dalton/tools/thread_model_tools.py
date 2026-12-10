"""`switch_thread_model`: let the main agent change the current thread's model,
reasoning effort and fast mode when explicitly asked by the user in a
user-initiated turn, or, after the user confirms a card, the account defaults
(default and Background models, reasoning effort, search engine) the Settings
page writes through ``PUT /users/me/preferences``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from collections.abc import Sequence
from typing import Annotated, Any, Literal, Optional

from fastapi import HTTPException
from langchain_core.messages import BaseMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, tool
from langgraph.prebuilt import InjectedState

from src.dalton.confirm_tokens import extract_decision_confirm_token
from src.dalton.llm.providers import ProviderDisabledError, ensure_provider_enabled
from src.dalton.llm.thread_model_dalton import (
    refuse_shared_workspace_thread,
    switch_thread_model,
)
from src.dalton.tools.thread_settings import http_error_text, patch_thread
from src.dalton.turn_origin import is_user_started_turn
from src.llms.llm import LLM as LLMFactory
from src.llms.preferences import custom_model, custom_model_names
from src.llms.reasoning import REASONING_LEVELS
from src.server.services.llm import user_models
from src.server.services.llm.claude_code import is_claude_code_model, rows_available
from src.tools.secretary._commands import InjectedToolCallId, hitl_confirm
from src.tools.wakeups.quiet import _last_boundary, _user_steer

logger = logging.getLogger(__name__)

_MAX_LISTED_CANDIDATES = 40

#: The card type of an account-defaults change; web, channels and the gateway match it.
ACCOUNT_DEFAULTS_ACTION_TYPE = "dalton_account_defaults"

_UNSET = "未设置（使用系统默认）"
_FOLLOWING = "未设置（跟随默认模型 "


def _running_model(config: Any) -> str | None:
    """The model this turn was built with (``dalton_turn_model`` in configurable)."""
    cfg = (config or {}).get("configurable") or {}
    value = str(cfg.get("dalton_turn_model") or "").strip()
    return value or None


def _running_run_id(config: Any) -> str | None:
    """The current turn's run_id (``run_id`` in configurable)."""
    cfg = (config or {}).get("configurable") or {}
    value = str(cfg.get("run_id") or "").strip()
    return value or None


def _steer_belongs_to_turn(
    message: BaseMessage,
    run_id: str | None,
    *,
    after_boundary: bool,
) -> bool:
    """Whether a checkpointed user steering message belongs to the current turn."""
    if not _user_steer(message):
        return False
    kwargs = message.additional_kwargs or {}
    held = kwargs.get("held_jobs") or kwargs.get("held_reports")
    if isinstance(held, dict) and held.get("run_id"):
        return bool(run_id) and str(held["run_id"]) == run_id
    return after_boundary


def _user_steered(
    messages: Sequence[BaseMessage],
    config: RunnableConfig | None = None,
) -> bool:
    """True only when a user steering message belongs to the current turn.

    Never scans backward across the turn boundary into an earlier turn that may
    have stopped before emitting an ``AIMessage``. Pre-turn steers-ahead
    messages placed before the opener only count when ``held_jobs.run_id``
    matches the current turn's ``run_id``.
    """
    configurable = (config or {}).get("configurable") or {}
    run_id = str(configurable.get("run_id") or "").strip() or None
    start = _last_boundary(messages)
    if any(
        _steer_belongs_to_turn(m, run_id, after_boundary=True)
        for m in messages[start + 1 :]
    ):
        return True
    if run_id and start > 0:
        return any(
            _steer_belongs_to_turn(m, run_id, after_boundary=False)
            for m in messages[:start]
        )
    return False


def _extract_run_identity(
    config: RunnableConfig | None,
) -> tuple[str | None, str | None]:
    """Extract ``(user_id, thread_id)`` from ``RunnableConfig.configurable``."""
    cfg = (config or {}).get("configurable") or {}
    user_id = str(cfg.get("user_id") or "").strip() or None
    thread_id = str(cfg.get("thread_id") or "").strip() or None
    return user_id, thread_id


def _is_direct_user_turn(
    config: RunnableConfig | None,
    messages: Sequence[BaseMessage],
) -> bool:
    """Accept only turns initiated directly by the user (``origin == 'user'``)
    or turns that received a live user steer.

    Unlike ``empty_call_retry._user_sent_turn`` — which also treats
    ``origin == 'agent'`` (Chief-of-Staff to analyst handoff) as interactive so
    empty tool retries still apply — ``switch_thread_model`` changes persistent
    conversation settings and must reject ``origin == 'agent'``, automation,
    wakeup/report-back (``system``), unknown origin, and subagent (``task:*``)
    turns unless the user explicitly steered this turn.
    """
    cfg = config or {}
    configurable = cfg.get("configurable") or {}
    if str(configurable.get("checkpoint_ns") or "").split("|", 1)[0].startswith("task:"):
        return False
    retried_origin = configurable.get("retried_origin")
    if retried_origin is not None and retried_origin not in ("user", "turn"):
        return bool(messages) and _user_steered(messages, cfg)
    if (cfg.get("metadata") or {}).get("origin") == "user":
        return True
    return bool(messages) and _user_steered(messages, cfg)


def _model_provider_pair(
    model_key: str,
    *,
    pref: dict[str, Any] | None = None,
    mc: Any = None,
) -> tuple[str | None, str | None]:
    """Return ``(provider, parent_provider)`` for a catalog, custom model, or custom provider."""
    if pref:
        custom = custom_model(pref, model_key)
        if custom is not None:
            provider = custom.get("provider")
            parent_provider = custom.get("parent_provider")
            if (
                not parent_provider
                and isinstance(provider, str)
                and mc is not None
            ):
                pinfo = mc.get_provider_info(provider)
                if isinstance(pinfo, dict):
                    parent_provider = pinfo.get("parent_provider")
            return (
                str(provider) if isinstance(provider, str) else None,
                str(parent_provider) if isinstance(parent_provider, str) else None,
            )
        for cp in pref.get("custom_providers") or []:
            if isinstance(cp, dict) and cp.get("name") == model_key:
                parent_provider = cp.get("parent_provider")
                return (
                    model_key,
                    str(parent_provider) if isinstance(parent_provider, str) else None,
                )
    if mc is not None:
        info = mc.get_model_config(model_key)
        if isinstance(info, dict):
            provider = info.get("provider")
            parent_provider = None
            if isinstance(provider, str):
                pinfo = mc.get_provider_info(provider)
                if isinstance(pinfo, dict):
                    parent_provider = pinfo.get("parent_provider")
            return (
                str(provider) if isinstance(provider, str) else None,
                str(parent_provider) if isinstance(parent_provider, str) else None,
            )
    return None, None


def _is_runtime_enabled(
    model_key: str,
    *,
    pref: dict[str, Any] | None = None,
    mc: Any = None,
) -> bool:
    """Whether ``model_key`` and its provider are enabled on this deployment."""
    if is_claude_code_model(model_key) and not rows_available():
        return False
    catalog = mc if mc is not None else LLMFactory.get_model_config()
    provider, parent_provider = _model_provider_pair(model_key, pref=pref, mc=catalog)
    if provider:
        try:
            ensure_provider_enabled(provider, parent_provider=parent_provider)
        except ProviderDisabledError:
            return False
    return True


def _selectable_entries(pref: dict[str, Any]) -> list[tuple[str, str | None]]:
    """Catalog + custom entries whose runtime and provider are enabled in this deployment."""
    mc = LLMFactory.get_model_config()
    return [
        (key, dn)
        for key, dn in _catalog_entries(pref)
        if _is_runtime_enabled(key, pref=pref, mc=mc)
    ]


def _custom_provider_names(pref: dict[str, Any]) -> set[str]:
    providers = pref.get("custom_providers")
    if not isinstance(providers, list):
        return set()
    return {
        cp["name"]
        for cp in providers
        if isinstance(cp, dict) and isinstance(cp.get("name"), str) and cp["name"]
    }


def _catalog_entries(pref: dict[str, Any]) -> list[tuple[str, str | None]]:
    """Return ``[(key, display_name)]`` for selectable catalog + custom models."""
    mc = LLMFactory.get_model_config()
    entries: dict[str, str | None] = {}

    listed = mc.listed_models()
    source_items = (
        listed
        if listed
        else [
            (k, v)
            for k, v in (mc.llm_config or {}).items()
            if isinstance(v, dict)
        ]
    )
    for key, info in source_items:
        entries[key] = info.get("display_name") if isinstance(info, dict) else None

    for cm in pref.get("custom_models") or []:
        if not isinstance(cm, dict) or not isinstance(cm.get("name"), str):
            continue
        name = cm["name"].strip()
        if not name:
            continue
        dn = cm.get("display_name")
        entries[name] = str(dn) if isinstance(dn, str) and dn.strip() else None

    return list(entries.items())


def _display_label(pref: dict[str, Any], key: str) -> str:
    """Human-readable label for a resolved model key."""
    custom = custom_model(pref, key)
    if custom is not None:
        dn = custom.get("display_name")
        if isinstance(dn, str) and dn.strip() and dn.strip() != key:
            return f"{dn.strip()} ({key})"
        return key
    entry = LLMFactory.get_model_config().get_model_config(key)
    dn = entry.get("display_name") if isinstance(entry, dict) else None
    return f"{dn} ({key})" if dn and dn != key else key


def _format_candidate(key: str, display_name: str | None) -> str:
    dn = display_name.strip() if isinstance(display_name, str) else ""
    return f"{dn} ({key})" if dn and dn != key else key


def _format_candidates(items: Sequence[tuple[str, str | None]]) -> str:
    shown = [_format_candidate(k, dn) for k, dn in items[:_MAX_LISTED_CANDIDATES]]
    suffix = f" 等共 {len(items)} 个" if len(items) > _MAX_LISTED_CANDIDATES else ""
    return ", ".join(shown) + suffix


def _resolve_model_target(
    raw_model: str,
    pref: dict[str, Any],
) -> tuple[str | None, str | None, str | None]:
    """Resolve a model key or case-insensitive exact ``display_name`` to
    ``(model_key, display_label, error_message)``.
    """
    candidate = str(raw_model or "").strip()
    entries = _catalog_entries(pref)
    selectable = _selectable_entries(pref)
    if not candidate:
        return (
            None,
            None,
            f"模型名称不能为空，请传入模型 ID 或显示名。可选模型：{_format_candidates(selectable)}。",
        )

    mc = LLMFactory.get_model_config()
    if (
        candidate in custom_model_names(pref)
        or candidate in _custom_provider_names(pref)
        or mc.get_model_config(candidate) is not None
    ):
        return candidate, _display_label(pref, candidate), None

    needle = candidate.casefold()
    exact_display_matches = [
        (key, dn)
        for key, dn in selectable
        if dn is not None and dn.strip().casefold() == needle
    ]
    if not exact_display_matches:
        exact_display_matches = [
            (key, dn)
            for key, dn in entries
            if dn is not None and dn.strip().casefold() == needle
        ]
    if len(exact_display_matches) == 1:
        key, _ = exact_display_matches[0]
        return key, _display_label(pref, key), None
    if len(exact_display_matches) > 1:
        return (
            None,
            None,
            f"模型名称 '{candidate}' 匹配到多个模型，请改用括号内的模型 ID：{_format_candidates(exact_display_matches)}。",
        )

    close_matches = [
        (key, dn)
        for key, dn in selectable
        if needle in key.casefold() or (dn is not None and needle in dn.casefold())
    ]
    pool = close_matches if close_matches else selectable
    return (
        None,
        None,
        f"未找到模型 '{candidate}'，请改用可选模型中的模型 ID 或显示名。可选模型：{_format_candidates(pool)}。",
    )


def _search_engines() -> dict[str, str]:
    """``{name: display_name}`` of the search engines the Settings page offers."""
    from src.tools.web.manifest import CAPABILITY_SEARCH, providers_with_capability

    return {
        name: spec.display_name or name
        for name, spec in providers_with_capability(CAPABILITY_SEARCH).items()
    }


def _resolve_search_engine(raw: str) -> tuple[str | None, str | None]:
    """A search engine name or display name to ``(name, error)``."""
    engines = _search_engines()
    needle = raw.strip().casefold()
    for name, label in engines.items():
        if needle in (name.casefold(), label.casefold()):
            return name, None
    options = "，".join(f"{label} ({name})" for name, label in engines.items())
    return None, f"修改失败：搜索引擎 '{raw}' 无效，可选：{options}，或 default（恢复系统默认）。"


def _account_confirm_token(
    user_id: str,
    tool_call_id: str,
    model_patch: dict,
    other_patch: dict,
    apply_default_to: str | None,
    before: dict,
) -> str:
    """Binds the card: its call, the values it shows before and after, and
    its answer for existing threads. A value changed elsewhere before the
    click gives a different token, so the old card writes nothing."""
    payload = json.dumps(
        {
            "action": "set_account_default",
            "user_id": user_id,
            "tool_call_id": tool_call_id,
            "before": before,
            "model_preference": model_patch,
            "other_preference": other_patch,
            "apply_default_to": apply_default_to,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


async def _set_account_defaults(
    user_id: str,
    *,
    model: str | None,
    background_model: str | None,
    reasoning_effort: str | None,
    search_engine: str | None,
    tool_call_id: str,
) -> str:
    """Change the account defaults after the user confirms a card showing each
    value before and after; the write is the Settings page's own handler."""
    from src.dalton.llm.account_defaults import validate_account_defaults
    from src.server.database.user import get_user_preferences

    row = await get_user_preferences(user_id, cached=False) or {}
    stored = user_models.model_preference_of(row)
    pref = user_models.without_removed_providers(stored)
    other = row.get("other_preference") or {}
    model_patch: dict[str, Any] = {}
    other_patch: dict[str, Any] = {}
    changes: list[tuple[str, str, str]] = []

    def _before_text(pref_key: str) -> str:
        key = pref.get(pref_key)
        if key:
            return _display_label(pref, key)
        if pref_key == "preferred_background_model":
            from src.server.services.llm.config import saved_default_model

            followed = saved_default_model(pref, "background")
            if followed:
                return f"{_FOLLOWING}{_display_label(pref, followed)}）"
        return _UNSET

    for pref_key, raw, label in (
        ("preferred_model", model, "默认模型"),
        ("preferred_background_model", background_model, "后台模型"),
    ):
        if raw is None:
            continue
        key, display, err = _resolve_model_target(raw, pref)
        if err is not None or key is None or display is None:
            return f"修改失败：{err or f'未找到模型 {raw!r}。'}"
        if not _is_runtime_enabled(key, pref=pref):
            candidates = _format_candidates(_selectable_entries(pref))
            return f"修改失败：模型 {display} 在当前服务中未启用。可选模型：{candidates}。"
        if pref_key == "preferred_background_model" and is_claude_code_model(key):
            return f"修改失败：{display} 是 Claude Code 模型，后台模型只支持常规对话模型，请换一个模型。"
        if pref.get(pref_key) != key:
            model_patch[pref_key] = key
            if pref_key == "preferred_background_model":
                # As the Settings page does: a chosen Background model stops following.
                model_patch["background_follows"] = None
            changes.append((label, _before_text(pref_key), display))

    if reasoning_effort is not None:
        effort = reasoning_effort.strip().lower()
        if effort != "default" and effort not in REASONING_LEVELS:
            return (
                f"修改失败：思考强度 '{reasoning_effort}' 无效，可选："
                f"{', '.join(REASONING_LEVELS)}，或 default（恢复各模型自己的默认值）。"
            )
        value = None if effort == "default" else effort
        if pref.get("reasoning_effort") != value:
            model_patch["reasoning_effort"] = value
            changes.append(
                ("默认思考强度", pref.get("reasoning_effort") or "未设置（各模型默认）", value or "清除账户默认值（按模型保存的设置仍优先）")
            )

    if search_engine is not None:
        if search_engine.strip().lower() == "default":
            engine = None
        else:
            engine, err = _resolve_search_engine(search_engine)
            if err is not None:
                return err
        if other.get("search_provider") != engine:
            other_patch["search_provider"] = engine
            engines = _search_engines()
            before = other.get("search_provider")
            changes.append(
                (
                    "默认搜索引擎",
                    engines.get(before, before) if before else _UNSET,
                    engines.get(engine, engine) if engine else _UNSET,
                )
            )

    if not changes:
        return "账户默认设置已是所要求的值，无需修改。"

    try:
        validate_account_defaults(
            model_patch or None,
            other_patch or None,
            stored_model_pref=row.get("model_preference") or {},
        )
    except HTTPException as exc:
        return f"修改失败：{http_error_text(exc)}"

    card_args = {label: f"{before} → {after}" for label, before, after in changes}
    # The card's answer for existing threads is the one written, so a scope
    # changed in another tab before the click moves nothing the card kept.
    apply_default_to: str | None = None
    if "preferred_model" in model_patch:
        apply_default_to = (
            "existing_threads"
            if pref.get("default_model_scope") == "existing_threads"
            else "new_threads"
        )
        card_args["现有对话"] = (
            "仍在用原默认模型的对话一并改用新模型"
            if apply_default_to == "existing_threads"
            else "单独选过模型的对话保持原模型。跟随账户默认的对话改用新默认模型。"
        )
    summary = "修改账户默认设置：" + "，".join(
        f"{label}改为 {after}" for label, _before, after in changes
    )
    # What the card shows as "before" (a followed default included) and the
    # saved values under it.
    expected_model = {key: stored.get(key) for key in model_patch}
    if "preferred_background_model" in model_patch and _before_text(
        "preferred_background_model"
    ).startswith(_FOLLOWING):
        # The card showed the Background model following the default model,
        # so the write holds to that default too.
        expected_model.setdefault("preferred_model", stored.get("preferred_model"))
    before = {
        "shown": {label: shown for label, shown, _after in changes},
        "model_preference": expected_model,
        "other_preference": {key: other.get(key) for key in other_patch},
    }
    token = _account_confirm_token(
        user_id, tool_call_id, model_patch, other_patch, apply_default_to, before
    )
    approved, response = hitl_confirm(
        ACCOUNT_DEFAULTS_ACTION_TYPE,
        {
            "name": "修改账户默认设置",
            "args": card_args,
            "summary": summary,
            "description": f"请核对下方改前与改后的设置，确认{summary}（可能影响之后对话的花费）",
            "tool_call_id": tool_call_id,
            "confirm_token": token,
        },
    )
    if not approved:
        return "用户取消了账户默认设置的修改，没有改动。"
    returned = extract_decision_confirm_token(response)
    if returned is None or not hmac.compare_digest(returned, token):
        return "确认校验未通过，没有修改。如需继续请重新发起。"

    from src.server.app.users import update_preferences
    from src.server.models.user import UserPreferencesUpdate

    try:
        result = await update_preferences(
            UserPreferencesUpdate(
                model_preference=model_patch or None,
                other_preference=other_patch or None,
                apply_default_to=apply_default_to,
                # The write lands only over the values the card showed.
                expect_model_preference=before["model_preference"] or None,
                expect_other_preference=before["other_preference"] or None,
            ),
            user_id,
        )
    except HTTPException as exc:
        detail = exc.detail
        if isinstance(detail, dict) and detail.get("code") == "preference_changed":
            return "设置已被修改，请重新确认：账户默认设置在确认前已被另外修改，这次没有写入。"
        if exc.status_code >= 500:
            return "修改账户默认设置失败，请稍后再试。"
        return f"修改失败：{http_error_text(exc)}"
    moved = getattr(result, "threads_reassigned", 0) or 0
    done = "，".join(f"{label}改为 {after}" for label, _before, after in changes)
    note = f"另有 {moved} 个仍在用原默认模型的对话已改用新模型。" if moved else ""
    return f"账户默认设置已更新：{done}。{note}"


def create_thread_model_tools() -> list[BaseTool]:
    """Build `[switch_thread_model]`, mounted for main agents only."""

    @tool("switch_thread_model")
    async def _switch_thread_model(
        config: RunnableConfig,
        action: Literal["switch", "set_account_default"] = "switch",
        model: str | None = None,
        reasoning_effort: str | None = None,
        fast_mode: bool | None = None,
        background_model: str | None = None,
        search_engine: str | None = None,
        state: Annotated[Optional[dict[str, Any]], InjectedState] = None,
        tool_call_id: Annotated[str, InjectedToolCallId] = "",
    ) -> str:
        """Change the current thread's model, reasoning effort or fast mode, or the account defaults, when the user explicitly asks for it.
        With "switch", call it on a turn the user started, or after the user asked for the change in a steering message on this turn. With "set_account_default", call it only on a turn the user started: automated, scheduled, wakeup, report-back and delegated turns are refused, even after a steering message. When only a subagent or delegated task needs a different model, pass `model` on that call instead.

        Args:
            action: "switch" (default) changes the current thread. "set_account_default" changes the defaults in Settings (new threads and background tasks use them); the user confirms a card showing each value before and after, and the change applies once they confirm. Use it only when the user asks to change the default, not just this thread, and only on a turn the user started (a steering message is not enough); it is refused in shared-workspace threads.
            model: Available model ID or the exact display name of a single model entry (case-insensitive). Built-in Antigravity models use effort-suffixed IDs (e.g. `gemini-4-neon-high-oauth`); if the user gives only a series name (such as `Gemini 4 Neon`) without an effort level, confirm the effort level first. With "set_account_default" it sets the default model. Leave it out to keep the current model.
            reasoning_effort: "none", "minimal", "low", "medium", "high", "xhigh" or "max"; "default" returns the thread to the user's Settings, or, with "set_account_default", clears only the account-level setting (a setting saved for a single model still wins). A level the model lacks runs at the nearest level it offers. Leave it out to keep the current setting.
            fast_mode: True turns the thread's fast mode on, False turns it off; "switch" only. Leave it out to keep the current setting.
            background_model: "set_account_default" only: the model background tasks use, given like `model`; Claude Code models are not allowed.
            search_engine: "set_account_default" only: the default web search engine, by name or display name; "default" returns to the system default.

        Returns:
            Short status confirmation of what changed and when it takes effect, or an error explaining why (listing available models, valid effort levels or search engines when relevant).

        With "switch", pass at least one of `model`, `reasoning_effort`, `fast_mode`, and tell the user the change applies from their next message onward and this reply still finishes on the current settings.
        """
        user_id, thread_id = _extract_run_identity(config)
        if action == "set_account_default":
            if not is_user_started_turn(config):
                return (
                    "拒绝修改：账户默认设置只能在用户自己发起的对话轮次中修改"
                    "（自动任务及其中的问答、定时唤醒、任务汇报、助手派发、子智能体，以及命令行或访问令牌发起的轮次除外，即使用户中途插话）。"
                )
            if not user_id:
                return "修改失败：缺少用户标识，无法确定账户。"
            if fast_mode is not None:
                return "修改失败：fast_mode 只用于当前对话（action=\"switch\"）。"
            if model is None and background_model is None and reasoning_effort is None and search_engine is None:
                return "修改失败：请至少传入 model、background_model、reasoning_effort 或 search_engine 之一。"
            if thread_id:
                try:
                    await refuse_shared_workspace_thread(thread_id)
                except HTTPException as exc:
                    detail = exc.detail
                    if isinstance(detail, dict) and detail.get("type") == "shared_thread_setting":
                        return "修改失败：账户默认设置请在自己的 Home 对话或「设置」页面修改。"
                    return f"修改失败：{http_error_text(exc)}"
            return await _set_account_defaults(
                user_id,
                model=model,
                background_model=background_model,
                reasoning_effort=reasoning_effort,
                search_engine=search_engine,
                tool_call_id=tool_call_id,
            )

        messages = list((state or {}).get("messages") or [])
        if not _is_direct_user_turn(config, messages):
            return (
                "拒绝修改：仅在用户本轮明确要求时可修改当前对话的模型、思考强度或快速模式"
                "（自动任务、定时唤醒、任务汇报、助手派发和子智能体轮次除外）。"
            )
        if background_model is not None or search_engine is not None:
            return "修改失败：background_model 与 search_engine 只用于账户默认设置（action=\"set_account_default\"）。"
        if not user_id or not thread_id:
            return "修改失败：缺少用户标识或对话标识，无法确定目标对话。"

        if model is None and reasoning_effort is None and fast_mode is None:
            return "修改失败：请至少传入 model、reasoning_effort 或 fast_mode 之一。"

        tuning: dict[str, Any] = {}
        if reasoning_effort is not None:
            effort = reasoning_effort.strip().lower()
            if effort != "default" and effort not in REASONING_LEVELS:
                return (
                    f"修改失败：思考强度 '{reasoning_effort}' 无效，可选："
                    f"{', '.join(REASONING_LEVELS)}，或 default（恢复设置中的默认值）。"
                )
            tuning["reasoning_effort"] = None if effort == "default" else effort
        if fast_mode is not None:
            tuning["fast_mode"] = fast_mode

        # Tuning first, so a refused PATCH leaves the model as it was.
        tuning_parts: list[str] = []
        if tuning:
            try:
                await refuse_shared_workspace_thread(thread_id)
                await patch_thread(user_id, thread_id, tuning)
            except HTTPException as exc:
                detail = exc.detail
                if isinstance(detail, dict) and detail.get("type") == "shared_thread_setting":
                    return (
                        "修改失败：共享工作区中的对话，模型、思考强度和快速模式均需在每条消息里选择，"
                        "本次未改动模型与对话设置。"
                    )
                return f"修改思考强度 / 快速模式失败：{http_error_text(exc)}"
            if "reasoning_effort" in tuning:
                effort_value = tuning["reasoning_effort"]
                tuning_parts.append(
                    f"思考强度设为 {effort_value}"
                    if effort_value
                    else "思考强度恢复为设置中的默认值"
                )
            if "fast_mode" in tuning:
                tuning_parts.append("快速模式已开启" if fast_mode else "快速模式已关闭")

        if model is None:
            return (
                f"{'，'.join(tuning_parts)}，从用户的下一条消息起生效；"
                "本轮仍按当前设置完成。"
            )
        changed, label, model_note, row = await _switch_model(
            config, user_id, thread_id, model
        )
        if not tuning_parts:
            return model_note
        if changed and tuning.get("reasoning_effort") and not (row or {}).get(
            "reasoning_effort"
        ):
            # A built-in variant carries its own effort; the switch cleared ours.
            tuning_parts[0] = "所选模型的思考强度随模型固定，未单独设置"
        if changed:
            tuning_parts.append(f"模型切换到 {label}")
        summary = (
            f"{'，'.join(tuning_parts)}，从用户的下一条消息起生效；"
            "本轮仍按当前设置完成。"
        )
        return summary if changed else f"{summary}{model_note}"

    async def _switch_model(
        config: RunnableConfig, user_id: str, thread_id: str, model: str
    ) -> tuple[bool, str, str, dict[str, Any] | None]:
        """Switch the thread's model: ``(changed, display_label, message, row)``,
        ``row`` the thread as written; ``changed`` is False when it was refused
        or already in use."""
        pref = await user_models.get_model_preference(user_id)
        resolved_key, display_label, err = _resolve_model_target(model, pref)
        if err is not None or resolved_key is None or display_label is None:
            return False, model, err or f"未找到模型 '{model}'。", None

        if not _is_runtime_enabled(resolved_key, pref=pref):
            candidates = _format_candidates(_selectable_entries(pref))
            return False, model, f"切换模型失败：模型 {display_label} 在当前服务中未启用。可选模型：{candidates}。", None

        try:
            running_run_id = _running_run_id(config)
            result = await switch_thread_model(
                user_id,
                thread_id,
                resolved_key,
                defer_handoff=True,
                model_pref=pref,
                short_circuit_default=True,
                running_model=_running_model(config),
                **({"running_run_id": running_run_id} if running_run_id else {}),
            )
        except HTTPException as exc:
            detail = exc.detail
            msg = detail.get("message") if isinstance(detail, dict) else str(detail)
            if isinstance(detail, dict) and detail.get("type") == "model_unavailable":
                candidates = _format_candidates(_selectable_entries(pref))
                return False, model, f"切换模型失败：{msg} 可选模型：{candidates}。", None
            return False, model, f"切换模型失败：{msg}", None

        if not result.changed:
            return False, display_label, f"当前对话已在使用模型 {display_label}，无需切换。", None

        return True, display_label, f"已切换到 {display_label}，从用户的下一条消息起生效；本轮仍由当前模型完成。", result.thread

    return [_switch_thread_model]


_DEFAULT_TOOLS = create_thread_model_tools()
switch_thread_model_tool = _DEFAULT_TOOLS[0]
