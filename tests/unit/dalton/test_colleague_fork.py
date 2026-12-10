"""Unit tests for Dalton colleague workspace permissions on thread forking."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import create_autospec, patch

import pytest
from fastapi import HTTPException

from src.dalton import settings as dalton_settings
from src.dalton import sharing as dalton_sharing
from src.dalton.services import purge_fence
from src.server.app.threads import fork as fork_app
from src.server.database import thread_fork
from src.server.database.conversation import threads_read
from src.server.services import writer_guard
from src.server.services.forks import materialize as fork_materialize
from src.server.services.forks import service as fork_service
from src.server.services.forks.model import ForkRequest, ThroughTurn
from src.server.services.forks.snapshot import Snapshot
from src.server.services.shared_workspaces import access as sw_access

OWNER_ID = "owner-user-1111"
COLLEAGUE_ID = "colleague-user-2222"
WORKSPACE_ID = "11111111-1111-4111-8111-111111111111"
SOURCE_THREAD_ID = "22222222-2222-4222-8222-222222222222"


def _colleague_source_meta(
    *,
    user_id: str = COLLEAGUE_ID,
    workspace_owner_id: str = OWNER_ID,
    workspace_id: str = WORKSPACE_ID,
) -> dict[str, Any]:
    return {
        "user_id": user_id,
        "owner_id": user_id,
        "thread_user_id": user_id,
        "workspace_owner_id": workspace_owner_id,
        "workspace_status": "running",
        "workspace_id": workspace_id,
        "metadata": {},
        "is_shared": False,
        "msg_type": "ptc",
        "llm_model": "claude-sonnet-4-5",
        "reasoning_effort": None,
        "fast_mode": None,
        "title": "Colleague thread",
        "created_at": None,
    }


def _make_snapshot() -> Snapshot:
    return Snapshot(
        source_thread_id=SOURCE_THREAD_ID,
        checkpoint_id="cp-1",
        turn_indexes=(0,),
        read_through=0,
        run_horizon=1,
        tip_read="cp-1",
        prefill=None,
    )


def _make_plan() -> thread_fork.LedgerPlan:
    return thread_fork.LedgerPlan(source_thread_id=SOURCE_THREAD_ID)


def _make_fake_conn_cm(conn: Any):
    @asynccontextmanager
    async def _cm():
        yield conn

    return _cm


class _FakeConn:
    @asynccontextmanager
    async def transaction(self):
        yield self


@pytest.mark.asyncio
async def test_fork_refused_after_colleague_sharing_revoked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When workspace sharing is revoked (hidden -> 404), forking a colleague's own
    thread in that workspace is rejected before snapshot or any write runs."""
    source_meta = _colleague_source_meta()
    monkeypatch.setattr(
        dalton_settings,
        "is_dalton_supabase_auth_enabled",
        create_autospec(dalton_settings.is_dalton_supabase_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        dalton_settings,
        "is_colleague_dispatch_enabled",
        create_autospec(dalton_settings.is_colleague_dispatch_enabled, return_value=True),
    )
    req_ws_access = create_autospec(
        dalton_sharing.require_workspace_access,
        side_effect=HTTPException(status_code=404, detail="Workspace not found"),
    )
    monkeypatch.setattr(dalton_sharing, "require_workspace_access", req_ws_access)

    get_meta = create_autospec(threads_read.get_thread_auth_meta, return_value=source_meta)
    take_snap = create_autospec(fork_service.take_snapshot)
    create_thr = create_autospec(fork_service.create_thread)

    with (
        patch.object(threads_read, "get_thread_auth_meta", get_meta),
        patch.object(
            sw_access,
            "_dalton_external_outside",
            create_autospec(sw_access._dalton_external_outside, return_value=False),
        ),
        patch.object(fork_service, "take_snapshot", take_snap),
        patch.object(fork_service, "create_thread", create_thr),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await fork_service.fork_thread(
                ForkRequest(
                    source_thread_id=SOURCE_THREAD_ID,
                    cut=ThroughTurn(0),
                    user_id=COLLEAGUE_ID,
                )
            )

    assert exc_info.value.status_code == 404
    req_ws_access.assert_awaited_once_with(
        WORKSPACE_ID, COLLEAGUE_ID, channel="web", need="write", conn=None
    )
    take_snap.assert_not_awaited()
    create_thr.assert_not_awaited()


@pytest.mark.asyncio
async def test_fork_refused_when_colleague_workspace_downgraded_to_read_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Downgrading a colleague's workspace sharing to read-only (403) refuses fork
    without writing a thread row."""
    source_meta = _colleague_source_meta()
    monkeypatch.setattr(
        dalton_settings,
        "is_dalton_supabase_auth_enabled",
        create_autospec(dalton_settings.is_dalton_supabase_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        dalton_settings,
        "is_colleague_dispatch_enabled",
        create_autospec(dalton_settings.is_colleague_dispatch_enabled, return_value=True),
    )
    req_ws_access = create_autospec(
        dalton_sharing.require_workspace_access,
        side_effect=HTTPException(status_code=403, detail="Forbidden"),
    )
    monkeypatch.setattr(dalton_sharing, "require_workspace_access", req_ws_access)

    take_snap = create_autospec(fork_service.take_snapshot)
    create_thr = create_autospec(fork_service.create_thread)

    with (
        patch.object(
            threads_read,
            "get_thread_auth_meta",
            create_autospec(threads_read.get_thread_auth_meta, return_value=source_meta),
        ),
        patch.object(
            sw_access,
            "_dalton_external_outside",
            create_autospec(sw_access._dalton_external_outside, return_value=False),
        ),
        patch.object(fork_service, "take_snapshot", take_snap),
        patch.object(fork_service, "create_thread", create_thr),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await fork_service.fork_thread(
                ForkRequest(
                    source_thread_id=SOURCE_THREAD_ID,
                    cut=ThroughTurn(0),
                    user_id=COLLEAGUE_ID,
                )
            )

    assert exc_info.value.status_code == 403
    take_snap.assert_not_awaited()
    create_thr.assert_not_awaited()


@pytest.mark.asyncio
async def test_fork_refused_when_colleague_dispatch_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When colleague_dispatch is disabled, forking in a colleague's workspace
    checks read access first and raises 403 matching turn_runtime."""
    source_meta = _colleague_source_meta()
    monkeypatch.setattr(
        dalton_settings,
        "is_dalton_supabase_auth_enabled",
        create_autospec(dalton_settings.is_dalton_supabase_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        dalton_settings,
        "is_colleague_dispatch_enabled",
        create_autospec(dalton_settings.is_colleague_dispatch_enabled, return_value=False),
    )
    req_ws_access = create_autospec(
        dalton_sharing.require_workspace_access,
        return_value={"workspace_id": WORKSPACE_ID, "user_id": OWNER_ID},
    )
    monkeypatch.setattr(dalton_sharing, "require_workspace_access", req_ws_access)

    with (
        patch.object(
            threads_read,
            "get_thread_auth_meta",
            create_autospec(threads_read.get_thread_auth_meta, return_value=source_meta),
        ),
        patch.object(
            sw_access,
            "_dalton_external_outside",
            create_autospec(sw_access._dalton_external_outside, return_value=False),
        ),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await fork_service.fork_thread(
                ForkRequest(
                    source_thread_id=SOURCE_THREAD_ID,
                    cut=ThroughTurn(0),
                    user_id=COLLEAGUE_ID,
                )
            )

    assert exc_info.value.status_code == 403
    req_ws_access.assert_awaited_once_with(
        WORKSPACE_ID, COLLEAGUE_ID, channel="web", need="read", conn=None
    )


@pytest.mark.asyncio
async def test_fork_with_write_permission_records_caller_as_user_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the colleague still has write access to the colleague workspace,
    the forked thread row records user_id=caller (starter) and dispatched_by."""
    source_meta = _colleague_source_meta()
    monkeypatch.setattr(
        dalton_settings,
        "is_dalton_supabase_auth_enabled",
        create_autospec(dalton_settings.is_dalton_supabase_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        dalton_settings,
        "is_colleague_dispatch_enabled",
        create_autospec(dalton_settings.is_colleague_dispatch_enabled, return_value=True),
    )
    req_ws_access = create_autospec(
        dalton_sharing.require_workspace_access,
        return_value={"workspace_id": WORKSPACE_ID, "user_id": OWNER_ID},
    )
    monkeypatch.setattr(dalton_sharing, "require_workspace_access", req_ws_access)
    dispatched_meta = {
        "user_id": COLLEAGUE_ID,
        "name": "Colleague",
        "email": "colleague@example.com",
        "channel": "web",
    }
    monkeypatch.setattr(
        dalton_sharing,
        "build_dispatched_by_meta",
        create_autospec(dalton_sharing.build_dispatched_by_meta, return_value=dispatched_meta),
    )

    fake_conn = _FakeConn()
    create_thr = create_autospec(fork_service.create_thread, return_value={"thread_index": 2})

    with (
        patch.object(
            threads_read,
            "get_thread_auth_meta",
            create_autospec(threads_read.get_thread_auth_meta, return_value=source_meta),
        ),
        patch.object(
            threads_read,
            "read_thread_subagents_allowed",
            create_autospec(threads_read.read_thread_subagents_allowed, return_value=None),
        ),
        patch.object(
            sw_access,
            "_dalton_external_outside",
            create_autospec(sw_access._dalton_external_outside, return_value=False),
        ),
        patch.object(
            fork_service,
            "take_snapshot",
            create_autospec(fork_service.take_snapshot, return_value=_make_snapshot()),
        ),
        patch.object(
            fork_service,
            "_plan",
            create_autospec(fork_service._plan, return_value=_make_plan()),
        ),
        patch.object(
            writer_guard,
            "guard_enabled",
            create_autospec(writer_guard.guard_enabled, return_value=True),
        ),
        patch.object(fork_service, "get_db_connection", _make_fake_conn_cm(fake_conn)),
        patch.object(
            purge_fence,
            "assert_fork_source_not_purging_tx",
            create_autospec(purge_fence.assert_fork_source_not_purging_tx, return_value=None),
        ),
        patch.object(
            purge_fence,
            "copy_personal_integration_state_for_fork_tx",
            create_autospec(
                purge_fence.copy_personal_integration_state_for_fork_tx, return_value=None
            ),
        ),
        patch.object(
            fork_service,
            "_hold_source",
            create_autospec(fork_service._hold_source, return_value=None),
        ),
        patch.object(
            thread_fork,
            "check_source",
            create_autospec(thread_fork.check_source, return_value=None),
        ),
        patch.object(
            fork_service,
            "_write_checkpoints",
            create_autospec(fork_service._write_checkpoints, return_value=None),
        ),
        patch.object(fork_service, "create_thread", create_thr),
        patch.object(
            thread_fork,
            "write_tasks",
            create_autospec(thread_fork.write_tasks, return_value=None),
        ),
        patch.object(
            thread_fork,
            "finish_thread",
            create_autospec(thread_fork.finish_thread, return_value=None),
        ),
        patch.object(
            thread_fork,
            "hold_thread_row",
            create_autospec(thread_fork.hold_thread_row, return_value=None),
        ),
        patch.object(
            fork_materialize,
            "read_cut",
            create_autospec(fork_materialize.read_cut, return_value=None),
        ),
    ):
        result = await fork_service.fork_thread(
            ForkRequest(
                source_thread_id=SOURCE_THREAD_ID,
                cut=ThroughTurn(0),
                user_id=COLLEAGUE_ID,
                platform="web",
            )
        )

    assert result.thread_id
    assert req_ws_access.await_count == 2
    create_thr.assert_awaited_once()
    kwargs = create_thr.await_args.kwargs
    assert kwargs["user_id"] == COLLEAGUE_ID
    assert kwargs["created_by"] is None
    assert kwargs["metadata"]["dispatched_by"] == dispatched_meta
    assert kwargs["metadata"]["fork"]["by"] == COLLEAGUE_ID


@pytest.mark.asyncio
async def test_fork_aborts_if_colleague_sharing_revoked_mid_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If sharing is revoked between the initial check and transaction commit,
    the commit-time re-check raises and prevents committing the fork."""
    source_meta = _colleague_source_meta()
    monkeypatch.setattr(
        dalton_settings,
        "is_dalton_supabase_auth_enabled",
        create_autospec(dalton_settings.is_dalton_supabase_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        dalton_settings,
        "is_colleague_dispatch_enabled",
        create_autospec(dalton_settings.is_colleague_dispatch_enabled, return_value=True),
    )
    req_ws_access = create_autospec(
        dalton_sharing.require_workspace_access,
        side_effect=[
            {"workspace_id": WORKSPACE_ID, "user_id": OWNER_ID},
            HTTPException(status_code=404, detail="Workspace not found"),
        ],
    )
    monkeypatch.setattr(dalton_sharing, "require_workspace_access", req_ws_access)
    monkeypatch.setattr(
        dalton_sharing,
        "build_dispatched_by_meta",
        create_autospec(dalton_sharing.build_dispatched_by_meta, return_value=None),
    )

    fake_conn = _FakeConn()

    with (
        patch.object(
            threads_read,
            "get_thread_auth_meta",
            create_autospec(threads_read.get_thread_auth_meta, return_value=source_meta),
        ),
        patch.object(
            threads_read,
            "read_thread_subagents_allowed",
            create_autospec(threads_read.read_thread_subagents_allowed, return_value=None),
        ),
        patch.object(
            sw_access,
            "_dalton_external_outside",
            create_autospec(sw_access._dalton_external_outside, return_value=False),
        ),
        patch.object(
            fork_service,
            "take_snapshot",
            create_autospec(fork_service.take_snapshot, return_value=_make_snapshot()),
        ),
        patch.object(
            fork_service,
            "_plan",
            create_autospec(fork_service._plan, return_value=_make_plan()),
        ),
        patch.object(
            writer_guard,
            "guard_enabled",
            create_autospec(writer_guard.guard_enabled, return_value=True),
        ),
        patch.object(fork_service, "get_db_connection", _make_fake_conn_cm(fake_conn)),
        patch.object(
            purge_fence,
            "assert_fork_source_not_purging_tx",
            create_autospec(purge_fence.assert_fork_source_not_purging_tx, return_value=None),
        ),
        patch.object(
            purge_fence,
            "copy_personal_integration_state_for_fork_tx",
            create_autospec(
                purge_fence.copy_personal_integration_state_for_fork_tx, return_value=None
            ),
        ),
        patch.object(
            fork_service,
            "_hold_source",
            create_autospec(fork_service._hold_source, return_value=None),
        ),
        patch.object(
            thread_fork,
            "check_source",
            create_autospec(thread_fork.check_source, return_value=None),
        ),
        patch.object(
            fork_service,
            "_write_checkpoints",
            create_autospec(fork_service._write_checkpoints, return_value=None),
        ),
        patch.object(
            fork_service,
            "create_thread",
            create_autospec(fork_service.create_thread, return_value={"thread_index": 2}),
        ),
        patch.object(
            thread_fork,
            "write_tasks",
            create_autospec(thread_fork.write_tasks, return_value=None),
        ),
        patch.object(
            thread_fork,
            "finish_thread",
            create_autospec(thread_fork.finish_thread, return_value=None),
        ),
        patch.object(
            thread_fork,
            "hold_thread_row",
            create_autospec(thread_fork.hold_thread_row, return_value=None),
        ),
        patch.object(
            fork_materialize,
            "read_cut",
            create_autospec(fork_materialize.read_cut, return_value=None),
        ),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await fork_service.fork_thread(
                ForkRequest(
                    source_thread_id=SOURCE_THREAD_ID,
                    cut=ThroughTurn(0),
                    user_id=COLLEAGUE_ID,
                )
            )

    assert exc_info.value.status_code == 404
    assert req_ws_access.await_count == 2


@pytest.mark.asyncio
async def test_fork_admit_rejects_revoked_colleague_before_credit_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In platform mode, fork._admit checks colleague workspace write permission
    before hitting the credit gate."""
    from src.server.dependencies import usage_limits

    source_meta = _colleague_source_meta()
    monkeypatch.setattr(fork_app, "HOST_MODE", "platform")
    monkeypatch.setattr(
        dalton_settings,
        "is_dalton_supabase_auth_enabled",
        create_autospec(dalton_settings.is_dalton_supabase_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        dalton_settings,
        "is_colleague_dispatch_enabled",
        create_autospec(dalton_settings.is_colleague_dispatch_enabled, return_value=True),
    )
    req_ws_access = create_autospec(
        dalton_sharing.require_workspace_access,
        side_effect=HTTPException(status_code=404, detail="Workspace not found"),
    )
    monkeypatch.setattr(dalton_sharing, "require_workspace_access", req_ws_access)
    enforce_credit = create_autospec(usage_limits.enforce_credit_limit)

    with (
        patch.object(
            threads_read,
            "get_thread_auth_meta",
            create_autospec(threads_read.get_thread_auth_meta, return_value=source_meta),
        ),
        patch.object(
            sw_access,
            "_dalton_external_outside",
            create_autospec(sw_access._dalton_external_outside, return_value=False),
        ),
        patch.object(usage_limits, "enforce_credit_limit", enforce_credit),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await fork_app._admit(SOURCE_THREAD_ID, COLLEAGUE_ID, "web")

    assert exc_info.value.status_code == 404
    enforce_credit.assert_not_awaited()


@pytest.mark.asyncio
async def test_colleague_fork_succeeds_with_single_connection_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With a DB pool of size 1, a colleague with rw access can fork their thread
    without deadlocking/timing out on a second pool checkout inside the fork
    transaction."""
    import psycopg.pq

    from src.config import settings as app_settings
    from src.dalton import invites as dalton_invites
    from src.server.database import pool as db_pool

    colleague_email = "colleague@example.com"
    owner_email = "owner@example.com"
    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")
    monkeypatch.setenv("DALTON_ALLOWED_EMAILS", f"{owner_email},{colleague_email}")
    monkeypatch.setenv("DALTON_COLLEAGUE_DISPATCH_ENABLED", "1")
    dalton_invites.invalidate_team_members_cache()

    source_meta = _colleague_source_meta()
    users_by_id = {
        COLLEAGUE_ID: {
            "user_id": COLLEAGUE_ID,
            "email": colleague_email,
            "name": "Colleague User",
        },
        OWNER_ID: {
            "user_id": OWNER_ID,
            "email": owner_email,
            "name": "Owner User",
        },
    }
    workspace_row = {
        "workspace_id": WORKSPACE_ID,
        "user_id": OWNER_ID,
        "name": "Owner Workspace",
        "status": "running",
        "is_home": False,
        "config": {},
    }
    sharing_row = {
        "workspace_id": WORKSPACE_ID,
        "cos_access": "rw",
        "web_access": "rw",
        "updated_by": OWNER_ID,
        "updated_at": None,
    }

    class _FakeCursor:
        def __init__(self) -> None:
            self._one: Any = None
            self._all: list[Any] = []

        async def __aenter__(self) -> _FakeCursor:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def execute(self, sql: str, params: Any = None) -> None:
            norm = " ".join(sql.lower().split())
            if "from conversation_threads" in norm and "join workspaces" in norm:
                self._one = dict(source_meta)
            elif "from dalton_user_roles" in norm:
                self._one = {"tier": "internal"}
            elif "from users" in norm:
                uid = str(params[-1]) if params else ""
                self._one = {**users_by_id[uid], "tier": "internal"} if uid in users_by_id else None
            elif "from workspaces" in norm:
                self._one = dict(workspace_row)
            elif "from dalton_workspace_sharing" in norm:
                self._one = dict(sharing_row)
            elif "from dalton_members" in norm:
                self._all = []
            else:
                self._one = None
                self._all = []

        async def fetchone(self) -> Any:
            return self._one

        async def fetchall(self) -> list[Any]:
            return list(self._all)

    class _FakeConnInfo:
        transaction_status = psycopg.pq.TransactionStatus.IDLE

    class _SingleSlotConn:
        info = _FakeConnInfo()

        def cursor(self, **kwargs: Any) -> _FakeCursor:
            return _FakeCursor()

        @asynccontextmanager
        async def transaction(self):
            yield self

    class _SingleSlotPool:
        closed = False

        def __init__(self) -> None:
            self.in_use = 0
            self.max_concurrent = 0

        @asynccontextmanager
        async def connection(self, timeout: float = 10):
            if self.in_use >= 1:
                raise TimeoutError(
                    "Single-connection pool exhausted: nested connection checkout inside transaction"
                )
            self.in_use += 1
            self.max_concurrent = max(self.max_concurrent, self.in_use)
            try:
                yield _SingleSlotConn()
            finally:
                self.in_use -= 1

    single_pool = _SingleSlotPool()
    monkeypatch.setattr(
        db_pool,
        "get_or_create_pool",
        create_autospec(db_pool.get_or_create_pool, return_value=single_pool),
    )

    create_thr = create_autospec(fork_service.create_thread, return_value={"thread_index": 2})

    with (
        patch.object(
            threads_read,
            "read_thread_subagents_allowed",
            create_autospec(threads_read.read_thread_subagents_allowed, return_value=None),
        ),
        patch.object(
            fork_service,
            "take_snapshot",
            create_autospec(fork_service.take_snapshot, return_value=_make_snapshot()),
        ),
        patch.object(
            fork_service,
            "_plan",
            create_autospec(fork_service._plan, return_value=_make_plan()),
        ),
        patch.object(
            writer_guard,
            "guard_enabled",
            create_autospec(writer_guard.guard_enabled, return_value=True),
        ),
        patch.object(
            fork_service,
            "_hold_source",
            create_autospec(fork_service._hold_source, return_value=None),
        ),
        patch.object(
            thread_fork,
            "check_source",
            create_autospec(thread_fork.check_source, return_value=None),
        ),
        patch.object(
            fork_service,
            "_write_checkpoints",
            create_autospec(fork_service._write_checkpoints, return_value=None),
        ),
        patch.object(fork_service, "create_thread", create_thr),
        patch.object(
            thread_fork,
            "write_tasks",
            create_autospec(thread_fork.write_tasks, return_value=None),
        ),
        patch.object(
            thread_fork,
            "finish_thread",
            create_autospec(thread_fork.finish_thread, return_value=None),
        ),
        patch.object(
            thread_fork,
            "hold_thread_row",
            create_autospec(thread_fork.hold_thread_row, return_value=None),
        ),
        patch.object(
            fork_materialize,
            "read_cut",
            create_autospec(fork_materialize.read_cut, return_value=None),
        ),
    ):
        result = await fork_service.fork_thread(
            ForkRequest(
                source_thread_id=SOURCE_THREAD_ID,
                cut=ThroughTurn(0),
                user_id=COLLEAGUE_ID,
                platform="web",
            )
        )

    assert result.thread_id
    assert single_pool.max_concurrent == 1
    assert single_pool.in_use == 0
    create_thr.assert_awaited_once()
    kwargs = create_thr.await_args.kwargs
    assert kwargs["user_id"] == COLLEAGUE_ID
    assert kwargs["metadata"]["dispatched_by"] == {
        "user_id": COLLEAGUE_ID,
        "name": "Colleague User",
        "email": colleague_email,
        "channel": "web",
    }


@pytest.mark.asyncio
async def test_carried_lane_readable_false_when_colleague_workspace_revoked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CarriedLane.readable returns False when a colleague lost read access to the holder's workspace."""
    from src.dalton.services import purge_fence
    from src.server.database.conversation import thread_reach
    from src.server.services.forks import tasks as fork_tasks
    from src.server.services.forks.model import BorrowedTask

    source_meta = _colleague_source_meta()
    lane = fork_tasks.CarriedLane(
        thread_id="fork-thread-1",
        task=BorrowedTask(
            task_id="t-1",
            thread_id=SOURCE_THREAD_ID,
            checkpoint_id="cp-1",
            runs={"r-fork": "r-src"},
        ),
        by=COLLEAGUE_ID,
    )
    monkeypatch.setattr(
        dalton_settings,
        "is_dalton_multiuser_auth_enabled",
        create_autospec(dalton_settings.is_dalton_multiuser_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        dalton_sharing,
        "require_workspace_access",
        create_autospec(
            dalton_sharing.require_workspace_access,
            side_effect=HTTPException(status_code=403, detail="revoked"),
        ),
    )
    with (
        patch.object(
            thread_reach,
            "is_live",
            create_autospec(thread_reach.is_live, return_value=True),
        ),
        patch.object(
            threads_read,
            "get_thread_auth_meta",
            create_autospec(threads_read.get_thread_auth_meta, return_value=source_meta),
        ),
        patch.object(
            fork_tasks,
            "reaches",
            create_autospec(fork_tasks.reaches, return_value=True),
        ),
        patch.object(
            purge_fence,
            "is_thread_purging_for_read",
            create_autospec(purge_fence.is_thread_purging_for_read, return_value=False),
        ),
    ):
        assert await lane.readable(conn=_FakeConn()) is False


@pytest.mark.asyncio
async def test_carried_lane_readable_false_when_source_thread_purging(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CarriedLane.readable returns False when the holder thread has an active personal data purge."""
    from src.dalton.services import purge_fence
    from src.server.database.conversation import thread_reach
    from src.server.services.forks import tasks as fork_tasks
    from src.server.services.forks.model import BorrowedTask

    lane = fork_tasks.CarriedLane(
        thread_id="fork-thread-2",
        task=BorrowedTask(
            task_id="t-2",
            thread_id=SOURCE_THREAD_ID,
            checkpoint_id="cp-2",
            runs={"r-fork": "r-src"},
        ),
        by=OWNER_ID,
    )
    monkeypatch.setattr(
        dalton_settings,
        "is_dalton_multiuser_auth_enabled",
        create_autospec(dalton_settings.is_dalton_multiuser_auth_enabled, return_value=False),
    )
    with (
        patch.object(
            thread_reach,
            "is_live",
            create_autospec(thread_reach.is_live, return_value=True),
        ),
        patch.object(
            fork_tasks,
            "reaches",
            create_autospec(fork_tasks.reaches, return_value=True),
        ),
        patch.object(
            purge_fence,
            "is_thread_purging_for_read",
            create_autospec(purge_fence.is_thread_purging_for_read, return_value=True),
        ),
    ):
        assert await lane.readable() is False


@pytest.mark.asyncio
async def test_carry_task_lane_raises_lane_gone_when_purge_generation_moves() -> None:
    """carry_task_lane aborts with LaneGone before writing checkpoints if the purge fence trips."""
    from contextlib import asynccontextmanager

    from src.dalton.services import purge_fence
    from src.server.database import pool as db_pool
    from src.server.services.forks import tasks as fork_tasks
    from src.server.services.forks.model import BorrowedTask
    from src.server.services.history.reader import CheckpointHistoryReader

    lane = fork_tasks.CarriedLane(
        thread_id="fork-thread-3",
        task=BorrowedTask(
            task_id="t-3",
            thread_id=SOURCE_THREAD_ID,
            checkpoint_id="cp-3",
            runs={"r-fork": "r-src"},
        ),
        by=OWNER_ID,
    )
    fake_conn = _FakeConn()

    @asynccontextmanager
    async def _fake_db_conn():
        yield fake_conn

    fake_reader = create_autospec(CheckpointHistoryReader, instance=True)
    fake_reader.alatest_checkpoint_id.return_value = None
    write_snap = create_autospec(thread_fork.write_snapshot)

    with (
        patch.object(
            fork_tasks,
            "carried_lane",
            create_autospec(fork_tasks.carried_lane, return_value=lane),
        ),
        patch.object(
            CheckpointHistoryReader,
            "get_instance",
            create_autospec(CheckpointHistoryReader.get_instance, return_value=fake_reader),
        ),
        patch.object(db_pool, "get_db_connection", side_effect=_fake_db_conn),
        patch.object(
            thread_fork,
            "hold_thread_row",
            create_autospec(thread_fork.hold_thread_row, return_value=None),
        ),
        patch.object(
            fork_tasks.CarriedLane,
            "readable",
            create_autospec(fork_tasks.CarriedLane.readable, return_value=True),
        ),
        patch.object(
            purge_fence,
            "read_expected_purge_generation",
            create_autospec(purge_fence.read_expected_purge_generation, return_value=1),
        ),
        patch.object(
            fork_materialize,
            "read_lane",
            create_autospec(fork_materialize.read_lane, return_value=object()),
        ),
        patch.object(
            purge_fence,
            "verify_writeback_fence_tx",
            create_autospec(purge_fence.verify_writeback_fence_tx, return_value=False),
        ),
        patch.object(thread_fork, "write_snapshot", write_snap),
    ):
        with pytest.raises(fork_tasks.LaneGone):
            await fork_tasks.carry_task_lane("fork-thread-3", "t-3")

    write_snap.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("auth_mode", ["local", "supabase"])
async def test_colleague_fork_task_resume_succeeds_with_single_connection_pool(
    monkeypatch: pytest.MonkeyPatch,
    auth_mode: str,
) -> None:
    """sync15a r2 #6: Resuming a carried fork task with a DB pool of size 1 passes
    ``conn`` from ``CarriedLane.readable`` through ``reaches()`` to ``thread_access``,
    preventing nested pool exhaustion in Dalton role/sharing queries."""
    from types import SimpleNamespace

    import psycopg.pq

    from src.config import settings as app_settings
    from src.dalton import invites as dalton_invites
    from src.dalton.services import purge_fence
    from src.server.database import pool as db_pool
    from src.server.services.forks import tasks as fork_tasks
    from src.server.services.forks.model import BorrowedTask
    from src.server.services.history.reader import CheckpointHistoryReader

    colleague_email = "colleague@example.com"
    owner_email = "owner@example.com"
    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", auth_mode)
    if auth_mode == "supabase":
        monkeypatch.setenv("DALTON_ALLOWED_EMAILS", f"{owner_email},{colleague_email}")
        monkeypatch.setenv("DALTON_COLLEAGUE_DISPATCH_ENABLED", "1")
    dalton_invites.invalidate_team_members_cache()

    source_meta = _colleague_source_meta(
        user_id=COLLEAGUE_ID,
        workspace_owner_id=OWNER_ID if auth_mode == "supabase" else COLLEAGUE_ID,
    )
    users_by_id = {
        COLLEAGUE_ID: {
            "user_id": COLLEAGUE_ID,
            "email": colleague_email,
            "name": "Colleague User",
        },
        OWNER_ID: {
            "user_id": OWNER_ID,
            "email": owner_email,
            "name": "Owner User",
        },
    }
    workspace_row = {
        "workspace_id": WORKSPACE_ID,
        "user_id": OWNER_ID if auth_mode == "supabase" else COLLEAGUE_ID,
        "name": "Target Workspace",
        "status": "running",
        "is_home": False,
        "config": {},
    }
    sharing_row = {
        "workspace_id": WORKSPACE_ID,
        "cos_access": "rw",
        "web_access": "rw",
        "updated_by": OWNER_ID,
        "updated_at": None,
    }

    class _FakeCursor:
        def __init__(self, *, is_dict: bool = False) -> None:
            self._is_dict = is_dict
            self._one: Any = None
            self._all: list[Any] = []

        async def __aenter__(self) -> _FakeCursor:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def execute(self, sql: str, params: Any = None) -> None:
            norm = " ".join(sql.lower().split())
            if "select 1 from conversation_threads" in norm:
                self._one = (1,) if not self._is_dict else {"?column?": 1}
            elif "from conversation_threads" in norm and "join workspaces" in norm:
                self._one = dict(source_meta)
            elif "from dalton_user_roles" in norm:
                self._one = {"tier": "internal"} if self._is_dict else ("internal",)
            elif "from users" in norm:
                uid = str(params[-1]) if params else ""
                self._one = dict(users_by_id[uid]) if uid in users_by_id else None
            elif "from workspaces" in norm:
                self._one = dict(workspace_row)
            elif "from dalton_workspace_sharing" in norm:
                self._one = dict(sharing_row)
            elif "from dalton_members" in norm:
                self._all = []
            elif "personal_purge_in_progress" in norm or "personal_purge_generation" in norm:
                self._one = {
                    "personal_purge_in_progress": False,
                    "personal_purge_generation": 0,
                }
            else:
                self._one = None
                self._all = []

        async def fetchone(self) -> Any:
            return self._one

        async def fetchall(self) -> list[Any]:
            return list(self._all)

    class _FakeConnInfo:
        transaction_status = psycopg.pq.TransactionStatus.IDLE

    class _SingleSlotConn:
        info = _FakeConnInfo()

        def cursor(self, **kwargs: Any) -> _FakeCursor:
            return _FakeCursor(is_dict=kwargs.get("row_factory") is not None)

        @asynccontextmanager
        async def transaction(self):
            yield self

    class _SingleSlotPool:
        closed = False

        def __init__(self) -> None:
            self.in_use = 0
            self.max_concurrent = 0
            self.checkouts = 0
            self.nested_attempts = 0

        @asynccontextmanager
        async def connection(self, timeout: float = 10):
            if self.in_use >= 1:
                self.nested_attempts += 1
                raise TimeoutError(
                    "Single-connection pool exhausted: nested connection checkout inside transaction"
                )
            self.in_use += 1
            self.checkouts += 1
            self.max_concurrent = max(self.max_concurrent, self.in_use)
            try:
                yield _SingleSlotConn()
            finally:
                self.in_use -= 1

    single_pool = _SingleSlotPool()
    monkeypatch.setattr(
        db_pool,
        "get_or_create_pool",
        create_autospec(db_pool.get_or_create_pool, return_value=single_pool),
    )

    lane = fork_tasks.CarriedLane(
        thread_id="fork-thread-resume",
        task=BorrowedTask(
            task_id="t-resume",
            thread_id=SOURCE_THREAD_ID,
            checkpoint_id="cp-resume",
            runs={"r-fork": "r-src"},
        ),
        by=COLLEAGUE_ID,
    )
    fake_reader = create_autospec(CheckpointHistoryReader, instance=True)
    fake_reader.alatest_checkpoint_id.return_value = None
    fake_checkpoint = SimpleNamespace(checkpoint_ns="task:t-resume")
    fake_cp_conn = _FakeConn()
    write_snap = create_autospec(thread_fork.write_snapshot, return_value=None)
    copy_blobs = create_autospec(thread_fork.copy_blobs, return_value=None)

    @asynccontextmanager
    async def _fake_lane_conn(fence: Any, thread_id: str, checkpoint_ns: str):
        yield fake_cp_conn

    with (
        patch.object(
            fork_tasks,
            "carried_lane",
            create_autospec(fork_tasks.carried_lane, return_value=lane),
        ),
        patch.object(
            CheckpointHistoryReader,
            "get_instance",
            create_autospec(CheckpointHistoryReader.get_instance, return_value=fake_reader),
        ),
        patch.object(
            thread_fork,
            "hold_thread_row",
            create_autospec(thread_fork.hold_thread_row, return_value=None),
        ),
        patch.object(
            fork_materialize,
            "read_lane",
            create_autospec(fork_materialize.read_lane, return_value=fake_checkpoint),
        ),
        patch.object(
            purge_fence,
            "read_expected_purge_generation",
            create_autospec(purge_fence.read_expected_purge_generation, return_value=0),
        ),
        patch.object(
            purge_fence,
            "verify_writeback_fence_tx",
            create_autospec(purge_fence.verify_writeback_fence_tx, return_value=True),
        ),
        patch.object(fork_tasks, "_lane_connection", side_effect=_fake_lane_conn),
        patch.object(thread_fork, "write_snapshot", write_snap),
        patch.object(thread_fork, "copy_blobs", copy_blobs),
    ):
        await fork_tasks.carry_task_lane("fork-thread-resume", "t-resume")

    assert single_pool.nested_attempts == 0
    assert single_pool.checkouts == 1
    assert single_pool.max_concurrent == 1
    assert single_pool.in_use == 0
    write_snap.assert_awaited_once_with(fake_cp_conn, "fork-thread-resume", fake_checkpoint)
    copy_blobs.assert_awaited_once_with(
        fake_cp_conn,
        source_thread_id=SOURCE_THREAD_ID,
        target_thread_id="fork-thread-resume",
        cut=fake_checkpoint,
    )


@pytest.mark.asyncio
async def test_org_shared_workspace_fork_task_resume_succeeds_with_single_connection_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """sync15a r3 #6: Resuming a carried fork task in an upstream organization shared
    workspace with a DB pool of size 1 passes ``conn`` through ``thread_access`` into
    ``shared_access`` (``get_shared_workspace``, ``caller_seat``/``get_user_preferences``,
    ``get_member_role``) and ``thread_reach.hidden``, avoiding nested pool exhaustion."""
    from types import SimpleNamespace

    import psycopg.pq

    from src.config import features as features_cfg
    from src.config import settings as app_settings
    from src.dalton.services import purge_fence
    from src.server.database import pool as db_pool
    from src.server.services import account as account_svc
    from src.server.services import features as features_svc
    from src.server.services import membership as membership_svc
    from src.server.services.account_contract import Account, Org
    from src.server.services.forks import tasks as fork_tasks
    from src.server.services.forks.model import BorrowedTask
    from src.server.services.history.reader import CheckpointHistoryReader
    from src.utils.cache import redis_cache

    holder_id = "shared-holder-1111"
    org_id = "org-1111"
    monkeypatch.setattr(app_settings, "HOST_MODE", "oss")
    monkeypatch.setenv("DALTON_AUTH_MODE", "oss")
    orig_system_flag = features_cfg.system_flag

    def _enabled_shared_flag(key: str):
        if key in ("teams", "shared_workspaces"):
            return features_cfg.SystemFlag(
                enabled=True,
                gate=features_cfg.FeatureGate.GRANT,
                min_tier=None,
            )
        return orig_system_flag(key)

    monkeypatch.setattr(features_cfg, "system_flag", _enabled_shared_flag)

    source_meta = _colleague_source_meta(
        user_id=holder_id,
        workspace_owner_id=holder_id,
    )
    executed_queries: list[str] = []

    class _FakeCursor:
        def __init__(self, *, is_dict: bool = False) -> None:
            self._is_dict = is_dict
            self._one: Any = None
            self._all: list[Any] = []

        async def __aenter__(self) -> _FakeCursor:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def execute(self, sql: str, params: Any = None) -> None:
            norm = " ".join(sql.lower().split())
            executed_queries.append(norm)
            if "select 1 from conversation_threads" in norm:
                self._one = (1,) if not self._is_dict else {"?column?": 1}
            elif "from conversation_threads t join workspaces w" in norm and "any(" in norm:
                # thread_reach.hidden(): return the source thread as visible
                self._all = [(SOURCE_THREAD_ID,)]
            elif "from conversation_threads" in norm and "join workspaces" in norm:
                self._one = dict(source_meta)
            elif "from shared_workspaces s" in norm:
                self._one = (
                    WORKSPACE_ID,
                    holder_id,
                    org_id,
                    False,
                    OWNER_ID,
                    "members",
                    None,
                    True,
                )
            elif "from shared_workspace_members" in norm:
                self._one = ("member",)
            elif "from user_preferences" in norm:
                self._one = {"other_preference": {}}
            elif "personal_purge_in_progress" in norm or "personal_purge_generation" in norm:
                self._one = {
                    "personal_purge_in_progress": False,
                    "personal_purge_generation": 0,
                }
            else:
                self._one = None
                self._all = []

        async def fetchone(self) -> Any:
            return self._one

        async def fetchall(self) -> list[Any]:
            return list(self._all)

    class _FakeConnInfo:
        transaction_status = psycopg.pq.TransactionStatus.IDLE

    class _SingleSlotConn:
        info = _FakeConnInfo()

        def cursor(self, **kwargs: Any) -> _FakeCursor:
            return _FakeCursor(is_dict=kwargs.get("row_factory") is not None)

        @asynccontextmanager
        async def transaction(self):
            yield self

    class _SingleSlotPool:
        closed = False

        def __init__(self) -> None:
            self.in_use = 0
            self.max_concurrent = 0
            self.checkouts = 0
            self.nested_attempts = 0

        @asynccontextmanager
        async def connection(self, timeout: float = 10):
            if self.in_use >= 1:
                self.nested_attempts += 1
                raise TimeoutError(
                    "Single-connection pool exhausted: nested connection checkout inside transaction"
                )
            self.in_use += 1
            self.checkouts += 1
            self.max_concurrent = max(self.max_concurrent, self.in_use)
            try:
                yield _SingleSlotConn()
            finally:
                self.in_use -= 1

    single_pool = _SingleSlotPool()
    monkeypatch.setattr(
        db_pool,
        "get_or_create_pool",
        create_autospec(db_pool.get_or_create_pool, return_value=single_pool),
    )

    org_account = Account(
        org=Org(id=org_id, name="Test Org"),
        features={"teams": True, "shared_workspaces": True},
    )
    standing = account_svc.Standing(account=org_account, sent=org_account)
    disabled_cache = SimpleNamespace(enabled=False, client=None)

    lane = fork_tasks.CarriedLane(
        thread_id="fork-thread-org-shared",
        task=BorrowedTask(
            task_id="t-org-shared",
            thread_id=SOURCE_THREAD_ID,
            checkpoint_id="cp-org-shared",
            runs={"r-fork": "r-src"},
        ),
        by=COLLEAGUE_ID,
    )
    fake_reader = create_autospec(CheckpointHistoryReader, instance=True)
    fake_reader.alatest_checkpoint_id.return_value = None
    fake_checkpoint = SimpleNamespace(checkpoint_ns="task:t-org-shared")
    fake_cp_conn = _FakeConn()
    write_snap = create_autospec(thread_fork.write_snapshot, return_value=None)
    copy_blobs = create_autospec(thread_fork.copy_blobs, return_value=None)

    @asynccontextmanager
    async def _fake_lane_conn(fence: Any, thread_id: str, checkpoint_ns: str):
        yield fake_cp_conn

    with (
        patch.object(
            membership_svc,
            "teams_door_open",
            create_autospec(membership_svc.teams_door_open, return_value=True),
        ),
        patch.object(
            account_svc,
            "read_standing",
            create_autospec(account_svc.read_standing, return_value=standing),
        ),
        patch.object(
            features_svc,
            "_access_tier",
            create_autospec(features_svc._access_tier, return_value=None),
        ),
        patch.object(
            redis_cache,
            "get_cache_client",
            create_autospec(redis_cache.get_cache_client, return_value=disabled_cache),
        ),
        patch.object(
            fork_tasks,
            "carried_lane",
            create_autospec(fork_tasks.carried_lane, return_value=lane),
        ),
        patch.object(
            CheckpointHistoryReader,
            "get_instance",
            create_autospec(CheckpointHistoryReader.get_instance, return_value=fake_reader),
        ),
        patch.object(
            thread_fork,
            "hold_thread_row",
            create_autospec(thread_fork.hold_thread_row, return_value=None),
        ),
        patch.object(
            fork_materialize,
            "read_lane",
            create_autospec(fork_materialize.read_lane, return_value=fake_checkpoint),
        ),
        patch.object(
            purge_fence,
            "read_expected_purge_generation",
            create_autospec(purge_fence.read_expected_purge_generation, return_value=0),
        ),
        patch.object(
            purge_fence,
            "verify_writeback_fence_tx",
            create_autospec(purge_fence.verify_writeback_fence_tx, return_value=True),
        ),
        patch.object(fork_tasks, "_lane_connection", side_effect=_fake_lane_conn),
        patch.object(thread_fork, "write_snapshot", write_snap),
        patch.object(thread_fork, "copy_blobs", copy_blobs),
    ):
        await fork_tasks.carry_task_lane("fork-thread-org-shared", "t-org-shared")

    assert single_pool.nested_attempts == 0
    assert single_pool.checkouts == 1
    assert single_pool.max_concurrent == 1
    assert single_pool.in_use == 0
    assert any("from shared_workspaces s" in q for q in executed_queries)
    assert any("from shared_workspace_members" in q for q in executed_queries)
    assert any("from user_preferences" in q for q in executed_queries)
    assert any("any(" in q and "conversation_threads" in q for q in executed_queries)
    write_snap.assert_awaited_once_with(
        fake_cp_conn, "fork-thread-org-shared", fake_checkpoint
    )
    copy_blobs.assert_awaited_once_with(
        fake_cp_conn,
        source_thread_id=SOURCE_THREAD_ID,
        target_thread_id="fork-thread-org-shared",
        cut=fake_checkpoint,
    )
