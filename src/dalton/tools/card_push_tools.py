"""``dalton_card_push``: push cards from a chat to a group or the caller's own DM.

Every push pauses on a ``hitl_confirm`` card (sender, targets, a plain-text
preview of each card) answered only in a web session. The card's token binds
the push id, sender, targets and content hash; the answer is checked against
the token computed again on resume, so a change in between ends as
``scope_changed`` with nothing saved. Saving re-runs every check (member tier
included) before writing. Channel details come from the channel's card sender.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import uuid
from typing import Annotated, Any, Literal

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, tool

from src.dalton.channel_targets import parse_channel_target
from src.dalton.channels.card_sender import card_sender_for, card_senders
from src.dalton.channels.outbound_gate import outbound_refusal
from src.dalton.confirm_tokens import extract_decision_confirm_token
from src.dalton.services import report_delivery
from src.dalton.services.card_push import (
    CheckedCardPush,
    card_push_id,
    check_card_push,
    dispatch_card_push,
    load_card_push_rows,
    save_card_push,
)
from src.dalton.turn_origin import is_unattended_automation_turn
from src.server.database.user import get_user
from src.tools.secretary._commands import InjectedToolCallId, hitl_confirm

logger = logging.getLogger(__name__)

CARD_PUSH_TOOL_NAME = "dalton_card_push"
CARD_PUSH_ACTION_TYPE = "dalton_card_push"
PREVIEW_MAX_LINES = 8
PREVIEW_MAX_CHARS = 300

_UNCONFIRMED_HINT = (
    "Delivery is not confirmed. Ask the user to check the targets; to resend, call action=\"push\" "
    "with this push_id and the same targets and cards (already-delivered items are skipped)."
)


def _reply(payload: dict[str, Any]) -> str:
    """JSON for the model; a saved batch's ``payload`` (the cards again) is left out."""
    shown = {key: value for key, value in payload.items() if key != "payload"}
    return json.dumps(shown, ensure_ascii=False, default=str)


def _refuse(code: str, error: str, **extra: Any) -> str:
    return _reply({"ok": False, "code": code, "error": error, "delivery_confirmed": False, **extra})


def _confirm_token(push_id: str, sender_user_id: str, targets: list[str], content_sha256: str) -> str:
    encoded = json.dumps(
        {
            "push_id": push_id,
            "sender": sender_user_id,
            "targets": sorted(targets),
            "content_sha256": content_sha256,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _preview(checked: CheckedCardPush, card: dict[str, Any]) -> str:
    lines: list[str] = []
    room = PREVIEW_MAX_CHARS
    for line in checked.sender.preview_lines(card)[:PREVIEW_MAX_LINES]:
        if room <= 0:
            break
        lines.append(line[:room])
        room -= len(lines[-1])
    return " / ".join(lines) or "（无文字）"


async def _card_args(
    checked: CheckedCardPush, user_id: str, report_run_id: str | None
) -> dict[str, Any]:
    user = await get_user(user_id) or {}
    args: dict[str, Any] = {
        "发送方": str(user.get("name") or user.get("email") or user_id),
        "目标": ["本人私信" if t.kind == "dm" else t.label for t in checked.targets],
        "卡片张数": len(checked.cards),
    }
    for index, card in enumerate(checked.cards, start=1):
        args[f"卡片 {index} 预览"] = _preview(checked, card)
    if checked.origin_automation is not None:
        name = str(checked.origin_automation.get("name") or checked.origin_automation.get("automation_id"))
        args["补发任务"] = f"{name} / {report_run_id}"
    return args


async def _list_targets(user_id: str) -> list[dict[str, str]]:
    options = [
        {"target": item["target"], "label": "本人私信", "kind": "dm"}
        for item in await report_delivery.list_caller_dm_identities(user_id)
        if card_sender_for(item["target"]) is not None
    ]
    for sender in card_senders():
        groups = await sender.list_group_targets()
        identity = await sender.member_identity(user_id) if groups else ""
        if not identity:
            continue
        parsed = {o.target: parse_channel_target(o.target) for o in groups}
        statuses = await sender.group_membership_statuses(
            identity,
            [t for t in parsed.values() if t is not None],
            concurrency=report_delivery._GROUP_CHECK_CONCURRENCY,
            total_timeout_s=report_delivery._GROUP_CHECK_TOTAL_TIMEOUT_S,
        )
        options.extend(
            {"target": o.target, "label": o.label, "kind": o.kind}
            for o in groups
            if parsed[o.target] is not None
            and statuses.get(parsed[o.target].canonical, (False,))[0]
        )
    return options


def create_card_push_tools() -> list[BaseTool]:
    """Build ``[dalton_card_push]``, or nothing when no channel sender is on."""
    if not card_senders():
        return []

    @tool(CARD_PUSH_TOOL_NAME)
    async def dalton_card_push(
        action: Literal["targets", "push"],
        targets: list[str] | None = None,
        cards: list[dict[str, Any]] | None = None,
        resume_automation_id: str | None = None,
        report_run_id: str | None = None,
        push_id: str | None = None,
        *,
        config: RunnableConfig = None,  # type: ignore[assignment]
        tool_call_id: Annotated[str, InjectedToolCallId] = "",
    ) -> str:
        """Push cards from this chat to a group open for reports or the user's own DM; every push first asks the user to confirm on a web card.
        Server-started automation runs use `automation_report` instead.

        Args:
            action: "targets" lists available targets for this user; "push" pushes cards.
            targets: Target values returned by action="targets". When resuming an interrupted automation run, omit to use that automation's report targets.
            cards: Channel-native cards (the same format `automation_report` takes).
            resume_automation_id: To resume an interrupted automation run: pass its automation id together with report_run_id.
            report_run_id: The interrupted run's report_run_id.
            push_id: To resend an unconfirmed push: pass the push_id returned earlier, with the same targets and cards.

        Returns:
            JSON. "push" returns push_id, per-target results, and `delivery_confirmed`; when "status" is "unknown", ask the user to check the targets before resending with the same push_id.
        """
        cfg = (config or {}).get("configurable") or {}
        user_id = str(cfg.get("user_id") or "").strip()
        thread_id = str(cfg.get("thread_id") or "").strip()
        workspace_id = str(cfg.get("workspace_id") or "").strip() or None
        if is_unattended_automation_turn(config):
            return _refuse(
                "use_automation_report",
                "This is an automation run; submit cards with automation_report.",
            )
        if not user_id or not thread_id:
            return _refuse("missing_identity", "The caller could not be identified.")
        try:
            await report_delivery._require_internal_or_admin(user_id)
        except report_delivery.ReportDeliveryError as exc:
            return _refuse(exc.code, exc.message)

        if action == "targets":
            return _reply({"ok": True, "targets": await _list_targets(user_id)})
        if action != "push":
            return _refuse("invalid_action", "action must be targets or push.")

        refusal = await outbound_refusal(config, thread_id)
        if refusal is not None:
            return _refuse(*refusal)

        resume_aid = str(resume_automation_id or "").strip() or None
        rrid = str(report_run_id or "").strip() or None
        if bool(resume_aid) != bool(rrid):
            return _refuse(
                "invalid_request", "Provide resume_automation_id and report_run_id together."
            )
        if push_id:
            try:
                pid = str(uuid.UUID(str(push_id).strip()))
            except ValueError:
                return _refuse("invalid_push_id", "push_id must be one this tool returned.")
            rows = await load_card_push_rows(pid)
            if not rows or any(str(r.get("user_id") or "") != user_id for r in rows):
                return _refuse("push_not_found", "No push of yours has this push_id.")
        elif resume_aid:
            pid = card_push_id(automation_id=resume_aid, report_run_id=rrid)
        else:
            pid = card_push_id(thread_id=thread_id, tool_call_id=tool_call_id)

        checked = await check_card_push(
            sender_user_id=user_id,
            thread_id=thread_id,
            targets=targets or [],
            cards=cards,
            workspace_id=workspace_id,
            origin_automation_id=resume_aid,
        )
        if isinstance(checked, dict):
            return _reply(checked)
        canonical = [t.canonical for t in checked.targets]
        token = _confirm_token(pid, user_id, canonical, checked.content_sha256)
        approved, response = hitl_confirm(
            CARD_PUSH_ACTION_TYPE,
            {
                "name": "推送卡片",
                "args": await _card_args(checked, user_id, rrid),
                "description": f"确认把 {len(checked.cards)} 张卡片推送到 {len(canonical)} 个目标",
                "tool_call_id": tool_call_id,
                "confirm_token": token,
            },
        )
        if not approved and not response.get("scope_changed"):
            return _refuse("cancelled", "The user cancelled; nothing was saved or sent.")
        returned = extract_decision_confirm_token(response)
        if (
            response.get("scope_changed")
            or returned is None
            or not hmac.compare_digest(returned.encode("utf-8"), token.encode("utf-8"))
        ):
            return _refuse(
                "scope_changed",
                "Targets or cards changed before confirmation; nothing was sent. "
                "Call push again to request a new confirmation.",
            )

        saved = await save_card_push(
            push_id=pid,
            sender_user_id=user_id,
            thread_id=thread_id,
            targets=canonical,
            cards=cards,
            workspace_id=workspace_id,
            origin_automation_id=resume_aid,
            origin_report_run_id=rrid,
        )
        if saved.get("ok") is not True or saved.get("code") == "report_already_saved":
            return _reply(saved)
        try:
            result = await dispatch_card_push(pid)
        except Exception as exc:  # noqa: BLE001 - the push is saved; its outcome is unknown
            logger.warning("dalton_card_push dispatch failed push_id=%s: %s", pid, type(exc).__name__)
            result = {**saved, "status": "unknown", "delivery_confirmed": False}
        if result.get("delivery_confirmed") is not True:
            result["hint"] = _UNCONFIRMED_HINT
        return _reply(result)

    return [dalton_card_push]


__all__ = ["CARD_PUSH_ACTION_TYPE", "CARD_PUSH_TOOL_NAME", "create_card_push_tools"]
