"""Raw psycopg3 SQL queries for ``dalton_member_removals`` (Lane 245 Step 1a)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Mapping

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from src.server.database.pool import get_db_connection

ACTIVE_BLOCKING_PHASES: tuple[str, ...] = (
    "transferring",
    "sealed",
    "trashed",
    "purging",
)
ACTIVE_BLOCKING_PHASE_SET: frozenset[str] = frozenset(ACTIVE_BLOCKING_PHASES)

REMOVAL_MODES: frozenset[str] = frozenset(
    {"transfer_to_admin", "seal_external", "trash_30d"}
)
REMOVAL_PHASES: frozenset[str] = frozenset(
    {
        "transferring",
        "completed",
        "sealed",
        "trashed",
        "restored",
        "purging",
        "purged",
    }
)


def _normalize_row(row: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    if out.get("removal_id") is not None:
        out["removal_id"] = str(out["removal_id"])
    return out


async def get_active_removal_phase(
    user_id: str,
    *,
    conn: Any = None,
) -> str | None:
    """Return the active blocking phase for ``user_id``, or ``None`` if not blocked."""
    uid = str(user_id or "").strip()
    if not uid:
        return None
    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT phase
                FROM dalton_member_removals
                WHERE target_user_id = %s
                  AND phase IN ('transferring', 'sealed', 'trashed', 'purging')
                LIMIT 1
                """,
                (uid,),
            )
            row = await cur.fetchone()
            if not row or not row.get("phase"):
                return None
            phase = str(row["phase"]).strip().lower()
            return phase if phase in ACTIVE_BLOCKING_PHASE_SET else None


async def has_active_member_removal(
    user_id: str,
    *,
    conn: Any = None,
) -> bool:
    """Return True iff ``user_id`` has a blocking row in ``dalton_member_removals``."""
    return await get_active_removal_phase(user_id, conn=conn) is not None


async def get_active_removal_phase_by_email(
    email: str,
    *,
    conn: Any = None,
) -> str | None:
    """Return the active blocking phase for normalized ``email``, or ``None``."""
    norm_email = str(email or "").strip().lower()
    if not norm_email:
        return None
    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT phase
                FROM dalton_member_removals
                WHERE email_snapshot = LOWER(BTRIM(%s))
                  AND phase IN ('transferring', 'sealed', 'trashed', 'purging')
                LIMIT 1
                """,
                (norm_email,),
            )
            row = await cur.fetchone()
            if not row or not row.get("phase"):
                return None
            phase = str(row["phase"]).strip().lower()
            return phase if phase in ACTIVE_BLOCKING_PHASE_SET else None


async def has_active_member_removal_by_email(
    email: str,
    *,
    conn: Any = None,
) -> bool:
    """Return True iff normalized ``email`` has an active blocking removal row."""
    return await get_active_removal_phase_by_email(email, conn=conn) is not None


async def list_active_removal_identities(
    *,
    conn: Any = None,
) -> tuple[set[str], set[str]]:
    """Return ``(user_ids, email_snapshots)`` for all active blocking removal rows."""
    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT target_user_id, email_snapshot
                FROM dalton_member_removals
                WHERE phase IN ('transferring', 'sealed', 'trashed', 'purging')
                """
            )
            rows = await cur.fetchall() or []
    user_ids: set[str] = set()
    emails: set[str] = set()
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        uid = str(row.get("target_user_id") or "").strip()
        if uid:
            user_ids.add(uid)
        email = str(row.get("email_snapshot") or "").strip().lower()
        if email:
            emails.add(email)
    return user_ids, emails


async def get_active_member_removal(
    user_id: str,
    *,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Return the active blocking ``dalton_member_removals`` row for ``user_id``, or None."""
    uid = str(user_id or "").strip()
    if not uid:
        return None
    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT
                    removal_id::text AS removal_id,
                    target_user_id,
                    actor_user_id,
                    mode,
                    phase,
                    step,
                    previous_tier,
                    email_snapshot,
                    name_snapshot,
                    removed_at,
                    purge_after,
                    settled_at,
                    restored_by_user_id,
                    restored_at,
                    runtime_stopped,
                    supabase_synced,
                    coverage_unbound,
                    coverage_restored,
                    attempt_gen,
                    lease_owner,
                    lease_expires_at,
                    attempt_count,
                    next_retry_at,
                    last_error,
                    automation_snapshot,
                    summary_json,
                    updated_at
                FROM dalton_member_removals
                WHERE target_user_id = %s
                  AND phase IN ('transferring', 'sealed', 'trashed', 'purging')
                LIMIT 1
                """,
                (uid,),
            )
            return _normalize_row(await cur.fetchone())


async def insert_member_removal(
    *,
    target_user_id: str,
    actor_user_id: str,
    mode: str,
    phase: str,
    previous_tier: str,
    email_snapshot: str,
    name_snapshot: str | None = None,
    step: str = "pending_ops",
    purge_after: datetime | None = None,
    runtime_stopped: bool = False,
    supabase_synced: bool = False,
    coverage_unbound: bool = False,
    coverage_restored: bool = True,
    automation_snapshot: list[dict[str, Any]] | None = None,
    summary_json: dict[str, Any] | None = None,
    removal_id: str | None = None,
    conn: Any = None,
) -> dict[str, Any]:
    """Insert a row into ``dalton_member_removals`` and return the inserted record."""
    resolved_id = str(uuid.UUID(removal_id)) if removal_id else str(uuid.uuid4())
    uid = str(target_user_id or "").strip()
    actor = str(actor_user_id or "").strip()
    norm_mode = str(mode or "").strip().lower()
    norm_phase = str(phase or "").strip().lower()
    norm_tier = str(previous_tier or "").strip().lower()
    norm_email = str(email_snapshot or "").strip().lower()
    norm_step = str(step or "pending_ops").strip().lower()
    if norm_mode not in REMOVAL_MODES:
        raise ValueError(f"Unsupported removal mode: {mode!r}")
    if norm_phase not in REMOVAL_PHASES:
        raise ValueError(f"Unsupported removal phase: {phase!r}")
    if not uid or not actor:
        raise ValueError("target_user_id and actor_user_id are required")

    auto_snap = list(automation_snapshot) if automation_snapshot is not None else []
    summary = dict(summary_json) if summary_json is not None else {}

    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                INSERT INTO dalton_member_removals (
                    removal_id,
                    target_user_id,
                    actor_user_id,
                    mode,
                    phase,
                    step,
                    previous_tier,
                    email_snapshot,
                    name_snapshot,
                    purge_after,
                    runtime_stopped,
                    supabase_synced,
                    coverage_unbound,
                    coverage_restored,
                    automation_snapshot,
                    summary_json
                )
                VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s
                )
                RETURNING
                    removal_id::text AS removal_id,
                    target_user_id,
                    actor_user_id,
                    mode,
                    phase,
                    step,
                    previous_tier,
                    email_snapshot,
                    name_snapshot,
                    removed_at,
                    purge_after,
                    settled_at,
                    restored_by_user_id,
                    restored_at,
                    runtime_stopped,
                    supabase_synced,
                    coverage_unbound,
                    coverage_restored,
                    attempt_gen,
                    lease_owner,
                    lease_expires_at,
                    attempt_count,
                    next_retry_at,
                    last_error,
                    automation_snapshot,
                    summary_json,
                    updated_at
                """,
                (
                    resolved_id,
                    uid,
                    actor,
                    norm_mode,
                    norm_phase,
                    norm_step,
                    norm_tier,
                    norm_email,
                    name_snapshot,
                    purge_after,
                    bool(runtime_stopped),
                    bool(supabase_synced),
                    bool(coverage_unbound),
                    bool(coverage_restored),
                    Jsonb(auto_snap),
                    Jsonb(summary),
                ),
            )
            row = await cur.fetchone()
            return _normalize_row(row) or {
                "removal_id": resolved_id,
                "target_user_id": uid,
                "actor_user_id": actor,
                "mode": norm_mode,
                "phase": norm_phase,
                "step": norm_step,
                "previous_tier": norm_tier,
                "email_snapshot": norm_email,
                "name_snapshot": name_snapshot,
                "purge_after": purge_after,
                "runtime_stopped": bool(runtime_stopped),
                "supabase_synced": bool(supabase_synced),
                "coverage_unbound": bool(coverage_unbound),
                "coverage_restored": bool(coverage_restored),
                "automation_snapshot": auto_snap,
                "summary_json": summary,
            }
