"""Per-minute limits wait for the next window; daily quotas and other refusals answer at once."""

from __future__ import annotations

from unittest.mock import create_autospec

import pytest

from src.dalton.mcp_gateway import guards
from src.dalton.mcp_gateway.guards import McpToolError


def _minute_error(wait: int) -> McpToolError:
    return McpToolError(
        "rate_limited", "minute", retryable=True, retry_after_s=wait,
        audit_status="rate_limited", extra={"window": "minute"},
    )


@pytest.mark.asyncio
async def test_minute_limit_waits_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    once = create_autospec(guards._enforce_rate_limits_once, side_effect=[_minute_error(5), None])
    sleep = create_autospec(guards.asyncio.sleep)
    monkeypatch.setattr(guards, "_enforce_rate_limits_once", once)
    monkeypatch.setattr(guards.asyncio, "sleep", sleep)

    await guards._enforce_rate_limits(user_id="u", user_tier="external", kind="data")

    assert once.await_count == 2
    sleep.assert_awaited_once()
    assert sleep.await_args.args[0] == pytest.approx(5.2)


@pytest.mark.asyncio
async def test_minute_limit_too_far_off_answers_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    once = create_autospec(guards._enforce_rate_limits_once, side_effect=_minute_error(45))
    sleep = create_autospec(guards.asyncio.sleep)
    monkeypatch.setattr(guards, "_enforce_rate_limits_once", once)
    monkeypatch.setattr(guards.asyncio, "sleep", sleep)

    with pytest.raises(McpToolError):
        await guards._enforce_rate_limits(user_id="u", user_tier="external", kind="data")
    sleep.assert_not_awaited()


@pytest.mark.asyncio
async def test_daily_quota_and_task_cap_answer_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    daily = McpToolError("rate_limited", "day", retryable=False, retry_after_s=3600, audit_status="rate_limited")
    cap = McpToolError("rate_limited", "cap", retryable=True, retry_after_s=10, audit_status="rate_limited")
    sleep = create_autospec(guards.asyncio.sleep)
    monkeypatch.setattr(guards.asyncio, "sleep", sleep)
    for err in (daily, cap):
        once = create_autospec(guards._enforce_rate_limits_once, side_effect=err)
        monkeypatch.setattr(guards, "_enforce_rate_limits_once", once)
        with pytest.raises(McpToolError):
            await guards._enforce_rate_limits(user_id="u", user_tier="external", kind="task")
    sleep.assert_not_awaited()


@pytest.mark.asyncio
async def test_still_limited_after_one_wait_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    once = create_autospec(
        guards._enforce_rate_limits_once, side_effect=[_minute_error(3), _minute_error(3)]
    )
    sleep = create_autospec(guards.asyncio.sleep)
    monkeypatch.setattr(guards, "_enforce_rate_limits_once", once)
    monkeypatch.setattr(guards.asyncio, "sleep", sleep)

    with pytest.raises(McpToolError):
        await guards._enforce_rate_limits(user_id="u", user_tier="external", kind="paid")
    assert sleep.await_count == 1
