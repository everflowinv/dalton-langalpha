"""Feishu card sender, registered on ``CHANNEL_FEISHU`` in the capability table.

It wraps the existing Feishu card modules (normalize and validate in
``src/dalton/notify/``, size limits and splitting in
``src/dalton/data_jobs/notification_payloads.py``, which data tasks also use).
The group membership check is in ``membership`` and goes through the gateway.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from src.dalton.capabilities import CapabilityId
from src.dalton.channel_targets import ChannelTarget
from src.dalton.channels.card_sender import (
    GroupSenderDenial,
    PreparedCards,
    TargetOption,
)
from src.dalton.notify.card_normalize import normalize_feishu_cards


class FeishuCardSender:
    platform = "feishu"
    capability = CapabilityId.CHANNEL_FEISHU
    card_item_kind = "feishu_card"
    group_label = "群"
    card_target_formats = ("feishu:chat:oc_*", "feishu:user:ou_*")
    unbound_status = "missing_bound_feishu_open_id"

    def supports_cards(self, target: ChannelTarget) -> bool:
        """Cards go to a Feishu group or a person (not the ``@me`` shorthand)."""
        return target.platform == self.platform and not target.is_self

    def prepare_cards(self, cards: Sequence[Any]) -> PreparedCards:
        """Normalize Schema 2.0 cards, then validate the normalized result."""
        from src.dalton.notify.card_validate import validate_feishu_cards

        normalized, warnings = normalize_feishu_cards(cards)
        errors = validate_feishu_cards(normalized, normalize=False)
        return PreparedCards(cards=normalized, warnings=warnings, errors=errors)

    def is_card(self, card: Mapping[str, Any]) -> bool:
        """Schema 2.0 with a non-empty ``body.elements`` list."""
        if card.get("schema") != "2.0":
            return False
        body = card.get("body")
        if not isinstance(body, Mapping):
            return False
        elements = body.get("elements")
        return isinstance(elements, list) and bool(elements)

    def fits_one_message(self, card: Mapping[str, Any]) -> bool:
        """Within the gateway's byte, element and table limits for one Feishu card."""
        from src.dalton.data_jobs.notification_payloads import (
            is_feishu_card_within_envelope,
        )

        return is_feishu_card_within_envelope(card)

    def split_card(self, card: Mapping[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
        """Split by sections and tables into cards that each fit; ``card_limit_exceeded`` otherwise."""
        from src.dalton.data_jobs.notification_payloads import (
            DataTaskNotificationError,
            split_feishu_card_to_chunks,
        )

        try:
            return split_feishu_card_to_chunks(card), None
        except DataTaskNotificationError as exc:
            return [], exc.code or "card_limit_exceeded"

    def body_fingerprint(self, cards: Sequence[Mapping[str, Any]]) -> str:
        """Ignores split numbering, continuation markers and repeated table headers."""
        from src.dalton.data_jobs.notification_payloads import (
            extract_feishu_cards_body_fingerprint,
        )

        return extract_feishu_cards_body_fingerprint(cards)

    def preview_lines(self, card: Mapping[str, Any]) -> list[str]:
        """Header title, then text from the body in order (Markdown kept as typed)."""
        lines: list[str] = []
        header = card.get("header")
        title = header.get("title") if isinstance(header, Mapping) else None
        if isinstance(title, Mapping):
            _collect_text(title, lines)
        body = card.get("body")
        if isinstance(body, Mapping):
            _collect_text(body.get("elements"), lines)
        return lines

    async def list_group_targets(self) -> list[TargetOption]:
        """Feishu groups bound for reports, labelled with the group name."""
        from src.dalton.services import report_delivery

        bindings = await report_delivery.list_authorized_group_bindings(platform=self.platform)
        return [
            TargetOption(target=b["target"], label=b["chat_name"], kind="group")
            for b in bindings
        ]

    async def member_identity(self, user_id: str) -> str:
        """The member's bound Feishu ``open_id``, or ``""``."""
        from src.dalton.channels.feishu import membership  # deferred: membership imports channel_gateway

        return await membership.get_feishu_open_id_for_user(user_id)

    async def check_group_sender(
        self, identity: str, target: ChannelTarget
    ) -> GroupSenderDenial | None:
        """The member needs a bound Feishu account and must be in the group."""
        if not identity:
            return GroupSenderDenial(
                code="feishu_not_bound",
                message="你尚未绑定飞书账号（open_id），无法核对飞书群成员资格。",
            )
        from src.dalton.channels.feishu import membership  # deferred: membership imports channel_gateway

        is_member, member_err = await membership.verify_feishu_chat_member(target.ident, identity)
        if not is_member:
            return GroupSenderDenial(
                code="not_group_member",
                message=member_err or "你不是该飞书群成员，不能设置发送到此群。",
            )
        return None

    async def group_membership_statuses(
        self,
        identity: str,
        targets: Sequence[ChannelTarget],
        *,
        concurrency: int,
        total_timeout_s: float,
    ) -> dict[str, tuple[bool, str, str | None]]:
        """``{canonical: (is_member, status_code, message)}`` for many groups at once."""
        from src.dalton.channels.feishu import membership  # deferred: membership imports channel_gateway

        return await membership.check_feishu_groups_bounded(
            [(t.canonical, t.ident) for t in targets],
            identity,
            concurrency=concurrency,
            total_timeout_s=total_timeout_s,
        )


def _collect_text(node: Any, lines: list[str]) -> None:
    """Append every ``content`` string under ``node`` (depth first), one entry per line."""
    if isinstance(node, Mapping):
        content = node.get("content")
        if isinstance(content, str):
            lines.extend(line.strip() for line in content.splitlines() if line.strip())
        for key, value in node.items():
            if key != "content" and isinstance(value, (Mapping, list)):
                _collect_text(value, lines)
    elif isinstance(node, list):
        for item in node:
            _collect_text(item, lines)


SENDER = FeishuCardSender()

__all__ = ["SENDER", "FeishuCardSender"]
