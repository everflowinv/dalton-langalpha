"""Read-only SQL for a removed member's content plan (member-removal design §11.1, §11.4).

Every query runs on the caller's connection and transaction, so the plan is
computed in the same transaction that freezes it into ``summary_json``.
Nothing here writes.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from psycopg.rows import dict_row


async def _ids(conn: Any, sql: str, params: dict[str, Any]) -> list[str]:
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(sql, params)
        return [str(r["id"]) for r in await cur.fetchall()]


async def select_member_workspaces(conn: Any, user_id: str) -> tuple[list[str], list[str]]:
    """``(keep, delete)``: the member's own workspaces (Home and its stand-ins included), split on publications.

    A workspace holding a compliance publication is kept whole (D2(a)).
    """
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            """
            SELECT w.workspace_id::text AS id,
                   EXISTS (
                       SELECT 1 FROM dalton_publications p
                        WHERE p.workspace_id = w.workspace_id
                   ) AS keep
              FROM workspaces w
             WHERE w.user_id = %(user_id)s
             ORDER BY w.workspace_id
            """,
            {"user_id": user_id},
        )
        rows = await cur.fetchall()
    keep = [r["id"] for r in rows if r["keep"]]
    delete = [r["id"] for r in rows if not r["keep"]]
    return keep, delete


async def select_member_threads(
    conn: Any,
    user_id: str,
    keep_workspace_ids: Sequence[str],
    *,
    personal_integration_only: bool = False,
) -> list[str]:
    """Threads the member owns, by the rule thread auth uses.

    An ordinary workspace's thread belongs to ``COALESCE(t.user_id, w.user_id)``;
    a shared workspace's thread to its ``created_by`` while still private
    (``t.user_id`` there may be the member, the holder or null). Threads in a
    kept workspace stay, except those holding personal integration data,
    which only their owner may read. ``personal_integration_only`` (the
    transfer plan) keeps to those alone.
    """
    scope = (
        "COALESCE(t.has_personal_integration_data, FALSE)"
        if personal_integration_only
        else "(NOT (t.workspace_id = ANY(%(keep)s::uuid[])) "
        "OR COALESCE(t.has_personal_integration_data, FALSE))"
    )
    return await _ids(
        conn,
        f"""
        SELECT t.conversation_thread_id::text AS id
          FROM conversation_threads t
          JOIN workspaces w ON w.workspace_id = t.workspace_id
          LEFT JOIN shared_workspaces s ON s.workspace_id = t.workspace_id
         WHERE (
                   (s.workspace_id IS NULL AND COALESCE(t.user_id, w.user_id) = %(user_id)s)
                OR (s.workspace_id IS NOT NULL
                    AND t.created_by = %(user_id)s
                    AND t.workspace_shared_at IS NULL)
               )
           AND {scope}
         ORDER BY t.conversation_thread_id
        """,
        {"user_id": user_id, "keep": list(keep_workspace_ids)},
    )


async def select_member_computers(conn: Any, user_id: str) -> list[str]:
    return await _ids(
        conn,
        "SELECT computer_id::text AS id FROM computers "
        "WHERE user_id = %(user_id)s AND status <> 'deleted' ORDER BY computer_id",
        {"user_id": user_id},
    )


async def select_store_prefixes(conn: Any, label: str) -> list[str]:
    """Every ``store`` namespace under the member's label (``label`` itself or ``label.*``)."""
    return await _ids(
        conn,
        "SELECT DISTINCT prefix AS id FROM store "
        "WHERE prefix = %(label)s OR left(prefix, length(%(label)s) + 1) = %(label)s || '.' "
        "ORDER BY prefix",
        {"label": label},
    )


async def select_personal_drive_spaces(conn: Any, user_id: str) -> list[str]:
    return await _ids(
        conn,
        "SELECT space_id::text AS id FROM drive_spaces "
        "WHERE kind = 'personal' AND user_id = %(user_id)s ORDER BY space_id",
        {"user_id": user_id},
    )


async def select_personal_automations(
    conn: Any, user_id: str, keep_workspace_ids: Sequence[str]
) -> list[str]:
    """Personal automations, less those bound to a kept workspace."""
    return await _ids(
        conn,
        """
        SELECT automation_id::text AS id FROM automations
         WHERE user_id = %(user_id)s AND scope <> 'company'
           AND (workspace_id IS NULL OR NOT (workspace_id = ANY(%(keep)s::uuid[])))
         ORDER BY automation_id
        """,
        {"user_id": user_id, "keep": list(keep_workspace_ids)},
    )


async def select_upload_keys_by_id(conn: Any, upload_ids: Sequence[str]) -> list[tuple[str, str]]:
    """``[(upload_id, object_key)]`` for large uploads a deleted thread's history names."""
    if not upload_ids:
        return []
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT upload_id, object_key FROM dalton_chat_file_uploads "
            "WHERE upload_id = ANY(%(ids)s::text[])",
            {"ids": list(upload_ids)},
        )
        return [(r["upload_id"], str(r["object_key"] or "").strip().lstrip("/")) for r in await cur.fetchall()]


async def select_bound_transcription_keys(
    conn: Any,
    user_id: str,
    delete_thread_ids: Sequence[str],
    delete_workspace_ids: Sequence[str],
) -> list[str]:
    """Keys of the member's transcription jobs a surviving thread or a live workspace still holds.

    The workspace binding stands on its own: whoever can read the workspace
    reads the job, whether or not its thread is still there.
    """
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            """
            SELECT j.source_object_key AS src, j.result_object_key AS res
              FROM dalton_transcription_jobs j
             WHERE j.created_by_user_id = %(user_id)s
               AND (
                     (j.thread_id <> ''
                      AND NOT (j.thread_id = ANY(%(threads)s::text[]))
                      AND EXISTS (
                          SELECT 1 FROM conversation_threads t
                           WHERE t.conversation_thread_id::text = j.thread_id
                      ))
                  OR (NOT (lower(j.workspace_id) = ANY(%(workspaces)s::text[]))
                      AND EXISTS (
                          SELECT 1 FROM workspaces w
                           WHERE w.workspace_id::text = lower(j.workspace_id)
                             AND w.status <> 'deleted'
                      ))
                   )
            """,
            {
                "user_id": user_id,
                "threads": list(delete_thread_ids),
                "workspaces": [str(w).lower() for w in delete_workspace_ids],
            },
        )
        rows = await cur.fetchall()
    out: list[str] = []
    for r in rows:
        for key in (r["src"], r["res"]):
            clean = str(key or "").strip().lstrip("/")
            if clean:
                out.append(clean)
    return out


async def select_held_member_uploads(
    conn: Any,
    user_id: str,
    delete_thread_ids: Sequence[str],
    delete_workspace_ids: Sequence[str],
) -> list[tuple[str, str]]:
    """``[(upload_id, object_key)]`` of the member's large uploads a surviving workspace still holds.

    Two holds, both by workspace rather than by history: a received upload
    (``ready``, ``used_at`` set) in a live workspace outside the plan, which
    cold recovery reads by workspace; and any upload in a workspace where a
    surviving thread sits, since a message steered into that thread may name
    it only in the checkpoint, which this check does not decode.
    """
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            """
            SELECT u.upload_id, u.object_key
              FROM dalton_chat_file_uploads u
             WHERE u.user_id = %(user_id)s
               AND (
                     (u.state = 'ready' AND u.used_at IS NOT NULL AND u.cleaned_at IS NULL
                      AND NOT (lower(u.workspace_id) = ANY(%(workspaces)s::text[]))
                      AND EXISTS (
                          SELECT 1 FROM workspaces w
                           WHERE w.workspace_id::text = lower(u.workspace_id)
                             AND w.status <> 'deleted'
                      ))
                  OR EXISTS (
                          SELECT 1 FROM conversation_threads t
                           WHERE t.workspace_id::text = lower(u.workspace_id)
                             AND NOT (t.conversation_thread_id = ANY(%(threads)s::uuid[]))
                      )
                   )
            """,
            {
                "user_id": user_id,
                "threads": list(delete_thread_ids),
                "workspaces": [str(w).lower() for w in delete_workspace_ids],
            },
        )
        return [(r["upload_id"], str(r["object_key"] or "").strip().lstrip("/")) for r in await cur.fetchall()]
