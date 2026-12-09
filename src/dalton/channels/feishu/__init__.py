"""Feishu card sender, registered on ``CHANNEL_FEISHU`` in the capability table.

For now it wraps the existing card modules in ``src/dalton/notify/`` and the
group membership check in ``src/dalton/services/report_delivery.py``; they
move here in a later step.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

from src.dalton.capabilities import CapabilityId
from src.dalton.channel_targets import ChannelTarget
from src.dalton.channels.card_sender import (
    GroupSenderDenial,
    PreparedCards,
    TargetOption,
)
from src.dalton.notify.card_normalize import normalize_feishu_cards
from src.dalton.notify.card_validate import validate_feishu_cards


class FeishuCardSender:
    platform = "feishu"
    capability = CapabilityId.CHANNEL_FEISHU
    card_item_kind = "feishu_card"

    def supports_cards(self, target: ChannelTarget) -> bool:
        """Cards go to a Feishu group or a person (not the ``@me`` shorthand)."""
        return target.platform == self.platform and not target.is_self

    def prepare_cards(self, cards: Sequence[Any]) -> PreparedCards:
        """Normalize Schema 2.0 cards, then validate the normalized result."""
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

    async def list_group_targets(self) -> list[TargetOption]:
        """Feishu groups bound for reports, labelled with the group name."""
        from src.dalton.services import report_delivery

        bindings = await report_delivery.list_authorized_group_bindings(platform=self.platform)
        return [
            TargetOption(target=b["target"], label=b["chat_name"], kind="group")
            for b in bindings
        ]

    async def check_group_sender(
        self,
        user_id: str,
        target: ChannelTarget,
        *,
        verify_member_fn: Callable[[str, str], Awaitable[tuple[bool, str | None]]] | None = None,
        get_feishu_open_id_fn: Callable[..., Awaitable[str]] | None = None,
    ) -> GroupSenderDenial | None:
        """The member must have a bound Feishu account and be in the group.

        The keyword functions replace the account lookup and the membership
        check (tests and the report-delivery precheck pass them through).
        """
        # Looked up at call time so patches on report_delivery apply.
        from src.dalton.services import report_delivery

        get_open_id = get_feishu_open_id_fn or report_delivery.get_feishu_open_id_for_user
        verify = verify_member_fn or report_delivery.verify_feishu_chat_member
        open_id = await get_open_id(user_id)
        if not open_id:
            return GroupSenderDenial(
                code="feishu_not_bound",
                message="你尚未绑定飞书账号（open_id），无法核对飞书群成员资格。",
            )
        is_member, member_err = await verify(target.ident, open_id)
        if not is_member:
            return GroupSenderDenial(
                code="not_group_member",
                message=member_err or "你不是该飞书群成员，不能设置发送到此群。",
            )
        return None


SENDER = FeishuCardSender()

__all__ = ["SENDER", "FeishuCardSender"]
