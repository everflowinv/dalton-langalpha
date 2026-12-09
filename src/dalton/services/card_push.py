"""Card push from a chat: save one confirmed card batch, send it, and re-check it at send time.

A push is saved in ``dalton_notify_deliveries`` like a saved report (one row
per target, ``execution_id`` = the push id) with ``payload_json.source =
"card_push"``, and is sent through the same saved-batch dispatch. Channel
details (card format, item kind, group membership) come from the channel's
card sender; this module never names a channel.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from psycopg.rows import dict_row

from src.dalton.channels.card_sender import ChannelCardSender, card_sender_for
from src.server.database.pool import get_db_connection

if TYPE_CHECKING:
    from src.dalton.services.report_delivery import CheckedTarget

logger = logging.getLogger(__name__)

CARD_PUSH_SOURCE = "card_push"
PAYLOAD_VERSION = 1
# Fixed namespace: the same tool call, or the same interrupted report run,
# always maps to the same push id.
CARD_PUSH_NAMESPACE = uuid.UUID("5d8f3c52-6a0e-4c1b-9f4e-2b7d1a9c3e61")

_PUSH_ROWS_SQL = """
SELECT delivery_id::text AS delivery_id,
       execution_id,
       automation_id,
       user_id,
       channel,
       target,
       status,
       error_code,
       attempt_count,
       payload_json
FROM dalton_notify_deliveries
WHERE lower(execution_id) = lower(%s)
  AND COALESCE(payload_json->>'source', '') = 'card_push'
ORDER BY target ASC, delivery_id ASC
"""


def card_push_id(
    *,
    thread_id: str | None = None,
    tool_call_id: str | None = None,
    automation_id: str | None = None,
    report_run_id: str | None = None,
) -> str:
    """Deterministic push id.

    A push from a chat uses ``thread_id + tool_call_id`` (a re-run after the
    confirmation gets the same id). Resuming an interrupted report run uses
    ``automation_id + report_run_id`` (every resend of that report gets the
    same id).
    """
    if automation_id or report_run_id:
        aid = str(automation_id or "").strip()
        rrid = str(report_run_id or "").strip()
        if not (aid and rrid):
            raise ValueError("automation_id and report_run_id are both required")
        name = f"resume:{aid.lower()}:{rrid}"
    else:
        tid = str(thread_id or "").strip()
        call_id = str(tool_call_id or "").strip()
        if not (tid and call_id):
            raise ValueError("thread_id and tool_call_id are both required")
        name = f"chat:{tid.lower()}:{call_id}"
    return str(uuid.uuid5(CARD_PUSH_NAMESPACE, name))


def is_card_push_payload(payload: Any) -> bool:
    return isinstance(payload, Mapping) and payload.get("source") == CARD_PUSH_SOURCE


def _error(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {
        "ok": False,
        "code": code,
        "error": message,
        "delivery_confirmed": False,
        **extra,
    }


def _push_view(
    rows: Sequence[Mapping[str, Any]], *, push_id: str, created: bool
) -> dict[str, Any]:
    from src.dalton.database.automation_reports import report_status_view

    view = report_status_view(rows)
    view["push_id"] = push_id
    view["created"] = created
    return view


async def load_card_push_rows(push_id: str, *, conn: Any = None) -> list[dict[str, Any]]:
    """Saved rows of one push, or an empty list."""
    pid = str(push_id or "").strip()
    if not pid:
        return []
    async with get_db_connection(conn) as owned:
        async with owned.cursor(row_factory=dict_row) as cur:
            await cur.execute(_PUSH_ROWS_SQL, (pid,))
            fetched = await cur.fetchall()
    if not isinstance(fetched, list):
        return []
    return [dict(row) for row in fetched if isinstance(row, Mapping)]


@dataclass(frozen=True)
class CheckedCardPush:
    """A push that passed every save-time check, before anything is written."""

    sender: ChannelCardSender
    cards: list[dict[str, Any]]
    content_sha256: str
    targets: list[CheckedTarget]
    tier: str
    owner_user_id: str | None = None
    origin_automation: dict[str, Any] | None = None


async def check_card_push(
    *,
    sender_user_id: str,
    thread_id: str,
    targets: Sequence[str],
    cards: Any,
    workspace_id: str | None = None,
    origin_automation_id: str | None = None,
    conn: Any = None,
) -> CheckedCardPush | dict[str, Any]:
    """Run every save-time check; the checked push, or an error dict.

    The sender must be an internal member or an admin; each target must pass
    ``check_target_for_sender`` with the sender as owner (a group open for
    reports that the sender is a member of, admins included, or the sender's
    own DM). When resuming (``origin_automation_id``) and ``targets`` is
    empty, the task's ``report_targets`` are used.
    """
    from src.dalton.database import automation_reports as reports
    from src.dalton.services import report_delivery

    sender_uid = str(sender_user_id or "").strip()
    tid = str(thread_id or "").strip()
    if not sender_uid or not tid:
        return _error("invalid_request", "sender_user_id and thread_id are required.")
    origin_aid = str(origin_automation_id or "").strip() or None
    automation: dict[str, Any] | None = None
    try:
        tier = await report_delivery._require_internal_or_admin(sender_uid)
        owner_uid: str | None = None
        if origin_aid:
            automation = await report_delivery._load_automation_for_actor(
                origin_aid, sender_uid, tier
            )
            owner_uid = str(automation.get("user_id") or "").strip()
    except report_delivery.ReportDeliveryError as exc:
        return _error(exc.code, exc.message)

    raw_targets = [str(t or "").strip() for t in targets or [] if str(t or "").strip()]
    if not raw_targets and automation is not None:
        profile, _err = reports.parse_report_profile(automation.get("metadata"))
        raw_targets = [str(t) for t in (profile or {}).get("report_targets") or []]
    if not raw_targets:
        return _error("no_target", "At least one target is required.")
    sender = card_sender_for(raw_targets[0])
    if sender is None or any(card_sender_for(t) is not sender for t in raw_targets):
        return _error("invalid_target", "Every target must be on one channel that takes cards.")

    if not isinstance(cards, list):
        return _error("invalid_card", "cards must be a list.")
    rewritten, _failure, _text = reports._rewrite_automation_report_inputs(
        cards=cards,
        failure_text=None,
        text=None,
        thread_id=tid,
        workspace_id=str(workspace_id or "").strip() or None,
    )
    prepared = sender.prepare_cards(rewritten)
    if prepared.errors:
        return _error(
            "card_invalid",
            "Cards failed the channel's checks.",
            errors=[e.to_dict() for e in prepared.errors],
        )
    stored, card_err = reports.prepare_card_batch(prepared.cards, sender)
    if card_err or stored is None:
        return _error(card_err or "invalid_card", "Cards exceed the batch limits.")
    digest = reports.automation_report_content_sha256(
        profile=CARD_PUSH_SOURCE,
        content_kind="cards",
        cards=stored,
        failure_text=None,
    )

    checked_targets: list[CheckedTarget] = []
    try:
        ctx = await report_delivery.load_target_check_context(sender_uid, caller_tier=tier)
        for raw in raw_targets:
            checked = await report_delivery.check_target_for_sender(
                sender_uid, raw, context=ctx, require_group_membership=True, conn=conn
            )
            if all(c.canonical != checked.canonical for c in checked_targets):
                checked_targets.append(checked)
    except report_delivery.ReportDeliveryError as exc:
        return _error(exc.code, exc.message)
    return CheckedCardPush(
        sender=sender,
        cards=stored,
        content_sha256=digest,
        targets=checked_targets,
        tier=tier,
        owner_user_id=owner_uid,
        origin_automation=automation,
    )


async def save_card_push(
    *,
    push_id: str,
    sender_user_id: str,
    thread_id: str,
    targets: Sequence[str],
    cards: Any,
    workspace_id: str | None = None,
    origin_automation_id: str | None = None,
    origin_report_run_id: str | None = None,
    confirmed_at: str | None = None,
    conn: Any = None,
) -> dict[str, Any]:
    """Save one confirmed push, or return the push already saved under ``push_id``.

    Runs ``check_card_push`` first. The same ``push_id`` with the same body
    returns the saved status; a different body returns ``content_conflict``.
    When resuming (``origin_*`` given) and the original run already saved its
    report under that ``report_run_id``, nothing is written and that batch's
    status is returned. The original execution's delivery state is not changed.
    """
    from src.dalton.database import automation_reports as reports

    pid = str(push_id or "").strip().lower()
    try:
        pid = str(uuid.UUID(pid))
    except ValueError:
        return _error("invalid_push_id", "push_id must be a UUID.")
    sender_uid = str(sender_user_id or "").strip()
    tid = str(thread_id or "").strip()
    origin_aid = str(origin_automation_id or "").strip() or None
    origin_rrid = str(origin_report_run_id or "").strip() or None
    if bool(origin_aid) != bool(origin_rrid):
        return _error(
            "invalid_request",
            "origin_automation_id and origin_report_run_id go together.",
        )

    checked = await check_card_push(
        sender_user_id=sender_uid,
        thread_id=tid,
        targets=targets,
        cards=cards,
        workspace_id=workspace_id,
        origin_automation_id=origin_aid,
        conn=conn,
    )
    if isinstance(checked, dict):
        return checked
    if checked.origin_automation is not None:
        origin_aid = str(checked.origin_automation.get("automation_id") or origin_aid).strip()
    owner_uid = checked.owner_user_id
    stored = checked.cards
    digest = checked.content_sha256
    checked_targets = [t.canonical for t in checked.targets]

    payload: dict[str, Any] = {
        "source": CARD_PUSH_SOURCE,
        "version": PAYLOAD_VERSION,
        "push_id": pid,
        "content_kind": "cards",
        "content_sha256": digest,
        "cards": stored,
        "expected_item_count": len(stored),
        "target_snapshot": list(checked_targets),
        "thread_id": tid,
        "sender_user_id": sender_uid,
        "confirmed_at": confirmed_at or datetime.now(UTC).isoformat(),
    }
    if workspace_id:
        payload["workspace_id"] = str(workspace_id).strip()
    if origin_aid:
        payload["origin_automation_id"] = origin_aid
        payload["origin_report_run_id"] = origin_rrid

    async with get_db_connection(conn) as owned:
        async with owned.transaction():
            async with owned.cursor(row_factory=dict_row) as cur:
                if origin_aid:
                    # Same lock as the original run's report submit.
                    await cur.execute(
                        "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
                        (origin_aid, origin_rrid),
                    )
                    report_rows = await reports._load_report_rows(
                        cur,
                        automation_id=origin_aid,
                        user_id=owner_uid or "",
                        report_run_id=origin_rrid or "",
                        lock=True,
                    )
                    if report_rows:
                        view = reports.report_status_view(report_rows)
                        view["code"] = "report_already_saved"
                        view["push_id"] = pid
                        view["created"] = False
                        return view
                await cur.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
                    (CARD_PUSH_SOURCE, pid),
                )
                await cur.execute(
                    """
                    SELECT delivery_id::text AS delivery_id, user_id, target, payload_json
                    FROM dalton_notify_deliveries
                    WHERE lower(execution_id) = lower(%s)
                    FOR UPDATE
                    """,
                    (pid,),
                )
                existing = [dict(r) for r in await cur.fetchall() or []]
                if existing:
                    same = all(
                        is_card_push_payload(reports._payload_dict(r.get("payload_json")))
                        and reports._payload_dict(r.get("payload_json")).get("content_sha256")
                        == digest
                        for r in existing
                    )
                    if not same:
                        return _error(
                            "content_conflict",
                            "This push id is already saved with a different body.",
                            push_id=pid,
                        )
                    if {str(r.get("user_id") or "") for r in existing} != {sender_uid} or {
                        str(r.get("target") or "") for r in existing
                    } != set(checked_targets):
                        return _error(
                            "scope_changed",
                            "Targets or cards changed before confirmation; nothing was sent. "
                            "Call push again to request a new confirmation.",
                            push_id=pid,
                        )
                else:
                    await reports._insert_rows(
                        cur,
                        execution_id=pid,
                        automation_id=origin_aid,  # NULL for a chat push
                        user_id=sender_uid,
                        targets=checked_targets,
                        payload=payload,
                    )
                    logger.info(
                        "card_push_saved push_id=%s sender=%s targets=%d cards=%d resume=%s",
                        pid,
                        sender_uid,
                        len(checked_targets),
                        len(stored),
                        bool(origin_aid),
                    )
                await cur.execute(_PUSH_ROWS_SQL, (pid,))
                rows = [dict(r) for r in await cur.fetchall() or []]
    return _push_view(rows, push_id=pid, created=not existing)


async def dispatch_card_push(push_id: str, **kwargs: Any) -> dict[str, Any]:
    """Send a saved push through the shared saved-batch dispatch."""
    from src.dalton.notify.dispatch import (
        claim_saved_card_push,
        dispatch_saved_card_batch,
    )

    view = await dispatch_saved_card_batch(
        str(push_id or "").strip().lower(),
        load_rows_fn=load_card_push_rows,
        claim_fn=claim_saved_card_push,
        **kwargs,
    )
    view["push_id"] = str(push_id or "").strip().lower()
    return view


def _deny(code: str, message: str, status: str = "failed") -> dict[str, Any]:
    return {
        "scope": "card_push",
        "allowed": False,
        "deny_status": status,
        "deny_code": code,
        "deny_message": message,
    }


async def authorize_card_push_target(
    cur: Any,
    conn: Any,
    *,
    run_id: str,
    target: str,
) -> dict[str, Any] | None:
    """Re-check one saved push target when the gateway asks for its plan.

    ``None`` when ``run_id`` has no push rows (the caller goes on to saved
    reports and data tasks). Otherwise a decision shaped like a saved report's:
    the channel is still on, the sender is still an internal member or admin,
    the target still passes ``check_target_for_sender``, and the chat is not
    blocked from sending outside (``outbound_refusal``).
    """
    from src.dalton.channels.outbound_gate import outbound_refusal
    from src.dalton.database.automation_reports import _payload_dict
    from src.dalton.database.data_task_notifications import (
        _parse_requested_notify_target,
    )
    from src.dalton.services import report_delivery

    rid = str(run_id or "").strip().lower()
    cleaned_target = str(target or "").strip()
    await cur.execute(_PUSH_ROWS_SQL, (rid,))
    fetched = await cur.fetchall()
    if not isinstance(fetched, list) or not fetched:
        return None
    match = [
        dict(r)
        for r in fetched
        if isinstance(r, Mapping) and str(r.get("target") or "").strip() == cleaned_target
    ]
    if len(match) != 1:
        return _deny("target_not_routed", "Requested target is not in the saved push.", "skipped")
    row = match[0]
    payload = _payload_dict(row.get("payload_json"))
    sender_uid = str(row.get("user_id") or "").strip()
    cards = payload.get("cards")
    expected = payload.get("expected_item_count")
    if (
        not sender_uid
        or sender_uid != str(payload.get("sender_user_id") or "").strip()
        or payload.get("content_kind") != "cards"
        or not isinstance(cards, list)
        or not cards
        or not all(isinstance(card, Mapping) for card in cards)
        or expected != len(cards)
    ):
        return _deny("payload_invalid", "Saved push body is not a card batch.")
    parsed = _parse_requested_notify_target(cleaned_target)
    if parsed is None:
        return _deny("invalid_target", "Saved push target format is not allowed.")
    platform, target_kind, raw_ident = parsed

    sender = card_sender_for(cleaned_target)
    if sender is None:
        return _deny("capability_disabled", "This channel no longer takes cards.")
    try:
        await report_delivery.check_target_for_sender(
            sender_uid, cleaned_target, require_group_membership=True, conn=conn
        )
    except report_delivery.ReportDeliveryError as exc:
        return _deny(exc.code, exc.message)
    thread_id = str(payload.get("thread_id") or "").strip() or None
    refusal = await outbound_refusal(None, thread_id)
    if refusal is not None:
        return _deny(refusal[0], refusal[1])

    items = [
        {
            "item_index": index,
            "kind": sender.card_item_kind,
            "card": deepcopy(dict(card)),
            "images": [],
        }
        for index, card in enumerate(cards)
    ]
    canonical_target_address = (
        f"{platform}:{raw_ident}" if target_kind == "group" else f"{platform}:@me"
    )
    return {
        "scope": "card_push",
        "allowed": True,
        "run_id": rid,
        "job_key": rid,
        "owner_user_id": sender_uid,
        "owner_platform_user_id": raw_ident if target_kind == "dm" else None,
        "platform": platform,
        "target_kind": target_kind,
        "requested_target": cleaned_target,
        "canonical_target_address": canonical_target_address,
        "recipient_id": raw_ident,
        "items": items,
        "payload": payload,
        "workspace_id": str(payload.get("workspace_id") or "").strip() or None,
        "thread_id": thread_id,
        "outer_channel": str(row.get("channel") or "").strip().lower(),
    }


__all__ = [
    "CARD_PUSH_SOURCE",
    "CheckedCardPush",
    "authorize_card_push_target",
    "card_push_id",
    "check_card_push",
    "dispatch_card_push",
    "is_card_push_payload",
    "load_card_push_rows",
    "save_card_push",
]
