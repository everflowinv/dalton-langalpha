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
