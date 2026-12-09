"""Real PostgreSQL tests for the internal member transfer (Lane 245 Steps 4c-4e).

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
    live_conn: Any, seats: None, monkeypatch: pytest.MonkeyPatch, sharing_on: bool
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


async def test_transfer_store_moves_memos_and_workspace_memory_once(live_conn: Any) -> None:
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
