"""A wake turn on a thread started from a chat channel is answered in that channel.

Live, the gateway's ``/watch`` stream sees the wake's ``workflow_started`` and
registers the run (``integrations/dalton-channel-gateway/test/watch.test.ts``).
This pins the backstop for a gateway that was away when the wake started:
``_backfill_watch_notification_runs_in_tx`` collects a ``wakeup`` turn into
``dalton_channel_background_runs`` with the watch's own platform and chat.
"""

from __future__ import annotations

from typing import Any

import pytest

from src.dalton.database.channel_gateway import _backfill_watch_notification_runs_in_tx


class _RecordingCursor:
    """Answers the turn scan with one wake run and records every statement."""

    def __init__(self, runs: list[dict[str, Any]]) -> None:
        self.runs = runs
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        self.calls.append((" ".join(sql.split()), params))

    async def fetchall(self) -> list[dict[str, Any]]:
        return list(self.runs)

    async def fetchone(self) -> dict[str, Any] | None:
        return None


@pytest.mark.asyncio
async def test_a_wake_turn_is_collected_for_the_watching_feishu_chat() -> None:
    cur = _RecordingCursor([{"run_id": "run-wake", "turn_index": 4, "turn_created_at": None}])
    watch = {
        "thread_id": "t-1",
        "dalton_user_id": "u-1",
        "platform": "feishu",
        "target_address": "chat:oc_example",
        "last_seen_turn_index": 3,
    }

    await _backfill_watch_notification_runs_in_tx(cur, [watch])

    scan_sql, scan_params = cur.calls[0]
    assert "q.type IN ('system', 'market_target', 'wakeup')" in scan_sql
    assert scan_params == ("t-1", 3)

    inserts = [c for c in cur.calls if "INSERT INTO dalton_channel_background_runs" in c[0]]
    assert len(inserts) == 1
    run_id, thread_id, user_id, platform, target, turn_index, *weixin = inserts[0][1]
    assert (run_id, thread_id, user_id, platform, target, turn_index) == (
        "run-wake",
        "t-1",
        "u-1",
        "feishu",
        "chat:oc_example",
        4,
    )
    assert weixin == [None, None, None]
    assert "fallback_pending" in inserts[0][0] and "'streaming', TRUE" in inserts[0][0]

    updates = [c for c in cur.calls if "UPDATE dalton_channel_thread_watches" in c[0]]
    assert updates == [(updates[0][0], (4, "t-1"))]
