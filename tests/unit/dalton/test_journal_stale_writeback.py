"""R6: journal writeback may not clobber a newer attempt's row.

A stale worker (its pending claim was declared stale, another worker re-claimed
with `attempt + 1`) that returns after the newer attempt wrote the row must find
no matching row: `complete_journal_done` / `complete_journal_failed` match on
`invocation_id AND attempt AND state IN ('pending', 'indeterminate')`, log a warning, and return
None — never overwriting the newer attempt's state, response, or costs.

These tests run the REAL writeback functions against an in-memory single-row
store whose cursor applies the UPDATE's WHERE clause the way Postgres would;
they also pin the executed SQL text and parameter tuples. The SQL semantics
against a real Postgres still need a live check (lead, temp database).
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from decimal import Decimal

from datetime import datetime, timezone
from typing import Any
from unittest.mock import create_autospec

import psycopg
import pytest

from src.dalton.database import llm_journal as journal_mod


class _FakeRow:
    """One `dalton_llm_journal` row plus every (sql, params) the cursor ran."""

    def __init__(self, row: dict[str, Any]) -> None:
        self.row = row
        self.executed: list[tuple[str, tuple[Any, ...]]] = []


class _FakeCursor:
    def __init__(self, store: _FakeRow) -> None:
        self._store = store
        self._result: dict[str, Any] | None = None

    async def __aenter__(self) -> "_FakeCursor":
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    async def execute(self, sql: str, params: tuple = ()) -> None:
        store = self._store
        self._result = None
        store.executed.append((sql, tuple(params)))
        row = store.row
        text = " ".join(sql.split()).upper()
        if "SET STATE = 'DONE'" in text or ("SET STATE = %S" in text and "UPDATE" in text):
            # Both writebacks end their WHERE with (..., invocation_id, attempt);
            # evaluate it exactly as Postgres would before applying the SET.
            assert "AND ATTEMPT = %S AND STATE IN ('PENDING', 'INDETERMINATE')" in text, text
            matched = (
                row is not None
                and row.get("invocation_id") == params[-2]
                and int(row.get("attempt") or 1) == int(params[-1])
                and str(row.get("state") or "") in ("pending", "indeterminate")
            )
            if matched:
                if "SET STATE = 'DONE'" in text:
                    row.update(
                        state="done",
                        completed_at=datetime.now(timezone.utc),
                        response=params[0],
                        usage=params[1],
                        cash_usd=params[2],
                        notional_usd=params[3],
                    )
                else:
                    # complete_journal_failed params:
                    # (state, error_kind, error_text, cash, notional, inv, attempt)
                    row.update(
                        state=params[0],
                        completed_at=datetime.now(timezone.utc),
                        error_kind=params[1],
                        error_text=params[2],
                    )
                self._result = dict(row)

    async def fetchone(self) -> dict[str, Any] | None:
        return self._result

    async def fetchall(self) -> list[dict[str, Any]]:
        return []


class _FakeConn:
    def __init__(self, store: _FakeRow) -> None:
        self._store = store

    def cursor(self, **kwargs: Any) -> _FakeCursor:
        return _FakeCursor(self._store)

    @asynccontextmanager
    async def transaction(self):
        yield None


def _pending_row(invocation_id: str, attempt: int) -> dict[str, Any]:
    return {
        "invocation_id": invocation_id,
        "user_id": "u1",
        "scope_ref": "turn:1",
        "purpose": "unit.test",
        "model_key": "m1",
        "provider": "p1",
        "billing_type": "oauth",
        "request_hash": "hash-1",
        "state": "pending",
        "attempt": attempt,
        "claimed_at": datetime.now(timezone.utc),
    }


# ------------------- stale writeback is refused, newer attempt untouched


@pytest.mark.asyncio
async def test_stale_failed_after_newer_attempt_done_is_refused(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A (attempt=1) declared stale; B re-claims (attempt=2) and writes done;
    A's late `failed` must not overwrite B's done row."""
    row = _pending_row("inv-stale-1", 2)
    row["state"] = "done"
    row["response"] = {"kind": "json", "data": {"answer": 42}, "text": "{}"}
    store = _FakeRow(row)
    conn = _FakeConn(store)

    with caplog.at_level("WARNING", logger=journal_mod.logger.name):
        res = await journal_mod.complete_journal_failed(
            "inv-stale-1",
            attempt=1,
            error_kind="timeout",
            error_text="late failure from the stale worker",
            state="failed",
            conn=conn,
        )

    assert res is None
    assert row["state"] == "done"
    assert row["response"] == {"kind": "json", "data": {"answer": 42}, "text": "{}"}
    warnings = [r for r in caplog.records if "complete_journal_failed refused" in r.message]
    assert len(warnings) == 1
    assert "inv-stale-1" in warnings[0].message and "attempt=1" in warnings[0].message
    sql, params = store.executed[-1]
    assert "AND attempt = %s" in sql and "state IN ('pending', 'indeterminate')" in sql
    assert params[-2] == "inv-stale-1" and params[-1] == 1


@pytest.mark.asyncio
async def test_stale_done_while_newer_attempt_in_flight_is_refused() -> None:
    """B re-claimed (attempt=2, still pending, mid-send); A's late `done` must
    not swap the row's state or response under B's running attempt."""
    row = _pending_row("inv-stale-2", 2)
    store = _FakeRow(row)
    conn = _FakeConn(store)

    res = await journal_mod.complete_journal_done(
        "inv-stale-2",
        attempt=1,
        response={"kind": "json", "data": {"stale": True}, "text": "{}"},
        usage={"total_tokens": 1},
        conn=conn,
    )

    assert res is None
    assert row["state"] == "pending" and row["attempt"] == 2
    assert "response" not in row  # A's payload never landed
    sql, _params = store.executed[-1]
    assert "AND attempt = %s" in sql and "state IN ('pending', 'indeterminate')" in sql


@pytest.mark.asyncio
async def test_a_long_call_past_the_stale_window_still_settles_its_own_row() -> None:
    """A's row was stale-marked `indeterminate` (attempt unchanged) while A
    was still legitimately running (a review timeout past the 900 s stale
    window), and nobody re-claimed it. A's late `done` settles its own row:
    otherwise its result could never be replayed and a cash model's cost
    would be lost from the ledger the budget sums."""
    row = _pending_row("inv-stale-3", 1)
    row["state"] = "indeterminate"
    row["error_kind"] = "crash"
    store = _FakeRow(row)
    conn = _FakeConn(store)

    res = await journal_mod.complete_journal_done(
        "inv-stale-3",
        attempt=1,
        response={"kind": "json", "data": {"late": True}, "text": "{}"},
        usage={},
        cash_usd=Decimal("0.42"),
        conn=conn,
    )

    assert res is not None
    assert row["state"] == "done" and row["cash_usd"] == Decimal("0.42")


@pytest.mark.asyncio
async def test_a_stale_marked_row_taken_over_refuses_the_old_attempt() -> None:
    """Once another worker re-claimed the stale row (attempt bumped), the
    old attempt's late writeback is shut out even though the row is not done."""
    row = _pending_row("inv-stale-4", 2)
    row["state"] = "indeterminate"
    store = _FakeRow(row)
    conn = _FakeConn(store)

    res = await journal_mod.complete_journal_done(
        "inv-stale-4",
        attempt=1,
        response={"kind": "json", "data": {"late": True}, "text": "{}"},
        usage={},
        conn=conn,
    )

    assert res is None
    assert row["state"] == "indeterminate" and row["attempt"] == 2


# ------------------- the owning attempt's writeback still applies


@pytest.mark.asyncio
async def test_own_attempt_done_writeback_applies() -> None:
    row = _pending_row("inv-ok-1", 1)
    store = _FakeRow(row)
    conn = _FakeConn(store)

    res = await journal_mod.complete_journal_done(
        "inv-ok-1",
        attempt=1,
        response={"kind": "json", "data": {"answer": 7}, "text": "{}"},
        usage={"total_tokens": 9},
        conn=conn,
    )

    assert res is not None and res["state"] == "done"
    assert row["state"] == "done" and row["attempt"] == 1
    assert row["response"] == '{"kind": "json", "data": {"answer": 7}, "text": "{}"}'


@pytest.mark.asyncio
async def test_own_attempt_failed_writeback_applies_including_indeterminate() -> None:
    """`failed` and `indeterminate` are both pending→X transitions written by
    the attempt that owns the pending claim, so both must match the guard."""
    row = _pending_row("inv-ok-2", 3)
    store = _FakeRow(row)
    conn = _FakeConn(store)

    res = await journal_mod.complete_journal_failed(
        "inv-ok-2",
        attempt=3,
        error_kind="post_call_error",
        error_text="boom after the provider answered",
        state="indeterminate",
        conn=conn,
    )

    assert res is not None and res["state"] == "indeterminate"
    assert row["state"] == "indeterminate" and row["error_kind"] == "post_call_error"


# ------------------- dalton_complete threads the claimed attempt through


def _patch_complete_for_attempt(
    monkeypatch: pytest.MonkeyPatch,
    *,
    claim_answer: tuple[str, dict[str, Any]],
    done: Any,
    failed: Any,
) -> None:
    import src.dalton.llm.complete as complete_mod

    monkeypatch.setattr(
        complete_mod,
        "inspect_journal_state",
        create_autospec(complete_mod.inspect_journal_state, return_value=("proceed", None)),
    )
    monkeypatch.setattr(
        complete_mod,
        "_check_cash_budget_admission",
        create_autospec(
            complete_mod._check_cash_budget_admission, return_value=(True, None, None)
        ),
    )
    monkeypatch.setattr(
        complete_mod,
        "claim_journal_invocation",
        create_autospec(complete_mod.claim_journal_invocation, return_value=claim_answer),
    )
    monkeypatch.setattr(complete_mod, "complete_journal_done", done)
    monkeypatch.setattr(complete_mod, "complete_journal_failed", failed)
    monkeypatch.setattr(
        complete_mod,
        "record_provider_event",
        create_autospec(complete_mod.record_provider_event, return_value=None),
    )


@pytest.mark.asyncio
async def test_dalton_complete_passes_claimed_attempt_to_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.server.services.llm.service import LLMService

    import src.dalton.llm.complete as complete_mod

    service = create_autospec(LLMService, instance=True)
    service.complete.return_value = ("ok", {"total_tokens": 5})
    done = create_autospec(
        complete_mod.complete_journal_done, return_value={"state": "done"}
    )
    failed = create_autospec(complete_mod.complete_journal_failed, return_value=None)
    _patch_complete_for_attempt(
        monkeypatch, claim_answer=("claimed", {"attempt": 3}), done=done, failed=failed
    )

    from src.dalton.llm.complete import dalton_complete

    res = await dalton_complete(
        service, user_id="u1", user_prompt="p", request_model="gemini-3-flash-oauth"
    )
    assert res.ok
    done.assert_awaited_once()
    assert done.call_args.kwargs["attempt"] == 3
    failed.assert_not_awaited()


@pytest.mark.asyncio
async def test_dalton_complete_passes_claimed_attempt_to_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.server.services.llm.service import LLMService

    import src.dalton.llm.complete as complete_mod

    service = create_autospec(LLMService, instance=True)
    service.complete.side_effect = TimeoutError("upstream timeout")
    done = create_autospec(complete_mod.complete_journal_done, return_value=None)
    failed = create_autospec(
        complete_mod.complete_journal_failed, return_value={"state": "failed"}
    )
    _patch_complete_for_attempt(
        monkeypatch, claim_answer=("claimed", {"attempt": 2}), done=done, failed=failed
    )

    from src.dalton.llm.complete import dalton_complete

    res = await dalton_complete(
        service, user_id="u1", user_prompt="p", request_model="gemini-3-flash-oauth"
    )
    assert not res.ok
    failed.assert_awaited_once()
    assert failed.call_args.kwargs["attempt"] == 2
    done.assert_not_awaited()


@pytest.mark.asyncio
async def test_done_locks_parent_then_checks_attempts_in_transaction() -> None:
    """`complete_journal_done` runs in a transaction/savepoint, locks the
    parent row by `invocation_id` with `FOR UPDATE` first, reads existing
    attempt detail rows from `dalton_llm_journal_attempts` in the next
    statement, and branches both parent billing/usage and attempt insertion
    from that single per-call_seq decision."""
    for existing_rows, expect_cost_added in (
        (
            [
                {
                    "attempt": 2,
                    "call_seq": 1,
                    "cash_usd": Decimal("0.5"),
                    "notional_usd": Decimal("0.7"),
                    "usage_known": True,
                    "unknown_usage_calls": 0,
                    "usage": {"total_tokens": 10},
                }
            ],
            False,
        ),
        ([], True),
    ):
        executed: list[tuple[str, tuple[Any, ...]]] = []
        tx_entered = 0
        cur = create_autospec(psycopg.AsyncCursor, instance=True)
        cur.__aenter__.return_value = cur
        cur.__aexit__.return_value = None

        async def _exec(sql: str, params: tuple[Any, ...] = ()) -> None:
            executed.append((sql, tuple(params)))

        cur.execute.side_effect = _exec
        cur.fetchone.side_effect = [
            {"state": "indeterminate"},
            {"invocation_id": "inv-lock-1", "state": "done", "attempt": 2},
        ]
        cur.fetchall.return_value = existing_rows

        @asynccontextmanager
        async def _tx():
            nonlocal tx_entered
            tx_entered += 1
            yield None

        conn = create_autospec(psycopg.AsyncConnection, instance=True)
        conn.cursor.return_value = cur
        conn.transaction.side_effect = _tx

        res = await journal_mod.complete_journal_done(
            "inv-lock-1",
            attempt=2,
            response={"text": "ok"},
            usage={"total_tokens": 10},
            attempt_usage={"total_tokens": 10},
            cash_usd=Decimal("0.5"),
            notional_usd=Decimal("0.7"),
            conn=conn,
        )
        assert res is not None and res["state"] == "done"
        assert tx_entered == 1
        assert len(executed) == 3

        lock_sql, lock_params = executed[0]
        assert "FROM dalton_llm_journal" in lock_sql
        assert "WHERE invocation_id = %s" in lock_sql
        assert "AND attempt = %s" not in lock_sql
        assert "FOR UPDATE" in lock_sql
        assert lock_params == ("inv-lock-1",)

        check_sql, check_params = executed[1]
        assert "SELECT attempt, call_seq, cash_usd, notional_usd, usage_known, unknown_usage_calls, usage" in check_sql
        assert "FROM dalton_llm_journal_attempts" in check_sql
        assert "WHERE invocation_id = %s" in check_sql
        assert check_params == ("inv-lock-1",)

        upd_sql, _upd_params = executed[2]
        assert "WHERE invocation_id = %s AND attempt = %s" in upd_sql
        if expect_cost_added:
            assert "cash_usd = COALESCE(cash_usd, 0) + %s" in upd_sql
            assert "usage = " in upd_sql
            assert "INSERT INTO dalton_llm_journal_attempts" in upd_sql
            assert "error_kind = 'crash'" not in upd_sql
            assert "dalton_llm_journal_attempts.usage_known = FALSE" in upd_sql
        else:
            assert "cash_usd" not in upd_sql
            assert "notional_usd" not in upd_sql
            assert "usage" not in upd_sql
            assert "INSERT INTO dalton_llm_journal_attempts" not in upd_sql


@pytest.mark.asyncio
async def test_failed_indeterminate_locks_parent_in_transaction() -> None:
    """`complete_journal_failed(..., state='indeterminate')` locks the parent
    row by `invocation_id` first inside a transaction/savepoint, reads existing
    detail rows, and skips parent cost/usage addition when already settled."""
    for existing_rows, expect_cost_added in (
        ([], True),
        (
            [
                {
                    "attempt": 1,
                    "call_seq": 1,
                    "cash_usd": Decimal("0.5"),
                    "notional_usd": Decimal("0.7"),
                    "usage_known": True,
                    "unknown_usage_calls": 0,
                    "usage": {"total_tokens": 10},
                }
            ],
            False,
        ),
    ):
        executed: list[tuple[str, tuple[Any, ...]]] = []
        tx_entered = 0
        cur = create_autospec(psycopg.AsyncCursor, instance=True)
        cur.__aenter__.return_value = cur
        cur.__aexit__.return_value = None

        async def _exec(sql: str, params: tuple[Any, ...] = ()) -> None:
            executed.append((sql, tuple(params)))

        cur.execute.side_effect = _exec
        cur.fetchone.side_effect = [
            {"state": "pending"},
            {"invocation_id": "inv-lock-2", "state": "indeterminate", "attempt": 1},
        ]
        cur.fetchall.return_value = existing_rows

        @asynccontextmanager
        async def _tx():
            nonlocal tx_entered
            tx_entered += 1
            yield None

        conn = create_autospec(psycopg.AsyncConnection, instance=True)
        conn.cursor.return_value = cur
        conn.transaction.side_effect = _tx

        res = await journal_mod.complete_journal_failed(
            "inv-lock-2",
            attempt=1,
            error_kind="cancelled",
            error_text="cancelled",
            state="indeterminate",
            usage={"total_tokens": 10},
            cash_usd=Decimal("0.5"),
            notional_usd=Decimal("0.7"),
            conn=conn,
        )
        assert res is not None and res["state"] == "indeterminate"
        assert tx_entered == 1
        assert len(executed) == 3

        lock_sql, lock_params = executed[0]
        assert "FROM dalton_llm_journal" in lock_sql
        assert "WHERE invocation_id = %s" in lock_sql
        assert "AND attempt = %s" not in lock_sql
        assert "FOR UPDATE" in lock_sql
        assert lock_params == ("inv-lock-2",)

        check_sql, check_params = executed[1]
        assert "SELECT attempt, call_seq, cash_usd, notional_usd, usage_known, unknown_usage_calls, usage" in check_sql
        assert "FROM dalton_llm_journal_attempts" in check_sql
        assert check_params == ("inv-lock-2",)

        upd_sql, _ = executed[2]
        assert "UPDATE dalton_llm_journal" in upd_sql
        assert "WHERE invocation_id = %s AND attempt = %s" in upd_sql
        assert "error_kind = 'crash'" not in upd_sql
        if expect_cost_added:
            assert "cash_usd = COALESCE(cash_usd, 0) + COALESCE(%s, 0)" in upd_sql
            assert "INSERT INTO dalton_llm_journal_attempts" in upd_sql
        else:
            assert "cash_usd" not in upd_sql
            assert "notional_usd" not in upd_sql
            assert "usage" not in upd_sql
            assert "INSERT INTO dalton_llm_journal_attempts" not in upd_sql


@pytest.mark.asyncio
async def test_done_partial_settlement_adds_only_unsettled_call_seq_delta() -> None:
    """When `call_seq=1` is already settled and `call_seq=2` is an unsettled
    placeholder, `complete_journal_done` adds only `call_seq=2`'s cost and usage
    delta, refreshes unknown-usage flags from the settled detail rows, and
    inserts/upgrades only `call_seq=2` in the attempt ledger."""
    import json

    executed: list[tuple[str, tuple[Any, ...]]] = []
    cur = create_autospec(psycopg.AsyncCursor, instance=True)
    cur.__aenter__.return_value = cur
    cur.__aexit__.return_value = None

    async def _exec(sql: str, params: tuple[Any, ...] = ()) -> None:
        executed.append((sql, tuple(params)))

    cur.execute.side_effect = _exec
    cur.fetchone.side_effect = [
        {"state": "indeterminate"},
        {"invocation_id": "inv-partial-1", "state": "done", "attempt": 1},
    ]
    u1 = {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120}
    u2 = {"input_tokens": 150, "output_tokens": 50, "total_tokens": 200}
    cur.fetchall.return_value = [
        {
            "attempt": 1,
            "call_seq": 1,
            "cash_usd": Decimal("0.3"),
            "notional_usd": Decimal("0.4"),
            "usage_known": True,
            "unknown_usage_calls": 0,
            "usage": u1,
        },
        {
            "attempt": 1,
            "call_seq": 2,
            "cash_usd": Decimal("0"),
            "notional_usd": Decimal("0"),
            "usage_known": False,
            "unknown_usage_calls": 1,
            "usage": {"usage_known": False, "unknown_usage_calls": 1},
        },
    ]

    @asynccontextmanager
    async def _tx():
        yield None

    conn = create_autospec(psycopg.AsyncConnection, instance=True)
    conn.cursor.return_value = cur
    conn.transaction.side_effect = _tx

    res = await journal_mod.complete_journal_done(
        "inv-partial-1",
        attempt=1,
        response={"text": "ok"},
        usage={"input_tokens": 250, "output_tokens": 70, "total_tokens": 320, "per_call_usages": [u1, u2]},
        cash_usd=Decimal("0.8"),
        notional_usd=Decimal("1.1"),
        call_records=[
            {"call_seq": 1, "outcome": "done", "usage": u1, "cash_usd": Decimal("0.3"), "notional_usd": Decimal("0.4"), "usage_known": True},
            {"call_seq": 2, "outcome": "done", "usage": u2, "cash_usd": Decimal("0.5"), "notional_usd": Decimal("0.7"), "usage_known": True},
        ],
        conn=conn,
    )
    assert res is not None and res["state"] == "done"
    assert len(executed) == 3

    upd_sql, upd_params = executed[2]
    assert "FROM (VALUES (%s::jsonb)) AS d(u)" in upd_sql
    assert "cash_usd = COALESCE(cash_usd, 0) + %s" in upd_sql
    delta_usage = json.loads(upd_params[1])
    assert delta_usage["input_tokens"] == 150
    assert delta_usage["output_tokens"] == 50
    assert delta_usage["total_tokens"] == 200
    assert delta_usage["per_call_usages"] == [u2]
    assert delta_usage["usage_known"] is True
    assert delta_usage["unknown_usage_calls"] == 0
    assert upd_params[2] == Decimal("0.5")
    assert upd_params[3] == Decimal("0.7")
    unsettled_records = json.loads(upd_params[-3])
    assert [r["call_seq"] for r in unsettled_records] == [2]


@pytest.mark.asyncio
async def test_partial_token_placeholder_repeat_and_upgrade_delta_plan() -> None:
    """Repeating a zero-cost `usage_known=False` placeholder with partial tokens
    yields zero token delta and no extra `per_call_usages`; upgrading it later
    yields only the token difference (`new - old`) and replaces `per_call_usages`
    from the post-settlement detail rows."""
    import json

    u1 = {"input_tokens": 50, "output_tokens": 10, "total_tokens": 60}
    existing_rows = [
        {
            "attempt": 1,
            "call_seq": 1,
            "cash_usd": Decimal("0.2"),
            "notional_usd": Decimal("0.3"),
            "usage_known": True,
            "unknown_usage_calls": 0,
            "usage": u1,
        },
        {
            "attempt": 2,
            "call_seq": 1,
            "cash_usd": Decimal("0"),
            "notional_usd": Decimal("0"),
            "usage_known": False,
            "unknown_usage_calls": 1,
            "usage": {"total_tokens": 10},
        },
    ]

    # 1. Repeat with identical partial tokens -> 0 token delta, no per_call_usages appended
    executed_rep: list[tuple[str, tuple[Any, ...]]] = []
    cur_rep = create_autospec(psycopg.AsyncCursor, instance=True)
    cur_rep.__aenter__.return_value = cur_rep
    cur_rep.__aexit__.return_value = None

    async def _exec_rep(sql: str, params: tuple[Any, ...] = ()) -> None:
        executed_rep.append((sql, tuple(params)))

    cur_rep.execute.side_effect = _exec_rep
    cur_rep.fetchone.side_effect = [
        {"state": "indeterminate"},
        {"invocation_id": "inv-pt-1", "state": "indeterminate", "attempt": 2},
    ]
    cur_rep.fetchall.return_value = existing_rows

    @asynccontextmanager
    async def _tx():
        yield None

    conn_rep = create_autospec(psycopg.AsyncConnection, instance=True)
    conn_rep.cursor.return_value = cur_rep
    conn_rep.transaction.side_effect = _tx

    await journal_mod.complete_journal_failed(
        "inv-pt-1",
        attempt=2,
        error_kind="cancelled",
        error_text="repeat partial placeholder",
        state="indeterminate",
        usage={"total_tokens": 70, "usage_known": False, "unknown_usage_calls": 1},
        attempt_usage={"total_tokens": 10},
        cash_usd=Decimal("0"),
        notional_usd=Decimal("0"),
        usage_known=False,
        unknown_usage_calls=1,
        conn=conn_rep,
    )
    rep_sql, rep_params = executed_rep[2]
    rep_delta = json.loads(rep_params[5])
    assert "total_tokens" not in rep_delta
    assert "per_call_usages" not in rep_delta
    assert rep_delta["usage_known"] is False
    assert rep_delta["unknown_usage_calls"] == 1
    assert "jsonb_concat(CASE WHEN dalton_llm_journal.usage" in rep_sql

    # 2. Upgrade with higher final tokens -> delta = new - old, replace per_call_usages
    executed_upg: list[tuple[str, tuple[Any, ...]]] = []
    cur_upg = create_autospec(psycopg.AsyncCursor, instance=True)
    cur_upg.__aenter__.return_value = cur_upg
    cur_upg.__aexit__.return_value = None

    async def _exec_upg(sql: str, params: tuple[Any, ...] = ()) -> None:
        executed_upg.append((sql, tuple(params)))

    cur_upg.execute.side_effect = _exec_upg
    cur_upg.fetchone.side_effect = [
        {"state": "indeterminate"},
        {"invocation_id": "inv-pt-1", "state": "done", "attempt": 2},
    ]
    cur_upg.fetchall.return_value = existing_rows
    conn_upg = create_autospec(psycopg.AsyncConnection, instance=True)
    conn_upg.cursor.return_value = cur_upg
    conn_upg.transaction.side_effect = _tx

    final_u2 = {"input_tokens": 10, "output_tokens": 15, "total_tokens": 25}
    await journal_mod.complete_journal_done(
        "inv-pt-1",
        attempt=2,
        response={"text": "ok"},
        usage={"input_tokens": 60, "output_tokens": 25, "total_tokens": 85},
        attempt_usage=final_u2,
        cash_usd=Decimal("0.4"),
        notional_usd=Decimal("0.6"),
        conn=conn_upg,
    )
    upg_sql, upg_params = executed_upg[2]
    upg_delta = json.loads(upg_params[1])
    assert upg_delta["input_tokens"] == 10
    assert upg_delta["output_tokens"] == 15
    assert upg_delta["total_tokens"] == 15  # 25 - 10
    assert upg_delta["per_call_usages"] == [u1, final_u2]
    assert upg_delta["usage_known"] is True
    assert upg_delta["unknown_usage_calls"] == 0
    assert "jsonb_concat(CASE WHEN dalton_llm_journal.usage" not in upg_sql.split("late_parent_sync AS (")[0]


@pytest.mark.asyncio
async def test_first_writeback_uses_call_records_even_when_outer_args_are_default() -> None:
    """When `call_records` is provided on the first writeback with default outer
    `cash_usd`/`notional_usd`/`usage`, parent costs and usage are derived from
    `call_records` instead of outer defaults."""
    import json

    executed: list[tuple[str, tuple[Any, ...]]] = []
    cur = create_autospec(psycopg.AsyncCursor, instance=True)
    cur.__aenter__.return_value = cur
    cur.__aexit__.return_value = None

    async def _exec(sql: str, params: tuple[Any, ...] = ()) -> None:
        executed.append((sql, tuple(params)))

    cur.execute.side_effect = _exec
    cur.fetchone.side_effect = [
        {"state": "pending"},
        {"invocation_id": "inv-rec-1", "state": "done", "attempt": 1},
    ]
    cur.fetchall.return_value = []

    @asynccontextmanager
    async def _tx():
        yield None

    conn = create_autospec(psycopg.AsyncConnection, instance=True)
    conn.cursor.return_value = cur
    conn.transaction.side_effect = _tx

    u1 = {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120}
    await journal_mod.complete_journal_done(
        "inv-rec-1",
        attempt=1,
        response={"text": "ok"},
        call_records=[
            {
                "call_seq": 1,
                "outcome": "done",
                "usage": u1,
                "cash_usd": Decimal("0.3"),
                "notional_usd": Decimal("0.4"),
                "usage_known": True,
                "unknown_usage_calls": 0,
            }
        ],
        conn=conn,
    )
    upd_sql, upd_params = executed[2]
    assert "FROM (VALUES (%s::jsonb)) AS d(u)" in upd_sql
    delta_usage = json.loads(upd_params[1])
    assert delta_usage["input_tokens"] == 100
    assert delta_usage["output_tokens"] == 20
    assert delta_usage["total_tokens"] == 120
    assert delta_usage["per_call_usages"] == [u1]
    assert delta_usage["usage_known"] is True
    assert delta_usage["unknown_usage_calls"] == 0
    assert upd_params[2] == Decimal("0.3")
    assert upd_params[3] == Decimal("0.4")
