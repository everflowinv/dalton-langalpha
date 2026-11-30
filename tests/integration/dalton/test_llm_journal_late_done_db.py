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


async def test_partial_settlement_bills_only_placeholder_call_seq(
    patched_get_db_connection,
):
    """When one attempt already has a costed `call_seq=1` and a zero-cost
    unknown-usage placeholder `call_seq=2`, a late `done` carrying real costs
    for both must only add `call_seq=2`'s delta to the parent row and upgrade
    `call_seq=2` in the attempt ledger."""
    inv = "test-partial-seq-" + uuid.uuid4().hex
    attempt = await _claim(inv)

    call1_usage = {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120}
    call2_usage = {"input_tokens": 150, "output_tokens": 50, "total_tokens": 200}

    await complete_journal_failed(
        inv,
        attempt=attempt,
        error_kind="cancelled",
        error_text="cancelled during second upstream call",
        state="indeterminate",
        usage=call1_usage,
        cash_usd=Decimal("0.3"),
        notional_usd=Decimal("0.4"),
        usage_known=False,
        unknown_usage_calls=1,
        call_records=[
            {
                "call_seq": 1,
                "outcome": "done",
                "error_kind": None,
                "usage": call1_usage,
                "cash_usd": Decimal("0.3"),
                "notional_usd": Decimal("0.4"),
                "usage_known": True,
                "unknown_usage_calls": 0,
            },
            {
                "call_seq": 2,
                "outcome": "indeterminate",
                "error_kind": "cancelled",
                "usage": {"usage_known": False, "unknown_usage_calls": 1},
                "cash_usd": Decimal("0"),
                "notional_usd": Decimal("0"),
                "usage_known": False,
                "unknown_usage_calls": 1,
            },
        ],
    )

    mid_attempts = await _fetch_attempts(patched_get_db_connection, inv, attempt)
    assert len(mid_attempts) == 2
    assert Decimal(str(mid_attempts[0]["cash_usd"])) == Decimal("0.3")
    assert mid_attempts[0]["usage_known"] is True
    assert Decimal(str(mid_attempts[1]["cash_usd"])) == Decimal("0")
    assert mid_attempts[1]["usage_known"] is False

    await complete_journal_done(
        inv,
        attempt=attempt,
        response={"text": "ok-both"},
        usage={
            "input_tokens": 250,
            "output_tokens": 70,
            "total_tokens": 320,
            "per_call_usages": [call1_usage, call2_usage],
        },
        cash_usd=Decimal("0.8"),
        notional_usd=Decimal("1.1"),
        call_records=[
            {
                "call_seq": 1,
                "outcome": "done",
                "error_kind": None,
                "usage": call1_usage,
                "cash_usd": Decimal("0.3"),
                "notional_usd": Decimal("0.4"),
                "usage_known": True,
                "unknown_usage_calls": 0,
            },
            {
                "call_seq": 2,
                "outcome": "done",
                "error_kind": None,
                "usage": call2_usage,
                "cash_usd": Decimal("0.5"),
                "notional_usd": Decimal("0.7"),
                "usage_known": True,
                "unknown_usage_calls": 0,
            },
        ],
    )

    row = await fetch_journal_entry(inv)
    assert row is not None
    assert row["state"] == "done"
    assert row["response"] == {"text": "ok-both"}
    assert Decimal(str(row["cash_usd"])) == Decimal("0.8")
    assert Decimal(str(row["notional_usd"])) == Decimal("1.1")
    assert row["usage"]["input_tokens"] == 250
    assert row["usage"]["output_tokens"] == 70
    assert row["usage"]["total_tokens"] == 320
    assert row["usage"]["usage_known"] is True
    assert row["usage"]["unknown_usage_calls"] == 0
    per_call = row["usage"]["per_call_usages"]
    assert len(per_call) == 2
    assert [int(c["total_tokens"]) for c in per_call] == [120, 200]

    attempts = await _fetch_attempts(patched_get_db_connection, inv, attempt)
    assert len(attempts) == 2
    assert attempts[0]["call_seq"] == 1
    assert Decimal(str(attempts[0]["cash_usd"])) == Decimal("0.3")
    assert Decimal(str(attempts[0]["notional_usd"])) == Decimal("0.4")
    assert attempts[0]["usage_known"] is True
    assert attempts[0]["usage"]["total_tokens"] == 120

    assert attempts[1]["call_seq"] == 2
    assert attempts[1]["outcome"] == "done"
    assert attempts[1]["error_kind"] is None
    assert Decimal(str(attempts[1]["cash_usd"])) == Decimal("0.5")
    assert Decimal(str(attempts[1]["notional_usd"])) == Decimal("0.7")
    assert attempts[1]["usage_known"] is True
    assert attempts[1]["unknown_usage_calls"] == 0
    assert attempts[1]["usage"]["total_tokens"] == 200


async def test_second_attempt_late_done_preserves_usage_without_double_merge(
    patched_get_db_connection,
):
    """On `attempt > 1` with `attempt_usage`, when a costed `indeterminate`
    already merged the 2nd attempt's cost and usage into the parent row, a late
    `done` must keep accumulated token counts and `per_call_usages` intact
    without merging the 2nd attempt a second time."""
    inv = "test-att2-usage-" + uuid.uuid4().hex
    attempt1 = await _claim(inv)
    assert attempt1 == 1

    u1 = {"input_tokens": 50, "output_tokens": 10, "total_tokens": 60}
    await complete_journal_failed(
        inv,
        attempt=attempt1,
        error_kind="timeout",
        error_text="attempt 1 timed out after tokens reported",
        state="indeterminate",
        usage=u1,
        cash_usd=Decimal("0.2"),
        notional_usd=Decimal("0.3"),
    )

    action, reclaimed = await claim_journal_invocation(
        invocation_id=inv,
        user_id=None,
        scope_ref="test:late-done",
        purpose="test",
        model_key="claude-opus-5-5",
        provider="anthropic",
        billing_type="cash",
        request_hash="h-" + inv,
        resend_indeterminate=True,
    )
    assert action == "claimed"
    attempt2 = int(reclaimed["attempt"])
    assert attempt2 == 2

    u2 = {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120}
    merged_u = {
        "input_tokens": 150,
        "output_tokens": 30,
        "total_tokens": 180,
        "per_call_usages": [u1, u2],
    }

    await complete_journal_failed(
        inv,
        attempt=attempt2,
        error_kind="cancelled",
        error_text="attempt 2 cancelled after provider usage arrived",
        state="indeterminate",
        usage=merged_u,
        attempt_usage=u2,
        cash_usd=Decimal("0.5"),
        notional_usd=Decimal("0.7"),
    )

    await complete_journal_done(
        inv,
        attempt=attempt2,
        response={"text": "ok-attempt-2"},
        usage=merged_u,
        attempt_usage=u2,
        cash_usd=Decimal("0.5"),
        notional_usd=Decimal("0.7"),
    )

    row = await fetch_journal_entry(inv)
    assert row is not None
    assert row["state"] == "done"
    assert row["attempt"] == 2
    assert row["response"] == {"text": "ok-attempt-2"}
    assert Decimal(str(row["cash_usd"])) == Decimal("0.7")
    assert Decimal(str(row["notional_usd"])) == Decimal("1.0")
    assert row["usage"]["input_tokens"] == 150
    assert row["usage"]["output_tokens"] == 30
    assert row["usage"]["total_tokens"] == 180
    per_call = row["usage"]["per_call_usages"]
    assert len(per_call) == 2
    assert [int(c["total_tokens"]) for c in per_call] == [60, 120]

    att1_rows = await _fetch_attempts(patched_get_db_connection, inv, attempt1)
    assert len(att1_rows) == 1
    assert Decimal(str(att1_rows[0]["cash_usd"])) == Decimal("0.2")
    assert Decimal(str(att1_rows[0]["notional_usd"])) == Decimal("0.3")
    assert att1_rows[0]["usage"]["total_tokens"] == 60

    att2_rows = await _fetch_attempts(patched_get_db_connection, inv, attempt2)
    assert len(att2_rows) == 1
    assert Decimal(str(att2_rows[0]["cash_usd"])) == Decimal("0.5")
    assert Decimal(str(att2_rows[0]["notional_usd"])) == Decimal("0.7")
    assert att2_rows[0]["usage_known"] is True
    assert att2_rows[0]["usage"]["total_tokens"] == 120


async def test_duplicate_indeterminate_writeback_adds_cost_once(
    patched_get_db_connection,
):
    """Executing the same costed `indeterminate` writeback twice on the current
    attempt must count the cost and usage only once on both the parent row and
    the attempt ledger."""
    inv = "test-dup-indet-" + uuid.uuid4().hex
    attempt = await _claim(inv)
    usage = {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120}

    for _ in range(2):
        res = await complete_journal_failed(
            inv,
            attempt=attempt,
            error_kind="cancelled",
            error_text="cancelled after provider usage arrived",
            state="indeterminate",
            usage=usage,
            cash_usd=Decimal("0.5"),
            notional_usd=Decimal("0.7"),
        )
        assert res is not None
        assert res["state"] == "indeterminate"

    row = await fetch_journal_entry(inv)
    assert row is not None
    assert row["state"] == "indeterminate"
    assert Decimal(str(row["cash_usd"])) == Decimal("0.5")
    assert Decimal(str(row["notional_usd"])) == Decimal("0.7")
    assert row["usage"]["input_tokens"] == 100
    assert row["usage"]["output_tokens"] == 20
    assert row["usage"]["total_tokens"] == 120

    attempts = await _fetch_attempts(patched_get_db_connection, inv, attempt)
    assert len(attempts) == 1
    assert Decimal(str(attempts[0]["cash_usd"])) == Decimal("0.5")
    assert Decimal(str(attempts[0]["notional_usd"])) == Decimal("0.7")
    assert attempts[0]["usage_known"] is True


async def test_overlapping_stale_attempt_writebacks_after_takeover_count_cost_once(
    patched_get_db_connection,
    test_db_uri: str,
):
    """After a newer attempt takes over the parent row (`attempt=2`), two
    concurrent connections writing back the superseded `attempt=1` (`indeterminate`
    and `done`) must still serialize on the parent row lock (`WHERE invocation_id`)
    so the late attempt's cost and usage fold into the parent row exactly once
    without clobbering `attempt=2`'s state or response."""
    inv = "test-stale-overlap-" + uuid.uuid4().hex
    attempt1 = await _claim(inv)
    assert attempt1 == 1

    # Age attempt 1 past stale_after_s and reclaim as attempt 2 (inserts crash
    # placeholder for attempt 1 and bumps parent to attempt 2 pending).
    async with patched_get_db_connection() as setup_conn:
        async with setup_conn.transaction():
            await setup_conn.execute(
                """
                UPDATE dalton_llm_journal
                SET claimed_at = NOW() - INTERVAL '1 hour'
                WHERE invocation_id = %s
                """,
                (inv,),
            )

    action, reclaimed = await claim_journal_invocation(
        invocation_id=inv,
        user_id=None,
        scope_ref="test:late-done",
        purpose="test",
        model_key="claude-opus-5-5",
        provider="anthropic",
        billing_type="cash",
        request_hash="h-" + inv,
        stale_after_s=1,
        resend_indeterminate=True,
    )
    assert action == "claimed"
    assert int(reclaimed["attempt"]) == 2
    assert reclaimed["state"] == "pending"

    usage_a1 = {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120}
    conn_a_wrote = asyncio.Event()
    release_conn_a = asyncio.Event()

    async def _run_conn_a() -> dict | None:
        async with await psycopg.AsyncConnection.connect(
            test_db_uri, autocommit=False
        ) as conn_a:
            async with conn_a.transaction():
                res = await complete_journal_failed(
                    inv,
                    attempt=attempt1,
                    error_kind="cancelled",
                    error_text="stale attempt 1 cancelled",
                    state="indeterminate",
                    usage=usage_a1,
                    cash_usd=Decimal("0.5"),
                    notional_usd=Decimal("0.7"),
                    conn=conn_a,
                )
                conn_a_wrote.set()
                await asyncio.wait_for(release_conn_a.wait(), timeout=10)
                return res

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
                    attempt=attempt1,
                    response={"text": "stale-attempt-1"},
                    usage=usage_a1,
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

        assert blocked, "Conn B did not block on Conn A's parent row lock after takeover"
        assert not task_b.done()

        release_conn_a.set()
        res_a = await asyncio.wait_for(task_a, timeout=5)
        res_b = await asyncio.wait_for(task_b, timeout=5)
    finally:
        release_conn_a.set()
        for t in (task_a, task_b):
            if t is not None and not t.done():
                t.cancel()
                try:
                    await t
                except BaseException:
                    pass

    # Neither stale writeback may claim ownership of attempt 2's parent row.
    assert res_a is None
    assert res_b is None

    row = await fetch_journal_entry(inv)
    assert row is not None
    assert row["attempt"] == 2
    assert row["state"] == "pending"
    assert row["response"] is None
    assert Decimal(str(row["cash_usd"])) == Decimal("0.5")
    assert Decimal(str(row["notional_usd"])) == Decimal("0.7")
    assert row["usage"]["input_tokens"] == 100
    assert row["usage"]["output_tokens"] == 20
    assert row["usage"]["total_tokens"] == 120
    assert len(row["usage"]["per_call_usages"]) == 1

    attempts = await _fetch_attempts(patched_get_db_connection, inv, attempt1)
    assert len(attempts) == 1
    assert Decimal(str(attempts[0]["cash_usd"])) == Decimal("0.5")
    assert Decimal(str(attempts[0]["notional_usd"])) == Decimal("0.7")
    assert attempts[0]["usage_known"] is True
    assert attempts[0]["usage"]["total_tokens"] == 120


async def test_zero_cost_partial_token_placeholder_repeat_and_upgrade_counts_delta_once(
    patched_get_db_connection,
):
    """Trigger 1 (r6): repeating a zero-cost `usage_known=False` `indeterminate`
    carrying partial tokens on `attempt=2` must not double-count tokens or append
    duplicate `per_call_usages`; upgrading it later must add only the token delta
    (`new - old`) and keep parent and detail rows consistent."""
    inv = "test-partial-tok-placeholder-" + uuid.uuid4().hex
    attempt1 = await _claim(inv)
    assert attempt1 == 1

    u1 = {"input_tokens": 50, "output_tokens": 10, "total_tokens": 60}
    await complete_journal_failed(
        inv,
        attempt=attempt1,
        error_kind="timeout",
        error_text="attempt 1 timed out after tokens reported",
        state="indeterminate",
        usage=u1,
        cash_usd=Decimal("0.2"),
        notional_usd=Decimal("0.3"),
    )

    action, reclaimed = await claim_journal_invocation(
        invocation_id=inv,
        user_id=None,
        scope_ref="test:late-done",
        purpose="test",
        model_key="claude-opus-5-5",
        provider="anthropic",
        billing_type="cash",
        request_hash="h-" + inv,
        resend_indeterminate=True,
    )
    assert action == "claimed"
    attempt2 = int(reclaimed["attempt"])
    assert attempt2 == 2

    partial_u2 = {"total_tokens": 10}
    for _ in range(2):
        res = await complete_journal_failed(
            inv,
            attempt=attempt2,
            error_kind="cancelled",
            error_text="attempt 2 cancelled with partial tokens and zero cost",
            state="indeterminate",
            usage={
                "input_tokens": 50,
                "output_tokens": 10,
                "total_tokens": 70,
                "usage_known": False,
                "unknown_usage_calls": 1,
            },
            attempt_usage=partial_u2,
            cash_usd=Decimal("0"),
            notional_usd=Decimal("0"),
            usage_known=False,
            unknown_usage_calls=1,
        )
        assert res is not None
        assert res["state"] == "indeterminate"

    mid_row = await fetch_journal_entry(inv)
    assert mid_row is not None
    assert Decimal(str(mid_row["cash_usd"])) == Decimal("0.2")
    assert Decimal(str(mid_row["notional_usd"])) == Decimal("0.3")
    assert mid_row["usage"]["input_tokens"] == 50
    assert mid_row["usage"]["output_tokens"] == 10
    assert mid_row["usage"]["total_tokens"] == 70
    assert mid_row["usage"]["usage_known"] is False
    assert mid_row["usage"]["unknown_usage_calls"] == 1
    mid_per_call = mid_row["usage"]["per_call_usages"]
    assert len(mid_per_call) == 2
    assert [int(c["total_tokens"]) for c in mid_per_call] == [60, 10]

    mid_att2 = await _fetch_attempts(patched_get_db_connection, inv, attempt2)
    assert len(mid_att2) == 1
    assert Decimal(str(mid_att2[0]["cash_usd"])) == Decimal("0")
    assert Decimal(str(mid_att2[0]["notional_usd"])) == Decimal("0")
    assert mid_att2[0]["usage_known"] is False
    assert mid_att2[0]["unknown_usage_calls"] == 1
    assert mid_att2[0]["usage"]["total_tokens"] == 10

    # Now upgrade the partial-token placeholder with final cost and tokens.
    final_u2 = {"input_tokens": 10, "output_tokens": 15, "total_tokens": 25}
    done_res = await complete_journal_done(
        inv,
        attempt=attempt2,
        response={"text": "ok-upgraded"},
        usage={
            "input_tokens": 60,
            "output_tokens": 25,
            "total_tokens": 85,
            "per_call_usages": [u1, final_u2],
        },
        attempt_usage=final_u2,
        cash_usd=Decimal("0.4"),
        notional_usd=Decimal("0.6"),
    )
    assert done_res is not None
    assert done_res["state"] == "done"

    row = await fetch_journal_entry(inv)
    assert row is not None
    assert row["state"] == "done"
    assert Decimal(str(row["cash_usd"])) == Decimal("0.6")
    assert Decimal(str(row["notional_usd"])) == Decimal("0.9")
    assert row["usage"]["input_tokens"] == 60
    assert row["usage"]["output_tokens"] == 25
    assert row["usage"]["total_tokens"] == 85
    assert row["usage"]["usage_known"] is True
    assert row["usage"]["unknown_usage_calls"] == 0
    per_call = row["usage"]["per_call_usages"]
    assert len(per_call) == 2
    assert [int(c["total_tokens"]) for c in per_call] == [60, 25]

    att1_rows = await _fetch_attempts(patched_get_db_connection, inv, attempt1)
    att2_rows = await _fetch_attempts(patched_get_db_connection, inv, attempt2)
    assert len(att1_rows) == 1 and len(att2_rows) == 1
    all_details = att1_rows + att2_rows
    assert sum(Decimal(str(r["cash_usd"])) for r in all_details) == Decimal(str(row["cash_usd"]))
    assert sum(Decimal(str(r["notional_usd"])) for r in all_details) == Decimal(str(row["notional_usd"]))
    assert sum(int(r["usage"]["total_tokens"]) for r in all_details) == row["usage"]["total_tokens"]
    assert all(r["usage_known"] is True and r["unknown_usage_calls"] == 0 for r in all_details)


async def test_first_writeback_with_call_records_uses_records_over_default_outer_args(
    patched_get_db_connection,
):
    """Trigger 2 (r6): on the first writeback when `call_records` carries real
    cost and tokens while outer `cash_usd`/`notional_usd`/`usage` use defaults,
    both `complete_journal_done` and `complete_journal_failed` must derive parent
    costs, tokens, `per_call_usages`, and unknown-usage flags from `call_records`."""
    u1 = {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120}
    u2 = {"input_tokens": 150, "output_tokens": 50, "total_tokens": 200}

    # Case A: first writeback is `complete_journal_done` with outer defaults
    inv_done = "test-records-default-done-" + uuid.uuid4().hex
    att_done = await _claim(inv_done)
    await complete_journal_done(
        inv_done,
        attempt=att_done,
        response={"text": "ok-from-records"},
        call_records=[
            {
                "call_seq": 1,
                "outcome": "done",
                "usage": u1,
                "cash_usd": Decimal("0.3"),
                "notional_usd": Decimal("0.4"),
                "usage_known": True,
                "unknown_usage_calls": 0,
            },
            {
                "call_seq": 2,
                "outcome": "done",
                "usage": u2,
                "cash_usd": Decimal("0.5"),
                "notional_usd": Decimal("0.7"),
                "usage_known": True,
                "unknown_usage_calls": 0,
            },
        ],
    )

    done_row = await fetch_journal_entry(inv_done)
    assert done_row is not None
    assert done_row["state"] == "done"
    assert Decimal(str(done_row["cash_usd"])) == Decimal("0.8")
    assert Decimal(str(done_row["notional_usd"])) == Decimal("1.1")
    assert done_row["usage"]["input_tokens"] == 250
    assert done_row["usage"]["output_tokens"] == 70
    assert done_row["usage"]["total_tokens"] == 320
    assert done_row["usage"]["usage_known"] is True
    assert done_row["usage"]["unknown_usage_calls"] == 0
    done_per_call = done_row["usage"]["per_call_usages"]
    assert len(done_per_call) == 2
    assert [int(c["total_tokens"]) for c in done_per_call] == [120, 200]

    done_details = await _fetch_attempts(patched_get_db_connection, inv_done, att_done)
    assert len(done_details) == 2
    assert sum(Decimal(str(r["cash_usd"])) for r in done_details) == Decimal(str(done_row["cash_usd"]))
    assert sum(Decimal(str(r["notional_usd"])) for r in done_details) == Decimal(str(done_row["notional_usd"]))
    assert sum(int(r["usage"]["total_tokens"]) for r in done_details) == done_row["usage"]["total_tokens"]

    # Case B: first writeback is `complete_journal_failed(..., state='indeterminate')`
    # with outer defaults and mixed settled + unknown placeholder call_records
    inv_fail = "test-records-default-fail-" + uuid.uuid4().hex
    att_fail = await _claim(inv_fail)
    mixed_records = [
        {
            "call_seq": 1,
            "outcome": "done",
            "usage": u1,
            "cash_usd": Decimal("0.3"),
            "notional_usd": Decimal("0.4"),
            "usage_known": True,
            "unknown_usage_calls": 0,
        },
        {
            "call_seq": 2,
            "outcome": "indeterminate",
            "error_kind": "timeout",
            "usage": {"usage_known": False, "unknown_usage_calls": 1},
            "cash_usd": Decimal("0"),
            "notional_usd": Decimal("0"),
            "usage_known": False,
            "unknown_usage_calls": 1,
        },
    ]
    for _ in range(2):
        await complete_journal_failed(
            inv_fail,
            attempt=att_fail,
            error_kind="timeout",
            error_text="second call timed out",
            state="indeterminate",
            call_records=mixed_records,
        )

    fail_row = await fetch_journal_entry(inv_fail)
    assert fail_row is not None
    assert fail_row["state"] == "indeterminate"
    assert Decimal(str(fail_row["cash_usd"])) == Decimal("0.3")
    assert Decimal(str(fail_row["notional_usd"])) == Decimal("0.4")
    assert fail_row["usage"]["input_tokens"] == 100
    assert fail_row["usage"]["output_tokens"] == 20
    assert fail_row["usage"]["total_tokens"] == 120
    assert fail_row["usage"]["usage_known"] is False
    assert fail_row["usage"]["unknown_usage_calls"] == 1
    fail_per_call = fail_row["usage"]["per_call_usages"]
    assert len(fail_per_call) == 1
    assert [int(c["total_tokens"]) for c in fail_per_call] == [120]

    fail_details = await _fetch_attempts(patched_get_db_connection, inv_fail, att_fail)
    assert len(fail_details) == 2
    assert sum(Decimal(str(r["cash_usd"])) for r in fail_details) == Decimal(str(fail_row["cash_usd"]))
    assert sum(Decimal(str(r["notional_usd"])) for r in fail_details) == Decimal(str(fail_row["notional_usd"]))
    assert sum(int(r["unknown_usage_calls"]) for r in fail_details) == fail_row["usage"]["unknown_usage_calls"]


async def test_partial_settlement_refreshes_parent_unknown_usage_flags_after_placeholder_upgrade(
    patched_get_db_connection,
):
    """Trigger 3 (r6): when the initial `indeterminate` stamps
    `usage_known=False` and `unknown_usage_calls=1` onto the parent row alongside
    a placeholder `call_seq=2`, a subsequent `done` that settles `call_seq=2` must
    recompute parent unknown-usage flags from the settled detail rows so cached
    replays do not carry stale unknown-usage markers."""
    inv = "test-refresh-unknown-flags-" + uuid.uuid4().hex
    attempt = await _claim(inv)

    call1_usage = {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120}
    call2_usage = {"input_tokens": 150, "output_tokens": 50, "total_tokens": 200}

    await complete_journal_failed(
        inv,
        attempt=attempt,
        error_kind="cancelled",
        error_text="cancelled during second upstream call",
        state="indeterminate",
        usage={**call1_usage, "usage_known": False, "unknown_usage_calls": 1},
        cash_usd=Decimal("0.3"),
        notional_usd=Decimal("0.4"),
        usage_known=False,
        unknown_usage_calls=1,
        call_records=[
            {
                "call_seq": 1,
                "outcome": "done",
                "error_kind": None,
                "usage": call1_usage,
                "cash_usd": Decimal("0.3"),
                "notional_usd": Decimal("0.4"),
                "usage_known": True,
                "unknown_usage_calls": 0,
            },
            {
                "call_seq": 2,
                "outcome": "indeterminate",
                "error_kind": "cancelled",
                "usage": {"usage_known": False, "unknown_usage_calls": 1},
                "cash_usd": Decimal("0"),
                "notional_usd": Decimal("0"),
                "usage_known": False,
                "unknown_usage_calls": 1,
            },
        ],
    )

    mid_row = await fetch_journal_entry(inv)
    assert mid_row is not None
    assert mid_row["state"] == "indeterminate"
    assert mid_row["usage"]["usage_known"] is False
    assert mid_row["usage"]["unknown_usage_calls"] == 1
    assert Decimal(str(mid_row["cash_usd"])) == Decimal("0.3")
    assert Decimal(str(mid_row["notional_usd"])) == Decimal("0.4")
    assert mid_row["usage"]["total_tokens"] == 120
    assert len(mid_row["usage"]["per_call_usages"]) == 1

    await complete_journal_done(
        inv,
        attempt=attempt,
        response={"text": "ok-cleared"},
        usage={
            "input_tokens": 250,
            "output_tokens": 70,
            "total_tokens": 320,
            "per_call_usages": [call1_usage, call2_usage],
        },
        cash_usd=Decimal("0.8"),
        notional_usd=Decimal("1.1"),
        call_records=[
            {
                "call_seq": 1,
                "outcome": "done",
                "error_kind": None,
                "usage": call1_usage,
                "cash_usd": Decimal("0.3"),
                "notional_usd": Decimal("0.4"),
                "usage_known": True,
                "unknown_usage_calls": 0,
            },
            {
                "call_seq": 2,
                "outcome": "done",
                "error_kind": None,
                "usage": call2_usage,
                "cash_usd": Decimal("0.5"),
                "notional_usd": Decimal("0.7"),
                "usage_known": True,
                "unknown_usage_calls": 0,
            },
        ],
    )

    row = await fetch_journal_entry(inv)
    assert row is not None
    assert row["state"] == "done"
    assert row["response"] == {"text": "ok-cleared"}
    assert Decimal(str(row["cash_usd"])) == Decimal("0.8")
    assert Decimal(str(row["notional_usd"])) == Decimal("1.1")
    assert row["usage"]["input_tokens"] == 250
    assert row["usage"]["output_tokens"] == 70
    assert row["usage"]["total_tokens"] == 320
    assert row["usage"]["usage_known"] is True
    assert row["usage"]["unknown_usage_calls"] == 0
    per_call = row["usage"]["per_call_usages"]
    assert len(per_call) == 2
    assert [int(c["total_tokens"]) for c in per_call] == [120, 200]

    details = await _fetch_attempts(patched_get_db_connection, inv, attempt)
    assert len(details) == 2
    assert sum(Decimal(str(r["cash_usd"])) for r in details) == Decimal(str(row["cash_usd"]))
    assert sum(Decimal(str(r["notional_usd"])) for r in details) == Decimal(str(row["notional_usd"]))
    assert sum(int(r["usage"]["total_tokens"]) for r in details) == row["usage"]["total_tokens"]
    assert all(r["usage_known"] is True and r["unknown_usage_calls"] == 0 for r in details)
