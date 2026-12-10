"""Real PostgreSQL tests for the internal member transfer (Lane 245 Steps 4c-4f).

A member (Dana) is moved to an admin (Ada) with "keep data". After ``transfer_db``
the thread detail and replay gates are asked, with colleague sharing on and off:

- Ada opens Dana's threads in Dana's own workspaces (Home included) and Dana's
  private thread in a shared workspace Ada was not listed in before.
- Cole, another member of that shared workspace, still cannot open the private
  thread (404); the thread Dana had shared with the workspace stays readable.
- Threads holding Dana's personal integration data keep Dana as owner.
- Dana's former Home is hidden from colleagues; a moved workspace drops the
  member's computer settings.
- With sharing off, Dana's threads in a colleague's workspace stay hers (counted);
  a private thread in a shared workspace of an organization Ada has no seat in
  stays as it was (counted).
- Workspace and automation names Ada already holds get free spellings.
- A fence failure at the end of ``transfer_db`` rolls everything back, the new
  member row included.

- ``transfer_store`` moves Dana's memos and the memory of the workspaces Ada now
  holds to Ada's store label (a clashing key under a ``from-`` name), leaves her
  personal memory and the memo listing for Step 4f, and moves nothing twice.

- ``retire_source_user`` (4f), run on from ``transfer_db``: the personal
  integration threads and Dana's ``store`` rows, computer, unreferenced
  attachment and ``users`` row are deleted; every other thread, the attachment and
  large upload a transferred thread names, and the memo original 4e moved stay;
  transferred automations come back from the Phase 1 snapshot. A retry after the
  last transaction failed works from the frozen plan, a stale generation is fenced
  out, and a recipient demoted before the step leaves everything in place.

The 4d and 4e tests stop at ``retire_source_user`` (``park_at_retire``).

Also covers the Step 4c SQL: the transfer claim and the per-computer backup record.
"""

from __future__ import annotations

import uuid
from contextlib import ExitStack, asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec, patch

import psycopg
import pytest
import pytest_asyncio
from fastapi import HTTPException
from psycopg.rows import dict_row, tuple_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

import src.dalton.database.member_transfer_sql as transfer_sql
import src.dalton.services.member_transfer as transfer_mod
import src.server.database.pool as pool_mod
from harness.agent.wire import store_label
from src.server.database.home_workspace import get_home_workspace_id

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

ORG = "org-transfer"


@pytest_asyncio.fixture
async def live_conn(test_db_uri: str, dalton_schema, patched_get_db_connection):
    """A pool on the test's own loop, handing tuple rows by default as the app's does."""
    _ = dalton_schema
    local_pool = AsyncConnectionPool(
        conninfo=test_db_uri,
        min_size=2,
        max_size=8,
        check=AsyncConnectionPool.check_connection,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": tuple_row},
        open=False,
    )
    await local_pool.open()
    await local_pool.wait()

    @asynccontextmanager
    async def _live_conn(conn: Any = None):
        if conn is not None:
            yield conn
            return
        async with local_pool.connection(timeout=15) as owned:
            try:
                yield owned
            finally:
                if owned.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
                    await owned.rollback()

    import sys

    targets = {patched_get_db_connection, pool_mod.get_db_connection}
    holders = [
        module
        for name, module in list(sys.modules.items())
        if name.startswith(("src.", "harness."))
        and getattr(module, "get_db_connection", None) in targets
    ]
    with ExitStack() as stack:
        for module in holders:
            stack.enter_context(patch.object(module, "get_db_connection", _live_conn))
        async with _live_conn() as conn:
            await conn.execute(
                "DELETE FROM dalton_member_removals WHERE phase = 'transferring'"
            )
        try:
            yield _live_conn
        finally:
            async with _live_conn() as conn:
                await conn.execute(
                    "DELETE FROM dalton_member_removals WHERE phase = 'transferring'"
                )
            await local_pool.close()


async def _user(cur: Any, uid: str, tier: str | None, *, holder: bool = False) -> None:
    await cur.execute(
        "INSERT INTO users (user_id, email, name, auth_provider) VALUES (%s, %s, %s, %s)",
        (uid, f"{uid}@example.com", uid, "shared_workspace" if holder else "local"),
    )
    if tier:
        await cur.execute(
            "INSERT INTO dalton_user_roles (user_id, tier, granted_by) VALUES (%s, %s, 'bootstrap')",
            (uid, tier),
        )


async def _workspace(cur: Any, wid: str, owner: str, name: str, status: str = "stopped") -> None:
    from src.server.database.workspace_names import workspace_name_key

    await cur.execute(
        "INSERT INTO workspaces (workspace_id, user_id, name, name_key, dir_name, status)"
        " VALUES (%s, %s, %s, %s, %s, %s)",
        (wid, owner, name, workspace_name_key(name), name, status),
    )


async def _thread(
    cur: Any,
    workspace: str,
    index: int,
    *,
    user_id: str | None = None,
    created_by: str | None = None,
    shared: bool = False,
    personal: bool = False,
) -> str:
    tid = str(uuid.uuid4())
    await cur.execute(
        "INSERT INTO conversation_threads (conversation_thread_id, workspace_id, current_status,"
        " thread_index, title, user_id, created_by, workspace_shared_at, workspace_shared_by,"
        " has_personal_integration_data)"
        " VALUES (%s, %s, 'completed', %s, 'T', %s, %s,"
        " CASE WHEN %s THEN now() END, CASE WHEN %s THEN %s END, %s)",
        (tid, workspace, index, user_id, created_by, shared, shared, created_by, personal),
    )
    return tid


async def _seed(live_conn: Any) -> SimpleNamespace:
    tag = uuid.uuid4().hex[:8]
    s = SimpleNamespace(
        admin=f"t357-ada-{tag}",
        target=f"t357-dana-{tag}",
        colleague=f"t357-cole-{tag}",
        holder=f"shared-{uuid.uuid4()}",
        removal_id=str(uuid.uuid4()),
        own_ws=str(uuid.uuid4()),
        admin_ws=str(uuid.uuid4()),
        colleague_ws=str(uuid.uuid4()),
        shared_ws=str(uuid.uuid4()),
        other_holder=f"shared-{uuid.uuid4()}",
        other_org_ws=str(uuid.uuid4()),
    )
    s.home = get_home_workspace_id(s.target)
    async with live_conn() as conn, conn.transaction(), conn.cursor() as cur:
        await _user(cur, s.admin, "admin")
        await _user(cur, s.target, "internal")
        await _user(cur, s.colleague, "internal")
        await _user(cur, s.holder, None, holder=True)
        await _user(cur, s.other_holder, None, holder=True)
        await _workspace(cur, s.own_ws, s.target, "Research")
        await _workspace(cur, s.admin_ws, s.admin, "Research")
        await _workspace(cur, s.home, s.target, "Home", status="unbound")
        await _workspace(cur, s.colleague_ws, s.colleague, "Desk")
        await _workspace(cur, s.shared_ws, s.holder, "Semis", status="running")
        await _workspace(cur, s.other_org_ws, s.other_holder, "Elsewhere", status="running")
        await cur.execute(
            "UPDATE workspaces SET sandbox_id = 'sb-dana-ssh', config = %s::jsonb"
            " WHERE workspace_id = %s",
            (
                (
                    '{"sandbox_provider": "ssh", "sandbox_working_dir": "/home/dana/la",'
                    ' "sandbox_config_hash": "h1", "kept": 1}'
                ),
                s.own_ws,
            ),
        )
        await cur.execute(
            "INSERT INTO shared_workspaces (workspace_id, holder_id, org_id, created_by)"
            " VALUES (%s, %s, %s, %s)",
            (s.shared_ws, s.holder, ORG, s.colleague),
        )
        await cur.execute(
            "INSERT INTO shared_workspaces (workspace_id, holder_id, org_id, created_by)"
            " VALUES (%s, %s, 'org-elsewhere', %s)",
            (s.other_org_ws, s.other_holder, s.target),
        )
        for uid in (s.colleague, s.target):
            await cur.execute(
                "INSERT INTO shared_workspace_members (workspace_id, user_id, role, added_by)"
                " VALUES (%s, %s, 'member', %s)",
                (s.shared_ws, uid, s.colleague),
            )
        s.own = await _thread(cur, s.own_ws, 0, user_id=s.target)
        s.own_personal = await _thread(cur, s.own_ws, 1, user_id=s.target, personal=True)
        s.home_thread = await _thread(cur, s.home, 0, user_id=s.target)
        s.in_colleague_ws = await _thread(cur, s.colleague_ws, 0, user_id=s.target)
        s.private = await _thread(cur, s.shared_ws, 0, created_by=s.target)
        s.shared = await _thread(cur, s.shared_ws, 1, created_by=s.target, shared=True)
        s.shared_personal = await _thread(
            cur, s.shared_ws, 2, created_by=s.target, personal=True
        )
        s.other_org_private = await _thread(cur, s.other_org_ws, 0, created_by=s.target)
        for owner, file_name in ((s.target, "daily.json"), (s.admin, "daily.json")):
            await cur.execute(
                "INSERT INTO automations (automation_id, user_id, name, trigger_type,"
                " cron_expression, instruction, scope, status, file_name)"
                " VALUES (%s::uuid, %s, 'Brief', 'cron', '0 8 * * *', 'x', 'personal',"
                " 'paused', %s)",
                (str(uuid.uuid4()), owner, file_name),
            )
        await cur.execute(
            """
            INSERT INTO dalton_member_removals (
                removal_id, target_user_id, actor_user_id, mode, phase, step,
                previous_tier, email_snapshot, name_snapshot, attempt_gen
            )
            VALUES (%s::uuid, %s, %s, 'transfer_to_admin', 'transferring', 'transfer_db',
                    'internal', %s, 'Dana', 0)
            """,
            (s.removal_id, s.target, s.admin, f"{s.target}@example.com"),
        )
    return s


async def _fetch(live_conn: Any, sql: str, params: tuple) -> list[dict[str, Any]]:
    async with live_conn() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(sql, params)
        return list(await cur.fetchall())


async def _claim_and_run(live_conn: Any, removal_id: str) -> str:
    claimed = await transfer_mod.claim_next_member_transfer(worker_id="w-357")
    assert claimed is not None and claimed["removal_id"] == removal_id
    assert claimed["step"] == "transfer_db"
    return await transfer_mod.run_member_transfer_row(claimed)


@pytest.fixture
def park_at_retire(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stop the runner at ``retire_source_user``, as a worker shutting down would."""

    async def _stop(row: dict[str, Any], *, lease_seconds: int) -> dict[str, Any]:
        raise transfer_mod._StoppedEarlyError("parked for the test")

    monkeypatch.setattr(
        transfer_mod,
        "_step_retire_source_user",
        create_autospec(transfer_mod._step_retire_source_user, side_effect=_stop),
    )


@pytest.fixture
def seats(monkeypatch: pytest.MonkeyPatch):
    from src.server.services import membership
    from src.server.services.shared_workspaces import access

    async def _caller_seat(caller: str, *, conn: Any = None):
        return access.Seat(ORG) if caller.startswith("t357-") else None

    monkeypatch.setattr(access, "caller_seat", _caller_seat)
    monkeypatch.setattr(membership, "teams_door_open", lambda: True)


def _set_sharing(monkeypatch: pytest.MonkeyPatch, on: bool) -> None:
    """A multi-user deployment, with colleague sharing on or off (dispatch off)."""
    from src.dalton import settings as dalton_settings
    from src.dalton import sharing

    monkeypatch.setattr(
        dalton_settings,
        "is_dalton_sharing_auth_enabled",
        create_autospec(dalton_settings.is_dalton_sharing_auth_enabled, return_value=on),
    )
    monkeypatch.setattr(
        sharing,
        "is_colleague_dispatch_enabled",
        create_autospec(sharing.is_colleague_dispatch_enabled, return_value=False),
    )

    monkeypatch.setattr(
        dalton_settings,
        "is_dalton_multiuser_auth_enabled",
        create_autospec(dalton_settings.is_dalton_multiuser_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        sharing,
        "_multiuser_auth_enabled",
        create_autospec(sharing._multiuser_auth_enabled, return_value=True),
    )
    monkeypatch.setattr(
        sharing,
        "_sharing_auth_enabled",
        create_autospec(sharing._sharing_auth_enabled, return_value=on),
    )


async def _status(check: Any) -> int:
    try:
        await check
    except HTTPException as exc:
        return exc.status_code
    return 200


async def _detail(thread_id: str, who: str) -> int:
    from src.server.app.threads.crud import get_thread

    return await _status(get_thread(thread_id, who))


async def _replay_gate(thread_id: str, who: str) -> None:
    """The access part of ``GET /threads/{id}/replay`` (``messaging.py``), as it is written there."""
    from src.dalton.sharing import require_thread_access
    from src.server.database.conversation.replay_rows import get_replay_thread_data
    from src.server.database.shared_workspaces import is_holder
    from src.server.services.shared_workspaces.access import thread_access

    rows = await get_replay_thread_data(thread_id)
    if rows is None:
        raise HTTPException(status_code=404, detail="Thread not found")
    if is_holder(rows.owner_id):
        if rows.owner_id != who:
            await thread_access(thread_id, who)
        return
    await require_thread_access(
        thread_id,
        who,
        channel="web",
        need="read",
        owner_id=rows.owner_id,
        workspace_owner_id=rows.workspace_owner_id,
        workspace_id=rows.thread.get("workspace_id"),
    )


async def _replay(thread_id: str, who: str) -> int:
    return await _status(_replay_gate(thread_id, who))


@pytest.mark.parametrize("sharing_on", [True, False], ids=["sharing-on", "sharing-off"])
async def test_transfer_db_hands_data_to_admin_and_opens_only_what_it_should(
    live_conn: Any,
    seats: None,
    park_at_retire: None,
    monkeypatch: pytest.MonkeyPatch,
    sharing_on: bool,
) -> None:
    _set_sharing(monkeypatch, sharing_on)
    s = await _seed(live_conn)

    assert await _claim_and_run(live_conn, s.removal_id) == "processed"

    (ledger,) = await _fetch(
        live_conn,
        "SELECT step, summary_json FROM dalton_member_removals WHERE removal_id = %s::uuid",
        (s.removal_id,),
    )
    assert ledger["step"] == "retire_source_user"
    done = ledger["summary_json"]["transfer_db"]
    assert done["shared_memberships_added"] == 1
    assert done["shared_private_threads"] == 1
    assert done["skipped_d3_no_seat"] == 1
    assert done["skipped_cross_workspace_threads"] == (0 if sharing_on else 1)

    # Workspaces: renamed where Ada already holds the name, Home given up, unbound.
    ws = {
        r["workspace_id"]: r
        for r in await _fetch(
            live_conn,
            "SELECT workspace_id::text AS workspace_id, user_id, name, name_key, status,"
            " computer_id, sandbox_id, config, files_restore_incomplete_at FROM workspaces"
            " WHERE workspace_id = ANY(%s::uuid[])",
            ([s.own_ws, s.home],),
        )
    }
    assert (ws[s.own_ws]["user_id"], ws[s.own_ws]["name"]) == (s.admin, "Research (2)")
    assert ws[s.own_ws]["files_restore_incomplete_at"] is not None
    # The member's computer settings are gone, so Ada's default computer takes it.
    assert ws[s.own_ws]["config"] == {"kept": 1}
    assert ws[s.home]["config"].get("former_home") is True
    assert ws[s.own_ws]["sandbox_id"] is None
    (home_sharing,) = await _fetch(
        live_conn,
        "SELECT cos_access, web_access FROM dalton_workspace_sharing"
        " WHERE workspace_id = %s::uuid",
        (s.home,),
    )
    assert (home_sharing["cos_access"], home_sharing["web_access"]) == ("hidden", "hidden")
    assert (ws[s.home]["user_id"], ws[s.home]["name"], ws[s.home]["status"]) == (
        s.admin,
        "Dana - Home",
        "stopped",
    )
    assert ws[s.home]["name_key"] == "dana - home"

    autos = await _fetch(
        live_conn,
        "SELECT file_name FROM automations WHERE user_id = %s AND deleted_at IS NULL",
        (s.admin,),
    )
    names = {a["file_name"] for a in autos}
    assert len(names) == 2 and "daily.json" in names
    assert any(n.startswith("daily-restored-") for n in names)

    threads = {
        r["conversation_thread_id"]: r
        for r in await _fetch(
            live_conn,
            "SELECT conversation_thread_id::text AS conversation_thread_id, user_id, created_by"
            " FROM conversation_threads WHERE workspace_id = ANY(%s::uuid[])",
            ([s.own_ws, s.home, s.colleague_ws, s.shared_ws, s.other_org_ws],),
        )
    }
    assert threads[s.own]["user_id"] == s.admin
    assert threads[s.home_thread]["user_id"] == s.admin
    # Only with sharing on can Ada open a thread in a colleague's workspace.
    assert threads[s.in_colleague_ws]["user_id"] == (s.admin if sharing_on else s.target)
    assert (threads[s.private]["user_id"], threads[s.private]["created_by"]) == (
        s.holder,
        s.admin,
    )
    # Personal integration data stays the member's; the shared thread is untouched.
    assert threads[s.own_personal]["user_id"] == s.target
    assert (threads[s.shared_personal]["user_id"], threads[s.shared_personal]["created_by"]) == (
        None,
        s.target,
    )
    assert (threads[s.shared]["user_id"], threads[s.shared]["created_by"]) == (None, s.target)
    # No seat in that organization: the private thread and its member list stay.
    assert (
        threads[s.other_org_private]["user_id"],
        threads[s.other_org_private]["created_by"],
    ) == (None, s.target)
    assert await _fetch(
        live_conn,
        "SELECT 1 FROM shared_workspace_members WHERE workspace_id = %s::uuid AND user_id = %s",
        (s.other_org_ws, s.admin),
    ) == []

    # Ada opens the member's own threads and the private one in the shared workspace.
    for thread in (s.own, s.home_thread, s.private, s.shared):
        assert await _detail(thread, s.admin) == 200, thread
        assert await _replay(thread, s.admin) == 200, thread
    # Cole, listed in the shared workspace, still cannot open the private thread.
    assert await _detail(s.private, s.colleague) == 404
    assert await _replay(s.private, s.colleague) == 404
    # The thread Dana shared with the workspace stays readable to its members.
    assert await _detail(s.shared, s.colleague) == 200
    assert await _replay(s.shared, s.colleague) == 200
    # Personal integration threads never open for Ada.
    assert await _detail(s.own_personal, s.admin) != 200
    assert await _replay(s.shared_personal, s.admin) != 200

    if sharing_on:
        # A colleague's Chief of Staff cannot reach the former Home, so lists none
        # of its threads; Ada's other workspace keeps the default read access.
        from src.tools.secretary._commands import verify_workspace_owner

        assert await verify_workspace_owner(s.home, s.colleague, "tc-1") is not None
        assert await verify_workspace_owner(s.admin_ws, s.colleague, "tc-2") is None

        # With colleague dispatch on, which reads the owner's own setting rather than
        # the workspace's, the former Home still stays the owner's alone.
        from src.dalton import sharing

        sharing.is_colleague_dispatch_enabled.return_value = True  # mocked by _set_sharing
        assert await verify_workspace_owner(s.home, s.colleague, "tc-3") is not None
        assert await verify_workspace_owner(s.admin_ws, s.colleague, "tc-4") is None
        listed = {
            str(w["workspace_id"])
            for w in await sharing.list_colleague_cos_workspaces(s.colleague)
        }
        assert s.admin_ws in listed and s.home not in listed


async def test_fence_failure_rolls_back_the_whole_transfer(
    live_conn: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = await _seed(live_conn)

    async def _fenced(**_: Any) -> None:
        return None

    monkeypatch.setattr(
        transfer_sql,
        "advance_member_transfer_step",
        create_autospec(transfer_sql.advance_member_transfer_step, side_effect=_fenced),
    )
    assert await _claim_and_run(live_conn, s.removal_id) == "lease_lost"

    (ledger,) = await _fetch(
        live_conn,
        "SELECT step FROM dalton_member_removals WHERE removal_id = %s::uuid",
        (s.removal_id,),
    )
    assert ledger["step"] == "transfer_db"
    owners = await _fetch(
        live_conn,
        "SELECT user_id, name, status FROM workspaces WHERE workspace_id = ANY(%s::uuid[])"
        " ORDER BY name",
        ([s.own_ws, s.home],),
    )
    assert [(r["user_id"], r["name"], r["status"]) for r in owners] == [
        (s.target, "Home", "unbound"),
        (s.target, "Research", "stopped"),
    ]
    threads = await _fetch(
        live_conn,
        "SELECT user_id, created_by FROM conversation_threads"
        " WHERE conversation_thread_id = ANY(%s::uuid[])",
        ([s.own, s.private],),
    )
    assert {(r["user_id"], r["created_by"]) for r in threads} == {
        (s.target, None),
        (None, s.target),
    }
    assert await _fetch(
        live_conn,
        "SELECT 1 FROM shared_workspace_members WHERE workspace_id = %s::uuid AND user_id = %s",
        (s.shared_ws, s.admin),
    ) == []
    autos = await _fetch(
        live_conn, "SELECT user_id FROM automations WHERE user_id = %s", (s.target,)
    )
    assert len(autos) == 1


async def test_recipient_demoted_before_transfer_db_writes_nothing(live_conn: Any) -> None:
    s = await _seed(live_conn)
    async with live_conn() as conn:
        await conn.execute(
            "UPDATE dalton_user_roles SET tier = 'internal' WHERE user_id = %s", (s.admin,)
        )
    assert await _claim_and_run(live_conn, s.removal_id) == "failed"
    (ledger,) = await _fetch(
        live_conn,
        "SELECT step, last_error FROM dalton_member_removals WHERE removal_id = %s::uuid",
        (s.removal_id,),
    )
    assert ledger["step"] == "transfer_db"
    assert "no longer an active admin" in ledger["last_error"]
    (own,) = await _fetch(
        live_conn, "SELECT user_id FROM workspaces WHERE workspace_id = %s::uuid", (s.own_ws,)
    )
    assert own["user_id"] == s.target


async def test_transfer_db_waits_while_home_stand_in_files_are_owed(live_conn: Any) -> None:
    """A Home turn marked the member away after Phase 1: ``transfer_db`` reads it again
    under the stand-in lock, tombstones nothing and is retried later."""
    from src.server.database.home_workspace import HOME_STAND_IN_KEY, get_home_stand_in_id

    s = await _seed(live_conn)
    stand_in = get_home_stand_in_id(s.target)
    computer = str(uuid.uuid4())
    async with live_conn() as conn, conn.transaction(), conn.cursor() as cur:
        await cur.execute(
            "INSERT INTO computers (computer_id, user_id, name, kind, status, is_primary)"
            " VALUES (%s::uuid, %s, 'Cloud', 'daytona', 'stopped', FALSE)",
            (computer, s.target),
        )
        await cur.execute(
            "INSERT INTO workspaces (workspace_id, user_id, name, config, computer_id,"
            " dir_name, status) VALUES (%s, %s, 'Home', %s::jsonb, %s::uuid,"
            " '.home-stand-in', 'stopped')",
            (stand_in, s.target, Jsonb({HOME_STAND_IN_KEY: True}), computer),
        )
        await cur.execute(
            "INSERT INTO home_away (user_id, away_since, last_away_at)"
            " VALUES (%s, NOW(), NOW())",
            (s.target,),
        )
    try:
        assert await _claim_and_run(live_conn, s.removal_id) == "failed"
        (ledger,) = await _fetch(
            live_conn,
            "SELECT step, last_error, attempt_count, next_retry_at > NOW() AS later"
            " FROM dalton_member_removals WHERE removal_id = %s::uuid",
            (s.removal_id,),
        )
        assert ledger["step"] == "transfer_db"
        assert "not handed back" in ledger["last_error"]
        assert ledger["attempt_count"] == 1
        assert ledger["later"] is True
        rows = await _fetch(
            live_conn,
            "SELECT workspace_id::text AS wid, user_id, status FROM workspaces"
            " WHERE workspace_id = ANY(%s::uuid[])",
            ([stand_in, s.own_ws],),
        )
        assert {r["wid"]: (r["user_id"], r["status"]) for r in rows} == {
            stand_in: (s.target, "stopped"),
            s.own_ws: (s.target, "stopped"),
        }
    finally:
        async with live_conn() as conn:
            await conn.execute("DELETE FROM home_away WHERE user_id = %s", (s.target,))


# ---------------------------------------------------------------------------
# Step 4e: transfer_store
# ---------------------------------------------------------------------------


async def _store(live_conn: Any, *labels: str) -> dict[tuple[str, str], dict[str, Any]]:
    rows = await _fetch(
        live_conn,
        "SELECT prefix, key, value FROM store WHERE split_part(prefix, '.', 1) = ANY(%s)",
        (list(labels),),
    )
    return {(r["prefix"], r["key"]): r["value"] for r in rows}


async def test_transfer_store_moves_memos_and_workspace_memory_once(
    live_conn: Any, park_at_retire: None
) -> None:
    s = await _seed(live_conn)
    dana, ada = store_label(s.target), store_label(s.admin)
    gone_ws = str(uuid.uuid4())  # a workspace that did not go to Ada
    memo = {
        "content": "Q3 thesis",
        "sha256": "abc",
        "binary_ref": {"key": f"memos/{s.target}/q3.pdf"},
        "moved_to": {"entry_id": "e-1", "sha256": "abc"},
    }
    seeded = [
        (f"{dana}.memory", "prefs.md", {"content": "personal"}),
        (f"{dana}.workspaces.{s.own_ws}.memory", "notes.md", {"content": "dana notes"}),
        (f"{dana}.workspaces.{s.own_ws}.memory", "clash.md", {"content": "dana clash"}),
        (f"{dana}.workspaces.{s.home}.memory", "home.md", {"content": "home"}),
        (f"{dana}.workspaces.{gone_ws}.memory", "x.md", {"content": "stays"}),
        (f"{ada}.workspaces.{s.own_ws}.memory", "clash.md", {"content": "ada clash"}),
        (f"{dana}.workspaces.{s.own_ws}.memory", "twice.md", {"content": "dana twice"}),
        (f"{ada}.workspaces.{s.own_ws}.memory", "twice.md", {"content": "ada twice"}),
        (
            f"{ada}.workspaces.{s.own_ws}.memory",
            f"from-{s.target[:8]}/twice.md",
            {"content": "ada twice 2"},
        ),
        (f"{dana}.memos", "q3", memo),
        (f"{dana}.memos", "dup", {"content": "dana dup"}),
        (f"{dana}.memos", "memo.md", {"content": "listing"}),
        (f"{ada}.memos", "dup", {"content": "ada dup"}),
        (f"{dana}.memos", "dup2", {"content": "dana dup2"}),
        (f"{ada}.memos", "dup2", {"content": "ada dup2"}),
        (f"{ada}.memos", f"dup2-from-{s.target[:8]}", {"content": "ada dup2 b"}),
    ]
    async with live_conn() as conn, conn.cursor() as cur:
        for prefix, key, value in seeded:
            await cur.execute(
                "INSERT INTO store (prefix, key, value) VALUES (%s, %s, %s::jsonb)",
                (prefix, key, Jsonb(value)),
            )
    try:
        assert await _claim_and_run(live_conn, s.removal_id) == "processed"
        (ledger,) = await _fetch(
            live_conn,
            "SELECT step, summary_json FROM dalton_member_removals WHERE removal_id = %s::uuid",
            (s.removal_id,),
        )
        assert ledger["step"] == "retire_source_user"
        assert ledger["summary_json"]["transfer_store"] == {
            "workspace_memory": 4,
            "workspace_memory_renamed": 2,
            "memos": 3,
            "memos_renamed": 2,
            "drive_spaces": "skipped_until_drive_on",
        }
        tag = s.target[:8]
        after = await _store(live_conn, dana, ada)
        moved_memo = {k: v for k, v in memo.items() if k != "moved_to"}
        assert after == {
            # Left for Step 4f: personal memory, the memo listing, memory of a
            # workspace Ada did not get.
            (f"{dana}.memory", "prefs.md"): {"content": "personal"},
            (f"{dana}.memos", "memo.md"): {"content": "listing"},
            (f"{dana}.workspaces.{gone_ws}.memory", "x.md"): {"content": "stays"},
            (f"{ada}.workspaces.{s.own_ws}.memory", "notes.md"): {"content": "dana notes"},
            (f"{ada}.workspaces.{s.own_ws}.memory", "clash.md"): {"content": "ada clash"},
            (f"{ada}.workspaces.{s.own_ws}.memory", f"from-{tag}/clash.md"): {
                "content": "dana clash"
            },
            (f"{ada}.workspaces.{s.home}.memory", "home.md"): {"content": "home"},
            # The mark is dropped, so Ada's own pass files it once Drive is on.
            (f"{ada}.memos", "q3"): moved_memo,
            (f"{ada}.memos", "dup"): {"content": "ada dup"},
            (f"{ada}.memos", f"dup-from-{tag}"): {"content": "dana dup"},
            # Both names taken: the member's whole id, so nothing is left for 4f to delete.
            (f"{ada}.workspaces.{s.own_ws}.memory", "twice.md"): {"content": "ada twice"},
            (f"{ada}.workspaces.{s.own_ws}.memory", f"from-{tag}/twice.md"): {
                "content": "ada twice 2"
            },
            (f"{ada}.workspaces.{s.own_ws}.memory", f"from-{s.target}/twice.md"): {
                "content": "dana twice"
            },
            (f"{ada}.memos", "dup2"): {"content": "ada dup2"},
            (f"{ada}.memos", f"dup2-from-{tag}"): {"content": "ada dup2 b"},
            (f"{ada}.memos", f"dup2-from-{s.target}"): {"content": "dana dup2"},
        }

        # A rerun of the step (as after a crash past the commit) moves nothing twice.
        async with live_conn() as conn:
            await conn.execute(
                "UPDATE dalton_member_removals SET step = 'transfer_store',"
                " lease_expires_at = clock_timestamp() + INTERVAL '60 seconds'"
                " WHERE removal_id = %s::uuid",
                (s.removal_id,),
            )
        (gen,) = await _fetch(
            live_conn,
            "SELECT attempt_gen FROM dalton_member_removals WHERE removal_id = %s::uuid",
            (s.removal_id,),
        )
        again = await transfer_sql.transfer_member_store(
            removal_id=s.removal_id,
            expected_attempt_gen=int(gen["attempt_gen"]),
            target_user_id=s.target,
            actor_user_id=s.admin,
        )
        assert again is not None and again["step"] == "retire_source_user"
        assert again["summary_json"]["transfer_store"]["workspace_memory"] == 0
        assert again["summary_json"]["transfer_store"]["memos"] == 0
        assert await _store(live_conn, dana, ada) == after

        # A stale generation is fenced out and writes nothing.
        assert (
            await transfer_sql.transfer_member_store(
                removal_id=s.removal_id,
                expected_attempt_gen=int(gen["attempt_gen"]) - 1,
                target_user_id=s.target,
                actor_user_id=s.admin,
            )
            is None
        )
    finally:
        async with live_conn() as conn:
            await conn.execute(
                "DELETE FROM store WHERE split_part(prefix, '.', 1) = ANY(%s)", ([dana, ada],)
            )


async def test_recipient_demoted_before_transfer_store_commits_writes_nothing(
    live_conn: Any,
) -> None:
    s = await _seed(live_conn)
    dana = store_label(s.target)
    async with live_conn() as conn:
        await conn.execute(
            "INSERT INTO store (prefix, key, value) VALUES (%s, 'm.md', '{}'::jsonb)",
            (f"{dana}.memos",),
        )
        await conn.execute(
            "UPDATE dalton_member_removals SET step = 'transfer_store',"
            " lease_expires_at = clock_timestamp() + INTERVAL '60 seconds'"
            " WHERE removal_id = %s::uuid",
            (s.removal_id,),
        )
        # Demoted after the runner's own check, before the step's transaction.
        await conn.execute(
            "UPDATE dalton_user_roles SET tier = 'internal' WHERE user_id = %s", (s.admin,)
        )
    try:
        with pytest.raises(transfer_sql.RecipientNotActiveAdminError):
            await transfer_sql.transfer_member_store(
                removal_id=s.removal_id,
                expected_attempt_gen=0,
                target_user_id=s.target,
                actor_user_id=s.admin,
            )
        (ledger,) = await _fetch(
            live_conn,
            "SELECT step FROM dalton_member_removals WHERE removal_id = %s::uuid",
            (s.removal_id,),
        )
        assert ledger["step"] == "transfer_store"
        assert list(await _store(live_conn, dana)) == [(f"{dana}.memos", "m.md")]
    finally:
        async with live_conn() as conn:
            await conn.execute("DELETE FROM store WHERE split_part(prefix, '.', 1) = %s", (dana,))


# ---------------------------------------------------------------------------
# Step 4c SQL
# ---------------------------------------------------------------------------


async def test_claim_takes_only_due_transferring_rows_and_backup_records_are_fenced(
    live_conn: Any,
) -> None:
    s = await _seed(live_conn)
    async with live_conn() as conn:
        await conn.execute(
            "UPDATE dalton_member_removals SET step = 'stop_and_backup'"
            " WHERE removal_id = %s::uuid",
            (s.removal_id,),
        )
        # A row in another phase is never taken by the transfer claim.
        await conn.execute(
            """
            INSERT INTO dalton_member_removals (
                removal_id, target_user_id, actor_user_id, mode, phase, step,
                previous_tier, email_snapshot, purge_after
            )
            VALUES (%s::uuid, %s, %s, 'trash_30d', 'trashed', 'done', 'internal', 'x@example.com',
                    clock_timestamp() + INTERVAL '30 days')
            """,
            (str(uuid.uuid4()), s.colleague, s.admin),
        )

    claimed = await transfer_sql.claim_due_transferring_member_removal(worker_id="w-a")
    assert claimed is not None and claimed["removal_id"] == s.removal_id
    gen = int(claimed["attempt_gen"])
    # Leased: nothing more to claim.
    assert await transfer_sql.claim_due_transferring_member_removal(worker_id="w-b") is None

    for cid, state in (("comp-1", "pending"), ("comp-2", "complete"), ("comp-1", "missing")):
        assert await transfer_sql.record_transfer_computer_backup(
            removal_id=s.removal_id,
            expected_attempt_gen=gen,
            computer_id=cid,
            state=state,
            lease_seconds=600,
        )
    # A stale generation writes nothing.
    assert not await transfer_sql.record_transfer_computer_backup(
        removal_id=s.removal_id,
        expected_attempt_gen=gen - 1,
        computer_id="comp-3",
        state="complete",
        lease_seconds=600,
    )
    (row,) = await _fetch(
        live_conn,
        "SELECT summary_json, lease_expires_at > clock_timestamp() + INTERVAL '500 seconds'"
        " AS extended FROM dalton_member_removals WHERE removal_id = %s::uuid",
        (s.removal_id,),
    )
    assert row["summary_json"][transfer_mod.BACKUP_STATE_KEY] == {
        "comp-1": "missing",
        "comp-2": "complete",
    }
    assert row["extended"] is True

    # Past stop_and_backup, the record is refused.
    advanced = await transfer_sql.advance_member_transfer_step(
        removal_id=s.removal_id,
        expected_attempt_gen=gen,
        expected_step="stop_and_backup",
        next_step="copy_ws_blobs",
    )
    assert advanced is not None and advanced["step"] == "copy_ws_blobs"
    assert not await transfer_sql.record_transfer_computer_backup(
        removal_id=s.removal_id,
        expected_attempt_gen=gen,
        computer_id="comp-1",
        state="complete",
        lease_seconds=600,
    )


# ---------------------------------------------------------------------------
# Step 4f: retire_source_user
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def retire_runtime(test_db_uri: str, live_conn: Any, monkeypatch: pytest.MonkeyPatch):
    """Thread deletes go through the real mutation fence on a writer pool shaped like
    the server's; a computer's removal is a double that marks its row deleted; the
    buckets are doubles that record what is deleted."""
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

    import src.dalton.chat_upload_storage as chat_upload_storage
    import src.server.services.skill_archive_storage as skill_archive_storage
    import src.server.services.writer_guard as writer_guard
    import src.utils.storage as main_storage
    from src.server.services.workspace_manager import WorkspaceManager

    async with await psycopg.AsyncConnection.connect(
        test_db_uri, autocommit=True, row_factory=dict_row
    ) as conn:
        await AsyncPostgresSaver(conn).setup()

    writer_pool = AsyncConnectionPool(
        conninfo=test_db_uri,
        min_size=1,
        max_size=4,
        kwargs={"autocommit": True, "prepare_threshold": 0},
        open=False,
    )
    await writer_pool.open()
    monkeypatch.setattr(writer_guard, "_writer_pool", writer_pool)
    manager = create_autospec(WorkspaceManager, instance=True)

    async def _remove(computer: dict[str, Any], named: Any = (), **_: Any) -> None:
        async with live_conn() as c:
            await c.execute(
                "UPDATE computers SET status = 'deleted' WHERE computer_id = %s::uuid",
                (str(computer["computer_id"]),),
            )

    manager.remove_computer_for_owner.side_effect = _remove
    monkeypatch.setattr(
        WorkspaceManager,
        "get_instance",
        create_autospec(WorkspaceManager.get_instance, return_value=manager),
    )

    deleted: list[str] = []

    def _delete(key: str) -> bool:
        deleted.append(key)
        return True

    for mod, configured in (
        (main_storage, "is_storage_enabled"),
        (chat_upload_storage, "is_chat_upload_storage_configured"),
    ):
        monkeypatch.setattr(
            mod, configured, create_autospec(getattr(mod, configured), return_value=True)
        )
        monkeypatch.setattr(
            mod, "delete_object", create_autospec(mod.delete_object, side_effect=_delete)
        )
    monkeypatch.setattr(
        transfer_mod,
        "is_supabase_admin_mode",
        create_autospec(transfer_mod.is_supabase_admin_mode, return_value=False),
    )
    for name in ("invalidate_member_removal_cache", "publish_member_removal_changed"):
        monkeypatch.setattr(transfer_mod, name, create_autospec(getattr(transfer_mod, name)))

    async def _delete_archive(storage_key: str | None) -> bool:
        deleted.append(str(storage_key))
        return True

    monkeypatch.setattr(
        skill_archive_storage,
        "delete_archive",
        create_autospec(skill_archive_storage.delete_archive, side_effect=_delete_archive),
    )
    try:
        yield SimpleNamespace(manager=manager, deleted=deleted)
    finally:
        await writer_pool.close()


async def _seed_retire(live_conn: Any) -> SimpleNamespace:
    """``_seed`` plus what Step 4f deletes or keeps: a computer, store rows, an
    attachment a transferred thread names, one only a personal integration thread
    names, one nothing names, a large upload in a transferred workspace, and the
    Phase 1 snapshot of Dana's automation."""
    s = await _seed(live_conn)
    dana = store_label(s.target)
    s.computer = str(uuid.uuid4())
    s.att_kept, s.att_pi, s.att_free = (str(uuid.uuid4()) for _ in range(3))
    s.key = {a: f"private-media/attachments/{a}/f.png" for a in (s.att_kept, s.att_pi, s.att_free)}
    s.upload = str(uuid.uuid4())
    s.upload_key = f"private-media/chat-uploads/{s.own_ws}/{s.upload}/big.zip"
    s.memo_key = f"memos/{s.target}/q3.pdf"
    s.plugin = str(uuid.uuid4())
    s.skill_key = f"user-skills/{s.target}/{'2' * 64}.zip"
    async with live_conn() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "INSERT INTO computers (computer_id, user_id, name, kind, status, is_primary)"
            " VALUES (%s::uuid, %s, 'Cloud', 'daytona', 'stopped', TRUE)",
            (s.computer, s.target),
        )
        # A personal plugin with a skill of its own, and an uploaded skill whose
        # archive sits in object storage.
        await cur.execute(
            "INSERT INTO user_plugins (user_plugin_id, user_id, name, source_type, manifest,"
            " content_hash) VALUES (%s::uuid, %s, 'tools', 'zip', '{}'::jsonb, 'h')",
            (s.plugin, s.target),
        )
        await cur.execute(
            "INSERT INTO user_skills (user_id, name, plugin_id, content_hash, archive_blob)"
            " VALUES (%s, 'plugged', %s::uuid, %s, '\\x00'::bytea)",
            (s.target, s.plugin, "sha256:" + "1" * 64),
        )
        await cur.execute(
            "INSERT INTO user_skills (user_id, name, content_hash, archive_key)"
            " VALUES (%s, 'uploaded', %s, %s)",
            (s.target, "sha256:" + "2" * 64, s.skill_key),
        )
        for prefix, key, value in (
            (f"{dana}.memory", "prefs.md", {"content": "personal"}),
            (f"{dana}.memos", "memo.md", {"content": "listing"}),
            (f"{dana}.memos", "q3", {"content": "Q3", "binary_ref": {"key": s.memo_key}}),
        ):
            await cur.execute(
                "INSERT INTO store (prefix, key, value) VALUES (%s, %s, %s::jsonb)",
                (prefix, key, Jsonb(value)),
            )
        for att in (s.att_kept, s.att_pi, s.att_free):
            await cur.execute(
                """
                INSERT INTO chat_attachments (
                    attachment_id, user_id, name, mime_type, size, mode, object_key,
                    state, expires_at
                )
                VALUES (%s::uuid, %s, 'f', 'image/png', 1, 'relay', %s, 'ready',
                        NOW() + INTERVAL '1 day')
                """,
                (att, s.target, s.key[att]),
            )
        for tid, att in ((s.own, s.att_kept), (s.own_personal, s.att_pi)):
            await cur.execute(
                """
                INSERT INTO conversation_queries (
                    conversation_thread_id, turn_index, content, type, metadata, created_at
                )
                VALUES (%s::uuid, 1, 'q', 'follow_up', %s::jsonb, NOW())
                """,
                (tid, Jsonb({"attachments": [{"object_key": s.key[att]}]})),
            )
        await cur.execute(
            """
            INSERT INTO dalton_chat_file_uploads (
                upload_id, user_id, workspace_id, filename, safe_filename,
                size_bytes, part_size, part_count, object_key, store_upload_id,
                state, used_at
            )
            VALUES (%s, %s, %s, 'big.zip', 'big.zip', 1, 1, 1, %s, 's', 'ready', NOW())
            """,
            (s.upload, s.target, s.own_ws, s.upload_key),
        )
        await cur.execute(
            "INSERT INTO checkpoints (thread_id, checkpoint_ns, checkpoint_id, checkpoint, metadata)"
            " VALUES (%s, '', 'cp-1', '{}'::jsonb, '{}'::jsonb)",
            (s.own_personal,),
        )
        await cur.execute(
            "SELECT automation_id::text AS id FROM automations WHERE user_id = %s", (s.target,)
        )
        s.automation = (await cur.fetchone())["id"]
        await cur.execute(
            "UPDATE dalton_member_removals SET automation_snapshot = %s::jsonb"
            " WHERE removal_id = %s::uuid",
            (
                Jsonb(
                    [
                        {
                            "automation_id": s.automation,
                            "previous_status": "active",
                            "desired_status": "active",
                            "trigger_type": "cron",
                            "cron_expression": "0 8 * * *",
                            "timezone": "UTC",
                            "next_run_at": None,
                            "disable_reason": None,
                        }
                    ]
                ),
                s.removal_id,
            ),
        )
    return s


async def _cleanup_retire(live_conn: Any, s: SimpleNamespace) -> None:
    async with live_conn() as conn, conn.cursor() as cur:
        for label in (store_label(s.target), store_label(s.admin)):
            await cur.execute("DELETE FROM store WHERE split_part(prefix, '.', 1) = %s", (label,))
        await cur.execute("DELETE FROM chat_attachments WHERE user_id = %s", (s.target,))
        await cur.execute("DELETE FROM dalton_chat_file_uploads WHERE user_id = %s", (s.target,))
        await cur.execute("DELETE FROM checkpoints WHERE thread_id = %s", (s.own_personal,))
        await cur.execute("DELETE FROM user_skills WHERE user_id = %s", (s.target,))
        await cur.execute("DELETE FROM user_plugins WHERE user_id = %s", (s.target,))


async def _thread_ids(live_conn: Any, s: SimpleNamespace) -> set[str]:
    rows = await _fetch(
        live_conn,
        "SELECT conversation_thread_id::text AS id FROM conversation_threads"
        " WHERE workspace_id = ANY(%s::uuid[])",
        ([s.own_ws, s.home, s.colleague_ws, s.shared_ws, s.other_org_ws],),
    )
    return {r["id"] for r in rows}


async def _rerun(live_conn: Any, s: SimpleNamespace) -> str:
    async with live_conn() as conn:
        await conn.execute(
            "UPDATE dalton_member_removals SET next_retry_at = clock_timestamp()"
            " WHERE removal_id = %s::uuid",
            (s.removal_id,),
        )
    claimed = await transfer_mod.claim_next_member_transfer(worker_id="w-357-retry")
    assert claimed is not None and claimed["step"] == "retire_source_user"
    return await transfer_mod.run_member_transfer_row(claimed)


async def test_retire_source_user_runs_on_from_transfer_db_to_completed(
    live_conn: Any, seats: None, retire_runtime: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_sharing(monkeypatch, True)
    s = await _seed_retire(live_conn)
    personal = {s.own_personal, s.shared_personal}
    before = await _thread_ids(live_conn, s)

    # The last transaction fails once, after the objects are deleted and before
    # their rows are: the retry rechecks the frozen plan and finishes.
    real_rows = transfer_sql.retire_source_user_rows
    fail_once = [True]

    async def _rows(conn: Any, **kw: Any) -> dict[str, int]:
        if fail_once and fail_once.pop():
            raise RuntimeError("connection reset")
        return await real_rows(conn, **kw)

    monkeypatch.setattr(
        transfer_sql,
        "retire_source_user_rows",
        create_autospec(real_rows, side_effect=_rows),
    )
    try:
        assert await _claim_and_run(live_conn, s.removal_id) == "failed"
        (ledger,) = await _fetch(
            live_conn,
            "SELECT phase, step, attempt_gen, summary_json, last_error"
            " FROM dalton_member_removals WHERE removal_id = %s::uuid",
            (s.removal_id,),
        )
        assert (ledger["phase"], ledger["step"]) == ("transferring", "retire_source_user")
        assert "connection reset" in ledger["last_error"]
        plan = ledger["summary_json"]["content_plan"]
        assert plan["transfer"] is True
        assert sorted(plan["delete_thread_ids"]) == sorted(personal)
        assert plan["drive_space_ids"] == []
        assert s.key[s.att_free] in retire_runtime.deleted
        assert await _fetch(
            live_conn, "SELECT 1 FROM users WHERE user_id = %s", (s.target,)
        ) != []
        assert await _fetch(
            live_conn,
            "SELECT 1 FROM chat_attachments WHERE attachment_id = %s::uuid",
            (s.att_free,),
        ) != []

        # A worker holding an older generation is fenced out and deletes nothing.
        stale = dict(
            ledger,
            removal_id=s.removal_id,
            target_user_id=s.target,
            actor_user_id=s.admin,
            mode="transfer_to_admin",
        )
        async with live_conn() as conn:
            await conn.execute(
                "UPDATE dalton_member_removals SET lease_expires_at = clock_timestamp()"
                " + INTERVAL '60 seconds', attempt_gen = attempt_gen + 1"
                " WHERE removal_id = %s::uuid",
                (s.removal_id,),
            )
        assert await transfer_mod.run_member_transfer_row(stale) == "lease_lost"
        assert await _fetch(
            live_conn, "SELECT 1 FROM users WHERE user_id = %s", (s.target,)
        ) != []
        async with live_conn() as conn:
            await conn.execute(
                "UPDATE dalton_member_removals SET lease_expires_at = NULL"
                " WHERE removal_id = %s::uuid",
                (s.removal_id,),
            )

        assert await _rerun(live_conn, s) == "processed"
        (ledger,) = await _fetch(
            live_conn,
            "SELECT phase, step, supabase_synced, settled_at, summary_json"
            " FROM dalton_member_removals WHERE removal_id = %s::uuid",
            (s.removal_id,),
        )
        assert (ledger["phase"], ledger["step"]) == ("completed", "done")
        assert ledger["supabase_synced"] is True and ledger["settled_at"] is not None
        done = ledger["summary_json"]["retire_source_user"]
        # The first pass removed the computer; the retry finds it gone.
        assert done["sandbox_results"] == {s.computer: "gone"}
        assert done["users_deleted"] == 1
        assert done["drive_spaces"] == "skipped_until_drive_on"
        assert ledger["summary_json"]["content_plan"] == plan

        # Only the personal integration threads are gone, with their checkpoints.
        assert await _thread_ids(live_conn, s) == before - personal
        assert await _fetch(
            live_conn, "SELECT 1 FROM checkpoints WHERE thread_id = %s", (s.own_personal,)
        ) == []
        # The member is gone; the transferred data stays the admin's.
        assert await _fetch(live_conn, "SELECT 1 FROM users WHERE user_id = %s", (s.target,)) == []
        assert await _fetch(
            live_conn, "SELECT 1 FROM dalton_user_roles WHERE user_id = %s", (s.target,)
        ) == []
        owners = await _fetch(
            live_conn,
            "SELECT user_id FROM workspaces WHERE workspace_id = ANY(%s::uuid[])",
            ([s.own_ws, s.home],),
        )
        assert [r["user_id"] for r in owners] == [s.admin, s.admin]
        (auto,) = await _fetch(
            live_conn,
            "SELECT user_id, status, next_run_at FROM automations WHERE automation_id = %s::uuid",
            (s.automation,),
        )
        assert (auto["user_id"], auto["status"]) == (s.admin, "active")
        assert auto["next_run_at"] is not None
        retire_runtime.manager.remove_computer_for_owner.assert_awaited_once()

        # Store: nothing left under Dana's label; the memo 4e moved keeps its original.
        assert await _store(live_conn, store_label(s.target)) == {}
        ada_memos = await _store(live_conn, store_label(s.admin))
        assert ada_memos[(f"{store_label(s.admin)}.memos", "q3")]["binary_ref"] == {
            "key": s.memo_key
        }
        assert s.memo_key not in retire_runtime.deleted

        # Objects: what a transferred thread or workspace names stays, row and all.
        assert s.key[s.att_kept] not in retire_runtime.deleted
        assert s.upload_key not in retire_runtime.deleted
        assert s.key[s.att_pi] in retire_runtime.deleted
        atts = await _fetch(
            live_conn,
            "SELECT attachment_id::text AS id FROM chat_attachments WHERE user_id = %s",
            (s.target,),
        )
        assert {r["id"] for r in atts} == {s.att_kept}
        assert await _fetch(
            live_conn, "SELECT 1 FROM dalton_chat_file_uploads WHERE upload_id = %s", (s.upload,)
        ) != []

        # Personal skills and plugins are gone, the uploaded skill's archive with them.
        for table in ("user_skills", "user_plugins"):
            assert await _fetch(
                live_conn, f"SELECT 1 FROM {table} WHERE user_id = %s", (s.target,)
            ) == [], table
        assert s.skill_key in retire_runtime.deleted

        # Settled: no transfer claim takes it again.
        assert await transfer_mod.claim_next_member_transfer(worker_id="w-357-after") is None

        # The old UUID stays blocked (an /auth/sync in flight cannot recreate the
        # account); the same email under a new UUID is not.
        import src.dalton.database.member_removals as member_removals_db

        assert await member_removals_db.get_active_removal_phase(s.target) == "completed"
        assert (
            await member_removals_db.get_active_removal_phase_by_email(f"{s.target}@example.com")
            is None
        )
        assert await member_removals_db.get_active_removal_phase(str(uuid.uuid4())) is None
    finally:
        await _cleanup_retire(live_conn, s)


async def test_retire_source_user_recipient_demoted_deletes_nothing(
    live_conn: Any, seats: None, retire_runtime: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_sharing(monkeypatch, True)
    s = await _seed_retire(live_conn)
    try:
        async with live_conn() as conn:
            await conn.execute(
                "UPDATE dalton_member_removals SET step = 'retire_source_user'"
                " WHERE removal_id = %s::uuid",
                (s.removal_id,),
            )
            await conn.execute(
                "UPDATE dalton_user_roles SET tier = 'internal' WHERE user_id = %s", (s.admin,)
            )
        claimed = await transfer_mod.claim_next_member_transfer(worker_id="w-357-demoted")
        assert claimed is not None
        assert await transfer_mod.run_member_transfer_row(claimed) == "failed"
        (ledger,) = await _fetch(
            live_conn,
            "SELECT step, summary_json, last_error FROM dalton_member_removals"
            " WHERE removal_id = %s::uuid",
            (s.removal_id,),
        )
        assert ledger["step"] == "retire_source_user"
        assert "no longer an active admin" in ledger["last_error"]
        assert "content_plan" not in ledger["summary_json"]
        assert await _fetch(live_conn, "SELECT 1 FROM users WHERE user_id = %s", (s.target,)) != []
        assert len(await _store(live_conn, store_label(s.target))) == 3
        assert retire_runtime.deleted == []
        retire_runtime.manager.remove_computer_for_owner.assert_not_awaited()

        # The step's own transaction checks again under the recipient's role row
        # lock (a demotion after the runner's check): the plan is not frozen.
        async with live_conn() as conn:
            await conn.execute(
                "UPDATE dalton_member_removals SET lease_expires_at = clock_timestamp()"
                " + INTERVAL '60 seconds' WHERE removal_id = %s::uuid",
                (s.removal_id,),
            )
        (row,) = await _fetch(
            live_conn,
            "SELECT removal_id::text AS removal_id, attempt_gen, target_user_id,"
            " actor_user_id, step, summary_json FROM dalton_member_removals"
            " WHERE removal_id = %s::uuid",
            (s.removal_id,),
        )
        with pytest.raises(transfer_mod.RecipientInvalidError):
            await transfer_mod._step_retire_source_user(row, lease_seconds=60)
        assert await _fetch(live_conn, "SELECT 1 FROM users WHERE user_id = %s", (s.target,)) != []
    finally:
        await _cleanup_retire(live_conn, s)
