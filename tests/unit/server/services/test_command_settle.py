"""One settling policy for every end of a background command: when it is
covered, how one read of its job is judged, and when its end is reported."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from harness.core.sandbox.jobs.protocol import JobState
from src.server.database.runs.command_runs import Outcome
from src.server.services.commands import settle as s

NOW = datetime(2026, 10, 24, 14, 0, tzinfo=timezone.utc)


def _row(**over):
    row = {"command_id": "bg-000000000001", "handed_off_at": NOW - timedelta(minutes=10),
           "stopped_by": None}
    row.update(over)
    return row


def _state(**over):
    state = dict(found=True, exit_code=None, vanished=False, tail="")
    state.update(over)
    return JobState(**state)


# --- coverage ---------------------------------------------------------------


def test_a_live_turn_or_task_covers_with_no_end():
    row = _row(handed_off_at=NOW - timedelta(hours=5))
    assert s.hour_ends_at(row, s.Coverage(live=True)) is None
    assert s.is_covered(row, s.Coverage(live=True), NOW)


# Handed off before the thread's work last ended, so the hour runs from that.
EARLY = _row(handed_off_at=NOW - timedelta(hours=3))


def test_a_wakeup_due_inside_the_hour_carries_the_command_an_hour_past_its_fire():
    last_end = NOW - timedelta(minutes=30)  # the hour runs out at NOW+30m
    fire = NOW + timedelta(minutes=20)
    cov = s.Coverage(last_end=last_end, next_fire=fire)
    assert s.hour_ends_at(EARLY, cov) == fire + s.AFTER_TURN
    # Due exactly as the hour runs out still covers.
    at_end = s.Coverage(last_end=last_end, next_fire=last_end + s.AFTER_TURN)
    assert s.hour_ends_at(EARLY, at_end) == last_end + 2 * s.AFTER_TURN


def test_a_fire_running_late_still_finds_the_command_covered():
    # Due 5 minutes ago, inside the hour, and not fired yet.
    cov = s.Coverage(last_end=NOW - timedelta(minutes=58), next_fire=NOW - timedelta(minutes=5))
    assert s.is_covered(EARLY, cov, NOW + timedelta(minutes=10))


def test_a_wakeup_due_after_the_hour_covers_nothing():
    last_end = NOW - timedelta(minutes=30)
    for fire in (NOW + timedelta(minutes=31), NOW + timedelta(days=7)):
        cov = s.Coverage(last_end=last_end, next_fire=fire)
        assert s.hour_ends_at(EARLY, cov) == last_end + s.AFTER_TURN
        assert not s.is_covered(EARLY, cov, NOW + timedelta(minutes=30))


def test_after_a_fire_the_hour_renews_from_it_and_the_next_fire_is_judged_against_that():
    # A 50-minute cron: fired 10 minutes ago, next due in 40.
    fired = NOW - timedelta(minutes=10)
    cov = s.Coverage(last_end=fired, next_fire=fired + timedelta(minutes=50))
    assert s.hour_ends_at(EARLY, cov) == fired + timedelta(minutes=50) + s.AFTER_TURN
    # A daily cron that just fired covers its hour and no more.
    daily = s.Coverage(last_end=fired, next_fire=fired + timedelta(days=1))
    assert s.hour_ends_at(EARLY, daily) == fired + s.AFTER_TURN


def test_the_hour_runs_from_the_threads_last_work_or_the_hand_off_whichever_is_later():
    row = _row(handed_off_at=NOW - timedelta(hours=2))
    cov = s.Coverage(last_end=NOW - timedelta(minutes=30))
    assert s.hour_ends_at(row, cov) == NOW + timedelta(minutes=30)
    assert s.is_covered(row, cov, NOW)
    assert s.hour_ends_at(_row(handed_off_at=NOW), s.Coverage(last_end=NOW - timedelta(hours=3))) == NOW + s.AFTER_TURN
    stale = s.Coverage(last_end=NOW - timedelta(minutes=61))
    assert not s.is_covered(_row(handed_off_at=NOW - timedelta(hours=2)), stale, NOW)


# --- one read, judged ---------------------------------------------------------

LATE = {"handed_off_at": NOW - timedelta(hours=2)}
STOPPED = {"vanished": True, "stopped": True}


# Its computer is no longer up.
_AWAY = {"machine_runs": False, "reports_now": False}
_MISSED_STOP = {"machine_runs": True, "reports_now": False}


@pytest.mark.parametrize(
    "row_over, state, kw, expected",
    [
        # A stop wins over an end it races: its stopper asked for nothing more.
        ({"stopped_by": "agent"}, _state(exit_code=0), {}, Outcome("stopped", stopped_by="agent")),
        ({"stopped_by": "archive"}, s.GONE, {}, Outcome("stopped", stopped_by="archive")),
        ({"stopped_by": "user"}, _state(**STOPPED), {}, Outcome("stopped", stopped_by="user")),
        # The agent is told of the user's stop and the hour's: a job that
        # exited first ends as it did, never as stopped.
        ({"stopped_by": "user"}, _state(exit_code=0), {}, Outcome("completed", exit_code=0)),
        ({"stopped_by": "after_turn_limit"}, _state(exit_code=0), {}, Outcome("completed", exit_code=0)),
        ({"stopped_by": "after_turn_limit"}, _state(exit_code=2), _AWAY, Outcome("failed", "exit", 2, up=False)),
        ({"stopped_by": "after_turn_limit"}, _state(**STOPPED), {}, Outcome("failed", "after_turn_limit")),
        ({"stopped_by": "after_turn_limit"}, s.GONE, {}, Outcome("failed", "after_turn_limit")),
        ({}, _state(exit_code=0), {}, Outcome("completed", exit_code=0)),
        ({}, _state(exit_code=2), {}, Outcome("failed", "exit", 2)),
        # An end read on a computer a stop took since reports at the next turn.
        ({}, _state(exit_code=143), _AWAY, Outcome("failed", "exit", 143, up=False)),
        # Gone with no exit while its computer runs: killed from outside,
        # unless a stop since it started took it, or its record went with a
        # rebuilt computer.
        ({}, _state(found=False), {}, Outcome("failed", "lost")),
        ({}, _state(vanished=True), {}, Outcome("failed", "vanished")),
        ({"started_at": NOW - timedelta(minutes=10)}, _state(vanished=True),
         {"computer_stopped_at": NOW - timedelta(minutes=5)}, Outcome("failed", "lost")),
        ({"started_at": NOW - timedelta(minutes=10)}, _state(vanished=True),
         {"computer_stopped_at": NOW - timedelta(hours=1)}, Outcome("failed", "vanished")),
        # Lost from a computer no longer up: judged as the computer's, later.
        ({}, _state(vanished=True), _AWAY, s.WATCH),
        # A stopped computer whose machine missed the stop: its jobs are read
        # as on a running machine, report at the next turn, and the stop it
        # missed ended none of them.
        ({}, _state(exit_code=0), _MISSED_STOP, Outcome("completed", exit_code=0, up=False)),
        ({"started_at": NOW - timedelta(minutes=10)}, _state(vanished=True),
         {**_MISSED_STOP, "computer_stopped_at": NOW - timedelta(minutes=5)},
         Outcome("failed", "vanished", up=False)),
        ({}, _state(found=False), _MISSED_STOP, Outcome("failed", "lost", up=False)),
        # A stop reached it and nothing on the row says who: it simply stopped.
        ({}, _state(**STOPPED), {}, Outcome("stopped")),
        (LATE, _state(), {"hour_applies": True}, s.STOP_AFTER_TURN),
        # An always-on computer has no hour.
        (LATE, _state(), {"hour_applies": False}, s.WATCH),
        # A wakeup due inside the hour keeps it; one due after does not.
        ({"handed_off_at": NOW - timedelta(minutes=50)}, _state(),
         {"hour_applies": True, "cov": s.Coverage(next_fire=NOW + timedelta(minutes=5))}, s.WATCH),
        (LATE, _state(), {"hour_applies": True, "cov": s.Coverage(next_fire=NOW + timedelta(hours=1))},
         s.STOP_AFTER_TURN),
        ({}, _state(), {"hour_applies": True}, s.WATCH),
        # A computer gone: its jobs went with it, reported at the next turn.
        ({}, s.GONE, {"hour_applies": True}, Outcome("failed", "lost", up=False)),
        ({"handed_off_at": NOW - timedelta(hours=3)}, s.GONE, {"hour_applies": True},
         Outcome("failed", "after_turn_limit", up=False)),
        ({"handed_off_at": NOW - timedelta(hours=3)}, s.GONE, {"hour_applies": False},
         Outcome("failed", "lost", up=False)),
        # Judged when the computer stopped, inside the hour, not when it was noticed.
        (LATE, s.GONE, {"hour_applies": True, "now": NOW - timedelta(minutes=70)},
         Outcome("failed", "lost", up=False)),
    ],
)
def test_decide(row_over, state, kw, expected):
    kw = {"machine_runs": True, "reports_now": True, "now": NOW, **kw}
    assert s.decide(_row(**row_over), state, **kw) == expected


@pytest.mark.parametrize(
    "outcome, report",
    [
        (Outcome("completed", exit_code=0), "now"),
        (Outcome("failed", "lost"), "now"),
        (Outcome("failed", "exit", 1, up=False), "next_turn"),
        (Outcome("failed", "after_turn_limit"), "next_turn"),
        (Outcome("stopped", stopped_by="user"), "next_turn"),
        (Outcome("stopped", stopped_by="agent"), "none"),
        (Outcome("stopped", stopped_by="archive"), "none"),
        (Outcome("stopped"), "none"),
    ],
)
def test_when_an_end_is_reported(outcome, report):
    """A turn of its own would start a stopped computer again, so an end read
    off one waits for the thread's next turn. Of the stops only the user's is
    reported, at that next turn: the agent made its own, and an archive leaves
    no turn to tell."""
    assert outcome.report == report


@pytest.mark.parametrize(
    "args",
    [
        ("running",),
        ("failed",),
        ("completed", "exit"),
        ("failed", "timeout"),
        ("cancelled",),
        ("completed", None, 0, "user"),
    ],
)
def test_an_outcome_the_ledger_cannot_hold_is_refused(args):
    with pytest.raises(ValueError):
        Outcome(*args)


def test_only_an_exit_137_names_a_sandbox_to_count_against():
    computer = {"kind": "docker", "provider_ref": "sbx-1"}
    assert s.oom_kill_on(computer, 137) == ("docker", "sbx-1")
    assert s.oom_kill_on(computer, 1) is None
    assert s.oom_kill_on(computer, None) is None
    assert s.oom_kill_on({**computer, "provider_ref": None}, 137) is None


# DALTON-HOOK(channel-chart-snapshot): real StagedLayers reaches both finalize registration and settle render
@pytest.mark.pack("finance")
@pytest.mark.asyncio
async def test_staged_layers_registers_and_schedules_dm_chart_snapshots(monkeypatch):
    import json
    from contextlib import asynccontextmanager
    from unittest.mock import create_autospec

    from types import SimpleNamespace

    from psycopg.pq import TransactionStatus

    from harness.core.sandbox.jobs.outbox_routes import CHART_LAYER_KIND
    from harness.core.sandbox.jobs.protocol import Outbox
    from libs.chartkit.tests.samples import sample
    from src.dalton import channel_chart_snapshots as ccs
    from src.dalton.capabilities import CapabilityId
    from src.packs.finance.command_outbox import ChartLayerOutbox, StagedLayers
    from src.packs.finance.database import chart_annotation as chart_db
    from src.server.database import pool as db_pool
    from src.server.database.runs import command_runs as cr_db
    from src.server.services.commands import outbox as job_outbox

    class _CursorProto:
        async def __aenter__(self): ...
        async def __aexit__(self, *args): ...
        async def execute(self, *args, **kwargs): ...
        async def fetchone(self): ...

    class _TxProto:
        async def __aenter__(self): ...
        async def __aexit__(self, *args): ...

    class _ConnProto:
        info: object

        def cursor(self, *args, **kwargs): ...
        def transaction(self): ...

    class _RuntimeProto:
        exec: object

    # The chart-layer kind's staging is the joined outbox's caption (#970); the
    # hook reads its layers there, so an empty read fails here.
    monkeypatch.setattr(job_outbox, "kind_takers", lambda: {CHART_LAYER_KIND: ChartLayerOutbox()})
    joined = await job_outbox.stage(Outbox((json.dumps(sample("intraday")),)), "ws-1")
    assert isinstance(joined, job_outbox.JoinedOutbox)
    staged = joined.caption
    assert isinstance(staged, StagedLayers)
    expected_bodies = staged.layer_bodies()
    assert len(expected_bodies) == 1
    assert expected_bodies == staged.command_outbox.rows == staged.staged.bodies
    assert list(job_outbox.extract_layer_bodies(joined)) == list(expected_bodies)

    finalized_row = {
        "command_id": "bg-000000000099",
        "conversation_thread_id": "thread-1",
        "run_id": "run-1",
        "workspace_id": "ws-1",
        "user_id": "user-1",
        "tool": "execute_code",
        "description": "plot chart",
        "status": "completed",
        "exit_code": 0,
        "failure_reason": None,
        "stopped_by": None,
        "outbox_report": staged.report,
        "outbox_layers": list(staged.entries),
        "job_ref": s.jobs.JobRef(
            command_id="bg-000000000099",
            state_dir="/tmp/state",
            log_path="/tmp/job-1.log",
            trace_path="/tmp/job-1.trace",
            log_relpath=".agents/threads/t/commands/bg-000000000099.log",
        ).to_dict(),
    }

    cur = create_autospec(_CursorProto, instance=True)
    cur.__aenter__.return_value = cur
    cur.__aexit__.return_value = None
    cur.fetchone.return_value = dict(finalized_row)

    tx = create_autospec(_TxProto, instance=True)
    tx.__aenter__.return_value = tx
    tx.__aexit__.return_value = None

    conn = create_autospec(_ConnProto, instance=True)
    conn.cursor.return_value = cur
    conn.transaction.return_value = tx
    conn.info = SimpleNamespace(transaction_status=TransactionStatus.IDLE)

    @asynccontextmanager
    async def _fake_db_conn():
        yield conn

    inserted_rows: list[object] = []

    async def _fake_encode(rows):
        return list(rows)

    async def _fake_insert(c, rows):
        inserted_rows.extend(rows)

    async def _fake_enqueue(*args, **kwargs):
        return None

    pending_entry = [{"snapshot_id": "snap-1", "chart_id": "SPY:5min"}]
    register_calls: list[dict] = []

    async def _fake_register(c, **kwargs):
        register_calls.append(kwargs)
        return list(pending_entry)

    monkeypatch.setattr(db_pool, "get_db_connection", _fake_db_conn)
    monkeypatch.setattr(chart_db, "encode_layers", _fake_encode)
    monkeypatch.setattr(chart_db, "insert_layers", _fake_insert)
    monkeypatch.setattr(cr_db, "_enqueue_report_back_job", _fake_enqueue)
    monkeypatch.setattr(ccs, "register_pending_chart_snapshots_in_tx", _fake_register)
    monkeypatch.setattr(
        "src.dalton.capabilities.has_capability",
        lambda cap: cap is CapabilityId.CHANNEL_GATEWAY,
    )

    ended = await cr_db.finalize(
        {"command_id": "bg-000000000099", "stopped_by": None},
        Outcome("completed", exit_code=0),
        tail="",
        outbox=joined,
    )
    assert ended is not None
    assert len(inserted_rows) == 1
    assert len(register_calls) == 1
    assert register_calls[0]["bodies"] == expected_bodies
    assert register_calls[0]["thread_id"] == "thread-1"
    assert register_calls[0]["run_id"] == "run-1"
    assert register_calls[0]["command_id"] == "bg-000000000099"
    assert ended["_pending_chart_snapshots"] == pending_entry

    # Now verify settle() extracts the exact same bodies via StagedOutbox and schedules render.
    render_calls: list[dict] = []

    def _fake_schedule_render(**kwargs):
        render_calls.append(kwargs)

    async def _fake_read_job_end(exec_client, ref, *, trace=False):
        return None, Outbox((json.dumps(sample("intraday")),))

    async def _fake_stage(outbox_obj, ws_id):
        return joined

    async def _fake_finalize(*args, **kwargs):
        assert kwargs["outbox"] is joined
        return ended

    async def _fake_discard(*args, **kwargs):
        return None

    async def _fake_mirror(*args, **kwargs):
        return None

    monkeypatch.setattr(s.jobs, "read_job_end", _fake_read_job_end)
    monkeypatch.setattr(job_outbox, "stage", _fake_stage)
    monkeypatch.setattr(cr_db, "finalize", _fake_finalize)
    monkeypatch.setattr(s.jobs, "discard_jobs", _fake_discard)
    monkeypatch.setattr(s, "_nudge_hook_drainer", lambda: None)
    monkeypatch.setattr(s, "mirror_after_end", _fake_mirror)
    monkeypatch.setattr(ccs, "schedule_chart_snapshots_render", _fake_schedule_render)
    monkeypatch.setattr("langgraph.config.get_stream_writer", lambda: (lambda _evt: None))

    runtime = create_autospec(_RuntimeProto, instance=True)
    runtime.exec = object()
    settled = await s.settle(
        finalized_row,
        Outcome("completed", exit_code=0),
        _state(exit_code=0),
        runtime,
        {"kind": "docker", "provider_ref": "sbx-1"},
    )
    assert settled is ended
    assert len(render_calls) == 1
    assert render_calls[0]["bodies"] == expected_bodies
    assert render_calls[0]["registered_entries"] == pending_entry
    assert render_calls[0]["thread_id"] == "thread-1"
    assert render_calls[0]["run_id"] == "run-1"
    assert render_calls[0]["user_id"] == "user-1"


# DALTON-HOOK(channel-chart-snapshot): the in-turn path hands the chart-layer
# kind's lines to the registered taker (#970), which publishes them once with
# the turn identity take_job_outbox puts in context.
@pytest.mark.asyncio
async def test_job_outbox_publishes_chart_layers_with_turn_identity(monkeypatch):
    import json
    from unittest.mock import create_autospec

    from harness.agent.parts import OutboxPublished
    from harness.agent.tools import command_handoff as ch
    from harness.core.sandbox.jobs.outbox_routes import CHART_LAYER_KIND
    from harness.core.sandbox.jobs.protocol import Outbox
    from src.packs.finance.agent import _job_outbox
    from src.tools.chart_annotation import layers

    async def _other_take(lines, workspace_id):
        return OutboxPublished(text=f"other:{len(lines.lines)}:{workspace_id}")

    chart_take = _job_outbox()[CHART_LAYER_KIND]
    monkeypatch.setattr(
        ch, "job_outbox_takers", lambda: {CHART_LAYER_KIND: chart_take, "found_page": _other_take}
    )
    publish = create_autospec(
        layers._publish, return_value=layers.Published("stored", [{"ref": "r1"}])
    )
    monkeypatch.setattr(layers, "_publish", publish)

    outbox = Outbox((
        json.dumps({"chart": "SPY"}),
        json.dumps({"kind": "found_page", "url": "https://example.com"}),
    ))
    call = ch.CommandCall(
        tool="execute_code",
        command="chart.publish()",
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
    published = await ch.take_job_outbox(outbox, call)

    publish.assert_awaited_once()
    (lines, workspace_id), kwargs = publish.await_args
    assert len(lines.lines) == 1 and workspace_id == "ws-1"
    assert kwargs == {"thread_id": "thread-1", "run_id": "run-1", "user_id": "user-1"}
    assert published.artifact == {"chart_layers": [{"ref": "r1"}]}
    assert "other:1:ws-1" in published.text
    assert layers.TURN_IDENTITY.get() is None
