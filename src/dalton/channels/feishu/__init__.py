"""Feishu card sender, registered on ``CHANNEL_FEISHU`` in the capability table.

For now it wraps the existing card modules in ``src/dalton/notify/``; they
move here in a later step.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from src.dalton.capabilities import CapabilityId
from src.dalton.channel_targets import ChannelTarget
from src.dalton.channels.card_sender import PreparedCards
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


SENDER = FeishuCardSender()

__all__ = ["SENDER", "FeishuCardSender"]
