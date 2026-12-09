"""Channel card senders: what core asks a channel about its cards.

A channel that delivers cards registers a sender on its capability
(``CapabilitySpec.card_sender = "<module>:<attribute>"``). Core imports only
the senders whose capability is on, and never imports a channel by name.
"""

from __future__ import annotations

import importlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from src.dalton.capabilities import (
    CAPABILITY_SPECS,
    CapabilityId,
    effective_capabilities,
)
from src.dalton.channel_targets import ChannelTarget, parse_channel_target


@dataclass(frozen=True)
class PreparedCards:
    """Cards after the channel's normalization, with its warnings and validation errors.

    Each error has ``message`` and ``to_dict()``.
    """

    cards: list[Any]
    warnings: list[str] = field(default_factory=list)
    errors: list[Any] = field(default_factory=list)


class ChannelCardSender(Protocol):
    platform: str
    capability: CapabilityId
    card_item_kind: str

    def supports_cards(self, target: ChannelTarget) -> bool: ...

    def prepare_cards(self, cards: Sequence[Any]) -> PreparedCards: ...

    def is_card(self, card: Mapping[str, Any]) -> bool:
        """Minimal shape every stored card must have (full checks are in ``prepare_cards``)."""
        ...


def _load(ref: str) -> ChannelCardSender:
    module_name, _, attr = ref.partition(":")
    return getattr(importlib.import_module(module_name), attr)


def card_senders(*, enabled_only: bool = True) -> list[ChannelCardSender]:
    """Senders registered in the capability table, in table order.

    ``enabled_only=False`` also returns senders whose capability is off: reading
    and checking saved cards and targets does not depend on the switch, only
    sending does.
    """
    active = effective_capabilities() if enabled_only else None
    return [
        _load(spec.card_sender)
        for cap_id, spec in CAPABILITY_SPECS.items()
        if spec.card_sender and (active is None or cap_id in active)
    ]


def card_sender_for(
    target: str | ChannelTarget,
    *,
    enabled_only: bool = True,
) -> ChannelCardSender | None:
    """The sender that delivers cards to ``target``, or ``None``."""
    parsed = target if isinstance(target, ChannelTarget) else parse_channel_target(target)
    if parsed is None:
        return None
    for sender in card_senders(enabled_only=enabled_only):
        if sender.platform == parsed.platform and sender.supports_cards(parsed):
            return sender
    return None


__all__ = [
    "ChannelCardSender",
    "PreparedCards",
    "card_sender_for",
    "card_senders",
]
