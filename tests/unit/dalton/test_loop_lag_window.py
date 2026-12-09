"""Unit tests for EventLoopLagMonitor 1.5s stall stack capture and sliding window."""

from __future__ import annotations

import asyncio
import logging
import time

import pytest

from src.dalton.observability.loop_lag_window import (
    STALL_THRESHOLD_ENV,
    LoopLagRingWindow,
    resolve_stall_threshold_s,
)
from src.observability.heavy_tasks import heavy_task
from src.observability.loop_lag import (
    _STALL_THRESHOLD_S,
    _WARN_THRESHOLD_MS,
    EventLoopLagMonitor,
)


def test_default_thresholds_and_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _STALL_THRESHOLD_S == 1.5
    assert _WARN_THRESHOLD_MS == 300.0

    monkeypatch.delenv(STALL_THRESHOLD_ENV, raising=False)
    assert resolve_stall_threshold_s(None, _STALL_THRESHOLD_S) == 1.5

    monkeypatch.setenv(STALL_THRESHOLD_ENV, "5.0")
    assert resolve_stall_threshold_s(None, _STALL_THRESHOLD_S) == 5.0
    # Explicit constructor argument still wins over env.
    assert resolve_stall_threshold_s(0.2, _STALL_THRESHOLD_S) == 0.2

    monkeypatch.setenv(STALL_THRESHOLD_ENV, "not-a-number")
    assert resolve_stall_threshold_s(None, _STALL_THRESHOLD_S) == 1.5


def test_ring_window_5s_60s_and_over_300ms_counts() -> None:
    win = LoopLagRingWindow()
    t0 = 1000.0
    # Outside 60s window -> ignored
    win.record(999.0, now=t0 - 65.0)
    # Inside 60s window, outside 5s window
    win.record(420.0, now=t0 - 30.0)
    win.record(310.0, now=t0 - 10.0)
    win.record(50.0, now=t0 - 8.0)
    # Inside 5s window
    win.record(180.0, now=t0 - 2.0)
    win.record(350.0, now=t0 - 0.5)

    snap = win.snapshot(last_heartbeat=t0 - 0.25, now=t0)
    assert snap["max_5s_ms"] == pytest.approx(350.0, abs=0.1)
    assert snap["max_60s_ms"] == pytest.approx(420.0, abs=0.1)
    assert snap["over_300ms_count_60s"] == 3
    assert snap["last_heartbeat_age_ms"] == pytest.approx(250.0, abs=0.1)


@pytest.mark.asyncio
async def test_default_1_5s_stall_captures_stack_and_main_process_heavy_task(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Blocking the event loop past the default 1.5s threshold triggers stack capture
    and prints the main-process heavy_task tag in the watchdog warning."""
    monkeypatch.delenv(STALL_THRESHOLD_ENV, raising=False)
    monkeypatch.delenv("LOOP_LAG_WATCHDOG_ENABLED", raising=False)
    monitor = EventLoopLagMonitor(stall_cooldown_s=60.0, interval_s=0.05)

    with caplog.at_level(logging.WARNING, logger="src.observability.loop_lag"):
        monitor.start()
        try:
            await asyncio.sleep(0.06)
            with heavy_task("redis.cache.serialize"):
                # Keep blocking the event loop (sync sleep slices) until the watchdog
                # thread finishes capturing stacks and emits the warning carrying our
                # heavy_task tag AND lag exceeds 1.5s.
                stall_start = time.monotonic()
                deadline = stall_start + 5.0
                while time.monotonic() < deadline:
                    elapsed = time.monotonic() - stall_start
                    captured = any(
                        r.levelno == logging.WARNING
                        and "heartbeat stalled" in r.getMessage()
                        and "redis.cache.serialize" in r.getMessage()
                        for r in list(caplog.records)
                    )
                    if captured and elapsed >= 1.65:
                        break
                    time.sleep(0.05)
            settle_deadline = time.monotonic() + 1.5
            snap = monitor.snapshot_recent_lag()
            while time.monotonic() < settle_deadline and (
                snap["over_300ms_count_60s"] < 1 or snap["max_5s_ms"] < 1500.0
            ):
                await asyncio.sleep(0.02)
                snap = monitor.snapshot_recent_lag()
        finally:
            await monitor.stop()

    stall_warnings = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and "heartbeat stalled" in r.getMessage()
    ]
    assert len(stall_warnings) == 1
    msg = stall_warnings[0]
    assert "(threshold 1.50 s)" in msg
    assert "heavy compute in flight:" in msg
    assert "redis.cache.serialize" in msg
    assert snap["max_5s_ms"] >= 1500.0
    assert snap["over_300ms_count_60s"] >= 1

