"""Real-database check: a late `done` after `indeterminate` on the same attempt counts the cost once."""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest

from src.dalton.database.llm_journal import (
    claim_journal_invocation,
    complete_journal_done,
    complete_journal_failed,
    fetch_journal_entry,
)

pytestmark = pytest.mark.asyncio


async def _claim(invocation_id: str) -> int:
    action, row = await claim_journal_invocation(
        invocation_id=invocation_id,
        user_id=None,
        scope_ref="test:late-done",
        purpose="test",
        model_key="claude-opus-5-5",
        provider="anthropic",
        billing_type="cash",
        request_hash="h-" + invocation_id,
    )
    assert action == "claimed"
    return int(row["attempt"])


async def test_late_done_after_indeterminate_adds_cost_once(patched_get_db_connection):
    inv = "test-late-done-" + uuid.uuid4().hex
    attempt = await _claim(inv)
    await complete_journal_failed(
        inv,
        attempt=attempt,
        error_kind="cancelled",
        error_text="cancelled before done was confirmed",
        state="indeterminate",
        cash_usd=Decimal("0.5"),
        notional_usd=Decimal("0.7"),
    )
    await complete_journal_done(
        inv,
        attempt=attempt,
        response={"text": "ok"},
        cash_usd=Decimal("0.5"),
        notional_usd=Decimal("0.7"),
    )
    row = await fetch_journal_entry(inv)
    assert row["state"] == "done"
    assert row["response"] == {"text": "ok"}
    assert Decimal(str(row["cash_usd"])) == Decimal("0.5")
    assert Decimal(str(row["notional_usd"])) == Decimal("0.7")


async def test_plain_done_adds_cost(patched_get_db_connection):
    inv = "test-plain-done-" + uuid.uuid4().hex
    attempt = await _claim(inv)
    await complete_journal_done(
        inv,
        attempt=attempt,
        response={"text": "ok"},
        cash_usd=Decimal("0.5"),
        notional_usd=Decimal("0.7"),
    )
    row = await fetch_journal_entry(inv)
    assert row["state"] == "done"
    assert Decimal(str(row["cash_usd"])) == Decimal("0.5")
