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


@dataclass(frozen=True)
class TargetOption:
    """A target a sender can offer: ``kind`` is ``"dm"`` or ``"group"``."""

    target: str
    label: str
    kind: str


@dataclass(frozen=True)
class GroupSenderDenial:
    """Why a member may not send to a group; ``code`` is the refusal code callers return."""

    code: str
    message: str


class ChannelCardSender(Protocol):
    platform: str
    capability: CapabilityId
    card_item_kind: str
    group_label: str  # how a group of this channel is named in labels
    card_target_formats: tuple[str, ...]  # card target forms, named in error messages
    unbound_status: str  # listing status when the member has no account here

    def supports_cards(self, target: ChannelTarget) -> bool: ...

    def prepare_cards(self, cards: Sequence[Any]) -> PreparedCards: ...

    def is_card(self, card: Mapping[str, Any]) -> bool:
        """Minimal shape every stored card must have (full checks are in ``prepare_cards``)."""
        ...

    def fits_one_message(self, card: Mapping[str, Any]) -> bool:
        """Whether ``card`` is within the channel's size limits for one message."""
        ...

    def split_card(self, card: Mapping[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
        """Split an oversized card into cards that each fit one message.

        Returns ``(cards, None)``, or ``([], code)`` when it cannot be split.
        """
        ...

    def body_fingerprint(self, cards: Sequence[Mapping[str, Any]]) -> str:
        """Digest of the cards' body that ignores how it was split across cards."""
        ...

    def preview_lines(self, card: Mapping[str, Any]) -> list[str]:
        """Plain-text preview for a confirmation card: the title, then the first lines of text."""
        ...

    async def list_group_targets(self) -> list[TargetOption]:
        """Groups of this channel that are open for reports."""
        ...

    async def member_identity(self, user_id: str) -> str:
        """The member's account id on this channel, or ``""`` when none is bound."""
        ...

    async def check_group_sender(
        self, identity: str, target: ChannelTarget
    ) -> GroupSenderDenial | None:
        """Whether the member (``member_identity``) may send to ``target``; ``None`` means yes."""
        ...

    async def group_membership_statuses(
        self,
        identity: str,
        targets: Sequence[ChannelTarget],
        *,
        concurrency: int,
        total_timeout_s: float,
    ) -> dict[str, tuple[bool, str, str | None]]:
        """``{canonical: (is_member, status_code, message)}`` for a target listing."""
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


def card_item_kinds() -> frozenset[str]:
    """Gateway item types of all registered card senders (saved batches are read whatever the switch)."""
    return frozenset(sender.card_item_kind for sender in card_senders(enabled_only=False))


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
    "GroupSenderDenial",
    "PreparedCards",
    "TargetOption",
    "card_item_kinds",
    "card_sender_for",
    "card_senders",
]
