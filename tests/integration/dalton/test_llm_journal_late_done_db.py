"""Real-database check: a late `done` after `indeterminate` on the same attempt counts the cost once."""

from __future__ import annotations

import asyncio
import uuid
from decimal import Decimal

import psycopg
import pytest
from psycopg.rows import dict_row

from src.dalton.database.llm_journal import (
    claim_journal_invocation,
    complete_journal_done,
    complete_journal_failed,
    fetch_journal_entry,
)

pytestmark = pytest.mark.asyncio


async def _fetch_attempts(
    patched_get_db_connection,
    invocation_id: str,
    attempt: int,
) -> list[dict]:
    async with patched_get_db_connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT *
                FROM dalton_llm_journal_attempts
                WHERE invocation_id = %s AND attempt = %s
                ORDER BY call_seq
                """,
                (invocation_id, attempt),
            )
            return [dict(r) for r in await cur.fetchall()]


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


async def test_late_done_after_zero_cost_cancelled_indeterminate_counts_once(
    patched_get_db_connection,
):
    """Zero-cost `cancelled` `indeterminate` (usage_known=FALSE) followed by a
    late `done` carrying real cost and usage must count the cost once on both
    the parent row and the attempt ledger."""
    inv = "test-zero-cancel-done-" + uuid.uuid4().hex
    attempt = await _claim(inv)
    await complete_journal_failed(
        inv,
        attempt=attempt,
        error_kind="cancelled",
        error_text="cancelled before provider usage arrived",
        state="indeterminate",
        cash_usd=Decimal("0"),
        notional_usd=Decimal("0"),
    )

    placeholder_attempts = await _fetch_attempts(patched_get_db_connection, inv, attempt)
    assert len(placeholder_attempts) == 1
    assert placeholder_attempts[0]["error_kind"] == "cancelled"
    assert placeholder_attempts[0]["usage_known"] is False
    assert Decimal(str(placeholder_attempts[0]["cash_usd"])) == Decimal("0")
    assert Decimal(str(placeholder_attempts[0]["notional_usd"])) == Decimal("0")

    await complete_journal_done(
        inv,
        attempt=attempt,
        response={"text": "ok"},
        usage={"input_tokens": 120, "output_tokens": 30, "total_tokens": 150},
        cash_usd=Decimal("0.5"),
        notional_usd=Decimal("0.7"),
    )

    row = await fetch_journal_entry(inv)
    assert row is not None
    assert row["state"] == "done"
    assert row["response"] == {"text": "ok"}
    assert Decimal(str(row["cash_usd"])) == Decimal("0.5")
    assert Decimal(str(row["notional_usd"])) == Decimal("0.7")

    attempts = await _fetch_attempts(patched_get_db_connection, inv, attempt)
    assert len(attempts) == 1
    assert attempts[0]["outcome"] == "done"
    assert attempts[0]["error_kind"] is None
    assert attempts[0]["usage_known"] is True
    assert attempts[0]["unknown_usage_calls"] == 0
    assert Decimal(str(attempts[0]["cash_usd"])) == Decimal("0.5")
    assert Decimal(str(attempts[0]["notional_usd"])) == Decimal("0.7")
    assert attempts[0]["usage"]["total_tokens"] == 150


async def test_overlapping_indeterminate_and_done_counts_cost_once(
    patched_get_db_connection,
    test_db_uri: str,
):
    """Two overlapping connections: Conn A writes a costed `indeterminate`
    without committing yet while Conn B starts `complete_journal_done` and
    waits on the parent row lock. After Conn A commits, Conn B finishes and
    the parent row counts the cost once."""
    inv = "test-overlap-done-" + uuid.uuid4().hex
    attempt = await _claim(inv)

    conn_a_wrote = asyncio.Event()
    release_conn_a = asyncio.Event()

    async def _run_conn_a() -> None:
        async with await psycopg.AsyncConnection.connect(
            test_db_uri, autocommit=False
        ) as conn_a:
            async with conn_a.transaction():
                await complete_journal_failed(
                    inv,
                    attempt=attempt,
                    error_kind="cancelled",
                    error_text="cancelled before done was confirmed",
                    state="indeterminate",
                    usage={"input_tokens": 100, "output_tokens": 20, "total_tokens": 120},
                    cash_usd=Decimal("0.5"),
                    notional_usd=Decimal("0.7"),
                    conn=conn_a,
                )
                conn_a_wrote.set()
                await asyncio.wait_for(release_conn_a.wait(), timeout=10)

    conn_b_pid_ready = asyncio.Event()
    conn_b_pid: int | None = None

    async def _run_conn_b() -> dict | None:
        nonlocal conn_b_pid
        async with await psycopg.AsyncConnection.connect(
            test_db_uri, autocommit=False
        ) as conn_b:
            conn_b_pid = conn_b.info.backend_pid
            conn_b_pid_ready.set()
            async with conn_b.transaction():
                return await complete_journal_done(
                    inv,
                    attempt=attempt,
                    response={"text": "ok"},
                    usage={"input_tokens": 100, "output_tokens": 20, "total_tokens": 120},
                    cash_usd=Decimal("0.5"),
                    notional_usd=Decimal("0.7"),
                    conn=conn_b,
                )

    task_a = asyncio.create_task(_run_conn_a())
    task_b: asyncio.Task[dict | None] | None = None
    try:
        await asyncio.wait_for(conn_a_wrote.wait(), timeout=5)

        task_b = asyncio.create_task(_run_conn_b())
        await asyncio.wait_for(conn_b_pid_ready.wait(), timeout=5)
        assert conn_b_pid is not None

        deadline = asyncio.get_running_loop().time() + 5.0
        blocked = False
        while asyncio.get_running_loop().time() < deadline:
            async with patched_get_db_connection() as obs_conn:
                async with obs_conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute(
                        """
                        SELECT wait_event_type
                        FROM pg_stat_activity
                        WHERE datname = current_database()
                          AND pid = %s
                          AND wait_event_type = 'Lock'
                        """,
                        (conn_b_pid,),
                    )
                    if await cur.fetchone() is not None:
                        blocked = True
                        break
            await asyncio.sleep(0.02)

        assert blocked, "Conn B did not block on Conn A's parent row lock"
        assert not task_b.done()

        release_conn_a.set()
        await asyncio.wait_for(task_a, timeout=5)
        done_res = await asyncio.wait_for(task_b, timeout=5)
    finally:
        release_conn_a.set()
        for t in (task_a, task_b):
            if t is not None and not t.done():
                t.cancel()
                try:
                    await t
                except BaseException:
                    pass

    assert done_res is not None
    assert done_res["state"] == "done"

    row = await fetch_journal_entry(inv)
    assert row is not None
    assert row["state"] == "done"
    assert row["response"] == {"text": "ok"}
    assert Decimal(str(row["cash_usd"])) == Decimal("0.5")
    assert Decimal(str(row["notional_usd"])) == Decimal("0.7")

    attempts = await _fetch_attempts(patched_get_db_connection, inv, attempt)
    assert len(attempts) == 1
    assert Decimal(str(attempts[0]["cash_usd"])) == Decimal("0.5")
    assert Decimal(str(attempts[0]["notional_usd"])) == Decimal("0.7")
    assert attempts[0]["usage_known"] is True
