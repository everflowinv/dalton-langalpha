"""Refuse new background subagents while the backend drains for a deploy.

A drain waits for running work to end before the backend restarts. A research
turn that keeps dispatching subagents during it would hold the drain until its
deadline, so a Task ``init`` or ``resume`` started while a drain is active
(``src.server.database.backend_drain``) is refused before anything is
registered, admitted or queued. Subagents already running are untouched.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

DRAIN_REFUSAL = (
    "The system is updating, so subagents cannot be dispatched right now. "
    "Finish this turn with the information you already have, or tell the user "
    "to continue in a few minutes."
)


async def backend_draining() -> bool:
    """Whether a backend drain is active; False when it cannot be read."""
    from src.server.database.backend_drain import is_backend_draining

    try:
        return await is_backend_draining(ignore_closed_pool=True)
    except Exception:
        logger.warning("[SubagentDrainGate] drain state unreadable; dispatching normally", exc_info=True)
        return False
