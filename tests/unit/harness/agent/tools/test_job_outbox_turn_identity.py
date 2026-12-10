"""DALTON-HOOK(channel-chart-snapshot): the turn identity take_job_outbox puts
in context lives in the harness, so a harness with no chart module beside it
still hands each outbox record to the taker registered for its kind."""

from __future__ import annotations

import json
import sys

import pytest

from harness.agent.parts import OutboxPublished
from harness.agent.tools import command_handoff as ch
from harness.agent.tools.turn_identity import TURN_IDENTITY
from harness.core.sandbox.jobs.protocol import Outbox


@pytest.mark.asyncio
async def test_a_non_chart_record_reaches_its_taker_with_no_chart_module(monkeypatch):
    for name in ("src.tools.chart_annotation", "src.tools.chart_annotation.layers"):
        monkeypatch.setitem(sys.modules, name, None)
    with pytest.raises(ImportError):
        import src.tools.chart_annotation.layers  # noqa: F401

    seen: list[tuple[int, str | None, object]] = []

    async def _example_take(lines, workspace_id):
        seen.append((len(lines.lines), workspace_id, TURN_IDENTITY.get()))
        return OutboxPublished(text="example taken")

    monkeypatch.setattr(ch, "job_outbox_takers", lambda: {"example_page": _example_take})
    call = ch.CommandCall(
        tool="execute_code",
        command="publish()",
        description=None,
        config={
            "configurable": {
                "workspace_id": "ws-1",
                "thread_id": "thread-1",
                "run_id": "run-1",
                "user_id": "user-1",
            }
        },
    )

    published = await ch.take_job_outbox(
        Outbox((json.dumps({"kind": "example_page", "url": "https://example.com"}),)), call
    )

    assert seen == [(1, "ws-1", ("thread-1", "run-1", "user-1"))]
    assert published.text == "example taken"
    assert TURN_IDENTITY.get() is None
