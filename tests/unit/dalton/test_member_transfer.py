"""Lane 245 Step 4c: internal member transfer, first half (claim, stop and back up, blob copy).

Test doubles are ``create_autospec`` throughout; the ledger and the blob registry are
small in-memory models behind the SQL functions' own signatures.
"""

from __future__ import annotations

import copy
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any
from unittest.mock import create_autospec

import pytest
from psycopg import AsyncConnection, AsyncCursor

from src.dalton.database import member_removals as member_removals_db
from src.dalton.database import member_transfer_sql as transfer_sql
from src.dalton.services import member_removal_worker as worker_mod
from src.dalton.services import member_transfer as transfer_mod
from src.dalton.services.member_runtime_stop import (
    RuntimeStopReport,
    stop_removed_member_work,
)
from src.server.database import computer as computer_db
from src.server.database.blob_keys import blob_key
from src.server.database.workspace_file_blobs import store_blob_by_copy
from src.server.services.computer_manager import ComputerManager

pytestmark = pytest.mark.asyncio

ADMIN = "11111111-aaaa-4111-8111-111111111111"
TARGET = "22222222-bbbb-4222-8222-222222222222"
SHA_LOOSE = "a" * 64
SHA_PACK = "b" * 64


def _row(**over: Any) -> dict[str, Any]:
    row = {
        "removal_id": "00000000-0000-4000-8000-000000000001",
        "target_user_id": TARGET,
        "actor_user_id": ADMIN,
        "mode": "transfer_to_admin",
        "phase": "transferring",
        "step": "stop_and_backup",
        "attempt_gen": 1,
        "attempt_count": 0,
        "lease_expires_at": datetime(2026, 12, 9, tzinfo=timezone.utc),
        "runtime_stopped": False,
        "summary_json": {},
    }
    row.update(over)
    return row


class World:
    """The ledger row, the blob registry, and what the steps called."""

    def __init__(self, row: dict[str, Any]) -> None:
        self.row = row
        self.admin_ok = True
        # (user_id, sha256) -> byte_len; the pack chunk is larger than any file in it.
        self.blobs: dict[tuple[str, str], int] = {
            (TARGET, SHA_LOOSE): 1234,
            (TARGET, SHA_PACK): 9_000_000,
        }
        self.copies: list[tuple[str, str, str, int]] = []
        self.failures: list[dict[str, Any]] = []
        self.stop_calls = 0
        self.stop_report = RuntimeStopReport(user_id=TARGET, stopped_computers=1)
        # What this pass's stop does per computer: (computer_id, backup result), or
        # (computer_id, None) for a stop that outlives the lease.
        self.stops: list[tuple[str, str | None]] = [("comp-1", "complete")]
        self.backup_off: set[str] = set()
        self.record_leases: list[int] = []
        self.offline: list[str] = []
        self.taken_over_after_copies: int | None = None

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        world = self

        async def _advance(**kw: Any) -> dict[str, Any] | None:
            if (
                kw["expected_attempt_gen"] != world.row["attempt_gen"]
                or kw["expected_step"] != world.row["step"]
            ):
                return None
            world.row["step"] = kw["next_step"]
            if kw.get("runtime_stopped") is not None:
                world.row["runtime_stopped"] = kw["runtime_stopped"]
            world.row["summary_json"].update(kw.get("summary_patch") or {})
            return copy.deepcopy(world.row)

        async def _renew(**kw: Any) -> bool:
            return (
                kw["expected_attempt_gen"] == world.row["attempt_gen"]
                and kw["expected_step"] == world.row["step"]
            )

        async def _failure(**kw: Any) -> dict[str, Any] | None:
            if kw["expected_attempt_gen"] != world.row["attempt_gen"]:
                return None
            world.failures.append(kw)
            world.row["summary_json"].update(kw.get("summary_patch") or {})
            world.row["lease_expires_at"] = None
            return copy.deepcopy(world.row)

        async def _admin(actor_user_id: str, **_: Any) -> bool:
            return world.admin_ok and actor_user_id == ADMIN

        async def _uncopied(**kw: Any) -> list[tuple[str, int]]:
            src = kw["target_user_id"]
            dst = kw["actor_user_id"]
            out = [
                (sha, n)
                for (uid, sha), n in sorted(world.blobs.items())
                if uid == src and (dst, sha) not in world.blobs
            ]
            return out[: kw["limit"]]

        async def _copy(user_id: str, sha256: str, src_key: str, size: int) -> datetime:
            if world.taken_over_after_copies is not None and len(world.copies) >= world.taken_over_after_copies:
                raise AssertionError("copied after the lease was lost")
            world.copies.append((user_id, sha256, src_key, size))
            if world.taken_over_after_copies == len(world.copies):
                world.row["attempt_gen"] += 1  # another worker claims the row
            world.blobs[(user_id, sha256)] = size
            return datetime(2026, 12, 9, tzinfo=timezone.utc)

        async def _stop(user_id: str, *, watch: Any = None, **_: Any) -> RuntimeStopReport:
            world.stop_calls += 1
            for cid, result in world.stops:
                if not await watch.before(cid):
                    return RuntimeStopReport(user_id=user_id, aborted=True)
                if result is None:
                    world.row["attempt_gen"] += 1  # the lease ran out; another worker took it
                    result = "missing"
                if not await watch.after(cid, result):
                    return RuntimeStopReport(user_id=user_id, aborted=True)
            return world.stop_report

        async def _record(**kw: Any) -> bool:
            if (
                kw["expected_attempt_gen"] != world.row["attempt_gen"]
                or world.row["step"] != "stop_and_backup"
            ):
                return False
            world.record_leases.append(kw["lease_seconds"])
            world.row["summary_json"].setdefault(transfer_mod.BACKUP_STATE_KEY, {})[
                kw["computer_id"]
            ] = kw["state"]
            return True

        async def _backup_off(target_uid: str) -> set[str]:
            return set(world.backup_off)

        async def _unreachable(target_uid: str, renew: Any) -> list[str]:
            await renew()
            return list(world.offline)

        monkeypatch.setattr(
            transfer_sql,
            "advance_member_transfer_step",
            create_autospec(transfer_sql.advance_member_transfer_step, side_effect=_advance),
        )
        monkeypatch.setattr(
            transfer_sql,
            "record_transfer_computer_backup",
            create_autospec(transfer_sql.record_transfer_computer_backup, side_effect=_record),
        )
        monkeypatch.setattr(
            transfer_mod,
            "_backup_off_computers",
            create_autospec(transfer_mod._backup_off_computers, side_effect=_backup_off),
        )
        monkeypatch.setattr(
            transfer_sql,
            "recipient_is_active_admin",
            create_autospec(transfer_sql.recipient_is_active_admin, side_effect=_admin),
        )
        monkeypatch.setattr(
            transfer_sql,
            "list_uncopied_workspace_blobs",
            create_autospec(transfer_sql.list_uncopied_workspace_blobs, side_effect=_uncopied),
        )
        monkeypatch.setattr(
            member_removals_db,
            "renew_member_removal_lease",
            create_autospec(member_removals_db.renew_member_removal_lease, side_effect=_renew),
        )
        monkeypatch.setattr(
            member_removals_db,
            "record_member_removal_failure",
            create_autospec(member_removals_db.record_member_removal_failure, side_effect=_failure),
        )
        monkeypatch.setattr(
            transfer_mod,
            "store_blob_by_copy",
            create_autospec(store_blob_by_copy, side_effect=_copy),
        )
        monkeypatch.setattr(
            transfer_mod,
            "stop_removed_member_work",
            create_autospec(stop_removed_member_work, side_effect=_stop),
        )
        monkeypatch.setattr(
            transfer_mod,
            "_unreachable_own_machines",
            create_autospec(transfer_mod._unreachable_own_machines, side_effect=_unreachable),
        )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World(_row())
    w.install(monkeypatch)
    return w


async def _run(world: World) -> str:
    return await transfer_mod.run_member_transfer_row(
        copy.deepcopy(world.row), stop_retry_s=0.0
    )


# ---------------------------------------------------------------------------
# Claim: only transferring rows
# ---------------------------------------------------------------------------


async def test_claim_selects_only_transferring_transfer_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str] = []

    @asynccontextmanager
    async def _cursor(*, row_factory: Any = None):
        cur = create_autospec(AsyncCursor, instance=True)

        async def _execute(sql: str, params: Any = None) -> None:
            seen.append(" ".join(sql.split()))

        async def _fetchone() -> None:
            return None

        cur.execute.side_effect = _execute
        cur.fetchone.side_effect = _fetchone
        yield cur

    conn = create_autospec(AsyncConnection, instance=True)
    conn.cursor.side_effect = _cursor

    @asynccontextmanager
    async def _get_conn(c: Any = None):
        yield conn

    monkeypatch.setattr(transfer_sql, "get_db_connection", _get_conn)
    assert await transfer_sql.claim_due_transferring_member_removal(worker_id="w") is None
    sql = seen[0]
    assert "WHERE phase = 'transferring' AND mode = 'transfer_to_admin'" in sql
    assert "attempt_gen = attempt_gen + 1" in sql
    assert "FOR UPDATE SKIP LOCKED" in sql
    assert "lease_expires_at <= clock_timestamp()" in sql


@pytest.mark.real_member_transfer
async def test_worker_tries_transfer_claim_after_other_claims_and_runs_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claimed = _row()
    monkeypatch.setattr(
        member_removals_db,
        "claim_next_member_removal",
        create_autospec(member_removals_db.claim_next_member_removal, return_value=None),
    )
    monkeypatch.setattr(
        worker_mod,
        "claim_next_member_purge",
        create_autospec(worker_mod.claim_next_member_purge, return_value=None),
    )
    claim = create_autospec(transfer_mod.claim_next_member_transfer, return_value=claimed)
    run = create_autospec(transfer_mod.run_member_transfer_row, return_value="processed")
    monkeypatch.setattr(transfer_mod, "claim_next_member_transfer", claim)
    monkeypatch.setattr(transfer_mod, "run_member_transfer_row", run)

    worker = worker_mod.MemberRemovalWorker(worker_id="w-t")
    assert await worker.process_one() == "processed"
    claim.assert_awaited_once()
    assert run.await_args.args[0]["removal_id"] == claimed["removal_id"]


@pytest.mark.real_member_transfer
async def test_worker_skips_transfer_claim_when_normal_claim_has_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sealed = _row(mode="seal_external", phase="sealed", step="pending_ops")
    monkeypatch.setattr(
        member_removals_db,
        "claim_next_member_removal",
        create_autospec(member_removals_db.claim_next_member_removal, return_value=sealed),
    )
    claim = create_autospec(transfer_mod.claim_next_member_transfer, return_value=None)
    monkeypatch.setattr(transfer_mod, "claim_next_member_transfer", claim)
    worker = worker_mod.MemberRemovalWorker(worker_id="w-t")
    monkeypatch.setattr(
        worker,
        "process_claimed_row",
        create_autospec(worker.process_claimed_row, return_value="processed"),
    )
    assert await worker.process_one() == "processed"
    claim.assert_not_awaited()


# ---------------------------------------------------------------------------
# stop_and_backup + copy_ws_blobs
# ---------------------------------------------------------------------------


async def test_full_pass_stops_copies_by_byte_len_and_parks_at_transfer_db(world: World) -> None:
    assert await _run(world) == "processed"

    assert world.stop_calls == 1
    assert world.row["runtime_stopped"] is True
    assert world.row["step"] == "transfer_db"
    assert world.row["summary_json"][transfer_mod.BACKUP_STATE_KEY] == {"comp-1": "complete"}
    # The lease written with each record covers a whole stop, its backup included.
    assert min(world.record_leases) >= 25 * 60
    assert sorted(world.copies) == sorted(
        [
            (ADMIN, SHA_LOOSE, blob_key(TARGET, SHA_LOOSE), 1234),
            (ADMIN, SHA_PACK, blob_key(TARGET, SHA_PACK), 9_000_000),
        ]
    )
    assert world.row["summary_json"]["transfer_blobs"] == {"copied": 2, "bytes": 9_001_234}
    # Parked at transfer_db (Step 4d) without a failure strike.
    assert len(world.failures) == 1
    assert world.failures[0]["expected_step"] == "transfer_db"
    assert world.failures[0]["increment_attempt"] is False
    # Source blobs untouched.
    assert world.blobs[(TARGET, SHA_LOOSE)] == 1234
    assert world.blobs[(TARGET, SHA_PACK)] == 9_000_000


async def test_rerun_of_copy_step_copies_nothing_twice(world: World) -> None:
    world.blobs[(ADMIN, SHA_LOOSE)] = 1234  # copied by an earlier, interrupted pass
    world.row["step"] = "copy_ws_blobs"
    assert await _run(world) == "processed"
    assert [c[1] for c in world.copies] == [SHA_PACK]

    world.row.update(step="copy_ws_blobs", attempt_gen=2, lease_expires_at=datetime.now(timezone.utc))
    world.copies.clear()
    assert await _run(world) == "processed"
    assert world.copies == []
    assert world.row["step"] == "transfer_db"


async def test_recipient_removed_halts_before_touching_anything(world: World) -> None:
    world.admin_ok = False
    assert await _run(world) == "failed"
    assert world.stop_calls == 0
    assert world.copies == []
    assert world.row["step"] == "stop_and_backup"
    assert "no longer an active admin" in world.failures[-1]["error_message"]
    assert world.failures[-1]["increment_attempt"] is True


async def test_recipient_removed_between_steps_halts_before_copy(world: World) -> None:
    world.row["step"] = "copy_ws_blobs"
    world.admin_ok = False
    assert await _run(world) == "failed"
    assert world.copies == []
    assert world.row["step"] == "copy_ws_blobs"
    assert world.blobs == {(TARGET, SHA_LOOSE): 1234, (TARGET, SHA_PACK): 9_000_000}


async def test_unreachable_own_machine_waits_with_backoff(world: World) -> None:
    world.offline = ["comp-ssh-1"]
    assert await _run(world) == "failed"
    assert world.stop_calls == 0
    assert world.row["step"] == "stop_and_backup"
    fail = world.failures[-1]
    assert "comp-ssh-1" in fail["error_message"]
    assert fail["backoff_seconds"] >= 15


async def test_unsettled_stop_retries_at_same_step(world: World) -> None:
    world.stop_report = RuntimeStopReport(user_id=TARGET, remaining_commands=1)
    assert await _run(world) == "failed"
    assert world.row["step"] == "stop_and_backup"
    assert world.copies == []
    assert "remaining_commands=1" in world.failures[-1]["error_message"]


async def test_stale_generation_is_fenced_out(world: World) -> None:
    stale = copy.deepcopy(world.row)
    world.row["attempt_gen"] = 2  # another worker took over
    assert await transfer_mod.run_member_transfer_row(stale, stop_retry_s=0.0) == "lease_lost"
    assert world.row["step"] == "stop_and_backup"
    assert world.failures == []


async def test_unreachable_own_machines_probes_only_running_own_machines_with_backup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    computers = [
        {"computer_id": "ssh-off", "kind": "ssh", "status": "running", "files_backup": True, "provider_ref": "r1"},
        {"computer_id": "ssh-on", "kind": "ssh", "status": "running", "files_backup": True, "provider_ref": "r2"},
        {"computer_id": "ssh-nobackup", "kind": "ssh", "status": "running", "files_backup": False, "provider_ref": "r3"},
        {"computer_id": "ssh-stopped", "kind": "ssh", "status": "stopped", "files_backup": True, "provider_ref": "r4"},
        {"computer_id": "cloud", "kind": "daytona", "status": "running", "files_backup": True, "provider_ref": "r5"},
    ]
    monkeypatch.setattr(
        computer_db,
        "get_computers_for_user",
        create_autospec(computer_db.get_computers_for_user, return_value=computers),
    )
    manager = create_autospec(ComputerManager, instance=True)
    manager._binding_from_computer.side_effect = lambda ws, c: c["computer_id"]

    async def _state(binding: Any) -> Any:
        return None if binding == "ssh-off" else "running"

    manager._owner_machine_state.side_effect = _state
    monkeypatch.setattr(ComputerManager, "get_instance", lambda: manager)

    renewals: list[int] = []

    async def _renew() -> None:
        renewals.append(1)

    assert await transfer_mod._unreachable_own_machines(TARGET, _renew) == ["ssh-off"]
    probed = [c.args[0] for c in manager._owner_machine_state.await_args_list]
    assert probed == ["ssh-off", "ssh-on"]
    assert len(renewals) == 2  # renewed before each probe


@pytest.mark.parametrize("result", ["missing", "unknown"])
async def test_missing_or_unknown_backup_keeps_row_at_stop_and_backup(
    world: World, result: str
) -> None:
    world.stops = [("comp-1", result)]
    assert await _run(world) == "failed"
    assert world.row["step"] == "stop_and_backup"
    assert world.copies == []
    fail = world.failures[-1]
    assert fail["error_message"].startswith("stop_and_backup: kept:backup_missing")
    assert fail["backoff_seconds"] == transfer_mod.PARKED_RETRY_SECONDS
    assert world.row["summary_json"][transfer_mod.BACKUP_STATE_KEY] == {"comp-1": result}

    # The computer is stopped now, so the next pass stops nothing and still holds.
    world.row.update(attempt_gen=2, lease_expires_at=datetime.now(timezone.utc))
    world.stops = []
    assert await _run(world) == "failed"
    assert world.row["step"] == "stop_and_backup"
    assert f"comp-1={result}" in world.failures[-1]["error_message"]


async def test_stop_outliving_the_lease_leaves_pending_record_that_holds_next_pass(
    world: World,
) -> None:
    world.stops = [("comp-1", None)]  # stop used its whole budget; the lease ran out
    assert await _run(world) == "lease_lost"
    assert world.row["summary_json"][transfer_mod.BACKUP_STATE_KEY] == {"comp-1": "pending"}

    world.row.update(lease_expires_at=datetime.now(timezone.utc))
    world.stops = []
    assert await _run(world) == "failed"
    assert world.row["step"] == "stop_and_backup"
    assert "comp-1=pending" in world.failures[-1]["error_message"]
    assert world.copies == []


async def test_missing_backup_does_not_hold_other_computers_to_the_long_wait(
    world: World,
) -> None:
    world.stops = [("comp-a", "missing")]
    world.stop_report = RuntimeStopReport(user_id=TARGET, failed_computers=["comp-b"])
    assert await _run(world) == "failed"
    assert world.failures[-1]["backoff_seconds"] < transfer_mod.PARKED_RETRY_SECONDS
    assert "failed_computers=1" in world.failures[-1]["error_message"]


async def test_computer_without_backups_does_not_hold_the_step(world: World) -> None:
    world.stops = [("comp-off", "unknown")]
    world.backup_off = {"comp-off"}
    assert await _run(world) == "processed"
    assert world.row["summary_json"][transfer_mod.BACKUP_STATE_KEY] == {"comp-off": "backup_off"}
    assert world.row["step"] == "transfer_db"


async def test_copy_stops_at_once_when_another_worker_takes_the_row(world: World) -> None:
    world.row["step"] = "copy_ws_blobs"
    world.taken_over_after_copies = 1
    assert await _run(world) == "lease_lost"
    assert len(world.copies) == 1
    assert world.row["step"] == "copy_ws_blobs"


async def test_stop_watch_sees_each_stop_and_its_backup_result() -> None:
    from src.dalton.services import member_runtime_stop as stop_mod

    seen: list[tuple[str, ...]] = []

    async def _before(cid: str) -> bool:
        seen.append(("before", cid))
        return True

    async def _after(cid: str, result: str) -> bool:
        seen.append(("after", cid, result))
        return True

    async def _active() -> bool:
        return True

    watch = stop_mod.ComputerStopWatch(before=_before, after=_after)
    manager = create_autospec(ComputerManager, instance=True)
    for returned, expected in (
        ({"status": "stopped", "backup_skipped_workspaces": 2}, "missing"),
        ({"status": "stopped", "backup_skipped_workspaces": 0}, "complete"),
        ({"status": "stopped"}, "unknown"),
    ):
        seen.clear()
        manager.stop_computer.return_value = returned
        assert await stop_mod._stop_one_computer(
            manager, "c1", _active, stop_attempts=1, stop_retry_s=0.0, watch=watch
        ) == ("c1", True, None)
        assert seen == [("before", "c1"), ("after", "c1", expected)]


async def test_stop_watch_refusal_aborts_before_stopping() -> None:
    from src.dalton.services import member_runtime_stop as stop_mod

    async def _no(*_: Any) -> bool:
        return False

    async def _active() -> bool:
        return True

    manager = create_autospec(ComputerManager, instance=True)
    assert await stop_mod._stop_one_computer(
        manager,
        "c1",
        _active,
        stop_attempts=1,
        stop_retry_s=0.0,
        watch=stop_mod.ComputerStopWatch(before=_no, after=_no),
    ) == ("c1", False, "aborted")
    manager.stop_computer.assert_not_awaited()


@pytest.mark.parametrize(
    ("keep_machine_access", "expect_deleted"),
    [(True, False), (False, True)],
)
async def test_phase1_keeps_ssh_key_and_tunnels_only_for_transfer(
    keep_machine_access: bool, expect_deleted: bool
) -> None:
    from src.dalton.services import member_removal_phase1 as phase1

    seen: list[str] = []
    cur = create_autospec(AsyncCursor, instance=True)

    async def _execute(sql: str, params: Any = None) -> None:
        seen.append(" ".join(sql.split()))

    cur.execute.side_effect = _execute
    cur.fetchall.return_value = []
    conn = create_autospec(AsyncConnection, instance=True)

    await phase1._clear_personal_integrations_and_secrets_in_tx(
        conn, cur, target_uid=TARGET, keep_machine_access=keep_machine_access
    )
    for table in ("user_ssh_keys", "ssh_tunnels"):
        assert (f"DELETE FROM {table} WHERE user_id = %s" in seen) is expect_deleted
    assert "DELETE FROM user_vault_secrets WHERE user_id = %s" in seen
