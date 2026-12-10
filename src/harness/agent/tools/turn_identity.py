"""DALTON-HOOK(channel-chart-snapshot): the turn a job's outbox is taken for.

``take_job_outbox`` sets ``(thread_id, run_id, user_id)`` around the installed
takers, so a taker that keeps per-turn records (the chart layers' DM
snapshots) reads the turn without the harness importing it. Nothing else is
imported here, so the harness runs with no product module beside it.
"""

from __future__ import annotations

from contextvars import ContextVar

TURN_IDENTITY: ContextVar[tuple[str | None, str | None, str | None] | None] = ContextVar(
    "job_outbox_turn_identity", default=None
)
