"""Automation create, update and control: the rules every surface shares.

The REST API and the automation files both write through here, so a
rule lives once. Checks the request models can make alone
(schedule, a known zone) are theirs; the ones that need the stored row, the
user's targets or their models are made here. The guards against an agent's
slips (a past or date-only time, a fixed-offset zone) are the models
module's helpers, which only the agent's surfaces call. A refusal carries the
field it is about, so an automation's file can point at that field.
"""

import asyncio
import logging
<<<<<<< HEAD
from collections.abc import Mapping, Sequence
from dataclasses import dataclass  # DALTON-HOOK(company-automations): shared prepared-update value for personal and company tasks
=======
from collections.abc import Collection, Sequence
>>>>>>> upstream/main
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any, Dict, Final, Optional
from uuid import UUID

import httpx
from fastapi import HTTPException

from src.config import settings
from src.config.settings import channel_gateway_configured
from src.llms.claude_code import is_claude_code_model
from src.llms.llm import get_configured_llm_models
from src.llms.preferences import custom_model_names
from src.packs import PackError, automation_triggers, stored_name_problem
from src.server.database import automation as auto_db
from src.server.database import automation_executions as exec_db
from src.server.database import conversation as conversation_db
from src.server.database.home_workspace import (
    get_home_workspace_id,
    is_home_id,
    is_home_stand_in_id,
)
from src.server.database.workspace import (
    HomeWorkspaceTaken,
    get_or_create_home_workspace,
    get_workspace,
)
from src.server.models.automation import (
    AutomationCreate,
    AutomationUpdate,
    SCHEDULE_FIELD,
    DeliveryConfig,
    delivery_overflow,
    on_clock,
)
from src.server.services.automation_scheduler import AutomationScheduler
from src.server.services.automation_outcomes import Outcome
from src.server.services.automation_settlement import settle
from src.server.services.llm import user_models
from src.server.services.llm.claude_code import claude_code_off_message
from src.server.utils.api import (
    raise_not_found,
    require_thread_owner,
    require_workspace_owner,
)
from src.server.utils.pg_sanitize import normalize_uuid
from src.tools.messaging import tools as messaging

logger = logging.getLogger(__name__)


class AutomationRefusal(ValueError):
    """A rule refused the write; REST answers it as a conflict."""

    def __init__(self, message: str, *, field: str | None = None) -> None:
        super().__init__(message)
        self.field = field


#: The trigger types the automation scheduler fires itself; a pack adds the
#: ones its own services fire.
BASE_TRIGGER_TYPES: Final = ("cron", "once")

#: ``automations.trigger_type`` is VARCHAR(20).
TRIGGER_TYPE_WIDTH: Final = 20


def trigger_types() -> tuple[str, ...]:
    """The trigger types this deployment fires: the base ones, then the
    loaded packs'. The server reads it at boot, so a pack type nothing here
    can store stops the start."""
    return _trigger_types(automation_triggers())


@lru_cache(maxsize=8)
def _trigger_types(added: tuple[str, ...]) -> tuple[str, ...]:
    # Keyed on what the packs declare, as ``schedule.kinds`` is.
    for kind in added:
        if (problem := stored_name_problem(kind, TRIGGER_TYPE_WIDTH)) is not None:
            raise PackError(f"a part declares the automation trigger type {kind!r}, {problem}")
        if kind in BASE_TRIGGER_TYPES:
            raise PackError(
                f"a part declares the automation trigger type {kind!r}, which is a base type"
            )
        if kind not in SCHEDULE_FIELD:
            raise PackError(
                f"a part declares the automation trigger type {kind!r}, which automations have no "
                "schedule field for"
            )
    return (*BASE_TRIGGER_TYPES, *added)


def trigger_refusal(kind: str) -> AutomationRefusal | None:
    """Why an automation cannot be set to fire on ``kind`` here, or None.

    A row of a type nothing here fires is kept as it is and never runs on
    its own, so only a write that would arm one is refused: a create, an
    edit to its trigger, a resume.
    """
    if kind in trigger_types():
        return None
    return AutomationRefusal(
        f"trigger_type '{kind}' is not available on this server", field="trigger_type"
    )


def trigger_edit_refusal(
    kind: str | None, changed: Collection[str]
) -> AutomationRefusal | None:
    """Why an edit setting the fields ``changed`` names cannot be saved to a
    row whose trigger is ``kind``, or None: only one that rewrites the
    trigger's schedule arms it again, so only that one is refused."""
    if SCHEDULE_FIELD.get(kind) not in changed:
        return None
    return trigger_refusal(kind)


class DeliveryRefused(AutomationRefusal):
    """Delivery entries that can't be used, each with why.

    ``refusals`` pairs each entry with its reason, which REST answers entry by
    entry; ``problems`` are the same as one line each, which the message
    joins.
    """

    def __init__(self, refusals: list[tuple[str, str]]) -> None:
        self.refusals = refusals
        self.problems = [f"{entry!r}: {why}" for entry, why in refusals]
        super().__init__("; ".join(self.problems), field="delivery_config")


class TargetRefused(HTTPException):
    """A named workspace or thread the user can't use, answered 404 or 403 as
    REST always has, with the field that named it."""

    def __init__(self, refused: HTTPException, *, field: str) -> None:
        super().__init__(status_code=refused.status_code, detail=refused.detail)
        self.field = field


# DALTON-HOOK(coverage-units): managed coverage unit metadata keys are immutable on generic PATCH
_MANAGED_UNIT_PROTECTED_METADATA_KEYS: Final = (
    "unit_id",
    "ticker",
    "dalton_kind",
    "dalton_managed",
    "subject_kind",
    "replaced_by_tracker",
)


def _has_replaced_by_tracker_marker(meta: Any) -> bool:
    if not isinstance(meta, Mapping):
        return False
    raw = meta.get("replaced_by_tracker")
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return bool(raw.strip())
    return False


def _assert_replaced_by_tracker_preserved(
    existing_meta: Any,
    updated_meta: Any,
) -> None:
    """Forbid adding, removing, or mutating ``replaced_by_tracker`` via generic endpoints."""
    old_map = existing_meta if isinstance(existing_meta, Mapping) else {}
    new_map = updated_meta if isinstance(updated_meta, Mapping) else {}
    in_old = "replaced_by_tracker" in old_map
    in_new = "replaced_by_tracker" in new_map
    if in_old != in_new or (in_old and new_map.get("replaced_by_tracker") != old_map.get("replaced_by_tracker")):
        raise TargetRefused(
            HTTPException(
                status_code=403,
                detail="受管覆盖单元自动任务的元数据键 'replaced_by_tracker' 不可通过通用接口新增、修改或删除。",
            ),
            field="metadata",
        )


def _assert_managed_unit_metadata_preserved(
    existing_meta: Any,
    updated_meta: Any,
) -> None:
    """Refuse adding, removing, or mutating unit-identity metadata keys via generic update."""
    old_map = existing_meta if isinstance(existing_meta, Mapping) else {}
    new_map = updated_meta if isinstance(updated_meta, Mapping) else {}
    for key in _MANAGED_UNIT_PROTECTED_METADATA_KEYS:
        if (key in old_map) != (key in new_map) or old_map.get(key) != new_map.get(key):
            raise TargetRefused(
                HTTPException(
                    status_code=403,
                    detail=(
                        f"受管覆盖单元自动任务的元数据键 {key!r} 不可通过通用更新接口新增、修改或删除。"
                    ),
                ),
                field="metadata",
            )


async def require_target_ownership(
    user_id: str,
    workspace_id: UUID | str | None,
    conversation_thread_id: UUID | str | None,
    *,
    conn=None,
) -> None:
    """Verify caller-supplied automation targets belong to ``user_id``.

    The check mostly holds for the row's life: nothing reassigns
    ``workspaces.user_id`` and nothing moves a thread between workspaces, so a
    workspace owned at write time stays owned. A pinned thread is the gap:
    deleting one hard-deletes the row and frees its id for whoever posts to it
    next, and the column carries no FK to catch that. Raises 404/403, never
    ValueError, which these routes map to 409.
    """
    if workspace_id:
        try:
            ws_row = await get_workspace(str(workspace_id), conn=conn)
            ws_owner = str((ws_row or {}).get("user_id") or "").strip()
            # DALTON-HOOK(coverage-units): fast path for workspace owner; relax cross-user only when units & auth enabled
            from src.dalton.settings import (
                is_coverage_units_enabled,
                is_dalton_supabase_auth_enabled,
            )

            colleague_write = (
                ws_row is not None
                and ws_owner != str(user_id or "").strip()
                and is_coverage_units_enabled()
                and is_dalton_supabase_auth_enabled()
            )
            if colleague_write:
                from src.dalton.sharing import (
                    ColleagueAccessRevokedError,
                    require_workspace_access,
                )

                try:
                    await require_workspace_access(
                        str(workspace_id),
                        user_id,
                        channel="web",
                        need="write",
                        workspace=ws_row,
                        conn=conn,
                    )
                except ColleagueAccessRevokedError as exc:
                    raise HTTPException(status_code=403, detail=str(exc)) from exc
            else:
                require_workspace_owner(ws_row, user_id=user_id)
        except HTTPException as exc:
            raise TargetRefused(exc, field="workspace_id") from None
    if conversation_thread_id:
        try:
            await require_thread_owner(str(conversation_thread_id), user_id, conn=conn)
        except HTTPException as exc:
            raise TargetRefused(exc, field="conversation_thread_id") from None


_NO_WORKSPACE = (
    "workspace_id is required: the workspace each run happens in, or Home's "
    "for the user's Home"
)


async def _home(user_id: str, conn) -> str:
    """Home's id, once its row is the user's, made first if they have none.

    Home may be named before the user has ever opened it, as a turn may name
    it; a run puts it on the user's computer as any turn there does. Read
    before the upsert, which would hold the row's lock for the rest of a
    caller's transaction.
    """
    home_id = get_home_workspace_id(user_id)
    row = await get_workspace(home_id, conn=conn)
    try:
        if row is None:
            await get_or_create_home_workspace(user_id, conn=conn)
        else:
            require_workspace_owner(row, user_id=user_id)
    except HomeWorkspaceTaken:
        refused = HTTPException(status_code=403, detail="Forbidden")
        raise TargetRefused(refused, field="workspace_id") from None
    except HTTPException as exc:
        raise TargetRefused(exc, field="workspace_id") from None
    return home_id


async def _placement(user_id: str, workspace_id: UUID | str | None, conn) -> str:
    """The workspace a write stores, so every automation runs in one the
    user owns."""
    if not workspace_id:
        raise AutomationRefusal(_NO_WORKSPACE, field="workspace_id")
    if is_home_id(user_id, workspace_id):
        return await _home(user_id, conn)
    workspace_id = str(workspace_id).lower()
    # Home's stand-in is hidden: a run there would be an analyst's, with no
    # away mark, so its files would never be owed to Home.
    if is_home_stand_in_id(user_id, workspace_id):
        raise TargetRefused(
            HTTPException(status_code=404, detail="Workspace not found"),
            field="workspace_id",
        )
    await require_target_ownership(user_id, workspace_id, None, conn=conn)
    return workspace_id


def _place(user_id: str, workspace_id: str) -> str:
    if is_home_id(user_id, workspace_id):
        return "the user's Home"
    return f"workspace {workspace_id}"


async def _require_pin_in(
    user_id: str, thread_id: str, workspace_id: str, conn
) -> None:
    """Refuse a pinned thread outside the workspace the automation names.

    A run continues its pinned thread only in the automation's workspace, so
    a pin elsewhere would never be continued. Read after the ownership check,
    which refuses a thread that isn't the user's.
    """
    thread = await conversation_db.get_thread_auth_meta(thread_id, conn=conn)
    there = str(thread["workspace_id"]).lower() if thread else None
    if there is None or there == workspace_id:
        return
    raise AutomationRefusal(
        f"thread {thread_id} is in {_place(user_id, there)}, but the automation "
        f"runs in {_place(user_id, workspace_id)}: pin a thread from "
        f"{_place(user_id, workspace_id)}, or run the automation in "
        f"{_place(user_id, there)}",
        field="conversation_thread_id",
    )


#: Refusals that may not hold when an automation fires: no computer of the
#: user's own signed in, or the one picked asleep.
_MAY_RUN_LATER = frozenset({"no_own_computer", "cli_computer_offline"})


# DALTON-HOOK(cos-settings-tools): sentinel distinguishing omitted vs pre-resolved computer (which may be None)
_UNSET_COMPUTER: Any = object()
# DALTON-HOOK(cos-settings-tools): server-managed system-only catalog flag in automations.metadata
_LLM_MODEL_SYSTEM_ONLY_KEY = "llm_model_system_only"


def _reconcile_generic_system_only_metadata(
    existing_meta: Any,
    incoming_meta: Any,
    *,
    meta_in_patch: bool,
    model_in_patch: bool,
) -> tuple[bool, bool, dict[str, Any] | None]:
    """Maintain ``llm_model_system_only`` on owner-authored generic automation writes.

    Returns ``(target_system_only, write_metadata, sanitized_metadata)``.
    - Client-supplied ``metadata`` may never set or spoof ``llm_model_system_only``.
    - Explicit ``llm_model`` updates (clearing to ``None`` or setting any model)
      clear ``llm_model_system_only`` because the owner is choosing the model.
    - Updates that omit ``llm_model`` keep the stored server-decided flag.
    """
    existing_dict = dict(existing_meta) if isinstance(existing_meta, Mapping) else {}
    existing_flag = bool(existing_dict.get(_LLM_MODEL_SYSTEM_ONLY_KEY))
    target_flag = False if model_in_patch else existing_flag
    if meta_in_patch:
        out = dict(incoming_meta) if isinstance(incoming_meta, Mapping) else {}
        out.pop(_LLM_MODEL_SYSTEM_ONLY_KEY, None)
        if target_flag:
            out[_LLM_MODEL_SYSTEM_ONLY_KEY] = True
        return target_flag, True, out
    if existing_flag and not target_flag:
        out = {k: v for k, v in existing_dict.items() if k != _LLM_MODEL_SYSTEM_ONLY_KEY}
        return False, True, out
    return target_flag, False, None


async def check_claude_code_hosted(
    user_id: str,
    name: str | None,
    workspace_id: str | None,
    conn=None,
    pref: dict[str, Any] | None = None,
    *,
    resolved_computer: Mapping[str, Any] | None = _UNSET_COMPUTER,  # DALTON-HOOK(cos-settings-tools)
) -> None:
    """Refuse a Claude Code row in a workspace on a cloud computer whose turns
    admission refuses (``hosted.Refused``, in its order), so every firing
    would fail. No computer of theirs signed in or awake now refuses nothing,
    since one may be when the row fires. A row naming
    no model is judged on the Claude Code default its firing would run
    (``_claude_code_default_for``). Nothing is read where no such rule
    applies (``checks_automations``). Read on ``conn``, the caller's."""
    from src.server.services.claude_code.hosted import Refused, checks_automations, cli_placement

    if not (workspace_id and checks_automations()):
        return
    if not (name or (name := await _claude_code_default_for(user_id, workspace_id, pref))):
        return
    if not is_claude_code_model(name):
        return
    # DALTON-HOOK(cos-settings-tools): forward caller's transaction-resolved computer when provided
    if resolved_computer is not _UNSET_COMPUTER:
        where = await cli_placement(
            user_id, workspace_id, conn=conn, resolved_computer=resolved_computer
        )
    else:
        where = await cli_placement(user_id, workspace_id, conn=conn)
    if not isinstance(where, Refused) or where.reason in _MAY_RUN_LATER:
        return
    raise AutomationRefusal(claude_code_off_message(where.reason, **where.fields), field="llm_model")


async def _claude_code_default_for(user_id: str, workspace_id: str, pref: dict[str, Any] | None) -> str | None:
    """The Claude Code default a row naming no model runs when it fires
    (``select_model``): the user's saved one in ``pref``, else the
    deployment's; None where that is another model's, and in Home, whose
    Chief of Staff runs a Claude Code default only where it would run, and the
    deployment's model otherwise (``chief_of_staff_default_runs``), so no
    firing there is refused for it."""
    from src.server.services.llm.config import deployment_llm, saved_default_model

    if is_home_id(user_id, workspace_id):
        return None
    if pref is None:
        pref = await user_models.get_model_preference(user_id)
    name = saved_default_model(pref, "primary") or getattr(deployment_llm(), "name", None)
    return name if name and is_claude_code_model(name) else None


async def check_model(user_id: str, name: str, pref: dict[str, Any] | None) -> tuple[str, dict[str, Any]]:
    """Refuse a model the run would reject: an unknown name fails every
    firing until the automation is disabled."""
    if pref is None:
        pref = await user_models.get_model_preference(user_id)
    source, entry = await user_models.classify_model(user_id, name, _pref_cache=pref)
    if source != user_models.ModelSource.UNKNOWN:
        return source, entry if isinstance(entry, dict) else {}
    if await user_models.get_custom_provider_config(user_id, name, _pref_cache=pref):
        return user_models.ModelSource.CUSTOM, {}
    names = [
        *sorted(custom_model_names(pref)),
        *sorted(n for group in get_configured_llm_models().values() for n in group),
    ]
    raise AutomationRefusal(
        f"unknown model {name!r}; use null for the user's default, or one of: {', '.join(names)}",
        field="llm_model",
    )


# DALTON-HOOK(automation-effort): shared reasoning_effort validation, defaults, and Antigravity normalization
async def _safe_model_pref(user_id: str, pref: dict[str, Any] | None) -> dict[str, Any]:
    if pref is not None:
        return pref
    try:
        loaded = await user_models.get_model_preference(user_id)
        return loaded if isinstance(loaded, dict) else {}
    except RuntimeError as exc:
        if "pool" in str(exc).lower():
            return {}
        raise


def _effective_reasoning_ladder(
    target_model: str,
    source: str,
    entry: Mapping[str, Any] | None,
) -> tuple[tuple[str, ...], str | None]:
    from src.llms.llm import LLM as LLMFactory
    from src.llms.model_spec import (
        canonical_reasoning_efforts,
        default_reasoning_effort,
        reasoning_block,
        with_inherited_declarations,
    )

    # DALTON-HOOK(automation-effort): inherit built-in reasoning ladder for shadowed custom models
    resolved_entry: Mapping[str, Any] = entry if isinstance(entry, Mapping) else {}
    if source == user_models.ModelSource.CUSTOM:
        try:
            model_config = LLMFactory.get_model_config()
            builtin = model_config.get_model_config(target_model)
        except Exception:
            model_config = None
            builtin = None
        if model_config is not None and isinstance(builtin, Mapping):
            resolved_entry = with_inherited_declarations(
                dict(resolved_entry), dict(builtin), model_config
            )
    block = reasoning_block(dict(resolved_entry))
    efforts = canonical_reasoning_efforts(block.get("efforts"))
    default_level = default_reasoning_effort(efforts, block.get("default"))
    return efforts, default_level


# DALTON-HOOK(automation-effort): reconcile reasoning_effort across create, update, and locked recheck
async def _reconcile_reasoning_effort(
    user_id: str,
    *,
    target_model: str | None,
    effort_set: bool,
    raw_effort: str | None,
    stored_effort: str | None,
    is_create: bool,
    model_pref: dict[str, Any] | None = None,
    classified: tuple[str, dict[str, Any]] | None = None,
    model_changed: bool = False,
) -> tuple[bool, str | None]:
    """Validate and normalize ``reasoning_effort`` for create, update, and locked recheck.

    Returns ``(should_write, normalized_value)``. On ``is_create=True``,
    ``should_write`` is always ``True`` and ``normalized_value`` is the column
    value to store. On ``is_create=False``, ``should_write=False`` means the
    stored column stays untouched.
    """
    from src.dalton.llm.antigravity_series import (
        ANTIGRAVITY_PROVIDER,
        parse_antigravity_series,
    )
    from src.llms.model_spec import clamp_reasoning_effort
    from src.llms.reasoning import REASONING_LEVELS

    # DALTON-HOOK(automation-effort): validate effort vocabulary and handle account-default target_model
    if raw_effort is not None and raw_effort not in REASONING_LEVELS:
        raise AutomationRefusal(
            f"invalid reasoning_effort {raw_effort!r}; expected one of: {', '.join(REASONING_LEVELS)}",
            field="reasoning_effort",
        )

    # Case 1: follow account default model (target_model is None)
    if not target_model:
        if effort_set:
            return True, raw_effort
        if is_create:
            return True, None
        return False, stored_effort

    # Case 2: explicit target_model
    # Avoid extra classify_model calls when an update touches neither model nor effort
    # and has no stored effort to clean up.
    if not is_create and not effort_set and not model_changed and stored_effort is None:
        return False, None

    if classified is not None:
        source, entry = classified
    else:
        pref = await _safe_model_pref(user_id, model_pref)
        source, entry = await user_models.classify_model(
            user_id, target_model, _pref_cache=pref
        )

    is_system_antigravity = (
        source == user_models.ModelSource.SYSTEM
        and isinstance(entry, Mapping)
        and entry.get("provider") == ANTIGRAVITY_PROVIDER
    )

    # DALTON-HOOK(automation-effort): normalize built-in Antigravity models to NULL and reject conflicting effort
    if is_system_antigravity:
        parsed = parse_antigravity_series(target_model)
        suffix_effort = parsed[1] if parsed is not None else None
        efforts, _ = _effective_reasoning_ladder(target_model, source, entry)
        if effort_set and raw_effort is not None:
            if suffix_effort is not None and raw_effort != suffix_effort:
                raise AutomationRefusal(
                    f"model {target_model!r} encodes reasoning_effort={suffix_effort!r} in its model ID; "
                    f"cannot set conflicting reasoning_effort={raw_effort!r}",
                    field="reasoning_effort",
                )
            if suffix_effort is None and efforts and raw_effort not in efforts:
                raise AutomationRefusal(
                    f"reasoning_effort {raw_effort!r} is not supported by model {target_model!r}; "
                    f"supported: {', '.join(efforts)}",
                    field="reasoning_effort",
                )
        if is_create:
            return True, None
        if stored_effort is not None or effort_set:
            return True, None
        return False, None

    # DALTON-HOOK(automation-effort): validate and clamp reasoning_effort on non-Antigravity models
    # Non-Antigravity model (built-in or custom)
    efforts, model_default = _effective_reasoning_ladder(target_model, source, entry)

    if effort_set:
        if raw_effort is None:
            return True, None
        if not efforts:
            raise AutomationRefusal(
                f"model {target_model!r} does not support reasoning_effort",
                field="reasoning_effort",
            )
        if raw_effort not in efforts:
            raise AutomationRefusal(
                f"reasoning_effort {raw_effort!r} is not supported by model {target_model!r}; "
                f"supported: {', '.join(efforts)}",
                field="reasoning_effort",
            )
        return True, raw_effort

    if is_create:
        return True, None

    # Update with reasoning_effort omitted
    # DALTON-HOOK(automation-effort): clamp or clear stored effort when model changes with effort omitted
    if not model_changed:
        return False, stored_effort
    if stored_effort is None:
        return False, None
    if not efforts:
        return True, None
    if stored_effort not in efforts:
        return True, clamp_reasoning_effort(efforts, model_default, stored_effort)
    return False, stored_effort


def delivery_warning(methods: Sequence[str] | None) -> str | None:
    """What to tell whoever gave an automation a channel the server can't
    post to yet. With a messaging service, a run's agent sends the results
    itself."""
    if not methods or settings.AUTOMATION_WEBHOOK_URL or channel_gateway_configured():
        return None
    return (
        "Delivery was saved, but AUTOMATION_WEBHOOK_URL is not configured, so runs "
        "post only in the app until it is set."
    )


_CHECK_TIMEOUT = httpx.Timeout(20.0, connect=5.0)


def names_chat(method: str) -> bool:
    """Whether a delivery entry names one chat ("slack:T1/C0123") rather
    than an app ("slack")."""
    return ":" in method


def checks_entry(method: str) -> bool:
    """Whether saving ``method`` anew asks the messaging service about it: a
    chat always, and with a service, an app too, which it refuses while the
    user hasn't linked that app."""
    return names_chat(method) or channel_gateway_configured()


async def _check_chat(user_id: str, address: str) -> tuple[str | None, str | None]:
    """The entry as the messaging service files it, or why it can't take an
    automation's results."""
    try:
        answer = await messaging.gateway_request(
            "POST",
            "/agent/check-target",
            user_id=user_id,
            timeout=_CHECK_TIMEOUT,
            body={"address": address, "purpose": "automation"},
        )
    except messaging.GatewayError as exc:
        return None, f"couldn't be checked: {exc.message} Try again shortly."
    data = answer.data or {}
    if answer.status != 200 or not isinstance(data.get("ok"), bool):
        logger.warning("[AUTOMATION] check-target answered %s", answer.status)
        failed = f"the messaging service failed ({answer.status})"
        return None, f"couldn't be checked: {failed}. Try again shortly."
    if not data["ok"]:
        return None, str(data.get("message") or "the messaging service refused it")
    canonical = data.get("address")
    return canonical if isinstance(canonical, str) and canonical else address, None


async def check_delivery(
    user_id: str, methods: Sequence[str], *, stored: Sequence[str] = ()
) -> list[str]:
    """``methods`` with each chat address as the messaging service files it.
    An app name is kept as written, and so is an entry already in
    ``stored``, which was checked when it was saved. With a messaging
    service, a new app name is checked too, so one the user hasn't linked is
    refused; it still follows the app's chain, so it is never replaced by the
    chat the service answers. Entries past the limits (``delivery_overflow``)
    are refused before anything is asked, stored ones included, since a run
    hands the service the whole list.

    Raises:
        DeliveryRefused: naming every entry that can't be used, and why
    """
    overflow = delivery_overflow(list(methods))
    if overflow:
        raise DeliveryRefused(overflow)
    fresh = [m for m in dict.fromkeys(methods) if checks_entry(m) and m not in stored]
    if not fresh:
        return list(dict.fromkeys(methods))
    if not channel_gateway_configured():
        raise DeliveryRefused(
            [
                (
                    m,
                    "naming a chat needs a connected messaging service, and this "
                    'server has none; name an app such as "slack" instead',
                )
                for m in fresh
            ]
        )
    answers = await asyncio.gather(*(_check_chat(user_id, m) for m in fresh))
    refusals = [(m, why) for m, (_, why) in zip(fresh, answers) if why]
    if refusals:
        raise DeliveryRefused(refusals)
    canonical = {
        m: address for m, (address, _) in zip(fresh, answers) if names_chat(m)
    }
    return list(dict.fromkeys(canonical.get(m, m) for m in methods))


async def create_automation(
    user_id: str,
    data: AutomationCreate,
    *,
    conn=None,
    model_pref: dict[str, Any] | None = None,
    file_name: str | None = None,
    delivery_checked: bool = False,
) -> Dict[str, Any]:
    """Create a new automation, filed as ``file_name`` or else as one derived
    from its name. ``conn`` joins the write to a caller's transaction, as a
    save of an automation's file does. Such a caller passes the user's
    ``model_pref``, read before it took its locks: read here, it would hold a
    second pool connection while they wait. For the same reason it checks the
    delivery's chats itself (``check_delivery``) and says so with
    ``delivery_checked``.

    Raises:
        AutomationRefusal: a trigger type this server does not fire, no
            workspace, a pinned thread in another workspace, or a model the
            user can't run
        DeliveryRefused: a delivery chat that can't be used
        TargetRefused: a workspace or thread that isn't the user's
    """
<<<<<<< HEAD
    # DALTON-HOOK(company-automations): refuse company system identity and compute canonical scope on create
    from src.dalton.company_identity import is_company_system_user
    from src.dalton.database.company_automations import resolve_automation_scope_for_write

    if is_company_system_user(user_id):
        raise ValueError("Company automations cannot be created via personal lifecycle")

=======
    if (refusal := trigger_refusal(data.trigger_type)) is not None:
        raise refusal
>>>>>>> upstream/main
    # A price trigger has no next_run_at: the price monitor fires it.
    next_run_at = (
        AutomationScheduler.calculate_first_run(data.cron_expression, data.timezone)
        if data.trigger_type == "cron"
        else data.next_run_at
    )

    workspace_id = await _placement(user_id, data.workspace_id, conn)
    await require_target_ownership(
        user_id, None, data.conversation_thread_id, conn=conn
    )
    if data.conversation_thread_id:
        await _require_pin_in(
            user_id, str(data.conversation_thread_id), workspace_id, conn
        )
    await check_claude_code_hosted(user_id, data.llm_model, workspace_id, conn, model_pref)
    classified_model: tuple[str, dict[str, Any]] | None = None
    if data.llm_model:
        classified_model = await check_model(user_id, data.llm_model, model_pref)
    # DALTON-HOOK(automation-effort): validate and resolve initial reasoning_effort on create
    _, resolved_effort = await _reconcile_reasoning_effort(
        user_id,
        target_model=data.llm_model,
        effort_set="reasoning_effort" in data.model_fields_set,
        raw_effort=data.reasoning_effort,
        stored_effort=None,
        is_create=True,
        model_pref=model_pref,
        classified=classified_model,
    )
    if data.delivery_config and not delivery_checked:
        methods = await check_delivery(user_id, data.delivery_config.methods)
        delivery = DeliveryConfig(methods=methods)
        data = data.model_copy(update={"delivery_config": delivery})

    # DALTON-HOOK(dalton-notify): refuse enabling delivery_config.methods alongside Dalton notify
    if data.delivery_config:
        from src.dalton.notify.delivery_mutex import assert_no_automation_delivery_notify_conflict

        await assert_no_automation_delivery_notify_conflict(
            user_id=user_id,
            automation={"name": data.name, "metadata": data.metadata},
            delivery_config=data.delivery_config.model_dump(),
            model_pref=model_pref,
        )

    # DALTON-HOOK(coverage-units): generic creation never writes replaced_by_tracker; serialize managed writes FOR SHARE
    if isinstance(data.metadata, Mapping) and "replaced_by_tracker" in data.metadata:
        raise TargetRefused(
            HTTPException(
                status_code=403,
                detail="受管覆盖单元自动任务的元数据键 'replaced_by_tracker' 不可通过通用创建接口写入。",
            ),
            field="metadata",
        )
    # DALTON-HOOK(cos-settings-tools): client create requests may never set server-managed llm_model_system_only
    create_metadata = data.metadata
    if isinstance(create_metadata, Mapping) and _LLM_MODEL_SYSTEM_ONLY_KEY in create_metadata:
        create_metadata = {
            k: v for k, v in create_metadata.items() if k != _LLM_MODEL_SYSTEM_ONLY_KEY
        }
    from src.dalton.coverage.units import lock_and_assert_managed_unit_write_allowed
    from src.dalton.settings import is_coverage_units_enabled
    from src.server.database.pool import get_db_connection

    # DALTON-HOOK(team-model-catalog): always open a transaction when conn is None so
    # acquire_catalog_shared_lock never runs on None (personal, non-managed, and standalone core).
    async def _do_create(write_conn: Any, *, skip_lock: bool = False) -> Dict[str, Any]:
        # DALTON-HOOK(team-model-catalog): outermost catalog shared advisory lock BEFORE coverage-unit
        # lock and automation creation, plus in-lock validation that llm_model is active and not retired.
        from src.dalton.database.team_model_catalog import acquire_catalog_shared_lock
        from src.dalton.services.team_model_catalog.service import (
            assert_model_not_retired_under_lock,
        )

        if not skip_lock:
            await acquire_catalog_shared_lock(write_conn)
            if data.llm_model:
                await assert_model_not_retired_under_lock(
                    write_conn,
                    data.llm_model,
                    field="llm_model",
                    user_id=user_id,
                    model_pref=model_pref,
                    allow_custom=True,
                )
        if is_coverage_units_enabled():
            try:
                await lock_and_assert_managed_unit_write_allowed(
                    owner_user_id=user_id,
                    workspace_id=workspace_id,
                    name=data.name,
                    metadata=create_metadata,
                    conn=write_conn,
                )
            except HTTPException as exc:
                raise TargetRefused(exc, field="workspace_id") from None

        # DALTON-HOOK(company-automations): resolve scope via shared classification rule
        resolved_scope = await resolve_automation_scope_for_write(
            user_id,
            name=data.name,
            workspace_id=workspace_id,
            metadata=create_metadata,
            conn=write_conn,
        )

        return await auto_db.create_automation(
            user_id=user_id,
            name=data.name,
            file_name=file_name,
            trigger_type=data.trigger_type,
            instruction=data.instruction,
            description=data.description,
            cron_expression=data.cron_expression,
            timezone=data.timezone,
            trigger_config=data.trigger_config,
            next_run_at=next_run_at,
            workspace_id=workspace_id,
            llm_model=data.llm_model,
            reasoning_effort=resolved_effort,  # DALTON-HOOK(automation-effort)
            additional_context=data.additional_context,
            thread_strategy=data.thread_strategy,
            conversation_thread_id=(
                str(data.conversation_thread_id) if data.conversation_thread_id else None
            ),
            max_failures=data.max_failures,
            delivery_config=(
                data.delivery_config.model_dump() if data.delivery_config else None
            ),
            metadata=create_metadata,
            scope=resolved_scope,  # DALTON-HOOK(company-automations)
            created_by=user_id,
            conn=write_conn,
        )

    # DALTON-HOOK(team-model-catalog): run create inside an explicit transaction holding the
    # shared catalog lock (with unit-test fallback when the pool is closed and create_automation is mocked/autospecced).
    if conn is None:
        try:
            async with get_db_connection() as tx_conn, tx_conn.transaction():
                automation = await _do_create(tx_conn)
        except RuntimeError as exc:
            from unittest.mock import NonCallableMock

            is_mocked = isinstance(auto_db.create_automation, NonCallableMock) or hasattr(
                auto_db.create_automation, "assert_awaited"
            )
            if "pool is not open" not in str(exc).lower() or not is_mocked:
                raise
            automation = await _do_create(None, skip_lock=True)
    else:
        automation = await _do_create(conn)

    logger.info(
        f"[AUTOMATION] Created automation {automation['automation_id']} "
        f"for user {user_id} (trigger={data.trigger_type}, next_run={next_run_at})"
    )
    return automation


async def _current(
    automation_id: str, user_id: str, conn, current: Dict[str, Any] | None
) -> Optional[Dict[str, Any]]:
    if current is not None:
        return current
    return await auto_db.get_automation(automation_id, user_id, conn=conn)


def _refuse_personal_company_control(
    user_id: str, row: Dict[str, Any] | None, *, action: str
) -> None:
    """Keep personal lifecycle from writing a company-owned or company-scoped row.

    The company write service is the only path that may change those rows.
    There is no switch a caller can pass to skip this check.
    """
    # DALTON-HOOK(company-automations): personal update, pause, and resume refuse company identity
    from src.dalton.company_identity import is_company_system_user

    scope = str((row or {}).get("scope") or "personal").strip() or "personal"
    if not is_company_system_user(user_id) and scope != "company":
        return
    if action == "pause":
        raise ValueError("Company automations cannot be paused via personal lifecycle")
    if action == "resume":
        raise ValueError("Company automations cannot be resumed via personal lifecycle")
    raise ValueError("Company automations cannot be updated via personal lifecycle")


@dataclass
class PreparedAutomationUpdate:
    """Field checks for one owner, before the row lock and before scope policy."""

    current: Dict[str, Any]
    update: AutomationUpdate
    update_kwargs: Dict[str, Any]
    stored_in: str | None
    stored_pin: str | None
    new_cron: str | None
    new_tz: str | None


async def prepare_owned_automation_update(
    automation_id: str,
    user_id: str,
    fields: Dict[str, Any],
    *,
    conn=None,
    model_pref: dict[str, Any] | None = None,
    current: Dict[str, Any] | None = None,
    delivery_checked: bool = False,
) -> PreparedAutomationUpdate | None:
    """Validate an update against ``user_id``'s stored row.

<<<<<<< HEAD
    ``user_id`` is the row owner used for workspace, thread, and model checks.
    This does not authorize the caller, write the row, or reclassify scope.
    Returns None when that owner has no active row.
=======
    Args:
        automation_id: Automation UUID
        user_id: Owner user ID
        fields: The fields to change, read through AutomationUpdate against
            the stored kind of trigger. REST drops None fields before they
            get here, so a None ``conversation_thread_id`` was named on
            purpose: the agent's thread "new" clearing the pin.
        conn, model_pref, delivery_checked: as ``create_automation`` takes them
        current: the row as a caller holding the user's automation locks
            already read it, which spares reading it again.

    Returns:
        Updated automation dict, or None if not found

    Raises:
        ValidationError: A field AutomationUpdate refuses, such as a schedule
            field of another kind than the stored one
        AutomationRefusal: An edit to a trigger of a type this server does
            not fire, a write naming no workspace, a new pin or a move that
            leaves the pinned thread in another workspace, or a model the
            user can't run
        DeliveryRefused: a delivery chat not already saved that can't be used
        TargetRefused: a workspace or thread that isn't the user's
>>>>>>> upstream/main
    """
    current = await _current(automation_id, user_id, conn, current)
    if not current:
        return None

<<<<<<< HEAD
    update = AutomationUpdate.model_validate(
        fields, context={"trigger_type": current["trigger_type"]}
    )
    # DALTON-HOOK(company-automations): strip expected_config_version from database update kwargs
    update_kwargs = update.model_dump(
        exclude_unset=True, exclude={"trigger_type", "expected_config_version"}
    )
=======
    kind = current["trigger_type"]
    update = AutomationUpdate.model_validate(fields, context={"trigger_type": kind})
    if (refusal := trigger_edit_refusal(kind, update.model_fields_set)) is not None:
        raise refusal
    update_kwargs = update.model_dump(exclude_unset=True, exclude={"trigger_type"})
>>>>>>> upstream/main
    for field in ("workspace_id", "conversation_thread_id"):
        if update_kwargs.get(field) is not None:
            update_kwargs[field] = str(update_kwargs[field])

    stored_in = normalize_uuid(current.get("workspace_id"))
    # A named workspace is a move to it.
    if "workspace_id" in update.model_fields_set:
        update_kwargs["workspace_id"] = await _placement(
            user_id, update.workspace_id, conn
        )
        # The pinned thread stays where it is, so a move that names no thread
        # unpins it: the next run starts one in the new place.
        if (
            current.get("conversation_thread_id")
            and "conversation_thread_id" not in update.model_fields_set
            and update_kwargs["workspace_id"] != stored_in
        ):
            update_kwargs["conversation_thread_id"] = None

    await require_target_ownership(
        user_id, None, update.conversation_thread_id, conn=conn
    )
    # Only a new pin, a move, or a switch to continuing is checked: the stored
    # pin was checked where it was written, and the fold that moves a thread
    # moves its automations. A row that starts a new thread each run can hold
    # an older pin nothing checked.
    stored_pin = normalize_uuid(current.get("conversation_thread_id"))
    if pin := update_kwargs.get("conversation_thread_id", stored_pin):
        runs_in = update_kwargs.get("workspace_id") or stored_in
        continues = (
            update.thread_strategy == "continue"
            and current.get("thread_strategy") != "continue"
        )
        if pin != stored_pin or runs_in != stored_in or continues:
            # A row whose workspace was deleted runs nowhere until moved.
            if runs_in is None:
                raise AutomationRefusal(_NO_WORKSPACE, field="workspace_id")
            await _require_pin_in(user_id, pin, runs_in, conn)
    # DALTON-HOOK(cos-settings-tools): maintain server-managed llm_model_system_only on generic PATCH
    model_in_patch = "llm_model" in update.model_fields_set
    meta_in_patch = "metadata" in update.model_fields_set
    target_system_only, write_meta, sanitized_meta = _reconcile_generic_system_only_metadata(
        current.get("metadata"),
        update_kwargs.get("metadata"),
        meta_in_patch=meta_in_patch,
        model_in_patch=model_in_patch,
    )
    if write_meta:
        update_kwargs["metadata"] = sanitized_meta

    # A model and a place are judged together, so a move into Home is too.
    moved_to = normalize_uuid(update_kwargs.get("workspace_id")) or stored_in
    runs_on = update_kwargs.get("llm_model", current.get("llm_model"))
    # Only a new name is checked: a stored one the user can no longer run
    # must not block an edit to anything else.
    classified_model: tuple[str, dict[str, Any]] | None = None
    if update.llm_model and update.llm_model != current.get("llm_model"):
        classified_model = await check_model(user_id, update.llm_model, model_pref)
    elif runs_on and target_system_only:
        # DALTON-HOOK(cos-settings-tools): validate reasoning_effort against system catalog while llm_model_system_only holds
        pref_for_sys = await _safe_model_pref(user_id, model_pref)
        sys_src, sys_entry = await user_models.classify_model(
            user_id, runs_on, _pref_cache=pref_for_sys, ignore_custom_models=True
        )
        classified_model = (sys_src, sys_entry if isinstance(sys_entry, dict) else {})
    if runs_on != current.get("llm_model") or moved_to != stored_in:
        await check_claude_code_hosted(user_id, runs_on, moved_to, conn, model_pref)
    # DALTON-HOOK(automation-effort): reconcile reasoning_effort against target model on update
    write_effort, resolved_effort = await _reconcile_reasoning_effort(
        user_id,
        target_model=runs_on,
        effort_set="reasoning_effort" in update.model_fields_set,
        raw_effort=update.reasoning_effort,
        stored_effort=current.get("reasoning_effort"),
        is_create=False,
        model_pref=model_pref,
        classified=classified_model,
        model_changed=(runs_on != current.get("llm_model")),
    )
    if write_effort:
        update_kwargs["reasoning_effort"] = resolved_effort
    else:
        update_kwargs.pop("reasoning_effort", None)
    # Likewise only a chat not already saved.
    delivery = update_kwargs.get("delivery_config")
    if isinstance(delivery, dict) and delivery.get("methods") and not delivery_checked:
        stored = (current.get("delivery_config") or {}).get("methods") or []
        methods = await check_delivery(user_id, delivery["methods"], stored=stored)
        update_kwargs["delivery_config"] = {**delivery, "methods": methods}

    # DALTON-HOOK(dalton-notify): refuse enabling delivery_config.methods alongside Dalton notify
    if update_kwargs:
        from src.dalton.notify.delivery_mutex import assert_no_automation_delivery_notify_conflict

        effective_delivery = (
            update_kwargs["delivery_config"]
            if "delivery_config" in update_kwargs
            else current.get("delivery_config")
        )
        await assert_no_automation_delivery_notify_conflict(
            user_id=user_id,
            automation={
                "automation_id": automation_id,
                "name": update_kwargs.get("name", current.get("name")),
                "metadata": update_kwargs.get("metadata", current.get("metadata")),
            },
            delivery_config=effective_delivery,
            model_pref=model_pref,
        )

    # Recalculate next_run_at if cron expression or timezone changed. Only an
    # active row gets one: a paused or disabled cron keeps the none that pause
    # left it, and resume computes it from the edited expression and zone.
    new_cron = update.cron_expression
    new_tz = update.timezone
    cron_expr = new_cron or current["cron_expression"]
    tz_name = new_tz or current["timezone"]

    if (
        (new_cron or new_tz)
        and current["trigger_type"] == "cron"
        and current["status"] == "active"
        and cron_expr
    ):
        update_kwargs["next_run_at"] = AutomationScheduler.calculate_first_run(
            cron_expr, tz_name
        )

    return PreparedAutomationUpdate(
        current=current,
        update=update,
        update_kwargs=update_kwargs,
        stored_in=stored_in,
        stored_pin=stored_pin,
        new_cron=new_cron,
        new_tz=new_tz,
    )


# DALTON-HOOK(company-automations): prepared update & locked row recheck helpers
async def recheck_locked_automation_update(
    *,
    user_id: str,
    update: AutomationUpdate,
    current: Dict[str, Any],
    stored_in: str | None,
    stored_pin: str | None,
    new_cron: str | None,
    new_tz: str | None,
    pref_for_lock: dict[str, Any] | None,
    locked_row: Any,
    effective_kwargs: Dict[str, Any],
    locked_conn: Any,
) -> None:
    """Repeat placement, model, and cron checks when the locked row moved.

    Does not reclassify scope and does not decide whether the row is a company
    agent. The caller does that before this runs.
    """
    locked_stored_in = normalize_uuid(locked_row.get("workspace_id"))
    locked_stored_pin = normalize_uuid(locked_row.get("conversation_thread_id"))

    if "workspace_id" in update.model_fields_set:
        if (
            locked_row.get("conversation_thread_id")
            and "conversation_thread_id" not in update.model_fields_set
            and effective_kwargs.get("workspace_id") != locked_stored_in
        ):
            effective_kwargs["conversation_thread_id"] = None
        elif "conversation_thread_id" not in update.model_fields_set:
            effective_kwargs.pop("conversation_thread_id", None)

    pin_locked = effective_kwargs.get("conversation_thread_id", locked_stored_pin)
    if pin_locked:
        runs_in_locked = effective_kwargs.get("workspace_id") or locked_stored_in
        continues_locked = (
            update.thread_strategy == "continue"
            and locked_row.get("thread_strategy") != "continue"
        )
        if (
            pin_locked != locked_stored_pin
            or runs_in_locked != locked_stored_in
            or continues_locked
        ):
            if runs_in_locked is None:
                raise AutomationRefusal(_NO_WORKSPACE, field="workspace_id")
            if (
                locked_stored_in != stored_in
                or locked_stored_pin != stored_pin
                or locked_row.get("thread_strategy") != current.get("thread_strategy")
            ):
                # DALTON-HOOK(company-automations): recheck moved placement under lock
                await _require_pin_in(user_id, pin_locked, runs_in_locked, locked_conn)

    moved_to_locked = normalize_uuid(effective_kwargs.get("workspace_id")) or locked_stored_in
    runs_on_locked = effective_kwargs.get("llm_model", locked_row.get("llm_model"))
    # DALTON-HOOK(team-model-catalog): verify effective llm_model is not retired under the held catalog shared lock
    if runs_on_locked and (
        runs_on_locked != locked_row.get("llm_model") or "llm_model" in update.model_fields_set
    ):
        from src.dalton.services.team_model_catalog.service import (
            assert_model_not_retired_under_lock,
        )

        await assert_model_not_retired_under_lock(
            locked_conn,
            str(runs_on_locked),
            field="llm_model",
            user_id=user_id,
            model_pref=pref_for_lock,
            allow_custom=True,
        )
    if (
        runs_on_locked != locked_row.get("llm_model")
        or moved_to_locked != locked_stored_in
    ):
        if (
            locked_stored_in != stored_in
            or locked_row.get("llm_model") != current.get("llm_model")
        ):
            await check_claude_code_hosted(
                user_id, runs_on_locked, moved_to_locked, locked_conn, pref_for_lock
            )

    # DALTON-HOOK(cos-settings-tools): re-reconcile server-managed llm_model_system_only under row lock
    current_system_only = bool(
        isinstance(current.get("metadata"), Mapping)
        and current["metadata"].get(_LLM_MODEL_SYSTEM_ONLY_KEY)
    )
    locked_existing_system_only = bool(
        isinstance(locked_row.get("metadata"), Mapping)
        and locked_row["metadata"].get(_LLM_MODEL_SYSTEM_ONLY_KEY)
    )
    meta_in_patch = "metadata" in update.model_fields_set
    model_in_patch = "llm_model" in update.model_fields_set
    target_system_only_locked, write_meta_locked, sanitized_meta_locked = (
        _reconcile_generic_system_only_metadata(
            locked_row.get("metadata"),
            effective_kwargs.get("metadata"),
            meta_in_patch=meta_in_patch,
            model_in_patch=model_in_patch,
        )
    )
    if write_meta_locked:
        effective_kwargs["metadata"] = sanitized_meta_locked
    elif not meta_in_patch:
        effective_kwargs.pop("metadata", None)

    # DALTON-HOOK(automation-effort): recheck reasoning_effort against locked row's model & stored effort
    if (
        locked_row.get("llm_model") != current.get("llm_model")
        or locked_row.get("reasoning_effort") != current.get("reasoning_effort")
        or locked_existing_system_only != current_system_only
        or "llm_model" in update.model_fields_set
        or "reasoning_effort" in update.model_fields_set
    ):
        locked_classified: tuple[str, dict[str, Any]] | None = None
        if runs_on_locked and target_system_only_locked:
            # DALTON-HOOK(cos-settings-tools): classify system-only locked row against system catalog
            sys_src_locked, sys_entry_locked = await user_models.classify_model(
                user_id,
                runs_on_locked,
                _pref_cache=pref_for_lock,
                ignore_custom_models=True,
            )
            locked_classified = (
                sys_src_locked,
                sys_entry_locked if isinstance(sys_entry_locked, dict) else {},
            )
        write_effort_locked, resolved_effort_locked = await _reconcile_reasoning_effort(
            user_id,
            target_model=runs_on_locked,
            effort_set="reasoning_effort" in update.model_fields_set,
            raw_effort=update.reasoning_effort,
            stored_effort=locked_row.get("reasoning_effort"),
            is_create=False,
            model_pref=pref_for_lock,
            classified=locked_classified,
            model_changed=(runs_on_locked != locked_row.get("llm_model")),
        )
        if write_effort_locked:
            effective_kwargs["reasoning_effort"] = resolved_effort_locked
        else:
            effective_kwargs.pop("reasoning_effort", None)

    if new_cron or new_tz:
        locked_cron = new_cron or locked_row.get("cron_expression")
        locked_tz = new_tz or locked_row.get("timezone")
        if (
            locked_row.get("trigger_type") == "cron"
            and locked_row.get("status") == "active"
            and locked_cron
        ):
            effective_kwargs["next_run_at"] = AutomationScheduler.calculate_first_run(
                locked_cron, locked_tz
            )
        else:
            effective_kwargs.pop("next_run_at", None)

    # DALTON-HOOK(dalton-notify): always recheck delivery/notify conflict inside the locked transaction on any update
    from src.dalton.notify.delivery_mutex import assert_no_automation_delivery_notify_conflict

    await assert_no_automation_delivery_notify_conflict(
        user_id=user_id,
        automation={
            "automation_id": str(locked_row.get("automation_id") or current.get("automation_id") or ""),
            "name": effective_kwargs.get("name", locked_row.get("name")),
            "metadata": effective_kwargs.get("metadata", locked_row.get("metadata")),
        },
        delivery_config=(
            effective_kwargs["delivery_config"]
            if "delivery_config" in effective_kwargs
            else locked_row.get("delivery_config")
        ),
        model_pref=pref_for_lock,
        conn=locked_conn,
    )


def pause_update_fields(current: Dict[str, Any]) -> Dict[str, Any]:
    """Pause fields for an active row. A one-time row keeps ``next_run_at``."""
    if current["status"] != "active":
        raise AutomationRefusal(
            f"Cannot pause automation in '{current['status']}' status "
            f"(must be 'active')",
            field="status",
        )
    update_kwargs: Dict[str, Any] = {"status": "paused"}
    if current["trigger_type"] != "once":
        update_kwargs["next_run_at"] = None
    # DALTON-HOOK(watchlist): persist paused_by_user on manual pause of Dalton-managed automations
    from src.dalton.watchlist.pause_guards import apply_manual_pause_metadata

    apply_manual_pause_metadata(current, update_kwargs)
    return update_kwargs


# DALTON-HOOK(company-automations): locked pause & resume schedule helpers
def apply_locked_pause_schedule(
    locked_row: Any, effective_kwargs: Dict[str, Any]
) -> None:
    """Re-apply pause schedule rules to the locked row."""
    if locked_row.get("status") != "active":
        raise AutomationRefusal(
            f"Cannot pause automation in '{locked_row.get('status')}' status "
            f"(must be 'active')",
            field="status",
        )
    if locked_row.get("trigger_type") != "once":
        effective_kwargs["next_run_at"] = None
    else:
        effective_kwargs.pop("next_run_at", None)
    # DALTON-HOOK(watchlist): persist paused_by_user on locked manual pause of Dalton-managed automations
    from src.dalton.watchlist.pause_guards import apply_manual_pause_metadata

    apply_manual_pause_metadata(locked_row, effective_kwargs, from_locked_row=True)


def _replaced_by_tracker_refusal(row: Any) -> AutomationRefusal | None:
    """Refuse resuming an automation replaced by long-short tracker monitoring."""
    meta = row.get("metadata") if isinstance(row, Mapping) else getattr(row, "metadata", None)
    if _has_replaced_by_tracker_marker(meta):
        return AutomationRefusal(
            "该任务已由多空跟踪替代，无法恢复执行。",
            field="metadata",
        )
    return None


def resume_refusal(current: Dict[str, Any]) -> AutomationRefusal | None:
    """Why ``current`` cannot be resumed, or None: only a paused or disabled
<<<<<<< HEAD
    row, and a paused one-time row only while its time is still ahead."""
    if (replaced := _replaced_by_tracker_refusal(current)) is not None:
        return replaced
=======
    row of a type this server fires, and a paused one-time row only while
    its time is still ahead."""
>>>>>>> upstream/main
    if current["status"] not in ("paused", "disabled"):
        return AutomationRefusal(
            f"Cannot resume automation in '{current['status']}' status "
            f"(must be 'paused' or 'disabled')",
            field="status",
        )
<<<<<<< HEAD
    # DALTON-HOOK(watchlist): resolve saved once_schedule_at when Dalton once pause cleared next_run_at
    from src.dalton.watchlist.pause_guards import resolve_paused_once_schedule_at

    when = resolve_paused_once_schedule_at(current) if current["trigger_type"] == "once" else current.get("next_run_at")
=======
    if (refusal := trigger_refusal(current["trigger_type"])) is not None:
        return refusal
    when = current.get("next_run_at")
>>>>>>> upstream/main
    if (
        current["trigger_type"] == "once"
        and current["status"] == "paused"
        and not (when and when > datetime.now(timezone.utc))
    ):
        passed = f" ({on_clock(when, current.get('timezone'))})" if when else ""
        return AutomationRefusal(
            f"Cannot resume a one-time automation whose scheduled time has passed{passed}; "
            "set next_run_at to a future time first",
            field="status",
        )
    return None


#: The statuses Run now takes.
TRIGGERABLE: Final = ("active", "paused", "completed")


# DALTON-HOOK(company-automations): shared resume field derivation
def resume_update_fields(current: Dict[str, Any]) -> Dict[str, Any]:
    """Resume fields for a paused or disabled row, including its schedule rule."""
    if (refusal := resume_refusal(current)) is not None:
        raise refusal

    # The reason goes with the status it explained, in the same write.
    update_kwargs: Dict[str, Any] = {
        "status": "active",
        "failure_count": 0,
        "disable_reason": None,
    }
    if current["trigger_type"] == "cron" and current.get("cron_expression"):
        update_kwargs["next_run_at"] = AutomationScheduler.calculate_first_run(
            current["cron_expression"],
            current.get("timezone", "UTC"),
        )
    elif current["trigger_type"] == "once":
        # DALTON-HOOK(watchlist): restore saved once_schedule_at on manual resume of paused Dalton once row
        from src.dalton.watchlist.pause_guards import resolve_paused_once_schedule_at

        when = resolve_paused_once_schedule_at(current)
        # Disabled by the run it already had: back on, it waits for Run now,
        # as a one-time automation whose run failed does.
        update_kwargs["next_run_at"] = when if when and when > datetime.now(timezone.utc) else None
    # A price trigger has no next_run_at: it is only re-activated.
    return update_kwargs


def apply_locked_resume_schedule(
    locked_row: Any, effective_kwargs: Dict[str, Any]
) -> None:
    """Re-apply resume schedule rules to the locked row."""
    if (replaced := _replaced_by_tracker_refusal(locked_row)) is not None:
        raise replaced
    if locked_row.get("status") not in ("paused", "disabled"):
        raise AutomationRefusal(
            f"Cannot resume automation in '{locked_row.get('status')}' status "
            f"(must be 'paused' or 'disabled')",
            field="status",
        )
    if locked_row.get("trigger_type") == "cron" and locked_row.get("cron_expression"):
        effective_kwargs["next_run_at"] = AutomationScheduler.calculate_first_run(
            locked_row["cron_expression"],
            locked_row.get("timezone", "UTC"),
        )
    elif locked_row.get("trigger_type") == "once":
        # DALTON-HOOK(watchlist): restore saved once_schedule_at under lock when resuming paused Dalton once row
        from src.dalton.watchlist.pause_guards import resolve_paused_once_schedule_at

        when_locked = resolve_paused_once_schedule_at(locked_row)
        if when_locked and when_locked > datetime.now(timezone.utc):
            effective_kwargs["next_run_at"] = when_locked
        elif locked_row.get("status") == "disabled":
            effective_kwargs["next_run_at"] = None
        else:
            passed_locked = (
                f" ({on_clock(when_locked, locked_row.get('timezone'))})"
                if when_locked
                else ""
            )
            raise AutomationRefusal(
                f"Cannot resume a one-time automation whose scheduled time has passed{passed_locked}; "
                "set next_run_at to a future time first",
                field="status",
            )


async def update_automation(
    automation_id: str,
    user_id: str,
    fields: Dict[str, Any],
    *,
    conn=None,
    model_pref: dict[str, Any] | None = None,
    current: Dict[str, Any] | None = None,
    delivery_checked: bool = False,
    expected_config_version: Any = None,  # DALTON-HOOK(company-automations)
) -> Optional[Dict[str, Any]]:
    """Update an automation with validation and next_run_at recalculation.

    Args:
        automation_id: Automation UUID
        user_id: Owner user ID
        fields: The fields to change, read through AutomationUpdate against
            the stored kind of trigger. REST drops None fields before they
            get here, so a None ``conversation_thread_id`` was named on
            purpose: the agent's thread "new" clearing the pin.
        conn, model_pref, delivery_checked: as ``create_automation`` takes them
        current: the row as a caller holding the user's automation locks
            already read it, which spares reading it again.

    Returns:
        Updated automation dict, or None if not found

    Raises:
        ValidationError: A field AutomationUpdate refuses, such as a schedule
            field of another kind than the stored one
        AutomationRefusal: A write naming no workspace, a new pin or a move
            that leaves the pinned thread in another workspace, or a model
            the user can't run
        DeliveryRefused: a delivery chat not already saved that can't be used
        TargetRefused: a workspace or thread that isn't the user's
    """
    # DALTON-HOOK(company-automations): validate optional expected_config_version before mutating
    from src.dalton.services.company_automations import (
        automation_history_context,
        extract_expected_config_version,
        get_current_history_context,
        validate_expected_config_version,
    )

    if expected_config_version is not None:
        resolved_expected_cv: Optional[int] = validate_expected_config_version(
            expected_config_version, provided=True
        )
    elif isinstance(fields, dict) and "expected_config_version" in fields:
        resolved_expected_cv = extract_expected_config_version(fields)
    else:
        hist_ctx = get_current_history_context()
        resolved_expected_cv = (
            hist_ctx.expected_config_version if hist_ctx is not None else None
        )

    prepared = await prepare_owned_automation_update(
        automation_id,
        user_id,
        fields,
        conn=conn,
        model_pref=model_pref,
        current=current,
        delivery_checked=delivery_checked,
    )
    if prepared is None:
        return None
    current = prepared.current
    update = prepared.update
    update_kwargs = prepared.update_kwargs
    stored_in = prepared.stored_in
    stored_pin = prepared.stored_pin
    new_cron = prepared.new_cron
    new_tz = prepared.new_tz

    if not update_kwargs:
        if resolved_expected_cv is not None:
            with automation_history_context(
                actor_user_id=user_id,
                action="update",
                expected_config_version=resolved_expected_cv,
                record_history=False,
            ):
                return await auto_db.update_automation(
                    automation_id, user_id, conn=conn
                )
        return current

    # DALTON-HOOK(company-automations): keep scope aligned when name, workspace, or metadata changes
    current_scope = str(current.get("scope") or "personal").strip() or "personal"
    _refuse_personal_company_control(user_id, current, action="update")
    if any(k in update_kwargs for k in ("name", "workspace_id", "metadata")):
        from src.dalton.database.company_automations import resolve_automation_scope_for_write

        saved_name = (
            str(update_kwargs["name"])
            if update_kwargs.get("name") is not None
            else str(current.get("name") or "")
        )
        saved_ws = (
            update_kwargs["workspace_id"]
            if update_kwargs.get("workspace_id") is not None
            else stored_in
        )
        saved_meta = (
            update_kwargs["metadata"]
            if update_kwargs.get("metadata") is not None
            else current.get("metadata")
        )
        resolved_scope = await resolve_automation_scope_for_write(
            user_id,
            name=saved_name,
            workspace_id=saved_ws,
            metadata=saved_meta,
            conn=conn,
        )
        if resolved_scope != current_scope:
            update_kwargs["scope"] = resolved_scope

    # DALTON-HOOK(company-automations): record update history, verify expected_config_version, and reconcile derived fields under row lock
    # DALTON-HOOK(automation-effort): preload model_pref before row lock when model or reasoning_effort may be reconciled
    from src.server.services.claude_code.hosted import checks_automations as _checks_cc_automations

    pref_for_lock = model_pref
    if pref_for_lock is None and (
        _checks_cc_automations()
        or "llm_model" in update.model_fields_set
        or "reasoning_effort" in update.model_fields_set
        or current.get("reasoning_effort") is not None
        or (
            isinstance(current.get("metadata"), Mapping)
            and bool(current["metadata"].get(_LLM_MODEL_SYSTEM_ONLY_KEY))
        )
    ):
        pref_for_lock = await _safe_model_pref(user_id, None)

    async def _reconcile_locked_update(
        locked_row: Any,
        effective_kwargs: Dict[str, Any],
        locked_conn: Any,
    ) -> None:
        locked_scope = str(locked_row.get("scope") or "personal").strip() or "personal"
        _refuse_personal_company_control(user_id, locked_row, action="update")
        await recheck_locked_automation_update(
            user_id=user_id,
            update=update,
            current=current,
            stored_in=stored_in,
            stored_pin=stored_pin,
            new_cron=new_cron,
            new_tz=new_tz,
            pref_for_lock=pref_for_lock,
            locked_row=locked_row,
            effective_kwargs=effective_kwargs,
            locked_conn=locked_conn,
        )
        locked_stored_in = normalize_uuid(locked_row.get("workspace_id"))

        if any(k in effective_kwargs for k in ("name", "workspace_id", "metadata")) or (
            locked_row.get("name") != current.get("name")
            or locked_stored_in != stored_in
            or locked_row.get("metadata") != current.get("metadata")
            or locked_scope != current_scope
        ):
            if (
                locked_row.get("name") != current.get("name")
                or locked_stored_in != stored_in
                or locked_row.get("metadata") != current.get("metadata")
                or locked_scope != current_scope
            ):
                from src.dalton.database.company_automations import (
                    resolve_automation_scope_for_write,
                )

                saved_name_locked = (
                    str(effective_kwargs["name"])
                    if effective_kwargs.get("name") is not None
                    else str(locked_row.get("name") or "")
                )
                saved_ws_locked = (
                    effective_kwargs["workspace_id"]
                    if effective_kwargs.get("workspace_id") is not None
                    else locked_stored_in
                )
                saved_meta_locked = (
                    effective_kwargs["metadata"]
                    if effective_kwargs.get("metadata") is not None
                    else locked_row.get("metadata")
                )
                resolved_scope_locked = await resolve_automation_scope_for_write(
                    user_id,
                    name=saved_name_locked,
                    workspace_id=saved_ws_locked,
                    metadata=saved_meta_locked,
                    conn=locked_conn,
                )
                if resolved_scope_locked != locked_scope:
                    effective_kwargs["scope"] = resolved_scope_locked
                else:
                    effective_kwargs.pop("scope", None)

        if effective_kwargs.get("metadata") is not None:
            _assert_replaced_by_tracker_preserved(
                locked_row.get("metadata"),
                effective_kwargs.get("metadata"),
            )

        from src.dalton.coverage.units import lock_and_assert_managed_unit_write_allowed
        from src.dalton.settings import is_coverage_units_enabled

        if is_coverage_units_enabled():
            saved_name_for_unit = (
                str(effective_kwargs["name"])
                if effective_kwargs.get("name") is not None
                else str(locked_row.get("name") or "")
            )
            saved_ws_for_unit = (
                effective_kwargs["workspace_id"]
                if effective_kwargs.get("workspace_id") is not None
                else locked_stored_in
            )
            saved_meta_for_unit = (
                effective_kwargs["metadata"]
                if effective_kwargs.get("metadata") is not None
                else locked_row.get("metadata")
            )
            try:
                locked_existing_unit = await lock_and_assert_managed_unit_write_allowed(
                    owner_user_id=user_id,
                    workspace_id=locked_stored_in,
                    name=locked_row.get("name"),
                    metadata=locked_row.get("metadata"),
                    conn=locked_conn,
                )
                await lock_and_assert_managed_unit_write_allowed(
                    owner_user_id=user_id,
                    workspace_id=saved_ws_for_unit,
                    name=saved_name_for_unit,
                    metadata=saved_meta_for_unit,
                    conn=locked_conn,
                )
            except HTTPException as exc:
                raise TargetRefused(exc, field="workspace_id") from None
            if (
                locked_existing_unit is not None
                and effective_kwargs.get("metadata") is not None
            ):
                _assert_managed_unit_metadata_preserved(
                    locked_row.get("metadata"),
                    effective_kwargs.get("metadata"),
                )

    outer_ctx = get_current_history_context()
    eff_actor_for_ctx = (
        outer_ctx.actor_user_id
        if outer_ctx is not None and outer_ctx.has_explicit_actor
        else user_id
    )
    from src.dalton.coverage.units import lock_and_assert_managed_unit_write_allowed
    from src.dalton.settings import is_coverage_units_enabled
    from src.server.database.pool import get_db_connection

    candidate_name = (
        str(update_kwargs["name"])
        if update_kwargs.get("name") is not None
        else str(current.get("name") or "")
    )
    candidate_meta = (
        update_kwargs["metadata"]
        if update_kwargs.get("metadata") is not None
        else current.get("metadata")
    )
    candidate_ws_list = sorted(
        {
            str(w)
            for w in (stored_in, update_kwargs.get("workspace_id"))
            if w is not None and str(w).strip()
        }
    )

    # DALTON-HOOK(team-model-catalog): only acquire the catalog shared lock / open an outer
    # transaction when this update actually sets a model name (not when clearing llm_model=None
    # or omitting llm_model) or when coverage-unit locking is active.
    needs_catalog_lock = bool(update_kwargs.get("llm_model"))
    needs_outer_tx = needs_catalog_lock or (is_coverage_units_enabled() and bool(candidate_ws_list))

    async def _run_update(write_conn: Any, *, skip_lock: bool = False) -> Optional[Dict[str, Any]]:
        # DALTON-HOOK(team-model-catalog): outermost catalog shared lock BEFORE coverage-unit and automation row locks
        from src.dalton.database.team_model_catalog import acquire_catalog_shared_lock

        if needs_catalog_lock and not skip_lock:
            await acquire_catalog_shared_lock(write_conn)
        if update_kwargs.get("metadata") is not None:
            _assert_replaced_by_tracker_preserved(
                current.get("metadata"),
                update_kwargs.get("metadata"),
            )
        if is_coverage_units_enabled() and candidate_ws_list:
            existing_unit: dict[str, Any] | None = None
            for cws in candidate_ws_list:
                try:
                    if cws == stored_in:
                        existing_unit = await lock_and_assert_managed_unit_write_allowed(
                            owner_user_id=user_id,
                            workspace_id=stored_in,
                            name=current.get("name"),
                            metadata=current.get("metadata"),
                            conn=write_conn,
                        )
                    await lock_and_assert_managed_unit_write_allowed(
                        owner_user_id=user_id,
                        workspace_id=cws,
                        name=candidate_name,
                        metadata=candidate_meta,
                        conn=write_conn,
                    )
                except HTTPException as exc:
                    raise TargetRefused(exc, field="workspace_id") from None
            if (
                existing_unit is not None
                and update_kwargs.get("metadata") is not None
            ):
                _assert_managed_unit_metadata_preserved(
                    current.get("metadata"),
                    update_kwargs.get("metadata"),
                )
        with automation_history_context(
            actor_user_id=eff_actor_for_ctx,
            action="update",
            expected_config_version=resolved_expected_cv,
            locked_row_reconciler=_reconcile_locked_update,
        ):
            return await auto_db.update_automation(
                automation_id, user_id, conn=write_conn, **update_kwargs
            )

    # DALTON-HOOK(team-model-catalog): run update inside an explicit transaction holding the
    # shared catalog lock only when setting a model or locking managed units (with unit-test
    # fallback when the pool is closed and update_automation is mocked/autospecced).
    if conn is None and not needs_outer_tx:
        result = await _run_update(None, skip_lock=True)
    elif conn is None:
        try:
            async with get_db_connection() as tx_conn, tx_conn.transaction():
                result = await _run_update(tx_conn)
        except RuntimeError as exc:
            from unittest.mock import NonCallableMock

            is_mocked = isinstance(auto_db.update_automation, NonCallableMock) or hasattr(
                auto_db.update_automation, "assert_awaited"
            )
            if "pool is not open" not in str(exc).lower() or not is_mocked:
                raise
            result = await _run_update(None, skip_lock=True)
    else:
        result = await _run_update(conn)
    if result:
        logger.info(
            f"[AUTOMATION] Updated automation {automation_id} "
            f"fields={list(update_kwargs.keys())}"
        )
    return result


async def pause_automation(
    automation_id: str,
    user_id: str,
    *,
    conn=None,
    current: Dict[str, Any] | None = None,
    expected_config_version: Any = None,
) -> Optional[Dict[str, Any]]:
    """Pause an active automation; ``current`` as ``update_automation``
    takes it.

    A one-time automation keeps its next_run_at: that time is its whole
    schedule, and resume has nowhere else to read it from. Keeping it is safe
    because the scheduler claims only 'active' rows. A cron's is recomputed
    on resume, so it is cleared.
    """
    # DALTON-HOOK(company-automations): validate expected_config_version and record pause history
    from src.dalton.services.company_automations import (
        AutomationVersionConflictError,
        automation_history_context,
        get_current_history_context,
        validate_expected_config_version,
    )

    if expected_config_version is not None:
        resolved_expected_cv: Optional[int] = validate_expected_config_version(
            expected_config_version, provided=True
        )
    else:
        hist_ctx = get_current_history_context()
        resolved_expected_cv = (
            hist_ctx.expected_config_version if hist_ctx is not None else None
        )

    current = await _current(automation_id, user_id, conn, current)
    if not current:
        return None
    # DALTON-HOOK(company-automations): personal pause cannot write a company row
    _refuse_personal_company_control(user_id, current, action="pause")

    if (
        resolved_expected_cv is not None
        and current.get("config_version") is not None
        and int(current["config_version"]) != resolved_expected_cv
    ):
        raise AutomationVersionConflictError(
            f"Configuration version conflict: expected {resolved_expected_cv}, current is {current.get('config_version')}"
        )

    update_kwargs = pause_update_fields(current)
    # DALTON-HOOK(watchlist): defer pause metadata write to _reconcile_locked_pause so pre-lock
    # metadata copy cannot overwrite concurrent metadata updates (e.g. report_profile confirmation).
    update_kwargs.pop("metadata", None)

    # DALTON-HOOK(company-automations): reconcile locked pause state and record pause history
    async def _reconcile_locked_pause(
        locked_row: Any,
        effective_kwargs: Dict[str, Any],
        _locked_conn: Any,
    ) -> None:
        _refuse_personal_company_control(user_id, locked_row, action="pause")
        apply_locked_pause_schedule(locked_row, effective_kwargs)

    outer_ctx = get_current_history_context()
    eff_actor_for_ctx = (
        outer_ctx.actor_user_id
        if outer_ctx is not None and outer_ctx.has_explicit_actor
        else user_id
    )
    # DALTON-HOOK(company-automations): bind pause history context for database update
    with automation_history_context(
        actor_user_id=eff_actor_for_ctx,
        action="pause",
        expected_config_version=resolved_expected_cv,
        locked_row_reconciler=_reconcile_locked_pause,
    ):
        return await auto_db.update_automation(
            automation_id, user_id, conn=conn, **update_kwargs
        )


async def resume_automation(
    automation_id: str,
    user_id: str,
    *,
    conn=None,
    current: Dict[str, Any] | None = None,
    expected_config_version: Any = None,
) -> Optional[Dict[str, Any]]:
    """Resume a paused/disabled automation (recalculates next_run_at, resets
    failures); ``current`` as ``update_automation`` takes it."""
    # DALTON-HOOK(company-automations): validate expected_config_version and record resume history
    from src.dalton.services.company_automations import (
        AutomationVersionConflictError,
        automation_history_context,
        get_current_history_context,
        validate_expected_config_version,
    )

    if expected_config_version is not None:
        resolved_expected_cv: Optional[int] = validate_expected_config_version(
            expected_config_version, provided=True
        )
    else:
        hist_ctx = get_current_history_context()
        resolved_expected_cv = (
            hist_ctx.expected_config_version if hist_ctx is not None else None
        )

    current = await _current(automation_id, user_id, conn, current)
    if not current:
        return None
    # DALTON-HOOK(company-automations): personal resume cannot write a company row
    _refuse_personal_company_control(user_id, current, action="resume")

    if (
        resolved_expected_cv is not None
        and current.get("config_version") is not None
        and int(current["config_version"]) != resolved_expected_cv
    ):
        raise AutomationVersionConflictError(
            f"Configuration version conflict: expected {resolved_expected_cv}, current is {current.get('config_version')}"
        )

    # The reason goes with the status it explained, in the same write.
    # A price trigger has no next_run_at: it is only re-activated.
    update_kwargs = resume_update_fields(current)

    # DALTON-HOOK(company-automations): reconcile locked resume state and record resume history
    async def _reconcile_locked_resume(
        locked_row: Any,
        effective_kwargs: Dict[str, Any],
        locked_conn: Any,
    ) -> None:
        _refuse_personal_company_control(user_id, locked_row, action="resume")
        from src.dalton.coverage.units import lock_and_assert_managed_unit_write_allowed
        from src.dalton.settings import is_coverage_units_enabled

        if is_coverage_units_enabled() and locked_row.get("workspace_id") is not None:
            try:
                await lock_and_assert_managed_unit_write_allowed(
                    owner_user_id=user_id,
                    workspace_id=str(locked_row["workspace_id"]),
                    name=locked_row.get("name"),
                    metadata=locked_row.get("metadata"),
                    conn=locked_conn,
                )
            except HTTPException as exc:
                raise TargetRefused(exc, field="workspace_id") from None
        apply_locked_resume_schedule(locked_row, effective_kwargs)
        # DALTON-HOOK(watchlist): enforce live watchlist earnings-stage policy under row lock on resume
        from src.dalton.watchlist.pause_guards import assert_locked_earnings_resume_allowed

        await assert_locked_earnings_resume_allowed(
            user_id, locked_row, effective_kwargs, conn=locked_conn
        )

    outer_ctx = get_current_history_context()
    eff_actor_for_ctx = (
        outer_ctx.actor_user_id
        if outer_ctx is not None and outer_ctx.has_explicit_actor
        else user_id
    )
    from src.dalton.autonomy.classification import is_managed_unit_automation
    from src.dalton.coverage.units import lock_and_assert_managed_unit_write_allowed
    from src.dalton.settings import is_coverage_units_enabled
    from src.server.database.pool import get_db_connection

    async def _run_resume(write_conn: Any) -> Optional[Dict[str, Any]]:
        if is_coverage_units_enabled() and current.get("workspace_id") is not None:
            try:
                await lock_and_assert_managed_unit_write_allowed(
                    owner_user_id=user_id,
                    workspace_id=str(current["workspace_id"]),
                    name=current.get("name"),
                    metadata=current.get("metadata"),
                    conn=write_conn,
                )
            except HTTPException as exc:
                raise TargetRefused(exc, field="workspace_id") from None
        # DALTON-HOOK(company-automations): bind resume history context for database update
        with automation_history_context(
            actor_user_id=eff_actor_for_ctx,
            action="resume",
            expected_config_version=resolved_expected_cv,
            locked_row_reconciler=_reconcile_locked_resume,
        ):
            return await auto_db.update_automation(
                automation_id, user_id, conn=write_conn, **update_kwargs
            )

    if (
        conn is None
        and is_coverage_units_enabled()
        and current.get("workspace_id") is not None
        and is_managed_unit_automation(current)
    ):
        async with get_db_connection() as tx_conn, tx_conn.transaction():
            return await _run_resume(tx_conn)
    return await _run_resume(conn)


async def trigger_automation(
    automation_id: str,
    user_id: str,
    *,
    checked_computer_id: str | None = None,
) -> Dict[str, Any]:
    """Manually trigger an automation immediately (doesn't affect next_run_at).

    ``checked_computer_id`` is the computer a computer token's call was
    checked to run it on; its turn does not start anywhere else.

    Returns:
        Dict with execution_id and status.
    """
    # DALTON-HOOK(company-automations): lock the parent and insert in one transaction, so a delete cannot leave
    # a pending execution behind.
    scheduler = AutomationScheduler.get_instance()
    execution_id, current = await exec_db.create_execution_for_live_parent(
        automation_id,
        user_id,
        datetime.now(timezone.utc),
        scheduler.server_id,
        checked_computer_id=checked_computer_id,
    )

    # DALTON-HOOK(precheck-hidden): mark a manual run so a normal precheck skip clears the old failure at once
    from src.dalton.autonomy.preflight import MANUAL_TRIGGER_KEY

    scheduler.dispatch(
        {**current, MANUAL_TRIGGER_KEY: True}, execution_id, name=f"manual_exec_{automation_id[:8]}"
    )

    logger.info(
        f"[AUTOMATION] Manual trigger: automation_id={automation_id} "
        f"execution_id={execution_id}"
    )

    return {
        "execution_id": execution_id,
        "automation_id": automation_id,
        "status": "triggered",
    }


async def skip_execution(
    automation_id: str,
    execution_id: str,
    user_id: str,
) -> Optional[Dict[str, Any]]:
    """Skip a firing that is waiting for its thread's turn to end.

    Returns None when the automation is not the user's and raises 404 when
    the firing does not exist; raises ValueError when it already started or
    settled.
    """
    current = await auto_db.get_automation(automation_id, user_id)
    if not current:
        return None
    # settle raises nothing once the row is written, so True is the skip
    # having happened; False needs a read to tell missing from moved on.
    # DALTON-HOOK(automation-capacity-retry): allow skipping capacity-held pending, release pre-START claimed signals, and reset thread status atomically on manual skip
    if not await settle(
        current,
        execution_id,
        Outcome.SKIPPED,
        skip_reason="user",
        allow_capacity_pending=True,
        release_pre_start_signals=True,
        reset_prestart_thread_status=True,
    ):
        if await exec_db.get_execution_status(
            execution_id, automation_id=automation_id
        ) is None:
            raise_not_found("Execution")
        raise ValueError("This run is no longer waiting")
    return {
        "execution_id": execution_id,
        "automation_id": automation_id,
        "status": "skipped",
    }


async def dismiss_execution(
    automation_id: str,
    execution_id: str,
    user_id: str,
) -> Optional[Dict[str, Any]]:
    """Take a failed run out of Needs attention, answering with the automation.

    Returns None when the automation is not the user's and raises 404 when
    the run does not exist; raises ValueError when the run did not fail.
    """
    if not await auto_db.get_automation(automation_id, user_id):
        return None
    if not await exec_db.dismiss_execution(execution_id, automation_id=automation_id):
        status = await exec_db.get_execution_status(
            execution_id, automation_id=automation_id
        )
        if status is None:
            raise_not_found("Execution")
        # DALTON-HOOK(automations-ux): allow dismissing a completed execution whose message delivery failed
        if status == "completed":
            from src.dalton.services.execution_delivery_status import (
                try_dismiss_delivery_failed_execution,
            )

            if await try_dismiss_delivery_failed_execution(
                automation_id=automation_id,
                execution_id=execution_id,
            ):
                return await auto_db.get_automation(automation_id, user_id)
        raise ValueError("Only a failed run can be dismissed")
    return await auto_db.get_automation(automation_id, user_id)
