"""Raw psycopg3 SQL for the internal member transfer (``transfer_to_admin``), Lane 245 Step 4c.

The ledger claim and fenced step advance for ``phase = 'transferring'`` rows, the
recipient check, and the workspace blob listing for ``copy_ws_blobs``
(``docs/dalton/design/member-removal.md`` §3.3, §11.5). Nothing here changes who
owns a workspace; that is ``transfer_db`` (Step 4d).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from src.dalton.database.member_removals import (
    _LEDGER_COLS,
    _normalize_row,
)
from src.server.database.pool import get_db_connection

TRANSFER_STEP_ORDER: tuple[str, ...] = (
    "stop_and_backup",
    "copy_ws_blobs",
    "transfer_db",
    "transfer_store",
    "retire_source_user",
    "done",
)
TRANSFER_ACTIVE_STEPS: frozenset[str] = frozenset(TRANSFER_STEP_ORDER[:-1])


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
                """
                SELECT
                    EXISTS (
                        SELECT 1 FROM dalton_user_roles
                        WHERE user_id = %(uid)s AND tier = 'admin'
                    ) AS is_admin,
                    EXISTS (
                        SELECT 1 FROM dalton_member_removals
                        WHERE target_user_id = %(uid)s
                          AND phase IN ('transferring', 'sealed', 'trashed', 'purging', 'purged')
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


__all__ = [
    "TRANSFER_ACTIVE_STEPS",
    "TRANSFER_STEP_ORDER",
    "advance_member_transfer_step",
    "claim_due_transferring_member_removal",
    "list_uncopied_workspace_blobs",
    "recipient_is_active_admin",
    "record_transfer_computer_backup",
]
