"""Reading where a turn came from out of its run config, with no other imports."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def is_unattended_automation_turn(config: Mapping[str, Any] | None) -> bool:
    """True when the turn is an unattended automation run (no one can answer a card)."""
    if not isinstance(config, Mapping):
        return False
    cfg = config.get("configurable")
    if not isinstance(cfg, Mapping):
        return False
    if str(cfg.get("automation_execution_id") or "").strip():
        return True
    if str(cfg.get("platform") or "").strip().lower() == "automation":
        return True
    surface = cfg.get("surface")
    return (
        isinstance(surface, Mapping)
        and str(surface.get("platform") or "").strip().lower() == "automation"
    )


#: Configurable / run metadata key naming the kind of token that sent a turn
#: (a principal that is not ``unlimited``); absent for a web session or the server.
TURN_SENDER_TOKEN_KEY = "turn_sender_token"

def is_user_started_turn(config: Mapping[str, Any] | None) -> bool:
    """True only when the person started this turn themselves in the app.

    Every tool that shows a confirmation card only on the user's own turn asks
    this. A subagent, an automation run (its answer to ``ask_user_question``
    included, which carries the automation's origin as ``retried_origin``), a
    wakeup, a report-back, a delegated turn and a turn a token sent (the
    ``la`` CLI, a PAT or OAuth client) are not, even after a steering message.
    """
    if not isinstance(config, Mapping):
        return False
    cfg = config.get("configurable")
    cfg = cfg if isinstance(cfg, Mapping) else {}
    if str(cfg.get("checkpoint_ns") or "").split("|", 1)[0].startswith("task:"):
        return False
    if cfg.get(TURN_SENDER_TOKEN_KEY):
        return False
    retried_origin = cfg.get("retried_origin")
    if retried_origin is not None and retried_origin not in ("user", "turn"):
        return False
    if is_unattended_automation_turn(config):
        return False
    meta = config.get("metadata")
    return isinstance(meta, Mapping) and meta.get("origin") == "user"
