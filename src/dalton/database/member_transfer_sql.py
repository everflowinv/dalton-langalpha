"""Raw psycopg3 SQL for the internal member transfer (``transfer_to_admin``), Lane 245 Steps 4c-4f.

The ledger claim and fenced step advance for ``phase = 'transferring'`` rows, the
recipient check, the workspace blob listing for ``copy_ws_blobs``, the one
transaction of ``transfer_db`` that hands the member's data to the recipient, and
the one of ``transfer_store`` that moves their memos and workspace memory, and the
fenced writes of ``retire_source_user`` that end with the ``users`` row deleted
(``docs/dalton/design/member-removal.md`` §3.3, §11.3, §11.5).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any
from uuid import uuid4

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from harness.agent.wire import store_label
from src.dalton.auth.sessions import account_advisory_lock_key
from src.dalton.database import member_content_sql as content_sql
from src.dalton.database import member_purge_sql as purge_sql
from src.dalton.database.member_removals import (
    _LEDGER_COLS,
    _normalize_row,
)
from src.server.database import automation as auto_db
from src.server.database.home_away import OWED_SQL, stand_in_lock_key
from src.server.database.home_workspace import (
    HOME_STAND_IN_KEY,
    get_home_stand_in_id,
    is_home_row,
)
from src.server.database.pool import get_db_connection
from src.server.database.user_lock import lock_user_writes
from src.server.database.workspace import SANDBOX_STAMP_KEYS
from src.server.database.workspace_names import (
    first_free_name,
    suffixed_name,
    workspace_name_key,
)

TRANSFER_STEP_ORDER: tuple[str, ...] = (
    "stop_and_backup",
    "copy_ws_blobs",
    "transfer_db",
    "transfer_store",
    "retire_source_user",
    "done",
)
TRANSFER_ACTIVE_STEPS: frozenset[str] = frozenset(TRANSFER_STEP_ORDER[:-1])

# Ledger phases in which a person counts as removed, for the recipient check.
_REMOVED_PHASES_SQL = "('transferring', 'sealed', 'trashed', 'purging', 'purged')"


async def claim_due_transferring_member_removal(
    *,
    worker_id: str,
    lease_seconds: int = 120,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Claim one due ``transferring`` row, incrementing ``attempt_gen`` (aligned with
    ``idx_dalton_member_removals_worker_due``)."""
    wid = str(worker_id or "").strip()
    if not wid:
        raise ValueError("worker_id is required")
    lease_s = max(1, int(lease_seconds))

    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                UPDATE dalton_member_removals
                SET attempt_gen = attempt_gen + 1,
                    lease_owner = %(worker_id)s,
                    lease_expires_at = clock_timestamp() + make_interval(secs => %(lease_seconds)s),
                    updated_at = clock_timestamp()
                WHERE removal_id = (
                    SELECT removal_id
                    FROM dalton_member_removals
                    WHERE phase = 'transferring'
                      AND mode = 'transfer_to_admin'
                      AND next_retry_at <= clock_timestamp()
                      AND (
                          lease_expires_at IS NULL
                          OR lease_expires_at <= clock_timestamp()
                      )
                    ORDER BY next_retry_at ASC, removal_id ASC
                    FOR UPDATE SKIP LOCKED
                    LIMIT 1
                )
                RETURNING {_LEDGER_COLS}
                """,
                {
                    "worker_id": wid,
                    "lease_seconds": lease_s,
                },
            )
            return _normalize_row(await cur.fetchone())


async def advance_member_transfer_step(
    *,
    removal_id: str,
    expected_attempt_gen: int,
    expected_step: str,
    next_step: str,
    runtime_stopped: bool | None = None,
    summary_patch: Mapping[str, Any] | None = None,
    lease_seconds: int = 120,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Advance a ``transferring`` row one step under the generation, step and live-lease fence.

    Returns the updated row, or ``None`` if fenced out.
    """
    rid = str(removal_id or "").strip()
    if not rid:
        return None
    exp_step = str(expected_step or "").strip().lower()
    nxt_step = str(next_step or "").strip().lower()
    if exp_step not in TRANSFER_ACTIVE_STEPS or nxt_step not in TRANSFER_ACTIVE_STEPS:
        raise ValueError(f"Invalid transfer step transition: {expected_step!r} -> {next_step!r}")
    lease_s = max(1, int(lease_seconds))
    patch_payload = Jsonb(dict(summary_patch)) if summary_patch is not None else None

    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                UPDATE dalton_member_removals
                SET step = %(next_step)s,
                    runtime_stopped = COALESCE(%(runtime_stopped)s::boolean, runtime_stopped),
                    summary_json = CASE
                        WHEN %(summary_patch)s::jsonb IS NOT NULL
                        THEN COALESCE(summary_json, '{{}}'::jsonb) || %(summary_patch)s::jsonb
                        ELSE summary_json
                    END,
                    lease_expires_at = clock_timestamp() + make_interval(secs => %(lease_seconds)s),
                    attempt_count = 0,
                    last_error = NULL,
                    updated_at = clock_timestamp()
                WHERE removal_id = %(removal_id)s::uuid
                  AND attempt_gen = %(expected_attempt_gen)s
                  AND phase = 'transferring'
                  AND step = %(expected_step)s
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at > clock_timestamp()
                RETURNING {_LEDGER_COLS}
                """,
                {
                    "removal_id": rid,
                    "expected_attempt_gen": int(expected_attempt_gen),
                    "expected_step": exp_step,
                    "next_step": nxt_step,
                    "runtime_stopped": runtime_stopped,
                    "summary_patch": patch_payload,
                    "lease_seconds": lease_s,
                },
            )
            return _normalize_row(await cur.fetchone())


async def record_transfer_computer_backup(
    *,
    removal_id: str,
    expected_attempt_gen: int,
    computer_id: str,
    state: str,
    lease_seconds: int,
    conn: Any = None,
) -> bool:
    """Write one computer's stop/backup state into ``summary_json.transfer_backup`` and extend
    the lease, under the ``stop_and_backup`` fence; False when fenced out.

    One statement per computer, so stops running side by side never overwrite each other.
    """
    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                UPDATE dalton_member_removals
                SET summary_json = jsonb_set(
                        COALESCE(summary_json, '{}'::jsonb),
                        '{transfer_backup}',
                        COALESCE(summary_json -> 'transfer_backup', '{}'::jsonb)
                            || jsonb_build_object(%(computer_id)s::text, %(state)s::text)
                    ),
                    lease_expires_at = clock_timestamp() + make_interval(secs => %(lease_seconds)s),
                    updated_at = clock_timestamp()
                WHERE removal_id = %(removal_id)s::uuid
                  AND attempt_gen = %(expected_attempt_gen)s
                  AND phase = 'transferring'
                  AND step = 'stop_and_backup'
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at > clock_timestamp()
                RETURNING removal_id::text AS removal_id
                """,
                {
                    "removal_id": str(removal_id),
                    "expected_attempt_gen": int(expected_attempt_gen),
                    "computer_id": str(computer_id),
                    "state": str(state),
                    "lease_seconds": max(1, int(lease_seconds)),
                },
            )
            return (await cur.fetchone()) is not None


async def recipient_is_active_admin(
    actor_user_id: str,
    *,
    conn: Any = None,
) -> bool:
    """Whether the recipient still holds the admin tier and is not being removed themselves.

    Reads the same two tables Phase 1 checks for the actor, so every auth mode gets
    the same answer.
    """
    uid = str(actor_user_id or "").strip()
    if not uid:
        return False
    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT
                    EXISTS (
                        SELECT 1 FROM dalton_user_roles
                        WHERE user_id = %(uid)s AND tier = 'admin'
                    ) AS is_admin,
                    EXISTS (
                        SELECT 1 FROM dalton_member_removals
                        WHERE target_user_id = %(uid)s
                          AND phase IN {_REMOVED_PHASES_SQL}
                    ) AS is_removed
                """,
                {"uid": uid},
            )
            row = await cur.fetchone()
    return bool(row and row.get("is_admin") and not row.get("is_removed"))


async def list_uncopied_workspace_blobs(
    *,
    target_user_id: str,
    actor_user_id: str,
    limit: int = 200,
    conn: Any = None,
) -> list[tuple[str, int]]:
    """``(sha256, byte_len)`` of the member's workspace blobs (loose and pack chunks) that the
    recipient holds no live copy of yet.

    ``byte_len`` is the whole object's length from ``workspace_file_blobs``, never a
    member file's ``file_size``: a pack chunk holds many files.
    """
    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT b.sha256, b.byte_len
                FROM workspace_file_blobs b
                WHERE b.user_id = %(target)s
                  AND b.sha256 IN (
                      SELECT COALESCE(f.blob_sha256, f.pack_sha256)
                      FROM workspace_files f
                      JOIN workspaces w ON w.workspace_id = f.workspace_id
                      WHERE w.user_id = %(target)s
                        AND w.status <> 'deleted'
                        AND COALESCE(f.blob_sha256, f.pack_sha256) IS NOT NULL
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM workspace_file_blobs a
                      WHERE a.user_id = %(actor)s
                        AND a.sha256 = b.sha256
                        AND a.condemned_at IS NULL
                  )
                ORDER BY b.sha256
                LIMIT %(limit)s
                """,
                {
                    "target": str(target_user_id),
                    "actor": str(actor_user_id),
                    "limit": max(1, int(limit)),
                },
            )
            rows = await cur.fetchall() or []
    return [(str(r["sha256"]), int(r["byte_len"])) for r in rows]


# ---------------------------------------------------------------------------
# transfer_db (Step 4d)
# ---------------------------------------------------------------------------


class RecipientNotActiveAdminError(RuntimeError):
    """Under its role row lock, the recipient is no longer an active admin."""


async def _lock_active_recipient(cur: Any, actor: str) -> None:
    """Lock the recipient's role row (level 0a, which their own removal locks first)
    for the caller's transaction and confirm they are still an active admin."""
    await cur.execute(
        "SELECT tier FROM dalton_user_roles WHERE user_id = %(actor)s FOR UPDATE",
        {"actor": actor},
    )
    role = await cur.fetchone()
    await cur.execute(
        f"""
        SELECT EXISTS (
            SELECT 1 FROM dalton_member_removals
            WHERE target_user_id = %(actor)s AND phase IN {_REMOVED_PHASES_SQL}
        ) AS removed
        """,
        {"actor": actor},
    )
    removed = (await cur.fetchone())["removed"]
    if not role or role.get("tier") != "admin" or removed:
        raise RecipientNotActiveAdminError(
            f"recipient {actor} is no longer an active admin; "
            "transfer halted, source assets kept"
        )


class HomeHandbackPendingError(RuntimeError):
    """Files Home's turns wrote on the cloud stand-in are not on Home yet; the
    transfer, which tombstones the stand-in, waits and retries."""


# Whether files Home's turns wrote on the member's cloud stand-in are only there:
# a hand-back still owed (``OWED_SQL``), or the latest hand-back on the computer the
# stand-in is on now left files there, because it gave up or found files too large
# or unreadable. A gave-up notice counts only while no hand-back has finished after
# it: one that finished later moves ``handed_back_through`` past the notice's
# ``created_at`` and carried those files too, though it keeps the old notice when it
# had nothing new to report. Params: ``uid``, ``stand_in``.
HOME_HANDBACK_PENDING_SQL = f"""
    SELECT (
        EXISTS (
            SELECT 1 FROM home_away
            WHERE home_away.user_id = %(uid)s AND {OWED_SQL}
        )
        OR EXISTS (
            SELECT 1
            FROM workspaces s
            JOIN computers c ON c.computer_id = s.computer_id
            JOIN home_away h ON h.user_id = %(uid)s
            WHERE s.workspace_id = %(stand_in)s
              AND s.status <> 'deleted'
              AND c.status <> 'deleted'
              AND h.last_handback->>'cloud_computer_id' = c.computer_id::text
              AND (
                  (COALESCE((h.last_handback->>'failed')::boolean, false)
                   AND (h.handed_back_through IS NULL
                        OR h.handed_back_through
                           <= (h.last_handback->>'created_at')::timestamptz))
                  OR jsonb_array_length(
                      COALESCE(h.last_handback->'left_on_cloud', '[]'::jsonb)) > 0
                  OR jsonb_array_length(
                      COALESCE(h.last_handback->'unreadable', '[]'::jsonb)) > 0
              )
        )
    ) AS pending
"""


async def home_handback_pending(cur: Any, target_user_id: str) -> bool:
    """``HOME_HANDBACK_PENDING_SQL`` for ``target_user_id`` on the caller's cursor."""
    uid = str(target_user_id)
    await cur.execute(
        HOME_HANDBACK_PENDING_SQL, {"uid": uid, "stand_in": get_home_stand_in_id(uid)}
    )
    row = await cur.fetchone()
    return bool(isinstance(row, Mapping) and row.get("pending"))


class _FencedOut(Exception):
    """The row moved on, or its lease lapsed, before ``transfer_db`` committed."""


def plan_workspace_moves(
    rows: list[Mapping[str, Any]],
    *,
    member_label: str,
    taken_keys: set[str],
) -> list[dict[str, Any]]:
    """What each of the member's live workspaces becomes (§3.3 item 2).

    Home's stand-in, and a Home with nothing in it, are tombstoned; a Home with
    content gives up ``Home`` for ``<member> - Home`` and leaves ``unbound``; any
    name the recipient already holds gets a numbered spelling. Ordinary workspaces
    are named first, so a Home never takes a name one of them already has.
    """
    taken = set(taken_keys)
    plans: list[dict[str, Any]] = []
    homes: list[Mapping[str, Any]] = []
    for row in rows:
        wid = str(row["workspace_id"])
        config = row.get("config") if isinstance(row.get("config"), Mapping) else {}
        target = str(row.get("user_id") or "")
        if wid == get_home_stand_in_id(target) or config.get(HOME_STAND_IN_KEY):
            plans.append({"workspace_id": wid, "action": "tombstone"})
        elif is_home_row({**row, "workspace_id": wid}):
            homes.append(row)
        else:
            name = first_free_name(str(row.get("name") or ""), taken)
            key = workspace_name_key(name)
            taken.add(key)
            plans.append(
                {
                    "workspace_id": wid,
                    "action": "move",
                    "name": name,
                    "name_key": key,
                    "status": row.get("status"),
                    "renamed": name != row.get("name"),
                }
            )
    home_name = suffixed_name(member_label.strip() or "Member", " - Home")
    for row in homes:
        wid = str(row["workspace_id"])
        if not row.get("has_content"):
            plans.append({"workspace_id": wid, "action": "tombstone"})
            continue
        name = first_free_name(home_name, taken)
        key = workspace_name_key(name)
        taken.add(key)
        status = row.get("status")
        plans.append(
            {
                "workspace_id": wid,
                "action": "move",
                "name": name,
                "name_key": key,
                "status": "stopped" if status == "unbound" else status,
                "renamed": True,
                "former_home": True,
            }
        )
    return plans


def _free_automation_name(file_name: str, taken: set[str]) -> str:
    from src.dalton.services.automation_recycle import restored_file_name

    name = file_name
    while name in taken:
        name = restored_file_name(file_name, uuid4().hex[:8])
    return name


async def list_d3_workspace_orgs(
    target_user_id: str, *, conn: Any = None
) -> list[tuple[str, str]]:
    """``(workspace_id, org_id)`` of each shared workspace holding a private thread of
    the member's that ``transfer_member_data`` would hand over (D3)."""
    async with get_db_connection(conn) as c, c.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            """
            SELECT DISTINCT s.workspace_id::text AS workspace_id, s.org_id
            FROM conversation_threads t
            JOIN shared_workspaces s ON s.workspace_id = t.workspace_id
            WHERE t.created_by = %s AND t.workspace_shared_at IS NULL
              AND NOT COALESCE(t.has_personal_integration_data, FALSE)
            """,
            (str(target_user_id),),
        )
        return [(str(r["workspace_id"]), str(r["org_id"])) for r in await cur.fetchall()]


async def workspaces_backed_up_since(
    computer_id: str, since: Any, *, conn: Any = None
) -> bool:
    """Whether every live workspace on the computer had a complete backup pass at or
    after ``since`` (``workspaces.files_backed_up_at``)."""
    async with get_db_connection(conn) as c, c.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            """
            SELECT NOT EXISTS (
                SELECT 1 FROM workspaces
                WHERE computer_id = %s::uuid AND status <> 'deleted'
                  AND (files_backed_up_at IS NULL OR files_backed_up_at < %s)
            ) AS ok
            """,
            (str(computer_id), since),
        )
        row = await cur.fetchone()
    return bool(row and row["ok"])


async def transfer_member_data(
    *,
    removal_id: str,
    expected_attempt_gen: int,
    target_user_id: str,
    actor_user_id: str,
    member_label: str,
    cross_workspace_threads: bool,
    d3_workspace_ids: list[str],
    lease_seconds: int = 120,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Hand the member's data to the recipient in one transaction and advance the
    row to ``transfer_store``; ``None`` when fenced out, with nothing written.

    Workspaces (Home renamed or tombstoned, stand-in tombstoned, every moved one
    unbound from the member's computer to restore from its mirror), personal
    automations, monitors, shared documents and coverage units go to the recipient.
    Threads: in an ordinary workspace one whose ``user_id`` is the member's goes to
    the recipient; in a shared workspace the member's private one gets the recipient
    as ``created_by`` and the holder as ``user_id``, and the recipient is listed as a
    member there if not already, so the thread opens for them alone. A thread holding
    personal integration data stays the member's (deleted in Step 4f).

    ``cross_workspace_threads``: whether colleague sharing is on, the only setting in
    which the recipient can open a thread of theirs in a colleague's workspace; off,
    those threads stay the member's and are counted. ``d3_workspace_ids``: the
    shared workspaces whose organization the recipient has a seat in; the member's
    private threads elsewhere stay as they are and are counted. A former Home is
    hidden from colleagues on both channels, as Home was.
    """
    from src.dalton.sharing import FORMER_HOME_KEY

    target = str(target_user_id)
    actor = str(actor_user_id)
    not_personal = "NOT COALESCE(t.has_personal_integration_data, FALSE)"
    shared_private = (
        f"t.created_by = %(target)s AND t.workspace_shared_at IS NULL AND {not_personal}"
    )
    in_d3 = f"{shared_private} AND t.workspace_id = ANY(%(d3)s::uuid[])"
    in_reach = (
        ""
        if cross_workspace_threads
        else " AND EXISTS (SELECT 1 FROM workspaces w WHERE w.workspace_id = t.workspace_id"
        " AND w.user_id = %(actor)s)"
    )
    ordinary_thread = (
        f"t.user_id = %(target)s AND {not_personal}"
        " AND NOT EXISTS (SELECT 1 FROM shared_workspaces s WHERE s.workspace_id = t.workspace_id)"
    )
    ids = {"target": target, "actor": actor, "d3": [str(w) for w in d3_workspace_ids]}
    try:
        async with get_db_connection(conn) as c, c.transaction():
            async with c.cursor(row_factory=dict_row) as cur:
                await cur.execute("SET LOCAL lock_timeout = '5s'")
                await _lock_active_recipient(cur, actor)
                await cur.execute(
                    """
                    SELECT 1 FROM dalton_member_removals
                    WHERE removal_id = %(removal_id)s::uuid
                      AND attempt_gen = %(gen)s
                      AND phase = 'transferring'
                      AND step = 'transfer_db'
                      AND lease_expires_at > clock_timestamp()
                    FOR UPDATE
                    """,
                    {"removal_id": str(removal_id), "gen": int(expected_attempt_gen)},
                )
                if await cur.fetchone() is None:
                    raise _FencedOut()

                # The stand-in is tombstoned below. Hold its lock alone to the end of
                # this transaction, as a computer's retirement does (``stand_in_held``):
                # a Home turn being admitted holds the shared side while it marks the
                # member away (``mark_away``), and one after this is refused. Then
                # read again what Phase 1 read; files only on the cloud wait.
                await cur.execute(
                    "SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0)) AS held",
                    (stand_in_lock_key(target),),
                )
                if not (await cur.fetchone())["held"]:
                    raise HomeHandbackPendingError("a Home turn is being admitted onto the stand-in")
                if await home_handback_pending(cur, target):
                    raise HomeHandbackPendingError(
                        "files on the Home stand-in are not handed back yet; retrying later"
                    )

                for uid in sorted({target, actor}):
                    await auto_db.lock_user_automations(uid, conn=c)
                # The lock a workspace create or rename takes, so the names read
                # below stay the recipient's until this commits.
                await lock_user_writes(cur, actor)

                # Workspaces.
                await cur.execute(
                    """
                    SELECT name_key FROM workspaces
                    WHERE user_id = %(actor)s AND name_key IS NOT NULL
                      AND status NOT IN ('deleted', 'flash')
                    """,
                    ids,
                )
                taken_keys = {str(r["name_key"]) for r in await cur.fetchall()}
                await cur.execute(
                    """
                    SELECT w.workspace_id::text AS workspace_id, w.user_id, w.name,
                           w.status, w.config,
                           (EXISTS (SELECT 1 FROM conversation_threads t
                                    WHERE t.workspace_id = w.workspace_id)
                            OR EXISTS (SELECT 1 FROM workspace_files f
                                       WHERE f.workspace_id = w.workspace_id)
                            OR EXISTS (SELECT 1 FROM automations a
                                       WHERE a.workspace_id = w.workspace_id
                                         AND a.deleted_at IS NULL)) AS has_content
                    FROM workspaces w
                    WHERE w.user_id = %(target)s AND w.status <> 'deleted'
                    ORDER BY w.created_at, w.workspace_id
                    FOR UPDATE OF w
                    """,
                    ids,
                )
                plans = plan_workspace_moves(
                    list(await cur.fetchall()),
                    member_label=member_label,
                    taken_keys=taken_keys,
                )
                for plan in plans:
                    if plan["action"] == "tombstone":
                        await cur.execute(
                            "UPDATE workspaces SET status = 'deleted', updated_at = NOW()"
                            " WHERE workspace_id = %s",
                            (plan["workspace_id"],),
                        )
                        continue
                    await cur.execute(
                        """
                        UPDATE workspaces
                        SET user_id = %(actor)s,
                            name = %(name)s,
                            name_key = %(name_key)s,
                            status = %(status)s,
                            computer_id = NULL,
                            sandbox_id = NULL,
                            -- The member's computer settings: the recipient's
                            -- default computer takes the workspace instead.
                            -- A former Home stays private to its new owner.
                            config = (COALESCE(config, '{}'::jsonb) - %(stamp_keys)s::text[])
                                || %(marks)s::jsonb,
                            files_restore_incomplete_at = COALESCE(files_restore_incomplete_at, NOW()),
                            updated_at = NOW()
                        WHERE workspace_id = %(workspace_id)s
                        """,
                        {
                            **plan,
                            "actor": actor,
                            "stamp_keys": list(SANDBOX_STAMP_KEYS),
                            "marks": Jsonb(
                                {FORMER_HOME_KEY: True} if plan.get("former_home") else {}
                            ),
                        },
                    )
                    if plan.get("former_home"):
                        await cur.execute(
                            """
                            INSERT INTO dalton_workspace_sharing
                                (workspace_id, cos_access, web_access, updated_by, updated_at)
                            VALUES (%(workspace_id)s, 'hidden', 'hidden', %(actor)s, NOW())
                            ON CONFLICT (workspace_id) DO UPDATE
                            SET cos_access = 'hidden', web_access = 'hidden',
                                updated_by = EXCLUDED.updated_by, updated_at = NOW()
                            """,
                            {"workspace_id": plan["workspace_id"], "actor": actor},
                        )
                moved = [p for p in plans if p["action"] == "move"]

                # Personal automations.
                await cur.execute(
                    "SELECT file_name FROM automations"
                    " WHERE user_id = %(actor)s AND deleted_at IS NULL AND file_name IS NOT NULL",
                    ids,
                )
                taken_files = {str(r["file_name"]) for r in await cur.fetchall()}
                await cur.execute(
                    """
                    SELECT automation_id::text AS automation_id, file_name
                    FROM automations
                    WHERE user_id = %(target)s AND scope <> 'company' AND deleted_at IS NULL
                    ORDER BY created_at, automation_id
                    FOR UPDATE
                    """,
                    ids,
                )
                renamed_automations = 0
                automations = list(await cur.fetchall())
                for auto in automations:
                    file_name = auto.get("file_name")
                    if file_name is not None:
                        free = _free_automation_name(str(file_name), taken_files)
                        renamed_automations += free != file_name
                        taken_files.add(free)
                        file_name = free
                    await cur.execute(
                        "UPDATE automations SET user_id = %s, file_name = %s"
                        " WHERE automation_id = %s::uuid",
                        (actor, file_name, auto["automation_id"]),
                    )

                counts: dict[str, int] = {}
                for key, sql in (
                    (
                        "monitors",
                        (
                            "UPDATE dalton_monitors SET owner_user_id = %(actor)s, updated_at = NOW()"
                            " WHERE owner_user_id = %(target)s"
                        ),
                    ),
                    (
                        "shared_documents",
                        (
                            "UPDATE dalton_shared_documents SET owner_user_id = %(actor)s"
                            " WHERE owner_user_id = %(target)s"
                        ),
                    ),
                    (
                        "coverage_units_owned",
                        (
                            "UPDATE dalton_coverage_units SET owner_user_id = %(actor)s"
                            " WHERE owner_user_id = %(target)s"
                        ),
                    ),
                    (
                        "coverage_units_led",
                        (
                            "UPDATE dalton_coverage_units SET lead_analyst_user_id = %(actor)s"
                            " WHERE lead_analyst_user_id = %(target)s"
                        ),
                    ),
                    # ① A thread in an ordinary workspace.
                    (
                        "threads",
                        (
                            "UPDATE conversation_threads t SET user_id = %(actor)s"
                            f" WHERE {ordinary_thread}{in_reach}"
                        ),
                    ),
                    # ③ The recipient listed where ② leaves them a thread, written
                    # here so a rollback takes it too (``shared_workspaces.add_member``
                    # commits on a connection of its own).
                    (
                        "shared_memberships_added",
                        f"""
                        INSERT INTO shared_workspace_members (workspace_id, user_id, role, added_by)
                        SELECT DISTINCT t.workspace_id, %(actor)s, 'member', %(actor)s
                        FROM conversation_threads t
                        JOIN shared_workspaces s ON s.workspace_id = t.workspace_id
                        WHERE {in_d3}
                        ON CONFLICT (workspace_id, user_id) DO NOTHING
                        """,
                    ),
                    # ② The member's private thread in a shared workspace (D3(b)).
                    (
                        "shared_private_threads",
                        f"""
                        UPDATE conversation_threads t
                        SET created_by = %(actor)s, user_id = s.holder_id
                        FROM shared_workspaces s
                        WHERE s.workspace_id = t.workspace_id AND {in_d3}
                        """,
                    ),
                    # What stays the member's, counted for the ledger.
                    (
                        "skipped_cross_workspace_threads",
                        f"SELECT 1 FROM conversation_threads t WHERE {ordinary_thread}",
                    ),
                    (
                        "skipped_d3_no_seat",
                        f"""
                        SELECT 1 FROM conversation_threads t
                        JOIN shared_workspaces s ON s.workspace_id = t.workspace_id
                        WHERE {shared_private}
                        """,
                    ),
                ):
                    await cur.execute(sql, ids)
                    counts[key] = cur.rowcount

            updated = await advance_member_transfer_step(
                removal_id=removal_id,
                expected_attempt_gen=expected_attempt_gen,
                expected_step="transfer_db",
                next_step="transfer_store",
                summary_patch={
                    "transfer_db": {
                        "workspaces": len(moved),
                        "workspaces_renamed": sum(1 for p in moved if p["renamed"]),
                        "workspaces_tombstoned": len(plans) - len(moved),
                        "automations": len(automations),
                        "automations_renamed": renamed_automations,
                        **counts,
                    }
                },
                lease_seconds=lease_seconds,
                conn=c,
            )
            if updated is None:
                raise _FencedOut()
            return updated
    except _FencedOut:
        return None


# ``former_memos``' listing row and its "filed in the Drive" mark (``_CATALOG``, ``_MOVED``).
MEMO_CATALOG_KEY: str = "memo.md"
MEMO_MOVED_KEY: str = "moved_to"


def _key_tag(user_id: str, size: int | None = 8) -> str:
    """The member's id as a store key may carry it (``validate_store_key``): its first
    ``size`` letters and digits, or the whole id with ``size=None``."""
    if size is None:
        return re.sub(r"[^A-Za-z0-9_.@+~-]", "", str(user_id)).strip(".") or "member"
    return re.sub(r"[^A-Za-z0-9_-]", "", str(user_id))[:size] or "member"


async def _move_store_rows(
    cur: Any,
    *,
    match: str,
    new_prefix: str,
    renamed_keys: tuple[str, str],
    value: str,
    params: Mapping[str, Any],
) -> tuple[int, int]:
    """Move every ``store`` row ``match`` picks (alias ``s``) to ``new_prefix``: under
    its own key where the recipient has none, else under the first of
    ``renamed_keys`` that is free, else under the last (the member's whole id),
    so no row stays behind for Step 4f to delete. Answers (moved, renamed)."""
    counts: list[int] = []
    for key in ("s.key", renamed_keys[0]):
        await cur.execute(
            f"""
            UPDATE store s
            SET prefix = {new_prefix}, key = {key}, value = {value}
            WHERE {match}
              AND NOT EXISTS (
                  SELECT 1 FROM store d WHERE d.prefix = {new_prefix} AND d.key = {key}
              )
            """,
            params,
        )
        counts.append(cur.rowcount)
    await cur.execute(
        f"UPDATE store s SET prefix = {new_prefix}, key = {renamed_keys[1]}, value = {value}"
        f" WHERE {match}",
        params,
    )
    return counts[0], counts[1] + cur.rowcount


async def transfer_member_store(
    *,
    removal_id: str,
    expected_attempt_gen: int,
    target_user_id: str,
    actor_user_id: str,
    lease_seconds: int = 120,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Move the member's memos and workspace memory to the recipient's store label in
    one transaction and advance the row to ``retire_source_user``; ``None`` when
    fenced out, with nothing written.

    - Workspace memory: every ``<member>.workspaces.<ws>.*`` namespace whose
      workspace ``transfer_db`` gave the recipient is renamed to
      ``<recipient>.workspaces.<ws>.*``, where ``/api/v1/memory`` and the agent
      read it for the workspace's owner. The member's personal memory stays and is
      deleted by ``retire_source_user`` (D4(a)).
    - Memos (``former_memos.namespace``): the ``<member>.memos`` rows move to
      ``<recipient>.memos`` without their ``moved_to`` mark, so the recipient's own
      pass files them into their Drive once Drive is on. The stored original keeps
      its object key and stays referenced from the recipient's row.
    - Drive spaces (``drive_spaces``) are not handed over here: Drive is off, and
      upstream migration 163 refuses the ``team`` kind the design used for a
      member's space. That waits until Drive is turned on.

    A key the recipient already holds is moved as ``from-<member>/<key>`` (memory)
    or ``<key>-from-<member>`` (memos), ``<member>`` the first 8 characters of the
    member's id, or the whole id when that is taken too; every row moves. A rerun
    finds nothing left to move. The recipient's role row is locked and checked in
    the same transaction, as ``transfer_db`` does.
    """
    from src.server.services.drive import former_memos

    target = str(target_user_id)
    actor = str(actor_user_id)
    tag, full = _key_tag(target), _key_tag(target, size=None)
    params = {
        "target_label": store_label(target),
        "actor_label": store_label(actor),
        "ws_root": f"{store_label(target)}.workspaces.",
        "actor": actor,
        "memos_from": ".".join(former_memos.namespace(target)),
        "memos_to": ".".join(former_memos.namespace(actor)),
        "catalog": MEMO_CATALOG_KEY,
        "memory_key": f"from-{tag}/",
        "memo_suffix": f"-from-{tag}",
        "memory_key_full": f"from-{full}/",
        "memo_suffix_full": f"-from-{full}",
        "moved_mark": MEMO_MOVED_KEY,
    }
    memory_match = (
        "left(s.prefix, length(%(ws_root)s)) = %(ws_root)s"
        " AND EXISTS (SELECT 1 FROM workspaces w"
        " WHERE w.workspace_id::text = lower(split_part(s.prefix, '.', 3))"
        " AND w.user_id = %(actor)s)"
    )
    memo_match = "s.prefix = %(memos_from)s AND s.key <> %(catalog)s"
    try:
        async with get_db_connection(conn) as c, c.transaction():
            async with c.cursor(row_factory=dict_row) as cur:
                await cur.execute("SET LOCAL lock_timeout = '5s'")
                await _lock_active_recipient(cur, actor)
                await cur.execute(
                    """
                    SELECT 1 FROM dalton_member_removals
                    WHERE removal_id = %(removal_id)s::uuid
                      AND attempt_gen = %(gen)s
                      AND phase = 'transferring'
                      AND step = 'transfer_store'
                      AND lease_expires_at > clock_timestamp()
                    FOR UPDATE
                    """,
                    {"removal_id": str(removal_id), "gen": int(expected_attempt_gen)},
                )
                if await cur.fetchone() is None:
                    raise _FencedOut()

                memory = await _move_store_rows(
                    cur,
                    match=memory_match,
                    new_prefix="%(actor_label)s || substr(s.prefix, length(%(target_label)s) + 1)",
                    renamed_keys=("%(memory_key)s || s.key", "%(memory_key_full)s || s.key"),
                    value="s.value",
                    params=params,
                )
                memos = await _move_store_rows(
                    cur,
                    match=memo_match,
                    new_prefix="%(memos_to)s",
                    renamed_keys=("s.key || %(memo_suffix)s", "s.key || %(memo_suffix_full)s"),
                    value="s.value - %(moved_mark)s",
                    params=params,
                )

            updated = await advance_member_transfer_step(
                removal_id=removal_id,
                expected_attempt_gen=expected_attempt_gen,
                expected_step="transfer_store",
                next_step="retire_source_user",
                summary_patch={
                    "transfer_store": {
                        "workspace_memory": memory[0] + memory[1],
                        "workspace_memory_renamed": memory[1],
                        "memos": memos[0] + memos[1],
                        "memos_renamed": memos[1],
                        "drive_spaces": "skipped_until_drive_on",
                    }
                },
                lease_seconds=lease_seconds,
                conn=c,
            )
            if updated is None:
                raise _FencedOut()
            return updated
    except _FencedOut:
        return None


# ---------------------------------------------------------------------------
# retire_source_user (Step 4f)
# ---------------------------------------------------------------------------


async def lock_live_member_transfer(
    conn: Any,
    *,
    removal_id: str,
    expected_attempt_gen: int,
    expected_step: str,
) -> bool:
    """Lock the ledger row in the caller's write transaction if this worker still holds
    it at ``expected_step`` with a live lease; ``False`` means roll back."""
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            """
            SELECT 1 FROM dalton_member_removals
            WHERE removal_id = %(removal_id)s::uuid
              AND attempt_gen = %(gen)s
              AND phase = 'transferring'
              AND step = %(step)s
              AND lease_expires_at > clock_timestamp()
            FOR UPDATE
            """,
            {
                "removal_id": str(removal_id),
                "gen": int(expected_attempt_gen),
                "step": str(expected_step),
            },
        )
        return await cur.fetchone() is not None


async def lock_retire_or_fenced(
    conn: Any,
    *,
    removal_id: str,
    expected_attempt_gen: int,
    target_user_id: str,
    actor_user_id: str,
) -> bool:
    """Open a ``retire_source_user`` write: the member's Supabase-sync and account
    locks (taken before any role row, as Phase 1 takes them), then the recipient's
    role row with the same check ``transfer_db`` makes (raises
    ``RecipientNotActiveAdminError``), then the ledger row. ``False`` when fenced out."""
    target = str(target_user_id)
    await conn.execute("SET LOCAL lock_timeout = '5s'")
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtext('dalton_supabase_sync:' || %s))", (target,)
    )
    await conn.execute(
        "SELECT pg_advisory_xact_lock(%s)", (account_advisory_lock_key(target),)
    )
    async with conn.cursor(row_factory=dict_row) as cur:
        await _lock_active_recipient(cur, str(actor_user_id))
    return await lock_live_member_transfer(
        conn,
        removal_id=removal_id,
        expected_attempt_gen=expected_attempt_gen,
        expected_step="retire_source_user",
    )


async def retire_source_user_rows(
    conn: Any,
    *,
    target_user_id: str,
    workspace_ids: list[str],
    thread_ids: list[str],
    automation_ids: list[str],
    store_prefixes: list[str],
    candidate_rows: dict[str, list[str]],
) -> dict[str, int]:
    """The last writes of a transfer, in the caller's fenced transaction: the frozen
    plan's leftover content rows, its ``store`` prefixes and the attachment / upload /
    transcription rows whose objects are gone, the member's personal settings and
    credentials (the expired purge's own deletes), then the ``users`` row itself.

    Deleting ``users`` cascades what still hangs off it (§3.1), the member's personal
    Drive space included: Drive is off and its handover waits until Drive is turned
    on, so no Drive row is touched here by name.
    """
    target = str(target_user_id)
    stats = await purge_sql.execute_purge_content_in_tx(
        conn,
        target_user_id=target,
        workspace_ids=workspace_ids,
        thread_ids=thread_ids,
        drive_space_ids=[],
        automation_ids=automation_ids,
    )
    stats["store_rows"] = await content_sql.delete_store_prefixes(conn, store_prefixes)
    stats["candidate_rows"] = await content_sql.delete_candidate_rows(
        conn, target, candidate_rows
    )
    stats.update(await purge_sql.execute_purge_db_in_tx(conn, target_user_id=target))
    stats.pop("users_anonymized", None)
    async with conn.cursor() as cur:
        await cur.execute("DELETE FROM users WHERE user_id = %s", (target,))
        stats["users_deleted"] = max(0, int(cur.rowcount or 0))
    return stats


async def commit_member_transfer_done(
    conn: Any,
    *,
    removal_id: str,
    expected_attempt_gen: int,
    summary_patch: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """``transferring / retire_source_user`` -> ``completed / done`` under the generation
    and live-lease fence; ``None`` when fenced out."""
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            f"""
            UPDATE dalton_member_removals
            SET phase = 'completed',
                step = 'done',
                supabase_synced = TRUE,
                settled_at = clock_timestamp(),
                lease_owner = NULL,
                lease_expires_at = NULL,
                attempt_count = 0,
                last_error = NULL,
                summary_json = COALESCE(summary_json, '{{}}'::jsonb) || %(patch)s::jsonb,
                updated_at = clock_timestamp()
            WHERE removal_id = %(removal_id)s::uuid
              AND attempt_gen = %(gen)s
              AND phase = 'transferring'
              AND step = 'retire_source_user'
              AND lease_expires_at > clock_timestamp()
            RETURNING {_LEDGER_COLS}
            """,
            {
                "removal_id": str(removal_id),
                "gen": int(expected_attempt_gen),
                "patch": Jsonb(dict(summary_patch or {})),
            },
        )
        return _normalize_row(await cur.fetchone())


__all__ = [
    "TRANSFER_ACTIVE_STEPS",
    "TRANSFER_STEP_ORDER",
    "RecipientNotActiveAdminError",
    "advance_member_transfer_step",
    "claim_due_transferring_member_removal",
    "commit_member_transfer_done",
    "list_d3_workspace_orgs",
    "list_uncopied_workspace_blobs",
    "lock_live_member_transfer",
    "lock_retire_or_fenced",
    "plan_workspace_moves",
    "recipient_is_active_admin",
    "record_transfer_computer_backup",
    "retire_source_user_rows",
    "transfer_member_data",
    "transfer_member_store",
    "workspaces_backed_up_since",
]
