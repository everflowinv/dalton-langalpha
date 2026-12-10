"""Raw psycopg3 SQL queries for ``dalton_member_removals`` (Lane 245 Step 1a / 2b / 2c)."""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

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

# Phases that permanently or actively block access by target_user_id (UUID).
# ``purged`` and ``completed`` (a finished transfer, whose ``users`` row is gone)
# are included here so stale JWTs and an ``/auth/sync`` already in flight stay
# rejected forever, while email-based checks stay scoped to ACTIVE_BLOCKING_PHASES
# so a new UUID with the same email can still join the roster and sign in.
UUID_BLOCKING_PHASES: tuple[str, ...] = (
    *ACTIVE_BLOCKING_PHASES,
    "purged",
    "completed",
)
UUID_BLOCKING_PHASE_SET: frozenset[str] = frozenset(UUID_BLOCKING_PHASES)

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

SUPPORTED_STEP2B_MODES: tuple[str, ...] = ("seal_external", "trash_30d")
SUPPORTED_STEP2B_PHASES: tuple[str, ...] = ("sealed", "trashed", "restored")
SUPPORTED_STEP2D_PHASES: tuple[str, ...] = ("sealed", "trashed", "restored", "purging")

_LEDGER_COLS = """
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
"""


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
    """Return the UUID-blocking removal phase for ``user_id``, or ``None`` if not blocked.

    Includes ``purged`` and ``completed`` so old tokens/JWTs for a purged or
    transferred-away UUID stay rejected
    indefinitely, while email lookups remain limited to active non-purged phases.
    """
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
                  AND phase IN ('transferring', 'sealed', 'trashed', 'purging', 'purged', 'completed')
                ORDER BY CASE WHEN phase IN ('purged', 'completed') THEN 1 ELSE 0 END ASC,
                         updated_at DESC
                LIMIT 1
                """,
                (uid,),
            )
            row = await cur.fetchone()
            if not row or not row.get("phase"):
                return None
            phase = str(row["phase"]).strip().lower()
            return phase if phase in UUID_BLOCKING_PHASE_SET else None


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
    """Return ``(blocked_user_ids, active_email_snapshots)`` for bootstrap/roster sync.

    ``blocked_user_ids`` includes ``purged`` UUIDs (so a purged UUID is never
    re-granted a role), while ``active_email_snapshots`` excludes ``purged`` so
    a newly registered UUID with the same email can join the roster normally.
    """
    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT target_user_id, email_snapshot, phase
                FROM dalton_member_removals
                WHERE phase IN ('transferring', 'sealed', 'trashed', 'purging', 'purged', 'completed')
                """
            )
            rows = await cur.fetchall() or []
    user_ids: set[str] = set()
    emails: set[str] = set()
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        phase = str(row.get("phase") or "").strip().lower()
        uid = str(row.get("target_user_id") or "").strip()
        if uid and phase in UUID_BLOCKING_PHASE_SET:
            user_ids.add(uid)
        email = str(row.get("email_snapshot") or "").strip().lower()
        if email and phase in ACTIVE_BLOCKING_PHASE_SET:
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


async def list_active_member_removals(
    *,
    conn: Any = None,
) -> list[dict[str, Any]]:
    """Return active blocking ``dalton_member_removals`` rows ordered by ``removed_at DESC``."""
    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT {_LEDGER_COLS}, clock_timestamp() AS db_now
                FROM dalton_member_removals
                WHERE phase IN ('transferring', 'sealed', 'trashed', 'purging')
                ORDER BY removed_at DESC, removal_id DESC
                """
            )
            rows = await cur.fetchall() or []
            return [
                normalized
                for row in rows
                if isinstance(row, Mapping)
                and (normalized := _normalize_row(row)) is not None
            ]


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


async def get_member_removal_by_id(
    removal_id: str,
    *,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Fetch a single ``dalton_member_removals`` row by ``removal_id`` (no row lock)."""
    rid = str(removal_id or "").strip()
    if not rid:
        return None
    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT {_LEDGER_COLS}
                FROM dalton_member_removals
                WHERE removal_id = %s::uuid
                """,
                (rid,),
            )
            return _normalize_row(await cur.fetchone())


async def get_latest_member_removal(
    user_id: str,
    *,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Return the most recent ``dalton_member_removals`` row for ``user_id`` (any phase)."""
    uid = str(user_id or "").strip()
    if not uid:
        return None
    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                SELECT {_LEDGER_COLS}
                FROM dalton_member_removals
                WHERE target_user_id = %s
                ORDER BY removed_at DESC, removal_id DESC
                LIMIT 1
                """,
                (uid,),
            )
            return _normalize_row(await cur.fetchone())


async def transition_member_removal_to_restored(
    *,
    target_user_id: str,
    actor_user_id: str,
    supabase_synced: bool,
    expected_removal_id: str | None = None,
    conn: Any,
) -> dict[str, Any] | None:
    """Atomically transition a ``sealed`` or unexpired ``trashed`` row to ``restored``.

    When ``expected_removal_id`` is provided, matches ``removal_id`` in the same
    ``UPDATE`` predicate so stale UI actions against a replaced or already-restored
    record fail cleanly instead of mutating a newer removal record.

    Increments ``attempt_gen``, clears any active worker lease, sets
    ``runtime_stopped = TRUE`` and ``coverage_unbound = TRUE``, sets
    ``coverage_restored = FALSE`` iff ``summary_json['unbound_coverage_units']``
    is a non-empty JSON array, clears old removal-phase ``todo_state`` backoffs,
    and returns the updated row (or ``None`` if no restorable row matched).
    """
    uid = str(target_user_id or "").strip()
    actor = str(actor_user_id or "").strip()
    if not uid or not actor:
        return None
    removal_clause = ""
    params: dict[str, Any] = {
        "target_user_id": uid,
        "actor_user_id": actor,
        "supabase_synced": bool(supabase_synced),
    }
    if expected_removal_id is not None:
        rid = str(expected_removal_id).strip()
        if not rid:
            return None
        try:
            rid = str(uuid.UUID(rid))
        except ValueError:
            return None
        removal_clause = "\n              AND removal_id = %(expected_removal_id)s::uuid"
        params["expected_removal_id"] = rid
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            f"""
            UPDATE dalton_member_removals
            SET phase = 'restored',
                step = 'done',
                attempt_gen = attempt_gen + 1,
                lease_owner = NULL,
                lease_expires_at = NULL,
                runtime_stopped = TRUE,
                coverage_unbound = TRUE,
                coverage_restored = CASE
                    WHEN jsonb_typeof(summary_json->'unbound_coverage_units') = 'array'
                     AND jsonb_array_length(summary_json->'unbound_coverage_units') > 0
                    THEN FALSE
                    ELSE TRUE
                END,
                supabase_synced = %(supabase_synced)s,
                restored_by_user_id = %(actor_user_id)s,
                restored_at = clock_timestamp(),
                settled_at = clock_timestamp(),
                attempt_count = 0,
                last_error = NULL,
                summary_json = COALESCE(summary_json, '{{}}'::jsonb) - 'todo_state',
                next_retry_at = clock_timestamp(),
                updated_at = clock_timestamp()
            WHERE target_user_id = %(target_user_id)s{removal_clause}
              AND (
                  phase = 'sealed'
                  OR (phase = 'trashed' AND purge_after > clock_timestamp())
              )
            RETURNING {_LEDGER_COLS}
            """,
            params,
        )
        return _normalize_row(await cur.fetchone())


async def commit_coverage_restored_without_lease(
    *,
    removal_id: str,
    expected_attempt_gen: int,
    conn: Any,
) -> dict[str, Any] | None:
    """Fenced immediate post-restore commit of ``coverage_restored = TRUE`` before worker claim.

    Checks ``removal_id``, ``attempt_gen``, ``phase = 'restored'``,
    ``NOT coverage_restored``, and absence of an active worker lease so a
    concurrent worker claim (which bumps ``attempt_gen`` and holds a lease)
    causes this commit to return ``None`` and roll back cleanly.
    """
    rid = str(removal_id or "").strip()
    if not rid:
        return None
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            f"""
            UPDATE dalton_member_removals
            SET coverage_restored = TRUE,
                updated_at = clock_timestamp()
            WHERE removal_id = %(removal_id)s::uuid
              AND attempt_gen = %(expected_attempt_gen)s
              AND phase = 'restored'
              AND NOT coverage_restored
              AND (lease_expires_at IS NULL OR lease_expires_at <= clock_timestamp())
            RETURNING {_LEDGER_COLS}
            """,
            {
                "removal_id": rid,
                "expected_attempt_gen": int(expected_attempt_gen),
            },
        )
        return _normalize_row(await cur.fetchone())


async def claim_next_member_removal(
    *,
    worker_id: str,
    supported_modes: Sequence[str] = SUPPORTED_STEP2B_MODES,
    supported_phases: Sequence[str] = SUPPORTED_STEP2B_PHASES,
    lease_seconds: int = 120,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Atomically claim one due ``dalton_member_removals`` row, incrementing ``attempt_gen``.

    Only claims rows matching ``supported_modes`` and ``supported_phases`` with pending
    Step 2b/2c work (so older workers never steal ``transfer_to_admin`` or ``purging``
    rows). Uses ``FOR UPDATE SKIP LOCKED`` so concurrent workers never claim the same row.
    """
    wid = str(worker_id or "").strip()
    if not wid:
        raise ValueError("worker_id is required")
    modes = [str(m).strip().lower() for m in supported_modes if str(m or "").strip()]
    phases = [str(p).strip().lower() for p in supported_phases if str(p or "").strip()]
    if not modes or not phases:
        return None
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
                    WHERE (
                          NOT runtime_stopped
                          OR NOT supabase_synced
                          OR NOT coverage_unbound
                          OR NOT coverage_restored
                      )
                      AND phase = ANY(%(supported_phases)s::text[])
                      AND mode = ANY(%(supported_modes)s::text[])
                      AND (
                          phase = 'sealed'
                          OR (
                              phase = 'trashed'
                              AND (purge_after IS NULL OR purge_after > clock_timestamp())
                          )
                          OR (
                              phase = 'restored'
                              AND (NOT supabase_synced OR NOT coverage_restored)
                          )
                      )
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
                    "supported_modes": modes,
                    "supported_phases": phases,
                    "lease_seconds": lease_s,
                },
            )
            return _normalize_row(await cur.fetchone())


async def renew_member_removal_lease(
    *,
    removal_id: str,
    expected_attempt_gen: int,
    expected_phase: str,
    expected_step: str,
    lease_seconds: int = 120,
    conn: Any = None,
) -> bool:
    """Renew an active unexpired worker lease fenced by ``attempt_gen``, ``phase``, and ``step``."""
    rid = str(removal_id or "").strip()
    if not rid:
        return False
    lease_s = max(1, int(lease_seconds))
    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                UPDATE dalton_member_removals
                SET lease_expires_at = clock_timestamp() + make_interval(secs => %(lease_seconds)s),
                    updated_at = clock_timestamp()
                WHERE removal_id = %(removal_id)s::uuid
                  AND attempt_gen = %(expected_attempt_gen)s
                  AND phase = %(expected_phase)s
                  AND step = %(expected_step)s
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at > clock_timestamp()
                RETURNING removal_id::text AS removal_id
                """,
                {
                    "removal_id": rid,
                    "expected_attempt_gen": int(expected_attempt_gen),
                    "expected_phase": str(expected_phase),
                    "expected_step": str(expected_step),
                    "lease_seconds": lease_s,
                },
            )
            return (await cur.fetchone()) is not None


async def commit_member_removal_todo(
    *,
    removal_id: str,
    expected_attempt_gen: int,
    expected_phase: str,
    expected_step: str,
    runtime_stopped: bool | None = None,
    coverage_unbound: bool | None = None,
    coverage_restored: bool | None = None,
    supabase_synced: bool | None = None,
    summary_patch: Mapping[str, Any] | None = None,
    lease_seconds: int = 120,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Commit durable todo flag progress under ``attempt_gen``, ``phase``, ``step``, and live-lease fence.

    When all durable todos for a ``sealed`` / ``trashed`` row are satisfied, atomically
    advances ``step = 'done'``, stamps ``settled_at``, resets ``attempt_count = 0``, and
    releases the lease in the same SQL statement. When ``phase = 'restored'`` finishes
    both ``supabase_synced = TRUE`` and ``coverage_restored = TRUE``, releases the lease
    cleanly. Returns ``None`` if fenced out.
    """
    rid = str(removal_id or "").strip()
    if not rid:
        return None
    lease_s = max(1, int(lease_seconds))
    patch_payload = Jsonb(dict(summary_patch)) if summary_patch is not None else None

    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                UPDATE dalton_member_removals
                SET runtime_stopped = COALESCE(%(runtime_stopped)s::boolean, runtime_stopped),
                    coverage_unbound = COALESCE(%(coverage_unbound)s::boolean, coverage_unbound),
                    coverage_restored = COALESCE(%(coverage_restored)s::boolean, coverage_restored),
                    supabase_synced = COALESCE(%(supabase_synced)s::boolean, supabase_synced),
                    summary_json = CASE
                        WHEN %(summary_patch)s::jsonb IS NOT NULL
                        THEN COALESCE(summary_json, '{{}}'::jsonb) || %(summary_patch)s::jsonb
                        ELSE summary_json
                    END,
                    step = CASE
                        WHEN phase IN ('sealed', 'trashed')
                         AND COALESCE(%(runtime_stopped)s::boolean, runtime_stopped)
                         AND COALESCE(%(coverage_unbound)s::boolean, coverage_unbound)
                         AND COALESCE(%(supabase_synced)s::boolean, supabase_synced)
                         AND COALESCE(%(coverage_restored)s::boolean, coverage_restored)
                        THEN 'done'
                        ELSE step
                    END,
                    settled_at = CASE
                        WHEN phase IN ('sealed', 'trashed')
                         AND COALESCE(%(runtime_stopped)s::boolean, runtime_stopped)
                         AND COALESCE(%(coverage_unbound)s::boolean, coverage_unbound)
                         AND COALESCE(%(supabase_synced)s::boolean, supabase_synced)
                         AND COALESCE(%(coverage_restored)s::boolean, coverage_restored)
                        THEN COALESCE(settled_at, clock_timestamp())
                        ELSE settled_at
                    END,
                    lease_owner = CASE
                        WHEN (
                            phase IN ('sealed', 'trashed')
                            AND COALESCE(%(runtime_stopped)s::boolean, runtime_stopped)
                            AND COALESCE(%(coverage_unbound)s::boolean, coverage_unbound)
                            AND COALESCE(%(supabase_synced)s::boolean, supabase_synced)
                            AND COALESCE(%(coverage_restored)s::boolean, coverage_restored)
                        ) OR (
                            phase = 'restored'
                            AND COALESCE(%(supabase_synced)s::boolean, supabase_synced)
                            AND COALESCE(%(coverage_restored)s::boolean, coverage_restored)
                        )
                        THEN NULL
                        ELSE lease_owner
                    END,
                    lease_expires_at = CASE
                        WHEN (
                            phase IN ('sealed', 'trashed')
                            AND COALESCE(%(runtime_stopped)s::boolean, runtime_stopped)
                            AND COALESCE(%(coverage_unbound)s::boolean, coverage_unbound)
                            AND COALESCE(%(supabase_synced)s::boolean, supabase_synced)
                            AND COALESCE(%(coverage_restored)s::boolean, coverage_restored)
                        ) OR (
                            phase = 'restored'
                            AND COALESCE(%(supabase_synced)s::boolean, supabase_synced)
                            AND COALESCE(%(coverage_restored)s::boolean, coverage_restored)
                        )
                        THEN NULL
                        ELSE clock_timestamp() + make_interval(secs => %(lease_seconds)s)
                    END,
                    attempt_count = CASE
                        WHEN (
                            phase IN ('sealed', 'trashed')
                            AND COALESCE(%(runtime_stopped)s::boolean, runtime_stopped)
                            AND COALESCE(%(coverage_unbound)s::boolean, coverage_unbound)
                            AND COALESCE(%(supabase_synced)s::boolean, supabase_synced)
                            AND COALESCE(%(coverage_restored)s::boolean, coverage_restored)
                        ) OR (
                            phase = 'restored'
                            AND COALESCE(%(supabase_synced)s::boolean, supabase_synced)
                            AND COALESCE(%(coverage_restored)s::boolean, coverage_restored)
                        )
                        THEN 0
                        ELSE attempt_count
                    END,
                    last_error = NULL,
                    updated_at = clock_timestamp()
                WHERE removal_id = %(removal_id)s::uuid
                  AND attempt_gen = %(expected_attempt_gen)s
                  AND phase = %(expected_phase)s
                  AND step = %(expected_step)s
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at > clock_timestamp()
                RETURNING {_LEDGER_COLS}
                """,
                {
                    "removal_id": rid,
                    "expected_attempt_gen": int(expected_attempt_gen),
                    "expected_phase": str(expected_phase),
                    "expected_step": str(expected_step),
                    "runtime_stopped": runtime_stopped,
                    "coverage_unbound": coverage_unbound,
                    "coverage_restored": coverage_restored,
                    "supabase_synced": supabase_synced,
                    "summary_patch": patch_payload,
                    "lease_seconds": lease_s,
                },
            )
            return _normalize_row(await cur.fetchone())


async def record_member_removal_failure(
    *,
    removal_id: str,
    expected_attempt_gen: int,
    expected_phase: str,
    expected_step: str,
    error_message: str | None,
    backoff_seconds: int | None = None,
    next_retry_at: datetime | None = None,
    summary_patch: Mapping[str, Any] | None = None,
    increment_attempt: bool = True,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Record a retryable failure/deferral, schedule next retry, and release the lease.

    Prefers an explicit absolute ``next_retry_at`` timestamp (so slow subsequent
    todos in the same pass never push out an earlier todo's deadline); falls back
    to ``clock_timestamp() + backoff_seconds`` only when ``next_retry_at`` is None.

    Fenced by ``removal_id``, ``attempt_gen``, ``phase``, ``step``, AND an active
    unexpired lease (``lease_expires_at > clock_timestamp()``) so an expired worker
    can never overwrite ledger state even before a sibling worker reclaims the row.
    """
    rid = str(removal_id or "").strip()
    if not rid:
        return None
    if next_retry_at is None and backoff_seconds is None:
        raise ValueError("Either next_retry_at or backoff_seconds must be provided")
    delay_s = max(1, int(backoff_seconds)) if backoff_seconds is not None else 1
    err_text = (
        str(error_message).strip()[:500]
        if error_message is not None and str(error_message).strip()
        else None
    )
    patch_payload = Jsonb(dict(summary_patch)) if summary_patch is not None else None
    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f"""
                UPDATE dalton_member_removals
                SET attempt_count = attempt_count + CASE WHEN %(increment_attempt)s THEN 1 ELSE 0 END,
                    next_retry_at = CASE
                        WHEN %(next_retry_at)s::timestamptz IS NOT NULL
                        THEN %(next_retry_at)s::timestamptz
                        ELSE clock_timestamp() + make_interval(secs => %(backoff_seconds)s)
                    END,
                    last_error = COALESCE(%(error_message)s, last_error),
                    summary_json = CASE
                        WHEN %(summary_patch)s::jsonb IS NOT NULL
                        THEN COALESCE(summary_json, '{{}}'::jsonb) || %(summary_patch)s::jsonb
                        ELSE summary_json
                    END,
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    updated_at = clock_timestamp()
                WHERE removal_id = %(removal_id)s::uuid
                  AND attempt_gen = %(expected_attempt_gen)s
                  AND phase = %(expected_phase)s
                  AND step = %(expected_step)s
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at > clock_timestamp()
                RETURNING {_LEDGER_COLS}
                """,
                {
                    "removal_id": rid,
                    "expected_attempt_gen": int(expected_attempt_gen),
                    "expected_phase": str(expected_phase),
                    "expected_step": str(expected_step),
                    "error_message": err_text,
                    "backoff_seconds": delay_s,
                    "next_retry_at": next_retry_at,
                    "summary_patch": patch_payload,
                    "increment_attempt": bool(increment_attempt),
                },
            )
            return _normalize_row(await cur.fetchone())


async def list_owed_data_token_revocations_for_member(
    user_id: str,
    *,
    conn: Any = None,
) -> list[dict[str, Any]]:
    """Return unexpired ``computer_data_tokens`` revocation tombstones owed for ``user_id``."""
    uid = str(user_id or "").strip()
    if not uid:
        return []
    async with get_db_connection(conn) as c:
        async with c.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT computer_id::text AS computer_id,
                       generation,
                       revoke_users
                FROM computer_data_tokens
                WHERE revoke_until > NOW()
                  AND %(uid)s = ANY(COALESCE(revoke_users, ARRAY[]::text[]))
                ORDER BY computer_id ASC
                """,
                {"uid": uid},
            )
            return [dict(r) for r in (await cur.fetchall() or [])]
